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

"""De Watergroep extractor against the captured 2026 news article."""

from __future__ import annotations

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.be_water_prices.providers import ExtractorError, WaterTariff
from tests import fixture_html, pin_belgian_today


class _FakeResp:
    def __init__(self, status: int) -> None:
        self.status = status

    async def text(self) -> str:
        return ""


class _FakeAjaxCtx:
    def __init__(self, *, status: int | None = None, exc: BaseException | None = None) -> None:
        self._status = status
        self._exc = exc

    async def __aenter__(self) -> _FakeResp:
        if self._exc is not None:
            raise self._exc
        assert self._status is not None
        return _FakeResp(self._status)

    async def __aexit__(self, *_a: object) -> bool:
        return False


class _FakeJar:
    """Just enough of aiohttp's cookie jar for the dwg_l cleanup."""

    def __init__(self) -> None:
        self.cleared = 0

    def clear(self, _predicate: object = None) -> None:
        self.cleared += 1


class _FakeGetSession:
    def __init__(self, *, status: int | None = None, exc: BaseException | None = None) -> None:
        self._status = status
        self._exc = exc
        self.cookie_jar = _FakeJar()

    def get(self, *_a: object, **_k: object) -> _FakeAjaxCtx:
        return _FakeAjaxCtx(status=self._status, exc=self._exc)


async def test_fetch_commune_ajax_maps_5xx_to_transient() -> None:
    from custom_components.be_water_prices.providers import de_watergroep
    from custom_components.be_water_prices.providers.base import TransientFetchError

    with pytest.raises(TransientFetchError):
        await de_watergroep._fetch_commune_ajax(  # type: ignore[arg-type]
            _FakeGetSession(status=503), "{guid}", 2026
        )


async def test_fetch_commune_ajax_maps_network_errors_to_transient_with_a_message() -> None:
    """An argless TimeoutError has an empty str(); the message must not end at the colon."""
    import aiohttp

    from custom_components.be_water_prices.providers import de_watergroep
    from custom_components.be_water_prices.providers.base import TransientFetchError

    for exc in (TimeoutError(), aiohttp.ClientConnectionError()):
        with pytest.raises(TransientFetchError, match=f"endpoint: {type(exc).__name__}"):
            await de_watergroep._fetch_commune_ajax(  # type: ignore[arg-type]
                _FakeGetSession(exc=exc), "{guid}", 2026
            )


async def test_fetch_commune_ajax_3xx_is_a_moved_endpoint() -> None:
    from custom_components.be_water_prices.providers import de_watergroep
    from custom_components.be_water_prices.providers.base import TransientFetchError

    with pytest.raises(ExtractorError, match="HTTP 302") as exc:
        await de_watergroep._fetch_commune_ajax(  # type: ignore[arg-type]
            _FakeGetSession(status=302), "{guid}", 2026
        )
    assert not isinstance(exc.value, TransientFetchError)


class _Body:
    def __init__(self, text: str) -> None:
        self._chunks = [text.encode("utf-8")]

    async def iter_chunked(self, _n: int) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


class _FakeBodyResp:
    """A 200 with a body, or the status a year's endpoint answers with."""

    def __init__(self, text: str = "", status: int = 200) -> None:
        self.status = status
        self.history = ()
        self.content = _Body(text)
        self.content_length = None
        self.headers = {"Content-Type": "text/html; charset=utf-8"}


class _YearSession:
    """Answers each UpdateDetailTariefJaar/<year> URL as told; records the years asked."""

    def __init__(self, answers: dict[int, _FakeBodyResp]) -> None:
        self._answers = answers
        self.asked: list[int] = []
        self.cookie_jar = _FakeJar()

    def get(self, url: str, **_k: object) -> _YearSession:
        year = int(url.rsplit("/", 1)[1])
        self.asked.append(year)
        self._resp = self._answers[year]
        return self

    async def __aenter__(self) -> _FakeBodyResp:
        return self._resp

    async def __aexit__(self, *_a: object) -> None:
        return None


async def test_no_request_is_sent_on_a_connection_left_open(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At De Watergroep one that sat idle for a moment brings no answer: last
    year's card in January, asked for once this year's was read, and a card
    asked for just after the commune list ended in a timeout."""
    from datetime import date

    import aiohttp
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.be_water_prices.providers import de_watergroep as dwg

    answers = {
        "/lijst": fixture_html("dewatergroep_tarieven_2026.html"),
        "/jaar/2027": _NOTHING_YET,
        "/jaar/2026": fixture_html("dewatergroep_halle_2026.html"),
    }
    seen: list[tuple[object, str]] = []

    async def answer(request: web.Request) -> web.Response:
        if any(request.transport is used for used, _path in seen):
            return web.Response(status=503)
        seen.append((request.transport, request.path))
        return web.Response(text=answers[request.path], content_type="text/html")

    app = web.Application()
    app.router.add_get("/{tail:.*}", answer)
    pin_belgian_today(monkeypatch, date(2027, 1, 5), dwg)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(dwg, "COMMUNE_LIST_URL", str(server.make_url("/lijst")))
        monkeypatch.setattr(dwg, "COMMUNE_DETAIL_URL_FMT", f"{server.make_url('/jaar')}/{{year}}")
        assert len(await dwg.list_communes(session)) > 600
        tariff = await dwg.fetch(session)
    assert [path for _used, path in seen] == list(answers)
    assert tariff.valid_from == date(2026, 1, 1)


@pytest.mark.parametrize("ignored", [1, 2])
@pytest.mark.parametrize("what", ["card", "list"])
async def test_a_request_left_unanswered_is_asked_once_more(
    socket_enabled: None, monkeypatch: pytest.MonkeyPatch, what: str, ignored: int
) -> None:
    """One in some twenty brought no answer, and the next refresh is a day away."""
    import asyncio
    from datetime import date

    import aiohttp
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from custom_components.be_water_prices.providers import TransientFetchError
    from custom_components.be_water_prices.providers import de_watergroep as dwg

    page = {"card": "dewatergroep_halle_2026.html", "list": "dewatergroep_tarieven_2026.html"}
    asked: list[str | None] = []
    over = asyncio.Event()

    async def answer(request: web.Request) -> web.Response:
        asked.append(request.headers.get("Cookie"))
        if len(asked) <= ignored:
            await over.wait()
        return web.Response(text=fixture_html(page[what]), content_type="text/html")

    async def fetched(session: aiohttp.ClientSession) -> object:
        return await (dwg.fetch(session) if what == "card" else dwg.list_communes(session))

    app = web.Application()
    app.router.add_get("/{tail:.*}", answer)
    pin_belgian_today(monkeypatch, date(2026, 6, 1), dwg)
    monkeypatch.setattr(dwg, "_FIRST_ASK_S", 0.2)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(dwg, "COMMUNE_LIST_URL", str(server.make_url("/lijst")))
        monkeypatch.setattr(dwg, "COMMUNE_DETAIL_URL_FMT", f"{server.make_url('/jaar')}/{{year}}")
        if ignored == 1:
            assert await fetched(session)
        else:
            once = dwg._ask_twice
            monkeypatch.setattr(dwg, "_ask_twice", lambda ask, _timeout: once(ask, 0.2))  # type: ignore[arg-type]
            with pytest.raises(TransientFetchError, match="TimeoutError"):
                await fetched(session)
        over.set()
    cookie = f"dwg_l={dwg._DEFAULT_COMMUNE_GUID}" if what == "card" else None
    assert asked == [cookie] * 2


@pytest.mark.parametrize(
    ("status", "exc"), [(503, None), (404, None), (None, ConnectionResetError())]
)
async def test_a_request_that_was_answered_or_refused_is_not_repeated(
    status: int | None, exc: BaseException | None
) -> None:
    import aiohttp

    from custom_components.be_water_prices.providers import de_watergroep as dwg

    error = None if exc is None else aiohttp.ClientOSError(*exc.args)
    session = _FakeGetSession(status=status, exc=error)
    with pytest.raises(ExtractorError):
        await dwg._fetch_commune_ajax(session, "{GUID}", 2026)  # type: ignore[arg-type]
    assert session.cookie_jar.cleared == 1


async def test_the_second_request_keeps_the_time_the_only_one_had() -> None:
    """Less would fail a connection that is slow and gets there."""
    from custom_components.be_water_prices.providers import de_watergroep as dwg

    given: list[float | None] = []

    class _Session(_FakeGetSession):
        def get(self, *_a: object, **kwargs: object) -> _FakeAjaxCtx:
            given.append(getattr(kwargs["timeout"], "total"))  # noqa: B009
            return super().get()

    for fetch in (
        lambda s: dwg._fetch_commune_ajax(s, "{GUID}", 2026),
        lambda s: dwg.list_communes(s),
    ):
        with pytest.raises(ExtractorError):
            await fetch(_Session(exc=TimeoutError()))  # type: ignore[arg-type]
    assert [round(t or 0) for t in given] == [10, 30, 10, 20]


def test_the_served_year_is_read_off_the_active_tab() -> None:
    from custom_components.be_water_prices.providers.de_watergroep import _served_year

    page = fixture_html("dewatergroep_halle_2026.html")
    assert _served_year(page, 2027) == 2026
    assert _served_year("<p>Basistarief</p>", 2027) == 2027


# What the endpoint answered for 2027 on 23 December 2026: no text at all.
_NOTHING_YET = '\n<div class="collapse" data-component="Dwg.PartialUpdate"></div>\n'


@pytest.mark.parametrize("answer", ["clamped", "404", "empty"])
async def test_in_january_last_years_commune_card_stands_until_31_march(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """Asked for a year it has not published, the endpoint either answers with
    the newest card it has or fails; both used to end as this year's card or
    the drinkwater-only article."""
    from datetime import date

    from custom_components.be_water_prices.providers import _html, de_watergroep

    pin_belgian_today(monkeypatch, date(2027, 1, 5), de_watergroep)
    monkeypatch.setattr(_html, "fetch_html", AsyncMock(side_effect=AssertionError("news ladder")))
    card = fixture_html("dewatergroep_halle_2026.html")
    answers = {
        2027: {
            "clamped": _FakeBodyResp(card),
            "404": _FakeBodyResp(status=404),
            "empty": _FakeBodyResp(_NOTHING_YET),
        }[answer],
        2026: _FakeBodyResp(card),
    }
    for fetch in (
        lambda s: de_watergroep.fetch(s),
        lambda s: de_watergroep.fetch_for_commune(s, "{guid}"),
    ):
        session = _YearSession(answers)
        tariff = await fetch(session)  # type: ignore[arg-type]
        assert tariff.valid_from.year == 2026
        assert tariff.valid_until == date(2027, 3, 31)
        assert "tarieven 2026" in tariff.publication_label
        assert tariff.sanering_gemeentelijk_eur_per_m3 > 0
        assert session.asked == ([2027] if answer == "clamped" else [2027, 2026])


async def test_a_new_commune_card_that_cannot_be_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Last year's in its place hid the broken parser until 31 March, and an
    answer with nothing in it is no reason to go back to last year's in June."""
    from datetime import date

    from custom_components.be_water_prices.providers import de_watergroep

    pin_belgian_today(monkeypatch, date(2027, 1, 5), de_watergroep)
    card = fixture_html("dewatergroep_halle_2026.html")
    for body in (card.replace("Waterverbruik drinkwater", "Drinkwater"), "<p>Onderhoud</p>"):
        session = _YearSession({2027: _FakeBodyResp(body), 2026: _FakeBodyResp(card)})
        with pytest.raises(ExtractorError):
            await de_watergroep.fetch(session)  # type: ignore[arg-type]
        assert session.asked == [2027]

    pin_belgian_today(monkeypatch, date(2027, 6, 1), de_watergroep)
    session = _YearSession({2027: _FakeBodyResp(_NOTHING_YET), 2026: _FakeBodyResp(card)})
    with pytest.raises(ExtractorError):
        await de_watergroep.fetch(session)  # type: ignore[arg-type]
    assert session.asked == [2027]


def test_an_unshowable_leg_is_refused_rather_than_billed_as_free() -> None:
    """3660 Opglabbeek was billed 575.26 EUR/yr instead of 782.73."""
    from custom_components.be_water_prices.providers.de_watergroep import parse_commune_tariff

    page = fixture_html("dewatergroep_opglabbeek_2026.html")
    assert "De kostprijs kan momenteel niet getoond worden" in page
    with pytest.raises(ExtractorError, match="gemeentelijke saneringsbijdrage cannot be shown"):
        parse_commune_tariff(page, year=2026, commune_label="Opglabbeek")


def test_the_zuivering_leg_is_refused_on_the_same_wording() -> None:
    """Both legs carry the sentence; Opglabbeek only happened to hit one."""
    from custom_components.be_water_prices.providers.de_watergroep import parse_commune_tariff

    page = (
        "<html><body>"
        "<div>Basistarief per m\u00b3</div>"
        "<div><span>Waterverbruik drinkwater</span><span>\u20ac 2,9251</span></div>"
        "<div><span>Afvoer van afvalwater</span><span>\u20ac 1,9572</span></div>"
        "<div><span>Zuivering van afvalwater</span>"
        "<span>De kostprijs kan momenteel niet getoond worden.</span></div>"
        "<div>Basistarief per liter</div>"
        "</body></html>"
    )
    with pytest.raises(
        ExtractorError, match="bovengemeentelijke saneringsbijdrage cannot be shown"
    ):
        parse_commune_tariff(page, year=2026, commune_label="Elders")


def test_a_commune_card_that_prints_both_legs_is_untouched() -> None:
    from custom_components.be_water_prices.providers.de_watergroep import parse_commune_tariff

    t = parse_commune_tariff(
        fixture_html("dewatergroep_halle_2026.html"), year=2026, commune_label="Halle"
    )
    assert t.sanering_gemeentelijk_eur_per_m3 == 1.9572
    assert t.sanering_bovengemeentelijk_eur_per_m3 == 1.7019


async def test_the_no_commune_fetch_has_nothing_under_it() -> None:
    """The news article billed 355.32 EUR a year against Halle's 782.73."""
    from custom_components.be_water_prices.providers import de_watergroep as dwg

    with (
        patch.object(dwg, "_newest_commune_card", new=AsyncMock(side_effect=ExtractorError("404"))),
        pytest.raises(ExtractorError, match="404"),
    ):
        await dwg.fetch(session=None)  # type: ignore[arg-type]
    assert not hasattr(dwg, "parse_news_tariff")


async def test_the_commune_cookie_does_not_outlive_its_request() -> None:
    """A dwg_l left in the shared jar could answer for another commune."""
    from custom_components.be_water_prices.providers import de_watergroep as dwg

    session = _FakeGetSession(status=500)
    with pytest.raises(ExtractorError):
        await dwg._fetch_commune_ajax(session, "{GUID}", 2026)  # type: ignore[arg-type]
    assert session.cookie_jar.cleared == 1


def test_a_leg_that_is_simply_absent_is_refused_too() -> None:
    """No row is not a commune levying nothing.

    All 699 commune pages print both legs, so a missing row is a parser
    problem however it went missing: a relabelled row, a blanked amount,
    a number in a format the pattern does not take. Read as 0.00 it costs
    207.47 EUR a year on an 80 m3 single-resident bill.
    """
    from custom_components.be_water_prices.providers.de_watergroep import parse_commune_tariff

    page = (
        "<html><body>"
        "<div>Basistarief per m³</div>"
        "<div><span>Waterverbruik drinkwater</span><span>€ 2,9251</span></div>"
        "<div><span>Afvoer afvalwater</span><span>€ 1,9572</span></div>"
        "<div><span>Zuivering van afvalwater</span><span>€ 1,7019</span></div>"
        "<div>Basistarief per liter</div>"
        "</body></html>"
    )
    with pytest.raises(ExtractorError, match="printed no gemeentelijke saneringsbijdrage"):
        parse_commune_tariff(page, year=2026, commune_label="Elders")


def test_the_unshowable_sentence_survives_the_page_wrapping_it() -> None:
    """get_text keeps a string's own newlines, so a hard-spaced literal missed."""
    from custom_components.be_water_prices.providers.de_watergroep import parse_commune_tariff

    page = fixture_html("dewatergroep_opglabbeek_2026.html")
    assert page.count("kan momenteel") >= 1
    wrapped = page.replace("kan momenteel", "kan\n            momenteel")
    assert wrapped != page, "the mutation did not land"
    with pytest.raises(ExtractorError, match="cannot be shown"):
        parse_commune_tariff(wrapped, year=2026, commune_label="Opglabbeek")


def test_an_unshowable_leg_has_its_own_failure_type() -> None:
    """It is the one failure the per-commune fetch can answer with a default."""
    from custom_components.be_water_prices.providers.de_watergroep import (
        UnshowableLeg,
        parse_commune_tariff,
    )

    with pytest.raises(UnshowableLeg):
        parse_commune_tariff(
            fixture_html("dewatergroep_opglabbeek_2026.html"),
            year=2026,
            commune_label="Opglabbeek",
        )


def _halle_2025() -> str:
    """Halle's card with its 2025 tab active, as last year's answer."""
    halle = fixture_html("dewatergroep_halle_2026.html")
    page = halle.replace('2025/hh-tarieven" class=""', '2025/hh-tarieven" class="active"')
    page = page.replace('2026/hh-tarieven" class="active"', '2026/hh-tarieven" class=""')
    assert page.count('class="active"') == halle.count('class="active"')
    assert '2025/hh-tarieven" class="active"' in page, "the 2025 tab is not active"
    return page


@pytest.mark.asyncio
async def test_a_commune_that_cannot_show_a_leg_is_served_the_default_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """3660 Opglabbeek could not finish setup at all, for months.

    The page has printed the sentence since before the refusal shipped, so
    that household had no entry and no way of knowing that leaving the
    commune blank is what works. The default is a real, current card and
    for Opglabbeek it is the figure the bill was calculated at.

    Last year's card for the same commune printing every amount does not
    change that past 31 March.
    """
    from datetime import date

    from custom_components.be_water_prices.providers import de_watergroep as dwg
    from custom_components.be_water_prices.providers._pdf import memoise_text_fetches

    pin_belgian_today(monkeypatch, date(2026, 6, 1), dwg)
    halle = fixture_html("dewatergroep_halle_2026.html")
    commune = "{SOME-OTHER-GUID}"
    url = dwg.COMMUNE_DETAIL_URL_FMT.format
    store = {
        f"{url(year=2026)}#dwg_l={commune}": fixture_html("dewatergroep_opglabbeek_2026.html"),
        f"{url(year=2025)}#dwg_l={commune}": _halle_2025(),
        f"{url(year=2026)}#dwg_l={dwg._DEFAULT_COMMUNE_GUID}": halle,
    }
    # Every answer comes from the memo, so the session is never used.
    with memoise_text_fetches(store):
        tariff = await dwg.fetch_for_commune(None, commune)  # type: ignore[arg-type]

    assert tariff.publication_label == f"De Watergroep tarieven 2026 ({dwg._DEFAULT_COMMUNE_LABEL})"
    assert tariff.valid_from == date(2026, 1, 1)
    assert tariff.valid_until == date(2026, 12, 31)


@pytest.mark.parametrize("commune", [None, "{SOME-OTHER-GUID}"])
@pytest.mark.asyncio
async def test_last_year_stands_in_for_a_card_that_cannot_show_a_leg_yet(
    monkeypatch: pytest.MonkeyPatch, commune: str | None
) -> None:
    """The 2027 card came up on 23 December 2026 with the sentence for every
    commune, the default one included, and no entry could have been set up
    or refreshed from 1 January on. After 31 March it is a failure."""
    from datetime import date

    from custom_components.be_water_prices.providers import de_watergroep as dwg
    from custom_components.be_water_prices.providers._pdf import memoise_text_fetches

    url = dwg.COMMUNE_DETAIL_URL_FMT.format
    store = {}
    for guid in {dwg._DEFAULT_COMMUNE_GUID, commune or dwg._DEFAULT_COMMUNE_GUID}:
        store[f"{url(year=2026)}#dwg_l={guid}"] = fixture_html("dewatergroep_opglabbeek_2026.html")
        store[f"{url(year=2025)}#dwg_l={guid}"] = _halle_2025()

    async def fetched() -> WaterTariff:
        if commune is None:
            return await dwg.fetch(None)  # type: ignore[arg-type]
        return await dwg.fetch_for_commune(None, commune)  # type: ignore[arg-type]

    with memoise_text_fetches(store):
        pin_belgian_today(monkeypatch, date(2026, 1, 1), dwg)
        tariff = await fetched()
        assert (tariff.valid_from, tariff.valid_until) == (date(2025, 1, 1), date(2026, 3, 31))
        label = commune or dwg._DEFAULT_COMMUNE_LABEL
        assert tariff.publication_label == f"De Watergroep tarieven 2025 ({label})"

        pin_belgian_today(monkeypatch, date(2026, 4, 1), dwg)
        with pytest.raises(dwg.UnshowableLeg):
            await fetched()


@pytest.mark.asyncio
async def test_a_commune_that_never_shows_a_leg_gets_the_default_in_january_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date

    from custom_components.be_water_prices.providers import de_watergroep as dwg
    from custom_components.be_water_prices.providers._pdf import memoise_text_fetches

    pin_belgian_today(monkeypatch, date(2026, 1, 1), dwg)
    hidden = fixture_html("dewatergroep_opglabbeek_2026.html")
    commune = "{SOME-OTHER-GUID}"
    url = dwg.COMMUNE_DETAIL_URL_FMT.format
    store = {f"{url(year=year)}#dwg_l={commune}": hidden for year in (2025, 2026)}
    store[f"{url(year=2026)}#dwg_l={dwg._DEFAULT_COMMUNE_GUID}"] = hidden
    store[f"{url(year=2025)}#dwg_l={dwg._DEFAULT_COMMUNE_GUID}"] = _halle_2025()
    with memoise_text_fetches(store):
        tariff = await dwg.fetch_for_commune(None, commune)  # type: ignore[arg-type]
    assert tariff.publication_label == f"De Watergroep tarieven 2025 ({dwg._DEFAULT_COMMUNE_LABEL})"
    assert tariff.valid_until == date(2026, 3, 31)


@pytest.mark.asyncio
async def test_the_fall_back_to_last_year_logs_no_commune(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The failure names the commune, and the INFO line quoted it once;
    users turn INFO on when they file an issue."""
    import logging
    from datetime import date

    from custom_components.be_water_prices.providers import de_watergroep as dwg
    from custom_components.be_water_prices.providers._pdf import memoise_text_fetches

    pin_belgian_today(monkeypatch, date(2026, 2, 1), dwg)
    guid = "{0D1E8F6A-1234-4ABC-9DEF-00112233AABB}"
    url = dwg.COMMUNE_DETAIL_URL_FMT.format
    store = {f"{url(year=2026)}#dwg_l={guid}": "", f"{url(year=2025)}#dwg_l={guid}": _halle_2025()}
    caplog.set_level(logging.INFO)
    with memoise_text_fetches(store):
        await dwg.fetch_for_commune(None, guid)  # type: ignore[arg-type]

    assert "De Watergroep has no 2026 card yet; trying 2025" in caplog.text
    assert guid not in caplog.text


@pytest.mark.asyncio
async def test_the_default_commune_has_nothing_to_fall_back_to() -> None:
    """Otherwise it would ask itself the same question for ever."""
    from unittest.mock import AsyncMock, patch

    from custom_components.be_water_prices.providers import de_watergroep as dwg

    cards = AsyncMock(side_effect=dwg.UnshowableLeg("cannot be shown"))
    with patch.object(dwg, "_newest_commune_card", new=cards), pytest.raises(dwg.UnshowableLeg):
        await dwg.fetch_for_commune(object(), dwg._DEFAULT_COMMUNE_GUID)
    assert cards.await_count == 1


async def test_the_commune_is_part_of_the_memo_key() -> None:
    """Every commune is asked at the same URL, the commune riding in a
    cookie, so a memo keyed on the URL alone would answer every commune
    with the first one's card. The key carries the commune: a stored
    answer is served without a request, another commune is not."""
    from custom_components.be_water_prices.providers import de_watergroep
    from custom_components.be_water_prices.providers._pdf import memoise_text_fetches

    url = de_watergroep.COMMUNE_DETAIL_URL_FMT.format(year=2026)
    store = {f"{url}#dwg_l=guid-1": "<p>Basistarief 2,1888</p>"}
    with memoise_text_fetches(store):
        text, year = await de_watergroep._fetch_commune_ajax(None, "guid-1", 2026)  # type: ignore[arg-type]
        assert (text, year) == ("<p>Basistarief 2,1888</p>", 2026)
        with pytest.raises(AttributeError):
            # A miss reaches the session, which here is nothing.
            await de_watergroep._fetch_commune_ajax(None, "guid-2", 2026)  # type: ignore[arg-type]


@pytest.mark.timeout(5)
def test_the_fixed_row_scan_stays_linear_on_a_run_of_whitespace() -> None:
    """Two free runs around the optional minus split one run of whitespace
    every way when no euro sign followed: the square of its length."""
    import re

    from custom_components.be_water_prices.providers.de_watergroep import _FIXED_ROW_RE_FMT

    row = re.compile(_FIXED_ROW_RE_FMT.format(label=r"Waterverbruik\s+drinkwater"), re.IGNORECASE)
    assert row.search("Waterverbruik drinkwater" + " " * 100_000 + "x") is None
    assert row.search("Waterverbruik drinkwater € 50 (incl. € 53" + " " * 100_000 + "x") is None
    # The 2025 card prints the second one.
    for printed in ("€ 50 (incl. € 53)", "€ 50 (incl. € 53 )"):
        fee = row.search(f"Waterverbruik drinkwater {printed}")
        assert fee is not None and fee.groups() == ("50", "53")
    korting = row.search("Waterverbruik drinkwater - € 10 (incl. - € 10,60)")
    assert korting is not None and korting.groups() == ("10", "10,60")


def test_the_printed_comforttarief_is_read_and_checked() -> None:
    """It was taken as twice the basis without a look at the page."""
    from custom_components.be_water_prices.providers.de_watergroep import parse_commune_tariff

    page = fixture_html("dewatergroep_halle_2026.html")
    assert page.count("5,8502") == 1
    for printed, comfort in (("5,8502", 5.8502), ("5,8550", 5.855)):
        card = parse_commune_tariff(
            page.replace("5,8502", printed), year=2026, commune_label="Halle"
        )
        assert card.comfort_eur_per_m3 == comfort
    with pytest.raises(ExtractorError, match="not 2x the basis"):
        parse_commune_tariff(page.replace("5,8502", "6,1000"), year=2026, commune_label="Halle")


@pytest.mark.parametrize(
    ("listed", "message"),
    [
        (True, "nothing for 2025"),
        (False, "no longer lists the saved commune; choose it again"),
        (None, "nothing for 2025"),
    ],
)
async def test_a_commune_dropped_from_the_list_asks_to_choose_again(
    monkeypatch: pytest.MonkeyPatch, listed: bool | None, message: str
) -> None:
    """The Repair offered a retry alone, which a dropped id never gets past."""
    from datetime import date

    from custom_components.be_water_prices.providers import de_watergroep as dwg
    from custom_components.be_water_prices.providers._pdf import memoise_text_fetches
    from custom_components.be_water_prices.providers.base import CommuneOption

    pin_belgian_today(monkeypatch, date(2026, 1, 20), dwg)
    commune = "{0891C1A3-FD27-4C36-AC3D-2743CD8FA2E6}"
    ids = [dwg._DEFAULT_COMMUNE_GUID, *([commune] if listed else [])]
    lister = AsyncMock(return_value=tuple(CommuneOption(id=i, label="x") for i in ids))
    if listed is None:
        lister.side_effect = ExtractorError("list down")
    monkeypatch.setattr(dwg, "list_communes", lister)
    empty = '<div class="collapse"></div>'
    url = dwg.COMMUNE_DETAIL_URL_FMT.format
    store = {f"{url(year=y)}#dwg_l={commune}": empty for y in (2025, 2026)}
    with memoise_text_fetches(store), pytest.raises(ExtractorError, match=message) as err:
        await dwg.fetch_for_commune(None, commune)  # type: ignore[arg-type]
    assert listed is not False or commune not in str(err.value)


@pytest.mark.timeout(5)
@pytest.mark.parametrize("piece", ["Basistarief per m³ ", "Basistarief per m³ Comforttarief "])
def test_a_repeated_heading_is_searched_in_linear_time(piece: str) -> None:
    """Every one of them read on to the end of the page for the next section."""
    from custom_components.be_water_prices.providers.de_watergroep import _basis_per_m3_block

    text = piece * (2_000_000 // len(piece))
    assert _basis_per_m3_block(text) is None
    table = "Basistarief per m³ Waterverbruik drinkwater € 2,5 "
    assert _basis_per_m3_block(text + "Comforttarief " + table) == (table, len(text) + 14)
