"""Regression tests for dynamic funding interval switching (e.g. 4h->1h, 1h->4h) in PublicCarryFeed."""
from __future__ import annotations

from typing import Any

import pytest

from src.carry.funding_feed import HOUR, LegMarketInfo, PublicCarryFeed
from src.carry.signal import (
    estimate_first_settle_entry_tax_bps,
    estimate_min_hold_window_net_funding_bps,
)
from tests.test_carry_mvp import _make_leg


def test_bybit_4h_to_1h_live_ticker_switch_updates_cache_and_entry_estimates() -> None:
    t_1200 = 1_800_057_600
    t_p1 = t_1200 + 600
    t_p2 = t_1200 + 720
    hist_calls = [0]
    state: dict[str, Any] = {
        "iv_hour": "4",
        "fr": "-0.0080",
        "nxt": t_1200 + 4 * HOUR,
    }

    def fake_http(url: str, body: dict | None = None):
        if "hyperliquid" in url:
            rt = (body or {}).get("type")
            if rt == "metaAndAssetCtxs":
                if (body or {}).get("dex") == "xyz":
                    return [{"universe": []}, []]
                return [
                    {"universe": [{"name": "ME"}]},
                    [{"markPx": "1.0", "midPx": "1.0", "funding": "-0.0019", "dayNtlVlm": "5000000"}],
                ]
            if rt == "fundingHistory":
                hist_calls[0] += 1
                return [{"time": (t_1200 - k * HOUR) * 1000, "fundingRate": "-0.0019"} for k in range(0, 8)]
            if rt == "candleSnapshot":
                return [
                    {"t": (t_1200 - 2 * HOUR) * 1000, "c": "1.0", "v": "100"},
                    {"t": (t_1200 - HOUR) * 1000, "c": "1.0", "v": "100"},
                ]
        if "bybit" in url:
            if "instruments-info" in url:
                return {"result": {"list": [{"symbol": "MEUSDT", "fundingInterval": "240"}]}}
            if "market/tickers" in url:
                return {
                    "result": {
                        "list": [
                            {
                                "symbol": "MEUSDT",
                                "markPrice": "1.0",
                                "bid1Price": "0.999",
                                "ask1Price": "1.001",
                                "fundingRate": state["fr"],
                                "fundingIntervalHour": state["iv_hour"],
                                "nextFundingTime": str(state["nxt"] * 1000),
                                "turnover24h": "5000000",
                            }
                        ]
                    }
                }
            if "funding/history" in url:
                hist_calls[0] += 1
                return {
                    "result": {
                        "list": [
                            {"fundingRateTimestamp": str((t_1200 - k * 4 * HOUR) * 1000), "fundingRate": "-0.0080"}
                            for k in range(0, 4)
                        ]
                    }
                }
            if "market/kline" in url:
                return {
                    "result": {
                        "list": [
                            [str((t_1200 - 2 * HOUR) * 1000), "1.0", "1.0", "1.0", "1.0", "100", "10000"],
                            [str((t_1200 - HOUR) * 1000), "1.0", "1.0", "1.0", "1.0", "100", "10000"],
                        ]
                    }
                }
        raise AssertionError(f"unexpected url: {url}")

    feed = PublicCarryFeed(venues=("HL", "BYBIT"), http_get=fake_http)
    snap1 = feed.poll_snapshot(now_s=t_p1)
    byb1 = snap1["ME"]["BYBIT"]
    assert hist_calls[0] == 2
    assert byb1.interval_h == 4
    assert byb1.current_rate_bps_h == pytest.approx(-20.0)
    assert byb1.next_settle_ts == t_1200 + 4 * HOUR
    assert feed._byb_iv_cache["MEUSDT"] == 4

    # Live Bybit ticker switches 4h -> 1h within 300s detail cache TTL
    state["iv_hour"] = "1"
    state["fr"] = "-0.0020"
    state["nxt"] = t_1200 + HOUR
    snap2 = feed.poll_snapshot(now_s=t_p2)
    assert hist_calls[0] == 2  # served from detail cache
    byb2 = snap2["ME"]["BYBIT"]
    hl2 = snap2["ME"]["HL"]
    assert byb2.interval_h == 1
    assert byb2.current_rate_bps_h == pytest.approx(-20.0)
    assert byb2.predicted_rate_bps_h == pytest.approx(-20.0)
    assert byb2.next_settle_ts == t_1200 + HOUR
    assert feed._byb_iv_cache["MEUSDT"] == 1

    # Short BYBIT (-20.0 bps/h) vs Long HL (-19.0 bps/h): no 4x entry tax distortion
    assert estimate_first_settle_entry_tax_bps(hl2, byb2, t_p2) == 0.0
    win_net_bps, recv_after = estimate_min_hold_window_net_funding_bps(hl2, byb2, t_p2, min_hold_h=6)
    assert recv_after is False
    assert win_net_bps == pytest.approx(-6.0)

    # Long BYBIT (-20.0 bps/h) vs Short HL (-19.0 bps/h): receives +1.0 bps/h * 6h = +6.0 bps
    assert estimate_first_settle_entry_tax_bps(byb2, hl2, t_p2) == 0.0
    win_net_pos, _ = estimate_min_hold_window_net_funding_bps(byb2, hl2, t_p2, min_hold_h=6)
    assert win_net_pos == pytest.approx(6.0)


def test_lagged_or_omitted_interval_reconciled_by_observed_ns_step_across_venues() -> None:
    """When live interval field lags at 4h or omits, 13:00->14:00 ns rollover reconciles iv=1 across CEX venues."""
    t_1200 = 1_800_057_600
    t_1300 = t_1200 + HOUR
    t_1400 = t_1200 + 2 * HOUR

    # 1) BYBIT: lagged fundingIntervalHour="4" (and later omitted) across 13:00 -> 14:00 rollover
    byb_state: dict[str, Any] = {"nxt": t_1300, "include_iv": True, "iv": "4", "fr": "-0.0020"}

    def byb_http(url: str, body: dict | None = None):
        if "instruments-info" in url:
            return {"result": {"list": [{"symbol": "MEUSDT", "fundingInterval": "240"}]}}
        if "market/tickers" in url:
            row: dict[str, Any] = {
                "symbol": "MEUSDT",
                "markPrice": "1.0",
                "bid1Price": "0.999",
                "ask1Price": "1.001",
                "fundingRate": byb_state["fr"],
                "nextFundingTime": str(byb_state["nxt"] * 1000),
                "turnover24h": "5000000",
            }
            if byb_state["include_iv"]:
                row["fundingIntervalHour"] = byb_state["iv"]
            return {"result": {"list": [row]}}
        raise AssertionError(url)

    feed_byb = PublicCarryFeed(venues=("BYBIT",), http_get=byb_http)
    s1 = feed_byb.poll_snapshot(now_s=t_1300 - 60, include_details=False)
    assert s1["ME"]["BYBIT"].interval_h == 4
    assert s1["ME"]["BYBIT"].current_rate_bps_h == pytest.approx(-5.0)

    byb_state["nxt"] = t_1400  # 1h rollover while fundingIntervalHour still lags as "4"
    s2 = feed_byb.poll_snapshot(now_s=t_1300 + 60, include_details=False)
    assert s2["ME"]["BYBIT"].interval_h == 1
    assert s2["ME"]["BYBIT"].current_rate_bps_h == pytest.approx(-20.0)
    assert s2["ME"]["BYBIT"].predicted_rate_bps_h == pytest.approx(-20.0)
    assert feed_byb._byb_iv_cache["MEUSDT"] == 1

    # Next poll within same 14:00 cycle keeps 1h even if stale "4" repeats or field omits
    byb_state["include_iv"] = False
    s3 = feed_byb.poll_snapshot(now_s=t_1300 + 180, include_details=False)
    assert s3["ME"]["BYBIT"].interval_h == 1
    assert s3["ME"]["BYBIT"].current_rate_bps_h == pytest.approx(-20.0)
    byb_state["include_iv"] = True
    byb_state["iv"] = "4"
    s4 = feed_byb.poll_snapshot(now_s=t_1300 + 240, include_details=False)
    assert s4["ME"]["BYBIT"].interval_h == 1
    assert s4["ME"]["BYBIT"].current_rate_bps_h == pytest.approx(-20.0)

    # 2) BINANCE: fundingInfo lags at 4h across 13:00 -> 14:00 rollover
    bn_nxt = [t_1300]

    def bn_http(url: str, body: dict | None = None):
        if "/fapi/v1/exchangeInfo" in url:
            return {
                "symbols": [
                    {
                        "symbol": "MEUSDT",
                        "pair": "MEUSDT",
                        "contractType": "PERPETUAL",
                        "status": "TRADING",
                        "quoteAsset": "USDT",
                        "baseAsset": "ME",
                        "pricePrecision": 4,
                        "quantityPrecision": 1,
                        "filters": [
                            {"filterType": "PRICE_FILTER", "tickSize": "0.0001"},
                            {"filterType": "LOT_SIZE", "stepSize": "0.1", "minQty": "0.1"},
                            {"filterType": "MIN_NOTIONAL", "notional": "5"},
                        ],
                    }
                ]
            }
        if "/fapi/v1/ticker/24hr" in url:
            return [{"symbol": "MEUSDT", "lastPrice": "1.0", "quoteVolume": "5000000"}]
        if "/fapi/v1/ticker/bookTicker" in url:
            return [{"symbol": "MEUSDT", "bidPrice": "0.999", "askPrice": "1.001"}]
        if "/fapi/v1/premiumIndex" in url:
            return [
                {
                    "symbol": "MEUSDT",
                    "markPrice": "1.0",
                    "lastFundingRate": "-0.0020",
                    "nextFundingTime": str(bn_nxt[0] * 1000),
                }
            ]
        if "/fapi/v1/fundingInfo" in url:
            return [{"symbol": "MEUSDT", "fundingIntervalHours": 4}]
        raise AssertionError(url)

    feed_bn = PublicCarryFeed(venues=("BINANCE",), http_get=bn_http, max_binance_oi_refreshes_per_cycle=0)
    b1 = feed_bn.poll_snapshot(now_s=t_1300 - 60, include_details=False)
    assert b1["ME"]["BINANCE"].interval_h == 4
    bn_nxt[0] = t_1400
    b2 = feed_bn.poll_snapshot(now_s=t_1300 + 60, include_details=False)
    assert b2["ME"]["BINANCE"].interval_h == 1
    assert b2["ME"]["BINANCE"].current_rate_bps_h == pytest.approx(-20.0)
    assert feed_bn._binance_funding_info_cache["MEUSDT"] == 1

    # 3) OKX: nextFundingTime omitted (default 8h) while fundingTime rolls 13:00 -> 14:00
    okx_ft = [t_1300]

    def okx_http(url: str, body: dict | None = None, headers=None):
        if "public/instruments" in url:
            return {"data": [{"instId": "ME-USDT-SWAP", "state": "live", "settleCcy": "USDT"}]}
        if "market/tickers" in url:
            return {"data": [{"instId": "ME-USDT-SWAP", "last": "1.0", "bidPx": "0.999", "askPx": "1.001", "volCcy24h": "5000000"}]}
        if "instId=ANY" in url:
            return {
                "data": [
                    {
                        "instId": "ME-USDT-SWAP",
                        "fundingRate": "-0.0020",
                        "nextFundingRate": "-0.0020",
                        "fundingTime": str(okx_ft[0] * 1000),
                    }
                ]
            }
        return {"data": []}

    feed_okx = PublicCarryFeed(venues=("OKX",), http_get=okx_http)
    o1 = feed_okx.poll_snapshot(now_s=t_1300 - 60, include_details=False)
    assert o1["ME"]["OKX"].interval_h == 8
    okx_ft[0] = t_1400
    o2 = feed_okx.poll_snapshot(now_s=t_1300 + 60, include_details=False)
    assert o2["ME"]["OKX"].interval_h == 1
    assert o2["ME"]["OKX"].current_rate_bps_h == pytest.approx(-20.0)
    assert o2["ME"]["OKX"].predicted_rate_bps_h == pytest.approx(-20.0)

    # 4) BITGET: current-fund-rate omits fundingRateInterval (falls back to 4h contract meta) while nextUpdate rolls 13:00 -> 14:00
    bg_nxt = [t_1300]

    def bg_http(url: str, body: dict | None = None, headers=None):
        if "mix/market/contracts" in url:
            return {
                "code": "00000",
                "data": [
                    {
                        "symbol": "MEUSDT",
                        "symbolType": "perpetual",
                        "symbolStatus": "normal",
                        "sizeMultiplier": "0.1",
                        "minTradeNum": "1",
                        "minTradeUSDT": "5",
                        "pricePlace": "4",
                        "priceEndStep": "1",
                        "isRwa": "NO",
                        "fundInterval": "4",
                    }
                ],
            }
        if "mix/market/tickers" in url:
            return {
                "code": "00000",
                "data": [{"symbol": "MEUSDT", "markPrice": "1.0", "bidPr": "0.999", "askPr": "1.001", "usdtVolume": "5000000"}],
            }
        if "mix/market/current-fund-rate" in url:
            return {
                "code": "00000",
                "data": [{"symbol": "MEUSDT", "fundingRate": "-0.0020", "nextUpdate": str(bg_nxt[0] * 1000)}],
            }
        raise AssertionError(url)

    feed_bg = PublicCarryFeed(venues=("BITGET",), http_get=bg_http)
    g1 = feed_bg.poll_snapshot(now_s=t_1300 - 60, include_details=False)
    assert g1["ME"]["BITGET"].interval_h == 4
    bg_nxt[0] = t_1400
    g2 = feed_bg.poll_snapshot(now_s=t_1300 + 60, include_details=False)
    assert g2["ME"]["BITGET"].interval_h == 1
    assert g2["ME"]["BITGET"].current_rate_bps_h == pytest.approx(-20.0)


def test_bybit_mid_cycle_backward_ns_jump_infers_shorter_interval() -> None:
    """Mid-cycle backward jump 16:00 -> 13:00 at 12:05 with stale iv=4 immediately infers iv=1 and 4x rescales."""
    t_1200 = 1_800_057_600  # 12:00 UTC (12 % 4 == 0, 13 % 4 != 0)
    nxt = [t_1200 + 4 * HOUR]

    def fake_http(url: str, body: dict | None = None):
        if "instruments-info" in url:
            return {"result": {"list": [{"symbol": "MEUSDT", "fundingInterval": "240"}]}}
        if "market/tickers" in url:
            return {
                "result": {
                    "list": [
                        {
                            "symbol": "MEUSDT",
                            "markPrice": "1.0",
                            "bid1Price": "0.999",
                            "ask1Price": "1.001",
                            "fundingRate": "-0.0020",
                            "fundingIntervalHour": "4",
                            "nextFundingTime": str(nxt[0] * 1000),
                            "turnover24h": "5000000",
                        }
                    ]
                }
            }
        raise AssertionError(url)

    feed = PublicCarryFeed(venues=("BYBIT",), http_get=fake_http)
    s1 = feed.poll_snapshot(now_s=t_1200 + 240, include_details=False)
    assert s1["ME"]["BYBIT"].interval_h == 4
    assert s1["ME"]["BYBIT"].current_rate_bps_h == pytest.approx(-5.0)

    nxt[0] = t_1200 + HOUR  # 13:00
    s2 = feed.poll_snapshot(now_s=t_1200 + 300, include_details=False)
    assert s2["ME"]["BYBIT"].interval_h == 1
    assert s2["ME"]["BYBIT"].current_rate_bps_h == pytest.approx(-20.0)
    assert s2["ME"]["BYBIT"].predicted_rate_bps_h == pytest.approx(-20.0)


def test_dynamic_lengthening_1h_to_4h_omitted_vs_explicit_interval() -> None:
    t_1200 = 1_800_057_600
    t_1400 = t_1200 + 2 * HOUR
    t_1600 = t_1200 + 4 * HOUR
    t_2000 = t_1200 + 8 * HOUR

    # A) Omitted live interval with stale 1h cache across 16:00 -> 20:00 rollover overrides to 4h and divides by 4
    state_a: dict[str, Any] = {"include_iv": True, "iv": "1", "nxt": t_1600}

    def http_a(url: str, body: dict | None = None):
        if "instruments-info" in url:
            return {"result": {"list": [{"symbol": "FOOUSDT", "fundingInterval": "60"}]}}
        if "market/tickers" in url:
            row: dict[str, Any] = {
                "symbol": "FOOUSDT",
                "markPrice": "1.0",
                "bid1Price": "0.999",
                "ask1Price": "1.001",
                "fundingRate": "-0.0020",
                "nextFundingTime": str(state_a["nxt"] * 1000),
                "turnover24h": "5000000",
            }
            if state_a["include_iv"]:
                row["fundingIntervalHour"] = state_a["iv"]
            return {"result": {"list": [row]}}
        raise AssertionError(url)

    feed_a = PublicCarryFeed(venues=("BYBIT",), http_get=http_a)
    a1 = feed_a.poll_snapshot(now_s=t_1600 - 60, include_details=False)
    assert a1["FOO"]["BYBIT"].interval_h == 1
    assert a1["FOO"]["BYBIT"].current_rate_bps_h == pytest.approx(-20.0)

    state_a["include_iv"] = False
    state_a["nxt"] = t_2000
    a2 = feed_a.poll_snapshot(now_s=t_1600 + 60, include_details=False)
    assert a2["FOO"]["BYBIT"].interval_h == 4
    assert a2["FOO"]["BYBIT"].current_rate_bps_h == pytest.approx(-5.0)
    assert feed_a._byb_iv_cache["FOOUSDT"] == 4

    # B) Explicit live fundingIntervalHour="4" on non-4h boundary 14:00 -> 16:00 (dt=2h) preserves 4h
    state_b: dict[str, Any] = {"iv": "1", "nxt": t_1400}

    def http_b(url: str, body: dict | None = None):
        if "instruments-info" in url:
            return {"result": {"list": [{"symbol": "FOOUSDT", "fundingInterval": "60"}]}}
        if "market/tickers" in url:
            return {
                "result": {
                    "list": [
                        {
                            "symbol": "FOOUSDT",
                            "markPrice": "1.0",
                            "bid1Price": "0.999",
                            "ask1Price": "1.001",
                            "fundingRate": "-0.0020",
                            "fundingIntervalHour": state_b["iv"],
                            "nextFundingTime": str(state_b["nxt"] * 1000),
                            "turnover24h": "5000000",
                        }
                    ]
                }
            }
        raise AssertionError(url)

    feed_b = PublicCarryFeed(venues=("BYBIT",), http_get=http_b)
    b1 = feed_b.poll_snapshot(now_s=t_1400 - 60, include_details=False)
    assert b1["FOO"]["BYBIT"].interval_h == 1

    state_b["iv"] = "4"
    state_b["nxt"] = t_1600
    b2 = feed_b.poll_snapshot(now_s=t_1400 + 60, include_details=False)
    assert b2["FOO"]["BYBIT"].interval_h == 4
    assert b2["FOO"]["BYBIT"].current_rate_bps_h == pytest.approx(-5.0)


def test_okx_cached_detail_clears_stale_rate_when_interval_changes_without_rate() -> None:
    t_now = 1_800_057_600 + 60
    feed = PublicCarryFeed(venues=("OKX",))
    feed._detail_cache[("OKX", "ME")] = {
        "fetched_ts": t_now - 30,
        "r8": -30.0,
        "r24": -20.0,
        "current_rate_bps_h": -50.0,
        "iv": 4,
        "next_settle_ts": t_now + 3 * HOUR,
        "prev_1h_price": 1.0,
        "vol1h_usd": 50_000.0,
        "settle_events": (),
    }
    leg = _make_leg(
        "OKX",
        "ME",
        interval_h=4,
        next_settle_ts=0,
        r8=None,
        r24=None,
        cur_rate=None,
    )
    leg = LegMarketInfo(**{**leg.__dict__, "raw_symbol": "ME-USDT-SWAP", "fetched_ts": t_now})
    enriched = feed._fetch_leg_detail(
        leg,
        t_now,
        okx_bulk_funding={"ME-USDT-SWAP": (None, None, 1, t_now + HOUR)},
    )
    assert enriched.interval_h == 1
    assert enriched.current_rate_bps_h is None
    assert enriched.next_settle_ts == t_now + HOUR
