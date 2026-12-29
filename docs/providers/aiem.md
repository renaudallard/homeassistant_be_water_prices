# AIEM

Module: `custom_components/be_water_prices/providers/aiem.py`, a thin
wrapper over the shared prose parser in
`custom_components/be_water_prices/providers/_walloon_simple.py`.
Tests: `tests/test_walloon_small.py`. Fixture:
`tests/fixtures/aiem_2026.html`.

Association Intercommunale des Eaux de la Molignée: about 12 k connections
(about 25 k people) in the Molignée valley.

## Where the tariff is

- One HTML page on the operator's own site:
  https://www.aiem.be/prix-de-l-eau (`SOURCE_URL`).
- The page explains the bill in prose and then prints the current values:
  "Valeur actuelle du CVD : 2,87€ HTVA 6% (à partir du 01/02/2025)",
  "Valeur actuelle du CVA : 2,748€ HTVA 6% (à partir du 01/01/2026)" and,
  for the Fonds social, "Nombre de m³ x 0,0339€ HTVA 6%".
- There is no fallback source.

## Region and communes

- Wallonia. The postcode resolver's ZDE-derived table (`_PER_POSTCODE` in
  `providers/_postcodes.py`) maps 5520, 5521, 5522, 5523, 5524, 5537, 5640,
  5641, 5644 and 5646 to `aiem`. 5070 (Fosses-la-Ville) is shared with
  INASEP and put to the user.
- One card for the whole area, no commune picker.

## How each figure is read

The extractor is built by `build_extractor` and parses with
`_walloon_simple.parse_tariff`. Script and style tags are dropped and the
page is read as flat text.

- `cvd_eur_per_m3` (`read_card`, then `parse_cvd`): the page spells out the
  formula with worked examples before it gives the value, "0,5 x CVD (soit
  1,435€)", so a first-match read would take half the rate. The parser tries,
  in order:
  1. `_ACTUAL_CVD_RE`, "actuelle du CVD ... N,NNN €". This is the anchor
     AIEM's page answers to. Where it gives the next one as well, "2,87€
     HTVA 6% (à partir du 01/02/2025), 3,05€ HTVA 6% (à partir du ...)", the
     one whose day came last is taken, a dearer one with no day beside it is
     refused, and only what stands inside the plausibility window is read.
  2. `_LABELED_DIST_CVD_RE`, "distribution (CVD) : N,NNN €" (the
     Callmepower phrasing, not present here).
  3. The generic scan `_CVD_RE`: every "CVD ... N,NNN €", the largest one
     inside the window, skipping a value equal to the CVA the page prints.

  The window is `_MIN_PLAUSIBLE_CVD` 1.5 to `_MAX_PLAUSIBLE_CVD` 6.0 EUR/m³.
  The floor is set to exclude the 1,435 example: a page left with only the
  example raises "no plausible CVD" rather than billing half the rate. The
  fixture reads 2,87.
- CVA and FSE: read the same way, "actuelle du CVA ..." and "Fonds social de
  l'eau ... x 0,0339€", then handed to `spge_components` (see below).
- `yearly_fixed_fee`: the redevance, `20 x CVD + 30 x CVA`, computed by
  `build_tariff`. The page does not print it as a figure.
- VAT: the page prints ex-VAT ("HTVA 6%") figures; `vat_rate` is the rate
  those statements give (`stated_vat_rate`).

### CVA and FSE

Both are the SPGE flat-Wallonia figures, read off the page and checked by
`spge_components` in `providers/_walloon_simple.py`: the card is priced on
them as printed. A figure the page does not print, or one outside its window
(1 to 10 EUR/m³ for the CVA, 0,01 to 0,2 for the FSE), fails the fetch.

### Year and dates

- The page heads its card with no year. It dates the three figures one by
  one, "2,748€ HTVA 6% (à partir du 01/01/2026)", "0,0339€ HTVA 6% (depuis
  le 01 janvier 2026)", and the 1st of January beside the CVD or the CVA names
  the year (`read_card`). Only that day does: the CVD line's "01/02/2025" is
  the day the CVD last moved. Failing that, `detect_published_year` looks
  for a year anywhere on the page, and a page that states none is dated by
  the Belgian clock (`belgian_today`) and labelled "(page states no year)".
- `valid_from`: the newer of the days beside the CVD and the CVA, "2,87€
  HTVA 6% (à partir du DD/MM/YYYY)" (`read_card`). The fixture's CVD
  dates from 01/02/2025, its CVA from 01/01/2026, so the 2026 card runs
  from 1 January. A figure already dated next year makes the card next
  year's.
- `valid_until` is 31 December, or 31 March of the current year for a card
  of the year before (`carry_prior_year_card`).

## Failures

- Network errors, timeouts, HTTP 5xx, 429 and bot checks raise
  `TransientFetchError` (`fetch_text` in `providers/_pdf.py`); other HTTP
  errors and a redirect off the site or off https raise `ExtractorError`.
- `ExtractorError`: no CVD at all, no CVD inside the window, a CVA or FSE
  not printed or outside its window, two amounts for one figure that no day
  tells apart, VAT named at no rate that can be read or at two.

## Checks

- Live check (`scripts/live_check.py`): the default fetch, no CI skip. It is
  part of the Walloon SPGE comparison, which fails when the Walloon cards
  of one year disagree on the CVA or the FSE.
- Drift check (`scripts/fixture_drift.py`, weekly): "AIEM" against
  `aiem_2026.html`.

## Quirks

- The page has no heading with a year: the days beside its figures date it.
  A page left on last year's rates in January is dated last year by them.
- `tests/test_walloon_small.py` pins the example trap: with a larger figure
  in an example, only the "actuelle du CVD" anchor still gets the value
  right.
- Tier math (half CVD on the first 30 m³, CVA exempt there) is in
  `pricing.py`; see [the pricing model](../pricing-model.md).

## See also

- [The provider framework](../provider-framework.md): the extractor
  protocol, the shared fetch helpers and their error classes.
- [The coordinator](../coordinator.md): what a failed fetch leaves on the
  entry (the last good snapshot, the stale-snapshot Repair, the card
  archive).
- [The pricing model](../pricing-model.md): how the card becomes a bill.
