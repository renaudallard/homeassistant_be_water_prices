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

"""Saint-Léger: the commune's own water service.

Saint-Léger runs its own network ("La commune est gestionnaire de son
propre réseau d'eau"): one commune, postcode 6747, with Châtillon and
Meix-le-Tige.

The council sets the tariff for each year in a decision, "R10 Distribution
d'eau - Application du tarif relatif à la fourniture de l'eau de
distribution - Exercice <year>", put on the commune's list of redevances
as a scanned PDF. The scan holds no text and nothing in Home Assistant
reads pictures, so the CVD and VAT rate each decision sets are transcribed
in ``_TRANSCRIBED``. The fetch reads the list for the newest decision and
refuses one that has not been transcribed: that is how a new decision is
noticed, since the daily live check fails on it.

The decision prints neither CVA nor FSE. It names the SPGE's CVA and an
FSE indexed each year, both the same across Wallonia, so they are taken
from SWDE's card of the same year, read in the same fetch.

The decision for a year has gone on the list in February (the 2026 one,
voted on 5 November 2025, was uploaded on 2 February 2026), so through
January the previous year's CVD is served with that year's CVA and FSE,
and the label says so. The CVD has stood at 1,7976 since 2015.

Sources: https://www.saint-leger.be/vivre-a-saint-leger/services-communaux/taxes-et-redevances/redevances
and https://www.swde.be/en/water-prices-swde
"""

from __future__ import annotations

import asyncio
import dataclasses
import re

import aiohttp
from bs4 import BeautifulSoup

from ..const import REGION_WALLONIA
from . import swde
from ._html import fetch_html
from ._pdf import fold_accents
from ._walloon_simple import build_tariff
from .base import ExtractorError, WaterExtractor, WaterTariff

UTILITY_ID = "saint_leger"
LABEL = "Saint-Léger"
# The whole list on one page: by default it shows twenty entries a page,
# and a new decision may land on the second.
SOURCE_URL = (
    "https://www.saint-leger.be/vivre-a-saint-leger/services-communaux/"
    "taxes-et-redevances/redevances?b_size=200"
)

# A decision's link text, accents folded: "r10.distribution d'eau -
# application du tarif relatif a la fourniture de l'eau de distribution -
# exercice 2026.pdf". The apostrophe is a typographic one on the page.
# Others on the list cover years, "exercices 2026 a 2031 inclus", or came back
# amended, "- modifie", so both are read here too.
_DECISION_RE = re.compile(
    r"fourniture de l.eau de distribution\W{1,8}exercices? "
    r"(20\d\d(?:\s?(?:a|au|et|[-\u2013,])\s?20\d\d)*)\b(.{0,40})"
)


@dataclasses.dataclass(frozen=True)
class _Decision:
    """What one decision sets: the CVD in EUR/m3 ex-VAT, and the VAT rate."""

    cvd: float
    vat: float
    # Whether these are the figures of the amended decision.
    amended: bool = False


# Each decision's figures, keyed by its exercise, read off the scan by hand.
_TRANSCRIBED: dict[int, _Decision] = {
    # Council of 5 November 2025, point 9, article 3: "coût-vérité à la
    # distribution de l'eau (CVD) : 1,7976 €" and "taxe sur la valeur
    # ajoutée (TVA) : 6 %". The CVD is the one the council asked for on 15
    # July 2015 and the minister approved on 1 October 2015.
    2026: _Decision(cvd=1.7976, vat=0.06),
}


def listed_exercises(html: str) -> dict[int, bool]:
    """The exercises the water tariff decisions on the list are for, and
    whether the list shows one amended."""
    soup = BeautifulSoup(html, "html.parser")
    found: dict[int, bool] = {}
    for link in soup.find_all("a"):
        text = " ".join(fold_accents(link.get_text(" ", strip=True)).split())
        match = _DECISION_RE.search(text)
        if match is None:
            continue
        amended = "modif" in match.group(2) or "rectif" in match.group(2)
        years = [int(year) for year in re.findall(r"20\d\d", match.group(1))]
        for exercise in range(years[0], min(years[-1], years[0] + 10) + 1):
            found[exercise] = found.get(exercise, False) or amended
    return found


def card(exercises: dict[int, bool], regional: WaterTariff) -> WaterTariff:
    """Saint-Léger's card for the year of ``regional``, SWDE's card.

    The CVD is the one of the newest decision for that year or the one
    before. A decision on the list that is not transcribed refuses the
    card, and so does a list with no decision for either year.
    """
    if not exercises:
        raise ExtractorError(f"Saint-Léger lists no water tariff decision on {SOURCE_URL}")
    year = regional.valid_from.year
    in_force = max((e for e in exercises if e <= year), default=None)
    if in_force is None or in_force < year - 1:
        raise ExtractorError(
            f"Saint-Léger lists no water tariff decision for {year} or {year - 1} on {SOURCE_URL}"
        )
    for exercise in sorted({in_force, max(exercises)}):
        known = _TRANSCRIBED.get(exercise)
        if known is None or (exercises[exercise] and not known.amended):
            raise ExtractorError(
                f"Saint-Léger's {'amended ' if exercises[exercise] else ''}water tariff decision "
                f"for {exercise} on {SOURCE_URL} has not been transcribed"
            )
    decision = _TRANSCRIBED[in_force]
    label = f"Saint-Léger tarif de l'eau, exercice {in_force}"
    if in_force < year:
        label += f" (exercice {year} pas encore publié)"
    return build_tariff(
        utility_id=UTILITY_ID,
        cvd=decision.cvd,
        source_url=SOURCE_URL,
        publication_label=f"{label}, CVA et FSE de la SWDE",
        year=year,
        cva=regional.cva_eur_per_m3,
        fse=regional.fse_eur_per_m3,
        vat_rate=decision.vat,
    )


async def fetch(session: aiohttp.ClientSession) -> WaterTariff:
    html = await fetch_html(session, SOURCE_URL)
    exercises = await asyncio.to_thread(listed_exercises, html)
    return card(exercises, await swde.fetch(session))


EXTRACTOR = WaterExtractor(
    id=UTILITY_ID,
    label=LABEL,
    region=REGION_WALLONIA,
    fetch=fetch,
)
