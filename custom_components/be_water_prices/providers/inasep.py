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

"""INASEP -- Intercommunale Namuroise de Services Publics.

Wallonia (Namur sud), 10 communes, ~38 600 abonnés (~80-100 k people).
Source: https://www.inasep.be/prix-de-leau-et-evolution

The page lists the three components under a ``Tarifs YYYY`` heading,
e.g.::

    Tarifs 2026
    Coût-Vérité Distribution (CVD) = 3,6734 €/m³ depuis le 27 avril 2026
    Coût-Vérité Assainissement (CVA) = 2,748 €/m³ depuis le 1er janvier 2026
    Fonds social de l'Eau = 0,0339 €/m³ depuis le 1er janvier 2026

CVA and FSE are the SPGE flat-Wallonia figures, read off the page as
on every other Walloon page. The parser anchors the CVD on the literal phrase
``Coût-Vérité Distribution (CVD)`` so the unrelated euros amounts
elsewhere on the page (annual-impact figures, per-glass examples)
can't win.

INASEP revises its CVD mid-year: the 2026 card dates it from 27 April.
The tariff is stamped from that day rather than from 1 January, so the
sensor attribute and the price backfill do not claim the rate for
months it did not apply to. The previous rate is not published, so the
year-to-date cost still bills the whole year's volume at the current
one.
"""

from __future__ import annotations

import aiohttp

from ..const import REGION_WALLONIA
from ._html import fetch_and_parse
from ._walloon_simple import (
    TARIFS_RE,
    build_tariff,
    card_label,
    page_text,
    read_card,
    spge_components,
    stated_vat_rate,
)
from .base import ExtractorError, WaterExtractor, WaterTariff

UTILITY_ID = "inasep"
LABEL = "INASEP"
SOURCE_URL = "https://www.inasep.be/prix-de-leau-et-evolution"


def parse_tariff(html: str, year: int | None = None) -> WaterTariff:
    """Parse a captured INASEP page."""
    # The card is headed "Tarifs YYYY": date it from that rather than the
    # clock, so a page still on last year's card in January looks stale
    # instead of being relabelled as this year's.
    page = page_text(html)
    card = read_card(page, TARIFS_RE, year)
    if card.cvd is None:
        raise ExtractorError("could not find INASEP CVD on the tariff page")
    cva, fse = spge_components(cva=card.cva, fse=card.fse, label=UTILITY_ID)
    return build_tariff(
        utility_id=UTILITY_ID,
        cvd=card.cvd,
        source_url=SOURCE_URL,
        publication_label=card_label("INASEP votre eau au coût-vérité", card.year),
        year=card.year,
        cva=cva,
        fse=fse,
        vat_rate=stated_vat_rate(page, label=UTILITY_ID),
        valid_from=card.since,
    )


async def fetch(session: aiohttp.ClientSession) -> WaterTariff:
    return await fetch_and_parse(session, SOURCE_URL, parse_tariff)


EXTRACTOR = WaterExtractor(
    id=UTILITY_ID,
    label=LABEL,
    region=REGION_WALLONIA,
    fetch=fetch,
)
