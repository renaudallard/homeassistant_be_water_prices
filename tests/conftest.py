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

"""Test bootstrap.

Bare-pytest tests use the sys.path insertion below so they import
``custom_components.be_water_prices`` directly. HA-driven tests
(see test_ha_*.py) opt in to the ``enable_custom_integrations``
fixture from ``pytest-homeassistant-custom-component``; the fixture
itself is exported here for any test that needs it.
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant

from custom_components.be_water_prices.coordinator import CoordinatorData, WaterCoordinator

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _card_archive_holds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite off GitHub: a failing refresh with nothing fresh to
    serve asks the project's card archive, and so do AIEC for its picture's
    reading and every Walloon entry for the VAT rate the law sets; only the
    tests of those paths answer it."""

    async def nothing(*_args: object) -> None:
        return None

    async def no_rate(*_args: object) -> dict[date, float]:
        return {}

    monkeypatch.setattr("custom_components.be_water_prices.coordinator._archived_row", nothing)
    monkeypatch.setattr(
        "custom_components.be_water_prices.providers._archive.archived_row", nothing
    )
    monkeypatch.setattr("custom_components.be_water_prices.coordinator.archived_law_vat", no_rate)


@pytest.fixture(autouse=True)
def _no_refresh_is_held(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Fail a test whose refresh MIN_FETCH_INTERVAL held, unless it is
    marked fetch_pacing. A held refresh fetches nothing, folds nothing and
    asks the recorder nothing, so a test that stands one for a tick asserts
    on figures nothing touched; let_the_fetch_interval_pass before it."""
    if request.node.get_closest_marker("fetch_pacing") is not None:
        yield
        return
    held = 0
    update = WaterCoordinator._async_update_data

    async def _update(self: WaterCoordinator) -> CoordinatorData:
        nonlocal held
        if self.data is not None and self.fetch_held_for():
            held += 1
        return await update(self)

    monkeypatch.setattr(WaterCoordinator, "_async_update_data", _update)
    yield
    assert held == 0, f"{held} refresh(es) held by MIN_FETCH_INTERVAL"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):  # type: ignore[no-untyped-def]
    """Auto-load custom integrations so the HA-driven tests can set up.

    Naming the fixture here resolves it for *every* test, not only the ones
    that pull ``hass``. That is deliberate: pytest-homeassistant-custom-
    component hangs its own autouse fixtures off this dependency, including
    the event-loop setup that the plain async parser tests need, so
    requesting it lazily (only when ``hass`` is in ``request.fixturenames``)
    breaks collection for most of the suite. The cost is a fraction of a
    second across the pure tests, which is not worth the fragility.
    """
    yield


@pytest.fixture(autouse=True)
async def _force_brussels_timezone(hass: HomeAssistant) -> None:
    """Pin every test to Europe/Brussels.

    The hass fixture defaults to US/Pacific, which hides every year and
    month boundary bug a Belgian integration can have, and flips date
    comparisons in the hours where the UTC date is a day ahead of
    Pacific. Every test has hass already, through the fixture above.
    """
    await hass.config.async_set_time_zone("Europe/Brussels")
