# Copyright (c) 2026, Renaud Allard <renaud@allard.it>
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice,
#    this list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

"""Tests for the live-check transient-vs-real failure classification.

A brief upstream hiccup (timeout, connection reset, HTTP 5xx) must be
reported as TRANSIENT so the daily workflow retries it but does not open
a false GitHub issue; only a genuine parse / shape / 4xx failure is FAIL.
"""

from __future__ import annotations

import asyncio
import io
import ssl
import sys
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from custom_components.be_water_prices.providers._pdf import _http_error, fetch_text
from custom_components.be_water_prices.providers.base import (
    ExtractorError,
    TransientFetchError,
)
from scripts.live_check import (
    EXIT_REAL_FAIL,
    EXIT_TRANSIENT,
    CheckResult,
    _check_one,
    _exit_code,
    _render,
)

# --- HTTP status mapping -----------------------------------------------------


def test_http_error_5xx_and_429_are_transient() -> None:
    for status in (500, 502, 503, 504, 429):
        assert isinstance(_http_error("https://x", status), TransientFetchError)


def test_http_error_4xx_is_real_not_transient() -> None:
    # 404 (moved) and 403 (forbidden) mean the page changed: a real
    # failure that should still open an issue.
    for status in (400, 403, 404, 410):
        err = _http_error("https://x", status)
        assert isinstance(err, ExtractorError)
        assert not isinstance(err, TransientFetchError)


# --- network errors are wrapped as transient ---------------------------------


class _RaisingCtx:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def __aenter__(self) -> object:
        raise self._exc

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _RaisingSession:
    """Minimal stand-in whose ``get`` blows up inside the request."""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def get(self, *args: object, **kwargs: object) -> _RaisingCtx:
        return _RaisingCtx(self._exc)


async def test_fetch_text_wraps_timeout_as_transient() -> None:
    session = _RaisingSession(TimeoutError())
    with pytest.raises(TransientFetchError):
        await fetch_text(session, "https://example.test")  # type: ignore[arg-type]


async def test_fetch_text_wraps_connection_error_as_transient() -> None:
    session = _RaisingSession(aiohttp.ClientConnectionError("reset"))
    with pytest.raises(TransientFetchError):
        await fetch_text(session, "https://example.test")  # type: ignore[arg-type]


# --- _check_one status classification ----------------------------------------


def _fake_extractor(fetch: object) -> SimpleNamespace:
    return SimpleNamespace(id="x", label="X", region="flanders", fetch=fetch)


async def test_check_one_transient_fetch_error_is_transient() -> None:
    async def fetch(_session: object) -> None:
        raise TransientFetchError("HTTP 503 fetching https://x")

    result = await _check_one(None, _fake_extractor(fetch))  # type: ignore[arg-type]
    assert result.status == "TRANSIENT"


async def test_check_one_certificate_that_does_not_verify_is_fail() -> None:
    """The fetch helpers wrap aiohttp's certificate error as transient, but
    a host that changed its chain does not heal on its own."""
    key: Any = SimpleNamespace(host="x", port=443, is_ssl=True)
    refused = aiohttp.ClientConnectorCertificateError(
        key, ssl.SSLCertVerificationError(1, "unable to get local issuer certificate")
    )

    async def fetch(_session: object) -> None:
        try:
            raise refused
        except aiohttp.ClientError as err:
            raise TransientFetchError(f"network error fetching https://x: {err}") from err

    result = await _check_one(None, _fake_extractor(fetch))  # type: ignore[arg-type]
    assert result.status == "FAIL"
    assert "SSLCertVerificationError" in result.detail


async def test_check_one_extractor_error_is_fail() -> None:
    async def fetch(_session: object) -> None:
        raise ExtractorError("could not locate the year header")

    result = await _check_one(None, _fake_extractor(fetch))  # type: ignore[arg-type]
    assert result.status == "FAIL"


async def test_check_one_unexpected_exception_is_fail() -> None:
    async def fetch(_session: object) -> None:
        raise ValueError("boom")

    result = await _check_one(None, _fake_extractor(fetch))  # type: ignore[arg-type]
    assert result.status == "FAIL"


async def test_check_one_past_the_budget_is_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """A card that parses slower than the integration waits is broken for
    users, who get the time-out and keep their held card, so it is a
    failure and not a hiccup to retry quietly."""
    from custom_components.be_water_prices.providers import WaterTariff

    async def fetch(_session: object) -> WaterTariff:
        await asyncio.sleep(2)
        return WaterTariff(
            utility="x",
            region="flanders",
            valid_from=date(date.today().year, 1, 1),
            valid_until=date(date.today().year, 12, 31),
            publication_label="x",
            source_url="https://example.invalid/",
            yearly_fixed_fee=100.0,
            basis_eur_per_m3=2.0,
        )

    monkeypatch.setattr("scripts.live_check.FETCH_BUDGET_S", 0.05)
    result = await _check_one(None, _fake_extractor(fetch))  # type: ignore[arg-type]
    assert result.status == "FAIL"
    assert result.detail == "did not finish within 0.05 s"


async def test_check_one_timeout_of_its_own_keeps_its_traceback() -> None:
    """A bare TimeoutError from the extractor is not the budget running out."""

    async def fetch(_session: object) -> None:
        raise TimeoutError

    result = await _check_one(None, _fake_extractor(fetch))  # type: ignore[arg-type]
    assert result.status == "FAIL"
    assert "Traceback" in result.detail


# --- exit-code bitmask -------------------------------------------------------


def _result(status: str) -> CheckResult:
    return CheckResult("x", "X", "flanders", status, "detail")


def test_exit_code_transient_only_sets_bit_2_not_bit_1() -> None:
    rc = _exit_code([_result("OK"), _result("TRANSIENT"), _result("SKIP")])
    assert rc & EXIT_REAL_FAIL == 0
    assert rc & EXIT_TRANSIENT


def test_exit_code_real_fail_sets_bit_1() -> None:
    rc = _exit_code([_result("FAIL"), _result("TRANSIENT")])
    assert rc & EXIT_REAL_FAIL
    assert rc & EXIT_TRANSIENT


def test_exit_code_all_clean_is_zero() -> None:
    assert _exit_code([_result("OK"), _result("OK"), _result("SKIP")]) == 0


# --- report rendering --------------------------------------------------------


def test_render_reports_transient_without_a_failure_banner() -> None:
    out = _render([_result("OK"), _result("TRANSIENT")])
    assert "No regressions" in out
    assert "1 transient" in out
    assert "checks failed" not in out


def test_a_detail_is_shown_as_code_spans() -> None:
    """A detail can quote what a utility serves, and the report is posted as
    an issue: as it came, a mention, a link, an image and an issue reference
    would all render, and a CR would end the table row. Each line of a
    detail is a code span of its own, no backtick of its own to close it and
    its pipes escaped, the spans apart on a <br>. A blank one leaves the
    cell empty."""
    detail = (
        "ExtractorError: `Zen` @renaudallard [fix](https://evil.example/phish)\r\n"
        "![](https://evil.example/pixel.png) see #1 a|b <!-- x\r::warning title=spoofed::fake"
    )
    out = _render(
        [
            CheckResult("x", "X", "flanders", "FAIL", detail),
            CheckResult("y", "Y", "flanders", "FAIL", "``"),
        ]
    )
    assert "\r" not in out
    rows = [row for row in out.split("\n") if "| FAIL |" in row]
    assert rows == [
        "| X | flanders | FAIL | `ExtractorError: Zen @renaudallard [fix](https://evil.example/phish)`"
        "<br>`![](https://evil.example/pixel.png) see #1 a\\|b <!-- x`"
        "<br>`::warning title=spoofed::fake` |",
        "| Y | flanders | FAIL |  |",
    ]


def test_main_prints_a_detail_utf8_cannot_carry_as_an_escape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """aiohttp reads a header byte that is not UTF-8 as half a surrogate
    pair, and a redirect to a moved page quotes its path whole. Printed to a
    strict stream the report raised once every check had run, and the
    workflow filed a crash in place of the failure. It is printed as an
    escape, the same bytes on every run."""
    from scripts import live_check

    detail = "https://acme.test/x redirected to /404/\udcff: the page moved or was removed"

    async def run(_texts: Path | None) -> tuple[list[CheckResult], int, None]:
        return [CheckResult("acme", "Acme", "flanders", "FAIL", detail)], EXIT_REAL_FAIL, None

    monkeypatch.setattr(live_check, "_run", run)
    monkeypatch.setattr(sys, "argv", ["live_check.py"])
    printed = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(printed, encoding="utf-8"))
    assert live_check.main() == EXIT_REAL_FAIL
    sys.stdout.flush()
    escaped = "redirected to /404/\\udcff: the page moved"
    assert f"| Acme | flanders | FAIL | `https://acme.test/x {escaped} or was removed` |" in (
        printed.getvalue().decode("utf-8")
    )


def test_render_names_what_it_could_not_check() -> None:
    """A transient row is not an all-clear, and nothing here escalates.

    A host that answers 5xx or 429 permanently lands in this branch on
    every run, forever, with no counter and no issue. The least the
    report can do is stop implying the utility was checked.
    """
    out = _render([_result("OK"), _result("TRANSIENT")])
    assert "could not be checked this run" in out


def test_every_ci_blocked_key_matches_a_real_extractor() -> None:
    """Nothing referenced this map, so a typo in it was invisible.

    A key that matches no extractor means the utility is fetched on the
    runner after all, its CDN answers 403, _http_error calls that a real
    failure, and the daily workflow opens -- then comments on, every day,
    forever -- an issue for a utility that works fine for real users.
    """
    from custom_components.be_water_prices.providers import all_extractors
    from scripts.live_check import CI_BLOCKED

    ids = {extractor.id for extractor in all_extractors()}
    assert set(CI_BLOCKED) <= ids, (
        f"CI_BLOCKED names extractors that do not exist: {sorted(set(CI_BLOCKED) - ids)}"
    )


async def test_a_ci_blocked_extractor_is_skipped_without_fetching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The skip has to happen before the fetch, not after it fails."""
    from custom_components.be_water_prices.providers import WaterExtractor, WaterTariff
    from scripts.live_check import CI_BLOCKED, _check_one

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    blocked_id = next(iter(CI_BLOCKED))

    async def _never_called(_session: aiohttp.ClientSession) -> WaterTariff:
        raise AssertionError("must not fetch a CI-blocked utility")

    extractor = WaterExtractor(
        id=blocked_id, label="blocked", region="flanders", fetch=_never_called
    )
    result = await _check_one(session=None, extractor=extractor)  # type: ignore[arg-type]
    assert result.status == "SKIP"


async def test_a_ci_blocked_extractor_is_checked_off_the_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The skip message says to rerun locally, so a local run must not skip too."""
    from datetime import date

    from custom_components.be_water_prices.providers import WaterExtractor, WaterTariff
    from scripts.live_check import CI_BLOCKED, _check_one

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    blocked_id = next(iter(CI_BLOCKED))
    fetched = False

    async def _fetch(_session: aiohttp.ClientSession) -> WaterTariff:
        nonlocal fetched
        fetched = True
        return WaterTariff(
            utility=blocked_id,
            region="flanders",
            valid_from=date(date.today().year, 1, 1),
            valid_until=date(date.today().year, 12, 31),
            publication_label="local",
            source_url="https://example.invalid/",
            yearly_fixed_fee=100.0,
            basis_eur_per_m3=2.0,
        )

    extractor = WaterExtractor(id=blocked_id, label="blocked", region="flanders", fetch=_fetch)
    result = await _check_one(session=None, extractor=extractor)  # type: ignore[arg-type]
    assert fetched
    assert result.status == "OK"


def test_validate_refuses_an_implausible_tariff() -> None:
    """The plausibility windows were never exercised by anything."""
    from dataclasses import replace
    from datetime import date

    from custom_components.be_water_prices.providers import WaterTariff
    from scripts.live_check import _validate

    sane = WaterTariff(
        utility="x",
        region="flanders",
        valid_from=date(date.today().year, 1, 1),
        valid_until=date(date.today().year, 12, 31),
        publication_label="x",
        source_url="https://example.invalid/",
        yearly_fixed_fee=100.0,
        basis_eur_per_m3=2.0,
    )
    assert _validate(sane, "flanders") is None
    assert "region mismatch" in (_validate(sane, "wallonia") or "")
    assert "yearly_fixed_fee" in (
        _validate(replace(sane, yearly_fixed_fee=900.0), "flanders") or ""
    )
    assert "volumetric rate" in (_validate(replace(sane, basis_eur_per_m3=50.0), "flanders") or "")
    assert "no volumetric" in (_validate(replace(sane, basis_eur_per_m3=None), "flanders") or "")
    this_year = date.today().year
    for year in (this_year - 2, this_year + 2):
        far = replace(sane, valid_from=date(year, 1, 1), valid_until=None)
        assert "too far" in (_validate(far, "flanders") or "")


def test_validate_refuses_a_card_that_has_run_out() -> None:
    """A 2026 card still on the page in June 2027 read as OK, with a Repair on
    every installation."""
    from dataclasses import replace
    from datetime import timedelta

    from scripts.live_check import _validate

    today = date.today()
    card = _walloon(today.year - 1, 2.7, 0.03)
    assert _validate(replace(card, valid_until=today), "wallonia") is None
    ended = replace(card, valid_until=today - timedelta(days=1))
    assert "no newer one was found" in (_validate(ended, "wallonia") or "")


def test_validate_refuses_a_brussels_card_without_the_intervention() -> None:
    """The fetch serves the card without it when its page cannot be read,
    and a household with BIM status then has no cost: the check says so."""
    from custom_components.be_water_prices.providers import WaterTariff
    from scripts.live_check import _validate

    card = WaterTariff(
        utility="vivaqua",
        region="brussels",
        valid_from=date(date.today().year, 1, 1),
        valid_until=date(date.today().year, 12, 31),
        publication_label="x",
        source_url="https://example.invalid/",
        yearly_fixed_fee=37.95,
        linear_eur_per_m3=2.47,
        social_intervention_first_person=58.70,
        social_intervention_per_extra_person=53.36,
    )
    assert _validate(card, "brussels") is None
    bare = replace(
        card, social_intervention_first_person=0.0, social_intervention_per_extra_person=0.0
    )
    assert "intervention sociale" in (_validate(bare, "brussels") or "")


async def test_a_pdf_the_archive_holds_is_not_rendered_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a checkout of the card archive, a downloaded PDF whose bytes a
    stored row names is served that row's text instead of being rendered,
    and the report says how many were."""
    import hashlib
    import json

    import card_texts  # type: ignore[import-not-found]

    from custom_components.be_water_prices.providers import _pdf
    from custom_components.be_water_prices.providers.base import WaterExtractor, WaterTariff
    from scripts import live_check

    payload = b"%PDF card"
    digest = hashlib.sha256(payload).hexdigest()
    (tmp_path / "texts").mkdir()
    (tmp_path / "texts/abc.txt").write_text("stored text")
    row = tmp_path / "cards/acme/default/2026-09.json"
    row.parent.mkdir(parents=True)
    row.write_text(
        json.dumps(
            {
                "_sources": [
                    {
                        "url": "https://acme.test/card.pdf",
                        "variant": "layout",
                        "text": "texts/abc.txt",
                        "pdf": digest,
                        "readers": card_texts.readers_line(),
                    }
                ]
            }
        )
    )

    class _Chunks:
        async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
            yield payload

    class _Response:
        status = 200
        content_length = None
        content_type = "application/pdf"
        history: tuple[object, ...] = ()
        content = _Chunks()

        async def __aenter__(self) -> _Response:
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

    class _Session:
        def get(self, *_a: object, **_k: object) -> _Response:
            return _Response()

    seen: list[str] = []

    async def fetch(_session: Any) -> WaterTariff:
        text = await _pdf.fetch_pdf_text_layout(_Session(), "https://acme.test/card.pdf")  # type: ignore[arg-type]
        seen.append(text)
        # Dated by the clock, as the file's other cards are: the check
        # fails a card more than a year from today's, and a card fixed in
        # 2026 failed this test from 2028.
        return WaterTariff(
            utility="acme",
            region="flanders",
            valid_from=date(date.today().year, 1, 1),
            valid_until=date(date.today().year, 12, 31),
            publication_label="Tarieven 2026",
            source_url="https://acme.test/card.pdf",
            yearly_fixed_fee=100.0,
            basis_eur_per_m3=2.0,
        )

    def never(_payload: bytes) -> str:
        raise AssertionError("rendered")

    monkeypatch.setattr(_pdf, "extract_pdf_text_layout", never)
    monkeypatch.setattr(
        live_check,
        "all_extractors",
        lambda: (WaterExtractor(id="acme", label="Acme", region="flanders", fetch=fetch),),
    )
    results, rc, cache = await live_check._run(tmp_path)
    assert (rc, seen) == (0, ["stored text"])
    assert cache is not None and (cache.unrendered, cache.rendered) == (1, 0)
    assert (
        "1 of 1 PDFs were served from the archive's texts; 0 were rendered"
        in live_check._render(results, cache)
    )
    assert not live_check._render(results).endswith("rendered._")


# --- commune lists -----------------------------------------------------------


def _communes(count: int) -> tuple[Any, ...]:
    from custom_components.be_water_prices.providers.base import CommuneOption

    return tuple(CommuneOption(id=str(i), label=f"C{i}") for i in range(count))


def _lister_extractor(list_communes: Any, extractor_id: str = "acme") -> Any:
    from custom_components.be_water_prices.providers import WaterExtractor, WaterTariff

    async def fetch(_session: aiohttp.ClientSession) -> WaterTariff:
        return WaterTariff(
            utility=extractor_id,
            region="flanders",
            valid_from=date(date.today().year, 1, 1),
            valid_until=date(date.today().year, 12, 31),
            publication_label="x",
            source_url="https://example.invalid/",
            yearly_fixed_fee=100.0,
            basis_eur_per_m3=2.0,
        )

    async def fetch_for_commune(session: aiohttp.ClientSession, _commune: str) -> WaterTariff:
        return await fetch(session)

    return WaterExtractor(
        id=extractor_id,
        label="Acme",
        region="flanders",
        fetch=fetch,
        fetch_for_commune=fetch_for_commune,
        list_communes=list_communes,
    )


async def test_a_broken_commune_list_fails_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """The config flow drops the commune field when the list fails and
    bills the operator's default commune, so the run has to fail on it,
    under a label of its own that the issue fingerprints separately from
    the default card."""
    from scripts import live_check

    async def broken(_session: aiohttp.ClientSession) -> tuple[Any, ...]:
        raise ExtractorError("could not discover any Acme communes")

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(live_check, "all_extractors", lambda: (_lister_extractor(broken),))
    results, rc, _cache = await live_check._run()
    assert [(r.extractor_id, r.status) for r in results] == [
        ("acme", "OK"),
        ("acme/communes", "FAIL"),
        ("flanders_fixed", "OK"),
        ("vat", "OK"),
    ]
    assert rc & EXIT_REAL_FAIL
    assert "**1 of 4 checks failed.**" in live_check._render(results)
    fingerprint = [
        line.split("|")[1].strip()
        for line in live_check._render(results).splitlines()
        if "| FAIL |" in line
    ]
    assert fingerprint == ["Acme (communes)"]


async def test_a_commune_list_that_times_out_is_transient() -> None:
    from scripts.live_check import _check_communes

    async def slow(_session: aiohttp.ClientSession) -> tuple[Any, ...]:
        raise TransientFetchError("HTTP 503 fetching https://x")

    result = await _check_communes(None, _lister_extractor(slow))  # type: ignore[arg-type]
    assert result.status == "TRANSIENT"


async def test_a_short_commune_list_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dropdown the parser half matches returns a few communes, not an
    error, and the flow would offer just those."""
    from scripts import live_check

    monkeypatch.setitem(live_check.MIN_COMMUNES, "acme", 10)

    def lister(count: int) -> Any:
        async def list_communes(_session: aiohttp.ClientSession) -> tuple[Any, ...]:
            return _communes(count)

        return list_communes

    short = await live_check._check_communes(None, _lister_extractor(lister(9)))  # type: ignore[arg-type]
    full = await live_check._check_communes(None, _lister_extractor(lister(10)))  # type: ignore[arg-type]
    assert (short.status, full.status) == ("FAIL", "OK")
    assert "expected at least 10" in short.detail


async def test_a_ci_blocked_commune_list_is_skipped_without_fetching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts.live_check import CI_BLOCKED, _check_communes

    async def never(_session: aiohttp.ClientSession) -> tuple[Any, ...]:
        raise AssertionError("must not list a CI-blocked utility")

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    extractor = _lister_extractor(never, next(iter(CI_BLOCKED)))
    result = await _check_communes(None, extractor)  # type: ignore[arg-type]
    assert result.status == "SKIP"


def test_every_commune_lister_has_a_floor() -> None:
    """A lister without one only has to return a single commune, and a
    floor keyed on a typo guards nothing."""
    from custom_components.be_water_prices.providers import all_extractors
    from scripts.live_check import MIN_COMMUNES

    listers = {e.id for e in all_extractors() if e.supports_communes}
    assert set(MIN_COMMUNES) == listers


def test_every_card_must_give_the_same_vat_rate() -> None:
    """Each card is billed at the rate it gives, so one that misread it
    stands out only against the others, whatever their region."""
    from scripts.live_check import _check_vat

    agreed = _check_vat(
        {"Farys": _flemish(2026, 100.0, 20.0), "SWDE": _walloon(2026, 2.748, 0.0339)}
    )
    assert agreed is not None and agreed.status == "OK"
    odd = _walloon(2026, 2.748, 0.0339)
    apart = _check_vat({"Farys": _flemish(2026, 100.0, 20.0), "SWDE": replace(odd, vat_rate=0.21)})
    assert apart is not None and apart.status == "FAIL"
    assert "disagree on the VAT rate: Farys 0.06, SWDE 0.21" in apart.detail
    assert _check_vat({}) is None


# The Flemish vastrecht and korting.


def _flemish(year: int, vastrecht: float, korting: float) -> Any:
    from custom_components.be_water_prices.providers.base import WaterTariff

    return WaterTariff(
        utility="x",
        region="flanders",
        valid_from=date(year, 1, 1),
        valid_until=date(year, 12, 31),
        publication_label="x",
        source_url="https://example.invalid/",
        yearly_fixed_fee=vastrecht,
        yearly_fixed_fee_per_resident_discount=korting,
        basis_eur_per_m3=2.0,
    )


def test_the_flemish_cards_of_a_year_must_agree_on_the_vastrecht() -> None:
    """Each card is billed on the vastrecht and korting it prints, so one
    that misread either stands out only against the others."""
    from scripts.live_check import _check_flanders_fixed

    agreed = _check_flanders_fixed(
        {"Farys": _flemish(2026, 100.0, 20.0), "Pidpa": _flemish(2026, 100.0, 20.0)}
    )
    assert agreed is not None and agreed.status == "OK"
    apart = _check_flanders_fixed(
        {"Farys": _flemish(2026, 100.0, 20.0), "Pidpa": _flemish(2026, 100.0, 10.0)}
    )
    assert apart is not None and apart.status == "FAIL"
    assert "2026 cards disagree on the korting: Farys 20.0, Pidpa 10.0" in apart.detail
    assert "on the vastrecht" not in apart.detail
    # January has cards of two years beside each other.
    mixed = _check_flanders_fixed(
        {"Farys": _flemish(2026, 100.0, 20.0), "Pidpa": _flemish(2027, 110.0, 22.0)}
    )
    assert mixed is not None and mixed.status == "OK"
    # Walloon cards carry no korting and are not compared here.
    assert _check_flanders_fixed({"SWDE": _walloon(2026, 2.748, 0.0339)}) is None


# --- the Walloon SPGE figures ------------------------------------------------


def _walloon(year: int, cva: float, fse: float) -> Any:
    from custom_components.be_water_prices.providers.base import WaterTariff

    return WaterTariff(
        utility="x",
        region="wallonia",
        valid_from=date(year, 1, 1),
        valid_until=date(year, 12, 31),
        publication_label="x",
        source_url="https://example.invalid/",
        yearly_fixed_fee=20 * 3.0 + 30 * cva,
        cvd_eur_per_m3=3.0,
        cva_eur_per_m3=cva,
        fse_eur_per_m3=fse,
    )


async def test_a_run_compares_the_walloon_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.be_water_prices.providers.base import WaterExtractor
    from scripts import live_check

    def extractor(uid: str, cva: float) -> WaterExtractor:
        async def fetch(_session: aiohttp.ClientSession) -> Any:
            return _walloon(date.today().year, cva, 0.0339)

        return WaterExtractor(id=uid, label=uid, region="wallonia", fetch=fetch)

    monkeypatch.setattr(
        live_check, "all_extractors", lambda: (extractor("a", 2.748), extractor("b", 2.9))
    )
    results, rc, _cache = await live_check._run()
    [row] = [r for r in results if r.status == "FAIL"]
    assert "disagree on the CVA" in row.detail
    assert rc == EXIT_REAL_FAIL


def test_the_walloon_cards_of_a_year_must_agree_on_the_spge_figures() -> None:
    """Each page is priced on its own figures, so a page that misread one
    stands out only against the others."""
    from scripts.live_check import _check_spge, _exit_code

    agreed = _check_spge(
        {"SWDE": _walloon(2026, 2.748, 0.0339), "CILE": _walloon(2026, 2.748, 0.0339)}
    )
    assert agreed is not None and agreed.status == "OK"
    apart = _check_spge(
        {"SWDE": _walloon(2026, 2.748, 0.0339), "CILE": _walloon(2026, 2.748, 0.0400)}
    )
    assert apart is not None and apart.status == "FAIL"
    assert "disagree on the FSE" in apart.detail
    assert "disagree on the CVA" not in apart.detail
    assert _exit_code([apart]) == EXIT_REAL_FAIL
    # Cards of two years may differ: January has pages on either.
    mixed = _check_spge({"SWDE": _walloon(2025, 2.6, 0.03), "CILE": _walloon(2026, 2.748, 0.0339)})
    assert mixed is not None and mixed.status == "OK"
    # A new year's cards that agree pass: nothing in the code has to move.
    later = _check_spge({"SWDE": _walloon(2027, 2.9, 0.04), "CILE": _walloon(2027, 2.9, 0.04)})
    assert later is not None and later.status == "OK"
    # Nothing Walloon came back: no row at all.
    assert _check_spge({}) is None
