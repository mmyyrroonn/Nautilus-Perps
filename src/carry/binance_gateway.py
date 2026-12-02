"""Lightweight async Python Binance USDT-M Futures execution gateway."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
import hmac
import http.client
import json
import os
import queue
import ssl
import threading
import time
from typing import Any, Callable, Mapping
import urllib.parse

import websockets

from .binance_public import (
    BINANCE_REST_BASE,
    BINANCE_TESTNET_REST_BASE,
    binance_instrument_id,
    binance_raw_symbol,
)
from .executor import OrderAck, TERMINAL_ORDER_STATUSES, VenueGateway

BINANCE_WS_PRIVATE_MAINNET = "wss://fstream.binance.com/private/ws"
BINANCE_WS_PRIVATE_TESTNET = "wss://fstream.binancefuture.com/private/ws"
_BINANCE_SYSTEM_CLIENT_OID_PREFIXES = ("autoclose-", "adl_", "settlement_")
_STABLECOIN_FEE_CCYS = frozenset({"USD", "USDT", "USDC"})
_USER_AGENT = "Mozilla/5.0 (compatible; NautilusPerpsCarry/1.0)"
_BINANCE_NOT_FOUND_CODES = frozenset({-2013})
_BINANCE_AMBIGUOUS_CODES = frozenset({-1000, -1001, -1003, -1006, -1007, -1008, -1016, -4116})
_BINANCE_DEFINITE_PLACE_REJECT_CODES = frozenset(
    {
        -1013,
        -1021,
        -1100,
        -1101,
        -1102,
        -1103,
        -1104,
        -1105,
        -1106,
        -1111,
        -1114,
        -1115,
        -1116,
        -1117,
        -1118,
        -1119,
        -1120,
        -1121,
        -1125,
        -1130,
        -2010,
        -2014,
        -2015,
        -2018,
        -2019,
        -2020,
        -2021,
        -2022,
        -2024,
        -2025,
        -2027,
        -2028,
        -4000,
        -4001,
        -4002,
        -4003,
        -4004,
        -4005,
        -4006,
        -4007,
        -4014,
        -4015,
        -4016,
        -4024,
        -4028,
        -4045,
        -4061,
        -4131,
        -4164,
        -4183,
        -4184,
        -5022,
    }
)
_BINANCE_TRANSIENT_HTTP_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    BrokenPipeError,
    ConnectionResetError,
    EOFError,
)
_BINANCE_DEFINITE_MSG_TOKENS = (
    "post only",
    "post_only",
    "reduceonly",
    "reduce only",
    "insufficient",
    "invalid price",
    "invalid quantity",
    "precision",
    "min_notional",
    "notional",
    "invalid symbol",
    "position side",
    "margin is insufficient",
)
_BINANCE_AMBIGUOUS_MSG_TOKENS = (
    "timeout",
    "timed out",
    "unknown",
    "system error",
    "system busy",
    "duplicate",
    "already exists",
    "internal error",
)


class BinancePreflightError(RuntimeError):
    """Raised when Binance USDT-M account preflight checks fail."""


class BinanceTransportError(RuntimeError):
    """Sanitized Binance REST/WS transport error."""


@dataclass(frozen=True)
class BinanceGatewayEvent:
    """Thread-safe event drained by CarryStrategy on the Nautilus main thread."""

    client_order_id: str
    fee_usd: Decimal | None = None
    fee_invalid: bool = False
    cancel_rejected: bool = False
    fee_cleared: bool = False


def binance_credential_keys(environment: str) -> tuple[str, str]:
    """Return environment-isolated Binance Futures API credential env var names."""
    if environment == "mainnet":
        return ("BINANCE_API_KEY", "BINANCE_API_SECRET")
    if environment == "testnet":
        return ("BINANCE_TESTNET_API_KEY", "BINANCE_TESTNET_API_SECRET")
    raise ValueError(f"unsupported environment: {environment!r}")


def binance_rest_base_url(environment: str) -> str:
    """Return Binance USDT-M REST base URL for the requested environment."""
    if environment == "mainnet":
        return BINANCE_REST_BASE
    if environment == "testnet":
        return BINANCE_TESTNET_REST_BASE
    raise ValueError(f"unsupported environment: {environment!r}")


def binance_private_ws_base_url(environment: str) -> str:
    """Return Binance USDT-M private User Data Stream WebSocket base URL."""
    if environment == "mainnet":
        return BINANCE_WS_PRIVATE_MAINNET
    if environment == "testnet":
        return BINANCE_WS_PRIVATE_TESTNET
    raise ValueError(f"unsupported environment: {environment!r}")


def binance_ws_base_url(environment: str) -> str:
    """Return Binance USDT-M private User Data Stream WebSocket base URL."""
    return binance_private_ws_base_url(environment)


def binance_rest_headers(*, api_key: str) -> dict[str, str]:
    """Generate Binance Futures REST auth header."""
    return {"X-MBX-APIKEY": api_key}


def _format_decimal_plain(value: Decimal) -> str:
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if dec == 0:
        return "0"
    text = format(dec.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _serialize_param_val(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, Decimal):
        return _format_decimal_plain(val)
    return str(val)


def binance_signed_query(
    params: Mapping[str, Any] | None,
    *,
    api_secret: str,
    ts_ms: int | None = None,
    recv_window: int = 5000,
) -> str:
    """Build HMAC-SHA256 signed query string for Binance Futures REST requests."""
    items: list[tuple[str, str]] = []
    if params:
        for k in sorted(params.keys(), key=str):
            ks = str(k)
            if ks in ("signature", "timestamp", "recvWindow"):
                continue
            v = params[k]
            if v is None:
                continue
            vs = _serialize_param_val(v)
            if vs == "":
                continue
            items.append((ks, vs))
    if recv_window > 0:
        items.append(("recvWindow", str(int(recv_window))))
    ts = int(time.time() * 1000) if ts_ms is None else int(ts_ms)
    items.append(("timestamp", str(ts)))
    qs = urllib.parse.urlencode(items)
    sig = hmac.new(api_secret.encode("utf-8"), qs.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{qs}&signature={sig}"


def _sanitize_code(code: Any) -> str:
    raw = str(code or "").strip()
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in ("_", "-"))
    return cleaned[:32] or "unknown"


def _parse_int_code(code: Any) -> int | None:
    if isinstance(code, bool) or code is None:
        return None
    try:
        return int(str(code).strip())
    except (TypeError, ValueError):
        return None


def _parse_optional_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        dec = Decimal(text)
    except Exception:
        return None
    return dec if dec.is_finite() else None


def _is_binance_definite_place_reject(code: Any, msg: Any = "", http_status: int = 400) -> bool:
    if http_status >= 500 or http_status in (408, 418, 429):
        return False
    code_int = _parse_int_code(code)
    msg_l = str(msg or "").lower()
    if code_int is None or code_int in _BINANCE_AMBIGUOUS_CODES:
        return False
    if any(tok in msg_l for tok in _BINANCE_AMBIGUOUS_MSG_TOKENS):
        return False
    if code_int in _BINANCE_DEFINITE_PLACE_REJECT_CODES:
        return True
    if 400 <= http_status < 500 and code_int < 0 and any(tok in msg_l for tok in _BINANCE_DEFINITE_MSG_TOKENS):
        return True
    return False


def _map_binance_order_status(raw_state: Any, filled_qty: Decimal) -> str:
    st = str(raw_state or "").strip().upper()
    if st == "FILLED":
        return "FILLED"
    if st == "PARTIALLY_FILLED":
        return "PARTIAL"
    if st in ("CANCELED", "CANCELLED", "EXPIRED", "EXPIRED_IN_MATCH"):
        return "CANCELED"
    if st == "REJECTED":
        return "REJECTED"
    if filled_qty > 0:
        return "PARTIAL"
    return "OPEN"


def _drain_queue_items(q: queue.Queue[Any], max_items: int) -> list[Any]:
    out: list[Any] = []
    limit = max(1, int(max_items))
    for _ in range(limit):
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            break
    return out


class _BinanceKeepAliveRestClient:
    """Thread-safe persistent HTTP(S) client with single-GET retry recovery and sanitized errors."""

    def __init__(self, base_url: str = BINANCE_REST_BASE, *, timeout_secs: float = 10.0) -> None:
        parsed = urllib.parse.urlsplit(base_url.rstrip("/"))
        if parsed.scheme not in ("https", "http") or not parsed.netloc or not parsed.hostname:
            raise ValueError(f"invalid Binance REST base URL: {base_url!r}")
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._timeout = max(0.5, float(timeout_secs))
        self._lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None

    def _new_conn(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._host,
                self._port,
                timeout=self._timeout,
                context=ssl.create_default_context(),
            )
        return http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)

    def _drop_conn_locked(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            self._drop_conn_locked()

    def request_json(
        self,
        method: str,
        path_and_query: str | Callable[[], str],
        *,
        headers: Mapping[str, str],
        body_str: str = "",
    ) -> tuple[int, Any]:
        method_up = method.upper()
        req_headers = {"User-Agent": _USER_AGENT, "Accept": "application/json", "Connection": "keep-alive"}
        req_headers.update(headers)
        body_bytes = body_str.encode("utf-8") if body_str else None
        with self._lock:
            for attempt in (0, 1):
                reused = self._conn is not None
                if self._conn is None:
                    self._conn = self._new_conn()
                conn = self._conn
                resolved_pq = path_and_query() if callable(path_and_query) else path_and_query
                req_path = f"{self._base_path}{resolved_pq}"
                try:
                    conn.request(method_up, req_path, body=body_bytes, headers=req_headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    conn_hdr = str(resp.getheader("Connection") or "").lower()
                    if conn_hdr == "close":
                        self._drop_conn_locked()
                except _BINANCE_TRANSIENT_HTTP_ERRORS as exc:
                    self._drop_conn_locked()
                    if method_up == "GET" and attempt == 0 and reused:
                        continue
                    raise BinanceTransportError(f"binance rest transport failed: {type(exc).__name__}") from None
                except (TimeoutError, OSError, ssl.SSLError, http.client.HTTPException) as exc:
                    self._drop_conn_locked()
                    raise BinanceTransportError(f"binance rest failed: {type(exc).__name__}") from None

                if resp.status >= 500 or resp.status in (408, 418, 429):
                    raise BinanceTransportError(f"binance rest http {resp.status}")

                try:
                    parsed = json.loads(raw)
                except Exception:
                    raise BinanceTransportError(f"binance rest invalid json (status={resp.status})") from None
                if not isinstance(parsed, (dict, list)):
                    raise BinanceTransportError(f"binance rest non-json-container response (status={resp.status})")
                return int(resp.status), parsed
        raise BinanceTransportError("binance rest transport exhausted")


@dataclass
class _TrackedOrder:
    client_order_id: str
    instrument_id: str
    raw_symbol: str
    side: str
    order_type: str
    qty_contracts: Decimal
    price: Decimal | None
    post_only: bool
    ioc: bool
    reduce_only: bool
    venue_order_id: str = ""
    status: str = "OPEN"
    filled_base_qty: Decimal = Decimal("0")
    avg_fill_price: Decimal | None = None
    reason: str | None = None
    fee_usd: Decimal | None = None
    fee_invalid: bool = False
    order_level_price_qty: Decimal = Decimal("0")
    fee_backfill_attempts: int = 0
    last_fee_backfill_ts: float = 0.0
    seen_trade_ids: set[str] = field(default_factory=set)
    fee_by_trade_id: dict[str, Decimal] = field(default_factory=dict)
    filled_by_trade_id: dict[str, Decimal] = field(default_factory=dict)
    fill_notional_by_trade_id: dict[str, Decimal] = field(default_factory=dict)
    cancel_requested: bool = False
    cancel_in_place_handled: bool = False
    submit_uncertain: bool = False
    not_found_confirmations: int = 0
    uncertain_error_checks: int = 0
    terminal_ts: float | None = None
    last_resync_ts: float = 0.0

    def to_ack(self) -> OrderAck:
        return OrderAck(
            client_order_id=self.client_order_id,
            venue_order_id=self.venue_order_id,
            status=self.status,
            filled_base_qty=self.filled_base_qty,
            avg_fill_price=self.avg_fill_price,
            reason=self.reason,
            fee_usd=None if self.fee_invalid else self.fee_usd,
        )


class BinanceVenueGateway:
    """Non-blocking async Python Binance USDT-M Futures execution gateway implementing VenueGateway."""

    def __init__(
        self,
        *,
        environment: str = "mainnet",
        environ: Mapping[str, str] | None = None,
        rest_base_url: str | None = None,
        ws_url: str | None = None,
        rest_request: Callable[[str, str, dict[str, Any] | None], Any] | None = None,
        enable_ws: bool | None = None,
        ping_interval_secs: float = 30.0,
        recv_timeout_secs: float = 10.0,
        resync_interval_secs: float = 5.0,
        http_timeout_secs: float = 10.0,
        listen_key_keepalive_secs: float = 1800.0,
        reconnect_backoffs: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0),
        event_queue_maxsize: int = 10_000,
        log_queue_maxsize: int = 10_000,
        shutdown_drain_timeout_secs: float = 3.0,
        uncertain_error_max_checks: int = 6,
        fee_backfill_max_attempts: int = 3,
        terminal_retention_secs: float = 3600.0,
        terminal_prune_threshold: int = 500,
    ) -> None:
        if environment not in ("mainnet", "testnet"):
            raise ValueError(f"unsupported environment: {environment!r}")
        self.environment = environment
        self._environ = environ
        eff_rest_base = rest_base_url or binance_rest_base_url(environment)
        self.ws_base_url = (ws_url or binance_private_ws_base_url(environment)).rstrip("/")
        self._rest_request_override = rest_request
        self._rest_client = None if rest_request is not None else _BinanceKeepAliveRestClient(
            eff_rest_base, timeout_secs=http_timeout_secs
        )
        self._enable_ws = (ws_url is not None or rest_request is None) if enable_ws is None else bool(enable_ws)
        self.ping_interval_secs = max(0.05, float(ping_interval_secs))
        self.recv_timeout_secs = max(0.05, float(recv_timeout_secs))
        self.resync_interval_secs = max(0.05, float(resync_interval_secs))
        self.listen_key_keepalive_secs = max(0.1, float(listen_key_keepalive_secs))
        self.reconnect_backoffs = reconnect_backoffs or (1.0, 2.0, 5.0, 10.0, 30.0)
        self.shutdown_drain_timeout_secs = max(0.05, float(shutdown_drain_timeout_secs))
        self.uncertain_error_max_checks = max(1, int(uncertain_error_max_checks))
        self.fee_backfill_max_attempts = max(1, int(fee_backfill_max_attempts))
        self.terminal_retention_secs = max(0.0, float(terminal_retention_secs))
        self.terminal_prune_threshold = max(1, int(terminal_prune_threshold))

        self._orders_lock = threading.Lock()
        self._orders: dict[str, _TrackedOrder] = {}
        self._active_coids: set[str] = set()
        self._vid_to_coid: dict[tuple[str, str], str] = {}
        self._pending_cancel_rejects: set[str] = set()

        self._cmd_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._backfill_queue: queue.Queue[str] = queue.Queue()
        self._event_queue: queue.Queue[BinanceGatewayEvent] = queue.Queue(maxsize=event_queue_maxsize)
        self._log_queue: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=log_queue_maxsize)

        self._loop_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cmd_wake_evt: asyncio.Event | None = None
        self._resync_wake_evt: asyncio.Event | None = None
        self._stop_evt: asyncio.Event | None = None
        self._stop_flag = False
        self._started_ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws_ready = False
        self._force_resync_pending = False
        self._order_async_locks: dict[str, asyncio.Lock] = {}

    def _env_map(self) -> Mapping[str, str]:
        return os.environ if self._environ is None else self._environ

    def _credential_keys(self) -> tuple[str, str]:
        return binance_credential_keys(self.environment)

    def _require_creds(self) -> dict[str, str]:
        env = self._env_map()
        keys = self._credential_keys()
        out: dict[str, str] = {}
        missing: list[str] = []
        for k in keys:
            val = env.get(k)
            if not isinstance(val, str) or not val.strip():
                missing.append(k)
            else:
                out[k] = val.strip()
        if missing:
            raise BinancePreflightError(f"BINANCE credentials missing from environment: {', '.join(missing)}")
        return out

    def _optional_creds(self) -> tuple[str, str]:
        env = self._env_map()
        k1, k2 = self._credential_keys()
        return (str(env.get(k1) or "").strip(), str(env.get(k2) or "").strip())

    def _enqueue_log(self, level: str, msg: str) -> None:
        try:
            self._log_queue.put_nowait((level, msg))
        except queue.Full:
            pass

    def _enqueue_event(self, evt: BinanceGatewayEvent) -> None:
        if evt.cancel_rejected and evt.client_order_id:
            with self._orders_lock:
                self._pending_cancel_rejects.add(evt.client_order_id)
        try:
            self._event_queue.put_nowait(evt)
        except queue.Full:
            pass

    def drain_events(self, max_items: int = 1000) -> list[BinanceGatewayEvent]:
        limit = max(1, int(max_items))
        with self._orders_lock:
            pending_coids = sorted(self._pending_cancel_rejects)
            emit_coids = pending_coids[:limit]
            self._pending_cancel_rejects.difference_update(emit_coids)
        out: list[BinanceGatewayEvent] = [
            BinanceGatewayEvent(client_order_id=coid, cancel_rejected=True)
            for coid in emit_coids
        ]
        emitted_cancel_rej = set(emit_coids)
        rem = limit - len(out)
        if rem > 0:
            for evt in _drain_queue_items(self._event_queue, rem):
                if evt.cancel_rejected and evt.client_order_id in emitted_cancel_rej:
                    if evt.fee_usd is None and not evt.fee_invalid and not evt.fee_cleared:
                        continue
                    evt = BinanceGatewayEvent(
                        client_order_id=evt.client_order_id,
                        fee_usd=evt.fee_usd,
                        fee_invalid=evt.fee_invalid,
                        cancel_rejected=False,
                        fee_cleared=evt.fee_cleared,
                    )
                out.append(evt)
        return out

    def drain_logs(self, max_items: int = 200) -> list[tuple[str, str]]:
        return _drain_queue_items(self._log_queue, max_items)

    def alive(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def _wake_cmd_async(self) -> None:
        if self._cmd_wake_evt is not None:
            self._cmd_wake_evt.set()

    def _wake_resync_async(self) -> None:
        if self._resync_wake_evt is not None:
            self._resync_wake_evt.set()

    def _stop_async(self) -> None:
        if self._stop_evt is not None:
            self._stop_evt.set()
        if self._cmd_wake_evt is not None:
            self._cmd_wake_evt.set()
        if self._resync_wake_evt is not None:
            self._resync_wake_evt.set()

    def start(self) -> None:
        with self._loop_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_flag = False
            self._started_ready.clear()
            t = threading.Thread(target=self._run_thread, name="binance-private-gw", daemon=True)
            self._thread = t
            t.start()
        self._started_ready.wait(timeout=2.0)

    def stop(self, timeout: float = 5.0) -> None:
        with self._loop_lock:
            self._stop_flag = True
            loop = self._loop
            t = self._thread
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._stop_async)
            except RuntimeError:
                pass
        if t is not None and t is not threading.current_thread():
            t.join(timeout=timeout)
        with self._loop_lock:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None
        if self._rest_client is not None and (t is None or not t.is_alive()):
            self._rest_client.close()

    def _signed_rest(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None = None,
        *,
        signed: bool = True,
    ) -> tuple[int, Any]:
        method_up = method.upper()
        if self._rest_request_override is not None:
            try:
                resp = self._rest_request_override(method_up, path, dict(params) if params is not None else None)
            except BinanceTransportError:
                raise
            except Exception as exc:
                raise BinanceTransportError(f"binance rest error: {type(exc).__name__}") from None
            if (
                isinstance(resp, tuple)
                and len(resp) == 2
                and isinstance(resp[0], int)
                and not isinstance(resp[0], bool)
            ):
                status, payload = int(resp[0]), resp[1]
            else:
                payload = resp
                if isinstance(payload, dict) and _parse_int_code(payload.get("code")) not in (None, 0, 200):
                    status = 400
                else:
                    status = 200
            if status >= 500 or status in (408, 418, 429):
                raise BinanceTransportError(f"binance rest http {status}")
            if not isinstance(payload, (dict, list)):
                raise BinanceTransportError("binance rest invalid response type")
            return status, payload

        creds = self._require_creds()
        k1, k2 = self._credential_keys()
        headers = binance_rest_headers(api_key=creds[k1])
        path_and_query: str | Callable[[], str]
        if signed:
            api_secret = creds[k2]
            params_snapshot = dict(params) if params is not None else None
            path_and_query = lambda: f"{path}?{binance_signed_query(params_snapshot, api_secret=api_secret)}"
        elif params:
            items = sorted(
                (str(k), _serialize_param_val(v))
                for k, v in params.items()
                if v is not None and _serialize_param_val(v) != ""
            )
            path_and_query = f"{path}?{urllib.parse.urlencode(items)}" if items else path
        else:
            path_and_query = path
        assert self._rest_client is not None
        return self._rest_client.request_json(method_up, path_and_query, headers=headers)

    @staticmethod
    def _extract_error_code_msg(status: int, payload: Any) -> tuple[int | None, str]:
        if not isinstance(payload, dict):
            return (None if 200 <= status < 300 else status), ""
        code = _parse_int_code(payload.get("code"))
        if code is not None and code < 0:
            return code, str(payload.get("msg") or "")
        if status >= 400:
            return (code if code is not None else status), str(payload.get("msg") or "")
        return None, ""

    def preflight_check(self) -> None:
        """Synchronously verify Binance USDT-M credentials, one-way mode, and account access."""
        self._require_creds()
        try:
            st_dual, dual_resp = self._signed_rest("GET", "/fapi/v1/positionSide/dual", None, signed=True)
        except BinancePreflightError:
            raise
        except Exception as exc:
            raise BinancePreflightError(f"Binance preflight positionSide/dual failed: {type(exc).__name__}") from None

        dual_err, _ = self._extract_error_code_msg(st_dual, dual_resp)
        if dual_err is not None:
            raise BinancePreflightError(f"Binance preflight positionSide/dual error code={_sanitize_code(dual_err)}")
        if not isinstance(dual_resp, dict) or not isinstance(dual_resp.get("dualSidePosition"), bool):
            raise BinancePreflightError("Binance preflight invalid positionSide/dual payload")
        if dual_resp["dualSidePosition"] is not False:
            raise BinancePreflightError("Binance account must be in one-way mode (dualSidePosition=false)")

        try:
            st_acct, acct_resp = self._signed_rest("GET", "/fapi/v2/account", None, signed=True)
        except BinancePreflightError:
            raise
        except Exception as exc:
            raise BinancePreflightError(f"Binance preflight account failed: {type(exc).__name__}") from None

        acct_err, _ = self._extract_error_code_msg(st_acct, acct_resp)
        if acct_err is not None:
            raise BinancePreflightError(f"Binance preflight account error code={_sanitize_code(acct_err)}")
        if not isinstance(acct_resp, dict):
            raise BinancePreflightError("Binance preflight returned invalid account payload")
        if acct_resp.get("canTrade") is False:
            raise BinancePreflightError("Binance account trading disabled (canTrade=false)")
        if not any(
            k in acct_resp
            for k in ("totalWalletBalance", "totalMarginBalance", "availableBalance", "assets")
        ):
            raise BinancePreflightError("Binance preflight account payload missing balance fields")

    def submit_limit(
        self,
        *,
        client_order_id: str,
        venue: str,
        instrument_id: str,
        side: str,
        qty_contracts: Decimal,
        price: Decimal,
        post_only: bool,
        ioc: bool,
        reduce_only: bool,
    ) -> OrderAck:
        raw_sym = binance_raw_symbol(instrument_id)
        rec = _TrackedOrder(
            client_order_id=client_order_id,
            instrument_id=instrument_id,
            raw_symbol=raw_sym,
            side=side.upper(),
            order_type="LIMIT",
            qty_contracts=qty_contracts,
            price=price,
            post_only=bool(post_only),
            ioc=bool(ioc),
            reduce_only=bool(reduce_only),
            last_resync_ts=time.monotonic(),
        )
        with self._orders_lock:
            existing = self._orders.get(client_order_id)
            if existing is not None:
                return existing.to_ack()
            self._orders[client_order_id] = rec
            self._active_coids.add(client_order_id)
        self._cmd_queue.put(("place", client_order_id))
        with self._loop_lock:
            loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._wake_cmd_async)
            except RuntimeError:
                pass
        return rec.to_ack()

    def submit_market(
        self,
        *,
        client_order_id: str,
        venue: str,
        instrument_id: str,
        side: str,
        qty_contracts: Decimal,
        reduce_only: bool,
    ) -> OrderAck:
        raw_sym = binance_raw_symbol(instrument_id)
        rec = _TrackedOrder(
            client_order_id=client_order_id,
            instrument_id=instrument_id,
            raw_symbol=raw_sym,
            side=side.upper(),
            order_type="MARKET",
            qty_contracts=qty_contracts,
            price=None,
            post_only=False,
            ioc=False,
            reduce_only=bool(reduce_only),
            last_resync_ts=time.monotonic(),
        )
        with self._orders_lock:
            existing = self._orders.get(client_order_id)
            if existing is not None:
                return existing.to_ack()
            self._orders[client_order_id] = rec
            self._active_coids.add(client_order_id)
        self._cmd_queue.put(("place", client_order_id))
        with self._loop_lock:
            loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._wake_cmd_async)
            except RuntimeError:
                pass
        return rec.to_ack()

    def cancel_order(self, *, client_order_id: str, venue: str, instrument_id: str) -> OrderAck:
        with self._orders_lock:
            rec = self._orders.get(client_order_id)
            if rec is None:
                return OrderAck(client_order_id, "", "CANCELED", Decimal("0"))
            ack = rec.to_ack()
            if rec.status in TERMINAL_ORDER_STATUSES:
                return ack
            rec.cancel_requested = True
            rec.cancel_in_place_handled = False
        self._cmd_queue.put(("cancel", client_order_id))
        with self._loop_lock:
            loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._wake_cmd_async)
            except RuntimeError:
                pass
        return ack

    def poll_order(self, *, client_order_id: str, venue: str, instrument_id: str) -> OrderAck:
        with self._orders_lock:
            rec = self._orders.get(client_order_id)
            if rec is None:
                return OrderAck(client_order_id, "", "OPEN", Decimal("0"))
            return rec.to_ack()

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._main_loop(loop))
        except Exception as exc:
            self._enqueue_log("ERROR", f"[binance.gw] fatal loop error: {type(exc).__name__}")
        finally:
            with self._loop_lock:
                self._loop = None
                self._cmd_wake_evt = None
                self._resync_wake_evt = None
                self._stop_evt = None
            try:
                loop.close()
            except Exception:
                pass
            if self._rest_client is not None:
                try:
                    self._rest_client.close()
                except Exception:
                    pass

    async def _main_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        cmd_wake = asyncio.Event()
        resync_wake = asyncio.Event()
        stop_evt = asyncio.Event()
        with self._loop_lock:
            self._loop = loop
            self._cmd_wake_evt = cmd_wake
            self._resync_wake_evt = resync_wake
            self._stop_evt = stop_evt
            if self._stop_flag:
                stop_evt.set()
        self._started_ready.set()

        tasks = [
            asyncio.create_task(self._command_loop(cmd_wake, stop_evt)),
            asyncio.create_task(self._resync_loop(resync_wake, stop_evt)),
        ]
        if self._enable_ws:
            tasks.append(asyncio.create_task(self._private_ws_loop(stop_evt)))
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
                    try:
                        await t
                    except BaseException:
                        pass

    async def _command_loop(self, cmd_wake: asyncio.Event, stop_evt: asyncio.Event) -> None:
        inflight: dict[asyncio.Task[Any], tuple[str, str]] = {}

        def _spawn_cmd(op: str, coid: str) -> None:
            task = asyncio.create_task(self._exec_cmd_serialized(op, coid))
            inflight[task] = (op, coid)
            task.add_done_callback(lambda t: inflight.pop(t, None))

        try:
            while not stop_evt.is_set():
                while True:
                    try:
                        op, coid = self._cmd_queue.get_nowait()
                    except queue.Empty:
                        break
                    _spawn_cmd(op, coid)

                if stop_evt.is_set():
                    break
                wake_t = asyncio.create_task(cmd_wake.wait())
                stop_t = asyncio.create_task(stop_evt.wait())
                await asyncio.wait({wake_t, stop_t}, return_when=asyncio.FIRST_COMPLETED)
                for t in (wake_t, stop_t):
                    if not t.done():
                        t.cancel()
                        try:
                            await t
                        except BaseException:
                            pass
                if cmd_wake.is_set():
                    cmd_wake.clear()
        finally:
            while True:
                try:
                    op, coid = self._cmd_queue.get_nowait()
                except queue.Empty:
                    break
                if op in ("cancel", "place"):
                    _spawn_cmd(op, coid)
            if inflight:
                _done, pending_t = await asyncio.wait(
                    list(inflight.keys()),
                    timeout=self.shutdown_drain_timeout_secs,
                )
                if pending_t:
                    unfinished_places = sorted(
                        coid
                        for t in pending_t
                        for op, coid in [inflight.get(t, ("", ""))]
                        if op == "place"
                    )
                    unfinished_cancels = sorted(
                        coid
                        for t in pending_t
                        for op, coid in [inflight.get(t, ("", ""))]
                        if op == "cancel"
                    )
                    if unfinished_places:
                        self._enqueue_log(
                            "ERROR",
                            f"[binance.gw] shutdown drain timeout ({self.shutdown_drain_timeout_secs:.2f}s) with unconfirmed place orders={','.join(unfinished_places)}",
                        )
                    elif unfinished_cancels:
                        self._enqueue_log(
                            "WARNING",
                            f"[binance.gw] shutdown drain timeout ({self.shutdown_drain_timeout_secs:.2f}s) with pending cancels={','.join(unfinished_cancels)}",
                        )
                    for t in pending_t:
                        t.cancel()

    async def _exec_cmd_serialized(self, op: str, coid: str) -> None:
        lock = self._order_async_locks.get(coid)
        if lock is None:
            lock = asyncio.Lock()
            self._order_async_locks[coid] = lock
        async with lock:
            if op == "place":
                await asyncio.to_thread(self._exec_place_sync, coid)
            elif op == "cancel":
                skip_cancel = False
                with self._orders_lock:
                    rec = self._orders.get(coid)
                    if rec is not None and rec.cancel_in_place_handled:
                        rec.cancel_in_place_handled = False
                        skip_cancel = True
                if not skip_cancel:
                    await asyncio.to_thread(self._exec_cancel_sync, coid)

    def _trade_fee_covered_qty_locked(self, rec: _TrackedOrder) -> Decimal:
        return sum(
            (rec.filled_by_trade_id.get(tid, Decimal("0")) for tid in rec.fee_by_trade_id),
            Decimal("0"),
        )

    def _needs_fee_backfill_locked(self, rec: _TrackedOrder) -> bool:
        if (
            rec.status not in ("FILLED", "CANCELED")
            or rec.filled_base_qty <= 0
            or rec.fee_invalid
            or rec.fee_backfill_attempts >= self.fee_backfill_max_attempts
            or not rec.venue_order_id
        ):
            return False
        trade_cov = self._trade_fee_covered_qty_locked(rec)
        return rec.fee_usd is None or trade_cov < rec.filled_base_qty

    def _mark_terminal_locked(self, rec: _TrackedOrder, status: str, *, reason: str | None = None) -> None:
        rec.status = status
        if reason is not None:
            rec.reason = reason
        rec.submit_uncertain = False
        rec.not_found_confirmations = 0
        rec.uncertain_error_checks = 0
        if rec.terminal_ts is None:
            rec.terminal_ts = time.monotonic()
        self._active_coids.discard(rec.client_order_id)

    def _discard_async_locks(self, coids: list[str]) -> None:
        for c in coids:
            lock = self._order_async_locks.get(c)
            if lock is not None and not lock.locked():
                self._order_async_locks.pop(c, None)

    def _prune_terminal_orders_locked(self, now: float) -> list[str]:
        if len(self._orders) <= self.terminal_prune_threshold:
            return []
        cutoff = now - self.terminal_retention_secs
        pruned: list[str] = []
        for coid, rec in list(self._orders.items()):
            if (
                rec.status in TERMINAL_ORDER_STATUSES
                and rec.terminal_ts is not None
                and rec.terminal_ts <= cutoff
                and not self._needs_fee_backfill_locked(rec)
            ):
                self._orders.pop(coid, None)
                self._active_coids.discard(coid)
                pruned.append(coid)
        if pruned:
            pruned_set = set(pruned)
            stale_keys = [vid_key for vid_key, mapped in self._vid_to_coid.items() if mapped in pruned_set]
            for vid_key in stale_keys:
                self._vid_to_coid.pop(vid_key, None)
        return pruned

    def _recompute_order_fee_locked(self, rec: _TrackedOrder) -> None:
        if rec.fee_invalid or rec.filled_base_qty <= 0:
            rec.fee_usd = None
            return
        trade_cov = self._trade_fee_covered_qty_locked(rec)
        if trade_cov >= rec.filled_base_qty:
            rec.fee_usd = sum(rec.fee_by_trade_id.values(), Decimal("0"))
            return
        rec.fee_usd = None

    @staticmethod
    def _is_binance_system_coid(coid: str) -> bool:
        low = coid.lower()
        return any(low.startswith(pfx) for pfx in _BINANCE_SYSTEM_CLIENT_OID_PREFIXES)

    def _resolve_coid_locked(
        self,
        payload_client_oid: Any,
        venue_oid: Any,
        *,
        raw_symbol: Any = None,
        fallback_coid: str | None = None,
    ) -> str | None:
        sym_u = str(raw_symbol or "").strip().upper()
        coid = str(payload_client_oid or "").strip()
        if coid:
            if coid in self._orders:
                rec = self._orders[coid]
                if sym_u and rec.raw_symbol != sym_u:
                    return None
                return coid
            if not self._is_binance_system_coid(coid):
                return None

        vid = str(venue_oid or "").strip()
        if vid and sym_u:
            mapped = self._vid_to_coid.get((sym_u, vid))
            if mapped is not None:
                rec = self._orders.get(mapped)
                if rec is not None and rec.raw_symbol == sym_u:
                    return mapped

        fb = str(fallback_coid or "").strip()
        if fb and fb in self._orders:
            rec = self._orders[fb]
            if sym_u and rec.raw_symbol != sym_u:
                return None
            if vid and rec.venue_order_id and rec.venue_order_id != vid:
                return None
            return fb
        return None

    def _apply_order_snapshot_dict(
        self,
        data: Mapping[str, Any],
        *,
        fallback_coid: str | None = None,
        fallback_symbol: str | None = None,
        prior_fee_usd: Decimal | None = None,
        emit_event: bool = True,
    ) -> tuple[str | None, bool, bool]:
        """Update tracked order from Binance order REST response or WS ORDER_TRADE_UPDATE."""
        payload_coid = data.get("clientOrderId") if data.get("clientOrderId") is not None else data.get("c")
        raw_vid = data.get("orderId") if data.get("orderId") is not None else data.get("i")
        raw_sym = data.get("symbol") if data.get("symbol") is not None else data.get("s")
        if raw_sym in (None, ""):
            raw_sym = fallback_symbol
        raw_state = data.get("status") if data.get("status") is not None else data.get("X")
        filled_dec = _parse_optional_decimal(
            data.get("executedQty") if data.get("executedQty") is not None else data.get("z")
        )
        avg_px_dec = _parse_optional_decimal(
            data.get("avgPrice") if data.get("avgPrice") is not None else data.get("ap")
        )
        if (avg_px_dec is None or avg_px_dec <= 0) and filled_dec is not None and filled_dec > 0:
            cum_quote = _parse_optional_decimal(
                data.get("cumQuote") if data.get("cumQuote") is not None else data.get("Z")
            )
            if cum_quote is not None and cum_quote > 0:
                avg_px_dec = cum_quote / filled_dec

        needs_backfill = False
        changed = False
        event_to_emit: BinanceGatewayEvent | None = None
        with self._orders_lock:
            coid = self._resolve_coid_locked(
                payload_coid,
                raw_vid,
                raw_symbol=raw_sym,
                fallback_coid=fallback_coid,
            )
            if coid is None:
                return None, False, False
            rec = self._orders[coid]
            prev_fee_usd = prior_fee_usd if prior_fee_usd is not None else rec.fee_usd
            rec.submit_uncertain = False
            rec.not_found_confirmations = 0
            rec.uncertain_error_checks = 0
            vid_str = str(raw_vid or "").strip()
            vid_key = (rec.raw_symbol, vid_str)
            if vid_str and not rec.venue_order_id:
                rec.venue_order_id = vid_str
                self._vid_to_coid[vid_key] = coid
            elif vid_str:
                self._vid_to_coid.setdefault(vid_key, coid)

            snap_qty = filled_dec if (filled_dec is not None and filled_dec > 0) else Decimal("0")
            new_filled = max(rec.filled_base_qty, snap_qty)
            filled_increased = new_filled > rec.filled_base_qty
            if filled_increased:
                rec.filled_base_qty = new_filled
                changed = True
            if (
                avg_px_dec is not None
                and avg_px_dec > 0
                and snap_qty > 0
                and snap_qty >= rec.filled_base_qty
                and snap_qty >= rec.order_level_price_qty
            ):
                if rec.avg_fill_price != avg_px_dec or snap_qty > rec.order_level_price_qty:
                    rec.avg_fill_price = avg_px_dec
                    rec.order_level_price_qty = snap_qty
                    changed = True

            mapped_status = _map_binance_order_status(raw_state, rec.filled_base_qty)
            if rec.status in TERMINAL_ORDER_STATUSES:
                if rec.status != "FILLED" and mapped_status == "FILLED":
                    self._mark_terminal_locked(rec, "FILLED")
                    changed = True
            else:
                if mapped_status in TERMINAL_ORDER_STATUSES:
                    self._mark_terminal_locked(rec, mapped_status)
                    changed = True
                elif mapped_status != rec.status:
                    rec.status = mapped_status
                    changed = True

            if filled_increased:
                self._recompute_order_fee_locked(rec)

            fee_cleared = prev_fee_usd is not None and rec.fee_usd is None and not rec.fee_invalid
            if fee_cleared:
                changed = True

            needs_backfill = self._needs_fee_backfill_locked(rec)
            if changed or fee_cleared:
                event_to_emit = BinanceGatewayEvent(
                    client_order_id=coid,
                    fee_usd=None if rec.fee_invalid else rec.fee_usd,
                    fee_invalid=rec.fee_invalid,
                    fee_cleared=fee_cleared,
                )

        if emit_event and event_to_emit is not None:
            self._enqueue_event(event_to_emit)
        return coid, needs_backfill, changed

    def _parse_trade_fee(self, commission_raw: Any, asset_raw: Any) -> tuple[bool, Decimal | None]:
        asset = str(asset_raw or "").strip().upper()
        comm = _parse_optional_decimal(commission_raw)
        if asset and asset not in _STABLECOIN_FEE_CCYS:
            return True, None
        if comm is None:
            return False, None
        if not asset:
            if comm == 0:
                return False, Decimal("0")
            return True, None
        # Binance charges positive commission strings; clamp maker rebates at 0.
        return False, max(Decimal("0"), comm)

    def _apply_fill_rows(
        self,
        rows: list[Any],
        *,
        fallback_coid: str | None = None,
        fallback_symbol: str | None = None,
        emit_event: bool = True,
    ) -> set[str]:
        """Deduplicate per-trade fills by (coid, trade_id) and accumulate fees/fills."""
        touched_coids: set[str] = set()
        prev_fees: dict[str, Decimal | None] = {}
        events_to_emit: list[BinanceGatewayEvent] = []
        with self._orders_lock:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                payload_coid = row.get("clientOrderId") if row.get("clientOrderId") is not None else row.get("c")
                raw_vid = row.get("orderId") if row.get("orderId") is not None else row.get("i")
                raw_sym = row.get("symbol") if row.get("symbol") is not None else row.get("s")
                if raw_sym in (None, ""):
                    raw_sym = fallback_symbol
                coid = self._resolve_coid_locked(
                    payload_coid,
                    raw_vid,
                    raw_symbol=raw_sym,
                    fallback_coid=fallback_coid,
                )
                if coid is None:
                    continue
                rec = self._orders[coid]
                if coid not in prev_fees:
                    prev_fees[coid] = rec.fee_usd
                rec.submit_uncertain = False
                rec.not_found_confirmations = 0
                rec.uncertain_error_checks = 0
                vid_str = str(raw_vid or "").strip()
                if vid_str:
                    if not rec.venue_order_id:
                        rec.venue_order_id = vid_str
                    self._vid_to_coid.setdefault((rec.raw_symbol, vid_str), coid)

                raw_tid = row.get("id") if row.get("id") is not None else row.get("t")
                trade_id = str(raw_tid).strip() if raw_tid not in (None, "") else ""
                dedup_id = (
                    trade_id
                    if trade_id and trade_id != "0"
                    else f"anon:{row.get('time') or row.get('T') or ''}:{row.get('qty') or row.get('l') or ''}"
                )

                qty_dec = _parse_optional_decimal(row.get("qty") if row.get("qty") is not None else row.get("l"))
                px_dec = _parse_optional_decimal(row.get("price") if row.get("price") is not None else row.get("L"))
                comm_raw = row.get("commission") if row.get("commission") is not None else row.get("n")
                asset_raw = row.get("commissionAsset") if row.get("commissionAsset") is not None else row.get("N")
                fee_invalid, trade_fee = self._parse_trade_fee(comm_raw, asset_raw)

                row_changed = False
                if dedup_id not in rec.seen_trade_ids:
                    rec.seen_trade_ids.add(dedup_id)
                    row_changed = True

                eff_qty = rec.filled_by_trade_id.get(dedup_id)
                if eff_qty is None and qty_dec is not None and qty_dec > 0:
                    rec.filled_by_trade_id[dedup_id] = qty_dec
                    eff_qty = qty_dec
                    row_changed = True

                if (
                    dedup_id not in rec.fill_notional_by_trade_id
                    and eff_qty is not None
                    and eff_qty > 0
                    and px_dec is not None
                    and px_dec > 0
                ):
                    rec.fill_notional_by_trade_id[dedup_id] = eff_qty * px_dec
                    row_changed = True

                if fee_invalid:
                    if not rec.fee_invalid:
                        rec.fee_invalid = True
                        rec.fee_usd = None
                        row_changed = True
                elif trade_fee is not None and not rec.fee_invalid and dedup_id not in rec.fee_by_trade_id:
                    rec.fee_by_trade_id[dedup_id] = trade_fee
                    row_changed = True

                if not row_changed:
                    continue

                trade_qty_sum = sum(rec.filled_by_trade_id.values(), Decimal("0"))
                if trade_qty_sum > rec.filled_base_qty:
                    rec.filled_base_qty = trade_qty_sum
                priced_qty = sum(
                    (
                        rec.filled_by_trade_id[tid]
                        for tid in rec.fill_notional_by_trade_id
                        if tid in rec.filled_by_trade_id
                    ),
                    Decimal("0"),
                )
                if priced_qty > 0 and (
                    rec.avg_fill_price is None
                    or rec.order_level_price_qty <= 0
                    or (priced_qty >= rec.filled_base_qty and priced_qty >= rec.order_level_price_qty)
                ):
                    tot_notional = sum(rec.fill_notional_by_trade_id.values(), Decimal("0"))
                    rec.avg_fill_price = tot_notional / priced_qty
                if rec.status not in TERMINAL_ORDER_STATUSES:
                    if rec.filled_base_qty >= rec.qty_contracts > 0:
                        self._mark_terminal_locked(rec, "FILLED")
                    elif rec.filled_base_qty > 0:
                        rec.status = "PARTIAL"

                self._recompute_order_fee_locked(rec)
                touched_coids.add(coid)

            for coid in sorted(touched_coids):
                rec = self._orders[coid]
                prev_fee = prev_fees.get(coid)
                fee_cleared = prev_fee is not None and rec.fee_usd is None and not rec.fee_invalid
                events_to_emit.append(
                    BinanceGatewayEvent(
                        client_order_id=coid,
                        fee_usd=None if rec.fee_invalid else rec.fee_usd,
                        fee_invalid=rec.fee_invalid,
                        fee_cleared=fee_cleared,
                    )
                )

        if emit_event:
            for evt in events_to_emit:
                self._enqueue_event(evt)
        return touched_coids

    def _fetch_order_fills_sync(self, raw_symbol: str, venue_order_id: str, coid: str) -> None:
        if not venue_order_id:
            return
        with self._orders_lock:
            rec0 = self._orders.get(coid)
            prev_fee_usd = rec0.fee_usd if rec0 is not None else None
        from_id: int | None = None
        seen_from_ids: set[int] = set()
        any_touched = False
        for _ in range(5):
            params: dict[str, Any] = {
                "symbol": raw_symbol,
                "orderId": venue_order_id,
                "limit": "100",
            }
            if from_id is not None:
                params["fromId"] = str(from_id)
            try:
                status, resp = self._signed_rest("GET", "/fapi/v1/userTrades", params, signed=True)
            except Exception as exc:
                self._enqueue_log("WARNING", f"[binance.gw] userTrades failed for {coid}: {type(exc).__name__}")
                break
            err_code, _ = self._extract_error_code_msg(status, resp)
            if err_code is not None or not isinstance(resp, list) or not resp:
                break
            touched = self._apply_fill_rows(
                resp,
                fallback_coid=coid,
                fallback_symbol=raw_symbol,
                emit_event=False,
            )
            if coid in touched:
                any_touched = True
            with self._orders_lock:
                rec = self._orders.get(coid)
                covered = rec is not None and (
                    rec.fee_invalid
                    or (rec.filled_base_qty > 0 and self._trade_fee_covered_qty_locked(rec) >= rec.filled_base_qty)
                )
            if covered or len(resp) < 100:
                break
            max_id: int | None = None
            for row in resp:
                if isinstance(row, dict):
                    tid = _parse_int_code(row.get("id"))
                    if tid is not None and (max_id is None or tid > max_id):
                        max_id = tid
            if max_id is None:
                break
            next_from = max_id + 1
            if next_from in seen_from_ids:
                break
            seen_from_ids.add(next_from)
            from_id = next_from

        if any_touched:
            with self._orders_lock:
                rec = self._orders.get(coid)
                if rec is not None:
                    evt = BinanceGatewayEvent(
                        client_order_id=coid,
                        fee_usd=None if rec.fee_invalid else rec.fee_usd,
                        fee_invalid=rec.fee_invalid,
                        fee_cleared=(prev_fee_usd is not None and rec.fee_usd is None and not rec.fee_invalid),
                    )
                else:
                    evt = None
            if evt is not None:
                self._enqueue_event(evt)

    def _query_order_detail_sync(
        self,
        raw_symbol: str,
        coid: str,
        venue_order_id: str = "",
        *,
        backfill_fills: bool = True,
    ) -> str:
        """Query REST GET /fapi/v1/order and update state. Returns 'FOUND', 'NOT_FOUND', or 'ERROR'."""
        params: dict[str, Any] = {"symbol": raw_symbol}
        if venue_order_id:
            params["orderId"] = venue_order_id
        else:
            params["origClientOrderId"] = coid
        try:
            status, resp = self._signed_rest("GET", "/fapi/v1/order", params, signed=True)
        except Exception as exc:
            self._enqueue_log("WARNING", f"[binance.gw] query order failed for {coid}: {type(exc).__name__}")
            return "ERROR"

        err_code, _ = self._extract_error_code_msg(status, resp)
        if err_code in _BINANCE_NOT_FOUND_CODES:
            return "NOT_FOUND"
        if err_code is not None or not isinstance(resp, dict):
            return "ERROR"

        with self._orders_lock:
            cur0 = self._orders.get(coid)
            prev_fee_usd = cur0.fee_usd if cur0 is not None else None

        _, needs_backfill, _ = self._apply_order_snapshot_dict(
            resp,
            fallback_coid=coid,
            fallback_symbol=raw_symbol,
            emit_event=False,
        )
        if backfill_fills and needs_backfill:
            should_fetch_fills = False
            vid = str(resp.get("orderId") or venue_order_id or "").strip()
            with self._orders_lock:
                cur = self._orders.get(coid)
                now_bf = time.monotonic()
                if (
                    cur is not None
                    and vid
                    and self._needs_fee_backfill_locked(cur)
                    and (cur.fee_backfill_attempts == 0 or (now_bf - cur.last_fee_backfill_ts) >= self.resync_interval_secs)
                ):
                    cur.fee_backfill_attempts += 1
                    cur.last_fee_backfill_ts = now_bf
                    should_fetch_fills = True
            if should_fetch_fills:
                self._fetch_order_fills_sync(raw_symbol, vid, coid)
        with self._orders_lock:
            rec = self._orders.get(coid)
            if rec is not None:
                rec.last_resync_ts = time.monotonic()
                evt = BinanceGatewayEvent(
                    client_order_id=coid,
                    fee_usd=None if rec.fee_invalid else rec.fee_usd,
                    fee_invalid=rec.fee_invalid,
                    fee_cleared=(prev_fee_usd is not None and rec.fee_usd is None and not rec.fee_invalid),
                )
            else:
                evt = None
        if evt is not None:
            self._enqueue_event(evt)
        return "FOUND"

    @staticmethod
    def _has_positive_exchange_ack_locked(rec: _TrackedOrder) -> bool:
        return bool(rec.venue_order_id) or rec.filled_base_qty > 0 or rec.status != "OPEN"

    def _reconcile_uncertain_place_sync(self, raw_sym: str, coid: str, detail_msg: str) -> str:
        with self._orders_lock:
            cur0 = self._orders.get(coid)
            if cur0 is None or cur0.status in TERMINAL_ORDER_STATUSES:
                return "TERMINAL"
            if self._has_positive_exchange_ack_locked(cur0):
                cur0.submit_uncertain = False
                cur0.not_found_confirmations = 0
                cur0.uncertain_error_checks = 0
                return "ACKED"

        self._enqueue_log(
            "WARNING",
            f"[binance.gw] place uncertain ({detail_msg}); checking /fapi/v1/order for {coid}",
        )
        outcome = self._query_order_detail_sync(raw_sym, coid, "")
        if outcome == "NOT_FOUND":
            with self._orders_lock:
                cur = self._orders.get(coid)
                if cur is not None and cur.status not in TERMINAL_ORDER_STATUSES:
                    if self._has_positive_exchange_ack_locked(cur):
                        cur.submit_uncertain = False
                        cur.not_found_confirmations = 0
                        cur.uncertain_error_checks = 0
                        return "ACKED"
                    cur.submit_uncertain = True
                    cur.not_found_confirmations = 1
                    cur.uncertain_error_checks = 0
                    cur.last_resync_ts = time.monotonic()
        elif outcome == "ERROR":
            with self._orders_lock:
                cur = self._orders.get(coid)
                if cur is not None and cur.status not in TERMINAL_ORDER_STATUSES:
                    if self._has_positive_exchange_ack_locked(cur):
                        cur.submit_uncertain = False
                        cur.not_found_confirmations = 0
                        cur.uncertain_error_checks = 0
                        return "ACKED"
                    cur.submit_uncertain = True
                    cur.not_found_confirmations = 0
                    cur.uncertain_error_checks = 1
                    cur.last_resync_ts = time.monotonic()
        return outcome

    def _exec_place_sync(self, coid: str) -> None:
        with self._orders_lock:
            rec = self._orders.get(coid)
            if rec is None or rec.status in TERMINAL_ORDER_STATUSES:
                return
            params: dict[str, Any] = {
                "symbol": rec.raw_symbol,
                "side": rec.side,
                "type": rec.order_type,
                "quantity": _format_decimal_plain(rec.qty_contracts),
                "reduceOnly": "true" if rec.reduce_only else "false",
                "newClientOrderId": rec.client_order_id,
                "newOrderRespType": "RESULT",
            }
            if rec.order_type == "LIMIT" and rec.price is not None:
                params["price"] = _format_decimal_plain(rec.price)
                if rec.post_only:
                    params["timeInForce"] = "GTX"
                elif rec.ioc:
                    params["timeInForce"] = "IOC"
                else:
                    params["timeInForce"] = "GTC"
            raw_sym = rec.raw_symbol

        try:
            status, resp = self._signed_rest("POST", "/fapi/v1/order", params, signed=True)
        except Exception as exc:
            outcome = self._reconcile_uncertain_place_sync(raw_sym, coid, type(exc).__name__)
            if outcome in ("FOUND", "ACKED"):
                should_cancel = False
                with self._orders_lock:
                    cur = self._orders.get(coid)
                    if (
                        cur is not None
                        and cur.cancel_requested
                        and not cur.submit_uncertain
                        and cur.status not in TERMINAL_ORDER_STATUSES
                    ):
                        cur.cancel_in_place_handled = True
                        should_cancel = True
                if should_cancel:
                    self._exec_cancel_sync(coid)
            return

        err_code, err_msg = self._extract_error_code_msg(status, resp)
        if err_code is None and isinstance(resp, dict):
            vid = str(resp.get("orderId") or "").strip()
            _, needs_backfill, _ = self._apply_order_snapshot_dict(
                resp,
                fallback_coid=coid,
                fallback_symbol=raw_sym,
                emit_event=True,
            )
            if needs_backfill:
                if not self._ws_ready:
                    with self._orders_lock:
                        cur_bf = self._orders.get(coid)
                        now_bf = time.monotonic()
                        do_sync_bf = (
                            cur_bf is not None
                            and bool(vid or cur_bf.venue_order_id)
                            and self._needs_fee_backfill_locked(cur_bf)
                            and (
                                cur_bf.fee_backfill_attempts == 0
                                or (now_bf - cur_bf.last_fee_backfill_ts) >= self.resync_interval_secs
                            )
                        )
                        if do_sync_bf and cur_bf is not None:
                            cur_bf.fee_backfill_attempts += 1
                            cur_bf.last_fee_backfill_ts = now_bf
                            eff_vid = vid or cur_bf.venue_order_id
                        else:
                            eff_vid = ""
                    if do_sync_bf and eff_vid:
                        self._fetch_order_fills_sync(raw_sym, eff_vid, coid)
                else:
                    self._backfill_queue.put(coid)
                    self._wake_resync_async()
            should_cancel = False
            with self._orders_lock:
                cur = self._orders.get(coid)
                if cur is not None and cur.cancel_requested and cur.status not in TERMINAL_ORDER_STATUSES:
                    cur.cancel_in_place_handled = True
                    should_cancel = True
            if should_cancel:
                self._exec_cancel_sync(coid)
            return

        if not _is_binance_definite_place_reject(err_code, err_msg, http_status=status):
            outcome = self._reconcile_uncertain_place_sync(raw_sym, coid, f"code={_sanitize_code(err_code)}")
            if outcome in ("FOUND", "ACKED"):
                should_cancel = False
                with self._orders_lock:
                    cur = self._orders.get(coid)
                    if (
                        cur is not None
                        and cur.cancel_requested
                        and not cur.submit_uncertain
                        and cur.status not in TERMINAL_ORDER_STATUSES
                    ):
                        cur.cancel_in_place_handled = True
                        should_cancel = True
                if should_cancel:
                    self._exec_cancel_sync(coid)
            return

        self._enqueue_log("WARNING", f"[binance.gw] place rejected code={_sanitize_code(err_code)} coid={coid}")
        with self._orders_lock:
            cur = self._orders.get(coid)
            if cur is not None and cur.status not in TERMINAL_ORDER_STATUSES:
                self._mark_terminal_locked(cur, "REJECTED", reason=f"binance_code_{_sanitize_code(err_code)}")
        self._enqueue_event(BinanceGatewayEvent(client_order_id=coid))

    def _exec_cancel_sync(self, coid: str) -> None:
        with self._orders_lock:
            rec = self._orders.get(coid)
            if rec is None or rec.status in TERMINAL_ORDER_STATUSES:
                return
            raw_sym = rec.raw_symbol
            vid = rec.venue_order_id
            params: dict[str, Any] = {"symbol": raw_sym}
            if vid:
                params["orderId"] = vid
            else:
                params["origClientOrderId"] = coid

        err_code: int | None = None
        resp: Any = None
        try:
            status, resp = self._signed_rest("DELETE", "/fapi/v1/order", params, signed=True)
            err_code, _ = self._extract_error_code_msg(status, resp)
        except Exception as exc:
            self._enqueue_log("WARNING", f"[binance.gw] cancel error ({type(exc).__name__}); checking /fapi/v1/order for {coid}")
            err_code = -1

        if err_code is None and isinstance(resp, dict):
            _, needs_backfill, _ = self._apply_order_snapshot_dict(
                resp,
                fallback_coid=coid,
                fallback_symbol=raw_sym,
                emit_event=True,
            )
            eff_vid = str(resp.get("orderId") or vid or "").strip()
            if needs_backfill and eff_vid:
                self._fetch_order_fills_sync(raw_sym, eff_vid, coid)
            with self._orders_lock:
                cur = self._orders.get(coid)
                still_open = cur is not None and cur.status not in TERMINAL_ORDER_STATUSES
            if not still_open or self._ws_ready:
                return

        outcome = self._query_order_detail_sync(raw_sym, coid, vid)
        with self._orders_lock:
            cur = self._orders.get(coid)
            if cur is None:
                return
            is_terminal = cur.status in TERMINAL_ORDER_STATUSES
            if not is_terminal:
                cur.cancel_requested = False
        if not is_terminal:
            self._enqueue_log(
                "WARNING",
                f"[binance.gw] cancel rejected/unconfirmed coid={coid} code={_sanitize_code(err_code)} detail={outcome}",
            )
            self._enqueue_event(BinanceGatewayEvent(client_order_id=coid, cancel_rejected=True))

    def _non_terminal_orders_snapshot(self) -> list[tuple[str, str, str, float]]:
        with self._orders_lock:
            out: list[tuple[str, str, str, float]] = []
            for coid in list(self._active_coids):
                rec = self._orders.get(coid)
                if rec is None or rec.status in TERMINAL_ORDER_STATUSES:
                    self._active_coids.discard(coid)
                    continue
                out.append((rec.client_order_id, rec.raw_symbol, rec.venue_order_id, rec.last_resync_ts))
            return out

    def _resync_non_terminal_sync(self, *, force: bool = False) -> None:
        now = time.monotonic()
        for coid, raw_sym, vid, last_ts in self._non_terminal_orders_snapshot():
            if not force and (now - last_ts) < self.resync_interval_secs:
                continue
            query_start = time.monotonic()
            outcome = self._query_order_detail_sync(raw_sym, coid, vid)
            emit_rejected = False
            if outcome == "NOT_FOUND":
                with self._orders_lock:
                    cur = self._orders.get(coid)
                    if cur is not None and cur.status not in TERMINAL_ORDER_STATUSES:
                        if self._has_positive_exchange_ack_locked(cur):
                            cur.submit_uncertain = False
                            cur.not_found_confirmations = 0
                            cur.uncertain_error_checks = 0
                        elif cur.submit_uncertain:
                            if (
                                cur.not_found_confirmations == 0
                                or (query_start - cur.last_resync_ts) >= self.resync_interval_secs
                            ):
                                cur.last_resync_ts = time.monotonic()
                                cur.uncertain_error_checks = 0
                                cur.not_found_confirmations += 1
                                if cur.not_found_confirmations >= 2:
                                    self._mark_terminal_locked(
                                        cur,
                                        "REJECTED",
                                        reason="not_found_after_uncertain_submit",
                                    )
                                    emit_rejected = True
                if emit_rejected:
                    self._enqueue_log(
                        "WARNING",
                        f"[binance.gw] uncertain submit confirmed absent twice; rejecting {coid}",
                    )
                    self._enqueue_event(BinanceGatewayEvent(client_order_id=coid))
            elif outcome == "ERROR":
                alert_checks = 0
                with self._orders_lock:
                    cur = self._orders.get(coid)
                    if cur is not None and cur.status not in TERMINAL_ORDER_STATUSES:
                        if self._has_positive_exchange_ack_locked(cur):
                            cur.submit_uncertain = False
                            cur.not_found_confirmations = 0
                            cur.uncertain_error_checks = 0
                        elif cur.submit_uncertain:
                            cur.last_resync_ts = time.monotonic()
                            cur.not_found_confirmations = 0
                            cur.uncertain_error_checks += 1
                            if cur.uncertain_error_checks % self.uncertain_error_max_checks == 0:
                                alert_checks = cur.uncertain_error_checks
                if alert_checks > 0:
                    self._enqueue_log(
                        "ERROR",
                        f"[binance.gw] uncertain submit unresolved after {alert_checks} detail errors: {coid}",
                    )

        now_bf = time.monotonic()
        backfill_targets: list[tuple[str, str, str]] = []
        with self._orders_lock:
            for coid, rec in self._orders.items():
                if not self._needs_fee_backfill_locked(rec):
                    continue
                if not force and rec.fee_backfill_attempts > 0 and (now_bf - rec.last_fee_backfill_ts) < self.resync_interval_secs:
                    continue
                rec.fee_backfill_attempts += 1
                rec.last_fee_backfill_ts = now_bf
                backfill_targets.append((rec.raw_symbol, rec.venue_order_id, coid))
        for raw_sym, vid, coid in backfill_targets:
            self._fetch_order_fills_sync(raw_sym, vid, coid)

        with self._orders_lock:
            pruned_coids = self._prune_terminal_orders_locked(time.monotonic())
        if pruned_coids:
            with self._loop_lock:
                loop = self._loop
            if loop is not None and not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(self._discard_async_locks, pruned_coids)
                except RuntimeError:
                    self._discard_async_locks(pruned_coids)
            else:
                self._discard_async_locks(pruned_coids)

    def _drain_backfills_sync(self) -> None:
        while True:
            try:
                coid = self._backfill_queue.get_nowait()
            except queue.Empty:
                break
            now_bf = time.monotonic()
            with self._orders_lock:
                rec = self._orders.get(coid)
                if rec is None or not self._needs_fee_backfill_locked(rec):
                    continue
                if rec.fee_backfill_attempts > 0 and (now_bf - rec.last_fee_backfill_ts) < self.resync_interval_secs:
                    continue
                rec.fee_backfill_attempts += 1
                rec.last_fee_backfill_ts = now_bf
                raw_sym = rec.raw_symbol
                vid = rec.venue_order_id
            self._fetch_order_fills_sync(raw_sym, vid, coid)

    async def _resync_loop(self, resync_wake: asyncio.Event, stop_evt: asyncio.Event) -> None:
        while not stop_evt.is_set():
            wake_t = asyncio.create_task(resync_wake.wait())
            stop_t = asyncio.create_task(stop_evt.wait())
            _done, _ = await asyncio.wait(
                {wake_t, stop_t},
                timeout=self.resync_interval_secs,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in (wake_t, stop_t):
                if not t.done():
                    t.cancel()
                    try:
                        await t
                    except BaseException:
                        pass
            if stop_evt.is_set():
                break
            if resync_wake.is_set():
                resync_wake.clear()
            force_now = self._force_resync_pending
            self._force_resync_pending = False
            await asyncio.to_thread(self._drain_backfills_sync)
            await asyncio.to_thread(self._resync_non_terminal_sync, force=force_now)

    def _create_listen_key_sync(self) -> str:
        status, resp = self._signed_rest("POST", "/fapi/v1/listenKey", None, signed=False)
        err_code, _ = self._extract_error_code_msg(status, resp)
        if err_code is not None:
            raise BinanceTransportError(f"binance listenKey create failed code={_sanitize_code(err_code)}")
        key = str(resp.get("listenKey") or "").strip() if isinstance(resp, dict) else ""
        if not key:
            raise BinanceTransportError("binance listenKey missing from response")
        return key

    def _keepalive_listen_key_sync(self) -> None:
        status, resp = self._signed_rest("PUT", "/fapi/v1/listenKey", None, signed=False)
        err_code, _ = self._extract_error_code_msg(status, resp)
        if err_code is not None:
            raise BinanceTransportError(f"binance listenKey keepalive failed code={_sanitize_code(err_code)}")

    def _handle_private_ws_message(self, raw_msg: str | bytes) -> str | None:
        """Process a Binance User Data Stream WS message. Returns 'listenKeyExpired' when expired."""
        text = raw_msg.decode("utf-8", errors="replace") if isinstance(raw_msg, bytes) else raw_msg
        try:
            msg = json.loads(text)
        except Exception:
            return None
        if not isinstance(msg, dict):
            return None
        if "stream" in msg and isinstance(msg.get("data"), dict):
            msg = msg["data"]
        ev = str(msg.get("e") or "").strip()
        if ev == "listenKeyExpired":
            return "listenKeyExpired"
        if ev != "ORDER_TRADE_UPDATE":
            return None
        ord_row = msg.get("o")
        if not isinstance(ord_row, dict):
            return None

        exec_type = str(ord_row.get("x") or "").strip().upper()
        last_qty = _parse_optional_decimal(ord_row.get("l"))
        trade_id = _parse_int_code(ord_row.get("t"))
        has_fill = (trade_id is not None and trade_id > 0) or (
            exec_type == "TRADE" and last_qty is not None and last_qty > 0
        )
        prev_fees_by_coid: dict[str, Decimal | None] = {}
        pre_resolved_coid: str | None = None
        if has_fill:
            raw_coid_ws = ord_row.get("clientOrderId") if ord_row.get("clientOrderId") is not None else ord_row.get("c")
            raw_vid_ws = ord_row.get("orderId") if ord_row.get("orderId") is not None else ord_row.get("i")
            raw_sym_ws = ord_row.get("symbol") if ord_row.get("symbol") is not None else ord_row.get("s")
            with self._orders_lock:
                pre_resolved_coid = self._resolve_coid_locked(raw_coid_ws, raw_vid_ws, raw_symbol=raw_sym_ws)
                if pre_resolved_coid is not None and pre_resolved_coid in self._orders:
                    prev_fees_by_coid[pre_resolved_coid] = self._orders[pre_resolved_coid].fee_usd

        touched_fill_coids: set[str] = set()
        if has_fill:
            touched_fill_coids = self._apply_fill_rows([ord_row], emit_event=False)
        prior_fee_for_snap = prev_fees_by_coid.get(pre_resolved_coid) if pre_resolved_coid is not None else None
        coid, needs_backfill, snap_changed = self._apply_order_snapshot_dict(
            ord_row,
            emit_event=True,
            prior_fee_usd=prior_fee_for_snap,
        )
        if touched_fill_coids:
            fill_events: list[BinanceGatewayEvent] = []
            with self._orders_lock:
                for tcoid in sorted(touched_fill_coids):
                    if snap_changed and tcoid == coid:
                        continue
                    rec = self._orders.get(tcoid)
                    if rec is None:
                        continue
                    prev_fee = prev_fees_by_coid.get(tcoid)
                    fill_events.append(
                        BinanceGatewayEvent(
                            client_order_id=tcoid,
                            fee_usd=None if rec.fee_invalid else rec.fee_usd,
                            fee_invalid=rec.fee_invalid,
                            fee_cleared=(prev_fee is not None and rec.fee_usd is None and not rec.fee_invalid),
                        )
                    )
            for evt in fill_events:
                self._enqueue_event(evt)
        if needs_backfill and coid is not None:
            self._backfill_queue.put(coid)
            self._wake_resync_async()
        return None

    async def _private_ws_loop(self, stop_evt: asyncio.Event) -> None:
        attempt = 0
        while not stop_evt.is_set():
            api_key, api_secret = self._optional_creds()
            if not (api_key and api_secret):
                self._enqueue_log("WARNING", "[binance.ws.priv] credentials unavailable; skipping private WS")
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=self.resync_interval_secs)
                except asyncio.TimeoutError:
                    pass
                continue

            expired_recreate = False
            try:
                listen_key = await asyncio.to_thread(self._create_listen_key_sync)
                ws_endpoint = f"{self.ws_base_url}/{listen_key}"
                async with websockets.connect(
                    ws_endpoint,
                    ping_interval=self.ping_interval_secs,
                    ping_timeout=self.recv_timeout_secs,
                    open_timeout=10.0,
                    close_timeout=3.0,
                    max_queue=256,
                ) as ws:
                    self._ws_ready = True
                    attempt = 0
                    self._enqueue_log("INFO", f"[binance.ws.priv] connected ({self.environment})")
                    self._force_resync_pending = True
                    self._wake_resync_async()

                    last_keepalive = time.monotonic()
                    recv_task: asyncio.Task[Any] | None = None
                    stop_task: asyncio.Task[Any] = asyncio.create_task(stop_evt.wait())
                    try:
                        while not stop_evt.is_set():
                            now = time.monotonic()
                            if (now - last_keepalive) >= self.listen_key_keepalive_secs:
                                await asyncio.to_thread(self._keepalive_listen_key_sync)
                                last_keepalive = time.monotonic()
                            wait_timeout = max(0.05, (last_keepalive + self.listen_key_keepalive_secs) - time.monotonic())
                            if recv_task is None:
                                recv_task = asyncio.create_task(ws.recv())
                            done, _ = await asyncio.wait(
                                {recv_task, stop_task},
                                timeout=wait_timeout,
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if stop_task in done or stop_evt.is_set():
                                break
                            if recv_task in done:
                                raw_msg = recv_task.result()
                                recv_task = None
                                signal_ev = self._handle_private_ws_message(raw_msg)
                                if signal_ev == "listenKeyExpired":
                                    expired_recreate = True
                                    self._enqueue_log(
                                        "WARNING",
                                        "[binance.ws.priv] listenKeyExpired; recreating listenKey immediately",
                                    )
                                    break
                    finally:
                        for t in (recv_task, stop_task):
                            if t is not None and not t.done():
                                t.cancel()
                                try:
                                    await t
                                except BaseException:
                                    pass
            except asyncio.CancelledError:
                self._ws_ready = False
                break
            except Exception as exc:
                self._ws_ready = False
                if stop_evt.is_set():
                    break
                delay = self.reconnect_backoffs[min(attempt, len(self.reconnect_backoffs) - 1)]
                attempt += 1
                self._enqueue_log(
                    "WARNING",
                    f"[binance.ws.priv] disconnected ({type(exc).__name__}); reconnecting in {delay:.1f}s",
                )
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
            finally:
                self._ws_ready = False
            if expired_recreate and not stop_evt.is_set():
                attempt = 0
                continue
