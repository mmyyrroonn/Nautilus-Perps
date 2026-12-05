"""Gate.io USDT-M perpetual contract parser and lightweight public L1 book_ticker WS feed."""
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

GATE_REST_BASE = "https://api.gateio.ws/api/v4/futures/usdt"
GATE_TESTNET_REST_BASE = "https://api-testnet.gateapi.io/api/v4/futures/usdt"
GATE_WS_PUBLIC_MAINNET = "wss://fx-ws.gateio.ws/v4/ws/usdt"
GATE_WS_PUBLIC_TESTNET = "wss://ws-testnet.gate.com/v4/ws/futures/usdt"
GATE_DECIMAL_HEADER = {"X-Gate-Size-Decimal": "1"}

_GATE_RWA_CONTRACT_TYPES = frozenset({"stocks", "indices", "commodities", "forex", "metals"})


def _has_invalid_gate_symbol_char(sym: str) -> bool:
    return any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in "./:" for ch in sym)


def gate_instrument_id(raw_symbol: str) -> str:
    """Convert raw Gate.io USDT-M contract symbol (e.g. 'BTC_USDT') to Carry instrument_id."""
    sym = str(raw_symbol or "").strip().upper()
    if not sym or _has_invalid_gate_symbol_char(sym):
        raise ValueError(f"invalid Gate symbol: {raw_symbol!r}")
    return f"{sym}-PERP.GATE"


def gate_raw_symbol(instrument_id: str) -> str:
    """Extract raw Gate.io contract symbol from '<SYMBOL>-PERP.GATE' instrument_id."""
    iid = str(instrument_id or "").strip().upper()
    suffix = "-PERP.GATE"
    if not iid.endswith(suffix):
        raise ValueError(f"invalid Gate instrument_id: {instrument_id!r}")
    raw = iid[: -len(suffix)]
    if not raw or _has_invalid_gate_symbol_char(raw):
        raise ValueError(f"invalid Gate instrument_id: {instrument_id!r}")
    return raw


def _parse_finite_decimal(raw: Any) -> Decimal | None:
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


def _parse_optional_float(raw: Any, *, nonneg: bool = False) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    if nonneg and val < 0.0:
        return None
    return 0.0 if val == 0.0 else val


def _sanitize_ws_msg(val: Any, *, limit: int = 80) -> str:
    cleaned = "".join(ch for ch in str(val or "") if 32 <= ord(ch) < 127)
    return cleaned[:limit] or "unknown"


def parse_gate_contracts(payload: Any) -> dict[str, tuple[InstrumentSpec, dict[str, Any]]]:
    """Parse Gate.io /futures/usdt/contracts list into InstrumentSpec + metadata keyed by raw_symbol."""
    if not isinstance(payload, list):
        return {}
    out: dict[str, tuple[InstrumentSpec, dict[str, Any]]] = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        if str(row.get("type") or "direct").strip().lower() != "direct":
            continue
        if bool(row.get("is_pre_market")):
            continue
        status = str(row.get("status") or "trading").strip().lower()
        if status not in ("trading", "delisting"):
            continue
        in_delisting = bool(row.get("in_delisting"))
        close_only = in_delisting or (status == "delisting")

        raw_sym = str(row.get("name") or "").strip().upper()
        if not raw_sym.endswith("_USDT") or len(raw_sym) <= 5:
            continue
        try:
            iid = gate_instrument_id(raw_sym)
        except ValueError:
            continue

        quanto_mult = _parse_finite_decimal(row.get("quanto_multiplier"))
        price_inc = _parse_finite_decimal(row.get("order_price_round"))
        if quanto_mult is None or quanto_mult <= 0 or price_inc is None or price_inc <= 0:
            continue

        min_raw = row.get("order_size_min")
        parsed_min: Decimal | None = None
        if min_raw not in (None, ""):
            parsed_min = _parse_finite_decimal(min_raw)
            if parsed_min is None or parsed_min < 0:
                continue

        enable_decimal = bool(row.get("enable_decimal"))
        if enable_decimal:
            if parsed_min is None or parsed_min <= 0:
                size_inc = Decimal("0.1")
                min_qty = Decimal("0.1")
            else:
                exp = parsed_min.normalize().as_tuple().exponent
                size_inc = Decimal("10") ** exp if isinstance(exp, int) and exp < 0 else Decimal("0.1")
                min_qty = parsed_min
        else:
            size_inc = Decimal("1")
            min_qty = parsed_min if (parsed_min is not None and parsed_min >= Decimal("1")) else Decimal("1")

        iv_raw = row.get("funding_interval")
        iv_h = 8
        if iv_raw not in (None, "") and not isinstance(iv_raw, bool):
            try:
                iv_secs = int(float(iv_raw))
                if iv_secs > 0:
                    iv_h = max(1, round(iv_secs / 3600))
            except (TypeError, ValueError, OverflowError):
                iv_h = 8

        nxt_raw = row.get("funding_next_apply")
        nxt_ts: int | None = None
        if nxt_raw not in (None, "") and not isinstance(nxt_raw, bool):
            try:
                nxt_val = float(nxt_raw)
                if math.isfinite(nxt_val) and nxt_val > 0:
                    nxt_ts = int(nxt_val)
            except (TypeError, ValueError):
                nxt_ts = None

        fr_val = _parse_optional_float(row.get("funding_rate"), nonneg=False)
        fr_ind_val = _parse_optional_float(row.get("funding_rate_indicative"), nonneg=False)
        mark_px_raw = _parse_optional_float(row.get("mark_price"), nonneg=False)
        index_px_raw = _parse_optional_float(row.get("index_price"), nonneg=False)
        mark_px_val = mark_px_raw if (mark_px_raw is not None and mark_px_raw > 0.0) else None
        index_px_val = index_px_raw if (index_px_raw is not None and index_px_raw > 0.0) else None
        pos_size = _parse_optional_float(row.get("position_size"), nonneg=True)
        is_rwa = str(row.get("contract_type") or "").strip().lower() in _GATE_RWA_CONTRACT_TYPES

        spec = InstrumentSpec(
            instrument_id=iid,
            venue="GATE",
            size_increment=size_inc,
            contract_multiplier=quanto_mult,
            min_quantity=min_qty,
            min_notional_usd=Decimal("0"),
            price_increment=price_inc,
            close_only=close_only,
        )
        meta = {
            "symbol": raw_sym[:-5],
            "raw_symbol": raw_sym,
            "instrument_id": iid,
            "is_rwa": is_rwa,
            "asset_class": "RWA" if is_rwa else "CRYPTO",
            "fund_interval_h": iv_h,
            "funding_next_apply": nxt_ts,
            "funding_rate": fr_val,
            "funding_rate_indicative": fr_ind_val,
            "mark_price": mark_px_val,
            "index_price": index_px_val,
            "quanto_multiplier": float(quanto_mult),
            "position_size": pos_size,
            "close_only": close_only,
        }
        out[raw_sym] = (spec, meta)
    return out


def _drain_queue_items(q: queue.Queue[Any], max_items: int) -> list[Any]:
    out: list[Any] = []
    limit = max(1, int(max_items))
    for _ in range(limit):
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            break
    return out


class GatePublicQuoteFeed:
    """Zero-key Gate.io USDT-M public futures.book_ticker WebSocket feed in a daemon thread."""

    def __init__(
        self,
        *,
        environment: str = "mainnet",
        ws_url: str | None = None,
        ping_interval_secs: float = 20.0,
        recv_timeout_secs: float = 10.0,
        reconnect_backoffs: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0),
        sub_retry_backoffs: tuple[float, ...] = (5.0, 15.0, 30.0),
        quote_queue_maxsize: int = 100_000,
        log_queue_maxsize: int = 10_000,
    ) -> None:
        if environment not in ("mainnet", "testnet"):
            raise ValueError(f"unsupported environment: {environment!r}")
        self.environment = environment
        self.ws_url = ws_url or (GATE_WS_PUBLIC_MAINNET if environment == "mainnet" else GATE_WS_PUBLIC_TESTNET)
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
            t = threading.Thread(target=self._run_thread, name="gate-public-ws", daemon=True)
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
        raw_sym = gate_raw_symbol(instrument_id)
        iid = gate_instrument_id(raw_sym)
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
        raw_sym = gate_raw_symbol(instrument_id)
        iid = gate_instrument_id(raw_sym)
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
            self._enqueue_log("ERROR", f"[gate.ws.pub] fatal loop error: {type(exc).__name__}")
        finally:
            with self._lock:
                self._loop = None
                self._wake_evt = None
                self._stop_evt = None
            try:
                loop.close()
            except Exception:
                pass

    async def _send_sub_op(self, ws: Any, event: str, symbols: list[str]) -> None:
        if not symbols:
            return
        now_s = int(time.time())
        for i in range(0, len(symbols), 50):
            chunk = symbols[i : i + 50]
            payload = {
                "time": now_s,
                "channel": "futures.book_ticker",
                "event": event,
                "payload": chunk,
            }
            await ws.send(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    def _handle_public_message(
        self,
        raw_msg: str | bytes,
        *,
        confirmed_subs: set[str] | None = None,
        pending_subs: dict[str, tuple[float, int]] | None = None,
    ) -> bool:
        text = raw_msg.decode("utf-8", errors="replace") if isinstance(raw_msg, bytes) else raw_msg
        try:
            msg = json.loads(text)
        except Exception:
            return False
        if not isinstance(msg, dict):
            return False

        channel = msg.get("channel")
        if channel == "futures.pong":
            return True
        if channel != "futures.book_ticker":
            return False

        event = msg.get("event")
        if event == "subscribe":
            payload_raw = msg.get("payload")
            payload_syms = (
                [str(s).strip().upper() for s in payload_raw if str(s).strip()]
                if isinstance(payload_raw, list)
                else []
            )
            err = msg.get("error")
            res_obj = msg.get("result")
            status = str(res_obj.get("status") or "").strip().lower() if isinstance(res_obj, dict) else ""
            if err or status == "fail":
                err_code = _sanitize_ws_msg(err.get("code") if isinstance(err, dict) else status, limit=24)
                err_msg = _sanitize_ws_msg(err.get("message") if isinstance(err, dict) else "", limit=80)
                self._enqueue_log("WARNING", f"[gate.ws.pub] subscribe error code={err_code} msg={err_msg}")
                for sym in payload_syms:
                    if confirmed_subs is not None:
                        confirmed_subs.discard(sym)
                    if pending_subs is not None and sym not in pending_subs:
                        pending_subs[sym] = (time.monotonic() + self.sub_retry_backoffs[0], 1)
                return False
            if status == "success" or payload_syms:
                for sym in payload_syms:
                    if confirmed_subs is not None:
                        confirmed_subs.add(sym)
                    if pending_subs is not None:
                        pending_subs.pop(sym, None)
            return False

        if event != "update":
            return False

        result = msg.get("result")
        if isinstance(result, list):
            rows = result
        elif isinstance(result, dict):
            rows = [result]
        else:
            return False

        msg_time_ms = msg.get("time_ms")
        msg_time_s = msg.get("time")
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw_sym = str(row.get("s") or "").strip().upper()
            if not raw_sym:
                continue
            try:
                iid = gate_instrument_id(raw_sym)
            except ValueError:
                continue
            if confirmed_subs is not None:
                confirmed_subs.add(raw_sym)
            if pending_subs is not None:
                pending_subs.pop(raw_sym, None)

            ts_ms_val: int | None = None
            for cand_ts, scale in ((row.get("t"), 1), (msg_time_ms, 1), (msg_time_s, 1000)):
                if cand_ts in (None, "") or isinstance(cand_ts, bool):
                    continue
                try:
                    num = float(cand_ts) * scale
                    if math.isfinite(num) and num > 0:
                        ts_ms_val = int(num)
                        break
                except (TypeError, ValueError, OverflowError):
                    continue
            if ts_ms_val is None or ts_ms_val <= 0:
                continue

            bid = _parse_optional_float(row.get("b"), nonneg=False)
            ask = _parse_optional_float(row.get("a"), nonneg=False)
            bid_side_empty = False
            if "B" in row:
                bid_sz = _parse_optional_float(row.get("B"), nonneg=False)
                bid_side_empty = bid_sz is None or bid_sz <= 0.0
            ask_side_empty = False
            if "A" in row:
                ask_sz = _parse_optional_float(row.get("A"), nonneg=False)
                ask_side_empty = ask_sz is None or ask_sz <= 0.0

            if (
                bid is None
                or ask is None
                or bid <= 0.0
                or ask <= 0.0
                or ask < bid
                or bid_side_empty
                or ask_side_empty
            ):
                self._enqueue_quote((iid, 0.0, 0.0, ts_ms_val * 1_000_000))
                continue
            self._enqueue_quote((iid, bid, ask, ts_ms_val * 1_000_000))
        return False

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
            conn: Any = None
            ws: Any = None
            try:
                conn = websockets.connect(
                    self.ws_url,
                    additional_headers=GATE_DECIMAL_HEADER,
                    ping_interval=None,
                    ping_timeout=None,
                    open_timeout=10.0,
                    close_timeout=3.0,
                )
                connect_task = asyncio.create_task(conn.__aenter__())
                connect_stop_task = asyncio.create_task(stop_evt.wait())
                try:
                    done, _ = await asyncio.wait(
                        {connect_task, connect_stop_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if connect_stop_task in done or stop_evt.is_set():
                        if not connect_task.done():
                            connect_task.cancel()
                            try:
                                ws = await connect_task
                            except BaseException:
                                ws = None
                        else:
                            try:
                                ws = connect_task.result()
                            except BaseException:
                                ws = None
                        break
                    ws = connect_task.result()
                finally:
                    if not connect_stop_task.done():
                        connect_stop_task.cancel()
                        try:
                            await connect_stop_task
                        except BaseException:
                            pass

                if stop_evt.is_set():
                    break
                attempt = 0
                self._enqueue_log("INFO", f"[gate.ws.pub] connected ({self.environment})")
                active_subs: dict[str, str] = {}
                confirmed_subs: set[str] = set()
                pending_subs: dict[str, tuple[float, int]] = {}
                with self._lock:
                    desired = dict(self._desired_subs)
                if desired:
                    if stop_evt.is_set():
                        break
                    init_syms = sorted(desired.values())
                    await self._send_sub_op(ws, "subscribe", init_syms)
                    now_sub = time.monotonic()
                    for sym in init_syms:
                        confirmed_subs.discard(sym)
                        pending_subs[sym] = (now_sub + self.sub_retry_backoffs[0], 1)
                    active_subs = dict(desired)

                last_ping_sent = time.monotonic()
                awaiting_pong = False
                pong_deadline = 0.0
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
                            await self._send_sub_op(ws, "subscribe", due_subs)
                            for sym in due_subs:
                                _dl, prev_att = pending_subs[sym]
                                backoff = self.sub_retry_backoffs[min(prev_att, len(self.sub_retry_backoffs) - 1)]
                                pending_subs[sym] = (now + backoff, prev_att + 1)
                            self._enqueue_log(
                                "WARNING",
                                f"[gate.ws.pub] retried unconfirmed book_ticker subscriptions count={len(due_subs)}",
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
                        if pending_subs:
                            next_sub_due = min(dl for dl, _ in pending_subs.values())
                            wait_timeout = min(wait_timeout, max(0.01, next_sub_due - time.monotonic()))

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
                            if self._handle_public_message(
                                raw_msg,
                                confirmed_subs=confirmed_subs,
                                pending_subs=pending_subs,
                            ):
                                awaiting_pong = False

                        if wake_task in done:
                            wake_evt.clear()
                            wake_task = None
                            with self._lock:
                                desired = dict(self._desired_subs)
                            to_add = [desired[iid] for iid in sorted(set(desired) - set(active_subs))]
                            to_del = [active_subs[iid] for iid in sorted(set(active_subs) - set(desired))]
                            if to_add:
                                await self._send_sub_op(ws, "subscribe", to_add)
                                now_sub = time.monotonic()
                                for sym in to_add:
                                    confirmed_subs.discard(sym)
                                    pending_subs[sym] = (now_sub + self.sub_retry_backoffs[0], 1)
                            if to_del:
                                await self._send_sub_op(ws, "unsubscribe", to_del)
                                for sym in to_del:
                                    confirmed_subs.discard(sym)
                                    pending_subs.pop(sym, None)
                            active_subs = desired

                        if awaiting_pong and time.monotonic() >= pong_deadline:
                            raise TimeoutError("public ws pong timeout")
                finally:
                    for task in (recv_task, wake_task, stop_task):
                        if task is not None and not task.done():
                            task.cancel()
                            try:
                                await task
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
                    f"[gate.ws.pub] disconnected ({type(exc).__name__}); reconnecting in {delay:.1f}s",
                )
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
            finally:
                if ws is not None and conn is not None:
                    try:
                        await conn.__aexit__(None, None, None)
                    except BaseException:
                        pass
