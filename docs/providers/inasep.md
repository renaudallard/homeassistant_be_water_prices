# INASEP

Module: `custom_components/be_water_prices/providers/inasep.py`, using
`build_tariff`, `read_card` and `spge_components` from
`custom_components/be_water_prices/providers/_walloon_simple.py`.
Tests: `tests/test_inasep.py`. Fixture: `tests/fixtures/inasep_2026.html`.

Intercommunale Namuroise de Services Publics: Namur sud, 10 communes,
about 38 k subscribers (38 600 abonnés, 80 to 100 k people per the module
docstring).

## Where the tariff is

- The "Prix de l'eau et évolution" page:
  https://www.inasep.be/prix-de-leau-et-evolution (`SOURCE_URL`).
- The three components sit under a "Tarifs YYYY" heading:

  ```
  Tarifs 2026
  Coût-Vérité Distribution (CVD) = 3,6734 €/m³ depuis le 27 avril 2026
  Coût-Vérité Assainissement (CVA) = 2,748 €/m³ depuis le 1er janvier 2026
  Fonds social de l'Eau = 0,0339 €/m³ depuis le 1er janvier 2026
  ```

- There is no fallback source.

## Region and communes

- Wallonia. The resolver's ZDE-derived table (`_PER_POSTCODE` in
  `providers/_postcodes.py`) and the counted corrections over it map 13
  postcodes to `inasep`: 5540, 5543, 5544, 5563, 5564, 5572, 5573, 5574,
  5576, 5600, 5620, 5621 and 5651. 5070, 5542, 5560, 5570, 5630, 5650, 5660
  and 5670 are shared and put to the user.
- One card, no commune picker.

## How each figure is read

`parse_tariff` in the module, on the page's flat text with script and
style tags dropped.

- `cvd_eur_per_m3`: the figure under "Distribution (CVD) = N,NNNN €", so the
  other euro amounts on the page (yearly impact figures, per-glass examples)
  cannot win. The fixture reads 3,6734.
- CVA and FSE: "assainissement (CVA) = N €" and "fonds social de l'eau = N €",
  handed to `spge_components`.
- The three are read by `read_card`, each by the day beside it ("3,6734 €/m³
  depuis le 27 avril 2026"). Where the page also shows the next one, on the
  same line, on a line of its own or in a card of its own, the one whose day
  came last is taken, whatever that card is headed with. A dearer one on the
  card with no day the parser can read is refused.
- `valid_from`: the newer of the CVD's day and the CVA's, or 1 January for days
  in earlier years. A figure already dated next year makes the card next
  year's, whatever the heading and the other lines still say.
- Year: that day's, or the "Tarifs 2026" heading's (`TARIFS_RE`) when that is
  later: the SPGE lines can still carry last year's date under a new heading.
  A page that states none is dated by the clock, which the label then says.
- `yearly_fixed_fee`: `20 x CVD + 30 x CVA`, computed by `build_tariff`,
  which also holds the CVD to the 1.5 to 6.0 EUR/m³ window.
- VAT: ex-VAT figures; `vat_rate` is the rate the page states ("TVA : 6 %",
  read by `stated_vat_rate`).

### CVA and FSE

`spge_components` in `providers/_walloon_simple.py` checks them: the card
is priced on them as printed, and a figure the page does not print, or
one outside its window (1 to 10 EUR/m³ for the CVA, 0,01 to 0,2 for the
FSE), fails the fetch.

### Dates

- The 2026 card runs from 27 April 2026 to 31 December 2026.
- In January the card is still dated by the page, so a page on last year's
  card stands until 31 March (`carry_prior_year_card`) and then goes stale.

## Failures

- Network errors, timeouts, HTTP 5xx, 429 and bot checks raise
  `TransientFetchError`; other HTTP errors and a redirect off the site or
  off https raise `ExtractorError`.
- `ExtractorError`: no CVD heading, a CVD outside the window, a CVA or FSE
  not printed or outside its window, two amounts for one figure that no day
  tells apart, VAT named at no rate that can be read or at two.

## Checks

- Live check: the default fetch, no CI skip, and part of the Walloon SPGE
  comparison.
- Drift check (weekly): "INASEP" against `inasep_2026.html`.

## Quirks

- INASEP revises its CVD in the middle of the year. The previous rate is
  not published, so the year-to-date cost still bills the whole year's
  volume at the current one; only `valid_from` says when it started.
- Every optional piece of whitespace in the shared patterns is tied to its
  literal. An earlier `\s*(?:er)?\s+` shape backtracked quadratically on a
  page padded with spaces; `tests/test_inasep.py` pins the linear version with
  a 50 000-space run.

## See also

- [The provider framework](../provider-framework.md): the extractor
  protocol, the shared fetch helpers and their error classes.
- [The coordinator](../coordinator.md): what a failed fetch leaves on the
  entry (the last good snapshot, the stale-snapshot Repair, the card
  archive).
- [The pricing model](../pricing-model.md): how the card becomes a bill.
