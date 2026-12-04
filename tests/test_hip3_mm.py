"""Comprehensive offline unit and async simulation tests for src/hip3_mm."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import time
from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak
import pytest

from src.hip3_mm import cli
from src.hip3_mm.config import Hip3MmConfigError, load_hip3_mm_plan
from src.hip3_mm.engine import Hip3MmRuntime, apply_fill_to_inventory, discover_coins
from src.hip3_mm.ledger import Hip3MmLedger, LedgerOwnershipError
from src.hip3_mm.limits import LimitValidationError, clamp_mm_limits
from src.hip3_mm.quoting import (
    BboQuote,
    CoinInventory,
    CoinMeta,
    DesiredQuote,
    RestingOrder,
    compute_grid_open_quotes,
    compute_unwind_quote,
    evaluate_coin_quotes,
    evaluate_session_phase,
    evaluate_xyz_gate,
    needs_order_replace,
)
from src.hip3_mm.wire import (
    OrderBatchOutcome,
    CancelBatchOutcome,
    CancelItemStatus,
    LegOrderStatus,
    build_cancel_action,
    build_cancel_by_cloid_action,
    build_order_action,
    build_order_wire,
    format_hl_px,
    format_hl_sz,
    is_mm_cloid,
    make_cloid,
    mp_pack,
    sign_l1_action,
    tick_size_for_px,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_PK = "0x" + "22" * 32


def _make_anth_meta(growth_mode: bool = True) -> CoinMeta:
    return CoinMeta(
        coin="io:ANTH",
        asset=130005,
        sz_decimals=3,
        only_isolated=False,
        max_leverage=15,
        growth_mode_enabled=growth_mode,
        xyz_twin="",
    )


def _make_sndk_meta(growth_mode: bool = True) -> CoinMeta:
    return CoinMeta(
        coin="io:SNDK",
        asset=130008,
        sz_decimals=4,
        only_isolated=False,
        max_leverage=15,
        growth_mode_enabled=growth_mode,
        xyz_twin="xyz:SNDK",
    )


class _StubInfo:
    def __init__(
        self,
        *,
        abstraction: str = "unifiedAccount",
        spot_usdc: str = "500.0",
        io_av: str = "0.0",
        positions: list[dict[str, Any]] | None = None,
        open_orders: list[dict[str, Any]] | None = None,
        growth_mode: str = "enabled",
    ) -> None:
        self.abstraction = abstraction
        self.spot_usdc = spot_usdc
        self.io_av = io_av
        self.positions = list(positions or [])
        self.open_orders_list = list(open_orders or [])
        self.growth_mode = growth_mode
        self.fills: list[dict[str, Any]] = []
        self.l2_books: dict[str, tuple[str, str]] = {
            "io:ANTH": ("2078.4", "2078.6"),
            "io:SNDK": ("97.68", "97.70"),
            "io:OAI": ("1270.0", "1270.3"),
        }

    def perp_dexs(self) -> list[Any]:
        return [None, {"name": "xyz"}, {"name": "para"}, {"name": "io"}]

    def meta(self, dex: str | None = None) -> dict[str, Any]:
        if dex == "xyz":
            return {"universe": [{"name": "xyz:SNDK", "szDecimals": 4}]}
        return self.meta_and_asset_ctxs(dex)[0]

    def meta_and_asset_ctxs(self, dex: str | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        if dex == "io":
            uni = [
                {
                    "name": "io:ANTH",
                    "szDecimals": 3,
                    "maxLeverage": 15,
                    "onlyIsolated": False,
                    "growthMode": self.growth_mode,
                },
                {
                    "name": "io:SNDK",
                    "szDecimals": 4,
                    "maxLeverage": 15,
                    "onlyIsolated": False,
                    "growthMode": self.growth_mode,
                },
                {
                    "name": "io:OAI",
                    "szDecimals": 3,
                    "maxLeverage": 6,
                    "onlyIsolated": False,
                    "growthMode": self.growth_mode,
                },
            ]
            return {"universe": uni}, [{} for _ in uni]
        return {"universe": []}, []

    def user_abstraction(self, user: str) -> str:
        return self.abstraction

    def spot_clearinghouse_state(self, user: str) -> dict[str, Any]:
        return {"balances": [{"coin": "USDC", "total": self.spot_usdc}]}

    def clearinghouse_state(self, user: str, dex: str | None = None) -> dict[str, Any]:
        return {"marginSummary": {"accountValue": self.io_av}, "assetPositions": self.positions}

    def frontend_open_orders(self, user: str, dex: str | None = None) -> list[dict[str, Any]]:
        return list(self.open_orders_list)

    def active_asset_data(self, user: str, coin: str) -> dict[str, Any]:
        return {"leverage": {"type": "cross", "value": 5}}

    def user_fills_by_time(self, user: str, start_time: int) -> list[dict[str, Any]]:
        return [f for f in self.fills if int(f["time"]) >= start_time]

    def l2_book(self, coin: str) -> dict[str, Any]:
        bb, ba = self.l2_books.get(coin, ("100.0", "100.1"))
        return {"time": 1796360000000, "levels": [[{"px": bb, "sz": "10"}], [{"px": ba, "sz": "10"}]]}


class _StubExec:
    def __init__(self) -> None:
        self.pong_count = 1
        self.connected = False
        self.closed = False
        self.sent_orders: list[list[dict[str, Any]]] = []
        self.sent_cancels: list[list[tuple[int, int]]] = []
        self.leverage_updates: list[tuple[int, bool, int]] = []
        self.next_oid = 9000
        self.next_order_statuses: list[LegOrderStatus] | None = None

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.closed = True

    async def send_orders(self, wires: list[dict[str, Any]]) -> OrderBatchOutcome:
        self.sent_orders.append(wires)
        if self.next_order_statuses is not None:
            sts = tuple(self.next_order_statuses)
            self.next_order_statuses = None
            return OrderBatchOutcome(True, "ok", 5.0, sts, tuple({"custom": True} for _ in sts))
        res = []
        raw = []
        for w in wires:
            self.next_oid += 1
            if w["t"]["limit"]["tif"] == "Ioc":
                res.append(LegOrderStatus(Decimal(w["s"]), Decimal(w["p"]), self.next_oid, "filled"))
                raw.append({"filled": {"totalSz": w["s"], "avgPx": w["p"], "oid": self.next_oid}})
            else:
                res.append(LegOrderStatus(Decimal("0"), Decimal("0"), self.next_oid, "resting"))
                raw.append({"resting": {"oid": self.next_oid}})
        return OrderBatchOutcome(True, "ok", 4.0, tuple(res), tuple(raw))

    async def cancel_orders(self, cancels: list[tuple[int, int]]) -> CancelBatchOutcome:
        self.sent_cancels.append(cancels)
        sts = tuple(CancelItemStatus(True, "success") for _ in cancels)
        return CancelBatchOutcome(True, "ok", 3.0, sts, tuple("success" for _ in cancels))

    async def update_leverage(self, asset: int, *, is_cross: bool, leverage: int) -> tuple[bool, str]:
        self.leverage_updates.append((asset, is_cross, leverage))
        return True, "ok"


# ---------------------------------------------------------------------------
# 1. Wire formatting, cloid, and EIP-712 signing
# ---------------------------------------------------------------------------


def test_wire_order_cancel_and_eip712_signing() -> None:
    cloid = make_cloid("io:ANTH", "bid_open", 42, ts_ms=1796360000123)
    assert is_mm_cloid(cloid)
    assert not is_mm_cloid("0xdeadbeef" + "0" * 24)
    assert cloid != make_cloid("io:ANTH", "bid_open", 43, ts_ms=1796360000123)

    w = build_order_wire(130005, True, "2078.5", "0.2", False, "Alo", cloid=cloid)
    assert list(w.keys()) == ["a", "b", "p", "s", "r", "t", "c"]
    assert w["t"] == {"limit": {"tif": "Alo"}}

    cancel_act = build_cancel_action([(130005, 999)])
    assert cancel_act == {"type": "cancel", "cancels": [{"a": 130005, "o": 999}]}

    cbc_act = build_cancel_by_cloid_action([(130005, cloid)])
    assert cbc_act == {"type": "cancelByCloid", "cancels": [{"asset": 130005, "cloid": cloid}]}
    assert list(cbc_act["cancels"][0].keys()) == ["asset", "cloid"]

    acct = Account.from_key(TEST_PK)
    order_act = build_order_action([w])
    nonce = 1796360000999
    sig = sign_l1_action(acct, order_act, nonce)

    expected_conn = keccak(mp_pack(order_act) + nonce.to_bytes(8, "big") + b"\x00")
    typed = {
        "domain": {
            "chainId": 1337,
            "name": "Exchange",
            "verifyingContract": "0x0000000000000000000000000000000000000000",
            "version": "1",
        },
        "types": {
            "Agent": [
                {"name": "source", "type": "string"},
                {"name": "connectionId", "type": "bytes32"},
            ],
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
        },
        "primaryType": "Agent",
        "message": {"source": "a", "connectionId": expected_conn},
    }
    r = int(sig["r"], 16)
    s = int(sig["s"], 16)
    v = int(sig["v"])
    recovered = Account.recover_message(encode_typed_data(full_message=typed), vrs=(v, r, s))
    assert recovered.lower() == acct.address.lower()


def test_price_tick_and_10k_boundaries() -> None:
    assert tick_size_for_px(Decimal("2078.55"), 3) == Decimal("0.1")
    assert tick_size_for_px(Decimal("97.69"), 4) == Decimal("0.01")
    assert tick_size_for_px(Decimal("100.0"), 4) == Decimal("0.01")
    assert tick_size_for_px(Decimal("99.99"), 0) == Decimal("0.001")
    assert format_hl_px(Decimal("99.9994"), 0, round_up=True) == "100"
    assert format_hl_px(Decimal("100.014"), 0, round_up=False) == "100.01"
    assert format_hl_sz(Decimal("0.45678"), 3) == "0.456"


# ---------------------------------------------------------------------------
# 2. Hard limits clamping & strict TOML validation
# ---------------------------------------------------------------------------


def test_configs_load_and_hard_limits_enforce(tmp_path: Path) -> None:
    paper_plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-paper.toml")
    live_plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    assert paper_plan.mode == "paper"
    assert live_plan.mode == "live"
    assert live_plan.limits.require_growth_mode is True
    assert len(live_plan.fingerprint()) == 16

    clamped = clamp_mm_limits(
        max_order_notional_usd="99999",
        max_coin_notional_usd="99999",
        max_gross_notional_usd="99999",
        max_daily_loss_usd="999",
        max_coin_stop_loss_usd="999",
        target_leverage=50,
        min_start_equity_usd="1",
        min_refresh_ms=50,
        emergency_ioc_slippage_bps="500",
        min_order_notional_usd="1",
    )
    assert clamped.max_order_notional_usd == Decimal("1500")
    assert clamped.max_coin_notional_usd == Decimal("2500")
    assert clamped.max_gross_notional_usd == Decimal("4000")
    assert clamped.max_daily_loss_usd == Decimal("60")
    assert clamped.max_coin_stop_loss_usd == Decimal("25")
    assert clamped.target_leverage == 10
    assert clamped.min_start_equity_usd == Decimal("100")
    assert clamped.min_refresh_ms == 250
    assert clamped.emergency_ioc_slippage_bps == Decimal("50.0")
    assert clamped.min_order_notional_usd == Decimal("11.0")

    with pytest.raises(LimitValidationError):
        clamp_mm_limits(
            max_order_notional_usd="500",
            max_coin_notional_usd="700",
            max_gross_notional_usd="1200",
            max_daily_loss_usd="20",
            max_coin_stop_loss_usd="8",
            target_leverage=5,
            min_start_equity_usd="300",
            min_refresh_ms=400,
            emergency_ioc_slippage_bps="30",
            require_growth_mode=False,
        )

    bad_cfg = tmp_path / "bad.toml"
    txt = (REPO_ROOT / "config" / "hip3-mm-500-live.toml").read_text()
    bad_cfg.write_text(txt.replace('coin = "io:ANTH"', 'coin = "xyz:NVDA"'))
    with pytest.raises(Hip3MmConfigError):
        load_hip3_mm_plan(bad_cfg)

    bad_unknown = tmp_path / "unknown.toml"
    bad_unknown.write_text(txt + '\nextra_unknown_field = "boom"\n')
    with pytest.raises(Hip3MmConfigError):
        load_hip3_mm_plan(bad_unknown)


# ---------------------------------------------------------------------------
# 3. Coarse-grid quoting, stickiness, linear throttling, gross cap
# ---------------------------------------------------------------------------


def test_coarse_grid_anth_07_06_and_sndk_002() -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    anth_cfg = next(c for c in plan.coins if c.coin == "io:ANTH")
    sndk_cfg = next(c for c in plan.coins if c.coin == "io:SNDK")

    # ANTH at 2078.55 -> grid step 0.7 (7 ticks)
    bbo_high = BboQuote("io:ANTH", 1000, 1000, Decimal("2078.4"), Decimal("1"), Decimal("2078.7"), Decimal("1"))
    q1 = compute_grid_open_quotes(
        coin_meta=_make_anth_meta(),
        coin_cfg=anth_cfg,
        bbo=bbo_high,
        inventory=CoinInventory(),
        portfolio_gross_usd=Decimal("0"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
    )
    assert round(q1["bid_open"].px * 10) % 7 == 0
    assert round(q1["ask_open"].px * 10) % 7 == 0
    assert q1["bid_open"].px <= bbo_high.bid_px - Decimal("0.1")
    assert q1["ask_open"].px >= bbo_high.ask_px + Decimal("0.1")

    # ANTH at 1893.60 -> grid step 0.6 (6 ticks)
    bbo_low = BboQuote("io:ANTH", 1000, 1000, Decimal("1893.5"), Decimal("1"), Decimal("1893.7"), Decimal("1"))
    q2 = compute_grid_open_quotes(
        coin_meta=_make_anth_meta(),
        coin_cfg=anth_cfg,
        bbo=bbo_low,
        inventory=CoinInventory(),
        portfolio_gross_usd=Decimal("0"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
    )
    assert round(q2["bid_open"].px * 10) % 6 == 0
    assert round(q2["ask_open"].px * 10) % 6 == 0

    # SNDK at 97.69 -> grid step 0.02 (even cents)
    bbo_sndk = BboQuote("io:SNDK", 1000, 1000, Decimal("97.68"), Decimal("10"), Decimal("97.70"), Decimal("10"))
    qs = compute_grid_open_quotes(
        coin_meta=_make_sndk_meta(),
        coin_cfg=sndk_cfg,
        bbo=bbo_sndk,
        inventory=CoinInventory(),
        portfolio_gross_usd=Decimal("0"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
    )
    assert round(qs["bid_open"].px * 100) % 2 == 0
    assert round(qs["ask_open"].px * 100) % 2 == 0


def test_inventory_linear_throttling_and_gross_cap() -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    sndk_cfg = next(c for c in plan.coins if c.coin == "io:SNDK")
    bbo = BboQuote("io:SNDK", 1000, 1000, Decimal("99.99"), Decimal("10"), Decimal("100.01"), Decimal("10"))

    # Long $150 on SNDK (base=250, slope=1.0 -> bid throttles to $100)
    q_long = compute_grid_open_quotes(
        coin_meta=_make_sndk_meta(),
        coin_cfg=sndk_cfg,
        bbo=bbo,
        inventory=CoinInventory(szi=Decimal("1.5"), entry_px=Decimal("100")),
        portfolio_gross_usd=Decimal("150"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
    )
    assert Decimal("95") <= q_long["bid_open"].sz * q_long["bid_open"].px <= Decimal("105")
    assert Decimal("240") <= q_long["ask_open"].sz * q_long["ask_open"].px <= Decimal("255")

    # Portfolio gross headroom exhausted -> same-side bid suppressed
    q_capped = compute_grid_open_quotes(
        coin_meta=_make_sndk_meta(),
        coin_cfg=sndk_cfg,
        bbo=bbo,
        inventory=CoinInventory(szi=Decimal("1.5"), entry_px=Decimal("100")),
        portfolio_gross_usd=Decimal("1200"),
        max_gross_notional_usd=Decimal("1200"),
        min_order_notional_usd=plan.limits.min_order_notional_usd,
    )
    assert "bid_open" not in q_capped
    assert q_capped["ask_open"].sz * q_capped["ask_open"].px <= Decimal("155")


def test_sticky_order_replace_respects_cooldown_and_immediate_cancel() -> None:
    des = DesiredQuote("bid_open", True, Decimal("2077.6"), Decimal("0.200"), False)
    rest = RestingOrder("bid_open", 101, "0xa10c...", True, Decimal("2077.6"), Decimal("0.205"), False, 1000)

    # Minor 2.5% size drift (<15% threshold) -> keep order untouched
    assert needs_order_replace(
        desired=des, resting=rest, now_ms=2000, min_refresh_ms=400, size_reprice_threshold=Decimal("0.15")
    ) == (False, False)

    # Price changed inside min_refresh_ms -> defer
    des_moved = DesiredQuote("bid_open", True, Decimal("2076.9"), Decimal("0.200"), False)
    assert needs_order_replace(
        desired=des_moved, resting=rest, now_ms=1200, min_refresh_ms=400, size_reprice_threshold=Decimal("0.15")
    ) == (False, False)

    # Price changed after min_refresh_ms -> cancel & replace
    assert needs_order_replace(
        desired=des_moved, resting=rest, now_ms=1450, min_refresh_ms=400, size_reprice_threshold=Decimal("0.15")
    ) == (True, True)

    # Suppression (desired=None) -> cancels immediately even inside cooldown!
    assert needs_order_replace(
        desired=None, resting=rest, now_ms=1010, min_refresh_ms=400, size_reprice_threshold=Decimal("0.15")
    ) == (False, True)


# ---------------------------------------------------------------------------
# 4. 1-tick BBO-fronting ro=True & self-penny guard
# ---------------------------------------------------------------------------


def test_unwind_bbo_fronting_self_penny_guard_and_dust() -> None:
    meta = _make_sndk_meta()
    # 1-tick spread -> joins ask_px
    bbo_tight = BboQuote("io:SNDK", 1000, 1000, Decimal("97.68"), Decimal("10"), Decimal("97.69"), Decimal("10"))
    u1 = compute_unwind_quote(
        coin_meta=meta,
        bbo=bbo_tight,
        inventory=CoinInventory(szi=Decimal("0.0050")),  # sub-$1 dust
        existing_unwind=None,
        ro_true_improve_bbo=True,
    )
    assert u1 is not None
    assert u1.is_buy is False
    assert u1.px == Decimal("97.69")
    assert u1.sz == Decimal("0.005")
    assert u1.reduce_only is True

    # >=2-tick spread without own solo BBO -> improves ask by 1 tick
    bbo_wide = BboQuote("io:SNDK", 1000, 1000, Decimal("97.68"), Decimal("10"), Decimal("97.72"), Decimal("10"))
    u2 = compute_unwind_quote(
        coin_meta=meta,
        bbo=bbo_wide,
        inventory=CoinInventory(szi=Decimal("1.5")),
        existing_unwind=None,
        ro_true_improve_bbo=True,
    )
    assert u2 is not None and u2.px == Decimal("97.71")

    # Self-penny guard: when WE ARE the solo BBO at 97.71, do NOT step to 97.70!
    bbo_solo = BboQuote("io:SNDK", 1000, 1000, Decimal("97.68"), Decimal("10"), Decimal("97.71"), Decimal("1.5000"))
    existing = RestingOrder("unwind_ro", 200, "0xa10c...", False, Decimal("97.71"), Decimal("1.5"), True, 1000)
    u3 = compute_unwind_quote(
        coin_meta=meta,
        bbo=bbo_solo,
        inventory=CoinInventory(szi=Decimal("1.5")),
        existing_unwind=existing,
        ro_true_improve_bbo=True,
    )
    assert u3 is not None and u3.px == Decimal("97.71")

    # Competitor joins 97.71 -> bbo.ask_sz jumps above existing.sz*1.05 -> step ahead to 97.70!
    bbo_comp = BboQuote("io:SNDK", 1000, 1000, Decimal("97.68"), Decimal("10"), Decimal("97.71"), Decimal("6.5000"))
    u4 = compute_unwind_quote(
        coin_meta=meta,
        bbo=bbo_comp,
        inventory=CoinInventory(szi=Decimal("1.5")),
        existing_unwind=existing,
        ro_true_improve_bbo=True,
    )
    assert u4 is not None and u4.px == Decimal("97.70")


# ---------------------------------------------------------------------------
# 5. xyz gate, DST blackouts, RTH shield, volatility, stop-loss, Growth Mode
# ---------------------------------------------------------------------------


def test_xyz_gate_jump_freeze_and_one_sided_lead() -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    sndk_meta = _make_sndk_meta()
    sndk_cfg = next(c for c in plan.coins if c.coin == "io:SNDK")

    io_bbo = BboQuote("io:SNDK", 10_000, 10_000, Decimal("99.98"), Decimal("10"), Decimal("100.02"), Decimal("10"))
    xyz_up = BboQuote("xyz:SNDK", 10_000, 10_000, Decimal("100.01"), Decimal("10"), Decimal("100.03"), Decimal("10"))

    # xyz leads UP by +2.0 bps (>= 1.5 bps) -> blocks Ask open, allows Bid open AND ro=True unwind!
    plan_res = evaluate_coin_quotes(
        coin_meta=sndk_meta,
        coin_cfg=sndk_cfg,
        bbo=io_bbo,
        xyz_bbo=xyz_up,
        inventory=CoinInventory(szi=Decimal("1.0"), entry_px=Decimal("100.0")),
        existing_orders={},
        portfolio_gross_usd=Decimal("100"),
        io_mid_hist=[(9000, Decimal("100")), (10000, Decimal("100"))],
        xyz_mid_hist=[(9000, Decimal("100.02")), (10000, Decimal("100.02"))],
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=10_000,
        now_ms=10_000,
        now_utc=datetime(2026, 12, 3, 2, 0, tzinfo=timezone.utc),  # off-RTH, no blackout
        halted=False,
    )
    assert "ask_open" not in plan_res.desired_slots
    assert "bid_open" in plan_res.desired_slots
    assert "unwind_ro" in plan_res.desired_slots

    # xyz 2s jump >= 2.0 bps -> freezes BOTH opens, still keeps unwind_ro!
    bb, ba, reason, freeze_until = evaluate_xyz_gate(
        coin_meta=sndk_meta,
        io_quote=io_bbo,
        xyz_quote=xyz_up,
        xyz_mid_hist=[(8500, Decimal("99.98")), (10_000, Decimal("100.02"))],
        xyz_freeze_until_ms=None,
        now_ms=10_000,
        quote_stale_ms=10_000,
        policy=plan.policy,
    )
    assert bb is True and ba is True and reason == "xyz_jump"
    assert freeze_until == 12_000


def test_session_dst_blackout_and_rth_shield() -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    anth_cfg = next(c for c in plan.coins if c.coin == "io:ANTH")
    sndk_cfg = next(c for c in plan.coins if c.coin == "io:SNDK")

    # Winter EST (UTC-5): 09:08 ET = 14:08 UTC -> wind_down before 09:15 blackout
    t_winter_wind = datetime(2026, 12, 3, 14, 8, tzinfo=timezone.utc)
    assert evaluate_session_phase(t_winter_wind, anth_cfg, plan.blackout_windows, plan.policy.wind_down_mins) == "wind_down"

    # Winter EST: 09:30 ET = 14:30 UTC -> blackout
    t_winter_blk = datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc)
    assert evaluate_session_phase(t_winter_blk, anth_cfg, plan.blackout_windows, plan.policy.wind_down_mins) == "blackout"

    # Summer EDT (UTC-4): 09:30 ET = 13:30 UTC -> blackout!
    t_summer_blk = datetime(2026, 7, 15, 13, 30, tzinfo=timezone.utc)
    assert evaluate_session_phase(t_summer_blk, anth_cfg, plan.blackout_windows, plan.policy.wind_down_mins) == "blackout"

    # Mid-RTH (11:00 ET = 16:00 UTC in Dec): ANTH active, SNDK rth_disabled!
    t_rth = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)
    assert evaluate_session_phase(t_rth, anth_cfg, plan.blackout_windows, plan.policy.wind_down_mins) == "active"
    assert evaluate_session_phase(t_rth, sndk_cfg, plan.blackout_windows, plan.policy.wind_down_mins) == "rth_disabled"


def test_volatility_stop_loss_slow_bleed_and_growth_mode_kill() -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    meta = _make_anth_meta()
    cfg = next(c for c in plan.coins if c.coin == "io:ANTH")
    bbo = BboQuote("io:ANTH", 700_000, 700_000, Decimal("2000.0"), Decimal("1"), Decimal("2000.2"), Decimal("1"))
    t_safe = datetime(2026, 12, 3, 5, 0, tzinfo=timezone.utc)

    # 1. Slow-bleed stop: held 610s (> 600s) and uPnL = -$5.0 (<= -$4.0) -> emergency flatten
    inv_bleed = CoinInventory(szi=Decimal("0.2"), entry_px=Decimal("2025.1"), opened_ms=80_000)
    res_bleed = evaluate_coin_quotes(
        coin_meta=meta,
        coin_cfg=cfg,
        bbo=bbo,
        xyz_bbo=None,
        inventory=inv_bleed,
        existing_orders={},
        portfolio_gross_usd=Decimal("400"),
        io_mid_hist=[(699_000, Decimal("2000.1")), (700_000, Decimal("2000.1"))],
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=10_000,
        now_ms=700_000,
        now_utc=t_safe,
        halted=False,
    )
    assert res_bleed.emergency_flatten_reason == "slow_bleed_stop"
    assert res_bleed.desired_slots == {}

    # 2. Same loss at 200s (< 600s) and < $8 coin stop -> NOT flattened, keeps unwind_ro!
    inv_early = CoinInventory(szi=Decimal("0.2"), entry_px=Decimal("2025.1"), opened_ms=500_000)
    res_early = evaluate_coin_quotes(
        coin_meta=meta,
        coin_cfg=cfg,
        bbo=bbo,
        xyz_bbo=None,
        inventory=inv_early,
        existing_orders={},
        portfolio_gross_usd=Decimal("400"),
        io_mid_hist=[(699_000, Decimal("2000.1")), (700_000, Decimal("2000.1"))],
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=10_000,
        now_ms=700_000,
        now_utc=t_safe,
        halted=False,
    )
    assert res_early.emergency_flatten_reason is None
    assert "unwind_ro" in res_early.desired_slots

    # 3. 1m vol pause suppresses opens only; 5m vol emergency flattens
    res_v1 = evaluate_coin_quotes(
        coin_meta=meta,
        coin_cfg=cfg,
        bbo=bbo,
        xyz_bbo=None,
        inventory=inv_early,
        existing_orders={},
        portfolio_gross_usd=Decimal("400"),
        io_mid_hist=[(660_000, Decimal("1990.0")), (700_000, Decimal("2000.1"))],  # ~50 bps in 1m
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=10_000,
        now_ms=700_000,
        now_utc=t_safe,
        halted=False,
    )
    assert res_v1.suppress_open_reason == "vol_1m_pause"
    assert "bid_open" not in res_v1.desired_slots and "unwind_ro" in res_v1.desired_slots

    res_v5 = evaluate_coin_quotes(
        coin_meta=meta,
        coin_cfg=cfg,
        bbo=bbo,
        xyz_bbo=None,
        inventory=inv_early,
        existing_orders={},
        portfolio_gross_usd=Decimal("400"),
        io_mid_hist=[(500_000, Decimal("1970.0")), (700_000, Decimal("2000.1"))],  # ~150 bps in 5m
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=10_000,
        now_ms=700_000,
        now_utc=t_safe,
        halted=False,
    )
    assert res_v5.emergency_flatten_reason == "vol_5m_emergency"

    # 4. Mid-session Growth Mode loss: first suppresses opens, after wind_down_mins flattens
    meta_no_gm = _make_anth_meta(growth_mode=False)
    res_gm1 = evaluate_coin_quotes(
        coin_meta=meta_no_gm,
        coin_cfg=cfg,
        bbo=bbo,
        xyz_bbo=None,
        inventory=inv_early,
        existing_orders={},
        portfolio_gross_usd=Decimal("400"),
        io_mid_hist=[],
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=650_000,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=10_000,
        now_ms=700_000,
        now_utc=t_safe,
        halted=False,
    )
    assert res_gm1.suppress_open_reason == "growth_mode_disabled"
    assert "unwind_ro" in res_gm1.desired_slots

    res_gm2 = evaluate_coin_quotes(
        coin_meta=meta_no_gm,
        coin_cfg=cfg,
        bbo=bbo,
        xyz_bbo=None,
        inventory=inv_early,
        existing_orders={},
        portfolio_gross_usd=Decimal("400"),
        io_mid_hist=[],
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=50_000,  # > 10m ago
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=10_000,
        now_ms=700_000,
        now_utc=t_safe,
        halted=False,
    )
    assert res_gm2.emergency_flatten_reason == "growth_mode_lost_flatten"


# ---------------------------------------------------------------------------
# 6. Paper queue simulation & SQLite ledger lock / dedup
# ---------------------------------------------------------------------------


def test_ledger_flock_and_fill_dedup(tmp_path: Path) -> None:
    db = tmp_path / "mm.sqlite3"
    l1 = Hip3MmLedger(db, tmp_path / "logs")
    try:
        with pytest.raises(LedgerOwnershipError):
            Hip3MmLedger(db, tmp_path / "logs")

        ts = 1796360000000
        assert l1.record_fill(
            dedup_key="io:ANTH:1001",
            ts_ms=ts,
            coin="io:ANTH",
            side="B",
            px=Decimal("2000"),
            sz=Decimal("0.2"),
            reduce_only=False,
            crossed=False,
            closed_pnl_usd=Decimal("0"),
            fee_usd=Decimal("0.012"),
            oid=1,
            cloid="0xa10c...",
            slot="bid_open",
            mode="paper",
        )
        # Duplicate key is ignored without double-counting
        assert not l1.record_fill(
            dedup_key="io:ANTH:1001",
            ts_ms=ts,
            coin="io:ANTH",
            side="B",
            px=Decimal("2000"),
            sz=Decimal("0.2"),
            reduce_only=False,
            crossed=False,
            closed_pnl_usd=Decimal("0"),
            fee_usd=Decimal("0.012"),
            oid=1,
            cloid="0xa10c...",
            slot="bid_open",
            mode="paper",
        )
        daily = l1.get_or_init_daily("2026-12-03")
        # Check exact day from ts
        from src.hip3_mm.ledger import utc_day_from_ms

        d = l1.get_or_init_daily(utc_day_from_ms(ts))
        assert d.maker_fills == 1
        assert d.maker_vol_usd == Decimal("400")
        assert d.fees_usd == Decimal("0.012")
        assert d.realized_pnl_usd == Decimal("-0.012")
        assert daily is not None
    finally:
        l1.close()


def test_paper_queue_aware_fill_and_pnl(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-paper.toml")
    ledger = Hip3MmLedger(tmp_path / "paper.sqlite3", tmp_path / "logs")
    info = _StubInfo()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, execute_live=False)
    rt._init_universe()
    try:
        bbo = BboQuote("io:ANTH", 1000, 1000, Decimal("2078.4"), Decimal("0.5"), Decimal("2078.7"), Decimal("0.5"))
        rt.quotes["io:ANTH"] = bbo
        rt.resting_orders["io:ANTH"]["bid_open"] = RestingOrder(
            slot="bid_open",
            oid=1,
            cloid=make_cloid("io:ANTH", "bid_open", 1, ts_ms=1000),
            is_buy=True,
            px=Decimal("2077.6"),
            sz=Decimal("0.200"),
            reduce_only=False,
            placed_ms=1000,
            queued_ahead_sz=Decimal("0.5"),
        )
        # Trade at 2077.6 of 0.4 only consumes queue (0.5 -> 0.1), no fill yet
        assert rt._on_paper_trade("io:ANTH", {"px": "2077.6", "sz": "0.4", "side": "A"}, 1100) is False
        assert rt.resting_orders["io:ANTH"]["bid_open"].queued_ahead_sz == Decimal("0.1")

        # Next trade at 2077.6 of 0.3 clears remaining 0.1 queue -> fills 0.200!
        assert rt._on_paper_trade("io:ANTH", {"px": "2077.6", "sz": "0.3", "side": "A"}, 1200) is True
        assert rt.inventory["io:ANTH"].szi == Decimal("0.200")
        assert "bid_open" not in rt.resting_orders["io:ANTH"]
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# 7. Live preflight, reconcile races, terminated_oids, flatten, CLI guards
# ---------------------------------------------------------------------------


def test_preflight_unified_and_disabled_accounts_plus_growth_gate(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")

    async def _run() -> None:
        # 1. unifiedAccount passes cleanly
        l1 = Hip3MmLedger(tmp_path / "l1.sqlite3", tmp_path / "logs")
        rt1 = Hip3MmRuntime(
            plan=plan,
            info_client=_StubInfo(abstraction="unifiedAccount", spot_usdc="500.0"),
            ledger=l1,
            account_address="0xabc",
            exec_client=_StubExec(),
            execute_live=True,
        )
        await rt1.preflight(live_mode=True)
        assert rt1.start_equity_usd == Decimal("500.0")
        l1.close()

        # 2. disabled standard account with collateral in io_av passes cleanly
        l2 = Hip3MmLedger(tmp_path / "l2.sqlite3", tmp_path / "logs")
        rt2 = Hip3MmRuntime(
            plan=plan,
            info_client=_StubInfo(abstraction="disabled", spot_usdc="0.0", io_av="600.0"),
            ledger=l2,
            account_address="0xabc",
            exec_client=_StubExec(),
            execute_live=True,
        )
        await rt2.preflight(live_mode=True)
        assert rt2.start_equity_usd == Decimal("600.0")
        l2.close()

        # 3. Growth Mode disabled refuses startup
        l3 = Hip3MmLedger(tmp_path / "l3.sqlite3", tmp_path / "logs")
        with pytest.raises(RuntimeError, match="growthMode"):
            discover_coins(_StubInfo(growth_mode="disabled"), plan)
        l3.close()

    asyncio.run(_run())


def test_live_order_update_race_and_reconcile_orphan_cancel(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "live.sqlite3", tmp_path / "logs")
    info = _StubInfo(abstraction="disabled", io_av="600.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(
        plan=plan,
        info_client=info,
        ledger=ledger,
        account_address="0xabc",
        exec_client=exec_cli,
        execute_live=True,
    )

    async def _run() -> None:
        await rt.preflight(live_mode=True)

        now_ms = int(time.time() * 1000)
        # Simulate orderUpdates reporting oid=9001 already filled BEFORE send_orders ACK returns
        rt._mark_terminated_oid(9001)
        rt.quotes["io:ANTH"] = BboQuote("io:ANTH", now_ms, now_ms, Decimal("2078.4"), Decimal("1"), Decimal("2078.7"), Decimal("1"))
        # If oid=9001 came back in resting status, it won't resurrect as open!
        # Let's place normally first (gets oid=9001), verify skipped because terminated
        plan_res = evaluate_coin_quotes(
            coin_meta=rt.coins_meta["io:ANTH"],
            coin_cfg=rt.coins_cfg["io:ANTH"],
            bbo=rt.quotes["io:ANTH"],
            xyz_bbo=None,
            inventory=CoinInventory(),
            existing_orders={},
            portfolio_gross_usd=Decimal("0"),
            io_mid_hist=[],
            xyz_mid_hist=(),
            xyz_freeze_until_ms=None,
            coin_cooldown_until_ms=None,
            growth_mode_lost_ms=None,
            blackout_windows=plan.blackout_windows,
            limits=plan.limits,
            policy=plan.policy,
            quote_stale_ms=10_000,
            now_ms=now_ms,
            now_utc=datetime(2026, 12, 3, 5, 0, tzinfo=timezone.utc),
            halted=False,
        )
        await rt._sync_coin_live("io:ANTH", plan_res, rt.quotes["io:ANTH"], now_ms)
        # bid_open got oid=9001 (terminated -> skipped!), ask_open got oid=9002 (resting!)
        assert "bid_open" not in rt.resting_orders["io:ANTH"]
        assert "ask_open" in rt.resting_orders["io:ANTH"]
        assert rt.resting_orders["io:ANTH"]["ask_open"].oid == 9002

        # Orphan MM order on exchange (not in local resting_orders) gets canceled on reconcile
        orphan_cloid = make_cloid("io:ANTH", "bid_open", 777, ts_ms=1000)
        info.open_orders_list = [
            {"coin": "io:ANTH", "oid": 9002, "cloid": rt.resting_orders["io:ANTH"]["ask_open"].cloid},
            {"coin": "io:ANTH", "oid": 8888, "cloid": orphan_cloid},
        ]
        await rt._run_periodic_reconcile()
        assert [(130000, 8888)] in exec_cli.sent_cancels

    asyncio.run(_run())
    ledger.close()


def test_live_flatten_and_cli_security_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "flat.sqlite3", tmp_path / "logs")
    info = _StubInfo(
        abstraction="disabled",
        io_av="500.0",
        positions=[{"position": {"coin": "io:ANTH", "szi": "0.25", "entryPx": "2078.0", "unrealizedPnl": "0.1"}}],
        open_orders=[{"coin": "io:ANTH", "oid": 555, "cloid": make_cloid("io:ANTH", "bid_open", 1)}],
    )
    exec_cli = _StubExec()

    # Clear positions after IOC send inside flatten
    orig_send = exec_cli.send_orders

    async def _send_and_clear(wires: list[dict[str, Any]]) -> OrderBatchOutcome:
        out = await orig_send(wires)
        info.positions.clear()
        return out

    exec_cli.send_orders = _send_and_clear  # type: ignore[method-assign]

    rt = Hip3MmRuntime(
        plan=plan,
        info_client=info,
        ledger=ledger,
        account_address="0xabc",
        exec_client=exec_cli,
        execute_live=True,
    )
    rc = asyncio.run(rt.flatten_all(max_attempts=2, retry_delay_s=0.0))
    assert rc == 0
    assert exec_cli.sent_cancels == [[(130000, 555)]]
    assert len(exec_cli.sent_orders) == 1
    assert exec_cli.sent_orders[0][0]["r"] is True
    assert exec_cli.sent_orders[0][0]["t"] == {"limit": {"tif": "Ioc"}}
    ledger.close()

    # CLI refusal without --execute-live
    live_cfg = str(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    assert cli.main(["--config", live_cfg, "--run"]) == 2
    assert cli.main(["--config", live_cfg, "--flatten"]) == 2

    # CLI refuses to fall back to HYPERLIQUID_PK / HYPERLIQUID_ACCOUNT_ADDRESS
    monkeypatch.setenv("HYPERLIQUID_PK", TEST_PK)
    monkeypatch.setenv("HYPERLIQUID_ACCOUNT_ADDRESS", "0xdeadbeef")
    monkeypatch.delenv("HIP3_MM_PK", raising=False)
    monkeypatch.delenv("HIP3_MM_ACCOUNT_ADDRESS", raising=False)
    assert cli.main(["--config", live_cfg, "--execute-live"]) == 2
    err = capsys.readouterr().err
    assert "HIP3_MM_PK" in err
