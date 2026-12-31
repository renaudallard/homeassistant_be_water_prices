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

"""be_water_prices integration entry point.

Module-level imports stay free of ``homeassistant`` so the package is
importable from plain unit tests (the HA loader provides the modules
when the integration runs in HA proper).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.typing import ConfigType

    from .coordinator import WaterConfigEntry, WaterCoordinator

PLATFORMS = ["sensor", "button"]

SERVICE_REFRESH = "refresh"

# Set up from config entries only. Declared here and built on first read
# by __getattr__ below, which Home Assistant's lookup reaches: the CI
# checks import the extractors without Home Assistant installed, and that
# import runs this module.
CONFIG_SCHEMA: Callable[[dict[Any, Any]], dict[Any, Any]]


def __getattr__(name: str) -> Callable[[dict[Any, Any]], dict[Any, Any]]:
    if name == "CONFIG_SCHEMA":
        from homeassistant.helpers import config_validation as cv

        schema = cv.config_entry_only_config_schema(DOMAIN)
        globals()[name] = schema
        return schema
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services once, whatever the number of entries."""
    import asyncio

    import voluptuous as vol
    from homeassistant.core import ServiceCall
    from homeassistant.helpers import config_validation as cv
    from homeassistant.helpers.service import async_register_admin_service

    from .bill_cost import async_register_bill_cost
    from .coordinator import loaded_entries
    from .statistics import async_register_services

    async def _refresh(call: ServiceCall) -> None:
        # Done when the fetches are, so what follows the call reads the
        # tariff they give; the entries side by side. Each fetches however
        # recent its last fetch was (async_fetch_now).
        await asyncio.gather(
            *(
                entry.runtime_data.async_fetch_now()
                for entry in loaded_entries(hass, call.data.get("entry_id"))
            )
        )

    # For administrators only, as backfill_prices is: every call fetches and
    # parses every entry's tariff again, and any user, read-only ones
    # included, could repeat it at will. A call with no user, as an
    # automation's is, still goes through.
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REFRESH,
        _refresh,
        schema=vol.Schema({vol.Optional("entry_id"): cv.string}),
    )
    async_register_services(hass)
    async_register_bill_cost(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: WaterConfigEntry) -> bool:
    from homeassistant.core import callback
    from homeassistant.exceptions import ConfigEntryNotReady
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.util import dt as dt_util

    from .const import CONF_UTILITY, CONF_WATER_METER_SENSOR
    from .coordinator import WaterCoordinator
    from .providers import async_load as async_load_providers
    from .providers import get as get_extractor
    from .statistics import async_maybe_backfill_once, async_maybe_backfill_year

    # Drop any phantom commune id the runtime list_communes filter
    # blocks. Runs on every setup (not only v1->v2 migration) so a
    # future blocklist addition catches users who installed at v2
    # with what later became a phantom. Stash the pre-strip options so
    # a transient first-fetch failure (ConfigEntryNotReady) does not
    # leave the entry permanently stripped of a commune that could
    # come back into the blocklist's good graces later.
    original_options = dict(entry.options)
    _drop_phantom_commune_if_blocked(hass, entry)
    commune_dropped = entry.options != original_options

    # Build the extractor registry off the event loop: importing the
    # provider modules pulls in pdfplumber / BeautifulSoup / aiohttp and
    # reads manifest.json, blocking work HA forbids on the loop. The
    # synchronous get() inside WaterCoordinator then hits the cache.
    await async_load_providers(hass)
    # After the registry is warm, since this asks the extractor. Also
    # after the phantom drop above, so an entry that has just lost its
    # commune can be given the right one back.
    _adopt_commune_for_postcode(hass, entry)
    options_changed = entry.options != original_options
    # What this setup runs on. A change saved while it is under way finds no
    # listener yet, so it is looked for once there is one.
    data, options = entry.data, entry.options
    # Its first refresh leaves the reads of the meter's year out, since
    # Home Assistant waits on it; they are started below once it is in.
    coordinator = WaterCoordinator(hass, entry, defer_meter_history=True)
    # Restore the persisted YTD baseline before the first refresh so a
    # restart does not re-anchor the running cost down to the recorder's
    # trailing daily total.
    await coordinator.async_load_ytd_state()
    # And the last read of the meter's days, which the first refresh leaves
    # for later: the year figures stand where they stood meanwhile.
    await coordinator.async_load_metered_days()
    # And the last good card, so a restart while the utility is down serves
    # it instead of retrying setup until the utility is back.
    await coordinator.async_load_last_good()
    # Own the teardown before the first refresh, not after: that refresh
    # resolves the meter and subscribes to it, so a ConfigEntryNotReady
    # here would otherwise leave a live listener behind on every retry.
    # A no-op while nothing is subscribed.
    entry.async_on_unload(coordinator.async_unsub_live_tracking)
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        # Nothing is held to be stale or to project, so what stands is the
        # operator's before a reconfigure, and disabling the entry between
        # two attempts would leave it standing. The card about several
        # water meters turns on no operator, and one the user ignored would
        # be back once the site is, so it goes only once a meter is picked.
        gone = [
            coordinator.stale_issue_id,
            coordinator.projection_issue_id,
            coordinator.operator_issue_id,
        ]
        if entry.options.get(CONF_WATER_METER_SENSOR):
            gone.append(coordinator.several_meters_issue_id)
        for issue_id in gone:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
        # Not over what was saved meanwhile.
        if options_changed and entry.options == options:
            hass.config_entries.async_update_entry(entry, options=original_options)
        raise
    if commune_dropped:
        # Once it sticks, and once: said before the refresh it was repeated
        # on every retry, since the rollback above put the commune back.
        # Silently rewriting the options moved the bill to the operator-wide
        # default with nothing to tell the user why the figure changed. The
        # commune stays out of the log, and so does the entry title, which
        # users rename after their town.
        _LOGGER.warning(
            "%s: the saved commune is one the operator no longer serves; dropping it and "
            "pricing on the operator-wide default until a commune is picked again",
            get_extractor(entry.data[CONF_UTILITY]).label,
        )
    entry.runtime_data = coordinator
    # Home Assistant runs the on_unload callbacks when setup fails further
    # down as well, and never calls async_unload_entry for an entry that
    # did not load, so this is what retires the coordinator of a failed
    # setup and takes its Repair cards down.
    entry.async_on_unload(lambda: _forget_coordinator(hass, entry, coordinator))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Update the running-cost / YTD sensors live on each meter reading,
    # not just on the daily tick. Subscribes to the resolved meter entity
    # and re-points itself if a later tick resolves a different one; the
    # teardown for whichever subscription is current was registered above.
    coordinator.async_setup_live_tracking()
    # The reads of the meter's year the first refresh left out. Each covers
    # a year of hourly statistics, and on a slow database the two took
    # seconds of a startup stage every integration shares. Tied to the
    # entry, so an unload cancels them.
    if coordinator.meter_history_pending:
        entry.async_create_background_task(
            hass,
            coordinator.async_read_meter_history(),
            f"{DOMAIN} meter history {entry.entry_id}",
        )
    # Register the OptionsFlow reload listener BEFORE the backfill so
    # any backfill failure (recorder not ready, parser exception,
    # future code addition that raises) does not leave the listener
    # unregistered -- if it did, the user would see a 'loaded' entry
    # whose OptionsFlow changes silently fail to trigger a reload,
    # with no recovery short of an HA restart. The cost is one extra
    # async_reload cycle when the backfill writes the gate -- a
    # one-shot annoyance on first install / operator switch.
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    if entry.data != data or entry.options != options:
        # The reload waits for this setup to end.
        hass.config_entries.async_schedule_reload(entry.entry_id)

    # Auto-once price-history backfill so the History/Energy graphs
    # are not empty before the first natural day of recording. Wrapped
    # in a broad except so a backfill failure logs loudly without
    # tearing down the rest of setup.
    try:
        await async_maybe_backfill_once(hass, entry)
    except Exception:
        _LOGGER.exception("price-history backfill failed; entry continues without it")

    # The year-to-date sensors' history, from the meter's, once the year
    # publishes a figure: one run at a time, in the background.
    running: set[str] = set()

    @callback
    def _maybe_backfill_year() -> None:
        if running or coordinator.year_backfilled == dt_util.now().year:
            return
        running.add(entry.entry_id)

        async def _run() -> None:
            try:
                await async_maybe_backfill_year(hass, entry)
            finally:
                running.discard(entry.entry_id)

        entry.async_create_background_task(hass, _run(), f"{DOMAIN} year history {entry.entry_id}")

    entry.async_on_unload(coordinator.async_add_listener(_maybe_backfill_year))
    _maybe_backfill_year()
    # After the backfill, not before: the orphan-statistics cleanup finds
    # the rows it has to consider through the entity registry, so pulling
    # the registry entry first would strand them permanently.
    from .sensor import async_remove_inapplicable_entities

    async_remove_inapplicable_entities(hass, entry)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: WaterConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        # Home Assistant unloads only an entry that loaded, so the
        # coordinator is there. The on_unload callbacks that run next
        # retire it.
        coordinator = entry.runtime_data
        # Stop listening to the meter before the flush, not after it in
        # the on_unload callbacks: the flush awaits the executor, and a
        # meter event handled in that window scheduled a debounced save
        # on this coordinator's Store, which wrote the file back thirty
        # seconds after the entry had been removed.
        coordinator.async_unsub_live_tracking()
        # Persist a pending YTD cycle change before the coordinator is
        # dropped so a reload / restart keeps the climbing high-water
        # mark instead of reverting to the last daily-tick value.
        await coordinator.async_save_ytd_state()
        await coordinator.async_save_last_good()
        await coordinator.async_finish_writes()
    return unloaded


def _forget_coordinator(
    hass: HomeAssistant, entry: WaterConfigEntry, coordinator: WaterCoordinator
) -> None:
    """Retire the entry's coordinator, and drop its Repair cards when no
    setup follows.

    Runs from the entry's on_unload callbacks, which Home Assistant fires
    after a clean unload and after a setup that failed past the first
    refresh. A reload is an unload too, and saving the options is a
    reload: deleting the cards there lost the user's choice to ignore one,
    and the next setup's first refresh raised it afresh. So they stay
    through an unload, for that refresh to delete the ones that no longer
    hold. A setup that failed, or an entry being disabled, has no refresh
    coming, and its cards would outlive it with a Retry button that has
    nothing left to refresh. A removal clears them in async_remove_entry.
    """
    from homeassistant.config_entries import ConfigEntryState

    coordinator.async_retire()
    if entry.state is not ConfigEntryState.UNLOAD_IN_PROGRESS or entry.disabled_by is not None:
        _clear_repair_cards(hass, entry.entry_id)


def _clear_repair_cards(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the entry's Repair cards: every id of this integration's that
    ends in the entry's id."""
    from homeassistant.helpers import issue_registry as ir

    for domain, issue_id in list(ir.async_get(hass).issues):
        if domain == DOMAIN and issue_id.endswith(f"_{entry_id}"):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the entry's persisted YTD anchor and meter's days when it is
    removed, and its Repair cards, which an unload leaves for the next setup.

    Unload alone leaves the Store files behind, so removing and re-adding the
    same utility used to restore a baseline belonging to the deleted entry.
    """
    from .coordinator_store import async_remove_stores

    _clear_repair_cards(hass, entry.entry_id)
    await async_remove_stores(hass, entry.entry_id)


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Fully reload the entry when options change.

    A simple ``async_request_refresh`` would re-run the coordinator but
    leave the entity set untouched. The YTD entities are only created
    when a water meter is configured, so adding or removing the meter
    in OptionsFlow needs ``async_setup_entry`` to re-run -- which only
    a full reload triggers.
    """
    await hass.config_entries.async_reload(entry.entry_id)


def _drop_phantom_commune_if_blocked(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop a saved CONF_COMMUNE that matches a known phantom blocklist.

    Runs on every entry load (not only on v1 schema migration) so a
    future addition to the Farys / Pidpa phantom blocklists catches
    already-v2 entries that picked the commune before the operator's
    page was flagged. Cheap dict lookup; no-op for the vast majority
    of entries.
    """
    from ._phantom_blocklists import (
        FARYS_UNSERVABLE_IDS as _farys_phantom_ids,
    )
    from ._phantom_blocklists import (
        PIDPA_UNSERVABLE_SLUGS as _pidpa_phantom_slugs,
    )
    from .const import CONF_COMMUNE, CONF_COMMUNE_LABEL, CONF_UTILITY

    utility = entry.data.get(CONF_UTILITY, "")
    commune = entry.options.get(CONF_COMMUNE)
    if commune is None:
        return
    phantom_by_utility: dict[str, frozenset[str]] = {
        "farys": _farys_phantom_ids,
        "pidpa": _pidpa_phantom_slugs,
    }
    if commune not in phantom_by_utility.get(utility, frozenset()):
        return
    # The caller says so once the drop sticks; the log is the one surface
    # this integration keeps the commune out of.
    new_options = dict(entry.options)
    new_options.pop(CONF_COMMUNE, None)
    new_options.pop(CONF_COMMUNE_LABEL, None)
    hass.config_entries.async_update_entry(entry, options=new_options)


def _adopt_commune_for_postcode(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Give an entry with no commune the one its postcode is billed at.

    Three operators bill some postcodes on a card other than the one their
    no-commune fetch serves, and each names them in its own
    ``commune_for_postcode``. The config flow reads that hook, but only
    to fill in a form field, so it reaches new entries alone: one created
    before the hook existed, or one the phantom drop above has just
    stripped, keeps the operator-wide default and no Repair says so.
    Water-link's 2070 is billed 66.01 EUR a year short that way and
    Pidpa's Nijlen 27.06 too much.

    Only an absent commune is filled in, so a commune the user picked is
    never overwritten. The human label is left for the OptionsFlow to
    write on the next save: it is not on the entry yet, reading it costs
    a network round trip, and every surface that shows the commune
    redacts it anyway.
    """
    from .const import CONF_COMMUNE, CONF_POSTCODE, CONF_UTILITY
    from .providers import get as get_extractor

    if entry.options.get(CONF_COMMUNE) is not None:
        return
    postcode = entry.options.get(CONF_POSTCODE) or entry.data.get(CONF_POSTCODE)
    if not postcode:
        return
    hook = get_extractor(entry.data.get(CONF_UTILITY, "")).commune_for_postcode
    if hook is None:
        return
    commune = hook(str(postcode))
    if commune is None:
        return
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_COMMUNE: commune})
    # Say so, for the same reason the drop above does: the bill moves and
    # nothing else on the entry explains why. The commune itself stays out
    # of the log, as it does everywhere else.
    _LOGGER.info(
        "%s: this postcode is billed on a commune card other than the operator default; "
        "using it. Pick a commune in the options to override",
        get_extractor(entry.data.get(CONF_UTILITY, "")).label,
    )


async def _drop_leftover_household(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clear the residents and social tariff a move out of Flanders left.

    From 0.5.2 to 0.5.6 a reconfigure onto another operator kept every
    option but the commune, so a Flemish household that moved to Brussels
    or Wallonia kept its social tariff and residents. Nothing read them
    there until 0.11.2 made the social tariff stand for BIM status in
    Brussels, which took the intervention sociale off the bill of a
    household that never said it had that status.

    A Walloon entry has no use for either, so both go. A Brussels entry
    keeps them only when the 0.11.2 form wrote them: every options form
    since 0.7.19 writes the card archive switch, and a Brussels options
    save before 0.11.2 dropped the two keys.
    """
    from .const import (
        CONF_CARD_ARCHIVE,
        CONF_PERSONS,
        CONF_SOCIAL_TARIFF,
        CONF_UTILITY,
        REGION_BRUSSELS,
        REGION_WALLONIA,
    )
    from .providers import async_load, get
    from .providers.base import ExtractorError

    if CONF_SOCIAL_TARIFF not in entry.options and CONF_PERSONS not in entry.options:
        return
    await async_load(hass)
    try:
        extractor = get(entry.data.get(CONF_UTILITY, ""))
    except ExtractorError:
        return
    if extractor.region == REGION_BRUSSELS and CONF_CARD_ARCHIVE in entry.options:
        return
    if extractor.region not in (REGION_BRUSSELS, REGION_WALLONIA):
        return
    new_options = dict(entry.options)
    new_options.pop(CONF_SOCIAL_TARIFF, None)
    new_options.pop(CONF_PERSONS, None)
    hass.config_entries.async_update_entry(entry, options=new_options)
    _LOGGER.info(
        "%s: cleared the residents and social tariff left over from a Flemish operator; "
        "set them again in the options if they apply",
        extractor.label,
    )


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate v1 entries to v2, and v2.1 to v2.2.

    v2 entries store the user-entered postcode in ``CONF_POSTCODE`` so
    future resolver-coverage changes can be auto-applied. v1 entries
    don't carry one and stay as-is until the user reconfigures.

    v2.2 clears what an old move out of Flanders left on a Brussels or
    Walloon entry (:func:`_drop_leftover_household`). It runs once: an
    entry stamped 2.2 is not looked at again.

    Phantom-commune dropping is deliberately NOT gated on the v1
    schema check; it lives in :func:`_drop_phantom_commune_if_blocked`
    and runs on every entry load so a blocklist addition shipped in a
    future patch release catches already-v2 entries too.
    """
    if entry.version > 2:
        # Home Assistant marks the entry as failed to migrate and says
        # no more; the version it found and the one this release knows
        # are what a user sees after a downgrade.
        _LOGGER.error(
            "cannot load the %s entry: it was written by a newer release (version %d, "
            "this release knows 2); upgrade the integration again or remove and re-add it",
            entry.data.get("utility", "water"),
            entry.version,
        )
        return False
    if entry.version == 1:
        hass.config_entries.async_update_entry(entry, version=2)
    if entry.minor_version < 2:
        await _drop_leftover_household(hass, entry)
        hass.config_entries.async_update_entry(entry, minor_version=2)
    return True
