<p align="center">
  <img src="logo.svg" alt="BE water - integrale waterprijs" width="640"/>
</p>

<p align="center">
  <a href="https://github.com/renaudallard/homeassistant_be_water_prices/releases/latest">
    <img src="https://img.shields.io/github/v/release/renaudallard/homeassistant_be_water_prices?label=version&style=flat-square&sort=semver" alt="Latest release"/>
  </a>
  <a href="https://github.com/renaudallard/homeassistant_be_water_prices/actions/workflows/validate.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/renaudallard/homeassistant_be_water_prices/validate.yml?style=flat-square&label=hacs%20%2F%20hassfest" alt="Validate"/>
  </a>
  <a href="https://github.com/renaudallard/homeassistant_be_water_prices/actions/workflows/test.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/renaudallard/homeassistant_be_water_prices/test.yml?style=flat-square&label=tests" alt="Tests"/>
  </a>
  <a href="https://www.home-assistant.io/">
    <img src="https://img.shields.io/badge/Home%20Assistant-2026.2.3%2B-41BDF5?logo=home-assistant&logoColor=white&style=flat-square" alt="Home Assistant"/>
  </a>
  <a href="https://hacs.xyz">
    <img src="https://img.shields.io/badge/HACS-Default-41BDF5.svg?style=flat-square" alt="HACS"/>
  </a>
  <a href="./LICENSE">
    <img src="https://img.shields.io/github/license/renaudallard/homeassistant_be_water_prices?style=flat-square" alt="License"/>
  </a>
  <a href="https://www.paypal.me/RenaudAllard">
    <img src="https://img.shields.io/badge/PayPal-Donate-blue.svg?logo=paypal&style=flat-square" alt="PayPal"/>
  </a>
</p>

---

Home Assistant integration that exposes the **total annual water bill**
for Belgian drinking-water customers, taking into account every component
(drinkwater + saneringsbijdragen + redevance + VAT) and the regional bill
structure of each operator: Brussels linear, Flemish *integrale
waterprijs* (basis/comfort blocks), and Walloon CWaPE tiers.

Tariffs are fetched **live** from each utility's own published page or
PDF. AIEC publishes its card only as a picture: the project's card archive
reads it with Tesseract in CI and keeps the text, and an installation
serves that reading only once its own check has found the one tariff
every derived figure on the card agrees with; a hand transcription of the
card stands before it. Saint-Léger's council publishes its yearly tariff
decision only as a scan: its CVD is transcribed in the module, a decision
not yet transcribed fails the fetch, and the CVA and FSE, which the
decision does not print, are those of SWDE's card. The figures that are uniform by decree are read off
each card too, the Flemish vastrecht and korting and the flat-Wallonia
SPGE CVA and FSE, and the daily live check
holds the cards of each region to each other on them. A Flemish card and
VIVAQUA's give their VAT rate too. A Walloon card is billed at the rate the
law sets on water, which the project's daily job reads from the European
Commission's VAT database and keeps by month in its card archive: a page can
print a fee's rate beside water's, and CIESAC's and IDEN's print none. While
that cannot be read, the last rate read stands, across restarts, or the
release's 6 % before any was. The
live check holds the rate each card gives to the law's. Add a utility by
writing one Python module that knows where to find that utility's
publication and how to parse it.

> Targets Home Assistant **2026.2.3 or newer** -- the version the test
> matrix installs, so the floor is one CI proves rather than one nobody
> has run. CI runs the suite on a recent release beside it, since that is
> what most installs run.

## Highlights

- **Live tariff publications** — prices come straight from each utility's HTML page or PDF tariefplan; no EUR values live in this repo, bar the hand transcriptions of AIEC's card picture and Saint-Léger's scanned decision.
- **Whole-bill view** — drinkwater + sanering + redevance + VAT all add up to a single EUR/year sensor that mirrors what you actually pay.
- **Flemish integrale waterprijs** — VMM block structure (basis up to `30 + 30·persons` m³, comfort = 2× basis above), per-resident vastrecht korting, and the 80 % social-tariff reduction.
- **Walloon CWaPE tiers** — first 30 m³ at `0.5·CVD + FSE` (CVA exempt on the residential first block), 31 to 5 000 m³ at full `CVD + CVA + FSE`, above 5 000 m³ at `0.9·CVD + CVA + FSE`, plus the regulator-defined `20·CVD + 30·CVA` redevance. Verified to the cent against inBW's published facture and AIEC's own worked table.
- **Brussels linear** — VIVAQUA's single-rate domestic tariff plus the annual fixed fee, less the Region's yearly intervention sociale for a household with BIM status.
- **Postcode auto-resolution** — enter your postcode and the right utility is picked automatically. Fall through to a manual picker for the long tail.
- **Projected annual cost** — every entry has a `projected_annual_cost` sensor wired to your configured consumption (and household size + social opt-in for Flemish and Brussels customers).
- **Year-to-date cost** — auto-detects your water meter from HA's Energy dashboard (Settings → Dashboards → Energy → Water consumption) and surfaces a `current_year_cost` sensor that reports your running bill since 1 January, computed from the recorder. Annual fees are pro-rated to the elapsed fraction of the year so the figure grows day by day instead of jumping to the full annual on Jan 1; the volumetric branch reuses the same regional bill math as the projected-cost sensor. The OptionsFlow exposes an explicit-override field for users who want to point at a different sensor than the Energy dashboard's choice. Only one meter is billed: if the dashboard lists several water sources the first is used, a warning says how many are being ignored, and the override field is how you pick.
- **Rolling year and year-end projection** — what your meter recorded over the last 365 days and what a year like that costs at today's tariff, and where this year's consumption and bill will stand on 31 December, the rest of the year taken from your meter's same days last year.
- **Translated UI** — English, Dutch, French and German.
- **Projection kept honest** — once your meter has measured a whole calendar year, a Repair offers that real figure in place of the consumption you typed at setup, with both numbers shown. It never overwrites the setting on its own, and a year holding a bucket that claims more than the days behind it could hold is not offered at all: that is a re-based or reset counter rather than water, and it would otherwise be proposed as your yearly consumption. The days behind it count because a meter that was away comes back with the whole absence in one bucket, and a year that really did have an outage is still a year worth offering.
- **Postcode kept honest** — v2 entries store the postcode you typed, and the resolver is re-run on every refresh. If a later release corrects the operator your postcode resolves to, a Repair says so and names both operators rather than the correction only reaching new installs. It does not switch for you: changing operator also clears the commune, and a move to another region the household settings, so that stays a Reconfigure you drive. An operator you picked by hand against your postcode (Reconfigure > Pick the utility directly) is not questioned: the resolver's answer at that moment is kept with the entry, and the Repair only appears if a later release changes it. An operator picked by hand on an older release, before that answer was kept, has none, so the integration cannot tell it from a correction and the Repair appears; picking the same operator again under Reconfigure > Pick the utility directly records the answer and clears it, as the Repair says.
- **Self-healing** — last-known prices keep serving on outage; `snapshot_age_hours`, `snapshot_stale` and `last_error` are surfaced as attributes, and a stale snapshot (>35 days or past the published `valid_until`) raises a Repair issue you'll see under **Settings → Repairs**. The card carries a **Retry** button that triggers an immediate refresh, and auto-clears on the next successful, fresh fetch. When a utility has not published its new card by 1 January, last year's card is served until 31 March before the snapshot counts as stale. The year turns on the Belgian calendar, whatever timezone the host's clock runs in. A restart while the utility is down loads the entry on the last card it fetched, which is kept on disk, or, when it has none, on the last card the project's daily archive captured (see [the card archive](./docs/ci-and-testing.md#the-card-archive)), instead of retrying setup until the utility is back, and an outage that drags on past the staleness window, or a failing refresh on last year's card, picks up whatever the archive has captured since; a box in the options switches that off.
- **Price-history backfill** — on the first setup of each entry, a flat-line of hourly long-term-statistics rows is imported from 1 January of the current year up to the last hour Home Assistant's recorder has compiled, so the History dashboard and Energy dashboard tariff overlays show a price line going back further than the install moment. It runs again by itself when anything the line is drawn from moves: the calendar year, the operator, the year of the card the rates came off, or the commune, since the gemeentelijke saneringsbijdrage is a commune's own number. A price sensor you disabled or keep out of the recorder gets no line. Re-run on demand via the `be_water_prices.backfill_prices` service (start date and clear-first toggle).
- **Year-to-date history backfill** — `current_year_cost` and `year_to_date_consumption` would otherwise only have statistics from the install, so a monthly statistics graph of them showed nothing before it. Once the year publishes a figure, their hourly rows are written from 1 January out of the meter's own statistics: each day's water as the year's reading admits it, spread over the hours the meter climbed in, scaled to end on the figure the sensor itself showed at the last hour written, and priced as the running bill is: on the card in force, which in December can still be the closing year's while the operator already shows next year's, and with each day's share of the fees. The rows go in the unit each sensor's statistics are kept in, whichever one the sensor is shown in, and the statistics the sensor compiled itself carry on from them. A new sensor's year waits until it has compiled some, and is asked for again at most once an hour; a sensor the recorder does not record never compiles any, so its year is left out. It is done once a year, and only while their statistics hold no row for 1 January's first hour and their cycle opened on 1 January, so a year the sensors have recorded since then, or one restarted on a meter swap, is left as it is.
- **Daily live check** — a cron-driven workflow probes every utility, along with the commune list of each one that has a commune selector, and opens a GitHub issue if any extractor breaks (page restyled, wrong year, card expired, commune list empty or too short, etc.), or if the Flemish cards disagree on the vastrecht or korting they print, the Walloon cards on the CVA or FSE, or if a card gives another VAT rate than the law sets on water.
- **Weekly fixture drift check** — a second cron parses each utility's live publication and diffs the result against the parser's output on the committed test fixture; if any tariff field drifted by more than the threshold (rates `> 0.001` €/m³, fees `> 0.01` €/year), an issue is opened with the field-by-field deltas so the fixture can be re-captured. A figure every card of a region shares moves on all of them at once, so it shows as drift on each; a card that misread it while the others did not is the live check's to catch, which fails when the cards of one year disagree. Each Walloon card is priced on the CVA and FSE its own page prints, so the Walloon entries keep serving on 1 January without a release ([pricing model](./docs/pricing-model.md#wallonia-the-cwape-tiers)).

## Supported utilities

| Utility | Region | Coverage | Source |
| --- | --- | --- | --- |
| **AGSO Knokke-Heist** | Flanders (1 commune) | ~33 k | [`providers/agso_knokke.py`](./custom_components/be_water_prices/providers/agso_knokke.py), [notes](./docs/providers/agso_knokke.md): year tables on agsoknokke-heist.be, the one in force picked by its dated heading; the three legs are checked against the printed integrale waterprijs |
| **AIEC** | Wallonia (Condroz) | small | [`providers/aiec.py`](./custom_components/be_water_prices/providers/aiec.py), [notes](./docs/providers/aiec.md): the card is only a picture on eauxducondroz.be, read by the card archive with Tesseract and checked against its own arithmetic before it is served; a transcription in the module wins; a picture nobody has read fails the fetch, so the card before it stands |
| **AIEM** | Wallonia (Molignée) | ~12 k connections (~25 k people) | [`providers/aiem.py`](./custom_components/be_water_prices/providers/aiem.py), [notes](./docs/providers/aiem.md): the CVD read from "Valeur actuelle du CVD" on aiem.be, skipping the worked examples around it |
| **Aquaduin** | Flanders (Westkust) | 6 communes (~80 k year-round) | [`providers/aquaduin.py`](./custom_components/be_water_prices/providers/aquaduin.py), [notes](./docs/providers/aquaduin.md): numeric PDF linked from the yearly tarieven page; one integrated basistarief, and the year the card states must match the link's |
| **CIESAC** | Wallonia (Clavier / Durbuy / Ouffet / Tinlot) | 4 communes | [`providers/ciesac.py`](./custom_components/be_water_prices/providers/ciesac.py), [notes](./docs/providers/ciesac.md): the operator's own three-field card on ciesac.be, dated by the newest of its three headings |
| **CILE** | Wallonia (Liège region) | 24 communes (~560 k) | [`providers/cile.py`](./custom_components/be_water_prices/providers/cile.py), [notes](./docs/providers/cile.md): four-row table on cile.be, its value column picked by the day its heading names |
| **De Watergroep** | Flanders | 167 communes (~3.3 M, ~49.5 % share) | [`providers/de_watergroep.py`](./custom_components/be_water_prices/providers/de_watergroep.py), [notes](./docs/providers/de_watergroep.md): cookie-driven per-commune endpoint, Halle by default; the full integrale waterprijs, and a missing saneringsbijdrage is never billed as zero |
| **Farys** (TMVW) | Flanders (Oost-Vl. + parts of West-Vl. & Vl-Br.) | 85 communes (~1.5 M, ~22 % share) | [`providers/farys.py`](./custom_components/be_water_prices/providers/farys.py), [notes](./docs/providers/farys.md): Drupal AJAX answer per commune, Gent-centrum by default; a communal tussenkomst is netted and the legs are checked against the printed integrale waterprijs |
| **IDEN** | Wallonia (Nandrin / Tinlot / Modave) | 3 communes | [`providers/iden.py`](./custom_components/be_water_prices/providers/iden.py), [notes](./docs/providers/iden.md): the operator's own three-field card on iden-eau.be |
| **IEG** | Wallonia (Mouscron) | ~50 k | [`providers/ieg.py`](./custom_components/be_water_prices/providers/ieg.py), [notes](./docs/providers/ieg.md): the operator's own prose page on ieg.be, read by the shared Walloon parser |
| **INASEP** | Wallonia (Namur sud) | 10 communes (~38 k subscribers) | [`providers/inasep.py`](./custom_components/be_water_prices/providers/inasep.py), [notes](./docs/providers/inasep.md): the CVD heading of the "Prix de l'eau et évolution" page, dated from the day the page says the CVD applies |
| **inBW** | Wallonia (Brabant Wallon) | 27 communes | [`providers/inbw.py`](./custom_components/be_water_prices/providers/inbw.py), [notes](./docs/providers/inbw.md): per-tier facture table on eau.inbw.be with internal cross-checks; TLS is verified with GoDaddy's intermediates, shipped in `certs/` since the server did not send them until December 2026 |
| **Pidpa** | Flanders | Antwerp province (~1.2 M) | [`providers/pidpa.py`](./custom_components/be_water_prices/providers/pidpa.py), [notes](./docs/providers/pidpa.md): per-commune page, Geel by default, three communes pre-selected by postcode; the 2024 projection PDF is no longer served |
| **Saint-Léger** | Wallonia (6747 Saint-Léger) | 1 commune, the commune's own water service | [`providers/saint_leger.py`](./custom_components/be_water_prices/providers/saint_leger.py), [notes](./docs/providers/saint_leger.md): the council's yearly tariff decision is a scan, so its CVD is transcribed in the module and a decision not yet transcribed is refused; the CVA and FSE, which it does not print, come from SWDE's card |
| **SWDE** | Wallonia | ~200 communes (~2.4 M, dominant Walloon distributor) | [`providers/swde.py`](./custom_components/be_water_prices/providers/swde.py), [notes](./docs/providers/swde.md): the `<h3>` sections of swde.be's French page, or of its English one in December, when the French one may already print next year's rates; neither states a year, so the card is dated by the clock |
| **VIVAQUA** | Brussels | All 19 communes (~1.2 M) | [`providers/vivaqua.py`](./custom_components/be_water_prices/providers/vivaqua.py), [notes](./docs/providers/vivaqua.md): the current year's linear-rate table on vivaqua.be, its VAT-inclusive figures divided by 1.06, and the intervention sociale page |
| **Water-link** | Flanders (all of Antwerp city + Hove, Mortsel, Edegem, Beveren-Kruibeke-Zwijndrecht) | ~200 k | [`providers/water_link.py`](./custom_components/be_water_prices/providers/water_link.py), [notes](./docs/providers/water_link.md): household PDF linked from the Antwerpen page, Antwerpen by default, four postcodes pre-selected; GitHub's runners cannot reach it |

**Still deferred:**

- **The other ~30 régies communales** (Chimay, Theux, Libramont, …) — no central publication channel; deferred indefinitely on dev-hours / customer ratio.

Adding another utility is a self-contained PR: a new module under
[`custom_components/be_water_prices/providers/`](./custom_components/be_water_prices/providers/),
its registration, its postcodes and a fixture-based unit test, as
[`docs/provider-framework.md`](./docs/provider-framework.md#adding-a-utility)
lists step by step. SWDE is the cleanest reference for a single-page HTML
utility; Aquaduin is the reference for a PDF-based one.
To ask for one instead, open a
[utility request](https://github.com/renaudallard/homeassistant_be_water_prices/issues/new?template=utility_request.yml)
with the link to its tariff page.

### Postcode auto-resolution

The config flow's first step accepts a postcode and resolves it to the
dominant operator for that area:

| Postcode range | Region | Default utility |
| --- | --- | --- |
| 1000-1299 | Brussels-Capital | VIVAQUA |
| 1500-1999 (17 Farys-served postcodes) | Halle-Vilvoorde (Beersel, Asse, Zaventem, Machelen, Drogenbos, etc.) | Farys |
| 1500-1999, 3000-3999 (rest) | Vlaams-Brabant + Halle-Vilvoorde + Limburg | De Watergroep |
| 1733, 1931, 1934, 1935, 9451 | secondary postcodes of a commune the other operator serves (Asse, Machelen, Zaventem, Haaltert) | the operator whose dropdown names that commune, since neither names the postcode itself |
| 2000-2070 | Antwerp city core | Water-link |
| 2099, 2100, 2140, 2150, 2170, 2180, 2600, 2610, 2660 | the city of Antwerp's other districts (Deurne, Borgerhout, Borsbeek, Merksem, Ekeren, Berchem, Wilrijk, Hoboken) | Water-link |
| 2540, 2640, 2650 | Hove, Mortsel, Edegem: ring communes with a billing row of their own on Water-link's card | Water-link |
| 2100-2999 (rest) | rest of Antwerp province | Pidpa *(Water-link is also active in Ranst 2520, Hemiksem 2620 and Schoten 2900 but bills none of them, and Pidpa lists all three, so those stay Pidpa)* |
| 1300-1499, 4000-7999 | Brabant Wallon + Wallonia | per-postcode table from the **Géoportail Wallonie ZDE** (541 postcodes mapped to SWDE / CILE / inBW / INASEP / AIEC / AIEM / CIESAC / IDEN / IEG / Saint-Léger), corrected where the region's address register shows another operator serves the postcode (Trooz 4870 is CILE, Hastière 5540 INASEP, Ghlin 7011 SWDE; postcodes served by régies communales we don't ship return *unresolved* and drop into the manual picker rather than mis-defaulting to SWDE) |
| 1440, 4557, 4590, 5070, 5360, 5370, 5542, 5560, 5570, 5590, 5630, 5650, 5660, 5670, 6210 | Walloon postcodes where a second supported operator has at least a tenth of the addresses (e.g. Ciney 5590, half AIEC and half SWDE) | **Multi-choice**, as for the Flemish ones below |
| 1360, 4950, 7331 | Perwez, Waimes, Baudour: shared with a régie communale that has no extractor | manual picker |
| 8300, 8301 | Knokke-Heist | AGSO Knokke-Heist |
| 8620, 8630, 8660, 8670, 8690, 8691 | Westkust (Aquaduin communes) | Aquaduin |
| 8000-9999 (122 DWG-served postcodes) | Kortrijk, Harelbeke, Roeselare, Waregem, Ieper, Sint-Niklaas outer parishes, Eeklo, Maldegem, etc. | De Watergroep |
| 1770, 8020, 8400, 8490, 8755, 9080, 9550, 9570 | Postcodes genuinely split at street level (e.g. 8400 Stene/Mariakerke, 9080 Zaffelare/Lochristi) | **Multi-choice**: the config flow asks the user to pick between the candidate operators |
| 8000-9999 (rest) | West-Vl. + Oost-Vl. (mostly Farys) | Farys |

Postcodes outside these mappings drop into the manual utility picker.
The Wallonia per-postcode table and the DWG carve-out are generated by
[`scripts/refresh_postcodes.py`](./scripts/refresh_postcodes.py)
(Wallonia from the [ZDE GeoPackage](https://geoportail.wallonie.be/catalogue/d08e993e-bb1d-4322-a044-2aa7bfc03247.html)
under CC BY 4.0; DWG carve-out from DWG's and Farys's commune
dropdowns); re-run it annually since the underlying data shifts when
intercommunales merge or distributors update ZDEOnMap. It aborts rather
than print a Walloon map or a carve-out that came back thin, so a walk
cut short by an outage or an interstitial page is never pasted in.

### How often the integration polls

Water tariffs are annual. The coordinator ticks **once a day**; that is
enough to catch the 1 January re-pricing within hours, and the rest of
the year is mostly a "did the page change shape" canary. There is no
spot-style hourly fetch, no separate probe path, and no shared cache
across entries: an entry's unique id is its utility, so a single HA
instance has at most one entry per utility. This daily cadence governs only the
network fetch; the meter-derived running-cost and YTD-consumption
sensors update live from your local water meter, or hourly from the
recorder for a meter there is no live register to follow (see
[Refresh cadence](#refresh-cadence)).

## What the integration computes

For every entry, the projected annual bill in EUR/year (VAT-incl) plus
the per-m³ rates that feed it. Each branch matches the actual structure
of the corresponding regional bill:

```
Brussels  : max(0, (consumption × (linear + sanering) + redevance) × (1 + VAT)
                   - intervention)
Flanders  : (min(consumption, basis_volume) × (basis + sanering)
             + max(0, consumption - basis_volume) × (comfort + 2·sanering)
             + max(0, vastrecht - min(persons, 5)·korting)) × (1 + VAT)
Wallonia  : (min(consumption, 30) × (0.5·CVD + FSE)
             + max(0, min(consumption, 5000) - 30) × (CVD + CVA + FSE)
             + max(0, consumption - 5000) × (0.9·CVD + CVA + FSE)
             + 20·CVD + 30·CVA) × (1 + VAT)
```

with `basis_volume = 30 + 30·persons` for Flanders, and in Brussels
`intervention = first + (persons - 1) · extra` for a household with BIM
status, 0 otherwise (see [Social tariffs](#social-tariffs)). The math lives in
[`pricing.compute_annual_cost`](./custom_components/be_water_prices/pricing.py)
as a pure function so it stays unit-testable without a Home Assistant
install.

The all-in basis rate sensor reports the first-block tariff per m³
(basis or linear plus sanering, VAT-incl) so a dashboard can surface
what a cubic metre costs at a glance. It is the published rate. The
social tariff, the Brussels intervention sociale and the vastrecht
korting enter the four cost sensors (`projected_annual_cost`, `current_year_cost`,
`rolling_year_cost` and `projected_year_end_cost`); `yearly_fixed_fee_charged`
takes the korting and the Flemish social tariff.

### Social tariffs

Each region has its own help for households who struggle with the water
bill, and only two of them follow a rule the integration can price.

- **Flanders: the sociaal tarief.** A household entitled to it, on the
  VMM's criteria, pays a fifth of the whole bill. Tick **Social tariff**
  in the options.
- **Brussels: the intervention sociale.** The Region pays a household
  whose member had BIM status (bénéficiaire de l'intervention majorée)
  at their mutual insurer on 1 January a yearly sum: 58,70 EUR for the
  first person and 53,36 EUR for each further one in 2026, indexed every
  year. VIVAQUA pays it into the household's bank account, so it does
  not appear on the water bill, but the integration takes it off the
  cost sensors, as it is money the household gets back for its water.
  Tick **Social tariff** in the options and set the registered residents
  to the household's size. Both figures are read each day off
  [VIVAQUA's page](https://www.vivaqua.be/fr/intervention-sociale/). The
  year to date takes it pro rata, like the fixed charge, and no cost
  sensor goes below 0 for it. A card saved by an earlier release has no
  such figures, so a refresh that has to fall back on one leaves the
  cost sensors unknown until the next fetch, rather than billing without
  the intervention. On a day the page cannot be read the tariff is still
  served, with the amounts of this year's last good read, or without any
  when there is none, so every other Brussels household keeps current
  rates, and the daily live check reports the page.
- **Wallonia: none.** The Fonds social de l'eau is help the commune's
  CPAS grants case by case to a household that cannot pay, up to 649 EUR
  per request in 2026. It is not a tariff and nothing predicts it, so it
  is not modelled. Every Walloon bill pays into it, the FSE per m³, and
  that is priced.

## Sensors

All sensors share one device per config entry, named after the
utility (`VIVAQUA`, `De Watergroep`, ...). Home Assistant builds the
entity id from the device name plus the sensor name, in the language
Home Assistant was set to when the entity was created. On an English
install the projected cost lands on
`sensor.vivaqua_projected_annual_cost` for a VIVAQUA entry and
`sensor.de_watergroep_projected_annual_cost` for a De Watergroep one.
A Dutch, French or German install gets translated ids instead, such as
`sensor.vivaqua_geschatte_jaarkost`, `sensor.vivaqua_cout_annuel_projete`
or `sensor.vivaqua_geschatzte_jahreskosten` for the same sensor, and
switching the language later does not rename entities that already
exist. The tables below list the suffix on an English install; the real
id of each entity is under Settings > Devices & services > Entities.
Rename the device and the prefix follows.

Up to thirteen sensors per entry: `comfort_rate` only appears for
Flemish utilities; `current_year_cost`, `year_to_date_consumption` and
the four rolling and projected year sensors are always created and
report `unknown` until a water meter is wired up (explicit override in
the OptionsFlow, or auto-discovered from the Energy dashboard). The next coordinator tick after the meter shows
up fills in the values without an HA restart. Re-pointing the Energy
dashboard at a different water meter is picked up the same way: the
following tick re-anchors on the new meter and live tracking moves
with it, again without a restart.

| Entity id suffix (English install) | Description |
| --- | --- |
| `yearly_fixed_fee` | Vastrecht / redevance in EUR/year, ex-VAT, **as the card prints it** — before the per-resident korting and before VAT, which is how the operators publish it too. What a Flemish household is actually charged is `max(0, fee − min(persons, 5) × korting)`: € 80,00 ex-VAT at the default one resident against the € 100,00 shown here, and € 0,00 from five residents up. Parsed from the publication for VIVAQUA and the Flemish operators (the vastrecht of the three legs added up, 100 EUR on every 2026 card); Walloon entries use the regulator's formula `20·CVD + 30·CVA`, where the CVD and the CVA, the flat SPGE figure, are both read off the page. The fee your household pays, korting, VAT and the Flemish social tariff included, is `yearly_fixed_fee_charged` below. |
| `basis_rate` | First-block (Flanders) or single-rate (Brussels) or CVD (Wallonia) in EUR/m³, ex-VAT. |
| `comfort_rate` | Flanders block 2 in EUR/m³, ex-VAT. Not created for Brussels or Wallonia entries (the concept is Flemish-only). |
| `sewerage_rate` | Sum of every sewerage / CVA / FSE component carried by the tariff in EUR/m³, ex-VAT. |
| `all_in_basis_rate` | The first-block tariff per m³, VAT-incl: `(basis + sanering) × (1 + VAT)`, before any social-tariff reduction. For Wallonia this is the **above-30 m³** headline; the first 30 m³ pays only `0.5·CVD + FSE` (use the projected-cost sensor for the actual bill). |

Between 1 January and the day your operator publishes the new card, all
four cost sensors run at **last year's rates**, and `snapshot_stale` stays
`false` because the card is deliberately held valid until 31 March (see
the grace window above). The `valid_from` attribute is what tells you
which year is on screen. Once the new card lands the whole year to date
is re-billed at it, which is correct: Belgian tariffs apply from
1 January whatever day they are published. On the 2025 to 2026 Pidpa step, the running bill is corrected by about
€ 4 when the new card lands at the end of the grace window.

The other way round, an operator can put next year's card up in December
(Farys's page switching to its new tab, or a Walloon page headed with
next year only). The rate sensors and `projected_annual_cost` show it at
once, but the closing year is not billed on it: `current_year_cost`, its
high-water mark and the rolling and year-end figures stay on the card in
force until 1 January, across a restart too, and the new card prices the
new year from its first day.

All five of the rows above are **tariff-card figures**: they are what your operator publishes, not what your household is charged. None of them applies the per-resident korting, the social tariff or the Brussels intervention sociale, and for Wallonia `basis_rate` / `sewerage_rate` / `all_in_basis_rate` describe the above-30 m³ tranche. On a Flemish social-tariff entry the charged figures are a fifth of these. Use `projected_annual_cost` and `current_year_cost` for what you owe; `rolling_year_cost` and `projected_year_end_cost` are priced for your household the same way.

| Entity id suffix (English install) | Description |
| --- | --- |
| `yearly_fixed_fee_charged` | The yearly fixed fee your household is charged, in EUR/year with VAT: `yearly_fixed_fee` less the korting of your `gedomicilieerd_persons` on Flemish entries (`max(0, fee − min(persons, 5) × korting)`), times `1 + VAT`, and a fifth of that on a Flemish `social_tariff` entry, since VMM takes 80 % off the whole bill. The Brussels intervention sociale is left out: it is a sum taken off the bill's total, not a share of the fee. € 142,51 on the 2026 inBW card (€ 52,00 + € 82,44 ex-VAT). Moves with your options, so the price backfill leaves it out. |
| `projected_annual_cost` | Projected VAT-incl annual bill in EUR for your configured consumption. Wired to your `consumption_m3_per_year`, plus `gedomicilieerd_persons` and `social_tariff` for Flemish and Brussels entries. Updates immediately when you change options. |
| `current_year_cost` | Running VAT-incl bill in EUR **since 1 January** of the current year. Anchors the January 1 meter reading once from HA's recorder daily statistics and **persists it across restarts**, then tracks the configured water meter sensor **live** as `live − baseline` — recomputing on each meter reading — applies the same regional bill math as the projected-cost sensor, and pro-rates annual fees by elapsed-fraction-of-year. The figure only goes **down for a reason**: the EUR cost carries its own year-to-date high-water mark on top of the consumption clamp, so neither a momentary low meter reading nor a transiently lower tariff fetch is ever published as a decrease. Apart from the cost mark being rebuilt, which lowers it straight away and is described under [Refresh cadence](#refresh-cadence), the one thing that can lower it is the recorder, and only when it holds statistics for the meter that begin with the year, or later but with all the water the year has, and run on until now, so its history is intact, and the same refresh has a meter reading above 0 inside the year's frame rather than none or a dropout value. That is what takes back a meter spike small enough to have been admitted, which used to stand until January, and one corrected only after midnight is taken back too, since the recorder's own days no longer carry it — the bill only drops to ~0 when the cycle restarts, which is the 1 January rollover or pointing the integration at a different meter the recorder holds no statistics for. A different meter it does hold them for, such as the same meter picked again after a rename, takes that meter's own year since 1 January instead. A confirmed meter swap drops it to ~0 as well, but only until the next daily tick: the recorder's statistics for the meter run through the replacement, so its answer brings back the year's water, the old meter's included, and the new meter is tracked live on top of that figure. A restart before that tick still brings the year back on the first tick after it, and live tracking then resumes on the daily tick after that, once the new meter has been seen climbing again. Only the 1 January rollover, a confirmed swap and a meter the recorder holds no statistics for starting its year at 0 move the `last_reset` of both year-to-date sensors, so only they open a new cycle in Home Assistant's long-term statistics; any other fall, and whatever a different meter with statistics brings, is booked as a change in the same cycle, and the statistics sum lands on the figure instead of adding it to the old one. A swap on a meter the recorder holds statistics for still adds the year once more: the tick that brings back the year's water lands in the cycle the swap opened, so the sum counts the water up to the swap twice, and only Developer Tools > Statistics takes the extra amount back out. Returns `unknown` until a water meter is configured in the options step. The meter's unit must be one Home Assistant can convert to m³ (`m³`, `L`, `gal`, `ft³`, `CCF`, …), or one that needs no converting because it already is cubic metres: no unit at all, or the ASCII spelling `m3`. A sensor labelled with anything else is refused rather than read as cubic metres, which is what a lowercase `l` used to do at 1000× the bill. |
| `year_to_date_consumption` | Cumulative m³ consumed since 1 January. Tracks the configured water meter sensor live (recorder-anchored baseline plus the live reading), clamped to the year's high-water mark, so the only thing that lowers it mid-year is a recorder answer with the year's own statistics behind it. Companion to `current_year_cost`. A daily statistics bucket claiming more than 100 m³ is ignored: no household draws that in a day, so it reads as a counter re-based onto the real meter reading or a register reset rather than water. That bound grows with the days behind the bucket, by the same cubic metre a day, because a bucket is not always one day of water: Home Assistant compiles nothing while a meter is away and puts the whole absence in the bucket it comes back in, so read as one day a real catch-up looked like a re-based register and was thrown away. A meter that briefly reads 0, or anything else more than a tenth below its register, starts a new cycle as far as Home Assistant is concerned, and it then adds the whole recovered register to that day; only the register's climb from the end of the day before is counted as the day's water, under the same bound. When the register at the end of the day before was 0, is not known, or was higher than the one after, there is no climb to measure: the day then counts all it added when that is 2 m³ or less, or 1 m³ more for each day before it on which the meter showed nothing new, and is dropped otherwise. The first day of a new sensor counts from its first reading, unless it adds its whole register or more than 30 m³. A register below zero is not measured against at all: Home Assistant never records one for a `total_increasing` meter, and it is what hand readings imported in delta mode with import_statistics leave under a counter that started near zero, since the tool works each state back from the live one. Those days go through the 100 m³ bound only. A misread high just before midnight that is corrected just after it leaves the spike in one day and the correction in the next, either as a fall or, past a tenth of the register, as a new cycle. When the register comes back between where it stood before the spike's day and the spike itself, the high reading was the outlier, so that day keeps only the climb to where the register came back and the next day's fall is not carried any further. A register that comes back lower still is a dip or a swap, and the day before it is left alone. None of these register checks apply to an external statistic, one another integration writes itself under a `domain:object` id such as Niko Home Control's `nhc2:…`: its state is whatever that integration chose, often each hour's own volume rather than a register, so its days are read from the running sum alone, under the same 100 m³ bound. The same goes for a meter that goes back to zero on a schedule, recognised by the `next_reset` a utility meter with a cycle shows or by a `total` state class with a `last_reset`: each day's state is what was used since the reset, and Home Assistant's sum already runs through every one. Such a meter is not tracked live either, see [Refresh cadence](#refresh-cadence). The live meter is bounded too, and more tightly: one report may advance the year by 30 m³ before it is held for confirmation and put to the recorder, since an hour of a domestic connection at full bore is about 20 m³ and a household uses 80-100 m³ in a year. A meter that has been out of sight gets more room, in proportion to how long it was away: it comes back showing everything drawn while it was down, and the allowance grows by a cubic metre for each day of the gap, which is several times what any household draws in one. That gap is measured across restarts, since Home Assistant being down is the longest a meter goes unseen. The recorder is not short of that water, whatever the gap: Home Assistant carries the running total forward and attributes the whole increase to the moment the meter comes back, so the two agree again as soon as it does. A recorder answer read in the same round still settles a step that goes beyond what the gap allows. And a recorder answer that still has the year behind it settles the round outright: it reads the same meter's own statistics for the whole year, so water it has no record of did not flow. A meter the recorder holds no statistics for gets none of this: a sensor without a state class never has any, and renaming the meter moves them to the new id while the integration keeps reading the old one, so pick the meter again after a rename, in the options or in the Energy dashboard, whichever named it. The zero the recorder answers for it may start an empty year, and still settles a step beyond what the gap allows, but it never lowers the year or refuses a reading below that. The figure resumes as soon as a reading and the recorder agree. |
| `rolling_year_consumption` | m³ the meter recorded over the 365 days before today. See [Rolling year and year-end projection](#rolling-year-and-year-end-projection). |
| `rolling_year_cost` | VAT-incl EUR/year for `rolling_year_consumption` billed as a year on today's card: what a year like your last one costs at today's prices. |
| `projected_year_consumption` | m³ `year_to_date_consumption` will stand at on 31 December: the year so far plus what the meter recorded over the same remaining days last year. |
| `projected_year_end_cost` | VAT-incl EUR `current_year_cost` will stand at on 31 December, on today's card. |

Each sensor exposes `utility`, `region`, `valid_from`, `valid_until`,
`publication_label`, `source_url`, `snapshot_age_hours`, `snapshot_stale`
and `last_error` as attributes for dashboards and automations. The
publication label, the source URL and the error text are scrubbed of the
commune before they are published, so an entry configured for one commune
does not name it on every sensor.

Each entry also carries a diagnostic **Refresh tariff** button, which
fetches the tariff again at once, at most once a quarter of an hour; see
[Refresh cadence](#refresh-cadence).

## Installation

### HACS (recommended)

[![Open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=renaudallard&repository=homeassistant_be_water_prices&category=integration)

That button opens HACS on your own Home Assistant, already on this
integration: download it there, then restart Home Assistant and add it with

[![Add the integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=be_water_prices)

Both links go through [my.home-assistant.io](https://my.home-assistant.io),
which redirects to whatever address you use for Home Assistant; the first
time, it asks you for it once and remembers.

By hand, if you would rather: open HACS and search for **Belgian Water
Prices** (it ships in the HACS default store, so no custom repository is
needed), download it, restart, then **Settings → Devices & services → Add
integration → Belgian Water Prices**.

If the search does not find it, add it as a custom repository instead:
HACS three-dot menu → **Custom repositories**, then
`https://github.com/renaudallard/homeassistant_be_water_prices` as type
**Integration**.

### Manual

Download the latest [release zip](https://github.com/renaudallard/homeassistant_be_water_prices/releases),
extract it under `<config>/custom_components/be_water_prices/`, and
restart Home Assistant.

`pdfplumber` and `beautifulsoup4` are the only extra runtime
dependencies; Home Assistant installs them automatically from the
manifest.

## Configuration

The UI walks **two or three steps**, depending on whether your postcode
auto-resolves cleanly.

1. **Postcode** — 4-digit Belgian postcode. Every postcode a supported
   operator serves auto-resolves: Brussels (1000-1299) to VIVAQUA, the
   Antwerp province (2000-2999) to Pidpa except the city and the three
   ring communes with their own row on Water-link's card, the rest of
   Flanders (1500-1999, 3000-3999 and 8000-9999) to De Watergroep, Farys,
   Aquaduin or AGSO Knokke-Heist by commune, and Wallonia (1300-1499
   and 4000-7999) per the regulator's distribution zones. A postcode no
   supported operator serves falls through to step 2.
2. **Utility** *(only if step 1 didn't resolve)* — pick from the dropdown
   of registered utilities. For the 23 postcodes genuinely split
   between operators at street level (eight Flemish, 15 Walloon, see
   [Postcode auto-resolution](#postcode-auto-resolution)), the picker is pre-narrowed
   to just the candidate operators so you only see the choices that
   actually serve your address.
3. **Options** — annual consumption (m³/yr, default 80). Flemish
   and Brussels utilities additionally ask:
   - **Gedomicilieerd_persons** *(0-20)* — in Flanders, drives the basisvolume
     (`30 + 30·persons` m³, which the decree does not cap) and the
     per-resident vastrecht korting (20 EUR on the integrale total in
     2026, as the card prints it). The korting counts at most five
     residents, where at 2026's figures it has cancelled the vastrecht
     outright.
     Default 1; 0 is right for a second home or a rental between
     tenants. In Brussels, the household's size, which sets the
     intervention sociale; with 0 there is no household to pay it to.
   - **Social tariff** — in Flanders, the VMM means-tested 80 %
     reduction on the post-calc bill; in Brussels, a household member
     had BIM status on 1 January, and the Region's intervention sociale
     is taken off the cost sensors. Off by default. See
     [Social tariffs](#social-tariffs).

   Per-commune utilities (De Watergroep, Farys, Pidpa, Water-link)
   also show:
   - **Commune** *(optional)* — pick your specific commune to get
     the exact per-commune integrale waterprijs. Without a commune,
     each of those four utilities falls back to a representative
     default (Halle for De Watergroep, Gent-centrum for Farys,
     Antwerpen for Water-link, Geel for Pidpa). Where an operator's
     card puts a postcode somewhere other than its default, the flow
     pre-selects that commune for you: Water-link's 2070, 2540, 2640
     and 2650, Pidpa's Nijlen, Wommelgem and Kasterlee, and Farys's
     Drogenbos and four Zaventem postcodes. An entry that already
     exists picks the same commune up on its next load, so upgrading is
     enough and no reconfigure is needed. For the same reason clearing
     that commune does not stick: the operator bills the postcode on it,
     so the next load puts it back. Pick another commune to be priced on
     another card. Everywhere else the default is
     what 60 of Pidpa's 63 communes pay and what 96 % of De
     Watergroep's communes pay, but the saneringsbijdragen do vary,
     so the projected-cost sensor can be out by up to ~59 EUR/year
     (De Watergroep's widest gap, Overijse) until you pick your own.

   All entries can additionally point at:
   - **Water meter sensor** *(optional override)* — any
     `device_class=water` cumulative-volume sensor (e.g. from the
     [`watermeter`](https://github.com/Olen/homeassistant-watermeter)
     custom component, a P1 reader integration, or a Pulse counter).
     A meter that goes back to zero on a schedule, such as a daily
     utility meter, works too, but is read hourly rather than live; see
     [Refresh cadence](#refresh-cadence).
     Meters reporting litres, gallons or ft³ are converted to m³, so
     the unit your meter uses does not matter.
     **Leave blank** to auto-pick the meter you already configured in
     HA's Energy dashboard (Settings → Dashboards → Energy → Water
     consumption); set it only when you want a different sensor than
     what the Energy dashboard sees. This integration's own
     year-to-date consumption is not offered and is passed over in the
     dashboard: it follows the meter. The dashboard's water source may
     also be an external statistic another integration imports, such
     as Niko Home Control's; see
     [Refresh cadence](#refresh-cadence) for how often it is read. The
     `current_year_cost` and `year_to_date_consumption` entities
     are always created -- they report `unknown` until a meter is
     wired up through either path, and the next coordinator tick
     after that fills them in without an HA restart.
   - **Read the project's card archive** — on by default. Each refresh
     of a Walloon entry reads the VAT rate the law sets on water there, in
     a request that names nothing. When a
     refresh fails and the entry has nothing to serve (a restart while
     the utility's site is down), or what it holds has gone stale or is
     last year's card, the last card the project's daily archive holds
     for your utility and commune is served instead of failing setup or
     serving a card the archive has already replaced. The request for a
     card names the utility and the commune id and nothing else; untick
     the box and the integration never contacts GitHub, and a Walloon card
     is billed at the VAT rate of the installed release, 6 % now.

### Reconfiguring later

**Settings → Devices & services → Belgian Water Prices → Configure**
re-prompts only the **Options** step (consumption, persons, social
tariff, commune, water meter sensor).

To switch utility (you moved house, or the postcode auto-resolver
picked the wrong default the first time), open the entry's three-dot
menu and pick **Reconfigure**. You get a menu with two options:

- **Update postcode** re-prompts the postcode and re-runs the resolver
  -- the right choice after a move.
- **Pick the utility directly** jumps straight to the operator
  dropdown, bypassing the resolver -- the right choice when your
  postcode resolves to the wrong operator (e.g. a Pidpa ring commune
  actually served by Water-link). The postcode is kept along with what
  it resolved to, so your choice raises no "postcode now points to a
  different operator" Repair unless a later release changes that answer.
  An operator picked by hand on an older release left no answer behind
  and does get that Repair; picking the same operator here again
  records the answer and clears it. Going back through **Update
  postcode** drops the override.

If either path lands on a per-commune operator (De Watergroep / Farys
/ Pidpa / Water-link), a commune dropdown follows so you can pick the
exact commune in the same flow. When the postcode is unchanged and
resolves to the same operator you already have, the dropdown is
pre-filled with your current commune so you can submit as-is to just
refresh. A new postcode does not carry the saved commune over, since
it belongs to the old address: the dropdown is pre-filled only with
the commune the operator bills the new postcode on, where it bills it
on one of its own (the ones listed under step 3 of Configuration), and
is left empty otherwise. The same goes for a move from another
operator, where nothing is saved. An entry created before 0.6.0 never
saved a postcode, and its first one does not count as a new postcode:
its current commune is still pre-filled, and kept when the dropdown is
skipped.

Either path reloads the integration in place. Annual consumption and the
water-meter sensor carry over. Registered residents and the social
tariff are used in Flanders and Brussels: they survive a move to another
Flemish operator, are dropped on a move to Wallonia, since the options
step stops offering them, and are asked for again on a move into
Flanders or Brussels from another region, since the Flemish social
tariff and the Brussels BIM status are not the same entitlement. The
residents saved are offered back. Releases 0.5.2 to 0.5.6 kept both on a
move out of Flanders, which 0.11.2 then read as BIM status on a Brussels
entry; upgrading clears what such a move left on a Brussels or Walloon
entry once, says so in the log, and leaves a Brussels entry whose
options were saved since 0.7.19 alone. The saved commune is cleared when the
utility changes (the new operator uses different commune IDs, so a stale
value would silently fail at fetch time). It is also cleared on a new
postcode when the operator's commune list cannot be loaded and the
dropdown is skipped: the next load then picks up the commune the
operator bills the new postcode on, or the operator's default applies,
and you can pick your commune later from the entry's options.

Switching operators can also strand price history: a Flemish comfort
rate has no counterpart in Wallonia, so its statistics would sit there
as a line that never moves again. Rows written earlier in the current
year are dropped, but a line that goes back to a previous year is kept:
a statistic is deleted whole, and a real record of what you paid is worth
more than a tidy chart.

## Daily operation

### Refresh cadence

- **Tariff snapshot** — once every 24 h. Water tariffs are annual; a
  fresh January 1 publication is picked up within a day. To fetch it
  now, press the entry's **Refresh tariff** button, which stays
  available while the sensors are not, or call the
  `be_water_prices.refresh` service, for one `entry_id` or, without
  one, every loaded entry. The call returns once the fetches are done,
  so an automation step after it reads the new figures. Only an
  administrator can call the service, as with `backfill_prices`; an
  automation can too. The service and the stale-tariff Repair's retry
  fetch every time. The button fetches at most once a quarter of an
  hour: a press within that time of the last fetch is refused and says
  when it can fetch again. Asking Home Assistant to update one of the
  entry's entities fetches nothing within that time either; the daily
  refresh, a day after the last one, always fetches. Stopping an
  automation that waits for a fetch leaves the fetch to finish.
- **Projected cost** — recomputed every coordinator tick **and**
  immediately when you save new options, so changing your consumption
  or household size shows up without waiting for the next refresh.
- **Running cost / consumption** — `current_year_cost` and
  `year_to_date_consumption` update **live**: each time your configured
  water-meter sensor reports new usage, the running bill and YTD volume
  recompute immediately (in-memory, no extra recorder or network call).
  A live update never defers the 24 h tariff refresh above, however often
  the meter reports. An external statistic picked from the Energy
  dashboard has no sensor to follow, so it is read from the recorder
  instead, every hour at five past, without fetching the tariff again.
  Home Assistant compiles an hour's statistics just after it ends and
  the year is read from those hourly figures alone, so reading more
  often would find nothing new; the figures lag the meter by up to an
  hour, plus however late that integration imports its data. A meter
  that goes back to zero on a schedule, a daily utility meter for one,
  is read the same way: its reading is what was used since its last
  reset, not a register the year can be measured against. Point the
  integration at the meter the utility meter counts from to keep the
  figures live. Such a meter only says it resets once its integration has
  reported, so after a restart that brings it up later than this one,
  the rolling and projected year are read again at the next five past.
  The January 1 meter reading is anchored once from the recorder and
  then **persisted across restarts**, so the figure tracks the live
  meter as `live − baseline` and is not pulled back down to the
  recorder's lagging daily total on every restart or reload. A persisted
  record that cannot be read is dropped for a fresh anchor rather than
  blocking the entry. The figure
  **only goes down for a reason**: both the consumption and the EUR cost
  are clamped to their year-to-date high-water mark, so a momentary low
  meter reading or a transiently lower tariff fetch is never published as
  a decrease. The cost floor itself is rebuilt when what it is measured
  for changes, and a lower bill is then published straight away; the
  household paragraph further down and the two after it say when.

  The exception is the recorder, and only under three conditions: it holds
  statistics for the meter, their days are those of the year, and the same
  refresh has a meter reading above 0 that sits in the year's frame. Days
  that begin later than the year did, after the database lost some of it or
  when the meter was only then given a state class, say nothing of the water
  before them and lower nothing, unless they hold all the water the year
  has, as with a meter bought in June. Nor do statistics that stopped, with
  nothing since yesterday, or that end more than 2 m³ from where the meter
  stands: they lack what was drawn since.
  A refresh that finds the meter unavailable, or caught reading 0, leaves the
  year alone: rebuilding the frame on that value would hold the meter against
  the lowered figure once it came back, and the year would stay short until
  January. What there was to ask the recorder is then asked at the next one,
  after a restart too. The 0 is refused on its own because a confirmed swap
  leaves the frame below zero, where every reading sits inside it. There used
  to be another condition, about water the recorder could not account for, and
  it turned out to be answering a question that never arises: Home Assistant
  carries a meter's running total across any gap and attributes the whole
  increase to the moment it comes back, so an outage costs the recorder nothing
  and a real catch-up needs no protecting from it. Then it is not a dip but the
  year's own statistics, and the figure is corrected to them, frame and cost
  floor included. That is what takes back a meter spike small enough to have
  been admitted in the first place, which otherwise stood until January,
  also when the recorder was asked while the meter misread. The next
  refresh asks it once more.
  A spike corrected only after midnight is taken back as well: a register
  that falls back below the spike, but not below where it stood before the
  spike's day, shows the recorder that day was a misread, so its answer no
  longer holds it. So is one that stood up to a week before anyone put it
  right, when it added at least 2 m³ more than was drawn while it stood. A
  register read too low, for a night or for weeks, adds its whole way back
  up, and once it is back only the climb from where it stood before counts.
  A reading that adds more than 2 m³ at once can be such a way back up as
  well, when the baseline was built on the low reading, so the next daily
  refresh asks the recorder whether that was water, and the one after it when
  Home Assistant had yet to compile that hour.
  The refresh the correction brings usually asks before
  Home Assistant has compiled the hour holding it, so that answer still
  carries the spike. The next one asks once more and gets the corrected
  figure.

  The baseline only re-anchors on a genuine reset: the Jan 1
  rollover, a meter swap confirmed by several consecutive readings below
  the water the year has already used that also agree with each other (a
  single low reading is held as a glitch, and a reading standing nowhere
  near the ones before it begins a fresh run rather than completing
  theirs), or pointing the integration at a different meter, whose reading
  says nothing about the old one's. The year's figure is then that meter's
  own year since 1 January from the recorder, or 0 when the recorder holds
  no statistics for it. A swap holds the figure at 0 only until the next
  daily tick. The recorder's statistics for the meter run through the
  replacement, so its answer brings back the year's water, the old meter's
  included, and the baseline is rebuilt under the new register so that it
  carries on live from that figure. After a restart in between, the figure
  still comes back on the first tick, and the baseline is rebuilt on the
  daily tick after it, once the new register has been seen climbing again.
  The 1 January rollover, a swap and a meter the recorder holds no
  statistics for starting its year at 0, and only those, move the
  `last_reset` of `current_year_cost` and `year_to_date_consumption`, so
  they are the only points where Home Assistant's long-term statistics open
  a new cycle. The moment of a swap or of such a meter's empty start is
  kept with the cycle, so a restart does not take it back to 1 January.
  Every other fall, the recorder taking back a spike or a household change
  lowering the bill, still covers the year since 1 January and is booked as
  a negative change in the same cycle, and so is whatever a different meter
  with statistics brings, up or down, a meter picked again after a rename
  included. The statistics sum then lands on the figure instead of adding
  it to the old one. A swap on a meter the recorder holds statistics for
  still adds the year once more: the tick that brings back
  the year's water lands in the cycle the swap opened, so the sum counts
  the water up to the swap twice, and only Developer Tools > Statistics
  takes the extra amount back out. A sustained run of readings that stay above the year's own
  consumption but below the baseline is read the other way round: no
  replacement register could show that much water, so the baseline is what
  is wrong. It was set too high by an overstated reading, and it is rebuilt
  under the meter with the year's figure left untouched, which puts live
  tracking back to work instead of restarting the year at zero.
  The same applies upward: a reading that climbs more than 30 m³ in one
  report is held until the next reading confirms it, the bound growing by
  a cubic metre for each day the meter was out of sight, so one garbage
  value cannot pin the year's figure while a real catch-up after a long
  outage still lands. Two readings agreeing say where the meter is,
  though, not where it stood in January, so a confirmed climb that still
  stands that far above the year's own figure is read as a baseline
  sitting under the meter: with a recorder answer in hand the baseline is
  rebuilt under the reading instead of the difference being billed, and the
  next daily tick asks the recorder once more.
  A genuine catch-up is not affected: the recorder sees the same water and
  agrees. With no recorder answer in that round there is nothing to weigh
  the baseline against, so the figure holds where it is and the next daily
  tick brings one.
  If the recorder cannot be read at the moment the year rolls over, neither
  sensor starts the new year at 0: a query that failed is not the same as a
  year that is genuinely empty, and anchoring on it would discard
  consumption already recorded. The daily tick reports `unknown` in that
  state. A meter reading arriving before the tick has placed the new year
  cannot move the figure either, so the sensors hold the last value they
  published -- December's -- until the tick gets an answer. An install with
  no recorder at all is a genuinely empty year and does start from 0.
  The figure also heals itself upward. If the meter drops out and the
  recorder reports more consumption for the year than the anchor accounts
  for, the next daily tick re-reads the meter and the recorder together and
  moves the anchor under that figure, so the meter counts on from the larger
  number rather than having to climb back up to the old anchor first. It
  takes a tick rather than happening on the next reading, because only a
  meter reading and a recorder figure read at the same moment can say where
  the meter stood when that water was used.
  That tick asks too after a counter fell by more than a tenth of its
  register, starting again from 0 for instance, and one large draw took it
  back past where it stood.
  Responsiveness is bounded by how often your meter entity itself pushes
  a new state.

  The high-water mark is measured for a *household*: your operator, your
  commune, and the `gedomicilieerd_persons` / `social_tariff` options.
  Change any of those and the floor is rebuilt from what you owe now, so
  enabling the social tariff or picking your commune lowers
  `current_year_cost` straight away. For a Brussels household with BIM
  status the floor holds within a day only: the intervention sociale
  accrues faster than the fixed charge, so a day without water lowers
  its bill.

  It is also rebuilt once by any release that changes it, so a rate this
  integration itself corrects downwards reaches `current_year_cost` the
  day the fix ships rather than on the next January 1. That is safe
  because the m³ figure carries its own high-water mark, so a recomputed
  bill can only come out lower when the rates really are lower.

  It is rebuilt once more when your operator finally publishes the new
  year's card. Until 31 March a late publisher's entry runs on last year's
  card, so January onwards accrues at a stand-in's rates; those are not a
  transient fetch, and if the real card comes in cheaper the floor would
  otherwise hold you on the stand-in until the year turned. A card put up
  ahead of its year, in December, does not count: the year to date stays
  priced and floored on the card in force until 1 January, and the card
  in force is kept with the year's figures so a restart does not lose it.

  What the floor still holds against is a **tariff fetch that comes back
  cheaper** — a transient bad parse, say. A site that goes back to last
  year's card does not get that far: once this year's card has been read,
  an older one counts as a failed fetch. A genuine
  mid-year price cut by your operator therefore only reaches
  `current_year_cost` on the next January 1, while
  `projected_annual_cost` reflects it immediately.

  Registering more residents lowers a Flemish bill: each one adds 30 m³
  to the basisvolume billed at the basis rate, and takes the korting off
  the vastrecht up to the fifth resident, which at 2026's figures
  cancels it. 80 m³ on
  Farys/Gent costs € 791,28 at one resident and € 586,38 at four. Past
  five only the basisvolume still grows, which saves money once the
  year's water goes over the 180 m³ that five residents already cover.

  Four Flemish operators print the sum of their own three legs next to
  them, and each of those parsers checks its legs against that sum:
  Water-link's fourth column, AGSO Knokke's "Integrale waterprijs excl.
  BTW" row, Pidpa's fifth column and Farys's "Integrale waterprijs
  basistarief". It catches a cell read from the wrong column even when
  the VMM 2× rule still holds, and never goes stale the way a pinned
  Flanders-wide constant would.

  If your Energy dashboard lists more than one water source, the
  integration bills whichever it stores first, which reflects the order
  they were added and nothing about which meter your utility invoices.
  There is no safe automatic answer (summing would double-count a
  sub-meter and over-bill a rainwater or well meter), so a Repair card
  asks you to pick one in the options; it clears once you do.
- **Rolling and projected year** — the meter's history is read once a
  day. `projected_year_consumption` and `projected_year_end_cost` then
  move with each meter reading, like the running figures they extend;
  the rolling year moves with the daily read.
- **Startup** — Home Assistant waits on each integration's first refresh,
  with 300 s for all of them together, and the meter's history behind the
  four year sensors and the projection Repair is two reads of a year of
  hourly statistics, which on a database on a NAS can take seconds. So
  that refresh leaves them out, and they run right after startup instead
  of inside it. The year sensors' read is kept across restarts, so they
  show what they showed before it until the new read lands, and a restart
  on the day of that read does not make it again. The projection Repair
  makes its own read after every restart and is raised once it is in.

### Keeping the projection honest

`projected_annual_cost` runs off the consumption figure you typed at
setup, which is a guess until your meter has measured a real year. Once
it has, the daily tick compares the two and, when the typed figure is
**10 %** or more off, raises a Repair under **Settings → Repairs**
showing both numbers. Its button writes the measured figure into the
options; ignoring the card keeps what you typed. Nothing is overwritten
without you pressing it.

A year only counts if the meter has statistics on both sides of it: a
bucket before 1 January proves it was already running when the year
started, one in that year's December proves it was still running at the
end, and the year needs a bucket on at least two days in three in
between, so a meter that was unavailable for most of it does not pass
off what it saw as the year. A meter installed in June therefore never
produces a prompt. That
check is also why the prompt can appear the first day you wire up a
meter that has been recording in Home Assistant since before last
January, rather than only after a January 1 rollover.

A year with a day whose water cannot be told is skipped too: one the
recorded register went backwards on, which is what replacing a `total`
meter looks like, or one that claims more than a day can hold. Replacing a
`total_increasing` meter does not cost the year: Home Assistant reads the
drop as a new cycle and its running sum climbs through the swap, so the day
counts as long as it adds 2 m³ or less, or 1 m³ more for each day before it
on which the meter showed nothing new. On a meter that draws more than a
household does it is three times what most days draw rather than 2 m³. A day
within a thousandth of a litre of zero is a day that stood still, not a
register going backwards: after adjusted statistics such a day can come out
one rounding step below zero.

The year-to-date sensors are unaffected either way: they always read the
meter, never this setting.

### Rolling year and year-end projection

Four sensors read the meter's own history rather than the consumption
you typed:

- `rolling_year_consumption` is what the meter recorded over the 365
  days before today. Today is left out: the history is read once a day,
  and part of a day frozen in the figure until the next read would be
  neither the day nor nothing.
- `rolling_year_cost` bills that volume as a year on today's card, fees,
  household size and social tariff included. It is what a year like the
  last one costs at today's prices, an indication rather than a forecast.
- `projected_year_consumption` is the year so far plus what the meter
  recorded over the same remaining days last year, so the rest of the
  year follows your own season (a garden in summer, a pool filled in May)
  rather than an average day.
- `projected_year_end_cost` is `current_year_cost` plus what those days
  add on today's card: their water through whatever is left of the
  blocks, and the rest of the year's fees. A running bill held above
  today's card by its high-water mark stays in it.

Today's card is the one in force today. Next year's card put up in
December waits for 1 January here, as it does for the running bill.

A window only counts if the meter covered it, by the rule the Repair above
applies to a calendar year: a statistics bucket in the month before it, one in
its last month, and buckets on at least two days in three in between. Each day
goes through the same checks as the year to date, so a bucket claiming more
water than the days behind it could hold is dropped, and a register that went
backwards is netted against the day after it, unless it comes back between
where it stood before the last day and that day's own end: then that day was a
misread and keeps only the climb to where the register came back, or the day
after it does when it was dropped. One that stood for up to a week is taken
back the same way when it added at least 2 m³ more than was drawn while it
stood. A register read too low, or put a little lower by hand, counts only what
it climbed from where it stood before, once it is back there: the days in
between keep what they climbed on it, and the day it comes back holds the rest.
A counter that goes back to 0 now and then without saying so keeps its water:
once it has done so twice and climbed on from there, in the year or the month
before it, what each day adds is counted whole, as long as that is no more than
30 m³ and it reads no more than 32 m³ above twice what it did before those
restarts. A total it lost that is put back within a week is not water, and
neither is the way back up from a reading too low, when that is more than the
busiest of the last 31 days drew for sure and 6 m³ on top. Nor is what it shows
again after a moment at 0, once more than seven days ended higher than the one
before since the last that ended lower, and over three times as many higher as
lower in all. Until it is known as one, and for a meter that was replaced, a day
that ends lower counts when it adds 2 m³ or less, or 1 m³ more for each day
before it on which the meter showed nothing new. For a counter or a replaced
meter that draws more than a household does, these 2 m³ are three times what
most days draw, and the 30 m³ at least as much.
Until the recorder holds about a year of the meter, all four report `unknown`.
A read that fails keeps the last one for up to a week, across restarts too, so
a database hiccup leaves the figures a day behind rather than `unknown`.

### Failure mode

If a refresh fails, or does not finish within three minutes, the
coordinator keeps serving the last known snapshot and surfaces
`snapshot_age_hours`, `snapshot_stale` and `last_error` as attributes
on every sensor. A check for bots that a utility's firewall sends in place
of the page fails the refresh the way a timeout does. Snapshots older than
**35 days**, or where the parsed `valid_until` has already passed,
last year's card counting as valid until 31 March,
flip `snapshot_stale` to `true` and raise a Repair issue under
**Settings → Repairs**. The Repair card carries a **Retry** button
that triggers an immediate coordinator refresh; the issue
auto-clears as soon as the next fetch returns a fresh snapshot. When the
fetch worked but the utility still serves a tariff whose period has
ended, the retry says so, and the card stays until a newer tariff is
published. A
Repair you ignored stays ignored when saving the options reloads the
entry; the cards go with the entry when it is disabled or removed. The
daily live-check workflow opens a GitHub issue against the
integration if the failure persists across CI runs.

The last good card is kept on disk with the time it was fetched, so a
restart while the utility is unreachable loads the entry on it, its age
counting from that fetch, rather than retrying setup until the site is
back. A card fetched for another utility or commune is not used. An
entry with no card kept, a fresh install or one moved to another
utility or commune since, asks the project's card archive instead (the
[`water/`](https://github.com/renaudallard/be_price_cards/tree/main/water)
directory of the be_price_cards repository, one JSON per utility, commune
and month; this month's row, then
back a month at a time for up to a year, stopping at the first one that
holds a card, or as soon as GitHub fails to answer, since a month it
could not read may still hold one) and loads on the card it captured,
dated the first day the archive saw that card in its month, so the
35-day staleness clock runs from there, with the failure in
`last_error`. A row the card cannot be read from, one with a rate or a
fee that is no finite number among them, ends the walk with no card. A
row is rewritten only when the card changes, so that
date can be up to a month older than the archive's last sighting, and
in an outage the utility shares with the archive the stale-snapshot
Repair comes up early rather than late. Later failures serve that card
as the cached snapshot; the next successful fetch replaces it. Once the snapshot has gone stale,
or while it is still last year's card,
a failing refresh asks the archive again and takes the card if it was
captured later than the one being served, so an outage longer than the
staleness window follows the archive rather than standing on the first
card it adopted until Home Assistant restarts. The request for a card names
the utility and the commune id and nothing else, and the *Read the project's
card archive* box in the options turns it off.

Water-link is the one operator the daily run cannot reach, since its CDN
turns away the datacenter addresses GitHub's runners use. Its rows are
stored by hand from a residential address instead, so a Water-link entry
falls back on whatever the last such run captured; the year-long walk
above is what keeps that card reachable between runs.

On a full or read-only disk the entry keeps running, and the log says
which file could not be written.

### Price-history backfill

Long-term statistics back the price line you see in the History card
and the Energy dashboard's tariff overlays. A fresh entry has no
historical statistics, so the line normally starts at the install
moment.

On the first setup of a calendar year, and on any later daily tick that
finds the gate below has moved, the integration imports
hourly flat-line rows from **1 January of the current year up to the
last hour Home Assistant's recorder has compiled** for the five
flat-line price sensors on the entry
(`yearly_fixed_fee`, `basis_rate`, `comfort_rate` on Flemish entries,
`sewerage_rate`, `all_in_basis_rate`). `projected_annual_cost` and
`yearly_fixed_fee_charged` are `MEASUREMENT`-class too but are
deliberately not among them: they move with your options as well as
with the tariff, so a flat line back to January would be fiction. The start is clamped to the
tariff snapshot's `valid_from` so periods with no published source
are not invented. The auto-once gate is stamped onto the config
entry's data and carries the calendar year, the operator, the year of
the card the rates came off, and the commune. It trips when any of the
four changes, so the line extends into a new year, follows an operator
change, is redrawn when you pick your own commune (the gemeentelijke
saneringsbijdrage is a commune's own number, so `sewerage_rate` and
`all_in_basis_rate` both carry it), and is rewritten once your utility
finally publishes the new card: publishers run late, last year's card
stands until 31 March, and without the card year in the gate January's
line kept last year's rate for good. The
daily tick checks the gate too, against the card it has just fetched, so
an install that never restarts between January and the card landing gets
the rewrite on the tick that brings the card in. If the
snapshot is stale it waits instead, so a year is never filled in with
rates that had already expired. The window also stops at the tariff's own
`valid_until`. It never reaches an hour the recorder has not compiled
yet, which is usually the hour that just ended, or every hour Home
Assistant was down for at a restart: the recorder writes those rows
itself, and a row imported ahead of it makes its insert fail and drops
that hour's statistics for every entity, not just these. The recorder
fills those hours in from the sensors' recorded state. The meter-driven sensors
(`current_year_cost`, `year_to_date_consumption` and the rolling and
projected year) are intentionally excluded because their values come from
the user's actual meter history.

To re-run the backfill on demand (e.g. after fixing a wrong tariff
or extending coverage to an earlier date), call the
`be_water_prices.backfill_prices` service:

```yaml
service: be_water_prices.backfill_prices
data:
  entry_id: 01H8WZK0WZK0WZK0WZK0WZK0WZ   # optional; default: every loaded entry
  start_date: "2026-01-01"                # optional; default: 1 January of the current year
  clear: false                            # optional; if true, wipe existing stats first
```

`clear: true` calls the recorder's `async_clear_statistics` on the
targeted entities right before re-importing. That deletes those sensors'
statistics **in full**: every year of them, not just the window being
re-imported. Whatever sat before `start_date` is gone and is not written
back. A sensor that is disabled or kept out of the recorder is neither
cleared nor written.

Every hour recorded since `start_date` is written back; if Home Assistant
stops before that is done, call the action again. When the card in
use does not cover all that time, nothing is deleted: the hours it covers
are overwritten, as without `clear`, and a warning in the log says so.
That happens when:

- `start_date` is before the card's `valid_from`. Left out, it is
  1 January, while the 2026 cards of AIEC, CIESAC and INASEP start in
  April. To clear all the same, give the card's first day, the
  `valid_from` attribute of its sensors: what was recorded before that
  day is then gone.
- the card is over, for instance because your utility's site has not been
  read since New Year.

`clear` **requires** an explicit `entry_id`; the service rejects the blanket
combination (`clear: true` without `entry_id`) to keep one careless
call from wiping long-term statistics across every loaded entry. An
`entry_id` that names no loaded entry is refused too, rather than
reported as done. The services are registered with the integration, so
a call naming an entry that is retrying setup gets that error instead of
an unknown service.

Only an administrator can call `backfill_prices`, as with Home
Assistant's own statistics services, since `clear` cannot be undone: a
call by another user is refused, and one from an automation, which runs
with no user, goes through.

You rarely need it: the default gap-fill upserts on
`(statistic_id, start)`, so re-running without `clear` overwrites the
window in place and is safely idempotent. Reach for `clear` only when
rows from before `start_date` are themselves wrong. A `start_date` at or
past the end of the window (now, or the card's `valid_until`) writes
and clears nothing, and says so in the log at info level.

### Bill cost

The `be_water_prices.bill_cost` action is there for the inBW integration's
bill check: it prices the volume a bill charges over the days it covers,
so the bill can be held against it. Only an administrator can call it,
from **Developer tools → Actions** with *Return response* ticked; an
automation can too. It only answers and changes nothing.

```yaml
service: be_water_prices.bill_cost
data:
  entry_id: 01H8WZK0WZK0WZK0WZK0WZK0WZ   # a loaded entry
  start: "2025-11-20"                     # the first day billed; not before 1 January two years back
  end: "2026-11-18"                       # the last day billed, before today
  volume: 174                             # the m³ the bill charges over those days
```

The days are counted with both ends included: 364 here, where inBW's bill
prints 363, the end minus the start. Each day is billed on the card in
force that day: the entry's card, the card its running bill is on (the
two differ in December, once next year's card is up), or, when the archive
box in the options is ticked, a card the archive holds, that month's
first and then the nearest other month's of that year, as long as the
card is dated for the day. Else the entry's card stands in. So does last
year's card in January while the new one is not published. Days in a row on one card make a period. The volume is
spread over the days evenly, and each period gets its share of the year's
allowances and fees, days / 365 of them, with the residents and social
tariff of the options, as the cost sensors take them. An archive that
cannot be reached fails the call rather than letting the entry's card
stand in.

The answer has `start`, `end`, `days`, `volume`, `utility`, `region`,
`cost` (EUR, VAT included, the periods' sum rounded once),
`months_on_stand_in_card` (the months with days billed on the entry's card
for want of their own) and `periods`. A Walloon card's days are billed at the
VAT rate the law set that month, as the entry last read it, so a period also
ends where that changes. An entry that never read it, or has the archive box
unticked, takes the installed release's.
Each period has its `start`, `end`, `days`,
`volume` and `stand_in`, its card's `valid_from`, `valid_until`,
`publication_label`, `vat_rate`, `yearly_fixed_fee`,
`yearly_fixed_fee_per_resident_discount` and rates per m³, VAT excluded
and to four decimals (`cvd_eur_per_m3`, `cva_eur_per_m3`, `fse_eur_per_m3`,
`basis_eur_per_m3`, `comfort_eur_per_m3`, `linear_eur_per_m3`,
`sanering_bovengemeentelijk_eur_per_m3`,
`sanering_gemeentelijk_eur_per_m3`), and `fixed`, `volumetric` and `cost`,
VAT included.

### Diagnostics

**Settings → Devices & services → Belgian Water Prices →** three-dot
menu **→ Download diagnostics** dumps the active config, the last
parsed `WaterTariff` (every component plus validity window), the
fetch metadata, the projected and running costs, and the rolling and
projected year. The postcode, the operators it resolved to when an
operator was picked by hand, the commune and the water-meter entity id
are redacted, and the commune is
scrubbed out of every other value too: the publication label, the source
URL, the error text and the price-history gate, which names the commune
it was drawn for. The file can go on an issue as it is. An entry that has not
loaded dumps its state and config with an empty snapshot. Attach it
when reporting an issue.

### Troubleshooting

Turn on debug logging for the integration, either with **Enable debug
logging** in the three-dot menu of **Settings → Devices & services →
Belgian Water Prices**, which applies at once, or in
`configuration.yaml`, which takes a restart:

```yaml
logger:
  default: warning
  logs:
    custom_components.be_water_prices: debug
```

then read the lines that mention `be_water_prices` in
`home-assistant.log` (**Settings → System → Logs**). Whatever the
integration needs you to act on, a stale tariff, a projection the meter
contradicts, a postcode that now points to another operator or a second
water meter on the Energy dashboard, is raised as a card under
**Settings → Repairs**, and the dump described under
[Diagnostics](#diagnostics) carries the rest. A
[bug report](https://github.com/renaudallard/homeassistant_be_water_prices/issues/new?template=bug_report.yml)
asks for both.

## Known limitations

- **Water drawn while Home Assistant is down lands on the day it comes
  back, and across 1 January that means the wrong year.** Home Assistant
  measures a period's consumption against the last statistic it compiled
  before that period, so a host that is off from 20 December to 10 January
  attributes everything drawn in between to 10 January. The year-to-date
  sensors then carry three weeks of December in their January figure,
  about 4,5 m³ or € 60 on a Flemish bill at 80 m³/year. Nothing in the
  data says when during the gap the water actually flowed, so splitting it
  would be a guess dressed up as a measurement, and the figure corrects
  itself the following January. The projected-cost sensor reads the
  consumption you set and is unaffected. The closed year the projection
  Repair reads, and last year's remaining days behind
  `projected_year_consumption`, miss those December days instead; in the
  projected volume the two cancel out, since the new year carries what
  last year lacks. A meter that is unavailable while Home Assistant runs
  leaves the same gap.
- **Hand readings imported less often than on two days in three give no
  year figures.** History imported with import_statistics once or twice a
  month leaves a statistics bucket only on the reading days, and each
  reading carries the water since the one before. The year-to-date
  sensors count it, but a window the meter did not cover on two days in
  three is not read, so the projection Repair never appears and
  `rolling_year_consumption`, `projected_year_consumption` and their cost
  sensors stay `unknown` until the meter itself has covered enough of the
  year.
- **De Watergroep no-commune fallback uses Halle as a default commune.**
  Without a commune configured the extractor hits the cookie-driven
  endpoint with Halle's GUID (postcode 1500) and returns the full
  integrale waterprijs there. Saneringsbijdragen vary by commune in
  Flanders, so the result still under- or over-estimates slightly for
  users in other communes. Measured across all 699 commune pages the
  mean error is € 0,43/year and the worst real case € 58,65 (Overijse,
  gemeentelijke 1,4039). Pick your commune in the OptionsFlow for exact
  numbers. There is no fallback under the cookie endpoint: the
  news-article snapshot used to be one, it carries the drinkwater leg
  alone, and it disagrees with the tariff pages anyway (2,9521 €/m³
  against 2,9251). If the endpoint cannot be read the last good
  snapshot keeps serving behind the stale-snapshot Repair. A new
  year's card can come up before the communes' own charge is on it, as
  that of 2027 did on 23 December 2026, and last year's then stays in
  use, until 31 March at the latest.
- **Aquaduin's January fallback depends on last year's page.** While the
  new year's tariff page is not up yet, until 31 March, the extractor reads
  the PDF link off last year's page, and Aquaduin strips that link once a year
  is over (the 2025 page carried none by September 2026). If the link
  is already gone when the new page is late, the fetch fails and the
  cached card keeps serving with the stale-snapshot Repair up until the
  new card is published.
- **An encrypted tariff PDF is refused.** Before a card reaches the PDF
  reader, every stream in it is inflated with a bounded decompressor, and
  a card whose streams would grow past 64 MiB, that chains filters, names
  a filter other than Flate or JPEG, or writes its filter as anything but
  a plain name (by reference, for instance) is refused. That pass reads
  the file as text and refuses the shapes it can see; it cannot follow
  the PDF reader's own parser everywhere. What bounds the rest is that
  the reader runs in a child process held to 256 MiB of memory and
  120 s, so a small file from a compromised operator site that inflates
  without end, or keeps the reader busy, fails the fetch instead of
  exhausting Home Assistant's memory, and no parse holds its thread
  longer than that. A page is parsed inside Home Assistant itself, so
  its size is what bounds it: one over 2 MiB, several times the largest
  any utility publishes, is refused, and so is a PDF that reads as more
  text than that.
  An encrypted card cannot be checked by the text pass,
  since its streams are deciphered only inside the reader, so it is
  refused too, even one that opens with an empty password and only
  restricts printing or copying. No card published today is encrypted; if
  one becomes so, the fetch fails with "PDF is encrypted" and the last
  good snapshot keeps serving behind the stale-snapshot Repair.
- **Pidpa's default commune page has nothing under it either.** The
  May-2024 Tariefplan PDF used to stand in when the page could not be
  read; it is a projection whose drinkwater column was never indexed
  and whose saneringsbijdragen are frozen at 2024, so its 2026 column
  sits about 14 % under the published rate (606 vs 705 EUR/year at
  80 m³ for one resident). A card that short is worse than none, so an
  unreadable page now leaves the last good snapshot in place. The
  weekly drift check still parses the PDF against itself. **Pidpa does
  not charge one rate province-wide**: Nijlen, Wommelgem and Kasterlee
  publish a lower gemeentelijke saneringsbijdrage than the other 60
  communes, and their postcodes are pre-selected for you. Anywhere else
  in the province the Geel default is the rate you pay.
- **The Brussels intervention sociale is not on VIVAQUA's invoice.** The
  Region pays it into the household's bank account once a year, so with
  the social tariff ticked the cost sensors sit below the invoices by
  that sum, and the year to date reaches the whole of it on 31 December
  whatever day the transfer arrives. Whether a household qualifies, BIM
  status on 1 January, is for the household to say: nothing the
  integration reads can tell.
- **Mid-year tariff revisions are billed for the whole year.** A
  snapshot carries one rate and the previous one is not published, so
  when a utility changes a rate mid-year the year-to-date cost bills
  the whole year's volume at the current rate. INASEP moved its CVD
  from 2,9952 to 3,6734 on 27 April 2026, which is € 19,42/year too
  much on an 80 m³ bill and € 35,41 at 150 m³. Pricing the two periods
  apart would need the superseded rate, which no page publishes and a
  fresh install has never seen. The tariff's `valid_from` attribute and
  the price backfill do follow the published date.
- **Consumption above the tranches the engine models is not the
  operator's tariff.** The Walloon branch prices the CWaPE residential
  structure up to `0.9·CVD` above 5 000 m³. SWDE publishes a further
  `0.7·CVD` above 25 000 m³ and CILE 85 / 80 / 70 % above 50 000, and
  neither figure is on the page the extractor reads. No household meter
  reaches those volumes; a building-wide meter that does is on a
  professional tariff with a different redevance and a meter-diameter
  charge, so the card we hold is the wrong card for it either way.
- **A Walloon card's CVA and FSE are only as right as its page.** Each
  Walloon entry is billed on the CVA and FSE its own page prints. The
  operators' pages can lag (INASEP still printed the 2025 CVA on day 117
  of 2026), so a page dated to the new year but carrying last year's
  figure bills on it. The live check is what catches that, by failing
  when the cards of one year disagree. Saint-Léger's are SWDE's, since
  its decision prints neither.
- **A Walloon page can show the next price beside the current one.** Each
  figure is read under its own label and by the day printed with it, so the
  next one waits for its day. When no day tells the two apart, or a dearer
  one says when in words the parser does not know, the page is refused: the
  entry keeps its last good card and the live check opens an issue.
- **Wallonia régies communales** (~30 small operators -- Chimay,
  Theux, Libramont, ...) are deferred indefinitely, Saint-Léger aside. They have no
  central publication channel and the dev-hours / customer ratio
  doesn't justify per-régie extractors. Postcodes served by these
  operators are absent from the per-postcode table and drop into the
  manual picker rather than mis-defaulting to SWDE.
- **Aquaduin integrated rate.** Aquaduin's PDF only publishes one
  per-m³ figure (5.9908 €/m³ in 2026) for
  the integrale waterprijs basistarief -- it does not split drinkwater
  from sanering. We store the integrated value in `basis_eur_per_m3`
  with sanering = 0; the bill total is correct but the
  `basis_rate` sensor shows the integrated rate rather than
  drinkwater alone. Pidpa and AGSO Knokke publish split components
  and surface drinkwater-only on `basis_rate`.

## Development

```bash
scripts/install_dev.sh    # requirements-dev.txt under HA's constraints
scripts/install_requirements.sh newest
ruff check .
ruff format --check .
mypy --strict custom_components/be_water_prices
mypy --strict scripts
pytest tests/
python scripts/live_check.py    # hits real utility endpoints
```

`requirements-dev.txt` pins the test harness only. The integration's own
requirements are installed from the manifest as Home Assistant installs
them, the newest it allows, and CI runs the suite again on their floor
(`scripts/install_requirements.sh floor`). `scripts/gate.sh` runs the checks
above, all but the live check, against a snapshot of HEAD, both ends
included, which is what to use before a push.

The card archive reads AIEC's card picture with Tesseract and its French
data (`apt install tesseract-ocr tesseract-ocr-fra`); with them installed
the suite also holds the engine to AIEC's last two pictures, and without
them that test is skipped.

The internals are documented under [`docs/`](./docs/README.md): the
architecture, the coordinator, the pricing model, the setup flow, the
entities and one page per utility. The tests, the workflows (the release,
the daily live check, the weekly drift check) and the card archive,
including how to find a stored card by hand, are in
[`docs/ci-and-testing.md`](./docs/ci-and-testing.md).

## License

BSD 2-Clause. See [LICENSE](./LICENSE).
