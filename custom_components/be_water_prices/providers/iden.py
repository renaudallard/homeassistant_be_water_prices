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


"""IDEN -- Intercommunale de Distribution d'Eau de Nandrin, Tinlot et environs.

Three communes (Nandrin, Tinlot, Modave), tiny population. The operator
publishes its own card on ``iden_web/fr/Tarification.awp``, read by
:mod:`_webdev_card`.

Read from the operator rather than from an aggregator. Callmepower
carried 3,555 where IDEN's own page says 3,3552, a transposed digit that
over-stated an 80 m3 bill by 18 EUR a year, and nothing could see it: a
drift check compares the parser against its source, so a source that is
itself wrong is invisible to it.

Source: https://www.iden-eau.be/iden_web/fr/Tarification.awp
"""

from __future__ import annotations

import aiohttp

from ..const import REGION_WALLONIA
from ._html import fetch_and_parse
from ._webdev_card import parse_card
from .base import WaterExtractor, WaterTariff

UTILITY_ID = "iden"
LABEL = "IDEN"
SOURCE_URL = "https://www.iden-eau.be/iden_web/fr/Tarification.awp"
_LABEL_PREFIX = "IDEN tarification"


def parse_tariff(html: str) -> WaterTariff:
    """Parse IDEN's own tariff card."""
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
