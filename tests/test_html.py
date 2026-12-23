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

"""Unit tests for the bs4-based HTML helpers."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable
from functools import partial

import pytest
from bs4 import Tag

from custom_components.be_water_prices.providers import (
    ExtractorError,
    agso_knokke,
    cile,
    inbw,
    pidpa,
    saint_leger,
    swde,
    vivaqua,
)
from custom_components.be_water_prices.providers._html import (
    _SPLIT_NUMBER_RE,
    extract_amounts,
    parse_page,
    table_rows,
)
from tests import fixture_html


def test_extract_amounts_handles_belgian_decimals() -> None:
    assert extract_amounts("Cost is € 5,35 per m³ and € 40,23 per year") == [5.35, 40.23]


def test_extract_amounts_handles_dot_decimals() -> None:
    assert extract_amounts("€ 0.102 / kWh") == [0.102]


def test_extract_amounts_reads_a_space_grouped_thousand_as_one_amount() -> None:
    # "€ 1 234,56" used to stop at the separator and report 1.0.
    assert extract_amounts("€ 1 234,56") == [1234.56]
    assert extract_amounts("€ 1 234,56") == [1234.56]
    assert extract_amounts("1 234,56 €") == [1234.56]


def test_extract_amounts_does_not_glue_a_year_onto_the_amount() -> None:
    assert extract_amounts("Tarif 2025 100,00 €") == [100.0]


def test_extract_amounts_reports_a_double_signed_amount_once() -> None:
    assert extract_amounts("€ 12,34 €") == [12.34]


def test_extract_amounts_returns_empty_for_no_match() -> None:
    assert extract_amounts("no euros here, just pesos $5.00") == []


def test_extract_amounts_keeps_a_discount_negative() -> None:
    """ "-€ 4,00" and "€ -6,00" are discounts; a dash between blanks is punctuation."""
    assert extract_amounts("Korting -€ 4,00 en € -6,00 en -7,25 €") == [-4.0, -6.0, -7.25]
    assert extract_amounts("Tarief 2025 - € 10,00") == [10.0]


@pytest.mark.timeout(5)
def test_extract_amounts_stays_linear_on_a_long_space_grouped_run() -> None:
    """A long run of space-grouped digits with no euro sign must not hold the parser.

    Each separator used to start a match that backtracked through every
    group after it, so 24 KB took about 20 s and the cost grew faster
    than the length.
    """
    assert extract_amounts("1" + " 234" * 50_000) == []
    assert extract_amounts("€ 1\u202f234 567,89 et 2,10 €") == [1234567.89, 2.10]


@pytest.mark.parametrize(
    ("html", "text"),
    [
        ("<p>FSE 0,0332</span><span>0€</p>", "FSE 0,03320€"),
        ("<p><b>2</b></span><span class='x 1'>,748 €</p>", "2,748 €"),
        ("<td>2,748</td><td>3,05</td>", "2,748 3,05"),
        ("<p>30 m<sup>3</sup> 4,90</p>", "30 m 3 4,90"),
        ("<p>2026<br>3,05</p>", "2026 3,05"),
        ("<p>2026 <span>3,05</span></p>", "2026 3,05"),
    ],
)
def test_a_number_split_over_inline_tags_is_read_whole(html: str, text: str) -> None:
    assert parse_page(html).get_text(" ", strip=True) == text


def test_the_split_number_scan_stays_linear() -> None:
    import time

    for page in ("1<span>" * 200_000, "1" + "<span>" * 200_000, "1<span " * 200_000):
        start = time.perf_counter()
        _SPLIT_NUMBER_RE.sub("", page)
        assert time.perf_counter() - start < 1.0


_NOTE = "<table><tr><td>noot</td></tr></table>"


@pytest.mark.parametrize(
    ("html", "rows"),
    [
        ("<tr><th>a</th><td> 1 <b>€</b></td><td></td></tr>", [["a", "1 €", ""]]),
        # Left unclosed, as HTML allows.
        ("<tr><td>a<td>1 €<tr><td>b<td>2 €", [["a", "1 €"], ["b", "2 €"]]),
        (f"<tr><td>a{_NOTE}</td><td>1 €</td></tr>", [["a", "1 €"]]),
        (f"<tr><td>a</td></tr>{_NOTE}<tr><td>b</td></tr>", [["a"], ["b"]]),
        ("<caption>x</caption><tr><td>a<!-- 2 € --></td></tr>", [["a"]]),
        ("", []),
    ],
)
def test_table_rows_are_those_a_browser_shows(html: str, rows: list[list[str]]) -> None:
    table = parse_page(f"<table>{html}</table>").find("table")
    assert isinstance(table, Tag)
    assert table_rows(table) == rows


_READ_BY_TABLE = {
    "agso_knokke_2026.html": agso_knokke.parse_tariff,
    "cile_2026.html": cile.parse_tariff,
    "inbw_2026.html": inbw.parse_tariff,
    "pidpa_geel_2026.html": partial(pidpa.parse_commune_tariff, commune_slug="geel"),
    "vivaqua_linear_2026.html": vivaqua.parse_tariff,
}


@pytest.mark.parametrize("name", _READ_BY_TABLE)
@pytest.mark.parametrize(
    ("old", "new"),
    [
        # A remark in a table of its own, in the last cell of every table.
        (r"</t[dh]>(?=\s*</tr>\s*(?:</tbody>\s*)?</table>)", rf"{_NOTE}\g<0>"),
        # The first table never closed: all the others are in it.
        (r"(?s)</table>(.*)", r"\1"),
        (r"</t[dhr]>", ""),
    ],
)
def test_a_tariff_table_is_read_whatever_is_nested_in_it(name: str, old: str, new: str) -> None:
    html, read = fixture_html(name), partial(_READ_BY_TABLE[name], year=2026)
    changed = re.sub(old, new, html)
    assert changed != html
    assert read(changed) == read(html)


@pytest.mark.timeout(10)
@pytest.mark.parametrize("name", _READ_BY_TABLE)
def test_unclosed_rows_are_read_in_time(name: str) -> None:
    """400 of them took from 16 to 25 seconds."""
    tab = '<div class="tariff-tab-content" id="t-tab-{}">'
    with pytest.raises(ExtractorError):
        _READ_BY_TABLE[name](
            f"{tab.format(0)}{tab.format(2026)}<table>" + "<tr><td>2026 VAT 6%" * 2000, year=2026
        )


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    ("read", "piece"),
    [
        (swde.parse_tariff, "<h2>Distribution (CVD)"),
        (swde.parse_tariff, "<h2>Distribution (CVD)</h2>"),
        (saint_leger.listed_exercises, '<a href="x">Tarif eau 2026'),
        (
            agso_knokke.parse_tariff,
            "<table><tr><td>Integrale waterprijs</td><td>€ 5,9886</td></tr></table>",
        ),
        (agso_knokke.parse_tariff, "<div>x"),
    ],
)
def test_a_long_page_is_read_in_time(read: Callable[[str], object], piece: str) -> None:
    """A quarter of a megabyte, of which a tenth took from 4 seconds up."""
    page = piece * (250_000 // len(piece))
    with contextlib.suppress(ExtractorError):
        read(page + "<table><tr><td>Integrale waterprijs</td><td>€ 5,9886</td></tr></table>")
