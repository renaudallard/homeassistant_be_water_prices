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

"""Reading the project's card archive.

The card archive holds one row per utility, commune and month under
``cards/``, and the texts each row was parsed from under ``texts/`` (see
``scripts/archive_cards.py``). The
coordinator reads a row when a refresh fails with nothing to serve; an
extractor whose card is a picture reads the text the archive's OCR made of
it, since nothing in Home Assistant decodes a picture. ``law.json`` beside
them holds the VAT rate the law sets on water, by month, which the
coordinator bills the Walloon cards at.

All obey the entry's ``card_archive`` option, which the coordinator states
for the duration of a fetch with :func:`archive_reads`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, timedelta
from typing import Any
from urllib.parse import quote

import aiohttp

from ..const import CARD_ARCHIVE_URL
from ._pdf import fetch_text
from .base import ExtractorError, TransientFetchError, finite_figure, vat_from_percent

# How many months back a read looks for a stored row, newest first and
# stopping at the first one it finds. The daily run files a row a month,
# so this month and the one before it cover an outage. The rest is for the
# utility the runner cannot reach, whose rows reach the archive only when
# someone runs the archiver from a residential address, and for a month
# the archiver spent locked out of a publication. A water tariff is
# annual, so the oldest card this can reach is last year's, the card every
# extractor already stands on in January, and the staleness clock still
# runs from the day it was captured.
ARCHIVE_MONTHS_BACK = 12
# What a row may be before it is parsed. Of the 3,135 rows in the archive
# on 2 November 2026 the largest is 1,410 characters, nested three deep
# with seven brackets and braces in all, strings included. Anything far
# past either is not a row, and is refused before json.loads sees it: a
# 16 MB array held the event loop for two seconds a row, and deep nesting
# raised RecursionError out of the read. Counting the brackets keeps the
# parse shallow whatever stack the interpreter runs it on.
MAX_ROW_CHARS = 64 * 1024
MAX_ROW_BRACKETS = 64
# A text is stored under the SHA-256 of its own bytes, which is what makes
# it checkable: anything else in a row's ``text`` is not followed.
_TEXT_PATH_RE = re.compile(r"texts/([0-9a-f]{64})\.txt")

_ARCHIVE_READS: ContextVar[bool] = ContextVar("_ARCHIVE_READS", default=True)


@contextmanager
def archive_reads(enabled: bool) -> Iterator[None]:
    """Allow or forbid reading the archive inside this block."""
    token = _ARCHIVE_READS.set(enabled)
    try:
        yield
    finally:
        _ARCHIVE_READS.reset(token)


async def archived_row(
    session: aiohttp.ClientSession, utility: str, commune: str, month: date
) -> dict[str, Any] | None:
    """The row the project's card archive holds for that utility, commune
    and month, or None when it holds none or what it holds is not a row.

    Raises :class:`TransientFetchError` when the archive could not be
    asked (a network failure, a 5xx, a rate limit): that says nothing
    about whether the month is held."""
    url = f"{CARD_ARCHIVE_URL}/cards/{utility}/{quote(commune, safe='')}/{month:%Y-%m}.json"
    try:
        body = await fetch_text(session, url)
    except TransientFetchError:
        raise
    except ExtractorError:
        return None
    # In a worker thread, off the event loop.
    return await asyncio.to_thread(_small_object, body)


def _small_object(body: str) -> dict[str, Any] | None:
    """The JSON object ``body`` holds, or None when it is none or past what
    a file of the archive may be."""
    if len(body) > MAX_ROW_CHARS or body.count("[") + body.count("{") > MAX_ROW_BRACKETS:
        return None
    try:
        held = json.loads(body)
    except (ValueError, RecursionError):
        # Not JSON at all, or nested past what the stack can parse.
        return None
    return held if isinstance(held, dict) else None


def law_vat(body: str) -> dict[date, float]:
    """The VAT rates ``law.json`` holds, by the first day of their month."""
    return vat_table((_small_object(body) or {}).get("vat"))


def vat_table(table: object) -> dict[date, float]:
    """The rates of a table by month ("2026-12": 0.06), from ``law.json`` or
    from the copy the coordinator keeps.

    Refused whole when any of it does not read: the rate it gives is what
    every Walloon card is billed at.
    """
    if not isinstance(table, dict) or not table:
        raise ExtractorError("the card archive's law.json holds no VAT rate")
    rates: dict[date, float] = {}
    for label, value in table.items():
        rate = finite_figure(value)
        try:
            month = date.fromisoformat(f"{label}-01")
        except ValueError:
            month = None
        if month is None or rate is None:
            raise ExtractorError("the card archive's law.json is no table of rates by month")
        rates[month] = vat_from_percent("the card archive's law.json", rate * 100.0)
    return rates


async def archived_law_vat(session: aiohttp.ClientSession) -> dict[date, float]:
    """:func:`law_vat` of the archive's file, asked for now."""
    body = await fetch_text(session, f"{CARD_ARCHIVE_URL}/law.json", timeout=10)
    return await asyncio.to_thread(law_vat, body)


def rate_on(rates: dict[date, float], day: date) -> float | None:
    """The rate of ``day``'s month, or of the last one before it held."""
    month = max((month for month in rates if month <= day), default=None)
    return None if month is None else rates[month]


async def _archived_text(session: aiohttp.ClientSession, path: str) -> str | None:
    """A stored text, or None when it is missing or not what its name says."""
    match = _TEXT_PATH_RE.fullmatch(path)
    if match is None:
        return None
    try:
        text = await fetch_text(session, f"{CARD_ARCHIVE_URL}/{path}")
    except TransientFetchError:
        raise
    except ExtractorError:
        return None
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != match.group(1):
        return None
    return text


async def archived_picture_text(
    session: aiohttp.ClientSession, utility: str, url: str, today: date
) -> str | None:
    """What the archive's OCR read off the picture at ``url``.

    The newest row of the utility's default card, this month's first, then
    back a month at a time until one is found. That row names the picture
    it read when the archive has read the one the page shows now; a row
    that names another picture, or none, means it has not, and an older
    row cannot have either. None with ``card_archive`` off.

    Raises :class:`TransientFetchError` when the archive could not be asked.
    """
    if not _ARCHIVE_READS.get():
        return None
    month = today
    for _ in range(ARCHIVE_MONTHS_BACK):
        row = await archived_row(session, utility, "default", month)
        if row is not None:
            break
        # The first of the month, a day back: the last day of the one
        # before, whatever its length.
        month = month.replace(day=1) - timedelta(days=1)
    else:
        return None
    sources = row.get("_sources")
    if not isinstance(sources, list):
        return None
    for source in sources:
        if (
            isinstance(source, dict)
            and source.get("variant") == "ocr"
            and source.get("url") == url
            and isinstance(source.get("text"), str)
        ):
            return await _archived_text(session, source["text"])
    return None
