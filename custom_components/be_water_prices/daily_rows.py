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
from datetime import date, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .ytd_fold import (
    _AWAY_M3_PER_DAY,
    _IMPLAUSIBLE_JUMP_M3,
    _RECORDER_LAG_M3,
    _SECONDS_PER_DAY,
)

_LOGGER = logging.getLogger(__name__)


# A ``change`` is one float sum less another, so it can come out a float step
# off, 2**-40 m3 on a sum near 5000: a bucket that stood still after adjusted
# statistics, or one that added the whole register. A thousandth of a litre is
# far below any meter's step and far above that noise.
_SUM_NOISE_M3 = 1e-6


# How many days back a register that falls may show a misread began. A digit
# misread or mistyped is put right within days; further back, a register that
# has been replaced starts to pass for one that has come back.
_MISREAD_DAYS = 7
# Midnights are an hour further apart, or nearer, across a clock change.
_DST_S = 3600.0


def _admitted_changes(
    rows: list[Any], entity_id: str, start: date, end: date, *, level: int
) -> tuple[list[tuple[float | None, float]], int, float]:
    """The daily changes in ``rows`` over ``[start, end]`` that read as water.

    Returns each admitted change with the start of the bucket it was
    booked in, how many buckets a guard refused, and how much was taken
    back out of buckets a later register showed to be misreads. A bucket
    refused for claiming more than its days could hold is logged at
    ``level``.
    """
    # The first-bucket trim below is not a refusal: it is a boundary
    # artefact, not evidence about the year. A year every guard rejects
    # sums to the same 0.0 as a year that used no water, and the
    # caller may anchor an empty year at zero but not an unreadable one: a
    # cumulative meter that republishes 0 on a nightly reconnect and is
    # still at 0 when each day closes leaves every bucket carrying the
    # whole register with no climb to measure it by, all of them dropped,
    # and the year restarted at zero with the water already used lost
    # until January.
    admitted: list[tuple[float | None, float]] = []
    refused = 0
    taken_back = 0.0
    # The register at the end of the bucket before, which the bucket
    # after a dip climbs from. Unknown before the first row: the window
    # holds nothing earlier.
    register: float | None = None
    # A register drop waiting for the bucket after it, see below.
    pending_drop = 0.0
    # The registers either side of each admitted bucket, so a fall that
    # comes after it can show it was a misread. None where they do not
    # measure its water.
    around: list[tuple[float, float] | None] = []
    # Where the register stood before a day that ended on a low reading,
    # for the bucket right after it.
    fell_from: float | None = None
    # Asking for a day period makes Home Assistant re-align the end of the
    # window to the following local midnight, and the end handed over is
    # already midnight, so the query comes back one day longer than it was
    # asked for. _recorder_full_year_m3 drops the overshoot by bucket and
    # this did not: a clock that ran ahead before NTP corrected it leaves a
    # bucket dated tomorrow, and on 31 December tomorrow is next year.
    # Measured as the next local midnight rather than a fixed 86400, or the
    # 23-hour day the clocks go forward on would fall short of the cut.
    after_end = dt_util.start_of_local_day(end + timedelta(days=1)).timestamp()
    # The day before the window, so the first bucket in it counts as
    # following on rather than as arriving out of nowhere. Days with no
    # bucket of their own sit between this and the next one, and their
    # water is in whichever bucket comes next.
    previous = dt_util.start_of_local_day(start).timestamp() - _SECONDS_PER_DAY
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
        gap_days = 0.0
        if bucket is not None:
            gap_days = max(0.0, (bucket - previous) / _SECONDS_PER_DAY - 1.0)
            previous = bucket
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
                "%s has no bucket before %s; dropping the first day rather than"
                " billing the meter's running total into the year",
                entity_id,
                start,
            )
            # Not counted as a refusal: a meter whose statistics start today
            # has no bucket but this one, and its year anchors at zero.
            continue
        if delta < 0:
            # A register that went backwards is not consumption, and
            # subtracting it from the rest of the year would erase months
            # of water that was really used. It is held against the bucket
            # that follows it instead: a dip that recovers the next day (a
            # `total` meter rebooting across midnight) nets to the water
            # actually used, while a genuine swap or a lost run-up leaves
            # the pair negative and is dropped whole. A fall that takes
            # back the last admitted bucket has already been settled
            # against it, and holding it as well would cost the next day.
            refused += 1
            taken = _took_back_a_spike(admitted, around, register, bucket)
            if taken is None:
                pending_drop += float(delta)
            else:
                taken_back += taken
            continue
        if pending_drop < 0.0:
            netted = float(delta) + pending_drop
            pending_drop = 0.0
            if netted <= 0.0:
                _LOGGER.debug("%s: dropping a register drop and its follow-up bucket", entity_id)
                refused += 1
                continue
            if _exceeds_a_day(netted, entity_id, "netted", gap_days, level=level):
                refused += 1
                continue
            admitted.append((bucket, netted))
            # Its water is measured across the drop, not from the
            # register before it, so there is no spike to read off it.
            around.append(None)
            continue
        came_from, fell_from = fell_from, None
        if (
            came_from is not None
            and register is not None
            and register >= came_from
            and max(float(delta) - (register - came_from), before or 0.0) > _RECORDER_LAG_M3
        ):
            # Back from a low reading the day before ended on. What Home
            # Assistant adds is the whole way up from that reading, and the
            # water of both days is the climb since the register last stood
            # right, so nothing is left counted on the day before. A
            # counter that restarts from 0 ends a day low and passes where
            # it stood before as well, but by drawing it, so neither the
            # low reading nor the way up is more than a day's water.
            climb = register - came_from
            if _exceeds_a_day(climb, entity_id, "recovered", gap_days, level=level):
                refused += 1
                continue
            if admitted and admitted[-1][0] == rows[index - 1].get("start"):
                admitted[-1] = (admitted[-1][0], 0.0)
            admitted.append((bucket, climb))
            around.append((came_from, register))
            continue
        if before is not None and register is not None and register < before:
            fell_from = before
        if _change_exceeds_the_register(row):
            # A register cannot consume more than it reads. Home Assistant
            # treats a numeric dip on a total_increasing meter as a reset
            # and then adds the whole recovered reading to the sum, so a
            # meter that briefly reported 0 leaves a day whose change is
            # its entire register. Billed into the year that became the
            # high-water mark and pinned both sensors until January.
            #
            # The day still drew water, and the register's climb from the
            # end of the bucket before is that water. Dropping the bucket
            # whole lost it for good, and every later answer stayed short
            # by it while still climbing, which is exactly what a whole
            # history looks like to the fold. A previous register of 0 is
            # the dip itself rather than a reading to climb from, and one
            # above this bucket's is a different register, so either way
            # the day is refused. So is one whose register shows the last
            # admitted bucket was a spike, which is taken back out of that
            # bucket instead. One below 0 is imported history joining the
            # live register, see _change_exceeds_the_register, and climbs
            # like any other.
            #
            # A change of a day's water at most is no register. A counter
            # that starts again from 0 shows it, with what it drew before
            # that added by Home Assistant, and all of it was drawn.
            taken = _took_back_a_spike(admitted, around, register, bucket)
            if taken is not None:
                taken_back += taken
                refused += 1
                fell_from = None
                continue
            if delta <= _RECORDER_LAG_M3 and (before is None or before >= 0.0):
                admitted.append((bucket, float(delta)))
                around.append(None)
                continue
            if register is not None and before is not None and before != 0.0 and before <= register:
                climb = register - before
                if _exceeds_a_day(climb, entity_id, "recovered", gap_days, level=level):
                    refused += 1
                    continue
                admitted.append((bucket, climb))
                around.append((before, register))
                continue
            _LOGGER.debug(
                "%s: dropping a bucket whose change %s exceeds the register %s",
                entity_id,
                delta,
                row.get("state"),
            )
            refused += 1
            continue
        if _exceeds_a_day(float(delta), entity_id, "single", gap_days, level=level):
            refused += 1
            continue
        admitted.append((bucket, float(delta)))
        if register is None:
            around.append(None)
        else:
            # The first bucket has none before it to start from, and its own
            # change says where the register stood, to a float step.
            around.append((register - float(delta) if before is None else before, register))
    return admitted, refused, taken_back


def _took_back_a_spike(
    admitted: list[tuple[float | None, float]],
    around: list[tuple[float, float] | None],
    register: float | None,
    bucket: float | None,
) -> float | None:
    """Cap the admitted bucket ``register`` shows was a misread.

    Returns how much the cap took out, or ``None`` when the register says
    nothing about the buckets before it.

    ``around`` holds, for each admitted bucket, the registers at the end of
    the bucket before it and at its own end. A meter that misreads high
    before midnight and is corrected after it leaves the spike in an
    admitted bucket and the correction in a later one, either as a negative
    change or, past a tenth of the register, as a reset that is refused.
    Netting only went forward, so the spike stayed in the year and in the
    rolling year.

    A register that comes back between the two shows the high one was the
    outlier, and the bucket keeps only the climb to where it came back. One
    that comes back below where the bucket began goes on to the bucket
    before, since a misread can stand for days before anyone corrects it:
    the days on top of it began and ended on the wrong register, and their
    water is in the climb the misread day keeps. Going back like that is
    for a jump larger than all the days it would take out, and for
    _MISREAD_DAYS at most: a counter that restarts from 0 every few days
    comes back between the days of the run before as well, and those hold
    water that was drawn. Below them all it is a dip or a swap.
    """
    if register is None:
        return None
    last = len(admitted) - 1
    for index in range(last, -1, -1):
        span = around[index]
        start, m3 = admitted[index]
        if span is None:
            return None
        if index < last and (
            start is None
            or bucket is None
            or bucket - start > _MISREAD_DAYS * _SECONDS_PER_DAY + _DST_S
        ):
            return None
        before, high = span
        if register >= high:
            return None
        if register < before - _SUM_NOISE_M3:
            continue
        if index < last:
            on_top = sum(water for _, water in admitted[index + 1 :])
            if m3 - (register - before) <= _RECORDER_LAG_M3 or m3 <= _RECORDER_LAG_M3 + on_top:
                return None
        taken = 0.0
        for later in range(index, len(admitted)):
            day, m3 = admitted[later]
            kept = min(m3, register - before) if later == index else 0.0
            taken += m3 - kept
            admitted[later] = (day, kept)
            around[later] = (before if later == index else register, register)
        return taken
    return None


def _exceeds_a_day(
    change: float, entity_id: str, kind: str, gap_days: float = 0.0, *, level: int
) -> bool:
    """Whether a bucket claims more water than the days behind it can hold.

    The live path holds a single report that climbs more than
    ``_MAX_STEP_M3``, plus whatever the meter's absence could have added,
    until the next reading agrees with it. A row of statistics has none.

    Two shapes reach here that :func:`_change_exceeds_the_register` cannot
    see, because it compares a day against its own register rather than
    against a day. A counter re-based onto the real meter reading leaves a
    bucket whose change is the whole re-base but whose register is larger
    still, so the shape test passes it. And a reset bucket that follows a
    negative day is netted rather than checked, so one glitch day carried
    4050 m3 into a year that had used half of one.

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
