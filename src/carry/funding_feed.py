"""Read-only public REST slow-layer aggregator for HL, Lighter, OKX, Bybit, Bitget, Binance, and Gate.io."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import inspect
import json
import math
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Collection, Mapping
import urllib.error
import urllib.parse
import urllib.request

if TYPE_CHECKING:
    from .signal import InstrumentSpec

HOUR = 3600
HOUR_MS = 3_600_000

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_TESTNET_INFO_URL = "https://api.hyperliquid-testnet.xyz/info"
LIGHTER_BASE = "https://mainnet.zklighter.elliot.ai"
LIGHTER_TESTNET_BASE = "https://testnet.zklighter.elliot.ai"
OKX_BASE = "https://www.okx.com"
BYBIT_BASE = "https://api.bybit.com"
BYBIT_TESTNET_BASE = "https://api-testnet.bybit.com"
USER_AGENT = "Mozilla/5.0 (compatible; NautilusPerpsCarry/1.0)"
_VALID_INTERVALS_H = frozenset({1, 2, 3, 4, 6, 8, 12, 24})


class SlowPollError(RuntimeError):
    """Raised when all configured venues fail during a slow snapshot poll."""

# Lighter RWA / equity / commodity tickers so asset_class separates Crypto vs RWA cleanly.
KNOWN_RWA_SYMBOLS = frozenset({
    "AAPL", "AMAT", "AMD", "AMZN", "ANT", "ARM", "ASML", "AVGO", "BABA", "BMNR",
    "BRENT", "CBRS", "COIN", "CRCL", "CRWV", "CXMT", "DKNG", "DRAM", "EURUSD", "EWY",
    "GIGADEV", "GLW", "GOLD", "GOOGL", "HOOD", "IBM", "INTC", "KIOXIA", "KORU", "LITE", "LLY",
    "META", "MINIMAX", "MSFT", "MSTR", "MU", "NFLX", "NOK", "NVDA", "ORCL", "PAXG",
    "PLTR", "QQQ", "SAMSUNG", "SAN", "SHEIN", "SMSN", "SNDK", "SOXL", "SPCX", "SPY",
    "STRC", "TSLA", "TSM", "UNITREE", "US100", "US500", "WTI", "XAG", "XAU", "XAUT",
    "XIAOMI", "XYZ100", "ZHIPU",
})


def default_http_json(
    url: str,
    body: dict | None = None,
    *,
    timeout: float = 12.0,
    headers: Mapping[str, str] | None = None,
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def _callable_accepts_headers(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == "headers" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _norm_zero(val: float) -> float:
    return 0.0 if val == 0.0 else val


def _opt_finite_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return None
    try:
        v = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v):
        return None
    return _norm_zero(v)


def _opt_nonneg_float(val: Any) -> float | None:
    v = _opt_finite_float(val)
    return v if (v is not None and v >= 0.0) else None


def _opt_pos_float(val: Any) -> float | None:
    v = _opt_finite_float(val)
    return v if (v is not None and v > 0.0) else None


def _compute_premium_bps(mark: Any, index: Any) -> float | None:
    m = _opt_pos_float(mark)
    idx = _opt_pos_float(index)
    if m is None or idx is None:
        return None
    prem = (m - idx) / idx * 1e4
    return _norm_zero(prem) if math.isfinite(prem) else None


def _opt_nonneg_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (str, int, float, Decimal)):
        return None
    if isinstance(val, str):
        val = val.strip()
        if not val:
            return None
    try:
        dec = val if isinstance(val, Decimal) else Decimal(str(val))
    except InvalidOperation:
        return None
    if not dec.is_finite() or dec < 0:
        return None
    return Decimal("0") if dec == 0 else dec


def _parse_okx_funding_row(row: Any) -> tuple[float | None, float | None, int | None, int | None]:
    """Extract (raw_funding_rate, raw_next_funding_rate, interval_h, next_settle_ts) from an OKX funding-rate item."""
    if not isinstance(row, dict):
        return None, None, None, None
    raw_fr = _opt_finite_float(row.get("fundingRate"))
    method = str(row.get("method") or "").strip().lower()
    raw_next_fr = _opt_finite_float(row.get("nextFundingRate"))
    # OKX current_period swaps publish the floating upcoming rate in fundingRate while leaving nextFundingRate blank.
    if raw_next_fr is None and method == "current_period":
        raw_next_fr = raw_fr
    try:
        funding_ms = int(row.get("fundingTime") or 0)
    except (TypeError, ValueError):
        funding_ms = 0
    try:
        next_ms = int(row.get("nextFundingTime") or 0)
    except (TypeError, ValueError):
        next_ms = 0
    nxt_settle = (funding_ms // 1000) if funding_ms > 0 else None
    live_iv: int | None = None
    if next_ms > funding_ms > 0:
        cand_iv = round((next_ms - funding_ms) / HOUR_MS)
        if cand_iv in _VALID_INTERVALS_H:
            live_iv = cand_iv
    return raw_fr, raw_next_fr, live_iv, nxt_settle


def _unpack_okx_bulk_row(
    row: tuple[Any, ...],
) -> tuple[float | None, float | None, int | None, int | None]:
    if len(row) == 3:
        raw_fr, live_iv, nxt_from_fr = row
        return raw_fr, None, live_iv, nxt_from_fr
    raw_fr, raw_next_fr, live_iv, nxt_from_fr = row
    return raw_fr, raw_next_fr, live_iv, nxt_from_fr


@dataclass(frozen=True)
class LegMarketInfo:
    venue: str
    symbol: str
    raw_symbol: str
    instrument_id: str
    asset_class: str  # "CRYPTO" or "RWA"
    interval_h: int
    next_settle_ts: int
    r8_bps_h: float | None
    r24_bps_h: float | None
    current_rate_bps_h: float | None
    mark_price: float
    prev_1h_price: float | None
    bid: float
    ask: float
    vol24_usd: float
    vol1h_usd: float | None
    fetched_ts: int
    market_id: int | None = None
    oi_usd: float | None = None
    at_oi_cap: bool = False
    oi_cap_unknown: bool = False
    predicted_rate_bps_h: float | None = None
    premium_bps: float | None = None

    @property
    def mid(self) -> float:
        if self.bid > 0 and self.ask > 0:
            return float((Decimal(str(self.bid)) + Decimal(str(self.ask))) * Decimal("0.5"))
        return self.mark_price

    @property
    def spread_bps(self) -> float | None:
        m = self.mid
        if self.bid > 0 and self.ask >= self.bid and m > 0:
            return (self.ask - self.bid) / m * 1e4
        return None


def classify_asset(symbol: str, *, is_xyz_hip3: bool = False) -> str:
    if is_xyz_hip3 or symbol.upper() in KNOWN_RWA_SYMBOLS:
        return "RWA"
    return "CRYPTO"


def next_hourly_settle_ts(now_s: int, interval_h: int) -> int:
    step = max(1, interval_h) * HOUR
    return ((int(now_s) // step) + 1) * step


def parse_hl_oi_cap_symbols(payload: Any, *, is_xyz: bool = False) -> frozenset[str] | None:
    """Parse HL perpsAtOpenInterestCap list into uppercase symbols, or None if malformed."""
    if not isinstance(payload, list):
        return None
    out: set[str] = set()
    for coin in payload:
        if not isinstance(coin, str):
            return None
        c = coin.strip()
        if not c or any(ch.isspace() for ch in c):
            return None
        if ":" in c:
            prefix, rest = c.split(":", 1)
            if is_xyz and prefix.lower() == "xyz" and rest:
                out.add(rest.upper())
            continue
        out.add(c.upper())
    return frozenset(out)


def parse_hl_meta_and_ctxs(
    payload: Any,
    *,
    is_xyz: bool = False,
    now_s: int = 0,
    oi_cap_coins: Collection[str] | None = None,
    oi_cap_unknown: bool = False,
) -> dict[str, LegMarketInfo]:
    """Normalize HL metaAndAssetCtxs response (sign: + = longs pay shorts)."""
    if not isinstance(payload, list) or len(payload) < 2:
        return {}
    universe = payload[0].get("universe", [])
    ctxs = payload[1]
    capped_syms = (
        parse_hl_oi_cap_symbols(list(oi_cap_coins), is_xyz=is_xyz) or frozenset()
        if oi_cap_coins is not None
        else frozenset()
    )
    out: dict[str, LegMarketInfo] = {}
    nxt = next_hourly_settle_ts(now_s, 1) if now_s > 0 else 0
    for meta, ctx in zip(universe, ctxs):
        if meta.get("isDelisted"):
            continue
        raw = str(meta["name"])
        if ":" in raw and not raw.startswith("xyz:"):
            continue
        sym = raw.split(":", 1)[1].upper() if raw.startswith("xyz:") else raw.upper()
        mark = float(ctx.get("markPx") or 0.0)
        mid = float(ctx.get("midPx") or mark or 0.0)
        # Note: HL `impactPxs` reflects large notional impact (not L1 BBO); slow layer uses midPx and Fast-Layer WS BBO enforces L1 spread.
        bid = mid
        ask = mid
        fr = _opt_finite_float(ctx.get("funding"))
        rate_bps_h = _norm_zero(fr * 1e4) if fr is not None else None
        raw_prem = _opt_finite_float(ctx.get("premium"))
        if raw_prem is not None:
            prem_val = raw_prem * 1e4
            premium_bps = _norm_zero(prem_val) if math.isfinite(prem_val) else None
        else:
            premium_bps = _compute_premium_bps(ctx.get("markPx"), ctx.get("oraclePx"))
        vol24 = float(ctx.get("dayNtlVlm") or 0.0)
        if mark <= 0 or bid <= 0 or ask <= 0:
            continue
        oi_base = _opt_nonneg_float(ctx.get("openInterest"))
        oi_usd = _opt_nonneg_float(oi_base * mark) if oi_base is not None else None
        out[sym] = LegMarketInfo(
            venue="HL",
            symbol=sym,
            raw_symbol=raw,
            instrument_id=f"{raw}-USD-PERP.HYPERLIQUID",
            asset_class=classify_asset(sym, is_xyz_hip3=is_xyz),
            interval_h=1,
            next_settle_ts=nxt,
            r8_bps_h=None,
            r24_bps_h=None,
            current_rate_bps_h=rate_bps_h,
            mark_price=mark,
            prev_1h_price=None,
            bid=bid,
            ask=ask,
            vol24_usd=vol24,
            vol1h_usd=None,
            fetched_ts=now_s,
            oi_usd=oi_usd,
            at_oi_cap=(sym in capped_syms),
            oi_cap_unknown=bool(oi_cap_unknown),
            predicted_rate_bps_h=rate_bps_h,
            premium_bps=premium_bps,
        )
    return out


def parse_lighter_snapshots(
    details_payload: Any, funding_payload: Any, *, now_s: int = 0
) -> dict[str, LegMarketInfo]:
    """Normalize Lighter orderBookDetails + funding-rates (exchange=='lighter')."""
    fr_by_sym: dict[str, float] = {}
    if isinstance(funding_payload, dict):
        for r in (funding_payload.get("funding_rates") or []):
            if isinstance(r, dict) and r.get("exchange") == "lighter" and r.get("symbol"):
                # Lighter /funding-rates gives 8h-scaled fraction; convert to hourly bps/h.
                fr_val = _opt_finite_float(r.get("rate"))
                if fr_val is not None:
                    fr_by_sym[str(r["symbol"]).upper()] = _norm_zero(fr_val * 1e4 / 8.0)

    out: dict[str, LegMarketInfo] = {}
    nxt = next_hourly_settle_ts(now_s, 1) if now_s > 0 else 0
    rows = details_payload.get("order_book_details", []) if isinstance(details_payload, dict) else []
    for d in rows:
        if d.get("market_type") != "perp" or d.get("status") != "active" or d.get("is_frozen"):
            continue
        sym_raw = str(d["symbol"])
        sym = sym_raw.upper()
        mark = float(d.get("mark_price") or d.get("last_trade_price") or 0.0)
        if mark <= 0:
            continue
        vol24 = float(d.get("daily_quote_token_volume") or 0.0)
        # Lighter open_interest_usd is two-sided (long + short = 2x notional); derive one-sided USD OI from open_interest * mark.
        oi_base = _opt_nonneg_float(d.get("open_interest"))
        oi_usd = _opt_nonneg_float(oi_base * mark) if oi_base is not None else None
        # Lighter open_interest is single-sided base tokens while open_interest_limit is two-sided (2x).
        oi_base_dec = _opt_nonneg_decimal(d.get("open_interest"))
        oi_limit_dec = _opt_nonneg_decimal(d.get("open_interest_limit"))
        at_oi_cap = bool(
            oi_limit_dec is not None
            and (oi_limit_dec == 0 or (oi_base_dec is not None and Decimal("2") * oi_base_dec >= oi_limit_dec))
        )
        live_rate = fr_by_sym.get(sym)
        ref_px_raw = d.get("index_price")
        if ref_px_raw in (None, ""):
            ref_px_raw = d.get("reference_price")
        if ref_px_raw in (None, ""):
            ref_px_raw = d.get("oracle_price")
        # Require explicit mark_price (not last_trade_price fallback) for mark/index premium.
        premium_bps = _compute_premium_bps(d.get("mark_price"), ref_px_raw)
        out[sym] = LegMarketInfo(
            venue="LIGHTER",
            symbol=sym,
            raw_symbol=sym_raw,
            instrument_id=f"{sym_raw}-PERP.LIGHTER",
            asset_class=classify_asset(sym),
            interval_h=1,
            next_settle_ts=nxt,
            r8_bps_h=None,
            r24_bps_h=None,
            current_rate_bps_h=live_rate,
            mark_price=mark,
            prev_1h_price=None,
            bid=mark,
            ask=mark,
            vol24_usd=vol24,
            vol1h_usd=None,
            fetched_ts=now_s,
            market_id=int(d["market_id"]),
            oi_usd=oi_usd,
            at_oi_cap=at_oi_cap,
            predicted_rate_bps_h=live_rate,
            premium_bps=premium_bps,
        )
    return out


def parse_bybit_tickers(
    tickers_payload: Any,
    intervals_by_raw: dict[str, int] | None = None,
    *,
    now_s: int = 0,
    explicit_iv_out: set[str] | None = None,
    explicit_nxt_out: set[str] | None = None,
    ticker_iv_out: dict[str, int] | None = None,
) -> dict[str, LegMarketInfo]:
    """Normalize Bybit /v5/market/tickers?category=linear."""
    rows = tickers_payload.get("result", {}).get("list", []) if isinstance(tickers_payload, dict) else []
    out: dict[str, LegMarketInfo] = {}
    iv_map = intervals_by_raw or {}
    for r in rows:
        raw = str(r.get("symbol", ""))
        if not raw.endswith("USDT"):
            continue
        sym = raw[:-4].upper()
        mark = float(r.get("markPrice") or r.get("lastPrice") or 0.0)
        bid = float(r.get("bid1Price") or mark or 0.0)
        ask = float(r.get("ask1Price") or mark or 0.0)
        if mark <= 0 or bid <= 0 or ask <= 0:
            continue
        raw_iv = r.get("fundingIntervalHour")
        if raw_iv not in (None, ""):
            iv = max(1, int(raw_iv))
            if explicit_iv_out is not None:
                explicit_iv_out.add(raw)
            if ticker_iv_out is not None:
                ticker_iv_out[raw] = iv
        elif raw in iv_map:
            iv = max(1, int(iv_map[raw]))
            if explicit_iv_out is not None:
                explicit_iv_out.add(raw)
        else:
            iv = 8
        fr_val = _opt_finite_float(r.get("fundingRate"))
        rate_bps_h = _norm_zero(fr_val * 1e4 / max(1, iv)) if fr_val is not None else None
        premium_bps = _compute_premium_bps(r.get("markPrice"), r.get("indexPrice"))
        nxt_ms = int(r.get("nextFundingTime") or 0)
        if nxt_ms > 0 and explicit_nxt_out is not None:
            explicit_nxt_out.add(raw)
        prev_1h = float(r["prevPrice1h"]) if r.get("prevPrice1h") not in (None, "") else None
        vol24 = float(r.get("turnover24h") or 0.0)
        # Bybit openInterest / openInterestValue are two-sided (2x); read unilateral singleOpenInterest* only.
        oi_usd = _opt_nonneg_float(r.get("singleOpenInterestValue"))
        if oi_usd is None:
            oi_base = _opt_nonneg_float(r.get("singleOpenInterest"))
            oi_usd = _opt_nonneg_float(oi_base * mark) if oi_base is not None else None
        out[sym] = LegMarketInfo(
            venue="BYBIT",
            symbol=sym,
            raw_symbol=raw,
            instrument_id=f"{raw}-LINEAR.BYBIT",
            asset_class=classify_asset(sym),
            interval_h=iv,
            next_settle_ts=nxt_ms // 1000 if nxt_ms > 0 else next_hourly_settle_ts(now_s, iv),
            r8_bps_h=None,
            r24_bps_h=None,
            current_rate_bps_h=rate_bps_h,
            mark_price=mark,
            prev_1h_price=prev_1h,
            bid=bid,
            ask=ask,
            vol24_usd=vol24,
            vol1h_usd=None,
            fetched_ts=now_s,
            oi_usd=oi_usd,
            predicted_rate_bps_h=rate_bps_h,
            premium_bps=premium_bps,
        )
    return out


def parse_okx_tickers(
    inst_payload: Any,
    tickers_payload: Any,
    funding_payload: Any = None,
    oi_payload: Any = None,
    *,
    now_s: int = 0,
    mark_payload: Any = None,
    index_payload: Any = None,
) -> dict[str, LegMarketInfo]:
    """Normalize OKX SWAP instruments + tickers (volCcy24h * last = USD quote volume)."""
    live_ids: set[str] = set()
    uly_by_raw: dict[str, str] = {}
    for d in (inst_payload.get("data") or [] if isinstance(inst_payload, dict) else []):
        if d.get("state") == "live" and d.get("settleCcy") == "USDT" and str(d.get("instId", "")).endswith("-USDT-SWAP"):
            inst_id = str(d["instId"])
            live_ids.add(inst_id)
            uly_val = d.get("uly") or d.get("instFamily")
            if uly_val not in (None, ""):
                uly_by_raw[inst_id] = str(uly_val).strip()

    funding_by_raw: dict[str, tuple[float | None, float | None, int | None, int | None]] = {}
    if isinstance(funding_payload, dict):
        for row in (funding_payload.get("data") or []):
            if isinstance(row, dict) and row.get("instId"):
                funding_by_raw[str(row["instId"])] = _parse_okx_funding_row(row)

    mark_by_raw: dict[str, float] = {}
    if isinstance(mark_payload, dict):
        m_rows = mark_payload.get("data")
        if isinstance(m_rows, list):
            for row in m_rows:
                if isinstance(row, dict) and row.get("instId"):
                    m_px = _opt_pos_float(row.get("markPx"))
                    if m_px is not None:
                        mark_by_raw[str(row["instId"])] = m_px

    index_by_inst: dict[str, float] = {}
    if isinstance(index_payload, dict):
        i_rows = index_payload.get("data")
        if isinstance(i_rows, list):
            for row in i_rows:
                if isinstance(row, dict) and row.get("instId"):
                    i_px = _opt_pos_float(row.get("idxPx"))
                    if i_px is not None:
                        index_by_inst[str(row["instId"])] = i_px

    oi_by_raw: dict[str, tuple[float | None, float | None]] = {}
    if isinstance(oi_payload, dict):
        oi_rows = oi_payload.get("data")
        if isinstance(oi_rows, list):
            for row in oi_rows:
                if isinstance(row, dict) and row.get("instId"):
                    oi_by_raw[str(row["instId"])] = (
                        _opt_nonneg_float(row.get("oiUsd")),
                        _opt_nonneg_float(row.get("oiCcy")),
                    )

    out: dict[str, LegMarketInfo] = {}
    for t in (tickers_payload.get("data") or [] if isinstance(tickers_payload, dict) else []):
        raw = str(t.get("instId", ""))
        if live_ids and raw not in live_ids:
            continue
        if not raw.endswith("-USDT-SWAP"):
            continue
        sym = raw[: -len("-USDT-SWAP")].upper()
        last = float(t.get("last") or 0.0)
        bid = float(t.get("bidPx") or last or 0.0)
        ask = float(t.get("askPx") or last or 0.0)
        if last <= 0 or bid <= 0 or ask <= 0:
            continue
        iv = 8
        nxt_settle = next_hourly_settle_ts(now_s, 8)
        cur_rate_bps_h: float | None = None
        pred_rate_bps_h: float | None = None
        if raw in funding_by_raw:
            raw_fr, raw_next_fr, live_iv, nxt_from_fr = funding_by_raw[raw]
            if live_iv is not None:
                iv = live_iv
            if nxt_from_fr is not None:
                nxt_settle = nxt_from_fr
            elif live_iv is not None:
                nxt_settle = next_hourly_settle_ts(now_s, iv)
            if raw_fr is not None:
                cur_rate_bps_h = _norm_zero(raw_fr * 1e4 / max(1, iv))
            if raw_next_fr is not None:
                pred_rate_bps_h = _norm_zero(raw_next_fr * 1e4 / max(1, iv))
        # OKX SWAP volCcy24h is denominated in base currency (coin units)
        vol24_usd = float(t.get("volCcy24h") or 0.0) * last
        oi_usd: float | None = None
        if raw in oi_by_raw:
            raw_oi_usd, raw_oi_ccy = oi_by_raw[raw]
            if raw_oi_usd is not None:
                oi_usd = raw_oi_usd
            elif raw_oi_ccy is not None:
                oi_usd = _opt_nonneg_float(raw_oi_ccy * last)
        real_mark_px = mark_by_raw.get(raw)
        base_idx_id = raw[: -len("-SWAP")]
        uly_id = uly_by_raw.get(raw)
        real_idx_px = index_by_inst.get(uly_id) if uly_id else None
        if real_idx_px is None:
            real_idx_px = index_by_inst.get(base_idx_id)
        if real_idx_px is None:
            real_idx_px = index_by_inst.get(raw)
        mark_price = real_mark_px if real_mark_px is not None else 0.5 * (bid + ask)
        premium_bps = _compute_premium_bps(real_mark_px, real_idx_px)
        out[sym] = LegMarketInfo(
            venue="OKX",
            symbol=sym,
            raw_symbol=raw,
            instrument_id=f"{raw}.OKX",
            asset_class=classify_asset(sym),
            interval_h=iv,
            next_settle_ts=nxt_settle,
            r8_bps_h=None,
            r24_bps_h=None,
            current_rate_bps_h=cur_rate_bps_h,
            mark_price=mark_price,
            prev_1h_price=None,
            bid=bid,
            ask=ask,
            vol24_usd=vol24_usd,
            vol1h_usd=None,
            fetched_ts=now_s,
            oi_usd=oi_usd,
            predicted_rate_bps_h=pred_rate_bps_h,
            premium_bps=premium_bps,
        )
    return out


def _validate_bitget_public_list_resp(resp: Any, endpoint: str) -> dict[str, Any]:
    """Validate Bitget v2 public REST envelope returns a list payload (and code==00000 when present)."""
    if not isinstance(resp, dict):
        raise ValueError(f"bitget {endpoint} non-object response")
    if "code" in resp and str(resp.get("code") or "") != "00000":
        raise ValueError(f"bitget {endpoint} error code={resp.get('code')!r}")
    if not isinstance(resp.get("data"), list):
        raise ValueError(f"bitget {endpoint} missing list data")
    return resp


def parse_bitget_tickers(
    contracts_payload: Any,
    tickers_payload: Any,
    current_fund_payload: Any = None,
    *,
    now_s: int = 0,
    close_only_symbols: set[str] | frozenset[str] = frozenset(),
    explicit_iv_out: set[str] | None = None,
    explicit_nxt_out: set[str] | None = None,
) -> dict[str, LegMarketInfo]:
    """Normalize Bitget USDT-FUTURES contracts + tickers + current-fund-rate."""
    from .bitget_gateway import bitget_instrument_id, parse_bitget_contracts

    contracts_map = parse_bitget_contracts(contracts_payload)
    if not contracts_map:
        return {}
    close_only_allow = {str(s).strip().upper() for s in close_only_symbols}

    fund_by_raw: dict[str, tuple[float | None, int | None, int | None]] = {}
    if isinstance(current_fund_payload, dict):
        frows = current_fund_payload.get("data", [])
        if isinstance(frows, list):
            for row in frows:
                if not isinstance(row, dict):
                    continue
                raw_sym = str(row.get("symbol") or "").strip().upper()
                if raw_sym not in contracts_map:
                    continue
                fr_val = _opt_finite_float(row.get("fundingRate"))
                iv_raw = row.get("fundingRateInterval")
                live_iv: int | None = None
                if iv_raw not in (None, ""):
                    try:
                        cand_iv = int(iv_raw)
                        if cand_iv > 0:
                            live_iv = cand_iv
                    except (TypeError, ValueError):
                        live_iv = None
                nxt_ms_raw = row.get("nextUpdate")
                nxt_s: int | None = None
                if nxt_ms_raw not in (None, ""):
                    try:
                        nxt_ms = int(nxt_ms_raw)
                        if nxt_ms > 0:
                            nxt_s = nxt_ms // 1000
                    except (TypeError, ValueError):
                        nxt_s = None
                fund_by_raw[raw_sym] = (fr_val, live_iv, nxt_s)

    trows = tickers_payload.get("data", []) if isinstance(tickers_payload, dict) else []
    if not isinstance(trows, list):
        return {}

    out: dict[str, LegMarketInfo] = {}
    for r in trows:
        if not isinstance(r, dict):
            continue
        raw_sym = str(r.get("symbol") or "").strip().upper()
        if raw_sym not in contracts_map:
            continue
        _spec, meta = contracts_map[raw_sym]
        sym = str(meta["symbol"])
        if meta.get("close_only") and sym.upper() not in close_only_allow and raw_sym not in close_only_allow:
            continue
        try:
            mark = float(r.get("markPrice") or r.get("lastPr") or 0.0)
            bid = float(r.get("bidPr") or mark or 0.0)
            ask = float(r.get("askPr") or mark or 0.0)
        except (TypeError, ValueError):
            continue
        if mark <= 0.0 or bid <= 0.0 or ask <= 0.0:
            continue

        iv = int(meta.get("fund_interval_h") or 8)
        fr_val: float | None = None
        nxt_settle: int | None = None
        if raw_sym in fund_by_raw:
            b_fr, b_iv, b_nxt = fund_by_raw[raw_sym]
            if b_iv is not None:
                iv = b_iv
                if explicit_iv_out is not None:
                    explicit_iv_out.add(raw_sym)
            if b_fr is not None:
                fr_val = b_fr
            if b_nxt is not None:
                nxt_settle = b_nxt
                if explicit_nxt_out is not None:
                    explicit_nxt_out.add(raw_sym)
        if fr_val is None:
            fr_val = _opt_finite_float(r.get("fundingRate"))
        rate_bps_h = _norm_zero(fr_val * 1e4 / max(1, iv)) if fr_val is not None else None
        premium_bps = _compute_premium_bps(r.get("markPrice"), r.get("indexPrice"))
        if nxt_settle is None:
            nxt_settle = next_hourly_settle_ts(now_s, iv) if now_s > 0 else 0

        vol_raw = r.get("usdtVolume") if r.get("usdtVolume") not in (None, "") else r.get("quoteVolume")
        try:
            vol24 = float(vol_raw or 0.0)
        except (TypeError, ValueError):
            vol24 = 0.0

        asset_class = "RWA" if meta.get("is_rwa") else classify_asset(sym)
        oi_base = _opt_nonneg_float(r.get("holdingAmount"))
        oi_usd = _opt_nonneg_float(oi_base * mark) if oi_base is not None else None
        out[sym] = LegMarketInfo(
            venue="BITGET",
            symbol=sym,
            raw_symbol=raw_sym,
            instrument_id=bitget_instrument_id(raw_sym),
            asset_class=asset_class,
            interval_h=iv,
            next_settle_ts=nxt_settle,
            r8_bps_h=None,
            r24_bps_h=None,
            current_rate_bps_h=rate_bps_h,
            mark_price=mark,
            prev_1h_price=None,
            bid=bid,
            ask=ask,
            vol24_usd=vol24,
            vol1h_usd=None,
            fetched_ts=now_s,
            oi_usd=oi_usd,
            predicted_rate_bps_h=rate_bps_h,
            premium_bps=premium_bps,
        )
    return out


def _validate_binance_list_resp(resp: Any, endpoint: str) -> list[Any]:
    """Validate Binance Futures public REST endpoint returns a list payload without error code."""
    if isinstance(resp, dict) and "code" in resp:
        raise ValueError(f"binance {endpoint} error code={resp.get('code')!r}")
    if not isinstance(resp, list):
        raise ValueError(f"binance {endpoint} non-list response")
    return resp


def _validate_binance_exchange_info_resp(resp: Any) -> dict[str, Any]:
    """Validate Binance Futures /fapi/v1/exchangeInfo returns a symbols list payload."""
    if not isinstance(resp, dict):
        raise ValueError("binance exchangeInfo non-object response")
    if "code" in resp:
        raise ValueError(f"binance exchangeInfo error code={resp.get('code')!r}")
    if not isinstance(resp.get("symbols"), list):
        raise ValueError("binance exchangeInfo missing symbols list")
    return resp


class _BinanceRateLimitError(RuntimeError):
    """Raised when Binance Futures REST returns HTTP 418/429, -1003, or is in cooldown."""


def _parse_retry_after_secs(exc: urllib.error.HTTPError) -> int:
    hdrs = getattr(exc, "headers", None)
    if hdrs is None:
        return 0
    val: Any = None
    for k, v in hdrs.items():
        if str(k).lower() == "retry-after":
            val = v
            break
    if val is None or isinstance(val, bool):
        return 0
    try:
        num = float(str(val).strip())
    except (TypeError, ValueError):
        return 0
    if not math.isfinite(num) or num <= 0.0:
        return 0
    return int(math.ceil(num))


def parse_binance_snapshots(
    exchange_info_payload: Any,
    ticker24_payload: Any,
    book_ticker_payload: Any,
    premium_index_payload: Any,
    funding_info_payload: Any = None,
    oi_by_raw: Mapping[str, Any] | None = None,
    *,
    now_s: int = 0,
    intervals_by_raw: Mapping[str, int] | None = None,
    explicit_iv_out: set[str] | None = None,
    explicit_nxt_out: set[str] | None = None,
    info_iv_out: dict[str, int] | None = None,
) -> dict[str, LegMarketInfo]:
    """Normalize Binance USDT-M exchangeInfo + ticker/24hr + bookTicker + premiumIndex + fundingInfo."""
    from .binance_public import parse_binance_exchange_info

    contracts_map = parse_binance_exchange_info(exchange_info_payload)
    if not contracts_map:
        return {}

    has_live_fi = isinstance(funding_info_payload, list)
    fi_map: dict[str, int] = {}
    if has_live_fi:
        for row in funding_info_payload:
            if not isinstance(row, dict):
                continue
            raw_sym = str(row.get("symbol") or "").strip().upper()
            iv_raw = row.get("fundingIntervalHours")
            if raw_sym and iv_raw not in (None, "") and not isinstance(iv_raw, bool):
                try:
                    cand_iv = int(iv_raw)
                except (TypeError, ValueError):
                    cand_iv = 0
                if cand_iv > 0:
                    fi_map[raw_sym] = cand_iv
    if info_iv_out is not None and has_live_fi:
        info_iv_out.clear()
        info_iv_out.update(fi_map)

    t24_by_raw: dict[str, dict[str, Any]] = {}
    if isinstance(ticker24_payload, list):
        for row in ticker24_payload:
            if isinstance(row, dict) and row.get("symbol"):
                t24_by_raw[str(row["symbol"]).strip().upper()] = row

    bt_by_raw: dict[str, dict[str, Any]] = {}
    if isinstance(book_ticker_payload, list):
        for row in book_ticker_payload:
            if isinstance(row, dict) and row.get("symbol"):
                bt_by_raw[str(row["symbol"]).strip().upper()] = row

    pi_by_raw: dict[str, dict[str, Any]] = {}
    if isinstance(premium_index_payload, list):
        for row in premium_index_payload:
            if isinstance(row, dict) and row.get("symbol"):
                pi_by_raw[str(row["symbol"]).strip().upper()] = row

    iv_cache = intervals_by_raw or {}
    out: dict[str, LegMarketInfo] = {}
    for raw_sym, (_spec, meta) in contracts_map.items():
        sym = str(meta["symbol"])
        t24 = t24_by_raw.get(raw_sym, {})
        bt = bt_by_raw.get(raw_sym, {})
        pi = pi_by_raw.get(raw_sym, {})

        mark = _opt_nonneg_float(pi.get("markPrice"))
        if mark is None or mark <= 0.0:
            mark = _opt_nonneg_float(t24.get("lastPrice"))
        if mark is None or mark <= 0.0:
            continue

        bid = _opt_nonneg_float(bt.get("bidPrice")) or 0.0
        if "bidQty" in bt and (_opt_nonneg_float(bt.get("bidQty")) or 0.0) <= 0.0:
            bid = 0.0
        ask = _opt_nonneg_float(bt.get("askPrice")) or 0.0
        if "askQty" in bt and (_opt_nonneg_float(bt.get("askQty")) or 0.0) <= 0.0:
            ask = 0.0

        if raw_sym in fi_map:
            iv = fi_map[raw_sym]
            if explicit_iv_out is not None:
                explicit_iv_out.add(raw_sym)
        elif not has_live_fi and raw_sym in iv_cache:
            iv = max(1, int(iv_cache[raw_sym]))
            if explicit_iv_out is not None:
                explicit_iv_out.add(raw_sym)
        else:
            iv = 8

        fr_val = _opt_finite_float(pi.get("lastFundingRate"))
        rate_bps_h = _norm_zero(fr_val * 1e4 / max(1, iv)) if fr_val is not None else None
        premium_bps = _compute_premium_bps(pi.get("markPrice"), pi.get("indexPrice"))

        nxt_ms = 0
        nxt_raw = pi.get("nextFundingTime")
        if nxt_raw not in (None, "") and not isinstance(nxt_raw, bool):
            try:
                nxt_ms = int(nxt_raw)
            except (TypeError, ValueError):
                nxt_ms = 0
        if nxt_ms > 0:
            nxt_settle = nxt_ms // 1000
            if explicit_nxt_out is not None:
                explicit_nxt_out.add(raw_sym)
        else:
            nxt_settle = next_hourly_settle_ts(now_s, iv) if now_s > 0 else 0

        vol24 = _opt_nonneg_float(t24.get("quoteVolume")) or 0.0

        oi_usd: float | None = None
        if oi_by_raw and raw_sym in oi_by_raw:
            raw_oi_entry = oi_by_raw[raw_sym]
            raw_oi_val = raw_oi_entry.get("openInterest") if isinstance(raw_oi_entry, Mapping) else raw_oi_entry
            oi_base = _opt_nonneg_float(raw_oi_val)
            if oi_base is not None:
                oi_usd = _opt_nonneg_float(oi_base * mark)

        out[sym] = LegMarketInfo(
            venue="BINANCE",
            symbol=sym,
            raw_symbol=raw_sym,
            instrument_id=str(meta["instrument_id"]),
            asset_class=classify_asset(sym),
            interval_h=iv,
            next_settle_ts=nxt_settle,
            r8_bps_h=None,
            r24_bps_h=None,
            current_rate_bps_h=rate_bps_h,
            mark_price=mark,
            prev_1h_price=None,
            bid=bid,
            ask=ask,
            vol24_usd=vol24,
            vol1h_usd=None,
            fetched_ts=now_s,
            oi_usd=oi_usd,
            predicted_rate_bps_h=rate_bps_h,
            premium_bps=premium_bps,
        )
    return out


def _validate_gate_public_list_resp(resp: Any, endpoint: str) -> list[Any]:
    """Validate Gate.io v4 public REST endpoint returns a list payload."""
    if not isinstance(resp, list):
        raise ValueError(f"gate {endpoint} non-list response")
    return resp


def parse_gate_tickers(
    contracts_payload: Any,
    tickers_payload: Any,
    *,
    now_s: int = 0,
    close_only_symbols: set[str] | frozenset[str] = frozenset(),
    explicit_nxt_out: set[str] | None = None,
) -> dict[str, LegMarketInfo]:
    """Normalize Gate.io USDT perpetual contracts + tickers with unilateral USD OI."""
    from .gate_feed import _parse_optional_float, gate_instrument_id, parse_gate_contracts

    contracts_map = parse_gate_contracts(contracts_payload)
    if not contracts_map or not isinstance(tickers_payload, list):
        return {}
    close_only_allow = {str(s).strip().upper() for s in close_only_symbols}

    out: dict[str, LegMarketInfo] = {}
    for r in tickers_payload:
        if not isinstance(r, dict):
            continue
        raw_sym = str(r.get("contract") or "").strip().upper()
        if raw_sym not in contracts_map:
            continue
        _spec, meta = contracts_map[raw_sym]
        sym = str(meta["symbol"])
        if meta.get("close_only") and sym.upper() not in close_only_allow and raw_sym not in close_only_allow:
            continue
        try:
            mark = float(r.get("mark_price") or r.get("last") or 0.0)
            bid = float(r.get("highest_bid") or mark or 0.0)
            ask = float(r.get("lowest_ask") or mark or 0.0)
        except (TypeError, ValueError):
            continue
        if (
            not math.isfinite(mark)
            or not math.isfinite(bid)
            or not math.isfinite(ask)
            or mark <= 0.0
            or bid <= 0.0
            or ask < bid
        ):
            continue

        iv = max(1, int(meta.get("fund_interval_h") or 8))
        fr_val = _parse_optional_float(r.get("funding_rate"), nonneg=False)
        if fr_val is None:
            fr_val = meta.get("funding_rate")
        rate_bps_h = _norm_zero(fr_val * 1e4 / max(1, iv)) if fr_val is not None else None

        pred_raw = _parse_optional_float(r.get("funding_rate_indicative"), nonneg=False)
        if pred_raw is None:
            pred_raw = meta.get("funding_rate_indicative")
        pred_rate_bps_h = _norm_zero(pred_raw * 1e4 / max(1, iv)) if pred_raw is not None else None

        premium_bps = _compute_premium_bps(r.get("mark_price"), r.get("index_price"))
        if premium_bps is None:
            premium_bps = _compute_premium_bps(meta.get("mark_price"), meta.get("index_price"))

        nxt_settle = meta.get("funding_next_apply")
        if nxt_settle is None or int(nxt_settle) <= 0:
            nxt_settle = next_hourly_settle_ts(now_s, iv) if now_s > 0 else 0
        elif explicit_nxt_out is not None:
            explicit_nxt_out.add(raw_sym)

        vol_raw = r.get("volume_24h_settle") if r.get("volume_24h_settle") not in (None, "") else r.get("volume_24h_quote")
        vol24 = _opt_nonneg_float(vol_raw) or 0.0
        asset_class = "RWA" if meta.get("is_rwa") else classify_asset(sym)

        # Gate contracts[].position_size is unilateral long OI (contracts); tickers[].total_size is 2x (long + short).
        qm = float(meta["quanto_multiplier"])
        oi_contracts = meta.get("position_size")
        if oi_contracts is None:
            tot_contracts = _opt_nonneg_float(r.get("total_size"))
            oi_contracts = (0.5 * tot_contracts) if tot_contracts is not None else None
        oi_usd = _opt_nonneg_float(oi_contracts * qm * mark) if oi_contracts is not None else None

        out[sym] = LegMarketInfo(
            venue="GATE",
            symbol=sym,
            raw_symbol=raw_sym,
            instrument_id=gate_instrument_id(raw_sym),
            asset_class=asset_class,
            interval_h=iv,
            next_settle_ts=int(nxt_settle),
            r8_bps_h=None,
            r24_bps_h=None,
            current_rate_bps_h=rate_bps_h,
            mark_price=mark,
            prev_1h_price=None,
            bid=bid,
            ask=ask,
            vol24_usd=vol24,
            vol1h_usd=None,
            fetched_ts=now_s,
            oi_usd=oi_usd,
            predicted_rate_bps_h=pred_rate_bps_h,
            premium_bps=premium_bps,
        )
    return out


def compute_trailing_rates(settle_events: list[tuple[int, float]], now_s: int, default_iv: int) -> tuple[float | None, float | None, int]:
    """Compute causal trailing 8h and 24h bps/h strictly from settlements <= now_s."""
    past = sorted((ts, val) for ts, val in settle_events if ts <= now_s)
    if not past:
        return None, None, default_iv
    iv = default_iv
    if len(past) >= 2:
        diffs = [(past[i][0] - past[i - 1][0]) // HOUR for i in range(1, len(past)) if past[i][0] > past[i - 1][0]]
        valid_diffs = [d for d in diffs if d in _VALID_INTERVALS_H]
        if valid_diffs:
            iv = valid_diffs[-1]
    cut8 = now_s - 8 * HOUR
    cut24 = now_s - 24 * HOUR
    s8 = [val for ts, val in past if ts > cut8]
    s24 = [val for ts, val in past if ts > cut24]
    r8 = (sum(s8) / 8.0) if s8 else None
    r24 = (sum(s24) / 24.0) if s24 else None
    return r8, r24, iv


def _is_finite_rate(val: float | None) -> bool:
    return val is not None and not isinstance(val, bool) and math.isfinite(val)


def _live_or_pred_rate_bps_h(leg: LegMarketInfo) -> float | None:
    if _is_finite_rate(leg.predicted_rate_bps_h):
        return float(leg.predicted_rate_bps_h)  # type: ignore[arg-type]
    if _is_finite_rate(leg.current_rate_bps_h):
        return float(leg.current_rate_bps_h)  # type: ignore[arg-type]
    return None


def _score_binance_oi_candidate(
    vmap: Mapping[str, LegMarketInfo],
    *,
    min_24h_vol_usd: float,
    min_carry_bps_h: float = 0.35,
) -> tuple[bool, bool, float, float]:
    """Return (has_multi_venue_liquidity, has_tier1_pair, best_tier1_diff_bps_h, best_any_diff_bps_h)."""
    bn_leg = vmap["BINANCE"]
    elig_others = [ol for ov, ol in vmap.items() if ov != "BINANCE" and ol.vol24_usd >= min_24h_vol_usd]
    has_multi_vol = (bn_leg.vol24_usd >= min_24h_vol_usd) and bool(elig_others)
    if not has_multi_vol:
        return False, False, 0.0, 0.0

    best_any_diff = 0.0
    best_tier1_diff = 0.0
    has_tier1_pair = False
    bn_has_det = _is_finite_rate(bn_leg.r8_bps_h) and _is_finite_rate(bn_leg.r24_bps_h)
    bn_live = _live_or_pred_rate_bps_h(bn_leg)
    for ol in elig_others:
        pair_diff = 0.0
        for a, b in (
            (bn_leg.current_rate_bps_h, ol.current_rate_bps_h),
            (bn_leg.predicted_rate_bps_h, ol.predicted_rate_bps_h),
            (bn_leg.r8_bps_h, ol.r8_bps_h),
            (bn_leg.r24_bps_h, ol.r24_bps_h),
        ):
            if _is_finite_rate(a) and _is_finite_rate(b):
                pair_diff = max(pair_diff, abs(float(a) - float(b)))  # type: ignore[arg-type]
        ol_live = _live_or_pred_rate_bps_h(ol)
        if bn_live is not None and ol_live is not None:
            pair_diff = max(pair_diff, abs(bn_live - ol_live))
        best_any_diff = max(best_any_diff, pair_diff)

        if bn_has_det and _is_finite_rate(ol.r8_bps_h) and _is_finite_rate(ol.r24_bps_h):
            pair_hist_diff = max(
                abs(float(bn_leg.r8_bps_h) - float(ol.r8_bps_h)),  # type: ignore[arg-type]
                abs(float(bn_leg.r24_bps_h) - float(ol.r24_bps_h)),  # type: ignore[arg-type]
            )
            if pair_hist_diff >= min_carry_bps_h:
                has_tier1_pair = True
                best_tier1_diff = max(best_tier1_diff, pair_diff)
    return True, has_tier1_pair, best_tier1_diff, best_any_diff


class PublicCarryFeed:
    """Slow-layer (60s) read-only public REST aggregator across HL, LIGHTER, OKX, BYBIT."""

    def __init__(
        self,
        venues: tuple[str, ...] = ("HL", "LIGHTER", "OKX", "BYBIT"),
        http_get: Callable[..., Any] = default_http_json,
        *,
        environment: str = "mainnet",
        max_detail_refreshes_per_cycle: int = 35,
        detail_max_workers: int = 4,
        max_binance_oi_refreshes_per_cycle: int = 60,
        binance_oi_ttl_secs: int = 900,
        binance_oi_priority_ttl_secs: int | None = None,
        min_binance_oi_priority_carry_bps_h: float = 0.35,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if environment not in ("mainnet", "testnet"):
            raise ValueError(f"unsupported environment: {environment!r}")
        self.venues = venues
        self.environment = environment
        is_main = environment == "mainnet"
        self._hl_info_url = HL_INFO_URL if is_main else HL_TESTNET_INFO_URL
        self._lighter_base = LIGHTER_BASE if is_main else LIGHTER_TESTNET_BASE
        from .binance_public import BINANCE_REST_BASE, BINANCE_TESTNET_REST_BASE
        from .bitget_gateway import BITGET_REST_BASE
        from .gate_feed import GATE_DECIMAL_HEADER, GATE_REST_BASE, GATE_TESTNET_REST_BASE

        self._bybit_base = BYBIT_BASE if is_main else BYBIT_TESTNET_BASE
        self._okx_base = OKX_BASE
        self._okx_headers: dict[str, str] | None = None if is_main else {"x-simulated-trading": "1"}
        self._bitget_base = BITGET_REST_BASE
        self._bitget_headers: dict[str, str] | None = None if is_main else {"paptrading": "1"}
        self._binance_base = BINANCE_REST_BASE if is_main else BINANCE_TESTNET_REST_BASE
        self._gate_base = GATE_REST_BASE if is_main else GATE_TESTNET_REST_BASE
        self._gate_headers: dict[str, str] = dict(GATE_DECIMAL_HEADER)
        self._http = http_get
        self._monotonic = monotonic
        self._http_accepts_headers = _callable_accepts_headers(http_get)
        self._max_detail_refreshes = max_detail_refreshes_per_cycle
        self._detail_max_workers = max(1, int(detail_max_workers))
        self._max_binance_oi_refreshes = max(0, int(max_binance_oi_refreshes_per_cycle))
        self._binance_oi_ttl_secs = max(1, int(binance_oi_ttl_secs))
        self._binance_oi_priority_ttl_secs = max(
            1,
            min(
                self._binance_oi_ttl_secs,
                600 if binance_oi_priority_ttl_secs is None else int(binance_oi_priority_ttl_secs),
            ),
        )
        raw_prio_carry = float(min_binance_oi_priority_carry_bps_h)
        self._min_binance_oi_priority_carry_bps_h = (
            raw_prio_carry if (math.isfinite(raw_prio_carry) and raw_prio_carry > 0.0) else 0.35
        )
        self._okx_inst_cache: Any = None
        self._okx_inst_ts: int = 0
        self._byb_iv_cache: dict[str, int] = {}
        self._byb_iv_ts: int = 0
        self._bitget_contracts_cache: Any = None
        self._bitget_contracts_ts: int = 0
        self._bitget_specs: dict[str, InstrumentSpec] = {}
        self._bitget_contracts_refresh_error: str | None = None
        self._bitget_contracts_expired: bool = False
        self._bitget_entry_paused: bool = False
        self._bitget_meta_lock = threading.Lock()
        self._binance_exchange_info_cache: Any = None
        self._binance_exchange_info_ts: int = 0
        self._binance_specs: dict[str, InstrumentSpec] = {}
        self._binance_exchange_info_refresh_error: str | None = None
        self._binance_exchange_info_expired: bool = False
        self._binance_entry_paused: bool = False
        self._binance_meta_lock = threading.Lock()
        self._binance_funding_info_cache: dict[str, int] = {}
        self._binance_explicit_iv_raw: set[str] = set()
        self._binance_explicit_nxt_raw: set[str] = set()
        self._binance_oi_cache: dict[str, tuple[int, float]] = {}
        self._last_binance_oi_attempt_ts: dict[str, int] = {}
        self._binance_cooldown_lock = threading.Lock()
        self._binance_cooldown_until_ts: int = 0
        self._binance_poll_start_mono: float | None = None
        self._gate_specs: dict[str, InstrumentSpec] = {}
        self._gate_meta_lock = threading.Lock()
        self._detail_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._last_detail_attempt_ts: dict[str, int] = {}
        self._byb_explicit_iv_raw: set[str] = set()
        self._byb_explicit_nxt_raw: set[str] = set()
        self._observed_ns_state: dict[tuple[str, str], tuple[int, int]] = {}
        self._observed_ns_iv: dict[tuple[str, str], tuple[int, int]] = {}
        self._hl_oi_cap_cache: dict[str, frozenset[str]] = {}
        self.last_venue_errors: dict[str, str] = {}

    def bitget_instrument_specs(self) -> dict[str, InstrumentSpec]:
        """Return cached Bitget InstrumentSpec entries keyed by instrument_id."""
        with self._bitget_meta_lock:
            if self._bitget_entry_paused:
                return {
                    iid: replace(spec, close_only=True)
                    for iid, spec in self._bitget_specs.items()
                }
            return dict(self._bitget_specs)

    def binance_instrument_specs(self) -> dict[str, InstrumentSpec]:
        """Return cached Binance InstrumentSpec entries keyed by instrument_id."""
        with self._binance_meta_lock:
            if self._binance_entry_paused:
                return {
                    iid: replace(spec, close_only=True)
                    for iid, spec in self._binance_specs.items()
                }
            return dict(self._binance_specs)

    def gate_instrument_specs(self) -> dict[str, InstrumentSpec]:
        """Return cached Gate.io InstrumentSpec entries keyed by instrument_id."""
        with self._gate_meta_lock:
            return dict(self._gate_specs)

    def stale_metadata_venues(self) -> dict[str, str]:
        """Return mapping of venues currently paused due to stale/expired contract metadata."""
        stale: dict[str, str] = {}
        with self._bitget_meta_lock:
            if self._bitget_entry_paused:
                stale["BITGET"] = self._bitget_contracts_refresh_error or "contracts_metadata_expired"
        with self._binance_meta_lock:
            if self._binance_entry_paused:
                stale["BINANCE"] = self._binance_exchange_info_refresh_error or "exchange_info_metadata_expired"
        return stale

    def _request(
        self,
        url: str,
        body: dict | None = None,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> Any:
        if headers and self._http_accepts_headers:
            return self._http(url, body, headers=dict(headers))
        return self._http(url, body)

    def _binance_in_cooldown(self, now_s: int) -> int | None:
        with self._binance_cooldown_lock:
            if now_s < self._binance_cooldown_until_ts:
                return self._binance_cooldown_until_ts
            return None

    def _binance_receipt_ts(self, now_s: int, poll_start_mono: float | None = None) -> int:
        start_mono = self._binance_poll_start_mono if poll_start_mono is None else poll_start_mono
        if start_mono is None:
            return int(now_s)
        elapsed = float(self._monotonic()) - float(start_mono)
        return int(now_s) + max(0, int(math.ceil(elapsed)))

    def _record_binance_rate_limit(
        self,
        *,
        status_code: int | None,
        retry_after_secs: int,
        now_s: int,
        poll_start_mono: float | None = None,
    ) -> int:
        floor_s = 300 if status_code == 418 else 120
        wait_s = max(int(retry_after_secs), floor_s)
        receipt_ts = self._binance_receipt_ts(now_s, poll_start_mono=poll_start_mono)
        until_ts = receipt_ts + wait_s
        with self._binance_cooldown_lock:
            if until_ts > self._binance_cooldown_until_ts:
                self._binance_cooldown_until_ts = until_ts
            return self._binance_cooldown_until_ts

    def _binance_request(self, path_and_query: str, *, now_s: int) -> Any:
        until_ts = self._binance_in_cooldown(now_s)
        if until_ts is not None:
            raise _BinanceRateLimitError(f"rate_limit_cooldown_until:{until_ts}")
        try:
            payload = self._request(f"{self._binance_base}{path_and_query}", None)
        except urllib.error.HTTPError as exc:
            if exc.code in (418, 429):
                until_ts = self._record_binance_rate_limit(
                    status_code=int(exc.code),
                    retry_after_secs=_parse_retry_after_secs(exc),
                    now_s=now_s,
                )
                raise _BinanceRateLimitError(f"rate_limit_cooldown_until:{until_ts}") from None
            raise
        if isinstance(payload, dict) and payload.get("code") in (-1003, 418, 429):
            code_val = int(payload["code"])
            until_ts = self._record_binance_rate_limit(
                status_code=(code_val if code_val in (418, 429) else None),
                retry_after_secs=0,
                now_s=now_s,
            )
            raise _BinanceRateLimitError(f"rate_limit_cooldown_until:{until_ts}")
        return payload

    def _refresh_venue_metadata(self, now_s: int) -> None:
        if "OKX" in self.venues and (self._okx_inst_cache is None or now_s - self._okx_inst_ts >= 3600):
            try:
                self._okx_inst_cache = self._request(
                    f"{self._okx_base}/api/v5/public/instruments?instType=SWAP",
                    None,
                    headers=self._okx_headers,
                )
                self._okx_inst_ts = now_s
            except Exception:
                pass
        if "BYBIT" in self.venues and (not self._byb_iv_cache or now_s - self._byb_iv_ts >= 3600):
            try:
                res = self._request(f"{self._bybit_base}/v5/market/instruments-info?category=linear&limit=1000", None).get(
                    "result", {}
                )
                for d in res.get("list", []):
                    if d.get("fundingInterval"):
                        self._byb_iv_cache[str(d["symbol"])] = max(1, round(int(d["fundingInterval"]) / 60))
                self._byb_iv_ts = now_s
            except Exception:
                pass
        if "BITGET" in self.venues:
            with self._bitget_meta_lock:
                needs_refresh = self._bitget_contracts_cache is None or (now_s - self._bitget_contracts_ts) >= 3600
            if needs_refresh:
                try:
                    from .bitget_gateway import parse_bitget_contracts

                    contracts_payload = _validate_bitget_public_list_resp(
                        self._request(
                            f"{self._bitget_base}/api/v2/mix/market/contracts?productType=USDT-FUTURES",
                            None,
                            headers=self._bitget_headers,
                        ),
                        "contracts",
                    )
                    parsed = parse_bitget_contracts(contracts_payload)
                    with self._bitget_meta_lock:
                        self._bitget_contracts_cache = contracts_payload
                        self._bitget_contracts_ts = now_s
                        self._bitget_specs = {spec.instrument_id: spec for spec, _ in parsed.values()}
                        self._bitget_contracts_refresh_error = None
                        self._bitget_contracts_expired = False
                        self._bitget_entry_paused = False
                except Exception as exc:
                    with self._bitget_meta_lock:
                        self._bitget_contracts_refresh_error = f"contracts_refresh_failed:{type(exc).__name__}: {exc}"
                        if self._bitget_contracts_cache is not None and (now_s - self._bitget_contracts_ts) >= 3600:
                            self._bitget_contracts_expired = True
                            self._bitget_entry_paused = True
        if "BINANCE" in self.venues and self._binance_in_cooldown(now_s) is None:
            with self._binance_meta_lock:
                needs_refresh = (
                    self._binance_exchange_info_cache is None
                    or (now_s - self._binance_exchange_info_ts) >= 3600
                )
            if needs_refresh:
                try:
                    from .binance_public import parse_binance_exchange_info

                    ex_info_payload = _validate_binance_exchange_info_resp(
                        self._binance_request("/fapi/v1/exchangeInfo", now_s=now_s)
                    )
                    parsed = parse_binance_exchange_info(ex_info_payload)
                    with self._binance_meta_lock:
                        self._binance_exchange_info_cache = ex_info_payload
                        self._binance_exchange_info_ts = now_s
                        self._binance_specs = {spec.instrument_id: spec for spec, _ in parsed.values()}
                        self._binance_exchange_info_refresh_error = None
                        self._binance_exchange_info_expired = False
                        self._binance_entry_paused = False
                except Exception as exc:
                    with self._binance_meta_lock:
                        self._binance_exchange_info_refresh_error = (
                            f"exchange_info_refresh_failed:{type(exc).__name__}: {exc}"
                        )
                        if (
                            self._binance_exchange_info_cache is not None
                            and (now_s - self._binance_exchange_info_ts) >= 3600
                        ):
                            self._binance_exchange_info_expired = True
                            self._binance_entry_paused = True

    def _is_detail_fresh(self, venue: str, symbol: str, now_s: int) -> bool:
        cached = self._detail_cache.get((venue, symbol))
        return cached is not None and now_s - cached["fetched_ts"] < 300

    def _bybit_has_explicit_interval(self, leg: LegMarketInfo) -> bool:
        return (
            leg.raw_symbol in self._byb_explicit_iv_raw
            or leg.raw_symbol in self._byb_iv_cache
            or leg.interval_h != 8
        )

    def _binance_has_explicit_interval(self, leg: LegMarketInfo) -> bool:
        return (
            leg.raw_symbol in self._binance_explicit_iv_raw
            or leg.raw_symbol in self._binance_funding_info_cache
            or leg.interval_h != 8
        )

    @staticmethod
    def _advance_cached_settle_ts(cached_nxt: int, fetched_ts: int, iv_h: int) -> int:
        step_s = max(1, int(iv_h)) * HOUR
        if cached_nxt > 0:
            if fetched_ts <= 0 or cached_nxt > fetched_ts:
                return int(cached_nxt)
            steps_past = ((int(fetched_ts) - int(cached_nxt)) // step_s) + 1
            return int(cached_nxt) + steps_past * step_s
        return next_hourly_settle_ts(fetched_ts, max(1, int(iv_h))) if fetched_ts > 0 else 0

    def _apply_cached_detail(
        self,
        leg: LegMarketInfo,
        cached: Mapping[str, Any],
        *,
        okx_bulk_funding: Mapping[
            str,
            tuple[float | None, float | None, int | None, int | None] | tuple[float | None, int | None, int | None],
        ]
        | None = None,
    ) -> LegMarketInfo:
        r8, r24, iv = cached["r8"], cached["r24"], cached["iv"]
        cached_nxt = int(cached.get("next_settle_ts") or 0)
        nxt = cached_nxt or leg.next_settle_ts
        cur_rate = leg.current_rate_bps_h if leg.current_rate_bps_h is not None else cached.get("current_rate_bps_h")
        pred_rate = leg.predicted_rate_bps_h
        if leg.venue in ("HL", "LIGHTER"):
            iv = 1
            if leg.next_settle_ts > 0 and (leg.fetched_ts <= 0 or leg.next_settle_ts > leg.fetched_ts):
                nxt = leg.next_settle_ts
            elif leg.fetched_ts > 0 and nxt <= leg.fetched_ts:
                nxt = next_hourly_settle_ts(leg.fetched_ts, 1)
        elif leg.venue in ("BYBIT", "BINANCE"):
            cached_iv = max(1, int(iv))
            has_explicit_iv = (
                self._bybit_has_explicit_interval(leg)
                if leg.venue == "BYBIT"
                else self._binance_has_explicit_interval(leg)
            )
            explicit_nxt_set = (
                self._byb_explicit_nxt_raw
                if leg.venue == "BYBIT"
                else self._binance_explicit_nxt_raw
            )
            if has_explicit_iv:
                iv = max(1, int(leg.interval_h))
                if cached_iv != iv and leg.current_rate_bps_h is None:
                    cur_rate = None
            elif cached_iv != leg.interval_h:
                if leg.current_rate_bps_h is not None:
                    cur_rate = _norm_zero(leg.current_rate_bps_h * float(leg.interval_h) / float(cached_iv))
                if leg.predicted_rate_bps_h is not None:
                    pred_rate = _norm_zero(leg.predicted_rate_bps_h * float(leg.interval_h) / float(cached_iv))
            has_explicit_nxt = leg.raw_symbol in explicit_nxt_set
            if has_explicit_nxt and leg.next_settle_ts > 0 and (leg.fetched_ts <= 0 or leg.next_settle_ts > leg.fetched_ts):
                nxt = leg.next_settle_ts
            elif cached_nxt > 0 and cached_iv == max(1, int(iv)):
                nxt = self._advance_cached_settle_ts(cached_nxt, leg.fetched_ts, max(1, int(iv)))
            elif leg.next_settle_ts > 0 and (leg.fetched_ts <= 0 or leg.next_settle_ts > leg.fetched_ts):
                nxt = leg.next_settle_ts
            elif leg.fetched_ts > 0:
                nxt = next_hourly_settle_ts(leg.fetched_ts, max(1, int(iv)))
        elif leg.venue == "OKX":
            b_nxt: int | None = None
            cached_iv = max(1, int(iv))
            if okx_bulk_funding and leg.raw_symbol in okx_bulk_funding:
                b_raw_fr, b_raw_next_fr, b_live_iv, b_nxt = _unpack_okx_bulk_row(okx_bulk_funding[leg.raw_symbol])
                if b_live_iv is not None:
                    iv = b_live_iv
                if b_nxt is not None:
                    nxt = b_nxt
                if b_raw_fr is not None:
                    cur_rate = _norm_zero(b_raw_fr * 1e4 / max(1, iv))
                elif b_live_iv is not None and cached_iv != max(1, int(iv)):
                    cur_rate = None
                # Do not retain stale cached predicted_rate_bps_h when fresh OKX funding omits nextFundingRate.
                pred_rate = _norm_zero(b_raw_next_fr * 1e4 / max(1, iv)) if b_raw_next_fr is not None else None
            elif (
                pred_rate is None
                and cached_nxt > 0
                and leg.fetched_ts > 0
                and cached_nxt > leg.fetched_ts
                and cached_iv == max(1, int(iv))
            ):
                pred_rate = cached.get("predicted_rate_bps_h")
            if b_nxt is None and leg.fetched_ts > 0 and (nxt <= leg.fetched_ts or cached_iv != max(1, int(iv))):
                if cached_nxt > 0 and cached_iv == max(1, int(iv)):
                    nxt = self._advance_cached_settle_ts(cached_nxt, leg.fetched_ts, max(1, int(iv)))
                else:
                    nxt = next_hourly_settle_ts(leg.fetched_ts, max(1, int(iv)))
        elif leg.venue in ("BITGET", "GATE"):
            cached_iv = max(1, int(iv))
            if leg.interval_h > 0:
                iv = leg.interval_h
                if cached_iv != iv and leg.current_rate_bps_h is None:
                    cur_rate = None
            if leg.next_settle_ts > 0:
                nxt = leg.next_settle_ts
        return LegMarketInfo(
            **{
                **leg.__dict__,
                "r8_bps_h": r8,
                "r24_bps_h": r24,
                "current_rate_bps_h": cur_rate,
                "predicted_rate_bps_h": pred_rate,
                "interval_h": iv,
                "next_settle_ts": nxt,
                "prev_1h_price": cached.get("prev_1h_price", leg.prev_1h_price),
                "vol1h_usd": cached.get("vol1h_usd"),
            }
        )

    def _fetch_leg_detail_uncached(
        self,
        leg: LegMarketInfo,
        now_s: int,
        *,
        okx_bulk_funding: Mapping[
            str,
            tuple[float | None, float | None, int | None, int | None] | tuple[float | None, int | None, int | None],
        ]
        | None = None,
    ) -> tuple[LegMarketInfo, dict[str, Any]]:
        """Fetch trailing 24h settlements & latest 2h 1h-candles without mutating shared cache."""
        start_s = now_s - 28 * HOUR
        settle_events: list[tuple[int, float]] = []
        prev_1h: float | None = leg.prev_1h_price
        vol1h: float | None = leg.vol1h_usd
        nxt_settle = leg.next_settle_ts
        cur_rate_bps_h: float | None = leg.current_rate_bps_h
        pred_rate_bps_h: float | None = leg.predicted_rate_bps_h
        live_iv: int | None = None
        raw_fr: float | None = None
        raw_next_fr: float | None = None
        okx_fr_refreshed = False

        if leg.venue == "HL":
            live_iv = 1
            rows = self._request(
                self._hl_info_url,
                {"type": "fundingHistory", "coin": leg.raw_symbol, "startTime": start_s * 1000, "endTime": now_s * 1000},
            )
            if isinstance(rows, list):
                settle_events = [((int(r["time"]) // HOUR_MS) * HOUR, float(r["fundingRate"]) * 1e4) for r in rows]
            crows = self._request(
                self._hl_info_url,
                {
                    "type": "candleSnapshot",
                    "req": {
                        "coin": leg.raw_symbol,
                        "interval": "1h",
                        "startTime": (now_s - 3 * HOUR) * 1000,
                        "endTime": now_s * 1000,
                    },
                },
            )
            if isinstance(crows, list) and len(crows) >= 2:
                crows = sorted(crows, key=lambda r: int(r["t"]))
                prev_1h = float(crows[-2]["c"])
                vol1h = float(crows[-1]["v"]) * float(crows[-1]["c"])
            elif isinstance(crows, list) and len(crows) == 1:
                vol1h = float(crows[0]["v"]) * float(crows[0]["c"])

        elif leg.venue == "LIGHTER" and leg.market_id is not None:
            live_iv = 1
            fp = self._request(
                f"{self._lighter_base}/api/v1/fundings?market_id={leg.market_id}&resolution=1h&start_timestamp={start_s}&end_timestamp={now_s}&count_back=40",
                None,
            )
            for r in (fp.get("fundings", []) if isinstance(fp, dict) else []):
                val = abs(float(r["rate"])) * 1e2
                settle_events.append(((int(r["timestamp"]) // HOUR) * HOUR, val if r["direction"] == "long" else -val))
            cp = self._request(
                f"{self._lighter_base}/api/v1/candles?market_id={leg.market_id}&resolution=1h&start_timestamp={now_s - 3 * HOUR}&end_timestamp={now_s}&count_back=5&set_timestamp_to_end=false",
                None,
            )
            crows = sorted((cp.get("c", []) if isinstance(cp, dict) else []), key=lambda r: int(r["t"]))
            if crows:
                last_c = crows[-1]
                vol1h = float(last_c.get("V") or 0.0) or float(last_c.get("v") or 0.0) * float(last_c["c"])
                if len(crows) >= 2:
                    prev_1h = float(crows[-2]["c"])

        elif leg.venue == "OKX":
            q = urllib.parse.quote(leg.raw_symbol)
            bulk_row = okx_bulk_funding.get(leg.raw_symbol) if okx_bulk_funding else None
            if bulk_row is not None and bulk_row[0] is not None:
                raw_fr, raw_next_fr, live_iv, nxt_from_fr = _unpack_okx_bulk_row(bulk_row)
                okx_fr_refreshed = True
            else:
                fr_resp = self._request(
                    f"{self._okx_base}/api/v5/public/funding-rate?instId={q}",
                    None,
                    headers=self._okx_headers,
                )
                fr_cur = fr_resp.get("data", []) if isinstance(fr_resp, dict) else []
                if fr_cur:
                    raw_fr, raw_next_fr, live_iv, nxt_from_fr = _parse_okx_funding_row(fr_cur[0])
                    okx_fr_refreshed = True
                else:
                    raw_fr, raw_next_fr, live_iv, nxt_from_fr = (None, None, None, None)
            if nxt_from_fr is not None:
                nxt_settle = nxt_from_fr

            fh_resp = self._request(
                f"{self._okx_base}/api/v5/public/funding-rate-history?instId={q}&limit=30",
                None,
                headers=self._okx_headers,
            )
            fh = fh_resp.get("data", []) if isinstance(fh_resp, dict) else []
            for r in fh:
                ts = ((int(r["fundingTime"]) + 60_000) // HOUR_MS) * HOUR
                val = float(r.get("realizedRate") or r["fundingRate"]) * 1e4
                settle_events.append((ts, val))
            cd_resp = self._request(
                f"{self._okx_base}/api/v5/market/candles?instId={q}&bar=1H&limit=3",
                None,
                headers=self._okx_headers,
            )
            cd = cd_resp.get("data", []) if isinstance(cd_resp, dict) else []
            if cd:
                cd = sorted(cd, key=lambda r: int(r[0]))
                vol1h = float(cd[-1][7]) if len(cd[-1]) > 7 else float(cd[-1][5]) * float(cd[-1][4])
                if len(cd) >= 2:
                    prev_1h = float(cd[-2][4])

        elif leg.venue == "BYBIT":
            if self._bybit_has_explicit_interval(leg):
                live_iv = max(1, int(leg.interval_h))
            q = urllib.parse.quote(leg.raw_symbol)
            fh = (
                self._request(
                    f"{self._bybit_base}/v5/market/funding/history?category=linear&symbol={q}&limit=30",
                    None,
                )
                .get("result", {})
                .get("list", [])
            )
            for r in fh:
                ts = ((int(r["fundingRateTimestamp"]) + 60_000) // HOUR_MS) * HOUR
                settle_events.append((ts, float(r["fundingRate"]) * 1e4))
            cd = (
                self._request(
                    f"{self._bybit_base}/v5/market/kline?category=linear&symbol={q}&interval=60&limit=3",
                    None,
                )
                .get("result", {})
                .get("list", [])
            )
            if cd:
                cd = sorted(cd, key=lambda r: int(r[0]))
                vol1h = float(cd[-1][6])
                if len(cd) >= 2:
                    prev_1h = float(cd[-2][4])

        elif leg.venue == "BITGET":
            live_iv = leg.interval_h
            q = urllib.parse.quote(leg.raw_symbol)
            fh_resp = _validate_bitget_public_list_resp(
                self._request(
                    f"{self._bitget_base}/api/v2/mix/market/history-fund-rate?productType=USDT-FUTURES&symbol={q}&pageSize=30",
                    None,
                    headers=self._bitget_headers,
                ),
                "history-fund-rate",
            )
            for r in fh_resp["data"]:
                ts = ((int(r["fundingTime"]) + 60_000) // HOUR_MS) * HOUR
                settle_events.append((ts, float(r["fundingRate"]) * 1e4))
            cd_resp = _validate_bitget_public_list_resp(
                self._request(
                    f"{self._bitget_base}/api/v2/mix/market/candles?productType=USDT-FUTURES&symbol={q}&granularity=1H&limit=3",
                    None,
                    headers=self._bitget_headers,
                ),
                "candles",
            )
            cd = cd_resp["data"]
            if cd:
                cd = sorted(cd, key=lambda r: int(r[0]))
                vol1h = float(cd[-1][6]) if len(cd[-1]) > 6 else float(cd[-1][5]) * float(cd[-1][4])
                if len(cd) >= 2:
                    prev_1h = float(cd[-2][4])

        elif leg.venue == "BINANCE":
            if self._binance_has_explicit_interval(leg):
                live_iv = max(1, int(leg.interval_h))
            q = urllib.parse.quote(leg.raw_symbol, safe="")
            fh_rows = _validate_binance_list_resp(
                self._binance_request(
                    f"/fapi/v1/fundingRate?symbol={q}&startTime={start_s * 1000}&endTime={now_s * 1000}&limit=40",
                    now_s=now_s,
                ),
                "fundingRate",
            )
            for r in fh_rows:
                if not isinstance(r, dict):
                    continue
                ts = ((int(r["fundingTime"]) + 60_000) // HOUR_MS) * HOUR
                settle_events.append((ts, float(r["fundingRate"]) * 1e4))
            cd = _validate_binance_list_resp(
                self._binance_request(
                    f"/fapi/v1/klines?symbol={q}&interval=1h&limit=4",
                    now_s=now_s,
                ),
                "klines",
            )
            cd = [r for r in cd if isinstance(r, (list, tuple)) and len(r) >= 6]
            if cd:
                cd = sorted(cd, key=lambda r: int(r[0]))
                if now_s > 0 and any(len(r) > 6 and r[6] not in (None, "") for r in cd):
                    completed = [
                        r
                        for r in cd
                        if len(r) > 6 and r[6] not in (None, "") and int(r[6]) <= now_s * 1000
                    ]
                else:
                    completed = cd
                if completed:
                    vol1h = (
                        float(completed[-1][7])
                        if len(completed[-1]) > 7
                        else float(completed[-1][5]) * float(completed[-1][4])
                    )
                    prev_1h = (
                        float(completed[-2][4])
                        if len(completed) >= 2
                        else float(completed[-1][4])
                    )

        elif leg.venue == "GATE":
            live_iv = leg.interval_h
            q = urllib.parse.quote(leg.raw_symbol, safe="")
            fh_resp = _validate_gate_public_list_resp(
                self._request(
                    f"{self._gate_base}/funding_rate?contract={q}&limit=30",
                    None,
                    headers=self._gate_headers,
                ),
                "funding_rate",
            )
            for r in fh_resp:
                if not isinstance(r, dict):
                    continue
                ts = ((int(r["t"]) + 60) // HOUR) * HOUR
                settle_events.append((ts, float(r["r"]) * 1e4))
            cd_resp = _validate_gate_public_list_resp(
                self._request(
                    f"{self._gate_base}/candlesticks?contract={q}&interval=1h&limit=3",
                    None,
                    headers=self._gate_headers,
                ),
                "candlesticks",
            )
            cd = sorted((r for r in cd_resp if isinstance(r, dict)), key=lambda r: int(r["t"]))
            if cd:
                last_c = cd[-1]
                sum_v = _opt_nonneg_float(last_c.get("sum"))
                if sum_v is not None:
                    vol1h = sum_v
                else:
                    with self._gate_meta_lock:
                        spec = self._gate_specs.get(leg.instrument_id)
                    qm = float(spec.contract_multiplier) if spec is not None else 1.0
                    v_raw = _opt_nonneg_float(last_c.get("v"))
                    c_raw = _opt_nonneg_float(last_c.get("c"))
                    if v_raw is not None and c_raw is not None:
                        vol1h = v_raw * qm * c_raw
                if len(cd) >= 2:
                    prev_1h = float(cd[-2]["c"])

        r8, r24, iv = compute_trailing_rates(settle_events, now_s, live_iv or leg.interval_h)
        if live_iv is not None:
            iv = live_iv
        elif leg.venue in ("BYBIT", "BINANCE") and iv > 0 and iv != leg.interval_h:
            if cur_rate_bps_h is not None:
                cur_rate_bps_h = _norm_zero(cur_rate_bps_h * float(leg.interval_h) / float(iv))
            if pred_rate_bps_h is not None:
                pred_rate_bps_h = _norm_zero(pred_rate_bps_h * float(leg.interval_h) / float(iv))
            explicit_nxt_set = self._byb_explicit_nxt_raw if leg.venue == "BYBIT" else self._binance_explicit_nxt_raw
            if leg.raw_symbol not in explicit_nxt_set and now_s > 0:
                nxt_settle = next_hourly_settle_ts(now_s, iv)
        if leg.venue == "OKX":
            if raw_fr is not None:
                cur_rate_bps_h = _norm_zero(raw_fr * 1e4 / max(1, iv))
            if raw_next_fr is not None:
                pred_rate_bps_h = _norm_zero(raw_next_fr * 1e4 / max(1, iv))
            elif okx_fr_refreshed:
                pred_rate_bps_h = None
        sorted_settles = tuple(sorted({int(ts): float(val) for ts, val in settle_events}.items()))
        entry = {
            "fetched_ts": now_s,
            "r8": r8,
            "r24": r24,
            "current_rate_bps_h": cur_rate_bps_h,
            "predicted_rate_bps_h": pred_rate_bps_h,
            "iv": iv,
            "next_settle_ts": nxt_settle,
            "prev_1h_price": prev_1h,
            "vol1h_usd": vol1h,
            "settle_events": sorted_settles,
        }
        enriched = LegMarketInfo(
            **{
                **leg.__dict__,
                "r8_bps_h": r8,
                "r24_bps_h": r24,
                "current_rate_bps_h": cur_rate_bps_h,
                "predicted_rate_bps_h": pred_rate_bps_h,
                "interval_h": iv,
                "next_settle_ts": nxt_settle,
                "prev_1h_price": prev_1h,
                "vol1h_usd": vol1h,
            }
        )
        return enriched, entry

    def _fetch_leg_detail(
        self,
        leg: LegMarketInfo,
        now_s: int,
        *,
        okx_bulk_funding: Mapping[
            str,
            tuple[float | None, float | None, int | None, int | None] | tuple[float | None, int | None, int | None],
        ]
        | None = None,
    ) -> LegMarketInfo:
        """Fetch trailing 24h settlements & latest 2h 1h-candles for one overlapping leg."""
        key = (leg.venue, leg.symbol)
        if self._is_detail_fresh(leg.venue, leg.symbol, now_s):
            return self._apply_cached_detail(leg, self._detail_cache[key], okx_bulk_funding=okx_bulk_funding)
        enriched, entry = self._fetch_leg_detail_uncached(leg, now_s, okx_bulk_funding=okx_bulk_funding)
        self._detail_cache[key] = entry
        return enriched

    def recent_settlements(self, venue: str, symbol: str) -> tuple[tuple[int, float], ...]:
        """Return cached (settle_ts, rate_bps) history events for (venue, symbol)."""
        cached = self._detail_cache.get((venue.upper(), symbol.upper()))
        if not cached:
            return ()
        return tuple(cached.get("settle_events", ()))

    def _refresh_binance_oi(
        self,
        by_sym: dict[str, dict[str, LegMarketInfo]],
        *,
        ts: int,
        prio: set[str],
        min_24h_vol_usd: float,
        preferred_symbols: set[str] | frozenset[str] = frozenset(),
        watch: set[str] | frozenset[str] = frozenset(),
        watch_iids: set[str] | frozenset[str] = frozenset(),
        min_priority_carry_bps_h: float | None = None,
    ) -> None:
        for vmap in by_sym.values():
            leg = vmap.get("BINANCE")
            if leg is None:
                continue
            cached = self._binance_oi_cache.get(leg.raw_symbol)
            if cached is not None and 0 <= (ts - cached[0]) < self._binance_oi_ttl_secs:
                vmap["BINANCE"] = replace(
                    leg,
                    oi_usd=_opt_nonneg_float(cached[1] * leg.mark_price),
                )

        def _apply_rate_limit_stale_fallback() -> None:
            for vmap in by_sym.values():
                cur_leg = vmap.get("BINANCE")
                if cur_leg is None or cur_leg.oi_usd is not None:
                    continue
                cached = self._binance_oi_cache.get(cur_leg.raw_symbol)
                if cached is not None and 0 <= (ts - cached[0]) < 2 * self._binance_oi_ttl_secs:
                    vmap["BINANCE"] = replace(
                        cur_leg,
                        oi_usd=_opt_nonneg_float(cached[1] * cur_leg.mark_price),
                    )

        if self._binance_in_cooldown(ts) is not None:
            _apply_rate_limit_stale_fallback()
            return
        if self._max_binance_oi_refreshes <= 0:
            return

        if min_priority_carry_bps_h is not None:
            raw_min_carry = float(min_priority_carry_bps_h)
            eff_min_carry = (
                raw_min_carry
                if (math.isfinite(raw_min_carry) and raw_min_carry > 0.0)
                else self._min_binance_oi_priority_carry_bps_h
            )
        else:
            eff_min_carry = self._min_binance_oi_priority_carry_bps_h

        is_multi_venue = len(self.venues) >= 2
        cands: list[tuple[int, int, int, float, float, str, str]] = []
        for sym, vmap in by_sym.items():
            leg = vmap.get("BINANCE")
            if leg is None:
                continue
            is_prio = sym in prio
            is_watch = sym in watch or leg.instrument_id in watch_iids
            is_pref = sym in preferred_symbols
            if is_multi_venue:
                if len(vmap) < 2 and not is_prio:
                    continue
                if not (is_prio or is_watch or is_pref or leg.vol24_usd >= min_24h_vol_usd):
                    continue
                has_multi_vol, has_tier1_pair, tier1_diff, any_diff = (
                    _score_binance_oi_candidate(
                        vmap,
                        min_24h_vol_usd=min_24h_vol_usd,
                        min_carry_bps_h=eff_min_carry,
                    )
                    if len(vmap) >= 2
                    else (False, False, 0.0, 0.0)
                )
                if is_prio:
                    tier = 0
                    carry_diff = any_diff
                elif has_multi_vol and has_tier1_pair:
                    tier = 1
                    carry_diff = tier1_diff
                elif (has_multi_vol and any_diff >= eff_min_carry) or (is_watch and len(vmap) >= 2):
                    tier = 2
                    carry_diff = any_diff
                elif has_multi_vol or (is_pref and leg.vol24_usd >= min_24h_vol_usd):
                    tier = 3
                    carry_diff = any_diff
                else:
                    tier = 4
                    carry_diff = any_diff
            else:
                if not (is_prio or is_watch or leg.vol24_usd >= min_24h_vol_usd):
                    continue
                carry_diff = 0.0
                tier = 0 if is_prio else (2 if is_watch else 4)

            cached = self._binance_oi_cache.get(leg.raw_symbol)
            eff_ttl = self._binance_oi_priority_ttl_secs if tier <= 2 else self._binance_oi_ttl_secs
            if cached is not None and 0 <= (ts - cached[0]) < eff_ttl:
                continue
            hard_valid = cached is not None and 0 <= (ts - cached[0]) < self._binance_oi_ttl_secs
            group = (1 if hard_valid else 0) if tier <= 2 else 2
            last_att = self._last_binance_oi_attempt_ts.get(sym, -1)
            cands.append((group, tier, last_att, -carry_diff, -leg.vol24_usd, sym, leg.raw_symbol))

        if not cands:
            return
        cands.sort()
        targets = [(sym, raw_sym) for *_, sym, raw_sym in cands[: self._max_binance_oi_refreshes]]

        rate_limited = threading.Event()

        def _fetch_one(sym: str, raw_sym: str) -> tuple[str, str, float | None, bool, bool]:
            if rate_limited.is_set() or self._binance_in_cooldown(ts) is not None:
                return sym, raw_sym, None, False, False
            q = urllib.parse.quote(raw_sym, safe="")
            try:
                payload = self._binance_request(f"/fapi/v1/openInterest?symbol={q}", now_s=ts)
            except _BinanceRateLimitError:
                rate_limited.set()
                return sym, raw_sym, None, True, True
            except Exception:
                return sym, raw_sym, None, False, True
            if not isinstance(payload, dict):
                return sym, raw_sym, None, False, True
            oi_base = _opt_nonneg_float(payload.get("openInterest"))
            return sym, raw_sym, oi_base, False, True

        results: list[tuple[str, str, float | None, bool, bool]] = []
        if len(targets) <= 1 or self._detail_max_workers <= 1:
            for sym, raw_sym in targets:
                res = _fetch_one(sym, raw_sym)
                results.append(res)
                if res[3]:
                    break
        else:
            workers = min(self._detail_max_workers, len(targets))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="carry-bn-oi") as pool:
                futs = [pool.submit(_fetch_one, sym, raw_sym) for sym, raw_sym in targets]
                for fut in futs:
                    try:
                        results.append(fut.result())
                    except Exception:
                        pass

        for sym, raw_sym, oi_base, is_rl, attempted in results:
            if attempted and not is_rl:
                self._last_binance_oi_attempt_ts[sym] = ts
            if oi_base is not None:
                self._binance_oi_cache[raw_sym] = (ts, oi_base)
                cur_leg = by_sym.get(sym, {}).get("BINANCE")
                if cur_leg is not None:
                    by_sym[sym]["BINANCE"] = replace(
                        cur_leg,
                        oi_usd=_opt_nonneg_float(oi_base * cur_leg.mark_price),
                    )
        if rate_limited.is_set() or any(is_rl for _, _, _, is_rl, _ in results):
            _apply_rate_limit_stale_fallback()

    def _fetch_hl_oi_cap(self, *, is_xyz: bool) -> frozenset[str] | None:
        """Fetch Hyperliquid perpsAtOpenInterestCap with cache fallback; cold-cache failures return None."""
        dex_key = "xyz" if is_xyz else ""
        body: dict[str, Any] = {"type": "perpsAtOpenInterestCap"}
        if is_xyz:
            body["dex"] = "xyz"
        try:
            raw = self._request(self._hl_info_url, body)
            parsed = parse_hl_oi_cap_symbols(raw, is_xyz=is_xyz)
            if parsed is not None:
                self._hl_oi_cap_cache[dex_key] = parsed
                return parsed
        except Exception:
            pass
        return self._hl_oi_cap_cache.get(dex_key)

    def _reconcile_observed_settle_intervals(
        self,
        by_sym: dict[str, dict[str, LegMarketInfo]],
        *,
        ts: int,
        explicit_nxt_by_venue: Mapping[str, set[str]],
        live_iv_by_venue: Mapping[str, set[str]],
        okx_bulk_fr: dict[str, tuple[float | None, float | None, int | None, int | None]],
    ) -> None:
        """Reconcile leg interval_h & hourly rates against consecutive explicit next_settle_ts transitions."""
        if ts <= 0:
            return
        for vmap in by_sym.values():
            for venue in ("BYBIT", "OKX", "BINANCE", "BITGET", "GATE"):
                leg = vmap.get(venue)
                if (
                    leg is None
                    or leg.raw_symbol not in explicit_nxt_by_venue.get(venue, ())
                    or leg.next_settle_ts <= 0
                ):
                    continue
                key = (venue, leg.raw_symbol)
                cur_ns = int(leg.next_settle_ts)
                has_live_iv = leg.raw_symbol in live_iv_by_venue.get(venue, ())
                prev_state = self._observed_ns_state.get(key)
                override_iv: int | None = None

                if prev_state is not None:
                    prev_ns, prev_iv = prev_state
                    if prev_ns > 0 and prev_ns <= ts < prev_ns + HOUR and cur_ns > ts and cur_ns > prev_ns:
                        diff_s = cur_ns - prev_ns
                        if diff_s % HOUR == 0 and (obs_iv := diff_s // HOUR) in _VALID_INTERVALS_H:
                            is_lengthening_transition = (
                                has_live_iv
                                and leg.interval_h > prev_iv
                                and obs_iv < leg.interval_h
                                and (cur_ns % (leg.interval_h * HOUR) == 0)
                            )
                            if not is_lengthening_transition:
                                if obs_iv != leg.interval_h:
                                    self._observed_ns_iv[key] = (obs_iv, cur_ns)
                                    override_iv = obs_iv
                                else:
                                    self._observed_ns_iv.pop(key, None)
                            else:
                                self._observed_ns_iv.pop(key, None)
                    elif prev_ns > 0 and ts < cur_ns < prev_ns and (cur_ns % HOUR) == 0:
                        if (cur_ns // HOUR) % max(1, leg.interval_h) != 0:
                            rem_h = max(1, int(math.ceil((cur_ns - ts) / HOUR)))
                            cands = [
                                h
                                for h in _VALID_INTERVALS_H
                                if rem_h <= h < leg.interval_h and ((cur_ns // HOUR) % h) == 0
                            ]
                            if cands:
                                inferred_iv = max(cands)
                                self._observed_ns_iv[key] = (inferred_iv, cur_ns)
                                override_iv = inferred_iv
                    elif ts >= prev_ns + HOUR and cur_ns > prev_ns:
                        saved = self._observed_ns_iv.get(key)
                        if saved is not None and saved[1] != cur_ns:
                            self._observed_ns_iv.pop(key, None)

                if override_iv is None:
                    saved = self._observed_ns_iv.get(key)
                    if saved is not None:
                        saved_iv, anchor_ns = saved
                        if cur_ns == anchor_ns:
                            if saved_iv != leg.interval_h:
                                override_iv = saved_iv
                        elif cur_ns > anchor_ns:
                            self._observed_ns_iv.pop(key, None)

                if override_iv is not None and override_iv != leg.interval_h:
                    scale = float(leg.interval_h) / float(override_iv)
                    new_cr = _norm_zero(leg.current_rate_bps_h * scale) if leg.current_rate_bps_h is not None else None
                    new_pr = _norm_zero(leg.predicted_rate_bps_h * scale) if leg.predicted_rate_bps_h is not None else None
                    leg = replace(
                        leg,
                        interval_h=override_iv,
                        current_rate_bps_h=new_cr,
                        predicted_rate_bps_h=new_pr,
                    )
                    vmap[venue] = leg
                    if venue == "BYBIT":
                        self._byb_iv_cache[leg.raw_symbol] = override_iv
                        self._byb_explicit_iv_raw.add(leg.raw_symbol)
                    elif venue == "BINANCE":
                        self._binance_funding_info_cache[leg.raw_symbol] = override_iv
                        self._binance_explicit_iv_raw.add(leg.raw_symbol)
                    elif venue == "OKX" and leg.raw_symbol in okx_bulk_fr:
                        b_raw_fr, b_raw_next_fr, _b_iv, b_nxt = _unpack_okx_bulk_row(okx_bulk_fr[leg.raw_symbol])
                        okx_bulk_fr[leg.raw_symbol] = (b_raw_fr, b_raw_next_fr, override_iv, b_nxt)

                if cur_ns > ts:
                    self._observed_ns_state[key] = (cur_ns, leg.interval_h)
                elif key not in self._observed_ns_state and 0 <= (ts - cur_ns) < HOUR:
                    self._observed_ns_state[key] = (cur_ns, leg.interval_h)

    def poll_snapshot(
        self,
        *,
        now_s: int | None = None,
        priority_symbols: set[str] | None = None,
        watch_symbols: set[str] | frozenset[str] | None = None,
        watch_instrument_ids: set[str] | frozenset[str] | None = None,
        min_24h_vol_usd: float = 500_000.0,
        include_details: bool = True,
        min_priority_carry_bps_h: float | None = None,
    ) -> dict[str, dict[str, LegMarketInfo]]:
        """Poll bulk snapshots across all configured venues and enrich active overlapping legs."""
        ts = int(time.time()) if now_s is None else now_s
        prev_poll_start_mono = self._binance_poll_start_mono
        self._binance_poll_start_mono = float(self._monotonic())
        try:
            return self._poll_snapshot_inner(
                ts=ts,
                priority_symbols=priority_symbols,
                watch_symbols=watch_symbols,
                watch_instrument_ids=watch_instrument_ids,
                min_24h_vol_usd=min_24h_vol_usd,
                include_details=include_details,
                min_priority_carry_bps_h=min_priority_carry_bps_h,
            )
        finally:
            self._binance_poll_start_mono = prev_poll_start_mono

    def _poll_snapshot_inner(
        self,
        *,
        ts: int,
        priority_symbols: set[str] | None,
        watch_symbols: set[str] | frozenset[str] | None = None,
        watch_instrument_ids: set[str] | frozenset[str] | None = None,
        min_24h_vol_usd: float,
        include_details: bool,
        min_priority_carry_bps_h: float | None = None,
    ) -> dict[str, dict[str, LegMarketInfo]]:
        self._refresh_venue_metadata(ts)
        prio = {s.upper() for s in (priority_symbols or set())}
        watch = {s.upper() for s in (watch_symbols or ())}
        watch_iids = {str(iid).strip().upper() for iid in (watch_instrument_ids or ())}

        by_sym: dict[str, dict[str, LegMarketInfo]] = {}
        succeeded_venues: list[str] = []
        venue_errors: dict[str, str] = {}

        def _merge(legs: dict[str, LegMarketInfo]) -> None:
            for sym, leg in legs.items():
                by_sym.setdefault(sym, {})[leg.venue] = leg

        if "HL" in self.venues:
            hl_ok = False
            hl_errs: list[str] = []
            try:
                hl_main_payload = self._request(self._hl_info_url, {"type": "metaAndAssetCtxs"})
                hl_main_cap = self._fetch_hl_oi_cap(is_xyz=False)
                _merge(
                    parse_hl_meta_and_ctxs(
                        hl_main_payload,
                        is_xyz=False,
                        now_s=ts,
                        oi_cap_coins=hl_main_cap,
                        oi_cap_unknown=(hl_main_cap is None),
                    )
                )
                hl_ok = True
            except Exception as exc:
                hl_errs.append(f"{type(exc).__name__}: {exc}")
            if self.environment == "mainnet":
                try:
                    hl_xyz_payload = self._request(self._hl_info_url, {"type": "metaAndAssetCtxs", "dex": "xyz"})
                    hl_xyz_cap = self._fetch_hl_oi_cap(is_xyz=True)
                    _merge(
                        parse_hl_meta_and_ctxs(
                            hl_xyz_payload,
                            is_xyz=True,
                            now_s=ts,
                            oi_cap_coins=hl_xyz_cap,
                            oi_cap_unknown=(hl_xyz_cap is None),
                        )
                    )
                    hl_ok = True
                except Exception as exc:
                    hl_errs.append(f"xyz:{type(exc).__name__}: {exc}")
            if hl_ok:
                succeeded_venues.append("HL")
            elif hl_errs:
                venue_errors["HL"] = "; ".join(hl_errs)
        if "LIGHTER" in self.venues:
            try:
                det = self._request(f"{self._lighter_base}/api/v1/orderBookDetails", None)
                fr = self._request(f"{self._lighter_base}/api/v1/funding-rates", None)
                _merge(parse_lighter_snapshots(det, fr, now_s=ts))
                succeeded_venues.append("LIGHTER")
            except Exception as exc:
                venue_errors["LIGHTER"] = f"{type(exc).__name__}: {exc}"
        byb_explicit_nxt: set[str] = set()
        byb_ticker_iv: dict[str, int] = {}
        if "BYBIT" in self.venues:
            try:
                tk = self._request(f"{self._bybit_base}/v5/market/tickers?category=linear", None)
                byb_explicit_iv: set[str] = set()
                _merge(
                    parse_bybit_tickers(
                        tk,
                        self._byb_iv_cache,
                        now_s=ts,
                        explicit_iv_out=byb_explicit_iv,
                        explicit_nxt_out=byb_explicit_nxt,
                        ticker_iv_out=byb_ticker_iv,
                    )
                )
                self._byb_iv_cache.update(byb_ticker_iv)
                self._byb_explicit_iv_raw = byb_explicit_iv
                self._byb_explicit_nxt_raw = byb_explicit_nxt
                succeeded_venues.append("BYBIT")
            except Exception as exc:
                venue_errors["BYBIT"] = f"{type(exc).__name__}: {exc}"
        okx_bulk_fr: dict[str, tuple[float | None, float | None, int | None, int | None]] = {}
        if "OKX" in self.venues:
            try:
                tk = self._request(
                    f"{self._okx_base}/api/v5/market/tickers?instType=SWAP",
                    None,
                    headers=self._okx_headers,
                )
                fr_payload = None
                try:
                    fr_payload = self._request(
                        f"{self._okx_base}/api/v5/public/funding-rate?instId=ANY",
                        None,
                        headers=self._okx_headers,
                    )
                except Exception:
                    fr_payload = None
                if isinstance(fr_payload, dict):
                    for row in (fr_payload.get("data") or []):
                        if isinstance(row, dict) and row.get("instId"):
                            parsed = _parse_okx_funding_row(row)
                            if any(val is not None for val in parsed):
                                okx_bulk_fr[str(row["instId"])] = parsed
                oi_payload = None
                try:
                    oi_payload = self._request(
                        f"{self._okx_base}/api/v5/public/open-interest?instType=SWAP",
                        None,
                        headers=self._okx_headers,
                    )
                except Exception:
                    oi_payload = None
                mark_payload = None
                try:
                    mark_payload = self._request(
                        f"{self._okx_base}/api/v5/public/mark-price?instType=SWAP",
                        None,
                        headers=self._okx_headers,
                    )
                except Exception:
                    mark_payload = None
                index_payload = None
                try:
                    index_payload = self._request(
                        f"{self._okx_base}/api/v5/market/index-tickers?quoteCcy=USDT",
                        None,
                        headers=self._okx_headers,
                    )
                except Exception:
                    index_payload = None
                _merge(
                    parse_okx_tickers(
                        self._okx_inst_cache,
                        tk,
                        fr_payload,
                        now_s=ts,
                        oi_payload=oi_payload,
                        mark_payload=mark_payload,
                        index_payload=index_payload,
                    )
                )
                succeeded_venues.append("OKX")
            except Exception as exc:
                venue_errors["OKX"] = f"{type(exc).__name__}: {exc}"
        bg_explicit_iv: set[str] = set()
        bg_explicit_nxt: set[str] = set()
        if "BITGET" in self.venues:
            try:
                with self._bitget_meta_lock:
                    contracts_payload = self._bitget_contracts_cache
                    contracts_expired = (
                        contracts_payload is not None
                        and self._bitget_contracts_expired
                        and (ts - self._bitget_contracts_ts) >= 3600
                        and self._bitget_contracts_refresh_error is not None
                    )
                    contracts_err = self._bitget_contracts_refresh_error
                if contracts_payload is None:
                    from .bitget_gateway import parse_bitget_contracts

                    contracts_payload = _validate_bitget_public_list_resp(
                        self._request(
                            f"{self._bitget_base}/api/v2/mix/market/contracts?productType=USDT-FUTURES",
                            None,
                            headers=self._bitget_headers,
                        ),
                        "contracts",
                    )
                    parsed = parse_bitget_contracts(contracts_payload)
                    with self._bitget_meta_lock:
                        self._bitget_contracts_cache = contracts_payload
                        self._bitget_contracts_ts = ts
                        self._bitget_specs = {spec.instrument_id: spec for spec, _ in parsed.values()}
                        self._bitget_contracts_refresh_error = None
                        self._bitget_contracts_expired = False
                        self._bitget_entry_paused = False
                    contracts_expired = False
                    contracts_err = None
                tk = _validate_bitget_public_list_resp(
                    self._request(
                        f"{self._bitget_base}/api/v2/mix/market/tickers?productType=USDT-FUTURES",
                        None,
                        headers=self._bitget_headers,
                    ),
                    "tickers",
                )
                fr_payload = _validate_bitget_public_list_resp(
                    self._request(
                        f"{self._bitget_base}/api/v2/mix/market/current-fund-rate?productType=USDT-FUTURES",
                        None,
                        headers=self._bitget_headers,
                    ),
                    "current-fund-rate",
                )
                bg_legs = parse_bitget_tickers(
                    contracts_payload,
                    tk,
                    fr_payload,
                    now_s=ts,
                    close_only_symbols=prio,
                    explicit_iv_out=bg_explicit_iv,
                    explicit_nxt_out=bg_explicit_nxt,
                )
                if contracts_expired:
                    venue_errors["BITGET"] = contracts_err or "contracts_metadata_expired"
                    bg_legs = {sym: leg for sym, leg in bg_legs.items() if sym in prio}
                    if bg_legs:
                        _merge(bg_legs)
                        succeeded_venues.append("BITGET")
                else:
                    _merge(bg_legs)
                    succeeded_venues.append("BITGET")
            except Exception as exc:
                venue_errors["BITGET"] = f"{type(exc).__name__}: {exc}"
        bn_explicit_nxt: set[str] = set()
        bn_info_iv: dict[str, int] = {}
        if "BINANCE" in self.venues:
            cooldown_until = self._binance_in_cooldown(ts)
            if cooldown_until is not None:
                venue_errors["BINANCE"] = f"rate_limit_cooldown_until:{cooldown_until}"
            else:
                try:
                    with self._binance_meta_lock:
                        ex_info_payload = self._binance_exchange_info_cache
                        ex_info_expired = (
                            ex_info_payload is not None
                            and self._binance_exchange_info_expired
                            and (ts - self._binance_exchange_info_ts) >= 3600
                            and self._binance_exchange_info_refresh_error is not None
                        )
                        ex_info_err = self._binance_exchange_info_refresh_error
                    if ex_info_payload is None:
                        from .binance_public import parse_binance_exchange_info

                        ex_info_payload = _validate_binance_exchange_info_resp(
                            self._binance_request("/fapi/v1/exchangeInfo", now_s=ts)
                        )
                        parsed = parse_binance_exchange_info(ex_info_payload)
                        with self._binance_meta_lock:
                            self._binance_exchange_info_cache = ex_info_payload
                            self._binance_exchange_info_ts = ts
                            self._binance_specs = {spec.instrument_id: spec for spec, _ in parsed.values()}
                            self._binance_exchange_info_refresh_error = None
                            self._binance_exchange_info_expired = False
                            self._binance_entry_paused = False
                        ex_info_expired = False
                        ex_info_err = None
                    t24 = _validate_binance_list_resp(
                        self._binance_request("/fapi/v1/ticker/24hr", now_s=ts),
                        "ticker/24hr",
                    )
                    bt = _validate_binance_list_resp(
                        self._binance_request("/fapi/v1/ticker/bookTicker", now_s=ts),
                        "ticker/bookTicker",
                    )
                    pi = _validate_binance_list_resp(
                        self._binance_request("/fapi/v1/premiumIndex", now_s=ts),
                        "premiumIndex",
                    )
                    fi_payload: Any = None
                    try:
                        fi_payload = _validate_binance_list_resp(
                            self._binance_request("/fapi/v1/fundingInfo", now_s=ts),
                            "fundingInfo",
                        )
                    except _BinanceRateLimitError:
                        raise
                    except Exception:
                        fi_payload = None
                    bn_explicit_iv: set[str] = set()
                    bn_legs = parse_binance_snapshots(
                        ex_info_payload,
                        t24,
                        bt,
                        pi,
                        fi_payload,
                        now_s=ts,
                        intervals_by_raw=(None if fi_payload is not None else self._binance_funding_info_cache),
                        explicit_iv_out=bn_explicit_iv,
                        explicit_nxt_out=bn_explicit_nxt,
                        info_iv_out=bn_info_iv,
                    )
                    if fi_payload is not None:
                        removed_raw = set(self._binance_funding_info_cache) - set(bn_info_iv)
                        self._binance_funding_info_cache = dict(bn_info_iv)
                        for raw_s in removed_raw:
                            sym_key = raw_s[:-4] if raw_s.endswith("USDT") else raw_s
                            self._detail_cache.pop(("BINANCE", sym_key), None)
                    self._binance_explicit_iv_raw = bn_explicit_iv
                    self._binance_explicit_nxt_raw = bn_explicit_nxt
                    if ex_info_expired:
                        venue_errors["BINANCE"] = ex_info_err or "exchange_info_metadata_expired"
                        bn_legs = {sym: leg for sym, leg in bn_legs.items() if sym in prio}
                        if bn_legs:
                            _merge(bn_legs)
                            succeeded_venues.append("BINANCE")
                    else:
                        _merge(bn_legs)
                        succeeded_venues.append("BINANCE")
                except _BinanceRateLimitError as exc:
                    venue_errors["BINANCE"] = str(exc)
                except Exception as exc:
                    venue_errors["BINANCE"] = f"{type(exc).__name__}: {exc}"
        gate_explicit_nxt: set[str] = set()
        if "GATE" in self.venues:
            try:
                from .gate_feed import parse_gate_contracts

                gate_contracts = _validate_gate_public_list_resp(
                    self._request(
                        f"{self._gate_base}/contracts",
                        None,
                        headers=self._gate_headers,
                    ),
                    "contracts",
                )
                gate_tickers = _validate_gate_public_list_resp(
                    self._request(
                        f"{self._gate_base}/tickers",
                        None,
                        headers=self._gate_headers,
                    ),
                    "tickers",
                )
                parsed_gate = parse_gate_contracts(gate_contracts)
                with self._gate_meta_lock:
                    self._gate_specs = {spec.instrument_id: spec for spec, _ in parsed_gate.values()}
                gate_legs = parse_gate_tickers(
                    gate_contracts,
                    gate_tickers,
                    now_s=ts,
                    close_only_symbols=prio,
                    explicit_nxt_out=gate_explicit_nxt,
                )
                _merge(gate_legs)
                succeeded_venues.append("GATE")
            except Exception as exc:
                venue_errors["GATE"] = f"{type(exc).__name__}: {exc}"

        self.last_venue_errors = dict(venue_errors)
        if self.venues and not succeeded_venues:
            details = "; ".join(f"{v}={err}" for v, err in sorted(venue_errors.items()))
            raise SlowPollError(f"all configured venues failed slow poll ({details})")

        self._reconcile_observed_settle_intervals(
            by_sym,
            ts=ts,
            explicit_nxt_by_venue={
                "BYBIT": byb_explicit_nxt,
                "BINANCE": bn_explicit_nxt,
                "OKX": {raw for raw, row in okx_bulk_fr.items() if row[3] is not None},
                "BITGET": bg_explicit_nxt,
                "GATE": gate_explicit_nxt,
            },
            live_iv_by_venue={
                "BYBIT": set(byb_ticker_iv.keys()),
                "BINANCE": set(bn_info_iv.keys()),
                "OKX": {raw for raw, row in okx_bulk_fr.items() if row[2] is not None},
                "BITGET": bg_explicit_iv,
                "GATE": {leg.raw_symbol for vmap in by_sym.values() if (leg := vmap.get("GATE")) is not None},
            },
            okx_bulk_fr=okx_bulk_fr,
        )

        if not include_details:
            if "BINANCE" in succeeded_venues:
                self._refresh_binance_oi(
                    by_sym,
                    ts=ts,
                    prio=prio,
                    min_24h_vol_usd=min_24h_vol_usd,
                    watch=watch,
                    watch_iids=watch_iids,
                    min_priority_carry_bps_h=min_priority_carry_bps_h,
                )
            return by_sym

        # Filter to overlapping multi-venue symbols that meet base liquidity (or are priority/open)
        fresh_syms: list[str] = []
        refresh_cands: list[tuple[bool, int, float, str]] = []
        for sym, vmap in by_sym.items():
            if len(vmap) < 2:
                continue
            elig_venues = [v for v, leg in vmap.items() if leg.vol24_usd >= min_24h_vol_usd or sym in prio]
            if sym in prio or len(elig_venues) >= 2:
                if elig_venues and all(self._is_detail_fresh(v, sym, ts) for v in elig_venues):
                    fresh_syms.append(sym)
                    continue
                # Score prioritization by oldest refresh attempt (anti-starvation), then max current rate diff
                rates = [leg.current_rate_bps_h for leg in vmap.values() if leg.current_rate_bps_h is not None]
                spread = (max(rates) - min(rates)) if len(rates) >= 2 else 0.0
                last_attempt = self._last_detail_attempt_ts.get(sym, -1)
                refresh_cands.append((sym in prio, last_attempt, spread, sym))

        for sym in fresh_syms:
            vmap = by_sym[sym]
            for v, leg in list(vmap.items()):
                if leg.vol24_usd < min_24h_vol_usd and sym not in prio:
                    continue
                cached = self._detail_cache.get((v, sym))
                if cached is not None:
                    vmap[v] = self._apply_cached_detail(leg, cached, okx_bulk_funding=okx_bulk_fr)

        refresh_cands.sort(key=lambda x: (not x[0], x[1], -x[2], x[3]))
        selected = [s for _, _, _, s in refresh_cands[: self._max_detail_refreshes]]
        detail_tasks: list[tuple[str, str, LegMarketInfo]] = []
        for sym in selected:
            self._last_detail_attempt_ts[sym] = ts
            vmap = by_sym[sym]
            for v, leg in list(vmap.items()):
                if leg.vol24_usd < min_24h_vol_usd and sym not in prio:
                    continue
                if self._is_detail_fresh(v, sym, ts):
                    vmap[v] = self._apply_cached_detail(leg, self._detail_cache[(v, sym)], okx_bulk_funding=okx_bulk_fr)
                else:
                    detail_tasks.append((sym, v, leg))

        if len(detail_tasks) <= 1 or self._detail_max_workers <= 1:
            for sym, v, leg in detail_tasks:
                try:
                    enriched, entry = self._fetch_leg_detail_uncached(leg, ts, okx_bulk_funding=okx_bulk_fr)
                    self._detail_cache[(v, sym)] = entry
                    by_sym[sym][v] = enriched
                except Exception:
                    pass
        else:
            workers = min(self._detail_max_workers, len(detail_tasks))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="carry-detail") as pool:
                futures = [
                    (
                        sym,
                        v,
                        pool.submit(self._fetch_leg_detail_uncached, leg, ts, okx_bulk_funding=okx_bulk_fr),
                    )
                    for sym, v, leg in detail_tasks
                ]
                for sym, v, fut in futures:
                    try:
                        enriched, entry = fut.result()
                        self._detail_cache[(v, sym)] = entry
                        by_sym[sym][v] = enriched
                    except Exception:
                        pass

        if "BINANCE" in succeeded_venues:
            self._refresh_binance_oi(
                by_sym,
                ts=ts,
                prio=prio,
                min_24h_vol_usd=min_24h_vol_usd,
                preferred_symbols=set(selected),
                watch=watch,
                watch_iids=watch_iids,
                min_priority_carry_bps_h=min_priority_carry_bps_h,
            )

        return by_sym
