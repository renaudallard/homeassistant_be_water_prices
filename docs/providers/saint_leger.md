# Saint-Léger

Module: `custom_components/be_water_prices/providers/saint_leger.py`, using
`build_tariff` from `custom_components/be_water_prices/providers/_walloon_simple.py`
and the SWDE extractor in `custom_components/be_water_prices/providers/swde.py`.
Tests: `tests/test_saint_leger.py`. Fixtures:
`tests/fixtures/saint_leger_redevances_2026.html` and
`tests/fixtures/swde_2026.html`; the drift check prices the list on
`tests/fixtures/swde_2027.html`.

The commune of Saint-Léger runs its own water network, a régie communale:
"La commune est gestionnaire de son propre réseau d'eau". One commune,
postcode 6747, with Châtillon and Meix-le-Tige.

## Where the tariff is

- The council sets the tariff for each year in a decision, "R10
  Distribution d'eau - Application du tarif relatif à la fourniture de
  l'eau de distribution - Exercice `<year>`", put on the commune's list of
  redevances as a PDF:
  https://www.saint-leger.be/vivre-a-saint-leger/services-communaux/taxes-et-redevances/redevances
  (`SOURCE_URL` adds `?b_size=200`, since the list shows twenty entries a
  page and a new decision may land on the second).
- The PDF is a scan with no text. Nothing in Home Assistant reads pictures,
  so the CVD and VAT rate each decision sets are transcribed by hand in
  `_TRANSCRIBED`, keyed by exercise.
- The 2026 decision (council of 5 November 2025, point 9, article 3) sets
  the CVD at 1,7976 EUR and the VAT at 6 %. The CVD is the one the council
  asked for on 15 July 2015 and the minister approved on 1 October 2015.
- The decision prints neither CVA nor FSE: it names the SPGE's CVA and an
  FSE indexed each year (it quotes 0,0332 "au 1er février 2025"). Both are
  the same across Wallonia, so the card takes the ones on SWDE's card,
  read in the same fetch.
- Callmepower lists Saint-Léger with the right CVD but the 2025 CVA
  (2,615) and a garbled FSE, so it is not used.

## Region and communes

- Wallonia. The ZDE map gives "SAINT-LEGER" as the distributor of every
  point of the 6747 polygon, so `_PER_POSTCODE` maps 6747 to `saint_leger`
  and `scripts/refresh_postcodes.py` maps the distributor name.
- One card, no commune picker.

## How the card is built

- `listed_exercises` reads the list's link texts, accents folded, for
  "fourniture de l'eau de distribution - exercice `<year>`" and returns
  the exercises found, every year of an "exercices `<year>` à `<year>`", each
  with whether its decision is listed as amended ("- Modifié").
- `card` takes those and SWDE's card. The card's year is SWDE's, which is
  the clock's. The CVD is the one of the newest decision for that year or
  the year before:
  - The decision for a year has gone on the list in February (the 2026
    one was uploaded on 2 February 2026), so through January the previous
    year's CVD is served with the new year's CVA and FSE, and the label
    says "exercice `<year>` pas encore publié".
- `yearly_fixed_fee`: `20 x CVD + 30 x CVA`, computed by `build_tariff`,
  which also holds the CVD to the 1.5 to 6.0 EUR/m³ window.
- VAT: ex-VAT figures, billed at the law's rate. The transcribed one goes to
  the live check (`printed_vat_rates`).
- `valid_from` is 1 January and `valid_until` 31 December of the card's
  year.

## Failures

- Network errors, timeouts, HTTP 5xx, 429 and bot checks raise
  `TransientFetchError`, on the list or on SWDE's page; other HTTP errors
  and a redirect off the site or off https raise `ExtractorError`. Any
  SWDE failure fails this card too.
- `ExtractorError`:
  - the list shows no decision;
  - it shows none for the card's year or the year before;
  - the newest decision on it, or the one in force, has not been
    transcribed, or only as it was before being amended. A new decision fails the fetch as soon as it is listed,
    usually while the held card is still in its year, so a release with
    its transcription can follow before the card goes stale.

## Checks

- Live check: the default fetch, no CI skip, and part of the Walloon SPGE
  comparison, where it always agrees with SWDE.
- Drift check (weekly): "Saint-Léger" against the list fixture, priced on
  the SWDE fixture. A new decision on the live list fails the live side.

## Adding a new decision

1. Download the PDF from the list and read article 3 (the CVD and the VAT).
2. Add the exercise to `_TRANSCRIBED` with a comment quoting the article,
   and `amended=True` for an amended one.
3. Re-capture `saint_leger_redevances_2026.html` under the new year's name
   when the old decision leaves the list.

## See also

- [SWDE](swde.md): where the CVA and FSE come from.
- [The provider framework](../provider-framework.md): the extractor
  protocol, the shared fetch helpers and their error classes.
- [The coordinator](../coordinator.md): what a failed fetch leaves on the
  entry (the last good snapshot, the stale-snapshot Repair, the card
  archive).
- [The pricing model](../pricing-model.md): how the card becomes a bill.
