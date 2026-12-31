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

"""Daily-refresh coordinator for be_water_prices."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from ._redact import scrub_tokens, sensitive_tokens, source_url_without_commune
from .const import (
    CONF_CARD_ARCHIVE,
    CONF_COMMUNE,
    CONF_COMMUNE_LABEL,
    CONF_POSTCODE,
    CONF_POSTCODE_RESOLVED,
    CONF_UTILITY,
    DEFAULT_CARD_ARCHIVE,
    DEFAULT_VAT_RATE,
    DOMAIN,
    FETCH_BUDGET_S,
    REGION_WALLONIA,
    SNAPSHOT_STALE_AFTER_DAYS,
    UPDATE_INTERVAL_HOURS,
)
from .coordinator_meter import YearFigures, _MeterMixin
from .coordinator_store import (
    _card_store,
    _held_from_record,
    _metered_store,
    _MeteredDays,
    _ytd_store,
    async_write,
)
from .coordinator_ytd import _YtdMixin
from .providers import ExtractorError, TransientFetchError, WaterTariff, get
from .providers._archive import ARCHIVE_MONTHS_BACK as _ARCHIVE_MONTHS_BACK
from .providers._archive import archive_reads, archived_law_vat, rate_on, vat_table
from .providers._archive import archived_row as _archived_row
from .providers._pdf import error_text, first_line
from .providers._postcodes import resolve_candidates
from .providers.base import (
    WaterExtractor,
    belgian_today,
    carry_prior_year_card,
    relabel_with_human_commune,
    tariff_from_dict,
    tariff_to_dict,
)
from .ytd_fold import _YtdCycle

_LOGGER = logging.getLogger(__name__)

# How much of a failed fetch's message last_error keeps: its first line,
# cut to this length. The message can quote what a card host chose, a
# filter name or a table cell, at any length, and it is copied onto every
# sensor, the Repair card, the log and diagnostics: one 16 MB card put
# 16 MB on each of eleven sensors. The longest real message seen, inBW's
# certificate failure, is 287 characters.
_LAST_ERROR_CHARS = 500


def utility_device_info(coordinator: WaterCoordinator) -> DeviceInfo:
    """Build the HA DeviceInfo block shared by every entity on this entry.

    Anchors every sensor onto one per-entry device identified by
    ``(DOMAIN, entry.entry_id)`` so the integration's *Devices* tab
    shows a single card per configured utility instead of orphan
    entities. ``manufacturer`` carries the utility label, ``model``
    carries the region, and ``configuration_url`` deep-links to the
    utility's tariff publication for one-click verification.
    """
    utility_id = str(coordinator.entry.data.get(CONF_UTILITY, ""))
    try:
        extractor = get(utility_id)
        manufacturer = extractor.label
        model = extractor.region.title()
    except ExtractorError:
        manufacturer = utility_id or "Belgian Water"
        model = ""
    source_url: str | None = None
    if coordinator.data is not None:
        # The device card is as public as the sensor attribute -- it shows
        # in screenshots and exports the same way -- so the commune slug
        # comes out of the deep link too.
        source_url = source_url_without_commune(
            coordinator.data.tariff.source_url,
            coordinator.entry.options.get(CONF_COMMUNE),
        )
    return DeviceInfo(
        identifiers={(DOMAIN, coordinator.entry.entry_id)},
        name=coordinator.entry.title,
        manufacturer=manufacturer,
        model=model or None,
        configuration_url=source_url,
    )


@dataclass
class CoordinatorData:
    tariff: WaterTariff
    fetched_at: datetime
    snapshot_age_hours: float
    snapshot_stale: bool
    last_error: str = ""
    projected_annual_cost_eur: float | None = None
    all_in_yearly_fee_eur: float | None = None
    current_year_cost_eur: float | None = None
    ytd_consumption_m3: float | None = None
    # When the year-to-date figures above started counting, or None for
    # 1 January: what the YTD sensors report as their last reset.
    ytd_started_at: datetime | None = None
    year_figures: YearFigures = field(default_factory=YearFigures)


# The shortest time between two fetches of the tariff. Every refresh fetched,
# a PDF card taking seconds of a parsing process, and Home Assistant's
# update_entity lets any user who may control an entity ask for a refresh
# every ten seconds. A refresh within this time of the last fetch publishes
# what it holds and fetches nothing, and the refresh button refuses a press.
# The daily tick goes through the same check and is never held: Home
# Assistant arms it a day after the end of the last refresh, on the loop
# clock this is counted on. The refresh action and the Repair's retry fetch
# whenever they are asked (async_fetch_now).
MIN_FETCH_INTERVAL = timedelta(minutes=15)


class WaterCoordinator(_MeterMixin, _YtdMixin, DataUpdateCoordinator[CoordinatorData]):
    """Fetches the configured utility's tariff once a day."""

    def __init__(
        self, hass: HomeAssistant, entry: WaterConfigEntry, *, defer_meter_history: bool = False
    ) -> None:
        self.entry = entry
        utility_id = entry.data[CONF_UTILITY]
        self._extractor: WaterExtractor = get(utility_id)
        # The commune this coordinator prices, like the operator above. One
        # saved while a fetch is under way takes the reload that follows it:
        # read from the options again after the fetch, it put the old
        # commune's card and cost floor down as the new one's.
        self.commune: str | None = entry.options.get(CONF_COMMUNE)
        # What names it, for the message of a fetch of its card that fails.
        self._commune_tokens = sensitive_tokens(entry)
        # The last good card and when it was fetched or captured, restored
        # from _card_store at setup: what a failed refresh serves.
        self._last_good: tuple[WaterTariff, datetime] | None = None
        # When the last fetch began, worked or not, on the event loop's
        # clock: what MIN_FETCH_INTERVAL counts from.
        self._last_fetch_at: float | None = None
        # The last refresh after the first, see :meth:`_async_refresh`.
        self._refreshing: asyncio.Task[None] | None = None
        # Resolved meter entity and the meter's reading back at Jan 1,
        # captured on each daily tick so meter state-change events can
        # recompute YTD live without re-querying the recorder.
        self._meter_entity_id: str | None = None
        # The calendar year the year-to-date statistics were settled for,
        # and when that was last asked (statistics.async_maybe_backfill_year).
        self.year_backfilled: int | None = None
        self.year_backfill_tried: datetime | None = None
        # The meter last seen going back to zero on a schedule, see
        # :meth:`_sees_a_register`.
        self._resetting_meter: str | None = None
        # Unsub for the live meter subscription. Kept so a later tick that
        # resolves a different meter can re-point it; the entry unload calls
        # async_unsub_live_tracking to tear the current one down.
        self._meter_unsub: CALLBACK_TYPE | None = None
        # Unsub for the hourly read of a meter with no register to follow,
        # torn down with the live subscription.
        self._hourly_unsub: CALLBACK_TYPE | None = None
        # Held while the year is computed. The hourly read and a refresh
        # running at once would interleave their recorder queries and folds.
        self._ytd_lock = asyncio.Lock()
        # The year-to-date cycle, persisted across restarts via _store. It
        # holds the year's consumption, its cost floor and the meter offset
        # that produces them; see :class:`_YtdCycle`. Restoring it means an
        # HA restart or reload no longer re-derives the year from the
        # recorder's trailing daily total, which used to snap the published
        # figure downward.
        self._ytd = _YtdCycle()
        # The card the year to date is priced on and the commune it was
        # fetched for, persisted with the cycle. An operator can put next
        # year's card up in December, and after a restart nothing else
        # remembers the one still in force; see :meth:`_card_in_force`.
        self._ytd_card: tuple[WaterTariff, str | None] | None = None
        # A reading held pending confirmation by the next one, and the run
        # length of consecutive readings below the cycle's bar. Both are
        # in-memory only: a restart simply re-runs the hold, and a real
        # meter swap re-accumulates the run.
        self._ytd_hold_m3: float | None = None
        self._retired = False
        self._ytd_hold_run = 0
        self._ytd_hold_span_s = 0.0
        self._ytd_run_m3: float | None = None
        self._ytd_last_fold_at: float | None = None
        # Highest reading the meter has shown this cycle. In memory only: it
        # decides whether a reading is the meter climbing or a dip, and after
        # a restart the very next reading re-establishes it.
        self._ytd_high_m3: float | None = None
        # Set when a round has treated the meter as replaced, cleared by
        # the next tick that asks the recorder about it. In memory only, so
        # a restart in between loses the arbitration: the record such a
        # round persists is a complete, self-consistent frame, so every
        # clause of the gate reads False and nothing asks again. A swap is
        # the exception, since its record still shows it, and loading the
        # record sets the flag again for one (see async_load_ytd_state).
        # Any other round that wants the recorder still needs the intent
        # persisted rather than held.
        self._ytd_arbitrate: bool = False
        # Whether the last recorder query succeeded, None before anything has
        # asked. Transient by design: it says what the database did a moment
        # ago, which is exactly as long as the answer is worth trusting.
        self._recorder_ok: bool | None = None
        # Set when the cycle changes. The daily tick and a clean unload flush
        # it to the Store authoritatively; the live meter-event path
        # additionally schedules a debounced save so a hard crash between
        # ticks keeps the climbing figure.
        self._cycle_dirty = False
        # (meter, year, configured m3, read as a register) the projection
        # prompt was last decided for. The answer only changes when one of
        # those does, so remembering them spares the thirteen-month
        # statistics query on every tick but the first. The meter belongs
        # in the key: an options change reloads the entry and rebuilds this,
        # but Energy-dashboard auto-discovery can resolve a different meter
        # with no reload at all, and that is a different year's worth of
        # water. So does the way it was read, for the reason _MeteredDays
        # keeps it.
        self._projection_checked: tuple[str, int, float, bool] | None = None
        # The meter's closed days back to a month before the rolling year,
        # read once a day: the rolling year and the rest of the calendar
        # year, taken from last year's same days, both come off it.
        self._metered: _MeteredDays | None = None
        # Whether the next refresh leaves those two reads of the meter's year
        # out: asked for by setup only, whose first refresh Home Assistant
        # waits on inside a startup stage every integration shares. Set
        # pending by the refresh that left them out, for setup to start
        # async_read_meter_history once it no longer holds startup up.
        self._meter_history_deferred = defer_meter_history
        self.meter_history_pending = False
        self._store: Store[dict[str, Any]] = _ytd_store(hass, entry.entry_id)
        self._metered_store = _metered_store(hass, entry.entry_id)
        self._card_store = _card_store(hass, entry.entry_id)
        self._card_record: dict[str, Any] | None = None
        # The VAT rate the law sets on water by month, as last read from the
        # card archive and kept in the Store with the card. Asked for by a
        # Walloon entry alone, on each refresh.
        self._law_vat: dict[date, float] = {}
        super().__init__(
            hass,
            _LOGGER,
            # Explicit rather than the setup-context fallback Home Assistant
            # flags: the entry is what registers the shutdown and makes the
            # daily tick an entry task.
            config_entry=entry,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=timedelta(hours=UPDATE_INTERVAL_HOURS),
        )

    def _fetched_commune(self) -> str | None:
        """The commune the utility's card is fetched for, None for its
        default card."""
        commune = self.commune
        if commune and self._extractor.fetch_for_commune is not None:
            return commune
        return None

    def fetch_held_for(self) -> timedelta:
        """How long a refresh would still fetch nothing for
        (``MIN_FETCH_INTERVAL``); zero once the next one fetches."""
        if self._last_fetch_at is None:
            return timedelta(0)
        left = self._last_fetch_at + MIN_FETCH_INTERVAL.total_seconds() - self.hass.loop.time()
        return timedelta(seconds=max(left, 0.0))

    async def async_fetch_now(self) -> None:
        """Refresh, fetching however recent the last fetch was: what the
        refresh action and the stale Repair's retry run. Only an
        administrator can ask for either, and one can fetch at any time
        anyway by reloading the entry, whose first refresh always fetches.

        Options saved meanwhile end that fetch and set the entry up again,
        which fetches too, so this is done once that is. Not for a task of
        the entry's own, which an unload waits for."""
        self._last_fetch_at = None
        await self.async_refresh()
        await async_settled(self.entry)

    async def _async_refresh(self, *args: Any, **kwargs: Any) -> None:
        """Refresh, to the end even when whoever asked for it is cancelled.

        An automation that starts over while its refresh runs cancels it, and
        Home Assistant marks the entry failed for that: from the meter's next
        report its sensors were unavailable until the next daily tick, and the
        fetch that never finished held the next one. So the refresh is a task
        of the entry's own, which only an unload or a stop cancels, and the
        next one waits for it: its caller gone, it holds no lock. Here and not
        in async_refresh, which update_entity does not go through.
        """
        if self.data is None:
            # The first is the setup's own, to be cancelled with it: alone,
            # the setup went on as after a fetch that failed.
            await super()._async_refresh(*args, **kwargs)
            return
        if self._refreshing is not None:
            if not self._refreshing.done():
                await asyncio.wait({self._refreshing})
            if self._refreshing.cancelled():
                # With the entry, or at the stop, so there is no next one.
                return
        refresh = self.entry.async_create_background_task(
            self.hass,
            super()._async_refresh(*args, **kwargs),
            f"{DOMAIN} refresh {self.entry.entry_id}",
        )
        self._refreshing = refresh
        await asyncio.wait({refresh})
        # Cancelled with its entry, it is no reason to cancel the caller.
        if not refresh.cancelled():
            refresh.result()

    async def _async_update_data(self) -> CoordinatorData:
        if self.data is not None and self.fetch_held_for():
            # Nothing is folded or read from the recorder either: between
            # ticks the meter's own events, or the hourly read for a meter
            # with no register, keep the year current.
            _LOGGER.debug(
                "water tariff fetched less than %s ago, not fetching again", MIN_FETCH_INTERVAL
            )
            if not self.last_update_success:
                # A refresh that failed still stands: this one tried nothing,
                # and returning would mark the entry recovered.
                raise UpdateFailed("the last refresh failed, and the next fetch is held")
            return self.data
        self._last_fetch_at = self.hass.loop.time()
        session = async_get_clientsession(self.hass)
        commune = self._fetched_commune()
        budget = asyncio.timeout(FETCH_BUDGET_S)
        failure: Exception | None = None
        # An extractor whose card is a picture reads the archive's reading
        # of it, which the card_archive option switches off with the rest.
        archive = self.entry.options.get(CONF_CARD_ARCHIVE, DEFAULT_CARD_ARCHIVE)
        await self._read_law_vat()
        try:
            async with budget:
                with archive_reads(archive):
                    if commune is not None and self._extractor.fetch_for_commune is not None:
                        tariff = await self._extractor.fetch_for_commune(session, commune)
                        tariff = relabel_with_human_commune(
                            tariff,
                            commune_id=commune,
                            commune_label=self.entry.options.get(CONF_COMMUNE_LABEL),
                        )
                    else:
                        tariff = await self._extractor.fetch(session)
        except Exception as err:
            # Catch broader than ExtractorError so a future extractor
            # that forgets to wrap (asyncio.TimeoutError, ssl.SSLError,
            # KeyError on a malformed response) still falls through to
            # the cached-snapshot path. Two exception families must
            # still propagate:
            #   - asyncio.CancelledError: HA cancels coordinator tasks
            #     on shutdown / reload, that signal has to reach the
            #     event loop unchanged.
            #   - ConfigEntryAuthFailed / ConfigEntryError: HA's
            #     DataUpdateCoordinator runs the reauth flow on these,
            #     swallowing them here would silently break future
            #     credentialed-tariff extractors.
            from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError

            if isinstance(err, asyncio.CancelledError | ConfigEntryAuthFailed | ConfigEntryError):
                raise
            failure = err
        else:
            tariff = self._with_held_intervention(tariff)
            tariff = self.on_law_vat(tariff, belgian_today())
            if self._older_than_held(tariff):
                failure = ExtractorError(
                    f"the utility answered with its {tariff.valid_from.year} card again"
                )
        if failure is not None:
            # Handled outside the except block on purpose: whatever the
            # cached path below raises would otherwise carry the raw
            # fetch error as its context, and a traceback logged by the
            # coordinator would print the URL, town name and all, that
            # every other surface scrubs.
            return await self._serve_cached(failure, budget.expired())

        now = datetime.now(UTC)
        ytd_m3, ytd_cost = await self._compute_ytd(tariff)
        data = CoordinatorData(
            tariff=tariff,
            fetched_at=now,
            snapshot_age_hours=0.0,
            snapshot_stale=self._is_stale(tariff, now),
            projected_annual_cost_eur=self._project_cost(tariff),
            all_in_yearly_fee_eur=self._all_in_fee(tariff),
            current_year_cost_eur=ytd_cost,
            ytd_consumption_m3=ytd_m3,
            ytd_started_at=self._ytd.started,
            year_figures=self._year_figures(tariff, ytd_m3, ytd_cost),
        )
        self._hold(tariff, now)
        self._sync_repair_issue(data)
        self._sync_operator_issue()
        if self.entry.state is ConfigEntryState.LOADED and self._owns_the_entry():
            # Only once the entry is up. The first refresh runs inside
            # setup, which calls the backfill itself a few lines later,
            # and doing it here as well would stamp the gate mid-setup and
            # reload the entry out from under it.
            #
            # Scheduled rather than awaited: an await between the fold
            # above and this return is the window a live meter event uses
            # to publish a higher figure that the locals here would then
            # overwrite with a lower one.
            #
            # Not started eagerly: the gate and the writer read
            # coordinator.data, which Home Assistant only replaces with
            # what this returns once it has returned. An eager start ran
            # them against the previous snapshot, so the tick that first
            # fetched a new card compared the old card year, found the
            # gate matching and left the price line alone for a day.
            self.hass.async_create_task(self._async_rewrite_price_history(), eager_start=False)
        return data

    @property
    def _asks_law_vat(self) -> bool:
        """Whether the entry is billed at the VAT rate the archive keeps: a
        Walloon one is, unless the archive is switched off."""
        return self._extractor.region == REGION_WALLONIA and bool(
            self.entry.options.get(CONF_CARD_ARCHIVE, DEFAULT_CARD_ARCHIVE)
        )

    async def _read_law_vat(self) -> None:
        """Ask the card archive for the VAT rate the law sets on water, when
        the entry is billed at it. What was read before stands when that
        fails, in whatever way: the refresh goes on without it."""
        if not self._asks_law_vat:
            return
        try:
            self._law_vat = await archived_law_vat(async_get_clientsession(self.hass))
        except Exception as err:
            _LOGGER.warning(
                "the VAT rate the law sets on water could not be read: %s",
                first_line(error_text(err)),
            )

    def on_law_vat(self, tariff: WaterTariff, day: date) -> WaterTariff:
        """``tariff`` at the VAT rate it is billed at on ``day``.

        A Walloon card's is the one the law sets, as last read. With none
        read, or the archive switched off, it is the one this release starts
        on: the one on a card held or archived may be an older release's.
        """
        if tariff.region != REGION_WALLONIA:
            return tariff
        rate = rate_on(self._law_vat, day) if self._asks_law_vat else None
        return replace(tariff, vat_rate=DEFAULT_VAT_RATE if rate is None else rate)

    def _older_than_held(self, tariff: WaterTariff) -> bool:
        """Whether ``tariff`` is an earlier year's card while the one held is
        this year's: a site that has gone back a year, not a card to bill on."""
        held = self._last_good
        year = dt_util.now().year
        return held is not None and tariff.valid_from.year < year == held[0].valid_from.year

    def _with_held_intervention(self, tariff: WaterTariff) -> WaterTariff:
        """``tariff`` with the held card's intervention sociale, when it came
        without and the held one is the same year's.

        VIVAQUA prints the two on separate pages, and an answer from the
        second that is no card left a household with BIM status without a
        cost although this year's amounts were in hand.
        """
        held = self._last_good
        if (
            held is None
            or tariff.social_intervention_first_person > 0
            or held[0].social_intervention_first_person <= 0
            or (held[0].utility, held[0].valid_from.year)
            != (tariff.utility, tariff.valid_from.year)
        ):
            return tariff
        return replace(
            tariff,
            social_intervention_first_person=held[0].social_intervention_first_person,
            social_intervention_per_extra_person=held[0].social_intervention_per_extra_person,
        )

    async def _async_rewrite_price_history(self) -> None:
        """Re-run the auto-once price backfill when its gate has moved.

        The gate carries the year of the card the rates came off, so it
        trips when a publisher that ran late finally puts the new one up
        and January's flat line can be rewritten at the rate that really
        applied. Only entry setup consulted it, so an install that has not
        restarted between January and the card landing kept the old line.

        Cheap on every other day: the gate matches and the call returns
        having touched nothing.
        """
        from .statistics import async_maybe_backfill_once

        try:
            await async_maybe_backfill_once(self.hass, self.entry)
        except Exception:
            _LOGGER.exception("could not rewrite the price history for %s", self.entry.entry_id)

    @staticmethod
    def _age_hours(fetched_at: datetime) -> float:
        # Use abs() so a future-dated fetched_at (clock skew, container
        # restored from a future-dated snapshot) surfaces a positive
        # age on the sensor attribute -- masking it with a 0 clamp
        # would hide the symptom while _is_stale fired the Repair.
        return abs((datetime.now(UTC) - fetched_at).total_seconds()) / 3600.0

    @staticmethod
    def _is_stale(tariff: WaterTariff, fetched_at: datetime) -> bool:
        delta = datetime.now(UTC) - fetched_at
        # Future-dated cache is always stale: a snapshot 'from the
        # future' is suspect by definition (clock skew, NTP jump,
        # container restored). Surfacing it as stale lets the
        # snapshot_stale Repair fire on day one instead of waiting
        # for real time to catch up over weeks / months.
        if delta.total_seconds() < 0:
            return True
        age_days = delta.days
        if age_days > SNAPSHOT_STALE_AFTER_DAYS:
            return True
        until = served_until(tariff)
        return until is not None and until < dt_util.now().date()

    @property
    def stale_issue_id(self) -> str:
        """Stable Repairs issue id for this entry's stale-snapshot warning."""
        return f"snapshot_stale_{self.entry.entry_id}"

    async def _serve_cached(self, failure: Exception, out_of_time: bool) -> CoordinatorData:
        """What a refresh publishes when its fetch failed with ``failure``.

        The last good snapshot, kept across restarts, with the failure
        scrubbed into last_error and the stale check re-run, so a dashboard
        sees the age and the reason rather than every sensor going blank. With no snapshot to
        fall back on, or with one that has gone stale or is last year's
        card and a newer card in the project's archive, the archived card
        is served instead. With neither the refresh fails, which on a first
        refresh is the entry's "not ready" reason.
        """
        if out_of_time:
            # A bare TimeoutError, whose str() is empty. A PDF parse it gave
            # up on keeps its thread until the reader's own time limit kills
            # the child, at most that long after the parse began.
            failure = ExtractorError(f"fetch did not finish within {FETCH_BUDGET_S} s")
        # The message quotes the URL it failed on, and a per-commune URL
        # carries the town name. The sensor attribute, diagnostics and the
        # Repair card all scrub that; the log was the one surface left
        # publishing it. Scrubbed whole before it is cut, so a town name
        # cannot straddle the cut and leave its first letters behind.
        scrubbed = first_line(
            scrub_tokens(str(failure), self._commune_tokens, placeholder="**redacted**"),
            _LAST_ERROR_CHARS,
        )
        held = self._last_good
        held_at = held[1] if held is not None else None
        # Nothing to serve, or what is held has gone stale: ask the
        # archive. Asking again on a stale snapshot is what carries an
        # outage that outlives the staleness window: the archive files a
        # row a month, and an entry that adopted one in January would
        # otherwise serve that same January card until Home Assistant
        # restarts, Repair card and all. Last year's card is asked about
        # too, although it is not stale until 31 March: the archive may
        # already hold the new one. Only a capture newer than what is held
        # replaces it, and never one of an earlier year.
        card: tuple[WaterTariff, datetime] | None = None
        if held is None or self._is_stale(*held) or held[0].valid_from.year < dt_util.now().year:
            archived = await self._from_card_archive()
            if (
                archived is not None
                # A stamp ahead of the clock says nothing of the card's age.
                and (held_at is None or held_at > datetime.now(UTC) or archived[1] > held_at)
                and not self._older_than_held(archived[0])
            ):
                # VIVAQUA's row can lack the intervention, as a fetch can.
                card = (self._with_held_intervention(archived[0]), archived[1])
        if card is not None:
            tariff, fetched_at = card
            _LOGGER.warning(
                "water tariff fetch failed (%s), serving the card archived on %s: %s",
                type(failure).__name__,
                fetched_at.date(),
                scrubbed,
            )
        elif held is not None:
            tariff, fetched_at = held
            _LOGGER.warning(
                "water tariff fetch failed (%s), serving cached: %s",
                type(failure).__name__,
                scrubbed,
            )
        else:
            raise UpdateFailed(scrubbed) from failure
        tariff = self.on_law_vat(tariff, belgian_today())
        # One fold a round, whichever card is being served: the cycle
        # counts the rounds it has seen, and two in the same refresh would
        # have a reading confirm itself.
        ytd_m3, ytd_cost = await self._compute_ytd(tariff)
        data = CoordinatorData(
            tariff=tariff,
            fetched_at=fetched_at,
            snapshot_age_hours=self._age_hours(fetched_at),
            snapshot_stale=self._is_stale(tariff, fetched_at),
            last_error=scrubbed,
            projected_annual_cost_eur=self._project_cost(tariff),
            all_in_yearly_fee_eur=self._all_in_fee(tariff),
            current_year_cost_eur=ytd_cost,
            ytd_consumption_m3=ytd_m3,
            ytd_started_at=self._ytd.started,
            year_figures=self._year_figures(tariff, ytd_m3, ytd_cost),
        )
        # From here on an archived card is the last good snapshot, ageing like
        # one. A held one is kept again for the VAT rates read since.
        self._hold(tariff, fetched_at)
        self._sync_repair_issue(data)
        # The postcode card turns on the entry alone, and outlives a reload:
        # one a reconfigure has answered goes while the utility is down too.
        self._sync_operator_issue()
        return data

    def _hold(self, tariff: WaterTariff, fetched_at: datetime) -> None:
        """Keep ``tariff`` as the card a failed refresh serves, here and in
        the Store, so a restart while the utility is down serves it too.

        Saved after the refresh returns rather than awaited: an await here
        is the window a live meter event uses to publish a figure the
        refresh would then overwrite.

        The delay is not zero: a save timed for the loop's present never
        fires under a frozen test clock, and the loop then spins on it,
        starving the recorder's thread.
        """
        self._last_good = (tariff, fetched_at)
        if not self._owns_the_entry():
            return
        record = {
            "card": tariff_to_dict(tariff),
            "fetched_at": fetched_at.isoformat(),
            "commune": self._fetched_commune(),
            "law_vat": {f"{month:%Y-%m}": rate for month, rate in self._law_vat.items()},
        }
        self._card_record = record
        self._card_store.async_delay_save(lambda: record, 1)

    async def async_save_last_good(self) -> None:
        """Write the held card now, on unload.

        A delayed save still pending then would land after a removal had
        deleted the file. The record is the one :meth:`_hold` made: a
        reconfigure has already changed the commune when the entry unloads.
        """
        if self._card_record is not None:
            await async_write(self._card_store, self._card_record)

    async def async_load_last_good(self) -> None:
        """Restore the last good card before the first refresh.

        Only one fetched for the utility and commune the entry has now: a
        reconfigured entry would otherwise serve the old operator's card.
        A record that cannot be read is dropped, as the entry then starts
        with nothing held, as it did before the card was stored.
        """
        try:
            data = await self._card_store.async_load()
        except Exception:
            _LOGGER.exception("could not load the last good card; starting without one")
            return
        if isinstance(data, dict):
            with suppress(ExtractorError):  # a Flemish entry's, or an older release's
                self._law_vat = vat_table(data.get("law_vat"))
        held = _held_from_record(data)
        if held is None:
            return
        tariff, fetched_at, commune = held
        if tariff.utility != self._extractor.id or commune != self._fetched_commune():
            return
        self._last_good = (tariff, fetched_at)

    def archive_key(self) -> str:
        """The commune the card archive files this entry's rows under."""
        return self._fetched_commune() or "default"

    def archived_tariff(self, row: dict[str, Any]) -> WaterTariff:
        """The card an archive row of this entry holds, its commune
        labelled as a fetch labels it.

        Raises KeyError, TypeError or ValueError for a row that holds no
        card.
        """
        tariff = tariff_from_dict(row)
        key = self.archive_key()
        if key != "default":
            tariff = relabel_with_human_commune(
                tariff, commune_id=key, commune_label=self.entry.options.get(CONF_COMMUNE_LABEL)
            )
        return tariff

    async def _from_card_archive(self) -> tuple[WaterTariff, datetime] | None:
        """The last card the project's archive holds for this entry and the
        moment it was captured; None when the archive is switched off,
        unreachable, or has nothing for this utility and commune.

        Asked when a refresh failed with nothing to serve, which is a
        fresh install while the utility is down, or a restart with no card
        stored for the entry's utility and commune, and again
        once what is held has gone stale or is last year's card. The entry
        then loads on that card, stale after the usual 35 days, instead of
        retrying setup until the utility is back. This month's row first,
        since the archive writes one per month, then back a month at a
        time: last month's covers the first days of a month, and the ones
        before it a utility the daily run cannot reach at all.
        """
        if not self.entry.options.get(CONF_CARD_ARCHIVE, DEFAULT_CARD_ARCHIVE):
            return None
        key = self.archive_key()
        session = async_get_clientsession(self.hass)
        month = dt_util.now().date()
        row: dict[str, Any] | None = None
        for _ in range(_ARCHIVE_MONTHS_BACK):
            try:
                row = await _archived_row(session, self._extractor.id, key, month)
            except TransientFetchError as err:
                # This month may well be held; the archive just did not say.
                # Walking on would take an older month in its place, which
                # in January is last year's card, so stop and let the next
                # refresh ask again. The URL in the message names the
                # commune, so only the kind of failure is logged.
                _LOGGER.debug(
                    "card archive unreachable for %s (%s)", self._extractor.id, type(err).__name__
                )
                return None
            if row is not None:
                break
            # The first of the month, a day back: the last day of the one
            # before, whatever its length.
            month = month.replace(day=1) - timedelta(days=1)
        if row is None:
            return None
        try:
            tariff = self.archived_tariff(row)
            seen_on = date.fromisoformat(str(row["_seen_on"]))
        except (KeyError, TypeError, ValueError):
            return None
        # The archive walks at 05:23 UTC; the hour only feeds the age. A
        # row written today can be read before that hour, and a manual run
        # writes at any hour, so never date the capture after now: a
        # snapshot from the future counts as stale, and a card captured
        # this morning raised the stale-snapshot Repair for a whole day.
        captured = datetime(seen_on.year, seen_on.month, seen_on.day, 6, tzinfo=UTC)
        return tariff, min(captured, dt_util.utcnow())

    @callback
    def async_retire(self) -> None:
        """Mark this coordinator as no longer speaking for its entry.

        Called when the entry forgets it, on unload and on a failed
        setup. Read from the entry's state alone, the old coordinator of
        a reload still looked like the owner while the new setup was in
        progress and the entry not yet handed the new one, and took the
        owner's save path.
        """
        self._retired = True
        self.async_unsub_live_tracking()

    def _owns_the_entry(self) -> bool:
        """Whether this coordinator still speaks for its entry.

        Home Assistant cancels a refresh still running only once the entry
        is unloaded, and the hourly read of the meter not at all. When one
        lands while the entry is being unloaded, or after it is removed or
        set up again with a new coordinator, nothing it learned may reach
        the Store, the Repairs list or the meter subscription: the file a
        removal deleted came back and the cards were raised for an entry
        that no longer exists.
        """
        return not self._retired and self.entry.state in (
            ConfigEntryState.SETUP_IN_PROGRESS,
            ConfigEntryState.LOADED,
        )

    def _sync_repair_issue(self, data: CoordinatorData) -> None:
        """Create or clear the stale-snapshot Repair issue for this entry.

        Surfaces in Settings -> Repairs as a warning card when the
        snapshot has not refreshed for SNAPSHOT_STALE_AFTER_DAYS days
        or the parsed valid_until is in the past, last year's card
        counting as valid until 31 March. Auto-clears on the next
        successful, fresh fetch.
        """
        if not self._owns_the_entry():
            return
        if data.snapshot_stale:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                self.stale_issue_id,
                is_fixable=True,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="snapshot_stale",
                translation_placeholders={
                    "utility": self._extractor.label,
                    "age_days": f"{int(data.snapshot_age_hours // 24)}",
                    "valid_until": (
                        data.tariff.valid_until.isoformat()
                        if data.tariff.valid_until is not None
                        else "unknown"
                    ),
                    # Already scrubbed on the way into CoordinatorData,
                    # but a caller could build one by hand.
                    "last_error": scrub_tokens(
                        data.last_error, sensitive_tokens(self.entry), placeholder="**redacted**"
                    )
                    or "(none)",
                },
                # Carry the entry id so the Repairs UI flow handler in
                # repairs.py knows which coordinator to refresh when the
                # user clicks the fix button.
                data={"entry_id": self.entry.entry_id},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, self.stale_issue_id)

    @property
    def operator_issue_id(self) -> str:
        """Stable Repairs issue id for this entry's re-resolved postcode."""
        return f"operator_moved_{self.entry.entry_id}"

    @callback
    def _sync_operator_issue(self) -> None:
        """Say so when the stored postcode no longer resolves here.

        v2 entries keep the postcode expressly so a later correction to
        the resolver can reach them, and nothing read it: ``resolve_candidates``
        is called from the config flow alone, so a household that installed
        before the correction stays on the operator that was wrong when it
        installed. Twelve postcodes moved from Pidpa to Water-link in
        0.7.10 and every entry already on one of them kept paying 121.09
        EUR a year too much, with nothing anywhere to say the release had
        changed anything.

        Saying it rather than acting on it. Changing operator rewrites the
        entry's title, its unique id and its commune, and a move into
        Flanders has to ask for the household first; the reconfigure flow
        knows all of that and this does not need to learn it twice. What
        was missing was the signal, not the machinery.
        """
        if not self._owns_the_entry():
            # Same card id as the successor's after a reload: deleting it
            # here would hide a notice the live coordinator just raised.
            return
        postcode = self.entry.options.get(CONF_POSTCODE) or self.entry.data.get(CONF_POSTCODE)
        utility = self.entry.data.get(CONF_UTILITY, "")
        candidates = resolve_candidates(str(postcode)) if postcode else ()
        overridden = tuple(self.entry.options.get(CONF_POSTCODE_RESOLVED) or ())
        if not candidates or utility in candidates or candidates == overridden:
            # No postcode, an unresolvable one, or one that still answers
            # with the operator in use. A postcode split between operators
            # counts as answering: the household picked one of them. So
            # does an answer the household already overrode by picking the
            # operator by hand; a later change to it is still news.
            ir.async_delete_issue(self.hass, DOMAIN, self.operator_issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self.operator_issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="operator_moved",
            translation_placeholders={
                "utility": self._extractor.label,
                "resolved": get(candidates[0]).label,
            },
        )


type WaterConfigEntry = ConfigEntry[WaterCoordinator]


def served_until(tariff: WaterTariff) -> date | None:
    """The last day ``tariff`` stands for, None when it states no end.

    Last year's card stands until 31 March, as it does when an extractor
    serves it. A card held from a December fetch, or a December row of the
    archive, still says 31 December, and the first failed refresh in
    January raised the Repair on it. The grace only ever adds time: a card
    dated later stands to its date.
    """
    carried = carry_prior_year_card(tariff, dt_util.now().year).valid_until
    if tariff.valid_until is None or carried is None:
        return None
    return max(tariff.valid_until, carried)


def entry_coordinator(entry: WaterConfigEntry) -> WaterCoordinator | None:
    """The coordinator the entry is set up with, None while it has none.

    Setup hands it over once the first refresh has succeeded. Home
    Assistant takes it back when the entry unloads, but a setup that fails
    after the handover leaves it on the entry, retired by the teardown,
    until the next attempt replaces it.
    """
    coordinator: WaterCoordinator | None = getattr(entry, "runtime_data", None)
    if coordinator is None or not coordinator._owns_the_entry():
        return None
    return coordinator


async def async_settled(entry: WaterConfigEntry) -> None:
    """Wait out a setup, unload or removal of the entry that is under way.

    Home Assistant holds the entry's lock through each of those, and it goes
    to whoever asked first. One can bring the next, which queues behind this
    wait: the first setup on another operator or commune asks for a reload
    once it has rewritten the price history. So again, until a wait leaves
    the entry as it was.
    """
    while True:
        before = entry.state, getattr(entry, "runtime_data", None)
        async with entry.setup_lock:
            pass
        if (entry.state, getattr(entry, "runtime_data", None)) == before:
            return


def loaded_entries(hass: HomeAssistant, entry_id: str | None) -> list[WaterConfigEntry]:
    """The loaded entries a service call targets: the one named, else all.

    A named entry that is not loaded is refused, so the caller is told
    rather than shown a call that did nothing.
    """
    entries: list[WaterConfigEntry] = [
        entry
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        if entry_id is None or entry.entry_id == entry_id
    ]
    if entry_id is not None and not entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="unknown_entry",
            translation_placeholders={"entry_id": entry_id},
        )
    return entries


def jan_1_local() -> datetime:
    """Local midnight on 1 January of the current year: the reset the
    year-to-date sensors report, and where the backfills start."""
    return dt_util.now().replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
