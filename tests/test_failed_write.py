"""A full or read-only disk: Home Assistant 2027.1 raises the write that
failed, which it only logged before."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError

from custom_components.be_water_prices.const import (
    CONF_CONSUMPTION_M3_PER_YEAR,
    CONF_UTILITY,
    CONF_WATER_METER_SENSOR,
    DOMAIN,
)
from custom_components.be_water_prices.coordinator_store import _ytd_store
from custom_components.be_water_prices.providers.base import (
    WaterExtractor,
    WaterTariff,
    belgian_today,
)
from tests.harness import MockConfigEntry, migrated_entry
from tests.test_ha_coordinator import _fresh_tariff

_METER = "sensor.water_meter"


@pytest.fixture
def entry(hass: HomeAssistant) -> Iterator[MockConfigEntry]:
    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    hass.states.async_set(_METER, "100")
    entry = migrated_entry(
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80, CONF_WATER_METER_SENSOR: _METER},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(20.0, 0.0, None)),
        ),
    ):
        yield entry


def _no_write(err: Exception) -> Any:
    return patch.object(Store, "async_save", new=AsyncMock(side_effect=err))


def _errors(caplog: pytest.LogCaptureFixture) -> set[str]:
    return {
        r.getMessage().split(".")[-1]
        for r in caplog.records
        if r.levelno >= logging.ERROR and r.name.startswith("custom_components.")
    }


@pytest.mark.parametrize(
    "err",
    [WriteError("disk full"), SerializationError("no JSON"), PermissionError("no folder")],
)
async def test_a_setup_that_cannot_write_still_loads(
    hass: HomeAssistant, entry: MockConfigEntry, caplog: pytest.LogCaptureFixture, err: Exception
) -> None:
    with _no_write(err):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.runtime_data.data.ytd_consumption_m3 == 20.0
    assert _errors(caplog) == {f"ytd: {err}", f"metered: {err}"}


@pytest.mark.parametrize("err", [WriteError("disk full"), PermissionError("no folder")])
async def test_a_year_that_cannot_be_written_in_its_new_shape_is_kept(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    err: Exception,
) -> None:
    """Home Assistant writes a record it migrated from inside the load, so
    that write failed the load: a fresh cycle at the recorder's figure, which
    the next tick wrote over the year."""
    key = f"{DOMAIN}.{entry.entry_id}.ytd"
    old = {"meter": _METER, "year": belgian_today().year, "baseline_m3": 60.0, "live_hwm_m3": 100.0}
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": old}
    with _no_write(err):
        assert (await _ytd_store(hass, entry.entry_id).async_load() or {})["m3"] == 40.0
        assert _errors(caplog) == {f"ytd: {err}"}
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.runtime_data.data.ytd_consumption_m3 == 40.0
    assert _errors(caplog) == {f"ytd: {err}", f"metered: {err}"}
    assert hass_storage[key]["data"] is old

    hass.states.async_set(_METER, "105")
    await entry.runtime_data.async_fetch_now()
    await hass.async_block_till_done()
    assert hass_storage[key]["minor_version"] == 2
    assert hass_storage[key]["data"]["m3"] == 45.0


async def test_a_year_that_cannot_be_read_is_not_taken_for_none(
    hass: HomeAssistant, entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """The same error out of the read, with no record in hand."""
    with patch.object(Store, "async_load", new=AsyncMock(side_effect=PermissionError("no"))):
        with pytest.raises(PermissionError):
            await _ytd_store(hass, entry.entry_id).async_load()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert any("could not load the YTD cycle" in r.getMessage() for r in caplog.records)
    assert entry.runtime_data.data.ytd_consumption_m3 == 20.0


async def test_a_refresh_that_cannot_write_keeps_the_sensors_and_tries_again(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator, key = entry.runtime_data, f"{DOMAIN}.{entry.entry_id}.ytd"
    before = hass_storage[key]["data"]

    hass.states.async_set(_METER, "105")
    with _no_write(WriteError("disk full")):
        await coordinator.async_fetch_now()
        await hass.async_block_till_done()
    assert coordinator.last_update_success
    assert hass.states.get("sensor.vivaqua_year_to_date_consumption").state == "25.0"
    assert _errors(caplog) == {"ytd: disk full"}
    assert hass_storage[key]["data"] == before

    await coordinator.async_fetch_now()
    await hass.async_block_till_done()
    assert hass_storage[key]["data"] != before


async def test_a_reading_during_a_write_is_written_later(
    hass: HomeAssistant, hass_storage: dict[str, Any], entry: MockConfigEntry
) -> None:
    """The write that went well is not the one of that reading."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator, save = entry.runtime_data, Store.async_save

    async def _draw_meanwhile(store: Any, data: Any) -> None:
        await save(store, data)
        if store.key.endswith(".ytd"):
            hass.states.async_set(_METER, "110")
            await hass.async_block_till_done()

    hass.states.async_set(_METER, "105")
    await hass.async_block_till_done()
    with patch.object(Store, "async_save", new=_draw_meanwhile):
        await coordinator.async_save_ytd_state()
    assert coordinator._cycle_dirty


async def test_an_entry_that_cannot_write_unloads_and_sets_up_again(
    hass: HomeAssistant, entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """Home Assistant left it as failed to unload until its next restart."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hass.states.async_set(_METER, "105")
    await hass.async_block_till_done()
    with _no_write(WriteError("disk full")):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert _errors(caplog) >= {"ytd: disk full", "card: disk full"}


@pytest.mark.parametrize("name", ["ytd", "metered", "card"])
async def test_a_removal_waits_for_the_write_under_way(
    hass: HomeAssistant, entry: MockConfigEntry, name: str
) -> None:
    """Home Assistant cancels the refresh after the unload, but not the thread
    writing its file: that landed after the removal and brought the file back."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator, write, remove = entry.runtime_data, Store._async_write_data, Store.async_remove
    begun, go, order = threading.Event(), threading.Event(), []

    def _thread() -> None:
        begun.set()
        go.wait(10)
        order.append("written")

    async def _slow_write(store: Any, data: Any) -> None:
        if store.key.endswith(f".{name}") and not begun.is_set():
            await hass.async_add_executor_job(_thread)
        await write(store, data)

    async def _remove(store: Any) -> None:
        if store.key.endswith(f".{name}"):
            order.append("removed")
        await remove(store)

    hass.states.async_set(_METER, "105")
    coordinator._metered = None
    with (
        patch.object(Store, "_async_write_data", new=_slow_write),
        patch.object(Store, "async_remove", new=_remove),
    ):
        refresh = hass.async_create_task(coordinator.async_fetch_now())
        async with asyncio.timeout(10):
            while not begun.is_set():
                await asyncio.sleep(0.001)
        removal = hass.async_create_task(hass.config_entries.async_remove(entry.entry_id))
        await asyncio.wait({removal}, timeout=0.3)
        go.set()
        await removal
        await asyncio.wait({refresh})
        await hass.async_block_till_done()
    assert order == ["written", "removed"]
