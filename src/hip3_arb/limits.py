"""Hard-coded non-overridable safety limits for cross-HIP3 micro-live execution."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

# Hard caps (configuration can only tighten, never loosen)
HARD_CLIP_NOTIONAL_USD = Decimal("50")
HARD_MAX_PAIR_NOTIONAL_USD = Decimal("150")
HARD_MAX_GROSS_NOTIONAL_USD = Decimal("1000")
HARD_MAX_CONCURRENT_PAIRS = 8
HARD_MAX_UNHEDGED_USD = Decimal("60")
HARD_MAX_DAILY_LOSS_USD = Decimal("25")
HARD_MAX_ROLLING_LOSS_USD = Decimal("25")
HARD_MAX_CONSECUTIVE_UNHEDGED = 3
HARD_MIN_ENTRY_EDGE_BPS = Decimal("8.0")  # floor
HARD_MAX_ORACLE_DIFF_BPS = Decimal("25.0")  # cap
HARD_MIN_NET_FUNDING_BPS_H = Decimal("-1.0")  # floor
HARD_MAX_THIN_SLIPPAGE_BPS = Decimal("30.0")  # cap
HARD_MAX_XYZ_SLIPPAGE_BPS = Decimal("40.0")  # cap
HARD_MAX_HOLD_HOURS = 48  # cap
HARD_TARGET_ISOLATED_LEVERAGE = 5  # cap
HARD_MIN_START_USDC = Decimal("100")  # floor

# Empirically toxic / illiquid / oracle-diverged pairs locked permanently out
HARD_BLACKLIST_PAIRS = frozenset({"UNITREE", "SOXL", "SKHX", "NVDA"})
HARD_BLACKLIST_COINS = frozenset({"io:ANTH"})


class LimitValidationError(ValueError):
    """Raised when a configured limit violates safety rails or cannot be parsed."""


def exact_decimal(
    value: object,
    name: str,
    *,
    positive: bool = False,
    nonnegative: bool = False,
) -> Decimal:
    """Parse strict finite Decimal from str, int, or Decimal (rejecting bool/float)."""
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise LimitValidationError(
            f"{name} must be a string, int, or Decimal, got {type(value).__name__}"
        )
    try:
        dec = Decimal(value)
    except InvalidOperation as exc:
        raise LimitValidationError(f"{name} is not a valid decimal: {value!r}") from exc
    if not dec.is_finite():
        raise LimitValidationError(f"{name} must be finite")
    if positive and dec <= 0:
        raise LimitValidationError(f"{name} must be > 0, got {dec}")
    if nonnegative and dec < 0:
        raise LimitValidationError(f"{name} must be >= 0, got {dec}")
    return dec


def _req_int(value: object, name: str, lo: int) -> int:
    if type(value) is not int or value < lo:
        raise LimitValidationError(f"{name} must be int >= {lo}, got {value!r}")
    return value


@dataclass(frozen=True)
class ClampedLimits:
    clip_notional_usd: Decimal
    max_pair_notional_usd: Decimal
    max_gross_notional_usd: Decimal
    max_concurrent_pairs: int
    max_unhedged_usd: Decimal
    max_daily_loss_usd: Decimal
    max_rolling_loss_usd: Decimal
    max_consecutive_unhedged: int
    min_entry_edge_bps: Decimal
    max_oracle_divergence_bps: Decimal
    min_net_funding_bps_h: Decimal
    thin_ioc_slippage_bps: Decimal
    xyz_ioc_slippage_bps: Decimal
    max_hold_hours: int
    target_isolated_leverage: int
    min_start_usdc: Decimal


def clamp_limits(
    *,
    clip_notional_usd: object,
    max_pair_notional_usd: object,
    max_gross_notional_usd: object,
    max_concurrent_pairs: object,
    max_unhedged_usd: object,
    max_daily_loss_usd: object,
    max_rolling_loss_usd: object | None = None,
    max_consecutive_unhedged: object,
    min_entry_edge_bps: object,
    max_oracle_divergence_bps: object,
    min_net_funding_bps_h: object,
    thin_ioc_slippage_bps: object,
    xyz_ioc_slippage_bps: object,
    max_hold_hours: object,
    target_isolated_leverage: object,
    min_start_usdc: object,
) -> ClampedLimits:
    """Apply hard module-level ceilings and floors; configs can only make risk smaller."""
    gross = min(
        exact_decimal(max_gross_notional_usd, "max_gross_notional_usd", positive=True),
        HARD_MAX_GROSS_NOTIONAL_USD,
    )
    max_pair = min(
        exact_decimal(max_pair_notional_usd, "max_pair_notional_usd", positive=True),
        HARD_MAX_PAIR_NOTIONAL_USD,
        gross,
    )
    clip = min(
        exact_decimal(clip_notional_usd, "clip_notional_usd", positive=True),
        HARD_CLIP_NOTIONAL_USD,
        max_pair,
    )
    conc = min(_req_int(max_concurrent_pairs, "max_concurrent_pairs", 1), HARD_MAX_CONCURRENT_PAIRS)
    unhedged = min(
        exact_decimal(max_unhedged_usd, "max_unhedged_usd", positive=True),
        HARD_MAX_UNHEDGED_USD,
    )
    daily_loss = min(
        exact_decimal(max_daily_loss_usd, "max_daily_loss_usd", positive=True),
        HARD_MAX_DAILY_LOSS_USD,
    )
    rolling_loss = (
        daily_loss
        if max_rolling_loss_usd is None
        else min(
            exact_decimal(max_rolling_loss_usd, "max_rolling_loss_usd", positive=True),
            HARD_MAX_ROLLING_LOSS_USD,
            daily_loss,
        )
    )
    consec_unhedged = min(
        _req_int(max_consecutive_unhedged, "max_consecutive_unhedged", 1),
        HARD_MAX_CONSECUTIVE_UNHEDGED,
    )
    min_entry = max(
        exact_decimal(min_entry_edge_bps, "min_entry_edge_bps", positive=True),
        HARD_MIN_ENTRY_EDGE_BPS,
    )
    max_oracle = min(
        exact_decimal(max_oracle_divergence_bps, "max_oracle_divergence_bps", positive=True),
        HARD_MAX_ORACLE_DIFF_BPS,
    )
    min_fund = max(
        exact_decimal(min_net_funding_bps_h, "min_net_funding_bps_h"),
        HARD_MIN_NET_FUNDING_BPS_H,
    )
    thin_slip = min(
        exact_decimal(thin_ioc_slippage_bps, "thin_ioc_slippage_bps", positive=True),
        HARD_MAX_THIN_SLIPPAGE_BPS,
    )
    xyz_slip = min(
        exact_decimal(xyz_ioc_slippage_bps, "xyz_ioc_slippage_bps", positive=True),
        HARD_MAX_XYZ_SLIPPAGE_BPS,
    )
    hold_h = min(_req_int(max_hold_hours, "max_hold_hours", 1), HARD_MAX_HOLD_HOURS)
    iso_lev = min(_req_int(target_isolated_leverage, "target_isolated_leverage", 1), HARD_TARGET_ISOLATED_LEVERAGE)
    start_usdc = max(
        exact_decimal(min_start_usdc, "min_start_usdc", positive=True),
        HARD_MIN_START_USDC,
    )

    return ClampedLimits(
        clip_notional_usd=clip,
        max_pair_notional_usd=max_pair,
        max_gross_notional_usd=gross,
        max_concurrent_pairs=conc,
        max_unhedged_usd=unhedged,
        max_daily_loss_usd=daily_loss,
        max_rolling_loss_usd=rolling_loss,
        max_consecutive_unhedged=consec_unhedged,
        min_entry_edge_bps=min_entry,
        max_oracle_divergence_bps=max_oracle,
        min_net_funding_bps_h=min_fund,
        thin_ioc_slippage_bps=thin_slip,
        xyz_ioc_slippage_bps=xyz_slip,
        max_hold_hours=hold_h,
        target_isolated_leverage=iso_lev,
        min_start_usdc=start_usdc,
    )
