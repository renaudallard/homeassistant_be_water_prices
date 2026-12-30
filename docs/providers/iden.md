# IDEN

Module: `custom_components/be_water_prices/providers/iden.py`, a thin
wrapper over the three-field card reader in
`custom_components/be_water_prices/providers/_webdev_card.py`, which
[CIESAC](ciesac.md) shares.
Tests: `tests/test_webdev_card.py`. Fixture:
`tests/fixtures/iden_2026.html`.

Intercommunale de Distribution d'Eau de Nandrin, Tinlot et environs: three
communes (Nandrin, Tinlot, Modave), small population.

## Where the tariff is

- The operator's own card:
  https://www.iden-eau.be/iden_web/fr/Tarification.awp (`SOURCE_URL`), a
  WebDev page.
- Three read-only form fields, each headed "Depuis le 1er janvier
  `<year>` :", labelled Distribution, Assainissement and Fonds Social de
  l'Eau. The rates are the `value` attributes of the `<input>` fields.
- Below the card an explanatory section ("Qu'entend-on par CVD et CVA ?")
  repeats every label with no value.
- Read from the operator rather than an aggregator: Callmepower carried
  3,555 where IDEN's page says 3,3552, a transposed digit that overstated
  an 80 m³ bill by 18 EUR a year. A drift check compares the parser with
  its own source, so a source that is itself wrong is invisible to it.
- There is no fallback source.

## Region and communes

- Wallonia. The resolver's ZDE-derived table (`_PER_POSTCODE` in
  `providers/_postcodes.py`) maps 4550 to `iden`, and 4557 (Tinlot) offers it
  as a choice.
- One card, no commune picker.

## How each figure is read

`_webdev_card.parse_card`:

- `_text_with_field_values` inlines each `<input>` value where the field
  stands, wrapped in `‹` and `›`, then flattens the page with
  BeautifulSoup. Without it `get_text()` drops the rates.
- The page wraps each initial in `<strong>`, so the text reads "C oût- V
  érité à la D istribution". The patterns anchor on the tail of the word
  that survives the split and require the value inside the next field,
  within 40 characters, so the explanatory section cannot supply it. Each
  pattern in `_FIELDS` also takes the "Depuis le ..." heading above its
  label:
  - `cvd_eur_per_m3`: "istribution ... ‹N,NNN" (3,3552 on the fixture).
  - CVA: "ssainissement ... ‹N,NNN" (2,7480).
  - FSE: "ocial de l'Eau ... ‹N,NNN" (0,0339).

  Each takes three to five decimals.
- `yearly_fixed_fee`: `20 x CVD + 30 x CVA`, computed by `build_tariff`,
  which also holds the CVD to the 1.5 to 6.0 EUR/m³ window.
- VAT: ex-VAT figures, billed at the law's rate. The tariff page never names
  VAT, which the live check knows (`PRINT_NO_VAT`); the site's invoice page
  (`Facture.awp`) gives 6 %. Once the tariff page names it ("TVA", initials
  set apart, "TTC"), the fetch fails, "TVA 6 %" included: its figures may then
  hold it, and the bill adds it.

### CVA and FSE

All three fields are required by the parser itself: a missing one raises
"could not locate IDEN's ..." before the SPGE check runs. The two SPGE
figures then go to `spge_components` in `providers/_walloon_simple.py`,
and the card is priced on them as printed; a figure outside its window (1
to 10 EUR/m³ for the CVA, 0,01 to 0,2 for the FSE) fails the fetch.

### Year and dates

- Each field has its own "Depuis le 1er janvier 2026 :" heading, and the
  newest of the three dates the card: `valid_from` is that day,
  `valid_until` 31 December of its year, or 31 March of the current year
  for a card of the year before. A December page whose CVA is already next
  year's is therefore next year's card. A heading that is no date, or one
  more than a year ahead, is refused.

## Failures

- Network errors, timeouts, HTTP 5xx, 429 and bot checks raise
  `TransientFetchError`; other HTTP errors and a redirect off the site or
  off https raise `ExtractorError`.
- `ExtractorError`: a missing CVD, CVA or FSE field, a heading with
  no date in it, a CVD outside the window, a CVA or FSE outside its window,
  a page that comes to name VAT.

## Checks

- Live check: the default fetch, no CI skip, and part of the Walloon SPGE
  comparison.
- Drift check (weekly): "IDEN" against `iden_2026.html`.

## Quirks

- `tests/test_webdev_card.py` pins that the rate comes from the field:
  blanking the `VALUE="3,3552` attribute raises rather than letting the
  explanatory section answer.

## See also

- [The provider framework](../provider-framework.md): the extractor
  protocol, the shared fetch helpers and their error classes.
- [The coordinator](../coordinator.md): what a failed fetch leaves on the
  entry (the last good snapshot, the stale-snapshot Repair, the card
  archive).
- [The pricing model](../pricing-model.md): how the card becomes a bill.
