# CI and testing

The checks a change has to pass, the scheduled workflows that watch the
utilities, and the card archive. The commands are in the project
[README](../README.md#development).

## Running the checks

```bash
scripts/install_dev.sh    # requirements-dev.txt under HA's constraints
scripts/install_requirements.sh newest   # or floor
ruff check .
ruff format --check .
mypy --strict custom_components/be_water_prices
mypy --strict scripts
pytest tests/
python scripts/live_check.py    # hits real utility endpoints
```

`requirements-dev.txt` pins every tool and the Home Assistant release
`hacs.json` declares as the floor (`homeassistant==2026.2.3` with
`pytest-homeassistant-custom-component==0.13.316`); the workflows that need
only a few of these install them by name with `pip -c requirements-dev.txt`,
so each version is written once.

The integration's own requirements (pdfplumber, beautifulsoup4) are not in
it, since an installation does not pin them either. Home Assistant installs
a requirement only when no installed release meets the manifest, with `uv
pip install --upgrade <requirement> --constraint package_constraints.txt`,
so a new installation reads its cards with the newest release the manifest
allows and an older one keeps what it had, down to the floor
(`pdfplumber>=0.11.9`). `scripts/install_requirements.sh` installs them the
same way, `newest` as the manifest writes them under the constraints of the
Home Assistant installed, if any, `floor` at each `>=`. `test.yml` runs the
suite on both, daily as well as on a push, so a release of a reader is met
the day it reaches installations; the live check, the fixture drift check
and the card archive read with the newest. While pypdf 7.2 broke every Mega
card in the gas and electricity integrations, their CI still read with
pinned versions and stayed green.

`scripts/gate.sh` runs the same checks against a snapshot of HEAD: it adds
a throwaway git worktree under `tmp/gate/`, so editing the real tree while
it runs cannot reach it and what is checked is exactly what a push would
publish. The quick checks (ruff, ruff format, both mypy runs, and
actionlint over `.github/workflows/*.yml` when a binary sits at
`tmp/actionlint`) start beside pytest, one core each. pytest itself runs
on one core, as `test.yml` runs it: spread over a Raspberry Pi's cores,
the Pidpa card renders ran past the 30 second test timeout. The two mypy
runs keep their caches under `tmp/mypy_strict` and `tmp/mypy_scripts`.
`GATE_PYTHON` names the interpreter, else `.venv/bin/python`; arguments
are passed to pytest (`scripts/gate.sh tests/test_pidpa.py`). The
integration's requirements are first brought to the newest, and the suite
runs on them and then on their floor, kept in `tmp/floor` and installed
again only when the manifest, `requirements-dev.txt` or the interpreter
changes (`scripts/gate_pytest.sh`).

With `GATE_REMOTE=<host>` pytest runs on that host instead, on the same
commit shipped with `git archive`, and the quick checks stay local. The host
needs a venv at `~/water_gate/.venv` with pip, which the gate refreshes with
`scripts/install_dev.sh` when `requirements-dev.txt` or that script
changes, keeps the floor in `~/water_gate/floor`, and needs Tesseract with
its French data for the AIEC picture tests. A host that does not answer,
or drops mid-run, gets the suite run locally instead.

pytest gets 45 minutes, more than twice the suite's two runs on one core of
a Raspberry Pi, under `timeout` on the host it runs on, so a suite that
hangs is stopped there and fails the gate with a line saying so, rather
than holding it for good.

## The test suite

`pyproject.toml` runs pytest on `tests/` only (a repo copy kept under
`tmp/` carries its own conftest), with `asyncio_mode = "auto"` and a 30
second per-test timeout, so a parser loop that stops advancing fails its
test instead of hanging the job. A test that may be the first of its module
to lay out the Pidpa card has 120 seconds, as has the one reading every card
twice in `test_pdf.py`: the card took 25 s of CPU and 51 on the clock on a
busy Raspberry Pi 4, and a render that timed out was not cached, so each test
after it in the module timed out too. mypy is strict on the integration and on
`scripts/`; `tests.*` is left out on purpose, since the suite drives error
paths with partial stubs and wrong inputs.

`tests/conftest.py` sets up three autouse fixtures:

- `_card_archive_holds_nothing` replaces `coordinator._archived_row`,
  `providers._archive.archived_row` and `coordinator.archived_law_vat`, so
  neither a failing refresh, nor AIEC asking for its picture's reading, nor a
  Walloon entry asking for the VAT rate reaches GitHub; only the tests of
  those paths answer it.
- `auto_enable_custom_integrations` loads the custom integration for every
  test. It pulls `hass` in for the pure parser tests too, which is what
  sets up their event loop.
- `_force_brussels_timezone` sets Home Assistant's zone to
  Europe/Brussels for every test. The harness starts in US/Pacific, which
  hides year and month boundary bugs and flips date comparisons in the
  hours where the UTC date is a day ahead.

`tests/recorder/` holds the tests that drive Home Assistant's own
statistics compiler on a real recorder database. `recorder_mock` has to be
set up before `hass`, so `tests/recorder/conftest.py` overrides the two
fixtures that request `hass` with no-ops, and each test there sets the
zone itself. The same conftest times those tests out with pytest-timeout's
thread method, which ends the process, keeping the seconds a test asks
for: stopped by a signal while a worker thread waited on the recorder, a
test hung in its teardown, where Home Assistant's executor waits on a
clock the test froze, and again at exit. `test_a_renamed_meter_keeps_its_year`
takes 16 s of CPU on a Raspberry Pi 4 and has 120.

The parsers are tested against real 2026 publications under
`tests/fixtures/` (HTML pages, the Farys AJAX answers as JSON, and the
Aquaduin, Pidpa and Water-link PDFs), named after the utility, the commune
where the page is a commune's, and the year. `tests/__init__.py` provides
`fixture_html` and `fixture_bytes`. Refresh a fixture with the utility's
current page or PDF to run the parser against new data; the weekly drift
check below says when one is due.

## The workflows

Each workflow grants its job token only the permissions it uses.

Every action they use is pinned to a commit, with the release or the
branch it was taken from in a comment beside it: a tag or a branch is
whatever its repository makes it next, and the archive's push job holds a
token that writes the cards repository (`tests/test_workflows.py`). To move one,
look up the commit the new tag names (`gh api
repos/OWNER/REPO/commits/TAG --jq .sha`) and change the hash and its
comment together. The pins stop at the action: hacs runs the
`ghcr.io/hacs/action:main` image and hassfest the untagged
`ghcr.io/home-assistant/hassfest`, which their repositories move, so both
jobs keep a read-only token.

### test.yml

On every push to main, on pull requests, daily, by hand, and called by
`autorelease.yml`. Two jobs:

- `test` runs pytest on Python 3.13 and 3.14, each on the newest of the
  integration's requirements and on their floor, and ruff and both mypy
  runs on the newest.
  3.13 is the oldest Python the floor release of Home Assistant accepts;
  3.14 is what a current Debian or Raspberry Pi OS gives a local checkout.
  It installs Tesseract and its French data from apt, so the suite holds
  the engine the archive runs to AIEC's last two pictures
  (`tests/test_aiec_picture.py`); the job below skips that test.
- `test-current-ha` runs the suite against a recent Home Assistant
  (`HA_VERSION` 2026.12.3), on the newest of the integration's
  requirements. Home Assistant publishes its test harness,
  `pytest-homeassistant`, with each release under the same version, while
  `pytest-homeassistant-custom-component`, which the job above uses, stops
  at 2026.10, so the tests take the harness's helpers from
  `tests/harness.py`, which imports them from whichever is installed. It
  runs no type check: 2026.11 types its schemas with probatio, which the
  integration is not written against yet.

Both jobs install the harness under their Home Assistant's own package
constraints file, fetched from core at that release's tag, as an
installation resolves it (`scripts/install_dev.sh` for the pinned release,
which the gate's remote venv and a local checkout use too). A plain `pip install` takes
whatever Home Assistant's loose requirements allow:
`home-assistant-bluetooth` asks for `habluetooth>=4.0`, and habluetooth 10,
released in December 2026, has no `habluetooth.util.recover_adapter` for
the harness's autouse bluetooth fixture to patch, so every test errored at
setup on 2026.11.3.

Each job stops after 15 minutes (a run takes about three). A newer commit
cancels the run it replaces; the group carries the calling workflow's
name, so a plain push never cancels the suite a release is waiting on.

### validate.yml

HACS validation and hassfest on every push to main, on pull requests, by
hand and daily at 06:37 UTC, off the hour: the start of the hour is where
GitHub sheds scheduled runs first, which took the electricity
integration's 06:00 runs on 2026-08-27 with no run created at all.

### autorelease.yml

A version bump in `manifest.json` releases itself (it can also be started
by hand). The release job waits on three gates: the test suite through
`test.yml`, HACS and hassfest. It then tags the version and publishes the
release with `be_water_prices.zip`. `hacs.json` names that zip with
`zip_release`, so HACS and the Marketplace install it rather than the
archive of the tag, and it is also the file the README's manual install
downloads. A symbolic link anywhere from `custom_components` down fails
the zip step first: zip stores what a link points at, a folder's files
included, so a link to the runner's temp folder, where the checkout keeps
the job's write token, would ship the token to every installation, and
the repository holds no link there (`tests/test_workflows.py`).

A release counts only once it is published with the zip: `gh release
create` makes a draft first and publishes it after the upload, so a draft
a dead run left would otherwise pass for the release. A stray draft is
dropped before each of five attempts (10, 30, 60 and 120 seconds apart),
keeping the tag, and an attempt that died after publishing counts as
success. The notes start at the highest older tag by version sort, since
GitHub guessed the previous release wrong for v0.7.3 and v0.7.4. Runs are
serialised per ref without cancelling one in progress, so two bumps in a
row are released one after the other.

### live_check.yml

Daily at 06:11 UTC, after the card archive whose texts it reads, and by
hand. It runs `scripts/live_check.py`, which fetches every registered
extractor's real publication and checks the card it parses (region,
a fee between 5 and 500 EUR a year, at least one volumetric rate between
0.5 and 20 EUR/m³, a `valid_from` year next to today's, and on the
Brussels card the intervention sociale, which the fetch leaves off rather
than failing when its page cannot be read). The commune
lists of De Watergroep, Farys, Pidpa and Water-link are a row each: an
error, or fewer communes than the floor in `MIN_COMMUNES`, fails it,
since the config flow drops the commune selector when that list fails
and a new entry is then billed on the operator's default commune.

Before the check, the runner resolves names through nsec.arnor.org over
DNS-over-TLS, as the electricity and gas checks do: Fluvius's nameservers
never answer a GitHub runner, whichever resolver asks, and the same from a
utility would read as a dead host. If nsec.arnor.org cannot resolve Farys
and SWDE, the runner's own resolver is put back.

A row sets the Flemish cards side by side (`_check_flanders_fixed`): each
card is billed on the vastrecht and korting it prints, so one that misread
either fails it against the others (by more than a cent), the cards of one
year compared with each other.

A row sets the Walloon cards side by side (`_check_spge`): each card
is priced on the CVA and FSE its page prints, so the row fails when the
cards of one year disagree on the CVA (by more than 0.005) or the FSE
(0.001), which is what catches a page that misread or lags on its figure.
See [pricing-model.md](pricing-model.md).

A last row holds every card to the VAT rate the law sets on water
(`_check_vat`), read afresh from the European Commission's database
(`scripts/water_vat.py`). A Flemish card and VIVAQUA's are compared on the
rate they are billed at; a Walloon card, billed at the law's, on the rates
its page prints, water's having to be among them. CIESAC's and IDEN's pages
print none and pass so (`PRINT_NO_VAT`); another page that stops printing one
fails. So do `DEFAULT_VAT_RATE` once the law moves away from it and, with
`--texts`, the archive's `law.json` when it gives another rate for today,
cannot be read or is two months behind. Without an answer from the database
the rest is held to `DEFAULT_VAT_RATE`: the row still fails on what that
finds or when the database refused, and is transient when it was only down.

The exit code is a bitmask: 1 for a real failure (a parse or shape error,
an HTTP 4xx, a redirect off the site or to a moved page, a fetch past
`FETCH_BUDGET_S`), 2 for a transient one (a timeout, a reset connection,
HTTP 5xx or 429, a bot check in place of the page). A fetch that
takes longer than the 180 second budget, parse included, is a real failure
rather than a transient one, since that is exactly the failure users see:
the integration gives up on the same budget and keeps its held card. The
workflow tries up to five times (10, 30, 60 and 120 seconds apart), latches
the worst result across attempts, and is cleared only by one fully green
attempt. Only a real failure opens or updates the issue labelled
`live-check` (`[live-check] water extractor broken`); a report that never
got written (the script crashed) becomes an issue that says so, with the
traceback left in the run log.

The report's table shows each line of a row's detail as a code span of its
own, the lines apart on a `<br>` (`code_spans` in `scripts/issue_text.py`,
which the fixture drift check shares). A detail can quote what a utility
serves, a cell off its card or an address off its pages, and inside a code
span GitHub renders no mention, link, image or issue reference. The detail
loses its backticks, which would close a span, and its pipes keep their
escape.

A detail can also hold half a surrogate pair: aiohttp reads a header byte
that is not UTF-8 as one, and a redirect to a moved page names its path
whole. Printed to a strict stream it raised once every check had run, and
the workflow filed a crash in place of the failure. The live check, the
drift check and the card archive print it as an escape (`escape_stdout` in
`scripts/issue_text.py`), so the report stays UTF-8 and the same bytes on
every run (`test_main_prints_a_detail_utf8_cannot_carry_as_an_escape`).

The check runs in a job with a read-only token and no credentials in its
checkout (`persist-credentials: false`), since it runs the extractors'
parsers on whatever the utilities serve; it hands the failing report over
as an artifact to a second job, `file`, which alone can write issues and
runs only `file_ci_issue.sh`, on a report downloaded into a folder of its
own. The spans are not what the issue rests on: posted as markdown by the
job that writes issues, a report the check job was made to write could
mention, link and embed as the bot. The `file` job posts it inside a code
block it builds itself, with tr and sed and no code of the repository: the
report's CRs go, since a CR ends a line, and every line is indented four
spaces, past the three a closing fence may have, so no line of it closes
the block. The tables therefore show as plain text in the issue
(`test_the_report_is_posted_in_a_code_block_it_cannot_close`, which covers
the drift check's issue too). The concurrency group lets a newer run
replace one still going, so the same issue is not filed twice.

### fixture_drift.yml

Sundays at 06:30 UTC, and by hand. `scripts/fixture_drift.py` parses each
utility's live publication and diffs the result against the parser's
output on the committed fixture. A tariff field that drifted by more than
the threshold (rates above 0.001 EUR/m³, fees above 0.01 EUR a year) opens
or updates the issue labelled `fixture-drift` (`[fixture-drift] water
fixtures need refresh`), the drifted fields being the fingerprint. This
catches silent rate drift that the live check misses. It only sees the
fields read off a page, so it cannot notice a move in a constant; the
figures a whole region shares are read off the pages and show up here
like any other. A run where a utility was unreachable on a
blip exits 2: it neither files an issue nor comments "drift cleared" on
one it did not recheck, and says so in the step summary. A clean run
comments "drift cleared" on an open issue but never closes it. A live
fetch past the 180 second budget is an error, as in the live check. As
there, the check runs without a token that can write, and a second job,
`file`, files the issue or the comment from the report it hands over. An
error or a skip in the report quotes what the utility answered, a server's
reason phrase, a page's text or a crash's whole traceback, so each is
written as code the way the live check writes a detail, every line a span
of its own on the item's one line: the fingerprint takes that line for the
utility, and no line of a traceback can pass for an item of its own
(`test_what_a_utility_serves_reaches_the_issue_as_code`). The `file` job
posts the report in a code block of its own making, as the live check's
does.

### archive_cards.yml

Daily at 05:23 UTC; see [The card archive](#the-card-archive) below.

### Issues filed by CI

Every workflow files through `scripts/file_ci_issue.sh`: one open issue
per problem, found by its label (never by a title substring), with a
fingerprint of what failed in a marker comment. When the open issue's
latest post carries the same fingerprint and is younger than the cooldown
(seven days), the run posts nothing, so a utility that stays broken gets
one comment a week and a failure that changes shape is posted at once.
Only the bot's own posts count (gh names it `app/github-actions` as an
issue's author and `github-actions` as a comment's), since anyone can
comment and a comment repeating the last marker kept the same failure
quiet for another week; and only the last marker of a post, the one the
script writes, since a report can quote one.

GitHub refuses a text over 65,536 characters, so the script cuts one at
62,000 bytes, closes the code block the cut left open and says that the
rest is in the run. The fingerprint, when no file is named for it, is that
of the whole text.

### Runner limits

Water-link's CDN answers HTTP 403 to GitHub's runner addresses. The live
check, the drift check and the archive skip it on a runner (`CI_BLOCKED`
in `scripts/live_check.py`, keyed on `GITHUB_ACTIONS`), so a local run
from a residential address does check it.

Both checks read the card archive's texts when given one
(`--texts tmp/cards/water`, which the workflows pass after cloning the
cards repository): a PDF whose bytes the archive already holds is
downloaded and parsed as before, but its text is taken from the archive
instead of being rendered again, and the report ends with how many were
served that way.

The readers in `providers/_pdf.py` carry three seams for scripts that
walk every utility in one go, all off in Home Assistant itself: a text
memo (`memoise_text_fetches`) that serves a page, a rendered PDF or a
picture's text read twice in one walk from memory, a render hook
(`render_through`) that is handed the bytes of every downloaded PDF before
it is rendered, so a caller can skip the render of a card it has already
seen or keep the bytes, and a picture reader (`read_pictures_through`)
that is handed a card picture's bytes and returns its text, which the
archiver installs where Tesseract is. A provider that obtains a PDF some
other way than through `fetch_pdf_text_layout` renders it with
`render_pdf`, so the hook still sees it.

## The card archive

`scripts/archive_cards.py` walks every registered utility, fetches the
tariff the integration would price on right now, once for the utility's
default and once for each commune a per-commune utility lists, and
writes what it parsed into `water/` of a clone of the cards repository
[`be_price_cards`](https://github.com/renaudallard/be_price_cards):

```bash
python scripts/archive_cards.py --out tmp/cards/water --pdfs tmp/pdfs [--only pidpa]
```

It also writes the VAT rate the law sets on water (`scripts/water_vat.py`) to
`law.json` there; a run that cannot read it prints so and stores the cards.

What the archive holds, how a month's row is written and replayed through
the current parser, and how the integration reads it back are in
[data-sources.md](data-sources.md#the-card-archive). Each PDF names the
pdfplumber release and render code (`_pdf.py` and the stream guard in
`_pdf_guard.py`) that read it, and its text is served
again only to the same, so after a reader upgrade or a render fix every
kept PDF is rendered afresh, in the walk, the replay, the live check and
the drift check (`--rerender` forces it, `--reparse` forces the replay).
Rendering every kept PDF can take longer than the walk's hour, so the workflow
asks `rerender_due` first and gives such a run's walk three hours, as a
dispatched `rerender` gets; the gas archive's first run after its render
digest moved stopped at the hour and stored nothing (5 November 2026).
A card picture (AIEC's) names the Tesseract that read it the same way, and
a Tesseract upgrade reads the kept pictures again. The readings a provider
refused, and a reading of AIEC's transcribed card that disagrees with the
transcription, are listed in the summary and, with `--ocr-failures FILE`,
written there one per line.
`--index-only` rewrites `coverage.md` and the per-utility sheets under
`coverage/` without fetching anything.

`archive_cards.yml` runs the archiver every morning at 05:23 UTC against
`water/` in the cards repository. It walks the communes of the per-commune utilities
on Sundays and the sixteen default rows a runner can reach only on the other days (the
tariffs are annual, and De Watergroep alone lists about seven hundred
communes); a manual run walks them unless its `communes` input is
unticked, and `--defaults-only` is the local equivalent. It installs
Tesseract and its French data from apt for AIEC's picture, and only this
workflow does. It uploads the PDFs and card pictures of the day to the
releases of the shared cards repository
(`water-<YYYY-MM>`, one per month the cards were seen in, deleted once it
is more than thirty-six months old and the manifest no longer points into it;
the electricity and gas integrations' releases live beside them as
`electricity-<YYYY-MM>` and `gas-<YYYY-MM>`). It then rewrites the index
and the per-utility sheets so each month links to a file that exists,
and pushes the whole `water/` tree to that repository when anything
changed, rebasing and trying again when the electricity or gas archive
pushed there first. A manual run can ask for
`--reparse` or `--rerender`. Water-link is skipped on a runner; an archive
run from a residential address stores it.

The run is seven jobs, as the electricity archive's is, so no token
shares a runner with third-party code. `walk` runs the archiver, the PDF
reader and Tesseract on whatever the utilities serve, with a read-only
token and no secret, and hands its files over as artifacts; a process it
leaves behind, or a git hook, a git config entry or a `GITHUB_ENV` line,
dies with its runner. `keep` holds the cards token and uploads the cards
with gh, jq and git alone, taking only files named as the walk names them
(`water-<YYYY-MM>/<sha256>.pdf`, `.jpg` or `.png`). `index` rewrites the
sheets with the integration's code and no token. `push` holds the cards
token, and only clones, lays the indexed files over the clone as plain
files, with any `.git` entry dropped, and pushes. It stops first when
`water/` is no longer the tree the walk started from: a row corrected by
hand in the meantime would be reverted. `token` warns of the
cards token's expiry, and `ocr` and `report` file issues with
`github.token` alone. No job can write this repository: the workflow's
own token is read only everywhere, so nothing the walk could leave behind
reaches its main, its tags or its releases. The cards token reaches git
through gh's credential helper (`gh auth git-credential`), which reads
`GH_TOKEN`, so it is on no command line and in no file, and the clones
need none, the cards repository being public. The upload and the push
need a fine-grained token with contents read and write on the cards
repository in the `BE_WATER_CARDS` secret; without it the upload says so
and the push fails the run. An upload that fails, an expired token among
them, does not hold the rows back: the cards it missed are offered again
by the next run.

Until November 2026 the archive was this repository's `archive` branch,
pushed with a `github.token` that could write the whole repository. The
branch is left as it was, for the installations that still read it, and
the walk's first run against the cards repository took its tree over,
rows moved under `cards/`: the walk does that whenever the clone holds no
`water/cards/` yet, so a run that failed before its push simply does it
again.

A run that stores nothing, a refused push or an expired token files an
issue labelled `archive-cards`, naming the job that failed, one per
problem with a comment per further failing run. The token's expiry is
announced two weeks ahead the same way, under a label of its own,
`archive-cards-token`, so the warning never lands in an open failure
thread. A card picture whose reading was refused, or disagrees with a
transcription, is filed under `archive-cards-ocr`, fingerprinted on the
list of refusals, so the same pictures failing again within the week add
nothing. A refusal quotes the utility's page, so the list sits in a code
block, its CRs gone and every line led by `- `, so that no line of it can
close the block.

### Finding a stored card by hand

Everything under
[`water/`](https://github.com/renaudallard/be_price_cards/tree/main/water)
in the cards repository is addressed by the two ids the integration uses,
which are the directory names under `cards/`: the utility (`pidpa`, `farys`, `inbw`, ...) and the
commune, as the id the integration passes to the extractor (`geel` for
Pidpa, the numeric id for Farys, the GUID for De Watergroep, the name for
Water-link), or `default` for the no-commune fetch. Browse the tree to
see them; the commune's label is inside each file.

1. **The parsed card** is one JSON per month at
   `cards/<utility>/<commune>/<YYYY-MM>.json`, for example
   [`cards/pidpa/geel/2026-09.json`](https://github.com/renaudallard/be_price_cards/blob/main/water/cards/pidpa/geel/2026-09.json).
   It holds the tariff exactly as the integration parsed it, plus
   `_seen_on` (the day it was captured), `_commune` and `_commune_label`
   for a commune row, and `_sources`: every page or document the parse
   read, each with its text file under `texts/` and, for a PDF, the digest
   of the file.
2. **The page or the PDF the parser read** is easiest through
   [`coverage.md`](https://github.com/renaudallard/be_price_cards/blob/main/water/coverage.md)
   at the top of `water/`, which names one sheet per utility under
   `coverage/`: a row per commune, a column per month. Each month cell
   carries two links: `page` opens the text of the page as it was read
   (`pdf` downloads the card from the cards repository's releases instead,
   for a card parsed from a PDF), and `json` opens the parsed row above.
   Each release's notes point at the sheets, so a file seen on the
   releases page can be named too: search that repository for the file's
   name. Behind them is `pdfs.json`, which maps a
   digest to `water-<YYYY-MM>/<digest>.pdf` in those releases; the digest
   in a JSON's `_sources` is the same key.
3. **The text the parser read** is under `texts/`, named by the digest of
   the text itself and listed in the JSON's `_sources`, for checking a
   figure against the page without fetching it again. A month whose card
   is the same as the previous month's names that month's text, so the
   same page is not stored twelve times a year.

How the integration itself reads the archive is in
[data-sources.md](data-sources.md).
