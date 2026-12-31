"""The Home Assistant test helpers, from whichever harness is installed.

Home Assistant ships its own harness, pytest-homeassistant, from 2026.11 on,
and pytest-homeassistant-custom-component stops at 2026.10. The suite runs on
the release hacs.json names and on a current one, so the tests take the
helpers from here rather than from either package.
"""

import asyncio
from typing import Any

from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant

from custom_components.be_water_prices.config_flow import BeWaterPricesConfigFlow
from custom_components.be_water_prices.const import DOMAIN

try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_fire_time_changed,
    )
    from pytest_homeassistant.components.recorder.common import (
        async_wait_recording_done,
        do_adhoc_statistics,
    )
except ImportError:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_fire_time_changed,
    )
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
        do_adhoc_statistics,
    )


def migrated_entry(**kwargs: Any) -> MockConfigEntry:
    """An entry in the current format, as one that has loaded is. Home
    Assistant opens no dialog on one in an older format since 2027.1."""
    return MockConfigEntry(
        domain=DOMAIN,
        version=BeWaterPricesConfigFlow.VERSION,
        minor_version=BeWaterPricesConfigFlow.MINOR_VERSION,
        **kwargs,
    )


def hand_over_flow(hass: HomeAssistant, flow: Any, issue_id: str) -> None:
    """Give a Repair flow what the Repairs manager sets before its first step.
    Since 2026.12 it reads the issue id from its context, and setting it is
    reported as deprecated."""
    flow.hass = hass
    flow.handler = DOMAIN
    flow.context = {"issue_id": issue_id}
    if not isinstance(getattr(type(flow), "issue_id", None), property):
        flow.issue_id = issue_id


async def stop_in_company(hass: HomeAssistant) -> None:
    """Stop Home Assistant while another integration takes a while to stop:
    whatever the stop cancels first has the time to go on."""

    async def _another(_event: Event) -> None:
        for _ in range(100):
            await asyncio.sleep(0)

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _another)
    await hass.async_stop()


async def open_repair(hass: HomeAssistant, issue_id: str) -> Any:
    """Open one of our Repairs cards. Home Assistant takes the issue id from
    the context, older releases only from the data."""
    flows = repairs_flow_manager(hass)
    assert flows is not None
    return await flows.async_init(
        DOMAIN, context={"issue_id": issue_id}, data={"issue_id": issue_id}
    )


__all__ = [
    "MockConfigEntry",
    "async_fire_time_changed",
    "async_wait_recording_done",
    "do_adhoc_statistics",
    "hand_over_flow",
    "migrated_entry",
    "open_repair",
    "stop_in_company",
]
