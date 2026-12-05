"""Comprehensive unit, loopback WebSocket, paper E2E, and safety tests for Gate.io USDT-M."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal
import gzip
import json
import os
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.replay_carry_tape import _decode_slow_snapshot
from src.carry.account_reader import CarryStartupAccountReader, StartupSnapshotError
from src.carry.cli import main as carry_cli_main
from src.carry.config import (
    CEX_VENUES,
    PAPER_ONLY_VENUES,
    SUPPORTED_VENUES,
    CarryConfigError,
    CarryPolicy,
    load_carry_plan,
)
from src.carry.funding_feed import HOUR, LegMarketInfo, PublicCarryFeed, SlowPollError, parse_gate_tickers
from src.carry.gate_feed import (
    GatePublicQuoteFeed,
    gate_instrument_id,
    gate_raw_symbol,
    parse_gate_contracts,
)
from src.carry.ledger import CarryLedger
from src.carry.recorder import CarryRecorder
from src.carry.runtime import (
    _create_carry_strategy,
    build_data_clients,
    build_execution_clients,
    build_live_node,
    run_node,
)
from src.carry.signal import (
    InstrumentSpec,
    _cex_entry_blackout_hit,
    align_leg_quantities,
    evaluate_entry_candidates,
    should_exit_carry_decay,
)
from tests.test_carry_bitget import _LoopbackWsServer, _wait_until
from tests.test_carry_mvp import _make_leg

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[1]


def test_gate_config_registry_fingerprints_and_paper_template(tmp_path: Path) -> None:
    assert "GATE" in SUPPORTED_VENUES
    assert "GATE" in CEX_VENUES
    assert "GATE" not in PAPER_ONLY_VENUES
    assert PAPER_ONLY_VENUES == frozenset()

    # Existing 4-venue & 5-venue configs preserve identical fingerprints & omit GATE
    live_plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    paper_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    bitget_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-bitget.toml")

    for p in (paper_plan, bitget_plan):
        assert "GATE" not in dict(p.policy.maker_fee_bps_by_venue)
        assert "GATE" not in dict(p.policy.taker_fee_bps_by_venue)
    assert "GATE" in live_plan.venues
    assert dict(live_plan.policy.maker_fee_bps_by_venue)["GATE"] == D("2.0")
    assert dict(live_plan.policy.taker_fee_bps_by_venue)["GATE"] == D("5.0")

    if os.name != "nt":
        assert (
            replace(live_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/live.sqlite3")).fingerprint()
            == "293a9533d390c6bd481e913e433ad0aad2fb6be44f8731b4fc611619551ed522"
        )
        assert (
            replace(paper_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper.sqlite3")).fingerprint()
            == "8a000727ac1d0ca2f466ac61c3237c20837bfe2557490b02cffa9542427b7481"
        )
        assert (
            replace(bitget_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper-bitget.sqlite3")).fingerprint()
            == "f704411754bd2e38351f0611b30b37add00aadb1d84280ad3359072ccabc8a84"
        )

    # Default CarryPolicy() resolves GATE via _EXTRA_DEFAULT_* without altering base fingerprints
    default_pol = CarryPolicy()
    assert default_pol.fee_pair_rt_bps("HL", "GATE") == D("2") * (D("1.5") + D("5.0")) + D("8")
    assert default_pol.fee_pair_rt_bps("GATE", "OKX") == D("2") * (D("2.0") + D("5.0")) + D("4")

    # Standalone 6-venue paper template matches #176 risk/exit settings from carry-paper-bitget.toml
    gate_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-gate.toml")
    assert gate_plan.mode == "paper"
    assert gate_plan.venues == ("HL", "LIGHTER", "OKX", "BYBIT", "BITGET", "GATE")
    assert gate_plan.state_path.name == "paper-gate.sqlite3"
    assert gate_plan.runtime.record_dir is not None and gate_plan.runtime.record_dir.name == "tape-paper-gate"
    assert dict(gate_plan.policy.maker_fee_bps_by_venue)["GATE"] == D("2.0")
    assert dict(gate_plan.policy.taker_fee_bps_by_venue)["GATE"] == D("5.0")
    assert gate_plan.policy.route_scope == bitget_plan.policy.route_scope == "ALL"
    assert gate_plan.policy.cex_exit_defer_dual_leg_net == bitget_plan.policy.cex_exit_defer_dual_leg_net is True
    assert gate_plan.risk == bitget_plan.risk
    assert gate_plan.runtime.watch_top_k == bitget_plan.runtime.watch_top_k == 30
    assert gate_plan.runtime.max_close_cross_spread_bps == bitget_plan.runtime.max_close_cross_spread_bps == D("150")
    assert gate_plan.runtime.close_vacuum_defer_max_secs == bitget_plan.runtime.close_vacuum_defer_max_secs == 180

    # Extra venue fee defaults inject only when GATE is active in venues
    minimal_toml = tmp_path / "gate_min.toml"
    minimal_toml.write_text(
        'schema_version = 1\nmode = "paper"\nstate_path = "s.sqlite3"\nvenues = ["HL", "GATE"]\n',
        encoding="utf-8",
    )
    min_plan = load_carry_plan(minimal_toml)
    assert dict(min_plan.policy.maker_fee_bps_by_venue)["GATE"] == D("2.0")
    assert dict(min_plan.policy.taker_fee_bps_by_venue)["GATE"] == D("5.0")


def test_gate_contract_parser_quanto_multiplier_and_align_leg_quantities() -> None:
    assert gate_instrument_id("btc_usdt") == "BTC_USDT-PERP.GATE"
    assert gate_raw_symbol("BTC_USDT-PERP.GATE") == "BTC_USDT"
    with pytest.raises(ValueError):
        gate_raw_symbol("BTCUSDT-PERP.BITGET")
    with pytest.raises(ValueError):
        gate_instrument_id("BAD/SYM")

    contracts = parse_gate_contracts(
        [
            {
                "name": "BTC_USDT",
                "type": "direct",
                "status": "trading",
                "in_delisting": False,
                "is_pre_market": False,
                "enable_decimal": False,
                "order_size_min": 1,
                "quanto_multiplier": "0.0001",
                "order_price_round": "0.1",
                "funding_interval": 28800,
                "funding_next_apply": 1800003600,
                "funding_rate": "0.00005",
                "position_size": 295805501,
                "contract_type": "",
            },
            {
                "name": "ETH_USDT",
                "type": "direct",
                "status": "trading",
                "in_delisting": False,
                "is_pre_market": False,
                "enable_decimal": True,
                "order_size_min": "0.1",
                "quanto_multiplier": "0.01",
                "order_price_round": "0.01",
                "funding_interval": 14400,
                "funding_next_apply": 1800003600,
                "funding_rate": "0.0001",
                "position_size": 38452126,
                "contract_type": "",
            },
            {
                # Missing X-Gate-Size-Decimal fallback: enable_decimal=True with order_size_min=0 -> 0.1
                "name": "SOL_USDT",
                "type": "direct",
                "status": "trading",
                "in_delisting": False,
                "is_pre_market": False,
                "enable_decimal": True,
                "order_size_min": 0,
                "quanto_multiplier": "1",
                "order_price_round": "0.01",
                "funding_interval": 3600,
                "funding_next_apply": 1800003600,
                "funding_rate": "-0.00002",
                "position_size": "3401559",
                "contract_type": "",
            },
            {
                "name": "DOGE_USDT",
                "type": "direct",
                "status": "trading",
                "in_delisting": False,
                "is_pre_market": False,
                "enable_decimal": False,
                "order_size_min": 1,
                "quanto_multiplier": "10",
                "order_price_round": "0.00001",
                "funding_interval": 28800,
                "funding_next_apply": 1800003600,
                "funding_rate": "0.00008",
                "position_size": 132904728,
                "contract_type": "",
            },
            {
                "name": "PEPE_USDT",
                "type": "direct",
                "status": "trading",
                "in_delisting": False,
                "is_pre_market": False,
                "enable_decimal": True,
                "order_size_min": "0.1",
                "quanto_multiplier": "10000000",
                "order_price_round": "0.000000001",
                "funding_interval": 7200,
                "funding_next_apply": 1800003600,
                "funding_rate": "0.0002",
                "position_size": "871456",
                "contract_type": "",
            },
            {
                "name": "TSLA_USDT",
                "type": "direct",
                "status": "delisting",
                "in_delisting": True,
                "is_pre_market": False,
                "enable_decimal": False,
                "order_size_min": 1,
                "quanto_multiplier": "0.1",
                "order_price_round": "0.01",
                "funding_interval": 14400,
                "contract_type": "stocks",
            },
            {
                "name": "OPENAI_USDT",
                "type": "direct",
                "status": "trading",
                "in_delisting": False,
                "is_pre_market": True,
                "order_size_min": 1,
                "quanto_multiplier": "1",
                "order_price_round": "0.01",
            },
            {
                "name": "DEAD_USDT",
                "type": "direct",
                "status": "delisted",
                "order_size_min": 1,
                "quanto_multiplier": "1",
                "order_price_round": "0.01",
            },
            {
                "name": "PRE_USDT",
                "type": "direct",
                "status": "prelaunch",
                "order_size_min": 1,
                "quanto_multiplier": "1",
                "order_price_round": "0.01",
            },
            {
                "name": "BTC_USD",
                "type": "inverse",
                "status": "trading",
                "order_size_min": 1,
                "quanto_multiplier": "1",
                "order_price_round": "0.1",
            },
        ]
    )
    assert set(contracts.keys()) == {"BTC_USDT", "ETH_USDT", "SOL_USDT", "DOGE_USDT", "PEPE_USDT", "TSLA_USDT"}

    btc_spec, btc_meta = contracts["BTC_USDT"]
    assert btc_spec.instrument_id == "BTC_USDT-PERP.GATE"
    assert btc_spec.venue == "GATE"
    assert btc_spec.size_increment == D("1")
    assert btc_spec.min_quantity == D("1")
    assert btc_spec.contract_multiplier == D("0.0001")
    assert btc_spec.base_step == D("0.0001")
    assert btc_spec.price_increment == D("0.1")
    assert btc_spec.close_only is False
    assert btc_meta["fund_interval_h"] == 8 and btc_meta["asset_class"] == "CRYPTO"

    eth_spec, _ = contracts["ETH_USDT"]
    assert eth_spec.size_increment == D("0.1")
    assert eth_spec.min_quantity == D("0.1")
    assert eth_spec.contract_multiplier == D("0.01")
    assert eth_spec.base_step == D("0.001")

    sol_spec, sol_meta = contracts["SOL_USDT"]
    assert sol_spec.size_increment == D("0.1")
    assert sol_spec.min_quantity == D("0.1")
    assert sol_meta["fund_interval_h"] == 1

    doge_spec, _ = contracts["DOGE_USDT"]
    assert doge_spec.size_increment == D("1")
    assert doge_spec.contract_multiplier == D("10")
    assert doge_spec.base_step == D("10")

    pepe_spec, pepe_meta = contracts["PEPE_USDT"]
    assert pepe_spec.size_increment == D("0.1")
    assert pepe_spec.contract_multiplier == D("10000000")
    assert pepe_spec.base_step == D("1000000")
    assert pepe_meta["fund_interval_h"] == 2

    tsla_spec, tsla_meta = contracts["TSLA_USDT"]
    assert tsla_spec.close_only is True
    assert tsla_meta["is_rwa"] is True and tsla_meta["asset_class"] == "RWA"

    # Cross-venue alignment: Gate BTC (0.0001 BTC/contract) vs HL BTC (0.00001 BTC step)
    hl_btc = InstrumentSpec("BTC-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.00001"), price_increment=D("0.1"))
    aligned_btc, err_btc = align_leg_quantities(btc_spec, hl_btc, target_usd=D("50"), mid_price=D("60000"))
    assert err_btc is None and aligned_btc is not None
    assert aligned_btc.long_qty_contracts == D("8")  # 8 contracts * 0.0001 = 0.0008 BTC ($48)
    assert aligned_btc.long_base_qty == D("0.0008")
    assert aligned_btc.short_base_qty == D("0.0008")
    assert aligned_btc.short_qty_contracts == D("0.0008")
    assert aligned_btc.mismatch_pct == D("0")

    # Cross-venue alignment: Gate DOGE (10 DOGE/contract) vs Bybit DOGE (1 DOGE step)
    byb_doge = InstrumentSpec("DOGEUSDT-LINEAR.BYBIT", "BYBIT", size_increment=D("1"), price_increment=D("0.00001"))
    aligned_doge, err_doge = align_leg_quantities(byb_doge, doge_spec, target_usd=D("50"), mid_price=D("0.06"))
    assert err_doge is None and aligned_doge is not None
    assert aligned_doge.short_qty_contracts == D("83")  # 83 * 10 = 830 DOGE ($49.80)
    assert aligned_doge.short_base_qty == D("830")
    assert aligned_doge.long_qty_contracts == D("830")
    assert aligned_doge.long_base_qty == D("830")

    # Cross-venue alignment: Gate ETH (0.1 * 0.01 = 0.001 ETH) vs OKX ETH (0.01 * 0.1 = 0.001 ETH)
    okx_eth = InstrumentSpec("ETH-USDT-SWAP.OKX", "OKX", size_increment=D("0.01"), contract_multiplier=D("0.1"), price_increment=D("0.01"))
    aligned_eth, err_eth = align_leg_quantities(eth_spec, okx_eth, target_usd=D("50"), mid_price=D("1650"))
    assert err_eth is None and aligned_eth is not None
    assert aligned_eth.long_base_qty == aligned_eth.short_base_qty == D("0.030")
    assert aligned_eth.long_qty_contracts == D("3.0")
    assert aligned_eth.short_qty_contracts == D("0.30")

    # Minimum lot exceeds target_usd rejection (1 contract of PEPE = 10M * 0.1 * $0.0000035 = $3.5, vs 100-contract min lot = $350)
    big_min_spec = replace(btc_spec, min_quantity=D("10"))
    none_res, err_min = align_leg_quantities(big_min_spec, hl_btc, target_usd=D("50"), mid_price=D("60000"))
    assert none_res is None and err_min == "min_lot_exceeds_target_usd"


def test_parse_gate_tickers_one_sided_oi_and_intervals() -> None:
    now_s = 1_800_000_000
    contracts = [
        {
            "name": "BTC_USDT", "type": "direct", "status": "trading", "in_delisting": False, "is_pre_market": False,
            "enable_decimal": False, "order_size_min": 1, "quanto_multiplier": "0.0001", "order_price_round": "0.1",
            "funding_interval": 28800, "funding_next_apply": now_s + 7200, "position_size": 295805501, "contract_type": "",
        },
        {
            "name": "FALLBACK_USDT", "type": "direct", "status": "trading", "in_delisting": False, "is_pre_market": False,
            "enable_decimal": False, "order_size_min": 1, "quanto_multiplier": "0.1", "order_price_round": "0.01",
            "funding_interval": 14400, "funding_next_apply": now_s + 3600, "contract_type": "",  # no position_size -> 0.5 * total_size
        },
        {
            "name": "ZERO_USDT", "type": "direct", "status": "trading", "in_delisting": False, "is_pre_market": False,
            "enable_decimal": True, "order_size_min": "0.1", "quanto_multiplier": "1", "order_price_round": "0.01",
            "funding_interval": 3600, "funding_next_apply": now_s + 1800, "position_size": 0, "contract_type": "",
        },
        {
            "name": "BAD_USDT", "type": "direct", "status": "trading", "in_delisting": False, "is_pre_market": False,
            "enable_decimal": False, "order_size_min": 1, "quanto_multiplier": "10", "order_price_round": "0.001",
            "funding_interval": 7200, "funding_next_apply": now_s + 1800, "position_size": -5, "contract_type": "",
        },
        {
            "name": "DELIST_USDT", "type": "direct", "status": "trading", "in_delisting": True, "is_pre_market": False,
            "enable_decimal": False, "order_size_min": 1, "quanto_multiplier": "1", "order_price_round": "0.01",
            "funding_interval": 28800, "position_size": 100, "contract_type": "",
        },
    ]
    tickers = [
        {
            "contract": "BTC_USDT", "mark_price": "59400", "highest_bid": "59399.9", "lowest_ask": "59400.1",
            "funding_rate": "0.0008", "volume_24h_settle": "3661361887", "total_size": "591612762",  # 2x
        },
        {
            "contract": "FALLBACK_USDT", "mark_price": "100", "highest_bid": "99.9", "lowest_ask": "100.1",
            "funding_rate": "0.0004", "volume_24h_settle": "2000000", "total_size": "5000",
        },
        {
            "contract": "ZERO_USDT", "mark_price": "10", "highest_bid": "9.99", "lowest_ask": "10.01",
            "funding_rate": "0.0001", "volume_24h_settle": "1000000", "total_size": "9999",
        },
        {
            "contract": "BAD_USDT", "mark_price": "5", "highest_bid": "4.99", "lowest_ask": "5.01",
            "funding_rate": "0.0002", "volume_24h_settle": "1000000", "total_size": "NaN",
        },
        {
            "contract": "DELIST_USDT", "mark_price": "2", "highest_bid": "1.99", "lowest_ask": "2.01",
            "funding_rate": "0.0", "volume_24h_settle": "100000", "total_size": "200",
        },
    ]

    legs = parse_gate_tickers(contracts, tickers, now_s=now_s)
    assert set(legs.keys()) == {"BTC", "FALLBACK", "ZERO", "BAD"}
    # BTC: uses unilateral position_size, NOT 2x total_size
    assert legs["BTC"].oi_usd == pytest.approx(295805501.0 * 0.0001 * 59400.0)
    assert legs["BTC"].interval_h == 8
    assert legs["BTC"].current_rate_bps_h == pytest.approx(1.0)
    assert legs["BTC"].next_settle_ts == now_s + 7200
    assert legs["BTC"].vol24_usd == pytest.approx(3661361887.0)
    # FALLBACK: halves two-sided total_size
    assert legs["FALLBACK"].oi_usd == pytest.approx(0.5 * 5000.0 * 0.1 * 100.0)
    assert legs["FALLBACK"].interval_h == 4
    assert legs["FALLBACK"].current_rate_bps_h == pytest.approx(1.0)
    # ZERO: explicit position_size=0 stays 0.0, 1h interval
    assert legs["ZERO"].oi_usd == 0.0
    assert legs["ZERO"].interval_h == 1
    assert legs["ZERO"].current_rate_bps_h == pytest.approx(1.0)
    # BAD: invalid position_size + NaN total_size -> None; 2h interval
    assert legs["BAD"].oi_usd is None
    assert legs["BAD"].interval_h == 2
    assert legs["BAD"].current_rate_bps_h == pytest.approx(1.0)

    # Close-only symbol allowed only when in priority_symbols
    legs_prio = parse_gate_tickers(contracts, tickers, now_s=now_s, close_only_symbols={"DELIST"})
    assert "DELIST" in legs_prio


def test_public_carry_feed_gate_enrichment_intervals_cache_and_errors() -> None:
    now_s = 1_800_000_000
    recorded_headers: list[tuple[str, dict[str, str] | None]] = []
    gate_pos = ["1000"]
    detail_calls = {"hl": 0, "gate": 0}
    mode = {"gate_fail": False, "hl_fail": False}

    def fake_http(url: str, body: dict | None = None, *, headers: dict[str, str] | None = None):
        if "hyperliquid" in url:
            if mode["hl_fail"]:
                raise RuntimeError("hl timeout")
            rt = (body or {}).get("type")
            if rt == "metaAndAssetCtxs":
                if (body or {}).get("dex") == "xyz":
                    return [{"universe": []}, []]
                return [
                    {"universe": [{"name": "SOL"}, {"name": "BTC"}]},
                    [
                        {"markPx": "100", "midPx": "100", "funding": "0.00001", "dayNtlVlm": "5000000", "openInterest": "2000"},
                        {"markPx": "60000", "midPx": "60000", "funding": "0.00001", "dayNtlVlm": "100000000", "openInterest": "30000"},
                    ],
                ]
            if rt == "fundingHistory":
                detail_calls["hl"] += 1
                return [{"time": (now_s - i * HOUR) * 1000, "fundingRate": "0.00001"} for i in range(1, 25)]
            if rt == "candleSnapshot":
                return [
                    {"t": (now_s - 7200) * 1000, "c": "100", "v": "10"},
                    {"t": (now_s - 3600) * 1000, "c": "100", "v": "10"},
                ]
        if "gateio.ws" in url or "gateapi.io" in url:
            recorded_headers.append((url, headers))
            if mode["gate_fail"]:
                raise RuntimeError("gate down")
            if url.endswith("/contracts"):
                return [
                    {
                        "name": "SOL_USDT", "type": "direct", "status": "trading", "in_delisting": False,
                        "is_pre_market": False, "enable_decimal": True, "order_size_min": "0.1",
                        "quanto_multiplier": "1", "order_price_round": "0.01",
                        "funding_interval": 14400, "funding_next_apply": now_s + 3600,
                        "funding_rate": "0.0008", "position_size": gate_pos[0], "contract_type": "",
                    },
                    {
                        "name": "BTC_USDT", "type": "direct", "status": "trading", "in_delisting": False,
                        "is_pre_market": False, "enable_decimal": False, "order_size_min": 1,
                        "quanto_multiplier": "0.0001", "order_price_round": "0.1",
                        "funding_interval": 28800, "funding_next_apply": now_s + 7200,
                        "funding_rate": "0.0004", "position_size": "5000000", "contract_type": "",
                    },
                ]
            if url.endswith("/tickers"):
                return [
                    {
                        "contract": "SOL_USDT", "mark_price": "100", "highest_bid": "100.18", "lowest_ask": "100.22",
                        "funding_rate": "0.0008", "volume_24h_settle": "6000000", "total_size": "2000",
                    },
                    {
                        "contract": "BTC_USDT", "mark_price": "60000", "highest_bid": "59999", "lowest_ask": "60001",
                        "funding_rate": "0.0004", "volume_24h_settle": "100000000", "total_size": "10000000",
                    },
                ]
            if "/funding_rate?contract=SOL_USDT" in url:
                detail_calls["gate"] += 1
                # 4h settlements strictly inside (now-8h, now] and (now-24h, now]: -3h, -7h, -11h, -15h, -19h, -23h
                return [{"t": now_s - (k * 4 - 1) * HOUR, "r": "0.0008"} for k in range(1, 7)]
            if "/candlesticks?contract=SOL_USDT" in url:
                return [
                    {"t": now_s - 7200, "o": "99", "h": "101", "l": "98", "c": "100.0", "v": 1000, "sum": "100000"},
                    {"t": now_s - 3600, "o": "100", "h": "102", "l": "99", "c": "100.2", "v": 2500, "sum": "250000"},
                ]
            if "/funding_rate?contract=BTC_USDT" in url:
                detail_calls["gate"] += 1
                return [{"t": now_s - (k * 8 - 1) * HOUR, "r": "0.0004"} for k in range(1, 4)]
            if "/candlesticks?contract=BTC_USDT" in url:
                # Omit "sum" to verify v * quanto_multiplier * c fallback (10000 * 0.0001 * 60000 = 60000)
                return [
                    {"t": now_s - 7200, "o": "59900", "h": "60100", "l": "59800", "c": "59950.0", "v": 5000},
                    {"t": now_s - 3600, "o": "59950", "h": "60200", "l": "59900", "c": "60000.0", "v": 10000},
                ]
        return {}

    feed = PublicCarryFeed(venues=("HL", "GATE"), http_get=fake_http)
    snap1 = feed.poll_snapshot(now_s=now_s)
    assert detail_calls == {"hl": 2, "gate": 2}
    assert snap1["SOL"]["GATE"].r8_bps_h == pytest.approx(2.0)
    assert snap1["SOL"]["GATE"].r24_bps_h == pytest.approx(2.0)
    assert snap1["SOL"]["GATE"].current_rate_bps_h == pytest.approx(2.0)
    assert snap1["SOL"]["GATE"].interval_h == 4
    assert snap1["SOL"]["GATE"].vol1h_usd == pytest.approx(250_000.0)
    assert snap1["SOL"]["GATE"].prev_1h_price == pytest.approx(100.0)
    assert snap1["SOL"]["GATE"].oi_usd == pytest.approx(1000.0 * 100.0)
    assert snap1["BTC"]["GATE"].vol1h_usd == pytest.approx(10000.0 * 0.0001 * 60000.0)
    assert snap1["BTC"]["GATE"].prev_1h_price == pytest.approx(59950.0)
    assert snap1["BTC"]["GATE"].oi_usd == pytest.approx(5_000_000.0 * 0.0001 * 60000.0)
    assert len(feed.recent_settlements("GATE", "SOL")) == 6
    assert all(h == {"X-Gate-Size-Decimal": "1"} for _u, h in recorded_headers)

    specs = feed.gate_instrument_specs()
    assert set(specs.keys()) == {"SOL_USDT-PERP.GATE", "BTC_USDT-PERP.GATE"}
    assert specs["BTC_USDT-PERP.GATE"].contract_multiplier == D("0.0001")
    assert specs["SOL_USDT-PERP.GATE"].size_increment == D("0.1")

    # Detail cache hit preserves updated bulk oi_usd
    gate_pos[0] = "1500"
    snap2 = feed.poll_snapshot(now_s=now_s + 60)
    assert detail_calls == {"hl": 2, "gate": 2}
    assert snap2["SOL"]["GATE"].oi_usd == pytest.approx(1500.0 * 100.0)
    assert snap2["SOL"]["GATE"].r8_bps_h == pytest.approx(2.0)

    # CEX entry blackout & exit deferral apply to 4h/8h Gate legs, not 1h Gate legs
    pol = load_carry_plan(REPO_ROOT / "config" / "carry-paper-gate.toml").policy
    hl_leg = snap1["SOL"]["HL"]
    gate_4h_pay = replace(snap1["SOL"]["GATE"], next_settle_ts=now_s + 600, current_rate_bps_h=-2.0)
    assert _cex_entry_blackout_hit(hl_leg, gate_4h_pay, pol, now_s) is True
    assert _cex_entry_blackout_hit(hl_leg, replace(gate_4h_pay, interval_h=1), pol, now_s) is False
    do_exit, rsn = should_exit_carry_decay(
        opened_ts=now_s - 8 * HOUR,
        leg_l=hl_leg,
        leg_s=replace(snap1["SOL"]["GATE"], interval_h=8, next_settle_ts=now_s + 600, r8_bps_h=0.1, current_rate_bps_h=2.0),
        policy=pol,
        now_s=now_s,
    )
    assert not do_exit and rsn == "defer_collect_cex_settlement"

    # Error isolation: Gate fails while HL succeeds
    mode["gate_fail"] = True
    snap3 = feed.poll_snapshot(now_s=now_s + 120)
    assert "HL" in snap3["SOL"] and "GATE" not in snap3["SOL"]
    assert "GATE" in feed.last_venue_errors

    # Single-venue Gate failure raises SlowPollError
    gate_only = PublicCarryFeed(venues=("GATE",), environment="testnet", http_get=fake_http)
    with pytest.raises(SlowPollError):
        gate_only.poll_snapshot(now_s=now_s)


def test_gate_public_quote_feed_loopback_ws_subscribe_ping_retry_and_reconnect() -> None:
    sub_frames: list[dict[str, Any]] = []
    ping_count = [0]

    def on_msg(ws: Any, msg: str | bytes) -> Any:
        obj = json.loads(msg)
        if obj.get("channel") == "futures.ping":
            ping_count[0] += 1
            return ws.send(json.dumps({"time": obj["time"], "channel": "futures.pong", "event": "", "result": None}))
        if obj.get("channel") == "futures.book_ticker" and obj.get("event") in ("subscribe", "unsubscribe"):
            sub_frames.append(obj)
            if obj.get("event") == "subscribe":
                syms = obj.get("payload", [])
                if "ERR_USDT" in syms and len(sub_frames) == 1:
                    return ws.send(
                        json.dumps(
                            {
                                "channel": "futures.book_ticker",
                                "event": "subscribe",
                                "payload": syms,
                                "error": {"code": 2, "message": "temporary fail"},
                                "result": {"status": "fail"},
                            }
                        )
                    )
                return ws.send(
                    json.dumps(
                        {
                            "channel": "futures.book_ticker",
                            "event": "subscribe",
                            "payload": syms,
                            "result": {"status": "success"},
                        }
                    )
                )
        return None

    srv = _LoopbackWsServer(on_message=on_msg)
    srv.start()
    feed = GatePublicQuoteFeed(
        ws_url=srv.url,
        ping_interval_secs=0.10,
        recv_timeout_secs=1.0,
        reconnect_backoffs=(0.05,),
        sub_retry_backoffs=(0.08, 0.2),
    )
    try:
        feed.subscribe("BTC_USDT-PERP.GATE")
        feed.subscribe("ERR_USDT-PERP.GATE")
        feed.start()
        _wait_until(lambda: len(sub_frames) >= 2)
        assert sub_frames[0]["channel"] == "futures.book_ticker"
        assert sub_frames[0]["event"] == "subscribe"
        assert set(sub_frames[0]["payload"]) == {"BTC_USDT", "ERR_USDT"}
        # Failed subscribe retries automatically
        assert any(f.get("event") == "subscribe" and "ERR_USDT" in f.get("payload", []) for f in sub_frames[1:])

        # Valid update + empty ask emits timestamped invalidation + fallback time_ms
        srv.send_json(
            {
                "channel": "futures.book_ticker",
                "event": "update",
                "result": {"t": 1700000000123, "s": "BTC_USDT", "b": "59606.3", "B": 10, "a": "59606.4", "A": 5},
            }
        )
        srv.send_json(
            {
                "channel": "futures.book_ticker",
                "event": "update",
                "result": {"t": 1700000000200, "s": "BTC_USDT", "b": "59606.3", "B": 10, "a": "", "A": 0},
            }
        )
        srv.send_json(
            {
                "time_ms": 1700000000456,
                "channel": "futures.book_ticker",
                "event": "update",
                "result": {"s": "BTC_USDT", "b": "59607.0", "B": 5, "a": "59607.5", "A": 5},
            }
        )
        _wait_until(lambda: ping_count[0] >= 1 and len(feed._quote_queue.queue) >= 3)
        quotes = feed.drain_quotes()
        assert quotes == [
            ("BTC_USDT-PERP.GATE", 59606.3, 59606.4, 1700000000123 * 1_000_000),
            ("BTC_USDT-PERP.GATE", 0.0, 0.0, 1700000000200 * 1_000_000),
            ("BTC_USDT-PERP.GATE", 59607.0, 59607.5, 1700000000456 * 1_000_000),
        ]

        # Dynamic unsubscribe sends unsubscribe frame
        feed.unsubscribe("ERR_USDT-PERP.GATE")
        _wait_until(lambda: any(f.get("event") == "unsubscribe" and f.get("payload") == ["ERR_USDT"] for f in sub_frames))

        # Reconnect replays remaining active subscriptions
        feed.subscribe("ETH_USDT-PERP.GATE")
        _wait_until(lambda: any(f.get("event") == "subscribe" and "ETH_USDT" in f.get("payload", []) for f in sub_frames))
        prev_len = len(sub_frames)
        srv.kick_all()
        _wait_until(lambda: srv.connection_count >= 2 and len(sub_frames) > prev_len)
        replayed = {s for f in sub_frames[prev_len:] if f.get("event") == "subscribe" for s in f.get("payload", [])}
        assert replayed == {"BTC_USDT", "ETH_USDT"}
        assert len(srv.connection_headers) >= 2
        assert all(h.get("x-gate-size-decimal") == "1" for h in srv.connection_headers)
    finally:
        feed.stop(timeout=2.0)
        srv.stop()
    assert not feed.alive()


def test_gate_strategy_paper_full_cycle_quanto_pnl_and_recorder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-gate.toml")
    now_s = 1_800_000_000
    clock = [float(now_s)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    led = CarryLedger(tmp_path / "paper_gate.sqlite3", gate_plan.fingerprint(), ledger_domain="paper")
    rec_dir = tmp_path / "tape"
    rec = CarryRecorder(rec_dir)
    pub_feed = GatePublicQuoteFeed(ws_url="ws://127.0.0.1:9")
    strat = _create_carry_strategy(gate_plan, led, mode="paper", recorder=rec, gate_quote_feed=pub_feed)

    # Mock Nautilus cache / subscribe_quotes / logger cleanly for isolated unit testing
    sub_calls: list[str] = []
    unsub_calls: list[str] = []
    monkeypatch.setattr(strat, "subscribe_quotes", lambda iid: sub_calls.append(str(iid)), raising=False)
    monkeypatch.setattr(strat, "unsubscribe_quotes", lambda iid: unsub_calls.append(str(iid)), raising=False)
    monkeypatch.setattr(type(strat), "cache", property(lambda _s: SimpleNamespace(instruments=lambda: [])))
    monkeypatch.setattr(
        type(strat),
        "log",
        property(lambda _s: SimpleNamespace(info=lambda _m: None, warning=lambda _m: None, error=lambda _m: None, debug=lambda _m: None)),
    )

    spec_hl = InstrumentSpec("BTC-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.00001"), price_increment=D("0.1"))
    spec_gate = InstrumentSpec(
        "BTC_USDT-PERP.GATE",
        "GATE",
        size_increment=D("1"),
        contract_multiplier=D("0.0001"),
        min_quantity=D("1"),
        price_increment=D("0.1"),
    )
    strat.feed._gate_specs = {spec_gate.instrument_id: spec_gate}
    assert strat.paper_gateway is not None
    strat.paper_gateway.register_spec(spec_hl, D("60000"))
    strat.live_mids[spec_hl.instrument_id] = 60000.0
    strat.live_quotes[spec_hl.instrument_id] = (59999.0, 60001.0)
    strat.live_quote_ts[spec_hl.instrument_id] = float(now_s)
    strat.live_mid_ts[spec_hl.instrument_id] = float(now_s)
    strat.paper_gateway.update_quote(spec_hl.instrument_id, D("59999"), D("60001"))

    # Verify _specs_from_cache registers Gate spec (even before live_mids) and keeps HL spec accessible
    merged_gate = strat._specs_from_cache()
    assert merged_gate[spec_gate.instrument_id].contract_multiplier == D("0.0001")
    assert strat.paper_gateway.specs[spec_gate.instrument_id].contract_multiplier == D("0.0001")
    strat._specs_from_cache = lambda: {
        spec_hl.instrument_id: spec_hl,
        spec_gate.instrument_id: spec_gate,
    }

    # Feed Gate quote via GatePublicQuoteFeed -> _drain_external_events -> _ingest_quote -> recorder + PaperVenueGateway
    pub_feed._enqueue_quote((spec_gate.instrument_id, 60118.0, 60122.0, now_s * 1_000_000_000))
    strat._drain_external_events()
    assert strat.live_quotes[spec_gate.instrument_id] == (60118.0, 60122.0)

    hl_open = LegMarketInfo(
        venue="HL", symbol="BTC", raw_symbol="BTC", instrument_id=spec_hl.instrument_id,
        asset_class="CRYPTO", interval_h=1, next_settle_ts=now_s + HOUR, r8_bps_h=0.0, r24_bps_h=0.0,
        current_rate_bps_h=0.0, mark_price=60000.0, prev_1h_price=60000.0, bid=59999.0, ask=60001.0,
        vol24_usd=100_000_000.0, vol1h_usd=5_000_000.0, fetched_ts=now_s, oi_usd=2_000_000_000.0,
    )
    gate_open = LegMarketInfo(
        venue="GATE", symbol="BTC", raw_symbol="BTC_USDT", instrument_id=spec_gate.instrument_id,
        asset_class="CRYPTO", interval_h=8, next_settle_ts=now_s + 4 * HOUR, r8_bps_h=2.5, r24_bps_h=2.5,
        current_rate_bps_h=2.5, mark_price=60120.0, prev_1h_price=60000.0, bid=60118.0, ask=60122.0,
        vol24_usd=100_000_000.0, vol1h_usd=5_000_000.0, fetched_ts=now_s, oi_usd=1_800_000_000.0,
    )
    strat._apply_slow_snapshot({"BTC": {"HL": hl_open, "GATE": gate_open}}, poll_ts_s=now_s)
    assert spec_gate.instrument_id in pub_feed._desired_subs
    assert spec_hl.instrument_id in sub_calls and spec_gate.instrument_id not in sub_calls

    active = led.active_positions()
    assert len(active) == 1
    pid = next(iter(active))
    assert active[pid]["long_venue"] == "HL" and active[pid]["short_venue"] == "GATE"

    # Simulate HL maker fill crossing BBO -> triggers Gate short IOC hedge in contracts (8 contracts = 0.0008 BTC)
    clock[0] = float(now_s + 2)
    strat._ingest_quote(spec_hl.instrument_id, 59997.0, 59998.0, (now_s + 2) * 1_000_000_000)
    # Drive remaining slice up to leg_notional_usd=100 ($50 slice 2) via fast-risk timer
    gate_open_ord = next(
        o for o in strat.paper_gateway.orders.values() if o["instrument_id"] == spec_gate.instrument_id
    )
    assert gate_open_ord["filled_base_qty"] == D("0.0008")
    clock[0] = float(now_s + 5)
    strat._on_fast_risk_timer(None)
    clock[0] = float(now_s + 6)
    strat._ingest_quote(spec_hl.instrument_id, 59996.0, 59997.0, (now_s + 6) * 1_000_000_000)
    clock[0] = float(now_s + 7)
    strat._on_fast_risk_timer(None)
    pos_open = led.active_positions()[pid]
    assert pos_open["status"] == "OPEN"
    assert D(pos_open["long_base_qty"]) == D("0.0016")
    assert D(pos_open["short_base_qty"]) == D("0.0016")

    # Book Gate funding settlement at +4h (positive rate = 20 bps -> short GATE receives)
    t_settle = now_s + 4 * HOUR
    strat.feed._detail_cache[("GATE", "BTC")] = {
        "fetched_ts": t_settle,
        "r8": 2.5,
        "r24": 2.5,
        "current_rate_bps_h": 2.5,
        "iv": 8,
        "next_settle_ts": now_s + 12 * HOUR,
        "prev_1h_price": 60000.0,
        "vol1h_usd": 5_000_000.0,
        "settle_events": ((t_settle, 20.0),),
    }
    clock[0] = float(t_settle + 10)
    strat._apply_slow_snapshot(
        {
            "BTC": {
                "HL": replace(hl_open, fetched_ts=t_settle + 10),
                "GATE": replace(gate_open, fetched_ts=t_settle + 10, next_settle_ts=now_s + 12 * HOUR),
            }
        },
        poll_ts_s=t_settle + 10,
    )
    assert led.get_position_funding_pnl(pid) > D("0")

    # After min_hold_h=6h, carry decays -> sliced close completes and marks position CLOSED
    t_close = now_s + 7 * HOUR
    clock[0] = float(t_close)
    strat._ingest_quote(spec_hl.instrument_id, 59999.0, 60001.0, t_close * 1_000_000_000)
    pub_feed._enqueue_quote((spec_gate.instrument_id, 60118.0, 60122.0, t_close * 1_000_000_000))
    strat._drain_external_events()
    strat._apply_slow_snapshot(
        {
            "BTC": {
                "HL": replace(hl_open, fetched_ts=t_close, r8_bps_h=0.0),
                "GATE": replace(gate_open, fetched_ts=t_close, r8_bps_h=0.0, current_rate_bps_h=0.0, next_settle_ts=now_s + 12 * HOUR),
            }
        },
        poll_ts_s=t_close,
    )
    assert led.active_positions()[pid]["status"] == "CLOSING"

    # Cross HL close makers (anchored to Gate mid ~60120) twice -> triggers Gate BUY IOC reduce-only close in contracts
    for idx, dt in enumerate((1, 3)):
        clock[0] = float(t_close + dt)
        px_b = 60125.0 + idx
        strat._ingest_quote(spec_hl.instrument_id, px_b, px_b + 1.0, (t_close + dt) * 1_000_000_000)
        clock[0] = float(t_close + dt + 1)
        strat._on_fast_risk_timer(None)

    assert pid not in led.active_positions()
    closed_row = dict(led.conn.execute("SELECT * FROM positions WHERE position_id=?", (pid,)).fetchone())
    assert closed_row["status"] == "CLOSED"
    assert closed_row["close_reason"] == "carry_decay"
    assert D(closed_row["funding_pnl_usd"]) > D("0")
    assert D(closed_row["fee_usd"]) > D("0")
    assert D(closed_row["realized_pnl_usd"]) == (
        D(closed_row["price_pnl_usd"]) + D(closed_row["funding_pnl_usd"]) - D(closed_row["fee_usd"])
    )
    gate_orders = [
        dict(r)
        for r in led.conn.execute(
            "SELECT * FROM orders WHERE position_id=? AND venue='GATE' ORDER BY created_ts ASC",
            (pid,),
        ).fetchall()
    ]
    assert len(gate_orders) == 4
    assert all(D(o["qty_contracts"]) == D("8") and D(o["base_qty"]) == D("0.0008") for o in gate_orders)

    # Verify unsubscribe hysteresis routes .GATE unsubscribe to GatePublicQuoteFeed
    t_unsub = t_close + 700
    clock[0] = float(t_unsub)
    strat._apply_slow_snapshot({}, poll_ts_s=t_unsub)
    assert spec_gate.instrument_id not in pub_feed._desired_subs
    assert spec_hl.instrument_id in unsub_calls and spec_gate.instrument_id not in unsub_calls

    # Verify recorder captured slow_snapshots (with Gate oi/r8/r24) and fast_bbo (with .GATE)
    rec.close()
    slow_file = next(rec_dir.glob("slow_snapshots_*.jsonl.gz"))
    fast_file = next(rec_dir.glob("fast_bbo_*.jsonl.gz"))
    with gzip.open(slow_file, "rt", encoding="utf-8") as fh:
        slow_rows = [json.loads(line) for line in fh]
    with gzip.open(fast_file, "rt", encoding="utf-8") as fh:
        fast_rows = [json.loads(line) for line in fh]
    assert any(leg["v"] == "GATE" and leg["oi"] == pytest.approx(1_800_000_000.0) for row in slow_rows for leg in row["legs"])
    assert any(row["iid"] == spec_gate.instrument_id for row in fast_rows)
    decoded = _decode_slow_snapshot(slow_rows[0], now_s)
    assert decoded["BTC"]["GATE"].oi_usd == pytest.approx(1_800_000_000.0)
    led.close()


def test_gate_safety_boundary_refuses_live_and_readonly(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gate_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-gate.toml")

    # build_data_clients & build_execution_clients skip GATE cleanly (same as BITGET)
    assert build_data_clients(replace(gate_plan, venues=("GATE",))) == []
    assert build_execution_clients(replace(gate_plan, venues=("GATE",)), environ={}) == []

    # Account reader fails closed on missing GATE credentials (no paper-only block)
    with pytest.raises(StartupSnapshotError, match="GATE_API_KEY"):
        CarryStartupAccountReader(environment="mainnet", environ={}).fetch_startup_snapshot(("GATE",))

    # Live strategy constructs GateVenueGateway + RoutingVenueGateway cleanly; readonly keeps GateVenueGateway None
    for m in ("live", "readonly"):
        m_plan = replace(gate_plan, mode=m, state_path=tmp_path / f"{m}.sqlite3")
        led = CarryLedger(tmp_path / f"led_{m}.sqlite3", m_plan.fingerprint(), ledger_domain="live")
        try:
            strat = _create_carry_strategy(m_plan, led, mode=m)
            if m == "live":
                assert strat.gate_gateway is not None
                assert strat.gateway is not strat.gate_gateway
                assert strat.gateway.venue_gateways.get("GATE") is strat.gate_gateway
            else:
                assert strat.gate_gateway is None
        finally:
            led.close()

    # CLI allows --dry-run on readonly/live with GATE, and still requires --execute-live for --mode live --run
    for m, extra_flags, exp_rc in (
        ("readonly", ["--dry-run"], 0),
        ("live", ["--dry-run"], 0),
        ("live", ["--run"], 2),
    ):
        cfg = tmp_path / f"gate_{m}_{extra_flags[0].lstrip('-')}.toml"
        cfg.write_text(
            f'schema_version = 1\nmode = "{m}"\nstate_path = "s.sqlite3"\nvenues = ["HL", "GATE"]\n',
            encoding="utf-8",
        )
        rc = carry_cli_main(["--config", str(cfg), *extra_flags])
        capsys.readouterr()
        assert rc == exp_rc


def test_gate_empty_book_side_invalidates_strategy_and_blocks_paper_ioc_until_bbo_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-gate.toml")
    now_s = 1_800_000_000
    clock = [float(now_s + 2)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    led = CarryLedger(tmp_path / "empty_book.sqlite3", gate_plan.fingerprint(), ledger_domain="paper")
    pub_feed = GatePublicQuoteFeed(ws_url="ws://127.0.0.1:9")
    strat = _create_carry_strategy(gate_plan, led, mode="paper", gate_quote_feed=pub_feed)
    monkeypatch.setattr(
        type(strat),
        "log",
        property(lambda _s: SimpleNamespace(info=lambda _m: None, warning=lambda _m: None, error=lambda _m: None, debug=lambda _m: None)),
    )
    try:
        iid = "BTC_USDT-PERP.GATE"
        spec_gate = InstrumentSpec(iid, "GATE", size_increment=D("1"), contract_multiplier=D("0.0001"), price_increment=D("0.1"))
        assert strat.paper_gateway is not None
        strat.paper_gateway.register_spec(spec_gate)

        # 1. Valid two-sided BBO 100/101 at T
        pub_feed._handle_public_message(
            json.dumps(
                {
                    "channel": "futures.book_ticker",
                    "event": "update",
                    "result": {"t": now_s * 1000, "s": "BTC_USDT", "b": "100", "B": 5, "a": "101", "A": 5},
                }
            )
        )
        strat._drain_external_events()
        assert strat.live_quotes[iid] == (100.0, 101.0)
        assert strat.paper_gateway.quotes[iid] == (D("100"), D("101"))

        # 2. Out-of-order older invalidation (T - 1) must NOT evict newer valid quote
        pub_feed._handle_public_message(
            json.dumps(
                {
                    "channel": "futures.book_ticker",
                    "event": "update",
                    "result": {"t": (now_s - 1) * 1000, "s": "BTC_USDT", "b": "100", "B": 5, "a": "", "A": 0},
                }
            )
        )
        strat._drain_external_events()
        assert strat.live_quotes[iid] == (100.0, 101.0)

        # 3. Newer empty ask (T + 1) evicts quote from strategy AND PaperVenueGateway, blocking BUY IOC
        pub_feed._handle_public_message(
            json.dumps(
                {
                    "channel": "futures.book_ticker",
                    "event": "update",
                    "result": {"t": (now_s + 1) * 1000, "s": "BTC_USDT", "b": "100", "B": 5, "a": "", "A": 0},
                }
            )
        )
        strat._drain_external_events()
        assert iid not in strat.live_quotes
        assert iid not in strat.live_quote_ts
        assert iid not in strat.live_mids
        assert iid not in strat.live_mid_ts
        assert iid not in strat.paper_gateway.quotes
        assert iid not in strat.paper_gateway.mids

        ack_blocked = strat.paper_gateway.submit_limit(
            client_order_id="ioc-empty-ask",
            venue="GATE",
            instrument_id=iid,
            side="BUY",
            qty_contracts=D("1"),
            price=D("101"),
            post_only=False,
            ioc=True,
            reduce_only=False,
        )
        assert ack_blocked.status == "CANCELED"
        assert ack_blocked.reason == "ioc_unfilled"
        assert ack_blocked.filled_base_qty == D("0")

        # 4. Older slow snapshot overlay (fetched at T) and older valid quote (T + 0.5) must NOT resurrect evicted quote
        strat.snapshot = {
            "BTC": {
                "GATE": LegMarketInfo(
                    venue="GATE", symbol="BTC", raw_symbol="BTC_USDT", instrument_id=iid,
                    asset_class="CRYPTO", interval_h=8, next_settle_ts=now_s + 3600, r8_bps_h=0.0, r24_bps_h=0.0,
                    current_rate_bps_h=0.0, mark_price=100.5, prev_1h_price=100.0, bid=100.0, ask=101.0,
                    vol24_usd=1e6, vol1h_usd=1e5, fetched_ts=now_s,
                )
            }
        }
        strat._overlay_fresh_quotes(clock[0])
        assert iid not in strat.live_mids
        assert iid not in strat.paper_gateway.quotes

        pub_feed._handle_public_message(
            json.dumps(
                {
                    "channel": "futures.book_ticker",
                    "event": "update",
                    "result": {"t": int((now_s + 0.5) * 1000), "s": "BTC_USDT", "b": "100", "B": 5, "a": "101", "A": 5},
                }
            )
        )
        strat._drain_external_events()
        assert iid not in strat.live_quotes
        assert iid not in strat.paper_gateway.quotes

        # 5. Newer valid two-sided BBO (T + 2) restores quoting and allows BUY IOC fill at 101.5
        pub_feed._handle_public_message(
            json.dumps(
                {
                    "channel": "futures.book_ticker",
                    "event": "update",
                    "result": {"t": (now_s + 2) * 1000, "s": "BTC_USDT", "b": "100.5", "B": 4, "a": "101.5", "A": 3},
                }
            )
        )
        strat._drain_external_events()
        assert strat.live_quotes[iid] == (100.5, 101.5)
        ack_ok = strat.paper_gateway.submit_limit(
            client_order_id="ioc-restored",
            venue="GATE",
            instrument_id=iid,
            side="BUY",
            qty_contracts=D("1"),
            price=D("102"),
            post_only=False,
            ioc=True,
            reduce_only=False,
        )
        assert ack_ok.status == "FILLED" and ack_ok.avg_fill_price == D("101.5")

        # 6. Zero bid size with non-empty price string also invalidates; _evict_quote clears PaperVenueGateway too
        clock[0] = float(now_s + 4)
        pub_feed._handle_public_message(
            json.dumps(
                {
                    "channel": "futures.book_ticker",
                    "event": "update",
                    "result": {"t": (now_s + 3) * 1000, "s": "BTC_USDT", "b": "100.5", "B": 0, "a": "101.5", "A": 3},
                }
            )
        )
        strat._drain_external_events()
        assert iid not in strat.live_quotes and iid not in strat.paper_gateway.quotes

        strat._ingest_quote(iid, 100.5, 101.5, (now_s + 4) * 1_000_000_000)
        assert iid in strat.paper_gateway.quotes
        strat._evict_quote(iid)
        assert iid not in strat.live_quotes and iid not in strat.paper_gateway.quotes
    finally:
        led.close()


def test_gate_non_ascii_symbol_contracts_rest_encoding_and_ws() -> None:
    now_s = 1_800_000_000
    raw_sym = "牛逼_USDT"
    expected_iid = "牛逼_USDT-PERP.GATE"
    assert gate_instrument_id(raw_sym) == expected_iid
    assert gate_raw_symbol(expected_iid) == raw_sym

    contracts = [
        {
            "name": raw_sym,
            "type": "direct",
            "status": "trading",
            "in_delisting": False,
            "is_pre_market": False,
            "enable_decimal": False,
            "order_size_min": 1,
            "quanto_multiplier": "10",
            "order_price_round": "0.000001",
            "funding_interval": 14400,
            "funding_next_apply": now_s + 3600,
            "funding_rate": "0.0002",
            "position_size": "50000",
            "contract_type": "",
        }
    ]
    tickers = [
        {
            "contract": raw_sym,
            "mark_price": "0.0011",
            "highest_bid": "0.00109",
            "lowest_ask": "0.00110",
            "funding_rate": "0.0002",
            "volume_24h_settle": "2000000",
            "total_size": "100000",
        }
    ]
    parsed_contracts = parse_gate_contracts(contracts)
    assert raw_sym in parsed_contracts
    assert parsed_contracts[raw_sym][0].instrument_id == expected_iid
    parsed_legs = parse_gate_tickers(contracts, tickers, now_s=now_s)
    assert parsed_legs["牛逼"].instrument_id == expected_iid
    assert parsed_legs["牛逼"].oi_usd == pytest.approx(50000.0 * 10.0 * 0.0011)

    requested_urls: list[str] = []

    def fake_http(url: str, body: dict | None = None, *, headers: dict[str, str] | None = None):
        requested_urls.append(url)
        assert url.isascii()
        if "hyperliquid" in url:
            rt = (body or {}).get("type")
            if rt == "metaAndAssetCtxs":
                if (body or {}).get("dex") == "xyz":
                    return [{"universe": []}, []]
                return [
                    {"universe": [{"name": "牛逼"}]},
                    [{"markPx": "0.0011", "midPx": "0.0011", "funding": "0.00001", "dayNtlVlm": "2000000", "openInterest": "10000"}],
                ]
            if rt == "fundingHistory":
                return [{"time": (now_s - HOUR) * 1000, "fundingRate": "0.00001"}]
            if rt == "candleSnapshot":
                return [
                    {"t": (now_s - 7200) * 1000, "c": "0.00108", "v": "1000"},
                    {"t": (now_s - 3600) * 1000, "c": "0.00110", "v": "2000"},
                ]
        if url.endswith("/contracts"):
            return contracts
        if url.endswith("/tickers"):
            return tickers
        if "/funding_rate?contract=%E7%89%9B%E9%80%BC_USDT" in url:
            return [{"t": now_s - 3600, "r": "0.0002"}]
        if "/candlesticks?contract=%E7%89%9B%E9%80%BC_USDT" in url:
            return [
                {"t": now_s - 7200, "o": "0.0010", "h": "0.0011", "l": "0.0010", "c": "0.00105", "v": 1000, "sum": "10500"},
                {"t": now_s - 3600, "o": "0.00105", "h": "0.00112", "l": "0.00104", "c": "0.00110", "v": 2000, "sum": "22000"},
            ]
        raise AssertionError(f"unexpected URL: {url}")

    feed = PublicCarryFeed(venues=("HL", "GATE"), http_get=fake_http)
    snap = feed.poll_snapshot(now_s=now_s)
    assert snap["牛逼"]["GATE"].r8_bps_h == pytest.approx(2.0 / 8.0)
    assert snap["牛逼"]["GATE"].vol1h_usd == pytest.approx(22000.0)
    assert any("%E7%89%9B%E9%80%BC_USDT" in u for u in requested_urls)

    # Loopback WS preserves UTF-8 payload & delivers quotes for 牛逼_USDT-PERP.GATE
    sub_frames: list[dict[str, Any]] = []

    def on_msg(ws: Any, msg: str | bytes) -> Any:
        obj = json.loads(msg)
        if obj.get("channel") == "futures.book_ticker" and obj.get("event") == "subscribe":
            sub_frames.append(obj)
            return ws.send(
                json.dumps(
                    {
                        "channel": "futures.book_ticker",
                        "event": "subscribe",
                        "payload": obj.get("payload", []),
                        "result": {"status": "success"},
                    },
                    ensure_ascii=False,
                )
            )
        return None

    srv = _LoopbackWsServer(on_message=on_msg)
    srv.start()
    ws_feed = GatePublicQuoteFeed(ws_url=srv.url, ping_interval_secs=5.0, recv_timeout_secs=1.0)
    try:
        ws_feed.subscribe(expected_iid)
        ws_feed.start()
        _wait_until(lambda: len(sub_frames) >= 1)
        assert sub_frames[0]["payload"] == [raw_sym]
        srv.send_json(
            {
                "channel": "futures.book_ticker",
                "event": "update",
                "result": {"t": 1700000001000, "s": raw_sym, "b": "0.001092", "B": 4, "a": "0.001099", "A": 13},
            }
        )
        _wait_until(lambda: len(ws_feed._quote_queue.queue) >= 1)
        assert ws_feed.drain_quotes() == [(expected_iid, 0.001092, 0.001099, 1700000001000 * 1_000_000)]
    finally:
        ws_feed.stop(timeout=2.0)
        srv.stop()


def test_gate_public_quote_feed_stop_cancels_stalled_handshake_without_subscribing() -> None:
    handshake_started = threading.Event()
    release_handshake = threading.Event()
    received_bytes: list[bytes] = []
    srv_stop: asyncio.Event | None = None
    srv_loop: asyncio.AbstractEventLoop | None = None
    ready = threading.Event()
    port_box = [0]

    def run_stall_server() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        nonlocal srv_stop, srv_loop
        srv_loop = loop

        async def _serve() -> None:
            nonlocal srv_stop
            srv_stop = asyncio.Event()

            async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                try:
                    await reader.read(4096)
                    handshake_started.set()
                    while not release_handshake.is_set() and not srv_stop.is_set():
                        await asyncio.sleep(0.02)
                    try:
                        extra = await asyncio.wait_for(reader.read(4096), timeout=0.1)
                        if extra:
                            received_bytes.append(extra)
                    except Exception:
                        pass
                finally:
                    try:
                        writer.close()
                    except Exception:
                        pass

            srv = await asyncio.start_server(_handle, "127.0.0.1", 0)
            port_box[0] = int(srv.sockets[0].getsockname()[1])
            ready.set()
            await srv_stop.wait()
            srv.close()
            await srv.wait_closed()

        try:
            loop.run_until_complete(_serve())
        finally:
            loop.close()

    t = threading.Thread(target=run_stall_server, name="test-stall-ws", daemon=True)
    t.start()
    assert ready.wait(timeout=3.0)
    feed = GatePublicQuoteFeed(ws_url=f"ws://127.0.0.1:{port_box[0]}")
    try:
        feed.subscribe("BTC_USDT-PERP.GATE")
        feed.start()
        assert handshake_started.wait(timeout=3.0)
        t0 = time.monotonic()
        feed.stop(timeout=1.0)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0
        assert not feed.alive()
        release_handshake.set()
        time.sleep(0.15)
        assert not any(b"subscribe" in chunk or b"BTC_USDT" in chunk for chunk in received_bytes)
        assert not any("connected" in msg for _lvl, msg in feed.drain_logs())
    finally:
        release_handshake.set()
        feed.stop(timeout=1.0)
        if srv_loop is not None and not srv_loop.is_closed() and srv_stop is not None:
            srv_loop.call_soon_threadsafe(srv_stop.set)
        t.join(timeout=3.0)


def test_gate_withdrawn_ask_blocks_emergency_close_market_buy_until_bbo_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-gate.toml")
    now_s = 1_800_000_000
    clock = [float(now_s + 2)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    led = CarryLedger(tmp_path / "emergency_close_empty_book.sqlite3", gate_plan.fingerprint(), ledger_domain="paper")
    pub_feed = GatePublicQuoteFeed(ws_url="ws://127.0.0.1:9")
    strat = _create_carry_strategy(gate_plan, led, mode="paper", gate_quote_feed=pub_feed)
    monkeypatch.setattr(
        type(strat),
        "log",
        property(lambda _s: SimpleNamespace(info=lambda _m: None, warning=lambda _m: None, error=lambda _m: None, debug=lambda _m: None)),
    )
    try:
        iid_hl = "BTC-USD-PERP.HYPERLIQUID"
        iid_gate = "BTC_USDT-PERP.GATE"
        spec_hl = InstrumentSpec(iid_hl, "HL", size_increment=D("0.0001"), contract_multiplier=D("1"), price_increment=D("0.1"))
        spec_gate = InstrumentSpec(iid_gate, "GATE", size_increment=D("1"), contract_multiplier=D("0.0001"), price_increment=D("0.1"))
        specs = {iid_hl: spec_hl, iid_gate: spec_gate}
        assert strat.paper_gateway is not None
        strat.paper_gateway.register_spec(spec_hl, D("60000"))
        strat.paper_gateway.register_spec(spec_gate, D("60000"))

        pid = "BTC-emclose-1"
        qty = D("0.0008")
        led.create_position(
            position_id=pid,
            symbol="BTC",
            long_venue="HL",
            short_venue="GATE",
            iid_long=iid_hl,
            iid_short=iid_gate,
            opened_ts=now_s - 600,
            entry_l=60000.0,
            entry_s=60000.0,
            entry_basis_bps=0.0,
            target_base_qty=qty,
        )
        led.update_position_status(pid, status="OPEN", ts_s=now_s - 600, long_base_qty=qty, short_base_qty=qty)

        # Seed valid two-sided BBOs at T, then withdraw Gate ask at T + 1
        strat._ingest_quote(iid_hl, 59999.0, 60001.0, now_s * 1_000_000_000)
        pub_feed._handle_public_message(
            json.dumps(
                {
                    "channel": "futures.book_ticker",
                    "event": "update",
                    "result": {"t": now_s * 1000, "s": "BTC_USDT", "b": "59999", "B": 10, "a": "60001", "A": 10},
                }
            )
        )
        strat._drain_external_events()
        pub_feed._handle_public_message(
            json.dumps(
                {
                    "channel": "futures.book_ticker",
                    "event": "update",
                    "result": {"t": (now_s + 1) * 1000, "s": "BTC_USDT", "b": "59999", "B": 10, "a": "", "A": 0},
                }
            )
        )
        strat._drain_external_events()
        assert iid_gate not in strat.live_quotes
        assert iid_gate not in strat.paper_gateway.quotes
        assert iid_gate not in strat.paper_gateway.mids

        # Trigger emergency close: HL closes cleanly, evicted Gate ask REJECTS instead of filling at Decimal("1")
        strat.controller.emergency_close_position(
            pid,
            specs=specs,
            reason="basis_stop_30m",
            now_s=now_s + 2,
            live_mids=strat.live_mids,
        )
        pos_closing = led.active_positions()[pid]
        assert pos_closing["status"] == "CLOSING"
        assert D(pos_closing["long_base_qty"]) == D("0")
        assert D(pos_closing["short_base_qty"]) == qty
        assert pid in strat.controller._active_emergency_closes

        em_orders = [
            dict(r)
            for r in led.conn.execute(
                "SELECT * FROM orders WHERE position_id=? ORDER BY created_ts ASC, rowid ASC",
                (pid,),
            ).fetchall()
        ]
        gate_rejected = [o for o in em_orders if o["role"] == "EMERGENCY_CLOSE_SHORT"]
        assert len(gate_rejected) == 1
        assert gate_rejected[0]["status"] == "REJECTED"
        assert D(gate_rejected[0]["filled_base_qty"]) == D("0")
        assert not any(
            o["instrument_id"] == iid_gate and D(o["filled_base_qty"]) > D("0")
            for o in strat.paper_gateway.orders.values()
        )

        # Advance past 2s retry backoff, restore valid Gate BBO (60000 / 60002), and reconcile retry
        clock[0] = float(now_s + 5)
        pub_feed._handle_public_message(
            json.dumps(
                {
                    "channel": "futures.book_ticker",
                    "event": "update",
                    "result": {"t": (now_s + 5) * 1000, "s": "BTC_USDT", "b": "60000", "B": 10, "a": "60002", "A": 10},
                }
            )
        )
        strat._drain_external_events()
        assert strat.live_quotes[iid_gate] == (60000.0, 60002.0)

        strat.controller.poll_active_orders(live_mids=strat.live_mids, now_s=now_s + 5, live_quotes=strat.live_quotes)
        assert pid not in led.active_positions()
        assert pid not in strat.controller._active_emergency_closes

        closed_row = dict(led.conn.execute("SELECT * FROM positions WHERE position_id=?", (pid,)).fetchone())
        assert closed_row["status"] == "CLOSED"
        assert D(closed_row["long_base_qty"]) == D("0")
        assert D(closed_row["short_base_qty"]) == D("0")

        gate_orders = [
            dict(r)
            for r in led.conn.execute(
                "SELECT * FROM orders WHERE position_id=? AND role='EMERGENCY_CLOSE_SHORT' ORDER BY rowid ASC",
                (pid,),
            ).fetchall()
        ]
        assert [o["status"] for o in gate_orders] == ["REJECTED", "FILLED"]
        assert D(gate_orders[1]["filled_base_qty"]) == qty
        assert D(gate_orders[1]["price"]) == D("60002")
        assert abs(D(closed_row["price_pnl_usd"])) < D("1")
    finally:
        led.close()


def test_gate_public_quote_feed_sub_unit_decimal_sizes_allow_emergency_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub_frames: list[dict[str, Any]] = []

    def on_msg(ws: Any, msg: str | bytes) -> Any:
        obj = json.loads(msg)
        if obj.get("channel") == "futures.book_ticker" and obj.get("event") == "subscribe":
            sub_frames.append(obj)
            return ws.send(
                json.dumps(
                    {
                        "channel": "futures.book_ticker",
                        "event": "subscribe",
                        "payload": obj.get("payload", []),
                        "result": {"status": "success"},
                    }
                )
            )
        return None

    srv = _LoopbackWsServer(on_message=on_msg)
    srv.start()
    feed = GatePublicQuoteFeed(ws_url=srv.url, ping_interval_secs=5.0, recv_timeout_secs=1.0)
    iid_gate = "BTW_USDT-PERP.GATE"
    iid_bn = "BTWUSDT-PERP.BINANCE"
    try:
        feed.subscribe(iid_gate)
        feed.start()
        _wait_until(lambda: len(sub_frames) >= 1 and len(srv.connection_headers) >= 1)
        assert srv.connection_headers[0].get("x-gate-size-decimal") == "1"

        srv.send_json(
            {
                "channel": "futures.book_ticker",
                "event": "update",
                "result": {
                    "t": 1796408843317,
                    "s": "BTW_USDT",
                    "b": "2.890397",
                    "B": "0.3",
                    "a": "2.896303",
                    "A": "0.9",
                },
            }
        )
        srv.send_json(
            {
                "channel": "futures.book_ticker",
                "event": "update",
                "result": {
                    "t": 1796408844000,
                    "s": "BTW_USDT",
                    "b": "2.890397",
                    "B": "0",
                    "a": "2.896303",
                    "A": "0.9",
                },
            }
        )
        srv.send_json(
            {
                "channel": "futures.book_ticker",
                "event": "update",
                "result": {
                    "t": 1796408845000,
                    "s": "BTW_USDT",
                    "b": "2.936148",
                    "B": "0.3",
                    "a": "2.942642",
                    "A": "0.9",
                },
            }
        )
        _wait_until(lambda: len(feed._quote_queue.queue) >= 3)
        parsed = feed.drain_quotes()
    finally:
        feed.stop(timeout=2.0)
        srv.stop()

    assert parsed == [
        (iid_gate, 2.890397, 2.896303, 1796408843317 * 1_000_000),
        (iid_gate, 0.0, 0.0, 1796408844000 * 1_000_000),
        (iid_gate, 2.936148, 2.942642, 1796408845000 * 1_000_000),
    ]

    now_s = 1796408845
    monkeypatch.setattr(time, "time", lambda: float(now_s) + 0.5)
    plan = replace(
        load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml"),
        state_path=tmp_path / "p.sqlite3",
    )
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    pub_feed = GatePublicQuoteFeed(ws_url="ws://127.0.0.1:9")
    strat = _create_carry_strategy(plan, led, mode="paper", gate_quote_feed=pub_feed)
    monkeypatch.setattr(
        type(strat),
        "log",
        property(lambda _s: SimpleNamespace(info=lambda _m: None, warning=lambda _m: None, error=lambda _m: None, debug=lambda _m: None)),
    )
    try:
        spec_gate = InstrumentSpec(
            iid_gate,
            "GATE",
            size_increment=D("0.1"),
            contract_multiplier=D("100"),
            min_quantity=D("0.1"),
            price_increment=D("0.000001"),
        )
        spec_bn = InstrumentSpec(
            iid_bn,
            "BINANCE",
            size_increment=D("1"),
            contract_multiplier=D("1"),
            min_quantity=D("1"),
            price_increment=D("0.0001"),
        )
        specs = {iid_gate: spec_gate, iid_bn: spec_bn}
        assert strat.paper_gateway is not None
        strat.paper_gateway.register_spec(spec_gate, D("2.89"))
        strat.paper_gateway.register_spec(spec_bn, D("2.94"))

        pid = "BTW-decimal-emclose-1"
        led.create_position(
            position_id=pid,
            symbol="BTW",
            long_venue="GATE",
            short_venue="BINANCE",
            iid_long=iid_gate,
            iid_short=iid_bn,
            opened_ts=now_s - 3600,
            entry_l=2.3137895,
            entry_s=2.32405,
            entry_basis_bps=44.24,
            target_base_qty=D("40.0"),
        )
        led.update_position_status(
            pid,
            status="CLOSING",
            ts_s=now_s - 2,
            long_base_qty=D("30.0"),
            short_base_qty=D("0"),
            close_reason="margin_guard_25pct",
        )

        # Ingest sub-unit quote, empty-side eviction, and sub-unit recovery in order
        for item in parsed[:2]:
            pub_feed._enqueue_quote(item)
        strat._drain_external_events()
        assert iid_gate not in strat.live_quotes

        pub_feed._enqueue_quote(parsed[2])
        strat._drain_external_events()
        assert strat.live_quotes[iid_gate] == (2.936148, 2.942642)

        strat.controller.emergency_close_position(
            pid,
            specs=specs,
            reason="margin_guard_25pct",
            now_s=now_s,
            live_mids=strat.live_mids,
        )
        assert pid not in led.active_positions()
        assert led.is_reconcile_halted() == (False, None)

        closed_row = dict(led.conn.execute("SELECT * FROM positions WHERE position_id=?", (pid,)).fetchone())
        assert closed_row["status"] == "CLOSED"
        assert D(closed_row["long_base_qty"]) == D("0")
        assert D(closed_row["short_base_qty"]) == D("0")

        gate_orders = [
            dict(r)
            for r in led.conn.execute(
                "SELECT * FROM orders WHERE position_id=? AND role='EMERGENCY_CLOSE_LONG' ORDER BY rowid ASC",
                (pid,),
            ).fetchall()
        ]
        assert len(gate_orders) == 1
        assert gate_orders[0]["status"] == "FILLED"
        assert D(gate_orders[0]["qty_contracts"]) == D("0.3")
        assert D(gate_orders[0]["filled_base_qty"]) == D("30.0")
        assert D(gate_orders[0]["price"]) == D("2.936148")
    finally:
        led.close()
