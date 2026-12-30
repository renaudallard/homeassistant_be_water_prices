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

"""The VAT rate each card gives.

A Flemish card prints its vastrecht beside the same figure with VAT, and is
billed at the rate the two give. A Walloon page prints its rate in words,
which is only reported: tests/test_law_vat.py has what such a card is billed
at. Each test moves the rate on a real card and checks the parse follows.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable

import pytest

from custom_components.be_water_prices.const import DEFAULT_VAT_RATE
from custom_components.be_water_prices.providers import (
    agso_knokke,
    aiem,
    aquaduin,
    ciesac,
    cile,
    de_watergroep,
    farys,
    iden,
    ieg,
    inasep,
    inbw,
    pidpa,
    swde,
    water_link,
)
from custom_components.be_water_prices.providers._pdf import extract_pdf_text_layout
from custom_components.be_water_prices.providers._walloon_simple import printed_vat_rates
from custom_components.be_water_prices.providers.base import (
    ExtractorError,
    WaterTariff,
    tariff_from_dict,
    tariff_to_dict,
    vat_from_pair,
    vat_from_percent,
)
from tests import fixture_bytes, fixture_html


@functools.cache
def _pdf(name: str) -> str:
    return extract_pdf_text_layout(fixture_bytes(name))


def _swap(text: str, old: str, new: str, count: int) -> str:
    """``text`` with every ``old`` replaced, after checking there are
    ``count`` of them: a replacement that misses is a test of nothing."""
    assert text.count(old) == count, (old, text.count(old))
    return text.replace(old, new)


def test_the_rate_is_what_the_figures_give() -> None:
    assert vat_from_pair("x", 100.0, 106.0) == 0.06
    assert vat_from_pair("x", 50.0, 60.5) == 0.21
    assert vat_from_percent("x", 6) == 0.06
    # Three legs in cents, each twin rounded on its own.
    for cents in range(10_000, 11_000):
        legs = [cents / 200, cents / 333, cents / 500 + 0.01]
        legs = [round(leg, 2) for leg in legs]
        twins = [round(leg * 1.06, 2) for leg in legs]
        assert vat_from_pair("x", sum(legs), sum(twins)) == 0.06
    assert vat_from_pair("x", 100.0, 106.5) == 0.065
    for ex, incl in ((100.0, 100.0), (100.0, 150.0), (0.0, 6.0)):
        with pytest.raises(ExtractorError):
            vat_from_pair("x", ex, incl)


def test_pidpa() -> None:
    page = _swap(fixture_html("pidpa_geel_2026.html"), "106 euro incl", "109 euro incl", 2)
    assert pidpa.parse_commune_tariff(page, commune_slug="geel", year=2026).vat_rate == 0.09


def test_farys_holds_every_pair_to_the_rate_its_vastrecht_gives() -> None:
    """Its rows print each figure with VAT too; a vastrecht twin that gives
    another rate leaves every other row disagreeing with it."""
    raw = fixture_html("farys_gent_2026.json")
    assert farys.parse_tariff(raw, year=2026).vat_rate == 0.06
    moved = _swap(raw, "\\u0026euro; 53,0000", "\\u0026euro; 54,5000", 1)
    with pytest.raises(ExtractorError, match="do not agree"):
        farys.parse_tariff(moved, year=2026)


def test_de_watergroep() -> None:
    page = _swap(fixture_html("dewatergroep_halle_2026.html"), "(incl. € 53)", "(incl. € 54,5)", 2)
    t = de_watergroep.parse_commune_tariff(page, year=2026, commune_label="Halle")
    assert t.vat_rate == 0.075


def test_water_link() -> None:
    text = _swap(_pdf("water_link_2026.pdf"), "100,0000 106,0000", "100,0000 109,0000", 1)
    assert water_link.parse_tariff(text, year=2026).vat_rate == 0.09


def test_agso_knokke() -> None:
    page = _swap(fixture_html("agso_knokke_2026.html"), "€ 106,00", "€ 109,00", 2)
    assert agso_knokke.parse_tariff(page, year=2026).vat_rate == 0.09


def test_aquaduin() -> None:
    text = _swap(_pdf("aquaduin_2026.pdf"), "50,00 euro/jaar 53,00", "50,00 euro/jaar 56,00", 1)
    assert aquaduin.parse_tariff(text, year=2026).vat_rate == 0.09


def test_a_walloon_page_is_not_billed_at_the_rate_it_prints() -> None:
    """The law sets water's, and the coordinator puts it on the card. What
    the page prints is for the live check to hold against it."""
    page = _swap(fixture_html("inasep_2026.html"), "TVA : 6 %", "TVA : 9 %", 2)
    card = inasep.parse_tariff(page, year=2026)
    assert (card.vat_rate, card.printed_vat_rates) == (DEFAULT_VAT_RATE, (0.09,))


def test_a_fees_rate_is_told_beside_waters() -> None:
    page = fixture_html("ieg_2026.html")
    page = _swap(page, "TVA de 6%", "TVA de 6% (TVA : 21 % sur les travaux)", 3)
    card = ieg.parse_tariff(page)
    assert (card.vat_rate, card.printed_vat_rates) == (DEFAULT_VAT_RATE, (0.06, 0.21))


def test_swde_states_its_rate_in_english() -> None:
    page = _swap(
        fixture_html("swde_2026.html"), "amounts to <strong>6 %", "amounts to <strong>9 %", 1
    )
    assert swde.parse_tariff(page, year=2026).printed_vat_rates == (0.09,)


def test_swde_states_its_rate_in_french() -> None:
    page = _swap(
        fixture_html("swde_2027.html"),
        "elle s’élève à <strong>6 %",
        "elle s’élève à <strong>9 %",
        1,
    )
    assert swde.parse_tariff(page, year=2027).printed_vat_rates == (0.09,)
    unbroken = _swap(page, "s’élève à <strong>9", "s’élève&nbsp;à <strong>9", 1)
    assert swde.parse_tariff(unbroken, year=2027).printed_vat_rates == (0.09,)


@pytest.mark.parametrize(
    ("fixture", "parse"),
    [
        ("swde_2027.html", swde.parse_tariff),
        ("swde_2026.html", swde.parse_tariff),
        ("cile_2026.html", cile.parse_tariff),
        ("inbw_2026.html", inbw.parse_tariff),
        ("inasep_2026.html", inasep.parse_tariff),
        ("ieg_2026.html", ieg.parse_tariff),
        ("aiem_2026.html", aiem.parse_tariff),
    ],
)
def test_a_page_with_no_rate_to_read_is_still_a_card(
    fixture: str, parse: Callable[..., WaterTariff]
) -> None:
    """The figures are as good as before, and water's rate is not the page's
    to give. The live check is what notices."""
    page = fixture_html(fixture)
    year = int(fixture[-9:-5])
    card = parse(page, year=year)
    assert card.printed_vat_rates == (0.06,)
    reworded, count = re.subn(r"\b6(?:\s|&nbsp;)*%", "taux r\u00e9duit", page)
    assert count, "the page states its rate in another way"
    changed = parse(reworded, year=year)
    assert changed.printed_vat_rates == ()
    assert changed == card


@pytest.mark.parametrize(
    ("text", "rates"),
    [
        ("9 % TVA", (0.09,)),
        ("2,87\u20ac HTVA 9%", (0.09,)),
        ("TVA de 9 %, frais de rappel : 10 % HTVA", (0.09,)),
        ("TVA 21 % sur les travaux, TVA 5,5 % sur l'eau, TVA 21%", (0.055, 0.21)),
        ("TVA 0 %", (0.0,)),
        ("Frais de rappel : 10 % HTVA", ()),
        ("Prix hors TVA. 10 % de majoration en cas de retard", ()),
        ("Majoration de 10 % T.V.A. non comprise", ()),
        ("Travaux de raccordement : T.V.A. 21 %", ()),
        ("", ()),
    ],
)
def test_the_wordings_a_rate_is_read_from(text: str, rates: tuple[float, ...]) -> None:
    assert printed_vat_rates(text) == rates


_NO_VAT = [("ciesac_2026.html", ciesac.parse_tariff), ("iden_2026.html", iden.parse_tariff)]


@pytest.mark.parametrize(
    "words",
    [
        "TVA 6 %",
        "TVA 6 % comprise",
        "y compris la TVA",
        "Raccordement : 500 \u20ac HTVA, TVA 21 %",
        "Frais de rappel : 10 % TVA comprise",
        "21 pour cent de TVA",
        "Prix HTVA",
        "Prix TVAC",
        "TVAC6%",
        "5 \u20ac/m\u00b3TVA en sus",
        "TVAau taux r\u00e9duit",
        "t.v.a. comprise",
        "T.V.A6 % et t.v.a6 %",
        "Taxes \u00e0 la valeur\u00a0ajout\u00e9e",
        "T.V.A. en sus",
        "prix hors tva",
        "Tva comprise",
        "prix tvac",
        "Taxe sur la valeur ajout\u00e9e",
        "taxe sur la valeur-ajout\u00e9e",
        "<b>T</b>axe sur la <b>V</b>aleur <b>A</b>jout\u00e9e : 21 %",
        "T V A non comprise",
        "T. V. A. non comprise",
        "t. v. a. non comprise",
        "T-V-A 21 %",
        "<b>T</b>.<b>V</b>.<b>A</b>. 21 %",
        "<b>H</b>.<b>T</b>.<b>V</b>.<b>A</b>.",
        "Prix TTC",
        "2,87 \u20acTTC",
        "prix ttc",
        "T.T.C.",
        "<b>T</b>.<b>T</b>.<b>C</b>.",
        "toutes taxes comprises",
        "<b>T</b>outes <b>T</b>axes <b>C</b>omprises",
        "excl. VAT",
        "V.A.T. is due",
        "VAT6 %",
        "value added tax",
        "value-added tax",
        "value\u00a0added tax",
    ],
)
@pytest.mark.parametrize(("fixture", "parse"), _NO_VAT)
def test_a_page_that_never_named_vat_is_refused_once_it_does(
    fixture: str, parse: Callable[..., WaterTariff], words: str
) -> None:
    """Its figures may have come to hold it, and the bill adds it. Told by the
    word and not by a wording: "TVA 6 % comprise" got past a narrower check."""
    page = _swap(fixture_html(fixture), "</body>", f"<p>L'eau. {words}.</p></body>", 1)
    with pytest.raises(ExtractorError, match="names VAT, which it never did"):
        parse(page)


@pytest.mark.parametrize(("fixture", "parse"), _NO_VAT)
def test_a_page_that_never_names_vat_is_a_card(
    fixture: str, parse: Callable[..., WaterTariff]
) -> None:
    """CIESAC and IDEN print their three figures and nothing on VAT."""
    page = fixture_html(fixture)
    card = parse(page)
    assert (card.vat_rate, card.printed_vat_rates) == (DEFAULT_VAT_RATE, ())
    lookalikes = (
        "Prix en vigueur est.Valable partout, il doit varier, \u00e9l\u00e9vation, conservation, "
        "6 % de pertes, t.vandam@example.invalid, le prix HT va de 5 % \u00e0 15 %, hors taxes, "
        "CONSERVATION, la TV a annonc\u00e9, M. T. VAN DAMME, Benoit V. A. Martin, attache, "
        "vSetValeur(oGetVariable(1)), <b>C</b>.<b>V</b>.<b>A</b>., <b>C</b>.<b>V</b>.<b>D</b>."
    )
    page = _swap(page, "</body>", f"<p>{lookalikes}</p></body>", 1)
    assert parse(page) == card


def test_what_a_page_prints_on_vat_is_not_stored() -> None:
    """The archive's rows and the held card stay as they were, and a row
    that names it all the same says nothing."""
    card = inasep.parse_tariff(fixture_html("inasep_2026.html"), year=2026)
    row = tariff_to_dict(card)
    assert "printed_vat_rates" not in row
    assert tariff_from_dict({**row, "printed_vat_rates": [0.21]}).printed_vat_rates == ()
