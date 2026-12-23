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

"""The bill_cost action prices a volume over closed days on the cards in force."""

from __future__ import annotations

import traceback
from dataclasses import replace
from datetime import date
from typing import Any
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized

from custom_components.be_water_prices.bill_cost import SERVICE_BILL_COST
from custom_components.be_water_prices.const import (
    CONF_CARD_ARCHIVE,
    CONF_COMMUNE,
    CONF_COMMUNE_LABEL,
    CONF_CONSUMPTION_M3_PER_YEAR,
    CONF_UTILITY,
    DOMAIN,
)
from custom_components.be_water_prices.providers import _archive
from custom_components.be_water_prices.providers.base import (
    TransientFetchError,
    WaterExtractor,
    WaterTariff,
    tariff_to_dict,
)
from custom_components.be_water_prices.providers.inbw import parse_tariff
from tests import SPGE_CVA_2026, SPGE_FSE_2026, fixture_html
from tests.harness import MockConfigEntry

# The Belgian date every test here runs on.
TODAY = "2026-11-28 11:00:00+00:00"


def _inbw_2026() -> WaterTariff:
    # Read from 2027 on, a 2026 card is carried to 31 March.
    card = parse_tariff(fixture_html("inbw_2026.html"), year=2026)
    return replace(card, valid_until=date(2026, 12, 31))


def _walloon_year(card: WaterTariff, m3: float) -> float:
    """A Walloon year's bill VAT included, written out by hand: the first
    30 m³ at half the CVD and no CVA, the rest at the full rate."""
    cvd, cva, fse = card.cvd_eur_per_m3, card.cva_eur_per_m3, card.fse_eur_per_m3
    volumetric = min(m3, 30.0) * (0.5 * cvd + fse) + max(0.0, m3 - 30.0) * (cvd + cva + fse)
    return (volumetric + card.yearly_fixed_fee) * (1.0 + card.vat_rate)


def _days_of(m3: float, days: int, card: WaterTariff) -> float:
    """``days`` days drawing ``m3`` on ``card``, allowances and fee for
    their share of the year."""
    return _walloon_year(card, m3 * 365 / days) * days / 365


async def _setup(
    hass: HomeAssistant, freezer: Any, card: WaterTariff, options: dict[str, Any] | None = None
) -> MockConfigEntry:
    freezer.move_to(TODAY)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="inBW",
        data={CONF_UTILITY: "inbw"},
        options={CONF_CONSUMPTION_M3_PER_YEAR: 80, **(options or {})},
        unique_id=f"{DOMAIN}_inbw",
    )
    entry.add_to_hass(hass)

    async def _fetch(_session: Any) -> WaterTariff:
        return card

    async def _fetch_for(_session: Any, commune: str) -> WaterTariff:
        return replace(card, publication_label=f"{card.publication_label} ({commune})")

    fake = WaterExtractor(
        id="inbw", label="inBW", region="wallonia", fetch=_fetch, fetch_for_commune=_fetch_for
    )
    with patch("custom_components.be_water_prices.coordinator.get", return_value=fake):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def _call(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    response = await hass.services.async_call(
        DOMAIN, SERVICE_BILL_COST, data, blocking=True, return_response=True
    )
    assert isinstance(response, dict)
    return response


def _archive_rows(
    monkeypatch: pytest.MonkeyPatch, rows: dict[str, WaterTariff]
) -> list[tuple[str, str, str]]:
    """Answer the archive with ``rows`` by month, and note what is asked."""
    asked: list[tuple[str, str, str]] = []

    async def _row(_session: Any, utility: str, commune: str, month: date) -> Any:
        key = f"{month:%Y-%m}"
        asked.append((utility, commune, key))
        card = rows.get(key)
        if card is None:
            return None
        return {**tariff_to_dict(card), "_seen_on": f"{key}-05"}

    monkeypatch.setattr(_archive, "archived_row", _row)
    return asked


async def test_the_worked_inbw_bill(hass: HomeAssistant, freezer: Any) -> None:
    """A yearly inBW bill from 20 November 2025 to 18 November 2026, 174 m³.

    The days are counted with both ends in, 364, where the bill prints 363.
    The archive holds nothing for 2025, so its days stand in on the 2026
    card. Spread by days, every period draws at the same yearly pace, so
    the whole is the Walloon year at 174 x 365 / 364 m³, scaled back.
    """
    card = _inbw_2026()
    assert card.cvd_eur_per_m3 == 2.6
    assert card.cva_eur_per_m3 == SPGE_CVA_2026
    assert card.fse_eur_per_m3 == SPGE_FSE_2026
    assert card.vat_rate == 0.06
    assert round(card.yearly_fixed_fee, 2) == 134.44
    assert (card.valid_from, card.valid_until) == (date(2026, 1, 1), date(2026, 12, 31))
    entry = await _setup(hass, freezer, card)

    out = await _call(
        hass,
        {"entry_id": entry.entry_id, "start": "2025-11-20", "end": "2026-11-18", "volume": 174},
    )

    whole = _walloon_year(card, 174 * 365 / 364) * 364 / 365
    assert out["cost"] == round(whole, 2)
    assert out["days"] == 364
    assert (out["start"], out["end"], out["volume"]) == ("2025-11-20", "2026-11-18", 174.0)
    assert (out["utility"], out["region"]) == ("inbw", "wallonia")
    assert out["months_on_stand_in_card"] == ["2025-11", "2025-12"]
    first, second = out["periods"]
    assert (first["start"], first["end"], first["days"], first["stand_in"]) == (
        "2025-11-20",
        "2025-12-31",
        42,
        True,
    )
    assert (second["start"], second["end"], second["days"], second["stand_in"]) == (
        "2026-01-01",
        "2026-11-18",
        322,
        False,
    )
    for period in (first, second):
        days = period["days"]
        share = 174 * days / 364
        assert period["volume"] == round(share, 3)
        assert period["cost"] == round(_days_of(share, days, card), 2)
        fixed = card.yearly_fixed_fee * 1.06 * days / 365
        assert period["fixed"] == round(fixed, 2)
        assert period["volumetric"] == round(_days_of(share, days, card) - fixed, 2)
        assert period["valid_from"] == "2026-01-01"
        assert period["valid_until"] == "2026-12-31"
        assert period["cvd_eur_per_m3"] == 2.6
        assert period["cva_eur_per_m3"] == SPGE_CVA_2026
        assert period["fse_eur_per_m3"] == SPGE_FSE_2026
        assert period["yearly_fixed_fee"] == card.yearly_fixed_fee
        assert period["vat_rate"] == 0.06
        assert period["publication_label"] == card.publication_label
        assert period["basis_eur_per_m3"] is None
        assert period["linear_eur_per_m3"] is None
    # The total is the periods' unrounded sum, rounded once.
    assert out["cost"] == round(
        _days_of(174 * 42 / 364, 42, card) + _days_of(174 * 322 / 364, 322, card), 2
    )


@pytest.mark.parametrize("until", [date(2026, 12, 31), None])
async def test_a_window_on_the_card_in_hand_asks_no_archive(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch, until: date | None
) -> None:
    """A card that states no end holds every day from its first."""
    card = replace(_inbw_2026(), valid_until=until)
    entry = await _setup(hass, freezer, card)
    asked = _archive_rows(monkeypatch, {})

    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2026-02-01", "end": "2026-07-31", "volume": 40}
    )

    assert asked == []
    assert out["months_on_stand_in_card"] == []
    (period,) = out["periods"]
    assert (period["start"], period["end"], period["days"], period["stand_in"]) == (
        "2026-02-01",
        "2026-07-31",
        181,
        False,
    )
    assert out["cost"] == round(_days_of(40, 181, card), 2)


async def test_a_month_is_billed_on_its_archived_card(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """December 2025 on the 2025 card the archive holds, January on the
    card in hand; the month is asked once, however many days it has."""
    card = _inbw_2026()
    old = replace(
        card,
        valid_from=date(2025, 1, 1),
        valid_until=date(2025, 12, 31),
        publication_label="inBW 2025",
        cvd_eur_per_m3=2.4,
        yearly_fixed_fee=20 * 2.4 + 30 * 2.6,
    )
    entry = await _setup(hass, freezer, card)
    asked = _archive_rows(monkeypatch, {"2025-12": old})

    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2025-12-01", "end": "2026-01-31", "volume": 20}
    )

    assert asked == [("inbw", "default", "2025-12")]
    assert out["months_on_stand_in_card"] == []
    first, second = out["periods"]
    assert (first["start"], first["end"], first["stand_in"]) == ("2025-12-01", "2025-12-31", False)
    assert (first["publication_label"], first["cvd_eur_per_m3"]) == ("inBW 2025", 2.4)
    assert (first["valid_from"], first["valid_until"]) == ("2025-01-01", "2025-12-31")
    assert (second["start"], second["end"], second["stand_in"]) == (
        "2026-01-01",
        "2026-01-31",
        False,
    )
    assert second["cvd_eur_per_m3"] == 2.6
    expected = _days_of(10, 31, old) + _days_of(10, 31, card)
    assert out["cost"] == round(expected, 2)


async def test_an_archived_card_not_in_force_that_day_does_not_bill_it(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A December row can hold next year's card, put up early: its days
    are not that card's, so the card in hand stands in and says so."""
    card = _inbw_2026()
    early = replace(card, publication_label="inBW 2026, put up in December", cvd_eur_per_m3=9.0)
    entry = await _setup(hass, freezer, card)
    asked = _archive_rows(monkeypatch, {"2025-12": early})

    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2025-12-15", "end": "2026-01-10", "volume": 5}
    )

    assert [month for _, _, month in asked] == [f"2025-{month:02}" for month in range(12, 0, -1)]
    assert out["months_on_stand_in_card"] == ["2025-12"]
    first, second = out["periods"]
    assert (first["end"], first["stand_in"], first["cvd_eur_per_m3"]) == ("2025-12-31", True, 2.6)
    assert (second["start"], second["stand_in"]) == ("2026-01-01", False)
    assert out["cost"] == round(_days_of(5, 27, card), 2)


def _next_year(card: WaterTariff) -> WaterTariff:
    """inBW's announced 2027 card."""
    return replace(
        card,
        valid_from=date(2027, 1, 1),
        valid_until=date(2027, 12, 31),
        publication_label="inBW 2027",
        cvd_eur_per_m3=2.76,
        cva_eur_per_m3=2.888,
        yearly_fixed_fee=20 * 2.76 + 30 * 2.888,
    )


async def test_a_month_before_the_archive_is_billed_on_a_later_row_of_its_card(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The archive's first row is September 2026's, and that card runs from
    1 January. Asked by the day's own month alone, a bill read in January
    2027 had January to August 2026 on the 2027 card."""
    old = _inbw_2026()
    new = _next_year(old)
    entry = await _setup(hass, freezer, old)
    asked = _archive_rows(monkeypatch, {f"2026-{month:02}": old for month in range(9, 13)})
    freezer.move_to("2027-01-25 11:00:00+00:00")
    entry.runtime_data.data = replace(entry.runtime_data.data, tariff=new)
    entry.runtime_data._ytd_card = None

    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2026-01-20", "end": "2027-01-17", "volume": 80}
    )

    assert out["months_on_stand_in_card"] == []
    first, second = out["periods"]
    assert (first["start"], first["end"], first["cvd_eur_per_m3"]) == (
        "2026-01-20",
        "2026-12-31",
        2.6,
    )
    assert (second["start"], second["cvd_eur_per_m3"]) == ("2027-01-01", 2.76)
    expected = _days_of(80 * 346 / 363, 346, old) + _days_of(80 * 17 / 363, 17, new)
    assert out["cost"] == round(expected, 2)
    # Each month once: January to August hold nothing, September answers.
    months = [month for _, _, month in asked]
    assert months == [f"2026-{month:02}" for month in range(1, 13)]


async def test_a_row_changed_mid_year_bills_no_day_before_it(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AIEC's card moved on 1 April: its row says nothing about March, and
    the row of the card before it, further away, does."""
    card = _inbw_2026()
    january = replace(card, cvd_eur_per_m3=2.46, publication_label="January's")
    april = replace(
        card, cvd_eur_per_m3=3.05, publication_label="April's", valid_from=date(2026, 4, 1)
    )
    entry = await _setup(hass, freezer, card)
    _archive_rows(monkeypatch, {"2026-01": january, "2026-05": april})
    freezer.move_to("2027-01-25 11:00:00+00:00")
    entry.runtime_data.data = replace(entry.runtime_data.data, tariff=_next_year(card))
    entry.runtime_data._ytd_card = None

    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2026-03-30", "end": "2026-04-02", "volume": 1}
    )

    assert [(p["start"], p["cvd_eur_per_m3"]) for p in out["periods"]] == [
        ("2026-03-30", 2.46),
        ("2026-04-01", 3.05),
    ]
    assert out["months_on_stand_in_card"] == []


async def test_last_year_s_card_in_its_grace_is_a_stand_in(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Carried to 31 March while the page is late, it prices January but is
    not January's card, in the entry or in the archive's January row. Once a
    later row holds the real one, January is billed on that."""
    old = _inbw_2026()
    carried = replace(old, valid_until=date(2027, 3, 31))
    new = _next_year(old)
    entry = await _setup(hass, freezer, old)
    data = entry.runtime_data.data
    window = {"entry_id": entry.entry_id, "start": "2026-12-30", "end": "2027-01-17", "volume": 4}

    freezer.move_to("2027-01-25 11:00:00+00:00")
    entry.runtime_data.data = replace(data, tariff=carried)
    entry.runtime_data._ytd_card = (carried, None)
    _archive_rows(monkeypatch, {"2027-01": carried})
    late = await _call(hass, window)
    assert late["months_on_stand_in_card"] == ["2027-01"]
    assert [p["stand_in"] for p in late["periods"]] == [False, True]
    assert {p["cvd_eur_per_m3"] for p in late["periods"]} == {2.6}

    freezer.move_to("2028-02-10 11:00:00+00:00")
    entry.runtime_data.data = replace(
        data, tariff=replace(new, valid_from=date(2028, 1, 1), valid_until=date(2028, 12, 31))
    )
    _archive_rows(monkeypatch, {"2026-12": old, "2027-01": carried, "2027-02": new})
    settled = await _call(hass, window)
    assert settled["months_on_stand_in_card"] == []
    assert [p["cvd_eur_per_m3"] for p in settled["periods"]] == [2.6, 2.76]


async def test_december_days_stay_on_the_running_bill_s_card(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Next year's card can be up in December, and the archive's December
    row with it. The running bill stays on the year's own card, and with no
    archive to ask, the days billed here do too."""
    old = _inbw_2026()
    entry = await _setup(hass, freezer, old, {CONF_CARD_ARCHIVE: False})
    freezer.move_to("2026-12-29 11:00:00+00:00")
    entry.runtime_data.data = replace(entry.runtime_data.data, tariff=_next_year(old))
    window = {"entry_id": entry.entry_id, "start": "2026-12-01", "end": "2026-12-28", "volume": 5}

    entry.runtime_data._ytd_card = (old, None)
    out = await _call(hass, window)
    assert out["months_on_stand_in_card"] == []
    assert out["cost"] == round(_days_of(5, 28, old), 2)

    # Held for another commune it is another card.
    entry.runtime_data._ytd_card = (old, "elsewhere")
    assert (await _call(hass, window))["months_on_stand_in_card"] == ["2026-12"]


async def test_a_row_that_cannot_price_the_household_gives_way(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VIVAQUA's September 2026 row has no intervention sociale, so it has
    no price for a BIM household; October's row is the same card with it."""
    card = _inbw_2026()
    old = replace(card, valid_from=date(2025, 1, 1), valid_until=date(2025, 12, 31))
    entry = await _setup(hass, freezer, card)
    _archive_rows(monkeypatch, {"2025-09": replace(old, cvd_eur_per_m3=0.0), "2025-10": old})

    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2025-09-01", "end": "2025-09-30", "volume": 5}
    )

    assert out["months_on_stand_in_card"] == []
    assert out["cost"] == round(_days_of(5, 30, old), 2)


async def test_a_commune_is_asked_for_and_kept_out_of_the_answer(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The archive files a commune's rows under the id the card is fetched
    for; the labels name it as the sensors would, which is not at all."""
    card = _inbw_2026()
    old = replace(
        card,
        valid_from=date(2025, 1, 1),
        valid_until=date(2025, 12, 31),
        publication_label="inBW 2025 (c42)",
    )
    entry = await _setup(
        hass, freezer, card, {CONF_COMMUNE: "c42", CONF_COMMUNE_LABEL: "1300 - Wavre"}
    )
    assert entry.runtime_data.data.tariff.publication_label.endswith("(1300 - Wavre)")
    asked = _archive_rows(monkeypatch, {"2025-12": old})

    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2025-12-31", "end": "2026-01-01", "volume": 1}
    )

    assert asked == [("inbw", "c42", "2025-12")]
    labels = [period["publication_label"] for period in out["periods"]]
    assert labels == ["inBW 2025", card.publication_label]


async def test_a_row_that_holds_no_card_is_no_card(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _setup(hass, freezer, _inbw_2026())

    async def _row(*_args: Any) -> dict[str, Any]:
        return {"utility": "inbw", "valid_from": "2025-01-01"}

    monkeypatch.setattr(_archive, "archived_row", _row)
    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2025-12-01", "end": "2025-12-31", "volume": 1}
    )
    assert out["months_on_stand_in_card"] == ["2025-12"]


async def test_a_card_past_its_end_bills_no_day_after_it(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither the card in hand nor an archived one bills a day after the
    last it states."""
    half = replace(_inbw_2026(), valid_until=date(2026, 6, 30))
    old = replace(
        half, valid_from=date(2025, 1, 1), valid_until=date(2025, 12, 31), cvd_eur_per_m3=2.4
    )
    entry = await _setup(hass, freezer, half)
    _archive_rows(monkeypatch, {"2026-07": old})

    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2026-06-29", "end": "2026-07-02", "volume": 1}
    )

    assert out["months_on_stand_in_card"] == ["2026-07"]
    first, second = out["periods"]
    assert (first["end"], first["stand_in"]) == ("2026-06-30", False)
    assert (second["start"], second["stand_in"], second["cvd_eur_per_m3"]) == (
        "2026-07-01",
        True,
        2.6,
    )


async def test_the_archive_switched_off_is_not_asked(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _inbw_2026()
    old = replace(card, valid_from=date(2025, 1, 1), valid_until=date(2025, 12, 31))
    entry = await _setup(hass, freezer, card, {CONF_CARD_ARCHIVE: False})
    asked = _archive_rows(monkeypatch, {"2025-12": old})

    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2025-12-01", "end": "2025-12-31", "volume": 5}
    )

    assert asked == []
    assert out["months_on_stand_in_card"] == ["2025-12"]
    assert out["periods"][0]["stand_in"] is True


async def test_an_unreachable_archive_fails_the_call(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The month may be held, so the card in hand does not stand in."""
    entry = await _setup(hass, freezer, _inbw_2026())

    async def _down(*_args: Any) -> None:
        raise TransientFetchError("503 fetching .../farys/blankenberge/2025-12.json")

    monkeypatch.setattr(_archive, "archived_row", _down)
    with pytest.raises(HomeAssistantError) as err:
        await _call(
            hass,
            {"entry_id": entry.entry_id, "start": "2025-12-01", "end": "2025-12-31", "volume": 5},
        )
    assert err.value.translation_key == "archive_unreachable"
    # Home Assistant logs the traceback of a call made over REST.
    assert "blankenberge" not in "".join(traceback.format_exception(err.value))


async def test_a_card_that_cannot_price_the_window_fails_the_call(
    hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    card = _inbw_2026()
    entry = await _setup(hass, freezer, card)
    _archive_rows(
        monkeypatch,
        {"2025-12": replace(card, valid_from=date(2025, 1, 1), cvd_eur_per_m3=0.0)},
    )
    with pytest.raises(HomeAssistantError) as err:
        await _call(
            hass,
            {"entry_id": entry.entry_id, "start": "2025-12-30", "end": "2026-01-02", "volume": 1},
        )
    assert err.value.translation_key == "window_not_priced"
    assert err.value.translation_placeholders == {"start": "2025-12-30", "end": "2025-12-31"}


@pytest.mark.parametrize(
    ("start", "end", "key"),
    [
        ("2026-03-02", "2026-03-01", "window_reversed"),
        ("2026-11-01", "2026-11-28", "window_not_closed"),
        ("2023-12-31", "2026-11-01", "bill_start_too_early"),
    ],
)
async def test_a_window_that_cannot_be_billed_is_refused(
    hass: HomeAssistant, freezer: Any, start: str, end: str, key: str
) -> None:
    entry = await _setup(hass, freezer, _inbw_2026())
    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, {"entry_id": entry.entry_id, "start": start, "end": end, "volume": 1})
    assert err.value.translation_key == key
    if key == "bill_start_too_early":
        assert err.value.translation_placeholders == {"earliest": "2024-01-01"}


async def test_the_edges_of_the_window_are_billed(hass: HomeAssistant, freezer: Any) -> None:
    """1 January two years back is the first day allowed, yesterday the last,
    and a single day is a window."""
    entry = await _setup(hass, freezer, _inbw_2026())
    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2024-01-01", "end": "2026-11-27", "volume": 1}
    )
    assert out["days"] == (date(2026, 11, 27) - date(2024, 1, 1)).days + 1
    assert out["months_on_stand_in_card"][0] == "2024-01"
    assert out["months_on_stand_in_card"][-1] == "2025-12"
    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2026-11-27", "end": "2026-11-27", "volume": 0}
    )
    assert out["days"] == 1


@pytest.mark.parametrize("volume", [-0.001, float("nan"), float("inf"), "a lot"])
async def test_a_volume_that_is_no_amount_of_water_is_refused(
    hass: HomeAssistant, freezer: Any, volume: Any
) -> None:
    entry = await _setup(hass, freezer, _inbw_2026())
    with pytest.raises(vol.Invalid):
        await _call(
            hass,
            {
                "entry_id": entry.entry_id,
                "start": "2026-01-01",
                "end": "2026-01-31",
                "volume": volume,
            },
        )


async def test_an_entry_that_is_not_loaded_is_refused(hass: HomeAssistant, freezer: Any) -> None:
    await _setup(hass, freezer, _inbw_2026())
    with pytest.raises(ServiceValidationError) as err:
        await _call(
            hass,
            {"entry_id": "no-such-entry", "start": "2026-01-01", "end": "2026-01-31", "volume": 1},
        )
    assert err.value.translation_key == "unknown_entry"


async def test_an_entry_with_no_card_is_refused(hass: HomeAssistant, freezer: Any) -> None:
    entry = await _setup(hass, freezer, _inbw_2026())
    entry.runtime_data.data = None  # type: ignore[assignment]
    with pytest.raises(HomeAssistantError) as err:
        await _call(
            hass,
            {"entry_id": entry.entry_id, "start": "2026-01-01", "end": "2026-01-31", "volume": 1},
        )
    assert err.value.translation_key == "nothing_priced_yet"


async def test_only_an_administrator_can_call_it(
    hass: HomeAssistant, freezer: Any, hass_read_only_user: Any, hass_admin_user: Any
) -> None:
    """It can ask the archive for every month of the window, so a user who
    is not an administrator is refused; an administrator and an automation,
    which has no user, are not."""
    entry = await _setup(hass, freezer, _inbw_2026())
    household = await hass.auth.async_create_user("Household", group_ids=[GROUP_ID_USER])
    assert not household.is_admin
    data = {"entry_id": entry.entry_id, "start": "2026-01-01", "end": "2026-01-31", "volume": 1}
    for user in (hass_read_only_user, household):
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN,
                SERVICE_BILL_COST,
                data,
                blocking=True,
                return_response=True,
                context=Context(user_id=user.id),
            )
    for context in (Context(user_id=hass_admin_user.id), None):
        response = await hass.services.async_call(
            DOMAIN, SERVICE_BILL_COST, data, blocking=True, return_response=True, context=context
        )
        assert isinstance(response, dict)
        assert response["days"] == 31


async def test_it_only_answers(hass: HomeAssistant, freezer: Any) -> None:
    from homeassistant.core import SupportsResponse

    await _setup(hass, freezer, _inbw_2026())
    assert hass.services.supports_response(DOMAIN, SERVICE_BILL_COST) is SupportsResponse.ONLY


async def test_the_answers_figures_carry_no_binary_residue(
    hass: HomeAssistant, freezer: Any
) -> None:
    """A fee summed off the rates, or a rate divided by the VAT, came out with
    sixteen digits."""
    card = replace(
        _inbw_2026(), yearly_fixed_fee=134.44000000000003, cvd_eur_per_m3=5.150943396226415
    )
    entry = await _setup(hass, freezer, card)
    out = await _call(
        hass, {"entry_id": entry.entry_id, "start": "2026-03-01", "end": "2026-03-31", "volume": 5}
    )
    (period,) = out["periods"]
    assert (period["yearly_fixed_fee"], period["cvd_eur_per_m3"]) == (134.44, 5.1509)
    assert period["linear_eur_per_m3"] is None
