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
from src.hip3_mm.engine import (
    Hip3MmRuntime,
    _capped_ioc_px,
    _order_fills_by_position_chain,
    apply_fill_to_inventory,
    discover_coins,
    verify_signer_controls_account,
)
from src.hip3_mm.ledger import Hip3MmLedger, LedgerOwnershipError, utc_day_from_ms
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
    CancelBatchOutcome,
    CancelItemStatus,
    LegOrderStatus,
    OrderBatchOutcome,
    UserRateLimit,
    WsMmExecClient,
    build_cancel_action,
    build_cancel_by_cloid_action,
    build_order_action,
    build_order_wire,
    format_hl_px,
    format_hl_sz,
    is_mm_cloid,
    is_rate_limit_error,
    make_cloid,
    mp_pack,
    parse_user_rate_limit,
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
        role_resp: dict[str, Any] | None = None,
    ) -> None:
        self.abstraction = abstraction
        self.spot_usdc = spot_usdc
        self.io_av = io_av
        self.positions = list(positions or [])
        self.open_orders_list = list(open_orders or [])
        self.growth_mode = growth_mode
        self.role_resp = role_resp or {"role": "user"}
        self.rl_used = 100
        self.rl_cap = 10_000
        self.rl_cum_vlm = Decimal("0")
        self.rl_exc: Exception | None = None
        self.l2_calls: list[str] = []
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

    def user_role(self, user: str) -> dict[str, Any]:
        return dict(self.role_resp)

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

    def user_rate_limit(self, user: str) -> UserRateLimit:
        if self.rl_exc is not None:
            raise self.rl_exc
        return UserRateLimit(
            cum_vlm_usd=self.rl_cum_vlm,
            requests_used=self.rl_used,
            requests_cap=self.rl_cap,
            requests_surplus=0,
        )

    def l2_book(self, coin: str) -> dict[str, Any]:
        self.l2_calls.append(coin)
        bb, ba = self.l2_books.get(coin, ("100.0", "100.1"))
        return {"time": int(time.time() * 1000), "levels": [[{"px": bb, "sz": "10"}], [{"px": ba, "sz": "10"}]]}


class _StubExec:
    def __init__(self, signer_address: str = "0xabc") -> None:
        self.signer_address = signer_address
        self.pong_count = 1
        self.connected = False
        self.closed = False
        self.sent_orders: list[list[dict[str, Any]]] = []
        self.sent_cancels: list[list[tuple[int, int]]] = []
        self.sent_cancel_cloids: list[list[tuple[int, str]]] = []
        self.leverage_updates: list[tuple[int, bool, int]] = []
        self.next_oid = 9000
        self.next_order_statuses: list[LegOrderStatus] | None = None
        self.send_orders_exc: Exception | None = None

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.closed = True

    async def send_orders(self, wires: list[dict[str, Any]]) -> OrderBatchOutcome:
        self.sent_orders.append(wires)
        if self.send_orders_exc is not None:
            exc = self.send_orders_exc
            self.send_orders_exc = None
            raise exc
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

    async def cancel_by_cloid(self, cancels: list[tuple[int, str]]) -> CancelBatchOutcome:
        self.sent_cancel_cloids.append(cancels)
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
        await rt._sync_coin_live("io:ANTH", plan_res, now_ms)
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

    # Clear positions after IOC send and open_orders after cancel inside flatten
    orig_send = exec_cli.send_orders
    orig_cancel = exec_cli.cancel_orders

    async def _send_and_clear(wires: list[dict[str, Any]]) -> OrderBatchOutcome:
        out = await orig_send(wires)
        info.positions.clear()
        return out

    async def _cancel_and_clear(cancels: list[tuple[int, int]]) -> CancelBatchOutcome:
        out = await orig_cancel(cancels)
        info.open_orders_list.clear()
        return out

    exec_cli.send_orders = _send_and_clear  # type: ignore[method-assign]
    exec_cli.cancel_orders = _cancel_and_clear  # type: ignore[method-assign]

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
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HYPERLIQUID_PK", TEST_PK)
    monkeypatch.setenv("HYPERLIQUID_ACCOUNT_ADDRESS", "0xdeadbeef")
    monkeypatch.delenv("HIP3_MM_PK", raising=False)
    monkeypatch.delenv("HIP3_MM_ACCOUNT_ADDRESS", raising=False)
    assert cli.main(["--config", live_cfg, "--execute-live"]) == 2
    err = capsys.readouterr().err
    assert "HIP3_MM_PK" in err


# ---------------------------------------------------------------------------
# 8. Codex Round 1 regression tests (P0/P1/P2 fixes)
# ---------------------------------------------------------------------------


def test_real_ws_mm_exec_client_send_and_cancel() -> None:
    class _FakeWs:
        def __init__(self) -> None:
            self.sent: list[str] = []
            self.closed = False
            self.inbox: asyncio.Queue[str] = asyncio.Queue()

        async def send(self, frame: str) -> None:
            self.sent.append(frame)
            obj = json.loads(frame)
            if obj.get("method") == "post":
                rid = obj["id"]
                act = obj["request"]["payload"]["action"]
                if act["type"] == "order":
                    resp = {"type": "order", "data": {"statuses": [{"resting": {"oid": 4242}}]}}
                else:
                    resp = {"type": "cancel", "data": {"statuses": ["success"]}}
                await self.inbox.put(
                    json.dumps(
                        {
                            "channel": "post",
                            "data": {"id": rid, "response": {"type": "action", "payload": {"status": "ok", "response": resp}}},
                        }
                    )
                )

        async def recv(self) -> str:
            return await self.inbox.get()

        async def close(self) -> None:
            self.closed = True

    async def _run() -> None:
        cli_ws = WsMmExecClient(TEST_PK, heartbeat_secs=20.0, ack_timeout_secs=2.0)
        fake = _FakeWs()
        cli_ws._ws = fake
        cli_ws._reader_task = asyncio.create_task(cli_ws._reader_loop(fake))
        try:
            wire = build_order_wire(200001, True, "2033.0", "0.2", False, "Alo", cloid=make_cloid("io:ANTH", "bid_open", 1))
            out = await cli_ws.send_orders([wire])
            assert out.ok and out.statuses[0].status == "resting" and out.statuses[0].oid == 4242

            cout = await cli_ws.cancel_orders([(200001, 4242)])
            assert cout.ok and cout.statuses[0].ok
        finally:
            await cli_ws.close()

    asyncio.run(_run())


def test_signer_ownership_and_unified_equity_no_double_count(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")

    # Agent role matching account passes; mismatched account fails
    agent_info = _StubInfo(
        abstraction="unifiedAccount",
        spot_usdc="500.0",
        io_av="250.0",  # must NOT be added on unifiedAccount!
        role_resp={"role": "agent", "data": {"user": "0xAbC"}},
    )
    verify_signer_controls_account(agent_info, "0x999", "0xabc")
    with pytest.raises(RuntimeError, match="controls"):
        verify_signer_controls_account(agent_info, "0x999", "0xdef")

    async def _run() -> None:
        l1 = Hip3MmLedger(tmp_path / "eq.sqlite3", tmp_path / "logs")
        rt = Hip3MmRuntime(
            plan=plan,
            info_client=agent_info,
            ledger=l1,
            account_address="0xabc",
            exec_client=_StubExec(signer_address="0x999"),
            execute_live=True,
        )
        await rt.preflight(live_mode=True)
        # spot_usdc=500, io_av=250 -> usable equity is strictly 500 (never 750)
        assert rt.start_equity_usd == Decimal("500.0")
        l1.close()

    asyncio.run(_run())


def test_concurrent_gross_headroom_and_pending_post_cancel_revalidation(tmp_path: Path) -> None:
    from dataclasses import replace

    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    tight_limits = replace(plan.limits, max_gross_notional_usd=Decimal("500"))
    tight_plan = replace(plan, limits=tight_limits)
    ledger = Hip3MmLedger(tmp_path / "gross.sqlite3", tmp_path / "logs")
    info = _StubInfo(abstraction="disabled", io_av="600.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(
        plan=tight_plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True
    )

    async def _run() -> None:
        await rt.preflight(live_mode=True)
        now_ms = int(time.time() * 1000)
        rt.quotes["io:ANTH"] = BboQuote("io:ANTH", now_ms, now_ms, Decimal("2000.0"), Decimal("1"), Decimal("2000.4"), Decimal("1"))
        rt.quotes["io:OAI"] = BboQuote("io:OAI", now_ms, now_ms, Decimal("1250.0"), Decimal("1"), Decimal("1250.4"), Decimal("1"))
        # ANTH quotes ~$400 on each side -> reserves $400 against other coins
        rt.resting_orders["io:ANTH"]["bid_open"] = RestingOrder(
            "bid_open", 11, make_cloid("io:ANTH", "bid_open", 1), True, Decimal("1999.2"), Decimal("0.200"), False, now_ms
        )
        rt.resting_orders["io:ANTH"]["ask_open"] = RestingOrder(
            "ask_open", 12, make_cloid("io:ANTH", "ask_open", 2), False, Decimal("2001.3"), Decimal("0.200"), False, now_ms
        )
        # OAI sees gross reserved $400 under $500 cap -> max OAI order shrunk to <= ~$100
        p_oai = rt._build_coin_plan("io:OAI", now_ms)
        assert p_oai.desired_slots["bid_open"].sz * p_oai.desired_slots["bid_open"].px <= Decimal("105")

        # Unacked send_orders failure keeps pending_slots blocked until reconcile clears it
        exec_cli.send_orders_exc = TimeoutError("ack timeout")
        # Also test cancel_by_cloid error so pending_slots remains until reconcile
        orig_cbc = exec_cli.cancel_by_cloid

        async def _cbc_err(cancels: list[tuple[int, str]]) -> CancelBatchOutcome:
            exec_cli.sent_cancel_cloids.append(cancels)
            return CancelBatchOutcome(False, "ws_error", 1.0, (CancelItemStatus(False, "error", "net"),), ("net",))

        exec_cli.cancel_by_cloid = _cbc_err  # type: ignore[method-assign]
        await rt._sync_coin_live("io:OAI", p_oai, now_ms)
        assert "bid_open" in rt.pending_slots["io:OAI"]
        # Subsequent tick skips duplicate placement while pending
        await rt._sync_coin_live("io:OAI", p_oai, now_ms + 1000)
        assert len(exec_cli.sent_orders) == 1
        exec_cli.cancel_by_cloid = orig_cbc  # type: ignore[method-assign]

        # Reconcile clears pending_slots
        info.open_orders_list = []
        await rt._run_periodic_reconcile()
        assert rt.pending_slots["io:OAI"] == {}

        # Post-cancel revalidation: if a fill arrives during cancel await, stale pre-cancel places are NOT sent!
        rt.resting_orders["io:OAI"]["bid_open"] = RestingOrder(
            "bid_open", 21, make_cloid("io:OAI", "bid_open", 5), True, Decimal("1248.6"), Decimal("0.080"), False, now_ms - 1000
        )
        p_stale = rt._build_coin_plan("io:OAI", now_ms + 2000)
        rt.resting_orders["io:OAI"]["bid_open"] = RestingOrder(
            "bid_open", 21, make_cloid("io:OAI", "bid_open", 5), True, Decimal("1245.0"), Decimal("0.080"), False, now_ms - 1000
        )

        orig_cancel = exec_cli.cancel_orders

        async def _cancel_with_fill(cancels: list[tuple[int, int]]) -> CancelBatchOutcome:
            out = await orig_cancel(cancels)
            # Simulate a sudden daily halt during cancel await without touching any coin_gen flag!
            rt.ledger.set_halted(
                rt.ledger.get_or_init_daily(time.strftime("%Y-%m-%d", time.gmtime((now_ms + 2000) / 1000))).utc_day,
                "mid_cancel_halt",
            )
            return out

        exec_cli.cancel_orders = _cancel_with_fill  # type: ignore[method-assign]
        sent_before = len(exec_cli.sent_orders)
        await rt._sync_coin_live("io:OAI", p_stale, now_ms + 2000)
        assert len(exec_cli.sent_orders) == sent_before  # did NOT place stale order after halt!

    asyncio.run(_run())
    ledger.close()


def test_reconcile_fill_epoch_and_separate_backfill_cursor(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "rec.sqlite3", tmp_path / "logs")
    info = _StubInfo(abstraction="disabled", io_av="600.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True)
        # Suppose WS fill bumped _last_coin_fill_ms, _last_rest_fill_sync_ms must NOT jump ahead of missed older fills!
        t0 = rt._session_start_ms
        ws_fill = {
            "coin": "io:ANTH", "px": "2078.0", "sz": "0.1", "side": "B",
            "time": t0 + 30_000, "startPosition": "0.0", "dir": "Open Long",
            "closedPnl": "0.0", "fee": "0.006", "tid": 9002, "oid": 1002,
        }
        missed_fill = {
            "coin": "io:ANTH", "px": "2077.0", "sz": "0.2", "side": "B",
            "time": t0 + 2_000, "startPosition": "0.0", "dir": "Open Long",
            "closedPnl": "0.0", "fee": "0.012", "tid": 9001, "oid": 1001,
        }
        rt._process_live_fill(ws_fill)
        assert rt._last_rest_fill_sync_ms == t0  # untouched by WS fill!
        info.fills = [missed_fill, ws_fill]

        # Simulate a newer WS fill arriving DURING fetch_exchange_snapshot (stale snapshot says flat)
        orig_snap = rt.fetch_exchange_snapshot

        def _snap_with_racing_fill():
            res = orig_snap()
            rt._process_live_fill({
                "coin": "io:SNDK", "px": "97.0", "sz": "1.0", "side": "B",
                "time": t0 + 35_000, "startPosition": "0.0", "dir": "Open Long",
                "closedPnl": "0.0", "fee": "0.003", "tid": 9003, "oid": 1003,
            })
            return res

        rt.fetch_exchange_snapshot = _snap_with_racing_fill  # type: ignore[method-assign]
        await rt._run_periodic_reconcile()
        # SNDK fill arrived after snapshot started -> must NOT be overwritten back to 0!
        assert rt.inventory["io:SNDK"].szi == Decimal("1.0")
        # Missed fill tid=9001 was still backfilled into SQLite!
        assert any(r["dedup_key"] == "io:ANTH:9001" for r in ledger.recent_fills(10))

    asyncio.run(_run())
    ledger.close()


def test_flatten_without_growth_mode_slippage_cap_and_residual_order_fails(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "fl2.sqlite3", tmp_path / "logs")
    # Growth Mode DISABLED on exchange, yet --flatten MUST succeed and cap slippage <= 30 bps!
    info = _StubInfo(
        abstraction="disabled",
        io_av="500.0",
        growth_mode="disabled",
        positions=[{"position": {"coin": "io:ANTH", "szi": "0.200", "entryPx": "2080.0", "unrealizedPnl": "-1.0"}}],
        open_orders=[{"coin": "io:ANTH", "oid": 777, "cloid": make_cloid("io:ANTH", "bid_open", 1)}],
    )
    info.l2_books["io:ANTH"] = ("2000.0", "2000.2")
    exec_cli = _StubExec()

    orig_send = exec_cli.send_orders
    orig_cancel = exec_cli.cancel_orders

    async def _send_clear(wires: list[dict[str, Any]]) -> OrderBatchOutcome:
        out = await orig_send(wires)
        info.positions.clear()
        info.fills.append({
            "coin": "io:ANTH", "px": wires[0]["p"], "sz": "0.2", "side": "A",
            "time": int(time.time() * 1000), "startPosition": "0.2", "dir": "Close Long",
            "closedPnl": "-17.0", "fee": "0.35", "tid": 55501, "oid": 9001, "crossed": True,
        })
        return out

    # Leave open order un-cleared on 1st test to confirm rc=1 when order remains!
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)
    exec_cli.send_orders = _send_clear  # type: ignore[method-assign]
    rc_dirty = asyncio.run(rt.flatten_all(max_attempts=1, retry_delay_s=0.0))
    assert rc_dirty == 1
    # Check IOC slippage <= 30 bps from 2000.0 -> px >= 2000*(1-0.0030) = 1994.0
    assert Decimal(exec_cli.sent_orders[0][0]["p"]) >= Decimal("1994.0")
    # Flatten fill was recorded into SQLite daily_state!
    assert len(ledger.recent_fills(10)) == 1

    # Now clear open_orders on cancel -> rc=0
    async def _cancel_clear(cancels: list[tuple[int, int]]) -> CancelBatchOutcome:
        out = await orig_cancel(cancels)
        info.open_orders_list.clear()
        return out

    exec_cli.cancel_orders = _cancel_clear  # type: ignore[method-assign]
    rc_clean = asyncio.run(rt.flatten_all(max_attempts=1, retry_delay_s=0.0))
    assert rc_clean == 0
    ledger.close()


def test_daily_equity_persistence_growth_staleness_and_shutdown_verify(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "eqday.sqlite3", tmp_path / "logs")
    # Simulate same-day restart preserving earlier baseline $520
    today = time.strftime("%Y-%m-%d", time.gmtime())
    assert ledger.ensure_daily_start_equity(today, Decimal("520.0")) == Decimal("520.0")
    assert ledger.ensure_daily_start_equity(today, Decimal("501.0")) == Decimal("520.0")
    ledger.close()

    # Growth Mode stale suppresses opens while preserving unwind_ro
    bbo = BboQuote("io:ANTH", 700_000, 700_000, Decimal("2000.0"), Decimal("1"), Decimal("2000.2"), Decimal("1"))
    res_gm_stale = evaluate_coin_quotes(
        coin_meta=_make_anth_meta(growth_mode=True),
        coin_cfg=plan.coins[0],
        bbo=bbo,
        xyz_bbo=None,
        inventory=CoinInventory(szi=Decimal("0.1"), entry_px=Decimal("2000.0")),
        existing_orders={},
        portfolio_gross_usd=Decimal("200"),
        io_mid_hist=[],
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        growth_mode_stale=True,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=10_000,
        now_ms=700_000,
        now_utc=datetime(2026, 12, 3, 5, 0, tzinfo=timezone.utc),
        halted=False,
    )
    assert res_gm_stale.suppress_open_reason == "growth_mode_unconfirmed"
    assert "bid_open" not in res_gm_stale.desired_slots and "unwind_ro" in res_gm_stale.desired_slots

    # _verify_shutdown_clean returns False when residual MM order persists
    l2 = Hip3MmLedger(tmp_path / "shut.sqlite3", tmp_path / "logs")
    info2 = _StubInfo(
        abstraction="disabled",
        io_av="500.0",
        open_orders=[{"coin": "io:ANTH", "oid": 999, "cloid": make_cloid("io:ANTH", "bid_open", 1)}],
    )
    rt2 = Hip3MmRuntime(plan=plan, info_client=info2, ledger=l2, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    rt2._init_universe()
    assert asyncio.run(rt2._verify_shutdown_clean()) is False
    l2.close()


def test_paper_fixes_and_readonly_status_isolation(tmp_path: Path, capsys: Any) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-paper.toml")
    db = tmp_path / "paper_resume.sqlite3"
    logs = tmp_path / "logs"

    # 1. Status on missing DB fails cleanly without creating any file
    missing_cfg = tmp_path / "missing.toml"
    cfg_txt = (REPO_ROOT / "config" / "hip3-mm-500-live.toml").read_text()
    missing_cfg.write_text(cfg_txt.replace("reports/hip3_mm/live_500.sqlite3", str(tmp_path / "nonexistent.sqlite3")))
    assert cli.main(["--config", str(missing_cfg), "--status"]) == 2
    assert not (tmp_path / "nonexistent.sqlite3").exists()
    capsys.readouterr()

    # 2. --mode paper overrides live config to .paper.sqlite3 (never touches live DB)
    live_plan = load_hip3_mm_plan(missing_cfg)
    ov_plan, ov_mode = cli._resolve_mode_plan(live_plan, "paper")
    assert ov_mode == "paper" and ov_plan.state_path.name == "nonexistent.paper.sqlite3"
    assert cli.main(["--config", str(REPO_ROOT / "config" / "hip3-mm-paper.toml"), "--mode", "live", "--run"]) == 2

    # 3. Behind-BBO paper order requires trade-through; pre-placement trade ignored; emergency close triggers daily halt;
    #    session restart restores inventory and dedup key does not collide.
    l1 = Hip3MmLedger(db, logs)
    rt1 = Hip3MmRuntime(plan=plan, info_client=_StubInfo(), ledger=l1, execute_live=False)
    rt1._init_universe()
    bbo = BboQuote("io:ANTH", 5000, 5000, Decimal("2078.4"), Decimal("0.5"), Decimal("2078.7"), Decimal("0.5"))
    rt1.quotes["io:ANTH"] = bbo
    # Place behind-BBO bid at 2077.6 (queued_ahead_sz = None -> trade-through only)
    rt1.resting_orders["io:ANTH"]["bid_open"] = RestingOrder(
        "bid_open", 1, make_cloid("io:ANTH", "bid_open", 1), True, Decimal("2077.6"), Decimal("0.200"), False, 5000,
        queued_ahead_sz=None, placed_exch_ms=5000,
    )
    # Pre-placement trade through price -> ignored!
    assert rt1._on_paper_trade("io:ANTH", {"px": "2077.0", "sz": "0.5", "side": "A", "time": 4900}, 5100) is False
    # Exact touch at behind-BBO price -> ignored (no optimistic touch fill)!
    assert rt1._on_paper_trade("io:ANTH", {"px": "2077.6", "sz": "5.0", "side": "A", "time": 5050}, 5100) is False
    # Post-placement trade strictly through price -> fills!
    assert rt1._on_paper_trade("io:ANTH", {"px": "2077.5", "sz": "0.1", "side": "A", "time": 5100}, 5150) is True
    assert rt1.inventory["io:ANTH"].szi == Decimal("0.200")
    l1.close()

    # Restart paper runtime on same DB -> restores 0.200 ANTH inventory AND second session fills are not deduped away!
    l2 = Hip3MmLedger(db, logs)
    rt2 = Hip3MmRuntime(plan=plan, info_client=_StubInfo(), ledger=l2, execute_live=False)
    asyncio.run(rt2.preflight(live_mode=False))
    assert rt2.inventory["io:ANTH"].szi == Decimal("0.200")
    rt2.quotes["io:ANTH"] = BboQuote("io:ANTH", 6000, 6000, Decimal("1900.0"), Decimal("1.0"), Decimal("1900.5"), Decimal("1.0"))
    # Emergency flatten realizes ~$35 loss (> $20 daily limit) -> MUST mark daily halted!
    p_emerg = rt2._build_coin_plan("io:ANTH", 6000)
    assert p_emerg.emergency_flatten_reason == "coin_stop_loss"
    rt2._sync_coin_paper("io:ANTH", p_emerg, rt2.quotes["io:ANTH"], 6000)
    from src.hip3_mm.ledger import utc_day_from_ms

    assert l2.get_or_init_daily(utc_day_from_ms(6000)).halted is True
    assert len(l2.recent_fills(10)) == 2
    l2.close()


# ---------------------------------------------------------------------------
# Round 2 regression tests (Codex findings #1-#11)
# ---------------------------------------------------------------------------


def test_round2_order_updates_fill_reserve_and_user_fills_dedup(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "r2_ou.sqlite3", tmp_path / "logs")
    info = _StubInfo(abstraction="disabled", io_av="600.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True)
        now_ms = int(time.time() * 1000)
        # Ensure active UTC hour regardless of wall clock (pick 05:00 UTC)
        active_ms = int(datetime(2026, 12, 3, 5, 0, tzinfo=timezone.utc).timestamp() * 1000)
        rt._last_growth_mode_ok_ms = active_ms
        rt.quotes["io:ANTH"] = BboQuote("io:ANTH", active_ms, active_ms, Decimal("2000.0"), Decimal("1"), Decimal("2000.2"), Decimal("1"))
        cloid_open = rt._alloc_cloid("io:ANTH", "bid_open", active_ms)
        rt._remember_oid(9101, "io:ANTH", "bid_open", order_meta=(True, Decimal("0.200"), Decimal("1995.0")))
        rt.resting_orders["io:ANTH"]["bid_open"] = RestingOrder(
            "bid_open", 9101, cloid_open, True, Decimal("1995.0"), Decimal("0.200"), False, active_ms
        )

        # orderUpdates "filled" arrives BEFORE userFills
        dirty = rt._process_order_updates([{
            "order": {"coin": "io:ANTH", "oid": 9101, "cloid": cloid_open, "sz": "0"},
            "status": "filled",
        }])
        assert dirty == ["io:ANTH"]
        assert rt._pending_fill_delta_szi("io:ANTH") == Decimal("0.200")
        assert rt._portfolio_gross_usd() == Decimal("400.02") or rt._portfolio_gross_usd() > Decimal("399")

        p1 = rt._build_coin_plan("io:ANTH", active_ms + 500)
        assert "unwind_ro" in p1.desired_slots
        assert p1.desired_slots["unwind_ro"].sz == Decimal("0.200")

        # userFills arrives -> clears reserve cleanly and moves into inventory without double-count
        rt._process_live_fill({
            "coin": "io:ANTH", "px": "1995.0", "sz": "0.200", "side": "B",
            "time": active_ms + 600, "startPosition": "0.0", "dir": "Open Long",
            "closedPnl": "0.0", "fee": "0.0", "tid": 7001, "oid": 9101, "cloid": cloid_open,
        })
        assert rt._pending_fill_delta_szi("io:ANTH") == Decimal("0")
        assert rt.inventory["io:ANTH"].szi == Decimal("0.200")

        # Now test unwind_ro filled via orderUpdates before userFills -> effective inv == 0 (no duplicate unwind or blackouts IOC)
        cloid_unw = rt._alloc_cloid("io:ANTH", "unwind_ro", active_ms + 700)
        rt._remember_oid(9102, "io:ANTH", "unwind_ro", order_meta=(False, Decimal("0.200"), Decimal("2000.1")))
        rt.resting_orders["io:ANTH"]["unwind_ro"] = RestingOrder(
            "unwind_ro", 9102, cloid_unw, False, Decimal("2000.1"), Decimal("0.200"), True, active_ms + 700
        )
        rt._process_order_updates([{
            "order": {"coin": "io:ANTH", "oid": 9102, "cloid": cloid_unw, "sz": "0"},
            "status": "filled",
        }])
        assert rt._pending_fill_delta_szi("io:ANTH") == Decimal("-0.200")
        # Even at emergency loss mid, eff_inv == 0 -> must NOT emit unwind_ro or trigger emergency IOC!
        rt.quotes["io:ANTH"] = BboQuote("io:ANTH", active_ms + 800, active_ms + 800, Decimal("1800.0"), Decimal("1"), Decimal("1800.2"), Decimal("1"))
        p2 = rt._build_coin_plan("io:ANTH", active_ms + 800)
        assert p2.emergency_flatten_reason is None
        assert "unwind_ro" not in p2.desired_slots

        # Idle reconcile with exchange already flat clears reserve safely
        info.fills.clear()
        rt._last_rest_fill_sync_ms = now_ms
        await rt._run_periodic_reconcile()
        assert rt._pending_fill_reserves.get("io:ANTH", {}) == {}
        assert rt.inventory["io:ANTH"].szi == Decimal("0")

    asyncio.run(_run())
    ledger.close()


def test_round2_cross_coin_post_cancel_revalidation_and_unwind_first_gross(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "r2_cross.sqlite3", tmp_path / "logs")
    info = _StubInfo(abstraction="disabled", io_av="600.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True)
        active_ms = int(datetime(2026, 12, 3, 5, 0, tzinfo=timezone.utc).timestamp() * 1000)
        rt._last_growth_mode_ok_ms = active_ms
        rt.quotes["io:ANTH"] = BboQuote("io:ANTH", active_ms, active_ms, Decimal("2000.0"), Decimal("1"), Decimal("2000.0"), Decimal("1"))
        rt.quotes["io:OAI"] = BboQuote("io:OAI", active_ms, active_ms, Decimal("1000.0"), Decimal("1"), Decimal("1000.0"), Decimal("1"))

        # Unwind-first gross check: io:ANTH is long $100 (0.05) and rests ask_open for $400 (0.20)
        rt.inventory["io:ANTH"] = CoinInventory(szi=Decimal("0.05"), entry_px=Decimal("2000.0"), opened_ms=active_ms)
        rt.resting_orders["io:ANTH"]["ask_open"] = RestingOrder(
            "ask_open", 50, make_cloid("io:ANTH", "ask_open", 1), False, Decimal("2000.0"), Decimal("0.20"), False, active_ms
        )
        # If unwind_ro closes $100 -> 0 FIRST, ask_open can take exposure to $400 (not $300)!
        assert rt._portfolio_gross_for_coin("io:OAI") == Decimal("400.00") or rt._portfolio_gross_for_coin("io:OAI") == Decimal("400")

        # Cross-coin headroom race during await cancel_orders on io:OAI
        rt.inventory["io:ANTH"] = CoinInventory()
        rt.resting_orders["io:ANTH"].clear()
        rt.resting_orders["io:OAI"]["bid_open"] = RestingOrder(
            "bid_open", 60, make_cloid("io:OAI", "bid_open", 1), True, Decimal("980.0"), Decimal("0.100"), False, active_ms
        )
        # Build plan with stale BBO triggering replace on io:OAI while headroom exists
        rt.quotes["io:OAI"] = BboQuote("io:OAI", active_ms, active_ms, Decimal("1020.0"), Decimal("1"), Decimal("1020.2"), Decimal("1"))
        oai_plan = rt._build_coin_plan("io:OAI", active_ms + 2000)
        assert "bid_open" in oai_plan.desired_slots

        orig_cancel = exec_cli.cancel_orders

        async def _cross_coin_fills_during_cancel(cancels: list[tuple[int, int]]) -> CancelBatchOutcome:
            out = await orig_cancel(cancels)
            # Another coin consumes max_gross_notional_usd ($1200) during cancel await; io:OAI was NOT touched directly!
            rt.pending_slots["io:ANTH"]["bid_open"] = (
                make_cloid("io:ANTH", "bid_open", 9),
                active_ms + 2000,
                Decimal("1200.0"),
                True,
            )
            return out

        exec_cli.cancel_orders = _cross_coin_fills_during_cancel  # type: ignore[method-assign]
        sent_before = len(exec_cli.sent_orders)
        # Note: make sure OAI quotes still active at wall time by mocking time or ensuring evaluate uses wall clock?
        # _sync_coin_live recomputes fresh_plan with time.time()*1000, so refresh BBO timestamp to current wall time:
        wall_ms = int(time.time() * 1000)
        rt._last_growth_mode_ok_ms = wall_ms
        rt.quotes["io:OAI"] = BboQuote("io:OAI", wall_ms, wall_ms, Decimal("1020.0"), Decimal("1"), Decimal("1020.2"), Decimal("1"))
        await rt._sync_coin_live("io:OAI", oai_plan, wall_ms)
        # Cancel ran, and unconditional revalidation saw 0 gross headroom -> must NOT send OAI bid_open!
        assert len(exec_cli.sent_cancels) == 1
        assert len(exec_cli.sent_orders) == sent_before

    asyncio.run(_run())
    ledger.close()


def test_round2_rejected_orphan_cancel_retains_pending_slots(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "r2_orph.sqlite3", tmp_path / "logs")
    cloid_p = make_cloid("io:OAI", "bid_open", 77)
    info = _StubInfo(
        abstraction="disabled",
        io_av="600.0",
        open_orders=[{"coin": "io:OAI", "oid": 7777, "cloid": cloid_p}],
    )
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True, allow_positions=True)
        rt.pending_slots["io:OAI"]["bid_open"] = (cloid_p, int(time.time() * 1000), Decimal("100"), True)

        async def _fail_cancel(cancels: list[tuple[int, int]]) -> CancelBatchOutcome:
            exec_cli.sent_cancels.append(cancels)
            sts = tuple(CancelItemStatus(False, "error", "exchange busy") for _ in cancels)
            return CancelBatchOutcome(False, "ok", 2.0, sts, tuple("exchange busy" for _ in cancels))

        orig_cancel = exec_cli.cancel_orders
        exec_cli.cancel_orders = _fail_cancel  # type: ignore[method-assign]
        await rt._run_periodic_reconcile()
        assert "bid_open" in rt.pending_slots["io:OAI"]

        # Once cancel succeeds on next reconcile, pending_slots clears cleanly
        exec_cli.cancel_orders = orig_cancel  # type: ignore[method-assign]
        await rt._run_periodic_reconcile()
        assert "bid_open" not in rt.pending_slots["io:OAI"]

    asyncio.run(_run())
    ledger.close()


def test_round2_decoupled_expiry_loop_runs_while_reconcile_blocks(tmp_path: Path) -> None:
    import threading

    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "r2_exp.sqlite3", tmp_path / "logs")
    info = _StubInfo(abstraction="disabled", io_av="600.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True)
        now_ms = int(time.time() * 1000)
        rt._last_growth_mode_ok_ms = now_ms
        # Stale BBO from 60s ago with an open resting order
        rt.quotes["io:ANTH"] = BboQuote("io:ANTH", now_ms - 60_000, now_ms - 60_000, Decimal("2000.0"), Decimal("1"), Decimal("2000.2"), Decimal("1"))
        rt.resting_orders["io:ANTH"]["bid_open"] = RestingOrder(
            "bid_open", 888, make_cloid("io:ANTH", "bid_open", 1), True, Decimal("1990.0"), Decimal("0.05"), False, now_ms - 5000
        )

        gate = threading.Event()
        entered = asyncio.Event()
        loop = asyncio.get_running_loop()

        def _blocked_snapshot():
            loop.call_soon_threadsafe(entered.set)
            gate.wait(timeout=5.0)
            return ("disabled", Decimal("600.0"), {}, [])

        rt.fetch_exchange_snapshot = _blocked_snapshot  # type: ignore[method-assign]
        rec_task = asyncio.create_task(rt._run_periodic_reconcile())
        await entered.wait()  # REST reconcile is now blocked in worker thread!

        exp_task = asyncio.create_task(rt._expiry_loop())
        try:
            deadline = time.monotonic() + 2.5
            while "bid_open" in rt.resting_orders["io:ANTH"] and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            assert "bid_open" not in rt.resting_orders["io:ANTH"]
        finally:
            rt.stop_event.set()
            gate.set()
            exp_task.cancel()
            await asyncio.gather(exp_task, rec_task, return_exceptions=True)

    asyncio.run(_run())
    ledger.close()


def test_round2_paginated_fill_sync_entry_px_and_snapshot_order(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "r2_rec.sqlite3", tmp_path / "logs")
    calls: list[str] = []

    class _OrderedInfo(_StubInfo):
        def frontend_open_orders(self, user: str, dex: str | None = None) -> list[dict[str, Any]]:
            calls.append("open_orders")
            return super().frontend_open_orders(user, dex)

        def clearinghouse_state(self, user: str, dex: str | None = None) -> dict[str, Any]:
            calls.append("clearinghouse_state")
            return super().clearinghouse_state(user, dex)

        def user_fills_by_time(self, user: str, start_time: int) -> list[dict[str, Any]]:
            matched = [f for f in self.fills if int(f["time"]) >= start_time]
            return matched[:500]

    info = _OrderedInfo(
        abstraction="disabled",
        io_av="600.0",
        positions=[{"position": {"coin": "io:ANTH", "szi": "0.100", "entryPx": "2015.5", "unrealizedPnl": "0.5"}}],
    )
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True, allow_positions=True)
        calls.clear()
        rt.fetch_exchange_snapshot()
        assert calls == ["open_orders", "clearinghouse_state"]

        # Populate 505 fills across two 500-sized pages at distinct times
        t0 = rt._session_start_ms
        rt._last_rest_fill_sync_ms = t0
        info.fills = [
            {
                "coin": "io:ANTH", "px": "2015.5", "sz": "0.001", "side": "B",
                "time": t0 + i, "startPosition": str(Decimal("0.001") * i), "dir": "Open Long",
                "closedPnl": "0.0", "fee": "0.001", "tid": 10_000 + i, "oid": 50_000 + i,
            }
            for i in range(505)
        ]
        # Matching szi (0.100) but stale entry_px (1990.0 -> 2015.5) with preserved opened_ms
        rt.inventory["io:ANTH"] = CoinInventory(szi=Decimal("0.100"), entry_px=Decimal("1990.0"), opened_ms=123456)
        await rt._run_periodic_reconcile()
        # _process_live_fill updated from paginated 505 fills, and check cursor persisted!
        assert len(ledger.recent_fills(600)) == 505
        assert ledger.get_meta_int("last_live_fill_sync_ms") is not None

        # Now run an idle reconcile with 0 new fills -> entry_px resync preserves opened_ms
        rt.inventory["io:ANTH"] = CoinInventory(szi=Decimal("0.100"), entry_px=Decimal("1990.0"), opened_ms=123456)
        await rt._run_periodic_reconcile()
        assert rt.inventory["io:ANTH"].entry_px == Decimal("2015.5")
        assert rt.inventory["io:ANTH"].opened_ms == 123456
        stored = {p.coin: p for p in ledger.get_positions()}
        assert stored["io:ANTH"].entry_px == Decimal("2015.5")
        assert stored["io:ANTH"].opened_ms == 123456

    asyncio.run(_run())
    ledger.close()


def test_round2_preflight_same_day_halt_and_persisted_cursor_flatten(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    db = tmp_path / "r2_pf.sqlite3"
    logs = tmp_path / "logs"

    # 1. Seed same-day start_equity=520; restart with 499 (-21 <= -20 limit) MUST fail preflight & mark halted
    l1 = Hip3MmLedger(db, logs)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    l1.ensure_daily_start_equity(today, Decimal("520.0"))
    l1.close()

    l2 = Hip3MmLedger(db, logs)
    rt_bad = Hip3MmRuntime(
        plan=plan,
        info_client=_StubInfo(abstraction="disabled", io_av="499.0"),
        ledger=l2,
        account_address="0xabc",
        exec_client=_StubExec(),
        execute_live=True,
    )
    with pytest.raises(RuntimeError, match="breaches max_daily_loss_usd"):
        asyncio.run(rt_bad.preflight(live_mode=True))
    assert l2.get_or_init_daily(today).halted is True

    # Subsequent restart even with equity recovered above baseline MUST STILL refuse because today is halted
    rt_halted = Hip3MmRuntime(
        plan=plan,
        info_client=_StubInfo(abstraction="disabled", io_av="530.0"),
        ledger=l2,
        account_address="0xabc",
        exec_client=_StubExec(),
        execute_live=True,
    )
    with pytest.raises(RuntimeError, match="already halted"):
        asyncio.run(rt_halted.preflight(live_mode=True))
    # But flatten (for_flatten=True) is still allowed when halted!
    asyncio.run(rt_halted.preflight(live_mode=True, allow_positions=True, for_flatten=True))
    l2.close()

    # 2. Persisted cursor survives restart so pre-_session_start_ms closing fill is backfilled even when exchange is flat
    db2 = tmp_path / "r2_cur.sqlite3"
    now_ms = int(time.time() * 1000)
    l3 = Hip3MmLedger(db2, logs)
    l3.set_meta_int("last_live_fill_sync_ms", now_ms - 60_000)
    l3.close()

    l4 = Hip3MmLedger(db2, logs)
    info4 = _StubInfo(abstraction="disabled", io_av="550.0")
    info4.fills = [{
        "coin": "io:ANTH", "px": "2050.0", "sz": "0.1", "side": "A",
        "time": now_ms - 30_000, "startPosition": "0.1", "dir": "Close Long",
        "closedPnl": "5.0", "fee": "0.0", "tid": 8801, "oid": 9901, "crossed": False,
    }]
    rt4 = Hip3MmRuntime(plan=plan, info_client=info4, ledger=l4, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    assert rt4._last_rest_fill_sync_ms == now_ms - 60_000
    assert asyncio.run(rt4.flatten_all(retry_delay_s=0.0)) == 0
    assert any(r["dedup_key"] == "io:ANTH:8801" for r in l4.recent_fills(10))
    assert (l4.get_meta_int("last_live_fill_sync_ms") or 0) >= now_ms

    # Shutdown verify also backfills exit-time fills
    exit_fill_t = (l4.get_meta_int("last_live_fill_sync_ms") or now_ms) + 1
    info4.fills.append({
        "coin": "io:ANTH", "px": "2051.0", "sz": "0.05", "side": "B",
        "time": exit_fill_t, "startPosition": "0.0", "dir": "Open Long",
        "closedPnl": "0.0", "fee": "0.0", "tid": 8802, "oid": 9902, "crossed": False,
    })
    assert asyncio.run(rt4._verify_shutdown_clean()) is True
    assert any(r["dedup_key"] == "io:ANTH:8802" for r in l4.recent_fills(10))
    l4.close()


def test_round2_ioc_slippage_inward_rounding(tmp_path: Path) -> None:
    slip = Decimal("0.0030")
    # Sell at 97.68 * (1 - 0.003) = 97.38696 MUST round UP so slippage <= 30 bps
    assert _capped_ioc_px(Decimal("97.68"), slip, is_buy=False, sz_decimals=4) == "97.39"
    assert _capped_ioc_px(Decimal("97.68"), slip, is_buy=False, sz_decimals=2) == "97.387"
    # Buy at 97.68 * (1 + 0.003) = 97.97304 MUST round DOWN so slippage <= 30 bps
    assert _capped_ioc_px(Decimal("97.68"), slip, is_buy=True, sz_decimals=4) == "97.97"
    assert _capped_ioc_px(Decimal("97.68"), slip, is_buy=True, sz_decimals=2) == "97.973"

    # Integration check via emergency flatten on io:SNDK (sz_decimals=4)
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "r2_ioc.sqlite3", tmp_path / "logs")
    info = _StubInfo(abstraction="disabled", io_av="600.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True)
        rt.inventory["io:SNDK"] = CoinInventory(szi=Decimal("1.0"), entry_px=Decimal("125.0"), opened_ms=1000)
        await rt._emergency_flatten_coin_live("io:SNDK", "coin_stop_loss", int(time.time() * 1000))
        assert exec_cli.sent_orders[0][0]["p"] == "97.39"

    asyncio.run(_run())
    ledger.close()


# ---------------------------------------------------------------------------
# Round 3 regression tests (Codex Round 3 P1 findings #1-#7)
# ---------------------------------------------------------------------------


def test_round3_ambiguous_cancel_reserves_and_suppresses_until_confirmed(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "r3_amb.sqlite3", tmp_path / "logs")
    info = _StubInfo(abstraction="disabled", io_av="600.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True)
        now_ms = int(time.time() * 1000)
        rt._last_growth_mode_ok_ms = now_ms
        rt.quotes["io:ANTH"] = BboQuote("io:ANTH", now_ms, now_ms, Decimal("2000.0"), Decimal("1"), Decimal("2000.2"), Decimal("1"))
        rt.quotes["io:OAI"] = BboQuote("io:OAI", now_ms, now_ms, Decimal("1000.0"), Decimal("1"), Decimal("1000.2"), Decimal("1"))

        cloid_old = rt._alloc_cloid("io:ANTH", "bid_open", now_ms)
        rt._remember_oid(9301, "io:ANTH", "bid_open", order_meta=(True, Decimal("0.200"), Decimal("1995.0")))
        rt.resting_orders["io:ANTH"]["bid_open"] = RestingOrder(
            "bid_open", 9301, cloid_old, True, Decimal("1995.0"), Decimal("0.200"), False, now_ms - 5000
        )

        # Simulate stale resting order price needing replace, while cancel returns HL ambiguous error!
        plan_old = rt._build_coin_plan("io:ANTH", now_ms)
        assert "bid_open" in plan_old.desired_slots

        async def _ambig_cancel(cancels: list[tuple[int, int]]) -> CancelBatchOutcome:
            exec_cli.sent_cancels.append(cancels)
            sts = tuple(
                CancelItemStatus(False, "error", "Order was never placed, already canceled, or filled.")
                for _ in cancels
            )
            return CancelBatchOutcome(False, "ok", 2.0, sts, tuple(s.error or "" for s in sts))

        exec_cli.cancel_orders = _ambig_cancel  # type: ignore[method-assign]
        sent_before = len(exec_cli.sent_orders)
        await rt._sync_coin_live("io:ANTH", plan_old, now_ms)

        # Resting slot popped, reserve held, ZERO replacement order placed, and OAI sees $399 reserved!
        assert "bid_open" not in rt.resting_orders["io:ANTH"]
        assert 9301 in rt._ambiguous_cancel_reserves["io:ANTH"]
        assert len(exec_cli.sent_orders) == sent_before
        assert rt._portfolio_gross_for_coin("io:OAI") == Decimal("399.000")

        # Subsequent plan while unresolved still suppresses opens
        p_sup = rt._build_coin_plan("io:ANTH", now_ms + 500)
        assert p_sup.suppress_open_reason == "ambiguous_cancel_pending"
        assert "bid_open" not in p_sup.desired_slots and "ask_open" not in p_sup.desired_slots

        # WS orderUpdates confirms canceled -> reserve clears and opens resume cleanly
        dirty = rt._process_order_updates([{
            "order": {"coin": "io:ANTH", "oid": 9301, "cloid": cloid_old, "sz": "0.200"},
            "status": "canceled",
        }])
        assert dirty == ["io:ANTH"]
        assert not rt._ambiguous_cancel_reserves.get("io:ANTH")

        # Also check idle reconcile clears ambiguous cancel absent from exchange open_orders
        rt._ambiguous_cancel_reserves["io:ANTH"][9302] = ("bid_open", True, Decimal("0.1"), Decimal("1995.0"), None)
        await rt._run_periodic_reconcile()
        assert not rt._ambiguous_cancel_reserves.get("io:ANTH")

    asyncio.run(_run())
    ledger.close()


def test_round3_partial_fill_before_ack_keeps_unfilled_pending_gross(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "r3_pf.sqlite3", tmp_path / "logs")
    info = _StubInfo(abstraction="disabled", io_av="600.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True)
        now_ms = int(time.time() * 1000)
        rt.quotes["io:SNDK"] = BboQuote("io:SNDK", now_ms, now_ms, Decimal("100.0"), Decimal("1"), Decimal("100.0"), Decimal("1"))
        cloid_s = rt._alloc_cloid("io:SNDK", "bid_open", now_ms)
        rt._cloid_meta[cloid_s.lower()] = (True, Decimal("2.5"), Decimal("100.0"))
        rt.pending_slots["io:SNDK"]["bid_open"] = (cloid_s, now_ms, Decimal("250.0"), True)

        # Partial fill of 0.5 ($50) arrives on orderUpdates ("open", rem sz=2.0 -> $200 remaining)
        rt._process_order_updates([{
            "order": {"coin": "io:SNDK", "oid": 9401, "cloid": cloid_s, "sz": "2.0"},
            "status": "open",
        }])
        assert rt._pending_fill_delta_szi("io:SNDK") == Decimal("0.5")
        # Gross seen by io:ANTH MUST be $50 filled + $200 remaining unfilled = $250 (NOT $50!)
        assert rt._portfolio_gross_for_coin("io:ANTH") == Decimal("250.00")

    asyncio.run(_run())
    ledger.close()


def test_round3_delayed_unwind_absorbed_when_start_position_reflects_it(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "r3_abs.sqlite3", tmp_path / "logs")
    info = _StubInfo(abstraction="disabled", io_av="600.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True)
        t0 = int(time.time() * 1000)
        rt.quotes["io:ANTH"] = BboQuote("io:ANTH", t0, t0, Decimal("2000.0"), Decimal("1"), Decimal("2000.0"), Decimal("1"))
        rt.inventory["io:ANTH"] = CoinInventory(szi=Decimal("8.25"), entry_px=Decimal("2000.0"), opened_ms=t0 - 10_000)

        # Unwind order oid=9501 (-2.5) gets orderUpdates "filled" before userFills
        cloid_u = rt._alloc_cloid("io:ANTH", "unwind_ro", t0)
        rt._remember_oid(9501, "io:ANTH", "unwind_ro", order_meta=(False, Decimal("2.5"), Decimal("2000.0")))
        rt.resting_orders["io:ANTH"]["unwind_ro"] = RestingOrder(
            "unwind_ro", 9501, cloid_u, False, Decimal("2000.0"), Decimal("2.5"), True, t0
        )
        rt._process_order_updates([{
            "order": {"coin": "io:ANTH", "oid": 9501, "cloid": cloid_u, "sz": "0"},
            "status": "filled",
        }])
        assert rt.inventory["io:ANTH"].szi + rt._pending_fill_delta_szi("io:ANTH") == Decimal("5.75")

        # Later trade oid=9502 arrives via userFills at t0+100 with startPosition="5.75" (already net of unwind 9501!)
        rt._process_live_fill({
            "coin": "io:ANTH", "px": "2000.0", "sz": "0.25", "side": "A",
            "time": t0 + 100, "startPosition": "5.75", "dir": "Close Long",
            "closedPnl": "0.0", "fee": "0.0", "tid": 95020, "oid": 9502,
        })
        assert rt.inventory["io:ANTH"].szi == Decimal("5.50")
        # Absorbed unwind reserve 9501 MUST be cleared so effective matches 5.50 (NOT 3.00!)
        assert rt._pending_fill_delta_szi("io:ANTH") == Decimal("0")

        # Delayed userFills for absorbed 9501 even at identical timestamp t0+100 must NOT roll inventory back to 5.75!
        rt._process_live_fill({
            "coin": "io:ANTH", "px": "2000.0", "sz": "2.5", "side": "A",
            "time": t0 + 100, "startPosition": "8.25", "dir": "Close Long",
            "closedPnl": "0.0", "fee": "0.0", "tid": 95010, "oid": 9501,
        })
        assert rt.inventory["io:ANTH"].szi == Decimal("5.50")

    asyncio.run(_run())
    ledger.close()


def test_round3_reconcile_preserves_new_pending_slots_during_orphan_cancel(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "r3_pend.sqlite3", tmp_path / "logs")
    orphan_cloid = make_cloid("io:OAI", "bid_open", 11)
    info = _StubInfo(
        abstraction="disabled",
        io_av="600.0",
        open_orders=[{"coin": "io:OAI", "oid": 8801, "cloid": orphan_cloid}],
    )
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True, allow_positions=True)
        new_cloid = make_cloid("io:ANTH", "bid_open", 99)
        orig_cancel = exec_cli.cancel_orders

        async def _cancel_while_other_coin_sends(cancels: list[tuple[int, int]]) -> CancelBatchOutcome:
            out = await orig_cancel(cancels)
            rt._exec_epoch += 1
            rt.pending_slots["io:ANTH"]["bid_open"] = (new_cloid, int(time.time() * 1000), Decimal("400.0"), True)
            return out

        exec_cli.cancel_orders = _cancel_while_other_coin_sends  # type: ignore[method-assign]
        await rt._run_periodic_reconcile()
        # Post-snapshot placement on io:ANTH must NOT be wiped by reconcile!
        assert rt.pending_slots["io:ANTH"]["bid_open"][0] == new_cloid

    asyncio.run(_run())
    ledger.close()


def test_round3_same_timestamp_fills_ordered_by_position_chain(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "r3_chain.sqlite3", tmp_path / "logs")
    info = _StubInfo(abstraction="disabled", io_av="600.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True)
        t0 = rt._session_start_ms + 1000
        # Put 2nd partial fill FIRST with lexicographically smaller hex/hash tid!
        f_second = {
            "coin": "io:ANTH", "px": "2000.0", "sz": "1.0", "side": "B",
            "time": t0, "startPosition": "3.0", "dir": "Open Long",
            "closedPnl": "0.0", "fee": "0.0", "tid": "0x0001", "oid": 9601,
        }
        f_first = {
            "coin": "io:ANTH", "px": "2000.0", "sz": "3.0", "side": "B",
            "time": t0, "startPosition": "0.0", "dir": "Open Long",
            "closedPnl": "0.0", "fee": "0.0", "tid": "0xffff", "oid": 9601,
        }
        chained = _order_fills_by_position_chain([f_second, f_first])
        assert chained == [f_first, f_second]

        info.fills = [f_second, f_first]
        await rt._sync_live_fills(t0)
        assert rt.inventory["io:ANTH"].szi == Decimal("4.0")

    asyncio.run(_run())
    ledger.close()


def test_round3_flatten_persists_cursor_before_exec_and_fails_on_backfill_error(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    db = tmp_path / "r3_flat_fail.sqlite3"
    logs = tmp_path / "logs"

    info = _StubInfo(
        abstraction="disabled",
        io_av="500.0",
        positions=[{"position": {"coin": "io:ANTH", "szi": "0.1", "entryPx": "2000.0", "unrealizedPnl": "-24.0"}}],
    )
    info.l2_books["io:ANTH"] = ("1760.0", "1760.5")
    exec_cli = _StubExec()
    orig_send = exec_cli.send_orders

    async def _send_close(wires: list[dict[str, Any]]) -> OrderBatchOutcome:
        out = await orig_send(wires)
        info.positions.clear()
        return out

    def _failing_fills(user: str, start_time: int) -> list[dict[str, Any]]:
        raise TimeoutError("history endpoint unavailable")

    exec_cli.send_orders = _send_close  # type: ignore[method-assign]
    info.user_fills_by_time = _failing_fills  # type: ignore[method-assign]

    l1 = Hip3MmLedger(db, logs)
    rt1 = Hip3MmRuntime(plan=plan, info_client=info, ledger=l1, account_address="0xabc", exec_client=exec_cli, execute_live=True)
    rc1 = asyncio.run(rt1.flatten_all(max_attempts=1, retry_delay_s=0.0))
    # Must return rc=1 (accounting incomplete) AND already have persisted recovery cursor!
    assert rc1 == 1
    saved_cur = l1.get_meta_int("last_live_fill_sync_ms")
    assert saved_cur is not None
    today = time.strftime("%Y-%m-%d", time.gmtime())
    assert l1.get_or_init_daily(today).halted is False
    l1.close()

    # Restart 1 minute later when exchange is flat and history recovers -> recovers the $24 loss & halts day!
    info2 = _StubInfo(abstraction="disabled", io_av="476.0")
    info2.fills = [{
        "coin": "io:ANTH", "px": "1760.0", "sz": "0.1", "side": "A",
        "time": int(time.time() * 1000) - 30_000, "startPosition": "0.1", "dir": "Close Long",
        "closedPnl": "-24.0", "fee": "0.0", "tid": 9701, "oid": 9701, "crossed": True,
    }]
    l2 = Hip3MmLedger(db, logs)
    rt2 = Hip3MmRuntime(plan=plan, info_client=info2, ledger=l2, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    assert rt2._last_rest_fill_sync_ms == saved_cur
    assert asyncio.run(rt2.flatten_all(max_attempts=1, retry_delay_s=0.0)) == 0
    assert l2.get_or_init_daily(today).halted is True
    l2.close()


def test_round3_md_disconnect_blocks_in_flight_reopen_until_fresh_bbo(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-live.toml")
    ledger = Hip3MmLedger(tmp_path / "r3_md.sqlite3", tmp_path / "logs")
    info = _StubInfo(abstraction="disabled", io_av="600.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    async def _run() -> None:
        await rt.preflight(live_mode=True)
        now_ms = int(time.time() * 1000)
        rt._last_growth_mode_ok_ms = now_ms
        rt.quotes["io:ANTH"] = BboQuote("io:ANTH", now_ms, now_ms, Decimal("2000.0"), Decimal("1"), Decimal("2000.2"), Decimal("1"))
        rt.resting_orders["io:ANTH"]["bid_open"] = RestingOrder(
            "bid_open", 9801, make_cloid("io:ANTH", "bid_open", 1), True, Decimal("1985.0"), Decimal("0.20"), False, now_ms - 5000
        )

        orig_cancel = exec_cli.cancel_orders
        cancel_entered = asyncio.Event()
        release_cancel = asyncio.Event()

        async def _slow_cancel(cancels: list[tuple[int, int]]) -> CancelBatchOutcome:
            if any(oid == 9801 for _, oid in cancels):
                cancel_entered.set()
                await release_cancel.wait()
            return await orig_cancel(cancels)

        exec_cli.cancel_orders = _slow_cancel  # type: ignore[method-assign]
        t_upd = asyncio.create_task(rt._on_coin_update("io:ANTH"))
        rt.in_flight_tasks.add(t_upd)
        await cancel_entered.wait()

        # Disconnect occurs while t_upd is awaiting cancel_orders!
        sub_coins = ["io:ANTH", "io:OAI", "io:SNDK", "xyz:SNDK"]
        t_disc = asyncio.create_task(rt._handle_md_disconnect(sub_coins))
        await asyncio.sleep(0.05)
        release_cancel.set()
        await asyncio.gather(t_upd, t_disc)

        # Must NOT have reopened bid_open/ask_open from cached BBO!
        assert rt.resting_orders["io:ANTH"] == {}
        assert exec_cli.sent_orders == []

        # Cached BBO remains blocked until fresh BBO clears coin from _md_blocked_coins
        blocked_plan = rt._build_coin_plan("io:ANTH", int(time.time() * 1000))
        assert blocked_plan.suppress_open_reason == "md_disconnected"
        assert blocked_plan.desired_slots == {}

        rt._md_blocked_coins.discard("io:ANTH")
        resumed_plan = rt._build_coin_plan("io:ANTH", int(time.time() * 1000))
        assert "bid_open" in resumed_plan.desired_slots

    asyncio.run(_run())
    ledger.close()


# ---------------------------------------------------------------------------
# V2 strategy & $10 cumulative loss cap tests
# ---------------------------------------------------------------------------


class _V2StubInfo(_StubInfo):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.l2_books["io:NVDA"] = ("144.82", "144.84")

    def meta(self, dex: str | None = None) -> dict[str, Any]:
        if dex == "xyz":
            return {
                "universe": [
                    {"name": "xyz:SNDK", "szDecimals": 4},
                    {"name": "xyz:NVDA", "szDecimals": 3},
                ]
            }
        return super().meta(dex)

    def meta_and_asset_ctxs(self, dex: str | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        meta, ctxs = super().meta_and_asset_ctxs(dex)
        if dex == "io":
            meta["universe"].append(
                {
                    "name": "io:NVDA",
                    "szDecimals": 3,
                    "maxLeverage": 25,
                    "onlyIsolated": False,
                    "growthMode": self.growth_mode,
                }
            )
            ctxs.append({})
        return meta, ctxs


def test_v2_config_loading_and_validation(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-v2.toml")
    assert [c.coin for c in plan.coins] == ["io:NVDA", "io:SNDK", "io:OAI", "io:ANTH"]
    assert plan.limits.max_total_loss_usd == Decimal("10")
    assert plan.limits.max_daily_loss_usd == Decimal("10")
    assert plan.limits.max_coin_stop_loss_usd == Decimal("4")
    assert plan.limits.max_gross_notional_usd == Decimal("450")
    assert plan.policy.ro_true_improve_bbo is False
    assert plan.policy.unwind_min_profit_bps == Decimal("2.5")
    assert plan.policy.unwind_profit_hold_secs == 60
    assert plan.policy.unwind_breakeven_hold_secs == 150
    assert plan.policy.use_xyz_fair_anchor is True
    assert plan.policy.pause_opens_while_positioned is True
    assert plan.policy.exit_on_halt_when_flat is True
    assert plan.policy.vol_pause_1m_bps == Decimal("15.0")
    coin_map = {c.coin: c for c in plan.coins}
    assert coin_map["io:OAI"].min_half_spread_bps == Decimal("10.0")
    assert coin_map["io:OAI"].ro_false_behind_bbo_ticks == 2
    assert coin_map["io:ANTH"].min_half_spread_bps == Decimal("11.0")

    # Invalid hold schedule rejected
    bad = tmp_path / "bad_v2.toml"
    txt = (REPO_ROOT / "config" / "hip3-mm-500-v2.toml").read_text()
    bad.write_text(txt.replace("unwind_breakeven_hold_secs = 150", "unwind_breakeven_hold_secs = 30"))
    with pytest.raises(Hip3MmConfigError, match="unwind_breakeven_hold_secs"):
        load_hip3_mm_plan(bad)

    # max_daily_loss_usd clamps down to max_total_loss_usd
    clamped = clamp_mm_limits(
        max_order_notional_usd="150",
        max_coin_notional_usd="200",
        max_gross_notional_usd="450",
        max_daily_loss_usd="20",
        max_total_loss_usd="10",
        max_coin_stop_loss_usd="15",
        target_leverage=5,
        min_start_equity_usd="300",
        min_refresh_ms=400,
        emergency_ioc_slippage_bps="30.0",
    )
    assert clamped.max_total_loss_usd == Decimal("10")
    assert clamped.max_daily_loss_usd == Decimal("10")
    assert clamped.max_coin_stop_loss_usd == Decimal("10")


def test_v2_cost_protected_decaying_unwind_long_and_short() -> None:
    anth_meta = _make_anth_meta(growth_mode=True)
    sndk_meta = _make_sndk_meta(growth_mode=True)
    t0 = 1_000_000

    # Long underwater: entry 2000.0, BBO 1998.0 / 1998.2
    long_inv = CoinInventory(szi=Decimal("0.100"), entry_px=Decimal("2000.0"), opened_ms=t0)
    bbo_uw = BboQuote("io:ANTH", t0, t0, Decimal("1998.0"), Decimal("1"), Decimal("1998.2"), Decimal("1"))

    q_prof = compute_unwind_quote(
        coin_meta=anth_meta,
        bbo=bbo_uw,
        inventory=long_inv,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 10_000,
        unwind_min_profit_bps=Decimal("2.5"),
        unwind_profit_hold_secs=60,
        unwind_breakeven_hold_secs=150,
    )
    assert q_prof is not None and q_prof.px == Decimal("2000.5") and q_prof.px > bbo_uw.bid_px

    q_be = compute_unwind_quote(
        coin_meta=anth_meta,
        bbo=bbo_uw,
        inventory=long_inv,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 60_000,
        unwind_min_profit_bps=Decimal("2.5"),
        unwind_profit_hold_secs=60,
        unwind_breakeven_hold_secs=150,
    )
    assert q_be is not None and q_be.px == Decimal("2000.0")

    q_bbo = compute_unwind_quote(
        coin_meta=anth_meta,
        bbo=bbo_uw,
        inventory=long_inv,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 150_000,
        unwind_min_profit_bps=Decimal("2.5"),
        unwind_profit_hold_secs=60,
        unwind_breakeven_hold_secs=150,
    )
    assert q_bbo is not None and q_bbo.px == Decimal("1998.2")

    # Long already in profit (ask 2002.2 >= 2000.5) takes profit at BBO ask immediately at +5s
    bbo_win = BboQuote("io:ANTH", t0, t0, Decimal("2002.0"), Decimal("1"), Decimal("2002.2"), Decimal("1"))
    q_take = compute_unwind_quote(
        coin_meta=anth_meta,
        bbo=bbo_win,
        inventory=long_inv,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 5_000,
        unwind_min_profit_bps=Decimal("2.5"),
        unwind_profit_hold_secs=60,
        unwind_breakeven_hold_secs=150,
    )
    assert q_take is not None and q_take.px == Decimal("2002.2")

    # Short underwater: entry 100.00, BBO 100.20 / 100.22
    short_inv = CoinInventory(szi=Decimal("-1.0000"), entry_px=Decimal("100.00"), opened_ms=t0)
    bbo_s_uw = BboQuote("io:SNDK", t0, t0, Decimal("100.20"), Decimal("5"), Decimal("100.22"), Decimal("5"))
    qs_prof = compute_unwind_quote(
        coin_meta=sndk_meta,
        bbo=bbo_s_uw,
        inventory=short_inv,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 10_000,
        unwind_min_profit_bps=Decimal("2.5"),
        unwind_profit_hold_secs=60,
        unwind_breakeven_hold_secs=150,
    )
    assert qs_prof is not None and qs_prof.px == Decimal("99.97") and qs_prof.px < bbo_s_uw.ask_px

    qs_be = compute_unwind_quote(
        coin_meta=sndk_meta,
        bbo=bbo_s_uw,
        inventory=short_inv,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 60_000,
        unwind_min_profit_bps=Decimal("2.5"),
        unwind_profit_hold_secs=60,
        unwind_breakeven_hold_secs=150,
    )
    assert qs_be is not None and qs_be.px == Decimal("100.0")

    qs_bbo = compute_unwind_quote(
        coin_meta=sndk_meta,
        bbo=bbo_s_uw,
        inventory=short_inv,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 150_000,
        unwind_min_profit_bps=Decimal("2.5"),
        unwind_profit_hold_secs=60,
        unwind_breakeven_hold_secs=150,
    )
    assert qs_bbo is not None and qs_bbo.px == Decimal("100.2")


def test_v2_xyz_fair_anchor_and_pause_opens_while_positioned() -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-v2.toml")
    sndk_meta = _make_sndk_meta(growth_mode=True)
    sndk_cfg = next(c for c in plan.coins if c.coin == "io:SNDK")

    io_bbo = BboQuote("io:SNDK", 1_000_000, 1_000_000, Decimal("99.99"), Decimal("10"), Decimal("100.01"), Decimal("10"))
    # xyz dropped to 99.80 -> bid_open must anchor off min(100.00, 99.80)=99.80 (<= 99.76), ask_open off 100.00 (>= 100.04)
    q_unanchored = compute_grid_open_quotes(
        coin_meta=sndk_meta,
        coin_cfg=sndk_cfg,
        bbo=io_bbo,
        inventory=CoinInventory(),
        portfolio_gross_usd=Decimal("0"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
        use_xyz_fair_anchor=False,
    )
    q_anchored = compute_grid_open_quotes(
        coin_meta=sndk_meta,
        coin_cfg=sndk_cfg,
        bbo=io_bbo,
        inventory=CoinInventory(),
        portfolio_gross_usd=Decimal("0"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
        xyz_mid_px=Decimal("99.80"),
        use_xyz_fair_anchor=True,
    )
    assert q_anchored["bid_open"].px < q_unanchored["bid_open"].px
    assert q_anchored["bid_open"].px <= Decimal("99.80") * (Decimal("1") - Decimal("4.0") / Decimal("10000"))
    assert q_anchored["ask_open"].px == q_unanchored["ask_open"].px

    # pause_opens_while_positioned suppresses BOTH bid_open and ask_open while keeping unwind_ro
    now_ms = int(datetime(2026, 12, 3, 5, 0, tzinfo=timezone.utc).timestamp() * 1000)
    xyz_bbo = BboQuote("xyz:SNDK", now_ms, now_ms, Decimal("99.79"), Decimal("10"), Decimal("99.81"), Decimal("10"))
    io_live = BboQuote("io:SNDK", now_ms, now_ms, Decimal("99.99"), Decimal("10"), Decimal("100.01"), Decimal("10"))
    res_pos = evaluate_coin_quotes(
        coin_meta=sndk_meta,
        coin_cfg=sndk_cfg,
        bbo=io_live,
        xyz_bbo=xyz_bbo,
        inventory=CoinInventory(szi=Decimal("1.0000"), entry_px=Decimal("100.00"), opened_ms=now_ms - 5000),
        existing_orders={},
        portfolio_gross_usd=Decimal("100"),
        io_mid_hist=[(now_ms - 1000, Decimal("100.00"))],
        xyz_mid_hist=[(now_ms - 1000, Decimal("99.80"))],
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
    assert res_pos.suppress_open_reason == "positioned_unwind_only"
    assert set(res_pos.desired_slots.keys()) == {"unwind_ro"}


def test_v2_cumulative_total_loss_halt_cross_day_and_exit_when_flat(tmp_path: Path, capsys: Any) -> None:
    cfg_p = tmp_path / "v2.toml"
    raw = (REPO_ROOT / "config" / "hip3-mm-500-v2.toml").read_text()
    db = tmp_path / "v2.sqlite3"
    logs = tmp_path / "logs"
    raw = raw.replace('state_path = "reports/hip3_mm/live_500_v2.sqlite3"', f'state_path = "{db}"')
    raw = raw.replace('log_dir = "reports/hip3_mm"', f'log_dir = "{logs}"')
    cfg_p.write_text(raw)

    plan = load_hip3_mm_plan(cfg_p)
    ledger = Hip3MmLedger(db, logs)
    info = _V2StubInfo(abstraction="disabled", io_av="489.5")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)
    rt._init_universe()

    day1_ms = int(datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
    day2_ms = int(datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)

    # Day 1 loses $6 -> not daily halted and not total halted (< $10)
    rt._process_live_fill({
        "coin": "io:ANTH", "px": "2000.0", "sz": "0.1", "side": "A",
        "time": day1_ms, "startPosition": "0.1", "dir": "Close Long",
        "closedPnl": "-6.0", "fee": "0.0", "tid": 30001, "oid": 40001,
    })
    assert ledger.is_total_halted() == (False, None)

    # Day 2 loses $4.5 -> daily PnL is only -$4.5 (>-10), BUT cumulative is -$10.5 <= -$10 -> total halt!
    rt._process_live_fill({
        "coin": "io:ANTH", "px": "2000.0", "sz": "0.1", "side": "A",
        "time": day2_ms, "startPosition": "0.1", "dir": "Close Long",
        "closedPnl": "-4.5", "fee": "0.0", "tid": 30002, "oid": 40002,
    })
    th, reason = ledger.is_total_halted()
    assert th is True and reason is not None and "total_realized_loss" in reason

    # Without exchange snapshot confirmation, live runtime refuses local-only [KILL_EXIT];
    # once _run_periodic_reconcile() confirms exchange has 0 positions and 0 open orders, it stops.
    assert not rt.stop_event.is_set()
    rt._maybe_stop_if_halted_and_flat("2026-12-04")
    assert not rt.stop_event.is_set()
    asyncio.run(rt._run_periodic_reconcile())
    assert rt.stop_event.is_set()

    # --status reports total section accurately
    capsys.readouterr()
    assert cli.main(["--config", str(cfg_p), "--status"]) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["total"]["halted"] is True
    assert Decimal(status_out["total"]["realized_pnl_usd"]) == Decimal("-10.5")

    # Restarting even with equity back above baseline REFUSES preflight because total_halted is sticky!
    rt2 = Hip3MmRuntime(
        plan=plan,
        info_client=_V2StubInfo(abstraction="disabled", io_av="550.0"),
        ledger=ledger,
        account_address="0xabc",
        exec_client=_StubExec(),
        execute_live=True,
    )
    with pytest.raises(RuntimeError, match="cumulative loss halt active"):
        asyncio.run(rt2.preflight(live_mode=True))
    # But flatten still works
    asyncio.run(rt2.preflight(live_mode=True, allow_positions=True, for_flatten=True))
    ledger.close()

    # Also test equity drawdown triggering total halt across UTC day boundary
    db_eq = tmp_path / "v2_eq.sqlite3"
    l_eq = Hip3MmLedger(db_eq, logs)
    l_eq.ensure_total_start_equity(Decimal("480.0"))
    rt_eq = Hip3MmRuntime(
        plan=plan,
        info_client=_V2StubInfo(abstraction="disabled", io_av="469.5"),
        ledger=l_eq,
        account_address="0xabc",
        exec_client=_StubExec(),
        execute_live=True,
    )
    with pytest.raises(RuntimeError, match="breaches max_total_loss_usd"):
        asyncio.run(rt_eq.preflight(live_mode=True))
    assert l_eq.is_total_halted()[0] is True
    l_eq.close()


def test_v2_flatten_backfill_does_not_schedule_opens(tmp_path: Path) -> None:
    cfg_p = tmp_path / "v2.toml"
    raw = (REPO_ROOT / "config" / "hip3-mm-500-v2.toml").read_text()
    db = tmp_path / "flat_v2.sqlite3"
    logs = tmp_path / "logs"
    raw = raw.replace('state_path = "reports/hip3_mm/live_500_v2.sqlite3"', f'state_path = "{db}"')
    raw = raw.replace('log_dir = "reports/hip3_mm"', f'log_dir = "{logs}"')
    cfg_p.write_text(raw)

    plan = load_hip3_mm_plan(cfg_p)
    ledger = Hip3MmLedger(db, logs)
    info = _V2StubInfo(
        abstraction="disabled",
        io_av="490.0",
        positions=[{"position": {"coin": "io:ANTH", "szi": "0.05", "entryPx": "2000.0", "unrealizedPnl": "-1.0"}}],
    )
    now_ms = int(time.time() * 1000)
    prev_day_ms = now_ms - 48 * 3600 * 1000
    exec_cli = _StubExec()
    orig_send = exec_cli.send_orders
    orig_close = exec_cli.close

    async def _send_close(wires: list[dict[str, Any]]) -> OrderBatchOutcome:
        out = await orig_send(wires)
        info.positions.clear()
        return out

    async def _yielding_close() -> None:
        await asyncio.sleep(0)
        await orig_close()

    exec_cli.send_orders = _send_close  # type: ignore[method-assign]
    exec_cli.close = _yielding_close  # type: ignore[method-assign]
    info.fills = [{
        "coin": "io:ANTH", "px": "2000.0", "sz": "0.05", "side": "A",
        "time": prev_day_ms, "startPosition": "0.05", "dir": "Close Long",
        "closedPnl": "-10.5", "fee": "0.0", "tid": 51001, "oid": 51001, "crossed": True,
    }]
    ledger.set_meta_int("last_live_fill_sync_ms", prev_day_ms - 5000)

    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)
    assert asyncio.run(rt.flatten_all(max_attempts=1, retry_delay_s=0.0)) == 0
    # Only the single reduce-only IOC flatten order may have been sent; ZERO Alo opens may follow.
    assert len(exec_cli.sent_orders) == 1
    assert all(w["t"] == {"limit": {"tif": "Ioc"}} and w["r"] is True for batch in exec_cli.sent_orders for w in batch)
    ledger.close()


def test_v2_kill_exit_requires_clean_exchange_and_rejects_foreign_or_position(tmp_path: Path) -> None:
    cfg_p = tmp_path / "v2.toml"
    raw = (REPO_ROOT / "config" / "hip3-mm-500-v2.toml").read_text()
    db = tmp_path / "kill_exch.sqlite3"
    logs = tmp_path / "logs"
    raw = raw.replace('state_path = "reports/hip3_mm/live_500_v2.sqlite3"', f'state_path = "{db}"')
    raw = raw.replace('log_dir = "reports/hip3_mm"', f'log_dir = "{logs}"')
    cfg_p.write_text(raw)

    plan = load_hip3_mm_plan(cfg_p)
    ledger = Hip3MmLedger(db, logs)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    ledger.set_total_halted("total_realized_loss:-10.10")

    # 1. Foreign open order on exchange must NOT allow [KILL_EXIT] even though local resting_orders is empty
    info_foreign = _V2StubInfo(
        abstraction="disabled",
        io_av="490.0",
        open_orders=[{"coin": "io:ANTH", "oid": 77777, "cloid": None}],
    )
    rt1 = Hip3MmRuntime(plan=plan, info_client=info_foreign, ledger=ledger, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    rt1._init_universe()
    asyncio.run(rt1._run_periodic_reconcile())
    assert rt1.stop_event.is_set() is False

    # 2. Residual exchange position must NOT allow [KILL_EXIT] even though local inventory starts empty
    info_pos = _V2StubInfo(
        abstraction="disabled",
        io_av="490.0",
        positions=[{"position": {"coin": "io:ANTH", "szi": "0.05", "entryPx": "2000.0", "unrealizedPnl": "0.0"}}],
    )
    rt2 = Hip3MmRuntime(plan=plan, info_client=info_pos, ledger=ledger, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    rt2._init_universe()
    rt2.quotes["io:ANTH"] = BboQuote("io:ANTH", int(time.time() * 1000), int(time.time() * 1000), Decimal("2000"), Decimal("1"), Decimal("2000.2"), Decimal("1"))
    asyncio.run(rt2._run_periodic_reconcile())
    assert rt2.stop_event.is_set() is False

    # 3. Clean exchange with 0 positions & 0 open orders DOES allow [KILL_EXIT]
    info_clean = _V2StubInfo(abstraction="disabled", io_av="490.0")
    rt3 = Hip3MmRuntime(plan=plan, info_client=info_clean, ledger=ledger, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    rt3._init_universe()
    asyncio.run(rt3._run_periodic_reconcile())
    assert rt3.stop_event.is_set() is True
    assert ledger.get_or_init_daily(today).halted is True
    ledger.close()


def test_v2_simultaneous_daily_and_total_breach_latches_total_halt(tmp_path: Path) -> None:
    cfg_p = tmp_path / "v2.toml"
    raw = (REPO_ROOT / "config" / "hip3-mm-500-v2.toml").read_text()
    db = tmp_path / "sim_halt.sqlite3"
    logs = tmp_path / "logs"
    raw = raw.replace('state_path = "reports/hip3_mm/live_500_v2.sqlite3"', f'state_path = "{db}"')
    raw = raw.replace('log_dir = "reports/hip3_mm"', f'log_dir = "{logs}"')
    cfg_p.write_text(raw)

    plan = load_hip3_mm_plan(cfg_p)
    ledger = Hip3MmLedger(db, logs)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    ledger.ensure_daily_start_equity(today, Decimal("500.0"))
    ledger.ensure_total_start_equity(Decimal("500.0"))

    rt = Hip3MmRuntime(
        plan=plan,
        info_client=_V2StubInfo(abstraction="disabled", io_av="489.0"),
        ledger=ledger,
        account_address="0xabc",
        exec_client=_StubExec(),
        execute_live=True,
    )
    with pytest.raises(RuntimeError, match="breaches max_daily_loss_usd"):
        asyncio.run(rt.preflight(live_mode=True))
    # Crucial: sticky cumulative halt MUST also have been latched before daily check raised!
    assert ledger.get_or_init_daily(today).halted is True
    assert ledger.is_total_halted()[0] is True
    ledger.close()


def test_v2_pending_order_update_protects_unwind_before_user_fills(tmp_path: Path) -> None:
    cfg_p = tmp_path / "v2.toml"
    raw = (REPO_ROOT / "config" / "hip3-mm-500-v2.toml").read_text()
    db = tmp_path / "pend_unwind.sqlite3"
    logs = tmp_path / "logs"
    raw = raw.replace('state_path = "reports/hip3_mm/live_500_v2.sqlite3"', f'state_path = "{db}"')
    raw = raw.replace('log_dir = "reports/hip3_mm"', f'log_dir = "{logs}"')
    cfg_p.write_text(raw)

    plan = load_hip3_mm_plan(cfg_p)
    ledger = Hip3MmLedger(db, logs)
    rt = Hip3MmRuntime(
        plan=plan,
        info_client=_V2StubInfo(abstraction="disabled", io_av="500.0"),
        ledger=ledger,
        account_address="0xabc",
        exec_client=_StubExec(),
        execute_live=True,
    )
    rt._init_universe()
    now_ms = int(time.time() * 1000)
    rt._last_growth_mode_ok_ms = now_ms
    rt._md_blocked_coins.clear()

    # OrderUpdate("filled") arrives BEFORE userFills for bid at 2000.0, while book has already moved to 1998.0/1998.2
    cloid = make_cloid("io:ANTH", "bid_open", now_ms)
    rt._cloid_meta[cloid.lower()] = (True, Decimal("0.050"), Decimal("2000.0"))
    rt._process_order_updates([{
        "order": {"coin": "io:ANTH", "oid": 88801, "cloid": cloid, "sz": "0.0"},
        "status": "filled",
    }])
    rt.quotes["io:ANTH"] = BboQuote("io:ANTH", now_ms, now_ms, Decimal("1998.0"), Decimal("1"), Decimal("1998.2"), Decimal("1"))
    p_res = rt._build_coin_plan("io:ANTH", now_ms)
    assert "unwind_ro" in p_res.desired_slots
    # Must protect 2000.0 * (1 + 2.5bp) >= 2000.5 instead of dumping at 1998.2 BBO!
    assert p_res.desired_slots["unwind_ro"].px >= Decimal("2000.5")

    # Direct fail-closed safety: if entry_px == 0 with profit hold > 0, compute_unwind_quote returns None
    q_zero = compute_unwind_quote(
        coin_meta=rt.coins_meta["io:ANTH"],
        bbo=rt.quotes["io:ANTH"],
        inventory=CoinInventory(szi=Decimal("0.050"), entry_px=Decimal("0"), opened_ms=now_ms),
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=now_ms,
        unwind_min_profit_bps=Decimal("2.5"),
        unwind_profit_hold_secs=60,
        unwind_breakeven_hold_secs=150,
    )
    assert q_zero is None
    ledger.close()


def test_v2_paper_total_loss_halt_and_ledger_running_total_parity(tmp_path: Path) -> None:
    cfg_p = tmp_path / "v2.toml"
    raw = (REPO_ROOT / "config" / "hip3-mm-500-v2.toml").read_text()
    db = tmp_path / "paper_tot.sqlite3"
    logs = tmp_path / "logs"
    raw = raw.replace('state_path = "reports/hip3_mm/live_500_v2.sqlite3"', f'state_path = "{db}"')
    raw = raw.replace('log_dir = "reports/hip3_mm"', f'log_dir = "{logs}"')
    cfg_p.write_text(raw)

    base_plan = load_hip3_mm_plan(cfg_p)
    paper_plan, paper_mode = cli._resolve_mode_plan(base_plan, "paper")
    assert paper_mode == "paper"
    ledger = Hip3MmLedger(paper_plan.state_path, paper_plan.log_dir)
    rt = Hip3MmRuntime(plan=paper_plan, info_client=_V2StubInfo(), ledger=ledger, execute_live=False)
    rt._init_universe()

    d1_ms = int(datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
    d2_ms = int(datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
    # 1. Pre-populate a legacy fill row WITHOUT runtime_meta total key, then add duplicate + day2 fill
    assert ledger.record_fill(
        dedup_key="p:1", ts_ms=d1_ms, coin="io:ANTH", side="A", px=Decimal("2000"),
        sz=Decimal("0.05"), reduce_only=True, crossed=False,
        closed_pnl_usd=Decimal("-5.5"), fee_usd=Decimal("0.5"), oid=1, cloid=None, slot="unwind_ro", mode="paper",
    ) is True
    # Duplicate must be ignored without shifting totals
    assert ledger.record_fill(
        dedup_key="p:1", ts_ms=d1_ms, coin="io:ANTH", side="A", px=Decimal("2000"),
        sz=Decimal("0.05"), reduce_only=True, crossed=False,
        closed_pnl_usd=Decimal("-5.5"), fee_usd=Decimal("0.5"), oid=1, cloid=None, slot="unwind_ro", mode="paper",
    ) is False
    rt._check_paper_daily_loss(d1_ms)
    assert ledger.is_total_halted() == (False, None)
    assert ledger.get_total_realized_pnl_usd("paper") == Decimal("-6.0")

    # Separate mode isolation + day 2 breach
    assert ledger.record_fill(
        dedup_key="p:2", ts_ms=d2_ms, coin="io:ANTH", side="A", px=Decimal("2000"),
        sz=Decimal("0.05"), reduce_only=True, crossed=False,
        closed_pnl_usd=Decimal("-5.0"), fee_usd=Decimal("0.0"), oid=2, cloid=None, slot="unwind_ro", mode="paper",
    ) is True
    rt._check_paper_daily_loss(d2_ms)
    assert ledger.get_total_realized_pnl_usd("paper") == Decimal("-11.0")
    assert ledger.get_total_realized_pnl_usd("live") == Decimal("0")
    assert ledger.is_total_halted()[0] is True
    ledger.close()


def test_v2_preflight_replays_persisted_cursor_and_blocks_start_on_missed_breach(tmp_path: Path) -> None:
    cfg_p = tmp_path / "v2.toml"
    raw = (REPO_ROOT / "config" / "hip3-mm-500-v2.toml").read_text()
    db = tmp_path / "pf_replay.sqlite3"
    logs = tmp_path / "logs"
    raw = raw.replace('state_path = "reports/hip3_mm/live_500_v2.sqlite3"', f'state_path = "{db}"')
    raw = raw.replace('log_dir = "reports/hip3_mm"', f'log_dir = "{logs}"')
    cfg_p.write_text(raw)

    plan = load_hip3_mm_plan(cfg_p)
    ledger = Hip3MmLedger(db, logs)
    now_ms = int(time.time() * 1000)
    prev_day_ms = now_ms - 86_400_000
    ledger.ensure_total_start_equity(Decimal("500.0"))
    ledger.record_fill(
        dedup_key="io:ANTH:6001", ts_ms=prev_day_ms, coin="io:ANTH", side="A", px=Decimal("2000"),
        sz=Decimal("0.05"), reduce_only=True, crossed=False,
        closed_pnl_usd=Decimal("-9.80"), fee_usd=Decimal("0.0"), oid=6001, cloid=None, slot="unwind_ro", mode="live",
    )
    ledger.set_meta_int("last_live_fill_sync_ms", now_ms - 40_000)

    info = _V2StubInfo(abstraction="disabled", io_av="490.1")
    info.fills = [
        {"coin": "io:ANTH", "px": "2000", "sz": "0.05", "side": "B", "time": now_ms - 30_000, "startPosition": "0", "dir": "Open Long", "closedPnl": "0", "fee": "0", "tid": 6011, "oid": 6101},
        {"coin": "io:ANTH", "px": "1992", "sz": "0.05", "side": "A", "time": now_ms - 20_000, "startPosition": "0.05", "dir": "Close Long", "closedPnl": "-0.40", "fee": "0", "tid": 6012, "oid": 6102},
        {"coin": "io:ANTH", "px": "2000", "sz": "0.05", "side": "B", "time": now_ms - 15_000, "startPosition": "0", "dir": "Open Long", "closedPnl": "0", "fee": "0", "tid": 6013, "oid": 6103},
        {"coin": "io:ANTH", "px": "2006", "sz": "0.05", "side": "A", "time": now_ms - 10_000, "startPosition": "0.05", "dir": "Close Long", "closedPnl": "0.30", "fee": "0", "tid": 6014, "oid": 6104},
    ]
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    with pytest.raises(RuntimeError, match="cumulative loss halt active"):
        asyncio.run(rt.preflight(live_mode=True))
    assert ledger.is_total_halted()[0] is True
    ledger.close()


def test_v2_preflight_min_equity_rejection_still_latches_existing_drawdown(tmp_path: Path) -> None:
    cfg_p = tmp_path / "v2.toml"
    raw = (REPO_ROOT / "config" / "hip3-mm-500-v2.toml").read_text()
    db = tmp_path / "min_eq_latch.sqlite3"
    logs = tmp_path / "logs"
    raw = raw.replace('state_path = "reports/hip3_mm/live_500_v2.sqlite3"', f'state_path = "{db}"')
    raw = raw.replace('log_dir = "reports/hip3_mm"', f'log_dir = "{logs}"')
    cfg_p.write_text(raw)

    plan = load_hip3_mm_plan(cfg_p)
    today = time.strftime("%Y-%m-%d", time.gmtime())

    # 1. Cold start below $300 min_start_equity rejects WITHOUT creating bogus baseline or halt
    l_cold = Hip3MmLedger(tmp_path / "cold.sqlite3", logs)
    rt_cold = Hip3MmRuntime(plan=plan, info_client=_V2StubInfo(abstraction="disabled", io_av="250.0"), ledger=l_cold, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    with pytest.raises(RuntimeError, match="min_start_equity_usd"):
        asyncio.run(rt_cold.preflight(live_mode=True))
    assert l_cold.get_total_start_equity() is None
    assert l_cold.is_total_halted() == (False, None)
    l_cold.close()

    # 2. Restart with existing $305 baselines now at $294 (< 300) MUST latch BOTH halts before min_equity raises
    ledger = Hip3MmLedger(db, logs)
    ledger.ensure_daily_start_equity(today, Decimal("305.0"))
    ledger.ensure_total_start_equity(Decimal("305.0"))
    rt1 = Hip3MmRuntime(plan=plan, info_client=_V2StubInfo(abstraction="disabled", io_av="294.0"), ledger=ledger, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    with pytest.raises(RuntimeError, match="min_start_equity_usd"):
        asyncio.run(rt1.preflight(live_mode=True))
    assert ledger.get_or_init_daily(today).halted is True
    assert ledger.is_total_halted()[0] is True

    # Subsequent restart even if equity recovers to $305 stays blocked
    rt2 = Hip3MmRuntime(plan=plan, info_client=_V2StubInfo(abstraction="disabled", io_av="305.0"), ledger=ledger, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    with pytest.raises(RuntimeError, match="already halted"):
        asyncio.run(rt2.preflight(live_mode=True))
    ledger.close()


def test_v2_out_of_order_partial_fill_does_not_poison_entry_px(tmp_path: Path) -> None:
    cfg_p = tmp_path / "v2.toml"
    raw = (REPO_ROOT / "config" / "hip3-mm-500-v2.toml").read_text()
    db = tmp_path / "ooo_partial.sqlite3"
    logs = tmp_path / "logs"
    raw = raw.replace('state_path = "reports/hip3_mm/live_500_v2.sqlite3"', f'state_path = "{db}"')
    raw = raw.replace('log_dir = "reports/hip3_mm"', f'log_dir = "{logs}"')
    cfg_p.write_text(raw)

    plan = load_hip3_mm_plan(cfg_p)
    ledger = Hip3MmLedger(db, logs)
    info = _V2StubInfo(abstraction="disabled", io_av="500.0")
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    rt._init_universe()
    now_ms = int(time.time() * 1000)
    rt._last_growth_mode_ok_ms = now_ms
    rt._md_blocked_coins.clear()

    # Deliver 2nd partial (0.025 @ 2000, startPosition=0.025) BEFORE 1st partial -> must NOT synthesize entry_px=1000!
    rt._process_live_fill({
        "coin": "io:ANTH", "px": "2000.0", "sz": "0.025", "side": "B",
        "time": now_ms, "startPosition": "0.025", "dir": "Open Long",
        "closedPnl": "0.0", "fee": "0.0", "tid": 91002, "oid": 92001,
    })
    assert rt.inventory["io:ANTH"].szi == Decimal("0.050")
    assert rt.inventory["io:ANTH"].entry_px == Decimal("0")

    # Even if first partial then arrives with earlier ts_ms, entry stays 0 (fail-closed) and NO unprotected BBO dump at 1998.2 occurs
    rt._process_live_fill({
        "coin": "io:ANTH", "px": "2000.0", "sz": "0.025", "side": "B",
        "time": now_ms - 5, "startPosition": "0.0", "dir": "Open Long",
        "closedPnl": "0.0", "fee": "0.0", "tid": 91001, "oid": 92001,
    })
    rt.quotes["io:ANTH"] = BboQuote("io:ANTH", now_ms, now_ms, Decimal("1998.0"), Decimal("1"), Decimal("1998.2"), Decimal("1"))
    p_unknown = rt._build_coin_plan("io:ANTH", now_ms)
    assert "unwind_ro" not in p_unknown.desired_slots

    # Once reconcile restores exchange entry_px=2000.0, unwind quotes protected floor >= 2000.5
    info.positions = [{"position": {"coin": "io:ANTH", "szi": "0.050", "entryPx": "2000.0", "unrealizedPnl": "-0.1"}}]
    asyncio.run(rt._run_periodic_reconcile())
    assert rt.inventory["io:ANTH"].entry_px == Decimal("2000.0")
    p_restored = rt._build_coin_plan("io:ANTH", now_ms)
    assert "unwind_ro" in p_restored.desired_slots
    assert p_restored.desired_slots["unwind_ro"].px >= Decimal("2000.5")
    ledger.close()


def test_v2_preflight_equity_breach_persists_even_if_fill_sync_times_out(tmp_path: Path) -> None:
    cfg_p = tmp_path / "v2.toml"
    raw = (REPO_ROOT / "config" / "hip3-mm-500-v2.toml").read_text()
    db = tmp_path / "eq_timeout.sqlite3"
    logs = tmp_path / "logs"
    raw = raw.replace('state_path = "reports/hip3_mm/live_500_v2.sqlite3"', f'state_path = "{db}"')
    raw = raw.replace('log_dir = "reports/hip3_mm"', f'log_dir = "{logs}"')
    cfg_p.write_text(raw)

    plan = load_hip3_mm_plan(cfg_p)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    now_ms = int(time.time() * 1000)
    ledger = Hip3MmLedger(db, logs)
    ledger.ensure_daily_start_equity(today, Decimal("500.0"))
    ledger.ensure_total_start_equity(Decimal("500.0"))
    ledger.set_meta_int("last_live_fill_sync_ms", now_ms - 30_000)

    info = _V2StubInfo(abstraction="disabled", io_av="489.0")

    def _timeout_fills(user: str, start_time: int) -> list[dict[str, Any]]:
        raise TimeoutError("fills timeout")

    info.user_fills_by_time = _timeout_fills  # type: ignore[method-assign]
    rt1 = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    with pytest.raises(TimeoutError):
        asyncio.run(rt1.preflight(live_mode=True))
    assert ledger.get_or_init_daily(today).halted is True
    assert ledger.is_total_halted()[0] is True

    rt2 = Hip3MmRuntime(plan=plan, info_client=_V2StubInfo(abstraction="disabled", io_av="500.0"), ledger=ledger, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
    with pytest.raises(RuntimeError, match="already halted"):
        asyncio.run(rt2.preflight(live_mode=True))
    ledger.close()


def test_v2_ws_reconnect_syncs_missed_fills_before_opening_quotes(tmp_path: Path, monkeypatch: Any) -> None:
    cfg_p = tmp_path / "v2.toml"
    raw = (REPO_ROOT / "config" / "hip3-mm-500-v2.toml").read_text()
    db = tmp_path / "ws_reconn.sqlite3"
    logs = tmp_path / "logs"
    raw = raw.replace('state_path = "reports/hip3_mm/live_500_v2.sqlite3"', f'state_path = "{db}"')
    raw = raw.replace('log_dir = "reports/hip3_mm"', f'log_dir = "{logs}"')
    cfg_p.write_text(raw)

    plan = load_hip3_mm_plan(cfg_p)
    ledger = Hip3MmLedger(db, logs)
    info = _V2StubInfo(abstraction="disabled", io_av="495.0")
    exec_cli = _StubExec()
    rt = Hip3MmRuntime(plan=plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=exec_cli, execute_live=True)

    now_ms = int(time.time() * 1000)
    ws_conn_calls = 0

    class _FakeWs:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.sent = 0

        async def __aenter__(self) -> "_FakeWs":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def send(self, msg: str) -> None:
            return None

        async def recv(self) -> str:
            self.sent += 1
            if self.idx == 1:
                if self.sent == 1:
                    # Missed fill arrives during disconnect, breaching -$10 cumulative cap
                    info.fills = [{
                        "coin": "io:ANTH", "px": "2000.0", "sz": "0.05", "side": "A",
                        "time": now_ms, "startPosition": "0.05", "dir": "Close Long",
                        "closedPnl": "-10.01", "fee": "0.0", "tid": 99501, "oid": 99501, "crossed": False,
                    }]
                    raise ConnectionError("ws dropped")
            if self.idx == 2:
                if self.sent == 1:
                    return json.dumps({
                        "channel": "bbo",
                        "data": {
                            "coin": "io:ANTH",
                            "time": now_ms + 100,
                            "bbo": [{"px": "2000.0", "sz": "1"}, {"px": "2000.2", "sz": "1"}],
                        },
                    })
                await asyncio.sleep(0.02)
                rt.stop_event.set()
            return "{}"

    def _fake_ws_connect(*args: Any, **kwargs: Any) -> _FakeWs:
        nonlocal ws_conn_calls
        ws_conn_calls += 1
        return _FakeWs(ws_conn_calls)

    monkeypatch.setattr("src.hip3_mm.engine.ws_connect", _fake_ws_connect)
    asyncio.run(rt.run(duration_secs=5))

    assert ws_conn_calls == 2
    assert ledger.is_total_halted()[0] is True
    # Must NOT have sent ANY non-reduce-only opening order after reconnect BBO!
    non_ro_opens = [w for batch in exec_cli.sent_orders for w in batch if not w["r"]]
    assert non_ro_opens == []
    ledger.close()


# ---------------------------------------------------------------------------
# V3 Scheme B: Multi-DEX (io + xyz), cross-DEX cancel partitioning, skew/decay
# ---------------------------------------------------------------------------


def test_v3_config_and_multi_dex_discovery_and_snapshot(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-v3.toml")
    assert plan.limits.allowed_dexes == ("io", "xyz")
    assert len(plan.coins) == 10
    assert any(c.coin == "xyz:KIOXIA" for c in plan.coins)
    assert any(c.coin == "io:ANTH" for c in plan.coins)
    assert all("NVDA" not in c.coin for c in plan.coins)
    assert plan.policy.inventory_skew_mult == Decimal("0")
    assert plan.policy.pause_opens_while_positioned is True
    assert plan.policy.unwind_start_spread_ratio == Decimal("0.60")
    assert plan.policy.unwind_end_spread_bps == Decimal("1.5")
    assert plan.policy.unwind_decay_secs == 180

    # Reject xyz_twin on an xyz:* coin (prevents self-gating)
    v3_txt = (REPO_ROOT / "config" / "hip3-mm-500-v3.toml").read_text()
    bad_twin = tmp_path / "bad_twin.toml"
    bad_twin.write_text(v3_txt.replace('coin = "xyz:KIOXIA"\nxyz_twin = ""', 'coin = "xyz:KIOXIA"\nxyz_twin = "xyz:KIOXIA"'))
    with pytest.raises(Hip3MmConfigError, match="xyz_twin"):
        load_hip3_mm_plan(bad_twin)

    # Reject unauthorized DEX in allowed_dexes
    bad_dex = tmp_path / "bad_dex.toml"
    bad_dex.write_text(v3_txt.replace('allowed_dexes = ["io", "xyz"]', 'allowed_dexes = ["io", "para"]'))
    with pytest.raises(LimitValidationError):
        load_hip3_mm_plan(bad_dex)

    # Minimal 2-DEX plan for discovery, snapshot order, growth-mode refresh, and unfunded classic guard
    small_cfg = tmp_path / "small_v3.toml"
    small_cfg.write_text(
        f"""
schema_version = 1
mode = "live"
environment = "mainnet"
state_path = "{(tmp_path / 'v3.sqlite3').as_posix()}"
log_dir = "{tmp_path.as_posix()}"

[[coins]]
coin = "io:DRAM"
xyz_twin = "xyz:DRAM"
base_order_notional_usd = "40"
max_coin_notional_usd = "75"
inventory_size_slope = "1.0"
grid_step_bps = "5.0"
min_grid_ticks = 2
min_half_spread_bps = "10.0"
ro_false_behind_bbo_ticks = 2
disable_during_us_rth = false

[[coins]]
coin = "xyz:KIOXIA"
xyz_twin = ""
base_order_notional_usd = "45"
max_coin_notional_usd = "80"
inventory_size_slope = "1.0"
grid_step_bps = "6.0"
min_grid_ticks = 2
min_half_spread_bps = "12.0"
ro_false_behind_bbo_ticks = 2
disable_during_us_rth = false

[policy]
min_refresh_ms = 500
open_size_reprice_threshold = "0.15"
unwind_size_reprice_threshold = "0.02"
ro_true_improve_bbo = false
inventory_skew_mult = "0.8"
unwind_start_spread_ratio = "0.60"
unwind_end_spread_bps = "1.5"
unwind_decay_secs = 180
unwind_step_bps = "1.5"
use_xyz_fair_anchor = true
pause_opens_while_positioned = true
wind_down_mins = 15
xyz_jump_window_secs = "2.0"
xyz_jump_block_bps = "2.0"
xyz_freeze_secs = "2.5"
xyz_lead_block_bps = "1.5"
vol_pause_1m_bps = "25.0"
vol_emergency_5m_bps = "180.0"
max_hold_secs = 900
slow_bleed_stop_usd = "1.2"
coin_cooldown_secs = 900
maker_fee_bps = "0.30"
taker_fee_bps = "0.90"

[risk]
allowed_dexes = ["io", "xyz"]
max_order_notional_usd = "60"
max_coin_notional_usd = "90"
max_gross_notional_usd = "300"
max_daily_loss_usd = "8"
max_total_loss_usd = "10"
max_coin_stop_loss_usd = "2.0"
target_leverage = 5
min_start_equity_usd = "300"
emergency_ioc_slippage_bps = "35.0"
min_order_notional_usd = "11.0"
require_growth_mode = true

[runtime]
reconcile_interval_secs = 15
ctx_refresh_secs = 20
quote_stale_secs = "90.0"
heartbeat_secs = "20.0"
duration_secs = 0
"""
    )
    small_plan = load_hip3_mm_plan(small_cfg)

    calls: list[tuple[str, str | None]] = []

    class _MultiDexInfo(_StubInfo):
        def __init__(self, *, abstraction: str = "unifiedAccount", xyz_av: str = "0.0", delisted_xyz: bool = False) -> None:
            super().__init__(abstraction=abstraction, spot_usdc="475.0", io_av="475.0")
            self.xyz_av = xyz_av
            self.delisted_xyz = delisted_xyz
            self.xyz_gm = "enabled"

        def perp_dexs(self) -> list[Any]:
            # xyz at idx=1 (110000), io at idx=10 (200000)
            arr: list[Any] = [None] * 11
            arr[1] = {"name": "xyz"}
            arr[10] = {"name": "io"}
            return arr

        def meta_and_asset_ctxs(self, dex: str | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            if dex == "io":
                uni = [
                    {"name": "io:OTHER", "szDecimals": 2, "maxLeverage": 10, "onlyIsolated": False, "growthMode": "enabled"},
                    {"name": "io:DRAM", "szDecimals": 2, "maxLeverage": 25, "onlyIsolated": False, "growthMode": self.growth_mode},
                ]
                return {"universe": uni}, [{} for _ in uni]
            if dex == "xyz":
                uni = [
                    {"name": "xyz:DRAM", "szDecimals": 2, "maxLeverage": 10, "onlyIsolated": True, "growthMode": "enabled"},
                    {
                        "name": "xyz:KIOXIA",
                        "szDecimals": 3,
                        "maxLeverage": 10,
                        "onlyIsolated": True,
                        "growthMode": self.xyz_gm,
                        "isDelisted": self.delisted_xyz,
                    },
                ]
                return {"universe": uni}, [{} for _ in uni]
            return {"universe": []}, []

        def frontend_open_orders(self, user: str, dex: str | None = None) -> list[dict[str, Any]]:
            calls.append(("open_orders", dex))
            if dex == "xyz":
                return [{"coin": "xyz:KIOXIA", "oid": 501, "cloid": make_cloid("xyz:KIOXIA", "bid_open", 1)}]
            return [{"coin": "io:DRAM", "oid": 502, "cloid": make_cloid("io:DRAM", "bid_open", 2)}]

        def clearinghouse_state(self, user: str, dex: str | None = None) -> dict[str, Any]:
            calls.append(("clearinghouse_state", dex))
            if dex == "xyz":
                return {
                    "marginSummary": {"accountValue": self.xyz_av},
                    "assetPositions": [{"position": {"coin": "xyz:KIOXIA", "szi": "-0.5", "entryPx": "66.5", "unrealizedPnl": "0.1"}}],
                }
            return {"marginSummary": {"accountValue": self.io_av}, "assetPositions": []}

    info = _MultiDexInfo()
    discovered = discover_coins(info, small_plan)
    assert discovered["io:DRAM"].asset == 200001
    assert discovered["xyz:KIOXIA"].asset == 110001
    assert discovered["xyz:KIOXIA"].only_isolated is True

    # Delisted coin must be rejected at startup
    info_del = _MultiDexInfo(delisted_xyz=True)
    with pytest.raises(RuntimeError, match="delisted"):
        discover_coins(info_del, small_plan)

    ledger = Hip3MmLedger(small_plan.state_path, small_plan.log_dir)
    try:
        rt = Hip3MmRuntime(plan=small_plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
        rt._init_universe()
        abstr, eq, pos, oos = rt.fetch_exchange_snapshot()
        assert abstr == "unifiedAccount"
        assert eq == Decimal("475.0")  # no double count with io_av / xyz_av
        assert set(pos.keys()) == {"xyz:KIOXIA"}
        assert len(oos) == 2
        # All open_orders calls across DEXes must precede all clearinghouse_state calls
        assert calls == [
            ("open_orders", "io"),
            ("open_orders", "xyz"),
            ("clearinghouse_state", "io"),
            ("clearinghouse_state", "xyz"),
        ]

        # Growth Mode refresh must detect loss on io even if xyz fetch fails (partial-failure isolation)
        prev_gm_ok = rt._last_growth_mode_ok_ms
        info.growth_mode = "disabled"
        orig_meta_ctxs = info.meta_and_asset_ctxs

        def _flaky_meta_ctxs(dex: str | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            if dex == "xyz":
                raise TimeoutError("xyz_meta_timeout")
            return orig_meta_ctxs(dex)

        info.meta_and_asset_ctxs = _flaky_meta_ctxs  # type: ignore[method-assign]
        lost_io = rt._refresh_growth_modes()
        assert lost_io == ["io:DRAM"]
        assert rt.coins_meta["io:DRAM"].growth_mode_enabled is False
        assert rt._last_growth_mode_ok_ms == prev_gm_ok

        # Restore meta_and_asset_ctxs and verify xyz Growth Mode loss detection too
        info.meta_and_asset_ctxs = orig_meta_ctxs  # type: ignore[method-assign]
        info.growth_mode = "enabled"
        info.xyz_gm = "disabled"
        lost = rt._refresh_growth_modes()
        assert lost == ["xyz:KIOXIA"]
        assert rt.coins_meta["xyz:KIOXIA"].growth_mode_enabled is False
        assert rt.coins_meta["io:DRAM"].growth_mode_enabled is True

        # Non-unified multi-DEX preflight must refuse BEFORE latching any false equity loss!
        ledger.ensure_total_start_equity(Decimal("500.0"))
        info_classic = _MultiDexInfo(abstraction="disabled", xyz_av="0.0")
        info_classic.io_av = "0.0"
        rt_classic = Hip3MmRuntime(plan=small_plan, info_client=info_classic, ledger=ledger, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
        with pytest.raises(RuntimeError, match="multi-DEX quoting requires 'unifiedAccount'"):
            asyncio.run(rt_classic.preflight(live_mode=True, allow_positions=True))
        assert ledger.is_total_halted()[0] is False

        # Mid-session abstraction flip away from unifiedAccount halts opens cleanly without false equity halt
        # AND still reconciles exchange positions (does not skip fill/order/position recovery!)
        info_flip = _MultiDexInfo(abstraction="disabled", xyz_av="250.0")
        info_flip.io_av = "250.0"
        exec_flip = _StubExec()
        rt_flip = Hip3MmRuntime(plan=small_plan, info_client=info_flip, ledger=ledger, account_address="0xabc", exec_client=exec_flip, execute_live=True)
        rt_flip._init_universe()
        asyncio.run(rt_flip._run_periodic_reconcile())
        assert ledger.is_total_halted()[0] is False
        today = utc_day_from_ms(int(time.time() * 1000))
        assert ledger.get_or_init_daily(today).halted is True
        assert "unsupported_multi_dex_abstraction" in (ledger.get_or_init_daily(today).halt_reason or "")
        assert rt_flip.inventory["xyz:KIOXIA"].szi == Decimal("-0.5")
        # Orphan MM orders on both io and xyz were canceled despite unsupported abstraction
        canceled_oids = {oid for batch in exec_flip.sent_cancels for _, oid in batch}
        assert canceled_oids == {501, 502}

        # Mid-session abstraction flip + downstream DEX timeout MUST still halt opens immediately
        db3 = tmp_path / "v3_flip_timeout.sqlite3"
        ledger3 = Hip3MmLedger(db3, tmp_path)
        try:
            info_ft = _MultiDexInfo(abstraction="disabled", xyz_av="250.0")
            orig_ch_ft = info_ft.clearinghouse_state

            def _timeout_xyz_ft(user: str, dex: str | None = None) -> dict[str, Any]:
                if dex == "xyz":
                    raise TimeoutError("xyz_ch_timeout")
                return orig_ch_ft(user, dex)

            info_ft.clearinghouse_state = _timeout_xyz_ft  # type: ignore[method-assign]
            rt_ft = Hip3MmRuntime(plan=small_plan, info_client=info_ft, ledger=ledger3, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
            rt_ft._init_universe()
            asyncio.run(rt_ft._run_periodic_reconcile())
            assert ledger3.get_or_init_daily(today).halted is True
            assert "unsupported_multi_dex_abstraction" in (ledger3.get_or_init_daily(today).halt_reason or "")
        finally:
            ledger3.close()

        # Unified account: spot USDC drawdown breach MUST still fire even if xyz clearinghouse_state times out
        db2 = tmp_path / "v3_timeout.sqlite3"
        ledger2 = Hip3MmLedger(db2, tmp_path)
        try:
            ledger2.ensure_total_start_equity(Decimal("500.0"))
            ledger2.ensure_daily_start_equity(today, Decimal("500.0"))
            info_to = _MultiDexInfo(abstraction="unifiedAccount")
            info_to.spot_usdc = "485.0"  # -$15 breach against $8 daily / $10 total caps
            orig_ch = info_to.clearinghouse_state

            def _timeout_xyz_ch(user: str, dex: str | None = None) -> dict[str, Any]:
                if dex == "xyz":
                    raise TimeoutError("xyz_ch_timeout")
                return orig_ch(user, dex)

            info_to.clearinghouse_state = _timeout_xyz_ch  # type: ignore[method-assign]
            rt_to = Hip3MmRuntime(plan=small_plan, info_client=info_to, ledger=ledger2, account_address="0xabc", exec_client=_StubExec(), execute_live=True)
            rt_to._init_universe()
            asyncio.run(rt_to._run_periodic_reconcile())
            assert ledger2.get_or_init_daily(today).halted is True
            assert ledger2.is_total_halted()[0] is True
        finally:
            ledger2.close()
    finally:
        ledger.close()


def test_v3_ws_exec_cross_dex_cancel_partitioning() -> None:
    exec_cli = WsMmExecClient(TEST_PK)
    sent_actions: list[dict[str, Any]] = []

    async def _fake_send_cancel(action: dict[str, Any], count: int) -> CancelBatchOutcome:
        sent_actions.append(action)
        items = action["cancels"]
        # Simulate failure on xyz bucket (110xxx) while io bucket (200xxx) succeeds
        first_asset = items[0].get("a", items[0].get("asset"))
        if first_asset >= 110000 and first_asset < 120000:
            raise ConnectionError("xyz_timeout")
        return CancelBatchOutcome(
            ok=True,
            top_status="ok",
            ack_ms=4.5,
            statuses=tuple(CancelItemStatus(True, "success") for _ in range(count)),
            raw_statuses=tuple("success" for _ in range(count)),
            error=None,
        )

    exec_cli._send_cancel_action = _fake_send_cancel  # type: ignore[method-assign]

    # Interleaved io (200xxx) and xyz (110xxx) cancels
    out = asyncio.run(exec_cli.cancel_orders([(200001, 11), (110005, 22), (200002, 33)]))
    assert len(sent_actions) == 2
    assert sent_actions[0]["cancels"] == [{"a": 200001, "o": 11}, {"a": 200002, "o": 33}]
    assert sent_actions[1]["cancels"] == [{"a": 110005, "o": 22}]
    assert out.ok is False
    # Exact input-index preservation with partial-success evidence
    assert out.statuses[0].ok is True
    assert out.statuses[1].ok is False
    assert "xyz_timeout" in (out.statuses[1].error or "")
    assert out.statuses[2].ok is True

    # Also verify cancel_by_cloid partitioning AND concurrent dispatch (bucket 2 dispatches before bucket 1 ACKs)
    sent_actions.clear()
    bucket2_started = asyncio.Event()

    async def _concurrent_send_cancel(action: dict[str, Any], count: int) -> CancelBatchOutcome:
        sent_actions.append(action)
        items = action["cancels"]
        first_asset = items[0].get("a", items[0].get("asset"))
        if first_asset >= 110000 and first_asset < 120000:
            # Hold bucket 1 until bucket 2 has already been dispatched!
            await asyncio.wait_for(bucket2_started.wait(), timeout=1.0)
            raise ConnectionError("xyz_timeout")
        bucket2_started.set()
        return CancelBatchOutcome(
            ok=True,
            top_status="ok",
            ack_ms=4.5,
            statuses=tuple(CancelItemStatus(True, "success") for _ in range(count)),
            raw_statuses=tuple("success" for _ in range(count)),
            error=None,
        )

    exec_cli._send_cancel_action = _concurrent_send_cancel  # type: ignore[method-assign]
    cl_out = asyncio.run(
        exec_cli.cancel_by_cloid([(110005, "0x" + "1" * 32), (200001, "0x" + "2" * 32)])
    )
    assert len(sent_actions) == 2
    assert cl_out.statuses[0].ok is False
    assert cl_out.statuses[1].ok is True


def test_v3_skewed_open_and_step_decay_unwind_with_solo_bbo_guard() -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-v3.toml")
    net_cfg = next(c for c in plan.coins if c.coin == "xyz:NET")
    anth_cfg = next(c for c in plan.coins if c.coin == "io:ANTH")
    net_meta = CoinMeta(
        coin="xyz:NET",
        asset=110020,
        sz_decimals=2,
        only_isolated=True,
        max_leverage=10,
        growth_mode_enabled=True,
        xyz_twin="",
    )
    anth_meta = _make_anth_meta()

    # 1. Inventory skew widens only the risk-increasing side while preserving opposite-side spread
    bbo_anth = BboQuote("io:ANTH", 1000, 1000, Decimal("2200.0"), Decimal("1"), Decimal("2200.2"), Decimal("1"))
    flat_q = compute_grid_open_quotes(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_anth,
        inventory=CoinInventory(),
        portfolio_gross_usd=Decimal("0"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
        inventory_skew_mult=Decimal("0.8"),
    )
    # Partial long ($30.8 of $80 max) skews bid_open a full grid step lower, leaves ask_open unchanged
    long_inv = CoinInventory(szi=Decimal("0.014"), entry_px=Decimal("2200.0"), opened_ms=1000)
    skew_q = compute_grid_open_quotes(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_anth,
        inventory=long_inv,
        portfolio_gross_usd=Decimal("31"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
        inventory_skew_mult=Decimal("0.8"),
    )
    assert skew_q["bid_open"].px < flat_q["bid_open"].px
    assert skew_q["ask_open"].px == flat_q["ask_open"].px

    # Symmetric short skew widens ask_open higher while preserving bid_open
    short_inv = CoinInventory(szi=Decimal("-0.014"), entry_px=Decimal("2200.0"), opened_ms=1000)
    skew_short = compute_grid_open_quotes(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_anth,
        inventory=short_inv,
        portfolio_gross_usd=Decimal("31"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
        inventory_skew_mult=Decimal("0.8"),
    )
    assert skew_short["ask_open"].px > flat_q["ask_open"].px
    assert skew_short["bid_open"].px == flat_q["bid_open"].px

    # 2. Smooth step-quantized decay unwind on tight io:ANTH book (no 150s cliff, joins BBO at >=180s)
    t0 = 1_000_000
    inv_long = CoinInventory(szi=Decimal("0.020"), entry_px=Decimal("2198.0"), opened_ms=t0)
    u_t0 = compute_unwind_quote(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_anth,
        inventory=inv_long,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 1_000,
        unwind_start_spread_ratio=Decimal("0.60"),
        unwind_end_spread_bps=Decimal("1.5"),
        unwind_decay_secs=180,
        unwind_step_bps=Decimal("1.5"),
    )
    assert u_t0 is not None and not u_t0.is_buy
    # Starts ~4.5bp above mid (well above BBO ask 2200.2, capturing fatter upside!)
    assert u_t0.px > Decimal("2200.6")

    # Small 2-second elapsed advance stays sticky on the same coarse rung (no 1-tick micro-churn)
    u_t3 = compute_unwind_quote(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_anth,
        inventory=inv_long,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 3_000,
        unwind_start_spread_ratio=Decimal("0.60"),
        unwind_end_spread_bps=Decimal("1.5"),
        unwind_decay_secs=180,
        unwind_step_bps=Decimal("1.5"),
    )
    assert u_t3 is not None and u_t3.px == u_t0.px

    # Midway decay (120s) steps strictly closer than t0
    u_mid = compute_unwind_quote(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_anth,
        inventory=inv_long,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 120_000,
        unwind_start_spread_ratio=Decimal("0.60"),
        unwind_end_spread_bps=Decimal("1.5"),
        unwind_decay_secs=180,
        unwind_step_bps=Decimal("1.5"),
    )
    assert u_mid is not None and Decimal("2200.2") <= u_mid.px < u_t0.px

    # After full decay (185s), joins tight BBO ask 2200.2
    u_done = compute_unwind_quote(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_anth,
        inventory=inv_long,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 185_000,
        unwind_start_spread_ratio=Decimal("0.60"),
        unwind_end_spread_bps=Decimal("1.5"),
        unwind_decay_secs=180,
        unwind_step_bps=Decimal("1.5"),
    )
    assert u_done is not None and u_done.px == Decimal("2200.2")

    # Wind-down forces immediate BBO ask even at t=1s
    u_wd = compute_unwind_quote(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_anth,
        inventory=inv_long,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 1_000,
        unwind_start_spread_ratio=Decimal("0.60"),
        unwind_end_spread_bps=Decimal("1.5"),
        unwind_decay_secs=180,
        unwind_step_bps=Decimal("1.5"),
        force_bbo_unwind=True,
    )
    assert u_wd is not None and u_wd.px == Decimal("2200.2")

    # 3. Solo-BBO anti-self-penny guard on a wide 21bp book (xyz:NET 379.00 / 379.80)
    bbo_wide = BboQuote("xyz:NET", t0, t0, Decimal("379.00"), Decimal("5.0"), Decimal("379.80"), Decimal("5.0"))
    inv_short = CoinInventory(szi=Decimal("-0.10"), entry_px=Decimal("379.90"), opened_ms=t0)
    u_wide_0 = compute_unwind_quote(
        coin_meta=net_meta,
        coin_cfg=net_cfg,
        bbo=bbo_wide,
        inventory=inv_short,
        existing_unwind=None,
        ro_true_improve_bbo=False,
        now_ms=t0 + 1_000,
        unwind_start_spread_ratio=Decimal("0.60"),
        unwind_end_spread_bps=Decimal("1.5"),
        unwind_decay_secs=180,
        unwind_step_bps=Decimal("1.5"),
    )
    assert u_wide_0 is not None and u_wide_0.is_buy
    # Steps inside wide 379.00/379.80 spread at ~mid - 7.5bp while strictly < ask 379.80
    assert Decimal("379.00") < u_wide_0.px < Decimal("379.40")

    # Now our own order becomes the solo top Bid on the exchange; mid shifts upward,
    # and even as decay progresses, solo-BBO guard MUST hold our bid stationary (no self-pennying!).
    resting_u = RestingOrder(
        slot="unwind_ro",
        oid=777,
        cloid="0xa10c" + "0" * 28,
        is_buy=True,
        px=u_wide_0.px,
        sz=Decimal("0.10"),
        reduce_only=True,
        placed_ms=t0 + 1_000,
    )
    bbo_after_self = BboQuote("xyz:NET", t0 + 60_000, t0 + 60_000, u_wide_0.px, Decimal("0.10"), Decimal("379.80"), Decimal("5.0"))
    u_wide_hold = compute_unwind_quote(
        coin_meta=net_meta,
        coin_cfg=net_cfg,
        bbo=bbo_after_self,
        inventory=inv_short,
        existing_unwind=resting_u,
        ro_true_improve_bbo=False,
        now_ms=t0 + 190_000,
        unwind_start_spread_ratio=Decimal("0.60"),
        unwind_end_spread_bps=Decimal("1.5"),
        unwind_decay_secs=180,
        unwind_step_bps=Decimal("1.5"),
    )
    assert u_wide_hold is not None and u_wide_hold.px == u_wide_0.px

    # 4. Stale xyz_bbo MUST NOT anchor unwind_ro in evaluate_coin_quotes (falls back to local io mid)
    dram_cfg = next(c for c in plan.coins if c.coin == "io:DRAM")
    dram_meta = CoinMeta(
        coin="io:DRAM",
        asset=200009,
        sz_decimals=2,
        only_isolated=False,
        max_leverage=25,
        growth_mode_enabled=True,
        xyz_twin="xyz:DRAM",
    )
    now_active_ms = int(datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc).timestamp() * 1000)
    bbo_dram = BboQuote("io:DRAM", now_active_ms, now_active_ms, Decimal("99.99"), Decimal("10"), Decimal("100.01"), Decimal("10"))
    stale_xyz = BboQuote(
        "xyz:DRAM",
        now_active_ms - 100_000,
        now_active_ms - 100_000,
        Decimal("109.99"),
        Decimal("10"),
        Decimal("110.01"),
        Decimal("10"),
    )
    dram_inv = CoinInventory(szi=Decimal("0.40"), entry_px=Decimal("100.00"), opened_ms=now_active_ms - 30_000)
    plan_stale_xyz = evaluate_coin_quotes(
        coin_meta=dram_meta,
        coin_cfg=dram_cfg,
        bbo=bbo_dram,
        xyz_bbo=stale_xyz,
        inventory=dram_inv,
        existing_orders={},
        portfolio_gross_usd=Decimal("40"),
        io_mid_hist=(),
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=90_000,
        now_ms=now_active_ms,
        now_utc=datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc),
        halted=False,
    )
    assert "unwind_ro" in plan_stale_xyz.desired_slots
    assert Decimal("100.01") <= plan_stale_xyz.desired_slots["unwind_ro"].px < Decimal("101.00")

    # 4b. Delayed WS frame with fresh local_ms but stale exchange l1_ms MUST also fall back to local mid
    delayed_xyz = BboQuote(
        "xyz:DRAM",
        now_active_ms - 100_000,
        now_active_ms,
        Decimal("109.99"),
        Decimal("10"),
        Decimal("110.01"),
        Decimal("10"),
    )
    plan_delayed_xyz = evaluate_coin_quotes(
        coin_meta=dram_meta,
        coin_cfg=dram_cfg,
        bbo=bbo_dram,
        xyz_bbo=delayed_xyz,
        inventory=dram_inv,
        existing_orders={},
        portfolio_gross_usd=Decimal("40"),
        io_mid_hist=(),
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=90_000,
        now_ms=now_active_ms,
        now_utc=datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc),
        halted=False,
    )
    assert "unwind_ro" in plan_delayed_xyz.desired_slots
    assert Decimal("100.01") <= plan_delayed_xyz.desired_slots["unwind_ro"].px < Decimal("101.00")

    # 5. End-to-end inventory_skew_mult through evaluate_coin_quotes when pause_opens_while_positioned=False
    from dataclasses import replace

    skew_policy = replace(plan.policy, pause_opens_while_positioned=False, inventory_skew_mult=Decimal("0.8"))
    bbo_anth_live = BboQuote("io:ANTH", now_active_ms, now_active_ms, Decimal("2200.0"), Decimal("1"), Decimal("2200.2"), Decimal("1"))
    ev_flat = evaluate_coin_quotes(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_anth_live,
        xyz_bbo=None,
        inventory=CoinInventory(),
        existing_orders={},
        portfolio_gross_usd=Decimal("0"),
        io_mid_hist=(),
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=skew_policy,
        quote_stale_ms=90_000,
        now_ms=now_active_ms,
        now_utc=datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc),
        halted=False,
    )
    ev_long = evaluate_coin_quotes(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_anth_live,
        xyz_bbo=None,
        inventory=CoinInventory(szi=Decimal("0.014"), entry_px=Decimal("2200.0"), opened_ms=now_active_ms),
        existing_orders={},
        portfolio_gross_usd=Decimal("31"),
        io_mid_hist=(),
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=skew_policy,
        quote_stale_ms=90_000,
        now_ms=now_active_ms,
        now_utc=datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc),
        halted=False,
    )
    assert ev_long.desired_slots["bid_open"].px < ev_flat.desired_slots["bid_open"].px
    assert ev_long.desired_slots["ask_open"].px == ev_flat.desired_slots["ask_open"].px


# ---------------------------------------------------------------------------
# V3.1: Quota efficiency, asymmetric hysteresis, vol cooldown & rate-limit guard
# ---------------------------------------------------------------------------


def test_v3_1_sticky_open_deadband_and_asymmetric_chase_refresh(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-v3.toml")
    assert plan.policy.open_reprice_deadband_ratio == Decimal("0.40")
    assert plan.policy.open_chase_refresh_ms == 20000
    assert plan.policy.unwind_refresh_ms == 5000
    assert plan.policy.unwind_step_bps == Decimal("3.0")
    assert plan.policy.vol_pause_cooldown_secs == Decimal("15.0")
    assert plan.policy.min_rate_limit_headroom == 300
    assert plan.limits.max_gross_notional_usd == Decimal("1000")
    assert any(c.coin == "xyz:SMH" for c in plan.coins)
    assert all(c.coin != "xyz:MINIMAX" for c in plan.coins)

    # Invalid open_reprice_deadband_ratio >= 1 must fail fast
    bad_cfg = tmp_path / "bad_deadband.toml"
    bad_cfg.write_text(
        (REPO_ROOT / "config" / "hip3-mm-500-v3.toml")
        .read_text()
        .replace('open_reprice_deadband_ratio = "0.40"', 'open_reprice_deadband_ratio = "1.0"')
    )
    with pytest.raises(Hip3MmConfigError):
        load_hip3_mm_plan(bad_cfg)

    kioxia_cfg = next(c for c in plan.coins if c.coin == "xyz:KIOXIA")
    kioxia_meta = CoinMeta("xyz:KIOXIA", 110050, 2, True, 10, True, "")

    # Initial quote at mid=100.00 (min_half_spread=12bp -> raw bid=99.88, raw ask=100.12; step=0.06)
    bbo0 = BboQuote("xyz:KIOXIA", 10_000, 10_000, Decimal("99.99"), Decimal("10"), Decimal("100.01"), Decimal("10"))
    q0 = compute_grid_open_quotes(
        coin_meta=kioxia_meta,
        coin_cfg=kioxia_cfg,
        bbo=bbo0,
        inventory=CoinInventory(),
        portfolio_gross_usd=Decimal("0"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
        open_reprice_deadband_ratio=Decimal("0.30"),
    )
    bid0 = q0["bid_open"]
    ask0 = q0["ask_open"]
    existing = {
        "bid_open": RestingOrder("bid_open", 101, "0xa10c1", True, bid0.px, bid0.sz, False, 10_000),
        "ask_open": RestingOrder("ask_open", 102, "0xa10c2", False, ask0.px, ask0.sz, False, 10_000),
    }

    # 1. Small 1-rung boundary oscillation (mid +0.02 / -0.02): existing quotes stay glued (zero churn)
    for delta in (Decimal("0.02"), Decimal("-0.02")):
        bbo_jit = BboQuote(
            "xyz:KIOXIA",
            11_000,
            11_000,
            Decimal("99.99") + delta,
            Decimal("10"),
            Decimal("100.01") + delta,
            Decimal("10"),
        )
        q_jit = compute_grid_open_quotes(
            coin_meta=kioxia_meta,
            coin_cfg=kioxia_cfg,
            bbo=bbo_jit,
            inventory=CoinInventory(),
            portfolio_gross_usd=Decimal("0"),
            max_gross_notional_usd=plan.limits.max_gross_notional_usd,
            min_order_notional_usd=plan.limits.min_order_notional_usd,
            existing_orders=existing,
            open_reprice_deadband_ratio=Decimal("0.30"),
        )
        assert q_jit["bid_open"].px == bid0.px
        assert q_jit["ask_open"].px == ask0.px

    # 2. Adverse move toward bid (mid drops so half-spread < 70% of 12bp = 8.4bp): bid MUST retreat
    bbo_drop = BboQuote("xyz:KIOXIA", 12_000, 12_000, Decimal("99.91"), Decimal("10"), Decimal("99.93"), Decimal("10"))
    q_drop = compute_grid_open_quotes(
        coin_meta=kioxia_meta,
        coin_cfg=kioxia_cfg,
        bbo=bbo_drop,
        inventory=CoinInventory(),
        portfolio_gross_usd=Decimal("0"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
        existing_orders=existing,
        open_reprice_deadband_ratio=Decimal("0.30"),
    )
    assert q_drop["bid_open"].px < bid0.px

    # 3. Portfolio gross headroom tightening STILL shrinks size even when px stays sticky
    q_tight = compute_grid_open_quotes(
        coin_meta=kioxia_meta,
        coin_cfg=kioxia_cfg,
        bbo=bbo0,
        inventory=CoinInventory(),
        portfolio_gross_usd=Decimal("580"),
        max_gross_notional_usd=Decimal("600"),
        min_order_notional_usd=plan.limits.min_order_notional_usd,
        existing_orders=existing,
        open_reprice_deadband_ratio=Decimal("0.30"),
    )
    assert q_tight["bid_open"].px == bid0.px
    assert q_tight["bid_open"].sz * q_tight["bid_open"].px <= Decimal("20.5")

    # 4. Asymmetric refresh in needs_order_replace:
    rest_bid = RestingOrder("bid_open", 201, "0xa10c1", True, Decimal("99.84"), Decimal("0.45"), False, 10_000)
    # 4a. Adverse outward retreat (99.84 -> 99.78): allowed at min_refresh_ms (500ms)
    des_retreat = DesiredQuote("bid_open", True, Decimal("99.78"), Decimal("0.45"), False)
    assert needs_order_replace(
        desired=des_retreat,
        resting=rest_bid,
        now_ms=10_400,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.15"),
        open_chase_refresh_ms=5000,
    ) == (False, False)
    assert needs_order_replace(
        desired=des_retreat,
        resting=rest_bid,
        now_ms=10_600,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.15"),
        open_chase_refresh_ms=5000,
    ) == (True, True)

    # 4b. Benign inward chase (99.84 -> 99.96): waits open_chase_refresh_ms (5000ms)
    des_chase = DesiredQuote("bid_open", True, Decimal("99.96"), Decimal("0.45"), False)
    assert needs_order_replace(
        desired=des_chase,
        resting=rest_bid,
        now_ms=13_000,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.15"),
        open_chase_refresh_ms=5000,
    ) == (False, False)
    assert needs_order_replace(
        desired=des_chase,
        resting=rest_bid,
        now_ms=15_100,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.15"),
        open_chase_refresh_ms=5000,
    ) == (True, True)

    # 4b2. Risk-reducing size cut at unchanged price MUST use min_refresh_ms (500ms), not 5000ms chase cooldown
    des_shrink = DesiredQuote("bid_open", True, Decimal("99.84"), Decimal("0.20"), False)
    assert needs_order_replace(
        desired=des_shrink,
        resting=rest_bid,
        now_ms=11_000,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.15"),
        open_chase_refresh_ms=5000,
    ) == (True, True)

    # 4b3. Post-cancel adverse replacement (resting=None after 1.1s) MUST place at min_refresh_ms (500ms)
    assert needs_order_replace(
        desired=des_retreat,
        resting=None,
        now_ms=11_100,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.15"),
        last_attempt_ms=10_000,
        open_chase_refresh_ms=5000,
    ) == (True, False)

    # 4c. Failed unwind_ro placement (resting=None) respects min_refresh_ms retry cooldown
    des_unwind = DesiredQuote("unwind_ro", False, Decimal("100.05"), Decimal("0.45"), True)
    assert needs_order_replace(
        desired=des_unwind,
        resting=None,
        now_ms=10_200,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.02"),
        last_attempt_ms=10_000,
        open_chase_refresh_ms=5000,
    ) == (False, False)
    assert needs_order_replace(
        desired=des_unwind,
        resting=None,
        now_ms=10_550,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.02"),
        last_attempt_ms=10_000,
        open_chase_refresh_ms=5000,
    ) == (True, False)
    # Brand-new position with cleared last_attempt_ms=None places in 0ms
    assert needs_order_replace(
        desired=des_unwind,
        resting=None,
        now_ms=10_000,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.02"),
        last_attempt_ms=None,
        open_chase_refresh_ms=5000,
    ) == (True, False)


def test_v3_1_vol_pause_cooldown_and_quiet_book_rest_refresh(tmp_path: Path) -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-v3.toml")
    anth_cfg = next(c for c in plan.coins if c.coin == "io:ANTH")
    anth_meta = CoinMeta("io:ANTH", 200010, 3, False, 15, True, "")
    now_utc = datetime(2026, 12, 5, 5, 0, tzinfo=timezone.utc)
    t0 = 1_796_446_800_000

    # 1. 1m range >= 25bp latches 15s vol_pause_cooldown
    bbo_high = BboQuote("io:ANTH", t0, t0, Decimal("2206.0"), Decimal("1"), Decimal("2206.4"), Decimal("1"))
    hist_spike = [(t0 - 10_000, Decimal("2200.0")), (t0, Decimal("2206.2"))]  # ~28.1bp
    p1 = evaluate_coin_quotes(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_high,
        xyz_bbo=None,
        inventory=CoinInventory(),
        existing_orders={},
        portfolio_gross_usd=Decimal("0"),
        io_mid_hist=hist_spike,
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=90_000,
        now_ms=t0,
        now_utc=now_utc,
        halted=False,
    )
    assert p1.suppress_open_reason == "vol_1m_pause"
    assert p1.new_vol_freeze_until_ms == t0 + 15_000
    assert p1.desired_slots == {}

    # 2. 2s later, 1m range drops below 25bp, but vol_pause_cooldown STILL holds opens suppressed (no flapping!)
    t1 = t0 + 2_000
    bbo_calm = BboQuote("io:ANTH", t1, t1, Decimal("2200.0"), Decimal("1"), Decimal("2200.2"), Decimal("1"))
    p2 = evaluate_coin_quotes(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_calm,
        xyz_bbo=None,
        inventory=CoinInventory(),
        existing_orders={},
        portfolio_gross_usd=Decimal("0"),
        io_mid_hist=[(t1 - 1000, Decimal("2200.0")), (t1, Decimal("2200.1"))],
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=90_000,
        now_ms=t1,
        now_utc=now_utc,
        halted=False,
        vol_freeze_until_ms=p1.new_vol_freeze_until_ms,
    )
    assert p2.suppress_open_reason == "vol_pause_cooldown"
    assert p2.desired_slots == {}
    assert p2.new_vol_freeze_until_ms == t0 + 15_000

    # 3. After cooldown expires (t0 + 16s), opens resume cleanly and freeze clears
    t2 = t0 + 16_000
    bbo_after = BboQuote("io:ANTH", t2, t2, Decimal("2200.0"), Decimal("1"), Decimal("2200.2"), Decimal("1"))
    p3 = evaluate_coin_quotes(
        coin_meta=anth_meta,
        coin_cfg=anth_cfg,
        bbo=bbo_after,
        xyz_bbo=None,
        inventory=CoinInventory(),
        existing_orders={},
        portfolio_gross_usd=Decimal("0"),
        io_mid_hist=[(t2 - 1000, Decimal("2200.0")), (t2, Decimal("2200.1"))],
        xyz_mid_hist=(),
        xyz_freeze_until_ms=None,
        coin_cooldown_until_ms=None,
        growth_mode_lost_ms=None,
        blackout_windows=plan.blackout_windows,
        limits=plan.limits,
        policy=plan.policy,
        quote_stale_ms=90_000,
        now_ms=t2,
        now_utc=now_utc,
        halted=False,
        vol_freeze_until_ms=p2.new_vol_freeze_until_ms,
    )
    assert p3.suppress_open_reason is None
    assert p3.new_vol_freeze_until_ms is None
    assert "bid_open" in p3.desired_slots and "ask_open" in p3.desired_slots

    # 4. Quiet connected coin in _expiry_loop refreshes via zero-quota REST l2Book without canceling orders
    cfg_path = tmp_path / "quiet.toml"
    cfg_path.write_text(
        (REPO_ROOT / "config" / "hip3-mm-500-live.toml")
        .read_text()
        .replace('quote_stale_secs = "10.0"', 'quote_stale_secs = "30.0"')
    )
    q_plan = load_hip3_mm_plan(cfg_path)
    info = _StubInfo(spot_usdc="500.0")
    info.l2_books["io:ANTH"] = ("2078.4", "2078.6")
    ledger = Hip3MmLedger(tmp_path / "quiet.sqlite3", tmp_path)
    ex = _StubExec("0xabc")
    rt = Hip3MmRuntime(plan=q_plan, info_client=info, ledger=ledger, account_address="0xabc", exec_client=ex, execute_live=True)
    rt._init_universe()
    rt.md_bbo_count = 1
    now_live_ms = int(time.time() * 1000)
    # Seed resting open order and an aging (22s > 0.7 * 30s) quote on a healthy WS coin
    rt.quotes["io:ANTH"] = BboQuote("io:ANTH", now_live_ms - 22_000, now_live_ms - 22_000, Decimal("2078.4"), Decimal("10"), Decimal("2078.6"), Decimal("10"))
    rt.resting_orders["io:ANTH"]["bid_open"] = RestingOrder("bid_open", 701, "0xa10c1", True, Decimal("2070.0"), Decimal("0.02"), False, now_live_ms - 25_000)

    async def _run_one_expiry() -> None:
        orig_sleep = rt._sleep_or_stop
        calls = 0

        async def _once(_secs: float) -> None:
            nonlocal calls
            calls += 1
            if calls >= 2:
                rt.stop_event.set()
            await asyncio.sleep(0)

        rt._sleep_or_stop = _once  # type: ignore[method-assign]
        try:
            await rt._expiry_loop()
            if rt.in_flight_tasks:
                await asyncio.gather(*list(rt.in_flight_tasks), return_exceptions=True)
        finally:
            rt._sleep_or_stop = orig_sleep  # type: ignore[method-assign]

    asyncio.run(_run_one_expiry())
    assert "io:ANTH" in info.l2_calls
    assert (int(time.time() * 1000) - rt.quotes["io:ANTH"].local_ms) < 5_000
    assert ex.sent_cancels == []

    # 5. Stale/aging REST l2Book (l1_ms 20s, 100s old, or missing time) MUST NOT overwrite self.quotes
    now_t = int(time.time() * 1000)
    orig_q = BboQuote("io:ANTH", now_t - 22_000, now_t - 22_000, Decimal("2078.4"), Decimal("10"), Decimal("2078.6"), Decimal("10"))
    rt.quotes["io:ANTH"] = orig_q
    orig_l2 = info.l2_book
    bad_books = [
        {"time": now_t - 100_000, "levels": [[{"px": "2050.0", "sz": "10"}], [{"px": "2050.2", "sz": "10"}]]},
        {"time": now_t - 20_000, "levels": [[{"px": "2050.0", "sz": "10"}], [{"px": "2050.2", "sz": "10"}]]},
        {"levels": [[{"px": "2050.0", "sz": "10"}], [{"px": "2050.2", "sz": "10"}]]},
    ]
    for bad_bk in bad_books:
        info.l2_book = lambda coin, _bk=bad_bk: _bk  # type: ignore[method-assign]

        async def _run_stale_rest() -> None:
            rt._spawn_quiet_bbo_refresh("io:ANTH", "io:ANTH", orig_q.local_ms, (orig_q.bid_px, orig_q.ask_px), 30_000)
            if rt.in_flight_tasks:
                await asyncio.gather(*list(rt.in_flight_tasks), return_exceptions=True)

        asyncio.run(_run_stale_rest())
        assert rt.quotes["io:ANTH"] == orig_q
    info.l2_book = orig_l2  # type: ignore[method-assign]
    ledger.close()


def test_v3_1_rate_limit_preflight_reactive_trip_and_reconcile_recovery(tmp_path: Path) -> None:
    assert is_rate_limit_error("Too many cumulative requests sent (33888 > 31860)") is True
    assert is_rate_limit_error("Post only order would have immediately matched") is False
    parsed_rl = parse_user_rate_limit(
        {"cumVlm": "21861.42", "nRequestsUsed": 33888, "nRequestsCap": 31861, "nRequestsSurplus": 0}
    )
    assert parsed_rl.headroom == -2027
    # Positive nRequestsSurplus adds to headroom; missing usage counter MUST raise ValueError
    parsed_surplus = parse_user_rate_limit(
        {"cumVlm": "0", "nRequestsUsed": 0, "nRequestsCap": 10000, "nRequestsSurplus": 500}
    )
    assert parsed_surplus.headroom == 10500
    with pytest.raises(ValueError, match="missing counters"):
        parse_user_rate_limit({"nRequestsCap": 10000})

    cfg_path = tmp_path / "rl_v3.toml"
    cfg_path.write_text(
        (REPO_ROOT / "config" / "hip3-mm-500-live.toml")
        .read_text()
        .replace("[policy]", '[policy]\nmin_rate_limit_headroom = 300\nopen_chase_refresh_ms = 5000')
    )
    plan = load_hip3_mm_plan(cfg_path)

    # 1. Preflight MUST refuse live start BEFORE exec_client.connect() / updateLeverage when headroom < floor + lev updates
    info_low = _StubInfo(spot_usdc="500.0")
    info_low.rl_used = 33_888
    info_low.rl_cap = 31_861
    ledger1 = Hip3MmLedger(tmp_path / "rl1.sqlite3", tmp_path)
    ex1 = _StubExec("0xabc")
    rt1 = Hip3MmRuntime(plan=plan, info_client=info_low, ledger=ledger1, account_address="0xabc", exec_client=ex1, execute_live=True)
    with pytest.raises(RuntimeError, match="request headroom -2027 < 300"):
        asyncio.run(rt1.preflight(live_mode=True))
    assert ex1.connected is False
    assert ex1.leverage_updates == []
    # Also refuse when headroom == 300 but 3 coins require updateLeverage (need >= 303)
    info_edge = _StubInfo(spot_usdc="500.0")
    info_edge.rl_used = 9_700
    info_edge.rl_cap = 10_000
    info_edge.active_asset_data = lambda u, c: {"leverage": {"type": "cross", "value": 3}}  # type: ignore[method-assign]
    rt1b = Hip3MmRuntime(plan=plan, info_client=info_edge, ledger=ledger1, account_address="0xabc", exec_client=ex1, execute_live=True)
    with pytest.raises(RuntimeError, match="request headroom 300 < 303"):
        asyncio.run(rt1b.preflight(live_mode=True))
    assert ex1.connected is False
    # Flatten preflight MUST still succeed even when over cap!
    asyncio.run(rt1.preflight(live_mode=True, allow_positions=True, for_flatten=True))
    assert ex1.connected is True
    ledger1.close()

    # 2. Reactive trip on "Too many cumulative requests sent" + proactive reconcile hysteresis recovery
    info_ok = _StubInfo(spot_usdc="500.0")
    info_ok.rl_used = 100
    info_ok.rl_cap = 10_000
    ledger2 = Hip3MmLedger(tmp_path / "rl2.sqlite3", tmp_path)
    ex2 = _StubExec("0xabc")
    rt2 = Hip3MmRuntime(plan=plan, info_client=info_ok, ledger=ledger2, account_address="0xabc", exec_client=ex2, execute_live=True)
    asyncio.run(rt2.preflight(live_mode=True))

    now_ms = int(time.time() * 1000)
    rt2.quotes["io:ANTH"] = BboQuote("io:ANTH", now_ms, now_ms, Decimal("2078.4"), Decimal("10"), Decimal("2078.6"), Decimal("10"))
    rt2.quotes["io:OAI"] = BboQuote("io:OAI", now_ms, now_ms, Decimal("1270.0"), Decimal("10"), Decimal("1270.3"), Decimal("10"))
    rt2.resting_orders["io:OAI"]["bid_open"] = RestingOrder("bid_open", 801, make_cloid("io:OAI", "bid_open", 1), True, Decimal("1260.0"), Decimal("0.04"), False, now_ms - 5000)

    # Simulate rate-limit rejection on io:ANTH open placement
    rl_err = "Too many cumulative requests sent (33888 > 31860) for cumulative volume traded $21861.42."
    ex2.next_order_statuses = [
        LegOrderStatus(Decimal("0"), Decimal("0"), None, "error", rl_err),
        LegOrderStatus(Decimal("0"), Decimal("0"), None, "error", rl_err),
    ]

    async def _exercise_reactive_and_reconcile() -> None:
        await rt2._on_coin_update("io:ANTH")
        # Drain scheduled cross-coin cancel tasks
        if rt2.in_flight_tasks:
            await asyncio.gather(*list(rt2.in_flight_tasks), return_exceptions=True)

        assert rt2._rl_suppress_opens is True
        # Slot retry backed off >= 10s
        assert rt2.last_slot_attempt_ms[("io:ANTH", "bid_open")] >= now_ms + 10_000
        # Resting open order on io:OAI was canceled cleanly under its own lock
        assert "bid_open" not in rt2.resting_orders["io:OAI"]
        assert any(oid == 801 for batch in ex2.sent_cancels for _, oid in batch)

        # Unwind_ro MUST remain allowed even while _rl_suppress_opens is True!
        rt2.inventory["io:ANTH"] = CoinInventory(szi=Decimal("0.050"), entry_px=Decimal("2078.0"), opened_ms=now_ms - 10_000)
        plan_pos = rt2._build_coin_plan("io:ANTH", now_ms + 100)
        assert plan_pos.suppress_open_reason == "rate_limit_low"
        assert "unwind_ro" in plan_pos.desired_slots
        assert "bid_open" not in plan_pos.desired_slots and "ask_open" not in plan_pos.desired_slots

        # Fresh flat->positioned transition clears past cooldown (0ms) BUT preserves active future RL backoff!
        rt2.inventory["io:OAI"] = CoinInventory()
        rt2.last_slot_attempt_ms[("io:OAI", "unwind_ro")] = now_ms - 100
        rt2._process_live_fill(
            {
                "coin": "io:OAI",
                "tid": 9991,
                "time": now_ms + 200,
                "oid": 802,
                "px": "1270.0",
                "sz": "0.030",
                "side": "B",
                "crossed": False,
                "closedPnl": "0",
                "fee": "0.001",
                "startPosition": "0",
                "dir": "Open Long",
            }
        )
        assert ("io:OAI", "unwind_ro") not in rt2.last_slot_attempt_ms
        # Now test active future RL backoff survives matching userFills
        rt2.inventory["io:SNDK"] = CoinInventory()
        future_bo = int(time.time() * 1000) + 10_500
        rt2.last_slot_attempt_ms[("io:SNDK", "unwind_ro")] = future_bo
        rt2._process_live_fill(
            {
                "coin": "io:SNDK",
                "tid": 9992,
                "time": int(time.time() * 1000) + 10,
                "oid": 803,
                "px": "97.68",
                "sz": "0.4000",
                "side": "B",
                "crossed": False,
                "closedPnl": "0",
                "fee": "0.001",
                "startPosition": "0",
                "dir": "Open Long",
            }
        )
        assert rt2.last_slot_attempt_ms[("io:SNDK", "unwind_ro")] == future_bo

        # Emergency IOC hitting rate limit MUST trip global _rl_suppress_opens, AND repeated
        # emergency flatten calls MUST honor 10.5s cancel backoff on a rate-limited resting order
        rt2._rl_suppress_opens = False
        rt2._rl_reactive_until_ms = 0
        rt2._rl_cancel_backoff_until_ms.clear()
        rt2._last_flatten_attempt_ms.clear()
        rt2.resting_orders["io:SNDK"]["unwind_ro"] = RestingOrder(
            "unwind_ro", 889, make_cloid("io:SNDK", "unwind_ro", 9), False, Decimal("97.70"), Decimal("0.4000"), True, now_ms - 5000
        )
        orig_cancel_ef = ex2.cancel_orders
        ef_cancel_calls = 0

        async def _rl_ef_cancel(cancels: list[tuple[int, int]]) -> CancelBatchOutcome:
            nonlocal ef_cancel_calls
            ef_cancel_calls += 1
            return CancelBatchOutcome(
                False,
                "err",
                5.0,
                tuple(CancelItemStatus(False, "error", rl_err) for _ in cancels),
                ({"error": rl_err},),
                rl_err,
            )

        ex2.cancel_orders = _rl_ef_cancel  # type: ignore[method-assign]
        ex2.next_order_statuses = [LegOrderStatus(Decimal("0"), Decimal("0"), None, "error", rl_err)]
        t_ef = int(time.time() * 1000)
        await rt2._emergency_flatten_coin_live("io:SNDK", "coin_stop_loss", t_ef)
        await rt2._emergency_flatten_coin_live("io:SNDK", "coin_stop_loss", t_ef + 10)
        if rt2.in_flight_tasks:
            await asyncio.gather(*list(rt2.in_flight_tasks), return_exceptions=True)
        ex2.cancel_orders = orig_cancel_ef  # type: ignore[method-assign]
        assert rt2._rl_suppress_opens is True
        assert ef_cancel_calls == 1
        rt2._rl_cancel_backoff_until_ms.clear()
        rt2.resting_orders["io:SNDK"].clear()

        # In-flight placement awaiting ACK when another coin trips _rl_suppress_opens MUST cancel immediately after ACK
        rt2._rl_suppress_opens = False
        rt2._rl_reactive_until_ms = 0
        rt2.inventory["io:OAI"] = CoinInventory()
        rt2.resting_orders["io:OAI"].clear()
        rt2.last_slot_attempt_ms.clear()
        ack_gate = asyncio.Event()
        entered_send = asyncio.Event()
        orig_send = ex2.send_orders

        async def _gated_send(wires: list[dict[str, Any]]) -> OrderBatchOutcome:
            entered_send.set()
            await ack_gate.wait()
            return await orig_send(wires)

        ex2.send_orders = _gated_send  # type: ignore[method-assign]
        t_oai = asyncio.create_task(rt2._on_coin_update("io:OAI"))
        await entered_send.wait()
        # While io:OAI holds its lock awaiting ACK, another coin trips global RL suppression
        rt2._trip_rate_limit_guard("io:ANTH", int(time.time() * 1000))
        ex2.send_orders = orig_send  # type: ignore[method-assign]
        ack_gate.set()
        await t_oai
        if rt2.in_flight_tasks:
            await asyncio.gather(*list(rt2.in_flight_tasks), return_exceptions=True)
        assert rt2.resting_orders["io:OAI"] == {}

        # Rate-limited cancel MUST back off (no self-retry spin loop!)
        rt2._rl_suppress_opens = True
        rt2.resting_orders["io:OAI"]["bid_open"] = RestingOrder(
            "bid_open", 888, make_cloid("io:OAI", "bid_open", 8), True, Decimal("1260.0"), Decimal("0.04"), False, now_ms - 5000
        )
        orig_cancel = ex2.cancel_orders
        cancel_calls = 0

        async def _rl_cancel(cancels: list[tuple[int, int]]) -> CancelBatchOutcome:
            nonlocal cancel_calls
            cancel_calls += 1
            return CancelBatchOutcome(
                False,
                "err",
                5.0,
                tuple(CancelItemStatus(False, "error", rl_err) for _ in cancels),
                ({"error": rl_err},),
                rl_err,
            )

        ex2.cancel_orders = _rl_cancel  # type: ignore[method-assign]
        await rt2._on_coin_update("io:OAI")
        if rt2.in_flight_tasks:
            await asyncio.gather(*list(rt2.in_flight_tasks), return_exceptions=True)
        assert cancel_calls == 1
        # A subsequent update inside the 10.5s cancel backoff must NOT re-fire cancel_orders
        await rt2._on_coin_update("io:OAI")
        assert cancel_calls == 1
        ex2.cancel_orders = orig_cancel  # type: ignore[method-assign]
        rt2._rl_cancel_backoff_until_ms.clear()
        rt2.resting_orders["io:OAI"].clear()

        # Rate-limited cancel_by_cloid after placement timeout MUST trip _rl_suppress_opens
        rt2._rl_suppress_opens = False
        rt2._rl_reactive_until_ms = 0
        rt2.last_slot_attempt_ms.clear()
        ex2.send_orders_exc = TimeoutError("ack timeout")
        orig_cancel_cloid = ex2.cancel_by_cloid

        async def _rl_cancel_cloid(cancels: list[tuple[int, str]]) -> CancelBatchOutcome:
            return CancelBatchOutcome(
                False,
                "err",
                5.0,
                tuple(CancelItemStatus(False, "error", rl_err) for _ in cancels),
                ({"error": rl_err},),
                rl_err,
            )

        ex2.cancel_by_cloid = _rl_cancel_cloid  # type: ignore[method-assign]
        await rt2._on_coin_update("io:OAI")
        if rt2.in_flight_tasks:
            await asyncio.gather(*list(rt2.in_flight_tasks), return_exceptions=True)
        ex2.cancel_by_cloid = orig_cancel_cloid  # type: ignore[method-assign]
        assert rt2._rl_suppress_opens is True
        rt2.pending_slots["io:OAI"].clear()

        # Reconcile hysteresis: headroom=400 (< resume 450) keeps opens suppressed; headroom=500 after reactive window resumes
        rt2._rl_reactive_until_ms = 0
        info_ok.rl_used = 9_600
        info_ok.rl_cap = 10_000  # headroom = 400 (< 450)
        await rt2._run_periodic_reconcile()
        assert rt2._rl_suppress_opens is True

        info_ok.rl_used = 9_400
        info_ok.rl_cap = 10_000  # headroom = 600 (>= 450)
        await rt2._run_periodic_reconcile()
        assert rt2._rl_suppress_opens is False

    asyncio.run(_exercise_reactive_and_reconcile())
    ledger2.close()


def test_v3_2_unwind_refresh_anti_jitter_and_two_step_chase_deadband() -> None:
    plan = load_hip3_mm_plan(REPO_ROOT / "config" / "hip3-mm-500-v3.toml")
    kioxia_cfg = next(c for c in plan.coins if c.coin == "xyz:KIOXIA")
    kioxia_meta = CoinMeta("xyz:KIOXIA", 110046, 3, True, 10, True, "")

    # 1. unwind_refresh_ms throttles resting unwind_ro reprices to 5s, while resting=None stays 0ms/500ms
    rest_u = RestingOrder("unwind_ro", 301, "0xa10cu1", False, Decimal("100.06"), Decimal("0.95"), True, 10_000)
    des_u = DesiredQuote("unwind_ro", False, Decimal("100.03"), Decimal("0.95"), True)
    assert needs_order_replace(
        desired=des_u,
        resting=rest_u,
        now_ms=13_000,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.02"),
        open_chase_refresh_ms=20_000,
        unwind_refresh_ms=5_000,
    ) == (False, False)
    assert needs_order_replace(
        desired=des_u,
        resting=rest_u,
        now_ms=15_100,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.02"),
        open_chase_refresh_ms=20_000,
        unwind_refresh_ms=5_000,
    ) == (True, True)
    # Side flip on unwind_ro stays fast (500ms), never delayed by 5s
    des_u_flip = DesiredQuote("unwind_ro", True, Decimal("99.97"), Decimal("0.95"), True)
    assert needs_order_replace(
        desired=des_u_flip,
        resting=rest_u,
        now_ms=10_600,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.02"),
        open_chase_refresh_ms=20_000,
        unwind_refresh_ms=5_000,
    ) == (True, True)
    # Initial placement (resting=None, last_attempt_ms=None) is 0ms; failed retry is 500ms
    assert needs_order_replace(
        desired=des_u,
        resting=None,
        now_ms=10_000,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.02"),
        last_attempt_ms=None,
        unwind_refresh_ms=5_000,
    ) == (True, False)
    assert needs_order_replace(
        desired=des_u,
        resting=None,
        now_ms=10_600,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.02"),
        last_attempt_ms=10_000,
        unwind_refresh_ms=5_000,
    ) == (True, False)

    # 2. Sub-u_step anti-jitter stickiness in compute_unwind_quote (u_step = 3bp on $100 = $0.03)
    inv_long = CoinInventory(szi=Decimal("0.950"), entry_px=Decimal("99.90"), opened_ms=10_000)
    # Post-decay (progress=1.0 at t=200s): mid=100.025 -> end_px=100.04, ask=100.05 -> target=100.04 (diff 0.02 < 0.03 -> stays 100.06!)
    bbo_wiggle = BboQuote("xyz:KIOXIA", 210_000, 210_000, Decimal("100.00"), Decimal("10"), Decimal("100.05"), Decimal("10"))
    u_sticky = compute_unwind_quote(
        coin_meta=kioxia_meta,
        bbo=bbo_wiggle,
        inventory=inv_long,
        existing_unwind=rest_u,
        ro_true_improve_bbo=False,
        now_ms=210_000,
        coin_cfg=kioxia_cfg,
        unwind_start_spread_ratio=Decimal("0.60"),
        unwind_end_spread_bps=Decimal("1.5"),
        unwind_decay_secs=180,
        unwind_step_bps=Decimal("3.0"),
    )
    assert u_sticky is not None and u_sticky.px == Decimal("100.06")
    # Once target shifts >= u_step (mid=100.01 -> end_px=100.03, diff 0.03 >= 0.03), unwind steps down cleanly!
    bbo_moved = BboQuote("xyz:KIOXIA", 210_000, 210_000, Decimal("99.98"), Decimal("10"), Decimal("100.04"), Decimal("10"))
    u_stepped = compute_unwind_quote(
        coin_meta=kioxia_meta,
        bbo=bbo_moved,
        inventory=inv_long,
        existing_unwind=rest_u,
        ro_true_improve_bbo=False,
        now_ms=210_000,
        coin_cfg=kioxia_cfg,
        unwind_start_spread_ratio=Decimal("0.60"),
        unwind_end_spread_bps=Decimal("1.5"),
        unwind_decay_secs=180,
        unwind_step_bps=Decimal("3.0"),
    )
    assert u_stepped is not None and u_stepped.px == Decimal("100.03")
    # During wind_down (force_bbo_unwind=True), sub-u_step stickiness is bypassed to join BBO promptly
    u_wd = compute_unwind_quote(
        coin_meta=kioxia_meta,
        bbo=bbo_wiggle,
        inventory=inv_long,
        existing_unwind=rest_u,
        ro_true_improve_bbo=False,
        now_ms=210_000,
        coin_cfg=kioxia_cfg,
        unwind_start_spread_ratio=Decimal("0.60"),
        unwind_end_spread_bps=Decimal("1.5"),
        unwind_decay_secs=180,
        unwind_step_bps=Decimal("3.0"),
        force_bbo_unwind=True,
    )
    assert u_wd is not None and u_wd.px == Decimal("100.05")

    # 3. 2 * step inward chase deadband (step=0.06 at mid=100): bid stays glued up to +2*step, steps on >2*step
    bbo_base = BboQuote("xyz:KIOXIA", 10_000, 10_000, Decimal("99.99"), Decimal("10"), Decimal("100.01"), Decimal("10"))
    q_base = compute_grid_open_quotes(
        coin_meta=kioxia_meta,
        coin_cfg=kioxia_cfg,
        bbo=bbo_base,
        inventory=CoinInventory(),
        portfolio_gross_usd=Decimal("0"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
        open_reprice_deadband_ratio=Decimal("0.40"),
    )
    bid_base = q_base["bid_open"]  # 99.84 (floor(99.88 / 0.06) * 0.06)
    ex_bid = {"bid_open": RestingOrder("bid_open", 401, "0xa10cb1", True, bid_base.px, bid_base.sz, False, 10_000)}
    # Rally +0.10 -> raw_bid=99.98 -> new rung 99.96 (diff = +0.12 = 2 * step -> stays glued at 99.84!)
    bbo_up_2 = BboQuote("xyz:KIOXIA", 20_000, 20_000, Decimal("100.09"), Decimal("10"), Decimal("100.11"), Decimal("10"))
    q_up_2 = compute_grid_open_quotes(
        coin_meta=kioxia_meta,
        coin_cfg=kioxia_cfg,
        bbo=bbo_up_2,
        inventory=CoinInventory(),
        portfolio_gross_usd=Decimal("0"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
        existing_orders=ex_bid,
        open_reprice_deadband_ratio=Decimal("0.40"),
    )
    assert q_up_2["bid_open"].px == bid_base.px
    # Rally +0.18 -> raw_bid=100.06 -> new rung 100.02 (diff = +0.18 = 3 * step > 2 * step -> steps up!)
    bbo_up_3 = BboQuote("xyz:KIOXIA", 30_000, 30_000, Decimal("100.17"), Decimal("10"), Decimal("100.19"), Decimal("10"))
    q_up_3 = compute_grid_open_quotes(
        coin_meta=kioxia_meta,
        coin_cfg=kioxia_cfg,
        bbo=bbo_up_3,
        inventory=CoinInventory(),
        portfolio_gross_usd=Decimal("0"),
        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
        min_order_notional_usd=plan.limits.min_order_notional_usd,
        existing_orders=ex_bid,
        open_reprice_deadband_ratio=Decimal("0.40"),
    )
    assert q_up_3["bid_open"].px > bid_base.px

    # 4. Fixed-dollar upward bid chase with tiny lot rounding drop (0.949 -> 0.948) MUST keep 20s chase cooldown!
    rest_fixed = RestingOrder("bid_open", 501, "0xa10cf1", True, Decimal("100.02"), Decimal("0.949"), False, 10_000)
    des_fixed_chase = DesiredQuote("bid_open", True, Decimal("100.20"), Decimal("0.948"), False)
    assert needs_order_replace(
        desired=des_fixed_chase,
        resting=rest_fixed,
        now_ms=11_500,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.15"),
        open_chase_refresh_ms=20_000,
    ) == (False, False)
    assert needs_order_replace(
        desired=des_fixed_chase,
        resting=rest_fixed,
        now_ms=30_100,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.15"),
        open_chase_refresh_ms=20_000,
    ) == (True, True)
    # Whereas genuine >=15% exposure cut (0.949 -> 0.500) still fires fast at 500ms
    des_real_cut = DesiredQuote("bid_open", True, Decimal("100.20"), Decimal("0.500"), False)
    assert needs_order_replace(
        desired=des_real_cut,
        resting=rest_fixed,
        now_ms=10_600,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.15"),
        open_chase_refresh_ms=20_000,
    ) == (True, True)
    # Wind-down forces unwind_refresh_ms=0 so resting unwind_ro reprices at min_refresh_ms (500ms)
    assert needs_order_replace(
        desired=des_u,
        resting=rest_u,
        now_ms=10_600,
        min_refresh_ms=500,
        size_reprice_threshold=Decimal("0.02"),
        open_chase_refresh_ms=20_000,
        unwind_refresh_ms=0,
    ) == (True, True)


