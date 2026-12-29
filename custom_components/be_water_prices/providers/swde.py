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

"""SWDE -- Société wallonne des eaux.

Largest Walloon distributor: ~2.4 M inhabitants across ~200 communes,
roughly two-thirds of Wallonia's population. Publishes its own CVD
(true-cost-of-supply) on https://www.swde.be/fr/le-prix-de-leau-la-swde
and, in English, on https://www.swde.be/en/water-prices-swde.

Both pages expose the four bill components under their own ``<h3>``
headings, each followed by a ``<p>`` containing one ``<strong>`` with
the EUR value::

    <h3>1. Coût-Vérité à la Distribution (CVD)</h3>
    <p>Le CVD actuel s’élève à <strong>3,33€ / m³</strong>.</p>

    <h3>2. Coût-Vérité à l’Assainissement (CVA)</h3>
    <p>Le CVA actuel s’élève à <strong>2,888€ / m³</strong>.</p>

    <h3>3. TVA</h3>
    <p>Pour la fourniture d’eau, elle s’élève à <strong>6 %</strong>.</p>

    <h3>4. Fonds Social de l’Eau</h3>
    <p>Le Fonds Social de l’Eau actuel s’élève à <strong>0,0357 €/m³</strong>.</p>

CVA and FSE are flat-Wallonia figures set by SPGE / CWaPE, priced on
the values the page prints (see :func:`_walloon_simple.spge_components`).

The redevance (annual fixed fee) is the regulator-defined
``20·CVD + 30·CVA`` formula; we materialise it into
:attr:`WaterTariff.yearly_fixed_fee` here so the cost engine doesn't
re-derive it.

Neither page states a year, so the card is dated by the clock, and they
do not move together: on 29 December 2026 the French one was on the 2027
rates and the English one still on those of 2026. The French page is read
from January to November. In December it may be ahead, which would bill
the whole closing year at the next one's rates, so the English page is
read then.

A page left on last year's rates in January is served as this year's and
is never stale by date. Nothing detects a CVD left on last year's value.
A CVA or FSE left behind shows in the daily live check, which compares
the Walloon cards with one another.
"""

from __future__ import annotations

import aiohttp
from bs4 import BeautifulSoup, Tag

from ..const import (
    REGION_WALLONIA,
)
from ._html import extract_amounts, fetch_and_parse, own_text, parse_page
from ._pdf import fold_accents
from ._walloon_simple import build_tariff, card_label, spge_components, stated_vat_rate
from .base import ExtractorError, WaterExtractor, WaterTariff, belgian_today

UTILITY_ID = "swde"
LABEL = "SWDE"
SOURCE_URL = "https://www.swde.be/fr/le-prix-de-leau-la-swde"
# Read in December, when the French page may already be on next year's rates.
DECEMBER_URL = "https://www.swde.be/en/water-prices-swde"

# Headings that introduce each component on the page. We accent-fold
# everything before matching so a "à"/"é" re-render doesn't break us.
_CVD_HEADINGS = ("cvd", "true-cost of supply", "true cost of supply")
_CVA_HEADINGS = ("cva", "true cost of sanitation")
_FSE_HEADINGS = ("social water fund", "fonds social de l'eau", "fonds social")


def _amount_after(heading: Tag) -> float | None:
    """The first € amount inside the siblings after ``heading``.

    Taking the largest instead was tried, to serve the current rate off a
    section that prints a historic one before it, and reverted: a
    VAT-inclusive twin of the same rate is only 6 % above it and a year of
    indexation is a few percent, so no threshold separates them, and
    reading the TVAC figure makes the cost engine apply the 6 % a second
    time. An 11 EUR slip on a page shape nobody has seen is the better
    trade against billing a household 6 % over on one that is ordinary.

    Walks forward through siblings until the next heading of the same
    or higher level, so the search is bounded to one section.

    Only true siblings are walked. Walking the whole remaining document
    instead descends into the *next* section's wrapper element, whose text
    already holds that section's figures, before ever reaching its
    heading: a section with no € amount of its own would then answer with
    the following section's number.
    """
    for sibling in heading.next_siblings:
        if not isinstance(sibling, Tag):
            continue
        if sibling.name in ("h1", "h2", "h3", "h4"):
            break
        amounts = extract_amounts(sibling.get_text(" ", strip=True))
        if amounts:
            return amounts[0]
    return None


def _find_component(soup: BeautifulSoup, keywords: tuple[str, ...]) -> float | None:
    """Find the first ``<h3>`` whose text contains any of ``keywords``;
    return the first € amount in the section that follows.
    """
    for heading in soup.find_all(["h2", "h3", "h4"]):
        text = fold_accents(own_text(heading))
        if any(k in text for k in keywords):
            amount = _amount_after(heading)
            if amount is not None:
                return amount
    return None


def parse_tariff(
    html: str, year: int | None = None, *, source_url: str = SOURCE_URL
) -> WaterTariff:
    """Parse a captured SWDE tariff page, the French or the English one."""
    soup = parse_page(html)
    cvd = _find_component(soup, _CVD_HEADINGS)
    if cvd is None:
        raise ExtractorError("could not find SWDE CVD on the tariff page")

    # SWDE's pages state no tariff year anywhere, so the card can only be
    # dated from the clock. That means a page left on last year's rate is
    # served as this year's and the staleness check can never notice, so
    # the label says which it is rather than implying the page said so.
    cva, fse = spge_components(
        cva=_find_component(soup, _CVA_HEADINGS),
        fse=_find_component(soup, _FSE_HEADINGS),
        label="SWDE",
    )
    return build_tariff(
        utility_id=UTILITY_ID,
        cvd=cvd,
        source_url=source_url,
        publication_label=card_label("SWDE water prices", year),
        year=year,
        cva=cva,
        fse=fse,
        vat_rate=stated_vat_rate(soup.get_text(" ", strip=True), label="SWDE"),
    )


async def fetch(session: aiohttp.ClientSession) -> WaterTariff:
    url = DECEMBER_URL if belgian_today().month == 12 else SOURCE_URL
    return await fetch_and_parse(session, url, parse_tariff, source_url=url)


EXTRACTOR = WaterExtractor(
    id=UTILITY_ID,
    label=LABEL,
    region=REGION_WALLONIA,
    fetch=fetch,
)
