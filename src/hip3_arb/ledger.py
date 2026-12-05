"""Crash-safe SQLite position/execution ledger with exclusive lock and JSONL audit log."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import fcntl
import json
from pathlib import Path
import sqlite3
import time
from typing import Any


class LedgerOwnershipError(RuntimeError):
    """Raised when another hip3_arb process already holds the state DB lock."""


@dataclass(frozen=True)
class PositionRecord:
    id: int
    pair: str
    group_name: str
    thin_coin: str
    xyz_coin: str
    direction: str
    qty: Decimal
    thin_qty: Decimal
    xyz_qty: Decimal
    thin_entry_px: Decimal
    xyz_entry_px: Decimal
    entry_edge_bps: Decimal
    opened_ms: int
    neg_funding_since_ms: int | None
    thin_exit_px: Decimal | None
    xyz_exit_px: Decimal | None
    exit_edge_bps: Decimal | None
    closed_ms: int | None
    realized_pnl_usd: Decimal | None
    est_fee_usd: Decimal | None
    status: str
    close_reason: str | None


@dataclass(frozen=True)
class DailyStateRecord:
    utc_day: str
    realized_pnl_usd: Decimal
    est_fees_usd: Decimal
    trades_opened: int
    trades_closed: int
    consecutive_unhedged: int
    halted: bool
    halt_reason: str | None


def utc_day_from_ms(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


def _dec_or_none(val: str | None) -> Decimal | None:
    return Decimal(val) if val is not None else None


class Hip3ArbLedger:
    """Durable SQLite + JSONL journal owning open pair inventory and daily circuit breakers."""

    def __init__(self, state_path: Path, log_dir: Path, *, readonly: bool = False) -> None:
        self.state_path = Path(state_path)
        self.log_dir = Path(log_dir)
        self.readonly = readonly
        self._lock_fd: Any | None = None
        self._conn: sqlite3.Connection | None = None

        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.log_dir / f"{self.state_path.stem}.events.jsonl"

        if not self.readonly:
            lock_path = Path(f"{self.state_path}.lock")
            fd = lock_path.open("a+", encoding="utf-8")
            try:
                fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                fd.close()
                raise LedgerOwnershipError(f"State lock already held: {lock_path}") from exc
            self._lock_fd = fd

        self._conn = sqlite3.connect(str(self.state_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=FULL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        self._init_schema()

    def _init_schema(self) -> None:
        assert self._conn is not None
        with self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    pair TEXT NOT NULL,
                    group_name TEXT NOT NULL,
                    thin_coin TEXT NOT NULL,
                    xyz_coin TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    qty TEXT NOT NULL,
                    thin_qty TEXT NOT NULL,
                    xyz_qty TEXT NOT NULL,
                    thin_entry_px TEXT NOT NULL,
                    xyz_entry_px TEXT NOT NULL,
                    entry_edge_bps TEXT NOT NULL,
                    opened_ms INTEGER NOT NULL,
                    neg_funding_since_ms INTEGER,
                    thin_exit_px TEXT,
                    xyz_exit_px TEXT,
                    exit_edge_bps TEXT,
                    closed_ms INTEGER,
                    realized_pnl_usd TEXT,
                    est_fee_usd TEXT,
                    status TEXT NOT NULL,
                    close_reason TEXT
                );

                CREATE TABLE IF NOT EXISTS executions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_ms INTEGER NOT NULL,
                    pair TEXT NOT NULL,
                    action TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    target_qty TEXT NOT NULL,
                    thin_filled_qty TEXT NOT NULL,
                    thin_avg_px TEXT NOT NULL,
                    xyz_filled_qty TEXT NOT NULL,
                    xyz_avg_px TEXT NOT NULL,
                    delta_qty TEXT NOT NULL,
                    ack_ms REAL NOT NULL,
                    thin_oid INTEGER,
                    xyz_oid INTEGER,
                    statuses_json TEXT NOT NULL,
                    outcome TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_state (
                    utc_day TEXT PRIMARY KEY,
                    realized_pnl_usd TEXT NOT NULL,
                    est_fees_usd TEXT NOT NULL,
                    trades_opened INTEGER NOT NULL,
                    trades_closed INTEGER NOT NULL,
                    consecutive_unhedged INTEGER NOT NULL,
                    halted INTEGER NOT NULL,
                    halt_reason TEXT
                );

                CREATE TABLE IF NOT EXISTS runtime_flags (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pnl_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_ms INTEGER NOT NULL,
                    utc_day TEXT NOT NULL,
                    pnl_usd TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pnl_events_ts ON pnl_events(ts_ms);
                """
            )

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd.fileno(), fcntl.LOCK_UN)
            finally:
                self._lock_fd.close()
                self._lock_fd = None

    @staticmethod
    def _row_to_pos(r: sqlite3.Row) -> PositionRecord:
        return PositionRecord(
            id=int(r["id"]),
            pair=str(r["pair"]),
            group_name=str(r["group_name"]),
            thin_coin=str(r["thin_coin"]),
            xyz_coin=str(r["xyz_coin"]),
            direction=str(r["direction"]),
            qty=Decimal(r["qty"]),
            thin_qty=Decimal(r["thin_qty"]),
            xyz_qty=Decimal(r["xyz_qty"]),
            thin_entry_px=Decimal(r["thin_entry_px"]),
            xyz_entry_px=Decimal(r["xyz_entry_px"]),
            entry_edge_bps=Decimal(r["entry_edge_bps"]),
            opened_ms=int(r["opened_ms"]),
            neg_funding_since_ms=int(r["neg_funding_since_ms"]) if r["neg_funding_since_ms"] is not None else None,
            thin_exit_px=_dec_or_none(r["thin_exit_px"]),
            xyz_exit_px=_dec_or_none(r["xyz_exit_px"]),
            exit_edge_bps=_dec_or_none(r["exit_edge_bps"]),
            closed_ms=int(r["closed_ms"]) if r["closed_ms"] is not None else None,
            realized_pnl_usd=_dec_or_none(r["realized_pnl_usd"]),
            est_fee_usd=_dec_or_none(r["est_fee_usd"]),
            status=str(r["status"]),
            close_reason=r["close_reason"],
        )

    def open_positions(self) -> list[PositionRecord]:
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT * FROM positions WHERE status='OPEN' ORDER BY opened_ms ASC, id ASC"
        ).fetchall()
        return [self._row_to_pos(r) for r in rows]

    def recent_executions(self, limit: int = 20) -> list[dict[str, Any]]:
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT * FROM executions ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(r) for r in rows]

    def expected_net_coin_sizes(self) -> dict[str, Decimal]:
        """Compute net expected signed size per coin across all OPEN positions."""
        totals: dict[str, Decimal] = {}
        for pos in self.open_positions():
            thin_sign = Decimal("1") if pos.direction == "buy_thin" else Decimal("-1")
            xyz_sign = Decimal("-1") if pos.direction == "buy_thin" else Decimal("1")
            if pos.thin_qty != 0:
                totals[pos.thin_coin] = totals.get(pos.thin_coin, Decimal("0")) + thin_sign * pos.thin_qty
            if pos.xyz_qty != 0:
                totals[pos.xyz_coin] = totals.get(pos.xyz_coin, Decimal("0")) + xyz_sign * pos.xyz_qty
        return {k: v for k, v in totals.items() if v != 0}

    def add_open_position(
        self,
        *,
        pair: str,
        group_name: str,
        thin_coin: str,
        xyz_coin: str,
        direction: str,
        qty: Decimal,
        thin_qty: Decimal,
        xyz_qty: Decimal,
        thin_entry_px: Decimal,
        xyz_entry_px: Decimal,
        entry_edge_bps: Decimal,
        opened_ms: int,
    ) -> int:
        assert self._conn is not None and not self.readonly
        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO positions (
                    pair, group_name, thin_coin, xyz_coin, direction,
                    qty, thin_qty, xyz_qty, thin_entry_px, xyz_entry_px,
                    entry_edge_bps, opened_ms, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
                """,
                (
                    pair,
                    group_name,
                    thin_coin,
                    xyz_coin,
                    direction,
                    str(qty),
                    str(thin_qty),
                    str(xyz_qty),
                    str(thin_entry_px),
                    str(xyz_entry_px),
                    str(entry_edge_bps),
                    int(opened_ms),
                ),
            )
        return int(cur.lastrowid)

    def update_neg_funding_since(self, pos_id: int, neg_since_ms: int | None) -> None:
        assert self._conn is not None and not self.readonly
        with self._conn:
            self._conn.execute(
                "UPDATE positions SET neg_funding_since_ms=? WHERE id=?",
                (int(neg_since_ms) if neg_since_ms is not None else None, int(pos_id)),
            )

    def close_position(
        self,
        pos_id: int,
        *,
        thin_exit_px: Decimal,
        xyz_exit_px: Decimal,
        exit_edge_bps: Decimal,
        closed_ms: int,
        realized_pnl_usd: Decimal,
        est_fee_usd: Decimal,
        close_reason: str,
    ) -> PositionRecord:
        assert self._conn is not None and not self.readonly
        with self._conn:
            self._conn.execute(
                """
                UPDATE positions
                SET thin_exit_px=?, xyz_exit_px=?, exit_edge_bps=?, closed_ms=?,
                    realized_pnl_usd=?, est_fee_usd=?, status='CLOSED', close_reason=?
                WHERE id=? AND status='OPEN'
                """,
                (
                    str(thin_exit_px),
                    str(xyz_exit_px),
                    str(exit_edge_bps),
                    int(closed_ms),
                    str(realized_pnl_usd),
                    str(est_fee_usd),
                    close_reason,
                    int(pos_id),
                ),
            )
            row = self._conn.execute("SELECT * FROM positions WHERE id=?", (int(pos_id),)).fetchone()
        assert row is not None
        return self._row_to_pos(row)

    def update_open_position_legs(
        self,
        pos_id: int,
        *,
        qty: Decimal,
        thin_qty: Decimal,
        xyz_qty: Decimal,
        thin_entry_px: Decimal,
        xyz_entry_px: Decimal,
        entry_edge_bps: Decimal,
    ) -> PositionRecord:
        assert self._conn is not None and not self.readonly
        with self._conn:
            self._conn.execute(
                """
                UPDATE positions
                SET qty=?, thin_qty=?, xyz_qty=?, thin_entry_px=?, xyz_entry_px=?, entry_edge_bps=?
                WHERE id=? AND status='OPEN'
                """,
                (
                    str(qty),
                    str(thin_qty),
                    str(xyz_qty),
                    str(thin_entry_px),
                    str(xyz_entry_px),
                    str(entry_edge_bps),
                    int(pos_id),
                ),
            )
            row = self._conn.execute("SELECT * FROM positions WHERE id=?", (int(pos_id),)).fetchone()
        assert row is not None
        return self._row_to_pos(row)

    def delete_open_position(self, pos_id: int) -> None:
        assert self._conn is not None and not self.readonly
        with self._conn:
            self._conn.execute("DELETE FROM positions WHERE id=? AND status='OPEN'", (int(pos_id),))

    def consolidate_open_positions(
        self,
        keep_id: int,
        *,
        qty: Decimal,
        thin_qty: Decimal,
        xyz_qty: Decimal,
        thin_entry_px: Decimal,
        xyz_entry_px: Decimal,
        entry_edge_bps: Decimal,
        opened_ms: int,
        absorb_closures: list[tuple[int, Decimal, Decimal]],
        thin_exit_px: Decimal,
        xyz_exit_px: Decimal,
        exit_edge_bps: Decimal,
        closed_ms: int,
        close_reason: str,
    ) -> PositionRecord:
        assert self._conn is not None and not self.readonly
        with self._conn:
            self._conn.execute(
                """
                UPDATE positions
                SET qty=?, thin_qty=?, xyz_qty=?, thin_entry_px=?, xyz_entry_px=?, entry_edge_bps=?, opened_ms=?
                WHERE id=? AND status='OPEN'
                """,
                (
                    str(qty),
                    str(thin_qty),
                    str(xyz_qty),
                    str(thin_entry_px),
                    str(xyz_entry_px),
                    str(entry_edge_bps),
                    int(opened_ms),
                    int(keep_id),
                ),
            )
            for abs_id, real_pnl, est_fee in absorb_closures:
                self._conn.execute(
                    """
                    UPDATE positions
                    SET thin_exit_px=?, xyz_exit_px=?, exit_edge_bps=?, closed_ms=?,
                        realized_pnl_usd=?, est_fee_usd=?, status='CLOSED', close_reason=?
                    WHERE id=? AND status='OPEN'
                    """,
                    (
                        str(thin_exit_px),
                        str(xyz_exit_px),
                        str(exit_edge_bps),
                        int(closed_ms),
                        str(real_pnl),
                        str(est_fee),
                        close_reason,
                        int(abs_id),
                    ),
                )
            row = self._conn.execute("SELECT * FROM positions WHERE id=?", (int(keep_id),)).fetchone()
        assert row is not None
        return self._row_to_pos(row)

    def partial_reduce_position(
        self,
        pos_id: int,
        *,
        reduced_thin_qty: Decimal,
        reduced_xyz_qty: Decimal,
    ) -> PositionRecord:
        assert self._conn is not None and not self.readonly
        with self._conn:
            row = self._conn.execute("SELECT * FROM positions WHERE id=?", (int(pos_id),)).fetchone()
            assert row is not None
            rem_thin = max(Decimal("0"), Decimal(row["thin_qty"]) - reduced_thin_qty)
            rem_xyz = max(Decimal("0"), Decimal(row["xyz_qty"]) - reduced_xyz_qty)
            rem_q = min(rem_thin, rem_xyz)
            self._conn.execute(
                "UPDATE positions SET qty=?, thin_qty=?, xyz_qty=? WHERE id=?",
                (str(rem_q), str(rem_thin), str(rem_xyz), int(pos_id)),
            )
            updated = self._conn.execute("SELECT * FROM positions WHERE id=?", (int(pos_id),)).fetchone()
        assert updated is not None
        return self._row_to_pos(updated)

    def add_position_realized(
        self,
        pos_id: int,
        *,
        delta_pnl_usd: Decimal,
        delta_fee_usd: Decimal,
    ) -> None:
        assert self._conn is not None and not self.readonly
        if delta_pnl_usd == 0 and delta_fee_usd == 0:
            return
        with self._conn:
            row = self._conn.execute(
                "SELECT realized_pnl_usd, est_fee_usd FROM positions WHERE id=? AND status='OPEN'",
                (int(pos_id),),
            ).fetchone()
            if row is None:
                return
            cur_pnl = Decimal(row["realized_pnl_usd"]) if row["realized_pnl_usd"] is not None else Decimal("0")
            cur_fee = Decimal(row["est_fee_usd"]) if row["est_fee_usd"] is not None else Decimal("0")
            self._conn.execute(
                "UPDATE positions SET realized_pnl_usd=?, est_fee_usd=? WHERE id=? AND status='OPEN'",
                (str(cur_pnl + delta_pnl_usd), str(cur_fee + delta_fee_usd), int(pos_id)),
            )

    def mark_all_open_flattened(
        self,
        reason: str,
        closed_ms: int,
        *,
        only_ids: set[int] | None = None,
    ) -> int:
        assert self._conn is not None and not self.readonly
        if only_ids is not None and not only_ids:
            return 0
        with self._conn:
            if only_ids is None:
                cur = self._conn.execute(
                    """
                    UPDATE positions
                    SET status='CLOSED', close_reason=?, closed_ms=?
                    WHERE status='OPEN'
                    """,
                    (reason, int(closed_ms)),
                )
            else:
                sorted_ids = sorted(int(pid) for pid in only_ids)
                placeholders = ",".join("?" for _ in sorted_ids)
                cur = self._conn.execute(
                    f"""
                    UPDATE positions
                    SET status='CLOSED', close_reason=?, closed_ms=?
                    WHERE status='OPEN' AND id IN ({placeholders})
                    """,
                    (reason, int(closed_ms), *sorted_ids),
                )
        return int(cur.rowcount)

    def reconciliation_lock(self) -> str | None:
        assert self._conn is not None
        row = self._conn.execute("SELECT value FROM runtime_flags WHERE key='reconciliation_lock'").fetchone()
        return str(row["value"]) if row is not None else None

    def set_reconciliation_lock(self, reason: str) -> None:
        assert self._conn is not None and not self.readonly
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO runtime_flags (key, value) VALUES ('reconciliation_lock', ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (reason,),
            )

    def clear_reconciliation_lock(self) -> None:
        assert self._conn is not None and not self.readonly
        with self._conn:
            self._conn.execute("DELETE FROM runtime_flags WHERE key='reconciliation_lock'")

    def record_execution(
        self,
        *,
        ts_ms: int,
        pair: str,
        action: str,
        direction: str,
        target_qty: Decimal,
        thin_filled_qty: Decimal,
        thin_avg_px: Decimal,
        xyz_filled_qty: Decimal,
        xyz_avg_px: Decimal,
        ack_ms: float,
        thin_oid: int | None,
        xyz_oid: int | None,
        raw_statuses: Any,
        outcome: str,
    ) -> None:
        assert self._conn is not None and not self.readonly
        delta = thin_filled_qty - xyz_filled_qty
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO executions (
                    ts_ms, pair, action, direction, target_qty,
                    thin_filled_qty, thin_avg_px, xyz_filled_qty, xyz_avg_px,
                    delta_qty, ack_ms, thin_oid, xyz_oid, statuses_json, outcome
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(ts_ms),
                    pair,
                    action,
                    direction,
                    str(target_qty),
                    str(thin_filled_qty),
                    str(thin_avg_px),
                    str(xyz_filled_qty),
                    str(xyz_avg_px),
                    str(delta),
                    float(ack_ms),
                    int(thin_oid) if thin_oid is not None else None,
                    int(xyz_oid) if xyz_oid is not None else None,
                    json.dumps(raw_statuses, default=str),
                    outcome,
                ),
            )

    def get_or_init_daily(self, utc_day: str) -> DailyStateRecord:
        assert self._conn is not None
        row = self._conn.execute("SELECT * FROM daily_state WHERE utc_day=?", (utc_day,)).fetchone()
        if row is None and not self.readonly:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO daily_state (
                        utc_day, realized_pnl_usd, est_fees_usd, trades_opened,
                        trades_closed, consecutive_unhedged, halted, halt_reason
                    ) VALUES (?, '0', '0', 0, 0, 0, 0, NULL)
                    """,
                    (utc_day,),
                )
            row = self._conn.execute("SELECT * FROM daily_state WHERE utc_day=?", (utc_day,)).fetchone()
        if row is None:
            return DailyStateRecord(
                utc_day=utc_day,
                realized_pnl_usd=Decimal("0"),
                est_fees_usd=Decimal("0"),
                trades_opened=0,
                trades_closed=0,
                consecutive_unhedged=0,
                halted=False,
                halt_reason=None,
            )
        return DailyStateRecord(
            utc_day=str(row["utc_day"]),
            realized_pnl_usd=Decimal(row["realized_pnl_usd"]),
            est_fees_usd=Decimal(row["est_fees_usd"]),
            trades_opened=int(row["trades_opened"]),
            trades_closed=int(row["trades_closed"]),
            consecutive_unhedged=int(row["consecutive_unhedged"]),
            halted=bool(row["halted"]),
            halt_reason=row["halt_reason"],
        )

    def record_daily_trade(
        self,
        utc_day: str,
        *,
        opened: int = 0,
        closed: int = 0,
        pnl_usd: Decimal = Decimal("0"),
        fee_usd: Decimal = Decimal("0"),
        ts_ms: int | None = None,
        record_rolling: bool = True,
    ) -> DailyStateRecord:
        assert self._conn is not None and not self.readonly
        cur = self.get_or_init_daily(utc_day)
        new_pnl = cur.realized_pnl_usd + pnl_usd
        new_fee = cur.est_fees_usd + fee_usd
        event_ts = int(ts_ms if ts_ms is not None else time.time() * 1000)
        with self._conn:
            self._conn.execute(
                """
                UPDATE daily_state
                SET realized_pnl_usd=?, est_fees_usd=?, trades_opened=trades_opened+?,
                    trades_closed=trades_closed+?
                WHERE utc_day=?
                """,
                (str(new_pnl), str(new_fee), int(opened), int(closed), utc_day),
            )
            if record_rolling and pnl_usd != 0:
                self._conn.execute(
                    "INSERT INTO pnl_events (ts_ms, utc_day, pnl_usd) VALUES (?, ?, ?)",
                    (event_ts, utc_day, str(pnl_usd)),
                )
        return self.get_or_init_daily(utc_day)

    def record_pnl_event(self, utc_day: str, pnl_usd: Decimal, *, ts_ms: int | None = None) -> None:
        assert self._conn is not None and not self.readonly
        if pnl_usd == 0:
            return
        event_ts = int(ts_ms if ts_ms is not None else time.time() * 1000)
        with self._conn:
            self._conn.execute(
                "INSERT INTO pnl_events (ts_ms, utc_day, pnl_usd) VALUES (?, ?, ?)",
                (event_ts, utc_day, str(pnl_usd)),
            )

    def rolling_realized_pnl(self, since_ms: int) -> Decimal:
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT pnl_usd FROM pnl_events WHERE ts_ms >= ?",
            (int(since_ms),),
        ).fetchall()
        return sum((Decimal(r["pnl_usd"]) for r in rows), Decimal("0"))

    def set_consecutive_unhedged(self, utc_day: str, count: int) -> None:
        assert self._conn is not None and not self.readonly
        self.get_or_init_daily(utc_day)
        with self._conn:
            self._conn.execute(
                "UPDATE daily_state SET consecutive_unhedged=? WHERE utc_day=?",
                (int(count), utc_day),
            )

    def set_halted(self, utc_day: str, reason: str) -> None:
        assert self._conn is not None and not self.readonly
        self.get_or_init_daily(utc_day)
        with self._conn:
            self._conn.execute(
                "UPDATE daily_state SET halted=1, halt_reason=? WHERE utc_day=?",
                (reason, utc_day),
            )

    def emit_event(self, kind: str, payload: dict[str, Any]) -> None:
        rec = {
            "ts_ms": int(time.time() * 1000),
            "kind": kind,
            **payload,
        }
        with self.events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str, separators=(",", ":")) + "\n")
