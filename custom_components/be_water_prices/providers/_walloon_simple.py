# Copyright (c) 2026, Renaud Allard <renaud@allard.it>
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice,
#    this list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

"""Shared builder for the small Walloon intercommunales.

IEG, AIEM, AIEC, CIESAC and IDEN all follow the standard CWaPE
residential structure (same as SWDE / inBW / CILE / INASEP) but each
serves a tiny territory and publishes their CVD on a single web page
in plain prose like::

    CVD : Coût Vérité de Distribution : 2,3800€/m³
    Valeur actuelle du CVD : 2,87€ HTVA
    (CVD) : 2,460 €/m³

CVA and FSE are the SPGE flat-Wallonia figures, which every page prints
beside its CVD and which are read off it (see :func:`spge_components`).
The redevance is materialised at parse time from the regulator-defined
``20·CVD + 30·CVA`` formula.

IEG and AIEM expose their CVD in the prose of their own site. AIEC
publishes its card as a picture, so :mod:`aiec` reads the picture's date
and serves the rate transcribed or read off it. CIESAC and IDEN print a
three-field card that :mod:`_webdev_card` reads. The Callmepower aggregator
supplied all three once and was found wrong on every one of them, so no
price is read from it any more.

Saint-Léger's own water service uses :func:`build_tariff` only: its
council decision is a scan, so :mod:`saint_leger` serves the transcribed
CVD with the CVA and FSE of SWDE's card, since the decision prints
neither.
"""

from __future__ import annotations

import math
import re
from bisect import bisect_left
from collections.abc import Iterator
from datetime import date
from typing import Any, NamedTuple

import aiohttp

from ..const import REGION_WALLONIA
from ._html import fetch_and_parse, parse_page
from ._pdf import to_float
from .base import (
    ExtractorError,
    WaterExtractor,
    WaterTariff,
    belgian_today,
    carry_prior_year_card,
    vat_from_percent,
)

# Match "CVD" followed (within ~120 chars, possibly across labels and
# colons) by the next ``N,NNN €`` amount. Tolerant of the three
# distinct phrasings observed across operator sites and Callmepower.
_CVD_RE = re.compile(
    r"CVD[^\d€]{0,120}?(\d+,\d{1,5})\s*€",
    re.IGNORECASE | re.DOTALL,
)
# Strong anchor that wins over the generic regex when present: AIEM's
# page introduces example formulas like "0,5 x CVD (soit 1,435€)"
# before the real value, so a first-match-wins approach picks the
# example and under-reports. "Valeur actuelle du CVD : 2,87€" gives
# us the right one.
_ACTUAL_CVD_RE = re.compile(
    r"actuelle\s+du\s+CVD[^\d]{0,40}(\d+,\d{1,5})\s*€?",
    re.IGNORECASE,
)
# Callmepower's mid-2026 redesign leads with a summary-card grid that
# renders each value BEFORE its label ("2,460 €/m³" then "CVD
# (distribution)"), with the CVA card immediately after. The generic
# forward-looking _CVD_RE reads the label "CVD (distribution)" and grabs
# the next card's number -- the CVA -- so for AIEC (CVD 2,46 < CVA 2,748)
# it silently returned the CVA. Anchor instead on the authoritative prose
# "Coût vérité distribution (CVD) : N €", where the value FOLLOWS the
# "distribution (CVD)" label; the reversed card text cannot match it.
# INASEP and inBW list it as "Distribution (CVD) = N €". The whitespace
# after the optional sign belongs to the sign: two free runs around it
# make a failed match quadratic.
_LABELED_DIST_CVD_RE = re.compile(
    r"distribution\s*\(\s*CVD\s*\)\s*(?:[:=]\s*)?(\d+,\d{1,5})\s*€",
    re.IGNORECASE,
)
# IEG: "CVD : Coût Vérité de Distribution : 2,3800€"
_CVD_LABEL_RE = re.compile(
    r"CVD\s*:\s*Co[ûu]t\s+V[ée]rit[ée]\s+de\s+Distribution\s*:\s*(\d+,\d{1,5})\s*€",
    re.IGNORECASE,
)
_CVD_RES = (_ACTUAL_CVD_RE, _LABELED_DIST_CVD_RE, _CVD_LABEL_RE)
# Plausibility window for residential Walloon CVDs. As of 2026 the
# lowest is Saint-Léger's 1.7976 EUR/m³, the lowest intercommunale's
# ~2.30 and the highest ~3.60. The lower bound MUST exclude AIEM's documented example
# value "0,5 x CVD (soit 1,435€)" -- the figure shown in that formula
# (1.435) is exactly the trap the example-context filter has to
# catch. 1.5 is the tightest floor that achieves that.
#
# Trade-off: a future regulatory cut to ~1.4 (CWaPE-mandated, a
# subsidised sub-region) would flip a correctly-published value into
# UpdateFailed until this bound is widened. That visible failure is
# preferable to silently emitting the example figure -- the Repairs
# UI surfaces it and a maintainer can adjust the bound for the
# affected utility once the new minimum is known.
_MIN_PLAUSIBLE_CVD = 1.5
_MAX_PLAUSIBLE_CVD = 6.0


# Where the prose pages print the two SPGE components. Each pattern binds
# the amount to its own label, so Callmepower's summary cards, which put
# the value before the label and the CVD card right next to the CVA one,
# cannot answer for each other. Every gap is bounded, and the whitespace
# after an optional separator belongs to the separator, as in
# _LABELED_DIST_CVD_RE.
_CVA_RES = (
    # AIEM: "Valeur actuelle du CVA : 2,748€"
    re.compile(r"actuelle\s+du\s+CVA[^\d€]{0,40}(\d+,\d{1,5})\s*€", re.IGNORECASE),
    # Callmepower prose and INASEP: "assainissement (CVA) : 2,748 €", "(CVA) = 2,748 €"
    re.compile(r"assainissement\s*\(\s*CVA\s*\)\s*(?:[:=]\s*)?(\d+,\d{1,5})\s*€", re.IGNORECASE),
    # IEG: "CVA : Coût Vérité d'Assainissement : 2,7480€"
    re.compile(
        r"CVA\s*:\s*Co[ûu]t\s+V[ée]rit[ée]\s+d.Assainissement\s*:\s*(\d+,\d{1,5})\s*€",
        re.IGNORECASE,
    ),
)
_FSE_RES = (
    # Callmepower and INASEP: "Fonds social de l'eau : 0,0339 €", "= 0,0339 €"
    re.compile(r"fonds\s+social\s+de\s+l.eau\s*[:=]\s*(\d+,\d{1,5})\s*€", re.IGNORECASE),
    # IEG: "fonds social de l'eau de 0,0339€"
    re.compile(r"fonds\s+social\s+de\s+l.eau\s+de\s+(\d+,\d{1,5})\s*€", re.IGNORECASE),
    # AIEM: "Fonds social de l'eau ... Nombre de m³ x 0,0339€"
    re.compile(r"fonds\s+social\s+de\s+l.eau[^€]{0,80}?x\s*(\d+,\d{1,5})\s*€", re.IGNORECASE),
)


# What the two SPGE figures can plausibly be, in EUR/m3 ex-VAT: 2,748 and
# 0,0339 in 2026. Wide enough for years of indexation, narrow enough that
# a figure a decimal place out, or one label's number read for the other,
# is refused rather than billed.
_SPGE_WINDOWS = {"CVA": (1.0, 10.0), "FSE": (0.01, 0.2)}


def spge_components(*, cva: float | None, fse: float | None, label: str) -> tuple[float, float]:
    """The CVA and FSE a card is priced on: the ones its page printed.

    CWaPE moves both on 1 January and every Walloon page picks the new
    figures up at once, so the page is the source. A page that prints
    neither, or one outside its window, fails the fetch: the entry keeps
    its last good card behind the stale-snapshot Repair, and the daily
    live check, which also holds the pages of one year to each other on
    both figures, opens an issue.
    """
    if cva is None or fse is None:
        raise ExtractorError(
            f"{label} {'CVA' if cva is None else 'FSE'} is not printed on its card"
        )
    for name, value in (("CVA", cva), ("FSE", fse)):
        low, high = _SPGE_WINDOWS[name]
        if not low <= value <= high:
            raise ExtractorError(f"{label} {name} {value} is outside [{low}, {high}] EUR/m3")
    return cva, fse


# Where the Walloon pages state their VAT rate: "TVA : 6 %", "TVA de 6%",
# "TVA (6 %", "TVA 6%" in CILE's table, AIEM's "HTVA 6%" after each figure,
# Callmepower's "6 % TVA", SWDE's English "VAT For water supply, it
# amounts to 6 %", the first number after the word, and its French "TVA
# Pour la fourniture d'eau, elle s'élève à 6 %". The gaps are bounded, as
# everywhere here. They read few wordings on purpose: any percentage beside
# the word is taken for water's rate, so a wider one takes more of the wrong
# ones, and a page they miss is refused below.
_VAT_RES = (
    re.compile(
        r"\bH?TVA\s{0,3}(?:de|:|\()?\s{0,3}(\d{1,2}(?:[.,]\d{1,2})?)\s{0,3}%", re.IGNORECASE
    ),
    re.compile(r"(\d{1,2}(?:[.,]\d{1,2})?)\s{0,3}%\s{0,3}TVA\b", re.IGNORECASE),
    re.compile(r"\bVAT\b[^%\d]{0,40}(\d{1,2}(?:[.,]\d{1,2})?)\s{0,3}%"),
    re.compile(r"\bTVA\b[^%\d]{0,40}\bs.élève\sà\s{0,3}(\d{1,2}(?:[.,]\d{1,2})?)\s{0,3}%"),
)

# VAT named at all: "HTVA", "TVAC" in either case, CILE's "T.V.A", the
# initials set apart as on CIESAC's and IDEN's labels, the words in full.
_VAT_NAMED_RE = re.compile(
    r"(?-i:TVA|\bT\.?\s?V\.?\s?A(?![A-Za-z]))|\bh?t\.?v\.?ac?(?![a-z])|\bv\s?aleur\s+a\s?jout"
    r"|\bV\.?A\.?T(?![a-z])|\bvalue[\s-]+added",
    re.IGNORECASE,
)


def stated_vat_rate(text: str, *, label: str, default: float | None = None) -> float:
    """The VAT rate a Walloon page states.

    When the patterns above find no rate, the page has been reworded, maybe
    to another one, and a page stating two cannot say which its own figures
    carry, so both fail the fetch. ``default`` is for CIESAC and IDEN, whose
    pages never named VAT: it stands in as long as they do not.
    """
    found = {
        vat_from_percent(label, to_float(match.group(1)))
        for pattern in _VAT_RES
        for match in pattern.finditer(text)
    }
    if not found:
        if default is None or _VAT_NAMED_RE.search(text):
            raise ExtractorError(f"{label} states no VAT rate that can be read")
        return default
    if len(found) > 1:
        raise ExtractorError(f"{label} states more than one VAT rate: {sorted(found)}")
    return found.pop()


def page_text(html: str) -> str:
    """A page as its visible text."""
    soup = parse_page(html)
    for tag in soup(["script", "style"]):
        tag.decompose()
    return soup.get_text(" ", strip=True)


def parse_cvd(text: str, card: Card) -> float:
    """The CVD in EUR/m³ of the ``card`` read off a page's ``text``.

    On a page that prints none under a label of its own it is the largest CVD
    reference inside the plausibility window. Picking the largest rather than
    the first protects against pages that quote a historic value before the
    current one (CVDs only index up). A sentence on next year's CVD names a
    larger one too, so a figure under its own label goes first.

    Raises :class:`ExtractorError` when no ``CVD … N,NNN €`` string is
    found inside the rendered text.
    """
    if card.cvd is not None:
        return card.cvd

    matches = [to_float(m) for m in _CVD_RE.findall(text)]
    if not matches:
        raise ExtractorError("could not find CVD on the published page")
    # Callmepower renders the CVA card right next to the CVD one, and the
    # CVA is flat across Wallonia and larger than several distributors'
    # CVD, so it sits in the window and wins a max() every time. The page
    # prints it under its own label too, so drop that figure rather than
    # let it stand in for a rate it is not. A distributor whose real CVD
    # lands on the same figure loses the fallback and raises, which is the
    # visible failure.
    plausible = [
        v
        for v in matches
        if _MIN_PLAUSIBLE_CVD <= v <= _MAX_PLAUSIBLE_CVD
        and (card.cva is None or abs(v - card.cva) > 1e-9)
    ]
    if plausible:
        return max(plausible)
    # Every match fell outside the plausibility window. Surface the
    # failure rather than silently emitting whichever value happened
    # to come first; a stale/cached/garbage page would otherwise let
    # an example-only figure ride into pricing and downstream sensors.
    raise ExtractorError(
        f"no plausible CVD on the page (matches outside [{_MIN_PLAUSIBLE_CVD}, "
        f"{_MAX_PLAUSIBLE_CVD}]: {matches!r})"
    )


# The months as these pages spell them, with and without the accents.
FR_MONTHS = {
    "janvier": 1,
    "fevrier": 2,
    "février": 2,
    "mars": 3,
    "avril": 4,
    "mai": 5,
    "juin": 6,
    "juillet": 7,
    "aout": 8,
    "août": 8,
    "septembre": 9,
    "octobre": 10,
    "novembre": 11,
    "decembre": 12,
    "décembre": 12,
}

# Between the first and the last day of a run: "au", "jusqu'au", "inclus au".
_UNTIL = r"(?:\sinclus)?\s{1,3}(?:jusqu.\s?)?au\s{1,3}"
# A day as these pages write it: "1er janvier 2026", "1 er janvier 2026",
# "27 avril 2026", "01/02/2025". Of "1er janvier au 31 décembre 2026" it is
# the first.
DAY = (
    r"(\d{1,2})\s?(?:er)?[\s/]{1,3}(\d{1,2}|[^\W\d]{3,9})"
    rf"(?:{_UNTIL}\d{{1,2}}\s?(?:er)?\s{{1,3}}[^\W\d]{{3,9}})?[\s/]{{1,3}}(20\d\d)\b"
)
# "du" such a day when another one ends the run right behind it.
_FROM_TO = rf"du(?=\s+\d{{1,2}}\s?(?:er)?[\s/]{{1,3}}\w{{1,9}}(?:[\s/]{{1,3}}20\d\d)?{_UNTIL}\d)"


class _Figure(NamedTuple):
    """How the pages print one figure: under its ``labels``, ``since`` a day
    beside it, and with the ``next`` one behind it."""

    labels: tuple[re.Pattern[str], ...]
    since: re.Pattern[str]
    next: re.Pattern[str]


def _figure(name: str, labels: tuple[re.Pattern[str], ...]) -> _Figure:
    """The figure that goes by ``name`` in a sentence.

    A capital but a tax mark's, or a colon, begins the next sentence or label,
    and the name of another figure that one's words. Of the other amounts only
    its own with the VAT in it is passed over.
    """
    others = {"assainissement", "distribution", "fonds", "redevance"} - {name}
    behind = (
        r"(?:H?TVA\b|\d{1,3},\d{1,5}\s?€\s?TVAC"
        rf"|(?!\d{{1,4}}(?:,\d{{1,5}})?\s?€|{'|'.join(sorted(others))})[^:A-ZÀ-Þ])"
    )
    # "2,87€ HTVA 6% (à partir du 01/02/2025)", "3,6734 €/m³ depuis le 27 avril
    # 2026", "2,38 €/m³ au 1er mars 2027", "du 1er janvier au 31 décembre 2026",
    # but not the day it ends, "jusqu'au 31/12/2026" or "valable au 31 décembre
    # 2026", nor that of a decree, "selon l'arrêté du 5 décembre 2026".
    since = (
        rf"(?<![\d,])(\d{{1,3}},\d{{1,5}})\s?€(?!\s?TVAC)(?:(?!jusqu){behind}){{0,40}}?"
        rf"\b(?:[aà]\s+(?:partir|compter|dater)\s+du|{_FROM_TO}|depuis\s+le|dès\s+le"
        rf"|au(?!\s+3[01]))\s+{DAY}"
    )
    # ", 3,9000 €/m³ à partir du 1er mai 2027"
    return _Figure(labels, re.compile(since), re.compile(rf"{behind}{{0,60}}?{since}"))


_CVD = _figure("distribution", _CVD_RES)
_CVA = _figure("assainissement", _CVA_RES)
_FSE = _figure("fonds", _FSE_RES)
# How many of them are followed, so that a page of nothing else stays quick.
_MOST_ON_A_LINE = 4
# How INASEP and inBW head their card, by its capital: a sentence speaks of
# "les tarifs 2027". The other operators' own headings stand in their modules.
TARIFS_RE = re.compile(r"\bT(?:arifs?|ARIFS?)\s+(20\d\d)\b")
# How far under its heading a card goes. IEG prints its FSE 750 characters
# below; the others have all three figures within 190.
_HEADING_REACH = 1000

# The phrasings these pages name a year with, for a card nothing else dates.
# Only the 1st of January dates a tariff year: AIEM's CVD line reads "à
# partir du 01/02/2025", the day it last moved.
_PUBLISHED_YEAR_RES = (
    re.compile(r"\btarifs?\s+(20\d\d)\b", re.IGNORECASE),
    re.compile(r"(?:\b1\s*er\s+janvier\s+|\b0?1\s+janvier\s+|\b0?1/0?1/)(20\d\d)", re.IGNORECASE),
    re.compile(r"\ben\s+(20\d\d)", re.IGNORECASE),
)


def detect_published_year(text: str, *, today: date | None = None) -> int | None:
    """The tariff year the page states, or ``None`` if it states none.

    Stamping the clock's year instead meant a page still publishing last
    year's rate was dated as current, so the snapshot never looked stale
    and nothing downstream could tell. Years far from today are ignored:
    these pages carry historic references and archive links, and only a
    year adjacent to now can be the one in force.
    """
    now = (today or belgian_today()).year
    # The patterns are tried in order of how much they say. "Tarifs YYYY"
    # names the card. "1er janvier YYYY" dates a rate on it, and the SPGE
    # lines an INASEP page keeps under a new "Tarifs" heading still carry
    # last year's date, so it counts only when no heading names the card.
    # A bare "en YYYY" is prose and counts only when nothing better is on
    # the page, otherwise a forward-looking sentence ("prochaine
    # indexation en 2027") would date the card a year ahead of the rate
    # it carries.
    for pattern in _PUBLISHED_YEAR_RES:
        found = {int(year) for year in pattern.findall(text)}
        plausible = [year for year in found if now - 1 <= year <= now + 1]
        if not plausible:
            continue
        # The year in force wins over one merely announced. Taking the
        # largest meant a page that names next year's card alongside the
        # one it is actually billing dated the rate a year ahead, so a
        # card that had gone stale never looked it. The current year is
        # the answer whenever the page names it; failing that the largest,
        # which is how a December page naming only next year is read.
        return now if now in plausible else max(plausible)
    return None


def named_day(match: re.Match[str]) -> date | None:
    """The day a match of ``DAY`` names, a year on its own standing for its
    1 January, or ``None`` for one no calendar has."""
    *before, year = (group for group in match.groups() if group is not None)
    if not before:
        return date(int(year), 1, 1)
    day, month = before[-2:]
    number = int(month) if month.isdecimal() else FR_MONTHS.get(month.lower(), 0)
    try:
        return date(int(year), number, int(day))
    except ValueError:
        return None


def near_today(day: date) -> bool:
    """Whether a card from ``day`` can be the one in force or the next: a page
    can carry historic references as well."""
    return abs(day.year - belgian_today().year) <= 1


def in_force[T: tuple[date, *tuple[Any, ...]]](cards: list[T], year: int | None = None) -> T | None:
    """Of ``cards``, each led by the day it runs from, the one whose day came
    last, today or in ``year``, or the first to come when none has."""
    today = belgian_today()
    on = min(today, date(year, 12, 31)) if year else today
    due = [card for card in cards if card[0] <= on]
    if due:
        return max(due, key=lambda card: card[0])
    return min(cards, key=lambda card: card[0], default=None)


class _Printed(NamedTuple):
    """An amount a page prints and the day it runs from: the one its card is
    headed with, ``date.min`` for none, or the ``day`` beside it if later."""

    since: date
    amount: float
    headed: date
    day: date | None = None


class Card(NamedTuple):
    """The figures :func:`read_card` found and the days it dates them with."""

    cvd: float | None
    cva: float | None
    fse: float | None
    year: int | None
    since: date | None


def _printed(text: str, figure: _Figure, heads: list[tuple[int, date]]) -> Iterator[_Printed]:
    """Every amount ``text`` prints of ``figure``, those to come beside it too.

    A card for 2027 says of a rate that did not move since when it has stood,
    so the day of its heading counts when it is the later one.
    """
    for match in (match for label in figure.labels for match in label.finditer(text)):
        above = bisect_left(heads, (match.start(),)) - 1
        near = above >= 0 and match.start() - heads[above][0] <= _HEADING_REACH
        headed = heads[above][1] if near else date.min
        dated = figure.since.match(text, match.start(1))
        if dated is None:
            yield _Printed(headed, to_float(match.group(1)), headed)
            dated = figure.next.match(text, match.end())
        for _ in range(_MOST_ON_A_LINE):
            if dated is None:
                break
            day = named_day(dated)
            yield _Printed(max(day or headed, headed), to_float(dated.group(1)), headed, day)
            dated = figure.next.match(text, dated.end())


def _own_day(figure: _Printed) -> date:
    return figure.day or figure.headed


def _billed(
    text: str,
    figure: _Figure,
    heads: list[tuple[int, date]],
    year: int | None,
    window: tuple[float, float] = (0.0, math.inf),
) -> _Printed | None:
    """The amount in force of those the page prints of ``figure``.

    Of two on one card the later of the days beside them tells which. When no
    day does, or a dearer one has none, the page is refused: that is the next
    figure, its day in words nobody reads here, or the last one still listed,
    and the wrong one of the two would be billed for months.
    """
    low, high = window
    printed = [found for found in _printed(text, figure, heads) if low <= found.amount <= high]
    printed.sort(key=_own_day, reverse=True)
    billed = in_force(printed, year)
    for other in printed:
        if billed is None or other.amount == billed.amount:
            continue
        cheaper, dearer = sorted((billed, other), key=lambda found: found.amount)
        untold = dearer.day is None and dearer.headed in (date.min, cheaper.headed)
        if (untold and other.since <= billed.since) or (
            (other.since, _own_day(other)) == (billed.since, _own_day(billed))
        ):
            raise ExtractorError(
                f"the page lists both {billed.amount} and {other.amount} EUR/m3 for one"
                " figure, and no day beside them tells which it bills"
            )
    return billed


def read_card(page: str, heading: re.Pattern[str] | None = None, year: int | None = None) -> Card:
    """What the ``page`` of a Walloon operator bills today, or billed in ``year``.

    A page can show the next figure beside the one in force, on its line, on
    one of its own or in a card of its own. Each figure is therefore read by
    itself, under its own label and by its own day (:func:`_printed`), and
    ``heading`` is what a card on the page is headed with. A sentence about a
    figure, before or after it moves, has no such label and counts for
    nothing.

    The CVD and the CVA move one by one, so the newer of their days dates the
    card: a December page whose CVA is already next year's is next year's
    card, whatever its other lines still say. The FSE moves with the CVA and
    dates nothing, as IEG prints it once below however many cards. The heading
    names the year, or the 1 January one of the two runs from, then what
    :func:`detect_published_year` finds. A day in the middle of an earlier
    year names none: the figure just has not moved since.
    """
    heads = [
        (match.start(), day)
        for match in (heading.finditer(page) if heading else ())
        if (day := named_day(match)) is not None
    ]
    # A labelled CVD out of its window falls through to the scan in parse_cvd
    # rather than riding straight out.
    cvd = _billed(page, _CVD, heads, year, (_MIN_PLAUSIBLE_CVD, _MAX_PLAUSIBLE_CVD))
    cva, fse = (_billed(page, figure, heads, year) for figure in (_CVA, _FSE))
    days = [figure.since for figure in (cvd, cva) if figure is not None]
    naming = [figure.headed for figure in (cvd, cva) if figure is not None]
    naming += [day for day in days if (day.month, day.day) == (1, 1)]
    year = max((day.year for day in naming if near_today(day)), default=year)
    year = year or detect_published_year(page)
    since = max(days, default=date.min)
    dated = near_today(since) and since.year >= (year or belgian_today().year)
    return Card(
        cvd=None if cvd is None else cvd.amount,
        cva=None if cva is None else cva.amount,
        fse=None if fse is None else fse.amount,
        year=since.year if dated else year,
        since=since if dated else None,
    )


def card_label(prefix: str, year: int | None) -> str:
    """``prefix`` and the ``year`` of the card, saying so when the page states
    none and the clock stands in for it."""
    if year is None:
        return f"{prefix} {belgian_today().year} (page states no year)"
    return f"{prefix} {year}"


def build_tariff(
    *,
    utility_id: str,
    cvd: float,
    source_url: str,
    publication_label: str,
    year: int | None,
    cva: float,
    fse: float,
    vat_rate: float,
    valid_from: date | None = None,
) -> WaterTariff:
    """Build a Walloon :class:`WaterTariff` from the parsed CVD.

    Materialises the redevance as ``20·CVD + 30·CVA``, the CVA and FSE
    being what :func:`spge_components` read off the card and ``vat_rate``
    what :func:`stated_vat_rate` did. ``year`` is ``None`` when the page
    states none, and the clock's then. ``valid_from`` dates a rate that took
    effect inside it; it defaults to 1 January, which is when the CWaPE
    cards normally turn over. A card dated last year, a page not yet updated
    in January, stands until 31 March like every other utility's, rather
    than counting as stale from the first day of the year.
    """
    if not _MIN_PLAUSIBLE_CVD <= cvd <= _MAX_PLAUSIBLE_CVD:
        # The shared page scan applies this window; the four extractors
        # that read the CVD off their own table did not, and a zero cell
        # went out as a card whose cost sensors then showed nothing.
        raise ExtractorError(
            f"{utility_id} CVD {cvd} is outside [{_MIN_PLAUSIBLE_CVD}, {_MAX_PLAUSIBLE_CVD}]"
        )
    this_year = belgian_today().year
    year = year or this_year
    redevance = 20.0 * cvd + 30.0 * cva
    tariff = WaterTariff(
        utility=utility_id,
        region=REGION_WALLONIA,
        valid_from=valid_from or date(year, 1, 1),
        valid_until=date(year, 12, 31),
        publication_label=publication_label,
        source_url=source_url,
        yearly_fixed_fee=redevance,
        cvd_eur_per_m3=cvd,
        cva_eur_per_m3=cva,
        fse_eur_per_m3=fse,
        vat_rate=vat_rate,
    )
    return carry_prior_year_card(tariff, this_year)


def parse_tariff(
    html: str,
    *,
    utility_id: str,
    source_url: str,
    label_prefix: str,
    heading: re.Pattern[str] | None = None,
    year: int | None = None,
) -> WaterTariff:
    """One-call parser for any of the small Walloon intercommunales, whose page
    heads its card with ``heading`` if it does."""
    page = page_text(html)
    card = read_card(page, heading, year)
    cva, fse = spge_components(cva=card.cva, fse=card.fse, label=utility_id)
    return build_tariff(
        utility_id=utility_id,
        cvd=parse_cvd(page, card),
        source_url=source_url,
        publication_label=card_label(label_prefix, card.year),
        year=card.year,
        cva=cva,
        fse=fse,
        vat_rate=stated_vat_rate(page, label=utility_id),
        valid_from=card.since,
    )


async def fetch_tariff(
    session: aiohttp.ClientSession,
    *,
    utility_id: str,
    source_url: str,
    label_prefix: str,
    heading: re.Pattern[str] | None,
) -> WaterTariff:
    """Async fetch + parse for a small-Walloon utility."""
    return await fetch_and_parse(
        session,
        source_url,
        parse_tariff,
        utility_id=utility_id,
        source_url=source_url,
        label_prefix=label_prefix,
        heading=heading,
    )


def build_extractor(
    *,
    utility_id: str,
    label: str,
    source_url: str,
    publication_label_prefix: str,
    heading: re.Pattern[str] | None = None,
) -> WaterExtractor:
    """Return a fully-wired :class:`WaterExtractor` for a small-Walloon utility."""

    async def _fetch(session: aiohttp.ClientSession) -> WaterTariff:
        return await fetch_tariff(
            session,
            utility_id=utility_id,
            source_url=source_url,
            label_prefix=publication_label_prefix,
            heading=heading,
        )

    return WaterExtractor(
        id=utility_id,
        label=label,
        region=REGION_WALLONIA,
        fetch=_fetch,
    )
