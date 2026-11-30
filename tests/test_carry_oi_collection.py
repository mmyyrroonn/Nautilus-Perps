"""Unit tests for Issue #177: slow-layer one-sided USD OI collection, recording, and replay."""
from __future__ import annotations

from decimal import Decimal
import gzip
import json
import math
from pathlib import Path

import pytest

from scripts.replay_carry_tape import _decode_slow_snapshot
from src.carry.funding_feed import (
    HOUR,
    LegMarketInfo,
    PublicCarryFeed,
    _opt_nonneg_float,
    parse_bitget_tickers,
    parse_bybit_tickers,
    parse_hl_meta_and_ctxs,
    parse_lighter_snapshots,
    parse_okx_tickers,
)
from src.carry.recorder import CarryRecorder


def _make_leg(venue: str, symbol: str, *, oi_usd: float | None = None) -> LegMarketInfo:
    return LegMarketInfo(
        venue=venue,
        symbol=symbol,
        raw_symbol=symbol,
        instrument_id=f"{symbol}.{venue}",
        asset_class="CRYPTO",
        interval_h=1,
        next_settle_ts=1_800_003_600,
        r8_bps_h=0.5,
        r24_bps_h=0.4,
        current_rate_bps_h=0.6,
        mark_price=100.0,
        prev_1h_price=99.5,
        bid=99.9,
        ask=100.1,
        vol24_usd=2_000_000.0,
        vol1h_usd=100_000.0,
        fetched_ts=1_800_000_000,
        oi_usd=oi_usd,
    )


def test_opt_nonneg_float_and_leg_market_info_compat() -> None:
    assert _opt_nonneg_float(0) == 0.0
    assert _opt_nonneg_float(0.0) == 0.0
    assert _opt_nonneg_float("0") == 0.0
    assert _opt_nonneg_float("0.0") == 0.0
    neg_zero = _opt_nonneg_float("-0.0")
    assert neg_zero == 0.0 and math.copysign(1.0, neg_zero) > 0.0
    assert _opt_nonneg_float(123) == 123.0
    assert _opt_nonneg_float(123.5) == 123.5
    assert _opt_nonneg_float(" 123.5 ") == 123.5
    assert _opt_nonneg_float(Decimal("42.25")) == 42.25

    for invalid in (
        None,
        "",
        "   ",
        "bad",
        True,
        False,
        float("nan"),
        "NaN",
        "nan",
        float("inf"),
        float("-inf"),
        "inf",
        "+inf",
        "-inf",
        -0.01,
        "-10",
        [],
        {},
    ):
        assert _opt_nonneg_float(invalid) is None

    # Positional (17 args) & keyword compatibility without oi_usd
    pos_leg = LegMarketInfo(
        "HL", "BTC", "BTC", "BTC-USD-PERP.HYPERLIQUID", "CRYPTO",
        1, 1_800_003_600, 0.1, 0.2, 0.3, 60000.0, None, 59999.0, 60001.0, 1e6, None, 1_800_000_000,
    )
    assert pos_leg.market_id is None
    assert pos_leg.oi_usd is None
    kw_leg = LegMarketInfo(
        venue="HL",
        symbol="ETH",
        raw_symbol="ETH",
        instrument_id="ETH-USD-PERP.HYPERLIQUID",
        asset_class="CRYPTO",
        interval_h=1,
        next_settle_ts=1_800_003_600,
        r8_bps_h=None,
        r24_bps_h=None,
        current_rate_bps_h=None,
        mark_price=3000.0,
        prev_1h_price=None,
        bid=2999.0,
        ask=3001.0,
        vol24_usd=1e6,
        vol1h_usd=None,
        fetched_ts=1_800_000_000,
        market_id=2,
    )
    assert kw_leg.oi_usd is None


def test_parse_hl_meta_and_ctxs_one_sided_oi_mainnet_and_xyz() -> None:
    now_s = 1_800_000_000
    main_payload = [
        {"universe": [{"name": "BTC"}, {"name": "ZERO"}, {"name": "BAD"}, {"name": "NEG"}]},
        [
            {"markPx": "60000", "midPx": "60000", "funding": "0.0001", "dayNtlVlm": "5000000", "openInterest": "125.5"},
            {"markPx": "10", "midPx": "10", "funding": "0.0001", "dayNtlVlm": "100000", "openInterest": "0"},
            {"markPx": "10", "midPx": "10", "funding": "0.0001", "dayNtlVlm": "100000", "openInterest": "NaN"},
            {"markPx": "10", "midPx": "10", "funding": "0.0001", "dayNtlVlm": "100000", "openInterest": "-5"},
        ],
    ]
    legs_main = parse_hl_meta_and_ctxs(main_payload, is_xyz=False, now_s=now_s)
    assert legs_main["BTC"].oi_usd == pytest.approx(125.5 * 60000.0)
    assert legs_main["ZERO"].oi_usd == 0.0
    assert legs_main["BAD"].oi_usd is None
    assert legs_main["NEG"].oi_usd is None

    xyz_payload = [
        {"universe": [{"name": "xyz:TSLA"}, {"name": "xyz:NVDA"}]},
        [
            {"markPx": "250", "midPx": "250", "funding": "0.00005", "dayNtlVlm": "2000000", "openInterest": "4000"},
            {"markPx": "120", "midPx": "120", "funding": "0.00005", "dayNtlVlm": "2000000", "openInterest": True},
        ],
    ]
    legs_xyz = parse_hl_meta_and_ctxs(xyz_payload, is_xyz=True, now_s=now_s)
    assert legs_xyz["TSLA"].asset_class == "RWA"
    assert legs_xyz["TSLA"].oi_usd == pytest.approx(4000.0 * 250.0)
    assert legs_xyz["NVDA"].oi_usd is None


def test_parse_lighter_snapshots_ignores_two_sided_open_interest_usd() -> None:
    now_s = 1_800_000_000
    details = {
        "order_book_details": [
            {
                "symbol": "SOL",
                "market_id": 1,
                "market_type": "perp",
                "status": "active",
                "is_frozen": False,
                "mark_price": "100.0",
                "daily_quote_token_volume": "5000000",
                "open_interest": "50.0",
                "open_interest_usd": "10000.0",  # two-sided (2x notional) must be ignored
            },
            {
                "symbol": "ETH",
                "market_id": 2,
                "market_type": "perp",
                "status": "active",
                "is_frozen": False,
                "mark_price": None,
                "last_trade_price": "3000.0",
                "daily_quote_token_volume": "5000000",
                "open_interest": "0",
                "open_interest_usd": "999999.0",
            },
            {
                "symbol": "DOGE",
                "market_id": 3,
                "market_type": "perp",
                "status": "active",
                "is_frozen": False,
                "mark_price": "0.2",
                "daily_quote_token_volume": "5000000",
                "open_interest_usd": "888888.0",  # missing open_interest must NOT fall back to two-sided USD
            },
            {
                "symbol": "BAD",
                "market_id": 4,
                "market_type": "perp",
                "status": "active",
                "is_frozen": False,
                "mark_price": "10.0",
                "daily_quote_token_volume": "5000000",
                "open_interest": "inf",
                "open_interest_usd": "1000.0",
            },
        ]
    }
    funding = {"funding_rates": [{"exchange": "lighter", "symbol": "SOL", "rate": 0.0008}]}
    legs = parse_lighter_snapshots(details, funding, now_s=now_s)
    assert legs["SOL"].oi_usd == pytest.approx(5000.0)
    assert legs["ETH"].oi_usd == 0.0
    assert legs["DOGE"].oi_usd is None
    assert legs["BAD"].oi_usd is None


def test_parse_bybit_tickers_oi_value_priority_and_base_fallback() -> None:
    now_s = 1_800_000_000
    payload = {
        "result": {
            "list": [
                {
                    "symbol": "BTCUSDT",
                    "markPrice": "50000",
                    "bid1Price": "49999",
                    "ask1Price": "50001",
                    "turnover24h": "5000000",
                    "singleOpenInterestValue": "10000",
                    "singleOpenInterest": "0.2",
                    "openInterestValue": "20000",
                    "openInterest": "0.4",
                },
                {
                    "symbol": "ZEROUSDT",
                    "markPrice": "10",
                    "bid1Price": "9.99",
                    "ask1Price": "10.01",
                    "turnover24h": "500000",
                    "singleOpenInterestValue": "0",
                    "singleOpenInterest": "100",
                    "openInterestValue": "2000",
                    "openInterest": "200",
                },
                {
                    "symbol": "ETHUSDT",
                    "markPrice": "3000",
                    "bid1Price": "2999",
                    "ask1Price": "3001",
                    "turnover24h": "4000000",
                    "singleOpenInterestValue": "",
                    "singleOpenInterest": "250",
                    "openInterestValue": "1500000",
                    "openInterest": "500",
                },
                {
                    "symbol": "SOLUSDT",
                    "markPrice": "150",
                    "bid1Price": "149.9",
                    "ask1Price": "150.1",
                    "turnover24h": "3000000",
                    "singleOpenInterestValue": "-10",
                    "singleOpenInterest": "400",
                    "openInterestValue": "120000",
                    "openInterest": "800",
                },
                {
                    "symbol": "LEGACYUSDT",
                    "markPrice": "100",
                    "bid1Price": "99.9",
                    "ask1Price": "100.1",
                    "turnover24h": "2000000",
                    "openInterestValue": "20000",
                    "openInterest": "200",
                },
                {
                    "symbol": "BADUSDT",
                    "markPrice": "5",
                    "bid1Price": "4.99",
                    "ask1Price": "5.01",
                    "turnover24h": "100000",
                    "singleOpenInterestValue": "NaN",
                    "singleOpenInterest": False,
                    "openInterestValue": "100",
                    "openInterest": "20",
                },
            ]
        }
    }
    legs = parse_bybit_tickers(payload, now_s=now_s)
    assert legs["BTC"].oi_usd == pytest.approx(10_000.0)
    assert legs["ZERO"].oi_usd == 0.0
    assert legs["ETH"].oi_usd == pytest.approx(250.0 * 3000.0)
    assert legs["SOL"].oi_usd == pytest.approx(400.0 * 150.0)
    assert legs["LEGACY"].oi_usd is None
    assert legs["BAD"].oi_usd is None


def test_parse_okx_tickers_oi_priority_fallback_and_backwards_compat() -> None:
    now_s = 1_800_000_000
    inst = {
        "data": [
            {"instId": f"{s}-USDT-SWAP", "state": "live", "settleCcy": "USDT"}
            for s in ("BTC", "ZERO", "ETH", "SOL", "BAD")
        ]
    }
    tickers = {
        "data": [
            {"instId": "BTC-USDT-SWAP", "last": "60000", "bidPx": "59999", "askPx": "60001", "volCcy24h": "100"},
            {"instId": "ZERO-USDT-SWAP", "last": "10", "bidPx": "9.9", "askPx": "10.1", "volCcy24h": "100"},
            {"instId": "ETH-USDT-SWAP", "last": "3000", "bidPx": "2999", "askPx": "3001", "volCcy24h": "100"},
            {"instId": "SOL-USDT-SWAP", "last": "150", "bidPx": "149.9", "askPx": "150.1", "volCcy24h": "100"},
            {"instId": "BAD-USDT-SWAP", "last": "5", "bidPx": "4.9", "askPx": "5.1", "volCcy24h": "100"},
        ]
    }

    # Backwards-compatible call without oi_payload
    legacy_legs = parse_okx_tickers(inst, tickers, None, now_s=now_s)
    assert all(leg.oi_usd is None for leg in legacy_legs.values())

    oi_payload = {
        "data": [
            {"instId": "BTC-USDT-SWAP", "oiUsd": "2400000.25", "oiCcy": "999"},
            {"instId": "ZERO-USDT-SWAP", "oiUsd": "0", "oiCcy": "100"},
            {"instId": "ETH-USDT-SWAP", "oiUsd": "", "oiCcy": "500"},
            {"instId": "SOL-USDT-SWAP", "oiUsd": "-1", "oiCcy": "1000"},
            {"instId": "BAD-USDT-SWAP", "oiUsd": "bad", "oiCcy": float("inf")},
            {"instId": "", "oiUsd": "123"},
            "not-a-dict",
        ]
    }
    legs = parse_okx_tickers(inst, tickers, None, oi_payload=oi_payload, now_s=now_s)
    assert legs["BTC"].oi_usd == pytest.approx(2_400_000.25)
    assert legs["ZERO"].oi_usd == 0.0
    assert legs["ETH"].oi_usd == pytest.approx(500.0 * 3000.0)
    assert legs["SOL"].oi_usd == pytest.approx(1000.0 * 150.0)
    assert legs["BAD"].oi_usd is None

    # Malformed oi_payload degrades cleanly
    malformed = parse_okx_tickers(inst, tickers, None, oi_payload={"data": None}, now_s=now_s)
    assert all(leg.oi_usd is None for leg in malformed.values())


def test_parse_bitget_tickers_holding_amount_oi() -> None:
    now_s = 1_800_000_000
    contracts = {
        "code": "00000",
        "data": [
            {
                "symbol": "BTCUSDT", "symbolType": "perpetual", "symbolStatus": "normal",
                "sizeMultiplier": "0.0001", "minTradeNum": "0.0001", "minTradeUSDT": "5",
                "pricePlace": "1", "priceEndStep": "1", "isRwa": "NO", "fundInterval": "8",
            },
            {
                "symbol": "ZEROUSDT", "symbolType": "perpetual", "symbolStatus": "normal",
                "sizeMultiplier": "0.01", "minTradeNum": "0.01", "minTradeUSDT": "5",
                "pricePlace": "2", "priceEndStep": "1", "isRwa": "NO", "fundInterval": "8",
            },
            {
                "symbol": "BADUSDT", "symbolType": "perpetual", "symbolStatus": "normal",
                "sizeMultiplier": "0.01", "minTradeNum": "0.01", "minTradeUSDT": "5",
                "pricePlace": "2", "priceEndStep": "1", "isRwa": "NO", "fundInterval": "8",
            },
        ],
    }
    tickers = {
        "code": "00000",
        "data": [
            {"symbol": "BTCUSDT", "markPrice": "60000", "bidPr": "59999", "askPr": "60001", "usdtVolume": "10000000", "holdingAmount": "300"},
            {"symbol": "ZEROUSDT", "markPrice": "10", "bidPr": "9.99", "askPr": "10.01", "usdtVolume": "1000000", "holdingAmount": "0"},
            {"symbol": "BADUSDT", "markPrice": "25", "bidPr": "24.9", "askPr": "25.1", "usdtVolume": "1000000", "holdingAmount": "-3"},
        ],
    }
    legs = parse_bitget_tickers(contracts, tickers, now_s=now_s)
    assert legs["BTC"].oi_usd == pytest.approx(300.0 * 60000.0)
    assert legs["ZERO"].oi_usd == 0.0
    assert legs["BAD"].oi_usd is None


def test_public_carry_feed_okx_oi_isolation_and_detail_cache_preserves_fresh_oi() -> None:
    now_s = 1_800_000_000
    hl_oi = ["1000"]
    okx_oi = ["2500000"]
    detail_calls = {"hl": 0, "okx": 0}
    raise_okx_oi = [False]
    recorded_okx_headers: list[tuple[str, dict | None]] = []

    def fake_http(url: str, body: dict | None = None, *, headers: dict | None = None):
        if "hyperliquid.xyz" in url:
            rt = (body or {}).get("type")
            if rt == "metaAndAssetCtxs":
                if (body or {}).get("dex") == "xyz":
                    return [{"universe": []}, []]
                return [
                    {"universe": [{"name": "SOL"}]},
                    [{"markPx": "100", "midPx": "100", "funding": "0.0001", "dayNtlVlm": "5000000", "openInterest": hl_oi[0]}],
                ]
            if rt == "fundingHistory":
                detail_calls["hl"] += 1
                return [{"time": (now_s - HOUR) * 1000, "fundingRate": "0.0001"}]
            if rt == "candleSnapshot":
                return [
                    {"t": (now_s - 7200) * 1000, "c": "100", "v": "10"},
                    {"t": (now_s - 3600) * 1000, "c": "100", "v": "10"},
                ]
        if "okx.com" in url:
            recorded_okx_headers.append((url, headers))
            if "public/instruments" in url:
                return {"data": [{"instId": "SOL-USDT-SWAP", "state": "live", "settleCcy": "USDT"}]}
            if "market/tickers" in url:
                return {"data": [{"instId": "SOL-USDT-SWAP", "last": "100", "bidPx": "99.98", "askPx": "100.02", "volCcy24h": "200000"}]}
            if "instId=ANY" in url:
                return {"data": [{"instId": "SOL-USDT-SWAP", "fundingRate": "0.0008", "fundingTime": str((now_s + HOUR) * 1000), "nextFundingTime": str((now_s + 9 * HOUR) * 1000)}]}
            if "public/open-interest?instType=SWAP" in url:
                if raise_okx_oi[0]:
                    raise RuntimeError("okx oi endpoint timeout")
                return {"data": [{"instId": "SOL-USDT-SWAP", "oiUsd": okx_oi[0], "oiCcy": "100"}]}
            if "funding-rate-history" in url:
                detail_calls["okx"] += 1
                return {"data": [{"fundingTime": str((now_s - HOUR) * 1000), "realizedRate": "0.0008"}]}
            if "market/candles" in url:
                return {"data": [[str((now_s - 7200) * 1000), "100", "100", "100", "100", "100", "0", "10000"], [str((now_s - 3600) * 1000), "100", "100", "100", "100", "100", "0", "10000"]]}
        return {}

    feed = PublicCarryFeed(venues=("HL", "OKX"), http_get=fake_http)

    # Cycle 1: uncached detail fetch populates r8_bps_h and fresh oi_usd
    snap1 = feed.poll_snapshot(now_s=now_s)
    assert detail_calls == {"hl": 1, "okx": 1}
    assert snap1["SOL"]["HL"].r8_bps_h is not None
    assert snap1["SOL"]["OKX"].r8_bps_h is not None
    assert snap1["SOL"]["HL"].oi_usd == pytest.approx(1000.0 * 100.0)
    assert snap1["SOL"]["OKX"].oi_usd == pytest.approx(2_500_000.0)

    # Cycle 2 (within 300s detail TTL): hits detail cache and preserves updated oi_usd from bulk poll
    hl_oi[0] = "1500"
    okx_oi[0] = "3750000"
    snap2 = feed.poll_snapshot(now_s=now_s + 60)
    assert detail_calls == {"hl": 1, "okx": 1}
    assert snap2["SOL"]["HL"].r8_bps_h is not None
    assert snap2["SOL"]["OKX"].r8_bps_h is not None
    assert snap2["SOL"]["HL"].oi_usd == pytest.approx(1500.0 * 100.0)
    assert snap2["SOL"]["OKX"].oi_usd == pytest.approx(3_750_000.0)

    # OKX OI failure is isolated: poll succeeds, no OKX venue error, oi_usd is None
    raise_okx_oi[0] = True
    snap3 = feed.poll_snapshot(now_s=now_s + 120)
    assert "OKX" not in feed.last_venue_errors
    assert "OKX" in snap3["SOL"]
    assert snap3["SOL"]["OKX"].oi_usd is None
    assert snap3["SOL"]["OKX"].vol24_usd == pytest.approx(200_000.0 * 100.0)

    # Testnet forwards x-simulated-trading header to open-interest too
    recorded_okx_headers.clear()
    raise_okx_oi[0] = False
    feed_test = PublicCarryFeed(venues=("OKX",), environment="testnet", http_get=fake_http)
    snap_test = feed_test.poll_snapshot(now_s=now_s)
    assert snap_test["SOL"]["OKX"].oi_usd == pytest.approx(3_750_000.0)
    oi_calls = [h for u, h in recorded_okx_headers if "public/open-interest?instType=SWAP" in u]
    assert oi_calls == [{"x-simulated-trading": "1"}]


def test_recorder_and_replay_decode_slow_snapshot_oi_compat(tmp_path: Path) -> None:
    t0 = 1_800_000_000
    rec_dir = tmp_path / "tape"
    rec = CarryRecorder(rec_dir)
    snap = {
        "SOL": {
            "HL": _make_leg("HL", "SOL", oi_usd=123_456.78),
            "OKX": _make_leg("OKX", "SOL", oi_usd=None),
        }
    }
    assert rec.record_slow_snapshot(
        ts_s=t0,
        snapshot=snap,
        candidates=[],
        active_count=0,
        subscribed_count=0,
    )
    rec.close()

    slow_file = next(rec_dir.glob("slow_snapshots_*.jsonl.gz"))
    with gzip.open(slow_file, "rt", encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh]
    assert len(rows) == 1
    legs_by_venue = {leg["v"]: leg for leg in rows[0]["legs"]}
    assert legs_by_venue["HL"]["oi"] == pytest.approx(123_456.78)
    assert legs_by_venue["OKX"]["oi"] is None

    # Round-trip decode from recorded row
    decoded_rt = _decode_slow_snapshot(rows[0], t0)
    assert decoded_rt["SOL"]["HL"].oi_usd == pytest.approx(123_456.78)
    assert decoded_rt["SOL"]["OKX"].oi_usd is None

    # Mixed new / legacy (missing "oi") / invalid "oi" rows
    legacy_and_edge_row = {
        "ts": t0,
        "legs": [
            {"s": "NEW", "v": "HL", "iid": "NEW-USD-PERP.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "oi": 0.0},
            {"s": "OLD", "v": "OKX", "iid": "OLD-USDT-SWAP.OKX", "mp": 10.0, "b": 9.9, "a": 10.1},
            {"s": "BOOL_T", "v": "HL", "iid": "B1.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "oi": True},
            {"s": "BOOL_F", "v": "HL", "iid": "B2.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "oi": False},
            {"s": "NEG", "v": "HL", "iid": "NEG.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "oi": -5.0},
            {"s": "BAD_STR", "v": "HL", "iid": "STR.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "oi": "bad"},
            {"s": "EMPTY", "v": "HL", "iid": "EMP.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "oi": ""},
            {"s": "NAN", "v": "HL", "iid": "NAN.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "oi": float("nan")},
            {"s": "INF", "v": "HL", "iid": "INF.HYPERLIQUID", "mp": 10.0, "b": 9.9, "a": 10.1, "oi": float("inf")},
        ],
    }
    decoded_edge = _decode_slow_snapshot(legacy_and_edge_row, t0)
    assert decoded_edge["NEW"]["HL"].oi_usd == 0.0
    assert decoded_edge["OLD"]["OKX"].oi_usd is None
    for bad_sym in ("BOOL_T", "BOOL_F", "NEG", "BAD_STR", "EMPTY", "NAN", "INF"):
        assert decoded_edge[bad_sym]["HL"].oi_usd is None
