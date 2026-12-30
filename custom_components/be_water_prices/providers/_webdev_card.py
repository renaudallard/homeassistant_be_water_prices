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


"""The three-field tariff card two Walloon operators publish.

IDEN and CIESAC run the same WebDev site, whose ``Tarification.awp``
carries the card as three read-only form fields, each under its own
heading::

    Depuis le 1er avril 2026 :  Coût-Vérité à la Distribution    [3,5000 €/m³]
    Depuis le 1er janvier 2026 : Coût-Vérité à l'Assainissement  [2,7480 €/m³]
    Depuis le 1er janvier 2026 : Fonds Social de l'Eau         [0,0340 €/m³]

The three headings move on their own, so the card is the one in force
since the newest of them. A December page already showing next year's CVA
is next year's card, not this year's.
"""

from __future__ import annotations

import re
from datetime import date

from ..const import DEFAULT_VAT_RATE
from ._html import parse_page
from ._pdf import to_float
from ._walloon_simple import FR_MONTHS, build_tariff, spge_components
from .base import ExtractorError, WaterTariff, belgian_today

# The three rates sit in readonly <input> fields, so they are attributes
# rather than text and get_text() drops them. Inline each value where the
# input stands, then the labels and the values read in document order.
# The tag stops at the next "<" as well as at its own ">". Searched for a
# value in the same pattern, every "<input" on a page with no ">" after it
# read the rest of the page, which costs the square of its length.
_INPUT_RE = re.compile(r"<input\b([^<>]*+)>", re.IGNORECASE)
_VALUE_RE = re.compile(r"\bvalue\s*=\s*\"([^\"]*)\"", re.IGNORECASE)
_VALUE_OPEN = "‹"
_VALUE_CLOSE = "›"

# "Depuis le 1er avril 2026 :", the heading right above each label.
_SINCE = r"Depuis\s+le\s+(\d{1,2})\s?(?:er)?\s+([^\W\d]{3,9})\s+(20\d\d)\s*:"


def _field_re(label: str) -> re.Pattern[str]:
    """A heading, its label and the value in the field after them.

    The page wraps each initial in <strong>, so the rendered text reads
    "C oût- V érité à la D istribution". ``label`` is the tail of the word
    that survives that split, and the value has to follow within one field
    so the explanatory section further down cannot supply it.
    """
    return re.compile(
        rf"{_SINCE}[^:{_VALUE_OPEN}]{{0,60}}{label}"
        rf"[^{_VALUE_OPEN}]{{0,40}}{_VALUE_OPEN}\s*(\d+,\d{{3,5}})"
    )


_FIELDS = {
    "CVD": _field_re("istribution"),
    "CVA": _field_re("ssainissement"),
    "FSE": _field_re(r"ocial de l.\s*E\s*au"),
}


# The usual ways to name VAT. The site sets initials in tags of their own,
# and get_text() puts a space around each: "T . V . A .", "T axe sur la V
# aleur A joutée". "TTC" is a price with VAT, which these figures are not. The
# spaced initials are held to one case, for "le prix HT va" and "la TV a".
_GAP = r"[\W_]{0,4}"
_VAT_NAMED_RE = re.compile(
    rf"(?-i:TVA|TTC|\bT{_GAP}(?:V{_GAP}A|T{_GAP}C)(?![A-Za-z])"
    rf"|\bh?t{_GAP}(?:v{_GAP}ac?|t{_GAP}c)(?![a-z]))"
    rf"|\bh?t\.?(?:v\.?ac?|t\.?c)(?![a-z])"
    rf"|\bv{_GAP}aleur{_GAP}a{_GAP}jout|\bt{_GAP}axes?{_GAP}c{_GAP}ompris"
    rf"|\bv\.?a\.?t(?![a-z])|\bvalue{_GAP}added",
    re.IGNORECASE,
)


def _inlined(field: re.Match[str]) -> str:
    """An input as its value between the markers, one with no value as it was."""
    value = _VALUE_RE.search(field.group(1))
    if value is None:
        return field.group(0)
    return f" {_VALUE_OPEN}{value.group(1)}{_VALUE_CLOSE} "


def _text_with_field_values(html: str) -> str:
    """The page's text with each input's value inlined where the input sits."""
    inlined = _INPUT_RE.sub(_inlined, html)
    soup = parse_page(inlined)
    for tag in soup(["script", "style"]):
        tag.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True))


def _field(text: str, name: str, *, label: str, source_url: str) -> tuple[float, date]:
    """One figure and the day its heading says it runs from."""
    match = _FIELDS[name].search(text)
    if match is None:
        raise ExtractorError(f"could not locate {label}'s {name} on {source_url}")
    day, month, year, amount = match.groups()
    try:
        since = date(int(year), FR_MONTHS[month.lower()], int(day))
    except (KeyError, ValueError) as err:
        raise ExtractorError(
            f"{label}'s {name} is dated {day} {month} {year}, which is no day"
        ) from err
    return to_float(amount), since


def parse_card(
    html: str, *, utility_id: str, label: str, source_url: str, label_prefix: str
) -> WaterTariff:
    """Parse the card one of these sites prints."""
    text = _text_with_field_values(html)
    figures = {name: _field(text, name, label=label, source_url=source_url) for name in _FIELDS}
    since = max(day for _, day in figures.values())
    if since.year > belgian_today().year + 1:
        raise ExtractorError(f"{label} dates its card {since}, more than a year ahead")
    cva, fse = spge_components(cva=figures["CVA"][0], fse=figures["FSE"][0], label=utility_id)
    # Neither tariff page ever named VAT, so 6 % is assumed, the rate on both
    # sites' invoice pages. A rate that turns up here may be a fee's and not
    # water's, so it is not read but looked at.
    if _VAT_NAMED_RE.search(text):
        raise ExtractorError(f"{label}'s tariff page names VAT, which it never did: check its rate")
    return build_tariff(
        utility_id=utility_id,
        cvd=figures["CVD"][0],
        source_url=source_url,
        publication_label=f"{label_prefix} {since.year}",
        year=since.year,
        cva=cva,
        fse=fse,
        vat_rate=DEFAULT_VAT_RATE,
        valid_from=since,
    )
