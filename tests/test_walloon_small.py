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

"""Tests for the Walloon intercommunales read from prose or a picture (IEG, AIEM, AIEC)."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import date
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.be_water_prices.providers import ExtractorError, TransientFetchError
from custom_components.be_water_prices.providers._walloon_simple import (
    card_block,
    card_dates,
    page_text,
    parse_cvd,
    parse_tariff,
)
from custom_components.be_water_prices.providers.agso_knokke import parse_tariff as parse_agso
from custom_components.be_water_prices.providers.aiem import parse_tariff as parse_aiem
from custom_components.be_water_prices.providers.cile import parse_tariff as parse_cile
from custom_components.be_water_prices.providers.ieg import parse_tariff as parse_ieg
from custom_components.be_water_prices.providers.inasep import parse_tariff as parse_inasep
from custom_components.be_water_prices.providers.inbw import parse_tariff as parse_inbw
from tests import SPGE_CVA_2026, SPGE_FSE_2026, fixture_html

# Callmepower's page for AIEC: no operator is read from it any more, and it
# keeps the shared parser to a page that prints a value before its label.
parse_callmepower = partial(
    parse_tariff,
    utility_id="aiec",
    source_url="https://callmepower.be/fr/eau/distributeurs/aiec",
    label_prefix="AIEC",
)


def _cvd(html: str) -> float:
    return parse_cvd(page_text(html))


def test_each_utility_parses_its_2026_cvd() -> None:
    cases = [
        (parse_ieg, "ieg_2026.html", 2.38),
        (parse_aiem, "aiem_2026.html", 2.87),
        (parse_callmepower, "aiec_callmepower_2026.html", 2.46),
    ]
    for parse_fn, fixture, expected_cvd in cases:
        t = parse_fn(fixture_html(fixture), year=2026)
        assert t.cvd_eur_per_m3 == expected_cvd, fixture
        assert t.cva_eur_per_m3 == SPGE_CVA_2026
        assert t.fse_eur_per_m3 == SPGE_FSE_2026
        # Redevance materialised from 20·CVD + 30·CVA.
        assert round(t.yearly_fixed_fee, 2) == round(20 * expected_cvd + 30 * SPGE_CVA_2026, 2)
        assert t.region == "wallonia"
        assert t.valid_from.year == 2026


def test_aiem_parser_skips_the_example_value_in_the_formula_text() -> None:
    # AIEM's page spells out "0,5 x CVD (soit 1,435€)" before listing the
    # actual current value. The parser anchors on "actuelle du CVD" so
    # the example value does not win.
    t = parse_aiem(fixture_html("aiem_2026.html"), year=2026)
    assert t.cvd_eur_per_m3 == 2.87
    assert t.cvd_eur_per_m3 != 1.435


def test_callmepower_parser_ignores_the_summary_card_cva_value() -> None:
    # Callmepower's 2026 redesign leads with a summary-card grid whose
    # cards render the value before the label, and the CVA card (2,748 €)
    # follows the "CVD (distribution)" label. A naive forward scan grabs
    # the CVA; for AIEC (CVD 2,46 < CVA 2,748) that inflated the rate. The
    # parser anchors on the prose "distribution (CVD) : N €" so the real
    # CVD wins on a Callmepower page, whichever side of the CVA it sits.
    aiec = parse_callmepower(fixture_html("aiec_callmepower_2026.html"), year=2026)
    assert aiec.cvd_eur_per_m3 == 2.46
    assert aiec.cvd_eur_per_m3 != 2.748  # the CVA card value, not the CVD


def test_the_cva_decoy_cannot_win_the_generic_scan() -> None:
    """With the prose anchor gone, the fallback must still skip the CVA.

    The anchor is one phrasing change away from not matching, and the
    generic scan then picks the largest plausible number on the page.
    On a Callmepower page that is the CVA card, which is flat across
    Wallonia and larger than several distributors' own CVD.
    """
    page = fixture_html("aiec_callmepower_2026.html")
    without_anchor = page.replace(
        "<strong>Co\u00fbt v\u00e9rit\u00e9 distribution</strong> (CVD)",
        "<strong>Kostprijs distributie</strong> (CVD)",
    )
    assert without_anchor != page, "the prose anchor was not neutralised"
    assert _cvd(without_anchor) == 2.46
    # The figure skipped is the CVA the page prints, not a known number:
    # moved to 2,900 it is still the one left out.
    moved = without_anchor.replace("2,748", "2,900")
    assert moved != without_anchor, "the CVA was not moved"
    assert _cvd(moved) == 2.46


def test_the_actuelle_anchor_wins_over_a_larger_example() -> None:
    """The anchor has to be what picks the value, not max() by luck.

    On the real AIEM page the example is exactly half the CVD, so the
    max-of-plausible fallback lands on the right number whether the
    anchor matched or not -- which is why the AIEM assertion held with
    the anchor deleted. Put a larger figure in the example and only the
    anchor can still get it right.
    """
    page = (
        "<html><body><p>Exemple : 2 x CVD (soit 5,740€) pour deux m³. "
        "Valeur actuelle du CVD : 2,870€.</p></body></html>"
    )
    assert _cvd(page) == 2.87


def test_an_example_only_page_raises_rather_than_publishing_the_example() -> None:
    """AIEM prints "0,5 x CVD (soit 1,435 EUR)" before the real value.

    If a redesign ever drops the real value, the worked example is the
    only figure left on the page. Publishing it would halve the rate
    silently, so the floor of the plausibility window exists to refuse
    it -- which nothing tested.
    """
    page = "<html><body><p>Le CVA vaut 0,5 x CVD (soit 1,435€) par m³.</p></body></html>"
    with pytest.raises(ExtractorError, match="no plausible CVD"):
        _cvd(page)


def test_a_historic_value_does_not_beat_the_current_one() -> None:
    """Taking the first match would answer with last year's rate."""
    page = (
        "<html><body><p>En 2024 le CVD était de 2,300 €/m³. "
        "Aujourd'hui le CVD s'élève à 2,870 €/m³.</p></body></html>"
    )
    assert _cvd(page) == 2.87


def test_an_anchor_on_a_placeholder_falls_through_to_the_real_value() -> None:
    """Both anchors are gated on the window for the same reason.

    An anchor that lands on an example or a placeholder would otherwise
    ride straight out, and it wins over the generic scan.
    """
    actual = (
        "<html><body><p>Valeur actuelle du CVD : 0,500€ (exemple). "
        "Le CVD réel est de 2,870 €.</p></body></html>"
    )
    assert _cvd(actual) == 2.87
    labeled = (
        "<html><body><p>Coût vérité distribution (CVD) : 0,500 €. "
        "Le CVD facturé est de 2,870 €.</p></body></html>"
    )
    assert _cvd(labeled) == 2.87


def test_an_absurd_figure_raises_rather_than_being_published() -> None:
    """The ceiling catches a cached or garbled page."""
    with pytest.raises(ExtractorError, match="no plausible CVD"):
        _cvd("<html><body><p>CVD 87,000 €</p></body></html>")


def test_parse_cvd_raises_on_garbage() -> None:
    with pytest.raises(ExtractorError):
        _cvd("<html><body>nothing about water here</body></html>")


def test_the_page_dates_the_tariff_when_it_says_so() -> None:
    """A page still on last year has to be dated last year.

    Stamping the clock's year made a stale page look current, so the
    snapshot_stale check -- which compares that stamp against today --
    could never fire on any of these nine utilities.
    """
    from datetime import date

    from custom_components.be_water_prices.providers._walloon_simple import (
        detect_published_year,
    )

    today = date(2026, 6, 1)
    assert detect_published_year("Tarifs 2026 en vigueur", today=today) == 2026
    assert detect_published_year("Prix au 1er janvier 2025", today=today) == 2025
    # A page whose heading names the new card while the SPGE lines it
    # keeps below still carry last year's date.
    assert detect_published_year("Tarifs 2027. CVA fixée au 1er janvier 2026.", today=today) == 2027
    # Archive references far from now are not the tariff in force.
    assert detect_published_year("Comparez avec les tarifs 2019", today=today) is None
    assert detect_published_year("nothing dated here", today=today) is None


def test_aiem_dates_its_card_from_the_1st_of_january_it_prints() -> None:
    """AIEM states no "Tarifs YYYY": its rates read "à partir du 01/01/2026"
    and "depuis le 01 janvier 2026", while its CVD line names the day the
    CVD last moved, 01/02/2025, which dates no tariff year. Read from the
    page, a card still showing 2026 in January 2027 is dated 2026."""
    from bs4 import BeautifulSoup

    from custom_components.be_water_prices.providers._walloon_simple import (
        detect_published_year,
    )

    later = date(2027, 1, 15)
    assert detect_published_year("CVA : 2,748€ (à partir du 01/01/2026)", today=later) == 2026
    assert detect_published_year("FSE (depuis le 01 janvier 2026)", today=later) == 2026
    assert detect_published_year("CVD : 2,87€ (à partir du 01/02/2025)", today=later) is None
    text = BeautifulSoup(fixture_html("aiem_2026.html"), "html.parser").get_text(" ", strip=True)
    assert detect_published_year(text, today=later) == 2026


def test_a_page_dated_by_the_clock_says_so() -> None:
    """Only the clock dated it: the label says the page states no year, as
    SWDE's does, rather than passing for a page that named it."""
    html = fixture_html("aiem_2026.html")
    for dated in ("01/01/2026", "01 janvier 2026"):
        html = html.replace(dated, "")
    # A page's year counts only next to today's, so on the real clock the
    # dated fixture read as undated from 2028.
    with patch(_TODAY, return_value=date(2026, 9, 6)):
        tariff = parse_aiem(html)
        dated_label = parse_aiem(fixture_html("aiem_2026.html")).publication_label
    assert tariff.publication_label.endswith("(page states no year)")
    assert dated_label == "AIEM prix de l'eau 2026"


def test_a_page_stuck_on_last_year_is_dated_last_year(monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end: the parsed tariff carries the page's year, not today's.

    The clock is pinned: left to the real one, the assertion held whether
    or not the page was read, and turned red on its own on 1 January 2027.
    """
    from datetime import date

    from custom_components.be_water_prices.providers import _walloon_simple
    from custom_components.be_water_prices.providers._walloon_simple import parse_tariff

    class _FakeDate(date):
        @classmethod
        def today(cls) -> date:
            return date(2026, 9, 6)

    monkeypatch.setattr(_walloon_simple, "belgian_today", _FakeDate.today)
    page = (
        "<html><body><p>Tarifs 2025. Coût vérité distribution (CVD) : 2,870 €/m³. "
        "Coût vérité assainissement (CVA) : 2,748 €/m³. "
        "Fonds social de l'eau : 0,0339 €/m³.</p></body></html>"
    )
    tariff = parse_tariff(
        page, utility_id="ieg", source_url="https://example.invalid/", label_prefix="IEG"
    )
    assert tariff.valid_from.year == 2025


@pytest.mark.parametrize("cvd", [0.0, 0.5, 12.0])
def test_the_builder_refuses_a_cvd_outside_the_plausible_window(cvd: float) -> None:
    """SWDE, CILE, inBW and INASEP hand it their own CVD, unchecked until here."""
    from custom_components.be_water_prices.providers._walloon_simple import build_tariff

    with pytest.raises(ExtractorError, match="outside"):
        build_tariff(
            utility_id="swde",
            cvd=cvd,
            source_url="https://example.invalid/",
            publication_label="test",
            year=2026,
            cva=2.748,
            fse=0.0339,
            vat_rate=0.06,
        )


@pytest.mark.parametrize(
    ("today", "valid_until"),
    [(date(2027, 1, 15), date(2027, 3, 31)), (date(2026, 9, 6), date(2026, 12, 31))],
)
def test_a_page_still_on_last_years_card_stands_until_31_march(
    monkeypatch: pytest.MonkeyPatch, today: date, valid_until: date
) -> None:
    """The seven page-dated Walloon extractors were stale from 1 January."""
    from custom_components.be_water_prices.providers import _walloon_simple
    from custom_components.be_water_prices.providers._walloon_simple import parse_tariff

    class _FakeDate(date):
        @classmethod
        def today(cls) -> date:
            return today

    monkeypatch.setattr(_walloon_simple, "belgian_today", _FakeDate.today)
    page = (
        "<html><body><p>Tarifs 2026. Coût vérité distribution (CVD) : 2,870 €/m³. "
        "Coût vérité assainissement (CVA) : 2,748 €/m³. "
        "Fonds social de l'eau : 0,0339 €/m³.</p></body></html>"
    )
    tariff = parse_tariff(
        page, utility_id="ieg", source_url="https://example.invalid/", label_prefix="IEG"
    )
    assert tariff.valid_from == date(2026, 1, 1)
    assert tariff.valid_until == valid_until


@pytest.mark.parametrize(
    ("fixture", "utility_id"),
    [
        ("ieg_2026.html", "ieg"),
        ("aiem_2026.html", "aiem"),
        ("aiec_callmepower_2026.html", "aiec"),
    ],
)
def test_a_prose_page_is_priced_on_the_cva_it_prints(fixture: str, utility_id: str) -> None:
    """CWaPE moves the CVA on 1 January and the pages follow at once, so the
    page is the source rather than a figure kept in the code.

    IDEN and CIESAC are not here: they read their three-field card through
    another parser (see test_webdev_card.py).
    """
    from custom_components.be_water_prices.providers._walloon_simple import parse_tariff

    page = fixture_html(fixture)
    assert "2,748" in page
    moved = page.replace("2,748", "2,900")
    tariff = parse_tariff(
        moved, utility_id=utility_id, source_url="https://example.invalid/", label_prefix="X"
    )
    assert tariff.cva_eur_per_m3 == 2.9
    assert tariff.yearly_fixed_fee == pytest.approx(20 * tariff.cvd_eur_per_m3 + 30 * 2.9)


@pytest.mark.parametrize(
    "fixture",
    ["ieg_2026.html", "aiem_2026.html", "aiec_callmepower_2026.html"],
)
def test_a_prose_page_is_priced_on_the_fonds_social_it_prints(fixture: str) -> None:
    from custom_components.be_water_prices.providers._walloon_simple import parse_tariff

    page = fixture_html(fixture)
    assert "0,0339" in page
    tariff = parse_tariff(
        page.replace("0,0339", "0,0400"),
        utility_id="x",
        source_url="https://example.invalid/",
        label_prefix="X",
    )
    assert tariff.fse_eur_per_m3 == 0.04


def test_the_prose_pages_print_the_spge_figures() -> None:
    """The regexes bind to every real page, so the figures are read."""
    from bs4 import BeautifulSoup

    from custom_components.be_water_prices.providers._walloon_simple import parse_cva, parse_fse

    for name in (
        "ieg_2026.html",
        "aiem_2026.html",
        "aiec_callmepower_2026.html",
        "inasep_2026.html",
    ):
        soup = BeautifulSoup(fixture_html(name), "html.parser")
        text = soup.get_text(" ", strip=True)
        assert parse_cva(text) == SPGE_CVA_2026, name
        assert parse_fse(text) == SPGE_FSE_2026, name


def test_a_forward_looking_sentence_does_not_date_the_card_ahead() -> None:
    """ "Tarifs 2026" dates the card; "en 2027" is prose and must not outrank it."""
    from datetime import date

    from custom_components.be_water_prices.providers._walloon_simple import (
        detect_published_year,
    )

    today = date(2026, 9, 6)
    text = "Tarifs 2026 en vigueur. Prochaine indexation en 2027."
    assert detect_published_year(text, today=today) == 2026
    # With nothing stronger on the page, the prose year still counts.
    assert detect_published_year("Le prix en 2026 est inchangé.", today=today) == 2026


def test_a_cvd_change_dated_this_year_moves_valid_from() -> None:
    """AIEM prints the day its CVD took effect; a day in an earlier year is the previous change."""
    page = fixture_html("aiem_2026.html")
    assert page.count("partir du 01/02/2025") == 1
    assert parse_aiem(page, year=2026).valid_from == date(2026, 1, 1)
    moved = parse_aiem(page.replace("partir du 01/02/2025", "partir du 01/02/2026"), year=2026)
    assert moved.valid_from == date(2026, 2, 1)


def test_an_anchor_that_matches_twice_takes_the_current_value() -> None:
    """A historic value printed first used to win: 2,46 against 2,90."""
    page = (
        "<html><body><p>Valeur actuelle du CVD : 2,4600 € en 2024</p>"
        "<p>Valeur actuelle du CVD : 2,9000 €</p></body></html>"
    )
    assert _cvd(page) == 2.9


def test_a_labelled_anchor_that_matches_twice_takes_the_current_value() -> None:
    page = (
        "<html><body><p>distribution (CVD) : 2,4600 €</p>"
        "<p>distribution (CVD) : 3,0500 €</p></body></html>"
    )
    assert _cvd(page) == 3.05


@pytest.mark.timeout(5)
def test_the_labelled_cvd_anchor_stays_linear_on_a_run_of_whitespace() -> None:
    """A label followed by spaces and no colon used to backtrack over every split of the run."""
    page = fixture_html("aiec_callmepower_2026.html")
    anchor = "Distribution (<strong>CVD</strong>), calcul"
    assert page.count(anchor) == 1
    padded = page.replace(
        anchor, "Distribution (<strong>CVD</strong>)" + " " * 50_000 + "X, calcul"
    )
    assert parse_callmepower(padded, year=2026).cvd_eur_per_m3 == 2.46


def test_an_out_of_window_anchor_still_falls_through_to_the_scan() -> None:
    """The plausibility gate has to survive the change of rule."""
    page = (
        "<html><body><p>Valeur actuelle du CVD : 0,5000 €</p>"
        "<p>Le CVD applicable est de 3,2400 €</p></body></html>"
    )
    assert _cvd(page) == 3.24


def test_a_year_in_force_outranks_one_merely_announced() -> None:
    """A page naming next year's card dated the rate a year ahead."""
    from custom_components.be_water_prices.providers._walloon_simple import detect_published_year

    text = "Tarifs 2026 en vigueur. Tarifs 2027 a partir du 1er janvier prochain."
    assert detect_published_year(text, today=date(2026, 6, 1)) == 2026


def test_a_december_page_naming_only_next_year_is_still_read() -> None:
    from custom_components.be_water_prices.providers._walloon_simple import detect_published_year

    assert detect_published_year("Tarifs 2027", today=date(2026, 12, 20)) == 2027


def test_a_cile_table_whose_columns_name_no_year_is_refused() -> None:
    """Falling back to the last column was a coin toss on which year."""
    from custom_components.be_water_prices.providers.cile import _value_column

    with pytest.raises(ExtractorError, match="value columns and none of them names"):
        _value_column(["Poste", "Nouveau tarif", "Ancien tarif"], 2026)


def test_a_cile_table_with_one_value_column_still_reads_it() -> None:
    from custom_components.be_water_prices.providers.cile import _value_column

    assert _value_column(["Poste", "Tarif"], 2026) == -1


def test_a_page_that_stops_printing_the_cva_fails_rather_than_stops_checking() -> None:
    """A guard that quietly stops running is worth nothing."""
    from custom_components.be_water_prices.providers._walloon_simple import parse_tariff

    page = fixture_html("ieg_2026.html")
    without = page.replace("CVA", "C.V.A.")
    assert without != page, "the mutation did not land"
    with pytest.raises(ExtractorError, match="CVA is not printed on its card"):
        parse_tariff(
            without, utility_id="ieg", source_url="https://example.invalid/", label_prefix="IEG"
        )


def test_aiec_serves_the_rate_its_own_card_prints() -> None:
    """The aggregator sat on 2,460 for five months after AIEC moved."""
    from custom_components.be_water_prices.providers import aiec

    card = aiec.card_from_operator_page(
        aiec.published_card_date(fixture_html("aiec_operator_2026.html"))
    )
    assert card is not None
    assert card.cvd_eur_per_m3 == 3.050
    assert card.valid_from == date(2026, 4, 1)
    assert card.yearly_fixed_fee == pytest.approx(143.44)  # 20 x CVD + 30 x CVA


def test_the_aiec_card_reproduces_the_table_printed_beside_it() -> None:
    """The picture also prints a bill per household size; 3,050 fits it."""
    from custom_components.be_water_prices.pricing import compute_annual_cost
    from custom_components.be_water_prices.providers import aiec

    card = aiec.card_from_operator_page(
        aiec.published_card_date(fixture_html("aiec_operator_2026.html"))
    )
    assert card is not None
    for consumption, printed in (
        (35, 233),
        (70, 449),
        (105, 665),
        (140, 882),
        (175, 1098),
        (210, 1314),
        (245, 1531),
    ):
        billed = compute_annual_cost(card, consumption, 1)
        assert billed is not None
        assert abs(billed - printed) < 0.5, (consumption, billed, printed)


def test_a_card_nobody_has_read_is_not_guessed() -> None:
    """A new picture means a rate we do not have, not a rate we invent."""
    from custom_components.be_water_prices.providers import aiec

    page = fixture_html("aiec_operator_2026.html")
    assert page.count("Tarif-2026-04-1") == 1
    later = page.replace("Tarif-2026-04-1", "Tarif-2026-10-1")
    assert aiec.published_card_date(later) == date(2026, 10, 1)
    assert aiec.card_from_operator_page(date(2026, 10, 1)) is None


def test_aiec_reads_its_operator_page_over_tls() -> None:
    """Over plain HTTP anyone on the path could strip the picture and swap the rate."""
    from custom_components.be_water_prices.providers import aiec

    assert aiec.OPERATOR_URL.startswith("https://")


def test_a_hostile_aiec_page_is_read_in_linear_time() -> None:
    """Every date with no picture after it used to scan to the end and back.

    56 KB of bare dates took seconds and the cost grew with the square of
    the size; bounded, it is a few milliseconds.
    """
    import time

    from custom_components.be_water_prices.providers import aiec

    for name in ("Tarif-2026-1-1", "Prix20260101"):
        started = time.perf_counter()
        assert aiec.published_card_date(name * 4000) is None
        assert time.perf_counter() - started < 1.0


def test_aiec_parses_its_operator_page_off_the_event_loop() -> None:
    """A synchronous parse inside the coroutine stalled the whole of Home Assistant."""
    import threading
    from unittest.mock import AsyncMock, patch

    from custom_components.be_water_prices.providers import aiec

    threads: list[threading.Thread] = []
    real = aiec.published_card

    def recording(html: str) -> aiec.Picture | None:
        threads.append(threading.current_thread())
        return real(html)

    page = fixture_html("aiec_operator_2026.html")
    with (
        patch.object(aiec, "published_card", new=recording),
        patch.object(aiec, "fetch_html", new=AsyncMock(return_value=page)),
    ):
        got = asyncio.run(aiec.fetch(session=None))  # type: ignore[arg-type]
    assert got.cvd_eur_per_m3 == 3.050
    assert len(threads) == 1
    assert threads[0] is not threading.main_thread()


@pytest.mark.parametrize(
    ("fixture", "parse", "before", "after"),
    [
        ("swde_2026.html", "swde", "True cost of sanitation (CVA)", "Assainissement"),
        ("cile_2026.html", "cile", "C.V.A", "CVA-"),
        ("inbw_2026.html", "inbw", "CVA", "C.V.A."),
    ],
)
def test_the_three_largest_walloon_pages_also_fail_on_a_missing_cva(
    fixture: str, parse: str, before: str, after: str
) -> None:
    """The rule shipped for the small operators and skipped the big ones.

    SWDE, CILE and inBW are priced on the CVA they print, so a reworded
    label has to fail the fetch rather than leave a card with no CVA.
    """
    from custom_components.be_water_prices.providers import cile, inbw, swde

    parsers = {"swde": swde.parse_tariff, "cile": cile.parse_tariff, "inbw": inbw.parse_tariff}
    page = fixture_html(fixture)
    without = page.replace(before, after)
    assert without != page, "the mutation did not land"
    with pytest.raises(ExtractorError, match="CVA is not printed on its card"):
        parsers[parse](without, year=2026)


@pytest.mark.parametrize("failure", [TransientFetchError("HTTP 503"), ExtractorError("HTTP 404")])
async def test_a_failure_on_the_aiec_page_is_raised(failure: ExtractorError) -> None:
    """Callmepower's 2,460 was served over the held 3,050 card for a 404,
    53.16 EUR a year short and like an ordinary fetch from every angle."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_water_prices.providers import aiec

    with (
        patch.object(aiec, "fetch_html", new=AsyncMock(side_effect=failure)),
        pytest.raises(type(failure)) as raised,
    ):
        await aiec.fetch(None)  # type: ignore[arg-type]
    assert raised.value is failure


# The SPGE figures each page prints.

_PROSE_2027 = (
    "<html><body><p>Tarifs 2027. Coût vérité distribution (CVD) : 2,870 €/m³. "
    "Coût vérité assainissement (CVA) : 2,900 €/m³. "
    "Fonds social de l'eau : 0,0400 €/m³.</p></body></html>"
)
_TODAY = "custom_components.be_water_prices.providers._walloon_simple.belgian_today"


def _parse_prose(page: str) -> Any:
    from custom_components.be_water_prices.providers._walloon_simple import parse_tariff

    return parse_tariff(
        page, utility_id="ieg", source_url="https://example.invalid/", label_prefix="IEG"
    )


def test_a_new_years_card_is_priced_on_its_own_figures() -> None:
    """CWaPE moves the CVA on 1 January; a page on the new card keeps serving
    without a release."""
    with patch(_TODAY, return_value=date(2027, 1, 10)):
        tariff = _parse_prose(_PROSE_2027)
    assert tariff.valid_from == date(2027, 1, 1)
    assert tariff.cva_eur_per_m3 == 2.9
    assert tariff.fse_eur_per_m3 == 0.04
    assert tariff.yearly_fixed_fee == pytest.approx(20 * 2.87 + 30 * 2.9)


@pytest.mark.parametrize(
    ("printed", "missing"),
    [
        ("Coût vérité assainissement (CVA) : 2,900 €/m³. ", "FSE"),
        ("Fonds social de l'eau : 0,0400 €/m³. ", "CVA"),
    ],
)
def test_a_card_without_a_figure_fails(printed: str, missing: str) -> None:
    """Nothing stands in for a figure the page does not print."""
    page = (
        "<html><body><p>Tarifs 2027. Coût vérité distribution (CVD) : 2,870 €/m³. "
        f"{printed}</p></body></html>"
    )
    with (
        patch(_TODAY, return_value=date(2027, 1, 10)),
        pytest.raises(ExtractorError, match=f"{missing} is not printed on its card"),
    ):
        _parse_prose(page)


@pytest.mark.parametrize(
    ("cva", "fse", "match"),
    [(27.48, 0.0339, r"CVA 27\.48 is outside"), (2.748, 0.339, r"FSE 0\.339 is outside")],
)
def test_a_figure_a_decimal_out_is_refused(cva: float, fse: float, match: str) -> None:
    from custom_components.be_water_prices.providers._walloon_simple import spge_components

    with pytest.raises(ExtractorError, match=match):
        spge_components(cva=cva, fse=fse, label="x")


def test_aiecs_transcribed_card_carries_the_figures_its_picture_prints() -> None:
    """The picture prints the CVA and the Fonds social beside the CVD, so
    they are transcribed with it, and a later card is built on its own."""
    from custom_components.be_water_prices.providers import aiec

    card = aiec.card_from_operator_page(date(2026, 4, 1))
    assert card is not None
    assert (card.cvd_eur_per_m3, card.cva_eur_per_m3, card.fse_eur_per_m3) == (
        3.05,
        SPGE_CVA_2026,
        SPGE_FSE_2026,
    )
    later = date(2027, 1, 1)
    with (
        patch(_TODAY, return_value=date(2027, 2, 1)),
        patch.dict(aiec._TRANSCRIBED, {later: aiec._Card(cvd=3.1, cva=2.9, fse=0.04, vat=0.06)}),
    ):
        card = aiec.card_from_operator_page(later)
    assert card is not None
    assert (card.cva_eur_per_m3, card.fse_eur_per_m3) == (2.9, 0.04)
    assert card.yearly_fixed_fee == pytest.approx(20 * 3.1 + 30 * 2.9)


def _on(day: date) -> Any:
    return patch(_TODAY, return_value=day)


def _changed(name: str, *pairs: tuple[str, str]) -> str:
    html = fixture_html(name)
    for old, new in pairs:
        assert old in html, old
        html = html.replace(old, new)
    return html


def test_an_alert_does_not_date_ciles_table() -> None:
    """An alert published on 1 January made the 2026 table the 2027 card."""
    html = _changed("cile_2026.html", ("4  mai 2026", "1er janvier 2027"))
    with _on(date(2027, 1, 4)):
        card = parse_cile(html)
    assert (card.valid_from, card.valid_until) == (date(2026, 1, 1), date(2027, 3, 31))
    assert "2026" in card.publication_label


def test_cile_showing_two_tables_for_one_year_is_refused() -> None:
    html = fixture_html("cile_2026.html")
    table = html[html.index("<table") : html.index("</table>") + len("</table>")]
    html = html.replace(table, table + table.replace("3,5552", "3,6000"))
    with _on(date(2026, 7, 1)), pytest.raises(ExtractorError, match="not one for 2026"):
        parse_cile(html)


def test_a_heading_with_no_cvd_under_it_heads_no_card() -> None:
    """A menu or a news item can say "Tarifs 2026" as well."""
    text = "Tarifs 2026 (PDF) Tarifs 2025 (CVD) = 2,4000 € Tarifs 2026 (CVD) = 2,6000 €"
    assert card_block(text, 2026).endswith("2,6000 €")


@pytest.mark.parametrize("year", [2019, 2031])
def test_a_day_years_away_dates_no_card(year: int) -> None:
    text = f"Tarif au 1er avril {year}"
    with _on(date(2026, 7, 1)):
        assert card_dates(text, None) == (2026, None)


@pytest.mark.parametrize("today", [date(2026, 12, 28), date(2027, 1, 4)])
@pytest.mark.parametrize("new_first", [True, False])
def test_cile_showing_two_tables_is_read_from_the_years_own(today: date, new_first: bool) -> None:
    """The year came from the clock and the figures from the first table."""
    html = fixture_html("cile_2026.html")
    table = html[html.index("<table") : html.index("</table>") + len("</table>")]
    newer = table.replace("2026", "2027").replace("3,5552", "3,6000")
    html = html.replace(table, newer + table if new_first else table + newer)
    with _on(today):
        card = parse_cile(html)
    assert card.valid_from == date(today.year, 1, 1)
    assert card.cvd_eur_per_m3 == (3.6 if today.year == 2027 else 3.5552)


@pytest.mark.parametrize(
    ("name", "parse", "old"),
    [
        ("cile_2026.html", parse_cile, "au 1er janvier 2026"),
        ("ieg_2026.html", parse_ieg, "1er janvier 2026"),
    ],
)
def test_a_card_headed_with_a_day_in_the_year_runs_from_it(name: str, parse: Any, old: str) -> None:
    """Only the 1st of January was read, so an April card claimed the year."""
    html = _changed(name, (old, old.replace("1er janvier 2026", "1er avril 2027")))
    with _on(date(2027, 4, 2)):
        card = parse(html)
    assert (card.valid_from, card.valid_until) == (date(2027, 4, 1), date(2027, 12, 31))


@pytest.mark.parametrize(
    ("name", "parse", "old", "new"),
    [
        ("aiem_2026.html", parse_aiem, "partir du 01/01/2026", "partir du 01/01/2027"),
        (
            "inasep_2026.html",
            parse_inasep,
            "depuis le 1<sup>er</sup> janvier 2026",
            "depuis le 1<sup>er</sup> janvier 2027",
        ),
    ],
)
def test_one_figure_moved_to_next_year_makes_it_next_years_card(
    name: str, parse: Any, old: str, new: str
) -> None:
    """In late December the page updates line by line. Dated 2026 for the lines
    not touched yet, the closing year was billed again at the 2027 CVA."""
    html = _changed(name, (old, new), ("2,748", "2,850"))
    with _on(date(2026, 12, 28)):
        card = parse(html)
    assert card.valid_from == date(2027, 1, 1)
    assert card.cva_eur_per_m3 == 2.85


@pytest.mark.parametrize("today", [date(2026, 12, 28), date(2027, 1, 4)])
@pytest.mark.parametrize("new_first", [True, False])
@pytest.mark.parametrize(
    ("name", "parse", "start", "end", "cvd"),
    [
        ("ieg_2026.html", parse_ieg, "A partir du", "La redevance annuelle", "2,3800"),
        ("inasep_2026.html", parse_inasep, "Tarifs 2026", "FAQ li", "3,6734"),
    ],
)
def test_two_years_on_one_page_do_not_mix(
    name: str,
    parse: Any,
    start: str,
    end: str,
    cvd: str,
    new_first: bool,
    today: date,
) -> None:
    text = page_text(fixture_html(name))
    start_at = text.index(start)
    stop = text.index(end, start_at)
    block = text[start_at:stop]
    newer = block.replace("2026", "2027").replace(cvd, "3,9000").replace("2,748", "2,950")
    pair = newer + block if new_first else block + newer
    html = f"<html><body>{text[:start_at]}{pair}{text[stop:]}</body></html>"
    with _on(today):
        card = parse(html)
    assert card.valid_from.year == today.year
    want = (3.9, 2.95) if today.year == 2027 else (float(cvd.replace(",", ".")), 2.748)
    assert (card.cvd_eur_per_m3, card.cva_eur_per_m3) == want


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "piece", ["2,87€ ", "à partir du ", "tarif au 1 ", "1 er ", "Tarifs 2026 ", "2,8 "]
)
def test_reading_the_dates_stays_linear(piece: str) -> None:
    text = piece * (2_000_000 // len(piece))
    with contextlib.suppress(ExtractorError):
        card_dates(text, 2026)
    card_block(text, 2026)


@pytest.mark.parametrize(
    "changed",
    [
        (("1,300", "1,350"), ("2,600", "2,700"), ("52,000", "54,000")),
        # The CVA alone moves in most Januaries.
        (("82,440", "87,000"),),
    ],
)
def test_inbw_showing_two_tables_that_disagree_is_refused(
    changed: tuple[tuple[str, str], ...],
) -> None:
    html = fixture_html("inbw_2026.html")
    table = html[html.index("<table") : html.index("</table>") + len("</table>")]
    assert parse_inbw(html.replace(table, table + table), year=2026).cvd_eur_per_m3 == 2.6
    other = table
    for old, new in changed:
        assert old in other
        other = other.replace(old, new)
    with pytest.raises(ExtractorError, match="different figures"):
        parse_inbw(html.replace(table, table + other), year=2026)


@pytest.mark.parametrize(
    ("name", "parse", "old", "after"),
    [
        (
            "aiem_2026.html",
            parse_aiem,
            "partir du 01/01/2026).",
            " 2,900&euro; HTVA 6% (&agrave; partir du 01/01/2027).",
        ),
        (
            "aiem_2026.html",
            parse_aiem,
            "partir du 01/02/2025)",
            " 3,050&euro; HTVA 6% (&agrave; partir du 01/02/2027).",
        ),
        (
            "inasep_2026.html",
            parse_inasep,
            "27 avril 2026",
            " et 3,9000 €/m<sup>3</sup> à partir du 1er janvier 2027",
        ),
    ],
)
def test_a_figure_announced_beside_the_one_in_force_does_not_date_it(
    name: str, parse: Any, old: str, after: str
) -> None:
    """This year's figures went out as next year's card, valid to its end."""
    html = _changed(name, (old, old + after))
    with _on(date(2026, 12, 20)):
        card = parse(html)
    with _on(date(2026, 12, 20)):
        assert card == parse(fixture_html(name))
    # Once it is in force, the page no longer says what was read off it.
    with _on(date(2027, 2, 10)), pytest.raises(ExtractorError, match="not the figures read"):
        parse(html)


@pytest.mark.parametrize("today", [date(2026, 12, 20), date(2027, 2, 10), date(2027, 3, 30)])
def test_a_card_from_february_above_last_years_is_read(today: date) -> None:
    """Only one from 1 January was, and the older block priced the year."""
    html = fixture_html("ieg_2026.html")
    start = html.rindex("<p", 0, html.index("A partir du 1er janvier 2026"))
    end = html.index("La redevance annuelle", start)
    block = html[start:end]
    newer = block.replace("1er janvier 2026", "1er février 2027")
    newer = newer.replace("2,3800", "2,6000").replace("2,7480", "2,9000")
    with _on(today):
        card = parse_ieg(html[:start] + newer + html[start:])
    new = today.year == 2027
    assert card.valid_from == (date(2027, 2, 1) if new else date(2026, 1, 1))
    assert (card.cvd_eur_per_m3, card.cva_eur_per_m3) == ((2.6, 2.9) if new else (2.38, 2.748))


@pytest.mark.parametrize(
    ("name", "parse", "old", "new", "start"),
    [
        (
            "cile_2026.html",
            parse_cile,
            "Tarif au 1er janvier 2026",
            "Tarif au 1er avril 2026",
            date(2026, 4, 1),
        ),
        ("cile_2026.html", parse_cile, "Tarif au 1er janvier 2026", "Tarif", date(2026, 1, 1)),
        ("ieg_2026.html", parse_ieg, "1er janvier 2026", "1er avril 2026", date(2026, 4, 1)),
    ],
)
def test_last_years_card_keeps_its_year_whatever_day_heads_it(
    name: str, parse: Any, old: str, new: str, start: date
) -> None:
    html = _changed(name, (old, new)).replace("<table", "<h2>Tarifs 2026</h2><table", 1)
    with _on(date(2027, 1, 10)):
        card = parse(html)
    assert (card.valid_from, card.valid_until) == (start, date(2027, 3, 31))


@pytest.mark.timeout(10)
@pytest.mark.parametrize("parse", [parse_cile, parse_inbw, parse_agso])
def test_tables_nested_deep_are_read_in_time(parse: Any) -> None:
    with pytest.raises(ExtractorError):
        parse("<table><tr><td>x" * 300)
