"""The Home Assistant test helpers, from whichever harness is installed.

Home Assistant ships its own harness, pytest-homeassistant, from 2026.11 on,
and pytest-homeassistant-custom-component stops at 2026.10. The suite runs on
the release hacs.json names and on a current one, so the tests take the
helpers from here rather than from either package.
"""

from typing import Any

from homeassistant.core import HomeAssistant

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


def hand_over_flow(hass: HomeAssistant, flow: Any, issue_id: str) -> None:
    """Give a Repair flow what the Repairs manager sets before its first step.
    Since 2026.12 it reads the issue id from its context, and setting it is
    reported as deprecated."""
    flow.hass = hass
    flow.handler = DOMAIN
    flow.context = {"issue_id": issue_id}
    if not isinstance(getattr(type(flow), "issue_id", None), property):
        flow.issue_id = issue_id


def repairs_flow_manager(hass: HomeAssistant) -> Any:
    """The Repairs manager, in a dict until 2026.12 and on a dataclass since."""
    data: Any = hass.data["repairs"]
    return data["flow_manager"] if isinstance(data, dict) else data.flow_manager


__all__ = [
    "MockConfigEntry",
    "async_fire_time_changed",
    "async_wait_recording_done",
    "do_adhoc_statistics",
    "hand_over_flow",
    "repairs_flow_manager",
]
