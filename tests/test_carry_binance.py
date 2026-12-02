"""Unit, loopback WebSocket, paper execution, and safety boundary tests for Binance USDT-M (#183)."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal
import gzip
import io
import json
import os
from pathlib import Path
import socket
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable
import urllib.error
import urllib.parse

import pytest
import websockets

from src.carry.account_reader import CarryStartupAccountReader, StartupSnapshotError
from src.carry.binance_public import (
    BINANCE_REST_BASE,
    BINANCE_TESTNET_REST_BASE,
    BINANCE_WS_PUBLIC_MAINNET,
    BINANCE_WS_PUBLIC_TESTNET,
    BinancePublicQuoteFeed,
    binance_instrument_id,
    binance_raw_symbol,
    parse_binance_exchange_info,
)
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


class _LoopbackBinanceWsServer:
    """Thread-hosted local websockets server for deterministic Binance WS integration tests."""

    def __init__(self, on_message: Callable[[Any, str | bytes], Any] | None = None) -> None:
        self.on_message = on_message
        self.received_messages: list[str | bytes] = []
        self.connection_count: int = 0
        self._connections: set[Any] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._server: Any = None
        self._stop_evt: asyncio.Event | None = None
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self.port: int = 0

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="test-bn-ws-loopback", daemon=True)
        self._thread.start()
        assert self._ready.wait(timeout=3.0)

    def stop(self) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed() and self._stop_evt is not None:
            loop.call_soon_threadsafe(self._stop_evt.set)
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def send_json(self, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj, separators=(",", ":"))
        loop = self._loop
        assert loop is not None

        async def _broadcast() -> None:
            for ws in list(self._connections):
                await ws.send(raw)

        asyncio.run_coroutine_threadsafe(_broadcast(), loop).result(timeout=2.0)

    def kick_all(self) -> None:
        loop = self._loop
        assert loop is not None

        async def _close_all() -> None:
            for ws in list(self._connections):
                await ws.close(code=1012, reason="test_restart")

        asyncio.run_coroutine_threadsafe(_close_all(), loop).result(timeout=2.0)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._serve())
        finally:
            loop.close()

    async def _serve(self) -> None:
        self._stop_evt = asyncio.Event()

        async def _handler(ws: Any) -> None:
            self.connection_count += 1
            self._connections.add(ws)
            try:
                async for msg in ws:
                    self.received_messages.append(msg)
                    if self.on_message is not None:
                        res = self.on_message(ws, msg)
                        if asyncio.iscoroutine(res):
                            await res
            except Exception:
                pass
            finally:
                self._connections.discard(ws)

        self._server = await websockets.serve(_handler, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        self._ready.set()
        await self._stop_evt.wait()
        for ws in list(self._connections):
            try:
                await ws.close()
            except Exception:
                pass
        self._server.close()
        await self._server.wait_closed()


def test_binance_config_and_baseline_fingerprint_preservation(tmp_path: Path) -> None:
    assert "BINANCE" in SUPPORTED_VENUES
    assert "BINANCE" in CEX_VENUES

    paper_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    live_plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    bg_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-bitget.toml")

    for p in (paper_plan, live_plan, bg_plan):
        assert "BINANCE" not in dict(p.policy.maker_fee_bps_by_venue)
        assert "BINANCE" not in dict(p.policy.taker_fee_bps_by_venue)

    if os.name != "nt":
        assert (
            replace(paper_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper.sqlite3")).fingerprint()
            == "8a000727ac1d0ca2f466ac61c3237c20837bfe2557490b02cffa9542427b7481"
        )
        assert (
            replace(live_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/live.sqlite3")).fingerprint()
            == "d90851835399132a5d8631b0957970704301853e4c3b146ff5d4497eb274571c"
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
    assert BINANCE_WS_PUBLIC_MAINNET != BINANCE_WS_PUBLIC_TESTNET


def test_binance_public_quote_feed_loopback_ws_dynamic_subs_and_reconnect() -> None:
    sub_requests: list[dict[str, Any]] = []
    fail_next_sub_for: set[str] = {"ETHUSDT"}

    def on_msg(ws: Any, msg: str | bytes) -> Any:
        obj = json.loads(msg)
        sub_requests.append(obj)
        method = obj.get("method")
        req_id = obj.get("id")
        params = obj.get("params", [])
        if method == "SUBSCRIBE" and any(p.startswith("ethusdt@") for p in params) and "ETHUSDT" in fail_next_sub_for:
            fail_next_sub_for.discard("ETHUSDT")
            return ws.send(json.dumps({"error": {"code": 2, "msg": "retryable"}, "id": req_id}))
        return ws.send(json.dumps({"result": None, "id": req_id}))

    srv = _LoopbackBinanceWsServer(on_message=on_msg)
    srv.start()
    feed = BinancePublicQuoteFeed(
        ws_url=srv.url,
        ping_interval_secs=0.2,
        recv_timeout_secs=1.0,
        reconnect_backoffs=(0.05,),
        sub_retry_backoffs=(0.08, 0.15),
    )
    try:
        feed.subscribe("BTCUSDT-PERP.BINANCE")
        feed.start()
        _wait_until(lambda: len(sub_requests) >= 1)
        assert sub_requests[0]["method"] == "SUBSCRIBE"
        assert sub_requests[0]["params"] == ["btcusdt@bookTicker"]

        # Raw bookTicker event + combined stream envelope + crossed invalidation + bad ts dropped
        srv.send_json({"e": "bookTicker", "s": "BTCUSDT", "b": "61000.5", "a": "61001.5", "T": 1700000000123, "E": 1700000000124})
        srv.send_json({"stream": "btcusdt@bookTicker", "data": {"e": "bookTicker", "s": "BTCUSDT", "b": "61002.0", "a": "61003.0", "T": 1700000000200}})
        srv.send_json({"e": "bookTicker", "s": "BTCUSDT", "b": "61005.0", "a": "61004.0", "E": 1700000000300})  # crossed -> invalidation
        srv.send_json({"e": "bookTicker", "s": "BTCUSDT", "b": "61000.0", "a": "61001.0", "E": True})  # bad ts -> dropped
        _wait_until(lambda: len(feed._quote_queue.queue) >= 3)
        quotes = feed.drain_quotes()
        assert quotes == [
            ("BTCUSDT-PERP.BINANCE", 61000.5, 61001.5, 1700000000124 * 1_000_000),
            ("BTCUSDT-PERP.BINANCE", 61002.0, 61003.0, 1700000000200 * 1_000_000),
            ("BTCUSDT-PERP.BINANCE", 0.0, 0.0, 1700000000300 * 1_000_000),
        ]

        # Dynamic subscribe with initial error triggers retry; dynamic unsubscribe sends UNSUBSCRIBE
        prev_reqs = len(sub_requests)
        feed.subscribe("ETHUSDT-PERP.BINANCE")
        _wait_until(lambda: sum(1 for r in sub_requests[prev_reqs:] if r.get("method") == "SUBSCRIBE" and "ethusdt@bookTicker" in r.get("params", [])) >= 2)
        logs = feed.drain_logs()
        assert any(lvl == "WARNING" and "code=2" in msg for lvl, msg in logs)

        feed.unsubscribe("BTCUSDT-PERP.BINANCE")
        _wait_until(lambda: any(r.get("method") == "UNSUBSCRIBE" and r.get("params") == ["btcusdt@bookTicker"] for r in sub_requests))

        # Reconnect replays remaining desired subscription (ETHUSDT only)
        prev_len = len(sub_requests)
        srv.kick_all()
        _wait_until(lambda: srv.connection_count >= 2 and len(sub_requests) > prev_len)
        replayed = {p for r in sub_requests[prev_len:] if r.get("method") == "SUBSCRIBE" for p in r.get("params", [])}
        assert replayed == {"ethusdt@bookTicker"}
    finally:
        feed.stop(timeout=2.0)
        srv.stop()
    assert not feed.alive()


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
    assert build_data_clients(plan) != []
    assert build_data_clients(replace(plan, venues=("BINANCE",))) == []

    now_s = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: float(now_s))

    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    rec = CarryRecorder(rec_dir)
    bn_feed = BinancePublicQuoteFeed(ws_url="ws://127.0.0.1:9")
    strat = _create_carry_strategy(plan, led, mode="paper", recorder=rec, binance_quote_feed=bn_feed)
    monkeypatch.setattr(
        type(strat),
        "log",
        property(lambda _s: SimpleNamespace(info=lambda *_: None, warning=lambda *_: None, error=lambda *_: None, debug=lambda *_: None)),
    )

    spec_hl_sol = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.01"), price_increment=D("0.01"))
    spec_bn_sol = InstrumentSpec("SOLUSDT-PERP.BINANCE", "BINANCE", size_increment=D("0.01"), min_quantity=D("0.01"), min_notional_usd=D("5"), price_increment=D("0.01"))
    strat.feed._binance_specs = {spec_bn_sol.instrument_id: spec_bn_sol}
    assert strat.paper_gateway is not None
    strat.live_mids[spec_bn_sol.instrument_id] = 100.2
    merged_specs = type(strat)._specs_from_cache(
        SimpleNamespace(
            cache=SimpleNamespace(instruments=lambda: []),
            feed=strat.feed,
            paper_gateway=strat.paper_gateway,
            live_mids=strat.live_mids,
        )
    )
    assert merged_specs == {spec_bn_sol.instrument_id: spec_bn_sol}
    assert spec_bn_sol.instrument_id in strat.paper_gateway.specs

    # Wire full cache + dynamic WS subscribe/unsubscribe + PaperVenueGateway BBO fill + CarryRecorder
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
    # Push Binance WS quote -> drain -> live_quotes + fast_bbo
    bn_feed._enqueue_quote((spec_bn_sol.instrument_id, 100.19, 100.21, now_s * 1_000_000_000))
    strat._drain_external_events()
    assert strat.live_quotes[spec_bn_sol.instrument_id] == (100.19, 100.21)

    # Apply slow snapshot: subscribes SOLUSDT-PERP.BINANCE via binance_quote_feed, records slow_snapshots with oi, and opens position
    strat._apply_slow_snapshot({"SOL": {"HL": hl_leg, "BINANCE": bn_leg}}, poll_ts_s=now_s)
    assert spec_bn_sol.instrument_id in bn_feed._desired_subs
    active_pos = led.active_positions()
    assert len(active_pos) == 1
    pid = next(iter(active_pos))
    assert active_pos[pid]["short_venue"] == "BINANCE"

    # Crossing maker quote on HL fills HL maker + Binance IOC hedge via PaperVenueGateway
    bn_feed._enqueue_quote((spec_bn_sol.instrument_id, 100.20, 100.22, (now_s + 1) * 1_000_000_000))
    strat._drain_external_events()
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

    # build_data_clients & build_execution_clients skip BINANCE cleanly
    assert build_data_clients(replace(live_plan, venues=("BINANCE",))) == []
    assert build_execution_clients(replace(live_plan, venues=("BINANCE",)), environ={}) == []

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

    # Strategy builds BinanceVenueGateway + RoutingVenueGateway in live mode, and skips gateway in readonly mode
    for plan_cur, mode_cur in ((live_plan, "live"), (ro_plan, "readonly")):
        tmp_led = CarryLedger(tmp_path / f"led_{mode_cur}.sqlite3", plan_cur.fingerprint(), ledger_domain="live")
        try:
            strat = _create_carry_strategy(plan_cur, tmp_led, mode=mode_cur)
            if mode_cur == "live":
                assert strat.binance_gateway is not None
                assert strat.gateway.venue_gateways.get("BINANCE") is strat.binance_gateway
            else:
                assert strat.binance_gateway is None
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
    bn_ws = BinancePublicQuoteFeed(ws_url="ws://127.0.0.1:9")
    strat = _create_carry_strategy(plan, led, mode="paper", binance_quote_feed=bn_ws)
    try:
        iid = "BTCUSDT-PERP.BINANCE"
        assert strat.paper_gateway is not None
        spec_bn = InstrumentSpec(iid, "BINANCE", size_increment=D("0.001"), price_increment=D("0.1"))
        strat.paper_gateway.register_spec(spec_bn)

        # Valid quote admitted
        bn_ws._handle_public_message(
            json.dumps({"e": "bookTicker", "s": "BTCUSDT", "b": "99", "B": "5", "a": "101", "A": "4", "E": now_s * 1000})
        )
        strat._drain_external_events()
        assert strat.live_quotes[iid] == (99.0, 101.0)
        assert strat.paper_gateway.quotes[iid] == (D("99.0"), D("101.0"))

        # Zero-qty ask invalidates quote; PaperVenueGateway IOC buy refuses to fill
        clock[0] = float(now_s + 1)
        bn_ws._handle_public_message(
            json.dumps({"e": "bookTicker", "s": "BTCUSDT", "b": "99", "B": "5", "a": "101", "A": "0", "E": (now_s + 1) * 1000})
        )
        strat._drain_external_events()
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
        bn_ws._handle_public_message(
            json.dumps({"e": "bookTicker", "s": "BTCUSDT", "b": "99", "B": "2", "a": "101", "A": "2", "E": (now_s + 3) * 1000})
        )
        strat._drain_external_events()
        assert strat.paper_gateway.quotes[iid] == (D("99.0"), D("101.0"))

        # Stale invalidation (ts=now_s+2 < live_quote_ts=now_s+3) cannot clobber newer valid quote
        strat._ingest_quote(iid, 0.0, 0.0, (now_s + 2) * 1_000_000_000)
        assert strat.live_quotes[iid] == (99.0, 101.0) and strat.paper_gateway.quotes[iid] == (D("99.0"), D("101.0"))

        # Fresh zero-price ask (ts=now_s+4) evicts cleanly
        clock[0] = float(now_s + 4)
        bn_ws._handle_public_message(
            json.dumps({"e": "bookTicker", "s": "BTCUSDT", "b": "99", "B": "2", "a": "0", "A": "0", "E": (now_s + 4) * 1000})
        )
        strat._drain_external_events()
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


def test_binance_non_ascii_symbol_parsing_rest_encoding_and_ws_subscription() -> None:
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

    # WS subscribe & quote parse for non-ASCII symbol
    raw_frames: list[str] = []

    def on_msg(ws: Any, msg: str | bytes) -> Any:
        raw_text = msg.decode("utf-8") if isinstance(msg, bytes) else msg
        raw_frames.append(raw_text)
        obj = json.loads(raw_text)
        return ws.send(json.dumps({"result": None, "id": obj["id"]}))

    srv = _LoopbackBinanceWsServer(on_message=on_msg)
    srv.start()
    ws_feed = BinancePublicQuoteFeed(ws_url=srv.url)
    try:
        ws_feed.subscribe(expected_iid)
        ws_feed.start()
        _wait_until(lambda: len(raw_frames) >= 1)
        assert f"{raw_sym.lower()}@bookTicker" in raw_frames[0]
        assert "\\u" not in raw_frames[0]
        srv.send_json({"e": "bookTicker", "s": raw_sym, "b": "0.1499", "B": "100", "a": "0.1501", "A": "200", "E": now_s * 1000})
        _wait_until(lambda: len(ws_feed._quote_queue.queue) >= 1)
        assert ws_feed.drain_quotes() == [(expected_iid, 0.1499, 0.1501, now_s * 1_000_000_000)]
    finally:
        ws_feed.stop(timeout=2.0)
        srv.stop()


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


def test_binance_ws_stop_cancels_stalled_handshake_cleanly() -> None:
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(4)
    port = srv_sock.getsockname()[1]
    accepted: list[socket.socket] = []
    accept_evt = threading.Event()
    stop_accept = threading.Event()
    received_bytes = bytearray()

    def _acceptor() -> None:
        srv_sock.settimeout(0.05)
        while not stop_accept.is_set():
            try:
                conn, _addr = srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            conn.settimeout(0.05)
            accepted.append(conn)
            accept_evt.set()
            try:
                chunk = conn.recv(4096)
                if chunk:
                    received_bytes.extend(chunk)
            except OSError:
                pass

    t = threading.Thread(target=_acceptor, daemon=True)
    t.start()
    feed = BinancePublicQuoteFeed(ws_url=f"ws://127.0.0.1:{port}", reconnect_backoffs=(0.05,))
    try:
        feed.subscribe("BTCUSDT-PERP.BINANCE")
        feed.start()
        assert accept_evt.wait(timeout=2.0)
        t0 = time.monotonic()
        feed.stop(timeout=1.5)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.2
        assert not feed.alive()
        assert b"SUBSCRIBE" not in bytes(received_bytes)
    finally:
        stop_accept.set()
        for c in accepted:
            try:
                c.close()
            except OSError:
                pass
        srv_sock.close()
        t.join(timeout=2.0)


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
    bn_ws = BinancePublicQuoteFeed(ws_url="ws://127.0.0.1:9")
    strat = _create_carry_strategy(bn_plan, led, mode="paper", binance_quote_feed=bn_ws)
    monkeypatch.setattr(
        type(strat),
        "log",
        property(lambda _s: SimpleNamespace(info=lambda _m: None, warning=lambda _m: None, error=lambda _m: None, debug=lambda _m: None)),
    )
    try:
        iid_hl = "BTC-USD-PERP.HYPERLIQUID"
        iid_bn = "BTCUSDT-PERP.BINANCE"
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

        # Valid two-sided WS BBOs at T, then Binance ask withdraws (A="0") at T + 1
        strat._ingest_quote(iid_hl, 59999.0, 60001.0, now_s * 1_000_000_000)
        bn_ws._handle_public_message(
            json.dumps({"e": "bookTicker", "s": "BTCUSDT", "b": "59999", "B": "10", "a": "60001", "A": "10", "E": now_s * 1000})
        )
        strat._drain_external_events()
        assert strat.paper_gateway.quotes[iid_bn] == (D("59999"), D("60001"))

        bn_ws._handle_public_message(
            json.dumps({"e": "bookTicker", "s": "BTCUSDT", "b": "59999", "B": "10", "a": "60001", "A": "0", "E": (now_s + 1) * 1000})
        )
        strat._drain_external_events()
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
        bn_ws._handle_public_message(
            json.dumps({"e": "bookTicker", "s": "BTCUSDT", "b": "60000", "B": "10", "a": "60002", "A": "10", "E": (now_s + 5) * 1000})
        )
        strat._drain_external_events()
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
    bn_ws = BinancePublicQuoteFeed(ws_url="ws://127.0.0.1:9")
    strat = _create_carry_strategy(bn_plan, led, mode="paper", binance_quote_feed=bn_ws)
    try:
        iid = "BTCUSDT-PERP.BINANCE"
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
        bn_ws._handle_public_message(
            json.dumps({"e": "bookTicker", "s": "BTCUSDT", "b": "99.5", "B": "3", "a": "100.5", "A": "3", "E": (now_s + 62) * 1000})
        )
        strat._drain_external_events()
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
            == "d90851835399132a5d8631b0957970704301853e4c3b146ff5d4497eb274571c"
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
