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

"""The refresh service and the refresh button fetch the tariff again now."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Context, CoreState, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.be_water_prices import SERVICE_REFRESH
from custom_components.be_water_prices.const import (
    CONF_CARD_ARCHIVE,
    CONF_UTILITY,
    CONF_WATER_METER_SENSOR,
    DOMAIN,
)
from custom_components.be_water_prices.coordinator import async_settled
from custom_components.be_water_prices.providers.base import ExtractorError, WaterTariff
from tests.harness import async_fire_time_changed, stop_in_company
from tests.test_ha_coordinator import _fresh_tariff, _setup_entry


def _counting_fetch() -> tuple[Any, list[int]]:
    calls = [0]

    async def _fetch(_session: Any) -> WaterTariff:
        calls[0] += 1
        return _fresh_tariff()

    return _fetch, calls


async def test_the_service_refreshes_the_entry_it_names(hass: HomeAssistant) -> None:
    fetch, calls = _counting_fetch()
    entry = await _setup_entry(hass, fetch)
    assert calls[0] == 1

    # Moments after the setup's fetch: the action fetches however recent
    # the last fetch was.
    await hass.services.async_call(
        DOMAIN, SERVICE_REFRESH, {"entry_id": entry.entry_id}, blocking=True
    )
    assert calls[0] == 2
    # Without an entry, every loaded one.
    await hass.services.async_call(DOMAIN, SERVICE_REFRESH, {}, blocking=True)
    assert calls[0] == 3


async def test_the_service_refuses_an_entry_that_is_not_loaded(hass: HomeAssistant) -> None:
    fetch, _calls = _counting_fetch()
    await _setup_entry(hass, fetch)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN, SERVICE_REFRESH, {"entry_id": "no-such-entry"}, blocking=True
        )
    assert err.value.translation_key == "unknown_entry"


async def test_the_button_refreshes_and_stays_pressable(hass: HomeAssistant, freezer: Any) -> None:
    """The button is how an entry whose tariff cannot be read is retried,
    so it stays available while the sensors are not."""
    fail = False
    calls = 0

    async def _fetch(_session: Any) -> WaterTariff:
        nonlocal calls
        calls += 1
        if fail:
            raise ExtractorError("page moved")
        return _fresh_tariff()

    entry = await _setup_entry(hass, _fetch, options={CONF_CARD_ARCHIVE: False})
    button = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_refresh")
    assert button is not None
    assert er.async_get(hass).async_get(button).entity_category == "diagnostic"

    # Nothing held and no archive to fall back on: the refresh fails.
    freezer.tick(timedelta(minutes=15))
    fail = True
    entry.runtime_data._last_good = None
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    await hass.async_block_till_done()
    assert calls == 2
    assert entry.runtime_data.last_update_success is False
    assert hass.states.get(button).state != STATE_UNAVAILABLE

    # Past the quarter of an hour between two presses that fetch.
    freezer.tick(timedelta(minutes=15))
    fail = False
    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    await hass.async_block_till_done()
    assert calls == 3
    assert entry.runtime_data.last_update_success is True


async def test_only_an_administrator_can_call_the_service(
    hass: HomeAssistant, hass_read_only_user: Any, hass_admin_user: Any
) -> None:
    """Every call fetches and parses the tariff again, so a user who is not
    an administrator is refused, read-only or not. An administrator is not,
    and neither is an automation: its actions run with no user, even when an
    event a user fired set it off."""
    fetch, calls = _counting_fetch()
    entry = await _setup_entry(hass, fetch)
    household = await hass.auth.async_create_user("Household", group_ids=[GROUP_ID_USER])
    assert not household.is_admin
    data = {"entry_id": entry.entry_id}
    for user in (hass_read_only_user, household):
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN, SERVICE_REFRESH, data, blocking=True, context=Context(user_id=user.id)
            )
    assert calls[0] == 1
    await hass.services.async_call(
        DOMAIN, SERVICE_REFRESH, data, blocking=True, context=Context(user_id=hass_admin_user.id)
    )
    assert calls[0] == 2
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "triggers": {"trigger": "event", "event_type": "refresh_now"},
                "actions": {"action": f"{DOMAIN}.{SERVICE_REFRESH}", "data": data},
            }
        },
    )
    hass.bus.async_fire("refresh_now", context=Context(user_id=household.id))
    await hass.async_block_till_done()
    assert calls[0] == 3


async def test_the_button_fetches_once_a_quarter_hour(hass: HomeAssistant, freezer: Any) -> None:
    """Any user allowed to press a button can press this one, and it called
    the coordinator's refresh past its debouncer: twenty-five presses ran
    twenty-five fetches. A press within a quarter of an hour of the last
    fetch, the setup's included, is refused, together or one after the
    other, and says when the button can fetch again."""
    freezer.move_to("2026-11-06 10:00:00+01:00")
    fetch, calls = _counting_fetch()
    entry = await _setup_entry(hass, fetch)
    household = await hass.auth.async_create_user("Household", group_ids=[GROUP_ID_USER])
    button = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_refresh")
    assert button is not None

    async def press() -> None:
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": button},
            blocking=True,
            context=Context(user_id=household.id),
        )

    with pytest.raises(ServiceValidationError) as err:
        await press()
    assert err.value.translation_placeholders == {"last": "10:00", "next": "10:15"}
    assert calls[0] == 1

    # A fetch begun at 10:15:20 holds the next to 10:30:20, so the time
    # given is 10:31.
    freezer.tick(timedelta(minutes=15, seconds=20))
    presses = await asyncio.gather(*(press() for _ in range(25)), return_exceptions=True)
    refused = [p for p in presses if isinstance(p, ServiceValidationError)]
    assert len(refused) == 24
    assert {p.translation_key for p in refused} == {"refresh_pressed_recently"}
    assert refused[0].translation_placeholders == {"last": "10:15", "next": "10:31"}
    assert calls[0] == 2
    freezer.tick(timedelta(minutes=14))
    with pytest.raises(ServiceValidationError):
        await press()
    freezer.tick(timedelta(minutes=1))
    await press()
    assert calls[0] == 3


@pytest.mark.fetch_pacing
async def test_update_entity_fetches_once_a_quarter_hour(hass: HomeAssistant, freezer: Any) -> None:
    """Any user who may control an entity can have Home Assistant update it,
    which refreshed the coordinator as soon as its debouncer's ten seconds
    had passed, and every refresh fetched. Within a quarter of an hour of a
    fetch a refresh fetches nothing; the daily tick, a day after the last
    refresh, fetches as it did."""
    fetch, calls = _counting_fetch()
    entry = await _setup_entry(hass, fetch)
    assert await async_setup_component(hass, "homeassistant", {})
    household = await hass.auth.async_create_user("Household", group_ids=[GROUP_ID_USER])
    sensor = next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == "sensor"
    )

    async def update() -> None:
        await hass.services.async_call(
            "homeassistant",
            "update_entity",
            {"entity_id": sensor},
            blocking=True,
            context=Context(user_id=household.id),
        )
        await hass.async_block_till_done()

    for _ in range(8):
        freezer.tick(timedelta(seconds=11))
        await update()
    assert calls[0] == 1
    freezer.tick(timedelta(minutes=14))
    await update()
    assert calls[0] == 2

    freezer.tick(timedelta(days=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert calls[0] == 3


@pytest.mark.fetch_pacing
async def test_a_held_refresh_leaves_a_failed_one_failed(hass: HomeAssistant, freezer: Any) -> None:
    """A refresh that failed is not marked recovered by one the quarter of an
    hour holds: that one tried nothing, and it read as a recovery, the
    entities available again on what the failed refresh had not replaced."""
    fetch, calls = _counting_fetch()
    entry = await _setup_entry(hass, fetch)
    coordinator = entry.runtime_data
    freezer.tick(timedelta(minutes=15))
    with patch.object(coordinator, "_compute_ytd", side_effect=RuntimeError("fault")):
        await coordinator.async_refresh()
    assert calls[0] == 2
    assert coordinator.last_update_success is False

    freezer.tick(timedelta(minutes=1))
    await coordinator.async_refresh()
    assert calls[0] == 2
    assert coordinator.last_update_success is False

    freezer.tick(timedelta(minutes=14))
    await coordinator.async_refresh()
    assert calls[0] == 3
    assert coordinator.last_update_success is True


class _SlowFetch:
    """Answers the setup at once and every later fetch, with ``error`` if there
    is one, once ``answer`` is set."""

    def __init__(self) -> None:
        self.begun = self.ended = self.cancelled = 0
        self.answer = asyncio.Event()
        self.error: ExtractorError | None = None

    async def __call__(self, _session: Any) -> WaterTariff:
        self.begun += 1
        try:
            if self.begun > 1:
                await self.answer.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        self.ended += 1
        if self.error is not None:
            raise self.error
        return _fresh_tariff()


async def _turns() -> None:
    """Let what is ready run, a fetch that waits for its answer aside."""
    for _ in range(50):
        await asyncio.sleep(0)


_METER = {
    "device_class": "water",
    "state_class": "total_increasing",
    "unit_of_measurement": "m³",
}


async def _entry_and_automation(hass: HomeAssistant, fetch: _SlowFetch, ask: str) -> Any:
    """An entry with a meter, and an automation that refreshes it on the
    refresh_now event, a new event starting it over."""
    hass.states.async_set("sensor.meter", "100", _METER)
    entry = await _setup_entry(hass, fetch, options={CONF_WATER_METER_SENSOR: "sensor.meter"})
    button = er.async_get(hass).async_get_entity_id("button", DOMAIN, f"{entry.entry_id}_refresh")
    action: dict[str, Any] = {
        "button": {"action": "button.press", "target": {"entity_id": button}},
        "service": {"action": f"{DOMAIN}.{SERVICE_REFRESH}"},
        "update_entity": {
            "action": "homeassistant.update_entity",
            "target": {"entity_id": button},
        },
    }[ask]
    assert await async_setup_component(hass, "homeassistant", {})
    automation = {
        "alias": "a",
        "mode": "restart",
        "triggers": {"trigger": "event", "event_type": "refresh_now"},
        "actions": action,
    }
    assert await async_setup_component(hass, "automation", {"automation": automation})
    return entry


@pytest.mark.fetch_pacing
@pytest.mark.parametrize("ask", ["button", "service", "update_entity"])
async def test_a_refresh_outlasts_the_automation_that_asked_for_it(
    hass: HomeAssistant, freezer: Any, ask: str
) -> None:
    """Turned off, reloaded or started over, an automation cancelled the
    refresh it waited for, and Home Assistant marked the entry failed. At the
    meter's next report every sensor went unavailable, for up to a day, and
    for a quarter of an hour a refresh asked for again was held or refused,
    though nothing had been fetched."""
    fetch = _SlowFetch()
    entry = await _entry_and_automation(hass, fetch, ask)
    coordinator = entry.runtime_data
    before = coordinator.data.fetched_at
    freezer.tick(timedelta(minutes=15))
    hass.bus.async_fire("refresh_now")
    await _turns()
    assert (fetch.begun, fetch.ended) == (2, 1)

    # Turned off at once, not when the fetch is done.
    await hass.services.async_call(
        "automation", "turn_off", {"entity_id": "automation.a"}, blocking=True
    )
    assert (fetch.ended, fetch.cancelled) == (1, 0)
    hass.states.async_set("sensor.meter", "100.1", _METER)
    await hass.async_block_till_done()
    cost = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_current_year_cost"
    )
    shown = hass.states.get(cost or "")
    assert shown is not None
    assert shown.state != STATE_UNAVAILABLE

    fetch.answer.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (fetch.begun, fetch.ended) == (2, 2)
    assert coordinator.last_update_success is True
    assert coordinator.data.fetched_at == before + timedelta(minutes=15)
    # It was fetched, so the next quarter of an hour counts from it.
    assert coordinator.fetch_held_for() == timedelta(minutes=15)


@pytest.mark.fetch_pacing
@pytest.mark.parametrize(("ask", "fetches"), [("button", 2), ("service", 3), ("update_entity", 2)])
async def test_an_automation_that_keeps_starting_over_fetches_one_at_a_time(
    hass: HomeAssistant, freezer: Any, ask: str, fetches: int
) -> None:
    """One set off by each report of the meter, on a site slower than those:
    a fetch begun for each and none finished, their PDF readers side by
    side."""
    fetch = _SlowFetch()
    entry = await _entry_and_automation(hass, fetch, ask)
    freezer.tick(timedelta(minutes=15))
    for _ in range(6):
        hass.bus.async_fire("refresh_now")
        await _turns()
        assert (fetch.begun, fetch.cancelled) == (2, 0)

    fetch.answer.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    # The service fetches however recent the last fetch was, so the run left
    # over makes its own once the first is done.
    assert (fetch.begun, fetch.ended, fetch.cancelled) == (fetches, fetches, 0)
    assert entry.runtime_data.last_update_success is True


@pytest.mark.parametrize("ended_by", ["unload", "stop"])
@pytest.mark.parametrize("waited_for", [True, False])
async def test_a_refresh_ends_with_its_entry(
    hass: HomeAssistant, freezer: Any, waited_for: bool, ended_by: str
) -> None:
    """A reload fetches again for itself, and a stop wants nothing fetched any
    more. Whoever waits, for the refresh or for a turn after it, is not
    cancelled with it: an automation goes on to its next step."""
    fetch = _SlowFetch()
    entry = await _setup_entry(hass, fetch)
    freezer.tick(timedelta(minutes=15))
    refresh = hass.async_create_task(entry.runtime_data.async_refresh())
    await _turns()
    if not waited_for:
        refresh.cancel()
        with pytest.raises(asyncio.CancelledError):
            await refresh
    turn = hass.async_create_task(entry.runtime_data.async_fetch_now())
    await _turns()
    assert (fetch.begun, fetch.cancelled) == (2, 0)
    if ended_by == "unload":
        assert await hass.config_entries.async_unload(entry.entry_id)
    else:
        await stop_in_company(hass)
    await turn
    if waited_for:
        await refresh
    assert (fetch.begun, fetch.ended, fetch.cancelled) == (2, 1, 1)


async def test_the_service_ends_once_the_entry_is_set_up_again(hass: HomeAssistant) -> None:
    """A change saved meanwhile ends its fetch. The call returned at the unload,
    with nothing for the next step of an automation to read, or in between
    when another reload was queued, as another operator's first setup does.
    A retry of the stale card waits next to it, without a coordinator yet."""
    fetch = _SlowFetch()
    entry = await _setup_entry(hass, fetch)
    extractor = entry.runtime_data._extractor
    with patch(
        "custom_components.be_water_prices.coordinator.get",
        side_effect=lambda utility: replace(extractor, id=utility),
    ):
        call = hass.async_create_task(
            hass.services.async_call(DOMAIN, SERVICE_REFRESH, {}, blocking=True)
        )
        await _turns()
        states: list[ConfigEntryState] = []
        entry.async_on_state_change(lambda: states.append(entry.state))
        hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_UTILITY: "pidpa"})
        for fetches in (3, 4, 5, 6):
            while fetch.begun < fetches:
                await asyncio.sleep(0)
            await _turns()
            if fetches == 3:
                retry = hass.async_create_task(async_settled(entry))
            assert (fetch.cancelled, call.done(), retry.done()) == (1, False, False)
            if fetches < 6:
                hass.async_create_task(hass.config_entries.async_reload(entry.entry_id))
            # No card of the new operator is held yet, so its first setup
            # fails with its fetch.
            fetch.error = ExtractorError("page moved") if fetches == 3 else None
            fetch.answer.set()
            fetch.answer.clear()
        async with asyncio.timeout(5):
            await asyncio.gather(call, retry)
    assert states.count(ConfigEntryState.SETUP_RETRY) == 1
    assert entry.state is ConfigEntryState.LOADED


async def test_a_first_refresh_that_fails_is_for_home_assistant_to_report(
    hass: HomeAssistant, caplog: Any
) -> None:
    """It warns once that the setup is retried. The coordinator is told to log
    nothing, or there would be an error at every try."""

    async def _fetch(_session: Any) -> WaterTariff:
        raise ExtractorError("HTTP 503 from upstream")

    entry = await _setup_entry(hass, _fetch, loads=False)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


async def test_a_tick_that_falls_due_while_home_assistant_stops_fetches_nothing(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Home Assistant marks the refresh the tick asks for, and skips it then."""
    fetch, calls = _counting_fetch()
    await _setup_entry(hass, fetch)
    hass.set_state(CoreState.stopping)
    freezer.tick(timedelta(days=1, minutes=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert calls[0] == 1
    hass.set_state(CoreState.running)


async def test_an_error_in_a_refresh_reaches_whoever_asked_for_it(
    hass: HomeAssistant, freezer: Any
) -> None:
    """One that is no failed fetch, as from a listener on Home Assistant 2026.2."""
    fetch, _calls = _counting_fetch()
    entry = await _setup_entry(hass, fetch)
    freezer.tick(timedelta(minutes=15))
    broken = patch.object(
        entry.runtime_data, "async_update_listeners", side_effect=RuntimeError("broken")
    )
    with broken, pytest.raises(RuntimeError, match="broken"):
        await entry.runtime_data.async_refresh()
