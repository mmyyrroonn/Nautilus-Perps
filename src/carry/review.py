"""Read-only SQLite ledger inspection, live MTM, attribution, and net PnL review CLI."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import gzip
import json
import math
from pathlib import Path
import sqlite3
import sys
from typing import Any, Mapping
import zlib

from .config import CarryConfigError, CarryPlan, load_carry_plan

_MAKER_ROLES = frozenset({"MAKER_OPEN", "MAKER_CLOSE"})
_OPENING_ROLES = frozenset(
    {"MAKER_OPEN", "HEDGE_OPEN", "HEDGE_OPEN_MARKET_FALLBACK", "TAKER_OPEN", "TAKER_OPEN_MARKET_FALLBACK"}
)
_CLOSING_ROLES = frozenset(
    {
        "MAKER_CLOSE",
        "HEDGE_CLOSE",
        "HEDGE_CLOSE_MARKET_FALLBACK",
        "TAKER_CLOSE",
        "TAKER_CLOSE_MARKET_FALLBACK",
        "EMERGENCY_CLOSE_LONG",
        "EMERGENCY_CLOSE_SHORT",
    }
)
_ZERO_FILL_ABORT_PREFIXES = ("entry_aborted", "entry_maker_timeout", "shutdown_aborted")
_PNL_QUANT = Decimal("0.0001")
_DEFAULT_RECORDED_QUOTE_MAX_AGE_SECS = 300


def _q4(val: Decimal) -> Decimal:
    return val.quantize(_PNL_QUANT)


def _safe_pos_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if (math.isfinite(val) and val > 0.0) else None


def _safe_dec(raw: Any, default: Decimal = Decimal("0")) -> Decimal:
    if raw is None or isinstance(raw, bool):
        return default
    try:
        val = Decimal(str(raw))
        return val if val.is_finite() else default
    except Exception:
        return default


def _open_readonly_sqlite(path: Path) -> sqlite3.Connection:
    resolved = Path(path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"state database not found: {resolved}")
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _estimate_position_order_fees(
    orders: list[sqlite3.Row],
    *,
    has_order_fee_col: bool,
    maker_fees: Mapping[str, Decimal] | None,
    taker_fees: Mapping[str, Decimal] | None,
) -> Decimal | None:
    total = Decimal("0")
    used_any = False
    for row in orders:
        filled = Decimal(str(row["filled_base_qty"]))
        if filled <= 0:
            continue
        raw_fee = row["fee_usd"] if has_order_fee_col else None
        if raw_fee is not None and str(raw_fee).strip() != "":
            total += max(Decimal("0"), Decimal(str(raw_fee)))
            used_any = True
        elif maker_fees is not None and taker_fees is not None and row["price"] is not None:
            px = Decimal(str(row["price"]))
            venue = str(row["venue"])
            role = str(row["role"])
            bps = maker_fees.get(venue, Decimal("0")) if role in _MAKER_ROLES else taker_fees.get(venue, Decimal("0"))
            total += (filled * px * bps) / Decimal("10000")
            used_any = True
    if not used_any:
        return None
    return _q4(total)


def load_latest_recorded_quotes(
    record_dir: Path | None,
    *,
    now_s: int | None = None,
    max_age_secs: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Load latest valid L1 bid/ask quotes from fast_bbo and slow_snapshots gzip streams."""
    if record_dir is None or not Path(record_dir).is_dir():
        return {}
    base = Path(record_dir)
    by_key: dict[str, dict[str, Any]] = {}

    def _consider(key: str, *, bid: float | None, ask: float | None, ts_f: float, source: str) -> None:
        if bid is None or ask is None or bid <= 0.0 or ts_f <= 0.0:
            return
        # Slow snapshots often populate b == a from REST mark/mid fallback after WS eviction; require genuine spread.
        if source == "slow_snapshot":
            if ask <= bid:
                return
        elif ask < bid:
            return
        if max_age_secs is not None and now_s is not None and (float(now_s) - ts_f) > float(max_age_secs):
            return
        prev = by_key.get(key)
        if prev is not None:
            prev_src = prev.get("source")
            if prev_src == "fast_bbo" and source == "slow_snapshot":
                return
            if prev_src == source and ts_f < float(prev["ts"]):
                return
        by_key[key] = {"bid": bid, "ask": ask, "ts": ts_f, "source": source}

    def _ingest_slow_record(rec: Any) -> None:
        if not isinstance(rec, dict) or not isinstance(rec.get("legs"), list):
            return
        ts_f = _safe_pos_float(rec.get("ts"))
        if ts_f is None:
            return
        for leg in rec["legs"]:
            if not isinstance(leg, Mapping):
                continue
            bid = _safe_pos_float(leg.get("b"))
            ask = _safe_pos_float(leg.get("a"))
            iid = str(leg.get("iid") or "").strip()
            if iid:
                _consider(iid, bid=bid, ask=ask, ts_f=ts_f, source="slow_snapshot")
            sym = str(leg.get("s") or "").strip().upper()
            venue = str(leg.get("v") or "").strip().upper()
            if sym and venue:
                _consider(f"pair:{sym}:{venue}", bid=bid, ask=ask, ts_f=ts_f, source="slow_snapshot")

    latest_ptr = base / "latest_slow_snapshot.json"
    if latest_ptr.is_file():
        try:
            _ingest_slow_record(json.loads(latest_ptr.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            pass

    for fpath in sorted(base.glob("slow_snapshots_*.jsonl.gz"), reverse=True)[:2]:
        try:
            with gzip.open(fpath, mode="rt", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    _ingest_slow_record(rec)
        except (OSError, EOFError, zlib.error):
            pass

    for fpath in sorted(base.glob("fast_bbo_*.jsonl.gz"), reverse=True)[:2]:
        try:
            with gzip.open(fpath, mode="rt", encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    iid = str(rec.get("iid") or "").strip()
                    ts_f = _safe_pos_float(rec.get("ts"))
                    if not iid or ts_f is None:
                        continue
                    bid = _safe_pos_float(rec.get("b"))
                    ask = _safe_pos_float(rec.get("a"))
                    _consider(iid, bid=bid, ask=ask, ts_f=ts_f, source="fast_bbo")
        except (OSError, EOFError, zlib.error):
            pass

    return by_key


def _build_quote_lookup(
    *,
    market_quotes: Mapping[str, Any] | None,
    record_dir: Path | None,
    ref_ts: int,
    max_quote_age_secs: int | None,
) -> dict[str, tuple[float, float]]:
    if market_quotes is None:
        raw_loaded = load_latest_recorded_quotes(record_dir, now_s=ref_ts, max_age_secs=max_quote_age_secs)
        return {k: (float(v["bid"]), float(v["ask"])) for k, v in raw_loaded.items()}

    out: dict[str, tuple[float, float]] = {}

    def _extract_pair(val: Any) -> tuple[float, float] | None:
        if isinstance(val, (tuple, list)) and len(val) >= 2:
            bid = _safe_pos_float(val[0])
            ask = _safe_pos_float(val[1])
            return (bid, ask) if (bid is not None and ask is not None and ask >= bid) else None
        if isinstance(val, Mapping):
            raw_ts = val.get("fetched_ts", val.get("ts"))
            ts_f = _safe_pos_float(raw_ts)
            if max_quote_age_secs is not None and ts_f is not None and (float(ref_ts) - ts_f) > float(max_quote_age_secs):
                return None
            bid = _safe_pos_float(val.get("bid", val.get("b")))
            ask = _safe_pos_float(val.get("ask", val.get("a")))
            return (bid, ask) if (bid is not None and ask is not None and ask >= bid) else None
        return None

    for key, val in market_quotes.items():
        if isinstance(val, Mapping) and not any(k in val for k in ("bid", "ask", "b", "a")):
            sym = str(key).strip().upper()
            for venue_raw, leg in val.items():
                pair = _extract_pair(leg)
                if pair is not None and sym and str(venue_raw).strip():
                    out[f"pair:{sym}:{str(venue_raw).strip().upper()}"] = pair
                    iid_opt = str(leg.get("instrument_id") or "").strip() if isinstance(leg, Mapping) else ""
                    if iid_opt:
                        out[iid_opt] = pair
        else:
            pair = _extract_pair(val)
            if pair is not None:
                out[str(key).strip()] = pair
    return out


def _calc_open_vwaps(
    orders: list[sqlite3.Row],
    *,
    iid_long: str,
    iid_short: str,
) -> tuple[Decimal | None, Decimal | None]:
    open_l_qty = Decimal("0")
    open_l_notional = Decimal("0")
    open_s_qty = Decimal("0")
    open_s_notional = Decimal("0")
    for row in orders:
        role = str(row["role"] or "")
        if role not in _OPENING_ROLES or row["price"] is None:
            continue
        filled = Decimal(str(row["filled_base_qty"]))
        px = Decimal(str(row["price"]))
        if filled <= 0 or px <= 0:
            continue
        iid = str(row["instrument_id"])
        side = str(row["side"])
        if iid == iid_long and side == "BUY":
            open_l_qty += filled
            open_l_notional += filled * px
        elif iid == iid_short and side == "SELL":
            open_s_qty += filled
            open_s_notional += filled * px
    cost_l = (open_l_notional / open_l_qty) if open_l_qty > 0 else None
    cost_s = (open_s_notional / open_s_qty) if open_s_qty > 0 else None
    return cost_l, cost_s


def _calc_partial_realized_price_pnl(
    orders: list[sqlite3.Row],
    *,
    iid_long: str,
    iid_short: str,
    cost_l: Decimal,
    cost_s: Decimal,
) -> tuple[Decimal, bool]:
    pnl = Decimal("0")
    has_close_fills = False
    for row in orders:
        role = str(row["role"] or "")
        if role not in _CLOSING_ROLES or row["price"] is None:
            continue
        filled = Decimal(str(row["filled_base_qty"]))
        px = Decimal(str(row["price"]))
        if filled <= 0 or px <= 0:
            continue
        iid = str(row["instrument_id"])
        side = str(row["side"])
        if iid == iid_long and side == "SELL" and cost_l > 0:
            pnl += filled * (px - cost_l)
            has_close_fills = True
        elif iid == iid_short and side == "BUY" and cost_s > 0:
            pnl += filled * (cost_s - px)
            has_close_fills = True
    return _q4(pnl), has_close_fills


def _is_zero_fill_abort(pos: sqlite3.Row, orders: list[sqlite3.Row], persisted_realized: Decimal) -> bool:
    if str(pos["status"]) != "CLOSED":
        return False
    reason = str(pos["close_reason"] or "").strip()
    if not reason.startswith(_ZERO_FILL_ABORT_PREFIXES):
        return False
    if persisted_realized != Decimal("0"):
        return False
    if any(Decimal(str(o["filled_base_qty"])) > Decimal("0") for o in orders):
        return False
    return True


def _build_attribution_rows(
    groups: Mapping[str, dict[str, Any]],
    *,
    key_name: str,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for key in sorted(groups):
        g = groups[key]
        cnt = int(g["trade_count"])
        wins = int(g["wins"])
        hold_cnt = int(g["hold_count"])
        tot_n = g["total_net_pnl_usd"]
        rows.append(
            {
                key_name: key,
                "trade_count": cnt,
                "wins": wins,
                "win_rate_pct": round((wins / cnt) * 100.0, 1) if cnt > 0 else 0.0,
                "avg_hold_hours": round(g["hold_hours_sum"] / hold_cnt, 2) if hold_cnt > 0 else 0.0,
                "total_price_pnl_usd": str(_q4(g["total_price_pnl_usd"])),
                "total_funding_pnl_usd": str(_q4(g["total_funding_pnl_usd"])),
                "total_fee_usd": str(_q4(g["total_fee_usd"])),
                "total_net_pnl_usd": str(_q4(tot_n)),
                "net_expectancy_usd": str(_q4(tot_n / Decimal(cnt))) if cnt > 0 else "0.0000",
            }
        )
    return rows


def _read_equity_summary(conn: sqlite3.Connection, tables: set[str]) -> dict[str, Any]:
    empty = {
        "latest_by_venue": [],
        "total_wallet_balance_usd": None,
        "total_equity_usd": None,
        "total_available_margin_usd": None,
    }
    if "equity_snapshots" not in tables:
        return empty
    cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(equity_snapshots)").fetchall()}
    if "venue" not in cols:
        return empty
    if "ts_s" in cols and "ts" in cols:
        ts_expr = "COALESCE(ts_s, ts)"
    elif "ts_s" in cols:
        ts_expr = "ts_s"
    elif "ts" in cols:
        ts_expr = "ts"
    else:
        ts_expr = "rowid"
    rows = conn.execute(f"SELECT *, {ts_expr} AS _eff_ts FROM equity_snapshots ORDER BY {ts_expr} DESC, rowid DESC").fetchall()
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        venue = str(row["venue"]).upper()
        if venue in latest:
            continue
        eq = _safe_dec(row["equity_usd"])
        raw_wb = row["wallet_balance_usd"] if "wallet_balance_usd" in cols else None
        wb = _safe_dec(raw_wb, default=eq) if (raw_wb is not None and str(raw_wb).strip() != "") else eq
        avail = _safe_dec(row["available_margin_usd"])
        mr_raw = row["margin_ratio"] if "margin_ratio" in cols else None
        mr_val = float(mr_raw) if (mr_raw is not None and math.isfinite(float(mr_raw))) else None
        latest[venue] = {
            "venue": venue,
            "ts_s": int(row["_eff_ts"] or 0),
            "wallet_balance_usd": str(_q4(wb)),
            "equity_usd": str(_q4(eq)),
            "available_margin_usd": str(_q4(avail)),
            "margin_ratio": mr_val,
        }
    if not latest:
        return empty
    ordered = [latest[v] for v in sorted(latest)]
    tot_wb = sum((_safe_dec(r["wallet_balance_usd"]) for r in ordered), Decimal("0"))
    tot_eq = sum((_safe_dec(r["equity_usd"]) for r in ordered), Decimal("0"))
    tot_av = sum((_safe_dec(r["available_margin_usd"]) for r in ordered), Decimal("0"))
    return {
        "latest_by_venue": ordered,
        "total_wallet_balance_usd": str(_q4(tot_wb)),
        "total_equity_usd": str(_q4(tot_eq)),
        "total_available_margin_usd": str(_q4(tot_av)),
    }


def load_review_report(
    state_path: Path,
    *,
    config_path: Path | None = None,
    plan: CarryPlan | None = None,
    now_s: int | None = None,
    record_dir: Path | None = None,
    market_quotes: Mapping[str, Any] | None = None,
    max_quote_age_secs: int | None = None,
) -> dict[str, Any]:
    """Read Carry SQLite ledger strictly read-only without acquiring FileLock."""
    maker_fees: dict[str, Decimal] | None = None
    taker_fees: dict[str, Decimal] | None = None
    resolved_plan = plan if plan is not None else (load_carry_plan(config_path) if config_path is not None else None)
    if resolved_plan is not None:
        maker_fees = dict(resolved_plan.policy.maker_fee_bps_by_venue)
        taker_fees = dict(resolved_plan.policy.taker_fee_bps_by_venue)

    ref_ts = int(datetime.now(timezone.utc).timestamp()) if now_s is None else int(now_s)
    effective_record_dir = record_dir if record_dir is not None else (resolved_plan.runtime.record_dir if resolved_plan is not None else None)
    if market_quotes is None:
        effective_max_quote_age: int | None = (
            int(max_quote_age_secs)
            if max_quote_age_secs is not None
            else (
                max(300, 3 * int(resolved_plan.runtime.slow_poll_secs))
                if resolved_plan is not None
                else _DEFAULT_RECORDED_QUOTE_MAX_AGE_SECS
            )
        )
    else:
        effective_max_quote_age = max_quote_age_secs
    quotes = _build_quote_lookup(
        market_quotes=market_quotes,
        record_dir=effective_record_dir,
        ref_ts=ref_ts,
        max_quote_age_secs=effective_max_quote_age,
    )

    conn = _open_readonly_sqlite(state_path)
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        pos_cols = (
            {str(r["name"]) for r in conn.execute("PRAGMA table_info(positions)").fetchall()}
            if "positions" in tables
            else set()
        )
        ord_cols = (
            {str(r["name"]) for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
            if "orders" in tables
            else set()
        )
        fs_cols = (
            {str(r["name"]) for r in conn.execute("PRAGMA table_info(funding_settlements)").fetchall()}
            if "funding_settlements" in tables
            else set()
        )
        has_new_pos_cols = {"price_pnl_usd", "funding_pnl_usd", "fee_usd"} <= pos_cols
        has_order_fee_col = "fee_usd" in ord_cols
        has_funding_table = "funding_settlements" in tables
        schema_legacy = not (has_new_pos_cols and has_order_fee_col and has_funding_table)

        meta: dict[str, Any] = {}
        if "meta" in tables:
            mrow = conn.execute("SELECT * FROM meta WHERE id=1").fetchone()
            if mrow is not None:
                meta = {k: mrow[k] for k in mrow.keys()}

        runtime_flags: dict[str, str] = {}
        if "runtime_flags" in tables:
            for r in conn.execute("SELECT key, value FROM runtime_flags ORDER BY key ASC").fetchall():
                runtime_flags[str(r["key"])] = str(r["value"])
        halts = {k: v for k, v in runtime_flags.items() if k.startswith("HALTED_")}

        daily_stats: list[dict[str, Any]] = []
        if "daily_stats" in tables:
            for r in conn.execute(
                "SELECT utc_day, realized_pnl_usd, consecutive_unhedged FROM daily_stats ORDER BY utc_day ASC"
            ).fetchall():
                daily_stats.append(
                    {
                        "utc_day": str(r["utc_day"]),
                        "realized_pnl_usd": str(_q4(Decimal(str(r["realized_pnl_usd"])))),
                        "consecutive_unhedged": int(r["consecutive_unhedged"]),
                    }
                )

        funding_by_pid: dict[str, tuple[Decimal, int]] = {}
        total_settlements = 0
        reconciled_settlements = 0
        deviation_settlements = 0
        if has_funding_table:
            has_reconcile_cols = {"reconciled_ts", "reconcile_status"} <= fs_cols
            fs_sql = (
                "SELECT position_id, funding_usd, reconciled_ts, reconcile_status FROM funding_settlements"
                if has_reconcile_cols
                else "SELECT position_id, funding_usd FROM funding_settlements"
            )
            for r in conn.execute(fs_sql).fetchall():
                pid = str(r["position_id"])
                prev_sum, prev_cnt = funding_by_pid.get(pid, (Decimal("0"), 0))
                funding_by_pid[pid] = (prev_sum + Decimal(str(r["funding_usd"])), prev_cnt + 1)
                total_settlements += 1
                if has_reconcile_cols and r["reconciled_ts"] is not None:
                    reconciled_settlements += 1
                    if str(r["reconcile_status"] or "").upper() == "DEVIATION":
                        deviation_settlements += 1

        orders_by_pid: dict[str, list[sqlite3.Row]] = {}
        if "orders" in tables:
            for r in conn.execute("SELECT * FROM orders ORDER BY created_ts ASC, client_order_id ASC").fetchall():
                orders_by_pid.setdefault(str(r["position_id"]), []).append(r)

        pos_rows = (
            conn.execute("SELECT * FROM positions ORDER BY opened_ts ASC, position_id ASC").fetchall()
            if "positions" in tables
            else []
        )

        positions_out: list[dict[str, Any]] = []
        open_count = 0
        closed_count = 0
        tot_price = Decimal("0")
        tot_funding = Decimal("0")
        tot_fee = Decimal("0")
        tot_net = Decimal("0")
        open_mtm_quoted_count = 0
        tot_mtm_price = Decimal("0")
        tot_unrealized_mtm_price = Decimal("0")
        route_groups: dict[str, dict[str, Any]] = {}
        reason_groups: dict[str, dict[str, Any]] = {}

        for pos in pos_rows:
            pid = str(pos["position_id"])
            sym = str(pos["symbol"])
            lv = str(pos["long_venue"])
            sv = str(pos["short_venue"])
            iid_long = str(pos["iid_long"])
            iid_short = str(pos["iid_short"])
            status = str(pos["status"])
            if status == "CLOSED":
                closed_count += 1
            else:
                open_count += 1

            opened_ts = int(pos["opened_ts"])
            closed_ts = int(pos["closed_ts"]) if pos["closed_ts"] is not None else None
            hold_hours = (
                round((closed_ts - opened_ts) / 3600.0, 2)
                if closed_ts is not None and closed_ts >= opened_ts
                else None
            )

            persisted_realized = Decimal(str(pos["realized_pnl_usd"]))
            persisted_price = Decimal(str(pos["price_pnl_usd"])) if has_new_pos_cols else Decimal("0")
            persisted_funding = Decimal(str(pos["funding_pnl_usd"])) if has_new_pos_cols else Decimal("0")
            persisted_fee = Decimal(str(pos["fee_usd"])) if has_new_pos_cols else Decimal("0")

            pos_orders = orders_by_pid.get(pid, [])
            table_funding, settle_cnt = funding_by_pid.get(pid, (Decimal("0"), 0))
            est_order_fee = _estimate_position_order_fees(
                pos_orders,
                has_order_fee_col=has_order_fee_col,
                maker_fees=maker_fees,
                taker_fees=taker_fees,
            )

            is_legacy_row = (not has_new_pos_cols) or (
                status == "CLOSED"
                and persisted_price == Decimal("0")
                and persisted_funding == Decimal("0")
                and persisted_fee == Decimal("0")
                and persisted_realized != Decimal("0")
            )

            qty_l = Decimal(str(pos["long_base_qty"]))
            qty_s = Decimal(str(pos["short_base_qty"]))
            cost_l = Decimal("0")
            cost_s = Decimal("0")
            partial_realized_price = Decimal("0")
            has_close_fills = False
            if status != "CLOSED":
                vwap_l, vwap_s = _calc_open_vwaps(pos_orders, iid_long=iid_long, iid_short=iid_short)
                cost_l = vwap_l if vwap_l is not None else _safe_dec(pos["entry_l"])
                cost_s = vwap_s if vwap_s is not None else _safe_dec(pos["entry_s"])
                partial_realized_price, has_close_fills = _calc_partial_realized_price_pnl(
                    pos_orders,
                    iid_long=iid_long,
                    iid_short=iid_short,
                    cost_l=cost_l,
                    cost_s=cost_s,
                )

            if status == "CLOSED":
                if is_legacy_row:
                    price_pnl = persisted_realized
                    funding_pnl = table_funding if has_funding_table else Decimal("0")
                    fee_usd = est_order_fee if est_order_fee is not None else Decimal("0")
                    net_pnl = price_pnl + funding_pnl - fee_usd
                else:
                    price_pnl = persisted_price
                    funding_pnl = persisted_funding
                    fee_usd = persisted_fee
                    net_pnl = price_pnl + funding_pnl - fee_usd
            else:
                price_pnl = partial_realized_price
                funding_pnl = table_funding if has_funding_table else persisted_funding
                fee_usd = est_order_fee if est_order_fee is not None else persisted_fee
                net_pnl = price_pnl + funding_pnl - fee_usd

            price_q = _q4(price_pnl)
            funding_q = _q4(funding_pnl)
            fee_q = _q4(fee_usd)
            net_q = _q4(net_pnl)

            tot_price += price_q
            tot_funding += funding_q
            tot_fee += fee_q
            tot_net += net_q

            mtm_price_q: Decimal | None = None
            mtm_net_q: Decimal | None = None
            mtm_long_bid: float | None = None
            mtm_short_ask: float | None = None
            if status != "CLOSED":
                q_l = quotes.get(iid_long) or quotes.get(f"pair:{sym.upper()}:{lv.upper()}")
                q_s = quotes.get(iid_short) or quotes.get(f"pair:{sym.upper()}:{sv.upper()}")
                bid_l = q_l[0] if q_l is not None else None
                ask_s = q_s[1] if q_s is not None else None
                long_ok = qty_l == 0 or (bid_l is not None and bid_l > 0 and cost_l > 0)
                short_ok = qty_s == 0 or (ask_s is not None and ask_s > 0 and cost_s > 0)
                if ((qty_l > 0 or qty_s > 0) or has_close_fills) and long_ok and short_ok:
                    unrealized_l = (qty_l * (Decimal(str(bid_l)) - cost_l)) if qty_l > 0 else Decimal("0")
                    unrealized_s = (qty_s * (cost_s - Decimal(str(ask_s)))) if qty_s > 0 else Decimal("0")
                    unrealized_q = _q4(unrealized_l + unrealized_s)
                    mtm_price_q = _q4(partial_realized_price + unrealized_q)
                    mtm_net_q = _q4(mtm_price_q + funding_q - fee_q)
                    mtm_long_bid = bid_l if qty_l > 0 else None
                    mtm_short_ask = ask_s if qty_s > 0 else None
                    open_mtm_quoted_count += 1
                    tot_mtm_price += mtm_price_q
                    tot_unrealized_mtm_price += unrealized_q
            elif not _is_zero_fill_abort(pos, pos_orders, persisted_realized):
                route_key = f"{lv}->{sv}"
                reason_key = str(pos["close_reason"] or "(unknown)").strip() or "(unknown)"
                is_win = net_q > Decimal("0")
                for bucket_map, gkey in ((route_groups, route_key), (reason_groups, reason_key)):
                    grp = bucket_map.setdefault(
                        gkey,
                        {
                            "trade_count": 0,
                            "wins": 0,
                            "hold_hours_sum": 0.0,
                            "hold_count": 0,
                            "total_price_pnl_usd": Decimal("0"),
                            "total_funding_pnl_usd": Decimal("0"),
                            "total_fee_usd": Decimal("0"),
                            "total_net_pnl_usd": Decimal("0"),
                        },
                    )
                    grp["trade_count"] += 1
                    if is_win:
                        grp["wins"] += 1
                    if hold_hours is not None:
                        grp["hold_hours_sum"] += float(hold_hours)
                        grp["hold_count"] += 1
                    grp["total_price_pnl_usd"] += price_q
                    grp["total_funding_pnl_usd"] += funding_q
                    grp["total_fee_usd"] += fee_q
                    grp["total_net_pnl_usd"] += net_q

            positions_out.append(
                {
                    "position_id": pid,
                    "symbol": sym,
                    "long_venue": lv,
                    "short_venue": sv,
                    "status": status,
                    "opened_ts": opened_ts,
                    "closed_ts": closed_ts,
                    "hold_hours": hold_hours,
                    "long_base_qty": str(pos["long_base_qty"]),
                    "short_base_qty": str(pos["short_base_qty"]),
                    "entry_basis_bps": float(pos["entry_basis_bps"]),
                    "price_pnl_usd": str(price_q),
                    "funding_pnl_usd": str(funding_q),
                    "fee_usd": str(fee_q),
                    "net_pnl_usd": str(net_q),
                    "realized_pnl_usd": str(_q4(persisted_realized)),
                    "partial_realized_price_pnl_usd": str(_q4(partial_realized_price)) if status != "CLOSED" else "0.0000",
                    "mtm_price_pnl_usd": str(mtm_price_q) if mtm_price_q is not None else None,
                    "mtm_net_pnl_usd": str(mtm_net_q) if mtm_net_q is not None else None,
                    "mtm_long_bid": mtm_long_bid,
                    "mtm_short_ask": mtm_short_ask,
                    "close_reason": pos["close_reason"],
                    "settlement_count": settle_cnt,
                }
            )

        today_day = datetime.fromtimestamp(ref_ts, tz=timezone.utc).strftime("%Y-%m-%d")
        today_stats = next(
            (d for d in daily_stats if d["utc_day"] == today_day),
            {"utc_day": today_day, "realized_pnl_usd": "0.0000", "consecutive_unhedged": 0},
        )
        equity_summary = _read_equity_summary(conn, tables)
        by_route = _build_attribution_rows(route_groups, key_name="route")
        by_close_reason = _build_attribution_rows(reason_groups, key_name="close_reason")
        tot_floating_net = _q4(tot_net + tot_unrealized_mtm_price)

        return {
            "state_path": str(Path(state_path).resolve()),
            "schema_legacy": schema_legacy,
            "meta": meta,
            "halts": halts,
            "runtime_flags": runtime_flags,
            "today_stats": today_stats,
            "daily_stats": daily_stats,
            "equity_summary": equity_summary,
            "by_route": by_route,
            "by_close_reason": by_close_reason,
            "summary": {
                "open_positions_count": open_count,
                "closed_positions_count": closed_count,
                "total_positions_count": len(positions_out),
                "open_mtm_quoted_count": open_mtm_quoted_count,
                "funding_settlements_count": total_settlements,
                "funding_reconciled_count": reconciled_settlements,
                "funding_deviation_count": deviation_settlements,
                "total_price_pnl_usd": str(_q4(tot_price)),
                "total_funding_pnl_usd": str(_q4(tot_funding)),
                "total_fee_usd": str(_q4(tot_fee)),
                "total_net_pnl_usd": str(_q4(tot_net)),
                "total_mtm_price_pnl_usd": str(_q4(tot_mtm_price)),
                "total_floating_net_pnl_usd": str(tot_floating_net),
                "latest_total_equity_usd": equity_summary["total_equity_usd"],
                "latest_available_margin_usd": equity_summary["total_available_margin_usd"],
            },
            "positions": positions_out,
        }
    finally:
        conn.close()


def format_review_text(report: Mapping[str, Any]) -> str:
    """Render a human-readable portfolio, MTM, equity, and attribution audit report."""
    summary = report["summary"]
    today = report["today_stats"]
    halts = report["halts"]
    halt_str = ", ".join(f"{k}={v}" for k, v in sorted(halts.items())) if halts else "NONE"
    lines = [
        f"Carry Ledger Review: {report['state_path']}",
        f"Schema: {'legacy (degraded read)' if report['schema_legacy'] else 'current'} | Halts: {halt_str}",
        (
            f"Positions: open={summary['open_positions_count']} closed={summary['closed_positions_count']} "
            f"total={summary['total_positions_count']} | Funding settlements={summary['funding_settlements_count']} "
            f"(reconciled={summary.get('funding_reconciled_count', 0)}, deviations={summary.get('funding_deviation_count', 0)})"
        ),
        (
            f"Portfolio PnL (USD): price={summary['total_price_pnl_usd']} "
            f"funding={summary['total_funding_pnl_usd']} "
            f"fee=-{summary['total_fee_usd']} "
            f"net={summary['total_net_pnl_usd']}"
        ),
    ]
    if summary.get("open_positions_count", 0) > 0 or summary.get("open_mtm_quoted_count", 0) > 0:
        lines.append(
            f"Floating MTM (USD): mtm_price={summary.get('total_mtm_price_pnl_usd', '0.0000')} "
            f"floating_net={summary.get('total_floating_net_pnl_usd', summary['total_net_pnl_usd'])} "
            f"(quoted_open={summary.get('open_mtm_quoted_count', 0)})"
        )
    eq_sum = report.get("equity_summary") or {}
    eq_venues = eq_sum.get("latest_by_venue") or []
    if eq_venues:
        lines.append(
            f"Account Equity (USD): wallet={eq_sum.get('total_wallet_balance_usd')} "
            f"equity={eq_sum.get('total_equity_usd')} "
            f"avail_margin={eq_sum.get('total_available_margin_usd')} "
            f"(venues={len(eq_venues)})"
        )
    lines.append(
        f"Daily Stats ({today['utc_day']}): realized_pnl_usd={today['realized_pnl_usd']} "
        f"consecutive_unhedged={today['consecutive_unhedged']}"
    )
    lines.append("")

    if eq_venues:
        eq_hdr = f"{'VENUE':<10} {'WALLET_USD':>12} {'EQUITY_USD':>12} {'AVAIL_USD':>12} {'MARGIN_RATIO':>12} {'TS_UTC':>12}"
        lines.append("Venue Equity & Margin Watermarks:")
        lines.append(eq_hdr)
        lines.append("-" * len(eq_hdr))
        for vm in eq_venues:
            mr = f"{vm['margin_ratio']:.2%}" if vm.get("margin_ratio") is not None else "-"
            lines.append(
                f"{vm['venue']:<10} {vm['wallet_balance_usd']:>12} {vm['equity_usd']:>12} "
                f"{vm['available_margin_usd']:>12} {mr:>12} {int(vm.get('ts_s') or 0):>12}"
            )
        lines.append("")

    positions = report["positions"]
    if not positions:
        lines.append("No positions recorded.")
    else:
        header = (
            f"{'POSITION_ID':<28} {'SYM':<8} {'PAIR':<14} {'STATUS':<8} "
            f"{'HOLD_H':>6} {'PRICE':>10} {'FUNDING':>10} {'FEE':>10} {'NET_PNL':>10} "
            f"{'MTM_PX':>10} {'MTM_NET':>10}  REASON"
        )
        lines.append(header)
        lines.append("-" * len(header))
        for p in positions:
            pair = f"{p['long_venue']}->{p['short_venue']}"
            hold = f"{p['hold_hours']:.2f}" if p["hold_hours"] is not None else "-"
            reason = p["close_reason"] or "-"
            mtm_px = p["mtm_price_pnl_usd"] if p.get("mtm_price_pnl_usd") is not None else "-"
            mtm_net = p["mtm_net_pnl_usd"] if p.get("mtm_net_pnl_usd") is not None else "-"
            lines.append(
                f"{p['position_id']:<28} {p['symbol']:<8} {pair:<14} {p['status']:<8} "
                f"{hold:>6} {p['price_pnl_usd']:>10} {p['funding_pnl_usd']:>10} "
                f"{p['fee_usd']:>10} {p['net_pnl_usd']:>10} "
                f"{mtm_px:>10} {mtm_net:>10}  {reason}"
            )

    by_route = report.get("by_route") or []
    if by_route:
        lines.extend(["", "Attribution by Route Pair:"])
        r_hdr = (
            f"{'ROUTE':<16} {'TRADES':>6} {'WIN%':>7} {'AVG_H':>7} "
            f"{'FUNDING':>10} {'FEE':>10} {'NET_PNL':>10} {'EXP/TRADE':>10}"
        )
        lines.append(r_hdr)
        lines.append("-" * len(r_hdr))
        for row in by_route:
            lines.append(
                f"{row['route']:<16} {row['trade_count']:>6} {row['win_rate_pct']:>6.1f}% "
                f"{row['avg_hold_hours']:>7.2f} {row['total_funding_pnl_usd']:>10} "
                f"{row['total_fee_usd']:>10} {row['total_net_pnl_usd']:>10} {row['net_expectancy_usd']:>10}"
            )

    by_reason = report.get("by_close_reason") or []
    if by_reason:
        lines.extend(["", "Attribution by Close Reason:"])
        c_hdr = (
            f"{'CLOSE_REASON':<28} {'TRADES':>6} {'WIN%':>7} {'AVG_H':>7} "
            f"{'FUNDING':>10} {'FEE':>10} {'NET_PNL':>10} {'EXP/TRADE':>10}"
        )
        lines.append(c_hdr)
        lines.append("-" * len(c_hdr))
        for row in by_reason:
            lines.append(
                f"{row['close_reason']:<28} {row['trade_count']:>6} {row['win_rate_pct']:>6.1f}% "
                f"{row['avg_hold_hours']:>7.2f} {row['total_funding_pnl_usd']:>10} "
                f"{row['total_fee_usd']:>10} {row['total_net_pnl_usd']:>10} {row['net_expectancy_usd']:>10}"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Route A Carry SQLite ledger & net PnL review")
    parser.add_argument("--state", type=Path, required=True, help="Path to carry paper.sqlite3 or live.sqlite3")
    parser.add_argument("--config", type=Path, default=None, help="Optional carry-*.toml for legacy fee estimation")
    parser.add_argument("--record-dir", type=Path, default=None, help="Optional tape dir for live MTM quotes")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")
    args = parser.parse_args(argv)

    try:
        report = load_review_report(args.state, config_path=args.config, record_dir=args.record_dir)
    except (FileNotFoundError, CarryConfigError, sqlite3.Error) as exc:
        print(f"[carry.review] Error: {exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_review_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
