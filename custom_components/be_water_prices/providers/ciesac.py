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


"""CIESAC -- Compagnie Intercommunale des Eaux de la Source les Avins.

Groupe Clavier: serves Clavier and parts of Durbuy, Ouffet and Tinlot
(small population). The operator publishes its own card on
``ciesac_web/fr/Tarification.awp``, the same site IDEN runs, read by
:mod:`_webdev_card`.

The site was down for most of 2026 and the CVD came from the Callmepower
aggregator meanwhile. That one still says 2,9 where CIESAC has charged
3,5000 since 1 April 2026, 54 EUR a year at 80 m3, so there is no
falling back to it: with the site down again the held card stands.

Source: https://www.ciesac.be/ciesac_web/fr/Tarification.awp
"""

from __future__ import annotations

import aiohttp

from ..const import REGION_WALLONIA
from ._html import fetch_and_parse
from ._webdev_card import parse_card
from .base import WaterExtractor, WaterTariff

UTILITY_ID = "ciesac"
LABEL = "CIESAC"
SOURCE_URL = "https://www.ciesac.be/ciesac_web/fr/Tarification.awp"
_LABEL_PREFIX = "CIESAC tarification"


def parse_tariff(html: str) -> WaterTariff:
    """Parse CIESAC's own tariff card."""
    return parse_card(
        html,
        utility_id=UTILITY_ID,
        label=LABEL,
        source_url=SOURCE_URL,
        label_prefix=_LABEL_PREFIX,
    )


async def fetch(session: aiohttp.ClientSession) -> WaterTariff:
    return await fetch_and_parse(session, SOURCE_URL, parse_tariff)


EXTRACTOR = WaterExtractor(
    id=UTILITY_ID,
    label=LABEL,
    region=REGION_WALLONIA,
    fetch=fetch,
)
