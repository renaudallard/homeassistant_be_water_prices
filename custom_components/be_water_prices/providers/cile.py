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

import aiohttp
from bs4 import BeautifulSoup, Tag

from ..const import REGION_WALLONIA
from ._html import extract_amounts, fetch_and_parse
from ._walloon_simple import (
    build_tariff,
    card_dates,
    detect_published_year,
    spge_components,
    stated_vat_rate,
)
from .base import ExtractorError, WaterExtractor, WaterTariff

UTILITY_ID = "cile"
LABEL = "CILE"
SOURCE_URL = "https://www.cile.be/facturation/le-prix-de-leau"


def _headings(table: Tag) -> list[str]:
    """The cells of the table's first row."""
    head = table.find("tr")
    if not isinstance(head, Tag):
        return []
    return [c.get_text(" ", strip=True) for c in head.find_all(["td", "th"])]


def _value_column(cells: list[str], year: int) -> int:
    """The column whose heading names ``year``, else the only one there is.

    The table has one value column today. Should a comparison column
    appear, "new | old" or "old | new", the last cell is the right one
    only half the time; the heading that carries the year is not. Falling
    back to the last column across a two-column table was a coin toss on
    which year the household got billed, so a table this cannot place the
    year in is refused instead.
    """
    for index, cell in enumerate(cells):
        if index > 0 and str(year) in cell:
            return index
    if len(cells) > 2:
        raise ExtractorError(
            f"CILE's table has {len(cells) - 1} value columns and none of them names "
            f"{year}; refusing to guess which year the household is billed at"
        )
    return -1


def _row_amount(table: Tag, row_label: str, column: int = -1) -> float | None:
    needle = row_label.lower()
    for tr in table.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        if len(cells) < 2 or column >= len(cells):
            continue
        if needle in cells[0].lower():
            amounts = extract_amounts(cells[column])
            if amounts:
                return amounts[0]
    return None


def parse_tariff(html: str, year: int | None = None) -> WaterTariff:
    """Parse a captured ``cile.be/facturation/le-prix-de-leau`` page."""
    soup = BeautifulSoup(html, "html.parser")
    if soup.find("table") is None:
        raise ExtractorError("could not locate CILE tariff table")
    tables = [t for t in soup.find_all("table") if _row_amount(t, "c.v.d") is not None]
    if not tables:
        raise ExtractorError("could not find CILE CVD row")

    # The table is headed "Tarif au 1er janvier YYYY": date the card from
    # that rather than the clock, so a page still on last year's card in
    # January looks stale instead of being relabelled as this year's. The
    # rest of the page, whose alerts are dated too, counts only when the
    # table names no year.
    text = soup.get_text(" ", strip=True)
    headings = " ".join(cell for t in tables for cell in _headings(t))
    named = year or detect_published_year(headings)
    if named is None:
        named, since = card_dates(headings, None)
        if since is None:
            named = detect_published_year(text) or named
    table = tables[0]
    if len(tables) > 1:
        dated = [t for t in tables if str(named) in " ".join(_headings(t))]
        if len(dated) != 1:
            raise ExtractorError(f"CILE shows {len(tables)} tariff tables and not one for {named}")
        table = dated[0]
    cells = _headings(table)
    column = _value_column(cells, named)
    target, since = card_dates(cells[column] if cells else "", named)

    cvd = _row_amount(table, "c.v.d", column)
    if cvd is None:
        raise ExtractorError("could not find CILE CVD row")

    cva, fse = spge_components(
        cva=_row_amount(table, "c.v.a", column),
        fse=_row_amount(table, "fonds social", column),
        label="CILE",
    )

    return build_tariff(
        utility_id=UTILITY_ID,
        cvd=cvd,
        source_url=SOURCE_URL,
        publication_label=f"CILE prix de l'eau {target}",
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
