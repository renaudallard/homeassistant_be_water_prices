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

"""Unit tests for the vendored PDF helpers (pure functions only)."""

from __future__ import annotations

import re
import time
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.be_water_prices.providers import _pdf, _pdf_guard, all_extractors
from custom_components.be_water_prices.providers._pdf import (
    fold_accents,
    to_float,
)
from custom_components.be_water_prices.providers.base import (
    ExtractorError,
    TransientFetchError,
    WaterExtractor,
)


class _FakeContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def iter_chunked(self, _n: int) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class _FakeResp:
    def __init__(
        self, chunks: list[bytes], content_length: int | None, charset: str | None = None
    ) -> None:
        self.content = _FakeContent(chunks)
        self.content_length = content_length
        self.headers = {"Content-Type": "text/html" + (f"; charset={charset}" if charset else "")}


def test_to_float_handles_belgian_comma() -> None:
    assert to_float("15,93") == 15.93
    assert to_float("0.102") == 0.102


@pytest.mark.parametrize("digits", ["9" * 309, "1" + "0" * 400 + ",5"])
def test_to_float_refuses_a_number_past_the_double_range(digits: str) -> None:
    """Infinity passed the Flemish 2x checks and reached the sensors."""
    with pytest.raises(ExtractorError, match="finite"):
        to_float(digits)


def test_to_float_strips_unicode_separators() -> None:
    # NBSP-separated thousands: Belgian PDFs use this for "5 029" etc.
    assert to_float("5 029,5") == 5029.5


def test_fold_accents_lowercases_and_strips_diacritics() -> None:
    assert fold_accents("Août 2026") == "aout 2026"
    assert fold_accents("Décembre") == "decembre"


def test_guard_content_length_rejects_declared_oversize() -> None:
    resp = _FakeResp([], content_length=11)
    with pytest.raises(ExtractorError):
        _pdf._guard_content_length(resp, "https://example.test", 10)  # type: ignore[arg-type]


def test_guard_content_length_allows_unknown_or_small() -> None:
    _pdf._guard_content_length(_FakeResp([], content_length=None), "u", 10)  # type: ignore[arg-type]
    _pdf._guard_content_length(_FakeResp([], content_length=10), "u", 10)  # type: ignore[arg-type]


async def test_read_capped_rejects_oversized_body() -> None:
    # A lying / absent Content-Length must still be caught on the bytes read.
    resp = _FakeResp([b"x" * 6, b"y" * 6], content_length=None)
    with pytest.raises(ExtractorError):
        await _pdf._read_capped(resp, "https://example.test", 10)  # type: ignore[arg-type]


async def test_a_page_is_refused_well_before_a_pdf_is() -> None:
    """A page is parsed in Home Assistant's own memory, a PDF in a child's."""
    body = [b"<b>" * 1024] * 700  # 2.1 MB
    pdf = await _pdf._read_capped(_FakeResp(body, content_length=None), "u")  # type: ignore[arg-type]
    assert len(pdf) > _pdf.MAX_TEXT_BYTES
    with pytest.raises(ExtractorError, match="exceeded 2097152 bytes"):
        await _pdf._read_text_capped(_FakeResp(body, content_length=None), "u")  # type: ignore[arg-type]


async def test_read_capped_returns_small_body() -> None:
    resp = _FakeResp([b"%PDF", b"-1.7 rest"], content_length=13)
    assert await _pdf._read_capped(resp, "u") == b"%PDF-1.7 rest"  # type: ignore[arg-type]


async def test_read_text_capped_decodes_leniently() -> None:
    # 0xE9 is Latin-1 'é'; a body mislabelled as UTF-8 must not raise.
    resp = _FakeResp([b"caf\xe9 75,00 euro"], content_length=14, charset="utf-8")
    text = await _pdf._read_text_capped(resp, "u")  # type: ignore[arg-type]
    # ASCII content survives; the bad byte is replaced, not fatal.
    assert "75,00 euro" in text


async def test_read_text_capped_uses_declared_charset() -> None:
    resp = _FakeResp(["café".encode("latin-1")], content_length=4, charset="latin-1")
    text = await _pdf._read_text_capped(resp, "u")  # type: ignore[arg-type]
    assert text == "café"


async def test_read_text_capped_falls_back_on_unknown_charset() -> None:
    # An unrecognized charset label (vendor token / typo) must not raise a
    # LookupError; fall back to UTF-8 rather than escaping unclassified.
    resp = _FakeResp([b"75,00 euro"], content_length=10, charset="utf8mb4")
    text = await _pdf._read_text_capped(resp, "u")  # type: ignore[arg-type]
    assert "75,00 euro" in text


async def test_read_text_capped_reads_an_unlisted_charset_as_utf8() -> None:
    """Decoded as declared, punycode takes time quadratic in the body, on
    the event loop: 320 KB froze Home Assistant for eight seconds."""
    body = b"-" + b"a" * 2000
    resp = _FakeResp([body], content_length=len(body), charset="punycode")
    assert await _pdf._read_text_capped(resp, "u") == body.decode()  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("charset", "body", "text"),
    [
        ("UTF8", "café".encode(), "café"),
        ("ISO-8859-1", "café".encode("latin-1"), "café"),
        ("latin1", "café".encode("latin-1"), "café"),
        ("windows-1252", "€ 2,50".encode("cp1252"), "€ 2,50"),
        ("US-ASCII", b"75,00 euro", "75,00 euro"),
    ],
)
async def test_read_text_capped_honours_a_listed_charset_however_spelled(
    charset: str, body: bytes, text: str
) -> None:
    resp = _FakeResp([body], content_length=len(body), charset=charset)
    assert await _pdf._read_text_capped(resp, "u") == text  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("header", "text"),
    [
        ('text/html;charset="ISO-8859-1"', "café"),
        ("text/html; charset=latin-1; x*", "café"),
        ("text/html; charset=latin-1" + ";" * 8000, "café"),
        ("text/html" + ";" * 8000, "caf\N{REPLACEMENT CHARACTER}"),
        ("text/html((((", "caf\N{REPLACEMENT CHARACTER}"),
        ("", "caf\N{REPLACEMENT CHARACTER}"),
    ],
)
async def test_a_page_is_read_whatever_its_content_type_holds(header: str, text: str) -> None:
    """aiohttp reads the whole header, on the event loop: it raised on the
    one that ends in a star, and the 8,000 semicolons took it 14 seconds on a
    Raspberry Pi and 2 on a PC."""
    resp = _BodyResp("café".encode("latin-1"))
    resp.headers = {"Content-Type": header}
    # The time this test runs, not the time a busy machine keeps it waiting.
    started = time.thread_time()
    assert await _pdf.fetch_text(_FakeSession(resp), "https://water-link.be/x") == text  # type: ignore[arg-type]
    assert time.thread_time() - started < 0.5


# What the sites of two gas suppliers and the CWaPE sent some of GitHub's
# machines in December 2026 under HTTP 200, cut to its outline.
_BOT_CHECK = """<!DOCTYPE html>
<html lang="en">
<head>
  <script nonce="a">setTimeout(function(){ window.location.reload(); }, 5000);</script>
  <link rel="icon" href="data:,">
  <title>One moment, please...</title>
</head>
<body>
  <svg xmlns:xlink="http://www.w3.org/1999/xlink"><use xlink:href="#path-1"></use></svg>
  <div id="text">Please wait while your request is being verified...</div>
</body>
</html>
"""


async def test_a_bot_check_in_place_of_a_page_is_a_site_not_answering() -> None:
    """The page is asked for again, and no memo keeps the check in its place."""
    url = "https://www.ieg.be/prix"
    with _pdf.memoise_text_fetches({}):
        with pytest.raises(
            TransientFetchError, match=r"ieg\.be/prix is a page .* such as a bot check$"
        ):
            await _pdf.fetch_text(_FakeSession(_BodyResp(_BOT_CHECK.encode())), url)  # type: ignore[arg-type]
        page = b"<html><a href='/x'>2026</a></html>"
        assert await _pdf.fetch_text(_FakeSession(_BodyResp(page)), url) == page.decode()  # type: ignore[arg-type]


@pytest.mark.parametrize("card", ["pdf", "picture"])
async def test_a_bot_check_in_place_of_a_card_is_a_site_not_answering(card: str) -> None:
    """The page that names the card can be let through and the card not."""

    async def unused(*_args: Any) -> Any:
        raise AssertionError("there is no card to read")

    session: Any = _FakeSession(_BodyResp(_BOT_CHECK.encode()))
    with (
        _pdf.read_pictures_through(unused),
        pytest.raises(TransientFetchError, match="such as a bot check"),
    ):
        if card == "pdf":
            await _pdf.fetch_pdf_text_layout(session, "https://water-link.be/x.pdf")
        else:
            await _pdf.fetch_picture_text(session, "https://www.aiec.be/x.jpg", unused)


_RELOAD = b"<script>window.location.reload();</script>"


@pytest.mark.parametrize("extractor", all_extractors(), ids=lambda extractor: extractor.id)
async def test_no_utility_s_layout_is_blamed_for_a_bot_check(extractor: WaterExtractor) -> None:
    """Parsed as the utility's page it was a layout that changed, which the
    live check files as an issue."""
    session = MagicMock()
    for verb in (session.get, session.post):
        verb.return_value.__aenter__.side_effect = lambda: _BodyResp(_BOT_CHECK.encode())
    calls = [extractor.fetch(session)]
    if extractor.fetch_for_commune is not None:
        calls.append(extractor.fetch_for_commune(session, "geel"))
    for call in calls:
        with pytest.raises(TransientFetchError, match="such as a bot check"):
            await call
    if extractor.list_communes is not None:
        with pytest.raises(TransientFetchError, match="such as a bot check"):
            await extractor.list_communes(session)


@pytest.mark.parametrize(
    "body",
    [
        '<!DOCTYPE html><a href="/tarieven.pdf">',
        "\r\n<HTML><A HREF = tarieven.pdf>",
        "<html><script src='https://cdn.test/app.js'></script>",
        # A utility that moved is for its parser to refuse.
        '<html><p>Nous avons déménagé : <a href="https://elsewhere.test/">ici</a></p>',
        '<html><meta http-equiv="refresh" content="0; URL=\'https://elsewhere.test/\'">',
        # No web page: the two AJAX answers, a sitemap, a row, a stored text.
        '[{"command": "insert", "data": "<table></table>"}]',
        '\n<div class="collapse" data-component="Dwg.PartialUpdate"></div>\n',
        '<?xml version="1.0"?><urlset><url><loc>https://card.test/</loc></url></urlset>',
        '{"_sources": []}',
        "TARIF au 01/04/2026",
        "",
    ],
)
def test_a_page_with_an_address_or_no_web_page_is_read(body: str) -> None:
    _pdf._refuse_bot_check(body.encode() + _RELOAD, "https://card.test/")


@pytest.mark.parametrize(
    "body",
    [
        "\r\n<html><p>Maintenance planifiée</p>",
        '<!doctype html><a href="">x</a><a href="#top">x</a><a name=src>',
        '<HTML><IMG SRC = "DATA:image/png;base64,AA=="><div data-hrefs="/a">',
        "<html><a href='javascript:history.back();'>x</a><script>var pageurl = '/x'</script>",
    ],
)
def test_blanks_fragments_and_what_is_written_out_are_no_address(body: str) -> None:
    page = body.encode()
    with pytest.raises(TransientFetchError):
        _pdf._refuse_bot_check(page + _RELOAD, "https://card.test/")
    # One that reloads nothing turned the integration away for good, or is
    # the utility's own: the parser fails on it and the live check files it.
    _pdf._refuse_bot_check(page, "https://card.test/")


@pytest.mark.parametrize(
    ("head", "unit"),
    [
        ("", "href"),
        ("href", " "),
        ("href=", " "),
        ("", "href=" + " " * 1000 + "#"),
        ("", 'src="" '),
        ("", 'src="data:'),
        ("", "<p>x</p>"),
    ],
    ids=["href", "blanks", "= and blanks", "many of them", "empty", "data", "tags"],
)
def test_a_page_is_searched_for_an_address_in_time_linear_in_it(head: str, unit: str) -> None:
    """A page of the largest size read, on the event loop."""
    head = f"<html>{_RELOAD.decode()}{head}"
    page = (head + unit * ((_pdf.MAX_TEXT_BYTES - len(head)) // len(unit))).encode()
    started = time.monotonic()
    with pytest.raises(TransientFetchError):
        _pdf._refuse_bot_check(page, "https://card.test/")
    assert time.monotonic() - started < 3.0


async def test_a_card_is_read_whatever_its_content_type_holds() -> None:
    """The type is only for the message of an answer that is no card."""

    async def hook(_variant: str, _url: str, payload: bytes, _render: Any) -> str:
        return payload.decode()

    resp = _BodyResp(b"%PDF-1.4 card")
    resp.headers = {"Content-Type": "application/pdf; x*"}
    with _pdf.render_through(hook):
        text = await _pdf.fetch_pdf_text_layout(_FakeSession(resp), "https://water-link.be/x.pdf")  # type: ignore[arg-type]
    assert text == "%PDF-1.4 card"


@pytest.mark.parametrize(
    ("headers", "named"),
    [
        ({"Content-Type": "text/html; charset=utf-8"}, "(text/html)"),
        # A byte that is not UTF-8, as aiohttp hands it over: in the
        # attribute that quotes it, it is no JSON.
        ({"Content-Type": "text/html\udce9"}, "(text/html)"),
        ({"Content-Type": "<img src=x>"}, "(of no declared type)"),
        # Quoted, a header is as long as the server cares to make it.
        ({"Content-Type": "a" * 300 + "/b"}, "(of no declared type)"),
        ({}, "(of no declared type)"),
    ],
)
async def test_an_answer_that_is_no_card_is_named_by_its_media_type(
    headers: dict[str, str], named: str
) -> None:
    resp = _BodyResp(b"<html><a href='/'>")
    resp.headers = headers
    with pytest.raises(ExtractorError, match=re.escape(named)):
        await _pdf.fetch_pdf_text_layout(_FakeSession(resp), "https://water-link.be/x.pdf")  # type: ignore[arg-type]


def test_a_bom_prefixed_pdf_is_read_rather_than_silently_empty() -> None:
    """The BOM was accepted and then handed to a reader that cannot skip it.

    pdfplumber looks for %PDF at byte zero, so tolerating
    the prefix without removing it turned a clear "not a PDF" into an
    empty extraction and a parser failure blamed on the regex.
    """
    from custom_components.be_water_prices.providers._pdf import (
        _is_pdf_payload,
        _strip_bom,
        extract_pdf_text_layout,
    )
    from tests import fixture_bytes

    real = fixture_bytes("aquaduin_2026.pdf")
    with_bom = b"\xef\xbb\xbf" + real
    assert _is_pdf_payload(with_bom)
    assert _strip_bom(with_bom) == real
    assert extract_pdf_text_layout(with_bom) == extract_pdf_text_layout(real)


def test_a_blank_line_ahead_of_the_signature_is_not_a_refusal() -> None:
    """Some servers emit a newline before %PDF; pdfplumber reads the file once it is gone."""
    from tests import fixture_bytes

    assert _pdf._is_pdf_payload(b"\r\n%PDF-1.4")
    text = _pdf.extract_pdf_text_layout(b"\n" + fixture_bytes("aquaduin_2026.pdf"))
    assert "Tarieven" in text or "tarieven" in text


def test_a_pdf_with_no_text_layer_says_so() -> None:
    """An empty extraction has to be an error, not an empty string."""
    import pytest

    from custom_components.be_water_prices.providers._pdf import extract_pdf_text_layout
    from custom_components.be_water_prices.providers.base import ExtractorError

    blank = (
        b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
        b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
        b"trailer<</Root 1 0 R>>"
    )
    with pytest.raises(ExtractorError):
        extract_pdf_text_layout(blank)


def test_an_argless_exception_still_produces_a_message() -> None:
    """str() of an argless exception is "", which truncates the message.

    That message reaches users through the last_error attribute and the
    stale-snapshot Repair card, where it ended at the colon.
    """
    from custom_components.be_water_prices.providers._pdf import error_text

    assert error_text(TimeoutError()) == "TimeoutError"
    assert error_text(ValueError("boom")) == "boom"


class _BodyResp(_FakeResp):
    """A direct 200 carrying ``body``."""

    def __init__(self, body: bytes = b"hello") -> None:
        super().__init__([body], content_length=len(body))
        self.status = 200
        self.headers = {"Content-Type": "text/plain"}


class _StatusResp(_FakeResp):
    """A direct answer with the given status."""

    def __init__(self, status: int, body: bytes = b"<html>") -> None:
        super().__init__([body], content_length=len(body))
        self.status = status


class _FakeSession:
    def __init__(self, resp: _FakeResp) -> None:
        self._resp = resp

    def get(self, *_a: object, **_k: object) -> _FakeSession:
        return self

    async def __aenter__(self) -> _FakeResp:
        return self._resp

    async def __aexit__(self, *_a: object) -> None:
        return None


@pytest.mark.parametrize("status", [300, 304, 404])
async def test_an_answer_outside_2xx_is_an_http_error(status: int) -> None:
    """A 3xx the client did not follow is a moved page, not a body to parse."""
    for fetch in (_pdf.fetch_text, _pdf.fetch_pdf_text_layout):
        session = _FakeSession(_StatusResp(status))
        with pytest.raises(ExtractorError, match=f"HTTP {status}") as err:
            await fetch(session, "https://water-link.be/x")  # type: ignore[arg-type]
        assert not isinstance(err.value, TransientFetchError)


async def test_a_5xx_on_the_pdf_fetch_is_transient() -> None:
    session = _FakeSession(_StatusResp(503))
    with pytest.raises(TransientFetchError, match="HTTP 503"):
        await _pdf.fetch_pdf_text_layout(session, "https://water-link.be/x.pdf")  # type: ignore[arg-type]


async def test_a_non_pdf_answer_is_named_by_type_not_quoted() -> None:
    """The first bytes of a stranger's page must not reach last_error."""
    resp = _BodyResp(b"INTERNAL token=abc")
    with pytest.raises(ExtractorError) as err:
        await _pdf.fetch_pdf_text_layout(_FakeSession(resp), "https://water-link.be/x.pdf")  # type: ignore[arg-type]
    assert "token=abc" not in str(err.value)
    assert "text/plain" in str(err.value)


def _pdf_with_stream(dictionary: bytes, body: bytes, keyword: bytes = b"stream\n") -> bytes:
    objs = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>",
        dictionary + keyword + body + b"\nendstream",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    for index, obj in enumerate(objs, 1):
        out += b"%d 0 obj\n" % index + obj + b"\nendobj\n"
    out += b"trailer<</Root 1 0 R>>\n%%EOF\n"
    return bytes(out)


def test_a_deflate_bomb_is_refused_before_pdfminer_inflates_it() -> None:
    """Seventy megabytes of spaces travel as seventy kilobytes."""
    import zlib

    body = zlib.compress(b"BT /F1 12 Tf 10 100 Td (hello) Tj ET\n" + b" " * (70 << 20), 9)
    payload = _pdf_with_stream(b"<</Length %d/Filter/FlateDecode>>" % len(body), body)
    assert len(payload) < 200_000
    with pytest.raises(ExtractorError, match="inflate past"):
        _pdf.extract_pdf_text_layout(payload)


def test_a_filter_chain_is_refused() -> None:
    """A doubly-deflated stream is invisible to a single inflate pass."""
    import zlib

    body = zlib.compress(zlib.compress(b"BT (hello) Tj ET", 9), 9)
    payload = _pdf_with_stream(b"<</Length %d/Filter[/FlateDecode/FlateDecode]>>" % len(body), body)
    with pytest.raises(ExtractorError, match="filter chain"):
        _pdf.extract_pdf_text_layout(payload)


def test_an_unexpected_filter_is_refused() -> None:
    payload = _pdf_with_stream(b"<</Length 5/Filter/ASCII85Decode>>", b"87cUR")
    with pytest.raises(ExtractorError, match="ASCII85Decode"):
        _pdf.extract_pdf_text_layout(payload)


def _stored_block(raw: bytes) -> bytes:
    """One stored deflate block: ``raw`` travels verbatim, "endstream" included."""
    size = len(raw)
    return b"\x00" + size.to_bytes(2, "little") + (0xFFFF ^ size).to_bytes(2, "little") + raw


def _pdf_with_xref(
    dictionary: bytes,
    body: bytes,
    keyword: bytes,
    trailer: bytes = b"",
    extra: tuple[bytes, ...] = (),
) -> bytes:
    """The same one-stream document with a cross-reference table, so pdfminer
    reads /Length like it does on a real card rather than scanning. The
    ``trailer`` bytes go into the trailer dictionary and the ``extra``
    objects are numbered from 6."""
    objs = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>",
        dictionary + keyword + body + b"\nendstream",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
        *extra,
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % index + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer<</Root 1 0 R/Size %d%s>>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objs) + 1,
        trailer,
        xref,
    )
    return bytes(out)


@pytest.mark.parametrize(
    "keyword",
    [
        b"stream\r",
        b"stream \n",
        b"stream\x0c\n",
        b"stream(\r\n",
        b"stream junk on the line\n",
    ],
)
def test_every_keyword_line_pdfminer_reads_past_is_counted(
    keyword: bytes, monkeypatch: Any
) -> None:
    """pdfminer starts the data after the first CR or LF, whatever precedes it.

    The guard once tolerated only blanks before the line end, so a form
    feed or any other byte there left the stream uncounted while pdfminer
    inflated it in full. Each shape is checked against pdfminer itself.
    """
    import io
    import zlib

    from pdfminer.pdfdocument import PDFDocument
    from pdfminer.pdfparser import PDFParser

    monkeypatch.setattr(_pdf_guard, "MAX_INFLATED_BYTES", 1 << 20)
    content = b" " * (2 << 20)
    body = zlib.compress(content, 9)
    payload = _pdf_with_xref(b"<</Length %d/Filter/FlateDecode>>" % len(body), body, keyword)
    stream = PDFDocument(PDFParser(io.BytesIO(payload))).getobj(4)
    assert len(stream.get_data()) == len(content)
    with pytest.raises(ExtractorError, match="inflate past"):
        _pdf.guard_pdf_streams(payload)


def test_an_endstream_inside_the_data_does_not_end_the_count(monkeypatch: Any) -> None:
    """A stored block spells "endstream" long before the stream is done."""
    import zlib

    monkeypatch.setattr(_pdf_guard, "MAX_INFLATED_BYTES", 1 << 20)
    content = b" " * (2 << 20)
    body = (
        b"\x78\x9c"
        + _stored_block(b"endstream ")
        + zlib.compress(content, 9)[2:-4]
        + zlib.adler32(b"endstream " + content).to_bytes(4, "big")
    )
    assert len(zlib.decompress(body)) == len(content) + 10
    payload = _pdf_with_stream(b"<</Length %d/Filter/FlateDecode>>" % len(body), body)
    with pytest.raises(ExtractorError, match="inflate past"):
        _pdf.guard_pdf_streams(payload)


def test_a_filter_held_in_another_object_is_refused() -> None:
    payload = _pdf_with_stream(b"<</Length 5/Filter 9 0 R>>", b"hello")
    with pytest.raises(ExtractorError, match="by reference"):
        _pdf.guard_pdf_streams(payload)


def _pdfminer_stream(payload: bytes) -> Any:
    """The content stream of a ``_pdf_with_xref`` document, as pdfminer reads it."""
    import io

    from pdfminer.pdfdocument import PDFDocument
    from pdfminer.pdfparser import PDFParser

    return PDFDocument(PDFParser(io.BytesIO(payload))).getobj(4)


def _filters_pdfminer_applies(payload: bytes) -> list[str]:
    return [f.name for f, _params in _pdfminer_stream(payload).get_filters()]


@pytest.mark.parametrize(
    "key", [b"/F", b"/F#69lter", b"/#46", b"/Fil#74er", b"/Fi#lter", b"/F#", b"/F# ", b"/##46"]
)
def test_every_spelling_of_the_filter_key_is_checked(key: bytes) -> None:
    """pdfminer takes /F for /Filter, reads "#xx" in a name as the byte it
    encodes and drops a "#" with no hex digit after it; the guard once knew
    only the long spelling."""
    payload = _pdf_with_xref(b"<</Length 11%s/ASCIIHexDecode>>" % key, b"48656c6c6f>", b"stream\n")
    assert _filters_pdfminer_applies(payload) == ["ASCIIHexDecode"]
    with pytest.raises(ExtractorError, match="ASCIIHexDecode"):
        _pdf.guard_pdf_streams(payload)


@pytest.mark.parametrize(
    "key", [b"/FontFile 7 0 R", b"/First 12", b"/F 4", b"/F1 5 0 R", b"/F1%c\n5 0 R"]
)
def test_names_that_only_start_like_the_filter_key_are_not_it(key: bytes) -> None:
    """A font file, an object stream's offset, an annotation's flags and a
    font named /F1 all begin with /F; none of them names a filter."""
    payload = _pdf_with_stream(b"<</Length 5%s/Filter/FlateDecode>>" % key, b"hello")
    _pdf.guard_pdf_streams(payload)


@pytest.mark.parametrize("value", [b"%c\n/ASCIIHexDecode", b" 9 %c\n0 R", b" 9 0 %c\nR"])
def test_a_comment_between_the_filter_key_and_its_value_is_refused(value: bytes) -> None:
    """pdfminer skips the comment and applies the filter behind it."""
    payload = _pdf_with_xref(b"<</Length 11/Filter%s>>" % value, b"48656c6c6f>", b"stream\n")
    if value.startswith(b"%"):
        assert _filters_pdfminer_applies(payload) == ["ASCIIHexDecode"]
    with pytest.raises(ExtractorError, match="cannot be checked"):
        _pdf.guard_pdf_streams(payload)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (b"/F/#41SCIIHexDecode", "#41SCIIHexDecode filter"),
        (b"/Filter/#41SCIIHexDecode", "#41SCIIHexDecode filter"),
        (b"/Filter/FlateDecode 0 R/ASCIIHexDecode", "by reference"),
        (b"/F 6.0 0 R", "by reference"),
        (b"/F +6 0 R", "by reference"),
        (b"/F 6 -0 R", "by reference"),
        (b"/F 6 0.0 R", "by reference"),
        (b"/F 6 null R", "by reference"),
        (b"/F 6 /x R", "by reference"),
        (b"/F 6 /x %c\nR", "by reference"),
    ],
)
def test_a_filter_value_in_any_other_form_is_refused(value: bytes, message: str) -> None:
    """pdfminer reads an escaped filter name, and its R takes any two tokens
    before it as a reference, so the guard lets through only a plain name
    or an annotation's flags with nothing behind them that R could take."""
    payload = _pdf_with_xref(
        b"<</Length 11%s>>" % value, b"48656c6c6f>", b"stream\n", extra=(b"[/ASCIIHexDecode]",)
    )
    assert _filters_pdfminer_applies(payload) == ["ASCIIHexDecode"]
    with pytest.raises(ExtractorError, match=message):
        _pdf.guard_pdf_streams(payload)


def test_a_dictionary_with_both_filter_keys_is_refused() -> None:
    """pdfminer applies /F when both are there, whichever comes first."""
    payload = _pdf_with_xref(
        b"<</Length 11/Filter/FlateDecode/F/ASCIIHexDecode>>", b"48656c6c6f>", b"stream\n"
    )
    assert _filters_pdfminer_applies(payload) == ["ASCIIHexDecode"]
    with pytest.raises(ExtractorError, match="more than one filter"):
        _pdf.guard_pdf_streams(payload)


@pytest.mark.parametrize("own_filter", [b"/Filter/FlateDecode", b""])
def test_filter_keys_inside_nested_dictionaries_are_not_the_stream_s(own_filter: bytes) -> None:
    """A form whose resources name a font /F, as Quadient Inspire writes
    them, was refused as naming a second filter or one by reference;
    pdfminer reads the filter from the stream's own dictionary only, and
    an /F inside an array is a value, not a key."""
    import zlib

    content = b"BT /F 12 Tf 10 100 Td (Basistarief 2,1234 euro/m3) Tj ET"
    body = zlib.compress(content) if own_filter else content
    payload = _pdf_with_xref(
        b"<</Length %d/Type/XObject/Subtype/Form/BBox[0 0 200 200]"
        b"/Resources<</Font<</F 5 0 R>>>>/X<</Filter/ASCIIHexDecode/S(>>)/H<41>>"
        b"/A[/F/ASCIIHexDecode]%s>>" % (len(body), own_filter),
        body,
        b"stream\n",
    )
    assert _filters_pdfminer_applies(payload) == (["FlateDecode"] if own_filter else [])
    assert _pdfminer_stream(payload).get_data() == content
    _pdf.guard_pdf_streams(payload)


def test_a_head_full_of_stray_brackets_is_read_whole_and_cheaply() -> None:
    """Two million stray brackets cost a few hundred megabytes and several
    seconds inside Home Assistant when the walk followed every one of them;
    past its cap the head is read whole in one pass."""
    import resource

    payload = _pdf_with_stream(b"<<" + b"]" * (2 * 1024 * 1024) + b">>", b"x")
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    _pdf.guard_pdf_streams(payload)
    grown_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before
    assert grown_kib < 64 * 1024


def test_a_head_past_the_walk_s_cap_counts_nested_filter_keys_too() -> None:
    """Read whole, a head finds the nested /F the walk would have left out,
    so the cap can only refuse a card, never let one through."""
    nested = b"/Resources<</Font<</F 5 0 R>>>>"
    filler = b"[]" * _pdf_guard._MAX_DICT_SYNTAX
    payload = _pdf_with_stream(b"<<%s/Filter/FlateDecode%s>>" % (nested, filler), b"x")
    with pytest.raises(ExtractorError, match="more than one filter"):
        _pdf.guard_pdf_streams(payload)
    _pdf.guard_pdf_streams(_pdf_with_stream(b"<<%s/Filter/FlateDecode>>" % nested, b"x"))


@pytest.mark.parametrize(
    "before",
    [
        b"/R<</X 1>>",
        b"/R<</H<41>>",
        b"/S(<<<<)",
        b"/S(a(b)c<<<<)",
        b"/S(\\)<<<<)",
        b"/H<41>",
        b"%<<<<\n",
    ],
)
def test_a_top_level_filter_behind_brackets_pdfminer_does_not_nest_is_refused(
    before: bytes,
) -> None:
    """Brackets inside a string or comment, and the ones a hex string's end
    leaves to be read afresh, must not make the stream's own /F look nested."""
    payload = _pdf_with_xref(
        b"<</Length 11%s/F/ASCIIHexDecode>>" % before, b"48656c6c6f>", b"stream\n"
    )
    assert _filters_pdfminer_applies(payload) == ["ASCIIHexDecode"]
    with pytest.raises(ExtractorError, match="ASCIIHexDecode"):
        _pdf.guard_pdf_streams(payload)


@pytest.mark.parametrize(
    ("dictionary", "chain"),
    [
        (b"<<<</Length %d/F/ASCIIHexDecode>>", False),
        (b"<</K<</Length %d/F/ASCIIHexDecode>>", False),
        (b"<<<</Length %d/Filter[/FlateDecode/FlateDecode]>>", True),
        (b"<</S(stream\n<<<<)/F/ASCIIHexDecode/Length %d>>", False),
        (b"<</S(stream\n<<<<)/F/ASCIIHexDecode/Length %d>>>>", False),
        (b"<</Length %d%%stream<<<<\n/F/ASCIIHexDecode>>", False),
        (b"<</K[<<]/F/ASCIIHexDecode/Length %d>>>>", False),
        (b"<</K[<</Length %d/F/ASCIIHexDecode>>>>", False),
        (b"<</K{<<}/F/ASCIIHexDecode/Length %d>>>>", False),
        (b"<</K[<<]/Filter[/FlateDecode/FlateDecode]/Length %d>>>>", True),
    ],
)
def test_a_filter_in_a_head_that_does_not_close_cleanly_is_refused(
    dictionary: bytes, chain: bool
) -> None:
    """pdfminer takes the dictionary that closed last before "stream", a
    nested one while the outer is still open, and a "stream" word in a
    string or comment starts a head inside it; neither may hide the filter
    pdfminer applies. Nor may a closing bracket that pdfminer skips because
    an array or procedure is open, such as the "]" after "[<<" or a ">>"
    inside an array."""
    import zlib

    body = zlib.compress(zlib.compress(b" " * 1000)) if chain else b"48656c6c6f>"
    payload = _pdf_with_xref(dictionary % len(body), body, b"stream\n")
    expected = ["FlateDecode", "FlateDecode"] if chain else ["ASCIIHexDecode"]
    assert _filters_pdfminer_applies(payload) == expected
    with pytest.raises(ExtractorError, match="filter chain" if chain else "ASCIIHexDecode"):
        _pdf.guard_pdf_streams(payload)


def test_a_filter_far_ahead_of_the_stream_keyword_is_still_read() -> None:
    """A dictionary longer than a few kilobytes once hid its own filter."""
    import zlib

    body = zlib.compress(zlib.compress(b"BT (hello) Tj ET", 9), 9)
    pad = b"A" * 8192
    payload = _pdf_with_stream(
        b"<</Filter[/FlateDecode/FlateDecode]/Length %d/Pad(%s)>>" % (len(body), pad), body
    )
    with pytest.raises(ExtractorError, match="filter chain"):
        _pdf.guard_pdf_streams(payload)


@pytest.mark.parametrize("name", [b"/Encrypt", b"/Encr#ypt"])
def test_an_encrypted_document_is_refused(name: bytes, monkeypatch: Any) -> None:
    """pdfminer opens a file with an empty user password unasked, deciphers
    its streams and inflates them, while the bytes on disk are noise to the
    guard. The file is encrypted here by hand (revision 2, RC4) so pdfminer
    is shown inflating the whole stream."""
    import hashlib
    import zlib

    from pdfminer.arcfour import Arcfour

    pad = bytes.fromhex("28bf4e5e4e758a4164004e56fffa01082e2e00b6d0683e802f0ca9fe6453697a")
    owner, docid, perms = b"\x01" * 32, b"\x02" * 16, -4
    key = hashlib.md5(pad + owner + perms.to_bytes(4, "little", signed=True) + docid).digest()[:5]
    user = Arcfour(key).encrypt(pad)
    object_key = hashlib.md5(key + (4).to_bytes(3, "little") + b"\0\0").digest()[:10]

    monkeypatch.setattr(_pdf_guard, "MAX_INFLATED_BYTES", 1 << 20)
    content = b" " * (2 << 20)
    body = Arcfour(object_key).encrypt(zlib.compress(content, 9))
    payload = _pdf_with_xref(
        b"<</Length %d/Filter/FlateDecode>>" % len(body),
        body,
        b"stream\n",
        b"/ID[<%s><%s>]%s<</Filter/Standard/V 1/R 2/O<%s>/U<%s>/P %d>>"
        % (
            docid.hex().encode(),
            docid.hex().encode(),
            name,
            owner.hex().encode(),
            user.hex().encode(),
            perms,
        ),
    )
    assert len(_pdfminer_stream(payload).get_data()) == len(content)
    with pytest.raises(ExtractorError, match="encrypted"):
        _pdf.guard_pdf_streams(payload)


def test_an_obj_token_inside_the_dictionary_does_not_hide_the_filter() -> None:
    """The dictionary starts at "N G obj", not at the last "obj" spelled anywhere."""
    import zlib

    body = zlib.compress(zlib.compress(b"BT (hello) Tj ET", 9), 9)
    payload = _pdf_with_stream(
        b"<</Filter[/FlateDecode/FlateDecode]/K/obj/Length %d>>" % len(body), body
    )
    with pytest.raises(ExtractorError, match="filter chain"):
        _pdf.guard_pdf_streams(payload)


def test_streams_that_share_their_bytes_are_refused() -> None:
    """Every keyword starts a stream whose blocks run to the end of the file.

    Each start would inflate the whole tail again, for nothing but a few
    bytes of output, so the pass would be quadratic in the file.
    """
    unit = _stored_block(b"stream\n\x78\x9c") + _stored_block(b"") * 200
    payload = b"%PDF-1.4\nstream\n\x78\x9c" + unit * 64
    with pytest.raises(ExtractorError, match="overlap"):
        _pdf.guard_pdf_streams(payload)


def test_many_stream_keywords_are_scanned_in_linear_time(monkeypatch: Any) -> None:
    """A megabyte of keywords with no stream behind them, and every
    "endstream" of two hundred images, once cost a rescan of the whole
    prefix each. Neither reaches the decompressor, so ten thousand tiny
    Flate streams check that each one stops at its own end instead of
    feeding it the rest of the file. The first and the last take more
    steps than any card, so the step limit is lifted to walk them whole."""
    import time
    import zlib

    monkeypatch.setattr(_pdf_guard, "MAX_GUARD_STEPS", 1_000_000)
    junk = b"%PDF-1.4\n1 0 obj\n" + b"stream\n" * 150_000
    image = b"<</Type/XObject/Subtype/Image/Filter/DCTDecode/Length 65536>>stream\n"
    image += b"\xff\xd8\xff\xe0" + bytes(range(256)) * 256 + b"\nendstream\n"
    images = b"%PDF-1.4\n" + b"".join(b"%d 0 obj\n" % n + image for n in range(1, 201))
    body = zlib.compress(b"BT (x) Tj ET")
    flate = b"<</Length %d/Filter/FlateDecode>>stream\n" % len(body) + body + b"\nendstream\n"
    flates = b"%PDF-1.4\n" + b"".join(b"%d 0 obj\n" % n + flate for n in range(1, 10_001))
    started = time.process_time()
    _pdf.guard_pdf_streams(junk)
    _pdf.guard_pdf_streams(images)
    _pdf.guard_pdf_streams(flates)
    assert time.process_time() - started < 5


def test_the_real_cards_pass_the_stream_guard() -> None:
    from tests import fixture_bytes

    for name in ("aquaduin_2026.pdf", "water_link_2026.pdf", "pidpa_tariefplan_2025-2030.pdf"):
        _pdf.guard_pdf_streams(fixture_bytes(name))


def _deflated_spaces(mib: int) -> bytes:
    """A zlib stream of ``mib`` MiB of spaces, built without holding them.

    After a full flush the compressor starts afresh, so every further
    megabyte compresses to the same bytes and is repeated rather than
    compressed again; the checksum is worked out on the side.
    """
    import zlib

    chunk = b" " * (1 << 20)
    compressor = zlib.compressobj(9)
    first = compressor.compress(chunk) + compressor.flush(zlib.Z_FULL_FLUSH)
    again = compressor.compress(chunk) + compressor.flush(zlib.Z_FULL_FLUSH)
    tail = compressor.flush()[:-4]
    check = 1
    for _ in range(mib):
        check = zlib.adler32(chunk, check)
    return first + again * (mib - 1) + tail + check.to_bytes(4, "big")


def _bombs() -> list[tuple[bytes, bytes, tuple[bytes, ...]]]:
    """Streams the text pass lets through that inflate to twice the reader's
    memory ceiling: a run of R taking the checked filter off pdfminer's
    stack, the same run turning an annotation's flags into a reference, an
    "N G obj" in a string moving the dictionary's start past its filter,
    and a hex wrapping that hides the deflate header from the pass."""
    import zlib

    inner = _deflated_spaces(2 * _pdf.PDF_READER_MEMORY_BYTES >> 20)
    twice = zlib.compress(inner, 9)
    hexed = inner.hex().encode() + b">"
    return [
        (b"<</Length %d/Filter/FlateDecode/X/Y/Z R R[/FlateDecode/FlateDecode]>>", twice, ()),
        (b"<</Length %d/F 6/X/Y/Z R R>>", twice, (b"[/FlateDecode/FlateDecode]",)),
        (b"<</Filter[/FlateDecode/FlateDecode]/Length %d/X(9 0 obj)>>", twice, ()),
        (b"<</Length %d/F/FlateDecode/X/Y/Z R R[/ASCIIHexDecode/FlateDecode]>>", hexed, ()),
    ]


@pytest.mark.parametrize("allocator", [None, "mimalloc"])
def test_a_bomb_the_stream_guard_misses_dies_in_the_reader_child(
    monkeypatch: Any, allocator: str | None
) -> None:
    """No pattern follows pdfminer's parser everywhere, so the guard passes
    these, and each one used to be inflated in Home Assistant's own memory.
    The reader's child runs out of its ceiling instead, and this process
    never grows, whichever allocator Home Assistant runs under."""
    import resource

    if allocator:
        monkeypatch.setenv("PYTHONMALLOC", allocator)
    for dictionary, body, extra in _bombs():
        payload = _pdf_with_xref(dictionary % len(body), body, b"stream\n", extra=extra)
        _pdf.guard_pdf_streams(payload)
        before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        with pytest.raises(ExtractorError, match="PDF layout parse error") as err:
            _pdf.extract_pdf_text_layout(payload)
        grown = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before
        assert "allocate" in str(err.value) or "MemoryError" in str(err.value)
        # ru_maxrss counts KiB on Linux.
        assert grown < 8 * 1024


def test_the_reader_childs_warnings_never_reach_this_process(monkeypatch: Any) -> None:
    """pdfminer logs a warning quoting the operand for each operator it
    cannot use, and with no handler those went to the child's stderr, which
    this process read whole: two megabytes from this one small page, and
    pages can share the stream. Only the child's one failure line may come
    back."""
    import subprocess
    import zlib

    content = zlib.compress((b"(" + b"A" * 10000 + b") w\n") * 200, 9)
    payload = _pdf_with_xref(
        b"<</Length %d/Filter/FlateDecode>>" % len(content), content, b"stream\n"
    )
    _pdf.guard_pdf_streams(payload)
    received: list[int] = []
    run = subprocess.run

    def recording_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        child = run(*args, **kwargs)
        received.append(len(child.stderr))
        return child

    monkeypatch.setattr(subprocess, "run", recording_run)
    with pytest.raises(ExtractorError, match="no extractable text layer"):
        _pdf.extract_pdf_text_layout(payload)
    assert received == [0]


# Each card is read twice, and the Pidpa card alone takes most of the
# suite's 30 s per test on a Raspberry Pi.
@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    "name", ["aquaduin_2026.pdf", "water_link_2026.pdf", "pidpa_tariefplan_2025-2030.pdf"]
)
def test_the_real_cards_read_in_the_child_as_they_did_in_process(name: str) -> None:
    import io

    import pdfplumber

    from tests import fixture_bytes

    payload = fixture_bytes(name)
    with pdfplumber.open(io.BytesIO(payload)) as pdf:
        expected = "\n".join((p.dedupe_chars().extract_text() or "") for p in pdf.pages)
    assert _pdf.extract_pdf_text_layout(payload) == expected


def test_the_reader_child_finds_pdfplumber_where_this_process_did(monkeypatch: Any) -> None:
    """Home Assistant installs pdfplumber in a deps directory it adds to its
    own path, where a fresh interpreter would not look. A child started with
    -S has no site-packages either, so it reads the card only through the
    path handed down to it."""
    import subprocess

    from tests import fixture_bytes

    run = subprocess.run

    def run_without_site(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return run([args[0], "-S", *args[1:]], **kwargs)

    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setattr(subprocess, "run", run_without_site)
    assert "Overzicht tarieven" in _pdf.extract_pdf_text_layout(fixture_bytes("aquaduin_2026.pdf"))


def test_a_module_in_the_working_directory_never_shadows_the_readers_imports(
    monkeypatch: Any, tmp_path: Any
) -> None:
    """Home Assistant runs from its config directory with -P, so a stray
    pdfplumber.py there is not imported. A child started with -c put that
    directory first on its path, and an empty or "." entry in the path
    handed down to it would do the same."""
    import sys

    from tests import fixture_bytes

    payload = fixture_bytes("aquaduin_2026.pdf")
    (tmp_path / "pdfplumber.py").write_text('raise RuntimeError("shadowed")\n')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", ["", ".", *sys.path])
    assert "Overzicht tarieven" in _pdf.extract_pdf_text_layout(payload)


def test_the_reader_child_reads_a_card_under_home_assistants_allocator(monkeypatch: Any) -> None:
    """Home Assistant OS and Container export PYTHONMALLOC=mimalloc, whose
    arena alone is past the reader's memory ceiling, so a child that kept
    it could not even import pdfplumber."""
    from tests import fixture_bytes

    monkeypatch.setenv("PYTHONMALLOC", "mimalloc")
    assert "Overzicht tarieven" in _pdf.extract_pdf_text_layout(fixture_bytes("aquaduin_2026.pdf"))


def test_a_card_that_keeps_the_reader_busy_is_given_up_on(monkeypatch: Any) -> None:
    """The fetch budget stopped waiting, but the parse thread ran on."""
    from tests import fixture_bytes

    monkeypatch.setattr(_pdf, "PDF_READER_TIMEOUT_S", 0.01)
    with pytest.raises(ExtractorError, match=r"took longer than 0\.01 s"):
        _pdf.extract_pdf_text_layout(fixture_bytes("aquaduin_2026.pdf"))


def test_a_reader_that_cannot_start_or_dies_is_an_extractor_error(monkeypatch: Any) -> None:
    import sys

    from tests import fixture_bytes

    payload = fixture_bytes("aquaduin_2026.pdf")
    monkeypatch.setattr(_pdf, "_READER", "import os; os.abort()")
    with pytest.raises(ExtractorError, match="killed by signal"):
        _pdf.extract_pdf_text_layout(payload)
    monkeypatch.setattr(_pdf, "_READER", "raise SystemExit(3)")
    with pytest.raises(ExtractorError, match="exit status 3"):
        _pdf.extract_pdf_text_layout(payload)
    monkeypatch.setattr(sys, "executable", "/nonexistent/python")
    with pytest.raises(ExtractorError, match="could not start the PDF reader"):
        _pdf.extract_pdf_text_layout(payload)


def test_a_reader_failure_names_the_error_and_not_the_traceback() -> None:
    """Only the child's one line on stderr, the exception type and the
    first line of its message, reaches last_error."""
    with pytest.raises(ExtractorError) as err:
        _pdf.extract_pdf_text_layout(b"%PDF-1.4 garbage")
    assert str(err.value) == (
        "PDF layout parse error: PdfminerException: No /Root object! - Is this really a PDF?"
    )


async def test_read_text_capped_survives_a_codec_without_a_replace_handler() -> None:
    """idna passes the codec lookup and then refuses errors="replace"; it is
    not a codec a body is decoded with."""
    resp = _FakeResp([b"caf\xc3\xa9 75,00 euro"], content_length=None, charset="idna")
    assert await _pdf._read_text_capped(resp, "u") == "café 75,00 euro"  # type: ignore[arg-type]


class _CountingSession(_FakeSession):
    """Counts the requests it was asked for."""

    def __init__(self, resp: _FakeResp) -> None:
        super().__init__(resp)
        self.requests = 0

    def get(self, *_a: object, **_k: object) -> _CountingSession:
        self.requests += 1
        return self


def _direct(body: bytes, content_type: str) -> _BodyResp:
    resp = _BodyResp(body)
    resp.headers = {"Content-Type": content_type}
    return resp


async def test_the_text_memo_serves_a_repeat_read_without_a_second_request() -> None:
    """Inside memoise_text_fetches a URL is fetched once and served from the
    store after that; outside the block every call asks the server."""
    session = _CountingSession(_direct(b"hello", "text/html"))
    store: dict[str, str] = {}
    with _pdf.memoise_text_fetches(store):
        assert await _pdf.fetch_text(session, "https://water-link.be/x") == "hello"  # type: ignore[arg-type]
        assert await _pdf.fetch_text(session, "https://water-link.be/x") == "hello"  # type: ignore[arg-type]
    assert session.requests == 1
    assert store == {"https://water-link.be/x": "hello"}
    assert await _pdf.fetch_text(session, "https://water-link.be/x") == "hello"  # type: ignore[arg-type]
    assert session.requests == 2


async def test_a_stored_text_is_served_without_any_request() -> None:
    """A store seeded ahead of the block answers without touching the
    session at all: how the archiver replays a month it kept."""
    session = _CountingSession(_direct(b"live", "text/html"))
    with _pdf.memoise_text_fetches({"https://water-link.be/x": "stored"}):
        assert await _pdf.fetch_text(session, "https://water-link.be/x") == "stored"  # type: ignore[arg-type]
    assert session.requests == 0


async def test_render_pdf_is_the_seam_for_bytes_that_came_another_way() -> None:
    """Bytes a provider obtained outside the reader render through the same
    hook the reader uses; without a hook they render in a thread."""
    seen: list[tuple[str, str, bytes]] = []

    async def hook(variant: str, url: str, payload: bytes, renderer: Any) -> str:
        seen.append((variant, url, payload))
        return "hooked"

    with _pdf.render_through(hook):
        assert await _pdf.render_pdf("layout", "u", b"%PDF x", lambda p: "rendered") == "hooked"
    assert seen == [("layout", "u", b"%PDF x")]
    assert await _pdf.render_pdf("layout", "u", b"%PDF x", lambda p: "rendered") == "rendered"


async def test_render_hook_sees_the_bytes_and_decides_the_text() -> None:
    """Inside render_through the PDF reader hands its validated bytes and
    its own renderer to the hook and takes the hook's text; the memo keeps
    that text under the reader's own key."""
    session = _CountingSession(_direct(b"%PDF-1.4 card", "application/pdf"))
    seen: list[tuple[str, str, bytes]] = []

    async def hook(variant: str, url: str, payload: bytes, renderer: Any) -> str:
        seen.append((variant, url, payload))
        assert renderer is _pdf.extract_pdf_text_layout
        return "from the hook"

    store: dict[str, str] = {}
    with _pdf.memoise_text_fetches(store), _pdf.render_through(hook):
        text = await _pdf.fetch_pdf_text_layout(session, "https://water-link.be/x")  # type: ignore[arg-type]
        again = await _pdf.fetch_pdf_text_layout(session, "https://water-link.be/x")  # type: ignore[arg-type]
    assert text == again == "from the hook"
    assert seen == [("layout", "https://water-link.be/x", b"%PDF-1.4 card")]
    assert session.requests == 1
    assert store == {"layout\0https://water-link.be/x": "from the hook"}
