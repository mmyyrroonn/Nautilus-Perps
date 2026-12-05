"""Hard-coded non-overridable safety limits for pure-io Growth Mode market making."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

# Hard caps (configuration can only tighten, never loosen)
HARD_MAX_ORDER_NOTIONAL_USD = Decimal("1500")
HARD_MAX_COIN_NOTIONAL_USD = Decimal("2500")
HARD_MAX_GROSS_NOTIONAL_USD = Decimal("4000")
HARD_MAX_DAILY_LOSS_USD = Decimal("60")
HARD_MAX_TOTAL_LOSS_USD = Decimal("60")
HARD_MAX_COIN_STOP_LOSS_USD = Decimal("25")
HARD_MAX_LEVERAGE = 10
HARD_MIN_START_EQUITY_USD = Decimal("100")
HARD_MIN_REFRESH_MS = 250
HARD_MAX_IOC_SLIPPAGE_BPS = Decimal("50.0")
HARD_MIN_ORDER_NOTIONAL_USD = Decimal("11.0")
HARD_REQUIRE_GROWTH_MODE = True
HARD_ALLOWED_MM_DEXES: frozenset[str] = frozenset({"io", "xyz"})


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


def req_int(value: object, name: str, lo: int) -> int:
    """Validate strict integer >= lo (rejecting booleans)."""
    if type(value) is not int or value < lo:
        raise LimitValidationError(f"{name} must be int >= {lo}, got {value!r}")
    return value


@dataclass(frozen=True)
class ClampedMmLimits:
    """Normalized risk limits after applying hard module-level safety floors and ceilings.

    Note: max_order_notional_usd caps risk-increasing opening quotes (ro=False);
    reduceOnly unwind and IOC flatten orders always target full |szi| to shed exposure quickly.
    """

    max_order_notional_usd: Decimal
    max_coin_notional_usd: Decimal
    max_gross_notional_usd: Decimal
    max_daily_loss_usd: Decimal
    max_total_loss_usd: Decimal
    max_coin_stop_loss_usd: Decimal
    target_leverage: int
    min_start_equity_usd: Decimal
    min_refresh_ms: int
    emergency_ioc_slippage_bps: Decimal
    min_order_notional_usd: Decimal
    require_growth_mode: bool
    allowed_dexes: tuple[str, ...] = ("io",)


def clamp_mm_limits(
    *,
    max_order_notional_usd: object,
    max_coin_notional_usd: object,
    max_gross_notional_usd: object,
    max_daily_loss_usd: object,
    max_coin_stop_loss_usd: object,
    target_leverage: object,
    min_start_equity_usd: object,
    min_refresh_ms: object,
    emergency_ioc_slippage_bps: object,
    min_order_notional_usd: object = HARD_MIN_ORDER_NOTIONAL_USD,
    require_growth_mode: object = True,
    max_total_loss_usd: object | None = None,
    allowed_dexes: object = ("io",),
) -> ClampedMmLimits:
    """Apply hard module-level ceilings and floors; configs can only tighten risk."""
    if type(require_growth_mode) is not bool:
        raise LimitValidationError(
            f"require_growth_mode must be bool, got {type(require_growth_mode).__name__}"
        )
    if HARD_REQUIRE_GROWTH_MODE and not require_growth_mode:
        raise LimitValidationError("require_growth_mode cannot be disabled")

    if not isinstance(allowed_dexes, (list, tuple)) or not allowed_dexes:
        raise LimitValidationError("allowed_dexes must be a non-empty list of DEX names")
    norm_dexes: set[str] = set()
    for d in allowed_dexes:
        if type(d) is not str:
            raise LimitValidationError(f"allowed_dexes entries must be str, got {type(d).__name__}")
        ds = d.strip()
        if ds not in HARD_ALLOWED_MM_DEXES:
            raise LimitValidationError(
                f"allowed_dexes entry {d!r} not in allowed set {sorted(HARD_ALLOWED_MM_DEXES)}"
            )
        norm_dexes.add(ds)
    clamped_dexes = tuple(sorted(norm_dexes))

    gross = min(
        exact_decimal(max_gross_notional_usd, "max_gross_notional_usd", positive=True),
        HARD_MAX_GROSS_NOTIONAL_USD,
    )
    max_coin = min(
        exact_decimal(max_coin_notional_usd, "max_coin_notional_usd", positive=True),
        HARD_MAX_COIN_NOTIONAL_USD,
        gross,
    )
    max_order = min(
        exact_decimal(max_order_notional_usd, "max_order_notional_usd", positive=True),
        HARD_MAX_ORDER_NOTIONAL_USD,
        max_coin,
    )
    daily_loss = min(
        exact_decimal(max_daily_loss_usd, "max_daily_loss_usd", positive=True),
        HARD_MAX_DAILY_LOSS_USD,
    )
    total_loss = (
        daily_loss
        if max_total_loss_usd is None
        else min(
            exact_decimal(max_total_loss_usd, "max_total_loss_usd", positive=True),
            HARD_MAX_TOTAL_LOSS_USD,
        )
    )
    daily_loss = min(daily_loss, total_loss)
    coin_stop = min(
        exact_decimal(max_coin_stop_loss_usd, "max_coin_stop_loss_usd", positive=True),
        HARD_MAX_COIN_STOP_LOSS_USD,
        daily_loss,
    )
    lev = min(req_int(target_leverage, "target_leverage", 1), HARD_MAX_LEVERAGE)
    start_eq = max(
        exact_decimal(min_start_equity_usd, "min_start_equity_usd", positive=True),
        HARD_MIN_START_EQUITY_USD,
    )
    refresh_ms = max(req_int(min_refresh_ms, "min_refresh_ms", 1), HARD_MIN_REFRESH_MS)
    ioc_slip = min(
        exact_decimal(emergency_ioc_slippage_bps, "emergency_ioc_slippage_bps", positive=True),
        HARD_MAX_IOC_SLIPPAGE_BPS,
    )
    min_order = max(
        exact_decimal(min_order_notional_usd, "min_order_notional_usd", positive=True),
        HARD_MIN_ORDER_NOTIONAL_USD,
    )
    if max_order < min_order:
        raise LimitValidationError(
            f"max_order_notional_usd ({max_order}) < min_order_notional_usd ({min_order})"
        )

    return ClampedMmLimits(
        max_order_notional_usd=max_order,
        max_coin_notional_usd=max_coin,
        max_gross_notional_usd=gross,
        max_daily_loss_usd=daily_loss,
        max_total_loss_usd=total_loss,
        max_coin_stop_loss_usd=coin_stop,
        target_leverage=lev,
        min_start_equity_usd=start_eq,
        min_refresh_ms=refresh_ms,
        emergency_ioc_slippage_bps=ioc_slip,
        min_order_notional_usd=min_order,
        require_growth_mode=True,
        allowed_dexes=clamped_dexes,
    )
