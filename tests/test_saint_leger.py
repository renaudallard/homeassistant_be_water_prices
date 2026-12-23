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

"""Saint-Léger: the transcribed CVD, the decision list, SWDE's CVA and FSE."""

from __future__ import annotations

import dataclasses
from datetime import date

import aiohttp
import pytest

from custom_components.be_water_prices.providers import saint_leger, swde
from custom_components.be_water_prices.providers._postcodes import resolve
from custom_components.be_water_prices.providers.base import ExtractorError, WaterTariff
from tests import SPGE_CVA_2026, SPGE_FSE_2026, fixture_html

_LIST = "saint_leger_redevances_2026.html"
_DECISION_2026 = "Exercice 2026.pdf"


def _list(text: str = _DECISION_2026) -> str:
    """The captured list with its one decision's exercise rewritten."""
    html = fixture_html(_LIST)
    assert html.count(_DECISION_2026) == 1
    return html.replace(_DECISION_2026, text)


def _swde(year: int = 2026) -> WaterTariff:
    card = swde.parse_tariff(fixture_html("swde_2026.html"), year=2026)
    return dataclasses.replace(card, valid_from=date(year, 1, 1))


def test_the_list_holds_the_2026_decision() -> None:
    assert saint_leger.listed_exercises(fixture_html(_LIST)) == {2026: False}


def test_the_2026_card_is_the_decision_with_swde_figures() -> None:
    card = saint_leger.card({2026: False}, _swde())
    assert card.utility == "saint_leger"
    assert card.region == "wallonia"
    assert card.valid_from == date(2026, 1, 1)
    assert card.cvd_eur_per_m3 == 1.7976
    assert card.cva_eur_per_m3 == SPGE_CVA_2026
    assert card.fse_eur_per_m3 == SPGE_FSE_2026
    assert card.vat_rate == 0.06
    assert card.yearly_fixed_fee == pytest.approx(20 * 1.7976 + 30 * SPGE_CVA_2026)
    assert "exercice 2026" in card.publication_label
    assert "pas encore" not in card.publication_label


def test_january_serves_last_year_decision_and_says_so() -> None:
    """The decision goes on the list in February."""
    card = saint_leger.card({2026: False}, _swde(2027))
    assert card.valid_from == date(2027, 1, 1)
    assert card.cvd_eur_per_m3 == 1.7976
    assert "exercice 2027 pas encore publié" in card.publication_label


def test_a_decision_not_transcribed_is_refused() -> None:
    exercises = saint_leger.listed_exercises(_list("Exercice 2027.pdf"))
    assert exercises == {2027: False}
    with pytest.raises(ExtractorError, match=r"2027 .* has not been transcribed"):
        saint_leger.card(exercises, _swde(2027))


def test_a_newer_decision_not_transcribed_is_refused_before_its_year() -> None:
    """Refused while the held card is still good, not on 1 January."""
    exercises = saint_leger.listed_exercises(
        _list(
            f"{_DECISION_2026}</a><a href='x'>Application du tarif relatif à la fourniture "
            "de l’eau de distribution – Exercice 2027.pdf"
        )
    )
    assert exercises == {2026: False, 2027: False}
    with pytest.raises(ExtractorError, match=r"2027 .* has not been transcribed"):
        saint_leger.card(exercises, _swde())


def test_a_list_without_a_decision_is_refused() -> None:
    exercises = saint_leger.listed_exercises(_list("Règlement 2026.pdf"))
    assert exercises == {}
    with pytest.raises(ExtractorError, match="lists no water tariff decision on"):
        saint_leger.card(exercises, _swde())


def test_a_decision_two_years_old_is_refused() -> None:
    with pytest.raises(ExtractorError, match="no water tariff decision for 2028 or 2027"):
        saint_leger.card({2026: False}, _swde(2028))


def test_a_decision_only_for_a_later_year_is_refused() -> None:
    with pytest.raises(ExtractorError, match="no water tariff decision for 2025 or 2024"):
        saint_leger.card({2026: False}, _swde(2025))


async def test_fetch_reads_the_list_and_swde(monkeypatch: pytest.MonkeyPatch) -> None:
    urls: list[str] = []

    async def fake_html(_session: aiohttp.ClientSession, url: str) -> str:
        urls.append(url)
        return fixture_html(_LIST)

    async def fake_swde(_session: aiohttp.ClientSession) -> WaterTariff:
        return _swde()

    monkeypatch.setattr(saint_leger, "fetch_html", fake_html)
    monkeypatch.setattr(swde, "fetch", fake_swde)
    card = await saint_leger.fetch(None)  # type: ignore[arg-type]
    assert urls == [saint_leger.SOURCE_URL]
    assert card.cvd_eur_per_m3 == 1.7976
    assert card.cva_eur_per_m3 == SPGE_CVA_2026


def test_6747_resolves_to_saint_leger() -> None:
    assert resolve("6747") == "saint_leger"


@pytest.mark.parametrize(
    "years",
    [
        "2027 à 2031 inclus",
        "2027 – 2031 inclus",
        "2027-2031",
        "2027 et 2031",
        "2027, 2028 et 2031",
    ],
)
def test_a_decision_for_several_years_is_noticed(years: str) -> None:
    """Others on the list are titled that way. This one was not seen, and the
    2026 CVD was served on."""
    exercises = saint_leger.listed_exercises(_list(f"Exercices {years}.pdf"))
    assert exercises == dict.fromkeys(range(2027, 2032), False)
    with pytest.raises(ExtractorError, match="has not been transcribed"):
        saint_leger.card(exercises, _swde(2027))


def test_an_amended_decision_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Until its own figures are transcribed, and only while it is in force."""
    amended = saint_leger.listed_exercises(_list("Exercice 2026 - Modifié.pdf"))
    with pytest.raises(ExtractorError, match=r"amended .* for 2026 .* not been transcribed"):
        saint_leger.card(amended, _swde())
    assert saint_leger.card({2025: True, 2026: False}, _swde()).cvd_eur_per_m3 == 1.7976
    figures = saint_leger._Decision(cvd=1.9, vat=0.06, amended=True)
    monkeypatch.setitem(saint_leger._TRANSCRIBED, 2026, figures)
    assert saint_leger.card(amended, _swde()).cvd_eur_per_m3 == 1.9
