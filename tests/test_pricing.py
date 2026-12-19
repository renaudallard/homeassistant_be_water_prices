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

"""Cost-computation tests (Brussels and Wallonia branches)."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from custom_components.be_water_prices.pricing import (
    all_in_yearly_fee,
    compute_annual_cost,
    compute_ytd_cost,
    period_cost,
)
from custom_components.be_water_prices.providers.base import WaterTariff
from tests import SPGE_CVA_2026, SPGE_FSE_2026


def _vivaqua_2026() -> WaterTariff:
    return WaterTariff(
        utility="vivaqua",
        region="brussels",
        valid_from=date(2026, 1, 1),
        valid_until=date(2026, 12, 31),
        publication_label="2026",
        source_url="https://example.invalid/",
        yearly_fixed_fee=40.23 / 1.06,
        linear_eur_per_m3=2.62 / 1.06,
        sanering_gemeentelijk_eur_per_m3=2.73 / 1.06,
        social_intervention_first_person=58.70,
        social_intervention_per_extra_person=53.36,
        vat_rate=0.06,
    )


def _swde_2026() -> WaterTariff:
    cvd = 3.24
    return WaterTariff(
        utility="swde",
        region="wallonia",
        valid_from=date(2026, 1, 1),
        valid_until=date(2026, 12, 31),
        publication_label="2026",
        source_url="https://example.invalid/",
        yearly_fixed_fee=20 * cvd + 30 * SPGE_CVA_2026,
        cvd_eur_per_m3=cvd,
        cva_eur_per_m3=SPGE_CVA_2026,
        fse_eur_per_m3=SPGE_FSE_2026,
        vat_rate=0.06,
    )


def test_brussels_linear_matches_handcalc() -> None:
    # 80 m³ * € 5,35 (VAT-incl total per m³) + € 40,23 fixed = € 468,23.
    assert compute_annual_cost(_vivaqua_2026(), consumption_m3=80, persons=1) == 468.23


def test_brussels_zero_consumption_only_pays_redevance() -> None:
    assert compute_annual_cost(_vivaqua_2026(), consumption_m3=0, persons=1) == 40.23


def test_negative_consumption_is_clamped_to_zero() -> None:
    # Defensive: compute_annual_cost should never produce a negative bill
    # for a malformed consumption input. Same redevance as the zero case.
    assert compute_annual_cost(_vivaqua_2026(), consumption_m3=-5, persons=1) == 40.23
    assert compute_annual_cost(_swde_2026(), consumption_m3=-5, persons=1) == 156.07


def test_wallonia_zero_consumption_pays_full_redevance() -> None:
    # 20·CVD + 30·CVA = 64.80 + 82.44 = 147.24 ex-VAT, ×1.06 = 156.0744 → 156.07.
    assert compute_annual_cost(_swde_2026(), consumption_m3=0, persons=1) == 156.07


def test_wallonia_thirty_m3_uses_only_first_block() -> None:
    # First-block per-m³ ex-VAT = 0.5·CVD + FSE = 0.5·3.24 + 0.0339 = 1.6539
    # (CVA is exempt on the residential first 30 m³ per CWaPE).
    # 30 × 1.6539 + redevance(147.24) = 49.617 + 147.24 = 196.857 ex-VAT
    # ×1.06 = 208.668 → 208.67.
    assert compute_annual_cost(_swde_2026(), consumption_m3=30, persons=1) == 208.67


def test_wallonia_eighty_m3_crosses_into_second_block() -> None:
    # 30 × 1.6539 + 50 × (3.24 + 2.748 + 0.0339) + 147.24
    # = 49.617 + 50·6.0219 + 147.24
    # = 49.617 + 301.095 + 147.24 = 497.952 ex-VAT, ×1.06 = 527.829 → 527.83.
    assert compute_annual_cost(_swde_2026(), consumption_m3=80, persons=1) == 527.83


def test_wallonia_returns_none_when_cvd_unset() -> None:
    bad = WaterTariff(
        utility="custom",
        region="wallonia",
        valid_from=date(2026, 1, 1),
        valid_until=None,
        publication_label="x",
        source_url="https://example.invalid/",
        yearly_fixed_fee=147.24,
        # cvd defaults to 0.0 -- shaped for Wallonia but not parsable.
    )
    assert compute_annual_cost(bad, 80, 1) is None


def _de_watergroep_2026() -> WaterTariff:
    return WaterTariff(
        utility="de_watergroep",
        region="flanders",
        valid_from=date(2026, 1, 1),
        valid_until=date(2026, 12, 31),
        publication_label="2026",
        source_url="https://example.invalid/",
        yearly_fixed_fee=50.0,  # drinkwater leg only
        yearly_fixed_fee_per_resident_discount=10.0,
        basis_eur_per_m3=2.9521,
        comfort_eur_per_m3=5.9042,
        # Sanering=0; this tariff intentionally only models the drinkwater leg.
        vat_rate=0.06,
    )


def _pidpa_2026() -> WaterTariff:
    return WaterTariff(
        utility="pidpa",
        region="flanders",
        valid_from=date(2026, 1, 1),
        valid_until=date(2026, 12, 31),
        publication_label="2026",
        source_url="https://example.invalid/",
        yearly_fixed_fee=100.0,
        yearly_fixed_fee_per_resident_discount=20.0,
        basis_eur_per_m3=2.0848,
        comfort_eur_per_m3=4.1696,
        sanering_gemeentelijk_eur_per_m3=1.6533,
        sanering_bovengemeentelijk_eur_per_m3=1.1809,
        vat_rate=0.06,
    )


def test_flanders_de_watergroep_drinkwater_only_handcalc() -> None:
    # 72m³, 2 persons, drinkwater leg only:
    # vastrecht = 50 - 2·10 = 30; basis_volume = 30+30·2 = 90; all 72 in basis
    # volumetric = 72 · 2.9521 = 212.55; ex-VAT = 30 + 212.55 = 242.55
    # incl-VAT = 242.55 · 1.06 = 257.10
    assert compute_annual_cost(_de_watergroep_2026(), 72, 2) == 257.1


def test_flanders_pidpa_full_bill_handcalc() -> None:
    # 80m³, 1 person:
    # basis_vol = 60, consumed_basis = 60, consumed_comfort = 20
    # per_m3_basis = 2.0848 + 1.6533 + 1.1809 = 4.919
    # per_m3_comfort = 4.1696 + 2·(1.6533 + 1.1809) = 9.838
    # volumetric = 60·4.919 + 20·9.838 = 295.14 + 196.76 = 491.90
    # vastrecht = 100 - 1·20 = 80; ex-VAT = 491.90 + 80 = 571.90
    # incl-VAT = 571.90 · 1.06 = 606.214 → 606.21
    assert compute_annual_cost(_pidpa_2026(), 80, 1) == 606.21


def test_flanders_pidpa_all_basis_with_four_persons() -> None:
    # basis_vol = 30 + 30·4 = 150; 100m³ all in basis
    # per_m3_basis = 4.919; volumetric = 100·4.919 = 491.90
    # vastrecht = 100 - 4·20 = 20; ex-VAT = 491.90 + 20 = 511.90
    # incl-VAT = 511.90 · 1.06 = 542.614 → 542.61
    assert compute_annual_cost(_pidpa_2026(), 100, 4) == 542.61


def test_flanders_social_tariff_applies_eighty_percent_reduction() -> None:
    full = compute_annual_cost(_pidpa_2026(), 80, 1)
    discounted = compute_annual_cost(_pidpa_2026(), 80, 1, social_tariff=True)
    assert full is not None and discounted is not None
    assert discounted == round(full * 0.20, 2)


def test_flanders_social_tariff_zero_consumption_still_pays_vastrecht_share() -> None:
    # 0 m³ on social tariff: only the (1-person) vastrecht of 80 EUR ex-VAT,
    # ×1.06 VAT, ×0.20 social reduction → 16.96.
    assert compute_annual_cost(_pidpa_2026(), 0, 1, social_tariff=True) == 16.96


def test_flanders_consumption_exactly_at_basis_volume_boundary() -> None:
    # 1 person, basis_volume = 60 m³. Exactly 60 m³ must bill all-basis
    # with nothing leaking onto the comfort tier.
    # per_m3_basis = 2.0848 + 1.6533 + 1.1809 = 4.9190
    # volumetric = 60 · 4.9190 = 295.14
    # vastrecht  = 100 - 1·20 = 80
    # ex-VAT = 375.14; ×1.06 = 397.6484 → 397.65.
    assert compute_annual_cost(_pidpa_2026(), 60, 1) == 397.65


def test_a_large_household_gets_its_whole_basis_volume() -> None:
    """The free block is 30 m3 per resident with no cap in the decree.

    Bounding the input at five residents clamped the block to 180 m3, so
    a seven-person household paid the comforttarief on 60 m3 it should
    have had at the basistarief.
    """
    from custom_components.be_water_prices.const import MAX_PERSONS, MIN_PERSONS

    assert MIN_PERSONS == 0
    assert MAX_PERSONS > 5
    five = compute_annual_cost(_pidpa_2026(), 250, 5)
    seven = compute_annual_cost(_pidpa_2026(), 250, 7)
    assert five is not None and seven is not None
    # Both have had the vastrecht cancelled by the korting, so the whole
    # difference is the extra 60 m3 sitting in the basis block.
    assert seven < five


def test_a_wooneenheid_with_no_residents_is_allowed() -> None:
    """A second home has nobody domiciled; it still gets the 30 m3 block."""
    cost = compute_annual_cost(_pidpa_2026(), 20, 0)
    assert cost is not None and cost > 0


def test_flanders_vastrecht_floors_at_zero_for_huge_household() -> None:
    # An extreme: persons=10 would give negative vastrecht under naive math.
    # The MIN/MAX_PERSONS clamp lives in the config flow; the math itself
    # floors at 0 so a misconfigured options dict can't produce a negative bill.
    cost_clamped = compute_annual_cost(_pidpa_2026(), 0, 10)
    assert cost_clamped == 0.0


def test_the_korting_counts_at_most_five_residents() -> None:
    """The cards cap the korting at five domiciled residents. At 100 EUR
    and 20 EUR the floor at zero does the same job, but the two figures
    are read off the cards: a vastrecht that rises without its korting
    still leaves something to pay past the fifth resident."""
    import dataclasses

    dearer = dataclasses.replace(_pidpa_2026(), yearly_fixed_fee=110.0)
    # 110 - 5 x 20 = 10 EUR ex-VAT, 10.60 with VAT, at no consumption.
    assert compute_annual_cost(dearer, 0, 5) == 10.6
    assert compute_annual_cost(dearer, 0, 7) == 10.6


def test_returns_none_for_unwired_region() -> None:
    bogus = WaterTariff(
        utility="other",
        region="atlantis",  # not in REGIONS
        valid_from=date(2026, 1, 1),
        valid_until=None,
        publication_label="x",
        source_url="https://example.invalid/",
        yearly_fixed_fee=50.0,
        basis_eur_per_m3=2.95,
    )
    assert compute_annual_cost(bogus, 80, 2) is None


# ---------------------------------------------------------------------------
# YTD (compute_ytd_cost) tests
# ---------------------------------------------------------------------------


def test_ytd_on_jan_1_with_no_consumption_is_zero() -> None:
    # Brand new year, 0 m³ consumed, ~0 days elapsed → 0 EUR (no fees yet).
    assert compute_ytd_cost(_vivaqua_2026(), 0, 1, 0.0) == 0.0


def test_ytd_jan_1_with_consumption_bills_volumetric_no_redevance() -> None:
    # Some water consumed, but ~0 days elapsed: volumetric only, fee_factor=0.
    # Brussels: 5 · (2.62/1.06 + 2.73/1.06) ·1.06 = 5 · 5.35 = 26.75.
    assert compute_ytd_cost(_vivaqua_2026(), 5, 1, 0.0) == 26.75


def test_ytd_at_year_end_matches_annual_projection() -> None:
    # Full year elapsed, full annual consumption -> identical to annual.
    annual = compute_annual_cost(_vivaqua_2026(), 80, 1)
    ytd = compute_ytd_cost(_vivaqua_2026(), 80, 1, 1.0)
    assert annual == ytd


def test_ytd_brussels_pro_rates_redevance_at_half_year() -> None:
    # 40 m³ consumed by mid-year (fee_factor = 0.5).
    # ex-VAT = 40·(5.35/1.06) + 0.5·(40.23/1.06) = 220.8632...
    # ×1.06 = 234.115; banker's rounding → 234.12.
    assert compute_ytd_cost(_vivaqua_2026(), 40, 1, 0.5) == 234.12


def test_brussels_bim_household_gets_the_intervention_off() -> None:
    # A family of four: 58,70 + 3 x 53,36 = 218,78 EUR off 468,23.
    assert compute_annual_cost(_vivaqua_2026(), 80, 4, social_tariff=True) == 249.45
    assert compute_annual_cost(_vivaqua_2026(), 80, 4) == 468.23


def test_brussels_intervention_needs_a_household() -> None:
    assert compute_annual_cost(_vivaqua_2026(), 80, 0, social_tariff=True) == 468.23


def test_brussels_intervention_never_takes_the_bill_below_zero() -> None:
    # 40,23 EUR of fixed charge against 58,70 + 53,36 for two people.
    assert compute_annual_cost(_vivaqua_2026(), 0, 2, social_tariff=True) == 0.0


def test_a_card_without_the_intervention_cannot_price_a_bim_household() -> None:
    """A card saved before the figures were read would bill high, and the
    cost floor would then hold that figure until January."""
    old = replace(
        _vivaqua_2026(),
        social_intervention_first_person=0.0,
        social_intervention_per_extra_person=0.0,
    )
    assert compute_annual_cost(old, 80, 4, social_tariff=True) is None
    assert compute_ytd_cost(old, 40, 1, 0.25, social_tariff=True) is None
    assert compute_annual_cost(old, 80, 4) == 468.23


def test_ytd_brussels_pro_rates_the_intervention() -> None:
    # A quarter of the year: 40 x 5,35 + 0,25 x 40,23 = 224,0575 billed,
    # less 0,25 x 58,70 = 14,675 for one person.
    assert compute_ytd_cost(_vivaqua_2026(), 40, 1, 0.25, social_tariff=True) == 209.38


def test_the_social_option_does_not_touch_a_walloon_bill() -> None:
    assert compute_annual_cost(_swde_2026(), 80, 4, social_tariff=True) == compute_annual_cost(
        _swde_2026(), 80, 4
    )


def test_ytd_wallonia_pro_rates_redevance_only() -> None:
    # SWDE 80 m³, mid-year:
    # first_block = 30 · 1.6539 = 49.617
    # rest        = 50 · 6.0219 = 301.095
    # redevance·0.5 = 0.5 · 147.24 = 73.62
    # ex-VAT = 49.617 + 301.095 + 73.62 = 424.332; ×1.06 = 449.79
    assert compute_ytd_cost(_swde_2026(), 80, 1, 0.5) == 449.79


def test_ytd_flanders_full_consumption_pro_rated_vastrecht() -> None:
    # Pidpa, 80 m³, 1 person, mid-year:
    # volumetric (same as annual) = 491.90 ex-VAT
    # vastrecht = max(0, 100 - 1·20) · 0.5 = 40
    # ex-VAT = 491.90 + 40 = 531.90; ×1.06 = 563.81
    assert compute_ytd_cost(_pidpa_2026(), 80, 1, 0.5) == 563.81


def test_ytd_year_elapsed_fraction_clamps_to_unit_interval() -> None:
    # Negative or >1 fractions are silently clamped so a clock-skew bug
    # in the coordinator can't produce a nonsense bill.
    low = compute_ytd_cost(_vivaqua_2026(), 0, 1, -0.5)
    high = compute_ytd_cost(_vivaqua_2026(), 0, 1, 1.5)
    assert low == 0.0
    assert high == compute_ytd_cost(_vivaqua_2026(), 0, 1, 1.0)


def test_ytd_returns_none_for_unwired_region() -> None:
    bogus = WaterTariff(
        utility="other",
        region="atlantis",
        valid_from=date(2026, 1, 1),
        valid_until=None,
        publication_label="x",
        source_url="https://example.invalid/",
        yearly_fixed_fee=50.0,
        basis_eur_per_m3=2.95,
    )
    assert compute_ytd_cost(bogus, 40, 1, 0.5) is None


def test_wallonia_above_5000_m3_pays_ninety_percent_of_the_cvd() -> None:
    """AIEC's own card prints "(0,9 x CVD) + CVA" for the third tranche."""
    cvd = 3.5552
    t = _swde_2026()
    t = type(t)(
        **{
            **t.__dict__,
            "cvd_eur_per_m3": cvd,
            "yearly_fixed_fee": 20 * cvd + 30 * SPGE_CVA_2026,
        }
    )
    fee = 20 * cvd + 30 * SPGE_CVA_2026
    fse = SPGE_FSE_2026
    cva = SPGE_CVA_2026
    expected = round(
        (30 * (0.5 * cvd + fse) + 4970 * (cvd + cva + fse) + 1000 * (0.9 * cvd + cva + fse) + fee)
        * 1.06,
        2,
    )
    assert compute_annual_cost(t, consumption_m3=6000, persons=1) == expected


def test_the_third_tranche_does_not_disturb_a_household_volume() -> None:
    """Everything at or below 5000 m3 must be exactly what it was."""
    t = _swde_2026()
    assert compute_annual_cost(t, consumption_m3=80, persons=1) == 527.83
    assert compute_annual_cost(t, consumption_m3=30, persons=1) == 208.67
    at_boundary = compute_annual_cost(t, consumption_m3=5000, persons=1)
    just_over = compute_annual_cost(t, consumption_m3=5001, persons=1)
    assert at_boundary is not None and just_over is not None
    assert just_over > at_boundary


# Both helpers over a grid, as they priced before the bill math was split
# into an unrounded core: (card, m3, persons, social, annual, YTD at half
# the year).
_PRICED_BEFORE = [
    ("vivaqua", 0.0, 1, False, 40.23, 20.11),
    ("vivaqua", 0.0, 4, True, 0.0, 0.0),
    ("vivaqua", 30.0, 1, False, 200.73, 180.62),
    ("vivaqua", 30.0, 4, True, 0.0, 71.23),
    ("vivaqua", 174.0, 1, False, 971.13, 951.02),
    ("vivaqua", 174.0, 4, True, 752.35, 841.63),
    ("vivaqua", 6000.0, 1, False, 32140.23, 32120.12),
    ("vivaqua", 6000.0, 4, True, 31921.45, 32010.73),
    ("swde", 0.0, 1, False, 156.07, 78.04),
    ("swde", 0.0, 4, True, 156.07, 78.04),
    ("swde", 30.0, 1, False, 208.67, 130.63),
    ("swde", 30.0, 4, True, 208.67, 130.63),
    ("swde", 174.0, 1, False, 1127.85, 1049.81),
    ("swde", 174.0, 4, True, 1127.85, 1049.81),
    ("swde", 6000.0, 1, False, 37973.02, 37894.98),
    ("swde", 6000.0, 4, True, 37973.02, 37894.98),
    ("dwg", 0.0, 1, False, 42.4, 21.2),
    ("dwg", 0.0, 4, True, 2.12, 1.06),
    ("dwg", 30.0, 1, False, 136.28, 115.08),
    ("dwg", 30.0, 4, True, 20.9, 19.84),
    ("dwg", 174.0, 1, False, 943.62, 922.42),
    ("dwg", 174.0, 4, True, 126.04, 124.98),
    ("dwg", 6000.0, 1, False, 37405.36, 37384.16),
    ("dwg", 6000.0, 4, True, 7418.39, 7417.33),
    ("pidpa", 0.0, 1, False, 84.8, 42.4),
    ("pidpa", 0.0, 4, True, 4.24, 2.12),
    ("pidpa", 30.0, 1, False, 241.22, 198.82),
    ("pidpa", 30.0, 4, True, 35.52, 33.4),
    ("pidpa", 174.0, 1, False, 1586.47, 1544.07),
    ("pidpa", 174.0, 4, True, 210.72, 208.6),
    ("pidpa", 6000.0, 1, False, 62341.63, 62299.23),
    ("pidpa", 6000.0, 4, True, 12361.75, 12359.63),
]
_CARDS = {
    "vivaqua": _vivaqua_2026,
    "swde": _swde_2026,
    "dwg": _de_watergroep_2026,
    "pidpa": _pidpa_2026,
}


@pytest.mark.parametrize(("card", "m3", "persons", "social", "annual", "ytd"), _PRICED_BEFORE)
def test_the_sensors_price_as_they_did(
    card: str, m3: float, persons: int, social: bool, annual: float, ytd: float
) -> None:
    tariff = _CARDS[card]()
    assert compute_annual_cost(tariff, m3, persons, social_tariff=social) == annual
    assert compute_ytd_cost(tariff, m3, persons, 0.5, social_tariff=social) == ytd


@pytest.mark.parametrize("card", sorted(_CARDS))
@pytest.mark.parametrize("social", [False, True])
def test_a_run_of_days_is_its_share_of_the_year(card: str, social: bool) -> None:
    """Allowances and fees count for days / 365 of themselves: a whole year
    is the annual bill, unrounded, and a fifth of the days drawing a fifth
    of the water is a fifth of it."""
    tariff = _CARDS[card]()
    year = period_cost(tariff, 174.0, 365, 3, social_tariff=social)
    assert year is not None
    assert round(year, 2) == compute_annual_cost(tariff, 174.0, 3, social_tariff=social)
    share = period_cost(tariff, 174.0 * 73 / 365, 73, 3, social_tariff=social)
    assert share == pytest.approx(year * 73 / 365)


def test_a_run_of_days_spreads_the_walloon_first_block() -> None:
    """Over 73 days, a fifth of the year, the first block is 6 m³."""
    t = _swde_2026()
    cvd, cva, fse = t.cvd_eur_per_m3, t.cva_eur_per_m3, t.fse_eur_per_m3
    expected = (6 * (0.5 * cvd + fse) + 4 * (cvd + cva + fse) + t.yearly_fixed_fee / 5) * 1.06
    assert period_cost(t, 10.0, 73, 1) == pytest.approx(expected)


def test_a_run_of_no_days_is_refused() -> None:
    with pytest.raises(ValueError):
        period_cost(_swde_2026(), 1.0, 0, 1)


def test_a_run_of_days_on_a_card_that_cannot_price_is_none() -> None:
    assert period_cost(replace(_swde_2026(), cvd_eur_per_m3=0.0), 1.0, 10, 1) is None


# Worked out by hand from each card's printed fee, korting and VAT.
@pytest.mark.parametrize(
    ("card", "persons", "social", "expected"),
    [
        # (100 - 20) x 1.06
        pytest.param(_pidpa_2026(), 1, False, 84.8, id="flanders-one-resident"),
        # Nobody domiciled, no korting: 100 x 1.06
        pytest.param(_pidpa_2026(), 0, False, 106.0, id="flanders-no-resident"),
        # The korting counts five of seven residents: (100 - 5 x 10) x 1.06
        pytest.param(
            replace(_pidpa_2026(), yearly_fixed_fee_per_resident_discount=10.0),
            7,
            False,
            53.0,
            id="flanders-korting-cap",
        ),
        # 100 - 5 x 20 floors at zero
        pytest.param(_pidpa_2026(), 7, False, 0.0, id="flanders-floor"),
        # The social tariff takes 80 % off the whole bill: 84.80 x 0.2
        pytest.param(_pidpa_2026(), 1, True, 16.96, id="flanders-social"),
        # (20 x 3.24 + 30 x 2.748) x 1.06, no korting or social cut in Wallonia
        pytest.param(_swde_2026(), 3, True, 156.0744, id="wallonia"),
        # The card prints 40.23 with VAT; the intervention sociale is a sum
        # off the bill, not a share of the fee
        pytest.param(_vivaqua_2026(), 4, True, 40.23, id="brussels"),
    ],
)
def test_the_yearly_fee_with_vat_is_the_one_charged(
    card: WaterTariff, persons: int, social: bool, expected: float
) -> None:
    assert all_in_yearly_fee(card, persons, social_tariff=social) == pytest.approx(expected)


@pytest.mark.parametrize("social", [False, True])
def test_the_bill_charges_the_same_yearly_fee(social: bool) -> None:
    """At no consumption a year's bill is the fee alone, so the two agree.

    Not on a Brussels BIM household, whose bill also has the intervention
    sociale taken off.
    """
    for name, card in _CARDS.items():
        if social and name == "vivaqua":
            continue
        for persons in (0, 1, 4, 7):
            assert compute_annual_cost(card(), 0, persons, social_tariff=social) == round(
                all_in_yearly_fee(card(), persons, social_tariff=social), 2
            )
