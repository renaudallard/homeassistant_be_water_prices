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

"""Tests for the three-field card IDEN and CIESAC publish."""

from __future__ import annotations

from datetime import date
from types import ModuleType

import pytest

from custom_components.be_water_prices.providers import _walloon_simple, _webdev_card, ciesac, iden
from custom_components.be_water_prices.providers.base import ExtractorError, WaterTariff
from tests import SPGE_CVA_2026, SPGE_FSE_2026, fixture_html


@pytest.fixture(autouse=True)
def _in_2026(monkeypatch: pytest.MonkeyPatch) -> None:
    _today_is(monkeypatch, date(2026, 12, 23))


def _today_is(monkeypatch: pytest.MonkeyPatch, day: date) -> None:
    for module in (_webdev_card, _walloon_simple):
        monkeypatch.setattr(module, "belgian_today", lambda: day)


def _ciesac(*changes: tuple[str, str]) -> WaterTariff:
    return ciesac.parse_tariff(_changed("ciesac_2026.html", *changes))


def _changed(name: str, *changes: tuple[str, str]) -> str:
    """The page with each (old, new) made, every one of them having to bite."""
    page = fixture_html(name)
    for old, new in changes:
        assert old in page, old
        page = page.replace(old, new)
    return page


@pytest.mark.parametrize(
    ("module", "fixture", "cvd", "fse", "since"),
    [
        (iden, "iden_2026.html", 3.3552, SPGE_FSE_2026, date(2026, 1, 1)),
        # CIESAC rounds the FSE up to three decimals.
        (ciesac, "ciesac_2026.html", 3.5, 0.034, date(2026, 4, 1)),
    ],
)
def test_the_operator_s_own_card_is_read(
    module: ModuleType, fixture: str, cvd: float, fse: float, since: date
) -> None:
    """Callmepower carried 3,555 for IDEN and still carries 2,9 for CIESAC."""
    card = module.parse_tariff(fixture_html(fixture))
    assert (card.cvd_eur_per_m3, card.cva_eur_per_m3) == (cvd, SPGE_CVA_2026)
    assert card.fse_eur_per_m3 == fse
    assert card.yearly_fixed_fee == pytest.approx(20 * cvd + 30 * SPGE_CVA_2026)
    assert (card.valid_from, card.valid_until) == (since, date(2026, 12, 31))
    assert card.utility == module.UTILITY_ID
    assert card.source_url == module.SOURCE_URL
    assert "callmepower" not in card.source_url


def test_the_card_is_priced_on_the_spge_figures_it_prints() -> None:
    """The two flat-Wallonia rows sit beside the CVD, so they are read."""
    moved = iden.parse_tariff(
        _changed("iden_2026.html", ("2,7480", "2,8500"), ("0,0339", "0,0400"))
    )
    assert (moved.cva_eur_per_m3, moved.fse_eur_per_m3) == (2.85, 0.04)


def test_the_newest_heading_dates_the_card(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CVA turns on 1 January, the CVD when the ministry allows it. A
    page already showing next year's CVA is next year's card, so a December
    bill is not closed on it; read by any mention of the running year, it
    was this year's."""
    turned = (("Depuis le 1er janvier 2026", "Depuis le 1er janvier 2027"), ("2,7480", "2,8880"))
    card = _ciesac(*turned)
    assert (card.valid_from, card.valid_until) == (date(2027, 1, 1), date(2027, 12, 31))
    assert (card.cvd_eur_per_m3, card.cva_eur_per_m3) == (3.5, 2.888)
    assert card.publication_label == "CIESAC tarification 2027"
    # And still so once the year is there.
    _today_is(monkeypatch, date(2027, 1, 10))
    assert _ciesac(*turned).valid_from == date(2027, 1, 1)


def test_a_page_still_on_last_year_stands_until_the_end_of_march(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _today_is(monkeypatch, date(2027, 1, 10))
    card = _ciesac()
    assert (card.valid_from, card.valid_until) == (date(2026, 4, 1), date(2027, 3, 31))


@pytest.mark.parametrize(
    "heading",
    ["Depuis le 31 février 2026", "Depuis le 1er germinal 2026", "Depuis le 1er janvier 2099"],
)
def test_a_heading_that_dates_nothing_is_refused(heading: str) -> None:
    with pytest.raises(ExtractorError, match="CIESAC"):
        _ciesac(("Depuis le 1er avril 2026", heading))


@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    "tail",
    ["<input " * 100_000, "Depuis le 1er janvier 2026 : " * 50_000, "istribution " * 100_000],
)
def test_the_field_scan_stays_linear(tail: str) -> None:
    """Searched for a value in one pattern, every "<input" on a page with
    no ">" after it read the rest of the page: the square of its length."""
    text = _webdev_card._text_with_field_values('<input value="3,3552">' + tail)
    assert text.startswith("‹3,3552›")
    with pytest.raises(ExtractorError, match="could not locate"):
        iden.parse_tariff(tail)


def test_the_rate_is_not_read_out_of_the_explanatory_section() -> None:
    """The FAQ below repeats every label with no value; only the card counts."""
    page = _changed("iden_2026.html", ('VALUE="3,3552', 'VALUE="x'))
    with pytest.raises(ExtractorError, match="could not locate IDEN's CVD"):
        iden.parse_tariff(page)
