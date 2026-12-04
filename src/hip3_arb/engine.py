"""Decision engine, preflight reconciliation, WS bulk_orders execution, and mismatch recovery."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
import json
import sys
import time
from typing import Any
from zoneinfo import ZoneInfo

from eth_account import Account

from .config import Hip3ArbPlan
from .hl_wire import (
    BulkOrderOutcome,
    HL_WS_URL,
    KeepAliveInfoClient,
    LegFillResult,
    WsExecClient,
    build_order_wire,
    compute_common_qty,
    format_hl_px,
    format_hl_sz,
    ws_connect,
)
from .ledger import DailyStateRecord, Hip3ArbLedger, PositionRecord, utc_day_from_ms
from .limits import HARD_MIN_ENTRY_EDGE_BPS

CST_TZ = timezone(timedelta(hours=8))
NY_TZ = ZoneInfo("America/New_York")
MIN_EXIT_ORDER_USD = Decimal("10.5")


@dataclass(frozen=True)
class PairMeta:
    pair: str
    group: str  # "para" | "io"
    thin_coin: str
    xyz_coin: str
    thin_asset: int
    xyz_asset: int
    thin_sz_dec: int
    xyz_sz_dec: int
    thin_only_isolated: bool
    xyz_only_isolated: bool


@dataclass(frozen=True)
class BboQuote:
    coin: str
    l1_ms: int
    local_ms: int
    bid_px: Decimal
    bid_sz: Decimal
    ask_px: Decimal
    ask_sz: Decimal

    @property
    def mid_px(self) -> Decimal:
        return (self.bid_px + self.ask_px) / Decimal("2")


@dataclass(frozen=True)
class AssetCtx:
    coin: str
    oracle_px: Decimal
    mark_px: Decimal
    funding: Decimal  # hourly funding rate fraction
    fetched_ms: int


@dataclass(frozen=True)
class EntryDecision:
    approved: bool
    reason: str
    direction: str | None = None  # "buy_thin" | "sell_thin"
    qty: Decimal = Decimal("0")
    edge_bps: Decimal = Decimal("0")
    req_edge_bps: Decimal = Decimal("0")
    net_funding_bps_h: Decimal = Decimal("0")
    thin_ref_px: Decimal = Decimal("0")
    xyz_ref_px: Decimal = Decimal("0")
    lead_lag_boosted: bool = False


@dataclass(frozen=True)
class ExitDecision:
    should_exit: bool
    reason: str
    exec_close_bps: Decimal
    net_funding_bps_h: Decimal
    slippage_scale: Decimal = Decimal("1")


def session_entry_threshold(
    now_utc: datetime,
    plan: Hip3ArbPlan,
    pair_group: str,
) -> tuple[Decimal, bool]:
    """Compute required entry edge (bps) and weekend flag (NY RTH vs offhours, CST weekend)."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    cst = now_utc.astimezone(CST_TZ)
    wd = cst.weekday()  # Mon=0 .. Sun=6
    t = cst.time()

    is_weekend = (
        (wd == 5 and t >= dt_time(8, 0))
        or wd == 6
        or (wd == 0 and t < dt_time(6, 0))
    )
    if is_weekend:
        req = plan.policy.weekend_entry_edge_bps
    else:
        ny = now_utc.astimezone(NY_TZ)
        is_us_rth = ny.weekday() < 5 and dt_time(9, 30) <= ny.time() < dt_time(16, 0)
        req = plan.limits.min_entry_edge_bps if is_us_rth else plan.policy.offhours_entry_edge_bps

    if pair_group == "io":
        req = max(req, plan.policy.io_min_entry_edge_bps)
    return req, is_weekend


def compute_net_funding_bps_h(
    direction: str,
    thin_funding: Decimal,
    xyz_funding: Decimal,
) -> Decimal:
    """Return net hourly funding carry in bps/h (positive funding means longs pay shorts)."""
    if direction == "buy_thin":
        # Long thin (pay thin_funding), Short xyz (receive xyz_funding)
        return (xyz_funding - thin_funding) * Decimal("10000")
    # sell_thin: Short thin (receive thin_funding), Long xyz (pay xyz_funding)
    return (thin_funding - xyz_funding) * Decimal("10000")


def compute_executable_edges(thin_quote: BboQuote, xyz_quote: BboQuote) -> tuple[Decimal, Decimal]:
    """Return (buy_thin_bps, sell_thin_bps) using executable BBO touch prices."""
    buy_thin_bps = (xyz_quote.bid_px - thin_quote.ask_px) / thin_quote.ask_px * Decimal("10000")
    sell_thin_bps = (thin_quote.bid_px - xyz_quote.ask_px) / xyz_quote.ask_px * Decimal("10000")
    return buy_thin_bps, sell_thin_bps


def compute_close_edge_bps(direction: str, thin_quote: BboQuote, xyz_quote: BboQuote) -> Decimal:
    """Executable closing spread (bps): positive means closing adds profit, negative is closing cost."""
    buy_thin_bps, sell_thin_bps = compute_executable_edges(thin_quote, xyz_quote)
    return sell_thin_bps if direction == "buy_thin" else buy_thin_bps


def evaluate_entry(
    *,
    pair_meta: PairMeta,
    thin_quote: BboQuote | None,
    xyz_quote: BboQuote | None,
    thin_ctx: AssetCtx | None,
    xyz_ctx: AssetCtx | None,
    xyz_prev_mid_1s: Decimal | None,
    now_ms: int,
    now_utc: datetime,
    plan: Hip3ArbPlan,
    daily_state: DailyStateRecord,
    open_positions: list[PositionRecord],
    last_pair_action_ms: int | None,
) -> EntryDecision:
    """Evaluate all safety, oracle, funding, session, depth, and edge gates for entry."""
    if daily_state.halted:
        return EntryDecision(False, f"halted:{daily_state.halt_reason}")
    if daily_state.realized_pnl_usd <= -plan.limits.max_daily_loss_usd:
        return EntryDecision(False, "daily_loss_limit")
    if last_pair_action_ms is not None and (now_ms - last_pair_action_ms) < plan.policy.pair_cooldown_secs * 1000:
        return EntryDecision(False, "cooldown")
    if thin_quote is None or xyz_quote is None or thin_ctx is None or xyz_ctx is None:
        return EntryDecision(False, "missing_market_data")

    stale_ms = int(plan.runtime.quote_stale_secs * Decimal("1000"))
    ctx_stale_ms = max(stale_ms * 4, plan.runtime.ctx_refresh_secs * 3000)
    if (now_ms - thin_quote.local_ms) > stale_ms or (now_ms - xyz_quote.local_ms) > stale_ms:
        return EntryDecision(False, "stale_bbo")
    if (now_ms - thin_ctx.fetched_ms) > ctx_stale_ms or (now_ms - xyz_ctx.fetched_ms) > ctx_stale_ms:
        return EntryDecision(False, "stale_ctx")

    if xyz_ctx.oracle_px <= 0 or thin_ctx.oracle_px <= 0:
        return EntryDecision(False, "invalid_oracle")
    ora_diff_bps = abs(thin_ctx.oracle_px - xyz_ctx.oracle_px) / xyz_ctx.oracle_px * Decimal("10000")
    if ora_diff_bps > plan.limits.max_oracle_divergence_bps:
        return EntryDecision(False, "oracle_divergence")

    buy_thin_bps, sell_thin_bps = compute_executable_edges(thin_quote, xyz_quote)
    if buy_thin_bps >= sell_thin_bps:
        direction, edge_bps = "buy_thin", buy_thin_bps
    else:
        direction, edge_bps = "sell_thin", sell_thin_bps

    same_pair_open = [p for p in open_positions if p.pair == pair_meta.pair]
    if any(p.direction != direction for p in same_pair_open):
        return EntryDecision(False, "opposing_position_open")

    open_pairs_set = {p.pair for p in open_positions}
    if pair_meta.pair not in open_pairs_set and len(open_pairs_set) >= plan.limits.max_concurrent_pairs:
        return EntryDecision(False, "max_concurrent_pairs")

    clip_usd = plan.clip_for_pair(pair_meta.pair)
    pair_single_usd = sum((p.thin_qty * p.thin_entry_px for p in same_pair_open), Decimal("0"))
    if pair_single_usd + clip_usd > plan.limits.max_pair_notional_usd:
        return EntryDecision(False, "max_pair_notional")

    gross_usd = sum(
        (p.thin_qty * p.thin_entry_px + p.xyz_qty * p.xyz_entry_px for p in open_positions),
        Decimal("0"),
    )
    if gross_usd + clip_usd * Decimal("2") > plan.limits.max_gross_notional_usd:
        return EntryDecision(False, "max_gross_notional")

    req_edge, is_weekend = session_entry_threshold(now_utc, plan, pair_meta.group)
    net_fund = compute_net_funding_bps_h(direction, thin_ctx.funding, xyz_ctx.funding)
    if is_weekend and net_fund < Decimal("0"):
        return EntryDecision(False, "weekend_neg_funding", direction=direction, net_funding_bps_h=net_fund)
    if net_fund < plan.limits.min_net_funding_bps_h:
        return EntryDecision(False, "neg_funding_gate", direction=direction, net_funding_bps_h=net_fund)

    lead_lag_boosted = False
    if xyz_prev_mid_1s is not None and xyz_prev_mid_1s > 0:
        xyz_mid = xyz_quote.mid_px
        fav_move_bps = (
            ((xyz_mid - xyz_prev_mid_1s) / xyz_prev_mid_1s * Decimal("10000"))
            if direction == "buy_thin"
            else ((xyz_prev_mid_1s - xyz_mid) / xyz_prev_mid_1s * Decimal("10000"))
        )
        if fav_move_bps <= -plan.policy.adverse_xyz_1s_block_bps:
            return EntryDecision(
                False,
                "adverse_xyz_momentum",
                direction=direction,
                edge_bps=edge_bps,
                req_edge_bps=req_edge,
                net_funding_bps_h=net_fund,
            )
        if fav_move_bps >= plan.policy.lead_lag_xyz_1s_bps:
            req_edge = max(HARD_MIN_ENTRY_EDGE_BPS, req_edge - plan.policy.lead_lag_boost_bps)
            lead_lag_boosted = True

    if edge_bps < req_edge:
        return EntryDecision(
            False,
            "edge_below_threshold",
            direction=direction,
            edge_bps=edge_bps,
            req_edge_bps=req_edge,
            net_funding_bps_h=net_fund,
        )

    eff_clip_usd = (
        min(clip_usd, plan.limits.max_unhedged_usd)
        if edge_bps < plan.policy.bulk_entry_edge_bps
        else clip_usd
    )

    if direction == "buy_thin":
        thin_px, thin_l1_sz, xyz_px = thin_quote.ask_px, thin_quote.ask_sz, xyz_quote.bid_px
    else:
        thin_px, thin_l1_sz, xyz_px = thin_quote.bid_px, thin_quote.bid_sz, xyz_quote.ask_px

    qty = compute_common_qty(
        clip_usd=eff_clip_usd,
        thin_px=thin_px,
        xyz_px=xyz_px,
        thin_sz_dec=pair_meta.thin_sz_dec,
        xyz_sz_dec=pair_meta.xyz_sz_dec,
        thin_l1_sz=thin_l1_sz,
        max_l1_fraction=plan.policy.max_l1_fraction,
    )
    if qty is None:
        return EntryDecision(
            False,
            "insufficient_depth_or_min_notional",
            direction=direction,
            edge_bps=edge_bps,
            req_edge_bps=req_edge,
            net_funding_bps_h=net_fund,
        )

    return EntryDecision(
        approved=True,
        reason="ok",
        direction=direction,
        qty=qty,
        edge_bps=edge_bps,
        req_edge_bps=req_edge,
        net_funding_bps_h=net_fund,
        thin_ref_px=thin_px,
        xyz_ref_px=xyz_px,
        lead_lag_boosted=lead_lag_boosted,
    )


def evaluate_exit(
    *,
    pos: PositionRecord,
    thin_quote: BboQuote,
    xyz_quote: BboQuote,
    thin_ctx: AssetCtx,
    xyz_ctx: AssetCtx,
    now_ms: int,
    plan: Hip3ArbPlan,
    xyz_prev_mid_1s: Decimal | None = None,
) -> tuple[ExitDecision, int | None]:
    """Evaluate convergence, persistent negative funding, and max-hold exit rules."""
    exec_close_bps = compute_close_edge_bps(pos.direction, thin_quote, xyz_quote)
    net_fund = compute_net_funding_bps_h(pos.direction, thin_ctx.funding, xyz_ctx.funding)

    if net_fund < plan.limits.min_net_funding_bps_h:
        neg_since = pos.neg_funding_since_ms if pos.neg_funding_since_ms is not None else now_ms
    else:
        neg_since = None

    stale_ms = int(plan.runtime.quote_stale_secs * Decimal("1000"))
    if (now_ms - thin_quote.local_ms) > stale_ms or (now_ms - xyz_quote.local_ms) > stale_ms:
        return ExitDecision(False, "stale_bbo", Decimal("0"), net_fund), neg_since

    hold_secs = Decimal(now_ms - pos.opened_ms) / Decimal("1000")
    hold_h = hold_secs / Decimal("3600")

    adverse_exit = False
    if xyz_prev_mid_1s is not None and xyz_prev_mid_1s > 0:
        xyz_mid = xyz_quote.mid_px
        # buy_thin closes by buying xyz (hurt by xyz rising); sell_thin closes by selling xyz (hurt by xyz falling)
        adv_exit_bps = (
            ((xyz_mid - xyz_prev_mid_1s) / xyz_prev_mid_1s * Decimal("10000"))
            if pos.direction == "buy_thin"
            else ((xyz_prev_mid_1s - xyz_mid) / xyz_prev_mid_1s * Decimal("10000"))
        )
        adverse_exit = adv_exit_bps >= plan.policy.adverse_xyz_1s_block_bps

    blocked_by_adverse = False
    if hold_secs >= Decimal(plan.policy.min_hold_secs):
        eff_close_cost = (
            max(plan.policy.close_cost_bps, plan.policy.high_edge_close_cost_bps)
            if pos.entry_edge_bps >= plan.policy.high_edge_entry_bps
            else plan.policy.close_cost_bps
        )
        if exec_close_bps >= plan.policy.fast_profit_exit_bps:
            if not adverse_exit:
                return ExitDecision(True, "fast_profit", exec_close_bps, net_fund, Decimal("1")), neg_since
            blocked_by_adverse = True
        elif exec_close_bps >= -eff_close_cost:
            if not adverse_exit:
                return ExitDecision(True, "converged", exec_close_bps, net_fund, Decimal("1")), neg_since
            blocked_by_adverse = True

    if (
        hold_h >= plan.policy.neg_funding_exit_hold_h
        and neg_since is not None
        and Decimal(now_ms - neg_since) >= plan.policy.neg_funding_exit_persist_h * Decimal("3600000")
        and exec_close_bps >= -plan.policy.neg_funding_exit_close_cost_bps
    ):
        return ExitDecision(True, "neg_funding_exit", exec_close_bps, net_fund, Decimal("1")), neg_since

    if hold_h >= Decimal(plan.limits.max_hold_hours + 4) and exec_close_bps >= Decimal("-30.0"):
        return ExitDecision(True, "max_hold_emergency", exec_close_bps, net_fund, Decimal("1.5")), neg_since

    if hold_h >= Decimal(plan.limits.max_hold_hours) and exec_close_bps >= -plan.policy.max_hold_exit_close_cost_bps:
        return ExitDecision(True, "max_hold", exec_close_bps, net_fund, Decimal("1.2")), neg_since

    return ExitDecision(False, "adverse_xyz_momentum" if blocked_by_adverse else "hold", exec_close_bps, net_fund), neg_since


def build_single_leg_wire(
    *,
    asset: int,
    sz_dec: int,
    is_buy: bool,
    qty: Decimal,
    quote: BboQuote,
    slippage_bps: Decimal,
    reduce_only: bool,
) -> dict[str, Any]:
    """Build one Hyperliquid IOC OrderWire anchored to live BBO touch price."""
    base = quote.ask_px if is_buy else quote.bid_px
    lim_raw = (
        base * (Decimal("1") + slippage_bps / Decimal("10000"))
        if is_buy
        else base * (Decimal("1") - slippage_bps / Decimal("10000"))
    )
    px_str = format_hl_px(lim_raw, sz_dec, round_up=is_buy)
    sz_str = format_hl_sz(qty, sz_dec)
    return build_order_wire(asset, is_buy, px_str, sz_str, reduce_only, "Ioc")


def build_pair_order_wires(
    *,
    pair_meta: PairMeta,
    direction: str,
    is_exit: bool,
    qty: Decimal,
    thin_quote: BboQuote,
    xyz_quote: BboQuote,
    thin_slippage_bps: Decimal,
    xyz_slippage_bps: Decimal,
) -> list[dict[str, Any]]:
    """Build [thin_wire, xyz_wire] IOC orders with canonical HL rounding."""
    # Entry buy_thin => buy thin, sell xyz. Exit buy_thin => sell thin, buy xyz.
    thin_is_buy = (direction == "buy_thin") if not is_exit else (direction == "sell_thin")
    xyz_is_buy = not thin_is_buy
    return [
        build_single_leg_wire(
            asset=pair_meta.thin_asset,
            sz_dec=pair_meta.thin_sz_dec,
            is_buy=thin_is_buy,
            qty=qty,
            quote=thin_quote,
            slippage_bps=thin_slippage_bps,
            reduce_only=is_exit,
        ),
        build_single_leg_wire(
            asset=pair_meta.xyz_asset,
            sz_dec=pair_meta.xyz_sz_dec,
            is_buy=xyz_is_buy,
            qty=qty,
            quote=xyz_quote,
            slippage_bps=xyz_slippage_bps,
            reduce_only=is_exit,
        ),
    ]


def _select_xyz_mid_1s(hist: deque[tuple[int, Decimal]] | None, now_ms: int) -> Decimal | None:
    """Return the mid sample in effect ~1s before now_ms (falling back to oldest >=700ms warm-up sample)."""
    if not hist:
        return None
    target_ms = now_ms - 1000
    at_or_before_1s: Decimal | None = None
    oldest_ge_700: Decimal | None = None
    for ts, mid in hist:
        if ts <= target_ms:
            at_or_before_1s = mid
        if oldest_ge_700 is None and (now_ms - ts) >= 700:
            oldest_ge_700 = mid
    return at_or_before_1s if at_or_before_1s is not None else oldest_ge_700


def _safe_leg(out: BulkOrderOutcome, idx: int) -> LegFillResult:
    if 0 <= idx < len(out.legs):
        return out.legs[idx]
    return LegFillResult(Decimal("0"), Decimal("0"), None, "error", f"missing_leg_status:{idx}")


def reconcile_positions(
    exchange_sizes: dict[str, Decimal],
    db_sizes: dict[str, Decimal],
    sz_decimals_by_coin: dict[str, int],
    open_orders: list[dict[str, Any]],
) -> list[str]:
    """Compare live exchange net sizes against SQLite OPEN positions; return error strings."""
    errors: list[str] = []
    if open_orders:
        coins = sorted({str(o.get("coin", "?")) for o in open_orders})
        errors.append(f"unexpected openOrders on tracked dexes ({len(open_orders)}): {coins}")

    for coin in sorted(set(db_sizes) - set(sz_decimals_by_coin)):
        errors.append(f"ledger OPEN position outside configured universe on {coin}: sqlite={db_sizes[coin]}")

    all_coins = sorted((set(exchange_sizes) | set(db_sizes)) & set(sz_decimals_by_coin))
    for coin in all_coins:
        ex_sz = exchange_sizes.get(coin, Decimal("0"))
        db_sz = db_sizes.get(coin, Decimal("0"))
        step = Decimal(10) ** (-sz_decimals_by_coin[coin])
        if abs(ex_sz - db_sz) > step:
            errors.append(f"position mismatch on {coin}: exchange={ex_sz} vs sqlite={db_sz}")
    return errors


def discover_pairs(info: KeepAliveInfoClient, plan: Hip3ArbPlan) -> list[PairMeta]:
    """Resolve asset indices, szDecimals, and isolation flags from HL perpDexs + meta."""
    dexs = info.perp_dexs()
    dex_meta: dict[str, dict[str, dict[str, Any]]] = {}
    for idx, d in enumerate(dexs):
        if isinstance(d, dict) and d.get("name") in ("xyz", "para", "io"):
            dn = str(d["name"])
            m = info.meta(dn)
            coins: dict[str, dict[str, Any]] = {}
            for i, u in enumerate(m.get("universe", [])):
                coins[str(u["name"])] = {
                    "asset": 100000 + idx * 10000 + i,
                    "szDecimals": int(u["szDecimals"]),
                    "onlyIsolated": bool(u.get("onlyIsolated", False)),
                }
            dex_meta[dn] = coins

    out: list[PairMeta] = []
    for base in plan.para_pairs:
        tc = "para:ANTH" if base == "ANTH_SHARE" else f"para:{base}"
        xc = "xyz:ANT" if base == "ANTH_SHARE" else f"xyz:{base}"
        if tc in dex_meta.get("para", {}) and xc in dex_meta.get("xyz", {}):
            tm = dex_meta["para"][tc]
            xm = dex_meta["xyz"][xc]
            out.append(
                PairMeta(
                    pair=base,
                    group="para",
                    thin_coin=tc,
                    xyz_coin=xc,
                    thin_asset=int(tm["asset"]),
                    xyz_asset=int(xm["asset"]),
                    thin_sz_dec=int(tm["szDecimals"]),
                    xyz_sz_dec=int(xm["szDecimals"]),
                    thin_only_isolated=bool(tm["onlyIsolated"]),
                    xyz_only_isolated=bool(xm["onlyIsolated"]),
                )
            )
    for base in plan.io_pairs:
        tc = f"io:{base}"
        xc = f"xyz:{base}"
        if tc in dex_meta.get("io", {}) and xc in dex_meta.get("xyz", {}):
            tm = dex_meta["io"][tc]
            xm = dex_meta["xyz"][xc]
            out.append(
                PairMeta(
                    pair=base,
                    group="io",
                    thin_coin=tc,
                    xyz_coin=xc,
                    thin_asset=int(tm["asset"]),
                    xyz_asset=int(xm["asset"]),
                    thin_sz_dec=int(tm["szDecimals"]),
                    xyz_sz_dec=int(xm["szDecimals"]),
                    thin_only_isolated=bool(tm["onlyIsolated"]),
                    xyz_only_isolated=bool(xm["onlyIsolated"]),
                )
            )
    return out


class Hip3ArbRuntime:
    """Async execution coordinator for cross-HIP3 micro-live and paper-shadow sessions."""

    def __init__(
        self,
        *,
        plan: Hip3ArbPlan,
        info_client: KeepAliveInfoClient,
        ledger: Hip3ArbLedger,
        account_address: str = "",
        exec_client: WsExecClient | None = None,
        execute_live: bool = False,
    ) -> None:
        self.plan = plan
        self.info = info_client
        self.ledger = ledger
        self.account_address = account_address
        self.exec_client = exec_client
        self.execute_live = execute_live

        self.pairs: list[PairMeta] = []
        self.pairs_by_name: dict[str, PairMeta] = {}
        self.coin_to_pairs: dict[str, list[PairMeta]] = {}
        self.sz_decimals_by_coin: dict[str, int] = {}
        self.asset_by_coin: dict[str, int] = {}

        self.quotes: dict[str, BboQuote] = {}
        self.ctxs: dict[str, AssetCtx] = {}
        self.xyz_mid_hist: dict[str, deque[tuple[int, Decimal]]] = {}
        self.last_pair_action_ms: dict[str, int] = {}
        self.last_exit_attempt_ms: dict[int, int] = {}
        self.pair_locks: dict[str, asyncio.Lock] = {}
        self.in_flight_tasks: set[asyncio.Task[None]] = set()
        self.stop_event = asyncio.Event()
        self._exec_in_flight = 0
        self._exec_epoch = 0
        self._pending_entries: dict[str, tuple[Decimal, bool]] = {}

        self.start_equity_usd: Decimal | None = None
        self.md_bbo_count = 0

    def _is_tracked_pos(self, pos: PositionRecord) -> bool:
        pm = self.pairs_by_name.get(pos.pair)
        return pm is not None and pos.thin_coin == pm.thin_coin and pos.xyz_coin == pm.xyz_coin

    def _log(self, msg: str) -> None:
        ts = datetime.now(tz=timezone.utc).strftime("%H:%M:%S")
        print(f"[{ts}] {msg}", file=sys.stdout, flush=True)

    def _on_pair_task_done(self, task: asyncio.Task[None]) -> None:
        self.in_flight_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                self._log(f"[pair_task_err] {type(exc).__name__}: {exc}")

    def fetch_exchange_snapshot(self) -> tuple[Decimal, dict[str, Decimal], list[dict[str, Any]], Decimal]:
        """Return (spot_usdc, exchange_sizes_by_coin, open_orders_on_tracked_dexes, total_equity_usd)."""
        spot = self.info.spot_clearinghouse_state(self.account_address)
        spot_usdc = Decimal("0")
        for b in spot.get("balances", []):
            if b.get("coin") == "USDC":
                spot_usdc = Decimal(str(b.get("total", "0")))

        exchange_sizes: dict[str, Decimal] = {}
        open_orders: list[dict[str, Any]] = []
        tracked_coins = set(self.sz_decimals_by_coin.keys())

        for dex in ("xyz", "para", "io"):
            st = self.info.clearinghouse_state(self.account_address, dex=dex)
            for ap in st.get("assetPositions", []):
                p = ap.get("position") or {}
                c = str(p.get("coin", ""))
                szi = Decimal(str(p.get("szi", "0")))
                if szi != 0 and (not tracked_coins or c in tracked_coins):
                    exchange_sizes[c] = szi
            for oo in self.info.open_orders(self.account_address, dex=dex):
                c = str(oo.get("coin", ""))
                if not tracked_coins or c in tracked_coins:
                    open_orders.append(oo)

        # In unifiedAccount, spot USDC `total` already reflects live cross and isolated unrealizedPnl.
        return spot_usdc, exchange_sizes, open_orders, spot_usdc

    def _init_universe(self) -> None:
        self.pairs = discover_pairs(self.info, self.plan)
        if not self.pairs:
            raise RuntimeError("No active cross-HIP3 pairs discovered on Hyperliquid")
        self.pairs_by_name = {p.pair: p for p in self.pairs}
        self.coin_to_pairs.clear()
        self.sz_decimals_by_coin.clear()
        self.asset_by_coin.clear()
        self.pair_locks.clear()
        for p in self.pairs:
            self.pair_locks[p.pair] = asyncio.Lock()
            self.xyz_mid_hist.setdefault(p.xyz_coin, deque(maxlen=512))
            for c, aid, sdec in (
                (p.thin_coin, p.thin_asset, p.thin_sz_dec),
                (p.xyz_coin, p.xyz_asset, p.xyz_sz_dec),
            ):
                self.coin_to_pairs.setdefault(c, []).append(p)
                self.sz_decimals_by_coin[c] = sdec
                self.asset_by_coin[c] = aid

    def refresh_asset_ctxs(self) -> None:
        now_ms = int(time.time() * 1000)
        for dex in ("xyz", "para", "io"):
            meta, ctxs = self.info.meta_and_asset_ctxs(dex)
            universe = meta.get("universe", [])
            for u, c in zip(universe, ctxs):
                coin = str(u.get("name", ""))
                if coin not in self.sz_decimals_by_coin:
                    continue
                self.ctxs[coin] = AssetCtx(
                    coin=coin,
                    oracle_px=Decimal(str(c.get("oraclePx", "0"))),
                    mark_px=Decimal(str(c.get("markPx", "0"))),
                    funding=Decimal(str(c.get("funding", "0"))),
                    fetched_ms=now_ms,
                )

    async def preflight(
        self,
        *,
        live_mode: bool,
        allow_positions: bool = False,
        for_flatten: bool = False,
    ) -> None:
        self._init_universe()
        if not for_flatten:
            self.refresh_asset_ctxs()
        if not live_mode:
            self._log(f"[preflight] mode={self.plan.mode} pairs={len(self.pairs)} universe_ok")
            return

        if not self.account_address or self.exec_client is None:
            raise RuntimeError("Live mode requires HYPERLIQUID_ACCOUNT_ADDRESS and WsExecClient")

        abstraction = self.info.user_abstraction(self.account_address)
        if abstraction != "unifiedAccount":
            if for_flatten:
                self._log(
                    f"[flatten] WARNING userAbstraction={abstraction!r} != 'unifiedAccount'; "
                    "continuing reduceOnly flatten"
                )
            else:
                raise RuntimeError(f"Refusing live start: userAbstraction={abstraction!r} != 'unifiedAccount'")

        if for_flatten:
            await self.exec_client.connect()
            return

        spot_usdc, exch_sizes, open_orders, total_eq = self.fetch_exchange_snapshot()
        if spot_usdc < self.plan.limits.min_start_usdc:
            raise RuntimeError(
                f"Refusing live start: Spot USDC {spot_usdc} < min_start_usdc {self.plan.limits.min_start_usdc}"
            )
        self.start_equity_usd = total_eq

        if not allow_positions:
            db_sizes = self.ledger.expected_net_coin_sizes()
            errs = reconcile_positions(exch_sizes, db_sizes, self.sz_decimals_by_coin, open_orders)
            lock_reason = self.ledger.reconciliation_lock()
            if lock_reason is not None:
                errs.append(f"persistent reconciliation lock active: {lock_reason}")
            for pos in self.ledger.open_positions():
                if not self._is_tracked_pos(pos):
                    errs.append(f"ledger OPEN pair {pos.pair} ({pos.thin_coin}/{pos.xyz_coin}) outside configured universe")
                    continue
                pm_chk = self.pairs_by_name[pos.pair]
                t_step = Decimal(10) ** (-pm_chk.thin_sz_dec)
                x_step = Decimal(10) ** (-pm_chk.xyz_sz_dec)
                ex_t = pos.thin_qty - pos.xyz_qty
                ex_x = pos.xyz_qty - pos.thin_qty
                px_chk = max(pos.thin_entry_px, pos.xyz_entry_px)
                if (
                    pos.thin_qty <= 0
                    or pos.xyz_qty <= 0
                    or ex_t >= t_step
                    or ex_x >= x_step
                    or (ex_t >= x_step and ex_t * px_chk >= Decimal("10.1"))
                ):
                    errs.append(f"ledger OPEN unhedged lot id={pos.id} {pos.pair} ({pos.thin_qty}/{pos.xyz_qty})")
            if errs:
                raise RuntimeError("Startup reconciliation failed: " + "; ".join(errs))

        await self.exec_client.connect()

        # Normalize isolated leverage on tracked onlyIsolated coins to target_isolated_leverage
        target_lev = self.plan.limits.target_isolated_leverage
        checked_coins: set[str] = set()
        adjusted: list[str] = []
        for p in self.pairs:
            for coin, asset, only_iso in (
                (p.thin_coin, p.thin_asset, p.thin_only_isolated),
                (p.xyz_coin, p.xyz_asset, p.xyz_only_isolated),
            ):
                if coin in checked_coins:
                    continue
                checked_coins.add(coin)
                aad = self.info.active_asset_data(self.account_address, coin)
                lev_info = aad.get("leverage") or {}
                lev_type = str(lev_info.get("type", ""))
                lev_val = int(lev_info.get("value", 0) or 0)
                if (only_iso or lev_type == "isolated") and lev_val > target_lev:
                    ok, msg = await self.exec_client.update_leverage(asset, is_cross=False, leverage=target_lev)
                    if not ok:
                        raise RuntimeError(f"Failed updateLeverage({coin}, {target_lev}x): {msg}")
                    adjusted.append(f"{coin}:{lev_val}x->{target_lev}x")

        self._log(
            f"[preflight] LIVE OK | acct={self.account_address} unifiedAccount=True "
            f"spot_usdc={spot_usdc:.2f} eq={total_eq:.2f} pairs={len(self.pairs)} "
            f"iso_lev_adjusted={adjusted or 'all<=target'}"
        )
        self.ledger.emit_event(
            "preflight_ok",
            {"spot_usdc": str(spot_usdc), "total_eq": str(total_eq), "pairs": len(self.pairs), "adjusted": adjusted},
        )

    def _current_quote_fresh(
        self,
        coin: str,
        max_age_s: float = 5.0,
        *,
        force_refresh: bool = False,
    ) -> BboQuote:
        q = self.quotes.get(coin)
        if force_refresh or q is None or (time.time() * 1000.0 - q.local_ms) > max_age_s * 1000.0:
            bk = self.info.l2_book(coin)
            lv = bk.get("levels", [[], []])
            if not lv[0] or not lv[1]:
                raise RuntimeError(f"Empty l2Book on {coin}")
            now_ms = int(time.time() * 1000)
            q = BboQuote(
                coin=coin,
                l1_ms=int(bk.get("time", now_ms)),
                local_ms=now_ms,
                bid_px=Decimal(str(lv[0][0]["px"])),
                bid_sz=Decimal(str(lv[0][0]["sz"])),
                ask_px=Decimal(str(lv[1][0]["px"])),
                ask_sz=Decimal(str(lv[1][0]["sz"])),
            )
            self.quotes[coin] = q
        return q

    def _check_rolling_loss_halt(self, utc_day: str, now_ms: int) -> bool:
        window_mins = self.plan.policy.rolling_loss_window_mins
        if window_mins <= 0:
            return False
        since_ms = now_ms - window_mins * 60_000
        roll_pnl = self.ledger.rolling_realized_pnl(since_ms)
        if roll_pnl <= -self.plan.limits.max_rolling_loss_usd:
            ds = self.ledger.get_or_init_daily(utc_day)
            if not ds.halted:
                self.ledger.set_halted(utc_day, f"rolling_loss:{roll_pnl:.4f}")
                self._log(f"[KILL] rolling {window_mins}m realized loss {roll_pnl:.4f} triggered halt")
            return True
        return False

    async def _recover_mismatch(
        self,
        *,
        pair_meta: PairMeta,
        direction: str,
        is_exit: bool,
        thin_fill: LegFillResult,
        xyz_fill: LegFillResult,
        utc_day: str,
        orig_thin_qty: Decimal | None = None,
        orig_xyz_qty: Decimal | None = None,
        pos_id: int | None = None,
        entry_edge_bps: Decimal = Decimal("0"),
        on_exit_fill: Callable[[Decimal, Decimal, Decimal, Decimal], None] | None = None,
        reduce_fn: Callable[[Decimal, Decimal], None] | None = None,
    ) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        """Recover partial/single-leg mismatch immediately; returns updated (thin_qty, thin_px, xyz_qty, xyz_px)."""
        assert self.exec_client is not None
        t_qty, t_px = thin_fill.filled_sz, thin_fill.avg_px
        x_qty, x_px = xyz_fill.filled_sz, xyz_fill.avg_px
        persisted_t = thin_fill.filled_sz
        persisted_x = xyz_fill.filled_sz

        thin_step = Decimal(10) ** (-pair_meta.thin_sz_dec)
        xyz_step = Decimal(10) ** (-pair_meta.xyz_sz_dec)
        min_step = min(thin_step, xyz_step)
        common_step = Decimal(10) ** (-min(pair_meta.thin_sz_dec, pair_meta.xyz_sz_dec))
        fee_bps_leg = self.plan.policy.taker_fee_bps_per_leg

        def _book_entry_unwind(closed_q: Decimal, exit_px: Decimal, entry_px: Decimal, was_long: bool) -> None:
            if closed_q <= 0 or exit_px <= 0 or entry_px <= 0:
                return
            gross = ((exit_px - entry_px) if was_long else (entry_px - exit_px)) * closed_q
            fee = (entry_px + exit_px) * closed_q * fee_bps_leg / Decimal("10000")
            net_p = gross - fee
            ts_now = int(time.time() * 1000)
            book_day = utc_day_from_ms(ts_now)
            self.ledger.record_daily_trade(book_day, closed=0, pnl_usd=net_p, fee_usd=fee, ts_ms=ts_now)
            if net_p < 0:
                self._check_rolling_loss_halt(book_day, ts_now)

        def _sync_pos() -> None:
            nonlocal persisted_t, persisted_x
            if pos_id is None and reduce_fn is None:
                return
            if not is_exit:
                assert pos_id is not None
                if t_qty == 0 and x_qty == 0:
                    self.ledger.delete_open_position(pos_id)
                else:
                    self.ledger.update_open_position_legs(
                        pos_id,
                        qty=min(t_qty, x_qty),
                        thin_qty=t_qty,
                        xyz_qty=x_qty,
                        thin_entry_px=t_px,
                        xyz_entry_px=x_px,
                        entry_edge_bps=entry_edge_bps,
                    )
            else:
                dt = t_qty - persisted_t
                dx = x_qty - persisted_x
                if dt > 0 or dx > 0:
                    if reduce_fn is not None:
                        reduce_fn(dt, dx)
                    else:
                        assert pos_id is not None
                        self.ledger.partial_reduce_position(pos_id, reduced_thin_qty=dt, reduced_xyz_qty=dx)
                    persisted_t = t_qty
                    persisted_x = x_qty

        def _eff_delta(cur_t: Decimal, cur_x: Decimal) -> Decimal:
            if is_exit and orig_thin_qty is not None and orig_xyz_qty is not None:
                open_t = max(Decimal("0"), orig_thin_qty - cur_t)
                open_x = max(Decimal("0"), orig_xyz_qty - cur_x)
                return open_x - open_t
            return cur_t - cur_x

        delta = _eff_delta(t_qty, x_qty)
        if is_exit:
            had_initial_mismatch = (delta >= xyz_step) or (-delta >= thin_step)
        else:
            had_initial_mismatch = (abs(delta) >= min_step) or ((t_qty > 0) != (x_qty > 0))

        # Safety halt check against hard unhedged dollar bound
        ref_px = max(t_px, x_px, self._current_quote_fresh(pair_meta.xyz_coin).mid_px)
        if abs(delta) * ref_px > self.plan.limits.max_unhedged_usd:
            self.ledger.set_halted(utc_day, f"unhedged_usd_exceeded:{pair_meta.pair}:{abs(delta)*ref_px:.2f}")

        # Case A: xyz closed/filled MORE than thin -> recover thin
        if -delta >= (thin_step if is_exit else min_step):
            excess = -delta
            xyz_is_buy_orig = (direction == "sell_thin") if not is_exit else (direction == "buy_thin")
            thin_needed_is_buy = not xyz_is_buy_orig
            if not is_exit:
                tq = self._current_quote_fresh(pair_meta.thin_coin)
                xq = self._current_quote_fresh(pair_meta.xyz_coin)
                e_b, e_s = compute_executable_edges(tq, xq)
                e_now = e_b if direction == "buy_thin" else e_s
                chase_px_base = tq.ask_px if thin_needed_is_buy else tq.bid_px
                chase_t = (excess // thin_step) * thin_step
                if (
                    chase_t > 0
                    and e_now >= self.plan.policy.recover_min_edge_bps
                    and chase_t * chase_px_base >= Decimal("10.5")
                ):
                    lim = (
                        chase_px_base * (Decimal("1") + Decimal("25") / Decimal("10000"))
                        if thin_needed_is_buy
                        else chase_px_base * (Decimal("1") - Decimal("25") / Decimal("10000"))
                    )
                    wire = build_order_wire(
                        pair_meta.thin_asset,
                        thin_needed_is_buy,
                        format_hl_px(lim, pair_meta.thin_sz_dec, round_up=thin_needed_is_buy),
                        format_hl_sz(chase_t, pair_meta.thin_sz_dec),
                        False,
                        "Ioc",
                    )
                    out = await self.exec_client.send_bulk_orders([wire])
                    leg = _safe_leg(out, 0)
                    self.ledger.record_execution(
                        ts_ms=int(time.time() * 1000),
                        pair=pair_meta.pair,
                        action="RECOVER_CHASE_THIN",
                        direction=direction,
                        target_qty=chase_t,
                        thin_filled_qty=leg.filled_sz,
                        thin_avg_px=leg.avg_px,
                        xyz_filled_qty=Decimal("0"),
                        xyz_avg_px=Decimal("0"),
                        ack_ms=out.ack_ms,
                        thin_oid=leg.oid,
                        xyz_oid=None,
                        raw_statuses=out.raw_statuses,
                        outcome=leg.status,
                    )
                    if leg.filled_sz > 0:
                        t_px = ((t_px * t_qty) + (leg.avg_px * leg.filled_sz)) / (t_qty + leg.filled_sz)
                        t_qty += leg.filled_sz
                        _sync_pos()

            # If excess remains, close/unwind accordingly
            rem_xyz = -_eff_delta(t_qty, x_qty)
            if rem_xyz >= (thin_step if is_exit else min_step):
                xq = self._current_quote_fresh(pair_meta.xyz_coin)
                if is_exit:
                    for attempt in range(2):
                        cur_rem = -_eff_delta(t_qty, x_qty)
                        if orig_thin_qty is not None and orig_xyz_qty is not None:
                            open_t = max(Decimal("0"), orig_thin_qty - t_qty)
                            open_x = max(Decimal("0"), orig_xyz_qty - x_qty)
                            raw_t = open_t if open_x == 0 else min(open_t, cur_rem)
                        else:
                            raw_t = cur_rem
                        chase_t = (raw_t // thin_step) * thin_step
                        if cur_rem < thin_step or chase_t <= 0:
                            break
                        tq = self._current_quote_fresh(pair_meta.thin_coin)
                        t_base = tq.ask_px if thin_needed_is_buy else tq.bid_px
                        lim = (
                            t_base * Decimal("1.004") if thin_needed_is_buy else t_base * Decimal("0.996")
                        )
                        wire = build_order_wire(
                            pair_meta.thin_asset,
                            thin_needed_is_buy,
                            format_hl_px(lim, pair_meta.thin_sz_dec, round_up=thin_needed_is_buy),
                            format_hl_sz(chase_t, pair_meta.thin_sz_dec),
                            True,
                            "Ioc",
                        )
                        out = await self.exec_client.send_bulk_orders([wire])
                        leg = _safe_leg(out, 0)
                        self.ledger.record_execution(
                            ts_ms=int(time.time() * 1000),
                            pair=pair_meta.pair,
                            action=f"RECOVER_EXIT_THIN_{attempt + 1}",
                            direction=direction,
                            target_qty=chase_t,
                            thin_filled_qty=leg.filled_sz,
                            thin_avg_px=leg.avg_px,
                            xyz_filled_qty=Decimal("0"),
                            xyz_avg_px=Decimal("0"),
                            ack_ms=out.ack_ms,
                            thin_oid=leg.oid,
                            xyz_oid=None,
                            raw_statuses=out.raw_statuses,
                            outcome=leg.status,
                        )
                        if leg.filled_sz > 0:
                            t_px = ((t_px * t_qty) + (leg.avg_px * leg.filled_sz)) / (t_qty + leg.filled_sz)
                            t_qty += leg.filled_sz
                            _sync_pos()
                            if on_exit_fill is not None:
                                on_exit_fill(leg.filled_sz, leg.avg_px, Decimal("0"), Decimal("0"))
                else:
                    unwind_x = (rem_xyz // xyz_step) * xyz_step
                    if unwind_x > 0:
                        unwind_is_buy = not xyz_is_buy_orig
                        u_base = xq.ask_px if unwind_is_buy else xq.bid_px
                        lim = u_base * Decimal("1.0035") if unwind_is_buy else u_base * Decimal("0.9965")
                        wire = build_order_wire(
                            pair_meta.xyz_asset,
                            unwind_is_buy,
                            format_hl_px(lim, pair_meta.xyz_sz_dec, round_up=unwind_is_buy),
                            format_hl_sz(unwind_x, pair_meta.xyz_sz_dec),
                            True,
                            "Ioc",
                        )
                        out = await self.exec_client.send_bulk_orders([wire])
                        leg = _safe_leg(out, 0)
                        self.ledger.record_execution(
                            ts_ms=int(time.time() * 1000),
                            pair=pair_meta.pair,
                            action="RECOVER_UNWIND_XYZ",
                            direction=direction,
                            target_qty=unwind_x,
                            thin_filled_qty=Decimal("0"),
                            thin_avg_px=Decimal("0"),
                            xyz_filled_qty=leg.filled_sz,
                            xyz_avg_px=leg.avg_px,
                            ack_ms=out.ack_ms,
                            thin_oid=None,
                            xyz_oid=leg.oid,
                            raw_statuses=out.raw_statuses,
                            outcome=leg.status,
                        )
                        if leg.filled_sz > 0:
                            _book_entry_unwind(leg.filled_sz, leg.avg_px, x_px, xyz_is_buy_orig)
                            x_qty = max(Decimal("0"), x_qty - leg.filled_sz)
                            _sync_pos()

        # Case B: thin filled/closed MORE than xyz -> chase xyz (or unwind thin on entry if deep adverse move)
        elif delta >= (xyz_step if is_exit else min_step):
            thin_is_buy_orig = (direction == "buy_thin") if not is_exit else (direction == "sell_thin")
            xyz_needed_is_buy = not thin_is_buy_orig
            floor_bps = Decimal("-3.0") if pair_meta.group == "io" else Decimal("-10.0")

            for attempt in range(2):
                rem_thin = _eff_delta(t_qty, x_qty)
                if rem_thin < xyz_step:
                    break
                if not is_exit and rem_thin * ref_px < Decimal("10.1"):
                    break
                if is_exit and orig_thin_qty is not None and orig_xyz_qty is not None:
                    open_t = max(Decimal("0"), orig_thin_qty - t_qty)
                    open_x = max(Decimal("0"), orig_xyz_qty - x_qty)
                    raw_chase = open_x if open_t == 0 else min(open_x, rem_thin)
                else:
                    raw_chase = rem_thin
                chase_sz = (raw_chase // xyz_step) * xyz_step
                if chase_sz <= 0:
                    break

                tq = self._current_quote_fresh(pair_meta.thin_coin)
                xq = self._current_quote_fresh(pair_meta.xyz_coin)
                e_b, e_s = compute_executable_edges(tq, xq)
                e_now = e_b if direction == "buy_thin" else e_s
                if not is_exit and e_now < floor_bps:
                    break
                x_base = xq.ask_px if xyz_needed_is_buy else xq.bid_px
                slip = Decimal("0.0030") if attempt == 0 else Decimal("0.0045")
                lim = x_base * (Decimal("1") + slip) if xyz_needed_is_buy else x_base * (Decimal("1") - slip)
                wire = build_order_wire(
                    pair_meta.xyz_asset,
                    xyz_needed_is_buy,
                    format_hl_px(lim, pair_meta.xyz_sz_dec, round_up=xyz_needed_is_buy),
                    format_hl_sz(chase_sz, pair_meta.xyz_sz_dec),
                    is_exit,
                    "Ioc",
                )
                out = await self.exec_client.send_bulk_orders([wire])
                leg = _safe_leg(out, 0)
                self.ledger.record_execution(
                    ts_ms=int(time.time() * 1000),
                    pair=pair_meta.pair,
                    action=f"RECOVER_CHASE_XYZ_{attempt + 1}",
                    direction=direction,
                    target_qty=chase_sz,
                    thin_filled_qty=Decimal("0"),
                    thin_avg_px=Decimal("0"),
                    xyz_filled_qty=leg.filled_sz,
                    xyz_avg_px=leg.avg_px,
                    ack_ms=out.ack_ms,
                    thin_oid=None,
                    xyz_oid=leg.oid,
                    raw_statuses=out.raw_statuses,
                    outcome=leg.status,
                )
                if leg.filled_sz > 0:
                    x_px = ((x_px * x_qty) + (leg.avg_px * leg.filled_sz)) / (x_qty + leg.filled_sz)
                    x_qty += leg.filled_sz
                    _sync_pos()
                    if is_exit and on_exit_fill is not None:
                        on_exit_fill(Decimal("0"), Decimal("0"), leg.filled_sz, leg.avg_px)

            rem_thin = _eff_delta(t_qty, x_qty)
            if rem_thin >= thin_step and not is_exit:
                unwind_t = (rem_thin // thin_step) * thin_step
                if unwind_t > 0:
                    tq = self._current_quote_fresh(pair_meta.thin_coin)
                    unwind_is_buy = not thin_is_buy_orig
                    t_base = tq.ask_px if unwind_is_buy else tq.bid_px
                    lim = t_base * Decimal("1.0040") if unwind_is_buy else t_base * Decimal("0.9960")
                    wire = build_order_wire(
                        pair_meta.thin_asset,
                        unwind_is_buy,
                        format_hl_px(lim, pair_meta.thin_sz_dec, round_up=unwind_is_buy),
                        format_hl_sz(unwind_t, pair_meta.thin_sz_dec),
                        True,
                        "Ioc",
                    )
                    out = await self.exec_client.send_bulk_orders([wire])
                    leg = _safe_leg(out, 0)
                    self.ledger.record_execution(
                        ts_ms=int(time.time() * 1000),
                        pair=pair_meta.pair,
                        action="RECOVER_UNWIND_THIN",
                        direction=direction,
                        target_qty=unwind_t,
                        thin_filled_qty=leg.filled_sz,
                        thin_avg_px=leg.avg_px,
                        xyz_filled_qty=Decimal("0"),
                        xyz_avg_px=Decimal("0"),
                        ack_ms=out.ack_ms,
                        thin_oid=leg.oid,
                        xyz_oid=None,
                        raw_statuses=out.raw_statuses,
                        outcome=leg.status,
                    )
                    if leg.filled_sz > 0:
                        _book_entry_unwind(leg.filled_sz, leg.avg_px, t_px, thin_is_buy_orig)
                        t_qty = max(Decimal("0"), t_qty - leg.filled_sz)
                        _sync_pos()

        # Single-leg sub-step / <= 1 common_step entry dust sweep BEFORE unresolved-exposure halt
        if not is_exit and min(t_qty, x_qty) == 0 and Decimal("0") < max(t_qty, x_qty) <= common_step:
            thin_is_buy_entry = direction == "buy_thin"
            if t_qty > 0:
                rem_coin, rem_asset, rem_dec, rem_qty, rem_close_buy = (
                    pair_meta.thin_coin,
                    pair_meta.thin_asset,
                    pair_meta.thin_sz_dec,
                    t_qty,
                    not thin_is_buy_entry,
                )
            else:
                rem_coin, rem_asset, rem_dec, rem_qty, rem_close_buy = (
                    pair_meta.xyz_coin,
                    pair_meta.xyz_asset,
                    pair_meta.xyz_sz_dec,
                    x_qty,
                    thin_is_buy_entry,
                )
            rem_q = self._current_quote_fresh(rem_coin)
            dust_wire = build_single_leg_wire(
                asset=rem_asset,
                sz_dec=rem_dec,
                is_buy=rem_close_buy,
                qty=rem_qty,
                quote=rem_q,
                slippage_bps=Decimal("40.0"),
                reduce_only=True,
            )
            dust_out = await self.exec_client.send_bulk_orders([dust_wire])
            dust_leg = _safe_leg(dust_out, 0)
            self.ledger.record_execution(
                ts_ms=int(time.time() * 1000),
                pair=pair_meta.pair,
                action="DUST_SWEEP",
                direction=direction,
                target_qty=rem_qty,
                thin_filled_qty=dust_leg.filled_sz if t_qty > 0 else Decimal("0"),
                thin_avg_px=dust_leg.avg_px if t_qty > 0 else Decimal("0"),
                xyz_filled_qty=dust_leg.filled_sz if x_qty > 0 else Decimal("0"),
                xyz_avg_px=dust_leg.avg_px if x_qty > 0 else Decimal("0"),
                ack_ms=dust_out.ack_ms,
                thin_oid=dust_leg.oid if t_qty > 0 else None,
                xyz_oid=dust_leg.oid if x_qty > 0 else None,
                raw_statuses=dust_out.raw_statuses,
                outcome=dust_leg.status,
            )
            self.ledger.emit_event(
                "dust_sweep",
                {
                    "pair": pair_meta.pair,
                    "coin": rem_coin,
                    "qty": str(rem_qty),
                    "filled_qty": str(dust_leg.filled_sz),
                    "status": dust_leg.status,
                },
            )
            self._log(
                f"[LIVE DUST_SWEEP] {pair_meta.pair} {rem_coin} qty={rem_qty} "
                f"filled={dust_leg.filled_sz} -> {dust_leg.status}"
            )
            if dust_leg.filled_sz > 0:
                if t_qty > 0:
                    _book_entry_unwind(dust_leg.filled_sz, dust_leg.avg_px, t_px, thin_is_buy_entry)
                    t_qty = max(Decimal("0"), t_qty - dust_leg.filled_sz)
                else:
                    _book_entry_unwind(dust_leg.filled_sz, dust_leg.avg_px, x_px, not thin_is_buy_entry)
                    x_qty = max(Decimal("0"), x_qty - dust_leg.filled_sz)
                _sync_pos()

        # Update consecutive unhedged circuit breaker and halt immediately on unresolved exposure
        final_delta = _eff_delta(t_qty, x_qty)
        residual_usd = abs(final_delta) * ref_px
        ds = self.ledger.get_or_init_daily(utc_day)
        sub_step_exit_rem = (
            is_exit
            and orig_thin_qty is not None
            and orig_xyz_qty is not None
            and (orig_thin_qty - t_qty) > 0
            and (orig_xyz_qty - x_qty) > 0
            and (
                (final_delta > 0 and final_delta < xyz_step)
                or (final_delta < 0 and -final_delta < thin_step)
            )
        )
        stranded_exit_leg = (
            is_exit
            and orig_thin_qty is not None
            and orig_xyz_qty is not None
            and (
                ((orig_thin_qty - t_qty) == 0 and (orig_xyz_qty - x_qty) > 0)
                or ((orig_xyz_qty - x_qty) == 0 and (orig_thin_qty - t_qty) > 0)
            )
        )
        single_leg_entry_rem = (not is_exit) and min(t_qty, x_qty) == 0 and max(t_qty, x_qty) > 0
        if (residual_usd > Decimal("2.0") and not sub_step_exit_rem) or stranded_exit_leg or single_leg_entry_rem:
            new_cnt = ds.consecutive_unhedged + 1
            self.ledger.set_consecutive_unhedged(utc_day, new_cnt)
            halt_msg = f"unresolved_unhedged:{pair_meta.pair}:{residual_usd:.2f}"
            self.ledger.set_halted(utc_day, halt_msg)
            self.ledger.set_reconciliation_lock(halt_msg)
        elif had_initial_mismatch:
            new_cnt = ds.consecutive_unhedged + 1
            self.ledger.set_consecutive_unhedged(utc_day, new_cnt)
            if new_cnt >= self.plan.limits.max_consecutive_unhedged:
                self.ledger.set_halted(utc_day, f"consecutive_unhedged:{new_cnt}")
        elif t_qty > 0 and x_qty > 0 and (not is_exit or final_delta == 0):
            self.ledger.set_consecutive_unhedged(utc_day, 0)

        return t_qty, t_px, x_qty, x_px

    async def execute_entry(self, pair_meta: PairMeta, decision: EntryDecision) -> None:
        now_ms = int(time.time() * 1000)
        self.last_pair_action_ms[pair_meta.pair] = now_ms
        utc_day = utc_day_from_ms(now_ms)
        assert decision.direction is not None
        use_bulk = decision.edge_bps >= self.plan.policy.bulk_entry_edge_bps
        thin_is_buy = decision.direction == "buy_thin"

        if not self.execute_live:
            sig_tq = self.quotes.get(pair_meta.thin_coin)
            if not use_bulk:
                if sig_tq is None:
                    return
                thin_lim = Decimal(
                    build_single_leg_wire(
                        asset=pair_meta.thin_asset,
                        sz_dec=pair_meta.thin_sz_dec,
                        is_buy=thin_is_buy,
                        qty=decision.qty,
                        quote=sig_tq,
                        slippage_bps=self.plan.policy.serial_thin_entry_slippage_bps,
                        reduce_only=False,
                    )["p"]
                )
            else:
                thin_lim = Decimal("0")

            # Paper shadow: simulate ~700ms L1 transit delay and re-evaluate live BBO
            await asyncio.sleep(0.7)
            tq = self.quotes.get(pair_meta.thin_coin)
            xq = self.quotes.get(pair_meta.xyz_coin)
            if tq is None or xq is None:
                return
            t_px = tq.ask_px if thin_is_buy else tq.bid_px
            x_px = xq.bid_px if thin_is_buy else xq.ask_px
            eb, es = compute_executable_edges(tq, xq)
            edge_l1 = eb if thin_is_buy else es
            if not use_bulk:
                if (thin_is_buy and t_px > thin_lim) or ((not thin_is_buy) and t_px < thin_lim):
                    self.ledger.emit_event(
                        "paper_miss",
                        {
                            "pair": pair_meta.pair,
                            "reason": "thin_ioc_limit",
                            "thin_px": str(t_px),
                            "thin_lim": str(thin_lim),
                            "edge_sig": str(decision.edge_bps),
                            "edge_l1": str(edge_l1),
                        },
                    )
                    return
            elif edge_l1 < Decimal("4.0"):
                self.ledger.emit_event(
                    "paper_miss",
                    {"pair": pair_meta.pair, "reason": "spread_collapsed", "edge_sig": str(decision.edge_bps), "edge_l1": str(edge_l1)},
                )
                return

            self.ledger.add_open_position(
                pair=pair_meta.pair,
                group_name=pair_meta.group,
                thin_coin=pair_meta.thin_coin,
                xyz_coin=pair_meta.xyz_coin,
                direction=decision.direction,
                qty=decision.qty,
                thin_qty=decision.qty,
                xyz_qty=decision.qty,
                thin_entry_px=t_px,
                xyz_entry_px=x_px,
                entry_edge_bps=edge_l1,
                opened_ms=int(time.time() * 1000),
            )
            self.ledger.record_daily_trade(utc_day, opened=1)
            mode_tag = "BULK" if use_bulk else "SERIAL"
            self._log(
                f"[PAPER OPEN_{mode_tag}] {pair_meta.pair} {decision.direction} qty={decision.qty} "
                f"sig={decision.edge_bps:.2f}bp -> edge_l1={edge_l1:.2f}bp"
            )
            return

        assert self.exec_client is not None
        self._exec_in_flight += 1
        self._exec_epoch += 1
        try:
            tq = self.quotes[pair_meta.thin_coin]
            xq = self.quotes[pair_meta.xyz_coin]

            if use_bulk:
                mode_tag = "BULK"
                wires = build_pair_order_wires(
                    pair_meta=pair_meta,
                    direction=decision.direction,
                    is_exit=False,
                    qty=decision.qty,
                    thin_quote=tq,
                    xyz_quote=xq,
                    thin_slippage_bps=self.plan.limits.thin_ioc_slippage_bps,
                    xyz_slippage_bps=self.plan.limits.xyz_ioc_slippage_bps,
                )
                try:
                    out = await self.exec_client.send_bulk_orders(wires)
                except Exception as exc:
                    reason = f"bulk_entry_ack_unknown:{pair_meta.pair}:{type(exc).__name__}"
                    self.ledger.record_execution(
                        ts_ms=int(time.time() * 1000),
                        pair=pair_meta.pair,
                        action="OPEN_BULK_ERR",
                        direction=decision.direction,
                        target_qty=decision.qty,
                        thin_filled_qty=Decimal("0"),
                        thin_avg_px=Decimal("0"),
                        xyz_filled_qty=Decimal("0"),
                        xyz_avg_px=Decimal("0"),
                        ack_ms=0.0,
                        thin_oid=None,
                        xyz_oid=None,
                        raw_statuses=(f"{type(exc).__name__}:{exc}",),
                        outcome=f"error:{type(exc).__name__}",
                    )
                    self.ledger.set_halted(utc_day, reason)
                    self.ledger.set_reconciliation_lock(reason)
                    self._log(f"[HALT] bulk entry ack unknown on {pair_meta.pair}: {type(exc).__name__}: {exc}")
                    return

                thin_fill, xyz_fill = _safe_leg(out, 0), _safe_leg(out, 1)
                total_ack = out.ack_ms
                self.ledger.record_execution(
                    ts_ms=int(time.time() * 1000),
                    pair=pair_meta.pair,
                    action="OPEN_BULK",
                    direction=decision.direction,
                    target_qty=decision.qty,
                    thin_filled_qty=thin_fill.filled_sz,
                    thin_avg_px=thin_fill.avg_px,
                    xyz_filled_qty=xyz_fill.filled_sz,
                    xyz_avg_px=xyz_fill.avg_px,
                    ack_ms=total_ack,
                    thin_oid=thin_fill.oid,
                    xyz_oid=xyz_fill.oid,
                    raw_statuses=out.raw_statuses,
                    outcome=f"{thin_fill.status}+{xyz_fill.status}",
                )
                if thin_fill.filled_sz == 0 and xyz_fill.filled_sz == 0:
                    self._log(
                        f"[LIVE ENTRY MISS_BULK] {pair_meta.pair} both_rejected "
                        f"ack={total_ack}ms sig={decision.edge_bps:.2f}bp"
                    )
                    return
                provisional_pos_id = self.ledger.add_open_position(
                    pair=pair_meta.pair,
                    group_name=pair_meta.group,
                    thin_coin=pair_meta.thin_coin,
                    xyz_coin=pair_meta.xyz_coin,
                    direction=decision.direction,
                    qty=min(thin_fill.filled_sz, xyz_fill.filled_sz),
                    thin_qty=thin_fill.filled_sz,
                    xyz_qty=xyz_fill.filled_sz,
                    thin_entry_px=thin_fill.avg_px,
                    xyz_entry_px=xyz_fill.avg_px,
                    entry_edge_bps=decision.edge_bps,
                    opened_ms=int(time.time() * 1000),
                )
            else:
                mode_tag = "SERIAL"
                xyz_is_buy = not thin_is_buy
                thin_wire = build_single_leg_wire(
                    asset=pair_meta.thin_asset,
                    sz_dec=pair_meta.thin_sz_dec,
                    is_buy=thin_is_buy,
                    qty=decision.qty,
                    quote=tq,
                    slippage_bps=self.plan.policy.serial_thin_entry_slippage_bps,
                    reduce_only=False,
                )
                try:
                    out_thin = await self.exec_client.send_bulk_orders([thin_wire])
                except Exception as exc:
                    reason = f"serial_entry_thin_ack_unknown:{pair_meta.pair}:{type(exc).__name__}"
                    self.ledger.record_execution(
                        ts_ms=int(time.time() * 1000),
                        pair=pair_meta.pair,
                        action="OPEN_SERIAL_THIN_ERR",
                        direction=decision.direction,
                        target_qty=decision.qty,
                        thin_filled_qty=Decimal("0"),
                        thin_avg_px=Decimal("0"),
                        xyz_filled_qty=Decimal("0"),
                        xyz_avg_px=Decimal("0"),
                        ack_ms=0.0,
                        thin_oid=None,
                        xyz_oid=None,
                        raw_statuses=(f"{type(exc).__name__}:{exc}",),
                        outcome=f"error:{type(exc).__name__}",
                    )
                    self.ledger.set_halted(utc_day, reason)
                    self.ledger.set_reconciliation_lock(reason)
                    self._log(
                        f"[HALT] serial entry thin ack unknown on {pair_meta.pair}: {type(exc).__name__}: {exc}"
                    )
                    return

                thin_fill = _safe_leg(out_thin, 0)
                if thin_fill.filled_sz <= 0:
                    self.ledger.record_execution(
                        ts_ms=int(time.time() * 1000),
                        pair=pair_meta.pair,
                        action="OPEN_SERIAL_THIN_MISS",
                        direction=decision.direction,
                        target_qty=decision.qty,
                        thin_filled_qty=Decimal("0"),
                        thin_avg_px=Decimal("0"),
                        xyz_filled_qty=Decimal("0"),
                        xyz_avg_px=Decimal("0"),
                        ack_ms=out_thin.ack_ms,
                        thin_oid=thin_fill.oid,
                        xyz_oid=None,
                        raw_statuses=out_thin.raw_statuses,
                        outcome=thin_fill.status,
                    )
                    self._log(
                        f"[LIVE ENTRY MISS_SERIAL] {pair_meta.pair} thin_rejected "
                        f"sig={decision.edge_bps:.2f}bp ack={out_thin.ack_ms}ms"
                    )
                    return

                # Persist confirmed thin fill BEFORE submitting leg-2 xyz hedge
                self.ledger.record_execution(
                    ts_ms=int(time.time() * 1000),
                    pair=pair_meta.pair,
                    action="OPEN_SERIAL_THIN",
                    direction=decision.direction,
                    target_qty=decision.qty,
                    thin_filled_qty=thin_fill.filled_sz,
                    thin_avg_px=thin_fill.avg_px,
                    xyz_filled_qty=Decimal("0"),
                    xyz_avg_px=Decimal("0"),
                    ack_ms=out_thin.ack_ms,
                    thin_oid=thin_fill.oid,
                    xyz_oid=None,
                    raw_statuses=out_thin.raw_statuses,
                    outcome=thin_fill.status,
                )
                provisional_pos_id = self.ledger.add_open_position(
                    pair=pair_meta.pair,
                    group_name=pair_meta.group,
                    thin_coin=pair_meta.thin_coin,
                    xyz_coin=pair_meta.xyz_coin,
                    direction=decision.direction,
                    qty=Decimal("0"),
                    thin_qty=thin_fill.filled_sz,
                    xyz_qty=Decimal("0"),
                    thin_entry_px=thin_fill.avg_px,
                    xyz_entry_px=Decimal("0"),
                    entry_edge_bps=decision.edge_bps,
                    opened_ms=int(time.time() * 1000),
                )

                xyz_step = Decimal(10) ** (-pair_meta.xyz_sz_dec)
                hedge_qty = (thin_fill.filled_sz // xyz_step) * xyz_step
                try:
                    xq_now = self._current_quote_fresh(pair_meta.xyz_coin)
                    xyz_ref = xq_now.ask_px if xyz_is_buy else xq_now.bid_px
                    if hedge_qty > 0 and hedge_qty * xyz_ref >= Decimal("10.1"):
                        xyz_wire = build_single_leg_wire(
                            asset=pair_meta.xyz_asset,
                            sz_dec=pair_meta.xyz_sz_dec,
                            is_buy=xyz_is_buy,
                            qty=hedge_qty,
                            quote=xq_now,
                            slippage_bps=self.plan.policy.serial_xyz_hedge_slippage_bps,
                            reduce_only=False,
                        )
                        out_xyz = await self.exec_client.send_bulk_orders([xyz_wire])
                        xyz_fill = _safe_leg(out_xyz, 0)
                        total_ack = round(out_thin.ack_ms + out_xyz.ack_ms, 2)
                        self.ledger.record_execution(
                            ts_ms=int(time.time() * 1000),
                            pair=pair_meta.pair,
                            action="OPEN_SERIAL_XYZ",
                            direction=decision.direction,
                            target_qty=hedge_qty,
                            thin_filled_qty=Decimal("0"),
                            thin_avg_px=Decimal("0"),
                            xyz_filled_qty=xyz_fill.filled_sz,
                            xyz_avg_px=xyz_fill.avg_px,
                            ack_ms=out_xyz.ack_ms,
                            thin_oid=None,
                            xyz_oid=xyz_fill.oid,
                            raw_statuses=out_xyz.raw_statuses,
                            outcome=xyz_fill.status,
                        )
                        if xyz_fill.filled_sz > 0:
                            self.ledger.update_open_position_legs(
                                provisional_pos_id,
                                qty=min(thin_fill.filled_sz, xyz_fill.filled_sz),
                                thin_qty=thin_fill.filled_sz,
                                xyz_qty=xyz_fill.filled_sz,
                                thin_entry_px=thin_fill.avg_px,
                                xyz_entry_px=xyz_fill.avg_px,
                                entry_edge_bps=decision.edge_bps,
                            )
                    else:
                        xyz_fill = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "below_min_notional_hedge")
                        total_ack = out_thin.ack_ms
                        self.ledger.record_execution(
                            ts_ms=int(time.time() * 1000),
                            pair=pair_meta.pair,
                            action="OPEN_SERIAL_XYZ",
                            direction=decision.direction,
                            target_qty=hedge_qty,
                            thin_filled_qty=Decimal("0"),
                            thin_avg_px=Decimal("0"),
                            xyz_filled_qty=Decimal("0"),
                            xyz_avg_px=Decimal("0"),
                            ack_ms=0.0,
                            thin_oid=None,
                            xyz_oid=None,
                            raw_statuses=(),
                            outcome="error:below_min_notional_hedge",
                        )
                except Exception as exc:
                    reason = f"serial_entry_hedge_unknown:{pair_meta.pair}:{type(exc).__name__}"
                    self.ledger.record_execution(
                        ts_ms=int(time.time() * 1000),
                        pair=pair_meta.pair,
                        action="OPEN_SERIAL_XYZ_ERR",
                        direction=decision.direction,
                        target_qty=hedge_qty,
                        thin_filled_qty=Decimal("0"),
                        thin_avg_px=Decimal("0"),
                        xyz_filled_qty=Decimal("0"),
                        xyz_avg_px=Decimal("0"),
                        ack_ms=0.0,
                        thin_oid=None,
                        xyz_oid=None,
                        raw_statuses=(f"{type(exc).__name__}:{exc}",),
                        outcome=f"error:{type(exc).__name__}",
                    )
                    self.ledger.set_halted(utc_day, reason)
                    self.ledger.set_reconciliation_lock(reason)
                    self._log(
                        f"[HALT] serial entry hedge error after thin fill ({thin_fill.filled_sz}) "
                        f"on {pair_meta.pair}: {type(exc).__name__}: {exc}"
                    )
                    return

            try:
                t_qty, t_px, x_qty, x_px = await self._recover_mismatch(
                    pair_meta=pair_meta,
                    direction=decision.direction,
                    is_exit=False,
                    thin_fill=thin_fill,
                    xyz_fill=xyz_fill,
                    utc_day=utc_day,
                    pos_id=provisional_pos_id,
                    entry_edge_bps=decision.edge_bps,
                )
            except Exception as exc:
                reason = f"entry_recovery_error:{pair_meta.pair}:{type(exc).__name__}"
                self.ledger.record_execution(
                    ts_ms=int(time.time() * 1000),
                    pair=pair_meta.pair,
                    action="ENTRY_RECOVERY_ERR",
                    direction=decision.direction,
                    target_qty=decision.qty,
                    thin_filled_qty=Decimal("0"),
                    thin_avg_px=Decimal("0"),
                    xyz_filled_qty=Decimal("0"),
                    xyz_avg_px=Decimal("0"),
                    ack_ms=0.0,
                    thin_oid=None,
                    xyz_oid=None,
                    raw_statuses=(f"{type(exc).__name__}:{exc}",),
                    outcome=f"error:{type(exc).__name__}",
                )
                self.ledger.set_halted(utc_day, reason)
                self.ledger.set_reconciliation_lock(reason)
                self._log(
                    f"[HALT] entry recovery error on {pair_meta.pair}: {type(exc).__name__}: {exc}"
                )
                return

            if t_qty == 0 and x_qty == 0:
                self.ledger.delete_open_position(provisional_pos_id)
                self._log(
                    f"[LIVE ENTRY UNWOUND_{mode_tag}] {pair_meta.pair} {decision.direction} "
                    f"sig={decision.edge_bps:.2f}bp initial=({thin_fill.filled_sz},{xyz_fill.filled_sz}) ack={total_ack}ms"
                )
                return

            common_q = min(t_qty, x_qty)
            if common_q > 0:
                exec_edge = decision.edge_bps
                if t_px > 0 and x_px > 0:
                    exec_edge = (
                        ((x_px - t_px) / t_px * Decimal("10000"))
                        if thin_is_buy
                        else ((t_px - x_px) / x_px * Decimal("10000"))
                    )
                self.ledger.update_open_position_legs(
                    provisional_pos_id,
                    qty=common_q,
                    thin_qty=t_qty,
                    xyz_qty=x_qty,
                    thin_entry_px=t_px,
                    xyz_entry_px=x_px,
                    entry_edge_bps=exec_edge,
                )
                self.ledger.record_daily_trade(utc_day, opened=1)
                self._log(
                    f"[LIVE OPEN_{mode_tag}] {pair_meta.pair} {decision.direction} "
                    f"thin={t_qty}@{t_px} xyz={x_qty}@{x_px} "
                    f"sig={decision.edge_bps:.2f}bp -> exec={exec_edge:.2f}bp ack={total_ack}ms"
                )
            else:
                self.ledger.update_open_position_legs(
                    provisional_pos_id,
                    qty=Decimal("0"),
                    thin_qty=t_qty,
                    xyz_qty=x_qty,
                    thin_entry_px=t_px,
                    xyz_entry_px=x_px,
                    entry_edge_bps=decision.edge_bps,
                )
                ds = self.ledger.get_or_init_daily(utc_day)
                halt_msg = f"unresolved_unhedged:{pair_meta.pair}:qty={max(t_qty, x_qty)}"
                if not ds.halted:
                    self.ledger.set_halted(utc_day, halt_msg)
                if self.ledger.reconciliation_lock() is None:
                    self.ledger.set_reconciliation_lock(halt_msg)
        finally:
            self._exec_in_flight -= 1
            self._exec_epoch += 1

    async def execute_exit(
        self,
        pair_meta: PairMeta,
        pos: PositionRecord,
        exit_dec: ExitDecision,
        *,
        extra_lots: list[PositionRecord] | None = None,
        full_close: bool = False,
    ) -> None:
        now_ms = int(time.time() * 1000)
        self.last_pair_action_ms[pair_meta.pair] = now_ms
        utc_day = utc_day_from_ms(now_ms)
        seen_ids: set[int] = set()
        lots: list[PositionRecord] = []
        for candidate in (pos, *(extra_lots or ())):
            if candidate.id in seen_ids:
                continue
            seen_ids.add(candidate.id)
            if candidate.direction == pos.direction and candidate.thin_qty > 0 and candidate.xyz_qty > 0:
                lots.append(candidate)
        if not lots:
            return
        if len(lots) > 1:
            q_t = self.quotes.get(pair_meta.thin_coin)
            q_x = self.quotes.get(pair_meta.xyz_coin)
            t_ref_sort = (q_t.ask_px if pos.direction == "sell_thin" else q_t.bid_px) if q_t is not None else Decimal("0")
            x_ref_sort = (q_x.ask_px if pos.direction == "buy_thin" else q_x.bid_px) if q_x is not None else Decimal("0")

            def _is_dust_sort(lot: PositionRecord) -> bool:
                if t_ref_sort <= 0 or x_ref_sort <= 0:
                    return False
                return min(lot.thin_qty * t_ref_sort, lot.xyz_qty * x_ref_sort) < MIN_EXIT_ORDER_USD

            lots.sort(key=lambda lot: (0 if _is_dust_sort(lot) else 1, lot.opened_ms, lot.id))
        for lot in lots:
            self.last_exit_attempt_ms[lot.id] = now_ms

        orig_thin = sum((lot.thin_qty for lot in lots), Decimal("0"))
        orig_xyz = sum((lot.xyz_qty for lot in lots), Decimal("0"))
        thin_step = Decimal(10) ** (-pair_meta.thin_sz_dec)
        all_lots_thin_hedged = all((lot.thin_qty - lot.xyz_qty) < thin_step for lot in lots)
        if full_close or all_lots_thin_hedged:
            target_thin = orig_thin
        else:
            min_leg = min(orig_thin, orig_xyz)
            q_min = (min_leg // thin_step) * thin_step
            target_thin = min(orig_thin, max(thin_step, q_min))
        close_qty = (target_thin // thin_step) * thin_step
        if close_qty <= 0:
            return

        fee_bps_leg = self.plan.policy.taker_fee_bps_per_leg
        thin_exit_buy = pos.direction == "sell_thin"

        rem_t_by_id: dict[int, Decimal] = {lot.id: lot.thin_qty for lot in lots}
        rem_x_by_id: dict[int, Decimal] = {lot.id: lot.xyz_qty for lot in lots}
        pnl_rem_t: dict[int, Decimal] = {lot.id: lot.thin_qty for lot in lots}
        pnl_rem_x: dict[int, Decimal] = {lot.id: lot.xyz_qty for lot in lots}
        booked_pnl_by_id: dict[int, Decimal] = {lot.id: Decimal("0") for lot in lots}
        booked_fee_by_id: dict[int, Decimal] = {lot.id: Decimal("0") for lot in lots}
        booked_pnl = Decimal("0")
        booked_fee = Decimal("0")

        def _compute_lot_realized(
            lot: PositionRecord,
            t_exit: Decimal,
            x_exit: Decimal,
            t_closed: Decimal,
            x_closed: Decimal,
        ) -> tuple[Decimal, Decimal]:
            pnl = Decimal("0")
            ntl = Decimal("0")
            if t_closed > 0 and t_exit > 0:
                pnl += (
                    (t_exit - lot.thin_entry_px)
                    if lot.direction == "buy_thin"
                    else (lot.thin_entry_px - t_exit)
                ) * t_closed
                ntl += (lot.thin_entry_px + t_exit) * t_closed
            if x_closed > 0 and x_exit > 0:
                pnl += (
                    (lot.xyz_entry_px - x_exit)
                    if lot.direction == "buy_thin"
                    else (x_exit - lot.xyz_entry_px)
                ) * x_closed
                ntl += (lot.xyz_entry_px + x_exit) * x_closed
            fee = ntl * fee_bps_leg / Decimal("10000")
            return pnl - fee, fee

        def _reduce_lots_fifo(dt: Decimal, dx: Decimal) -> None:
            left_t = dt
            left_x = dx
            for lot in lots:
                take_t = min(left_t, rem_t_by_id[lot.id]) if left_t > 0 else Decimal("0")
                take_x = min(left_x, rem_x_by_id[lot.id]) if left_x > 0 else Decimal("0")
                if take_t > 0 or take_x > 0:
                    self.ledger.partial_reduce_position(
                        lot.id,
                        reduced_thin_qty=take_t,
                        reduced_xyz_qty=take_x,
                    )
                    rem_t_by_id[lot.id] = max(Decimal("0"), rem_t_by_id[lot.id] - take_t)
                    rem_x_by_id[lot.id] = max(Decimal("0"), rem_x_by_id[lot.id] - take_x)
                    left_t -= take_t
                    left_x -= take_x
                if left_t <= 0 and left_x <= 0:
                    break

        def _book_exit_fill(dt: Decimal, t_px_leg: Decimal, dx: Decimal, x_px_leg: Decimal) -> None:
            nonlocal booked_pnl, booked_fee
            if not ((dt > 0 and t_px_leg > 0) or (dx > 0 and x_px_leg > 0)):
                return
            left_t = dt if (dt > 0 and t_px_leg > 0) else Decimal("0")
            left_x = dx if (dx > 0 and x_px_leg > 0) else Decimal("0")
            step_pnl = Decimal("0")
            step_fee = Decimal("0")
            for lot in lots:
                take_t = min(left_t, pnl_rem_t[lot.id]) if left_t > 0 else Decimal("0")
                take_x = min(left_x, pnl_rem_x[lot.id]) if left_x > 0 else Decimal("0")
                if take_t > 0 or take_x > 0:
                    net_p, fee_p = _compute_lot_realized(lot, t_px_leg, x_px_leg, take_t, take_x)
                    booked_pnl_by_id[lot.id] += net_p
                    booked_fee_by_id[lot.id] += fee_p
                    step_pnl += net_p
                    step_fee += fee_p
                    pnl_rem_t[lot.id] = max(Decimal("0"), pnl_rem_t[lot.id] - take_t)
                    pnl_rem_x[lot.id] = max(Decimal("0"), pnl_rem_x[lot.id] - take_x)
                    left_t -= take_t
                    left_x -= take_x
                if left_t <= 0 and left_x <= 0:
                    break
            booked_pnl += step_pnl
            booked_fee += step_fee
            fill_ts = int(time.time() * 1000)
            fill_day = utc_day_from_ms(fill_ts)
            self.ledger.record_daily_trade(
                fill_day,
                closed=0,
                pnl_usd=step_pnl,
                fee_usd=step_fee,
                ts_ms=fill_ts,
                record_rolling=False,
            )

        if not self.execute_live:
            sig_tq = self.quotes.get(pair_meta.thin_coin)
            if sig_tq is None:
                return
            thin_lim = Decimal(
                build_single_leg_wire(
                    asset=pair_meta.thin_asset,
                    sz_dec=pair_meta.thin_sz_dec,
                    is_buy=thin_exit_buy,
                    qty=close_qty,
                    quote=sig_tq,
                    slippage_bps=self.plan.policy.serial_thin_exit_slippage_bps * exit_dec.slippage_scale,
                    reduce_only=True,
                )["p"]
            )
            await asyncio.sleep(0.7)
            tq = self.quotes.get(pair_meta.thin_coin)
            xq = self.quotes.get(pair_meta.xyz_coin)
            if tq is None or xq is None:
                return
            t_ex = tq.ask_px if thin_exit_buy else tq.bid_px
            if (thin_exit_buy and t_ex > thin_lim) or ((not thin_exit_buy) and t_ex < thin_lim):
                self.ledger.emit_event(
                    "paper_exit_miss",
                    {
                        "pair": pair_meta.pair,
                        "reason": "thin_ioc_limit",
                        "thin_px": str(t_ex),
                        "thin_lim": str(thin_lim),
                    },
                )
                return
            close_l1 = compute_close_edge_bps(pos.direction, tq, xq)
            x_ex = xq.ask_px if pos.direction == "buy_thin" else xq.bid_px
            paper_x_qty = orig_xyz if close_qty >= orig_thin else close_qty
            _reduce_lots_fifo(close_qty, paper_x_qty)
            _book_exit_fill(close_qty, t_ex, paper_x_qty, x_ex)
            closed_ms_now = int(time.time() * 1000)
            exit_day = utc_day_from_ms(closed_ms_now)
            for lot in lots:
                if rem_t_by_id[lot.id] == 0 and rem_x_by_id[lot.id] == 0:
                    self.ledger.close_position(
                        lot.id,
                        thin_exit_px=t_ex,
                        xyz_exit_px=x_ex,
                        exit_edge_bps=close_l1,
                        closed_ms=closed_ms_now,
                        realized_pnl_usd=booked_pnl_by_id[lot.id],
                        est_fee_usd=booked_fee_by_id[lot.id],
                        close_reason=exit_dec.reason,
                    )
                    self.last_exit_attempt_ms.pop(lot.id, None)
                    self.ledger.record_daily_trade(exit_day, closed=1)
            if booked_pnl != 0:
                self.ledger.record_pnl_event(exit_day, booked_pnl, ts_ms=closed_ms_now)
            if booked_pnl < 0:
                self._check_rolling_loss_halt(exit_day, closed_ms_now)
            self._log(
                f"[PAPER CLOSE] {pair_meta.pair} ({exit_dec.reason}) qty={close_qty} "
                f"sig={exit_dec.exec_close_bps:.2f}bp -> close_edge={close_l1:.2f}bp net_pnl=${booked_pnl:+.4f}"
            )
            return

        assert self.exec_client is not None
        self._exec_in_flight += 1
        self._exec_epoch += 1
        try:
            tq = self.quotes[pair_meta.thin_coin]
            xyz_exit_buy = not thin_exit_buy

            thin_ref = tq.ask_px if thin_exit_buy else tq.bid_px
            carried_excess_xyz = max(Decimal("0"), orig_xyz - orig_thin)
            if thin_ref > 0:
                avail_usd = self.plan.limits.max_unhedged_usd - carried_excess_xyz * thin_ref
                if avail_usd <= 0:
                    return
                max_slice_thin = ((avail_usd / thin_ref) // thin_step) * thin_step
                if max_slice_thin < thin_step:
                    return
                close_qty = min(close_qty, max_slice_thin)

            # Thin-first tight reduceOnly serial exit: reject means keep hedged position untouched
            thin_wire = build_single_leg_wire(
                asset=pair_meta.thin_asset,
                sz_dec=pair_meta.thin_sz_dec,
                is_buy=thin_exit_buy,
                qty=close_qty,
                quote=tq,
                slippage_bps=self.plan.policy.serial_thin_exit_slippage_bps * exit_dec.slippage_scale,
                reduce_only=True,
            )
            try:
                out_thin = await self.exec_client.send_bulk_orders([thin_wire])
            except Exception as exc:
                reason = f"serial_exit_thin_ack_unknown:{pair_meta.pair}:{type(exc).__name__}"
                self.ledger.record_execution(
                    ts_ms=int(time.time() * 1000),
                    pair=pair_meta.pair,
                    action="CLOSE_SERIAL_THIN_ERR",
                    direction=pos.direction,
                    target_qty=close_qty,
                    thin_filled_qty=Decimal("0"),
                    thin_avg_px=Decimal("0"),
                    xyz_filled_qty=Decimal("0"),
                    xyz_avg_px=Decimal("0"),
                    ack_ms=0.0,
                    thin_oid=None,
                    xyz_oid=None,
                    raw_statuses=(f"{type(exc).__name__}:{exc}",),
                    outcome=f"error:{type(exc).__name__}",
                )
                self.ledger.set_halted(utc_day, reason)
                self.ledger.set_reconciliation_lock(reason)
                self._log(
                    f"[HALT] serial exit thin ack unknown on {pair_meta.pair}: {type(exc).__name__}: {exc}"
                )
                return

            thin_fill = _safe_leg(out_thin, 0)
            if thin_fill.filled_sz <= 0:
                self.ledger.record_execution(
                    ts_ms=int(time.time() * 1000),
                    pair=pair_meta.pair,
                    action="CLOSE_SERIAL_THIN_MISS",
                    direction=pos.direction,
                    target_qty=close_qty,
                    thin_filled_qty=Decimal("0"),
                    thin_avg_px=Decimal("0"),
                    xyz_filled_qty=Decimal("0"),
                    xyz_avg_px=Decimal("0"),
                    ack_ms=out_thin.ack_ms,
                    thin_oid=thin_fill.oid,
                    xyz_oid=None,
                    raw_statuses=out_thin.raw_statuses,
                    outcome=thin_fill.status,
                )
                self._log(
                    f"[LIVE EXIT MISS_SERIAL] {pair_meta.pair} ({exit_dec.reason}) thin_rejected "
                    f"sig={exit_dec.exec_close_bps:.2f}bp ack={out_thin.ack_ms}ms"
                )
                return

            # Persist confirmed thin exit fill BEFORE submitting leg-2 xyz hedge
            self.ledger.record_execution(
                ts_ms=int(time.time() * 1000),
                pair=pair_meta.pair,
                action="CLOSE_SERIAL_THIN",
                direction=pos.direction,
                target_qty=close_qty,
                thin_filled_qty=thin_fill.filled_sz,
                thin_avg_px=thin_fill.avg_px,
                xyz_filled_qty=Decimal("0"),
                xyz_avg_px=Decimal("0"),
                ack_ms=out_thin.ack_ms,
                thin_oid=thin_fill.oid,
                xyz_oid=None,
                raw_statuses=out_thin.raw_statuses,
                outcome=thin_fill.status,
            )
            _reduce_lots_fifo(thin_fill.filled_sz, Decimal("0"))
            _book_exit_fill(thin_fill.filled_sz, thin_fill.avg_px, Decimal("0"), Decimal("0"))

            # Size xyz close from remaining open exposure so asymmetric szDecimals never strands a remainder
            rem_thin_after = max(Decimal("0"), orig_thin - thin_fill.filled_sz)
            xyz_step = Decimal(10) ** (-pair_meta.xyz_sz_dec)
            raw_xyz_close = orig_xyz if rem_thin_after == 0 else max(Decimal("0"), orig_xyz - rem_thin_after)
            hedge_close_qty = min(orig_xyz, (raw_xyz_close // xyz_step) * xyz_step)

            try:
                if hedge_close_qty > 0:
                    xq_now = self._current_quote_fresh(pair_meta.xyz_coin)
                    xyz_wire = build_single_leg_wire(
                        asset=pair_meta.xyz_asset,
                        sz_dec=pair_meta.xyz_sz_dec,
                        is_buy=xyz_exit_buy,
                        qty=hedge_close_qty,
                        quote=xq_now,
                        slippage_bps=self.plan.policy.serial_xyz_hedge_slippage_bps * exit_dec.slippage_scale,
                        reduce_only=True,
                    )
                    out_xyz = await self.exec_client.send_bulk_orders([xyz_wire])
                    xyz_fill = _safe_leg(out_xyz, 0)
                    total_ack = round(out_thin.ack_ms + out_xyz.ack_ms, 2)
                    self.ledger.record_execution(
                        ts_ms=int(time.time() * 1000),
                        pair=pair_meta.pair,
                        action="CLOSE_SERIAL_XYZ",
                        direction=pos.direction,
                        target_qty=hedge_close_qty,
                        thin_filled_qty=Decimal("0"),
                        thin_avg_px=Decimal("0"),
                        xyz_filled_qty=xyz_fill.filled_sz,
                        xyz_avg_px=xyz_fill.avg_px,
                        ack_ms=out_xyz.ack_ms,
                        thin_oid=None,
                        xyz_oid=xyz_fill.oid,
                        raw_statuses=out_xyz.raw_statuses,
                        outcome=xyz_fill.status,
                    )
                    if xyz_fill.filled_sz > 0:
                        _reduce_lots_fifo(Decimal("0"), xyz_fill.filled_sz)
                        _book_exit_fill(Decimal("0"), Decimal("0"), xyz_fill.filled_sz, xyz_fill.avg_px)
                else:
                    xyz_fill = LegFillResult(Decimal("0"), Decimal("0"), None, "deferred", "sub_step_remainder")
                    total_ack = out_thin.ack_ms
            except Exception as exc:
                err_ts = int(time.time() * 1000)
                err_day = utc_day_from_ms(err_ts)
                if booked_pnl != 0:
                    self.ledger.record_pnl_event(err_day, booked_pnl, ts_ms=err_ts)
                reason = f"serial_exit_hedge_unknown:{pair_meta.pair}:{type(exc).__name__}"
                self.ledger.record_execution(
                    ts_ms=err_ts,
                    pair=pair_meta.pair,
                    action="CLOSE_SERIAL_XYZ_ERR",
                    direction=pos.direction,
                    target_qty=hedge_close_qty,
                    thin_filled_qty=Decimal("0"),
                    thin_avg_px=Decimal("0"),
                    xyz_filled_qty=Decimal("0"),
                    xyz_avg_px=Decimal("0"),
                    ack_ms=0.0,
                    thin_oid=None,
                    xyz_oid=None,
                    raw_statuses=(f"{type(exc).__name__}:{exc}",),
                    outcome=f"error:{type(exc).__name__}",
                )
                self.ledger.set_halted(err_day, reason)
                self.ledger.set_reconciliation_lock(reason)
                self._log(
                    f"[HALT] serial exit hedge error after thin close ({thin_fill.filled_sz}) "
                    f"on {pair_meta.pair}: {type(exc).__name__}: {exc}"
                )
                return

            try:
                t_qty, t_px, x_qty, x_px = await self._recover_mismatch(
                    pair_meta=pair_meta,
                    direction=pos.direction,
                    is_exit=True,
                    thin_fill=thin_fill,
                    xyz_fill=xyz_fill,
                    utc_day=utc_day,
                    orig_thin_qty=orig_thin,
                    orig_xyz_qty=orig_xyz,
                    pos_id=pos.id,
                    on_exit_fill=_book_exit_fill,
                    reduce_fn=_reduce_lots_fifo,
                )
            except Exception as exc:
                err_ts = int(time.time() * 1000)
                err_day = utc_day_from_ms(err_ts)
                if booked_pnl != 0:
                    self.ledger.record_pnl_event(err_day, booked_pnl, ts_ms=err_ts)
                reason = f"exit_recovery_error:{pair_meta.pair}:{type(exc).__name__}"
                self.ledger.record_execution(
                    ts_ms=err_ts,
                    pair=pair_meta.pair,
                    action="EXIT_RECOVERY_ERR",
                    direction=pos.direction,
                    target_qty=close_qty,
                    thin_filled_qty=Decimal("0"),
                    thin_avg_px=Decimal("0"),
                    xyz_filled_qty=Decimal("0"),
                    xyz_avg_px=Decimal("0"),
                    ack_ms=0.0,
                    thin_oid=None,
                    xyz_oid=None,
                    raw_statuses=(f"{type(exc).__name__}:{exc}",),
                    outcome=f"error:{type(exc).__name__}",
                )
                self.ledger.set_halted(err_day, reason)
                self.ledger.set_reconciliation_lock(reason)
                self._log(
                    f"[HALT] exit recovery error on {pair_meta.pair}: {type(exc).__name__}: {exc}"
                )
                return

            closed_ms_now = int(time.time() * 1000)
            exit_day = utc_day_from_ms(closed_ms_now)

            close_edge = (
                (
                    ((t_px - x_px) / x_px * Decimal("10000"))
                    if pos.direction == "buy_thin"
                    else ((x_px - t_px) / t_px * Decimal("10000"))
                )
                if (t_px > 0 and x_px > 0)
                else Decimal("0")
            )
            for lot in lots:
                if rem_t_by_id[lot.id] == 0 and rem_x_by_id[lot.id] == 0:
                    self.ledger.close_position(
                        lot.id,
                        thin_exit_px=t_px,
                        xyz_exit_px=x_px,
                        exit_edge_bps=close_edge,
                        closed_ms=closed_ms_now,
                        realized_pnl_usd=booked_pnl_by_id[lot.id],
                        est_fee_usd=booked_fee_by_id[lot.id],
                        close_reason=exit_dec.reason,
                    )
                    self.last_exit_attempt_ms.pop(lot.id, None)
                    self.ledger.record_daily_trade(exit_day, closed=1)

            # If a partial multi-lot bundle fill splits an asymmetric step or leaves a <=$2
            # tolerated residual across surviving rows (without reconciliation lock), consolidate atomically.
            surviving = [lot for lot in lots if rem_t_by_id[lot.id] > 0 or rem_x_by_id[lot.id] > 0]
            if len(surviving) > 1 and self.ledger.reconciliation_lock() is None:
                def _lot_violates_balance(rt_q: Decimal, rx_q: Decimal, px_ref: Decimal) -> bool:
                    ex_t_l = rt_q - rx_q
                    ex_x_l = rx_q - rt_q
                    return (
                        rt_q <= 0
                        or rx_q <= 0
                        or ex_t_l >= thin_step
                        or ex_x_l >= xyz_step
                        or (ex_t_l >= xyz_step and ex_t_l * px_ref >= Decimal("10.1"))
                    )

                any_unbal = any(
                    _lot_violates_balance(
                        rem_t_by_id[lot.id],
                        rem_x_by_id[lot.id],
                        max(lot.thin_entry_px, lot.xyz_entry_px),
                    )
                    for lot in surviving
                )
                if any_unbal:
                    agg_t = sum((rem_t_by_id[lot.id] for lot in surviving), Decimal("0"))
                    agg_x = sum((rem_x_by_id[lot.id] for lot in surviving), Decimal("0"))
                    if agg_t > 0 and agg_x > 0:
                        keep_lot = surviving[-1]
                        w_thin_px = sum((rem_t_by_id[l.id] * l.thin_entry_px for l in surviving), Decimal("0")) / agg_t
                        w_xyz_px = sum((rem_x_by_id[l.id] * l.xyz_entry_px for l in surviving), Decimal("0")) / agg_x
                        w_edge = (
                            sum(((rem_t_by_id[l.id] + rem_x_by_id[l.id]) * l.entry_edge_bps for l in surviving), Decimal("0"))
                            / (agg_t + agg_x)
                        )
                        earliest_opened = min(l.opened_ms for l in surviving)
                        absorb = [
                            (l.id, booked_pnl_by_id[l.id], booked_fee_by_id[l.id])
                            for l in surviving
                            if l.id != keep_lot.id
                        ]
                        self.ledger.consolidate_open_positions(
                            keep_lot.id,
                            qty=min(agg_t, agg_x),
                            thin_qty=agg_t,
                            xyz_qty=agg_x,
                            thin_entry_px=w_thin_px,
                            xyz_entry_px=w_xyz_px,
                            entry_edge_bps=w_edge,
                            opened_ms=earliest_opened,
                            absorb_closures=absorb,
                            thin_exit_px=t_px,
                            xyz_exit_px=x_px,
                            exit_edge_bps=close_edge,
                            closed_ms=closed_ms_now,
                            close_reason=f"{exit_dec.reason}:consolidated",
                        )
                        for abs_id, _, _ in absorb:
                            self.last_exit_attempt_ms.pop(abs_id, None)
                        self.ledger.record_daily_trade(exit_day, closed=len(absorb))

            if booked_pnl != 0:
                self.ledger.record_pnl_event(exit_day, booked_pnl, ts_ms=closed_ms_now)
            if booked_pnl < 0:
                self._check_rolling_loss_halt(exit_day, closed_ms_now)

            rem_thin_final = max(Decimal("0"), orig_thin - t_qty)
            rem_xyz_final = max(Decimal("0"), orig_xyz - x_qty)
            if rem_thin_final == 0 and rem_xyz_final == 0:
                lots_tag = f" lots={len(lots)}" if len(lots) > 1 else ""
                self._log(
                    f"[LIVE CLOSE_SERIAL] {pair_meta.pair} ({exit_dec.reason}) qty={t_qty}/{x_qty}{lots_tag} "
                    f"sig={exit_dec.exec_close_bps:.2f}bp -> exec={close_edge:.2f}bp net_pnl=${booked_pnl:+.4f} ack={total_ack}ms"
                )
            else:
                self._log(
                    f"[LIVE EXIT PARTIAL] {pair_meta.pair} ({exit_dec.reason}) closed=({t_qty},{x_qty}) "
                    f"rem=({rem_thin_final},{rem_xyz_final}) ack={total_ack}ms"
                )
        finally:
            self._exec_in_flight -= 1
            self._exec_epoch += 1

    async def _on_pair_update(self, pair_meta: PairMeta) -> None:
        lock = self.pair_locks[pair_meta.pair]
        if lock.locked():
            return
        async with lock:
            tq = self.quotes.get(pair_meta.thin_coin)
            xq = self.quotes.get(pair_meta.xyz_coin)
            tc = self.ctxs.get(pair_meta.thin_coin)
            xc = self.ctxs.get(pair_meta.xyz_coin)
            if tq is None or xq is None or tc is None or xc is None:
                return

            now_ms = int(time.time() * 1000)
            now_utc = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
            utc_day = utc_day_from_ms(now_ms)
            daily = self.ledger.get_or_init_daily(utc_day)
            if daily.halted or self.ledger.reconciliation_lock() is not None:
                return
            if self._check_rolling_loss_halt(utc_day, now_ms):
                return

            xyz_prev_1s = _select_xyz_mid_1s(self.xyz_mid_hist.get(pair_meta.xyz_coin), now_ms)
            open_pos = self.ledger.open_positions()
            pair_pos = [p for p in open_pos if p.pair == pair_meta.pair]

            # 1. Evaluate exits on any open lot for this pair first (bundling <$10.5 dust lots)
            if pair_pos:
                exit_evals: list[tuple[PositionRecord, ExitDecision]] = []
                for pos in pair_pos:
                    exit_dec, neg_since = evaluate_exit(
                        pos=pos,
                        thin_quote=tq,
                        xyz_quote=xq,
                        thin_ctx=tc,
                        xyz_ctx=xc,
                        now_ms=now_ms,
                        plan=self.plan,
                        xyz_prev_mid_1s=xyz_prev_1s,
                    )
                    if neg_since != pos.neg_funding_since_ms:
                        self.ledger.update_neg_funding_since(pos.id, neg_since)
                    exit_evals.append((pos, exit_dec))

                def _exit_cd_ok(lot: PositionRecord) -> bool:
                    last_ex = self.last_exit_attempt_ms.get(lot.id)
                    return last_ex is None or (now_ms - last_ex) >= 3000

                def _thin_ref_for(lot: PositionRecord) -> Decimal:
                    return tq.ask_px if lot.direction == "sell_thin" else tq.bid_px

                def _xyz_ref_for(lot: PositionRecord) -> Decimal:
                    return xq.ask_px if lot.direction == "buy_thin" else xq.bid_px

                def _lot_min_leg_usd(lot: PositionRecord) -> Decimal:
                    t_ref = _thin_ref_for(lot)
                    x_ref = _xyz_ref_for(lot)
                    if t_ref <= 0 or x_ref <= 0:
                        return MIN_EXIT_ORDER_USD
                    return min(lot.thin_qty * t_ref, lot.xyz_qty * x_ref)

                normal_evals = [(p, d) for p, d in exit_evals if _lot_min_leg_usd(p) >= MIN_EXIT_ORDER_USD]
                dust_evals = [(p, d) for p, d in exit_evals if _lot_min_leg_usd(p) < MIN_EXIT_ORDER_USD]

                for pos, exit_dec in normal_evals:
                    if exit_dec.should_exit and _exit_cd_ok(pos):
                        piggyback = [
                            p
                            for p, _ in dust_evals
                            if p.direction == pos.direction
                            and _exit_cd_ok(p)
                            and (Decimal(now_ms - p.opened_ms) / Decimal("1000")) >= Decimal(self.plan.policy.min_hold_secs)
                        ]
                        await self.execute_exit(
                            pair_meta,
                            pos,
                            exit_dec,
                            extra_lots=piggyback,
                            full_close=(len(pair_pos) == 1 + len(piggyback)),
                        )
                        return

                ready_dust = [(p, d) for p, d in dust_evals if d.should_exit and _exit_cd_ok(p)]
                if ready_dust:
                    lead_pos, lead_dec = max(ready_dust, key=lambda item: item[1].slippage_scale)
                    same_dir_ready = [p for p, _ in ready_dust if p.direction == lead_pos.direction]
                    same_dir_ready_ids = {p.id for p in same_dir_ready}
                    if not normal_evals:
                        extra_mature_dust = [
                            p
                            for p, _ in dust_evals
                            if p.id not in same_dir_ready_ids
                            and p.direction == lead_pos.direction
                            and _exit_cd_ok(p)
                            and (Decimal(now_ms - p.opened_ms) / Decimal("1000")) >= Decimal(self.plan.policy.min_hold_secs)
                        ]
                        bundle_lots = same_dir_ready + extra_mature_dust
                    else:
                        bundle_lots = same_dir_ready
                    t_ref_lead = _thin_ref_for(lead_pos)
                    x_ref_lead = _xyz_ref_for(lead_pos)
                    dust_thin_usd = sum((p.thin_qty * t_ref_lead for p in bundle_lots), Decimal("0"))
                    dust_xyz_usd = sum((p.xyz_qty * x_ref_lead for p in bundle_lots), Decimal("0"))
                    closes_entire_pair = (not normal_evals) and (len(bundle_lots) == len(pair_pos))
                    if closes_entire_pair or (
                        t_ref_lead > 0 and x_ref_lead > 0 and min(dust_thin_usd, dust_xyz_usd) >= MIN_EXIT_ORDER_USD
                    ):
                        other_dust = [p for p in bundle_lots if p.id != lead_pos.id]
                        await self.execute_exit(
                            pair_meta,
                            lead_pos,
                            lead_dec,
                            extra_lots=other_dust,
                            full_close=closes_entire_pair,
                        )
                        return

            # 2. Evaluate new entry
            dec = evaluate_entry(
                pair_meta=pair_meta,
                thin_quote=tq,
                xyz_quote=xq,
                thin_ctx=tc,
                xyz_ctx=xc,
                xyz_prev_mid_1s=xyz_prev_1s,
                now_ms=now_ms,
                now_utc=now_utc,
                plan=self.plan,
                daily_state=daily,
                open_positions=open_pos,
                last_pair_action_ms=self.last_pair_action_ms.get(pair_meta.pair),
            )
            if dec.approved:
                clip_est = dec.qty * dec.thin_ref_px
                is_serial = dec.edge_bps < self.plan.policy.bulk_entry_edge_bps
                active_pairs = {p.pair for p in open_pos} | set(self._pending_entries.keys())
                if pair_meta.pair not in active_pairs and len(active_pairs) >= self.plan.limits.max_concurrent_pairs:
                    return
                gross_open = sum(
                    (p.thin_qty * p.thin_entry_px + p.xyz_qty * p.xyz_entry_px for p in open_pos),
                    Decimal("0"),
                )
                pending_gross = sum((n * Decimal("2") for n, _ in self._pending_entries.values()), Decimal("0"))
                if gross_open + pending_gross + clip_est * Decimal("2") > self.plan.limits.max_gross_notional_usd:
                    return
                if is_serial:
                    pending_serial = sum((n for n, ser in self._pending_entries.values() if ser), Decimal("0"))
                    if pending_serial + clip_est > self.plan.limits.max_unhedged_usd:
                        return
                self._pending_entries[pair_meta.pair] = (clip_est, is_serial)
                try:
                    await self.execute_entry(pair_meta, dec)
                finally:
                    self._pending_entries.pop(pair_meta.pair, None)

    def _find_untracked_dex_positions(self) -> dict[str, Decimal]:
        tracked_coins = set(self.sz_decimals_by_coin.keys())
        untracked: dict[str, Decimal] = {}
        for dex in ("xyz", "para", "io"):
            st = self.info.clearinghouse_state(self.account_address, dex=dex)
            for ap in st.get("assetPositions", []):
                p = ap.get("position") or {}
                c = str(p.get("coin", ""))
                szi = Decimal(str(p.get("szi", "0")))
                if szi != 0 and c not in tracked_coins:
                    untracked[c] = szi
        return untracked

    async def flatten_all(self, *, max_attempts: int = 3, retry_delay_s: float = 1.0) -> int:
        """Close all open positions on tracked HIP-3 coins using reduceOnly IOC orders."""
        if not self.execute_live:
            raise RuntimeError("--flatten requires --execute-live")
        attempts_limit = max(1, int(max_attempts))
        slippage_schedule = (Decimal("0.004"), Decimal("0.010"), Decimal("0.025"))

        try:
            await self.preflight(live_mode=True, allow_positions=True, for_flatten=True)
            assert self.exec_client is not None

            untracked: dict[str, Decimal] = {}
            try:
                untracked = self._find_untracked_dex_positions()
                if untracked:
                    self._log(
                        f"[flatten] WARNING untracked positions on tracked dexes (not closed automatically): {untracked}"
                    )
            except Exception as exc:
                self._log(f"[flatten] WARNING failed checking untracked dex positions: {type(exc).__name__}: {exc}")

            all_open = self.ledger.open_positions()
            tracked_open_ids = {p.id for p in all_open if self._is_tracked_pos(p)}
            untracked_open = [p for p in all_open if not self._is_tracked_pos(p)]
            protected_coins = {c for p in untracked_open for c in (p.thin_coin, p.xyz_coin)}

            _, raw_exch_sizes, open_orders, _ = self.fetch_exchange_snapshot()
            exch_sizes = {c: s for c, s in raw_exch_sizes.items() if c not in protected_coins}
            if open_orders:
                oo_coins = sorted({str(o.get("coin", "?")) for o in open_orders})
                self._log(f"[flatten] WARNING open orders on tracked dexes ({len(open_orders)}): {oo_coins}")
            initial_sizes = dict(exch_sizes)

            if not exch_sizes:
                n = (
                    self.ledger.mark_all_open_flattened(
                        "manual_flatten_clean",
                        int(time.time() * 1000),
                        only_ids=tracked_open_ids,
                    )
                    if not open_orders
                    else 0
                )
                clean = (not untracked_open) and (not open_orders)
                if clean:
                    self.ledger.clear_reconciliation_lock()
                self.ledger.emit_event(
                    "flatten_result",
                    {
                        "clean": clean,
                        "attempts": 0,
                        "initial_sizes": {},
                        "residual_sizes": {},
                        "untracked_positions": {k: str(v) for k, v in sorted(untracked.items())},
                        "untracked_open_pairs": [p.pair for p in untracked_open],
                        "open_orders_count": len(open_orders),
                        "sqlite_closed_rows": n,
                    },
                )
                if not clean:
                    self._log(
                        f"[flatten] WARNING flatten incomplete: untracked_open={[p.pair for p in untracked_open]} "
                        f"open_orders={len(open_orders)}"
                    )
                    return 1
                self._log(f"[flatten] exchange already flat; marked {n} sqlite rows closed")
                return 0

            rem_sizes = dict(exch_sizes)
            attempts_run = 0
            for attempt in range(attempts_limit):
                slip = slippage_schedule[min(attempt, len(slippage_schedule) - 1)]
                unassigned = set(rem_sizes.keys())
                batches: list[tuple[str, list[tuple[str, Decimal, bool]]]] = []
                for pm in self.pairs:
                    if pm.thin_coin in unassigned and pm.xyz_coin in unassigned:
                        unassigned.remove(pm.thin_coin)
                        unassigned.remove(pm.xyz_coin)
                        batches.append(
                            (
                                pm.pair,
                                [
                                    (pm.thin_coin, rem_sizes[pm.thin_coin], True),
                                    (pm.xyz_coin, rem_sizes[pm.xyz_coin], False),
                                ],
                            )
                        )
                for coin in sorted(unassigned):
                    linked_pairs = self.coin_to_pairs.get(coin, ())
                    pair_name = linked_pairs[0].pair if linked_pairs else coin
                    is_thin = any(pm.thin_coin == coin for pm in linked_pairs)
                    batches.append((pair_name, [(coin, rem_sizes[coin], is_thin)]))

                for pair_name, batch_legs in batches:
                    wires: list[dict[str, Any]] = []
                    sent_legs: list[tuple[str, Decimal, bool]] = []
                    for coin, szi, is_thin in batch_legs:
                        try:
                            q = self._current_quote_fresh(coin, force_refresh=True)
                            asset = self.asset_by_coin[coin]
                            sz_dec = self.sz_decimals_by_coin[coin]
                            is_buy = szi < 0
                            base = q.ask_px if is_buy else q.bid_px
                            lim = base * (Decimal("1") + slip) if is_buy else base * (Decimal("1") - slip)
                            wire = build_order_wire(
                                asset,
                                is_buy,
                                format_hl_px(lim, sz_dec, round_up=is_buy),
                                format_hl_sz(abs(szi), sz_dec),
                                True,
                                "Ioc",
                            )
                        except Exception as exc:
                            self._log(
                                f"[flatten] attempt={attempt + 1} {coin} szi={szi} build_error={type(exc).__name__}: {exc}"
                            )
                            continue
                        wires.append(wire)
                        sent_legs.append((coin, szi, is_thin))

                    if not wires:
                        continue

                    try:
                        out = await self.exec_client.send_bulk_orders(wires)
                    except Exception as exc:
                        self._log(
                            f"[flatten] attempt={attempt + 1} {pair_name} send_error={type(exc).__name__}: {exc}"
                        )
                        continue

                    legs_desc = ",".join(f"{c}={sz}" for c, sz, _ in sent_legs)
                    self._log(
                        f"[flatten] attempt={attempt + 1} {pair_name} legs=[{legs_desc}] -> "
                        f"{out.top_status} {out.raw_statuses}"
                    )

                    thin_fill = LegFillResult(Decimal("0"), Decimal("0"), None, "none")
                    xyz_fill = LegFillResult(Decimal("0"), Decimal("0"), None, "none")
                    outcomes: list[str] = []
                    for idx, (_, _, is_thin) in enumerate(sent_legs):
                        leg_res = _safe_leg(out, idx)
                        outcomes.append(leg_res.status)
                        if is_thin:
                            thin_fill = leg_res
                        else:
                            xyz_fill = leg_res

                    if len(sent_legs) == 2:
                        direction = "flatten_pair"
                    else:
                        direction = "flatten_buy" if sent_legs[0][1] < 0 else "flatten_sell"

                    self.ledger.record_execution(
                        ts_ms=int(time.time() * 1000),
                        pair=pair_name,
                        action=f"FLATTEN_{attempt + 1}",
                        direction=direction,
                        target_qty=max(abs(sz) for _, sz, _ in sent_legs),
                        thin_filled_qty=thin_fill.filled_sz,
                        thin_avg_px=thin_fill.avg_px,
                        xyz_filled_qty=xyz_fill.filled_sz,
                        xyz_avg_px=xyz_fill.avg_px,
                        ack_ms=out.ack_ms,
                        thin_oid=thin_fill.oid,
                        xyz_oid=xyz_fill.oid,
                        raw_statuses=out.raw_statuses,
                        outcome="+".join(outcomes),
                    )

                if retry_delay_s > 0:
                    await asyncio.sleep(retry_delay_s)
                _, rem_raw, open_orders, _ = self.fetch_exchange_snapshot()
                rem_sizes = {c: s for c, s in rem_raw.items() if c not in protected_coins}
                attempts_run = attempt + 1
                if not rem_sizes:
                    break

            if rem_sizes:
                self.ledger.emit_event(
                    "flatten_result",
                    {
                        "clean": False,
                        "attempts": attempts_run,
                        "initial_sizes": {k: str(v) for k, v in sorted(initial_sizes.items())},
                        "residual_sizes": {k: str(v) for k, v in sorted(rem_sizes.items())},
                        "untracked_positions": {k: str(v) for k, v in sorted(untracked.items())},
                        "untracked_open_pairs": [p.pair for p in untracked_open],
                        "open_orders_count": len(open_orders),
                        "sqlite_closed_rows": 0,
                    },
                )
                self._log(
                    f"[flatten] WARNING residual positions remain after {attempts_run} attempt(s): {rem_sizes}; "
                    "sqlite OPEN rows preserved"
                )
                return 1

            n = (
                self.ledger.mark_all_open_flattened(
                    "manual_flatten",
                    int(time.time() * 1000),
                    only_ids=tracked_open_ids,
                )
                if not open_orders
                else 0
            )
            clean = (not untracked_open) and (not open_orders)
            if clean:
                self.ledger.clear_reconciliation_lock()
            self.ledger.emit_event(
                "flatten_result",
                {
                    "clean": clean,
                    "attempts": attempts_run,
                    "initial_sizes": {k: str(v) for k, v in sorted(initial_sizes.items())},
                    "residual_sizes": {},
                    "untracked_positions": {k: str(v) for k, v in sorted(untracked.items())},
                    "untracked_open_pairs": [p.pair for p in untracked_open],
                    "open_orders_count": len(open_orders),
                    "sqlite_closed_rows": n,
                },
            )
            if not clean:
                self._log(
                    f"[flatten] WARNING flatten incomplete: untracked_open={[p.pair for p in untracked_open]} "
                    f"open_orders={len(open_orders)}"
                )
                return 1
            self._log(
                f"[flatten] exchange positions cleanly flattened (0 open) in {attempts_run} attempt(s); "
                f"marked {n} sqlite rows closed"
            )
            return 0
        finally:
            if self.exec_client is not None:
                await self.exec_client.close()

    async def _run_periodic_reconcile(self) -> None:
        now_ms = int(time.time() * 1000)
        utc_day = utc_day_from_ms(now_ms)
        open_cnt = len(self.ledger.open_positions())
        daily = self.ledger.get_or_init_daily(utc_day)
        pong_cnt = self.exec_client.pong_count if self.exec_client else 0
        if not self.execute_live:
            self._log(
                f"[paper_hb] bbo={self.md_bbo_count} open={open_cnt} "
                f"daily_pnl=${daily.realized_pnl_usd:+.4f}"
            )
            return

        try:
            epoch_before = self._exec_epoch
            busy_before = self._exec_in_flight > 0 or any(l.locked() for l in self.pair_locks.values())
            _, exch_sizes, open_orders, total_eq = await asyncio.to_thread(self.fetch_exchange_snapshot)
            if self.start_equity_usd is not None:
                eq_delta = total_eq - self.start_equity_usd
                if eq_delta <= -self.plan.limits.max_daily_loss_usd and not daily.halted:
                    self.ledger.set_halted(utc_day, f"equity_loss:{eq_delta:.2f}")
                    self._log(f"[KILL] equity drawdown {eq_delta:.2f} triggered daily loss halt")
            busy_after = (
                self._exec_in_flight > 0
                or self._exec_epoch != epoch_before
                or any(l.locked() for l in self.pair_locks.values())
            )
            check_now_ms = int(time.time() * 1000)
            check_day = utc_day_from_ms(check_now_ms)
            if not busy_before and not busy_after:
                self._check_rolling_loss_halt(check_day, check_now_ms)
                db_sizes = self.ledger.expected_net_coin_sizes()
                errs = reconcile_positions(exch_sizes, db_sizes, self.sz_decimals_by_coin, open_orders)
                if errs:
                    halt_msg = "reconcile_mismatch:" + ";".join(errs)
                    self.ledger.set_halted(check_day, halt_msg)
                    self.ledger.set_reconciliation_lock(halt_msg)
                    self._log(f"[HALT] reconcile mismatch: {errs}")
                rec_tag = ""
            else:
                rec_tag = " rec=skipped_in_flight"
            daily = self.ledger.get_or_init_daily(check_day)
            self._log(
                f"[heartbeat] bbo={self.md_bbo_count} open={open_cnt} exch_coins={len(exch_sizes)} "
                f"eq=${total_eq:.2f} daily_pnl=${daily.realized_pnl_usd:+.4f} ws_pongs={pong_cnt} halted={daily.halted}{rec_tag}"
            )
        except Exception as exc:
            self._log(f"[reconcile_warn] {type(exc).__name__}: {exc}")

    async def _periodic_loop(self) -> None:
        last_ctx_mono = time.monotonic()
        last_rec_mono = time.monotonic()
        while not self.stop_event.is_set():
            await asyncio.sleep(1.0)
            now_m = time.monotonic()
            if now_m - last_ctx_mono >= self.plan.runtime.ctx_refresh_secs:
                last_ctx_mono = now_m
                with suppress(Exception):
                    await asyncio.to_thread(self.refresh_asset_ctxs)
            if now_m - last_rec_mono >= self.plan.runtime.reconcile_interval_secs:
                last_rec_mono = now_m
                await self._run_periodic_reconcile()

    async def run(self, duration_secs: int | None = None) -> int:
        eff_duration = duration_secs if duration_secs is not None else self.plan.runtime.duration_secs
        await self.preflight(live_mode=self.execute_live, allow_positions=False)

        periodic_task = asyncio.create_task(self._periodic_loop())
        t_start = time.monotonic()

        async def _duration_watchdog() -> None:
            if eff_duration > 0:
                await asyncio.sleep(eff_duration)
                self.stop_event.set()

        watchdog_task = asyncio.create_task(_duration_watchdog())
        backoff = 1.0

        try:
            while not self.stop_event.is_set():
                try:
                    async with ws_connect(HL_WS_URL, ping_interval=20, ping_timeout=20, max_size=None) as ws_md:
                        backoff = 1.0
                        last_md_ping = time.monotonic()
                        for coin in sorted(self.sz_decimals_by_coin.keys()):
                            await ws_md.send(
                                json.dumps({"method": "subscribe", "subscription": {"type": "bbo", "coin": coin}})
                            )
                        while not self.stop_event.is_set():
                            now_md = time.monotonic()
                            if now_md - last_md_ping >= float(self.plan.runtime.heartbeat_secs):
                                await ws_md.send(json.dumps({"method": "ping"}))
                                last_md_ping = now_md
                            try:
                                raw = await asyncio.wait_for(ws_md.recv(), timeout=2.0)
                            except asyncio.TimeoutError:
                                continue
                            local_ms = int(time.time() * 1000)
                            msg = json.loads(raw)
                            if msg.get("channel") != "bbo":
                                continue
                            data = msg.get("data")
                            if not isinstance(data, dict):
                                continue
                            coin = data.get("coin")
                            if coin not in self.coin_to_pairs:
                                continue
                            bb = data.get("bbo") or []
                            b0 = bb[0] if len(bb) > 0 and isinstance(bb[0], dict) else None
                            a0 = bb[1] if len(bb) > 1 and isinstance(bb[1], dict) else None
                            if b0 is None or a0 is None:
                                continue
                            q = BboQuote(
                                coin=coin,
                                l1_ms=int(data["time"]),
                                local_ms=local_ms,
                                bid_px=Decimal(str(b0["px"])),
                                bid_sz=Decimal(str(b0["sz"])),
                                ask_px=Decimal(str(a0["px"])),
                                ask_sz=Decimal(str(a0["sz"])),
                            )
                            self.quotes[coin] = q
                            self.md_bbo_count += 1
                            if coin in self.xyz_mid_hist:
                                self.xyz_mid_hist[coin].append((local_ms, q.mid_px))
                            for pm in self.coin_to_pairs[coin]:
                                task = asyncio.create_task(self._on_pair_update(pm))
                                self.in_flight_tasks.add(task)
                                task.add_done_callback(self._on_pair_task_done)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self.stop_event.is_set():
                        break
                    self._log(f"[ws_md_reconnect] {type(exc).__name__}: {exc}; sleeping {backoff:.1f}s")
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2.0, 15.0)
        finally:
            self.stop_event.set()
            periodic_task.cancel()
            watchdog_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await periodic_task
            with suppress(asyncio.CancelledError, Exception):
                await watchdog_task
            if self.in_flight_tasks:
                await asyncio.gather(*list(self.in_flight_tasks), return_exceptions=True)
            if self.exec_client is not None:
                await self.exec_client.close()
            elapsed = time.monotonic() - t_start
            utc_day = utc_day_from_ms(int(time.time() * 1000))
            daily = self.ledger.get_or_init_daily(utc_day)
            self._log(
                f"[shutdown] elapsed={elapsed:.1f}s bbo={self.md_bbo_count} open={len(self.ledger.open_positions())} "
                f"daily_opened={daily.trades_opened} daily_closed={daily.trades_closed} daily_pnl=${daily.realized_pnl_usd:+.4f}"
            )
        return 0
