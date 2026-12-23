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

"""Aquaduin extractor against the captured 2026 PDF fixture."""

from __future__ import annotations

import functools

import pytest

from custom_components.be_water_prices.providers import ExtractorError
from custom_components.be_water_prices.providers._pdf import extract_pdf_text_layout
from custom_components.be_water_prices.providers.aquaduin import parse_tariff
from custom_components.be_water_prices.providers.base import PageNotFound
from tests import fixture_bytes, pin_belgian_today


@functools.cache
def _pdf_text() -> str:
    return extract_pdf_text_layout(fixture_bytes("aquaduin_2026.pdf"))


def test_parses_2026_basis_and_comfort() -> None:
    t = parse_tariff(_pdf_text(), year=2026)
    assert t.basis_eur_per_m3 == 5.9908
    assert t.comfort_eur_per_m3 == 11.9816  # = 2× basis (VMM)
    assert t.yearly_fixed_fee == 100.0
    assert t.yearly_fixed_fee_per_resident_discount == 20.0
    # Sanering stays 0 -- the published 5.9908 is the integrated rate.
    assert t.sanering_gemeentelijk_eur_per_m3 == 0.0
    assert t.sanering_bovengemeentelijk_eur_per_m3 == 0.0


def test_raises_when_pdf_text_is_garbage() -> None:
    with pytest.raises(ExtractorError):
        parse_tariff("nothing here", year=2026)


@pytest.mark.timeout(5)
def test_the_comfort_anchor_stays_linear_on_a_run_of_whitespace() -> None:
    """A label followed by spaces and no ">" used to backtrack over every split of the run."""
    from custom_components.be_water_prices.providers.aquaduin import _COMFORT_RE

    line = "Comforttarief > Basisverbruik (pro rata verrekend) 11,9816 euro/m³ 12\n"
    m = _COMFORT_RE.search("Comforttarief" + " " * 50_000 + "X\n" + line)
    assert m is not None and m.group(1) == "11,9816"


def test_find_pdf_href_extracts_versioned_link() -> None:
    from custom_components.be_water_prices.providers.aquaduin import _find_pdf_href

    html = (
        '<a href="https://www.aquaduin.be/volumes/general/Paginas/Zelf-regelen/'
        'Tarieven/overzicht-tarieven-2026.pdf?v=1774021955">tarieven</a>'
    )
    assert _find_pdf_href(html, 2026).endswith("overzicht-tarieven-2026.pdf?v=1774021955")


_CARD_LINES = (
    "Basistarief 30 m³ + 30 m³ per gedomicilieerde persoon 5,9908 euro/m³ 6,35\n"
    "Comforttarief > Basisverbruik (pro rata verrekend) 11,9816 euro/m³ 12\n"
    "Vast recht water (per jaar en per abonnee) 50,00 euro/jaar 53,00\n"
    "Vast recht afvoer afvalwater (per jaar en per abonnee) 30,00 euro/jaar 31,80\n"
    "Vast recht zuivering afvalwater (per jaar en per abonnee) 20,00 euro/jaar 21,20\n"
    "Korting op vast recht (per jaar en per persoon, max 5) 20,00%\n"
)


@pytest.mark.timeout(5)
def test_the_rate_anchors_stay_linear_on_repeated_labels_and_digit_runs() -> None:
    """Each label used to read on to the end of the text, and an amount
    tried from inside a run of digits read the rest of the run again."""
    from custom_components.be_water_prices.providers.aquaduin import _BASIS_RE, _COMFORT_RE

    basis = _BASIS_RE.search("Basistarief 30 m³ " * 20_000 + _CARD_LINES)
    assert basis is not None and basis.group(1) == "5,9908"
    assert _BASIS_RE.search("Basistarief 30 m³ " + "1" * 100_000) is None
    line = _CARD_LINES.splitlines()[1]
    comfort = _COMFORT_RE.search("Comforttarief Basisverbruik " * 20_000 + line)
    assert comfort is not None and comfort.group(1) == "11,9816"
    assert _COMFORT_RE.search("Comforttarief Basisverbruik " + "1" * 100_000) is None


@pytest.mark.timeout(5)
def test_the_korting_scan_stays_linear_on_parentheses_left_open() -> None:
    """Searched for "per persoon" in one pattern, every open parenthesis
    after the label was read to the end of the text."""
    from custom_components.be_water_prices.providers.aquaduin import _fixed_terms

    junk = "Korting op vast recht (per persoon " * 20_000
    assert _fixed_terms(junk + "\n" + _CARD_LINES) == (100.0, 20.0, 0.06)


def test_the_korting_is_the_per_person_one() -> None:
    """Another discount on the vastrecht printed first is not the one."""
    from custom_components.be_water_prices.providers.aquaduin import _fixed_terms

    other = "Korting op vast recht (per jaar en per aansluiting) 10,00%\n"
    assert _fixed_terms(other + _CARD_LINES)[1] == 20.0


@pytest.mark.timeout(5)
def test_the_pdf_link_scan_stays_linear_on_a_long_href() -> None:
    """Searched for in one pattern, the card's name was looked for again
    from every "href=" inside a value already scanned: the square of its
    length."""
    from custom_components.be_water_prices.providers.aquaduin import _find_pdf_href

    href = "https://www.aquaduin.be/volumes/overzicht-tarieven-2026.pdf?v=1"
    assert _find_pdf_href("href=" * 100_000 + f' <a href="{href}">x</a>', 2026) == href


def test_find_pdf_href_raises_when_page_has_no_pdf() -> None:
    from custom_components.be_water_prices.providers.aquaduin import _find_pdf_href

    # Prior-year pages keep the numbers as an inline HTML table, no PDF link.
    with pytest.raises(ExtractorError):
        _find_pdf_href("<p>tarieven als tabel, geen pdf</p>", 2026)


@pytest.mark.parametrize(
    ("href", "allowed"),
    [
        ("/volumes/general/overzicht-tarieven-2026.pdf", True),
        ("https://www.aquaduin.be/x/overzicht-tarieven-2026.pdf", True),
        ("https://cdn.aquaduin.be/x/overzicht-tarieven-2026.pdf", True),
        ("http://www.aquaduin.be/x/overzicht-tarieven-2026.pdf", False),
        ("https://aquaduin.be.evil.test/overzicht-tarieven-2026.pdf", False),
        ("https://evil.test/overzicht-tarieven-2026.pdf", False),
    ],
)
async def test_discover_pdf_url_stays_on_aquaduin(href: str, allowed: bool) -> None:
    """The PDF link is read off a remote page, so it must stay on-site.

    Whatever that href says is what gets fetched next, so a rewritten page
    could otherwise point the integration at an arbitrary host.
    """
    from unittest.mock import AsyncMock, patch

    from custom_components.be_water_prices.providers import _html, aquaduin

    with patch.object(_html, "fetch_html", new=AsyncMock(return_value=f'<a href="{href}">t</a>')):
        if allowed:
            url = await aquaduin._discover_pdf_url(None, 2026)  # type: ignore[arg-type]
            assert url.endswith("overzicht-tarieven-2026.pdf")
        else:
            with pytest.raises(ExtractorError, match="off-site"):
                await aquaduin._discover_pdf_url(None, 2026)  # type: ignore[arg-type]


async def test_transient_error_propagates_not_masked() -> None:
    from unittest.mock import AsyncMock, patch

    from custom_components.be_water_prices.providers import aquaduin
    from custom_components.be_water_prices.providers.base import TransientFetchError

    with (
        patch.object(aquaduin, "_discover_pdf_url", new=AsyncMock(return_value="http://x/y.pdf")),
        patch.object(
            aquaduin,
            "fetch_pdf_text_layout",
            new=AsyncMock(side_effect=TransientFetchError("timeout")),
        ) as mock,
        pytest.raises(TransientFetchError),
    ):
        await aquaduin.fetch(session=None)  # type: ignore[arg-type]
    # Must not have masked it by falling back to last year's PDF.
    assert mock.await_count == 1


async def test_last_years_card_stands_in_only_while_the_new_page_is_not_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date
    from unittest.mock import AsyncMock

    from custom_components.be_water_prices.providers import _html, aquaduin

    pin_belgian_today(monkeypatch, date(2027, 1, 5), aquaduin)
    page = '<a href="/volumes/x/overzicht-tarieven-2026.pdf?v=1">t</a>'
    pages = AsyncMock(side_effect=[PageNotFound("HTTP 404"), page])
    monkeypatch.setattr(_html, "fetch_html", pages)
    monkeypatch.setattr(aquaduin, "fetch_pdf_text_layout", AsyncMock(return_value=_pdf_text()))
    tariff = await aquaduin.fetch(None)  # type: ignore[arg-type]
    assert [call.args[1][-4:] for call in pages.await_args_list] == ["2027", "2026"]
    assert tariff.valid_from == date(2026, 1, 1)
    assert tariff.valid_until == date(2027, 3, 31)


@pytest.mark.parametrize("card", ["Een heel ander blad", ExtractorError("not a PDF")])
async def test_a_new_card_that_cannot_be_read_fails(
    monkeypatch: pytest.MonkeyPatch, card: object
) -> None:
    """Last year's in its place hid the broken parser until 31 March."""
    from datetime import date
    from unittest.mock import AsyncMock

    from custom_components.be_water_prices.providers import _html, aquaduin

    pin_belgian_today(monkeypatch, date(2027, 1, 5), aquaduin)
    pages = AsyncMock(return_value='<a href="/volumes/x/overzicht-tarieven-2027.pdf">t</a>')
    monkeypatch.setattr(_html, "fetch_html", pages)
    monkeypatch.setattr(aquaduin, "fetch_pdf_text_layout", AsyncMock(side_effect=[card]))
    with pytest.raises(ExtractorError):
        await aquaduin.fetch(None)  # type: ignore[arg-type]
    assert pages.await_count == 1


def test_find_pdf_href_accepts_the_cms_dedupe_suffix() -> None:
    from custom_components.be_water_prices.providers.aquaduin import _find_pdf_href

    href = "/volumes/general/Paginas/Zelf-regelen/Tarieven/overzicht-tarieven-2026_1.pdf?v=2"
    assert _find_pdf_href(f'<a href="{href}">t</a>', 2026) == href


def test_a_card_dated_for_another_year_is_refused() -> None:
    """A link left pointing at an older card was served as this year's."""
    text = _pdf_text()
    assert "Overzicht tarieven per 1 januari 2026" in text
    stale = text.replace(
        "Overzicht tarieven per 1 januari 2026",
        "Overzicht tarieven per 1 januari 2026".replace("2026", "2025"),
    )
    with pytest.raises(ExtractorError, match="states it applies from 1 January 2025"):
        parse_tariff(stale, year=2026)
