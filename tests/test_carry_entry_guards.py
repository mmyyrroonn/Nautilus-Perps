"""Unit and integration tests for Issue #203: c_live gate, extreme leg funding & price range guards."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import gzip
import json
from pathlib import Path
import time
from typing import Any

import pytest

from scripts.replay_carry_tape import main as replay_main, replay_tape
from src.carry.config import CarryConfigError, CarryPolicy, load_carry_plan
from src.carry.funding_feed import HOUR, LegMarketInfo
from src.carry.ledger import CarryLedger
from src.carry.limits import LimitValidationError
from src.carry.recorder import CarryRecorder
from src.carry.runtime import _create_carry_strategy
from src.carry.signal import (
    InstrumentSpec,
    MarkPriceWindowTracker,
    check_entry_extreme_leg_funding_gate,
    check_entry_live_carry_gate,
    check_entry_price_range_gate,
    evaluate_entry_candidates,
    evaluate_watch_candidates,
)

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_leg(
    venue: str,
    symbol: str,
    *,
    asset_class: str = "CRYPTO",
    interval_h: int = 1,
    next_settle_ts: int = 1_800_003_600,
    r8: float | None = 0.0,
    r24: float | None = 0.0,
    cur_rate: float | None = None,
    pred_rate: float | None = None,
    bid: float = 99.98,
    ask: float = 100.02,
    mark_price: float | None = None,
    vol24: float = 2_000_000.0,
    oi_usd: float | None = 1_000_000.0,
    fetched_ts: int = 1_800_000_000,
) -> LegMarketInfo:
    iid_map = {
        "HL": f"{symbol}-USD-PERP.HYPERLIQUID",
        "LIGHTER": f"{symbol}-PERP.LIGHTER",
        "OKX": f"{symbol}-USDT-SWAP.OKX",
        "BYBIT": f"{symbol}USDT-LINEAR.BYBIT",
        "BITGET": f"{symbol}USDT-PERP.BITGET",
        "BINANCE": f"{symbol}USDT-PERP.BINANCE",
        "GATE": f"{symbol}_USDT-PERP.GATE",
    }
    mid = 0.5 * (bid + ask)
    return LegMarketInfo(
        venue=venue,
        symbol=symbol,
        raw_symbol=symbol,
        instrument_id=iid_map[venue],
        asset_class=asset_class,
        interval_h=interval_h,
        next_settle_ts=next_settle_ts,
        r8_bps_h=r8,
        r24_bps_h=r24,
        current_rate_bps_h=r8 if cur_rate is None else cur_rate,
        mark_price=mid if mark_price is None else mark_price,
        prev_1h_price=None,
        bid=bid,
        ask=ask,
        vol24_usd=vol24,
        vol1h_usd=50_000.0,
        fetched_ts=fetched_ts,
        oi_usd=oi_usd,
        predicted_rate_bps_h=pred_rate,
    )


def _write_gz(path: Path, rows: list[dict[str, Any]]) -> None:
    payload = "".join(json.dumps(r) + "\n" for r in rows).encode("utf-8")
    path.write_bytes(gzip.compress(payload))


def test_entry_guards_config_validation_and_fingerprint_invariance(tmp_path: Path) -> None:
    default_pol = CarryPolicy()
    assert default_pol.min_live_carry_bps_h == D("0")
    assert default_pol.max_abs_leg_funding_bps_h == D("0")
    assert default_pol.max_entry_price_range_pct == D("0")
    assert default_pol.price_range_window_mins == 0

    base_dir = Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry")
    unchanged_hashes = {
        "carry-paper.toml": (
            "paper.sqlite3",
            "8a000727ac1d0ca2f466ac61c3237c20837bfe2557490b02cffa9542427b7481",
            "1e468c8d13471bb5042aa2b6a09292a57162080642f9588391ab929fd4af51b7",
        ),
        "carry-paper-bitget.toml": (
            "paper-bitget.sqlite3",
            "f704411754bd2e38351f0611b30b37add00aadb1d84280ad3359072ccabc8a84",
            "ed7eba3855bc5fc2c4b777a697f97c309b57f0847c7ac870897044b0ecb347ab",
        ),
        "carry-paper-gate.toml": (
            "paper-gate.sqlite3",
            "df25a458172843194323fc36fd47c419499af385837d8c4bc0b401fd92b244e8",
            "c4ce39654987391d2d10cb642396afc6809cbcc77e5faa1bac8f4dd7078b565c",
        ),
    }
    for cfg_name, (db_name, exp_fp, exp_leg_fp) in unchanged_hashes.items():
        plan = load_carry_plan(REPO_ROOT / "config" / cfg_name)
        assert plan.policy.min_live_carry_bps_h == D("0")
        assert plan.policy.max_abs_leg_funding_bps_h == D("0")
        assert plan.policy.max_entry_price_range_pct == D("0")
        assert plan.policy.price_range_window_mins == 0
        norm = replace(plan, state_path=base_dir / db_name)
        assert norm.fingerprint() == exp_fp
        assert norm.legacy_fingerprint() == exp_leg_fp

    # Explicit disabled defaults preserve identical fingerprint & legacy_fingerprint across configs.
    for cfg_name in ("carry-paper.toml", "carry-paper-bitget.toml", "carry-paper-gate.toml"):
        base_plan = load_carry_plan(REPO_ROOT / "config" / cfg_name)
        base_txt = (REPO_ROOT / "config" / cfg_name).read_text(encoding="utf-8")
        for z_str, z_int in (('"0"', "0"), ('"0.00"', "0"), ("0", "0")):
            cfg_dis = tmp_path / f"{cfg_name}_{z_str}.toml"
            cfg_dis.write_text(
                base_txt.replace(
                    'min_24h_vol_usd = "500000"',
                    (
                        'min_24h_vol_usd = "500000"\n'
                        f"min_live_carry_bps_h = {z_str}\n"
                        f"max_abs_leg_funding_bps_h = {z_str}\n"
                        f"max_entry_price_range_pct = {z_str}\n"
                        f"price_range_window_mins = {z_int}"
                    ),
                ),
                encoding="utf-8",
            )
            p_dis = load_carry_plan(cfg_dis)
            assert replace(p_dis, state_path=base_plan.state_path).fingerprint() == base_plan.fingerprint()
            assert replace(p_dis, state_path=base_plan.state_path).legacy_fingerprint() == base_plan.legacy_fingerprint()

    # Stripping #203 additions from carry-paper-7v.toml reproduces exact origin/main (3b23f27) 7V hashes
    # while preserving #212 basis-harvest / edge-ratio settings.
    plan_7v = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")
    plan_live = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    for p_7v in (plan_7v, plan_live):
        assert p_7v.policy.asset_classes == ("CRYPTO",)
        assert p_7v.policy.basis_harvest_min_net_bps == D("25")
        assert p_7v.policy.basis_harvest_horizon_h == D("4")
        assert p_7v.policy.basis_harvest_confirm_secs == 10
        assert p_7v.policy.basis_harvest_bounce_cooldown_secs == 60
        assert p_7v.policy.basis_harvest_reentry_cooldown_mins == 30
        assert p_7v.policy.entry_min_edge_cost_ratio == D("0.9")
        assert p_7v.policy.min_live_carry_bps_h == D("0.75")
        assert p_7v.policy.prefer_predicted_funding_rate is True
        assert p_7v.policy.max_abs_leg_funding_bps_h == D("15")
        assert p_7v.policy.max_entry_price_range_pct == D("10")
        assert p_7v.policy.price_range_window_mins == 120
    norm_live = replace(plan_live, state_path=base_dir / "live.sqlite3")
    assert norm_live.fingerprint() == "293a9533d390c6bd481e913e433ad0aad2fb6be44f8731b4fc611619551ed522"
    assert norm_live.legacy_fingerprint() == "20b83d24fec56c52049bd63977321d5048eb2fdb32d1132376638bf3bc63d846"
    pre203_7v = replace(
        plan_7v,
        state_path=base_dir / "paper-7v.sqlite3",
        policy=replace(
            plan_7v.policy,
            asset_classes=("CRYPTO", "RWA"),
            prefer_predicted_funding_rate=False,
            min_live_carry_bps_h=D("0"),
            max_abs_leg_funding_bps_h=D("0"),
            max_entry_price_range_pct=D("0"),
            price_range_window_mins=0,
            dex_default_spread_bps=D("0"),
        ),
        runtime=replace(
            plan_7v.runtime,
            regular_close_maker_requote_secs=0,
            regular_close_maker_max_attempts=0,
            maker_price_improve_ticks=0,
            basis_harvest_maker_timeout_revert=False,
            maker_requote_preserve_queue=False,
        ),
    )
    assert pre203_7v.fingerprint() == "b061f379f26486d43ee674d0b3b0dc7246d5829f118c68ec91209d678822a06d"
    assert pre203_7v.legacy_fingerprint() == "4dd87c73b9ed68d1e263f68074eddc7f80ecd5f5d509a5bf450c7f9e4c42763d"

    # Enabling each individual opt-in guard changes fingerprint().
    paper_base = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    paper_txt = (REPO_ROOT / "config" / "carry-paper.toml").read_text(encoding="utf-8")
    for snippet in (
        'min_live_carry_bps_h = "0.75"',
        'max_abs_leg_funding_bps_h = "15"',
        'max_entry_price_range_pct = "10"\nprice_range_window_mins = 120',
    ):
        cfg_en = tmp_path / "en.toml"
        cfg_en.write_text(
            paper_txt.replace('min_24h_vol_usd = "500000"', f'min_24h_vol_usd = "500000"\n{snippet}'),
            encoding="utf-8",
        )
        p_en = load_carry_plan(cfg_en)
        assert replace(p_en, state_path=paper_base.state_path).fingerprint() != paper_base.fingerprint()

    # Invalid decimals and coupled constraints fail closed.
    for key in ("min_live_carry_bps_h", "max_abs_leg_funding_bps_h", "max_entry_price_range_pct"):
        for bad in ('"-0.1"', '"NaN"', "true", '"abc"', "1.5"):
            cfg_bad = tmp_path / "bad_dec.toml"
            cfg_bad.write_text(
                paper_txt.replace('min_24h_vol_usd = "500000"', f'min_24h_vol_usd = "500000"\n{key} = {bad}'),
                encoding="utf-8",
            )
            with pytest.raises((LimitValidationError, CarryConfigError)):
                load_carry_plan(cfg_bad)

    for bad_win in ("-1", "1441", "true", '"60"', "12.5"):
        cfg_bw = tmp_path / "bad_win.toml"
        cfg_bw.write_text(
            paper_txt.replace(
                'min_24h_vol_usd = "500000"',
                f'min_24h_vol_usd = "500000"\nprice_range_window_mins = {bad_win}',
            ),
            encoding="utf-8",
        )
        with pytest.raises(CarryConfigError):
            load_carry_plan(cfg_bw)

    # min_live_carry_bps_h < exit_carry_8h_bps_h fails when > 0; == exit_carry_8h_bps_h is allowed.
    cfg_lt_exit = tmp_path / "lt_exit.toml"
    cfg_lt_exit.write_text(
        paper_txt.replace('min_24h_vol_usd = "500000"', 'min_24h_vol_usd = "500000"\nmin_live_carry_bps_h = "0.20"'),
        encoding="utf-8",
    )
    with pytest.raises(CarryConfigError, match="min_live_carry_bps_h"):
        load_carry_plan(cfg_lt_exit)

    cfg_eq_exit = tmp_path / "eq_exit.toml"
    cfg_eq_exit.write_text(
        paper_txt.replace('min_24h_vol_usd = "500000"', 'min_24h_vol_usd = "500000"\nmin_live_carry_bps_h = "0.25"'),
        encoding="utf-8",
    )
    assert load_carry_plan(cfg_eq_exit).policy.min_live_carry_bps_h == D("0.25")

    # Coupled price range pct vs window mins must both be > 0 or both 0.
    for snippet in ('max_entry_price_range_pct = "10"', "price_range_window_mins = 120"):
        cfg_uncoupled = tmp_path / "uncoupled.toml"
        cfg_uncoupled.write_text(
            paper_txt.replace('min_24h_vol_usd = "500000"', f'min_24h_vol_usd = "500000"\n{snippet}'),
            encoding="utf-8",
        )
        with pytest.raises(CarryConfigError, match="price_range_window_mins"):
            load_carry_plan(cfg_uncoupled)

    # Enabled window must be >= 2 * slow_poll_secs to avoid permanent cold-start warmup.
    cfg_short_win = tmp_path / "short_win.toml"
    cfg_short_win.write_text(
        paper_txt.replace(
            'min_24h_vol_usd = "500000"',
            'min_24h_vol_usd = "500000"\nmax_entry_price_range_pct = "10"\nprice_range_window_mins = 1',
        ),
        encoding="utf-8",
    )
    with pytest.raises(CarryConfigError, match="slow_poll_secs"):
        load_carry_plan(cfg_short_win)

    cfg_slow120 = tmp_path / "slow120_win3.toml"
    cfg_slow120.write_text(
        paper_txt.replace(
            'min_24h_vol_usd = "500000"',
            'min_24h_vol_usd = "500000"\nmax_entry_price_range_pct = "10"\nprice_range_window_mins = 3',
        ).replace("slow_poll_secs = 60", "slow_poll_secs = 120"),
        encoding="utf-8",
    )
    with pytest.raises(CarryConfigError, match="slow_poll_secs"):
        load_carry_plan(cfg_slow120)

    cfg_min_valid = tmp_path / "valid_min_win.toml"
    cfg_min_valid.write_text(
        paper_txt.replace(
            'min_24h_vol_usd = "500000"',
            'min_24h_vol_usd = "500000"\nmax_entry_price_range_pct = "10"\nprice_range_window_mins = 2',
        ),
        encoding="utf-8",
    )
    assert load_carry_plan(cfg_min_valid).policy.price_range_window_mins == 2

    cfg_slow25_win1 = tmp_path / "slow25_win1.toml"
    cfg_slow25_win1.write_text(
        paper_txt.replace(
            'min_24h_vol_usd = "500000"',
            'min_24h_vol_usd = "500000"\nmax_entry_price_range_pct = "10"\nprice_range_window_mins = 1',
        ).replace("slow_poll_secs = 60", "slow_poll_secs = 25"),
        encoding="utf-8",
    )
    plan_slow25 = load_carry_plan(cfg_slow25_win1)
    assert plan_slow25.policy.price_range_window_mins == 1
    assert plan_slow25.runtime.slow_poll_secs == 25
    short_tracker = MarkPriceWindowTracker(window_mins=plan_slow25.policy.price_range_window_mins)
    assert short_tracker.effective_min_warmup_secs(60) == 30
    assert short_tracker.effective_min_warmup_secs(120) == 60
    assert short_tracker.effective_min_warmup_secs(7200) == 900
    t_base = 1_800_000_000
    w_hl = _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, mark_price=100.0)
    w_okx = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=t_base + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, mark_price=100.2)
    short_tracker.observe_snapshot({"SOL": {"HL": w_hl, "OKX": w_okx}}, now_s=t_base)
    assert check_entry_price_range_gate(w_hl, w_okx, plan_slow25.policy, price_window_tracker=short_tracker, now_s=t_base) == "price_range_warmup"
    short_tracker.observe_snapshot({"SOL": {"HL": w_hl, "OKX": w_okx}}, now_s=t_base + 25)
    assert check_entry_price_range_gate(w_hl, w_okx, plan_slow25.policy, price_window_tracker=short_tracker, now_s=t_base + 25) == "price_range_warmup"
    for dt_s in (50, 75, 100):
        short_tracker.observe_snapshot({"SOL": {"HL": w_hl, "OKX": w_okx}}, now_s=t_base + dt_s)
        assert check_entry_price_range_gate(w_hl, w_okx, plan_slow25.policy, price_window_tracker=short_tracker, now_s=t_base + dt_s) is None


def test_live_carry_gate_and_decimal_boundary() -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    now_s = 1_800_000_000

    # 1. Legacy disabled mode (min_live_carry_bps_h == 0): missing cr passes, < exit (0.25) rejected.
    leg_l_miss = replace(_make_leg("HL", "SOL", r8=0.0, r24=0.0, bid=99.98, ask=100.02), current_rate_bps_h=None)
    leg_s_ok = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, bid=100.18, ask=100.22)
    assert check_entry_live_carry_gate(leg_l_miss, leg_s_ok, plan.policy) is None

    leg_l_0 = _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, bid=99.98, ask=100.02)
    leg_s_decayed = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=0.20, bid=100.18, ask=100.22)
    assert check_entry_live_carry_gate(leg_l_0, leg_s_decayed, plan.policy) == "low_live_carry"

    # 2. Enabled mode (0.75): blocks decayed c_live (< 0.75) even though r8/r24 are 2.0; fails closed on missing cr (never uses r8).
    pol_live = replace(plan.policy, min_live_carry_bps_h=D("0.75"))
    leg_s_lag = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=0.50, bid=100.18, ask=100.22)
    assert check_entry_live_carry_gate(leg_l_0, leg_s_lag, pol_live) == "low_live_carry"
    assert check_entry_live_carry_gate(leg_l_miss, leg_s_ok, pol_live) == "live_rate_missing"
    assert check_entry_live_carry_gate(replace(leg_l_0, current_rate_bps_h=float("nan")), leg_s_ok, pol_live) == "live_rate_missing"

    skips_low: dict[str, int] = {}
    snap_lag = {"SOL": {"HL": leg_l_0, "OKX": leg_s_lag}}
    assert (
        evaluate_entry_candidates(
            snap_lag,
            open_symbols=set(),
            venue_notional_used={},
            excluded_symbols=set(),
            policy=pol_live,
            risk=plan.risk,
            now_s=now_s,
            skip_reasons_out=skips_low,
        )
        == []
    )
    assert skips_low == {"low_live_carry": 1}
    # Watchlist telemetry remains unaffected by strict live_carry gate.
    watch = evaluate_watch_candidates(
        snap_lag, strict_candidates=[], open_symbols=set(), excluded_symbols=set(), policy=pol_live, top_k=10
    )
    assert [w.symbol for w in watch] == ["SOL"]

    # 3. prefer_predicted_funding_rate=True prefers pr when present, falls back to cr when pr is absent, still never falls back to r8.
    pol_pred = replace(pol_live, prefer_predicted_funding_rate=True)
    leg_s_pr_bad = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, pred_rate=0.4, bid=100.18, ask=100.22)
    assert check_entry_live_carry_gate(leg_l_0, leg_s_pr_bad, pol_pred) == "low_live_carry"

    leg_s_pr_good = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=0.1, pred_rate=1.2, bid=100.18, ask=100.22)
    assert check_entry_live_carry_gate(leg_l_0, leg_s_pr_good, pol_pred) is None

    leg_s_pr_none_cr_ok = replace(_make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=1.2, bid=100.18, ask=100.22), predicted_rate_bps_h=None)
    assert check_entry_live_carry_gate(leg_l_0, leg_s_pr_none_cr_ok, pol_pred) is None

    leg_s_both_none = replace(_make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR, r8=2.0, r24=2.0, bid=100.18, ask=100.22), current_rate_bps_h=None, predicted_rate_bps_h=None)
    assert check_entry_live_carry_gate(leg_l_0, leg_s_both_none, pol_pred) == "live_rate_missing"

    # 4. Exact Decimal boundary when enabled vs legacy float fidelity when disabled (0.35 - 0.10 = 0.24999999999999997 < 0.25).
    assert (0.35 - 0.10) < 0.25
    leg_l_legacy = _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.10, bid=99.98, ask=100.02)
    leg_s_legacy = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=0.35, bid=100.18, ask=100.22)
    assert check_entry_live_carry_gate(leg_l_legacy, leg_s_legacy, plan.policy) == "low_live_carry"
    assert check_entry_live_carry_gate(leg_l_legacy, leg_s_legacy, replace(plan.policy, min_live_carry_bps_h=D("0.25"))) is None

    assert (1.15 - 0.4) < 0.75
    leg_l_fp = _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.4, bid=99.98, ask=100.02)
    leg_s_fp = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=1.15, bid=100.18, ask=100.22)
    assert check_entry_live_carry_gate(leg_l_fp, leg_s_fp, pol_live) is None
    assert check_entry_live_carry_gate(leg_l_fp, leg_s_fp, replace(pol_live, min_live_carry_bps_h=D("0.750001"))) == "low_live_carry"


def test_extreme_leg_funding_gate_blocks_squeezes_and_allows_boundary() -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    now_s = 1_800_000_000
    pol_cap = replace(plan.policy, max_abs_leg_funding_bps_h=D("15"))

    # Disabled allows extreme -50 bps/h.
    l_move = _make_leg("HL", "MOVE", r8=-25.0, r24=-15.0, cur_rate=-50.0, bid=99.98, ask=100.02)
    s_move = _make_leg("OKX", "MOVE", interval_h=4, next_settle_ts=now_s + 2 * HOUR, r8=-12.0, r24=-10.0, cur_rate=-25.0, bid=100.18, ask=100.22)
    assert check_entry_extreme_leg_funding_gate(l_move, s_move, plan.policy) is None
    assert check_entry_extreme_leg_funding_gate(l_move, s_move, pol_cap) == "extreme_leg_funding"

    # Blocks if ANY of cr, pr, r8 on either leg exceeds cap (positive or negative) or is non-finite.
    base_l = _make_leg("HL", "SOL", r8=-1.0, r24=-1.0, cur_rate=-1.0, pred_rate=-1.0)
    base_s = _make_leg("OKX", "SOL", r8=1.0, r24=1.0, cur_rate=1.0, pred_rate=1.0)
    for bad_leg_kw in (
        {"current_rate_bps_h": -15.01},
        {"current_rate_bps_h": 15.01},
        {"predicted_rate_bps_h": -15.01},
        {"r8_bps_h": -15.01},
        {"predicted_rate_bps_h": float("nan")},
        {"current_rate_bps_h": float("inf")},
    ):
        assert check_entry_extreme_leg_funding_gate(replace(base_l, **bad_leg_kw), base_s, pol_cap) == "extreme_leg_funding"
        assert check_entry_extreme_leg_funding_gate(base_l, replace(base_s, **bad_leg_kw), pol_cap) == "extreme_leg_funding"

    assert check_entry_extreme_leg_funding_gate(None, base_s, pol_cap) == "extreme_leg_funding"

    # Exact boundary |rate| == 15.0 passes.
    edge_l = _make_leg("HL", "SOL", r8=-15.0, r24=-10.0, cur_rate=-15.0, pred_rate=-15.0, bid=99.98, ask=100.02)
    edge_s = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=now_s + 2 * HOUR, r8=15.0, r24=10.0, cur_rate=15.0, pred_rate=15.0, bid=100.18, ask=100.22)
    assert check_entry_extreme_leg_funding_gate(edge_l, edge_s, pol_cap) is None
    cands = evaluate_entry_candidates(
        {"SOL": {"HL": edge_l, "OKX": edge_s}},
        open_symbols=set(),
        venue_notional_used={},
        excluded_symbols=set(),
        policy=pol_cap,
        risk=plan.risk,
        now_s=now_s,
    )
    assert [c.symbol for c in cands] == ["SOL"]


def test_price_range_tracker_warmup_exact_decimal_and_pruning() -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    pol_pr = replace(plan.policy, max_entry_price_range_pct=D("10"), price_range_window_mins=120)
    t0 = 1_800_000_000

    # Tracker missing or undersized fails closed as price_range_warmup.
    leg_l = _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, bid=2.999, ask=3.001, mark_price=3.0)
    leg_s = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=t0 + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, bid=3.009, ask=3.011, mark_price=3.01)
    assert check_entry_price_range_gate(leg_l, leg_s, pol_pr, price_window_tracker=None, now_s=t0) == "price_range_warmup"
    small_tracker = MarkPriceWindowTracker(window_mins=60)
    assert check_entry_price_range_gate(leg_l, leg_s, pol_pr, price_window_tracker=small_tracker, now_s=t0) == "price_range_warmup"

    tracker = MarkPriceWindowTracker(window_mins=120)  # effective warmup = 15m (900s)
    assert tracker.effective_min_warmup_secs(120 * 60) == 900

    # First snapshot at t0 -> warmup incomplete (span=0 < 900s).
    leg_l = _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, bid=0.999, ask=1.001, mark_price=1.0)
    leg_s = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=t0 + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, bid=1.002, ask=1.004, mark_price=1.0)
    tracker.observe_snapshot({"SOL": {"HL": leg_l, "OKX": leg_s}}, now_s=t0)
    assert check_entry_price_range_gate(leg_l, leg_s, pol_pr, price_window_tracker=tracker, now_s=t0) == "price_range_warmup"

    # Even during warmup, an immediate >10% jump triggers price_range_exceeded!
    leg_l_spike = replace(leg_l, bid=1.14, ask=1.16, mark_price=1.15)
    assert check_entry_price_range_gate(leg_l_spike, leg_s, pol_pr, price_window_tracker=tracker, now_s=t0 + 120) == "price_range_exceeded"

    # Out-of-order timestamp ignored; duplicate timestamp overwrites cleanly.
    tracker.observe_snapshot({"SOL": {"HL": replace(leg_l, mark_price=99.0), "OKX": leg_s}}, now_s=t0 - 60)
    tracker.observe_snapshot({"SOL": {"HL": replace(leg_l, mark_price=1.0), "OKX": leg_s}}, now_s=t0)
    assert tracker.leg_window_stats("SOL", "HL", now_s=t0, window_secs=7200) == (1.0, 1.0, 0, 1)

    # Exact Decimal boundary: lo=1.0, hi=1.1 -> (1.1 - 1.0)/1.0 = 10.0% exactly (binary float (1.1-1.0)/1.0*100 = 10.000000000000009!).
    assert ((1.1 - 1.0) / 1.0 * 100.0) > 10.0
    t_warm = t0 + 900
    leg_l_hi = _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, bid=1.099, ask=1.101, mark_price=1.1)
    leg_s_hi = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=t_warm + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, bid=1.102, ask=1.104, mark_price=1.1)
    tracker.observe_snapshot({"SOL": {"HL": leg_l_hi, "OKX": leg_s_hi}}, now_s=t_warm)
    assert check_entry_price_range_gate(leg_l_hi, leg_s_hi, pol_pr, price_window_tracker=tracker, now_s=t_warm) is None

    # Crossing above 1.1 (1.100001) rejects immediately as price_range_exceeded.
    leg_l_over = replace(leg_l_hi, mark_price=1.100001)
    assert check_entry_price_range_gate(leg_l_over, leg_s_hi, pol_pr, price_window_tracker=tracker, now_s=t_warm + 60) == "price_range_exceeded"

    # Cross-venue even-count median avoids binary-float drift: [1.0, 1.001]->1.0005 and [1.1, 1.1011]->1.10055 (exact +10%).
    assert 0.5 * (1.1 + 1.1011) > 1.10055
    med_tracker = MarkPriceWindowTracker(window_mins=120)
    med_l0 = _make_leg("HL", "MED", r8=0.0, r24=0.0, cur_rate=0.0, bid=0.9995, ask=1.0005, mark_price=1.0)
    med_s0 = _make_leg("OKX", "MED", interval_h=8, next_settle_ts=t0 + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, bid=1.0005, ask=1.0015, mark_price=1.001)
    med_tracker.observe_snapshot({"MED": {"HL": med_l0, "OKX": med_s0}}, now_s=t0)
    med_l1 = _make_leg("HL", "MED", r8=0.0, r24=0.0, cur_rate=0.0, bid=1.0995, ask=1.1005, mark_price=1.1)
    med_s1 = _make_leg("OKX", "MED", interval_h=8, next_settle_ts=t_warm + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, bid=1.1006, ask=1.1016, mark_price=1.1011)
    med_tracker.observe_snapshot({"MED": {"HL": med_l1, "OKX": med_s1}}, now_s=t_warm)
    med_bg = _make_leg("BITGET", "MED", interval_h=4, next_settle_ts=t_warm + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, bid=1.1000, ask=1.1011, mark_price=1.10055)
    assert check_entry_price_range_gate(med_l1, med_bg, pol_pr, price_window_tracker=med_tracker, now_s=t_warm) is None
    med_s2 = replace(med_s1, mark_price=1.1012)
    med_tracker.observe_snapshot({"MED": {"HL": med_l1, "OKX": med_s2}}, now_s=t_warm + 60)
    assert check_entry_price_range_gate(med_l1, med_bg, pol_pr, price_window_tracker=med_tracker, now_s=t_warm + 60) == "price_range_exceeded"

    # Cross-venue symbol median fallback warms up newly connected 3rd venue (BITGET) when HL/OKX already warmed up.
    leg_bg_new = _make_leg("BITGET", "SOL", interval_h=4, next_settle_ts=t_warm + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, bid=1.099, ask=1.101, mark_price=1.1)
    tracker.observe_snapshot({"SOL": {"HL": leg_l_hi, "OKX": leg_s_hi, "BITGET": leg_bg_new}}, now_s=t_warm)
    assert check_entry_price_range_gate(leg_l_hi, leg_bg_new, pol_pr, price_window_tracker=tracker, now_s=t_warm) is None

    # Old peak rolls off after window_secs (7200s): once 1.0 expires, [1.1, 1.15] is only 4.55% -> passes again.
    t_later = t0 + 7260
    leg_l_late1 = _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, bid=1.149, ask=1.151, mark_price=1.15)
    leg_s_late1 = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=t_later + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, bid=1.152, ask=1.154, mark_price=1.15)
    tracker.observe_snapshot({"SOL": {"HL": leg_l_late1, "OKX": leg_s_late1}}, now_s=t_later - 900)
    tracker.observe_snapshot({"SOL": {"HL": leg_l_late1, "OKX": leg_s_late1}}, now_s=t_later)
    assert check_entry_price_range_gate(leg_l_late1, leg_s_late1, pol_pr, price_window_tracker=tracker, now_s=t_later) is None

    # Delisted symbols are globally pruned after 300s cadence once expired past window_secs.
    tracker.observe_snapshot(
        {"DELISTED": {"HL": _make_leg("HL", "DELISTED", mark_price=10.0)}},
        now_s=t_later,
    )
    assert ("DELISTED", "HL") in tracker._leg_samples
    tracker.observe_snapshot(
        {"SOL": {"HL": leg_l_late1, "OKX": leg_s_late1}},
        now_s=t_later + 7260,
    )
    assert ("DELISTED", "HL") not in tracker._leg_samples
    assert "DELISTED" not in tracker._sym_samples


def test_7v_rwa_isolation_rejects_rwa_and_mixed_pairs() -> None:
    plan_7v = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")
    t0 = 1_800_000_000
    tracker = MarkPriceWindowTracker(window_mins=plan_7v.policy.price_range_window_mins)

    snap_both_ts = {
        "UNITREE": {
            "HL": _make_leg("HL", "UNITREE", asset_class="RWA", r8=-2.0, r24=-2.0, cur_rate=-2.0, pred_rate=-2.0, bid=99.98, ask=100.02),
            "OKX": _make_leg("OKX", "UNITREE", asset_class="RWA", interval_h=8, next_settle_ts=t0 + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, pred_rate=2.0, bid=100.18, ask=100.22),
        },
        "SKHY": {
            "HL": _make_leg("HL", "SKHY", asset_class="RWA", r8=-2.0, r24=-2.0, cur_rate=-2.0, pred_rate=-2.0, bid=99.98, ask=100.02),
            "OKX": _make_leg("OKX", "SKHY", asset_class="CRYPTO", interval_h=8, next_settle_ts=t0 + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, pred_rate=2.0, bid=100.18, ask=100.22),
        },
        "SOL": {
            "HL": _make_leg("HL", "SOL", asset_class="CRYPTO", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, bid=99.98, ask=100.02),
            "OKX": _make_leg("OKX", "SOL", asset_class="CRYPTO", interval_h=8, next_settle_ts=t0 + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, pred_rate=2.0, bid=100.18, ask=100.22),
        },
    }
    tracker.observe_snapshot(snap_both_ts, now_s=t0)
    tracker.observe_snapshot(snap_both_ts, now_s=t0 + 900)

    cands = evaluate_entry_candidates(
        snap_both_ts,
        open_symbols=set(),
        venue_notional_used={},
        excluded_symbols=set(),
        policy=plan_7v.policy,
        risk=plan_7v.risk,
        now_s=t0 + 900,
        price_window_tracker=tracker,
    )
    assert [c.symbol for c in cands] == ["SOL"]


def test_runtime_and_replay_parity_with_entry_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")
    t0 = 1_800_000_000
    clock = [float(t0)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    # 1. Runtime integration: warmup blocks initially, volatile/extreme/lagging blocked, calm CRYPTO accepted after 15m.
    plan_rt = replace(base_plan, state_path=tmp_path / "rt_guards.sqlite3")
    led = CarryLedger(plan_rt.state_path, plan_rt.fingerprint(), ledger_domain="paper")
    strat = _create_carry_strategy(plan_rt, led, mode="paper")
    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.01"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), contract_multiplier=D("0.1"), price_increment=D("0.01"))
    strat._specs_from_cache = lambda: {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}

    def _snap(ts: int, *, sol_px: float, fight_px: float) -> dict[str, dict[str, LegMarketInfo]]:
        return {
            "SOL": {
                "HL": _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, bid=sol_px - 0.02, ask=sol_px + 0.02, mark_price=sol_px, fetched_ts=ts),
                "OKX": _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=ts + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, pred_rate=2.0, bid=sol_px + 0.18, ask=sol_px + 0.22, mark_price=sol_px + 0.2, fetched_ts=ts),
            },
            "LAG": {
                "HL": _make_leg("HL", "LAG", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, bid=99.98, ask=100.02, fetched_ts=ts),
                "OKX": _make_leg("OKX", "LAG", interval_h=8, next_settle_ts=ts + 2 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, pred_rate=0.4, bid=100.18, ask=100.22, fetched_ts=ts),
            },
            "BLUR": {
                "HL": _make_leg("HL", "BLUR", r8=-20.0, r24=-15.0, cur_rate=-25.0, pred_rate=-25.0, bid=99.98, ask=100.02, fetched_ts=ts),
                "OKX": _make_leg("OKX", "BLUR", interval_h=8, next_settle_ts=ts + 2 * HOUR, r8=-10.0, r24=-8.0, cur_rate=-10.0, pred_rate=-10.0, bid=100.18, ask=100.22, fetched_ts=ts),
            },
            "FIGHT": {
                "HL": _make_leg("HL", "FIGHT", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, bid=fight_px - 0.02, ask=fight_px + 0.02, mark_price=fight_px, fetched_ts=ts),
                "OKX": _make_leg("OKX", "FIGHT", interval_h=8, next_settle_ts=ts + 2 * HOUR, r8=3.0, r24=3.0, cur_rate=3.0, pred_rate=3.0, bid=fight_px + 0.18, ask=fight_px + 0.22, mark_price=fight_px + 0.2, fetched_ts=ts),
            },
        }

    # Initial poll -> SOL still in warmup -> nothing opens.
    strat._apply_slow_snapshot(_snap(t0, sol_px=100.0, fight_px=10.0), poll_ts_s=t0)
    assert led.active_positions() == {}

    # Seed live BBO for SOL and advance 15m: FIGHT jumped +15%, LAG pred carry is 0.4, BLUR is -25, only SOL passes!
    clock[0] = float(t0 + 900)
    strat.live_quotes[spec_l.instrument_id] = (99.98, 100.02)
    strat.live_quotes[spec_s.instrument_id] = (100.18, 100.22)
    strat.live_quote_ts[spec_l.instrument_id] = clock[0]
    strat.live_quote_ts[spec_s.instrument_id] = clock[0]
    strat.live_mids[spec_l.instrument_id] = 100.0
    strat.live_mids[spec_s.instrument_id] = 100.2
    strat.live_mid_ts[spec_l.instrument_id] = clock[0]
    strat.live_mid_ts[spec_s.instrument_id] = clock[0]
    strat._apply_slow_snapshot(_snap(t0 + 900, sol_px=100.0, fight_px=11.5), poll_ts_s=t0 + 900)
    active = led.active_positions()
    assert len(active) == 1
    assert next(iter(active.values()))["symbol"] == "SOL"
    strat.close_slow_poller(wait=True)
    led.close()

    # 2. Replay & CLI override parity on synthetic multi-snapshot tape.
    tape_dir = tmp_path / "tape"
    tape_dir.mkdir()
    hl_fight, okx_fight = "FIGHT-USD-PERP.HYPERLIQUID", "FIGHT-USDT-SWAP.OKX"

    def _row(sym: str, v: str, iid: str, r8: float, cr: float, pr: float, px: float, shift: float = 0.0) -> dict[str, Any]:
        b = px + shift - 0.02
        a = px + shift + 0.02
        return {
            "s": sym, "v": v, "ac": "CRYPTO", "iid": iid, "ih": 1 if v == "HL" else 8,
            "ns": t0 + 3600 if v == "HL" else t0 + 4 * 3600,
            "r8": r8, "r24": r8, "cr": cr, "pr": pr,
            "mp": 0.5 * (b + a), "b": b, "a": a, "v24": 5_000_000.0, "v1": 100_000.0, "oi": 2_000_000.0,
        }

    # At t0: FIGHT stable at 100.0; at t0+900: FIGHT spiked +15% to 115.0 (still eligible if guards off!).
    t_open = t0 + 900
    t_exit = t_open + 7 * 3600
    slow_rows = [
        {"ts": t0, "legs": [_row("FIGHT", "HL", hl_fight, 0.0, 0.0, 0.0, 100.0), _row("FIGHT", "OKX", okx_fight, 3.0, 3.0, 3.0, 100.0, 0.25)]},
        {"ts": t_open, "legs": [_row("FIGHT", "HL", hl_fight, 0.0, 0.0, 0.0, 115.0), _row("FIGHT", "OKX", okx_fight, 3.0, 3.0, 3.0, 115.0, 0.25)]},
        {"ts": t_exit, "legs": [_row("FIGHT", "HL", hl_fight, 0.0, 0.0, 0.0, 115.0), _row("FIGHT", "OKX", okx_fight, 0.1, 0.1, 0.1, 115.0, 0.02)]},
    ]
    fast_rows = [
        {"ts": t0 + 0.5, "iid": hl_fight, "b": 99.98, "a": 100.02, "m": 100.00},
        {"ts": t0 + 0.5, "iid": okx_fight, "b": 100.23, "a": 100.27, "m": 100.25},
        {"ts": t0 + 1.0, "iid": hl_fight, "b": 99.98, "a": 100.02, "m": 100.00},
        {"ts": t_open + 0.5, "iid": hl_fight, "b": 114.98, "a": 115.02, "m": 115.00},
        {"ts": t_open + 0.5, "iid": okx_fight, "b": 115.23, "a": 115.27, "m": 115.25},
        {"ts": t_exit - 1.0, "iid": hl_fight, "b": 114.98, "a": 115.02, "m": 115.00},
        {"ts": t_exit - 1.0, "iid": okx_fight, "b": 115.00, "a": 115.04, "m": 115.02},
        {"ts": t_exit + 0.5, "iid": hl_fight, "b": 114.98, "a": 115.02, "m": 115.00},
        {"ts": t_exit + 0.5, "iid": okx_fight, "b": 115.00, "a": 115.04, "m": 115.02},
        {"ts": t_exit + 1.0, "iid": hl_fight, "b": 114.98, "a": 115.02, "m": 115.00},
        {"ts": t_exit + 1.5, "iid": hl_fight, "b": 114.98, "a": 115.02, "m": 115.00},
        {"ts": t_exit + 2.0, "iid": hl_fight, "b": 114.98, "a": 115.02, "m": 115.00},
    ]
    _write_gz(tape_dir / "slow_snapshots_20270115.jsonl.gz", slow_rows)
    _write_gz(tape_dir / "fast_bbo_20270115.jsonl.gz", fast_rows)

    # With guards disabled via policy_override -> FIGHT trades cleanly.
    un_pol = replace(
        base_plan.policy,
        min_live_carry_bps_h=D("0"),
        max_abs_leg_funding_bps_h=D("0"),
        max_entry_price_range_pct=D("0"),
        price_range_window_mins=0,
    )
    rep_off = replay_tape(tape_dir=tape_dir, plan=base_plan, policy_override=un_pol, execution_mode="dual_taker")
    assert rep_off["summary"]["total_trades"] == 1
    assert rep_off["diagnostics"]["skip_price_range_exceeded"] == 0

    # With 7V guards enabled -> FIGHT blocked during warmup at t0 and by range > 10% at t_open.
    rep_on = replay_tape(tape_dir=tape_dir, plan=base_plan, execution_mode="dual_taker")
    assert rep_on["summary"]["total_trades"] == 0
    assert rep_on["diagnostics"]["skip_price_range_warmup"] >= 1
    assert rep_on["diagnostics"]["skip_price_range_exceeded"] >= 1
    assert rep_on["policy"]["asset_classes"] == ["CRYPTO"]
    assert rep_on["policy"]["min_live_carry_bps_h"] == "0.75"
    assert rep_on["policy"]["max_abs_leg_funding_bps_h"] == "15"
    assert rep_on["policy"]["max_entry_price_range_pct"] == "10"
    assert rep_on["policy"]["price_range_window_mins"] == 120

    # CLI overrides can disable guards back to baseline or reject coupled errors.
    json_out = tmp_path / "cli_rep.json"
    rc = replay_main([
        "--tape-dir", str(tape_dir),
        "--config", str(REPO_ROOT / "config" / "carry-paper-7v.toml"),
        "--asset-classes", "CRYPTO,RWA",
        "--min-live-carry-bps-h", "0",
        "--max-abs-leg-funding-bps-h", "0",
        "--max-entry-price-range-pct", "0",
        "--price-range-window-mins", "0",
        "--execution-mode", "dual_taker",
        "--json-out", str(json_out),
    ])
    assert rc == 0
    cli_rep = json.loads(json_out.read_text(encoding="utf-8"))
    assert cli_rep["summary"]["total_trades"] == 1
    assert cli_rep["policy"]["asset_classes"] == ["CRYPTO", "RWA"]

    assert replay_main([
        "--tape-dir", str(tape_dir),
        "--config", str(REPO_ROOT / "config" / "carry-paper.toml"),
        "--max-entry-price-range-pct", "10",
    ]) == 2
    assert replay_main([
        "--tape-dir", str(tape_dir),
        "--config", str(REPO_ROOT / "config" / "carry-paper.toml"),
        "--max-entry-price-range-pct", "10",
        "--price-range-window-mins", "1",
    ]) == 2


def test_recorder_preserves_single_venue_for_known_multi_venue_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Single-venue outage mid-window on a previously multi-venue symbol must record identically to runtime."""
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")
    t0 = 1_800_000_000
    clock = [float(t0)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    tape_dir = tmp_path / "outage_tape"
    rec = CarryRecorder(tape_dir, bbo_interval_secs=1)

    snap_t0 = {
        "SINGLE_ONLY": {"HL": _make_leg("HL", "SINGLE_ONLY", r8=2.0, r24=2.0, mark_price=50.0, fetched_ts=t0)},
        "FIGHT": {
            "HL": _make_leg("HL", "FIGHT", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, bid=99.98, ask=100.02, mark_price=100.0, fetched_ts=t0),
            "OKX": _make_leg("OKX", "FIGHT", interval_h=8, next_settle_ts=t0 + 4 * HOUR, r8=3.0, r24=3.0, cur_rate=3.0, pred_rate=3.0, bid=100.23, ask=100.27, mark_price=100.25, fetched_ts=t0),
        },
    }
    snap_outage = {
        "SINGLE_ONLY": {"HL": _make_leg("HL", "SINGLE_ONLY", r8=2.0, r24=2.0, mark_price=50.0, fetched_ts=t0 + 300)},
        "FIGHT": {
            "HL": _make_leg("HL", "FIGHT", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, bid=119.98, ask=120.02, mark_price=120.0, fetched_ts=t0 + 300),
        },
    }
    t_recover = t0 + 900
    snap_recover = {
        "FIGHT": {
            "HL": _make_leg("HL", "FIGHT", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, bid=99.98, ask=100.02, mark_price=100.0, fetched_ts=t_recover),
            "OKX": _make_leg("OKX", "FIGHT", interval_h=8, next_settle_ts=t_recover + 4 * HOUR, r8=3.0, r24=3.0, cur_rate=3.0, pred_rate=3.0, bid=100.23, ask=100.27, mark_price=100.25, fetched_ts=t_recover),
        },
    }

    plan_rt = replace(base_plan, state_path=tmp_path / "rt_outage.sqlite3")
    led = CarryLedger(plan_rt.state_path, plan_rt.fingerprint(), ledger_domain="paper")
    strat = _create_carry_strategy(plan_rt, led, mode="paper")
    spec_l = InstrumentSpec("FIGHT-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.01"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("FIGHT-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), contract_multiplier=D("0.1"), price_increment=D("0.01"))
    strat._specs_from_cache = lambda: {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}

    for ts_step, snap in ((t0, snap_t0), (t0 + 300, snap_outage)):
        clock[0] = float(ts_step)
        strat._apply_slow_snapshot(snap, poll_ts_s=ts_step)
        rec.record_slow_snapshot(ts_s=ts_step, snapshot=snap, candidates=[], active_count=0, subscribed_count=0)

    clock[0] = float(t_recover)
    strat.live_quotes[spec_l.instrument_id] = (99.98, 100.02)
    strat.live_quotes[spec_s.instrument_id] = (100.23, 100.27)
    strat.live_quote_ts[spec_l.instrument_id] = clock[0]
    strat.live_quote_ts[spec_s.instrument_id] = clock[0]
    strat.live_mids[spec_l.instrument_id] = 100.0
    strat.live_mids[spec_s.instrument_id] = 100.25
    strat.live_mid_ts[spec_l.instrument_id] = clock[0]
    strat.live_mid_ts[spec_s.instrument_id] = clock[0]
    strat._apply_slow_snapshot(snap_recover, poll_ts_s=t_recover)
    assert led.active_positions() == {}
    rec.record_slow_snapshot(ts_s=t_recover, snapshot=snap_recover, candidates=[], active_count=0, subscribed_count=0)

    for bbo_ts in (float(t0) + 0.5, float(t_recover) + 0.5, float(t_recover + 3600)):
        rec.record_bbo(instrument_id=spec_l.instrument_id, bid=99.98, ask=100.02, mid=100.0, now_s=bbo_ts)
        rec.record_bbo(instrument_id=spec_s.instrument_id, bid=100.23, ask=100.27, mid=100.25, now_s=bbo_ts)
    rec.close()
    strat.close_slow_poller(wait=True)
    led.close()

    slow_gz = sorted(tape_dir.glob("slow_snapshots_*.jsonl.gz"))[0]
    with gzip.open(slow_gz, "rt", encoding="utf-8") as fh:
        rows = [json.loads(line) for line in fh]
    assert len(rows) == 3
    assert all(leg["s"] != "SINGLE_ONLY" for row in rows for leg in row["legs"])
    assert [(leg["s"], leg["v"], leg["mp"]) for leg in rows[1]["legs"]] == [("FIGHT", "HL", 120.0)]

    rep = replay_tape(tape_dir=tape_dir, plan=base_plan, execution_mode="dual_taker")
    assert rep["summary"]["total_trades"] == 0
    assert rep["summary"]["open_positions_count"] == 0
    assert rep["diagnostics"]["skip_price_range_exceeded"] >= 1


def test_runtime_and_replay_parity_before_first_multi_venue_overlap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single-venue outlier prior to a symbol's first multi-venue poll must not diverge between runtime and replay."""
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")
    t0 = 1_800_000_000
    clock = [float(t0)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    tape_dir = tmp_path / "pre_overlap_tape"
    rec = CarryRecorder(tape_dir, bbo_interval_secs=1)
    plan_rt = replace(base_plan, state_path=tmp_path / "rt_pre_overlap.sqlite3")
    led = CarryLedger(plan_rt.state_path, plan_rt.fingerprint(), ledger_domain="paper")
    strat = _create_carry_strategy(plan_rt, led, mode="paper", recorder=rec)

    hl_base = _make_leg("HL", "FIGHT", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, bid=99.98, ask=100.02, mark_price=100.0)
    okx_base = _make_leg(
        "OKX",
        "FIGHT",
        interval_h=8,
        next_settle_ts=t0 + 4 * HOUR,
        r8=3.0,
        r24=3.0,
        cur_rate=3.0,
        pred_rate=3.0,
        bid=100.18,
        ask=100.22,
        mark_price=100.20,
    )
    spec_l = InstrumentSpec(hl_base.instrument_id, "HL", size_increment=D("0.01"), price_increment=D("0.01"))
    spec_s = InstrumentSpec(
        okx_base.instrument_id,
        "OKX",
        size_increment=D("0.1"),
        contract_multiplier=D("0.1"),
        price_increment=D("0.01"),
    )
    strat._specs_from_cache = lambda: {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}

    for dt in range(0, 961, 60):
        t = t0 + dt
        clock[0] = float(t)
        if dt == 0:
            snap = {
                "SINGLE_ONLY": {"HL": _make_leg("HL", "SINGLE_ONLY", r8=2.0, r24=2.0, mark_price=50.0, fetched_ts=t)},
                "FIGHT": {"HL": replace(hl_base, bid=119.98, ask=120.02, mark_price=120.0, fetched_ts=t)},
            }
        else:
            snap = {
                "SINGLE_ONLY": {"HL": _make_leg("HL", "SINGLE_ONLY", r8=2.0, r24=2.0, mark_price=50.0, fetched_ts=t)},
                "FIGHT": {"HL": replace(hl_base, fetched_ts=t), "OKX": replace(okx_base, fetched_ts=t)},
            }
            for leg in snap["FIGHT"].values():
                strat.live_quotes[leg.instrument_id] = (leg.bid, leg.ask)
                strat.live_quote_ts[leg.instrument_id] = float(t)
                strat.live_mids[leg.instrument_id] = leg.mid
                strat.live_mid_ts[leg.instrument_id] = float(t)
                rec.record_bbo(instrument_id=leg.instrument_id, bid=leg.bid, ask=leg.ask, mid=leg.mid, now_s=float(t))
        strat._apply_slow_snapshot(snap, poll_ts_s=t)

    rec.record_bbo(instrument_id=hl_base.instrument_id, bid=hl_base.bid, ask=hl_base.ask, mid=hl_base.mid, now_s=float(t0 + 961))
    rec.record_bbo(instrument_id=okx_base.instrument_id, bid=okx_base.bid, ask=okx_base.ask, mid=okx_base.mid, now_s=float(t0 + 961))
    rec.close()
    runtime_stats = strat.price_window_tracker.leg_window_stats("FIGHT", "HL", now_s=t0 + 960, window_secs=7200)
    runtime_open = len(led.active_positions())
    strat.close_slow_poller(wait=True)
    led.close()

    rep = replay_tape(tape_dir=tape_dir, plan=base_plan, execution_mode="hybrid")
    assert runtime_stats == (100.0, 100.0, 900, 16)
    assert runtime_open == 1
    assert rep["summary"]["open_positions_count"] == 1
    assert rep["diagnostics"]["skip_price_range_exceeded"] == 0


def test_replay_sliced_day_starts_mid_outage_blocks_recorded_spike(tmp_path: Path) -> None:
    """Replaying a sliced day file that starts during a single-venue outage must consume all recorded marks."""
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")
    day1_ts = int(datetime(2027, 1, 15, 21, 0, 0, tzinfo=timezone.utc).timestamp())
    day2_t0 = int(datetime(2027, 1, 16, 0, 0, 0, tzinfo=timezone.utc).timestamp())

    full_tape = tmp_path / "full_tape"
    rec = CarryRecorder(full_tape, bbo_interval_secs=1)

    hl_base = _make_leg("HL", "FIGHT", r8=0.0, r24=0.0, cur_rate=0.0, pred_rate=0.0, bid=99.98, ask=100.02, mark_price=100.0)
    okx_base = _make_leg(
        "OKX",
        "FIGHT",
        interval_h=8,
        next_settle_ts=day2_t0 + 4 * HOUR,
        r8=3.0,
        r24=3.0,
        cur_rate=3.0,
        pred_rate=3.0,
        bid=100.18,
        ask=100.22,
        mark_price=100.20,
    )

    rec.record_slow_snapshot(
        ts_s=day1_ts,
        snapshot={"FIGHT": {"HL": replace(hl_base, fetched_ts=day1_ts), "OKX": replace(okx_base, next_settle_ts=day1_ts + 4 * HOUR, fetched_ts=day1_ts)}},
        candidates=[],
        active_count=0,
        subscribed_count=0,
    )
    rec.record_bbo(instrument_id=hl_base.instrument_id, bid=hl_base.bid, ask=hl_base.ask, mid=hl_base.mid, now_s=float(day1_ts))
    rec.record_bbo(instrument_id=okx_base.instrument_id, bid=okx_base.bid, ask=okx_base.ask, mid=okx_base.mid, now_s=float(day1_ts))

    for dt in range(0, 961, 60):
        t = day2_t0 + dt
        if dt == 0:
            snap = {"FIGHT": {"HL": replace(hl_base, bid=119.98, ask=120.02, mark_price=120.0, fetched_ts=t)}}
        else:
            snap = {"FIGHT": {"HL": replace(hl_base, fetched_ts=t), "OKX": replace(okx_base, fetched_ts=t)}}
            rec.record_bbo(instrument_id=hl_base.instrument_id, bid=hl_base.bid, ask=hl_base.ask, mid=hl_base.mid, now_s=float(t))
            rec.record_bbo(instrument_id=okx_base.instrument_id, bid=okx_base.bid, ask=okx_base.ask, mid=okx_base.mid, now_s=float(t))
        rec.record_slow_snapshot(ts_s=t, snapshot=snap, candidates=[], active_count=0, subscribed_count=0)

    rec.record_bbo(instrument_id=hl_base.instrument_id, bid=hl_base.bid, ask=hl_base.ask, mid=hl_base.mid, now_s=float(day2_t0 + 961))
    rec.record_bbo(instrument_id=okx_base.instrument_id, bid=okx_base.bid, ask=okx_base.ask, mid=okx_base.mid, now_s=float(day2_t0 + 961))
    rec.close()

    day2_only = tmp_path / "day2_only"
    day2_only.mkdir()
    for fname in ("slow_snapshots_20270116.jsonl.gz", "fast_bbo_20270116.jsonl.gz"):
        (day2_only / fname).write_bytes((full_tape / fname).read_bytes())

    for label_dir in (full_tape, day2_only):
        rep = replay_tape(tape_dir=label_dir, plan=base_plan, execution_mode="hybrid")
        assert rep["summary"]["total_trades"] == 0
        assert rep["summary"]["open_positions_count"] == 0
        assert rep["diagnostics"]["skip_price_range_exceeded"] >= 1
