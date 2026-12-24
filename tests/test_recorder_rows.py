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

"""How the daily statistics buckets are summed into a year's consumption."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date, timedelta
from itertools import pairwise
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.be_water_prices import meter_reads as co
from custom_components.be_water_prices.daily_rows import _admitted_changes

_ROWS = "custom_components.be_water_prices.meter_reads._recorder_daily_rows"


def _row(day: date, *, change: float, state: float, total: float) -> dict[str, Any]:
    return {
        "start": dt_util.start_of_local_day(day).timestamp(),
        "change": change,
        "sum": total,
        "state": state,
    }


def _year_rows(
    year: int,
    m3: float,
    *,
    away: tuple[date, date] | None = None,
    odd: dict[date, float] | None = None,
    reset: date | None = None,
) -> list[dict[str, Any]]:
    """A bucket on each day of ``year`` drawing ``m3``, register and sum climbing.

    A bucket on 20 December of the year before proves the meter predates
    the year. No day inside ``away`` has a bucket, a day in ``odd`` draws
    its own volume, and on ``reset`` the register restarts at that day's
    change, the shape the recorder's reset arithmetic leaves behind.
    """
    register, running = 900.0, 800.0
    rows = [_row(date(year - 1, 12, 20), change=1.0, state=register, total=running)]
    day = date(year, 1, 1)
    while day.year == year:
        if away is None or not away[0] <= day <= away[1]:
            change = (odd or {}).get(day, m3)
            register = change if day == reset else register + change
            running += change
            rows.append(_row(day, change=change, state=register, total=running))
        day += timedelta(days=1)
    return rows


def _compiled(
    first: date,
    days: Iterable[Sequence[float]],
    *,
    stood: float,
    increasing: bool = True,
    total: float = 5000.0,
) -> list[dict[str, Any]]:
    """The rows Home Assistant compiles for a total_increasing meter that
    reads ``days`` from ``first`` on, one day's readings in each.

    Less than nine tenths of the reading before, ``stood`` ahead of the
    first, is a meter that started again, and all it then reads is added to
    the sum. That of a total sensor, not ``increasing``, follows it down. A
    day without a reading has no row. ``total`` is the sum until then, 0 for a
    sensor that is new.
    """
    rows = []
    for offset, readings in enumerate(days):
        was = total
        for reading in readings:
            restarts = increasing and reading < 0.9 * stood
            total += reading if restarts else reading - stood
            stood = reading
        if readings:
            day = first + timedelta(days=offset)
            rows.append(_row(day, change=total - was, state=stood, total=total))
    return rows


async def _year_to_date(rows: list[dict[str, Any]], until: date) -> tuple[float, float, Any]:
    """What the reader makes of ``rows`` for 2026 up to ``until``."""
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        read = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), until)  # type: ignore[arg-type]
    assert read is not None
    return read


# A counter that starts again from 0 twice in a week, from 5.0 on, and draws
# 2.4 in all.
_TWICE_FROM_0 = [(5.3,), (5.6, 0.1), (0.4,), (0.7,), (1.0, 0.2), (0.5,), (0.8,)]
# One that does from 12 and from 11, and stands at 12 again.
_TWICE_FROM_12 = [
    *[(8.0,), (12.0, 0.0), (3.0,), (6.0,), (9.0,)],
    *[(11.0, 0.0, 0.2), (3.0,), (6.0,), (9.0,), (12.0,)],
]
# Ten days of 0.3 each on a register that started again.
_CLIMB = [(round(0.3 * n, 1),) for n in range(1, 11)]


async def test_a_day_whose_change_is_the_whole_register_is_not_water() -> None:
    """A meter that dipped to 0 and came back shows its register as one day's change.

    Home Assistant treats the dip as a reset and adds the recovered
    reading to the sum. Billed into the year it became the high-water
    mark and pinned both sensors until January. The register's climb
    over the day is still that day's water, though: dropping the day
    whole left every later answer short by it while still climbing, and
    the fold took that short answer for the year's.
    """
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=4000.3, total=100.3),
        # 0.2 before the dip, then the whole recovered register.
        _row(date(2026, 3, 2), change=4000.9, state=4000.7, total=4101.2),
        _row(date(2026, 3, 3), change=0.2, state=4000.9, total=4101.4),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 3))  # type: ignore[arg-type]
    assert total == pytest.approx(0.9)  # 4000.0 -> 4000.9


async def test_a_register_that_comes_back_lower_is_still_refused() -> None:
    """A dip that recovers onto a different register has no climb to read.

    The register before it stands above the one after, so whatever the
    day drew cannot be told from the swap, and the day is dropped as it
    always was.
    """
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=4000.3, total=100.3),
        _row(date(2026, 3, 2), change=12.2, state=12.0, total=112.5),
        _row(date(2026, 3, 3), change=0.2, state=12.2, total=112.7),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 3))  # type: ignore[arg-type]
    assert total == pytest.approx(0.5)


async def test_a_climb_no_day_could_hold_is_still_refused() -> None:
    """A dip that recovers onto a re-based register climbs by the re-base.

    The day's bound applies to the climb as it does to any other change,
    or the counter re-based from 4000.3 to 8050.0 would bill 4049.7 m3.
    """
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=4000.3, total=100.3),
        _row(date(2026, 3, 2), change=8050.2, state=8050.0, total=8150.5),
        _row(date(2026, 3, 3), change=0.2, state=8050.2, total=8150.7),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 3))  # type: ignore[arg-type]
    assert total == pytest.approx(0.5)


async def test_the_day_a_meter_returns_carries_the_whole_absence() -> None:
    """A bucket is not always one day of water.

    Home Assistant compiles nothing while a meter is away and attributes
    the whole absence to the bucket it comes back in, so reading that as
    one day made it look like a re-based register. Dropping it cost the
    outage rather than the day: a household on a cubic metre a day, away
    from January to April, lost 105 m3 and the year was re-anchored under
    it, near 1100 EUR on a Farys bill.
    """
    rows = [
        _row(date(2026, 1, 1), change=1.0, state=1001.0, total=901.0),
        _row(date(2026, 1, 2), change=1.0, state=1002.0, total=902.0),
        _row(date(2026, 1, 3), change=1.0, state=1003.0, total=903.0),
        _row(date(2026, 1, 4), change=1.0, state=1004.0, total=904.0),
        # Away until 20 April, and the day it returns holds all of it.
        _row(date(2026, 4, 20), change=105.0, state=1109.0, total=1009.0),
        _row(date(2026, 4, 21), change=1.0, state=1110.0, total=1010.0),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 4, 21))  # type: ignore[arg-type]
    assert total == 110.0


async def test_an_absence_over_new_year_is_measured_from_december() -> None:
    """A pipe that leaked while the meter was away drew more than the days
    of January alone could hold."""
    rows = _compiled(date(2025, 12, 14), [(400.3,), *[()] * 22, (510.6,), (510.9,)], stood=400.0)
    total, *_ = await _year_to_date(rows, date(2026, 1, 7))
    assert total == pytest.approx(110.6)


async def test_the_room_a_gap_buys_is_a_household_and_not_a_register() -> None:
    """It has to keep out the thing the bound was written for.

    The allowance grows by what a household plausibly draws in a day, so a
    re-based register is still refused however long the meter was away:
    4050 m3 is beyond any gap a year can hold.
    """
    rebased = [
        _row(date(2026, 1, 1), change=1.0, state=1001.0, total=901.0),
        _row(date(2026, 12, 30), change=4050.0, state=5051.0, total=4951.0),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rebased)):
        total, *_ = await co._recorder_ytd_m3(
            None, "sensor.m", date(2026, 1, 1), date(2026, 12, 30)
        )  # type: ignore[arg-type]
    assert total == 1.0

    # And a day that stands on its own still gets one day's room.
    same_day = [
        _row(date(2026, 1, 1), change=1.0, state=1001.0, total=901.0),
        _row(date(2026, 1, 2), change=150.0, state=1151.0, total=1051.0),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=same_day)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 1, 2))  # type: ignore[arg-type]
    assert total == 1.0


async def test_a_meter_that_reported_every_day_has_no_gap_to_spend() -> None:
    """The room a bucket gets is measured from the bucket before it.

    Measured from 1 January instead, a meter that reported every day
    would reach July with half a year of absence to its credit, and a
    250 m3 re-base whose register is larger still would be billed into
    the year and pin it until January.
    """
    rows = []
    register, running = 1000.0, 900.0
    day = date(2026, 1, 1)
    while day < date(2026, 7, 1):
        register += 0.25
        running += 0.25
        rows.append(_row(day, change=0.25, state=register, total=running))
        day += timedelta(days=1)
    rows.append(_row(day, change=250.0, state=register + 250.0, total=running + 250.0))
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), day)  # type: ignore[arg-type]
    assert total == 181 * 0.25


async def test_ordinary_days_are_summed_in_full() -> None:
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=4000.3, total=100.3),
        _row(date(2026, 3, 2), change=0.4, state=4000.7, total=100.7),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 2))  # type: ignore[arg-type]
    assert round(total, 3) == 0.7


async def test_a_metered_year_carrying_the_register_as_one_day_is_not_offered() -> None:
    """A same-day reset books the whole recovered register as the day's water.

    An 80 m3 register is a day a household could draw, so the daily bound
    lets it through and only the register's shape refuses the year.
    """
    reset = date(2026, 6, 1)
    rows = _year_rows(2026, 0.25, odd={reset: 80.0}, reset=reset)
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        assert await co._recorder_full_year_m3(None, "sensor.m", 2026) is None  # type: ignore[arg-type]


async def test_a_year_the_meter_was_away_for_is_still_offered() -> None:
    """The projection reader has to allow what the year-to-date one does.

    A bucket carries the absence before it, so refusing the day a meter
    comes back refuses the whole year with it. The household then keeps
    whatever consumption it typed at setup: at the 80 m3 default against a
    real 364, the projected cost understates by 4012 EUR on a Farys card.
    """
    rows = _year_rows(
        2026,
        1.0,
        away=(date(2026, 1, 5), date(2026, 4, 19)),
        odd={date(2026, 4, 20): 105.0},
    )
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total = await co._recorder_full_year_m3(None, "sensor.m", 2026)  # type: ignore[arg-type]
    assert total == 364.0


async def test_a_register_carrying_its_own_total_is_refused_however_long_the_gap() -> None:
    """The room a gap buys is a household's, so the teeth are still there.

    The meter is away from March to May and the rest of the year covers
    two days in three, so only the daily bound can refuse the 3100 m3 the
    re-based register brings back with it.
    """
    away = (date(2026, 3, 1), date(2026, 5, 31))
    rows = _year_rows(2026, 0.25, away=away, odd={date(2026, 6, 1): 3100.0})
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        assert await co._recorder_full_year_m3(None, "sensor.m", 2026) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("with_register", [True, False])
async def test_a_dip_that_recovers_across_midnight_nets_to_the_water_used(
    with_register: bool,
) -> None:
    """A `total` meter that rebooted at 23:59 and came back at 00:01.

    The drop and the recovery land in two buckets. Dropping only the
    negative half billed the whole register into the year. A statistic read
    without its register has only the two changes to go by.
    """
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=4000.3, total=100.3),
        _row(date(2026, 3, 2), change=-4000.3, state=0.0, total=-3900.0),
        _row(date(2026, 3, 3), change=4000.5, state=4000.5, total=100.5),
    ]
    if not with_register:
        for row in rows:
            del row["state"]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 3))  # type: ignore[arg-type]
    assert round(total, 3) == 0.5


async def test_a_spike_taken_back_across_quiet_days_keeps_the_water_around_it() -> None:
    """A spike is read against the buckets either side of it, wherever they fall.

    Days without a bucket on either side do not move the registers it is
    measured by, and their water stays in the bucket that holds it.
    """
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=4000.3, total=100.3),
        _row(date(2026, 3, 2), change=0.2, state=4000.5, total=100.5),
        # Quiet on 3 March, then 0.2 of real water and a 5.2 misread.
        _row(date(2026, 3, 4), change=5.4, state=4005.9, total=105.9),
        # Quiet on 5 March, corrected on 6 March with 0.3 more drawn.
        _row(date(2026, 3, 6), change=-4.9, state=4001.0, total=101.0),
        _row(date(2026, 3, 7), change=0.2, state=4001.2, total=101.2),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 7))  # type: ignore[arg-type]
    assert round(total, 3) == 1.2  # 4000.0 -> 4001.2


async def test_the_reader_says_how_much_it_took_back() -> None:
    """Added back, the answer is the one read before the correction's day.

    That earlier answer held the spike, and the caller has to tell the
    corrected one below it from a database that lost some of the year.
    """
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=4000.3, total=100.3),
        _row(date(2026, 3, 2), change=5.4, state=4005.7, total=105.7),
        _row(date(2026, 3, 3), change=-5.0, state=4000.7, total=100.7),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows[:2])):
        earlier = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 2))  # type: ignore[arg-type]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        later = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 3))  # type: ignore[arg-type]
    start = rows[0]["start"]
    assert earlier == (pytest.approx(5.7), 0.0, start)
    assert later == (pytest.approx(0.7), pytest.approx(5.0), start)

    # What was refused was in no answer, and nothing is taken back out of one.
    rows = _compiled(date(2026, 3, 1), [(4000.3,), (5000.6,), (4000.9,)], stood=4000.0)
    assert await _year_to_date(rows, date(2026, 3, 3)) == (
        pytest.approx(0.9),
        0.0,
        rows[0]["start"],
    )


async def test_a_refused_bucket_does_not_hide_the_spike_before_it() -> None:
    """The spike is the last admitted bucket, not the last bucket."""
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=4000.3, total=100.3),
        _row(date(2026, 3, 2), change=5.4, state=4005.7, total=105.7),
        _row(date(2026, 3, 3), change=150.0, state=4155.7, total=255.7),
        _row(date(2026, 3, 4), change=-155.0, state=4000.7, total=100.7),
        _row(date(2026, 3, 5), change=0.2, state=4000.9, total=100.9),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 5))  # type: ignore[arg-type]
    assert round(total, 3) == 0.9  # 4000.0 -> 4000.9


def _spike_over(*nights: float, spike: float = 50.0) -> list[dict[str, Any]]:
    """A register ``spike`` too high from 2 March, corrected after ``nights`` more days of water."""
    register, total = 400.7 + spike, 100.7 + spike
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=400.3, total=100.3),
        _row(date(2026, 3, 2), change=0.4 + spike, state=register, total=total),
    ]
    for index, m3 in enumerate(nights):
        register, total = register + m3, total + m3
        rows.append(_row(date(2026, 3, 3 + index), change=m3, state=register, total=total))
    after = date(2026, 3, 3 + len(nights))
    back = spike - 0.2
    rows.append(_row(after, change=-back, state=register - back, total=total - back))
    return rows


@pytest.mark.parametrize("spike", [50.0, 5.0])
@pytest.mark.parametrize("nights", [(0.3,), (0.3, 0.2), (0.3, 0.2, 0.0, 0.4), (0.7, 0.7, 0.7, 0.7)])
async def test_a_misread_that_stood_for_days_is_taken_back(
    nights: tuple[float, ...], spike: float
) -> None:
    """The correction names the day the register jumped, however many it stood."""
    rows = _spike_over(*nights, spike=spike)
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, back, _ = await co._recorder_ytd_m3(
            None, "sensor.m", date(2026, 1, 1), date(2026, 3, 9)
        )  # type: ignore[arg-type,misc]
    assert total == pytest.approx(rows[-1]["state"] - 400.0)
    assert back == pytest.approx(spike - 0.2)


@pytest.mark.parametrize(("nights", "back"), [(6, 49.8), (7, None)])
async def test_a_misread_is_looked_for_a_week_back(nights: int, back: float | None) -> None:
    rows = _spike_over(*[0.1] * nights)
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        _, taken, *_ = await co._recorder_ytd_m3(
            None, "sensor.m", date(2026, 1, 1), date(2026, 3, 12)
        )  # type: ignore[arg-type,misc]
    assert taken == pytest.approx(back or 0.0)


async def test_a_counter_that_restarts_within_a_week_loses_no_days() -> None:
    """It comes back between the days after the restart before, whose water
    was drawn: a misread stands above all the days on top of it."""
    rows, total = [], 100.0
    for day, state in enumerate((0.7, 3.5, 6.3, 9.1, 11.9, 0.7, 3.5, 6.3), start=1):
        total += 2.8
        rows.append(_row(date(2026, 6, day), change=2.8, state=state, total=total))
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, back, *_ = await co._recorder_ytd_m3(
            None, "sensor.m", date(2026, 1, 1), date(2026, 6, 8)
        )  # type: ignore[arg-type,misc]
    assert back == 0.0
    # One restart does not tell it from a meter that was replaced, and 2.8 m3
    # is more than a day's water on the one it restarted on. The first has
    # none before it to say how many days it holds.
    assert total == pytest.approx(6 * 2.8)


@pytest.mark.parametrize(
    ("stood", "days"),
    [
        # Once, and a day in the garden takes it past where it stood.
        (1.0, [(1.2,), (1.5,), (1.6, 0.0, 0.1), (0.3,), (1.7,), (1.9,)]),
        # Or sixteen days without a reading do.
        (3.5, [(3.8,), (4.0,), (4.1, 0.0, 0.1), (0.35,), *[()] * 16, (4.6,), (4.8,)]),
        # A pool filled in a day, after the second time.
        (
            2.6,
            [
                *[(2.8,), (3.0,), (3.1, 0.0, 0.1), (1.5,), (2.8,)],
                *[(4.0,), (0.0, 0.2), (0.5,), (5.5,), (5.8,)],
            ],
        ),
        # Or before it.
        (
            2.6,
            [
                *[(2.8,), (3.0,), (3.1, 0.0, 0.1), (0.4,), (4.9,), (5.1,)],
                *[(5.2, 0.0, 0.2), (0.5,), (3.6,), (4.2,), (4.3, 0.0, 0.1), (0.4,)],
            ],
        ),
        # Or once it is past the highest it has stood, having drawn more since
        # than it shows.
        (
            3.6,
            [
                *[(3.9,), (4.1, 0.0, 0.2), (0.9,), (1.6,)],
                *[(1.7, 0.0, 0.1), (0.8,), (1.5,), (5.3,), (5.6,)],
            ],
        ),
        # From higher than it was known to climb, on a day that drew a lot.
        (
            2.7,
            [
                *[(3.0,), (3.1, 0.0, 0.2), (1.4,), (2.9,), (3.0, 0.0, 0.3)],
                *[(6.3,), (9.3,), (12.0,), (13.5, 0.0, 1.0), (1.3,)],
            ],
        ),
        # Now and then, whatever hour of the day.
        (0.1, [(0.8,), (1.3,), (1.7, 0.0, 0.2), (0.9,), (1.1, 0.0, 0.0), (0.4,), (2.0, 0.0, 0.1)]),
        # On the day after the third it passes where it restarted from.
        (0.1, [(2.0,), (2.3, 0.0, 0.8), (2.4,), (2.6, 0.0, 0.3), (0.9,), (1.6, 0.0, 0.2), (0.6,)]),
        # At midnight, without saying it resets as a utility meter does.
        (0.1, [(0.2,), *[(0.0, 0.1, m3) for m3 in (0.3, 0.25, 0.28, 0.26, 0.3, 0.27, 0.29)]]),
        # Just before midnight.
        (0.1, [(0.2, 0.0), (0.4, 0.0), (0.1, 0.0), (0.3, 0.0), (1.9, 0.0)]),
        # On days that draw more than one does.
        (
            0.1,
            [
                *[(2.8,), (5.9,), (6.4, 0.0, 1.1), (1.6,), (3.9,)],
                *[(6.2, 0.0, 0.3), (3.6,), (7.0, 0.0, 3.1)],
            ],
        ),
        # Every night, on two days of a dry week that draw more than most.
        (
            0.1,
            [(0.3,), *[(0.0, 0.1, m3) for m3 in (0.4, 1.5, 0.3, 1.6, 0.2, 2.3, 3.1, 0.3, 0.4)]],
        ),
        # Every night, or every few days, and then a leak.
        (
            0.1,
            [(0.3,), *[(0.0, 0.1, m3) for m3 in (0.4, 0.3, 0.2, 0.3, 3.4, 3.2, 3.5, 6.1, 5.8)]],
        ),
        (
            0.1,
            [
                *[(0.4,), (0.7,), (0.8, 0.0, 0.2), (0.5,), (0.6, 0.0, 0.1), (3.6,)],
                *[(7.0,), (10.1,), (12.0, 0.0, 2.6), (6.0,), (9.2,), (9.9, 0.0, 3.1)],
            ],
        ),
        # Once, and a day that draws more than one step can hold: soon after,
        # from low or from higher, or a fortnight after.
        (3.6, [(4.0,), (4.2, 0.0, 0.1), (0.4,), (0.7,), (34.0,), (34.3,)]),
        (24.5, [(24.8,), (24.9, 0.0), (0.3,), (0.6,), (40.4,), (40.7,)]),
        (24.5, [(24.8,), (24.9, 0.0), *_CLIMB, (3.3,), (3.6,), (3.9,), (4.2,), (40.4,), (40.7,)]),
        # Or to less than one step above where it stood.
        (45.0, [(45.3,), (45.4, 0.0), *_CLIMB, (62.9,), (63.2,)]),
        # In a garden watered every eight days.
        (
            0.0,
            [
                *[(0.6,), (1.2,), (1.5, 0.0, 0.3), (20.3,), (20.9,), (21.2, 0.0, 0.3)],
                *[(0.9,), (1.2, 0.0, 0.3), (0.9,), (1.5,), (2.1,), (22.1,)],
            ],
        ),
        # Every night, while the garden takes more each day of a dry week.
        (
            0.1,
            [(0.3,), *[(0.0, m3) for m3 in (0.4, 0.3, 1.8, 3.7, 5.3, 7.1, 9.0, 10.9, 12.7, 0.5)]],
        ),
        # On two days that draw 20 m³ each, the second time from that high.
        (
            0.1,
            [
                *[(0.3,), (0.5, 0.0, 0.2), (0.4,), (0.6, 0.0, 0.1), (2.1,), (4.0,), (6.1,)],
                *[(8.1,), (8.3, 0.0, 19.9), (20.2,), (20.4, 0.0, 21.5), (21.8,)],
            ],
        ),
        # Every night on a farm, or every few days.
        (
            0.1,
            [
                (4.1,),
                *[(0.0, 1.0, m3) for m3 in (6.1, 5.2, 7.4, 3.9, 6.6, 5.3, 7.9, 4.4) * 2],
                *[(0.0, 1.0, m3) for m3 in (12.1, 11.3, 4.8)],
            ],
        ),
        (
            0.1,
            [
                *[(4.1,), (10.2,), (0.0, 5.2), (12.6,), (16.5,), (0.0, 7.9), (12.3,)],
                *[(0.0, 6.1), (11.0,), (0.0, 7.0), (0.0, 5.5), (13.3,)],
            ],
        ),
        # Where nothing is drawn at weekends.
        (
            0.1,
            [
                *[(4.1,), (9.2,), (0.0, 5.2), (10.1,), (14.6,), (14.6,), (14.6,)],
                *[(18.5,), (0.0, 4.4), (8.7,), (13.5,), (0.0, 4.2), (4.2,), (4.2,), (8.6,)],
            ],
        ),
        # Once, or every night or every few days, on one that draws tens of m³ a
        # day.
        (
            0.0,
            [
                *[(26.0,), (46.0,), (56.0, 0.0, 10.0), (44.0,)],
                *[(64.0,), (97.0,), (132.0,), (152.0,), (172.0,)],
            ],
        ),
        (
            0.1,
            [
                (24.1,),
                *[(0.0, 9.0, m3) for m3 in (34.2, 21.6, 38.7, 25.3, 31.4, 19.8, 40.2, 27.5) * 2],
            ],
        ),
        (
            3.6,
            [
                *[(38.0,), (0.0, 18.5), (47.0,), (85.7,), (0.0, 20.7), (43.3,), (61.2,)],
                *[(0.0, 34.5), (72.0,), (88.6,), (0.0, 14.8), (44.2,)],
            ],
        ),
    ],
)
async def test_a_counter_that_starts_again_from_0_keeps_every_day(
    stood: float, days: list[tuple[float, ...]]
) -> None:
    """It falls to near 0 and climbs on from there, and all Home Assistant
    adds is its water. A misread that ends jumps back to where it stood."""
    readings = [stood, *(reading for day in days for reading in day)]
    drawn = sum(max(0.0, new - old) for old, new in pairwise(readings))
    rows = _compiled(date(2026, 6, 1), days, stood=stood)
    total, back, _since = await _year_to_date(rows, date(2026, 6, 30))
    assert total == pytest.approx(drawn)
    assert back == 0.0


@pytest.mark.parametrize(
    "days",
    [
        # At 0 for a moment, for a night, or only as the day closes.
        [(12.1, 0.0, 12.3), (12.6,)],
        [(12.3, 0.0), (0.0, 12.6), (12.9,)],
        [(12.1, 0.0), (12.5,), (12.8,)],
        # A digit too low for a moment, or for three days.
        [(12.1, 2.1, 12.3), (12.6,)],
        [(2.3,), (2.6,), (2.9,), (13.2,), (13.5,)],
        # Its total lost, and put back two days later.
        [(12.3, 0.0), (0.3,), (12.9,), (13.2,)],
        # A thousand too high for two nights.
        [(1012.3,), (1012.6,), (12.9,), (13.2,)],
        # One moment at 0 after another.
        [(12.1, 0.0, 12.3), (12.6,), (12.8, 0.0, 12.9), (13.2,), (13.4, 0.0, 13.5)],
        # A digit too high for a night is no busy day.
        [(62.3,), (12.6,), (12.8, 0.0, 12.9), (13.2,)],
    ],
)
async def test_a_counter_that_starts_again_from_0_is_not_billed_twice_when_it_misreads(
    days: list[tuple[float, ...]],
) -> None:
    """All it had measured by then is more than it draws on a day, and it is
    back where it stood."""
    known = [*_TWICE_FROM_0, (3.0,), (6.0,), (9.0,), (12.0,)]
    rows = _compiled(date(2026, 6, 1), [*known, *days], stood=5.0)
    total, *_ = await _year_to_date(rows, date(2026, 6, 30))
    # It had drawn 2.4 by the time it read 0.8.
    assert total == pytest.approx(2.4 + days[-1][-1] - 0.8)


@pytest.mark.parametrize("higher", [0.0, 40.0])
@pytest.mark.parametrize(
    ("days", "twice"),
    [
        # At 0 for a moment, or for a night.
        ([(4.6, 0.0, 4.8), (6.9,), (9.0,), (9.1, 0.0, 9.2), (9.5,)], 4.6),
        ([(5.0,), (5.4, 0.0), (5.6,), (7.6,), (9.8, 0.0), (10.0,), (10.3,)], 5.4),
        # Its total lost for a night.
        ([(5.0,), (5.2, 0.0, 0.2), (5.6,), (7.6,), (9.6, 0.0, 0.2), (10.0,), (10.3,)], 5.2),
    ],
)
async def test_a_misread_that_passed_for_a_restart_lets_no_other_one_pass(
    days: list[tuple[float, ...]], twice: float, higher: float
) -> None:
    """At 0 where a busy day's water could have taken it, a counter may have
    started again, and what it stood at counts twice. Taken for the water of a
    day, it would let the next one at 0 count twice from higher still. What it
    stood at before an earlier restart is no matter."""
    known = [(5.3 + higher,), (5.6 + higher, 0.1), *_TWICE_FROM_0[2:], (2.9,)]
    rows = _compiled(date(2026, 6, 1), [*known, *days], stood=5.0 + higher)
    total, *_ = await _year_to_date(rows, date(2026, 6, 30))
    # It had drawn 2.4 by the time it read 0.8.
    assert total == pytest.approx(2.4 + days[-1][-1] - 0.8 + twice)


@pytest.mark.parametrize(("quiet", "restarted"), [(24, True), (28, False)])
async def test_a_busy_day_tells_for_a_month_what_a_counter_can_draw(
    quiet: int, restarted: bool
) -> None:
    """At 0 for a moment within a week of a restart, it may have started again
    and drawn as much as it stood at, when it drew 10 m³ on a day not long
    before."""
    days = [
        *[*_TWICE_FROM_0, (2.9,), (12.9,)],
        *[(round(12.9 + 0.05 * day, 2),) for day in range(1, quiet + 1)],
        *[(14.3, 0.0, 0.2), (2.2,), (4.2,), (6.2,), (8.2,), (8.3, 0.0, 8.4), (8.6,)],
    ]
    rows = _compiled(date(2026, 6, 1), days, stood=5.0)
    total, *_ = await _year_to_date(rows, date(2026, 8, 31))
    # It had drawn 2.4 by the time it read 0.8.
    assert total == pytest.approx(2.4 + 14.3 - 0.8 + 8.6 + (8.3 if restarted else 0.0))


@pytest.mark.parametrize(
    ("days", "twice"),
    [
        # On the eighth day it closes higher since it last closed lower, and the
        # seventh. One without water is none of them.
        ([(5.2,), (5.4,), (5.6,), (5.8, 0.0, 6.0), (6.3,)], 0.0),
        ([(5.2,), (5.4,), (5.6, 0.0, 5.8), (6.3,)], 5.6),
        ([(5.2,), (5.4,), (5.4,), (5.6, 0.0, 5.8), (6.3,)], 5.6),
        # The one before counts no more than it climbed either.
        ([(5.2, 0.0, 5.4), (5.6,), (5.8,), (6.0, 0.0, 6.2), (6.3,)], 0.0),
        # Every night from then on, and while nobody was in.
        ([(round(4.9 + 0.3 * n, 1), 0.0, round(5.0 + 0.3 * n, 1)) for n in range(1, 40)], 0.0),
        ([(5.2,), (5.4,), (5.6,), (5.8,), *[(5.8, 0.0, 5.8)] * 12, (6.1,)], 0.0),
    ],
)
async def test_a_counter_that_kept_climbing_did_not_start_again_from_0(
    days: list[tuple[float, ...]], twice: float
) -> None:
    """One that does now and then hardly ever closes lower than the day before.
    At 0 for a moment, it added all it had measured each time."""
    rows = _compiled(date(2026, 6, 1), [*_TWICE_FROM_0, (2.9,), (5.0,), *days], stood=5.0)
    given = [dict(row) for row in rows]
    total, *_ = await _year_to_date(rows, date(2026, 8, 31))
    # It had drawn 2.4 by the time it read 0.8.
    assert total == pytest.approx(2.4 + days[-1][-1] - 0.8 + twice)
    assert rows == given


@pytest.mark.parametrize(
    ("stood", "days", "water"),
    [
        # Before the first time it did start again.
        (
            3.0,
            [
                *[(3.3,), (3.6,), *[(3.5 + 0.3 * n, 0.0, 3.6 + 0.3 * n) for n in range(1, 9)]],
                *[(6.3, 0.1), (0.4,), (0.7, 0.2), (0.5,)],
            ],
            (6.3 - 3.0) + 0.7 + 0.5,
        ),
        # One that ended higher after 0.4, before it closed lower again.
        (
            5.0,
            [
                *[(5.3,), (5.6, 0.1), (0.4,), (0.5, 0.0, 0.6), (0.7, 0.2), (0.5,), (0.8,), (2.9,)],
                *[(5.0,), (5.2,), (5.4,), (5.6,), (5.8, 0.0, 6.0), (6.3,)],
            ],
            (5.6 - 5.0) + 0.5 + 0.7 + 6.3,
        ),
        # Two days on record: 3.8 may be the water of a day.
        (
            3.0,
            [(3.3,), (3.5,), (3.6, 0.0, 3.8), (4.1, 0.1), (0.4,), (0.7, 0.2), (0.5,)],
            (3.6 - 3.0) + 4.1 + 0.7 + 0.5,
        ),
        # At 0 every night since it last did: 0.3 a day for 15 of them.
        (
            5.0,
            [
                *[(5.3,), (5.6, 0.1), (0.4,), (0.7,), (1.0, 0.2)],
                *[(0.1 + 0.3 * n, 0.0, 0.2 + 0.3 * n) for n in range(1, 16)],
            ],
            (5.6 - 5.0) + 1.0 + 4.7,
        ),
        # Three times lower, and nine times higher by the time it is at 0.
        (
            5.0,
            [
                *[(5.3,), (5.6, 0.1), (0.4,), (0.7, 0.2), (0.5, 0.1), (0.4,), (0.7,)],
                *[(1.0,), (1.3,), (1.6,), (1.9,), (2.2,), (2.4, 0.0, 2.5), (2.8,)],
            ],
            (5.6 - 5.0) + 0.7 + 0.5 + 2.4 + 2.8,
        ),
        # And ten times.
        (
            5.0,
            [
                *[(5.3,), (5.6, 0.1), (0.4,), (0.7, 0.2), (0.5, 0.1), (0.4,), (0.7,)],
                *[(1.0,), (1.3,), (1.6,), (1.9,), (2.2,), (2.5,), (2.7, 0.0, 2.8), (3.1,)],
            ],
            (5.6 - 5.0) + 0.7 + 0.5 + 3.1,
        ),
    ],
)
async def test_a_counter_at_0_for_a_moment_starts_again_at_other_times(
    stood: float, days: list[tuple[float, ...]], water: float
) -> None:
    rows = _compiled(date(2026, 6, 1), days, stood=stood)
    total, *_ = await _year_to_date(rows, date(2026, 6, 30))
    assert total == pytest.approx(water)


def _nights(*closes: float) -> list[tuple[float, ...]]:
    """The days of a counter that starts again each night, and the water of each."""
    return [(0.0, close) for close in closes]


_MONTH_OF_NIGHTS = _nights(*[0.3, 0.4, 0.3, 0.2, 0.4, 0.3, 0.2, 0.3, 0.4, 0.3] * 3)


@pytest.mark.parametrize(
    "days",
    [
        # Someone on their own, by the tenth of a cubic metre.
        _nights(0.1, 0.2, 0.1, 0.2, *[0.1] * 20, 0.2, 0.1),
        # A farm, by the whole one.
        _nights(*[6.0, 5.0] * 8, *[5.0] * 20, 6.0, 5.0),
        # A garden on a timer while nobody is in.
        _nights(0.4, 0.3, 0.2, *[2.5] * 20, 0.3),
        # The same with Home Assistant off, or the counter, for some of the days.
        [*_nights(0.3, 0.2, 0.1, 2.5), *[()] * 6, *_nights(2.6)],
        [*_nights(0.3, 0.2, 0.1, *[2.5] * 6), (2.5,), *_nights(*[2.5] * 6)],
        # A leak that grows for twenty nights before it is found.
        [*_MONTH_OF_NIGHTS, *_nights(*[0.3 + 0.2 * n for n in range(1, 21)], 0.3, 0.4)],
        # Its first nights on record, seven of them higher than the last.
        _nights(0.1, *[0.1 * n for n in range(1, 9)], 0.3, 0.2, 0.4, 0.3),
    ],
)
async def test_a_counter_that_starts_again_each_night_need_not_close_lower_for_long(
    days: list[tuple[float, ...]],
) -> None:
    """It shows the water of its day, and over a longer time it closes lower
    about as often as higher."""
    rows = _compiled(date(2026, 6, 1), days, stood=0.4)
    total, *_ = await _year_to_date(rows, date(2026, 8, 31))
    assert total == pytest.approx(sum(day[-1] for day in days if len(day) > 1))


@pytest.mark.parametrize(
    "closes",
    [
        # A garden on a timer, also with seven nights that each drew more before it.
        [0.3, *[2.5] * 12, 0.3],
        [*[0.1 * n for n in range(3, 11)], 0.3, *[2.5] * 12, 0.3],
        # A home that draws a little more on seven of eight nights.
        [0.3, 0.4, 0.5, 0.6, 0.6, 0.7, 0.8, 0.9, 1.0, 0.3],
    ],
)
async def test_a_counter_may_start_again_each_night_from_some_day_on(closes: list[float]) -> None:
    """That it climbed on from the day before for longer is no matter by then."""
    held = [*_TWICE_FROM_0, (1.1,), (1.4,), (1.7,), (2.0,), (2.3,)]
    rows = _compiled(date(2026, 6, 1), [*held, *_nights(*closes)], stood=5.0)
    total, *_ = await _year_to_date(rows, date(2026, 7, 31))
    # It had drawn 2.4 by the time it read 0.8.
    assert total == pytest.approx(2.4 + 2.3 - 0.8 + sum(closes))


async def test_a_total_sensor_that_starts_again_from_0_loses_only_the_water_before_it() -> None:
    """Its sum comes down with it, where that of a total_increasing one adds
    what it shows since. What it drew that day until then shows nowhere."""
    days = [
        *[(0.8,), (1.3,), (1.7, 0.0, 0.2), (0.9,), (1.1, 0.0, 0.3)],
        # A reading a little lower is no restart, but costs the day after it.
        *[(2.6,), (2.5,), (2.9,), (3.1, 0.0, 2.2), (2.1,), (2.15,), (2.4,)],
    ]
    rows = _compiled(date(2026, 6, 1), days, stood=0.3, increasing=False)
    total, *_ = await _year_to_date(rows, date(2026, 6, 30))
    assert total == pytest.approx((1.3 - 0.3) + 0.9 + 2.9 + 2.2 + (2.4 - 2.15))


async def test_a_counter_is_known_on_1_january_by_what_it_did_in_december() -> None:
    """A year begins with no restart of its own to know a counter by."""
    december = [(0.6,), (1.3,), (1.7, 0.0, 0.2), (0.9,), (1.4, 0.0, 0.1), (0.4,), (3.4,)]
    january = [(3.8, 0.0, 2.6), (2.9,)]
    rows = _compiled(date(2025, 12, 25), december + january, stood=0.3)
    read = AsyncMock(return_value=rows)
    with patch(_ROWS, new=read):
        total, back, since = await co._recorder_ytd_m3(
            None, "sensor.m", date(2026, 1, 1), date(2026, 1, 2)
        )  # type: ignore[arg-type,misc]
    assert total == pytest.approx(0.4 + 2.6 + 0.3)
    assert back == 0.0
    # Read from a month before, and dated by the year's own first bucket.
    assert read.await_args is not None
    assert read.await_args.args[2:] == (date(2025, 12, 1), date(2026, 1, 2))
    assert since == dt_util.start_of_local_day(date(2026, 1, 1)).timestamp()


async def test_a_counter_given_the_meters_reading_is_a_meter_from_then_on() -> None:
    """Being set up it starts again from 0 a few times. On the meter's own
    reading, 0 is a moment without one."""
    set_up = [(0.3,), (0.5,), (0.6, 0.0, 0.1), (0.3,), (0.4,), (0.0, 0.2), (0.3,)]
    days = [*set_up, (45.3,), (45.5, 0.0), (45.9,)]
    rows = _compiled(date(2026, 6, 1), days, stood=0.1)
    total, *_ = await _year_to_date(rows, date(2026, 6, 10))
    # The 45 m3 it was given pass for a day's water, the way back from 0 does not.
    assert total == pytest.approx(1.2 + 45.0 + 0.6)

    # Nor is a night that reads as low as the counter once did its water.
    given = [(round(845.3 + 0.2 * day, 1),) for day in range(9)]
    rows = _compiled(date(2026, 6, 1), [*set_up, *given, (2.6,)], stood=0.1)
    total, *_ = await _year_to_date(rows, date(2026, 6, 17))
    assert total == pytest.approx(1.2 + 1.6)


async def test_a_young_meter_that_misread_does_not_pass_for_a_restart() -> None:
    """Put right at 1.7, it reads no more than a day's water, as a counter
    that restarted would, and is no less the end of the misread."""
    rows = [
        _row(date(2026, 6, 1), change=0.3, state=1.3, total=100.3),
        _row(date(2026, 6, 2), change=20.2, state=21.5, total=120.5),
        _row(date(2026, 6, 3), change=1.7, state=1.7, total=122.2),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 6, 3))  # type: ignore[arg-type]
    assert total == pytest.approx(0.7)  # 1.0 -> 1.7


@pytest.mark.parametrize(
    ("daily", "too_high"), [(3.0, 20.0), (5.0, 40.0), (9.0, 50.0), (9.0, 60.0), (9.0, 95.0)]
)
async def test_a_farms_meter_is_read_right_after_days_too_high(
    daily: float, too_high: float
) -> None:
    """What it draws meanwhile takes it nearly to where the misread did."""
    days = []
    for day in range(24):
        noon, evening = (300.0 + daily * (day + share) for share in (0.8, 1.0))
        noon += too_high if 12 <= day <= 16 else 0.0
        evening += too_high if 11 <= day < 16 else 0.0
        days.append((noon, evening))
    total, *_ = await _year_to_date(
        _compiled(date(2026, 6, 1), days, stood=300.0), date(2026, 6, 30)
    )
    assert total == pytest.approx(24 * daily)


async def test_a_year_a_counter_restarted_in_is_offered() -> None:
    rows = _year_rows(2026, 0.25, reset=date(2026, 6, 10))
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total = await co._recorder_full_year_m3(None, "sensor.m", 2026)  # type: ignore[arg-type]
    assert total is not None and round(total, 2) == 365 * 0.25


@pytest.mark.parametrize(
    ("low", "offered"),
    [
        # A moment at 0 as a day closed, and one near it.
        ([(0.0,)], True),
        ([(1.4,)], True),
        # More than a day's water below where it stood: that day is refused,
        # and the rest is not the year.
        ([(30.0,)], False),
        ([(4.0,), (4.2,), (4.3,)], False),
    ],
)
async def test_a_closed_year_is_read_as_the_running_one_is(
    low: list[tuple[float, ...]], offered: bool
) -> None:
    """Back from a low reading, the way up was taken for the year's water."""
    registers = [56.0 + 0.25 * day for day in range(32 + 365)]
    days: list[tuple[float, ...]] = [(register,) for register in registers]
    days[200 : 200 + len(low)] = low
    rows = _compiled(date(2025, 11, 30), days, stood=55.75)
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total = await co._recorder_full_year_m3(None, "sensor.m", 2026)  # type: ignore[arg-type]
    assert total == (pytest.approx(365 * 0.25) if offered else None)


async def test_a_closed_year_of_a_counter_that_restarts_each_month_is_offered() -> None:
    """A run of a month is far more than the day it restarts on can hold."""
    register, days = 3.0, []
    for day in range(32 + 365):
        restarts = day % 30 == 11
        days.append((register + 0.1, 0.0, 0.15) if restarts else (register + 0.25,))
        register = days[-1][-1]
    rows = _compiled(date(2025, 11, 30), days, stood=3.0)
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total = await co._recorder_full_year_m3(None, "sensor.m", 2026)  # type: ignore[arg-type]
    assert total == pytest.approx(365 * 0.25)


async def test_a_misread_on_new_years_day_is_taken_back() -> None:
    """The window holds no bucket before it, but its own change says where it began."""
    rows = [
        _row(date(2026, 1, 1), change=50.3, state=450.3, total=150.3),
        _row(date(2026, 1, 2), change=-49.8, state=400.5, total=100.5),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 1, 2))  # type: ignore[arg-type]
    assert total == pytest.approx(0.5)


async def test_a_misread_on_new_years_day_put_back_exactly_is_taken_back() -> None:
    """With no water drawn since, the register is back where the year began,
    which the first bucket's change gives a float step off."""
    rows = [
        _row(date(2026, 1, 1), change=5.3 - 2.0**-40, state=418.0, total=817.6),
        _row(date(2026, 1, 2), change=-5.3, state=412.7, total=812.3),
        _row(date(2026, 1, 3), change=0.2, state=412.9, total=812.5),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 1, 3))  # type: ignore[arg-type]
    assert total == pytest.approx(0.2, abs=1e-5)


async def test_a_register_replaced_near_zero_takes_no_days_back() -> None:
    """A new register standing between two days of the old one is no correction."""
    rows = [
        _row(date(2026, 1, 1), change=0.25, state=0.55, total=100.25),
        _row(date(2026, 1, 2), change=0.2, state=0.75, total=100.45),
        _row(date(2026, 1, 3), change=0.4, state=1.15, total=100.85),
        _row(date(2026, 1, 4), change=0.6, state=0.6, total=101.45),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, back, _ = await co._recorder_ytd_m3(
            None, "sensor.m", date(2026, 1, 1), date(2026, 1, 4)
        )  # type: ignore[arg-type,misc]
    assert total == pytest.approx(1.45)  # what the new one shows was drawn too
    assert back == 0.0


async def test_a_misread_is_taken_back_after_a_long_absence() -> None:
    """The last day before the absence stays open however long that lasts."""
    rows = [
        _row(date(2026, 1, 9), change=0.3, state=51.4, total=100.3),
        _row(date(2026, 1, 10), change=33.4, state=84.8, total=133.7),
        _row(date(2026, 3, 10), change=-28.0, state=56.8, total=105.7),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 10))  # type: ignore[arg-type]
    assert total == pytest.approx(5.7)  # 51.1 -> 56.8


@pytest.mark.parametrize("low", [0.0, 0.05, 3.0])
async def test_a_day_that_ends_on_a_low_reading_loses_only_its_own_water(low: float) -> None:
    """Back up from it, the day after climbs from the register before the dip."""
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=40.3, total=100.3),
        _row(date(2026, 3, 2), change=low, state=low, total=100.3 + low),
        _row(date(2026, 3, 3), change=40.9 - low, state=40.9, total=141.2),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 3))  # type: ignore[arg-type]
    assert total == pytest.approx(0.9)  # 40.0 -> 40.9


@pytest.mark.parametrize(
    ("low", "each"),
    [
        ([(4.1,), (4.3,), (4.6,)], [0.3, 0.2, 0.3, 0.9, 0.2]),
        # Within a tenth of the register, which Home Assistant takes for a
        # correction rather than a restart.
        ([(37.0,), (37.2,), (37.5,)], [0.3, 0.3, 1.1, 0.2]),
        # Near 0, climbing on from there as a counter that restarted would.
        ([(0.1,), (0.3,), (0.6,)], [0.3, 0.0, 0.2, 0.3, 0.9, 0.2]),
        ([(0.0,), (0.0,), (0.0,)], [0.3, 0.0, 0.0, 0.0, 1.4, 0.2]),
        # Only the digits before the point gone, and one more on the way.
        ([(0.45,), (0.8,), (0.1,)], [0.3, 0.0, 0.35, 0.1, 0.95, 0.2]),
        # Lower still in between, back at once or by way of the first.
        ([(20.0,), (20.1,), (5.0,), (5.2,)], [0.3, 0.1, 0.2, 1.1, 0.2]),
        ([(20.0,), (20.1,), (5.0,), (5.2,), (20.4,)], [0.3, 0.1, 0.2, 0.1, 1.0, 0.2]),
        # Longer than the week a reading too high is looked for in.
        ([(4.0 + 0.1 * night,) for night in range(12)], [0.3, *[0.1] * 11, 0.3, 0.2]),
        # Climbing by more than there was, a digit at a time.
        ([(4.0,), (5.0,), (6.0,)], [0.3, 0.0, 0.0, 1.4, 0.2]),
    ],
)
async def test_a_register_read_too_low_for_days_is_taken_back(
    low: list[tuple[float, ...]], each: list[float]
) -> None:
    """Back where it stood, the climb from there is the water of all the days
    since. They keep what they climbed on the wrong register, and the one it
    is right again on holds the rest."""
    until = date(2026, 3, 20)
    rows = _compiled(date(2026, 3, 1), [(40.3,), *low, (41.7,), (41.9,)], stood=40.0)
    total, back, _since = await _year_to_date(rows, until)
    assert total == pytest.approx(1.9)  # 40.0 -> 41.9
    admitted, *_ = _admitted_changes(rows, "sensor.m", date(2026, 3, 1), until, level=0)
    assert [m3 for _day, m3 in admitted] == pytest.approx(each)
    # What was booked before that and is no water is said to be taken back.
    earlier = [await _year_to_date(rows[:known], until) for known in range(1, len(rows))]
    assert total + back >= max(m3 + gone for m3, gone, *_ in earlier) - 1e-9


@pytest.mark.parametrize(
    ("stood", "days", "water"),
    [
        # A meter that was replaced, which is no habit of starting again from
        # 0, closes one day of the new register at 0.1.
        (
            742.0,
            [(742.3,), (0.3,), (15.0,), (30.0,), (45.0,), (45.3, 0.1), (45.6,), (45.9,)],
            0.3 + 45.9,
        ),
        # Thirty too high for two nights, which end on a reading too low.
        (1100.0, [(1100.3,), (1130.6,), (1130.9, 0.0), (1101.2,), (1101.5,)], 1.5),
        (1100.0, [(1100.3,), (1130.6,), (1130.9, 3.0), (1101.2,), (1101.5,)], 1.5),
        # One too high, which is less than a day's water and stays, then
        # thirty: past where it stood on the first is not back from it.
        (
            1100.0,
            [
                *[(1100.08,), (1101.16,), (1101.24,), (1100.32,)],
                *[(1100.4,), (1100.48,), (1130.56,), (1100.64,), (1100.72,)],
            ],
            1.56,
        ),
        # Thirty too high for a night, and right again a litre lower.
        (400.0, [(400.3,), (400.6,), (430.9,), (400.599,), (401.2,), (401.5,)], 1.5),
        # A pool filled on the day that closes at 0, and two days in the
        # garden around a midnight that does.
        (800.0, [(800.3,), (820.0, 0.0), (820.6,), (820.9,)], 20.9),
        (71.3, [(71.6,), (73.8, 0.0, 0.1), (73.9, 75.0), (75.3,)], 4.0),
        # A counter in its first days closes one at 0 and is given the
        # reading of the meter. What it drew before that shows nowhere.
        (0.0, [(0.3,), (0.3, 0.0), (46.5, 46.8), (47.1,)], 0.6),
        # One that lost its total is given it back, without what it drew
        # since, after it has started again twice, or a little short.
        (
            13.0,
            [(13.3,), (13.5, 0.0, 0.1), (0.4,), (0.5, 0.0, 0.1), (0.2, 13.5, 13.7), (14.0,)],
            0.3 + 0.3 + 0.3 + 0.2 + 0.3,
        ),
        (44.7, [(45.0,), (45.3, 0.0, 0.02), (0.05, 45.0, 45.2), (45.5,)], 0.3 + 0.32 + 0.3),
        # A meter reads 0 for a night, and becomes a counter weeks later.
        (
            20.0,
            [
                *[(20.3,), (20.4, 0.0), (20.8,), (21.1,), (21.4,), (21.5, 0.0, 0.1)],
                *[(0.4,), (0.7,), (1.0,), (1.1, 0.0, 0.1), (0.4,), (0.7,)],
            ],
            3.3,
        ),
        # A counter that started again twice misreads for an hour, or for a
        # night, and one is read right again the day after it lost its total.
        (5.0, [*_TWICE_FROM_0, (2.6,), (2.9, 27.9, 3.2), (3.5,)], 5.1),
        (5.0, [*_TWICE_FROM_0, (1.1, 91.4), (1.4,), (1.7,)], 3.3),
        (6.0, [(6.408,), (1.408,), (6.408,)], 0.408),
        # Fifty too high for a night, and right again further up than near 0.
        (5.0, [*_TWICE_FROM_0, (1.4,), (2.0,), (52.6,), (3.2,), (3.5,)], 5.1),
        # Ninety too high for an hour on a day it starts again, which costs
        # that day.
        (5.0, [*_TWICE_FROM_0, (1.1, 91.4, 0.0, 0.3), (0.6,)], 2.7),
        # Fifty too high for a night, and it starts again two days later on a
        # day that draws 2.8. Near 0, the reading that is right again counts.
        (5.0, [*_TWICE_FROM_0, (51.1,), (1.4,), (3.5, 0.0, 0.7), (1.0,)], 6.1),
        # The same when no day could have held that night's reading.
        (5.0, [*_TWICE_FROM_0, (251.1,), (1.4,), (3.5, 0.0, 0.7), (1.0,)], 6.1),
        # Still ninety too high after it started again meanwhile.
        (5.0, [*_TWICE_FROM_0, (91.1,), (90.0,), (90.3,), (0.8,), (1.1,)], 2.7),
        # One that starts again from 12 or so and draws 3 a day is at 0 for a
        # night, or for a moment, when it stands that high.
        (5.0, [*_TWICE_FROM_12, (12.3, 0.0), (12.6,), (12.9,)], 30.9),
        (5.0, [*_TWICE_FROM_12, (12.1, 0.0, 12.3), (12.6,), (12.9,)], 30.9),
        # And one on a farm, higher than it has started again from.
        (
            0.0,
            [
                *[(9.0,), (18.0,), (18.5, 0.0, 9.0), (18.0,), (27.0,), (28.0, 0.0, 8.0)],
                *[(17.0,), (26.0,), (35.0,), (45.0,), (45.5, 0.0), (54.0,), (63.0,)],
            ],
            109.5,
        ),
        # A hundred too low for a night on one that draws 30 a day, further up
        # than that.
        (
            0.0,
            [
                *[(30.0,), (45.0, 0.0, 15.0), (45.0,), (75.0,), (125.0,), (185.0,)],
                *[(215.0,), (145.0,), (275.0,), (305.0,), (320.0, 0.0, 15.0), (45.0,)],
            ],
            410.0,
        ),
        # At 0 for two nights, days after a pool of nearly 30.
        (
            45.0,
            [
                *[(45.3,), (45.6,), (45.8, 0.0, 0.1), (0.4,), (0.6, 0.0, 0.1)],
                *[(28.1,), (28.4,), (0.0,), (0.0,), (30.3,), (31.6,)],
            ],
            33.0,
        ),
        # A pool, and it starts again the day after, or the same day.
        (5.0, [*_TWICE_FROM_0, (15.0,), (15.1, 0.0, 0.7), (1.0,)], 17.7),
        (5.0, [*_TWICE_FROM_0, (12.3, 0.0, 3.2), (3.5,)], 17.4),
        # Or eight days after a larger one.
        (
            5.0,
            [
                *[*_TWICE_FROM_0, (42.8,)],
                *[(round(42.8 + 0.3 * day, 1),) for day in range(1, 8)],
                *[(46.2, 0.0, 1.5), (1.8,)],
            ],
            49.6,
        ),
        # A replaced meter that nobody draws from reads 50 for a day, and one
        # that reads 250 too high on its third day reads 20 too high later.
        # Neither is a counter for it.
        (
            2682.8,
            [(2682.8,), (0.0,), (0.0,), (50.0,), (0.0,), (0.0,), (0.3,), (0.6,)],
            0.6,
        ),
        (
            1500.0,
            [
                *[(1500.3,), (0.3,), (0.6,), (250.9,), (1.2,), (1.5,), (1.8,), (2.1,)],
                *[(2.4,), (2.7,), (3.0,), (23.3,), (3.6,), (3.9,)],
            ],
            0.3 + 3.9,
        ),
        # A pool filled the day after one that closes at 0.
        (300.0, [(300.3,), (300.5, 0.0), (324.8,), (325.1,)], 25.1),
        # On a young meter, a pool that holds more than it had measured.
        (14.0, [(14.3,), (14.5, 0.0), (32.4,), (33.0,)], 19.0),
        # Too low for three nights, and back on a day that draws a lot.
        (45.0, [(45.3,), (0.2,), (0.5,), (0.8,), (58.5,), (58.8,)], 13.8),
        # A thousand too high for one night, or for three. No day can hold
        # that, and what was drawn shows once it is right again.
        (1984.0, [(1984.3,), (2984.6,), (1984.9,), (1985.2,)], 1.2),
        (1984.0, [(1984.3,), (2984.6,), (2984.9,), (2985.2,), (1985.5,), (1985.8,)], 1.8),
        # A hundred and fifty, which Home Assistant takes for no restart, and
        # five hundred on a new meter.
        (1984.0, [(1984.3,), (2134.6,), (1984.9,), (1985.2,)], 1.2),
        (0.0, [(0.3,), (500.6,), (0.9,), (1.2,)], 1.2),
        # A hundred and fifty on a farm that draws tens of m³ a day.
        (
            1000.0,
            [
                *[(1034.0,), (1056.0,), (1095.0,), (1120.0,), (1151.0,), (1171.0,)],
                *[(1211.0,), (1239.0,), (1419.0,), (1305.0,), (1332.0,)],
            ],
            332.0,
        ),
        # Fifty on one whose counter started again from 0 the day before.
        (
            0.0,
            [
                *[(33.0,), (44.5, 0.0, 11.5), (81.5,), (51.5,), (83.5,)],
                *[(108.5,), (147.5,), (167.5,), (190.5,)],
            ],
            235.0,
        ),
        # A hundred for five days, after which it draws 30 a day past where it
        # had jumped to, and at 0 for a night after a day of 40.
        (
            1000.0,
            [
                *[(1030.0 + 30.0 * day,) for day in range(8)],
                *[(1370.0 + 30.0 * day,) for day in range(5)],
                *[(1420.0,), (1450.0,)],
            ],
            450.0,
        ),
        (
            1000.0,
            [*[(1015.0 + 15.0 * day,) for day in range(8)], (1160.0, 0.0), (1175.0,), (1190.0,)],
            190.0,
        ),
        # The night after another digit was wrong: the way back up from that
        # is no water either.
        (300.0, [(300.3,), (240.6,), (1300.9,), (301.2,), (301.5,)], 1.5),
        (1984.0, [(1984.3,), (1964.6,), (2984.9,), (1985.2,), (1985.5,)], 1.5),
        (145.0, [(145.3,), (125.6,), (125.9,), (1146.2,), (1146.5,), (146.8,)], 1.8),
        (145.0, [(145.3,), (125.6,), (125.8, 1145.9), (146.2,), (146.5,)], 1.5),
        # The night before another one is, or on it as well.
        (145.0, [(145.3,), (1145.6,), (165.9,), (166.2,), (146.5,), (146.8,)], 1.8),
        (120.0, [(120.3,), (1120.6,), (1140.9,), (141.2,), (121.5,), (121.8,)], 1.8),
        (4000.0, [(4000.3,), (4150.6,), (4501.0,), (4001.3,), (4001.6,)], 1.6),
        # Or read 60 too low, on the night after or at once.
        (300.0, [(300.3,), (1300.6,), (240.9,), (301.2,), (301.5,)], 1.5),
        (3.6, [(3.9,), (504.2,), (504.5,), (0.0,), (0.0,), (5.4,), (5.7,)], 2.1),
        # Or one too high for a night, and ninety too low the one after.
        (300.0, [(300.3,), (301.6,), (210.9,), (301.2,), (301.5,)], 1.5),
        # A total lost for more than a week, and put back short of what was
        # drawn since. Only that day is lost.
        (800.0, [(800.3,), (800.5, 0.0), *_CLIMB, (800.8,), (801.1,), (801.4,)], 4.1),
        # Counted wrong by more than was drawn meanwhile.
        (400.0, [(400.3,), (1400.6,), (1410.6,), (401.2,), (401.5,)], 1.5),
        # A pool filled meanwhile, on the day it reads wrong or is right again.
        (400.0, [(400.3,), (1451.3,), (451.6,), (451.9,)], 51.9),
        (45.0, [(45.3,), (215.6,), (66.9,), (67.2,)], 22.2),
        (300.0, [(300.3,), (803.3,), (809.3,), (353.1,), (353.4,)], 53.4),
        # At 0 for a night, and too high the one after, by a hundred for days
        # that filled a pool, or by a thousand.
        (4000.0, [(4000.3,), (0.0,), (4103.6,), (4160.4,), (4160.7,), (4061.0,)], 61.0),
        (4000.0, [(4000.3,), (0.0,), (5000.9,), (4001.2,), (4001.5,)], 1.5),
        (20.0, [(20.3,), (0.0,), (220.9,), (21.2,), (21.5,)], 1.5),
        # At 0 for a night on a farm, and sixty too high two nights later.
        (
            45.0,
            [
                *[(72.0,), (92.0,), (112.0,), (0.0,), (153.0,)],
                *[(245.0,), (205.0,), (236.0,), (256.0,)],
            ],
            211.0,
        ),
        # A hundred too low for a night, and sixty too high the one after.
        (800.0, [(806.0,), (706.3,), (866.6,), (807.6,), (807.9,)], 7.9),
        (800.0, [(800.3,), (306.3,), (469.5,), (469.8,), (475.8,), (831.8,)], 31.8),
        # A thousand too low while a pool is filled, no jump to go back on.
        (1984.0, [(1984.3,), (984.6,), (1024.9,), (2025.2,)], 41.2),
        # A counter that closed at 0 before a pool of more than a day can hold,
        # and starts again. The other days count.
        (1.0, [(1.6,), (0.0,), (38.2,), (38.9,), (39.8,), (0.0,), (0.3,)], 2.5),
        # A replaced meter that starts with one, and climbs past the old one.
        (38.5, [(43.2,), (43.3, 0.0), (30.9,), (35.4,), (44.1,), (48.0,)], 21.9),
        # Right again in two steps: the first one is no water.
        (800.0, [(800.3,), (950.6,), (860.9,), (861.2,), (801.5,), (801.8,)], 1.8),
        (800.0, [(800.3,), (850.6,), (951.6,), (901.9,), (802.9,)], 2.9),
        (45.0, [(145.3,), (345.6,), (246.9,), (247.2,), (48.5,), (48.8,)], 3.8),
        (0.0, [(0.3,), (1000.6,), (1020.9,), (22.2,), (3.5,)], 3.5),
        # A leading digit lost for longer than a week, and right again on a
        # day that draws ten times as much.
        (80.0, [(80.3,), *_CLIMB, (86.6,), (86.9,)], 6.9),
        (30.3, [(30.6,), *_CLIMB, (36.9,), (37.2,)], 6.9),
        # Too high for a week, and right again where it stood.
        (400.0, [(430.0,), (430.5,), (400.0,)], 0.0),
        # Too high on the day before nine without a reading.
        (100.0, [(100.3,), (120.6,), *[()] * 9, (101.0,), (101.3,)], 1.3),
        (1594.0, [(1596.0,), (1594.0,)], 0.0),
    ],
)
async def test_a_register_is_not_water_beside_a_bad_reading(
    stood: float, days: list[tuple[float, ...]], water: float
) -> None:
    rows = _compiled(date(2026, 6, 1), days, stood=stood)
    total, *_ = await _year_to_date(rows, date(2026, 6, 30))
    assert total == pytest.approx(water)


@pytest.mark.parametrize(
    "days",
    [
        [(1984.3,), (2984.6,), (1984.9,), (1985.2,)],
        [(1984.3,), (0.0,), (2984.9,), (2985.2,), (1985.5,)],
    ],
)
def test_a_misread_that_is_right_again_leaves_no_refused_day(days: list[tuple[float, ...]]) -> None:
    """A year with a refused day is offered to nobody as the household's own."""
    rows = _compiled(date(2026, 6, 1), days, stood=1984.0)
    admitted, refused, _ = _admitted_changes(
        rows, "sensor.m", date(2026, 6, 1), date(2026, 6, 30), level=0
    )
    assert sum(m3 for _, m3 in admitted) == pytest.approx(0.3 * len(days))
    assert (len(admitted), refused) == (len(days), 0)


@pytest.mark.parametrize(
    ("stood", "days", "water"),
    [
        # Replaced: at 0 for a night, or a pool filled in its first days.
        (1613.0, [(1613.0,), (1.0,), (0.0,), (2.0,)], 2.0),
        (1265.0, [(1265.0,), (1.0,), (23.0, 0.2), (25.0,)], 25.0),
        (1200.0, [(1200.0,), (2.0,), (23.0,), (1.0,), (0.3,), (26.0,)], 26.0),
        # A counter that lost its total, and the day after drew about as much
        # as it had shown, or was given it back.
        (6.0, [(6.0,), (0.3,), (7.0,), (0.4,)], 1.4),
        (9.0, [(10.0,), (12.0, 0.024), (13.4,)], 4.4),
        (20.0, [(21.0,), (2.0,), (24.0,)], 4.0),
        (99.0, [(100.0,), (0.3,), (103.4,)], 4.4),
        (99.0, [(100.0,), (0.0,), (103.4,)], 4.4),
        (99.0, [(100.0,), (0.0,), (99.0,)], 1.0),
        # Ten days after it lost its total, a pool takes it to where it stood.
        (12.0, [(12.0, 0.0), *_CLIMB, (12.1,)], 12.1),
        (14.4, [(14.7,), (14.8, 0.1), *_CLIMB, (15.9,)], 0.3 + 0.2 + 15.8),
    ],
)
async def test_a_register_that_fell_and_climbed_on(
    stood: float, days: list[tuple[float, ...]], water: float
) -> None:
    rows = _compiled(date(2026, 6, 1), days, stood=stood)
    total, *_ = await _year_to_date(rows, date(2026, 6, 30))
    assert total == pytest.approx(water)


async def test_a_meter_too_high_for_a_week_is_right_again_across_a_clock_change() -> None:
    """The clocks go back on 25 October 2026, and the week is an hour longer."""
    days = [(400.3,), *[(430.6 + 0.3 * n,) for n in range(7)], (402.7,), (403.0,)]
    rows = _compiled(date(2026, 10, 19), days, stood=400.0)
    total, *_ = await _year_to_date(rows, date(2026, 10, 28))
    assert total == pytest.approx(3.0)


async def test_a_meter_that_reads_too_low_twice_is_no_counter() -> None:
    """It falls to near 0 and climbs on from there both times, and is a
    meter again each time it jumps back to where it stood."""
    days = [(400.3,), (0.2,), (0.4,), (401.0,), (401.2,), (0.1,), (0.5,), (402.0,)]
    rows = _compiled(date(2026, 3, 1), days, stood=400.0)
    total, *_ = await _year_to_date(rows, date(2026, 3, 8))
    assert total == pytest.approx(2.0)


async def test_a_register_read_too_low_over_new_year_is_measured_from_december() -> None:
    days = [(400.3,), (4.0,), (4.2,), (4.5,), (401.6,), (401.9,)]
    rows = _compiled(date(2025, 12, 29), days, stood=400.0)
    total, back, _since = await _year_to_date(rows, date(2026, 1, 3))
    # December keeps the 0.2 it climbed on the wrong register, and the 397.1
    # it jumped back are not water.
    assert total == pytest.approx(401.9 - 400.3 - 0.2)
    assert back == 0.0


async def test_a_new_meter_that_reads_0_counts_only_its_climb() -> None:
    """Back at a register no higher than a day's water, all of which would
    pass for drawn that day."""
    days = [(1.0,), (1.2, 0.0), (1.4,), (1.5, 0.0), (0.0,), (0.0, 1.8), (1.9, 0.0), (0.0,), (2.1,)]
    rows = _compiled(date(2026, 6, 1), days, stood=0.8)
    total, *_ = await _year_to_date(rows, date(2026, 6, 9))
    assert total == pytest.approx(1.3)  # 0.8 -> 2.1


async def test_a_meter_replaced_on_a_farm_counts_what_one_draws() -> None:
    """On that day it is no more than three times what it draws on most."""
    drawn = (4.1, 5.2, 4.4, 7.4, 3.9, 6.6, 5.3, 4.2, 4.4)
    days = [(round(800.0 + sum(drawn[: n + 1]), 1),) for n in range(len(drawn))]
    days += [(round(800.0 + sum(drawn) + 0.2, 1), 0.0, 9.9), (14.2,)]
    total, *_ = await _year_to_date(
        _compiled(date(2026, 6, 1), days, stood=800.0), date(2026, 6, 11)
    )
    assert total == pytest.approx(sum(drawn) + 0.2 + 14.2)


async def test_a_meter_misread_most_days_is_no_farm() -> None:
    """What it reads too low that night is not what it draws in a day."""
    days = [(40.3,), (5.0,), (40.9,), (5.0,), (41.5,), (41.8,), (42.1,), (42.4,), (42.7,), (5.0,)]
    total, *_ = await _year_to_date(
        _compiled(date(2026, 6, 1), days, stood=40.0), date(2026, 6, 10)
    )
    assert total == pytest.approx(2.7)  # 40.0 -> 42.7


async def test_a_young_meter_at_0_for_a_moment_every_night_is_no_farm() -> None:
    """All it ever measured is not what it draws in a day, or the first of
    those nights would count it."""
    nights = [(0.0, round(14.1 + 0.3 * n, 1)) for n in range(1, 10)]
    rows = _compiled(date(2026, 6, 1), nights, stood=14.1)
    total, *_ = await _year_to_date(rows, date(2026, 6, 9))
    assert total == pytest.approx(8 * 0.3)


@pytest.mark.parametrize(
    ("first", "old", "counted"),
    [
        (date(2026, 6, 1), [(800.3,)], False),
        (date(2026, 6, 1), [(800.3,), ()], True),
        (date(2026, 6, 1), [(800.3,), *[()] * 9], True),
        # An entity that keeps the old reading until the new meter is set up.
        (date(2026, 6, 1), [(800.3,), (800.3,)], True),
        (date(2026, 6, 1), [(800.0,), (800.0,)], True),
        # Over New Year, the days before it count as well.
        (date(2025, 12, 30), [(800.3,), ()], True),
    ],
)
async def test_a_replaced_meter_counts_what_its_days_could_have_drawn(
    first: date, old: list[tuple[float, ...]], counted: bool
) -> None:
    """2.9 m3 on the new one is more than a day's water, not than two days'."""
    rows = _compiled(first, [*old, (2.9,), (3.2,)], stood=800.0)
    total, *_ = await _year_to_date(rows, date(2026, 6, 20))
    before = old[0][0] - 800.0 if first.year == 2026 else 0.0
    assert total == pytest.approx(before + (2.9 if counted else 0.0) + 0.3)


@pytest.mark.parametrize(
    ("stood", "days", "water"),
    [
        # A replaced meter that climbs past where the old one stood, a day's
        # water at a time.
        (1.3, [(1.6,), (2.0,), (0.5,), (1.4,), (2.1,)], 2.8),
        # Put right 10 lower, at the cost of the next day, then a night too
        # low: back from that one alone.
        (400.0, [(400.3,), (390.3,), (390.5,), (399.9,), (50.0,), (400.4,)], 10.2),
        # A last digit read one too high, or too low, for a night. The year is
        # right again once the register is past it.
        (400.0, [(401.3,), (400.6,), (400.9,), (401.2,), (401.5,), (401.8,)], 1.8),
        (400.0, [(400.3,), (399.6,), (400.9,), (401.2,)], 1.2),
        # Back by just as much as it fell, a float step short of it.
        (40.0, [(40.2,), (4.9,), (5.2,), (40.5,)], 0.5),
        # Too high before and after it was too low.
        (40.0, [(40.3,), (60.5,), (4.0,), (4.2,), (60.9,), (41.3,), (41.5,)], 1.5),
        # An 8 for a 0 or a 1, down by less than a cubic metre on the way: a
        # night of 9 for 2 weeks later is no way back up from there.
        (
            1920.1,
            [
                *[(1920.3,), (1928.6,), (1928.9,), (1928.2,), (1921.5,), (1921.8,)],
                *[(1922.0,), (1992.3,), (1922.6,), (1922.8,)],
            ],
            2.7,
        ),
        # The other way about, and past it on a day that draws a lot.
        (
            1920.1,
            [
                *[(1920.3,), (1928.6,), (1928.9,), (1928.2,), (1928.5,), (1928.8,), (1922.1,)],
                *[(1922.5 + 0.5 * day,) for day in range(13)],
                *[(1929.95,), (1930.2,)],
            ],
            10.1,
        ),
        # A new meter that reads too high for a night does not come back to
        # where the old one stood.
        (742.0, [(742.3,), (742.4, 0.0, 0.2), (1.4,), (2.6,), (3.8, 805.6), (4.1,), (4.3,)], 4.7),
        # Nor does one that had run before, refused on the day it came.
        (742.0, [(742.3,), (3.5,), (4.7,), (5.9,), (805.6,), (7.1,), (7.3,)], 4.1),
        # The same when it is as much as a day could hold.
        (46.8, [(47.1,), (47.2, 0.0, 0.2), (1.4,), (2.6,), (3.8, 92.9), (4.1,), (4.3,)], 4.7),
        # At 0 for days, with no water on record for any of them.
        (800.0, [(800.3,), (0.0,), (0.0,), (0.0,), (0.0,), (804.0,), (804.3,)], 4.3),
        # At 0 on the day it is heard of again.
        (500.0, [(500.3,), *[()] * 9, (0.0,), (505.1,), (505.3,)], 5.3),
        (500.0, [(500.3,), *[(500.3,)] * 9, (0.0,), (505.1,), (505.3,)], 5.3),
        # Its tens lost on that day and the next, as if it had started again.
        (28.0, [(28.3,), *[(28.3,)] * 5, (1.2,), (1.5,), (31.8,), (32.0,)], 4.0),
        # At 0 at midnight between two days that drew more than most.
        (1529.5, [(1529.8,), (1531.4, 0.0), (1533.1,), (1533.4,)], 3.9),
        # Its first digits lost: what is left of them is no water.
        (1001.1, [(1001.4,), (1.6,), (1.9,), (1002.2,), (1002.5,)], 1.4),
        # Too low, and too high straight after.
        (
            1098.9,
            [
                *[(1099.1,), (1039.4,), (1039.6,), (1040.0,)],
                *[(1130.3,), (1130.5,), (1100.9,), (1101.1,)],
            ],
            2.2,
        ),
        # Near 0 while it is too high, twice, and right again by way of 0.
        (
            400.0,
            [
                *[(400.3,), (460.5,), (463.5, 0.0, 0.2), (0.0, 401.2)],
                *[(461.4,), (464.6, 0.0, 0.2), (0.0, 402.0), (462.3,), (402.6,)],
            ],
            2.6,
        ),
        # Put right too low, and right only after a moment at 0.
        (400.0, [(400.3,), (430.3,), (399.0,), (0.0, 400.9), (401.2,)], 1.2),
        # A reading that wavers near 0 is no counter's, nor is its moment at 0.
        (
            0.9,
            [(1.0,), (1.02,), (0.97,), (0.99,), (0.96,), (0.98,), (1.2, 0.0), (1.5,)],
            0.6,
        ),
        # A counter in the place of a meter that read 0 for a night: known by
        # where it restarted itself, not by where the meter stood.
        (
            799.8,
            [(800.0,), (800.3, 0.0), (800.6,), (0.2,), (0.5,), (0.9, 0.0, 0.1), (0.4,), (0.8,)],
            2.5,
        ),
    ],
)
async def test_what_a_register_that_fell_says_of_the_water(
    stood: float, days: list[tuple[float, ...]], water: float
) -> None:
    rows = _compiled(date(2026, 6, 1), days, stood=stood)
    total, *_ = await _year_to_date(rows, date(2026, 6, 30))
    assert total == pytest.approx(water)


async def test_a_meter_replaced_while_away_is_not_given_the_days_since_new_year() -> None:
    """Nothing says how long it was away, nor that it drew that much since."""
    rows = _compiled(date(2026, 3, 1), [(53.3,), (53.6,)], stood=742.0)
    total, *_ = await _year_to_date(rows, date(2026, 3, 2))
    assert total == pytest.approx(0.3)


async def test_a_reading_a_little_low_on_a_young_meter_is_not_water() -> None:
    """1.5 below a register of 10 is past the tenth Home Assistant takes for
    a restart, and too little to stand out from a day's water."""
    rows = [
        _row(date(2026, 3, 1), change=0.1, state=10.0, total=100.0),
        _row(date(2026, 3, 2), change=8.6, state=8.6, total=108.6),
        _row(date(2026, 3, 3), change=1.6, state=10.2, total=110.2),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 3))  # type: ignore[arg-type]
    assert total == pytest.approx(0.3)  # 9.9 -> 10.2


async def test_a_fall_after_a_netted_day_is_not_read_against_the_dip() -> None:
    """A netted day's water is measured across the drop before it.

    The registers either side of the day before the drop say nothing
    about it, so a fall after it is held for the day after as usual.
    """
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=4000.3, total=100.3),
        _row(date(2026, 3, 2), change=0.2, state=4000.5, total=100.5),
        _row(date(2026, 3, 3), change=-4000.5, state=0.0, total=-3900.0),
        _row(date(2026, 3, 4), change=4000.9, state=4000.9, total=100.9),
        _row(date(2026, 3, 5), change=-0.5, state=4000.4, total=100.4),
        _row(date(2026, 3, 6), change=0.7, state=4001.1, total=101.1),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 6))  # type: ignore[arg-type]
    assert round(total, 3) == 1.1  # 4000.0 -> 4001.1


async def test_a_genuine_swap_is_dropped_whole() -> None:
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=4000.3, total=100.3),
        _row(date(2026, 3, 2), change=-4000.0, state=0.3, total=-3899.7),
        _row(date(2026, 3, 3), change=0.4, state=0.7, total=-3899.3),
        _row(date(2026, 3, 4), change=0.5, state=1.2, total=-3898.8),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 4))  # type: ignore[arg-type]
    # The drop swallows the day after it; the water from then on counts.
    assert round(total, 3) == 0.8


async def test_a_negative_day_does_not_walk_a_reset_into_the_year() -> None:
    """One day below zero let the whole register in: 0.6 m3 became 4000.6."""
    days = [(4000.3,), (3999.9,), (0.0, 4000.4), (4000.6,)]
    rows = _compiled(date(2026, 3, 1), days, stood=4000.0)
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 3, 1), date(2026, 3, 4))  # type: ignore[arg-type]
    assert total == pytest.approx(0.6)


async def test_a_re_based_counter_does_not_bill_its_whole_register() -> None:
    """A pulse counter handed the real meter reading climbs, it does not reset."""
    rows = [
        _row(date(2026, 2, 14), change=0.3, state=45.2, total=45.2),
        _row(date(2026, 2, 15), change=1189.6, state=1234.8, total=1234.8),
        _row(date(2026, 2, 16), change=0.3, state=1235.1, total=1235.1),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 2, 16))  # type: ignore[arg-type]
    assert round(total, 3) == 0.6


async def test_a_heavy_but_believable_day_is_still_counted() -> None:
    """A pool fill is real water; only a register-sized day is refused."""
    rows = [
        _row(date(2026, 6, 1), change=0.3, state=300.3, total=300.3),
        _row(date(2026, 6, 2), change=60.0, state=360.3, total=360.3),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 6, 2))  # type: ignore[arg-type]
    assert round(total, 3) == 60.3


async def test_a_bucket_dated_after_the_window_is_not_billed_into_it() -> None:
    """The query comes back one day long; on 31 December that day is next year."""
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=100.3, total=100.3),
        _row(date(2026, 3, 2), change=0.4, state=100.7, total=100.7),
        _row(date(2026, 3, 3), change=0.5, state=101.2, total=101.2),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        asked, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 2))  # type: ignore[arg-type]
    assert round(asked, 3) == 0.7


@pytest.mark.parametrize("register", [400.3, 12.3])
async def test_a_year_whose_every_bucket_is_refused_is_unreadable_not_empty(
    register: float,
) -> None:
    """A meter still at 0 when each day closes poisons every bucket; that is not zero.

    Its register at the end of the day before is the dip itself, so there
    is no climb to read the day's water from. Nor does a young one draw all
    it ever measured every day.
    """
    rows = [
        _row(date(2026, 1, 1 + n), change=register, state=0.0, total=register * (n + 1))
        for n in range(5)
    ]
    with (
        patch(_ROWS, new=AsyncMock(return_value=rows)),
        pytest.raises(co.RecorderUnavailable, match="every one of"),
    ):
        await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 1))  # type: ignore[arg-type]


async def test_a_year_with_no_buckets_at_all_is_still_zero() -> None:
    """An empty year may be anchored at zero; only a refused one may not."""
    with patch(_ROWS, new=AsyncMock(return_value=[])):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 1))  # type: ignore[arg-type]
    assert total == 0.0


async def test_one_admitted_bucket_is_enough_to_call_the_year_readable() -> None:
    rows = [
        _row(date(2026, 1, 1), change=0.3, state=0.3, total=0.3),
        _row(date(2026, 1, 2), change=0.4, state=10.4, total=10.4),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 1))  # type: ignore[arg-type]
    assert round(total, 3) == 0.4


async def test_a_meter_whose_history_starts_inside_the_window_loses_its_first_day() -> None:
    """A deliberate trade, and until now an untested one.

    Home Assistant builds `change` by subtracting the sum found strictly
    before the window and falls back to zero when there is none, so a
    counter that starts at 0 inside the window has its whole register for
    the change of its first bucket. That reads exactly like a purge, and
    the two cannot be told apart from the row, so the day is dropped either
    way. It costs that day for the rest of the year, which is why it is
    pinned here rather than left to be re-decided by accident.
    """
    rows = [
        _row(date(2026, 1, 5), change=0.3, state=0.3, total=0.3),
        _row(date(2026, 1, 6), change=0.4, state=0.7, total=0.7),
        _row(date(2026, 1, 7), change=0.5, state=1.2, total=1.2),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 1, 7))  # type: ignore[arg-type]
    # 0.3 of genuinely consumed water is missing, and stays missing.
    assert round(total, 3) == 0.9


@pytest.mark.parametrize(
    ("days", "water"),
    [
        # It drew 3.1 on the day it got its sensor, and 0.3 the day after.
        ([(812.0, 815.1), (815.4,)], 3.4),
        # The sensor came up on 0, or on a reading 40 too low.
        ([(0.0, 812.0), (812.3,)], 0.3),
        ([(772.0, 812.0), (812.3,)], 0.3),
    ],
)
async def test_the_first_day_of_a_meters_sensor_is_water(
    days: list[tuple[float, ...]], water: float
) -> None:
    """Its sum starts at 0 with its first reading, so what it adds that day
    was drawn, where the register says it was not the whole of it."""
    rows = _compiled(date(2026, 6, 10), days, stood=days[0][0], total=0.0)
    total, *_ = await _year_to_date(rows, date(2026, 6, 11))
    assert total == pytest.approx(water)


async def test_the_first_day_of_an_external_statistic_is_not() -> None:
    """It shows no register to tell a day's water from all there was before."""
    rows = _compiled(date(2026, 6, 10), [(812.0, 815.1), (815.4,)], stood=812.0, total=0.0)
    total, *_ = await _year_to_date([row | {"state": None} for row in rows], date(2026, 6, 11))
    assert total == pytest.approx(0.3)


async def test_a_day_that_shows_no_register_counts_what_it_adds() -> None:
    """An import can leave one between the days Home Assistant compiled."""
    rows = _compiled(date(2026, 6, 1), [*_TWICE_FROM_0, (3.0,), (5.0,), (5.4,)], stood=5.0)
    rows[8]["state"] = None
    total, *_ = await _year_to_date(rows, date(2026, 6, 30))
    # It had drawn 2.4 by the time it read 0.8.
    assert total == pytest.approx(2.4 + 5.4 - 0.8)


@pytest.mark.parametrize(
    ("days", "twice"),
    [
        ([(6.0,), (6.2, 0.0, 6.4), (6.7,)], 0.0),
        # Nor is what it shows on the next day a climb from there.
        ([(6.0, 0.0, 6.2), (6.5,)], 6.0),
    ],
)
async def test_a_day_that_shows_no_register_is_not_one_at_0(
    days: list[tuple[float, ...]], twice: float
) -> None:
    """The counter still has not closed lower for more than seven days."""
    known = [*_TWICE_FROM_0, (2.9,), (5.0,), (5.2,), (5.4,), (5.6,), (5.8,)]
    rows = _compiled(date(2026, 6, 1), [*known, *days], stood=5.0)
    rows[9]["state"] = None
    total, *_ = await _year_to_date(rows, date(2026, 6, 30))
    # It had drawn 2.4 by the time it read 0.8.
    assert total == pytest.approx(2.4 + days[-1][-1] - 0.8 + twice)


@pytest.mark.parametrize(("until", "known"), [(4, True), (5, False)])
async def test_days_that_stopped_do_not_say_when_the_year_began(until: int, known: bool) -> None:
    """The last day on record is 3 June, and the running one has none yet."""
    first = date(2026, 6, 1)
    rows = _compiled(first, [(1.0,), (1.3,), (1.6,)], stood=0.7)
    *_, since = await _year_to_date(rows, date(2026, 6, until))
    assert since == (dt_util.start_of_local_day(first).timestamp() if known else None)


@pytest.mark.parametrize(
    ("reading", "seen"), [(42.2, True), (42.4, False), (38.4, True), (38.2, False), (None, True)]
)
async def test_an_answer_that_ends_elsewhere_than_the_meter_stands_has_no_days(
    reading: float | None, seen: bool
) -> None:
    """The hour a pool was filled in is not compiled yet, or the one a meter
    was replaced in. The answer says what it has all the same."""
    first = date(2026, 6, 1)
    rows = _compiled(first, [(40.1,), (40.3,)], stood=40.0)
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        answer = await co._recorder_ytd_m3(
            None,  # type: ignore[arg-type]
            "sensor.m",
            date(2026, 1, 1),
            date(2026, 6, 2),
            stands=lambda: reading,
        )
    assert answer is not None
    total, _back, since = answer
    assert total == pytest.approx(0.3)
    assert since == (dt_util.start_of_local_day(first).timestamp() if seen else None)


async def test_a_meter_installed_today_still_anchors_its_year() -> None:
    """The boundary trim is not evidence the year is unreadable.

    Counting the first-bucket drop as a refusal made a meter whose only
    statistics bucket is its first look like a year nothing could read,
    so it refused to anchor where it used to anchor at zero.
    """
    rows = [_row(date(2026, 1, 5), change=0.3, state=0.3, total=0.3)]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 1, 7))  # type: ignore[arg-type]
    assert total == 0.0


async def test_the_first_days_of_a_year_are_empty_not_unreadable() -> None:
    """On 1-2 January a reset is all a year has; it has still used nothing."""
    rows = [
        _row(date(2026, 1, 1), change=5.0, state=5.0, total=5.0),
        _row(date(2026, 1, 2), change=-0.1, state=4.9, total=4.9),
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 1, 2))  # type: ignore[arg-type]
    assert total == 0.0


@pytest.mark.parametrize(("buckets", "unreadable"), [(3, False), (4, True)])
async def test_two_refusals_are_a_handful_and_three_are_not(buckets: int, unreadable: bool) -> None:
    """The first bucket is the boundary trim, every one after it refused:
    two of those may still be a year that used nothing, three may not."""
    rows = [
        _row(date(2026, 1, 1 + n), change=400.3, state=0.0, total=400.3 * (n + 1))
        for n in range(buckets)
    ]
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        read = co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 1))  # type: ignore[arg-type]
        if unreadable:
            with pytest.raises(co.RecorderUnavailable, match="every one of 3"):
                await read
        else:
            total, *_ = await read
            assert total == 0.0


async def test_a_month_of_refusals_is_still_unreadable() -> None:
    """The distinction is how many, not whether."""
    rows = [
        _row(date(2026, 3, 1 + n), change=400.3, state=0.0, total=400.3 * (n + 1))
        for n in range(10)
    ]
    with (
        patch(_ROWS, new=AsyncMock(return_value=rows)),
        pytest.raises(co.RecorderUnavailable, match="every one of"),
    ):
        await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 11))  # type: ignore[arg-type]


async def test_a_float_step_below_zero_is_a_still_day() -> None:
    """Adjusted statistics leave a day that stood still one float step off zero.

    Read as a register going backwards, the day was refused and held
    against the next one, which then netted to nothing and was refused too.
    """
    step = 2.0**-40
    rows = [
        _row(date(2026, 3, 1), change=0.3, state=4000.3, total=5000.3),
        _row(date(2026, 3, 2), change=-step, state=4000.3, total=5000.3 - step),
        _row(date(2026, 3, 3), change=step, state=4000.3, total=5000.3),
        _row(date(2026, 3, 4), change=0.4, state=4000.7, total=5000.7),
    ]
    start, end = date(2026, 3, 1), date(2026, 3, 4)
    admitted, refused, _ = _admitted_changes(rows, "sensor.m", start, end, level=0)
    assert len(admitted) == 4
    assert refused == 0
    assert [m3 for _bucket, m3 in admitted][1:3] == [0.0, 0.0]


async def test_a_float_step_below_zero_does_not_refuse_the_year() -> None:
    rows = _year_rows(2026, 0.25, odd={date(2026, 6, 10): -(2.0**-40)})
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total = await co._recorder_full_year_m3(None, "sensor.m", 2026)  # type: ignore[arg-type]
    assert total is not None and round(total, 2) == 364 * 0.25


def _imported_then_live(year: int, join: date, first: date) -> list[dict[str, Any]]:
    """History imported in delta mode up to ``join``, the live sensor after it.

    import_statistics works each state back from the live row after the
    file, so under a counter that started at 0.2 every imported state is
    below zero. A day draws 0.25 m3 throughout, from ``first`` on, so the
    day the import joins the live register claims more than that register.
    """
    day = first
    imported = (join - day).days
    state, running = 0.2 - imported * 0.25, -imported * 0.25
    rows = []
    while day.year <= year:
        rows.append(_row(day, change=0.25, state=state, total=running))
        day += timedelta(days=1)
        state += 0.25
        running += 0.25
    return rows


async def test_imported_days_below_a_zero_register_are_water() -> None:
    """Measured against a register below zero, every imported day read as a reset."""
    rows = _imported_then_live(2026, date(2026, 3, 1), date(2026, 1, 1))
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total, *_ = await co._recorder_ytd_m3(None, "sensor.m", date(2026, 1, 1), date(2026, 3, 10))  # type: ignore[arg-type]
    assert round(total, 2) == 69 * 0.25


async def test_a_year_the_import_joins_the_live_register_in_is_offered() -> None:
    rows = _imported_then_live(2026, date(2026, 3, 1), date(2025, 12, 20))
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total = await co._recorder_full_year_m3(None, "sensor.m", 2026)  # type: ignore[arg-type]
    assert total is not None and round(total, 2) == 365 * 0.25


async def test_the_join_day_counts_its_climb_in_the_full_year() -> None:
    """A dip to 0 on the join day makes Home Assistant add the register again.

    The year-to-date reader counts the climb from the imported register, so
    the full-year one has to count the same rather than the change.
    """
    rows = _imported_then_live(2026, date(2026, 3, 1), date(2025, 12, 20))
    join = dt_util.start_of_local_day(date(2026, 3, 1)).timestamp()
    for row in rows:
        if row["start"] == join:
            row["change"] += 0.2
    with patch(_ROWS, new=AsyncMock(return_value=rows)):
        total = await co._recorder_full_year_m3(None, "sensor.m", 2026)  # type: ignore[arg-type]
    assert total is not None and round(total, 2) == 365 * 0.25
