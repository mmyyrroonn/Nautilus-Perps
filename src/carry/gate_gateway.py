"""Lightweight async Python Gate.io v4 USDT-M perpetual execution gateway."""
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

from .executor import OrderAck, TERMINAL_ORDER_STATUSES, VenueGateway
from .gate_feed import (
    GATE_DECIMAL_HEADER,
    GATE_REST_BASE,
    GATE_TESTNET_REST_BASE,
    GATE_WS_PUBLIC_MAINNET,
    GATE_WS_PUBLIC_TESTNET,
    gate_instrument_id,
    gate_raw_symbol,
    parse_gate_contracts,
)

GATE_API_V4_PREFIX = "/api/v4/futures/usdt"
_GATE_PRIVATE_WS_CHANNELS = frozenset({"futures.orders", "futures.usertrades"})
_USER_AGENT = "Mozilla/5.0 (compatible; NautilusPerpsCarry/1.0)"
_GATE_NOT_FOUND_LABELS = frozenset({"ORDER_NOT_FOUND", "NOT_FOUND"})
_GATE_AMBIGUOUS_LABELS = frozenset(
    {
        "SERVER_ERROR",
        "INTERNAL",
        "TIMEOUT",
        "TOO_MANY_REQUESTS",
        "RATE_LIMIT",
        "DUPLICATE_ORDER",
        "ORDER_EXISTS",
        "INVALID_CLIENT_ORDER_ID_DUPLICATE",
    }
)
_GATE_DEFINITE_PLACE_REJECT_LABELS = frozenset(
    {
        "ORDER_POC_IMMEDIATE",
        "INSUFFICIENT_AVAILABLE",
        "BALANCE_NOT_ENOUGH",
        "MARGIN_NOT_ENOUGH",
        "REDUCE_EXCEEDED",
        "REDUCE_ONLY_VIOLATION",
        "POSITION_EMPTY",
        "NO_POSITION",
        "INVALID_PARAM_VALUE",
        "INVALID_PROTOCOL",
        "INVALID_ARGUMENT",
        "INVALID_CONTRACT",
        "CONTRACT_NOT_FOUND",
        "CONTRACT_IN_DELISTING",
        "SIZE_TOO_SMALL",
        "SIZE_TOO_LARGE",
        "PRICE_OUT_OF_RANGE",
        "RISK_LIMIT_EXCEEDED",
        "POSITION_DUAL_MODE",
        "AUTO_SIZE_INVALID",
        "LEVERAGE_INVALID",
        "FORBIDDEN",
        "INVALID_KEY",
        "INVALID_SIGNATURE",
        "USER_NOT_FOUND",
    }
)
_GATE_TRANSIENT_HTTP_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    BrokenPipeError,
    ConnectionResetError,
    EOFError,
)
_GATE_AMBIGUOUS_MSG_TOKENS = (
    "timeout",
    "timed out",
    "unknown",
    "system error",
    "system busy",
    "duplicate",
    "already exists",
    "internal error",
    "too many requests",
)
_GATE_DEFINITE_MSG_TOKENS = (
    "post only",
    "post_only",
    "poc",
    "reduce_only",
    "reduce only",
    "reduce exceeded",
    "insufficient",
    "invalid param",
    "invalid argument",
    "invalid contract",
    "size too small",
    "size too large",
    "risk limit",
    "dual mode",
)


class GatePreflightError(RuntimeError):
    """Raised when Gate.io USDT-M account preflight checks fail."""


class GateTransportError(RuntimeError):
    """Sanitized Gate.io REST/WS transport error."""


@dataclass(frozen=True)
class GateGatewayEvent:
    """Thread-safe event drained by CarryStrategy on the Nautilus main thread."""

    client_order_id: str
    fee_usd: Decimal | None = None
    fee_invalid: bool = False
    cancel_rejected: bool = False
    fee_cleared: bool = False


def gate_credential_keys(environment: str) -> tuple[str, str]:
    """Return environment-isolated Gate.io API credential env var names."""
    if environment == "mainnet":
        return ("GATE_API_KEY", "GATE_API_SECRET")
    if environment == "testnet":
        return ("GATE_TESTNET_API_KEY", "GATE_TESTNET_API_SECRET")
    raise ValueError(f"unsupported environment: {environment!r}")


def gate_rest_base_url(environment: str) -> str:
    """Return Gate.io Futures USDT REST base URL for the requested environment."""
    if environment == "mainnet":
        return GATE_REST_BASE
    if environment == "testnet":
        return GATE_TESTNET_REST_BASE
    raise ValueError(f"unsupported environment: {environment!r}")


def gate_ws_url(environment: str) -> str:
    """Return Gate.io Futures USDT WebSocket URL for the requested environment."""
    if environment == "mainnet":
        return GATE_WS_PUBLIC_MAINNET
    if environment == "testnet":
        return GATE_WS_PUBLIC_TESTNET
    raise ValueError(f"unsupported environment: {environment!r}")


def encode_gate_client_text(client_order_id: str) -> str:
    """Deterministically encode Carry client_order_id to Gate v4 text ('t-' + <=28 bytes)."""
    coid = str(client_order_id or "").strip()
    if not coid:
        raise ValueError("client_order_id must be non-empty")
    coid_bytes = coid.encode("utf-8")
    if (
        len(coid_bytes) <= 28
        and all(ch.isascii() and (ch.isalnum() or ch in ("_", "-", ".")) for ch in coid)
    ):
        return f"t-{coid}"
    digest = hashlib.sha256(coid_bytes).hexdigest()[:12]
    safe_prefix = "".join(ch for ch in coid if ch.isascii() and (ch.isalnum() or ch in ("_", "-")))[:16]
    return f"t-{safe_prefix}{digest}"


def decode_gate_client_text(text: str, *, text_to_coid: Mapping[str, str] | None = None) -> str | None:
    """Resolve Gate v4 text field back to the original Carry client_order_id."""
    raw = str(text or "").strip()
    if not raw:
        return None
    if text_to_coid is not None and raw in text_to_coid:
        return text_to_coid[raw]
    if raw.startswith("t-") and len(raw) > 2:
        return raw[2:]
    return None


def gate_rest_headers(
    *,
    api_key: str,
    api_secret: str,
    method: str,
    request_path: str,
    query_string: str = "",
    body_str: str = "",
    ts_sec: int | str | None = None,
) -> dict[str, str]:
    """Generate Gate.io API v4 HMAC-SHA512 signed REST headers.

    request_path MUST include the full '/api/v4/...' prefix.
    """
    if not request_path.startswith("/api/v4/"):
        raise ValueError(f"Gate v4 request_path must start with '/api/v4/', got {request_path!r}")
    ts = str(int(time.time())) if ts_sec is None else str(ts_sec)
    body_hash = hashlib.sha512(body_str.encode("utf-8")).hexdigest()
    prehash = f"{method.upper()}\n{request_path}\n{query_string}\n{body_hash}\n{ts}"
    sig = hmac.new(api_secret.encode("utf-8"), prehash.encode("utf-8"), hashlib.sha512).hexdigest()
    return {
        "KEY": api_key,
        "Timestamp": ts,
        "SIGN": sig,
        "Content-Type": "application/json",
        "Accept": "application/json",
        **GATE_DECIMAL_HEADER,
    }


def gate_ws_subscribe_payload(
    *,
    api_key: str,
    api_secret: str,
    channel: str,
    event: str = "subscribe",
    payload: list[str] | None = None,
    ts_sec: int | None = None,
) -> dict[str, Any]:
    """Generate Gate.io API v4 HMAC-SHA512 signed private WebSocket frame."""
    ts = int(time.time()) if ts_sec is None else int(ts_sec)
    sign_str = f"channel={channel}&event={event}&time={ts}"
    sig = hmac.new(api_secret.encode("utf-8"), sign_str.encode("utf-8"), hashlib.sha512).hexdigest()
    return {
        "time": ts,
        "channel": channel,
        "event": event,
        "payload": list(payload or ["!all"]),
        "auth": {
            "method": "api_key",
            "KEY": api_key,
            "SIGN": sig,
        },
    }


def _format_decimal_plain(value: Decimal) -> str:
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if dec == 0:
        return "0"
    text = format(dec.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _sanitize_code(code: Any) -> str:
    raw = str(code or "").strip()
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in ("_", "-"))
    return cleaned[:32] or "unknown"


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


def _is_gate_definite_place_reject(label: Any, message: Any = "", http_status: int = 400) -> bool:
    if http_status >= 500 or http_status in (408, 429):
        return False
    label_u = str(label or "").strip().upper()
    msg_l = str(message or "").lower()
    if label_u in _GATE_AMBIGUOUS_LABELS or any(tok in msg_l for tok in _GATE_AMBIGUOUS_MSG_TOKENS):
        return False
    if label_u in _GATE_DEFINITE_PLACE_REJECT_LABELS:
        return True
    if 400 <= http_status < 500 and label_u and any(tok in msg_l for tok in _GATE_DEFINITE_MSG_TOKENS):
        return True
    return False


def _map_gate_order_status(
    raw_status: Any,
    finish_as: Any,
    *,
    filled_contracts: Decimal,
    target_contracts: Decimal,
) -> str:
    st = str(raw_status or "").strip().lower()
    fa = str(finish_as or "").strip().lower()
    if st == "open":
        return "PARTIAL" if filled_contracts > 0 else "OPEN"
    if st in ("finished", "closed"):
        if fa == "filled" or (target_contracts > 0 and filled_contracts >= target_contracts):
            return "FILLED"
        if fa == "poc" and filled_contracts <= 0:
            return "REJECTED"
        return "CANCELED"
    if filled_contracts > 0:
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


class _GateKeepAliveRestClient:
    """Thread-safe persistent HTTP(S) client targeting Gate API origin with full /api/v4/... wire paths."""

    def __init__(self, base_url: str = GATE_REST_BASE, *, timeout_secs: float = 10.0) -> None:
        parsed = urllib.parse.urlsplit(base_url.rstrip("/"))
        if parsed.scheme not in ("https", "http") or not parsed.netloc or not parsed.hostname:
            raise ValueError(f"invalid Gate REST base URL: {base_url!r}")
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self.base_path = parsed.path.rstrip("/") or GATE_API_V4_PREFIX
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
        full_path_and_query: str,
        *,
        headers: Mapping[str, str],
        body_str: str = "",
    ) -> tuple[int, Any]:
        method_up = method.upper()
        req_headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
            "Connection": "keep-alive",
            **GATE_DECIMAL_HEADER,
        }
        req_headers.update(headers)
        body_bytes = body_str.encode("utf-8") if body_str else None
        with self._lock:
            for attempt in (0, 1):
                reused = self._conn is not None
                if self._conn is None:
                    self._conn = self._new_conn()
                conn = self._conn
                try:
                    conn.request(method_up, full_path_and_query, body=body_bytes, headers=req_headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    conn_hdr = str(resp.getheader("Connection") or "").lower()
                    if conn_hdr == "close":
                        self._drop_conn_locked()
                except _GATE_TRANSIENT_HTTP_ERRORS as exc:
                    self._drop_conn_locked()
                    if method_up == "GET" and attempt == 0 and reused:
                        continue
                    raise GateTransportError(f"gate rest transport failed: {type(exc).__name__}") from None
                except (TimeoutError, OSError, ssl.SSLError, http.client.HTTPException) as exc:
                    self._drop_conn_locked()
                    raise GateTransportError(f"gate rest failed: {type(exc).__name__}") from None

                if resp.status >= 500 or resp.status in (408, 429):
                    raise GateTransportError(f"gate rest http {resp.status}")

                try:
                    parsed = json.loads(raw)
                except Exception:
                    raise GateTransportError(f"gate rest invalid json (status={resp.status})") from None
                if not isinstance(parsed, (dict, list)):
                    raise GateTransportError(f"gate rest non-json-container response (status={resp.status})")
                return int(resp.status), parsed
        raise GateTransportError("gate rest transport exhausted")


@dataclass
class _TrackedOrder:
    client_order_id: str
    gate_text: str
    instrument_id: str
    raw_symbol: str
    side: str
    order_type: str
    qty_contracts: Decimal
    price: Decimal | None
    post_only: bool
    ioc: bool
    reduce_only: bool
    contract_multiplier: Decimal | None = None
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


class GateVenueGateway:
    """Non-blocking async Python Gate.io v4 USDT-M execution gateway implementing VenueGateway."""

    def __init__(
        self,
        *,
        environment: str = "mainnet",
        environ: Mapping[str, str] | None = None,
        rest_base_url: str | None = None,
        ws_url: str | None = None,
        rest_request: Callable[[str, str, dict[str, Any] | None], Any] | None = None,
        enable_ws: bool | None = None,
        contract_multipliers: Mapping[str, Decimal] | None = None,
        user_id: int | str | None = None,
        ping_interval_secs: float = 20.0,
        recv_timeout_secs: float = 10.0,
        resync_interval_secs: float = 5.0,
        http_timeout_secs: float = 10.0,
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
        eff_rest_base = rest_base_url or gate_rest_base_url(environment)
        parsed_base = urllib.parse.urlsplit(eff_rest_base.rstrip("/"))
        self._api_prefix = parsed_base.path.rstrip("/") or GATE_API_V4_PREFIX
        if not self._api_prefix.startswith("/api/v4/"):
            self._api_prefix = GATE_API_V4_PREFIX
        self.ws_url = ws_url or gate_ws_url(environment)
        self._rest_request_override = rest_request
        self._rest_client = None if rest_request is not None else _GateKeepAliveRestClient(
            eff_rest_base, timeout_secs=http_timeout_secs
        )
        self._enable_ws = (ws_url is not None or rest_request is None) if enable_ws is None else bool(enable_ws)
        self.ping_interval_secs = max(0.05, float(ping_interval_secs))
        self.recv_timeout_secs = max(0.05, float(recv_timeout_secs))
        self.resync_interval_secs = max(0.05, float(resync_interval_secs))
        self.reconnect_backoffs = reconnect_backoffs or (1.0, 2.0, 5.0, 10.0, 30.0)
        self.shutdown_drain_timeout_secs = max(0.05, float(shutdown_drain_timeout_secs))
        self.uncertain_error_max_checks = max(1, int(uncertain_error_max_checks))
        self.fee_backfill_max_attempts = max(1, int(fee_backfill_max_attempts))
        self.terminal_retention_secs = max(0.0, float(terminal_retention_secs))
        self.terminal_prune_threshold = max(1, int(terminal_prune_threshold))

        self._mult_lock = threading.Lock()
        self._contract_multipliers: dict[str, Decimal] = {}
        if contract_multipliers:
            self.update_contract_multipliers(contract_multipliers)
        self._user_id_lock = threading.Lock()
        self._user_id: str = self._normalize_user_id(user_id)

        self._orders_lock = threading.Lock()
        self._orders: dict[str, _TrackedOrder] = {}
        self._active_coids: set[str] = set()
        self._vid_to_coid: dict[str, str] = {}
        self._coid_to_text: dict[str, str] = {}
        self._text_to_coid: dict[str, str] = {}
        self._pending_cancel_rejects: set[str] = set()

        self._cmd_queue: queue.Queue[tuple[str, str]] = queue.Queue()
        self._backfill_queue: queue.Queue[str] = queue.Queue()
        self._event_queue: queue.Queue[GateGatewayEvent] = queue.Queue(maxsize=event_queue_maxsize)
        self._log_queue: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=log_queue_maxsize)

        self._loop_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cmd_wake_evt: asyncio.Event | None = None
        self._resync_wake_evt: asyncio.Event | None = None
        self._stop_evt: asyncio.Event | None = None
        self._stop_flag = False
        self._started_ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws_subs_ready = False
        self._force_resync_pending = False
        self._order_async_locks: dict[str, asyncio.Lock] = {}

    @property
    def contract_multipliers(self) -> dict[str, Decimal]:
        with self._mult_lock:
            return dict(self._contract_multipliers)

    def update_contract_multipliers(self, multipliers: Mapping[str, Decimal]) -> None:
        cleaned: dict[str, Decimal] = {}
        for k, v in multipliers.items():
            key = str(k or "").strip().upper()
            dec = _parse_optional_decimal(v)
            if not key or dec is None or dec <= 0:
                continue
            cleaned[key] = dec
            if key.endswith("-PERP.GATE"):
                try:
                    cleaned[gate_raw_symbol(key)] = dec
                except ValueError:
                    pass
            else:
                try:
                    cleaned[gate_instrument_id(key)] = dec
                except ValueError:
                    pass
        if cleaned:
            with self._mult_lock:
                self._contract_multipliers.update(cleaned)

    def _get_cached_multiplier(self, raw_symbol: str, instrument_id: str | None = None) -> Decimal | None:
        raw_u = str(raw_symbol or "").strip().upper()
        iid_u = str(instrument_id or "").strip().upper()
        with self._mult_lock:
            if iid_u and iid_u in self._contract_multipliers:
                return self._contract_multipliers[iid_u]
            if raw_u and raw_u in self._contract_multipliers:
                return self._contract_multipliers[raw_u]
        return None

    def _resolve_multiplier(self, raw_symbol: str, instrument_id: str | None = None) -> Decimal | None:
        cached = self._get_cached_multiplier(raw_symbol, instrument_id)
        if cached is not None and cached > 0:
            return cached
        full_path = f"{self._api_prefix}/contracts"
        try:
            status, payload = self._public_rest_get(full_path)
        except Exception as exc:
            self._enqueue_log("WARNING", f"[gate.gw] contracts fetch failed: {type(exc).__name__}")
            return None
        if status >= 400 or not isinstance(payload, list):
            return None
        parsed = parse_gate_contracts(payload)
        if not parsed:
            return None
        to_update: dict[str, Decimal] = {}
        for r_sym, (spec, _meta) in parsed.items():
            if spec.contract_multiplier > 0:
                to_update[r_sym] = spec.contract_multiplier
                to_update[spec.instrument_id] = spec.contract_multiplier
        if to_update:
            self.update_contract_multipliers(to_update)
        return self._get_cached_multiplier(raw_symbol, instrument_id)

    def _env_map(self) -> Mapping[str, str]:
        return os.environ if self._environ is None else self._environ

    def _credential_keys(self) -> tuple[str, str]:
        return gate_credential_keys(self.environment)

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
            raise GatePreflightError(f"GATE credentials missing from environment: {', '.join(missing)}")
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

    def _enqueue_event(self, evt: GateGatewayEvent) -> None:
        if evt.cancel_rejected and evt.client_order_id:
            with self._orders_lock:
                self._pending_cancel_rejects.add(evt.client_order_id)
        try:
            self._event_queue.put_nowait(evt)
        except queue.Full:
            pass

    def drain_events(self, max_items: int = 1000) -> list[GateGatewayEvent]:
        limit = max(1, int(max_items))
        with self._orders_lock:
            pending_coids = sorted(self._pending_cancel_rejects)
            emit_coids = pending_coids[:limit]
            self._pending_cancel_rejects.difference_update(emit_coids)
        out: list[GateGatewayEvent] = [
            GateGatewayEvent(client_order_id=coid, cancel_rejected=True)
            for coid in emit_coids
        ]
        emitted_cancel_rej = set(emit_coids)
        rem = limit - len(out)
        if rem > 0:
            for evt in _drain_queue_items(self._event_queue, rem):
                if evt.cancel_rejected and evt.client_order_id in emitted_cancel_rej:
                    if evt.fee_usd is None and not evt.fee_invalid and not evt.fee_cleared:
                        continue
                    evt = GateGatewayEvent(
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
            t = threading.Thread(target=self._run_thread, name="gate-private-gw", daemon=True)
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

    def _normalize_rest_override_result(self, resp: Any) -> tuple[int, Any]:
        if (
            isinstance(resp, tuple)
            and len(resp) == 2
            and isinstance(resp[0], int)
            and not isinstance(resp[0], bool)
        ):
            status, payload = int(resp[0]), resp[1]
        else:
            payload = resp
            if isinstance(payload, dict) and payload.get("label"):
                status = 404 if str(payload.get("label")).strip().upper() in _GATE_NOT_FOUND_LABELS else 400
            else:
                status = 200
        if status >= 500 or status in (408, 429):
            raise GateTransportError(f"gate rest http {status}")
        if not isinstance(payload, (dict, list)):
            raise GateTransportError("gate rest invalid response type")
        return status, payload

    def _public_rest_get(self, full_path: str) -> tuple[int, Any]:
        if self._rest_request_override is not None:
            try:
                resp = self._rest_request_override("GET", full_path, None)
            except GateTransportError:
                raise
            except Exception as exc:
                raise GateTransportError(f"gate public rest error: {type(exc).__name__}") from None
            return self._normalize_rest_override_result(resp)
        assert self._rest_client is not None
        return self._rest_client.request_json("GET", full_path, headers=GATE_DECIMAL_HEADER)

    def _signed_rest(
        self,
        method: str,
        suffix_path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        method_up = method.upper()
        full_path = suffix_path if suffix_path.startswith("/api/v4/") else f"{self._api_prefix}{suffix_path}"
        qs = ""
        if params:
            items = sorted((str(k), str(v)) for k, v in params.items() if v is not None and str(v) != "")
            qs = urllib.parse.urlencode(items)
        full_path_and_query = f"{full_path}?{qs}" if qs else full_path

        if self._rest_request_override is not None:
            try:
                resp = self._rest_request_override(method_up, full_path_and_query, body)
            except GateTransportError:
                raise
            except Exception as exc:
                raise GateTransportError(f"gate rest error: {type(exc).__name__}") from None
            return self._normalize_rest_override_result(resp)

        creds = self._require_creds()
        k1, k2 = self._credential_keys()
        body_str = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = gate_rest_headers(
            api_key=creds[k1],
            api_secret=creds[k2],
            method=method_up,
            request_path=full_path,
            query_string=qs,
            body_str=body_str,
        )
        assert self._rest_client is not None
        return self._rest_client.request_json(
            method_up,
            full_path_and_query,
            headers=headers,
            body_str=body_str,
        )

    @staticmethod
    def _extract_error_label_msg(status: int, payload: Any) -> tuple[str | None, str]:
        if isinstance(payload, dict) and payload.get("label"):
            return str(payload.get("label")).strip().upper(), str(payload.get("message") or payload.get("detail") or "")
        if status >= 400:
            msg = str(payload.get("message") or "") if isinstance(payload, dict) else ""
            return f"HTTP_{status}", msg
        return None, ""

    @staticmethod
    def _normalize_user_id(raw_uid: Any) -> str:
        if isinstance(raw_uid, bool) or not isinstance(raw_uid, (int, str)):
            return ""
        text = str(raw_uid).strip()
        if not text.isascii() or not text.isdigit() or int(text) <= 0:
            return ""
        return text

    @classmethod
    def _extract_account_user_id(cls, resp: Any) -> str:
        if not isinstance(resp, dict):
            return ""
        raw_uid = resp.get("user") if resp.get("user") not in (None, "") else resp.get("user_id")
        return cls._normalize_user_id(raw_uid)

    def _cache_user_id(self, uid: str) -> None:
        clean = self._normalize_user_id(uid)
        if not clean:
            return
        with self._user_id_lock:
            self._user_id = clean

    def _lookup_account_detail_uid_sync(self) -> tuple[str, str | None]:
        """Fallback to GET /api/v4/account/detail to resolve user_id. Returns (uid, error_code)."""
        try:
            status, resp = self._signed_rest("GET", "/api/v4/account/detail")
        except Exception as exc:
            return "", type(exc).__name__
        label, _ = self._extract_error_label_msg(status, resp)
        if label is not None:
            return "", _sanitize_code(label)
        uid = self._extract_account_user_id(resp)
        if not uid:
            return "", "missing_user_id"
        return uid, None

    def _resolve_user_id_sync(self) -> str:
        with self._user_id_lock:
            if self._user_id:
                return self._user_id
        status, resp = self._signed_rest("GET", "/accounts")
        label, _ = self._extract_error_label_msg(status, resp)
        if label is not None:
            raise GateTransportError(f"gate accounts uid lookup failed label={_sanitize_code(label)}")
        uid = self._extract_account_user_id(resp)
        if not uid:
            uid, det_err = self._lookup_account_detail_uid_sync()
            if not uid:
                raise GateTransportError(f"gate accounts response missing user uid ({det_err or 'unknown'})")
        self._cache_user_id(uid)
        return uid

    def preflight_check(self) -> None:
        """Synchronously verify Gate.io USDT-M credentials, single-position mode, and USDT settle."""
        self._require_creds()
        try:
            status, resp = self._signed_rest("GET", "/accounts")
        except GatePreflightError:
            raise
        except Exception as exc:
            raise GatePreflightError(f"Gate preflight accounts request failed: {type(exc).__name__}") from None

        label, _ = self._extract_error_label_msg(status, resp)
        if label is not None:
            raise GatePreflightError(f"Gate preflight failed (label={_sanitize_code(label)})")
        if not isinstance(resp, dict):
            raise GatePreflightError("Gate preflight returned invalid account payload")

        if resp.get("in_dual_mode") is not False:
            raise GatePreflightError(
                f"Gate account must be in one-way mode (in_dual_mode=false), got {resp.get('in_dual_mode')!r}"
            )
        pos_mode = resp.get("position_mode")
        if pos_mode is not None and str(pos_mode).strip() != "" and str(pos_mode).strip().lower() != "single":
            raise GatePreflightError(f"Gate position_mode must be single, got {_sanitize_code(pos_mode)}")
        ccy = str(resp.get("currency") or "").strip().upper()
        if ccy != "USDT":
            raise GatePreflightError(f"Gate account currency must be USDT, got {ccy or 'missing'}")
        uid = self._extract_account_user_id(resp)
        if uid:
            self._cache_user_id(uid)
        elif self._enable_ws:
            with self._user_id_lock:
                cached_uid = self._user_id
            if not cached_uid:
                det_uid, det_err = self._lookup_account_detail_uid_sync()
                if not det_uid:
                    raise GatePreflightError(
                        f"Gate preflight failed to resolve account user id for private WS ({det_err or 'unknown'})"
                    )
                self._cache_user_id(det_uid)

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
        raw_sym = gate_raw_symbol(instrument_id)
        gate_text = encode_gate_client_text(client_order_id)
        cached_mult = self._get_cached_multiplier(raw_sym, instrument_id)
        rec = _TrackedOrder(
            client_order_id=client_order_id,
            gate_text=gate_text,
            instrument_id=instrument_id,
            raw_symbol=raw_sym,
            side=side.upper(),
            order_type="LIMIT",
            qty_contracts=qty_contracts,
            price=price,
            post_only=bool(post_only),
            ioc=bool(ioc),
            reduce_only=bool(reduce_only),
            contract_multiplier=cached_mult,
            last_resync_ts=time.monotonic(),
        )
        with self._orders_lock:
            existing = self._orders.get(client_order_id)
            if existing is not None:
                return existing.to_ack()
            self._orders[client_order_id] = rec
            self._active_coids.add(client_order_id)
            self._coid_to_text[client_order_id] = gate_text
            self._text_to_coid[gate_text] = client_order_id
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
        raw_sym = gate_raw_symbol(instrument_id)
        gate_text = encode_gate_client_text(client_order_id)
        cached_mult = self._get_cached_multiplier(raw_sym, instrument_id)
        rec = _TrackedOrder(
            client_order_id=client_order_id,
            gate_text=gate_text,
            instrument_id=instrument_id,
            raw_symbol=raw_sym,
            side=side.upper(),
            order_type="MARKET",
            qty_contracts=qty_contracts,
            price=None,
            post_only=False,
            ioc=True,
            reduce_only=bool(reduce_only),
            contract_multiplier=cached_mult,
            last_resync_ts=time.monotonic(),
        )
        with self._orders_lock:
            existing = self._orders.get(client_order_id)
            if existing is not None:
                return existing.to_ack()
            self._orders[client_order_id] = rec
            self._active_coids.add(client_order_id)
            self._coid_to_text[client_order_id] = gate_text
            self._text_to_coid[gate_text] = client_order_id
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
            self._enqueue_log("ERROR", f"[gate.gw] fatal loop error: {type(exc).__name__}")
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
                            f"[gate.gw] shutdown drain timeout ({self.shutdown_drain_timeout_secs:.2f}s) with unconfirmed place orders={','.join(unfinished_places)}",
                        )
                    elif unfinished_cancels:
                        self._enqueue_log(
                            "WARNING",
                            f"[gate.gw] shutdown drain timeout ({self.shutdown_drain_timeout_secs:.2f}s) with pending cancels={','.join(unfinished_cancels)}",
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
                text_key = self._coid_to_text.pop(coid, None)
                if text_key:
                    self._text_to_coid.pop(text_key, None)
                pruned.append(coid)
        if pruned:
            pruned_set = set(pruned)
            stale_vids = [vid for vid, mapped in self._vid_to_coid.items() if mapped in pruned_set]
            for vid in stale_vids:
                self._vid_to_coid.pop(vid, None)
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

    def _resolve_coid_locked(self, text_or_coid: Any, venue_oid: Any) -> str | None:
        raw_txt = str(text_or_coid or "").strip()
        if raw_txt:
            if raw_txt in self._orders:
                return raw_txt
            mapped_txt = self._text_to_coid.get(raw_txt)
            if mapped_txt and mapped_txt in self._orders:
                return mapped_txt
            if raw_txt.startswith("t-") and raw_txt[2:] in self._orders:
                return raw_txt[2:]
        vid = str(venue_oid or "").strip()
        if vid and vid in self._vid_to_coid:
            mapped_vid = self._vid_to_coid[vid]
            if mapped_vid in self._orders:
                return mapped_vid
        return None

    def _ensure_order_multiplier(self, rec_raw_sym: str, rec_iid: str, existing_mult: Decimal | None) -> Decimal | None:
        if existing_mult is not None and existing_mult > 0:
            return existing_mult
        return self._resolve_multiplier(rec_raw_sym, rec_iid)

    def _apply_order_snapshot_dict(
        self,
        data: Mapping[str, Any],
        *,
        fallback_coid: str | None = None,
        emit_event: bool = True,
    ) -> tuple[str | None, bool, bool]:
        """Update tracked order from Gate order REST response or WS futures.orders row."""
        raw_text = data.get("text") or fallback_coid
        raw_vid = data.get("id_string") if data.get("id_string") not in (None, "") else data.get("id")

        with self._orders_lock:
            coid = self._resolve_coid_locked(raw_text, raw_vid)
            if coid is None:
                return None, False, False
            rec0 = self._orders[coid]
            raw_sym = rec0.raw_symbol
            iid = rec0.instrument_id
            existing_mult = rec0.contract_multiplier

        mult = self._ensure_order_multiplier(raw_sym, iid, existing_mult)
        if mult is None or mult <= 0:
            self._enqueue_log("ERROR", f"[gate.gw] missing quanto_multiplier for {raw_sym}; cannot scale order snapshot")
            return coid, False, False

        size_dec = _parse_optional_decimal(data.get("size"))
        left_dec = _parse_optional_decimal(data.get("left"))
        fill_px_dec = _parse_optional_decimal(data.get("fill_price"))
        raw_status = data.get("status")
        finish_as = data.get("finish_as")

        needs_backfill = False
        changed = False
        event_to_emit: GateGatewayEvent | None = None
        with self._orders_lock:
            rec = self._orders.get(coid)
            if rec is None:
                return None, False, False
            rec.contract_multiplier = mult
            prev_fee_usd = rec.fee_usd
            rec.submit_uncertain = False
            rec.not_found_confirmations = 0
            rec.uncertain_error_checks = 0
            vid_str = str(raw_vid or "").strip()
            if vid_str and not rec.venue_order_id:
                rec.venue_order_id = vid_str
                self._vid_to_coid[vid_str] = coid
            elif vid_str:
                self._vid_to_coid.setdefault(vid_str, coid)

            target_contracts = abs(size_dec) if size_dec is not None and size_dec != 0 else rec.qty_contracts
            if size_dec is not None and left_dec is not None:
                filled_contracts = max(Decimal("0"), abs(size_dec) - abs(left_dec))
            else:
                filled_contracts = Decimal("0")
            snap_base_qty = filled_contracts * mult

            new_filled = max(rec.filled_base_qty, snap_base_qty)
            filled_increased = new_filled > rec.filled_base_qty
            if filled_increased:
                rec.filled_base_qty = new_filled
                changed = True
            if (
                fill_px_dec is not None
                and fill_px_dec > 0
                and snap_base_qty > 0
                and snap_base_qty >= rec.filled_base_qty
                and snap_base_qty >= rec.order_level_price_qty
            ):
                if rec.avg_fill_price != fill_px_dec or snap_base_qty > rec.order_level_price_qty:
                    rec.avg_fill_price = fill_px_dec
                    rec.order_level_price_qty = snap_base_qty
                    changed = True

            eff_filled_contracts = rec.filled_base_qty / mult if mult > 0 else filled_contracts
            mapped_status = _map_gate_order_status(
                raw_status,
                finish_as,
                filled_contracts=eff_filled_contracts,
                target_contracts=target_contracts,
            )
            if rec.status in TERMINAL_ORDER_STATUSES:
                if rec.status != "FILLED" and mapped_status == "FILLED":
                    self._mark_terminal_locked(rec, "FILLED")
                    changed = True
            else:
                if mapped_status in TERMINAL_ORDER_STATUSES:
                    reason_str = (
                        f"gate_finish_{_sanitize_code(finish_as)}"
                        if mapped_status == "REJECTED" and finish_as
                        else None
                    )
                    self._mark_terminal_locked(rec, mapped_status, reason=reason_str)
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
                event_to_emit = GateGatewayEvent(
                    client_order_id=coid,
                    fee_usd=None if rec.fee_invalid else rec.fee_usd,
                    fee_invalid=rec.fee_invalid,
                    fee_cleared=fee_cleared,
                )

        if emit_event and event_to_emit is not None:
            self._enqueue_event(event_to_emit)
        return coid, needs_backfill, changed

    def _parse_gate_trade_fee(self, row: Mapping[str, Any]) -> tuple[bool, Decimal | None]:
        point_fee = _parse_optional_decimal(row.get("point_fee"))
        if point_fee is not None and point_fee > 0:
            return True, None
        gt_fee = _parse_optional_decimal(row.get("gt_fee"))
        if gt_fee is not None and gt_fee > 0:
            return True, None
        fee_ccy = str(row.get("fee_currency") or row.get("fee_coin") or "").strip().upper()
        if fee_ccy and fee_ccy != "USDT":
            return True, None
        fee_dec = _parse_optional_decimal(row.get("fee"))
        if fee_dec is None:
            return False, None
        # Gate futures trade fee is positive when charged, negative for maker rebates.
        return False, max(Decimal("0"), fee_dec)

    def _apply_fill_rows(
        self,
        rows: list[Any],
        *,
        fallback_coid: str | None = None,
        emit_event: bool = True,
    ) -> set[str]:
        """Deduplicate per-trade fills by (coid, trade_id), converting contracts -> base_qty."""
        resolved_mults: dict[str, Decimal] = {}
        candidate_orders: dict[str, tuple[str, str, Decimal | None]] = {}
        with self._orders_lock:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                raw_vid = row.get("order_id") if row.get("order_id") is not None else row.get("order_id_string")
                coid = self._resolve_coid_locked(row.get("text") or fallback_coid, raw_vid)
                if coid is not None and coid not in candidate_orders:
                    rec0 = self._orders[coid]
                    candidate_orders[coid] = (rec0.raw_symbol, rec0.instrument_id, rec0.contract_multiplier)

        for coid, (raw_sym, iid, existing_mult) in candidate_orders.items():
            mult = self._ensure_order_multiplier(raw_sym, iid, existing_mult)
            if mult is not None and mult > 0:
                resolved_mults[coid] = mult
            else:
                self._enqueue_log("ERROR", f"[gate.gw] missing quanto_multiplier for {raw_sym}; skipping trade fill")

        touched_coids: set[str] = set()
        prev_fees: dict[str, Decimal | None] = {}
        events_to_emit: list[GateGatewayEvent] = []
        with self._orders_lock:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                raw_vid = row.get("order_id") if row.get("order_id") is not None else row.get("order_id_string")
                coid = self._resolve_coid_locked(row.get("text") or fallback_coid, raw_vid)
                if coid is None or coid not in resolved_mults:
                    continue
                mult = resolved_mults[coid]
                rec = self._orders[coid]
                rec.contract_multiplier = mult
                if coid not in prev_fees:
                    prev_fees[coid] = rec.fee_usd
                rec.submit_uncertain = False
                rec.not_found_confirmations = 0
                rec.uncertain_error_checks = 0
                vid_str = str(raw_vid or "").strip()
                if vid_str:
                    if not rec.venue_order_id:
                        rec.venue_order_id = vid_str
                    self._vid_to_coid.setdefault(vid_str, coid)

                raw_tid = row.get("id") if row.get("id") is not None else row.get("id_string")
                trade_id = str(raw_tid).strip() if raw_tid not in (None, "") else ""
                dedup_id = (
                    trade_id
                    or f"anon:{row.get('create_time_ms') or row.get('create_time') or ''}:{row.get('size') or ''}"
                )

                contracts_raw = _parse_optional_decimal(row.get("size"))
                qty_base = abs(contracts_raw) * mult if contracts_raw is not None and contracts_raw != 0 else None
                px_dec = _parse_optional_decimal(row.get("price"))
                fee_invalid, trade_fee = self._parse_gate_trade_fee(row)

                row_changed = False
                if dedup_id not in rec.seen_trade_ids:
                    rec.seen_trade_ids.add(dedup_id)
                    row_changed = True

                eff_qty = rec.filled_by_trade_id.get(dedup_id)
                if eff_qty is None and qty_base is not None and qty_base > 0:
                    rec.filled_by_trade_id[dedup_id] = qty_base
                    eff_qty = qty_base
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

                target_base_qty = rec.qty_contracts * mult
                if rec.status not in TERMINAL_ORDER_STATUSES:
                    if target_base_qty > 0 and rec.filled_base_qty >= target_base_qty:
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
                    GateGatewayEvent(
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
        any_touched = False
        offset = 0
        for _ in range(5):
            params = {
                "contract": raw_symbol,
                "order": venue_order_id,
                "limit": "100",
                "offset": str(offset),
            }
            try:
                status, resp = self._signed_rest("GET", "/my_trades", params=params)
            except Exception as exc:
                self._enqueue_log("WARNING", f"[gate.gw] my_trades failed for {coid}: {type(exc).__name__}")
                break
            label, _ = self._extract_error_label_msg(status, resp)
            if label is not None or not isinstance(resp, list) or not resp:
                break
            touched = self._apply_fill_rows(resp, fallback_coid=coid, emit_event=False)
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
            offset += len(resp)

        if any_touched:
            with self._orders_lock:
                rec = self._orders.get(coid)
                if rec is not None:
                    evt = GateGatewayEvent(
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
        gate_text: str = "",
        *,
        backfill_fills: bool = True,
    ) -> str:
        """Query REST GET /orders/{order_id} and update state. Returns 'FOUND', 'NOT_FOUND', or 'ERROR'."""
        lookup_id = venue_order_id or gate_text or encode_gate_client_text(coid)
        suffix = f"/orders/{urllib.parse.quote(lookup_id, safe='')}"
        try:
            status, resp = self._signed_rest("GET", suffix)
        except Exception as exc:
            self._enqueue_log("WARNING", f"[gate.gw] order detail failed for {coid}: {type(exc).__name__}")
            return "ERROR"

        label, _ = self._extract_error_label_msg(status, resp)
        if status == 404 or label in _GATE_NOT_FOUND_LABELS:
            return "NOT_FOUND"
        if label is not None or not isinstance(resp, dict):
            return "ERROR"

        with self._orders_lock:
            cur0 = self._orders.get(coid)
            prev_fee_usd = cur0.fee_usd if cur0 is not None else None

        _, needs_backfill, _ = self._apply_order_snapshot_dict(
            resp,
            fallback_coid=coid,
            emit_event=False,
        )
        if backfill_fills and needs_backfill:
            should_fetch_fills = False
            vid = str(resp.get("id_string") or resp.get("id") or venue_order_id or "").strip()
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
                evt = GateGatewayEvent(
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

    def _reconcile_uncertain_place_sync(self, raw_sym: str, coid: str, gate_text: str, detail_msg: str) -> str:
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
            f"[gate.gw] place uncertain ({detail_msg}); checking /orders/{{text}} for {coid}",
        )
        outcome = self._query_order_detail_sync(raw_sym, coid, "", gate_text)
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
            raw_sym = rec.raw_symbol
            iid = rec.instrument_id
            existing_mult = rec.contract_multiplier
            side = rec.side
            qty_contracts = rec.qty_contracts
            order_type = rec.order_type
            price = rec.price
            post_only = rec.post_only
            ioc = rec.ioc
            reduce_only = rec.reduce_only
            gate_text = rec.gate_text

        mult = self._ensure_order_multiplier(raw_sym, iid, existing_mult)
        if mult is None or mult <= 0:
            self._enqueue_log("ERROR", f"[gate.gw] rejecting {coid}: missing quanto_multiplier for {raw_sym}")
            with self._orders_lock:
                cur = self._orders.get(coid)
                if cur is not None and cur.status not in TERMINAL_ORDER_STATUSES:
                    self._mark_terminal_locked(cur, "REJECTED", reason="gate_missing_quanto_multiplier")
            self._enqueue_event(GateGatewayEvent(client_order_id=coid))
            return

        with self._orders_lock:
            cur_rec = self._orders.get(coid)
            if cur_rec is None or cur_rec.status in TERMINAL_ORDER_STATUSES:
                return
            cur_rec.contract_multiplier = mult

        signed_contracts = abs(qty_contracts) if side == "BUY" else -abs(qty_contracts)
        body: dict[str, Any] = {
            "contract": raw_sym,
            "size": _format_decimal_plain(signed_contracts),
            "reduce_only": bool(reduce_only),
            "text": gate_text,
        }
        if order_type == "LIMIT" and price is not None:
            body["price"] = _format_decimal_plain(price)
            if post_only:
                body["tif"] = "poc"
            elif ioc:
                body["tif"] = "ioc"
            else:
                body["tif"] = "gtc"
        else:
            body["price"] = "0"
            body["tif"] = "ioc"

        try:
            status, resp = self._signed_rest("POST", "/orders", body=body)
        except Exception as exc:
            outcome = self._reconcile_uncertain_place_sync(raw_sym, coid, gate_text, type(exc).__name__)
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

        label, err_msg = self._extract_error_label_msg(status, resp)
        if label is None and isinstance(resp, dict):
            vid = str(resp.get("id_string") or resp.get("id") or "").strip()
            _, needs_backfill, _ = self._apply_order_snapshot_dict(
                resp,
                fallback_coid=coid,
                emit_event=True,
            )
            if needs_backfill:
                if not self._ws_subs_ready:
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

        if not _is_gate_definite_place_reject(label, err_msg, http_status=status):
            outcome = self._reconcile_uncertain_place_sync(raw_sym, coid, gate_text, f"label={_sanitize_code(label)}")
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

        self._enqueue_log("WARNING", f"[gate.gw] place rejected label={_sanitize_code(label)} coid={coid}")
        with self._orders_lock:
            cur = self._orders.get(coid)
            if cur is not None and cur.status not in TERMINAL_ORDER_STATUSES:
                self._mark_terminal_locked(cur, "REJECTED", reason=f"gate_label_{_sanitize_code(label)}")
        self._enqueue_event(GateGatewayEvent(client_order_id=coid))

    def _exec_cancel_sync(self, coid: str) -> None:
        with self._orders_lock:
            rec = self._orders.get(coid)
            if rec is None or rec.status in TERMINAL_ORDER_STATUSES:
                return
            raw_sym = rec.raw_symbol
            vid = rec.venue_order_id
            gate_text = rec.gate_text
            lookup_id = vid or gate_text

        suffix = f"/orders/{urllib.parse.quote(lookup_id, safe='')}"
        label: str | None = None
        resp: Any = None
        try:
            status, resp = self._signed_rest("DELETE", suffix)
            label, _ = self._extract_error_label_msg(status, resp)
        except Exception as exc:
            self._enqueue_log("WARNING", f"[gate.gw] cancel error ({type(exc).__name__}); checking /orders for {coid}")
            label = "__TRANSPORT__"

        if label is None and isinstance(resp, dict):
            _, needs_backfill, _ = self._apply_order_snapshot_dict(
                resp,
                fallback_coid=coid,
                emit_event=True,
            )
            eff_vid = str(resp.get("id_string") or resp.get("id") or vid or "").strip()
            if needs_backfill and eff_vid:
                self._fetch_order_fills_sync(raw_sym, eff_vid, coid)
            with self._orders_lock:
                cur = self._orders.get(coid)
                still_open = cur is not None and cur.status not in TERMINAL_ORDER_STATUSES
            if not still_open or self._ws_subs_ready:
                return

        outcome = self._query_order_detail_sync(raw_sym, coid, vid, gate_text)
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
                f"[gate.gw] cancel rejected/unconfirmed coid={coid} label={_sanitize_code(label)} detail={outcome}",
            )
            self._enqueue_event(GateGatewayEvent(client_order_id=coid, cancel_rejected=True))

    def _non_terminal_orders_snapshot(self) -> list[tuple[str, str, str, str, float]]:
        with self._orders_lock:
            out: list[tuple[str, str, str, str, float]] = []
            for coid in list(self._active_coids):
                rec = self._orders.get(coid)
                if rec is None or rec.status in TERMINAL_ORDER_STATUSES:
                    self._active_coids.discard(coid)
                    continue
                out.append((rec.client_order_id, rec.raw_symbol, rec.venue_order_id, rec.gate_text, rec.last_resync_ts))
            return out

    def _resync_non_terminal_sync(self, *, force: bool = False) -> None:
        now = time.monotonic()
        for coid, raw_sym, vid, gate_text, last_ts in self._non_terminal_orders_snapshot():
            if not force and (now - last_ts) < self.resync_interval_secs:
                continue
            query_start = time.monotonic()
            outcome = self._query_order_detail_sync(raw_sym, coid, vid, gate_text)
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
                        f"[gate.gw] uncertain submit confirmed absent twice; rejecting {coid}",
                    )
                    self._enqueue_event(GateGatewayEvent(client_order_id=coid))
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
                        f"[gate.gw] uncertain submit unresolved after {alert_checks} detail errors: {coid}",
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

    def _handle_private_ws_message(
        self,
        raw_msg: str | bytes,
        *,
        confirmed_channels: set[str] | None = None,
        rejected_channels: set[str] | None = None,
    ) -> bool:
        text = raw_msg.decode("utf-8", errors="replace") if isinstance(raw_msg, bytes) else raw_msg
        try:
            msg = json.loads(text)
        except Exception:
            return False
        if not isinstance(msg, dict):
            return False

        channel = str(msg.get("channel") or "").strip().lower()
        if channel == "futures.pong":
            return True
        if channel not in _GATE_PRIVATE_WS_CHANNELS:
            return False

        event = str(msg.get("event") or "").strip().lower()
        if event == "subscribe":
            err = msg.get("error")
            res_obj = msg.get("result")
            res_status = str(res_obj.get("status") or "").strip().lower() if isinstance(res_obj, dict) else ""
            if err or res_status == "fail":
                err_code = _sanitize_code(err.get("code") if isinstance(err, dict) else res_status)
                self._enqueue_log("WARNING", f"[gate.ws.priv] subscribe error channel={channel} code={err_code}")
                self._ws_subs_ready = False
                if confirmed_channels is not None:
                    confirmed_channels.discard(channel)
                if rejected_channels is not None:
                    rejected_channels.add(channel)
                return False
            if res_status == "success" or err is None:
                if confirmed_channels is not None:
                    confirmed_channels.add(channel)
                    if _GATE_PRIVATE_WS_CHANNELS <= confirmed_channels:
                        self._ws_subs_ready = True
                if rejected_channels is not None:
                    rejected_channels.discard(channel)
            return False

        if event != "update":
            return False

        if confirmed_channels is not None:
            confirmed_channels.add(channel)
            if _GATE_PRIVATE_WS_CHANNELS <= confirmed_channels:
                self._ws_subs_ready = True
        if rejected_channels is not None:
            rejected_channels.discard(channel)

        result = msg.get("result")
        if isinstance(result, list):
            rows = result
        elif isinstance(result, dict):
            rows = [result]
        else:
            return False

        if channel == "futures.orders":
            need_wake_backfill = False
            for row in rows:
                if not isinstance(row, dict):
                    continue
                coid, needs_backfill, _ = self._apply_order_snapshot_dict(row, emit_event=True)
                if needs_backfill and coid is not None:
                    self._backfill_queue.put(coid)
                    need_wake_backfill = True
            if need_wake_backfill:
                self._wake_resync_async()
        elif channel == "futures.usertrades":
            touched = self._apply_fill_rows(rows, emit_event=True)
            need_wake_backfill = False
            if touched:
                with self._orders_lock:
                    for coid in touched:
                        rec = self._orders.get(coid)
                        if rec is not None and self._needs_fee_backfill_locked(rec):
                            self._backfill_queue.put(coid)
                            need_wake_backfill = True
            if need_wake_backfill:
                self._wake_resync_async()
        return False

    async def _private_ws_loop(self, stop_evt: asyncio.Event) -> None:
        attempt = 0
        while not stop_evt.is_set():
            api_key, api_secret = self._optional_creds()
            if not (api_key and api_secret):
                self._enqueue_log("WARNING", "[gate.ws.priv] credentials unavailable; skipping private WS")
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=self.resync_interval_secs)
                except asyncio.TimeoutError:
                    pass
                continue

            try:
                uid = await asyncio.to_thread(self._resolve_user_id_sync)
                async with websockets.connect(
                    self.ws_url,
                    additional_headers=GATE_DECIMAL_HEADER,
                    ping_interval=None,
                    ping_timeout=None,
                    open_timeout=10.0,
                    close_timeout=3.0,
                ) as ws:
                    self._ws_subs_ready = False
                    attempt = 0
                    confirmed_priv_channels: set[str] = set()
                    rejected_priv_channels: set[str] = set()
                    for ch in sorted(_GATE_PRIVATE_WS_CHANNELS):
                        frame = gate_ws_subscribe_payload(
                            api_key=api_key,
                            api_secret=api_secret,
                            channel=ch,
                            event="subscribe",
                            payload=[uid, "!all"],
                        )
                        await ws.send(json.dumps(frame, separators=(",", ":")))
                    self._enqueue_log("INFO", f"[gate.ws.priv] subscribing private channels ({self.environment})")
                    self._force_resync_pending = True
                    self._wake_resync_async()

                    sub_confirm_deadline = time.monotonic() + self.recv_timeout_secs
                    sub_retry_count = 0
                    max_sub_inline_retries = 1
                    last_ping_sent = time.monotonic()
                    awaiting_pong = False
                    pong_deadline = 0.0
                    recv_task: asyncio.Task[Any] | None = None
                    stop_task: asyncio.Task[Any] = asyncio.create_task(stop_evt.wait())
                    try:
                        while not stop_evt.is_set():
                            now = time.monotonic()
                            subs_pending = not (_GATE_PRIVATE_WS_CHANNELS <= confirmed_priv_channels)
                            if subs_pending and (rejected_priv_channels or now >= sub_confirm_deadline):
                                missing = sorted(_GATE_PRIVATE_WS_CHANNELS - confirmed_priv_channels)
                                if sub_retry_count < max_sub_inline_retries and missing:
                                    sub_retry_count += 1
                                    rejected_priv_channels.clear()
                                    for ch in missing:
                                        frame = gate_ws_subscribe_payload(
                                            api_key=api_key,
                                            api_secret=api_secret,
                                            channel=ch,
                                            event="subscribe",
                                            payload=[uid, "!all"],
                                        )
                                        await ws.send(json.dumps(frame, separators=(",", ":")))
                                    sub_confirm_deadline = time.monotonic() + self.recv_timeout_secs
                                    self._enqueue_log(
                                        "WARNING",
                                        f"[gate.ws.priv] retrying unconfirmed private subscriptions={','.join(missing)}",
                                    )
                                else:
                                    raise RuntimeError(
                                        f"private ws subscription failed/unconfirmed channels={','.join(missing)}"
                                    )

                            if not awaiting_pong and (now - last_ping_sent) >= self.ping_interval_secs:
                                ping_frame = json.dumps(
                                    {"time": int(time.time()), "channel": "futures.ping"},
                                    separators=(",", ":"),
                                )
                                await ws.send(ping_frame)
                                last_ping_sent = now
                                awaiting_pong = True
                                pong_deadline = now + self.recv_timeout_secs
                            next_ping_in = max(0.01, (last_ping_sent + self.ping_interval_secs) - time.monotonic())
                            wait_timeout = (
                                min(next_ping_in, max(0.01, pong_deadline - time.monotonic()))
                                if awaiting_pong
                                else next_ping_in
                            )
                            if subs_pending:
                                wait_timeout = min(wait_timeout, max(0.01, sub_confirm_deadline - time.monotonic()))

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
                                if self._handle_private_ws_message(
                                    raw_msg,
                                    confirmed_channels=confirmed_priv_channels,
                                    rejected_channels=rejected_priv_channels,
                                ):
                                    awaiting_pong = False
                            if awaiting_pong and time.monotonic() >= pong_deadline:
                                raise TimeoutError("private ws pong timeout")
                    finally:
                        for t in (recv_task, stop_task):
                            if t is not None and not t.done():
                                t.cancel()
                                try:
                                    await t
                                except BaseException:
                                    pass
            except asyncio.CancelledError:
                self._ws_subs_ready = False
                break
            except Exception as exc:
                self._ws_subs_ready = False
                if stop_evt.is_set():
                    break
                delay = self.reconnect_backoffs[min(attempt, len(self.reconnect_backoffs) - 1)]
                attempt += 1
                self._enqueue_log(
                    "WARNING",
                    f"[gate.ws.priv] disconnected ({type(exc).__name__}); reconnecting in {delay:.1f}s",
                )
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
            finally:
                self._ws_subs_ready = False
