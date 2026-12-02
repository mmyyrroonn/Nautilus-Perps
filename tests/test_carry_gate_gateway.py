"""Unit & mocked-integration tests for Issue #216 Gate.io v4 live gateway, account reader & 7-venue runtime."""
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
    ACCOUNT_READABLE_VENUES,
    PAPER_ONLY_ACCOUNT_VENUES,
    CarryStartupAccountReader,
    StartupSnapshotError,
    VenueAccountSnapshot,
    VenueEquitySnapshot,
    VenueFundingBill,
)
from src.carry.binance_gateway import BinanceGatewayEvent, BinanceVenueGateway
from src.carry.bitget_gateway import BitgetVenueGateway, RoutingVenueGateway
from src.carry.config import PAPER_ONLY_VENUES, load_carry_plan
from src.carry.executor import make_client_order_id
from src.carry.funding_feed import LegMarketInfo
from src.carry.gate_feed import (
    GATE_DECIMAL_HEADER,
    GATE_REST_BASE,
    GATE_TESTNET_REST_BASE,
    GATE_WS_PUBLIC_MAINNET,
    GATE_WS_PUBLIC_TESTNET,
)
from src.carry.gate_gateway import (
    GateGatewayEvent,
    GatePreflightError,
    GateTransportError,
    GateVenueGateway,
    _GateKeepAliveRestClient,
    _is_gate_definite_place_reject,
    decode_gate_client_text,
    encode_gate_client_text,
    gate_credential_keys,
    gate_rest_base_url,
    gate_rest_headers,
    gate_ws_subscribe_payload,
    gate_ws_url,
)
from src.carry.ledger import CarryLedger
from src.carry.runtime import _create_carry_strategy, build_data_clients, build_execution_clients
from src.carry.signal import InstrumentSpec, evaluate_entry_candidates
from tests.test_carry_bitget import _LoopbackWsServer, _wait_until
from tests.test_carry_mvp import DelayedAsyncVenueGateway, _make_leg

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[1]


def test_gate_env_isolation_signing_and_client_text_mapping() -> None:
    assert gate_credential_keys("mainnet") == ("GATE_API_KEY", "GATE_API_SECRET")
    assert gate_credential_keys("testnet") == ("GATE_TESTNET_API_KEY", "GATE_TESTNET_API_SECRET")
    assert gate_rest_base_url("mainnet") == GATE_REST_BASE
    assert gate_rest_base_url("testnet") == GATE_TESTNET_REST_BASE
    assert gate_ws_url("mainnet") == GATE_WS_PUBLIC_MAINNET
    assert gate_ws_url("testnet") == GATE_WS_PUBLIC_TESTNET

    # Strict namespace isolation
    with pytest.raises(GatePreflightError, match="GATE_TESTNET_API_KEY"):
        GateVenueGateway(
            environment="testnet",
            environ={"GATE_API_KEY": "main-k", "GATE_API_SECRET": "main-s"},
            enable_ws=False,
        ).preflight_check()

    # Gate v4 REST HMAC-SHA512 signature MUST include full /api/v4/... path
    with pytest.raises(ValueError, match="/api/v4/"):
        gate_rest_headers(
            api_key="gk",
            api_secret="gs",
            method="GET",
            request_path="/futures/usdt/accounts",
        )

    body_str = '{"contract":"BTC_USDT","size":"8"}'
    headers = gate_rest_headers(
        api_key="gate-key-1",
        api_secret="gate-sec-1",
        method="POST",
        request_path="/api/v4/futures/usdt/orders",
        query_string="foo=bar",
        body_str=body_str,
        ts_sec=1700000100,
    )
    body_hash = hashlib.sha512(body_str.encode("utf-8")).hexdigest()
    prehash = f"POST\n/api/v4/futures/usdt/orders\nfoo=bar\n{body_hash}\n1700000100"
    expected_sig = hmac.new(b"gate-sec-1", prehash.encode("utf-8"), hashlib.sha512).hexdigest()
    assert headers["KEY"] == "gate-key-1"
    assert headers["Timestamp"] == "1700000100"
    assert headers["SIGN"] == expected_sig
    assert headers["X-Gate-Size-Decimal"] == "1"

    # Private WS auth frame signature
    ws_frame = gate_ws_subscribe_payload(
        api_key="gate-key-1",
        api_secret="gate-sec-1",
        channel="futures.orders",
        event="subscribe",
        payload=["!all"],
        ts_sec=1700000200,
    )
    ws_prehash = "channel=futures.orders&event=subscribe&time=1700000200"
    ws_sig = hmac.new(b"gate-sec-1", ws_prehash.encode("utf-8"), hashlib.sha512).hexdigest()
    assert ws_frame["auth"] == {"method": "api_key", "KEY": "gate-key-1", "SIGN": ws_sig}

    # Client text encoding: <=28 bytes direct, 32-char deterministic hash-truncated <=28 bytes suffix
    short_txt = encode_gate_client_text("mk-short-123")
    assert short_txt == "t-mk-short-123"
    assert decode_gate_client_text(short_txt) == "mk-short-123"

    long_coid = make_client_order_id("mkopenlong12", "1234567890abcdef", rand_len=10)
    assert len(long_coid) == 32
    enc_long = encode_gate_client_text(long_coid)
    assert enc_long.startswith("t-")
    assert len(enc_long.removeprefix("t-").encode("utf-8")) == 28
    assert enc_long == f"t-{long_coid[:16]}{hashlib.sha256(long_coid.encode('utf-8')).hexdigest()[:12]}"
    assert decode_gate_client_text(enc_long, text_to_coid={enc_long: long_coid}) == long_coid

    # Reject vs ambiguous classification
    assert _is_gate_definite_place_reject("ORDER_POC_IMMEDIATE", "poc", http_status=400) is True
    assert _is_gate_definite_place_reject("INSUFFICIENT_AVAILABLE", "margin", http_status=400) is True
    assert _is_gate_definite_place_reject("REDUCE_EXCEEDED", "reduce", http_status=400) is True
    assert _is_gate_definite_place_reject("SERVER_ERROR", "internal error", http_status=500) is False
    assert _is_gate_definite_place_reject("TOO_MANY_REQUESTS", "too many requests", http_status=429) is False


def test_gate_keepalive_rest_client_retry_get_only_and_decimal_header(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, dict[str, str]]] = []

    class _FakeResp:
        status = 200

        def read(self) -> bytes:
            return b'[{"name":"BTC_USDT"}]'

        def getheader(self, _name: str) -> str:
            return "keep-alive"

    class _FakeConn:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.req_count = 0

        def request(self, method: str, path: str, body=None, headers=None) -> None:
            self.req_count += 1
            calls.append((method, path, dict(headers or {})))
            if method == "POST" and self.req_count >= 2:
                raise http.client.RemoteDisconnected("closed on post")
            if method == "GET" and self.idx == 1 and self.req_count == 2:
                raise http.client.RemoteDisconnected("closed on get")

        def getresponse(self) -> _FakeResp:
            return _FakeResp()

        def close(self) -> None:
            pass

    created = [0]
    client = _GateKeepAliveRestClient("https://api.gateio.ws/api/v4/futures/usdt", timeout_secs=2.0)

    def _make_conn() -> _FakeConn:
        created[0] += 1
        return _FakeConn(created[0])

    monkeypatch.setattr(client, "_new_conn", _make_conn)
    st, data = client.request_json("GET", "/api/v4/futures/usdt/contracts", headers={})
    assert st == 200 and data == [{"name": "BTC_USDT"}]
    assert calls[0][2]["X-Gate-Size-Decimal"] == "1"
    st2, _ = client.request_json("GET", "/api/v4/futures/usdt/contracts", headers={})
    assert st2 == 200 and created[0] == 2
    with pytest.raises(GateTransportError):
        client.request_json("POST", "/api/v4/futures/usdt/orders", headers={})
    client.close()


def test_gate_gateway_preflight_multiplier_client_text_ws_and_fees() -> None:
    env = {"GATE_API_KEY": "gate-key-99", "GATE_API_SECRET": "gate-sec-99"}

    # 1. Preflight checks (single mode + USDT ok; dual_mode, dual position_mode, non-USDT fail closed)
    assert GateVenueGateway(
        environ=env,
        rest_request=lambda _m, p, _b: {"in_dual_mode": False, "position_mode": "single", "currency": "USDT"},
        enable_ws=False,
    ).preflight_check() is None

    for bad_resp, match_txt in (
        ({"in_dual_mode": True, "currency": "USDT"}, "in_dual_mode"),
        ({"in_dual_mode": False, "position_mode": "dual", "currency": "USDT"}, "single"),
        ({"in_dual_mode": False, "currency": "BTC"}, "USDT"),
        ({"label": "INVALID_KEY", "message": "gate-sec-99"}, "INVALID_KEY"),
    ):
        with pytest.raises(GatePreflightError, match=match_txt) as exc_info:
            GateVenueGateway(environ=env, rest_request=lambda _m, _p, _b, r=bad_resp: r, enable_ws=False).preflight_check()
        assert "gate-sec-99" not in str(exc_info.value)

    # 2. Private WS loopback + signed contract size <-> quanto_multiplier + long text round-trip + fee checks
    ws_frames: list[dict[str, Any]] = []

    def on_ws_msg(ws: Any, raw: str | bytes) -> Any:
        obj = json.loads(raw)
        ws_frames.append(obj)
        ch = obj.get("channel")
        if ch == "futures.ping":
            return ws.send(json.dumps({"time": obj["time"], "channel": "futures.pong"}))
        if obj.get("event") == "subscribe":
            return ws.send(json.dumps({"time": obj["time"], "channel": ch, "event": "subscribe", "result": {"status": "success"}}))
        return None

    srv = _LoopbackWsServer(on_message=on_ws_msg)
    srv.start()

    rest_calls: list[tuple[str, str, dict[str, Any] | None]] = []
    mode_state = {"place_mode": "ok", "cancel_mode": "ok", "contracts_fetched": 0}

    def fake_rest(method: str, path: str, body: dict[str, Any] | None) -> Any:
        rest_calls.append((method, path, body))
        if method == "GET" and path.endswith("/futures/usdt/accounts"):
            return {"user": 987654, "in_dual_mode": False, "position_mode": "single", "currency": "USDT"}
        if method == "GET" and path.endswith("/futures/usdt/contracts"):
            mode_state["contracts_fetched"] += 1
            return [
                {
                    "name": "ETH_USDT",
                    "type": "direct",
                    "status": "trading",
                    "quanto_multiplier": "0.01",
                    "order_price_round": "0.05",
                    "order_size_min": "1",
                    "enable_decimal": False,
                }
            ]
        if method == "POST" and path.endswith("/futures/usdt/orders"):
            time.sleep(0.12)
            txt = (body or {}).get("text", "")
            pm = mode_state["place_mode"]
            if pm == "poc_reject":
                return (400, {"label": "ORDER_POC_IMMEDIATE", "message": "poc rejected"})
            if pm in ("uncertain_live", "uncertain_missing"):
                raise GateTransportError("simulated timeout")
            return {
                "id": "91001" if (body or {}).get("tif") == "poc" else "91002",
                "contract": (body or {}).get("contract"),
                "size": (body or {}).get("size"),
                "left": (body or {}).get("size"),
                "status": "open",
                "text": txt,
            }
        if method == "DELETE" and "/futures/usdt/orders/" in path:
            cm = mode_state["cancel_mode"]
            if cm == "already_filled":
                return (404, {"label": "ORDER_NOT_FOUND", "message": "not found"})
            if cm == "reject_still_open":
                return (400, {"label": "SERVER_ERROR", "message": "try again"})
            return {"id": "91001", "status": "finished", "finish_as": "cancelled", "size": "8", "left": "8"}
        if method == "GET" and "/futures/usdt/orders/" in path:
            if encode_gate_client_text("coid-missing") in path:
                return (404, {"label": "ORDER_NOT_FOUND", "message": "missing"})
            if encode_gate_client_text("coid-uncertain") in path:
                return {
                    "id": "92001",
                    "contract": "BTC_USDT",
                    "size": "8",
                    "left": "8",
                    "status": "open",
                    "text": encode_gate_client_text("coid-uncertain"),
                }
            if "91001" in path or encode_gate_client_text("coid-race-fill") in path:
                return {
                    "id": "91001",
                    "contract": "BTC_USDT",
                    "size": "-10",
                    "left": "0",
                    "status": "finished",
                    "finish_as": "filled",
                    "fill_price": "60000.0",
                    "text": encode_gate_client_text("coid-race-fill"),
                }
            if encode_gate_client_text("coid-cancel-rej") in path:
                return {
                    "id": "93001",
                    "contract": "BTC_USDT",
                    "size": "8",
                    "left": "8",
                    "status": "open",
                    "text": encode_gate_client_text("coid-cancel-rej"),
                }
        if method == "GET" and "/futures/usdt/my_trades" in path:
            assert "order=" in path and "order_id=" not in path
            if "order=91001" in path:
                return [
                    {
                        "id": "tr-gt-1",
                        "contract": "BTC_USDT",
                        "order_id": "91001",
                        "size": "-10",
                        "price": "60000.0",
                        "fee": "0.03",
                        "point_fee": "0",
                        "fee_currency": "USDT",
                    }
                ]
        return {}

    gw = GateVenueGateway(
        environ=env,
        ws_url=srv.url,
        rest_request=fake_rest,
        contract_multipliers={"BTC_USDT": D("0.0001")},
        ping_interval_secs=0.15,
        recv_timeout_secs=1.0,
        resync_interval_secs=5.0,
        reconnect_backoffs=(0.05,),
    )
    try:
        gw.start()
        _wait_until(lambda: gw._ws_subs_ready)
        sub_channels = {f["channel"] for f in ws_frames if f.get("event") == "subscribe"}
        assert sub_channels == {"futures.orders", "futures.usertrades"}
        assert all(f.get("payload") == ["987654", "!all"] for f in ws_frames if f.get("event") == "subscribe")

        # 32-char client_order_id -> deterministic t- encoding, SELL 8 contracts = -8, quanto_multiplier 0.0001
        long_coid = make_client_order_id("mkopen", "pos1234567890", rand_len=8)
        expected_text = encode_gate_client_text(long_coid)
        t0 = time.monotonic()
        ack = gw.submit_limit(
            client_order_id=long_coid,
            venue="GATE",
            instrument_id="BTC_USDT-PERP.GATE",
            side="SELL",
            qty_contracts=D("8"),
            price=D("60000"),
            post_only=True,
            ioc=False,
            reduce_only=False,
        )
        assert (time.monotonic() - t0) < 0.08
        assert ack.status == "OPEN"
        _wait_until(
            lambda: any(m == "POST" and p.endswith("/orders") and (b or {}).get("text") == expected_text for m, p, b in rest_calls)
        )
        placed_body = next(b for m, p, b in rest_calls if m == "POST" and p.endswith("/orders") and (b or {}).get("text") == expected_text)
        assert placed_body["size"] == "-8"
        assert placed_body["tif"] == "poc"
        assert placed_body["reduce_only"] is False

        # Partial fill via futures.orders (-8 total, -3 left -> 5 contracts = 0.0005 base_qty)
        srv.send_json(
            {
                "channel": "futures.orders",
                "event": "update",
                "result": [
                    {
                        "id": "91001",
                        "contract": "BTC_USDT",
                        "size": "-8",
                        "left": "-3",
                        "status": "open",
                        "fill_price": "60000.0",
                        "text": expected_text,
                    }
                ],
            }
        )
        _wait_until(lambda: gw.poll_order(client_order_id=long_coid, venue="GATE", instrument_id="BTC_USDT-PERP.GATE").status == "PARTIAL")
        part_ack = gw.poll_order(client_order_id=long_coid, venue="GATE", instrument_id="BTC_USDT-PERP.GATE")
        assert part_ack.filled_base_qty == D("0.0005")

        # Complete fill via futures.usertrades (size "-3" -> 0.0003; total 0.0008 == 8 * 0.0001 -> FILLED!)
        srv.send_json(
            {
                "channel": "futures.usertrades",
                "event": "update",
                "result": [
                    {
                        "id": "gt-tr-1",
                        "order_id": "91001",
                        "text": expected_text,
                        "size": "-5",
                        "price": "60000.0",
                        "fee": "0.015",
                        "point_fee": "0",
                        "fee_currency": "USDT",
                    },
                    {
                        "id": "gt-tr-2",
                        "order_id": "91001",
                        "text": expected_text,
                        "size": "-3",
                        "price": "60010.0",
                        "fee": "0.009",
                        "point_fee": "0",
                        "fee_currency": "USDT",
                    },
                ],
            }
        )
        _wait_until(lambda: gw.poll_order(client_order_id=long_coid, venue="GATE", instrument_id="BTC_USDT-PERP.GATE").status == "FILLED")
        full_ack = gw.poll_order(client_order_id=long_coid, venue="GATE", instrument_id="BTC_USDT-PERP.GATE")
        assert full_ack.filled_base_qty == D("0.0008")
        assert full_ack.fee_usd == D("0.024")

        # Missing multiplier fetches /contracts fallback and scales ETH_USDT (0.01) accurately
        gw.submit_market(
            client_order_id="eth-mkt-1",
            venue="GATE",
            instrument_id="ETH_USDT-PERP.GATE",
            side="BUY",
            qty_contracts=D("5"),
            reduce_only=True,
        )
        _wait_until(lambda: any(m == "POST" and p.endswith("/orders") and (b or {}).get("text") == "t-eth-mkt-1" for m, p, b in rest_calls))
        assert mode_state["contracts_fetched"] >= 1
        eth_body = next(b for m, p, b in rest_calls if m == "POST" and p.endswith("/orders") and (b or {}).get("text") == "t-eth-mkt-1")
        assert eth_body["price"] == "0" and eth_body["tif"] == "ioc" and eth_body["size"] == "5" and eth_body["reduce_only"] is True

        # Non-USDT / point_fee > 0 marks fee_invalid=True (fee_usd=None)
        gw._apply_fill_rows(
            [
                {
                    "id": "gt-tr-pt",
                    "order_id": "91002",
                    "text": "t-eth-mkt-1",
                    "size": "5",
                    "price": "3000",
                    "fee": "0",
                    "point_fee": "0.05",
                    "fee_currency": "POINT",
                }
            ],
            emit_event=True,
        )
        eth_ack = gw.poll_order(client_order_id="eth-mkt-1", venue="GATE", instrument_id="ETH_USDT-PERP.GATE")
        assert eth_ack.filled_base_qty == D("0.05")
        assert eth_ack.fee_usd is None
        assert any(e.client_order_id == "eth-mkt-1" and e.fee_invalid for e in gw.drain_events())

        # Unresolvable multiplier fails closed (never assumes 1)
        gw.submit_limit(
            client_order_id="unknown-mult-1",
            venue="GATE",
            instrument_id="UNKNOWN_USDT-PERP.GATE",
            side="BUY",
            qty_contracts=D("10"),
            price=D("1"),
            post_only=True,
            ioc=False,
            reduce_only=False,
        )
        _wait_until(lambda: gw.poll_order(client_order_id="unknown-mult-1", venue="GATE", instrument_id="UNKNOWN_USDT-PERP.GATE").status == "REJECTED")
        assert gw.poll_order(client_order_id="unknown-mult-1", venue="GATE", instrument_id="UNKNOWN_USDT-PERP.GATE").reason == "gate_missing_quanto_multiplier"

        # Definite ORDER_POC_IMMEDIATE reject
        mode_state["place_mode"] = "poc_reject"
        gw.submit_limit(
            client_order_id="coid-poc",
            venue="GATE",
            instrument_id="BTC_USDT-PERP.GATE",
            side="BUY",
            qty_contracts=D("2"),
            price=D("60000"),
            post_only=True,
            ioc=False,
            reduce_only=False,
        )
        _wait_until(lambda: gw.poll_order(client_order_id="coid-poc", venue="GATE", instrument_id="BTC_USDT-PERP.GATE").status == "REJECTED")

        # Uncertain submit -> stays OPEN, missing -> 2x 404 rejects
        mode_state["place_mode"] = "uncertain_live"
        gw.submit_limit(
            client_order_id="coid-uncertain",
            venue="GATE",
            instrument_id="BTC_USDT-PERP.GATE",
            side="BUY",
            qty_contracts=D("8"),
            price=D("60000"),
            post_only=False,
            ioc=False,
            reduce_only=False,
        )
        _wait_until(lambda: any(m == "GET" and encode_gate_client_text("coid-uncertain") in p for m, p, _ in rest_calls))
        assert gw.poll_order(client_order_id="coid-uncertain", venue="GATE", instrument_id="BTC_USDT-PERP.GATE").status == "OPEN"

        mode_state["place_mode"] = "uncertain_missing"
        gw.submit_limit(
            client_order_id="coid-missing",
            venue="GATE",
            instrument_id="BTC_USDT-PERP.GATE",
            side="BUY",
            qty_contracts=D("8"),
            price=D("60000"),
            post_only=False,
            ioc=False,
            reduce_only=False,
        )
        _wait_until(lambda: gw._orders["coid-missing"].not_found_confirmations == 1)
        assert gw.poll_order(client_order_id="coid-missing", venue="GATE", instrument_id="BTC_USDT-PERP.GATE").status == "OPEN"
        with gw._orders_lock:
            gw._orders["coid-missing"].last_resync_ts -= gw.resync_interval_secs
        gw._resync_non_terminal_sync(force=True)
        assert gw.poll_order(client_order_id="coid-missing", venue="GATE", instrument_id="BTC_USDT-PERP.GATE").status == "REJECTED"

        # Cancel ORDER_NOT_FOUND race recovers FILLED + scaled base_qty + my_trades USDT fee
        mode_state["place_mode"] = "ok"
        mode_state["cancel_mode"] = "already_filled"
        gw.submit_limit(
            client_order_id="coid-race-fill",
            venue="GATE",
            instrument_id="BTC_USDT-PERP.GATE",
            side="SELL",
            qty_contracts=D("10"),
            price=D("60000"),
            post_only=True,
            ioc=False,
            reduce_only=True,
        )
        _wait_until(lambda: any(m == "POST" and p.endswith("/orders") and (b or {}).get("text") == encode_gate_client_text("coid-race-fill") for m, p, b in rest_calls))
        gw.drain_events()
        gw.cancel_order(client_order_id="coid-race-fill", venue="GATE", instrument_id="BTC_USDT-PERP.GATE")
        _wait_until(lambda: gw.poll_order(client_order_id="coid-race-fill", venue="GATE", instrument_id="BTC_USDT-PERP.GATE").status == "FILLED")
        race_ack = gw.poll_order(client_order_id="coid-race-fill", venue="GATE", instrument_id="BTC_USDT-PERP.GATE")
        assert race_ack.filled_base_qty == D("0.0010")
        assert race_ack.fee_usd == D("0.03")
        assert not any(e.client_order_id == "coid-race-fill" and e.cancel_rejected for e in gw.drain_events())

        # Cancel rejected while still open -> emits cancel_rejected=True
        mode_state["cancel_mode"] = "reject_still_open"
        gw.submit_limit(
            client_order_id="coid-cancel-rej",
            venue="GATE",
            instrument_id="BTC_USDT-PERP.GATE",
            side="BUY",
            qty_contracts=D("8"),
            price=D("60000"),
            post_only=True,
            ioc=False,
            reduce_only=False,
        )
        _wait_until(lambda: any(m == "POST" and p.endswith("/orders") and (b or {}).get("text") == encode_gate_client_text("coid-cancel-rej") for m, p, b in rest_calls))
        gw.cancel_order(client_order_id="coid-cancel-rej", venue="GATE", instrument_id="BTC_USDT-PERP.GATE")
        rej_evts: list[GateGatewayEvent] = []

        def _got_rej() -> bool:
            rej_evts.extend(gw.drain_events())
            return any(e.client_order_id == "coid-cancel-rej" and e.cancel_rejected for e in rej_evts)

        _wait_until(_got_rej)
    finally:
        gw.stop(timeout=2.0)
        srv.stop()
    assert not gw.alive()


def test_account_reader_gate_positions_quanto_orders_equity_funding_and_toctou() -> None:
    env = {"GATE_API_KEY": "gate-k-1", "GATE_API_SECRET": "gate-sec-1"}
    t0 = 1_800_000_000
    seen_headers: list[dict[str, str]] = []

    def ok_http(method: str, url: str, *, headers=None, body=None, timeout=10.0) -> Any:
        seen_headers.append(dict(headers or {}))
        if url.endswith("/futures/usdt/contracts"):
            assert headers and headers.get("X-Gate-Size-Decimal") == "1"
            return [
                {
                    "name": "ETH_USDT",
                    "type": "direct",
                    "status": "trading",
                    "quanto_multiplier": "0.01",
                    "order_price_round": "0.05",
                    "order_size_min": "1",
                    "enable_decimal": False,
                }
            ]
        assert headers and headers.get("KEY") == "gate-k-1" and "SIGN" in headers and headers.get("X-Gate-Size-Decimal") == "1"
        if "/futures/usdt/accounts" in url:
            return {
                "currency": "USDT",
                "in_dual_mode": False,
                "position_mode": "single",
                "total": "1000.00",
                "unrealised_pnl": "25.00",
                "available": "820.00",
                "position_margin": "150.00",
                "order_margin": "55.00",
            }
        if "/futures/usdt/positions" in url:
            return [
                {"contract": "BTC_USDT", "size": "15", "mode": "single"},
                {"contract": "ETH_USDT", "size": "-25", "mode": "single"},
                {"contract": "SOL_USDT", "size": "0", "mode": "single"},
            ]
        if "/futures/usdt/orders" in url:
            if "offset=0" in url:
                return [{"id": f"ord-{i}", "contract": "BTC_USDT", "status": "open"} for i in range(100)]
            return [{"id": "ord-100", "contract": "BTC_USDT", "status": "open"}]
        if "/futures/usdt/price_orders" in url:
            return [{"id": 5001, "status": "open", "initial": {"contract": "ETH_USDT", "size": 5}}]
        if "/futures/usdt/autoorder/v1/trail/list" in url:
            return {"code": 0, "message": "SUCCESS", "data": {"orders": [], "total": 0}}
        if "/futures/usdt/account_book" in url:
            if "offset=0" in url:
                return [
                    {"id": "fb-1", "time": t0 + 3600, "change": "0.45", "type": "fund", "text": "BTC_USDT:901"}
                    for _ in range(100)
                ]
            return [{"id": "fb-2", "time": t0 + 3600, "change": "-0.12", "type": "fund", "text": "ETH_USDT:902"}]
        raise AssertionError(f"unexpected {method} {url}")

    reader = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=ok_http)
    # Inject BTC_USDT multiplier, force ETH_USDT to fall back to /contracts
    snap = reader.fetch_startup_snapshot(("GATE",), gate_multipliers={"BTC_USDT-PERP.GATE": D("0.0001")})
    assert snap.positions == {
        ("GATE", "BTC_USDT-PERP.GATE"): D("0.0015"),
        ("GATE", "ETH_USDT-PERP.GATE"): D("-0.25"),
    }
    assert snap.open_orders == {
        ("GATE", "BTC_USDT-PERP.GATE"): 101,
        ("GATE", "ETH_USDT-PERP.GATE"): 1,
    }

    eq = reader.fetch_venue_equity("GATE", now_s=t0 + 600)
    assert eq == VenueEquitySnapshot("GATE", D("1000.00"), D("1025.00"), D("820.00"), D("0.200000"), t0 + 600)

    bills = reader.fetch_venue_funding_bills("GATE", start_ts=t0, end_ts=t0 + 7200)
    assert {b.bill_id for b in bills} == {"fb-1", "fb-2"}
    assert any(b.symbol == "ETH" and b.funding_usd == D("-0.12") and b.instrument_id == "ETH_USDT-PERP.GATE" for b in bills)

    # Missing multiplier even after /contracts fails closed (never defaults to 1)
    with pytest.raises(StartupSnapshotError, match="quanto_multiplier"):
        CarryStartupAccountReader(
            environment="mainnet",
            environ=env,
            http_request=lambda m, u, **kw: ([] if u.endswith("/contracts") else ok_http(m, u, **kw)),
        ).fetch_startup_snapshot(("GATE",))

    # Dual mode fail-closed
    with pytest.raises(StartupSnapshotError, match="in_dual_mode"):
        CarryStartupAccountReader(
            environment="mainnet",
            environ=env,
            http_request=lambda *_a, **_kw: {"in_dual_mode": True, "currency": "USDT"},
        ).fetch_startup_snapshot(("GATE",))

    # TOCTOU position change fail-closed
    pos_calls = [0]

    def race_http(method: str, url: str, **kw):
        if "/futures/usdt/positions" in url:
            pos_calls[0] += 1
            return [{"contract": "BTC_USDT", "size": "10" if pos_calls[0] == 1 else "12", "mode": "single"}]
        return ok_http(method, url, **kw)

    with pytest.raises(StartupSnapshotError, match="positions changed"):
        CarryStartupAccountReader(environment="mainnet", environ=env, http_request=race_http).fetch_startup_snapshot(
            ("GATE",), gate_multipliers={"BTC_USDT": D("0.0001")}
        )


def test_seven_venue_readonly_and_live_routing_runtime_e2e(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert ACCOUNT_READABLE_VENUES == frozenset({"HL", "LIGHTER", "OKX", "BYBIT", "BITGET", "BINANCE", "GATE"})
    assert PAPER_ONLY_ACCOUNT_VENUES == frozenset()
    assert PAPER_ONLY_VENUES == frozenset()

    # Load 7-venue paper config & promote copies to readonly and live without modifying config/carry-live.toml
    base_7v = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")
    ro_7v = replace(base_7v, mode="readonly", state_path=tmp_path / "ro_7v.sqlite3")
    live_7v = replace(
        base_7v,
        mode="live",
        state_path=tmp_path / "live_7v.sqlite3",
        policy=replace(base_7v.policy, max_entry_price_range_pct=D("0"), price_range_window_mins=0),
    )

    assert build_execution_clients(replace(live_7v, venues=("BITGET", "BINANCE", "GATE")), environ={}) == []
    assert build_data_clients(replace(live_7v, venues=("BITGET", "BINANCE", "GATE"))) == []

    # RoutingVenueGateway routes BITGET, BINANCE, GATE separately and delegates others to native_gateway
    native_stub = DelayedAsyncVenueGateway()
    bg_gw = BitgetVenueGateway(
        environ={"BITGET_API_KEY": "k", "BITGET_API_SECRET": "s", "BITGET_API_PASSPHRASE": "p"},
        rest_request=lambda m, p, b: (
            {"code": "00000", "data": {"posMode": "one_way_mode", "marginMode": "crossed"}}
            if "/account/account" in p
            else (
                {"code": "00000", "data": []}
                if "/isolated-symbols" in p
                else {"code": "00000", "data": {"orderId": "BG-1"}}
            )
        ),
        enable_ws=False,
    )
    bn_gw = BinanceVenueGateway(
        environ={"BINANCE_API_KEY": "k", "BINANCE_API_SECRET": "s"},
        rest_request=lambda m, p, b: (
            {"dualSidePosition": False}
            if "/positionSide/dual" in p
            else (
                {"canTrade": True, "totalWalletBalance": "100"}
                if "/v2/account" in p
                else {"orderId": "BN-1", "status": "NEW", "executedQty": "0"}
            )
        ),
        enable_ws=False,
    )
    gt_gw = GateVenueGateway(
        environ={"GATE_API_KEY": "k", "GATE_API_SECRET": "s"},
        contract_multipliers={"BTC_USDT": D("0.0001"), "SOL_USDT": D("1")},
        rest_request=lambda m, p, b: (
            {"in_dual_mode": False, "position_mode": "single", "currency": "USDT"}
            if "/accounts" in p
            else {"id": "GT-1", "contract": (b or {}).get("contract", "BTC_USDT"), "size": (b or {}).get("size", "8"), "left": (b or {}).get("size", "8"), "status": "open", "text": (b or {}).get("text", "")}
        ),
        enable_ws=False,
    )
    router = RoutingVenueGateway(
        native_gateway=native_stub,
        venue_gateways={"BITGET": bg_gw, "BINANCE": bn_gw, "GATE": gt_gw},
    )
    router.submit_limit(
        client_order_id="r-hl", venue="HL", instrument_id="BTC-USD-PERP.HYPERLIQUID",
        side="BUY", qty_contracts=D("0.001"), price=D("60000"), post_only=True, ioc=False, reduce_only=False,
    )
    router.submit_limit(
        client_order_id="r-bn", venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE",
        side="BUY", qty_contracts=D("0.001"), price=D("60000"), post_only=True, ioc=False, reduce_only=False,
    )
    router.submit_limit(
        client_order_id="r-gt", venue="GATE", instrument_id="BTC_USDT-PERP.GATE",
        side="SELL", qty_contracts=D("10"), price=D("60000"), post_only=True, ioc=False, reduce_only=False,
    )
    assert len(native_stub.submitted) == 1
    assert bn_gw.poll_order(client_order_id="r-bn", venue="BINANCE", instrument_id="BTCUSDT-PERP.BINANCE").client_order_id == "r-bn"
    assert gt_gw.poll_order(client_order_id="r-gt", venue="GATE", instrument_id="BTC_USDT-PERP.GATE").client_order_id == "r-gt"

    # Readonly 7-venue strategy instantiates without private gateways and reconciles cleanly
    led_ro = CarryLedger(ro_7v.state_path, ro_7v.fingerprint(), ledger_domain="live")
    seen_mults: list[dict[str, Decimal] | None] = []
    strat_ro = _create_carry_strategy(
        ro_7v,
        led_ro,
        mode="readonly",
        account_reader=SimpleNamespace(
            fetch_startup_snapshot=lambda _v, *, okx_multipliers=None, gate_multipliers=None: (
                seen_mults.append(gate_multipliers),
                VenueAccountSnapshot({}, {}),
            )[1]
        ),
    )
    monkeypatch.setattr(
        type(strat_ro),
        "log",
        property(lambda _s: SimpleNamespace(info=lambda *_: None, warning=lambda *_: None, error=lambda *_: None, debug=lambda *_: None)),
    )
    assert strat_ro.bitget_gateway is None and strat_ro.binance_gateway is None and strat_ro.gate_gateway is None
    strat_ro.feed._gate_specs = {
        "BTC_USDT-PERP.GATE": InstrumentSpec("BTC_USDT-PERP.GATE", "GATE", size_increment=D("1"), contract_multiplier=D("0.0001"), price_increment=D("0.1"))
    }
    strat_ro._reconcile_on_start()
    assert strat_ro.reconciled is True
    assert seen_mults == [{"BTC_USDT-PERP.GATE": D("0.0001")}]
    strat_ro.on_stop()
    led_ro.close()

    # Live 7-venue preflight fail-closed on Binance/Gate
    led_fail = CarryLedger(tmp_path / "fail_live.sqlite3", live_7v.fingerprint(), ledger_domain="live")
    bad_gt = GateVenueGateway(
        environ={"GATE_API_KEY": "k", "GATE_API_SECRET": "s"},
        rest_request=lambda *_a, **_kw: {"in_dual_mode": True, "currency": "USDT"},
        enable_ws=False,
    )
    strat_fail = _create_carry_strategy(
        live_7v,
        led_fail,
        mode="live",
        account_reader=SimpleNamespace(fetch_startup_snapshot=lambda *_a, **_kw: VenueAccountSnapshot({}, {})),
        bitget_gateway=bg_gw,
        binance_gateway=bn_gw,
        gate_gateway=bad_gt,
    )
    monkeypatch.setattr(
        type(strat_fail),
        "log",
        property(lambda _s: SimpleNamespace(info=lambda *_: None, warning=lambda *_: None, error=lambda *_: None, debug=lambda *_: None)),
    )
    strat_fail._reconcile_on_start()
    assert strat_fail.reconciled is False and led_fail.is_reconcile_halted()[0] is True
    strat_fail.on_stop()
    led_fail.close()

    # Live 7-venue strategy routes order via RoutingVenueGateway + drains Binance/Gate fee & cancel_rejected events
    now_s = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: float(now_s))
    led_live = CarryLedger(live_7v.state_path, live_7v.fingerprint(), ledger_domain="live")
    bn_gw.start()
    gt_gw.start()
    strat_live = _create_carry_strategy(
        live_7v,
        led_live,
        mode="live",
        account_reader=SimpleNamespace(fetch_startup_snapshot=lambda *_a, **_kw: VenueAccountSnapshot({}, {})),
        bitget_gateway=bg_gw,
        binance_gateway=bn_gw,
        gate_gateway=gt_gw,
    )
    monkeypatch.setattr(
        type(strat_live),
        "log",
        property(lambda _s: SimpleNamespace(info=lambda *_: None, warning=lambda *_: None, error=lambda *_: None, debug=lambda *_: None)),
    )
    spec_bn = InstrumentSpec("SOLUSDT-PERP.BINANCE", "BINANCE", size_increment=D("0.01"), min_quantity=D("0.01"), price_increment=D("0.01"))
    spec_gt = InstrumentSpec("SOL_USDT-PERP.GATE", "GATE", size_increment=D("0.1"), contract_multiplier=D("1"), min_quantity=D("0.1"), price_increment=D("0.01"))
    strat_live.gateway = router
    strat_live.controller.gateway = router
    strat_live._reconcile_on_start()
    assert strat_live.reconciled is True
    strat_live._specs_from_cache = lambda: {spec_bn.instrument_id: spec_bn, spec_gt.instrument_id: spec_gt}
    strat_live.live_quotes = {
        spec_bn.instrument_id: (99.95, 100.00),
        spec_gt.instrument_id: (100.15, 100.20),
    }
    strat_live.live_mids = {spec_bn.instrument_id: 99.975, spec_gt.instrument_id: 100.175}
    strat_live.live_mid_ts = {spec_bn.instrument_id: float(now_s), spec_gt.instrument_id: float(now_s)}
    cand = evaluate_entry_candidates(
        {
            "SOL": {
                "BINANCE": LegMarketInfo(
                    venue="BINANCE", symbol="SOL", raw_symbol="SOLUSDT", instrument_id=spec_bn.instrument_id,
                    asset_class="CRYPTO", interval_h=8, next_settle_ts=now_s + 7200, r8_bps_h=0.0, r24_bps_h=0.0,
                    current_rate_bps_h=0.0, predicted_rate_bps_h=0.0, mark_price=99.975, prev_1h_price=99.975, bid=99.95, ask=100.00,
                    vol24_usd=100_000_000.0, vol1h_usd=5_000_000.0, fetched_ts=now_s, oi_usd=500_000_000.0,
                ),
                "GATE": LegMarketInfo(
                    venue="GATE", symbol="SOL", raw_symbol="SOL_USDT", instrument_id=spec_gt.instrument_id,
                    asset_class="CRYPTO", interval_h=8, next_settle_ts=now_s + 7200, r8_bps_h=3.0, r24_bps_h=3.0,
                    current_rate_bps_h=3.0, predicted_rate_bps_h=3.0, mark_price=100.175, prev_1h_price=100.175, bid=100.15, ask=100.20,
                    vol24_usd=100_000_000.0, vol1h_usd=5_000_000.0, fetched_ts=now_s, oi_usd=500_000_000.0,
                ),
            }
        },
        open_symbols=set(),
        venue_notional_used={},
        excluded_symbols=set(),
        policy=live_7v.policy,
        risk=live_7v.risk,
        now_s=now_s,
    )[0]
    try:
        pid, err = strat_live.controller.start_entry(cand, specs=strat_live._specs_from_cache(), now_s=now_s)
        assert err is None and pid is not None
        mk_row = led_live.conn.execute("SELECT client_order_id, venue FROM orders WHERE position_id=?", (pid,)).fetchone()
        assert mk_row is not None
        mk_coid = str(mk_row["client_order_id"])
        mk_venue = str(mk_row["venue"])
        assert mk_venue in ("BINANCE", "GATE")

        # Push realized fee from Gate/Binance into _drain_external_events -> persisted on ledger order
        if mk_venue == "GATE":
            gt_gw._enqueue_event(GateGatewayEvent(client_order_id=mk_coid, fee_usd=D("0.012")))
        else:
            bn_gw._enqueue_event(BinanceGatewayEvent(client_order_id=mk_coid, fee_usd=D("0.012")))
        strat_live._drain_external_events()
        fee_row = led_live.conn.execute("SELECT fee_usd FROM orders WHERE client_order_id=?", (mk_coid,)).fetchone()
        assert D(fee_row["fee_usd"]) == D("0.012")
    finally:
        strat_live.on_stop()
        bg_gw.stop(timeout=2.0)
        bn_gw.stop(timeout=2.0)
        gt_gw.stop(timeout=2.0)
        led_live.close()
    assert not bn_gw.alive() and not gt_gw.alive()


def test_gate_private_ws_preflight_caches_uid_and_retry_uses_uid_all_payload() -> None:
    env = {"GATE_API_KEY": "gt-key-1", "GATE_API_SECRET": "gt-sec-1"}
    ws_frames: list[dict[str, Any]] = []
    sub_counts: dict[str, int] = {}

    def on_ws_msg(ws: Any, raw: str | bytes) -> Any:
        obj = json.loads(raw)
        ws_frames.append(obj)
        ch = obj.get("channel")
        if ch == "futures.ping":
            return ws.send(json.dumps({"time": obj["time"], "channel": "futures.pong"}))
        if obj.get("event") == "subscribe":
            sub_counts[ch] = sub_counts.get(ch, 0) + 1
            if ch == "futures.usertrades" and sub_counts[ch] == 1:
                return ws.send(json.dumps({"time": obj["time"], "channel": ch, "event": "subscribe", "result": {"status": "fail"}}))
            return ws.send(json.dumps({"time": obj["time"], "channel": ch, "event": "subscribe", "result": {"status": "success"}}))
        return None

    srv = _LoopbackWsServer(on_message=on_ws_msg)
    srv.start()
    acct_calls = [0]

    def fake_rest(method: str, path: str, _body: dict[str, Any] | None) -> Any:
        if method == "GET" and path.endswith("/futures/usdt/accounts"):
            acct_calls[0] += 1
            return {"user": 555123, "in_dual_mode": False, "position_mode": "single", "currency": "USDT"}
        return {}

    gw = GateVenueGateway(
        environ=env,
        ws_url=srv.url,
        rest_request=fake_rest,
        ping_interval_secs=0.15,
        recv_timeout_secs=0.5,
        resync_interval_secs=5.0,
        reconnect_backoffs=(0.05,),
    )
    try:
        gw.preflight_check()
        assert acct_calls[0] == 1
        gw.start()
        _wait_until(lambda: gw._ws_subs_ready)
        # Cached user ID from preflight_check avoids extra /accounts call on WS startup
        assert acct_calls[0] == 1
        assert sub_counts.get("futures.usertrades", 0) == 2
        sub_frames = [f for f in ws_frames if f.get("event") == "subscribe"]
        assert len(sub_frames) >= 3
        assert all(f.get("payload") == ["555123", "!all"] for f in sub_frames)
    finally:
        gw.stop(timeout=2.0)
        srv.stop()


def test_account_reader_gate_trail_list_pagination_dedup_and_fail_closed() -> None:
    env = {"GATE_API_KEY": "gt-key-1", "GATE_API_SECRET": "gt-sec-1"}
    trail_urls: list[str] = []
    mode = {"trail_err": False}

    def ok_http(method: str, url: str, *, headers=None, body=None, timeout=10.0) -> Any:
        if "/futures/usdt/accounts" in url:
            return {"currency": "USDT", "in_dual_mode": False, "position_mode": "single"}
        if "/futures/usdt/positions" in url:
            return []
        if "/futures/usdt/orders" in url or "/futures/usdt/price_orders" in url:
            return []
        if "/futures/usdt/autoorder/v1/trail/list" in url:
            trail_urls.append(url)
            if mode["trail_err"]:
                return {"code": 1, "message": "ERR"}
            if "page_num=1" in url:
                return {
                    "code": 0,
                    "message": "SUCCESS",
                    "data": {
                        "orders": [
                            {"order_id": f"tr-{i}", "contract": "BTC_USDT", "status": "open", "is_finished": False}
                            for i in range(100)
                        ],
                        "total": 102,
                    },
                }
            return {
                "code": 0,
                "message": "SUCCESS",
                "data": {
                    "orders": [
                        {"order_id": "tr-99", "contract": "BTC_USDT", "status": "open", "is_finished": False},  # duplicate
                        {"order_id": "tr-100", "contract": "ETH_USDT", "status": "open", "is_finished": False},
                        {"order_id": "tr-101", "contract": "ETH_USDT", "status": "finished", "is_finished": True},
                        {"order_id": "tr-102", "contract": "SOL_USDT", "status": "cancelled"},
                    ],
                    "total": 102,
                },
            }
        raise AssertionError(f"unexpected {method} {url}")

    reader = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=ok_http)
    snap = reader.fetch_startup_snapshot(("GATE",))
    assert len(trail_urls) == 2
    assert "is_finished=false" in trail_urls[0] and "page_num=1" in trail_urls[0] and "page_size=100" in trail_urls[0]
    assert "page_num=2" in trail_urls[1]
    assert snap.open_orders == {
        ("GATE", "BTC_USDT-PERP.GATE"): 100,
        ("GATE", "ETH_USDT-PERP.GATE"): 1,
    }

    mode["trail_err"] = True
    with pytest.raises(StartupSnapshotError, match="GATE trail/list API error"):
        reader.fetch_startup_snapshot(("GATE",))

    # Malformed trail/list responses missing orders list MUST fail closed (never silently return empty)
    for bad_trail_payload in (
        {"code": 0, "data": {"total": 1}},
        {"code": 0, "data": {"orders": None, "total": 1}},
        {"code": 0},
    ):
        bad_reader = CarryStartupAccountReader(
            environment="mainnet",
            environ=env,
            http_request=lambda m, u, p=bad_trail_payload, **_kw: (
                p if "/futures/usdt/autoorder/v1/trail/list" in u else ok_http(m, u)
            ),
        )
        with pytest.raises(StartupSnapshotError, match="trail/list"):
            bad_reader.fetch_startup_snapshot(("GATE",))

    # Full page followed by terminal page with orders=None and total already reached MUST succeed
    def exact_100_trail_http(method: str, url: str, *, headers=None, body=None, timeout=10.0) -> Any:
        if "/futures/usdt/autoorder/v1/trail/list" in url:
            if "page_num=1" in url:
                return {
                    "code": 0,
                    "data": {
                        "orders": [
                            {"order_id": f"tr-{i}", "contract": "BTC_USDT", "status": "open", "is_finished": False}
                            for i in range(100)
                        ],
                        "total": 100,
                    },
                }
            return {"code": 0, "data": {"orders": None, "total": 100}}
        return ok_http(method, url, headers=headers, body=body, timeout=timeout)

    snap_100 = CarryStartupAccountReader(
        environment="mainnet", environ=env, http_request=exact_100_trail_http
    ).fetch_startup_snapshot(("GATE",))
    assert snap_100.open_orders == {("GATE", "BTC_USDT-PERP.GATE"): 100}


def test_account_reader_gate_equity_margin_ratio_variants() -> None:
    env = {"GATE_API_KEY": "gt-key-1", "GATE_API_SECRET": "gt-sec-1"}
    payloads = [
        # Variant 1: newer Gate payload omitting position_margin with cross_initial_margin + order_margin=0
        {"currency": "USDT", "total": "100", "available": "60", "cross_initial_margin": "40", "order_margin": "0"},
        # Variant 2: cross_initial_margin + cross_order_margin
        {"currency": "USDT", "total": "100", "available": "60", "cross_initial_margin": "30", "cross_order_margin": "10"},
        # Variant 3: incomplete components (only order_margin=0) -> derived from equity - available
        {"currency": "USDT", "total": "100", "available": "60", "order_margin": "0"},
        # Variant 4: legacy position_margin + order_margin
        {
            "currency": "USDT",
            "total": "300",
            "unrealised_pnl": "10",
            "available": "248",
            "position_margin": "50",
            "order_margin": "12",
            "cross_initial_margin": "0",
            "cross_order_margin": "0",
        },
        # Variant 5: isolated_position_margin=40 with zero cross fields and no legacy position_margin
        {
            "currency": "USDT",
            "total": "100",
            "available": "60",
            "cross_initial_margin": "0",
            "cross_order_margin": "0",
            "isolated_position_margin": "40",
        },
        # Variant 6: cross fields 0 without isolated_position_margin / in_cross_margin_mode -> derived from equity - available
        {
            "currency": "USDT",
            "total": "100",
            "available": "60",
            "cross_initial_margin": "0",
            "cross_order_margin": "0",
        },
        # Variant 7: legacy=0 with cross_initial_margin=40 and isolated/mode omitted (even if available differs)
        {
            "currency": "USDT",
            "total": "100",
            "available": "100",
            "cross_initial_margin": "40",
            "cross_order_margin": "0",
            "position_margin": "0",
            "order_margin": "0",
        },
    ]
    expected_ratios = [
        D("0.400000"),
        D("0.400000"),
        D("0.400000"),
        D("0.200000"),
        D("0.400000"),
        D("0.400000"),
        D("0.400000"),
    ]
    for acct_payload, exp_ratio in zip(payloads, expected_ratios):
        reader = CarryStartupAccountReader(
            environment="mainnet",
            environ=env,
            http_request=lambda *_a, p=acct_payload, **_kw: p,
        )
        eq = reader.fetch_venue_equity("GATE", now_s=1_800_000_000)
        assert eq.margin_ratio == exp_ratio

    # Variant 8: cross_margin_balance fallback without total must NOT deduct isolated_position_margin
    cross_only_payload = {
        "currency": "USDT",
        "cross_margin_balance": "60",
        "cross_initial_margin": "0",
        "cross_order_margin": "0",
        "isolated_position_margin": "40",
    }
    eq_cross = CarryStartupAccountReader(
        environment="mainnet",
        environ=env,
        http_request=lambda *_a, **_kw: cross_only_payload,
    ).fetch_venue_equity("GATE", now_s=1_800_000_000)
    assert eq_cross.available_margin_usd == D("60")
    assert eq_cross.margin_ratio == D("0.000000")


def test_gate_preflight_uid_fallback_to_account_detail_and_fail_closed() -> None:
    env = {"GATE_API_KEY": "gt-key-1", "GATE_API_SECRET": "gt-sec-1"}
    seen_paths: list[str] = []

    def fallback_rest(method: str, path: str, _body: dict[str, Any] | None) -> Any:
        seen_paths.append(path)
        if path.endswith("/futures/usdt/accounts"):
            return {"in_dual_mode": False, "position_mode": "single", "currency": "USDT"}
        if path == "/api/v4/account/detail":
            return {"user_id": 777888}
        raise AssertionError(f"unexpected {method} {path}")

    gw = GateVenueGateway(environ=env, rest_request=fallback_rest, enable_ws=True)
    gw.preflight_check()
    assert seen_paths == ["/api/v4/futures/usdt/accounts", "/api/v4/account/detail"]
    assert gw._resolve_user_id_sync() == "777888"

    for bad_det in ({}, {"user_id": []}, {"user_id": "abc"}, {"user_id": 0}, {"user_id": True}):
        def missing_uid_rest(method: str, path: str, _body: dict[str, Any] | None, d=bad_det) -> Any:
            if path.endswith("/futures/usdt/accounts"):
                return {"in_dual_mode": False, "position_mode": "single", "currency": "USDT"}
            if path == "/api/v4/account/detail":
                return d
            raise AssertionError(f"unexpected {method} {path}")

        gw_missing = GateVenueGateway(environ=env, rest_request=missing_uid_rest, enable_ws=True)
        with pytest.raises(GatePreflightError, match="user id"):
            gw_missing.preflight_check()
