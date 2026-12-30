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

"""The VAT rate on water as the EU's VAT database gives it.

The two answers were taken from it on 30 December 2026: water from January
2024, and lodging from December 2025, which Belgium moved from 6 to 12 % on
1 March 2026.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date
from typing import Any

import aiohttp
import pytest

from custom_components.be_water_prices.providers.base import ExtractorError, TransientFetchError
from scripts import water_vat
from tests import fixture_bytes

FIRST, LAST = date(2024, 1, 1), date(2026, 12, 30)
WATER = fixture_bytes("tedb_water_2026.xml")
LODGING = fixture_bytes("tedb_accommodation_2026.xml")
# The answer's first rate, water's of 1 January 2024.
FIRST_RATE = WATER[WATER.index(b"<vatRateResults>") : WATER.index(b"</vatRateResults>") + 17]
FAULT = (
    b"<env:Envelope><env:Body><env:Fault><faultcode>env:%s</faultcode>"
    b"<faultstring>TEDB-ERR-2</faultstring></env:Fault></env:Body></env:Envelope>"
)


def _swap(answer: bytes, old: bytes, new: bytes, count: int) -> bytes:
    assert answer.count(old) == count, (old, answer.count(old))
    return answer.replace(old, new)


def test_water_has_one_rate_for_every_month() -> None:
    rates = water_vat.rates_by_month(WATER, FIRST, LAST)
    assert list(rates) == [f"{y}-{m:02d}" for y in (2024, 2025, 2026) for m in range(1, 13)]
    assert set(rates.values()) == {0.06}


def test_a_change_counts_from_its_month(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(water_vat, "_CATEGORY", "ACCOMMODATION")
    rates = water_vat.rates_by_month(LODGING, date(2025, 12, 1), date(2026, 4, 2))
    assert rates == {
        "2025-12": 0.06,
        "2026-01": 0.06,
        "2026-02": 0.06,
        "2026-03": 0.12,
        "2026-04": 0.12,
    }


def test_a_change_within_a_month_counts_once_it_has_come(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(water_vat, "_CATEGORY", "ACCOMMODATION")
    answer = _swap(LODGING, b"2026-03-01+01:00", b"2026-03-16+01:00", 2)
    for day, rate in ((15, 0.06), (16, 0.12)):
        last = date(2026, 3, day)
        assert water_vat.rates_by_month(answer, last, last) == {"2026-03": rate}
    assert water_vat.rates_by_month(answer, date(2026, 2, 1), LAST)["2026-03"] == 0.12


def test_water_left_out_of_the_newest_list_is_refused() -> None:
    """It would be at the standard rate, or under another name. The list
    before it still gives one, which is no longer the rate."""
    head, sep, tail = WATER.rpartition(b"2026-07-01+02:00</situationOn><cpaCodes>")
    assert sep
    answer = head + sep + tail.replace(b"SUPPLY_WATER", b"SUPPLY_OTHER", 1)
    assert water_vat.rates_by_month(answer, FIRST, date(2026, 6, 30))["2026-06"] == 0.06
    with pytest.raises(ExtractorError, match="0 rates for 2026-07"):
        water_vat.rates_by_month(answer, FIRST, LAST)


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (
            WATER.replace(FIRST_RATE, FIRST_RATE + FIRST_RATE.replace(b"6.0<", b"12.0<"), 1),
            "2 rates for 2024-01",
        ),
        (WATER.replace(b"<value>6.0</value>", b"<value>106.0</value>", 1), "which is not one"),
        (WATER.replace(b"<value>6.0</value>", b"<value>six</value>", 1), "in another form"),
        (WATER.replace(b"<value>6.0</value>", b"", 1), "in another form"),
        (WATER.replace(b"2026-07-01+02:00", b"soon", 1), "in another form"),
        (WATER[:-40], "in another form"),
        (b'<?xml version="1.0" encoding="foo"?><a/>', "in another form"),
        (b"", "in another form"),
        (b"<html><body>maintenance</body></html>", "0 rates for 2024-01"),
    ],
    ids=[
        "two rates",
        "no such rate",
        "a word",
        "no value",
        "no date",
        "cut short",
        "encoding",
        "empty",
        "a page",
    ],
)
def test_an_answer_that_gives_no_one_rate_is_refused(answer: bytes, message: str) -> None:
    with pytest.raises(ExtractorError, match=message) as caught:
        water_vat.rates_by_month(answer, FIRST, LAST)
    assert not isinstance(caught.value, TransientFetchError)


def test_a_month_before_the_first_list_is_refused() -> None:
    with pytest.raises(ExtractorError, match="0 rates for 2023-12"):
        water_vat.rates_by_month(WATER, date(2023, 12, 1), LAST)


class _Answer:
    content_length = None

    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.body = body
        self.content = self

    async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
        yield self.body

    async def __aenter__(self) -> _Answer:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _Session:
    def __init__(self, answer: _Answer | Exception) -> None:
        self.answer = answer
        self.sent: dict[str, Any] = {}

    def post(self, url: str, **kwargs: Any) -> _Answer:
        self.sent = {"url": url, **kwargs}
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def _read(answer: _Answer | Exception) -> tuple[_Session, dict[str, float]]:
    session = _Session(answer)
    return session, await water_vat.read_water_vat(session, FIRST, LAST)  # type: ignore[arg-type]


async def test_the_database_is_asked_for_water_in_belgium() -> None:
    session, rates = await _read(_Answer(200, WATER))
    assert rates["2026-12"] == 0.06
    asked = session.sent["data"].decode()
    for part in (">BE<", ">2024-01-01<", ">2026-12-30<", ">SUPPLY_WATER<"):
        assert part in asked
    assert session.sent["url"].startswith("https://")
    assert session.sent["allow_redirects"] is False


@pytest.mark.parametrize(
    ("answer", "transient"),
    [
        (aiohttp.ClientConnectionError("reset"), True),
        (TimeoutError(), True),
        (_Answer(503, b"busy"), True),
        (_Answer(429, b""), True),
        (_Answer(500, FAULT % b"Server"), True),
        # What it answers to a category it does not know.
        (_Answer(500, FAULT % b"Client"), False),
        (_Answer(404, b""), False),
        (_Answer(302, b""), False),
    ],
    ids=["reset", "timeout", "503", "429", "its fault", "our fault", "404", "moved"],
)
async def test_an_outage_is_told_from_a_refusal(
    answer: _Answer | Exception, transient: bool
) -> None:
    with pytest.raises(ExtractorError) as caught:
        await _read(answer)
    assert isinstance(caught.value, TransientFetchError) is transient


async def test_an_answer_past_the_limit_is_not_read_as_xml() -> None:
    """The parser holds the interpreter for as long as the answer is."""
    padded = WATER + b" " * (1024 * 1024)
    assert water_vat.rates_by_month(padded, FIRST, LAST)
    with pytest.raises(ExtractorError, match="exceeded 1048576 bytes"):
        await _read(_Answer(200, padded))
