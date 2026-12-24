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
"""The live year after a meter misread for a while and came back.

The reading and the recorder's answer reach the year in different rounds,
so these drive the coordinator and Home Assistant's own statistics
compiler together.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.be_water_prices.coordinator import WaterCoordinator
from tests.harness import async_wait_recording_done, do_adhoc_statistics
from tests.recorder.test_meter_without_statistics import (
    _METER,
    _TOTAL,
    _setup,
    _tick,
    _vivaqua,  # noqa: F401
    auto_enable_custom_integrations,  # noqa: F401
)


async def _read(hass: HomeAssistant, freezer: Any, at: datetime, m3: float) -> None:
    """The meter showing ``m3`` at ``at``."""
    freezer.move_to(at.replace(tzinfo=dt_util.get_default_time_zone()))
    hass.states.async_set(_METER, str(round(m3, 3)), _TOTAL)
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)


async def _hour_read(hass: HomeAssistant, freezer: Any, at: datetime, m3: float) -> None:
    """The same, with the hour closed and compiled after it."""
    await _read(hass, freezer, at, m3)
    end = at.replace(tzinfo=dt_util.get_default_time_zone(), minute=55)
    freezer.move_to(end.replace(second=1))
    do_adhoc_statistics(hass, start=end.astimezone(dt_util.UTC))
    await async_wait_recording_done(hass)


async def _low_for_a_while(
    hass: HomeAssistant, freezer: Any, coordinator: WaterCoordinator, at: datetime, m3: float
) -> None:
    """The meter showing ``m3`` for long enough that the frame follows it."""
    for index in range(3):
        await _read(hass, freezer, at + timedelta(minutes=6 * index), m3 + index / 100)
        # The frozen clock holds the monotonic one still as well.
        assert coordinator._ytd_last_fold_at is not None
        coordinator._ytd_last_fold_at -= 360


async def _started(
    hass: HomeAssistant, freezer: Any, before: list[tuple[datetime, float]]
) -> WaterCoordinator:
    await hass.config.async_set_time_zone("Europe/Brussels")
    assert await async_setup_component(hass, "sensor", {})
    for at, m3 in before:
        await _hour_read(hass, freezer, at, m3)
    _entry, coordinator = await _setup(hass)
    return coordinator


@pytest.mark.usefixtures("_vivaqua")
@pytest.mark.asyncio
async def test_a_misread_the_recorder_was_asked_during_comes_back_out(
    hass: HomeAssistant, freezer: Any
) -> None:
    """50 m3 too high for half an hour, with a refresh in between."""
    coordinator = await _started(
        hass,
        freezer,
        [
            (datetime(2025, 12, 30, 23, 50), 499.8),
            (datetime(2025, 12, 31, 23, 50), 500.0),
            (datetime(2026, 3, 1, 23, 50), 510.0),
            (datetime(2026, 3, 2, 8, 50), 510.3),
        ],
    )
    await _tick(hass, coordinator)
    await _read(hass, freezer, datetime(2026, 3, 2, 10, 20), 560.6)
    await _hour_read(hass, freezer, datetime(2026, 3, 2, 10, 40), 560.7)
    await _tick(hass, coordinator)
    assert coordinator.data.ytd_consumption_m3 == pytest.approx(60.7)

    await _hour_read(hass, freezer, datetime(2026, 3, 2, 11, 20), 510.4)
    for day in (3, 4):
        await _hour_read(hass, freezer, datetime(2026, 3, day, 9, 50), 510.4 + day / 10)
        await _tick(hass, coordinator)

    assert coordinator.data.ytd_consumption_m3 == pytest.approx(10.8)


@pytest.mark.parametrize("low", [1509.6, 0.0])
@pytest.mark.usefixtures("_vivaqua")
@pytest.mark.asyncio
async def test_a_low_misread_in_a_year_the_meter_drove_comes_back_out(
    hass: HomeAssistant, freezer: Any, low: float
) -> None:
    """The year turned with the meter in sight, so nobody asked the recorder yet."""
    coordinator = await _started(
        hass,
        freezer,
        [
            (datetime(2025, 12, 29, 23, 50), 1518.6),
            (datetime(2025, 12, 30, 23, 50), 1518.8),
        ],
    )
    await _hour_read(hass, freezer, datetime(2025, 12, 31, 23, 50), 1519.6)
    await _tick(hass, coordinator)
    await _hour_read(hass, freezer, datetime(2026, 1, 1, 9, 50), 1519.8)
    await _tick(hass, coordinator)

    await _read(hass, freezer, datetime(2026, 1, 2, 7, 0), 1520.0)
    await _low_for_a_while(hass, freezer, coordinator, datetime(2026, 1, 2, 7, 10), low)
    await _hour_read(hass, freezer, datetime(2026, 1, 2, 7, 30), 1520.1)
    for day in (2, 3, 4, 5):
        await _hour_read(hass, freezer, datetime(2026, 1, day, 9, 50), 1520.1 + day / 10)
        await _tick(hass, coordinator)

    assert coordinator.data.ytd_consumption_m3 == pytest.approx(1.0, abs=0.05)


@pytest.mark.parametrize("restarts", [False, True])
@pytest.mark.usefixtures("_vivaqua")
@pytest.mark.asyncio
async def test_the_way_back_up_from_a_low_night_is_not_water(
    hass: HomeAssistant, freezer: Any, restarts: bool
) -> None:
    """20 m3 too low from one evening to the next.

    The frame followed the low reading, and coming back up is less than one
    report may add, so the year took it on sight and had 31.4 for 11.4 until
    January. Nor may it stand where Home Assistant restarts every day, and
    no refresh comes but the first.
    """
    coordinator = await _started(
        hass,
        freezer,
        [
            (datetime(2025, 12, 30, 23, 50), 1199.8),
            (datetime(2025, 12, 31, 23, 50), 1200.0),
            (datetime(2026, 2, 9, 22, 50), 1210.0),
            (datetime(2026, 2, 10, 8, 50), 1210.3),
        ],
    )
    await _tick(hass, coordinator)
    await _low_for_a_while(hass, freezer, coordinator, datetime(2026, 2, 10, 20, 10), 1190.3)
    await _hour_read(hass, freezer, datetime(2026, 2, 10, 20, 50), 1190.4)
    await _hour_read(hass, freezer, datetime(2026, 2, 11, 8, 50), 1190.6)
    await _tick(hass, coordinator)
    await _hour_read(hass, freezer, datetime(2026, 2, 11, 20, 50), 1210.9)

    for day, m3 in ((12, 1211.1), (13, 1211.4)):
        await _hour_read(hass, freezer, datetime(2026, 2, day, 9, 50), m3)
        if restarts:
            assert await hass.config_entries.async_reload(coordinator.entry.entry_id)
            # The meter is read behind the setup.
            await hass.async_block_till_done(wait_background_tasks=True)
            coordinator = coordinator.entry.runtime_data
        else:
            await _tick(hass, coordinator)

    assert coordinator.data.ytd_consumption_m3 == pytest.approx(11.4)


@pytest.mark.usefixtures("_vivaqua")
@pytest.mark.asyncio
async def test_a_year_that_began_on_a_low_reading_comes_right(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The first reading of 1 January was 20 m3 too low.

    The meter drives the year from there, so the first answer the recorder
    gives that year is the one that has to take the 20 m3 back out.
    """
    coordinator = await _started(
        hass,
        freezer,
        [(datetime(2025, 12, 29, 22, 50), 844.0), (datetime(2025, 12, 30, 8, 50), 844.3)],
    )
    await _tick(hass, coordinator)
    await _hour_read(hass, freezer, datetime(2025, 12, 31, 8, 50), 844.6)
    await _tick(hass, coordinator)
    await _hour_read(hass, freezer, datetime(2025, 12, 31, 22, 50), 844.8)

    await _hour_read(hass, freezer, datetime(2026, 1, 1, 0, 10), 824.8)
    await _read(hass, freezer, datetime(2026, 1, 1, 8, 50), 844.9)
    assert coordinator.data.ytd_consumption_m3 == pytest.approx(20.1)
    for day in (2, 3):
        await _hour_read(hass, freezer, datetime(2026, 1, day, 9, 50), 844.8 + day / 10)
        await _tick(hass, coordinator)

    assert coordinator.data.ytd_consumption_m3 == pytest.approx(0.3)
