"""Offline tests for standardized Carry tape replay simulator (scripts/replay_carry_tape.py)."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import gzip
import json
from pathlib import Path
import subprocess
import sys

import pytest

from src.carry.config import load_carry_plan
from scripts.replay_carry_tape import main as replay_main, replay_tape

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_gz(path: Path, rows: list[dict], *, raw_tail: bytes = b"") -> None:
    payload = "".join(json.dumps(r) + "\n" for r in rows).encode("utf-8")
    compressed = gzip.compress(payload)
    if raw_tail:
        compressed = compressed[:-6] if raw_tail == b"__TRUNCATE_GZ__" else gzip.compress(payload + raw_tail)
    path.write_bytes(compressed)


def _leg(sym: str, v: str, iid: str, ih: int, ns: int, r8: float | None, cr: float | None, b: float, a: float) -> dict:
    return {
        "s": sym, "v": v, "ac": "CRYPTO", "iid": iid, "ih": ih, "ns": ns,
        "r8": r8, "r24": r8, "cr": cr, "mp": 0.5 * (b + a), "b": b, "a": a,
        "v24": 2_000_000.0, "v1": 50_000.0,
    }


def _build_multiday_tape(tape_dir: Path, *, truncate: bool = False) -> int:
    t0 = 1_800_050_400  # 2027-01-15T22:00:00Z
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    _write_gz(
        tape_dir / "slow_snapshots_20270115.jsonl.gz",
        [{"ts": t0, "legs": [
            _leg("SOL", "HL", hl_iid, 1, t0 + 3600, 0.0, 0.0, 99.98, 100.02),
            _leg("SOL", "OKX", okx_iid, 8, t0 + 7200, 2.0, 2.0, 100.13, 100.17),
        ]}],
    )
    _write_gz(
        tape_dir / "fast_bbo_20270115.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.13, "a": 100.17, "m": 100.15},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.96, "a": 99.98, "m": 99.97},
            {"ts": t0 + 2.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
        ],
    )
    t_exit = t0 + 7 * 3600  # 2027-01-16T05:00:00Z (> 6h min_hold)
    _write_gz(
        tape_dir / "slow_snapshots_20270116.jsonl.gz",
        [{"ts": t_exit, "legs": [
            _leg("SOL", "HL", hl_iid, 1, t_exit + 3600, 0.0, 0.0, 99.98, 100.02),
            _leg("SOL", "OKX", okx_iid, 8, t_exit + 7200, 0.1, 0.1, 100.00, 100.04),
        ]}],
    )
    fast2 = [
        {"ts": t_exit + 0.4, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
        {"ts": t_exit + 0.5, "iid": okx_iid, "b": 100.00, "a": 100.04, "m": 100.02},
        {"ts": t_exit + 1.0, "iid": hl_iid, "b": 100.03, "a": 100.05, "m": 100.04},
        {"ts": t_exit + 2.0, "iid": hl_iid, "b": 100.05, "a": 100.07, "m": 100.06},
    ]
    _write_gz(
        tape_dir / "fast_bbo_20270116.jsonl.gz",
        fast2,
        raw_tail=b'{"ts": 1800099999' if truncate else b"",
    )
    if truncate:
        bad = tape_dir / "fast_bbo_20270117.jsonl.gz"
        bad.write_bytes(gzip.compress((json.dumps({"ts": t_exit + 10, "iid": hl_iid, "b": 100.0, "a": 100.02, "m": 100.01}) + "\n").encode())[:-4])
    return t0


def test_replay_multiday_maker_funding_and_net_pnl(tmp_path: Path) -> None:
    tape_dir = tmp_path / "tape"
    tape_dir.mkdir()
    _build_multiday_tape(tape_dir, truncate=False)
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")

    rep = replay_tape(tape_dir=tape_dir, plan=plan, execution_mode="hybrid")
    s = rep["summary"]
    assert s["total_trades"] == 1
    assert s["open_positions_count"] == 0
    assert s["maker_orders_submitted"] == 4 and s["maker_orders_filled"] == 4
    assert s["maker_fill_rate"] == 1.0 and s["win_rate"] == 1.0
    assert D(s["funding_pnl_usd"]) > D("0")
    assert D(s["fee_usd"]) > D("0")
    assert D(s["net_pnl_usd"]) == D(s["price_pnl_usd"]) + D(s["funding_pnl_usd"]) - D(s["fee_usd"])
    assert "HL->OKX" in rep["by_venue_pair"]
    assert "carry_decay" in rep["by_close_reason"]


def test_replay_tolerates_truncated_gzip_and_overrides(tmp_path: Path) -> None:
    tape_dir = tmp_path / "tape_trunc"
    tape_dir.mkdir()
    _build_multiday_tape(tape_dir, truncate=True)
    json_out = tmp_path / "out" / "replay.json"

    rc = replay_main([
        "--tape-dir", str(tape_dir),
        "--config", str(REPO_ROOT / "config" / "carry-paper.toml"),
        "--execution-mode", "dual_taker",
        "--json-out", str(json_out),
    ])
    assert rc == 0
    rep_dt = json.loads(json_out.read_text(encoding="utf-8"))
    assert rep_dt["tape_stats"]["truncated_files"] >= 1
    assert rep_dt["tape_stats"]["skipped_lines"] >= 1
    assert rep_dt["summary"]["total_trades"] == 1
    assert rep_dt["summary"]["maker_orders_submitted"] == 0
    assert rep_dt["summary"]["taker_orders_submitted"] >= 4

    rc_high = replay_main([
        "--tape-dir", str(tape_dir),
        "--config", str(REPO_ROOT / "config" / "carry-paper.toml"),
        "--entry-carry-bps-h", "5.0",
        "--json-out", str(json_out),
    ])
    assert rc_high == 0
    assert json.loads(json_out.read_text(encoding="utf-8"))["summary"]["total_trades"] == 0

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "replay_carry_tape.py"), "--help"],
        capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0 and "--tape-dir" in proc.stdout


def test_replay_dynamic_4h_to_1h_interval_mismatch_not_4x(tmp_path: Path) -> None:
    """ME BYBIT->OKX regression: stale ih=4 with 1h ns rollovers must accrue 1x, not 4x."""
    tape_dir = tmp_path / "tape_me_4h_1h"
    tape_dir.mkdir()
    t_1200 = 1_800_057_600  # 8h-aligned epoch
    hour = 3600
    byb_iid, okx_iid = "MEUSDT-LINEAR.BYBIT", "ME-USDT-SWAP.OKX"

    slow_rows = [
        {
            "ts": t_1200 + 180,
            "legs": [
                _leg("ME", "BYBIT", byb_iid, 4, t_1200 + 4 * hour, -50.0, -200.0, 99.98, 100.02),
                _leg("ME", "OKX", okx_iid, 8, t_1200 + 8 * hour, 0.0, 0.0, 100.18, 100.22),
            ],
        },
        {
            "ts": t_1200 + 300,
            "legs": [
                # Mid-cycle jump to 13:00 while ih stays stale at 4
                _leg("ME", "BYBIT", byb_iid, 4, t_1200 + hour, -50.0, -200.0, 99.98, 100.02),
                _leg("ME", "OKX", okx_iid, 8, t_1200 + 8 * hour, 0.0, 0.0, 100.18, 100.22),
            ],
        },
        {
            "ts": t_1200 + hour - 30,
            "legs": [
                _leg("ME", "BYBIT", byb_iid, 4, t_1200 + hour, -50.0, -200.0, 99.98, 100.02),
                _leg("ME", "OKX", okx_iid, 8, t_1200 + 8 * hour, 0.0, 0.0, 100.18, 100.22),
            ],
        },
        {
            "ts": t_1200 + hour + 30,
            "legs": [
                _leg("ME", "BYBIT", byb_iid, 4, t_1200 + 2 * hour, -50.0, -200.0, 99.98, 100.02),
                _leg("ME", "OKX", okx_iid, 8, t_1200 + 8 * hour, 0.0, 0.0, 100.18, 100.22),
            ],
        },
        {
            "ts": t_1200 + 2 * hour + 30,
            "legs": [
                _leg("ME", "BYBIT", byb_iid, 4, t_1200 + 3 * hour, -50.0, -200.0, 99.98, 100.02),
                _leg("ME", "OKX", okx_iid, 8, t_1200 + 8 * hour, 0.0, 0.0, 100.18, 100.22),
            ],
        },
        {
            "ts": t_1200 + 3 * hour + 30,
            "legs": [
                _leg("ME", "BYBIT", byb_iid, 4, t_1200 + 4 * hour, -50.0, -200.0, 99.98, 100.02),
                _leg("ME", "OKX", okx_iid, 8, t_1200 + 8 * hour, 0.0, 0.0, 100.18, 100.22),
            ],
        },
        {
            "ts": t_1200 + 3 * hour + 1800,
            "legs": [
                _leg("ME", "BYBIT", byb_iid, 1, t_1200 + 4 * hour, 0.0, 0.0, 100.08, 100.12),
                _leg("ME", "OKX", okx_iid, 8, t_1200 + 8 * hour, 0.0, 0.0, 100.08, 100.12),
            ],
        },
    ]
    _write_gz(tape_dir / "slow_snapshots_20270116.jsonl.gz", slow_rows)
    _write_gz(
        tape_dir / "fast_bbo_20270116.jsonl.gz",
        [
            {"ts": t_1200 + 180.5, "iid": byb_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t_1200 + 180.6, "iid": okx_iid, "b": 100.18, "a": 100.22, "m": 100.20},
            {"ts": t_1200 + 3 * hour + 1800.5, "iid": byb_iid, "b": 100.08, "a": 100.12, "m": 100.10},
            {"ts": t_1200 + 3 * hour + 1800.6, "iid": okx_iid, "b": 100.08, "a": 100.12, "m": 100.10},
        ],
    )

    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(
        base_plan,
        policy=replace(base_plan.policy, min_hold_h=3),
        risk=replace(base_plan.risk, leg_notional_usd=D("100.10"), slice_usd=D("100.10")),
    )
    rep = replay_tape(tape_dir=tape_dir, plan=plan, execution_mode="dual_taker")
    assert rep["summary"]["total_trades"] == 1
    assert D(rep["summary"]["funding_pnl_usd"]) == D("6.0000")
    assert rep["diagnostics"]["funding_interval_mismatch_adjustments"] == 3
    assert rep["diagnostics"]["funding_r8_fallback_settlements"] == 0
    trade = rep["trades"][0]
    assert trade["funding_interval_adjustments"] == 3
    assert trade["funding_r8_fallback_count"] == 0
    assert trade["funding_used_r8_fallback"] is False


def test_replay_stale_ns_deferred_rollover_and_r8_fallback(tmp_path: Path) -> None:
    """BIGTIME OKX->HL regression: stale ns rollover + cr=None r8 fallback + close/EOF flush."""
    t_1200 = 1_800_057_600
    hour = 3600
    okx_iid, hl_iid = "BIGTIME-USDT-SWAP.OKX", "BIGTIME-USD-PERP.HYPERLIQUID"
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(
        base_plan,
        policy=replace(base_plan.policy, min_hold_h=1),
        risk=replace(base_plan.risk, leg_notional_usd=D("100.10"), slice_usd=D("100.10")),
    )

    # 1) Full sequence through 12:00 (ih=4->2, stale ns 3m) and 13:00 (ih=2->1, stale ns 3m)
    tape_full = tmp_path / "tape_bigtime_full"
    tape_full.mkdir()
    _write_gz(
        tape_full / "slow_snapshots_20270116.jsonl.gz",
        [
            {
                "ts": t_1200 - 1800,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 4, t_1200, -80.0, None, 99.98, 100.02),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            {
                "ts": t_1200 - 60,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 4, t_1200, -80.0, None, 99.98, 100.02),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            # Stale ns == 12:00 for 2 snapshots (must defer and preserve pre-settlement r8=-80.0)
            {
                "ts": t_1200 + 35,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 4, t_1200, -75.0, None, 99.98, 100.02),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200 + hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            {
                "ts": t_1200 + 95,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 4, t_1200, -72.0, None, 99.98, 100.02),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200 + hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            # Rollover at 12:03:35 -> 13:00 (dt=1h, ih drops 4->2)
            {
                "ts": t_1200 + 215,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 2, t_1200 + hour, -70.0, None, 99.98, 100.02),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200 + hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            # Stale ns == 13:00 at 13:00:35, then rollover at 13:03:35 -> 14:00 (ih drops 2->1)
            {
                "ts": t_1200 + hour + 35,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 2, t_1200 + hour, -65.0, None, 99.98, 100.02),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200 + 2 * hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            {
                "ts": t_1200 + hour + 215,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 1, t_1200 + 2 * hour, -60.0, None, 99.98, 100.02),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200 + 2 * hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            # Exit at 13:30
            {
                "ts": t_1200 + hour + 1800,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 1, t_1200 + 2 * hour, 0.0, 0.0, 100.08, 100.12),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200 + 2 * hour, 0.0, 0.0, 100.08, 100.12),
                ],
            },
        ],
    )
    _write_gz(
        tape_full / "fast_bbo_20270116.jsonl.gz",
        [
            {"ts": t_1200 - 1799.5, "iid": okx_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t_1200 - 1799.4, "iid": hl_iid, "b": 100.18, "a": 100.22, "m": 100.20},
            {"ts": t_1200 + hour + 1800.5, "iid": okx_iid, "b": 100.08, "a": 100.12, "m": 100.10},
            {"ts": t_1200 + hour + 1800.6, "iid": hl_iid, "b": 100.08, "a": 100.12, "m": 100.10},
        ],
    )
    rep_full = replay_tape(tape_dir=tape_full, plan=plan, execution_mode="dual_taker")
    assert rep_full["summary"]["total_trades"] == 1
    assert D(rep_full["summary"]["funding_pnl_usd"]) == D("1.5000")
    assert rep_full["diagnostics"]["funding_interval_mismatch_adjustments"] == 2
    assert rep_full["diagnostics"]["funding_r8_fallback_settlements"] == 2
    t_full = rep_full["trades"][0]
    assert t_full["funding_interval_adjustments"] == 2
    assert t_full["funding_r8_fallback_count"] == 2
    assert t_full["funding_used_r8_fallback"] is True

    # 2) Close happens while 12:00 settlement is still pending; rollover at 12:03:35 updates closed trade to 1x
    tape_close_pend = tmp_path / "tape_bigtime_close_pending"
    tape_close_pend.mkdir()
    _write_gz(
        tape_close_pend / "slow_snapshots_20270116.jsonl.gz",
        [
            {
                "ts": t_1200 - 4000,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 4, t_1200, -80.0, None, 99.98, 100.02),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200 - hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            {
                "ts": t_1200 + 35,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 4, t_1200, -80.0, None, 99.98, 100.02),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200 + hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            {
                "ts": t_1200 + 120,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 4, t_1200, 0.0, 0.0, 100.08, 100.12),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200 + hour, 0.0, 0.0, 100.08, 100.12),
                ],
            },
            {
                "ts": t_1200 + 215,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 2, t_1200 + hour, 0.0, 0.0, 100.08, 100.12),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200 + hour, 0.0, 0.0, 100.08, 100.12),
                ],
            },
        ],
    )
    _write_gz(
        tape_close_pend / "fast_bbo_20270116.jsonl.gz",
        [
            {"ts": t_1200 - 3999.5, "iid": okx_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t_1200 - 3999.4, "iid": hl_iid, "b": 100.18, "a": 100.22, "m": 100.20},
            {"ts": t_1200 + 120.5, "iid": okx_iid, "b": 100.08, "a": 100.12, "m": 100.10},
            {"ts": t_1200 + 120.6, "iid": hl_iid, "b": 100.08, "a": 100.12, "m": 100.10},
        ],
    )
    rep_cp = replay_tape(tape_dir=tape_close_pend, plan=plan, execution_mode="dual_taker")
    assert rep_cp["summary"]["total_trades"] == 1
    assert D(rep_cp["summary"]["funding_pnl_usd"]) == D("0.8000")
    t_cp = rep_cp["trades"][0]
    assert D(t_cp["net_pnl_usd"]) == D(t_cp["price_pnl_usd"]) + D("0.8000") - D(t_cp["fee_usd"])
    assert t_cp["funding_interval_adjustments"] == 1
    assert t_cp["funding_used_r8_fallback"] is True

    # 3) Tape EOF while settlement is still pending flushes cleanly onto open position
    tape_eof = tmp_path / "tape_bigtime_eof"
    tape_eof.mkdir()
    _write_gz(
        tape_eof / "slow_snapshots_20270116.jsonl.gz",
        [
            {
                "ts": t_1200 - 1800,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 4, t_1200, -80.0, None, 99.98, 100.02),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            {
                "ts": t_1200 + 35,
                "legs": [
                    _leg("BIGTIME", "OKX", okx_iid, 4, t_1200, -80.0, None, 99.98, 100.02),
                    _leg("BIGTIME", "HL", hl_iid, 1, t_1200 + hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
        ],
    )
    _write_gz(
        tape_eof / "fast_bbo_20270116.jsonl.gz",
        [
            {"ts": t_1200 - 1799.5, "iid": okx_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t_1200 - 1799.4, "iid": hl_iid, "b": 100.18, "a": 100.22, "m": 100.20},
        ],
    )
    rep_eof = replay_tape(tape_dir=tape_eof, plan=plan, execution_mode="dual_taker")
    assert rep_eof["summary"]["open_positions_count"] == 1
    assert D(rep_eof["open_positions"][0]["funding_pnl_usd"]) > D("0")
    assert rep_eof["open_positions"][0]["funding_used_r8_fallback"] is True


def test_replay_clean_interval_shortening_and_lengthening_no_false_adjustments(tmp_path: Path) -> None:
    """Clean 4h->1h shortening and 1h->4h lengthening must accrue exact hours with 0 adjustments."""
    t_0800 = 1_800_057_600 - 4 * 3600
    hour = 3600
    byb_iid, hl_iid = "FOOUSDT-LINEAR.BYBIT", "FOO-USD-PERP.HYPERLIQUID"
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(
        base_plan,
        policy=replace(base_plan.policy, min_hold_h=1),
        risk=replace(base_plan.risk, leg_notional_usd=D("100.10"), slice_usd=D("100.10")),
    )

    # A) Clean 4h->1h after observed 4h cycle: 08:00 (4h) -> 12:00 (4h) switches to 13:00 (1h)
    tape_short = tmp_path / "tape_clean_short"
    tape_short.mkdir()
    short_rows = [
        {
            "ts": t_0800 - 1800,
            "legs": [
                _leg("FOO", "BYBIT", byb_iid, 4, t_0800, -10.0, -10.0, 99.98, 100.02),
                _leg("FOO", "HL", hl_iid, 1, t_0800, 0.0, 0.0, 100.18, 100.22),
            ],
        },
        {
            "ts": t_0800 + 30,
            "legs": [
                _leg("FOO", "BYBIT", byb_iid, 4, t_0800 + 4 * hour, -10.0, -10.0, 99.98, 100.02),
                _leg("FOO", "HL", hl_iid, 1, t_0800 + hour, 0.0, 0.0, 100.18, 100.22),
            ],
        },
    ]
    for off_s in range(1800, 4 * hour, 1800):
        short_rows.append(
            {
                "ts": t_0800 + off_s,
                "legs": [
                    _leg("FOO", "BYBIT", byb_iid, 4, t_0800 + 4 * hour, -10.0, -10.0, 99.98, 100.02),
                    _leg("FOO", "HL", hl_iid, 1, t_0800 + ((off_s // hour) + 1) * hour, 0.0, 0.0, 100.18, 100.22),
                ],
            }
        )
    short_rows.extend(
        [
            {
                "ts": t_0800 + 4 * hour - 30,
                "legs": [
                    _leg("FOO", "BYBIT", byb_iid, 4, t_0800 + 4 * hour, -10.0, -10.0, 99.98, 100.02),
                    _leg("FOO", "HL", hl_iid, 1, t_0800 + 4 * hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            {
                "ts": t_0800 + 4 * hour + 30,
                "legs": [
                    # 12:00 settles full 4h (08:00->12:00), then switches to 1h -> 13:00
                    _leg("FOO", "BYBIT", byb_iid, 1, t_0800 + 5 * hour, -10.0, -10.0, 99.98, 100.02),
                    _leg("FOO", "HL", hl_iid, 1, t_0800 + 5 * hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            {
                "ts": t_0800 + 5 * hour + 30,
                "legs": [
                    _leg("FOO", "BYBIT", byb_iid, 1, t_0800 + 6 * hour, -10.0, -10.0, 99.98, 100.02),
                    _leg("FOO", "HL", hl_iid, 1, t_0800 + 6 * hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            {
                "ts": t_0800 + 5 * hour + 1800,
                "legs": [
                    _leg("FOO", "BYBIT", byb_iid, 1, t_0800 + 6 * hour, 0.0, 0.0, 100.08, 100.12),
                    _leg("FOO", "HL", hl_iid, 1, t_0800 + 6 * hour, 0.0, 0.0, 100.08, 100.12),
                ],
            },
        ]
    )
    _write_gz(tape_short / "slow_snapshots_20270116.jsonl.gz", short_rows)
    _write_gz(
        tape_short / "fast_bbo_20270116.jsonl.gz",
        [
            {"ts": t_0800 - 1799.5, "iid": byb_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t_0800 - 1799.4, "iid": hl_iid, "b": 100.18, "a": 100.22, "m": 100.20},
            {"ts": t_0800 + 5 * hour + 1800.5, "iid": byb_iid, "b": 100.08, "a": 100.12, "m": 100.10},
            {"ts": t_0800 + 5 * hour + 1800.6, "iid": hl_iid, "b": 100.08, "a": 100.12, "m": 100.10},
        ],
    )
    rep_s = replay_tape(tape_dir=tape_short, plan=plan, execution_mode="dual_taker")
    assert rep_s["summary"]["total_trades"] == 1
    # 08:00 (4h = +0.40) + 12:00 (4h = +0.40) + 13:00 (1h = +0.10) = +0.9000
    assert D(rep_s["summary"]["funding_pnl_usd"]) == D("0.9000")
    assert rep_s["diagnostics"]["funding_interval_mismatch_adjustments"] == 0

    # B) Clean 1h->4h lengthening: 15:00 (1h) -> 16:00 (1h) switches to 20:00 (4h) -> 20:00 (4h)
    t_1500 = t_0800 + 7 * hour
    tape_long = tmp_path / "tape_clean_long"
    tape_long.mkdir()
    long_rows = [
        {
            "ts": t_1500 - 1800,
            "legs": [
                _leg("FOO", "BYBIT", byb_iid, 1, t_1500, -10.0, -10.0, 99.98, 100.02),
                _leg("FOO", "HL", hl_iid, 1, t_1500, 0.0, 0.0, 100.18, 100.22),
            ],
        },
        {
            "ts": t_1500 + 30,
            "legs": [
                _leg("FOO", "BYBIT", byb_iid, 1, t_1500 + hour, -10.0, -10.0, 99.98, 100.02),
                _leg("FOO", "HL", hl_iid, 1, t_1500 + hour, 0.0, 0.0, 100.18, 100.22),
            ],
        },
        {
            "ts": t_1500 + hour - 30,
            "legs": [
                _leg("FOO", "BYBIT", byb_iid, 1, t_1500 + hour, -10.0, -10.0, 99.98, 100.02),
                _leg("FOO", "HL", hl_iid, 1, t_1500 + hour, 0.0, 0.0, 100.18, 100.22),
            ],
        },
        {
            "ts": t_1500 + hour + 30,
            "legs": [
                _leg("FOO", "BYBIT", byb_iid, 4, t_1500 + 5 * hour, -10.0, -10.0, 99.98, 100.02),
                _leg("FOO", "HL", hl_iid, 1, t_1500 + 2 * hour, 0.0, 0.0, 100.18, 100.22),
            ],
        },
    ]
    for off_s in range(hour + 1800, 5 * hour, 1800):
        long_rows.append(
            {
                "ts": t_1500 + off_s,
                "legs": [
                    _leg("FOO", "BYBIT", byb_iid, 4, t_1500 + 5 * hour, -10.0, -10.0, 99.98, 100.02),
                    _leg("FOO", "HL", hl_iid, 1, t_1500 + ((off_s // hour) + 1) * hour, 0.0, 0.0, 100.18, 100.22),
                ],
            }
        )
    long_rows.extend(
        [
            {
                "ts": t_1500 + 5 * hour - 30,
                "legs": [
                    _leg("FOO", "BYBIT", byb_iid, 4, t_1500 + 5 * hour, -10.0, -10.0, 99.98, 100.02),
                    _leg("FOO", "HL", hl_iid, 1, t_1500 + 5 * hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            {
                "ts": t_1500 + 5 * hour + 30,
                "legs": [
                    _leg("FOO", "BYBIT", byb_iid, 4, t_1500 + 9 * hour, -10.0, -10.0, 99.98, 100.02),
                    _leg("FOO", "HL", hl_iid, 1, t_1500 + 6 * hour, 0.0, 0.0, 100.18, 100.22),
                ],
            },
            {
                "ts": t_1500 + 5 * hour + 1800,
                "legs": [
                    _leg("FOO", "BYBIT", byb_iid, 4, t_1500 + 9 * hour, 0.0, 0.0, 100.08, 100.12),
                    _leg("FOO", "HL", hl_iid, 1, t_1500 + 6 * hour, 0.0, 0.0, 100.08, 100.12),
                ],
            },
        ]
    )
    _write_gz(tape_long / "slow_snapshots_20270116.jsonl.gz", long_rows)
    _write_gz(
        tape_long / "fast_bbo_20270116.jsonl.gz",
        [
            {"ts": t_1500 - 1799.5, "iid": byb_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t_1500 - 1799.4, "iid": hl_iid, "b": 100.18, "a": 100.22, "m": 100.20},
            {"ts": t_1500 + 5 * hour + 1800.5, "iid": byb_iid, "b": 100.08, "a": 100.12, "m": 100.10},
            {"ts": t_1500 + 5 * hour + 1800.6, "iid": hl_iid, "b": 100.08, "a": 100.12, "m": 100.10},
        ],
    )
    rep_l = replay_tape(tape_dir=tape_long, plan=plan, execution_mode="dual_taker")
    assert rep_l["summary"]["total_trades"] == 1
    # 15:00 (1h = +0.10) + 16:00 (1h = +0.10) + 20:00 (4h = +0.40) = +0.6000
    assert D(rep_l["summary"]["funding_pnl_usd"]) == D("0.6000")
    assert rep_l["diagnostics"]["funding_interval_mismatch_adjustments"] == 0
