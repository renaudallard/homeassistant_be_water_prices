# CILE

Module: `custom_components/be_water_prices/providers/cile.py`, using
`build_tariff`, `in_force`, `near_today` and `spge_components` from
`custom_components/be_water_prices/providers/_walloon_simple.py`.
Tests: `tests/test_cile.py`, plus the CILE cases in
`tests/test_walloon_small.py`. Fixture: `tests/fixtures/cile_2026.html`.

Compagnie Intercommunale Liégeoise des Eaux: the Liège region, about
560 k inhabitants across 24 communes, the largest Walloon distributor
after SWDE.

## Where the tariff is

- One HTML page: https://www.cile.be/facturation/le-prix-de-leau
  (`SOURCE_URL`).
- A clean four-row table:

| Poste | Tarif au 1er janvier 2026 |
| --- | --- |
| C.V.A | 2,7480 €/m³ |
| C.V.D | 3,5552 €/m³ |
| Fonds social | 0,0339 €/m³ |
| TVA 6% | |

- There is no fallback source.

## Region and communes

- Wallonia. The resolver's ZDE-derived table (`_PER_POSTCODE` in
  `providers/_postcodes.py`) and the counted corrections over it map 49
  postcodes to `cile`, from 4000 to 4870. 4557 (Tinlot) and 4590 (Ouffet)
  are shared and put to the user.
- One card, no commune picker.

## How each figure is read

`parse_tariff` in the module, the same pattern as SWDE and inBW: the CVD
parsed live, the CVA and FSE read off the table.

- The table with a C.V.D row is the card; none raises.
- Year and column (`_card_in_force`): each value column is dated by its
  own heading, "Tarif au 1er janvier 2026", "Tarif du 1er janvier au 31
  décembre 2026" or a year alone, in whichever row above the first amount it
  stands (`_dated_columns`): a day in a cell of the figures or in a row below
  them, of the last update or of a change to come, heads no column. Where two
  cards are shown, in two columns or in
  two tables, the one whose day came last is read, or the first to come
  when none has; two tables for one day that differ are refused. With no
  date in a heading, a single value column is read and dated by its
  table's title or a "Tarifs YYYY" on the page, else by the clock and
  labelled "(page states no year)": the page's alerts are dated too. Two
  or more are refused, since "new | old" and "old | new" put last year's
  figure in the last cell half the time.
- Rows (`_row_amount`): the first cell contains "c.v.d", "c.v.a" or "fonds
  social"; the first euro amount in the chosen column is taken.
- `cvd_eur_per_m3`: the C.V.D row (3,5552 on the fixture). A missing row
  raises.
- `yearly_fixed_fee`: `20 x CVD + 30 x CVA`, computed by `build_tariff`,
  which also holds the CVD to the 1.5 to 6.0 EUR/m³ window.
- VAT: ex-VAT figures; `vat_rate` is the rate the page states, in the
  table's "TVA 6%" row and in its text ("TVA (6 % en Belgique)"), read by
  `stated_vat_rate`, which refuses two that differ. "T.V.A de 6%" further
  down is not read.

### CVA and FSE

The C.V.A and Fonds social rows are read off the table and checked by
`spge_components` in `providers/_walloon_simple.py`, with the label
"CILE": the card is priced on them as printed. A row that is gone fails
the fetch ("CVA is not printed on its card"), as does a figure outside
its window (1 to 10 EUR/m³ for the CVA, 0,01 to 0,2 for the FSE).

### Dates

- `valid_from` is the day the column's heading names, `valid_until` 31
  December.
- A page still on last year's card in January is dated last year and
  stands until 31 March (`carry_prior_year_card`); `tests/test_cile.py`
  pins it with the clock at 5 January 2027.

## Failures

- Network errors, timeouts, HTTP 5xx, 429 and bot checks raise
  `TransientFetchError`; other HTTP errors and a redirect off the site or
  off https raise `ExtractorError`.
- `ExtractorError`: no table, no C.V.D row, two different tables for one
  day, more than one column or table and none of them dated, a CVD outside
  the window, a C.V.A or Fonds social row gone or outside its window, VAT
  named at no rate that can be read or at two.

## Checks

- Live check: the default fetch, no CI skip, and part of the Walloon SPGE
  comparison.
- Drift check (weekly): "CILE" against `cile_2026.html`.

## Quirks

- CILE publishes further tranches above 50 000 m³; `pricing.py` does not
  model them (see [the pricing model](../pricing-model.md)).

## See also

- [The provider framework](../provider-framework.md): the extractor
  protocol, the shared fetch helpers and their error classes.
- [The coordinator](../coordinator.md): what a failed fetch leaves on the
  entry (the last good snapshot, the stale-snapshot Repair, the card
  archive).
- [The pricing model](../pricing-model.md): how the card becomes a bill.
