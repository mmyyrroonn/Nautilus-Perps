"""Unit, native adapter config/strategy, paper execution, and safety boundary tests for Binance USDT-M (#183, #219)."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import gzip
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any, Callable
import urllib.error
import urllib.parse

from nautilus_trader.adapters.binance import (
    BinanceDataClientConfig,
    BinanceDataClientFactory,
    BinanceEnvironment,
    BinanceExecutionClientConfig,
    BinanceExecutionClientFactory,
    BinanceProductType,
)
from nautilus_trader.model import (
    AccountId,
    CryptoPerpetual,
    Currency,
    InstrumentId,
    Money,
    OmsType,
    Price,
    Quantity,
    QuoteTick,
    Symbol,
)
import pytest

from src.carry.account_reader import (
    CarryStartupAccountReader,
    StartupSnapshotError,
    VenueAccountSnapshot,
    VenueEquitySnapshot,
    VenueFundingBill,
    binance_credential_keys,
    binance_rest_base_url,
    binance_rest_headers,
    binance_signed_query,
)
from src.carry.binance_public import (
    BINANCE_REST_BASE,
    BINANCE_TESTNET_REST_BASE,
    binance_instrument_id,
    binance_raw_symbol,
    parse_binance_exchange_info,
)
from src.carry.bitget_gateway import RoutingVenueGateway
from src.carry.cli import main as carry_cli_main
from src.carry.config import (
    CEX_VENUES,
    SUPPORTED_VENUES,
    CarryPolicy,
    load_carry_plan,
)
from src.carry.executor import PaperVenueGateway
from src.carry.funding_feed import (
    HOUR,
    LegMarketInfo,
    PublicCarryFeed,
    SlowPollError,
    parse_binance_snapshots,
)
from src.carry.ledger import CarryLedger
from src.carry.recorder import CarryRecorder
from src.carry.runtime import (
    _NautilusStrategyGateway,
    _create_carry_strategy,
    _live_exec_engine_config,
    build_data_clients,
    build_execution_clients,
)
from src.carry.signal import (
    InstrumentSpec,
    _cex_entry_blackout_hit,
    align_leg_quantities,
    evaluate_entry_candidates,
)
from tests.test_carry_mvp import _make_leg

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[1]


def _wait_until(pred: Callable[[], bool], *, timeout: float = 3.0, interval: float = 0.01) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s")


def test_binance_config_and_baseline_fingerprint_preservation(tmp_path: Path) -> None:
    assert "BINANCE" in SUPPORTED_VENUES
    assert "BINANCE" in CEX_VENUES

    paper_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    live_plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    bg_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-bitget.toml")

    for p in (paper_plan, bg_plan):
        assert "BINANCE" not in dict(p.policy.maker_fee_bps_by_venue)
        assert "BINANCE" not in dict(p.policy.taker_fee_bps_by_venue)
    assert "BINANCE" in live_plan.venues
    assert dict(live_plan.policy.maker_fee_bps_by_venue)["BINANCE"] == D("2.0")
    assert dict(live_plan.policy.taker_fee_bps_by_venue)["BINANCE"] == D("5.0")

    if os.name != "nt":
        assert (
            replace(paper_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper.sqlite3")).fingerprint()
            == "8a000727ac1d0ca2f466ac61c3237c20837bfe2557490b02cffa9542427b7481"
        )
        assert (
            replace(live_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/live.sqlite3")).fingerprint()
            == "293a9533d390c6bd481e913e433ad0aad2fb6be44f8731b4fc611619551ed522"
        )
        assert (
            replace(bg_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper-bitget.sqlite3")).fingerprint()
            == "f704411754bd2e38351f0611b30b37add00aadb1d84280ad3359072ccabc8a84"
        )

    bn_cfg = tmp_path / "carry-paper-binance.toml"
    bn_cfg.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'mode = "paper"',
                'environment = "mainnet"',
                f'state_path = "{(tmp_path / "paper.sqlite3").as_posix()}"',
                'venues = ["HL", "OKX", "BINANCE"]',
                "[policy]",
                'route_scope = "ALL"',
            ]
        ),
        encoding="utf-8",
    )
    bn_plan = load_carry_plan(bn_cfg)
    assert bn_plan.venues == ("HL", "OKX", "BINANCE")
    assert dict(bn_plan.policy.maker_fee_bps_by_venue)["BINANCE"] == D("2.0")
    assert dict(bn_plan.policy.taker_fee_bps_by_venue)["BINANCE"] == D("5.0")

    # Override Binance fees cleanly via TOML
    bn_override_cfg = tmp_path / "carry-paper-binance-override.toml"
    bn_override_cfg.write_text(
        bn_cfg.read_text(encoding="utf-8")
        + '\n[policy.maker_fee_bps_by_venue]\nBINANCE = "1.8"\n[policy.taker_fee_bps_by_venue]\nBINANCE = "4.5"\n',
        encoding="utf-8",
    )
    bn_ov = load_carry_plan(bn_override_cfg)
    assert dict(bn_ov.policy.maker_fee_bps_by_venue)["BINANCE"] == D("1.8")
    assert dict(bn_ov.policy.taker_fee_bps_by_venue)["BINANCE"] == D("4.5")

    # Default CarryPolicy() resolves BINANCE fees via _EXTRA_DEFAULT_* without altering default tuples
    default_pol = CarryPolicy()
    assert default_pol.fee_pair_rt_bps("HL", "BINANCE") == D("2") * (D("1.5") + D("5.0")) + D("8")
    assert default_pol.fee_pair_rt_bps("BINANCE", "OKX") == D("2") * (D("2.0") + D("5.0")) + D("4")


def test_binance_exchange_info_filtering_and_spec_parsing() -> None:
    assert binance_instrument_id("btcusdt") == "BTCUSDT-PERP.BINANCE"
    assert binance_raw_symbol("BTCUSDT-PERP.BINANCE") == "BTCUSDT"
    with pytest.raises(ValueError):
        binance_raw_symbol("BTC-USDT-SWAP.OKX")
    with pytest.raises(ValueError):
        binance_instrument_id("BAD/SYM")

    payload = {
        "symbols": [
            {
                "symbol": "BTCUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "baseAsset": "BTC",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                    {"filterType": "MIN_NOTIONAL", "notional": "50"},
                ],
            },
            {
                "symbol": "1000PEPEUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "baseAsset": "1000PEPE",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.0000001"},
                    {"filterType": "LOT_SIZE", "stepSize": "1", "minQty": "1"},
                    {"filterType": "MIN_NOTIONAL", "minNotional": "5"},
                ],
            },
            {
                "symbol": "PAXGUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "baseAsset": "PAXG",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                ],
            },
            # Excluded contract types / statuses / quotes / margins / invalid filters
            {
                "symbol": "BTCUSDT_260626",
                "contractType": "CURRENT_QUARTER",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                ],
            },
            {
                "symbol": "TSLAUSDT",
                "contractType": "TRADIFI_PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.01", "minQty": "0.01"},
                ],
            },
            {
                "symbol": "OLDUSDT",
                "contractType": "PERPETUAL",
                "status": "SETTLING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.1", "minQty": "0.1"},
                ],
            },
            {
                "symbol": "BTCUSDC",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDC",
                "marginAsset": "USDC",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                ],
            },
            {
                "symbol": "BADUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.1", "minQty": "0.1"},
                ],
            },
            {
                "symbol": "BADNOTIONALUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.1", "minQty": "0.1"},
                    {"filterType": "MIN_NOTIONAL", "notional": "-5"},
                ],
            },
        ]
    }
    parsed = parse_binance_exchange_info(payload)
    assert set(parsed.keys()) == {"BTCUSDT", "1000PEPEUSDT", "PAXGUSDT"}

    btc_spec, btc_meta = parsed["BTCUSDT"]
    assert btc_spec.instrument_id == "BTCUSDT-PERP.BINANCE"
    assert btc_spec.venue == "BINANCE"
    assert btc_spec.price_increment == D("0.10")
    assert btc_spec.size_increment == D("0.001")
    assert btc_spec.min_quantity == D("0.001")
    assert btc_spec.min_notional_usd == D("50")
    assert btc_spec.contract_multiplier == D("1")
    assert btc_spec.close_only is False
    assert btc_meta["symbol"] == "BTC"

    pepe_spec, _ = parsed["1000PEPEUSDT"]
    assert pepe_spec.price_increment == D("0.0000001")
    assert pepe_spec.size_increment == D("1")
    assert pepe_spec.min_notional_usd == D("5")

    paxg_spec, _ = parsed["PAXGUSDT"]
    assert paxg_spec.min_notional_usd == D("0")


def test_binance_dynamic_intervals_trailing_rates_history_fallback_and_expired_metadata() -> None:
    now_s = 1_800_000_000
    exchange_info = {
        "symbols": [
            {
                "symbol": "BLURUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.0001"},
                    {"filterType": "LOT_SIZE", "stepSize": "1", "minQty": "1"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"},
                ],
            },
            {
                "symbol": "GTCUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.001"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.1", "minQty": "0.1"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"},
                ],
            },
            {
                "symbol": "SOLUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.01", "minQty": "0.01"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"},
                ],
            },
            {
                "symbol": "PAXGUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"},
                ],
            },
        ]
    }
    ticker24 = [
        {"symbol": "BLURUSDT", "lastPrice": "0.25", "quoteVolume": "8000000"},
        {"symbol": "GTCUSDT", "lastPrice": "1.20", "quoteVolume": "9000000"},
        {"symbol": "SOLUSDT", "lastPrice": "150.0", "quoteVolume": "120000000"},
        {"symbol": "PAXGUSDT", "lastPrice": "2600.0", "quoteVolume": "25000000"},
    ]
    book_ticker = [
        {"symbol": "BLURUSDT", "bidPrice": "0.2499", "askPrice": "0.2501"},
        {"symbol": "GTCUSDT", "bidPrice": "1.199", "askPrice": "1.201"},
        {"symbol": "SOLUSDT", "bidPrice": "149.99", "askPrice": "150.01"},
        {"symbol": "PAXGUSDT", "bidPrice": "2599.5", "askPrice": "2600.5"},
    ]
    premium_index = [
        {"symbol": "BLURUSDT", "markPrice": "0.25", "lastFundingRate": "0.0001", "nextFundingTime": str((now_s + 1800) * 1000)},
        {"symbol": "GTCUSDT", "markPrice": "1.20", "lastFundingRate": "0.0004", "nextFundingTime": str((now_s + 3600) * 1000)},
        {"symbol": "SOLUSDT", "markPrice": "150.0", "lastFundingRate": "0.0008", "nextFundingTime": str((now_s + 7200) * 1000)},
        {"symbol": "PAXGUSDT", "markPrice": "2600.0", "lastFundingRate": "0.0004", "nextFundingTime": str((now_s + 3600) * 1000)},
    ]
    funding_info = [
        {"symbol": "BLURUSDT", "fundingIntervalHours": 1},
        {"symbol": "GTCUSDT", "fundingIntervalHours": 4},
        {"symbol": "SOLUSDT", "fundingIntervalHours": 8},
        {"symbol": "PAXGUSDT", "fundingIntervalHours": 4},
    ]

    legs = parse_binance_snapshots(
        exchange_info, ticker24, book_ticker, premium_index, funding_info, now_s=now_s
    )
    assert set(legs.keys()) == {"BLUR", "GTC", "SOL", "PAXG"}
    assert legs["BLUR"].interval_h == 1 and legs["BLUR"].current_rate_bps_h == pytest.approx(1.0)
    assert legs["GTC"].interval_h == 4 and legs["GTC"].current_rate_bps_h == pytest.approx(1.0)
    assert legs["SOL"].interval_h == 8 and legs["SOL"].current_rate_bps_h == pytest.approx(1.0)
    assert legs["PAXG"].asset_class == "RWA" and legs["PAXG"].interval_h == 4

    # History fallback when fundingInfo fails/omits symbol AND explicit interval preservation when fundingInfo is present
    fi_down = [True]
    explicit_gtc_4h = [False]
    ei_fail = [False]

    def fake_http(url: str, body: dict | None = None):
        if "hyperliquid.xyz" in url:
            if (body or {}).get("dex") == "xyz":
                return [{"universe": []}, []]
            rt = (body or {}).get("type")
            if rt == "perpsAtOpenInterestCap":
                return []
            if rt == "metaAndAssetCtxs":
                return [
                    {"universe": [{"name": "GTC"}]},
                    [{"markPx": "1.20", "midPx": "1.20", "funding": "0.00001", "dayNtlVlm": "5000000"}],
                ]
            if rt == "fundingHistory":
                return [{"time": (now_s - HOUR) * 1000, "fundingRate": "0.00001"}]
            return [{"t": (now_s - 2 * HOUR) * 1000, "c": "1.20", "v": "100"}, {"t": (now_s - HOUR) * 1000, "c": "1.20", "v": "100"}]
        if "fapi.binance.com" in url:
            if "/fapi/v1/exchangeInfo" in url:
                if ei_fail[0]:
                    raise RuntimeError("exchangeInfo down")
                return exchange_info
            if "/fapi/v1/ticker/24hr" in url:
                return ticker24
            if "/fapi/v1/ticker/bookTicker" in url:
                return book_ticker
            if "/fapi/v1/premiumIndex" in url:
                return premium_index
            if "/fapi/v1/fundingInfo" in url:
                if fi_down[0]:
                    raise RuntimeError("fundingInfo transient error")
                return [{"symbol": "GTCUSDT", "fundingIntervalHours": 4}] if explicit_gtc_4h[0] else []
            if "/fapi/v1/fundingRate" in url:
                # GTC settled every 4h (2 settlements in last 8h, 6 in 24h); 10 bps per 4h = 2.5 bps/h
                return [
                    {"symbol": "GTCUSDT", "fundingTime": (now_s - 4 * HOUR) * 1000 + 2, "fundingRate": "0.0010"},
                    {"symbol": "GTCUSDT", "fundingTime": (now_s - 8 * HOUR) * 1000 + 1, "fundingRate": "0.0010"},
                ]
            if "/fapi/v1/klines" in url:
                return [
                    [(now_s - 2 * HOUR) * 1000, "1.18", "1.21", "1.17", "1.19", "10000", (now_s - HOUR) * 1000 - 1, "11900"],
                    [(now_s - HOUR) * 1000, "1.19", "1.22", "1.18", "1.20", "20000", now_s * 1000 - 1, "24000"],
                ]
            if "/fapi/v1/openInterest" in url:
                return {"symbol": "GTCUSDT", "openInterest": "500000", "time": now_s * 1000}
        raise AssertionError(f"unexpected url {url}")

    feed = PublicCarryFeed(venues=("HL", "BINANCE"), http_get=fake_http, monotonic=lambda: 100.0)
    snap1 = feed.poll_snapshot(now_s=now_s)
    gtc1 = snap1["GTC"]["BINANCE"]
    # Omitted from fundingInfo -> inferred 4h from history and rescaled 0.0004*1e4/4 = 1.0 bps/h
    assert gtc1.interval_h == 4
    assert gtc1.current_rate_bps_h == pytest.approx(1.0)
    assert gtc1.r8_bps_h == pytest.approx(10.0 / 8.0)
    assert gtc1.r24_bps_h == pytest.approx(20.0 / 24.0)
    assert gtc1.prev_1h_price == pytest.approx(1.19)
    assert gtc1.vol1h_usd == pytest.approx(24000.0)
    assert gtc1.oi_usd == pytest.approx(500_000.0 * 1.20)
    assert len(feed.recent_settlements("BINANCE", "GTC")) == 2

    # Cached detail within 300s still rescales 8h->4h properly when fundingInfo unavailable
    snap2 = feed.poll_snapshot(now_s=now_s + 60)
    assert snap2["GTC"]["BINANCE"].interval_h == 4
    assert snap2["GTC"]["BINANCE"].current_rate_bps_h == pytest.approx(1.0)

    # Expired exchangeInfo refresh failure pauses entries (close_only=True) and restricts to priority symbols
    fi_down[0] = False
    explicit_gtc_4h[0] = True
    ei_fail[0] = True
    snap_exp = feed.poll_snapshot(now_s=now_s + 3700, priority_symbols={"GTC"})
    assert "BINANCE" in feed.last_venue_errors
    assert "GTC" in snap_exp and "BINANCE" in snap_exp["GTC"]
    assert "SOL" not in snap_exp or "BINANCE" not in snap_exp.get("SOL", {})
    specs_paused = feed.binance_instrument_specs()
    assert specs_paused["GTCUSDT-PERP.BINANCE"].close_only is True

    # Partial venue error isolation when Binance fails completely on first poll while HL succeeds
    def failing_bn_http(url: str, body: dict | None = None):
        if "fapi.binance.com" in url:
            raise RuntimeError("binance down")
        return fake_http(url, body)

    err_feed = PublicCarryFeed(venues=("HL", "BINANCE"), http_get=failing_bn_http)
    err_snap = err_feed.poll_snapshot(now_s=now_s, include_details=False)
    assert "GTC" in err_snap and "HL" in err_snap["GTC"]
    assert "BINANCE" in err_feed.last_venue_errors

    with pytest.raises(SlowPollError):
        PublicCarryFeed(venues=("BINANCE",), http_get=failing_bn_http).poll_snapshot(now_s=now_s)


def test_binance_oi_collection_caching_rate_limit_and_error_isolation() -> None:
    now_s = 1_800_000_000
    ex_info = {
        "symbols": [
            {
                "symbol": sym,
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                ],
            }
            for sym in ("BTCUSDT", "ETHUSDT", "ZEROUSDT", "FAILUSDT", "BADUSDT")
        ]
    }
    mark_btc = ["60000.0"]
    t24 = [
        {"symbol": "BTCUSDT", "lastPrice": "60000", "quoteVolume": "90000000"},
        {"symbol": "ETHUSDT", "lastPrice": "3000", "quoteVolume": "80000000"},
        {"symbol": "ZEROUSDT", "lastPrice": "10", "quoteVolume": "70000000"},
        {"symbol": "FAILUSDT", "lastPrice": "20", "quoteVolume": "60000000"},
        {"symbol": "BADUSDT", "lastPrice": "5", "quoteVolume": "50000000"},
    ]
    bt = [
        {"symbol": s["symbol"], "bidPrice": s["lastPrice"], "askPrice": s["lastPrice"]}
        for s in t24
    ]
    oi_calls: list[str] = []
    rate_limit_on_eth = [False]

    def fake_http(url: str, body: dict | None = None):
        if "/fapi/v1/exchangeInfo" in url:
            return ex_info
        if "/fapi/v1/ticker/24hr" in url:
            return t24
        if "/fapi/v1/ticker/bookTicker" in url:
            return bt
        if "/fapi/v1/premiumIndex" in url:
            return [
                {"symbol": "BTCUSDT", "markPrice": mark_btc[0], "lastFundingRate": "0.0001", "nextFundingTime": str((now_s + 3600) * 1000)},
                {"symbol": "ETHUSDT", "markPrice": "3000", "lastFundingRate": "0.0001", "nextFundingTime": str((now_s + 3600) * 1000)},
                {"symbol": "ZEROUSDT", "markPrice": "10", "lastFundingRate": "0.0001", "nextFundingTime": str((now_s + 3600) * 1000)},
                {"symbol": "FAILUSDT", "markPrice": "20", "lastFundingRate": "0.0001", "nextFundingTime": str((now_s + 3600) * 1000)},
                {"symbol": "BADUSDT", "markPrice": "5", "lastFundingRate": "0.0001", "nextFundingTime": str((now_s + 3600) * 1000)},
            ]
        if "/fapi/v1/fundingInfo" in url:
            return []
        if "/fapi/v1/openInterest" in url:
            sym = url.split("symbol=")[-1]
            oi_calls.append(sym)
            if sym == "BTCUSDT":
                return {"symbol": "BTCUSDT", "openInterest": "100.5"}
            if sym == "ETHUSDT":
                if rate_limit_on_eth[0]:
                    raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b""))
                return {"symbol": "ETHUSDT", "openInterest": "200.0"}
            if sym == "ZEROUSDT":
                return {"symbol": "ZEROUSDT", "openInterest": "0"}
            if sym == "FAILUSDT":
                raise RuntimeError("transient single symbol error")
            if sym == "BADUSDT":
                return {"symbol": "BADUSDT", "openInterest": "-10"}
        raise AssertionError(f"unexpected url {url}")

    # Direct parse_binance_snapshots check
    direct = parse_binance_snapshots(
        ex_info,
        t24,
        bt,
        [{"symbol": "BTCUSDT", "markPrice": "60000"}, {"symbol": "BADUSDT", "markPrice": "5"}],
        oi_by_raw={"BTCUSDT": {"openInterest": "100"}, "BADUSDT": {"openInterest": "NaN"}},
        now_s=now_s,
    )
    assert direct["BTC"].oi_usd == pytest.approx(6_000_000.0)
    assert direct["BAD"].oi_usd is None

    # PublicCarryFeed OI fetch, error isolation, and TTL cache with fresh markPrice
    feed = PublicCarryFeed(
        venues=("BINANCE",),
        http_get=fake_http,
        detail_max_workers=1,
        binance_oi_ttl_secs=300,
    )
    snap1 = feed.poll_snapshot(now_s=now_s, include_details=False)
    assert feed.last_venue_errors == {}
    assert snap1["BTC"]["BINANCE"].oi_usd == pytest.approx(100.5 * 60000.0)
    assert snap1["ETH"]["BINANCE"].oi_usd == pytest.approx(200.0 * 3000.0)
    assert snap1["ZERO"]["BINANCE"].oi_usd == 0.0
    assert snap1["FAIL"]["BINANCE"].oi_usd is None
    assert snap1["BAD"]["BINANCE"].oi_usd is None

    # Cache hit on BTC/ETH/ZERO recomputes oi_usd with new markPrice without calling openInterest for them
    oi_calls.clear()
    mark_btc[0] = "61000.0"
    snap2 = feed.poll_snapshot(now_s=now_s + 60, include_details=False)
    assert snap2["BTC"]["BINANCE"].oi_usd == pytest.approx(100.5 * 61000.0)
    assert "BTCUSDT" not in oi_calls and "ETHUSDT" not in oi_calls and "ZEROUSDT" not in oi_calls

    # Cache expiry + HTTP 429 rate-limit short-circuits remaining batch and triggers shared cooldown
    oi_calls.clear()
    rate_limit_on_eth[0] = True
    snap3 = feed.poll_snapshot(now_s=now_s + 400, include_details=False)
    assert feed.last_venue_errors == {}
    assert snap3["BTC"]["BINANCE"].oi_usd == pytest.approx(100.5 * 61000.0)
    assert oi_calls == ["BTCUSDT", "ETHUSDT"]

    # Within shared cooldown, ALL Binance REST requests (including bulk) are skipped cleanly
    oi_calls.clear()
    with pytest.raises(SlowPollError, match="rate_limit_cooldown_until"):
        feed.poll_snapshot(now_s=now_s + 450, include_details=False)
    assert oi_calls == []
    assert "rate_limit_cooldown_until" in feed.last_venue_errors.get("BINANCE", "")

    # Testnet URL check
    testnet_urls: list[str] = []

    def fake_test_http(url: str, body: dict | None = None):
        testnet_urls.append(url)
        return fake_http(url, body)

    test_feed = PublicCarryFeed(venues=("BINANCE",), environment="testnet", http_get=fake_test_http)
    assert test_feed._binance_base == BINANCE_TESTNET_REST_BASE
    test_feed.poll_snapshot(now_s=now_s, include_details=False)
    assert any(u.startswith(BINANCE_TESTNET_REST_BASE) for u in testnet_urls)


def test_binance_account_reader_env_and_signing_helpers() -> None:
    assert binance_credential_keys("mainnet") == ("BINANCE_API_KEY", "BINANCE_API_SECRET")
    assert binance_credential_keys("testnet") == ("BINANCE_TESTNET_API_KEY", "BINANCE_TESTNET_API_SECRET")
    assert binance_rest_base_url("mainnet") == BINANCE_REST_BASE
    assert binance_rest_base_url("testnet") == BINANCE_TESTNET_REST_BASE
    with pytest.raises(ValueError):
        binance_credential_keys("staging")
    with pytest.raises(ValueError):
        binance_rest_base_url("staging")

    qs = binance_signed_query(
        {"symbol": "BTCUSDT", "side": "BUY", "quantity": D("0.0100"), "reduceOnly": False},
        api_secret="bn-secret-xyz",
        ts_ms=1700000000123,
        recv_window=5000,
    )
    expected_payload = "quantity=0.01&reduceOnly=false&side=BUY&symbol=BTCUSDT&recvWindow=5000&timestamp=1700000000123"
    expected_sig = hmac.new(b"bn-secret-xyz", expected_payload.encode("utf-8"), hashlib.sha256).hexdigest()
    assert qs == f"{expected_payload}&signature={expected_sig}"
    assert binance_rest_headers(api_key="bn-key-123") == {"X-MBX-APIKEY": "bn-key-123"}


def test_account_reader_binance_positions_orders_equity_funding_bills_and_toctou() -> None:
    env = {"BINANCE_API_KEY": "bn-key-123", "BINANCE_API_SECRET": "bn-secret-456"}
    t0 = 1_800_000_000

    def ok_http(method: str, url: str, *, headers=None, body=None, timeout=10.0) -> Any:
        assert headers and headers.get("X-MBX-APIKEY") == "bn-key-123"
        assert "signature=" in url
        if "/fapi/v1/positionSide/dual" in url:
            return {"dualSidePosition": False}
        if "/fapi/v2/positionRisk" in url:
            return [
                {"symbol": "BTCUSDT", "positionAmt": "0.05", "positionSide": "BOTH"},
                {"symbol": "ETHUSDT", "positionAmt": "-1.25", "positionSide": "BOTH"},
                {"symbol": "SOLUSDT", "positionAmt": "0.0", "positionSide": "BOTH"},
            ]
        if "/fapi/v1/openOrders" in url:
            return [
                {"symbol": "BTCUSDT", "orderId": 1001},
                {"symbol": "BTCUSDT", "orderId": 1001},  # duplicate orderId deduped
                {"symbol": "BTCUSDT", "orderId": 1002},
                {"symbol": "SOLUSDT", "orderId": 1003},
            ]
        if "/fapi/v1/openAlgoOrders" in url:
            return []
        if "/fapi/v2/account" in url:
            return {
                "totalWalletBalance": "1000.00",
                "totalUnrealizedProfit": "50.00",
                "totalMarginBalance": "1050.00",
                "totalInitialMargin": "210.00",
                "availableBalance": "840.00",
            }
        if "/fapi/v1/income" in url:
            if f"startTime={t0 * 1000}" in url:
                rows = [
                    {
                        "symbol": "BTCUSDT",
                        "incomeType": "FUNDING_FEE",
                        "income": "0.1000",
                        "asset": "USDT",
                        "time": (t0 + 100 + i) * 1000,
                        "tranId": 10_000 + i,
                    }
                    for i in range(1000)
                ]
                return rows
            return [
                {
                    "symbol": "BTCUSDT",
                    "incomeType": "FUNDING_FEE",
                    "income": "-0.2500",
                    "asset": "USDT",
                    "time": (t0 + 3600) * 1000,
                    "tranId": 20_001,
                }
            ]
        raise AssertionError(f"unexpected {method} {url}")

    reader = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=ok_http)
    snap = reader.fetch_startup_snapshot(("BINANCE",))
    assert snap.positions == {
        ("BINANCE", "BTCUSDT-PERP.BINANCE"): D("0.05"),
        ("BINANCE", "ETHUSDT-PERP.BINANCE"): D("-1.25"),
    }
    assert snap.open_orders == {
        ("BINANCE", "BTCUSDT-PERP.BINANCE"): 2,
        ("BINANCE", "SOLUSDT-PERP.BINANCE"): 1,
    }

    eq = reader.fetch_venue_equity("BINANCE", now_s=t0 + 500)
    assert eq == VenueEquitySnapshot("BINANCE", D("1000.00"), D("1050.00"), D("840.00"), D("0.200000"), t0 + 500)

    bills = reader.fetch_venue_funding_bills("BINANCE", start_ts=t0, end_ts=t0 + 7200)
    assert len(bills) == 1001
    assert bills[-1] == VenueFundingBill(
        venue="BINANCE",
        symbol="BTC",
        instrument_id="BTCUSDT-PERP.BINANCE",
        bill_id="20001",
        settle_ts=t0 + 3600,
        funding_usd=D("-0.2500"),
        asset="USDT",
    )

    # Hedge mode fail-closed
    hedge_reader = CarryStartupAccountReader(
        environment="mainnet",
        environ=env,
        http_request=lambda *_a, **_kw: {"dualSidePosition": True},
    )
    with pytest.raises(StartupSnapshotError, match="dualSidePosition"):
        hedge_reader.fetch_startup_snapshot(("BINANCE",))

    # TOCTOU position change fail-closed
    pos_calls = [0]

    def race_http(method: str, url: str, **kw):
        if "/fapi/v2/positionRisk" in url:
            pos_calls[0] += 1
            return [{"symbol": "BTCUSDT", "positionAmt": "0.1" if pos_calls[0] == 1 else "0.2", "positionSide": "BOTH"}]
        return ok_http(method, url, **kw)

    with pytest.raises(StartupSnapshotError, match="positions changed"):
        CarryStartupAccountReader(environment="mainnet", environ=env, http_request=race_http).fetch_startup_snapshot(("BINANCE",))

    # Testnet env isolation + error sanitization
    with pytest.raises(StartupSnapshotError, match="BINANCE_TESTNET_API_KEY"):
        CarryStartupAccountReader(environment="testnet", environ=env).fetch_venue_equity("BINANCE")

    def leaky_http(*_a, **_kw):
        raise StartupSnapshotError("fail https://fapi.binance.com/x key=bn-secret-456")

    with pytest.raises(StartupSnapshotError) as exc_san:
        CarryStartupAccountReader(environment="mainnet", environ=env, http_request=leaky_http).fetch_venue_equity("BINANCE")
    assert "bn-secret-456" not in str(exc_san.value)
    assert "fapi.binance.com" not in str(exc_san.value)


def test_account_reader_binance_open_orders_per_symbol_and_open_algo_orders() -> None:
    env = {"BINANCE_API_KEY": "bn-key-123", "BINANCE_API_SECRET": "bn-secret-456"}
    algo_mode = {"shape": "list"}

    def ok_http(method: str, url: str, *, headers=None, body=None, timeout=10.0) -> Any:
        if "/fapi/v1/positionSide/dual" in url:
            return {"dualSidePosition": False}
        if "/fapi/v2/positionRisk" in url:
            return []
        if "/fapi/v1/openOrders" in url:
            # Same numeric orderId across different symbols must not collide
            return [
                {"symbol": "BTCUSDT", "orderId": 1001},
                {"symbol": "ETHUSDT", "orderId": 1001},
                {"symbol": "ETHUSDT", "orderId": 1001},
            ]
        if "/fapi/v1/openAlgoOrders" in url:
            if algo_mode["shape"] == "error":
                return {"code": -2015, "msg": "Invalid key"}
            rows = [
                {"symbol": "BTCUSDT", "algoId": 7001, "algoStatus": "NEW"},
                {"symbol": "BTCUSDT", "algoId": 7001, "algoStatus": "NEW"},
                {"symbol": "ETHUSDT", "algoId": 7001, "algoStatus": "TRIGGERING"},
                {"symbol": "SOLUSDT", "algoId": 7002, "algoStatus": "CANCELED"},
                {"symbol": "SOLUSDT", "algoId": 7003, "algoStatus": "FILLED"},
                {"symbol": "SOLUSDT", "algoId": 7004, "algoStatus": "EXPIRED"},
                {"symbol": "SOLUSDT", "algoId": 7005, "algoStatus": "FINISHED"},
                {"symbol": "SOLUSDT", "algoId": 7006, "algoStatus": "REJECTED"},
                {"symbol": "SOLUSDT", "algoId": 7007, "algoStatus": "NEW"},
            ]
            return rows if algo_mode["shape"] == "list" else {"orders": rows}
        raise AssertionError(f"unexpected {method} {url}")

    reader = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=ok_http)
    snap_list = reader.fetch_startup_snapshot(("BINANCE",))
    assert snap_list.open_orders == {
        ("BINANCE", "BTCUSDT-PERP.BINANCE"): 2,
        ("BINANCE", "ETHUSDT-PERP.BINANCE"): 2,
        ("BINANCE", "SOLUSDT-PERP.BINANCE"): 1,
    }

    algo_mode["shape"] = "dict"
    snap_dict = reader.fetch_startup_snapshot(("BINANCE",))
    assert snap_dict.open_orders == snap_list.open_orders

    algo_mode["shape"] = "error"
    with pytest.raises(StartupSnapshotError, match="BINANCE API error"):
        reader.fetch_startup_snapshot(("BINANCE",))


def test_binance_native_data_and_execution_client_builders(tmp_path: Path) -> None:
    cfg_path = tmp_path / "carry-bn-native.toml"
    cfg_path.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'mode = "live"',
                'environment = "mainnet"',
                f'state_path = "{(tmp_path / "live.sqlite3").as_posix()}"',
                'venues = ["HL", "BINANCE"]',
                "[runtime]",
                "update_instruments_interval_mins = 60",
            ]
        ),
        encoding="utf-8",
    )
    main_plan = replace(load_carry_plan(cfg_path), venues=("BINANCE",))
    test_plan = replace(main_plan, environment="testnet")
    clamped_plan = replace(
        main_plan,
        runtime=replace(main_plan.runtime, update_instruments_interval_mins=0),
    )

    for plan_cur, exp_env, exp_refresh in (
        (main_plan, BinanceEnvironment.LIVE, 3600),
        (test_plan, BinanceEnvironment.TESTNET, 3600),
        (clamped_plan, BinanceEnvironment.LIVE, 60),
    ):
        d_clients = build_data_clients(plan_cur)
        assert len(d_clients) == 1
        cid, dfac, dcfg = d_clients[0]
        assert cid == "BINANCE"
        assert isinstance(dfac, BinanceDataClientFactory)
        assert isinstance(dcfg, BinanceDataClientConfig)
        assert dcfg.product_type == BinanceProductType.USD_M
        assert dcfg.environment == exp_env
        assert dcfg.instrument_provider.load_all is True
        assert dcfg.instrument_provider.log_warnings is False
        assert dcfg.instrument_refresh_interval_secs == exp_refresh

    main_env = {"BINANCE_API_KEY": "k", "BINANCE_API_SECRET": "s"}
    test_env = {"BINANCE_TESTNET_API_KEY": "k2", "BINANCE_TESTNET_API_SECRET": "s2"}

    for plan_cur, env_cur, exp_env, exp_refresh in (
        (main_plan, main_env, BinanceEnvironment.LIVE, 3600),
        (test_plan, test_env, BinanceEnvironment.TESTNET, 3600),
        (clamped_plan, main_env, BinanceEnvironment.LIVE, 60),
    ):
        e_clients = build_execution_clients(plan_cur, environ=env_cur)
        assert len(e_clients) == 1
        cid, efac, ecfg = e_clients[0]
        assert cid == "BINANCE"
        assert isinstance(efac, BinanceExecutionClientFactory)
        assert isinstance(ecfg, BinanceExecutionClientConfig)
        assert ecfg.account_id == AccountId.from_str("BINANCE-001")
        assert ecfg.product_type == BinanceProductType.USD_M
        assert ecfg.environment == exp_env
        assert ecfg.oms_type == OmsType.NETTING
        assert ecfg.instrument_provider.load_all is True
        assert ecfg.instrument_provider.log_warnings is False
        assert ecfg.instrument_refresh_interval_secs == exp_refresh

    # Strict mainnet/testnet credential namespace isolation
    with pytest.raises(ValueError, match="BINANCE_API_KEY"):
        build_execution_clients(main_plan, environ={})
    with pytest.raises(ValueError, match="BINANCE_API_KEY"):
        build_execution_clients(main_plan, environ=test_env)
    with pytest.raises(ValueError, match="BINANCE_TESTNET_API_KEY"):
        build_execution_clients(test_plan, environ=main_env)


def test_binance_native_strategy_routing_specs_subscriptions_quotes_and_bnb_fee(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_s = 1_800_000_000
    clock = [float(now_s)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    # 1. Native live routing (HL + BINANCE -> _NautilusStrategyGateway; 7v -> RoutingVenueGateway for BITGET/GATE only)
    cfg_2v = tmp_path / "live_2v.toml"
    cfg_2v.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'mode = "live"',
                'environment = "mainnet"',
                f'state_path = "{(tmp_path / "live_2v.sqlite3").as_posix()}"',
                'venues = ["HL", "BINANCE"]',
                "[policy]",
                'route_scope = "ALL"',
            ]
        ),
        encoding="utf-8",
    )
    plan_2v = load_carry_plan(cfg_2v)
    led_2v = CarryLedger(plan_2v.state_path, plan_2v.fingerprint(), ledger_domain="live")
    try:
        strat_2v = _create_carry_strategy(plan_2v, led_2v, mode="live")
        assert not hasattr(strat_2v, "binance_quote_feed")
        assert not hasattr(strat_2v, "binance_gateway")
        assert isinstance(strat_2v.gateway, _NautilusStrategyGateway)
    finally:
        led_2v.close()

    plan_7v_live = replace(
        load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml"),
        mode="live",
        state_path=tmp_path / "live_7v.sqlite3",
    )
    led_7v = CarryLedger(plan_7v_live.state_path, plan_7v_live.fingerprint(), ledger_domain="live")
    try:
        strat_7v = _create_carry_strategy(
            plan_7v_live,
            led_7v,
            mode="live",
            environ={
                "BITGET_API_KEY": "k",
                "BITGET_API_SECRET": "s",
                "BITGET_API_PASSPHRASE": "p",
                "GATE_API_KEY": "k",
                "GATE_API_SECRET": "s",
            },
        )
        assert not hasattr(strat_7v, "binance_quote_feed")
        assert not hasattr(strat_7v, "binance_gateway")
        assert isinstance(strat_7v.gateway, RoutingVenueGateway)
        assert set(strat_7v.gateway.venue_gateways.keys()) == {"BITGET", "GATE"}
    finally:
        led_7v.close()

    # 2. _specs_from_cache uses cache.instruments() exclusively for BINANCE (ignores feed._binance_specs)
    cfg_paper = tmp_path / "paper_2v.toml"
    cfg_paper.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'mode = "paper"',
                'environment = "mainnet"',
                f'state_path = "{(tmp_path / "paper_2v.sqlite3").as_posix()}"',
                'venues = ["HL", "BINANCE"]',
                "[policy]",
                'route_scope = "ALL"',
            ]
        ),
        encoding="utf-8",
    )
    plan_p = load_carry_plan(cfg_paper)
    led_p = CarryLedger(plan_p.state_path, plan_p.fingerprint(), ledger_domain="paper")
    try:
        strat = _create_carry_strategy(plan_p, led_p, mode="paper")
        monkeypatch.setattr(
            type(strat),
            "log",
            property(lambda _s: SimpleNamespace(info=lambda *_: None, warning=lambda *_: None, error=lambda *_: None, debug=lambda *_: None)),
        )
        bn_iid = "BTCUSDT-PERP.BINANCE"
        bn_inst = CryptoPerpetual(
            instrument_id=InstrumentId.from_str(bn_iid),
            raw_symbol=Symbol("BTCUSDT"),
            base_currency=Currency.from_str("BTC"),
            quote_currency=Currency.from_str("USDT"),
            settlement_currency=Currency.from_str("USDT"),
            is_inverse=False,
            price_precision=1,
            size_precision=3,
            price_increment=Price.from_str("0.1"),
            size_increment=Quantity.from_str("0.001"),
            min_quantity=Quantity.from_str("0.001"),
            min_notional=Money.from_str("5.0 USDT"),
            ts_event=0,
            ts_init=0,
        )
        strat.feed._binance_specs = {
            "STALEUSDT-PERP.BINANCE": InstrumentSpec(
                "STALEUSDT-PERP.BINANCE", "BINANCE", size_increment=D("1"), price_increment=D("1")
            )
        }
        cache_specs = type(strat)._specs_from_cache(
            SimpleNamespace(
                cache=SimpleNamespace(instruments=lambda: [bn_inst]),
                feed=strat.feed,
                paper_gateway=strat.paper_gateway,
                live_mids={bn_iid: 60000.0},
            )
        )
        assert list(cache_specs.keys()) == [bn_iid]
        assert cache_specs[bn_iid].size_increment == D("0.001")
        assert cache_specs[bn_iid].min_notional_usd == D("5")

        # 3. Native subscribe_quotes / unsubscribe_quotes for *.BINANCE
        sub_calls: list[str] = []
        unsub_calls: list[str] = []
        monkeypatch.setattr(strat, "subscribe_quotes", lambda iid_obj: sub_calls.append(str(iid_obj)))
        monkeypatch.setattr(strat, "unsubscribe_quotes", lambda iid_obj: unsub_calls.append(str(iid_obj)))
        hl_leg = _make_leg("HL", "BTC", r8=0.0, r24=0.0, bid=59999.0, ask=60001.0, prev_1h=60000.0)
        bn_leg = LegMarketInfo(
            venue="BINANCE", symbol="BTC", raw_symbol="BTCUSDT", instrument_id=bn_iid,
            asset_class="CRYPTO", interval_h=8, next_settle_ts=now_s + 7200, r8_bps_h=2.0, r24_bps_h=2.0,
            current_rate_bps_h=2.0, mark_price=60000.0, prev_1h_price=60000.0, bid=59999.0, ask=60001.0,
            vol24_usd=50_000_000.0, vol1h_usd=1_000_000.0, fetched_ts=now_s, oi_usd=10_000_000.0,
        )
        strat._specs_from_cache = lambda: {
            hl_leg.instrument_id: InstrumentSpec(hl_leg.instrument_id, "HL", size_increment=D("0.001"), price_increment=D("1")),
            bn_iid: cache_specs[bn_iid],
        }
        strat._apply_slow_snapshot({"BTC": {"HL": hl_leg, "BINANCE": bn_leg}}, poll_ts_s=now_s)
        assert bn_iid in sub_calls
        assert hl_leg.instrument_id in sub_calls

        clock[0] = float(now_s + 601)
        strat._apply_slow_snapshot({}, poll_ts_s=now_s + 601)
        assert bn_iid in unsub_calls

        # 4. Native QuoteTick ingestion + zero bid_size/ask_size eviction + mock tick compatibility
        nt_bn_iid = InstrumentId.from_str(bn_iid)
        strat.on_quote(
            QuoteTick(
                nt_bn_iid,
                Price.from_str("60000.0"),
                Price.from_str("60002.0"),
                Quantity.from_str("1.500"),
                Quantity.from_str("2.000"),
                (now_s + 602) * 1_000_000_000,
                (now_s + 602) * 1_000_000_000,
            )
        )
        assert strat.live_quotes[bn_iid] == (60000.0, 60002.0)

        clock[0] = float(now_s + 603)
        strat.on_quote(
            QuoteTick(
                nt_bn_iid,
                Price.from_str("60000.0"),
                Price.from_str("60002.0"),
                Quantity.from_str("1.500"),
                Quantity.from_str("0.000"),
                (now_s + 603) * 1_000_000_000,
                (now_s + 603) * 1_000_000_000,
            )
        )
        assert bn_iid not in strat.live_quotes

        clock[0] = float(now_s + 604)
        strat.on_quote(
            SimpleNamespace(
                instrument_id=bn_iid,
                bid_price=60002.0,
                ask_price=60003.0,
                ts_event=(now_s + 604) * 1_000_000_000,
            )
        )
        assert strat.live_quotes[bn_iid] == (60002.0, 60003.0)

        clock[0] = float(now_s + 605)
        strat.on_quote(
            QuoteTick(
                nt_bn_iid,
                Price.from_str("60002.0"),
                Price.from_str("60003.0"),
                Quantity.from_str("0.000"),
                Quantity.from_str("1.000"),
                (now_s + 605) * 1_000_000_000,
                (now_s + 605) * 1_000_000_000,
            )
        )
        assert bn_iid not in strat.live_quotes
    finally:
        led_p.close()

    # 5. Non-USD (BNB) fill commission invalidation -> _order_fee_invalid + schedule bps fallback
    led_fee = CarryLedger(plan_2v.state_path, plan_2v.fingerprint(), ledger_domain="live")
    try:
        strat_fee = _create_carry_strategy(plan_2v, led_fee, mode="live")
        strat_fee.reconciled = True
        monkeypatch.setattr(
            type(strat_fee),
            "log",
            property(lambda _s: SimpleNamespace(info=lambda *_: None, warning=lambda *_: None, error=lambda *_: None, debug=lambda *_: None)),
        )
        pid = "POS-BN-FEE-1"
        coid_bnb = "coid-bn-bnb-1"
        coid_usdt = "coid-bn-usdt-1"
        led_fee.create_position(
            position_id=pid,
            symbol="BTC",
            long_venue="HL",
            short_venue="BINANCE",
            iid_long="BTC-USD-PERP.HYPERLIQUID",
            iid_short="BTCUSDT-PERP.BINANCE",
            opened_ts=now_s,
            entry_l=60000.0,
            entry_s=60000.0,
            entry_basis_bps=0.0,
            target_base_qty=D("0.1"),
        )
        led_fee.register_order_intent(
            client_order_id=coid_bnb,
            position_id=pid,
            venue="BINANCE",
            instrument_id="BTCUSDT-PERP.BINANCE",
            side="SELL",
            role="HEDGE_SHORT",
            order_type="MARKET",
            qty_contracts=D("0.1"),
            base_qty=D("0.1"),
            price=D("60000"),
            ts_s=now_s,
        )
        led_fee.update_order_state(
            coid_bnb,
            status="FILLED",
            filled_base_qty=D("0.1"),
            fill_price=D("60000"),
            fee_usd=D("0.50"),
            ts_s=now_s,
        )
        led_fee.register_order_intent(
            client_order_id=coid_usdt,
            position_id=pid,
            venue="BINANCE",
            instrument_id="BTCUSDT-PERP.BINANCE",
            side="BUY",
            role="CLOSE_SHORT",
            order_type="LIMIT",
            qty_contracts=D("0.1"),
            base_qty=D("0.1"),
            price=D("60000"),
            ts_s=now_s + 10,
        )
        led_fee.update_order_state(
            coid_usdt,
            status="FILLED",
            filled_base_qty=D("0.1"),
            fill_price=D("60000"),
            ts_s=now_s + 10,
        )

        # Mock cache orders for _NautilusStrategyGateway.poll_order
        mock_orders = {
            coid_bnb: SimpleNamespace(
                instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
                filled_qty="0.1",
                avg_px="60000",
                status="FILLED",
                venue_order_id="v-bnb-1",
                commissions=lambda: [Money.from_str("0.001 BNB")],
            ),
            coid_usdt: SimpleNamespace(
                instrument_id=InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
                filled_qty="0.1",
                avg_px="60000",
                status="FILLED",
                venue_order_id="v-usdt-1",
                commissions=lambda: [Money.from_str("1.20 USDT")],
            ),
        }
        monkeypatch.setattr(
            type(strat_fee),
            "cache",
            property(
                lambda _s: SimpleNamespace(
                    order=lambda cid: mock_orders.get(str(cid)),
                    instrument=lambda _iid: None,
                )
            ),
        )

        # BNB fill clears prior fee_usd and marks order invalid so schedule fallback applies
        strat_fee.on_order_filled(
            SimpleNamespace(
                client_order_id=coid_bnb,
                trade_id="bn-bnb-fill-1",
                commission=Money.from_str("0.001 BNB"),
            )
        )
        assert coid_bnb in strat_fee._order_fee_invalid
        assert coid_bnb not in strat_fee._order_fill_fees_usd
        bnb_row = led_fee.conn.execute("SELECT fee_usd FROM orders WHERE client_order_id=?", (coid_bnb,)).fetchone()
        assert bnb_row["fee_usd"] is None
        bnb_ack = strat_fee.gateway.poll_order(
            client_order_id=coid_bnb, venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE"
        )
        assert bnb_ack.status == "FILLED" and bnb_ack.fee_usd is None

        # USDT fill persists exact USD commission
        strat_fee.on_order_filled(
            SimpleNamespace(
                client_order_id=coid_usdt,
                trade_id="bn-usdt-fill-1",
                commission=Money.from_str("1.20 USDT"),
            )
        )
        assert strat_fee._order_fill_fees_usd[coid_usdt] == D("1.20000000")
        usdt_ack = strat_fee.gateway.poll_order(
            client_order_id=coid_usdt, venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE"
        )
        assert usdt_ack.fee_usd == D("1.20000000")

        # Ledger compute_position_fee_usd combines BINANCE taker fallback on coid_bnb (0.1*60000*5/10000 = 3.0) + recorded 1.20 = 4.20
        pos_fee = led_fee.compute_position_fee_usd(
            pid,
            maker_fee_bps_by_venue=plan_2v.policy.maker_fee_bps_by_venue,
            taker_fee_bps_by_venue=plan_2v.policy.taker_fee_bps_by_venue,
        )
        assert pos_fee == D("4.20000000")
    finally:
        led_fee.close()


def test_binance_paper_alignment_strategy_ws_bbo_fill_and_recorder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Lot alignment with Binance BTCUSDT & SOLUSDT specs
    spec_hl_btc = InstrumentSpec("BTC-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.0001"), min_quantity=D("0.0001"), min_notional_usd=D("10"), price_increment=D("1"))
    spec_bn_btc = InstrumentSpec("BTCUSDT-PERP.BINANCE", "BINANCE", size_increment=D("0.001"), min_quantity=D("0.001"), min_notional_usd=D("50"), price_increment=D("0.1"))
    aligned, err = align_leg_quantities(spec_hl_btc, spec_bn_btc, target_usd=D("120"), mid_price=D("60000"))
    assert err is None and aligned is not None
    assert aligned.long_base_qty == aligned.short_base_qty == D("0.002")

    aligned_too_small, err_small = align_leg_quantities(spec_hl_btc, spec_bn_btc, target_usd=D("30"), mid_price=D("60000"))
    assert aligned_too_small is None and err_small == "min_lot_exceeds_target_usd"

    cfg_path = tmp_path / "carry-paper-bn.toml"
    rec_dir = tmp_path / "tape"
    cfg_path.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'mode = "paper"',
                'environment = "mainnet"',
                f'state_path = "{(tmp_path / "paper_bn.sqlite3").as_posix()}"',
                'venues = ["HL", "BINANCE"]',
                "[policy]",
                'route_scope = "ALL"',
                "[runtime]",
                f'record_dir = "{rec_dir.as_posix()}"',
            ]
        ),
        encoding="utf-8",
    )
    plan = load_carry_plan(cfg_path)
    assert len(build_data_clients(plan)) == 2
    bn_only_clients = build_data_clients(replace(plan, venues=("BINANCE",)))
    assert len(bn_only_clients) == 1 and bn_only_clients[0][0] == "BINANCE"

    now_s = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: float(now_s))

    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    rec = CarryRecorder(rec_dir)
    strat = _create_carry_strategy(plan, led, mode="paper", recorder=rec)
    monkeypatch.setattr(
        type(strat),
        "log",
        property(lambda _s: SimpleNamespace(info=lambda *_: None, warning=lambda *_: None, error=lambda *_: None, debug=lambda *_: None)),
    )

    spec_hl_sol = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.01"), price_increment=D("0.01"))
    spec_bn_sol = InstrumentSpec("SOLUSDT-PERP.BINANCE", "BINANCE", size_increment=D("0.01"), min_quantity=D("0.01"), min_notional_usd=D("5"), price_increment=D("0.01"))
    bn_inst_sol = CryptoPerpetual(
        instrument_id=InstrumentId.from_str(spec_bn_sol.instrument_id),
        raw_symbol=Symbol("SOLUSDT"),
        base_currency=Currency.from_str("SOL"),
        quote_currency=Currency.from_str("USDT"),
        settlement_currency=Currency.from_str("USDT"),
        is_inverse=False,
        price_precision=2,
        size_precision=2,
        price_increment=Price.from_str("0.01"),
        size_increment=Quantity.from_str("0.01"),
        min_quantity=Quantity.from_str("0.01"),
        min_notional=Money.from_str("5.0 USDT"),
        ts_event=0,
        ts_init=0,
    )
    assert strat.paper_gateway is not None
    strat.live_mids[spec_bn_sol.instrument_id] = 100.2
    merged_specs = type(strat)._specs_from_cache(
        SimpleNamespace(
            cache=SimpleNamespace(instruments=lambda: [bn_inst_sol]),
            feed=strat.feed,
            paper_gateway=strat.paper_gateway,
            live_mids=strat.live_mids,
        )
    )
    assert merged_specs[spec_bn_sol.instrument_id].size_increment == D("0.01")
    assert spec_bn_sol.instrument_id in strat.paper_gateway.specs

    # Wire full cache + native subscribe_quotes + PaperVenueGateway BBO fill + CarryRecorder
    subscribed_iids: list[str] = []
    monkeypatch.setattr(strat, "subscribe_quotes", lambda iid_obj: subscribed_iids.append(str(iid_obj)))
    strat._specs_from_cache = lambda: {
        spec_hl_sol.instrument_id: spec_hl_sol,
        spec_bn_sol.instrument_id: spec_bn_sol,
    }
    strat.paper_gateway.register_spec(spec_hl_sol, D("100.0"))
    strat._ingest_quote(spec_hl_sol.instrument_id, 99.99, 100.01, now_s * 1_000_000_000)

    # CEX entry blackout respects BINANCE in CEX_VENUES
    bn_pay_soon = LegMarketInfo(
        venue="BINANCE", symbol="SOL", raw_symbol="SOLUSDT", instrument_id=spec_bn_sol.instrument_id,
        asset_class="CRYPTO", interval_h=8, next_settle_ts=now_s + 600, r8_bps_h=2.0, r24_bps_h=2.0,
        current_rate_bps_h=-1.5, mark_price=100.2, prev_1h_price=100.0, bid=100.19, ask=100.21,
        vol24_usd=50_000_000.0, vol1h_usd=1_000_000.0, fetched_ts=now_s, oi_usd=12_345_678.0,
    )
    hl_leg = _make_leg("HL", "SOL", r8=0.0, r24=0.0, bid=99.99, ask=100.01, prev_1h=100.0)
    assert _cex_entry_blackout_hit(hl_leg, bn_pay_soon, plan.policy, now_s) is True

    bn_leg = LegMarketInfo(**{**bn_pay_soon.__dict__, "next_settle_ts": now_s + 7200, "current_rate_bps_h": 2.0})
    nt_bn_sol_iid = InstrumentId.from_str(spec_bn_sol.instrument_id)
    # Push native Binance QuoteTick -> on_quote -> live_quotes + fast_bbo
    strat.on_quote(
        QuoteTick(
            nt_bn_sol_iid,
            Price.from_str("100.19"),
            Price.from_str("100.21"),
            Quantity.from_str("10.00"),
            Quantity.from_str("10.00"),
            now_s * 1_000_000_000,
            now_s * 1_000_000_000,
        )
    )
    assert strat.live_quotes[spec_bn_sol.instrument_id] == (100.19, 100.21)

    # Apply slow snapshot: subscribes SOLUSDT-PERP.BINANCE via native subscribe_quotes, records slow_snapshots with oi, and opens position
    strat._apply_slow_snapshot({"SOL": {"HL": hl_leg, "BINANCE": bn_leg}}, poll_ts_s=now_s)
    assert spec_bn_sol.instrument_id in subscribed_iids
    active_pos = led.active_positions()
    assert len(active_pos) == 1
    pid = next(iter(active_pos))
    assert active_pos[pid]["short_venue"] == "BINANCE"

    # Crossing maker quote on HL fills HL maker + Binance IOC hedge via PaperVenueGateway
    strat.on_quote(
        QuoteTick(
            nt_bn_sol_iid,
            Price.from_str("100.20"),
            Price.from_str("100.22"),
            Quantity.from_str("10.00"),
            Quantity.from_str("10.00"),
            (now_s + 1) * 1_000_000_000,
            (now_s + 1) * 1_000_000_000,
        )
    )
    strat._ingest_quote(spec_hl_sol.instrument_id, 99.97, 99.99, (now_s + 1) * 1_000_000_000)
    pos_open = led.active_positions()[pid]
    assert D(pos_open["long_base_qty"]) > 0 and D(pos_open["short_base_qty"]) == D(pos_open["long_base_qty"])

    strat.on_stop()
    rec.close()
    led.close()

    slow_file = next(rec_dir.glob("slow_snapshots_*.jsonl.gz"))
    with gzip.open(slow_file, "rt", encoding="utf-8") as fh:
        slow_rows = [json.loads(line) for line in fh]
    bn_recorded = [leg for row in slow_rows for leg in row["legs"] if leg["v"] == "BINANCE"]
    assert len(bn_recorded) == 1
    assert bn_recorded[0]["iid"] == "SOLUSDT-PERP.BINANCE"
    assert bn_recorded[0]["oi"] == pytest.approx(12_345_678.0)

    fast_file = next(rec_dir.glob("fast_bbo_*.jsonl.gz"))
    with gzip.open(fast_file, "rt", encoding="utf-8") as fh:
        fast_rows = [json.loads(line) for line in fh]
    assert any(r["iid"] == "SOLUSDT-PERP.BINANCE" for r in fast_rows)


def test_binance_rejected_in_live_and_readonly_boundaries(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    live_db = tmp_path / "live.sqlite3"
    live_cfg = tmp_path / "carry-live-bn.toml"
    live_cfg.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'mode = "live"',
                'environment = "mainnet"',
                f'state_path = "{live_db.as_posix()}"',
                'venues = ["HL", "BINANCE"]',
            ]
        ),
        encoding="utf-8",
    )
    ro_cfg = tmp_path / "carry-ro-bn.toml"
    ro_cfg.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'mode = "readonly"',
                'environment = "mainnet"',
                f'state_path = "{live_db.as_posix()}"',
                'venues = ["HL", "BINANCE"]',
            ]
        ),
        encoding="utf-8",
    )

    live_plan = load_carry_plan(live_cfg)
    ro_plan = load_carry_plan(ro_cfg)

    # build_data_clients emits native BINANCE client; build_execution_clients requires BINANCE creds
    bn_dc = build_data_clients(replace(live_plan, venues=("BINANCE",)))
    assert len(bn_dc) == 1 and bn_dc[0][0] == "BINANCE"
    with pytest.raises(ValueError, match="BINANCE_API_KEY"):
        build_execution_clients(replace(live_plan, venues=("BINANCE",)), environ={})
    bn_ec = build_execution_clients(
        replace(live_plan, venues=("BINANCE",)),
        environ={"BINANCE_API_KEY": "k", "BINANCE_API_SECRET": "s"},
    )
    assert len(bn_ec) == 1 and bn_ec[0][0] == "BINANCE"

    # CLI permits --dry-run for live/readonly with BINANCE while still requiring --execute-live for --mode live --run
    for argv, exp_rc in (
        (["--config", str(live_cfg), "--dry-run"], 0),
        (["--config", str(ro_cfg), "--dry-run"], 0),
        (["--config", str(live_cfg), "--run"], 2),
        (["--config", str(live_cfg), "--mode", "readonly", "--dry-run"], 0),
    ):
        rc = carry_cli_main(argv)
        capsys.readouterr()
        assert rc == exp_rc

    # Strategy uses native _NautilusStrategyGateway for HL + BINANCE in both live and readonly modes
    for plan_cur, mode_cur in ((live_plan, "live"), (ro_plan, "readonly")):
        tmp_led = CarryLedger(tmp_path / f"led_{mode_cur}.sqlite3", plan_cur.fingerprint(), ledger_domain="live")
        try:
            strat = _create_carry_strategy(plan_cur, tmp_led, mode=mode_cur)
            assert not hasattr(strat, "binance_gateway")
            assert not hasattr(strat, "binance_quote_feed")
            assert isinstance(strat.gateway, _NautilusStrategyGateway)
        finally:
            tmp_led.close()

    assert not live_db.exists()

    # Account reader fails closed on missing BINANCE credentials
    with pytest.raises(StartupSnapshotError, match="BINANCE_API_KEY"):
        CarryStartupAccountReader(environment="mainnet", environ={}).fetch_startup_snapshot(["BINANCE"])


def test_binance_withdrawn_book_side_invalidation_and_rest_missing_side(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_s = 1_800_000_000
    clock = [float(now_s)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    # 1. REST missing/zero-qty book side stays 0.0 (mid=mark_price, spread_bps=None, seed_quote skips)
    ex_info = {
        "symbols": [
            {
                "symbol": sym,
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                ],
            }
            for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT")
        ]
    }
    t24 = [
        {"symbol": "BTCUSDT", "lastPrice": "100.0", "quoteVolume": "5000000"},
        {"symbol": "ETHUSDT", "lastPrice": "200.0", "quoteVolume": "5000000"},
        {"symbol": "SOLUSDT", "lastPrice": "50.0", "quoteVolume": "5000000"},
    ]
    bt = [
        {"symbol": "BTCUSDT", "bidPrice": "99.0", "bidQty": "5", "askPrice": "101.0", "askQty": "0"},
        {"symbol": "ETHUSDT", "bidPrice": "199.0", "askPrice": "0"},
        {"symbol": "SOLUSDT", "bidPrice": "0", "bidQty": "0", "askPrice": "50.5", "askQty": "2"},
    ]
    pi = [
        {"symbol": "BTCUSDT", "markPrice": "100.0", "lastFundingRate": "0.0001"},
        {"symbol": "ETHUSDT", "markPrice": "200.0", "lastFundingRate": "0.0001"},
        {"symbol": "SOLUSDT", "markPrice": "50.0", "lastFundingRate": "0.0001"},
    ]
    rest_legs = parse_binance_snapshots(ex_info, t24, bt, pi, [], now_s=now_s)
    assert rest_legs["BTC"].bid == 99.0 and rest_legs["BTC"].ask == 0.0
    assert rest_legs["BTC"].mid == 100.0 and rest_legs["BTC"].spread_bps is None
    assert rest_legs["ETH"].ask == 0.0 and rest_legs["ETH"].spread_bps is None
    assert rest_legs["SOL"].bid == 0.0 and rest_legs["SOL"].spread_bps is None

    pgw_direct = PaperVenueGateway(fill_maker_immediately=False, use_realistic_bbo=True)
    pgw_direct.seed_quote("BTCUSDT-PERP.BINANCE", D(str(rest_legs["BTC"].bid)), D(str(rest_legs["BTC"].ask)))
    assert "BTCUSDT-PERP.BINANCE" not in pgw_direct.quotes
    no_quote_ack = pgw_direct.submit_limit(
        client_order_id="ioc-no-quote",
        venue="BINANCE",
        instrument_id="BTCUSDT-PERP.BINANCE",
        side="BUY",
        qty_contracts=D("1"),
        price=D("101"),
        post_only=False,
        ioc=True,
        reduce_only=False,
    )
    assert no_quote_ack.status == "CANCELED" and no_quote_ack.reason == "ioc_unfilled"

    # 2. WS zero-qty / zero-price withdrawal evicts strategy + PaperVenueGateway quotes with timestamp ordering
    cfg_path = tmp_path / "carry-paper-inval.toml"
    cfg_path.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'mode = "paper"',
                'environment = "mainnet"',
                f'state_path = "{(tmp_path / "inval.sqlite3").as_posix()}"',
                'venues = ["HL", "BINANCE"]',
            ]
        ),
        encoding="utf-8",
    )
    plan = load_carry_plan(cfg_path)
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    strat = _create_carry_strategy(plan, led, mode="paper")
    try:
        iid = "BTCUSDT-PERP.BINANCE"
        nt_iid = InstrumentId.from_str(iid)
        assert strat.paper_gateway is not None
        spec_bn = InstrumentSpec(iid, "BINANCE", size_increment=D("0.001"), price_increment=D("0.1"))
        strat.paper_gateway.register_spec(spec_bn)

        # Valid quote admitted
        strat.on_quote(
            QuoteTick(
                nt_iid,
                Price.from_str("99.0"),
                Price.from_str("101.0"),
                Quantity.from_str("5.000"),
                Quantity.from_str("4.000"),
                now_s * 1_000_000_000,
                now_s * 1_000_000_000,
            )
        )
        assert strat.live_quotes[iid] == (99.0, 101.0)
        assert strat.paper_gateway.quotes[iid] == (D("99.0"), D("101.0"))

        # Zero-qty ask invalidates quote; PaperVenueGateway IOC buy refuses to fill
        clock[0] = float(now_s + 1)
        strat.on_quote(
            QuoteTick(
                nt_iid,
                Price.from_str("99.0"),
                Price.from_str("101.0"),
                Quantity.from_str("5.000"),
                Quantity.from_str("0.000"),
                (now_s + 1) * 1_000_000_000,
                (now_s + 1) * 1_000_000_000,
            )
        )
        assert iid not in strat.live_quotes
        assert iid not in strat.live_mids
        assert iid not in strat.paper_gateway.quotes
        ack1 = strat.paper_gateway.submit_limit(
            client_order_id="ioc-after-zero-qty",
            venue="BINANCE",
            instrument_id=iid,
            side="BUY",
            qty_contracts=D("0.1"),
            price=D("101"),
            post_only=False,
            ioc=True,
            reduce_only=False,
        )
        assert ack1.status == "CANCELED" and ack1.reason == "ioc_unfilled"

        # Stale out-of-order valid quote (ts=now_s) cannot resurrect newer invalidation (ts=now_s+1)
        strat._ingest_quote(iid, 99.0, 101.0, now_s * 1_000_000_000)
        assert iid not in strat.live_quotes and iid not in strat.paper_gateway.quotes

        # Older REST snapshot (fetched_ts=now_s+1 <= invalidated_ts) cannot re-seed paper_gateway
        strat.snapshot = {"BTC": {"BINANCE": LegMarketInfo(**{**rest_legs["BTC"].__dict__, "bid": 99.0, "ask": 101.0, "fetched_ts": now_s + 1})}}
        strat._overlay_fresh_quotes(clock[0])
        assert iid not in strat.paper_gateway.quotes

        # Newer valid quote recovers, and subsequent zero-price ask invalidates again
        clock[0] = float(now_s + 3)
        strat.on_quote(
            QuoteTick(
                nt_iid,
                Price.from_str("99.0"),
                Price.from_str("101.0"),
                Quantity.from_str("2.000"),
                Quantity.from_str("2.000"),
                (now_s + 3) * 1_000_000_000,
                (now_s + 3) * 1_000_000_000,
            )
        )
        assert strat.paper_gateway.quotes[iid] == (D("99.0"), D("101.0"))

        # Stale invalidation (ts=now_s+2 < live_quote_ts=now_s+3) cannot clobber newer valid quote
        strat._ingest_quote(iid, 0.0, 0.0, (now_s + 2) * 1_000_000_000)
        assert strat.live_quotes[iid] == (99.0, 101.0) and strat.paper_gateway.quotes[iid] == (D("99.0"), D("101.0"))

        # Fresh zero-price ask (ts=now_s+4) evicts cleanly
        clock[0] = float(now_s + 4)
        strat.on_quote(
            QuoteTick(
                nt_iid,
                Price.from_str("99.0"),
                Price.from_str("0.0"),
                Quantity.from_str("2.000"),
                Quantity.from_str("0.000"),
                (now_s + 4) * 1_000_000_000,
                (now_s + 4) * 1_000_000_000,
            )
        )
        assert iid not in strat.live_quotes and iid not in strat.paper_gateway.quotes
    finally:
        led.close()


def test_binance_removed_funding_info_override_expires_and_resolves_from_history() -> None:
    now_s = 1_800_000_000
    ex_info = {
        "symbols": [
            {
                "symbol": "SOLUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.01", "minQty": "0.01"},
                ],
            }
        ]
    }
    t24 = [{"symbol": "SOLUSDT", "lastPrice": "100", "quoteVolume": "20000000"}]
    bt = [{"symbol": "SOLUSDT", "bidPrice": "99.9", "askPrice": "100.1"}]
    pi = [{"symbol": "SOLUSDT", "markPrice": "100", "lastFundingRate": "0.0008", "nextFundingTime": str((now_s + 3600) * 1000)}]
    fi_state: list[list[dict[str, Any]]] = [[{"symbol": "SOLUSDT", "fundingIntervalHours": 1}]]

    def fake_http(url: str, body: dict | None = None):
        if "hyperliquid.xyz" in url:
            if (body or {}).get("dex") == "xyz":
                return [{"universe": []}, []]
            rt = (body or {}).get("type")
            if rt == "perpsAtOpenInterestCap":
                return []
            if rt == "metaAndAssetCtxs":
                return [{"universe": [{"name": "SOL"}]}, [{"markPx": "100", "midPx": "100", "funding": "0.00001", "dayNtlVlm": "5000000"}]]
            if rt == "fundingHistory":
                return [{"time": (now_s - HOUR) * 1000, "fundingRate": "0.00001"}]
            return [{"t": (now_s - 2 * HOUR) * 1000, "c": "100", "v": "10"}, {"t": (now_s - HOUR) * 1000, "c": "100", "v": "10"}]
        if "/fapi/v1/exchangeInfo" in url:
            return ex_info
        if "/fapi/v1/ticker/24hr" in url:
            return t24
        if "/fapi/v1/ticker/bookTicker" in url:
            return bt
        if "/fapi/v1/premiumIndex" in url:
            return pi
        if "/fapi/v1/fundingInfo" in url:
            return fi_state[0]
        if "/fapi/v1/fundingRate" in url:
            return [
                {"symbol": "SOLUSDT", "fundingTime": (now_s - 25 * HOUR) * 1000, "fundingRate": "0.0008"},
                {"symbol": "SOLUSDT", "fundingTime": (now_s - 17 * HOUR) * 1000, "fundingRate": "0.0008"},
                {"symbol": "SOLUSDT", "fundingTime": (now_s - 9 * HOUR) * 1000, "fundingRate": "0.0008"},
                {"symbol": "SOLUSDT", "fundingTime": (now_s - 1 * HOUR) * 1000, "fundingRate": "0.0008"},
            ]
        if "/fapi/v1/klines" in url:
            return [
                [(now_s - 2 * HOUR) * 1000, "99", "100", "98", "99.5", "100", (now_s - HOUR) * 1000 - 1, "9950"],
                [(now_s - HOUR) * 1000, "99.5", "101", "99", "100", "120", now_s * 1000 - 1, "12000"],
            ]
        if "/fapi/v1/openInterest" in url:
            return {"symbol": "SOLUSDT", "openInterest": "1000"}
        raise AssertionError(f"unexpected url {url}")

    feed = PublicCarryFeed(venues=("HL", "BINANCE"), http_get=fake_http, monotonic=lambda: 100.0)
    snap1 = feed.poll_snapshot(now_s=now_s)
    assert snap1["SOL"]["BINANCE"].interval_h == 1
    assert snap1["SOL"]["BINANCE"].current_rate_bps_h == pytest.approx(8.0)

    # Later valid fundingInfo omits SOLUSDT -> override expires immediately and 8h settlement history resolves 1.0 bp/h
    fi_state[0] = []
    snap2 = feed.poll_snapshot(now_s=now_s + 60)
    assert snap2["SOL"]["BINANCE"].interval_h == 8
    assert snap2["SOL"]["BINANCE"].current_rate_bps_h == pytest.approx(1.0)

    snap3 = feed.poll_snapshot(now_s=now_s + 400)
    assert snap3["SOL"]["BINANCE"].interval_h == 8
    assert snap3["SOL"]["BINANCE"].current_rate_bps_h == pytest.approx(1.0)


def test_binance_non_ascii_symbol_parsing_and_rest_encoding() -> None:
    now_s = 1_800_000_000
    raw_sym = "币安人生USDT"
    expected_iid = "币安人生USDT-PERP.BINANCE"
    assert binance_instrument_id(raw_sym) == expected_iid
    assert binance_raw_symbol(expected_iid) == raw_sym

    ex_info = {
        "symbols": [
            {
                "symbol": raw_sym,
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "baseAsset": "币安人生",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.0001"},
                    {"filterType": "LOT_SIZE", "stepSize": "1", "minQty": "1"},
                    {"filterType": "MIN_NOTIONAL", "notional": "5"},
                ],
            }
        ]
    }
    parsed = parse_binance_exchange_info(ex_info)
    assert raw_sym in parsed and parsed[raw_sym][0].instrument_id == expected_iid

    seen_urls: list[str] = []
    encoded_q = urllib.parse.quote(raw_sym, safe="")

    def fake_http(url: str, body: dict | None = None):
        seen_urls.append(url)
        if "/fapi/v1/exchangeInfo" in url:
            return ex_info
        if "/fapi/v1/ticker/24hr" in url:
            return [{"symbol": raw_sym, "lastPrice": "0.15", "quoteVolume": "8000000"}]
        if "/fapi/v1/ticker/bookTicker" in url:
            return [{"symbol": raw_sym, "bidPrice": "0.1499", "bidQty": "100", "askPrice": "0.1501", "askQty": "100"}]
        if "/fapi/v1/premiumIndex" in url:
            return [{"symbol": raw_sym, "markPrice": "0.15", "lastFundingRate": "0.0001", "nextFundingTime": str((now_s + 3600) * 1000)}]
        if "/fapi/v1/fundingInfo" in url:
            return [{"symbol": raw_sym, "fundingIntervalHours": 4}]
        if "/fapi/v1/fundingRate" in url:
            return [{"symbol": raw_sym, "fundingTime": (now_s - 4 * HOUR) * 1000, "fundingRate": "0.0002"}]
        if "/fapi/v1/klines" in url:
            return [
                [(now_s - 2 * HOUR) * 1000, "0.14", "0.15", "0.13", "0.145", "1000", (now_s - HOUR) * 1000 - 1, "145"],
                [(now_s - HOUR) * 1000, "0.145", "0.16", "0.14", "0.15", "2000", now_s * 1000 - 1, "300"],
            ]
        if "/fapi/v1/openInterest" in url:
            return {"symbol": raw_sym, "openInterest": "70000000"}
        raise AssertionError(f"unexpected url {url}")

    feed = PublicCarryFeed(venues=("BINANCE",), http_get=fake_http)
    snap = feed.poll_snapshot(now_s=now_s)
    assert "币安人生" in snap and snap["币安人生"]["BINANCE"].oi_usd == pytest.approx(70_000_000.0 * 0.15)
    # Trigger _fetch_leg_detail_uncached explicitly for non-ASCII REST detail encoding
    enriched, _ = feed._fetch_leg_detail_uncached(snap["币安人生"]["BINANCE"], now_s)
    assert enriched.vol1h_usd == pytest.approx(300.0)
    for ep in ("fundingRate", "klines", "openInterest"):
        matched = [u for u in seen_urls if f"/fapi/v1/{ep}" in u]
        assert matched and all(f"symbol={encoded_q}" in u for u in matched)


def test_binance_klines_selects_completed_1h_bars_relative_to_now_s() -> None:
    # 15 minutes into current hour: bar 4 is open (closeTime > now_s * 1000)
    now_s = 1_800_000_900
    base_hour_ms = 1_800_000_000 * 1000
    kline_urls: list[str] = []

    def fake_http(url: str, body: dict | None = None):
        if "/fapi/v1/fundingRate" in url:
            return []
        if "/fapi/v1/klines" in url:
            kline_urls.append(url)
            return [
                [base_hour_ms - 3 * HOUR * 1000, "59000", "59500", "58900", "59200", "5000", base_hour_ms - 2 * HOUR * 1000 - 1, "296000000"],
                [base_hour_ms - 2 * HOUR * 1000, "59200", "59900", "59100", "59800", "6000", base_hour_ms - HOUR * 1000 - 1, "358800000"],
                [base_hour_ms - HOUR * 1000, "59800", "59950", "59400", "59500", "7000", base_hour_ms - 1, "417900000"],
                [base_hour_ms, "59500", "59600", "59000", "59100", "1100", base_hour_ms + HOUR * 1000 - 1, "65000000"],
            ]
        raise AssertionError(f"unexpected url {url}")

    feed = PublicCarryFeed(venues=("BINANCE",), http_get=fake_http)
    leg = LegMarketInfo(
        venue="BINANCE", symbol="BTC", raw_symbol="BTCUSDT", instrument_id="BTCUSDT-PERP.BINANCE",
        asset_class="CRYPTO", interval_h=8, next_settle_ts=now_s + 3600, r8_bps_h=None, r24_bps_h=None,
        current_rate_bps_h=0.5, mark_price=59100.0, prev_1h_price=None, bid=59099.0, ask=59101.0,
        vol24_usd=1e10, vol1h_usd=None, fetched_ts=now_s,
    )
    enriched, _ = feed._fetch_leg_detail_uncached(leg, now_s)
    assert any("limit=4" in u for u in kline_urls)
    assert enriched.vol1h_usd == pytest.approx(417_900_000.0)
    assert enriched.prev_1h_price == pytest.approx(59800.0)


def test_binance_http_418_retry_after_shared_cooldown_preserves_other_venues() -> None:
    now_s = 1_800_000_000
    ex_info = {
        "symbols": [
            {
                "symbol": "BTCUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                ],
            }
        ]
    }
    bn_urls: list[str] = []
    ban_next_oi = [True]

    def fake_http(url: str, body: dict | None = None):
        if "hyperliquid.xyz" in url:
            if (body or {}).get("dex") == "xyz":
                return [{"universe": []}, []]
            rt = (body or {}).get("type")
            if rt == "perpsAtOpenInterestCap":
                return []
            if rt == "metaAndAssetCtxs":
                return [{"universe": [{"name": "BTC"}]}, [{"markPx": "60000", "midPx": "60000", "funding": "0.0001", "dayNtlVlm": "50000000"}]]
            if rt == "fundingHistory":
                return [{"time": (now_s - HOUR) * 1000, "fundingRate": "0.0001"}]
            return [{"t": (now_s - 2 * HOUR) * 1000, "c": "60000", "v": "10"}, {"t": (now_s - HOUR) * 1000, "c": "60000", "v": "10"}]
        if "fapi.binance.com" in url:
            bn_urls.append(url)
            if "/fapi/v1/exchangeInfo" in url:
                return ex_info
            if "/fapi/v1/ticker/24hr" in url:
                return [{"symbol": "BTCUSDT", "lastPrice": "60000", "quoteVolume": "90000000"}]
            if "/fapi/v1/ticker/bookTicker" in url:
                return [{"symbol": "BTCUSDT", "bidPrice": "59999", "bidQty": "2", "askPrice": "60001", "askQty": "2"}]
            if "/fapi/v1/premiumIndex" in url:
                return [{"symbol": "BTCUSDT", "markPrice": "60000", "lastFundingRate": "0.0001", "nextFundingTime": str((now_s + 3600) * 1000)}]
            if "/fapi/v1/fundingInfo" in url:
                return []
            if "/fapi/v1/fundingRate" in url:
                return [{"symbol": "BTCUSDT", "fundingTime": (now_s - 8 * HOUR) * 1000, "fundingRate": "0.0001"}]
            if "/fapi/v1/klines" in url:
                return [
                    [(now_s - 2 * HOUR) * 1000, "60000", "60000", "60000", "60000", "10", (now_s - HOUR) * 1000 - 1, "600000"],
                    [(now_s - HOUR) * 1000, "60000", "60000", "60000", "60000", "10", now_s * 1000 - 1, "600000"],
                ]
            if "/fapi/v1/openInterest" in url:
                if ban_next_oi[0]:
                    ban_next_oi[0] = False
                    raise urllib.error.HTTPError(
                        url,
                        418,
                        "I'm a teapot",
                        {"Retry-After": "600"},
                        io.BytesIO(b""),
                    )
                return {"symbol": "BTCUSDT", "openInterest": "100000"}
        raise AssertionError(f"unexpected url {url}")

    feed = PublicCarryFeed(venues=("HL", "BINANCE"), http_get=fake_http, monotonic=lambda: 100.0)
    snap1 = feed.poll_snapshot(now_s=now_s)
    assert "HL" in snap1["BTC"] and "BINANCE" in snap1["BTC"]
    assert snap1["BTC"]["BINANCE"].oi_usd is None

    # During 600s Retry-After cooldown (+60s, +121s, +599s), zero Binance REST calls (metadata, bulk, detail, OI) are sent
    for delta in (60, 121, 599):
        bn_urls.clear()
        snap_cd = feed.poll_snapshot(now_s=now_s + delta)
        assert bn_urls == []
        assert feed.last_venue_errors == {"BINANCE": f"rate_limit_cooldown_until:{now_s + 600}"}
        assert "HL" in snap_cd["BTC"] and "BINANCE" not in snap_cd["BTC"]

    # After cooldown expires (+600s), Binance resumes cleanly
    bn_urls.clear()
    snap_ok = feed.poll_snapshot(now_s=now_s + 600)
    assert feed.last_venue_errors == {}
    assert bn_urls != []
    assert snap_ok["BTC"]["BINANCE"].oi_usd == pytest.approx(100_000.0 * 60000.0)


def test_binance_withdrawn_ask_blocks_emergency_close_market_buy_until_bbo_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "carry-paper-bn-em.toml"
    cfg_path.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'mode = "paper"',
                'environment = "mainnet"',
                f'state_path = "{(tmp_path / "em_close.sqlite3").as_posix()}"',
                'venues = ["HL", "BINANCE"]',
                "[policy]",
                'route_scope = "ALL"',
            ]
        ),
        encoding="utf-8",
    )
    bn_plan = load_carry_plan(cfg_path)
    now_s = 1_800_000_000
    clock = [float(now_s + 2)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    led = CarryLedger(bn_plan.state_path, bn_plan.fingerprint(), ledger_domain="paper")
    strat = _create_carry_strategy(bn_plan, led, mode="paper")
    monkeypatch.setattr(
        type(strat),
        "log",
        property(lambda _s: SimpleNamespace(info=lambda _m: None, warning=lambda _m: None, error=lambda _m: None, debug=lambda _m: None)),
    )
    try:
        iid_hl = "BTC-USD-PERP.HYPERLIQUID"
        iid_bn = "BTCUSDT-PERP.BINANCE"
        nt_iid_bn = InstrumentId.from_str(iid_bn)
        spec_hl = InstrumentSpec(iid_hl, "HL", size_increment=D("0.001"), price_increment=D("0.1"))
        spec_bn = InstrumentSpec(iid_bn, "BINANCE", size_increment=D("0.001"), price_increment=D("0.1"))
        specs = {iid_hl: spec_hl, iid_bn: spec_bn}
        assert strat.paper_gateway is not None
        strat.paper_gateway.register_spec(spec_hl)
        strat.paper_gateway.register_spec(spec_bn)

        pid = "BTC-BN-EM-1"
        qty = D("0.01")
        led.create_position(
            position_id=pid,
            symbol="BTC",
            long_venue="HL",
            short_venue="BINANCE",
            iid_long=iid_hl,
            iid_short=iid_bn,
            opened_ts=now_s - 600,
            entry_l=60000.0,
            entry_s=60000.0,
            entry_basis_bps=0.0,
            target_base_qty=qty,
        )
        led.update_position_status(pid, status="OPEN", ts_s=now_s - 600, long_base_qty=qty, short_base_qty=qty)

        # Valid two-sided WS BBOs at T, then Binance ask withdraws (ask_size=0) at T + 1
        strat._ingest_quote(iid_hl, 59999.0, 60001.0, now_s * 1_000_000_000)
        q_open = QuoteTick(
            nt_iid_bn,
            Price.from_str("59999.0"),
            Price.from_str("60001.0"),
            Quantity.from_str("10.000"),
            Quantity.from_str("10.000"),
            now_s * 1_000_000_000,
            now_s * 1_000_000_000,
        )
        strat.on_quote(q_open)
        assert strat.paper_gateway.quotes[iid_bn] == (
            D(str(float(q_open.bid_price))),
            D(str(float(q_open.ask_price))),
        )

        strat.on_quote(
            QuoteTick(
                nt_iid_bn,
                Price.from_str("59999.0"),
                Price.from_str("60001.0"),
                Quantity.from_str("10.000"),
                Quantity.from_str("0.000"),
                (now_s + 1) * 1_000_000_000,
                (now_s + 1) * 1_000_000_000,
            )
        )
        assert iid_bn not in strat.live_quotes
        assert iid_bn not in strat.paper_gateway.quotes
        assert iid_bn not in strat.paper_gateway.mids

        # Emergency close: HL closes cleanly, evicted Binance ask REJECTS (0 filled) instead of synthetic fallback at Decimal("1")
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
        bn_rejected = [o for o in em_orders if o["role"] == "EMERGENCY_CLOSE_SHORT"]
        assert len(bn_rejected) == 1
        assert bn_rejected[0]["status"] == "REJECTED"
        assert D(bn_rejected[0]["filled_base_qty"]) == D("0")
        assert not any(
            o["instrument_id"] == iid_bn and D(o["filled_base_qty"]) > D("0")
            for o in strat.paper_gateway.orders.values()
        )

        # Restore valid Binance BBO past 2s backoff -> emergency close retries and fills at ask=60002
        clock[0] = float(now_s + 5)
        strat.on_quote(
            QuoteTick(
                nt_iid_bn,
                Price.from_str("60000.0"),
                Price.from_str("60002.0"),
                Quantity.from_str("10.000"),
                Quantity.from_str("10.000"),
                (now_s + 5) * 1_000_000_000,
                (now_s + 5) * 1_000_000_000,
            )
        )
        assert strat.live_quotes[iid_bn] == (60000.0, 60002.0)

        strat.controller.poll_active_orders(live_mids=strat.live_mids, now_s=now_s + 5, live_quotes=strat.live_quotes)
        assert pid not in led.active_positions()
        assert pid not in strat.controller._active_emergency_closes
        closed_row = dict(led.conn.execute("SELECT * FROM positions WHERE position_id=?", (pid,)).fetchone())
        assert closed_row["status"] == "CLOSED"
        assert D(closed_row["long_base_qty"]) == D("0") and D(closed_row["short_base_qty"]) == D("0")
        bn_orders = [
            dict(r)
            for r in led.conn.execute(
                "SELECT * FROM orders WHERE position_id=? AND role='EMERGENCY_CLOSE_SHORT' ORDER BY rowid ASC",
                (pid,),
            ).fetchall()
        ]
        assert [o["status"] for o in bn_orders] == ["REJECTED", "FILLED"]
        assert D(bn_orders[1]["filled_base_qty"]) == qty
        assert D(bn_orders[1]["price"]) == D("60002")
    finally:
        led.close()


def test_binance_rest_zero_ask_evicts_previously_rest_seeded_quote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg_path = tmp_path / "carry-paper-rest-evict.toml"
    cfg_path.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'mode = "paper"',
                'environment = "mainnet"',
                f'state_path = "{(tmp_path / "rest_evict.sqlite3").as_posix()}"',
                'venues = ["HL", "BINANCE"]',
                "[policy]",
                'route_scope = "ALL"',
            ]
        ),
        encoding="utf-8",
    )
    bn_plan = load_carry_plan(cfg_path)
    now_s = 1_800_000_000
    clock = [float(now_s)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    ex_info = {
        "symbols": [
            {
                "symbol": "BTCUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                ],
            }
        ]
    }
    t24 = [{"symbol": "BTCUSDT", "lastPrice": "100.0", "quoteVolume": "5000000"}]
    pi = [{"symbol": "BTCUSDT", "markPrice": "100.0", "lastFundingRate": "0.0001"}]

    led = CarryLedger(bn_plan.state_path, bn_plan.fingerprint(), ledger_domain="paper")
    strat = _create_carry_strategy(bn_plan, led, mode="paper")
    try:
        iid = "BTCUSDT-PERP.BINANCE"
        nt_iid = InstrumentId.from_str(iid)
        assert strat.paper_gateway is not None
        spec_bn = InstrumentSpec(iid, "BINANCE", size_increment=D("0.001"), price_increment=D("0.1"))
        strat.paper_gateway.register_spec(spec_bn)

        # 1. Valid two-sided REST snapshot seeds PaperVenueGateway 99/101
        bt_valid = [{"symbol": "BTCUSDT", "bidPrice": "99.0", "bidQty": "5", "askPrice": "101.0", "askQty": "4"}]
        snap1 = parse_binance_snapshots(ex_info, t24, bt_valid, pi, [], now_s=now_s)
        strat.snapshot = {"BTC": {"BINANCE": snap1["BTC"]}}
        strat._overlay_fresh_quotes(clock[0])
        assert strat.paper_gateway.quotes[iid] == (D("99.0"), D("101.0"))
        assert strat.live_mids[iid] == 100.0

        # 2. Newer REST snapshot reports askQty=0 -> must evict old 99/101 REST quote from strategy & PaperVenueGateway
        clock[0] = float(now_s + 60)
        bt_zero_ask = [{"symbol": "BTCUSDT", "bidPrice": "99.0", "bidQty": "5", "askPrice": "101.0", "askQty": "0"}]
        snap2 = parse_binance_snapshots(ex_info, t24, bt_zero_ask, pi, [], now_s=now_s + 60)
        assert snap2["BTC"].bid == 99.0 and snap2["BTC"].ask == 0.0
        strat.snapshot = {"BTC": {"BINANCE": snap2["BTC"]}}
        strat._overlay_fresh_quotes(clock[0])

        assert iid not in strat.live_quotes
        assert iid not in strat.live_mids
        assert iid not in strat.live_mid_ts
        assert iid not in strat.paper_gateway.quotes
        assert iid not in strat.paper_gateway.mids

        ioc_ack = strat.paper_gateway.submit_limit(
            client_order_id="ioc-rest-evicted",
            venue="BINANCE",
            instrument_id=iid,
            side="BUY",
            qty_contracts=D("0.1"),
            price=D("101.0"),
            post_only=False,
            ioc=True,
            reduce_only=False,
        )
        assert ioc_ack.status == "CANCELED" and ioc_ack.reason == "ioc_unfilled"
        assert ioc_ack.filled_base_qty == D("0")

        mkt_ack = strat.paper_gateway.submit_market(
            client_order_id="mkt-rest-evicted",
            venue="BINANCE",
            instrument_id=iid,
            side="BUY",
            qty_contracts=D("0.1"),
            reduce_only=True,
        )
        assert mkt_ack.status == "REJECTED" and mkt_ack.reason == "quote_evicted"
        assert mkt_ack.filled_base_qty == D("0")

        # 3. Stale invalid REST snapshot cannot evict a newer valid WS quote
        clock[0] = float(now_s + 62)
        strat.on_quote(
            QuoteTick(
                nt_iid,
                Price.from_str("99.5"),
                Price.from_str("100.5"),
                Quantity.from_str("3.000"),
                Quantity.from_str("3.000"),
                (now_s + 62) * 1_000_000_000,
                (now_s + 62) * 1_000_000_000,
            )
        )
        assert strat.paper_gateway.quotes[iid] == (D("99.5"), D("100.5"))
    finally:
        led.close()


def test_binance_http_418_delayed_receipt_sets_cooldown_from_receipt_time() -> None:
    now_s = 1_800_000_000
    mono = [1000.0]
    ex_info = {
        "symbols": [
            {
                "symbol": "BTCUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                ],
            }
        ]
    }
    bn_urls: list[str] = []
    ban_next_oi = [True]

    def fake_http(url: str, body: dict | None = None):
        if "hyperliquid.xyz" in url:
            if (body or {}).get("dex") == "xyz":
                return [{"universe": []}, []]
            rt = (body or {}).get("type")
            if rt == "perpsAtOpenInterestCap":
                return []
            if rt == "metaAndAssetCtxs":
                return [{"universe": [{"name": "BTC"}]}, [{"markPx": "60000", "midPx": "60000", "funding": "0.0001", "dayNtlVlm": "50000000"}]]
            if rt == "fundingHistory":
                return [{"time": (now_s - HOUR) * 1000, "fundingRate": "0.0001"}]
            return [{"t": (now_s - 2 * HOUR) * 1000, "c": "60000", "v": "10"}, {"t": (now_s - HOUR) * 1000, "c": "60000", "v": "10"}]
        if "fapi.binance.com" in url:
            bn_urls.append(url)
            if "/fapi/v1/exchangeInfo" in url:
                return ex_info
            if "/fapi/v1/ticker/24hr" in url:
                return [{"symbol": "BTCUSDT", "lastPrice": "60000", "quoteVolume": "90000000"}]
            if "/fapi/v1/ticker/bookTicker" in url:
                return [{"symbol": "BTCUSDT", "bidPrice": "59999", "bidQty": "2", "askPrice": "60001", "askQty": "2"}]
            if "/fapi/v1/premiumIndex" in url:
                return [{"symbol": "BTCUSDT", "markPrice": "60000", "lastFundingRate": "0.0001", "nextFundingTime": str((now_s + 3600) * 1000)}]
            if "/fapi/v1/fundingInfo" in url:
                return []
            if "/fapi/v1/fundingRate" in url:
                return [{"symbol": "BTCUSDT", "fundingTime": (now_s - 8 * HOUR) * 1000, "fundingRate": "0.0001"}]
            if "/fapi/v1/klines" in url:
                return [
                    [(now_s - 2 * HOUR) * 1000, "60000", "60000", "60000", "60000", "10", (now_s - HOUR) * 1000 - 1, "600000"],
                    [(now_s - HOUR) * 1000, "60000", "60000", "60000", "60000", "10", now_s * 1000 - 1, "600000"],
                ]
            if "/fapi/v1/openInterest" in url:
                if ban_next_oi[0]:
                    ban_next_oi[0] = False
                    # Simulate 10s wall-clock elapsed inside poll before HTTP 418 arrives
                    mono[0] += 10.0
                    raise urllib.error.HTTPError(
                        url,
                        418,
                        "I'm a teapot",
                        {"Retry-After": "600"},
                        io.BytesIO(b""),
                    )
                return {"symbol": "BTCUSDT", "openInterest": "100000"}
        raise AssertionError(f"unexpected url {url}")

    feed = PublicCarryFeed(venues=("HL", "BINANCE"), http_get=fake_http, monotonic=lambda: mono[0])
    snap1 = feed.poll_snapshot(now_s=now_s)
    assert "HL" in snap1["BTC"] and "BINANCE" in snap1["BTC"]

    # At poll_start + 600s and +609s, cooldown anchored to receipt_ts (now_s + 10) must STILL block until now_s + 610
    for delta in (600, 609):
        mono[0] = 1000.0 + delta
        bn_urls.clear()
        snap_cd = feed.poll_snapshot(now_s=now_s + delta)
        assert bn_urls == []
        assert feed.last_venue_errors == {"BINANCE": f"rate_limit_cooldown_until:{now_s + 610}"}
        assert "HL" in snap_cd["BTC"] and "BINANCE" not in snap_cd["BTC"]

    # After receipt + 600s (now_s + 610), Binance resumes cleanly
    mono[0] = 1610.0
    bn_urls.clear()
    snap_ok = feed.poll_snapshot(now_s=now_s + 610)
    assert feed.last_venue_errors == {}
    assert bn_urls != []
    assert snap_ok["BTC"]["BINANCE"].oi_usd == pytest.approx(100_000.0 * 60000.0)


def test_carry_paper_7v_config_and_baseline_fingerprints(capsys: pytest.CaptureFixture[str]) -> None:
    cfg_7v = REPO_ROOT / "config" / "carry-paper-7v.toml"
    plan_7v = load_carry_plan(cfg_7v)
    assert plan_7v.venues == ("HL", "LIGHTER", "OKX", "BYBIT", "BITGET", "BINANCE", "GATE")
    assert plan_7v.mode == "paper"
    assert plan_7v.environment == "mainnet"
    assert plan_7v.state_path.name == "paper-7v.sqlite3"
    assert plan_7v.runtime.record_dir is not None and plan_7v.runtime.record_dir.name == "tape-paper-7v"
    assert plan_7v.policy.min_oi_usd == D("500000")
    assert set(dict(plan_7v.policy.maker_fee_bps_by_venue)) == set(plan_7v.venues)
    assert set(dict(plan_7v.policy.taker_fee_bps_by_venue)) == set(plan_7v.venues)

    assert carry_cli_main(["--config", str(cfg_7v), "--dry-run"]) == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["action"] == "dry_run"
    assert dry_out["plan"]["venues"] == ["HL", "LIGHTER", "OKX", "BYBIT", "BITGET", "BINANCE", "GATE"]
    assert dry_out["plan"]["policy"]["min_oi_usd"] == "500000"

    if os.name != "nt":
        paper_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
        live_plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
        bg_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-bitget.toml")
        assert (
            replace(paper_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper.sqlite3")).fingerprint()
            == "8a000727ac1d0ca2f466ac61c3237c20837bfe2557490b02cffa9542427b7481"
        )
        assert (
            replace(live_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/live.sqlite3")).fingerprint()
            == "293a9533d390c6bd481e913e433ad0aad2fb6be44f8731b4fc611619551ed522"
        )
        assert (
            replace(bg_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper-bitget.sqlite3")).fingerprint()
            == "f704411754bd2e38351f0611b30b37add00aadb1d84280ad3359072ccabc8a84"
        )


def test_binance_oi_priority_queue_tiered_ttl_and_zero_false_kills() -> None:
    now_s = 1_800_000_000
    all_syms = ["PRIO", "DETA", "DETB", "PRED", "ZVOL1", "ZVOL2", "ZVOL3", "BNONLY1", "BNONLY2", "LOWVOL"]
    vols = {
        "PRIO": 1_000_000,
        "DETA": 2_000_000,
        "DETB": 8_000_000,
        "PRED": 3_000_000,
        "ZVOL1": 80_000_000,
        "ZVOL2": 70_000_000,
        "ZVOL3": 60_000_000,
        "BNONLY1": 90_000_000,
        "BNONLY2": 85_000_000,
        "LOWVOL": 100_000,
    }
    ex_info = {
        "symbols": [
            {
                "symbol": f"{s}USDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.01", "minQty": "0.01"},
                ],
            }
            for s in all_syms
        ]
    }
    bn_rates = {
        "PRIO": "0.0001",
        "DETA": "-0.0009",
        "DETB": "-0.0004",
        "PRED": "0.0008",
        "ZVOL1": "0.0001",
        "ZVOL2": "0.0001",
        "ZVOL3": "0.0001",
        "BNONLY1": "0.0008",
        "BNONLY2": "0.0008",
        "LOWVOL": "0.0010",
    }
    oi_calls: list[str] = []
    fail_oi_syms: set[str] = set()

    def fake_http(url: str, body: dict | None = None, *, headers: dict[str, str] | None = None):
        if "hyperliquid.xyz" in url:
            if (body or {}).get("dex") == "xyz":
                return [{"universe": []}, []]
            rt = (body or {}).get("type")
            if rt == "perpsAtOpenInterestCap":
                return []
            if rt == "metaAndAssetCtxs":
                hl_syms = ["DETA", "DETB", "ZVOL1", "ZVOL2", "ZVOL3", "LOWVOL"]
                return [
                    {"universe": [{"name": s} for s in hl_syms]},
                    [
                        {
                            "markPx": "10.0",
                            "midPx": "10.0",
                            "oraclePx": "10.0",
                            "funding": ("0.00001" if s not in ("DETA", "DETB") else ("0.00002" if s == "DETA" else "0.0")),
                            "dayNtlVlm": str(vols[s]),
                            "openInterest": "200000",
                        }
                        for s in hl_syms
                    ],
                ]
            if rt == "fundingHistory":
                coin = (body or {}).get("req", {}).get("coin") or (body or {}).get("coin")
                rate = "0.00002" if coin == "DETA" else ("0.0" if coin == "DETB" else "0.00001")
                return [{"time": (now_s - k * HOUR) * 1000, "fundingRate": rate} for k in range(1, 25)]
            if rt == "candleSnapshot":
                return [
                    {"t": (now_s - 7200) * 1000, "c": "10", "v": "500"},
                    {"t": (now_s - 3600) * 1000, "c": "10", "v": "500"},
                ]
        if "bitget.com" in url:
            if "contracts" in url:
                return {"code": "00000", "data": [{"symbol": "PREDUSDT", "symbolType": "perpetual", "baseCoin": "PRED", "quoteCoin": "USDT", "symbolStatus": "normal", "sizeMultiplier": "0.01", "minTradeNum": "0.01", "minTradeUSDT": "5", "priceEndStep": "1", "pricePlace": "2", "volumePlace": "2"}]}
            if "tickers" in url:
                return {"code": "00000", "data": [{"symbol": "PREDUSDT", "bidPr": "9.99", "askPr": "10.01", "lastPr": "10.0", "markPrice": "10.0", "usdtVolume": "3000000", "holdingAmount": "200000", "fundingRate": "0.00016", "nextFundingTime": str((now_s + 3600) * 1000)}]}
            if "current-fund-rate" in url:
                return {"code": "00000", "data": [{"symbol": "PREDUSDT", "fundingRate": "0.00016", "fundingRateInterval": "8", "nextUpdate": str((now_s + 3600) * 1000)}]}
            if "history-fund-rate" in url:
                return {"code": "00000", "data": [{"fundingTime": str((now_s - (k * 8 + 1) * HOUR) * 1000), "fundingRate": "0.00016"} for k in range(3)]}
            if "candles" in url:
                return {"code": "00000", "data": [[str((now_s - 7200) * 1000), "10", "10", "10", "10", "100", "10000"], [str((now_s - 3600) * 1000), "10", "10", "10", "10", "100", "10000"]]}
        if "gateio.ws" in url:
            if "/contracts" in url:
                return [
                    {
                        "name": f"{s}_USDT",
                        "type": "direct",
                        "in_delisting": False,
                        "quanto_multiplier": "1",
                        "order_size_min": 1,
                        "order_price_round": "0.01",
                        "funding_interval": 28800,
                        "funding_next_apply": now_s + 3600,
                        "funding_rate": "0.0001",
                        "mark_price": "10.0",
                    }
                    for s in ("BNONLY1", "BNONLY2")
                ]
            if "/tickers" in url:
                return [
                    {
                        "contract": f"{s}_USDT",
                        "last": "10.0",
                        "mark_price": "10.0",
                        "highest_bid": "9.99",
                        "lowest_ask": "10.01",
                        "volume_24h_quote": "50000",
                        "total_size": "100000",
                    }
                    for s in ("BNONLY1", "BNONLY2")
                ]
        if "fapi.binance.com" in url:
            if "/fapi/v1/exchangeInfo" in url:
                return ex_info
            if "/fapi/v1/ticker/24hr" in url:
                return [{"symbol": f"{s}USDT", "lastPrice": "10.0", "quoteVolume": str(vols[s])} for s in all_syms]
            if "/fapi/v1/ticker/bookTicker" in url:
                return [{"symbol": f"{s}USDT", "bidPrice": "9.99", "askPrice": "10.01"} for s in all_syms]
            if "/fapi/v1/premiumIndex" in url:
                return [{"symbol": f"{s}USDT", "markPrice": "10.0", "lastFundingRate": bn_rates[s], "nextFundingTime": str((now_s + 3600) * 1000)} for s in all_syms]
            if "/fapi/v1/fundingInfo" in url:
                return []
            if "/fapi/v1/fundingRate" in url:
                qsym = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["symbol"][0]
                return [{"symbol": qsym, "fundingTime": (now_s - (k * 8 + 1) * HOUR) * 1000, "fundingRate": bn_rates[qsym[:-4]]} for k in range(3)]
            if "/fapi/v1/klines" in url:
                return [
                    [(now_s - 7200) * 1000, "10", "10", "10", "10", "500", (now_s - 3600) * 1000 - 1, "5000"],
                    [(now_s - 3600) * 1000, "10", "10", "10", "10", "500", now_s * 1000 - 1, "5000"],
                ]
            if "/fapi/v1/openInterest" in url:
                qsym = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["symbol"][0]
                oi_calls.append(qsym)
                if qsym in fail_oi_syms:
                    raise RuntimeError("transient_oi_error")
                return {"symbol": qsym, "openInterest": "200000"}
        raise AssertionError(f"unexpected url {url}")

    feed = PublicCarryFeed(
        venues=("HL", "BITGET", "GATE", "BINANCE"),
        http_get=fake_http,
        max_detail_refreshes_per_cycle=2,
        detail_max_workers=1,
        max_binance_oi_refreshes_per_cycle=4,
    )
    assert feed._binance_oi_ttl_secs == 900
    assert feed._binance_oi_priority_ttl_secs == 600

    # Cycle 0: PRIO (Tier 0), DETA & DETB (Tier 1, highest carry diffs win over high-vol ZVOL/BNONLY), and PRED (Tier 2)
    snap0 = feed.poll_snapshot(now_s=now_s, priority_symbols={"PRIO"})
    assert set(oi_calls) == {"PRIOUSDT", "DETAUSDT", "DETBUSDT", "PREDUSDT"}
    assert oi_calls[0] == "PRIOUSDT"
    assert oi_calls.index("DETAUSDT") < oi_calls.index("DETBUSDT")
    assert snap0["DETA"]["BINANCE"].oi_usd == pytest.approx(2_000_000.0)
    assert snap0["ZVOL1"]["BINANCE"].oi_usd is None

    # Signal evaluation on Cycle 0 sees zero oi_missing false kills on BINANCE->HL candidates
    pol = replace(
        CarryPolicy(),
        route_scope="ALL",
        min_oi_usd=D("500000"),
        min_entry_basis_bps=D("-50"),
        min_exec_basis_bps=D("-50"),
        taker_fast_entry_basis_bps=D("0"),
    )
    skips: dict[str, int] = {}
    cands = evaluate_entry_candidates(
        snap0,
        open_symbols=set(),
        venue_notional_used={},
        excluded_symbols=set(),
        policy=pol,
        risk=load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml").risk,
        now_s=now_s,
        respect_capacity=False,
        skip_reasons_out=skips,
    )
    assert ("DETA", "BINANCE", "HL") in {(c.symbol, c.long_venue, c.short_venue) for c in cands}

    # Verify high-carry candidates specifically (DETA, DETB, PRED) incur zero oi_missing kills on Cycle 0
    cand_skips: dict[str, int] = {}
    evaluate_entry_candidates(
        {k: snap0[k] for k in ("DETA", "DETB", "PRED")},
        open_symbols=set(),
        venue_notional_used={},
        excluded_symbols=set(),
        policy=pol,
        risk=load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml").risk,
        now_s=now_s,
        respect_capacity=False,
        skip_reasons_out=cand_skips,
    )
    assert cand_skips.get("oi_missing", 0) == 0

    # Cycles 1..2: remaining Tier 3/4 symbols fill in; at +599s high-carry candidates still hit cache
    oi_calls.clear()
    snap1 = feed.poll_snapshot(now_s=now_s + 60, priority_symbols={"PRIO"})
    assert set(oi_calls) == {"ZVOL1USDT", "ZVOL2USDT", "ZVOL3USDT", "BNONLY1USDT"}
    assert snap1["ZVOL1"]["BINANCE"].oi_usd == pytest.approx(2_000_000.0)

    oi_calls.clear()
    snap_cached = feed.poll_snapshot(now_s=now_s + 599, priority_symbols={"PRIO"})
    assert "DETAUSDT" not in oi_calls and "PRIOUSDT" not in oi_calls
    assert snap_cached["DETA"]["BINANCE"].oi_usd == pytest.approx(2_000_000.0)

    # At +600s: Tier 0..2 proactively refresh (600s priority TTL), while ZVOL1..3 remain cached (< 900s).
    # Even if DETA hits a transient error during [600s, 900s), cached OI (<900s) stays populated.
    oi_calls.clear()
    fail_oi_syms.add("DETAUSDT")
    snap_proactive = feed.poll_snapshot(now_s=now_s + 600, priority_symbols={"PRIO"})
    assert set(oi_calls) == {"PRIOUSDT", "DETAUSDT", "DETBUSDT", "PREDUSDT"}
    assert snap_proactive["DETA"]["BINANCE"].oi_usd == pytest.approx(2_000_000.0)
    assert snap_proactive["ZVOL1"]["BINANCE"].oi_usd == pytest.approx(2_000_000.0)

    # At +960s: ZVOL1..3 (cached at +60s -> age 900s) hard-expire & refresh; DETA (still failing) expired at +960s -> None
    oi_calls.clear()
    snap_exp = feed.poll_snapshot(now_s=now_s + 960, priority_symbols={"PRIO"})
    assert set(oi_calls) == {"DETAUSDT", "ZVOL1USDT", "ZVOL2USDT", "ZVOL3USDT"}
    assert snap_exp["DETA"]["BINANCE"].oi_usd is None
    assert snap_exp["ZVOL1"]["BINANCE"].oi_usd == pytest.approx(2_000_000.0)


def test_binance_oi_429_cooldown_bounded_stale_fallback_and_attempt_preservation() -> None:
    now_s = 1_800_000_000
    syms = ["ALPHA", "BETA", "GAMMA", "DELTA"]
    ex_info = {
        "symbols": [
            {
                "symbol": f"{s}USDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.1"},
                    {"filterType": "LOT_SIZE", "stepSize": "0.01", "minQty": "0.01"},
                ],
            }
            for s in syms
        ]
    }
    mark_alpha = ["100.0"]
    oi_calls: list[str] = []
    rl_on_beta = [False]
    rl_detail_on_alpha = [False]

    def fake_http(url: str, body: dict | None = None):
        if "hyperliquid.xyz" in url:
            if (body or {}).get("dex") == "xyz":
                return [{"universe": []}, []]
            rt = (body or {}).get("type")
            if rt == "perpsAtOpenInterestCap":
                return []
            if rt == "metaAndAssetCtxs":
                return [
                    {"universe": [{"name": s} for s in syms]},
                    [{"markPx": "100", "midPx": "100", "funding": "0.0", "dayNtlVlm": "5000000"} for _ in syms],
                ]
            if rt == "fundingHistory":
                return [{"time": (now_s - HOUR) * 1000, "fundingRate": "0.0"}]
            return [{"t": (now_s - 3600) * 1000, "c": "100", "v": "500"}]
        if "/fapi/v1/exchangeInfo" in url:
            return ex_info
        if "/fapi/v1/ticker/24hr" in url:
            return [{"symbol": f"{s}USDT", "lastPrice": "100", "quoteVolume": str(10_000_000 - i * 1_000_000)} for i, s in enumerate(syms)]
        if "/fapi/v1/ticker/bookTicker" in url:
            return [{"symbol": f"{s}USDT", "bidPrice": "99.9", "askPrice": "100.1"} for s in syms]
        if "/fapi/v1/premiumIndex" in url:
            return [
                {"symbol": f"{s}USDT", "markPrice": (mark_alpha[0] if s == "ALPHA" else "100"), "lastFundingRate": "0.0008", "nextFundingTime": str((now_s + 3600) * 1000)}
                for s in syms
            ]
        if "/fapi/v1/fundingInfo" in url:
            return []
        if "/fapi/v1/fundingRate" in url:
            if rl_detail_on_alpha[0]:
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "120"}, io.BytesIO(b""))
            return [{"symbol": "ALPHAUSDT", "fundingTime": (now_s - 8 * HOUR) * 1000, "fundingRate": "0.0008"}]
        if "/fapi/v1/klines" in url:
            return [[(now_s - 3600) * 1000, "100", "100", "100", "100", "50", now_s * 1000 - 1, "5000"]]
        if "/fapi/v1/openInterest" in url:
            qsym = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["symbol"][0]
            oi_calls.append(qsym)
            if qsym == "BETAUSDT" and rl_on_beta[0]:
                raise urllib.error.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "120"}, io.BytesIO(b""))
            return {"symbol": qsym, "openInterest": "1000"}
        raise AssertionError(f"unexpected url {url}")

    feed = PublicCarryFeed(
        venues=("HL", "BINANCE"),
        http_get=fake_http,
        detail_max_workers=1,
        max_binance_oi_refreshes_per_cycle=4,
        binance_oi_ttl_secs=300,
        monotonic=lambda: 100.0,
    )
    # Seed ALPHA, BETA, GAMMA at now_s; hold DELTA uncached via max=3 for round 1
    feed._max_binance_oi_refreshes = 3
    snap0 = feed.poll_snapshot(now_s=now_s, include_details=False)
    assert oi_calls == ["ALPHAUSDT", "BETAUSDT", "GAMMAUSDT"]
    assert snap0["ALPHA"]["BINANCE"].oi_usd == pytest.approx(100_000.0)
    assert snap0["DELTA"]["BINANCE"].oi_usd is None

    # Re-enable max=4; DELTA has last_att=-1 so DELTA goes first at +350s, then ALPHA, then BETA hits 429 & short-circuits GAMMA.
    # Bounded stale fallback (< 2 * 300s = 600s) preserves GAMMA using fresh markPrice, while BETA & GAMMA do NOT advance last_att.
    feed._max_binance_oi_refreshes = 4
    oi_calls.clear()
    rl_on_beta[0] = True
    mark_alpha[0] = "105.0"
    snap_rl = feed.poll_snapshot(now_s=now_s + 350, include_details=False)
    assert oi_calls == ["DELTAUSDT", "ALPHAUSDT", "BETAUSDT"]
    assert snap_rl["DELTA"]["BINANCE"].oi_usd == pytest.approx(100_000.0)
    assert snap_rl["ALPHA"]["BINANCE"].oi_usd == pytest.approx(105_000.0)
    assert snap_rl["BETA"]["BINANCE"].oi_usd == pytest.approx(100_000.0)
    assert snap_rl["GAMMA"]["BINANCE"].oi_usd == pytest.approx(100_000.0)
    assert feed._last_binance_oi_attempt_ts["BETA"] == now_s
    assert feed._last_binance_oi_attempt_ts["GAMMA"] == now_s

    # Same-poll 429 triggered during detail refresh skips OI HTTP requests and applies bounded < 2*TTL fallback
    feed2 = PublicCarryFeed(
        venues=("HL", "BINANCE"),
        http_get=fake_http,
        detail_max_workers=1,
        max_binance_oi_refreshes_per_cycle=4,
        binance_oi_ttl_secs=300,
        monotonic=lambda: 100.0,
    )
    rl_on_beta[0] = False
    mark_alpha[0] = "100.0"
    feed2.poll_snapshot(now_s=now_s, include_details=False)
    oi_calls.clear()
    rl_detail_on_alpha[0] = True
    mark_alpha[0] = "110.0"
    snap_det_rl = feed2.poll_snapshot(now_s=now_s + 400, include_details=True)
    assert oi_calls == []
    assert snap_det_rl["ALPHA"]["BINANCE"].oi_usd == pytest.approx(110_000.0)

    # Beyond 2 * TTL (age=600s) after cooldown clears (Wait >120s cooldown by using age=600s and forcing non-refresh via max=0),
    # bounded stale fallback does NOT retain stale OI even during cooldown
    feed3 = PublicCarryFeed(
        venues=("HL", "BINANCE"),
        http_get=fake_http,
        detail_max_workers=1,
        max_binance_oi_refreshes_per_cycle=4,
        binance_oi_ttl_secs=300,
        monotonic=lambda: 100.0,
    )
    rl_detail_on_alpha[0] = False
    mark_alpha[0] = "100.0"
    feed3.poll_snapshot(now_s=now_s, include_details=False)
    oi_calls.clear()
    # Set cooldown far enough to cover +600s and verify age == 2*TTL does NOT retain stale OI
    feed3._binance_cooldown_until_ts = now_s + 700
    snap_expired = feed3.poll_snapshot(now_s=now_s + 600, include_details=False)
    assert "BINANCE" not in snap_expired["ALPHA"]
    # Also verify directly via _refresh_binance_oi during cooldown when age == 2*TTL -> stays None
    by_sym_exp = {
        "ALPHA": {
            "BINANCE": replace(snap_det_rl["ALPHA"]["BINANCE"], oi_usd=None),
        }
    }
    feed3._refresh_binance_oi(by_sym_exp, ts=now_s + 600, prio=set(), min_24h_vol_usd=500_000.0)
    assert by_sym_exp["ALPHA"]["BINANCE"].oi_usd is None


def test_carry_strategy_wires_oi_priority_carry_threshold(tmp_path: Path) -> None:
    plan_7v = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")
    led = CarryLedger(tmp_path / "p7v.sqlite3", plan_7v.fingerprint(), ledger_domain="paper")
    try:
        strat = _create_carry_strategy(replace(plan_7v, state_path=tmp_path / "p7v.sqlite3"), led, mode="paper")
        assert strat.feed._min_binance_oi_priority_carry_bps_h == pytest.approx(0.35)
        assert strat.feed._binance_oi_ttl_secs == 900
        assert strat.feed._binance_oi_priority_ttl_secs == 600
    finally:
        led.close()

    plan_zero_watch = replace(
        plan_7v,
        state_path=tmp_path / "p7v_zero.sqlite3",
        runtime=replace(plan_7v.runtime, watch_fill_min_carry_bps_h=D("0")),
    )
    led_zero = CarryLedger(plan_zero_watch.state_path, plan_zero_watch.fingerprint(), ledger_domain="paper")
    try:
        strat_zero = _create_carry_strategy(plan_zero_watch, led_zero, mode="paper")
        assert strat_zero.feed._min_binance_oi_priority_carry_bps_h == pytest.approx(0.75)
    finally:
        led_zero.close()


def test_binance_oi_same_pair_tier1_attribution_and_watch_symbols_wiring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_s = 1_800_000_000
    oi_calls: list[str] = []

    def fake_oi_http(url: str, body: dict | None = None):
        if "/fapi/v1/openInterest" in url:
            qsym = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["symbol"][0]
            oi_calls.append(qsym)
            return {"symbol": qsym, "openInterest": "200000"}
        raise AssertionError(f"unexpected url {url}")

    feed = PublicCarryFeed(
        venues=("HL", "BITGET", "BINANCE"),
        http_get=fake_oi_http,
        detail_max_workers=1,
        max_binance_oi_refreshes_per_cycle=1,
    )
    def _oi_leg(
        venue: str,
        symbol: str,
        *,
        raw_symbol: str | None = None,
        instrument_id: str | None = None,
        r8: float | None = 0.1,
        r24: float | None = 0.1,
        cr: float | None = 0.1,
        vol24: float = 5_000_000.0,
        oi_usd: float | None = 2_000_000.0,
    ) -> LegMarketInfo:
        raw = raw_symbol or (f"{symbol}USDT" if venue in ("BINANCE", "BITGET") else symbol)
        iid = instrument_id or (
            f"{raw}-PERP.BINANCE"
            if venue == "BINANCE"
            else (f"{raw}-PERP.BITGET" if venue == "BITGET" else f"{raw}-USD-PERP.HYPERLIQUID")
        )
        return LegMarketInfo(
            venue=venue,
            symbol=symbol,
            raw_symbol=raw,
            instrument_id=iid,
            asset_class="CRYPTO",
            interval_h=8 if venue != "HL" else 1,
            next_settle_ts=now_s + 3600,
            r8_bps_h=r8,
            r24_bps_h=r24,
            current_rate_bps_h=cr,
            mark_price=10.0,
            prev_1h_price=10.0,
            bid=9.99,
            ask=10.01,
            vol24_usd=vol24,
            vol1h_usd=50_000.0,
            fetched_ts=now_s,
            oi_usd=oi_usd,
        )

    # MIXED: BINANCE-HL has full history (r8/r24) with 0.0 spread; BINANCE-BITGET lacks history but has 3.0 live spread.
    # VALID: BINANCE-HL has full history (r8/r24) with 2.0 spread.
    # Under quota=1, VALID (true Tier 1) must beat MIXED (Tier 2).
    by_sym: dict[str, dict[str, LegMarketInfo]] = {
        "MIXED": {
            "BINANCE": _oi_leg("BINANCE", "MIXED", r8=0.1, r24=0.1, cr=0.1, vol24=5_000_000.0, oi_usd=None),
            "HL": _oi_leg("HL", "MIXED", r8=0.1, r24=0.1, cr=0.1, vol24=5_000_000.0, oi_usd=2_000_000.0),
            "BITGET": _oi_leg("BITGET", "MIXED", r8=None, r24=None, cr=3.1, vol24=5_000_000.0, oi_usd=2_000_000.0),
        },
        "VALID": {
            "BINANCE": _oi_leg("BINANCE", "VALID", r8=-1.0, r24=-1.0, cr=-1.0, vol24=1_000_000.0, oi_usd=None),
            "HL": _oi_leg("HL", "VALID", r8=1.0, r24=1.0, cr=1.0, vol24=1_000_000.0, oi_usd=2_000_000.0),
        },
    }
    feed._refresh_binance_oi(by_sym, ts=now_s, prio=set(), min_24h_vol_usd=500_000.0)
    assert oi_calls == ["VALIDUSDT"]
    assert by_sym["VALID"]["BINANCE"].oi_usd is not None
    assert by_sym["MIXED"]["BINANCE"].oi_usd is None

    # Subscribed watch symbol with temporarily compressed spread still refreshes at 600s priority TTL
    # without entering emergency priority_symbols.
    oi_calls.clear()
    feed._binance_oi_cache["COAIUSDT"] = (now_s - 600, 200_000.0)
    watch_sym_map: dict[str, dict[str, LegMarketInfo]] = {
        "COAI": {
            "BINANCE": _oi_leg("BINANCE", "COAI", r8=0.1, r24=0.1, cr=0.1, vol24=5_000_000.0, oi_usd=None),
            "HL": _oi_leg("HL", "COAI", r8=0.15, r24=0.15, cr=0.15, vol24=5_000_000.0, oi_usd=2_000_000.0),
        },
    }
    feed._refresh_binance_oi(watch_sym_map, ts=now_s, prio=set(), watch=set(), min_24h_vol_usd=500_000.0)
    assert oi_calls == []
    feed._refresh_binance_oi(watch_sym_map, ts=now_s, prio=set(), watch={"COAI"}, min_24h_vol_usd=500_000.0)
    assert oi_calls == ["COAIUSDT"]

    # Runtime _on_slow_timer forwards subscribed Binance instrument IDs via watch_instrument_ids
    # even if prior snapshot omitted BINANCE due to cooldown (and separate from priority_symbols).
    plan_7v = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")
    led = CarryLedger(tmp_path / "watch_wire.sqlite3", plan_7v.fingerprint(), ledger_domain="paper")
    try:
        strat = _create_carry_strategy(replace(plan_7v, state_path=tmp_path / "watch_wire.sqlite3"), led, mode="paper")
        monkeypatch.setattr(strat, "_consume_pending_slow_snapshot", lambda: False)
        monkeypatch.setattr(strat, "_consume_pending_accounting_result", lambda: False)
        strat.snapshot = {
            "PEPE": {
                "HL": _oi_leg("HL", "PEPE", raw_symbol="kPEPE", instrument_id="kPEPE-USD-PERP.HYPERLIQUID"),
            },
        }
        strat.subs._subscribed.update({"1000PEPEUSDT-PERP.BINANCE", "kPEPE-USD-PERP.HYPERLIQUID"})
        captured_calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            strat.feed,
            "poll_snapshot",
            lambda **kw: (captured_calls.append(kw), {})[1],
        )
        strat._on_slow_timer(None)
        _wait_until(lambda: len(captured_calls) == 1)
        assert captured_calls[0]["priority_symbols"] == set()
        assert captured_calls[0]["watch_instrument_ids"] == {"1000PEPEUSDT-PERP.BINANCE"}
    finally:
        strat.close_slow_poller(wait=True)
        strat.close_external_gateways()
        led.close()

    # Also verify watch_instrument_ids matches incoming BINANCE leg directly inside _refresh_binance_oi
    oi_calls.clear()
    feed._binance_oi_cache["1000PEPEUSDT"] = (now_s - 600, 200_000.0)
    pepe_map: dict[str, dict[str, LegMarketInfo]] = {
        "PEPE": {
            "BINANCE": _oi_leg(
                "BINANCE",
                "PEPE",
                raw_symbol="1000PEPEUSDT",
                instrument_id="1000PEPEUSDT-PERP.BINANCE",
                r8=0.1,
                r24=0.1,
                cr=0.1,
                vol24=5_000_000.0,
                oi_usd=None,
            ),
            "HL": _oi_leg("HL", "PEPE", raw_symbol="kPEPE", r8=0.15, r24=0.15, cr=0.15, vol24=5_000_000.0, oi_usd=2_000_000.0),
        }
    }
    feed._refresh_binance_oi(
        pepe_map,
        ts=now_s,
        prio=set(),
        watch_iids={"1000PEPEUSDT-PERP.BINANCE"},
        min_24h_vol_usd=500_000.0,
    )
    assert oi_calls == ["1000PEPEUSDT"]


def test_live_exec_engine_config_bounded_inflight_checks_in_live_only() -> None:
    live_cfg = _live_exec_engine_config("live")
    assert live_cfg.reconciliation is True
    assert live_cfg.reconciliation_lookback_mins == 60
    assert live_cfg.generate_missing_orders is True
    assert live_cfg.inflight_check_interval_ms == 2000
    assert live_cfg.inflight_check_threshold_ms == 5000
    assert live_cfg.inflight_check_retries == 5

    ro_cfg = _live_exec_engine_config("readonly")
    assert ro_cfg.reconciliation is True
    assert ro_cfg.generate_missing_orders is True
    assert ro_cfg.inflight_check_interval_ms == 0

    paper_cfg = _live_exec_engine_config("paper")
    assert paper_cfg.reconciliation is False
    assert paper_cfg.generate_missing_orders is False
    assert paper_cfg.inflight_check_interval_ms == 0


def test_specs_from_cache_preserves_binance_close_only_when_metadata_stale(tmp_path: Path) -> None:
    cfg_path = tmp_path / "paper_stale_specs.toml"
    cfg_path.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'mode = "paper"',
                'environment = "mainnet"',
                f'state_path = "{(tmp_path / "stale_specs.sqlite3").as_posix()}"',
                'venues = ["HL", "BINANCE"]',
                "[policy]",
                'route_scope = "ALL"',
            ]
        ),
        encoding="utf-8",
    )
    plan = load_carry_plan(cfg_path)
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    try:
        strat = _create_carry_strategy(plan, led, mode="paper")
        bn_iid = "BTCUSDT-PERP.BINANCE"
        bn_inst = CryptoPerpetual(
            instrument_id=InstrumentId.from_str(bn_iid),
            raw_symbol=Symbol("BTCUSDT"),
            base_currency=Currency.from_str("BTC"),
            quote_currency=Currency.from_str("USDT"),
            settlement_currency=Currency.from_str("USDT"),
            is_inverse=False,
            price_precision=1,
            size_precision=3,
            price_increment=Price.from_str("0.1"),
            size_increment=Quantity.from_str("0.001"),
            min_quantity=Quantity.from_str("0.001"),
            min_notional=Money.from_str("5.0 USDT"),
            ts_event=0,
            ts_init=0,
        )
        strat.feed._binance_specs = {
            "UNCACHEDUSDT-PERP.BINANCE": InstrumentSpec(
                "UNCACHEDUSDT-PERP.BINANCE", "BINANCE", size_increment=D("1"), price_increment=D("1")
            )
        }
        cache_stub = SimpleNamespace(instruments=lambda: [bn_inst])

        # Normal state: close_only=False and uncached feed._binance_specs ignored
        normal_specs = type(strat)._specs_from_cache(
            SimpleNamespace(
                cache=cache_stub,
                feed=strat.feed,
                paper_gateway=None,
                live_mids={},
                _stale_meta_venues=set(),
            )
        )
        assert list(normal_specs.keys()) == [bn_iid]
        assert normal_specs[bn_iid].close_only is False
        assert normal_specs[bn_iid].size_increment == D("0.001")
        assert normal_specs[bn_iid].price_increment == D("0.1")

        # _stale_meta_venues contains BINANCE -> close_only=True with cache increments preserved
        stale_attr_specs = type(strat)._specs_from_cache(
            SimpleNamespace(
                cache=cache_stub,
                feed=strat.feed,
                paper_gateway=None,
                live_mids={},
                _stale_meta_venues={"BINANCE"},
            )
        )
        assert list(stale_attr_specs.keys()) == [bn_iid]
        assert stale_attr_specs[bn_iid].close_only is True
        assert stale_attr_specs[bn_iid].size_increment == D("0.001")
        assert stale_attr_specs[bn_iid].price_increment == D("0.1")

        # feed.stale_metadata_venues() returns BINANCE -> close_only=True
        stale_feed = SimpleNamespace(
            stale_metadata_venues=lambda: {"BINANCE": "expired"},
            _binance_specs=strat.feed._binance_specs,
        )
        stale_feed_specs = type(strat)._specs_from_cache(
            SimpleNamespace(
                cache=cache_stub,
                feed=stale_feed,
                paper_gateway=None,
                live_mids={},
                _stale_meta_venues=set(),
            )
        )
        assert list(stale_feed_specs.keys()) == [bn_iid]
        assert stale_feed_specs[bn_iid].close_only is True
        assert stale_feed_specs[bn_iid].size_increment == D("0.001")
        assert stale_feed_specs[bn_iid].price_increment == D("0.1")
    finally:
        led.close()


def test_binance_can_trade_live_preflight_and_readonly_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = {"BINANCE_API_KEY": "k", "BINANCE_API_SECRET": "s"}
    CarryStartupAccountReader(
        environment="mainnet",
        environ=env,
        http_request=lambda *_a, **_kw: {"canTrade": True},
    ).verify_binance_can_trade()

    with pytest.raises(StartupSnapshotError, match="canTrade=false"):
        CarryStartupAccountReader(
            environment="mainnet",
            environ=env,
            http_request=lambda *_a, **_kw: {"canTrade": False},
        ).verify_binance_can_trade()

    with pytest.raises(StartupSnapshotError, match="invalid account payload"):
        CarryStartupAccountReader(
            environment="mainnet",
            environ=env,
            http_request=lambda *_a, **_kw: [],
        ).verify_binance_can_trade()

    cfg_live = tmp_path / "live_cantrade.toml"
    cfg_live.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'mode = "live"',
                'environment = "mainnet"',
                f'state_path = "{(tmp_path / "live_cantrade.sqlite3").as_posix()}"',
                'venues = ["HL", "BINANCE"]',
            ]
        ),
        encoding="utf-8",
    )
    live_plan = load_carry_plan(cfg_live)
    ro_plan = replace(live_plan, mode="readonly")

    # 1. Live mode halts on canTrade=False before calling fetch_startup_snapshot
    snap_calls: list[str] = []
    led_fail = CarryLedger(tmp_path / "led_cantrade_fail.sqlite3", live_plan.fingerprint(), ledger_domain="live")
    try:
        reader_fail = CarryStartupAccountReader(
            environment="mainnet",
            environ=env,
            http_request=lambda *_a, **_kw: {"canTrade": False},
        )
        monkeypatch.setattr(
            reader_fail,
            "fetch_startup_snapshot",
            lambda *_a, **_kw: (snap_calls.append("called"), VenueAccountSnapshot({}, {}))[1],
        )
        strat_fail = _create_carry_strategy(live_plan, led_fail, mode="live", account_reader=reader_fail)
        monkeypatch.setattr(
            type(strat_fail),
            "log",
            property(lambda _s: SimpleNamespace(info=lambda *_: None, warning=lambda *_: None, error=lambda *_: None, debug=lambda *_: None)),
        )
        strat_fail._reconcile_on_start()
        assert strat_fail.reconciled is False
        halted, halt_reason = led_fail.is_reconcile_halted()
        assert halted is True and str(halt_reason).startswith("binance_preflight_failed:")
        assert snap_calls == []
    finally:
        led_fail.close()

    # 2. Live mode halts on unexpected Exception from verify_binance_can_trade
    led_exc = CarryLedger(tmp_path / "led_cantrade_exc.sqlite3", live_plan.fingerprint(), ledger_domain="live")
    try:
        reader_exc = SimpleNamespace(
            verify_binance_can_trade=lambda: (_ for _ in ()).throw(RuntimeError("boom")),
            fetch_startup_snapshot=lambda *_a, **_kw: VenueAccountSnapshot({}, {}),
        )
        strat_exc = _create_carry_strategy(live_plan, led_exc, mode="live", account_reader=reader_exc)  # type: ignore[arg-type]
        monkeypatch.setattr(
            type(strat_exc),
            "log",
            property(lambda _s: SimpleNamespace(info=lambda *_: None, warning=lambda *_: None, error=lambda *_: None, debug=lambda *_: None)),
        )
        strat_exc._reconcile_on_start()
        assert strat_exc.reconciled is False
        halted, halt_reason = led_exc.is_reconcile_halted()
        assert halted is True and halt_reason == "binance_preflight_failed:RuntimeError"
    finally:
        led_exc.close()

    # 3. Readonly mode does not call verify_binance_can_trade and reconciles cleanly
    verify_calls: list[str] = []
    led_ro = CarryLedger(tmp_path / "led_cantrade_ro.sqlite3", ro_plan.fingerprint(), ledger_domain="live")
    try:
        reader_ro = SimpleNamespace(
            verify_binance_can_trade=lambda: verify_calls.append("called"),
            fetch_startup_snapshot=lambda *_a, **_kw: VenueAccountSnapshot({}, {}),
        )
        strat_ro = _create_carry_strategy(ro_plan, led_ro, mode="readonly", account_reader=reader_ro)  # type: ignore[arg-type]
        monkeypatch.setattr(
            type(strat_ro),
            "log",
            property(lambda _s: SimpleNamespace(info=lambda *_: None, warning=lambda *_: None, error=lambda *_: None, debug=lambda *_: None)),
        )
        strat_ro._reconcile_on_start()
        assert verify_calls == []
        assert strat_ro.reconciled is True
    finally:
        led_ro.close()


def test_carry_strategy_external_order_claims_for_active_native_positions(tmp_path: Path) -> None:
    plan_7v_paper = replace(
        load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml"),
        state_path=tmp_path / "claims_paper.sqlite3",
    )
    plan_7v_live = replace(
        plan_7v_paper,
        mode="live",
        state_path=tmp_path / "claims_live.sqlite3",
    )
    plan_7v_ro = replace(plan_7v_live, mode="readonly")

    # Empty ledger in live mode -> no claims
    led_empty = CarryLedger(plan_7v_live.state_path, plan_7v_live.fingerprint(), ledger_domain="live")
    try:
        strat_empty = _create_carry_strategy(plan_7v_live, led_empty, mode="live")
        assert strat_empty.config.external_order_claims is None
    finally:
        led_empty.close()

    # Populated ledger: native venues claimed (sorted/deduped); BITGET/GATE excluded; malformed skipped
    now_s = 1_800_000_000
    led_live = CarryLedger(tmp_path / "claims_active_live.sqlite3", plan_7v_live.fingerprint(), ledger_domain="live")
    try:
        for pid, sym, lv, sv, iidl, iids in (
            ("P1", "BTC", "HL", "BINANCE", "BTC-USD-PERP.HYPERLIQUID", "BTCUSDT-PERP.BINANCE"),
            ("P2", "ETH", "OKX", "BITGET", "ETH-USDT-SWAP.OKX", "SOLUSDT-PERP.BITGET"),
            ("P3", "SOL", "GATE", "BINANCE", "SOL_USDT-PERP.GATE", "BTCUSDT-PERP.BINANCE"),
            ("P4", "BAD", "HL", "BINANCE", "BAD-NO-VENUE", "BTCUSDT-PERP.BINANCE"),
        ):
            led_live.create_position(
                position_id=pid,
                symbol=sym,
                long_venue=lv,
                short_venue=sv,
                iid_long=iidl,
                iid_short=iids,
                opened_ts=now_s,
                entry_l=100.0,
                entry_s=100.0,
                entry_basis_bps=0.0,
                target_base_qty=D("1"),
            )
        expected_claims = [
            InstrumentId.from_str("BTC-USD-PERP.HYPERLIQUID"),
            InstrumentId.from_str("BTCUSDT-PERP.BINANCE"),
            InstrumentId.from_str("ETH-USDT-SWAP.OKX"),
        ]
        for mode_cur, plan_cur in (("live", plan_7v_live), ("readonly", plan_7v_ro)):
            strat = _create_carry_strategy(
                plan_cur,
                led_live,
                mode=mode_cur,
                environ={"BITGET_API_KEY": "k", "BITGET_API_SECRET": "s", "BITGET_API_PASSPHRASE": "p", "GATE_API_KEY": "k", "GATE_API_SECRET": "s"},
            )
            assert strat.config.external_order_claims == expected_claims
    finally:
        led_live.close()

    # Paper mode with active positions -> no claims
    led_paper = CarryLedger(plan_7v_paper.state_path, plan_7v_paper.fingerprint(), ledger_domain="paper")
    try:
        led_paper.create_position(
            position_id="PP1",
            symbol="BTC",
            long_venue="HL",
            short_venue="BINANCE",
            iid_long="BTC-USD-PERP.HYPERLIQUID",
            iid_short="BTCUSDT-PERP.BINANCE",
            opened_ts=now_s,
            entry_l=100.0,
            entry_s=100.0,
            entry_basis_bps=0.0,
            target_base_qty=D("1"),
        )
        strat_paper = _create_carry_strategy(plan_7v_paper, led_paper, mode="paper")
        assert strat_paper.config.external_order_claims is None
    finally:
        led_paper.close()
