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

"""fixture_drift: transient upstream failures must not be treated as errors."""

from __future__ import annotations

import asyncio
import io
import re
import subprocess
import sys
from dataclasses import replace
from datetime import date
from pathlib import Path

import aiohttp
import pytest
import yaml  # type: ignore[import-untyped]

from custom_components.be_water_prices.providers.base import (
    ExtractorError,
    TransientFetchError,
    WaterTariff,
)
from scripts.fixture_drift import FixtureCheck, _check_one, _render


def _dummy_tariff(_payload: bytes) -> WaterTariff:
    return WaterTariff(
        utility="test",
        region="flanders",
        valid_from=date(2026, 1, 1),
        valid_until=date(2026, 12, 31),
        publication_label="test",
        source_url="https://example.invalid/",
        yearly_fixed_fee=0.0,
    )


async def test_transient_live_fetch_is_skipped_not_errored() -> None:
    async def _raise_transient(_session: aiohttp.ClientSession) -> WaterTariff:
        raise TransientFetchError("HTTP 503")

    chk = FixtureCheck(
        label="TEST",
        fixture="vivaqua_linear_2026.html",
        parse_fixture=_dummy_tariff,
        fetch_live=_raise_transient,
    )
    result = await _check_one(session=None, chk=chk)  # type: ignore[arg-type]
    # error is None -> not counted in the exit code -> no false GitHub issue.
    assert result.error is None
    assert result.skipped is not None
    assert "transient" in result.skipped.lower()


async def test_hard_live_fetch_is_errored() -> None:
    async def _raise_hard(_session: aiohttp.ClientSession) -> WaterTariff:
        raise ExtractorError("HTTP 404 gone")

    chk = FixtureCheck(
        label="TEST",
        fixture="vivaqua_linear_2026.html",
        parse_fixture=_dummy_tariff,
        fetch_live=_raise_hard,
    )
    result = await _check_one(session=None, chk=chk)  # type: ignore[arg-type]
    assert result.error is not None
    assert result.skipped is None


async def test_live_fetch_past_the_budget_is_errored(monkeypatch: pytest.MonkeyPatch) -> None:
    """The integration gives up on the same budget, so this is not drift
    to skip on a blip but a card users cannot load."""

    async def _slow(_session: aiohttp.ClientSession) -> WaterTariff:
        await asyncio.sleep(2)
        return _dummy_tariff(b"")

    chk = FixtureCheck(
        label="TEST",
        fixture="vivaqua_linear_2026.html",
        parse_fixture=_dummy_tariff,
        fetch_live=_slow,
    )
    monkeypatch.setattr("scripts.fixture_drift.FETCH_BUDGET_S", 0.05)
    result = await _check_one(session=None, chk=chk)  # type: ignore[arg-type]
    assert result.error == "live fetch did not finish within 0.05 s"
    assert result.skipped is None


async def test_transient_skip_marks_the_run_incomplete() -> None:
    """A blip must not be reported as a clean, drift-free run.

    The workflow comments "Drift cleared. Safe to close." on any open drift
    issue when the run comes back clean. A utility that was merely
    unreachable was never actually checked, so that comment would be wrong.
    """

    async def _raise_transient(_session: aiohttp.ClientSession) -> WaterTariff:
        raise TransientFetchError("HTTP 503")

    chk = FixtureCheck(
        label="TEST",
        fixture="vivaqua_linear_2026.html",
        parse_fixture=_dummy_tariff,
        fetch_live=_raise_transient,
    )
    result = await _check_one(session=None, chk=chk)  # type: ignore[arg-type]
    assert result.transient is True


async def test_ci_blocked_skip_does_not_mark_the_run_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The permanently blocked utility is expected, so it stays quiet.

    Treating it as incomplete would suppress the cleared comment forever.
    """
    from scripts.fixture_drift import CI_BLOCKED

    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    async def _never_called(_session: aiohttp.ClientSession) -> WaterTariff:
        raise AssertionError("must not fetch a CI-blocked utility")

    label = next(iter(CI_BLOCKED))
    chk = FixtureCheck(
        label=label,
        fixture="vivaqua_linear_2026.html",
        parse_fixture=_dummy_tariff,
        fetch_live=_never_called,
    )
    result = await _check_one(session=None, chk=chk)  # type: ignore[arg-type]
    assert result.skipped is not None
    assert result.transient is False


async def test_a_ci_blocked_check_runs_off_the_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """The skip message says to rerun locally, so a local run must not skip too."""
    from scripts.fixture_drift import CI_BLOCKED

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    fetched = False

    async def _fetch(_session: aiohttp.ClientSession) -> WaterTariff:
        nonlocal fetched
        fetched = True
        return _dummy_tariff(b"")

    chk = FixtureCheck(
        label=next(iter(CI_BLOCKED)),
        fixture="vivaqua_linear_2026.html",
        parse_fixture=_dummy_tariff,
        fetch_live=_fetch,
    )
    result = await _check_one(session=None, chk=chk)  # type: ignore[arg-type]
    assert fetched
    assert result.skipped is None
    assert result.error is None
    assert result.deltas == []


def test_every_ci_blocked_label_matches_a_real_check() -> None:
    """The skip is keyed by a free-text label, so it can silently desync.

    Renaming a CHECKS label while tidying leaves CI_BLOCKED pointing at
    nothing: the utility is fetched on the runner after all, its CDN
    answers 403, and the weekly workflow opens a "fixtures need refresh"
    issue every Sunday for a utility that is not broken. The existing
    skip test builds its FixtureCheck from CI_BLOCKED itself, so it
    cannot notice.
    """
    from scripts.fixture_drift import CHECKS, CI_BLOCKED

    labels = {check.label for check in CHECKS}
    assert set(CI_BLOCKED) <= labels, (
        f"CI_BLOCKED names labels no check carries: {sorted(set(CI_BLOCKED) - labels)}"
    )


def test_the_vat_rates_a_page_prints_are_no_drift() -> None:
    """A fee's rate put beside water's is for the live check to judge. A
    tuple in the table stopped the report, and every other utility's with it."""
    from dataclasses import replace

    from scripts.fixture_drift import _diff

    fixture = replace(_dummy_tariff(b""), printed_vat_rates=(0.06,))
    assert _diff(fixture, replace(fixture, printed_vat_rates=(0.06, 0.21))) == []
    moved = _diff(fixture, replace(fixture, vat_rate=0.12))
    assert [d.field for d in moved] == ["vat_rate"]


def test_diff_reports_a_rate_that_moved_and_nothing_that_did_not() -> None:
    from dataclasses import replace

    from scripts.fixture_drift import _diff

    fixture = _dummy_tariff(b"")
    assert _diff(fixture, fixture) == []
    moved = replace(fixture, basis_eur_per_m3=2.0)
    deltas = _diff(replace(fixture, basis_eur_per_m3=2.0111), moved)
    assert [d.field for d in deltas] == ["basis_eur_per_m3"]
    # A move inside the rounding threshold is noise.
    assert _diff(replace(fixture, basis_eur_per_m3=2.0005), moved) == []


@pytest.mark.parametrize(
    ("outcome", "expected_rc"),
    [("clean", 0), ("transient", 2), ("hard", 1)],
)
async def test_run_exit_code_follows_the_worst_outcome(
    monkeypatch: pytest.MonkeyPatch, outcome: str, expected_rc: int
) -> None:
    """Exit 2 keeps a blip from either opening or closing an issue."""
    from scripts import fixture_drift

    async def _fetch(_session: aiohttp.ClientSession) -> WaterTariff:
        if outcome == "transient":
            raise TransientFetchError("HTTP 503")
        if outcome == "hard":
            raise ExtractorError("gone")
        return _dummy_tariff(b"")

    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(
        fixture_drift,
        "CHECKS",
        [
            FixtureCheck(
                label="TEST",
                fixture="vivaqua_linear_2026.html",
                parse_fixture=_dummy_tariff,
                fetch_live=_fetch,
            )
        ],
    )
    _results, rc, cache = await fixture_drift._run()
    assert rc == expected_rc
    assert cache is None


def test_main_prints_an_error_utf8_cannot_carry_as_an_escape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """aiohttp reads a header byte that is not UTF-8 as half a surrogate
    pair, and a redirect to a moved page quotes its path whole. Printed to a
    strict stream the report raised once every check had run, and the
    workflow filed a crash in place of the error. It is printed as an
    escape, the same bytes on every run."""
    from scripts import fixture_drift

    async def moved(_session: aiohttp.ClientSession) -> WaterTariff:
        raise ExtractorError("https://acme.test/x redirected to /404/\udcff: the page moved")

    check = FixtureCheck("TEST", "vivaqua_linear_2026.html", _dummy_tariff, moved)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(fixture_drift, "CHECKS", [check])
    monkeypatch.setattr(sys, "argv", ["fixture_drift.py"])
    printed = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(printed, encoding="utf-8"))
    assert fixture_drift.main() == 1
    sys.stdout.flush()
    error = "live fetch failed: https://acme.test/x redirected to /404/\\udcff: the page moved"
    assert f"- **TEST**: `{error}`" in printed.getvalue().decode("utf-8")


async def test_what_a_utility_serves_reaches_the_issue_as_code(tmp_path: Path) -> None:
    """The report is the fixture-drift issue's body, and an error or a skip
    quotes what the utility answered: as it came, a mention, a link, an
    image and an issue reference in it rendered, and a crash's traceback ran
    on as lines of markdown, one of them a forged item. Each item is quoted
    as code, a span per line, and the workflow's fingerprint takes one line
    per drifted field, per error and per skip. The issue posts the report in
    a code block on top (test_workflows.py)."""
    crafted = "@renaudallard [fix](https://evil.example/phish) ![](https://evil.example/p.png) #1"

    async def moved(_session: aiohttp.ClientSession) -> WaterTariff:
        return replace(_dummy_tariff(b""), yearly_fixed_fee=12.0)

    async def failing(_session: aiohttp.ClientSession) -> WaterTariff:
        raise ExtractorError(f"HTTP 404 {crafted}")

    async def crashing(_session: aiohttp.ClientSession) -> WaterTariff:
        raise RuntimeError(f"{crafted}\r\n- **forged**: item")

    async def blip(_session: aiohttp.ClientSession) -> WaterTariff:
        raise TransientFetchError(f"HTTP 503 {crafted}")

    fetches = {"A": moved, "B": failing, "C": crashing, "D": blip}
    results = [
        await _check_one(
            None,  # type: ignore[arg-type]
            FixtureCheck(label, "vivaqua_linear_2026.html", _dummy_tariff, fetch),
        )
        for label, fetch in fetches.items()
    ]
    work = tmp_path / "work"
    (work / "tmp" / "report").mkdir(parents=True)
    report = _render(results)
    (work / "tmp" / "report" / "report.md").write_text(report, encoding="utf-8")
    (work / "scripts").mkdir()
    (work / "scripts" / "file_ci_issue.sh").write_text(
        'while [ $# -gt 0 ]; do case "$1" in\n'
        '  --fingerprint) cp "$2" filed_fingerprint.txt ;;\n'
        "esac; shift; done\n"
    )
    workflow = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "fixture_drift.yml"
    steps = yaml.safe_load(workflow.read_text())["jobs"]["file"]["steps"]
    script = next(s["run"] for s in steps if s.get("name") == "Open or update fixture-drift issue")
    subprocess.run(
        ["bash", "-e", "-c", re.sub(r"\$\{\{[^}]*\}\}", "x", script)], cwd=work, check=True
    )

    outside = re.sub(r"`[^`]*`", "", report)
    for markup in ("@renaudallard", "evil.example", "#1", "**forged**", "\r"):
        assert markup not in outside, markup
    fingerprint = (work / "filed_fingerprint.txt").read_text(encoding="utf-8").splitlines()
    assert [line[:9] for line in fingerprint] == [
        "| utility",
        "| A | `ye",
        "- **B**: ",
        "- **C**: ",
        "- **D**: ",
    ]
    assert fingerprint[3].startswith("- **C**: `live fetch crashed:`<br>`Traceback ")


@pytest.mark.parametrize(
    ("label", "fixture"),
    [
        ("Farys (Gent-centrum default)", "farys_gent_2026.json"),
        ("Farys (Zaventem)", "farys_zaventem_2026.json"),
    ],
)
async def test_a_farys_fixture_is_compared_with_its_own_commune(
    monkeypatch: pytest.MonkeyPatch, label: str, fixture: str
) -> None:
    from custom_components.be_water_prices.providers import farys
    from scripts import fixture_drift
    from tests import fixture_html

    asked: list[str] = []

    async def post(_session: object, commune: str) -> str:
        asked.append(commune)
        return fixture_html(fixture)

    monkeypatch.setattr(farys, "_post_for_commune", post)
    [check] = [c for c in fixture_drift.CHECKS if c.label == label]
    await check.fetch_live(None)  # type: ignore[arg-type]
    selected = re.search(r"value=.u0022(\d+).u0022 selected=", fixture_html(fixture))
    assert selected is not None and asked == [selected.group(1)]
