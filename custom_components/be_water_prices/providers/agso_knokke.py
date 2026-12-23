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

"""AGSO Knokke-Heist -- water utility for the single Knokke-Heist commune (~33 k pop).

Source: https://www.agsoknokke-heist.be/waterbedrijf/tarieven/tarieven-kleinverbruikers

The page exposes two tables side-by-side, one for the previous year
and one for the current year; the next-year section is introduced by a
``Wijziging per 1 januari <YYYY>`` heading. Each table follows the
canonical "Integrale waterprijs" layout::

    Tariefschijf       | Basis (huishoudelijk) | comfort | tot 1.000m³ | >1.000m³ | Vast recht | Korting/dom
    Drinkwater         | € 2,3295              | € 4,6590| € 2,7073    | € 2,1658 | € 50,00    | -€ 10,00
    Afvoer afvalwater  | € 1,9572              | € 3,9144| € 2,2173    | € 2,2173 | € 30,00    | -€ 6,00
    Zuivering afvalwater| € 1,7019             | € 3,4038| € 1,9281    | € 1,9281 | € 20,00    | -€ 4,00
    Integrale prijs ex-BTW | €5,9886           | ...

Picks the table the page labels with the year asked for, or, when every
table carries a heading with a year, the newest that has already started.
When one does not, or none of the dated tables has started yet, the table
whose "Integrale waterprijs" total is the highest is taken as the current
one, since operators only ever index up year-on-year.

Stores all three components separately (drinkwater + afvoer +
zuivering) the way Pidpa does, so the ``basis_rate`` /
``sewerage_rate`` sensors decompose cleanly. The vastrecht and the
korting per resident come from the last two columns, each leg's
held to the total the integrale row prints.
"""

from __future__ import annotations

import logging
import re

import aiohttp
from bs4 import Tag
from bs4.element import PageElement

from ..const import REGION_FLANDERS
from ._flanders import build_flanders_tariff, leg_total
from ._html import extract_amounts, fetch_and_parse, parse_page, table_rows
from .base import (
    ExtractorError,
    WaterExtractor,
    WaterTariff,
    belgian_today,
    carry_prior_year_card,
    vat_from_pair,
)

_LOGGER = logging.getLogger(__name__)

UTILITY_ID = "agso_knokke"
LABEL = "AGSO Knokke-Heist"
SOURCE_URL = "https://www.agsoknokke-heist.be/waterbedrijf/tarieven/tarieven-kleinverbruikers"


def _row_first_amount(rows: list[list[str]], row_label: str, column: int = 1) -> float | None:
    """Return the amount in ``column`` (the basis column by default) for the
    row whose first cell contains ``row_label`` (case-insensitive substring
    match).
    """
    needle = row_label.lower()
    for cells in rows:
        if len(cells) <= column:
            continue
        if needle in cells[0].lower():
            amounts = extract_amounts(cells[column])
            if amounts:
                return amounts[0]
    return None


def _table_integrale_basis(rows: list[list[str]]) -> float | None:
    """Return the integrale basis ex-BTW total used to rank tables."""
    return _row_first_amount(rows, "integrale")


def _parse_one(rows: list[list[str]], year: int) -> WaterTariff | None:
    drinkwater = _row_first_amount(rows, "drinkwater")
    afvoer = _row_first_amount(rows, "afvoer")
    zuivering = _row_first_amount(rows, "zuivering")
    if drinkwater is None or afvoer is None or zuivering is None:
        return None
    # The page prints the comforttarief right next to the basis column.
    # Reading it and holding it to the VMM 2x rule is what tells a column
    # reorder, an inserted incl-BTW column or a swapped cell from a real
    # rate: read by position alone, a swap shipped twice the drinkwater
    # rate with no error. The sanering comfort rates are still derived.
    comfort = _row_first_amount(rows, "drinkwater", column=2)
    if comfort is None:
        raise ExtractorError("AGSO Knokke drinkwater row carries no comforttarief cell")
    if abs(comfort - 2.0 * drinkwater) > 0.01:
        raise ExtractorError(
            f"AGSO Knokke comforttarief {comfort} is not 2× basistarief {drinkwater} (VMM 2× rule)"
        )
    # The page adds the three legs up itself, in the row this module
    # already reads to rank the tables. Checking against it costs nothing
    # and is the one guard that does not go stale: the 2x rule holds just
    # as well when a cell has been read from the wrong column, and a
    # Flanders-wide constant would have to be re-pinned every January.
    integrale = _table_integrale_basis(rows)
    if integrale is not None and abs(drinkwater + afvoer + zuivering - integrale) > 0.0001:
        raise ExtractorError(
            f"AGSO Knokke rows {drinkwater} + {afvoer} + {zuivering} do not add up to the "
            f"integrale waterprijs {integrale} the page prints"
        )
    # The vastrecht and the korting per resident sit in the last two
    # columns of each leg's row, the korting signed.
    fixed: list[float] = []
    for column, name in ((5, "vastrecht"), (6, "korting")):
        cells = [
            _row_first_amount(rows, row, column)
            for row in ("drinkwater", "afvoer", "zuivering", "integrale")
        ]
        amounts = [abs(cell) for cell in cells if cell is not None]
        if len(amounts) != 4:
            raise ExtractorError(f"AGSO Knokke table carries no {name} column")
        fixed.append(leg_total(UTILITY_ID, year, name, amounts[:3], amounts[3]))
    vastrecht, korting = fixed
    # The "Incl. BTW" row under the integrale one prints the vastrecht with
    # VAT, which gives the rate the card bills.
    with_vat = _row_first_amount(rows, "incl", 5)
    if with_vat is None:
        raise ExtractorError("AGSO Knokke table carries no VAT-inclusive vastrecht")
    return build_flanders_tariff(
        utility_id=UTILITY_ID,
        year=year,
        publication_label=f"AGSO Knokke-Heist tarieven {year}",
        source_url=SOURCE_URL,
        basis=drinkwater,
        comfort=comfort,
        vastrecht=vastrecht,
        korting=korting,
        vat_rate=vat_from_pair("AGSO Knokke", vastrecht, with_vat),
        sanering_gemeentelijk=afvoer,
        sanering_bovengemeentelijk=zuivering,
    )


# Each table is introduced by its own heading. The page has used
# "OVERZICHT TARIEVEN 2025", "OVERZICHT TARIEVEN&nbsp; PER 1/1/2026" and
# "Wijziging per 1 januari 2026" within a year, so the wording and the way
# the day is written are left open. Matched from the start of its line, as
# a sentence can name a year too.
_YEAR_HEADING_RE = re.compile(
    r"\s*(?:OVERZICHT|WIJZIGING|TARIEVEN)\b[^\d]{0,40}"
    r"(?:\d{1,2}(?:\s?[/.-]\s?\d{1,2}\s?[/.-]\s?|\s+[a-z]{3,9}\s+))?(20\d\d)\b",
    re.IGNORECASE,
)


def _dated_tables(page: Tag) -> list[tuple[int | None, Tag]]:
    """Every table with the year of the nearest heading above it, if one dates it.

    A heading dates no table past the first below it: read for the next one
    too, it handed a reworded heading's table the older year and served last
    year's card as the newest.
    """
    dated: list[tuple[int | None, Tag]] = []
    year: int | None = None
    todo: list[tuple[PageElement, bool]] = [(page, False)]
    while todo:
        node, in_table = todo.pop()
        if isinstance(node, Tag):
            if node.name == "table":
                dated.append((year, node))
                in_table = True
            todo.extend((child, in_table) for child in reversed(node.contents))
        elif in_table:
            year = None
        elif match := _YEAR_HEADING_RE.match(str(node)):
            year = int(match.group(1))
    return dated


def parse_tariff(html: str, year: int | None = None) -> WaterTariff:
    """Parse a captured AGSO Knokke-Heist tarieven page."""
    tables = _dated_tables(parse_page(html))
    if not tables:
        raise ExtractorError("could not locate AGSO Knokke tariff tables")

    ranked: list[tuple[float, int | None, list[list[str]]]] = []
    for own_year, table in tables:
        rows = table_rows(table)
        score = _table_integrale_basis(rows)
        if score is not None:
            ranked.append((score, own_year, rows))
    if not ranked:
        raise ExtractorError("none of the AGSO Knokke tables carry an Integrale waterprijs row")

    target = year or belgian_today().year
    # Prefer the table the page itself labels with the year we want, then
    # the newest one that has already started. Picking by price instead
    # meant a page publishing next year's card early was read as this
    # year's, which also stopped the stale-snapshot check ever firing:
    # the year was stamped from the clock, so it always looked current.
    # The second only when every table is dated, though: one whose heading
    # no longer reads as a year is as likely the newest card as any, and
    # dating the rest around it served the older card as the newest.
    known = [y for _, y, _ in ranked if y is not None]
    chosen_year = target
    if target not in known and len(known) == len(ranked):
        chosen_year = max((y for y in known if y <= target), default=target)
    chosen = next((rows for _, y, rows in ranked if y == chosen_year), None)
    if len({score for score, y, _ in ranked if y == chosen_year}) > 1:
        # A rate changed halfway through the year, or a table left behind.
        raise ExtractorError(f"AGSO Knokke shows two different tables for {chosen_year}")
    if chosen is None:
        # Not every table is dated: fall back to the highest integrale
        # basis, since the operator only ever indexes up year on year.
        _, own_year, chosen = max(ranked, key=lambda card: card[0])
        # Stamping the clock's year on it made a card published early read
        # as this year's, and stopped the staleness check ever firing,
        # because the stamp always looked current. If the table the price
        # picked does carry a heading, that is the year it is, whatever
        # its neighbours are missing.
        if own_year is not None:
            chosen_year = own_year
        elif known:
            # An undated table is at most the year after the newest dated
            # one beside it. The clock's year stamped last year's card as
            # the new one every January the operator was late, so it was
            # never carried and never turned stale.
            chosen_year = min(max(known) + 1, target)
        else:
            # Nothing on the page carries a year to place it against, so
            # the clock's year is the only reading left.
            chosen_year = target
        if chosen_year > target and year is None:
            raise ExtractorError(
                f"AGSO Knokke's dearest table is dated {chosen_year}, ahead of {target}, "
                "and its neighbours carry no heading to place it against"
            )

    parsed = _parse_one(chosen, chosen_year)
    if parsed is None:
        raise ExtractorError(
            "AGSO Knokke chosen table missing drinkwater / afvoer / zuivering rows"
        )
    return carry_prior_year_card(parsed, target)


async def fetch(session: aiohttp.ClientSession) -> WaterTariff:
    return await fetch_and_parse(session, SOURCE_URL, parse_tariff)


EXTRACTOR = WaterExtractor(
    id=UTILITY_ID,
    label=LABEL,
    region=REGION_FLANDERS,
    fetch=fetch,
)
