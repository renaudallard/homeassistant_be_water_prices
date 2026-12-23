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
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, NamedTuple

from homeassistant.util import dt as dt_util

from .ytd_fold import (
    _AWAY_M3_PER_DAY,
    _IMPLAUSIBLE_JUMP_M3,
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
# a cubic metre on most days, and watering a garden makes it one or two.
_DAYS_WATER_M3 = 2.0
# How many days back a register that falls may show a misread began. A digit
# misread or mistyped is put right within days; further back, a register that
# has been replaced starts to pass for one that has come back.
_MISREAD_DAYS = 7
# Midnights are an hour further apart, or nearer, across a clock change.
_DST_S = 3600.0


@dataclass
class _Day:
    """A bucket admitted as water."""

    start: float | None
    # What it holds, and what it held before a later register showed some
    # of that to be a misread.
    m3: float
    booked: float
    # The registers at the end of the bucket before and at its own end, or
    # None where they do not measure its water.
    span: tuple[float, float] | None


class _Fall(NamedTuple):
    """A register that came down: from where, to where, in which bucket, and
    the number of buckets admitted before it."""

    stood: float
    low: float
    bucket: float | None
    admitted: int
    # The last bucket it had moved in until then.
    moved: float
    # Whether it may be a counter that started again from 0: one that climbs
    # on from there is.
    near_0: bool


def _reach(restarts: list[_Fall]) -> float:
    """How high a counter that keeps starting again from 0 can climb.

    Twice the level it has started again from twice, and a day's water on
    top, for a day that draws more than those before it. Below anything
    while it has not done so twice: a meter is replaced once.
    """
    if len(restarts) < 2:
        return -math.inf
    return 2.0 * sorted(fall.stood for fall in restarts)[-2] + _DAYS_WATER_M3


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
    water, whatever its register says, up to its :func:`_reach`; a register
    that stands higher is read as any other.
    """
    answer, restarts = _read_registers(rows, entity_id, start, end, level=level)
    if len(restarts) > 1:
        answer, _ = _read_registers(
            rows, entity_id, start, end, counter_up_to=_reach(restarts), level=logging.DEBUG
        )
    return answer


def _read_registers(
    rows: list[Any],
    entity_id: str,
    start: date,
    end: date,
    *,
    counter_up_to: float = -math.inf,
    level: int,
) -> tuple[tuple[list[tuple[float | None, float]], int, float], list[_Fall]]:
    """What :func:`_admitted_changes` returns, and the falls after which the
    register started again from 0.

    Registers up to ``counter_up_to`` are those of a counter known to do
    that, whose changes are taken as they come.
    """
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
    restarts: list[_Fall] = []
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
            # when it finds none. The first bucket's change is then the
            # meter's entire running total rather than that day's
            # consumption, and billing it into the window inflates the
            # year by every cubic metre the meter has ever measured.
            #
            # It reads the same whether the earlier rows were purged or
            # the meter is genuinely new, so the bucket is dropped either
            # way: one missing day beats an unbounded over-count that
            # persists until the year turns.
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
        exceeds = _change_exceeds_the_register(row)
        # What can have been drawn since the register last moved.
        room = _DAYS_WATER_M3 + _days_between(last_moved, bucket) * _AWAY_M3_PER_DAY
        # A register that fell this far is a meter that started again to Home
        # Assistant. At near 0 it may be a counter that did.
        reset = before is not None and register is not None and register < _RESET_SHARE * before
        near_0 = register is not None and register <= _DAYS_WATER_M3 and (exceeds or reset)
        # A counter known to do that, on a day it stood within its reach.
        counter = (
            register is not None
            and register <= counter_up_to
            and (near_0 or before is None or before <= counter_up_to)
        )
        low: _Fall | None = None
        if before is not None and register is not None:
            low = _low_reading_ended(falls, restarts, days, before, register, bucket, room)
        if low is not None:
            restarts = [fall for fall in restarts if fall.admitted < low.admitted]
        elif not counter and (delta < 0 or exceeds):
            misread = _took_back_a_spike(days, register, bucket, near_0)
            if misread is not None:
                # Its fall is settled against the misread it ends, and
                # holding it as well would cost the next day.
                pending_drop = 0.0
                falls = [fall for fall in falls if fall.admitted <= misread]
                restarts = [fall for fall in restarts if fall.admitted <= misread]
                continue
        if before is not None and register is not None:
            if register < before and before > counter_up_to:
                falls.append(_Fall(before, register, bucket, len(days), last_moved, near_0))
            if register > 0 and falls and falls[-1].near_0 and falls[-1] not in restarts:
                restarts.append(falls[-1])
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
        if counter:
            m3, kind = max(0.0, delta + owed), "single"
        elif low is not None and register is not None:
            # Home Assistant adds the whole way up from the low reading,
            # and the water of all the days since is the climb from where
            # the register last stood right, so nothing is left counted on
            # those days.
            m3, kind, span = register - low.stood, "recovered", (low.stood, register)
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
                m3, kind, span = register - before, "recovered", (before, register)
            elif delta <= room:
                m3, kind = delta, "single"
            else:
                _LOGGER.debug(
                    "%s: dropping a bucket whose change %s exceeds the register %s",
                    entity_id,
                    delta,
                    state,
                )
                continue
        elif owed < 0.0:
            # Its water is measured across the drop, not from the
            # register before it, so there is no spike to read off it.
            m3, kind = delta + owed, "netted"
            if m3 <= 0.0:
                _LOGGER.debug("%s: dropping a register drop and its follow-up bucket", entity_id)
                continue
        else:
            m3, kind = delta, "single"
            if register is not None:
                # The first bucket has none before it to start from, and its
                # own change says where the register stood, to a float step.
                span = (register - delta if before is None else before, register)
        if _exceeds_a_day(m3, entity_id, kind, gap_days, level=level if inside else logging.DEBUG):
            continue
        if low is not None:
            for day in days[low.admitted :]:
                day.m3, day.span = 0.0, (low.stood, low.stood)
        days.append(_Day(bucket, m3, m3, span))
    days = [day for day in days if day.start is None or day.start >= opens]
    taken_back = sum(day.booked - day.m3 for day in days)
    return ([(day.start, day.m3) for day in days], judged - len(days), taken_back), restarts


def _days_between(earlier: float, later: float | None) -> float:
    """How many days lie between two buckets."""
    return 0.0 if later is None else max(0.0, (later - earlier) / _SECONDS_PER_DAY - 1.0)


def _low_reading_ended(
    falls: list[_Fall],
    restarts: list[_Fall],
    days: list[_Day],
    before: float,
    register: float,
    bucket: float | None,
    room: float,
) -> _Fall | None:
    """The fall that led to a low reading ``register`` shows to be over, if any.

    Takes the falls the register has passed off ``falls``. A meter that
    misread low comes back all at once, to where it stood and the water
    since, and no water jumps back like that. One that was replaced, or a
    counter that started again from 0, climbs past where it stood day by
    day, or on a day that draws a lot.
    """
    low = None
    while falls and register >= falls[-1].stood:
        fall = falls.pop()
        climbed = register - (before if low is None else low.stood)
        if climbed < fall.stood - fall.low - _SUM_NOISE_M3:
            continue
        climbed_on = fall in restarts
        if climbed_on and (fall.stood <= _reach(restarts) or fall.stood - fall.low <= room):
            # A counter's own water takes it that far.
            continue
        if (climbed_on or climbed > _IMPLAUSIBLE_JUMP_M3) and not _is_the_water_since(
            register - fall.stood, days, fall, bucket
        ):
            continue
        low = fall
    return low


def _is_the_water_since(water: float, days: list[_Day], fall: _Fall, bucket: float | None) -> bool:
    """Whether the days since ``fall``, and those the register had stood still
    before it, can have drawn ``water``: no more than they can add to what is
    on record for them, and no less than that, as a counter that started
    again since has drawn more than it shows."""
    since = days[fall.admitted :]
    after = [day.m3 for day in since if day.m3 > 0.0 and day.start != fall.bucket]
    # The day it fell holds what it drew until then, and the low reading.
    until = sum(day.m3 for day in since if day.start == fall.bucket) - fall.low
    silent = max(0.0, _days_between(fall.moved, bucket) - len(after))
    least = max(0.0, until) + sum(after)
    most = least + _DAYS_WATER_M3 + silent * _AWAY_M3_PER_DAY
    return least - _SUM_NOISE_M3 <= water <= most


def _took_back_a_spike(
    days: list[_Day], register: float | None, bucket: float | None, near_0: bool
) -> int | None:
    """Cap the admitted day ``register`` shows was a misread, if it shows one,
    and say which.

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
    register, and their water is in the climb the misread day keeps. Below
    them all it is a dip or a swap.

    A counter that starts again from 0 comes back between the days of the
    run before as well, and those hold water that was drawn. So going back
    over days, _MISREAD_DAYS of them at most, or a register ``near_0``,
    takes a jump that stands out from a day's water and from all the days
    it would take out.
    """
    if register is None:
        return None
    for index in range(len(days) - 1, -1, -1):
        day, later = days[index], days[index + 1 :]
        if day.span is None:
            return None
        if later and (
            day.start is None
            or bucket is None
            or bucket - day.start > _MISREAD_DAYS * _SECONDS_PER_DAY + _DST_S
        ):
            return None
        before, high = day.span
        if register >= high:
            return None
        if register < before - _SUM_NOISE_M3:
            continue
        climb = register - before
        if later or near_0:
            on_top = sum(other.m3 for other in later)
            if day.m3 - climb <= _DAYS_WATER_M3 or day.m3 <= _DAYS_WATER_M3 + on_top:
                return None
        day.m3, day.span = min(day.m3, climb), (before, register)
        for other in later:
            other.m3, other.span = 0.0, (register, register)
        return index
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
    """Whether ``row``'s change is really the meter's cumulative total.

    True when the recorder had no earlier sum to subtract, which it
    reports by leaving ``change`` equal to ``sum``.
    """
    change = row.get("change")
    total = row.get("sum")
    if change is None or total is None:
        return False
    return bool(total) and abs(float(change) - float(total)) < 1e-9
