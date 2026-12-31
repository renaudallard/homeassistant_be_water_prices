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

"""HA-driven coordinator tests.

Cover the cached-fallback path on extractor failure and the
Repair-issue lifecycle (created on stale snapshot, cleared on
fresh fetch and on entry unload).
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from itertools import chain, repeat
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.energy.data import EnergyManager, async_get_manager
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import storage
from homeassistant.util import dt as dt_util

from custom_components.be_water_prices.const import (
    CONF_CARD_ARCHIVE,
    CONF_COMMUNE,
    CONF_COMMUNE_LABEL,
    CONF_CONSUMPTION_M3_PER_YEAR,
    CONF_PERSONS,
    CONF_POSTCODE,
    CONF_POSTCODE_RESOLVED,
    CONF_SOCIAL_TARIFF,
    CONF_UTILITY,
    CONF_WATER_METER_SENSOR,
    DOMAIN,
)

# _archived_row is bound here at import, before conftest swaps the
# module's own name for the stub that keeps the suite off GitHub, so
# the tests below read the real one.
from custom_components.be_water_prices.coordinator import _archived_row
from custom_components.be_water_prices.coordinator_ytd import _cost_basis
from custom_components.be_water_prices.meter_reads import (
    RecorderUnavailable,
    _discover_energy_water_meter,
)
from custom_components.be_water_prices.providers.base import (
    CommuneOption,
    ExtractorError,
    WaterExtractor,
    WaterTariff,
    belgian_today,
)
from custom_components.be_water_prices.repairs import async_create_fix_flow
from tests import let_the_fetch_interval_pass
from tests.harness import (
    MockConfigEntry,
    async_fire_time_changed,
    hand_over_flow,
    repairs_flow_manager,
)


def _fresh_tariff(valid_until: date | None = None) -> WaterTariff:
    return WaterTariff(
        utility="vivaqua",
        region="brussels",
        valid_from=date(2026, 1, 1),
        valid_until=valid_until if valid_until is not None else date(2030, 12, 31),
        publication_label="VIVAQUA test 2026",
        source_url="https://example.invalid/",
        yearly_fixed_fee=40.23 / 1.06,
        linear_eur_per_m3=2.62 / 1.06,
        sanering_gemeentelijk_eur_per_m3=2.73 / 1.06,
    )


def _this_years_card(valid_until: date | None = None) -> WaterTariff:
    # Dated from 1 January of the Belgian year the test runs in. Last
    # year's card stands until 31 March whatever it says, and a failing
    # refresh asks the archive while it holds one, so a card fixed to one
    # year would change what these tests see from that year's end on.
    return replace(_fresh_tariff(valid_until), valid_from=date(belgian_today().year, 1, 1))


async def _setup_entry(
    hass: HomeAssistant,
    fetch_callable: Any,
    *,
    options: dict[str, Any] | None = None,
    loads: bool = True,
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80, **(options or {})},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    fake = WaterExtractor(
        id="vivaqua",
        label="VIVAQUA",
        region="brussels",
        fetch=fetch_callable,
    )
    with patch(
        "custom_components.be_water_prices.coordinator.get",
        return_value=fake,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is loads
        await hass.async_block_till_done()
    return entry


@pytest.mark.asyncio
async def test_successful_fetch_does_not_raise_repair_issue(hass: HomeAssistant) -> None:
    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    entry = await _setup_entry(hass, _fetch)
    coordinator = entry.runtime_data
    assert coordinator.data is not None
    assert coordinator.data.snapshot_stale is False

    issue_reg = ir.async_get(hass)
    assert issue_reg.async_get_issue(DOMAIN, coordinator.stale_issue_id) is None


@pytest.mark.asyncio
async def test_a_brussels_bim_household_is_projected_net_of_the_intervention(
    hass: HomeAssistant,
) -> None:
    """80 m3 for four people, 468,23 EUR billed, less 58,70 + 3 x 53,36."""

    async def _fetch(_session: Any) -> WaterTariff:
        return replace(
            _fresh_tariff(),
            social_intervention_first_person=58.70,
            social_intervention_per_extra_person=53.36,
        )

    # The archive switch is what every options form since 0.7.19 writes;
    # without it the entry would read as one an old move left BIM status on.
    entry = await _setup_entry(
        hass,
        _fetch,
        options={CONF_PERSONS: 4, CONF_SOCIAL_TARIFF: True, CONF_CARD_ARCHIVE: True},
    )
    assert entry.runtime_data.data.projected_annual_cost_eur == 249.45
    # The intervention comes off the bill, not off the fee.
    assert entry.runtime_data.data.all_in_yearly_fee_eur == pytest.approx(40.23)


@pytest.mark.asyncio
@pytest.mark.parametrize(("social", "expected"), [(False, 63.6), (True, 12.72)])
async def test_the_yearly_fee_with_vat_takes_the_residents_korting(
    hass: HomeAssistant, social: bool, expected: float
) -> None:
    """(100 - 2 x 20) x 1.06 for two residents on a Flemish card, a fifth
    of it on the social tariff."""

    async def _fetch(_session: Any) -> WaterTariff:
        return replace(
            _fresh_tariff(),
            region="flanders",
            yearly_fixed_fee=100.0,
            yearly_fixed_fee_per_resident_discount=20.0,
            linear_eur_per_m3=None,
            basis_eur_per_m3=2.0,
        )

    entry = await _setup_entry(
        hass, _fetch, options={CONF_PERSONS: 2, CONF_SOCIAL_TARIFF: social, CONF_CARD_ARCHIVE: True}
    )
    assert entry.runtime_data.data.all_in_yearly_fee_eur == pytest.approx(expected)


@pytest.mark.asyncio
async def test_expired_valid_until_raises_repair_issue(hass: HomeAssistant) -> None:
    yesterday = belgian_today() - timedelta(days=1)

    async def _fetch(_session: Any) -> WaterTariff:
        return _this_years_card(yesterday)

    entry = await _setup_entry(hass, _fetch)
    coordinator = entry.runtime_data
    assert coordinator.data is not None
    assert coordinator.data.snapshot_stale is True

    issue_reg = ir.async_get(hass)
    issue = issue_reg.async_get_issue(DOMAIN, coordinator.stale_issue_id)
    assert issue is not None
    assert issue.severity == ir.IssueSeverity.WARNING
    assert issue.translation_key == "snapshot_stale"


@pytest.mark.asyncio
async def test_repair_issue_clears_when_next_fetch_is_fresh(hass: HomeAssistant) -> None:
    yesterday = belgian_today() - timedelta(days=1)
    fetch_results = [_this_years_card(yesterday), _this_years_card()]

    async def _fetch(_session: Any) -> WaterTariff:
        return fetch_results.pop(0)

    entry = await _setup_entry(hass, _fetch)
    coordinator = entry.runtime_data
    issue_reg = ir.async_get(hass)
    assert issue_reg.async_get_issue(DOMAIN, coordinator.stale_issue_id) is not None

    # Manually trigger a second refresh to consume the fresh fixture.
    let_the_fetch_interval_pass(coordinator)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.data is not None
    assert coordinator.data.snapshot_stale is False
    assert issue_reg.async_get_issue(DOMAIN, coordinator.stale_issue_id) is None


@pytest.mark.asyncio
async def test_extractor_error_serves_cached_snapshot(hass: HomeAssistant) -> None:
    fetch_results: list[Any] = [_fresh_tariff(), ExtractorError("HTTP 503 from upstream")]

    async def _fetch(_session: Any) -> WaterTariff:
        result = fetch_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    entry = await _setup_entry(hass, _fetch)
    coordinator = entry.runtime_data
    first = coordinator.data
    assert first is not None
    assert first.last_error == ""

    let_the_fetch_interval_pass(coordinator)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    second = coordinator.data
    assert second is not None
    # Cached snapshot is served; tariff identity preserved.
    assert second.tariff is first.tariff
    assert "HTTP 503" in second.last_error


@pytest.mark.asyncio
async def test_repair_fix_flow_triggers_coordinator_refresh(hass: HomeAssistant) -> None:
    yesterday = belgian_today() - timedelta(days=1)
    fetch_results = [_this_years_card(yesterday), _this_years_card()]

    async def _fetch(_session: Any) -> WaterTariff:
        return fetch_results.pop(0)

    entry = await _setup_entry(hass, _fetch)
    coordinator = entry.runtime_data
    issue_reg = ir.async_get(hass)
    issue = issue_reg.async_get_issue(DOMAIN, coordinator.stale_issue_id)
    assert issue is not None and issue.is_fixable

    # Walk the fix flow: open it, then submit the confirmation step. The
    # card was raised by the setup's own fetch a moment ago, and the retry
    # fetches all the same.
    flow = await async_create_fix_flow(hass, coordinator.stale_issue_id, issue.data)
    hand_over_flow(hass, flow, coordinator.stale_issue_id)
    result = await flow.async_step_init()
    assert result["type"] == "form"
    # The form forwards the issue's placeholders so {utility} etc. render
    # instead of literal braces.
    assert result["description_placeholders"]["utility"] == "VIVAQUA"
    result = await flow.async_step_confirm({})
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()

    # The fix flow consumed the second (fresh) fetch result, so the
    # snapshot is no longer stale and the issue cleared itself.
    assert coordinator.data is not None
    assert coordinator.data.snapshot_stale is False
    assert issue_reg.async_get_issue(DOMAIN, coordinator.stale_issue_id) is None


@pytest.mark.asyncio
async def test_opening_the_stale_card_does_not_refresh(hass: HomeAssistant) -> None:
    """Going through the real manager must show the form, not retry at once.

    The manager hands the flow the issue id as init data, so a first step
    that read any dict as a submission would run the refresh as soon as
    the card is opened and abort without ever showing the form.
    """
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "repairs", {})
    yesterday = belgian_today() - timedelta(days=1)
    fetches = 0

    async def _fetch(_session: Any) -> WaterTariff:
        nonlocal fetches
        fetches += 1
        return _this_years_card(yesterday)

    entry = await _setup_entry(hass, _fetch)
    coordinator = entry.runtime_data
    assert ir.async_get(hass).async_get_issue(DOMAIN, coordinator.stale_issue_id) is not None
    before = fetches

    result = await repairs_flow_manager(hass).async_init(
        DOMAIN, data={"issue_id": coordinator.stale_issue_id}
    )
    await hass.async_block_till_done()

    assert result["type"] == "form"
    assert result["step_id"] == "confirm"
    assert fetches == before


@pytest.mark.asyncio
async def test_one_absurd_reading_does_not_pin_the_year(hass: HomeAssistant) -> None:
    """A lone garbage spike must not become the year's high-water mark.

    The mark only ever climbs, so accepting a spike pins both the volume
    and the cost to it until January, and it gets persisted on the way.
    A real catch-up repeats the reading and is accepted on the next one.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
        coordinator = entry.runtime_data
        assert coordinator.data.ytd_consumption_m3 == 20.0

        # A 32-bit sentinel escaping the meter integration.
        hass.states.async_set("sensor.water_meter", "4294967.295")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 20.0

        # Normal readings resume and the mark is still where it was.
        hass.states.async_set("sensor.water_meter", "105")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0

        # A jump that repeats itself says where the meter is, not what the
        # year used, and a re-based counter repeats itself just as a
        # catch-up does. The live path carries no recorder answer, so the
        # year holds and the next tick is asked to bring one.
        hass.states.async_set("sensor.water_meter", "400")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0
        hass.states.async_set("sensor.water_meter", "401")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0
        assert coordinator._ytd_arbitrate is True


@pytest.mark.asyncio
async def test_recorder_fallback_does_not_publish_below_the_live_mark(
    hass: HomeAssistant,
) -> None:
    """A mid-year dropout must not republish a lower year-to-date volume.

    The recorder's daily total trails the live meter, so serving it raw
    after a dropout drops the m3 figure. That sensor is a TOTAL with a
    Jan 1 last_reset, and the statistics engine books a same-cycle
    decrease as water given back, which a dip never was.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(20.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

        # Draw up to 130: baseline 80, live mark 130, so YTD is 50.
        hass.states.async_set("sensor.water_meter", "130")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 50.0

        # The meter drops out and the recorder's daily total trails it.
        hass.states.async_set("sensor.water_meter", "unavailable")
        await hass.async_block_till_done()
        recorder.return_value = (49.7, 0.0, None)
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 50.0


@pytest.mark.asyncio
async def test_removing_the_entry_deletes_its_ytd_store(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The persisted YTD anchor must not outlive the entry that wrote it.

    Unload only flushes the anchor. Without a removal hook the file stayed
    in .storage forever, and re-adding the same utility restored a baseline
    belonging to the deleted entry.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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

        store_key = f"{DOMAIN}.{entry.entry_id}.ytd"
        assert store_key in hass_storage

        assert await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
        assert store_key not in hass_storage


@pytest.mark.asyncio
@pytest.mark.parametrize("fetch_fails", [False, True])
async def test_repair_fix_flow_keeps_the_issue_when_still_stale(
    hass: HomeAssistant, fetch_fails: bool
) -> None:
    """A retry that did not help must leave the Repair card in place.

    Completing the flow makes the Repairs manager delete the issue, so a
    still-stale snapshot would silently lose its card until the next daily
    tick recreated it, a day later. A retry whose fetch worked says the
    utility has published nothing newer, not that the refresh failed: the
    old wording sent the user looking for a failure there was none of.
    """
    yesterday = belgian_today() - timedelta(days=1)
    fails = {"now": False}

    async def _fetch(_session: Any) -> WaterTariff:
        # Every fetch stays stale, so the retry cannot clear the issue.
        if fails["now"]:
            raise ExtractorError("HTTP 503 from upstream")
        return _this_years_card(yesterday)

    entry = await _setup_entry(hass, _fetch)
    fails["now"] = fetch_fails
    coordinator = entry.runtime_data
    issue_reg = ir.async_get(hass)
    issue = issue_reg.async_get_issue(DOMAIN, coordinator.stale_issue_id)
    assert issue is not None

    flow = await async_create_fix_flow(hass, coordinator.stale_issue_id, issue.data)
    hand_over_flow(hass, flow, coordinator.stale_issue_id)
    await flow.async_step_confirm()
    result = await flow.async_step_confirm({})
    await hass.async_block_till_done()

    assert result["type"] == "abort"
    assert result["reason"] == ("still_stale" if fetch_fails else "utility_late")
    # The abort text names the utility, so it needs the issue's
    # placeholders forwarded just like the form step above.
    assert result["description_placeholders"]["utility"] == "VIVAQUA"
    if not fetch_fails:
        assert result["description_placeholders"]["valid_until"] == yesterday.isoformat()
    assert coordinator.data is not None
    assert coordinator.data.snapshot_stale is True
    assert bool(coordinator.data.last_error) is fetch_fails
    assert issue_reg.async_get_issue(DOMAIN, coordinator.stale_issue_id) is not None


@pytest.mark.asyncio
async def test_meter_state_change_updates_ytd_live(hass: HomeAssistant) -> None:
    """A water draw (meter state change) updates YTD cost/consumption live.

    The daily recorder query is stubbed to anchor a Jan 1 baseline; from
    there the running total must track the meter without another query.
    """
    # Seed the meter before setup so _compute_ytd captures the baseline.
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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

        coordinator = entry.runtime_data
        # baseline = live(100) - recorder_ytd(20) == reading at Jan 1.
        assert coordinator._ytd.offset_m3 == 80.0
        assert coordinator.data.ytd_consumption_m3 == 20.0
        cost_before = coordinator.data.current_year_cost_eur
        assert cost_before is not None

        # Draw 5 m³: 100 -> 105. YTD jumps 20 -> 25 with no recorder call.
        hass.states.async_set("sensor.water_meter", "105")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0
        assert coordinator.data.current_year_cost_eur > cost_before

        # A same-value re-report (here an attribute-only state event) must
        # not republish: the data object is left untouched, so no redundant
        # recorder row is written for every sensor.
        unchanged = coordinator.data
        hass.states.async_set("sensor.water_meter", "105", {"updated": 1})
        await hass.async_block_till_done()
        assert coordinator.data is unchanged

        # A flapping meter (unavailable) must not blank the running total.
        hass.states.async_set("sensor.water_meter", "unavailable")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0


@pytest.mark.asyncio
async def test_a_meter_that_resets_daily_is_read_from_the_recorder(hass: HomeAssistant) -> None:
    """A daily utility meter's reading is not framed as a register.

    Each midnight reset looked like a dip, so the year only moved on a day
    that used more than any before it. Its water comes from the recorder's
    sum instead, and a reading the meter reports in between moves nothing.
    """
    daily = {"next_reset": "2026-06-02T00:00:00+02:00", "state_class": "total_increasing"}
    hass.states.async_set("sensor.water_meter", "0.3", daily)

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(0.2, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator = entry.runtime_data
        assert recorder.await_args.kwargs["register"] is False
        assert coordinator.data.ytd_consumption_m3 == 0.2
        assert coordinator._ytd.offset_m3 is None

        # Early in January a day's reading stands above the year. Framed as
        # a register, the first reading builds a frame on the recorder's
        # figure and the second climbs the year by 0.3 m3.
        for reading in ("0.5", "0.8"):
            hass.states.async_set("sensor.water_meter", reading, daily)
            await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 0.2
        assert coordinator._ytd.offset_m3 is None

        # An unavailable meter loses the attribute that says it resets, and
        # the verdict must outlast it or the next tick reads it as a register.
        hass.states.async_set("sensor.water_meter", "unavailable", {})
        recorder.return_value = (0.6, 0.0, None)
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        assert recorder.await_args.kwargs["register"] is False
        assert coordinator.data.ytd_consumption_m3 == 0.6


async def _setup_on_meter(hass: HomeAssistant, meter: str, fetches: list[int]) -> MockConfigEntry:
    """Set up an entry on ``meter``, counting tariff fetches in ``fetches``."""

    async def _fetch(_session: Any) -> WaterTariff:
        fetches.append(1)
        return _fresh_tariff()

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80, CONF_WATER_METER_SENSOR: meter},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with patch("custom_components.be_water_prices.coordinator.get", return_value=fake):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


@pytest.mark.asyncio
async def test_an_external_statistic_is_read_again_every_hour(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The year follows the hourly statistics without fetching the tariff.

    With no entity to follow, the daily tick was the only read, and the
    figures stood up to a day behind what the Energy dashboard showed.
    """
    freezer.move_to("2026-06-01 10:30:00+00:00")
    recorder = AsyncMock(return_value=(1.0, 0.0, None))
    fetches: list[int] = []
    with patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder):
        entry = await _setup_on_meter(hass, "nhc2:water_meter", fetches)
        coordinator = entry.runtime_data
        assert coordinator.data.ytd_consumption_m3 == 1.0
        assert recorder.await_args.kwargs["register"] is False

        recorder.return_value = (1.3, 0.0, None)
        freezer.move_to("2026-06-01 11:04:00+00:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 1.0

        freezer.move_to("2026-06-01 11:05:00+00:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 1.3
        assert len(fetches) == 1

        # A refresh reading the year already has it in hand. Waiting on it
        # instead would fold a second round straight after it.
        recorder.return_value = (1.6, 0.0, None)
        async with coordinator._ytd_lock:
            freezer.move_to("2026-06-01 12:05:00+00:00")
            async_fire_time_changed(hass)
            for _ in range(5):
                await asyncio.sleep(0)
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 1.3

        # An entry that is gone reads nothing.
        assert await hass.config_entries.async_unload(entry.entry_id)
        calls = recorder.await_count
        freezer.move_to("2026-06-01 13:05:00+00:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert recorder.await_count == calls


@pytest.mark.asyncio
async def test_a_meter_with_a_register_is_not_read_every_hour(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A meter followed live needs no hourly read of the recorder."""
    freezer.move_to("2026-06-01 10:30:00+00:00")
    hass.states.async_set("sensor.water_meter", "100")
    recorder = AsyncMock(return_value=(20.0, 0.0, None))
    fetches: list[int] = []
    with patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder):
        await _setup_on_meter(hass, "sensor.water_meter", fetches)
        calls = recorder.await_count

        freezer.move_to("2026-06-01 11:05:00+00:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert recorder.await_count == calls


@pytest.mark.parametrize(
    ("attributes", "resets"),
    [
        ({"next_reset": "2026-06-02T00:00:00+02:00"}, True),
        ({"state_class": "total", "last_reset": "2026-06-01T00:00:00+02:00"}, True),
        # A utility meter with no cycle names when it started, but never resets.
        ({"state_class": "total_increasing", "last_reset": "2026-06-01T00:00:00+02:00"}, False),
        ({"state_class": "total"}, False),
        ({"state_class": "total_increasing"}, False),
    ],
)
def test_a_meter_that_resets_on_a_cycle_is_recognised(
    attributes: dict[str, str], resets: bool
) -> None:
    """Only a meter that says it goes back to zero is taken off the register path."""
    from homeassistant.core import State

    from custom_components.be_water_prices.meter_reads import _resets_on_a_cycle

    assert _resets_on_a_cycle(State("sensor.water_meter", "0.3", attributes)) is resets
    assert _resets_on_a_cycle(None) is False


async def test_meter_events_do_not_starve_the_daily_refresh(hass: HomeAssistant) -> None:
    """A water draw must not push the daily tariff refresh out of reach.

    Publishing the live figure through async_set_updated_data cancels and
    re-arms the update_interval timer. A meter reports far more often than
    once a day, so the tariff fetch would never come due again and the
    snapshot would stay frozen until HA restarts.
    """
    hass.states.async_set("sensor.water_meter", "100")
    fetches = 0

    async def _fetch(_session: Any) -> WaterTariff:
        nonlocal fetches
        fetches += 1
        return _fresh_tariff()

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
        assert fetches == 1

        coordinator = entry.runtime_data
        # The pending refresh is stored as the TimerHandle's bound cancel().
        scheduled = coordinator._unsub_refresh
        assert scheduled is not None

        # Draws keep arriving between ticks. None of them may cancel or
        # replace the pending refresh, or it never comes due.
        for reading in ("105", "110", "115"):
            hass.states.async_set("sensor.water_meter", reading)
            await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 35.0
        assert fetches == 1
        assert coordinator._unsub_refresh is scheduled
        assert not scheduled.__self__.cancelled()


async def test_live_tracking_follows_a_changed_auto_discovered_meter(
    hass: HomeAssistant,
) -> None:
    """Live tracking must move when auto-discovery resolves another meter.

    The Energy dashboard's water source can change with no options change,
    so nothing reloads the entry. A subscription left behind on the old
    entity would feed that meter's unrelated cumulative reading into the
    running total.
    """
    hass.states.async_set("sensor.meter_a", "100")
    hass.states.async_set("sensor.meter_b", "500")
    discovered = "sensor.meter_a"

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    async def _discover(_hass: HomeAssistant, _ours: Any = ()) -> tuple[str | None, int]:
        return discovered, 1 if discovered else 0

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
            "custom_components.be_water_prices.coordinator_meter._discover_energy_water_meter",
            new=_discover,
        ),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(20.0, 0.0, None)),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator = entry.runtime_data
        assert coordinator.data.ytd_consumption_m3 == 20.0

        # The dashboard is re-pointed at another meter; the next tick
        # re-anchors on it (baseline 500 - 20).
        discovered = "sensor.meter_b"
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator._meter_entity_id == "sensor.meter_b"
        assert coordinator.data.ytd_consumption_m3 == 20.0

        # The abandoned meter must no longer reach the cycle.
        hass.states.async_set("sensor.meter_a", "100.3")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 20.0

        # The new meter must.
        hass.states.async_set("sensor.meter_b", "505")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0


@pytest.mark.asyncio
async def test_litre_meter_is_converted_to_m3(hass: HomeAssistant) -> None:
    """A meter reporting litres is converted to m³ before the YTD math.

    Without unit normalisation a litre reading would be billed as if it
    were already cubic metres (~1000× too high).
    """
    # 100 000 L == 100 m³, seeded before setup so _compute_ytd anchors it.
    hass.states.async_set("sensor.water_meter", "100000", {"unit_of_measurement": "L"})

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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

        coordinator = entry.runtime_data
        # live 100 m³ - recorder_ytd 20 m³ == reading at Jan 1.
        assert coordinator._ytd.offset_m3 == 80.0
        assert coordinator.data.ytd_consumption_m3 == 20.0

        # Draw 5 m³ == 5000 L: 100 000 -> 105 000 L. YTD jumps 20 -> 25 m³.
        hass.states.async_set("sensor.water_meter", "105000", {"unit_of_measurement": "L"})
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0


@pytest.mark.asyncio
async def test_live_ytd_reanchors_on_year_rollover(hass: HomeAssistant) -> None:
    """A meter event after Jan 1 must not report the stale prior-year baseline.

    Until the next daily tick re-anchors, a live event would otherwise
    compute ``live - last_year_baseline`` -- nearly a full extra year.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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

        coordinator = entry.runtime_data
        # Pretend the baseline was anchored last year and never re-ticked.
        # The recorder figure has to age with it: a current-year recorder
        # year alongside a prior-year baseline means the tick did run this
        # year and published a current-year figure, which is the recovery
        # case below rather than a rollover.
        coordinator._ytd = replace(coordinator._ytd, year=dt_util.now().year - 1)

        # A draw to 130 m³ would naively read 130 - 80 == 50 m³ YTD; the
        # rollover guard re-anchors to 130, so YTD resets to ~0 instead.
        hass.states.async_set("sensor.water_meter", "130")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 0.0
        assert coordinator._ytd.year == dt_util.now().year


@pytest.mark.asyncio
async def test_live_ytd_recovers_after_meter_unavailable_at_tick(hass: HomeAssistant) -> None:
    """A meter dropout at the daily tick must not freeze live YTD all day.

    The recorder figure still surfaces, and once the meter returns the
    baseline is reconstructed so live tracking resumes immediately.
    """
    # Meter is unavailable at the moment of the setup (daily) tick.
    hass.states.async_set("sensor.water_meter", "unavailable")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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

        coordinator = entry.runtime_data
        # No baseline could be captured, but the recorder YTD still shows.
        assert coordinator._ytd.offset_m3 is None
        assert coordinator.data.ytd_consumption_m3 == 20.0

        # Meter returns at 100 m³: baseline reconstructed as 100 - 20 = 80.
        hass.states.async_set("sensor.water_meter", "100")
        await hass.async_block_till_done()
        assert coordinator._ytd.offset_m3 == 80.0
        assert coordinator.data.ytd_consumption_m3 == 20.0

        # A further draw now tracks live: 105 -> 25 m³.
        hass.states.async_set("sensor.water_meter", "105")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0


@pytest.mark.asyncio
async def test_live_ytd_recovery_resets_when_meter_down_across_year_boundary(
    hass: HomeAssistant,
) -> None:
    """Meter down at the year-N tick, recovering in year N+1, must reset to ~0.

    The recovery branch must not reconstruct from the stale prior-year
    recorder figure, which would report nearly a full extra year.
    """
    hass.states.async_set("sensor.water_meter", "unavailable")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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

        coordinator = entry.runtime_data
        assert coordinator._ytd.offset_m3 is None
        # Pretend the recorder figure (20) was captured in the prior year.
        coordinator._ytd = replace(coordinator._ytd, year=dt_util.now().year - 1)

        # Meter returns at 100 in the new year: a same-year recovery would
        # anchor 100-20=80 and report 20; the cross-year guard anchors to
        # 100 so YTD resets to ~0 instead.
        hass.states.async_set("sensor.water_meter", "100")
        await hass.async_block_till_done()
        assert coordinator._ytd.offset_m3 == 100.0
        assert coordinator.data.ytd_consumption_m3 == 0.0


@pytest.mark.asyncio
async def test_live_ytd_republishes_when_only_cost_changes(hass: HomeAssistant) -> None:
    """The dedup must not suppress a cost-only change (year rollover /
    midnight fee proration) when the volume figure is unchanged.
    """
    from dataclasses import replace

    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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

        coordinator = entry.runtime_data
        real_cost = coordinator.data.current_year_cost_eur
        assert real_cost is not None
        # Simulate a stale cost (e.g. left over from a prior-year tick)
        # while the volume figure stays the same.
        coordinator.async_set_updated_data(replace(coordinator.data, current_year_cost_eur=999.0))

        # A same-value re-report: YTD stays 20, but the cost must be
        # recomputed and republished, not left at the stale 999.
        hass.states.async_set("sensor.water_meter", "100", {"tick": 1})
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 20.0
        assert coordinator.data.current_year_cost_eur == real_cost


@pytest.mark.asyncio
async def test_live_ytd_baseline_survives_restart(hass: HomeAssistant) -> None:
    """A restart must not snap the running cost down to the recorder total.

    The Jan 1 baseline is persisted, so after a restart YTD stays
    ``live - baseline`` instead of re-deriving from the recorder's
    trailing daily figure (which lags the live meter and used to pull the
    published cost downward on every restart / reload).
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(20.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        # baseline = live(100) - recorder_ytd(20) == reading at Jan 1.
        assert coordinator._ytd.offset_m3 == 80.0

        # Draw 30 m³ live: 100 -> 130, YTD 20 -> 50.
        hass.states.async_set("sensor.water_meter", "130")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 50.0

        # Restart: unload, the recorder now trails the live meter (45 < the
        # true 50 because its daily statistics lag), then set up again.
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        recorder.return_value = (45.0, 0.0, None)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator2 = entry.runtime_data
        # Baseline restored from the Store (80), not re-derived to 130-45=85.
        assert coordinator2._ytd.offset_m3 == 80.0
        # YTD stays live-baseline (50), no downward snap to the recorder's 45.
        assert coordinator2.data.ytd_consumption_m3 == 50.0


@pytest.mark.asyncio
async def test_live_ytd_ignores_meter_glitch_down(hass: HomeAssistant) -> None:
    """A momentary lower meter reading must not drop the running YTD.

    A year-to-date figure is monotonic within the year, so a glitch or a
    down-rounded cumulative reading is clamped to the cycle high-water
    mark rather than published as a decrease.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
        coordinator = entry.runtime_data

        # Draw to 105 m³: YTD 20 -> 25.
        hass.states.async_set("sensor.water_meter", "105")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0
        cost_peak = coordinator.data.current_year_cost_eur

        # Meter glitches 1 m³ backward (104): YTD must hold at 25, not drop.
        hass.states.async_set("sensor.water_meter", "104")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0
        assert coordinator.data.current_year_cost_eur == cost_peak

        # A real draw past the mark (106) resumes climbing: 25 -> 26.
        hass.states.async_set("sensor.water_meter", "106")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 26.0


def _brussels_tariff(linear_incl_vat: float) -> WaterTariff:
    """A Brussels tariff whose linear rate is tunable to force a cost change."""
    return WaterTariff(
        utility="vivaqua",
        region="brussels",
        valid_from=date(2026, 1, 1),
        valid_until=date(2030, 12, 31),
        publication_label="VIVAQUA test 2026",
        source_url="https://example.invalid/",
        yearly_fixed_fee=40.23 / 1.06,
        linear_eur_per_m3=linear_incl_vat / 1.06,
        sanering_gemeentelijk_eur_per_m3=2.73 / 1.06,
    )


@pytest.mark.asyncio
async def test_live_ytd_cost_held_when_tariff_drops(hass: HomeAssistant) -> None:
    """A later fetch with a lower tariff must not drop the running cost.

    Consumption is monotonic (the m³ high-water mark), but the EUR cost is
    recomputed each tick from the fetched tariff. A transient lower-but-valid
    tariff (an extractor mis-parse, or a genuine downward correction) is
    clamped to the cycle cost high-water mark so the running bill never
    decreases while consumption stays flat.
    """
    hass.states.async_set("sensor.water_meter", "100")

    # First fetch (setup) is the normal rate; every later fetch returns a
    # strictly lower linear rate, so the un-clamped cost would drop.
    calls = {"n": 0}

    async def _fetch(_session: Any) -> WaterTariff:
        calls["n"] += 1
        return _brussels_tariff(2.62) if calls["n"] == 1 else _brussels_tariff(1.50)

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
        coordinator = entry.runtime_data
        cost_peak = coordinator.data.current_year_cost_eur
        assert cost_peak is not None

        # Daily tick fetches the lower tariff; the meter has not moved.
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        # m³ is flat and the new tariff is cheaper, so the un-clamped cost
        # would fall; the floor holds it at the peak.
        assert coordinator.data.ytd_consumption_m3 == 20.0
        assert coordinator.data.current_year_cost_eur == cost_peak


@pytest.mark.asyncio
async def test_ytd_cost_floor_survives_restart(hass: HomeAssistant) -> None:
    """The cost high-water mark is persisted, so a lower tariff after a
    restart is still clamped to the pre-restart peak."""
    hass.states.async_set("sensor.water_meter", "100")

    rate = {"linear": 2.62}

    async def _fetch(_session: Any) -> WaterTariff:
        return _brussels_tariff(rate["linear"])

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
        coordinator = entry.runtime_data
        cost_peak = coordinator.data.current_year_cost_eur
        assert cost_peak is not None

        # Restart with a cheaper tariff in place.
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        rate["linear"] = 1.50
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator2 = entry.runtime_data
        # cost_hwm restored from the Store clamps the cheaper recomputed cost.
        assert coordinator2._ytd.cost == cost_peak
        assert coordinator2.data.current_year_cost_eur == cost_peak


@pytest.mark.asyncio
async def test_ytd_cost_floor_drops_on_rollover_while_meter_offline(hass: HomeAssistant) -> None:
    """A meter offline across Jan 1 must still drop the cost to the new year.

    The cost floor is reset when the persisted cycle is from a prior year, so
    the recorder-fallback path (meter unavailable) serves the small new-year
    figure rather than clamping it up to last year's peak.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(20.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator.data.ytd_consumption_m3 == 20.0
        cost_peak = coordinator.data.current_year_cost_eur
        assert cost_peak is not None

        # Meter goes offline and stays down across the Jan 1 rollover: the
        # persisted cycle is from last year, the meter reads unavailable, and
        # the recorder reports a small new-year figure. The cost mark is
        # stamped with the year it was raised in, so age it alongside the
        # baseline rather than leaving it looking like this year's.
        coordinator._ytd = replace(coordinator._ytd, year=dt_util.now().year - 1)
        hass.states.async_set("sensor.water_meter", "unavailable")
        await hass.async_block_till_done()
        recorder.return_value = (2.0, 0.0, None)
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        # Recorder fallback serves the new-year consumption, and the cost drops
        # with it instead of being pinned to last year's peak.
        assert coordinator.data.ytd_consumption_m3 == 2.0
        cost_now = coordinator.data.current_year_cost_eur
        assert cost_now is not None
        assert cost_now < cost_peak


@pytest.mark.asyncio
async def test_meter_recovery_keeps_the_new_year_recorder_figure(hass: HomeAssistant) -> None:
    """Recovering after a rollover dropout must not discard the year's usage.

    The tick keeps a prior-year baseline while the meter is down and serves
    the current-year recorder figure. On recovery the live path has to
    reconstruct the baseline from that figure; re-anchoring on the raw
    reading instead would publish a decrease inside the same year.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(20.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

        # Down across Jan 1: last year's cycle kept, recorder serves 5 m³.
        coordinator._ytd = replace(coordinator._ytd, year=dt_util.now().year - 1)
        hass.states.async_set("sensor.water_meter", "unavailable")
        await hass.async_block_till_done()
        recorder.return_value = (5.0, 0.0, None)
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 5.0

        # The meter comes back. Those 5 m³ are this year's and must survive.
        hass.states.async_set("sensor.water_meter", "1000.5")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 5.0
        assert coordinator._ytd.offset_m3 == 995.5

        # And it tracks from there.
        hass.states.async_set("sensor.water_meter", "1003.5")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 8.0


@pytest.mark.asyncio
async def test_live_ytd_hwm_survives_restart_against_glitch(hass: HomeAssistant) -> None:
    """The climbing high-water mark is persisted across a restart.

    A live draw advances the mark between daily ticks. Without persisting
    that climb, a restart reverted the mark to the bootstrap reading, and
    the first low-but-valid reading after the restart was published as a
    decrease. The mark must survive so the glitch is still clamped.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(20.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator._ytd.offset_m3 == 80.0

        # Live draw to 130 between daily ticks: mark climbs, YTD 20 -> 50.
        hass.states.async_set("sensor.water_meter", "130")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 50.0
        # The recorder catches up with the draw, as it does in practice: its
        # statistics are compiled every five minutes. Left frozen at 20 it
        # would now be contradicting the year rather than trailing it, and
        # what this test is about is the glitch, not that disagreement.
        recorder.return_value = (50.0, 0.0, None)

        # Restart, then the meter momentarily reports 120 at setup time -- a
        # glitch below the climbed mark but above the Jan 1 baseline (80).
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        hass.states.async_set("sensor.water_meter", "120")
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        coordinator2 = entry.runtime_data
        # The persisted mark (130) clamps the glitch: YTD holds at 50, not
        # the un-clamped 120 - 80 = 40.
        assert coordinator2._ytd.m3 == 50.0
        assert coordinator2.data.ytd_consumption_m3 == 50.0


async def _setup_metered_entry(hass: HomeAssistant) -> Any:
    """Set up a Brussels entry with a meter at 100 m³ and a Jan 1 baseline of 80."""
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
        coordinator = entry.runtime_data
        assert coordinator._ytd.offset_m3 == 80.0
        # Draw to 105 m³ so the cycle has a high-water mark to hold: YTD 25.
        hass.states.async_set("sensor.water_meter", "105")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0
        return coordinator


@pytest.mark.asyncio
async def test_live_ytd_single_subbaseline_reading_is_held(hass: HomeAssistant) -> None:
    """A single reading below the baseline is a glitch, not a meter swap.

    A rebooting meter that momentarily reports a value below the Jan 1 anchor
    must not floor the year-to-date figure to ~0; it is held until a swap is
    confirmed by repeated low readings.
    """
    coordinator = await _setup_metered_entry(hass)

    # One reading well below the baseline (80): held at 25, not floored to 0.
    hass.states.async_set("sensor.water_meter", "50")
    await hass.async_block_till_done()
    assert coordinator.data.ytd_consumption_m3 == 25.0

    # A reading back above the baseline clears the run and resumes climbing.
    hass.states.async_set("sensor.water_meter", "106")
    await hass.async_block_till_done()
    assert coordinator.data.ytd_consumption_m3 == 26.0


@pytest.mark.asyncio
async def test_live_ytd_sustained_subbaseline_reanchors(hass: HomeAssistant) -> None:
    """Several sub-baseline readings spread over time are a genuine swap.

    The new meter climbs from ~0, so once enough readings sit below the
    old anchor -- and have done so for long enough to rule out a burst of
    glitches -- the cycle re-anchors and YTD restarts at ~0.
    """
    coordinator = await _setup_metered_entry(hass)

    # New meter climbing from ~10 -- three distinct sub-baseline readings,
    # an hour apart, which is what tells a replacement from a dropout.
    clock = [0.0]
    with patch(
        "custom_components.be_water_prices.coordinator_ytd.time.monotonic",
        side_effect=lambda: clock[0],
    ):
        for reading in ("10", "11", "12"):
            clock[0] += 3600.0
            hass.states.async_set("sensor.water_meter", reading)
            await hass.async_block_till_done()

    # The third sub-baseline reading confirms the swap.
    assert coordinator._ytd.offset_m3 == 12.0
    assert coordinator.data.ytd_consumption_m3 == 0.0


@pytest.mark.asyncio
async def test_live_ytd_burst_of_subbaseline_readings_does_not_reanchor(
    hass: HomeAssistant,
) -> None:
    """The same three readings inside a second are a glitch, not a swap.

    The live path folds on every state event, so a meter that drops out
    and reconnects can produce a whole confirmation run in no time at all.
    Re-anchoring on that pins the year to a reading the meter never
    really moved to.
    """
    coordinator = await _setup_metered_entry(hass)
    before = coordinator._ytd.offset_m3

    # Start the fake clock an hour past the real one, so the first low
    # reading arrives after an ordinary reporting gap. A clock that
    # started at zero handed the fold a negative gap, clamped to nothing,
    # and the test passed without ever exercising the span.
    clock = [time.monotonic() + 3600.0]
    with patch(
        "custom_components.be_water_prices.coordinator_ytd.time.monotonic",
        side_effect=lambda: clock[0],
    ):
        for reading in ("10", "11", "12"):
            clock[0] += 0.2
            hass.states.async_set("sensor.water_meter", reading)
            await hass.async_block_till_done()

    assert coordinator._ytd.offset_m3 == before


@pytest.mark.asyncio
async def test_repair_issues_cleared_when_the_entry_is_removed(hass: HomeAssistant) -> None:
    """An unload alone leaves them to the next setup, see test_repair_after_unload."""
    yesterday = belgian_today() - timedelta(days=1)

    async def _fetch(_session: Any) -> WaterTariff:
        return _this_years_card(yesterday)

    entry = await _setup_entry(hass, _fetch)
    coordinator = entry.runtime_data
    issue_reg = ir.async_get(hass)
    assert issue_reg.async_get_issue(DOMAIN, coordinator.stale_issue_id) is not None
    # The meter and postcode cards need their own setups to come up, and
    # only their removal is under test here, so raise them by hand.
    for issue_id, key in (
        (coordinator.several_meters_issue_id, "several_water_meters"),
        (coordinator.operator_issue_id, "operator_moved"),
    ):
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=key,
        )

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert issue_reg.async_get_issue(DOMAIN, coordinator.stale_issue_id) is None
    assert issue_reg.async_get_issue(DOMAIN, coordinator.several_meters_issue_id) is None
    assert issue_reg.async_get_issue(DOMAIN, coordinator.operator_issue_id) is None


@pytest.mark.asyncio
async def test_recorder_ytd_query_shape_and_summing(hass: HomeAssistant) -> None:
    """Pin the recorder query itself, which every other test mocks away.

    The three decisions here all move money: reading "change" rather than
    the all-time "sum", asking for m3 so a litre meter is not summed a
    thousand times too high, and flooring a meter swap's negative delta.
    Patched with autospec so the call signature is part of the assertion:
    an HA signature change surfaces here instead of at a user's next tick.
    """
    from unittest.mock import MagicMock

    from homeassistant.util.unit_conversion import VolumeConverter

    from custom_components.be_water_prices.meter_reads import _recorder_ytd_m3

    instance = MagicMock()

    async def _run(func: Any, *args: Any) -> Any:
        return func(*args)

    instance.async_add_executor_job = _run
    with (
        patch(
            "homeassistant.components.recorder.statistics.get_metadata",
            return_value={"sensor.wm": (1, {"unit_of_measurement": "m³"})},
        ),
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            autospec=True,
        ) as stats,
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        stats.return_value = {"sensor.wm": [{"change": 10.0}, {"change": 5.5}, {"change": None}]}
        total, *_ = await _recorder_ytd_m3(hass, "sensor.wm", date(2026, 1, 1), date(2026, 6, 30))

        # 25 October has 25 hours in Belgium, and its last one was not asked for.
        await hass.config.async_set_time_zone("Europe/Brussels")
        await _recorder_ytd_m3(hass, "sensor.wm", date(2026, 1, 1), date(2026, 10, 25))
    assert stats.call_args.args[2] == datetime(2026, 10, 25, 23, tzinfo=UTC)

    assert total == 15.5
    _hass, _start, _end, ids, period, units, types = stats.call_args.args
    assert ids == {"sensor.wm"}
    assert period == "day"
    assert types == {"change", "sum", "state"}
    assert units == {VolumeConverter.UNIT_CLASS: UnitOfVolume.CUBIC_METERS}


@pytest.mark.asyncio
async def test_a_wedged_energy_manager_does_not_stall_the_tick(hass: HomeAssistant) -> None:
    """A manager that never resolves must cost one tick, not the process.

    The singleton hides behind an event that is only set once its first
    load succeeds, so one failed read of .storage/energy leaves every
    later caller waiting on it forever.
    """
    import asyncio as _asyncio

    async def _never_returns(_hass: Any) -> Any:
        await _asyncio.Event().wait()

    with (
        patch("homeassistant.components.energy.async_get_manager", new=_never_returns),
        patch(
            "custom_components.be_water_prices.meter_reads._ENERGY_MANAGER_TIMEOUT_S",
            0.05,
        ),
    ):
        assert await _discover_energy_water_meter(hass) == (None, 0)


@pytest.fixture
def slow_energy(hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Home Assistant's own manager, which loads once the event is set."""
    prices = {"stat_cost": None, "entity_energy_price": None, "number_energy_price": None}
    hass_storage["energy"] = {
        "key": "energy",
        "version": 1,
        "minor_version": 1,
        "data": {
            "energy_sources": [{"type": "water", "stat_energy_from": "sensor.wm", **prices}],
            "device_consumption": [],
        },
    }
    loaded, load = asyncio.Event(), EnergyManager.async_initialize

    async def _initialize(manager: EnergyManager) -> None:
        await loaded.wait()
        await load(manager)

    monkeypatch.setattr(EnergyManager, "async_initialize", _initialize)
    monkeypatch.setattr(
        "custom_components.be_water_prices.meter_reads._ENERGY_MANAGER_TIMEOUT_S", 0.05
    )
    return loaded


@pytest.mark.parametrize("unloaded", [False, True])
async def test_giving_up_on_the_energy_manager_cancels_it_for_nobody(
    hass: HomeAssistant, slow_energy: asyncio.Event, unloaded: bool
) -> None:
    """Whoever asks first loads it for everyone. The timeout here, or an
    unload, ended that load: the Energy dashboard had none until a restart."""
    ours = asyncio.create_task(_discover_energy_water_meter(hass))
    await asyncio.sleep(0)
    other = asyncio.create_task(async_get_manager(hass))
    await asyncio.sleep(0)
    if unloaded:
        ours.cancel()
        await asyncio.wait({ours})
        assert ours.cancelled()
    else:
        assert await ours == (None, 0)
    slow_energy.set()
    async with asyncio.timeout(5):
        assert (await other).data
        assert await _discover_energy_water_meter(hass) == ("sensor.wm", 1)


async def test_a_setup_whose_energy_manager_was_cancelled_is_retried(hass: HomeAssistant) -> None:
    """From 2026.7 on everyone who waits for it is cancelled with whoever
    loads it. Home Assistant retries a setup that failed; taken for no
    meter, the entry would be without one until the next day."""

    async def _fetch(_session: Any) -> WaterTariff:
        return _this_years_card()

    manager = MagicMock()
    manager.data = {"energy_sources": [{"type": "water", "stat_energy_from": "sensor.wm"}]}
    entry = MockConfigEntry(
        domain=DOMAIN, title="VIVAQUA", data={CONF_UTILITY: "vivaqua"}, options={}
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "homeassistant.components.energy.async_get_manager",
            new=AsyncMock(side_effect=chain([asyncio.CancelledError()], repeat(manager))),
        ),
        patch(
            "custom_components.be_water_prices.coordinator.get",
            return_value=WaterExtractor(
                id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch
            ),
        ),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(12.0, 0.0, None)),
        ),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2))
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.data.ytd_consumption_m3 == 12.0


async def test_the_entries_wait_for_one_load_of_the_energy_manager(
    hass: HomeAssistant, slow_energy: asyncio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before 2026.7 a load that failed is waited for until a restart, and
    each tick of each entry would leave a task behind."""
    asked = AsyncMock(side_effect=async_get_manager)
    with patch("homeassistant.components.energy.async_get_manager", new=asked):
        for _ in range(3):
            assert await asyncio.gather(
                _discover_energy_water_meter(hass), _discover_energy_water_meter(hass)
            ) == [(None, 0), (None, 0)]
        assert asked.call_count == 1
        # Nor does Home Assistant's start wait for it.
        async with asyncio.timeout(5):
            await hass.async_block_till_done()
        # Long enough for the load itself on a busy machine.
        monkeypatch.setattr(
            "custom_components.be_water_prices.meter_reads._ENERGY_MANAGER_TIMEOUT_S", 5
        )
        slow_energy.set()
        assert await _discover_energy_water_meter(hass) == ("sensor.wm", 1)


@pytest.mark.asyncio
async def test_recorder_ytd_drops_a_first_bucket_with_no_baseline(hass: HomeAssistant) -> None:
    """A first bucket whose change is the whole register must not be billed.

    The recorder subtracts the sum it finds immediately before the window
    and falls back to zero when there is none, so the opening bucket
    carries every cubic metre the meter has ever measured. Counting it
    inflates the year for as long as the year lasts.
    """
    from unittest.mock import MagicMock

    from custom_components.be_water_prices.meter_reads import _recorder_ytd_m3

    instance = MagicMock()

    async def _run(func: Any, *args: Any) -> Any:
        return func(*args)

    instance.async_add_executor_job = _run
    with (
        patch(
            "homeassistant.components.recorder.statistics.get_metadata",
            return_value={"sensor.wm": (1, {"unit_of_measurement": "m³"})},
        ),
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            autospec=True,
        ) as stats,
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        # The meter has measured 140.16 m3 in its life and 60.0 of that
        # predates the window; only the 20.16 that follows belongs to it.
        stats.return_value = {
            "sensor.wm": [
                {"change": 140.16, "sum": 140.16},
                {"change": 12.0, "sum": 152.16},
                {"change": 8.16, "sum": 160.32},
            ]
        }
        total, *_ = await _recorder_ytd_m3(hass, "sensor.wm", date(2026, 1, 1), date(2026, 6, 30))

    assert total == pytest.approx(20.16)


@pytest.mark.asyncio
async def test_recorder_ytd_keeps_a_first_bucket_that_has_a_baseline(
    hass: HomeAssistant,
) -> None:
    """With an earlier sum to subtract, the opening bucket is a real day."""
    from unittest.mock import MagicMock

    from custom_components.be_water_prices.meter_reads import _recorder_ytd_m3

    instance = MagicMock()

    async def _run(func: Any, *args: Any) -> Any:
        return func(*args)

    instance.async_add_executor_job = _run
    with (
        patch(
            "homeassistant.components.recorder.statistics.get_metadata",
            return_value={"sensor.wm": (1, {"unit_of_measurement": "m³"})},
        ),
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            autospec=True,
        ) as stats,
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        stats.return_value = {
            "sensor.wm": [
                {"change": 0.4, "sum": 140.16},
                {"change": 12.0, "sum": 152.16},
            ]
        }
        total, *_ = await _recorder_ytd_m3(hass, "sensor.wm", date(2026, 1, 1), date(2026, 6, 30))

    assert total == pytest.approx(12.4)


@pytest.mark.asyncio
async def test_recorder_ytd_floors_a_meter_swap(hass: HomeAssistant) -> None:
    """A backwards bucket is dropped, not netted against the rest of the year.

    Replacing a meter puts one large negative delta in the swap bucket.
    Subtracting it erased the consumption the old meter had genuinely
    measured; the 10 m3 used before the swap is still 10 m3 used.
    """
    from unittest.mock import MagicMock

    from custom_components.be_water_prices.meter_reads import _recorder_ytd_m3

    def _stats(*_args: Any) -> dict[str, list[dict[str, Any]]]:
        return {"sensor.wm": [{"change": 10.0}, {"change": -30.0}]}

    instance = MagicMock()

    async def _run(func: Any, *args: Any) -> Any:
        return func(*args)

    instance.async_add_executor_job = _run
    with (
        patch(
            "homeassistant.components.recorder.statistics.get_metadata",
            return_value={"sensor.wm": (1, {"unit_of_measurement": "m³"})},
        ),
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            new=_stats,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        total, *_ = await _recorder_ytd_m3(hass, "sensor.wm", date(2026, 1, 1), date(2026, 6, 30))
    assert total == 10.0


@pytest.mark.asyncio
async def test_recorder_ytd_reads_no_statistics_as_zero(hass: HomeAssistant) -> None:
    """A successful query over an empty year answers zero, not unknown.

    An empty year may be anchored at zero; an unreadable one may not. The
    caller can only tell them apart if the query says which happened.
    """
    from unittest.mock import MagicMock

    from custom_components.be_water_prices.meter_reads import _recorder_ytd_m3

    instance = MagicMock()

    async def _run(func: Any, *args: Any) -> Any:
        return func(*args)

    instance.async_add_executor_job = _run
    for rows in ({}, {"sensor.wm": []}, {"sensor.wm": [{"change": None}]}):

        def _stats(*_args: Any, _rows: Any = rows) -> Any:
            return _rows

        with (
            patch(
                "homeassistant.components.recorder.statistics.get_metadata",
                return_value={"sensor.wm": (1, {"unit_of_measurement": "m³"})},
            ),
            patch(
                "homeassistant.components.recorder.statistics.statistics_during_period",
                new=_stats,
            ),
            patch("homeassistant.components.recorder.get_instance", return_value=instance),
        ):
            got = await _recorder_ytd_m3(hass, "sensor.wm", date(2026, 1, 1), date(2026, 6, 30))
        assert got[:2] == (0.0, 0.0)


@pytest.mark.asyncio
async def test_recorder_ytd_tells_a_missing_statistic_from_an_empty_one(
    hass: HomeAssistant,
) -> None:
    """No statistic under the meter's id is not a year that used no water.

    A renamed or deleted meter leaves its old id with no statistic, and the
    zero that answered for it on every query let the fold take the year
    down to nothing.
    """
    from unittest.mock import MagicMock

    from custom_components.be_water_prices.meter_reads import _recorder_ytd_m3

    instance = MagicMock()

    async def _run(func: Any, *args: Any) -> Any:
        return func(*args)

    instance.async_add_executor_job = _run
    queried = MagicMock(return_value={})
    with (
        patch("homeassistant.components.recorder.statistics.get_metadata", return_value={}),
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            new=queried,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        got = await _recorder_ytd_m3(hass, "sensor.wm", date(2026, 1, 1), date(2026, 6, 30))
    assert got is None
    queried.assert_not_called()


@pytest.mark.asyncio
async def test_recorder_ytd_reads_an_absent_recorder_as_no_statistic(hass: HomeAssistant) -> None:
    """A recorder that is not running is a missing statistic, not a failed read.

    An install without default_config that never enabled the recorder has
    the component importable but no instance behind it. Reporting that as
    unreadable makes the caller wait for a recovery that cannot come, and
    both YTD sensors would sit unknown for the life of the install. The
    caller still anchors an empty year on it.
    """
    from custom_components.be_water_prices.meter_reads import _recorder_ytd_m3

    def _no_instance(*_args: Any) -> Any:
        raise KeyError("recorder")

    with patch("homeassistant.components.recorder.get_instance", new=_no_instance):
        got = await _recorder_ytd_m3(hass, "sensor.wm", date(2026, 1, 1), date(2026, 6, 30))

    assert got is None


@pytest.mark.asyncio
async def test_recorder_ytd_raises_when_the_query_fails(hass: HomeAssistant) -> None:
    """A query that could not run is reported as such, not as an empty year."""
    from unittest.mock import MagicMock

    from custom_components.be_water_prices.meter_reads import RecorderUnavailable, _recorder_ytd_m3

    def _stats(*_args: Any) -> Any:
        raise RuntimeError("database is locked")

    instance = MagicMock()

    async def _run(func: Any, *args: Any) -> Any:
        return func(*args)

    instance.async_add_executor_job = _run
    with (
        patch(
            "homeassistant.components.recorder.statistics.get_metadata",
            return_value={"sensor.wm": (1, {"unit_of_measurement": "m³"})},
        ),
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            new=_stats,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
        pytest.raises(RecorderUnavailable),
    ):
        await _recorder_ytd_m3(hass, "sensor.wm", date(2026, 1, 1), date(2026, 6, 30))


@pytest.mark.parametrize("raw", ["inf", "-inf", "nan", "1e400"])
def test_a_non_finite_meter_state_is_not_a_reading(raw: str) -> None:
    """float() accepts these; the year they build cannot be published."""
    from homeassistant.core import State

    from custom_components.be_water_prices.meter_reads import _numeric_state

    assert _numeric_state(State("sensor.water_meter", raw)) is None
    assert _numeric_state(State("sensor.water_meter", "12.5")) == 12.5


@pytest.mark.asyncio
async def test_energy_dashboard_discovery_and_override(hass: HomeAssistant) -> None:
    """Auto-discovery reads the Energy dashboard, and the option wins.

    Nothing exercised the discovery walk itself: the malformed entries it
    steps over, the non-water sources it skips, or the fact that an
    explicit option short-circuits it before the energy component is even
    consulted.
    """
    from unittest.mock import MagicMock

    manager = MagicMock()
    manager.data = {
        "energy_sources": [
            {"type": "grid", "stat_energy_from": "sensor.grid"},
            "a malformed entry",
            {"type": "water", "stat_energy_from": "sensor.wm"},
            {"type": "water", "stat_energy_from": "sensor.second_wm"},
        ]
    }

    async def _get_manager(_hass: HomeAssistant) -> Any:
        return manager

    with patch("homeassistant.components.energy.async_get_manager", new=_get_manager):
        # Two water sources: the first is billed and the count says so.
        assert await _discover_energy_water_meter(hass) == ("sensor.wm", 2)
        # This integration's own sensor, listed there too, is no meter.
        assert await _discover_energy_water_meter(hass, ["sensor.wm"]) == ("sensor.second_wm", 1)

        # No water source configured, and no energy data at all.
        manager.data = {"energy_sources": [{"type": "grid", "stat_energy_from": "sensor.grid"}]}
        assert await _discover_energy_water_meter(hass) == (None, 0)
        manager.data = None
        assert await _discover_energy_water_meter(hass) == (None, 0)
        manager.data = {"energy_sources": None}
        assert await _discover_energy_water_meter(hass) == (None, 0)

    async def _raises(_hass: HomeAssistant) -> Any:
        raise RuntimeError("energy component not set up")

    with patch("homeassistant.components.energy.async_get_manager", new=_raises):
        assert await _discover_energy_water_meter(hass) == (None, 0)


async def test_the_water_meter_is_found_in_the_preferences_of_2027_1(hass: HomeAssistant) -> None:
    """The list was renamed and the type split in two, so the dashboard had no
    water meter any more. Every kind of meter is of type "meter" there."""
    manager = MagicMock()
    manager.data = {
        "sources": [
            {"resource": "electricity", "type": "meter", "stat_energy_from": "sensor.grid"},
            {"resource": "gas", "type": "meter", "stat_energy_from": "sensor.gas"},
            "a malformed entry",
            {"resource": "water", "type": "storage", "stat_energy_from": "sensor.tank"},
            {"resource": "water", "type": "meter", "stat_energy_from": "sensor.wm"},
            {"resource": "water", "type": "meter", "stat_energy_from": "sensor.second_wm"},
        ],
        "devices": [{"resource": "water", "stat_consumption": "sensor.dishwasher"}],
    }
    with patch(
        "homeassistant.components.energy.async_get_manager", new=AsyncMock(return_value=manager)
    ):
        assert await _discover_energy_water_meter(hass) == ("sensor.wm", 2)
        assert await _discover_energy_water_meter(hass, ["sensor.wm"]) == ("sensor.second_wm", 1)
        for data in ({"sources": manager.data["sources"][:2]}, {"sources": []}, {"sources": None}):
            manager.data = data
            assert await _discover_energy_water_meter(hass) == (None, 0)


async def test_the_water_meter_outlives_home_assistants_own_migration(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """A dashboard set up before 2027.1, as the Home Assistant under test
    reads it back."""
    prices = {"stat_cost": None, "entity_energy_price": None, "number_energy_price": None}
    hass_storage["energy"] = {
        "key": "energy",
        "version": 1,
        "minor_version": 1,
        "data": {
            "energy_sources": [
                {"type": "solar", "stat_energy_from": "sensor.sun"},
                {"type": "gas", "stat_energy_from": "sensor.gas", **prices},
                {"type": "water", "stat_energy_from": "sensor.wm", **prices},
            ],
            "device_consumption": [],
        },
    }
    assert await _discover_energy_water_meter(hass) == ("sensor.wm", 1)


@pytest.mark.asyncio
async def test_explicit_meter_option_wins_over_discovery(hass: HomeAssistant) -> None:
    """The OptionsFlow override must not consult the Energy dashboard."""

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    async def _must_not_run(_hass: HomeAssistant) -> str | None:
        raise AssertionError("discovery ran despite an explicit override")

    hass.states.async_set("sensor.chosen", "100")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={
            CONF_CONSUMPTION_M3_PER_YEAR: 80,
            CONF_WATER_METER_SENSOR: "sensor.chosen",
        },
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_meter._discover_energy_water_meter",
            new=_must_not_run,
        ),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(20.0, 0.0, None)),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator._meter_entity_id == "sensor.chosen"


@pytest.mark.asyncio
async def test_unusable_meter_readings_leave_the_total_alone(hass: HomeAssistant) -> None:
    """Garbage states must be ignored, not folded into the running total.

    Only the "unavailable" branch was covered. A non-numeric state and a
    reading carrying a unit that is not a volume both reach the same
    sanitiser, and either one landing in the cycle would corrupt the year.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
        coordinator = entry.runtime_data

        hass.states.async_set("sensor.water_meter", "105")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0

        # A meter integration emitting a non-numeric placeholder.
        hass.states.async_set("sensor.water_meter", "n/a")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0

        # A numeric reading whose unit is not a volume at all. Kept close
        # to the last good value so the implausible-jump hold is not what
        # rejects it and the unit check is genuinely under test.
        hass.states.async_set("sensor.water_meter", "106", {"unit_of_measurement": "kWh"})
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0

        # Recovering with a real reading resumes tracking.
        hass.states.async_set("sensor.water_meter", "110")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 30.0


@pytest.mark.asyncio
async def test_repointed_meter_does_not_inherit_the_old_meter_baseline(
    hass: HomeAssistant,
) -> None:
    """A re-pointed meter must not be anchored with the old meter's usage.

    The tick moves the subscription to the newly resolved meter and then
    awaits the recorder. If the new meter reports during that await, the
    live path finds no baseline and would reconstruct one from the figure
    still on screen, which belongs to the meter just left behind.
    """
    hass.states.async_set("sensor.meter_a", "100")
    hass.states.async_set("sensor.meter_b", "unavailable")
    discovered = "sensor.meter_a"
    ytd_for = {"sensor.meter_a": 20.0, "sensor.meter_b": 40.0}

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    async def _discover(_hass: HomeAssistant, _ours: Any = ()) -> tuple[str | None, int]:
        return discovered, 1 if discovered else 0

    async def _recorder(
        _hass: HomeAssistant, meter: str, _s: date, _e: date, **_kwargs: Any
    ) -> tuple[float, float, None]:
        if meter == "sensor.meter_b":
            # The new meter reports while its recorder query is in flight,
            # and the loop gets a turn to deliver that event before the
            # tick resumes, which is what opens the window.
            hass.states.async_set("sensor.meter_b", "5000")
            await asyncio.sleep(0)
        return ytd_for[meter], 0.0, None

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
            "custom_components.be_water_prices.coordinator_meter._discover_energy_water_meter",
            new=_discover,
        ),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=_recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator.data.ytd_consumption_m3 == 20.0
        # The recorder holds meter_a's year, so it runs from 1 January.
        assert coordinator.data.ytd_started_at is None

        discovered = "sensor.meter_b"
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 40.0
        # And it holds meter_b's as well, so the switch keeps that start
        # rather than opening a new cycle on the year it already counted.
        assert coordinator.data.ytd_started_at is None

        # The frame comes from meter_b's own figure: the 5000 it reported
        # during the query against the 40 that query answered. Built out of
        # meter_a's 20.0 instead it would be 4980 and publish 21.0.
        assert coordinator._ytd.offset_m3 == 4960.0

        # And it climbs from there.
        hass.states.async_set("sensor.meter_b", "5001")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 41.0

        hass.states.async_set("sensor.meter_b", "5002")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 42.0


@pytest.mark.asyncio
async def test_a_reading_that_lands_during_the_recorder_query_is_used(
    hass: HomeAssistant,
) -> None:
    """The meter must be read after the recorder await, not before it.

    The query is the one place the tick yields to the loop. A meter that was
    unavailable when the tick started and reports while the query runs would
    otherwise be missed, and the tick is what frames the year: waiting for
    the next one costs a day of live tracking, and the frame it eventually
    builds is placed against a figure a day out of date.
    """
    hass.states.async_set("sensor.water_meter", "unavailable")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    async def _recorder(
        _hass: HomeAssistant, _meter: str, _s: date, _e: date, **_kwargs: Any
    ) -> tuple[float, float, None]:
        # The meter comes back while the query is in flight, and the loop
        # gets a turn to deliver that event before the tick resumes.
        hass.states.async_set("sensor.water_meter", "100")
        await asyncio.sleep(0)
        return 20.0, 0.0, None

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=_recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

        # The tick framed the year on the reading that arrived mid-query.
        assert coordinator._ytd.offset_m3 == 80.0
        assert coordinator.data.ytd_consumption_m3 == 20.0

        # So live tracking is running already, without waiting a day.
        hass.states.async_set("sensor.water_meter", "105")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 25.0


@pytest.mark.asyncio
async def test_rollover_with_no_recorder_figure_still_reanchors(hass: HomeAssistant) -> None:
    """A new year with nothing to reconstruct from must still start.

    Restarting in early January with the meter down and no current-year
    statistics leaves both YTD sensors unknown. The first usable reading
    has to re-anchor the year rather than wait for the next daily tick,
    which is a day of missing history.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(20.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

        # The anchor is last year's, the meter is down, and the recorder
        # has no statistics for the new year yet.
        coordinator._ytd = replace(coordinator._ytd, year=dt_util.now().year - 1)
        hass.states.async_set("sensor.water_meter", "unavailable")
        await hass.async_block_till_done()
        recorder.return_value = (0.0, 0.0, None)
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 0.0

        # The meter comes back: the new year starts now, not tomorrow.
        hass.states.async_set("sensor.water_meter", "130")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 0.0
        assert coordinator._ytd.offset_m3 == 130.0
        assert coordinator._ytd.year == dt_util.now().year

        hass.states.async_set("sensor.water_meter", "133")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 3.0


@pytest.mark.asyncio
async def test_transient_recorder_gap_does_not_reset_the_year(hass: HomeAssistant) -> None:
    """A recorder hiccup must not throw away the year already published.

    The live path reads the last published figure, which is None for the
    whole interval after a tick whose recorder query failed. Treating that
    like a year with no statistics re-anchors the cycle at the current
    reading, and because the baseline year then matches, no later tick ever
    consults the recorder again: the year's usage is gone for good.
    """
    hass.states.async_set("sensor.water_meter", "unavailable")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(12.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

        # The meter has been down since December, so the cycle has this
        # year's 12 m3 from the recorder and no frame to read a meter with.
        assert coordinator._ytd.offset_m3 is None
        assert coordinator.data.ytd_consumption_m3 == 12.0

        # The next tick's recorder query fails transiently. The figure is
        # still this year's, so it keeps being served rather than blanked.
        recorder.side_effect = RecorderUnavailable("database is locked")
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 12.0

        # The meter comes back mid-interval. Those 12 m3 are still this
        # year's, so the cycle anchors from them (4520 - 12) rather than
        # being reset at the raw reading, which would publish ~0.
        hass.states.async_set("sensor.water_meter", "4520")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 12.0
        assert coordinator._ytd.offset_m3 == 4508.0

        # And it climbs from there.
        hass.states.async_set("sensor.water_meter", "4523")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 15.0


@pytest.mark.asyncio
async def test_a_recorder_gap_across_a_restart_keeps_the_year(hass: HomeAssistant) -> None:
    """The transient-gap guard must still hold across a process boundary.

    The guard tells a momentarily unpublished figure from a year with no
    statistics. What answers that is the year's own figure and the year it
    is stamped with, and both are on disk, so this is the same physical
    event as test_transient_recorder_gap_does_not_reset_the_year with a
    restart in the middle of it, and it has to resolve the same way.
    """
    hass.states.async_set("sensor.water_meter", "unavailable")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(12.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        # The meter has been down since December, so this year's 12 m3 came
        # from the recorder and no frame was ever built.
        assert coordinator.data.ytd_consumption_m3 == 12.0
        assert coordinator._ytd.m3 == 12.0
        assert coordinator._ytd.offset_m3 is None

        # Restart, and the first tick after it hits a recorder failure.
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        recorder.side_effect = RecorderUnavailable("database is locked")
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        # The 12 m3 came back off disk, so they are still served.
        assert coordinator._ytd.m3 == 12.0
        assert coordinator.data.ytd_consumption_m3 == 12.0

        # The meter returns: the year must not be reset at the reading.
        hass.states.async_set("sensor.water_meter", "4520")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 12.0
        assert coordinator._ytd.offset_m3 == 4508.0


@pytest.mark.asyncio
async def test_tick_defers_the_anchor_when_the_recorder_query_fails(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The daily tick must not reset the year on a failed recorder read.

    Same trap as the live path: anchoring at the raw reading publishes ~0
    and makes the baseline year match, so no later tick consults the
    recorder again and the year's usage is lost for good.

    Reached after a restart, which is the one state where nothing has been
    published yet and so nothing can be served or reconstructed from: the
    stored anchor is last year's while the stored recorder year says this
    year does have statistics.
    """
    hass.states.async_set("sensor.water_meter", "4520")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
        "data": {
            "meter": "sensor.water_meter",
            "year": dt_util.now().year - 1,
            "baseline_m3": 4000.0,
            "live_hwm_m3": 4000.0,
            "cost_hwm": None,
            "cost_year": None,
            "recorder_year": dt_util.now().year,
        },
    }
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(side_effect=RecorderUnavailable("database is locked"))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        # First tick after the restart: the meter reads fine but the
        # recorder query fails, so there is nothing to anchor from.
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator._ytd.year == dt_util.now().year - 1
        assert coordinator.data.ytd_consumption_m3 is None

        # The next healthy tick anchors properly and keeps the 40.
        recorder.side_effect = None
        recorder.return_value = (40.0, 0.0, None)
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator._ytd.offset_m3 == 4480.0
        assert coordinator.data.ytd_consumption_m3 == 40.0


@pytest.mark.asyncio
async def test_an_old_recorder_failure_does_not_block_the_new_year(
    hass: HomeAssistant,
) -> None:
    """The tick's verdict on the recorder expires when it stops asking.

    A failed query blocks a live reading from declaring the year starts at
    zero, which is right for the interval it happened in. But the tick only
    queries while the cycle cannot answer on its own, so once the year is
    healthy the verdict is never refreshed, and a hiccup back in March would
    still be blocking the first reading of January.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(20.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

        # Some tick in March: the meter blips out and the database is locked.
        hass.states.async_set("sensor.water_meter", "unavailable")
        await hass.async_block_till_done()
        recorder.side_effect = RecorderUnavailable("database is locked")
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        # Both are healthy for the rest of the year, so no tick asks again.
        recorder.side_effect = None
        hass.states.async_set("sensor.water_meter", "130")
        await hass.async_block_till_done()
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 50.0

        # January 1, and a reading arrives before the day's tick. The year
        # must start here rather than republishing last year's 50 m³ under
        # the new year's last_reset.
        coordinator._ytd = replace(coordinator._ytd, year=dt_util.now().year - 1)
        hass.states.async_set("sensor.water_meter", "132")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 0.0
        assert coordinator._ytd.offset_m3 == 132.0


@pytest.mark.asyncio
async def test_a_record_an_older_release_wrote_back_is_not_emptied(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """A rollback and a re-upgrade must not cost the year.

    Home Assistant re-stamps a store with its own minor version after any
    migration, so a release rolled back over this one hands the record
    straight back under the old label without understanding a key of it.
    Reading that label rather than the keys would fold a current record as
    if it were the old shape and empty it.
    """
    hass.states.async_set("sensor.water_meter", "4100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
        "minor_version": 1,
        "data": {
            "meter": "sensor.water_meter",
            "year": dt_util.now().year,
            "m3": 100.0,
            "cost": 999.0,
            "offset_m3": 4000.0,
        },
    }

    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(side_effect=RecorderUnavailable("database is locked")),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

    # The year and its frame came back. The floor did not, and must not:
    # v0.7.8 wrote no basis, so nothing says who that 999.0 was measured
    # for, and it is rebuilt once from what is owed now. This is the whole
    # cost of the upgrade, and it is pinned here so it stays one-time.
    assert coordinator._ytd.offset_m3 == 4000.0
    assert coordinator.data.ytd_consumption_m3 == 100.0
    assert coordinator.data.current_year_cost_eur is not None
    assert coordinator.data.current_year_cost_eur < 999.0
    assert coordinator._ytd.basis == _cost_basis(
        utility="vivaqua", commune=None, persons=1, social=False, card_year=2026
    )


@pytest.mark.asyncio
async def test_cost_floor_drops_at_rollover_for_a_never_anchored_cycle(
    hass: HomeAssistant,
) -> None:
    """A cycle that never anchors must still drop its floor on January 1.

    HA's Energy dashboard accepts an external statistic id as the water
    source, and several water integrations publish that way. There is no
    entity behind it, so the meter reading is always None, the cycle never
    anchors, and the baseline year stays None forever. Keying the rollover
    reset on that year meant the cost mark was never dropped and the new
    year opened pinned to the old year's final bill.
    """

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    async def _discover(_hass: HomeAssistant, _ours: Any = ()) -> tuple[str | None, int]:
        # An external statistic id, not an entity: hass.states.get() is None.
        return "watermeter:daily_consumption", 1

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(78.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_meter._discover_energy_water_meter",
            new=_discover,
        ),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

        # A full year of consumption served straight off the recorder; the
        # cycle never anchored, so there is no baseline year at all.
        assert coordinator._ytd.offset_m3 is None
        assert coordinator.data.ytd_consumption_m3 == 78.0
        december_cost = coordinator.data.current_year_cost_eur
        assert december_cost is not None

        # Roll over: the figure now belongs to last year.
        coordinator._ytd = replace(coordinator._ytd, year=dt_util.now().year - 1)
        recorder.return_value = (0.4, 0.0, None)
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()

        assert coordinator.data.ytd_consumption_m3 == 0.4
        january_cost = coordinator.data.current_year_cost_eur
        assert january_cost is not None
        assert january_cost < december_cost


@pytest.mark.asyncio
async def test_resuming_live_tracking_keeps_the_cost_floor(hass: HomeAssistant) -> None:
    """Picking live tracking back up is not a new cycle, so the bill holds.

    The resume path reconstructs the baseline so the published m3 is
    unchanged, but it went through the same helper a genuine reset uses,
    which clears the cost mark. A tariff cut during the dropout would then
    surface as a decrease in the running bill inside one year.
    """
    hass.states.async_set("sensor.water_meter", "unavailable")

    cheap = False

    async def _fetch(_session: Any) -> WaterTariff:
        t = _fresh_tariff()
        return replace(t, linear_eur_per_m3=1.20) if cheap else t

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
        coordinator = entry.runtime_data
        assert coordinator._ytd.offset_m3 is None  # never anchored, meter down
        peak = coordinator.data.current_year_cost_eur
        assert peak is not None

        # The utility cuts its rate while the meter is still down; the
        # floor holds the bill where it was.
        cheap = True
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.current_year_cost_eur == peak

        # The meter returns and live tracking resumes on the same year.
        hass.states.async_set("sensor.water_meter", "500")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 20.0
        assert coordinator.data.current_year_cost_eur == peak


@pytest.mark.asyncio
async def test_recorder_hiccup_does_not_blank_a_known_figure(hass: HomeAssistant) -> None:
    """A recorder failure must not blank sensors whose figure is known.

    With the meter also down there is no live reading, but this year's
    high-water mark is still in memory, so both sensors can keep reporting
    it instead of going unknown for a whole day.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(20.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

        hass.states.async_set("sensor.water_meter", "130")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 50.0

        # Meter drops out and the recorder query fails on the same tick.
        hass.states.async_set("sensor.water_meter", "unavailable")
        await hass.async_block_till_done()
        recorder.side_effect = RecorderUnavailable("database is locked")
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 50.0
        assert coordinator.data.current_year_cost_eur is not None


@pytest.mark.asyncio
async def test_cost_floor_from_an_older_store_still_drops_at_rollover(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """An anchor written before the cost year existed must still roll over.

    The rollover reset is keyed on the year the cost mark belongs to. An
    entry persisted by an earlier version has no such key, so without a
    fallback the mark would look unstamped and the reset would never fire
    for exactly the installs upgrading into it.
    """
    hass.states.async_set("sensor.water_meter", "unavailable")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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

    # Exactly the shape the previous version wrote: no cost_year, no
    # recorder_year, and a cost mark left over from last year.
    hass_storage[f"{DOMAIN}.{entry.entry_id}.ytd"] = {
        "version": 1,
        "data": {
            "meter": "sensor.water_meter",
            "year": dt_util.now().year - 1,
            "baseline_m3": 4000.0,
            "live_hwm_m3": 4100.0,
            "cost_hwm": 999.0,
        },
    }

    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(2.0, 0.0, None)),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

    assert coordinator.data.ytd_consumption_m3 == 2.0
    # Last year's EUR 999 floor must not clamp the new year's small bill.
    assert coordinator.data.current_year_cost_eur is not None
    assert coordinator.data.current_year_cost_eur < 999.0


@pytest.mark.asyncio
async def test_served_recorder_figure_is_folded_into_the_mark(hass: HomeAssistant) -> None:
    """A recorder figure above the live mark must not be walked back down.

    The cycle anchors on the bare reading when the first tick's recorder
    query fails, so the mark starts at zero consumption while the recorder
    still knows about the year. Once that larger figure has been published,
    every later path that reports the mark has to be at or above it.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(0.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        # First tick: the recorder has nothing, so the cycle anchors on the
        # bare reading and the figure starts at zero consumption.
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator._ytd.offset_m3 == 100.0

        hass.states.async_set("sensor.water_meter", "105")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 5.0

        # Meter drops out and the recorder now answers, above the mark.
        hass.states.async_set("sensor.water_meter", "unavailable")
        await hass.async_block_till_done()
        recorder.return_value = (30.0, 0.0, None)
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 30.0

        # The recorder then fails: the figure must hold, not drop back.
        recorder.side_effect = RecorderUnavailable("database is locked")
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 30.0

        # And the meter recovering must not walk it back either. The anchor is
        # still 100, so it produces only 6 and the figure holds at 30.
        hass.states.async_set("sensor.water_meter", "106")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 30.0
        assert coordinator._ytd.offset_m3 == 100.0

        # An anchor producing less than the year has published is what makes
        # the next tick ask the recorder again, and a reading and a figure
        # read together are the one pair that can put it back: 107 - 30.
        recorder.side_effect = None
        recorder.return_value = (30.0, 0.0, None)
        hass.states.async_set("sensor.water_meter", "107")
        await hass.async_block_till_done()
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator._ytd.offset_m3 == 77.0
        assert coordinator.data.ytd_consumption_m3 == 30.0

        # From there the meter counts on, instead of having to climb to 130
        # before the year moved again.
        hass.states.async_set("sensor.water_meter", "108")
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 31.0


@pytest.mark.asyncio
async def test_undatable_cost_floor_from_an_older_store_is_dropped(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """A pre-upgrade mark with no year at all must not be carried forward.

    A cycle that never anchors persists year=None, so falling back to the
    baseline year leaves the mark undatable. The rollover reset is keyed on
    that year and the clamp branch never stamps one, so such a mark would
    pin the bill at the old peak in this year and every year after it.
    """

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    async def _discover(_hass: HomeAssistant, _ours: Any = ()) -> tuple[str | None, int]:
        return "watermeter:daily_consumption", 1

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)

    # Exactly what the previous release wrote for a never-anchored cycle:
    # a cost mark, and nothing to date it by.
    hass_storage[f"{DOMAIN}.{entry.entry_id}.ytd"] = {
        "version": 1,
        "data": {
            "meter": "watermeter:daily_consumption",
            "year": None,
            "baseline_m3": None,
            "live_hwm_m3": None,
            "cost_hwm": 999.0,
        },
    }

    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_meter._discover_energy_water_meter",
            new=_discover,
        ),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(2.0, 0.0, None)),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

    assert coordinator.data.ytd_consumption_m3 == 2.0
    cost = coordinator.data.current_year_cost_eur
    assert cost is not None
    assert cost < 999.0


@pytest.mark.asyncio
async def test_never_anchored_entry_keeps_reporting_through_a_recorder_gap(
    hass: HomeAssistant,
) -> None:
    """An external-statistic source must not blank on a recorder hiccup.

    Those entries never anchor, so there is no cycle mark to fall back on
    and the previous last-resort path could not help them. The figure
    already published is this year's, so keep serving it rather than
    reporting unknown for a whole day.
    """

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    async def _discover(_hass: HomeAssistant, _ours: Any = ()) -> tuple[str | None, int]:
        return "watermeter:daily_consumption", 1

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(70.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_meter._discover_energy_water_meter",
            new=_discover,
        ),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator._ytd.offset_m3 is None  # never anchors
        assert coordinator.data.ytd_consumption_m3 == 70.0
        cost = coordinator.data.current_year_cost_eur

        # The recorder hiccups: keep serving what is known.
        recorder.side_effect = RecorderUnavailable("database is locked")
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 70.0
        assert coordinator.data.current_year_cost_eur == cost

        # After a rollover there is nothing this year to serve yet.
        coordinator._ytd = replace(coordinator._ytd, year=dt_util.now().year - 1)
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 is None


@pytest.mark.asyncio
async def test_first_anchor_of_a_running_year_still_anchors_after_a_migration(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The anchor path survives a v1 record, floor and all.

    Needing a bootstrap is not the same as starting a new cycle: it is also
    the first tick where a meter becomes usable inside a year whose bill has
    already been published from the recorder.

    The seed is the legacy shape, so the migration is exercised. It carries
    no basis, so the floor it holds cannot be accounted for and is rebuilt
    once, which is the upgrade's one-time cost. What must survive is the
    anchoring itself. The companion test below seeds a record that does
    carry a basis and pins the floor being kept.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        # Cheaper rates than the ones that set the persisted floor.
        return replace(_fresh_tariff(), linear_eur_per_m3=1.20)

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
    # Persisted by a tick that served the recorder while the meter was down:
    # no anchor, but a cost floor stamped with this year, in the legacy
    # shape a v1 store really holds, so the migration is still
    # what is under test here. It carries no basis, so the floor is
    # rebuilt once on the way through, which is the upgrade's one-time
    # cost; what must survive is the anchor path itself.
    hass_storage[f"{DOMAIN}.{entry.entry_id}.ytd"] = {
        "version": 1,
        "data": {
            "meter": "sensor.water_meter",
            "year": None,
            "baseline_m3": None,
            "live_hwm_m3": None,
            "cost_hwm": 177.25,
            "cost_year": dt_util.now().year,
            "recorder_year": dt_util.now().year,
        },
    }

    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(30.0, 0.0, None)),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

    # The meter anchored this year for the first time, but the year's bill
    # had already been published, so it must not drop.
    assert coordinator._ytd.offset_m3 == 70.0
    # Rebuilt, because a v1 record carries no basis to account for the
    # floor it holds. The anchor itself is what survives.
    assert coordinator.data.current_year_cost_eur is not None
    assert coordinator.data.current_year_cost_eur < 177.25


@pytest.mark.asyncio
async def test_served_volume_does_not_walk_back_without_an_anchor(
    hass: HomeAssistant,
) -> None:
    """A falling recorder total must not lower the published volume.

    An external-statistic source never anchors, so the cycle mark cannot
    floor it and the recorder figure was published raw. HA sums a
    `total` sensor unconditionally, so a meter that steps backwards, or a
    user adjusting the statistic, really does lower the same-year total.
    """

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    async def _discover(_hass: HomeAssistant, _ours: Any = ()) -> tuple[str | None, int]:
        return "myintegration:water_consumption", 1

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    recorder = AsyncMock(return_value=(45.0, 0.0, None))
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_meter._discover_energy_water_meter",
            new=_discover,
        ),
        patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator._ytd.offset_m3 is None  # never anchors
        assert coordinator.data.ytd_consumption_m3 == 45.0

        # The recorder total steps backwards inside the same year.
        recorder.return_value = (40.0, 0.0, None)
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 45.0

        # A genuine climb still gets through.
        recorder.return_value = (51.0, 0.0, None)
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 51.0

        # And the new year is free to start near zero.
        coordinator._ytd = replace(coordinator._ytd, year=dt_util.now().year - 1)
        recorder.return_value = (0.4, 0.0, None)
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 0.4


@pytest.mark.asyncio
async def test_tick_does_not_publish_a_figure_the_cycle_moved_past(
    hass: HomeAssistant,
) -> None:
    """A draw during the tick's Store save must not be undone by the tick.

    The tick computes the figure, then awaits the save. A meter event
    handled while that runs advances the mark, so publishing the earlier
    snapshot walks both YTD sensors backwards inside the year.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
        coordinator = entry.runtime_data
        assert coordinator.data.ytd_consumption_m3 == 20.0

        # Make the next tick's Store save yield, and draw water while it does.
        real_save = coordinator._store.async_save

        async def _slow_save(data: Any) -> None:
            hass.states.async_set("sensor.water_meter", "125")
            await asyncio.sleep(0)
            await real_save(data)

        coordinator._cycle_dirty = True
        with patch.object(coordinator._store, "async_save", new=_slow_save):
            let_the_fetch_interval_pass(coordinator)
            await coordinator.async_refresh()
            await hass.async_block_till_done()

        # 125 - 80 == 45; the tick must not republish the earlier 20. The
        # draw stays under _MAX_STEP_M3, so what this pins is the ordering
        # rather than whether one report may advance the year that far.
        assert coordinator.data.ytd_consumption_m3 == 45.0


@pytest.mark.asyncio
async def test_the_tick_republishing_does_not_claim_the_meter_was_gone(
    hass: HomeAssistant,
) -> None:
    """A round that only recomputes must not answer for the meter.

    The tick re-folds with no reading to republish a cycle a meter event
    moved on during the Store save. That round has not looked at the meter,
    so it must not leave the next one thinking the meter has been out of
    sight: the step bound is scaled by that gap, and the meter reported a
    moment ago, which is why the cycle moved and why this round exists.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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
        coordinator = entry.runtime_data

        real_save = coordinator._store.async_save

        async def _slow_save(data: Any) -> None:
            hass.states.async_set("sensor.water_meter", "125")
            await asyncio.sleep(0)
            await real_save(data)

        coordinator._cycle_dirty = True
        with patch.object(coordinator._store, "async_save", new=_slow_save):
            let_the_fetch_interval_pass(coordinator)
            await coordinator.async_refresh()
            await hass.async_block_till_done()
        assert coordinator.data.ytd_consumption_m3 == 45.0

        # A step of 50 m3 on the next report. The meter was last seen a
        # moment ago, so the gap buys nothing and the ordinary bound stands
        # and the step is held for the reading that follows it.
        hass.states.async_set("sensor.water_meter", "175")
        await hass.async_block_till_done()

        assert coordinator.data.ytd_consumption_m3 == 45.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("day", "moved"),
    [
        # The meter has no history here, so there is no projection to move.
        ("2026-06-15", {"year_to_date_consumption", "current_year_cost"}),
        # Nothing of the year is left, so the year so far is its projection.
        (
            "2026-12-31",
            {
                "year_to_date_consumption",
                "current_year_cost",
                "projected_year_consumption",
                "projected_year_end_cost",
            },
        ),
    ],
)
async def test_meter_draw_does_not_churn_the_rate_sensors(
    hass: HomeAssistant, freezer: Any, day: str, moved: set[str]
) -> None:
    """A draw must only move the sensors it actually affects.

    snapshot_age_hours says how old the tariff snapshot is, which a meter
    reading cannot change. Recomputing it on every draw changed an
    attribute on every entity, so all eight sensors wrote a recorder row
    per reading rather than the two that moved.
    """
    freezer.move_to(f"{day} 12:00:00+00:00")
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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

        changed: list[str] = []

        @callback
        def _track(event: Any) -> None:
            eid = event.data["entity_id"]
            if eid.startswith("sensor.vivaqua_"):
                changed.append(eid)

        # Age the snapshot so a recompute would land on a different value:
        # the attribute is rounded to 0.01 h, so within one test run only
        # real elapsed time makes the difference visible, exactly as it does
        # for a meter reporting every few minutes.
        coordinator = entry.runtime_data
        coordinator.data = replace(
            coordinator.data, fetched_at=coordinator.data.fetched_at - timedelta(hours=2)
        )

        hass.bus.async_listen("state_changed", _track)
        hass.states.async_set("sensor.water_meter", "105")
        await hass.async_block_till_done()

    assert set(changed) == {f"sensor.vivaqua_{key}" for key in moved}


@pytest.mark.asyncio
async def test_unreadable_cycle_store_does_not_block_setup(hass: HomeAssistant) -> None:
    """A cycle record that cannot be read must cost a bootstrap, not the entry.

    The load runs during entry setup with nothing catching it, so anything
    raising there would leave the integration unusable until the user found
    and deleted the file.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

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

    async def _boom(_self: Any) -> Any:
        # Stands in for a future migration that cannot handle a record.
        raise ValueError("unmigratable cycle record")

    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(20.0, 0.0, None)),
        ),
        patch(
            "custom_components.be_water_prices.coordinator_store._YtdStore.async_load",
            new=_boom,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data

    # Bootstrapped fresh from the recorder rather than failing setup.
    assert coordinator.data.ytd_consumption_m3 == 20.0


@pytest.mark.asyncio
async def test_unload_stops_listening_to_the_meter_before_the_flush(hass: HomeAssistant) -> None:
    """A meter event during the unload flush must not schedule another save.

    The flush awaits the executor, and a reading handled in that window
    went through the live path and scheduled a debounced save on the
    coordinator's own Store, which wrote the file back thirty seconds
    after the entry had been removed.
    """
    coordinator = await _setup_metered_entry(hass)
    entry = coordinator.entry
    own_store = coordinator._store
    injected = {"done": False}
    original_write = storage.Store._async_write_data

    async def _write_with_meter_event(self: Any, data: Any) -> None:
        if self.key == own_store.key and not injected["done"]:
            injected["done"] = True
            hass.states.async_set("sensor.water_meter", "140")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        await original_write(self, data)

    hass.states.async_set("sensor.water_meter", "130")
    await hass.async_block_till_done()
    assert coordinator._cycle_dirty is True

    with patch.object(storage.Store, "_async_write_data", _write_with_meter_event):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

    assert injected["done"], "the meter event was not injected into the write window"
    assert own_store._delay_handle is None


def test_a_snapshot_from_the_future_is_stale() -> None:
    """Clock skew or a restored container: a future fetch time is suspect."""
    from datetime import UTC, datetime, timedelta

    from custom_components.be_water_prices.coordinator import WaterCoordinator

    tariff = _fresh_tariff()
    now = datetime.now(UTC)
    assert WaterCoordinator._is_stale(tariff, now + timedelta(hours=1)) is True
    assert WaterCoordinator._is_stale(tariff, now - timedelta(hours=1)) is False
    assert WaterCoordinator._is_stale(tariff, now - timedelta(days=40)) is True


def test_a_leap_year_spreads_its_fees_over_366_days() -> None:
    """1 July 2028 is day 183 of 366, so half a year of fixed costs is
    billed by then; over 365 days it was a little more."""
    from types import SimpleNamespace

    from custom_components.be_water_prices.coordinator_ytd import _YtdMixin
    from custom_components.be_water_prices.pricing import compute_annual_cost

    owner = SimpleNamespace(entry=SimpleNamespace(options={}))
    tariff = _fresh_tariff()
    half = _YtdMixin._ytd_cost_from_m3(owner, tariff, 0.0, 2028, date(2028, 7, 1))  # type: ignore[arg-type]
    whole = compute_annual_cost(tariff, 0.0, 1)
    assert half is not None and whole is not None
    assert half == pytest.approx(whole / 2, abs=0.006)


def test_a_snapshot_stands_for_thirty_five_whole_days(freezer: Any) -> None:
    """Stale once it is more than 35 whole days old, and not before."""
    from datetime import UTC, datetime, timedelta

    from custom_components.be_water_prices.coordinator import WaterCoordinator

    freezer.move_to("2026-10-15 10:00:00+00:00")
    tariff = _fresh_tariff()
    now = datetime.now(UTC)
    assert WaterCoordinator._is_stale(tariff, now - timedelta(days=36, seconds=-1)) is False
    assert WaterCoordinator._is_stale(tariff, now - timedelta(days=36)) is True


@pytest.mark.asyncio
async def test_the_cost_floor_does_not_outlive_a_social_tariff_being_granted(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Granted in July, the running bill stayed on the old figure until January."""
    hass.states.async_set("sensor.water_meter", "4100")

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={
            CONF_CONSUMPTION_M3_PER_YEAR: 80,
            CONF_WATER_METER_SENSOR: "sensor.water_meter",
            CONF_PERSONS: 1,
        },
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    # A floor a previous run measured for a one-resident household with no
    # social tariff, far above what the same water costs once it is on.
    hass_storage[f"{DOMAIN}.{entry.entry_id}.ytd"] = {
        "version": 1,
        "minor_version": 2,
        "data": {
            "meter": "sensor.water_meter",
            "year": dt_util.now().year,
            "m3": 100.0,
            "cost": 999.0,
            "offset_m3": 4000.0,
            "basis": _cost_basis(
                utility="vivaqua", commune=None, persons=1, social=False, card_year=2026
            ),
        },
    }

    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(side_effect=RecorderUnavailable("database is locked")),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        # Same household as the record: the floor still stands.

        # Now a resident is registered. The bill is lower for the rest of
        # the year and the floor must not hold it up.
        hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_PERSONS: 3})
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator.data.current_year_cost_eur is not None
        assert coordinator.data.current_year_cost_eur < 999.0
        assert coordinator._ytd.basis == _cost_basis(
            utility="vivaqua", commune=None, persons=3, social=False, card_year=2026
        )


@pytest.mark.asyncio
async def test_a_unit_home_assistant_cannot_convert_is_not_read_as_cubic_metres(
    hass: HomeAssistant,
) -> None:
    """A meter labelled 'l' published 100000 m3 and a bill of 1.04 M EUR."""
    from custom_components.be_water_prices.meter_reads import RecorderUnavailable, _recorder_ytd_m3

    instance = MagicMock()

    async def _run(func: Any, *args: Any) -> Any:
        return func(*args)

    instance.async_add_executor_job = _run

    def _stats(*_args: Any) -> Any:  # pragma: no cover - must not be reached
        raise AssertionError("the query ran before the unit was checked")

    with (
        patch(
            "homeassistant.components.recorder.statistics.get_metadata",
            return_value={"sensor.wm": (1, {"unit_of_measurement": "l"})},
        ),
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            new=_stats,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
        pytest.raises(RecorderUnavailable, match="cannot convert"),
    ):
        await _recorder_ytd_m3(hass, "sensor.wm", date(2026, 1, 1), date(2026, 3, 1))


@pytest.mark.asyncio
async def test_a_litre_meter_spelt_the_way_home_assistant_knows_is_read(
    hass: HomeAssistant,
) -> None:
    """'L' is convertible, so the recorder really does hand back cubic metres."""
    from custom_components.be_water_prices.meter_reads import _recorder_ytd_m3

    instance = MagicMock()

    async def _run(func: Any, *args: Any) -> Any:
        return func(*args)

    instance.async_add_executor_job = _run

    def _stats(*_args: Any) -> Any:
        return {"sensor.wm": [{"change": 0.3, "state": 10.3, "sum": 10.3}]}

    with (
        patch(
            "homeassistant.components.recorder.statistics.get_metadata",
            return_value={"sensor.wm": (1, {"unit_of_measurement": "L"})},
        ),
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            new=_stats,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        total, *_ = await _recorder_ytd_m3(hass, "sensor.wm", date(2026, 1, 1), date(2026, 3, 1))
    assert total == pytest.approx(0.3)


@pytest.mark.asyncio
async def test_several_energy_water_sources_raise_a_repair(hass: HomeAssistant) -> None:
    """A hot-water sub-meter listed first billed 30 of 100 m3, with a log line."""
    from homeassistant.helpers import issue_registry as ir

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    async def _discover(_hass: HomeAssistant, _ours: Any = ()) -> tuple[str | None, int]:
        return "sensor.hot_water", 2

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
            "custom_components.be_water_prices.coordinator_meter._discover_energy_water_meter",
            new=_discover,
        ),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(20.0, 0.0, None)),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        issue = ir.async_get(hass).async_get_issue(DOMAIN, coordinator.several_meters_issue_id)
        assert issue is not None
        assert issue.translation_placeholders == {"utility": "VIVAQUA", "count": "2"}


@pytest.mark.asyncio
async def test_one_energy_water_source_raises_nothing(hass: HomeAssistant) -> None:
    from homeassistant.helpers import issue_registry as ir

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    async def _discover(_hass: HomeAssistant, _ours: Any = ()) -> tuple[str | None, int]:
        return "sensor.wm", 1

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
            "custom_components.be_water_prices.coordinator_meter._discover_energy_water_meter",
            new=_discover,
        ),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(20.0, 0.0, None)),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert (
            ir.async_get(hass).async_get_issue(DOMAIN, coordinator.several_meters_issue_id) is None
        )


@pytest.mark.asyncio
async def test_a_round_that_crosses_midnight_prices_the_year_it_is_for(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 31 December tick whose query ran past midnight priced one day elapsed."""
    from datetime import date as _date
    from types import SimpleNamespace

    from custom_components.be_water_prices import coordinator as co
    from custom_components.be_water_prices.pricing import compute_annual_cost

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="VIVAQUA",
        data={CONF_UTILITY: "vivaqua"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80},
        unique_id=f"{DOMAIN}_vivaqua",
    )
    entry.add_to_hass(hass)
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=AsyncMock())
    with patch("custom_components.be_water_prices.coordinator.get", return_value=fake):
        coordinator = co.WaterCoordinator(hass, entry)

    tariff = _fresh_tariff()

    class _NewYear:
        @staticmethod
        def now() -> Any:
            return SimpleNamespace(year=2027, date=lambda: _date(2027, 1, 1))

    from custom_components.be_water_prices import coordinator_ytd

    monkeypatch.setattr(coordinator_ytd, "dt_util", _NewYear)
    closing = coordinator._ytd_cost_from_m3(tariff, 80.0, 2026)
    monkeypatch.undo()

    # The closing year is billed as a full year, not as one day of the next.
    assert closing == compute_annual_cost(tariff, 80.0, 1)


@pytest.mark.asyncio
async def test_the_tick_after_a_swap_asks_the_recorder(hass: HomeAssistant) -> None:
    """Without it a meter that was merely offline billed its whole lifetime."""
    from custom_components.be_water_prices import coordinator as co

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=AsyncMock())
    with patch("custom_components.be_water_prices.coordinator.get", return_value=fake):
        coordinator = co.WaterCoordinator(hass, entry)

    # A round that re-anchors on a new register sets the flag...
    coordinator._ytd = co._YtdCycle(
        meter="sensor.water_meter", year=dt_util.now().year, m3=40.0, offset_m3=1194.5
    )
    coordinator._ytd_hold_run = 2
    coordinator._ytd_hold_span_s = 700.0
    coordinator._ytd_run_m3 = 0.0
    coordinator._ytd_high_m3 = 1234.5
    coordinator._fold_cycle(
        _fresh_tariff(),
        meter="sensor.water_meter",
        now_year=dt_util.now().year,
        reading=0.0,
        recorder_m3=None,
        recorder_taken_back=0.0,
        recorder_since=None,
        recorder_has_statistic=False,
    )
    assert coordinator._ytd_arbitrate is True

    # ...and the next tick spends it on a recorder query.
    hass.states.async_set("sensor.water_meter", "1234.6")
    jan_1 = dt_util.start_of_local_day(date(dt_util.now().year, 1, 1)).timestamp()
    recorder = AsyncMock(return_value=(40.1, 0.0, jan_1))
    with patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder):
        await coordinator._compute_ytd(_fresh_tariff())
    recorder.assert_awaited()
    assert coordinator._ytd_arbitrate is False


@pytest.mark.asyncio
async def test_a_replaced_meter_is_tracked_live_after_the_recorder_tick(
    hass: HomeAssistant,
) -> None:
    """The recorder's year keeps the old meter's water after a swap.

    The new register reads below it, so the swap has to be remembered
    past the round that found it, or the frame stays on the swap reading
    and live readings stop moving the year.
    """
    from custom_components.be_water_prices import coordinator as co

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=AsyncMock())
    with patch("custom_components.be_water_prices.coordinator.get", return_value=fake):
        coordinator = co.WaterCoordinator(hass, entry)

    year = dt_util.now().year
    coordinator._ytd = co._YtdCycle(meter="sensor.water_meter", year=year, m3=60.0, offset_m3=940.0)
    coordinator._ytd_hold_run = 2
    coordinator._ytd_hold_span_s = 700.0
    coordinator._ytd_run_m3 = 1.1
    coordinator._ytd_high_m3 = 1000.0
    swap, _ = coordinator._fold_cycle(
        _fresh_tariff(),
        meter="sensor.water_meter",
        now_year=year,
        reading=1.2,
        recorder_m3=None,
        recorder_taken_back=0.0,
        recorder_since=None,
        recorder_has_statistic=False,
    )
    assert swap == 0.0

    hass.states.async_set("sensor.water_meter", "1.2")
    recorder = AsyncMock(return_value=(60.3, 0.0, None))
    with patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder):
        tick, _ = await coordinator._compute_ytd(_fresh_tariff())
    assert tick == 60.3

    live, _ = coordinator._fold_cycle(
        _fresh_tariff(),
        meter="sensor.water_meter",
        now_year=year,
        reading=5.0,
        recorder_m3=None,
        recorder_taken_back=0.0,
        recorder_since=None,
        recorder_has_statistic=False,
    )
    assert live == pytest.approx(64.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_state", ["unavailable", "1.2"])
async def test_a_replaced_meter_is_tracked_live_across_a_restart(
    hass: HomeAssistant, hass_storage: dict[str, Any], startup_state: str
) -> None:
    """A restart between a swap and its first tick must not lose the swap.

    Both the request for that tick and what the swap means for the frame
    used to be held in memory only. With the meter in sight at startup
    nothing asked the recorder and the year stayed on the new register.
    With it out of sight the recorder was asked, but the frame was never
    put under its figure and the year moved only once a day after that.
    """
    from custom_components.be_water_prices import coordinator as co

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=AsyncMock())
    with patch("custom_components.be_water_prices.coordinator.get", return_value=fake):
        before = co.WaterCoordinator(hass, entry)

    year = dt_util.now().year
    before._ytd = co._YtdCycle(
        meter="sensor.water_meter", year=year, m3=60.0, offset_m3=940.0, recorder_hwm=59.5
    )
    before._ytd_hold_run = 2
    before._ytd_hold_span_s = 700.0
    before._ytd_run_m3 = 1.1
    before._ytd_high_m3 = 1000.0
    swap, _ = before._fold_cycle(
        _fresh_tariff(),
        meter="sensor.water_meter",
        now_year=year,
        reading=1.2,
        recorder_m3=None,
        recorder_taken_back=0.0,
        recorder_since=None,
        recorder_has_statistic=False,
    )
    assert swap == 0.0
    await before._store.async_save(before._cycle_state())

    with patch("custom_components.be_water_prices.coordinator.get", return_value=fake):
        after = co.WaterCoordinator(hass, entry)
    await after.async_load_ytd_state()
    assert after._ytd == before._ytd

    hass.states.async_set("sensor.water_meter", startup_state)
    recorder = AsyncMock(return_value=(60.3, 0.0, None))
    with patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder):
        startup, _ = await after._compute_ytd(_fresh_tariff())
    recorder.assert_awaited()
    assert startup == 60.3

    def _live(reading: float) -> float | None:
        m3, _ = after._fold_cycle(
            _fresh_tariff(),
            meter="sensor.water_meter",
            now_year=year,
            reading=reading,
            recorder_m3=None,
            recorder_taken_back=0.0,
            recorder_since=None,
            recorder_has_statistic=False,
        )
        return m3

    # The restart cost the highest reading the meter had shown, and nothing
    # rebuilds the frame without one, so the startup tick cannot.
    assert _live(1.5) == 60.3

    hass.states.async_set("sensor.water_meter", "2.0")
    recorder = AsyncMock(return_value=(60.8, 0.0, None))
    with patch("custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3", new=recorder):
        tick, _ = await after._compute_ytd(_fresh_tariff())
    assert tick == 60.8

    assert _live(5.0) == pytest.approx(63.8)


@pytest.mark.asyncio
async def test_a_swap_moves_the_sensors_reset_to_its_start(hass: HomeAssistant) -> None:
    """A confirmed swap restarts the year, and the YTD sensors' reset with it.

    The start goes out with the figures, which is where the sensors read
    it, including from the live path that usually finds the swap. It is
    persisted with the cycle too, so a restart does not take the reset
    back to 1 January, which Home Assistant would count as another year.
    """
    from homeassistant.helpers import entity_registry as er

    from custom_components.be_water_prices.coordinator_store import _cycle_from_record

    hass.states.async_set("sensor.water_meter", "1000.0")
    failing = False

    async def _fetch(_session: Any) -> WaterTariff:
        if failing:
            raise ExtractorError("HTTP 503 from upstream")
        return _fresh_tariff()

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
    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            AsyncMock(return_value=(60.0, 0.0, None)),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        entity_id = er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_ytd_consumption"
        )
        assert entity_id is not None
        jan1 = dt_util.now().replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)

        def _last_reset() -> Any:
            state = hass.states.get(entity_id)
            assert state is not None
            return dt_util.parse_datetime(state.attributes["last_reset"])

        assert coordinator.data.ytd_consumption_m3 == 60.0
        assert coordinator.data.ytd_started_at is None
        assert _last_reset() == jan1

        # Two low readings already seen far enough apart; this one confirms.
        coordinator._ytd_hold_run = 2
        coordinator._ytd_hold_span_s = 700.0
        coordinator._ytd_run_m3 = 1.1
        hass.states.async_set("sensor.water_meter", "1.2")
        await hass.async_block_till_done()

        assert coordinator.data.ytd_consumption_m3 == 0.0
        started = coordinator.data.ytd_started_at
        assert started is not None and started > jan1
        assert _last_reset() == started
        restored = _cycle_from_record(coordinator._cycle_state())
        assert restored is not None and restored.started == started

        # A round served from the held snapshot carries the start as well,
        # so a tariff outage does not take the reset back to 1 January.
        failing = True
        let_the_fetch_interval_pass(coordinator)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert coordinator.data.last_error
        assert coordinator.data.ytd_started_at == started
        assert _last_reset() == started


def test_both_halves_of_the_meter_path_accept_the_same_units() -> None:
    """The two guards have drifted apart twice, in opposite directions.

    First the recorder side refused a unitless meter the live side reads
    as cubic metres, so fresh installs never anchored. Then ASCII m3 went
    the other way: the recorder took it and the live path handed it to
    the converter, which does not know it, so every reading was dropped
    and a meter with no compiled statistics yet left the year at zero.
    """
    from homeassistant.core import State

    from custom_components.be_water_prices.meter_reads import (
        _ALREADY_CUBIC_METRES,
        _state_volume_m3,
    )

    for unit in _ALREADY_CUBIC_METRES:
        attributes = {} if unit is None else {"unit_of_measurement": unit}
        assert _state_volume_m3(State("sensor.wm", "40.0", attributes)) == 40.0, unit
    # And a unit that really does need converting still is converted.
    assert _state_volume_m3(
        State("sensor.wm", "40000", {"unit_of_measurement": "L"})
    ) == pytest.approx(40.0)
    # A unit that is not a volume at all is still refused.
    assert _state_volume_m3(State("sensor.wm", "40.0", {"unit_of_measurement": "kWh"})) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("unit", [None, "m3", "m\u00b3", "L"])
async def test_a_unit_the_recorder_needs_no_help_with_is_read(
    hass: HomeAssistant, unit: str | None
) -> None:
    """The guard must accept exactly what the live path accepts.

    _state_volume_m3 reads a unitless meter as cubic metres and calls that
    the common case, so refusing it here blanked the year on a meter that
    had always been read correctly. ASCII m3 is the same from the other
    side: nothing to convert, nothing to get wrong.
    """
    from custom_components.be_water_prices.meter_reads import _recorder_ytd_m3

    instance = MagicMock()

    async def _run(func: Any, *args: Any) -> Any:
        return func(*args)

    instance.async_add_executor_job = _run

    def _stats(*_args: Any) -> Any:
        return {"sensor.wm": [{"change": 0.3, "state": 10.3, "sum": 10.3}]}

    with (
        patch(
            "homeassistant.components.recorder.statistics.get_metadata",
            return_value={"sensor.wm": (1, {"unit_of_measurement": unit})},
        ),
        patch(
            "homeassistant.components.recorder.statistics.statistics_during_period",
            new=_stats,
        ),
        patch("homeassistant.components.recorder.get_instance", return_value=instance),
    ):
        total, *_ = await _recorder_ytd_m3(hass, "sensor.wm", date(2026, 1, 1), date(2026, 3, 1))
    assert total == pytest.approx(0.3)


@pytest.mark.asyncio
async def test_first_anchor_keeps_a_floor_it_can_account_for(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The anchor path must not clear a floor measured for this household.

    Clearing it there lets a tariff fetch that came back cheaper publish a
    decrease, and after a restart the anchor tick is the path that runs,
    so the floor persisted to survive restarts was the one thrown away.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        # Cheaper rates than the ones that set the persisted floor.
        return replace(_fresh_tariff(), linear_eur_per_m3=1.20)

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
        "minor_version": 2,
        "data": {
            "meter": "sensor.water_meter",
            "year": dt_util.now().year,
            "m3": None,
            "cost": 177.25,
            "offset_m3": None,
            "basis": _cost_basis(
                utility="vivaqua", commune=None, persons=1, social=False, card_year=2026
            ),
        },
    }

    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(30.0, 0.0, None)),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator.data.ytd_consumption_m3 == 30.0
        assert coordinator.data.current_year_cost_eur == 177.25


@pytest.mark.asyncio
async def test_a_floor_measured_by_an_earlier_release_is_rebuilt_once(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """The one-time cost of keying the floor on the release.

    A rate this integration corrects downwards looks exactly like the
    transiently cheaper fetch the floor exists for, so the correction only
    reached the running bill in January. The release is part of the basis
    now, which means one rebuild on upgrade and the corrected figure the
    same day. Pinned here so it stays one rebuild.
    """
    hass.states.async_set("sensor.water_meter", "100")

    async def _fetch(_session: Any) -> WaterTariff:
        return replace(_fresh_tariff(), linear_eur_per_m3=1.20)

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
        "minor_version": 2,
        "data": {
            "meter": "sensor.water_meter",
            "year": dt_util.now().year,
            "m3": None,
            "cost": 177.25,
            "offset_m3": None,
            # The shape v0.7.9 wrote: the household, and no release.
            "basis": "vivaqua||1|False",
        },
    }

    fake = WaterExtractor(id="vivaqua", label="VIVAQUA", region="brussels", fetch=_fetch)
    with (
        patch("custom_components.be_water_prices.coordinator.get", return_value=fake),
        patch(
            "custom_components.be_water_prices.coordinator_ytd._recorder_ytd_m3",
            new=AsyncMock(return_value=(30.0, 0.0, None)),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        assert coordinator.data.ytd_consumption_m3 == 30.0
        # Rebuilt from what the cheaper card actually costs, not held at 177.25.
        assert coordinator.data.current_year_cost_eur is not None
        assert coordinator.data.current_year_cost_eur < 177.25
        assert coordinator._ytd.basis == _cost_basis(
            utility="vivaqua", commune=None, persons=1, social=False, card_year=2026
        )


@pytest.mark.asyncio
async def test_a_postcode_that_now_resolves_elsewhere_says_so(
    hass: HomeAssistant, issue_registry: Any
) -> None:
    """v2 entries keep the postcode so a resolver fix can reach them.

    Nothing read it. resolve_candidates is called from the config flow
    alone, so an entry set up before a correction keeps the operator that
    was wrong when it installed: twelve postcodes moved from Pidpa to
    Water-link and every entry already on one kept paying 121.09 EUR a
    year too much with no signal anywhere.
    """

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Pidpa",
        data={CONF_UTILITY: "pidpa"},
        # 2100 is Deurne, which is the city of Antwerp and Water-link's.
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80, CONF_POSTCODE: "2100"},
        unique_id=f"{DOMAIN}_pidpa",
    )
    entry.add_to_hass(hass)
    from custom_components.be_water_prices.providers import get as real_get

    fake = WaterExtractor(id="pidpa", label="Pidpa", region="flanders", fetch=_fetch)

    def _get(utility_id: str) -> WaterExtractor:
        # Only the entry's own operator is stubbed; the one its postcode
        # resolves to has to come from the real registry or the notice
        # would name whatever the stub happens to be called.
        return fake if utility_id == "pidpa" else real_get(utility_id)

    with patch("custom_components.be_water_prices.coordinator.get", new=_get):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data
        issue = issue_registry.async_get_issue(DOMAIN, coordinator.operator_issue_id)
        assert issue is not None
        assert issue.translation_placeholders == {"utility": "Pidpa", "resolved": "Water-link"}


@pytest.mark.asyncio
async def test_a_postcode_that_still_resolves_here_is_left_alone(
    hass: HomeAssistant, issue_registry: Any
) -> None:
    """And a split postcode counts as resolving: the household picked one."""

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    for postcode, utility in (("2440", "pidpa"), ("1770", "farys")):
        entry = MockConfigEntry(
            domain=DOMAIN,
            title=utility,
            data={CONF_UTILITY: utility},
            options={CONF_CONSUMPTION_M3_PER_YEAR: 80, CONF_POSTCODE: postcode},
            unique_id=f"{DOMAIN}_{utility}_{postcode}",
        )
        entry.add_to_hass(hass)
        fake = WaterExtractor(id=utility, label=utility, region="flanders", fetch=_fetch)
        with patch("custom_components.be_water_prices.coordinator.get", return_value=fake):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            coordinator = entry.runtime_data
            assert issue_registry.async_get_issue(DOMAIN, coordinator.operator_issue_id) is None, (
                postcode
            )


@pytest.mark.asyncio
async def test_an_operator_picked_by_hand_is_left_alone_until_the_resolver_changes(
    hass: HomeAssistant, issue_registry: Any
) -> None:
    """A household that overrode the resolver is not told to switch back.

    The reconfigure flow records what the postcode resolved to when the
    operator was picked by hand against it. While the resolver still
    says that, the pick stands; once it says something else, that is a
    correction the household has not seen yet.
    """

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    from custom_components.be_water_prices.providers import get as real_get

    fake = WaterExtractor(id="water_link", label="Water-link", region="flanders", fetch=_fetch)

    def _get(utility_id: str) -> WaterExtractor:
        return fake if utility_id == "water_link" else real_get(utility_id)

    # 2440 resolves to Pidpa alone. The second entry recorded an answer
    # the resolver no longer gives.
    for recorded, raised in ((["pidpa"], False), (["farys"], True)):
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="Water-link",
            data={CONF_UTILITY: "water_link"},
            options={
                CONF_CONSUMPTION_M3_PER_YEAR: 80,
                CONF_POSTCODE: "2440",
                CONF_POSTCODE_RESOLVED: recorded,
            },
            unique_id=f"{DOMAIN}_water_link_{recorded[0]}",
        )
        entry.add_to_hass(hass)
        with patch("custom_components.be_water_prices.coordinator.get", new=_get):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            coordinator = entry.runtime_data
            issue = issue_registry.async_get_issue(DOMAIN, coordinator.operator_issue_id)
            assert (issue is not None) is raised, recorded
            if raised:
                assert issue.translation_placeholders == {
                    "utility": "Water-link",
                    "resolved": "Pidpa",
                }


@pytest.mark.asyncio
async def test_picking_the_same_operator_again_settles_an_older_hand_pick(
    hass: HomeAssistant, issue_registry: Any
) -> None:
    """The way out the operator_moved card offers really works.

    An operator picked by hand on an older release left no record of
    what the postcode resolved to, so the card cannot tell that pick
    from a resolver correction and raises. Picking the same operator
    again under Pick the utility directly must record the answer, keep
    the saved commune and clear the card, even though nothing else on
    the entry changes.
    """

    async def _fetch(_session: Any) -> WaterTariff:
        return _fresh_tariff()

    from custom_components.be_water_prices.providers import get as real_get

    fake = WaterExtractor(id="water_link", label="Water-link", region="flanders", fetch=_fetch)

    def _get(utility_id: str) -> WaterExtractor:
        return fake if utility_id == "water_link" else real_get(utility_id)

    # 2440 resolves to Pidpa alone; the household chose Water-link.
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Water-link",
        data={CONF_UTILITY: "water_link"},
        options={
            CONF_CONSUMPTION_M3_PER_YEAR: 80,
            CONF_POSTCODE: "2440",
            CONF_COMMUNE: "Edegem",
            CONF_COMMUNE_LABEL: "Edegem",
        },
        unique_id=f"{DOMAIN}_water_link",
    )
    entry.add_to_hass(hass)
    communes = (
        CommuneOption(id="Antwerpen", label="Antwerpen"),
        CommuneOption(id="Edegem", label="Edegem"),
    )
    with (
        patch("custom_components.be_water_prices.coordinator.get", new=_get),
        patch(
            "custom_components.be_water_prices.config_flow._async_communes",
            return_value=communes,
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        issue_id = entry.runtime_data.operator_issue_id
        assert issue_registry.async_get_issue(DOMAIN, issue_id) is not None

        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "reconfigure_manual"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_UTILITY: "water_link"}
        )
        assert result["step_id"] == "reconfigure_commune"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_COMMUNE: "Edegem"}
        )
        await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_UTILITY] == "water_link"
    assert entry.options[CONF_COMMUNE] == "Edegem"
    assert entry.options[CONF_POSTCODE_RESOLVED] == ["pidpa"]
    assert issue_registry.async_get_issue(DOMAIN, issue_id) is None


async def _down(_session: Any) -> WaterTariff:
    raise ExtractorError("HTTP 503 from upstream")


_ARCHIVE = "https://raw.githubusercontent.com/renaudallard/be_price_cards/main/water"


@pytest.mark.asyncio
async def test_an_archived_row_is_addressed_by_utility_commune_and_month(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Where a stored row is read from: the archive's rows, the utility,
    the commune id with everything that is not a path percent-encoded so
    De Watergroep's braces reach the file of that name, and the month."""
    from custom_components.be_water_prices.providers import _archive as module

    asked: list[str] = []
    session: Any = None

    async def fetch(_session: Any, url: str) -> str:
        asked.append(url)
        return '{"utility": "swde"}'

    monkeypatch.setattr(module, "fetch_text", fetch)
    assert await _archived_row(session, "swde", "default", date(2026, 9, 15)) == {"utility": "swde"}
    await _archived_row(session, "pidpa", "geel", date(2026, 1, 7))
    await _archived_row(session, "de_watergroep", "{004FE42A-CC2E}", date(2026, 12, 31))
    assert asked == [
        f"{_ARCHIVE}/cards/swde/default/2026-09.json",
        f"{_ARCHIVE}/cards/pidpa/geel/2026-01.json",
        f"{_ARCHIVE}/cards/de_watergroep/%7B004FE42A-CC2E%7D/2026-12.json",
    ]


@pytest.mark.asyncio
async def test_an_unreadable_archived_row_is_no_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """A month the archive does not hold answers 404, and a truncated or
    rewritten file is not a card. Both leave the caller with nothing to
    serve rather than an exception out of a failing refresh."""
    from custom_components.be_water_prices.providers import _archive as module

    answers: list[Any] = [ExtractorError("HTTP 404"), "not json", "[]", '"a string"']
    session: Any = None

    async def fetch(_session: Any, _url: str) -> str:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return str(answer)

    monkeypatch.setattr(module, "fetch_text", fetch)
    for _ in range(4):
        assert await _archived_row(session, "swde", "default", date(2026, 9, 15)) is None


@pytest.mark.asyncio
async def test_a_first_refresh_that_fails_serves_the_archived_card(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nothing cached and the utility down, the entry loads on the
    card the project's archive captured, dated the capture day and
    carrying the failure, and that card is what later failures serve."""
    from custom_components.be_water_prices import coordinator as module
    from custom_components.be_water_prices.providers.base import tariff_to_dict

    asked: list[tuple[str, str, date]] = []
    # Recent enough that the adopted card is not stale, and this year's,
    # so the refresh below has no reason to ask the archive a second time.
    seen_on = dt_util.now().date() - timedelta(days=5)
    row = {
        **tariff_to_dict(_this_years_card()),
        "_seen_on": seen_on.isoformat(),
        "_sources": [],
    }

    async def archived(_session: Any, utility: str, commune: str, month: date) -> Any:
        asked.append((utility, commune, month))
        return row if len(asked) == 2 else None

    monkeypatch.setattr(module, "_archived_row", archived)
    entry = await _setup_entry(hass, _down)
    coordinator = entry.runtime_data
    data = coordinator.data
    assert data.tariff == _this_years_card()
    assert data.fetched_at.date() == seen_on
    assert "HTTP 503" in data.last_error
    today = dt_util.now().date()
    assert asked == [
        ("vivaqua", "default", today),
        ("vivaqua", "default", today.replace(day=1) - timedelta(days=1)),
    ]
    # The next failure serves it as the cached snapshot, archive not asked.
    let_the_fetch_interval_pass(coordinator)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.data.tariff is data.tariff
    assert len(asked) == 2


@pytest.mark.asyncio
async def test_a_stale_snapshot_follows_the_archive(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An outage that outlives the staleness window keeps up with the
    archive: a failing refresh on a stale snapshot asks again and takes
    the capture that is newer than what it holds, and keeps what it holds
    when the archive has nothing newer."""
    from custom_components.be_water_prices import coordinator as module
    from custom_components.be_water_prices.providers.base import tariff_to_dict

    today = dt_util.now().date()

    def _row(label: str, days_ago: int) -> dict[str, Any]:
        return {
            **tariff_to_dict(replace(_fresh_tariff(), publication_label=label)),
            "_seen_on": (today - timedelta(days=days_ago)).isoformat(),
            "_sources": [],
        }

    # Both captures are stale whatever the hour, so the run does not turn
    # on where the 35-day boundary falls today.
    older = _row("VIVAQUA archived in the spring", 45)
    newer = _row("VIVAQUA archived in the summer", 40)
    holds = {"row": older}
    asked = 0

    async def archived(_session: Any, _utility: str, _commune: str, month: date) -> Any:
        nonlocal asked
        asked += 1
        return holds["row"] if month == today else None

    monkeypatch.setattr(module, "_archived_row", archived)
    entry = await _setup_entry(hass, _down)
    coordinator = entry.runtime_data
    assert coordinator.data.snapshot_stale
    assert coordinator.data.tariff.publication_label == "VIVAQUA archived in the spring"
    assert asked == 1

    holds["row"] = newer
    let_the_fetch_interval_pass(coordinator)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.data.tariff.publication_label == "VIVAQUA archived in the summer"
    assert coordinator.data.fetched_at.date() == today - timedelta(days=40)
    assert asked == 2

    # The archive answering with an older capture than the one being
    # served leaves it where it is.
    holds["row"] = older
    let_the_fetch_interval_pass(coordinator)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.data.tariff.publication_label == "VIVAQUA archived in the summer"
    assert asked == 3


@pytest.mark.asyncio
async def test_a_failing_refresh_folds_the_year_once(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whichever card a failing refresh ends up serving, the year is
    folded once: the cycle counts the rounds it has seen, so a second fold
    in the same refresh would let one meter reading confirm itself."""
    from custom_components.be_water_prices import coordinator as module
    from custom_components.be_water_prices.providers.base import tariff_to_dict

    today = dt_util.now().date()
    row = {
        **tariff_to_dict(_fresh_tariff()),
        "_seen_on": (today - timedelta(days=45)).isoformat(),
        "_sources": [],
    }

    async def archived(_session: Any, _utility: str, _commune: str, month: date) -> Any:
        return row if month == today else None

    monkeypatch.setattr(module, "_archived_row", archived)
    entry = await _setup_entry(hass, _down)
    coordinator = entry.runtime_data
    # Stale, so the refresh below asks the archive, and the archive has
    # nothing newer than the card it already handed over.
    assert coordinator.data.snapshot_stale

    folds = 0
    fold = coordinator._compute_ytd

    async def counted(tariff: WaterTariff) -> Any:
        nonlocal folds
        folds += 1
        return await fold(tariff)

    monkeypatch.setattr(coordinator, "_compute_ytd", counted)
    let_the_fetch_interval_pass(coordinator)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert folds == 1


@pytest.mark.asyncio
async def test_a_fetch_sees_the_archive_switched_off_with_the_option(
    hass: HomeAssistant,
) -> None:
    """AIEC reads its picture's text from the archive inside the fetch, so
    the card_archive option has to reach the fetch too, not only the
    failed-refresh path."""
    from custom_components.be_water_prices.const import CONF_CARD_ARCHIVE
    from custom_components.be_water_prices.providers import _archive

    seen: list[bool] = []

    async def fetch(_session: Any) -> WaterTariff:
        seen.append(_archive._ARCHIVE_READS.get())
        return _fresh_tariff()

    await _setup_entry(hass, fetch, options={CONF_CARD_ARCHIVE: False})
    assert seen == [False]


@pytest.mark.asyncio
async def test_the_archive_is_not_asked_when_switched_off(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.be_water_prices import coordinator as module
    from custom_components.be_water_prices.const import CONF_CARD_ARCHIVE

    asked = 0

    async def archived(*_args: Any) -> Any:
        nonlocal asked
        asked += 1
        return None

    monkeypatch.setattr(module, "_archived_row", archived)
    entry = await _setup_entry(hass, _down, options={CONF_CARD_ARCHIVE: False}, loads=False)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert asked == 0
    # And with nothing archived the refresh fails as before.
    entry = await _setup_entry(hass, _down, loads=False)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    # A full miss walks a year of months and gives up there.
    assert asked == 12


@pytest.mark.asyncio
async def test_the_archive_is_walked_back_month_by_month(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row of a utility the daily run cannot reach is only as recent
    as the last hand-run, so the walk goes back a month at a time and
    stops at the first month that holds one."""
    from custom_components.be_water_prices import coordinator as module
    from custom_components.be_water_prices.providers.base import tariff_to_dict

    months = [dt_util.now().date()]
    for _ in range(5):
        months.append(months[-1].replace(day=1) - timedelta(days=1))
    stored = months[-1]
    row = {
        **tariff_to_dict(_fresh_tariff()),
        "_seen_on": stored.isoformat(),
        "_sources": [],
    }
    asked: list[date] = []

    async def archived(_session: Any, _utility: str, _commune: str, month: date) -> Any:
        asked.append(month)
        return row if (month.year, month.month) == (stored.year, stored.month) else None

    monkeypatch.setattr(module, "_archived_row", archived)
    entry = await _setup_entry(hass, _down)
    coordinator = entry.runtime_data
    assert coordinator.data.fetched_at.date() == stored
    assert coordinator.data.snapshot_stale
    # One month per ask, newest first, and nothing beyond the hit.
    assert asked == months


@pytest.mark.asyncio
async def test_an_archived_commune_row_is_relabelled_for_the_household(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.be_water_prices import coordinator as module
    from custom_components.be_water_prices.providers.base import tariff_to_dict

    tariff = replace(_fresh_tariff(), publication_label="Tarieven 2026 (25071)")
    row = {**tariff_to_dict(tariff), "_seen_on": "2026-09-10", "_commune": "25071"}
    asked: list[str] = []

    async def archived(_session: Any, _utility: str, commune: str, _month: date) -> Any:
        asked.append(commune)
        return row

    async def for_commune(_session: Any, _commune: str) -> WaterTariff:
        raise ExtractorError("HTTP 503 from upstream")

    monkeypatch.setattr(module, "_archived_row", archived)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Farys",
        data={CONF_UTILITY: "farys"},
        options={
            CONF_CONSUMPTION_M3_PER_YEAR: 80,
            CONF_COMMUNE: "25071",
            CONF_COMMUNE_LABEL: "9000 - Gent-centrum (Gent)",
        },
        unique_id=f"{DOMAIN}_farys",
    )
    entry.add_to_hass(hass)
    fake = WaterExtractor(
        id="farys",
        label="Farys",
        region="flanders",
        fetch=_down,
        fetch_for_commune=for_commune,
    )
    with patch("custom_components.be_water_prices.coordinator.get", return_value=fake):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert asked == ["25071"]
    label = entry.runtime_data.data.tariff.publication_label
    assert label == "Tarieven 2026 (9000 - Gent-centrum (Gent))"


@pytest.mark.asyncio
async def test_a_card_archived_this_morning_is_not_dated_after_now(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """A capture is stamped 06:00 UTC on the day it was seen. Read before
    that hour, a row written the same morning (or by a manual run in the
    night) came out dated in the future, which counts as stale, and the
    entry loaded on a card captured minutes ago with the Repair up."""
    from custom_components.be_water_prices import coordinator as module
    from custom_components.be_water_prices.providers.base import tariff_to_dict

    freezer.move_to("2026-09-01 05:40:00+00:00")
    row = {**tariff_to_dict(_fresh_tariff()), "_seen_on": "2026-09-01", "_sources": []}

    async def archived(_session: Any, _utility: str, _commune: str, _month: date) -> Any:
        return row

    monkeypatch.setattr(module, "_archived_row", archived)
    entry = await _setup_entry(hass, _down)
    data = entry.runtime_data.data
    assert data.fetched_at <= dt_util.utcnow()
    assert not data.snapshot_stale


def test_last_years_card_is_stale_from_1_april(freezer: Any) -> None:
    """A December card held into the new year stands until 31 March, as it
    does when an extractor serves it, and no longer than that."""
    from datetime import UTC, datetime

    from custom_components.be_water_prices.coordinator import WaterCoordinator

    december = _fresh_tariff(date(2026, 12, 31))
    freezer.move_to("2027-03-31 10:00:00+00:00")
    assert WaterCoordinator._is_stale(december, datetime.now(UTC)) is False
    freezer.move_to("2027-04-01 10:00:00+00:00")
    assert WaterCoordinator._is_stale(december, datetime.now(UTC)) is True
    # The grace never cuts short a card dated past it.
    longer = _fresh_tariff(date(2027, 12, 31))
    assert WaterCoordinator._is_stale(longer, datetime.now(UTC)) is False
    undated = replace(_fresh_tariff(), valid_until=None)
    assert WaterCoordinator._is_stale(undated, datetime.now(UTC)) is False


@pytest.mark.asyncio
async def test_a_december_card_held_into_january_is_not_stale(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Fetched on 31 December, the card still says 31 December. The first
    refresh in January that failed found it past its date and raised the
    stale-snapshot Repair, where the same card fetched that day would have
    stood until 31 March."""
    freezer.move_to("2026-12-31 12:00:00+00:00")
    up = {"value": True}

    async def _fetch(_session: Any) -> WaterTariff:
        if up["value"]:
            return _fresh_tariff(date(2026, 12, 31))
        raise ExtractorError("HTTP 503 from upstream")

    entry = await _setup_entry(hass, _fetch)
    coordinator = entry.runtime_data
    assert not coordinator.data.snapshot_stale

    up["value"] = False
    freezer.move_to("2027-01-02 10:00:00+00:00")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.data.last_error
    assert coordinator.data.tariff.valid_until == date(2026, 12, 31)
    assert not coordinator.data.snapshot_stale
    issue_reg = ir.async_get(hass)
    assert issue_reg.async_get_issue(DOMAIN, coordinator.stale_issue_id) is None

    freezer.move_to("2027-04-01 10:00:00+00:00")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.data.snapshot_stale
    assert issue_reg.async_get_issue(DOMAIN, coordinator.stale_issue_id) is not None


@pytest.mark.asyncio
async def test_a_failing_refresh_on_last_years_card_takes_the_archived_new_one(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, freezer: Any
) -> None:
    """Last year's card is not stale until 31 March, but the archive may
    already hold the new one. A failing refresh in January still asks, and
    takes a newer capture over the December card it holds."""
    from custom_components.be_water_prices import coordinator as module
    from custom_components.be_water_prices.providers.base import tariff_to_dict

    new_card = replace(
        _fresh_tariff(date(2027, 12, 31)),
        valid_from=date(2027, 1, 1),
        publication_label="VIVAQUA test 2027",
    )
    row = {**tariff_to_dict(new_card), "_seen_on": "2027-01-01", "_sources": []}

    async def archived(_session: Any, _utility: str, _commune: str, month: date) -> Any:
        return row if month.year == 2027 else None

    monkeypatch.setattr(module, "_archived_row", archived)
    freezer.move_to("2026-12-31 12:00:00+00:00")
    up = {"value": True}

    async def _fetch(_session: Any) -> WaterTariff:
        if up["value"]:
            return _fresh_tariff(date(2026, 12, 31))
        raise ExtractorError("HTTP 503 from upstream")

    entry = await _setup_entry(hass, _fetch)
    coordinator = entry.runtime_data
    assert coordinator.data.tariff.publication_label == "VIVAQUA test 2026"

    up["value"] = False
    freezer.move_to("2027-01-02 10:00:00+00:00")
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.data.tariff.publication_label == "VIVAQUA test 2027"
    assert not coordinator.data.snapshot_stale


@pytest.mark.asyncio
async def test_an_archive_that_does_not_answer_is_not_walked_past(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rate limit or a 5xx says nothing about whether the month is held.
    Read as a miss, the walk went on to an older month and served it,
    which in January is last year's card."""
    import json

    from custom_components.be_water_prices import coordinator as module
    from custom_components.be_water_prices.providers.base import (
        TransientFetchError,
        tariff_to_dict,
    )

    today = dt_util.now().date()
    older = {
        **tariff_to_dict(_fresh_tariff()),
        "_seen_on": (today - timedelta(days=40)).isoformat(),
        "_sources": [],
    }
    asked: list[str] = []

    async def fetch(_session: Any, url: str) -> str:
        asked.append(url)
        if f"/{today:%Y-%m}.json" in url:
            raise TransientFetchError("HTTP 429 fetching the archive")
        return json.dumps(older)

    from custom_components.be_water_prices.providers import _archive

    monkeypatch.setattr(_archive, "fetch_text", fetch)
    # The real reader, which conftest swaps out for the whole suite.
    monkeypatch.setattr(module, "_archived_row", _archived_row)
    entry = await _setup_entry(hass, _down, loads=False)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert len(asked) == 1
