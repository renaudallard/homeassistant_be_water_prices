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

"""HTML scraping helpers for water-utility tariff pages.

Most Belgian water utilities publish their numerical tariff card on a
plain HTML page, often in a ``<table>``. This module provides:

* :func:`fetch_html` -- async GET wrapper that mirrors :func:`_pdf.fetch_text`
  but returns the raw HTML body. (Re-exported from ``_pdf`` so a future
  caller does not need to import both modules.)
* :func:`extract_amounts` -- regex helper that pulls every ``€ 12,34``
  amount from a string in document order.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterator
from typing import Any

import aiohttp
from bs4 import BeautifulSoup, Tag
from bs4.element import CData, NavigableString, PageElement

from ._pdf import fetch_text, to_float

# Re-export so callers can import everything they need from this module.
fetch_html = fetch_text
__all__ = [
    "BeautifulSoup",
    "dropdown_options",
    "extract_amounts",
    "fetch_and_parse",
    "fetch_html",
    "first_href",
    "own_text",
    "parse_page",
    "table_rows",
    "to_float",
]


# Inline tags between two halves of a number. AIEM's page printed
# "0,0332</span><span>0€" all through 2025: one figure in a browser, two once
# a space stands for every tag. <sup> is left out, "m<sup>3" being no number.
_SPLIT_NUMBER_RE = re.compile(
    r"(?<=[\d.,])(?:</?(?:span|strong|b|em|i|font)\b[^<>]*+>)++(?=[\d.,])", re.IGNORECASE
)


def parse_page(html: str) -> BeautifulSoup:
    """The page's tree, a number split over inline tags put back in one piece."""
    return BeautifulSoup(_SPLIT_NUMBER_RE.sub("", html), "html.parser")


def _own_content(tag: Tag) -> Iterator[Tag | str]:
    """The tags and the stripped texts ``tag`` holds, in the page's order, up to
    any tag of its own name nested in it, which is read for itself.

    An unclosed one holds all that follow it. Read with them, each in turn, a
    page took the square or the cube of its length: 3.6 kB took 25 seconds.
    """
    todo: list[PageElement] = [*reversed(tag.contents)]
    while todo:
        node = todo.pop()
        if isinstance(node, Tag):
            if node.name != tag.name:
                yield node
                todo.extend(reversed(node.contents))
        elif type(node) in (NavigableString, CData) and (text := str(node).strip()):
            yield text


def own_text(tag: Tag) -> str:
    """The text of ``tag``, without the tags of its own name nested in it."""
    return " ".join(part for part in _own_content(tag) if isinstance(part, str))


def table_rows(table: Tag) -> list[list[str]]:
    """The text of each cell of each row of ``table``, without the tables nested
    in it. A row or a cell left unclosed ends where the next one begins, as it
    does in a browser."""
    rows: list[list[list[str]]] = []
    for part in _own_content(table):
        if isinstance(part, str):
            if rows and rows[-1]:
                rows[-1][-1].append(part)
        elif part.name == "tr":
            rows.append([])
        elif part.name in ("td", "th") and rows:
            rows[-1].append([])
    return [[" ".join(cell) for cell in row] for row in rows]


async def fetch_and_parse[T](
    session: aiohttp.ClientSession,
    url: str,
    parser: Callable[..., T],
    *args: Any,
    **kwargs: Any,
) -> T:
    """GET ``url`` then run ``parser`` on the body off the event loop.

    HTML parsing (BeautifulSoup, or a heavy regex over a large page) is
    pure-CPU work. Running it inline after the ``await`` would block the
    asyncio loop for tens of milliseconds on a real tariff page, which
    HA's blocking-I/O guard cannot detect. Hand it to a worker thread,
    mirroring the PDF helpers, which already offload extraction.
    """
    html = await fetch_html(session, url)
    return await asyncio.to_thread(parser, html, *args, **kwargs)


# The integer part is either a plain digit run or groups of three split
# by one of the space-family thousands separators Belgian publications
# use, which ``to_float`` strips. Dot-grouped thousands are left alone on
# purpose: SWDE prints dot decimals with three digits ("€ 2.748"), and no
# rule can tell that from a grouped thousand. The digit guards on both
# sides keep "Tarif 2025 100,00 €" from reading as 25100.
# Both forms are bounded: unbounded repetition let every separator in
# a long digit run start a new match that backtracked through the rest
# of the run, which held the GIL for minutes on a hostile page. No
# tariff needs more than four thousands groups or fifteen digits.
_NUMBER = (
    r"(?<![0-9])((?:[0-9]{1,3}(?:[     ][0-9]{3}){1,4}|[0-9]{1,15})"
    r"(?:[.,][0-9]+)?)(?![0-9])"
)
# A minus glued to the euro sign ("-€ 4,00") or to the number ("€ -6,00",
# "-6,00 €") is a discount; a dash standing on its own between blanks
# ("2025 - € 10,00") is punctuation and does not touch the sign.
_AMOUNT_BEFORE_EURO = re.compile(r"(-?)€\s*(-?)" + _NUMBER)
_AMOUNT_AFTER_EURO = re.compile(r"(-?)" + _NUMBER + r"\s*€")


def extract_amounts(text: str) -> list[float]:
    """Return every euro amount found in ``text``, in order.

    Accepts both Dutch / English layout (``€ 12,34``) and French layout
    (``12,34 €``); some Walloon utility pages publish the symbol after
    the number. A space-grouped thousand (``€ 1 234,56``, with any of
    the space variants) is one amount. A minus written against the sign
    or the number makes it negative, as a discount line prints. Hits are
    de-duplicated by start position so a string like "€ 12,34 €" reports
    12.34 once.
    """
    seen: dict[int, float] = {}
    for pattern in (_AMOUNT_BEFORE_EURO, _AMOUNT_AFTER_EURO):
        for m in pattern.finditer(text):
            number = m.lastindex or 1
            value = to_float(m.group(number))
            if "-" in m.groups()[: number - 1]:
                value = -value
            seen[m.start(number)] = value
    return [seen[k] for k in sorted(seen)]


# An <option> and its text. The tag stops at the next "<" as well as at its
# own ">", so a tag left open is read up to the next one and no further.
# Read with the value in the same pattern, every "<option" on a page with no
# ">" after it scanned the rest of the page, which costs the square of its
# length: 64 kB held the parser for five seconds. Nor is the text padded
# with \s*: one run of whitespace split two ways is tried every way when a
# match fails, so callers strip it instead.
_OPTION_RE = re.compile(r"<option([^<>]*+)>([^<]*+)</option>", re.IGNORECASE)


def dropdown_options(html: str, value: re.Pattern[str]) -> Iterator[tuple[str, str]]:
    """The value and the text of each ``<option>`` in ``html`` whose
    attributes ``value`` matches, in document order: the value is
    ``value``'s first group, the text as the page has it."""
    for option in _OPTION_RE.finditer(html):
        found = value.search(option.group(1))
        if found is not None:
            yield found.group(1), option.group(2)


# Where each href's value starts, each value read once. Searched for a card's
# name in the same pattern, a value was scanned again from every "href=" in
# it, which costs the square of its length: 80 kB held the parser for twenty
# seconds. A value always matches, so the scan never starts again inside one.
_HREF_RE = re.compile(r"""href=["']?([^"'>\s]*+)""", re.IGNORECASE)


def first_href(html: str, value: re.Pattern[str]) -> str | None:
    """The first href in ``html`` whose value ``value`` matches from its
    start, as ``value`` matched it."""
    for href in _HREF_RE.finditer(html):
        found = value.match(html, href.start(1))
        if found is not None:
            return found.group(0)
    return None
