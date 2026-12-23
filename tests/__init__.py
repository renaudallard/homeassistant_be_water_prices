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

"""Test helpers for be_water_prices."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from custom_components.be_water_prices.providers import base

if TYPE_CHECKING:
    from datetime import date

    import pytest

    from custom_components.be_water_prices.coordinator import WaterCoordinator

FIXTURES = Path(__file__).parent / "fixtures"

# The SPGE figures every 2026 Walloon page prints, in EUR/m3 ex-VAT.
SPGE_CVA_2026 = 2.748
SPGE_FSE_2026 = 0.0339


def fixture_html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def let_the_fetch_interval_pass(coordinator: WaterCoordinator) -> None:
    """Have the coordinator's next refresh fetch, as it does once
    ``MIN_FETCH_INTERVAL``, a quarter of an hour, has passed since the last."""
    coordinator._last_fetch_at = None


def pin_belgian_today(monkeypatch: pytest.MonkeyPatch, day: date, *modules: object) -> None:
    """Have ``providers.base`` and the provider ``modules`` take ``day`` for
    today's date in Belgium. Each module holds its own name for it."""
    for module in (base, *modules):
        monkeypatch.setattr(module, "belgian_today", lambda: day)
