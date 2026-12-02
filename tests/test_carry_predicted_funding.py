"""Unit and integration tests for Issue #188: multi-venue predicted next funding & mark/index premium."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import gzip
import json
from pathlib import Path
import time
from typing import Any

import pytest

from scripts.replay_carry_tape import _decode_slow_snapshot, main as replay_main, replay_tape
from src.carry.config import CarryConfigError, CarryPolicy, load_carry_plan
from src.carry.funding_feed import (
    HOUR,
    LegMarketInfo,
    PublicCarryFeed,
    parse_binance_snapshots,
    parse_bitget_tickers,
    parse_bybit_tickers,
    parse_gate_tickers,
    parse_hl_meta_and_ctxs,
    parse_lighter_snapshots,
    parse_okx_tickers,
)
from src.carry.gate_feed import parse_gate_contracts
from src.carry.ledger import CarryLedger
from src.carry.limits import LimitValidationError
from src.carry.recorder import CarryRecorder
from src.carry.risk import CarryInversionTracker
from src.carry.runtime import _create_carry_strategy
from src.carry.signal import (
    InstrumentSpec,
    _cex_entry_blackout_hit,
    _dual_leg_window_net_funding_bps,
    check_entry_predicted_carry_gate,
    estimate_first_settle_entry_tax_bps,
    estimate_min_hold_window_net_funding_bps,
    evaluate_entry_candidates,
    resolve_leg_funding_rate_bps_h,
    select_cex_exit_defer_ts,
)

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_leg(
    venue: str,
    symbol: str,
    *,
    interval_h: int = 1,
    next_settle_ts: int = 1_800_003_600,
    r8: float | None = 0.0,
    r24: float | None = 0.0,
    cur_rate: float | None = None,
    pred_rate: float | None = None,
    premium_bps: float | None = None,
    bid: float = 99.98,
    ask: float = 100.02,
    vol24: float = 2_000_000.0,
    oi_usd: float | None = 1_000_000.0,
    fetched_ts: int = 1_800_000_000,
) -> LegMarketInfo:
    iid_map = {
        "HL": f"{symbol}-USD-PERP.HYPERLIQUID",
        "LIGHTER": f"{symbol}-PERP.LIGHTER",
        "OKX": f"{symbol}-USDT-SWAP.OKX",
        "BYBIT": f"{symbol}USDT-LINEAR.BYBIT",
        "BITGET": f"{symbol}USDT-PERP.BITGET",
        "BINANCE": f"{symbol}USDT-PERP.BINANCE",
        "GATE": f"{symbol}_USDT-PERP.GATE",
    }
    return LegMarketInfo(
        venue=venue,
        symbol=symbol,
        raw_symbol=symbol,
        instrument_id=iid_map[venue],
        asset_class="CRYPTO",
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
        fetched_ts=fetched_ts,
        oi_usd=oi_usd,
        predicted_rate_bps_h=pred_rate,
        premium_bps=premium_bps,
    )


def _write_gz(path: Path, rows: list[dict[str, Any]]) -> None:
    payload = "".join(json.dumps(r) + "\n" for r in rows).encode("utf-8")
    path.write_bytes(gzip.compress(payload))


def test_okx_predicted_rate_distinct_from_locked_and_real_mark_index_premium() -> None:
    now_s = 1_800_000_000
    inst = {
        "data": [
            {"instId": "BTC-USDT-SWAP", "state": "live", "settleCcy": "USDT", "uly": "BTC-USDT"},
            {"instId": "ETH-USDT-SWAP", "state": "live", "settleCcy": "USDT", "uly": "ETH-USDT"},
            {"instId": "SOL-USDT-SWAP", "state": "live", "settleCcy": "USDT"},
            {"instId": "XRP-USDT-SWAP", "state": "live", "settleCcy": "USDT", "uly": "XRP-USDT"},
            {"instId": "DOGE-USDT-SWAP", "state": "live", "settleCcy": "USDT", "uly": "DOGE-USDT"},
        ]
    }
    tickers = {
        "data": [
            {"instId": "BTC-USDT-SWAP", "last": "60000", "bidPx": "59999", "askPx": "60001", "volCcy24h": "100"},
            {"instId": "ETH-USDT-SWAP", "last": "3000", "bidPx": "2999", "askPx": "3001", "volCcy24h": "100"},
            {"instId": "SOL-USDT-SWAP", "last": "150", "bidPx": "149.9", "askPx": "150.1", "volCcy24h": "100"},
            {"instId": "XRP-USDT-SWAP", "last": "2.0", "bidPx": "1.999", "askPx": "2.001", "volCcy24h": "100"},
            {"instId": "DOGE-USDT-SWAP", "last": "0.2", "bidPx": "0.199", "askPx": "0.201", "volCcy24h": "100"},
        ]
    }
    funding = {
        "data": [
            {
                "instId": "BTC-USDT-SWAP",
                "fundingRate": "0.0008",
                "nextFundingRate": "-0.0004",
                "fundingTime": str((now_s + 2 * HOUR) * 1000),
                "nextFundingTime": str((now_s + 10 * HOUR) * 1000),
            },
            {
                "instId": "ETH-USDT-SWAP",
                "fundingRate": "0.0004",
                "nextFundingRate": "0.0012",
                "fundingTime": str((now_s + HOUR) * 1000),
                "nextFundingTime": str((now_s + 5 * HOUR) * 1000),
            },
            {
                "instId": "SOL-USDT-SWAP",
                "fundingRate": "0.0005",
                "nextFundingRate": "0.0010",
                "fundingTime": str((now_s + HOUR) * 1000),
                "nextFundingTime": str((now_s + 2 * HOUR) * 1000),
            },
            {
                "instId": "XRP-USDT-SWAP",
                "fundingRate": "0.0008",
                "nextFundingRate": "",
                "fundingTime": str((now_s + 2 * HOUR) * 1000),
                "nextFundingTime": str((now_s + 10 * HOUR) * 1000),
            },
            {
                "instId": "DOGE-USDT-SWAP",
                "fundingRate": "0.0008",
                "nextFundingRate": "NaN",
                "fundingTime": str((now_s + 2 * HOUR) * 1000),
                "nextFundingTime": str((now_s + 10 * HOUR) * 1000),
            },
        ]
    }
    mark_payload = {
        "data": [
            {"instId": "BTC-USDT-SWAP", "markPx": "60060"},
            {"instId": "ETH-USDT-SWAP", "markPx": "2997"},
            {"instId": "SOL-USDT-SWAP", "markPx": "150.30"},
            {"instId": "XRP-USDT-SWAP", "markPx": "bad"},
            {"instId": "DOGE-USDT-SWAP", "markPx": "0.2005"},
        ]
    }
    index_payload = {
        "data": [
            {"instId": "BTC-USDT", "idxPx": "60000"},
            {"instId": "ETH-USDT", "idxPx": "3000"},
            {"instId": "SOL-USDT", "idxPx": "150"},
            {"instId": "XRP-USDT", "idxPx": "2.0"},
            {"instId": "DOGE-USDT", "idxPx": "0"},
        ]
    }

    legs = parse_okx_tickers(
        inst,
        tickers,
        funding,
        now_s=now_s,
        mark_payload=mark_payload,
        index_payload=index_payload,
    )
    assert legs["BTC"].interval_h == 8
    assert legs["BTC"].current_rate_bps_h == pytest.approx(1.0)
    assert legs["BTC"].predicted_rate_bps_h == pytest.approx(-0.5)
    assert legs["BTC"].mark_price == pytest.approx(60060.0)
    assert legs["BTC"].premium_bps == pytest.approx(10.0)

    assert legs["ETH"].interval_h == 4
    assert legs["ETH"].current_rate_bps_h == pytest.approx(1.0)
    assert legs["ETH"].predicted_rate_bps_h == pytest.approx(3.0)
    assert legs["ETH"].premium_bps == pytest.approx(-10.0)

    assert legs["SOL"].interval_h == 1
    assert legs["SOL"].current_rate_bps_h == pytest.approx(5.0)
    assert legs["SOL"].predicted_rate_bps_h == pytest.approx(10.0)
    assert legs["SOL"].premium_bps == pytest.approx(20.0)

    # Empty or malformed nextFundingRate never falls back to locked fundingRate.
    assert legs["XRP"].current_rate_bps_h == pytest.approx(1.0)
    assert legs["XRP"].predicted_rate_bps_h is None
    assert legs["XRP"].mark_price == pytest.approx(2.0)  # mid fallback for mark_price when markPx invalid
    assert legs["XRP"].premium_bps is None
    assert legs["DOGE"].predicted_rate_bps_h is None
    assert legs["DOGE"].premium_bps is None

    # Missing mark_payload / index_payload must NOT fabricate premium_bps from mid.
    no_mark = parse_okx_tickers(inst, tickers, funding, now_s=now_s, mark_payload=None, index_payload=index_payload)
    assert no_mark["BTC"].premium_bps is None
    no_idx = parse_okx_tickers(inst, tickers, funding, now_s=now_s, mark_payload=mark_payload, index_payload=None)
    assert no_idx["BTC"].premium_bps is None


def test_public_carry_feed_okx_mark_index_isolation_and_testnet_headers() -> None:
    now_s = 1_800_000_000
    fail_mode = {"mark": False, "index": False}
    seen_okx_headers: list[tuple[str, dict[str, str] | None]] = []

    def fake_http(url: str, body: dict | None = None, *, headers: dict[str, str] | None = None):
        if "okx.com" in url:
            seen_okx_headers.append((url, headers))
            if "public/instruments" in url:
                return {"data": [{"instId": "BTC-USDT-SWAP", "state": "live", "settleCcy": "USDT", "uly": "BTC-USDT"}]}
            if "market/tickers" in url:
                return {"data": [{"instId": "BTC-USDT-SWAP", "last": "60000", "bidPx": "59999", "askPx": "60001", "volCcy24h": "100"}]}
            if "instId=ANY" in url:
                return {
                    "data": [
                        {
                            "instId": "BTC-USDT-SWAP",
                            "fundingRate": "0.0008",
                            "nextFundingRate": "0.0016",
                            "fundingTime": str((now_s + HOUR) * 1000),
                            "nextFundingTime": str((now_s + 9 * HOUR) * 1000),
                        }
                    ]
                }
            if "public/open-interest" in url:
                return {"data": [{"instId": "BTC-USDT-SWAP", "oiUsd": "5000000"}]}
            if "public/mark-price" in url:
                if fail_mode["mark"]:
                    raise RuntimeError("mark-price timeout")
                return {"data": [{"instId": "BTC-USDT-SWAP", "markPx": "60060"}]}
            if "market/index-tickers" in url:
                if fail_mode["index"]:
                    raise RuntimeError("index-tickers timeout")
                return {"data": [{"instId": "BTC-USDT", "idxPx": "60000"}]}
        return {}

    feed_test = PublicCarryFeed(venues=("OKX",), environment="testnet", http_get=fake_http)
    snap_ok = feed_test.poll_snapshot(now_s=now_s, include_details=False)
    assert snap_ok["BTC"]["OKX"].predicted_rate_bps_h == pytest.approx(2.0)
    assert snap_ok["BTC"]["OKX"].premium_bps == pytest.approx(10.0)
    mark_hdrs = [h for u, h in seen_okx_headers if "public/mark-price" in u]
    idx_hdrs = [h for u, h in seen_okx_headers if "market/index-tickers" in u]
    assert mark_hdrs == [{"x-simulated-trading": "1"}]
    assert idx_hdrs == [{"x-simulated-trading": "1"}]

    fail_mode["mark"] = True
    snap_no_mark = feed_test.poll_snapshot(now_s=now_s + 60, include_details=False)
    assert "OKX" not in feed_test.last_venue_errors
    assert snap_no_mark["BTC"]["OKX"].premium_bps is None
    assert snap_no_mark["BTC"]["OKX"].predicted_rate_bps_h == pytest.approx(2.0)

    fail_mode["mark"] = False
    fail_mode["index"] = True
    snap_no_idx = feed_test.poll_snapshot(now_s=now_s + 120, include_details=False)
    assert "OKX" not in feed_test.last_venue_errors
    assert snap_no_idx["BTC"]["OKX"].premium_bps is None

    seen_okx_headers.clear()
    fail_mode["index"] = False
    feed_main = PublicCarryFeed(venues=("OKX",), environment="mainnet", http_get=fake_http)
    feed_main.poll_snapshot(now_s=now_s + 180, include_details=False)
    assert all(h is None for _, h in seen_okx_headers)


def test_bybit_bitget_gate_hl_lighter_predicted_and_premium_parsing() -> None:
    now_s = 1_800_000_000

    # 1. Bybit: 1h/4h/8h normalization, mark/index premium, lastPrice fallback does not fake premium
    bybit_payload = {
        "result": {
            "list": [
                {
                    "symbol": "BTCUSDT",
                    "markPrice": "60060",
                    "indexPrice": "60000",
                    "bid1Price": "60059",
                    "ask1Price": "60061",
                    "fundingRate": "0.0008",
                    "fundingIntervalHour": "8",
                    "turnover24h": "5000000",
                },
                {
                    "symbol": "ETHUSDT",
                    "markPrice": "2994",
                    "indexPrice": "3000",
                    "bid1Price": "2993",
                    "ask1Price": "2995",
                    "fundingRate": "-0.0004",
                    "fundingIntervalHour": "4",
                    "turnover24h": "5000000",
                },
                {
                    "symbol": "SOLUSDT",
                    "markPrice": "150.15",
                    "indexPrice": "150",
                    "bid1Price": "150.1",
                    "ask1Price": "150.2",
                    "fundingRate": "0.0002",
                    "fundingIntervalHour": "1",
                    "turnover24h": "5000000",
                },
                {
                    "symbol": "FALLBACKUSDT",
                    "lastPrice": "10",
                    "indexPrice": "10",
                    "bid1Price": "9.99",
                    "ask1Price": "10.01",
                    "fundingRate": "bad",
                    "turnover24h": "5000000",
                },
            ]
        }
    }
    byb = parse_bybit_tickers(bybit_payload, now_s=now_s)
    assert byb["BTC"].predicted_rate_bps_h == pytest.approx(1.0)
    assert byb["BTC"].current_rate_bps_h == pytest.approx(1.0)
    assert byb["BTC"].premium_bps == pytest.approx(10.0)
    assert byb["ETH"].predicted_rate_bps_h == pytest.approx(-1.0)
    assert byb["ETH"].premium_bps == pytest.approx(-20.0)
    assert byb["SOL"].predicted_rate_bps_h == pytest.approx(2.0)
    assert byb["SOL"].premium_bps == pytest.approx(10.0)
    assert byb["FALLBACK"].predicted_rate_bps_h is None
    assert byb["FALLBACK"].premium_bps is None

    # 2. Bitget: current-fund-rate & ticker fallback + markPrice/indexPrice premium
    bg_contracts = {
        "code": "00000",
        "data": [
            {
                "symbol": f"{s}USDT",
                "symbolType": "perpetual",
                "symbolStatus": "normal",
                "sizeMultiplier": "0.01",
                "minTradeNum": "0.01",
                "minTradeUSDT": "5",
                "pricePlace": "2",
                "priceEndStep": "1",
                "isRwa": "NO",
                "fundInterval": iv,
            }
            for s, iv in (("BTC", "8"), ("ETH", "4"), ("SOL", "1"), ("BAD", "8"))
        ],
    }
    bg_tickers = {
        "code": "00000",
        "data": [
            {"symbol": "BTCUSDT", "markPrice": "60030", "indexPrice": "60000", "bidPr": "60029", "askPr": "60031", "usdtVolume": "5000000"},
            {"symbol": "ETHUSDT", "markPrice": "2997", "indexPrice": "3000", "bidPr": "2996", "askPr": "2998", "usdtVolume": "5000000", "fundingRate": "0.0004"},
            {"symbol": "SOLUSDT", "markPrice": "150", "indexPrice": "150", "bidPr": "149.9", "askPr": "150.1", "usdtVolume": "5000000"},
            {"symbol": "BADUSDT", "lastPr": "10", "indexPrice": "10", "bidPr": "9.99", "askPr": "10.01", "usdtVolume": "5000000", "fundingRate": "NaN"},
        ],
    }
    bg_fund = {
        "code": "00000",
        "data": [
            {"symbol": "BTCUSDT", "fundingRate": "0.0016", "fundingRateInterval": "8", "nextUpdate": str((now_s + 3600) * 1000)},
            {"symbol": "SOLUSDT", "fundingRate": "-0.0003", "fundingRateInterval": "1", "nextUpdate": str((now_s + 3600) * 1000)},
        ],
    }
    bg = parse_bitget_tickers(bg_contracts, bg_tickers, bg_fund, now_s=now_s)
    assert bg["BTC"].predicted_rate_bps_h == pytest.approx(2.0)
    assert bg["BTC"].premium_bps == pytest.approx(5.0)
    assert bg["ETH"].predicted_rate_bps_h == pytest.approx(1.0)
    assert bg["ETH"].premium_bps == pytest.approx(-10.0)
    assert bg["SOL"].predicted_rate_bps_h == pytest.approx(-3.0)
    assert bg["SOL"].premium_bps == 0.0
    assert bg["BAD"].predicted_rate_bps_h is None
    assert bg["BAD"].premium_bps is None

    # 3. Gate.io: funding_rate_indicative distinct from funding_rate, ticker priority & contract fallback
    gate_contracts_payload = [
        {
            "name": "BTC_USDT",
            "type": "direct",
            "status": "trading",
            "quanto_multiplier": "0.0001",
            "order_price_round": "0.1",
            "order_size_min": "1",
            "funding_interval": 28800,
            "funding_next_apply": now_s + 3600,
            "funding_rate": "0.0008",
            "funding_rate_indicative": "0.0016",
            "mark_price": "60000",
            "index_price": "60000",
        },
        {
            "name": "ETH_USDT",
            "type": "direct",
            "status": "trading",
            "quanto_multiplier": "0.01",
            "order_price_round": "0.01",
            "order_size_min": "1",
            "funding_interval": 14400,
            "funding_next_apply": now_s + 3600,
            "funding_rate": "0.0004",
            "funding_rate_indicative": "-0.0008",
            "mark_price": "2997",
            "index_price": "3000",
        },
        {
            "name": "SOL_USDT",
            "type": "direct",
            "status": "trading",
            "quanto_multiplier": "1",
            "order_price_round": "0.01",
            "order_size_min": "1",
            "funding_interval": 3600,
            "funding_next_apply": now_s + 3600,
            "funding_rate": "0.0005",
        },
    ]
    parsed_gate_c = parse_gate_contracts(gate_contracts_payload)
    assert parsed_gate_c["BTC_USDT"][1]["funding_rate_indicative"] == pytest.approx(0.0016)
    assert parsed_gate_c["ETH_USDT"][1]["mark_price"] == pytest.approx(2997.0)
    assert parsed_gate_c["ETH_USDT"][1]["index_price"] == pytest.approx(3000.0)
    assert parsed_gate_c["SOL_USDT"][1]["funding_rate_indicative"] is None

    gate_tickers_payload = [
        {
            "contract": "BTC_USDT",
            "mark_price": "60120",
            "index_price": "60000",
            "highest_bid": "60119",
            "lowest_ask": "60121",
            "funding_rate": "0.0008",
            "funding_rate_indicative": "0.0024",
            "volume_24h_settle": "5000000",
        },
        {
            "contract": "ETH_USDT",
            "last": "3000",
            "highest_bid": "2999",
            "lowest_ask": "3001",
            "funding_rate": "0.0004",
            "volume_24h_settle": "5000000",
        },
        {
            "contract": "SOL_USDT",
            "mark_price": "150",
            "highest_bid": "149.9",
            "lowest_ask": "150.1",
            "funding_rate": "0.0005",
            "funding_rate_indicative": "",
            "volume_24h_settle": "5000000",
        },
    ]
    gate = parse_gate_tickers(gate_contracts_payload, gate_tickers_payload, now_s=now_s)
    assert gate["BTC"].current_rate_bps_h == pytest.approx(1.0)
    assert gate["BTC"].predicted_rate_bps_h == pytest.approx(3.0)
    assert gate["BTC"].premium_bps == pytest.approx(20.0)
    assert gate["ETH"].current_rate_bps_h == pytest.approx(1.0)
    assert gate["ETH"].predicted_rate_bps_h == pytest.approx(-2.0)  # from contract metadata
    assert gate["ETH"].premium_bps == pytest.approx(-10.0)  # from contract mark/index fallback
    assert gate["SOL"].current_rate_bps_h == pytest.approx(5.0)
    assert gate["SOL"].predicted_rate_bps_h is None  # never copies funding_rate
    assert gate["SOL"].premium_bps is None

    # 4. Hyperliquid: native premium + oraclePx fallback + xyz RWA
    hl_main = [
        {"universe": [{"name": "BTC"}, {"name": "ETH"}, {"name": "SOL"}]},
        [
            {"markPx": "60060", "midPx": "60050", "oraclePx": "60000", "premium": "0.001", "funding": "0.0002", "dayNtlVlm": "5000000"},
            {"markPx": "2997", "midPx": "2998", "oraclePx": "3000", "funding": "-0.0001", "dayNtlVlm": "5000000"},
            {"markPx": "150", "midPx": "150", "premium": "bad", "funding": "NaN", "dayNtlVlm": "5000000"},
        ],
    ]
    hl = parse_hl_meta_and_ctxs(hl_main, is_xyz=False, now_s=now_s)
    assert hl["BTC"].predicted_rate_bps_h == pytest.approx(2.0)
    assert hl["BTC"].current_rate_bps_h == pytest.approx(2.0)
    assert hl["BTC"].premium_bps == pytest.approx(10.0)
    assert hl["ETH"].predicted_rate_bps_h == pytest.approx(-1.0)
    assert hl["ETH"].premium_bps == pytest.approx(-10.0)
    assert hl["SOL"].predicted_rate_bps_h is None
    assert hl["SOL"].premium_bps is None

    hl_xyz = [
        {"universe": [{"name": "xyz:TSLA"}]},
        [{"markPx": "250.25", "midPx": "250", "oraclePx": "250", "premium": "-0.0", "funding": "0.00005", "dayNtlVlm": "2000000"}],
    ]
    hl_rwa = parse_hl_meta_and_ctxs(hl_xyz, is_xyz=True, now_s=now_s)
    assert hl_rwa["TSLA"].asset_class == "RWA"
    assert hl_rwa["TSLA"].predicted_rate_bps_h == pytest.approx(0.5)
    assert hl_rwa["TSLA"].premium_bps == 0.0

    # 5. Lighter: 8h-scaled rate -> bps/h, mark/index/reference premium, no last_trade_price premium
    lt_details = {
        "order_book_details": [
            {"symbol": "BTC", "market_id": 1, "market_type": "perp", "status": "active", "is_frozen": False, "mark_price": "60030", "index_price": "60000", "daily_quote_token_volume": "5000000"},
            {"symbol": "ETH", "market_id": 2, "market_type": "perp", "status": "active", "is_frozen": False, "mark_price": "2997", "reference_price": "3000", "daily_quote_token_volume": "5000000"},
            {"symbol": "SOL", "market_id": 3, "market_type": "perp", "status": "active", "is_frozen": False, "last_trade_price": "150", "index_price": "149", "daily_quote_token_volume": "5000000"},
            {"symbol": "BAD", "market_id": 4, "market_type": "perp", "status": "active", "is_frozen": False, "mark_price": "10", "index_price": "bad", "daily_quote_token_volume": "5000000"},
        ]
    }
    lt_funding = {
        "funding_rates": [
            {"exchange": "lighter", "symbol": "BTC", "rate": 0.0008},
            {"exchange": "lighter", "symbol": "ETH", "rate": -0.0016},
            {"exchange": "lighter", "symbol": "BAD", "rate": "NaN"},
        ]
    }
    lt = parse_lighter_snapshots(lt_details, lt_funding, now_s=now_s)
    assert lt["BTC"].predicted_rate_bps_h == pytest.approx(1.0)
    assert lt["BTC"].premium_bps == pytest.approx(5.0)
    assert lt["ETH"].predicted_rate_bps_h == pytest.approx(-2.0)
    assert lt["ETH"].premium_bps == pytest.approx(-10.0)
    assert lt["SOL"].predicted_rate_bps_h is None
    assert lt["SOL"].premium_bps is None  # last_trade_price must not substitute mark_price
    assert lt["BAD"].predicted_rate_bps_h is None
    assert lt["BAD"].premium_bps is None


def test_binance_predicted_rate_premium_and_detail_cache_rescaling() -> None:
    now_s = 1_800_000_000

    def _bn_contract(sym: str) -> dict[str, Any]:
        return {
            "symbol": f"{sym}USDT",
            "contractType": "PERPETUAL",
            "status": "TRADING",
            "quoteAsset": "USDT",
            "marginAsset": "USDT",
            "baseAsset": sym,
            "filters": [
                {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                {"filterType": "LOT_SIZE", "stepSize": "0.01", "minQty": "0.01"},
            ],
        }

    ex_info = {"symbols": [_bn_contract(s) for s in ("BTC", "ETH", "SOL", "LASTONLY", "ZERO", "BAD")]}
    t24 = [
        {"symbol": "BTCUSDT", "quoteVolume": "10000000", "lastPrice": "60000"},
        {"symbol": "ETHUSDT", "quoteVolume": "8000000", "lastPrice": "3000"},
        {"symbol": "SOLUSDT", "quoteVolume": "5000000", "lastPrice": "150"},
        {"symbol": "LASTONLYUSDT", "quoteVolume": "2000000", "lastPrice": "10"},
        {"symbol": "ZEROUSDT", "quoteVolume": "2000000", "lastPrice": "25"},
        {"symbol": "BADUSDT", "quoteVolume": "2000000", "lastPrice": "5"},
    ]
    bt = [
        {"symbol": f"{s}USDT", "bidPrice": "99.99", "bidQty": "10", "askPrice": "100.01", "askQty": "10"}
        for s in ("BTC", "ETH", "SOL", "LASTONLY", "ZERO", "BAD")
    ]
    pi = [
        {
            "symbol": "BTCUSDT",
            "markPrice": "60060",
            "indexPrice": "60000",
            "lastFundingRate": "0.0008",
            "nextFundingTime": str((now_s + 2 * HOUR) * 1000),
        },
        {
            "symbol": "ETHUSDT",
            "markPrice": "2994",
            "indexPrice": "3000",
            "lastFundingRate": "-0.0004",
            "nextFundingTime": str((now_s + 2 * HOUR) * 1000),
        },
        {
            "symbol": "SOLUSDT",
            "markPrice": "150.30",
            "indexPrice": "150",
            "lastFundingRate": "0.0002",
            "nextFundingTime": str((now_s + HOUR) * 1000),
        },
        {
            "symbol": "LASTONLYUSDT",
            "indexPrice": "10",
            "lastFundingRate": "-0.0",
        },
        {
            "symbol": "ZEROUSDT",
            "markPrice": "25.0",
            "indexPrice": "0",
            "lastFundingRate": "",
        },
        {
            "symbol": "BADUSDT",
            "markPrice": "5.0",
            "indexPrice": "NaN",
            "lastFundingRate": True,
        },
    ]
    fi = [
        {"symbol": "BTCUSDT", "fundingIntervalHours": 8},
        {"symbol": "ETHUSDT", "fundingIntervalHours": 4},
        {"symbol": "SOLUSDT", "fundingIntervalHours": 1},
    ]

    bn = parse_binance_snapshots(ex_info, t24, bt, pi, fi, now_s=now_s)
    assert bn["BTC"].interval_h == 8
    assert bn["BTC"].current_rate_bps_h == pytest.approx(1.0)
    assert bn["BTC"].predicted_rate_bps_h == pytest.approx(1.0)
    assert bn["BTC"].premium_bps == pytest.approx(10.0)

    assert bn["ETH"].interval_h == 4
    assert bn["ETH"].current_rate_bps_h == pytest.approx(-1.0)
    assert bn["ETH"].predicted_rate_bps_h == pytest.approx(-1.0)
    assert bn["ETH"].premium_bps == pytest.approx(-20.0)

    assert bn["SOL"].interval_h == 1
    assert bn["SOL"].predicted_rate_bps_h == pytest.approx(2.0)
    assert bn["SOL"].premium_bps == pytest.approx(20.0)

    # Missing markPrice (mark fell back to lastPrice) must NOT fake premium_bps.
    assert bn["LASTONLY"].mark_price == pytest.approx(10.0)
    assert bn["LASTONLY"].predicted_rate_bps_h == 0.0
    assert bn["LASTONLY"].premium_bps is None

    # Non-positive/invalid indexPrice or malformed lastFundingRate cleanly degrades to None.
    assert bn["ZERO"].predicted_rate_bps_h is None
    assert bn["ZERO"].premium_bps is None
    assert bn["BAD"].predicted_rate_bps_h is None
    assert bn["BAD"].premium_bps is None

    # PublicCarryFeed detail cache rescaling + OI refresh preservation
    bn_mark = ["100.20"]
    bn_fr = ["0.0004"]

    def fake_http(url: str, body: dict | None = None, **_kw):
        if "hyperliquid.xyz" in url:
            rt = (body or {}).get("type")
            if rt == "metaAndAssetCtxs":
                if (body or {}).get("dex") == "xyz":
                    return [{"universe": []}, []]
                return [
                    {"universe": [{"name": "SOL"}]},
                    [{"markPx": "100", "midPx": "100", "oraclePx": "100", "premium": "0.0", "funding": "0.0", "dayNtlVlm": "5000000"}],
                ]
            if rt == "perpsAtOpenInterestCap":
                return []
            if rt == "fundingHistory":
                return [{"time": (now_s - HOUR) * 1000, "fundingRate": "0.0"}]
            if rt == "candleSnapshot":
                return [
                    {"t": (now_s - 7200) * 1000, "c": "100", "v": "100"},
                    {"t": (now_s - 3600) * 1000, "c": "100", "v": "100"},
                ]
        if "fapi.binance.com" in url:
            if "/fapi/v1/exchangeInfo" in url:
                return {"symbols": [_bn_contract("SOL")]}
            if "/fapi/v1/ticker/24hr" in url:
                return [{"symbol": "SOLUSDT", "quoteVolume": "5000000", "lastPrice": "100"}]
            if "/fapi/v1/ticker/bookTicker" in url:
                return [{"symbol": "SOLUSDT", "bidPrice": "99.98", "bidQty": "10", "askPrice": "100.02", "askQty": "10"}]
            if "/fapi/v1/premiumIndex" in url:
                return [{"symbol": "SOLUSDT", "markPrice": bn_mark[0], "indexPrice": "100.0", "lastFundingRate": bn_fr[0]}]
            if "/fapi/v1/fundingInfo" in url:
                return []  # omit SOLUSDT so history infers 4h
            if "/fapi/v1/openInterest" in url:
                return {"symbol": "SOLUSDT", "openInterest": "2500"}
            if "/fapi/v1/fundingRate" in url:
                return [
                    {"fundingTime": str((now_s - k * 4 * HOUR) * 1000), "fundingRate": "0.0004"}
                    for k in range(1, 5)
                ]
            if "/fapi/v1/klines" in url:
                return [
                    [str((now_s - 7200) * 1000), "100", "100", "100", "100", "100", str((now_s - 3600) * 1000), "10000"],
                    [str((now_s - 3600) * 1000), "100", "100", "100", "100", "100", str(now_s * 1000), "10000"],
                ]
        return {}

    feed = PublicCarryFeed(venues=("BINANCE", "HL"), http_get=fake_http)
    snap1 = feed.poll_snapshot(now_s=now_s)
    leg1 = snap1["SOL"]["BINANCE"]
    assert leg1.interval_h == 4
    assert leg1.current_rate_bps_h == pytest.approx(1.0)
    assert leg1.predicted_rate_bps_h == pytest.approx(1.0)
    assert leg1.premium_bps == pytest.approx(20.0)
    assert leg1.oi_usd == pytest.approx(2500.0 * 100.20)

    # Cached cycle rescales fresh lastFundingRate by cached 4h interval and preserves updated premium/OI.
    bn_mark[0] = "100.35"
    bn_fr[0] = "0.0008"
    snap2 = feed.poll_snapshot(now_s=now_s + 60)
    leg2 = snap2["SOL"]["BINANCE"]
    assert leg2.interval_h == 4
    assert leg2.current_rate_bps_h == pytest.approx(2.0)
    assert leg2.predicted_rate_bps_h == pytest.approx(2.0)
    assert leg2.premium_bps == pytest.approx(35.0)
    assert leg2.oi_usd == pytest.approx(2500.0 * 100.35)


def test_detail_cache_preserves_and_rescales_predicted_rate_and_premium() -> None:
    now_s = 1_800_000_000
    okx_next_fr = ["0.0006"]
    okx_mark = ["100.20"]
    byb_mark = ["99.90"]

    def fake_http(url: str, body: dict | None = None, *, headers: dict[str, str] | None = None):
        if "okx.com" in url:
            if "public/instruments" in url:
                return {"data": [{"instId": "SOL-USDT-SWAP", "state": "live", "settleCcy": "USDT", "uly": "SOL-USDT"}]}
            if "market/tickers" in url:
                return {"data": [{"instId": "SOL-USDT-SWAP", "last": "100", "bidPx": "99.98", "askPx": "100.02", "volCcy24h": "200000"}]}
            if "instId=ANY" in url:
                return {
                    "data": [
                        {
                            "instId": "SOL-USDT-SWAP",
                            "fundingRate": "0.0002",
                            "nextFundingRate": okx_next_fr[0],
                            "fundingTime": str((now_s + HOUR) * 1000),
                            "nextFundingTime": "",  # forces history interval discovery (1h)
                        }
                    ]
                }
            if "public/mark-price" in url:
                return {"data": [{"instId": "SOL-USDT-SWAP", "markPx": okx_mark[0]}]}
            if "market/index-tickers" in url:
                return {"data": [{"instId": "SOL-USDT", "idxPx": "100.0"}]}
            if "funding-rate-history" in url:
                return {"data": [{"fundingTime": str((now_s - k * HOUR) * 1000), "realizedRate": "0.0002"} for k in range(1, 5)]}
            if "market/candles" in url:
                return {"data": [[str((now_s - 7200) * 1000), "100", "100", "100", "100", "100", "0", "10000"], [str((now_s - 3600) * 1000), "100", "100", "100", "100", "100", "0", "10000"]]}
        if "bybit.com" in url:
            if "instruments-info" in url:
                return {"result": {"list": []}}  # omit instruments-info interval so history infers 4h
            if "market/tickers" in url:
                return {
                    "result": {
                        "list": [
                            {
                                "symbol": "SOLUSDT",
                                "markPrice": byb_mark[0],
                                "indexPrice": "100.0",
                                "bid1Price": "99.89",
                                "ask1Price": "99.91",
                                "fundingRate": "0.0004",
                                "turnover24h": "5000000",
                            }
                        ]
                    }
                }
            if "funding/history" in url:
                return {
                    "result": {
                        "list": [
                            {"fundingRateTimestamp": str((now_s - k * 4 * HOUR) * 1000), "fundingRate": "0.0004"}
                            for k in range(1, 5)
                        ]
                    }
                }
            if "market/kline" in url:
                return {"result": {"list": [[str((now_s - 7200) * 1000), "100", "100", "100", "100", "100", "10000"], [str((now_s - 3600) * 1000), "100", "100", "100", "100", "100", "10000"]]}}
        return {}

    feed = PublicCarryFeed(venues=("OKX", "BYBIT"), http_get=fake_http)

    # Cycle 1: uncached detail discovers OKX=1h and Bybit=4h and scales predicted_rate_bps_h accordingly.
    snap1 = feed.poll_snapshot(now_s=now_s)
    assert snap1["SOL"]["OKX"].interval_h == 1
    assert snap1["SOL"]["OKX"].current_rate_bps_h == pytest.approx(2.0)
    assert snap1["SOL"]["OKX"].predicted_rate_bps_h == pytest.approx(6.0)
    assert snap1["SOL"]["OKX"].premium_bps == pytest.approx(20.0)

    assert snap1["SOL"]["BYBIT"].interval_h == 4
    assert snap1["SOL"]["BYBIT"].current_rate_bps_h == pytest.approx(1.0)
    assert snap1["SOL"]["BYBIT"].predicted_rate_bps_h == pytest.approx(1.0)
    assert snap1["SOL"]["BYBIT"].premium_bps == pytest.approx(-10.0)

    # Cycle 2 (cached): updated OKX nextFundingRate + mark/index premium flow cleanly through _apply_cached_detail.
    okx_next_fr[0] = "0.0010"
    okx_mark[0] = "100.35"
    byb_mark[0] = "99.80"
    snap2 = feed.poll_snapshot(now_s=now_s + 60)
    assert snap2["SOL"]["OKX"].interval_h == 1
    assert snap2["SOL"]["OKX"].predicted_rate_bps_h == pytest.approx(10.0)
    assert snap2["SOL"]["OKX"].premium_bps == pytest.approx(35.0)
    assert snap2["SOL"]["BYBIT"].interval_h == 4
    assert snap2["SOL"]["BYBIT"].predicted_rate_bps_h == pytest.approx(1.0)
    assert snap2["SOL"]["BYBIT"].premium_bps == pytest.approx(-20.0)

    # Cycle 3 (cached): when OKX fresh bulk returns blank nextFundingRate, stale cached predicted_rate_bps_h is cleared.
    okx_next_fr[0] = ""
    snap3 = feed.poll_snapshot(now_s=now_s + 120)
    assert snap3["SOL"]["OKX"].current_rate_bps_h == pytest.approx(2.0)
    assert snap3["SOL"]["OKX"].predicted_rate_bps_h is None


def test_recorder_and_legacy_tape_decode_predicted_and_premium(tmp_path: Path) -> None:
    t0 = 1_800_000_000
    rec_dir = tmp_path / "tape"
    rec = CarryRecorder(rec_dir)
    snap = {
        "SOL": {
            "HL": _make_leg("HL", "SOL", cur_rate=0.5, pred_rate=0.0, premium_bps=-12.5),
            "OKX": _make_leg("OKX", "SOL", cur_rate=2.0, pred_rate=None, premium_bps=None),
            "BYBIT": _make_leg("BYBIT", "SOL", cur_rate=1.0, pred_rate=float("nan"), premium_bps=float("inf")),
        }
    }
    assert rec.record_slow_snapshot(ts_s=t0, snapshot=snap, candidates=[], active_count=0, subscribed_count=0)
    rec.close()

    slow_file = next(rec_dir.glob("slow_snapshots_*.jsonl.gz"))
    with gzip.open(slow_file, "rt", encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh]
    legs_by_v = {leg["v"]: leg for leg in rows[0]["legs"]}
    assert legs_by_v["HL"]["pr"] == 0.0
    assert legs_by_v["HL"]["prem"] == pytest.approx(-12.5)
    assert "pr" not in legs_by_v["OKX"]
    assert "prem" not in legs_by_v["OKX"]
    assert "pr" not in legs_by_v["BYBIT"]
    assert "prem" not in legs_by_v["BYBIT"]

    decoded_rt = _decode_slow_snapshot(rows[0], t0)
    assert decoded_rt["SOL"]["HL"].predicted_rate_bps_h == 0.0
    assert decoded_rt["SOL"]["HL"].premium_bps == pytest.approx(-12.5)
    assert decoded_rt["SOL"]["OKX"].predicted_rate_bps_h is None
    assert decoded_rt["SOL"]["OKX"].premium_bps is None

    # Verify latest_slow_snapshot.json (PR #198) preserves pr/prem and omits None/non-finite fields.
    latest_ptr = rec_dir / "latest_slow_snapshot.json"
    assert latest_ptr.is_file()
    latest_obj = json.loads(latest_ptr.read_text(encoding="utf-8"))
    latest_by_v = {leg["v"]: leg for leg in latest_obj["legs"]}
    assert latest_by_v["HL"]["pr"] == 0.0
    assert latest_by_v["HL"]["prem"] == pytest.approx(-12.5)
    assert "pr" not in latest_by_v["OKX"] and "prem" not in latest_by_v["OKX"]

    # Legacy tape without pr/prem + malformed values
    edge_row = {
        "ts": t0,
        "legs": [
            {"s": "OLD", "v": "OKX", "iid": "OLD-USDT-SWAP.OKX", "mp": 10.0, "b": 9.9, "a": 10.1},
            {"s": "NEG", "v": "HL", "iid": "NEG-USD-PERP.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "pr": -2.5, "prem": -15.0},
            {"s": "BOOL", "v": "HL", "iid": "B.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "pr": True, "prem": False},
            {"s": "STR", "v": "HL", "iid": "S.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "pr": "bad", "prem": ""},
            {"s": "INF", "v": "HL", "iid": "I.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "pr": float("nan"), "prem": float("inf")},
        ],
    }
    decoded_edge = _decode_slow_snapshot(edge_row, t0)
    assert decoded_edge["OLD"]["OKX"].predicted_rate_bps_h is None
    assert decoded_edge["OLD"]["OKX"].premium_bps is None
    assert decoded_edge["NEG"]["HL"].predicted_rate_bps_h == pytest.approx(-2.5)
    assert decoded_edge["NEG"]["HL"].premium_bps == pytest.approx(-15.0)
    for bad_sym in ("BOOL", "STR", "INF"):
        assert decoded_edge[bad_sym]["HL"].predicted_rate_bps_h is None
        assert decoded_edge[bad_sym]["HL"].premium_bps is None


def test_predicted_funding_config_validation_and_fingerprint_invariance(tmp_path: Path) -> None:
    default_pol = CarryPolicy()
    assert default_pol.min_predicted_carry_bps_h == D("0")
    assert default_pol.prefer_predicted_funding_rate is False

    base_dir = Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry")
    expected_hashes = {
        "carry-paper.toml": (
            "paper.sqlite3",
            "8a000727ac1d0ca2f466ac61c3237c20837bfe2557490b02cffa9542427b7481",
            "1e468c8d13471bb5042aa2b6a09292a57162080642f9588391ab929fd4af51b7",
        ),
        "carry-paper-bitget.toml": (
            "paper-bitget.sqlite3",
            "f704411754bd2e38351f0611b30b37add00aadb1d84280ad3359072ccabc8a84",
            "ed7eba3855bc5fc2c4b777a697f97c309b57f0847c7ac870897044b0ecb347ab",
        ),
        "carry-paper-gate.toml": (
            "paper-gate.sqlite3",
            "df25a458172843194323fc36fd47c419499af385837d8c4bc0b401fd92b244e8",
            "c4ce39654987391d2d10cb642396afc6809cbcc77e5faa1bac8f4dd7078b565c",
        ),
        "carry-paper-7v.toml": (
            "paper-7v.sqlite3",
            "41d866090b3ed1aac7653e5280fc2557af1bdc6c39481812ea0b31b8a171f3bf",
            "09e1bcbf2f1fc88a1d05e5f3b59831fc42dd16dc1156afb8bbaa6a0919884ca9",
        ),
        "carry-live.toml": (
            "live.sqlite3",
            "293a9533d390c6bd481e913e433ad0aad2fb6be44f8731b4fc611619551ed522",
            "20b83d24fec56c52049bd63977321d5048eb2fdb32d1132376638bf3bc63d846",
        ),
    }
    for cfg_name, (db_name, exp_fp, exp_leg_fp) in expected_hashes.items():
        plan = load_carry_plan(REPO_ROOT / "config" / cfg_name)
        assert plan.policy.min_predicted_carry_bps_h == D("0")
        if cfg_name in ("carry-paper-7v.toml", "carry-live.toml"):
            assert plan.policy.prefer_predicted_funding_rate is True
        else:
            assert plan.policy.prefer_predicted_funding_rate is False
        norm = replace(plan, state_path=base_dir / db_name)
        assert norm.fingerprint() == exp_fp
        assert norm.legacy_fingerprint() == exp_leg_fp

    base_text = (REPO_ROOT / "config" / "carry-paper.toml").read_text(encoding="utf-8")
    paper_base = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    text_7v = (REPO_ROOT / "config" / "carry-paper-7v.toml").read_text(encoding="utf-8")
    plan_7v = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")

    # Explicit disabled defaults preserve identical fingerprints (4v & 7v).
    for zero_val in ('"0"', '"0.00"', "0"):
        cfg_dis = tmp_path / "dis.toml"
        cfg_dis.write_text(
            base_text.replace(
                'min_24h_vol_usd = "500000"',
                f'min_24h_vol_usd = "500000"\nmin_predicted_carry_bps_h = {zero_val}\nprefer_predicted_funding_rate = false',
            ),
            encoding="utf-8",
        )
        p_dis = load_carry_plan(cfg_dis)
        assert replace(p_dis, state_path=paper_base.state_path).fingerprint() == paper_base.fingerprint()
        assert replace(p_dis, state_path=paper_base.state_path).legacy_fingerprint() == paper_base.legacy_fingerprint()

        cfg_7v_dis = tmp_path / "dis_7v.toml"
        cfg_7v_dis.write_text(
            text_7v.replace(
                'min_24h_vol_usd = "500000"',
                f'min_24h_vol_usd = "500000"\nmin_predicted_carry_bps_h = {zero_val}',
            ),
            encoding="utf-8",
        )
        p_7v_dis = load_carry_plan(cfg_7v_dis)
        assert replace(p_7v_dis, state_path=plan_7v.state_path).fingerprint() == plan_7v.fingerprint()
        assert replace(p_7v_dis, state_path=plan_7v.state_path).legacy_fingerprint() == plan_7v.legacy_fingerprint()

    # Enabling either opt-in setting alters fingerprint.
    cfg_min = tmp_path / "en_min.toml"
    cfg_min.write_text(
        base_text.replace('min_24h_vol_usd = "500000"', 'min_24h_vol_usd = "500000"\nmin_predicted_carry_bps_h = "0.5"'),
        encoding="utf-8",
    )
    p_min = load_carry_plan(cfg_min)
    assert p_min.policy.min_predicted_carry_bps_h == D("0.5")
    assert replace(p_min, state_path=paper_base.state_path).fingerprint() != paper_base.fingerprint()

    cfg_pref = tmp_path / "en_pref.toml"
    cfg_pref.write_text(
        base_text.replace('min_24h_vol_usd = "500000"', 'min_24h_vol_usd = "500000"\nprefer_predicted_funding_rate = true'),
        encoding="utf-8",
    )
    p_pref = load_carry_plan(cfg_pref)
    assert p_pref.policy.prefer_predicted_funding_rate is True
    assert replace(p_pref, state_path=paper_base.state_path).fingerprint() != paper_base.fingerprint()

    # Invalid values fail closed.
    for bad_dec in ('"-1"', '"NaN"', "true"):
        cfg_bad = tmp_path / "bad_dec.toml"
        cfg_bad.write_text(
            base_text.replace('min_24h_vol_usd = "500000"', f'min_24h_vol_usd = "500000"\nmin_predicted_carry_bps_h = {bad_dec}'),
            encoding="utf-8",
        )
        with pytest.raises((LimitValidationError, CarryConfigError)):
            load_carry_plan(cfg_bad)

    for bad_bool in ('"yes"', "1"):
        cfg_bad_b = tmp_path / "bad_bool.toml"
        cfg_bad_b.write_text(
            base_text.replace('min_24h_vol_usd = "500000"', f'min_24h_vol_usd = "500000"\nprefer_predicted_funding_rate = {bad_bool}'),
            encoding="utf-8",
        )
        with pytest.raises(CarryConfigError, match="prefer_predicted_funding_rate"):
            load_carry_plan(cfg_bad_b)


def test_opt_in_entry_gate_entry_tax_blackout_and_exit_defer() -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    now_s = 1_800_000_000

    # Fallback priority helper check
    leg_all = _make_leg("OKX", "SOL", r8=1.0, cur_rate=2.0, pred_rate=-1.5)
    leg_no_pred = _make_leg("OKX", "SOL", r8=1.0, cur_rate=2.0, pred_rate=None)
    assert resolve_leg_funding_rate_bps_h(leg_all, prefer_predicted=False) == pytest.approx(2.0)
    assert resolve_leg_funding_rate_bps_h(leg_all, prefer_predicted=True) == pytest.approx(-1.5)
    assert resolve_leg_funding_rate_bps_h(leg_no_pred, prefer_predicted=True) == pytest.approx(2.0)

    # 1. Entry predicted carry floor: disabled default allows missing or negative predicted rate.
    snap_collapse = {
        "SOL": {
            "HL": _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, bid=99.98, ask=100.02),
            "OKX": _make_leg(
                "OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR,
                r8=2.0, r24=2.0, cur_rate=2.0, pred_rate=-1.0, bid=100.18, ask=100.22,
            ),
        }
    }
    assert len(
        evaluate_entry_candidates(
            snap_collapse, open_symbols=set(), venue_notional_used={}, excluded_symbols=set(),
            policy=plan.policy, risk=plan.risk, now_s=now_s,
        )
    ) == 1

    pol_pred_gate = replace(plan.policy, min_predicted_carry_bps_h=D("0.5"))
    skips_low: dict[str, int] = {}
    assert (
        evaluate_entry_candidates(
            snap_collapse, open_symbols=set(), venue_notional_used={}, excluded_symbols=set(),
            policy=pol_pred_gate, risk=plan.risk, now_s=now_s, skip_reasons_out=skips_low,
        )
        == []
    )
    assert skips_low == {"low_predicted_carry": 1}

    # Missing predicted rate fails closed when gate enabled.
    snap_missing_pr = {
        "SOL": {
            "HL": _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, bid=99.98, ask=100.02),
            "OKX": _make_leg(
                "OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR,
                r8=2.0, r24=2.0, cur_rate=2.0, pred_rate=None, bid=100.18, ask=100.22,
            ),
        }
    }
    skips_miss: dict[str, int] = {}
    assert (
        evaluate_entry_candidates(
            snap_missing_pr, open_symbols=set(), venue_notional_used={}, excluded_symbols=set(),
            policy=pol_pred_gate, risk=plan.risk, now_s=now_s, skip_reasons_out=skips_miss,
        )
        == []
    )
    assert skips_miss == {"predicted_rate_missing": 1}

    # Passing predicted carry >= min_predicted_carry_bps_h succeeds.
    snap_pass_pr = {
        "SOL": {
            "HL": _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, bid=99.98, ask=100.02),
            "OKX": _make_leg(
                "OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR,
                r8=2.0, r24=2.0, cur_rate=2.0, pred_rate=1.2, bid=100.18, ask=100.22,
            ),
        }
    }
    assert len(
        evaluate_entry_candidates(
            snap_pass_pr, open_symbols=set(), venue_notional_used={}, excluded_symbols=set(),
            policy=pol_pred_gate, risk=plan.risk, now_s=now_s,
        )
    ) == 1

    # 2. Entry tax, min-hold window, blackout & CEX exit defer with prefer_predicted_funding_rate
    # Long OKX (8h) currently has locked rate 0.0 (not paying), but predicted next rate is +3.0 (longs pay 24 bps!).
    okx_long = _make_leg(
        "OKX", "AAA", interval_h=8, next_settle_ts=now_s + 1200,
        r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=3.0,
    )
    hl_short = _make_leg(
        "HL", "AAA", interval_h=1, next_settle_ts=now_s + 1800,
        r8=1.0, r24=1.0, cur_rate=1.0, pred_rate=1.0,
    )
    assert estimate_first_settle_entry_tax_bps(okx_long, hl_short, now_s, prefer_predicted=False) == 0.0
    assert estimate_first_settle_entry_tax_bps(okx_long, hl_short, now_s, prefer_predicted=True) == pytest.approx(24.0)
    win_def, _ = estimate_min_hold_window_net_funding_bps(okx_long, hl_short, now_s, 6, prefer_predicted=False)
    win_pred, _ = estimate_min_hold_window_net_funding_bps(okx_long, hl_short, now_s, 6, prefer_predicted=True)
    assert win_def == pytest.approx(6.0)
    assert win_pred == pytest.approx(-18.0)
    assert _cex_entry_blackout_hit(okx_long, hl_short, plan.policy, now_s) is False
    assert _cex_entry_blackout_hit(okx_long, hl_short, replace(plan.policy, prefer_predicted_funding_rate=True), now_s) is True

    # CEX exit defer: short OKX within 15m of settle has locked +4.0 bps/h, but predicted rate collapsed to -2.0 bps/h.
    hl_long_exit = _make_leg("HL", "BBB", interval_h=1, next_settle_ts=now_s + 600, r8=0.5, cur_rate=0.5, pred_rate=0.5)
    okx_short_exit = _make_leg("OKX", "BBB", interval_h=8, next_settle_ts=now_s + 900, r8=0.1, cur_rate=4.0, pred_rate=-2.0)
    assert _dual_leg_window_net_funding_bps(hl_long_exit, okx_short_exit, now_s, now_s + 900, prefer_predicted=False) == pytest.approx(31.5)
    assert _dual_leg_window_net_funding_bps(hl_long_exit, okx_short_exit, now_s, now_s + 900, prefer_predicted=True) == pytest.approx(-16.5)
    assert select_cex_exit_defer_ts(hl_long_exit, okx_short_exit, plan.policy, now_s) == now_s + 900
    assert select_cex_exit_defer_ts(hl_long_exit, okx_short_exit, replace(plan.policy, prefer_predicted_funding_rate=True), now_s) is None


def test_carry_inversion_tracker_and_runtime_prefer_predicted_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = 1_800_000_000
    ll_unit = _make_leg("HL", "SOL", cur_rate=0.0, pred_rate=0.0, fetched_ts=t0)
    ls_unit = _make_leg("OKX", "SOL", interval_h=8, cur_rate=2.0, pred_rate=-4.0, fetched_ts=t0)

    tr_default = CarryInversionTracker(inversion_stop_bps_h=D("3.0"), persist_mins=10, max_gap_secs=180, prefer_predicted_rate=False)
    tr_pred = CarryInversionTracker(inversion_stop_bps_h=D("3.0"), persist_mins=10, max_gap_secs=180, prefer_predicted_rate=True)

    for dt in range(0, 601, 120):
        ll_t = replace(ll_unit, fetched_ts=t0 + dt)
        ls_t = replace(ls_unit, fetched_ts=t0 + dt)
        hit_def, elapsed_def = tr_default.observe_legs(position_id="P1", leg_l=ll_t, leg_s=ls_t, now_s=t0 + dt)
        hit_pred, elapsed_pred = tr_pred.observe_legs(position_id="P1", leg_l=ll_t, leg_s=ls_t, now_s=t0 + dt)
        assert hit_def is False and elapsed_def == 0
        if dt < 600:
            assert hit_pred is False
        else:
            assert hit_pred is True and elapsed_pred == 600

    # Stale fetched_ts ignores breach cleanly; NaN live_carry degrades like None without raising.
    assert tr_pred.observe_legs(
        position_id="P2",
        leg_l=replace(ll_unit, fetched_ts=t0 - 1000),
        leg_s=ls_unit,
        now_s=t0,
        max_slow_age_s=120,
    ) == (False, 0)
    assert tr_pred.observe(position_id="P2", live_carry_bps_h=float("nan"), now_s=t0) == (False, 0)

    # Runtime integration: prefer_predicted_funding_rate=True triggers carry_inversion_30m while False stays OPEN.
    clock = [float(t0)]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.01"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), contract_multiplier=D("0.1"), price_increment=D("0.01"))
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}

    statuses: dict[bool, tuple[str, str | None]] = {}
    for prefer_pred in (False, True):
        plan = replace(
            base_plan,
            state_path=tmp_path / f"rt_{prefer_pred}.sqlite3",
            policy=replace(base_plan.policy, prefer_predicted_funding_rate=prefer_pred),
        )
        led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
        strat = _create_carry_strategy(plan, led, mode="paper")
        strat._specs_from_cache = lambda: specs
        strat.enable_notifier_snapshots(True)
        led.create_position(
            position_id="RT-1", symbol="SOL", long_venue="HL", short_venue="OKX",
            iid_long=spec_l.instrument_id, iid_short=spec_s.instrument_id, opened_ts=t0 - 3600,
            entry_l=100.0, entry_s=100.0, entry_basis_bps=0.0, target_base_qty=D("1.0"),
        )
        led.update_position_status("RT-1", status="OPEN", ts_s=t0 - 3590, long_base_qty=D("1.0"), short_base_qty=D("1.0"))
        for step in range(0, 1860, 120):
            cur_t = t0 + step
            clock[0] = float(cur_t)
            strat.live_quotes[spec_l.instrument_id] = (99.98, 100.02)
            strat.live_quotes[spec_s.instrument_id] = (99.98, 100.02)
            strat.live_quote_ts[spec_l.instrument_id] = clock[0]
            strat.live_quote_ts[spec_s.instrument_id] = clock[0]
            strat.live_mids[spec_l.instrument_id] = 100.0
            strat.live_mids[spec_s.instrument_id] = 100.0
            strat.live_mid_ts[spec_l.instrument_id] = clock[0]
            strat.live_mid_ts[spec_s.instrument_id] = clock[0]
            ll = _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, premium_bps=1.0, fetched_ts=cur_t)
            ls = _make_leg(
                "OKX", "SOL", interval_h=8, next_settle_ts=t0 + 8 * HOUR,
                r8=1.5, r24=1.5, cur_rate=1.5, pred_rate=-4.0, premium_bps=-15.0, fetched_ts=cur_t,
            )
            strat._apply_slow_snapshot({"SOL": {"HL": ll, "OKX": ls}}, poll_ts_s=cur_t)

        snap_noti = strat.notifier_market_snapshot()
        assert snap_noti["SOL"]["OKX"]["predicted_rate_bps_h"] == pytest.approx(-4.0)
        assert snap_noti["SOL"]["OKX"]["premium_bps"] == pytest.approx(-15.0)
        row = dict(led.conn.execute("SELECT status, close_reason FROM positions WHERE position_id='RT-1'").fetchone())
        statuses[prefer_pred] = (str(row["status"]), row["close_reason"])
        strat.close_slow_poller(wait=True)
        led.close()

    assert statuses[False] == ("OPEN", None)
    assert statuses[True] == ("CLOSING", "carry_inversion_30m")


def _build_collapsing_pr_tape(
    tape_dir: Path,
    *,
    include_pr: bool,
    t0_okx_pr: float = -4.0,
) -> int:
    t0 = 1_800_000_000
    hl_iid = "SOL-USD-PERP.HYPERLIQUID"
    okx_iid = "SOL-USDT-SWAP.OKX"
    settle_1 = t0 + 2 * HOUR  # 2h after entry

    def _row_leg(v: str, iid: str, ih: int, ns: int, r8: float, cr: float, pr: float | None, b: float, a: float) -> dict[str, Any]:
        row: dict[str, Any] = {
            "s": "SOL", "v": v, "ac": "CRYPTO", "iid": iid, "ih": ih, "ns": ns,
            "r8": r8, "r24": r8, "cr": cr, "mp": 0.5 * (b + a), "b": b, "a": a,
            "v24": 5_000_000.0, "v1": 100_000.0,
        }
        if include_pr and pr is not None:
            row["pr"] = pr
            row["prem"] = -20.0 if pr < 0 else 5.0
        return row

    slow_20270115: list[dict[str, Any]] = []
    fast_20270115: list[dict[str, Any]] = []

    slow_20270115.append({
        "ts": t0,
        "legs": [
            _row_leg("HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 0.0, 99.98, 100.02),
            _row_leg("OKX", okx_iid, 8, settle_1, 2.0, 2.0, t0_okx_pr, 100.18, 100.22),
        ],
    })
    fast_20270115.extend([
        {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.18, "a": 100.22, "m": 100.20},
        {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.96, "a": 99.98, "m": 99.97},
        {"ts": t0 + 2.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
    ])

    # Mid-hold (+2m to +40m at 120s cadence <= 180s max_gap_secs): locked OKX cr stays +2.0 so default
    # inversion tracker stays silent, while pr=-4.0 triggers 30m inversion stop under prefer_predicted_funding_rate=True.
    for step in range(120, 2401, 120):
        ts_c = t0 + step
        slow_20270115.append({
            "ts": ts_c,
            "legs": [
                _row_leg("HL", hl_iid, 1, ts_c + HOUR, 0.0, 0.0, 0.0, 99.98, 100.02),
                _row_leg("OKX", okx_iid, 8, settle_1, 2.0, 2.0, -4.0, 100.00, 100.04),
            ],
        })
        fast_20270115.extend([
            {"ts": ts_c + 0.4, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": ts_c + 0.5, "iid": okx_iid, "b": 100.00, "a": 100.04, "m": 100.02},
            {"ts": ts_c + 1.0, "iid": hl_iid, "b": 100.03, "a": 100.05, "m": 100.04},
            {"ts": ts_c + 2.0, "iid": hl_iid, "b": 100.05, "a": 100.07, "m": 100.06},
            {"ts": ts_c + 3.0, "iid": hl_iid, "b": 100.07, "a": 100.09, "m": 100.08},
        ])

    # After settle_1 (+2h30m), OKX funding realizes negative (-4.0) and decays cleanly.
    t_after = settle_1 + 1800
    slow_20270115.append({
        "ts": t_after,
        "legs": [
            _row_leg("HL", hl_iid, 1, t_after + HOUR, 0.0, 0.0, 0.0, 99.98, 100.02),
            _row_leg("OKX", okx_iid, 8, settle_1 + 8 * HOUR, -4.0, -4.0, -4.0, 100.00, 100.04),
        ],
    })
    fast_20270115.extend([
        {"ts": t_after + 0.4, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
        {"ts": t_after + 0.5, "iid": okx_iid, "b": 100.00, "a": 100.04, "m": 100.02},
        {"ts": t_after + 1.0, "iid": hl_iid, "b": 100.05, "a": 100.07, "m": 100.06},
    ])

    # Later (+7h): full close after min_hold=6h
    t_exit = t0 + 7 * HOUR
    slow_20270115.append({
        "ts": t_exit,
        "legs": [
            _row_leg("HL", hl_iid, 1, t_exit + HOUR, 0.0, 0.0, 0.0, 99.98, 100.02),
            _row_leg("OKX", okx_iid, 8, settle_1 + 8 * HOUR, 0.1, 0.1, 0.1, 100.00, 100.04),
        ],
    })
    fast_20270115.extend([
        {"ts": t_exit + 0.4, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
        {"ts": t_exit + 0.5, "iid": okx_iid, "b": 100.00, "a": 100.04, "m": 100.02},
        {"ts": t_exit + 1.0, "iid": hl_iid, "b": 100.03, "a": 100.05, "m": 100.04},
        {"ts": t_exit + 2.0, "iid": hl_iid, "b": 100.05, "a": 100.07, "m": 100.06},
        {"ts": t_exit + 3.0, "iid": hl_iid, "b": 100.07, "a": 100.09, "m": 100.08},
    ])

    _write_gz(tape_dir / "slow_snapshots_20270115.jsonl.gz", slow_20270115)
    _write_gz(tape_dir / "fast_bbo_20270115.jsonl.gz", fast_20270115)
    return t0


def test_replay_carry_tape_predicted_funding_parity_and_gains(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")

    # 1. Legacy tape (missing pr/prem): default replay runs normally; opt-in min_predicted_carry fails closed.
    legacy_dir = tmp_path / "legacy_tape"
    legacy_dir.mkdir()
    _build_collapsing_pr_tape(legacy_dir, include_pr=False)
    rep_legacy = replay_tape(tape_dir=legacy_dir, plan=plan, execution_mode="hybrid")
    assert rep_legacy["summary"]["total_trades"] == 1
    assert rep_legacy["diagnostics"]["skip_predicted_rate_missing"] == 0

    rep_legacy_gated = replay_tape(
        tape_dir=legacy_dir,
        plan=plan,
        policy_override=replace(plan.policy, min_predicted_carry_bps_h=D("0.5")),
        execution_mode="hybrid",
    )
    assert rep_legacy_gated["summary"]["total_trades"] == 0
    assert rep_legacy_gated["diagnostics"]["skip_predicted_rate_missing"] >= 1

    # 2. Collapsing pr at entry: baseline enters; min_predicted_carry_bps_h blocks via gate;
    #    prefer_predicted_funding_rate blocks via predicted entry_tax_bps.
    pr_entry_dir = tmp_path / "pr_entry_tape"
    pr_entry_dir.mkdir()
    _build_collapsing_pr_tape(pr_entry_dir, include_pr=True, t0_okx_pr=-4.0)

    rep_entry_base = replay_tape(tape_dir=pr_entry_dir, plan=plan, execution_mode="hybrid")
    assert rep_entry_base["summary"]["total_trades"] == 1
    assert rep_entry_base["trades"][0]["close_reason"] == "carry_decay"

    rep_blocked = replay_tape(
        tape_dir=pr_entry_dir,
        plan=plan,
        policy_override=replace(plan.policy, min_predicted_carry_bps_h=D("0.5")),
        execution_mode="hybrid",
    )
    assert rep_blocked["summary"]["total_trades"] == 0
    assert rep_blocked["diagnostics"]["skip_low_predicted_carry"] >= 1

    rep_tax_blocked = replay_tape(
        tape_dir=pr_entry_dir,
        plan=plan,
        policy_override=replace(plan.policy, prefer_predicted_funding_rate=True),
        execution_mode="hybrid",
    )
    assert rep_tax_blocked["summary"]["total_trades"] == 0

    # 3. Healthy entry followed by mid-hold pr collapse: prefer_predicted_funding_rate exits early via inversion.
    pr_mid_dir = tmp_path / "pr_mid_tape"
    pr_mid_dir.mkdir()
    _build_collapsing_pr_tape(pr_mid_dir, include_pr=True, t0_okx_pr=2.0)

    rep_mid_base = replay_tape(tape_dir=pr_mid_dir, plan=plan, execution_mode="hybrid")
    assert rep_mid_base["summary"]["total_trades"] == 1
    assert rep_mid_base["trades"][0]["close_reason"] == "carry_decay"

    rep_pref = replay_tape(
        tape_dir=pr_mid_dir,
        plan=plan,
        policy_override=replace(plan.policy, prefer_predicted_funding_rate=True),
        execution_mode="hybrid",
    )
    assert rep_pref["summary"]["total_trades"] == 1
    assert rep_pref["trades"][0]["close_reason"] == "carry_inversion_30m"
    assert rep_pref["trades"][0]["closed_ts"] < rep_mid_base["trades"][0]["closed_ts"]

    # 4. CLI flag wiring and validation fail-closed check
    json_out = tmp_path / "cli_out.json"
    rc = replay_main([
        "--tape-dir", str(pr_entry_dir),
        "--config", str(REPO_ROOT / "config" / "carry-paper.toml"),
        "--min-predicted-carry-bps-h", "0.5",
        "--prefer-predicted-funding-rate",
        "--json-out", str(json_out),
    ])
    assert rc == 0
    cli_rep = json.loads(json_out.read_text(encoding="utf-8"))
    assert cli_rep["policy"]["min_predicted_carry_bps_h"] == "0.5"
    assert cli_rep["policy"]["prefer_predicted_funding_rate"] is True
    assert cli_rep["summary"]["total_trades"] == 0
    assert cli_rep["diagnostics"]["skip_low_predicted_carry"] >= 1

    rc_no = replay_main([
        "--tape-dir", str(pr_entry_dir),
        "--config", str(REPO_ROOT / "config" / "carry-paper.toml"),
        "--no-prefer-predicted-funding-rate",
        "--json-out", str(json_out),
    ])
    assert rc_no == 0
    assert json.loads(json_out.read_text(encoding="utf-8"))["policy"]["prefer_predicted_funding_rate"] is False

    rc_bad = replay_main([
        "--tape-dir", str(pr_entry_dir),
        "--config", str(REPO_ROOT / "config" / "carry-paper.toml"),
        "--min-predicted-carry-bps-h", "-0.5",
    ])
    assert rc_bad == 2


def test_okx_current_period_method_prediction_and_single_symbol_fallback() -> None:
    now_s = 1_800_000_000
    inst = {
        "data": [
            {"instId": "BTC-USDT-SWAP", "state": "live", "settleCcy": "USDT", "uly": "BTC-USDT"},
            {"instId": "ETH-USDT-SWAP", "state": "live", "settleCcy": "USDT", "uly": "ETH-USDT"},
            {"instId": "SOL-USDT-SWAP", "state": "live", "settleCcy": "USDT", "uly": "SOL-USDT"},
            {"instId": "XRP-USDT-SWAP", "state": "live", "settleCcy": "USDT", "uly": "XRP-USDT"},
        ]
    }
    tickers = {
        "data": [
            {"instId": "BTC-USDT-SWAP", "last": "60000", "bidPx": "59999", "askPx": "60001", "volCcy24h": "100"},
            {"instId": "ETH-USDT-SWAP", "last": "3000", "bidPx": "2999", "askPx": "3001", "volCcy24h": "100"},
            {"instId": "SOL-USDT-SWAP", "last": "150", "bidPx": "149.9", "askPx": "150.1", "volCcy24h": "100"},
            {"instId": "XRP-USDT-SWAP", "last": "2.0", "bidPx": "1.999", "askPx": "2.001", "volCcy24h": "100"},
        ]
    }
    funding = {
        "data": [
            {
                "instId": "BTC-USDT-SWAP",
                "method": " CURRENT_PERIOD ",
                "fundingRate": "0.0008",
                "nextFundingRate": "",
                "fundingTime": str((now_s + 2 * HOUR) * 1000),
                "nextFundingTime": str((now_s + 10 * HOUR) * 1000),
            },
            {
                "instId": "ETH-USDT-SWAP",
                "method": "current_period",
                "fundingRate": "0.0004",
                "nextFundingRate": "-0.0008",
                "fundingTime": str((now_s + HOUR) * 1000),
                "nextFundingTime": str((now_s + 5 * HOUR) * 1000),
            },
            {
                "instId": "SOL-USDT-SWAP",
                "method": "next_period",
                "fundingRate": "0.0008",
                "nextFundingRate": "",
                "fundingTime": str((now_s + 2 * HOUR) * 1000),
                "nextFundingTime": str((now_s + 10 * HOUR) * 1000),
            },
            {
                "instId": "XRP-USDT-SWAP",
                "fundingRate": "0.0008",
                "nextFundingRate": "",
                "fundingTime": str((now_s + 2 * HOUR) * 1000),
                "nextFundingTime": str((now_s + 10 * HOUR) * 1000),
            },
        ]
    }
    legs = parse_okx_tickers(inst, tickers, funding, now_s=now_s)
    assert legs["BTC"].predicted_rate_bps_h == pytest.approx(1.0)
    assert legs["ETH"].predicted_rate_bps_h == pytest.approx(-2.0)  # explicit nextFundingRate wins
    assert legs["SOL"].predicted_rate_bps_h is None  # next_period stays strict
    assert legs["XRP"].predicted_rate_bps_h is None  # absent method stays strict

    # Single-symbol funding-rate fallback in _fetch_leg_detail_uncached respects method == current_period vs next_period.
    sol_method = ["current_period"]

    def fake_http(url: str, body: dict | None = None, *, headers: dict[str, str] | None = None):
        if "okx.com" in url:
            if "public/instruments" in url:
                return {"data": [{"instId": "SOL-USDT-SWAP", "state": "live", "settleCcy": "USDT", "uly": "SOL-USDT"}]}
            if "market/tickers" in url:
                return {"data": [{"instId": "SOL-USDT-SWAP", "last": "150", "bidPx": "149.9", "askPx": "150.1", "volCcy24h": "10000"}]}
            if "instId=ANY" in url:
                return {"data": []}  # force per-symbol fallback in _fetch_leg_detail_uncached
            if "public/funding-rate?" in url:
                return {
                    "data": [
                        {
                            "instId": "SOL-USDT-SWAP",
                            "method": sol_method[0],
                            "fundingRate": "0.0008",
                            "nextFundingRate": "",
                            "fundingTime": str((now_s + 2 * HOUR) * 1000),
                            "nextFundingTime": str((now_s + 10 * HOUR) * 1000),
                        }
                    ]
                }
            if "funding-rate-history" in url:
                return {"data": [{"fundingTime": str((now_s - k * 8 * HOUR) * 1000), "realizedRate": "0.0008"} for k in range(1, 5)]}
            if "market/candles" in url:
                return {"data": [[str((now_s - 7200) * 1000), "150", "150", "150", "150", "100", "0", "15000"], [str((now_s - 3600) * 1000), "150", "150", "150", "150", "100", "0", "15000"]]}
        if "bybit.com" in url:
            if "instruments-info" in url:
                return {"result": {"list": [{"symbol": "SOLUSDT", "fundingInterval": 480}]}}
            if "market/tickers" in url:
                return {"result": {"list": [{"symbol": "SOLUSDT", "markPrice": "150", "indexPrice": "150", "bid1Price": "149.9", "ask1Price": "150.1", "fundingRate": "0.0000", "turnover24h": "5000000"}]}}
            if "funding/history" in url:
                return {"result": {"list": [{"fundingRateTimestamp": str((now_s - k * 8 * HOUR) * 1000), "fundingRate": "0.0000"} for k in range(1, 5)]}}
            if "market/kline" in url:
                return {"result": {"list": [[str((now_s - 7200) * 1000), "150", "150", "150", "150", "100", "15000"], [str((now_s - 3600) * 1000), "150", "150", "150", "150", "100", "15000"]]}}
        return {}

    feed_cp = PublicCarryFeed(venues=("OKX", "BYBIT"), http_get=fake_http)
    snap_cp = feed_cp.poll_snapshot(now_s=now_s)
    assert snap_cp["SOL"]["OKX"].current_rate_bps_h == pytest.approx(1.0)
    assert snap_cp["SOL"]["OKX"].predicted_rate_bps_h == pytest.approx(1.0)

    sol_method[0] = "next_period"
    feed_np = PublicCarryFeed(venues=("OKX", "BYBIT"), http_get=fake_http)
    snap_np = feed_np.poll_snapshot(now_s=now_s)
    assert snap_np["SOL"]["OKX"].current_rate_bps_h == pytest.approx(1.0)
    assert snap_np["SOL"]["OKX"].predicted_rate_bps_h is None


def test_cached_detail_does_not_resurrect_missing_fresh_predictions() -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    pol_gate = replace(plan.policy, min_predicted_carry_bps_h=D("1.0"))

    # 1_800_003_600 is an exact 1h settlement boundary.
    settle_ts = 1_800_003_600
    t_before = settle_ts - 100
    t_after = settle_ts + 60  # 160s later (< 300s detail cache TTL), across settlement boundary
    lt_rates = [0.00096]  # 0.00096 * 1e2 / 8 = 1.2 bps/h
    byb_rates = ["0.0"]

    def fake_http(url: str, body: dict | None = None, *, headers: dict[str, str] | None = None):
        if "zklighter.elliot.ai" in url:
            if "orderBookDetails" in url:
                return {
                    "order_book_details": [
                        {
                            "symbol": "SOL",
                            "market_id": 2,
                            "market_type": "perp",
                            "status": "active",
                            "is_frozen": False,
                            "mark_price": "150.0",
                            "index_price": "150.0",
                            "daily_quote_token_volume": "5000000",
                        }
                    ]
                }
            if "funding-rates" in url:
                rows = (
                    [{"exchange": "lighter", "symbol": "SOL", "rate": lt_rates[0]}]
                    if lt_rates[0] is not None
                    else []
                )
                return {"funding_rates": rows}
            if "orderBooks" in url:
                return {"order_books": [{"symbol": "SOL", "market_id": 2}]}
            if "orderBookOrders" in url:
                return {"bids": [{"price": "149.99", "remaining_base_amount": "100"}], "asks": [{"price": "150.01", "remaining_base_amount": "100"}]}
            if "/api/v1/fundings" in url:
                return {"fundings": [{"timestamp": t_before - k * HOUR, "rate": "0.012", "direction": "long"} for k in range(1, 26)]}
            if "/api/v1/candles" in url:
                return {"c": [{"t": (t_before - 7200) * 1000, "c": "150", "v": "100", "V": "15000"}, {"t": (t_before - 3600) * 1000, "c": "150", "v": "100", "V": "15000"}]}
        if "bybit.com" in url:
            if "instruments-info" in url:
                return {"result": {"list": [{"symbol": "SOLUSDT", "fundingInterval": 480}]}}
            if "market/tickers" in url:
                return {
                    "result": {
                        "list": [
                            {
                                "symbol": "SOLUSDT",
                                "markPrice": "150.0",
                                "indexPrice": "150.0",
                                "bid1Price": "150.10",
                                "ask1Price": "150.14",
                                "fundingRate": byb_rates[0],
                                "turnover24h": "5000000",
                            }
                        ]
                    }
                }
            if "funding/history" in url:
                return {"result": {"list": [{"fundingRateTimestamp": str((t_before - HOUR - k * 8 * HOUR) * 1000), "fundingRate": "0.0"} for k in range(4)]}}
            if "market/kline" in url:
                return {"result": {"list": [[str((t_before - 7200) * 1000), "150", "150", "150", "150", "100", "15000"], [str((t_before - 3600) * 1000), "150", "150", "150", "150", "100", "15000"]]}}
        return {}

    feed = PublicCarryFeed(venues=("LIGHTER", "BYBIT"), http_get=fake_http)

    # Poll 1: Lighter predicts 1.2 bps/h (and cache stores 1.2); Bybit has 0.0 -> gate passes if short is Lighter.
    snap1 = feed.poll_snapshot(now_s=t_before)
    assert snap1["SOL"]["LIGHTER"].predicted_rate_bps_h == pytest.approx(1.2)
    assert snap1["SOL"]["BYBIT"].predicted_rate_bps_h == 0.0
    assert check_entry_predicted_carry_gate(snap1["SOL"]["BYBIT"], snap1["SOL"]["LIGHTER"], pol_gate) is None

    # Poll 2 across settlement within 300s detail cache TTL: fresh bulk poll returns missing Lighter and Bybit predictions.
    lt_rates[0] = None
    byb_rates[0] = "bad"
    snap2 = feed.poll_snapshot(now_s=t_after)
    assert snap2["SOL"]["LIGHTER"].predicted_rate_bps_h is None
    assert snap2["SOL"]["BYBIT"].predicted_rate_bps_h is None
    assert (
        check_entry_predicted_carry_gate(snap2["SOL"]["BYBIT"], snap2["SOL"]["LIGHTER"], pol_gate)
        == "predicted_rate_missing"
    )
    skips: dict[str, int] = {}
    assert (
        evaluate_entry_candidates(
            snap2,
            open_symbols=set(),
            venue_notional_used={},
            excluded_symbols=set(),
            policy=pol_gate,
            risk=plan.risk,
            now_s=t_after,
            skip_reasons_out=skips,
        )
        == []
    )
    assert skips == {"predicted_rate_missing": 1}

    # OKX _apply_cached_detail when okx_bulk_funding omits the symbol:
    # cached predicted_rate_bps_h may fill ONLY before cached next_settle_ts, never across settlement boundary.
    okx_cached = {
        "r8": 1.0,
        "r24": 1.0,
        "iv": 8,
        "next_settle_ts": settle_ts,
        "current_rate_bps_h": 1.0,
        "predicted_rate_bps_h": 2.5,
        "prev_1h_price": 150.0,
        "vol1h_usd": 15_000.0,
    }
    leg_okx_miss = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=settle_ts, r8=None, cur_rate=None, pred_rate=None, fetched_ts=t_before)
    before_res = feed._apply_cached_detail(leg_okx_miss, okx_cached, okx_bulk_funding={})
    assert before_res.predicted_rate_bps_h == pytest.approx(2.5)

    after_res = feed._apply_cached_detail(replace(leg_okx_miss, fetched_ts=t_after), okx_cached, okx_bulk_funding={})
    assert after_res.predicted_rate_bps_h is None


def test_predicted_carry_gate_exact_decimal_boundary() -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    leg_long = _make_leg("HL", "SOL", r8=0.0, cur_rate=0.0, pred_rate=0.8, bid=99.98, ask=100.02)
    leg_short = _make_leg(
        "OKX",
        "SOL",
        interval_h=8,
        next_settle_ts=1_800_000_000 + 2 * HOUR,
        r8=2.0,
        r24=2.0,
        cur_rate=2.0,
        pred_rate=1.2,
        bid=100.18,
        ask=100.22,
    )
    # Verify test actually hits IEEE 754 binary-float subtraction drift (0.3999999999999999 < 0.4).
    assert (1.2 - 0.8) < 0.4

    pol_exact = replace(plan.policy, min_predicted_carry_bps_h=D("0.4"))
    assert check_entry_predicted_carry_gate(leg_long, leg_short, pol_exact) is None

    cands = evaluate_entry_candidates(
        {"SOL": {"HL": leg_long, "OKX": leg_short}},
        open_symbols=set(),
        venue_notional_used={},
        excluded_symbols=set(),
        policy=pol_exact,
        risk=plan.risk,
        now_s=1_800_000_000,
    )
    assert len(cands) == 1

    pol_above = replace(plan.policy, min_predicted_carry_bps_h=D("0.400001"))
    assert check_entry_predicted_carry_gate(leg_long, leg_short, pol_above) == "low_predicted_carry"
