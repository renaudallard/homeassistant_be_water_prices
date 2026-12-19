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

"""Pure cost-projection helpers (no Home Assistant imports).

Kept separate from :mod:`coordinator` so the math is unit-testable from
a plain venv. The coordinator applies :func:`compute_annual_cost`,
:func:`compute_ytd_cost` and :func:`all_in_yearly_fee` to the user's
stored options:

  * :func:`compute_annual_cost` -- the full-year projection that powers
    ``sensor.<utility>_projected_annual_cost``. Pro-rates nothing.
  * :func:`compute_ytd_cost` -- the running year-to-date bill that
    powers ``sensor.<utility>_current_year_cost``. The volumetric branch is
    the same; only the annual fees (vastrecht / redevance) are
    pro-rated by the elapsed fraction of the calendar year so the
    sensor sits at ~0 on Jan 1 and grows to the full fee by Dec 31.
  * :func:`period_cost` -- a run of days on one card, unrounded, for the
    bill_cost action, which rounds once over the whole window.
  * :func:`all_in_yearly_fee` -- the yearly fixed fee charged, korting,
    VAT and Flemish social tariff included, for
    ``sensor.<utility>_yearly_fixed_fee_charged``.
"""

from __future__ import annotations

from .const import FLANDERS_KORTING_MAX_RESIDENTS
from .providers.base import WaterTariff


def charged_yearly_fee(tariff: WaterTariff, persons: int) -> float:
    """The yearly fixed fee a household is charged, ex-VAT.

    The card's fee less the korting of at most five residents, never
    below zero. Only Flemish cards carry a korting, so elsewhere this is
    the fee as printed.
    """
    return max(
        0.0,
        tariff.yearly_fixed_fee
        - min(persons, FLANDERS_KORTING_MAX_RESIDENTS)
        * tariff.yearly_fixed_fee_per_resident_discount,
    )


# What a Flemish social-tariff household pays of its bill: VMM takes 80 %
# off the whole total, the fee line included.
_FLANDERS_SOCIAL_SHARE = 0.20


def all_in_yearly_fee(tariff: WaterTariff, persons: int, *, social_tariff: bool) -> float:
    """:func:`charged_yearly_fee` with VAT, and the Flemish social tariff.

    The Brussels intervention sociale is left out: it is a sum taken off
    the bill's total, not a share of each line.
    """
    fee = charged_yearly_fee(tariff, persons) * (1.0 + tariff.vat_rate)
    if social_tariff and tariff.region == "flanders":
        fee *= _FLANDERS_SOCIAL_SHARE
    return fee


def _bill(
    tariff: WaterTariff,
    consumption_m3: float,
    persons: int,
    fee_factor: float,
    *,
    social_tariff: bool,
) -> float | None:
    """Internal: the regional bill math, unrounded, with the annual fee
    scaled by ``fee_factor`` (1.0 for the full-year projection, 0..1 for
    YTD).

    Returns ``None`` when the tariff is shaped for a region whose math
    is not yet wired in.

    **Brussels** (linear): ``consumption × (linear + sanering) +
    fee_factor · redevance``, then VAT. ``social_tariff=True`` takes
    ``fee_factor`` of the Region's intervention sociale off, the first
    person's figure plus one per further person, and never takes the
    bill below zero. With no ``persons`` there is no household to pay it
    to. A card without the figures cannot price it and returns None.

    **Wallonia** (tier): the first 30 m³ pay ``0.5·CVD + 0·CVA + FSE``
    per m³ (CVA is exempt on the residential first block by CWaPE
    rule), 31 to 5000 m³ pay the full ``CVD + CVA + FSE``, and above
    5000 m³ the CVD falls to 90 %, plus ``fee_factor · redevance``.
    ``persons`` and ``social_tariff`` unused. The block allowances are
    annual (reset on Jan 1), so YTD consumption fills them up the same
    way an annual projection does. CILE publishes four further tranches above
    50 000 m³; nothing this integration meters comes near them.

    **Flanders** (block): basis volume = ``30 + 30·persons`` m³, which
    the decree does not cap. Inside the basis volume each m³
    pays ``basis + sanering_boven + sanering_gemeente``; above it each
    m³ pays the comforttarief which is exactly ``2 ×`` each of those
    components -- this 2× rule is mandated by VMM and applies
    uniformly, so the calc engine doubles the sanering values rather
    than the extractors carrying duplicate fields. The annual vastrecht
    is ``max(0, yearly_fixed_fee − min(persons, 5) · korting) · fee_factor``:
    the korting counts at most five residents and never takes the
    vastrecht below zero, the two rules the cards state. At the 100 EUR
    vastrecht and 20 EUR korting of 2026 the two coincide, but both
    figures are read off the cards, so neither rule stands in for the
    other.
    ``social_tariff=True`` applies the VMM 80 % reduction on the
    post-calc total.
    """
    consumption_m3 = max(0.0, consumption_m3)
    if tariff.region == "brussels":
        if tariff.linear_eur_per_m3 is None:
            return None
        per_m3 = tariff.linear_eur_per_m3 + (
            tariff.sanering_bovengemeentelijk_eur_per_m3 + tariff.sanering_gemeentelijk_eur_per_m3
        )
        ex_vat = consumption_m3 * per_m3 + fee_factor * tariff.yearly_fixed_fee
        total = ex_vat * (1.0 + tariff.vat_rate)
        if social_tariff and persons > 0:
            if tariff.social_intervention_first_person <= 0:
                # A card stored before the figures were read. Priced
                # without them, the bill would publish high and the cost
                # floor would hold it there until January.
                return None
            # Paid once a year, so the year to date takes it pro rata
            # like the fixed charge. It carries no VAT.
            intervention = (
                tariff.social_intervention_first_person
                + (persons - 1) * tariff.social_intervention_per_extra_person
            )
            total = max(0.0, total - fee_factor * intervention)
        return total

    if tariff.region == "wallonia":
        cvd = tariff.cvd_eur_per_m3
        if cvd <= 0:
            return None
        cva = tariff.cva_eur_per_m3
        fse = tariff.fse_eur_per_m3
        first_block = min(consumption_m3, 30.0) * (0.5 * cvd + fse)
        middle = max(0.0, min(consumption_m3, 5000.0) - 30.0) * (cvd + cva + fse)
        # Above 5000 m3 the CVD falls to 90 %, which every Walloon page
        # prints and AIEC's card spells out as "(0,9 x CVD) + CVA". No
        # household reaches it, but the year-to-date bill is driven by the
        # meter rather than by the configured consumption, so a shared or
        # building-wide meter can, and billing it the tranche below is
        # 376.85 EUR out at 6000 m3 on CILE's rates.
        top = max(0.0, consumption_m3 - 5000.0) * (0.9 * cvd + cva + fse)
        ex_vat = first_block + middle + top + fee_factor * tariff.yearly_fixed_fee
        return ex_vat * (1.0 + tariff.vat_rate)

    if tariff.region == "flanders":
        if tariff.basis_eur_per_m3 is None:
            return None
        comfort = (
            tariff.comfort_eur_per_m3
            if tariff.comfort_eur_per_m3 is not None
            else 2.0 * tariff.basis_eur_per_m3
        )
        san = tariff.sanering_bovengemeentelijk_eur_per_m3 + tariff.sanering_gemeentelijk_eur_per_m3
        basis_volume = 30.0 + 30.0 * persons
        consumed_basis = min(consumption_m3, basis_volume)
        consumed_comfort = max(0.0, consumption_m3 - basis_volume)
        per_m3_basis = tariff.basis_eur_per_m3 + san
        per_m3_comfort = comfort + 2.0 * san
        volumetric = consumed_basis * per_m3_basis + consumed_comfort * per_m3_comfort
        ex_vat = volumetric + fee_factor * charged_yearly_fee(tariff, persons)
        total = ex_vat * (1.0 + tariff.vat_rate)
        if social_tariff:
            total *= _FLANDERS_SOCIAL_SHARE
        return total

    return None


def _compute_bill(
    tariff: WaterTariff,
    consumption_m3: float,
    persons: int,
    fee_factor: float,
    *,
    social_tariff: bool,
) -> float | None:
    """Internal: :func:`_bill` rounded to the cent."""
    total = _bill(tariff, consumption_m3, persons, fee_factor, social_tariff=social_tariff)
    return None if total is None else round(total, 2)


def compute_annual_cost(
    tariff: WaterTariff,
    consumption_m3: float,
    persons: int,
    *,
    social_tariff: bool = False,
) -> float | None:
    """Return the full-year projected VAT-incl bill in EUR (annual fees at 100 %).

    See :func:`_bill` for the per-region math.
    """
    return _compute_bill(tariff, consumption_m3, persons, 1.0, social_tariff=social_tariff)


def compute_ytd_cost(
    tariff: WaterTariff,
    consumption_m3_ytd: float,
    persons: int,
    year_elapsed_fraction: float,
    *,
    social_tariff: bool = False,
) -> float | None:
    """Return the running YTD VAT-incl bill in EUR.

    ``consumption_m3_ytd`` is the m³ consumed since Jan 1 of the
    current year (read from HA's recorder by the coordinator).
    ``year_elapsed_fraction`` is in ``[0.0, 1.0]`` and pro-rates the
    annual vastrecht / redevance so the sensor grows day by day instead
    of jumping to the full annual fee on Jan 1. The volumetric branch
    is identical to :func:`compute_annual_cost`: block / tier
    allowances are annual and reset on Jan 1, so YTD consumption fills
    them up exactly as a full-year projection would.
    """
    fee_factor = max(0.0, min(1.0, year_elapsed_fraction))
    return _compute_bill(
        tariff, consumption_m3_ytd, persons, fee_factor, social_tariff=social_tariff
    )


def period_cost(
    tariff: WaterTariff,
    consumption_m3: float,
    days: int,
    persons: int,
    *,
    social_tariff: bool = False,
) -> float | None:
    """Return the unrounded VAT-incl bill in EUR of ``days`` days on
    ``tariff`` that drew ``consumption_m3``.

    Every annual allowance and annual fee counts for ``days / 365`` of
    itself. The bill is piecewise linear in the volume and in the fee, so
    that is the year's bill at the volume those days draw over 365 of them,
    scaled back by ``days / 365``. Left unrounded, so a window of several
    runs is rounded once, on its total.
    """
    if days <= 0:
        raise ValueError("a run of days holds at least one day")
    annual = _bill(tariff, consumption_m3 * 365 / days, persons, 1.0, social_tariff=social_tariff)
    return None if annual is None else annual * days / 365
