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

"""A refresh that outlives its entry must not re-create the stale Repair."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.be_water_prices.const import (
    CONF_CARD_ARCHIVE,
    CONF_CONSUMPTION_M3_PER_YEAR,
    CONF_POSTCODE,
    CONF_UTILITY,
    CONF_WATER_METER_SENSOR,
    DOMAIN,
)
from custom_components.be_water_prices.coordinator import WaterCoordinator, entry_coordinator
from custom_components.be_water_prices.meter_reads import RecorderUnavailable
from custom_components.be_water_prices.providers.base import (
    ExtractorError,
    WaterExtractor,
    WaterTariff,
)
from tests import let_the_fetch_interval_pass
from tests.harness import (
    MockConfigEntry,
    async_fire_time_changed,
    open_repair,
    stop_in_company,
)
from tests.test_ha_coordinator import _fresh_tariff, _this_years_card

_GET = "custom_components.be_water_prices.coordinator.get"
_YTD = "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3"
_FULL_YEAR = "custom_components.be_water_prices.coordinator_meter._recorder_full_year_m3"


# A daily utility meter, whose water is read from the recorder alone: by every
# refresh, and in between every hour.
_DAILY = {"next_reset": "2100-01-01T00:00:00+00:00"}


def _read(coordinator: WaterCoordinator, by: str) -> asyncio.Task[None]:
    """A read of the meter under way: a refresh, which Home Assistant cancels
    with the entry, or the hourly read, which it does not."""
    if by == "hourly read":
        return asyncio.ensure_future(coordinator._async_hourly_read(dt_util.utcnow()))
    let_the_fetch_interval_pass(coordinator)
    return asyncio.ensure_future(coordinator.async_refresh())


def _metered_entry(
    hass: HomeAssistant, attributes: dict[str, str] | None = None
) -> MockConfigEntry:
    hass.states.async_set("sensor.water_meter", "100", attributes)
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
    return entry


def _extractor(fetch: Any) -> WaterExtractor:
    return WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=fetch)


async def test_no_repair_card_for_an_entry_that_is_no_longer_loaded(hass: HomeAssistant) -> None:
    """A refresh can land while the entry is being unloaded, and is cancelled only after."""

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=None),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        stale = replace(coordinator.data, snapshot_stale=True)

        # Loaded: the card is raised, as before.
        coordinator._sync_repair_issue(stale)
        registry = ir.async_get(hass)
        assert registry.async_get_issue(DOMAIN, coordinator.stale_issue_id) is not None
        registry.async_delete(DOMAIN, coordinator.stale_issue_id)

        # Gone: a late refresh must not bring it back.
        entry.mock_state(hass, ConfigEntryState.NOT_LOADED)
        coordinator._sync_repair_issue(stale)
        assert registry.async_get_issue(DOMAIN, coordinator.stale_issue_id) is None

        # The state above was only pretended, so unload for real: the
        # coordinator's refresh timer is still armed and would outlive the
        # test.
        entry.mock_state(hass, ConfigEntryState.LOADED)
        assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("by", ["refresh", "hourly read"])
async def test_a_late_read_does_not_write_the_store_of_a_removed_entry(
    hass: HomeAssistant, hass_storage: dict[str, Any], by: str
) -> None:
    """Removal deletes the YTD file; a read of the meter in flight brought it back."""
    asked, gate = asyncio.Event(), asyncio.Event()
    m3 = 20.0

    async def _recorder(*_args: Any, **_kwargs: Any) -> tuple[float, float, None]:
        if m3 > 20.0:
            asked.set()
            await gate.wait()
        return m3, 0.0, None

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    entry = _metered_entry(hass, _DAILY)
    store_key = f"{DOMAIN}.{entry.entry_id}.ytd"
    with patch(_GET, return_value=_extractor(_fetch)), patch(_YTD, new=_recorder):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert store_key in hass_storage

        m3 = 27.0
        read = _read(entry.runtime_data, by)
        await asked.wait()
        assert await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        assert store_key not in hass_storage

        gate.set()
        await read
        await hass.async_block_till_done()

    assert store_key not in hass_storage


@pytest.mark.parametrize("by", ["refresh", "hourly read"])
async def test_a_late_read_does_not_raise_the_projection_card_after_unload(
    hass: HomeAssistant, by: str
) -> None:
    """The stale card was gated in the previous round; the projection card was not."""
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def _full_year(_hass: Any, _meter: str, _year: int, **_kwargs: Any) -> float | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            # Leaves the memo unset, so the next read asks again.
            raise RecorderUnavailable("db busy")
        entered.set()
        await release.wait()
        return 131.0

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    entry = _metered_entry(hass, _DAILY)
    with (
        patch(_GET, return_value=_extractor(_fetch)),
        patch(_YTD, new=AsyncMock(return_value=(20.0, 0.0, None))),
        patch(_FULL_YEAR, new=_full_year),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

        read = _read(coordinator, by)
        await asyncio.wait_for(entered.wait(), 5)
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert entry.state is ConfigEntryState.NOT_LOADED
        release.set()
        await read
        await hass.async_block_till_done()

    assert ir.async_get(hass).async_get_issue(DOMAIN, coordinator.projection_issue_id) is None


async def test_a_setup_that_fails_after_the_first_refresh_takes_its_cards_down(
    hass: HomeAssistant,
) -> None:
    """The failed-setup path forgot the coordinator but left both cards behind."""
    yesterday = date.today() - timedelta(days=1)

    async def _stale(_session: Any) -> WaterTariff:
        return replace(_fresh_tariff(), valid_until=yesterday)

    entry = _metered_entry(hass)
    with (
        patch(_GET, return_value=_extractor(_stale)),
        patch(_YTD, new=AsyncMock(return_value=(20.0, 0.0, None))),
        patch(_FULL_YEAR, new=AsyncMock(return_value=131.0)),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", side_effect=RuntimeError("boom")
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is False
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR

    registry = ir.async_get(hass)
    assert registry.async_get_issue(DOMAIN, f"snapshot_stale_{entry.entry_id}") is None
    assert registry.async_get_issue(DOMAIN, f"projection_outdated_{entry.entry_id}") is None


async def test_the_coordinator_a_reload_replaced_no_longer_raises_cards(
    hass: HomeAssistant,
) -> None:
    """After a reload the entry is loaded again, but with another coordinator."""

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    with (
        patch(_GET, return_value=_extractor(_fetch)),
        patch(_YTD, new=AsyncMock(return_value=None)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        previous = entry.runtime_data
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data is not previous

        previous._sync_repair_issue(replace(previous.data, snapshot_stale=True))
    assert ir.async_get(hass).async_get_issue(DOMAIN, previous.stale_issue_id) is None


async def test_the_coordinator_a_reload_replaced_leaves_the_new_cards_up(
    hass: HomeAssistant,
) -> None:
    """The operator and meter cards share their id with the successor's.

    A late refresh on the retired coordinator took both down right after
    the new one had raised them.
    """

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    async def _discover(_hass: HomeAssistant, _ours: Any = ()) -> tuple[str | None, int]:
        return "sensor.hot_water", 2

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Pidpa",
        data={CONF_UTILITY: "pidpa"},
        # 2100 is Deurne, which resolves to Water-link.
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80, CONF_POSTCODE: "2100"},
        unique_id=f"{DOMAIN}_pidpa",
    )
    entry.add_to_hass(hass)
    from custom_components.be_water_prices.providers import get as real_get

    fake = WaterExtractor(id="pidpa", label="Pidpa", region="flanders", fetch=_fetch)

    def _get(utility_id: str) -> WaterExtractor:
        return fake if utility_id == "pidpa" else real_get(utility_id)

    with (
        patch(_GET, new=_get),
        patch(
            "custom_components.be_water_prices.coordinator_meter._discover_energy_water_meter",
            new=_discover,
        ),
        patch(_YTD, new=AsyncMock(return_value=None)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        previous = entry.runtime_data
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data is not previous

        registry = ir.async_get(hass)
        assert registry.async_get_issue(DOMAIN, previous.operator_issue_id) is not None
        assert registry.async_get_issue(DOMAIN, previous.several_meters_issue_id) is not None

        previous._sync_operator_issue()
        await previous.async_resolve_meter_entity()
        assert registry.async_get_issue(DOMAIN, previous.operator_issue_id) is not None
        assert registry.async_get_issue(DOMAIN, previous.several_meters_issue_id) is not None

        # Nor may it raise them on its own.
        registry.async_delete(DOMAIN, previous.operator_issue_id)
        registry.async_delete(DOMAIN, previous.several_meters_issue_id)
        previous._sync_operator_issue()
        await previous.async_resolve_meter_entity()
        assert registry.async_get_issue(DOMAIN, previous.operator_issue_id) is None
        assert registry.async_get_issue(DOMAIN, previous.several_meters_issue_id) is None


async def test_a_replaced_coordinator_does_not_follow_the_new_meter(
    hass: HomeAssistant,
) -> None:
    """A refresh that landed while its entry was unloaded resolved the meter
    and subscribed the old coordinator to it."""
    hass.states.async_set("sensor.meter_a", "100")
    hass.states.async_set("sensor.meter_b", "500")
    gate = asyncio.Event()
    calls = 0

    async def _fetch(_session: Any) -> WaterTariff:
        nonlocal calls
        calls += 1
        if calls == 2:
            await gate.wait()
        return _fresh_tariff()

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80, CONF_WATER_METER_SENSOR: "sensor.meter_a"},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    with (
        patch(_GET, return_value=_extractor(_fetch)),
        patch(_YTD, new=AsyncMock(return_value=(20.0, 0.0, None))),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        old = entry.runtime_data

        # The button is pressed, with a slow fetch.
        refresh = _read(old, "refresh")
        for _ in range(6):
            await asyncio.sleep(0)
        assert calls == 2 and not gate.is_set()

        # Meanwhile the meter is changed in Options: the listener reloads, and
        # the fetch lands while the entry is unloaded.
        save = old.async_save_last_good
        followed = []

        async def _save_once_it_landed() -> None:
            gate.set()
            await refresh
            followed.append(old._meter_unsub)
            await save()

        options = {CONF_CONSUMPTION_M3_PER_YEAR: 80, CONF_WATER_METER_SENSOR: "sensor.meter_b"}
        with patch.object(old, "async_save_last_good", _save_once_it_landed):
            hass.config_entries.async_update_entry(entry, options=options)
            for _ in range(300):
                if (
                    entry.state is ConfigEntryState.LOADED
                    and getattr(entry, "runtime_data", None) is not old
                ):
                    break
                await asyncio.sleep(0.01)
        assert entry.runtime_data is not old
        assert old._meter_entity_id == "sensor.meter_b"
        assert followed == [None], "the replaced coordinator subscribed to the new meter"


async def test_the_replaced_coordinator_is_retired_while_the_new_setup_runs(
    hass: HomeAssistant,
) -> None:
    """Read from the entry's state alone, the old coordinator still owned the entry
    while the reload's new setup was in progress and the entry not yet handed the
    new one."""
    setup, asked, gate = asyncio.Event(), asyncio.Event(), asyncio.Event()
    fetches = 0
    m3 = 20.0

    async def _fetch(_session: Any) -> WaterTariff:
        nonlocal fetches
        fetches += 1
        if fetches > 1:
            await setup.wait()
        return _fresh_tariff()

    async def _recorder(*_args: Any, **_kwargs: Any) -> tuple[float, float, None]:
        if m3 > 20.0:
            asked.set()
            await gate.wait()
        return m3, 0.0, None

    entry = _metered_entry(hass, _DAILY)
    with patch(_GET, return_value=_extractor(_fetch)), patch(_YTD, new=_recorder):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        old = entry.runtime_data

        m3 = 27.0
        read = _read(old, "hourly read")
        await asked.wait()
        reload = hass.loop.create_task(hass.config_entries.async_reload(entry.entry_id))
        for _ in range(300):
            if fetches == 2:
                break
            await asyncio.sleep(0.01)
        assert fetches == 2
        assert entry.state is ConfigEntryState.SETUP_IN_PROGRESS
        assert entry_coordinator(entry) is None
        assert not old._owns_the_entry()

        # The old read lands inside the window: no owner save, no card.
        gate.set()
        await read
        assert old._cycle_dirty
        old._sync_repair_issue(replace(old.data, snapshot_stale=True))
        assert ir.async_get(hass).async_get_issue(DOMAIN, old.stale_issue_id) is None
        setup.set()
        await reload
        await hass.async_block_till_done()


def _stale_on(stale: dict[str, bool]) -> Any:
    async def _fetch(_session: Any) -> WaterTariff:
        # A card of last year is not stale before 31 March, whatever it says.
        card = _this_years_card()
        if stale["on"]:
            return replace(card, valid_until=date.today() - timedelta(days=1))
        return card

    return _fetch


@pytest.mark.parametrize("still_stale", [True, False])
async def test_a_reload_leaves_the_repair_cards_to_its_first_refresh(
    hass: HomeAssistant, still_stale: bool
) -> None:
    """Saving the options reloads the entry. Deleting the cards at the
    unload lost the user's choice to ignore one, and the first refresh of
    the new setup raised it afresh: the cards stay through the unload, and
    that refresh deletes one that no longer holds."""
    stale = {"on": True}
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    registry = ir.async_get(hass)
    issue_id = f"snapshot_stale_{entry.entry_id}"
    with (
        patch(_GET, return_value=_extractor(_stale_on(stale))),
        patch(_YTD, new=AsyncMock(return_value=None)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert registry.async_get_issue(DOMAIN, issue_id) is not None
        registry.async_ignore(DOMAIN, issue_id, True)
        stale["on"] = still_stale
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        issue = registry.async_get_issue(DOMAIN, issue_id)
        if still_stale:
            assert issue is not None and issue.dismissed_version is not None
        else:
            assert issue is None
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_stop_during_the_first_refresh_leaves_the_repair_cards(
    hass: HomeAssistant,
) -> None:
    """Stopped with the refresh alone, the setup went on as if the utility were
    down: it deleted the cards, and the next start raised one afresh that the
    user had ignored."""
    entry = _metered_entry(hass)
    issue_id = f"snapshot_stale_{entry.entry_id}"
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="snapshot_stale",
    )
    fetching = asyncio.Event()

    async def _fetch(_session: Any) -> WaterTariff:
        fetching.set()
        await asyncio.Event().wait()
        raise AssertionError("nothing ends this fetch")

    with patch(_GET, return_value=_extractor(_fetch)):
        hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        await fetching.wait()
        await stop_in_company(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None


@pytest.mark.parametrize(
    ("meanwhile", "fetched", "answer"),
    [
        ("options", "stale", ("utility_late", "VIVAQUA")),
        ("options", "fresh", None),
        ("options", "nothing", ("still_stale", "VIVAQUA")),
        ("another operator", "stale", ("utility_late", "PIDPA")),
        ("another operator", "fresh", None),
        ("another operator", "nothing", None),
        ("remove", "fresh", None),
        ("disable", "fresh", None),
        ("unload fails", "stale", ("utility_late", "VIVAQUA")),
        ("unload fails", "fresh", None),
        ("stop", "stale", ("still_stale", "VIVAQUA")),
    ],
)
async def test_a_retry_says_the_card_stays_only_when_it_does(
    hass: HomeAssistant, meanwhile: str, fetched: str, answer: tuple[str, str] | None
) -> None:
    """The entry can be set up again while the retry fetches, which ends that
    fetch, or go. Judged by the tariff held before, the retry then said that
    the card stays although the new setup had deleted it, or it had gone with
    the entry, named the operator the entry had been moved from, and called a
    fetch that was cut short one that worked."""
    stale, answers = {"on": True}, True
    card = _stale_on(stale)
    gate, asked = asyncio.Event(), asyncio.Event()
    gate.set()

    def _get(utility: str) -> WaterExtractor:
        async def _fetch(session: Any) -> WaterTariff:
            asked.set()
            await gate.wait()
            if not answers:
                raise ExtractorError("HTTP 503 from upstream")
            return replace(await card(session), utility=utility)

        return replace(_extractor(_fetch), id=utility, label=utility.upper())

    entry = _metered_entry(hass)
    issue_id = f"snapshot_stale_{entry.entry_id}"
    assert await async_setup_component(hass, "repairs", {})
    flows = repairs_flow_manager(hass)
    with (
        patch(_GET, side_effect=_get),
        patch(_YTD, new=AsyncMock(return_value=(20.0, 0.0, None))),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        form = await open_repair(hass, issue_id)
        gate.clear()
        asked.clear()
        retry = hass.async_create_task(flows.async_configure(form["flow_id"], {}))
        await asked.wait()
        stale["on"], answers = fetched == "stale", fetched != "nothing"
        if meanwhile in ("options", "another operator"):
            if meanwhile == "options":
                options = {**entry.options, CONF_CONSUMPTION_M3_PER_YEAR: 90}
                hass.config_entries.async_update_entry(entry, options=options)
            else:
                hass.config_entries.async_update_entry(entry, data={CONF_UTILITY: "pidpa"})
            while entry.state is not ConfigEntryState.SETUP_IN_PROGRESS:
                await asyncio.sleep(0)
        elif meanwhile == "remove":
            await hass.config_entries.async_remove(entry.entry_id)
        elif meanwhile == "disable":
            await hass.config_entries.async_set_disabled_by(
                entry.entry_id, ConfigEntryDisabler.USER
            )
        elif meanwhile == "stop":
            await stop_in_company(hass)
        else:
            with patch.object(hass.config_entries, "async_unload_platforms", return_value=False):
                assert not await hass.config_entries.async_unload(entry.entry_id)
        gate.set()
        result = await retry
        await hass.async_block_till_done()
    if entry.state is ConfigEntryState.FAILED_UNLOAD:
        # Home Assistant leaves its listeners to the next start.
        entry.runtime_data.async_unsub_live_tracking()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    if answer is None:
        assert (result["type"], issue) == ("create_entry", None)
    else:
        assert issue is not None
        said = result["description_placeholders"]["utility"]
        assert (result["type"], result["reason"], said) == ("abort", *answer)


async def test_a_retry_submitted_during_a_setup_waits_for_it(hass: HomeAssistant) -> None:
    """The form can stand open while the options are saved in another tab. The
    entry had no coordinator yet, so nothing was fetched and the retry said
    that the refresh had run and the card stays, which that setup deleted."""
    stale, fetches = {"on": True}, 0
    card, gate = _stale_on(stale), asyncio.Event()
    gate.set()

    async def _fetch(session: Any) -> WaterTariff:
        nonlocal fetches
        fetches += 1
        await gate.wait()
        fetched: WaterTariff = await card(session)
        return fetched

    entry = _metered_entry(hass)
    issue_id = f"snapshot_stale_{entry.entry_id}"
    assert await async_setup_component(hass, "repairs", {})
    flows = repairs_flow_manager(hass)
    with (
        patch(_GET, return_value=_extractor(_fetch)),
        patch(_YTD, new=AsyncMock(return_value=(20.0, 0.0, None))),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        form = await open_repair(hass, issue_id)
        gate.clear()
        stale["on"] = False
        options = {**entry.options, CONF_CONSUMPTION_M3_PER_YEAR: 90}
        hass.config_entries.async_update_entry(entry, options=options)
        while entry.state is not ConfigEntryState.SETUP_IN_PROGRESS:
            await asyncio.sleep(0)
        retry = hass.async_create_task(flows.async_configure(form["flow_id"], {}))
        for _ in range(50):
            await asyncio.sleep(0)
        gate.set()
        assert (await retry)["type"] == "create_entry"
        await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    # The two setups: with the card gone there was nothing left to retry.
    assert fetches == 2


@pytest.mark.parametrize("stop", ["disable", "remove"])
async def test_an_entry_stopped_for_good_takes_its_repair_cards_with_it(
    hass: HomeAssistant, stop: str
) -> None:
    """Disabled or removed, no setup follows to delete the cards."""
    entry = _metered_entry(hass)
    with (
        patch(_GET, return_value=_extractor(_stale_on({"on": True}))),
        patch(_YTD, new=AsyncMock(return_value=(20.0, 0.0, None))),
        patch(_FULL_YEAR, new=AsyncMock(return_value=131.0)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        registry = ir.async_get(hass)
        cards = (f"snapshot_stale_{entry.entry_id}", f"projection_outdated_{entry.entry_id}")
        assert all(registry.async_get_issue(DOMAIN, card) is not None for card in cards)
        if stop == "disable":
            await hass.config_entries.async_set_disabled_by(
                entry.entry_id, ConfigEntryDisabler.USER
            )
        else:
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
    assert all(registry.async_get_issue(DOMAIN, card) is None for card in cards)


async def test_a_meter_dropped_from_the_options_takes_its_projection_card(
    hass: HomeAssistant,
) -> None:
    """The card offers the meter's year: once the reload that drops the
    meter has run its first refresh, there is none to offer."""
    entry = _metered_entry(hass)
    with (
        patch(_GET, return_value=_extractor(_stale_on({"on": False}))),
        patch(_YTD, new=AsyncMock(return_value=(20.0, 0.0, None))),
        patch(_FULL_YEAR, new=AsyncMock(return_value=131.0)),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        registry = ir.async_get(hass)
        card = f"projection_outdated_{entry.entry_id}"
        assert registry.async_get_issue(DOMAIN, card) is not None
        options = {k: v for k, v in entry.options.items() if k != CONF_WATER_METER_SENSOR}
        hass.config_entries.async_update_entry(entry, options=options)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.state is ConfigEntryState.LOADED
        assert registry.async_get_issue(DOMAIN, card) is None
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_postcode_card_a_reconfigure_answered_goes_while_the_utility_is_down(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The card turns on the entry's postcode alone and outlives the reload:
    the first refresh after it deletes one that no longer holds, a refresh
    that serves the held card included."""
    up = {"on": True}

    async def _fetch(_session: Any) -> WaterTariff:
        if not up["on"]:
            raise RuntimeError("HTTP 503")
        return replace(_fresh_tariff(), utility="pidpa")

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Pidpa",
        data={CONF_UTILITY: "pidpa"},
        # 2100 is Deurne, which resolves to Water-link.
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80, CONF_POSTCODE: "2100"},
        unique_id=f"{DOMAIN}_pidpa",
    )
    entry.add_to_hass(hass)
    from custom_components.be_water_prices.providers import get as real_get

    fake = WaterExtractor(id="pidpa", label="Pidpa", region="flanders", fetch=_fetch)

    def _get(utility_id: str) -> WaterExtractor:
        return fake if utility_id == "pidpa" else real_get(utility_id)

    with patch(_GET, new=_get), patch(_YTD, new=AsyncMock(return_value=None)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        registry = ir.async_get(hass)
        card = f"operator_moved_{entry.entry_id}"
        assert registry.async_get_issue(DOMAIN, card) is not None
        # The held card reaches the Store a second after the fetch.
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=5))
        await hass.async_block_till_done()
        assert f"{DOMAIN}.{entry.entry_id}.card" in hass_storage
        up["on"] = False
        options = {k: v for k, v in entry.options.items() if k != CONF_POSTCODE}
        hass.config_entries.async_update_entry(entry, options=options)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.data.last_error
        assert registry.async_get_issue(DOMAIN, card) is None
        assert await hass.config_entries.async_unload(entry.entry_id)


_OF_THE_OPERATOR = ("snapshot_stale", "projection_outdated", "operator_moved")


@pytest.mark.parametrize("picked", [None, "sensor.water_meter"])
async def test_a_first_refresh_that_fails_takes_the_old_operators_cards_down(
    hass: HomeAssistant, picked: str | None
) -> None:
    """A reconfigure reloads the entry, and the unload leaves the cards for the
    next first refresh. With the new operator's site down none came. The one
    about several meters is about no operator, and may have been ignored: only
    picking the meter answers it."""

    async def _down(_session: Any) -> WaterTariff:
        raise ExtractorError("HTTP 503 fetching the tariff page")

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={
            CONF_CONSUMPTION_M3_PER_YEAR: 80,
            CONF_CARD_ARCHIVE: False,
            CONF_WATER_METER_SENSOR: picked,
        },
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    gone = [f"{key}_{entry.entry_id}" for key in _OF_THE_OPERATOR]
    kept = ["snapshot_stale_another"]
    (gone if picked else kept).append(f"several_water_meters_{entry.entry_id}")
    for issue_id in (*gone, *kept):
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="snapshot_stale",
        )
    with patch(_GET, return_value=_extractor(_down)):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    registry = ir.async_get(hass)
    assert not [issue_id for issue_id in gone if registry.async_get_issue(DOMAIN, issue_id)]
    assert all(registry.async_get_issue(DOMAIN, issue_id) for issue_id in kept)
    assert await hass.config_entries.async_unload(entry.entry_id)
