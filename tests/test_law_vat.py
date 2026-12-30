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

"""A Walloon card is billed at the VAT rate the law sets on water, as the
card archive's ``law.json`` keeps it by month."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from custom_components.be_water_prices import coordinator as module
from custom_components.be_water_prices.bill_cost import SERVICE_BILL_COST
from custom_components.be_water_prices.const import (
    CONF_CARD_ARCHIVE,
    CONF_CONSUMPTION_M3_PER_YEAR,
    CONF_UTILITY,
    DEFAULT_VAT_RATE,
    DOMAIN,
)
from custom_components.be_water_prices.providers import _archive
from custom_components.be_water_prices.providers._archive import law_vat, rate_on
from custom_components.be_water_prices.providers.base import (
    ExtractorError,
    TransientFetchError,
    WaterExtractor,
    WaterTariff,
    tariff_to_dict,
)
from tests import let_the_fetch_interval_pass
from tests.harness import MockConfigEntry

# The real one: conftest puts a stub in the coordinator's place.
_ARCHIVED_LAW_VAT = _archive.archived_law_vat
TODAY = "2026-11-28 11:00:00+00:00"
CARD = WaterTariff(
    utility="inbw",
    region="wallonia",
    valid_from=date(2026, 1, 1),
    valid_until=date(2026, 12, 31),
    publication_label="inBW 2026",
    source_url="https://example.invalid/",
    yearly_fixed_fee=134.44,
    cvd_eur_per_m3=2.6,
    cva_eur_per_m3=2.748,
    fse_eur_per_m3=0.0339,
)


def _cost(m3: float, vat: float) -> float:
    """A Walloon year written out by hand: 30 m³ at half the CVD and no CVA."""
    rest = max(0.0, m3 - 30.0)
    return ((m3 - rest) * (1.3 + 0.0339) + rest * (2.6 + 2.748 + 0.0339) + 134.44) * (1.0 + vat)


class _Archive:
    """What the card archive answers for ``law.json``, and how often."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.asked: list[str] = []

    async def fetch_text(self, _session: Any, url: str, *, timeout: int) -> str:
        # A setup waits for this before it fetches the card.
        assert timeout == 10
        self.asked.append(url)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer if isinstance(self.answer, str) else json.dumps(self.answer)


@pytest.fixture
def archive(monkeypatch: pytest.MonkeyPatch, freezer: Any) -> _Archive:
    freezer.move_to(TODAY)
    held = _Archive({"vat": {"2026-10": 0.06, "2026-11": 0.12}})
    monkeypatch.setattr(_archive, "fetch_text", held.fetch_text)
    monkeypatch.setattr(module, "archived_law_vat", _ARCHIVED_LAW_VAT)
    return held


async def _up(_session: Any) -> WaterTariff:
    return CARD


async def _down(_session: Any) -> WaterTariff:
    raise TransientFetchError("HTTP 503 fetching the tariff page")


def _entry(hass: HomeAssistant, uid: str = "inbw", **options: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=uid,
        data={CONF_UTILITY: uid},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80, **options},
        unique_id=f"{DOMAIN}_{uid}",
    )
    entry.add_to_hass(hass)
    return entry


async def _setup(hass: HomeAssistant, entry: MockConfigEntry, fetch: Any = _up, **kw: Any) -> None:
    fake = WaterExtractor(
        id=entry.data[CONF_UTILITY], label="x", region=kw.get("region", "wallonia"), fetch=fetch
    )
    with patch("custom_components.be_water_prices.coordinator.get", return_value=fake):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def _refresh(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    let_the_fetch_interval_pass(entry.runtime_data)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    return entry.runtime_data.data


# The file.


def test_the_file_is_read_by_month() -> None:
    body = json.dumps({"vat": {"2026-01": 0.06, "2026-11": 0.12, "2024-02": 0.055}, "more": []})
    assert law_vat(body) == {
        date(2026, 1, 1): 0.06,
        date(2026, 11, 1): 0.12,
        date(2024, 2, 1): 0.055,
    }


@pytest.mark.parametrize(
    "body",
    [
        "",
        "404: Not Found",
        "[]",
        "null",
        "{}",
        '{"vat": {}}',
        '{"vat": []}',
        '{"vat": 0.06}',
        '{"vat": {"2026-11": "0.06"}}',
        '{"vat": {"2026-11": null}}',
        '{"vat": {"2026-11": true}}',
        '{"vat": {"2026-11": NaN}}',
        '{"vat": {"2026-11": 0}}',
        '{"vat": {"2026-11": -0.06}}',
        '{"vat": {"2026-11": 6}}',
        '{"vat": {"2026-11": 0.26}}',
        '{"vat": {"2026-11": 1' + "0" * 400 + "}}",
        '{"vat": {"2026-13": 0.06}}',
        '{"vat": {"2026": 0.06}}',
        '{"vat": {"": 0.06}}',
        '{"vat": {"2026-11": 0.06, "2026-12": "x"}}',
        '{"vat": {"2026-11": 0.06',
        '{"vat": ' + "[" * 5000 + "]" * 5000 + "}",
        '{"vat": {"2026-11": 0.06}, "x": "' + "x" * 70_000 + '"}',
    ],
)
def test_a_file_that_is_no_table_of_rates_is_refused(body: str) -> None:
    """Whole: the rate is what every Walloon card is billed at."""
    with pytest.raises(ExtractorError, match=r"law\.json"):
        law_vat(body)


def test_a_day_has_the_rate_of_its_month_or_the_last_one_before() -> None:
    rates = {date(2026, 1, 1): 0.06, date(2026, 3, 1): 0.12}
    assert rate_on(rates, date(2025, 12, 31)) is None
    assert rate_on(rates, date(2026, 1, 1)) == 0.06
    assert rate_on(rates, date(2026, 2, 28)) == 0.06
    assert rate_on(rates, date(2026, 3, 1)) == 0.12
    assert rate_on(rates, date(2027, 5, 9)) == 0.12
    assert rate_on({}, date(2026, 1, 1)) is None


# What an entry is billed at.


async def test_a_walloon_card_is_billed_at_the_laws_rate(
    hass: HomeAssistant, archive: _Archive
) -> None:
    entry = _entry(hass)
    await _setup(hass, entry)
    assert archive.asked == [
        "https://raw.githubusercontent.com/renaudallard/be_price_cards/main/water/law.json"
    ]
    data = entry.runtime_data.data
    assert data.tariff == replace(CARD, vat_rate=0.12)
    assert data.projected_annual_cost_eur == pytest.approx(_cost(80.0, 0.12), abs=0.01)
    # The next refresh reads it again.
    archive.answer = {"vat": {"2026-11": 0.21}}
    assert (await _refresh(hass, entry)).tariff.vat_rate == 0.21
    assert len(archive.asked) == 2


@pytest.mark.parametrize(
    "answer",
    [TransientFetchError("HTTP 503"), ExtractorError("HTTP 404"), RuntimeError("a bug"), "<html>"],
)
async def test_a_rate_that_cannot_be_read_leaves_the_last_one(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    archive: _Archive,
    caplog: pytest.LogCaptureFixture,
    answer: Any,
) -> None:
    """The one the integration starts on, then the last one read, a restart
    included. A bill goes back past today's to the months before."""
    good, archive.answer = archive.answer, answer
    entry = _entry(hass)
    await _setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.data.tariff.vat_rate == DEFAULT_VAT_RATE
    assert entry.runtime_data.data.last_error == ""
    assert "the VAT rate the law sets on water could not be read" in caplog.text

    archive.answer = good
    assert (await _refresh(hass, entry)).tariff.vat_rate == 0.12
    archive.answer = answer
    assert (await _refresh(hass, entry)).tariff.vat_rate == 0.12
    assert [p["vat_rate"] for p in (await _bill(hass, entry))["periods"]] == [0.06, 0.12]

    assert await hass.config_entries.async_unload(entry.entry_id)
    stored = hass_storage[f"{DOMAIN}.{entry.entry_id}.card"]["data"]
    assert stored["law_vat"] == {"2026-10": 0.06, "2026-11": 0.12}
    await _setup(hass, entry)
    assert entry.runtime_data.data.last_error == ""
    assert entry.runtime_data.data.tariff.vat_rate == 0.12
    assert [p["vat_rate"] for p in (await _bill(hass, entry))["periods"]] == [0.06, 0.12]


@pytest.mark.parametrize("held", [None, {}, {"2026-11": "x"}, {"2026-11": 1}, [], "0.12"])
async def test_a_stored_table_that_does_not_read_costs_only_itself(
    hass: HomeAssistant, hass_storage: dict[str, Any], archive: _Archive, held: Any
) -> None:
    """2026.12.8 stored none. The card beside it is still served."""
    entry = _entry(hass)
    await _setup(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    stored = hass_storage[f"{DOMAIN}.{entry.entry_id}.card"]["data"]
    stored["law_vat"] = held
    if held is None:
        del stored["law_vat"]
    archive.answer = TransientFetchError("HTTP 503")
    await _setup(hass, entry, _down)
    data = entry.runtime_data.data
    assert (data.tariff.publication_label, data.tariff.vat_rate) == ("inBW 2026", DEFAULT_VAT_RATE)


async def test_the_archive_switched_off_is_not_asked(
    hass: HomeAssistant, archive: _Archive
) -> None:
    """Nor is the rate read before it was, however new."""
    entry = _entry(hass, **{CONF_CARD_ARCHIVE: False})
    await _setup(hass, entry)
    assert entry.runtime_data.data.tariff.vat_rate == DEFAULT_VAT_RATE
    assert [p["vat_rate"] for p in (await _bill(hass, entry))["periods"]] == [DEFAULT_VAT_RATE]
    entry.runtime_data._law_vat = {date(2026, 11, 1): 0.21}
    assert (await _refresh(hass, entry)).tariff.vat_rate == DEFAULT_VAT_RATE
    assert archive.asked == []


@pytest.mark.parametrize("asks", [True, False])
@pytest.mark.parametrize("utility", [_up, _down])
async def test_an_entry_that_never_read_the_law_follows_the_release(
    hass: HomeAssistant,
    archive: _Archive,
    monkeypatch: pytest.MonkeyPatch,
    asks: bool,
    utility: Any,
) -> None:
    """The rate on the card held is an older release's, and was billed on."""
    archive.answer = TransientFetchError("HTTP 503")
    entry = _entry(hass, **{CONF_CARD_ARCHIVE: asks})
    await _setup(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    monkeypatch.setattr(module, "DEFAULT_VAT_RATE", 0.12)
    await _setup(hass, entry, utility)
    assert entry.runtime_data.data.tariff.vat_rate == 0.12
    assert [p["vat_rate"] for p in (await _bill(hass, entry))["periods"]] == [0.12]


@pytest.mark.parametrize(("uid", "region"), [("aquaduin", "flanders"), ("vivaqua", "brussels")])
async def test_a_card_that_gives_its_own_rate_keeps_it(
    hass: HomeAssistant, archive: _Archive, uid: str, region: str
) -> None:
    """A new one replaces the one of the card held."""
    card = replace(CARD, utility=uid, region=region, vat_rate=0.09)

    async def fetch(_session: Any) -> WaterTariff:
        return card

    entry = _entry(hass, uid)
    await _setup(hass, entry, fetch, region=region)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.data.tariff == card
    card = replace(card, vat_rate=0.21)
    assert (await _refresh(hass, entry)).tariff == card
    assert archive.asked == []


async def test_a_card_held_while_the_utility_is_down_follows_the_law(
    hass: HomeAssistant, hass_storage: dict[str, Any], archive: _Archive
) -> None:
    """It ages as before, at the new rate, which a restart then keeps."""
    archive.answer = {"vat": {"2026-11": 0.06}}
    entry = _entry(hass)
    await _setup(hass, entry)
    fetched_at = entry.runtime_data.data.fetched_at
    entry.runtime_data._extractor = replace(entry.runtime_data._extractor, fetch=_down)
    archive.answer = {"vat": {"2026-11": 0.12}}
    data = await _refresh(hass, entry)
    assert (data.tariff.vat_rate, data.fetched_at) == (0.12, fetched_at)
    assert "503" in data.last_error
    assert await hass.config_entries.async_unload(entry.entry_id)
    archive.answer = TransientFetchError("HTTP 503")
    await _setup(hass, entry, _down)
    data = entry.runtime_data.data
    assert (data.tariff.vat_rate, data.fetched_at) == (0.12, fetched_at)


async def test_rates_read_while_the_utility_is_down_are_kept(
    hass: HomeAssistant, hass_storage: dict[str, Any], archive: _Archive
) -> None:
    """2026.12.8 stored the card at the rate its page printed and no table.
    Today's rate was that one, so what had been read was not stored."""
    entry = _entry(hass)
    await _setup(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    stored = hass_storage[f"{DOMAIN}.{entry.entry_id}.card"]["data"]
    assert stored["card"]["vat_rate"] == 0.12
    del stored["law_vat"]
    await _setup(hass, entry, _down)
    assert await hass.config_entries.async_unload(entry.entry_id)
    archive.answer = TransientFetchError("HTTP 503")
    await _setup(hass, entry, _down)
    assert entry.runtime_data.data.tariff.vat_rate == 0.12
    assert [p["vat_rate"] for p in (await _bill(hass, entry))["periods"]] == [0.06, 0.12]


async def test_an_archived_card_is_billed_at_the_laws_rate(
    hass: HomeAssistant, archive: _Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row carries the rate the archiver starts on."""

    async def row(*_args: Any) -> dict[str, Any]:
        return {**tariff_to_dict(CARD), "_seen_on": "2026-11-20"}

    monkeypatch.setattr(module, "_archived_row", row)
    entry = _entry(hass)
    await _setup(hass, entry, _down)
    data = entry.runtime_data.data
    assert (data.tariff.vat_rate, data.fetched_at.date()) == (0.12, date(2026, 11, 20))
    archive.answer = TransientFetchError("HTTP 503")
    assert (await _refresh(hass, entry)).tariff.vat_rate == 0.12


async def test_an_entry_unloads_while_the_rate_is_being_read(
    hass: HomeAssistant, archive: _Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refresh ends there: it has no entry left to fetch a card for."""
    fetched = 0

    async def fetch(_session: Any) -> WaterTariff:
        nonlocal fetched
        fetched += 1
        return CARD

    entry = _entry(hass)
    await _setup(hass, entry, fetch)
    assert fetched == 1
    asked = asyncio.Event()

    async def never(*_args: Any, **_kw: Any) -> str:
        asked.set()
        await asyncio.Event().wait()
        raise AssertionError

    monkeypatch.setattr(_archive, "fetch_text", never)
    let_the_fetch_interval_pass(entry.runtime_data)
    refresh = hass.async_create_task(entry.runtime_data.async_refresh())
    await asyncio.wait_for(asked.wait(), 5)
    assert await asyncio.wait_for(hass.config_entries.async_unload(entry.entry_id), 5)
    await asyncio.wait_for(refresh, 5)
    await hass.async_block_till_done()
    assert fetched == 1
    monkeypatch.setattr(_archive, "fetch_text", archive.fetch_text)
    await _setup(hass, entry)
    assert entry.runtime_data.data.tariff.vat_rate == 0.12


async def test_two_entries_refreshed_at_once_each_read_it(
    hass: HomeAssistant, archive: _Archive
) -> None:
    first, second = _entry(hass), _entry(hass, "swde")

    def get(uid: str) -> WaterExtractor:
        async def fetch(_session: Any) -> WaterTariff:
            return replace(CARD, utility=uid)

        return WaterExtractor(id=uid, label=uid, region="wallonia", fetch=fetch)

    with patch("custom_components.be_water_prices.coordinator.get", side_effect=get):
        # The first one's setup brings the integration up, both entries with it.
        await hass.config_entries.async_setup(first.entry_id)
        await hass.async_block_till_done()
    archive.answer = {"vat": {"2026-11": 0.21}}
    asked = len(archive.asked)
    for entry in (first, second):
        let_the_fetch_interval_pass(entry.runtime_data)
    await asyncio.gather(*(e.runtime_data.async_refresh() for e in (first, second)))
    await hass.async_block_till_done()
    for entry in (first, second):
        assert entry.runtime_data.data.tariff.vat_rate == 0.21
    assert len(archive.asked) == asked + 2


@pytest.mark.parametrize("zone", ["Europe/Brussels", "UTC", "Pacific/Auckland"])
async def test_a_new_rate_starts_at_belgian_midnight(
    hass: HomeAssistant, archive: _Archive, freezer: Any, zone: str
) -> None:
    await hass.config.async_set_time_zone(zone)
    freezer.move_to("2026-10-31 22:30:00+00:00")
    entry = _entry(hass)
    await _setup(hass, entry)
    assert entry.runtime_data.data.tariff.vat_rate == 0.06
    freezer.move_to("2026-10-31 23:30:00+00:00")
    assert (await _refresh(hass, entry)).tariff.vat_rate == 0.12


# The bill action.


async def _bill(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    """20 m³ over the thirty days of October from the 2nd and twenty of November."""
    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_BILL_COST,
        {
            "entry_id": entry.entry_id,
            "start": "2026-10-02",
            "end": "2026-11-20",
            "volume": 20.0,
        },
        blocking=True,
        return_response=True,
    )
    assert isinstance(response, dict)
    return response


async def test_a_bill_across_a_change_has_each_day_at_its_rate(
    hass: HomeAssistant, archive: _Archive
) -> None:
    entry = _entry(hass)
    await _setup(hass, entry)
    bill = await _bill(hass, entry)
    assert [(p["start"], p["end"], p["vat_rate"]) for p in bill["periods"]] == [
        ("2026-10-02", "2026-10-31", 0.06),
        ("2026-11-01", "2026-11-20", 0.12),
    ]
    for period, days, vat in zip(bill["periods"], (30, 20), (0.06, 0.12), strict=True):
        year = _cost(20.0 * 365 / 50, vat)
        assert period["cost"] == pytest.approx(year * days / 365, abs=0.01)


async def test_a_bill_without_the_law_is_one_period_at_the_releases_rate(
    hass: HomeAssistant, archive: _Archive
) -> None:
    archive.answer = TransientFetchError("HTTP 503")
    entry = _entry(hass)
    await _setup(hass, entry)
    bill = await _bill(hass, entry)
    assert [p["vat_rate"] for p in bill["periods"]] == [DEFAULT_VAT_RATE]
