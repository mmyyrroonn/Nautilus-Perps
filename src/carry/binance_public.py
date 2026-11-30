"""Zero-key Binance USDT-M Futures contract parser and dynamic L1 bookTicker WebSocket feed."""
from __future__ import annotations

import asyncio
from decimal import Decimal
import json
import math
import queue
import threading
import time
from typing import Any

import websockets

from .signal import InstrumentSpec

BINANCE_REST_BASE = "https://fapi.binance.com"
BINANCE_TESTNET_REST_BASE = "https://testnet.binancefuture.com"
BINANCE_WS_PUBLIC_MAINNET = "wss://fstream.binance.com/ws"
BINANCE_WS_PUBLIC_TESTNET = "wss://stream.binancefuture.com/ws"


def _is_valid_binance_symbol(sym: str) -> bool:
    return bool(sym) and not any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in "./:" for ch in sym
    )


def binance_instrument_id(raw_symbol: str) -> str:
    """Convert raw Binance USDT-M symbol (e.g. 'BTCUSDT') to Carry instrument_id."""
    sym = str(raw_symbol or "").strip().upper()
    if not _is_valid_binance_symbol(sym):
        raise ValueError(f"invalid Binance symbol: {raw_symbol!r}")
    return f"{sym}-PERP.BINANCE"


def binance_raw_symbol(instrument_id: str) -> str:
    """Extract raw Binance symbol from '<SYMBOL>-PERP.BINANCE' instrument_id."""
    iid = str(instrument_id or "").strip().upper()
    suffix = "-PERP.BINANCE"
    if not iid.endswith(suffix):
        raise ValueError(f"invalid Binance instrument_id: {instrument_id!r}")
    raw = iid[: -len(suffix)]
    if not _is_valid_binance_symbol(raw):
        raise ValueError(f"invalid Binance instrument_id: {instrument_id!r}")
    return raw


def _pos_quote_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        num = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0.0:
        return None
    return num


def _parse_filter_decimal(
    raw: Any,
    *,
    positive: bool = False,
    nonnegative: bool = False,
    default: Decimal | None = None,
) -> Decimal | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    if isinstance(raw, bool):
        return None
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except Exception:
        return None
    if not dec.is_finite():
        return None
    if positive and dec <= 0:
        return None
    if nonnegative and dec < 0:
        return None
    return dec


def _sanitize_code(code: Any) -> str:
    raw = str(code or "").strip()
    cleaned = "".join(ch for ch in raw if ch.isalnum() or ch in ("_", "-"))
    return cleaned[:32] or "unknown"


def _drain_queue_items(q: queue.Queue[Any], max_items: int) -> list[Any]:
    out: list[Any] = []
    limit = max(1, int(max_items))
    for _ in range(limit):
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            break
    return out


def parse_binance_exchange_info(payload: Any) -> dict[str, tuple[InstrumentSpec, dict[str, Any]]]:
    """Parse Binance /fapi/v1/exchangeInfo into InstrumentSpec + metadata keyed by raw_symbol."""
    if not isinstance(payload, dict):
        return {}
    rows = payload.get("symbols")
    if not isinstance(rows, list):
        return {}

    out: dict[str, tuple[InstrumentSpec, dict[str, Any]]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("contractType") or "").strip().upper() != "PERPETUAL":
            continue
        if str(row.get("status") or "").strip().upper() != "TRADING":
            continue
        if str(row.get("quoteAsset") or "").strip().upper() != "USDT":
            continue
        margin_asset = str(row.get("marginAsset") or "").strip().upper()
        if margin_asset and margin_asset != "USDT":
            continue
        raw_sym = str(row.get("symbol") or "").strip().upper()
        if not raw_sym.endswith("USDT") or len(raw_sym) <= 4:
            continue
        filters = row.get("filters")
        if not isinstance(filters, list):
            continue
        fmap = {
            str(f.get("filterType") or "").strip().upper(): f
            for f in filters
            if isinstance(f, dict)
        }
        price_filter = fmap.get("PRICE_FILTER")
        lot_filter = fmap.get("LOT_SIZE")
        if not isinstance(price_filter, dict) or not isinstance(lot_filter, dict):
            continue

        price_inc = _parse_filter_decimal(price_filter.get("tickSize"), positive=True)
        size_inc = _parse_filter_decimal(lot_filter.get("stepSize"), positive=True)
        min_qty = _parse_filter_decimal(
            lot_filter.get("minQty"),
            nonnegative=True,
            default=Decimal("0"),
        )
        mn_filter = fmap.get("MIN_NOTIONAL")
        if mn_filter is None:
            min_notional: Decimal | None = Decimal("0")
        elif not isinstance(mn_filter, dict):
            min_notional = None
        else:
            raw_mn = mn_filter.get("notional")
            if raw_mn in (None, ""):
                raw_mn = mn_filter.get("minNotional")
            min_notional = _parse_filter_decimal(
                raw_mn,
                nonnegative=True,
                default=Decimal("0"),
            )

        if price_inc is None or size_inc is None or min_qty is None or min_notional is None:
            continue

        try:
            iid = binance_instrument_id(raw_sym)
        except ValueError:
            continue

        base_asset = str(row.get("baseAsset") or raw_sym[:-4]).strip().upper()
        spec = InstrumentSpec(
            instrument_id=iid,
            venue="BINANCE",
            size_increment=size_inc,
            contract_multiplier=Decimal("1"),
            min_quantity=min_qty,
            min_notional_usd=min_notional,
            price_increment=price_inc,
            close_only=False,
        )
        meta = {
            "symbol": raw_sym[:-4],
            "raw_symbol": raw_sym,
            "instrument_id": iid,
            "base_asset": base_asset,
        }
        out[raw_sym] = (spec, meta)
    return out


class BinancePublicQuoteFeed:
    """Zero-key Binance USDT-M public bookTicker WebSocket feed running in a daemon thread."""

    def __init__(
        self,
        *,
        environment: str = "mainnet",
        ws_url: str | None = None,
        ping_interval_secs: float = 30.0,
        recv_timeout_secs: float = 10.0,
        reconnect_backoffs: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0),
        sub_retry_backoffs: tuple[float, ...] = (5.0, 15.0, 30.0),
        quote_queue_maxsize: int = 100_000,
        log_queue_maxsize: int = 10_000,
    ) -> None:
        if environment not in ("mainnet", "testnet"):
            raise ValueError(f"unsupported environment: {environment!r}")
        self.environment = environment
        self.ws_url = ws_url or (BINANCE_WS_PUBLIC_MAINNET if environment == "mainnet" else BINANCE_WS_PUBLIC_TESTNET)
        self.ping_interval_secs = max(0.05, float(ping_interval_secs))
        self.recv_timeout_secs = max(0.05, float(recv_timeout_secs))
        self.reconnect_backoffs = reconnect_backoffs or (1.0, 2.0, 5.0, 10.0, 30.0)
        self.sub_retry_backoffs = sub_retry_backoffs or (5.0, 15.0, 30.0)

        self._lock = threading.Lock()
        self._desired_subs: dict[str, str] = {}
        self._quote_queue: queue.Queue[tuple[str, float, float, int]] = queue.Queue(maxsize=quote_queue_maxsize)
        self._log_queue: queue.Queue[tuple[str, str]] = queue.Queue(maxsize=log_queue_maxsize)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_evt: asyncio.Event | None = None
        self._stop_evt: asyncio.Event | None = None
        self._stop_flag = False
        self._started_ready = threading.Event()
        self._thread: threading.Thread | None = None
        self.dropped_quotes = 0

    def _enqueue_log(self, level: str, msg: str) -> None:
        try:
            self._log_queue.put_nowait((level, msg))
        except queue.Full:
            pass

    def _enqueue_quote(self, item: tuple[str, float, float, int]) -> None:
        try:
            self._quote_queue.put_nowait(item)
        except queue.Full:
            self.dropped_quotes += 1

    def drain_quotes(self, max_items: int = 1000) -> list[tuple[str, float, float, int]]:
        return _drain_queue_items(self._quote_queue, max_items)

    def drain_logs(self, max_items: int = 200) -> list[tuple[str, str]]:
        return _drain_queue_items(self._log_queue, max_items)

    def alive(self) -> bool:
        t = self._thread
        return t is not None and t.is_alive()

    def _wake_async(self) -> None:
        if self._wake_evt is not None:
            self._wake_evt.set()

    def _stop_async(self) -> None:
        if self._stop_evt is not None:
            self._stop_evt.set()
        if self._wake_evt is not None:
            self._wake_evt.set()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_flag = False
            self._started_ready.clear()
            t = threading.Thread(target=self._run_thread, name="binance-public-ws", daemon=True)
            self._thread = t
            t.start()
        self._started_ready.wait(timeout=2.0)

    def stop(self, timeout: float = 5.0) -> None:
        with self._lock:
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
        with self._lock:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None

    def subscribe(self, instrument_id: str) -> None:
        raw_sym = binance_raw_symbol(instrument_id)
        iid = binance_instrument_id(raw_sym)
        with self._lock:
            if self._desired_subs.get(iid) == raw_sym:
                return
            self._desired_subs[iid] = raw_sym
            loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._wake_async)
            except RuntimeError:
                pass

    def unsubscribe(self, instrument_id: str) -> None:
        raw_sym = binance_raw_symbol(instrument_id)
        iid = binance_instrument_id(raw_sym)
        with self._lock:
            if iid not in self._desired_subs:
                return
            self._desired_subs.pop(iid, None)
            loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._wake_async)
            except RuntimeError:
                pass

    def _run_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._main_loop(loop))
        except Exception as exc:
            self._enqueue_log("ERROR", f"[binance.ws.pub] fatal loop error: {type(exc).__name__}")
        finally:
            with self._lock:
                self._loop = None
                self._wake_evt = None
                self._stop_evt = None
            try:
                loop.close()
            except Exception:
                pass

    def _handle_public_message(
        self,
        raw_msg: str | bytes,
        *,
        confirmed_subs: set[str] | None = None,
        pending_subs: dict[str, tuple[float, int]] | None = None,
        inflight_reqs: dict[int, tuple[str, tuple[str, ...]]] | None = None,
    ) -> None:
        text = raw_msg.decode("utf-8", errors="replace") if isinstance(raw_msg, bytes) else raw_msg
        try:
            msg = json.loads(text)
        except Exception:
            return
        if not isinstance(msg, dict):
            return

        req_id = msg.get("id")
        if req_id is not None and not isinstance(req_id, bool):
            req_entry: tuple[str, tuple[str, ...]] | None = None
            if inflight_reqs is not None:
                try:
                    req_entry = inflight_reqs.pop(int(req_id), None)
                except (TypeError, ValueError):
                    req_entry = None
            err = msg.get("error")
            if err is not None:
                raw_code = err.get("code") if isinstance(err, dict) else err
                code = _sanitize_code(raw_code)
                self._enqueue_log("WARNING", f"[binance.ws.pub] subscribe/ws error code={code}")
                if req_entry is not None and req_entry[0] == "SUBSCRIBE":
                    for sym in req_entry[1]:
                        if confirmed_subs is not None:
                            confirmed_subs.discard(sym)
                        if pending_subs is not None and sym not in pending_subs:
                            pending_subs[sym] = (time.monotonic() + self.sub_retry_backoffs[0], 1)
                return
            if "result" in msg and msg.get("result") is None:
                if req_entry is not None and req_entry[0] == "SUBSCRIBE":
                    for sym in req_entry[1]:
                        if confirmed_subs is not None:
                            confirmed_subs.add(sym)
                        if pending_subs is not None:
                            pending_subs.pop(sym, None)
                return

        if msg.get("error") is not None or ("code" in msg and "e" not in msg):
            err = msg.get("error")
            raw_code = err.get("code") if isinstance(err, dict) else msg.get("code", err)
            code = _sanitize_code(raw_code)
            self._enqueue_log("WARNING", f"[binance.ws.pub] subscribe/ws error code={code}")
            return

        if "stream" in msg and isinstance(msg.get("data"), dict):
            msg = msg["data"]

        if msg.get("e") != "bookTicker":
            return

        raw_sym = str(msg.get("s") or "").strip().upper()
        if not raw_sym:
            return
        try:
            iid = binance_instrument_id(raw_sym)
        except ValueError:
            return
        if confirmed_subs is not None:
            confirmed_subs.add(raw_sym)
        if pending_subs is not None:
            pending_subs.pop(raw_sym, None)

        raw_ts = msg.get("E")
        if raw_ts in (None, ""):
            raw_ts = msg.get("T")
        if raw_ts in (None, "") or isinstance(raw_ts, bool):
            return
        try:
            int_ts = int(str(raw_ts).strip())
        except (TypeError, ValueError):
            return
        if int_ts <= 0:
            return
        ts_ns = int_ts * 1_000_000

        bid = _pos_quote_float(msg.get("b"))
        ask = _pos_quote_float(msg.get("a"))
        bid_qty_ok = ("B" not in msg) or (_pos_quote_float(msg.get("B")) is not None)
        ask_qty_ok = ("A" not in msg) or (_pos_quote_float(msg.get("A")) is not None)
        if bid is None or ask is None or ask < bid or not bid_qty_ok or not ask_qty_ok:
            self._enqueue_quote((iid, 0.0, 0.0, ts_ns))
            return
        self._enqueue_quote((iid, bid, ask, ts_ns))

    async def _main_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        wake_evt = asyncio.Event()
        stop_evt = asyncio.Event()
        with self._lock:
            self._loop = loop
            self._wake_evt = wake_evt
            self._stop_evt = stop_evt
            if self._stop_flag:
                stop_evt.set()
        self._started_ready.set()

        attempt = 0
        while not stop_evt.is_set():
            try:
                conn = websockets.connect(
                    self.ws_url,
                    ping_interval=self.ping_interval_secs,
                    ping_timeout=self.recv_timeout_secs,
                    open_timeout=10.0,
                    close_timeout=3.0,
                    max_queue=256,
                )
                connect_task: asyncio.Task[Any] = asyncio.create_task(conn.__aenter__())
                stop_connect_task: asyncio.Task[Any] = asyncio.create_task(stop_evt.wait())
                ws: Any = None
                try:
                    done, _ = await asyncio.wait(
                        {connect_task, stop_connect_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if stop_connect_task in done or stop_evt.is_set():
                        if connect_task.done():
                            if not connect_task.cancelled() and connect_task.exception() is None:
                                ws = connect_task.result()
                        else:
                            connect_task.cancel()
                            try:
                                ws = await connect_task
                            except BaseException:
                                ws = None
                        if ws is not None:
                            try:
                                await conn.__aexit__(None, None, None)
                            except BaseException:
                                pass
                        break
                    ws = connect_task.result()
                finally:
                    if not stop_connect_task.done():
                        stop_connect_task.cancel()
                    try:
                        await stop_connect_task
                    except BaseException:
                        pass

                try:
                    attempt = 0
                    self._enqueue_log("INFO", f"[binance.ws.pub] connected ({self.environment})")
                    active_subs: dict[str, str] = {}
                    confirmed_subs: set[str] = set()
                    pending_subs: dict[str, tuple[float, int]] = {}
                    inflight_reqs: dict[int, tuple[str, tuple[str, ...]]] = {}
                    next_req_id = 1

                    async def _send_sub_op(op: str, symbols: list[str]) -> None:
                        nonlocal next_req_id
                        if not symbols:
                            return
                        for i in range(0, len(symbols), 50):
                            chunk = symbols[i : i + 50]
                            req_id = next_req_id
                            next_req_id += 1
                            if len(inflight_reqs) > 500:
                                inflight_reqs.clear()
                            inflight_reqs[req_id] = (op, tuple(chunk))
                            payload = {
                                "method": op,
                                "params": [f"{sym.lower()}@bookTicker" for sym in chunk],
                                "id": req_id,
                            }
                            await ws.send(json.dumps(payload, separators=(",", ":"), ensure_ascii=False))

                    wake_evt.clear()
                    with self._lock:
                        desired = dict(self._desired_subs)
                    if stop_evt.is_set():
                        break
                    if desired:
                        init_syms = sorted(desired.values())
                        await _send_sub_op("SUBSCRIBE", init_syms)
                        now_sub = time.monotonic()
                        for sym in init_syms:
                            confirmed_subs.discard(sym)
                            pending_subs[sym] = (now_sub + self.sub_retry_backoffs[0], 1)
                        active_subs = dict(desired)

                    recv_task: asyncio.Task[Any] | None = None
                    wake_task: asyncio.Task[Any] | None = None
                    stop_task: asyncio.Task[Any] = asyncio.create_task(stop_evt.wait())
                    try:
                        while not stop_evt.is_set():
                            now = time.monotonic()
                            active_syms = set(active_subs.values())
                            for sym in list(pending_subs):
                                if sym not in active_syms or sym in confirmed_subs:
                                    pending_subs.pop(sym, None)
                            due_subs = sorted(sym for sym, (dl, _att) in pending_subs.items() if now >= dl)
                            if due_subs:
                                await _send_sub_op("SUBSCRIBE", due_subs)
                                for sym in due_subs:
                                    _dl, prev_att = pending_subs[sym]
                                    backoff = self.sub_retry_backoffs[min(prev_att, len(self.sub_retry_backoffs) - 1)]
                                    pending_subs[sym] = (now + backoff, prev_att + 1)
                                self._enqueue_log(
                                    "WARNING",
                                    f"[binance.ws.pub] retried unconfirmed bookTicker subscriptions count={len(due_subs)}",
                                )

                            wait_timeout: float | None = None
                            if pending_subs:
                                next_sub_due = min(dl for dl, _ in pending_subs.values())
                                wait_timeout = max(0.01, next_sub_due - time.monotonic())

                            if recv_task is None:
                                recv_task = asyncio.create_task(ws.recv())
                            if wake_task is None:
                                wake_task = asyncio.create_task(wake_evt.wait())

                            done, _ = await asyncio.wait(
                                {recv_task, wake_task, stop_task},
                                timeout=wait_timeout,
                                return_when=asyncio.FIRST_COMPLETED,
                            )

                            if stop_task in done or stop_evt.is_set():
                                break

                            if recv_task in done:
                                raw_msg = recv_task.result()
                                recv_task = None
                                self._handle_public_message(
                                    raw_msg,
                                    confirmed_subs=confirmed_subs,
                                    pending_subs=pending_subs,
                                    inflight_reqs=inflight_reqs,
                                )

                            if wake_task in done:
                                wake_evt.clear()
                                wake_task = None
                                with self._lock:
                                    desired = dict(self._desired_subs)
                                to_add = [desired[iid] for iid in sorted(set(desired) - set(active_subs))]
                                to_del = [active_subs[iid] for iid in sorted(set(active_subs) - set(desired))]
                                if to_add:
                                    await _send_sub_op("SUBSCRIBE", to_add)
                                    now_sub = time.monotonic()
                                    for sym in to_add:
                                        confirmed_subs.discard(sym)
                                        pending_subs[sym] = (now_sub + self.sub_retry_backoffs[0], 1)
                                if to_del:
                                    await _send_sub_op("UNSUBSCRIBE", to_del)
                                    for sym in to_del:
                                        confirmed_subs.discard(sym)
                                        pending_subs.pop(sym, None)
                                active_subs = desired
                    finally:
                        for task in (recv_task, wake_task, stop_task):
                            if task is not None and not task.done():
                                task.cancel()
                                try:
                                    await task
                                except BaseException:
                                    pass
                finally:
                    try:
                        await conn.__aexit__(None, None, None)
                    except BaseException:
                        pass
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if stop_evt.is_set():
                    break
                delay = self.reconnect_backoffs[min(attempt, len(self.reconnect_backoffs) - 1)]
                attempt += 1
                self._enqueue_log(
                    "WARNING",
                    f"[binance.ws.pub] disconnected ({type(exc).__name__}); reconnecting in {delay:.1f}s",
                )
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
