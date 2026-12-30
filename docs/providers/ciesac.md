# CIESAC

Module: `custom_components/be_water_prices/providers/ciesac.py`, a thin
wrapper over the three-field card reader in
`custom_components/be_water_prices/providers/_webdev_card.py`, which
[IDEN](iden.md) shares.
Tests: `tests/test_webdev_card.py`. Fixture:
`tests/fixtures/ciesac_2026.html`.

Compagnie Intercommunale des Eaux de la Source les Avins (groupe Clavier):
Clavier, and parts of Durbuy (Bende, Jenneret), Ouffet (Warzée) and Tinlot
(Seny), a small population.

## Where the tariff is

- The operator's own card:
  https://www.ciesac.be/ciesac_web/fr/Tarification.awp (`SOURCE_URL`), a
  WebDev page.
- Three read-only form fields under their own headings: "Depuis le 1er
  avril 2026 : Coût-Vérité à la Distribution 3,5000 €/m³", then the CVA
  (2,7480) and the FSE (0,0340), both "Depuis le 1er janvier 2026".
- There is no fallback source. Callmepower, which stood in while the site
  was down for most of 2026, still prints a CVD of 2,9: 54 EUR a year short
  at 80 m³.

## Region and communes

- Wallonia. The resolver (`providers/_postcodes.py`) maps 4560 to
  `ciesac` and offers it as a choice for 4557 (Tinlot) and 4590 (Ouffet).
- One card, no commune picker.

## How each figure is read

See [IDEN](iden.md): the two pages have the same three fields, read by the
same `parse_card`.

- `cvd_eur_per_m3` 3,5; CVA 2,748; FSE 0,034, which CIESAC rounds up where
  the other operators print 0,0339.
- `yearly_fixed_fee`: `20 x CVD + 30 x CVA`, computed by `build_tariff`.
- VAT: ex-VAT figures, billed at the law's rate. The tariff page never names
  VAT, which the live check knows (`PRINT_NO_VAT`); the site's invoice page
  (`Facture.awp`) gives 6 %. Once the tariff page names it ("TVA", initials
  set apart, "TTC"), the fetch fails, "TVA 6 %" included: its figures may then
  hold it, and the bill adds it.

### Year and dates

- `valid_from` is the newest of the three headings' dates, 1 April 2026 on
  the fixture; `valid_until` is 31 December of that year, or 31 March of
  the current year for a card of the year before.

## Failures

The same as [IDEN](iden.md)'s.

## Checks

- Live check: the default fetch, no CI skip, and part of the Walloon SPGE
  comparison.
- Drift check (weekly): "CIESAC" against `ciesac_2026.html`.

## See also

- [The provider framework](../provider-framework.md): the extractor
  protocol, the shared fetch helpers and their error classes.
- [The coordinator](../coordinator.md): what a failed fetch leaves on the
  entry (the last good snapshot, the stale-snapshot Repair, the card
  archive).
- [The pricing model](../pricing-model.md): how the card becomes a bill.
