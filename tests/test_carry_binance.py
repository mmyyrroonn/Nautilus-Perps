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
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable
import urllib.error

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

    feed = PublicCarryFeed(venues=("HL", "BINANCE"), http_get=fake_http)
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

    # Cache expiry + HTTP 429 rate-limit short-circuits remaining batch and applies backoff cooldown
    oi_calls.clear()
    rate_limit_on_eth[0] = True
    snap3 = feed.poll_snapshot(now_s=now_s + 400, include_details=False)
    assert feed.last_venue_errors == {}
    assert snap3["BTC"]["BINANCE"].oi_usd == pytest.approx(100.5 * 61000.0)
    assert oi_calls == ["BTCUSDT", "ETHUSDT"]

    # Within backoff cooldown, no OI HTTP calls are attempted
    oi_calls.clear()
    feed.poll_snapshot(now_s=now_s + 450, include_details=False)
    assert oi_calls == []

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

        # Raw bookTicker event + combined stream envelope + invalid ticks dropped
        srv.send_json({"e": "bookTicker", "s": "BTCUSDT", "b": "61000.5", "a": "61001.5", "T": 1700000000123, "E": 1700000000124})
        srv.send_json({"stream": "btcusdt@bookTicker", "data": {"e": "bookTicker", "s": "BTCUSDT", "b": "61002.0", "a": "61003.0", "T": 1700000000200}})
        srv.send_json({"e": "bookTicker", "s": "BTCUSDT", "b": "61005.0", "a": "61004.0", "E": 1700000000300})  # crossed
        srv.send_json({"e": "bookTicker", "s": "BTCUSDT", "b": "61000.0", "a": "61001.0", "E": True})  # bad ts
        _wait_until(lambda: len(feed._quote_queue.queue) >= 2)
        quotes = feed.drain_quotes()
        assert quotes == [
            ("BTCUSDT-PERP.BINANCE", 61000.5, 61001.5, 1700000000124 * 1_000_000),
            ("BTCUSDT-PERP.BINANCE", 61002.0, 61003.0, 1700000000200 * 1_000_000),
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

    # CLI refuses live (both --execute-live and --dry-run) and readonly (--run and --mode readonly override)
    for argv in (
        ["--config", str(live_cfg), "--execute-live"],
        ["--config", str(live_cfg), "--dry-run"],
        ["--config", str(ro_cfg), "--run"],
        ["--config", str(live_cfg), "--mode", "readonly", "--run"],
    ):
        rc = carry_cli_main(argv)
        err_out = capsys.readouterr().err
        assert rc == 2
        assert "BINANCE" in err_out

    live_plan = load_carry_plan(live_cfg)
    ro_plan = load_carry_plan(ro_cfg)

    for bad_plan, bad_mode in ((live_plan, "live"), (ro_plan, "readonly")):
        with pytest.raises(ValueError, match="BINANCE"):
            run_node(bad_plan, mode=bad_mode, execute_live=(bad_mode == "live"))
        with pytest.raises(ValueError, match="BINANCE"):
            build_live_node(bad_plan, mode=bad_mode)
        with pytest.raises(ValueError, match="BINANCE"):
            build_execution_clients(bad_plan, environ={})
        tmp_led = CarryLedger(tmp_path / f"led_{bad_mode}.sqlite3", bad_plan.fingerprint(), ledger_domain="live")
        try:
            with pytest.raises(ValueError, match="BINANCE"):
                _create_carry_strategy(bad_plan, tmp_led, mode=bad_mode)
        finally:
            tmp_led.close()

    assert not live_db.exists()

    with pytest.raises(StartupSnapshotError, match="BINANCE"):
        CarryStartupAccountReader().fetch_startup_snapshot(["HL", "BINANCE"])
