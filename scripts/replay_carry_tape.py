"""Standardized offline tape replay & parameter sweep simulator for Route A Carry."""
from __future__ import annotations

import argparse
import concurrent.futures
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
import heapq
import json
import math
from pathlib import Path
import sys
from typing import Any, Iterator, Mapping, Sequence
import zlib

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from carry.config import (  # noqa: E402
    ASSET_CLASSES,
    CarryConfigError,
    CarryPlan,
    CarryPolicy,
    CarryRiskPolicy,
    CarryRuntimePolicy,
    DEX_VENUES,
    _int_val,
    load_carry_plan,
)
from carry.funding_feed import _VALID_INTERVALS_H, LegMarketInfo, _opt_finite_float, _opt_nonneg_float  # noqa: E402
from carry.ledger import close_reason_priority, is_risk_close_reason  # noqa: E402
from carry.limits import LimitValidationError, exact_decimal  # noqa: E402
from carry.risk import BasisStopTracker, CarryInversionTracker, FastRiskEvaluator  # noqa: E402
from carry.signal import (  # noqa: E402
    BasisHarvestDebounceTracker,
    EntryCandidate,
    MarkPriceWindowTracker,
    ObservedSpreadCache,
    apply_dex_spread_to_leg,
    check_entry_oi_gates,
    compute_basis_harvest_net_gain_bps,
    compute_entry_edge_cost_ratio_parts,
    effective_price_tick,
    estimate_exec_basis_bps,
    evaluate_entry_candidates,
    resolve_leg_funding_rate_bps_h,
    select_cex_exit_defer_ts,
    should_exit_basis_harvest,
    should_exit_carry_decay,
)

_PNL_QUANT = Decimal("0.0001")
_HOUR_SECS = 3600


def _q4(val: Decimal) -> Decimal:
    return val.quantize(_PNL_QUANT)


def _utc_day(ts_s: int) -> str:
    return datetime.fromtimestamp(ts_s, tz=timezone.utc).strftime("%Y-%m-%d")


def _valid_step_hours(delta_s: int) -> int | None:
    if delta_s <= 0 or delta_s % _HOUR_SECS != 0:
        return None
    step_h = delta_s // _HOUR_SECS
    return step_h if step_h in _VALID_INTERVALS_H else None


def _resolve_effective_settle_interval_h(
    *,
    reported_iv_h: int,
    back_step_h: int | None,
    fwd_step_h: int | None,
    prior_obs_step_h: int | None,
) -> tuple[int, bool]:
    iv = max(1, int(reported_iv_h))
    if back_step_h is not None and back_step_h <= iv:
        return back_step_h, back_step_h < iv
    obs_step = fwd_step_h if fwd_step_h is not None else prior_obs_step_h
    if obs_step is None:
        return iv, False
    eff = min(iv, obs_step)
    return eff, eff < iv


def iter_jsonl_gz(path: Path, stats: dict[str, int]) -> Iterator[dict[str, Any]]:
    """Stream JSON objects from a possibly-truncated or concatenated .jsonl.gz file."""
    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    buf = b""
    truncated = False
    in_member = False
    try:
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                data = chunk
                while data:
                    in_member = True
                    try:
                        out = decomp.decompress(data)
                    except zlib.error:
                        truncated = True
                        data = b""
                        in_member = False
                        break
                    if out:
                        buf += out
                        lines = buf.split(b"\n")
                        buf = lines.pop()
                        for raw_line in lines:
                            text = raw_line.decode("utf-8", errors="replace").strip()
                            if not text:
                                continue
                            try:
                                obj = json.loads(text)
                            except json.JSONDecodeError:
                                stats["skipped_lines"] += 1
                                continue
                            if isinstance(obj, dict):
                                yield obj
                    if decomp.eof:
                        data = decomp.unused_data
                        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
                        in_member = False
                    else:
                        data = b""
        if in_member and not truncated:
            truncated = True
    except OSError:
        truncated = True

    if buf.strip():
        text = buf.decode("utf-8", errors="replace").strip()
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                yield obj
        except json.JSONDecodeError:
            stats["skipped_lines"] += 1

    if truncated:
        stats["truncated_files"] += 1


def _merged_tape_events(
    tape_dir: Path,
    stats: dict[str, int],
) -> Iterator[tuple[float, int, dict[str, Any]]]:
    """Merge slow_snapshots_*.jsonl.gz and fast_bbo_*.jsonl.gz chronologically by ts."""
    slow_files = sorted(tape_dir.glob("slow_snapshots_*.jsonl.gz"))
    fast_files = sorted(tape_dir.glob("fast_bbo_*.jsonl.gz"))
    stats["slow_files"] = len(slow_files)
    stats["fast_files"] = len(fast_files)

    def _stream_kind(files: list[Path], kind_order: int, stat_key: str) -> Iterator[tuple[float, int, int, dict[str, Any]]]:
        seq = 0
        for p in files:
            for row in iter_jsonl_gz(p, stats):
                raw_ts = row.get("ts")
                if raw_ts is None:
                    stats["skipped_lines"] += 1
                    continue
                try:
                    ts = float(raw_ts)
                except (TypeError, ValueError):
                    stats["skipped_lines"] += 1
                    continue
                stats[stat_key] += 1
                yield (ts, kind_order, seq, row)
                seq += 1

    merged = heapq.merge(
        _stream_kind(fast_files, 0, "fast_records"),
        _stream_kind(slow_files, 1, "slow_records"),
    )
    for ts, kind_order, _seq, row in merged:
        yield ts, kind_order, row


def _decode_slow_snapshot(row: Mapping[str, Any], ts_s: int) -> dict[str, dict[str, LegMarketInfo]]:
    snap: dict[str, dict[str, LegMarketInfo]] = {}
    for leg in row.get("legs", []):
        if not isinstance(leg, Mapping):
            continue
        sym = str(leg.get("s") or "").upper()
        venue = str(leg.get("v") or "").upper()
        iid = str(leg.get("iid") or "")
        if not sym or not venue or not iid:
            continue
        mp = float(leg.get("mp") or 0.0)
        bid = float(leg.get("b") or mp or 0.0)
        ask = float(leg.get("a") or mp or 0.0)
        if mp <= 0.0 and bid > 0.0 and ask > 0.0:
            mp = 0.5 * (bid + ask)
        if mp <= 0.0 or bid <= 0.0 or ask <= 0.0:
            continue
        info = LegMarketInfo(
            venue=venue,
            symbol=sym,
            raw_symbol=sym,
            instrument_id=iid,
            asset_class=str(leg.get("ac") or "CRYPTO"),
            interval_h=max(1, int(leg.get("ih") or 1)),
            next_settle_ts=int(leg.get("ns") or 0),
            r8_bps_h=float(leg["r8"]) if leg.get("r8") is not None else None,
            r24_bps_h=float(leg["r24"]) if leg.get("r24") is not None else None,
            current_rate_bps_h=float(leg["cr"]) if leg.get("cr") is not None else None,
            mark_price=mp,
            prev_1h_price=None,
            bid=bid,
            ask=ask,
            vol24_usd=float(leg.get("v24") or 0.0),
            vol1h_usd=float(leg["v1"]) if leg.get("v1") is not None else None,
            fetched_ts=ts_s,
            oi_usd=_opt_nonneg_float(leg.get("oi")),
            at_oi_cap=(leg.get("oi_cap") is True),
            oi_cap_unknown=(leg.get("oi_cap_unk") is True),
            predicted_rate_bps_h=_opt_finite_float(leg.get("pr")),
            premium_bps=_opt_finite_float(leg.get("prem")),
        )
        snap.setdefault(sym, {})[venue] = info
    return snap


@dataclass
class _PendingMakerSlice:
    is_opening: bool
    maker_side_is_long: bool
    maker_venue: str
    hedge_venue: str
    maker_iid: str
    hedge_iid: str
    side: str
    limit_price: Decimal
    base_qty: Decimal
    submitted_ts: int
    attempts: int
    rest_start_ts: float = 0.0
    ref_bbo_px: Decimal | None = None


@dataclass(frozen=True)
class _PendingSettlement:
    venue: str
    settle_ts: int
    is_long: bool
    rate_bps_h: float
    reported_iv_h: int
    mark_px: float
    used_r8_fallback: bool
    prev_settled_ns: int | None


@dataclass
class _SimPosition:
    position_id: str
    symbol: str
    long_venue: str
    short_venue: str
    iid_long: str
    iid_short: str
    opened_ts: int
    entry_l: float
    entry_s: float
    entry_basis_bps: float
    target_base_qty: Decimal
    status: str = "OPENING"  # OPENING, OPEN, CLOSING, CLOSED
    long_base_qty: Decimal = Decimal("0")
    short_base_qty: Decimal = Decimal("0")
    open_l_qty: Decimal = Decimal("0")
    open_l_notional: Decimal = Decimal("0")
    open_s_qty: Decimal = Decimal("0")
    open_s_notional: Decimal = Decimal("0")
    close_l_qty: Decimal = Decimal("0")
    close_l_notional: Decimal = Decimal("0")
    close_s_qty: Decimal = Decimal("0")
    close_s_notional: Decimal = Decimal("0")
    fee_usd: Decimal = Decimal("0")
    maker_fee_usd: Decimal = Decimal("0")
    taker_fee_usd: Decimal = Decimal("0")
    funding_pnl_usd: Decimal = Decimal("0")
    settled_keys: set[tuple[str, int]] = field(default_factory=set)
    pending_settlements: dict[tuple[str, int], _PendingSettlement] = field(default_factory=dict)
    funding_interval_adjustments: int = 0
    funding_r8_fallback_count: int = 0
    pending_maker: _PendingMakerSlice | None = None
    slice_attempts: int = 0
    close_reason: str | None = None
    closed_ts: int | None = None
    close_vacuum_defer_started_ts: int | None = None
    exit_defer_target_ts: int | None = None
    entry_pay_leg_cr_bps_h: float | None = None
    entry_c_live_bps_h: float | None = None
    entry_would_block_d: bool = False
    entry_min_carry_bps_h: float | None = None
    entry_tax_bps: float = 0.0
    fill_events: list[tuple[int, bool, bool, Decimal]] = field(default_factory=list)

    def as_risk_row(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "long_venue": self.long_venue,
            "short_venue": self.short_venue,
            "iid_long": self.iid_long,
            "iid_short": self.iid_short,
            "entry_l": self.entry_l,
            "entry_s": self.entry_s,
            "entry_basis_bps": self.entry_basis_bps,
            "long_base_qty": str(self.long_base_qty),
            "short_base_qty": str(self.short_base_qty),
        }


def _choose_maker_is_long(v_long: str, v_short: str, bbo_l: tuple[float, float], bbo_s: tuple[float, float]) -> bool:
    l_dex = v_long in DEX_VENUES
    s_dex = v_short in DEX_VENUES
    if l_dex != s_dex:
        return l_dex
    mid_l = 0.5 * (bbo_l[0] + bbo_l[1])
    mid_s = 0.5 * (bbo_s[0] + bbo_s[1])
    sp_l = ((bbo_l[1] - bbo_l[0]) / mid_l * 1e4) if mid_l > 0 else 0.0
    sp_s = ((bbo_s[1] - bbo_s[0]) / mid_s * 1e4) if mid_s > 0 else 0.0
    return sp_l >= sp_s


def _quote_tick_decimal(bid: float, ask: float) -> Decimal:
    b_dec = Decimal(str(bid)).normalize()
    a_dec = Decimal(str(ask)).normalize()
    exp = min(int(b_dec.as_tuple().exponent), int(a_dec.as_tuple().exponent), -1)
    exp = max(exp, -10)
    return Decimal(1).scaleb(exp)


def _infer_tick_decimal(
    bid: float,
    ask: float,
    *,
    venue: str = "",
    observed_tick: Decimal | None = None,
) -> Decimal:
    b_dec = Decimal(str(bid)).normalize()
    a_dec = Decimal(str(ask)).normalize()
    tick = _quote_tick_decimal(bid, ask)
    if observed_tick is not None and observed_tick > 0:
        tick = min(tick, observed_tick)
    tick = effective_price_tick(venue, tick, max(b_dec, a_dec))
    spread = a_dec - b_dec
    if spread > 0 and tick > spread:
        if venue.upper() in ("HL", "HYPERLIQUID"):
            return tick
        return spread / Decimal("10")
    return tick


def _anchored_maker_px(
    hedge_mid: float,
    maker_bid: float,
    maker_ask: float,
    side: str,
    *,
    is_opening: bool = True,
    improve_ticks: int = 0,
    venue: str = "",
    observed_tick: Decimal | None = None,
) -> Decimal:
    h_dec = Decimal(str(hedge_mid))
    b_dec = Decimal(str(maker_bid))
    a_dec = Decimal(str(maker_ask))
    if improve_ticks <= 0:
        if side == "BUY":
            return min(h_dec, b_dec)
        return max(h_dec, a_dec)

    tick_dec = _infer_tick_decimal(maker_bid, maker_ask, venue=venue, observed_tick=observed_tick)
    step = Decimal(improve_ticks) * tick_dec
    if side == "BUY":
        step_px = min(b_dec + step, a_dec - tick_dec) if (a_dec - b_dec) > tick_dec else b_dec
        raw = min(h_dec, a_dec - tick_dec, step_px) if is_opening else min(a_dec - tick_dec, step_px)
        steps = (raw / tick_dec).to_integral_value(rounding=ROUND_DOWN)
        return max(tick_dec, steps * tick_dec)
    step_px = max(a_dec - step, b_dec + tick_dec) if (a_dec - b_dec) > tick_dec else a_dec
    raw = max(h_dec, b_dec + tick_dec, step_px) if is_opening else max(b_dec + tick_dec, step_px)
    steps = (raw / tick_dec).to_integral_value(rounding=ROUND_CEILING)
    return max(tick_dec, steps * tick_dec)


def _exec_basis_bps_dec(long_px: Decimal, short_px: Decimal) -> Decimal:
    if long_px <= 0 or short_px <= 0:
        return Decimal("0")
    mid = Decimal("0.5") * (long_px + short_px)
    return ((short_px - long_px) / mid * Decimal("10000")) if mid > 0 else Decimal("0")


def _pos_entry_exec_basis_bps(pos: _SimPosition) -> float:
    if pos.open_l_qty > 0 and pos.open_s_qty > 0:
        vwap_l = pos.open_l_notional / pos.open_l_qty
        vwap_s = pos.open_s_notional / pos.open_s_qty
        if vwap_l > 0 and vwap_s > 0:
            mid = Decimal("0.5") * (vwap_l + vwap_s)
            if mid > 0:
                return float((vwap_s - vwap_l) / mid * Decimal("10000"))
    return float(pos.entry_basis_bps)


def replay_tape(
    *,
    tape_dir: Path,
    plan: CarryPlan,
    policy_override: CarryPolicy | None = None,
    risk_override: CarryRiskPolicy | None = None,
    runtime_override: CarryRuntimePolicy | None = None,
    execution_mode: str = "hybrid",
    maker_fill_cross_bps: Decimal = Decimal("0"),
    maker_min_rest_secs: int = 0,
) -> dict[str, Any]:
    """Replay recorded slow snapshots & fast BBO streams with realistic L1 fills and net PnL."""
    if execution_mode not in ("hybrid", "maker_ioc", "dual_taker"):
        raise ValueError(f"unsupported execution_mode: {execution_mode!r}")
    if maker_fill_cross_bps < Decimal("0"):
        raise ValueError(f"maker_fill_cross_bps must be >= 0, got {maker_fill_cross_bps!r}")
    if maker_min_rest_secs < 0:
        raise ValueError(f"maker_min_rest_secs must be >= 0, got {maker_min_rest_secs!r}")

    base_policy = policy_override or plan.policy
    effective_policy = (
        replace(base_policy, taker_fast_entry_basis_bps=Decimal("0"))
        if execution_mode == "maker_ioc"
        else base_policy
    )
    risk = risk_override or plan.risk
    runtime = runtime_override or plan.runtime
    maker_fees = dict(effective_policy.maker_fee_bps_by_venue)
    taker_fees = dict(effective_policy.taker_fee_bps_by_venue)

    basis_tracker = BasisStopTracker(
        basis_stop_bps=risk.basis_stop_bps,
        persist_mins=risk.basis_persist_mins,
        max_gap_secs=max(30, runtime.slow_poll_secs + 15),
    )
    inversion_tracker = CarryInversionTracker(
        inversion_stop_bps_h=risk.carry_inversion_stop_bps_h,
        persist_mins=risk.carry_inversion_persist_mins,
        max_gap_secs=max(180, runtime.slow_poll_secs * 2 + 30),
        prefer_predicted_rate=effective_policy.prefer_predicted_funding_rate,
    )
    harvest_debouncer = BasisHarvestDebounceTracker(
        confirm_secs=effective_policy.basis_harvest_confirm_secs,
        bounce_cooldown_secs=effective_policy.basis_harvest_bounce_cooldown_secs,
        max_gap_secs=max(int(runtime.quote_stale_secs), 15),
    )
    price_window_tracker = MarkPriceWindowTracker(
        window_mins=effective_policy.price_range_window_mins,
    )
    fast_risk = FastRiskEvaluator(risk)
    vacuum_enabled = runtime.max_close_cross_spread_bps > 0 and runtime.close_vacuum_defer_max_secs > 0

    stats: dict[str, int] = {
        "slow_files": 0,
        "fast_files": 0,
        "slow_records": 0,
        "fast_records": 0,
        "truncated_files": 0,
        "skipped_lines": 0,
    }
    diagnostics: dict[str, int] = {
        "candidates_passed": 0,
        "candidates_would_block_d": 0,
        "vetoed_window_recv_within_h_plus_defer": 0,
        "close_vacuum_defers": 0,
        "basis_harvest_triggers": 0,
        "basis_harvest_bounces": 0,
        "basis_harvest_defers": 0,
        "basis_harvest_confirm_skips": 0,
        "basis_harvest_cooldown_skips": 0,
        "skip_dex_oi_cap": 0,
        "skip_dex_oi_cap_unavailable": 0,
        "skip_oi_missing": 0,
        "skip_low_oi": 0,
        "skip_predicted_rate_missing": 0,
        "skip_low_predicted_carry": 0,
        "skip_low_edge_cost_ratio": 0,
        "funding_interval_mismatch_adjustments": 0,
        "funding_r8_fallback_settlements": 0,
        "skip_live_rate_missing": 0,
        "skip_low_live_carry": 0,
        "skip_extreme_leg_funding": 0,
        "skip_price_range_exceeded": 0,
        "skip_price_range_warmup": 0,
        "dex_spread_observed_fused": 0,
        "dex_spread_prior_fused": 0,
        "basis_harvest_timeout_reverts": 0,
    }

    live_quotes: dict[str, tuple[float, float, float]] = {}
    live_mids: dict[str, tuple[float, float]] = {}
    observed_spreads = ObservedSpreadCache()
    observed_ticks: dict[str, Decimal] = {}
    synthetic_fused_iids: set[str] = set()
    last_leg_info: dict[tuple[str, str], LegMarketInfo] = {}
    leg_last_settled_ns: dict[tuple[str, str], int] = {}
    leg_observed_step_h: dict[tuple[str, str], tuple[int, int]] = {}
    latest_snapshot: dict[str, dict[str, LegMarketInfo]] | None = None
    active_positions: dict[str, _SimPosition] = {}
    closed_positions: list[tuple[_SimPosition, int]] = []
    closed_trades: list[dict[str, Any]] = []
    aborted_entries = 0
    halted_reason: str | None = None
    daily_pnl_by_day: dict[str, Decimal] = {}
    cooldown_until_by_sym: dict[str, int] = {}

    maker_orders_submitted = 0
    maker_orders_filled = 0
    maker_open_submitted = 0
    maker_open_filled = 0
    maker_close_submitted = 0
    maker_close_filled = 0
    taker_orders_submitted = 0
    all_fills_maker_fee_usd = Decimal("0")
    all_fills_taker_fee_usd = Decimal("0")
    pos_seq = 0
    last_basis_check_s = -1
    last_fast_check_s = -1
    last_maker_poll_s = -1
    last_slow_ts = -1

    def _fresh_bbo(iid: str, now_f: float) -> tuple[float, float] | None:
        q = live_quotes.get(iid)
        if q is None:
            return None
        if now_f - q[2] > float(runtime.quote_stale_secs):
            live_quotes.pop(iid, None)
            return None
        return q[0], q[1]

    mid_max_age = max(float(runtime.quote_stale_secs), float(runtime.slow_poll_secs) + 15.0)

    def _fresh_mid(iid: str, now_f: float) -> float | None:
        entry = live_mids.get(iid)
        if entry is None:
            return None
        m, m_ts = entry
        if (now_f - m_ts) <= mid_max_age and m > 0.0:
            return m
        return None

    def _active_fresh_mid_map(now_f: float) -> dict[str, float]:
        mids: dict[str, float] = {}
        for pos in active_positions.values():
            for iid in (pos.iid_long, pos.iid_short):
                if iid not in mids:
                    m = _fresh_mid(iid, now_f)
                    if m is not None:
                        mids[iid] = m
        return mids

    def _book_fill(
        pos: _SimPosition,
        *,
        is_long: bool,
        is_opening: bool,
        is_maker: bool,
        venue: str,
        qty: Decimal,
        px: Decimal,
        ts_s: int,
    ) -> None:
        nonlocal all_fills_maker_fee_usd, all_fills_taker_fee_usd
        if qty <= 0 or px <= 0:
            return
        pos.fill_events.append((int(ts_s), is_long, is_opening, qty))
        if is_opening:
            if is_long:
                pos.long_base_qty += qty
                pos.open_l_qty += qty
                pos.open_l_notional += qty * px
            else:
                pos.short_base_qty += qty
                pos.open_s_qty += qty
                pos.open_s_notional += qty * px
        else:
            if is_long:
                pos.long_base_qty = max(Decimal("0"), pos.long_base_qty - qty)
                pos.close_l_qty += qty
                pos.close_l_notional += qty * px
            else:
                pos.short_base_qty = max(Decimal("0"), pos.short_base_qty - qty)
                pos.close_s_qty += qty
                pos.close_s_notional += qty * px
        bps = maker_fees.get(venue, Decimal("0")) if is_maker else taker_fees.get(venue, Decimal("0"))
        fee_amt = (qty * px * bps) / Decimal("10000")
        pos.fee_usd += fee_amt
        if is_maker:
            pos.maker_fee_usd += fee_amt
            all_fills_maker_fee_usd += fee_amt
        else:
            pos.taker_fee_usd += fee_amt
            all_fills_taker_fee_usd += fee_amt

    def _sim_bbo_spread_bps(bbo: tuple[float, float]) -> Decimal:
        bid_d = Decimal(str(bbo[0]))
        ask_d = Decimal(str(bbo[1]))
        mid_d = Decimal("0.5") * (bid_d + ask_d)
        return ((ask_d - bid_d) / mid_d * Decimal("10000")) if mid_d > 0 else Decimal("0")

    def _is_sim_imbalanced(pos: _SimPosition, now_f: float) -> bool:
        cur_l, cur_s = pos.long_base_qty, pos.short_base_qty
        hi = max(cur_l, cur_s)
        if hi <= 0:
            return False
        if cur_l <= 0 or cur_s <= 0:
            return True
        diff = abs(cur_l - cur_s)
        ref_px = Decimal(
            str(_fresh_mid(pos.iid_long, now_f) or _fresh_mid(pos.iid_short, now_f) or pos.entry_l or pos.entry_s or 0)
        )
        unhedged_usd = diff * ref_px
        return unhedged_usd > risk.max_unhedged_usd or (diff / hi * Decimal("100")) > risk.max_qty_mismatch_pct

    def _vacuum_defer_active(pos: _SimPosition, spread_bps: Decimal, ts_s: int, now_f: float) -> bool:
        if not vacuum_enabled or _is_sim_imbalanced(pos, now_f):
            return False
        if (
            pos.close_vacuum_defer_started_ts is not None
            and (ts_s - pos.close_vacuum_defer_started_ts) >= runtime.close_vacuum_defer_max_secs
        ):
            return False
        if spread_bps <= runtime.max_close_cross_spread_bps:
            return False
        if pos.close_vacuum_defer_started_ts is None:
            pos.close_vacuum_defer_started_ts = ts_s
            diagnostics["close_vacuum_defers"] += 1
        return (ts_s - pos.close_vacuum_defer_started_ts) < runtime.close_vacuum_defer_max_secs

    def _finalize_close(pos: _SimPosition, ts_s: int, reason: str) -> None:
        pos.pending_maker = None
        pos.status = "CLOSED"
        pos.closed_ts = ts_s
        pos.close_reason = reason
        active_positions.pop(pos.position_id, None)
        basis_tracker.clear(pos.position_id)
        inversion_tracker.clear(pos.position_id)
        harvest_debouncer.clear(pos.position_id)

        if reason.startswith(("basis_stop", "carry_inversion", "unhedged")) and risk.stop_loss_cooldown_hours > 0:
            until = ts_s + risk.stop_loss_cooldown_hours * _HOUR_SECS
            cooldown_until_by_sym[pos.symbol] = max(cooldown_until_by_sym.get(pos.symbol, 0), until)
        elif reason.startswith(("margin_guard", "soft_margin_guard")):
            mg_h = risk.stop_loss_cooldown_hours if risk.margin_guard_cooldown_hours is None else risk.margin_guard_cooldown_hours
            if mg_h > 0:
                until = ts_s + mg_h * _HOUR_SECS
                cooldown_until_by_sym[pos.symbol] = max(cooldown_until_by_sym.get(pos.symbol, 0), until)
        elif reason == "basis_harvest" and effective_policy.basis_harvest_reentry_cooldown_mins > 0:
            until = ts_s + effective_policy.basis_harvest_reentry_cooldown_mins * 60
            cooldown_until_by_sym[pos.symbol] = max(cooldown_until_by_sym.get(pos.symbol, 0), until)

        cost_l = (pos.open_l_notional / pos.open_l_qty) if pos.open_l_qty > 0 else Decimal(str(pos.entry_l))
        cost_s = (pos.open_s_notional / pos.open_s_qty) if pos.open_s_qty > 0 else Decimal(str(pos.entry_s))
        price_pnl = Decimal("0")
        if pos.close_l_qty > 0:
            price_pnl += pos.close_l_notional - pos.close_l_qty * cost_l
        if pos.close_s_qty > 0:
            price_pnl += pos.close_s_qty * cost_s - pos.close_s_notional
        price_q = _q4(price_pnl)
        funding_q = _q4(pos.funding_pnl_usd)
        fee_q = _q4(pos.fee_usd)
        net_q = _q4(price_q + funding_q - fee_q)

        day = _utc_day(ts_s)
        daily_pnl_by_day[day] = daily_pnl_by_day.get(day, Decimal("0")) + net_q

        closed_trades.append(
            {
                "position_id": pos.position_id,
                "symbol": pos.symbol,
                "long_venue": pos.long_venue,
                "short_venue": pos.short_venue,
                "opened_ts": pos.opened_ts,
                "closed_ts": ts_s,
                "hold_hours": round((ts_s - pos.opened_ts) / 3600.0, 2),
                "entry_basis_bps": round(pos.entry_basis_bps, 4),
                "entry_gross_usd": str(_q4(pos.open_l_notional + pos.open_s_notional)),
                "price_pnl_usd": str(price_q),
                "funding_pnl_usd": str(funding_q),
                "fee_usd": str(fee_q),
                "maker_fee_usd": str(_q4(pos.maker_fee_usd)),
                "taker_fee_usd": str(_q4(pos.taker_fee_usd)),
                "net_pnl_usd": str(net_q),
                "close_reason": reason,
                "entry_pay_leg_cr_bps_h": pos.entry_pay_leg_cr_bps_h,
                "entry_c_live_bps_h": pos.entry_c_live_bps_h,
                "entry_would_block_d": pos.entry_would_block_d,
                "funding_interval_adjustments": pos.funding_interval_adjustments,
                "funding_r8_fallback_count": pos.funding_r8_fallback_count,
                "funding_used_r8_fallback": pos.funding_r8_fallback_count > 0,
            }
        )
        closed_positions.append((pos, len(closed_trades) - 1))

    def _emergency_close(pos: _SimPosition, ts_s: int, reason: str, now_f: float) -> None:
        nonlocal taker_orders_submitted
        pos.pending_maker = None
        pos.status = "CLOSING"
        bbo_l = _fresh_bbo(pos.iid_long, now_f)
        bbo_s = _fresh_bbo(pos.iid_short, now_f)
        ml = _fresh_mid(pos.iid_long, now_f) if (pos.long_base_qty > 0 and not bbo_l) else None
        ms = _fresh_mid(pos.iid_short, now_f) if (pos.short_base_qty > 0 and not bbo_s) else None
        if pos.long_base_qty > 0:
            px_l = Decimal(str(bbo_l[0] if bbo_l else (ml if ml is not None else pos.entry_l)))
            _book_fill(
                pos,
                is_long=True,
                is_opening=False,
                is_maker=False,
                venue=pos.long_venue,
                qty=pos.long_base_qty,
                px=px_l,
                ts_s=ts_s,
            )
            taker_orders_submitted += 1
        if pos.short_base_qty > 0:
            px_s = Decimal(str(bbo_s[1] if bbo_s else (ms if ms is not None else pos.entry_s)))
            _book_fill(
                pos,
                is_long=False,
                is_opening=False,
                is_maker=False,
                venue=pos.short_venue,
                qty=pos.short_base_qty,
                px=px_s,
                ts_s=ts_s,
            )
            taker_orders_submitted += 1
        _finalize_close(pos, ts_s, reason)

    def _effective_maker_patience(*, is_opening: bool, close_reason: str | None) -> tuple[int, int]:
        if is_opening or is_risk_close_reason(close_reason):
            return runtime.maker_requote_secs, runtime.maker_max_attempts
        req_s = (
            runtime.regular_close_maker_requote_secs
            if runtime.regular_close_maker_requote_secs > 0
            else runtime.maker_requote_secs
        )
        max_att = (
            runtime.regular_close_maker_max_attempts
            if runtime.regular_close_maker_max_attempts > 0
            else runtime.maker_max_attempts
        )
        return req_s, max_att

    def _compute_sim_maker_px(
        *,
        is_opening: bool,
        maker_is_long: bool,
        bbo_l: tuple[float, float],
        bbo_s: tuple[float, float],
        mid_l_f: float,
        mid_s_f: float,
        long_venue: str = "",
        short_venue: str = "",
        maker_iid: str = "",
        entry_min_carry_bps_h: float | None = None,
        entry_tax_bps: float = 0.0,
    ) -> tuple[Decimal, bool]:
        improve_ticks = runtime.maker_price_improve_ticks
        maker_venue = long_venue if maker_is_long else short_venue
        obs_tick = observed_ticks.get(maker_iid) if maker_iid else None
        if maker_is_long:
            maker_side = "BUY" if is_opening else "SELL"
            hedge_mid_f, m_bid, m_ask = mid_s_f, bbo_l[0], bbo_l[1]
        else:
            maker_side = "SELL" if is_opening else "BUY"
            hedge_mid_f, m_bid, m_ask = mid_l_f, bbo_s[0], bbo_s[1]

        px = _anchored_maker_px(
            hedge_mid_f,
            m_bid,
            m_ask,
            maker_side,
            is_opening=is_opening,
            improve_ticks=improve_ticks,
            venue=maker_venue,
            observed_tick=obs_tick,
        )
        if not is_opening:
            return px, True

        sp_l_f = ((bbo_l[1] - bbo_l[0]) / mid_l_f * 1e4) if mid_l_f > 0 else 0.0
        sp_s_f = ((bbo_s[1] - bbo_s[0]) / mid_s_f * 1e4) if mid_s_f > 0 else 0.0

        def _sim_opening_ok(cand_px: Decimal) -> tuple[bool, bool]:
            est_l, est_s = (cand_px, Decimal(str(bbo_s[0]))) if maker_is_long else (Decimal(str(bbo_l[1])), cand_px)
            est_b = _exec_basis_bps_dec(est_l, est_s)
            if est_b > effective_policy.max_entry_basis_bps:
                return False, False
            if est_b < effective_policy.min_exec_basis_bps:
                return False, True
            if (
                effective_policy.entry_min_edge_cost_ratio > Decimal("0")
                and entry_min_carry_bps_h is not None
                and long_venue
                and short_venue
            ):
                _, _, ratio = compute_entry_edge_cost_ratio_parts(
                    long_venue=long_venue,
                    short_venue=short_venue,
                    long_spread_bps=sp_l_f,
                    short_spread_bps=sp_s_f,
                    carry_bps_h=entry_min_carry_bps_h,
                    exec_basis_bps=float(est_b),
                    entry_tax_bps=entry_tax_bps,
                    policy=effective_policy,
                )
                if ratio < float(effective_policy.entry_min_edge_cost_ratio):
                    return False, True
            return True, False

        ok, allow_fallback = _sim_opening_ok(px)
        if not ok and allow_fallback and improve_ticks > 0:
            px_fb = _anchored_maker_px(
                hedge_mid_f,
                m_bid,
                m_ask,
                maker_side,
                is_opening=True,
                improve_ticks=0,
                venue=maker_venue,
                observed_tick=obs_tick,
            )
            ok_fb, _ = _sim_opening_ok(px_fb)
            if ok_fb:
                return px_fb, True
            return px_fb, False
        return px, ok

    def _can_preserve_sim_maker(
        pos: _SimPosition,
        pm: _PendingMakerSlice,
        now_f: float,
        eff_max_att: int,
    ) -> bool:
        expected_status = "OPENING" if pm.is_opening else "CLOSING"
        if (
            not runtime.maker_requote_preserve_queue
            or pos.status != expected_status
            or (pos.slice_attempts + 1) >= eff_max_att
        ):
            return False
        bbo_l = _fresh_bbo(pos.iid_long, now_f)
        bbo_s = _fresh_bbo(pos.iid_short, now_f)
        if bbo_l is None or bbo_s is None:
            return False
        bid_l_dec, ask_l_dec = Decimal(str(bbo_l[0])), Decimal(str(bbo_l[1]))
        bid_s_dec, ask_s_dec = Decimal(str(bbo_s[0])), Decimal(str(bbo_s[1]))
        if bid_l_dec <= 0 or ask_l_dec < bid_l_dec or bid_s_dec <= 0 or ask_s_dec < bid_s_dec:
            return False
        mid_l_dec = (bid_l_dec + ask_l_dec) / Decimal("2")
        mid_s_dec = (bid_s_dec + ask_s_dec) / Decimal("2")
        if mid_l_dec <= 0 or mid_s_dec <= 0:
            return False
        if _choose_maker_is_long(pos.long_venue, pos.short_venue, bbo_l, bbo_s) != pm.maker_side_is_long:
            return False
        if pm.is_opening:
            if latest_snapshot is not None:
                sym_snap = latest_snapshot.get(pos.symbol, {})
                if check_entry_oi_gates(sym_snap.get(pos.long_venue), sym_snap.get(pos.short_venue), effective_policy) is not None:
                    return False
            ratio = mid_s_dec / mid_l_dec
            dev = effective_policy.max_price_ratio_deviation
            if ratio < Decimal("1") - dev or ratio > Decimal("1") + dev:
                return False
            sp_l = (ask_l_dec - bid_l_dec) / mid_l_dec * Decimal("10000")
            sp_s = (ask_s_dec - bid_s_dec) / mid_s_dec * Decimal("10000")
            if sp_l > effective_policy.max_leg_spread_bps or sp_s > effective_policy.max_leg_spread_bps:
                return False
            mid_basis = _exec_basis_bps_dec(mid_l_dec, mid_s_dec)
            if not (effective_policy.min_entry_basis_bps <= mid_basis <= effective_policy.max_entry_basis_bps):
                return False
            if effective_policy.taker_fast_entry_basis_bps > 0:
                taker_b = _exec_basis_bps_dec(ask_l_dec, bid_s_dec)
                if taker_b >= effective_policy.taker_fast_entry_basis_bps:
                    return False
        desired_px, ok = _compute_sim_maker_px(
            is_opening=pm.is_opening,
            maker_is_long=pm.maker_side_is_long,
            bbo_l=bbo_l,
            bbo_s=bbo_s,
            mid_l_f=float(mid_l_dec),
            mid_s_f=float(mid_s_dec),
            long_venue=pos.long_venue,
            short_venue=pos.short_venue,
            maker_iid=pm.maker_iid,
            entry_min_carry_bps_h=pos.entry_min_carry_bps_h,
            entry_tax_bps=pos.entry_tax_bps,
        )
        return ok and desired_px == pm.limit_price

    def _submit_slice(
        pos: _SimPosition,
        *,
        is_opening: bool,
        bbo_l: tuple[float, float] | None,
        bbo_s: tuple[float, float] | None,
        ts_s: int,
        now_f: float | None = None,
    ) -> bool:
        nonlocal maker_orders_submitted, maker_open_submitted, maker_close_submitted, taker_orders_submitted
        now_f_val = float(ts_s) if now_f is None else now_f
        if is_opening:
            if bbo_l is None or bbo_s is None:
                return False
            bid_l_dec = Decimal(str(bbo_l[0]))
            ask_l_dec = Decimal(str(bbo_l[1]))
            bid_s_dec = Decimal(str(bbo_s[0]))
            ask_s_dec = Decimal(str(bbo_s[1]))
            mid_l = (bid_l_dec + ask_l_dec) / Decimal("2")
            mid_s = (bid_s_dec + ask_s_dec) / Decimal("2")
            mid = (mid_l + mid_s) / Decimal("2")
        else:
            if (pos.long_base_qty > 0 and bbo_l is None) or (pos.short_base_qty > 0 and bbo_s is None):
                return False
            mid_l = ((Decimal(str(bbo_l[0])) + Decimal(str(bbo_l[1]))) / Decimal("2")) if bbo_l is not None else Decimal("0")
            mid_s = ((Decimal(str(bbo_s[0])) + Decimal(str(bbo_s[1]))) / Decimal("2")) if bbo_s is not None else Decimal("0")
            if pos.long_base_qty > 0 and pos.short_base_qty > 0:
                mid = (mid_l + mid_s) / Decimal("2")
            elif pos.long_base_qty > 0:
                mid = mid_l
            else:
                mid = mid_s
        if mid <= 0:
            return False

        if is_opening:
            assert bbo_l is not None and bbo_s is not None
            if (
                bid_l_dec <= 0
                or ask_l_dec < bid_l_dec
                or bid_s_dec <= 0
                or ask_s_dec < bid_s_dec
                or mid_l <= 0
                or mid_s <= 0
            ):
                return False
            ratio = mid_s / mid_l
            dev = effective_policy.max_price_ratio_deviation
            if ratio < Decimal("1") - dev or ratio > Decimal("1") + dev:
                return False
            sp_l = (ask_l_dec - bid_l_dec) / mid_l * Decimal("10000")
            sp_s = (ask_s_dec - bid_s_dec) / mid_s * Decimal("10000")
            if sp_l > effective_policy.max_leg_spread_bps or sp_s > effective_policy.max_leg_spread_bps:
                return False
            rem_base = pos.target_base_qty - min(pos.long_base_qty, pos.short_base_qty)
            slice_usd = min(risk.slice_usd, rem_base * mid)
            if slice_usd <= 0:
                pos.status = "OPEN"
                return False
            slice_qty = _q4(slice_usd / mid)
            if slice_qty <= 0:
                return False
            mid_basis = _exec_basis_bps_dec(mid_l, mid_s)
            if mid_basis < effective_policy.min_entry_basis_bps or mid_basis > effective_policy.max_entry_basis_bps:
                return False
            taker_b = _exec_basis_bps_dec(Decimal(str(bbo_l[1])), Decimal(str(bbo_s[0])))
            use_dual_taker = execution_mode == "dual_taker" or (
                effective_policy.taker_fast_entry_basis_bps > 0
                and effective_policy.taker_fast_entry_basis_bps <= taker_b <= effective_policy.max_entry_basis_bps
            )
            if use_dual_taker:
                if taker_b > effective_policy.max_entry_basis_bps:
                    return False
                _book_fill(
                    pos, is_long=True, is_opening=True, is_maker=False,
                    venue=pos.long_venue, qty=slice_qty, px=Decimal(str(bbo_l[1])), ts_s=ts_s,
                )
                _book_fill(
                    pos, is_long=False, is_opening=True, is_maker=False,
                    venue=pos.short_venue, qty=slice_qty, px=Decimal(str(bbo_s[0])), ts_s=ts_s,
                )
                taker_orders_submitted += 2
                if min(pos.long_base_qty, pos.short_base_qty) >= pos.target_base_qty * Decimal("0.98"):
                    pos.status = "OPEN"
                    pos.slice_attempts = 0
                return True
        else:
            rem_base = max(pos.long_base_qty, pos.short_base_qty)
            if rem_base <= 0:
                _finalize_close(pos, ts_s, pos.close_reason or "carry_decay")
                return False
            imbalanced = _is_sim_imbalanced(pos, now_f_val)
            vacuum_expired = (
                vacuum_enabled
                and pos.close_vacuum_defer_started_ts is not None
                and (ts_s - pos.close_vacuum_defer_started_ts) >= runtime.close_vacuum_defer_max_secs
            )
            slice_usd = min(risk.slice_usd, rem_base * mid)
            slice_qty = min(rem_base, _q4(slice_usd / mid)) if rem_base * mid > risk.slice_usd else rem_base
            _, eff_max_att = _effective_maker_patience(is_opening=False, close_reason=pos.close_reason)
            if (
                execution_mode == "dual_taker"
                or pos.slice_attempts >= eff_max_att
                or vacuum_expired
                or imbalanced
            ):
                cross_spreads: list[Decimal] = []
                if pos.long_base_qty > 0 and bbo_l is not None and bbo_l[0] > 0 and bbo_l[1] >= bbo_l[0]:
                    cross_spreads.append(_sim_bbo_spread_bps(bbo_l))
                if pos.short_base_qty > 0 and bbo_s is not None and bbo_s[0] > 0 and bbo_s[1] >= bbo_s[0]:
                    cross_spreads.append(_sim_bbo_spread_bps(bbo_s))
                cross_sp = max(cross_spreads, default=Decimal("0"))
                if _vacuum_defer_active(pos, cross_sp, ts_s, now_f_val):
                    return False
                if pos.long_base_qty > 0:
                    assert bbo_l is not None
                    q_l = min(pos.long_base_qty, slice_qty)
                    _book_fill(
                        pos, is_long=True, is_opening=False, is_maker=False,
                        venue=pos.long_venue, qty=q_l, px=Decimal(str(bbo_l[0])), ts_s=ts_s,
                    )
                    taker_orders_submitted += 1
                if pos.short_base_qty > 0:
                    assert bbo_s is not None
                    q_s = min(pos.short_base_qty, slice_qty)
                    _book_fill(
                        pos, is_long=False, is_opening=False, is_maker=False,
                        venue=pos.short_venue, qty=q_s, px=Decimal(str(bbo_s[1])), ts_s=ts_s,
                    )
                    taker_orders_submitted += 1
                if pos.long_base_qty <= 0 and pos.short_base_qty <= 0:
                    _finalize_close(pos, ts_s, pos.close_reason or "carry_decay")
                return True

        assert bbo_l is not None and bbo_s is not None
        maker_is_long = _choose_maker_is_long(pos.long_venue, pos.short_venue, bbo_l, bbo_s)
        if (not is_opening) and _vacuum_defer_active(
            pos, _sim_bbo_spread_bps(bbo_s if maker_is_long else bbo_l), ts_s, now_f_val
        ):
            return False
        if maker_is_long:
            maker_side = "BUY" if is_opening else "SELL"
            maker_venue, hedge_venue = pos.long_venue, pos.short_venue
            maker_iid, hedge_iid = pos.iid_long, pos.iid_short
            maker_bbo = bbo_l
        else:
            maker_side = "SELL" if is_opening else "BUY"
            maker_venue, hedge_venue = pos.short_venue, pos.long_venue
            maker_iid, hedge_iid = pos.iid_short, pos.iid_long
            maker_bbo = bbo_s
        px, px_ok = _compute_sim_maker_px(
            is_opening=is_opening,
            maker_is_long=maker_is_long,
            bbo_l=bbo_l,
            bbo_s=bbo_s,
            mid_l_f=float(mid_l),
            mid_s_f=float(mid_s),
            long_venue=pos.long_venue,
            short_venue=pos.short_venue,
            maker_iid=maker_iid,
            entry_min_carry_bps_h=pos.entry_min_carry_bps_h,
            entry_tax_bps=pos.entry_tax_bps,
        )
        if not px_ok:
            return False
        ref_bbo_px = (
            min(px, Decimal(str(maker_bbo[0]))) if maker_side == "BUY" else max(px, Decimal(str(maker_bbo[1])))
        )

        pos.pending_maker = _PendingMakerSlice(
            is_opening=is_opening,
            maker_side_is_long=maker_is_long,
            maker_venue=maker_venue,
            hedge_venue=hedge_venue,
            maker_iid=maker_iid,
            hedge_iid=hedge_iid,
            side=maker_side,
            limit_price=px,
            base_qty=slice_qty,
            submitted_ts=ts_s,
            attempts=pos.slice_attempts + 1,
            rest_start_ts=now_f_val,
            ref_bbo_px=ref_bbo_px,
        )
        maker_orders_submitted += 1
        if is_opening:
            maker_open_submitted += 1
        else:
            maker_close_submitted += 1
        return True

    def _advance_position_slices(pos: _SimPosition, ts_s: int, now_f: float) -> None:
        nonlocal aborted_entries
        if pos.pending_maker is not None or halted_reason is not None:
            return
        bbo_l = _fresh_bbo(pos.iid_long, now_f)
        bbo_s = _fresh_bbo(pos.iid_short, now_f)
        if pos.status == "OPENING":
            if pos.slice_attempts >= runtime.maker_max_attempts:
                if pos.long_base_qty <= 0 and pos.short_base_qty <= 0:
                    active_positions.pop(pos.position_id, None)
                    aborted_entries += 1
                else:
                    pos.status = "OPEN"
                    pos.slice_attempts = 0
                return
            if latest_snapshot is not None and not _is_sim_imbalanced(pos, now_f):
                sym_snap = latest_snapshot.get(pos.symbol, {})
                oi_gate_err = check_entry_oi_gates(
                    sym_snap.get(pos.long_venue),
                    sym_snap.get(pos.short_venue),
                    effective_policy,
                )
                if oi_gate_err is not None:
                    if pos.long_base_qty <= 0 and pos.short_base_qty <= 0:
                        active_positions.pop(pos.position_id, None)
                        aborted_entries += 1
                    elif pos.long_base_qty > 0 and pos.short_base_qty > 0:
                        pos.status = "OPEN"
                        pos.slice_attempts = 0
                    return
            if bbo_l is None or bbo_s is None:
                return
            if not _submit_slice(pos, is_opening=True, bbo_l=bbo_l, bbo_s=bbo_s, ts_s=ts_s, now_f=now_f):
                pos.slice_attempts += 1
                if pos.slice_attempts >= runtime.maker_max_attempts:
                    if pos.long_base_qty <= 0 and pos.short_base_qty <= 0:
                        active_positions.pop(pos.position_id, None)
                        aborted_entries += 1
                    else:
                        pos.status = "OPEN"
                        pos.slice_attempts = 0
        elif pos.status == "CLOSING":
            if pos.long_base_qty <= 0 and pos.short_base_qty <= 0:
                _finalize_close(pos, ts_s, pos.close_reason or "carry_decay")
                return
            if _maybe_abort_basis_harvest_bounce(pos, ts_s, now_f, latest_snapshot):
                return
            imbalanced_now = _is_sim_imbalanced(pos, now_f)
            vacuum_expired = (
                vacuum_enabled
                and pos.close_vacuum_defer_started_ts is not None
                and (ts_s - pos.close_vacuum_defer_started_ts) >= runtime.close_vacuum_defer_max_secs
            )
            _, eff_max_att = _effective_maker_patience(is_opening=False, close_reason=pos.close_reason)
            is_balanced_basis_harvest = (
                (pos.close_reason or "").strip().lower() == "basis_harvest"
                and not is_risk_close_reason(pos.close_reason)
                and not imbalanced_now
                and pos.long_base_qty > 0
                and pos.short_base_qty > 0
            )
            if (
                is_balanced_basis_harvest
                and runtime.basis_harvest_maker_timeout_revert
                and pos.slice_attempts >= eff_max_att
                and not vacuum_expired
            ):
                _revert_basis_harvest_to_open(pos, count_bounce=False, ts_s=ts_s, is_timeout_revert=True)
                return
            missing_leg_bbo = (pos.long_base_qty > 0 and bbo_l is None) or (pos.short_base_qty > 0 and bbo_s is None)
            if missing_leg_bbo:
                if vacuum_enabled and not imbalanced_now and not vacuum_expired:
                    if pos.close_vacuum_defer_started_ts is None:
                        pos.close_vacuum_defer_started_ts = ts_s
                        diagnostics["close_vacuum_defers"] += 1
                    return
                if (
                    execution_mode == "dual_taker"
                    or pos.slice_attempts >= eff_max_att
                    or vacuum_expired
                    or imbalanced_now
                ):
                    ml = _fresh_mid(pos.iid_long, now_f)
                    ms = _fresh_mid(pos.iid_short, now_f)
                    if pos.long_base_qty > 0 and bbo_l is None and ml and ml > 0:
                        bbo_l = (ml, ml)
                    if pos.short_base_qty > 0 and bbo_s is None and ms and ms > 0:
                        bbo_s = (ms, ms)
                if (pos.long_base_qty > 0 and bbo_l is None) or (pos.short_base_qty > 0 and bbo_s is None):
                    return
            _submit_slice(pos, is_opening=False, bbo_l=bbo_l, bbo_s=bbo_s, ts_s=ts_s, now_f=now_f)

    def _start_closing(pos: _SimPosition, ts_s: int, reason: str, now_f: float) -> None:
        if pos.status != "CLOSING":
            if pos.pending_maker is not None and pos.pending_maker.is_opening:
                pos.pending_maker = None
            pos.status = "CLOSING"
            pos.close_reason = reason
            pos.slice_attempts = 0
            pos.close_vacuum_defer_started_ts = None
            pos.exit_defer_target_ts = None
        elif close_reason_priority(reason) > close_reason_priority(pos.close_reason):
            pos.close_reason = reason
        if pos.pending_maker is None:
            _advance_position_slices(pos, ts_s, now_f)

    def _poll_pending_makers_1s(ts_s: int, now_f: float) -> None:
        """Mirror runtime _on_fast_risk_timer -> poll_active_orders closing-vacuum, deadline & timeout checks at 1s cadence."""
        if maker_min_rest_secs > 0:
            _check_pending_makers(ts_s, now_f)
        for pos in list(active_positions.values()):
            pm = pos.pending_maker
            if pm is None:
                continue
            eff_req_s, eff_max_att = _effective_maker_patience(
                is_opening=pm.is_opening,
                close_reason=pos.close_reason,
            )
            if (not pm.is_opening) and vacuum_enabled:
                expired_c = (
                    pos.close_vacuum_defer_started_ts is not None
                    and (ts_s - pos.close_vacuum_defer_started_ts) >= runtime.close_vacuum_defer_max_secs
                )
                if expired_c:
                    pos.pending_maker = None
                    _advance_position_slices(pos, ts_s, now_f)
                    continue
                q_h = _fresh_bbo(pm.hedge_iid, now_f)
                if q_h is not None and _vacuum_defer_active(pos, _sim_bbo_spread_bps(q_h), ts_s, now_f):
                    pos.pending_maker = None
                    continue
            risk_budget_exhausted = (
                not pm.is_opening
                and is_risk_close_reason(pos.close_reason)
                and pos.slice_attempts >= eff_max_att
            )
            timed_out_now = (ts_s - pm.submitted_ts) >= eff_req_s
            if not risk_budget_exhausted and timed_out_now:
                if _can_preserve_sim_maker(pos, pm, now_f, eff_max_att):
                    pos.slice_attempts += 1
                    pm.submitted_ts = ts_s
                    pm.attempts += 1
                    continue
            if risk_budget_exhausted or timed_out_now:
                pos.pending_maker = None
                pos.slice_attempts += 1
                _advance_position_slices(pos, ts_s, now_f)

    def _check_pending_makers(ts_s: int, now_f: float, trigger_iid: str | None = None) -> None:
        nonlocal maker_orders_filled, maker_open_filled, maker_close_filled, taker_orders_submitted, aborted_entries
        cross_frac = float(maker_fill_cross_bps) / 1e4
        for pos in list(active_positions.values()):
            pm = pos.pending_maker
            if pm is None:
                continue
            if trigger_iid is None or trigger_iid == pm.maker_iid:
                q_m = _fresh_bbo(pm.maker_iid, now_f)
                if q_m is not None:
                    bid_f, ask_f = q_m
                    px_f = float(pm.limit_price)
                    ref_f = float(pm.ref_bbo_px) if pm.ref_bbo_px is not None else px_f
                    if pm.side == "BUY":
                        if bid_f >= px_f:
                            pm.ref_bbo_px = pm.limit_price
                            ref_f = px_f
                        thresh_ask = px_f * (1.0 - cross_frac)
                        thresh_bid = ref_f * (1.0 - cross_frac)
                        crossed = (
                            (ask_f <= thresh_ask or bid_f < thresh_bid)
                            if cross_frac > 0.0
                            else (ask_f <= px_f or bid_f < ref_f)
                        )
                    else:
                        if ask_f <= px_f:
                            pm.ref_bbo_px = pm.limit_price
                            ref_f = px_f
                        thresh_bid = px_f * (1.0 + cross_frac)
                        thresh_ask = ref_f * (1.0 + cross_frac)
                        crossed = (
                            (bid_f >= thresh_bid or ask_f > thresh_ask)
                            if cross_frac > 0.0
                            else (bid_f >= px_f or ask_f > ref_f)
                        )
                    if crossed and maker_min_rest_secs > 0:
                        if (now_f - pm.rest_start_ts) < float(maker_min_rest_secs):
                            crossed = False
                    if crossed:
                        maker_orders_filled += 1
                        if pm.is_opening:
                            maker_open_filled += 1
                        else:
                            maker_close_filled += 1
                        _book_fill(
                            pos,
                            is_long=pm.maker_side_is_long,
                            is_opening=pm.is_opening,
                            is_maker=True,
                            venue=pm.maker_venue,
                            qty=pm.base_qty,
                            px=pm.limit_price,
                            ts_s=ts_s,
                        )
                        hedge_bbo = _fresh_bbo(pm.hedge_iid, now_f)
                        if hedge_bbo is not None:
                            hedge_is_long = not pm.maker_side_is_long
                            hedge_side_buy = hedge_is_long if pm.is_opening else (not hedge_is_long)
                            hedge_px = Decimal(str(hedge_bbo[1] if hedge_side_buy else hedge_bbo[0]))
                        else:
                            m_h = _fresh_mid(pm.hedge_iid, now_f)
                            fb = pos.entry_s if pm.maker_side_is_long else pos.entry_l
                            hedge_px = Decimal(str(m_h if m_h is not None else fb))
                        _book_fill(
                            pos,
                            is_long=not pm.maker_side_is_long,
                            is_opening=pm.is_opening,
                            is_maker=False,
                            venue=pm.hedge_venue,
                            qty=pm.base_qty,
                            px=hedge_px,
                            ts_s=ts_s,
                        )
                        taker_orders_submitted += 1
                        pos.pending_maker = None
                        pos.slice_attempts = 0
                        if pm.is_opening:
                            if min(pos.long_base_qty, pos.short_base_qty) >= pos.target_base_qty * Decimal("0.98"):
                                pos.status = "OPEN"
                            else:
                                _advance_position_slices(pos, ts_s, now_f)
                        else:
                            if pos.long_base_qty <= 0 and pos.short_base_qty <= 0:
                                _finalize_close(pos, ts_s, pos.close_reason or "carry_decay")
                            else:
                                _advance_position_slices(pos, ts_s, now_f)
                        continue

    def _sim_leg_qty_at_ts(pos: _SimPosition, *, is_long: bool, at_ts: int) -> Decimal:
        if at_ts <= pos.opened_ts:
            return Decimal("0")
        if pos.status == "CLOSED" and (pos.closed_ts is None or at_ts > pos.closed_ts):
            return Decimal("0")
        qty = pos.long_base_qty if is_long else pos.short_base_qty
        for fill_ts, ev_is_long, ev_is_opening, ev_qty in pos.fill_events:
            if ev_is_long != is_long or fill_ts < at_ts:
                continue
            if not ev_is_opening:
                qty += ev_qty
            else:
                qty -= ev_qty
        return max(Decimal("0"), qty)

    def _accrue_funding_for_pos(
        pos: _SimPosition,
        snapshot: Mapping[str, Mapping[str, LegMarketInfo]],
        ts_s: int,
        *,
        trade_idx: int | None = None,
        flush_pending: bool = False,
    ) -> None:
        if pos.status == "CLOSED":
            if pos.closed_ts is None:
                return
            max_settle_ts = min(ts_s, pos.closed_ts)
        else:
            max_settle_ts = ts_s
        if max_settle_ts <= pos.opened_ts:
            return

        def _book_one_settlement(
            *,
            venue: str,
            settle_ts: int,
            is_long: bool,
            rate_bps_h: float,
            reported_iv_h: int,
            mark_px: float,
            used_r8_fallback: bool,
            back_step_h: int | None,
            fwd_step_h: int | None,
            prior_obs_step_h: int | None,
        ) -> tuple[int, bool]:
            eff_iv_h, adjusted = _resolve_effective_settle_interval_h(
                reported_iv_h=reported_iv_h,
                back_step_h=back_step_h,
                fwd_step_h=fwd_step_h,
                prior_obs_step_h=prior_obs_step_h,
            )
            key = (venue, settle_ts)
            if key in pos.settled_keys or not (pos.opened_ts < settle_ts <= max_settle_ts):
                return eff_iv_h, adjusted
            qty = _sim_leg_qty_at_ts(pos, is_long=is_long, at_ts=settle_ts)
            if qty <= 0:
                return eff_iv_h, adjusted
            pos.settled_keys.add(key)
            if adjusted:
                pos.funding_interval_adjustments += 1
                diagnostics["funding_interval_mismatch_adjustments"] += 1
            if used_r8_fallback:
                pos.funding_r8_fallback_count += 1
                diagnostics["funding_r8_fallback_settlements"] += 1
            rate_bps = float(rate_bps_h) * float(eff_iv_h)
            raw = (Decimal(str(rate_bps)) / Decimal("10000")) * qty * Decimal(str(mark_px))
            pos.funding_pnl_usd += _q4(-raw if is_long else raw)
            return eff_iv_h, adjusted

        legs = (
            ("LONG", pos.long_venue, True, pos.iid_long, pos.entry_l),
            ("SHORT", pos.short_venue, False, pos.iid_short, pos.entry_s),
        )
        for _side_name, venue, is_long, iid, entry_px in legs:
            cur_leg = snapshot.get(pos.symbol, {}).get(venue)
            prev_leg = last_leg_info.get((venue, pos.symbol))
            leg_key = (venue, pos.symbol)
            live_mid = live_mids.get(iid, (0.0, 0.0))[0]
            mark_px = (
                cur_leg.mark_price
                if (cur_leg is not None and cur_leg.mark_price > 0)
                else (
                    prev_leg.mark_price
                    if (prev_leg is not None and prev_leg.mark_price > 0)
                    else (live_mid if live_mid > 0 else entry_px)
                )
            )
            if mark_px <= 0:
                continue

            cur_ns = int(cur_leg.next_settle_ts) if cur_leg is not None else 0
            prior_obs = leg_observed_step_h.get(leg_key)

            for p_key in sorted(k for k in pos.pending_settlements if k[0] == venue):
                pend = pos.pending_settlements[p_key]
                still_waiting = (
                    (not flush_pending)
                    and cur_leg is not None
                    and cur_ns == pend.settle_ts
                    and 0 <= (ts_s - pend.settle_ts) < _HOUR_SECS
                )
                if still_waiting:
                    continue
                pos.pending_settlements.pop(p_key, None)
                p_back_h = (
                    _valid_step_hours(pend.settle_ts - pend.prev_settled_ns)
                    if pend.prev_settled_ns is not None
                    else None
                )
                p_fwd_h = (
                    _valid_step_hours(cur_ns - pend.settle_ts)
                    if (
                        cur_leg is not None
                        and cur_ns > pend.settle_ts
                        and cur_ns > ts_s
                        and pend.settle_ts <= ts_s < pend.settle_ts + _HOUR_SECS
                    )
                    else None
                )
                p_prior_h = (
                    prior_obs[0]
                    if (prior_obs is not None and prior_obs[1] == max(1, int(pend.reported_iv_h)))
                    else None
                )
                _book_one_settlement(
                    venue=venue,
                    settle_ts=pend.settle_ts,
                    is_long=pend.is_long,
                    rate_bps_h=pend.rate_bps_h,
                    reported_iv_h=pend.reported_iv_h,
                    mark_px=pend.mark_px,
                    used_r8_fallback=pend.used_r8_fallback,
                    back_step_h=p_back_h,
                    fwd_step_h=p_fwd_h,
                    prior_obs_step_h=p_prior_h,
                )

            if prev_leg is not None and prev_leg.next_settle_ts > 0:
                p_rate = prev_leg.current_rate_bps_h if prev_leg.current_rate_bps_h is not None else prev_leg.r8_bps_h
                if p_rate is not None:
                    p_used_r8 = prev_leg.current_rate_bps_h is None
                    p_rep_iv = max(1, int(prev_leg.interval_h))
                    p_prior_h = prior_obs[0] if (prior_obs is not None and prior_obs[1] == p_rep_iv) else None
                    prev_settled_ns_now = (
                        leg_last_settled_ns.get(leg_key)
                        if (ts_s - prev_leg.fetched_ts) < _HOUR_SECS
                        else None
                    )
                    first_t = int(prev_leg.next_settle_ts)
                    t_settle = first_t
                    step_s = p_rep_iv * _HOUR_SECS
                    while t_settle <= max_settle_ts and (cur_ns <= 0 or t_settle < cur_ns or t_settle == cur_ns):
                        if (
                            (not flush_pending)
                            and cur_leg is not None
                            and cur_ns == t_settle
                            and 0 <= (ts_s - t_settle) < _HOUR_SECS
                        ):
                            key = (venue, t_settle)
                            if (
                                pos.opened_ts < t_settle <= max_settle_ts
                                and key not in pos.settled_keys
                                and key not in pos.pending_settlements
                                and _sim_leg_qty_at_ts(pos, is_long=is_long, at_ts=t_settle) > 0
                            ):
                                p_mark = prev_leg.mark_price if prev_leg.mark_price > 0 else mark_px
                                pos.pending_settlements[key] = _PendingSettlement(
                                    venue=venue,
                                    settle_ts=t_settle,
                                    is_long=is_long,
                                    rate_bps_h=float(p_rate),
                                    reported_iv_h=p_rep_iv,
                                    mark_px=float(p_mark),
                                    used_r8_fallback=p_used_r8,
                                    prev_settled_ns=(
                                        prev_settled_ns_now if t_settle == first_t else (t_settle - step_s)
                                    ),
                                )
                            break
                        if t_settle == first_t:
                            b_step = (
                                _valid_step_hours(t_settle - prev_settled_ns_now)
                                if prev_settled_ns_now is not None
                                else None
                            )
                            f_step = (
                                _valid_step_hours(cur_ns - t_settle)
                                if (
                                    cur_leg is not None
                                    and cur_ns > t_settle
                                    and cur_ns > ts_s
                                    and t_settle <= ts_s < t_settle + _HOUR_SECS
                                )
                                else None
                            )
                        else:
                            b_step = None
                            f_step = None
                        eff_iv_h, _adj = _book_one_settlement(
                            venue=venue,
                            settle_ts=t_settle,
                            is_long=is_long,
                            rate_bps_h=float(p_rate),
                            reported_iv_h=p_rep_iv,
                            mark_px=float(mark_px),
                            used_r8_fallback=p_used_r8,
                            back_step_h=b_step,
                            fwd_step_h=f_step,
                            prior_obs_step_h=p_prior_h,
                        )
                        step_s = max(1, eff_iv_h) * _HOUR_SECS
                        t_settle += step_s

            if (
                cur_leg is not None
                and cur_leg.next_settle_ts > 0
                and pos.opened_ts < cur_leg.next_settle_ts <= max_settle_ts
            ):
                c_ts = int(cur_leg.next_settle_ts)
                c_key = (venue, c_ts)
                if c_key not in pos.settled_keys and c_key not in pos.pending_settlements:
                    c_rate = cur_leg.current_rate_bps_h if cur_leg.current_rate_bps_h is not None else cur_leg.r8_bps_h
                    if c_rate is not None:
                        c_used_r8 = cur_leg.current_rate_bps_h is None
                        c_rep_iv = max(1, int(cur_leg.interval_h))
                        c_prev_settled = (
                            leg_last_settled_ns.get(leg_key)
                            if (prev_leg is None or (ts_s - prev_leg.fetched_ts) < _HOUR_SECS)
                            else None
                        )
                        if (not flush_pending) and 0 <= (ts_s - c_ts) < _HOUR_SECS:
                            if _sim_leg_qty_at_ts(pos, is_long=is_long, at_ts=c_ts) > 0:
                                pos.pending_settlements[c_key] = _PendingSettlement(
                                    venue=venue,
                                    settle_ts=c_ts,
                                    is_long=is_long,
                                    rate_bps_h=float(c_rate),
                                    reported_iv_h=c_rep_iv,
                                    mark_px=float(mark_px),
                                    used_r8_fallback=c_used_r8,
                                    prev_settled_ns=c_prev_settled,
                                )
                        else:
                            c_back_h = (
                                _valid_step_hours(c_ts - c_prev_settled)
                                if c_prev_settled is not None
                                else None
                            )
                            c_prior_h = (
                                prior_obs[0]
                                if (prior_obs is not None and prior_obs[1] == c_rep_iv)
                                else None
                            )
                            _book_one_settlement(
                                venue=venue,
                                settle_ts=c_ts,
                                is_long=is_long,
                                rate_bps_h=float(c_rate),
                                reported_iv_h=c_rep_iv,
                                mark_px=float(mark_px),
                                used_r8_fallback=c_used_r8,
                                back_step_h=c_back_h,
                                fwd_step_h=None,
                                prior_obs_step_h=c_prior_h,
                            )

        if trade_idx is not None and pos.closed_ts is not None:
            trade = closed_trades[trade_idx]
            new_funding_q = _q4(pos.funding_pnl_usd)
            old_net_q = Decimal(str(trade["net_pnl_usd"]))
            price_q = Decimal(str(trade["price_pnl_usd"]))
            fee_q = Decimal(str(trade["fee_usd"]))
            new_net_q = _q4(price_q + new_funding_q - fee_q)
            if str(new_funding_q) != trade["funding_pnl_usd"] or new_net_q != old_net_q:
                net_delta = _q4(new_net_q - old_net_q)
                trade["funding_pnl_usd"] = str(new_funding_q)
                trade["net_pnl_usd"] = str(new_net_q)
                day = _utc_day(pos.closed_ts)
                daily_pnl_by_day[day] = daily_pnl_by_day.get(day, Decimal("0")) + net_delta
            trade["funding_interval_adjustments"] = pos.funding_interval_adjustments
            trade["funding_r8_fallback_count"] = pos.funding_r8_fallback_count
            trade["funding_used_r8_fallback"] = pos.funding_r8_fallback_count > 0

    def _accrue_funding_for_slow(snapshot: Mapping[str, Mapping[str, LegMarketInfo]], ts_s: int) -> None:
        for pos in list(active_positions.values()):
            _accrue_funding_for_pos(pos, snapshot, ts_s)
        for c_pos, c_idx in closed_positions:
            _accrue_funding_for_pos(c_pos, snapshot, ts_s, trade_idx=c_idx)

        for sym, vmap in snapshot.items():
            for venue, leg in vmap.items():
                leg_key = (venue, sym)
                prev_leg = last_leg_info.get(leg_key)
                if prev_leg is not None:
                    prev_ns = int(prev_leg.next_settle_ts or 0)
                    cur_ns = int(leg.next_settle_ts or 0)
                    cur_iv = max(1, int(leg.interval_h))
                    if (ts_s - prev_leg.fetched_ts) >= _HOUR_SECS:
                        leg_last_settled_ns.pop(leg_key, None)
                    if prev_ns > 0 and prev_ns <= ts_s < prev_ns + _HOUR_SECS and cur_ns > ts_s and cur_ns > prev_ns:
                        leg_last_settled_ns[leg_key] = prev_ns
                        step_h = _valid_step_hours(cur_ns - prev_ns)
                        if step_h is not None:
                            leg_observed_step_h[leg_key] = (step_h, cur_iv)
                    elif prev_ns > ts_s and cur_ns > prev_ns:
                        leg_last_settled_ns.pop(leg_key, None)
                    if prev_leg.interval_h != leg.interval_h:
                        cached_obs = leg_observed_step_h.get(leg_key)
                        if cached_obs is not None and cached_obs[1] != cur_iv:
                            leg_observed_step_h.pop(leg_key, None)
                last_leg_info[leg_key] = leg

    def _next_maker_due_ts() -> int | None:
        earliest: int | None = None
        for pos in active_positions.values():
            pm = pos.pending_maker
            if pm is None:
                continue
            eff_req_s, _ = _effective_maker_patience(
                is_opening=pm.is_opening,
                close_reason=pos.close_reason,
            )
            due = pm.submitted_ts + eff_req_s
            if (
                maker_min_rest_secs > 0
                and (float(last_maker_poll_s) - pm.rest_start_ts) < float(maker_min_rest_secs)
            ):
                rest_due = int(math.ceil(pm.rest_start_ts + float(maker_min_rest_secs)))
                if rest_due > last_maker_poll_s:
                    due = min(due, rest_due)
            if (not pm.is_opening) and vacuum_enabled and pos.close_vacuum_defer_started_ts is not None:
                due = min(due, pos.close_vacuum_defer_started_ts + runtime.close_vacuum_defer_max_secs)
            if earliest is None or due < earliest:
                earliest = due
        return earliest

    def _advance_maker_timers_before(ts_s: int) -> None:
        nonlocal last_maker_poll_s
        step = max(1, int(runtime.fast_risk_poll_secs))
        if last_maker_poll_s >= 0 and (ts_s - last_maker_poll_s) >= step:
            if _next_maker_due_ts() is not None:
                t_first = last_maker_poll_s + step
                if t_first <= ts_s:
                    _poll_pending_makers_1s(t_first, float(t_first))
                    last_maker_poll_s = t_first
            for _ in range(32):
                due = _next_maker_due_ts()
                if due is None or due > ts_s:
                    break
                t_tick = max(last_maker_poll_s + step, due)
                if t_tick > ts_s:
                    break
                _poll_pending_makers_1s(t_tick, float(t_tick))
                last_maker_poll_s = t_tick
            last_maker_poll_s = max(last_maker_poll_s, ts_s - step)

    def _fresh_slow_legs(
        pos: _SimPosition,
        snap_now: Mapping[str, Mapping[str, LegMarketInfo]] | None,
        ts_s: int,
    ) -> tuple[LegMarketInfo | None, LegMarketInfo | None]:
        if snap_now is None:
            return None, None
        max_slow_age_s = max(2 * runtime.slow_poll_secs, 180)
        vmap = snap_now.get(pos.symbol, {})
        raw_l = vmap.get(pos.long_venue)
        raw_s = vmap.get(pos.short_venue)
        ll = raw_l if (raw_l is not None and (raw_l.fetched_ts <= 0 or (ts_s - raw_l.fetched_ts) <= max_slow_age_s)) else None
        ls = raw_s if (raw_s is not None and (raw_s.fetched_ts <= 0 or (ts_s - raw_s.fetched_ts) <= max_slow_age_s)) else None
        return ll, ls

    def _revert_basis_harvest_to_open(
        pos: _SimPosition,
        *,
        count_bounce: bool,
        ts_s: int,
        is_timeout_revert: bool = False,
    ) -> None:
        pos.pending_maker = None
        pos.status = "OPEN"
        pos.close_reason = None
        pos.slice_attempts = 0
        pos.close_vacuum_defer_started_ts = None
        pos.exit_defer_target_ts = None
        if is_timeout_revert:
            diagnostics["basis_harvest_timeout_reverts"] += 1
            harvest_debouncer.record_bounce(pos.position_id, ts_s)
        elif count_bounce:
            diagnostics["basis_harvest_bounces"] += 1
            harvest_debouncer.record_bounce(pos.position_id, ts_s)
        else:
            harvest_debouncer.reset_confirm(pos.position_id)

    def _try_trigger_basis_harvest(pos: _SimPosition, ts_s: int, now_f: float) -> bool:
        confirmed, deb_rsn = harvest_debouncer.observe(
            position_id=pos.position_id,
            eligible=True,
            now_s=ts_s,
        )
        if confirmed:
            diagnostics["basis_harvest_triggers"] += 1
            _start_closing(pos, ts_s, "basis_harvest", now_f)
            return True
        if deb_rsn == "basis_harvest_confirming":
            diagnostics["basis_harvest_confirm_skips"] += 1
        elif deb_rsn == "basis_harvest_bounce_cooldown":
            diagnostics["basis_harvest_cooldown_skips"] += 1
        return False

    def _maybe_abort_basis_harvest_bounce(
        pos: _SimPosition,
        ts_s: int,
        now_f: float,
        snap_now: Mapping[str, Mapping[str, LegMarketInfo]] | None,
    ) -> bool:
        if halted_reason is not None or pos.status != "CLOSING":
            return False
        reason = (pos.close_reason or "").strip().lower()
        if is_risk_close_reason(reason) or reason != "basis_harvest":
            return False
        if pos.long_base_qty <= 0 or pos.short_base_qty <= 0 or _is_sim_imbalanced(pos, now_f):
            return False
        bbo_l = _fresh_bbo(pos.iid_long, now_f)
        bbo_s = _fresh_bbo(pos.iid_short, now_f)
        if bbo_l is None or bbo_s is None:
            _revert_basis_harvest_to_open(pos, count_bounce=False, ts_s=ts_s)
            return True
        if effective_policy.basis_harvest_min_net_bps <= Decimal("0"):
            return False
        entry_exec_basis = _pos_entry_exec_basis_bps(pos)
        rt_fee = effective_policy.fee_pair_rt_bps(pos.long_venue, pos.short_venue)
        net_gain = compute_basis_harvest_net_gain_bps(
            entry_exec_basis_bps=entry_exec_basis,
            long_bbo=bbo_l,
            short_bbo=bbo_s,
            rt_fee_bps=rt_fee,
        )
        if net_gain is None:
            _revert_basis_harvest_to_open(pos, count_bounce=False, ts_s=ts_s)
            return True
        bounced = net_gain < float(effective_policy.basis_harvest_min_net_bps)
        if not bounced and effective_policy.basis_harvest_horizon_h > Decimal("0"):
            ll, ls = _fresh_slow_legs(pos, snap_now, ts_s)
            if ll is not None and ls is not None:
                _, h_rsn = should_exit_basis_harvest(
                    entry_exec_basis_bps=entry_exec_basis,
                    leg_l=ll,
                    leg_s=ls,
                    policy=effective_policy,
                    now_s=ts_s,
                    long_bbo=bbo_l,
                    short_bbo=bbo_s,
                    rt_fee_bps=rt_fee,
                )
                if h_rsn == "carry_opportunity_exceeds_harvest":
                    bounced = True
        if not bounced:
            return False
        _revert_basis_harvest_to_open(pos, count_bounce=True, ts_s=ts_s)
        return True

    def _eval_basis_harvest_positions(
        ts_s: int,
        now_f: float,
        snap_now: Mapping[str, Mapping[str, LegMarketInfo]] | None,
        *,
        allow_open_trigger: bool = True,
    ) -> None:
        if effective_policy.basis_harvest_min_net_bps <= Decimal("0") or halted_reason is not None:
            return
        for pos in list(active_positions.values()):
            if pos.status == "CLOSING" and (pos.close_reason or "").strip().lower() == "basis_harvest":
                _maybe_abort_basis_harvest_bounce(pos, ts_s, now_f, snap_now)
            elif allow_open_trigger and pos.status == "OPEN":
                if pos.long_base_qty <= 0 or pos.short_base_qty <= 0:
                    harvest_debouncer.reset_confirm(pos.position_id)
                    continue
                bbo_l = _fresh_bbo(pos.iid_long, now_f)
                bbo_s = _fresh_bbo(pos.iid_short, now_f)
                if bbo_l is None or bbo_s is None:
                    harvest_debouncer.reset_confirm(pos.position_id)
                    continue
                ll, ls = _fresh_slow_legs(pos, snap_now, ts_s)
                entry_exec_basis = _pos_entry_exec_basis_bps(pos)
                rt_fee = effective_policy.fee_pair_rt_bps(pos.long_venue, pos.short_venue)
                do_h, h_rsn = should_exit_basis_harvest(
                    entry_exec_basis_bps=entry_exec_basis,
                    leg_l=ll,
                    leg_s=ls,
                    policy=effective_policy,
                    now_s=ts_s,
                    long_bbo=bbo_l,
                    short_bbo=bbo_s,
                    rt_fee_bps=rt_fee,
                    pinned_defer_ts=pos.exit_defer_target_ts,
                )
                if (
                    h_rsn == "defer_collect_cex_settlement"
                    and pos.exit_defer_target_ts is None
                    and ll is not None
                    and ls is not None
                ):
                    defer_ts = select_cex_exit_defer_ts(ll, ls, effective_policy, ts_s)
                    if defer_ts is not None:
                        pos.exit_defer_target_ts = defer_ts
                        diagnostics["basis_harvest_defers"] += 1
                if do_h:
                    _try_trigger_basis_harvest(pos, ts_s, now_f)
                else:
                    harvest_debouncer.reset_confirm(pos.position_id)

    def _run_risk_checks(
        ts_s: int,
        now_f: float,
        *,
        allow_harvest_open_trigger: bool = True,
    ) -> None:
        nonlocal halted_reason, last_basis_check_s, last_fast_check_s, last_maker_poll_s
        basis_due = last_basis_check_s < 0 or (ts_s - last_basis_check_s) >= runtime.basis_sample_secs
        fast_due = last_fast_check_s < 0 or (ts_s - last_fast_check_s) >= runtime.fast_risk_poll_secs
        if not basis_due and not fast_due:
            return
        mids = _active_fresh_mid_map(now_f)
        if basis_due:
            last_basis_check_s = ts_s
            for pid, pos in list(active_positions.items()):
                ml = mids.get(pos.iid_long)
                ms = mids.get(pos.iid_short)
                ts_l = live_mids.get(pos.iid_long, (0.0, 0.0))[1]
                ts_s_leg = live_mids.get(pos.iid_short, (0.0, 0.0))[1]
                if ml is not None and ms is not None and ml > 0 and ms > 0:
                    b_now = (ms - ml) / (0.5 * (ml + ms)) * 1e4
                    sample_ts = int(min(ts_l, ts_s_leg))
                else:
                    b_now = None
                    sample_ts = None
                hit, _ = basis_tracker.observe(
                    position_id=pid,
                    entry_basis_bps=pos.entry_basis_bps,
                    basis_now_bps=b_now,
                    now_s=ts_s,
                    sample_ts=sample_ts,
                )
                if hit:
                    reason = f"basis_stop_{risk.basis_persist_mins}m"
                    if risk.basis_stop_via_closing:
                        _start_closing(pos, ts_s, reason, now_f)
                    else:
                        _emergency_close(pos, ts_s, reason, now_f)

        if fast_due:
            last_fast_check_s = ts_s
            if last_maker_poll_s < 0 or (ts_s - last_maker_poll_s) >= runtime.fast_risk_poll_secs:
                _poll_pending_makers_1s(ts_s, now_f)
                last_maker_poll_s = ts_s
            daily_pnl = daily_pnl_by_day.get(_utc_day(ts_s), Decimal("0"))
            quotes_now = {
                iid: q
                for pos in active_positions.values()
                for iid in (pos.iid_long, pos.iid_short)
                if (q := _fresh_bbo(iid, now_f)) is not None
            }
            dec = fast_risk.evaluate(
                positions={pid: pos.as_risk_row() for pid, pos in active_positions.items()},
                live_mids=mids,
                daily_realized_pnl_usd=daily_pnl,
                consecutive_unhedged=0,
                now_s=ts_s,
                live_quotes=quotes_now,
            )
            if dec.halt_system and halted_reason is None:
                halted_reason = dec.halt_reason
            for pid, reason in dec.close_positions:
                pos = active_positions.get(pid)
                if pos is not None:
                    _emergency_close(pos, ts_s, reason, now_f)
            for pid, reason in dec.soft_close_positions:
                pos = active_positions.get(pid)
                if pos is not None:
                    _start_closing(pos, ts_s, reason, now_f)
            _eval_basis_harvest_positions(
                ts_s,
                now_f,
                latest_snapshot,
                allow_open_trigger=allow_harvest_open_trigger,
            )

    def _advance_fast_risk_harvest_before(ts: float, *, include_stale: bool = False) -> None:
        if last_fast_check_s < 0 or not active_positions:
            return
        step = max(1, int(runtime.fast_risk_poll_secs))
        t_due = last_fast_check_s + step
        limit_f = ts
        if not include_stale:
            next_due = _next_maker_due_ts()
            if next_due is not None:
                limit_f = min(ts, float(next_due))
        if float(t_due) >= limit_f:
            return
        harvest_makers = [
            pos
            for pos in active_positions.values()
            if pos.pending_maker is not None
            and pos.status == "CLOSING"
            and (pos.close_reason or "").strip().lower() == "basis_harvest"
        ]
        if not harvest_makers:
            return

        check_times: set[int] = {t_due}
        max_strict_s = int(math.ceil(limit_f)) - 1
        if max_strict_s >= t_due:
            t_last = last_fast_check_s + ((max_strict_s - last_fast_check_s) // step) * step
            if t_last >= t_due and float(t_last) < limit_f:
                check_times.add(t_last)
        if include_stale:
            stale_secs = float(runtime.quote_stale_secs)
            for pos in harvest_makers:
                q_l = live_quotes.get(pos.iid_long)
                q_s = live_quotes.get(pos.iid_short)
                if q_l is not None and q_s is not None:
                    expiry_f = min(q_l[2], q_s[2]) + stale_secs
                    t_stale = int(math.floor(expiry_f)) + 1
                    if t_due < t_stale and float(t_stale) < limit_f:
                        offset = t_stale - last_fast_check_s
                        k = (offset + step - 1) // step
                        t_aligned = last_fast_check_s + k * step
                        if t_due <= t_aligned and float(t_aligned) < limit_f:
                            check_times.add(t_aligned)

        for t_check in sorted(check_times):
            if last_fast_check_s + step > t_check:
                continue
            for pos in list(active_positions.values()):
                if (
                    pos.pending_maker is not None
                    and pos.status == "CLOSING"
                    and (pos.close_reason or "").strip().lower() == "basis_harvest"
                ):
                    _maybe_abort_basis_harvest_bounce(pos, t_check, float(t_check), latest_snapshot)
            _run_risk_checks(t_check, float(t_check), allow_harvest_open_trigger=False)
            if not any(
                pos.pending_maker is not None
                and pos.status == "CLOSING"
                and (pos.close_reason or "").strip().lower() == "basis_harvest"
                for pos in active_positions.values()
            ):
                break

    for ts, kind_order, row in _merged_tape_events(tape_dir, stats):
        ts_s = int(ts)
        _advance_fast_risk_harvest_before(ts, include_stale=False)
        _advance_maker_timers_before(ts_s)
        _advance_fast_risk_harvest_before(ts, include_stale=True)
        if kind_order == 0:
            iid = str(row.get("iid") or "")
            bid = float(row.get("b") or 0.0)
            ask = float(row.get("a") or 0.0)
            if not iid or bid <= 0.0 or ask < bid:
                continue
            mid = float(row.get("m") or float((Decimal(str(bid)) + Decimal(str(ask))) * Decimal("0.5")))
            live_quotes[iid] = (bid, ask, ts)
            observed_spreads.observe(iid, bid, ask, ts)
            qt_tick = _quote_tick_decimal(bid, ask)
            prev_tick = observed_ticks.get(iid)
            observed_ticks[iid] = qt_tick if prev_tick is None else min(prev_tick, qt_tick)
            live_mids[iid] = (mid, ts)
            _check_pending_makers(ts_s, ts, trigger_iid=iid)
            for pos in list(active_positions.values()):
                if pos.pending_maker is None and pos.status in ("OPENING", "CLOSING"):
                    _advance_position_slices(pos, ts_s, ts)
            _run_risk_checks(ts_s, ts)
            continue

        snap = _decode_slow_snapshot(row, ts_s)
        dex_prior = float(effective_policy.dex_default_spread_bps)
        synthetic_fused_iids = set()
        for vmap in snap.values():
            for v, leg in list(vmap.items()):
                q = _fresh_bbo(leg.instrument_id, ts)
                if q is not None:
                    vmap[v] = LegMarketInfo(**{**leg.__dict__, "bid": q[0], "ask": q[1]})
                else:
                    live_mids[leg.instrument_id] = (leg.mid, ts)
                    if dex_prior > 0.0:
                        fused_leg, fuse_src = apply_dex_spread_to_leg(
                            leg,
                            observed_cache=observed_spreads,
                            default_spread_bps=dex_prior,
                            now_s=ts,
                        )
                        if fused_leg is not leg:
                            vmap[v] = fused_leg
                            synthetic_fused_iids.add(leg.instrument_id)
                            if fuse_src == "observed":
                                diagnostics["dex_spread_observed_fused"] += 1
                            elif fuse_src == "prior":
                                diagnostics["dex_spread_prior_fused"] += 1

        latest_snapshot = snap
        last_slow_ts = ts_s
        price_window_tracker.observe_snapshot(snap, now_s=ts_s)
        _accrue_funding_for_slow(snap, ts_s)
        _check_pending_makers(ts_s, ts)
        for pos in list(active_positions.values()):
            if pos.pending_maker is None and pos.status in ("OPENING", "CLOSING"):
                _advance_position_slices(pos, ts_s, ts)
        _run_risk_checks(ts_s, ts, allow_harvest_open_trigger=False)

        for pid, pos in list(active_positions.items()):
            vmap = snap.get(pos.symbol, {})
            ll, ls = vmap.get(pos.long_venue), vmap.get(pos.short_venue)
            if ll is not None and ls is not None:
                inv_hit, _ = inversion_tracker.observe_legs(
                    position_id=pid,
                    leg_l=ll,
                    leg_s=ls,
                    now_s=ts_s,
                )
                if inv_hit:
                    _start_closing(pos, ts_s, f"carry_inversion_{risk.carry_inversion_persist_mins}m", ts)
                    continue
                if pos.status == "CLOSING":
                    pos.exit_defer_target_ts = None
                    if (pos.close_reason or "").strip().lower() == "basis_harvest":
                        do_decay, decay_rsn = should_exit_carry_decay(
                            opened_ts=pos.opened_ts,
                            leg_l=ll,
                            leg_s=ls,
                            policy=effective_policy,
                            now_s=ts_s,
                        )
                        if do_decay:
                            _start_closing(pos, ts_s, decay_rsn, ts)
                    continue
                if pos.status not in ("OPEN", "OPENING"):
                    continue
                do_exit, rsn = should_exit_carry_decay(
                    opened_ts=pos.opened_ts,
                    leg_l=ll,
                    leg_s=ls,
                    policy=effective_policy,
                    now_s=ts_s,
                    pinned_defer_ts=pos.exit_defer_target_ts,
                )
                do_harvest = False
                h_rsn = "basis_harvest_disabled"
                if (
                    not do_exit
                    and pos.status == "OPEN"
                    and effective_policy.basis_harvest_min_net_bps > Decimal("0")
                    and pos.long_base_qty > 0
                    and pos.short_base_qty > 0
                ):
                    bbo_l = _fresh_bbo(pos.iid_long, ts)
                    bbo_s = _fresh_bbo(pos.iid_short, ts)
                    if bbo_l is not None and bbo_s is not None:
                        do_harvest, h_rsn = should_exit_basis_harvest(
                            entry_exec_basis_bps=_pos_entry_exec_basis_bps(pos),
                            leg_l=ll,
                            leg_s=ls,
                            policy=effective_policy,
                            now_s=ts_s,
                            long_bbo=bbo_l,
                            short_bbo=bbo_s,
                            rt_fee_bps=effective_policy.fee_pair_rt_bps(pos.long_venue, pos.short_venue),
                            pinned_defer_ts=pos.exit_defer_target_ts,
                        )
                    else:
                        h_rsn = "invalid_close_bbo"
                if do_exit:
                    harvest_debouncer.clear(pos.position_id)
                    _start_closing(pos, ts_s, rsn, ts)
                elif do_harvest:
                    _try_trigger_basis_harvest(pos, ts_s, ts)
                else:
                    if pos.status == "OPEN":
                        harvest_debouncer.reset_confirm(pos.position_id)
                    if (
                        (rsn == "defer_collect_cex_settlement" and effective_policy.cex_exit_defer_dual_leg_net)
                        or h_rsn == "defer_collect_cex_settlement"
                    ):
                        if pos.exit_defer_target_ts is None:
                            defer_ts = select_cex_exit_defer_ts(ll, ls, effective_policy, ts_s)
                            if defer_ts is not None:
                                pos.exit_defer_target_ts = defer_ts
                                if h_rsn == "defer_collect_cex_settlement":
                                    diagnostics["basis_harvest_defers"] += 1
                    elif (
                        rsn in ("carry_healthy", "min_hold_active")
                        and h_rsn not in ("defer_collect_cex_settlement", "invalid_close_bbo", "missing_carry_rate")
                    ):
                        pos.exit_defer_target_ts = None
            else:
                inversion_tracker.observe(position_id=pid, live_carry_bps_h=None, now_s=ts_s)
        _eval_basis_harvest_positions(ts_s, ts, snap, allow_open_trigger=False)

        if halted_reason is not None:
            continue

        open_syms = {p.symbol for p in active_positions.values()}
        venue_used: dict[str, Decimal] = {}
        for p in active_positions.values():
            venue_used[p.long_venue] = venue_used.get(p.long_venue, Decimal("0")) + risk.leg_notional_usd
            venue_used[p.short_venue] = venue_used.get(p.short_venue, Decimal("0")) + risk.leg_notional_usd
        cooldown_syms = {sym for sym, until in cooldown_until_by_sym.items() if ts_s < until}

        vetoed_window_pairs: list[tuple[LegMarketInfo, LegMarketInfo]] = []
        skip_reasons: dict[str, int] = {}
        candidates = evaluate_entry_candidates(
            snap,
            open_symbols=open_syms,
            venue_notional_used=venue_used,
            excluded_symbols=set(plan.excluded_symbols) | cooldown_syms,
            policy=effective_policy,
            risk=risk,
            now_s=ts_s,
            respect_capacity=True,
            vetoed_window_pairs_out=vetoed_window_pairs,
            skip_reasons_out=skip_reasons,
            price_window_tracker=price_window_tracker,
        )
        diagnostics["skip_dex_oi_cap"] += skip_reasons.get("dex_oi_cap", 0)
        diagnostics["skip_dex_oi_cap_unavailable"] += skip_reasons.get("dex_oi_cap_unavailable", 0)
        diagnostics["skip_oi_missing"] += skip_reasons.get("oi_missing", 0)
        diagnostics["skip_low_oi"] += skip_reasons.get("low_oi", 0)
        diagnostics["skip_predicted_rate_missing"] += skip_reasons.get("predicted_rate_missing", 0)
        diagnostics["skip_low_predicted_carry"] += skip_reasons.get("low_predicted_carry", 0)
        diagnostics["skip_low_edge_cost_ratio"] += skip_reasons.get("low_edge_cost_ratio", 0)
        diagnostics["skip_live_rate_missing"] += skip_reasons.get("live_rate_missing", 0)
        diagnostics["skip_low_live_carry"] += skip_reasons.get("low_live_carry", 0)
        diagnostics["skip_extreme_leg_funding"] += skip_reasons.get("extreme_leg_funding", 0)
        diagnostics["skip_price_range_exceeded"] += skip_reasons.get("price_range_exceeded", 0)
        diagnostics["skip_price_range_warmup"] += skip_reasons.get("price_range_warmup", 0)
        defer_pad_s = int(effective_policy.cex_exit_defer_before_settle_mins) * 60
        if defer_pad_s > 0 and vetoed_window_pairs:
            horizon_s = ts_s + int(effective_policy.min_hold_h) * _HOUR_SECS
            for ll_d, ls_d in vetoed_window_pairs:
                rl = resolve_leg_funding_rate_bps_h(
                    ll_d,
                    prefer_predicted=effective_policy.prefer_predicted_funding_rate,
                )
                rs = resolve_leg_funding_rate_bps_h(
                    ls_d,
                    prefer_predicted=effective_policy.prefer_predicted_funding_rate,
                )
                near_recv = any(
                    rate is not None
                    and ((float(rate) < 0.0) if is_l else (float(rate) > 0.0))
                    and horizon_s < int(lg.next_settle_ts) <= horizon_s + defer_pad_s
                    for lg, is_l, rate in ((ll_d, True, rl), (ls_d, False, rs))
                )
                if near_recv:
                    diagnostics["vetoed_window_recv_within_h_plus_defer"] += 1

        for cand in candidates:
            cr_l = cand.long_leg.current_rate_bps_h
            cr_s = cand.short_leg.current_rate_bps_h
            pay_leg_cr = (
                (max(0.0, float(cr_l)) + max(0.0, -float(cr_s)))
                if (cr_l is not None and cr_s is not None)
                else None
            )
            would_block_d = bool(
                pay_leg_cr is not None and pay_leg_cr >= 8.0 and cand.net_score_bps_h < 0.25 * pay_leg_cr
            )
            diagnostics["candidates_passed"] += 1
            if would_block_d:
                diagnostics["candidates_would_block_d"] += 1

        for cand in candidates:
            cr_l = cand.long_leg.current_rate_bps_h
            cr_s = cand.short_leg.current_rate_bps_h
            pay_leg_cr = (
                (max(0.0, float(cr_l)) + max(0.0, -float(cr_s)))
                if (cr_l is not None and cr_s is not None)
                else None
            )
            c_live_entry = (float(cr_s) - float(cr_l)) if (cr_l is not None and cr_s is not None) else None
            would_block_d = bool(
                pay_leg_cr is not None and pay_leg_cr >= 8.0 and cand.net_score_bps_h < 0.25 * pay_leg_cr
            )
            fresh_l = _fresh_bbo(cand.long_leg.instrument_id, ts)
            fresh_s = _fresh_bbo(cand.short_leg.instrument_id, ts)
            if (fresh_l is None and cand.long_leg.instrument_id in synthetic_fused_iids) or (
                fresh_s is None and cand.short_leg.instrument_id in synthetic_fused_iids
            ):
                continue
            bbo_l = fresh_l or (cand.long_leg.bid, cand.long_leg.ask)
            bbo_s = fresh_s or (cand.short_leg.bid, cand.short_leg.ask)
            if fresh_l is None:
                live_quotes[cand.long_leg.instrument_id] = (bbo_l[0], bbo_l[1], ts)
            if fresh_s is None:
                live_quotes[cand.short_leg.instrument_id] = (bbo_s[0], bbo_s[1], ts)
            mid_entry = Decimal(str(0.5 * (cand.long_leg.mid + cand.short_leg.mid)))
            if mid_entry <= 0:
                continue
            target_qty = _q4(risk.leg_notional_usd / mid_entry)
            if target_qty <= 0:
                continue
            pos_seq += 1
            pid = f"{cand.symbol}-{ts_s}-{pos_seq:04d}"
            pos = _SimPosition(
                position_id=pid,
                symbol=cand.symbol,
                long_venue=cand.long_venue,
                short_venue=cand.short_venue,
                iid_long=cand.long_leg.instrument_id,
                iid_short=cand.short_leg.instrument_id,
                opened_ts=ts_s,
                entry_l=cand.long_leg.mid,
                entry_s=cand.short_leg.mid,
                entry_basis_bps=cand.basis_bps,
                target_base_qty=target_qty,
                entry_pay_leg_cr_bps_h=round(pay_leg_cr, 4) if pay_leg_cr is not None else None,
                entry_c_live_bps_h=round(c_live_entry, 4) if c_live_entry is not None else None,
                entry_would_block_d=would_block_d,
                entry_min_carry_bps_h=min(float(cand.carry_8h_bps_h), float(cand.carry_24h_bps_h)),
                entry_tax_bps=float(cand.entry_tax_bps),
            )
            active_positions[pid] = pos
            if not _submit_slice(pos, is_opening=True, bbo_l=bbo_l, bbo_s=bbo_s, ts_s=ts_s, now_f=ts):
                active_positions.pop(pid, None)
                aborted_entries += 1
                continue
            break

    for c_pos, c_idx in closed_positions:
        if c_pos.closed_ts is not None and c_pos.closed_ts > last_slow_ts:
            _accrue_funding_for_pos(c_pos, {}, c_pos.closed_ts, trade_idx=c_idx, flush_pending=True)
        elif c_pos.pending_settlements:
            _accrue_funding_for_pos(c_pos, {}, last_slow_ts, trade_idx=c_idx, flush_pending=True)
    for pos in active_positions.values():
        if pos.pending_settlements:
            _accrue_funding_for_pos(pos, {}, last_slow_ts, flush_pending=True)

    total_price = Decimal("0")
    total_funding = Decimal("0")
    total_fee = Decimal("0")
    total_net = Decimal("0")
    wins = 0
    cum_net = Decimal("0")
    peak_net = Decimal("0")
    max_dd = Decimal("0")

    by_pair: dict[str, dict[str, Any]] = {}
    by_reason: dict[str, dict[str, Any]] = {}

    for t in closed_trades:
        p_usd = Decimal(t["price_pnl_usd"])
        f_usd = Decimal(t["funding_pnl_usd"])
        fee = Decimal(t["fee_usd"])
        net = Decimal(t["net_pnl_usd"])
        total_price += p_usd
        total_funding += f_usd
        total_fee += fee
        total_net += net
        if net > 0:
            wins += 1
        cum_net += net
        if cum_net > peak_net:
            peak_net = cum_net
        dd = peak_net - cum_net
        if dd > max_dd:
            max_dd = dd

        pair_key = f"{t['long_venue']}->{t['short_venue']}"
        pb = by_pair.setdefault(
            pair_key,
            {"trades": 0, "wins": 0, "price_pnl_usd": Decimal("0"), "funding_pnl_usd": Decimal("0"), "fee_usd": Decimal("0"), "net_pnl_usd": Decimal("0")},
        )
        pb["trades"] += 1
        pb["wins"] += 1 if net > 0 else 0
        pb["price_pnl_usd"] += p_usd
        pb["funding_pnl_usd"] += f_usd
        pb["fee_usd"] += fee
        pb["net_pnl_usd"] += net

        rsn_key = str(t["close_reason"])
        rb = by_reason.setdefault(
            rsn_key,
            {"trades": 0, "wins": 0, "price_pnl_usd": Decimal("0"), "funding_pnl_usd": Decimal("0"), "fee_usd": Decimal("0"), "net_pnl_usd": Decimal("0")},
        )
        rb["trades"] += 1
        rb["wins"] += 1 if net > 0 else 0
        rb["price_pnl_usd"] += p_usd
        rb["funding_pnl_usd"] += f_usd
        rb["fee_usd"] += fee
        rb["net_pnl_usd"] += net

    def _serialize_group(groups: Mapping[str, dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, g in sorted(groups.items()):
            cnt = g["trades"]
            out[k] = {
                "trades": cnt,
                "win_rate": round(g["wins"] / cnt, 4) if cnt > 0 else 0.0,
                "price_pnl_usd": str(_q4(g["price_pnl_usd"])),
                "funding_pnl_usd": str(_q4(g["funding_pnl_usd"])),
                "fee_usd": str(_q4(g["fee_usd"])),
                "net_pnl_usd": str(_q4(g["net_pnl_usd"])),
            }
        return out

    n_trades = len(closed_trades)
    maker_fill_rate = round(maker_orders_filled / maker_orders_submitted, 4) if maker_orders_submitted > 0 else 0.0
    maker_open_fill_rate = round(maker_open_filled / maker_open_submitted, 4) if maker_open_submitted > 0 else 0.0
    maker_close_fill_rate = round(maker_close_filled / maker_close_submitted, 4) if maker_close_submitted > 0 else 0.0
    closed_maker_fee_usd = sum((p.maker_fee_usd for p, _ in closed_positions), Decimal("0"))
    closed_taker_fee_usd = sum((p.taker_fee_usd for p, _ in closed_positions), Decimal("0"))
    closed_fee_total = closed_maker_fee_usd + closed_taker_fee_usd
    taker_fee_share = round(float(closed_taker_fee_usd / closed_fee_total), 4) if closed_fee_total > 0 else 0.0
    all_fills_total_fee = all_fills_maker_fee_usd + all_fills_taker_fee_usd
    all_fills_taker_fee_share = (
        round(float(all_fills_taker_fee_usd / all_fills_total_fee), 4) if all_fills_total_fee > 0 else 0.0
    )
    win_rate = round(wins / n_trades, 4) if n_trades > 0 else 0.0
    avg_hold_hours = (
        round(sum(((t["closed_ts"] - t["opened_ts"]) / 3600.0 for t in closed_trades), 0.0) / n_trades, 4)
        if n_trades > 0
        else 0.0
    )
    total_closed_gross_notional = sum((Decimal(t["entry_gross_usd"]) for t in closed_trades), Decimal("0"))
    capital_turnover = (
        round(float(total_closed_gross_notional / risk.max_gross_notional_usd), 4)
        if risk.max_gross_notional_usd > 0
        else 0.0
    )
    basis_harvest_trades = sum(1 for t in closed_trades if str(t["close_reason"]) == "basis_harvest")

    open_out = [
        {
            "position_id": p.position_id,
            "symbol": p.symbol,
            "long_venue": p.long_venue,
            "short_venue": p.short_venue,
            "status": p.status,
            "opened_ts": p.opened_ts,
            "long_base_qty": str(p.long_base_qty),
            "short_base_qty": str(p.short_base_qty),
            "funding_pnl_usd": str(_q4(p.funding_pnl_usd)),
            "fee_usd": str(_q4(p.fee_usd)),
            "maker_fee_usd": str(_q4(p.maker_fee_usd)),
            "taker_fee_usd": str(_q4(p.taker_fee_usd)),
            "funding_interval_adjustments": p.funding_interval_adjustments,
            "funding_r8_fallback_count": p.funding_r8_fallback_count,
            "funding_used_r8_fallback": p.funding_r8_fallback_count > 0,
        }
        for p in sorted(active_positions.values(), key=lambda x: (x.opened_ts, x.position_id))
    ]

    return {
        "tape_dir": str(tape_dir.resolve()),
        "execution_mode": execution_mode,
        "halted_reason": halted_reason,
        "policy": {
            "asset_classes": list(effective_policy.asset_classes),
            "entry_carry_bps_h": str(effective_policy.entry_carry_bps_h),
            "exit_carry_8h_bps_h": str(effective_policy.exit_carry_8h_bps_h),
            "min_hold_h": effective_policy.min_hold_h,
            "min_entry_basis_bps": str(effective_policy.min_entry_basis_bps),
            "min_exec_basis_bps": str(effective_policy.min_exec_basis_bps),
            "taker_fast_entry_basis_bps": str(effective_policy.taker_fast_entry_basis_bps),
            "max_entry_basis_bps": str(effective_policy.max_entry_basis_bps),
            "min_oi_usd": str(effective_policy.min_oi_usd),
            "basis_harvest_min_net_bps": str(effective_policy.basis_harvest_min_net_bps),
            "basis_harvest_horizon_h": str(effective_policy.basis_harvest_horizon_h),
            "basis_harvest_confirm_secs": effective_policy.basis_harvest_confirm_secs,
            "basis_harvest_bounce_cooldown_secs": effective_policy.basis_harvest_bounce_cooldown_secs,
            "basis_harvest_reentry_cooldown_mins": effective_policy.basis_harvest_reentry_cooldown_mins,
            "entry_min_edge_cost_ratio": str(effective_policy.entry_min_edge_cost_ratio),
            "min_predicted_carry_bps_h": str(effective_policy.min_predicted_carry_bps_h),
            "prefer_predicted_funding_rate": bool(effective_policy.prefer_predicted_funding_rate),
            "min_live_carry_bps_h": str(effective_policy.min_live_carry_bps_h),
            "max_abs_leg_funding_bps_h": str(effective_policy.max_abs_leg_funding_bps_h),
            "max_entry_price_range_pct": str(effective_policy.max_entry_price_range_pct),
            "price_range_window_mins": effective_policy.price_range_window_mins,
            "dex_default_spread_bps": str(effective_policy.dex_default_spread_bps),
        },
        "summary": {
            "total_trades": n_trades,
            "basis_harvest_trades": basis_harvest_trades,
            "basis_harvest_timeout_reverts": diagnostics["basis_harvest_timeout_reverts"],
            "open_positions_count": len(open_out),
            "aborted_entries": aborted_entries,
            "win_rate": win_rate,
            "avg_hold_hours": avg_hold_hours,
            "capital_turnover": capital_turnover,
            "maker_orders_submitted": maker_orders_submitted,
            "maker_orders_filled": maker_orders_filled,
            "maker_fill_rate": maker_fill_rate,
            "maker_open_submitted": maker_open_submitted,
            "maker_open_filled": maker_open_filled,
            "maker_open_fill_rate": maker_open_fill_rate,
            "maker_close_submitted": maker_close_submitted,
            "maker_close_filled": maker_close_filled,
            "maker_close_fill_rate": maker_close_fill_rate,
            "taker_orders_submitted": taker_orders_submitted,
            "maker_fee_usd": str(_q4(closed_maker_fee_usd)),
            "taker_fee_usd": str(_q4(closed_taker_fee_usd)),
            "taker_fee_share": taker_fee_share,
            "all_fills_maker_fee_usd": str(_q4(all_fills_maker_fee_usd)),
            "all_fills_taker_fee_usd": str(_q4(all_fills_taker_fee_usd)),
            "all_fills_taker_fee_share": all_fills_taker_fee_share,
            "price_pnl_usd": str(_q4(total_price)),
            "funding_pnl_usd": str(_q4(total_funding)),
            "fee_usd": str(_q4(total_fee)),
            "net_pnl_usd": str(_q4(total_net)),
            "max_drawdown_usd": str(_q4(max_dd)),
        },
        "by_venue_pair": _serialize_group(by_pair),
        "by_close_reason": _serialize_group(by_reason),
        "tape_stats": stats,
        "diagnostics": diagnostics,
        "open_positions": open_out,
        "trades": closed_trades,
    }


def _format_replay_text(report: Mapping[str, Any]) -> str:
    s = report["summary"]
    ts = report["tape_stats"]
    lines = [
        f"Carry Tape Replay: {report['tape_dir']} (mode={report['execution_mode']})",
        (
            f"Files: slow={ts['slow_files']} ({ts['slow_records']} rows) "
            f"fast={ts['fast_files']} ({ts['fast_records']} rows) "
            f"truncated={ts['truncated_files']} skipped_lines={ts['skipped_lines']}"
        ),
        (
            f"Trades: closed={s['total_trades']} open={s['open_positions_count']} "
            f"aborted={s['aborted_entries']} win_rate={s['win_rate']:.2%} "
            f"avg_hold_h={s['avg_hold_hours']:.2f} turnover={s['capital_turnover']:.2f}x "
            f"maker_fill_rate={s['maker_fill_rate']:.2%} ({s['maker_orders_filled']}/{s['maker_orders_submitted']}) "
            f"[open={s['maker_open_fill_rate']:.2%} close={s['maker_close_fill_rate']:.2%}]"
        ),
        (
            f"Net PnL (USD): price={s['price_pnl_usd']} funding={s['funding_pnl_usd']} "
            f"fee=-{s['fee_usd']} (maker={s['maker_fee_usd']} taker={s['taker_fee_usd']} "
            f"taker_share={s['taker_fee_share']:.2%}) net={s['net_pnl_usd']} max_dd={s['max_drawdown_usd']}"
        ),
    ]
    if report["halted_reason"]:
        lines.append(f"Halted: {report['halted_reason']}")
    if report["by_venue_pair"]:
        lines.append("\nBy Venue Pair:")
        for pair, g in report["by_venue_pair"].items():
            lines.append(
                f"  {pair:<14} trades={g['trades']} win={g['win_rate']:.2%} "
                f"price={g['price_pnl_usd']} funding={g['funding_pnl_usd']} fee={g['fee_usd']} net={g['net_pnl_usd']}"
            )
    if report["by_close_reason"]:
        lines.append("\nBy Close Reason:")
        for rsn, g in report["by_close_reason"].items():
            lines.append(
                f"  {rsn:<22} trades={g['trades']} win={g['win_rate']:.2%} net={g['net_pnl_usd']}"
            )
    return "\n".join(lines)


DEFAULT_BASIS_HARVEST_SCAN_MIN_NET_BPS = (
    Decimal("15"),
    Decimal("25"),
    Decimal("35"),
    Decimal("50"),
)
DEFAULT_BASIS_HARVEST_SCAN_HORIZON_H = (
    Decimal("0"),
    Decimal("6"),
    Decimal("12"),
    Decimal("24"),
)


def _scan_summary_row(
    min_net_bps: Decimal,
    horizon_h: Decimal,
    summary: Mapping[str, Any],
    base_summary: Mapping[str, Any] | None = None,
    diagnostics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "basis_harvest_min_net_bps": str(min_net_bps),
        "basis_harvest_horizon_h": str(horizon_h),
        "total_trades": summary["total_trades"],
        "basis_harvest_trades": summary["basis_harvest_trades"],
        "win_rate": summary["win_rate"],
        "avg_hold_hours": summary["avg_hold_hours"],
        "capital_turnover": summary["capital_turnover"],
        "price_pnl_usd": summary["price_pnl_usd"],
        "funding_pnl_usd": summary["funding_pnl_usd"],
        "fee_usd": summary["fee_usd"],
        "net_pnl_usd": summary["net_pnl_usd"],
        "max_drawdown_usd": summary["max_drawdown_usd"],
    }
    if diagnostics is not None:
        row["basis_harvest_triggers"] = int(diagnostics.get("basis_harvest_triggers", 0))
        row["basis_harvest_bounces"] = int(diagnostics.get("basis_harvest_bounces", 0))
        row["basis_harvest_defers"] = int(diagnostics.get("basis_harvest_defers", 0))
    if base_summary is not None:
        row["delta_net_pnl_usd"] = str(_q4(Decimal(summary["net_pnl_usd"]) - Decimal(base_summary["net_pnl_usd"])))
        row["delta_avg_hold_hours"] = round(summary["avg_hold_hours"] - base_summary["avg_hold_hours"], 4)
        row["delta_capital_turnover"] = round(summary["capital_turnover"] - base_summary["capital_turnover"], 4)
    return row


def _replay_basis_harvest_scan_worker(
    task: tuple[
        Path,
        CarryPlan,
        CarryPolicy,
        CarryRiskPolicy | None,
        CarryRuntimePolicy | None,
        str,
        Decimal,
        Decimal,
        Decimal,
        int,
    ],
) -> tuple[Decimal, Decimal, dict[str, Any], dict[str, Any]]:
    tape_dir, plan, policy, risk_override, runtime_override, execution_mode, cross_bps, min_rest_secs, min_net, horizon = task
    rep = replay_tape(
        tape_dir=tape_dir,
        plan=plan,
        policy_override=policy,
        risk_override=risk_override,
        runtime_override=runtime_override,
        execution_mode=execution_mode,
        maker_fill_cross_bps=cross_bps,
        maker_min_rest_secs=min_rest_secs,
    )
    return min_net, horizon, rep["summary"], rep["diagnostics"]


def scan_basis_harvest_params(
    *,
    tape_dir: Path,
    plan: CarryPlan,
    policy_override: CarryPolicy | None = None,
    risk_override: CarryRiskPolicy | None = None,
    runtime_override: CarryRuntimePolicy | None = None,
    execution_mode: str = "hybrid",
    maker_fill_cross_bps: Decimal = Decimal("0"),
    maker_min_rest_secs: int = 0,
    min_net_bps_values: Sequence[Decimal] = DEFAULT_BASIS_HARVEST_SCAN_MIN_NET_BPS,
    horizon_h_values: Sequence[Decimal] = DEFAULT_BASIS_HARVEST_SCAN_HORIZON_H,
    workers: int = 1,
) -> dict[str, Any]:
    """Compare tape replay KPIs with basis_harvest disabled vs candidate (min_net_bps, horizon_h) pairs."""
    if type(workers) is not int or workers < 1:
        raise CarryConfigError(f"workers must be a positive integer, got {workers!r}")
    base_policy = policy_override or plan.policy
    min_net_grid = [exact_decimal(v, "scan_min_net_bps", positive=True) for v in min_net_bps_values]
    horizon_grid = [exact_decimal(v, "scan_horizon_h", nonnegative=True) for v in horizon_h_values]

    tasks: list[
        tuple[
            Path,
            CarryPlan,
            CarryPolicy,
            CarryRiskPolicy | None,
            CarryRuntimePolicy | None,
            str,
            Decimal,
            int,
            Decimal,
            Decimal,
        ]
    ] = [
        (
            tape_dir,
            plan,
            replace(
                base_policy,
                basis_harvest_min_net_bps=Decimal("0"),
                basis_harvest_horizon_h=Decimal("0"),
            ),
            risk_override,
            runtime_override,
            execution_mode,
            maker_fill_cross_bps,
            maker_min_rest_secs,
            Decimal("0"),
            Decimal("0"),
        )
    ]
    for min_net in min_net_grid:
        for horizon in horizon_grid:
            tasks.append(
                (
                    tape_dir,
                    plan,
                    replace(
                        base_policy,
                        basis_harvest_min_net_bps=min_net,
                        basis_harvest_horizon_h=horizon,
                    ),
                    risk_override,
                    runtime_override,
                    execution_mode,
                    maker_fill_cross_bps,
                    maker_min_rest_secs,
                    min_net,
                    horizon,
                )
            )

    if workers == 1 or len(tasks) <= 1:
        results = [_replay_basis_harvest_scan_worker(t) for t in tasks]
    else:
        with concurrent.futures.ProcessPoolExecutor(max_workers=min(workers, len(tasks))) as executor:
            results = list(executor.map(_replay_basis_harvest_scan_worker, tasks))

    _, _, base_s, base_diag = results[0]
    baseline_row = _scan_summary_row(Decimal("0"), Decimal("0"), base_s, diagnostics=base_diag)
    candidate_rows = [
        _scan_summary_row(min_net, horizon, summary, base_s, diagnostics=diag)
        for min_net, horizon, summary, diag in results[1:]
    ]

    return {
        "tape_dir": str(tape_dir.resolve()),
        "execution_mode": execution_mode,
        "baseline": baseline_row,
        "candidates": candidate_rows,
    }


def _format_basis_harvest_scan_text(scan_report: Mapping[str, Any]) -> str:
    b = scan_report["baseline"]
    lines = [
        f"Basis Harvest Parameter Scan: {scan_report['tape_dir']} (mode={scan_report['execution_mode']})",
        (
            f"Baseline (disabled): trades={b['total_trades']} win={b['win_rate']:.2%} "
            f"avg_hold_h={b['avg_hold_hours']:.2f} turnover={b['capital_turnover']:.2f}x "
            f"net={b['net_pnl_usd']} max_dd={b['max_drawdown_usd']}"
        ),
        "",
        (
            f"{'MIN_NET_BPS':>11} {'HORIZON_H':>9} {'TRADES':>6} {'BH':>4} {'TRIG/BNC':>9} {'WIN_RATE':>8} "
            f"{'HOLD_H':>8} {'TURNOVER':>8} {'NET_PNL':>10} {'DELTA_NET':>10} {'MAX_DD':>9}"
        ),
    ]
    for r in scan_report["candidates"]:
        trig_bnc = f"{r.get('basis_harvest_triggers', 0)}/{r.get('basis_harvest_bounces', 0)}"
        lines.append(
            f"{r['basis_harvest_min_net_bps']:>11} {r['basis_harvest_horizon_h']:>9} "
            f"{r['total_trades']:>6} {r['basis_harvest_trades']:>4} {trig_bnc:>9} {r['win_rate']:>8.2%} "
            f"{r['avg_hold_hours']:>8.2f} {r['capital_turnover']:>8.2f} "
            f"{r['net_pnl_usd']:>10} {r['delta_net_pnl_usd']:>10} {r['max_drawdown_usd']:>9}"
        )
    return "\n".join(lines)


def _apply_policy_overrides(
    policy: CarryPolicy,
    args: argparse.Namespace,
    *,
    runtime: CarryRuntimePolicy | None = None,
) -> CarryPolicy:
    updates: dict[str, Any] = {}
    for attr in (
        "entry_carry_bps_h",
        "exit_carry_8h_bps_h",
        "min_entry_basis_bps",
        "min_exec_basis_bps",
        "taker_fast_entry_basis_bps",
        "max_entry_basis_bps",
    ):
        val = getattr(args, attr, None)
        if val is not None:
            updates[attr] = Decimal(str(val))
    for attr, label in (
        ("min_oi_usd", "policy.min_oi_usd"),
        ("basis_harvest_min_net_bps", "policy.basis_harvest_min_net_bps"),
        ("basis_harvest_horizon_h", "policy.basis_harvest_horizon_h"),
        ("entry_min_edge_cost_ratio", "policy.entry_min_edge_cost_ratio"),
        ("min_predicted_carry_bps_h", "policy.min_predicted_carry_bps_h"),
        ("min_live_carry_bps_h", "policy.min_live_carry_bps_h"),
        ("max_abs_leg_funding_bps_h", "policy.max_abs_leg_funding_bps_h"),
        ("max_entry_price_range_pct", "policy.max_entry_price_range_pct"),
        ("dex_default_spread_bps", "policy.dex_default_spread_bps"),
    ):
        raw_val = getattr(args, attr, None)
        if raw_val is not None:
            try:
                updates[attr] = exact_decimal(str(raw_val), label, nonnegative=True)
            except LimitValidationError as exc:
                raise CarryConfigError(str(exc)) from exc
    if "dex_default_spread_bps" in updates and updates["dex_default_spread_bps"] > Decimal("200"):
        raise CarryConfigError(
            f"policy.dex_default_spread_bps must be <= 200, got {updates['dex_default_spread_bps']}"
        )
    for attr, label, hi in (
        ("basis_harvest_confirm_secs", "policy.basis_harvest_confirm_secs", 300),
        ("basis_harvest_bounce_cooldown_secs", "policy.basis_harvest_bounce_cooldown_secs", 3600),
        ("basis_harvest_reentry_cooldown_mins", "policy.basis_harvest_reentry_cooldown_mins", 1440),
    ):
        raw_i = getattr(args, attr, None)
        if raw_i is not None:
            updates[attr] = _int_val(raw_i, label, 0, hi)
    raw_ac = getattr(args, "asset_classes", None)
    if raw_ac is not None:
        parts = [p.strip().upper() for p in str(raw_ac).split(",") if p.strip()]
        if not parts or any(p not in ASSET_CLASSES for p in parts):
            raise CarryConfigError(f"asset_classes must be non-empty subset of {sorted(ASSET_CLASSES)}")
        updates["asset_classes"] = tuple(sorted(set(parts)))
    prefer_pred_raw = getattr(args, "prefer_predicted_funding_rate", None)
    if prefer_pred_raw is not None:
        updates["prefer_predicted_funding_rate"] = bool(prefer_pred_raw)
    if getattr(args, "min_hold_h", None) is not None:
        updates["min_hold_h"] = int(args.min_hold_h)
    raw_pr_win = getattr(args, "price_range_window_mins", None)
    if raw_pr_win is not None:
        if not (0 <= int(raw_pr_win) <= 1440):
            raise CarryConfigError(
                f"policy.price_range_window_mins must be int in [0, 1440], got {raw_pr_win!r}"
            )
        updates["price_range_window_mins"] = int(raw_pr_win)
    eff_min_net = updates.get("basis_harvest_min_net_bps", policy.basis_harvest_min_net_bps)
    eff_horizon = updates.get("basis_harvest_horizon_h", policy.basis_harvest_horizon_h)
    if eff_min_net == Decimal("0") and eff_horizon > Decimal("0"):
        raise CarryConfigError(
            "policy.basis_harvest_horizon_h > 0 requires policy.basis_harvest_min_net_bps > 0"
        )
    eff_confirm = updates.get("basis_harvest_confirm_secs", policy.basis_harvest_confirm_secs)
    eff_bounce_cd = updates.get("basis_harvest_bounce_cooldown_secs", policy.basis_harvest_bounce_cooldown_secs)
    eff_reentry_cd = updates.get("basis_harvest_reentry_cooldown_mins", policy.basis_harvest_reentry_cooldown_mins)
    if eff_min_net == Decimal("0") and (eff_confirm > 0 or eff_bounce_cd > 0 or eff_reentry_cd > 0):
        raise CarryConfigError(
            "policy.basis_harvest_* debounce/cooldown options require policy.basis_harvest_min_net_bps > 0"
        )
    eff_exit = updates.get("exit_carry_8h_bps_h", policy.exit_carry_8h_bps_h)
    eff_min_live = updates.get("min_live_carry_bps_h", policy.min_live_carry_bps_h)
    if eff_min_live > Decimal("0") and eff_min_live < eff_exit:
        raise CarryConfigError("policy.min_live_carry_bps_h must be >= policy.exit_carry_8h_bps_h when enabled")
    eff_max_pr = updates.get("max_entry_price_range_pct", policy.max_entry_price_range_pct)
    eff_pr_win = updates.get("price_range_window_mins", policy.price_range_window_mins)
    if (eff_max_pr > Decimal("0")) != (eff_pr_win > 0):
        raise CarryConfigError(
            "policy.max_entry_price_range_pct and policy.price_range_window_mins must both be > 0 or both be 0"
        )
    if eff_pr_win > 0 and runtime is not None and eff_pr_win * 60 < 2 * runtime.slow_poll_secs:
        raise CarryConfigError(
            f"policy.price_range_window_mins ({eff_pr_win}m = {eff_pr_win * 60}s) "
            f"must be >= 2 * runtime.slow_poll_secs ({2 * runtime.slow_poll_secs}s) when enabled"
        )
    return replace(policy, **updates) if updates else policy


def _apply_runtime_overrides(runtime: CarryRuntimePolicy, args: argparse.Namespace) -> CarryRuntimePolicy:
    updates: dict[str, Any] = {}
    req_s = getattr(args, "regular_close_maker_requote_secs", None)
    if req_s is not None:
        val = _int_val(req_s, "runtime.regular_close_maker_requote_secs", 0, 300)
        if 0 < val < 3:
            raise CarryConfigError(
                f"runtime.regular_close_maker_requote_secs must be 0 or in [3, 300], got {val!r}"
            )
        updates["regular_close_maker_requote_secs"] = val
    max_att = getattr(args, "regular_close_maker_max_attempts", None)
    if max_att is not None:
        updates["regular_close_maker_max_attempts"] = _int_val(
            max_att, "runtime.regular_close_maker_max_attempts", 0, 40
        )
    imp_ticks = getattr(args, "maker_price_improve_ticks", None)
    if imp_ticks is not None:
        updates["maker_price_improve_ticks"] = _int_val(
            imp_ticks, "runtime.maker_price_improve_ticks", 0, 5
        )
    bh_rev = getattr(args, "basis_harvest_maker_timeout_revert", None)
    if bh_rev is not None:
        updates["basis_harvest_maker_timeout_revert"] = bool(bh_rev)
    preserve_q = getattr(args, "maker_requote_preserve_queue", None)
    if preserve_q is not None:
        updates["maker_requote_preserve_queue"] = bool(preserve_q)
    return replace(runtime, **updates) if updates else runtime


def _parse_decimal_grid(raw: str | None, *, default: Sequence[Decimal], name: str, positive: bool) -> list[Decimal]:
    if raw is None:
        return list(default)
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise CarryConfigError(f"{name} must contain at least one decimal value")
    try:
        return [exact_decimal(p, name, positive=positive, nonnegative=not positive) for p in parts]
    except LimitValidationError as exc:
        raise CarryConfigError(str(exc)) from exc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline gzip tape replay & parameter sweep for Route A Carry")
    parser.add_argument("--tape-dir", type=Path, required=True, help="Directory with slow_snapshots_*.jsonl.gz and fast_bbo_*.jsonl.gz")
    parser.add_argument("--config", type=Path, default=REPO_ROOT / "config" / "carry-paper.toml", help="Baseline carry-*.toml config")
    parser.add_argument("--entry-carry-bps-h", type=str, default=None, help="Override policy.entry_carry_bps_h")
    parser.add_argument("--exit-carry-8h-bps-h", type=str, default=None, help="Override policy.exit_carry_8h_bps_h")
    parser.add_argument("--min-hold-h", type=int, default=None, help="Override policy.min_hold_h")
    parser.add_argument("--min-entry-basis-bps", type=str, default=None, help="Override policy.min_entry_basis_bps")
    parser.add_argument("--min-exec-basis-bps", type=str, default=None, help="Override policy.min_exec_basis_bps")
    parser.add_argument("--taker-fast-entry-basis-bps", type=str, default=None, help="Override policy.taker_fast_entry_basis_bps")
    parser.add_argument("--max-entry-basis-bps", type=str, default=None, help="Override policy.max_entry_basis_bps")
    parser.add_argument("--min-oi-usd", type=str, default=None, help="Override policy.min_oi_usd")
    parser.add_argument("--basis-harvest-min-net-bps", type=str, default=None, help="Override policy.basis_harvest_min_net_bps")
    parser.add_argument("--basis-harvest-horizon-h", type=str, default=None, help="Override policy.basis_harvest_horizon_h")
    parser.add_argument("--basis-harvest-confirm-secs", type=int, default=None, help="Override policy.basis_harvest_confirm_secs")
    parser.add_argument("--basis-harvest-bounce-cooldown-secs", type=int, default=None, help="Override policy.basis_harvest_bounce_cooldown_secs")
    parser.add_argument("--basis-harvest-reentry-cooldown-mins", type=int, default=None, help="Override policy.basis_harvest_reentry_cooldown_mins")
    parser.add_argument("--entry-min-edge-cost-ratio", type=str, default=None, help="Override policy.entry_min_edge_cost_ratio")
    parser.add_argument("--scan-basis-harvest", action="store_true", help="Scan basis_harvest parameters against disabled baseline")
    parser.add_argument("--scan-min-net-bps", type=str, default=None, help="Comma-separated basis_harvest_min_net_bps grid")
    parser.add_argument("--scan-horizon-h", type=str, default=None, help="Comma-separated basis_harvest_horizon_h grid")
    parser.add_argument("--workers", type=int, default=1, help="Parallel worker processes for --scan-basis-harvest (default: 1)")
    parser.add_argument("--min-predicted-carry-bps-h", type=str, default=None, help="Override policy.min_predicted_carry_bps_h")
    parser.add_argument(
        "--prefer-predicted-funding-rate",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Prefer predicted_rate_bps_h over current_rate_bps_h for entry/exit/inversion checks",
    )
    parser.add_argument("--asset-classes", type=str, default=None, help="Comma-separated policy.asset_classes (e.g. CRYPTO or CRYPTO,RWA)")
    parser.add_argument("--min-live-carry-bps-h", type=str, default=None, help="Override policy.min_live_carry_bps_h")
    parser.add_argument("--max-abs-leg-funding-bps-h", type=str, default=None, help="Override policy.max_abs_leg_funding_bps_h")
    parser.add_argument("--max-entry-price-range-pct", type=str, default=None, help="Override policy.max_entry_price_range_pct")
    parser.add_argument("--price-range-window-mins", type=int, default=None, help="Override policy.price_range_window_mins")
    parser.add_argument("--dex-default-spread-bps", type=str, default=None, help="Override policy.dex_default_spread_bps")
    parser.add_argument("--regular-close-maker-requote-secs", type=int, default=None, help="Override runtime.regular_close_maker_requote_secs")
    parser.add_argument("--regular-close-maker-max-attempts", type=int, default=None, help="Override runtime.regular_close_maker_max_attempts")
    parser.add_argument("--maker-price-improve-ticks", type=int, default=None, help="Override runtime.maker_price_improve_ticks")
    parser.add_argument(
        "--basis-harvest-maker-timeout-revert",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Revert timed-out balanced basis_harvest maker closes back to OPEN instead of dual-taker fallback",
    )
    parser.add_argument(
        "--maker-requote-preserve-queue",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Keep resting Maker order when desired price is unchanged and attempts remain",
    )
    parser.add_argument("--maker-fill-cross-bps", type=str, default="0", help="Conservative Maker fill cross threshold in bps (default: 0)")
    parser.add_argument("--maker-min-rest-secs", type=int, default=0, help="Conservative minimum resting time (seconds) before Maker fill (default: 0)")
    parser.add_argument("--execution-mode", choices=("hybrid", "maker_ioc", "dual_taker"), default="hybrid")
    parser.add_argument("--json-out", type=Path, default=None, help="Optional output path for JSON replay summary")
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    args = parser.parse_args(argv)

    if not args.tape_dir.is_dir():
        print(f"[replay_carry_tape] tape directory not found: {args.tape_dir}", file=sys.stderr)
        return 2
    try:
        if args.workers < 1:
            raise CarryConfigError(f"--workers must be >= 1, got {args.workers}")
        try:
            cross_bps = exact_decimal(str(args.maker_fill_cross_bps), "--maker-fill-cross-bps", nonnegative=True)
        except LimitValidationError as exc:
            raise CarryConfigError(str(exc)) from exc
        if args.maker_min_rest_secs < 0:
            raise CarryConfigError(f"--maker-min-rest-secs must be >= 0, got {args.maker_min_rest_secs}")
        plan = load_carry_plan(args.config)
        policy = _apply_policy_overrides(plan.policy, args, runtime=plan.runtime)
        runtime_ovr = _apply_runtime_overrides(plan.runtime, args)
        if args.scan_basis_harvest:
            min_net_vals = _parse_decimal_grid(
                args.scan_min_net_bps,
                default=DEFAULT_BASIS_HARVEST_SCAN_MIN_NET_BPS,
                name="--scan-min-net-bps",
                positive=True,
            )
            horizon_vals = _parse_decimal_grid(
                args.scan_horizon_h,
                default=DEFAULT_BASIS_HARVEST_SCAN_HORIZON_H,
                name="--scan-horizon-h",
                positive=False,
            )
    except CarryConfigError as exc:
        print(f"[replay_carry_tape] ConfigError: {exc}", file=sys.stderr)
        return 2

    if args.scan_basis_harvest:
        scan_rep = scan_basis_harvest_params(
            tape_dir=args.tape_dir,
            plan=plan,
            policy_override=policy,
            runtime_override=runtime_ovr,
            execution_mode=args.execution_mode,
            maker_fill_cross_bps=cross_bps,
            maker_min_rest_secs=args.maker_min_rest_secs,
            min_net_bps_values=min_net_vals,
            horizon_h_values=horizon_vals,
            workers=args.workers,
        )
        if args.json_out is not None:
            args.json_out.parent.mkdir(parents=True, exist_ok=True)
            args.json_out.write_text(json.dumps(scan_rep, indent=2, sort_keys=True), encoding="utf-8")
        if args.json:
            print(json.dumps(scan_rep, indent=2, sort_keys=True))
        else:
            print(_format_basis_harvest_scan_text(scan_rep))
        return 0

    report = replay_tape(
        tape_dir=args.tape_dir,
        plan=plan,
        policy_override=policy,
        runtime_override=runtime_ovr,
        execution_mode=args.execution_mode,
        maker_fill_cross_bps=cross_bps,
        maker_min_rest_secs=args.maker_min_rest_secs,
    )

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_format_replay_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
