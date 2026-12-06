"""Strict TOML configuration loader for hip3_mm pure-io market making."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import time as dt_time
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import tomllib
from typing import Any

from .limits import (
    ClampedMmLimits,
    HARD_MIN_ORDER_NOTIONAL_USD,
    LimitValidationError,
    clamp_mm_limits,
    exact_decimal,
    req_int,
)

SUPPORTED_MODES = frozenset({"paper", "live"})

_TOP_KEYS = {
    "schema_version",
    "mode",
    "environment",
    "state_path",
    "log_dir",
    "coins",
    "blackout_windows",
    "policy",
    "risk",
    "runtime",
}
_COIN_KEYS = {
    "coin",
    "xyz_twin",
    "base_order_notional_usd",
    "max_coin_notional_usd",
    "inventory_size_slope",
    "grid_step_bps",
    "min_grid_ticks",
    "min_half_spread_bps",
    "ro_false_behind_bbo_ticks",
    "disable_during_us_rth",
}
_BLACKOUT_KEYS = {"name", "start_et", "end_et", "weekdays"}
_POLICY_KEYS = {
    "min_refresh_ms",
    "open_size_reprice_threshold",
    "unwind_size_reprice_threshold",
    "ro_true_improve_bbo",
    "wind_down_mins",
    "xyz_jump_window_secs",
    "xyz_jump_block_bps",
    "xyz_freeze_secs",
    "xyz_lead_block_bps",
    "vol_pause_1m_bps",
    "vol_emergency_5m_bps",
    "max_hold_secs",
    "slow_bleed_stop_usd",
    "coin_cooldown_secs",
    "maker_fee_bps",
    "taker_fee_bps",
    "unwind_min_profit_bps",
    "unwind_profit_hold_secs",
    "unwind_breakeven_hold_secs",
    "use_xyz_fair_anchor",
    "pause_opens_while_positioned",
    "exit_on_halt_when_flat",
    "inventory_skew_mult",
    "unwind_start_spread_ratio",
    "unwind_end_spread_bps",
    "unwind_decay_secs",
    "unwind_step_bps",
    "open_reprice_deadband_ratio",
    "open_chase_refresh_ms",
    "unwind_refresh_ms",
    "vol_pause_cooldown_secs",
    "min_rate_limit_headroom",
}
_RISK_KEYS = {
    "allowed_dexes",
    "max_order_notional_usd",
    "max_coin_notional_usd",
    "max_gross_notional_usd",
    "max_daily_loss_usd",
    "max_total_loss_usd",
    "max_coin_stop_loss_usd",
    "target_leverage",
    "min_start_equity_usd",
    "emergency_ioc_slippage_bps",
    "min_order_notional_usd",
    "require_growth_mode",
}
_RUNTIME_KEYS = {
    "reconcile_interval_secs",
    "ctx_refresh_secs",
    "quote_stale_secs",
    "heartbeat_secs",
    "duration_secs",
}


class Hip3MmConfigError(ValueError):
    """Raised when a hip3_mm TOML configuration is missing, malformed, or unsafe."""


def coin_dex(coin: str) -> str:
    """Return the DEX prefix for a namespaced HIP-3 coin like 'io:ANTH' or 'xyz:KIOXIA'."""
    if ":" not in coin:
        return ""
    return coin.split(":", 1)[0].strip()


def _check_keys(tbl: Any, allowed: set[str], scope: str) -> dict[str, Any]:
    if not isinstance(tbl, dict):
        raise Hip3MmConfigError(f"{scope} must be a TOML table")
    unknown = set(tbl.keys()) - allowed
    if unknown:
        raise Hip3MmConfigError(f"Unknown keys in {scope}: {sorted(unknown)}")
    return tbl


def _req_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise Hip3MmConfigError(f"{name} must be a boolean, got {value!r}")
    return value


def _parse_hhmm(raw: object, name: str) -> dt_time:
    if not isinstance(raw, str) or len(raw.strip()) != 5 or raw.strip()[2] != ":":
        raise Hip3MmConfigError(f"{name} must be 'HH:MM', got {raw!r}")
    hh_s, mm_s = raw.strip().split(":", 1)
    try:
        hh, mm = int(hh_s), int(mm_s)
        return dt_time(hour=hh, minute=mm)
    except ValueError as exc:
        raise Hip3MmConfigError(f"Invalid {name} time {raw!r}: {exc}") from exc


def _resolve_repo_relative(config_path: Path, raw_rel: str) -> Path:
    p = Path(raw_rel)
    if p.is_absolute():
        return p
    cfg_dir = config_path.resolve().parent
    if raw_rel.startswith("../"):
        return (cfg_dir / p).resolve()
    base = cfg_dir.parent if cfg_dir.name == "config" else cfg_dir
    return (base / p).resolve()


@dataclass(frozen=True)
class CoinQuoteConfig:
    """Per-coin market-making parameters for an io:* perpetual."""

    coin: str
    xyz_twin: str
    base_order_notional_usd: Decimal
    max_coin_notional_usd: Decimal
    inventory_size_slope: Decimal
    grid_step_bps: Decimal
    min_grid_ticks: int
    min_half_spread_bps: Decimal
    ro_false_behind_bbo_ticks: int
    disable_during_us_rth: bool


@dataclass(frozen=True)
class BlackoutWindow:
    """Recurring US-Eastern schedule window requiring passive unwind then flat blackout."""

    name: str
    start_et: dt_time
    end_et: dt_time
    weekdays: tuple[int, ...]


@dataclass(frozen=True)
class Hip3MmPolicy:
    """Quoting, toxicity gating, volatility pause, and slow-bleed stop settings."""

    min_refresh_ms: int
    open_size_reprice_threshold: Decimal
    unwind_size_reprice_threshold: Decimal
    ro_true_improve_bbo: bool
    wind_down_mins: int
    xyz_jump_window_secs: Decimal
    xyz_jump_block_bps: Decimal
    xyz_freeze_secs: Decimal
    xyz_lead_block_bps: Decimal
    vol_pause_1m_bps: Decimal
    vol_emergency_5m_bps: Decimal
    max_hold_secs: int
    slow_bleed_stop_usd: Decimal
    coin_cooldown_secs: int
    maker_fee_bps: Decimal
    taker_fee_bps: Decimal
    unwind_min_profit_bps: Decimal = Decimal("0")
    unwind_profit_hold_secs: int = 0
    unwind_breakeven_hold_secs: int = 0
    use_xyz_fair_anchor: bool = False
    pause_opens_while_positioned: bool = False
    exit_on_halt_when_flat: bool = False
    inventory_skew_mult: Decimal = Decimal("0")
    unwind_start_spread_ratio: Decimal = Decimal("0")
    unwind_end_spread_bps: Decimal = Decimal("0")
    unwind_decay_secs: int = 0
    unwind_step_bps: Decimal = Decimal("1.5")
    open_reprice_deadband_ratio: Decimal = Decimal("0")
    open_chase_refresh_ms: int = 0
    unwind_refresh_ms: int = 0
    vol_pause_cooldown_secs: Decimal = Decimal("0")
    min_rate_limit_headroom: int = 0


@dataclass(frozen=True)
class Hip3MmRuntimeSettings:
    """Connection, polling, heartbeat, and session duration settings."""

    reconcile_interval_secs: int
    ctx_refresh_secs: int
    quote_stale_secs: Decimal
    heartbeat_secs: Decimal
    duration_secs: int


@dataclass(frozen=True)
class Hip3MmPlan:
    """Validated runtime plan compiled from TOML and hard safety rails."""

    schema_version: int
    mode: str
    environment: str
    state_path: Path
    log_dir: Path
    coins: tuple[CoinQuoteConfig, ...]
    blackout_windows: tuple[BlackoutWindow, ...]
    limits: ClampedMmLimits
    policy: Hip3MmPolicy
    runtime: Hip3MmRuntimeSettings

    def fingerprint(self) -> str:
        def _conv(obj: Any) -> Any:
            if isinstance(obj, dt_time):
                return obj.strftime("%H:%M")
            if isinstance(obj, (Decimal, Path)):
                return str(obj)
            if isinstance(obj, tuple):
                return [_conv(x) for x in obj]
            if isinstance(obj, dict):
                return {k: _conv(v) for k, v in obj.items()}
            if hasattr(obj, "__dataclass_fields__"):
                return {k: _conv(getattr(obj, k)) for k in obj.__dataclass_fields__}
            return obj

        canon = json.dumps(_conv(asdict(self)), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]


def load_hip3_mm_plan(config_path: Path) -> Hip3MmPlan:
    """Load, validate, and clamp a hip3_mm TOML plan strictly."""
    if not config_path.exists():
        raise Hip3MmConfigError(f"Config file not found: {config_path}")
    with config_path.open("rb") as f:
        raw = tomllib.load(f)
    _check_keys(raw, _TOP_KEYS, "root")

    schema_version = raw.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        raise Hip3MmConfigError(f"Unsupported schema_version: {schema_version!r}")

    mode = raw.get("mode")
    if mode not in SUPPORTED_MODES:
        raise Hip3MmConfigError(f"mode must be one of {sorted(SUPPORTED_MODES)}, got {mode!r}")

    env_name = raw.get("environment")
    if env_name != "mainnet":
        raise Hip3MmConfigError(f"environment must be 'mainnet', got {env_name!r}")

    state_raw = raw.get("state_path")
    log_raw = raw.get("log_dir")
    if not isinstance(state_raw, str) or not state_raw.strip():
        raise Hip3MmConfigError("state_path must be a non-empty string")
    if not isinstance(log_raw, str) or not log_raw.strip():
        raise Hip3MmConfigError("log_dir must be a non-empty string")

    pol = _check_keys(raw.get("policy"), _POLICY_KEYS, "policy")
    risk = _check_keys(raw.get("risk"), _RISK_KEYS, "risk")
    rt = _check_keys(raw.get("runtime"), _RUNTIME_KEYS, "runtime")

    try:
        min_refresh_raw = req_int(pol["min_refresh_ms"], "policy.min_refresh_ms", 1)
    except KeyError as exc:
        raise Hip3MmConfigError(f"Missing required policy key: {exc}") from exc

    try:
        limits = clamp_mm_limits(
            max_order_notional_usd=risk["max_order_notional_usd"],
            max_coin_notional_usd=risk["max_coin_notional_usd"],
            max_gross_notional_usd=risk["max_gross_notional_usd"],
            max_daily_loss_usd=risk["max_daily_loss_usd"],
            max_total_loss_usd=risk.get("max_total_loss_usd"),
            max_coin_stop_loss_usd=risk["max_coin_stop_loss_usd"],
            target_leverage=risk["target_leverage"],
            min_start_equity_usd=risk["min_start_equity_usd"],
            min_refresh_ms=min_refresh_raw,
            emergency_ioc_slippage_bps=risk["emergency_ioc_slippage_bps"],
            min_order_notional_usd=risk.get("min_order_notional_usd", HARD_MIN_ORDER_NOTIONAL_USD),
            require_growth_mode=risk.get("require_growth_mode", True),
            allowed_dexes=risk.get("allowed_dexes", ["io"]),
        )
    except KeyError as exc:
        raise Hip3MmConfigError(f"Missing required risk key: {exc}") from exc

    coins_raw = raw.get("coins")
    if not isinstance(coins_raw, list) or not coins_raw:
        raise Hip3MmConfigError("coins must be a non-empty array of tables [[coins]]")
    coins: list[CoinQuoteConfig] = []
    seen_coins: set[str] = set()
    for idx, item in enumerate(coins_raw):
        tbl = _check_keys(item, _COIN_KEYS, f"coins[{idx}]")
        coin = tbl.get("coin")
        if not isinstance(coin, str) or ":" not in coin.strip():
            raise Hip3MmConfigError(
                f"coins[{idx}].coin must be '<dex>:<symbol>' with dex in {list(limits.allowed_dexes)}, got {coin!r}"
            )
        coin = coin.strip()
        dex, sym = coin.split(":", 1)
        if dex not in limits.allowed_dexes or not sym or ":" in sym or sym != sym.strip():
            raise Hip3MmConfigError(
                f"coins[{idx}].coin must have dex in {list(limits.allowed_dexes)} and non-empty symbol, got {coin!r}"
            )
        if coin in seen_coins:
            raise Hip3MmConfigError(f"Duplicate coin in [[coins]]: {coin}")
        seen_coins.add(coin)

        twin_raw = tbl.get("xyz_twin", "")
        if not isinstance(twin_raw, str):
            raise Hip3MmConfigError(f"coins[{idx}].xyz_twin must be string")
        xyz_twin = twin_raw.strip()
        if dex == "xyz" and xyz_twin:
            raise Hip3MmConfigError(
                f"coins[{idx}].xyz_twin must be empty when coin is on 'xyz' dex, got {xyz_twin!r}"
            )
        if xyz_twin and (not xyz_twin.startswith("xyz:") or len(xyz_twin) <= 4):
            raise Hip3MmConfigError(f"coins[{idx}].xyz_twin must start with 'xyz:' or be empty, got {xyz_twin!r}")

        try:
            max_coin_raw = exact_decimal(tbl["max_coin_notional_usd"], f"{coin}.max_coin_notional_usd", positive=True)
            base_ntl_raw = exact_decimal(tbl["base_order_notional_usd"], f"{coin}.base_order_notional_usd", positive=True)
            slope = exact_decimal(tbl["inventory_size_slope"], f"{coin}.inventory_size_slope", nonnegative=True)
            grid_bps = exact_decimal(tbl["grid_step_bps"], f"{coin}.grid_step_bps", positive=True)
            min_ticks = req_int(tbl["min_grid_ticks"], f"{coin}.min_grid_ticks", 1)
            half_spr = exact_decimal(tbl["min_half_spread_bps"], f"{coin}.min_half_spread_bps", positive=True)
            behind_ticks = req_int(tbl.get("ro_false_behind_bbo_ticks", 1), f"{coin}.ro_false_behind_bbo_ticks", 0)
            disable_rth = _req_bool(tbl["disable_during_us_rth"], f"{coin}.disable_during_us_rth")
        except KeyError as exc:
            raise Hip3MmConfigError(f"Missing required key in {coin}: {exc}") from exc

        max_coin = min(max_coin_raw, limits.max_coin_notional_usd, limits.max_gross_notional_usd)
        base_ntl = min(base_ntl_raw, limits.max_order_notional_usd, max_coin)
        if base_ntl < limits.min_order_notional_usd:
            raise Hip3MmConfigError(
                f"{coin}.base_order_notional_usd ({base_ntl}) < min_order_notional_usd ({limits.min_order_notional_usd})"
            )

        coins.append(
            CoinQuoteConfig(
                coin=coin,
                xyz_twin=xyz_twin,
                base_order_notional_usd=base_ntl,
                max_coin_notional_usd=max_coin,
                inventory_size_slope=slope,
                grid_step_bps=grid_bps,
                min_grid_ticks=min_ticks,
                min_half_spread_bps=half_spr,
                ro_false_behind_bbo_ticks=behind_ticks,
                disable_during_us_rth=disable_rth,
            )
        )

    bw_raw = raw.get("blackout_windows", [])
    if not isinstance(bw_raw, list):
        raise Hip3MmConfigError("blackout_windows must be an array of tables")
    blackouts: list[BlackoutWindow] = []
    for idx, item in enumerate(bw_raw):
        tbl = _check_keys(item, _BLACKOUT_KEYS, f"blackout_windows[{idx}]")
        name = tbl.get("name")
        if not isinstance(name, str) or not name.strip():
            raise Hip3MmConfigError(f"blackout_windows[{idx}].name must be non-empty string")
        start_et = _parse_hhmm(tbl.get("start_et"), f"blackout_windows[{idx}].start_et")
        end_et = _parse_hhmm(tbl.get("end_et"), f"blackout_windows[{idx}].end_et")
        if end_et <= start_et:
            raise Hip3MmConfigError(
                f"blackout_windows[{idx}] end_et ({end_et}) must be > start_et ({start_et})"
            )
        wds_raw = tbl.get("weekdays")
        if not isinstance(wds_raw, list) or not wds_raw:
            raise Hip3MmConfigError(f"blackout_windows[{idx}].weekdays must be a non-empty list")
        wds: set[int] = set()
        for w in wds_raw:
            if type(w) is not int or w < 0 or w > 6:
                raise Hip3MmConfigError(f"blackout_windows[{idx}].weekdays entries must be int 0..6, got {w!r}")
            wds.add(w)
        blackouts.append(
            BlackoutWindow(
                name=name.strip(),
                start_et=start_et,
                end_et=end_et,
                weekdays=tuple(sorted(wds)),
            )
        )

    try:
        open_thr = exact_decimal(pol["open_size_reprice_threshold"], "policy.open_size_reprice_threshold", positive=True)
        unwind_thr = exact_decimal(pol["unwind_size_reprice_threshold"], "policy.unwind_size_reprice_threshold", positive=True)
        if open_thr > Decimal("1") or unwind_thr > Decimal("1"):
            raise Hip3MmConfigError("size reprice thresholds must be <= 1")
        ro_improve = _req_bool(pol["ro_true_improve_bbo"], "policy.ro_true_improve_bbo")
        wind_down_mins = req_int(pol["wind_down_mins"], "policy.wind_down_mins", 0)
        xyz_jump_win = exact_decimal(pol["xyz_jump_window_secs"], "policy.xyz_jump_window_secs", positive=True)
        xyz_jump_bps = exact_decimal(pol["xyz_jump_block_bps"], "policy.xyz_jump_block_bps", positive=True)
        xyz_freeze = exact_decimal(pol["xyz_freeze_secs"], "policy.xyz_freeze_secs", nonnegative=True)
        xyz_lead = exact_decimal(pol["xyz_lead_block_bps"], "policy.xyz_lead_block_bps", positive=True)
        vol_1m = exact_decimal(pol["vol_pause_1m_bps"], "policy.vol_pause_1m_bps", positive=True)
        vol_5m = exact_decimal(pol["vol_emergency_5m_bps"], "policy.vol_emergency_5m_bps", positive=True)
        if vol_5m < vol_1m:
            raise Hip3MmConfigError("policy.vol_emergency_5m_bps must be >= policy.vol_pause_1m_bps")
        max_hold = req_int(pol["max_hold_secs"], "policy.max_hold_secs", 1)
        slow_bleed = exact_decimal(pol["slow_bleed_stop_usd"], "policy.slow_bleed_stop_usd", positive=True)
        cooldown = req_int(pol["coin_cooldown_secs"], "policy.coin_cooldown_secs", 0)
        maker_fee = exact_decimal(pol["maker_fee_bps"], "policy.maker_fee_bps", nonnegative=True)
        taker_fee = exact_decimal(pol["taker_fee_bps"], "policy.taker_fee_bps", nonnegative=True)
        unwind_min_profit = exact_decimal(
            pol.get("unwind_min_profit_bps", "0"), "policy.unwind_min_profit_bps", nonnegative=True
        )
        unwind_profit_hold = req_int(
            pol.get("unwind_profit_hold_secs", 0), "policy.unwind_profit_hold_secs", 0
        )
        unwind_be_hold = req_int(
            pol.get("unwind_breakeven_hold_secs", unwind_profit_hold),
            "policy.unwind_breakeven_hold_secs",
            0,
        )
        if unwind_be_hold < unwind_profit_hold:
            raise Hip3MmConfigError(
                "policy.unwind_breakeven_hold_secs must be >= policy.unwind_profit_hold_secs"
            )
        use_xyz_anchor = _req_bool(
            pol.get("use_xyz_fair_anchor", False), "policy.use_xyz_fair_anchor"
        )
        pause_pos_opens = _req_bool(
            pol.get("pause_opens_while_positioned", False), "policy.pause_opens_while_positioned"
        )
        exit_on_halt = _req_bool(
            pol.get("exit_on_halt_when_flat", False), "policy.exit_on_halt_when_flat"
        )
        inv_skew_mult = exact_decimal(
            pol.get("inventory_skew_mult", "0"), "policy.inventory_skew_mult", nonnegative=True
        )
        unwind_start_ratio = exact_decimal(
            pol.get("unwind_start_spread_ratio", "0"),
            "policy.unwind_start_spread_ratio",
            nonnegative=True,
        )
        if unwind_start_ratio > Decimal("2"):
            raise Hip3MmConfigError("policy.unwind_start_spread_ratio must be <= 2")
        unwind_end_bps = exact_decimal(
            pol.get("unwind_end_spread_bps", "0"),
            "policy.unwind_end_spread_bps",
            nonnegative=True,
        )
        unwind_decay_s = req_int(
            pol.get("unwind_decay_secs", 0), "policy.unwind_decay_secs", 0
        )
        unwind_step = exact_decimal(
            pol.get("unwind_step_bps", "1.5"),
            "policy.unwind_step_bps",
            positive=(unwind_start_ratio > 0),
            nonnegative=True,
        )
        open_deadband = exact_decimal(
            pol.get("open_reprice_deadband_ratio", "0"),
            "policy.open_reprice_deadband_ratio",
            nonnegative=True,
        )
        if open_deadband >= Decimal("1"):
            raise Hip3MmConfigError("policy.open_reprice_deadband_ratio must be < 1")
        open_chase_ms = req_int(
            pol.get("open_chase_refresh_ms", 0), "policy.open_chase_refresh_ms", 0
        )
        unwind_ref_ms = req_int(
            pol.get("unwind_refresh_ms", 0), "policy.unwind_refresh_ms", 0
        )
        vol_cooldown_s = exact_decimal(
            pol.get("vol_pause_cooldown_secs", "0"),
            "policy.vol_pause_cooldown_secs",
            nonnegative=True,
        )
        min_rl_headroom = req_int(
            pol.get("min_rate_limit_headroom", 0), "policy.min_rate_limit_headroom", 0
        )
    except KeyError as exc:
        raise Hip3MmConfigError(f"Missing required policy key: {exc}") from exc

    policy_obj = Hip3MmPolicy(
        min_refresh_ms=limits.min_refresh_ms,
        open_size_reprice_threshold=open_thr,
        unwind_size_reprice_threshold=unwind_thr,
        ro_true_improve_bbo=ro_improve,
        wind_down_mins=wind_down_mins,
        xyz_jump_window_secs=xyz_jump_win,
        xyz_jump_block_bps=xyz_jump_bps,
        xyz_freeze_secs=xyz_freeze,
        xyz_lead_block_bps=xyz_lead,
        vol_pause_1m_bps=vol_1m,
        vol_emergency_5m_bps=vol_5m,
        max_hold_secs=max_hold,
        slow_bleed_stop_usd=slow_bleed,
        coin_cooldown_secs=cooldown,
        maker_fee_bps=maker_fee,
        taker_fee_bps=taker_fee,
        unwind_min_profit_bps=unwind_min_profit,
        unwind_profit_hold_secs=unwind_profit_hold,
        unwind_breakeven_hold_secs=unwind_be_hold,
        use_xyz_fair_anchor=use_xyz_anchor,
        pause_opens_while_positioned=pause_pos_opens,
        exit_on_halt_when_flat=exit_on_halt,
        inventory_skew_mult=inv_skew_mult,
        unwind_start_spread_ratio=unwind_start_ratio,
        unwind_end_spread_bps=unwind_end_bps,
        unwind_decay_secs=unwind_decay_s,
        unwind_step_bps=unwind_step,
        open_reprice_deadband_ratio=open_deadband,
        open_chase_refresh_ms=open_chase_ms,
        unwind_refresh_ms=unwind_ref_ms,
        vol_pause_cooldown_secs=vol_cooldown_s,
        min_rate_limit_headroom=min_rl_headroom,
    )

    try:
        rec_int = req_int(rt["reconcile_interval_secs"], "runtime.reconcile_interval_secs", 5)
        ctx_ref = req_int(rt["ctx_refresh_secs"], "runtime.ctx_refresh_secs", 2)
        dur = req_int(rt["duration_secs"], "runtime.duration_secs", 0)
        stale_secs = exact_decimal(rt["quote_stale_secs"], "runtime.quote_stale_secs", positive=True)
        hb = exact_decimal(rt["heartbeat_secs"], "runtime.heartbeat_secs", positive=True)
    except KeyError as exc:
        raise Hip3MmConfigError(f"Missing required runtime key: {exc}") from exc

    if hb < Decimal("5") or hb > Decimal("45"):
        raise Hip3MmConfigError(f"runtime.heartbeat_secs must be in [5, 45], got {hb}")

    runtime_obj = Hip3MmRuntimeSettings(
        reconcile_interval_secs=rec_int,
        ctx_refresh_secs=ctx_ref,
        quote_stale_secs=stale_secs,
        heartbeat_secs=hb,
        duration_secs=dur,
    )

    return Hip3MmPlan(
        schema_version=schema_version,
        mode=mode,
        environment=env_name,
        state_path=_resolve_repo_relative(config_path, state_raw),
        log_dir=_resolve_repo_relative(config_path, log_raw),
        coins=tuple(coins),
        blackout_windows=tuple(blackouts),
        limits=limits,
        policy=policy_obj,
        runtime=runtime_obj,
    )
