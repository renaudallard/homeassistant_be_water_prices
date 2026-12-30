# The provider framework

How a utility module plugs in, and the shared pieces it builds on. Read
[architecture.md](architecture.md) first. The reference implementations
are `providers/swde.py` for a single HTML page and `providers/aquaduin.py`
for a PDF card, with `tests/test_swde.py` and `tests/test_aquaduin.py`.

## The protocol

A utility module exposes `EXTRACTOR: WaterExtractor` (`providers/base.py`,
which also declares the shape as `WaterExtractorProtocol`):

| Field | What it is |
| --- | --- |
| `id`, `label` | The registry id (also the `utility` key stored in the entry) and the name the setup flow shows. |
| `region` | `flanders`, `wallonia` or `brussels` (`const.REGIONS`). It decides whether the flow asks for the residents and the social option (Flanders and Brussels) and whether the comfort rate sensor is created. |
| `fetch(session)` | The utility's current card as a `WaterTariff`, for its default commune where it has communes. Raises `ExtractorError` on anything it cannot read; never defaults a missing figure to zero. |
| `fetch_for_commune(session, commune)` | Optional. The card of one commune, by the opaque id a `CommuneOption` carries. |
| `list_communes(session)` | Optional. The communes the user can pick, as a tuple of `CommuneOption(id, label)`, the label typically `"<postcode> - <commune>"`. |
| `commune_for_postcode(postcode)` | Optional. The commune id a postcode is billed under where that is not the default commune, or None. The config flow pre-selects it (Water-link's 2070, 2540, 2640 and 2650, Farys's Drogenbos and Zaventem postcodes, Pidpa's Nijlen, Wommelgem and Kasterlee). |
| `supports_communes` | Property: true when both `fetch_for_commune` and `list_communes` are set. The flow only offers a commune selector, and the live check only checks a commune list, for such a utility. |

The utilities with communes are De Watergroep, Farys, Pidpa and Water-link:
their saneringsbijdragen differ from one commune to the next. Every other
utility sets `fetch` alone. The coordinator calls `fetch_for_commune` when
the entry's options carry a commune and the utility has one, and `fetch`
otherwise.

Each module also has a pure parser that the tests call on a fixture's
text, `year` standing in for the clock: `parse_tariff(text, year=None)` in
most, with a commune argument where the card is per commune, and
`parse_commune_tariff` for De Watergroep's and Pidpa's commune pages. The
fetch downloads, then hands the text to it.

Errors:

- `ExtractorError`: the page or card cannot be fetched or parsed. The
  coordinator serves its held card (or the card archive's) and raises the
  stale-snapshot Repair once that card goes stale; see
  [coordinator.md](coordinator.md).
- `TransientFetchError`, a subclass: a network error, a timeout, HTTP 5xx
  or 429, or a firewall's bot check. The live check reports these as
  `TRANSIENT` rather than opening an issue, except one raised from aiohttp's
  `ClientConnectorCertificateError`: a host whose chain does not verify
  stays so until a release ships what verifies it, so that is a `FAIL`.
- `PageNotFound`, a subclass: HTTP 404 or 410.
- `CardNotPublished`, a subclass: the operator has put up no card for the
  year asked for, or one it says itself is not complete (De Watergroep's
  `UnshowableLeg`). `newest_published(label, read)` asks `read` for this
  year's card and, on this error alone and until 31 March, for last year's.
  Any other failure goes through, a blip and a card that is up but does not
  parse alike: last year's card in its place hid both.

The coordinator catches any exception from a fetch, not only
`ExtractorError`, so a parser bug fails like a refused card and the held
card keeps pricing. Cancellation and Home Assistant's own
`ConfigEntryAuthFailed` / `ConfigEntryError` still propagate.

## The tariff

`WaterTariff` (frozen, keyword only) is one year's card for one utility.
Every EUR figure is ex-VAT; `vat_rate` carries the rate and the cost engine
applies it once at the end. A Walloon module leaves it to the coordinator. A
utility that publishes VAT-inclusive figures divides by `1 + vat_rate` when
parsing (VIVAQUA does).

| Field | Meaning |
| --- | --- |
| `utility`, `region` | The extractor id and its region. The pricing branch is chosen on `region`. |
| `valid_from`, `valid_until` | The card's window. 1 January to 31 December by default; a rate that took effect later in the year moves `valid_from` (INASEP, AIEM). |
| `publication_label`, `source_url` | What the card calls itself and where it was read. A per-commune label ends in `(<commune id>)`; see the commune labels below. |
| `yearly_fixed_fee` | EUR/year: the Flemish vastrecht, the Walloon redevance or VIVAQUA's fixed charge. |
| `yearly_fixed_fee_per_resident_discount` | EUR/year per registered resident, the Flemish korting. 0 elsewhere. |
| `basis_eur_per_m3`, `comfort_eur_per_m3` | Flanders: the drinkwater basistarief and comforttarief. None elsewhere. |
| `linear_eur_per_m3` | Brussels: VIVAQUA's supply rate. None elsewhere. |
| `sanering_gemeentelijk_eur_per_m3`, `sanering_bovengemeentelijk_eur_per_m3` | Flanders: the municipal and supra-municipal saneringsbijdrage. VIVAQUA's sanitation rate is carried in the first. 0 where not used. |
| `cvd_eur_per_m3`, `cva_eur_per_m3`, `fse_eur_per_m3` | Wallonia: the distributor's CVD and the flat CVA and FSE. 0 elsewhere. |
| `social_intervention_first_person`, `social_intervention_per_extra_person` | Brussels: the Region's yearly intervention sociale for a household with BIM status, EUR/year for the first person and for each further one, no VAT. 0 elsewhere. |
| `vat_rate` | The rate the card gives; `const.DEFAULT_VAT_RATE` (0.06) for a card that gives none. On a Walloon card the coordinator puts the law's. |
| `printed_vat_rates` | Every rate a Walloon page prints beside the word VAT, for the live check. Not compared, and left out of `tariff_to_dict`. Empty elsewhere. |

How these become a bill is in [pricing-model.md](pricing-model.md).

Helpers in `base.py`:

- `belgian_today()`: today in `Europe/Brussels`, whatever zone the process
  clock runs in. Every extractor dates its target year with it; a container
  started without `TZ` runs on UTC and would otherwise ask for last year's
  card for the first hour of 1 January.
- `carry_prior_year_card(tariff, target_year)`: a card of the year
  before stands until 31 March of `target_year` (its `valid_until` moved there),
  so a utility that publishes late in January does not raise the
  stale-snapshot Repair on day one. Any other card, older ones
  included, is returned as it is.
- `refuse_a_dropped_commune(label, listing, commune)`: raises when the
  operator's list no longer offers a commune whose card could not be had, so
  the Repair card says to choose it again (Farys, De Watergroep).
- `vat_from_pair(label, ex_vat, with_vat)` / `vat_from_percent(label,
  percent)`: the VAT rate a card gives, from a figure and its VAT-inclusive
  twin or from a stated percentage. A pair gives the whole percentage
  that explains it to the cent, when one does. A rate of zero or less, or above 25 %,
  is a misread and raises `ExtractorError`.
- `tariff_to_dict(tariff)` / `tariff_from_dict(data)`: the card as JSON
  values with ISO dates, and back. One codec serves the coordinator's
  stored last good card, the card the running bill is held on, and the
  card archive (`scripts/archive_cards.py` writes rows with it and the
  coordinator reads them back). `tariff_from_dict` ignores keys the
  dataclass has no field for, so a row can carry its own metadata, such
  as the archive's `_seen_on`, and raises `ValueError` for a text that is
  no string or a rate or fee that is no finite number: `json.loads` takes
  `NaN`, `Infinity` and an integer no float holds.
- `relabel_with_human_commune(tariff, commune_id=..., commune_label=...)`:
  swaps the `(<commune id>)` in `publication_label` for the label the user
  picked (`CONF_COMMUNE_LABEL`), since Farys's ids are numbers and De
  Watergroep's are GUIDs. The coordinator applies it to every fetched
  per-commune card and to a per-commune card read from the archive.

## The registry

`providers/__init__.py` lists the modules in `_MODULE_NAMES`. Its order is
the order of the manual picker in the setup flow: VIVAQUA, then the six
Flemish operators, then the ten Walloon ones. The registry is built on
the first call to `get(utility_id)` or `all_extractors()` by importing each
module and keying its `EXTRACTOR` on its `id`; importing the package alone
pulls in no extractor, so a stdlib-only script such as
`scripts/refresh_postcodes.py` can import `_postcodes` without aiohttp,
BeautifulSoup or pdfplumber. `get` raises `ExtractorError` for an unknown
id. Importing the modules is blocking work (it also reads `manifest.json`
for the User-Agent), so async callers in Home Assistant run
`async_load(hass)` first, which builds the registry in the executor. The
old `EXTRACTORS` dict is still served lazily for callers that import it.

`scripts/live_check.py` and `scripts/archive_cards.py` walk
`all_extractors()`, so a registered utility is live-checked and archived
without being named in either.

## Shared readers

### `_pdf.py`: HTTP and PDF

The module is a vendored subset of the electricity integration's reader.

- `fetch_text(session, url, *, timeout=20, ssl_context=None, close=False)`
  returns a body as text, sending `USER_AGENT`
  (`Home Assistant be_water_prices/<version>`).
  `ssl_context` verifies the request and its redirects against that context
  instead of the session's: inBW is the one user, with a context that also
  trusts the intermediates its server did not send until December 2026.
  Verification is never turned off. `close` sends `Connection: close`,
  which asks the server to end the connection after its answer, so that no
  later request is sent on it. De Watergroep is the one user, as such a
  request goes unanswered there. aiohttp keeps the connection when a server
  ignores the header.
- Status mapping (`_http_error`): 5xx and 429 are `TransientFetchError`,
  any other non-2xx (a 3xx that reaches the caller included) is
  `ExtractorError`. A network error or timeout is `TransientFetchError`.
- Bot checks: a firewall can send a page of its own in place of the page or
  the card asked for, under a success status, which reloads itself to let
  the visitor through ("One moment, please..."). Parsed, it read as a
  layout that changed. A web page that calls `location.reload` and names
  not a single address (`_refuse_bot_check`: no `href`, `src` or refresh
  `url` but fragments and inline data) is therefore a
  `TransientFetchError`, from the two AJAX fetchers and in place of a PDF
  or a picture too. The thinnest page of any utility held 19 addresses on
  24 December 2026. A page that turns the integration away for good
  reloads nothing. It stays the parser's to refuse and the live check
  files it, as it does a bot check that names an address, a script's for
  one, or that does not open as an HTML page.
- Size cap: `MAX_RESPONSE_BYTES` (16 MiB) for a PDF or a picture,
  `MAX_TEXT_BYTES` (2 MiB) for a page and for the text a PDF reads as,
  which Home Assistant parses itself. A declared length over the cap is
  refused, and the body is streamed and refused once it passes the cap,
  since a chunked answer declares none. Text is decoded with the declared
  charset when it names UTF-8, Latin-1, Windows-1252 or ASCII
  (`_TEXT_CODECS`, matched through `codecs.lookup`, so any spelling of
  them), and as UTF-8 otherwise, with replacement for bytes that do not
  decode: decoded as declared, punycode took time quadratic in the body,
  on the event loop. The charset and the media type an error names are
  read off the first 256 characters of the `Content-Type` here
  (`_text_codec`, `_media_type`), not through aiohttp's `charset` and
  `content_type`, which raise on some headers and hold the loop for
  seconds on others.
- Redirects: `fetch_text`, `fetch_pdf_text_layout` and
  `fetch_picture_text` ask with `allow_redirects=False` and follow up to
  `MAX_REDIRECTS` (5) hops by hand (`_get`), all within the one timeout,
  since aiohttp sends the request to a redirect's target before its
  caller can look at it. Each Location is checked before anything is sent
  to it (`_redirect_target`): it is refused when it is not http or https,
  drops from https, leaves the requested site (the last two labels of the
  host), or is an address literal outside the public internet (private,
  loopback, link-local, reserved, shared, unspecified or multicast), and
  so is a sixth hop. The target is logged at debug level only, since it
  can be an address only the Home Assistant host can see. A redirect that
  stayed on the site but landed on its home page (the bare language root
  included) from a deeper page, or on a not-found page, is refused as a
  page that moved or was removed:
  VIVAQUA sends a removed page to "/" and AGSO Knokke-Heist to
  "/pagenotfound", both answering 200, which the parser would otherwise
  have failed on as a layout change. The two AJAX fetchers that send a
  commune (De Watergroep's cookie, Farys's form field) do their own request
  with `allow_redirects=False` and follow none, so the commune never
  travels to wherever a redirect points, and a redirect fails them
  (`tests/test_ajax_redirects.py`; the others are in
  `tests/test_fetch_redirects.py`).
- `fetch_pdf_text_layout(session, url)` downloads a card (30 s), checks
  the `%PDF` signature after stripping a BOM or leading blank lines, and
  renders it with `extract_pdf_text_layout`. An answer that is no PDF is
  refused naming its media type, never quoting its bytes.
- Inflate guard: `guard_pdf_streams(payload)` in `_pdf_guard.py`, a
  module of the standard library alone, inflates every stream with a
  bounded decompressor and refuses a card whose streams would inflate past
  `MAX_INFLATED_BYTES` (64 MiB) in total, an encrypted card, a stream that
  names more than one filter or a filter chain, a filter other than Flate
  or JPEG (`DCTDecode`), whose name the message cuts to 32 characters,
  and a filter given by reference. It is a text
  pass over the bytes and only refuses the shapes it can see. The reader
  child runs it, before pdfplumber is imported, under the child's memory
  and time limits: its regular expressions hold the interpreter while they
  scan, a single scan of a crafted 16 MiB card for seconds, and run in Home
  Assistant's process they stalled the event loop for as long. Its loops
  are bounded too: every one (stream keywords, the walk back to "N G
  obj", the dictionary's brackets, strings and comments, its filter keys,
  and the calls into the decompressor) counts against `MAX_GUARD_STEPS`
  (50,000), and a card past it is refused. The water cards on file take at
  most 182 steps. Each decompressor call makes at most a chunk (64 KiB),
  and a call that fails is charged that much, so a stream that inflates
  and then breaks counts toward `MAX_INFLATED_BYTES` too.
  `_pdf.guard_pdf_streams` runs the same check in this process, a refusal
  as an `ExtractorError`, for the tests and the tools.
- The reader runs in a child process (`extract_pdf_text_layout`): the
  current interpreter started with `-P`, the PDF on stdin and its text on
  stdout, the stream guard loaded from its file by path, then pdfplumber's
  `extract_text` on each page after `dedupe_chars`. A card the guard
  refuses ends the child with `GUARD_REFUSED` and comes back as the
  guard's own message.
  It is held to `PDF_READER_MEMORY_BYTES` (256 MiB, as `RLIMIT_DATA`)
  and `PDF_READER_TIMEOUT_S` (`FETCH_BUDGET_S - 60`, so 120 s), with
  `PYTHONMALLOC=malloc` because the mimalloc arena Home Assistant OS
  exports would count against the limit before the reader starts. The
  child's stderr goes to the null device except for one line naming the
  exception, so no page text and no pdfminer warnings reach Home
  Assistant. A timeout, a signal, a non-zero exit or an empty text layer
  is an `ExtractorError`.
- `fetch_picture_text(session, url, archived)` returns the text of a card
  published as a picture (AIEC's). A text already in the memo is served as
  it is; with a picture reader installed (`read_pictures_through(reader)`,
  which the card archiver does where Tesseract is installed) the picture
  is downloaded under the guards above (30 s, the size cap, the redirect
  checks, a JPEG or PNG signature) and handed to `reader(url, payload)`, a
  reader failure becoming an `ExtractorError`; without one, which is
  always the case in Home Assistant, `archived()` gives the archive's
  reading or None. `reads_pictures()` says whether a reader is installed,
  and `note_unread_picture(message)` reports a refused reading to whoever
  installed `collect_unread_pictures(store)`.
- `memoise_text_fetches(store)`: inside the block, a page read twice is
  served from `store`, keyed by URL, a rendered PDF by `"layout\0<url>"`
  and a picture's text by `"ocr\0<url>"`. A provider that asks one
  endpoint for several answers puts what it asked for in the key through
  `memoised_text` (De Watergroep adds `#dwg_l=<commune>`, Farys
  `#municipality=<id>`). The card archiver and the live check install it;
  Home Assistant never does.
- `render_through(hook)`: inside the block, every PDF render is handed to
  `hook(variant, url, payload, render)`, which the archiver and both checks
  use to skip rendering a card whose bytes they already hold.
  `render_pdf(variant, url, payload, render)` is the entry point; a
  provider that obtains PDF bytes some other way must call it, or the hook
  never sees the card.
- Parsing helpers: `to_float` (comma or dot decimals, the space family as
  thousands separators, `ExtractorError` on a non-finite number),
  `fold_accents`, `stated_card_year` (the year a Dutch card says it
  applies from, "Geldig vanaf 1 januari" or "tarieven per 1 januari", used
  by Water-link and Aquaduin to refuse a link pointing at another year's
  card), `error_text`, an exception message that is never empty, and
  `first_line(text, limit=200)`, its first line cut short. A provider that
  logs text a page or card carries, a value or a failure it recovers from,
  quotes it through `first_line` (`first_line(error_text(err))` for an
  exception), since a page can make it as long as itself: Farys's period
  value and Aquaduin's and Water-link's off-site links were each logged a
  megabyte long on every fetch.

### `_archive.py`: the card archive

`archived_row(session, utility, commune, month)` reads one row of the
card archive (see [data-sources.md](data-sources.md#the-card-archive)),
raising `TransientFetchError` when the archive could not be asked and
returning None for a month it does not hold or a body that is not a row.
A body past `MAX_ROW_CHARS` or `MAX_ROW_BRACKETS` is not parsed at all,
and a row is parsed in a worker thread.
`archived_law_vat(session)` reads the VAT rates the law sets on water from
`law.json`, by the first day of their month (`law_vat`), and raises when the
file cannot be had or any of it does not read (`vat_table`, which also reads
the coordinator's stored copy); `rate_on(rates, day)` is the
rate of a day's month, or of the last month before it.
`archived_picture_text(session, utility, url, today)` gives the text the
archive's OCR read off the picture at `url`: the newest row of the
utility's default card, walking back up to `ARCHIVE_MONTHS_BACK` (12)
months, and the text of its `ocr` source of that URL, fetched only from
`texts/<sha256>.txt` and only kept when its SHA-256 is its name.
`archive_reads(enabled)` states the entry's `card_archive` option for a
block; the coordinator wraps every fetch in it, and with it off the
picture's text is never asked for.

### `_card_figures.py`: the tariff a card's figures agree on

`read_figures(text, *, label)` finds the one CVD, CVA and Fonds social,
all among the numbers in `text`, whose ten derived figures (`derived`: the
redevance and the three tranches, each before and after VAT, and the first
two totals with the Fonds social after VAT) are all in it at four
decimals, and raises `ExtractorError` naming the missing figures
otherwise. It looks for no label and no position, so it reads any layout
that prints those figures. Every candidate CVD is tried with every CVA and
every Fonds social, so a text offering more than `MAX_CANDIDATES` (10,000)
such tariffs is refused before any is tried; the real readings offer at
most 1,890. The texts it is tested on are what Tesseract
5.5 read off AIEC's pictures of June 2021, January 2023, January 2026 and
April 2026 (`tests/fixtures/aiec_ocr_<date>.txt`). See
[providers/aiec.md](providers/aiec.md#the-check).

### `_html.py`: HTML

- `fetch_html` is `fetch_text` under another name.
- `parse_page(html)` is the page's BeautifulSoup tree, with the inline tags
  inside a number dropped first, so "0,0332</span><span>0" is one figure.
- `table_rows(table)` is the text of each cell of each row of a table, and
  `own_text(tag)` the text of any tag, both without the tags of the same name
  nested in it. A tag left unclosed holds all that follow it: read a run of
  them through these, as `get_text` on each in turn takes the square or the
  cube of the page's length.
- `fetch_and_parse(session, url, parser, *args, **kwargs)` fetches a page
  and runs `parser(html, *args, **kwargs)` in a worker thread, so
  BeautifulSoup does not block the event loop. Every HTML extractor goes
  through it.
- `extract_amounts(text)` returns every euro amount in document order,
  "€ 12,34" and "12,34 €" alike, a space-grouped thousand as one amount, a
  minus against the sign or the number as a negative, and a figure that
  both patterns find once. Dot-grouped thousands are left alone because
  SWDE prints "€ 2.748" with a dot decimal.
- `dropdown_options(html, value)` yields the value and the text of each
  `<option>` whose attributes `value` matches, its first group being the
  value: De Watergroep's and Farys's commune lists. Each tag is read up to
  its own `>` or the next `<`, whichever comes first, so a page of tags
  left open costs what it is long.
- `first_href(html, value)` returns the first href whose value `value`
  matches from its start, as matched: the PDF links Water-link and
  Aquaduin read off their pages. Each value is read once, so a long one
  costs what it is long.

### `_flanders.py`: the Flemish builder

`build_flanders_tariff(utility_id=, year=, publication_label=, source_url=,
basis=, comfort=, vastrecht=, korting=, vat_rate=, sanering_gemeentelijk=0.0,
sanering_bovengemeentelijk=0.0)` builds every Flemish card. It takes the
vastrecht and the korting per resident the card prints, the three legs
added up, and the VAT rate the vastrecht and its VAT-inclusive twin give, dates the card 1 January to 31 December of `year`, and refuses
a basis or comfort rate of zero or less or outside 0.5 to 20 EUR/m³, a
vastrecht outside 20 to 500 EUR a year, a korting of zero or less or above
the vastrecht, and a negative sanering. `leg_total` adds up the legs of a
fixed charge and holds them to the total where the card prints one
(Pidpa, Water-link, AGSO Knokke).
A sanering of zero is allowed: Aquaduin folds its sanering into the basis,
and a commune can levy none. The check that the comforttarief is twice the
basistarief is each parser's own, since the builder cannot tell a right
pair from a pair that is a decimal out together; De Watergroep derives
its comfort rate as twice the basis.

### `_walloon_simple.py`: the Walloon helpers

Shared by every Walloon extractor. The small intercommunales IEG and AIEM
are built whole with
`build_extractor(utility_id=, label=, source_url=,
publication_label_prefix=, heading=None)`, which wires `fetch_tariff` and
`parse_tariff`. IDEN and CIESAC read their three-field card with
`_webdev_card.parse_card`. The others parse their own page and use the
pieces:

- `read_card(page, heading=None, year=None)`: the figures a prose page's
  `page_text(html)` bills today and the days that date them, a `Card(cvd, cva,
  fse, year, since)`. Each figure is read by itself, under the labels the pages
  print it under, "actuelle du CVD" (AIEM), "distribution (CVD)" (Callmepower,
  INASEP, inBW) and "CVD : Coût Vérité de Distribution" (IEG) for the CVD. A
  page can show the next one beside it: on its line ("2,87 € depuis le ...,
  3,05 € à partir du ..."), on a line of its own or in a card of its own. An
  amount behind the name of another figure ("(assainissement 2,90 € à partir du
  ...)") is that one's. Each amount runs from the day beside it, or from the
  day its card is headed with when that is later; a day it ends ("jusqu'au
  ...", "au 31 décembre 2026") is none it runs from, nor is one with a mere "du"
  and no "au ..." or "jusqu'au ..." right behind it ("arrêté du 5 décembre
  2026"). Of them the one whose day came last is taken, or the first to come when
  none has. Of two that run from one day it is the one whose own day came last.
  When that does not settle it either, or a dearer one on the card has no day of
  its own ("en 2027", "dès l'année prochaine"), nothing tells the next one from
  the current one and the page is refused. A sentence on a figure to come has no
  such label and changes nothing. `heading` is the operator's own way to head a
  card (`TARIFS_RE`, "Tarifs YYYY" with its capital, for INASEP and inBW, which
  stands for 1 January; `ieg._HEADING_RE`; none for AIEM), and heads what
  stands within 1000 characters under it, down to the next heading.
  The newer of the CVD's day and the CVA's is `since`, the day the card runs
  from. `year` is its year, or without such a day the one of the heading or of
  a 1 January beside a figure, then what `detect_published_year` finds, then
  None. A day more than a year away dates nothing.
- `in_force(cards, year=None)` and `near_today(day)`: of cards led by the day
  they run from, the one whose day came last or the first to come, and
  whether a day is within a year of today. CILE's columns go through both.
- `parse_cvd(text, card)`: the CVD of the `card`, or on a page that prints
  none under a label the largest "CVD ... N €" inside the plausibility window
  (1.5 to 6.0 EUR/m³) that is not the CVA the page prints. Nothing plausible is
  an `ExtractorError`.
- `card_label(prefix, year)`: the publication label, "(page states no
  year)" added when the year is None and `build_tariff` takes the clock's.
- `detect_published_year(text, today=None)`: the tariff year a page
  states anywhere, "Tarifs YYYY" first, then the 1st of January ("1er
  janvier YYYY", "01 janvier YYYY", "01/01/YYYY"), then "en YYYY",
  only years within one of today counting, and the current year winning
  over a neighbour the page also names. None when the page states none.
- `spge_components(cva=, fse=, label=)`: the CVA and FSE a card is priced
  on, the ones its page printed. A figure not printed (`None`) fails the
  fetch, and so does one outside its window, 1 to 10 EUR/m³ for the CVA
  and 0,01 to 0,2 for the FSE, which is what a decimal place out or one
  label's number read for the other looks like.
- `printed_vat_rates(text)`: every VAT rate a Walloon page prints ("TVA :
  6 %", "TVA de 6%", "HTVA 6%", "6 % TVA", SWDE's "VAT ... 6 %" and "TVA ...
  s'élève à 6 %"), a fee's included, or none. Nothing is billed at them: the
  live check wants the law's rate among them. `_webdev_card.py` (CIESAC and
  IDEN) does not use it: those tariff pages never named VAT, and are refused
  once they do.
- `build_tariff(utility_id=, cvd=, source_url=, publication_label=, year=,
  cva=, fse=, printed_vat=, valid_from=None)`: refuses a CVD outside the window, sets the
  redevance to `20 x CVD + 30 x CVA`, dates the card from `valid_from` or
  1 January to 31 December, and passes it through `carry_prior_year_card`.

### `_postcodes.py`: the postcode resolver

Pure, with no imports beyond `re`. `resolve_candidates(postcode)` returns
every utility that may serve a four-digit postcode: one for most, two for
the postcodes split between De Watergroep and Farys at street level
(`_SPLIT_POSTCODES`), none for one it cannot place. `resolve` returns the
first candidate. Brussels and Flanders are range rules with carve-outs
(Water-link's districts and ring communes, AGSO Knokke-Heist, Aquaduin,
De Watergroep's postcodes inside the Farys block and Farys's inside De
Watergroep's, and `_SECONDARY_POSTCODES`). Wallonia is the `_PER_POSTCODE`
table, generated by `scripts/refresh_postcodes.py` from the ZDE map; a
postcode a régie communale serves is absent, Saint-Léger's 6747 aside, so
the user picks by hand instead of being sent to SWDE. Details in [data-sources.md](data-sources.md)
and [config-flow.md](config-flow.md).

### Commune labels and redaction

A per-commune card names its commune in `publication_label`, and Pidpa's
`source_url` ends in the commune's slug. What leaves the integration is
scrubbed in `_redact.py`:

- `sensitive_tokens(entry)`: the commune id and label from the entry's data
  and options, longest first. The postcode is left out on purpose: four
  digits would match years and dates.
- `scrub_tokens(value, tokens, placeholder)`: replaces them throughout a
  string, dict or list. The coordinator scrubs a fetch error with it before
  logging it or storing it as `last_error`, and again for the Repair card;
  the sensors scrub `last_error`, and diagnostics scrubs the entry and the
  snapshot.
- `source_url_without_commune(source_url, commune)`: redacts the commune
  from the URL, for the `source_url` attribute and the device's
  configuration URL.
- `gate_without_commune(gate)`: redacts the commune term of the price
  backfill's gate for diagnostics, whatever commune it names, since the
  gate can outlive a change of commune.

The sensors also drop a trailing parenthesis from `publication_label` when
it names the commune, so a provider should put the commune there, as
`(<commune id>)`, and nowhere else in the label.

## Conventions

- Read what is really there. A figure the page does not print is an
  `ExtractorError`, never a zero and never a guess; a row a commune page
  always carries and this one lacks is a parser problem.
- Figures as the page prints them, converted to EUR ex-VAT.
- Date the card from what the page states where it states a year
  (`detect_published_year`, `stated_card_year`), and say so in the label
  where it does not (SWDE's "(page states no year)").
- Serve last year's card through `carry_prior_year_card` when this year's
  is not up yet, and only then: a utility with a card or a page per year
  goes through `newest_published`.
- Anchor on labels rather than positions, bound every regex gap, and check
  what can be checked on the card itself: the VMM comfort rule, VIVAQUA's
  supply plus sanitation against its total, the CVA and FSE against the
  constants.
- A URL read off a page decides what is fetched next, so pin it to the
  utility's site over https before following it (Aquaduin's and
  Water-link's PDF links).

## Adding a utility

The README's "Adding another utility" paragraph gives the outline: a new
module under `providers/`, registered in `providers/__init__.py`, the
postcode resolver extended, and a fixture-based unit test. In full:

1. Write `providers/<id>.py` with a pure parser and an `EXTRACTOR`.
   Build the card with `build_flanders_tariff` or the `_walloon_simple`
   helpers for those regions. SWDE is the reference for a single HTML page
   (`fetch_and_parse`, a heading walk, `spge_components`, `build_tariff`;
   see [providers/swde.md](providers/swde.md)). Aquaduin is the reference
   for a PDF (the link discovered on a page and pinned to the site,
   `fetch_pdf_text_layout`, `stated_card_year`, the prior-year fallback;
   see [providers/aquaduin.md](providers/aquaduin.md)).
2. Append the module name to `_MODULE_NAMES` in its region's group, since
   that order is the picker's, and update the counts in the comment above
   it. Add the id, label and region to `_EXPECTED` in
   `tests/test_extractor_registry.py`, which fails on a registry that
   differs from it.
3. Map its postcodes. A Flemish or Brussels utility gets a rule or a
   carve-out in `_postcodes.py`. A Walloon one gets its ZDE distributor
   name in `_DISTRIBUTEUR_TO_UTILITY` in `scripts/refresh_postcodes.py`,
   and the script is re-run to regenerate `_PER_POSTCODE`.
4. Commit a real publication under `tests/fixtures/`, named after the
   utility and the year (`swde_2027.html`, `aquaduin_2026.pdf`), with a
   qualifier before the year where one utility needs several
   (`farys_zaventem_2026.json`). `tests/test_fixture_hygiene.py` scans
   every fixture for personal data and credentials. Write
   `tests/test_<id>.py` against it with `fixture_html` or `fixture_bytes`
   from `tests/__init__.py`, pinning every figure read and the refusals.
5. Add a `FixtureCheck` to `CHECKS` in `scripts/fixture_drift.py`, pairing
   the fixture's parse with the live fetch, so the weekly drift check
   compares the two.
6. For a utility with communes, set `fetch_for_commune`, `list_communes`
   and, where postcodes are billed off the default commune,
   `commune_for_postcode`, and give it a floor in `MIN_COMMUNES` in
   `scripts/live_check.py`; `tests/test_live_check.py` requires a floor
   for every lister and for nothing else. A commune list that carries
   communes the operator does not serve gets a blocklist in
   `_phantom_blocklists.py`, as Farys's and Pidpa's do.
7. If GitHub's runners cannot reach the utility, add it to `CI_BLOCKED` in
   both scripts: keyed by extractor id in `live_check.py` and by check
   label in `fixture_drift.py`. Tests require each key to name a real
   extractor or check. The skip only applies where `GITHUB_ACTIONS` is
   set.
8. Add the utility to the README's "Supported utilities" table, to the
   postcode table where it changes, and to the utility dropdown of
   `.github/ISSUE_TEMPLATE/bug_report.yml`, and write its page under
   `docs/providers/`.

The tests and both scripts are described in
[ci-and-testing.md](ci-and-testing.md).
