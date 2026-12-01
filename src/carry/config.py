"""Strict TOML configuration loader and immutable policy objects for Route A Carry."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import tomllib
from typing import Mapping, Sequence

from .limits import LimitValidationError, clamp_limits, exact_decimal

SUPPORTED_VENUES = frozenset({"HL", "LIGHTER", "OKX", "BYBIT", "BITGET", "BINANCE", "GATE"})
DEX_VENUES = frozenset({"HL", "LIGHTER"})
CEX_VENUES = frozenset({"OKX", "BYBIT", "BITGET", "BINANCE", "GATE"})
PAPER_ONLY_VENUES = frozenset({"BINANCE", "GATE"})
ROUTE_SCOPES = frozenset({"ALL", "ALL_4V", "DEX_CEX_ONLY", "DEX_ONLY", "CEX_ONLY"})
ASSET_CLASSES = frozenset({"CRYPTO", "RWA"})
MODES = frozenset({"paper", "readonly", "live"})

_EXTRA_DEFAULT_MAKER_FEE_BPS: dict[str, Decimal] = {
    "BITGET": Decimal("2.0"),
    "BINANCE": Decimal("2.0"),
    "GATE": Decimal("2.0"),
}
_EXTRA_DEFAULT_TAKER_FEE_BPS: dict[str, Decimal] = {
    "BITGET": Decimal("6.0"),
    "BINANCE": Decimal("5.0"),
    "GATE": Decimal("5.0"),
}


class CarryConfigError(ValueError):
    """Raised on malformed, incomplete, or unknown Carry config values."""


def validate_mode_venues(venues: Sequence[str], mode: str) -> None:
    """Reject paper-only venues when running in readonly or live mode."""
    if mode in ("live", "readonly"):
        unsupported = sorted(set(venues) & PAPER_ONLY_VENUES)
        if unsupported:
            raise CarryConfigError(
                f"venue(s) {', '.join(unsupported)} are supported in paper mode only "
                f"(private execution/account reader not implemented for mode={mode!r})"
            )


def _check_keys(mapping: dict, allowed: set[str], scope: str) -> None:
    if not isinstance(mapping, dict):
        raise CarryConfigError(f"{scope} must be a TOML table")
    unknown = set(mapping.keys()) - allowed
    if unknown:
        raise CarryConfigError(f"unknown keys in {scope}: {sorted(unknown)}")


def _int_val(val: object, name: str, lo: int, hi: int) -> int:
    if type(val) is not int or not (lo <= val <= hi):
        raise CarryConfigError(f"{name} must be int in [{lo}, {hi}], got {val!r}")
    return val


def _bool_val(val: object, name: str) -> bool:
    if type(val) is not bool:
        raise CarryConfigError(f"{name} must be boolean, got {val!r}")
    return val


@dataclass(frozen=True)
class CarryPolicy:
    route_scope: str = "ALL_4V"
    asset_classes: tuple[str, ...] = ("CRYPTO", "RWA")
    entry_carry_bps_h: Decimal = Decimal("0.75")
    exit_carry_8h_bps_h: Decimal = Decimal("0.25")
    min_hold_h: int = 6
    min_entry_basis_bps: Decimal = Decimal("10")
    min_exec_basis_bps: Decimal = Decimal("10")
    taker_fast_entry_basis_bps: Decimal = Decimal("20")
    max_entry_basis_bps: Decimal = Decimal("60")
    min_24h_vol_usd: Decimal = Decimal("500000")
    min_oi_usd: Decimal = Decimal("0")
    max_leg_spread_bps: Decimal = Decimal("25")
    max_price_ratio_deviation: Decimal = Decimal("0.05")
    max_1h_split_divergence: Decimal = Decimal("0.15")
    cex_entry_blackout_before_settle_mins: int = 30
    cex_exit_defer_before_settle_mins: int = 20
    cex_exit_defer_dual_leg_net: bool = False
    basis_harvest_min_net_bps: Decimal = Decimal("0")
    basis_harvest_horizon_h: Decimal = Decimal("0")
    basis_harvest_confirm_secs: int = 0
    basis_harvest_bounce_cooldown_secs: int = 0
    basis_harvest_reentry_cooldown_mins: int = 0
    entry_min_edge_cost_ratio: Decimal = Decimal("0")
    min_predicted_carry_bps_h: Decimal = Decimal("0")
    prefer_predicted_funding_rate: bool = False
    min_live_carry_bps_h: Decimal = Decimal("0")
    max_abs_leg_funding_bps_h: Decimal = Decimal("0")
    max_entry_price_range_pct: Decimal = Decimal("0")
    price_range_window_mins: int = 0
    dex_default_spread_bps: Decimal = Decimal("0")
    maker_fee_bps_by_venue: tuple[tuple[str, Decimal], ...] = (
        ("BYBIT", Decimal("2.0")),
        ("HL", Decimal("1.5")),
        ("LIGHTER", Decimal("0.0")),
        ("OKX", Decimal("2.0")),
    )
    taker_fee_bps_by_venue: tuple[tuple[str, Decimal], ...] = (
        ("BYBIT", Decimal("5.5")),
        ("HL", Decimal("4.5")),
        ("LIGHTER", Decimal("0.0")),
        ("OKX", Decimal("5.0")),
    )

    def fee_pair_raw_rt_bps(self, v_long: str, v_short: str) -> Decimal:
        """Return round-trip maker+taker fee cost in bps excluding static slippage reserve."""
        mk = {**_EXTRA_DEFAULT_MAKER_FEE_BPS, **dict(self.maker_fee_bps_by_venue)}
        tk = {**_EXTRA_DEFAULT_TAKER_FEE_BPS, **dict(self.taker_fee_bps_by_venue)}
        is_l_dex = v_long in DEX_VENUES
        is_s_dex = v_short in DEX_VENUES
        if is_l_dex != is_s_dex:
            dv = v_long if is_l_dex else v_short
            cv = v_short if is_l_dex else v_long
            one_way = mk[dv] + tk[cv]
        else:
            one_way = min(mk[v_long] + tk[v_short], mk[v_short] + tk[v_long])
        return Decimal("2") * one_way

    def fee_pair_rt_bps(self, v_long: str, v_short: str) -> Decimal:
        is_l_dex = v_long in DEX_VENUES
        is_s_dex = v_short in DEX_VENUES
        if is_l_dex and is_s_dex:
            reserve = Decimal("12")
        elif is_l_dex or is_s_dex:
            reserve = Decimal("8")
        else:
            reserve = Decimal("4")
        return self.fee_pair_raw_rt_bps(v_long, v_short) + reserve


@dataclass(frozen=True)
class CarryRiskPolicy:
    max_slots: int = 6
    leg_notional_usd: Decimal = Decimal("100")
    slice_usd: Decimal = Decimal("50")
    max_venue_notional_usd: Decimal = Decimal("400")
    max_gross_notional_usd: Decimal = Decimal("1200")
    basis_stop_bps: Decimal = Decimal("200")
    basis_persist_mins: int = 30
    basis_stop_via_closing: bool = False
    margin_guard_pct: Decimal = Decimal("25")
    soft_margin_guard_pct: Decimal = Decimal("0")
    carry_inversion_stop_bps_h: Decimal = Decimal("0")
    carry_inversion_persist_mins: int = 0
    max_unhedged_usd: Decimal = Decimal("60")
    max_unhedged_secs: int = 10
    max_daily_loss_usd: Decimal = Decimal("40")
    max_consecutive_unhedged: int = 3
    stop_loss_cooldown_hours: int = 24
    margin_guard_cooldown_hours: int | None = None
    max_qty_mismatch_pct: Decimal = Decimal("2.0")
    reconcile_tolerance_pct: Decimal = Decimal("2.0")


@dataclass(frozen=True)
class CarryRuntimePolicy:
    slow_poll_secs: int = 60
    fast_risk_poll_secs: int = 1
    basis_sample_secs: int = 10
    quote_stale_secs: int = 15
    watch_top_k: int = 15
    unsubscribe_hysteresis_secs: int = 600
    maker_requote_secs: int = 15
    maker_max_attempts: int = 4
    hedge_ioc_slippage_bps: Decimal = Decimal("15")
    update_instruments_interval_mins: int = 60
    duration_secs: int = 0
    record_dir: Path | None = None
    bbo_record_interval_secs: int = 1
    watch_fill_min_carry_bps_h: Decimal = Decimal("0.35")
    max_close_cross_spread_bps: Decimal = Decimal("0")
    close_vacuum_defer_max_secs: int = 0
    equity_poll_secs: int = 300
    funding_reconcile_poll_secs: int = 300
    funding_reconcile_abs_threshold_usd: Decimal = Decimal("0.05")
    funding_reconcile_rel_threshold_pct: Decimal = Decimal("15.0")
    regular_close_maker_requote_secs: int = 0
    regular_close_maker_max_attempts: int = 0
    maker_price_improve_ticks: int = 0
    basis_harvest_maker_timeout_revert: bool = False
    maker_requote_preserve_queue: bool = False


def ledger_domain_for_mode(mode: str) -> str:
    """Map runtime mode to an isolated ledger domain ('paper' vs 'live')."""
    if mode == "paper":
        return "paper"
    if mode in ("live", "readonly"):
        return "live"
    raise ValueError(f"unsupported mode: {mode!r}")


@dataclass(frozen=True)
class CarryPlan:
    schema_version: int
    mode: str
    environment: str
    state_path: Path
    venues: tuple[str, ...]
    excluded_symbols: tuple[str, ...]
    policy: CarryPolicy
    risk: CarryRiskPolicy
    runtime: CarryRuntimePolicy

    def _fingerprint_payload(self, *, include_domain: bool) -> str:
        def _plain(obj: object) -> object:
            if isinstance(obj, (Decimal, Path)):
                return str(obj)
            if isinstance(obj, tuple):
                return [_plain(x) for x in obj]
            if isinstance(obj, dict):
                return {k: _plain(v) for k, v in obj.items()}
            if hasattr(obj, "__dataclass_fields__"):
                return {k: _plain(getattr(obj, k)) for k in obj.__dataclass_fields__}
            return obj

        doc = _plain(asdict(self))
        mode = doc.pop("mode")
        if include_domain:
            # Isolate paper vs live/readonly ledger domains while allowing live <-> readonly sharing.
            doc["ledger_domain"] = ledger_domain_for_mode(mode)
        doc["runtime"].pop("duration_secs", None)
        doc["runtime"].pop("record_dir", None)
        doc["runtime"].pop("bbo_record_interval_secs", None)
        doc["runtime"].pop("watch_fill_min_carry_bps_h", None)
        doc["runtime"].pop("equity_poll_secs", None)
        doc["runtime"].pop("funding_reconcile_poll_secs", None)
        doc["runtime"].pop("funding_reconcile_abs_threshold_usd", None)
        doc["runtime"].pop("funding_reconcile_rel_threshold_pct", None)
        # Preserve legacy fingerprint hashes when PR2 remediation features remain at disabled defaults.
        if self.policy.min_oi_usd == Decimal("0"):
            doc["policy"].pop("min_oi_usd", None)
        if not self.policy.cex_exit_defer_dual_leg_net:
            doc["policy"].pop("cex_exit_defer_dual_leg_net", None)
        if self.policy.basis_harvest_min_net_bps == Decimal("0"):
            doc["policy"].pop("basis_harvest_min_net_bps", None)
        if self.policy.basis_harvest_horizon_h == Decimal("0"):
            doc["policy"].pop("basis_harvest_horizon_h", None)
        if self.policy.basis_harvest_confirm_secs == 0:
            doc["policy"].pop("basis_harvest_confirm_secs", None)
        if self.policy.basis_harvest_bounce_cooldown_secs == 0:
            doc["policy"].pop("basis_harvest_bounce_cooldown_secs", None)
        if self.policy.basis_harvest_reentry_cooldown_mins == 0:
            doc["policy"].pop("basis_harvest_reentry_cooldown_mins", None)
        if self.policy.entry_min_edge_cost_ratio == Decimal("0"):
            doc["policy"].pop("entry_min_edge_cost_ratio", None)
        if self.policy.min_predicted_carry_bps_h == Decimal("0"):
            doc["policy"].pop("min_predicted_carry_bps_h", None)
        if not self.policy.prefer_predicted_funding_rate:
            doc["policy"].pop("prefer_predicted_funding_rate", None)
        if self.policy.min_live_carry_bps_h == Decimal("0"):
            doc["policy"].pop("min_live_carry_bps_h", None)
        if self.policy.max_abs_leg_funding_bps_h == Decimal("0"):
            doc["policy"].pop("max_abs_leg_funding_bps_h", None)
        if self.policy.max_entry_price_range_pct == Decimal("0"):
            doc["policy"].pop("max_entry_price_range_pct", None)
        if self.policy.price_range_window_mins == 0:
            doc["policy"].pop("price_range_window_mins", None)
        if self.policy.dex_default_spread_bps == Decimal("0"):
            doc["policy"].pop("dex_default_spread_bps", None)
        if self.risk.soft_margin_guard_pct == Decimal("0"):
            doc["risk"].pop("soft_margin_guard_pct", None)
        if not self.risk.basis_stop_via_closing:
            doc["risk"].pop("basis_stop_via_closing", None)
        if self.risk.carry_inversion_stop_bps_h == Decimal("0"):
            doc["risk"].pop("carry_inversion_stop_bps_h", None)
        if self.risk.carry_inversion_persist_mins == 0:
            doc["risk"].pop("carry_inversion_persist_mins", None)
        if self.risk.margin_guard_cooldown_hours is None:
            doc["risk"].pop("margin_guard_cooldown_hours", None)
        if self.runtime.max_close_cross_spread_bps == Decimal("0"):
            doc["runtime"].pop("max_close_cross_spread_bps", None)
        if self.runtime.close_vacuum_defer_max_secs == 0:
            doc["runtime"].pop("close_vacuum_defer_max_secs", None)
        if self.runtime.regular_close_maker_requote_secs == 0:
            doc["runtime"].pop("regular_close_maker_requote_secs", None)
        if self.runtime.regular_close_maker_max_attempts == 0:
            doc["runtime"].pop("regular_close_maker_max_attempts", None)
        if self.runtime.maker_price_improve_ticks == 0:
            doc["runtime"].pop("maker_price_improve_ticks", None)
        if not self.runtime.basis_harvest_maker_timeout_revert:
            doc["runtime"].pop("basis_harvest_maker_timeout_revert", None)
        if not self.runtime.maker_requote_preserve_queue:
            doc["runtime"].pop("maker_requote_preserve_queue", None)
        raw = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def fingerprint(self) -> str:
        return self._fingerprint_payload(include_domain=True)

    def legacy_fingerprint(self) -> str:
        """Pre-ledger_domain fingerprint (6b47a19) used to verify legacy ledger migrations."""
        return self._fingerprint_payload(include_domain=False)


def _parse_fee_map(
    raw: object,
    name: str,
    defaults: tuple[tuple[str, Decimal], ...],
    *,
    extra_defaults: Mapping[str, Decimal] | None = None,
    active_venues: Sequence[str] = (),
) -> tuple[tuple[str, Decimal], ...]:
    merged = dict(defaults)
    if extra_defaults:
        for venue in active_venues:
            if venue in extra_defaults and venue not in merged:
                merged[venue] = extra_defaults[venue]
    if raw is not None:
        if not isinstance(raw, dict):
            raise CarryConfigError(f"{name} must be a table")
        for k, v in raw.items():
            if k not in SUPPORTED_VENUES:
                raise CarryConfigError(f"unsupported venue in {name}: {k}")
            merged[k] = exact_decimal(v, f"{name}.{k}", nonnegative=True)
    return tuple(sorted(merged.items()))


def load_carry_plan(config_path: Path) -> CarryPlan:
    """Parse and validate TOML config without connecting to any venue or reading .env."""
    path = Path(config_path).resolve()
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise CarryConfigError(f"failed to load {path}: {exc}") from exc

    _check_keys(
        raw,
        {"schema_version", "mode", "environment", "state_path", "venues", "excluded_symbols", "policy", "risk", "runtime"},
        "root",
    )
    schema = _int_val(raw.get("schema_version"), "schema_version", 1, 1)
    mode = raw.get("mode", "paper")
    if mode not in MODES:
        raise CarryConfigError(f"mode must be one of {sorted(MODES)}, got {mode!r}")
    env = raw.get("environment", "mainnet")
    if env not in {"mainnet", "testnet"}:
        raise CarryConfigError(f"environment must be mainnet or testnet, got {env!r}")
    sp_raw = raw.get("state_path")
    if not isinstance(sp_raw, str) or not sp_raw.strip():
        raise CarryConfigError("state_path is required")
    state_path = (path.parent / sp_raw).resolve() if not Path(sp_raw).is_absolute() else Path(sp_raw)

    venues_raw = raw.get("venues", ["HL", "LIGHTER", "OKX", "BYBIT"])
    if not isinstance(venues_raw, list) or len(venues_raw) < 2:
        raise CarryConfigError("venues must list at least 2 venues")
    venues_norm = []
    for v in venues_raw:
        if v not in SUPPORTED_VENUES:
            raise CarryConfigError(f"unsupported venue: {v!r}")
        if v not in venues_norm:
            venues_norm.append(v)

    excl_raw = raw.get("excluded_symbols", ["ACE", "INIT", "MEME", "SNDK"])
    if not isinstance(excl_raw, list) or any(not isinstance(s, str) or not s.strip() for s in excl_raw):
        raise CarryConfigError("excluded_symbols must be a list of non-empty strings")
    excluded_symbols = tuple(sorted({s.strip().upper() for s in excl_raw}))

    pol_raw = raw.get("policy", {})
    _check_keys(
        pol_raw,
        {
            "route_scope", "asset_classes", "entry_carry_bps_h", "exit_carry_8h_bps_h",
            "min_hold_h", "min_entry_basis_bps", "min_exec_basis_bps", "taker_fast_entry_basis_bps",
            "max_entry_basis_bps", "min_24h_vol_usd", "min_oi_usd",
            "max_leg_spread_bps", "max_price_ratio_deviation", "max_1h_split_divergence",
            "cex_entry_blackout_before_settle_mins", "cex_exit_defer_before_settle_mins",
            "cex_exit_defer_dual_leg_net",
            "basis_harvest_min_net_bps", "basis_harvest_horizon_h",
            "basis_harvest_confirm_secs", "basis_harvest_bounce_cooldown_secs",
            "basis_harvest_reentry_cooldown_mins", "entry_min_edge_cost_ratio",
            "min_predicted_carry_bps_h", "prefer_predicted_funding_rate",
            "min_live_carry_bps_h", "max_abs_leg_funding_bps_h",
            "max_entry_price_range_pct", "price_range_window_mins",
            "dex_default_spread_bps",
            "maker_fee_bps_by_venue", "taker_fee_bps_by_venue",
        },
        "policy",
    )
    route_scope = pol_raw.get("route_scope", "ALL_4V")
    if route_scope not in ROUTE_SCOPES:
        raise CarryConfigError(f"route_scope must be one of {sorted(ROUTE_SCOPES)}")
    ac_raw = pol_raw.get("asset_classes", ["CRYPTO", "RWA"])
    if not isinstance(ac_raw, list) or not ac_raw or any(a not in ASSET_CLASSES for a in ac_raw):
        raise CarryConfigError(f"asset_classes must be non-empty subset of {sorted(ASSET_CLASSES)}")

    risk_raw = raw.get("risk", {})
    _check_keys(
        risk_raw,
        {
            "max_slots", "leg_notional_usd", "slice_usd", "max_venue_notional_usd",
            "max_gross_notional_usd", "basis_stop_bps", "basis_persist_mins",
            "basis_stop_via_closing", "margin_guard_pct", "soft_margin_guard_pct",
            "carry_inversion_stop_bps_h", "carry_inversion_persist_mins",
            "max_unhedged_usd", "max_unhedged_secs",
            "max_daily_loss_usd", "max_consecutive_unhedged",
            "stop_loss_cooldown_hours", "margin_guard_cooldown_hours",
            "max_qty_mismatch_pct", "reconcile_tolerance_pct",
        },
        "risk",
    )

    try:
        clamped = clamp_limits(
            max_slots=risk_raw.get("max_slots", 6),
            leg_notional_usd=risk_raw.get("leg_notional_usd", "100"),
            slice_usd=risk_raw.get("slice_usd", "50"),
            max_venue_notional_usd=risk_raw.get("max_venue_notional_usd", "400"),
            max_gross_notional_usd=risk_raw.get("max_gross_notional_usd", "1200"),
            max_unhedged_usd=risk_raw.get("max_unhedged_usd", "60"),
            max_unhedged_secs=risk_raw.get("max_unhedged_secs", 10),
            max_daily_loss_usd=risk_raw.get("max_daily_loss_usd", "40"),
            margin_guard_pct=risk_raw.get("margin_guard_pct", "25"),
            entry_carry_bps_h=pol_raw.get("entry_carry_bps_h", "0.75"),
        )
    except LimitValidationError as exc:
        raise CarryConfigError(str(exc)) from exc

    min_eb = exact_decimal(pol_raw.get("min_entry_basis_bps", "10"), "policy.min_entry_basis_bps")
    max_eb = exact_decimal(pol_raw.get("max_entry_basis_bps", "60"), "policy.max_entry_basis_bps", positive=True)
    if min_eb >= max_eb:
        raise CarryConfigError("policy.min_entry_basis_bps must be < policy.max_entry_basis_bps")

    min_exec_b = exact_decimal(pol_raw.get("min_exec_basis_bps", "10"), "policy.min_exec_basis_bps")
    if min_exec_b >= max_eb:
        raise CarryConfigError("policy.min_exec_basis_bps must be < policy.max_entry_basis_bps")

    taker_fast_b = exact_decimal(
        pol_raw.get("taker_fast_entry_basis_bps", "20"),
        "policy.taker_fast_entry_basis_bps",
        nonnegative=True,
    )
    if taker_fast_b > 0 and taker_fast_b > max_eb:
        raise CarryConfigError("policy.taker_fast_entry_basis_bps must be <= policy.max_entry_basis_bps")

    exit_c = exact_decimal(pol_raw.get("exit_carry_8h_bps_h", "0.25"), "policy.exit_carry_8h_bps_h", nonnegative=True)
    if exit_c >= clamped.min_entry_carry_bps_h:
        raise CarryConfigError("policy.exit_carry_8h_bps_h must be < clamped entry_carry_bps_h")

    bh_min_net = exact_decimal(
        pol_raw.get("basis_harvest_min_net_bps", "0"),
        "policy.basis_harvest_min_net_bps",
        nonnegative=True,
    )
    bh_horizon_h = exact_decimal(
        pol_raw.get("basis_harvest_horizon_h", "0"),
        "policy.basis_harvest_horizon_h",
        nonnegative=True,
    )
    if bh_min_net == Decimal("0") and bh_horizon_h > Decimal("0"):
        raise CarryConfigError(
            "policy.basis_harvest_horizon_h > 0 requires policy.basis_harvest_min_net_bps > 0"
        )
    bh_confirm_secs = _int_val(
        pol_raw.get("basis_harvest_confirm_secs", 0),
        "policy.basis_harvest_confirm_secs",
        0,
        300,
    )
    bh_bounce_cd_secs = _int_val(
        pol_raw.get("basis_harvest_bounce_cooldown_secs", 0),
        "policy.basis_harvest_bounce_cooldown_secs",
        0,
        3600,
    )
    bh_reentry_cd_mins = _int_val(
        pol_raw.get("basis_harvest_reentry_cooldown_mins", 0),
        "policy.basis_harvest_reentry_cooldown_mins",
        0,
        1440,
    )
    if bh_min_net == Decimal("0") and (bh_confirm_secs > 0 or bh_bounce_cd_secs > 0 or bh_reentry_cd_mins > 0):
        raise CarryConfigError(
            "policy.basis_harvest_* debounce/cooldown options require policy.basis_harvest_min_net_bps > 0"
        )
    entry_min_edge_cost_ratio = exact_decimal(
        pol_raw.get("entry_min_edge_cost_ratio", "0"),
        "policy.entry_min_edge_cost_ratio",
        nonnegative=True,
    )

    min_live_c = exact_decimal(
        pol_raw.get("min_live_carry_bps_h", "0"),
        "policy.min_live_carry_bps_h",
        nonnegative=True,
    )
    if min_live_c > Decimal("0") and min_live_c < exit_c:
        raise CarryConfigError("policy.min_live_carry_bps_h must be >= policy.exit_carry_8h_bps_h when enabled")

    max_abs_leg_fr = exact_decimal(
        pol_raw.get("max_abs_leg_funding_bps_h", "0"),
        "policy.max_abs_leg_funding_bps_h",
        nonnegative=True,
    )
    max_pr_rng_pct = exact_decimal(
        pol_raw.get("max_entry_price_range_pct", "0"),
        "policy.max_entry_price_range_pct",
        nonnegative=True,
    )
    pr_win_mins = _int_val(
        pol_raw.get("price_range_window_mins", 0),
        "policy.price_range_window_mins",
        0,
        1440,
    )
    if (max_pr_rng_pct > Decimal("0")) != (pr_win_mins > 0):
        raise CarryConfigError(
            "policy.max_entry_price_range_pct and policy.price_range_window_mins must both be > 0 or both be 0"
        )
    dex_default_sp = exact_decimal(
        pol_raw.get("dex_default_spread_bps", "0"),
        "policy.dex_default_spread_bps",
        nonnegative=True,
    )
    if dex_default_sp > Decimal("200"):
        raise CarryConfigError(f"policy.dex_default_spread_bps must be <= 200, got {dex_default_sp}")

    policy = CarryPolicy(
        route_scope=route_scope,
        asset_classes=tuple(sorted(set(ac_raw))),
        entry_carry_bps_h=clamped.min_entry_carry_bps_h,
        exit_carry_8h_bps_h=exit_c,
        min_hold_h=_int_val(pol_raw.get("min_hold_h", 6), "policy.min_hold_h", 1, 72),
        min_entry_basis_bps=min_eb,
        min_exec_basis_bps=min_exec_b,
        taker_fast_entry_basis_bps=taker_fast_b,
        max_entry_basis_bps=max_eb,
        min_24h_vol_usd=exact_decimal(pol_raw.get("min_24h_vol_usd", "500000"), "policy.min_24h_vol_usd", nonnegative=True),
        min_oi_usd=exact_decimal(pol_raw.get("min_oi_usd", "0"), "policy.min_oi_usd", nonnegative=True),
        max_leg_spread_bps=exact_decimal(pol_raw.get("max_leg_spread_bps", "25"), "policy.max_leg_spread_bps", positive=True),
        max_price_ratio_deviation=exact_decimal(pol_raw.get("max_price_ratio_deviation", "0.05"), "policy.max_price_ratio_deviation", positive=True),
        max_1h_split_divergence=exact_decimal(pol_raw.get("max_1h_split_divergence", "0.15"), "policy.max_1h_split_divergence", positive=True),
        cex_entry_blackout_before_settle_mins=_int_val(pol_raw.get("cex_entry_blackout_before_settle_mins", 30), "policy.cex_entry_blackout_before_settle_mins", 0, 120),
        cex_exit_defer_before_settle_mins=_int_val(pol_raw.get("cex_exit_defer_before_settle_mins", 20), "policy.cex_exit_defer_before_settle_mins", 0, 120),
        cex_exit_defer_dual_leg_net=_bool_val(pol_raw.get("cex_exit_defer_dual_leg_net", False), "policy.cex_exit_defer_dual_leg_net"),
        basis_harvest_min_net_bps=bh_min_net,
        basis_harvest_horizon_h=bh_horizon_h,
        basis_harvest_confirm_secs=bh_confirm_secs,
        basis_harvest_bounce_cooldown_secs=bh_bounce_cd_secs,
        basis_harvest_reentry_cooldown_mins=bh_reentry_cd_mins,
        entry_min_edge_cost_ratio=entry_min_edge_cost_ratio,
        min_predicted_carry_bps_h=exact_decimal(
            pol_raw.get("min_predicted_carry_bps_h", "0"),
            "policy.min_predicted_carry_bps_h",
            nonnegative=True,
        ),
        prefer_predicted_funding_rate=_bool_val(
            pol_raw.get("prefer_predicted_funding_rate", False),
            "policy.prefer_predicted_funding_rate",
        ),
        min_live_carry_bps_h=min_live_c,
        max_abs_leg_funding_bps_h=max_abs_leg_fr,
        max_entry_price_range_pct=max_pr_rng_pct,
        price_range_window_mins=pr_win_mins,
        dex_default_spread_bps=dex_default_sp,
        maker_fee_bps_by_venue=_parse_fee_map(
            pol_raw.get("maker_fee_bps_by_venue"),
            "policy.maker_fee_bps_by_venue",
            CarryPolicy.maker_fee_bps_by_venue,
            extra_defaults=_EXTRA_DEFAULT_MAKER_FEE_BPS,
            active_venues=venues_norm,
        ),
        taker_fee_bps_by_venue=_parse_fee_map(
            pol_raw.get("taker_fee_bps_by_venue"),
            "policy.taker_fee_bps_by_venue",
            CarryPolicy.taker_fee_bps_by_venue,
            extra_defaults=_EXTRA_DEFAULT_TAKER_FEE_BPS,
            active_venues=venues_norm,
        ),
    )

    soft_mg = exact_decimal(risk_raw.get("soft_margin_guard_pct", "0"), "risk.soft_margin_guard_pct", nonnegative=True)
    if soft_mg > 0 and soft_mg >= clamped.margin_guard_pct:
        raise CarryConfigError("risk.soft_margin_guard_pct must be < risk.margin_guard_pct")
    inv_bps_h = exact_decimal(
        risk_raw.get("carry_inversion_stop_bps_h", "0"),
        "risk.carry_inversion_stop_bps_h",
        nonnegative=True,
    )
    inv_mins = _int_val(risk_raw.get("carry_inversion_persist_mins", 0), "risk.carry_inversion_persist_mins", 0, 240)
    if (inv_bps_h > 0) != (inv_mins > 0):
        raise CarryConfigError(
            "risk.carry_inversion_stop_bps_h and risk.carry_inversion_persist_mins must both be > 0 or both be 0"
        )
    mg_cd_raw = risk_raw.get("margin_guard_cooldown_hours")
    mg_cd_h = None if mg_cd_raw is None else _int_val(mg_cd_raw, "risk.margin_guard_cooldown_hours", 0, 168)

    risk = CarryRiskPolicy(
        max_slots=clamped.max_slots,
        leg_notional_usd=clamped.leg_notional_usd,
        slice_usd=clamped.slice_usd,
        max_venue_notional_usd=clamped.max_venue_notional_usd,
        max_gross_notional_usd=clamped.max_gross_notional_usd,
        basis_stop_bps=exact_decimal(risk_raw.get("basis_stop_bps", "200"), "risk.basis_stop_bps", positive=True),
        basis_persist_mins=_int_val(risk_raw.get("basis_persist_mins", 30), "risk.basis_persist_mins", 5, 240),
        basis_stop_via_closing=_bool_val(risk_raw.get("basis_stop_via_closing", False), "risk.basis_stop_via_closing"),
        margin_guard_pct=clamped.margin_guard_pct,
        soft_margin_guard_pct=soft_mg,
        carry_inversion_stop_bps_h=inv_bps_h,
        carry_inversion_persist_mins=inv_mins,
        max_unhedged_usd=clamped.max_unhedged_usd,
        max_unhedged_secs=clamped.max_unhedged_secs,
        max_daily_loss_usd=clamped.max_daily_loss_usd,
        max_consecutive_unhedged=_int_val(risk_raw.get("max_consecutive_unhedged", 3), "risk.max_consecutive_unhedged", 1, 20),
        stop_loss_cooldown_hours=_int_val(risk_raw.get("stop_loss_cooldown_hours", 24), "risk.stop_loss_cooldown_hours", 0, 168),
        margin_guard_cooldown_hours=mg_cd_h,
        max_qty_mismatch_pct=exact_decimal(risk_raw.get("max_qty_mismatch_pct", "2.0"), "risk.max_qty_mismatch_pct", positive=True),
        reconcile_tolerance_pct=exact_decimal(risk_raw.get("reconcile_tolerance_pct", "2.0"), "risk.reconcile_tolerance_pct", positive=True),
    )

    rt_raw = raw.get("runtime", {})
    _check_keys(
        rt_raw,
        {
            "slow_poll_secs", "fast_risk_poll_secs", "basis_sample_secs", "quote_stale_secs",
            "watch_top_k", "unsubscribe_hysteresis_secs", "maker_requote_secs", "maker_max_attempts",
            "hedge_ioc_slippage_bps", "update_instruments_interval_mins", "duration_secs",
            "record_dir", "bbo_record_interval_secs", "watch_fill_min_carry_bps_h",
            "max_close_cross_spread_bps", "close_vacuum_defer_max_secs",
            "equity_poll_secs", "funding_reconcile_poll_secs",
            "funding_reconcile_abs_threshold_usd", "funding_reconcile_rel_threshold_pct",
            "regular_close_maker_requote_secs", "regular_close_maker_max_attempts",
            "maker_price_improve_ticks", "basis_harvest_maker_timeout_revert",
            "maker_requote_preserve_queue",
        },
        "runtime",
    )
    watch_fill_min = exact_decimal(
        rt_raw.get("watch_fill_min_carry_bps_h", "0.35"),
        "runtime.watch_fill_min_carry_bps_h",
        nonnegative=True,
    )
    if watch_fill_min > Decimal("5.0"):
        raise CarryConfigError(f"runtime.watch_fill_min_carry_bps_h must be <= 5.0, got {watch_fill_min}")
    rd_raw = rt_raw.get("record_dir")
    if rd_raw is None:
        record_dir: Path | None = None
    elif not isinstance(rd_raw, str):
        raise CarryConfigError(f"runtime.record_dir must be string or omitted, got {rd_raw!r}")
    elif not rd_raw.strip():
        record_dir = None
    else:
        record_dir = (path.parent / rd_raw).resolve() if not Path(rd_raw).is_absolute() else Path(rd_raw)
    max_close_sp = exact_decimal(
        rt_raw.get("max_close_cross_spread_bps", "0"),
        "runtime.max_close_cross_spread_bps",
        nonnegative=True,
    )
    vacuum_max_s = _int_val(
        rt_raw.get("close_vacuum_defer_max_secs", 0),
        "runtime.close_vacuum_defer_max_secs",
        0,
        600,
    )
    if (max_close_sp > 0) != (vacuum_max_s > 0):
        raise CarryConfigError(
            "runtime.max_close_cross_spread_bps and runtime.close_vacuum_defer_max_secs must both be > 0 or both be 0"
        )
    reg_close_req_s = _int_val(
        rt_raw.get("regular_close_maker_requote_secs", 0),
        "runtime.regular_close_maker_requote_secs",
        0,
        300,
    )
    if 0 < reg_close_req_s < 3:
        raise CarryConfigError(
            f"runtime.regular_close_maker_requote_secs must be 0 or in [3, 300], got {reg_close_req_s!r}"
        )
    reg_close_max_att = _int_val(
        rt_raw.get("regular_close_maker_max_attempts", 0),
        "runtime.regular_close_maker_max_attempts",
        0,
        40,
    )
    maker_improve_ticks = _int_val(
        rt_raw.get("maker_price_improve_ticks", 0),
        "runtime.maker_price_improve_ticks",
        0,
        5,
    )
    bh_timeout_revert = _bool_val(
        rt_raw.get("basis_harvest_maker_timeout_revert", False),
        "runtime.basis_harvest_maker_timeout_revert",
    )
    preserve_queue = _bool_val(
        rt_raw.get("maker_requote_preserve_queue", False),
        "runtime.maker_requote_preserve_queue",
    )
    runtime = CarryRuntimePolicy(
        slow_poll_secs=_int_val(rt_raw.get("slow_poll_secs", 60), "runtime.slow_poll_secs", 10, 600),
        fast_risk_poll_secs=_int_val(rt_raw.get("fast_risk_poll_secs", 1), "runtime.fast_risk_poll_secs", 1, 10),
        basis_sample_secs=_int_val(rt_raw.get("basis_sample_secs", 10), "runtime.basis_sample_secs", 1, 60),
        quote_stale_secs=_int_val(rt_raw.get("quote_stale_secs", 15), "runtime.quote_stale_secs", 3, 120),
        watch_top_k=_int_val(rt_raw.get("watch_top_k", 15), "runtime.watch_top_k", 1, 60),
        unsubscribe_hysteresis_secs=_int_val(rt_raw.get("unsubscribe_hysteresis_secs", 600), "runtime.unsubscribe_hysteresis_secs", 60, 3600),
        maker_requote_secs=_int_val(rt_raw.get("maker_requote_secs", 15), "runtime.maker_requote_secs", 3, 120),
        maker_max_attempts=_int_val(rt_raw.get("maker_max_attempts", 4), "runtime.maker_max_attempts", 1, 20),
        hedge_ioc_slippage_bps=exact_decimal(rt_raw.get("hedge_ioc_slippage_bps", "15"), "runtime.hedge_ioc_slippage_bps", positive=True),
        update_instruments_interval_mins=_int_val(rt_raw.get("update_instruments_interval_mins", 60), "runtime.update_instruments_interval_mins", 5, 1440),
        duration_secs=_int_val(rt_raw.get("duration_secs", 0), "runtime.duration_secs", 0, 31_536_000),
        record_dir=record_dir,
        bbo_record_interval_secs=_int_val(rt_raw.get("bbo_record_interval_secs", 1), "runtime.bbo_record_interval_secs", 1, 60),
        watch_fill_min_carry_bps_h=watch_fill_min,
        max_close_cross_spread_bps=max_close_sp,
        close_vacuum_defer_max_secs=vacuum_max_s,
        equity_poll_secs=_int_val(rt_raw.get("equity_poll_secs", 300), "runtime.equity_poll_secs", 30, 86400),
        funding_reconcile_poll_secs=_int_val(rt_raw.get("funding_reconcile_poll_secs", 300), "runtime.funding_reconcile_poll_secs", 30, 86400),
        funding_reconcile_abs_threshold_usd=exact_decimal(
            rt_raw.get("funding_reconcile_abs_threshold_usd", "0.05"),
            "runtime.funding_reconcile_abs_threshold_usd",
            nonnegative=True,
        ),
        funding_reconcile_rel_threshold_pct=exact_decimal(
            rt_raw.get("funding_reconcile_rel_threshold_pct", "15.0"),
            "runtime.funding_reconcile_rel_threshold_pct",
            nonnegative=True,
        ),
        regular_close_maker_requote_secs=reg_close_req_s,
        regular_close_maker_max_attempts=reg_close_max_att,
        maker_price_improve_ticks=maker_improve_ticks,
        basis_harvest_maker_timeout_revert=bh_timeout_revert,
        maker_requote_preserve_queue=preserve_queue,
    )
    if policy.price_range_window_mins > 0 and policy.price_range_window_mins * 60 < 2 * runtime.slow_poll_secs:
        raise CarryConfigError(
            f"policy.price_range_window_mins ({policy.price_range_window_mins}m = "
            f"{policy.price_range_window_mins * 60}s) must be >= 2 * runtime.slow_poll_secs "
            f"({2 * runtime.slow_poll_secs}s) when enabled"
        )

    return CarryPlan(
        schema_version=schema,
        mode=mode,
        environment=env,
        state_path=state_path,
        venues=tuple(venues_norm),
        excluded_symbols=excluded_symbols,
        policy=policy,
        risk=risk,
        runtime=runtime,
    )
