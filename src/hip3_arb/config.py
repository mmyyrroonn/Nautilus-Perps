"""Strict TOML configuration loader for cross-HIP3 arbitrage."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import tomllib
from typing import Any

from .limits import (
    ClampedLimits,
    HARD_BLACKLIST_COINS,
    HARD_BLACKLIST_PAIRS,
    HARD_MAX_THIN_SLIPPAGE_BPS,
    HARD_MAX_XYZ_SLIPPAGE_BPS,
    HARD_MIN_ENTRY_EDGE_BPS,
    LimitValidationError,
    clamp_limits,
    exact_decimal,
)

SUPPORTED_MODES = frozenset({"paper", "live"})

_TOP_KEYS = {"schema_version", "mode", "environment", "state_path", "log_dir", "universe", "policy", "risk", "runtime"}
_UNIVERSE_KEYS = {"para_pairs", "io_pairs", "pair_clip_overrides_usd"}
_POLICY_KEYS = {
    "min_entry_edge_bps",
    "offhours_entry_edge_bps",
    "weekend_entry_edge_bps",
    "io_min_entry_edge_bps",
    "bulk_entry_edge_bps",
    "bulk_lead_lag_edge_bps",
    "bulk_min_l1_mult",
    "bulk_min_locked_edge_bps",
    "bulk_unwind_cooldown_secs",
    "bulk_fallback_serial_secs",
    "lead_lag_boost_bps",
    "lead_lag_xyz_1s_bps",
    "adverse_xyz_1s_block_bps",
    "close_cost_bps",
    "high_edge_entry_bps",
    "high_edge_close_cost_bps",
    "min_hold_secs",
    "fast_profit_exit_bps",
    "alo_exit_enabled",
    "maker_fee_bps_per_leg",
    "alo_exit_edge_bps",
    "alo_late_exit_edge_bps",
    "alo_decay_hold_mins",
    "alo_max_touch_lag_bps",
    "alo_safety_buffer_bps",
    "alo_reprice_threshold_bps",
    "alo_min_reprice_ms",
    "alo_pullback_cooldown_ms",
    "alo_max_places_per_cycle",
    "min_rate_limit_headroom",
    "max_oracle_divergence_bps",
    "min_net_funding_bps_h",
    "neg_funding_exit_hold_h",
    "neg_funding_exit_persist_h",
    "neg_funding_exit_close_cost_bps",
    "max_hold_hours",
    "max_hold_exit_close_cost_bps",
    "thin_ioc_slippage_bps",
    "xyz_ioc_slippage_bps",
    "serial_thin_entry_slippage_bps",
    "serial_thin_exit_slippage_bps",
    "serial_xyz_hedge_slippage_bps",
    "recover_min_edge_bps",
    "max_l1_fraction",
    "pair_cooldown_secs",
    "taker_fee_bps_per_leg",
}
_RISK_KEYS = {
    "clip_notional_usd",
    "max_pair_notional_usd",
    "max_gross_notional_usd",
    "max_concurrent_pairs",
    "max_unhedged_usd",
    "max_daily_loss_usd",
    "rolling_loss_window_mins",
    "max_rolling_loss_usd",
    "max_consecutive_unhedged",
    "target_isolated_leverage",
    "min_start_usdc",
}
_RUNTIME_KEYS = {
    "reconcile_interval_secs",
    "ctx_refresh_secs",
    "quote_stale_secs",
    "heartbeat_secs",
    "duration_secs",
}


class Hip3ArbConfigError(ValueError):
    """Raised when configuration TOML is invalid or unsafe."""


def _check_keys(tbl: Any, allowed: set[str], scope: str) -> dict[str, Any]:
    if not isinstance(tbl, dict):
        raise Hip3ArbConfigError(f"{scope} must be a TOML table")
    unknown = set(tbl.keys()) - allowed
    if unknown:
        raise Hip3ArbConfigError(f"Unknown keys in {scope}: {sorted(unknown)}")
    return tbl


def _resolve_repo_relative(config_path: Path, raw_rel: str) -> Path:
    p = Path(raw_rel)
    if p.is_absolute():
        return p
    cfg_dir = config_path.resolve().parent
    if raw_rel.startswith("../"):
        return (cfg_dir / p).resolve()
    base = cfg_dir.parent if cfg_dir.name == "config" else cfg_dir
    return (base / p).resolve()


def _parse_pair_list(raw: Any, group: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise Hip3ArbConfigError(f"universe.{group}_pairs must be a list")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise Hip3ArbConfigError(f"Invalid pair entry in {group}_pairs: {item!r}")
        name = item.strip().upper()
        if name in HARD_BLACKLIST_PAIRS:
            raise LimitValidationError(f"Blacklisted pair cannot be configured: {name}")
        thin_coin = ("para:ANTH" if name == "ANTH_SHARE" else f"{group}:{name}")
        if thin_coin in HARD_BLACKLIST_COINS:
            raise LimitValidationError(f"Blacklisted coin cannot be configured: {thin_coin}")
        if name not in out:
            out.append(name)
    return tuple(out)


@dataclass(frozen=True)
class Hip3ArbPolicy:
    offhours_entry_edge_bps: Decimal
    weekend_entry_edge_bps: Decimal
    io_min_entry_edge_bps: Decimal
    bulk_entry_edge_bps: Decimal
    bulk_lead_lag_edge_bps: Decimal
    bulk_min_l1_mult: Decimal
    bulk_min_locked_edge_bps: Decimal
    bulk_unwind_cooldown_secs: int
    bulk_fallback_serial_secs: int
    lead_lag_boost_bps: Decimal
    lead_lag_xyz_1s_bps: Decimal
    adverse_xyz_1s_block_bps: Decimal
    close_cost_bps: Decimal
    high_edge_entry_bps: Decimal
    high_edge_close_cost_bps: Decimal
    min_hold_secs: int
    fast_profit_exit_bps: Decimal
    alo_exit_enabled: bool
    maker_fee_bps_per_leg: Decimal
    alo_exit_edge_bps: Decimal
    alo_late_exit_edge_bps: Decimal
    alo_decay_hold_mins: int
    alo_max_touch_lag_bps: Decimal
    alo_safety_buffer_bps: Decimal
    alo_reprice_threshold_bps: Decimal
    alo_min_reprice_ms: int
    rolling_loss_window_mins: int
    neg_funding_exit_hold_h: Decimal
    neg_funding_exit_persist_h: Decimal
    neg_funding_exit_close_cost_bps: Decimal
    max_hold_exit_close_cost_bps: Decimal
    serial_thin_entry_slippage_bps: Decimal
    serial_thin_exit_slippage_bps: Decimal
    serial_xyz_hedge_slippage_bps: Decimal
    recover_min_edge_bps: Decimal
    max_l1_fraction: Decimal
    pair_cooldown_secs: int
    taker_fee_bps_per_leg: Decimal
    alo_pullback_cooldown_ms: int = 0
    alo_max_places_per_cycle: int = 0
    min_rate_limit_headroom: int = 0


@dataclass(frozen=True)
class Hip3ArbRuntimeSettings:
    reconcile_interval_secs: int
    ctx_refresh_secs: int
    quote_stale_secs: Decimal
    heartbeat_secs: Decimal
    duration_secs: int


@dataclass(frozen=True)
class Hip3ArbPlan:
    schema_version: int
    mode: str
    environment: str
    state_path: Path
    log_dir: Path
    para_pairs: tuple[str, ...]
    io_pairs: tuple[str, ...]
    pair_clip_overrides_usd: tuple[tuple[str, Decimal], ...]
    limits: ClampedLimits
    policy: Hip3ArbPolicy
    runtime: Hip3ArbRuntimeSettings

    def clip_for_pair(self, pair: str) -> Decimal:
        ov = dict(self.pair_clip_overrides_usd)
        if pair in ov:
            return min(ov[pair], self.limits.clip_notional_usd)
        return self.limits.clip_notional_usd

    def fingerprint(self) -> str:
        def _conv(obj: Any) -> Any:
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


def load_hip3_arb_plan(config_path: Path) -> Hip3ArbPlan:
    if not config_path.exists():
        raise Hip3ArbConfigError(f"Config file not found: {config_path}")
    with config_path.open("rb") as f:
        raw = tomllib.load(f)
    _check_keys(raw, _TOP_KEYS, "root")

    schema_version = raw.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        raise Hip3ArbConfigError(f"Unsupported schema_version: {schema_version!r}")

    mode = raw.get("mode")
    if mode not in SUPPORTED_MODES:
        raise Hip3ArbConfigError(f"mode must be one of {sorted(SUPPORTED_MODES)}, got {mode!r}")

    env_name = raw.get("environment")
    if env_name != "mainnet":
        raise Hip3ArbConfigError(f"environment must be 'mainnet', got {env_name!r}")

    state_raw = raw.get("state_path")
    log_raw = raw.get("log_dir")
    if not isinstance(state_raw, str) or not state_raw.strip():
        raise Hip3ArbConfigError("state_path must be a non-empty string")
    if not isinstance(log_raw, str) or not log_raw.strip():
        raise Hip3ArbConfigError("log_dir must be a non-empty string")

    uni = _check_keys(raw.get("universe"), _UNIVERSE_KEYS, "universe")
    pol = _check_keys(raw.get("policy"), _POLICY_KEYS, "policy")
    risk = _check_keys(raw.get("risk"), _RISK_KEYS, "risk")
    rt = _check_keys(raw.get("runtime"), _RUNTIME_KEYS, "runtime")

    para_pairs = _parse_pair_list(uni.get("para_pairs", []), "para")
    io_pairs = _parse_pair_list(uni.get("io_pairs", []), "io")
    if not para_pairs and not io_pairs:
        raise Hip3ArbConfigError("At least one pair must be enabled in universe")
    overlap = set(para_pairs) & set(io_pairs)
    if overlap:
        raise Hip3ArbConfigError(f"Duplicate pair across para_pairs and io_pairs: {sorted(overlap)}")
    all_pairs = set(para_pairs) | set(io_pairs)

    try:
        limits = clamp_limits(
            clip_notional_usd=risk["clip_notional_usd"],
            max_pair_notional_usd=risk["max_pair_notional_usd"],
            max_gross_notional_usd=risk["max_gross_notional_usd"],
            max_concurrent_pairs=risk["max_concurrent_pairs"],
            max_unhedged_usd=risk["max_unhedged_usd"],
            max_daily_loss_usd=risk["max_daily_loss_usd"],
            max_rolling_loss_usd=risk.get("max_rolling_loss_usd"),
            max_consecutive_unhedged=risk["max_consecutive_unhedged"],
            min_entry_edge_bps=pol["min_entry_edge_bps"],
            max_oracle_divergence_bps=pol["max_oracle_divergence_bps"],
            min_net_funding_bps_h=pol["min_net_funding_bps_h"],
            thin_ioc_slippage_bps=pol["thin_ioc_slippage_bps"],
            xyz_ioc_slippage_bps=pol["xyz_ioc_slippage_bps"],
            max_hold_hours=pol["max_hold_hours"],
            target_isolated_leverage=risk["target_isolated_leverage"],
            min_start_usdc=risk["min_start_usdc"],
        )
    except KeyError as exc:
        raise Hip3ArbConfigError(f"Missing required limit/policy key: {exc}") from exc

    ov_raw = uni.get("pair_clip_overrides_usd", {})
    if not isinstance(ov_raw, dict):
        raise Hip3ArbConfigError("universe.pair_clip_overrides_usd must be a TOML table")
    overrides: list[tuple[str, Decimal]] = []
    for k, v in sorted(ov_raw.items()):
        pk = k.strip().upper()
        if pk in HARD_BLACKLIST_PAIRS:
            raise LimitValidationError(f"Blacklisted pair in pair_clip_overrides_usd: {pk}")
        if pk not in all_pairs:
            raise Hip3ArbConfigError(f"pair_clip_overrides_usd references unconfigured pair: {pk}")
        clamped_ov = min(exact_decimal(v, f"pair_clip_overrides_usd.{pk}", positive=True), limits.clip_notional_usd)
        overrides.append((pk, clamped_ov))

    try:
        max_l1_fraction = exact_decimal(pol["max_l1_fraction"], "policy.max_l1_fraction", positive=True)
        if max_l1_fraction > Decimal("1"):
            raise Hip3ArbConfigError(f"policy.max_l1_fraction must be <= 1, got {max_l1_fraction}")

        cooldown = pol["pair_cooldown_secs"]
        if type(cooldown) is not int or cooldown < 0:
            raise Hip3ArbConfigError(f"policy.pair_cooldown_secs must be non-negative int, got {cooldown!r}")

        min_hold_secs = pol.get("min_hold_secs", 0)
        if type(min_hold_secs) is not int or min_hold_secs < 0:
            raise Hip3ArbConfigError(f"policy.min_hold_secs must be non-negative int, got {min_hold_secs!r}")

        rolling_loss_window_mins = risk.get("rolling_loss_window_mins", 0)
        if type(rolling_loss_window_mins) is not int or rolling_loss_window_mins < 0:
            raise Hip3ArbConfigError(
                f"risk.rolling_loss_window_mins must be non-negative int, got {rolling_loss_window_mins!r}"
            )
        if rolling_loss_window_mins > 0 and risk.get("max_rolling_loss_usd") is None:
            raise Hip3ArbConfigError(
                "risk.max_rolling_loss_usd is required when risk.rolling_loss_window_mins > 0"
            )

        close_cost_bps = exact_decimal(pol["close_cost_bps"], "policy.close_cost_bps", nonnegative=True)

        bulk_entry_edge_bps = max(
            exact_decimal(
                pol.get("bulk_entry_edge_bps", pol["min_entry_edge_bps"]),
                "policy.bulk_entry_edge_bps",
                positive=True,
            ),
            HARD_MIN_ENTRY_EDGE_BPS,
        )
        bulk_lead_lag_edge_bps = max(
            exact_decimal(
                pol.get("bulk_lead_lag_edge_bps", bulk_entry_edge_bps),
                "policy.bulk_lead_lag_edge_bps",
                positive=True,
            ),
            HARD_MIN_ENTRY_EDGE_BPS,
        )
        bulk_min_l1_mult = exact_decimal(
            pol.get("bulk_min_l1_mult", "2.0"),
            "policy.bulk_min_l1_mult",
            positive=True,
        )
        if bulk_min_l1_mult < Decimal("1.0"):
            raise Hip3ArbConfigError(f"policy.bulk_min_l1_mult must be >= 1.0, got {bulk_min_l1_mult}")
        bulk_min_locked_edge_bps = exact_decimal(
            pol.get("bulk_min_locked_edge_bps", "8.0"),
            "policy.bulk_min_locked_edge_bps",
            nonnegative=True,
        )
        bulk_unwind_cooldown_secs = pol.get("bulk_unwind_cooldown_secs", 60)
        if type(bulk_unwind_cooldown_secs) is not int or bulk_unwind_cooldown_secs < 0:
            raise Hip3ArbConfigError(
                f"policy.bulk_unwind_cooldown_secs must be non-negative int, got {bulk_unwind_cooldown_secs!r}"
            )
        bulk_fallback_serial_secs = pol.get("bulk_fallback_serial_secs", 600)
        if type(bulk_fallback_serial_secs) is not int or bulk_fallback_serial_secs < 0:
            raise Hip3ArbConfigError(
                f"policy.bulk_fallback_serial_secs must be non-negative int, got {bulk_fallback_serial_secs!r}"
            )

        alo_exit_enabled = pol.get("alo_exit_enabled", True)
        if type(alo_exit_enabled) is not bool:
            raise Hip3ArbConfigError(f"policy.alo_exit_enabled must be bool, got {alo_exit_enabled!r}")
        maker_fee_bps_per_leg = exact_decimal(
            pol.get("maker_fee_bps_per_leg", "0.30"),
            "policy.maker_fee_bps_per_leg",
            nonnegative=True,
        )
        alo_exit_edge_bps = exact_decimal(pol.get("alo_exit_edge_bps", "1.5"), "policy.alo_exit_edge_bps")
        alo_late_exit_edge_bps = exact_decimal(
            pol.get("alo_late_exit_edge_bps", "-0.5"),
            "policy.alo_late_exit_edge_bps",
        )
        alo_decay_hold_mins = pol.get("alo_decay_hold_mins", 30)
        if type(alo_decay_hold_mins) is not int or alo_decay_hold_mins < 0:
            raise Hip3ArbConfigError(
                f"policy.alo_decay_hold_mins must be non-negative int, got {alo_decay_hold_mins!r}"
            )
        alo_max_touch_lag_bps = exact_decimal(
            pol.get("alo_max_touch_lag_bps", "8.0"),
            "policy.alo_max_touch_lag_bps",
            positive=True,
        )
        alo_safety_buffer_bps = exact_decimal(
            pol.get("alo_safety_buffer_bps", "1.5"),
            "policy.alo_safety_buffer_bps",
            nonnegative=True,
        )
        if alo_safety_buffer_bps > Decimal("10.0"):
            raise Hip3ArbConfigError(
                f"policy.alo_safety_buffer_bps must be <= 10.0, got {alo_safety_buffer_bps}"
            )
        alo_reprice_threshold_bps = exact_decimal(
            pol.get("alo_reprice_threshold_bps", "3.0"),
            "policy.alo_reprice_threshold_bps",
            positive=True,
        )
        alo_min_reprice_ms = pol.get("alo_min_reprice_ms", 3000)
        if type(alo_min_reprice_ms) is not int or alo_min_reprice_ms < 0:
            raise Hip3ArbConfigError(
                f"policy.alo_min_reprice_ms must be non-negative int, got {alo_min_reprice_ms!r}"
            )
        alo_pullback_cooldown_ms = pol.get("alo_pullback_cooldown_ms", 0)
        if type(alo_pullback_cooldown_ms) is not int or alo_pullback_cooldown_ms < 0:
            raise Hip3ArbConfigError(
                f"policy.alo_pullback_cooldown_ms must be non-negative int, got {alo_pullback_cooldown_ms!r}"
            )
        alo_max_places_per_cycle = pol.get("alo_max_places_per_cycle", 0)
        if type(alo_max_places_per_cycle) is not int or alo_max_places_per_cycle < 0:
            raise Hip3ArbConfigError(
                f"policy.alo_max_places_per_cycle must be non-negative int, got {alo_max_places_per_cycle!r}"
            )
        min_rate_limit_headroom = pol.get("min_rate_limit_headroom", 0)
        if type(min_rate_limit_headroom) is not int or min_rate_limit_headroom < 0:
            raise Hip3ArbConfigError(
                f"policy.min_rate_limit_headroom must be non-negative int, got {min_rate_limit_headroom!r}"
            )

        policy_obj = Hip3ArbPolicy(
            offhours_entry_edge_bps=max(
                exact_decimal(pol["offhours_entry_edge_bps"], "policy.offhours_entry_edge_bps", positive=True),
                HARD_MIN_ENTRY_EDGE_BPS,
            ),
            weekend_entry_edge_bps=max(
                exact_decimal(pol["weekend_entry_edge_bps"], "policy.weekend_entry_edge_bps", positive=True),
                HARD_MIN_ENTRY_EDGE_BPS,
            ),
            io_min_entry_edge_bps=max(
                exact_decimal(pol["io_min_entry_edge_bps"], "policy.io_min_entry_edge_bps", positive=True),
                HARD_MIN_ENTRY_EDGE_BPS,
            ),
            bulk_entry_edge_bps=bulk_entry_edge_bps,
            bulk_lead_lag_edge_bps=bulk_lead_lag_edge_bps,
            bulk_min_l1_mult=bulk_min_l1_mult,
            bulk_min_locked_edge_bps=bulk_min_locked_edge_bps,
            bulk_unwind_cooldown_secs=bulk_unwind_cooldown_secs,
            bulk_fallback_serial_secs=bulk_fallback_serial_secs,
            lead_lag_boost_bps=exact_decimal(pol["lead_lag_boost_bps"], "policy.lead_lag_boost_bps", nonnegative=True),
            lead_lag_xyz_1s_bps=exact_decimal(pol["lead_lag_xyz_1s_bps"], "policy.lead_lag_xyz_1s_bps", positive=True),
            adverse_xyz_1s_block_bps=exact_decimal(
                pol.get("adverse_xyz_1s_block_bps", "4.0"),
                "policy.adverse_xyz_1s_block_bps",
                positive=True,
            ),
            close_cost_bps=close_cost_bps,
            high_edge_entry_bps=exact_decimal(
                pol.get("high_edge_entry_bps", "9999.0"),
                "policy.high_edge_entry_bps",
                positive=True,
            ),
            high_edge_close_cost_bps=exact_decimal(
                pol.get("high_edge_close_cost_bps", close_cost_bps),
                "policy.high_edge_close_cost_bps",
                nonnegative=True,
            ),
            min_hold_secs=min_hold_secs,
            fast_profit_exit_bps=exact_decimal(
                pol.get("fast_profit_exit_bps", "2.0"),
                "policy.fast_profit_exit_bps",
                nonnegative=True,
            ),
            alo_exit_enabled=alo_exit_enabled,
            maker_fee_bps_per_leg=maker_fee_bps_per_leg,
            alo_exit_edge_bps=alo_exit_edge_bps,
            alo_late_exit_edge_bps=alo_late_exit_edge_bps,
            alo_decay_hold_mins=alo_decay_hold_mins,
            alo_max_touch_lag_bps=alo_max_touch_lag_bps,
            alo_safety_buffer_bps=alo_safety_buffer_bps,
            alo_reprice_threshold_bps=alo_reprice_threshold_bps,
            alo_min_reprice_ms=alo_min_reprice_ms,
            rolling_loss_window_mins=rolling_loss_window_mins,
            neg_funding_exit_hold_h=exact_decimal(
                pol["neg_funding_exit_hold_h"], "policy.neg_funding_exit_hold_h", positive=True
            ),
            neg_funding_exit_persist_h=exact_decimal(
                pol["neg_funding_exit_persist_h"], "policy.neg_funding_exit_persist_h", positive=True
            ),
            neg_funding_exit_close_cost_bps=exact_decimal(
                pol["neg_funding_exit_close_cost_bps"], "policy.neg_funding_exit_close_cost_bps", nonnegative=True
            ),
            max_hold_exit_close_cost_bps=exact_decimal(
                pol["max_hold_exit_close_cost_bps"], "policy.max_hold_exit_close_cost_bps", nonnegative=True
            ),
            serial_thin_entry_slippage_bps=min(
                exact_decimal(
                    pol.get("serial_thin_entry_slippage_bps", limits.thin_ioc_slippage_bps),
                    "policy.serial_thin_entry_slippage_bps",
                    positive=True,
                ),
                HARD_MAX_THIN_SLIPPAGE_BPS,
            ),
            serial_thin_exit_slippage_bps=min(
                exact_decimal(
                    pol.get("serial_thin_exit_slippage_bps", limits.thin_ioc_slippage_bps),
                    "policy.serial_thin_exit_slippage_bps",
                    positive=True,
                ),
                HARD_MAX_THIN_SLIPPAGE_BPS,
            ),
            serial_xyz_hedge_slippage_bps=min(
                exact_decimal(
                    pol.get("serial_xyz_hedge_slippage_bps", limits.xyz_ioc_slippage_bps),
                    "policy.serial_xyz_hedge_slippage_bps",
                    positive=True,
                ),
                HARD_MAX_XYZ_SLIPPAGE_BPS,
            ),
            recover_min_edge_bps=exact_decimal(pol["recover_min_edge_bps"], "policy.recover_min_edge_bps"),
            max_l1_fraction=max_l1_fraction,
            pair_cooldown_secs=cooldown,
            taker_fee_bps_per_leg=exact_decimal(
                pol["taker_fee_bps_per_leg"], "policy.taker_fee_bps_per_leg", nonnegative=True
            ),
            alo_pullback_cooldown_ms=alo_pullback_cooldown_ms,
            alo_max_places_per_cycle=alo_max_places_per_cycle,
            min_rate_limit_headroom=min_rate_limit_headroom,
        )

        rec_int = rt["reconcile_interval_secs"]
        ctx_ref = rt["ctx_refresh_secs"]
        dur = rt["duration_secs"]
        if type(rec_int) is not int or rec_int < 5:
            raise Hip3ArbConfigError("runtime.reconcile_interval_secs must be int >= 5")
        if type(ctx_ref) is not int or ctx_ref < 2:
            raise Hip3ArbConfigError("runtime.ctx_refresh_secs must be int >= 2")
        if type(dur) is not int or dur < 0:
            raise Hip3ArbConfigError("runtime.duration_secs must be int >= 0")

        hb = exact_decimal(rt["heartbeat_secs"], "runtime.heartbeat_secs", positive=True)
        if hb < Decimal("5") or hb > Decimal("45"):
            raise Hip3ArbConfigError(f"runtime.heartbeat_secs must be in [5, 45], got {hb}")

        runtime_obj = Hip3ArbRuntimeSettings(
            reconcile_interval_secs=rec_int,
            ctx_refresh_secs=ctx_ref,
            quote_stale_secs=exact_decimal(rt["quote_stale_secs"], "runtime.quote_stale_secs", positive=True),
            heartbeat_secs=hb,
            duration_secs=dur,
        )
    except KeyError as exc:
        raise Hip3ArbConfigError(f"Missing required config key: {exc}") from exc

    return Hip3ArbPlan(
        schema_version=schema_version,
        mode=mode,
        environment=env_name,
        state_path=_resolve_repo_relative(config_path, state_raw),
        log_dir=_resolve_repo_relative(config_path, log_raw),
        para_pairs=para_pairs,
        io_pairs=io_pairs,
        pair_clip_overrides_usd=tuple(overrides),
        limits=limits,
        policy=policy_obj,
        runtime=runtime_obj,
    )
