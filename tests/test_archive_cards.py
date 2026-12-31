"""scripts/archive_cards.py: the daily writer behind the repository's card archive."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from freezegun import freeze_time

from custom_components.be_water_prices.providers import _pdf
from custom_components.be_water_prices.providers._pdf import fetch_pdf_text_layout, fetch_text
from custom_components.be_water_prices.providers.base import (
    CommuneOption,
    ExtractorError,
    TransientFetchError,
    WaterExtractor,
    WaterTariff,
)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

# scripts/ is not a package, so it is added to sys.path above rather than
# imported by dotted path; mypy cannot follow that.
import archive_cards as ac  # type: ignore[import-not-found]
import card_texts  # type: ignore[import-not-found]

NOW = datetime(2026, 9, 12, 6, 0, tzinfo=UTC)
PAGE_URL = "https://acme.test/tarieven"
PDF_URL = "https://acme.test/tarieven.pdf"

Fetch = Callable[[Any], Awaitable[WaterTariff]]


class _Chunks:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
        yield self._payload


class _Response:
    status = 200
    content_length = None
    history: tuple[object, ...] = ()

    def __init__(self, payload: bytes, content_type: str) -> None:
        self.content = _Chunks(payload)
        self.headers = {"Content-Type": content_type}

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _Session:
    """Just enough of aiohttp for the readers: one canned body per URL."""

    def __init__(self, pages: dict[str, bytes]) -> None:
        self.pages = pages
        self.hits = 0

    def get(self, url: str, **_kw: Any) -> _Response:
        self.hits += 1
        payload = self.pages[url]
        kind = "application/pdf" if payload.startswith(b"%PDF") else "text/html"
        return _Response(payload, kind)


class _Offline:
    """The session the archive opens, in every test here. A real one sent
    each request a test let reach it to the resolver, through aiodns, which
    the socket guard does not stop."""

    async def __aenter__(self) -> _Offline:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    def get(self, url: str, **_kw: Any) -> Any:
        raise aiohttp.ClientConnectionError(f"offline: {url}")


async def _six_per_cent(_session: object, _first: date, last: date) -> dict[str, float]:
    return {f"{last:%Y-%m}": 0.06}


@pytest.fixture(autouse=True)
def _offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ac.aiohttp, "ClientSession", lambda *_a, **_kw: _Offline())
    monkeypatch.setattr(ac, "read_water_vat", _six_per_cent)


def _tariff(fee: float = 100.0, label: str = "Tarieven 2026") -> WaterTariff:
    return WaterTariff(
        utility="acme",
        region="flanders",
        valid_from=date(2026, 1, 1),
        valid_until=date(2026, 12, 31),
        publication_label=label,
        source_url=PAGE_URL,
        yearly_fixed_fee=fee,
        basis_eur_per_m3=2.0,
        comfort_eur_per_m3=4.0,
    )


def _extractor(
    fetch: Fetch,
    *,
    uid: str = "acme",
    communes: tuple[CommuneOption, ...] | None = None,
    fetch_for_commune: Callable[[Any, str], Awaitable[WaterTariff]] | None = None,
) -> WaterExtractor:
    async def list_communes(_session: Any) -> tuple[CommuneOption, ...]:
        assert communes is not None
        return communes

    return WaterExtractor(
        id=uid,
        label="Acme",
        region="flanders",
        fetch=fetch,
        fetch_for_commune=fetch_for_commune,
        list_communes=list_communes if communes is not None else None,
    )


def _page_fetch(session: _Session | None = None, parser: dict[str, str] | None = None) -> Fetch:
    """A fetch that reads its page through the memoised reader, as every
    real extractor does, and parses ``fee=<eur>`` out of it; a parser knob
    the test turns doubles the fee."""
    page_session = session or _Session({PAGE_URL: b"fee=100.0"})
    knobs = parser or {"version": "plain"}

    async def fetch(_session: Any) -> WaterTariff:
        text = await fetch_text(page_session, PAGE_URL)  # type: ignore[arg-type]
        fee = float(text.split("=", 1)[1]) * (2 if knobs["version"] == "doubling" else 1)
        return _tariff(fee=fee)

    return fetch


async def _no_sleep(_seconds: float) -> None:
    return None


def _row(out: Path, commune: str = "default", month: str = "2026-09") -> dict[str, Any]:
    return json.loads((out / "cards" / "acme" / commune / f"{month}.json").read_text())


async def test_a_stored_text_keeps_its_line_endings(tmp_path: Path) -> None:
    """A page with carriage returns read back with newline translation
    would be shorter than what the parser saw, and every replay would
    rewrite the row for nothing."""
    text = "line one\r\nline two\rline three"
    rel = ac._write_text(tmp_path, text)
    assert ac.read_text(tmp_path / rel) == text
    assert rel == f"texts/{hashlib.sha256(text.encode()).hexdigest()}.txt"


async def test_a_card_is_filed_under_the_month_it_was_seen_in(tmp_path: Path) -> None:
    summary = await ac.archive(
        tmp_path, extractors=[_extractor(_page_fetch())], now=NOW, sleep=_no_sleep
    )
    assert (summary.stored, summary.unchanged, summary.failed) == (1, 0, [])
    card = _row(tmp_path)
    assert card["publication_label"] == "Tarieven 2026"
    assert card["valid_from"] == "2026-01-01"
    assert card["yearly_fixed_fee"] == 100.0
    assert card["_seen_on"] == "2026-09-12"
    assert "_commune" not in card
    [source] = card["_sources"]
    assert source == {"url": PAGE_URL, "variant": "text", "text": source["text"]}
    assert source["text"].startswith("texts/")
    assert (tmp_path / source["text"]).read_text() == "fee=100.0"
    assert (tmp_path / "README.md").exists()
    assert (tmp_path / "parser.txt").exists()


async def test_the_rate_the_law_sets_is_kept_by_month(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked for from January two years back, the earliest day a bill is
    priced for, and written the same way every day: a changed file is a
    commit in the cards repository."""
    asked: list[tuple[date, date]] = []

    async def read(_session: object, first: date, last: date) -> dict[str, float]:
        asked.append((first, last))
        return {"2026-09": 0.12, "2024-01": 0.06}

    monkeypatch.setattr(ac, "read_water_vat", read)
    extractors = [_extractor(_page_fetch())]
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    assert asked == [(date(2024, 1, 1), date(2026, 9, 12))]
    written = (tmp_path / "law.json").read_bytes()
    assert json.loads(written) == {"vat": {"2024-01": 0.06, "2026-09": 0.12}}
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    assert (tmp_path / "law.json").read_bytes() == written


@pytest.mark.parametrize(
    ("error", "tries"),
    [
        (TransientFetchError("HTTP 503"), 3),
        (ExtractorError("refused"), 1),
        (RuntimeError("a bug"), 1),
    ],
)
async def test_a_law_that_cannot_be_read_leaves_the_file_and_the_cards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    tries: int,
) -> None:
    extractors = [_extractor(_page_fetch())]
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    held = (tmp_path / "law.json").read_bytes()
    calls = 0

    async def read(*_args: object) -> dict[str, float]:
        nonlocal calls
        calls += 1
        raise error

    monkeypatch.setattr(ac, "read_water_vat", read)
    summary = await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    assert (summary.unchanged, summary.failed, calls) == (1, [], tries)
    assert (tmp_path / "law.json").read_bytes() == held
    assert "the VAT rate on water was not read: " + type(error).__name__ in capsys.readouterr().out


async def test_a_shared_page_is_read_once_and_credited_to_every_row(tmp_path: Path) -> None:
    """The memo spans the run, so the second utility's parse is a memo hit;
    the hit still lands in that row's sources."""
    session = _Session({PAGE_URL: b"fee=100.0"})
    extractors = [
        _extractor(_page_fetch(session)),
        _extractor(_page_fetch(session), uid="beta"),
    ]
    summary = await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    assert summary.stored == 2
    assert session.hits == 1
    texts = {
        json.loads((tmp_path / f"cards/{u}/default/2026-09.json").read_text())["_sources"][0][
            "text"
        ]
        for u in ("acme", "beta")
    }
    assert len(texts) == 1


async def test_a_repeat_run_keeps_the_first_capture(tmp_path: Path) -> None:
    """The same parse a day later changes nothing on disk, so a quiet day
    has nothing to commit; a changed parse is a new capture."""
    session = _Session({PAGE_URL: b"fee=100.0"})
    extractors = [_extractor(_page_fetch(session))]
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    path = tmp_path / "cards/acme/default/2026-09.json"
    first = path.read_text()
    later = NOW.replace(day=13)
    summary = await ac.archive(tmp_path, extractors=extractors, now=later, sleep=_no_sleep)
    assert (summary.stored, summary.unchanged) == (0, 1)
    assert path.read_text() == first
    session.pages[PAGE_URL] = b"fee=110.0"
    summary = await ac.archive(tmp_path, extractors=extractors, now=later, sleep=_no_sleep)
    assert (summary.stored, summary.unchanged) == (1, 0)
    card = _row(tmp_path)
    assert card["yearly_fixed_fee"] == 110.0
    assert card["_seen_on"] == "2026-09-13"


async def test_a_new_month_of_the_same_card_points_at_last_months_page(tmp_path: Path) -> None:
    """A water tariff is annual: the October row of an unchanged card names
    the text September stored rather than storing the page again, and a
    changed page in November gets its own."""
    session = _Session({PAGE_URL: b"fee=100.0"})
    extractors = [_extractor(_page_fetch(session))]
    await ac.archive(tmp_path, extractors=extractors, now=NOW, sleep=_no_sleep)
    summary = await ac.archive(
        tmp_path, extractors=extractors, now=datetime(2026, 10, 3, 6, tzinfo=UTC), sleep=_no_sleep
    )
    assert (summary.stored, summary.unchanged) == (1, 0)
    assert _row(tmp_path, month="2026-10")["_sources"] == _row(tmp_path)["_sources"]
    assert len(list((tmp_path / "texts").glob("*.txt"))) == 1
    session.pages[PAGE_URL] = b"fee=110.0"
    await ac.archive(
        tmp_path, extractors=extractors, now=datetime(2026, 11, 3, 6, tzinfo=UTC), sleep=_no_sleep
    )
    assert _row(tmp_path, month="2026-11")["_sources"] != _row(tmp_path)["_sources"]
    assert len(list((tmp_path / "texts").glob("*.txt"))) == 2


async def test_transient_failures_are_retried_and_permanent_ones_are_not(tmp_path: Path) -> None:
    good = _page_fetch()
    attempts = 0

    async def flaky(session: Any) -> WaterTariff:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise TransientFetchError(f"network error fetching {PAGE_URL}: reset")
        return await good(session)

    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    summary = await ac.archive(tmp_path, extractors=[_extractor(flaky)], now=NOW, sleep=sleep)
    assert summary.stored == 1
    assert slept == [10, 30]

    async def gone(_session: Any) -> WaterTariff:
        raise ExtractorError(f"HTTP 404 fetching {PAGE_URL}")

    slept.clear()
    summary = await ac.archive(
        tmp_path, extractors=[_extractor(gone, uid="beta")], now=NOW, sleep=sleep
    )
    assert summary.stored == 0
    assert slept == []
    assert summary.failed == [f"beta/default: ExtractorError: HTTP 404 fetching {PAGE_URL}"]


async def test_every_commune_of_a_per_commune_utility_gets_its_own_row(tmp_path: Path) -> None:
    """The default fetch and each listed commune are rows of their own,
    named by the commune id and carrying its label; a listing that cannot
    be read costs the commune rows only."""
    session = _Session({PAGE_URL: b"fee=100.0"})
    asked: list[str] = []

    async def fetch_for_commune(_session: Any, commune: str) -> WaterTariff:
        asked.append(commune)
        await fetch_text(session, PAGE_URL)  # type: ignore[arg-type]
        return _tariff(fee=100.0 + float(commune), label=f"Tarieven 2026 ({commune})")

    communes = (
        CommuneOption(id="1", label="9000 - Gent"),
        CommuneOption(id="2", label="1930 - Zaventem"),
    )
    extractor = _extractor(
        _page_fetch(session), communes=communes, fetch_for_commune=fetch_for_commune
    )
    summary = await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    assert (summary.stored, summary.failed) == (3, [])
    assert asked == ["1", "2"]
    assert _row(tmp_path, "2") == {
        **_row(tmp_path, "2"),
        "_commune": "2",
        "_commune_label": "1930 - Zaventem",
        "yearly_fixed_fee": 102.0,
        "publication_label": "Tarieven 2026 (2)",
    }
    coverage = (tmp_path / "coverage/acme.md").read_text()
    assert "| commune | label | 2026-09 |" in coverage
    assert "| default |  | page json |" in coverage
    assert "| 1 | 9000 - Gent | page json |" in coverage

    async def no_listing(_session: Any) -> tuple[CommuneOption, ...]:
        raise ExtractorError("the commune list has moved")

    broken = WaterExtractor(
        id="beta",
        label="Beta",
        region="flanders",
        fetch=_page_fetch(session),
        fetch_for_commune=fetch_for_commune,
        list_communes=no_listing,
    )
    summary = await ac.archive(tmp_path, extractors=[broken], now=NOW, sleep=_no_sleep)
    assert summary.stored == 1
    assert summary.failed == ["beta/communes: ExtractorError: the commune list has moved"]
    # Six days a week only the default rows are asked for: the communes
    # are neither listed nor fetched, and the rows they have stay.
    asked.clear()
    summary = await ac.archive(
        tmp_path, extractors=[extractor], defaults_only=True, now=NOW, sleep=_no_sleep
    )
    assert (summary.stored, summary.unchanged, asked) == (0, 1, [])
    assert (tmp_path / "cards/acme/2/2026-09.json").exists()


async def test_a_commune_id_that_cannot_name_a_directory_is_refused(tmp_path: Path) -> None:
    async def fetch_for_commune(_session: Any, _commune: str) -> WaterTariff:
        return _tariff()

    extractor = _extractor(
        _page_fetch(),
        communes=(CommuneOption(id="a/b", label="x"), CommuneOption(id="..", label="y")),
        fetch_for_commune=fetch_for_commune,
    )
    summary = await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    assert summary.stored == 1
    assert [f.split(":")[0] for f in summary.failed] == ["acme/a/b", "acme/.."]


def _pdf_fetch(session: _Session) -> Fetch:
    """A fetch that reads its card through the PDF reader, the way the
    real extractors do."""

    async def fetch(_session: Any) -> WaterTariff:
        # The canned session while it holds the card; once the test empties
        # it, the session handed in, which in a replay is the kept copy.
        reader = session if PDF_URL in session.pages else _session
        text = await fetch_pdf_text_layout(reader, PDF_URL)  # type: ignore[arg-type]
        return _tariff(fee=100.0 if "v1" in text else 200.0)

    return fetch


@pytest.fixture
def renders(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """A PDF renderer that counts what it rendered instead of reading a
    real card."""
    rendered: list[bytes] = []

    def render(payload: bytes) -> str:
        rendered.append(payload)
        return f"card text for {payload.decode()}"

    monkeypatch.setattr(_pdf, "extract_pdf_text_layout", render)
    return rendered


async def test_an_unchanged_card_is_kept_once_and_never_rendered_again(
    tmp_path: Path, renders: list[bytes]
) -> None:
    """The bytes' digest decides: the first run renders the card and writes
    it under the PDF directory for upload; a later run with the same bytes
    serves the stored text and renders nothing. The PDF is offered again
    until the manifest says it was uploaded, and a changed card is a new
    digest, rendered and kept afresh."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _Session({PDF_URL: b"%PDF v1"})
    extractor = _extractor(_pdf_fetch(session))
    summary = await ac.archive(out, extractors=[extractor], pdf_dir=pdfs, now=NOW, sleep=_no_sleep)
    assert (summary.rendered, summary.unrendered, summary.pdfs_saved) == (1, 0, 1)
    digest = hashlib.sha256(b"%PDF v1").hexdigest()
    assert (pdfs / f"water-2026-09/{digest}.pdf").read_bytes() == b"%PDF v1"
    card = _row(out)
    [source] = card["_sources"]
    assert source["pdf"] == digest
    assert source["variant"] == "layout"
    assert card["yearly_fixed_fee"] == 100.0

    # Same bytes the next day: nothing rendered, the text came from the
    # branch, the PDF is written again because nothing says it was uploaded.
    shutil.rmtree(pdfs)
    summary = await ac.archive(
        out, extractors=[extractor], pdf_dir=pdfs, now=NOW.replace(day=13), sleep=_no_sleep
    )
    assert (summary.rendered, summary.unrendered, summary.pdfs_saved) == (0, 1, 1)
    assert (summary.stored, summary.unchanged) == (0, 1)
    assert renders == [b"%PDF v1"]

    # Once the manifest records the upload it is neither written nor rendered.
    (out / "pdfs.json").write_text(json.dumps({digest: f"water-2026-09/{digest}.pdf"}))
    shutil.rmtree(pdfs)
    summary = await ac.archive(
        out, extractors=[extractor], pdf_dir=pdfs, now=NOW.replace(day=14), sleep=_no_sleep
    )
    assert (summary.rendered, summary.unrendered, summary.pdfs_saved) == (0, 1, 0)
    assert not pdfs.exists()

    # A corrected card is new bytes: rendered, kept, and the row rewritten.
    session.pages[PDF_URL] = b"%PDF v2"
    summary = await ac.archive(
        out, extractors=[extractor], pdf_dir=pdfs, now=NOW.replace(day=15), sleep=_no_sleep
    )
    assert (summary.rendered, summary.pdfs_saved, summary.stored) == (1, 1, 1)
    digest2 = hashlib.sha256(b"%PDF v2").hexdigest()
    assert (pdfs / f"water-2026-09/{digest2}.pdf").exists()
    card = _row(out)
    assert card["_sources"][0]["pdf"] == digest2
    assert card["yearly_fixed_fee"] == 200.0


# Half a surrogate pair, which pdfminer reads off a glyph of a font mapped
# through Identity and strict UTF-8 refuses.
_HALF_PAIR = "\ud83d"


async def test_a_card_reading_as_half_a_surrogate_pair_is_stored_as_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such a text raised out of the walk when it was stored: no row of any
    utility and no stamp, every day the card was served. It is written and
    read back as it was read, so the next walk is served it and a replay
    parses the same string."""
    rendered: list[bytes] = []

    def render(payload: bytes) -> str:
        rendered.append(payload)
        return f"{_HALF_PAIR} card text for {payload.decode()}"

    monkeypatch.setattr(_pdf, "extract_pdf_text_layout", render)
    out = tmp_path / "out"
    session = _Session({PDF_URL: b"%PDF v1", PAGE_URL: b"fee=100.0"})
    extractors = [_extractor(_pdf_fetch(session)), _extractor(_page_fetch(session), uid="beta")]
    first = await ac.archive(out, extractors=extractors, now=NOW, sleep=_no_sleep)
    assert (first.stored, first.failed) == (2, [])
    [source] = _row(out)["_sources"]
    assert card_texts.read_text(out / source["text"]) == f"{_HALF_PAIR} card text for %PDF v1"
    assert (out / "parser.txt").exists()
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}

    second = await ac.archive(
        out, extractors=extractors, now=NOW.replace(day=13), reparse=True, sleep=_no_sleep
    )
    assert (second.unchanged, second.failed) == (2, [])
    assert (second.replayed, second.reparsed, second.unreplayable) == (2, 0, [])
    assert rendered == [b"%PDF v1"]
    assert {p: p.read_bytes() for p in out.rglob("*") if p.is_file()} == before


async def test_a_row_no_utf8_file_can_hold_fails_its_card_alone(tmp_path: Path) -> None:
    """A row is read as UTF-8 by every installation, so one holding half a
    surrogate pair, a commune Water-link's card names for one, is not
    written. That is its card's failure: the walk goes on to the next card,
    and the row held from before stays whole, in the walk and in a replay."""
    session = _Session({PAGE_URL: b"fee=100.0"})
    quoted: set[str] = set()

    async def fetch_for_commune(_session: Any, commune: str) -> WaterTariff:
        text = await fetch_text(session, PAGE_URL)  # type: ignore[arg-type]
        label = f"Tarieven 2026 ({commune}{_HALF_PAIR if commune in quoted else ''})"
        return _tariff(fee=float(text.split("=", 1)[1]), label=label)

    communes = (CommuneOption(id="1", label="9000 - Gent"), CommuneOption(id="2", label="Zaventem"))
    extractor = _extractor(
        _page_fetch(session), communes=communes, fetch_for_commune=fetch_for_commune
    )
    await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    gent = tmp_path / "cards/acme/1/2026-09.json"
    held = gent.read_bytes()

    session.pages[PAGE_URL] = b"fee=110.0"
    quoted.add("1")
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=NOW, reparse=True, sleep=_no_sleep
    )
    assert [line[:28] for line in summary.failed] == ["acme/1: UnicodeEncodeError: "]
    assert summary.stored == 2
    assert _row(tmp_path, "2")["yearly_fixed_fee"] == 110.0
    assert [line.split(": ")[:2] for line in summary.unreplayable] == [
        ["acme/1/2026-09", "UnicodeEncodeError"]
    ]
    assert summary.replayed == 2
    assert gent.read_bytes() == held
    assert (tmp_path / "parser.txt").exists()


def _dated_fetch(session: _Session, parser: dict[str, str], seen: list[date]) -> Fetch:
    """The page fetch, noting today's date as an extractor keyed on the
    calendar would."""
    inner = _page_fetch(session, parser)

    async def fetch(_session: Any) -> WaterTariff:
        seen.append(date.today())
        return await inner(_session)

    return fetch


async def test_stored_rows_are_replayed_only_when_the_parser_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parser change replays every stored row from its stored texts, with
    the clock pinned to the day the row was captured and no utility asked;
    a run under the same parser replays nothing."""
    session = _Session({PAGE_URL: b"fee=100.0"})
    parser = {"version": "plain"}
    seen: list[date] = []
    extractor = _extractor(_dated_fetch(session, parser, seen))
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    august = datetime(2026, 8, 5, 6, 0, tzinfo=UTC)
    await ac.archive(tmp_path, extractors=[extractor], now=august, sleep=_no_sleep)
    assert (tmp_path / "parser.txt").read_text().strip() == "digest-a"
    row = tmp_path / "cards/acme/default/2026-08.json"
    assert json.loads(row.read_text())["yearly_fixed_fee"] == 100.0

    # September, same parser: the live walk stores this month's row on the
    # real clock, and nothing is replayed.
    seen.clear()
    later = NOW.replace(day=18)
    summary = await ac.archive(tmp_path, extractors=[extractor], now=later, sleep=_no_sleep)
    assert (summary.replayed, summary.reparsed) == (0, 0)
    assert seen == [date.today()]
    assert (tmp_path / "cards/acme/default/2026-09.json").exists()

    # The parser changed: today's live walk rewrites September, then August
    # is replayed from its stored text under August's clock and rewritten,
    # and September is replayed and found already right.
    parser["version"] = "doubling"
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    seen.clear()
    hits_before = session.hits
    summary = await ac.archive(tmp_path, extractors=[extractor], now=later, sleep=_no_sleep)
    assert (summary.replayed, summary.reparsed, summary.unreplayable) == (2, 1, [])
    assert session.hits == hits_before + 1  # the live walk only
    card = json.loads(row.read_text())
    assert card["yearly_fixed_fee"] == 200.0
    assert card["_seen_on"] == "2026-08-05"
    assert (tmp_path / "parser.txt").read_text().strip() == "digest-b"
    assert seen == [date.today(), date(2026, 8, 5), date(2026, 9, 18)]

    # And the forced flag replays even when the digest matches.
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=later, reparse=True, sleep=_no_sleep
    )
    assert (summary.replayed, summary.reparsed) == (2, 0)


async def test_a_row_that_cannot_be_reproduced_offline_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parser that now wants a page the row never read is refused, and a
    row whose text file is gone is skipped; both are reported and neither
    is rewritten."""
    session = _Session({PAGE_URL: b"fee=100.0"})
    extractor = _extractor(_page_fetch(session))
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    august = datetime(2026, 8, 5, 6, 0, tzinfo=UTC)
    await ac.archive(tmp_path, extractors=[extractor], now=august, sleep=_no_sleep)
    row = tmp_path / "cards/acme/default/2026-08.json"
    before = row.read_text()

    async def wants_more(_session: Any) -> WaterTariff:
        # The page the row read comes from the memo; the extra one goes to
        # the session handed in, which in a replay refuses it.
        await fetch_text(session, PAGE_URL)  # type: ignore[arg-type]
        await fetch_text(_session, "https://acme.test/extra")
        return _tariff()

    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(
        tmp_path, extractors=[_extractor(wants_more)], now=NOW, sleep=_no_sleep
    )
    # Today's live walk fails on the extra page too, so August is the
    # only row, and it is refused.
    assert summary.replayed == 0
    [reason] = summary.unreplayable
    assert reason.startswith("acme/default/2026-08: TransientFetchError: network error")
    assert row.read_text() == before

    # The text the row read is gone from the branch.
    card = json.loads(before)
    card["_sources"][0]["text"] = "texts/gone.txt"
    row.write_text(json.dumps(card))
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-c")
    summary = await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    assert summary.replayed == 1
    assert summary.unreplayable == ["acme/default/2026-08: texts/gone.txt is missing"]
    assert json.loads(row.read_text()) == card


async def test_a_rerender_reads_every_card_back_from_the_kept_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renders: list[bytes]
) -> None:
    """Under --rerender a stored month's PDF text is not seeded: the card is
    fetched back from the kept copy and rendered again, which is how a reader
    upgrade reaches the branch; an unchanged parse is not rewritten."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _Session({PDF_URL: b"%PDF v1"})
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    await ac.archive(
        out,
        extractors=[_extractor(_pdf_fetch(session))],
        pdf_dir=pdfs,
        now=NOW.replace(day=5),
        sleep=_no_sleep,
    )
    assert renders == [b"%PDF v1"]
    row = out / "cards/acme/default/2026-09.json"
    before = json.loads(row.read_text())
    session.pages.clear()  # the utility is gone; only the kept copy is left
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    summary = await ac.archive(
        out,
        extractors=[_extractor(_pdf_fetch(session))],
        pdf_dir=pdfs,
        now=NOW.replace(day=6),
        rerender=True,
        sleep=_no_sleep,
    )
    assert (summary.replayed, summary.reparsed, summary.unreplayable) == (1, 0, [])
    assert renders == [b"%PDF v1", b"%PDF v1"]
    after = json.loads(row.read_text())
    assert after["yearly_fixed_fee"] == before["yearly_fixed_fee"]
    assert after["_seen_on"] == "2026-09-05"
    assert list(temp.iterdir()) == []


def _readers(monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    """Install a reader version and render code that read ``line``."""
    monkeypatch.setattr(card_texts, "readers_line", lambda: line)
    monkeypatch.setattr(ac, "readers_line", lambda: line)


def test_a_text_other_readers_made_is_not_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live check and the drift check read the branch through the same
    cache, so after a reader upgrade they render the card rather than check
    the old reader's text."""
    row = tmp_path / "cards/acme/default/2026-09.json"
    row.parent.mkdir(parents=True)
    source = {"url": PDF_URL, "variant": "layout", "text": "texts/a.txt", "pdf": "w/abc.pdf"}
    row.write_text(json.dumps({"_sources": [{**source, "readers": "pdfplumber==1 render=a"}]}))
    _readers(monkeypatch, "pdfplumber==1 render=a")
    assert card_texts.StoredTexts(tmp_path).texts == {("layout", "abc"): "texts/a.txt"}
    _readers(monkeypatch, "pdfplumber==2 render=a")
    assert card_texts.StoredTexts(tmp_path).texts == {}


async def test_a_reader_upgrade_renders_every_card_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renders: list[bytes]
) -> None:
    """A pdfplumber release, or a fix to the render code, and nothing else:
    the replay it starts renders each kept card again, the row names the new
    readers, and the next run replays nothing."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _Session({PDF_URL: b"%PDF v1"})
    _readers(monkeypatch, "pdfplumber==1 render=a")
    await ac.archive(
        out,
        extractors=[_extractor(_pdf_fetch(session))],
        pdf_dir=pdfs,
        now=NOW.replace(day=5),
        sleep=_no_sleep,
    )
    session.pages.clear()
    _readers(monkeypatch, "pdfplumber==2 render=a")
    for day, replayed in ((6, 1), (7, 0)):
        summary = await ac.archive(
            out,
            extractors=[_extractor(_pdf_fetch(session))],
            pdf_dir=pdfs,
            now=NOW.replace(day=day),
            sleep=_no_sleep,
        )
        assert (summary.replayed, summary.unreplayable, len(renders)) == (replayed, [], 2)
    row = json.loads((out / "cards/acme/default/2026-09.json").read_text())
    assert [s["readers"] for s in row["_sources"] if "pdf" in s] == ["pdfplumber==2 render=a"]


async def test_only_a_text_reader_change_is_a_rerender(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renders: list[bytes]
) -> None:
    """The workflow sizes the walk's budget on this answer. Once the replay
    ran under these readers it is no longer due, a branch never stamped is
    only stamped, and a card picture does not count."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _Session({PDF_URL: b"%PDF v1"})
    _readers(monkeypatch, "pdfplumber==1 render=a")
    await ac.archive(
        out,
        extractors=[_extractor(_pdf_fetch(session))],
        pdf_dir=pdfs,
        now=NOW.replace(day=5),
        sleep=_no_sleep,
    )
    stamp = out / "parser.txt"
    assert not ac.rerender_due(out)
    stamp.write_text("an older parser\n", encoding="utf-8")
    assert not ac.rerender_due(out)
    _readers(monkeypatch, "pdfplumber==2 render=a")
    assert ac.rerender_due(out)
    stamp.write_text(f"{ac._parser_digest()}\n", encoding="utf-8")
    assert not ac.rerender_due(out)
    stamp.unlink()
    assert not ac.rerender_due(out)
    stamp.write_text("an older parser\n", encoding="utf-8")
    path = out / "cards/acme/default/2026-09.json"
    row = json.loads(path.read_text(encoding="utf-8"))
    row["_sources"] = [
        {**{k: v for k, v in s.items() if k not in ("pdf", "readers")}, "picture": s["pdf"]}
        if "pdf" in s
        else s
        for s in row["_sources"]
    ]
    path.write_text(json.dumps(row), encoding="utf-8")
    assert not ac.rerender_due(out)


async def test_a_kept_card_not_downloaded_replays_again_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, renders: list[bytes]
) -> None:
    """The stamp stays as it was while a row could not get its card back,
    so the rows that missed it are not left on the old reader's text."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _Session({PDF_URL: b"%PDF v1"})
    _readers(monkeypatch, "pdfplumber==1 render=a")
    await ac.archive(
        out,
        extractors=[_extractor(_pdf_fetch(session))],
        pdf_dir=pdfs,
        now=NOW.replace(day=5),
        sleep=_no_sleep,
    )
    stamp = (out / "parser.txt").read_text()
    digest = hashlib.sha256(b"%PDF v1").hexdigest()
    (out / "pdfs.json").write_text(json.dumps({digest: f"water-2026-09/{digest}.pdf"}))
    session.pages.clear()
    _readers(monkeypatch, "pdfplumber==2 render=a")
    summary = await ac.archive(
        out,
        extractors=[_extractor(_pdf_fetch(session))],
        pdf_dir=tmp_path / "elsewhere",
        pdf_base_url="https://cards.test",
        now=NOW.replace(day=6),
        sleep=_no_sleep,
    )
    assert len(renders) == 1
    assert summary.unreplayable
    assert (out / "parser.txt").read_text() == stamp


async def test_a_commune_row_replays_through_the_commune_it_was_captured_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _Session({PAGE_URL: b"fee=100.0"})
    calls: list[str | None] = []

    async def fetch(_session: Any) -> WaterTariff:
        calls.append(None)
        await fetch_text(session, PAGE_URL)  # type: ignore[arg-type]
        return _tariff()

    async def fetch_for_commune(_session: Any, commune: str) -> WaterTariff:
        calls.append(commune)
        await fetch_text(session, PAGE_URL)  # type: ignore[arg-type]
        return _tariff(label=f"Tarieven 2026 ({commune})")

    extractor = _extractor(
        fetch,
        communes=(CommuneOption(id="{GUID-1}", label="1500 - Halle"),),
        fetch_for_commune=fetch_for_commune,
    )
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    calls.clear()
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    summary = await ac.archive(tmp_path, extractors=[extractor], now=NOW, sleep=_no_sleep)
    assert summary.replayed == 2
    # The walk, then the replay in row order: default sorts first.
    assert calls == [None, "{GUID-1}", None, "{GUID-1}"]
    assert _row(tmp_path, "{GUID-1}")["_commune_label"] == "1500 - Halle"


def test_a_text_that_changed_bytes_but_not_its_parse_is_not_a_new_card() -> None:
    source = {"url": "u", "variant": "text", "text": "texts/a.txt"}
    card: dict[str, Any] = {
        "_seen_on": "2026-09-12",
        "yearly_fixed_fee": 100.0,
        "_sources": [source],
    }
    same_parse = {**card, "_sources": [{**source, "text": "texts/b.txt"}]}
    assert ac._same_card(card, same_parse)
    other_variant = {**card, "_sources": [{**source, "variant": "layout"}]}
    assert not ac._same_card(card, other_variant)
    other_parse = {**card, "yearly_fixed_fee": 110.0}
    assert not ac._same_card(card, other_parse)
    assert not ac._same_card(None, card)


def test_replay_session_refuses_what_it_does_not_hold(tmp_path: Path) -> None:
    replay = ac._ReplaySession(None, tmp_path, tmp_path, None)  # type: ignore[arg-type]

    async def run(method: str = "get") -> bytes:
        async with getattr(replay, method)("https://acme.test/card.pdf") as resp:
            chunks = [chunk async for chunk in resp.content.iter_chunked(1)]
            return b"".join(chunks)

    with pytest.raises(aiohttp.ClientConnectionError):
        asyncio.run(run())
    with pytest.raises(aiohttp.ClientConnectionError):
        asyncio.run(run("post"))
    # A kept copy is found by digest under any release directory.
    (tmp_path / "water-2026-09").mkdir()
    (tmp_path / "water-2026-09/abc.pdf").write_bytes(b"%PDF kept")
    replay.pdfs = {"https://acme.test/card.pdf": "abc"}
    assert asyncio.run(run()) == b"%PDF kept"
    # Without a local copy and without a manifest entry there is nowhere to go.
    replay = ac._ReplaySession(None, tmp_path, None, "https://cards.test/download", {})  # type: ignore[arg-type]
    replay.pdfs = {"https://acme.test/card.pdf": "abc"}
    with pytest.raises(aiohttp.ClientConnectionError):
        asyncio.run(run())
    # De Watergroep clears its cookie after every request; there is none.
    replay.cookie_jar.clear(lambda _c: True)


def test_prune_removes_old_rows_and_the_texts_nothing_refers_to(tmp_path: Path) -> None:
    def row(commune: str, month: str, text: str) -> None:
        path = tmp_path / "cards" / "acme" / commune / f"{month}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"_sources": [{"text": f"texts/{text}.txt"}]}))

    row("default", "2023-08", "old")
    row("default", "2023-09", "kept")
    row("default", "2026-09", "kept")
    row("gone", "2023-01", "old")
    (tmp_path / "texts").mkdir()
    for name in ("old", "kept", "orphan"):
        (tmp_path / "texts" / f"{name}.txt").write_text("x")
    (tmp_path / "pdfs.json").write_text(
        json.dumps({"old": "water-2023-08/old.pdf", "kept": "water-2023-09/kept.pdf"})
    )
    assert ac._prune(tmp_path, 36, date(2026, 9, 12)) == 5
    assert not (tmp_path / "cards/acme/gone").exists()
    assert not (tmp_path / "cards/acme/default/2023-08.json").exists()
    assert (tmp_path / "cards/acme/default/2023-09.json").exists()
    assert sorted(p.name for p in (tmp_path / "texts").iterdir()) == ["kept.txt"]
    assert json.loads((tmp_path / "pdfs.json").read_text()) == {"kept": "water-2023-09/kept.pdf"}


def test_prune_keeps_a_pdf_a_remaining_month_still_names(tmp_path: Path) -> None:
    """An unchanged card is filed once, under the month it was first seen,
    and every later month names that copy: its manifest entry stays while
    any of those months does, even past the cutoff."""

    def row(month: str, digest: str) -> None:
        path = tmp_path / "cards" / "acme" / "default" / f"{month}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        source = {"text": f"texts/{digest}.txt", "pdf": f"pdfs/{digest}.pdf"}
        path.write_text(json.dumps({"_sources": [source]}))

    for month in ("2026-09", "2026-10", "2026-11", "2026-12"):
        row(month, "old")
    row("2027-01", "new")
    (tmp_path / "pdfs.json").write_text(
        json.dumps(
            {
                "old": "water-2026-09/old.pdf",
                "new": "water-2027-01/new.pdf",
                "orphan": "water-2026-08/orphan.pdf",
            }
        )
    )
    # The 2026-09 row and the entry no row names go; the card stays.
    assert ac._prune(tmp_path, 12, date(2027, 10, 4)) == 2
    assert json.loads((tmp_path / "pdfs.json").read_text()) == {
        "old": "water-2026-09/old.pdf",
        "new": "water-2027-01/new.pdf",
    }


async def test_a_utility_not_answering_is_given_up_on_for_the_day(tmp_path: Path) -> None:
    """Three network failures in a row and the rest of that utility's
    communes are skipped; a parse failure does not count, and another
    utility is unaffected."""
    asked: list[str] = []

    async def blocked(_session: Any) -> WaterTariff:
        asked.append("default")
        raise TransientFetchError("network error fetching x: timeout")

    async def blocked_commune(_session: Any, commune: str) -> WaterTariff:
        asked.append(commune)
        raise TransientFetchError("network error fetching x: timeout")

    communes = tuple(CommuneOption(id=c, label=c) for c in ("a", "b", "c", "d"))
    dwg = _extractor(blocked, uid="dwg", communes=communes, fetch_for_commune=blocked_commune)
    fine = _extractor(_page_fetch())
    summary = await ac.archive(tmp_path, extractors=[dwg, fine], now=NOW, sleep=_no_sleep)
    # Each card is retried, so count the cards asked, not the attempts.
    assert list(dict.fromkeys(asked)) == ["default", "a", "b"]
    assert summary.given_up == ["dwg"]
    assert len(summary.failed) == 3
    assert summary.stored == 1

    # A parse failure is not the network: it resets the count.
    asked.clear()
    calls = 0

    async def flaky(_session: Any, commune: str) -> WaterTariff:
        nonlocal calls
        calls += 1
        asked.append(commune)
        if calls % 3 == 0:
            raise ExtractorError("could not parse the card")
        raise TransientFetchError("network error fetching x: timeout")

    mixed = _extractor(_page_fetch(), uid="mixed", communes=communes, fetch_for_commune=flaky)
    summary = await ac.archive(tmp_path, extractors=[mixed], now=NOW, sleep=_no_sleep)
    assert list(dict.fromkeys(asked)) == ["a", "b", "c", "d"]
    assert summary.given_up == []


async def test_the_coverage_table_links_a_month_to_what_it_was_parsed_from(
    tmp_path: Path, renders: list[bytes]
) -> None:
    """A page row links to its stored text on the branch, a PDF row to the
    kept card once the manifest says where it is; without the base URLs
    the cells still say which it was. Rewritten to the same bytes when
    nothing changed."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _Session({PAGE_URL: b"fee=100.0", PDF_URL: b"%PDF v1"})
    extractors = [_extractor(_page_fetch(session)), _extractor(_pdf_fetch(session), uid="beta")]
    cards = "https://cards.test/releases/download"
    branch = "https://github.test/cards/blob/main/water"
    await ac.archive(
        out,
        extractors=extractors,
        pdf_dir=pdfs,
        pdf_base_url=cards,
        archive_base_url=branch,
        now=NOW,
        sleep=_no_sleep,
    )
    coverage = (out / "coverage/acme.md").read_text()
    text = _row(out)["_sources"][0]["text"]
    assert "# acme" in coverage
    acme_json = f"[json]({branch}/cards/acme/default/2026-09.json)"
    beta_json = f"[json]({branch}/cards/beta/default/2026-09.json)"
    assert f"| default |  | [page]({branch}/{text}) {acme_json} |" in coverage
    # The PDF is not uploaded yet: its cell says so without a link.
    beta = (out / "coverage/beta.md").read_text()
    assert f"| default |  | pdf {beta_json} |" in beta
    index = (out / "coverage.md").read_text()
    assert "- [acme](coverage/acme.md): 1 rows, 2026-09 to 2026-09" in index
    assert "- [beta](coverage/beta.md): 1 rows, 2026-09 to 2026-09" in index
    digest = hashlib.sha256(b"%PDF v1").hexdigest()
    (out / "pdfs.json").write_text(json.dumps({digest: f"water-2026-09/{digest}.pdf"}))
    ac._write_coverage(out, cards, branch)
    assert (
        f"| default |  | [pdf]({cards}/water-2026-09/{digest}.pdf) {beta_json} |"
        in (out / "coverage/beta.md").read_text()
    )
    # Nothing to link to without the base URLs.
    ac._write_coverage(out)
    assert "| default |  | page json |" in (out / "coverage/acme.md").read_text()
    assert "| default |  | pdf json |" in (out / "coverage/beta.md").read_text()
    again = await ac.archive(
        out,
        extractors=extractors,
        pdf_dir=pdfs,
        pdf_base_url=cards,
        archive_base_url=branch,
        now=NOW,
        sleep=_no_sleep,
    )
    assert again.unchanged == 2
    first = (out / "coverage/acme.md").read_text()
    await ac.archive(
        out,
        extractors=extractors,
        pdf_dir=pdfs,
        pdf_base_url=cards,
        archive_base_url=branch,
        now=NOW,
        sleep=_no_sleep,
    )
    assert (out / "coverage/acme.md").read_text() == first


async def test_the_listing_is_refreshed_after_the_upload_and_the_old_index_dropped(
    tmp_path: Path, renders: list[bytes]
) -> None:
    """--index-only rewrites the coverage table without fetching anything,
    so a card uploaded after the walk gets its link, refreshes a stale
    branch README and drops the PDF index earlier versions wrote."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _Session({PDF_URL: b"%PDF v1"})

    async def fetch_for_commune(_session: Any, commune: str) -> WaterTariff:
        text = await fetch_pdf_text_layout(session, PDF_URL)  # type: ignore[arg-type]
        return _tariff(label=f"{text} ({commune})")

    extractor = _extractor(
        _pdf_fetch(session),
        communes=(CommuneOption(id="1", label="Gent"),),
        fetch_for_commune=fetch_for_commune,
    )
    base = "https://cards.test/releases/download"
    branch = "https://github.test/cards/blob/main/water"
    await ac.archive(
        out, extractors=[extractor], pdf_dir=pdfs, pdf_base_url=base, now=NOW, sleep=_no_sleep
    )
    digest = hashlib.sha256(b"%PDF v1").hexdigest()
    (out / "pdfs.json").write_text(json.dumps({digest: f"water-2026-09/{digest}.pdf"}))
    (out / "pdfs.md").write_text("stale index")
    (out / "README.md").write_text("stale readme")
    ac._write_listings(out, base, branch)
    url = f"{base}/water-2026-09/{digest}.pdf"
    coverage = (out / "coverage/acme.md").read_text()
    assert (
        f"| default |  | [pdf]({url}) [json]({branch}/cards/acme/default/2026-09.json) |"
        in coverage
    )
    assert f"| 1 | Gent | [pdf]({url}) [json]({branch}/cards/acme/1/2026-09.json) |" in coverage
    assert not (out / "pdfs.md").exists()
    assert (out / "README.md").read_text() == ac._README


def test_index_only_touches_nothing_but_the_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["archive_cards.py", "--out", str(tmp_path), "--index-only"])
    monkeypatch.setattr(
        ac, "all_extractors", lambda: (_ for _ in ()).throw(AssertionError("fetched"))
    )
    (tmp_path / "pdfs.md").write_text("stale index")
    assert ac.main() == 0
    assert (tmp_path / "coverage.md").exists()
    assert (tmp_path / "README.md").exists()
    assert not (tmp_path / "pdfs.md").exists()


def test_a_utility_that_left_the_branch_loses_its_sheet(tmp_path: Path) -> None:
    (tmp_path / "coverage").mkdir()
    (tmp_path / "coverage/gone.md").write_text("stale sheet")
    row = tmp_path / "cards/acme/default/2026-09.json"
    row.parent.mkdir(parents=True)
    row.write_text(json.dumps({"_sources": []}))
    ac._write_coverage(tmp_path)
    assert sorted(p.name for p in (tmp_path / "coverage").iterdir()) == ["acme.md"]
    assert "| default |  | json |" in (tmp_path / "coverage/acme.md").read_text()


def test_targets_skip_a_runner_blocked_utility_on_a_runner_only() -> None:
    acme = _extractor(_page_fetch())
    blocked = _extractor(_page_fetch(), uid="water_link")
    assert [e.id for e in ac._targets([acme, blocked], set(), on_ci=True)] == ["acme"]
    assert [e.id for e in ac._targets([acme, blocked], set(), on_ci=False)] == [
        "acme",
        "water_link",
    ]
    assert ac._targets([acme, blocked], {"beta"}, on_ci=False) == []
    assert [e.id for e in ac._targets([acme, blocked], {"water_link"}, on_ci=False)] == [
        "water_link"
    ]


def test_months_before() -> None:
    assert ac._months_before(date(2026, 9, 12), 36) == "2023-09"
    assert ac._months_before(date(2026, 1, 1), 1) == "2025-12"
    assert ac._months_before(date(2026, 1, 1), 0) == "2026-01"


def test_main_fails_the_run_only_when_nothing_was_archived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def gone(_session: Any) -> WaterTariff:
        raise ExtractorError("HTTP 404 fetching x")

    monkeypatch.setattr(sys, "argv", ["archive_cards.py", "--out", str(tmp_path)])
    monkeypatch.setattr(ac, "all_extractors", lambda: (_extractor(gone),))
    assert ac.main() == 1
    monkeypatch.setattr(ac, "all_extractors", lambda: (_extractor(_page_fetch()),))
    assert ac.main() == 0


def test_main_prints_a_failure_utf8_cannot_carry_as_an_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """aiohttp reads a header byte that is not UTF-8 as half a surrogate
    pair, and a redirect to a moved page quotes its path whole. Printed to a
    strict stream the summary raised once the rows were written, and failed
    a walk that had stored them. It is printed as an escape."""

    async def moved(_session: Any) -> WaterTariff:
        raise ExtractorError("https://acme.test/x redirected to /404/\udcff: the page moved")

    monkeypatch.setattr(sys, "argv", ["archive_cards.py", "--out", str(tmp_path)])
    monkeypatch.setattr(
        ac, "all_extractors", lambda: (_extractor(_page_fetch()), _extractor(moved, uid="beta"))
    )
    printed = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(printed, encoding="utf-8"))
    assert ac.main() == 0
    sys.stdout.flush()
    line = "beta/default: ExtractorError: https://acme.test/x redirected to /404/\\udcff"
    assert f"  failed {line}: the page moved\n" in printed.getvalue().decode("utf-8")


def _workflow_step(job: str, name: str) -> str:
    """The shell of the step ``name`` in the archive workflow's job ``job``."""
    import yaml  # type: ignore[import-untyped]

    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/archive_cards.yml").read_text()
    )
    return str(next(s["run"] for s in workflow["jobs"][job]["steps"] if s.get("name") == name))


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _cards_origin(tmp_path: Path, files: dict[str, str]) -> Path:
    """A bare cards repository whose main holds ``files``."""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    for rel, body in {"README.md": "# Price cards\n", **files}.items():
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        (seed / rel).write_text(body)
    _git("init", "-q", "-b", "main", cwd=seed)
    _git("add", "-A", cwd=seed)
    _git("commit", "-q", "-m", "start", cwd=seed)
    _git("clone", "-q", "--bare", str(seed), str(origin), cwd=tmp_path)
    return origin


def _water_tree(origin: Path) -> str:
    held = _git("ls-tree", "-d", "main", "water", cwd=origin).split()
    return held[2] if held else "none"


def _cards_env(origin: Path, token: str) -> dict[str, str]:
    """The environment a step talking to the cards repository runs in, its
    GitHub URL being the local origin."""
    import os

    return {
        **os.environ,
        "GH_TOKEN": token,
        "CARDS_REPO": "renaudallard/be_price_cards",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.file://{origin}.insteadOf",
        "GIT_CONFIG_VALUE_0": "https://github.com/renaudallard/be_price_cards.git",
    }


def _push_job(
    work: Path, env: dict[str, str], walked: str | None = None
) -> subprocess.CompletedProcess[str]:
    """The push job's steps after its download, run in ``work``, stopping
    at the first that fails. The walk started from the tree ``walked``, the
    one the cards repository holds when not given."""
    if walked is None:
        walked = _water_tree(
            Path(env["GIT_CONFIG_KEY_0"].split("//")[1].removesuffix(".insteadOf"))
        )
    env = {**env, "WALKED": walked}
    done = subprocess.CompletedProcess[str]([], 0, "", "")
    for name in (
        "Check out the cards repository",
        "Check water/ is the tree the walk started from",
        "Lay the indexed files over the clone",
        "Commit and push what changed",
    ):
        done = subprocess.run(
            ["bash", "-e", "-o", "pipefail", "-c", _workflow_step("push", name)],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
        )
        if done.returncode != 0:
            break
    return done


def test_the_push_replaces_the_water_tree_and_survives_another_archives_push(
    tmp_path: Path,
) -> None:
    """The push job lays the index job's tree over a fresh clone of the cards
    repository, so a row the walk pruned goes, after dropping any .git entry
    the hand-over carries: a hook there would run with the token. The
    electricity and gas archives push to the same main, and one can land
    between the clone and the push: the step rebases and lands rather than
    fail the run, and leaves the token on no disk."""
    origin = _cards_origin(
        tmp_path,
        {
            "water/cards/vivaqua/default/2023-09.json": "{}\n",
            "water/cards/vivaqua/default/2026-09.json": "{}\n",
        },
    )
    other = tmp_path / "electricity"
    _git("clone", "-q", "--depth=1", f"file://{origin}", str(other), cwd=tmp_path)
    (other / "electricity").mkdir()
    (other / "electricity" / "row.json").write_text("{}\n")
    _git("add", "-A", cwd=other)
    _git("commit", "-q", "-m", "Cards seen", cwd=other)

    work = tmp_path / "work"
    indexed = work / "tmp" / "indexed"
    (indexed / "water" / "cards" / "vivaqua" / "default").mkdir(parents=True)
    (indexed / "README.md").write_text("# Price cards\n")
    (indexed / "water" / "cards" / "vivaqua" / "default" / "2026-09.json").write_text("{}\n")
    (indexed / "water" / "cards" / "vivaqua" / "default" / "2026-10.json").write_text('{"a": 1}\n')
    ran = tmp_path / "hook-ran"
    (indexed / "water" / ".git" / "hooks").mkdir(parents=True)
    (indexed / "water" / ".git" / "hooks" / "pre-commit").write_text(f"#!/bin/sh\ntouch {ran}\n")
    (indexed / "water" / ".git" / "hooks" / "pre-commit").chmod(0o755)

    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "sleep").write_text("#!/bin/sh\nexit 0\n")
    # The commit message asks for the date between the clone and the push:
    # the other archive's push lands there, as it can on a runner.
    (stubs / "date").write_text(
        f"#!/bin/sh\ngit -C {other} push -q origin HEAD:main >/dev/null 2>&1\necho 2026-10-01\n"
    )
    for stub in stubs.iterdir():
        stub.chmod(0o755)
    env = _cards_env(origin, "t0ken")
    env["PATH"] = f"{stubs}:{env['PATH']}"

    done = _push_job(work, env)
    assert done.returncode == 0, done.stderr
    assert not ran.exists()
    assert "t0ken" not in (work / "tmp" / "cards" / ".git" / "config").read_text()
    log = _git("log", "--format=%s", "main", cwd=origin).splitlines()
    assert log[:2] == ["Water cards seen on 2026-10-01", "Cards seen"]
    assert _git("show", "main:electricity/row.json", cwd=origin) == "{}\n"
    assert _git("ls-tree", "-r", "--name-only", "main", "water", cwd=origin).split() == [
        "water/cards/vivaqua/default/2026-09.json",
        "water/cards/vivaqua/default/2026-10.json",
    ]


def test_the_push_does_not_revert_a_row_corrected_during_the_walk(tmp_path: Path) -> None:
    """The walk's tree replaces water/ whole, so a correction pushed while it
    ran was put back as it was, and nothing said so."""
    row = "water/cards/ciesac/default/2026-12.json"
    origin = _cards_origin(tmp_path, {row: "wrong\n"})
    walked = _water_tree(origin)
    hand = tmp_path / "hand"
    _git("clone", "-q", f"file://{origin}", str(hand), cwd=tmp_path)
    (hand / row).write_text("right\n")
    _git("commit", "-q", "-am", "Correct a row", cwd=hand)
    _git("push", "-q", "origin", "HEAD:main", cwd=hand)
    work = tmp_path / "work"
    (work / "tmp/indexed" / row).parent.mkdir(parents=True)
    (work / "tmp/indexed" / row).write_text("wrong\n")
    (work / "tmp/indexed/README.md").write_text("# Price cards\n")
    done = _push_job(work, _cards_env(origin, "t0ken"), walked)
    assert done.returncode != 0
    assert "changed in the cards repository while the walk ran" in done.stderr
    assert _git("show", f"main:{row}", cwd=origin) == "right\n"
    # A walk that named no tree is no walk to trust either.
    (tmp_path / "work2").mkdir()
    assert _push_job(tmp_path / "work2", _cards_env(origin, "t0ken"), "").returncode != 0


def test_the_push_fails_without_the_cards_token(tmp_path: Path) -> None:
    """The rows reach the archive only with the cards token: a run without
    it must fail, so the report job files it, rather than end green with
    nothing pushed."""
    origin = _cards_origin(tmp_path, {})
    work = tmp_path / "work"
    (work / "tmp" / "indexed" / "water").mkdir(parents=True)
    (work / "tmp" / "indexed" / "README.md").write_text("# Price cards\n")
    (work / "tmp" / "indexed" / "water" / "coverage.md").write_text("# Coverage\n")
    done = _push_job(work, _cards_env(origin, ""))
    assert done.returncode != 0
    assert "BE_WATER_CARDS is not set" in done.stderr
    assert _git("log", "--format=%s", "main", cwd=origin).splitlines() == ["start"]


def test_no_job_of_the_archive_writes_this_repository() -> None:
    """The workflow's own token can write this repository's main, its tags
    and its releases, which installations download. The archive lives in the
    cards repository and is pushed with the cards token, so no job asks for
    more than read access to this one."""
    import yaml  # type: ignore[import-untyped]

    workflow = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/archive_cards.yml").read_text()
    )
    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        assert job.get("permissions", {}).get("contents", "read") == "read", name


def _walk_checkout(tmp_path: Path, cards: dict[str, str]) -> Path:
    """Run the walk's "Check out the cards repository" step in a scratch
    checkout of this repository whose old archive branch holds two rows, a
    text, the manifest and a sheet, against a cards repository holding
    ``cards``; return the checkout."""
    branch = tmp_path / "branch"
    for rel in (
        "vivaqua/default/2026-09.json",
        "pidpa/geel/2026-08.json",
        "texts/abc.txt",
        "pdfs.json",
        "parser.txt",
        "coverage.md",
        "coverage/pidpa.md",
        "README.md",
    ):
        (branch / rel).parent.mkdir(parents=True, exist_ok=True)
        (branch / rel).write_text(f"{rel}\n")
    _git("init", "-q", "-b", "archive", cwd=branch)
    _git("add", "-A", cwd=branch)
    _git("commit", "-q", "-m", "Cards seen", cwd=branch)
    work = tmp_path / "work"
    work.mkdir()
    _git("init", "-q", "-b", "main", cwd=work)
    _git("remote", "add", "origin", f"file://{branch}", cwd=work)
    origin = _cards_origin(tmp_path, cards)
    done = subprocess.run(
        [
            "bash",
            "-e",
            "-o",
            "pipefail",
            "-c",
            _workflow_step("walk", "Check out the cards repository"),
        ],
        cwd=work,
        env={**_cards_env(origin, ""), "GITHUB_OUTPUT": str(tmp_path / "output")},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    return work / "tmp" / "cards" / "water"


def test_the_first_walk_takes_the_archive_branch_over(tmp_path: Path) -> None:
    """With no water rows in the cards repository yet, the walk starts from
    the old archive branch's tree, its rows moved under cards/, rather than
    from nothing: a replay, the prune and the sheets all read what is held."""
    water = _walk_checkout(tmp_path, {"water/README.md": "# Water cards\n"})
    held = sorted(p.relative_to(water).as_posix() for p in water.rglob("*") if p.is_file())
    assert held == [
        "README.md",
        "cards/pidpa/geel/2026-08.json",
        "cards/vivaqua/default/2026-09.json",
        "coverage.md",
        "coverage/pidpa.md",
        "parser.txt",
        "pdfs.json",
        "texts/abc.txt",
    ]
    assert ac._rows(water) == [
        water / "cards/pidpa/geel/2026-08.json",
        water / "cards/vivaqua/default/2026-09.json",
    ]


def test_a_walk_with_rows_in_the_cards_repository_leaves_the_branch_alone(
    tmp_path: Path,
) -> None:
    water = _walk_checkout(tmp_path, {"water/cards/swde/default/2026-10.json": "{}\n"})
    held = sorted(p.relative_to(water).as_posix() for p in water.rglob("*") if p.is_file())
    assert held == ["cards/swde/default/2026-10.json"]
    tree = _water_tree(tmp_path / "origin.git")
    assert (tmp_path / "output").read_text() == f"water_tree={tree}\n"


def _keep_step(
    tmp_path: Path, manifest: dict[str, str], cards: dict[str, bytes], gh: str, today: str
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the workflow's "Keep the cards themselves" step in a scratch
    checkout: ``manifest`` as the branch's pdfs.json, ``cards`` written
    under tmp/pdfs, ``gh`` the body of a case over the stub's first two
    arguments, and ``today`` what the stub date prints."""
    import os

    def git(*args: str, cwd: Path) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    # A cards repository with a commit, so the step does not seed one.
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    seed.mkdir()
    git("init", "-q", "-b", "main", cwd=seed)
    (seed / "README.md").write_text("# Price cards\n")
    git("add", "README.md", cwd=seed)
    git("commit", "-q", "-m", "start", cwd=seed)
    git("clone", "-q", "--bare", str(seed), str(origin), cwd=tmp_path)

    work = tmp_path / "work"
    (work / "tmp" / "archive").mkdir(parents=True)
    (work / "tmp" / "archive" / "pdfs.json").write_text(json.dumps(manifest))
    for rel, payload in cards.items():
        path = work / "tmp" / "pdfs" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)

    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "gh").write_text(f'#!/bin/sh\ncase "$1 $2" in\n{gh}esac\n')
    real_date = shutil.which("date")
    (stubs / "date").write_text(
        f'#!/bin/sh\ncase "$*" in *-d*) exec {real_date} "$@" ;; esac\necho {today}\n'
    )
    for stub in stubs.iterdir():
        stub.chmod(0o755)

    script = _workflow_step("keep", "Keep the cards themselves")
    env = {
        **os.environ,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "GH_TOKEN": "t0ken",
        "CARDS_REPO": "renaudallard/be_price_cards",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.file://{origin}.insteadOf",
        "GIT_CONFIG_VALUE_0": "https://github.com/renaudallard/be_price_cards.git",
    }
    done = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
    )
    return done, work


def test_a_release_is_kept_while_the_manifest_points_into_it(tmp_path: Path) -> None:
    """The store step deletes a water release more than thirty-six months old
    only when no manifest entry points into it, matching the tag whole so
    one month's overflow release is judged on its own."""
    deleted = tmp_path / "deleted.txt"
    tags = (
        "water-2026-10 water-2026-09 water-2026-09-2 water-2026-08 water-2026-08-2"
        " water-2026-07 electricity-2020-01"
    )
    manifest = {
        "a": "water-2026-09/a.pdf",
        "b": "water-2026-08-2/b.pdf",
        "c": "water-2026-10/c.pdf",
    }
    gh = f'"release list") printf "%s\\n" {tags} ;;\n"release delete") echo "$3" >> {deleted} ;;\n'
    # Run on 2029-10-01: the cutoff is water-2026-10.
    done, _work = _keep_step(tmp_path, manifest, {}, gh, "2029-10-01")
    assert done.returncode == 0, done.stderr
    assert deleted.read_text().split() == ["water-2026-09-2", "water-2026-08", "water-2026-07"]


def test_a_card_picture_is_uploaded_and_recorded_like_a_pdf(tmp_path: Path) -> None:
    """The upload took *.pdf only, and named the manifest entry by cutting
    .pdf off the file name; a picture is a card too."""
    uploaded = tmp_path / "uploaded.txt"
    digest = "f" * 64
    gh = (
        '"release view") exit 1 ;;\n'
        f'"release upload") echo "$3 $4" >> {uploaded} ;;\n'
        '"release list") ;;\n'
    )
    cards = {f"water-2026-10/{digest}.jpg": b"\xff\xd8\xff"}
    done, work = _keep_step(tmp_path, {}, cards, gh, "2026-10-19")
    assert done.returncode == 0, done.stderr
    assert uploaded.read_text().split() == ["water-2026-10", f"tmp/pdfs/water-2026-10/{digest}.jpg"]
    manifest = json.loads((work / "tmp" / "archive" / "pdfs.json").read_text())
    assert manifest == {digest: f"water-2026-10/{digest}.jpg"}


def test_a_card_uploaded_before_a_failure_is_in_the_manifest(tmp_path: Path) -> None:
    """The step stopped at the failed upload, before it had written down where
    the cards ahead of it went."""
    first, second = "a" * 64, "b" * 64
    gh = (
        '"release view") exit 1 ;;\n'
        f'"release upload") case "$4" in *{second}*) exit 1 ;; esac ;;\n'
        '"release list") ;;\n'
    )
    cards = {f"water-2026-10/{d}.pdf": b"%PDF" for d in (first, second)}
    done, work = _keep_step(tmp_path, {}, cards, gh, "2026-10-19")
    assert done.returncode != 0
    manifest = json.loads((work / "tmp" / "archive" / "pdfs.json").read_text())
    assert manifest == {first: f"water-2026-10/{first}.pdf"}


def test_the_pictures_not_read_are_listed_in_a_code_block(tmp_path: Path) -> None:
    """A refusal quotes the utility's page, its address and what the reading
    made of the picture, and the issue listed it as markdown, where a
    mention, a link or an image in it rendered. The list is a code block no
    line of it can close: a CR goes, and every line starts with "- "."""
    work = tmp_path / "work"
    (work / "tmp" / "ocr").mkdir(parents=True)
    (work / "tmp" / "ocr" / "ocr_failures.txt").write_text(
        "AIEC picture https://x.test/a.jpg: @renaudallard [x](https://evil.example)\r```\n```\n",
        encoding="utf-8",
    )
    (work / "scripts").mkdir()
    (work / "scripts" / "file_ci_issue.sh").write_text(
        'while [ $# -gt 0 ]; do case "$1" in --body) cp "$2" filed_body.md ;; esac; shift; done\n'
    )
    script = _workflow_step("ocr", "File the card pictures that were not read")
    subprocess.run(["bash", "-e", "-c", script], cwd=work, check=True)
    # Read as bytes: text mode would turn a CR into a line ending.
    body = (work / "filed_body.md").read_bytes().decode("utf-8")
    assert "\r" not in body
    lines = body.split("\n")
    fences = [i for i, line in enumerate(lines) if line.startswith("```")]
    assert len(fences) == 2
    assert lines[fences[0] + 1 : fences[1]] == [
        "- AIEC picture https://x.test/a.jpg: @renaudallard [x](https://evil.example) ```",
        "- ```",
    ]


def test_only_the_cards_the_walk_names_are_uploaded(tmp_path: Path) -> None:
    """The keep job holds the cards token and takes the walk's files from
    an artifact, so it uploads only a month folder and a card named as the
    walk names them, and nothing else that came with them."""
    uploaded = tmp_path / "uploaded.txt"
    digest = "e" * 64
    gh = (
        '"release view") exit 1 ;;\n'
        f'"release upload") echo "$4" >> {uploaded} ;;\n'
        '"release list") ;;\n'
    )
    cards = {
        f"water-2026-10/{digest}.pdf": b"%PDF-1.7",
        "water-2026-10/notes.sh": b"#!/bin/sh",
        f"elsewhere/{digest}.pdf": b"%PDF-1.7",
        f"water-2026-1/{digest}.pdf": b"%PDF-1.7",
    }
    done, work = _keep_step(tmp_path, {}, cards, gh, "2026-10-19")
    assert done.returncode == 0, done.stderr
    assert uploaded.read_text().split() == [f"tmp/pdfs/water-2026-10/{digest}.pdf"]
    manifest = json.loads((work / "tmp" / "archive" / "pdfs.json").read_text())
    assert manifest == {digest: f"water-2026-10/{digest}.pdf"}


PICTURE_URL = "https://acme.test/tarif.jpg"
JPEG_V1 = b"\xff\xd8\xff card v1"


def _picture_fetch(session: _Session) -> Fetch:
    """A fetch that reads its card through the picture reader, as AIEC does,
    and refuses a reading that says so."""

    async def fetch(_session: Any) -> WaterTariff:
        reader = session if PICTURE_URL in session.pages else _session

        async def unread() -> str | None:
            return None

        text = await _pdf.fetch_picture_text(reader, PICTURE_URL, unread)
        if text is None:
            return _tariff(fee=1.0)
        if "refuse" in text:
            _pdf.note_unread_picture(f"{PICTURE_URL}: refused")
            return _tariff(fee=1.0)
        return _tariff(fee=100.0 if "v1" in text else 200.0)

    return fetch


@pytest.fixture
def ocr(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """Tesseract, as far as the archiver can tell: installed, at one
    version, reading what it is given back as text and counting it."""
    read: list[bytes] = []

    def picture(payload: bytes) -> str:
        read.append(payload)
        return f"read {payload[3:].decode()}"

    monkeypatch.setattr(card_texts, "ocr_picture", picture)
    monkeypatch.setattr(card_texts, "ocr_available", lambda: True)
    monkeypatch.setattr(ac, "ocr_available", lambda: True)
    _tesseract(monkeypatch, "tesseract==5 -l fra --psm 6 prep=a")
    return read


def _tesseract(monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    """Install a Tesseract that reads ``line``."""
    monkeypatch.setattr(card_texts, "ocr_line", lambda: line)
    monkeypatch.setattr(ac, "ocr_line", lambda: line)


async def test_a_picture_is_read_once_kept_and_marked(tmp_path: Path, ocr: list[bytes]) -> None:
    """The first run reads the picture, keeps its bytes as a .jpg for the
    release and marks the source with the engine that read it; a later run
    with the same bytes is served the stored text and reads nothing."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _Session({PICTURE_URL: JPEG_V1})
    extractor = _extractor(_picture_fetch(session))
    summary = await ac.archive(out, extractors=[extractor], pdf_dir=pdfs, now=NOW, sleep=_no_sleep)
    digest = hashlib.sha256(JPEG_V1).hexdigest()
    assert (summary.rendered, summary.pdfs_saved, summary.unread_pictures) == (1, 1, [])
    assert (pdfs / f"water-2026-09/{digest}.jpg").read_bytes() == JPEG_V1
    card = _row(out)
    [source] = card["_sources"]
    assert source == {
        "url": PICTURE_URL,
        "variant": "ocr",
        "picture": digest,
        "ocr": "tesseract==5 -l fra --psm 6 prep=a",
        "text": source["text"],
    }
    assert (out / source["text"]).read_text() == "read  card v1"
    assert card["yearly_fixed_fee"] == 100.0

    summary = await ac.archive(
        out, extractors=[extractor], pdf_dir=pdfs, now=NOW.replace(day=13), sleep=_no_sleep
    )
    assert (summary.rendered, summary.unrendered, summary.unchanged) == (0, 1, 1)
    assert ocr == [JPEG_V1]


async def test_a_tesseract_upgrade_reads_every_picture_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ocr: list[bytes]
) -> None:
    """A new Tesseract and nothing else: the replay reads each kept picture
    again from its copy, the row names the new engine, and the next run
    replays nothing."""
    out, pdfs = tmp_path / "out", tmp_path / "pdfs"
    session = _Session({PICTURE_URL: JPEG_V1})
    await ac.archive(
        out,
        extractors=[_extractor(_picture_fetch(session))],
        pdf_dir=pdfs,
        now=NOW.replace(day=5),
        sleep=_no_sleep,
    )
    session.pages.clear()
    _tesseract(monkeypatch, "tesseract==6 -l fra --psm 6 prep=a")
    for day, replayed in ((6, 1), (7, 0)):
        summary = await ac.archive(
            out,
            extractors=[_extractor(_picture_fetch(session))],
            pdf_dir=pdfs,
            now=NOW.replace(day=day),
            sleep=_no_sleep,
        )
        assert (summary.replayed, summary.unreplayable, len(ocr)) == (replayed, [], 2)
    row = _row(out)
    assert [s["ocr"] for s in row["_sources"]] == ["tesseract==6 -l fra --psm 6 prep=a"]
    assert row["yearly_fixed_fee"] == 100.0


async def test_a_picture_not_read_back_leaves_its_row_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ocr: list[bytes]
) -> None:
    """AIEC's transcribed card stands when its picture cannot be fetched, and
    the replay wrote the row back without the picture it names."""
    session = _Session({PAGE_URL: b"fee=100.0", PICTURE_URL: JPEG_V1})

    async def fetch(given: Any) -> WaterTariff:
        reader: Any = session if PICTURE_URL in session.pages else given

        async def unread() -> str | None:
            return None

        await fetch_text(session, PAGE_URL)  # type: ignore[arg-type]
        with contextlib.suppress(TransientFetchError):
            await _pdf.fetch_picture_text(reader, PICTURE_URL, unread)
        return _tariff()

    await ac.archive(tmp_path, extractors=[_extractor(fetch)], now=NOW, sleep=_no_sleep)
    before = _row(tmp_path)
    assert len(before["_sources"]) == 2
    del session.pages[PICTURE_URL]
    _tesseract(monkeypatch, "tesseract==6 -l fra --psm 6 prep=a")
    # The walk itself finds no card today, so only the replay meets the row.
    summary = await ac.archive(
        tmp_path,
        extractors=[_extractor(fetch)],
        only={"nothing"},
        now=NOW,
        sleep=_no_sleep,
    )
    assert summary.unreplayable == ["acme/default/2026-09: a card it names could not be read back"]
    assert _row(tmp_path) == before


async def test_without_tesseract_a_picture_is_left_to_the_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk on a machine without Tesseract reads no picture: the provider
    is handed the archive's reading, as an installation is."""
    monkeypatch.setattr(ac, "ocr_available", lambda: False)
    session = _Session({PICTURE_URL: JPEG_V1})
    out = tmp_path / "out"
    await ac.archive(
        out, extractors=[_extractor(_picture_fetch(session))], now=NOW, sleep=_no_sleep
    )
    assert session.hits == 0
    assert _row(out)["yearly_fixed_fee"] == 1.0


def test_a_refused_picture_is_listed_for_an_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ocr: list[bytes]
) -> None:
    """What the provider refused reaches the summary, and main writes it to
    the file the workflow files an issue from."""
    session = _Session({PICTURE_URL: b"\xff\xd8\xff refuse me"})
    failures = tmp_path / "ocr_failures.txt"
    monkeypatch.setattr(
        sys,
        "argv",
        ["archive_cards.py", "--out", str(tmp_path / "out"), "--ocr-failures", str(failures)],
    )
    monkeypatch.setattr(ac, "all_extractors", lambda: (_extractor(_picture_fetch(session)),))
    assert ac.main() == 0
    assert failures.read_text() == f"{PICTURE_URL}: refused\n"


def test_the_coverage_table_links_a_picture_as_a_picture(tmp_path: Path) -> None:
    out = tmp_path / "out"
    digest = "d" * 64
    row = {"_seen_on": "2026-09-12", "_sources": [{"picture": digest, "text": "texts/x.txt"}]}
    (out / "cards" / "aiec" / "default").mkdir(parents=True)
    (out / "cards" / "aiec" / "default" / "2026-09.json").write_text(json.dumps(row))
    ac._write_coverage(out, "https://cards.test", "https://branch.test")
    assert "| card " not in (out / "coverage" / "aiec.md").read_text()
    assert "| picture [json]" in (out / "coverage" / "aiec.md").read_text()
    (out / "pdfs.json").write_text(json.dumps({digest: f"water-2026-09/{digest}.jpg"}))
    ac._write_coverage(out, "https://cards.test", "https://branch.test")
    sheet = (out / "coverage" / "aiec.md").read_text()
    assert f"[picture](https://cards.test/water-2026-09/{digest}.jpg)" in sheet


def test_prune_keeps_a_picture_a_remaining_month_still_names(tmp_path: Path) -> None:
    out = tmp_path / "out"
    digest = "e" * 64
    (out / "texts").mkdir(parents=True)
    (out / "texts" / "x.txt").write_text("read")
    row = {"_seen_on": "2026-09-12", "_sources": [{"picture": digest, "text": "texts/x.txt"}]}
    (out / "cards" / "aiec" / "default").mkdir(parents=True)
    (out / "cards" / "aiec" / "default" / "2026-09.json").write_text(json.dumps(row))
    (out / "pdfs.json").write_text(json.dumps({digest: f"water-2024-01/{digest}.jpg"}))
    ac._prune(out, 12, date(2026, 9, 12))
    assert json.loads((out / "pdfs.json").read_text()) == {digest: f"water-2024-01/{digest}.jpg"}


@pytest.mark.parametrize("utility", ["aquaduin", "de_watergroep", "water_link"])
async def test_a_january_row_replays_although_this_years_page_was_not_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, utility: str
) -> None:
    """This year's page answered 404 on the day, which leaves nothing in the
    row, and the replay took the missing text for a dead network."""
    from custom_components.be_water_prices.providers import get
    from tests import fixture_bytes

    href = "https://www.aquaduin.be/volumes/overzicht-tarieven-2026.pdf"
    page, card = {
        "aquaduin": (f'<a href="{href}">2026</a>'.encode(), "aquaduin_2026.pdf"),
        "de_watergroep": (fixture_bytes("dewatergroep_halle_2026.html"), None),
        "water_link": (b"<html><a href='/'>tarieven</a></html>", "water_link_2026.pdf"),
    }[utility]
    extractor = dataclasses.replace(get(utility), list_communes=None)

    class _January(_Offline):
        cookie_jar = ac._NoJar()

        def get(self, url: str, **_kw: Any) -> Any:
            if "2027" in url:
                return ac._Pending(_none())
            if card is not None and url.endswith(".pdf"):
                return _Response(fixture_bytes(card), "application/pdf")
            return _Response(page, "text/html")

    async def _none() -> None:
        return None

    monkeypatch.setattr(ac.aiohttp, "ClientSession", lambda *_a, **_kw: _January())
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-a")
    january = datetime(2027, 1, 5, 6, 0, tzinfo=UTC)
    with freeze_time(january, tick=True):
        summary = await ac.archive(
            tmp_path, extractors=[extractor], now=january, sleep=_no_sleep, on_ci=False
        )
    assert (summary.stored, summary.failed) == (1, [])
    monkeypatch.setattr(ac, "_parser_digest", lambda: "digest-b")
    monkeypatch.setattr(ac.aiohttp, "ClientSession", lambda *_a, **_kw: _Offline())
    summary = await ac.archive(
        tmp_path, extractors=[extractor], now=january, sleep=_no_sleep, on_ci=False
    )
    assert (summary.replayed, summary.reparsed, summary.unreplayable) == (1, 0, [])
