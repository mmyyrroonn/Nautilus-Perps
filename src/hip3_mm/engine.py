"""Async runtime engine for pure-io Growth Mode coarse-grid + BBO-fronting market making."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
from datetime import datetime, timezone
from decimal import Decimal
from itertools import combinations
import json
import secrets
import sys
import time
from typing import Any

from .config import CoinQuoteConfig, Hip3MmPlan, coin_dex
from .ledger import Hip3MmLedger, utc_day_from_ms
from .quoting import (
    BboQuote,
    CoinInventory,
    CoinMeta,
    DesiredQuote,
    QuoteActionPlan,
    RestingOrder,
    evaluate_coin_quotes,
    evaluate_session_phase,
    needs_order_replace,
)
from .wire import (
    HL_WS_URL,
    KeepAliveInfoClient,
    UserRateLimit,
    WsMmExecClient,
    build_order_wire,
    format_hl_px,
    format_hl_sz,
    is_mm_cloid,
    is_rate_limit_error,
    make_cloid,
    ws_connect,
)


def _order_fills_by_position_chain(fills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order fills chronologically, chaining same-(time, coin) fills via startPosition -> endPosition."""
    if len(fills) <= 1:
        return list(fills)
    by_time: dict[int, list[dict[str, Any]]] = {}
    for f in fills:
        by_time.setdefault(int(f["time"]), []).append(f)

    out: list[dict[str, Any]] = []
    last_end_by_coin: dict[str, Decimal] = {}
    for t_ms in sorted(by_time.keys()):
        by_coin: dict[str, list[dict[str, Any]]] = {}
        for f in by_time[t_ms]:
            by_coin.setdefault(str(f.get("coin", "")), []).append(f)
        for coin in sorted(by_coin.keys()):
            group = by_coin[coin]
            if len(group) == 1:
                f0 = group[0]
                out.append(f0)
                if "startPosition" in f0:
                    sp = Decimal(str(f0["startPosition"]))
                    sz = Decimal(str(f0["sz"]))
                    last_end_by_coin[coin] = sp + (sz if str(f0["side"]) == "B" else -sz)
                continue

            if not all("startPosition" in f for f in group):
                ordered_g = sorted(group, key=lambda x: str(x.get("tid") or ""))
                out.extend(ordered_g)
                continue

            nodes: list[tuple[int, dict[str, Any], Decimal, Decimal, str]] = []
            for idx, f in enumerate(group):
                sp = Decimal(str(f["startPosition"]))
                sz = Decimal(str(f["sz"]))
                ep = sp + (sz if str(f["side"]) == "B" else -sz)
                nodes.append((idx, f, sp, ep, str(f.get("tid") or "")))

            remaining = list(nodes)
            cur_pos = last_end_by_coin.get(coin)
            while remaining:
                chosen_i: int | None = None
                if cur_pos is not None:
                    matches = [i for i, n in enumerate(remaining) if n[2] == cur_pos]
                    if matches:
                        chosen_i = min(matches, key=lambda i: (remaining[i][4], remaining[i][0]))
                if chosen_i is None:
                    end_vals = {n[3] for n in remaining}
                    # Exclude self-cycles when picking a chain root unless all starts appear in end_vals.
                    roots = [
                        i
                        for i, n in enumerate(remaining)
                        if not any(m[3] == n[2] and m[0] != n[0] for m in remaining)
                    ]
                    if not roots and end_vals:
                        roots = list(range(len(remaining)))
                    cand_indices = roots or list(range(len(remaining)))
                    chosen_i = min(cand_indices, key=lambda i: (remaining[i][4], remaining[i][0]))
                chosen = remaining.pop(chosen_i)
                out.append(chosen[1])
                cur_pos = chosen[3]
            if cur_pos is not None:
                last_end_by_coin[coin] = cur_pos
    return out


def _capped_ioc_px(
    base_px: Decimal, slip_frac: Decimal, *, is_buy: bool, sz_decimals: int
) -> str:
    """Compute an IOC limit price rounded inward so slippage stays within slip_frac."""
    raw_lim = (
        base_px * (Decimal("1") + slip_frac)
        if is_buy
        else base_px * (Decimal("1") - slip_frac)
    )
    rounded = Decimal(format_hl_px(raw_lim, sz_decimals, round_up=not is_buy))
    if is_buy:
        clamped = max(rounded, Decimal(format_hl_px(base_px, sz_decimals, round_up=False)))
    else:
        clamped = min(rounded, Decimal(format_hl_px(base_px, sz_decimals, round_up=True)))
    return format_hl_px(clamped, sz_decimals, round_up=not is_buy)


def discover_coins(
    info: KeepAliveInfoClient,
    plan: Hip3MmPlan,
    *,
    enforce_opening_gates: bool = True,
) -> dict[str, CoinMeta]:
    """Resolve HIP-3 asset indices, precision, and Growth Mode flags across configured DEXes."""
    needed_dexes = sorted({coin_dex(c.coin) for c in plan.coins})
    dexs = info.perp_dexs()
    dex_idx_by_name: dict[str, int] = {}
    for idx, d in enumerate(dexs):
        if isinstance(d, dict) and isinstance(d.get("name"), str):
            dex_idx_by_name[str(d["name"])] = idx

    for d in needed_dexes:
        if d not in dex_idx_by_name:
            raise RuntimeError(f"Hyperliquid perpDexs missing {d!r} deployer")

    by_dex: dict[str, dict[str, tuple[int, dict[str, Any]]]] = {}
    for d in needed_dexes:
        meta, _ = info.meta_and_asset_ctxs(d)
        by_dex[d] = {str(u["name"]): (i, u) for i, u in enumerate(meta.get("universe", []))}

    xyz_names: set[str] = set()
    if enforce_opening_gates and any(c.xyz_twin for c in plan.coins):
        if "xyz" in by_dex:
            xyz_names = set(by_dex["xyz"].keys())
        else:
            if "xyz" not in dex_idx_by_name:
                raise RuntimeError("Hyperliquid perpDexs missing 'xyz' needed for xyz_twin gating")
            xyz_meta = info.meta("xyz")
            xyz_names = {str(u["name"]) for u in xyz_meta.get("universe", [])}

    out: dict[str, CoinMeta] = {}
    for cfg in plan.coins:
        dex = coin_dex(cfg.coin)
        dex_map = by_dex[dex]
        if cfg.coin not in dex_map:
            raise RuntimeError(f"Configured coin not found in {dex} meta: {cfg.coin}")
        if enforce_opening_gates and cfg.xyz_twin and cfg.xyz_twin not in xyz_names:
            raise RuntimeError(f"Configured xyz_twin not found in xyz meta: {cfg.xyz_twin}")

        u_idx, u = dex_map[cfg.coin]
        delisted = bool(u.get("isDelisted", False))
        if enforce_opening_gates and delisted:
            raise RuntimeError(f"Refusing startup: {cfg.coin} is delisted")
        gm_raw = u.get("growthMode")
        gm_enabled = (not delisted) and str(gm_raw or "").lower() == "enabled"
        if enforce_opening_gates and plan.limits.require_growth_mode and not gm_enabled:
            raise RuntimeError(
                f"Refusing startup: {cfg.coin} growthMode={gm_raw!r} (must be 'enabled')"
            )
        out[cfg.coin] = CoinMeta(
            coin=cfg.coin,
            asset=100000 + dex_idx_by_name[dex] * 10000 + u_idx,
            sz_decimals=int(u["szDecimals"]),
            only_isolated=bool(u.get("onlyIsolated", False)),
            max_leverage=int(u.get("maxLeverage", 1)),
            growth_mode_enabled=gm_enabled,
            xyz_twin=cfg.xyz_twin,
        )
    return out


def verify_signer_controls_account(
    info: KeepAliveInfoClient,
    signer_address: str,
    account_address: str,
) -> None:
    """Verify via Hyperliquid userRole that signer owns or is authorized agent for account_address."""
    role = info.user_role(signer_address)
    if not isinstance(role, dict):
        raise RuntimeError(f"Invalid userRole response for signer {signer_address}: {role!r}")
    r_type = role.get("role")
    if r_type == "user":
        owner = signer_address.lower()
    elif r_type == "agent" and isinstance(role.get("data"), dict):
        owner = str(role["data"].get("user", "")).lower()
    else:
        raise RuntimeError(f"Signer {signer_address} has unauthorized userRole={role!r}")
    if not owner or owner != account_address.lower():
        raise RuntimeError(
            f"Signer {signer_address} controls {owner or 'unknown'}, expected {account_address}"
        )


def apply_fill_to_inventory(
    inv: CoinInventory,
    *,
    side: str,
    px: Decimal,
    sz: Decimal,
    ts_ms: int,
    lot_step: Decimal,
    start_pos_override: Decimal | None = None,
) -> tuple[CoinInventory, Decimal]:
    """Advance inventory state from a single fill and return (updated_inv, realized_pnl)."""
    start_pos = start_pos_override if start_pos_override is not None else inv.szi
    signed_delta = sz if side == "B" else -sz
    new_szi = start_pos + signed_delta

    if abs(start_pos) < lot_step or (start_pos > 0) == (signed_delta > 0):
        closed_pnl = Decimal("0")
        if abs(new_szi) < lot_step:
            return CoinInventory(), Decimal("0")
        if abs(start_pos) < lot_step:
            new_entry = px
            new_opened = ts_ms
        elif inv.entry_px > 0:
            new_entry = (abs(start_pos) * inv.entry_px + sz * px) / abs(new_szi)
            new_opened = inv.opened_ms or ts_ms
        else:
            # Never fabricate a partial fill average with $0 for an unrecorded prior lot.
            new_entry = Decimal("0")
            new_opened = inv.opened_ms or ts_ms
        return CoinInventory(szi=new_szi, entry_px=new_entry, opened_ms=new_opened), closed_pnl

    closed_sz = min(abs(start_pos), sz)
    if start_pos > 0:
        closed_pnl = (px - inv.entry_px) * closed_sz
    else:
        closed_pnl = (inv.entry_px - px) * closed_sz

    if abs(new_szi) < lot_step:
        return CoinInventory(), closed_pnl
    if (start_pos > 0) != (new_szi > 0):
        return CoinInventory(szi=new_szi, entry_px=px, opened_ms=ts_ms), closed_pnl
    return CoinInventory(szi=new_szi, entry_px=inv.entry_px, opened_ms=inv.opened_ms), closed_pnl


class Hip3MmRuntime:
    """Async market-making runtime supporting paper shadow simulation and mainnet live execution."""

    def __init__(
        self,
        *,
        plan: Hip3MmPlan,
        info_client: KeepAliveInfoClient,
        ledger: Hip3MmLedger,
        account_address: str = "",
        exec_client: WsMmExecClient | None = None,
        execute_live: bool = False,
    ) -> None:
        self.plan = plan
        self.info = info_client
        self.ledger = ledger
        self.account_address = account_address
        self.exec_client = exec_client
        self.execute_live = execute_live

        self.coins_cfg: dict[str, CoinQuoteConfig] = {c.coin: c for c in plan.coins}
        self.coins_meta: dict[str, CoinMeta] = {}
        self.xyz_to_io_coins: dict[str, list[str]] = {}

        self.quotes: dict[str, BboQuote] = {}
        self.io_mid_hist: dict[str, deque[tuple[int, Decimal]]] = {}
        self.xyz_mid_hist: dict[str, deque[tuple[int, Decimal]]] = {}
        self.inventory: dict[str, CoinInventory] = {}
        self.resting_orders: dict[str, dict[str, RestingOrder]] = {}
        # slot -> (cloid, sent_ms, notional_usd, is_buy) while placement ACK is unresolved
        self.pending_slots: dict[str, dict[str, tuple[str, int, Decimal, bool]]] = {}
        self.last_slot_attempt_ms: dict[tuple[str, str], int] = {}
        self.xyz_freeze_until_ms: dict[str, int] = {}
        self.vol_freeze_until_ms: dict[str, int] = {}
        self.coin_cooldown_until_ms: dict[str, int] = {}
        self.growth_mode_lost_ms: dict[str, int] = {}
        self._last_growth_mode_ok_ms: int = int(time.time() * 1000)
        self._last_rate_limit: UserRateLimit | None = None
        self._rl_suppress_opens: bool = False
        self._rl_reactive_until_ms: int = 0
        self._last_rest_bbo_refresh_ms: dict[str, int] = {}
        self._rest_bbo_refresh_inflight: set[str] = set()
        self._rl_cancel_backoff_until_ms: dict[tuple[str, str], int] = {}

        self.coin_locks: dict[str, asyncio.Lock] = {}
        self.in_flight_tasks: set[asyncio.Task[None]] = set()
        self.stop_event = asyncio.Event()
        self._quoting_active = False
        self._reconnect_sync_needed = False
        self._reconcile_lock = asyncio.Lock()
        self._last_halt_reconcile_ms = 0
        self._exec_in_flight = 0
        self._exec_epoch = 0
        self._fill_epoch = 0

        self._cloid_seq = secrets.randbits(16) << 16
        self._cloid_to_slot: dict[str, tuple[str, str]] = {}
        self._cloid_meta: dict[str, tuple[bool, Decimal, Decimal]] = {}
        self._cloid_ring: deque[str] = deque(maxlen=4096)
        self._oid_to_slot: dict[int, tuple[str, str]] = {}
        self._oid_meta: dict[int, tuple[bool, Decimal, Decimal]] = {}
        self._oid_ring: deque[int] = deque(maxlen=4096)
        self._seen_fill_sz_by_oid: dict[int, Decimal] = {}
        self._seen_fill_ring: deque[int] = deque(maxlen=4096)
        # coin -> {oid: (is_buy, rem_sz, px, cloid_low, seq)}
        self._pending_fill_reserves: dict[str, dict[int, tuple[bool, Decimal, Decimal, str | None, int]]] = {}
        # coin -> {oid: (slot, is_buy, rem_sz, px, cloid_low)} on ambiguous cancel errors
        self._ambiguous_cancel_reserves: dict[str, dict[int, tuple[str, bool, Decimal, Decimal, str | None]]] = {}
        self._reserve_seq = 0
        self._reserve_epoch = 0
        self._absorbed_oids: set[int] = set()
        self._absorbed_ring: deque[int] = deque(maxlen=4096)
        self._terminated_oids: set[int] = set()
        self._terminated_ring: deque[int] = deque(maxlen=4096)
        self._md_blocked_coins: set[str] = set()

        self._session_start_ms = int(time.time() * 1000)
        saved_sync = self.ledger.get_meta_int("last_live_fill_sync_ms")
        self._last_rest_fill_sync_ms = saved_sync if saved_sync is not None else self._session_start_ms
        self._last_coin_fill_ms: dict[str, int] = {}
        self._last_flatten_attempt_ms: dict[str, int] = {}
        self._paper_run_id = secrets.token_hex(6)
        self._paper_fill_seq = 0
        self._paper_oid_seq = 1_000_000

        self.abstraction = ""
        self._last_abstr_obs: str | None = None
        self._last_unified_eq_obs: tuple[int, Decimal] | None = None
        self.start_equity_usd: Decimal | None = None
        self.total_start_equity_usd: Decimal | None = None
        self.md_bbo_count = 0
        self.md_trade_count = 0

    def _log(self, msg: str) -> None:
        ts = datetime.now(tz=timezone.utc).strftime("%H:%M:%S")
        print(f"[{ts}] {msg}", file=sys.stdout, flush=True)

    def _on_task_done(self, task: asyncio.Task[None]) -> None:
        self.in_flight_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                self._log(f"[coin_task_err] {type(exc).__name__}: {exc}")

    def _alloc_cloid(self, coin: str, slot: str, ts_ms: int) -> str:
        self._cloid_seq += 1
        cloid = make_cloid(coin, slot, self._cloid_seq, ts_ms=ts_ms)
        low = cloid.lower()
        if len(self._cloid_ring) == self._cloid_ring.maxlen:
            old = self._cloid_ring.popleft()
            self._cloid_to_slot.pop(old, None)
            self._cloid_meta.pop(old, None)
        self._cloid_ring.append(low)
        self._cloid_to_slot[low] = (coin, slot)
        return cloid

    def _remember_oid(
        self,
        oid: int,
        coin: str,
        slot: str,
        order_meta: tuple[bool, Decimal, Decimal] | None = None,
    ) -> None:
        if oid not in self._oid_to_slot:
            if len(self._oid_ring) == self._oid_ring.maxlen:
                old = self._oid_ring.popleft()
                self._oid_to_slot.pop(old, None)
                self._oid_meta.pop(old, None)
            self._oid_ring.append(oid)
        self._oid_to_slot[oid] = (coin, slot)
        if order_meta is not None:
            self._oid_meta[oid] = order_meta

    def _record_seen_fill_oid(self, oid: int, sz: Decimal) -> None:
        if oid not in self._seen_fill_sz_by_oid:
            if len(self._seen_fill_ring) == self._seen_fill_ring.maxlen:
                old = self._seen_fill_ring.popleft()
                self._seen_fill_sz_by_oid.pop(old, None)
            self._seen_fill_ring.append(oid)
        self._seen_fill_sz_by_oid[oid] = self._seen_fill_sz_by_oid.get(oid, Decimal("0")) + sz

    def _pending_fill_delta_szi(self, coin: str) -> Decimal:
        delta = Decimal("0")
        for is_buy, rem_sz, _, _, _ in self._pending_fill_reserves.get(coin, {}).values():
            delta += rem_sz if is_buy else -rem_sz
        return delta

    def _pending_fill_entry_px(self, coin: str, eff_szi: Decimal) -> Decimal:
        if eff_szi == 0:
            return Decimal("0")
        want_buy = eff_szi > 0
        tot_sz = Decimal("0")
        tot_ntl = Decimal("0")
        for is_buy, rem_sz, order_px, _, _ in self._pending_fill_reserves.get(coin, {}).values():
            if is_buy == want_buy and rem_sz > 0 and order_px > 0:
                tot_sz += rem_sz
                tot_ntl += rem_sz * order_px
        return tot_ntl / tot_sz if tot_sz > 0 else Decimal("0")

    def _mark_absorbed_oid(self, oid: int) -> None:
        if oid in self._absorbed_oids:
            return
        if len(self._absorbed_ring) == self._absorbed_ring.maxlen:
            old = self._absorbed_ring.popleft()
            self._absorbed_oids.discard(old)
        self._absorbed_ring.append(oid)
        self._absorbed_oids.add(oid)

    def _set_pending_fill_reserve(
        self,
        coin: str,
        oid: int,
        is_buy: bool,
        rem_sz: Decimal,
        order_px: Decimal,
        cloid_low: str | None,
    ) -> None:
        coin_res = self._pending_fill_reserves.setdefault(coin, {})
        existing = coin_res.get(oid)
        if existing is not None:
            seq = existing[4]
        else:
            self._reserve_seq += 1
            seq = self._reserve_seq
        coin_res[oid] = (is_buy, rem_sz, order_px, cloid_low, seq)
        self._reserve_epoch += 1

    def _mark_terminated_oid(self, oid: int) -> None:
        if len(self._terminated_ring) == self._terminated_ring.maxlen:
            old = self._terminated_ring.popleft()
            self._terminated_oids.discard(old)
        self._terminated_ring.append(oid)
        self._terminated_oids.add(oid)

    def _gm_max_age_ms(self) -> int:
        return max(60_000, self.plan.runtime.ctx_refresh_secs * 4000)

    def _init_universe(self, *, enforce_opening_gates: bool = True) -> None:
        self.coins_meta = discover_coins(
            self.info, self.plan, enforce_opening_gates=enforce_opening_gates
        )
        self._last_growth_mode_ok_ms = int(time.time() * 1000)
        self.xyz_to_io_coins.clear()
        self.coin_locks.clear()
        for coin, meta in self.coins_meta.items():
            self.coin_locks[coin] = asyncio.Lock()
            self.io_mid_hist.setdefault(coin, deque())
            self.inventory.setdefault(coin, CoinInventory())
            self.resting_orders.setdefault(coin, {})
            self.pending_slots.setdefault(coin, {})
            if meta.xyz_twin:
                self.xyz_to_io_coins.setdefault(meta.xyz_twin, []).append(coin)
                self.xyz_mid_hist.setdefault(meta.xyz_twin, deque())

    def _active_dexes(self) -> list[str]:
        if self.coins_meta:
            return sorted({coin_dex(c) for c in self.coins_meta if coin_dex(c)})
        return sorted({coin_dex(c.coin) for c in self.plan.coins if coin_dex(c.coin)}) or ["io"]

    def fetch_exchange_snapshot(
        self,
    ) -> tuple[str, Decimal, dict[str, CoinInventory], list[dict[str, Any]]]:
        """Return (userAbstraction, usable_equity_usd, positions_by_coin, open_orders_on_tracked_coins)."""
        abstraction = self.info.user_abstraction(self.account_address)
        self._last_abstr_obs = abstraction
        spot_usdc = Decimal("0")
        if abstraction == "unifiedAccount":
            spot = self.info.spot_clearinghouse_state(self.account_address)
            for b in spot.get("balances", []):
                if b.get("coin") == "USDC":
                    spot_usdc = Decimal(str(b.get("total", "0")))
            self._last_unified_eq_obs = (int(time.time() * 1000), spot_usdc)

        active_dexes = self._active_dexes()
        multi_dex = len(active_dexes) > 1
        tracked = set(self.coins_meta.keys())

        # Read ALL open orders across active DEXes BEFORE clearinghouse_state so a resting fill cannot vanish.
        open_orders: list[dict[str, Any]] = []
        for dex in active_dexes:
            for oo in self.info.frontend_open_orders(self.account_address, dex=dex):
                coin = str(oo.get("coin", ""))
                if multi_dex and coin_dex(coin) != dex:
                    continue
                if not tracked or coin in tracked:
                    open_orders.append(oo)

        non_unified_av = Decimal("0")
        positions: dict[str, CoinInventory] = {}
        now_ms = int(time.time() * 1000)
        for dex in active_dexes:
            st = self.info.clearinghouse_state(self.account_address, dex=dex)
            dex_av = Decimal(str((st.get("marginSummary") or {}).get("accountValue", "0")))
            non_unified_av += dex_av
            for ap in st.get("assetPositions", []):
                p = ap.get("position") or {}
                coin = str(p.get("coin", ""))
                if multi_dex and coin_dex(coin) != dex:
                    continue
                if tracked and coin not in tracked:
                    continue
                szi = Decimal(str(p.get("szi", "0")))
                if szi != 0:
                    ep = Decimal(str(p.get("entryPx") or "0"))
                    upnl = Decimal(str(p.get("unrealizedPnl") or "0"))
                    prev = self.inventory.get(coin)
                    opened_ms = (
                        prev.opened_ms
                        if (prev is not None and prev.opened_ms is not None and (prev.szi > 0) == (szi > 0))
                        else now_ms
                    )
                    positions[coin] = CoinInventory(
                        szi=szi,
                        entry_px=ep,
                        opened_ms=opened_ms,
                        unrealized_pnl=upnl,
                    )

        # In unifiedAccount, spot USDC already includes cross + isolated unrealizedPnL across all DEXes.
        usable_equity = spot_usdc if abstraction == "unifiedAccount" else non_unified_av
        return abstraction, usable_equity, positions, open_orders

    def _refresh_growth_modes(self) -> list[str]:
        """Refresh Growth Mode status per active DEX; applies each DEX immediately on partial failure."""
        now_ms = int(time.time() * 1000)
        lost: list[str] = []
        had_error = False
        for dex in self._active_dexes():
            try:
                meta, _ = self.info.meta_and_asset_ctxs(dex)
            except Exception as exc:
                had_error = True
                self._log(f"[ctx_refresh_warn] dex={dex}: {type(exc).__name__}: {exc}")
                continue
            gm_by_coin = {
                str(u["name"]): (not bool(u.get("isDelisted", False)))
                and (str(u.get("growthMode", "")).lower() == "enabled")
                for u in meta.get("universe", [])
            }
            for coin, cm in list(self.coins_meta.items()):
                if coin_dex(coin) != dex:
                    continue
                enabled = gm_by_coin.get(coin, False)
                if cm.growth_mode_enabled != enabled:
                    self.coins_meta[coin] = CoinMeta(
                        coin=cm.coin,
                        asset=cm.asset,
                        sz_decimals=cm.sz_decimals,
                        only_isolated=cm.only_isolated,
                        max_leverage=cm.max_leverage,
                        growth_mode_enabled=enabled,
                        xyz_twin=cm.xyz_twin,
                    )
                    if not enabled:
                        self.growth_mode_lost_ms.setdefault(coin, now_ms)
                        lost.append(coin)
                        self.ledger.emit_event("growth_mode_lost", {"coin": coin})
                        self._log(f"[WARN] {coin} lost Growth Mode! Suppressing new opens & winding down.")
                    else:
                        self.growth_mode_lost_ms.pop(coin, None)
                        self.ledger.emit_event("growth_mode_restored", {"coin": coin})
        if not had_error:
            self._last_growth_mode_ok_ms = now_ms
        return lost

    def _fetch_l2_quote(self, coin: str, *, require_exchange_time: bool = False) -> BboQuote:
        bk = self.info.l2_book(coin)
        lv = bk.get("levels", [[], []])
        if not lv[0] or not lv[1]:
            raise RuntimeError(f"Empty l2Book on {coin}")
        now_ms = int(time.time() * 1000)
        raw_t = bk.get("time")
        if require_exchange_time and (raw_t is None or isinstance(raw_t, bool)):
            l1_ms = 0
        else:
            l1_ms = int(raw_t) if (raw_t is not None and not isinstance(raw_t, bool)) else now_ms
        return BboQuote(
            coin=coin,
            l1_ms=l1_ms,
            local_ms=now_ms,
            bid_px=Decimal(str(lv[0][0]["px"])),
            bid_sz=Decimal(str(lv[0][0]["sz"])),
            ask_px=Decimal(str(lv[1][0]["px"])),
            ask_sz=Decimal(str(lv[1][0]["sz"])),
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
            q = self._fetch_l2_quote(coin)
            self.quotes[coin] = q
        return q

    async def preflight(
        self,
        *,
        live_mode: bool,
        allow_positions: bool = False,
        for_flatten: bool = False,
    ) -> None:
        self._init_universe(enforce_opening_gates=not for_flatten)
        if not live_mode:
            for sp in self.ledger.get_positions():
                if sp.coin in self.coins_meta and sp.szi != 0:
                    self.inventory[sp.coin] = CoinInventory(
                        szi=sp.szi,
                        entry_px=sp.entry_px,
                        opened_ms=sp.opened_ms,
                    )
            self._log(
                f"[preflight] mode={self.plan.mode} coins={sorted(self.coins_meta)} growth_mode=enabled"
            )
            return

        if not self.account_address or self.exec_client is None:
            raise RuntimeError("Live mode requires HIP3_MM_ACCOUNT_ADDRESS and WsMmExecClient")

        verify_signer_controls_account(
            self.info, self.exec_client.signer_address, self.account_address
        )

        abstraction, usable_eq, exch_positions, open_orders = self.fetch_exchange_snapshot()
        self.abstraction = abstraction

        if abstraction not in ("unifiedAccount", "disabled", "default"):
            if for_flatten:
                self._log(f"[flatten] WARNING userAbstraction={abstraction!r}; continuing reduceOnly flatten")
            else:
                raise RuntimeError(
                    f"Refusing live start: unsupported userAbstraction={abstraction!r} "
                    "(expected 'unifiedAccount', 'disabled', or 'default')"
                )

        if for_flatten:
            await self.exec_client.connect()
            return

        active_dexes = self._active_dexes()
        if abstraction != "unifiedAccount" and len(active_dexes) > 1:
            raise RuntimeError(
                f"Refusing multi-DEX live start with userAbstraction={abstraction!r} "
                f"on dexes={active_dexes}: multi-DEX quoting requires 'unifiedAccount' "
                "for atomic equity accounting and shared cross-DEX margin"
            )

        today = utc_day_from_ms(int(time.time() * 1000))
        daily = self.ledger.get_or_init_daily(today)
        daily_was_halted = daily.halted
        daily_was_reason = daily.halt_reason
        total_was_halted, total_was_reason = self.ledger.is_total_halted()
        existing_day_base = daily.start_equity_usd
        existing_total_base = self.ledger.get_total_start_equity()

        # Persist observed equity breaches against existing baselines before fill-history I/O can time out.
        if (
            existing_total_base is not None
            and (usable_eq - existing_total_base) <= -self.plan.limits.max_total_loss_usd
            and not self.ledger.is_total_halted()[0]
        ):
            self.ledger.set_total_halted(f"total_equity_loss:{usable_eq - existing_total_base:.2f}")
        if (
            existing_day_base is not None
            and (usable_eq - existing_day_base) <= -self.plan.limits.max_daily_loss_usd
            and not daily.halted
        ):
            self.ledger.set_halted(today, f"equity_loss:{usable_eq - existing_day_base:.2f}")

        saved_sync = self.ledger.get_meta_int("last_live_fill_sync_ms")
        if saved_sync is not None:
            total_before_sync = self.ledger.is_total_halted()[0]
            await self._sync_live_fills(max(0, saved_sync - 5000))
            if not total_before_sync and self.ledger.is_total_halted()[0]:
                total_was_halted, total_was_reason = self.ledger.is_total_halted()

        daily = self.ledger.get_or_init_daily(today)
        total_realized = self.ledger.get_total_realized_pnl_usd("live")
        if total_realized <= -self.plan.limits.max_total_loss_usd and not self.ledger.is_total_halted()[0]:
            self.ledger.set_total_halted(f"total_realized_loss:{total_realized:.2f}")
        if (
            daily.realized_pnl_usd <= -self.plan.limits.max_daily_loss_usd
            and not daily.halted
        ):
            self.ledger.set_halted(today, f"daily_realized_loss:{daily.realized_pnl_usd:.2f}")

        if usable_eq < self.plan.limits.min_start_equity_usd:
            raise RuntimeError(
                f"Refusing live start: usable equity ${usable_eq:.2f} < min_start_equity_usd ${self.plan.limits.min_start_equity_usd}"
            )

        self.start_equity_usd = self.ledger.ensure_daily_start_equity(today, usable_eq)
        eq_delta = usable_eq - self.start_equity_usd
        self.total_start_equity_usd = self.ledger.ensure_total_start_equity(usable_eq)
        total_eq_delta = usable_eq - self.total_start_equity_usd

        if daily_was_halted:
            raise RuntimeError(
                f"Refusing live start: UTC day {today} already halted ({daily_was_reason})"
            )
        if total_was_halted:
            raise RuntimeError(f"Refusing live start: cumulative loss halt active ({total_was_reason})")
        if eq_delta <= -self.plan.limits.max_daily_loss_usd:
            raise RuntimeError(
                f"Refusing live start: daily equity drawdown ${eq_delta:.2f} "
                f"(vs ${self.start_equity_usd:.2f}) breaches max_daily_loss_usd ${self.plan.limits.max_daily_loss_usd}"
            )
        if total_eq_delta <= -self.plan.limits.max_total_loss_usd:
            raise RuntimeError(
                f"Refusing live start: cumulative equity drawdown ${total_eq_delta:.2f} "
                f"(vs ${self.total_start_equity_usd:.2f}) breaches max_total_loss_usd ${self.plan.limits.max_total_loss_usd}"
            )
        if total_realized <= -self.plan.limits.max_total_loss_usd:
            raise RuntimeError(
                f"Refusing live start: cumulative realized PnL ${total_realized:.2f} "
                f"breaches max_total_loss_usd ${self.plan.limits.max_total_loss_usd}"
            )
        if daily.realized_pnl_usd <= -self.plan.limits.max_daily_loss_usd:
            raise RuntimeError(
                f"Refusing live start: daily realized PnL ${daily.realized_pnl_usd:.2f} "
                f"breaches max_daily_loss_usd ${self.plan.limits.max_daily_loss_usd}"
            )

        if not allow_positions:
            if open_orders:
                coins = sorted({str(o.get("coin", "?")) for o in open_orders})
                raise RuntimeError(
                    f"Startup failed: {len(open_orders)} open orders already exist on tracked io coins {coins}"
                )
            if exch_positions:
                pos_desc = {c: str(inv.szi) for c, inv in sorted(exch_positions.items())}
                raise RuntimeError(
                    f"Startup failed: existing positions on tracked io coins {pos_desc}; run --flatten first"
                )

        needed_lev_updates: list[tuple[str, CoinMeta, int, bool, int]] = []
        for coin, meta in sorted(self.coins_meta.items()):
            desired_lev = min(self.plan.limits.target_leverage, meta.max_leverage)
            desired_cross = not meta.only_isolated
            aad = self.info.active_asset_data(self.account_address, coin)
            lev_info = aad.get("leverage") or {}
            cur_type = str(lev_info.get("type", ""))
            cur_val = int(lev_info.get("value", 0) or 0)
            cur_cross = cur_type == "cross"
            if cur_val != desired_lev or cur_cross != desired_cross:
                needed_lev_updates.append((coin, meta, desired_lev, desired_cross, cur_val))

        rl = self.info.user_rate_limit(self.account_address)
        self._last_rate_limit = rl
        req_floor = max(
            self.plan.policy.min_rate_limit_headroom + len(needed_lev_updates),
            len(needed_lev_updates) + 10,
            1,
        )
        if rl.headroom < req_floor:
            raise RuntimeError(
                f"Refusing live start: Hyperliquid API request headroom {rl.headroom} < {req_floor} "
                f"(used={rl.requests_used}, cap={rl.requests_cap}, cumVlm=${rl.cum_vlm_usd})"
            )

        await self.exec_client.connect()

        adjusted: list[str] = []
        for coin, meta, desired_lev, desired_cross, cur_val in needed_lev_updates:
            ok, msg = await self.exec_client.update_leverage(
                meta.asset, is_cross=desired_cross, leverage=desired_lev
            )
            if not ok:
                raise RuntimeError(
                    f"Failed updateLeverage({coin}, cross={desired_cross}, {desired_lev}x): {msg}"
                )
            adjusted.append(
                f"{coin}:{'cross' if desired_cross else 'iso'}:{cur_val}x->{desired_lev}x"
            )
        if adjusted:
            rl = UserRateLimit(
                cum_vlm_usd=rl.cum_vlm_usd,
                requests_used=rl.requests_used + len(adjusted),
                requests_cap=rl.requests_cap,
                requests_surplus=rl.requests_surplus,
            )
            self._last_rate_limit = rl

        if self.ledger.get_meta_int("last_live_fill_sync_ms") is None:
            self.ledger.set_meta_int("last_live_fill_sync_ms", self._session_start_ms)

        self._log(
            f"[preflight] LIVE OK | acct={self.account_address} abstraction={abstraction} "
            f"eq=${usable_eq:.2f} day_base=${self.start_equity_usd:.2f} rl_rem={rl.headroom} "
            f"coins={sorted(self.coins_meta)} lev={adjusted or 'ok'}"
        )
        self.ledger.emit_event(
            "preflight_ok",
            {
                "account": self.account_address,
                "abstraction": abstraction,
                "usable_eq": str(usable_eq),
                "daily_start_eq": str(self.start_equity_usd),
                "rl_headroom": rl.headroom,
                "coins": sorted(self.coins_meta),
                "lev_adjusted": adjusted,
            },
        )

    def _ref_px(self, coin: str) -> Decimal:
        q = self.quotes.get(coin)
        if q is not None and q.mid_px > 0:
            return q.mid_px
        ep = self.inventory.get(coin, CoinInventory()).entry_px
        if ep > 0:
            return ep
        res_vals = list(self._pending_fill_reserves.get(coin, {}).values())
        return res_vals[-1][2] if res_vals else Decimal("0")

    def _portfolio_gross_usd(self) -> Decimal:
        gross = Decimal("0")
        for coin in set(self.inventory) | set(self._pending_fill_reserves):
            eff_szi = self.inventory.get(coin, CoinInventory()).szi + self._pending_fill_delta_szi(coin)
            if eff_szi == 0:
                continue
            gross += abs(eff_szi) * self._ref_px(coin)
        return gross

    def _portfolio_gross_for_coin(self, target_coin: str) -> Decimal:
        """Filled gross exposure plus unwind-first worst-case open-slot headroom on other coins."""
        target_eff = self.inventory.get(target_coin, CoinInventory()).szi + self._pending_fill_delta_szi(target_coin)
        gross = abs(target_eff * self._ref_px(target_coin))
        for c in self.coins_meta:
            if c == target_coin:
                continue
            c_eff = self.inventory.get(c, CoinInventory()).szi + self._pending_fill_delta_szi(c)
            c_signed_usd = c_eff * self._ref_px(c)
            worst_c = abs(c_signed_usd)
            res_ntl_by_cloid: dict[str, Decimal] = {}
            for r in self._pending_fill_reserves.get(c, {}).values():
                if r[3]:
                    res_ntl_by_cloid[r[3]] = res_ntl_by_cloid.get(r[3], Decimal("0")) + r[1] * r[2]
            for slot in ("bid_open", "ask_open"):
                ro = self.resting_orders.get(c, {}).get(slot)
                pend = self.pending_slots.get(c, {}).get(slot)
                if ro is not None:
                    ntl, is_buy = ro.sz * ro.px, ro.is_buy
                elif pend is not None:
                    rem_ntl = pend[2] - res_ntl_by_cloid.get(pend[0].lower(), Decimal("0"))
                    if rem_ntl <= 0:
                        continue
                    ntl, is_buy = rem_ntl, pend[3]
                else:
                    continue
                signed = ntl if is_buy else -ntl
                # Reserve worst of immediate open fill OR unwind_ro filling first then open slot filling.
                slot_worst = max(abs(c_signed_usd + signed), ntl)
                if slot_worst > worst_c:
                    worst_c = slot_worst
            for a_slot, a_buy, a_rem, a_px, _ in self._ambiguous_cancel_reserves.get(c, {}).values():
                if a_slot in ("bid_open", "ask_open"):
                    ntl = a_rem * a_px
                    signed = ntl if a_buy else -ntl
                    slot_worst = max(abs(c_signed_usd + signed), ntl)
                    if slot_worst > worst_c:
                        worst_c = slot_worst
            gross += worst_c
        return gross

    def _build_coin_plan(self, coin: str, now_ms: int) -> QuoteActionPlan:
        bbo = self.quotes[coin]
        meta = self.coins_meta[coin]
        cfg = self.coins_cfg[coin]
        now_utc = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
        daily = self.ledger.get_or_init_daily(utc_day_from_ms(now_ms))
        total_halted, _ = self.ledger.is_total_halted()
        xyz_bbo = self.quotes.get(meta.xyz_twin) if meta.xyz_twin else None
        xyz_hist = self.xyz_mid_hist.get(meta.xyz_twin, ()) if meta.xyz_twin else ()
        gm_stale = (now_ms - self._last_growth_mode_ok_ms) > self._gm_max_age_ms()
        md_unavailable = (
            (coin in self._md_blocked_coins)
            or (bool(meta.xyz_twin) and meta.xyz_twin in self._md_blocked_coins)
            or self._reconnect_sync_needed
        )
        pend_delta = self._pending_fill_delta_szi(coin)
        eff_szi = self.inventory.get(coin, CoinInventory()).szi + pend_delta

        return evaluate_coin_quotes(
            coin_meta=meta,
            coin_cfg=cfg,
            bbo=bbo,
            xyz_bbo=xyz_bbo,
            inventory=self.inventory.get(coin, CoinInventory()),
            existing_orders=self.resting_orders.get(coin, {}),
            portfolio_gross_usd=self._portfolio_gross_for_coin(coin),
            io_mid_hist=self.io_mid_hist.get(coin, ()),
            xyz_mid_hist=xyz_hist,
            xyz_freeze_until_ms=self.xyz_freeze_until_ms.get(coin),
            coin_cooldown_until_ms=self.coin_cooldown_until_ms.get(coin),
            growth_mode_lost_ms=self.growth_mode_lost_ms.get(coin),
            growth_mode_stale=gm_stale,
            pending_fill_delta_szi=pend_delta,
            pending_entry_px=self._pending_fill_entry_px(coin, eff_szi),
            md_unavailable=md_unavailable,
            ambiguous_cancel_pending=bool(self._ambiguous_cancel_reserves.get(coin)),
            blackout_windows=self.plan.blackout_windows,
            limits=self.plan.limits,
            policy=self.plan.policy,
            quote_stale_ms=int(self.plan.runtime.quote_stale_secs * Decimal("1000")),
            now_ms=now_ms,
            now_utc=now_utc,
            halted=(daily.halted or total_halted),
            vol_freeze_until_ms=self.vol_freeze_until_ms.get(coin),
            rate_limit_low=self._rl_suppress_opens,
        )

    def _update_plan_freezes(self, coin: str, plan_res: QuoteActionPlan) -> None:
        if plan_res.new_xyz_freeze_until_ms is not None:
            self.xyz_freeze_until_ms[coin] = plan_res.new_xyz_freeze_until_ms
        else:
            self.xyz_freeze_until_ms.pop(coin, None)
        if plan_res.new_vol_freeze_until_ms is not None:
            self.vol_freeze_until_ms[coin] = plan_res.new_vol_freeze_until_ms
        else:
            self.vol_freeze_until_ms.pop(coin, None)

    def _trip_rate_limit_guard(self, coin: str, ack_now_ms: int) -> None:
        was_suppressed = self._rl_suppress_opens
        self._rl_suppress_opens = True
        self._rl_reactive_until_ms = max(self._rl_reactive_until_ms, ack_now_ms + 30_000)
        if not was_suppressed:
            self._log(
                f"[WARN] Rate-limit error on {coin}; suppressing ro=False opens across all coins"
            )
            self.ledger.emit_event(
                "rate_limit_suppress_opens", {"coin": coin, "reactive": True}
            )
            with suppress(RuntimeError):
                asyncio.get_running_loop()
                for c in self.coins_meta:
                    self._schedule_coin_update(c)

    def _clear_unwind_attempt_if_not_rl_backed_off(self, coin: str, now_ms: int) -> None:
        if self.last_slot_attempt_ms.get((coin, "unwind_ro"), 0) <= now_ms:
            self.last_slot_attempt_ms.pop((coin, "unwind_ro"), None)

    async def _cancel_all_live_mm_orders(
        self,
        *,
        only_coin: str | None = None,
        only_ro_false: bool = False,
        honor_rl_backoff: bool = True,
    ) -> None:
        if self.exec_client is None:
            return
        now_ms = int(time.time() * 1000)
        targets: list[tuple[str, str, int, int]] = []
        pend_targets: list[tuple[str, str, int, str]] = []
        coins = [only_coin] if only_coin else list(self.coins_meta.keys())
        for c in coins:
            meta = self.coins_meta.get(c)
            if meta is None:
                continue
            for slot, ro in list(self.resting_orders.get(c, {}).items()):
                if only_ro_false and ro.reduce_only:
                    continue
                if honor_rl_backoff and now_ms < self._rl_cancel_backoff_until_ms.get((c, slot), 0):
                    continue
                targets.append((c, slot, meta.asset, ro.oid))
            for slot, pend in list(self.pending_slots.get(c, {}).items()):
                if only_ro_false and slot == "unwind_ro":
                    continue
                if honor_rl_backoff and now_ms < self._rl_cancel_backoff_until_ms.get((c, slot), 0):
                    continue
                pend_targets.append((c, slot, meta.asset, pend[0]))

        if targets:
            try:
                out = await self.exec_client.cancel_orders([(asset, oid) for _, _, asset, oid in targets])
                ack_ms = int(time.time() * 1000)
                rl_hit = is_rate_limit_error(out.error)
                for (c, slot, _, oid), st in zip(targets, out.statuses):
                    if is_rate_limit_error(st.error or out.error):
                        rl_hit = True
                        self._rl_cancel_backoff_until_ms[(c, slot)] = max(
                            self._rl_cancel_backoff_until_ms.get((c, slot), 0),
                            ack_ms + 10_500,
                        )
                    if st.ok or (st.error and ("already" in st.error.lower() or "never" in st.error.lower())):
                        cur = self.resting_orders.get(c, {}).get(slot)
                        if cur is not None and cur.oid == oid:
                            self.resting_orders[c].pop(slot, None)
                        self._rl_cancel_backoff_until_ms.pop((c, slot), None)
                if rl_hit:
                    self._trip_rate_limit_guard(only_coin or "cancel_all", ack_ms)
            except Exception as exc:
                self._log(f"[cancel_all_err] {type(exc).__name__}: {exc}")

        if pend_targets:
            with suppress(Exception):
                c_out = await self.exec_client.cancel_by_cloid([(asset, cl) for _, _, asset, cl in pend_targets])
                ack_p_ms = int(time.time() * 1000)
                rl_hit_p = is_rate_limit_error(c_out.error)
                for (c, slot, _, cl), st in zip(pend_targets, c_out.statuses):
                    if is_rate_limit_error(st.error or c_out.error):
                        rl_hit_p = True
                        self._rl_cancel_backoff_until_ms[(c, slot)] = max(
                            self._rl_cancel_backoff_until_ms.get((c, slot), 0),
                            ack_p_ms + 10_500,
                        )
                    if st.ok:
                        cur = self.pending_slots.get(c, {}).get(slot)
                        if cur is not None and cur[0] == cl:
                            self.pending_slots[c].pop(slot, None)
                        self._rl_cancel_backoff_until_ms.pop((c, slot), None)
                if rl_hit_p:
                    self._trip_rate_limit_guard(only_coin or "cancel_cloid", ack_p_ms)

    async def _emergency_flatten_coin_live(self, coin: str, reason: str, now_ms: int) -> None:
        assert self.exec_client is not None
        meta = self.coins_meta[coin]
        await self._cancel_all_live_mm_orders(only_coin=coin)

        prev_attempt = self._last_flatten_attempt_ms.get(coin)
        if prev_attempt is not None and (now_ms - prev_attempt) < 1000:
            return

        inv = self.inventory.get(coin, CoinInventory())
        lot_step = Decimal(10) ** (-meta.sz_decimals)
        eff_szi = inv.szi + self._pending_fill_delta_szi(coin)
        abs_szi = (abs(eff_szi) // lot_step) * lot_step
        if abs_szi <= 0:
            return

        self._last_flatten_attempt_ms[coin] = now_ms
        q = await asyncio.to_thread(self._current_quote_fresh, coin, 1.0, force_refresh=True)
        is_buy = eff_szi < 0
        slip = self.plan.limits.emergency_ioc_slippage_bps / Decimal("10000")
        base = q.ask_px if is_buy else q.bid_px
        px_str = _capped_ioc_px(base, slip, is_buy=is_buy, sz_decimals=meta.sz_decimals)
        cloid = self._alloc_cloid(coin, "flatten", now_ms)
        wire = build_order_wire(
            meta.asset,
            is_buy,
            px_str,
            format_hl_sz(abs_szi, meta.sz_decimals),
            True,
            "Ioc",
            cloid=cloid,
        )

        self._exec_in_flight += 1
        self._exec_epoch += 1
        try:
            out = await self.exec_client.send_orders([wire])
        finally:
            self._exec_in_flight -= 1
            self._exec_epoch += 1

        if is_rate_limit_error(out.error) or any(
            st.status == "error" and is_rate_limit_error(st.error) for st in out.statuses
        ):
            ack_now_ms = int(time.time() * 1000)
            self._last_flatten_attempt_ms[coin] = max(
                self._last_flatten_attempt_ms.get(coin, 0), ack_now_ms + 9_500
            )
            self._trip_rate_limit_guard(coin, ack_now_ms)

        if out.ok and out.statuses:
            st = out.statuses[0]
            if st.status == "filled" and st.filled_sz > 0 and now_ms >= self._last_coin_fill_ms.get(coin, 0):
                side = "B" if is_buy else "A"
                new_inv, _ = apply_fill_to_inventory(
                    inv, side=side, px=st.avg_px, sz=st.filled_sz, ts_ms=now_ms, lot_step=lot_step
                )
                self.inventory[coin] = new_inv
                self.ledger.upsert_position(
                    coin=coin,
                    szi=new_inv.szi,
                    entry_px=new_inv.entry_px,
                    opened_ms=new_inv.opened_ms,
                    updated_ms=now_ms,
                )

        if reason in ("coin_stop_loss", "slow_bleed_stop", "vol_5m_emergency"):
            self.coin_cooldown_until_ms[coin] = now_ms + self.plan.policy.coin_cooldown_secs * 1000

        self.ledger.emit_event(
            "emergency_flatten",
            {
                "coin": coin,
                "reason": reason,
                "szi": str(inv.szi),
                "ok": out.ok,
                "raw_statuses": list(out.raw_statuses),
            },
        )
        self._log(f"[EMERGENCY FLATTEN] {coin} reason={reason} szi={inv.szi} status={out.raw_statuses}")

    def _collect_slot_actions(
        self, coin: str, plan_res: QuoteActionPlan, now_ms: int
    ) -> tuple[list[tuple[str, int]], list[DesiredQuote]]:
        cancels: list[tuple[str, int]] = []
        places: list[DesiredQuote] = []
        ambiguous_slots = {v[0] for v in self._ambiguous_cancel_reserves.get(coin, {}).values()}
        for slot in ("unwind_ro", "bid_open", "ask_open"):
            if slot in self.pending_slots.get(coin, {}) or slot in ambiguous_slots:
                # Do not place or replace while an placement/cancel outcome for this slot is unresolved.
                continue
            des = None if (self.stop_event.is_set() and slot != "unwind_ro") else plan_res.desired_slots.get(slot)
            rest = self.resting_orders[coin].get(slot)
            thr = (
                self.plan.policy.unwind_size_reprice_threshold
                if slot == "unwind_ro"
                else self.plan.policy.open_size_reprice_threshold
            )
            should_place, should_cancel = needs_order_replace(
                desired=des,
                resting=rest,
                now_ms=now_ms,
                min_refresh_ms=self.plan.policy.min_refresh_ms,
                size_reprice_threshold=thr,
                last_attempt_ms=self.last_slot_attempt_ms.get((coin, slot)),
                open_chase_refresh_ms=self.plan.policy.open_chase_refresh_ms,
                unwind_refresh_ms=(
                    0
                    if plan_res.session_phase == "wind_down"
                    else self.plan.policy.unwind_refresh_ms
                ),
            )
            if should_cancel and rest is not None:
                if now_ms < self._rl_cancel_backoff_until_ms.get((coin, slot), 0):
                    continue
                cancels.append((slot, rest.oid))
            if should_place and des is not None and slot not in self.pending_slots.get(coin, {}):
                places.append(des)
        return cancels, places

    async def _sync_coin_live(self, coin: str, plan_res: QuoteActionPlan, now_ms: int) -> None:
        assert self.exec_client is not None
        meta = self.coins_meta[coin]

        if plan_res.emergency_flatten_reason is not None:
            await self._emergency_flatten_coin_live(coin, plan_res.emergency_flatten_reason, now_ms)
            return

        cancels, places = self._collect_slot_actions(coin, plan_res, now_ms)
        if not cancels and not places:
            return

        self._exec_in_flight += 1
        self._exec_epoch += 1
        try:
            if cancels:
                c_out = await self.exec_client.cancel_orders([(meta.asset, oid) for _, oid in cancels])
                cancel_ack_ms = int(time.time() * 1000)
                cancel_rl_hit = is_rate_limit_error(c_out.error)
                lot_step = Decimal(10) ** (-meta.sz_decimals)
                for (slot, oid), st in zip(cancels, c_out.statuses):
                    if is_rate_limit_error(st.error or c_out.error):
                        cancel_rl_hit = True
                        self._rl_cancel_backoff_until_ms[(coin, slot)] = max(
                            self._rl_cancel_backoff_until_ms.get((coin, slot), 0),
                            cancel_ack_ms + 10_500,
                        )
                    cur = self.resting_orders[coin].get(slot)
                    if cur is None or cur.oid != oid:
                        continue
                    if st.ok:
                        self.resting_orders[coin].pop(slot, None)
                        self._rl_cancel_backoff_until_ms.pop((coin, slot), None)
                    elif st.error and ("already" in st.error.lower() or "never" in st.error.lower()):
                        self.resting_orders[coin].pop(slot, None)
                        self._rl_cancel_backoff_until_ms.pop((coin, slot), None)
                        if oid not in self._terminated_oids:
                            orig_sz = self._oid_meta[oid][1] if oid in self._oid_meta else cur.sz
                            seen_sz = self._seen_fill_sz_by_oid.get(oid, Decimal("0"))
                            rem_sz = orig_sz - seen_sz
                            if rem_sz >= lot_step:
                                self._ambiguous_cancel_reserves.setdefault(coin, {})[oid] = (
                                    slot,
                                    cur.is_buy,
                                    rem_sz,
                                    cur.px,
                                    cur.cloid.lower(),
                                )
                                self._reserve_epoch += 1
                if cancel_rl_hit:
                    self._trip_rate_limit_guard(coin, cancel_ack_ms)

                # Always revalidate after cancel wait: cross-coin headroom, fills, or risk may have shifted.
                now_ms = int(time.time() * 1000)
                fresh_plan = self._build_coin_plan(coin, now_ms)
                self._update_plan_freezes(coin, fresh_plan)
                if fresh_plan.emergency_flatten_reason is not None:
                    await self._emergency_flatten_coin_live(coin, fresh_plan.emergency_flatten_reason, now_ms)
                    return
                _, places = self._collect_slot_actions(coin, fresh_plan, now_ms)

            places_ready = [
                d
                for d in places
                if d.slot not in self.resting_orders[coin]
                and d.slot not in self.pending_slots[coin]
            ]
            if not places_ready:
                return

            wires: list[dict[str, Any]] = []
            cloids: list[str] = []
            for des in places_ready:
                cloid = self._alloc_cloid(coin, des.slot, now_ms)
                self._cloid_meta[cloid.lower()] = (des.is_buy, des.sz, des.px)
                self.last_slot_attempt_ms[(coin, des.slot)] = now_ms
                self.pending_slots[coin][des.slot] = (cloid, now_ms, des.px * des.sz, des.is_buy)
                wires.append(
                    build_order_wire(
                        meta.asset,
                        des.is_buy,
                        format_hl_px(des.px, meta.sz_decimals, round_up=not des.is_buy),
                        format_hl_sz(des.sz, meta.sz_decimals),
                        des.reduce_only,
                        "Alo",
                        cloid=cloid,
                    )
                )
                cloids.append(cloid)

            try:
                o_out = await self.exec_client.send_orders(wires)
            except Exception as exc:
                self._log(f"[order_send_uncertain] {coin}: {type(exc).__name__}: {exc}")
                with suppress(Exception):
                    c_out = await self.exec_client.cancel_by_cloid(
                        [(meta.asset, cl) for cl in cloids]
                    )
                    cl_rl_hit = is_rate_limit_error(c_out.error)
                    for des, cl, st in zip(places_ready, cloids, c_out.statuses):
                        if is_rate_limit_error(st.error):
                            cl_rl_hit = True
                        if st.ok:
                            cur = self.pending_slots[coin].get(des.slot)
                            if cur is not None and cur[0] == cl:
                                self.pending_slots[coin].pop(des.slot, None)
                    if cl_rl_hit:
                        self._trip_rate_limit_guard(coin, int(time.time() * 1000))
                return

            ack_now_ms = int(time.time() * 1000)
            rl_hit = is_rate_limit_error(o_out.error)
            for des, cloid, st in zip(places_ready, cloids, o_out.statuses):
                cur_p = self.pending_slots[coin].get(des.slot)
                if cur_p is not None and cur_p[0] == cloid:
                    self.pending_slots[coin].pop(des.slot, None)
                if st.oid is not None:
                    self._remember_oid(
                        st.oid,
                        coin,
                        des.slot,
                        order_meta=(des.is_buy, des.sz, des.px),
                    )
                if st.status == "resting" and st.oid is not None:
                    if st.oid not in self._terminated_oids:
                        self.resting_orders[coin][des.slot] = RestingOrder(
                            slot=des.slot,
                            oid=st.oid,
                            cloid=cloid,
                            is_buy=des.is_buy,
                            px=des.px,
                            sz=des.sz,
                            reduce_only=des.reduce_only,
                            placed_ms=ack_now_ms,
                        )
                elif st.status == "error" and st.error:
                    if is_rate_limit_error(st.error or o_out.error):
                        rl_hit = True
                        self.last_slot_attempt_ms[(coin, des.slot)] = max(
                            self.last_slot_attempt_ms.get((coin, des.slot), 0),
                            ack_now_ms + 10_500,
                        )
                    err_l = st.error.lower()
                    if "alo" not in err_l and "post only" not in err_l:
                        self._log(f"[order_err] {coin} {des.slot}: {st.error}")
            if rl_hit:
                self._trip_rate_limit_guard(coin, ack_now_ms)
        finally:
            self._exec_in_flight -= 1
            self._exec_epoch += 1

    def _check_realized_loss_caps(self, ts_ms: int, mode: str) -> bool:
        utc_day = utc_day_from_ms(ts_ms)
        daily = self.ledger.get_or_init_daily(utc_day)
        new_halt = False
        if daily.realized_pnl_usd <= -self.plan.limits.max_daily_loss_usd and not daily.halted:
            prefix = "paper_daily_loss" if mode == "paper" else "daily_realized_loss"
            self.ledger.set_halted(utc_day, f"{prefix}:{daily.realized_pnl_usd:.2f}")
            if mode != "paper":
                self._log(f"[KILL] Daily realized PnL {daily.realized_pnl_usd:.2f} breached loss cap")
            new_halt = True
        total_realized = self.ledger.get_total_realized_pnl_usd(mode)
        if total_realized <= -self.plan.limits.max_total_loss_usd and not self.ledger.is_total_halted()[0]:
            prefix = "paper_total_realized_loss" if mode == "paper" else "total_realized_loss"
            self.ledger.set_total_halted(f"{prefix}:{total_realized:.2f}")
            if mode != "paper":
                self._log(
                    f"[KILL] Cumulative realized PnL {total_realized:.2f} breached total loss cap "
                    f"-{self.plan.limits.max_total_loss_usd}"
                )
            new_halt = True
        return new_halt

    def _check_paper_daily_loss(self, ts_ms: int) -> None:
        self._check_realized_loss_caps(ts_ms, "paper")

    def _sync_coin_paper(self, coin: str, plan_res: QuoteActionPlan, bbo: BboQuote, now_ms: int) -> None:
        meta = self.coins_meta[coin]
        lot_step = Decimal(10) ** (-meta.sz_decimals)

        if plan_res.emergency_flatten_reason is not None:
            self.resting_orders[coin].clear()
            inv = self.inventory.get(coin, CoinInventory())
            abs_szi = (abs(inv.szi) // lot_step) * lot_step
            if abs_szi > 0:
                side = "B" if inv.szi < 0 else "A"
                fill_px = bbo.ask_px if side == "B" else bbo.bid_px
                new_inv, closed_pnl = apply_fill_to_inventory(
                    inv, side=side, px=fill_px, sz=abs_szi, ts_ms=now_ms, lot_step=lot_step
                )
                fee = fill_px * abs_szi * self.plan.policy.taker_fee_bps / Decimal("10000")
                self._paper_fill_seq += 1
                self.ledger.record_fill(
                    dedup_key=f"paper:{self._paper_run_id}:{coin}:{self._paper_fill_seq}",
                    ts_ms=now_ms,
                    coin=coin,
                    side=side,
                    px=fill_px,
                    sz=abs_szi,
                    reduce_only=True,
                    crossed=True,
                    closed_pnl_usd=closed_pnl,
                    fee_usd=fee,
                    oid=None,
                    cloid=None,
                    slot="flatten",
                    mode="paper",
                )
                self.inventory[coin] = new_inv
                self.ledger.upsert_position(
                    coin=coin, szi=new_inv.szi, entry_px=new_inv.entry_px, opened_ms=new_inv.opened_ms, updated_ms=now_ms
                )
                self._check_paper_daily_loss(now_ms)
            if plan_res.emergency_flatten_reason in ("coin_stop_loss", "slow_bleed_stop", "vol_5m_emergency"):
                self.coin_cooldown_until_ms[coin] = now_ms + self.plan.policy.coin_cooldown_secs * 1000
            return

        for slot in ("unwind_ro", "bid_open", "ask_open"):
            des = None if (self.stop_event.is_set() and slot != "unwind_ro") else plan_res.desired_slots.get(slot)
            rest = self.resting_orders[coin].get(slot)
            thr = (
                self.plan.policy.unwind_size_reprice_threshold
                if slot == "unwind_ro"
                else self.plan.policy.open_size_reprice_threshold
            )
            should_place, should_cancel = needs_order_replace(
                desired=des,
                resting=rest,
                now_ms=now_ms,
                min_refresh_ms=self.plan.policy.min_refresh_ms,
                size_reprice_threshold=thr,
                last_attempt_ms=self.last_slot_attempt_ms.get((coin, slot)),
                open_chase_refresh_ms=self.plan.policy.open_chase_refresh_ms,
                unwind_refresh_ms=(
                    0
                    if plan_res.session_phase == "wind_down"
                    else self.plan.policy.unwind_refresh_ms
                ),
            )
            if should_cancel:
                self.resting_orders[coin].pop(slot, None)
            if should_place and des is not None:
                self._paper_oid_seq += 1
                # At/inside BBO has known queue depth; strictly behind BBO requires trade-through (None).
                if des.is_buy:
                    q_ahead: Decimal | None = (
                        Decimal("0")
                        if des.px > bbo.bid_px
                        else (bbo.bid_sz if des.px == bbo.bid_px else None)
                    )
                else:
                    q_ahead = (
                        Decimal("0")
                        if des.px < bbo.ask_px
                        else (bbo.ask_sz if des.px == bbo.ask_px else None)
                    )
                cloid = self._alloc_cloid(coin, des.slot, now_ms)
                self.last_slot_attempt_ms[(coin, des.slot)] = now_ms
                self.resting_orders[coin][slot] = RestingOrder(
                    slot=slot,
                    oid=self._paper_oid_seq,
                    cloid=cloid,
                    is_buy=des.is_buy,
                    px=des.px,
                    sz=des.sz,
                    reduce_only=des.reduce_only,
                    placed_ms=now_ms,
                    queued_ahead_sz=q_ahead,
                    placed_exch_ms=bbo.l1_ms,
                )

    def _on_paper_trade(self, coin: str, tr: dict[str, Any], now_ms: int) -> bool:
        """Simulate conservative passive fills against live WS trades; returns True if filled."""
        if coin not in self.coins_meta or not self.resting_orders.get(coin):
            return False
        meta = self.coins_meta[coin]
        lot_step = Decimal(10) ** (-meta.sz_decimals)
        t_px = Decimal(str(tr["px"]))
        t_sz = Decimal(str(tr["sz"]))
        t_side = str(tr.get("side", ""))
        tr_time = int(tr["time"]) if tr.get("time") is not None else None
        any_filled = False

        for slot in ("unwind_ro", "bid_open", "ask_open"):
            ro = self.resting_orders[coin].get(slot)
            if ro is None or ro.sz < lot_step:
                continue
            ref_placed_ms = ro.placed_exch_ms if ro.placed_exch_ms is not None else ro.placed_ms
            if tr_time is not None and tr_time < ref_placed_ms:
                continue

            inv = self.inventory.get(coin, CoinInventory())
            if ro.reduce_only:
                if abs(inv.szi) < lot_step or (inv.szi > 0 and ro.is_buy) or (inv.szi < 0 and not ro.is_buy):
                    self.resting_orders[coin].pop(slot, None)
                    continue

            fill_sz = Decimal("0")
            if ro.is_buy:
                if t_px < ro.px:
                    fill_sz = ro.sz
                elif t_px == ro.px and t_side == "A" and ro.queued_ahead_sz is not None:
                    if ro.queued_ahead_sz >= t_sz:
                        self.resting_orders[coin][slot] = RestingOrder(
                            **{**ro.__dict__, "queued_ahead_sz": ro.queued_ahead_sz - t_sz}
                        )
                        continue
                    fill_sz = min(ro.sz, t_sz - ro.queued_ahead_sz)
            else:
                if t_px > ro.px:
                    fill_sz = ro.sz
                elif t_px == ro.px and t_side == "B" and ro.queued_ahead_sz is not None:
                    if ro.queued_ahead_sz >= t_sz:
                        self.resting_orders[coin][slot] = RestingOrder(
                            **{**ro.__dict__, "queued_ahead_sz": ro.queued_ahead_sz - t_sz}
                        )
                        continue
                    fill_sz = min(ro.sz, t_sz - ro.queued_ahead_sz)

            fill_sz = (fill_sz // lot_step) * lot_step
            if ro.reduce_only:
                fill_sz = min(fill_sz, (abs(inv.szi) // lot_step) * lot_step)
            if fill_sz < lot_step:
                continue

            any_filled = True
            side = "B" if ro.is_buy else "A"
            new_inv, closed_pnl = apply_fill_to_inventory(
                inv, side=side, px=ro.px, sz=fill_sz, ts_ms=now_ms, lot_step=lot_step
            )
            fee = ro.px * fill_sz * self.plan.policy.maker_fee_bps / Decimal("10000")
            self._paper_fill_seq += 1
            self.ledger.record_fill(
                dedup_key=f"paper:{self._paper_run_id}:{coin}:{self._paper_fill_seq}",
                ts_ms=now_ms,
                coin=coin,
                side=side,
                px=ro.px,
                sz=fill_sz,
                reduce_only=ro.reduce_only,
                crossed=False,
                closed_pnl_usd=closed_pnl,
                fee_usd=fee,
                oid=ro.oid,
                cloid=ro.cloid,
                slot=slot,
                mode="paper",
            )
            self.inventory[coin] = new_inv
            if abs(inv.szi) < lot_step <= abs(new_inv.szi):
                self._clear_unwind_attempt_if_not_rl_backed_off(coin, now_ms)
            self.ledger.upsert_position(
                coin=coin, szi=new_inv.szi, entry_px=new_inv.entry_px, opened_ms=new_inv.opened_ms, updated_ms=now_ms
            )

            rem_sz = ro.sz - fill_sz
            if rem_sz >= lot_step:
                self.resting_orders[coin][slot] = RestingOrder(
                    **{**ro.__dict__, "sz": rem_sz, "queued_ahead_sz": Decimal("0")}
                )
            else:
                self.resting_orders[coin].pop(slot, None)

            self._check_paper_daily_loss(now_ms)

        return any_filled

    async def _on_coin_update(self, coin: str) -> None:
        lock = self.coin_locks.get(coin)
        if lock is None or lock.locked():
            return
        rl_was_suppressed = False
        async with lock:
            bbo = self.quotes.get(coin)
            meta = self.coins_meta.get(coin)
            cfg = self.coins_cfg.get(coin)
            if bbo is None or meta is None or cfg is None:
                return

            now_ms = int(time.time() * 1000)
            rl_was_suppressed = self._rl_suppress_opens
            plan_res = self._build_coin_plan(coin, now_ms)
            self._update_plan_freezes(coin, plan_res)

            if self.execute_live:
                await self._sync_coin_live(coin, plan_res, now_ms)
            else:
                self._sync_coin_paper(coin, plan_res, bbo, now_ms)
        if (
            self.execute_live
            and not rl_was_suppressed
            and self._rl_suppress_opens
            and any(not ro.reduce_only for ro in self.resting_orders.get(coin, {}).values())
        ):
            self._schedule_coin_update(coin)

    def _process_live_fill(self, f: dict[str, Any]) -> list[str]:
        """Record a live HL fill (deduped) and update authoritative inventory; returns affected coins."""
        coin = str(f.get("coin", ""))
        if coin not in self.coins_meta:
            return []
        meta = self.coins_meta[coin]
        lot_step = Decimal(10) ** (-meta.sz_decimals)
        tid = f.get("tid")
        ts_ms = int(f["time"])
        dedup_key = f"{coin}:{tid}" if tid is not None else f"{coin}:{f.get('oid')}:{ts_ms}:{f.get('sz')}"
        cloid = f.get("cloid")
        oid = int(f["oid"]) if f.get("oid") is not None else None
        if isinstance(cloid, str) and cloid.lower() in self._cloid_to_slot:
            slot = self._cloid_to_slot[cloid.lower()][1]
        elif oid is not None and oid in self._oid_to_slot:
            slot = self._oid_to_slot[oid][1]
        else:
            slot = "unwind_ro" if "Close" in str(f.get("dir", "")) else "open"

        px = Decimal(str(f["px"]))
        sz = Decimal(str(f["sz"]))
        side = str(f["side"])
        crossed = bool(f.get("crossed"))
        closed_pnl = Decimal(str(f.get("closedPnl", "0")))
        fee = Decimal(str(f.get("fee", "0")))

        inserted = self.ledger.record_fill(
            dedup_key=dedup_key,
            ts_ms=ts_ms,
            coin=coin,
            side=side,
            px=px,
            sz=sz,
            reduce_only=(slot in ("unwind_ro", "flatten")),
            crossed=crossed,
            closed_pnl_usd=closed_pnl,
            fee_usd=fee,
            oid=oid,
            cloid=str(cloid) if cloid is not None else None,
            slot=slot,
            mode="live",
        )
        if not inserted:
            return []

        self._fill_epoch += 1
        if oid is not None:
            self._record_seen_fill_oid(oid, sz)
            res_coin = self._pending_fill_reserves.get(coin)
            if res_coin is not None and oid in res_coin:
                p_buy, p_rem, p_px, p_cl, p_seq = res_coin[oid]
                new_rem = p_rem - sz
                if new_rem >= lot_step:
                    res_coin[oid] = (p_buy, new_rem, p_px, p_cl, p_seq)
                else:
                    res_coin.pop(oid, None)
            amb_coin = self._ambiguous_cancel_reserves.get(coin)
            if amb_coin is not None and oid in amb_coin:
                a_slot, a_buy, a_rem, a_px, a_cl = amb_coin[oid]
                new_a_rem = a_rem - sz
                if new_a_rem >= lot_step:
                    amb_coin[oid] = (a_slot, a_buy, new_a_rem, a_px, a_cl)
                else:
                    amb_coin.pop(oid, None)

        oid_absorbed = oid is not None and oid in self._absorbed_oids
        if not (oid_absorbed and ts_ms <= self._last_coin_fill_ms.get(coin, 0)) and ts_ms >= self._last_coin_fill_ms.get(coin, 0):
            self._last_coin_fill_ms[coin] = ts_ms
            start_pos = Decimal(str(f["startPosition"]))
            prev_inv = self.inventory.get(coin, CoinInventory())
            gap = start_pos - prev_inv.szi
            if abs(gap) >= lot_step:
                self._absorb_prior_reserves(coin, gap, lot_step)
            new_inv, _ = apply_fill_to_inventory(
                prev_inv,
                side=side,
                px=px,
                sz=sz,
                ts_ms=ts_ms,
                lot_step=lot_step,
                start_pos_override=start_pos,
            )
            self.inventory[coin] = new_inv
            if abs(prev_inv.szi) < lot_step <= abs(new_inv.szi):
                self._clear_unwind_attempt_if_not_rl_backed_off(coin, int(time.time() * 1000))
            self.ledger.upsert_position(
                coin=coin,
                szi=new_inv.szi,
                entry_px=new_inv.entry_px,
                opened_ms=new_inv.opened_ms,
                updated_ms=ts_ms,
            )
        new_halt = self._check_realized_loss_caps(ts_ms, "live")
        if new_halt and self._quoting_active and not self.stop_event.is_set():
            now_day = utc_day_from_ms(int(time.time() * 1000))
            if self.ledger.get_or_init_daily(now_day).halted or self.ledger.is_total_halted()[0]:
                with suppress(RuntimeError):
                    asyncio.get_running_loop()
                    for c in self.coins_meta:
                        self._schedule_coin_update(c)
        return [coin]

    def _absorb_prior_reserves(self, coin: str, gap: Decimal, lot_step: Decimal) -> None:
        """Pop/consume older pending fill reserves already reflected in a fill's startPosition."""
        res_coin = self._pending_fill_reserves.get(coin)
        if not res_coin:
            return
        items = sorted(res_coin.items(), key=lambda kv: kv[1][4])
        deltas = [(r_oid, r_rem if r_buy else -r_rem) for r_oid, (r_buy, r_rem, _, _, _) in items]

        # 1. Exact oldest-first prefix match
        running = Decimal("0")
        for idx, (_, d) in enumerate(deltas):
            running += d
            if abs(running - gap) < lot_step:
                for r_oid, _ in deltas[: idx + 1]:
                    res_coin.pop(r_oid, None)
                    self._mark_absorbed_oid(r_oid)
                return

        # 2. Exact subset match for small reserve sets
        if len(deltas) <= 8:
            for r in range(1, len(deltas) + 1):
                for sub in combinations(deltas, r):
                    if abs(sum((d for _, d in sub), Decimal("0")) - gap) < lot_step:
                        for r_oid, _ in sub:
                            res_coin.pop(r_oid, None)
                            self._mark_absorbed_oid(r_oid)
                        return

        # 3. Greedy consumption in chronological sequence on same-sign deltas
        rem_gap = gap
        for r_oid, d in deltas:
            if abs(rem_gap) < lot_step:
                break
            if d == 0 or (d > 0) != (rem_gap > 0):
                continue
            if abs(d) <= abs(rem_gap) + lot_step / Decimal("2"):
                res_coin.pop(r_oid, None)
                self._mark_absorbed_oid(r_oid)
                rem_gap -= d
            else:
                r_buy, r_rem, r_px, r_cl, r_seq = res_coin[r_oid]
                left = r_rem - abs(rem_gap)
                if left >= lot_step:
                    res_coin[r_oid] = (r_buy, left, r_px, r_cl, r_seq)
                else:
                    res_coin.pop(r_oid, None)
                    self._mark_absorbed_oid(r_oid)
                rem_gap = Decimal("0")

    def _process_order_updates(self, updates: list[dict[str, Any]]) -> list[str]:
        dirty: set[str] = set()
        for item in updates:
            o = item.get("order") or {}
            coin = str(o.get("coin", ""))
            if coin not in self.coins_meta:
                continue
            meta = self.coins_meta[coin]
            lot_step = Decimal(10) ** (-meta.sz_decimals)
            oid = int(o["oid"])
            cloid = o.get("cloid")
            cloid_low = cloid.lower() if isinstance(cloid, str) else None
            status = str(item.get("status", ""))
            slot: str | None = None
            if oid in self._oid_to_slot:
                slot = self._oid_to_slot[oid][1]
            elif cloid_low is not None and cloid_low in self._cloid_to_slot:
                slot = self._cloid_to_slot[cloid_low][1]
            else:
                for sl, ro in self.resting_orders.get(coin, {}).items():
                    if ro.oid == oid:
                        slot = sl
                        break

            cur_ro: RestingOrder | None = None
            if slot and slot in self.resting_orders.get(coin, {}):
                cand = self.resting_orders[coin][slot]
                if cand.oid == oid:
                    cur_ro = cand

            meta_info = self._oid_meta.get(oid)
            if meta_info is None and cloid_low is not None:
                meta_info = self._cloid_meta.get(cloid_low)

            if status == "open":
                rem_sz = Decimal(str(o["sz"]))
                if cur_ro is not None and slot is not None:
                    self.resting_orders[coin][slot] = RestingOrder(**{**cur_ro.__dict__, "sz": rem_sz})
                if meta_info is not None:
                    is_buy, orig_sz, order_px = meta_info
                    seen_sz = self._seen_fill_sz_by_oid.get(oid, Decimal("0"))
                    uncredited = orig_sz - rem_sz - seen_sz
                    if uncredited >= lot_step:
                        self._set_pending_fill_reserve(coin, oid, is_buy, uncredited, order_px, cloid_low)
                        dirty.add(coin)
            else:
                self._mark_terminated_oid(oid)
                if coin in self._ambiguous_cancel_reserves and oid in self._ambiguous_cancel_reserves[coin]:
                    self._ambiguous_cancel_reserves[coin].pop(oid, None)
                    dirty.add(coin)
                if cur_ro is not None and slot is not None:
                    self.resting_orders[coin].pop(slot, None)
                    dirty.add(coin)
                if status == "filled":
                    if meta_info is None and cur_ro is not None:
                        raw_orig = Decimal(str(o["origSz"])) if o.get("origSz") is not None else cur_ro.sz
                        meta_info = (cur_ro.is_buy, raw_orig, cur_ro.px)
                    if meta_info is None and o.get("origSz") is not None and o.get("side") in ("B", "A"):
                        meta_info = (
                            o["side"] == "B",
                            Decimal(str(o["origSz"])),
                            Decimal(str(o.get("limitPx") or "0")),
                        )
                    if meta_info is not None:
                        is_buy, orig_sz, order_px = meta_info
                        seen_sz = self._seen_fill_sz_by_oid.get(oid, Decimal("0"))
                        uncredited = orig_sz - seen_sz
                        if uncredited >= lot_step:
                            self._set_pending_fill_reserve(coin, oid, is_buy, uncredited, order_px, cloid_low)
                            dirty.add(coin)
        return sorted(dirty)

    def _fetch_fills_paginated(self, since_ms: int) -> list[dict[str, Any]]:
        """Fetch and deduplicate fills from since_ms upward via REST pagination (no DB mutation)."""
        cursor = max(0, int(since_ms))
        seen: set[str] = set()
        ordered_all: list[dict[str, Any]] = []
        while True:
            batch = self.info.user_fills_by_time(self.account_address, cursor)
            if not batch:
                break
            batch_sorted = _order_fills_by_position_chain(batch)
            new_in_batch = 0
            max_t = cursor
            for f in batch_sorted:
                t = int(f["time"])
                if t > max_t:
                    max_t = t
                coin = str(f.get("coin", ""))
                tid = f.get("tid")
                key = f"{coin}:{tid}" if tid is not None else f"{coin}:{f.get('oid')}:{t}:{f.get('sz')}"
                if key not in seen:
                    seen.add(key)
                    ordered_all.append(f)
                    new_in_batch += 1
            if len(batch) < 500 or max_t <= cursor or new_in_batch == 0:
                break
            cursor = max_t
        return _order_fills_by_position_chain(ordered_all)

    async def _sync_live_fills(self, since_ms: int) -> list[dict[str, Any]]:
        """Fetch paginated REST fills off-thread, apply on event loop, and persist watermark."""
        req_ms = int(time.time() * 1000)
        ordered = await asyncio.to_thread(self._fetch_fills_paginated, since_ms)
        for f in ordered:
            self._process_live_fill(f)
        max_fill_t = max((int(f["time"]) for f in ordered), default=0)
        sync_to = max(self._last_rest_fill_sync_ms, req_ms, max_fill_t)
        self._last_rest_fill_sync_ms = sync_to
        self.ledger.set_meta_int("last_live_fill_sync_ms", sync_to)
        return ordered

    async def _enforce_equity_loss_caps(self, utc_day: str, total_eq: Decimal) -> bool:
        """Check daily and cumulative equity drawdown limits; cancel opens and schedule unwinds on breach."""
        daily = self.ledger.get_or_init_daily(utc_day)
        day_base = self.ledger.ensure_daily_start_equity(utc_day, total_eq)
        self.start_equity_usd = day_base
        eq_delta = total_eq - day_base
        daily_breached = eq_delta <= -self.plan.limits.max_daily_loss_usd and not daily.halted
        if daily_breached:
            self.ledger.set_halted(utc_day, f"equity_loss:{eq_delta:.2f}")
            self._log(f"[KILL] Equity drawdown ${eq_delta:.2f} (vs ${day_base:.2f}) triggered daily halt")

        total_base = self.ledger.ensure_total_start_equity(total_eq)
        self.total_start_equity_usd = total_base
        total_eq_delta = total_eq - total_base
        total_breached = total_eq_delta <= -self.plan.limits.max_total_loss_usd and not self.ledger.is_total_halted()[0]
        if total_breached:
            self.ledger.set_total_halted(f"total_equity_loss:{total_eq_delta:.2f}")
            self._log(
                f"[KILL] Cumulative equity drawdown ${total_eq_delta:.2f} (vs ${total_base:.2f}) triggered total halt"
            )

        if daily_breached or total_breached:
            await self._cancel_all_live_mm_orders()
            for c in list(self.coins_meta):
                if self.inventory.get(c, CoinInventory()).szi != 0:
                    self._schedule_coin_update(c)
            return True
        return False

    async def _run_periodic_reconcile(self) -> None:
        if self._reconcile_lock.locked():
            return
        async with self._reconcile_lock:
            now_ms = int(time.time() * 1000)
            utc_day = utc_day_from_ms(now_ms)
            daily = self.ledger.get_or_init_daily(utc_day)
            gross = self._portfolio_gross_usd()

            if not self.execute_live:
                pos_str = {c: str(inv.szi) for c, inv in self.inventory.items() if inv.szi != 0}
                self._log(
                    f"[paper_hb] bbo={self.md_bbo_count} trades={self.md_trade_count} gross=${gross:.1f} "
                    f"mk_vol=${daily.maker_vol_usd:.0f} fills={daily.maker_fills}+{daily.taker_fills} "
                    f"pnl=${daily.realized_pnl_usd:+.4f} pos={pos_str}"
                )
                return

            assert self.exec_client is not None
            self._last_abstr_obs = None
            self._last_unified_eq_obs = None
            try:
                epoch_before = self._exec_epoch
                fill_epoch_before = self._fill_epoch
                reserve_epoch_before = self._reserve_epoch
                pend_snapshot = {
                    c: {sl: pend[0].lower() for sl, pend in self.pending_slots.get(c, {}).items()}
                    for c in self.coins_meta
                }
                busy_before = self._exec_in_flight > 0 or any(lk.locked() for lk in self.coin_locks.values())
                abstr, total_eq, exch_positions, open_orders = await asyncio.to_thread(self.fetch_exchange_snapshot)
                self.abstraction = abstr

                if abstr != "unifiedAccount" and len(self._active_dexes()) > 1:
                    if not daily.halted:
                        self.ledger.set_halted(utc_day, f"unsupported_multi_dex_abstraction:{abstr}")
                        self._log(
                            f"[HALT] userAbstraction changed to {abstr!r} in multi-DEX mode; "
                            "halting opens while preserving reduceOnly recovery"
                        )
                    await self._cancel_all_live_mm_orders(only_ro_false=True)
                else:
                    await self._enforce_equity_loss_caps(utc_day, total_eq)

                # Fetch fills off-thread and apply SQLite/inventory mutations strictly on the event loop.
                since_ms = max(0, self._last_rest_fill_sync_ms - 5000)
                await self._sync_live_fills(since_ms)
                self._reconnect_sync_needed = False

                busy_after = (
                    self._exec_in_flight > 0
                    or self._exec_epoch != epoch_before
                    or any(lk.locked() for lk in self.coin_locks.values())
                )
                rec_tag = ""
                resync_coins: list[str] = []
                exch_flat_confirmed = False
                if not busy_before and not busy_after:
                    local_oids = {
                        ro.oid: (coin, slot)
                        for coin, slots in self.resting_orders.items()
                        for slot, ro in slots.items()
                    }
                    exch_oids: set[int] = set()
                    orphan_entries: list[tuple[int, int, str]] = []
                    foreign_coins: list[str] = []
                    for oo in open_orders:
                        coin = str(oo.get("coin", ""))
                        if coin not in self.coins_meta:
                            continue
                        oid = int(oo["oid"])
                        cloid = oo.get("cloid")
                        exch_oids.add(oid)
                        if not is_mm_cloid(cloid):
                            foreign_coins.append(coin)
                        elif oid not in local_oids:
                            orphan_entries.append(
                                (
                                    self.coins_meta[coin].asset,
                                    oid,
                                    cloid.lower() if isinstance(cloid, str) else "",
                                )
                            )

                    still_open_cloids = {cl for _, _, cl in orphan_entries if cl}
                    if foreign_coins:
                        self.ledger.set_halted(utc_day, f"foreign_open_order:{sorted(set(foreign_coins))}")
                        self._log(f"[HALT] Foreign open orders detected on {sorted(set(foreign_coins))}")
                        await self._cancel_all_live_mm_orders()
                    elif orphan_entries:
                        try:
                            c_out = await self.exec_client.cancel_orders(
                                [(asset, oid) for asset, oid, _ in orphan_entries]
                            )
                            orphan_rl_hit = is_rate_limit_error(c_out.error)
                            for (_, _, cl), st in zip(orphan_entries, c_out.statuses):
                                if is_rate_limit_error(st.error):
                                    orphan_rl_hit = True
                                if cl and (
                                    st.ok
                                    or (
                                        st.error
                                        and ("already" in st.error.lower() or "never" in st.error.lower())
                                    )
                                ):
                                    still_open_cloids.discard(cl)
                            if orphan_rl_hit:
                                self._trip_rate_limit_guard("orphan_cancel", int(time.time() * 1000))
                            self.ledger.emit_event(
                                "orphan_cancels",
                                {"count": len(orphan_entries), "statuses": list(c_out.raw_statuses)},
                            )
                        except Exception as exc:
                            self._log(f"[orphan_cancel_err] {type(exc).__name__}: {exc}")

                    # Only clear pending_slots entries that existed BEFORE the snapshot and are absent on exchange.
                    for c in self.coins_meta:
                        ps = self.pending_slots.get(c, {})
                        snap_c = pend_snapshot.get(c, {})
                        for sl, (p_cloid, _, _, _) in list(ps.items()):
                            cl_low = p_cloid.lower()
                            if snap_c.get(sl) == cl_low and cl_low not in still_open_cloids:
                                ps.pop(sl, None)

                    still_idle = (
                        self._exec_in_flight == 0
                        and self._exec_epoch == epoch_before
                        and not any(lk.locked() for lk in self.coin_locks.values())
                    )
                    if still_idle:
                        for oid, (c, sl) in local_oids.items():
                            if oid not in exch_oids:
                                cur = self.resting_orders[c].get(sl)
                                if cur is not None and cur.oid == oid:
                                    self.resting_orders[c].pop(sl, None)
                                    resync_coins.append(c)

                        # Only reconcile positions if no new fill arrived after fetch_exchange_snapshot started.
                        if self._fill_epoch == fill_epoch_before:
                            for coin, meta in self.coins_meta.items():
                                lot_step = Decimal(10) ** (-meta.sz_decimals)
                                ex_inv = exch_positions.get(coin, CoinInventory())
                                loc_inv = self.inventory.get(coin, CoinInventory())
                                size_differs = abs(ex_inv.szi - loc_inv.szi) >= lot_step
                                entry_differs = (
                                    abs(ex_inv.szi) >= lot_step
                                    and ex_inv.entry_px > 0
                                    and ex_inv.entry_px != loc_inv.entry_px
                                )
                                if size_differs or entry_differs:
                                    new_opened = (
                                        loc_inv.opened_ms
                                        if (
                                            not size_differs
                                            and loc_inv.opened_ms is not None
                                            and (loc_inv.szi > 0) == (ex_inv.szi > 0)
                                        )
                                        else ex_inv.opened_ms
                                    )
                                    synced_inv = CoinInventory(
                                        szi=ex_inv.szi,
                                        entry_px=ex_inv.entry_px,
                                        opened_ms=new_opened,
                                        unrealized_pnl=ex_inv.unrealized_pnl,
                                    )
                                    self.inventory[coin] = synced_inv
                                    if abs(loc_inv.szi) < lot_step <= abs(synced_inv.szi):
                                        self._clear_unwind_attempt_if_not_rl_backed_off(coin, int(time.time() * 1000))
                                    self.ledger.upsert_position(
                                        coin=coin,
                                        szi=synced_inv.szi,
                                        entry_px=synced_inv.entry_px,
                                        opened_ms=synced_inv.opened_ms,
                                        updated_ms=now_ms,
                                    )
                                    self.ledger.emit_event(
                                        "inventory_resync",
                                        {
                                            "coin": coin,
                                            "local_szi": str(loc_inv.szi),
                                            "exch_szi": str(ex_inv.szi),
                                            "local_entry_px": str(loc_inv.entry_px),
                                            "exch_entry_px": str(ex_inv.entry_px),
                                        },
                                    )
                                    resync_coins.append(coin)
                                if self._reserve_epoch == reserve_epoch_before:
                                    self._pending_fill_reserves.pop(coin, None)
                                    amb = self._ambiguous_cancel_reserves.get(coin)
                                    if amb:
                                        for a_oid in [k for k in amb if k not in exch_oids]:
                                            amb.pop(a_oid, None)
                                            resync_coins.append(coin)
                            tracked_open_orders = any(
                                str(oo.get("coin", "")) in self.coins_meta for oo in open_orders
                            )
                            tracked_exch_positions = any(
                                abs(exch_positions.get(c, CoinInventory()).szi) >= Decimal(10) ** (-m.sz_decimals)
                                for c, m in self.coins_meta.items()
                            )
                            exch_flat_confirmed = (
                                not tracked_open_orders
                                and not tracked_exch_positions
                                and not resync_coins
                                and self._reserve_epoch == reserve_epoch_before
                                and self._exec_epoch == epoch_before
                                and self._exec_in_flight == 0
                            )
                        else:
                            rec_tag = " pos_sync=deferred_new_fill"
                    else:
                        rec_tag = " pos_sync=skipped_exec_during_cancel"
                else:
                    rec_tag = " rec=skipped_in_flight"

                try:
                    rl = await asyncio.to_thread(self.info.user_rate_limit, self.account_address)
                    self._last_rate_limit = rl
                    floor_hr = self.plan.policy.min_rate_limit_headroom
                    resume_hr = floor_hr + max(100, floor_hr // 2)
                    if (floor_hr > 0 and rl.headroom < floor_hr) or rl.headroom <= 0:
                        if not self._rl_suppress_opens:
                            self._rl_suppress_opens = True
                            self._log(
                                f"[WARN] Low HL request headroom ({rl.headroom} < {max(1, floor_hr)}); "
                                "suppressing ro=False opens"
                            )
                            self.ledger.emit_event(
                                "rate_limit_suppress_opens",
                                {
                                    "headroom": rl.headroom,
                                    "used": rl.requests_used,
                                    "cap": rl.requests_cap,
                                },
                            )
                        for c in self.coins_meta:
                            if any(
                                not ro.reduce_only for ro in self.resting_orders.get(c, {}).values()
                            ) or any(sl != "unwind_ro" for sl in self.pending_slots.get(c, {})):
                                resync_coins.append(c)
                    elif (
                        self._rl_suppress_opens
                        and rl.headroom >= resume_hr
                        and int(time.time() * 1000) >= self._rl_reactive_until_ms
                    ):
                        self._rl_suppress_opens = False
                        self._log(
                            f"[INFO] HL request headroom recovered ({rl.headroom} >= {resume_hr}); "
                            "resuming ro=False opens"
                        )
                        self.ledger.emit_event(
                            "rate_limit_resume_opens", {"headroom": rl.headroom}
                        )
                        resync_coins.extend(self.coins_meta.keys())
                except Exception as exc:
                    self._log(f"[rl_refresh_warn] {type(exc).__name__}: {exc}")

                daily = self.ledger.get_or_init_daily(utc_day)
                total_halted_now, _ = self.ledger.is_total_halted()
                pong_cnt = self.exec_client.pong_count if self.exec_client else 0
                rl_str = str(self._last_rate_limit.headroom) if self._last_rate_limit is not None else "na"
                self._log(
                    f"[heartbeat] bbo={self.md_bbo_count} eq=${total_eq:.2f} gross=${self._portfolio_gross_usd():.1f} "
                    f"mk_vol=${daily.maker_vol_usd:.0f} pnl=${daily.realized_pnl_usd:+.4f} "
                    f"pongs={pong_cnt} rl_rem={rl_str} halted={daily.halted or total_halted_now}{rec_tag}"
                )
                for c in sorted(set(resync_coins)):
                    await self._on_coin_update(c)
                self._maybe_stop_if_halted_and_flat(utc_day, exch_flat_confirmed=exch_flat_confirmed)
            except Exception as exc:
                self._log(f"[reconcile_warn] {type(exc).__name__}: {exc}")
                obs_abstr = self._last_abstr_obs
                if obs_abstr is not None and obs_abstr != "unifiedAccount" and len(self._active_dexes()) > 1:
                    self.abstraction = obs_abstr
                    if not self.ledger.get_or_init_daily(utc_day).halted:
                        self.ledger.set_halted(utc_day, f"unsupported_multi_dex_abstraction:{obs_abstr}")
                        self._log(
                            f"[HALT] userAbstraction changed to {obs_abstr!r} before DEX timeout; "
                            "halting opens while preserving reduceOnly recovery"
                        )
                    await self._cancel_all_live_mm_orders(only_ro_false=True)
                obs = self._last_unified_eq_obs
                if obs is not None and obs[0] >= now_ms - 15_000:
                    await self._enforce_equity_loss_caps(utc_day, obs[1])

    def _is_locally_flat_for_halt(self) -> bool:
        if self._exec_in_flight > 0 or any(lk.locked() for lk in self.coin_locks.values()):
            return False
        for coin, meta in self.coins_meta.items():
            lot_step = Decimal(10) ** (-meta.sz_decimals)
            eff_szi = self.inventory.get(coin, CoinInventory()).szi + self._pending_fill_delta_szi(coin)
            if abs(eff_szi) >= lot_step:
                return False
            if (
                self.resting_orders.get(coin)
                or self.pending_slots.get(coin)
                or self._pending_fill_reserves.get(coin)
                or self._ambiguous_cancel_reserves.get(coin)
            ):
                return False
        return True

    def _maybe_stop_if_halted_and_flat(
        self, utc_day: str, *, exch_flat_confirmed: bool = False
    ) -> None:
        if not self.plan.policy.exit_on_halt_when_flat or self.stop_event.is_set():
            return
        is_halted = self.ledger.get_or_init_daily(utc_day).halted or self.ledger.is_total_halted()[0]
        if not is_halted:
            return
        if self.execute_live and not exch_flat_confirmed:
            return
        if not self._is_locally_flat_for_halt():
            return
        self._log("[KILL_EXIT] Halted and flat (0 positions, 0 open orders) — stopping process for review.")
        self.stop_event.set()

    async def _sleep_or_stop(self, secs: float) -> None:
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.stop_event.wait(), timeout=max(0.05, float(secs)))

    def _spawn_quiet_bbo_refresh(
        self,
        coin: str,
        sym: str,
        orig_local_ms: int,
        prev_bbo: tuple[Decimal, Decimal],
        stale_ms: int,
    ) -> None:
        """Refresh an idle subscribed coin's BBO via zero-quota REST l2Book without stalling _expiry_loop."""
        if sym in self._rest_bbo_refresh_inflight:
            return
        self._rest_bbo_refresh_inflight.add(sym)

        async def _worker() -> None:
            try:
                refreshed = await asyncio.to_thread(
                    self._fetch_l2_quote, sym, require_exchange_time=True
                )
                if self._reconnect_sync_needed or sym in self._md_blocked_coins:
                    return
                now_apply_ms = int(time.time() * 1000)
                max_rest_l1_age_ms = min(15_000, max(1_000, stale_ms // 2))
                if refreshed.l1_ms <= 0 or (now_apply_ms - refreshed.l1_ms) > max_rest_l1_age_ms:
                    return
                cur = self.quotes.get(sym)
                if cur is not None and (cur.local_ms != orig_local_ms or refreshed.l1_ms < cur.l1_ms):
                    return
                eff_local_ms = min(refreshed.local_ms, refreshed.l1_ms)
                refreshed = BboQuote(
                    coin=refreshed.coin,
                    l1_ms=refreshed.l1_ms,
                    local_ms=eff_local_ms,
                    bid_px=refreshed.bid_px,
                    bid_sz=refreshed.bid_sz,
                    ask_px=refreshed.ask_px,
                    ask_sz=refreshed.ask_sz,
                )
                self.quotes[sym] = refreshed
                if sym in self.io_mid_hist:
                    dq = self.io_mid_hist[sym]
                    dq.append((refreshed.local_ms, refreshed.mid_px))
                    cutoff = refreshed.local_ms - 310_000
                    while dq and dq[0][0] < cutoff:
                        dq.popleft()
                if sym in self.xyz_mid_hist:
                    xdq = self.xyz_mid_hist[sym]
                    xdq.append((refreshed.local_ms, refreshed.mid_px))
                    xcut = refreshed.local_ms - 30_000
                    while xdq and xdq[0][0] < xcut:
                        xdq.popleft()
                if (refreshed.bid_px, refreshed.ask_px) != prev_bbo:
                    self._schedule_coin_update(coin)
            except Exception:
                pass
            finally:
                self._rest_bbo_refresh_inflight.discard(sym)

        task = asyncio.create_task(_worker())
        self.in_flight_tasks.add(task)
        task.add_done_callback(self._on_task_done)

    async def _expiry_loop(self) -> None:
        stale_ms = int(self.plan.runtime.quote_stale_secs * Decimal("1000"))
        while not self.stop_event.is_set():
            await self._sleep_or_stop(1.0)
            if self.stop_event.is_set():
                break
            # Drive stale-quote, blackout, Growth Mode expiry, unwind decay, and halt exit checks without REST stalls.
            now_ms = int(time.time() * 1000)
            utc_day = utc_day_from_ms(now_ms)
            now_utc = datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
            gm_stale = (now_ms - self._last_growth_mode_ok_ms) > self._gm_max_age_ms()
            is_halted = self.ledger.get_or_init_daily(utc_day).halted or self.ledger.is_total_halted()[0]
            missing_entry = False
            for coin, meta in list(self.coins_meta.items()):
                inv_c = self.inventory.get(coin, CoinInventory())
                if abs(inv_c.szi) >= Decimal(10) ** (-meta.sz_decimals) and inv_c.entry_px <= 0:
                    missing_entry = True
                q = self.quotes.get(coin)
                if q is None:
                    continue
                phase = evaluate_session_phase(
                    now_utc, self.coins_cfg[coin], self.plan.blackout_windows, self.plan.policy.wind_down_mins
                )
                has_orders = bool(self.resting_orders.get(coin))
                inv = inv_c
                eff_szi = inv.szi + self._pending_fill_delta_szi(coin)
                has_pos = abs(eff_szi) >= Decimal(10) ** (-meta.sz_decimals)
                if (
                    (has_orders or has_pos)
                    and stale_ms >= 25_000
                    and self.md_bbo_count > 0
                    and not self._reconnect_sync_needed
                ):
                    refresh_age_ms = int(stale_ms * 0.7)
                    for sym in (coin, meta.xyz_twin):
                        if not sym or sym in self._md_blocked_coins:
                            continue
                        q_sym = self.quotes.get(sym)
                        if q_sym is None:
                            continue
                        sym_age = now_ms - q_sym.local_ms
                        if (
                            refresh_age_ms <= sym_age <= stale_ms
                            and (now_ms - self._last_rest_bbo_refresh_ms.get(sym, 0)) >= 15_000
                        ):
                            self._last_rest_bbo_refresh_ms[sym] = now_ms
                            self._spawn_quiet_bbo_refresh(
                                coin, sym, q_sym.local_ms, (q_sym.bid_px, q_sym.ask_px), stale_ms
                            )
                quote_stale = (now_ms - q.local_ms) > stale_ms
                xyz_stale = bool(meta.xyz_twin) and (
                    (q_xyz := self.quotes.get(meta.xyz_twin)) is None
                    or (now_ms - q_xyz.local_ms) > stale_ms
                )
                freeze_expired = (
                    (coin in self.vol_freeze_until_ms and now_ms >= self.vol_freeze_until_ms[coin])
                    or (coin in self.xyz_freeze_until_ms and now_ms >= self.xyz_freeze_until_ms[coin])
                )
                has_open_orders = any(
                    not ro.reduce_only for ro in self.resting_orders.get(coin, {}).values()
                )
                slow_bleed_due = (
                    has_pos
                    and inv.opened_ms is not None
                    and (now_ms - inv.opened_ms) >= self.plan.policy.max_hold_secs * 1000
                )
                unwind_step_due = (
                    has_pos
                    and inv.opened_ms is not None
                    and self.plan.policy.unwind_breakeven_hold_secs > 0
                    and (now_ms - inv.opened_ms) >= self.plan.policy.unwind_profit_hold_secs * 1000
                )
                rest_unwind = self.resting_orders.get(coin, {}).get("unwind_ro")
                decay_step_due = (
                    has_pos
                    and self.plan.policy.unwind_start_spread_ratio > 0
                    and self.plan.policy.unwind_decay_secs > 0
                    and (
                        rest_unwind is None
                        or (
                            inv.opened_ms is not None
                            and (now_ms - inv.opened_ms)
                            <= (self.plan.policy.unwind_decay_secs + 30) * 1000
                            and (now_ms - rest_unwind.placed_ms) >= 15_000
                        )
                    )
                )
                if (
                    freeze_expired
                    or (has_open_orders and self._rl_suppress_opens)
                    or (
                        has_orders
                        and (
                            quote_stale
                            or xyz_stale
                            or phase != "active"
                            or gm_stale
                            or not meta.growth_mode_enabled
                            or is_halted
                        )
                    )
                    or (
                        has_pos
                        and (
                            phase == "blackout"
                            or gm_stale
                            or not meta.growth_mode_enabled
                            or slow_bleed_due
                            or is_halted
                            or unwind_step_due
                            or decay_step_due
                        )
                    )
                ):
                    self._schedule_coin_update(coin)
            if not self.execute_live:
                self._maybe_stop_if_halted_and_flat(utc_day)
            elif (
                (
                    missing_entry
                    or (self.plan.policy.exit_on_halt_when_flat and is_halted and self._is_locally_flat_for_halt())
                )
                and (now_ms - self._last_halt_reconcile_ms) >= 3000
                and not self._reconcile_lock.locked()
            ):
                self._last_halt_reconcile_ms = now_ms
                await self._run_periodic_reconcile()

    async def _ctx_refresh_loop(self) -> None:
        while not self.stop_event.is_set():
            await self._sleep_or_stop(float(self.plan.runtime.ctx_refresh_secs))
            if self.stop_event.is_set():
                break
            with suppress(Exception):
                lost = await asyncio.to_thread(self._refresh_growth_modes)
                for c in lost:
                    await self._on_coin_update(c)

    async def _reconcile_loop(self) -> None:
        while not self.stop_event.is_set():
            await self._sleep_or_stop(float(self.plan.runtime.reconcile_interval_secs))
            if self.stop_event.is_set():
                break
            await self._run_periodic_reconcile()

    async def flatten_all(self, *, max_attempts: int = 3, retry_delay_s: float = 1.0) -> int:
        """Cancel all tracked io orders and IOC-flatten all tracked io positions within slippage cap."""
        if not self.execute_live:
            raise RuntimeError("--flatten requires --execute-live")
        attempts_limit = max(1, int(max_attempts))
        slip_cap = self.plan.limits.emergency_ioc_slippage_bps / Decimal("10000")
        slippage_schedule = (slip_cap * Decimal("0.5"), slip_cap, slip_cap)

        try:
            await self.preflight(live_mode=True, allow_positions=True, for_flatten=True)
            assert self.exec_client is not None

            _, _, exch_positions, open_orders = self.fetch_exchange_snapshot()
            initial_sizes = {c: str(inv.szi) for c, inv in sorted(exch_positions.items())}
            initial_orders = len(open_orders)

            saved_sync = self.ledger.get_meta_int("last_live_fill_sync_ms")
            stored_opened = [p.opened_ms for p in self.ledger.get_positions() if p.opened_ms is not None]
            sync_candidates: list[int] = []
            if saved_sync is not None:
                sync_candidates.append(max(0, saved_sync - 5000))
            if stored_opened:
                sync_candidates.append(max(0, min(stored_opened) - 5000))
            backfill_since = (
                min(sync_candidates) if sync_candidates else max(0, int(time.time() * 1000) - 3_600_000)
            )
            if saved_sync is None:
                self.ledger.set_meta_int("last_live_fill_sync_ms", backfill_since)
                self._last_rest_fill_sync_ms = backfill_since

            if not exch_positions and not open_orders:
                backfill_ok = True
                try:
                    await self._sync_live_fills(backfill_since)
                except Exception as exc:
                    backfill_ok = False
                    self._log(f"[flatten] backfill_warn: {type(exc).__name__}: {exc}")
                for c in self.coins_meta:
                    self.ledger.upsert_position(
                        coin=c, szi=Decimal("0"), entry_px=Decimal("0"), opened_ms=None, updated_ms=int(time.time() * 1000)
                    )
                self.ledger.emit_event(
                    "flatten_result",
                    {
                        "clean": backfill_ok,
                        "accounting_synced": backfill_ok,
                        "attempts": 0,
                        "initial_sizes": {},
                        "residual_sizes": {},
                        "residual_orders": 0,
                    },
                )
                if not backfill_ok:
                    self._log("[flatten] exchange flat, but fill history sync failed; retry --flatten")
                    return 1
                self._log("[flatten] exchange already flat (0 open orders and 0 open positions)")
                return 0

            rem_positions = dict(exch_positions)
            rem_orders = list(open_orders)
            attempts_run = 0

            for attempt in range(attempts_limit):
                if rem_orders:
                    cancels = [
                        (self.coins_meta[str(o["coin"])].asset, int(o["oid"]))
                        for o in rem_orders
                        if str(o.get("coin", "")) in self.coins_meta
                    ]
                    if cancels:
                        with suppress(Exception):
                            c_out = await self.exec_client.cancel_orders(cancels)
                            self._log(f"[flatten] attempt={attempt + 1} canceled {len(cancels)} orders: {c_out.raw_statuses}")

                slip = slippage_schedule[min(attempt, len(slippage_schedule) - 1)]
                for coin, inv in sorted(rem_positions.items()):
                    meta = self.coins_meta[coin]
                    lot_step = Decimal(10) ** (-meta.sz_decimals)
                    abs_szi = (abs(inv.szi) // lot_step) * lot_step
                    if abs_szi <= 0:
                        continue
                    try:
                        q = self._current_quote_fresh(coin, force_refresh=True)
                        is_buy = inv.szi < 0
                        base = q.ask_px if is_buy else q.bid_px
                        px_str = _capped_ioc_px(base, slip, is_buy=is_buy, sz_decimals=meta.sz_decimals)
                        wire = build_order_wire(
                            meta.asset,
                            is_buy,
                            px_str,
                            format_hl_sz(abs_szi, meta.sz_decimals),
                            True,
                            "Ioc",
                            cloid=self._alloc_cloid(coin, "flatten", int(time.time() * 1000)),
                        )
                        out = await self.exec_client.send_orders([wire])
                        self._log(
                            f"[flatten] attempt={attempt + 1} {coin} szi={inv.szi} -> {out.top_status} {out.raw_statuses}"
                        )
                    except Exception as exc:
                        self._log(f"[flatten] attempt={attempt + 1} {coin} error={type(exc).__name__}: {exc}")

                if retry_delay_s > 0:
                    await asyncio.sleep(retry_delay_s)
                _, _, rem_positions, rem_orders = self.fetch_exchange_snapshot()
                attempts_run = attempt + 1
                if not rem_positions and not rem_orders:
                    break

            backfill_ok = True
            try:
                await self._sync_live_fills(backfill_since)
            except Exception as exc:
                backfill_ok = False
                self._log(f"[flatten] backfill_warn: {type(exc).__name__}: {exc}")
            now_ms = int(time.time() * 1000)
            for coin in self.coins_meta:
                ex_inv = rem_positions.get(coin, CoinInventory())
                self.ledger.upsert_position(
                    coin=coin,
                    szi=ex_inv.szi,
                    entry_px=ex_inv.entry_px,
                    opened_ms=ex_inv.opened_ms,
                    updated_ms=now_ms,
                )

            res_sizes = {c: str(inv.szi) for c, inv in sorted(rem_positions.items())}
            clean = len(rem_positions) == 0 and len(rem_orders) == 0 and backfill_ok
            self.ledger.emit_event(
                "flatten_result",
                {
                    "clean": clean,
                    "accounting_synced": backfill_ok,
                    "attempts": attempts_run,
                    "initial_sizes": initial_sizes,
                    "initial_orders": initial_orders,
                    "residual_sizes": res_sizes,
                    "residual_orders": len(rem_orders),
                },
            )
            if not clean:
                self._log(
                    f"[flatten] WARNING residuals or incomplete sync after {attempts_run} attempt(s): "
                    f"positions={res_sizes} open_orders={len(rem_orders)} accounting_synced={backfill_ok}"
                )
                return 1
            self._log(f"[flatten] cleanly flattened all tracked io orders and positions in {attempts_run} attempt(s)")
            return 0
        finally:
            if self.exec_client is not None:
                await self.exec_client.close()

    async def _verify_shutdown_clean(self) -> bool:
        """Cancel all MM orders, verify none remain open, and backfill exit-time fills."""
        assert self.exec_client is not None
        verified = False
        for attempt in range(2):
            await self._cancel_all_live_mm_orders(honor_rl_backoff=False)
            try:
                _, _, _, open_orders = await asyncio.to_thread(self.fetch_exchange_snapshot)
            except Exception as exc:
                self._log(f"[shutdown] verify open orders failed (attempt {attempt + 1}): {type(exc).__name__}: {exc}")
                continue
            rem = [
                (self.coins_meta[str(oo["coin"])].asset, int(oo["oid"]))
                for oo in open_orders
                if str(oo.get("coin", "")) in self.coins_meta and is_mm_cloid(oo.get("cloid"))
            ]
            if not rem:
                verified = True
                break
            self._log(f"[shutdown] canceling {len(rem)} residual MM orders: {[oid for _, oid in rem]}")
            with suppress(Exception):
                await self.exec_client.cancel_orders(rem)

        try:
            await self._sync_live_fills(max(0, self._last_rest_fill_sync_ms - 5000))
        except Exception as exc:
            self._log(f"[shutdown] final fill backfill warn: {type(exc).__name__}: {exc}")

        self.ledger.emit_event("shutdown_clean", {"verified": verified})
        if not verified:
            self._log("[shutdown] ERROR could not confirm all hip3_mm open orders canceled")
        return verified

    def _schedule_coin_update(self, coin: str) -> None:
        task = asyncio.create_task(self._on_coin_update(coin))
        self.in_flight_tasks.add(task)
        task.add_done_callback(self._on_task_done)

    async def _handle_md_disconnect(self, sub_coins: list[str]) -> None:
        """Block opens immediately on MD loss, drain in-flight tasks, and cancel ro=False opens."""
        self._md_blocked_coins.update(sub_coins)
        if self.execute_live and self.exec_client is not None:
            await self._cancel_all_live_mm_orders(only_ro_false=True)
        tasks = [t for t in self.in_flight_tasks if not t.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.execute_live and self.exec_client is not None:
            has_open_ro_false = any(
                (not ro.reduce_only)
                for c in self.coins_meta
                for ro in self.resting_orders.get(c, {}).values()
            ) or any(
                slot != "unwind_ro"
                for c in self.coins_meta
                for slot in self.pending_slots.get(c, {})
            )
            if has_open_ro_false:
                await self._cancel_all_live_mm_orders(only_ro_false=True)

    async def run(self, duration_secs: int | None = None) -> int:
        eff_duration = duration_secs if duration_secs is not None else self.plan.runtime.duration_secs
        await self.preflight(live_mode=self.execute_live, allow_positions=False)
        self._quoting_active = True

        expiry_task = asyncio.create_task(self._expiry_loop())
        ctx_task = asyncio.create_task(self._ctx_refresh_loop())
        reconcile_task = asyncio.create_task(self._reconcile_loop())
        t_start = time.monotonic()

        async def _duration_watchdog() -> None:
            if eff_duration > 0:
                await asyncio.sleep(eff_duration)
                self.stop_event.set()

        watchdog_task = asyncio.create_task(_duration_watchdog())
        backoff = 1.0
        exit_code = 0

        sub_coins = sorted(set(self.coins_meta.keys()) | set(self.xyz_to_io_coins.keys()))
        self._md_blocked_coins.update(sub_coins)

        try:
            while not self.stop_event.is_set():
                try:
                    async with ws_connect(HL_WS_URL, ping_interval=20, ping_timeout=20, max_size=None) as ws_md:
                        backoff = 1.0
                        last_md_ping = time.monotonic()
                        for coin in sub_coins:
                            await ws_md.send(
                                json.dumps({"method": "subscribe", "subscription": {"type": "bbo", "coin": coin}})
                            )
                        if not self.execute_live:
                            for coin in sorted(self.coins_meta.keys()):
                                await ws_md.send(
                                    json.dumps({"method": "subscribe", "subscription": {"type": "trades", "coin": coin}})
                                )
                        else:
                            await ws_md.send(
                                json.dumps(
                                    {
                                        "method": "subscribe",
                                        "subscription": {
                                            "type": "orderUpdates",
                                            "user": self.account_address,
                                        },
                                    }
                                )
                            )
                            await ws_md.send(
                                json.dumps(
                                    {
                                        "method": "subscribe",
                                        "subscription": {
                                            "type": "userFills",
                                            "user": self.account_address,
                                            "aggregateByTime": False,
                                        },
                                    }
                                )
                            )
                            if self._reconnect_sync_needed:
                                try:
                                    await self._sync_live_fills(max(0, self._last_rest_fill_sync_ms - 5000))
                                    self._reconnect_sync_needed = False
                                except Exception as exc:
                                    self._log(
                                        f"[reconnect_fill_sync_warn] {type(exc).__name__}: {exc}; keeping opens blocked until reconcile"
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
                            ch = msg.get("channel")
                            data = msg.get("data")

                            if ch == "bbo" and isinstance(data, dict):
                                coin = str(data.get("coin", ""))
                                if coin not in self.coins_meta and coin not in self.xyz_to_io_coins:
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
                                self._md_blocked_coins.discard(coin)
                                self.md_bbo_count += 1
                                if coin in self.io_mid_hist:
                                    dq = self.io_mid_hist[coin]
                                    dq.append((local_ms, q.mid_px))
                                    cutoff = local_ms - 310_000
                                    while dq and dq[0][0] < cutoff:
                                        dq.popleft()
                                    self._schedule_coin_update(coin)
                                if coin in self.xyz_mid_hist:
                                    xdq = self.xyz_mid_hist[coin]
                                    xdq.append((local_ms, q.mid_px))
                                    xcut = local_ms - 30_000
                                    while xdq and xdq[0][0] < xcut:
                                        xdq.popleft()
                                    for io_c in self.xyz_to_io_coins.get(coin, ()):
                                        self._schedule_coin_update(io_c)

                            elif ch == "trades" and not self.execute_live and isinstance(data, list):
                                affected: set[str] = set()
                                for tr in data:
                                    if isinstance(tr, dict):
                                        self.md_trade_count += 1
                                        tc = str(tr.get("coin", ""))
                                        if self._on_paper_trade(tc, tr, local_ms):
                                            affected.add(tc)
                                for c in sorted(affected):
                                    self._schedule_coin_update(c)

                            elif ch == "userFills" and self.execute_live and isinstance(data, dict):
                                if data.get("isSnapshot"):
                                    continue
                                dirty_f: set[str] = set()
                                for f in data.get("fills", []):
                                    if isinstance(f, dict):
                                        dirty_f.update(self._process_live_fill(f))
                                for c in sorted(dirty_f):
                                    self._schedule_coin_update(c)

                            elif ch == "orderUpdates" and self.execute_live and isinstance(data, list):
                                for c in self._process_order_updates(data):
                                    self._schedule_coin_update(c)

                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self.stop_event.is_set():
                        break
                    self._log(f"[ws_md_reconnect] {type(exc).__name__}: {exc}; canceling opens & sleeping {backoff:.1f}s")
                    await self._handle_md_disconnect(sub_coins)
                    if self.execute_live:
                        self._reconnect_sync_needed = True
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2.0, 15.0)
        finally:
            self._quoting_active = False
            self.stop_event.set()
            bg_tasks = (expiry_task, ctx_task, reconcile_task, watchdog_task)
            for t in bg_tasks:
                t.cancel()
            for t in bg_tasks:
                with suppress(asyncio.CancelledError, Exception):
                    await t
            if self.in_flight_tasks:
                await asyncio.gather(*list(self.in_flight_tasks), return_exceptions=True)
            if self.execute_live and self.exec_client is not None:
                if not await self._verify_shutdown_clean():
                    exit_code = 1
            if self.exec_client is not None:
                await self.exec_client.close()
            elapsed = time.monotonic() - t_start
            utc_day = utc_day_from_ms(int(time.time() * 1000))
            daily = self.ledger.get_or_init_daily(utc_day)
            self._log(
                f"[shutdown] elapsed={elapsed:.1f}s bbo={self.md_bbo_count} "
                f"mk_vol=${daily.maker_vol_usd:.0f} fills={daily.maker_fills}+{daily.taker_fills} "
                f"daily_pnl=${daily.realized_pnl_usd:+.4f} halted={daily.halted} rc={exit_code}"
            )
        return exit_code
