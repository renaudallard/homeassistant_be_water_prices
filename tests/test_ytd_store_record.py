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

"""A YTD Store file nobody can read costs one fresh cycle, not the entry."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.be_water_prices.const import (
    CONF_CONSUMPTION_M3_PER_YEAR,
    CONF_UTILITY,
    CONF_WATER_METER_SENSOR,
    DOMAIN,
)
from custom_components.be_water_prices.coordinator import WaterCoordinator
from custom_components.be_water_prices.coordinator_store import (
    _YTD_STORE_MINOR_VERSION,
    _cycle_from_record,
    _migrate_cycle_to_v2,
)
from custom_components.be_water_prices.providers.base import WaterExtractor, WaterTariff
from custom_components.be_water_prices.ytd_fold import _YtdCycle
from tests.harness import MockConfigEntry
from tests.test_ha_coordinator import _fresh_tariff


async def _fetch(_session: Any) -> WaterTariff:
    return _fresh_tariff()


@pytest.mark.parametrize(
    "record",
    [
        {
            "meter": "sensor.water_meter",
            "year": 2026,
            "m3": "twenty",
            "cost": 1.0,
            "offset_m3": 80.0,
        },
        {"meter": "sensor.water_meter", "year": 2026, "m3": [20.0], "cost": 1.0, "offset_m3": 80.0},
        {"meter": ["sensor.water_meter"], "year": 2026, "m3": 20.0, "cost": 1.0, "offset_m3": 80.0},
        {"meter": "sensor.water_meter", "year": "2026", "m3": 20.0, "cost": 1.0, "offset_m3": 80.0},
        ["not", "a", "record"],
    ],
)
async def test_a_malformed_record_starts_a_fresh_cycle(
    hass: HomeAssistant, hass_storage: dict[str, Any], caplog: Any, record: Any
) -> None:
    hass.states.async_set("sensor.water_meter", "100")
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
    hass_storage[f"{DOMAIN}.{entry.entry_id}.ytd"] = {
        "version": 1,
        "minor_version": _YTD_STORE_MINOR_VERSION,
        "data": record,
    }
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(20.0, 0.0, None)),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert "starting a fresh one" in caplog.text
    assert entry.runtime_data.data.ytd_consumption_m3 == 20.0


def test_a_record_written_before_the_new_keys_can_still_be_corrected() -> None:
    """An upgrading install has to get the fix, or nobody does.

    Nothing in an older record may stand in the way of the correction: a
    year sitting on a spike today is exactly what it was written for. What
    such a record does lack is the day its year began by the recorder. That
    is 1 January, unless the year restarted since.
    """
    old = _cycle_from_record(
        {"meter": "sensor.water_meter", "year": 2026, "m3": 40.0, "offset_m3": 1000.0}
    )
    assert old is not None
    assert old.recorder_hwm is None
    assert old.seen_at is None
    assert old.started_at is None
    assert old.recorder_since == datetime(2026, 1, 1, tzinfo=UTC).timestamp()

    restarted = _cycle_from_record(
        {
            "meter": "sensor.water_meter",
            "year": 2026,
            "m3": 4.0,
            "offset_m3": 0.0,
            "started_at": 1_759_000_000.0,
        }
    )
    assert restarted is not None
    assert restarted.recorder_since is None

    # A newer one says when, or that no answer has yet.
    unanswered = _cycle_from_record(
        {
            "meter": "sensor.water_meter",
            "year": 2026,
            "m3": 40.0,
            "offset_m3": 1000.0,
            "recorder_since": None,
        }
    )
    assert unanswered is not None
    assert unanswered.recorder_since is None


async def test_an_older_record_has_the_recorder_asked_once(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """For the day its days begin, since the meter alone drives the year.

    The meter was bought in June. Taken for a year since 1 January, a misread
    of it would stand until the next one.
    """
    year = dt_util.now().year
    june = datetime(year, 6, 9, 22, tzinfo=UTC).timestamp()
    hass.states.async_set("sensor.water_meter", "30.2")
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
    hass_storage[f"{DOMAIN}.{entry.entry_id}.ytd"] = {
        "version": 1,
        "minor_version": _YTD_STORE_MINOR_VERSION,
        "data": {"meter": "sensor.water_meter", "year": year, "m3": 30.0, "offset_m3": 0.0},
    }
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(30.0, 0.0, june)),
        ) as recorder,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator._ytd.recorder_since == june
        assert coordinator.data.ytd_consumption_m3 == pytest.approx(30.2)

        asked = recorder.await_count
        await coordinator._compute_ytd(_fresh_tariff())
        assert recorder.await_count == asked


@pytest.mark.parametrize("arbitrate", [True, False, None])
async def test_what_was_left_to_ask_the_recorder_is_asked_after_a_restart(
    arbitrate: bool | None,
) -> None:
    """A step taken on sight, or a meter that was replaced. An older record
    does not say, and has it asked once."""
    record = {"meter": "sensor.water_meter", "year": 2026, "m3": 45.0, "offset_m3": 1000.0}
    if arbitrate is not None:
        record["arbitrate"] = arbitrate
    coordinator = WaterCoordinator.__new__(WaterCoordinator)
    coordinator._store = AsyncMock()
    coordinator._store.async_load.return_value = record
    await coordinator.async_load_ytd_state()
    assert coordinator._ytd_arbitrate is (arbitrate is not False)


@pytest.mark.parametrize("stepped", [True, False])
async def test_a_step_waits_for_its_hour_again_after_a_restart(stepped: bool) -> None:
    """The hours Home Assistant was down for are compiled after it starts,
    and the step of the day before may have come in one of them."""
    now = dt_util.utcnow().timestamp()
    coordinator = WaterCoordinator.__new__(WaterCoordinator)
    coordinator._store = AsyncMock()
    coordinator._store.async_load.return_value = {
        "meter": "sensor.water_meter",
        "year": 2026,
        "m3": 45.0,
        "offset_m3": 1000.0,
        "recorder_since": 1_767_222_000.0,
        "stepped_at": now - 86400.0 if stepped else None,
    }
    await coordinator.async_load_ytd_state()
    assert coordinator._ytd.step_uncompiled(now + 60.0) is stepped


def test_the_new_keys_round_trip_through_the_record() -> None:
    cycle = _cycle_from_record(
        {
            "meter": "sensor.water_meter",
            "year": 2026,
            "m3": 40.0,
            "offset_m3": 1000.0,
            "recorder_hwm": 39.5,
            "recorder_since": 1_758_000_000.0,
            "stepped_at": 1_759_900_000.0,
            "seen_at": 1_760_000_000.0,
            "started_at": 1_759_000_000.0,
        }
    )
    assert cycle is not None
    assert cycle.recorder_hwm == 39.5
    assert cycle.recorder_since == 1_758_000_000.0
    assert cycle.stepped_at == 1_759_900_000.0
    assert cycle.seen_at == 1_760_000_000.0
    assert cycle.started_at == 1_759_000_000.0


def test_a_saved_record_holds_everything_the_cycle_does() -> None:
    """The coordinator writes the record key by key, and the migration carries
    it key by key, so a field added to the cycle is lost unless both know it."""
    cycle = _YtdCycle(
        meter="sensor.water_meter",
        year=2026,
        m3=40.0,
        cost=80.0,
        offset_m3=1000.0,
        basis="b",
        recorder_hwm=39.5,
        recorder_since=1_758_000_000.0,
        stepped_at=1_759_900_000.0,
        seen_at=1_760_000_000.0,
        started_at=1_759_000_000.0,
    )
    coordinator = WaterCoordinator.__new__(WaterCoordinator)
    coordinator._ytd, coordinator._ytd_card, coordinator._ytd_arbitrate = cycle, None, True
    record = coordinator._cycle_state()
    assert all(record[key] is not None for key in asdict(cycle))
    migrated = _migrate_cycle_to_v2(record)
    assert _cycle_from_record(migrated) == cycle
    assert migrated["arbitrate"] is True


def test_when_the_meter_was_last_seen_survives_a_restart() -> None:
    """The gap that matters most is the one no in-process clock survives.

    The step bound is scaled by how long the meter has been out of sight,
    and Home Assistant being down is the longest such gap there is. Only a
    stamp on the record can measure it, so it is written and read back.
    """
    base = {"meter": "sensor.water_meter", "year": 2026, "m3": 40.0, "offset_m3": 1000.0}

    kept = _cycle_from_record({**base, "seen_at": 1_760_000_000.0})
    assert kept is not None
    assert kept.seen_at == 1_760_000_000.0

    # A record from before the stamp says nothing about when the meter was
    # last seen, and the honest reading of that is no gap rather than one
    # of unknown length handed over for free.
    silent = _cycle_from_record(base)
    assert silent is not None
    assert silent.seen_at is None

    assert _cycle_from_record({**base, "seen_at": "recently"}) is None


def test_a_recorder_high_water_mark_that_is_not_a_number_is_refused() -> None:
    """The same rule the other figures follow: unreadable means re-bootstrap."""
    assert (
        _cycle_from_record(
            {"meter": "sensor.water_meter", "year": 2026, "m3": 40.0, "recorder_hwm": "lots"}
        )
        is None
    )


def test_a_stored_figure_past_any_float_is_refused() -> None:
    """The file is in .storage where anyone can edit it. An integer of 309
    digits or more made the finiteness check itself raise OverflowError,
    out of the setup, at every attempt, where a bad record costs a read."""
    import json

    from custom_components.be_water_prices.coordinator_store import (
        _cycle_from_record,
        _metered_from_record,
    )

    huge = "1" + "0" * 400
    cycle = json.loads(f'{{"meter": "sensor.water_meter", "year": 2026, "m3": {huge}}}')
    assert _cycle_from_record(cycle) is None
    days = json.loads(
        f'{{"meter": "sensor.water_meter", "read_on": "2026-11-01", "days": {{"2026-10-31": {huge}}}}}'
    )
    assert _metered_from_record(days) is None


@pytest.mark.parametrize("stamp", [1_767_222_000_000.0, -1e300, 1e18])
def test_a_start_no_date_can_be_made_of_is_refused(stamp: float) -> None:
    """It raised out of every refresh when the sensors asked for their reset."""
    base = {"meter": "sensor.water_meter", "year": 2026, "m3": 40.0, "offset_m3": 1000.0}
    assert _cycle_from_record({**base, "started_at": stamp}) is None
