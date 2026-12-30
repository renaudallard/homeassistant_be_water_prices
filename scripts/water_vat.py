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

"""The VAT rate Belgian law sets on water, month by month.

Royal decree no. 20 of 20 July 1970 taxes tap water at the reduced rate
(table A, category XIII). Justel, which the sibling integrations read their
federal levies from, holds the decree's record without its text, so the rate
is read from the European Commission's VAT database (Taxes in Europe, TEDB),
whose entry for water names that category.

``scripts/archive_cards.py`` writes it to the card archive's ``law.json`` for
the installations to read, and ``scripts/live_check.py`` holds the operators'
own statements against it.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from datetime import date, timedelta
from pathlib import Path
from xml.etree import ElementTree

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from custom_components.be_water_prices.providers._pdf import (  # noqa: E402
    _read_capped,
    error_text,
)
from custom_components.be_water_prices.providers.base import (  # noqa: E402
    ExtractorError,
    TransientFetchError,
    vat_from_percent,
)

URL = "https://ec.europa.eu/taxation_customs/tedb/ws/"
_ACTION = "urn:ec.europa.eu:taxud:tedb:services:v1:VatRetrievalService/RetrieveVatRates"
_NS = "{urn:ec.europa.eu:taxud:tedb:services:v1:IVatRetrievalService:types}"
_CATEGORY = "SUPPLY_WATER"
# Three years of water took 7 kB on 30 December 2026.
_LIMIT = 1024 * 1024
_REQUEST = """<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"
 xmlns:s="urn:ec.europa.eu:taxud:tedb:services:v1:IVatRetrievalService"
 xmlns:t="urn:ec.europa.eu:taxud:tedb:services:v1:IVatRetrievalService:types">
<soapenv:Body><s:retrieveVatRatesReqMsg>
<t:memberStates><t:isoCode>BE</t:isoCode></t:memberStates>
<t:from>{first}</t:from><t:to>{last}</t:to>
<t:categories><t:identifier>{category}</t:identifier></t:categories>
</s:retrieveVatRatesReqMsg></soapenv:Body></soapenv:Envelope>"""


def _months(first: date, last: date) -> Iterator[date]:
    """The last day of every month from the one of ``first`` on, ``last``
    itself for the month it is in."""
    month = first.replace(day=1)
    while month <= last:
        after = date(month.year + month.month // 12, month.month % 12 + 1, 1)
        yield min(after - timedelta(days=1), last)
        month = after


def rates_by_month(answer: bytes, first: date, last: date) -> dict[str, float]:
    """The newest rate in force in each month, by "YYYY-MM".

    The database lists the whole country's rates anew from each day one of
    them changed, the standard rate with them. So a month goes by the newest
    list that began in it or before, and one that leaves water out says it
    is no longer taxed at a rate of its own: that is refused, and so is a
    month before the first list or one with two rates on water.
    """
    lists: dict[date, set[float]] = {}
    try:
        for result in ElementTree.fromstring(answer).iter(f"{_NS}vatRateResults"):
            # An XML date with a zone: "2026-03-01+01:00".
            since = date.fromisoformat((result.findtext(f"{_NS}situationOn") or "")[:10])
            water = lists.setdefault(since, set())
            if result.findtext(f"{_NS}category/{_NS}identifier") == _CATEGORY:
                percent = float(result.findtext(f"{_NS}rate/{_NS}value") or "")
                water.add(vat_from_percent("the EU's VAT database", percent))
    except (ElementTree.ParseError, LookupError, ValueError) as err:
        # The second for an encoding Python does not know.
        raise ExtractorError(f"the EU's VAT database answered in another form: {err}") from err
    rates: dict[str, float] = {}
    for month in _months(first, last):
        since = max((day for day in lists if day <= month), default=date.min)
        found = lists.get(since, set())
        if len(found) != 1:
            raise ExtractorError(
                f"the EU's VAT database gives water {len(found)} rates for {month:%Y-%m}, not one"
            )
        (rates[f"{month:%Y-%m}"],) = found
    return rates


async def read_water_vat(
    session: aiohttp.ClientSession, first: date, last: date
) -> dict[str, float]:
    """The rate on water for each month from ``first`` to ``last``.

    Raises :class:`TransientFetchError` when the database could not be
    asked. It answers a request it does not accept with a 500 too, whose
    fault is the client's: no retry helps that one.
    """
    body = _REQUEST.format(first=first, last=last, category=_CATEGORY)
    headers = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": _ACTION}
    try:
        async with session.post(
            URL,
            data=body.encode(),
            headers=headers,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            status = resp.status
            answer = await _read_capped(resp, URL, _LIMIT)
    except (aiohttp.ClientError, TimeoutError) as err:
        raise TransientFetchError(f"network error asking {URL}: {error_text(err)}") from err
    if status == 200:
        return rates_by_month(answer, first, last)
    if (status >= 500 or status == 429) and b":Client</faultcode>" not in answer:
        raise TransientFetchError(f"HTTP {status} asking {URL}")
    raise ExtractorError(f"{URL} refused the request: HTTP {status}")
