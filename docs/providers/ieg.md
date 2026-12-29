# IEG

Module: `custom_components/be_water_prices/providers/ieg.py`, a thin
wrapper over the shared prose parser in
`custom_components/be_water_prices/providers/_walloon_simple.py`.
Tests: `tests/test_walloon_small.py`. Fixture:
`tests/fixtures/ieg_2026.html`.

Intercommunale d'Electricité et de Gaz, Mouscron (about 50 k people).
Despite the name it also runs the water network for Mouscron and a few
neighbouring communes.

## Where the tariff is

- The operator's own page:
  https://ieg.be/eau/espace-client/facturation/structure-du-prix-de-leau/
  (`SOURCE_URL`).
- The page states the year and lists the components in prose: "A partir
  du 1er janvier 2026, le prix du m³ d’eau distribuée par IEG est établi
  comme suit : CVD : Coût Vérité de Distribution : 2,3800€/m³ CVA : Coût
  Vérité d’Assainissement : 2,7480€/m³", and further down "Une
  contribution au fonds social de l’eau de 0,0339€ est perçue sur chaque
  m³ consommé".
- There is no fallback source.

## Region and communes

- Wallonia. The resolver's ZDE-derived table (`_PER_POSTCODE` in
  `providers/_postcodes.py`) maps 7700 and 7712 to `ieg`.
- One card for the whole area, no commune picker.

## How each figure is read

Built by `build_extractor` and parsed with `_walloon_simple.parse_tariff`,
on the page's flat text with script and style tags dropped.

- `cvd_eur_per_m3` (`read_card`): the IEG pattern "CVD : Coût Vérité de
  Distribution : N €", so a sentence on the CVD to come is not read for it.
  Should the label change, the generic scan answers (`parse_cvd`): every
  "CVD ... N,NNN €" on the page, the largest inside the 1.5 to 6.0 EUR/m³
  window, a value equal to the CVA the page prints skipped. The fixture reads
  2,38.
- CVA: the IEG pattern "CVA : Coût Vérité d'Assainissement : N €".
- FSE: the IEG pattern "fonds social de l'eau de N €".
- `yearly_fixed_fee`: `20 x CVD + 30 x CVA`, computed by `build_tariff`. The
  page gives the formula "(20 x CVD) + (30 x CVA)" but no amount.
- VAT: ex-VAT figures; `vat_rate` is the rate the page states ("TVA de
  6%", read by `stated_vat_rate`).

### CVA and FSE

Both are the SPGE flat-Wallonia figures, read off the page and checked by
`spge_components` in `providers/_walloon_simple.py`: the card is priced on
them as printed. A figure the page no longer prints fails the fetch:
`tests/test_walloon_small.py` rewrites "CVA" to "C.V.A." on this fixture
and expects "CVA is not printed on its card". So does one outside its
window (1 to 10 EUR/m³ for the CVA, 0,01 to 0,2 for the FSE).

### Year and dates

- The card is headed "A partir du 1er janvier 2026, le prix du m³ ... est
  établi comme suit" (`_HEADING_RE`: a day, then "comme suit" in the same
  sentence, or a colon with the CVD right under it), which gives the year and
  `valid_from`: a card headed "A partir du 1er avril 2027" runs from 1 April.
- On a page showing two cards each figure is read from under the heading whose
  day came last. A next CVD on a line of its own with its day beside it waits
  for that day (`read_card`). Two lists or two amounts that no day tells apart
  are refused.
- Without that heading, `detect_published_year` looks for a year anywhere
  on the page, and a page that states none is dated by the clock and
  labelled "(page states no year)".
- `valid_until` is 31 December, or 31 March of the current year for a card
  of the year before (`carry_prior_year_card`): a page still on last year's
  card in January stands until then and goes stale after.

## Failures

- Network errors, timeouts, HTTP 5xx, 429 and bot checks raise
  `TransientFetchError`; other HTTP errors and a redirect off the site or
  off https raise `ExtractorError` (`fetch_text` in `providers/_pdf.py`).
- `ExtractorError`: no CVD, no CVD inside the window, a CVA or FSE not
  printed or outside its window, two amounts for one figure that no day tells
  apart, VAT named at no rate that can be read or at two.

## Checks

- Live check: the default fetch, no CI skip, and part of the Walloon SPGE
  comparison (fails when the cards of one year disagree on the CVA or
  FSE).
- Drift check (weekly): "IEG" against `ieg_2026.html`.

## Quirks

- IEG uses the shared CWaPE residential structure through
  `_walloon_simple.py`, which builds the card; the tier math is applied in
  `pricing.py` (see [the pricing model](../pricing-model.md)).
- The page also states the 90 % CVD tranche ("de 5.001 à 50.000m³ : 90%
  CVD + CVA par m³"), which `pricing.py` applies to every Walloon card
  above 5 000 m³.

## See also

- [The provider framework](../provider-framework.md): the extractor
  protocol, the shared fetch helpers and their error classes.
- [The coordinator](../coordinator.md): what a failed fetch leaves on the
  entry (the last good snapshot, the stale-snapshot Repair, the card
  archive).
- [The pricing model](../pricing-model.md): how the card becomes a bill.
