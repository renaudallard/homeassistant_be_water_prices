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

"""CILE -- Compagnie Intercommunale Liégeoise des Eaux.

Liège region, ~560 k inhabitants across 24 communes -- the largest
Walloon distributor after SWDE. Source:
https://www.cile.be/facturation/le-prix-de-leau

The page exposes a clean 4-row table::

    Poste            | Tarif au 1er janvier <YYYY>
    C.V.A            | 2,7480 €/m³
    C.V.D            | 3,5552 €/m³
    Fonds social     | 0,0339 €/m³
    TVA 6%           |

CVA / FSE are the SPGE flat-Wallonia figures, read off their rows and
checked by :func:`_walloon_simple.spge_components`.

Stores tariff like SWDE / inBW: ``cvd_eur_per_m3`` for the
distributor's value, ``cva_eur_per_m3`` and ``fse_eur_per_m3`` for
the national ones, and ``yearly_fixed_fee = 20·CVD + 30·CVA``
materialised from the regulator's redevance formula. The Wallonia
branch of :func:`pricing.compute_annual_cost` handles the tier math.
"""

from __future__ import annotations

import itertools
import re
from datetime import date

import aiohttp

from ..const import REGION_WALLONIA
from ._html import extract_amounts, fetch_and_parse, parse_page, table_rows
from ._walloon_simple import (
    DAY,
    TARIFS_RE,
    build_tariff,
    card_label,
    in_force,
    named_day,
    near_today,
    spge_components,
    stated_vat_rate,
)
from .base import ExtractorError, WaterExtractor, WaterTariff

UTILITY_ID = "cile"
LABEL = "CILE"
SOURCE_URL = "https://www.cile.be/facturation/le-prix-de-leau"


# What a column of the table is headed with: "Tarif au 1er janvier 2026", or
# a year alone.
_HEADING_RE = re.compile(rf"{DAY}|\b(20\d\d)\b", re.IGNORECASE)


def _dated_columns(rows: list[list[str]]) -> list[tuple[date, int]]:
    """The day each value column of a table is headed with, and the column. One
    that stands alone and undated is dated by the title of its table. A day
    beside an amount or below one, of a change to come or of the last update,
    heads nothing."""
    heads = itertools.takewhile(lambda row: not any(map(extract_amounts, row)), rows)
    dated = [
        (day, index)
        for row in heads
        for index, cell in enumerate(row)
        if (match := _HEADING_RE.search(cell)) is not None and (day := named_day(match)) is not None
    ]
    headed = [(day, index) for day, index in dated if index > 0]
    if not headed and max(len(row) for row in rows) == 2:
        return [(day, -1) for day, _ in dated]
    return headed


def _card_in_force(
    tables: list[list[list[str]]], year: int | None
) -> tuple[date | None, list[list[str]], int]:
    """The day the card in force runs from, its table and its column.

    The page has one table with one value column today. Should it show last
    year's card or the next one as well, in a second column or a table of its
    own, the heading says which is which. The last column is the right one
    only half the time, so a column no heading dates is read only when it is
    the only one.
    """
    columns = [
        (day, rows, index)
        for rows in tables
        for day, index in _dated_columns(rows)
        if near_today(day)
    ]
    chosen = in_force(columns, year)
    if chosen is None:
        if len(tables) > 1 or max(len(row) for row in tables[0]) > 2:
            raise ExtractorError(
                "CILE shows more than one card and names no year for them; "
                "refusing to guess which one the household is billed at"
            )
        return None, tables[0], -1
    since, table, column = chosen
    if any(rows != table and since in dict(_dated_columns(rows)) for rows in tables):
        raise ExtractorError(f"CILE shows two different tables for {since}")
    return since, table, column


def _row_amount(rows: list[list[str]], row_label: str, column: int = -1) -> float | None:
    needle = row_label.lower()
    for cells in rows:
        if len(cells) < 2 or column >= len(cells):
            continue
        if needle in cells[0].lower():
            amounts = extract_amounts(cells[column])
            if amounts:
                return amounts[0]
    return None


def parse_tariff(html: str, year: int | None = None) -> WaterTariff:
    """Parse a captured ``cile.be/facturation/le-prix-de-leau`` page."""
    soup = parse_page(html)
    if soup.find("table") is None:
        raise ExtractorError("could not locate CILE tariff table")
    tables = [
        rows
        for rows in map(table_rows, soup.find_all("table"))
        if _row_amount(rows, "c.v.d") is not None
    ]
    if not tables:
        raise ExtractorError("could not find CILE CVD row")

    # The table is headed "Tarif au 1er janvier YYYY": date the card from
    # that rather than the clock, so a page still on last year's card in
    # January looks stale instead of being relabelled as this year's.
    text = soup.get_text(" ", strip=True)
    since, rows, column = _card_in_force(tables, year)
    if since is None and year is None:
        # Of the rest of the page only a "Tarifs YYYY" does as well: its
        # alerts are dated too.
        days = map(named_day, TARIFS_RE.finditer(text))
        stated = in_force([(day,) for day in days if day is not None and near_today(day)])
        since = stated[0] if stated is not None else None
    target = since.year if since is not None else year

    cvd = _row_amount(rows, "c.v.d", column)
    if cvd is None:
        raise ExtractorError("could not find CILE CVD row")

    cva, fse = spge_components(
        cva=_row_amount(rows, "c.v.a", column),
        fse=_row_amount(rows, "fonds social", column),
        label="CILE",
    )

    return build_tariff(
        utility_id=UTILITY_ID,
        cvd=cvd,
        source_url=SOURCE_URL,
        publication_label=card_label("CILE prix de l'eau", target),
        year=target,
        cva=cva,
        fse=fse,
        vat_rate=stated_vat_rate(text, label="CILE"),
        valid_from=since,
    )


async def fetch(session: aiohttp.ClientSession) -> WaterTariff:
    return await fetch_and_parse(session, SOURCE_URL, parse_tariff)


EXTRACTOR = WaterExtractor(
    id=UTILITY_ID,
    label=LABEL,
    region=REGION_WALLONIA,
    fetch=fetch,
)
