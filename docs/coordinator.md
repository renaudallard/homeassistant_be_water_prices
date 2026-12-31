# The coordinator

`WaterCoordinator` (`coordinator.py`) is a `DataUpdateCoordinator` that
ticks once a day (`UPDATE_INTERVAL_HOURS`, 24). Water tariffs are annual,
so the tick is mostly a check that the utility's page still parses; the
meter-driven figures move between ticks on the meter's own state events.
This page follows one tick, then what the coordinator keeps between them.

The class is in `coordinator.py`, with the fetch and what stands in for
a failed one. Two mixins hold the rest of it: `coordinator_ytd.py` the
year to date and `coordinator_meter.py` the meter's year. What needs no
coordinator sits apart: the cycle and `_fold` in `ytd_fold.py`, the
meter's state and the recorder's rows in `meter_reads.py`, which of those
rows are water in `daily_rows.py`, the Stores in `coordinator_store.py`.
See [glossary.md](glossary.md) for the terms and
[pricing-model.md](pricing-model.md) for the bill itself.

## Setup

`async_setup_entry` in `__init__.py` drops a saved commune the phantom
blocklists name, warms the extractor registry off the event loop
(`providers.async_load`), gives a commune-less entry the commune its
postcode is billed at (`commune_for_postcode`, see
[config-flow.md](config-flow.md)), then builds the coordinator with
`defer_meter_history=True` and restores its three Stores before the first
refresh: `async_load_ytd_state`, `async_load_metered_days` and
`async_load_last_good`. `async_unsub_live_tracking` is registered on unload
before that refresh, since the refresh already subscribes to the meter. A
first refresh that fails puts back the options the setup sweeps changed
and lets `ConfigEntryNotReady` through.

Once it succeeds the coordinator goes on `entry.runtime_data`, the
platforms are forwarded, `async_setup_live_tracking` subscribes to the
meter, `async_read_meter_history` starts as an entry background task when
the refresh left it pending, an update listener reloads the entry on any
change to it, and `statistics.async_maybe_backfill_once` writes the price
history (wrapped so a failure only logs). An update listener then has
`statistics.async_maybe_backfill_year` write the year-to-date sensors'
history once the year publishes a figure.

## One tick

`_async_update_data` fetches the card for the commune the entry is billed
at (`_fetched_commune`: the `commune` option the coordinator was built on
when the extractor has a `fetch_for_commune`, else the utility's default card
through `fetch`; one saved since takes the reload it brings), and
puts the commune's human label back into the publication label
(`relabel_with_human_commune`). The fetch runs under
`asyncio.timeout(FETCH_BUDGET_S)`, 180 s, parse included. Any exception is
a failed fetch, except `CancelledError`, `ConfigEntryAuthFailed` and
`ConfigEntryError`, which propagate. A failure is handed to
`_serve_cached` outside the `except` block, so nothing it raises carries
the raw fetch error, URL and commune included, as its context.

Before the fetch, and outside its budget, the tick of a Walloon entry reads
the VAT rate the law sets on water, by month, from the card archive's
`law.json` (`_read_law_vat`, ten seconds at most). Whatever goes wrong there
is logged and leaves the table read before, which the card Store keeps.
`on_law_vat` then puts today's rate on the Walloon card the tick serves,
fetched, held or archived: the one of the running Belgian month, or of the
last month before it in the table (`rate_on`). With no table, or with the
`card_archive` option off, when nothing is asked, it is `DEFAULT_VAT_RATE`.
The rate already on the card is never used: on a held or an archived one it
can be an older release's, and a new one would not reach the entry.

The rate is billed on the whole year to date, as the card's other figures
are. Two things keep a new one off it: a lower rate does not bring the
running cost down, which its floor holds as it does for a cheaper card, and
the card held for the closing year, while the page is on next year's already,
keeps the rate it had.

On success the tick:

1. computes the year to date (`_compute_ytd`, below);
2. builds `CoordinatorData`: the card, its fetch time, age 0,
   `snapshot_stale` from `_is_stale`, the projected annual cost on the
   typed consumption (`_project_cost`), the yearly fee charged with VAT
   (`_all_in_fee`), the year to date, its start
   (`ytd_started_at`) and the year figures (`_year_figures`);
3. keeps the card as the last good one (`_hold`);
4. syncs the stale-snapshot and operator Repairs cards (the meter and
   projection cards are synced inside `_compute_ytd`);
5. when the entry is `LOADED` and this coordinator owns it, schedules
   `_async_rewrite_price_history` with `eager_start=False`.

## What a failed refresh serves

`_serve_cached` scrubs the failure (`scrub_tokens`, with the
`sensitive_tokens` the entry had when this coordinator was made, which name
the commune it fetches) into `last_error`, keeping the first line
of the scrubbed message cut to `_LAST_ERROR_CHARS` (500) characters
(`first_line` from `providers/_pdf.py`), since a card host can make the
message as long as it likes and it is copied onto every sensor, the
Repair card, the log and diagnostics; a budget overrun becomes "fetch did
not finish within 180 s". It then picks a card:

- When nothing is held, when what is held is stale, or when it is last
  year's card, it asks the card archive (`_from_card_archive`) and takes
  the archived card only if it was captured after the held one. A card
  without the intervention sociale takes the held one's, as a fetched one
  does (`_with_held_intervention`).
- Otherwise it serves the held card with its original fetch time, so
  `snapshot_age_hours` keeps counting.
- With neither it raises `UpdateFailed`, which on the first refresh is the
  entry's "not ready" reason.

The year to date is folded once on whichever card is served, and an
archived card that was taken becomes the held card through `_hold`. A held
one goes through it again, with the VAT rates read since.

`_hold` keeps `(card, fetched_at)` in memory and, while the coordinator
owns the entry, schedules a save of `card`, `fetched_at`, `commune` and the
VAT rates last read (`law_vat`) to
the card Store (`_card_store`, `async_delay_save` one second out, not
awaited, so a meter event cannot slip in between; a save due at the
loop's present never fires under a frozen test clock, which then spins
on it). `async_load_last_good`
restores it at setup only when the card's utility and the stored commune
match the entry as it is now; a record that cannot be read
(`_held_from_record`, a naive timestamp included) is dropped. The VAT rates
are read back on their own, whatever the card is worth.

A fetch that answers with an earlier year's card while the one held is this
year's counts as failed (`_older_than_held`): the held card stands, with the
reason in `last_error`. Before this year's card has been read, last year's is
the best there is and is served.

`_from_card_archive` returns nothing when `CONF_CARD_ARCHIVE` is off. It
asks `_archived_row` for this month's row of the utility and commune
(`default` without one), then walks back a month at a time, up to
`_ARCHIVE_MONTHS_BACK` (12) months, stopping at the first row found. A
`TransientFetchError` (network, 5xx, 429, bot check) ends the walk with
nothing, since taking an older month in its place could mean last year's
card. The row is read with `tariff_from_dict`, which refuses a row with a
text that is no string or a rate or fee that is no finite number (the walk
then ends with nothing), relabelled with the commune's label, and dated
06:00 UTC on its `_seen_on` day, never later than now, so a row written
this morning is not a snapshot from the future. Where the rows come from is
in [data-sources.md](data-sources.md).

Every fetch runs inside `archive_reads` (`providers/_archive.py`) with the
same option, so an extractor that reads the archive itself, AIEC for the
text the archive read off its picture, is switched off with the rest.

## Staleness

`_is_stale` is true when the fetch time is in the future, when the card is
more than `SNAPSHOT_STALE_AFTER_DAYS` (35) days old, or when its
`valid_until` has passed. For the last test last year's card gets the
grace `providers.base.carry_prior_year_card` gives it, valid until
31 March, so a card held from December or a December archive row does not
go stale on 1 January. A card with no `valid_until` never goes stale by
date.

## The year to date

The running consumption and bill are one record, `_YtdCycle`: the meter it
belongs to, the `year` that dates the whole record, the published figure `m3`
(a high-water mark), the cost floor `cost`, the frame `offset_m3` (a live
reading `r` counts as `r - offset_m3` for the year), `basis` (what the floor
was priced for), `recorder_hwm` (the last answer the recorder gave this year
that was believed), `recorder_since` (the start of the first bucket of the
answer the year goes by, or until there is one the moment its first frame was
built), `seen_at` (when a reading was last placed) and `started_at` (when a
swap restarted the year, or when a meter the recorder holds no statistics for
started it empty; `None` means 1 January). A record stamped with an earlier
year keeps its fields but none of them count.

`_fold` is the whole rule, a pure function with no clock and no I/O. Both
callers hand it the evidence they have: the daily tick a reading and maybe
a recorder answer, a meter event a reading only. In outline:

- A different meter discards the record.
- A reading below the frame (or below the year's figure when there is no
  frame) starts or extends a run of low readings; a reading more than
  `_IMPLAUSIBLE_JUMP_M3` (100 m³) from the run starts a new one. After
  `_SWAP_CONFIRM_READINGS` (3) that span at least `_SWAP_CONFIRM_SPAN_S`
  (600 s), either the frame is rebuilt under the reading (the meter still
  shows more water than the year used, so the frame was too high, or the
  year is served from the recorder with no frame) or the meter counts as
  replaced: the year restarts at 0 with `started_at` set. A run like that
  can also be a misread, and the meter coming back up then puts the depth
  of it into the year until the next recorder answer takes it out.
- With no frame yet, a reading builds one from the highest figure the year
  has, or starts an empty year at 0 when the record already knew this
  meter and the recorder did not just fail. The next tick asks then: the
  statistics have what was drawn since the last reading of December.
- In the frame, a step larger than `_MAX_STEP_M3` (30 m³) plus 1 m³ for
  each day the meter was out of sight (`_AWAY_M3_PER_DAY`, measured from
  `seen_at`) is held until the next reading confirms it. A confirmed step
  that size is checked against the recorder when the round has one;
  without one nothing is published. Either way the next tick asks.
- A reading more than a tenth (`_RESET_SHARE`) below the register the
  year's figure stands at is one Home Assistant's sum starts again from,
  and the frame does not follow. The ticks ask the recorder while the frame
  trails the year, and the round asks for one more answer (`arbitrate`) for
  when a draw takes the register back past that point within the day.
- A step of more than `_RECORDER_LAG_M3` (2 m³) that is taken on sight agrees
  with the frame it moved, so nothing else would have a tick ask whether it
  was water. It can also be the way back up from a low reading the frame was
  built on. So the round asks for an answer, unless it has one that knows its
  days.
- A recorder answer counts only for a meter it holds a statistic for and
  only while it is not below `recorder_hwm` (the water the reader took
  back out of misread days added back for that comparison), or its days are
  the year's: a day corrected before midnight simply holds less, while a
  database that lost some of the year begins later. It then beats a reading
  more than 2 m³ above it.
- An answer whose days are the year's also lowers a mark more than 2 m³ above
  it to its figure, when the same round has a reading above 0 inside the frame,
  rebuilding the frame and dropping the floor. They are the year's when the
  first is less than a day later than `recorder_since`, or when they hold all
  the year has to within 2 m³, as with a meter bought in June. Hours do not
  count: the first bucket of a year that started late in the evening is dated
  the next midnight, and a change of time zone moves every midnight.
- An answer that does not know its days (`recorder_since` is `None`) lowers
  nothing. It has no bucket since yesterday, or the register its last bucket
  ends on is more than 2 m³ from where the meter stands (`_trails`): Home
  Assistant keeps no statistics for the meter any more, or has yet to compile
  the last hours, those before it went down included.
- The published figure is the highest of the mark, the reading's figure
  and the recorder's. Its cost (`_ytd_cost_from_m3`, the fixed fee
  pro-rated to the day) is clamped to the floor while `basis` holds.
- A reading that comes out short of it in a round with an answer has the frame
  moved under it. Not in the first round after a start, which has no earlier
  reading to tell a dip from a climb by. The next tick asks once more either
  way.

`_fold_cycle` is the only caller that keeps the answer. It measures the
gap since the last round, picks the card in force, computes the basis
(`_cost_basis`: release version, utility, commune, residents, social
tariff, card year, and the day for a Brussels BIM household), runs `_fold`, writes the record and the in-memory hold
state back, and sets `_ytd_arbitrate` when the round swapped the meter or
wants the recorder. The hold, the low-reading run and the highest reading
seen live in memory only.

`_card_in_force` keeps a card dated after the day being priced
(`_priced_on`) off the running bill when it holds an earlier card for the
same utility and commune: next year's card put up in December waits for
1 January. A fresh install in December holds none and prices on the card
it has. The card the year is priced on, with its commune, is
stored with the cycle (`card`) so a restart in December still knows it.
`_priced_on` also keeps a round that crosses midnight on 31 December
priced in the year it was folded for.

`_compute_ytd` resolves the meter, moves the live subscription if the meter
changed, and returns nothing without one. It asks the recorder
(`_recorder_ytd_m3`, 1 January to today) only when the record cannot answer on
its own: another meter or year, no frame, no reading, a frame that has fallen
behind the published figure, or `_ytd_arbitrate`. That is cleared once the
recorder has answered, and stays set for the next tick when the query fails,
when there is nothing to weigh the answer on (no reading above 0, or no days it
knows) and when a meter event was folded meanwhile, which may have asked
something else. After that query it reads the meter again, folds, and saves the
record when it changed. If a meter event moved the cycle during the save, it
folds once more with no evidence and publishes the cycle as it stands.

The YTD Store is `_YtdStore`. Its shape moves on the minor version
(`_YTD_STORE_MINOR_VERSION`), so an older release meets a newer record without
a failed setup. `_migrate_cycle_to_v2` folds the eight-key record of minor 1
(separate live and recorder-served marks with their own year stamps) into one
record, picking the newer year and the larger figure in it. A record that
already has the new keys (`m3` or `offset_m3`) is passed through, whatever
minor version a rolled-back release stamped on it. A year stored without
`recorder_since` is dated by its `started_at`, or 1 January. The record holds
`_ytd_arbitrate` as well (`arbitrate`), or a question would be lost when Home
Assistant restarts before the tick that asks it; an older record, which does
not say, has the recorder asked once. `async_load_ytd_state` drops a record
`_cycle_from_record` cannot read rather than fail setup. The tick saves on
change, a question raised being one, a meter event that changed the record
schedules a save `_YTD_SAVE_DELAY_S` (30 s) later whether or not the figure
moved, and `async_unload_entry` flushes through `async_save_ytd_state`. A report
that changes nothing schedules none: a meter can make one every few seconds.

### Live tracking

`async_setup_live_tracking` subscribes to the resolved meter with
`async_track_state_change_event`, after unsubscribing the previous meter,
and only while the coordinator owns the entry.
`_recompute_live_ytd` converts the new state to m³ (`_state_volume_m3`),
folds it with no recorder answer and, when the figure or the cost moved,
replaces `self.data` and calls `async_update_listeners`. It does not use
`async_set_updated_data`, which would re-arm the daily timer on every
draw, and leaves `snapshot_age_hours` alone. `_publish_ytd` is that
publishing step, shared with the hourly read.

A meter with no register to follow, an external statistic or one that
resets on a schedule, is read by `_async_hourly_read` instead, set up
alongside the subscription with `async_track_time_change` at five past
each hour and torn down with it. It runs `_compute_ytd` against the card
already held, with no fetch, and publishes through `_publish_ytd`.
`_compute_ytd` takes `_ytd_lock` around `_read_ytd`, the body of the
year's computation, so a refresh and the hourly read never interleave;
the hourly read skips a round the lock is already held for.

### The recorder reads

`_recorder_daily_rows` asks `statistics_during_period` for daily buckets
of `change`, `sum` and `state` in m³, through the recorder's executor,
leaving `state` out for an external statistic or a meter that resets on
a schedule, whose state is not a register. The coordinator keeps that
verdict for a meter in `_resetting_meter`, taken from its last numeric
state since an unavailable one loses the attributes it rests on, and
`_live_reading` gives no reading for such a meter. A meter with no
numeric state yet, one whose integration comes up after this one, reads
as a register until it reports; the two cached year-long reads below
keep the verdict they were made under and are made again once it
changes. It
returns `None` when there is no recorder, no running instance, or no
statistic for the meter, and raises `RecorderUnavailable` when a running
recorder failed to answer. `_row_change` reads a change within
`_SUM_NOISE_M3` (1e-6 m³) of zero as zero, since after adjusted statistics
a day that stood still can come out one float step off it.
`_admitted_changes` then decides which buckets are water, by what the
register did. What can pass for a day's water (`_days_water`) is 2 m³, or
on a meter that draws more, three times what it draws at least on two days
of three. Days that added the whole register without ending below the one
before tell nothing of that, and a week of others has to be known. One step
is 30 m³, or a day's water where that is more.

- A first bucket whose change is the meter's whole running total is
  dropped, unless that is less than its register and no more than 30 m³. The
  sum of a new sensor starts at 0 with its first reading, so it is the water
  of its first day.
- A bucket counts its change. The one after a negative day is netted
  against that day, and refused when nothing is left.
- A bucket whose change is at least its own register, to within
  `_SUM_NOISE_M3`, holds a fall Home Assistant took for a restart (a
  register below zero, as imported history leaves it, is not measured
  against). It counts the climb from the register before. When it ends
  below that one, or none is known, it counts its change if the days since
  the register last moved can have drawn as much, a day's water and 1 m³ more
  for each one in between, and is refused if they cannot. An entity keeps its
  old reading on some of those days, and on others has none and no bucket.
- A register that came down is remembered (`_Fall`) until it is back where it
  stood, however long after. Back by a jump no more than a day's water short of
  the fall it was a low reading (`_low_reading_ended`), and the climb from where
  it stood is the water since. A fall no deeper than that is over once the
  register is past it, however it got there. The days in between keep what
  they climbed on the wrong register and the bucket it came back in holds the
  rest (`_settle_the_days_since`); where they claim more than there was they
  count nothing. `_came_back` tells the jump from water and from a replaced
  meter:
  - One of up to 100 m³ from a register that did not fall near 0 is the way
    back. A larger one, or one from near 0, also has to land where the water
    since can have taken it: what the days since count, 1 m³ for each day that
    counts none (those the register had stood still before it fell included),
    and a filled pool, 30 m³, on top.
  - A register that had climbed on from near 0 may be a new meter or a counter
    that started again, so it has to land right where the water of the days
    since would have taken it, or within a week of the fall where it was when
    it fell or up to a day's water lower, as a counter does that has the total
    it lost put back.
    What was drawn above that is less than it fell by, or water alone would
    have taken it there. It is no more than a day's water when the register had
    not reached 30 m³ before it fell, since a pool can then have taken a counter
    there. From higher, the day it lands may have filled a pool, 30 m³. Later
    than a week after the fall it is no more than such a counter draws on a day
    (`busy`, below), or one filled then would pass for the way back.
  - A climb from near 0 that the days since can have drawn is water, and on a
    counter known by its other restarts so is any other. Unless it lands there
    within a week of the fall and is more than such a counter draws on a day
    (`busy`): 6 m³ on top of what the busiest of the last 31 (`_BUSY_DAYS`)
    drew, up to one step. When such a day took it from near 0 to where it had
    stood, or up to a day's water above that, only the difference is sure
    (`_drawn_at_least`), unless another day had taken it as far: a misread that
    passed would let the next one pass from higher.
- A bucket a later register shows was a misread keeps only its climb
  (`_took_back_a_spike`: the last admitted one, or one up to
  `_MISREAD_DAYS` (7) back). The register shows it by coming back between
  where that day began and ended, or within a day's water of where it began,
  and one that ends a little below that is remembered as a fall. When days came
  after it, or the register is back near 0 where a counter that started again
  stands too, only for a jump more than a day's water above all the water of
  those days, more than a day's water of which goes. Unless it is back near 0
  that is 2 m³ on any meter: no counter comes back between days that draw more.
- A bucket claiming more than `_IMPLAUSIBLE_JUMP_M3` (100 m³) plus 1 m³ per
  day without a bucket is refused (`_exceeds_a_day`). A refused bucket is kept
  beside the admitted ones with the falls the register had not come back from
  before it. When the register is right again within `_MISREAD_DAYS`, it was a
  misread (`_refused_misread`): where it stood before that bucket, or before a
  low reading it jumped up from, and the water of the days since, no more than
  one step or a tenth of the jump on top. From exactly 0, where a counter that
  started again is too, it has to come down to where the meter stood before
  that. A jump up to where the meter had stood or higher, from a low reading it
  had counted on from, is its total put back as long as the register does not
  come down from there. A bucket that was a misread is then read as if the
  register had never gone up: on from where the days since would have taken it,
  or from where it stood when those claim more than there was, and count
  nothing.

A counter that starts again from 0 every so often without saying so looks
like a meter replaced each time. `_read_registers` notes every fall to
near 0, a day's water or less, that the register climbs on from, and drops those
that turn out to be part of a misread. The fall being judged is no evidence
of its own: the counter is known by its other restarts, one from no higher and
at least half as high or its `_reach`, twice the second highest level it
restarted from and a day's water. With two or more left the rows are gone
through again, and a bucket's change is taken as it comes while its register is
no more than one step above `_reach`, and the one before was too or it has just
fallen to near 0. The step is for a leak or a pool, which draw more than any
day before them. What makes a counter known does without it, or a meter with
two bad nights would pass for one. The sum of a `total` sensor follows such a
counter down, so there a fall of more than a tenth counts the register it ends
on.

A counter can misread as well. A bucket that adds more than one step is no water
of it. Nor is it a restart, of a register not known as a counter either, when
one that climbed by more than that from one day to the next comes down by more
than a tenth within `_MISREAD_DAYS`. A bucket it falls in is a misread
(`_misread_that_day`) when it began higher than a day's water and closes no more
than that above where it began, and what it takes to get there from 0, or what
it had climbed before it fell, is more than it draws on a day (`busy`). At 0
for a moment it adds all it had measured once more, however little that is.
One that does start again every night closes lower than the day before about as
often as higher, and one that does so now and then hardly ever. So once it has
closed higher more than `_MISREAD_DAYS` times since it last closed lower, and
over all rows read more than three times as often as lower, a day it comes back
from 0 counts what it climbed, and so do those before it since that last one
(`_without_moments_at_0`).

`_recorder_ytd_m3` sums what was admitted since 1 January and returns it
with the amount taken back and the start of the year's first bucket, `None`
when there is no bucket since yesterday or the register of the last one is not
where the meter stands (`_trails`); a year whose buckets were all
refused, more than `_REFUSALS_BEFORE_UNREADABLE` of them, is unreadable
rather than empty. The rows it reads begin `_LOOK_BACK` (31 days) earlier:
what the register did in December tells a counter from a meter on 1 January,
and where a meter stood before a misread that lasts into the year.
`_recorder_full_year_m3` reads a closed calendar year the same way for the
projection Repair: it needs a bucket before 1 January, one in December and
buckets on two days in three (`_enough_days`), and offers nothing for a year
with a refused day.

### Deferred meter history at setup

Setup's own refresh runs inside a startup stage Home Assistant times for
every integration together. So with `defer_meter_history` the first
`_compute_ytd` still folds the year to date but leaves out the two
year-long reads (`_read_meter_history`: the projection check and the metered
days) and sets `meter_history_pending`. `async_read_meter_history` then
makes them in the background and republishes only the year figures,
computed from the year to date already published, so nothing is folded
twice.

## The year figures

`_read_metered_days` reads the meter's closed days back `_METERED_DAYS`
(365 + 31) days, once a day per meter, through `_admitted_changes` at debug
level, and saves `meter`, `read_on`, `register` (whether it read the
meter as a register) and `days` to the metered Store
(`be_water_prices.<entry_id>.metered`). A read made under another verdict
than the meter's current one is made again the same day: a meter that only
says it resets once its integration is up was read as a register at
setup, which for a daily meter gave a fifth of its water. The hourly read
of such a meter makes it, and `_publish_ytd` republishes the year figures
when they moved even if the year to date did not. A failed read keeps the
last one for up to `_METERED_HOLD` (7 days), but not one made under the
other verdict, and `async_load_metered_days` adopts a stored read only
within that window; a record without `register` reads as a register's.

`_year_figures` builds `YearFigures` from it on the card in force:
`_rolling_year_m3` is the 365 closed days before the read, priced as a
year; the projection is the year to date plus last year's same remaining
days (`_rest_of_year_m3`, which handles 29 February), and its cost is the
running bill plus what those days add. `_metered_m3` applies the coverage
rule to each window: a bucket in the month before it, one in its last
month, and two days in three.

## Meter resolution

`async_resolve_meter_entity` returns the `water_meter_sensor` option when
set, else the first `water` source of the Energy dashboard
(`_discover_energy_water_meter`, which waits at most
`_ENERGY_MANAGER_TIMEOUT_S`, 10 s, for the energy manager and also returns
how many water sources it lists). With several, the first is billed, a
warning is logged and the several-meters card is raised. A unit Home
Assistant cannot convert to m³ is refused on both sides: the live reading
reads as `None`, and `_refuse_an_unconvertible_unit` raises
`RecorderUnavailable` before the recorder query, since the recorder would
return the figures unconverted. No unit, ASCII `m3` and `m³`
(`_ALREADY_CUBIC_METRES`) need no conversion on either side.

## Repairs cards

All four are keyed on the entry id. They outlive an unload: a reload is
an unload and a setup, and saving the options is a reload, so a card
deleted there lost the user's choice to ignore it and the first refresh
raised it afresh. That refresh deletes the ones that no longer hold
instead, the postcode card on a refresh that serves the held card too
and the projection card once no meter resolves. One that fails with
nothing to serve deletes them all, the several-meters card only once a
meter is set. Where no setup follows
they go with the entry: `_forget_coordinator` in `__init__.py` deletes
them when the entry is disabled or a setup fails past the first refresh,
and `async_remove_entry` when it is removed (`_clear_repair_cards`).

- `snapshot_stale_<entry_id>` (`_sync_repair_issue`), fixable: the fix
  flow in `repairs.py` runs `async_fetch_now` and aborts with
  `utility_late` when the fetch worked and the card is past its end
  (`served_until`, 31 March for last year's card), and with `still_stale`
  when the refresh failed, so the card stays. It waits for a setup under
  way, before that fetch and after it, and goes by what the entry holds
  then; it completes when the card is gone, with an entry that was removed
  or disabled for one, and fetches nothing when that first setup took it
  down. Its form renders `last_error` as markdown, so the
  flow hands it over with every ASCII punctuation character backslashed and
  on one line (`_literal`): the message can quote what a card host chose,
  and a link or a remote picture written there showed in the admin's
  dialog.
- `projection_outdated_<entry_id>` (`_sync_projection_issue`), fixable:
  last calendar year's metered figure, rounded, when it lies within the
  consumption bounds and is at least `PROJECTION_DRIFT_RATIO` (10 %) off
  the typed figure. The fix writes it into the options, which reloads the
  entry. The answer is kept in memory per meter, year, typed figure and
  register verdict, so later ticks skip the query until a restart or until
  the meter says it resets.
- `several_water_meters_<entry_id>` (`_sync_several_meters_issue`): the
  Energy dashboard lists more than one water source and no meter is set.
- `operator_moved_<entry_id>` (`_sync_operator_issue`): the stored
  postcode no longer resolves to the entry's utility. Quiet without a
  postcode, for one that does not resolve, when the utility is among the
  candidates or the candidates equal `postcode_resolved`, the answer the
  household already overrode.

## Ownership

`_owns_the_entry` is true while the coordinator is not retired and the
entry is `SETUP_IN_PROGRESS` or `LOADED`. Home Assistant cancels a refresh
still running only once the entry is unloaded, and the hourly read of the
meter not at all, so either can land on an entry that is going or gone:
every write (the Stores, the Repairs cards, the meter subscription) checks
it first. `async_retire`, called from `_forget_coordinator`, marks the
coordinator retired and drops its subscription. `entry_coordinator`
returns `entry.runtime_data` only while it still owns the entry, and is
what the Repairs flows and the price history use.

## The price history

`_async_rewrite_price_history` calls `statistics.async_maybe_backfill_once`
after a tick. It is scheduled, not awaited, and not started eagerly: the
gate reads `coordinator.data`, which Home Assistant replaces only once the
tick has returned. The gate (`backfill_year` in the entry's data) is the
year, the utility, the card's year and the commune, all as the coordinator
holds them, so a change saved while the rows are being written redraws them
once the reload has applied it. A card published
late redraws January's line on the tick that brings it. A stale snapshot
leaves the gate unstamped. Writing the gate updates the entry, and the
update listener reloads it. The rest is in
[entities.md](entities.md).

## The Stores and their removal

| Store key | Version | Holds |
| --- | --- | --- |
| `be_water_prices.<entry_id>.ytd` | 1, minor 2 | the `_YtdCycle` and the card in force |
| `be_water_prices.<entry_id>.metered` | 1 | the last read of the meter's days |
| `be_water_prices.<entry_id>.card` | 1 | the last good card, its fetch time and commune, and the VAT rates last read |

A direct write goes through `async_write`, which logs one that fails and
says so to its caller: from Home Assistant 2027.1 on `Store.async_save`
raises it, and a full disk is no reason to end a refresh or an unload. A
`.storage` that is gone and cannot be made raises on every version. A
cycle that could not be written is written again by the next tick or the
unload (`_write_cycle`). `Store` writes a record it migrated from inside
the load, so `_YtdStore.async_load` returns that record when only the
write failed. An older Home Assistant logs a full disk itself and tells
nobody, so there the cycle waits for its next change.

`async_remove_entry` calls `async_remove_stores`, which deletes all three,
so removing and re-adding a utility starts clean. The unload before it ends
with `async_finish_writes`: Home Assistant cancels a refresh still running
after the unload but not the thread writing its file, which put the file
back.

## The refresh service and the button

`be_water_prices.refresh`, registered in `async_setup`, runs
`async_fetch_now` on every entry `loaded_entries` returns (the one named by
`entry_id`, else all loaded ones) side by side and returns when they are
done. Options saved meanwhile end the fetch and set the entry up again,
which fetches too: `async_fetch_now` then waits for that setup, and for a
reload asked for meanwhile, such as the one a change of operator or commune
brings when it rewrites the price history (`async_settled`). A named entry
that is not loaded is refused with `unknown_entry`.
It is registered with `async_register_admin_service`, as `backfill_prices`
is, so a user who is not an administrator is refused and an automation,
which has no user, is not.

A refresh fetches at most once in `MIN_FETCH_INTERVAL` (15 minutes),
counted on the event loop's clock from the start of the last fetch,
whether it worked or not. Within it `_async_update_data` returns the data
it holds: nothing is fetched, the year is not folded and the meter's year
is not read from the recorder. After a refresh that failed it raises
`UpdateFailed` again instead, so the entry is not marked recovered with
nothing tried. Home Assistant's `update_entity`, which any
user who may control an entity can call, runs the coordinator's debounced
refresh, at most one every ten seconds, and every one of them fetched. The
tick goes through the same check and is never held by it: Home Assistant
arms the tick `UPDATE_INTERVAL_HOURS` after the end of the last refresh,
on that same clock, so a day with no other refresh fetches once, as it
did. `async_fetch_now` forgets the last fetch, then refreshes: the refresh
action and the stale Repair's retry run it, since only an administrator
can ask for either, and an administrator can fetch at any time anyway by
reloading the entry, whose first refresh always fetches.

An automation or script that is turned off, reloaded or started over while
it waits for a refresh cancels it. Home Assistant marks the coordinator
failed for that without telling the entities, which the meter's next report
did: they were unavailable until the next tick, up to a day. So
`_async_refresh`, which every refresh goes through, the debounced one of
`update_entity` included, runs Home Assistant's own in a background task of
the entry, all but the first, which is the setup's. A caller that is
cancelled leaves it to finish, and it counts as any other refresh: the tick
is armed from its end, and the next fetch held from its start unless the
`refresh` action was asked for meanwhile. That caller's lock is gone with
it, so the next refresh first waits for the task (`_refreshing`), and no
two ever run side by side. An unload and a stop of Home Assistant do cancel
it: whoever waits for it goes on, and no refresh follows it.

The *Refresh tariff* button (`button.py`, `RefreshButton`) awaits
`async_refresh` and stays available while the sensors are not, since it is
how an entry whose card cannot be read is retried. Any user who is not
read-only can press a button, so a press within `MIN_FETCH_INTERVAL` of
the last fetch, alone or among presses arriving together, is refused with
the translated `refresh_pressed_recently` error. It gives the time the
last fetch began and the time the next can, rounded up to the minute.
`backfill_prices` is described in [entities.md](entities.md).
