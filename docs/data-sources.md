# Data sources

Where every input the integration prices on comes from: the utilities'
own publications, the project's card archive, Home Assistant's recorder
and Energy dashboard, the postcode tables, the phantom commune lists and
the regulated figures kept in `const.py`.

## The utilities' pages and PDFs

Each utility has one extractor under `providers/`, which fetches the
utility's own tariff page or PDF through Home Assistant's shared HTTP
session and parses it into a `WaterTariff`. Every request carries the
same User-Agent (`USER_AGENT` in `providers/_pdf.py`, the integration's
name and version). A network failure, an HTTP 5xx, a 429 or a bot check
in place of the page is a `TransientFetchError`; any other HTTP error,
or a page that no longer parses, is an `ExtractorError`. What each
utility publishes, where, and how its parser reads it is on that
utility's page, `providers/<utility>.md` (for example
[providers/swde.md](providers/swde.md)); the shared fetch, PDF and HTML
machinery is in [provider-framework.md](provider-framework.md).

## The card archive

The `water/` directory of
[be_price_cards](https://github.com/renaudallard/be_price_cards), the
repository the electricity and gas integrations keep their archives in
too, holds every utility's parsed card, one JSON file per utility, commune
and month:

```
cards/<utility>/<commune>/<YYYY-MM>.json
```

Until November 2026 the archive was this repository's `archive` branch,
with the rows at its root. The branch stopped updating when the archive
moved and is left as it was for the installations that still read it; the
first run in the cards repository took its tree over.

`<utility>` is the extractor id and `<commune>` the id the integration
passes to `fetch_for_commune` (Pidpa's slug, Farys's numeric id, De
Watergroep's GUID), or `default` for the no-commune fetch. A row is
`tariff_to_dict` of the card plus `_seen_on` (the capture day),
`_commune` and `_commune_label` on a commune row, and `_sources`, the pages,
PDFs and pictures the parse read, each pointing at its text under
`texts/<sha256>.txt` and, for a PDF, naming its digest (`pdf`, with the
`readers` that rendered it). A picture read by OCR (AIEC's card) is a
source of variant `ocr` naming its digest (`picture`) and the engine
(`ocr`: Tesseract's version, its arguments and a digest of the code that
prepares the picture). `pdfs.json` maps a digest to
`<release tag>/<sha256>.pdf` (`.jpg`, `.png`); `coverage.md` and
`coverage/<utility>.md` list the months held.

`law.json` holds the VAT rate the law sets on water, one figure a month
under `vat` ("2026-12": 0.06), from January two years back, the earliest
day a bill is priced for. Royal decree no. 20 of 20 July 1970 puts tap
water in table A, category XIII. Justel has the decree's record without its
text, so `scripts/water_vat.py` asks the European Commission's VAT database
(TEDB, a SOAP service at `ec.europa.eu/taxation_customs/tedb/ws/`), whose
entry for water in Belgium names that category. Every run writes the file
afresh, a month at the newest rate that came into force in it or before.
An answer that gives water no rate for a month, or two, writes nothing, and
neither does one that never came: the run says so and the file stays. The
`vat_rate` in a Walloon row says nothing of its month: it is the
`DEFAULT_VAT_RATE` of the archiver that wrote or last replayed it, and is not
billed.

`scripts/archive_cards.py` writes it. It walks every registered utility,
fetching the default card and, unless `--defaults-only`, every commune the
utility lists, and rewrites a month's row only when the card changed
(`_same_card` ignores `_seen_on` and the text paths). `_seen_on` is
therefore the first day that month's row saw its card. A month whose card
matches the month before points at that month's texts rather than storing
them again, and months more than thirty-six before the running one
(`_KEEP_MONTHS`) are pruned, with the texts nothing refers to any more.
A text is written and read back with `surrogatepass`: pdfminer reads a
glyph of a font mapped through Identity as its code, which can be half a
surrogate pair that strict UTF-8 refuses, and one such card stopped the
whole walk. A row is read as UTF-8 by every installation, so a row holding
one in a field (a commune Water-link's card names) is not written: that
card fails alone, in the walk and in a replay, and the row held before
stays whole (`test_a_row_no_utf8_file_can_hold_fails_its_card_alone`).
When the parser sources (`providers/*.py`, `const.py`), the PDF reader or
Tesseract change, every stored row is replayed offline from its texts with
the clock pinned to its `_seen_on`, and rewritten where the parse differs
(`--reparse` forces the replay, `--rerender` a fresh render of every
PDF and a fresh reading of every picture). A picture is read only where
Tesseract is installed, which the workflow does; a run without it takes
the archive's reading as an installation does and says so. The workflow `.github/workflows/archive_cards.yml` runs it daily
at 05:23 UTC, walking the communes on Sundays only; how it pushes and
reports is in [ci-and-testing.md](ci-and-testing.md). Water-link's CDN
refuses GitHub's runners, so its rows are stored by running the script
from a residential address.

With `--pdfs DIR` each PDF or picture whose bytes the archive has not
recorded is written to `DIR/water-<YYYY-MM>/<sha256>.pdf` (`.jpg`, `.png`)
and the workflow uploads it to the release of that name in
be_price_cards. The integration
never reads those releases; only the archiver's replay fetches a kept card
back.

The integration reads the archive through `CARD_ARCHIVE_URL`
(`raw.githubusercontent.com`, `be_price_cards/main/water`) from
`providers/_archive.py`: `archived_row` asks for
`cards/<utility>/<commune>/<YYYY-MM>.json`, the commune percent-encoded, with the
usual User-Agent and nothing else. A transient failure is raised; any
other HTTP error (a missing month is a 404), a body that is not JSON or a
JSON value that is not an object reads as no row, and so does a body past
`MAX_ROW_CHARS` (64 KiB) or with more than `MAX_ROW_BRACKETS` (64)
brackets and braces, which is never parsed: the largest real row is 1,410
characters with seven. A row is parsed in a worker thread. `archived_law_vat`
asks for `law.json` under the same limits and refuses it whole when a month
or a rate in it does not read. The coordinator asks for it on each refresh of
a Walloon entry, and
reads a row when a refresh fails (when it is asked, and how far back it
walks, is in [coordinator.md](coordinator.md)), and AIEC reads the text the
archive's OCR made of its picture (`archived_picture_text`, a text only
from `texts/<sha256>.txt` and only when its SHA-256 is its name). The
`card_archive` option (`CONF_CARD_ARCHIVE`, on by default) turns all of it off.

## The recorder and the Energy dashboard

With no `water_meter_sensor` set, the meter is the first water source in
the Energy dashboard's preferences: `_discover_energy_water_meter` takes its
`stat_energy_from` from the manager's `energy_sources`, where it is of type
`water`, or from Home Assistant 2027.1 on from its `sources`, where it is of
resource `water` and type `meter` (through
`homeassistant.components.energy.async_get_manager`, waiting at most
10 s) and counts the water sources for the several-meters card. That is
all the dashboard is read for. Home Assistant loads the manager once for
every integration, in the task of the first one that asks, so the load runs
in a background task shared by the entries (`_energy_manager`): giving up on
it, or an unload meanwhile, cancels it for nobody. From 2026.7 on a load that
another integration cancelled fails the refresh, and Home Assistant retries a
setup.

The meter itself is read two ways. The live path takes the entity's
state (from its state events, and from `hass.states` on a tick) and
converts it to m³ with Home Assistant's `VolumeConverter`. The recorder
path reads the meter's long-term statistics, never its state history:
`get_metadata` first, to refuse a unit the recorder could not convert,
then `statistics_during_period` with the `day` period, the volume unit
class set to m³, and the `change`, `sum` and `state` columns. Days are
local days. Three windows are asked for:

- 1 January to today, for the year to date (`_recorder_ytd_m3`);
- the 396 closed days before today (`_METERED_DAYS`), for the rolling year
  and the year-end projection (`_read_metered_days`);
- 1 December of the year before last to 31 December of last year, for the
  projection Repair (`_recorder_full_year_m3`).

`change` is what is summed; `sum` only shows whether the first bucket's
change is the meter's whole running total, and `state` is the register a
day's change is checked against. `state` is only asked for a statistic
Home Assistant compiles from a sensor: an external one, filed under a
`domain:object` id (`_is_external_statistic`), carries whatever state the
integration that writes it chose, so it is read from `change` and `sum`
alone. So is a meter that goes back to zero on a schedule
(`_resets_on_a_cycle`: a `next_reset` attribute, or the `total` state
class with a `last_reset`), whose live state is not used either. How the buckets are filtered is in
[coordinator.md](coordinator.md). `statistics.py` also reads the recorder
for its own writes (the newest compiled statistics run, and whether a
price sensor has rows before a date); see [entities.md](entities.md).

## Postcodes

`providers/_postcodes.py` maps a postcode to the utilities serving it.
`resolve_candidates` accepts exactly four ASCII digits and returns an
empty tuple for an unknown postcode, one utility for most, and two or
three for the 23 postcodes split between operators at street level
(`_SPLIT_POSTCODES`, eight Flemish and 15 Walloon), where the
config flow asks the household to pick. `resolve` returns the first
candidate. The rules, in order:

1. `_SECONDARY_POSTCODES`: five secondary postcodes of a commune neither
   commune dropdown names under that postcode.
2. 1000 to 1299: VIVAQUA.
3. 2000 to 2070 and `_WATER_LINK_POSTCODES` (the city's other districts,
   Hove, Mortsel, Edegem): Water-link; the rest of 2000 to 2999: Pidpa.
4. `_FARYS_POSTCODES_VLAAMS_BRABANT` (17): Farys; the rest of 1500 to 1999
   and 3000 to 3999: De Watergroep.
5. 1300 to 1499 and 4000 to 7999: `_COUNTED_POSTCODES`, six corrections,
   then `_PER_POSTCODE` (541 postcodes), with
   no fallback, so a postcode served by a régie communale without an
   extractor is unresolved and goes to the manual picker.
6. 8300 and 8301: AGSO Knokke-Heist; `_AQUADUIN_POSTCODES` (6): Aquaduin;
   `_DWG_POSTCODES_FLANDERS` (122): De Watergroep; the rest of 8000 to
   9999: Farys.

The config flow calls it at setup and on reconfigure, and the coordinator
calls it on every successful tick to raise the `operator_moved` Repairs
card when a stored postcode has moved to another operator.

`scripts/refresh_postcodes.py` regenerates the three generated tables and
prints them to stdout for pasting:

- `_PER_POSTCODE`: for each Walloon polygon of Opendatasoft's
  `georef-belgium-postal-codes` set, the centroid is queried against the
  Géoportail Wallonie ZDE layer (`ZDE_QUERY_URL`, published under CC BY
  4.0), and its `DISTRIBUTEUR` mapped to a utility id
  (`_DISTRIBUTEUR_TO_UTILITY`). Distributors without an extractor are
  left out.
- `_DWG_POSTCODES_FLANDERS` and `_FARYS_POSTCODES_VLAAMS_BRABANT`: the
  postcodes in De Watergroep's tariff page dropdown and not in Farys's
  (8000 to 9999), and the reverse (1500 to 1999), with Farys's phantom
  labels filtered first and the Aquaduin and split postcodes left out.

The centroid decides for the whole postcode, so a postcode of several
villages can land on the wrong operator. The Walloon half of
`_SPLIT_POSTCODES` and `_COUNTED_POSTCODES` correct that by hand from a count
of the region's address register in the distribution zones, made on
22 December 2026: an operator with at least a tenth of the addresses is
offered, and a postcode where a régie without an extractor has that many
goes to the manual picker. Both win over the generated table, so a
regeneration leaves them alone.

It aborts rather than print a short result: a ZDE query failing three
times, fewer than 400 Walloon postcodes, or fewer than 100 postcodes in
either dropdown. Run it once a year, since distributors update the ZDE
and intercommunales merge. The other tables are kept by hand.

## Phantom commune blocklists

`_phantom_blocklists.py` lists commune options a utility's own list offers
but has no tariff behind. It imports nothing outside the standard library,
so `scripts/refresh_postcodes.py` can load it without the providers
package.

- `FARYS_UNSERVABLE_LABELS`: 23 Farys dropdown labels whose commune the
  tariff endpoint returns no data for (street-level splits where De
  Watergroep is the operator). `farys.py` drops them from
  `list_communes`, and `refresh_postcodes.py` drops them before computing
  the carve-outs.
- `FARYS_UNSERVABLE_IDS`: the same 23 by Farys's option id.
- `PIDPA_UNSERVABLE_SLUGS`: `antwerpen`, a sitemap page with no household
  tariff table; `pidpa.py` drops it from `list_communes`.

On every setup `_drop_phantom_commune_if_blocked` in `__init__.py` removes
a saved Farys id or Pidpa slug found in these lists from the entry's
options, so an addition reaches entries that picked the commune earlier.

## Regulated constants

`const.py` holds the figures the regulator sets rather than the utility:

- **Flemish korting cap.** `FLANDERS_KORTING_MAX_RESIDENTS` (5), the most
  residents the korting counts, a rule the De Watergroep, Pidpa, AGSO and
  Aquaduin cards state. The vastrecht and the korting themselves are not
  constants: every Flemish parser reads them off its card, and
  `scripts/live_check.py` fails when the Flemish cards of one year
  disagree on either (`_check_flanders_fixed`).
- **VAT.** `DEFAULT_VAT_RATE` (6 %), the rate the law sets on water. The
  Pidpa Tariefplan, which gives none, is billed at it, and so is a Walloon
  card until `law.json` has been read from the card archive (above), or with
  the archive switched off. Every
  other card's rate is read off it (`vat_from_pair`, `vat_from_percent` in
  `providers/base.py`). `scripts/live_check.py` fails when the constant or a
  card gives another rate than the law (`_check_vat`).

The Walloon CVA and FSE are not constants either. Every Walloon page
prints both beside its CVD (AIEC's picture too, read or transcribed
with its CVD), and each extractor reads them and passes them through
`spge_components` in `providers/_walloon_simple.py`. A figure the page does not
print fails the fetch, and `scripts/live_check.py` fails when the cards of
one year disagree on either (`_check_spge`). Saint-Léger's decision prints
neither, so its card takes SWDE's, read in the same fetch.

How they enter the bill is in [pricing-model.md](pricing-model.md).
