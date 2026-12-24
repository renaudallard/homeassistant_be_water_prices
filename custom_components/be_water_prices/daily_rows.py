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

"""Which of the recorder's daily rows are water.

Home Assistant keeps a running sum of the meter's readings, and a meter that
misreads, restarts or is replaced leaves days in it that no household drew.
"""

from __future__ import annotations

import logging
import math
from bisect import bisect_right, insort
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise
from typing import Any

from homeassistant.util import dt as dt_util

from .ytd_fold import (
    _AWAY_M3_PER_DAY,
    _IMPLAUSIBLE_JUMP_M3,
    _MAX_STEP_M3,
    _RESET_SHARE,
    _SECONDS_PER_DAY,
)

_LOGGER = logging.getLogger(__name__)


# A ``change`` is one float sum less another, so it can come out a float step
# off, 2**-40 m3 on a sum near 5000: a bucket that stood still after adjusted
# statistics, or one that added the whole register. A thousandth of a litre is
# far below any meter's step and far above that noise.
_SUM_NOISE_M3 = 1e-6


# Water that does not stand out from a day's. A household draws a quarter of
# a cubic metre on most days, and watering a garden makes it one or two. See
# _days_water for a meter that draws more.
_DAYS_WATER_M3 = 2.0
# How many days back a register that falls may show a misread began. A digit
# misread or mistyped is put right within days, and so is the total of a
# counter that lost it; further back, a register that has been replaced starts
# to pass for one that has come back.
_MISREAD_DAYS = 7
# How many days back the most a counter draws on one is looked for: a garden is
# watered, or a pool topped up, a few times a month.
_BUSY_DAYS = 31
# Midnights are an hour further apart, or nearer, across a clock change.
_DST_S = 3600.0


@dataclass
class _Day:
    """A bucket admitted as water, or refused for more than a day can hold."""

    start: float | None
    # What it holds, and what it held before a later register showed some
    # of that to be a misread.
    m3: float
    booked: float
    # The register at the end of the bucket before, and where it climbed to
    # in this one. None for a counter, whose register measures no water.
    span: tuple[float, float] | None
    # If it was refused, the falls the register had not come back from before it.
    refused: list[_Fall] | None = None
    # What it drew at least, less if some of ``m3`` may be a misread.
    least: float = 0.0


@dataclass(eq=False)
class _Fall:
    """A register that came down: from where it stood when the bucket before
    closed, or had climbed to by the time it fell, to where, in which bucket,
    and the number of buckets admitted before it."""

    stood: float
    top: float
    low: float
    bucket: float | None
    admitted: int
    # The last bucket it had moved in until then.
    moved: float
    # Whether it may be a counter that started again from 0, and whether it
    # climbed on from there as one does.
    near_0: bool
    climbed_on: bool = False


def _reach(levels: list[float], day_m3: float) -> float:
    """How high a counter can climb that started again from 0 at ``levels``,
    the lowest first.

    Twice the level it has started again from twice, and a day's water on
    top, for a day that draws more than those before it. Below anything
    while it has not done so twice: a meter is replaced once.
    """
    if len(levels) < 2:
        return -math.inf
    return 2.0 * levels[-2] + day_m3


def _admitted_changes(
    rows: list[Any], entity_id: str, start: date, end: date, *, level: int
) -> tuple[list[tuple[float | None, float]], int, float]:
    """The daily changes in ``rows`` over ``[start, end]`` that read as water.

    Returns each admitted change with the start of the bucket it was
    booked in, how many buckets a guard refused, and how much was taken
    back out of buckets a later register showed to be misreads. A bucket
    refused for claiming more than its days could hold is logged at
    ``level``.

    ``rows`` may begin before ``start``. Those are not returned, and tell
    what the register did until then.

    A counter that starts again from 0 every so often without saying so,
    one that forgets its total when it reboots for instance, is known by
    its habit: more than once it falls to near 0 and climbs on from there,
    where a meter is replaced once and one that misreads jumps back to
    where it stood. What each day adds to such a counter is that day's
    water, up to one step above its :func:`_reach`, unless it only showed 0
    for a moment, see :func:`_without_moments_at_0`; a register that stands
    higher is read as any other.
    """
    day_m3 = _days_water(rows)
    answer, levels = _read_registers(rows, entity_id, start, end, day_m3=day_m3, level=level)
    if len(levels) > 1:
        reach = _reach(levels, day_m3)
        rows = _without_moments_at_0(rows)
        answer, _ = _read_registers(
            rows, entity_id, start, end, day_m3=day_m3, reach=reach, level=logging.DEBUG
        )
    return answer


def _without_moments_at_0(rows: list[Any]) -> list[Any]:
    """The ``rows`` of a counter, without what it added by showing 0 for a moment.

    To Home Assistant it had started again, so all it shows after that is water.
    One that does so every night closes lower than the day before about as often
    as higher. One that does so now and then hardly ever does, and when it starts
    again, unless it draws more that day than it stood at. So once it has closed
    higher more than ``_MISREAD_DAYS`` times since it last closed lower, and over
    all ``rows`` more than three times as often as lower, a day it comes back
    from 0 holds what it climbed, and so do those before it since that last one.
    """
    read = rows.copy()
    higher, lower, since = 0, 0, 0
    back: list[tuple[int, float]] = []
    for index, (before, row) in enumerate(pairwise(rows), 1):
        if before.get("state") is None or row.get("state") is None:
            continue
        climbed = float(row["state"]) - float(before["state"])
        if climbed < 0.0:
            lower, since, back = lower + 1, 0, []
            continue
        if climbed > 0.0:
            higher, since = higher + 1, since + 1
        if _change_exceeds_the_register(row):
            back.append((index, climbed))
            if since > _MISREAD_DAYS and higher > 3 * lower:
                for at, water in back:
                    read[at] = {**rows[at], "change": water}
                back = []
    return read


def _days_water(rows: list[Any]) -> float:
    """What does not stand out from a day's water on the meter of ``rows``.

    Three times what it draws at least on two days of three, where that is
    more than a household's, as on a farm. A day whose change is the whole
    register tells nothing of that unless the register fell: a meter that read
    0 for a while adds all it ever measured. Nor do a few days, which may be
    misread: the rows are all read again once there are more.
    """
    drawn = sorted(
        _row_change(row) or 0.0
        for before, row in pairwise(rows)
        if not _change_exceeds_the_register(row)
        or float(row["state"]) < float(before.get("state") or 0.0)
    )
    usual = drawn[len(drawn) // 3] if len(drawn) > _MISREAD_DAYS else 0.0
    return max(_DAYS_WATER_M3, 3.0 * usual)


def _read_registers(
    rows: list[Any],
    entity_id: str,
    start: date,
    end: date,
    *,
    day_m3: float,
    reach: float = -math.inf,
    level: int,
) -> tuple[tuple[list[tuple[float | None, float]], int, float], list[float]]:
    """What :func:`_admitted_changes` returns, and the levels the register
    started again from 0 at, the lowest first.

    ``reach`` is the :func:`_reach` of a counter known to do that, whose
    changes are taken as they come. ``day_m3`` is what :func:`_days_water`
    makes of the rows.
    """
    # One step, or a day's water where that is more.
    step = max(_MAX_STEP_M3, day_m3)
    # A leak or a pool takes such a counter further than any day before.
    highest = reach + step
    opens = dt_util.start_of_local_day(start).timestamp()
    # Asking for a day period makes Home Assistant re-align the end of the
    # window to the following local midnight, and the end handed over is
    # already midnight, so the query comes back one day longer than it was
    # asked for: a clock that ran ahead before NTP corrected it leaves a
    # bucket dated tomorrow, and on 31 December tomorrow is next year.
    # Measured as the next local midnight rather than a fixed 86400, or the
    # 23-hour day the clocks go forward on would fall short of the cut.
    after_end = dt_util.start_of_local_day(end + timedelta(days=1)).timestamp()
    days: list[_Day] = []
    # How many buckets of the period were judged. A year every guard
    # rejects sums to the same 0.0 as a year that used no water, and the
    # caller may anchor an empty year at zero but not an unreadable one: a
    # cumulative meter that republishes 0 on a nightly reconnect and is
    # still at 0 when each day closes leaves every bucket carrying the
    # whole register with no climb to measure it by, all of them dropped,
    # and the year restarted at zero with the water already used lost
    # until January.
    judged = 0
    # The register at the end of the bucket before, which the bucket
    # after a dip climbs from. Unknown before the first row.
    register: float | None = None
    # A register drop waiting for the bucket after it, see below.
    pending_drop = 0.0
    # The falls the register has not come back from yet, each one from
    # lower than the one before it.
    falls: list[_Fall] = []
    # Those after which it started again from 0, and the levels it did so at.
    restarts: list[_Fall] = []
    levels: list[float] = []
    # The bucket it jumped up in to where it stands, by more than water can.
    jumped: float | None = None
    # The day before the window, so the first bucket in it counts as
    # following on rather than as arriving out of nowhere. Days with no
    # bucket of their own sit between this and the next one, and their
    # water is in whichever bucket comes next.
    previous = opens - _SECONDS_PER_DAY
    # The last bucket the register moved in. An entity keeps its old reading
    # on some days and has none to show on others, and the water of both is
    # in the bucket the register moves in again.
    moved = math.inf
    for index, row in enumerate(rows):
        before = register
        state = row.get("state")
        register = None if state is None else float(state)
        delta = _row_change(row)
        if delta is None:
            continue
        bucket = row.get("start")
        if bucket is not None and bucket >= after_end:
            continue
        gap_days, last_moved = _days_between(previous, bucket), moved
        if bucket is not None:
            previous = bucket
            if delta != 0.0 or before is None:
                moved = bucket
        if index == 0 and _change_is_the_whole_register(row):
            # The recorder builds ``change`` by subtracting the sum it
            # finds immediately before the window, and falls back to zero
            # when it finds none. The first bucket's change can then be the
            # meter's entire running total rather than that day's
            # consumption, and billing it into the window inflates the
            # year by every cubic metre the meter has ever measured.
            _LOGGER.debug(
                "%s: nothing recorded before the first day read; dropping it rather than"
                " billing the meter's running total",
                entity_id,
            )
            # Not counted as a refusal: a meter whose statistics start today
            # has no bucket but this one, and its year anchors at zero.
            continue
        inside = bucket is None or bucket >= opens
        judged += inside
        if before is not None and register is not None:
            stood_before = _refused_misread(days, before, register, bucket, day_m3)
            if stood_before is not None:
                # Read on from there, as Home Assistant would have.
                before, falls = stood_before
                delta = register if register < _RESET_SHARE * before else register - before
                row = {**row, "change": delta}
                pending_drop, jumped = 0.0, None
        exceeds = _change_exceeds_the_register(row)
        # What can have been drawn since the register last moved.
        room = day_m3 + _days_between(last_moved, bucket) * _AWAY_M3_PER_DAY
        # More than a counter draws on a day after those of the month before.
        busiest = max((min(day.m3, day.least) for day in days[-_BUSY_DAYS:]), default=0.0)
        busy = min(busiest + 3.0 * _DAYS_WATER_M3, step)
        # A register that fell this far is a meter that started again to Home
        # Assistant. At near 0 it may be a counter that did.
        reset = before is not None and register is not None and register < _RESET_SHARE * before
        near_0 = register is not None and register <= day_m3 and (exceeds or reset)
        # Down from where it jumped up to days ago, it is right again.
        right_again = reset and _within_days(jumped, bucket)
        if reset:
            jumped = None
        elif before is not None and register is not None and register - before > step:
            jumped = bucket
        # A counter known to do that, on a day it stood within its reach and
        # drew no more than one step can hold.
        counter = (
            register is not None
            and register <= highest
            and (near_0 or before is None or before <= highest)
            and not right_again
            and delta <= step
            and not (exceeds and _misread_that_day(before or 0.0, register, delta, day_m3, busy))
        )
        low: _Fall | None = None
        counted = False
        pending = falls.copy()
        if before is not None and register is not None:
            low = _low_reading_ended(
                falls, levels, days, before, register, bucket, room, day_m3, busy, highest
            )
        if low is not None:
            counted = low.climbed_on
            for fall in restarts:
                fall.climbed_on = fall.admitted < low.admitted
            restarts = [fall for fall in restarts if fall.climbed_on]
            levels = sorted(fall.stood for fall in restarts)
        elif not counter and (delta < 0 or exceeds or delta > step):
            # Only a counter comes back between the days of a heavy user.
            a_day = day_m3 if near_0 else _DAYS_WATER_M3
            spike = _took_back_a_spike(days, register, bucket, near_0, a_day)
            if spike is not None and register is not None:
                # Its fall is settled against the misread it ends, and
                # holding it as well would cost the next day.
                pending_drop = 0.0
                misread, stood = spike
                falls = [fall for fall in falls if fall.admitted <= misread]
                if register < stood - _SUM_NOISE_M3:
                    # Right again, a little lower than before the misread.
                    fall = _Fall(stood, stood, register, bucket, len(days), last_moved, False)
                    falls.append(fall)
                continue
        top = register
        if before is not None and register is not None:
            if register < before - _SUM_NOISE_M3:
                # Home Assistant adds what a register shows since it started
                # again to what it had climbed until then. More than one step
                # can hold is a register that started again twice.
                until = delta - register if exceeds else 0.0
                top = before + (until if until <= step else 0.0)
                # One day of a counter closes lower than the one before it
                # without either being misread.
                if near_0 or before > reach:
                    again = near_0 or ((exceeds or reset) and before <= highest)
                    again = again and not right_again
                    fall = _Fall(before, top, register, bucket, len(days), last_moved, again)
                    falls.append(fall)
            if register > 0 and falls and falls[-1].near_0 and not falls[-1].climbed_on:
                falls[-1].climbed_on = True
                restarts.append(falls[-1])
                insort(levels, falls[-1].stood)
        if counter and reset and delta < 0 and register is not None:
            # The sum of a total sensor follows it down, where that of a
            # total_increasing one adds what it shows since.
            delta = register
        if delta < 0:
            # A register that went backwards is not consumption, and
            # subtracting it from the rest of the year would erase months
            # of water that was really used. It is held against the bucket
            # that follows it instead: a genuine swap or a lost run-up
            # leaves the pair negative and is dropped whole, and one that
            # recovers nets to the water actually used.
            pending_drop += delta
            continue
        owed, pending_drop = pending_drop, 0.0
        span: tuple[float, float] | None = None
        if top is not None and not counter:
            # The first bucket has none before it to start from, and its own
            # change says where the register stood, to a float step.
            span = (top - delta if before is None else before, top)
        if low is not None and register is not None:
            # Home Assistant adds the whole way up from the low reading,
            # and the water of all the days since is the climb from where
            # the register last stood right.
            m3, kind = register - low.stood, "recovered"
        elif counter:
            m3, kind = max(0.0, delta + owed), "single"
        elif exceeds:
            # A register cannot consume more than it reads. Home Assistant
            # treats a numeric dip on a total_increasing meter as a reset
            # and then adds the whole recovered reading to the sum, so a
            # meter that briefly reported 0 leaves a day whose change is
            # its entire register. Billed into the year that became the
            # high-water mark and pinned both sensors until January.
            #
            # The day still drew water, and the register's climb from the
            # end of the bucket before is that water. A previous register
            # of 0 is the dip itself rather than a reading to climb from,
            # and one above this bucket's is a different register: a meter
            # just replaced, or a counter that started again from 0. Its
            # change is water when the days it holds can have drawn that
            # much, and is refused when they cannot.
            if register is not None and before is not None and before != 0.0 and before <= register:
                m3, kind = register - before, "recovered"
            elif delta <= room:
                m3, kind = delta, "single"
            else:
                _LOGGER.debug(
                    "%s: dropping a bucket whose change %s exceeds the register %s",
                    entity_id,
                    delta,
                    state,
                )
                days.append(_Day(bucket, 0.0, 0.0, span, refused=pending))
                continue
        elif owed < 0.0:
            m3, kind = delta + owed, "netted"
            if m3 <= 0.0:
                _LOGGER.debug("%s: dropping a register drop and its follow-up bucket", entity_id)
                continue
        else:
            m3, kind = delta, "single"
        if _exceeds_a_day(m3, entity_id, kind, gap_days, level=level if inside else logging.DEBUG):
            days.append(_Day(bucket, 0.0, 0.0, span, refused=pending))
            continue
        if low is not None:
            m3 = _settle_the_days_since(low, days, m3, counted=counted)
        least = _drawn_at_least(m3, before, register, pending, day_m3, busiest)
        days.append(_Day(bucket, m3, m3, span, least=least))
    days = [
        day for day in days if day.refused is None and (day.start is None or day.start >= opens)
    ]
    taken_back = sum(day.booked - day.m3 for day in days)
    return ([(day.start, day.m3) for day in days], judged - len(days), taken_back), levels


def _misread_that_day(
    before: float, register: float, change: float, day_m3: float, busy: float
) -> bool:
    """Whether a counter that fell that day had misread, rather than started
    again from 0.

    It closed the day where a day's water would have taken it. From 0 that
    takes more than such a counter draws on a ``busy`` day, or it had climbed
    by more than that before it fell.
    """
    back = before > day_m3 and 0.0 <= register - before <= day_m3
    return back and max(before, change - register) > busy


def _drawn_at_least(
    m3: float,
    before: float | None,
    register: float | None,
    falls: list[_Fall],
    day_m3: float,
    busiest: float,
) -> float:
    """What a day that counts ``m3`` drew at least.

    A counter near 0 may have misread rather than started again. When it ends
    within a day's water of where it had stood, it need not have drawn more than
    that, unless some day had already taken it as far.
    """
    if before is None or register is None:
        return m3
    if before <= day_m3:
        before = falls[-1].stood if falls else math.inf
    back = busiest + _SUM_NOISE_M3 < before <= register <= before + day_m3
    return register - before if back else m3


def _days_between(earlier: float, later: float | None) -> float:
    """How many days lie between two buckets."""
    return 0.0 if later is None else max(0.0, (later - earlier) / _SECONDS_PER_DAY - 1.0)


def _within_days(earlier: float | None, later: float | None) -> bool:
    """Whether a misread of one bucket can be put right in the other."""
    if earlier is None or later is None:
        return False
    return later - earlier <= _MISREAD_DAYS * _SECONDS_PER_DAY + _DST_S


def _low_reading_ended(
    falls: list[_Fall],
    levels: list[float],
    days: list[_Day],
    before: float,
    register: float,
    bucket: float | None,
    room: float,
    day_m3: float,
    busy: float,
    highest: float,
) -> _Fall | None:
    """The fall that led to a low reading ``register`` shows to be over, if any.

    Takes the falls the register has come back from or passed off ``falls``.

    A counter is known by the other ``levels`` it started again from 0 at, the
    one being judged is no evidence of its own: by one no higher and at least
    half as high, or by its :func:`_reach`. One from higher can be a meter
    that was replaced.
    """
    low = None
    while falls:
        fall = falls[-1]
        others = levels.copy()
        if fall.climbed_on:
            others.remove(fall.stood)
        no_higher = bisect_right(others, fall.stood)
        alike = others[no_higher - 1] if no_higher else 0.0
        climbed = register - (before if low is None else low.stood)
        known = max(highest, _reach(others, day_m3), 2.0 * alike)
        if _came_back(
            fall,
            climbed,
            register,
            days,
            bucket,
            room,
            day_m3,
            busy,
            counter=fall.stood <= known,
        ):
            low = fall
        elif register < fall.stood:
            break
        falls.pop()
    return low


def _came_back(
    fall: _Fall,
    climbed: float,
    register: float,
    days: list[_Day],
    bucket: float | None,
    room: float,
    day_m3: float,
    busy: float,
    *,
    counter: bool,
) -> bool:
    """Whether ``register``, having ``climbed`` that much at once, is back
    from ``fall``.

    A meter that misread low comes back all at once, to where it stood and
    the water since, and no water jumps back like that. One that was
    replaced, or a counter that started again from 0, climbs past where it
    stood day by day, or on a day that draws a lot. So one that
    ``climbed_on`` from near 0 is back only if it lands where the water of
    the days since would have taken it, or where it was when it fell, as a
    counter does that has the total it lost put back.
    """
    depth = fall.stood - fall.low
    # What it climbed on the wrong register may be more than was drawn. A fall
    # no deeper than a day's water is over once the register is past it.
    if climbed < depth - day_m3:
        return False
    since = [day.m3 for day in days[fall.admitted :] if day.m3 > 0.0 and day.start != fall.bucket]
    unseen = max(0.0, _days_between(fall.moved, bucket) - len(since)) * _AWAY_M3_PER_DAY
    recent = _within_days(fall.bucket, bucket)
    water = register - fall.top
    most = day_m3 + unseen
    # A counter's own water takes it that far as well, but seldom just to where
    # it stood on a day that draws more than those before it.
    put_back = recent and climbed > busy
    put_back = put_back and -day_m3 <= water <= sum(since) + most
    if fall.near_0 and ((counter and not put_back) or (fall.climbed_on and climbed <= room)):
        return False
    if not fall.climbed_on:
        # The day it comes back may have filled a pool.
        most = max(most, _MAX_STEP_M3)
        return register >= fall.stood and (
            (not fall.near_0 and climbed <= _IMPLAUSIBLE_JUMP_M3) or water <= sum(since) + most
        )
    if fall.top >= _MAX_STEP_M3:
        # So it may here, where a pool alone seldom takes a register that high.
        # Later than a misread is put right, the pool is the likelier one.
        most = max(most, _MAX_STEP_M3 if recent else busy)
    # A climb of more water than way back is explained by water alone.
    most = min(most, fall.top - fall.low)
    if recent and climbed > 2.0 * room and -day_m3 <= water <= most:
        return True
    return sum(since) - _SUM_NOISE_M3 <= water <= sum(since) + most


def _settle_the_days_since(low: _Fall, days: list[_Day], water: float, *, counted: bool) -> float:
    """What the bucket a register is back in holds of the ``water`` drawn
    since ``low``: what the days in between leave of it.

    They keep what they climbed on the wrong register, which is water all the
    same, unless that is more than there was. A counter that ``counted`` on
    from 0 has then been put back short of what it had drawn.
    """
    since = days[low.admitted :]
    for day in since:
        day.span = (low.stood, low.stood)
    # What the register showed when the day it fell closed is no water of it.
    shown = min(low.low, since[0].m3) if since and since[0].start == low.bucket else 0.0
    rest = water - (sum(day.m3 for day in since) - shown)
    if rest >= -_SUM_NOISE_M3:
        if shown:
            since[0].m3 = max(0.0, since[0].m3 - shown)
        return max(0.0, rest)
    if counted:
        return 0.0
    for day in since:
        day.m3 = 0.0
    return water


def _refused_misread(
    days: list[_Day], last: float, register: float, bucket: float | None, day_m3: float
) -> tuple[float, list[_Fall]] | None:
    """Where the register would have stood by now, and the falls it had not
    come back from, had it not jumped up by more than a day can hold, if
    ``register``, after ``last``, shows that was a misread.

    It is back within days, no further above that than one step can hold, or a
    tenth of the jump. One that stays up was given another reading. What it
    climbed meanwhile is water, unless it is back and that is more than there
    was.
    """
    found: tuple[int, float, float, float, list[_Fall]] | None = None
    since = 0.0
    for index in range(len(days) - 1, -1, -1):
        day = days[index]
        if day.span is None or not _within_days(day.start, bucket):
            break
        before, high = day.span
        if day.refused is not None and high - before > _MAX_STEP_M3:
            # Where it stood, or before a low reading it jumped up from.
            stood = max([before, *(fall.stood for fall in day.refused if fall.stood <= register)])
            most = max(_MAX_STEP_M3, day_m3, (1.0 - _RESET_SHARE) * (high - stood))
            if register - stood > since + most:
                break
            # Its total was put back after it had counted on from a low reading,
            # and there it stays.
            if register >= high >= stood > before > _SUM_NOISE_M3:
                break
            # A counter is at 0 each time it starts again, and climbs on.
            if before <= _SUM_NOISE_M3 and (stood == before or register >= last):
                break
            found = index, before, high - before, since, day.refused
        since += day.m3
    if found is None:
        return None
    index, before, jump, since, falls = found
    more_than_there_was = -day_m3 <= register - before < since
    for day in days[index:]:
        day.refused = None
        if more_than_there_was:
            day.m3, day.span = 0.0, (before, before)
        elif day.span is not None:
            day.span = (max(before, day.span[0] - jump), max(before, day.span[1] - jump))
    return before if more_than_there_was else before + since, falls


def _took_back_a_spike(
    days: list[_Day], register: float | None, bucket: float | None, near_0: bool, day_m3: float
) -> tuple[int, float] | None:
    """Cap the admitted day ``register`` shows was a misread, if it shows one,
    and say which, and where the register stood before it.

    A meter that misreads high before midnight and is corrected after it
    leaves the spike in an admitted bucket and the correction in a later
    one, either as a negative change or, past a tenth of the register, as
    a reset that is refused. Netting only went forward, so the spike stayed
    in the year and in the rolling year.

    A register that comes back between the two a day began and ended on
    shows the high one was the outlier, and the day keeps only the climb to
    where it came back. One that comes back below where the day began goes
    on to the day before, since a misread can stand for days before anyone
    corrects it: the days on top of it began and ended on the wrong
    register, and the misread day keeps what their water leaves of the
    climb. Below them all it is a dip or a swap.

    A counter that starts again from 0 comes back between the days of the
    run before as well, and those hold water that was drawn. So going back
    over days, _MISREAD_DAYS of them at most, or a register ``near_0``,
    takes a jump that stands out from a day's water and from all the days
    it would take out. So does a register back where the bucket before the
    day left it, a litre lower at times, when the day began higher: it had
    not come back from a low reading that day, it was misread again.
    """
    if register is None:
        return None
    for index in range(len(days) - 1, -1, -1):
        day = days[index]
        if day.refused is not None:
            continue
        later = [other for other in days[index + 1 :] if other.refused is None]
        if day.span is None or (later and not _within_days(day.start, bucket)):
            return None
        before, high = day.span
        if register >= high:
            return None
        # Past the water it holds, the climb of a day was the way back up from
        # a low reading, or made up for a drop.
        between = register >= max(before, high - day.m3) - _SUM_NOISE_M3
        if between:
            climb = max(0.0, day.m3 - (high - register))
        elif not near_0 and abs(register - before) <= day_m3:
            climb = max(0.0, register - before)
        else:
            continue
        on_top = sum(other.m3 for other in later)
        if (later or near_0 or not between) and (
            day.m3 - climb <= day_m3 or day.m3 <= day_m3 + on_top
        ):
            return None
        for other in later:
            other.span = (register, register)
            if on_top > climb:
                other.m3 = 0.0
        day.m3, day.span = climb if on_top > climb else climb - on_top, (before, register)
        return index, before
    return None


def _exceeds_a_day(
    change: float, entity_id: str, kind: str, gap_days: float = 0.0, *, level: int
) -> bool:
    """Whether a bucket claims more water than the days behind it can hold.

    The live path holds a single report that climbs more than
    ``_MAX_STEP_M3``, plus whatever the meter's absence could have added,
    until the next reading agrees with it. A row of statistics has none.

    :func:`_change_exceeds_the_register` compares a day against its own
    register rather than against a day, and cannot see them all. A counter
    re-based onto the real meter reading leaves a bucket whose change is
    the whole re-base but whose register is larger still, so the shape test
    passes it. And the climb since the register last stood right can be a
    re-base as well.

    A day is dropped rather than held: there is no next reading to confirm
    it against, and the year's figure is a high-water mark, so admitting
    one bad day pins the bill until January.

    ``gap_days`` is how many days with no bucket of their own sit behind
    this one. A bucket is not always one day of water: Home Assistant
    carries a meter's running total across a gap and attributes the whole
    of it to the bucket the meter comes back in, so the day a meter returns
    from an outage holds the outage. The gap buys room at the rate a
    household plausibly draws, which is generous enough to keep a real
    catch-up and far too mean to let a re-based register through: a
    register carrying 4050 m3 is still refused after a year out of sight.
    """
    allowance = _IMPLAUSIBLE_JUMP_M3 + max(0.0, gap_days) * _AWAY_M3_PER_DAY
    if change <= allowance:
        return False
    # The id only at DEBUG: diagnostics redact the meter, and the recorder
    # readers warn here at a level that reaches the default log users
    # attach to issues.
    _LOGGER.log(
        level,
        "ignoring a %s change of %.1f m3 over %.0f day(s) on %s; no household uses "
        "that much, so it reads as a re-based or reset register rather than water",
        kind,
        change,
        gap_days + 1.0,
        entity_id if level <= logging.DEBUG else "the water meter",
    )
    return True


def _row_change(row: Any) -> float | None:
    """``row``'s change, with a float step either side of zero read as zero."""
    change = row.get("change")
    if change is None:
        return None
    change = float(change)
    return 0.0 if abs(change) <= _SUM_NOISE_M3 else change


def _change_exceeds_the_register(row: Any) -> bool:
    """Whether ``row`` claims more consumption than its register shows.

    True when the bucket's change is at least the register reading at its
    end, which no monotonic meter can produce in a day: it is the shape
    the recorder's reset arithmetic leaves behind after a dip. The two are
    the same when the dip came before the day's first water, and the change
    then falls a float step short as often as not.

    A register below zero is not one that arithmetic produced. Imported
    history does that: import_statistics in delta mode works each state
    back from the first row after the file, so under a counter that
    started near zero every imported state is negative, and measured
    against them every imported day was refused. Such a day is left to
    the daily bound instead.
    """
    change = _row_change(row)
    state = row.get("state")
    if change is None or state is None or float(state) < 0.0:
        return False
    return change > 0.0 and change >= float(state) - _SUM_NOISE_M3


def _change_is_the_whole_register(row: Any) -> bool:
    """Whether ``row``'s change can be the meter's cumulative total.

    The recorder had no earlier sum to subtract, which it reports by leaving
    ``change`` equal to ``sum``. A new sensor is counted from its first
    reading, so a change below its register is the water of its first day,
    unless it is more than one step can hold: the rows before it were purged,
    or it came up on a reading that was wrong.
    """
    change = row.get("change")
    total = row.get("sum")
    if not change or total is None or abs(float(change) - float(total)) >= 1e-9:
        return False
    first_day = row.get("state") is not None and 0.0 < float(change) <= _MAX_STEP_M3
    return not first_day or _change_exceeds_the_register(row)
