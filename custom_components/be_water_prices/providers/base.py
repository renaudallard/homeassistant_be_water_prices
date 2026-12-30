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

"""Per-utility extractor protocol and shared dataclasses.

Each utility module under ``providers/`` exposes a top-level
``EXTRACTOR: WaterExtractor`` whose ``fetch`` callable returns one
:class:`WaterTariff`. The coordinator combines that with the user's
configured consumption / household size to produce the projected annual
cost. No EUR values live in Python source -- everything in
:class:`WaterTariff` comes from a live fetch of the utility's own
publication, bar the CVDs transcribed by hand from a card that is only a
picture or a scan (:mod:`aiec`, :mod:`saint_leger`).

All EUR figures stored in :class:`WaterTariff` are **ex-VAT**.
``vat_rate`` carries the rate the card states, or that its ex-VAT and
VAT-inclusive figures give, so the cost engine can re-apply it once at
the end. On a Walloon card it is the one the law sets, put there by the
coordinator, since a page can print another beside a fee; what the page
prints is in ``printed_vat_rates``. Utilities that publish VAT-incl numbers (VIVAQUA does) divide by
``1 + vat_rate`` at parse time.
"""

from __future__ import annotations

import dataclasses
import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo

from ..const import DEFAULT_VAT_RATE

if TYPE_CHECKING:
    import aiohttp

_LOGGER = logging.getLogger(__name__)

# Resolved once, at import: the registry is built off the event loop, and
# the lookup reads the zone file.
_BELGIUM = ZoneInfo("Europe/Brussels")


def belgian_today() -> date:
    """Today's date in Belgium, whatever zone the process clock is in.

    The operators turn their cards over on the Belgian calendar, and the
    coordinator judges a card by Home Assistant's own date. date.today()
    follows the process clock instead, which Home Assistant never moves to
    its configured zone: in a container started without TZ it runs on UTC,
    so for the first hour of 1 January every extractor still asked for
    last year's card, and the coordinator found it stale on arrival.
    """
    return datetime.now(_BELGIUM).date()


@dataclass(frozen=True, kw_only=True)
class WaterTariff:
    """One year's worth of tariff data for one utility."""

    utility: str
    region: str  # see const.REGIONS
    valid_from: date
    valid_until: date | None
    publication_label: str
    source_url: str

    yearly_fixed_fee: float  # EUR/year, ex-VAT
    # Flanders applies a per-resident discount on the vastrecht (-10 EUR per
    # gedomicilieerde, max 5 persons). Other regions leave at 0.
    yearly_fixed_fee_per_resident_discount: float = 0.0

    # Volumetric components (EUR/m³, ex-VAT). Shape differs by region:
    #   Flanders : basis (block 1) + comfort (block 2)
    #   Brussels : linear single rate (basis = comfort = None)
    #   Wallonia : linear single rate via cvd_eur_per_m3 + national CVA + FSE;
    #              tier math (50 % CVD on the first 30 m³) lives in pricing
    basis_eur_per_m3: float | None = None
    comfort_eur_per_m3: float | None = None
    linear_eur_per_m3: float | None = None

    # Sewerage / wastewater (EUR/m³, ex-VAT). Names follow the regional
    # vocabulary; only the ones relevant to the utility's region are non-zero.
    sanering_bovengemeentelijk_eur_per_m3: float = 0.0  # Flanders, to Aquafin
    sanering_gemeentelijk_eur_per_m3: float = 0.0  # Flanders, to commune
    cvd_eur_per_m3: float = 0.0  # Wallonia, per-distributor
    cva_eur_per_m3: float = 0.0  # Wallonia, flat SPGE figure the page prints
    fse_eur_per_m3: float = 0.0  # Wallonia, national (Fonds Social de l'Eau)

    # Brussels pays a household with BIM status a yearly intervention
    # sociale: one figure for the first person and one for each further
    # person (EUR/year, not subject to VAT). Other regions leave at 0.
    social_intervention_first_person: float = 0.0
    social_intervention_per_extra_person: float = 0.0

    vat_rate: float = DEFAULT_VAT_RATE
    # Every rate a Walloon page prints beside the word VAT, for the daily
    # live check to hold against the law. Never billed, compared or stored.
    printed_vat_rates: tuple[float, ...] = dataclasses.field(default=(), compare=False)


if TYPE_CHECKING:
    WaterTariffFetcher = Callable[[aiohttp.ClientSession], Awaitable[WaterTariff]]
    CommuneFetcher = Callable[[aiohttp.ClientSession, str], Awaitable[WaterTariff]]
    CommuneLister = Callable[[aiohttp.ClientSession], Awaitable[tuple["CommuneOption", ...]]]
    CommuneForPostcode = Callable[[str], str | None]


@dataclass(frozen=True, kw_only=True)
class CommuneOption:
    """One commune the user can pick for a per-commune utility."""

    id: str  # opaque utility-internal identifier (GUID, integer, name)
    label: str  # human-readable, typically "<postcode> - <commune>"


@dataclass(frozen=True, kw_only=True)
class WaterExtractor:
    """Registry entry for one utility.

    Per-commune utilities (where saneringsbijdragen vary commune-by-
    commune within the same operator -- De Watergroep, Farys,
    Water-link) set ``list_communes`` and ``fetch_for_commune``. The
    coordinator routes through ``fetch_for_commune`` when the user
    picks a commune in the OptionsFlow; ``fetch`` remains the default
    fallback (used for the "no commune configured" path and for the
    daily live_check).
    """

    id: str
    label: str
    region: str
    fetch: WaterTariffFetcher
    fetch_for_commune: CommuneFetcher | None = None
    list_communes: CommuneLister | None = None
    # Some postcodes inside a per-commune operator's area are not billed at
    # its default commune's rate. Water-link's card puts 2070 in the ring
    # group, not in Antwerpen, and a household that never opened the
    # dropdown was billed 66 EUR a year too little. Where an operator can
    # say which commune a postcode belongs to, the config flow pre-selects
    # it instead of leaving the default to stand in silence.
    commune_for_postcode: CommuneForPostcode | None = None

    @property
    def supports_communes(self) -> bool:
        return self.fetch_for_commune is not None and self.list_communes is not None


class WaterExtractorProtocol(Protocol):
    """Each utility module must expose a top-level ``EXTRACTOR`` of this shape."""

    EXTRACTOR: WaterExtractor


class ExtractorError(Exception):
    """Raised when a utility's source cannot be fetched or parsed."""


class TransientFetchError(ExtractorError):
    """A fetch failed for an infrastructure reason rather than a content one.

    Network timeouts, connection resets, HTTP 5xx / 429 responses and a bot
    check sent in place of a page are upstream hiccups that usually clear on
    a retry; they do not mean the parser or the published page has changed.
    The live-check classifies these separately so a brief outage does not
    open a false GitHub issue (see ``scripts/live_check.py``). It subclasses
    :class:`ExtractorError` so existing ``except ExtractorError`` callers
    keep treating it as a fetch failure.
    """


class PageNotFound(ExtractorError):
    """The server says there is no such page or file (HTTP 404 or 410)."""


class CardNotPublished(ExtractorError):
    """The operator has put up no card for the year asked for, or one it
    says itself is not complete.

    Told apart from a card that is there and cannot be read: only the first
    is what last year's card stands in for, see :func:`newest_published`.
    """


# The most a VAT rate a card gives can be. Belgium's standard rate is 21 %;
# anything above is a misread, and a rate of zero is not a rate.
_MAX_VAT_RATE = 0.25


def vat_from_percent(label: str, percent: float) -> float:
    """The VAT rate a card states as a percentage, as a fraction."""
    rate = round(percent / 100.0, 4)
    if not 0.0 < rate <= _MAX_VAT_RATE:
        raise ExtractorError(f"{label} states a VAT rate of {percent} %, which is not one")
    return rate


def vat_from_pair(label: str, ex_vat: float, with_vat: float) -> float:
    """The VAT rate a card's ex-VAT figure and its VAT-inclusive twin give.

    A twin is rounded to the cent, a sum of three legs' to a cent and a
    half, so a whole percentage within that is the rate: a vastrecht of
    104,17 and its 110,43 give 6,01 %.
    """
    if ex_vat <= 0:
        raise ExtractorError(f"{label} prints {ex_vat} ex-VAT, which gives no VAT rate")
    percent = (with_vat / ex_vat - 1.0) * 100.0
    whole = round(percent)
    if abs(ex_vat * (1.0 + whole / 100.0) - with_vat) <= 0.0151:
        percent = whole
    return vat_from_percent(label, percent)


def finite_figure(value: object) -> float | None:
    """A JSON number as a finite float, or None for anything else: a bool,
    a string, NaN, an infinity, or an integer of 309 digits or more, which
    no float holds and which math.isfinite raises OverflowError on."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _stored_fields() -> dict[str, Any]:
    """The fields that make a card what it is, with their types."""
    return {f.name: f.type for f in dataclasses.fields(WaterTariff) if f.compare}


def tariff_to_dict(tariff: WaterTariff) -> dict[str, Any]:
    """The tariff as JSON-ready values, its dates as ISO strings.

    What the card archive writes for a month and what its reader gets
    back, so the two cannot drift apart.
    """
    out: dict[str, Any] = {name: getattr(tariff, name) for name in _stored_fields()}
    out["valid_from"] = tariff.valid_from.isoformat()
    out["valid_until"] = None if tariff.valid_until is None else tariff.valid_until.isoformat()
    return out


def tariff_from_dict(data: Mapping[str, Any]) -> WaterTariff:
    """The inverse of :func:`tariff_to_dict`. Keys the dataclass has no
    field for are ignored, so a stored row can carry its own metadata
    beside the tariff.

    Raises ValueError for a text that is no string and a rate or fee that
    is no finite number. Read from the card archive, such a card was served
    and held: a NaN priced the year as NaN and came back from the Store as
    null, and a string or an integer no float holds raised out of every
    refresh while the utility was down.
    """
    fields = _stored_fields()
    values: dict[str, Any] = {k: v for k, v in data.items() if k in fields}
    for name, value in values.items():
        kind = fields[name]
        if kind == "str" and not isinstance(value, str):
            raise ValueError(f"{name} is no text")
        if kind in ("float", "float | None") and not (value is None and kind != "float"):
            figure = finite_figure(value)
            if figure is None:
                raise ValueError(f"{name} is no finite number")
            values[name] = figure
    values["valid_from"] = date.fromisoformat(values["valid_from"])
    until = values.get("valid_until")
    values["valid_until"] = None if until is None else date.fromisoformat(until)
    return WaterTariff(**values)


def carry_prior_year_card(tariff: WaterTariff, target_year: int) -> WaterTariff:
    """Let last year's card stand in until 31 March of ``target_year``.

    Publishers run weeks late in January, and every extractor serves the
    prior card in that window rather than going blank. Served with its
    own 31 December it counted as stale from the first day of the year,
    so the Repair card stood for however long the utility took. The
    grace period ends on 31 March, after which staleness is real. An
    older card gets none: that is no publisher running late.
    """
    if tariff.valid_from.year != target_year - 1:
        return tariff
    return dataclasses.replace(tariff, valid_until=_grace_end(target_year))


def _grace_end(year: int) -> date:
    return date(year, 3, 31)


async def newest_published[T](label: str, read: Callable[[int], Awaitable[T]]) -> T:
    """What ``read`` makes of this year's card, or of last year's until 31
    March while this year's is not out.

    ``read`` raises :class:`CardNotPublished` for a year with no card. Any
    other failure is raised as it is: a card that is up and does not parse
    is a parser to fix, and last year's in its place kept every sensor, the
    Repair and the live check quiet about it for three months. The entry
    keeps the card it holds either way. After 31 March last year's card is
    no answer to anything.
    """
    today = belgian_today()
    try:
        return await read(today.year)
    except CardNotPublished:
        if today > _grace_end(today.year):
            raise
        _LOGGER.info("%s has no %d card yet; trying %d", label, today.year, today.year - 1)
    return await read(today.year - 1)


def in_force_on(tariff: WaterTariff, day: date) -> bool:
    """Whether ``tariff`` is the card of ``day`` by its own dates.

    The grace :func:`carry_prior_year_card` adds is left out: last year's
    card may stand in for a January day, but it is not that day's card.
    """
    until = tariff.valid_until
    if until is not None and tariff.valid_from.year < until.year:
        until = min(until, date(tariff.valid_from.year, 12, 31))
    return tariff.valid_from <= day and (until is None or day <= until)


async def refuse_a_dropped_commune(
    label: str, listing: Awaitable[tuple[CommuneOption, ...]], commune: str
) -> None:
    """Raise when ``listing`` no longer offers ``commune``.

    Asked once a commune's card could not be had: an id the operator dropped
    fails the way an outage or a year not out yet does, and no retry helps
    it. A list that cannot be read tells nothing.
    """
    try:
        communes = await listing
    except ExtractorError:
        return
    if all(option.id != commune for option in communes):
        # The commune is not named: the message reaches the diagnostics.
        raise ExtractorError(
            f"{label} no longer lists the saved commune; choose it again in the entry's settings"
        ) from None


def relabel_with_human_commune(
    tariff: WaterTariff, *, commune_id: str, commune_label: str | None
) -> WaterTariff:
    """Swap an opaque commune id for its human label in publication_label.

    Per-commune extractors embed the commune they were called with
    inside ``publication_label`` as ``"... (<commune>)"``. Farys uses
    a numeric id (``25071``) and De Watergroep a GUID; neither makes
    sense to a human reading the diagnostics dump or the sensor
    attribute. The OptionsFlow saves the chosen commune's display
    label as ``CONF_COMMUNE_LABEL`` so the coordinator can substitute
    it back in here without changing the extractor protocol.
    """
    if not commune_label or commune_label == commune_id:
        return tariff
    needle = f"({commune_id})"
    if needle not in tariff.publication_label:
        return tariff
    return dataclasses.replace(
        tariff,
        publication_label=tariff.publication_label.replace(needle, f"({commune_label})", 1),
    )
