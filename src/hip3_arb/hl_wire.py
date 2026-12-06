"""Hyperliquid L1 wire formatting, EIP-712 Phantom Agent signing, HTTP info client, and WS executor."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import http.client
import json
import os
import ssl
import struct
import threading
import time
from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak

try:
    from websockets.asyncio.client import connect as ws_connect
except ImportError:  # pragma: no cover
    import websockets

    ws_connect = websockets.connect

HL_HOST = "api.hyperliquid.xyz"
HL_WS_URL = f"wss://{HL_HOST}/ws"
ALO_CLOID_PREFIX = "0xa4b0"


def make_alo_cloid() -> str:
    """Return a canonical 16-byte Hyperliquid cloid (0x + 32 lowercase hex) tagged for hip3_arb Alo exits."""
    return ALO_CLOID_PREFIX + os.urandom(14).hex()


def is_alo_cloid(cloid: object) -> bool:
    """Return True iff cloid is a valid 16-byte hex cloid carrying the hip3_arb Alo prefix."""
    if not isinstance(cloid, str) or len(cloid) != 34:
        return False
    low = cloid.lower()
    if not low.startswith(ALO_CLOID_PREFIX):
        return False
    try:
        bytes.fromhex(low[2:])
    except ValueError:
        return False
    return True


def mp_pack(obj: Any) -> bytes:
    """Canonical MessagePack encoder preserving dict insertion order."""
    if obj is None:
        return b"\xc0"
    if isinstance(obj, bool):
        return b"\xc3" if obj else b"\xc2"
    if isinstance(obj, int):
        if obj >= 0:
            if obj <= 0x7F:
                return bytes([obj])
            if obj <= 0xFF:
                return b"\xcc" + bytes([obj])
            if obj <= 0xFFFF:
                return b"\xcd" + struct.pack(">H", obj)
            if obj <= 0xFFFFFFFF:
                return b"\xce" + struct.pack(">I", obj)
            if obj <= 0xFFFFFFFFFFFFFFFF:
                return b"\xcf" + struct.pack(">Q", obj)
            raise ValueError(f"uint overflow: {obj}")
        if obj >= -32:
            return struct.pack(">b", obj)
        if obj >= -128:
            return b"\xd0" + struct.pack(">b", obj)
        if obj >= -32768:
            return b"\xd1" + struct.pack(">h", obj)
        if obj >= -2147483648:
            return b"\xd2" + struct.pack(">i", obj)
        return b"\xd3" + struct.pack(">q", obj)
    if isinstance(obj, str):
        raw = obj.encode("utf-8")
        n = len(raw)
        if n < 32:
            return bytes([0xA0 | n]) + raw
        if n <= 0xFF:
            return b"\xd9" + bytes([n]) + raw
        if n <= 0xFFFF:
            return b"\xda" + struct.pack(">H", n) + raw
        return b"\xdb" + struct.pack(">I", n) + raw
    if isinstance(obj, (list, tuple)):
        n = len(obj)
        if n < 16:
            hdr = bytes([0x90 | n])
        elif n <= 0xFFFF:
            hdr = b"\xdc" + struct.pack(">H", n)
        else:
            hdr = b"\xdd" + struct.pack(">I", n)
        return hdr + b"".join(mp_pack(item) for item in obj)
    if isinstance(obj, dict):
        n = len(obj)
        if n < 16:
            hdr = bytes([0x80 | n])
        elif n <= 0xFFFF:
            hdr = b"\xde" + struct.pack(">H", n)
        else:
            hdr = b"\xdf" + struct.pack(">I", n)
        parts = [hdr]
        for k, v in obj.items():
            parts.append(mp_pack(k))
            parts.append(mp_pack(v))
        return b"".join(parts)
    raise TypeError(f"Unsupported msgpack type: {type(obj)}")


def dec_to_wire(val: Decimal, max_dec: int) -> str:
    """Format Decimal cleanly up to max_dec without stripping integer zeros like '1000'."""
    s = format(val, f".{max_dec}f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def tick_size_for_px(px: Decimal, sz_decimals: int) -> Decimal:
    """Return minimum valid price increment at px honoring 5 sig figs and max(0, 6-sz_decimals) decimals."""
    if not px.is_finite() or px <= 0:
        raise ValueError(f"Price must be positive finite Decimal, got {px!r}")
    max_dec = max(0, 6 - sz_decimals)
    exp = px.adjusted()
    sig_dec = max(0, 4 - exp)
    dec = min(sig_dec, max_dec)
    return Decimal(10) ** (-dec)


def format_hl_px(px: Decimal, sz_decimals: int, *, round_up: bool) -> str:
    """Format HL perp price honoring <=5 sig figs and <= max(0, 6 - sz_decimals) decimals."""
    if not px.is_finite() or px <= 0:
        raise ValueError(f"Price must be positive finite Decimal, got {px!r}")
    max_dec = max(0, 6 - sz_decimals)
    exp = px.adjusted()
    sig_dec = max(0, 4 - exp)
    dec = min(sig_dec, max_dec)
    quant = Decimal(10) ** (-dec)
    rounded = px.quantize(quant, rounding=ROUND_CEILING if round_up else ROUND_FLOOR)
    if rounded <= 0:
        rounded = quant
    # Re-check if rounding pushed up across a 10^k boundary; 99.999->100 has fewer sig figs anyway
    wire = dec_to_wire(rounded, dec)
    return wire


def format_hl_sz(qty: Decimal, sz_decimals: int) -> str:
    """Format lot size rounded DOWN to sz_decimals without trailing fractional zeros."""
    if not qty.is_finite() or qty <= 0:
        raise ValueError(f"Size must be positive finite Decimal, got {qty!r}")
    step = Decimal(10) ** (-sz_decimals)
    q = (qty // step) * step
    if q <= 0:
        raise ValueError(f"Size quantized to zero: {qty} step={step}")
    return dec_to_wire(q, sz_decimals)


def compute_common_qty(
    clip_usd: Decimal,
    thin_px: Decimal,
    xyz_px: Decimal,
    thin_sz_dec: int,
    xyz_sz_dec: int,
    thin_l1_sz: Decimal,
    max_l1_fraction: Decimal,
    min_notional_usd: Decimal = Decimal("11.0"),
    xyz_l1_sz: Decimal | None = None,
) -> Decimal | None:
    """Compute common delta-neutral quantity capped by thin & xyz L1 depth and valid on both DEXes."""
    if not (
        clip_usd.is_finite()
        and thin_px.is_finite()
        and xyz_px.is_finite()
        and thin_l1_sz.is_finite()
        and max_l1_fraction.is_finite()
        and min_notional_usd.is_finite()
    ):
        return None
    if xyz_l1_sz is not None and (not xyz_l1_sz.is_finite() or xyz_l1_sz <= 0):
        return None
    if thin_px <= 0 or xyz_px <= 0 or thin_l1_sz <= 0:
        return None
    eff_l1_sz = min(thin_l1_sz, xyz_l1_sz) if xyz_l1_sz is not None else thin_l1_sz
    common_dec = min(thin_sz_dec, xyz_sz_dec)
    step = Decimal(10) ** (-common_dec)
    ref_px = max(thin_px, xyz_px)
    max_qty_clip = clip_usd / ref_px
    max_qty_depth = eff_l1_sz * max_l1_fraction
    raw_qty = min(max_qty_clip, max_qty_depth)
    qty = (raw_qty // step) * step
    if qty <= 0:
        return None
    if qty * thin_px < min_notional_usd or qty * xyz_px < min_notional_usd:
        return None
    return qty


def build_order_wire(
    asset: int,
    is_buy: bool,
    px_str: str,
    sz_str: str,
    reduce_only: bool,
    tif: str = "Ioc",
    cloid: str | None = None,
) -> dict[str, Any]:
    """Build Hyperliquid OrderWire with canonical key insertion order (a,b,p,s,r,t[,c])."""
    wire: dict[str, Any] = {
        "a": int(asset),
        "b": bool(is_buy),
        "p": px_str,
        "s": sz_str,
        "r": bool(reduce_only),
        "t": {"limit": {"tif": tif}},
    }
    if cloid is not None:
        wire["c"] = cloid
    return wire


def build_order_action(wires: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "order",
        "orders": wires,
        "grouping": "na",
    }


def build_cancel_action(cancels: list[tuple[int, int]]) -> dict[str, Any]:
    """Build Hyperliquid cancel action with canonical {a, o} elements."""
    return {
        "type": "cancel",
        "cancels": [{"a": int(asset), "o": int(oid)} for asset, oid in cancels],
    }


def build_cancel_by_cloid_action(cancels: list[tuple[int, str]]) -> dict[str, Any]:
    """Build Hyperliquid cancelByCloid action with canonical full keys {asset, cloid}."""
    return {
        "type": "cancelByCloid",
        "cancels": [{"asset": int(asset), "cloid": str(cloid)} for asset, cloid in cancels],
    }


def build_update_leverage_action(asset: int, is_cross: bool, leverage: int) -> dict[str, Any]:
    return {
        "type": "updateLeverage",
        "asset": int(asset),
        "isCross": bool(is_cross),
        "leverage": int(leverage),
    }


def sign_l1_action(
    acct: Account,
    action: dict[str, Any],
    nonce: int,
    vault_address: str | None = None,
) -> dict[str, Any]:
    """Sign any Hyperliquid L1 action using canonical msgpack + EIP-712 Phantom Agent."""
    raw = mp_pack(action) + int(nonce).to_bytes(8, "big")
    if vault_address is None:
        raw += b"\x00"
    else:
        raw += b"\x01" + bytes.fromhex(vault_address.removeprefix("0x"))
    connection_id = keccak(raw)

    typed_data = {
        "domain": {
            "chainId": 1337,
            "name": "Exchange",
            "verifyingContract": "0x0000000000000000000000000000000000000000",
            "version": "1",
        },
        "types": {
            "Agent": [
                {"name": "source", "type": "string"},
                {"name": "connectionId", "type": "bytes32"},
            ],
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
        },
        "primaryType": "Agent",
        "message": {
            "source": "a",
            "connectionId": connection_id,
        },
    }
    encoded = encode_typed_data(full_message=typed_data)
    signed = acct.sign_message(encoded)
    return {
        "r": f"0x{signed.r:064x}",
        "s": f"0x{signed.s:064x}",
        "v": int(signed.v),
    }


@dataclass(frozen=True)
class LegFillResult:
    filled_sz: Decimal
    avg_px: Decimal
    oid: int | None
    status: str  # "filled" | "resting" | "error"
    error: str | None = None


@dataclass(frozen=True)
class BulkOrderOutcome:
    ok: bool
    top_status: str
    ack_ms: float
    legs: tuple[LegFillResult, ...]
    raw_statuses: tuple[Any, ...]
    error: str | None = None


@dataclass(frozen=True)
class CancelOutcome:
    ok: bool
    top_status: str
    ack_ms: float
    statuses: tuple[str, ...]
    raw_statuses: tuple[Any, ...]
    error: str | None = None


@dataclass(frozen=True)
class UserRateLimit:
    cum_vlm_usd: Decimal
    requests_used: int
    requests_cap: int
    requests_surplus: int = 0

    @property
    def headroom(self) -> int:
        return self.requests_cap + max(0, self.requests_surplus) - self.requests_used


def parse_user_rate_limit(raw: Mapping[str, Any]) -> UserRateLimit:
    if not isinstance(raw, Mapping):
        raise ValueError(f"Expected mapping for userRateLimit, got {type(raw).__name__}")
    raw_used = raw.get("nRequestsUsed")
    raw_cap = raw.get("nRequestsCap")
    if raw_used is None or raw_cap is None or isinstance(raw_used, bool) or isinstance(raw_cap, bool):
        raise ValueError(f"Malformed userRateLimit payload missing counters: {dict(raw)!r}")
    raw_surplus = raw.get("nRequestsSurplus", 0)
    if isinstance(raw_surplus, bool):
        raise ValueError(f"Malformed userRateLimit nRequestsSurplus: {raw_surplus!r}")
    raw_vlm = raw.get("cumVlm")
    if isinstance(raw_vlm, bool):
        raise ValueError(f"Malformed userRateLimit cumVlm: {raw_vlm!r}")
    try:
        cum_vlm = Decimal(str(raw_vlm if raw_vlm is not None and str(raw_vlm) != "" else "0"))
    except InvalidOperation as exc:
        raise ValueError(f"Malformed userRateLimit cumVlm: {raw_vlm!r}") from exc
    if not cum_vlm.is_finite():
        raise ValueError(f"Non-finite userRateLimit cumVlm: {raw_vlm!r}")
    return UserRateLimit(
        cum_vlm_usd=cum_vlm,
        requests_used=int(raw_used),
        requests_cap=int(raw_cap),
        requests_surplus=int(raw_surplus or 0),
    )


def parse_cancel_status(raw_st: Any) -> str:
    if raw_st == "success":
        return "success"
    if isinstance(raw_st, dict) and "error" in raw_st:
        return f"error:{raw_st['error']}"
    return f"unknown:{raw_st!r}"


def parse_leg_status(raw_st: Any) -> LegFillResult:
    if isinstance(raw_st, dict):
        if "filled" in raw_st and isinstance(raw_st["filled"], dict):
            f = raw_st["filled"]
            return LegFillResult(
                filled_sz=Decimal(str(f["totalSz"])),
                avg_px=Decimal(str(f["avgPx"])),
                oid=int(f["oid"]) if f.get("oid") is not None else None,
                status="filled",
            )
        if "resting" in raw_st and isinstance(raw_st["resting"], dict):
            r = raw_st["resting"]
            return LegFillResult(
                filled_sz=Decimal("0"),
                avg_px=Decimal("0"),
                oid=int(r["oid"]) if r.get("oid") is not None else None,
                status="resting",
            )
        if "error" in raw_st:
            return LegFillResult(
                filled_sz=Decimal("0"),
                avg_px=Decimal("0"),
                oid=None,
                status="error",
                error=str(raw_st["error"]),
            )
    return LegFillResult(
        filled_sz=Decimal("0"),
        avg_px=Decimal("0"),
        oid=None,
        status="error",
        error=f"unrecognized_status:{raw_st!r}",
    )


def extract_ws_post_payload(msg: dict[str, Any]) -> tuple[str, Any]:
    data = msg.get("data", {})
    resp = data.get("response", {})
    if resp.get("type") == "error":
        return "ws_error", resp.get("payload")
    payload = resp.get("payload", {})
    if isinstance(payload, dict):
        return str(payload.get("status", "unknown")), payload.get("response")
    return "unknown", payload


class KeepAliveInfoClient:
    """Thread-safe auto-reconnecting persistent HTTPS client for Hyperliquid /info queries."""

    def __init__(self, host: str = HL_HOST, timeout: float = 12.0) -> None:
        self._host = host
        self._timeout = timeout
        self._ctx = ssl.create_default_context()
        self._lock = threading.Lock()
        self._conn = http.client.HTTPSConnection(self._host, 443, timeout=self._timeout, context=self._ctx)
        self._headers = {"Content-Type": "application/json"}

    def _reconnect(self) -> None:
        with suppress(Exception):
            self._conn.close()
        self._conn = http.client.HTTPSConnection(self._host, 443, timeout=self._timeout, context=self._ctx)

    def post_info(self, payload: dict[str, Any]) -> Any:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        with self._lock:
            for attempt in range(2):
                try:
                    self._conn.request("POST", "/info", body=body, headers=self._headers)
                    resp = self._conn.getresponse()
                    raw = resp.read()
                    if resp.status >= 400:
                        raise RuntimeError(f"HTTP {resp.status} on /info {payload.get('type')}: {raw[:200]!r}")
                    return json.loads(raw.decode("utf-8"))
                except (http.client.HTTPException, OSError):
                    if attempt == 0:
                        self._reconnect()
                        continue
                    raise

    def perp_dexs(self) -> list[Any]:
        return self.post_info({"type": "perpDexs"})

    def meta(self, dex: str | None = None) -> dict[str, Any]:
        p: dict[str, Any] = {"type": "meta"}
        if dex:
            p["dex"] = dex
        return self.post_info(p)

    def meta_and_asset_ctxs(self, dex: str | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        p: dict[str, Any] = {"type": "metaAndAssetCtxs"}
        if dex:
            p["dex"] = dex
        res = self.post_info(p)
        return res[0], res[1]

    def l2_book(self, coin: str) -> dict[str, Any]:
        return self.post_info({"type": "l2Book", "coin": coin})

    def user_abstraction(self, user: str) -> str:
        res = self.post_info({"type": "userAbstraction", "user": user})
        return str(res)

    def spot_clearinghouse_state(self, user: str) -> dict[str, Any]:
        return self.post_info({"type": "spotClearinghouseState", "user": user})

    def clearinghouse_state(self, user: str, dex: str | None = None) -> dict[str, Any]:
        p: dict[str, Any] = {"type": "clearinghouseState", "user": user}
        if dex:
            p["dex"] = dex
        return self.post_info(p)

    def open_orders(self, user: str, dex: str | None = None) -> list[dict[str, Any]]:
        p: dict[str, Any] = {"type": "openOrders", "user": user}
        if dex:
            p["dex"] = dex
        return self.post_info(p)

    def active_asset_data(self, user: str, coin: str) -> dict[str, Any]:
        return self.post_info({"type": "activeAssetData", "user": user, "coin": coin})

    def order_status(self, user: str, oid: int | str) -> dict[str, Any]:
        return self.post_info({"type": "orderStatus", "user": user, "oid": oid})

    def user_fills_by_time(
        self,
        user: str,
        start_time: int,
        *,
        aggregate_by_time: bool = False,
    ) -> list[dict[str, Any]]:
        return self.post_info(
            {
                "type": "userFillsByTime",
                "user": user,
                "startTime": int(start_time),
                "aggregateByTime": bool(aggregate_by_time),
            }
        )

    def user_rate_limit(self, user: str) -> UserRateLimit:
        return parse_user_rate_limit(self.post_info({"type": "userRateLimit", "user": user}))

    def close(self) -> None:
        with self._lock:
            with suppress(Exception):
                self._conn.close()


class WsExecClient:
    """Dedicated wss://api.hyperliquid.xyz/ws execution socket with JSON ping heartbeat."""

    def __init__(
        self,
        private_key: str,
        *,
        ws_url: str = HL_WS_URL,
        heartbeat_secs: float = 20.0,
        ack_timeout_secs: float = 15.0,
    ) -> None:
        self._acct = Account.from_key(private_key)
        self._ws_url = ws_url
        self._heartbeat_secs = heartbeat_secs
        self._ack_timeout_secs = ack_timeout_secs
        self._ws: Any | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._connect_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._pending: dict[int, asyncio.Future[tuple[dict[str, Any], float]]] = {}
        self._req_id = 0
        self._last_nonce = int(time.time() * 1000)
        self.pong_count = 0
        self.last_pong_mono = 0.0
        self.reconnect_count = 0

    @property
    def signer_address(self) -> str:
        return self._acct.address

    async def connect(self) -> None:
        async with self._connect_lock:
            if self._ws is not None and not getattr(self._ws, "closed", False):
                return
            await self._teardown_locked()
            ws = await ws_connect(self._ws_url, ping_interval=20, ping_timeout=20, max_size=None)
            self._ws = ws
            self._reader_task = asyncio.create_task(self._reader_loop(ws))
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))
            # Verify channel immediately via JSON ping
            await ws.send(json.dumps({"method": "ping"}))

    async def _teardown_locked(self) -> None:
        for t in (self._heartbeat_task, self._reader_task):
            if t is not None and not t.done():
                t.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await t
        self._heartbeat_task = None
        self._reader_task = None
        if self._ws is not None:
            with suppress(Exception):
                await self._ws.close()
            self._ws = None
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(ConnectionError("ws_exec closed"))
        self._pending.clear()

    async def close(self) -> None:
        async with self._connect_lock:
            await self._teardown_locked()

    async def _reader_loop(self, ws: Any) -> None:
        try:
            while True:
                raw = await ws.recv()
                t_recv = time.perf_counter()
                msg = json.loads(raw)
                ch = msg.get("channel")
                if ch == "pong":
                    self.pong_count += 1
                    self.last_pong_mono = t_recv
                elif ch == "post":
                    mid = msg.get("data", {}).get("id")
                    fut = self._pending.pop(mid, None)
                    if fut is not None and not fut.done():
                        fut.set_result((msg, t_recv))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(exc)
            self._pending.clear()
            if self._ws is ws:
                self._ws = None

    async def _heartbeat_loop(self, ws: Any) -> None:
        try:
            while True:
                await asyncio.sleep(self._heartbeat_secs)
                if self._ws is not ws:
                    return
                await ws.send(json.dumps({"method": "ping"}))
        except asyncio.CancelledError:
            raise
        except Exception:
            if self._ws is ws:
                self._ws = None

    def _next_nonce(self) -> int:
        now_ms = int(time.time() * 1000)
        self._last_nonce = max(now_ms, self._last_nonce + 1)
        return self._last_nonce

    def _next_req_id(self) -> int:
        self._req_id += 1
        return self._req_id

    async def _post_action(self, action: dict[str, Any]) -> tuple[dict[str, Any], float]:
        # Only reconnect BEFORE sending an order; never auto-retry a sent order with unknown fill state.
        async with self._send_lock:
            if self._ws is None or getattr(self._ws, "closed", False):
                self.reconnect_count += 1
                await self.connect()
            ws = self._ws
            assert ws is not None
            nonce = self._next_nonce()
            rid = self._next_req_id()
            sig = sign_l1_action(self._acct, action, nonce)
            frame = json.dumps(
                {
                    "method": "post",
                    "id": rid,
                    "request": {
                        "type": "action",
                        "payload": {
                            "action": action,
                            "nonce": nonce,
                            "signature": sig,
                        },
                    },
                },
                separators=(",", ":"),
            )
            fut: asyncio.Future[tuple[dict[str, Any], float]] = asyncio.get_running_loop().create_future()
            self._pending[rid] = fut
            t0 = time.perf_counter()
            try:
                await ws.send(frame)
            except Exception:
                self._pending.pop(rid, None)
                self._ws = None
                raise

        try:
            msg, t_arr = await asyncio.wait_for(fut, timeout=self._ack_timeout_secs)
            return msg, (t_arr - t0) * 1000.0
        finally:
            self._pending.pop(rid, None)

    async def send_bulk_orders(self, wires: list[dict[str, Any]]) -> BulkOrderOutcome:
        action = build_order_action(wires)
        msg, ack_ms = await self._post_action(action)
        top_status, resp_obj = extract_ws_post_payload(msg)
        if top_status != "ok":
            err_msg = str(resp_obj)
            err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", err_msg)
            return BulkOrderOutcome(
                ok=False,
                top_status=top_status,
                ack_ms=round(ack_ms, 2),
                legs=tuple(err_leg for _ in wires),
                raw_statuses=tuple([resp_obj]),
                error=err_msg,
            )
        statuses = (resp_obj or {}).get("data", {}).get("statuses", []) if isinstance(resp_obj, dict) else []
        legs = tuple(parse_leg_status(st) for st in statuses)
        return BulkOrderOutcome(
            ok=True,
            top_status=top_status,
            ack_ms=round(ack_ms, 2),
            legs=legs,
            raw_statuses=tuple(statuses),
            error=None,
        )

    async def cancel_orders(self, cancels: list[tuple[int, int]]) -> CancelOutcome:
        if not cancels:
            return CancelOutcome(True, "ok", 0.0, (), (), None)
        action = build_cancel_action(cancels)
        msg, ack_ms = await self._post_action(action)
        top_status, resp_obj = extract_ws_post_payload(msg)
        if top_status != "ok":
            err_msg = str(resp_obj)
            return CancelOutcome(
                ok=False,
                top_status=top_status,
                ack_ms=round(ack_ms, 2),
                statuses=tuple(f"error:{err_msg}" for _ in cancels),
                raw_statuses=(resp_obj,),
                error=err_msg,
            )
        raw_statuses = (resp_obj or {}).get("data", {}).get("statuses", []) if isinstance(resp_obj, dict) else []
        statuses = tuple(parse_cancel_status(st) for st in raw_statuses)
        return CancelOutcome(
            ok=True,
            top_status=top_status,
            ack_ms=round(ack_ms, 2),
            statuses=statuses,
            raw_statuses=tuple(raw_statuses),
            error=None,
        )

    async def cancel_by_cloid(self, cancels: list[tuple[int, str]]) -> CancelOutcome:
        if not cancels:
            return CancelOutcome(True, "ok", 0.0, (), (), None)
        action = build_cancel_by_cloid_action(cancels)
        msg, ack_ms = await self._post_action(action)
        top_status, resp_obj = extract_ws_post_payload(msg)
        if top_status != "ok":
            err_msg = str(resp_obj)
            return CancelOutcome(
                ok=False,
                top_status=top_status,
                ack_ms=round(ack_ms, 2),
                statuses=tuple(f"error:{err_msg}" for _ in cancels),
                raw_statuses=(resp_obj,),
                error=err_msg,
            )
        raw_statuses = (resp_obj or {}).get("data", {}).get("statuses", []) if isinstance(resp_obj, dict) else []
        statuses = tuple(parse_cancel_status(st) for st in raw_statuses)
        return CancelOutcome(
            ok=True,
            top_status=top_status,
            ack_ms=round(ack_ms, 2),
            statuses=statuses,
            raw_statuses=tuple(raw_statuses),
            error=None,
        )

    async def update_leverage(self, asset: int, *, is_cross: bool, leverage: int) -> tuple[bool, str]:
        action = build_update_leverage_action(asset, is_cross=is_cross, leverage=leverage)
        msg, _ = await self._post_action(action)
        top_status, resp_obj = extract_ws_post_payload(msg)
        if top_status == "ok":
            return True, "ok"
        return False, f"{top_status}: {resp_obj}"
