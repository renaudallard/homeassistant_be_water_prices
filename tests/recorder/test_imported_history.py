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

"""What the reader makes of hand readings imported with import_statistics.

The tool's delta mode (klausj1/homeassistant-statistics 5.5.0,
``convert_deltas_with_newer_reference``) works the sum and the state back
from the first row after the file, and writes one more row an hour before
the first delta. Its conversion is copied here, and the rows go through
Home Assistant's own statistics reader.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest
from homeassistant.components.recorder.statistics import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
    async_import_statistics,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_water_prices.meter_reads import _recorder_ytd_m3
from tests.harness import async_wait_recording_done

_ID = "sensor.water_meter"


def _converted(
    readings: list[tuple[datetime, float]], ref_sum: float, ref_state: float
) -> list[tuple[datetime, float, float]]:
    """The tool's rows for ``readings``, each the water since the one before."""
    total, state = ref_sum, ref_state
    rows = []
    newest_first = list(reversed(readings))
    for n, (start, delta) in enumerate(newest_first):
        total -= delta
        state -= delta
        when = newest_first[n + 1][0] if n + 1 < len(newest_first) else start - timedelta(hours=1)
        rows.append((when, total, state))
    rows.reverse()
    rows.append((readings[-1][0], ref_sum, ref_state))
    return rows


async def _ytd_after_import(hass: HomeAssistant, freezer: Any, ref_state: float) -> float:
    """Readings at 08:00 on 16 January, 1 and 16 February, 1 March, live after."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    tz = dt_util.get_default_time_zone()
    freezer.move_to(datetime(2026, 3, 10, 12, 0, tzinfo=tz))
    days = [date(2026, 1, 16), date(2026, 2, 1), date(2026, 2, 16), date(2026, 3, 1)]
    readings = [(datetime(d.year, d.month, d.day, 8, tzinfo=tz), 0.0) for d in days[:1]]
    readings += [
        (datetime(d.year, d.month, d.day, 8, tzinfo=tz), (d - p).days * 0.3)
        for p, d in pairwise(days)
    ]
    rows = _converted(readings, 0.0, ref_state)
    # The live sensor's own rows, its sum starting at 0 as Home Assistant's does.
    total, state = 0.0, ref_state
    for n in range(2, 10):
        total += 0.3
        state += 0.3
        rows.append((datetime(2026, 3, n, 12, tzinfo=tz), total, state))
    metadata = StatisticMetaData(
        has_mean=False,
        has_sum=True,
        name="Water meter",
        source="recorder",
        statistic_id=_ID,
        unit_of_measurement="m³",
        unit_class="volume",
        mean_type=StatisticMeanType.NONE,
    )
    async_import_statistics(
        hass, metadata, [StatisticData(start=t, sum=s, state=st) for t, s, st in rows]
    )
    await async_wait_recording_done(hass)
    answer = await _recorder_ytd_m3(hass, _ID, date(2026, 1, 1), date(2026, 3, 9))
    assert answer is not None
    return answer[0]


@pytest.mark.asyncio
async def test_imported_readings_under_the_meters_own_register(
    recorder_mock: None, hass: HomeAssistant, freezer: Any
) -> None:
    """The extra row is the statistic's first, its change its sum and below zero.

    It is dropped as a first bucket, and every reading after it counts.
    """
    assert round(await _ytd_after_import(hass, freezer, 1234.0), 2) == 52 * 0.3


@pytest.mark.asyncio
async def test_imported_readings_under_a_counter_started_near_zero(
    recorder_mock: None, hass: HomeAssistant, freezer: Any
) -> None:
    """Every imported state is below zero, and the readings still count."""
    assert round(await _ytd_after_import(hass, freezer, 0.5), 2) == 52 * 0.3
