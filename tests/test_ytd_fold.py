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

"""Unit tests for the year-to-date fold.

The rule that decides what the YTD sensors publish lives in one pure
function, so every branch is exercised here directly rather than through
a Home Assistant tick. Each test names the physical situation it stands
for; the coordinator tests then check that the two callers hand the fold
the right evidence.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from custom_components.be_water_prices.coordinator_store import _migrate_cycle_to_v2
from custom_components.be_water_prices.ytd_fold import _fold, _YtdCycle, _YtdFold

_METER = "sensor.water_meter"
_OTHER = "sensor.other_meter"
_YEAR = 2026


def _bill(m3: float) -> float | None:
    """A stand-in tariff: a fee plus a linear rate, so costs are checkable."""
    return round(40.0 + 2.0 * m3, 2)


# What the household fingerprints to. Rounds that mean to keep a floor
# pass the same one the cycle carries; a round where the household itself
# changed passes a different one.
_BASIS = "stand-in"

# The wall clock every round is folded at, so a test says how long the
# meter was out of sight by stamping the cycle that far back.
_NOW_TS = 1_791_536_000.0
_DAY_S = 86400.0

# When the days of a recorder answer begin that has the whole year behind it.
_JAN_1 = 1_767_222_000.0


def _round(
    cycle: _YtdCycle,
    *,
    reading: float | None = None,
    recorder_m3: float | None = None,
    recorder_taken_back: float = 0.0,
    recorder_since: float | None = _JAN_1,
    recorder_has_statistic: bool = True,
    recorder_ok: bool | None = True,
    hold_m3: float | None = None,
    hold_run: int = 0,
    hold_span_s: float = 0.0,
    run_m3: float | None = None,
    elapsed_s: float = 86400.0,
    now_ts: float = _NOW_TS,
    high_m3: float | None = None,
    now_year: int = _YEAR,
    meter: str = _METER,
    basis: str = _BASIS,
    cost_of: Callable[[float], float | None] = _bill,
) -> _YtdFold:
    return _fold(
        cycle,
        now_year=now_year,
        meter=meter,
        reading=reading,
        recorder_m3=recorder_m3,
        recorder_taken_back=recorder_taken_back,
        recorder_since=recorder_since,
        recorder_has_statistic=recorder_has_statistic,
        recorder_ok=recorder_ok,
        hold_m3=hold_m3,
        hold_run=hold_run,
        hold_span_s=hold_span_s,
        run_m3=run_m3,
        elapsed_s=elapsed_s,
        now_ts=now_ts,
        high_m3=high_m3,
        basis=basis,
        cost_of=cost_of,
    )


def _anchored(
    m3: float,
    offset_m3: float,
    cost: float | None = None,
    recorder_hwm: float | None = None,
    recorder_since: float | None = None,
    away_s: float = 0.0,
    started_at: float | None = None,
) -> _YtdCycle:
    """A cycle tracking the live meter: a figure and the frame behind it.

    ``away_s`` is how long ago the meter was last seen, which is what the
    step bound is scaled by. ``started_at`` is when a restart of the year
    began the figure, None for 1 January, which is also when its days begin
    unless ``recorder_since`` says otherwise.
    """
    return _YtdCycle(
        meter=_METER,
        year=_YEAR,
        m3=m3,
        cost=cost,
        offset_m3=offset_m3,
        basis=_BASIS,
        recorder_hwm=recorder_hwm,
        recorder_since=recorder_since or started_at or _JAN_1,
        seen_at=_NOW_TS - away_s,
        started_at=started_at,
    )


def _served(
    m3: float,
    cost: float | None = None,
    recorder_hwm: float | None = None,
    recorder_since: float | None = None,
) -> _YtdCycle:
    """A cycle fed by the recorder alone: a figure, but no frame."""
    return _YtdCycle(
        meter=_METER,
        year=_YEAR,
        m3=m3,
        cost=cost,
        basis=_BASIS,
        recorder_hwm=recorder_hwm,
        recorder_since=recorder_since,
    )


def test_a_first_reading_is_framed_by_the_recorder_figure() -> None:
    """The year's consumption places the meter's Jan 1 reading."""
    out = _round(_YtdCycle(), reading=100.0, recorder_m3=20.0)

    assert out.m3 == 20.0
    assert out.cost == _bill(20.0)
    assert out.cycle == _anchored(
        20.0, 80.0, cost=_bill(20.0), recorder_hwm=20.0, recorder_since=_JAN_1
    )


def test_an_empty_recorder_year_starts_the_cycle_at_zero() -> None:
    """A year the recorder says is genuinely empty begins at this reading."""
    out = _round(_YtdCycle(), reading=100.0, recorder_m3=0.0)

    assert out.m3 == 0.0
    assert out.cycle.offset_m3 == 100.0


def test_nothing_at_all_publishes_nothing() -> None:
    """No frame, no figure, no recorder answer: the sensors stay unknown."""
    out = _round(_YtdCycle())

    assert out.m3 is None
    assert out.cost is None
    assert out.cycle == _YtdCycle(meter=_METER)


def test_a_framed_reading_extends_the_year() -> None:
    out = _round(_anchored(20.0, 80.0), reading=101.5)

    assert out.m3 == 21.5
    assert out.cycle == _anchored(21.5, 80.0, cost=_bill(21.5))


def test_a_reading_below_the_mark_republishes_the_mark() -> None:
    """A glitch down, or a down-rounded cumulative reading."""
    out = _round(_anchored(25.0, 80.0), reading=104.0)

    assert out.m3 == 25.0
    assert out.cycle.offset_m3 == 80.0


def test_a_dip_after_a_restart_does_not_rebuild_the_frame() -> None:
    """A restart leaves no high-water mark, so a low reading proves nothing.

    Rebuilding the frame on it drops the frame beneath the meter and
    every later reading is over-reported for the rest of the year.
    """
    out = _round(_anchored(25.0, 80.0), reading=100.0, recorder_m3=25.0, high_m3=None)

    assert out.m3 == 25.0
    assert out.cycle.offset_m3 == 80.0


def test_a_dip_with_a_mark_behind_it_still_rebuilds_the_frame() -> None:
    """The correction is only deferred, not lost: one round later it fires."""
    out = _round(_anchored(25.0, 80.0), reading=100.0, recorder_m3=25.0, high_m3=100.0)

    assert out.m3 == 25.0
    assert out.cycle.offset_m3 == 75.0


def test_a_missing_reading_lapses_a_held_jump() -> None:
    """The hold only means anything against the reading right after it."""
    out = _round(_anchored(25.0, 80.0), reading=None, hold_m3=400.0)

    assert out.hold_m3 is None


def test_a_reading_under_the_bar_lapses_a_held_jump() -> None:
    """A dip says nothing about a spike held above it, so the hold goes.

    Left standing, the hold would wave through whatever spike arrived
    next, however much later and however unrelated.
    """
    out = _round(_anchored(25.0, 80.0), reading=3.0, hold_m3=400.0)

    assert out.hold_m3 is None
    assert out.hold_run == 1


def test_a_burst_of_low_readings_is_not_a_swap() -> None:
    """Three readings inside a second are a glitch, not a replacement.

    The live path folds on every state event, so a meter that drops out
    and reconnects can produce a whole confirmation run in no time at
    all. A real replacement keeps reading low for far longer.
    """
    out = _round(
        _anchored(25.0, 80.0), reading=3.0, hold_run=2, run_m3=3.0, hold_span_s=0.4, elapsed_s=0.3
    )

    assert out.cycle.offset_m3 == 80.0
    assert out.m3 == 25.0
    assert out.hold_run == 3


def test_a_run_that_lasts_is_still_a_swap() -> None:
    """Spread over hours, the same three readings do re-anchor the year."""
    out = _round(
        _anchored(25.0, 80.0),
        reading=3.0,
        hold_run=2,
        run_m3=3.0,
        hold_span_s=3600.0,
        elapsed_s=3600.0,
    )

    assert out.cycle.offset_m3 == 3.0
    assert out.m3 == 0.0


def test_readings_that_disagree_do_not_confirm_a_replacement() -> None:
    """A run is readings that stand together, not merely readings under the bar.

    A replaced register climbs from where the last reading left it. Two
    honest readings at the meter's position with one dropout between them
    used to count as three, and the frame was rebuilt on whichever came
    last: a dropout at the end put the frame far below the meter, and the
    year over-reported by the whole register from then on.
    """
    out = _round(_anchored(3.978, 1967.457), reading=3.009, hold_run=2, run_m3=1520.514)

    assert out.cycle.offset_m3 == 1967.457
    assert out.m3 == 3.978
    assert out.hold_run == 1
    assert out.run_m3 == 3.009


def test_a_new_run_is_anchored_on_its_own_first_reading() -> None:
    """A run that has ended leaves its value behind, and it must not anchor
    the next one. The reading that starts a run is what the run stands at,
    or a stale value from an earlier one decides which readings may join it.
    """
    out = _round(_anchored(25.0, 80.0), reading=30.0, hold_run=0, run_m3=60.0)

    assert out.hold_run == 1
    assert out.run_m3 == 30.0


def test_a_new_run_does_not_inherit_the_persistence_of_the_last() -> None:
    """The span says how long this run has lasted, so it starts again with it.

    Carried over, ten minutes a previous run had earned would be waiting
    for the next dropout, and two readings that have nothing to do with
    each other would re-anchor the year between them.
    """
    out = _round(_anchored(5.0, 1500.0), reading=3.0, hold_run=2, run_m3=1400.0, hold_span_s=3600.0)

    assert out.hold_run == 1
    assert out.hold_span_s == 0.0
    assert out.cycle.offset_m3 == 1500.0
    assert out.m3 == 5.0


def test_the_quiet_before_a_run_does_not_count_as_persistence() -> None:
    """An hour of silence, then three low readings inside a second: a glitch.

    The span measures how long the run has lasted, so the gap before its
    first reading is not evidence. Counting it made any burst after an
    ordinary reporting interval look like a replacement.
    """
    first = _round(_anchored(25.0, 80.0), reading=10.0, elapsed_s=3600.0)
    assert first.hold_run == 1
    assert first.hold_span_s == 0.0
    second = _round(
        first.cycle,
        reading=11.0,
        hold_run=first.hold_run,
        hold_span_s=first.hold_span_s,
        elapsed_s=0.2,
    )
    third = _round(
        second.cycle,
        reading=12.0,
        hold_run=second.hold_run,
        hold_span_s=second.hold_span_s,
        elapsed_s=0.2,
    )

    assert third.cycle.offset_m3 == 80.0
    assert third.m3 == 25.0


def test_a_confirmed_swap_takes_the_mark_with_it() -> None:
    """The old meter's high-water mark must not outlive the old meter.

    A new meter starts far below the one it replaced, so a mark left
    behind sits above every reading it will ever produce and the frame
    can never be corrected again this year.
    """
    out = _round(_anchored(25.0, 80.0), reading=3.0, hold_run=2, run_m3=3.0, high_m3=105.0)

    assert out.cycle.offset_m3 == 3.0
    assert out.high_m3 == 3.0


def test_an_implausible_jump_is_held_for_one_reading() -> None:
    """A garbage spike must not become the year's mark."""
    out = _round(_anchored(25.0, 80.0), reading=400.0)

    assert out.m3 == 25.0
    assert out.hold_m3 == 400.0
    assert out.cycle.m3 == 25.0


def test_a_repeated_jump_is_put_to_the_recorder_rather_than_billed() -> None:
    """Two readings agreeing say where the meter is, not what the year used.

    A counter re-based onto the physical register repeats itself just as
    a genuine catch-up does, and the live path carries no recorder answer
    to tell them apart. Taking it billed 1012.85 m3 where 12.8 was owed,
    and the mark only climbs, so it stood until January.
    """
    out = _round(_anchored(25.0, 80.0), reading=401.0, hold_m3=400.0)

    assert out.m3 == 25.0
    assert out.hold_m3 is None
    assert out.arbitrate is True


def test_a_repeated_jump_the_recorder_corroborates_is_billed() -> None:
    """The deferral is not a refusal: the tick that can decide, decides."""
    out = _round(_anchored(25.0, 80.0), reading=401.0, hold_m3=400.0, recorder_m3=321.0)

    assert out.m3 == 321.0
    assert out.arbitrate is False


def test_a_reading_that_refutes_the_hold_faces_the_jump_test_itself() -> None:
    """A hold is not a licence for whatever arrives next.

    Releasing on any second reading meant one spike opened the door for
    the next, whatever it was, and that one went into the year's mark
    untested. A reading well below the held value refutes it rather
    than confirming it, so it has to stand on its own.
    """
    out = _round(_anchored(25.0, 80.0), reading=250.0, hold_m3=400.0)

    assert out.m3 == 25.0
    assert out.hold_m3 == 250.0


def test_a_reading_above_the_hold_still_releases_it() -> None:
    """The hold is answered either way; what follows depends on the evidence.

    A reading above the held value confirms where the meter is, so the
    hold lapses. Without a recorder answer the step it implies is still
    too large to bill on two readings alone.
    """
    out = _round(_anchored(25.0, 80.0), reading=900.0, hold_m3=400.0)

    assert out.hold_m3 is None
    assert out.m3 == 25.0
    assert out.arbitrate is True


def test_a_normal_reading_releases_a_held_jump() -> None:
    out = _round(_anchored(25.0, 80.0), reading=106.0, hold_m3=400.0)

    assert out.m3 == 26.0
    assert out.hold_m3 is None


def test_a_single_reading_below_the_frame_is_held() -> None:
    """A rebooting meter reporting 0 is a glitch, not a swap."""
    out = _round(_anchored(25.0, 80.0), reading=50.0)

    assert out.m3 == 25.0
    assert out.hold_run == 1
    assert out.cycle.offset_m3 == 80.0


def test_a_reading_back_above_the_frame_clears_the_swap_run() -> None:
    out = _round(_anchored(25.0, 80.0), reading=106.0, hold_run=2)

    assert out.m3 == 26.0
    assert out.hold_run == 0


def test_a_sustained_run_below_the_frame_is_a_meter_swap() -> None:
    """The new meter climbs from ~0, so the year restarts on it."""
    out = _round(_anchored(25.0, 80.0, cost=500.0), reading=12.0, hold_run=2, run_m3=12.0)

    assert out.m3 == 0.0
    # The cost floor restarts with the cycle, or the new meter's first
    # month would be billed at the old meter's peak.
    assert out.cost == _bill(0.0)
    # Stamped with the moment of the swap, which is where the YTD sensors
    # move their last reset to.
    assert out.cycle == _anchored(0.0, 12.0, cost=_bill(0.0), started_at=_NOW_TS)
    assert out.hold_run == 0


def test_a_swap_ignores_a_recorder_total_spanning_the_old_meter() -> None:
    """Kept in the record it passed for the year's answer, and after a restart
    nothing asked for the water of the old meter any more."""
    out = _round(_anchored(25.0, 80.0), reading=12.0, hold_run=2, run_m3=12.0, recorder_m3=30.0)

    assert out.m3 == 0.0
    assert out.cycle.offset_m3 == 12.0
    assert out.cycle.recorder_hwm is None


def test_the_tick_after_a_swap_puts_the_new_register_under_the_recorder() -> None:
    """Home Assistant's statistics run straight through a replacement.

    So the tick after a swap publishes the year with the old meter's water
    in it, and the new register reads far below that. The frame used to
    stay on the swap reading, every live reading after it was lost under
    the recorder's figure, and the year moved only once a day.
    """
    swap = _round(_anchored(60.0, 940.0), reading=1.2, hold_run=2, run_m3=1.1, high_m3=1000.0)
    assert swap.swapped is True
    assert swap.m3 == 0.0

    tick = _round(swap.cycle, reading=1.2, recorder_m3=60.3, high_m3=swap.high_m3)
    assert tick.m3 == 60.3
    assert tick.cycle.offset_m3 == pytest.approx(1.2 - 60.3)

    live = _round(tick.cycle, reading=5.0, high_m3=tick.high_m3)
    assert live.m3 == pytest.approx(64.1)


def test_a_dip_on_the_tick_after_a_swap_leaves_the_frame_alone() -> None:
    """Only a meter at its highest may pull the frame below zero.

    A reading under one the new register has already shown is a dip, and
    rebuilding on it would count the water between the two again.
    """
    cycle = _anchored(3.8, 1.2, started_at=_NOW_TS - _DAY_S)
    out = _round(cycle, reading=3.0, recorder_m3=60.3, high_m3=5.0)

    assert out.m3 == 60.3
    assert out.cycle.offset_m3 == 1.2


def test_a_register_holding_less_than_the_year_keeps_its_frame() -> None:
    """With no swap behind it, a register below the year cannot have seen
    all of the year's water, so the recorder's figure is published but the
    frame is not rebuilt beneath it.
    """
    out = _round(_anchored(5.0, 2.0), reading=6.0, recorder_m3=30.0, high_m3=6.0)

    assert out.m3 == 30.0
    assert out.cycle.offset_m3 == 2.0


def test_a_run_below_a_frame_built_too_high_rebuilds_the_frame() -> None:
    """A spike can frame the year far above the meter, and every honest
    reading then falls under a bar it can never reach. The meter still shows
    more water than the year has used, so nothing has been replaced: the
    frame is what is wrong, and it is rebuilt under the reading rather than
    the year being started over.
    """
    out = _round(_anchored(5.0, 1500.0), reading=1400.0, hold_run=2, run_m3=1400.0)

    assert out.m3 == 5.0
    assert out.cycle.offset_m3 == 1395.0
    assert out.hold_run == 0
    assert out.high_m3 == 1400.0


def test_a_rebuilt_frame_measures_the_next_reading() -> None:
    """The point of rebuilding is that the live path starts working again."""
    out = _round(_anchored(5.0, 1500.0), reading=1400.0, hold_run=2, run_m3=1400.0)
    later = _round(out.cycle, reading=1407.0, high_m3=out.high_m3)

    assert later.m3 == 12.0


def test_a_rebuilt_frame_keeps_the_recorder_figure_and_the_cost_floor() -> None:
    """Nothing about the year itself changed, so neither may be discarded.

    A replacement drops both, because the year restarts on the new meter. A
    frame that was merely too high is a correction to the frame alone, and
    the bill has to stay where the year had already taken it.
    """
    out = _round(
        _anchored(5.0, 1500.0, cost=500.0),
        reading=1400.0,
        hold_run=2,
        run_m3=1400.0,
        recorder_m3=8.0,
    )

    assert out.m3 == 8.0
    assert out.cycle.offset_m3 == 1392.0
    assert out.cost == 500.0
    assert out.cycle.cost == 500.0


def test_the_years_consumption_tells_a_new_register_from_a_high_frame() -> None:
    """Both readings sit far below the same too-high frame, and only one of
    them could have measured the water the year has already used. That is
    what separates a replaced meter from a frame that needs correcting.
    """
    replaced = _round(_anchored(20.0, 1500.0), reading=19.0, hold_run=2, run_m3=19.0)
    corrected = _round(_anchored(20.0, 1500.0), reading=21.0, hold_run=2, run_m3=21.0)

    assert replaced.m3 == 0.0
    assert replaced.cycle.offset_m3 == 19.0
    assert corrected.m3 == 20.0
    assert corrected.cycle.offset_m3 == 1.0


def test_a_meter_reading_exactly_the_years_consumption_was_framed_at_zero() -> None:
    """The boundary belongs to the frame, not to a replacement.

    A meter showing precisely the water the year has used is one that has
    been measuring since January from an empty register. A meter replaced
    part way through the year cannot show that: the year would hold what
    the old one measured on top of it.
    """
    out = _round(_anchored(20.0, 1500.0), reading=20.0, hold_run=2, run_m3=20.0)

    assert out.m3 == 20.0
    assert out.cycle.offset_m3 == 0.0


def test_a_recorder_figure_above_the_mark_is_published() -> None:
    """The meter is down and the recorder knows more than the mark does.

    The figure is published, but the frame is left alone. A recorder figure
    above the year's own figure only says the figure is behind, which is
    the ordinary state whenever a reading was held or missed; it is not
    evidence that the frame is wrong. See the two tests below for what
    treating it as such costs.
    """
    out = _round(_anchored(5.0, 100.0), recorder_m3=30.0)

    assert out.m3 == 30.0
    assert out.cycle.m3 == 30.0
    assert out.cycle.offset_m3 == 100.0


def test_a_confirmed_jump_the_recorder_contradicts_rebuilds_the_frame() -> None:
    """Two readings agreeing place the meter, never the frame behind it.

    Once the frame has been re-anchored onto a reading the meter never
    really showed, the meter's return reads as a jump and the reading after
    it confirms the meter really is up there. What that cannot confirm is
    that the year used the difference, and the recorder says it did not, so
    the frame is rebuilt on what the year knows instead of billing it.
    """
    out = _round(_anchored(7.0, 3.0), reading=1523.0, recorder_m3=8.0, hold_m3=1520.0)

    assert out.m3 == 8.0
    assert out.cycle.offset_m3 == 1515.0
    # The new frame agrees with an answer that may still hold a misread whose
    # correction is not compiled yet.
    assert out.arbitrate


def test_a_confirmed_catch_up_the_recorder_backs_is_still_billed() -> None:
    """A meter that really did advance during an outage is not refused.

    The recorder saw the same catch-up, so the frame and the year agree and
    the jump is the water it says it is. Refusing this would be the cure
    doing more harm than the disease.
    """
    out = _round(_anchored(20.0, 80.0), reading=250.0, recorder_m3=170.0, hold_m3=249.0)

    assert out.m3 == 170.0
    assert out.cycle.offset_m3 == 80.0


def test_the_live_meter_running_ahead_of_the_recorder_keeps_the_frame() -> None:
    """The recorder's daily total trails the live reading by the day in
    progress. That gap is ordinary, not a frame sitting under the meter,
    and a rule without room for it would rebuild the frame every round.
    """
    out = _round(_anchored(20.0, 80.0), reading=125.0, recorder_m3=44.0, hold_m3=124.0)

    assert out.m3 == 45.0
    assert out.cycle.offset_m3 == 80.0


def test_a_lagging_recorder_does_not_unseat_a_frame_the_mark_agrees_with() -> None:
    """What the year knows is its own figure, not only the latest answer.

    A recorder that has fallen behind the mark it once produced must not
    pull the frame down to itself: the mark is evidence too, and it is the
    higher of the two.
    """
    year = _anchored(150.0, 80.0, recorder_since=_JAN_1)
    out = _round(year, reading=225.0, recorder_m3=20.0, recorder_since=None, hold_m3=224.0)

    assert out.m3 == 150.0
    assert out.cycle.offset_m3 == 80.0


def test_a_confirmed_jump_nothing_can_weigh_waits_instead_of_standing() -> None:
    """A recorder answer is what makes the frame decidable, and this round
    has none, so the year holds and the next tick is asked to bring one.
    Taken as it used to be, this round billed 1520 m3 on two readings.
    """
    out = _round(_anchored(7.0, 3.0), reading=1523.0, hold_m3=1520.0)

    assert out.m3 == 7.0
    assert out.cycle.offset_m3 == 3.0
    assert out.arbitrate is True


def _replay(
    cycle: _YtdCycle, rounds: list[tuple[float | None, float | None]]
) -> list[float | None]:
    """Feed each fold's own result back in, as both callers do."""
    published: list[float | None] = []
    hold_m3: float | None = None
    hold_run = 0
    run_m3: float | None = None
    for reading, recorder_m3 in rounds:
        out = _round(
            cycle,
            reading=reading,
            recorder_m3=recorder_m3,
            hold_m3=hold_m3,
            hold_run=hold_run,
            run_m3=run_m3,
        )
        cycle, hold_m3, hold_run = out.cycle, out.hold_m3, out.hold_run
        run_m3 = out.run_m3
        published.append(out.m3)
    return published


def test_a_recorder_figure_a_hair_above_the_year_keeps_the_frame() -> None:
    """The recorder and the frame compute the same water two ways.

    The recorder sums a year of daily deltas while the frame subtracts two
    readings, so the two disagree in the last bits over identical water. If
    that counted as evidence against the frame, the frame would be dropped
    on a routine tick and rebuilt around the recorder's figure, throwing
    away everything drawn while the meter was down.
    """
    summed = 0.0
    for _ in range(220):
        summed += 0.4
    assert summed > 88.0  # 88.00000000000017

    # The meter read 4000 on Jan 1 and 4088 before it dropped out; 30 m³ is
    # drawn during the outage, so it comes back at 4118.
    assert _replay(
        _anchored(88.0, 4000.0, cost=300.0),
        [(None, summed), (4118.0, None), (4119.0, None)],
    ) == [summed, 118.0, 119.0]


def test_a_garbled_low_reading_cannot_reframe_the_year() -> None:
    """A reading too low to belong to the year must not anchor it either.

    A meter coming back from the outage that made the tick query is exactly
    the one likely to emit a truncated register or a dropped digit. Such a
    reading is held as a glitch, and it must not become the frame by any
    route: the figure is monotonic, so anchoring on it would pin both
    sensors for the rest of the year.
    """
    # Jan 1 the meter read 4000; it now reads 4045 but reports 404.
    assert _replay(
        _anchored(40.0, 4000.0, cost=120.0),
        [(404.0, 45.0), (4046.0, None), (4047.0, None), (4048.0, None)],
    ) == [45.0, 46.0, 47.0, 48.0]


def test_a_reading_frames_a_year_that_has_a_figure_but_no_frame() -> None:
    out = _round(_served(30.0), reading=106.0)

    assert out.m3 == 30.0
    assert out.cycle.offset_m3 == 76.0
    assert _round(out.cycle, reading=107.0).m3 == 31.0


def test_a_recorder_figure_below_the_mark_does_not_walk_it_back() -> None:
    """The recorder's daily total trails the live meter after a dropout."""
    out = _round(_anchored(50.0, 80.0), recorder_m3=49.7)

    assert out.m3 == 50.0
    assert out.cycle.m3 == 50.0


def test_an_unreadable_recorder_keeps_serving_the_mark() -> None:
    out = _round(_anchored(50.0, 80.0), recorder_ok=False)

    assert out.m3 == 50.0


def test_a_reading_frames_the_year_from_a_recorder_served_figure() -> None:
    """The meter returns after a dropout; the year's 12 m3 must survive."""
    out = _round(_served(12.0), reading=4520.0)

    assert out.m3 == 12.0
    assert out.cycle.offset_m3 == 4508.0


def test_a_single_reading_below_a_served_figure_is_held() -> None:
    """A reading under the year's own consumption cannot date from January.

    With no frame the year's own figure is the bar, so such a reading gets
    the same treatment as one below a frame: held, and counted towards a
    swap rather than used to place the cycle start in the future.
    """
    out = _round(_served(70.0), reading=5.0)

    assert out.m3 == 70.0
    assert out.cycle.offset_m3 is None
    assert out.hold_run == 1


def test_a_sustained_run_below_a_served_figure_is_a_meter_swap() -> None:
    """A meter replaced while the year had no frame must not stall it.

    Nothing frames these readings, so without the swap run the year would
    sit at its served figure until the raw reading climbed past it, which
    for a counter that has just reset is the rest of the year.
    """
    cycle = _served(70.0, cost=_bill(70.0))
    hold_m3: float | None = None
    hold_run = 0
    run_m3: float | None = None
    published = []
    for reading in (5.0, 6.0, 7.0, 8.0):
        out = _round(cycle, reading=reading, hold_m3=hold_m3, hold_run=hold_run, run_m3=run_m3)
        cycle, hold_m3, hold_run = out.cycle, out.hold_m3, out.hold_run
        run_m3 = out.run_m3
        published.append(out.m3)

    assert published == [70.0, 70.0, 0.0, 1.0]
    assert cycle == _anchored(1.0, 7.0, cost=_bill(1.0), started_at=_NOW_TS)


def test_a_reading_back_above_a_served_figure_clears_the_run() -> None:
    out = _round(_served(70.0), reading=75.0, hold_run=2)

    assert out.m3 == 70.0
    assert out.cycle.offset_m3 == 5.0
    assert out.hold_run == 0


def test_a_rolled_over_cycle_starts_the_new_year_at_zero() -> None:
    last_year = _YtdCycle(meter=_METER, year=_YEAR - 1, m3=100.0, cost=999.0, offset_m3=4000.0)

    out = _round(last_year, reading=4105.0)

    assert out.m3 == 0.0
    # Last year's EUR 999 peak must not clamp the new year's opening bill.
    assert out.cost == _bill(0.0)
    assert out.cycle == _anchored(0.0, 4105.0, cost=_bill(0.0), recorder_since=_NOW_TS)


def test_a_rolled_over_cycle_defers_when_the_recorder_cannot_be_read() -> None:
    """A failed query is not an empty year, so the year is not restarted."""
    last_year = _YtdCycle(meter=_METER, year=_YEAR - 1, m3=0.0, offset_m3=4000.0)

    out = _round(last_year, reading=4520.0, recorder_m3=None, recorder_ok=False)

    assert out.m3 is None
    assert out.cost is None
    # The stamp is kept: it is what stops the next reading starting over.
    assert out.cycle == last_year


def test_a_rolled_over_cycle_publishes_the_new_year_recorder_figure() -> None:
    last_year = _YtdCycle(meter=_METER, year=_YEAR - 1, m3=100.0, cost=999.0, offset_m3=4000.0)

    out = _round(last_year, recorder_m3=2.0)

    assert out.m3 == 2.0
    assert out.cost == _bill(2.0)
    assert out.cycle == _served(2.0, cost=_bill(2.0), recorder_hwm=2.0, recorder_since=_JAN_1)


def test_a_repointed_meter_does_not_inherit_the_old_frame() -> None:
    """A stray reading from the new meter must not anchor on the old cycle."""
    out = _round(_anchored(20.0, 80.0, cost=500.0), meter=_OTHER, reading=5000.0)

    assert out.m3 is None
    # Nor does the live path decide when its year starts: it never asks
    # the recorder whether the new meter has one.
    assert out.cycle == _YtdCycle(meter=_OTHER)


def test_a_repointed_year_starts_where_the_recorder_says() -> None:
    """The record a repoint leaves has no year, and the round that gives
    it one says when its figure started.

    Picking a renamed meter again finds its statistics under the new id,
    so the recorder reports the same year since 1 January and the start
    stays there. Moving it to the repoint would have Home Assistant open
    a new cycle and add the whole year to the sum a second time.
    """
    repointed = _round(_anchored(39.9, 1000.0), meter=_OTHER, reading=1040.2)
    renamed = _round(
        repointed.cycle, meter=_OTHER, reading=1040.2, recorder_m3=40.2, now_ts=_NOW_TS + 60.0
    )

    assert renamed.m3 == 40.2
    assert renamed.cycle.started_at is None

    # A meter the recorder holds no statistics for starts its year empty,
    # from the round that found out.
    unknown = _round(
        repointed.cycle,
        meter=_OTHER,
        reading=1040.2,
        recorder_m3=0.0,
        recorder_has_statistic=False,
        now_ts=_NOW_TS + 60.0,
    )

    assert unknown.m3 == 0.0
    assert unknown.cycle.started_at == _NOW_TS + 60.0


def test_only_a_restart_moves_the_start_of_the_year() -> None:
    """A correction lowers a figure that still covers the year since
    1 January, so it must leave the start alone: the sensors would move
    their last reset with it, and Home Assistant would add the whole
    corrected year on top of the old one."""
    # The recorder takes back an admitted spike.
    spiked = _anchored(130.0, 1000.0, cost=_bill(130.0), recorder_hwm=40.0)
    assert _round(spiked, reading=1041.0, recorder_m3=41.0).cycle.started_at is None
    # A frame built too high is rebuilt under the meter.
    high = _anchored(5.0, 1500.0)
    assert _round(high, reading=1400.0, hold_run=2, run_m3=1400.0).cycle.started_at is None
    # The household changes, and the bill is rebuilt lower.
    floored = _anchored(20.0, 80.0, cost=500.0)
    assert _round(floored, reading=100.0, basis="social").cycle.started_at is None
    # And a swap's start stands for the rest of its year.
    swapped = _anchored(3.0, 12.0, started_at=_NOW_TS - _DAY_S)
    assert _round(swapped, reading=16.0).cycle.started_at == _NOW_TS - _DAY_S


def test_a_new_year_forgets_last_years_start() -> None:
    last_year = _YtdCycle(meter=_METER, year=_YEAR - 1, m3=40.0, offset_m3=10.0, started_at=1.0)

    out = _round(last_year, reading=4105.0)

    assert out.cycle.started_at is None


def test_a_register_replaced_earlier_in_the_year_is_framed_not_swapped() -> None:
    """Picking a renamed meter again, or setting up over one replaced in
    March, finds the recorder's year above anything the new register can
    show, since Home Assistant's sum runs through the replacement. A run
    of readings below it used to confirm a swap, publish 0 and restart the
    year, which Home Assistant's statistics then counted a second time."""
    tick = _round(_anchored(119.9, -100.0), meter=_OTHER, reading=20.0, recorder_m3=120.0)
    assert tick.m3 == 120.0
    out = tick
    for step in range(1, 4):
        out = _round(
            out.cycle,
            meter=_OTHER,
            reading=20.0 + step / 100,
            hold_run=out.hold_run,
            hold_span_s=out.hold_span_s,
            run_m3=out.run_m3,
            elapsed_s=300.0,
            high_m3=out.high_m3,
        )
        assert not out.swapped
        assert out.cycle.started_at is None
    # The tick's reading opened the run, so the third reading framed the
    # register under the year and the fourth carries it on.
    assert out.cycle.offset_m3 == pytest.approx(20.02 - 120.0)
    assert out.m3 == pytest.approx(120.01)

    climbing = _round(out.cycle, meter=_OTHER, reading=20.5, high_m3=out.high_m3)
    assert climbing.m3 == pytest.approx(20.5 - (20.02 - 120.0))


def test_a_frame_built_on_a_recorder_answer_asks_it_once_more() -> None:
    """The answer a repoint or a first setup frames on may still hold a
    misread whose correction is not compiled yet, and the frame reproduces
    it from then on, so nothing would ask again and the take-back would
    never reach the year."""
    framed = _round(_YtdCycle(meter=_METER), reading=1000.2, recorder_m3=105.1)
    assert framed.m3 == 105.1
    assert framed.arbitrate

    corrected = _round(
        framed.cycle,
        reading=1000.3,
        recorder_m3=100.2,
        recorder_taken_back=5.0,
        high_m3=framed.high_m3,
    )
    assert corrected.m3 == pytest.approx(100.2)


def test_a_year_a_reading_starts_has_the_recorder_asked() -> None:
    """The first report of January can hold a day's water, and the statistics
    have it on the 1st. The year went without it, as it began on that reading."""
    last_year = _YtdCycle(meter=_METER, year=_YEAR - 1, m3=100.0, offset_m3=4000.0)
    started = _round(last_year, reading=4105.0)
    assert started.m3 == 0.0
    assert started.arbitrate

    out = _round(started.cycle, reading=4105.1, recorder_m3=0.7, high_m3=started.high_m3)
    assert out.m3 == 0.7
    assert out.cycle.offset_m3 == pytest.approx(4104.4)


def test_a_repointed_meter_anchors_on_its_own_recorder_figure() -> None:
    out = _round(_anchored(20.0, 80.0), meter=_OTHER, reading=5000.0, recorder_m3=40.0)

    assert out.m3 == 40.0
    assert out.cycle.meter == _OTHER
    assert out.cycle.offset_m3 == 4960.0


def test_a_known_meter_starts_the_year_when_nothing_places_it() -> None:
    """Restarting in January with the recorder empty must not cost a day."""
    last_year = _YtdCycle(meter=_METER, year=_YEAR - 1, m3=100.0, offset_m3=4000.0)

    out = _round(last_year, reading=4105.0, recorder_ok=None)

    assert out.m3 == 0.0
    assert out.cycle.offset_m3 == 4105.0


def test_the_cost_floor_holds_when_the_tariff_drops() -> None:
    out = _round(_anchored(25.0, 80.0, cost=500.0), reading=105.0)

    assert out.m3 == 25.0
    assert out.cost == 500.0
    assert out.cycle.cost == 500.0


def test_a_region_with_no_bill_math_publishes_a_volume_and_no_cost() -> None:
    out = _round(_anchored(20.0, 80.0, cost=500.0), reading=105.0, cost_of=lambda _m3: None)

    assert out.m3 == 25.0
    assert out.cost is None
    assert out.cycle.cost == 500.0


def test_the_live_cycle_migrates_to_its_figure_and_frame() -> None:
    old = {"meter": "m", "year": _YEAR, "baseline_m3": 4000.0, "live_hwm_m3": 4100.0}

    assert _migrate_cycle_to_v2(old) == {
        "meter": "m",
        "year": _YEAR,
        "m3": 100.0,
        "cost": None,
        "offset_m3": 4000.0,
    }


def test_a_cost_mark_written_before_its_year_key_takes_the_anchor_year() -> None:
    """The key being absent is a release that predates it."""
    old = {"meter": "m", "year": _YEAR - 1, "baseline_m3": 4000.0, "live_hwm_m3": 4100.0}

    got = _migrate_cycle_to_v2({**old, "cost_hwm": 999.0})

    assert got["year"] == _YEAR - 1
    assert got["cost"] == 999.0


def test_a_cost_mark_that_cannot_be_dated_is_dropped() -> None:
    """The key present and None is a release that had nothing to date.

    Such a mark could never be released, so carrying it would pin the bill
    at an old peak in this year and every year after it.
    """
    old = {"meter": "m", "year": None, "baseline_m3": None, "live_hwm_m3": None}

    assert _migrate_cycle_to_v2({**old, "cost_hwm": 999.0}) == {
        "meter": "m",
        "year": None,
        "m3": None,
        "cost": None,
        "offset_m3": None,
    }
    assert _migrate_cycle_to_v2({**old, "cost_hwm": 999.0, "cost_year": None})["cost"] is None


def test_a_dated_cost_mark_survives_a_cycle_that_never_anchored() -> None:
    old = {
        "meter": "m",
        "year": None,
        "baseline_m3": None,
        "live_hwm_m3": None,
        "cost_hwm": 177.25,
        "cost_year": _YEAR,
    }

    assert _migrate_cycle_to_v2(old) == {
        "meter": "m",
        "year": _YEAR,
        "m3": None,
        "cost": 177.25,
        "offset_m3": None,
    }


def test_two_old_stamps_that_disagree_resolve_to_the_newer_year() -> None:
    """A meter down across Jan 1 dated its two figures differently.

    The live anchor stayed on last year while the recorder-served figure and
    the cost mark moved to this one. One record holds one year, so the newer
    wins and the frame behind the older figure goes with it.
    """
    old = {
        "meter": "m",
        "year": _YEAR - 1,
        "baseline_m3": 4000.0,
        "live_hwm_m3": 4100.0,
        "cost_hwm": 50.0,
        "cost_year": _YEAR,
        "served_hwm_m3": 7.0,
    }

    assert _migrate_cycle_to_v2(old) == {
        "meter": "m",
        "year": _YEAR,
        "m3": 7.0,
        "cost": 50.0,
        "offset_m3": None,
    }


def test_migrating_a_record_that_is_already_current_changes_nothing() -> None:
    """A store an older release handed back still holds the new shape.

    Home Assistant re-stamps a store with its own minor version after any
    migration, so a rollback rewrites the record it could not read under the
    old label. Folding that as if it were the old shape empties it.
    """
    current = {"meter": "m", "year": _YEAR, "m3": 50.0, "cost": 210.0, "offset_m3": 4000.0}

    assert _migrate_cycle_to_v2(current) == current
    assert _migrate_cycle_to_v2(_migrate_cycle_to_v2(current)) == current

    # Every key the record has grown since, or the rollback loses it and
    # the year comes back without what the recorder had reported for it.
    full = {
        **current,
        "basis": "b",
        "recorder_hwm": 49.5,
        "seen_at": 1.0,
        "started_at": 2.0,
        "card": {"utility": "u", "valid_from": f"{_YEAR}-01-01", "commune": None},
    }

    assert _migrate_cycle_to_v2(full) == full


def test_a_migrated_record_loads_as_a_cycle() -> None:
    """The migration's keys are the ones async_load_ytd_state reads."""
    old = {"meter": "m", "year": _YEAR, "baseline_m3": 4000.0, "live_hwm_m3": 4100.0}

    assert _YtdCycle(**_migrate_cycle_to_v2(old)) == _YtdCycle(
        meter="m", year=_YEAR, m3=100.0, cost=None, offset_m3=4000.0
    )


def test_a_recorder_figure_alone_does_not_move_the_frame() -> None:
    """A figure without a reading says how much water, not where the meter is.

    Moving the frame on it would guess at a meter position, and the guess is
    wrong whenever the year's figure is merely behind: a reading held as a
    spike, or one never seen, leaves it there, and the correction would then
    count the same water twice.
    """
    out = _round(_anchored(50.0, 4000.0), recorder_m3=200.0, high_m3=4200.0)

    assert out.m3 == 200.0
    assert out.cycle.offset_m3 == 4000.0
    # The meter's own reading still produces the truth on the next round.
    assert _round(out.cycle, reading=4201.0, high_m3=4200.0).m3 == 201.0


def test_a_reading_and_a_figure_together_rebuild_the_frame() -> None:
    """The one pair that dates the year's consumption to a meter position.

    The frame was left at 100 while a recorder figure of 30 was published, so
    it produces 7 at a reading of 107 and the year would sit there until the
    meter reached 130. Read together, the two rebuild it as 107 - 30.
    """
    out = _round(_anchored(30.0, 100.0), reading=107.0, recorder_m3=30.0, high_m3=106.0)

    assert out.m3 == 30.0
    assert out.cycle.offset_m3 == 77.0
    assert _round(out.cycle, reading=108.0, high_m3=107.0).m3 == 31.0


def test_a_dip_does_not_rebuild_the_frame_even_alongside_a_figure() -> None:
    """A reading under the highest the meter has shown is a dip, not a move."""
    out = _round(_anchored(25.0, 80.0), reading=104.0, recorder_m3=25.0, high_m3=105.0)

    assert out.m3 == 25.0
    assert out.cycle.offset_m3 == 80.0


def test_a_rejected_reading_does_not_rebuild_the_frame() -> None:
    """A garbled register must not anchor the year by any route."""
    out = _round(_anchored(40.0, 4000.0), reading=404.0, recorder_m3=45.0, high_m3=4040.0)

    assert out.m3 == 45.0
    assert out.cycle.offset_m3 == 4000.0
    assert _round(out.cycle, reading=4046.0, high_m3=4040.0).m3 == 46.0


def _honest_run(seed: int, *, dropouts: bool, catchups: bool) -> str | None:
    """Replay one randomised sequence of an honest meter and recorder.

    Nothing lies: the meter only climbs and the recorder reports the year's
    true consumption. Only the timing varies, and the tick asks the recorder
    exactly when the coordinator's own gate would.
    """
    rnd = random.Random(seed)
    jan1 = rnd.choice([0.0, 100.0, 4000.0, 987654.0])
    true = jan1
    cycle = _YtdCycle(meter=_METER)
    hold_m3: float | None = None
    high_m3: float | None = None
    hold_run = 0
    recorder_ok = True
    last_published: float | None = None
    for step in range(rnd.randrange(6, 45)):
        big = catchups and rnd.random() < 0.08
        true = round(true + (rnd.uniform(100.0, 300.0) if big else rnd.uniform(0.0, 3.0)), 3)
        truth = round(true - jan1, 6)
        readable = True if not dropouts else (step == 0 or rnd.random() > 0.25)
        reading = true if readable else None
        framed = (
            reading - cycle.offset_m3
            if reading is not None and cycle.offset_m3 is not None and cycle.year == _YEAR
            else None
        )
        # The coordinator's own recorder-query gate, stale frame included.
        must_ask = (
            cycle.meter != _METER
            or cycle.year != _YEAR
            or cycle.offset_m3 is None
            or reading is None
            or (cycle.m3 is not None and framed is not None and cycle.m3 > framed)
        )
        asked = must_ask and (step == 0 or rnd.random() > 0.5)
        out = _round(
            cycle,
            reading=reading,
            recorder_m3=truth if asked else None,
            recorder_ok=recorder_ok,
            hold_m3=hold_m3,
            hold_run=hold_run,
            high_m3=high_m3,
        )
        cycle, hold_m3, hold_run, high_m3 = out.cycle, out.hold_m3, out.hold_run, out.high_m3
        if out.m3 is None:
            continue
        if last_published is not None and out.m3 < last_published - 1e-9:
            return f"decrease {last_published} -> {out.m3}"
        if out.m3 > truth + 1e-6:
            return f"over-reported {out.m3} against truth {truth}"
        if reading is not None and asked and abs(out.m3 - truth) > 1e-6:
            return f"a reading and a figure together gave {out.m3}, truth {truth}"
        last_published = out.m3
    return None


def test_the_figure_never_decreases_and_never_exceeds_the_truth() -> None:
    """The two bounds that matter, over randomised honest sequences.

    A decrease is read by the statistics engine as a cycle reset, and the
    figure is a high-water mark that also floors the bill, so anything it
    over-reports is there until January.
    """
    for dropouts, catchups in ((False, False), (True, False), (True, True)):
        failures = [
            (s, r)
            for s in range(1500)
            if (r := _honest_run(s, dropouts=dropouts, catchups=catchups))
        ]
        assert not failures, (dropouts, catchups, failures[:3])


def test_a_refuted_spike_does_not_raise_the_high_water_mark() -> None:
    """Only an admitted reading says where the register has been.

    A held spike raised the mark for the life of the process, and since
    the frame correction requires the next reading to reach that mark, no
    real reading could ever satisfy it again until a restart.
    """
    spike = _round(_anchored(25.0, 80.0), reading=999_999.0, high_m3=105.0)
    assert spike.hold_m3 == 999_999.0
    assert spike.high_m3 == 105.0

    # A normal reading afterwards is admitted and does raise it.
    normal = _round(spike.cycle, reading=106.0, hold_m3=spike.hold_m3, high_m3=spike.high_m3)
    assert normal.m3 == 26.0
    assert normal.high_m3 == 106.0


def test_an_admitted_dip_does_not_lower_the_high_water_mark() -> None:
    """Of the readings a round admits, only one above the mark raises it.

    A glitch a little under the meter is admitted and republishes the
    year's figure. Had it set the high-water mark, the next tick carrying the
    recorder would find the meter at that mark and rebuild the frame
    under the dip, over-reporting every reading until a later tick with
    a recorder answer took it back down.
    """
    dip = _round(_anchored(20.0, 980.0), reading=995.0, high_m3=1000.0)
    assert dip.m3 == 20.0
    assert dip.hold_m3 is None
    assert dip.hold_run == 0
    assert dip.high_m3 == 1000.0

    tick = _round(dip.cycle, reading=996.0, recorder_m3=20.0, high_m3=dip.high_m3)
    assert tick.cycle.offset_m3 == 980.0
    assert _round(tick.cycle, reading=1001.0, high_m3=tick.high_m3).m3 == 21.0


def test_a_floor_measured_for_other_options_does_not_clamp() -> None:
    """The social tariff granted in July published 437.56 where 87.51 was owed."""
    cycle = _anchored(60.0, 1000.0, cost=_bill(60.0))
    assert cycle.cost == 160.0
    cheaper = _round(
        cycle,
        reading=1060.0,
        basis="social-tariff-on",
        cost_of=lambda m3: round(0.20 * (40.0 + 2.0 * m3), 2),
    )
    assert cheaper.m3 == 60.0
    assert cheaper.cost == 32.0
    assert cheaper.cycle.basis == "social-tariff-on"
    assert cheaper.cycle.cost == 32.0


def test_the_floor_still_clamps_for_the_same_household() -> None:
    """A clock step, or a card that came back cheaper, must not publish a drop."""
    cycle = _anchored(60.0, 1000.0, cost=_bill(60.0))
    out = _round(cycle, reading=1060.0, cost_of=lambda m3: 10.0)
    assert out.cost == 160.0
    assert out.cycle.cost == 160.0


def test_a_record_written_before_the_basis_existed_rebuilds_its_floor_once() -> None:
    """An upgrade must not carry a floor it cannot account for."""
    old = _YtdCycle(meter=_METER, year=_YEAR, m3=60.0, cost=999.0, offset_m3=1000.0)
    assert old.basis is None
    out = _round(old, reading=1060.0)
    assert out.cost == _bill(60.0)
    assert out.cycle.basis == _BASIS


def test_a_confirmed_swap_asks_for_the_recorder_next_round() -> None:
    """The frame a swap builds is self-consistent, so nothing re-queried it."""
    cycle = _anchored(40.0, 1194.5)
    out = _round(cycle, reading=0.0, hold_run=2, hold_span_s=700.0, run_m3=0.0, high_m3=1234.5)
    assert out.cycle.offset_m3 == 0.0
    assert out.m3 == 0.0
    assert out.swapped is True


def test_an_ordinary_round_does_not_ask_for_arbitration() -> None:
    out = _round(_anchored(40.0, 1000.0), reading=1041.0)
    assert out.swapped is False
    assert out.arbitrate is False
    assert out.m3 == 41.0


@pytest.mark.parametrize(("reading", "asks"), [(9.0, True), (27.0, True), (27.4, False)])
def test_a_register_that_fell_asks_for_the_recorder_next_round(reading: float, asks: bool) -> None:
    """The recorder's sum goes on from there and the frame does not, once it
    is down by the tenth Home Assistant takes for a meter that starts again.

    The frame puts the 36.1 m3 of the year at a register of 30.4.
    """
    out = _round(_anchored(36.1, -5.7, recorder_hwm=36.1), reading=reading)
    assert out.m3 == 36.1
    assert out.arbitrate is asks


def test_a_frame_rebuilt_under_a_sound_reading_is_not_a_swap() -> None:
    """Reading still above what the year used means the frame was too high."""
    cycle = _anchored(40.0, 1194.5)
    out = _round(cycle, reading=60.0, hold_run=2, hold_span_s=700.0, run_m3=60.0, high_m3=1234.5)
    assert out.swapped is False
    assert out.m3 == 40.0


def test_a_meter_recovering_after_a_swap_waits_for_the_recorder() -> None:
    """The arbitration tick used to lose the race to the live path.

    A confirmed swap asks the next daily tick to bring a recorder answer,
    but the meter's recovery to its real register arrives on the live
    path within seconds and used to be confirmed by two readings and
    billed whole: 1040.7 m3 against the 40.3 the year had actually used.
    """
    cycle = _anchored(40.2, 1000.0)
    hold_m3: float | None = None
    hold_run = 0
    hold_span_s = 0.0
    run_m3: float | None = None
    high_m3: float | None = 1040.2
    published: list[float | None] = []
    # Three zeros far enough apart to confirm a replacement, then the
    # meter coming back to where it really stands.
    for reading, elapsed_s in (
        (0.0, 400.0),
        (0.0, 400.0),
        (0.0, 400.0),
        (1040.5, 60.0),
        (1040.7, 60.0),
    ):
        out = _round(
            cycle,
            reading=reading,
            hold_m3=hold_m3,
            hold_run=hold_run,
            hold_span_s=hold_span_s,
            run_m3=run_m3,
            elapsed_s=elapsed_s,
            high_m3=high_m3,
            recorder_ok=None,
        )
        cycle, hold_m3, high_m3 = out.cycle, out.hold_m3, out.high_m3
        hold_run, hold_span_s, run_m3 = out.hold_run, out.hold_span_s, out.run_m3
        published.append(out.m3)

    assert published == [40.2, 40.2, 0.0, 0.0, 0.0]
    # The tick arrives with what the meter's own statistics say.
    out = _round(cycle, reading=1040.7, recorder_m3=40.3, hold_m3=hold_m3, high_m3=high_m3)
    assert out.m3 == 40.3


def test_a_frame_rebuilt_from_below_asks_the_recorder_too() -> None:
    """The sibling of the swap branch armed nothing at all.

    A sustained run of low readings that still sit above what the year
    has used rebuilds the frame under them rather than restarting the
    year. The rebuilt frame reproduces the figure already standing, so
    the stale-frame gate is satisfied the moment it is built and the
    recorder was never asked again.
    """
    cycle = _anchored(40.3, 1000.0)
    hold_run = 0
    hold_span_s = 0.0
    run_m3: float | None = None
    out = None
    for reading, elapsed_s in ((500.0, 400.0), (500.1, 400.0), (500.2, 400.0)):
        out = _round(
            cycle,
            reading=reading,
            hold_run=hold_run,
            hold_span_s=hold_span_s,
            run_m3=run_m3,
            elapsed_s=elapsed_s,
            high_m3=1040.3,
            recorder_ok=None,
        )
        cycle = out.cycle
        hold_run, hold_span_s, run_m3 = out.hold_run, out.hold_span_s, out.run_m3

    assert out is not None
    assert out.swapped is False  # the year did not restart
    assert out.m3 == 40.3  # and it publishes what it already published
    assert out.cycle.offset_m3 == 500.2 - 40.3  # the frame came down to the meter
    assert out.arbitrate is True


def test_a_correction_shipped_in_a_release_reaches_the_running_bill() -> None:
    """A rate this integration itself gets wrong is not the dip to clamp.

    The floor holds across a rate change on purpose, because a fetch that
    comes back cheaper is usually a glitch. A release that corrects a rate
    downwards looks identical to it, so the correction only reached the
    running bill in January: v0.7.9 took IDEN from 3,555 to 3,3552 and
    every IDEN household would have stayed on the higher figure.
    """
    from custom_components.be_water_prices.const import INTEGRATION_VERSION
    from custom_components.be_water_prices.coordinator_ytd import _cost_basis

    now = _cost_basis(utility="iden", commune=None, persons=1, social=False, card_year=2026)
    assert now.startswith(f"{INTEGRATION_VERSION}|")
    before = now.replace(INTEGRATION_VERSION, "0.0.1", 1)
    assert before != now

    cycle = _YtdCycle(meter=_METER, year=_YEAR, m3=40.0, cost=556.21, offset_m3=0.0, basis=before)
    out = _round(cycle, reading=40.0, basis=now, cost_of=lambda _m3: 538.21)
    assert out.cost == 538.21
    assert out.cycle.basis == now

    # Within one release the floor still holds, which is what it is for.
    same = _YtdCycle(meter=_METER, year=_YEAR, m3=40.0, cost=556.21, offset_m3=0.0, basis=now)
    held = _round(same, reading=40.0, basis=now, cost_of=lambda _m3: 538.21)
    assert held.cost == 556.21


def test_the_card_a_late_publisher_stood_in_with_does_not_hold_the_year() -> None:
    """January to March can run on last year's card, which is not a glitch.

    Every extractor serves the prior card until 31 March when a publisher
    runs late, so the year accrues at a stand-in's rates. A floor that
    cannot tell that from a fetch that came back cheaper holds the
    household on the stand-in until January if the real card is lower. The
    price backfill has kept the card's year in its own gate all along for
    exactly this; the floor had no term for it.
    """
    from custom_components.be_water_prices.coordinator_ytd import _cost_basis

    stood_in = _cost_basis(
        utility="swde", commune=None, persons=1, social=False, card_year=_YEAR - 1
    )
    published = _cost_basis(utility="swde", commune=None, persons=1, social=False, card_year=_YEAR)
    assert stood_in != published

    cycle = _YtdCycle(
        meter=_METER, year=_YEAR, m3=20.0, cost=140.0, offset_m3=1000.0, basis=stood_in
    )

    # March: the real card lands and it is cheaper than the stand-in.
    landed = _round(cycle, reading=1020.0, basis=published, cost_of=lambda _m3: 112.0)
    assert landed.cost == 112.0

    # A fetch of the same card that merely came back cheaper is still the
    # transient the floor is for, and is still held.
    glitch = _round(cycle, reading=1020.0, basis=stood_in, cost_of=lambda _m3: 112.0)
    assert glitch.cost == 140.0


@pytest.mark.parametrize(
    ("commune", "social"), [("geel", False), (None, True)], ids=["commune", "social"]
)
def test_a_floor_measured_for_another_household_does_not_hold(
    commune: str | None, social: bool
) -> None:
    """Resolving the commune or enabling the social tariff releases the floor.

    Both lower the bill for the rest of the year, and the basis comparison
    is the only thing that tells them from a fetch that came back cheaper:
    an options change reloads the entry and the stored cycle comes back
    with the basis it was measured under.
    """
    from custom_components.be_water_prices.coordinator_ytd import _cost_basis

    old = _cost_basis(utility="pidpa", commune=None, persons=2, social=False, card_year=_YEAR)
    new = _cost_basis(utility="pidpa", commune=commune, persons=2, social=social, card_year=_YEAR)
    assert old != new

    cycle = _YtdCycle(meter=_METER, year=_YEAR, m3=50.0, cost=250.0, offset_m3=1000.0, basis=old)
    released = _round(cycle, reading=1050.0, basis=new, cost_of=lambda _m3: 202.5)
    assert released.cost == 202.5
    assert released.cycle.basis == new

    # The same household seeing a cheaper figure is still held.
    held = _round(cycle, reading=1050.0, basis=old, cost_of=lambda _m3: 202.5)
    assert held.cost == 250.0


def test_a_spike_under_the_old_bound_is_no_longer_taken_on_sight() -> None:
    """Only a step over 100 m3 was ever tested, and nothing below it was.

    A reading 90 m3 above where the meter stands is not a step any
    household draws, and the mark only climbs, so taking it pinned the
    year until January: 130.5 m3 against the 40.6 the recorder reported in
    the very same round, which is 1254 EUR at a Flemish comfort rate.
    """
    out = _round(_anchored(40.0, 1000.0), reading=1130.5, recorder_m3=None)

    assert out.m3 == 40.0  # held, not published
    assert out.hold_m3 == 1130.5


def test_a_recorder_that_still_has_the_year_settles_the_round() -> None:
    """The published figure is the largest a round holds, so the recorder lost.

    It reads the same meter's own statistics for the whole year, so water
    it has no record of did not flow. It only speaks when it has not lost
    history itself, which is the next test.
    """
    # A step the size bound lets through: 25 m3, under _MAX_STEP_M3, but
    # 24 m3 more than the recorder has any record of for the whole year.
    out = _round(_anchored(40.0, 1000.0), reading=1065.0, recorder_m3=40.6)

    assert out.m3 == 40.6
    # The reading is refused outright, so it does not raise the high-water
    # mark either, which is what gates the frame correction.
    assert out.high_m3 is None


def test_a_recorder_that_lost_history_does_not_get_to_lower_the_year() -> None:
    """A purged database reports a fraction of the year and must not win."""
    year = _anchored(88.0, 1000.0, recorder_since=_JAN_1)
    out = _round(year, reading=1089.0, recorder_m3=20.0, recorder_since=_JAN_1 + 160 * _DAY_S)

    assert out.m3 == 89.0  # the frame still speaks for the year


def test_a_meter_that_was_down_may_come_back_with_everything_it_missed() -> None:
    """The step bound would otherwise throw away water that really flowed.

    A meter that has been unavailable returns showing the whole outage at
    once. That is a real step however large, and it is exactly what a
    spike from a steadily reporting meter is not.
    """
    # Away long enough for 40 m3 to be ordinary consumption.
    back = _round(_anchored(88.0, 4000.0, away_s=60 * _DAY_S), reading=4128.0)
    assert back.m3 == 128.0  # the 40 m3 drawn while it was down

    # The same step from a meter that never stopped reporting is held.
    steady = _round(_anchored(88.0, 4000.0), reading=4128.0)
    assert steady.m3 == 88.0
    assert steady.hold_m3 == 4128.0


def test_the_allowance_a_gap_buys_is_the_length_of_the_gap() -> None:
    """One dropped report used to buy as much as three months off the air.

    The exemption was granted on the fact of a gap and never its length, so
    a spike landing on the round after a single missed reading was taken on
    sight: 96 m3 admitted where a meter away for one report could not have
    drawn a hundredth of it.
    """
    # An hour out of sight buys about a twenty-fourth of a cubic metre, so
    # a 40 m3 step is still held.
    brief = _round(_anchored(88.0, 4000.0, away_s=3600.0), reading=4128.0)
    assert brief.m3 == 88.0
    assert brief.hold_m3 == 4128.0

    # Two months out of sight buys sixty, and the same step goes through.
    long_gap = _round(_anchored(88.0, 4000.0, away_s=60 * _DAY_S), reading=4128.0)
    assert long_gap.m3 == 128.0


def test_a_meter_seen_a_moment_ago_earns_nothing_extra() -> None:
    """A stamp in the future must not spend the ordinary bound.

    A clock that jumps forward and back leaves the record stamped ahead of
    now, and the gap reads negative. Subtracting it would take the bound
    below what one report may always add, and a household drawing normally
    would have every reading held and the year frozen where it stood.
    """
    ahead = _anchored(88.0, 4000.0, away_s=-60 * _DAY_S)
    assert _round(ahead, reading=4090.0).m3 == 90.0  # an ordinary 2 m3 draw

    # It buys nothing either: a step past the ordinary bound is still held.
    assert _round(ahead, reading=4128.0).m3 == 88.0

    fresh = _YtdCycle(meter=_METER, year=_YEAR, m3=88.0, offset_m3=4000.0, basis=_BASIS)
    assert fresh.seen_at is None
    assert _round(fresh, reading=4128.0).m3 == 88.0


def test_the_stamp_alone_does_not_ask_for_a_save() -> None:
    """A meter reporting every ten seconds must not write the Store as often.

    The record is saved when the cycle compares unequal, and the stamp moves
    on every reading. Counting it would put a write behind each report of a
    figure that has not changed, which is a lot of flash wear on a Pi.
    """
    cycle = _anchored(40.0, 100.0, cost=_bill(40.0))
    again = _round(cycle, reading=140.0, now_ts=_NOW_TS + 60.0)

    assert again.m3 == 40.0
    assert again.cycle == cycle  # nothing to save
    assert again.cycle.seen_at == _NOW_TS + 60.0  # but the gap still moved

    # A figure that really moved is still worth saving.
    moved = _round(cycle, reading=141.0, now_ts=_NOW_TS + 120.0)
    assert moved.cycle != cycle


def test_a_recorder_that_has_spoken_before_brings_the_year_back_down() -> None:
    """A spike under the step bound used to stand until January.

    It is admitted on sight, it raises the mark, and the mark only ever
    climbed, so no later evidence could take it back however plainly the
    recorder contradicted it. The frame comes down with it, or the next
    reading would simply put it back.
    """
    spiked = _anchored(130.0, 1000.0, cost=_bill(130.0), recorder_hwm=40.0)
    out = _round(spiked, reading=1041.0, recorder_m3=41.0)

    assert out.m3 == 41.0
    assert out.cost == _bill(41.0)  # and the cost floor goes with it
    assert out.cycle.offset_m3 == 1000.0  # 1041 - 41
    assert out.cycle.recorder_hwm == 41.0


def test_bringing_the_year_down_rebuilds_the_frame_under_the_recorder() -> None:
    """Live tracking carries on from the corrected figure.

    The test above folds a reading the frame already places at the
    recorder's figure, so it cannot tell a rebuilt frame from the old one.
    Here the frame still implies 130 m3 when the recorder says 41: left
    alone, every live reading after the correction would land 89 m3 over
    the year and be held or sent to arbitration, and the year would sit
    at 41 until some later tick happened to rebuild the frame.
    """
    spiked = _anchored(130.0, 1000.0, cost=_bill(130.0), recorder_hwm=40.0)
    out = _round(spiked, reading=1130.0, recorder_m3=41.0)

    assert out.m3 == 41.0
    assert out.cycle.offset_m3 == 1089.0  # 1130 - 41
    assert out.high_m3 == 1130.0

    later = _round(out.cycle, reading=1131.0, high_m3=out.high_m3)
    assert later.m3 == 42.0
    assert later.cost == _bill(42.0)
    assert not later.arbitrate


def test_a_dropout_tick_does_not_bring_the_year_down() -> None:
    """The frame is never rebuilt on a glitch value.

    A recorder answer still climbing is not proof every day was read, and
    a tick landing while the meter reads 0 used to take the answer, lower
    the year and rebuild the frame on the 0. The meter coming back was
    then held and arbitrated against the lowered figure, and the year
    stayed short until January.
    """
    year = _anchored(60.0, 1200.0, cost=_bill(60.0), recorder_hwm=55.0)
    out = _round(year, reading=0.0, recorder_m3=57.5)

    assert out.m3 == 60.0
    assert out.cost == _bill(60.0)
    assert out.cycle.offset_m3 == 1200.0
    assert out.cycle.recorder_hwm == 57.5  # but the answer is remembered

    back = _round(out.cycle, reading=1260.5, hold_run=out.hold_run, run_m3=out.run_m3)
    assert back.m3 == 60.5


def test_a_dropout_tick_after_a_swap_does_not_rebuild_the_frame() -> None:
    """A swapped meter's frame sits below zero, and a 0 clears it.

    The tick after a swap rebuilds the frame under the recorder's figure,
    so every reading, 0 included, lands inside it. A dropout tick bringing
    the recorder's correction of a spike then rebuilt the frame on the 0,
    and the meter coming back was framed a whole register high.
    """
    swap = _round(
        _anchored(130.0, 1000.0, cost=_bill(130.0), recorder_hwm=128.0),
        reading=1.0,
        hold_run=2,
        run_m3=1.0,
        high_m3=1130.0,
    )
    assert swap.swapped is True

    tick = _round(swap.cycle, reading=1.2, recorder_m3=131.0, high_m3=swap.high_m3)
    assert tick.cycle.offset_m3 == pytest.approx(1.2 - 131.0)

    out = tick
    for reading in (10.0, 28.0, 10.2):
        out = _round(out.cycle, reading=reading, elapsed_s=300.0, high_m3=out.high_m3)
    assert out.m3 == pytest.approx(157.8)  # the spike, small enough to be admitted

    day_after = _NOW_TS + _DAY_S
    dropout = _round(
        out.cycle, reading=0.0, recorder_m3=141.0, high_m3=out.high_m3, now_ts=day_after
    )
    assert dropout.cycle.offset_m3 == pytest.approx(1.2 - 131.0)
    assert dropout.cycle.recorder_hwm == 141.0

    back = _round(
        dropout.cycle,
        reading=10.5,
        elapsed_s=300.0,
        high_m3=dropout.high_m3,
        now_ts=day_after + 300.0,
    )
    assert back.cycle.offset_m3 == pytest.approx(1.2 - 131.0)

    # The next tick with the meter in sight takes the spike back.
    later = _round(
        back.cycle,
        reading=11.0,
        recorder_m3=142.0,
        high_m3=back.high_m3,
        now_ts=day_after + _DAY_S,
    )
    assert later.m3 == 142.0
    assert later.cycle.offset_m3 == pytest.approx(11.0 - 142.0)


def test_a_tick_with_no_reading_does_not_bring_the_year_down() -> None:
    """Without a reading there is no frame to rebuild, only a dip to publish."""
    year = _anchored(60.0, 1200.0, cost=_bill(60.0), recorder_hwm=55.0)
    out = _round(year, reading=None, recorder_m3=57.5)

    assert out.m3 == 60.0
    assert out.cycle.offset_m3 == 1200.0


def test_statistics_that_stopped_do_not_bring_the_year_down() -> None:
    """Home Assistant keeps none for a meter that lost its state class.

    What it had until then still climbs on the answer before, and has none
    of the water drawn since.
    """
    year = _anchored(130.0, 1000.0, recorder_hwm=120.0, recorder_since=_JAN_1)
    out = _round(year, reading=1130.0, recorder_m3=121.0, recorder_since=None)

    assert out.m3 == 130.0
    assert out.cycle.offset_m3 == 1000.0
    assert out.cycle.recorder_since == _JAN_1  # where its days begin is remembered


def test_a_recorder_below_its_own_previous_answer_is_a_database_that_lost_some() -> None:
    """Consumption accumulates, so a healthy answer never goes backwards."""
    purged = _anchored(130.0, 1000.0, recorder_hwm=120.0)
    out = _round(purged, reading=1041.0, recorder_m3=41.0, recorder_since=_JAN_1 + 90 * _DAY_S)

    assert out.m3 == 130.0
    assert out.cycle.recorder_hwm == 120.0  # and the high-water mark stands


def test_an_answer_lower_only_by_a_spike_taken_back_is_believed() -> None:
    """The earlier answer was read before the correction's day was compiled.

    It held a spike the reader has since taken back out of its day, so the
    answer below it is the corrected year rather than a lost day. Summed
    back, the same water can come out a binary residue short, as it does
    here, and that is no lost day either.
    """
    before, spike, corrected = 4000.0, 3.1, 4000.3
    earlier = 0.2 + spike
    capped = corrected - before
    taken = spike - capped
    later = 0.2 + capped
    assert later + taken < earlier
    misread = _anchored(earlier, before - 0.2, recorder_hwm=earlier)
    out = _round(misread, reading=corrected, recorder_m3=later, recorder_taken_back=taken)

    assert out.m3 == pytest.approx(0.5)
    assert out.cycle.recorder_hwm == pytest.approx(earlier)


@pytest.mark.parametrize("moved_h", [0, 1, -8, 23])
def test_a_spike_corrected_the_same_day_comes_down(moved_h: int) -> None:
    """The day just holds less than when it was read, and no take-back says so.

    The answer read while the meter misread 50 m3 high was the bar every
    later one failed, so the year stood 50 m3 over until January. Nor does
    a change of time zone in between, which moves the midnights, shut the
    recorder out.
    """
    misread = _anchored(90.4, 1000.0, recorder_hwm=90.4, recorder_since=_JAN_1)
    since = _JAN_1 + moved_h * 3600.0
    out = _round(misread, reading=1040.5, recorder_m3=40.5, recorder_since=since)

    assert out.m3 == 40.5
    assert out.cost == _bill(40.5)
    assert out.cycle.recorder_hwm == 40.5
    assert out.arbitrate  # and the next tick checks the answer it came down to


@pytest.mark.parametrize("since", [_JAN_1 + _DAY_S, None])
def test_a_history_that_begins_later_does_not_bring_the_year_down(since: float | None) -> None:
    purged = _anchored(90.4, 1000.0, recorder_hwm=90.4, recorder_since=_JAN_1)
    out = _round(purged, reading=1090.6, recorder_m3=40.5, recorder_since=since)

    assert out.m3 == pytest.approx(90.6)
    assert out.cycle.recorder_hwm == 90.4
    assert out.cycle.recorder_since == _JAN_1


@pytest.mark.parametrize("low", [0.0, 60.0])
def test_a_long_low_misread_leaves_no_water_behind(low: float) -> None:
    """Ten minutes low rebuilds the frame down there, as for a new register.

    Back up, the meter then carries the depth of it into the year. The
    round asks the recorder, whose next answer has to be able to take that
    out, though nobody asked it anything in a year the meter drove from
    1 January.
    """
    cycle = _anchored(12.0, 1000.0 - 912.0)
    state: dict[str, Any] = {"high_m3": 100.0, "hold_run": 0, "hold_span_s": 0.0, "run_m3": None}
    rounds: list[tuple[float, float | None]] = [
        *((reading, None) for reading in (low, low, low, 100.0, 100.0)),
        (100.1, 12.1),
        (100.1, None),
        (100.1, None),
        (100.1, 12.1),
        (100.2, None),
    ]
    published, asks = None, False
    for reading, recorder_m3 in rounds:
        assert asks or recorder_m3 is None
        out = _round(
            cycle,
            reading=reading,
            recorder_m3=recorder_m3,
            recorder_since=_JAN_1,
            elapsed_s=400.0,
            **state,
        )
        cycle, published = out.cycle, out.m3
        # The question stands until a tick puts it.
        asks = out.arbitrate or out.swapped or (asks and recorder_m3 is None)
        state = {name: getattr(out, name) for name in (*state, "hold_m3")}

    assert published == pytest.approx(12.2)


@pytest.mark.parametrize(("reading", "asks"), [(1021.9, False), (1022.1, True), (1051.0, False)])
def test_a_step_an_answer_may_lack_has_the_recorder_asked(reading: float, asks: bool) -> None:
    """More than an answer may trail the meter by, taken on sight. The last
    one is too large for that and is held."""
    assert _round(_anchored(20.0, 1000.0), reading=reading).arbitrate is asks


@pytest.mark.parametrize(("answer", "year"), [(20.6, 20.6), (45.2, 45.3)])
def test_an_answer_that_has_not_seen_the_step_leaves_it_standing(
    answer: float, year: float
) -> None:
    """A pool filled just before the tick is not in the recorder yet, and
    taking the answer would drop it from the year for a day.

    Such an answer comes without the start of its days. The next one tells
    the pool from the way back up of a reading too low.
    """
    cycle = _anchored(20.0, 1000.0, cost=_bill(20.0), recorder_hwm=19.0, recorder_since=_JAN_1)
    step = _round(cycle, reading=1045.0)
    early = _round(step.cycle, reading=1045.1, recorder_m3=20.2, recorder_since=None)
    assert early.m3 == pytest.approx(45.1)

    out = _round(early.cycle, reading=1045.3, recorder_m3=answer)
    assert out.m3 == pytest.approx(year)


def test_a_step_on_a_tick_whose_answer_has_not_seen_it_is_asked_about_again() -> None:
    out = _round(_anchored(20.0, 1000.0), reading=1045.0, recorder_m3=20.2, recorder_since=None)
    assert out.m3 == 45.0
    assert out.arbitrate is True


def test_a_frame_left_short_after_a_restart_has_the_recorder_asked_again() -> None:
    """The answer that took a misread out was an hour old, and so is the frame.

    The first round of a process cannot tell a dip from a climb, so it leaves
    the frame. The next reading took that past the figure, and the hour was
    lost to the year.
    """
    first = _round(_anchored(10.9, 1200.2), reading=1211.1, recorder_m3=11.1)
    assert first.m3 == 11.1
    assert first.cycle.offset_m3 == 1200.2
    assert first.arbitrate is True

    live = _round(first.cycle, reading=1211.4, high_m3=first.high_m3)
    assert live.m3 == pytest.approx(11.2)
    out = _round(live.cycle, reading=1211.4, recorder_m3=11.4, high_m3=live.high_m3)
    assert out.m3 == 11.4
    assert out.cycle.offset_m3 == pytest.approx(1200.0)


@pytest.mark.parametrize("reading", [None, 0.0, 5.0])
def test_a_tick_without_the_meter_lowers_no_year(reading: float | None) -> None:
    """Out of sight, or on a reading below the year's frame."""
    cycle = _anchored(45.0, 1000.0, recorder_hwm=19.0, recorder_since=_JAN_1)
    out = _round(cycle, reading=reading, recorder_m3=20.6)
    assert (out.m3, out.cycle.offset_m3) == (45.0, 1000.0)


def test_a_year_is_dated_once_a_reading_frames_it() -> None:
    """Statistics that stopped say what the year has, and not since when."""
    served = _round(_YtdCycle(), recorder_m3=12.0, recorder_since=None)
    assert (served.m3, served.cycle.recorder_since) == (12.0, None)
    # The next answer has its days, and is believed though it is lower.
    later = _round(served.cycle, recorder_m3=11.5)
    assert (later.cycle.recorder_hwm, later.cycle.recorder_since) == (11.5, _JAN_1)
    framed = _round(served.cycle, reading=1012.0, now_ts=_NOW_TS + _DAY_S)
    assert framed.cycle.recorder_since == _NOW_TS + _DAY_S


@pytest.mark.parametrize("statistic", [True, False])
def test_an_answer_without_days_lowers_no_year(statistic: bool) -> None:
    """It has none since yesterday, or the meter has no statistics at all."""
    out = _round(
        _anchored(45.0, 1000.0, recorder_hwm=19.0, recorder_since=_JAN_1),
        reading=1045.2,
        recorder_m3=0.0,
        recorder_since=None,
        recorder_has_statistic=statistic,
    )
    assert out.m3 == pytest.approx(45.2)


@pytest.mark.parametrize("day", [0, 2])
def test_a_year_that_began_on_a_misread_comes_back_down(day: int) -> None:
    """The first reading of the year was 0.0, from a meter at 24.

    The way back up was taken on sight, and the recorder had never been
    asked that year. Its days begin with the year, or with the meter coming
    back on 3 January, so it knows.
    """
    began = _JAN_1 + day * _DAY_S
    last_year = _YtdCycle(meter=_METER, year=_YEAR - 1, m3=24.0, offset_m3=0.0)
    year = _round(last_year, reading=0.0, now_ts=began + 600.0)
    back = _round(year.cycle, reading=24.1, now_ts=began + 7200.0)
    assert back.m3 == pytest.approx(24.1)

    out = _round(
        back.cycle, reading=24.4, recorder_m3=0.4, recorder_since=began, now_ts=began + _DAY_S
    )
    assert out.m3 == 0.4
    assert out.cycle.recorder_since == began


@pytest.mark.parametrize("answer", [None, 0.0])
def test_a_year_begun_before_the_recorder_had_days_is_none_of_june_s(answer: float | None) -> None:
    """The first tick of the year frames the meter, on a figure of the live
    path or on the 0.0 of a meter without statistics.

    A state class added in June, and a heavy day after it that has the
    recorder asked, took the year down to the water since June.
    """
    last_year = _YtdCycle(meter=_METER, year=_YEAR - 1, m3=24.0, offset_m3=900.0)
    year = _round(
        last_year,
        reading=1000.0,
        recorder_m3=answer,
        recorder_since=None,
        recorder_has_statistic=False,
        now_ts=_JAN_1 + 600.0,
    )
    assert year.cycle.recorder_since == _JAN_1 + 600.0

    june = replace(year.cycle, m3=54.0)
    out = _round(june, reading=1054.3, recorder_m3=9.0, recorder_since=_JAN_1 + 160 * _DAY_S)
    assert out.m3 == pytest.approx(54.3)


def test_days_that_begin_in_june_do_not_lower_a_year_since_january() -> None:
    """The meter was given a state class then, or the database lost its spring."""
    out = _round(
        _anchored(60.0, 1000.0, recorder_since=_JAN_1 + 600.0),
        reading=1060.0,
        recorder_m3=5.0,
        recorder_since=_JAN_1 + 160 * _DAY_S,
    )
    assert out.m3 == 60.0
    again = _round(out.cycle, reading=1060.2, recorder_m3=5.2, recorder_since=_JAN_1 + 160 * _DAY_S)
    assert again.m3 == pytest.approx(60.2)


def test_days_that_hold_all_the_year_has_are_its_days() -> None:
    """A record of an older version counts as begun on 1 January.

    The meter was bought in June, so there is no water from before its first
    day, and a misread has to come out of that year as out of any other.
    """
    june = _JAN_1 + 160 * _DAY_S
    year = _anchored(30.0, 0.0, recorder_since=_JAN_1)
    agreed = _round(year, reading=30.2, recorder_m3=29.9, recorder_since=june)
    assert agreed.m3 == pytest.approx(30.2)
    assert agreed.cycle.recorder_since == june

    misread = _round(agreed.cycle, reading=50.3)
    assert misread.m3 == pytest.approx(50.3)
    out = _round(
        misread.cycle,
        reading=30.4,
        recorder_m3=30.3,
        recorder_since=june,
        now_ts=_NOW_TS + _DAY_S,
    )
    assert out.m3 == pytest.approx(30.4)


def test_a_take_back_does_not_excuse_a_database_that_lost_more() -> None:
    purged = _anchored(130.0, 1000.0, recorder_hwm=120.0)
    out = _round(
        purged,
        reading=1041.0,
        recorder_m3=41.0,
        recorder_taken_back=5.0,
        recorder_since=_JAN_1 + 90 * _DAY_S,
    )

    assert out.m3 == 130.0
    assert out.cycle.recorder_hwm == 120.0


def test_a_meter_with_no_statistic_still_starts_an_empty_year() -> None:
    """The zero a missing statistic answers with may anchor a fresh cycle.

    A sensor with no state class, or one the recorder excludes, never has
    statistics, and its year has to start somewhere.
    """
    out = _round(_YtdCycle(), reading=500.0, recorder_m3=0.0, recorder_has_statistic=False)

    assert out.m3 == 0.0
    assert out.cycle.offset_m3 == 500.0
    assert out.cycle.recorder_hwm is None  # but it is not remembered as an answer


def test_a_missing_statistic_does_not_bring_the_year_down() -> None:
    """Its zero repeats on every query, so it cannot show a history is whole.

    A record written before the distinction was made can already carry
    the zero as its high-water mark, and that is no better evidence.
    """
    for hwm in (None, 0.0):
        year = _anchored(20.0, 500.0, cost=_bill(20.0), recorder_hwm=hwm)
        out = _round(year, reading=512.0, recorder_m3=0.0, recorder_has_statistic=False)

        assert out.m3 == 20.0
        assert out.cost == _bill(20.0)
        assert out.cycle.offset_m3 == 500.0
        assert out.cycle.recorder_hwm == hwm


def test_a_missing_statistic_does_not_refuse_a_reading() -> None:
    """Nor does it outvote the meter on the water the year has used."""
    year = _anchored(20.0, 500.0, cost=_bill(20.0), recorder_hwm=0.0)
    out = _round(year, reading=525.0, recorder_m3=0.0, recorder_has_statistic=False)

    assert out.m3 == 25.0
    assert out.cost == _bill(25.0)


@pytest.mark.parametrize(
    ("since", "m3"),
    [
        (_NOW_TS - 90 * _DAY_S, 0.6),
        (_NOW_TS - _DAY_S, 30.0),
        # They stopped again.
        (None, 30.0),
        # The midnight after a year that started at 23:58.
        (_NOW_TS - 60 * _DAY_S + 120.0, 0.6),
    ],
)
def test_statistics_younger_than_a_restarted_year_do_not_lower_it(
    since: float | None, m3: float
) -> None:
    """A year that restarted on a low run can be put right by the recorder.

    A meter without a state class has no statistics when that happens, and
    one it is given later starts them then: days the year already counted
    are not in them, on the first answer or on any after it.
    """
    began = _NOW_TS - 60 * _DAY_S
    year = _anchored(30.0, 500.0, recorder_hwm=0.0, started_at=began)
    out = _round(year, reading=530.0, recorder_m3=0.6, recorder_since=since)
    assert out.m3 == m3
    again = _round(out.cycle, reading=530.0, recorder_m3=0.6, recorder_since=since)
    assert again.m3 == pytest.approx(m3)


def test_a_year_the_recorder_lowered_asks_it_once_more() -> None:
    """The frame then agrees with that answer, so nothing else would ask."""
    year = _anchored(30.0, 500.0, recorder_hwm=10.0)
    out = _round(year, reading=530.0, recorder_m3=10.0)
    assert out.m3 == 10.0
    assert out.arbitrate


def test_a_meter_back_from_an_outage_agrees_with_the_recorder() -> None:
    """The gap buys the reading its room, and the recorder is not short.

    Home Assistant carries the running sum forward and attributes the whole
    increase to the bucket where the meter comes back, so the recorder has
    the outage too. What the reading needs is room to be believed, which
    the length of the gap gives it; it does not need the recorder held off,
    and holding it off cost the year its defence against a spike. See
    tests/recorder for the compiler doing this.
    """
    away = _anchored(88.0, 4000.0, recorder_hwm=88.0, away_s=60 * _DAY_S)

    caught_up = _round(away, reading=4128.0, recorder_m3=128.0, elapsed_s=_DAY_S)
    assert caught_up.m3 == 128.0  # the 40 m3 drawn while it was down

    later = _round(caught_up.cycle, reading=4129.0, recorder_m3=129.0)
    assert later.m3 == 129.0


def test_a_refused_reading_does_not_spend_what_the_gap_bought() -> None:
    """Being seen means giving an answer the round could place.

    A meter coming back from an outage often reports a garbage value
    first. Counting that as having been seen restarted the gap, so the
    allowance three months off the air had earned was spent on a reading
    nobody believed, and the one behind it carrying the real catch-up was
    held as a spike.
    """
    away = _anchored(115.9, 430.5, recorder_hwm=115.9, away_s=84 * _DAY_S)

    # Below the frame, so it is a glitch or a swap run and neither places it.
    glitch = _round(away, reading=276.3)
    assert glitch.m3 == 115.9
    assert glitch.cycle.seen_at == away.seen_at  # the gap still stands

    # The real meter follows, carrying the whole outage: 80.8 m3 on top of
    # what the year had, which eighty-four days out of sight covers.
    back = _round(glitch.cycle, reading=627.2, hold_run=glitch.hold_run, run_m3=glitch.run_m3)
    assert back.m3 == pytest.approx(196.7)
    assert back.cycle.seen_at == _NOW_TS  # and now it has been seen


def test_a_recorder_answering_alongside_the_step_still_settles_it() -> None:
    """A step may not vouch for itself against the evidence of its own round.

    Admitting a step this large marks the year as holding water the
    recorder never saw, and the guards read that mark. Reading it in the
    same pass let the step discard the recorder answer that arrived with
    it, which is the one thing that separates a real outage from a spike
    landing after a single missed round. A meter away for one round cannot
    have drawn 96 m3.
    """
    out = _round(
        _anchored(7.3, 2475.7, recorder_hwm=7.3, away_s=_DAY_S),
        reading=2580.2,
        recorder_m3=8.2,
    )

    assert out.m3 == 8.2  # not the 104.5 the reading implies


def test_a_record_from_before_the_correction_is_still_corrected() -> None:
    """The households stuck on a spike today are the ones upgrading into it.

    An older record does not say when the days behind its year began. That
    may not keep a recorder that has them all from correcting it, nor let
    one whose days begin in June take the spring off.
    """
    from custom_components.be_water_prices.coordinator_store import _cycle_from_record

    cycle = _cycle_from_record(
        {
            "meter": _METER,
            "year": _YEAR,
            "m3": 90.0,
            "cost": _bill(90.0),
            "offset_m3": 100.0,
            "basis": _BASIS,
        }
    )
    assert cycle is not None

    june = _JAN_1 + 160 * _DAY_S
    assert _round(cycle, reading=140.2, recorder_m3=40.2, recorder_since=june).m3 == 90.0

    out = _round(cycle, reading=140.2, recorder_m3=40.2)
    assert out.m3 == 40.2
    assert out.cost == _bill(40.2)


def test_a_swap_leaves_the_old_meter_s_history_behind() -> None:
    """The year restarts on a register with nothing behind it.

    What the recorder reported for the old meter says nothing about the
    new one. Carried over, the high-water mark would refuse every later
    answer as a database that had lost the year.
    """
    cycle = _anchored(128.0, 4000.0, recorder_hwm=88.0, recorder_since=_JAN_1)
    hold_run = 0
    hold_span_s = 0.0
    run_m3: float | None = None
    high_m3: float | None = 4128.0
    out = None
    for _ in range(3):
        out = _round(
            cycle,
            reading=0.0,
            hold_run=hold_run,
            hold_span_s=hold_span_s,
            run_m3=run_m3,
            elapsed_s=400.0,
            high_m3=high_m3,
            recorder_ok=None,
        )
        cycle = out.cycle
        hold_run, hold_span_s, run_m3, high_m3 = (
            out.hold_run,
            out.hold_span_s,
            out.run_m3,
            out.high_m3,
        )

    assert out is not None
    assert out.swapped is True
    assert out.m3 == 0.0
    assert out.cycle.recorder_hwm is None
    assert out.cycle.recorder_since == out.cycle.started_at == _NOW_TS
