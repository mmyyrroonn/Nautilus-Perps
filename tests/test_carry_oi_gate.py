"""Unit and integration tests for Issue #185: entry min_oi_usd gate and HL/Lighter DEX OI cap pre-gate."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import gzip
import json
from pathlib import Path
import time
from types import MappingProxyType

import pytest

from scripts.replay_carry_tape import _decode_slow_snapshot, main as replay_main, replay_tape
from src.carry.config import CarryConfigError, CarryPolicy, load_carry_plan
from src.carry.limits import LimitValidationError
from src.carry.executor import CarryExecutionController
from src.carry.funding_feed import (
    HOUR,
    LegMarketInfo,
    PublicCarryFeed,
    parse_hl_meta_and_ctxs,
    parse_hl_oi_cap_symbols,
    parse_lighter_snapshots,
)
from src.carry.ledger import CarryLedger
from src.carry.recorder import CarryRecorder
from src.carry.runtime import _SlowPollResult, _create_carry_strategy
from src.carry.signal import (
    EntryCandidate,
    InstrumentSpec,
    SubscriptionManager,
    evaluate_entry_candidates,
    evaluate_watch_candidates,
    should_exit_carry_decay,
)
from tests.test_carry_mvp import DelayedAsyncVenueGateway

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_leg(
    venue: str,
    symbol: str,
    *,
    asset_class: str = "CRYPTO",
    interval_h: int = 1,
    next_settle_ts: int = 1_800_003_600,
    r8: float | None = 0.0,
    r24: float | None = 0.0,
    cur_rate: float | None = None,
    bid: float = 99.98,
    ask: float = 100.02,
    vol24: float = 2_000_000.0,
    oi_usd: float | None = 1_000_000.0,
    at_oi_cap: bool = False,
    oi_cap_unknown: bool = False,
) -> LegMarketInfo:
    iid_map = {
        "HL": f"{symbol}-USD-PERP.HYPERLIQUID",
        "LIGHTER": f"{symbol}-PERP.LIGHTER",
        "OKX": f"{symbol}-USDT-SWAP.OKX",
        "BYBIT": f"{symbol}USDT-LINEAR.BYBIT",
    }
    return LegMarketInfo(
        venue=venue,
        symbol=symbol,
        raw_symbol=symbol,
        instrument_id=iid_map[venue],
        asset_class=asset_class,
        interval_h=interval_h,
        next_settle_ts=next_settle_ts,
        r8_bps_h=r8,
        r24_bps_h=r24,
        current_rate_bps_h=r8 if cur_rate is None else cur_rate,
        mark_price=0.5 * (bid + ask),
        prev_1h_price=100.0,
        bid=bid,
        ask=ask,
        vol24_usd=vol24,
        vol1h_usd=50_000.0,
        fetched_ts=1_800_000_000,
        oi_usd=oi_usd,
        at_oi_cap=at_oi_cap,
        oi_cap_unknown=oi_cap_unknown,
    )


def _write_gz(path: Path, rows: list[dict]) -> None:
    payload = "".join(json.dumps(r) + "\n" for r in rows).encode("utf-8")
    path.write_bytes(gzip.compress(payload))


def test_min_oi_usd_config_validation_and_fingerprint_invariance(tmp_path: Path) -> None:
    assert CarryPolicy().min_oi_usd == D("0")

    live_plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    paper_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    bitget_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-bitget.toml")
    assert live_plan.policy.min_oi_usd == D("500000")
    assert paper_plan.policy.min_oi_usd == D("0")
    assert bitget_plan.policy.min_oi_usd == D("0")
    assert (
        replace(paper_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper.sqlite3")).fingerprint()
        == "8a000727ac1d0ca2f466ac61c3237c20837bfe2557490b02cffa9542427b7481"
    )
    assert (
        replace(live_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/live.sqlite3")).fingerprint()
        == "293a9533d390c6bd481e913e433ad0aad2fb6be44f8731b4fc611619551ed522"
    )

    # Adding explicit min_oi_usd = "0" / "0.00" preserves identical fingerprint and legacy_fingerprint.
    base_text = (REPO_ROOT / "config" / "carry-paper-bitget.toml").read_text(encoding="utf-8")
    base_norm = load_carry_plan(REPO_ROOT / "config" / "carry-paper-bitget.toml")
    for zero_val in ('"0"', '"0.00"', "0"):
        cfg_zero = tmp_path / "zero_oi.toml"
        cfg_zero.write_text(
            base_text.replace('min_24h_vol_usd = "500000"', f'min_24h_vol_usd = "500000"\nmin_oi_usd = {zero_val}'),
            encoding="utf-8",
        )
        p_zero = load_carry_plan(cfg_zero)
        assert p_zero.policy.min_oi_usd == D("0")
        assert replace(p_zero, state_path=base_norm.state_path).fingerprint() == base_norm.fingerprint()
        assert replace(p_zero, state_path=base_norm.state_path).legacy_fingerprint() == base_norm.legacy_fingerprint()

    # Positive min_oi_usd parses cleanly and alters fingerprint.
    cfg_pos = tmp_path / "pos_oi.toml"
    cfg_pos.write_text(
        base_text.replace('min_24h_vol_usd = "500000"', 'min_24h_vol_usd = "500000"\nmin_oi_usd = "250000"'),
        encoding="utf-8",
    )
    p_pos = load_carry_plan(cfg_pos)
    assert p_pos.policy.min_oi_usd == D("250000")
    assert replace(p_pos, state_path=base_norm.state_path).fingerprint() != base_norm.fingerprint()

    # Invalid values fail closed.
    for bad_val in ('"-1"', '"NaN"', '"abc"', "true", "10.5"):
        cfg_bad = tmp_path / "bad_oi.toml"
        cfg_bad.write_text(
            base_text.replace('min_24h_vol_usd = "500000"', f'min_24h_vol_usd = "500000"\nmin_oi_usd = {bad_val}'),
            encoding="utf-8",
        )
        with pytest.raises(LimitValidationError, match="min_oi_usd"):
            load_carry_plan(cfg_bad)


def test_min_oi_usd_dual_leg_gate_and_missing_rejection() -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    now_s = 1_800_000_000

    # When min_oi_usd == 0 (disabled), missing or zero OI still passes.
    snap_disabled = {
        "SOL": {
            "HL": _make_leg("HL", "SOL", r8=0.0, r24=0.0, bid=99.98, ask=100.02, oi_usd=None),
            "OKX": _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 7200, r8=2.0, r24=2.0, bid=100.18, ask=100.22, oi_usd=0.0),
        }
    }
    assert len(
        evaluate_entry_candidates(
            snap_disabled, open_symbols=set(), venue_notional_used={}, excluded_symbols=set(), policy=plan.policy, risk=plan.risk, now_s=now_s
        )
    ) == 1

    # Enable min_oi_usd = $200k.
    gated_policy = replace(plan.policy, min_oi_usd=D("200000"))

    # Both legs >= threshold (exact boundary on long leg) -> pass.
    snap_pass = {
        "SOL": {
            "HL": _make_leg("HL", "SOL", r8=0.0, r24=0.0, bid=99.98, ask=100.02, oi_usd=200_000.0),
            "OKX": _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 7200, r8=2.0, r24=2.0, bid=100.18, ask=100.22, oi_usd=350_000.0),
        }
    }
    skips_pass: dict[str, int] = {}
    cands_pass = evaluate_entry_candidates(
        snap_pass,
        open_symbols=set(),
        venue_notional_used={},
        excluded_symbols=set(),
        policy=gated_policy,
        risk=plan.risk,
        now_s=now_s,
        skip_reasons_out=skips_pass,
    )
    assert len(cands_pass) == 1 and skips_pass == {}

    # Low OI on either leg -> rejected with low_oi and excluded from watchlist.
    for hl_oi, okx_oi in ((199_999.99, 500_000.0), (500_000.0, 50_000.0)):
        snap_low = {
            "SOL": {
                "HL": _make_leg("HL", "SOL", r8=0.0, r24=0.0, bid=99.98, ask=100.02, oi_usd=hl_oi),
                "OKX": _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 7200, r8=2.0, r24=2.0, bid=100.18, ask=100.22, oi_usd=okx_oi),
            }
        }
        skips_low: dict[str, int] = {}
        assert (
            evaluate_entry_candidates(
                snap_low,
                open_symbols=set(),
                venue_notional_used={},
                excluded_symbols=set(),
                policy=gated_policy,
                risk=plan.risk,
                now_s=now_s,
                skip_reasons_out=skips_low,
            )
            == []
        )
        assert skips_low == {"low_oi": 2}
        assert (
            evaluate_watch_candidates(
                snap_low,
                strict_candidates=[],
                open_symbols=set(),
                excluded_symbols=set(),
                policy=gated_policy,
                top_k=10,
            )
            == []
        )

    # Missing or NaN OI on either leg -> conservatively rejected with oi_missing.
    for hl_oi, okx_oi in ((None, 500_000.0), (500_000.0, None), (float("nan"), 500_000.0)):
        snap_miss = {
            "SOL": {
                "HL": _make_leg("HL", "SOL", r8=0.0, r24=0.0, bid=99.98, ask=100.02, oi_usd=hl_oi),
                "OKX": _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 7200, r8=2.0, r24=2.0, bid=100.18, ask=100.22, oi_usd=okx_oi),
            }
        }
        skips_miss: dict[str, int] = {}
        assert (
            evaluate_entry_candidates(
                snap_miss,
                open_symbols=set(),
                venue_notional_used={},
                excluded_symbols=set(),
                policy=gated_policy,
                risk=plan.risk,
                now_s=now_s,
                skip_reasons_out=skips_miss,
            )
            == []
        )
        assert skips_miss == {"oi_missing": 2}
        assert (
            evaluate_watch_candidates(
                snap_miss,
                strict_candidates=[],
                open_symbols=set(),
                excluded_symbols=set(),
                policy=gated_policy,
                top_k=10,
            )
            == []
        )


def test_hl_and_lighter_oi_cap_parsing_and_feed_isolation() -> None:
    now_s = 1_800_000_000

    assert parse_hl_oi_cap_symbols(["ACE", "RESOLV", "xyz:TSLA"], is_xyz=False) == frozenset({"ACE", "RESOLV"})
    assert parse_hl_oi_cap_symbols(["NVDA", "xyz:TSLA", "other:FOO"], is_xyz=True) == frozenset({"NVDA", "TSLA"})
    assert parse_hl_oi_cap_symbols([], is_xyz=False) == frozenset()
    for bad in ({}, "ACE", [123], ["BAD COIN"], [""]):
        assert parse_hl_oi_cap_symbols(bad, is_xyz=False) is None

    hl_main_payload = [
        {"universe": [{"name": "BTC"}, {"name": "RESOLV"}]},
        [
            {"markPx": "60000", "midPx": "60000", "funding": "0.0001", "dayNtlVlm": "5000000", "openInterest": "100"},
            {"markPx": "0.5", "midPx": "0.5", "funding": "0.0001", "dayNtlVlm": "5000000", "openInterest": "1000000"},
        ],
    ]
    hl_main_legs = parse_hl_meta_and_ctxs(hl_main_payload, is_xyz=False, now_s=now_s, oi_cap_coins=["RESOLV", "xyz:BTC"])
    assert hl_main_legs["BTC"].at_oi_cap is False
    assert hl_main_legs["RESOLV"].at_oi_cap is True

    hl_xyz_payload = [
        {"universe": [{"name": "xyz:TSLA"}, {"name": "xyz:NVDA"}]},
        [
            {"markPx": "250", "midPx": "250", "funding": "0.0001", "dayNtlVlm": "3000000", "openInterest": "1000"},
            {"markPx": "120", "midPx": "120", "funding": "0.0001", "dayNtlVlm": "3000000", "openInterest": "1000"},
        ],
    ]
    hl_xyz_legs = parse_hl_meta_and_ctxs(hl_xyz_payload, is_xyz=True, now_s=now_s, oi_cap_coins=["xyz:TSLA"])
    assert hl_xyz_legs["TSLA"].at_oi_cap is True and hl_xyz_legs["TSLA"].asset_class == "RWA"
    assert hl_xyz_legs["NVDA"].at_oi_cap is False

    # Lighter open_interest (single-sided) vs open_interest_limit (two-sided = 2x)
    lt_details = {
        "order_book_details": [
            {
                "symbol": "EQ", "market_id": 1, "market_type": "perp", "status": "active", "is_frozen": False,
                "mark_price": "10.0", "daily_quote_token_volume": "2000000",
                "open_interest": "250", "open_interest_limit": "500.0",
            },
            {
                "symbol": "OVER", "market_id": 2, "market_type": "perp", "status": "active", "is_frozen": False,
                "mark_price": "10.0", "daily_quote_token_volume": "2000000",
                "open_interest": "251.5", "open_interest_limit": "500.0",
            },
            {
                "symbol": "ZERO_LIM", "market_id": 3, "market_type": "perp", "status": "active", "is_frozen": False,
                "mark_price": "10.0", "daily_quote_token_volume": "2000000",
                "open_interest": "0", "open_interest_limit": "0.0",
            },
            {
                "symbol": "OPEN", "market_id": 4, "market_type": "perp", "status": "active", "is_frozen": False,
                "mark_price": "10.0", "daily_quote_token_volume": "2000000",
                "open_interest": "249", "open_interest_limit": "500.0",
            },
            {
                "symbol": "NO_LIM", "market_id": 5, "market_type": "perp", "status": "active", "is_frozen": False,
                "mark_price": "10.0", "daily_quote_token_volume": "2000000",
                "open_interest": "250", "open_interest_limit": "bad",
            },
        ]
    }
    lt_legs = parse_lighter_snapshots(lt_details, {"funding_rates": []}, now_s=now_s)
    assert lt_legs["EQ"].at_oi_cap is True
    assert lt_legs["EQ"].oi_usd == pytest.approx(2500.0)
    assert lt_legs["OVER"].at_oi_cap is True
    assert lt_legs["ZERO_LIM"].at_oi_cap is True
    assert lt_legs["OPEN"].at_oi_cap is False
    assert lt_legs["OPEN"].oi_usd == pytest.approx(2490.0)
    assert lt_legs["NO_LIM"].at_oi_cap is False

    # PublicCarryFeed: mainnet vs testnet, detail-cache refresh propagation, and error/malformed isolation.
    cap_state: dict[str, object] = {"main": [], "xyz": ["TSLA"]}
    detail_calls = {"hl": 0}
    seen_cap_bodies: list[dict] = []

    def fake_http(url: str, body: dict | None = None):
        if "hyperliquid" in url:
            rt = (body or {}).get("type")
            if rt == "metaAndAssetCtxs":
                if (body or {}).get("dex") == "xyz":
                    return hl_xyz_payload
                return [
                    {"universe": [{"name": "BTC"}, {"name": "EQ"}]},
                    [
                        {"markPx": "60000", "midPx": "60000", "funding": "0.0001", "dayNtlVlm": "5000000", "openInterest": "100"},
                        {"markPx": "10", "midPx": "10", "funding": "0.0001", "dayNtlVlm": "5000000", "openInterest": "100000"},
                    ],
                ]
            if rt == "perpsAtOpenInterestCap":
                seen_cap_bodies.append(dict(body or {}))
                key = "xyz" if (body or {}).get("dex") == "xyz" else "main"
                val = cap_state[key]
                if isinstance(val, Exception):
                    raise val
                return val
            if rt == "fundingHistory":
                detail_calls["hl"] += 1
                return [{"time": (now_s - HOUR) * 1000, "fundingRate": "0.0001"}]
            if rt == "candleSnapshot":
                return [
                    {"t": (now_s - 7200) * 1000, "c": "10", "v": "100"},
                    {"t": (now_s - 3600) * 1000, "c": "10", "v": "100"},
                ]
        if "orderBookDetails" in url:
            return lt_details
        if "funding-rates" in url:
            return {"funding_rates": [{"exchange": "lighter", "symbol": "EQ", "rate": 0.0008}]}
        if "fundings" in url:
            return {"fundings": [{"timestamp": now_s - HOUR, "rate": "0.01", "direction": "long"}]}
        if "candles" in url:
            return {"c": [{"t": now_s - 7200, "c": "10", "V": "1000"}, {"t": now_s - 3600, "c": "10", "V": "1000"}]}
        raise AssertionError(f"unexpected request {url} {body}")

    feed = PublicCarryFeed(venues=("HL", "LIGHTER"), environment="mainnet", http_get=fake_http)
    snap1 = feed.poll_snapshot(now_s=now_s)
    assert feed.last_venue_errors == {}
    assert detail_calls["hl"] == 1
    assert snap1["EQ"]["HL"].at_oi_cap is False
    assert snap1["EQ"]["LIGHTER"].at_oi_cap is True
    assert snap1["TSLA"]["HL"].at_oi_cap is True
    assert {"type": "perpsAtOpenInterestCap"} in seen_cap_bodies
    assert {"type": "perpsAtOpenInterestCap", "dex": "xyz"} in seen_cap_bodies

    # Within detail cache TTL (300s), newly capped HL coin reflects at_oi_cap=True immediately.
    cap_state["main"] = ["EQ"]
    snap2 = feed.poll_snapshot(now_s=now_s + 60)
    assert detail_calls["hl"] == 1
    assert snap2["EQ"]["HL"].at_oi_cap is True

    # Transient exception or malformed payload on perpsAtOpenInterestCap does NOT error HL and retains cached cap.
    cap_state["main"] = RuntimeError("oi cap timeout")
    snap3 = feed.poll_snapshot(now_s=now_s + 120)
    assert feed.last_venue_errors == {}
    assert snap3["EQ"]["HL"].at_oi_cap is True

    cap_state["main"] = {"error": "bad_shape"}
    snap4 = feed.poll_snapshot(now_s=now_s + 180)
    assert feed.last_venue_errors == {}
    assert snap4["EQ"]["HL"].at_oi_cap is True

    # Valid empty list recovers to uncapped.
    cap_state["main"] = []
    snap5 = feed.poll_snapshot(now_s=now_s + 240)
    assert snap5["EQ"]["HL"].at_oi_cap is False

    # Testnet skips dex=xyz perpsAtOpenInterestCap.
    seen_cap_bodies.clear()
    feed_test = PublicCarryFeed(venues=("HL",), environment="testnet", http_get=fake_http)
    feed_test.poll_snapshot(now_s=now_s, include_details=False)
    assert seen_cap_bodies == [{"type": "perpsAtOpenInterestCap"}]


def test_dex_oi_cap_blocks_entry_and_preserves_open_position_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    now_s = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: float(now_s))

    # 1. Both long-leg cap and short-leg cap across HL and Lighter are rejected cleanly.
    for capped_venue, other_venue in (("HL", "OKX"), ("OKX", "HL"), ("LIGHTER", "OKX"), ("OKX", "LIGHTER")):
        l_hl_or_lt = _make_leg(
            capped_venue if capped_venue in ("HL", "LIGHTER") else other_venue,
            "CAP",
            interval_h=1 if capped_venue in ("HL", "LIGHTER") else 8,
            next_settle_ts=now_s + 7200,
            r8=0.0,
            r24=0.0,
            bid=99.98,
            ask=100.02,
            at_oi_cap=(capped_venue in ("HL", "LIGHTER")),
        )
        l_other = _make_leg(
            other_venue if capped_venue in ("HL", "LIGHTER") else capped_venue,
            "CAP",
            interval_h=8 if capped_venue in ("HL", "LIGHTER") else 1,
            next_settle_ts=now_s + 7200,
            r8=2.0,
            r24=2.0,
            bid=100.18,
            ask=100.22,
            at_oi_cap=(other_venue in ("HL", "LIGHTER")),
        )
        snap = {"CAP": {l_hl_or_lt.venue: l_hl_or_lt, l_other.venue: l_other}}
        skips: dict[str, int] = {}
        assert (
            evaluate_entry_candidates(
                snap,
                open_symbols=set(),
                venue_notional_used={},
                excluded_symbols=set(),
                policy=plan.policy,
                risk=plan.risk,
                now_s=now_s,
                skip_reasons_out=skips,
            )
            == []
        )
        assert skips == {"dex_oi_cap": 2}
        assert (
            evaluate_watch_candidates(
                snap,
                strict_candidates=[],
                open_symbols=set(),
                excluded_symbols=set(),
                policy=plan.policy,
                top_k=10,
            )
            == []
        )

    # 2. Controller start_entry defensively rejects capped candidate.
    led = CarryLedger(tmp_path / "oi_cap_e2e.sqlite3", plan.fingerprint(), ledger_domain="paper")
    gw = DelayedAsyncVenueGateway()
    spec_sol_hl = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.01"), price_increment=D("0.01"))
    spec_sol_okx = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), contract_multiplier=D("0.1"), price_increment=D("0.01"))
    spec_eth_hl = InstrumentSpec("ETH-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.001"), price_increment=D("0.1"))
    spec_eth_okx = InstrumentSpec("ETH-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), contract_multiplier=D("0.1"), price_increment=D("0.1"))
    for sp in (spec_sol_hl, spec_sol_okx, spec_eth_hl, spec_eth_okx):
        gw.register_spec(sp)
    specs = {sp.instrument_id: sp for sp in (spec_sol_hl, spec_sol_okx, spec_eth_hl, spec_eth_okx)}
    ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=plan.runtime, policy=plan.policy)

    capped_hl = _make_leg("HL", "ETH", r8=0.0, r24=0.0, bid=2999.0, ask=3001.0, at_oi_cap=True)
    uncapped_okx = _make_leg("OKX", "ETH", interval_h=8, next_settle_ts=now_s + 7200, r8=2.0, r24=2.0, bid=3006.0, ask=3008.0)
    synth_cand = EntryCandidate(
        symbol="ETH",
        long_venue="HL",
        short_venue="OKX",
        long_leg=capped_hl,
        short_leg=uncapped_okx,
        route_cat="DEX-CEX",
        carry_8h_bps_h=2.0,
        carry_24h_bps_h=2.0,
        basis_bps=23.3,
        rt_cost_bps=15.0,
        net_score_bps_h=1.375,
    )
    pid_rej, err_rej = ctrl.start_entry(synth_cand, specs=specs, now_s=now_s)
    assert pid_rej is None and err_rej == "dex_oi_cap"
    assert gw.submitted == []

    # 3. Direct signal/subscription checks + live Strategy exit preservation when capped and low OI.
    gated_pol = replace(plan.policy, min_oi_usd=D("500000"))
    sol_hl_exit = _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, bid=99.98, ask=100.02, oi_usd=10_000.0, at_oi_cap=True)
    sol_okx_exit = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 7200, r8=0.1, r24=0.1, cur_rate=0.1, bid=100.00, ask=100.04, oi_usd=20_000.0)
    do_exit, exit_reason = should_exit_carry_decay(
        opened_ts=now_s - 7 * HOUR,
        leg_l=sol_hl_exit,
        leg_s=sol_okx_exit,
        policy=gated_pol,
        now_s=now_s,
    )
    assert do_exit is True and exit_reason == "carry_decay"

    subs = SubscriptionManager(top_k=5, unsubscribe_hysteresis_secs=600)
    to_sub, _ = subs.reconcile(
        open_instrument_ids={spec_sol_hl.instrument_id, spec_sol_okx.instrument_id},
        ranked_candidates=[],
        now_s=now_s,
    )
    assert set(to_sub) == {spec_sol_hl.instrument_id, spec_sol_okx.instrument_id}

    # End-to-end CarryStrategy: open SOL exits via reduce_only while capped ETH new entry is blocked.
    strat = _create_carry_strategy(replace(plan, policy=gated_pol), led, mode="paper")
    strat.gateway = gw
    strat.controller.gateway = gw
    strat.reconciled = True
    strat._specs_from_cache = lambda: specs
    strat.subscribe_quotes = lambda _iid: None
    strat.unsubscribe_quotes = lambda _iid: None
    strat.live_quotes = {
        spec_sol_hl.instrument_id: (99.98, 100.02),
        spec_sol_okx.instrument_id: (100.00, 100.04),
        spec_eth_hl.instrument_id: (2999.0, 3001.0),
        spec_eth_okx.instrument_id: (3006.0, 3008.0),
    }
    strat.live_quote_ts = {k: float(now_s) for k in strat.live_quotes}
    strat.live_mids = {
        spec_sol_hl.instrument_id: 100.0,
        spec_sol_okx.instrument_id: 100.02,
        spec_eth_hl.instrument_id: 3000.0,
        spec_eth_okx.instrument_id: 3007.0,
    }
    strat.live_mid_ts = {k: float(now_s) for k in strat.live_mids}

    led.create_position(
        position_id="SOL-OPEN-CAP",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long=spec_sol_hl.instrument_id,
        iid_short=spec_sol_okx.instrument_id,
        opened_ts=now_s - 7 * HOUR,
        entry_l=100.0,
        entry_s=100.2,
        entry_basis_bps=20.0,
        target_base_qty=D("1.00"),
    )
    led.update_position_status(
        "SOL-OPEN-CAP", status="OPEN", ts_s=now_s - 7 * HOUR + 1, long_base_qty=D("1.00"), short_base_qty=D("1.00")
    )

    e2e_snap = {
        "SOL": {"HL": sol_hl_exit, "OKX": sol_okx_exit},
        "ETH": {"HL": capped_hl, "OKX": uncapped_okx},
    }
    strat._apply_slow_snapshot(e2e_snap, poll_ts_s=now_s)

    active = led.active_positions()
    assert set(active.keys()) == {"SOL-OPEN-CAP"}
    assert active["SOL-OPEN-CAP"]["status"] == "CLOSING"
    assert active["SOL-OPEN-CAP"]["close_reason"] == "carry_decay"
    assert gw.submitted, "expected closing slice order to be submitted"
    assert all(o["reduce_only"] is True for o in gw.submitted)
    assert all(o["instrument_id"].startswith("SOL-") for o in gw.submitted)
    assert {spec_sol_hl.instrument_id, spec_sol_okx.instrument_id} <= strat.subs.active_instruments
    led.close()


def test_recorder_and_replay_oi_gate_and_cap(tmp_path: Path) -> None:
    t0 = 1_800_050_400
    hl_iid = "SOL-USD-PERP.HYPERLIQUID"
    okx_iid = "SOL-USDT-SWAP.OKX"

    # 1. Recorder writes oi_cap only when True, and _decode_slow_snapshot stays backward-compatible.
    rec_dir = tmp_path / "rec"
    rec = CarryRecorder(rec_dir)
    rec.record_slow_snapshot(
        ts_s=t0,
        snapshot={
            "SOL": {
                "HL": _make_leg("HL", "SOL", oi_usd=150_000.0, at_oi_cap=True),
                "OKX": _make_leg("OKX", "SOL", oi_usd=300_000.0, at_oi_cap=False),
            }
        },
        candidates=[],
        active_count=0,
        subscribed_count=0,
    )
    rec.close()
    slow_file = next(rec_dir.glob("slow_snapshots_*.jsonl.gz"))
    rows = [json.loads(line) for line in gzip.open(slow_file, "rt", encoding="utf-8")]
    legs_by_v = {leg["v"]: leg for leg in rows[0]["legs"]}
    assert legs_by_v["HL"]["oi_cap"] is True
    assert "oi_cap" not in legs_by_v["OKX"]

    decoded = _decode_slow_snapshot(rows[0], t0)
    assert decoded["SOL"]["HL"].at_oi_cap is True
    assert decoded["SOL"]["OKX"].at_oi_cap is False

    edge_decoded = _decode_slow_snapshot(
        {
            "ts": t0,
            "legs": [
                {"s": "OLD", "v": "HL", "iid": "OLD.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1},
                {"s": "STR", "v": "HL", "iid": "STR.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "oi_cap": "true"},
                {"s": "INT", "v": "HL", "iid": "INT.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "oi_cap": 1},
            ],
        },
        t0,
    )
    for sym in ("OLD", "STR", "INT"):
        assert edge_decoded[sym]["HL"].at_oi_cap is False

    # 2. Replay sweeps: legacy tape, --min-oi-usd sweep, entry oi_cap block, and open-position exit when capped.
    def _leg_row(v: str, iid: str, ih: int, ns: int, r8: float, b: float, a: float, *, oi: float | None = None, oi_cap: bool = False) -> dict:
        row = {
            "s": "SOL", "v": v, "ac": "CRYPTO", "iid": iid, "ih": ih, "ns": ns,
            "r8": r8, "r24": r8, "cr": r8, "mp": 0.5 * (b + a), "b": b, "a": a,
            "v24": 2_000_000.0, "v1": 50_000.0,
        }
        if oi is not None:
            row["oi"] = oi
        if oi_cap:
            row["oi_cap"] = True
        return row

    def _build_tape(name: str, *, entry_oi: tuple[float | None, float | None], entry_cap: bool, exit_cap: bool) -> Path:
        tdir = tmp_path / name
        tdir.mkdir()
        t_exit = t0 + 7 * HOUR
        _write_gz(
            tdir / "slow_snapshots_20270115.jsonl.gz",
            [{"ts": t0, "legs": [
                _leg_row("HL", hl_iid, 1, t0 + HOUR, 0.0, 99.98, 100.02, oi=entry_oi[0], oi_cap=entry_cap),
                _leg_row("OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 100.13, 100.17, oi=entry_oi[1]),
            ]}],
        )
        _write_gz(
            tdir / "fast_bbo_20270115.jsonl.gz",
            [
                {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.13, "a": 100.17, "m": 100.15},
                {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.96, "a": 99.98, "m": 99.97},
                {"ts": t0 + 2.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            ],
        )
        _write_gz(
            tdir / "slow_snapshots_20270116.jsonl.gz",
            [{"ts": t_exit, "legs": [
                _leg_row("HL", hl_iid, 1, t_exit + HOUR, 0.0, 99.98, 100.02, oi=entry_oi[0], oi_cap=exit_cap),
                _leg_row("OKX", okx_iid, 8, t_exit + 2 * HOUR, 0.1, 100.00, 100.04, oi=entry_oi[1]),
            ]}],
        )
        _write_gz(
            tdir / "fast_bbo_20270116.jsonl.gz",
            [
                {"ts": t_exit + 0.4, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
                {"ts": t_exit + 0.5, "iid": okx_iid, "b": 100.00, "a": 100.04, "m": 100.02},
                {"ts": t_exit + 1.0, "iid": hl_iid, "b": 100.03, "a": 100.05, "m": 100.04},
                {"ts": t_exit + 2.0, "iid": hl_iid, "b": 100.05, "a": 100.07, "m": 100.06},
            ],
        )
        return tdir

    cfg_path = REPO_ROOT / "config" / "carry-paper.toml"
    plan = load_carry_plan(cfg_path)

    # Legacy tape without oi field: passes at min_oi_usd=0, fails with skip_oi_missing under --min-oi-usd 100000.
    legacy_tape = _build_tape("tape_legacy", entry_oi=(None, None), entry_cap=False, exit_cap=False)
    rep_leg_default = replay_tape(tape_dir=legacy_tape, plan=plan, execution_mode="hybrid")
    assert rep_leg_default["summary"]["total_trades"] == 1
    out_leg_miss = tmp_path / "leg_miss.json"
    assert (
        replay_main([
            "--tape-dir", str(legacy_tape),
            "--config", str(cfg_path),
            "--min-oi-usd", "100000",
            "--json-out", str(out_leg_miss),
        ])
        == 0
    )
    rep_leg_miss = json.loads(out_leg_miss.read_text(encoding="utf-8"))
    assert rep_leg_miss["summary"]["total_trades"] == 0
    assert rep_leg_miss["diagnostics"]["skip_oi_missing"] > 0

    # Sweep tape with oi=(150k, 300k): passes at 100k, blocked at 200k; negative CLI value returns 2.
    oi_tape = _build_tape("tape_oi", entry_oi=(150_000.0, 300_000.0), entry_cap=False, exit_cap=False)
    out_ok = tmp_path / "oi_ok.json"
    assert replay_main(["--tape-dir", str(oi_tape), "--config", str(cfg_path), "--min-oi-usd", "100000", "--json-out", str(out_ok)]) == 0
    rep_ok = json.loads(out_ok.read_text(encoding="utf-8"))
    assert rep_ok["summary"]["total_trades"] == 1
    assert rep_ok["policy"]["min_oi_usd"] == "100000"
    assert rep_ok["diagnostics"]["skip_low_oi"] == 0

    out_low = tmp_path / "oi_low.json"
    assert replay_main(["--tape-dir", str(oi_tape), "--config", str(cfg_path), "--min-oi-usd", "200000", "--json-out", str(out_low)]) == 0
    rep_low = json.loads(out_low.read_text(encoding="utf-8"))
    assert rep_low["summary"]["total_trades"] == 0
    assert rep_low["diagnostics"]["skip_low_oi"] > 0

    assert replay_main(["--tape-dir", str(oi_tape), "--config", str(cfg_path), "--min-oi-usd", "-5"]) == 2

    # Entry oi_cap blocks opening; late oi_cap on exit still closes open trade cleanly.
    cap_entry_tape = _build_tape("tape_cap_entry", entry_oi=(500_000.0, 500_000.0), entry_cap=True, exit_cap=False)
    rep_cap_entry = replay_tape(tape_dir=cap_entry_tape, plan=plan, execution_mode="hybrid")
    assert rep_cap_entry["summary"]["total_trades"] == 0
    assert rep_cap_entry["diagnostics"]["skip_dex_oi_cap"] > 0

    cap_exit_tape = _build_tape("tape_cap_exit", entry_oi=(500_000.0, 500_000.0), entry_cap=False, exit_cap=True)
    rep_cap_exit = replay_tape(tape_dir=cap_exit_tape, plan=plan, execution_mode="hybrid")
    assert rep_cap_exit["summary"]["total_trades"] == 1
    assert rep_cap_exit["summary"]["open_positions_count"] == 0
    assert "carry_decay" in rep_cap_exit["by_close_reason"]


def test_subsequent_opening_slice_enforces_refreshed_oi_gates_runtime_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_s = 1_800_000_000
    clock = [float(now_s)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    gated_pol = replace(base_plan.policy, min_oi_usd=D("500000"))
    plan = replace(base_plan, policy=gated_pol)

    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.01"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), contract_multiplier=D("0.1"), price_increment=D("0.01"))
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}
    quotes = {spec_l.instrument_id: (99.98, 100.02), spec_s.instrument_id: (100.28, 100.32)}
    mids = {spec_l.instrument_id: 100.0, spec_s.instrument_id: 100.3}

    # 1. 0-fill OPENING aborts cleanly on refreshed cap / unknown-cap / low-OI snapshots without submitting orders.
    for case_idx, (pid, hl_leg, expected_reason) in enumerate((
        ("SOL-Z-CAP", _make_leg("HL", "SOL", oi_usd=1_000_000.0, at_oi_cap=True), "entry_aborted:dex_oi_cap"),
        ("SOL-Z-UNK", _make_leg("HL", "SOL", oi_usd=1_000_000.0, oi_cap_unknown=True), "entry_aborted:dex_oi_cap_unavailable"),
        ("SOL-Z-LOW", _make_leg("HL", "SOL", oi_usd=100_000.0), "entry_aborted:low_oi"),
    )):
        led = CarryLedger(tmp_path / f"zero_{case_idx}.sqlite3", plan.fingerprint(), ledger_domain="paper")
        gw = DelayedAsyncVenueGateway()
        gw.register_spec(spec_l)
        gw.register_spec(spec_s)
        ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=plan.runtime, policy=gated_pol)
        led.create_position(
            position_id=pid, symbol="SOL", long_venue="HL", short_venue="OKX",
            iid_long=spec_l.instrument_id, iid_short=spec_s.instrument_id,
            opened_ts=now_s - 5, entry_l=100.0, entry_s=100.3, entry_basis_bps=30.0, target_base_qty=D("0.98"),
        )
        snap = {"SOL": {"HL": hl_leg, "OKX": _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 7200, r8=2.0, r24=2.0, oi_usd=1_000_000.0)}}
        assert ctrl.advance_pending_slices(specs=specs, quotes=quotes, mids=mids, now_s=now_s, snapshot=snap) == []
        assert gw.submitted == []
        row = dict(led.conn.execute("SELECT status, close_reason FROM positions WHERE position_id=?", (pid,)).fetchone())
        assert row == {"status": "CLOSED", "close_reason": expected_reason}
        led.close()

    # 2. Balanced partial-fill OPENING (Codex Round-1 repro): fast timer MUST NOT submit extra opening slices; promotes to OPEN.
    led_p = CarryLedger(tmp_path / "partial.sqlite3", plan.fingerprint(), ledger_domain="paper")
    gw_p = DelayedAsyncVenueGateway()
    gw_p.register_spec(spec_l)
    gw_p.register_spec(spec_s)
    strat = _create_carry_strategy(plan, led_p, mode="paper")
    strat.gateway = gw_p
    strat.controller.gateway = gw_p
    strat.reconciled = True
    strat._specs_from_cache = lambda: specs
    strat.subscribe_quotes = lambda _iid: None
    strat.unsubscribe_quotes = lambda _iid: None
    strat.live_quotes = dict(quotes)
    strat.live_quote_ts = {k: float(now_s) for k in quotes}
    strat.live_mids = dict(mids)
    strat.live_mid_ts = {k: float(now_s) for k in mids}

    led_p.create_position(
        position_id="SOL-PARTIAL", symbol="SOL", long_venue="HL", short_venue="OKX",
        iid_long=spec_l.instrument_id, iid_short=spec_s.instrument_id,
        opened_ts=now_s - 5, entry_l=100.0, entry_s=100.3, entry_basis_bps=30.0, target_base_qty=D("0.98"),
    )
    led_p.update_position_status("SOL-PARTIAL", status="OPENING", ts_s=now_s - 4, long_base_qty=D("0.49"), short_base_qty=D("0.49"))

    snap_capped_low = {
        "SOL": {
            "HL": _make_leg("HL", "SOL", r8=0.0, r24=0.0, bid=99.98, ask=100.02, oi_usd=50_000.0, at_oi_cap=True),
            "OKX": _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 7200, r8=2.0, r24=2.0, bid=100.28, ask=100.32, oi_usd=1_000_000.0),
        }
    }
    strat._apply_slow_snapshot(snap_capped_low, poll_ts_s=now_s)
    strat._on_fast_risk_timer(None)
    assert gw_p.submitted == []
    assert led_p.active_positions()["SOL-PARTIAL"]["status"] == "OPEN"

    # 3. Reduce-only close STILL executes when snapshot is capped, oi_cap_unknown, and low OI.
    assert strat.controller.start_sliced_close(
        "SOL-PARTIAL", specs=specs, quotes=quotes, mids=mids, reason="carry_decay", now_s=now_s + 1,
    )
    assert len(gw_p.submitted) >= 1
    assert all(o["reduce_only"] is True for o in gw_p.submitted)
    led_p.close()

    # 4. Imbalanced OPENING hedge is NEVER blocked by refreshed OI / cap gates.
    led_imb = CarryLedger(tmp_path / "imb.sqlite3", plan.fingerprint(), ledger_domain="paper")
    gw_imb = DelayedAsyncVenueGateway()
    gw_imb.register_spec(spec_l)
    gw_imb.register_spec(spec_s)
    ctrl_imb = CarryExecutionController(ledger=led_imb, gateway=gw_imb, risk=plan.risk, runtime=plan.runtime, policy=gated_pol)
    uncapped_cand = EntryCandidate(
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        long_leg=_make_leg("HL", "SOL", r8=0.0, r24=0.0, bid=99.98, ask=100.02, oi_usd=1_000_000.0),
        short_leg=_make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 7200, r8=2.0, r24=2.0, bid=100.14, ask=100.18, oi_usd=1_000_000.0),
        route_cat="DEX-CEX",
        carry_8h_bps_h=2.0,
        carry_24h_bps_h=2.0,
        basis_bps=16.0,
        rt_cost_bps=15.0,
        net_score_bps_h=1.375,
    )
    pid_imb, err_imb = ctrl_imb.start_entry(uncapped_cand, specs=specs, now_s=now_s)
    assert pid_imb is not None and err_imb is None
    mk_coid = gw_imb.submitted[0]["client_order_id"]
    gw_imb.deliver_fill(mk_coid, filled_base_qty=D("0.49"), avg_fill_price=D("99.98"))
    # Snapshot gating must not cancel/block hedging an imbalanced maker fill.
    ctrl_imb.advance_pending_slices(specs=specs, quotes=quotes, mids=mids, now_s=now_s + 1, snapshot=snap_capped_low)
    ctrl_imb.poll_active_orders(live_mids=mids, now_s=now_s + 1, live_quotes=quotes)
    hg_coids = [o["client_order_id"] for o in gw_imb.submitted if o["side"] == "SELL" and o["venue"] == "OKX" and o["order_type"] == "IOC"]
    assert len(hg_coids) == 1
    # Even if hedge cancels unfilled leaving naked exposure, advance_pending_slices must not abort/promote it and emergency unwind still fires.
    gw_imb.deliver_cancel(hg_coids[0], filled_base_qty=D("0"))
    ctrl_imb.poll_active_orders(live_mids=mids, now_s=now_s + 2, live_quotes=quotes)
    ctrl_imb.advance_pending_slices(specs=specs, quotes=quotes, mids=mids, now_s=now_s + 2, snapshot=snap_capped_low)
    assert led_imb.active_positions()[pid_imb]["status"] == "OPENING"
    ctrl_imb.emergency_close_position(pid_imb, specs=specs, reason="unhedged_timeout", now_s=now_s + 15, live_mids=mids)
    assert led_imb.active_positions()[pid_imb]["status"] == "CLOSING"
    assert any(o["reduce_only"] is True and o["side"] == "SELL" and o["venue"] == "HL" for o in gw_imb.submitted)
    led_imb.close()

    # 5. Replay (replay_tape): refreshed slow snapshot gating mid-OPENING blocks slice 2, promotes to OPEN, and still closes cleanly at +7h.
    t0 = 1_800_050_400
    hl_iid, okx_iid = spec_l.instrument_id, spec_s.instrument_id

    def _srow(v: str, iid: str, ih: int, ns: int, r8: float, b: float, a: float, *, oi: float, oi_cap: bool = False) -> dict:
        row = {
            "s": "SOL", "v": v, "ac": "CRYPTO", "iid": iid, "ih": ih, "ns": ns,
            "r8": r8, "r24": r8, "cr": r8, "mp": 0.5 * (b + a), "b": b, "a": a,
            "v24": 2_000_000.0, "v1": 50_000.0, "oi": oi,
        }
        if oi_cap:
            row["oi_cap"] = True
        return row

    for mode_name, mid_oi, mid_cap, pol_min_oi in (
        ("oi_cap", 1_000_000.0, True, D("0")),
        ("low_oi", 50_000.0, False, D("200000")),
    ):
        tdir = tmp_path / f"replay_mid_{mode_name}"
        tdir.mkdir()
        t_exit = t0 + 7 * HOUR
        _write_gz(
            tdir / "slow_snapshots_20270115.jsonl.gz",
            [
                {"ts": t0, "legs": [
                    _srow("HL", hl_iid, 1, t0 + HOUR, 0.0, 99.98, 100.02, oi=1_000_000.0, oi_cap=False),
                    _srow("OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 100.13, 100.17, oi=1_000_000.0),
                ]},
                # Second slow snapshot arrives at t0+5 (before slice 1 fills at t0+6) with mid-entry gate triggered.
                {"ts": t0 + 5, "legs": [
                    _srow("HL", hl_iid, 1, t0 + HOUR, 0.0, 99.98, 100.02, oi=mid_oi, oi_cap=mid_cap),
                    _srow("OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 100.13, 100.17, oi=1_000_000.0),
                ]},
            ],
        )
        _write_gz(
            tdir / "fast_bbo_20270115.jsonl.gz",
            [
                {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.13, "a": 100.17, "m": 100.15},
                # Slice 1 fills at t0+6 after t0+5 slow snapshot; slice 2 must NOT be submitted!
                {"ts": t0 + 6.0, "iid": hl_iid, "b": 99.96, "a": 99.98, "m": 99.97},
                {"ts": t0 + 7.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            ],
        )
        _write_gz(
            tdir / "slow_snapshots_20270116.jsonl.gz",
            [{"ts": t_exit, "legs": [
                _srow("HL", hl_iid, 1, t_exit + HOUR, 0.0, 99.98, 100.02, oi=mid_oi, oi_cap=mid_cap),
                _srow("OKX", okx_iid, 8, t_exit + 2 * HOUR, 0.1, 100.00, 100.04, oi=1_000_000.0),
            ]}],
        )
        _write_gz(
            tdir / "fast_bbo_20270116.jsonl.gz",
            [
                {"ts": t_exit + 0.4, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
                {"ts": t_exit + 0.5, "iid": okx_iid, "b": 100.00, "a": 100.04, "m": 100.02},
                {"ts": t_exit + 1.0, "iid": hl_iid, "b": 100.03, "a": 100.05, "m": 100.04},
                {"ts": t_exit + 2.0, "iid": hl_iid, "b": 100.05, "a": 100.07, "m": 100.06},
            ],
        )
        rep = replay_tape(tape_dir=tdir, plan=replace(base_plan, policy=replace(base_plan.policy, min_oi_usd=pol_min_oi)), execution_mode="hybrid")
        assert rep["summary"]["total_trades"] == 1
        assert rep["summary"]["open_positions_count"] == 0
        # Only 1 opening slice + 1 closing slice (2 maker + 2 taker), NOT 2 opening slices (4 + 4).
        assert rep["summary"]["maker_orders_submitted"] == 2
        assert rep["summary"]["maker_orders_filled"] == 2
        assert rep["summary"]["taker_orders_submitted"] == 2


def test_hl_cold_cache_oi_cap_failure_fails_closed_without_polluting_tape(tmp_path: Path) -> None:
    now_s = 1_800_000_000
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")

    cap_behavior: dict[str, object] = {"main": TimeoutError("cold timeout"), "xyz": TimeoutError("xyz cold timeout")}

    def fake_http(url: str, body: dict | None = None, **_kw):
        if "hyperliquid" in url:
            rt = (body or {}).get("type")
            if rt == "metaAndAssetCtxs":
                if (body or {}).get("dex") == "xyz":
                    return [
                        {"universe": [{"name": "xyz:TSLA"}]},
                        [{"markPx": "250", "midPx": "250", "funding": "0.00001", "dayNtlVlm": "5000000", "openInterest": "1000"}],
                    ]
                return [
                    {"universe": [{"name": "SOL"}]},
                    [{"markPx": "100", "midPx": "100", "funding": "0.00001", "dayNtlVlm": "5000000", "openInterest": "5000"}],
                ]
            if rt == "perpsAtOpenInterestCap":
                key = "xyz" if (body or {}).get("dex") == "xyz" else "main"
                val = cap_behavior[key]
                if isinstance(val, Exception):
                    raise val
                return val
            if rt == "fundingHistory":
                return [{"time": (now_s - HOUR) * 1000, "fundingRate": "0.0"}]
            if rt == "candleSnapshot":
                return [
                    {"t": (now_s - 7200) * 1000, "c": "100", "v": "100"},
                    {"t": (now_s - 3600) * 1000, "c": "100", "v": "100"},
                ]
        if "okx.com" in url:
            if "public/instruments" in url:
                return {"data": [{"instId": "SOL-USDT-SWAP", "state": "live", "settleCcy": "USDT"}, {"instId": "TSLA-USDT-SWAP", "state": "live", "settleCcy": "USDT"}]}
            if "market/tickers" in url:
                return {"data": [
                    {"instId": "SOL-USDT-SWAP", "last": "100.20", "bidPx": "100.18", "askPx": "100.22", "volCcy24h": "200000"},
                    {"instId": "TSLA-USDT-SWAP", "last": "250.50", "bidPx": "250.45", "askPx": "250.55", "volCcy24h": "200000"},
                ]}
            if "instId=ANY" in url:
                return {"data": [
                    {"instId": "SOL-USDT-SWAP", "fundingRate": "0.0016", "fundingTime": str((now_s + 2 * HOUR) * 1000), "nextFundingTime": str((now_s + 10 * HOUR) * 1000)},
                    {"instId": "TSLA-USDT-SWAP", "fundingRate": "0.0016", "fundingTime": str((now_s + 2 * HOUR) * 1000), "nextFundingTime": str((now_s + 10 * HOUR) * 1000)},
                ]}
            if "public/open-interest" in url:
                return {"data": [{"instId": "SOL-USDT-SWAP", "oiUsd": "2000000"}, {"instId": "TSLA-USDT-SWAP", "oiUsd": "2000000"}]}
            if "funding-rate-history" in url:
                return {"data": [
                    {"fundingTime": str((now_s - HOUR) * 1000), "realizedRate": "0.0016"},
                    {"fundingTime": str((now_s - 9 * HOUR) * 1000), "realizedRate": "0.0016"},
                    {"fundingTime": str((now_s - 17 * HOUR) * 1000), "realizedRate": "0.0016"},
                ]}
            if "market/candles" in url:
                return {"data": [[str((now_s - 7200) * 1000), "100", "100", "100", "100", "100", "0", "10000"], [str((now_s - 3600) * 1000), "100", "100", "100", "100", "100", "0", "10000"]]}
        return {}

    # 1. Cold-cache timeout fails closed on new entries without setting at_oi_cap=True or erroring HL.
    feed = PublicCarryFeed(venues=("HL", "OKX"), environment="mainnet", http_get=fake_http)
    snap1 = feed.poll_snapshot(now_s=now_s)
    assert feed.last_venue_errors == {}
    sol_hl = snap1["SOL"]["HL"]
    assert sol_hl.at_oi_cap is False
    assert sol_hl.oi_cap_unknown is True
    assert snap1["TSLA"]["HL"].oi_cap_unknown is True

    # Recorder does NOT write false "oi_cap": true into slow snapshots.
    rec_dir = tmp_path / "cold_rec"
    rec = CarryRecorder(rec_dir)
    assert rec.record_slow_snapshot(ts_s=now_s, snapshot=snap1, candidates=[], active_count=0, subscribed_count=0)
    rec.close()
    raw_rec = gzip.open(next(rec_dir.glob("slow_snapshots_*.jsonl.gz")), "rt", encoding="utf-8").read()
    assert '"oi_cap"' not in raw_rec

    skips: dict[str, int] = {}
    assert (
        evaluate_entry_candidates(
            snap1, open_symbols=set(), venue_notional_used={}, excluded_symbols=set(),
            policy=plan.policy, risk=plan.risk, now_s=now_s, skip_reasons_out=skips,
        )
        == []
    )
    assert skips["dex_oi_cap_unavailable"] == 4
    assert evaluate_watch_candidates(snap1, strict_candidates=[], open_symbols=set(), excluded_symbols=set(), policy=plan.policy, top_k=10) == []

    # Controller start_entry also rejects dex_oi_cap_unavailable defensively.
    led = CarryLedger(tmp_path / "cold_ctrl.sqlite3", plan.fingerprint(), ledger_domain="paper")
    ctrl = CarryExecutionController(ledger=led, gateway=DelayedAsyncVenueGateway(), risk=plan.risk, runtime=plan.runtime, policy=plan.policy)
    pid_c, err_c = ctrl.start_entry(
        EntryCandidate(
            symbol="SOL", long_venue="HL", short_venue="OKX",
            long_leg=sol_hl, short_leg=snap1["SOL"]["OKX"],
            route_cat="DEX-CEX", carry_8h_bps_h=2.0, carry_24h_bps_h=2.0,
            basis_bps=20.0, rt_cost_bps=15.0, net_score_bps_h=1.375,
        ),
        specs={
            sol_hl.instrument_id: InstrumentSpec(sol_hl.instrument_id, "HL", D("0.01"), price_increment=D("0.01")),
            snap1["SOL"]["OKX"].instrument_id: InstrumentSpec(snap1["SOL"]["OKX"].instrument_id, "OKX", D("0.1"), D("0.1"), price_increment=D("0.01")),
        },
        now_s=now_s,
    )
    assert pid_c is None and err_c == "dex_oi_cap_unavailable"
    led.close()

    # Existing open-position carry_decay exit still works while oi_cap_unknown is True.
    do_exit, rsn = should_exit_carry_decay(
        opened_ts=now_s - 7 * HOUR,
        leg_l=sol_hl,
        leg_s=replace(snap1["SOL"]["OKX"], r8_bps_h=0.1, r24_bps_h=0.1, current_rate_bps_h=0.1),
        policy=plan.policy,
        now_s=now_s,
    )
    assert do_exit is True and rsn == "carry_decay"

    # 2. Dex isolation: mainnet recovers to [] while xyz stays cold-failed -> SOL clears, TSLA stays oi_cap_unknown=True.
    cap_behavior["main"] = []
    cap_behavior["xyz"] = {"error": "malformed_xyz"}
    snap2 = feed.poll_snapshot(now_s=now_s + 60)
    assert snap2["SOL"]["HL"].oi_cap_unknown is False
    assert snap2["TSLA"]["HL"].oi_cap_unknown is True
    cands2 = evaluate_entry_candidates(
        {"SOL": snap2["SOL"]}, open_symbols=set(), venue_notional_used={}, excluded_symbols=set(),
        policy=plan.policy, risk=plan.risk, now_s=now_s + 60,
    )
    assert len(cands2) == 1
    assert evaluate_entry_candidates(
        {"TSLA": snap2["TSLA"]}, open_symbols=set(), venue_notional_used={}, excluded_symbols=set(),
        policy=plan.policy, risk=plan.risk, now_s=now_s + 60,
    ) == []


def test_fast_risk_timer_consumes_pending_slow_snapshot_before_advancing_opening_slice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_s = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: float(now_s))

    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(base_plan, policy=replace(base_plan.policy, min_oi_usd=D("500000")))

    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.01"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), contract_multiplier=D("0.1"), price_increment=D("0.01"))
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}

    led = CarryLedger(tmp_path / "pending_consume.sqlite3", plan.fingerprint(), ledger_domain="paper")
    gw = DelayedAsyncVenueGateway()
    gw.register_spec(spec_l)
    gw.register_spec(spec_s)
    strat = _create_carry_strategy(plan, led, mode="paper")
    strat.gateway = gw
    strat.controller.gateway = gw
    strat.reconciled = True
    strat._specs_from_cache = lambda: specs
    strat.subscribe_quotes = lambda _iid: None
    strat.unsubscribe_quotes = lambda _iid: None
    strat.live_quotes = {spec_l.instrument_id: (99.98, 100.02), spec_s.instrument_id: (100.28, 100.32)}
    strat.live_quote_ts = {k: float(now_s) for k in strat.live_quotes}
    strat.live_mids = {spec_l.instrument_id: 100.0, spec_s.instrument_id: 100.3}
    strat.live_mid_ts = {k: float(now_s) for k in strat.live_mids}

    # Initially healthy snapshot on strategy, plus balanced partial-fill OPENING position.
    strat.snapshot = {
        "SOL": {
            "HL": _make_leg("HL", "SOL", r8=0.0, r24=0.0, bid=99.98, ask=100.02, oi_usd=1_000_000.0, at_oi_cap=False),
            "OKX": _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 7200, r8=2.0, r24=2.0, bid=100.28, ask=100.32, oi_usd=1_000_000.0),
        }
    }
    led.create_position(
        position_id="SOL-PEND", symbol="SOL", long_venue="HL", short_venue="OKX",
        iid_long=spec_l.instrument_id, iid_short=spec_s.instrument_id,
        opened_ts=now_s - 5, entry_l=100.0, entry_s=100.3, entry_basis_bps=30.0, target_base_qty=D("0.98"),
    )
    led.update_position_status("SOL-PEND", status="OPENING", ts_s=now_s - 4, long_base_qty=D("0.49"), short_base_qty=D("0.49"))

    # Queue completed background poll in _pending_slow_result (do NOT call _apply_slow_snapshot directly).
    pending_snap = MappingProxyType(
        {
            "SOL": MappingProxyType(
                {
                    "HL": _make_leg("HL", "SOL", r8=0.0, r24=0.0, bid=99.98, ask=100.02, oi_usd=50_000.0, at_oi_cap=True),
                    "OKX": _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 7200, r8=2.0, r24=2.0, bid=100.28, ask=100.32, oi_usd=1_000_000.0),
                }
            )
        }
    )
    strat._pending_slow_result = _SlowPollResult(poll_ts_s=now_s, snapshot=pending_snap)

    strat._on_fast_risk_timer(None)
    assert gw.submitted == []
    assert strat._pending_slow_result is None
    assert strat.snapshot["SOL"]["HL"].at_oi_cap is True
    assert led.active_positions()["SOL-PEND"]["status"] == "OPEN"
    led.close()


def test_recorder_and_replay_roundtrip_oi_cap_unk(tmp_path: Path) -> None:
    t0 = 1_800_050_400
    hl_iid = "SOL-USD-PERP.HYPERLIQUID"
    okx_iid = "SOL-USDT-SWAP.OKX"

    rec_dir = tmp_path / "rec_unk"
    rec = CarryRecorder(rec_dir)
    rec.record_slow_snapshot(
        ts_s=t0,
        snapshot={
            "SOL": {
                "HL": _make_leg("HL", "SOL", oi_usd=500_000.0, at_oi_cap=False, oi_cap_unknown=True),
                "OKX": _make_leg("OKX", "SOL", oi_usd=500_000.0, at_oi_cap=False, oi_cap_unknown=False),
            }
        },
        candidates=[],
        active_count=0,
        subscribed_count=0,
    )
    rec.close()
    slow_file = next(rec_dir.glob("slow_snapshots_*.jsonl.gz"))
    rows = [json.loads(line) for line in gzip.open(slow_file, "rt", encoding="utf-8")]
    legs_by_v = {leg["v"]: leg for leg in rows[0]["legs"]}
    assert legs_by_v["HL"]["oi_cap_unk"] is True and "oi_cap" not in legs_by_v["HL"]
    assert "oi_cap_unk" not in legs_by_v["OKX"] and "oi_cap" not in legs_by_v["OKX"]

    decoded = _decode_slow_snapshot(rows[0], t0)
    assert decoded["SOL"]["HL"].oi_cap_unknown is True and decoded["SOL"]["HL"].at_oi_cap is False
    assert decoded["SOL"]["OKX"].oi_cap_unknown is False

    edge_decoded = _decode_slow_snapshot(
        {
            "ts": t0,
            "legs": [
                {"s": "OLD", "v": "HL", "iid": "OLD.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1},
                {"s": "STR", "v": "HL", "iid": "STR.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "oi_cap_unk": "true"},
                {"s": "INT", "v": "HL", "iid": "INT.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "oi_cap_unk": 1},
            ],
        },
        t0,
    )
    for sym in ("OLD", "STR", "INT"):
        assert edge_decoded[sym]["HL"].oi_cap_unknown is False

    # End-to-end replay: mid-entry slow snapshot with oi_cap_unk=True blocks slice 2, promotes to OPEN, and exits at +7h.
    tdir = tmp_path / "tape_unk_mid"
    tdir.mkdir()
    t_exit = t0 + 7 * HOUR
    _write_gz(
        tdir / "slow_snapshots_20270115.jsonl.gz",
        [
            {"ts": t0, "legs": [
                {"s": "SOL", "v": "HL", "ac": "CRYPTO", "iid": hl_iid, "ih": 1, "ns": t0 + HOUR, "r8": 0.0, "r24": 0.0, "cr": 0.0, "mp": 100.0, "b": 99.98, "a": 100.02, "v24": 2_000_000.0, "v1": 50_000.0, "oi": 1_000_000.0},
                {"s": "SOL", "v": "OKX", "ac": "CRYPTO", "iid": okx_iid, "ih": 8, "ns": t0 + 2 * HOUR, "r8": 2.0, "r24": 2.0, "cr": 2.0, "mp": 100.15, "b": 100.13, "a": 100.17, "v24": 2_000_000.0, "v1": 50_000.0, "oi": 1_000_000.0},
            ]},
            {"ts": t0 + 5, "legs": [
                {"s": "SOL", "v": "HL", "ac": "CRYPTO", "iid": hl_iid, "ih": 1, "ns": t0 + HOUR, "r8": 0.0, "r24": 0.0, "cr": 0.0, "mp": 100.0, "b": 99.98, "a": 100.02, "v24": 2_000_000.0, "v1": 50_000.0, "oi": 1_000_000.0, "oi_cap_unk": True},
                {"s": "SOL", "v": "OKX", "ac": "CRYPTO", "iid": okx_iid, "ih": 8, "ns": t0 + 2 * HOUR, "r8": 2.0, "r24": 2.0, "cr": 2.0, "mp": 100.15, "b": 100.13, "a": 100.17, "v24": 2_000_000.0, "v1": 50_000.0, "oi": 1_000_000.0},
            ]},
        ],
    )
    _write_gz(
        tdir / "fast_bbo_20270115.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.13, "a": 100.17, "m": 100.15},
            {"ts": t0 + 6.0, "iid": hl_iid, "b": 99.96, "a": 99.98, "m": 99.97},
            {"ts": t0 + 7.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
        ],
    )
    _write_gz(
        tdir / "slow_snapshots_20270116.jsonl.gz",
        [{"ts": t_exit, "legs": [
            {"s": "SOL", "v": "HL", "ac": "CRYPTO", "iid": hl_iid, "ih": 1, "ns": t_exit + HOUR, "r8": 0.0, "r24": 0.0, "cr": 0.0, "mp": 100.0, "b": 99.98, "a": 100.02, "v24": 2_000_000.0, "v1": 50_000.0, "oi": 1_000_000.0, "oi_cap_unk": True},
            {"s": "SOL", "v": "OKX", "ac": "CRYPTO", "iid": okx_iid, "ih": 8, "ns": t_exit + 2 * HOUR, "r8": 0.1, "r24": 0.1, "cr": 0.1, "mp": 100.02, "b": 100.00, "a": 100.04, "v24": 2_000_000.0, "v1": 50_000.0, "oi": 1_000_000.0},
        ]}],
    )
    _write_gz(
        tdir / "fast_bbo_20270116.jsonl.gz",
        [
            {"ts": t_exit + 0.4, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t_exit + 0.5, "iid": okx_iid, "b": 100.00, "a": 100.04, "m": 100.02},
            {"ts": t_exit + 1.0, "iid": hl_iid, "b": 100.03, "a": 100.05, "m": 100.04},
            {"ts": t_exit + 2.0, "iid": hl_iid, "b": 100.05, "a": 100.07, "m": 100.06},
        ],
    )
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    rep = replay_tape(tape_dir=tdir, plan=plan, execution_mode="hybrid")
    assert rep["summary"]["total_trades"] == 1
    assert rep["summary"]["open_positions_count"] == 0
    assert rep["summary"]["maker_orders_submitted"] == 2
    assert rep["summary"]["maker_orders_filled"] == 2
    assert rep["summary"]["taker_orders_submitted"] == 2


def test_replay_empty_slow_refresh_enforces_min_oi_usd_on_subsequent_opening_slice(tmp_path: Path) -> None:
    t0 = 1_800_050_400
    hl_iid = "SOL-USD-PERP.HYPERLIQUID"
    okx_iid = "SOL-USDT-SWAP.OKX"
    t_exit = t0 + 7 * HOUR

    tdir = tmp_path / "tape_empty_refresh"
    tdir.mkdir()
    _write_gz(
        tdir / "slow_snapshots_20270115.jsonl.gz",
        [
            {"ts": t0, "legs": [
                {"s": "SOL", "v": "HL", "ac": "CRYPTO", "iid": hl_iid, "ih": 1, "ns": t0 + HOUR, "r8": 0.0, "r24": 0.0, "cr": 0.0, "mp": 100.0, "b": 99.98, "a": 100.02, "v24": 2_000_000.0, "v1": 50_000.0, "oi": 1_000_000.0},
                {"s": "SOL", "v": "OKX", "ac": "CRYPTO", "iid": okx_iid, "ih": 8, "ns": t0 + 2 * HOUR, "r8": 2.0, "r24": 2.0, "cr": 2.0, "mp": 100.15, "b": 100.13, "a": 100.17, "v24": 2_000_000.0, "v1": 50_000.0, "oi": 1_000_000.0},
            ]},
            # Empty recorded refresh (e.g. CarryRecorder omitted single-venue symbol when HL failed): must run oi_missing gate.
            {"ts": t0 + 5, "legs": []},
        ],
    )
    _write_gz(
        tdir / "fast_bbo_20270115.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.13, "a": 100.17, "m": 100.15},
            {"ts": t0 + 6.0, "iid": hl_iid, "b": 99.96, "a": 99.98, "m": 99.97},
            {"ts": t0 + 7.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
        ],
    )
    _write_gz(
        tdir / "slow_snapshots_20270116.jsonl.gz",
        [{"ts": t_exit, "legs": [
            {"s": "SOL", "v": "HL", "ac": "CRYPTO", "iid": hl_iid, "ih": 1, "ns": t_exit + HOUR, "r8": 0.0, "r24": 0.0, "cr": 0.0, "mp": 100.0, "b": 99.98, "a": 100.02, "v24": 2_000_000.0, "v1": 50_000.0, "oi": 1_000_000.0},
            {"s": "SOL", "v": "OKX", "ac": "CRYPTO", "iid": okx_iid, "ih": 8, "ns": t_exit + 2 * HOUR, "r8": 0.1, "r24": 0.1, "cr": 0.1, "mp": 100.02, "b": 100.00, "a": 100.04, "v24": 2_000_000.0, "v1": 50_000.0, "oi": 1_000_000.0},
        ]}],
    )
    _write_gz(
        tdir / "fast_bbo_20270116.jsonl.gz",
        [
            {"ts": t_exit + 0.4, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t_exit + 0.5, "iid": okx_iid, "b": 100.00, "a": 100.04, "m": 100.02},
            {"ts": t_exit + 1.0, "iid": hl_iid, "b": 100.03, "a": 100.05, "m": 100.04},
            {"ts": t_exit + 2.0, "iid": hl_iid, "b": 100.05, "a": 100.07, "m": 100.06},
        ],
    )
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    gated_plan = replace(base_plan, policy=replace(base_plan.policy, min_oi_usd=D("200000")))
    rep = replay_tape(tape_dir=tdir, plan=gated_plan, execution_mode="hybrid")
    assert rep["summary"]["total_trades"] == 1
    assert rep["summary"]["open_positions_count"] == 0
    assert rep["summary"]["maker_orders_submitted"] == 2
    assert rep["summary"]["maker_orders_filled"] == 2
    assert rep["summary"]["taker_orders_submitted"] == 2
