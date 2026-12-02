"""Unit & mocked-integration tests for Issue #216 Binance USDT-M live gateway & account reader."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import hashlib
import hmac
import http.client
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from src.carry.account_reader import (
    CarryStartupAccountReader,
    StartupSnapshotError,
    VenueAccountSnapshot,
    VenueEquitySnapshot,
    VenueFundingBill,
)
from src.carry.binance_gateway import (
    BinanceGatewayEvent,
    BinancePreflightError,
    BinanceTransportError,
    BinanceVenueGateway,
    _BinanceKeepAliveRestClient,
    _is_binance_definite_place_reject,
    binance_credential_keys,
    binance_rest_base_url,
    binance_rest_headers,
    binance_signed_query,
    binance_ws_base_url,
)
from src.carry.binance_public import (
    BINANCE_REST_BASE,
    BINANCE_TESTNET_REST_BASE,
    BINANCE_WS_PUBLIC_MAINNET,
    BINANCE_WS_PUBLIC_TESTNET,
)
from src.carry.config import load_carry_plan
from src.carry.funding_feed import LegMarketInfo
from src.carry.ledger import CarryLedger
from src.carry.runtime import _create_carry_strategy
from src.carry.signal import InstrumentSpec, evaluate_entry_candidates
from tests.test_carry_bitget import _LoopbackWsServer, _wait_until
from tests.test_carry_mvp import DelayedAsyncVenueGateway, _make_leg

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[1]


def test_binance_env_isolation_signing_and_error_classification() -> None:
    assert binance_credential_keys("mainnet") == ("BINANCE_API_KEY", "BINANCE_API_SECRET")
    assert binance_credential_keys("testnet") == ("BINANCE_TESTNET_API_KEY", "BINANCE_TESTNET_API_SECRET")
    assert binance_rest_base_url("mainnet") == BINANCE_REST_BASE
    assert binance_rest_base_url("testnet") == BINANCE_TESTNET_REST_BASE
    assert binance_ws_base_url("mainnet") == BINANCE_WS_PUBLIC_MAINNET
    assert binance_ws_base_url("testnet") == BINANCE_WS_PUBLIC_TESTNET
    with pytest.raises(ValueError):
        binance_credential_keys("staging")

    # Strict namespace isolation: mainnet creds must never satisfy testnet and vice versa
    gw_test_only_main_env = BinanceVenueGateway(
        environment="testnet",
        environ={"BINANCE_API_KEY": "main-k", "BINANCE_API_SECRET": "main-s"},
        enable_ws=False,
    )
    with pytest.raises(BinancePreflightError, match="BINANCE_TESTNET_API_KEY"):
        gw_test_only_main_env.preflight_check()

    gw_main_only_test_env = BinanceVenueGateway(
        environment="mainnet",
        environ={"BINANCE_TESTNET_API_KEY": "test-k", "BINANCE_TESTNET_API_SECRET": "test-s"},
        enable_ws=False,
    )
    with pytest.raises(BinancePreflightError, match="BINANCE_API_KEY"):
        gw_main_only_test_env.preflight_check()

    # Golden HMAC-SHA256 query signature + header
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

    # Definite reject codes vs ambiguous / 5xx / timeout
    for code in (-2019, -2022, -5022, -1111):
        assert _is_binance_definite_place_reject(code, "business reject", http_status=400) is True
    assert _is_binance_definite_place_reject(-1007, "Timeout waiting for response", http_status=400) is False
    assert _is_binance_definite_place_reject(-4116, "ClientOrderId is duplicated", http_status=400) is False
    assert _is_binance_definite_place_reject(-2019, "margin", http_status=503) is False
    assert _is_binance_definite_place_reject(-1003, "Too many requests", http_status=429) is False


def test_binance_keepalive_rest_client_retry_get_not_post_and_http_5xx(monkeypatch: pytest.MonkeyPatch) -> None:
    get_conns: list[int] = []
    post_conns: list[int] = []
    resp_status = [200]
    resp_body = [b'[{"id": 1}]']

    class _FakeResp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._body = body

        def read(self) -> bytes:
            return self._body

        def getheader(self, _name: str) -> str:
            return "keep-alive"

    class _FakeConn:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.req_count = 0

        def request(self, method: str, *_a, **_kw) -> None:
            self.req_count += 1
            if method == "POST":
                post_conns.append(self.idx)
                if self.req_count >= 2:
                    raise http.client.RemoteDisconnected("closed on post")
            else:
                get_conns.append(self.idx)
                if self.idx == 1 and self.req_count == 2:
                    raise http.client.RemoteDisconnected("closed on reused get")

        def getresponse(self) -> _FakeResp:
            return _FakeResp(resp_status[0], resp_body[0])

        def close(self) -> None:
            pass

    created = [0]
    client = _BinanceKeepAliveRestClient("https://fapi.binance.com", timeout_secs=2.0)

    def _make_conn() -> _FakeConn:
        created[0] += 1
        return _FakeConn(created[0])

    monkeypatch.setattr(client, "_new_conn", _make_conn)
    st, payload = client.request_json("GET", "/fapi/v1/userTrades?symbol=BTCUSDT", headers={})
    assert st == 200 and payload == [{"id": 1}]
    # Reused GET recovers cleanly
    st2, payload2 = client.request_json("GET", "/fapi/v1/userTrades?symbol=BTCUSDT", headers={})
    assert st2 == 200 and payload2 == [{"id": 1}]
    assert get_conns == [1, 1, 2]

    # Reused POST must NEVER replay after RemoteDisconnected
    with pytest.raises(BinanceTransportError):
        client.request_json("POST", "/fapi/v1/order?symbol=BTCUSDT", headers={})
    assert post_conns == [2]

    # HTTP 503 raises sanitized BinanceTransportError without leaking body or URL
    resp_status[0] = 503
    resp_body[0] = b"upstream error secret-leaked"
    with pytest.raises(BinanceTransportError, match="503") as exc_503:
        client.request_json("GET", "/fapi/v1/order?signature=sec123", headers={})
    assert "sec123" not in str(exc_503.value)
    assert "secret-leaked" not in str(exc_503.value)
    client.close()


def test_binance_gateway_preflight_orders_cancel_fees_and_user_stream_ws() -> None:
    env = {"BINANCE_API_KEY": "bn-live-key-99", "BINANCE_API_SECRET": "bn-live-sec-99"}

    # 1. Preflight checks
    assert BinanceVenueGateway(
        environ=env,
        rest_request=lambda _m, p, _params: (
            {"dualSidePosition": False}
            if "/positionSide/dual" in p
            else {"canTrade": True, "totalWalletBalance": "100", "availableBalance": "90"}
        ),
        enable_ws=False,
    ).preflight_check() is None

    for bad_fn, match_txt in (
        (
            lambda _m, p, _params: {"dualSidePosition": True},
            "one-way",
        ),
        (
            lambda _m, p, _params: {"dualSidePosition": False} if "/positionSide/dual" in p else {"canTrade": False, "totalWalletBalance": "10"},
            "canTrade",
        ),
        (
            lambda _m, p, _params: {"dualSidePosition": False} if "/positionSide/dual" in p else {"code": -2015, "msg": "Invalid key bn-live-sec-99"},
            "-2015",
        ),
        (
            lambda *_a: (_ for _ in ()).throw(RuntimeError("boom bn-live-sec-99 https://secret.example/x")),
            "BinanceTransportError",
        ),
    ):
        with pytest.raises(BinancePreflightError, match=match_txt) as exc_info:
            BinanceVenueGateway(environ=env, rest_request=bad_fn, enable_ws=False).preflight_check()
        assert "bn-live-sec-99" not in str(exc_info.value)
        assert "secret.example" not in str(exc_info.value)

    # 2. Loopback User Data Stream WS + listenKey create/keepalive/listenKeyExpired + REST execution/reconcile
    lk_counter = [0]
    lk_events: list[tuple[str, str]] = []
    rest_calls: list[tuple[str, str, dict[str, Any] | None]] = []
    mode_state = {"place_mode": "ok", "cancel_mode": "ok"}

    def fake_rest(method: str, path: str, params: dict[str, Any] | None) -> Any:
        rest_calls.append((method, path, params))
        if path == "/fapi/v1/listenKey":
            if method == "POST":
                lk_counter[0] += 1
                lk = f"lk-token-{lk_counter[0]}"
                lk_events.append(("POST", lk))
                return {"listenKey": lk}
            if method == "PUT":
                lk_events.append(("PUT", ""))
                return {}
        if method == "POST" and path == "/fapi/v1/order":
            time.sleep(0.15)  # verify non-blocking submit
            coid = (params or {}).get("newClientOrderId", "")
            pm = mode_state["place_mode"]
            if pm == "reject_post_only":
                return (400, {"code": -5022, "msg": "Due to the order could not be executed as maker, the Post Only order will be rejected."})
            if pm == "reject_margin":
                return (400, {"code": -2019, "msg": "Margin is insufficient."})
            if pm in ("uncertain_live", "uncertain_missing"):
                raise BinanceTransportError("simulated timeout")
            if pm == "500_live":
                return (503, {"code": -1001, "msg": "Internal error"})
            if params and params.get("type") == "MARKET":
                return {
                    "orderId": f"900{len(rest_calls)}",
                    "clientOrderId": coid,
                    "symbol": params["symbol"],
                    "status": "FILLED",
                    "executedQty": str(params["quantity"]),
                    "avgPrice": "60050.5",
                }
            return {
                "orderId": "VID-race" if coid == "coid-race-fill" else f"800{len(rest_calls)}",
                "clientOrderId": coid,
                "symbol": (params or {}).get("symbol", "BTCUSDT"),
                "status": "NEW",
                "executedQty": "0",
                "avgPrice": "0",
            }
        if method == "DELETE" and path == "/fapi/v1/order":
            cm = mode_state["cancel_mode"]
            if cm == "already_filled":
                return (400, {"code": -2011, "msg": "Unknown order sent."})
            if cm == "reject_still_open":
                return (400, {"code": -1000, "msg": "Temporary cancel rejection"})
            return {
                "orderId": (params or {}).get("orderId", "8001"),
                "clientOrderId": (params or {}).get("origClientOrderId", ""),
                "status": "CANCELED",
                "executedQty": "0",
                "avgPrice": "0",
            }
        if method == "GET" and path == "/fapi/v1/order":
            coid = (params or {}).get("origClientOrderId", "")
            oid = str((params or {}).get("orderId", ""))
            if coid == "coid-missing":
                return (400, {"code": -2013, "msg": "Order does not exist."})
            if coid in ("coid-uncertain", "coid-500"):
                return {
                    "orderId": f"VID-{coid}",
                    "clientOrderId": coid,
                    "status": "NEW",
                    "executedQty": "0",
                    "avgPrice": "0",
                }
            if coid == "coid-race-fill" or oid == "VID-race":
                return {
                    "orderId": "VID-race",
                    "clientOrderId": "coid-race-fill",
                    "status": "FILLED",
                    "executedQty": "0.5",
                    "avgPrice": "250.25",
                }
            if coid == "coid-cancel-rej":
                return {
                    "orderId": "VID-cancel-rej",
                    "clientOrderId": "coid-cancel-rej",
                    "status": "NEW",
                    "executedQty": "0",
                    "avgPrice": "0",
                }
            return {"orderId": oid or "111", "clientOrderId": coid, "status": "NEW", "executedQty": "0", "avgPrice": "0"}
        if method == "GET" and path == "/fapi/v1/userTrades":
            oid = str((params or {}).get("orderId", ""))
            if oid == "VID-race":
                return [
                    {"id": 501, "orderId": "VID-race", "qty": "0.2", "price": "250.20", "commission": "0.02", "commissionAsset": "USDT"},
                    {"id": 502, "orderId": "VID-race", "qty": "0.3", "price": "250.283333", "commission": "0.03", "commissionAsset": "USDT"},
                ]
            if oid.startswith("900"):
                # Market order filled with BNB discount fee -> fee_invalid=True!
                return [
                    {"id": 601, "orderId": oid, "qty": "0.4", "price": "60050.5", "commission": "0.001", "commissionAsset": "BNB"},
                ]
            return []
        return {}

    srv = _LoopbackWsServer()
    srv.start()
    gw = BinanceVenueGateway(
        environ=env,
        ws_url=srv.url,
        rest_request=fake_rest,
        ping_interval_secs=0.15,
        recv_timeout_secs=1.0,
        resync_interval_secs=5.0,
        listen_key_keepalive_secs=0.25,
        reconnect_backoffs=(0.05,),
    )
    try:
        gw.start()
        _wait_until(lambda: len(lk_events) >= 1 and srv.connection_count >= 1)
        assert lk_events[0] == ("POST", "lk-token-1")
        # Ensure keepalive PUT fires
        _wait_until(lambda: any(op == "PUT" for op, _ in lk_events))

        # Non-blocking submit_limit -> verifies GTX + reduceOnly + newClientOrderId + RESULT
        t0 = time.monotonic()
        ack = gw.submit_limit(
            client_order_id="bn-coid-1",
            venue="BINANCE",
            instrument_id="BTCUSDT-PERP.BINANCE",
            side="BUY",
            qty_contracts=D("0.5"),
            price=D("60000"),
            post_only=True,
            ioc=False,
            reduce_only=False,
        )
        assert (time.monotonic() - t0) < 0.08
        assert ack.status == "OPEN"
        _wait_until(
            lambda: any(
                m == "POST" and p == "/fapi/v1/order" and (b or {}).get("newClientOrderId") == "bn-coid-1"
                for m, p, b in rest_calls
            )
        )
        req_params = next(
            b for m, p, b in rest_calls if m == "POST" and p == "/fapi/v1/order" and (b or {}).get("newClientOrderId") == "bn-coid-1"
        )
        assert req_params["timeInForce"] == "GTX"
        assert req_params["reduceOnly"] == "false"
        assert req_params["newOrderRespType"] == "RESULT"
        assert "positionSide" not in req_params

        # Push partial & full ORDER_TRADE_UPDATE over WS with duplicate trade ID dedup
        srv.send_json(
            {
                "e": "ORDER_TRADE_UPDATE",
                "o": {
                    "s": "BTCUSDT",
                    "c": "bn-coid-1",
                    "i": 777,
                    "X": "PARTIALLY_FILLED",
                    "x": "TRADE",
                    "t": 1001,
                    "l": "0.2",
                    "L": "60000",
                    "z": "0.2",
                    "ap": "60000",
                    "n": "0.04",
                    "N": "USDT",
                },
            }
        )
        srv.send_json(
            {
                "e": "ORDER_TRADE_UPDATE",
                "o": {
                    "s": "BTCUSDT",
                    "c": "bn-coid-1",
                    "i": 777,
                    "X": "PARTIALLY_FILLED",
                    "x": "TRADE",
                    "t": 1001,
                    "l": "0.2",
                    "L": "60000",
                    "z": "0.2",
                    "ap": "60000",
                    "n": "0.04",
                    "N": "USDT",
                },
            }
        )
        srv.send_json(
            {
                "e": "ORDER_TRADE_UPDATE",
                "o": {
                    "s": "BTCUSDT",
                    "c": "bn-coid-1",
                    "i": 777,
                    "X": "FILLED",
                    "x": "TRADE",
                    "t": 1002,
                    "l": "0.3",
                    "L": "60000",
                    "z": "0.5",
                    "ap": "60000",
                    "n": "-0.01",  # rebate clamped to 0
                    "N": "USDT",
                },
            }
        )
        _wait_until(lambda: gw.poll_order(client_order_id="bn-coid-1", venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE").status == "FILLED")
        polled = gw.poll_order(client_order_id="bn-coid-1", venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE")
        assert polled.filled_base_qty == D("0.5")
        assert polled.fee_usd == D("0.04")

        # listenKeyExpired triggers immediate recreation of fresh listenKey and reconnect
        prev_conns = srv.connection_count
        srv.send_json({"e": "listenKeyExpired"})
        _wait_until(lambda: lk_counter[0] >= 2 and srv.connection_count > prev_conns)

        # Definite reject (-5022 Post Only / -2019 Margin) -> immediate REJECTED
        mode_state["place_mode"] = "reject_post_only"
        gw.submit_limit(
            client_order_id="coid-poc-rej",
            venue="BINANCE",
            instrument_id="BTCUSDT-PERP.BINANCE",
            side="BUY",
            qty_contracts=D("0.1"),
            price=D("60000"),
            post_only=True,
            ioc=False,
            reduce_only=False,
        )
        _wait_until(lambda: gw.poll_order(client_order_id="coid-poc-rej", venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE").status == "REJECTED")
        assert gw.poll_order(client_order_id="coid-poc-rej", venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE").reason == "binance_code_-5022"

        # Ambiguous timeout / 5xx -> remains OPEN & reconciled via GET /fapi/v1/order
        mode_state["place_mode"] = "uncertain_live"
        gw.submit_limit(
            client_order_id="coid-uncertain",
            venue="BINANCE",
            instrument_id="BTCUSDT-PERP.BINANCE",
            side="BUY",
            qty_contracts=D("0.1"),
            price=D("60000"),
            post_only=False,
            ioc=False,
            reduce_only=False,
        )
        _wait_until(
            lambda: any(
                m == "GET" and p == "/fapi/v1/order" and (b or {}).get("origClientOrderId") == "coid-uncertain"
                for m, p, b in rest_calls
            )
        )
        assert gw.poll_order(client_order_id="coid-uncertain", venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE").status == "OPEN"

        # Uncertain submit missing -> requires 2 consecutive -2013 confirmations before REJECTED
        mode_state["place_mode"] = "uncertain_missing"
        gw.submit_limit(
            client_order_id="coid-missing",
            venue="BINANCE",
            instrument_id="BTCUSDT-PERP.BINANCE",
            side="BUY",
            qty_contracts=D("0.1"),
            price=D("60000"),
            post_only=False,
            ioc=False,
            reduce_only=False,
        )
        _wait_until(lambda: gw._orders["coid-missing"].not_found_confirmations == 1)
        assert gw.poll_order(client_order_id="coid-missing", venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE").status == "OPEN"
        with gw._orders_lock:
            gw._orders["coid-missing"].last_resync_ts -= gw.resync_interval_secs
        gw._resync_non_terminal_sync(force=True)
        assert gw.poll_order(client_order_id="coid-missing", venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE").status == "REJECTED"

        # Market order with BNB fee -> FILLED + fee_invalid=True (fee_usd=None)
        mode_state["place_mode"] = "ok"
        gw.submit_market(
            client_order_id="coid-mkt-bnb",
            venue="BINANCE",
            instrument_id="BTCUSDT-PERP.BINANCE",
            side="SELL",
            qty_contracts=D("0.4"),
            reduce_only=True,
        )
        _wait_until(lambda: gw.poll_order(client_order_id="coid-mkt-bnb", venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE").status == "FILLED")
        _wait_until(lambda: gw._orders["coid-mkt-bnb"].fee_invalid)
        mkt_ack = gw.poll_order(client_order_id="coid-mkt-bnb", venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE")
        assert mkt_ack.filled_base_qty == D("0.4") and mkt_ack.fee_usd is None
        assert any(e.client_order_id == "coid-mkt-bnb" and e.fee_invalid for e in gw.drain_events())

        # Cancel -2011 race where order already filled -> recovers FILLED + userTrades USDT fees, NO cancel_rejected
        mode_state["cancel_mode"] = "already_filled"
        gw.submit_limit(
            client_order_id="coid-race-fill",
            venue="BINANCE",
            instrument_id="SOLUSDT-PERP.BINANCE",
            side="SELL",
            qty_contracts=D("0.5"),
            price=D("250"),
            post_only=True,
            ioc=False,
            reduce_only=True,
        )
        _wait_until(lambda: any(m == "POST" and p == "/fapi/v1/order" and (b or {}).get("newClientOrderId") == "coid-race-fill" for m, p, b in rest_calls))
        gw.drain_events()
        gw.cancel_order(client_order_id="coid-race-fill", venue="BINANCE", instrument_id="SOLUSDT-PERP.BINANCE")
        _wait_until(lambda: gw.poll_order(client_order_id="coid-race-fill", venue="BINANCE", instrument_id="SOLUSDT-PERP.BINANCE").status == "FILLED")
        race_ack = gw.poll_order(client_order_id="coid-race-fill", venue="BINANCE", instrument_id="SOLUSDT-PERP.BINANCE")
        assert race_ack.filled_base_qty == D("0.5")
        assert race_ack.fee_usd == D("0.05")
        assert not any(e.client_order_id == "coid-race-fill" and e.cancel_rejected for e in gw.drain_events())

        # Cancel rejected while still open -> emits cancel_rejected=True
        mode_state["cancel_mode"] = "reject_still_open"
        gw.submit_limit(
            client_order_id="coid-cancel-rej",
            venue="BINANCE",
            instrument_id="BTCUSDT-PERP.BINANCE",
            side="BUY",
            qty_contracts=D("0.1"),
            price=D("60000"),
            post_only=True,
            ioc=False,
            reduce_only=False,
        )
        _wait_until(lambda: any(m == "POST" and p == "/fapi/v1/order" and (b or {}).get("newClientOrderId") == "coid-cancel-rej" for m, p, b in rest_calls))
        gw.cancel_order(client_order_id="coid-cancel-rej", venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE")
        rej_evts: list[BinanceGatewayEvent] = []

        def _got_rej() -> bool:
            rej_evts.extend(gw.drain_events())
            return any(e.client_order_id == "coid-cancel-rej" and e.cancel_rejected for e in rej_evts)

        _wait_until(_got_rej)

        # Verify listenKey never appears in gateway logs
        logs = gw.drain_logs()
        assert all("lk-token" not in msg for _, msg in logs)
    finally:
        gw.stop(timeout=2.0)
        srv.stop()
    assert not gw.alive()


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
