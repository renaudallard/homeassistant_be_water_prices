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

"""The recorder is asked when the frame trails the figure, not on float residue."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_water_prices.const import (
    CONF_CONSUMPTION_M3_PER_YEAR,
    CONF_UTILITY,
    CONF_WATER_METER_SENSOR,
    DOMAIN,
)
from custom_components.be_water_prices.meter_reads import RecorderUnavailable
from custom_components.be_water_prices.providers.base import WaterExtractor, WaterTariff
from tests.harness import MockConfigEntry
from tests.test_ha_coordinator import _fresh_tariff

_YTD = "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3"


async def _fetch(_session: Any) -> WaterTariff:
    return _fresh_tariff()


def _jan_1() -> float:
    """Where the days of an answer begin that has the whole year behind it."""
    return dt_util.start_of_local_day(date(dt_util.now().year, 1, 1)).timestamp()


@asynccontextmanager
async def _metered_year(
    hass: HomeAssistant, *, reading: float, published: float, offset: float
) -> AsyncIterator[tuple[Any, AsyncMock]]:
    """A running entry whose year stands at ``published``, and the query its
    ticks may ask the recorder with."""
    hass.states.async_set("sensor.water_meter", str(reading))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={
            CONF_CONSUMPTION_M3_PER_YEAR: 80,
            CONF_WATER_METER_SENSOR: "sensor.water_meter",
        },
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(_YTD, new=AsyncMock(return_value=(published, 0.0, _jan_1()))) as recorder,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        coordinator._ytd = replace(
            coordinator._ytd,
            meter="sensor.water_meter",
            year=dt_util.now().year,
            m3=published,
            offset_m3=offset,
        )
        # A record built by hand has no question pending on it, whatever
        # the setup tick left for the record it replaces.
        coordinator._ytd_arbitrate = False
        recorder.reset_mock()
        yield coordinator, recorder


async def test_a_frame_that_reproduces_the_figure_to_the_femtolitre_is_not_stale(
    hass: HomeAssistant,
) -> None:
    """1234.567 - (1234.567 - 0.1) is 0.09999999999990905, which is not below 0.1."""
    published, reading = 0.1, 1234.567
    offset = reading - published
    assert reading - offset < published
    async with _metered_year(hass, reading=reading, published=published, offset=offset) as (
        coordinator,
        recorder,
    ):
        ytd_m3, _cost = await coordinator._compute_ytd(_fresh_tariff())
    assert ytd_m3 == published
    recorder.assert_not_awaited()


async def test_a_counter_a_large_draw_brings_back_has_the_recorder_asked(
    hass: HomeAssistant,
) -> None:
    """It lost its total at 21.6, 27.3 into the year, and drew 8.8 since.

    Below where it stood each tick asks the recorder. A pool filled in an
    afternoon takes it past that, and the frame then put 49.7 m3 on a year
    of 71.3 with nothing left to ask by.
    """
    async with _metered_year(hass, reading=8.8, published=36.1, offset=21.6 - 27.3) as (
        coordinator,
        recorder,
    ):
        for reading in ("9.0", "44.0"):
            hass.states.async_set("sensor.water_meter", reading)
            await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == pytest.approx(49.7)
        recorder.return_value = (71.3, 0.0, _jan_1())
        ytd_m3, _cost = await coordinator._compute_ytd(_fresh_tariff())
    assert ytd_m3 == pytest.approx(71.3)


async def test_a_large_step_has_the_recorder_asked_until_it_has_seen_it(
    hass: HomeAssistant,
) -> None:
    """A pool, or the way back up from a reading 20 m3 too low.

    The frame agrees with either from the moment it takes it, so nothing
    else has the tick ask which it was, and it stood until January.
    """
    async with _metered_year(hass, reading=1010.0, published=10.0, offset=1000.0) as (
        coordinator,
        recorder,
    ):
        hass.states.async_set("sensor.water_meter", "1030.0")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == pytest.approx(30.0)

        published, asked = [], []
        for since in (None, _jan_1(), _jan_1(), _jan_1()):
            recorder.return_value = (10.1, 0.0, since)
            ytd_m3, _cost = await coordinator._compute_ytd(_fresh_tariff())
            published.append(ytd_m3)
            asked.append(recorder.await_count)
    # Until an answer has days, and once more for the answer it took.
    assert asked == [1, 2, 3, 3]
    assert published == pytest.approx([30.0, 10.1, 10.1, 10.1])


async def test_a_question_raised_on_its_own_is_saved(hass: HomeAssistant) -> None:
    """A counter that starts again from 0 moves no figure. A pool can bring it
    back to where it stood while Home Assistant is off, and nothing would ask
    for the water it drew before that."""
    async with _metered_year(hass, reading=30.0, published=30.0, offset=0.0) as (
        coordinator,
        _recorder,
    ):
        coordinator._cycle_dirty = True
        await coordinator.async_save_ytd_state()
        asked = [(await coordinator._store.async_load())["arbitrate"]]
        hass.states.async_set("sensor.water_meter", "0.2")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 30.0
        # Without an unload: Home Assistant stops without one.
        asked.append((await coordinator._store.async_load())["arbitrate"])
    assert asked == [False, True]


async def test_a_report_that_changes_nothing_writes_nothing(hass: HomeAssistant) -> None:
    """A meter can say the same again every few seconds, with its signal
    strength in an attribute. Until the next daily refresh each of those put
    off the write the last draw had scheduled, or brought another one."""
    async with _metered_year(hass, reading=1010.0, published=10.0, offset=1000.0) as (
        coordinator,
        _recorder,
    ):
        with patch.object(coordinator._store, "async_delay_save") as scheduled:
            for signal, reading in enumerate(("1010.1", "1010.1", "1010.1", "1010.2")):
                hass.states.async_set("sensor.water_meter", reading, {"signal": signal})
                await hass.async_block_till_done()
    assert scheduled.call_count == 2


async def test_a_report_during_an_unload_writes_nothing_later(hass: HomeAssistant) -> None:
    """The entry can be set up again before that write would land."""
    async with _metered_year(hass, reading=1010.0, published=10.0, offset=1000.0) as (
        coordinator,
        _recorder,
    ):
        assert await hass.config_entries.async_unload(coordinator.entry.entry_id)
        hass.states.async_set("sensor.water_meter", "1010.1")
        with patch.object(coordinator._store, "async_delay_save") as scheduled:
            coordinator._recompute_live_ytd(hass.states.get("sensor.water_meter"))
    scheduled.assert_not_called()


@pytest.mark.parametrize("reading", ["1030.0", "1055.0"])
async def test_a_question_stands_while_the_recorder_looks(
    hass: HomeAssistant, reading: str
) -> None:
    """Home Assistant can stop before the answer is in, or a reading come in
    that raises the next one."""
    async with _metered_year(hass, reading=1030.0, published=30.0, offset=1000.0) as (
        coordinator,
        recorder,
    ):
        coordinator._ytd_arbitrate = True

        async def looking(*_args: Any, stands: Any, **_kwargs: Any) -> tuple[float, float, float]:
            hass.states.async_set("sensor.water_meter", reading)
            await hass.async_block_till_done()
            assert coordinator._cycle_state()["arbitrate"] is True
            assert stands() == float(reading)
            return 30.0, 0.0, _jan_1()

        recorder.side_effect = looking
        await coordinator._compute_ytd(_fresh_tariff())
        assert coordinator._ytd_arbitrate is (reading == "1055.0")


async def test_a_frame_built_while_the_recorder_looks_has_it_asked_again(
    hass: HomeAssistant,
) -> None:
    """The meter comes back meanwhile. The answer can hold a misread whose
    correction the recorder has yet to compile, and the frame repeats it."""
    async with _metered_year(hass, reading=1030.0, published=30.0, offset=1000.0) as (
        coordinator,
        recorder,
    ):
        hass.states.async_set("sensor.water_meter", "unavailable")
        await hass.async_block_till_done()
        coordinator._ytd = replace(coordinator._ytd, offset_m3=None, recorder_hwm=30.0)

        async def looking(*_args: Any, **_kwargs: Any) -> tuple[float, float, float]:
            hass.states.async_set("sensor.water_meter", "1030.0")
            await hass.async_block_till_done()
            return 30.0, 0.0, _jan_1()

        recorder.side_effect = looking
        await coordinator._compute_ytd(_fresh_tariff())
        assert coordinator._ytd.offset_m3 == 1000.0
        assert coordinator._ytd_arbitrate is True


async def test_a_query_that_fails_leaves_the_question_to_the_next_tick(
    hass: HomeAssistant,
) -> None:
    """A replaced meter, and a database that was locked when the tick asked.

    The question went with the failed query, and the year stayed on the new
    register without the water of the old one.
    """
    async with _metered_year(hass, reading=3.0, published=3.0, offset=0.0) as (
        coordinator,
        recorder,
    ):
        coordinator._ytd_arbitrate = True
        recorder.side_effect = RecorderUnavailable("database is locked")
        ytd_m3, _cost = await coordinator._compute_ytd(_fresh_tariff())
        assert ytd_m3 == 3.0

        recorder.side_effect = None
        recorder.return_value = (71.3, 0.0, _jan_1())
        for _ in range(2):
            ytd_m3, _cost = await coordinator._compute_ytd(_fresh_tariff())
    assert ytd_m3 == pytest.approx(71.3)


async def test_a_meter_without_statistics_is_asked_about_once(hass: HomeAssistant) -> None:
    """It never has the days a question waits for."""
    async with _metered_year(hass, reading=1030.0, published=30.0, offset=1000.0) as (
        coordinator,
        recorder,
    ):
        coordinator._ytd_arbitrate = True
        recorder.return_value = None
        for _tick in range(2):
            ytd_m3, _cost = await coordinator._compute_ytd(_fresh_tariff())
            assert ytd_m3 == 30.0
    recorder.assert_awaited_once()


async def test_a_tick_that_only_missed_the_meter_leaves_no_question(hass: HomeAssistant) -> None:
    async with _metered_year(hass, reading=1030.0, published=30.0, offset=1000.0) as (
        coordinator,
        recorder,
    ):
        for reading in ("unavailable", "1030.1"):
            hass.states.async_set("sensor.water_meter", reading)
            await hass.async_block_till_done()
            ytd_m3, _cost = await coordinator._compute_ytd(_fresh_tariff())
    assert ytd_m3 == pytest.approx(30.1)
    recorder.assert_awaited_once()


@pytest.mark.parametrize(
    ("reading", "days"), [("unavailable", True), ("0", True), ("1030.0", False)]
)
async def test_a_question_stands_until_its_answer_can_be_weighed(
    hass: HomeAssistant, reading: str, days: bool
) -> None:
    """The meter was out of sight at that tick, or Home Assistant had just
    started and had not compiled the days it was down for yet."""
    async with _metered_year(hass, reading=1030.0, published=30.0, offset=1000.0) as (
        coordinator,
        recorder,
    ):
        coordinator._ytd_arbitrate = True
        hass.states.async_set("sensor.water_meter", reading)
        await hass.async_block_till_done()
        recorder.return_value = (10.1, 0.0, _jan_1() if days else None)
        ytd_m3, _cost = await coordinator._compute_ytd(_fresh_tariff())
        assert ytd_m3 == 30.0

        hass.states.async_set("sensor.water_meter", "1030.1")
        await hass.async_block_till_done()
        recorder.return_value = (10.2, 0.0, _jan_1())
        ytd_m3, _cost = await coordinator._compute_ytd(_fresh_tariff())
    assert ytd_m3 == pytest.approx(10.2)
