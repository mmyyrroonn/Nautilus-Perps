import pytest
from decimal import Decimal

from src.carry.limits import (
    HARD_MIN_ENTRY_CARRY_BPS_H,
    clamp_limits,
    ClampedLimits,
)


def test_clamp_limits_defaults_entry_carry():
    """When entry_carry_bps_h is None, the hard minimum should be used."""
    limits = clamp_limits(
        max_slots=4,
        leg_notional_usd=Decimal("100"),
        slice_usd=Decimal("50"),
        max_venue_notional_usd=Decimal("300"),
        max_gross_notional_usd=Decimal("800"),
        max_unhedged_usd=Decimal("80"),
        max_unhedged_secs=10,
        max_daily_loss_usd=Decimal("60"),
        margin_guard_pct=Decimal("20"),
        entry_carry_bps_h=None,
    )
    assert isinstance(limits, ClampedLimits)
    assert limits.min_entry_carry_bps_h == HARD_MIN_ENTRY_CARRY_BPS_H