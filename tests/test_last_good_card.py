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

"""The last good card is stored, so a restart while the utility is down
serves it instead of retrying setup until the utility is back."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_water_prices.const import (
    CONF_CARD_ARCHIVE,
    CONF_CONSUMPTION_M3_PER_YEAR,
    CONF_UTILITY,
    DOMAIN,
)
from custom_components.be_water_prices.coordinator import WaterCoordinator
from custom_components.be_water_prices.providers.base import (
    ExtractorError,
    WaterExtractor,
    WaterTariff,
    tariff_to_dict,
)
from tests import let_the_fetch_interval_pass
from tests.harness import (
    MockConfigEntry,
    async_fire_time_changed,
)
from tests.test_ha_coordinator import _this_years_card

_GET = "custom_components.be_water_prices.coordinator.get"


def _entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80, CONF_CARD_ARCHIVE: False},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    return entry


async def _down(_session: Any) -> WaterTariff:
    raise ExtractorError("HTTP 503 fetching the tariff page")


async def _setup(hass: HomeAssistant, entry: MockConfigEntry, fetch: Any) -> None:
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=fetch)
    with patch(_GET, return_value=fake):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()


async def test_a_restart_while_the_utility_is_down_serves_the_stored_card(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    card = replace(_this_years_card(), publication_label="VIVAQUA stored")

    async def _up(_session: Any) -> WaterTariff:
        return card

    entry = _entry(hass)
    await _setup(hass, entry, _up)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1))
    await hass.async_block_till_done()
    stored = hass_storage[f"{DOMAIN}.{entry.entry_id}.card"]["data"]
    assert stored["card"]["publication_label"] == "VIVAQUA stored"
    fetched_at = entry.runtime_data.data.fetched_at
    assert await hass.config_entries.async_unload(entry.entry_id)

    # The restart: a fresh coordinator, the utility down, no archive.
    await _setup(hass, entry, _down)
    assert entry.state is ConfigEntryState.LOADED
    data = entry.runtime_data.data
    assert data.tariff.publication_label == "VIVAQUA stored"
    assert data.fetched_at == fetched_at
    assert "503" in data.last_error
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_without_a_stored_card_the_setup_retries(hass: HomeAssistant) -> None:
    """A store written before the card was kept has no card file at all."""
    entry = _entry(hass)
    await _setup(hass, entry, _down)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_a_card_of_another_operator_is_not_served(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """A reconfigured entry keeps its id; the old operator's card is not its own."""
    entry = _entry(hass)
    other = replace(_this_years_card(), utility="swde", region="wallonia")
    hass_storage[f"{DOMAIN}.{entry.entry_id}.card"] = {
        "version": 1,
        "data": {
            "card": tariff_to_dict(other),
            "fetched_at": dt_util.utcnow().isoformat(),
            "commune": None,
        },
    }
    await _setup(hass, entry, _down)
    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize("card", [{"utility": "vivaqua"}, None, [], "vivaqua"])
async def test_an_unreadable_card_record_is_dropped(
    hass: HomeAssistant, hass_storage: dict[str, Any], card: Any
) -> None:
    entry = _entry(hass)
    hass_storage[f"{DOMAIN}.{entry.entry_id}.card"] = {
        "version": 1,
        "data": {"card": card, "fetched_at": "2026-01-01T00:00:00+00:00"},
    }
    await _setup(hass, entry, _down)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_removing_the_entry_deletes_the_stored_card(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    async def _up(_session: Any) -> WaterTariff:
        return _this_years_card()

    entry = _entry(hass)
    await _setup(hass, entry, _up)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=1))
    await hass.async_block_till_done()
    key = f"{DOMAIN}.{entry.entry_id}.card"
    assert key in hass_storage
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_an_entry_removed_within_a_second_of_a_fetch_leaves_no_card(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The save is a second behind the fetch, and wrote the file back after
    the removal had deleted it."""

    async def _up(_session: Any) -> WaterTariff:
        return _this_years_card()

    entry = _entry(hass)
    await _setup(hass, entry, _up)
    assert await hass.config_entries.async_remove(entry.entry_id)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done()
    assert f"{DOMAIN}.{entry.entry_id}.card" not in hass_storage


async def test_a_card_unloaded_after_a_reconfigure_keeps_the_commune_it_was_read_for(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    async def _up(_session: Any) -> WaterTariff:
        return _this_years_card()

    entry = _entry(hass)
    await _setup(hass, entry, _up)
    coordinator = entry.runtime_data
    with patch.object(coordinator, "_fetched_commune", return_value="elsewhere"):
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}.card"]["data"]["commune"] is None


def _year_older(card: WaterTariff) -> WaterTariff:
    """The card of the year before ``card``, valid to 31 March as the
    extractors carry it."""
    year = card.valid_from.year
    return replace(
        card,
        valid_from=date(year - 1, 1, 1),
        valid_until=date(year, 3, 31),
        publication_label="last year's",
    )


def _year_ahead(card: WaterTariff) -> WaterTariff:
    year = card.valid_from.year + 1
    return replace(card, valid_from=date(year, 1, 1), valid_until=date(year, 12, 31))


async def test_last_years_card_does_not_replace_this_years(hass: HomeAssistant) -> None:
    """A site that went back a year put its old card over the held one, and
    the running bill fell with it."""
    this_years = replace(_this_years_card(), publication_label="this year's")
    answers = [this_years, _year_older(this_years), this_years]

    async def fetch(_session: Any) -> WaterTariff:
        return answers.pop(0)

    entry = _entry(hass)
    await _setup(hass, entry, fetch)
    coordinator = entry.runtime_data
    for error in (True, False):
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.tariff.publication_label == "this year's"
        assert bool(coordinator.data.last_error) is error
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_last_years_card_is_served_until_this_years_is_out(hass: HomeAssistant) -> None:
    last_years = _year_older(_this_years_card())
    answers = [last_years, last_years, _this_years_card()]

    async def fetch(_session: Any) -> WaterTariff:
        return answers.pop(0)

    entry = _entry(hass)
    await _setup(hass, entry, fetch)
    coordinator = entry.runtime_data
    for card in (last_years, _this_years_card()):
        assert coordinator.data.tariff.valid_from.year == last_years.valid_from.year
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert not coordinator.data.last_error
        assert coordinator.data.tariff.valid_from == card.valid_from
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_an_answer_without_the_intervention_keeps_the_one_held(hass: HomeAssistant) -> None:
    """VIVAQUA prints it on a page of its own, and a maintenance page there
    left a household with BIM status without a cost."""
    whole = replace(
        _this_years_card(),
        social_intervention_first_person=58.70,
        social_intervention_per_extra_person=53.36,
    )
    without = replace(_this_years_card(), linear_eur_per_m3=5.0)
    answers = [whole, without, _year_ahead(without)]

    async def fetch(_session: Any) -> WaterTariff:
        return answers.pop(0)

    entry = _entry(hass)
    await _setup(hass, entry, fetch)
    coordinator = entry.runtime_data
    for first, extra in ((58.70, 53.36), (0.0, 0.0)):  # and not into another year
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        tariff = coordinator.data.tariff
        assert tariff.linear_eur_per_m3 == 5.0
        assert tariff.social_intervention_first_person == first
        assert tariff.social_intervention_per_extra_person == extra
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_the_archives_row_without_the_intervention_keeps_the_one_held(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """A row is a fetch like another, and can lack it for the same reason."""
    now = dt_util.utcnow()
    held = replace(
        _this_years_card(),
        social_intervention_first_person=58.70,
        social_intervention_per_extra_person=53.36,
    )
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_CARD_ARCHIVE: True}
    )
    hass_storage[f"{DOMAIN}.{entry.entry_id}.card"] = {
        "version": 1,
        "data": {
            "card": tariff_to_dict(held),
            "fetched_at": (now - timedelta(days=40)).isoformat(),
            "commune": None,
        },
    }
    archived = (replace(_this_years_card(), linear_eur_per_m3=5.0), now - timedelta(days=2))
    with patch.object(WaterCoordinator, "_from_card_archive", return_value=archived):
        await _setup(hass, entry, _down)
    tariff = entry.runtime_data.data.tariff
    assert tariff.linear_eur_per_m3 == 5.0
    assert tariff.social_intervention_first_person == 58.70
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("year", [0, -1])
async def test_a_card_stamped_ahead_of_the_clock_gives_way_to_the_archives(
    hass: HomeAssistant, hass_storage: dict[str, Any], year: int
) -> None:
    """No capture is ever newer than such a stamp, so an outage was sat out on
    the held card. One of an earlier year still does not replace it."""
    held = _this_years_card()
    now = dt_util.utcnow()
    row = tariff_to_dict(replace(held if year == 0 else _year_older(held), publication_label="row"))
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_CARD_ARCHIVE: True}
    )
    hass_storage[f"{DOMAIN}.{entry.entry_id}.card"] = {
        "version": 1,
        "data": {
            "card": tariff_to_dict(held),
            "fetched_at": (now + timedelta(days=400)).isoformat(),
            "commune": None,
        },
    }
    with patch(
        "custom_components.be_water_prices.coordinator._archived_row",
        new=AsyncMock(return_value={**row, "_seen_on": now.date().isoformat()}),
    ):
        await _setup(hass, entry, _down)
    served = entry.runtime_data.data
    assert served.tariff.publication_label == ("row" if year == 0 else held.publication_label)
    assert await hass.config_entries.async_unload(entry.entry_id)
