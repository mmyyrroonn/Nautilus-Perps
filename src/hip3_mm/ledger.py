"""Crash-safe SQLite fill/inventory/daily-limit ledger with exclusive flock and JSONL events."""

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
    """Raised when another hip3_mm process already holds the SQLite state lock."""


@dataclass(frozen=True)
class DailyMmState:
    utc_day: str
    realized_pnl_usd: Decimal
    fees_usd: Decimal
    maker_vol_usd: Decimal
    taker_vol_usd: Decimal
    maker_fills: int
    taker_fills: int
    halted: bool
    halt_reason: str | None
    start_equity_usd: Decimal | None = None


@dataclass(frozen=True)
class StoredPosition:
    coin: str
    szi: Decimal
    entry_px: Decimal
    opened_ms: int | None
    updated_ms: int


def utc_day_from_ms(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")


class Hip3MmLedger:
    """Durable SQLite WAL + JSONL audit store owning deduped fills and daily circuit breakers."""

    def __init__(self, state_path: Path, log_dir: Path, *, readonly: bool = False) -> None:
        self.state_path = Path(state_path)
        self.log_dir = Path(log_dir)
        self.readonly = readonly
        self._lock_fd: Any | None = None
        self._conn: sqlite3.Connection | None = None
        self.events_path = self.log_dir / f"{self.state_path.stem}.events.jsonl"

        if self.readonly:
            if not self.state_path.exists():
                raise FileNotFoundError(f"Ledger state file not found: {self.state_path}")
            uri = f"file:{self.state_path.resolve().as_posix()}?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            return

        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)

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
                CREATE TABLE IF NOT EXISTS fills (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedup_key TEXT NOT NULL UNIQUE,
                    ts_ms INTEGER NOT NULL,
                    coin TEXT NOT NULL,
                    side TEXT NOT NULL,
                    px TEXT NOT NULL,
                    sz TEXT NOT NULL,
                    reduce_only INTEGER NOT NULL,
                    crossed INTEGER NOT NULL,
                    closed_pnl_usd TEXT NOT NULL,
                    fee_usd TEXT NOT NULL,
                    oid INTEGER,
                    cloid TEXT,
                    slot TEXT,
                    mode TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_state (
                    utc_day TEXT PRIMARY KEY,
                    realized_pnl_usd TEXT NOT NULL,
                    fees_usd TEXT NOT NULL,
                    maker_vol_usd TEXT NOT NULL,
                    taker_vol_usd TEXT NOT NULL,
                    maker_fills INTEGER NOT NULL,
                    taker_fills INTEGER NOT NULL,
                    halted INTEGER NOT NULL,
                    halt_reason TEXT,
                    start_equity_usd TEXT
                );

                CREATE TABLE IF NOT EXISTS coin_positions (
                    coin TEXT PRIMARY KEY,
                    szi TEXT NOT NULL,
                    entry_px TEXT NOT NULL,
                    opened_ms INTEGER,
                    updated_ms INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS runtime_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(daily_state)").fetchall()
            }
            if "start_equity_usd" not in cols:
                self._conn.execute("ALTER TABLE daily_state ADD COLUMN start_equity_usd TEXT")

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

    def get_or_init_daily(self, utc_day: str) -> DailyMmState:
        assert self._conn is not None
        row = self._conn.execute("SELECT * FROM daily_state WHERE utc_day=?", (utc_day,)).fetchone()
        if row is None and not self.readonly:
            with self._conn:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO daily_state (
                        utc_day, realized_pnl_usd, fees_usd, maker_vol_usd,
                        taker_vol_usd, maker_fills, taker_fills, halted, halt_reason
                    ) VALUES (?, '0', '0', '0', '0', 0, 0, 0, NULL)
                    """,
                    (utc_day,),
                )
            row = self._conn.execute("SELECT * FROM daily_state WHERE utc_day=?", (utc_day,)).fetchone()
        if row is None:
            return DailyMmState(
                utc_day=utc_day,
                realized_pnl_usd=Decimal("0"),
                fees_usd=Decimal("0"),
                maker_vol_usd=Decimal("0"),
                taker_vol_usd=Decimal("0"),
                maker_fills=0,
                taker_fills=0,
                halted=False,
                halt_reason=None,
                start_equity_usd=None,
            )
        seq_raw = row["start_equity_usd"] if "start_equity_usd" in row.keys() else None
        return DailyMmState(
            utc_day=str(row["utc_day"]),
            realized_pnl_usd=Decimal(row["realized_pnl_usd"]),
            fees_usd=Decimal(row["fees_usd"]),
            maker_vol_usd=Decimal(row["maker_vol_usd"]),
            taker_vol_usd=Decimal(row["taker_vol_usd"]),
            maker_fills=int(row["maker_fills"]),
            taker_fills=int(row["taker_fills"]),
            halted=bool(row["halted"]),
            halt_reason=row["halt_reason"],
            start_equity_usd=Decimal(seq_raw) if seq_raw is not None else None,
        )

    def ensure_daily_start_equity(self, utc_day: str, equity_usd: Decimal) -> Decimal:
        """Persist start_equity_usd for utc_day once (preserving baseline across same-day restarts)."""
        assert self._conn is not None and not self.readonly
        cur = self.get_or_init_daily(utc_day)
        if cur.start_equity_usd is not None:
            return cur.start_equity_usd
        with self._conn:
            self._conn.execute(
                "UPDATE daily_state SET start_equity_usd=? WHERE utc_day=? AND start_equity_usd IS NULL",
                (str(equity_usd), utc_day),
            )
        refreshed = self.get_or_init_daily(utc_day)
        assert refreshed.start_equity_usd is not None
        return refreshed.start_equity_usd

    def record_fill(
        self,
        *,
        dedup_key: str,
        ts_ms: int,
        coin: str,
        side: str,
        px: Decimal,
        sz: Decimal,
        reduce_only: bool,
        crossed: bool,
        closed_pnl_usd: Decimal,
        fee_usd: Decimal,
        oid: int | None,
        cloid: str | None,
        slot: str | None,
        mode: str,
    ) -> bool:
        """Atomically persist fill once by dedup_key and update daily PnL/fee/volume totals."""
        assert self._conn is not None and not self.readonly
        utc_day = utc_day_from_ms(ts_ms)
        self.get_or_init_daily(utc_day)
        ntl = px * sz
        net_delta = closed_pnl_usd - fee_usd

        with self._conn:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO fills (
                    dedup_key, ts_ms, coin, side, px, sz, reduce_only, crossed,
                    closed_pnl_usd, fee_usd, oid, cloid, slot, mode
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    dedup_key,
                    int(ts_ms),
                    coin,
                    side,
                    str(px),
                    str(sz),
                    1 if reduce_only else 0,
                    1 if crossed else 0,
                    str(closed_pnl_usd),
                    str(fee_usd),
                    int(oid) if oid is not None else None,
                    cloid,
                    slot,
                    mode,
                ),
            )
            if cur.rowcount != 1:
                return False

            row = self._conn.execute("SELECT * FROM daily_state WHERE utc_day=?", (utc_day,)).fetchone()
            assert row is not None
            new_pnl = Decimal(row["realized_pnl_usd"]) + net_delta
            new_fee = Decimal(row["fees_usd"]) + fee_usd
            maker_vol = Decimal(row["maker_vol_usd"]) + (Decimal("0") if crossed else ntl)
            taker_vol = Decimal(row["taker_vol_usd"]) + (ntl if crossed else Decimal("0"))
            mk_cnt = int(row["maker_fills"]) + (0 if crossed else 1)
            tk_cnt = int(row["taker_fills"]) + (1 if crossed else 0)
            self._conn.execute(
                """
                UPDATE daily_state
                SET realized_pnl_usd=?, fees_usd=?, maker_vol_usd=?, taker_vol_usd=?,
                    maker_fills=?, taker_fills=?
                WHERE utc_day=?
                """,
                (
                    str(new_pnl),
                    str(new_fee),
                    str(maker_vol),
                    str(taker_vol),
                    mk_cnt,
                    tk_cnt,
                    utc_day,
                ),
            )
            meta_key = f"total_realized_pnl_{mode}"
            m_row = self._conn.execute("SELECT value FROM runtime_meta WHERE key=?", (meta_key,)).fetchone()
            if m_row is not None:
                new_total = Decimal(m_row["value"]) + net_delta
            else:
                all_rows = self._conn.execute(
                    "SELECT closed_pnl_usd, fee_usd FROM fills WHERE mode=?", (mode,)
                ).fetchall()
                new_total = sum(
                    (Decimal(r["closed_pnl_usd"]) - Decimal(r["fee_usd"]) for r in all_rows),
                    Decimal("0"),
                )
            self._conn.execute(
                """
                INSERT INTO runtime_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (meta_key, str(new_total)),
            )
        return True

    def upsert_position(
        self,
        *,
        coin: str,
        szi: Decimal,
        entry_px: Decimal,
        opened_ms: int | None,
        updated_ms: int,
    ) -> None:
        assert self._conn is not None and not self.readonly
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO coin_positions (coin, szi, entry_px, opened_ms, updated_ms)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(coin) DO UPDATE SET
                    szi=excluded.szi,
                    entry_px=excluded.entry_px,
                    opened_ms=excluded.opened_ms,
                    updated_ms=excluded.updated_ms
                """,
                (coin, str(szi), str(entry_px), opened_ms, int(updated_ms)),
            )

    def get_positions(self) -> list[StoredPosition]:
        assert self._conn is not None
        rows = self._conn.execute("SELECT * FROM coin_positions ORDER BY coin ASC").fetchall()
        return [
            StoredPosition(
                coin=str(r["coin"]),
                szi=Decimal(r["szi"]),
                entry_px=Decimal(r["entry_px"]),
                opened_ms=int(r["opened_ms"]) if r["opened_ms"] is not None else None,
                updated_ms=int(r["updated_ms"]),
            )
            for r in rows
        ]

    def recent_fills(self, limit: int = 20) -> list[dict[str, Any]]:
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT * FROM fills ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [dict(r) for r in rows]

    def set_halted(self, utc_day: str, reason: str) -> None:
        assert self._conn is not None and not self.readonly
        self.get_or_init_daily(utc_day)
        with self._conn:
            self._conn.execute(
                "UPDATE daily_state SET halted=1, halt_reason=? WHERE utc_day=?",
                (reason, utc_day),
            )

    def get_meta_str(self, key: str) -> str | None:
        assert self._conn is not None
        row = self._conn.execute("SELECT value FROM runtime_meta WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta_str(self, key: str, value: str) -> None:
        assert self._conn is not None and not self.readonly
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO runtime_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (key, str(value)),
            )

    def get_meta_int(self, key: str) -> int | None:
        val = self.get_meta_str(key)
        return int(val) if val is not None else None

    def set_meta_int(self, key: str, value: int) -> None:
        self.set_meta_str(key, str(int(value)))

    def get_total_start_equity(self) -> Decimal | None:
        val = self.get_meta_str("total_start_equity_usd")
        return Decimal(val) if val is not None else None

    def ensure_total_start_equity(self, equity_usd: Decimal) -> Decimal:
        assert self._conn is not None and not self.readonly
        with self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO runtime_meta (key, value) VALUES ('total_start_equity_usd', ?)",
                (str(equity_usd),),
            )
        val = self.get_meta_str("total_start_equity_usd")
        assert val is not None
        return Decimal(val)

    def get_total_realized_pnl_usd(self, mode: str = "live") -> Decimal:
        val = self.get_meta_str(f"total_realized_pnl_{mode}")
        if val is not None:
            return Decimal(val)
        assert self._conn is not None
        rows = self._conn.execute(
            "SELECT closed_pnl_usd, fee_usd FROM fills WHERE mode=?", (mode,)
        ).fetchall()
        total = Decimal("0")
        for r in rows:
            total += Decimal(r["closed_pnl_usd"]) - Decimal(r["fee_usd"])
        return total

    def is_total_halted(self) -> tuple[bool, str | None]:
        halted = self.get_meta_str("total_halted") == "1"
        reason = self.get_meta_str("total_halt_reason")
        return halted, reason

    def set_total_halted(self, reason: str) -> None:
        assert self._conn is not None and not self.readonly
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO runtime_meta (key, value) VALUES ('total_halted', '1')"
            )
            self._conn.execute(
                "INSERT OR IGNORE INTO runtime_meta (key, value) VALUES ('total_halt_reason', ?)",
                (reason,),
            )

    def emit_event(self, event_type: str, payload: dict[str, Any]) -> None:
        rec = {
            "ts_ms": int(time.time() * 1000),
            "event": event_type,
            **payload,
        }
        with self.events_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str, separators=(",", ":")) + "\n")
