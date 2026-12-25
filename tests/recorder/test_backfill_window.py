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

"""The price backfill against Home Assistant's own statistics compiler.

The recorder writes an hour's long-term rows itself, ten seconds after
the hour, and inserts them without an upsert. A row the backfill
imported first made that insert fail, and the recorder rolled back the
whole period for every entity in the house.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import DEFAULT, AsyncMock, MagicMock, Mock, patch

import pytest
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import CompileMissingStatisticsTask
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.be_water_prices import statistics as statistics_module
from custom_components.be_water_prices.const import CONF_UTILITY, DOMAIN
from custom_components.be_water_prices.coordinator import CoordinatorData
from custom_components.be_water_prices.providers.base import WaterTariff
from custom_components.be_water_prices.sensor import EUR_PER_M3
from custom_components.be_water_prices.statistics import (
    _async_compiled_until,
    _async_has_statistics_before,
    async_backfill_prices,
)
from tests.harness import (
    MockConfigEntry,
    async_wait_recording_done,
    do_adhoc_statistics,
)
from tests.recorder.test_year_backfill import _Busy
from tests.test_ha_coordinator import _fresh_tariff

_TEMPERATURE = "sensor.temperature"
_CARD_STARTS = date.today() - timedelta(days=2)


async def _entry_on(
    hass: HomeAssistant, card: WaterTariff, *keys: str
) -> tuple[MockConfigEntry, list[str]]:
    """An entry on ``card`` and its sensors ``keys``, none of them running."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    assert await async_setup_component(hass, "sensor", {})
    await hass.async_block_till_done()

    entry = MockConfigEntry(domain=DOMAIN, data={CONF_UTILITY: "vivaqua"})
    entry.add_to_hass(hass)
    coordinator = MagicMock()
    coordinator.data = CoordinatorData(
        tariff=card,
        fetched_at=datetime.now(UTC),
        snapshot_age_hours=0.0,
        snapshot_stale=False,
    )
    entry.runtime_data = coordinator
    registry = er.async_get(hass)
    return entry, [
        registry.async_get_or_create(
            "sensor", DOMAIN, f"{entry.entry_id}_{key}", suggested_object_id=f"v_{key}"
        ).entity_id
        for key in keys
    ]


def _record(hass: HomeAssistant, sid: str, starts: Iterable[datetime], mean: float) -> None:
    """Have the recorder hold ``sid`` at ``mean`` in the hours from ``starts``."""
    async_import_statistics(
        hass,
        StatisticMetaData(
            mean_type=StatisticMeanType.ARITHMETIC,
            has_sum=False,
            name=None,
            source="recorder",
            statistic_id=sid,
            unit_class=None,
            unit_of_measurement=EUR_PER_M3,
        ),
        [StatisticData(start=start, mean=mean, min=mean, max=mean) for start in starts],
    )


def _midnight(day: date) -> datetime:
    return dt_util.as_utc(dt_util.start_of_local_day(day))


def _hours(first: date, end: datetime) -> list[datetime]:
    """The hours from the start of ``first`` to ``end``."""
    start = _midnight(first)
    return [start + timedelta(hours=n) for n in range(int((end - start) / timedelta(hours=1)))]


async def _means(hass: HomeAssistant, sid: str) -> dict[datetime, float | None]:
    """What the recorder holds of ``sid``, by hour."""
    await async_wait_recording_done(hass)
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        _midnight(date(2026, 1, 1)),
        None,
        {sid},
        "hour",
        None,
        {"mean"},
    )
    return {dt_util.utc_from_timestamp(row["start"]): row["mean"] for row in stats.get(sid, [])}


async def _backfill_after(
    hass: HomeAssistant,
    freezer: Any,
    compiled: int,
    backfill_at: timedelta,
    back: timedelta = timedelta(hours=3),
    clear: bool = False,
) -> tuple[datetime, list[Any]]:
    """Compile ``compiled`` five-minute periods of an hour, then backfill.

    Returns the hour the periods were compiled in and the rows handed to
    the recorder, which still go through to it.
    """
    card = replace(_fresh_tariff(), valid_from=_CARD_STARTS)
    entry, (basis,) = await _entry_on(hass, card, "basis_rate")

    # Past the run marker the recorder stamps on a new database.
    zero = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    for period in range(compiled):
        moment = zero + timedelta(minutes=5 * period)
        freezer.move_to(moment)
        hass.states.async_set(
            basis, "2.5", {"state_class": "measurement", "unit_of_measurement": EUR_PER_M3}
        )
        hass.states.async_set(
            _TEMPERATURE, "20.0", {"state_class": "measurement", "unit_of_measurement": "°C"}
        )
        await async_wait_recording_done(hass)
        do_adhoc_statistics(hass, start=moment)
        await async_wait_recording_done(hass)

    imported: list[Any] = []

    def _import(*args: Any, **kwargs: Any) -> None:
        imported.append(args[2])
        async_import_statistics(*args, **kwargs)

    freezer.move_to(zero + backfill_at)
    with patch(
        "homeassistant.components.recorder.statistics.async_import_statistics",
        side_effect=_import,
    ):
        assert await async_backfill_prices(hass, entry, start=zero - back, clear=clear) > 0
        await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)
    return zero, imported


async def _temperature_hours(hass: HomeAssistant, start: datetime, hours: int) -> list[float]:
    stats = await hass.async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        start + timedelta(hours=hours),
        {_TEMPERATURE},
        "hour",
        None,
        {"mean"},
    )
    return [row["mean"] for row in stats.get(_TEMPERATURE, [])]


@pytest.mark.asyncio
async def test_the_backfill_stays_behind_the_recorder(
    recorder_mock: None,
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A backfill at hh:00:05 must leave the hour that just ended alone.

    That hour is compiled at hh:00:10. Importing its row first cost every
    entity its hourly statistics for it, the temperature here included.
    """
    zero, imported = await _backfill_after(
        hass, freezer, compiled=11, backfill_at=timedelta(hours=1, seconds=5)
    )

    # The recorder's own compile of the hour, ten seconds after it.
    freezer.move_to(zero + timedelta(hours=1, seconds=10))
    do_adhoc_statistics(hass, start=zero + timedelta(minutes=55))
    await async_wait_recording_done(hass)

    assert "Blocked attempt to insert duplicated statistic rows" not in caplog.text
    assert await _temperature_hours(hass, zero, 1) == [20.0]
    # The last compiled hour ends at zero, and nothing was written past it.
    assert imported[-1][-1]["start"] + timedelta(hours=1) <= zero


@pytest.mark.asyncio
async def test_the_backfill_starts_no_earlier_than_its_card(
    recorder_mock: None, hass: HomeAssistant, freezer: Any
) -> None:
    """Asked for further back, it would draw this year's rate over last year's."""
    _zero, imported = await _backfill_after(
        hass,
        freezer,
        compiled=11,
        backfill_at=timedelta(hours=1, seconds=5),
        back=timedelta(days=30),
    )
    first = dt_util.start_of_local_day(_CARD_STARTS)
    assert imported and {rows[0]["start"] for rows in imported} == {first}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("clear", "marker_lost"),
    [
        pytest.param(False, False, id="overwrites"),
        pytest.param(True, False, id="clears"),
        pytest.param(True, True, id="clears, then cannot read the marker"),
    ],
)
async def test_the_backfill_leaves_the_downtime_to_the_catch_up(
    recorder_mock: None,
    hass: HomeAssistant,
    freezer: Any,
    caplog: pytest.LogCaptureFixture,
    clear: bool,
    marker_lost: bool,
) -> None:
    """Every hour the host was off is the recorder's to compile at startup.

    The catch-up only runs once Home Assistant has started, after the
    setup-time backfill. Ending an hour before the clock is not enough
    here: only the recorder's own run marker says where it stopped, and what
    a clear writes back afterwards goes by it too, or is not written.
    """
    read = statistics_module._newest_statistics_run
    reads = Mock(side_effect=[DEFAULT, OSError] if marker_lost else None, wraps=read)
    with patch.object(statistics_module, "_newest_statistics_run", reads):
        zero, imported = await _backfill_after(
            hass, freezer, compiled=6, backfill_at=timedelta(hours=3, minutes=1), clear=clear
        )
    assert reads.call_count == 1 + clear

    get_instance(hass).queue_task(CompileMissingStatisticsTask())
    await async_wait_recording_done(hass)

    assert "Blocked attempt to insert duplicated statistic rows" not in caplog.text
    assert await _temperature_hours(hass, zero, 3) == [20.0, 20.0, 20.0]
    assert imported[-1][-1]["start"] + timedelta(hours=1) <= zero


@pytest.mark.parametrize(("years", "older"), [((2026,), False), ((2025, 2026), True)])
async def test_a_line_written_this_year_holds_no_earlier_history(
    recorder_mock: None, hass: HomeAssistant, years: tuple[int, ...], older: bool
) -> None:
    """Home Assistant reads whole months, so January counted as older than
    1 January, and the comfort rate of an operator left behind was kept."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    sid = "sensor.water_comfort_rate"
    for year in years:
        first = _midnight(date(year, 1, 1))
        _record(hass, sid, (first + timedelta(days=n) for n in range(3)), 5.85)
    await async_wait_recording_done(hass)
    cutoff = _midnight(date(2026, 1, 1))
    assert await _async_has_statistics_before(hass, sid, cutoff) is older


# 10:30 in Brussels, ten o'clock compiled.
_IN_JANUARY = pytest.mark.freeze_time("2027-01-05 09:30:00+00:00")
_TEN = datetime(2027, 1, 5, 9, tzinfo=UTC)


@_IN_JANUARY
@pytest.mark.parametrize(
    ("starts", "ends", "since", "cleared"),
    [
        pytest.param(
            date(2026, 1, 1), date(2027, 3, 31), date(2026, 12, 28), True, id="covers it all"
        ),
        pytest.param(
            date(2026, 1, 1), date(2026, 12, 31), date(2026, 12, 28), False, id="over at New Year"
        ),
        pytest.param(
            date(2027, 1, 1), date(2027, 12, 31), date(2026, 12, 28), False, id="from New Year on"
        ),
        pytest.param(
            date(2026, 1, 1), date(2026, 12, 31), date(2027, 1, 1), False, id="covers none of it"
        ),
    ],
)
async def test_a_clear_deletes_no_hour_the_card_leaves_out(
    recorder_mock: None,
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    starts: date,
    ends: date,
    since: date,
    cleared: bool,
) -> None:
    """Asked for from 28 December, a card that covers one side of New Year
    alone had the hours of the other deleted, and nothing wrote them back.
    What sits before the start date goes with a clear, as it says."""
    entry, (sid,) = await _entry_on(
        hass, replace(_fresh_tariff(ends), valid_from=starts), "basis_rate"
    )
    held = _hours(date(2026, 12, 20), _TEN)
    _record(hass, sid, held, 1.0)
    asked = _midnight(since)
    caplog.set_level(logging.INFO)
    await async_backfill_prices(hass, entry, start=asked, clear=True)
    after = await _means(hass, sid)
    first, end = max(asked, _midnight(starts)), _midnight(ends + timedelta(days=1))
    written = {hour for hour in held if first <= hour < end}
    assert {hour for hour, mean in after.items() if mean != 1.0} == written
    assert set(after) == (written if cleared else set(held))
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("nothing cleared" in r.getMessage() for r in warned) is not cleared
    assert ("cleared first" in caplog.text) is cleared


@_IN_JANUARY
@pytest.mark.parametrize("stopped", [False, True])
async def test_an_hour_compiled_before_the_clear_is_written_back(
    recorder_mock: None, hass: HomeAssistant, freezer: Any, stopped: bool
) -> None:
    """The recorder, behind on its work, has yet to compile ten to eleven when
    the backfill reads how far it is, and does so before it comes to the
    clear, which deletes that hour with the rest. The call does not wait for
    it, and what writes the hour back outlives a reload of the entry. Stopped
    while the second sensor's rows are built, the call leaves that one as it
    was; its statistics used to be deleted first."""
    card = replace(_fresh_tariff(), valid_from=date(2027, 1, 1))
    entry, sids = await _entry_on(hass, card, "basis_rate", "all_in_basis")
    held = _hours(date(2026, 12, 20), _TEN)
    for sid in sids:
        hass.states.async_set(
            sid, "1.0", {"state_class": "measurement", "unit_of_measurement": EUR_PER_M3}
        )
        _record(hass, sid, held, 1.0)
    await async_wait_recording_done(hass)

    gate = threading.Event()
    freezer.move_to(_TEN + timedelta(hours=1, seconds=10))
    get_instance(hass).queue_task(_Busy(gate))
    do_adhoc_statistics(hass, start=_TEN + timedelta(minutes=55))
    # Four days and ten hours of rows: four turns given for each sensor.
    turns = AsyncMock(
        side_effect=[None] * 5 + ([asyncio.CancelledError] if stopped else [None] * 3)
    )
    with (
        patch.object(statistics_module, "BACKFILL_YIELD_EVERY", 24),
        patch.object(statistics_module, "asyncio", SimpleNamespace(sleep=turns)),
        pytest.raises(asyncio.CancelledError) if stopped else nullcontext(),
    ):
        await async_backfill_prices(hass, entry, start=_midnight(date(2027, 1, 1)), clear=True)
    await entry._async_process_on_unload(hass)
    assert await _async_compiled_until(hass) == _TEN
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    written = _hours(date(2027, 1, 1), _TEN + timedelta(hours=1))
    first, second = [await _means(hass, sid) for sid in sids]
    assert list(first) == written
    assert list(second) == (held + written[-1:] if stopped else written)
    assert {hour for hour, mean in first.items() if mean == 1.0} == set()
    assert {hour for hour, mean in second.items() if mean == 1.0} == (
        set(held) if stopped else set()
    )
