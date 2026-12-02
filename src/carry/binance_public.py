"""Zero-key Binance USDT-M Futures symbol and exchangeInfo contract parser helpers."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from .signal import InstrumentSpec

BINANCE_REST_BASE = "https://fapi.binance.com"
BINANCE_TESTNET_REST_BASE = "https://testnet.binancefuture.com"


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
