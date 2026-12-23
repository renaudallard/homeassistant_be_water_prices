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

"""A change saved while the entry is still being set up is not lost.

The first refresh can take minutes on a slow utility, and nothing listens
for a change until it is in.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_water_prices import statistics
from custom_components.be_water_prices.const import (
    CONF_COMMUNE,
    CONF_CONSUMPTION_M3_PER_YEAR,
    CONF_UTILITY,
    CONF_WATER_METER_SENSOR,
    DOMAIN,
)
from custom_components.be_water_prices.providers.base import (
    ExtractorError,
    WaterExtractor,
    WaterTariff,
)
from tests.harness import MockConfigEntry
from tests.test_ha_coordinator import _this_years_card

_GET = "custom_components.be_water_prices.coordinator.get"
_YTD = "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3"


def _extractor(utility: str, fetch: Callable[[Any], Awaitable[WaterTariff]]) -> WaterExtractor:
    async def for_commune(session: Any, _commune: str) -> WaterTariff:
        return await fetch(session)

    return WaterExtractor(
        id=utility, label=utility, region="flanders", fetch=fetch, fetch_for_commune=for_commune
    )


def _entry(hass: HomeAssistant, utility: str, **options: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=utility,
        data={CONF_UTILITY: utility},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80, **options},
        unique_id=f"{DOMAIN}_{utility}",
        version=2,
        minor_version=2,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.parametrize("what", ["utility", "options"])
async def test_a_change_saved_during_setup_is_applied(hass: HomeAssistant, what: str) -> None:
    fetching, go = asyncio.Event(), asyncio.Event()
    fetched: list[str] = []

    def get(utility: str) -> WaterExtractor:
        async def fetch(_session: Any) -> WaterTariff:
            fetched.append(utility)
            fetching.set()
            await go.wait()
            return _this_years_card()

        return _extractor(utility, fetch)

    entry = _entry(hass, "vivaqua")
    with patch(_GET, new=get):
        setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        await fetching.wait()
        assert entry.state is ConfigEntryState.SETUP_IN_PROGRESS
        if what == "utility":
            hass.config_entries.async_update_entry(entry, data={CONF_UTILITY: "farys"})
        else:
            hass.config_entries.async_update_entry(
                entry, options={CONF_CONSUMPTION_M3_PER_YEAR: 120}
            )
        go.set()
        await setup
        await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.state is ConfigEntryState.LOADED
    # Set up twice: on what was there, then on what was saved.
    assert fetched == (["vivaqua", "farys"] if what == "utility" else ["vivaqua", "vivaqua"])
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("site_up", [True, False])
@pytest.mark.parametrize("what", ["utility", "commune"])
async def test_a_change_saved_during_setup_leaves_nothing_of_the_old_card(
    hass: HomeAssistant, what: str, site_up: bool
) -> None:
    """The first fetch is for what was there, and so are the card it holds, the
    cost floor of the year and the price history written off it."""
    fetching, go = asyncio.Event(), asyncio.Event()
    new = ("farys", "gent") if what == "commune" else ("pidpa", None)
    history: list[str] = []

    def get(utility: str) -> WaterExtractor:
        async def fetch(_session: Any, commune: str | None = None) -> WaterTariff:
            fetching.set()
            await go.wait()
            cheap = (utility, commune) == new
            if cheap and not site_up:
                raise ExtractorError("HTTP 503")
            card = _this_years_card()
            return replace(
                card,
                utility=utility,
                publication_label="new" if cheap else "old",
                linear_eur_per_m3=1.0 if cheap else 9.0,
            )

        return WaterExtractor(
            id=utility, label=utility, region="flanders", fetch=fetch, fetch_for_commune=fetch
        )

    async def backfill(_hass: Any, entry: Any, **_kw: Any) -> int:
        history.append(entry.runtime_data.data.tariff.publication_label)
        return 1

    hass.states.async_set("sensor.water_meter", "4075")
    keep = {"card_archive": False, CONF_WATER_METER_SENSOR: "sensor.water_meter"}
    entry = _entry(hass, "farys", **{CONF_COMMUNE: "aalst"}, **keep)
    with (
        patch(_GET, new=get),
        patch(_YTD, new=AsyncMock(return_value=(75.0, 0.0, None))),
        patch.object(statistics, "async_backfill_prices", new=backfill),
    ):
        setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        await fetching.wait()
        hass.config_entries.async_update_entry(
            entry,
            data={CONF_UTILITY: new[0]},
            options={
                CONF_CONSUMPTION_M3_PER_YEAR: 80,
                **keep,
                **({CONF_COMMUNE: new[1]} if new[1] else {}),
            },
        )
        go.set()
        await setup
        await hass.async_block_till_done(wait_background_tasks=True)
        if not site_up:
            # Nothing is held for the new commune or operator to stand in.
            assert entry.state is ConfigEntryState.SETUP_RETRY
        else:
            assert entry.state is ConfigEntryState.LOADED
            coordinator = entry.runtime_data
            card = coordinator.data.tariff
            assert card.publication_label == "new"
            assert coordinator.data.current_year_cost_eur == coordinator._ytd_cost_from_m3(
                card, 75.0, dt_util.now().year
            )
            assert history[-1] == "new"
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_an_undisturbed_setup_does_not_reload(hass: HomeAssistant) -> None:
    fetches: list[int] = []

    async def fetch(_session: Any) -> WaterTariff:
        fetches.append(1)
        return _this_years_card()

    entry = _entry(hass, "vivaqua")
    with patch(_GET, new=lambda utility: _extractor(utility, fetch)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert len(fetches) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("saved", [False, True])
async def test_a_failed_setup_puts_back_only_what_it_dropped(
    hass: HomeAssistant, saved: bool
) -> None:
    """Setup drops a commune the operator no longer serves and puts it back
    when the first fetch fails, which undid what was saved meanwhile."""
    fetching, go = asyncio.Event(), asyncio.Event()

    async def fetch(_session: Any) -> WaterTariff:
        fetching.set()
        await go.wait()
        raise ExtractorError("HTTP 503")

    # In Pidpa's sitemap, and not served by Pidpa.
    entry = _entry(hass, "pidpa", **{CONF_COMMUNE: "antwerpen", "card_archive": False})
    new = {CONF_CONSUMPTION_M3_PER_YEAR: 120, "card_archive": False}
    with patch(_GET, new=lambda utility: _extractor(utility, fetch)):
        setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        await fetching.wait()
        assert CONF_COMMUNE not in entry.options
        if saved:
            hass.config_entries.async_update_entry(entry, options=new)
        go.set()
        assert not await setup
    assert entry.state is ConfigEntryState.SETUP_RETRY
    if saved:
        assert entry.options == new
    else:
        assert entry.options[CONF_COMMUNE] == "antwerpen"
    assert await hass.config_entries.async_unload(entry.entry_id)
