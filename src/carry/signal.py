"""Signal evaluation, OKX ctVal lot alignment, 8h settlement gates, and dynamic subscriptions."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
import math
from typing import Iterable, Mapping, Sequence

from .config import CEX_VENUES, CarryPolicy, CarryRiskPolicy, DEX_VENUES
from .funding_feed import LegMarketInfo


@dataclass(frozen=True)
class InstrumentSpec:
    instrument_id: str
    venue: str
    size_increment: Decimal
    contract_multiplier: Decimal = Decimal("1")
    min_quantity: Decimal = Decimal("0")
    min_notional_usd: Decimal = Decimal("0")
    price_increment: Decimal = Decimal("0.0001")
    close_only: bool = False

    @property
    def base_step(self) -> Decimal:
        """Minimum base-asset quantity step (accounts for OKX ctVal contract multiplier)."""
        return self.size_increment * self.contract_multiplier

    def round_price(self, price: Decimal) -> Decimal:
        steps = (price / self.price_increment).to_integral_value(rounding=ROUND_DOWN)
        return steps * self.price_increment


def effective_price_tick(venue: str, price_increment: Decimal, ref_price: Decimal) -> Decimal:
    """Return effective minimum price step at ref_price, respecting Hyperliquid 5-sig-fig & integer rules."""
    tick = price_increment if price_increment > 0 else Decimal("0.0001")
    if venue.upper() in ("HL", "HYPERLIQUID") and ref_price > 0:
        sig_step = min(Decimal("1"), Decimal(1).scaleb(ref_price.adjusted() - 4))
        if sig_step > tick:
            return sig_step
    return tick


def _step_price_up(venue: str, price_increment: Decimal, px: Decimal) -> Decimal:
    step = effective_price_tick(venue, price_increment, px)
    return ((px / step).to_integral_value(rounding=ROUND_DOWN) + Decimal("1")) * step


def _step_price_down(venue: str, price_increment: Decimal, px: Decimal) -> Decimal:
    base_inc = price_increment if price_increment > 0 else Decimal("0.0001")
    probe = px - base_inc if px > base_inc else px
    step = effective_price_tick(venue, price_increment, probe)
    nxt = ((px / step).to_integral_value(rounding=ROUND_CEILING) - Decimal("1")) * step
    return max(step, nxt)


def step_passive_maker_price(
    *,
    venue: str,
    price_increment: Decimal,
    side: str,
    maker_bid: Decimal,
    maker_ask: Decimal,
    hedge_mid: Decimal,
    is_opening: bool,
    improve_ticks: int,
) -> Decimal:
    """Compute strictly passive Maker price with direction-aware tick improvement."""
    base_inc = price_increment if price_increment > 0 else Decimal("0.0001")
    if side == "BUY":
        if maker_ask <= maker_bid:
            px = _step_price_down(venue, base_inc, maker_ask)
        else:
            px = maker_bid
            for _ in range(max(0, int(improve_ticks))):
                nxt = _step_price_up(venue, base_inc, px)
                if nxt < maker_ask:
                    px = nxt
                else:
                    break
        if is_opening and hedge_mid < px:
            step_h = effective_price_tick(venue, base_inc, hedge_mid)
            px = max(step_h, (hedge_mid / step_h).to_integral_value(rounding=ROUND_DOWN) * step_h)
            if px >= maker_ask:
                px = _step_price_down(venue, base_inc, maker_ask)
        return px

    if maker_bid >= maker_ask:
        px = _step_price_up(venue, base_inc, maker_bid)
    else:
        px = maker_ask
        for _ in range(max(0, int(improve_ticks))):
            nxt = _step_price_down(venue, base_inc, px)
            if nxt > maker_bid:
                px = nxt
            else:
                break
    if is_opening and hedge_mid > px:
        step_h = effective_price_tick(venue, base_inc, hedge_mid)
        px = max(step_h, (hedge_mid / step_h).to_integral_value(rounding=ROUND_CEILING) * step_h)
        if px <= maker_bid:
            px = _step_price_up(venue, base_inc, maker_bid)
    return px


@dataclass(frozen=True)
class AlignedOrderSize:
    long_qty_contracts: Decimal
    short_qty_contracts: Decimal
    long_base_qty: Decimal
    short_base_qty: Decimal
    mismatch_pct: Decimal
    notional_usd: Decimal


def align_leg_quantities(
    spec_long: InstrumentSpec,
    spec_short: InstrumentSpec,
    *,
    target_usd: Decimal,
    mid_price: Decimal,
    max_mismatch_pct: Decimal = Decimal("2.0"),
) -> tuple[AlignedOrderSize | None, str | None]:
    """Align base quantities across two venues with differing size increments and OKX ctVal multipliers."""
    if mid_price <= 0 or target_usd <= 0:
        return None, "invalid_price_or_target"

    step_l = spec_long.base_step
    step_s = spec_short.base_step
    if step_l <= 0 or step_s <= 0:
        return None, "invalid_base_step"

    min_l_usd = max(spec_long.min_notional_usd, spec_long.min_quantity * spec_long.contract_multiplier * mid_price, step_l * mid_price)
    min_s_usd = max(spec_short.min_notional_usd, spec_short.min_quantity * spec_short.contract_multiplier * mid_price, step_s * mid_price)
    if min_l_usd > target_usd or min_s_usd > target_usd:
        return None, "min_lot_exceeds_target_usd"

    raw_base = target_usd / mid_price
    coarse_step = max(step_l, step_s)
    k = int((raw_base / coarse_step).to_integral_value(rounding=ROUND_DOWN))
    if k < 1:
        return None, "target_below_coarse_step"

    best: AlignedOrderSize | None = None
    # Search downward from k for an exact or near-exact base quantity match within tolerance
    for cand_k in range(k, max(0, k - 25), -1):
        target_base = Decimal(cand_k) * coarse_step
        n_l = (target_base / step_l).to_integral_value(rounding=ROUND_DOWN)
        n_s = (target_base / step_s).to_integral_value(rounding=ROUND_DOWN)
        if n_l <= 0 or n_s <= 0:
            continue
        qty_l_contracts = n_l * spec_long.size_increment
        qty_s_contracts = n_s * spec_short.size_increment
        if qty_l_contracts < spec_long.min_quantity or qty_s_contracts < spec_short.min_quantity:
            continue
        base_l = n_l * step_l
        base_s = n_s * step_s
        notional = min(base_l, base_s) * mid_price
        if notional < spec_long.min_notional_usd or notional < spec_short.min_notional_usd:
            continue
        max_b = max(base_l, base_s)
        mismatch_pct = (abs(base_l - base_s) / max_b) * Decimal("100")
        if mismatch_pct <= max_mismatch_pct:
            best = AlignedOrderSize(
                long_qty_contracts=qty_l_contracts,
                short_qty_contracts=qty_s_contracts,
                long_base_qty=base_l,
                short_base_qty=base_s,
                mismatch_pct=mismatch_pct,
                notional_usd=notional,
            )
            break

    if best is None:
        return None, "alignment_mismatch_exceeds_tolerance"
    return best, None


@dataclass(frozen=True)
class EntryCandidate:
    symbol: str
    long_venue: str
    short_venue: str
    long_leg: LegMarketInfo
    short_leg: LegMarketInfo
    route_cat: str
    carry_8h_bps_h: float
    carry_24h_bps_h: float
    basis_bps: float
    rt_cost_bps: float
    net_score_bps_h: float
    entry_tax_bps: float = 0.0


def _route_cat(v1: str, v2: str) -> str:
    d1, d2 = v1 in DEX_VENUES, v2 in DEX_VENUES
    if d1 and d2:
        return "DEX-DEX"
    if not d1 and not d2:
        return "CEX-CEX"
    return "DEX-CEX"


def _route_allowed(cat: str, route_scope: str) -> bool:
    if route_scope in ("ALL", "ALL_4V"):
        return True
    if route_scope == "DEX_CEX_ONLY":
        return cat == "DEX-CEX"
    if route_scope == "DEX_ONLY":
        return cat == "DEX-DEX"
    if route_scope == "CEX_ONLY":
        return cat == "CEX-CEX"
    return False


def estimate_exec_basis_bps(leg_l: LegMarketInfo, leg_s: LegMarketInfo) -> tuple[float, float]:
    """Return (maker_ioc_basis_bps, taker_cross_basis_bps) from L1 quotes matching Maker leg selection."""
    if leg_l.ask > 0 and leg_s.bid > 0:
        taker_mid = 0.5 * (leg_l.ask + leg_s.bid)
        taker_exec = ((leg_s.bid - leg_l.ask) / taker_mid * 1e4) if taker_mid > 0 else 0.0
    else:
        taker_exec = 0.0

    l_dex, s_dex = leg_l.venue in DEX_VENUES, leg_s.venue in DEX_VENUES
    maker_is_long = l_dex if l_dex != s_dex else ((leg_l.spread_bps or 0.0) >= (leg_s.spread_bps or 0.0))
    if maker_is_long:
        est_l = min(leg_l.bid, leg_s.mid)
        est_s = leg_s.bid
    else:
        est_l = leg_l.ask
        est_s = max(leg_s.ask, leg_l.mid)
    maker_mid = 0.5 * (est_l + est_s)
    maker_exec = ((est_s - est_l) / maker_mid * 1e4) if (est_l > 0 and est_s > 0 and maker_mid > 0) else 0.0
    return maker_exec, taker_exec


def check_entry_oi_gates(
    leg_l: LegMarketInfo | None,
    leg_s: LegMarketInfo | None,
    policy: CarryPolicy,
) -> str | None:
    """Return skip reason if entry violates DEX OI cap/availability or min_oi_usd, else None."""
    for leg in (leg_l, leg_s):
        if leg is not None and leg.at_oi_cap:
            return "dex_oi_cap"
    for leg in (leg_l, leg_s):
        if leg is not None and leg.oi_cap_unknown:
            return "dex_oi_cap_unavailable"
    min_oi = float(policy.min_oi_usd)
    if min_oi > 0.0:
        if (
            leg_l is None
            or leg_s is None
            or leg_l.oi_usd is None
            or leg_s.oi_usd is None
            or not math.isfinite(leg_l.oi_usd)
            or not math.isfinite(leg_s.oi_usd)
        ):
            return "oi_missing"
        if leg_l.oi_usd < min_oi or leg_s.oi_usd < min_oi:
            return "low_oi"
    return None


def _passes_split_and_market_sanity(leg_l: LegMarketInfo, leg_s: LegMarketInfo, policy: CarryPolicy) -> tuple[bool, str | None]:
    m_l, m_s = leg_l.mid, leg_s.mid
    if m_l <= 0 or m_s <= 0:
        return False, "invalid_mid"
    ratio = m_s / m_l
    dev = float(policy.max_price_ratio_deviation)
    if not (1.0 - dev <= ratio <= 1.0 + dev):
        return False, "price_ratio_mismatch"
    sp_l, sp_s = leg_l.spread_bps, leg_s.spread_bps
    max_sp = float(policy.max_leg_spread_bps)
    if sp_l is None or sp_s is None or sp_l > max_sp or sp_s > max_sp:
        return False, "spread_too_wide"
    if leg_l.at_oi_cap or leg_s.at_oi_cap:
        return False, "dex_oi_cap"
    if leg_l.oi_cap_unknown or leg_s.oi_cap_unknown:
        return False, "dex_oi_cap_unavailable"
    if leg_l.vol24_usd < float(policy.min_24h_vol_usd) or leg_s.vol24_usd < float(policy.min_24h_vol_usd):
        return False, "low_24h_vol"
    oi_err = check_entry_oi_gates(leg_l, leg_s, policy)
    if oi_err is not None:
        return False, oi_err
    if leg_l.vol1h_usd is not None and leg_l.vol1h_usd <= 0:
        return False, "zero_1h_vol_long"
    if leg_s.vol1h_usd is not None and leg_s.vol1h_usd <= 0:
        return False, "zero_1h_vol_short"
    # Detect staggered split/corporate action where one venue jumped >15% in 1h while the other didn't
    if leg_l.prev_1h_price and leg_s.prev_1h_price and leg_l.prev_1h_price > 0 and leg_s.prev_1h_price > 0:
        r_prev = leg_s.prev_1h_price / leg_l.prev_1h_price
        if abs(ratio / r_prev - 1.0) > float(policy.max_1h_split_divergence):
            return False, "split_1h_divergence"
    return True, None


def resolve_leg_funding_rate_bps_h(leg: LegMarketInfo, *, prefer_predicted: bool = False) -> float | None:
    """Resolve effective hourly rate in bps/h, optionally preferring predicted next rate."""
    if prefer_predicted and leg.predicted_rate_bps_h is not None and math.isfinite(leg.predicted_rate_bps_h):
        return float(leg.predicted_rate_bps_h)
    if leg.current_rate_bps_h is not None and math.isfinite(leg.current_rate_bps_h):
        return float(leg.current_rate_bps_h)
    if leg.r8_bps_h is not None and math.isfinite(leg.r8_bps_h):
        return float(leg.r8_bps_h)
    return None


def check_entry_predicted_carry_gate(
    leg_l: LegMarketInfo | None,
    leg_s: LegMarketInfo | None,
    policy: CarryPolicy,
) -> str | None:
    """Return skip reason if opt-in min_predicted_carry_bps_h fails or predicted rates are missing."""
    if policy.min_predicted_carry_bps_h <= Decimal("0"):
        return None
    if (
        leg_l is None
        or leg_s is None
        or leg_l.predicted_rate_bps_h is None
        or leg_s.predicted_rate_bps_h is None
        or not math.isfinite(leg_l.predicted_rate_bps_h)
        or not math.isfinite(leg_s.predicted_rate_bps_h)
    ):
        return "predicted_rate_missing"
    pred_carry = Decimal(str(leg_s.predicted_rate_bps_h)) - Decimal(str(leg_l.predicted_rate_bps_h))
    if pred_carry < policy.min_predicted_carry_bps_h:
        return "low_predicted_carry"
    return None


def _resolve_live_only_leg_rate_bps_h(leg: LegMarketInfo, *, prefer_predicted: bool = False) -> float | None:
    """Resolve real-time or predicted rate without falling back to lagging r8."""
    if prefer_predicted and leg.predicted_rate_bps_h is not None and math.isfinite(leg.predicted_rate_bps_h):
        return float(leg.predicted_rate_bps_h)
    if leg.current_rate_bps_h is not None and math.isfinite(leg.current_rate_bps_h):
        return float(leg.current_rate_bps_h)
    return None


def check_entry_live_carry_gate(
    leg_l: LegMarketInfo | None,
    leg_s: LegMarketInfo | None,
    policy: CarryPolicy,
) -> str | None:
    """Return skip reason if live carry violates min_live_carry_bps_h (or legacy exit_carry_8h_bps_h)."""
    if policy.min_live_carry_bps_h <= Decimal("0"):
        if (
            leg_l is None
            or leg_s is None
            or leg_l.current_rate_bps_h is None
            or leg_s.current_rate_bps_h is None
            or not math.isfinite(leg_l.current_rate_bps_h)
            or not math.isfinite(leg_s.current_rate_bps_h)
        ):
            return None
        if (leg_s.current_rate_bps_h - leg_l.current_rate_bps_h) < float(policy.exit_carry_8h_bps_h):
            return "low_live_carry"
        return None

    if leg_l is None or leg_s is None:
        return "live_rate_missing"
    rate_l = _resolve_live_only_leg_rate_bps_h(leg_l, prefer_predicted=policy.prefer_predicted_funding_rate)
    rate_s = _resolve_live_only_leg_rate_bps_h(leg_s, prefer_predicted=policy.prefer_predicted_funding_rate)
    if rate_l is None or rate_s is None:
        return "live_rate_missing"
    effective_min = max(policy.min_live_carry_bps_h, policy.exit_carry_8h_bps_h)
    c_live = Decimal(str(rate_s)) - Decimal(str(rate_l))
    if c_live < effective_min:
        return "low_live_carry"
    return None


def check_entry_extreme_leg_funding_gate(
    leg_l: LegMarketInfo | None,
    leg_s: LegMarketInfo | None,
    policy: CarryPolicy,
) -> str | None:
    """Reject pairs where either leg carries extreme absolute funding stress (squeeze/blowup risk)."""
    cap = policy.max_abs_leg_funding_bps_h
    if cap <= Decimal("0"):
        return None
    if leg_l is None or leg_s is None:
        return "extreme_leg_funding"
    for leg in (leg_l, leg_s):
        for raw in (leg.current_rate_bps_h, leg.predicted_rate_bps_h, leg.r8_bps_h):
            if raw is None:
                continue
            if not math.isfinite(raw) or abs(Decimal(str(raw))) > cap:
                return "extreme_leg_funding"
    return None


def _resolve_leg_mark_or_mid(leg: LegMarketInfo) -> float | None:
    if math.isfinite(leg.mark_price) and leg.mark_price > 0.0:
        return float(leg.mark_price)
    mid = leg.mid
    if math.isfinite(mid) and mid > 0.0:
        return float(mid)
    return None


class MarkPriceWindowTracker:
    """Maintains rolling slow-snapshot mark-price history per (symbol, venue) and cross-venue median."""

    def __init__(
        self,
        *,
        window_mins: int,
        min_warmup_mins: int | None = None,
        require_multi_venue_init: bool = False,
    ) -> None:
        self.window_mins = max(0, int(window_mins))
        self.window_secs = self.window_mins * 60
        self._explicit_min_warmup_secs: int | None = (
            None if min_warmup_mins is None else max(0, int(min_warmup_mins) * 60)
        )
        self._require_multi_venue_init: bool = bool(require_multi_venue_init)
        self._known_multi_venue_syms: set[str] = set()
        self._leg_samples: dict[tuple[str, str], deque[tuple[int, float]]] = {}
        self._sym_samples: dict[str, deque[tuple[int, float]]] = {}
        self._last_global_prune_ts: int = 0

    def effective_min_warmup_secs(self, window_secs: int) -> int:
        if window_secs <= 0:
            return 0
        if self._explicit_min_warmup_secs is not None:
            return min(window_secs, self._explicit_min_warmup_secs)
        return min(15 * 60, max(1, window_secs // 2), max(60, window_secs // 4))

    @staticmethod
    def _append_sample(dq: deque[tuple[int, float]], ts_s: int, px: float, window_secs: int) -> None:
        if dq and ts_s < dq[-1][0]:
            return
        if dq and dq[-1][0] == ts_s:
            dq[-1] = (ts_s, px)
        else:
            dq.append((ts_s, px))
        cutoff = ts_s - window_secs
        while dq and dq[0][0] < cutoff:
            dq.popleft()

    def observe_snapshot(self, snapshot: Mapping[str, Mapping[str, LegMarketInfo]], *, now_s: int) -> None:
        """Record current slow-snapshot mark prices and periodically prune stale keys."""
        if self.window_secs <= 0:
            return
        ts_s = int(now_s)
        for sym, vmap in snapshot.items():
            if self._require_multi_venue_init:
                if len(vmap) >= 2:
                    self._known_multi_venue_syms.add(sym)
                elif sym not in self._known_multi_venue_syms:
                    continue
            mps: list[float] = []
            for venue, leg in vmap.items():
                px = _resolve_leg_mark_or_mid(leg)
                if px is None:
                    continue
                dq = self._leg_samples.setdefault((sym, venue), deque())
                self._append_sample(dq, ts_s, px, self.window_secs)
                mps.append(px)
            if mps:
                mps.sort()
                n = len(mps)
                med_px = (
                    mps[n // 2]
                    if (n % 2 == 1)
                    else float((Decimal(str(mps[n // 2 - 1])) + Decimal(str(mps[n // 2]))) / Decimal("2"))
                )
                dqs = self._sym_samples.setdefault(sym, deque())
                self._append_sample(dqs, ts_s, med_px, self.window_secs)

        if self._last_global_prune_ts == 0 or (ts_s - self._last_global_prune_ts) >= 300:
            self._last_global_prune_ts = ts_s
            cutoff = ts_s - self.window_secs
            for store in (self._leg_samples, self._sym_samples):
                for key in list(store):
                    dq = store[key]
                    while dq and dq[0][0] < cutoff:
                        dq.popleft()
                    if not dq:
                        store.pop(key, None)

    @staticmethod
    def _window_stats(
        dq: deque[tuple[int, float]] | None,
        *,
        now_s: int,
        window_secs: int,
    ) -> tuple[float, float, int, int]:
        if not dq or window_secs <= 0:
            return 0.0, 0.0, 0, 0
        ts_int = int(now_s)
        cutoff = ts_int - int(window_secs)
        lo = math.inf
        hi = 0.0
        first_t: int | None = None
        last_t: int | None = None
        cnt = 0
        for t, p in dq:
            if cutoff <= t <= ts_int and math.isfinite(p) and p > 0.0:
                if first_t is None:
                    first_t = t
                last_t = t
                if p < lo:
                    lo = p
                if p > hi:
                    hi = p
                cnt += 1
        if cnt == 0 or first_t is None or last_t is None:
            return 0.0, 0.0, 0, 0
        span = (last_t - first_t) if cnt >= 2 else 0
        return lo, hi, span, cnt

    def leg_window_stats(self, symbol: str, venue: str, *, now_s: int, window_secs: int) -> tuple[float, float, int, int]:
        return self._window_stats(self._leg_samples.get((symbol, venue)), now_s=now_s, window_secs=window_secs)

    def symbol_window_stats(self, symbol: str, *, now_s: int, window_secs: int) -> tuple[float, float, int, int]:
        return self._window_stats(self._sym_samples.get(symbol), now_s=now_s, window_secs=window_secs)


def check_entry_price_range_gate(
    leg_l: LegMarketInfo | None,
    leg_s: LegMarketInfo | None,
    policy: CarryPolicy,
    *,
    price_window_tracker: MarkPriceWindowTracker | None,
    now_s: int,
) -> str | None:
    """Block entries with excessive pre-entry mark-price range or incomplete cold-start warmup."""
    max_pct = policy.max_entry_price_range_pct
    if max_pct <= Decimal("0"):
        return None
    window_secs = int(policy.price_range_window_mins) * 60
    if (
        window_secs <= 0
        or price_window_tracker is None
        or price_window_tracker.window_secs < window_secs
        or leg_l is None
        or leg_s is None
    ):
        return "price_range_warmup"

    def _exceeds_range(lo: float, hi: float) -> bool:
        lo_d = Decimal(str(lo))
        hi_d = Decimal(str(hi))
        return lo_d > Decimal("0") and (hi_d - lo_d) * Decimal("100") > max_pct * lo_d

    spans: list[int] = []
    for leg in (leg_l, leg_s):
        px = _resolve_leg_mark_or_mid(leg)
        if px is None:
            return "price_range_warmup"
        lo, hi, span, cnt = price_window_tracker.leg_window_stats(
            leg.symbol, leg.venue, now_s=now_s, window_secs=window_secs
        )
        if cnt >= 1:
            lo_eff = min(lo, px)
            hi_eff = max(hi, px)
            if _exceeds_range(lo_eff, hi_eff):
                return "price_range_exceeded"
        spans.append(span)

    span_l, span_s = spans
    min_warm = price_window_tracker.effective_min_warmup_secs(window_secs)
    if span_l >= min_warm and span_s >= min_warm:
        return None

    sym_lo, sym_hi, sym_span, sym_cnt = price_window_tracker.symbol_window_stats(
        leg_l.symbol, now_s=now_s, window_secs=window_secs
    )
    if sym_cnt >= 2 and _exceeds_range(sym_lo, sym_hi):
        return "price_range_exceeded"
    if max(span_l, span_s, sym_span) < min_warm:
        return "price_range_warmup"
    return None


def _cex_entry_blackout_hit(leg_l: LegMarketInfo, leg_s: LegMarketInfo, policy: CarryPolicy, now_s: int) -> bool:
    """Avoid entering right before a multi-hour CEX settlement if that CEX leg is paying funding."""
    win_s = policy.cex_entry_blackout_before_settle_mins * 60
    if win_s <= 0:
        return False
    for leg, is_long in ((leg_l, True), (leg_s, False)):
        if leg.venue not in CEX_VENUES or leg.interval_h < 2 or leg.next_settle_ts <= 0:
            continue
        if leg.next_settle_ts <= now_s:
            return True
        if leg.next_settle_ts - now_s <= win_s:
            rate = resolve_leg_funding_rate_bps_h(
                leg,
                prefer_predicted=policy.prefer_predicted_funding_rate,
            ) or 0.0
            # Positive rate -> longs pay shorts
            leg_paying = (rate > 0) if is_long else (rate < 0)
            if leg_paying:
                return True
    return False


def _first_future_settle_ts(next_settle_ts: int, iv_h: int, now_s: int) -> int:
    step_s = max(1, int(iv_h)) * 3600
    if next_settle_ts > now_s:
        return int(next_settle_ts)
    if next_settle_ts > 0:
        steps_past = ((int(now_s) - int(next_settle_ts)) // step_s) + 1
        return int(next_settle_ts) + steps_past * step_s
    return ((int(now_s) // step_s) + 1) * step_s


def estimate_first_settle_entry_tax_bps(
    leg_l: LegMarketInfo,
    leg_s: LegMarketInfo,
    now_s: int,
    *,
    prefer_predicted: bool = False,
) -> float:
    """Estimate adverse first-settlement cashflow imbalance ('entry tax') across differing/mid-cycle intervals."""
    max_tax = 0.0
    for pay_leg, pay_is_long, other_leg, other_is_long in (
        (leg_l, True, leg_s, False),
        (leg_s, False, leg_l, True),
    ):
        pay_iv = int(pay_leg.interval_h)
        if pay_iv < 2 or pay_leg.next_settle_ts <= now_s:
            continue
        pay_rate = resolve_leg_funding_rate_bps_h(pay_leg, prefer_predicted=prefer_predicted)
        other_rate = resolve_leg_funding_rate_bps_h(other_leg, prefer_predicted=prefer_predicted)
        if pay_rate is None or other_rate is None:
            continue
        pay_is_paying = (pay_rate > 0.0) if pay_is_long else (pay_rate < 0.0)
        if not pay_is_paying:
            continue

        pay_lump_bps = abs(float(pay_rate)) * float(pay_iv)
        other_iv = max(1, int(other_leg.interval_h))
        other_step_s = other_iv * 3600
        first_other_ts = _first_future_settle_ts(int(other_leg.next_settle_ts), other_iv, int(now_s))

        n_other = (
            0
            if first_other_ts > pay_leg.next_settle_ts
            else (1 + (int(pay_leg.next_settle_ts) - first_other_ts) // other_step_s)
        )
        other_signed_bps_h = (-float(other_rate)) if other_is_long else float(other_rate)
        other_leg_window_bps = float(n_other) * other_signed_bps_h * float(other_iv)
        first_window_net_bps = other_leg_window_bps - pay_lump_bps

        different_interval = pay_iv != other_iv
        partial_cycle = (int(pay_leg.next_settle_ts) - int(now_s)) < (pay_iv * 3600)
        if first_window_net_bps < 0.0 and (different_interval or partial_cycle):
            max_tax = max(max_tax, -first_window_net_bps)
    return max_tax


def estimate_min_hold_window_net_funding_bps(
    leg_l: LegMarketInfo,
    leg_s: LegMarketInfo,
    now_s: int,
    min_hold_h: int,
    *,
    prefer_predicted: bool = False,
) -> tuple[float, bool]:
    """Compute merged signed funding in (now_s, now_s + min_hold_h] and flag post-horizon receiving leg."""
    rate_l = resolve_leg_funding_rate_bps_h(leg_l, prefer_predicted=prefer_predicted)
    rate_s = resolve_leg_funding_rate_bps_h(leg_s, prefer_predicted=prefer_predicted)
    if rate_l is None or rate_s is None:
        return 0.0, False

    horizon_ts = int(now_s) + max(1, int(min_hold_h)) * 3600
    window_net_bps = 0.0
    recv_after_horizon = False
    for leg, is_long, rate in ((leg_l, True, float(rate_l)), (leg_s, False, float(rate_s))):
        iv = max(1, int(leg.interval_h))
        step_s = iv * 3600
        first_ts = _first_future_settle_ts(int(leg.next_settle_ts), iv, int(now_s))
        is_receiving = (rate < 0.0) if is_long else (rate > 0.0)
        if is_receiving and first_ts > horizon_ts:
            recv_after_horizon = True
        n_settle = 0 if first_ts > horizon_ts else (1 + (horizon_ts - first_ts) // step_s)
        signed_bps_h = (-rate) if is_long else rate
        window_net_bps += float(n_settle) * signed_bps_h * float(iv)
    return window_net_bps, recv_after_horizon


def compute_entry_edge_cost_ratio_parts(
    *,
    long_venue: str,
    short_venue: str,
    long_spread_bps: float,
    short_spread_bps: float,
    carry_bps_h: float,
    exec_basis_bps: float,
    entry_tax_bps: float,
    policy: CarryPolicy,
) -> tuple[float, float, float]:
    """Compare min_hold expected carry + executable entry basis against real fee+spread+tax friction."""
    raw_rt_fee = float(policy.fee_pair_raw_rt_bps(long_venue, short_venue))
    rt_cost = float(policy.fee_pair_rt_bps(long_venue, short_venue))
    sp_l = max(0.0, float(long_spread_bps))
    sp_s = max(0.0, float(short_spread_bps))
    friction_bps = max(rt_cost, raw_rt_fee + sp_l + sp_s) + max(0.0, float(entry_tax_bps))
    edge_bps = max(0.0, float(carry_bps_h)) * float(max(1, int(policy.min_hold_h))) + float(exec_basis_bps)
    ratio = (edge_bps / friction_bps) if friction_bps > 0.0 else float("inf")
    return edge_bps, friction_bps, ratio


def compute_entry_edge_cost_ratio(
    leg_l: LegMarketInfo,
    leg_s: LegMarketInfo,
    *,
    carry_bps_h: float,
    exec_basis_bps: float,
    entry_tax_bps: float,
    policy: CarryPolicy,
) -> tuple[float, float, float]:
    """Compare min_hold expected carry + executable entry basis against real fee+spread+tax friction."""
    return compute_entry_edge_cost_ratio_parts(
        long_venue=leg_l.venue,
        short_venue=leg_s.venue,
        long_spread_bps=float(leg_l.spread_bps or 0.0),
        short_spread_bps=float(leg_s.spread_bps or 0.0),
        carry_bps_h=carry_bps_h,
        exec_basis_bps=exec_basis_bps,
        entry_tax_bps=entry_tax_bps,
        policy=policy,
    )


def evaluate_entry_candidates(
    snapshot: Mapping[str, Mapping[str, LegMarketInfo]],
    *,
    open_symbols: set[str],
    venue_notional_used: Mapping[str, Decimal],
    excluded_symbols: set[str],
    policy: CarryPolicy,
    risk: CarryRiskPolicy,
    now_s: int,
    respect_capacity: bool = True,
    vetoed_window_pairs_out: list[tuple[LegMarketInfo, LegMarketInfo]] | None = None,
    skip_reasons_out: dict[str, int] | None = None,
    price_window_tracker: MarkPriceWindowTracker | None = None,
) -> list[EntryCandidate]:
    """Evaluate all ordered multi-venue pairs deterministically and rank by net carry score."""
    if respect_capacity:
        if len(open_symbols) >= risk.max_slots:
            return []
        gross_used = sum(venue_notional_used.values(), Decimal("0"))
        if gross_used + Decimal("2") * risk.leg_notional_usd > risk.max_gross_notional_usd:
            return []

    candidates: list[EntryCandidate] = []
    allowed_ac = set(policy.asset_classes)
    entry_thresh = float(policy.entry_carry_bps_h)
    min_eb = float(policy.min_entry_basis_bps)
    min_exec = float(policy.min_exec_basis_bps)
    taker_fast = float(policy.taker_fast_entry_basis_bps)
    max_eb = float(policy.max_entry_basis_bps)

    for sym, vmap in sorted(snapshot.items()):
        if sym in open_symbols or sym in excluded_symbols:
            continue
        vs = sorted(vmap.keys())
        for i in range(len(vs)):
            for j in range(i + 1, len(vs)):
                v1, v2 = vs[i], vs[j]
                for lv, sv in ((v1, v2), (v2, v1)):
                    leg_l, leg_s = vmap[lv], vmap[sv]
                    if leg_l.asset_class not in allowed_ac or leg_s.asset_class not in allowed_ac:
                        continue
                    cat = _route_cat(lv, sv)
                    if not _route_allowed(cat, policy.route_scope):
                        continue
                    if respect_capacity:
                        if venue_notional_used.get(lv, Decimal("0")) + risk.leg_notional_usd > risk.max_venue_notional_usd:
                            continue
                        if venue_notional_used.get(sv, Decimal("0")) + risk.leg_notional_usd > risk.max_venue_notional_usd:
                            continue
                    ok, skip_reason = _passes_split_and_market_sanity(leg_l, leg_s, policy)
                    if not ok:
                        if skip_reasons_out is not None and skip_reason is not None:
                            skip_reasons_out[skip_reason] = skip_reasons_out.get(skip_reason, 0) + 1
                        continue
                    if leg_l.r8_bps_h is None or leg_s.r8_bps_h is None or leg_l.r24_bps_h is None or leg_s.r24_bps_h is None:
                        continue
                    c8 = leg_s.r8_bps_h - leg_l.r8_bps_h
                    c24 = leg_s.r24_bps_h - leg_l.r24_bps_h
                    if c8 < entry_thresh or c24 < entry_thresh:
                        continue
                    live_err = check_entry_live_carry_gate(leg_l, leg_s, policy)
                    if live_err is not None:
                        if skip_reasons_out is not None:
                            skip_reasons_out[live_err] = skip_reasons_out.get(live_err, 0) + 1
                        continue
                    pred_err = check_entry_predicted_carry_gate(leg_l, leg_s, policy)
                    if pred_err is not None:
                        if skip_reasons_out is not None:
                            skip_reasons_out[pred_err] = skip_reasons_out.get(pred_err, 0) + 1
                        continue
                    extreme_fr_err = check_entry_extreme_leg_funding_gate(leg_l, leg_s, policy)
                    if extreme_fr_err is not None:
                        if skip_reasons_out is not None:
                            skip_reasons_out[extreme_fr_err] = skip_reasons_out.get(extreme_fr_err, 0) + 1
                        continue
                    pr_err = check_entry_price_range_gate(
                        leg_l,
                        leg_s,
                        policy,
                        price_window_tracker=price_window_tracker,
                        now_s=now_s,
                    )
                    if pr_err is not None:
                        if skip_reasons_out is not None:
                            skip_reasons_out[pr_err] = skip_reasons_out.get(pr_err, 0) + 1
                        continue
                    mid = 0.5 * (leg_l.mid + leg_s.mid)
                    basis = (leg_s.mid - leg_l.mid) / mid * 1e4
                    if not (min_eb <= basis <= max_eb):
                        continue
                    maker_exec_b, taker_exec_b = estimate_exec_basis_bps(leg_l, leg_s)
                    if maker_exec_b < min_exec and not (taker_fast > 0 and taker_exec_b >= taker_fast):
                        continue
                    if _cex_entry_blackout_hit(leg_l, leg_s, policy, now_s):
                        continue
                    prefer_pred = policy.prefer_predicted_funding_rate
                    entry_tax_bps = estimate_first_settle_entry_tax_bps(
                        leg_l, leg_s, now_s, prefer_predicted=prefer_pred
                    )
                    if entry_tax_bps > 0.0 and min(c8, c24) * policy.min_hold_h <= entry_tax_bps:
                        continue
                    win_net_bps, recv_after_h = estimate_min_hold_window_net_funding_bps(
                        leg_l, leg_s, now_s, policy.min_hold_h, prefer_predicted=prefer_pred
                    )
                    if recv_after_h and win_net_bps < 0.0 and (-win_net_bps) >= min(c8, c24) * policy.min_hold_h - 1e-12:
                        if vetoed_window_pairs_out is not None:
                            vetoed_window_pairs_out.append((leg_l, leg_s))
                        continue
                    if policy.entry_min_edge_cost_ratio > Decimal("0"):
                        eff_exec_basis = taker_exec_b if (taker_fast > 0 and taker_exec_b >= taker_fast) else maker_exec_b
                        _, _, edge_ratio = compute_entry_edge_cost_ratio(
                            leg_l,
                            leg_s,
                            carry_bps_h=min(c8, c24),
                            exec_basis_bps=eff_exec_basis,
                            entry_tax_bps=entry_tax_bps,
                            policy=policy,
                        )
                        if edge_ratio < float(policy.entry_min_edge_cost_ratio):
                            if skip_reasons_out is not None:
                                skip_reasons_out["low_edge_cost_ratio"] = skip_reasons_out.get("low_edge_cost_ratio", 0) + 1
                            continue
                    rt_cost = float(policy.fee_pair_rt_bps(lv, sv))
                    score = min(c8, c24) - (rt_cost + entry_tax_bps) / 24.0
                    if score <= 0:
                        continue
                    candidates.append(
                        EntryCandidate(
                            symbol=sym,
                            long_venue=lv,
                            short_venue=sv,
                            long_leg=leg_l,
                            short_leg=leg_s,
                            route_cat=cat,
                            carry_8h_bps_h=c8,
                            carry_24h_bps_h=c24,
                            basis_bps=basis,
                            rt_cost_bps=rt_cost,
                            net_score_bps_h=score,
                            entry_tax_bps=entry_tax_bps,
                        )
                    )

    candidates.sort(key=lambda c: (-c.net_score_bps_h, c.symbol, c.long_venue, c.short_venue))
    return candidates


def evaluate_watch_candidates(
    snapshot: Mapping[str, Mapping[str, LegMarketInfo]],
    *,
    strict_candidates: Sequence[EntryCandidate],
    open_symbols: set[str],
    excluded_symbols: set[str],
    policy: CarryPolicy,
    top_k: int,
    min_watch_carry_bps_h: float = 0.35,
) -> list[EntryCandidate]:
    """Expand watchlist with relaxed near-miss symbols for telemetry without affecting strict entry."""
    out = list(strict_candidates)
    strict_syms = {c.symbol for c in strict_candidates}
    if len(strict_syms) >= top_k or min_watch_carry_bps_h <= 0:
        return out

    covered = strict_syms | set(open_symbols)
    allowed_ac = set(policy.asset_classes)
    max_eb = float(policy.max_entry_basis_bps)
    extras: list[tuple[float, float, EntryCandidate]] = []

    for sym, vmap in sorted(snapshot.items()):
        if sym in covered or sym in excluded_symbols:
            continue
        vs = sorted(vmap.keys())
        best_rank: tuple[float, float] | None = None
        best_cand: EntryCandidate | None = None
        for i in range(len(vs)):
            for j in range(i + 1, len(vs)):
                v1, v2 = vs[i], vs[j]
                for lv, sv in ((v1, v2), (v2, v1)):
                    leg_l, leg_s = vmap[lv], vmap[sv]
                    if leg_l.asset_class not in allowed_ac or leg_s.asset_class not in allowed_ac:
                        continue
                    cat = _route_cat(lv, sv)
                    if not _route_allowed(cat, policy.route_scope):
                        continue
                    ok, _ = _passes_split_and_market_sanity(leg_l, leg_s, policy)
                    if not ok:
                        continue
                    if (
                        leg_l.r8_bps_h is None
                        or leg_s.r8_bps_h is None
                        or leg_l.r24_bps_h is None
                        or leg_s.r24_bps_h is None
                    ):
                        continue
                    c8 = leg_s.r8_bps_h - leg_l.r8_bps_h
                    c24 = leg_s.r24_bps_h - leg_l.r24_bps_h
                    hi = max(c8, c24)
                    lo = min(c8, c24)
                    if hi < min_watch_carry_bps_h:
                        continue
                    mid = 0.5 * (leg_l.mid + leg_s.mid)
                    basis = (leg_s.mid - leg_l.mid) / mid * 1e4
                    if abs(basis) > max_eb:
                        continue
                    rank = (hi, lo)
                    if best_rank is None or rank > best_rank:
                        rt_cost = float(policy.fee_pair_rt_bps(lv, sv))
                        best_rank = rank
                        best_cand = EntryCandidate(
                            symbol=sym,
                            long_venue=lv,
                            short_venue=sv,
                            long_leg=leg_l,
                            short_leg=leg_s,
                            route_cat=cat,
                            carry_8h_bps_h=c8,
                            carry_24h_bps_h=c24,
                            basis_bps=basis,
                            rt_cost_bps=rt_cost,
                            net_score_bps_h=lo - rt_cost / 24.0,
                        )
        if best_rank is not None and best_cand is not None:
            extras.append((best_rank[0], best_rank[1], best_cand))

    extras.sort(key=lambda item: (-item[0], -item[1], item[2].symbol, item[2].long_venue, item[2].short_venue))
    needed = max(0, top_k - len(strict_syms))
    out.extend(item[2] for item in extras[:needed])
    return out


def _dual_leg_window_net_funding_bps(
    leg_l: LegMarketInfo,
    leg_s: LegMarketInfo,
    now_s: int,
    end_ts: int,
    *,
    prefer_predicted: bool = False,
) -> float | None:
    """Compute merged signed funding in (now_s, end_ts] across both legs, or None if missing rates."""
    rate_l = resolve_leg_funding_rate_bps_h(leg_l, prefer_predicted=prefer_predicted)
    rate_s = resolve_leg_funding_rate_bps_h(leg_s, prefer_predicted=prefer_predicted)
    if rate_l is None or rate_s is None:
        return None
    window_net_bps = 0.0
    for leg, is_long, rate in ((leg_l, True, float(rate_l)), (leg_s, False, float(rate_s))):
        iv = max(1, int(leg.interval_h))
        step_s = iv * 3600
        first_ts = _first_future_settle_ts(int(leg.next_settle_ts), iv, int(now_s))
        n_settle = 0 if first_ts > end_ts else (1 + (end_ts - first_ts) // step_s)
        signed_bps_h = (-rate) if is_long else rate
        window_net_bps += float(n_settle) * signed_bps_h * float(iv)
    return window_net_bps


def select_cex_exit_defer_ts(
    leg_l: LegMarketInfo,
    leg_s: LegMarketInfo,
    policy: CarryPolicy,
    now_s: int,
    *,
    pinned_defer_ts: int | None = None,
) -> int | None:
    """Return CEX settlement timestamp to defer exit for, honoring dual-leg net check and pinned target."""
    defer_s = policy.cex_exit_defer_before_settle_mins * 60
    if defer_s <= 0:
        return None
    if pinned_defer_ts is not None and now_s >= pinned_defer_ts:
        return None

    prefer_pred = policy.prefer_predicted_funding_rate
    candidates: list[int] = []
    for leg, is_long in ((leg_l, True), (leg_s, False)):
        if leg.venue not in CEX_VENUES or leg.interval_h < 2 or leg.next_settle_ts <= now_s:
            continue
        if leg.next_settle_ts - now_s <= defer_s:
            rate = resolve_leg_funding_rate_bps_h(leg, prefer_predicted=prefer_pred) or 0.0
            leg_receiving = (rate < 0) if is_long else (rate > 0)
            if leg_receiving:
                candidates.append(int(leg.next_settle_ts))
    if not candidates:
        return None

    uniq = sorted(set(candidates))
    if not policy.cex_exit_defer_dual_leg_net:
        return uniq[0]

    if pinned_defer_ts is not None:
        if pinned_defer_ts not in uniq:
            return None
        net_bps = _dual_leg_window_net_funding_bps(
            leg_l, leg_s, now_s, pinned_defer_ts, prefer_predicted=prefer_pred
        )
        return pinned_defer_ts if (net_bps is not None and net_bps > 1e-12) else None

    for target_ts in uniq:
        net_bps = _dual_leg_window_net_funding_bps(
            leg_l, leg_s, now_s, target_ts, prefer_predicted=prefer_pred
        )
        if net_bps is not None and net_bps > 1e-12:
            return target_ts
    return None


def should_exit_carry_decay(
    *,
    opened_ts: int,
    leg_l: LegMarketInfo,
    leg_s: LegMarketInfo,
    policy: CarryPolicy,
    now_s: int,
    pinned_defer_ts: int | None = None,
) -> tuple[bool, str]:
    """Check normal carry-decay exit, honoring min_hold_h and CEX settlement collection deferral."""
    if now_s - opened_ts < policy.min_hold_h * 3600:
        return False, "min_hold_active"
    if leg_l.r8_bps_h is None or leg_s.r8_bps_h is None:
        return False, "missing_r8"
    c8 = leg_s.r8_bps_h - leg_l.r8_bps_h
    if c8 >= float(policy.exit_carry_8h_bps_h):
        return False, "carry_healthy"

    # Defer normal carry_decay exit if a >=2h CEX leg is due to RECEIVE funding within defer window
    if select_cex_exit_defer_ts(leg_l, leg_s, policy, now_s, pinned_defer_ts=pinned_defer_ts) is not None:
        return False, "defer_collect_cex_settlement"
    return True, "carry_decay"


def _extract_valid_bbo(
    bbo: tuple[float, float] | None,
    leg: LegMarketInfo | None,
) -> tuple[float, float] | None:
    raw = bbo if bbo is not None else ((leg.bid, leg.ask) if leg is not None else None)
    if raw is None or len(raw) != 2:
        return None
    try:
        bid = float(raw[0])
        ask = float(raw[1])
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0.0 and ask >= bid):
        return None
    return bid, ask


def estimate_exec_close_basis_bps(
    long_bid: float | Decimal | None,
    short_ask: float | Decimal | None,
) -> float | None:
    """Compute executable close basis (short_ask - long_bid) / mid * 1e4 matching entry basis sign."""
    if long_bid is None or short_ask is None:
        return None
    try:
        lb = float(long_bid)
        sa = float(short_ask)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lb) and math.isfinite(sa) and lb > 0.0 and sa > 0.0):
        return None
    mid = 0.5 * (lb + sa)
    if not (math.isfinite(mid) and mid > 0.0):
        return None
    return (sa - lb) / mid * 1e4


def compute_basis_harvest_net_gain_bps(
    *,
    entry_exec_basis_bps: float,
    long_bbo: tuple[float, float] | None = None,
    short_bbo: tuple[float, float] | None = None,
    leg_l: LegMarketInfo | None = None,
    leg_s: LegMarketInfo | None = None,
    policy: CarryPolicy | None = None,
    rt_fee_bps: float | Decimal | None = None,
) -> float | None:
    """Compute net basis convergence gain in bps from live executable close BBO minus round-trip fees."""
    try:
        entry_val = float(entry_exec_basis_bps)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(entry_val):
        return None
    bbo_l = _extract_valid_bbo(long_bbo, leg_l)
    bbo_s = _extract_valid_bbo(short_bbo, leg_s)
    if bbo_l is None or bbo_s is None:
        return None
    close_basis_bps = estimate_exec_close_basis_bps(bbo_l[0], bbo_s[1])
    if close_basis_bps is None or not math.isfinite(close_basis_bps):
        return None
    if rt_fee_bps is not None:
        try:
            fee_bps = float(rt_fee_bps)
        except (TypeError, ValueError):
            return None
    elif policy is not None and leg_l is not None and leg_s is not None:
        fee_bps = float(policy.fee_pair_rt_bps(leg_l.venue, leg_s.venue))
    else:
        return None
    if not (math.isfinite(fee_bps) and fee_bps >= 0.0):
        return None
    return entry_val - close_basis_bps - fee_bps


def should_exit_basis_harvest(
    *,
    entry_exec_basis_bps: float,
    leg_l: LegMarketInfo | None,
    leg_s: LegMarketInfo | None,
    policy: CarryPolicy,
    now_s: int,
    long_bbo: tuple[float, float] | None = None,
    short_bbo: tuple[float, float] | None = None,
    rt_fee_bps: float | Decimal | None = None,
    pinned_defer_ts: int | None = None,
) -> tuple[bool, str]:
    """Check executable-BBO basis convergence harvest exit, carry hurdle, and CEX settlement deferral."""
    min_net_bps = float(policy.basis_harvest_min_net_bps)
    if not math.isfinite(min_net_bps) or min_net_bps <= 0.0:
        return False, "basis_harvest_disabled"

    net_gain_bps = compute_basis_harvest_net_gain_bps(
        entry_exec_basis_bps=entry_exec_basis_bps,
        long_bbo=long_bbo,
        short_bbo=short_bbo,
        leg_l=leg_l,
        leg_s=leg_s,
        policy=policy,
        rt_fee_bps=rt_fee_bps,
    )
    if net_gain_bps is None:
        return False, "invalid_close_bbo"
    if net_gain_bps < min_net_bps:
        return False, "basis_gain_below_min"

    horizon_h = float(policy.basis_harvest_horizon_h)
    if math.isfinite(horizon_h) and horizon_h > 0.0:
        carry_vals: list[float] = []
        if leg_l is not None and leg_s is not None:
            if leg_l.r8_bps_h is not None and leg_s.r8_bps_h is not None:
                c8 = float(leg_s.r8_bps_h) - float(leg_l.r8_bps_h)
                if math.isfinite(c8):
                    carry_vals.append(c8)
            rate_l = resolve_leg_funding_rate_bps_h(
                leg_l,
                prefer_predicted=policy.prefer_predicted_funding_rate,
            )
            rate_s = resolve_leg_funding_rate_bps_h(
                leg_s,
                prefer_predicted=policy.prefer_predicted_funding_rate,
            )
            if rate_l is not None and rate_s is not None:
                live_c = float(rate_s) - float(rate_l)
                if math.isfinite(live_c):
                    carry_vals.append(live_c)
        if not carry_vals:
            return False, "missing_carry_rate"
        expected_carry_bps = max(0.0, max(carry_vals)) * horizon_h
        if not (net_gain_bps > expected_carry_bps):
            return False, "carry_opportunity_exceeds_harvest"

    if leg_l is not None and leg_s is not None:
        defer_ts = select_cex_exit_defer_ts(
            leg_l,
            leg_s,
            policy,
            now_s,
            pinned_defer_ts=pinned_defer_ts,
        )
        if defer_ts is not None:
            net_win = _dual_leg_window_net_funding_bps(
                leg_l,
                leg_s,
                now_s,
                defer_ts,
                prefer_predicted=policy.prefer_predicted_funding_rate,
            )
            if net_win is None or net_win > 1e-12:
                return False, "defer_collect_cex_settlement"
    elif pinned_defer_ts is not None and now_s < pinned_defer_ts:
        return False, "defer_collect_cex_settlement"

    return True, "basis_harvest"


@dataclass
class _HarvestDebounceState:
    started_ts: int | None = None
    last_ok_ts: int | None = None
    cooldown_until_ts: int = 0


class BasisHarvestDebounceTracker:
    """Debounces OPEN -> CLOSING(basis_harvest) triggers with confirmation duration and post-bounce cooldown."""

    def __init__(
        self,
        *,
        confirm_secs: int = 0,
        bounce_cooldown_secs: int = 0,
        max_gap_secs: int = 15,
    ) -> None:
        self.confirm_secs = max(0, int(confirm_secs))
        self.bounce_cooldown_secs = max(0, int(bounce_cooldown_secs))
        self.max_gap_secs = max(1, int(max_gap_secs))
        self._states: dict[str, _HarvestDebounceState] = {}

    def prune(self, active_position_ids: Iterable[str]) -> None:
        keep = set(active_position_ids)
        for pid in list(self._states):
            if pid not in keep:
                self._states.pop(pid, None)

    def reset_confirm(self, position_id: str) -> None:
        st = self._states.get(position_id)
        if st is not None:
            st.started_ts = None
            st.last_ok_ts = None

    def clear(self, position_id: str) -> None:
        self._states.pop(position_id, None)

    def record_bounce(self, position_id: str, now_s: int) -> None:
        st = self._states.setdefault(position_id, _HarvestDebounceState())
        st.started_ts = None
        st.last_ok_ts = None
        if self.bounce_cooldown_secs > 0:
            until = int(now_s) + self.bounce_cooldown_secs
            if until > st.cooldown_until_ts:
                st.cooldown_until_ts = until

    def observe(self, *, position_id: str, eligible: bool, now_s: int) -> tuple[bool, str]:
        now_i = int(now_s)
        st = self._states.setdefault(position_id, _HarvestDebounceState())
        if not eligible:
            st.started_ts = None
            st.last_ok_ts = None
            return False, "not_eligible"
        if st.cooldown_until_ts > 0 and now_i < st.cooldown_until_ts:
            st.started_ts = None
            st.last_ok_ts = None
            return False, "basis_harvest_bounce_cooldown"
        if self.confirm_secs <= 0:
            st.started_ts = None
            st.last_ok_ts = None
            return True, "basis_harvest"
        if (
            st.started_ts is None
            or st.last_ok_ts is None
            or now_i < st.last_ok_ts
            or (now_i - st.last_ok_ts) > self.max_gap_secs
        ):
            st.started_ts = now_i
            st.last_ok_ts = now_i
            return False, "basis_harvest_confirming"
        st.last_ok_ts = now_i
        if (now_i - st.started_ts) >= self.confirm_secs:
            st.started_ts = None
            st.last_ok_ts = None
            return True, "basis_harvest"
        return False, "basis_harvest_confirming"


class SubscriptionManager:
    """Dynamically maintains Fast-Layer BBO subscriptions with hysteresis to keep memory <300MB."""

    def __init__(self, *, top_k: int = 15, unsubscribe_hysteresis_secs: int = 600) -> None:
        self.top_k = top_k
        self.hysteresis_secs = unsubscribe_hysteresis_secs
        self._subscribed: set[str] = set()
        self._last_wanted_ts: dict[str, int] = {}

    @property
    def active_instruments(self) -> frozenset[str]:
        return frozenset(self._subscribed)

    def reconcile(
        self,
        *,
        open_instrument_ids: set[str],
        ranked_candidates: list[EntryCandidate],
        now_s: int,
    ) -> tuple[list[str], list[str]]:
        """Return (to_subscribe, to_unsubscribe) while pinning open positions immediately."""
        wanted: set[str] = set(open_instrument_ids)
        seen_syms: set[str] = set()
        for c in ranked_candidates:
            wanted.add(c.long_leg.instrument_id)
            wanted.add(c.short_leg.instrument_id)
            seen_syms.add(c.symbol)
            if len(seen_syms) >= self.top_k:
                break

        for iid in wanted:
            self._last_wanted_ts[iid] = now_s

        to_sub = sorted(wanted - self._subscribed)
        to_unsub: list[str] = []
        for iid in sorted(self._subscribed - wanted):
            last_t = self._last_wanted_ts.get(iid, 0)
            if now_s - last_t >= self.hysteresis_secs:
                to_unsub.append(iid)

        self._subscribed.update(to_sub)
        self._subscribed.difference_update(to_unsub)
        return to_sub, to_unsub


DEFAULT_DEX_SPREAD_CACHE_TTL_SECS = 1800


class ObservedSpreadCache:
    """Caches positive observed L1 spreads (bps) per instrument for slow-snapshot DEX fusion."""

    def __init__(self, *, ttl_secs: float = DEFAULT_DEX_SPREAD_CACHE_TTL_SECS) -> None:
        self.ttl_secs = max(0.0, float(ttl_secs))
        self._entries: dict[str, tuple[float, float]] = {}

    def observe(self, instrument_id: str, bid: float, ask: float, now_s: float) -> None:
        if not (math.isfinite(bid) and math.isfinite(ask) and math.isfinite(now_s)):
            return
        if bid <= 0.0 or ask <= bid:
            return
        mid = 0.5 * (bid + ask)
        if not math.isfinite(mid) or mid <= 0.0:
            return
        spread_bps = (ask - bid) / mid * 1e4
        if not math.isfinite(spread_bps) or spread_bps <= 0.0:
            return
        prev = self._entries.get(instrument_id)
        if prev is not None and float(now_s) < prev[1]:
            return
        self._entries[instrument_id] = (spread_bps, float(now_s))

    def get_spread_bps(self, instrument_id: str, now_s: float) -> float | None:
        entry = self._entries.get(instrument_id)
        if entry is None or not math.isfinite(now_s) or self.ttl_secs <= 0.0:
            return None
        spread_bps, ts_s = entry
        age = float(now_s) - ts_s
        if age < -5.0 or age > self.ttl_secs:
            return None
        return spread_bps


def apply_dex_spread_to_leg(
    leg: LegMarketInfo,
    *,
    observed_cache: ObservedSpreadCache | None,
    default_spread_bps: float,
    now_s: float,
) -> tuple[LegMarketInfo, str | None]:
    """Synthesize conservative bid/ask for degenerate (b == a) DEX slow-snapshot legs."""
    if default_spread_bps <= 0.0 or leg.venue not in DEX_VENUES:
        return leg, None
    if not (math.isfinite(leg.bid) and math.isfinite(leg.ask)) or leg.bid <= 0.0 or leg.ask <= 0.0:
        return leg, None
    if leg.bid != leg.ask:
        return leg, None

    obs_sp = observed_cache.get_spread_bps(leg.instrument_id, now_s) if observed_cache is not None else None
    if obs_sp is not None and math.isfinite(obs_sp) and obs_sp > 0.0:
        sp_bps = obs_sp
        source = "observed"
    else:
        sp_bps = float(default_spread_bps)
        source = "prior"

    mid = leg.mid
    if not math.isfinite(mid) or mid <= 0.0:
        return leg, None
    half = mid * (sp_bps / 20000.0)
    syn_bid = mid - half
    syn_ask = mid + half
    if not (math.isfinite(syn_bid) and math.isfinite(syn_ask)) or syn_bid <= 0.0 or syn_ask <= syn_bid:
        return leg, None
    return LegMarketInfo(**{**leg.__dict__, "bid": syn_bid, "ask": syn_ask}), source
