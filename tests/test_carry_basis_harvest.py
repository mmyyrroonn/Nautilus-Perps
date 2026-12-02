"""Tests for Issue #186 Basis Harvest Exit: config, executable-BBO signals, safe bounce abort, and tape replay."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import gzip
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from scripts.replay_carry_tape import (
    main as replay_main,
    replay_tape,
    scan_basis_harvest_params,
)
from src.carry.config import CarryConfigError, CarryPolicy, CarryRiskPolicy, load_carry_plan
from src.carry.executor import CarryExecutionController, PaperVenueGateway
from src.carry.funding_feed import HOUR
from src.carry.ledger import (
    CarryLedger,
    close_reason_priority,
    is_risk_close_reason,
    is_sliced_risk_close_reason,
)
from src.carry.limits import LimitValidationError
from src.carry.runtime import _create_carry_strategy
from src.carry.signal import (
    BasisHarvestDebounceTracker,
    InstrumentSpec,
    compute_basis_harvest_net_gain_bps,
    compute_entry_edge_cost_ratio,
    estimate_exec_basis_bps,
    estimate_exec_close_basis_bps,
    evaluate_entry_candidates,
    select_cex_exit_defer_ts,
    should_exit_basis_harvest,
)
from tests.test_carry_mvp import DelayedAsyncVenueGateway, _make_leg

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_gz(path: Path, rows: list[dict]) -> None:
    payload = "".join(json.dumps(r) + "\n" for r in rows).encode("utf-8")
    path.write_bytes(gzip.compress(payload))


def _snap_leg(
    sym: str,
    venue: str,
    iid: str,
    *,
    ih: int,
    ns: int,
    r8: float,
    cr: float,
    b: float,
    a: float,
) -> dict:
    return {
        "s": sym,
        "v": venue,
        "ac": "CRYPTO",
        "iid": iid,
        "ih": ih,
        "ns": ns,
        "r8": r8,
        "r24": r8,
        "cr": cr,
        "mp": 0.5 * (b + a),
        "b": b,
        "a": a,
        "v24": 2_000_000.0,
        "v1": 50_000.0,
    }


def test_basis_harvest_config_validation_and_fingerprint_invariance(tmp_path: Path) -> None:
    default_pol = CarryPolicy()
    assert default_pol.basis_harvest_min_net_bps == D("0")
    assert default_pol.basis_harvest_horizon_h == D("0")

    paper_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    live_plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    bitget_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-bitget.toml")
    gate_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-gate.toml")
    seven_v_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")
    assert seven_v_plan.policy.basis_harvest_min_net_bps == D("25")
    assert seven_v_plan.policy.basis_harvest_horizon_h == D("4")
    assert live_plan.policy.basis_harvest_min_net_bps == D("25")
    assert live_plan.policy.basis_harvest_horizon_h == D("4")

    assert (
        replace(paper_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper.sqlite3")).fingerprint()
        == "8a000727ac1d0ca2f466ac61c3237c20837bfe2557490b02cffa9542427b7481"
    )
    assert (
        replace(live_plan, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/live.sqlite3")).fingerprint()
        == "293a9533d390c6bd481e913e433ad0aad2fb6be44f8731b4fc611619551ed522"
    )

    for name, base_plan in (
        ("carry-paper.toml", paper_plan),
        ("carry-paper-bitget.toml", bitget_plan),
        ("carry-paper-gate.toml", gate_plan),
    ):
        base_text = (REPO_ROOT / "config" / name).read_text(encoding="utf-8")
        for z_min, z_hor in (('"0"', '"0"'), ('"0.00"', '"0.0"'), ("0", "0")):
            cfg_z = tmp_path / f"{name}_{z_min}_{z_hor}.toml"
            cfg_z.write_text(
                base_text.replace(
                    'min_24h_vol_usd = "500000"',
                    f'min_24h_vol_usd = "500000"\nbasis_harvest_min_net_bps = {z_min}\nbasis_harvest_horizon_h = {z_hor}',
                ),
                encoding="utf-8",
            )
            p_z = load_carry_plan(cfg_z)
            assert p_z.policy.basis_harvest_min_net_bps == D("0")
            assert p_z.policy.basis_harvest_horizon_h == D("0")
            assert replace(p_z, state_path=base_plan.state_path).fingerprint() == base_plan.fingerprint()
            assert replace(p_z, state_path=base_plan.state_path).legacy_fingerprint() == base_plan.legacy_fingerprint()

    base_text = (REPO_ROOT / "config" / "carry-paper.toml").read_text(encoding="utf-8")
    cfg_pure = tmp_path / "bh_pure.toml"
    cfg_pure.write_text(
        base_text.replace(
            'min_24h_vol_usd = "500000"',
            'min_24h_vol_usd = "500000"\nbasis_harvest_min_net_bps = "25"\nbasis_harvest_horizon_h = "0"',
        ),
        encoding="utf-8",
    )
    p_pure = load_carry_plan(cfg_pure)
    assert p_pure.policy.basis_harvest_min_net_bps == D("25")
    assert p_pure.policy.basis_harvest_horizon_h == D("0")
    assert replace(p_pure, state_path=paper_plan.state_path).fingerprint() != paper_plan.fingerprint()

    cfg_full = tmp_path / "bh_full.toml"
    cfg_full.write_text(
        base_text.replace(
            'min_24h_vol_usd = "500000"',
            'min_24h_vol_usd = "500000"\nbasis_harvest_min_net_bps = "25"\nbasis_harvest_horizon_h = "12"',
        ),
        encoding="utf-8",
    )
    p_full = load_carry_plan(cfg_full)
    assert p_full.policy.basis_harvest_min_net_bps == D("25")
    assert p_full.policy.basis_harvest_horizon_h == D("12")
    assert p_full.fingerprint() != p_pure.fingerprint()

    cfg_mismatch = tmp_path / "bh_mismatch.toml"
    cfg_mismatch.write_text(
        base_text.replace(
            'min_24h_vol_usd = "500000"',
            'min_24h_vol_usd = "500000"\nbasis_harvest_min_net_bps = "0"\nbasis_harvest_horizon_h = "6"',
        ),
        encoding="utf-8",
    )
    with pytest.raises(CarryConfigError, match="basis_harvest_horizon_h > 0"):
        load_carry_plan(cfg_mismatch)

    for key in ("basis_harvest_min_net_bps", "basis_harvest_horizon_h"):
        for bad_val in ('"-1"', '"NaN"', '"Infinity"', '"abc"', "true", "10.5"):
            cfg_bad = tmp_path / f"bad_{key}_{bad_val}.toml"
            cfg_bad.write_text(
                base_text.replace('min_24h_vol_usd = "500000"', f'min_24h_vol_usd = "500000"\n{key} = {bad_val}'),
                encoding="utf-8",
            )
            with pytest.raises((LimitValidationError, CarryConfigError)):
                load_carry_plan(cfg_bad)


def test_executable_close_bbo_calculation_and_wide_spread_non_trigger() -> None:
    pol = CarryPolicy(basis_harvest_min_net_bps=D("25"), basis_harvest_horizon_h=D("0"))

    # Entry leg quotes: long ask=100.02, short bid=100.38 -> entry taker basis = +35.928 bps
    entry_l = _make_leg("HL", "SOL", bid=99.98, ask=100.02, r8=0.0, r24=0.0, cur_rate=0.0)
    entry_s = _make_leg("OKX", "SOL", bid=100.38, ask=100.42, r8=2.0, r24=2.0, cur_rate=2.0)
    _, entry_taker_b = estimate_exec_basis_bps(entry_l, entry_s)
    expected_entry = (100.38 - 100.02) / (0.5 * (100.02 + 100.38)) * 1e4
    assert entry_taker_b == pytest.approx(expected_entry)

    # Close basis uses long_bid (sell long) and short_ask (buy short), matching entry sign convention
    close_b = estimate_exec_close_basis_bps(100.19, 100.01)
    assert close_b == pytest.approx((100.01 - 100.19) / (0.5 * (100.19 + 100.01)) * 1e4)
    assert close_b is not None and close_b < 0.0

    # Wide spread trap: mids suggest -19.98 bps close basis (+34.98 net gain >= 25),
    # but actual executable close BBO (long_bid=99.80, short_ask=100.40) gives +59.94 bps -> net loss!
    ll_wide = _make_leg("HL", "SOL", bid=99.80, ask=100.60, r8=0.0, r24=0.0, cur_rate=0.0)
    ls_wide = _make_leg("OKX", "SOL", bid=99.60, ask=100.40, r8=0.1, r24=0.1, cur_rate=0.1)
    gain_wide = compute_basis_harvest_net_gain_bps(
        entry_exec_basis_bps=30.0,
        leg_l=ll_wide,
        leg_s=ls_wide,
        policy=pol,
    )
    assert gain_wide is not None and gain_wide < 0.0
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=30.0,
        leg_l=ll_wide,
        leg_s=ls_wide,
        policy=pol,
        now_s=1_800_000_000,
    ) == (False, "basis_gain_below_min")

    # Tight converged BBO triggers, and policy.fee_pair_rt_bps vs explicit rt_fee_bps match
    ll_tight = _make_leg("HL", "SOL", bid=100.19, ask=100.21, r8=0.0, r24=0.0, cur_rate=0.0)
    ls_tight = _make_leg("OKX", "SOL", bid=99.99, ask=100.01, r8=0.1, r24=0.1, cur_rate=0.1)
    rt_fee = pol.fee_pair_rt_bps("HL", "OKX")  # 2*(1.5 + 5.0) + 8 = 21.0 bps
    assert rt_fee == D("21.0")
    g_pol = compute_basis_harvest_net_gain_bps(
        entry_exec_basis_bps=35.0,
        leg_l=ll_tight,
        leg_s=ls_tight,
        policy=pol,
    )
    g_exp = compute_basis_harvest_net_gain_bps(
        entry_exec_basis_bps=35.0,
        long_bbo=(100.19, 100.21),
        short_bbo=(99.99, 100.01),
        rt_fee_bps=D("21.0"),
    )
    assert g_pol is not None and g_exp is not None
    assert g_pol == pytest.approx(g_exp)
    assert g_pol > 31.0  # 35 - (-17.982) - 21 = ~31.98 bps >= 25
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=35.0,
        leg_l=ll_tight,
        leg_s=ls_tight,
        policy=pol,
        now_s=1_800_000_000,
    ) == (True, "basis_harvest")

    # Invalid / crossed / zero / NaN BBOs fail closed
    assert estimate_exec_close_basis_bps(0.0, 100.0) is None
    assert estimate_exec_close_basis_bps(float("nan"), 100.0) is None
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=ll_tight,
        leg_s=ls_tight,
        long_bbo=(100.5, 100.1),  # crossed
        short_bbo=(99.9, 100.1),
        policy=pol,
        now_s=1_800_000_000,
    ) == (False, "invalid_close_bbo")


def test_should_exit_basis_harvest_hurdles_and_carry_spikes() -> None:
    t0 = 1_800_000_000
    bbo_l = (100.24, 100.26)
    bbo_s = (99.99, 100.01)
    # close_basis = (100.01 - 100.24) / 100.125 * 1e4 = -22.971 bps
    # entry=40, rt_fee=18 -> net_gain = 40 - (-22.971) - 18 = 44.971 bps

    pol_disabled = CarryPolicy(basis_harvest_min_net_bps=D("0"), basis_harvest_horizon_h=D("0"))
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=None,
        leg_s=None,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        rt_fee_bps=D("18"),
        policy=pol_disabled,
        now_s=t0,
    ) == (False, "basis_harvest_disabled")

    pol_zero_h = CarryPolicy(basis_harvest_min_net_bps=D("20"), basis_harvest_horizon_h=D("0"))
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=None,
        leg_s=None,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        rt_fee_bps=D("18"),
        policy=pol_zero_h,
        now_s=t0,
    ) == (True, "basis_harvest")

    pol_h10 = CarryPolicy(basis_harvest_min_net_bps=D("20"), basis_harvest_horizon_h=D("10"))
    # Moderate carry: max(2.0, 2.0) * 10 = 20 < 44.971 -> triggers
    ll_mod = _make_leg("HL", "SOL", r8=0.0, r24=0.0, cur_rate=0.0, next_settle_ts=t0 + 3000)
    ls_mod = _make_leg("OKX", "SOL", r8=2.0, r24=2.0, cur_rate=2.0, next_settle_ts=t0 + 7200)
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=ll_mod,
        leg_s=ls_mod,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        rt_fee_bps=D("18"),
        policy=pol_h10,
        now_s=t0,
    ) == (True, "basis_harvest")

    # Live carry spike (5.0 bps/h * 10h = 50 > 44.971) suppresses premature exit
    ls_spike = _make_leg("OKX", "SOL", r8=2.0, r24=2.0, cur_rate=5.0, next_settle_ts=t0 + 7200)
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=ll_mod,
        leg_s=ls_spike,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        rt_fee_bps=D("18"),
        policy=pol_h10,
        now_s=t0,
    ) == (False, "carry_opportunity_exceeds_harvest")

    # Exact tie boundary: net_gain == expected_carry -> suppressed (strict > required)
    net_exact = compute_basis_harvest_net_gain_bps(
        entry_exec_basis_bps=40.0,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        rt_fee_bps=D("18"),
    )
    assert net_exact is not None
    ls_tie = _make_leg("OKX", "SOL", r8=net_exact / 10.0, r24=1.0, cur_rate=1.0, next_settle_ts=t0 + 7200)
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=ll_mod,
        leg_s=ls_tie,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        rt_fee_bps=D("18"),
        policy=pol_h10,
        now_s=t0,
    ) == (False, "carry_opportunity_exceeds_harvest")

    # Negative carry clamps hurdle at 0 (does not lower min_net_bps or inflate)
    ls_neg = _make_leg("OKX", "SOL", r8=-1.0, r24=-1.0, cur_rate=-2.0, next_settle_ts=t0 + 7200)
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=ll_mod,
        leg_s=ls_neg,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        rt_fee_bps=D("18"),
        policy=pol_h10,
        now_s=t0,
    ) == (True, "basis_harvest")

    # Missing carry rate when horizon_h > 0 fails closed
    ls_missing = _make_leg("OKX", "SOL", r8=None, r24=None, cur_rate=None, next_settle_ts=t0 + 7200)
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=ll_mod,
        leg_s=ls_missing,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        rt_fee_bps=D("18"),
        policy=pol_h10,
        now_s=t0,
    ) == (False, "missing_carry_rate")

    # prefer_predicted_funding_rate (#188 integration): False uses current_rate (2.0 -> harvest), True uses predicted (5.0 -> hurdle suppresses)
    ls_pred_spike = replace(ls_mod, predicted_rate_bps_h=5.0)
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=ll_mod,
        leg_s=ls_pred_spike,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        rt_fee_bps=D("18"),
        policy=pol_h10,
        now_s=t0,
    ) == (True, "basis_harvest")
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=ll_mod,
        leg_s=ls_pred_spike,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        rt_fee_bps=D("18"),
        policy=replace(pol_h10, prefer_predicted_funding_rate=True),
        now_s=t0,
    ) == (False, "carry_opportunity_exceeds_harvest")


def test_basis_harvest_cex_settlement_defer_coordination_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = 1_800_000_000
    byb_settle = t0 + 900  # 15m <= 20m defer window
    pol = replace(
        load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml").policy,
        basis_harvest_min_net_bps=D("20"),
        basis_harvest_horizon_h=D("6"),
        cex_exit_defer_before_settle_mins=20,
        cex_exit_defer_dual_leg_net=True,
    )
    bbo_l = (100.24, 100.26)
    bbo_s = (99.99, 100.01)

    # 1. CEX receiving leg within 20m window + net positive window -> defers
    ll_recv = _make_leg("BYBIT", "AAA", interval_h=8, next_settle_ts=byb_settle, r8=-1.5, r24=-1.5, cur_rate=-2.0)
    ls_mild = _make_leg("HL", "AAA", interval_h=1, next_settle_ts=t0 + 600, r8=-0.5, r24=-0.5, cur_rate=-1.0)
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=ll_recv,
        leg_s=ls_mild,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        policy=pol,
        now_s=t0,
    ) == (False, "defer_collect_cex_settlement")

    # 2. If opposite leg pays more than CEX receives (net <= 0), harvest immediately without defer
    ls_bleed = _make_leg("HL", "AAA", interval_h=1, next_settle_ts=t0 + 600, r8=-0.5, r24=-0.5, cur_rate=-25.0)
    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=ll_recv,
        leg_s=ls_bleed,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        policy=pol,
        now_s=t0,
    ) == (True, "basis_harvest")

    # 3. Runtime persistence: pin survives restart and never defers twice
    plan_base = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(
        plan_base,
        state_path=tmp_path / "bh_defer.sqlite3",
        policy=replace(
            plan_base.policy,
            basis_harvest_min_net_bps=D("20"),
            basis_harvest_horizon_h=D("6"),
        ),
    )
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    clock = [float(t0)]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    spec_l = InstrumentSpec("AAAUSDT-LINEAR.BYBIT", "BYBIT", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("AAA-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}

    strat1 = _create_carry_strategy(plan, led, mode="paper")
    strat1._specs_from_cache = lambda: specs
    led.create_position(
        position_id="BH-DEF",
        symbol="AAA",
        long_venue="BYBIT",
        short_venue="OKX",
        iid_long=spec_l.instrument_id,
        iid_short=spec_s.instrument_id,
        opened_ts=t0 - 1800,  # inside min_hold_h=6 (carry_decay blocked, basis_harvest active)
        entry_l=100.0,
        entry_s=100.4,
        entry_basis_bps=40.0,
        target_base_qty=D("1"),
    )
    led.update_position_status("BH-DEF", status="OPEN", ts_s=t0 - 1790, long_base_qty=D("1"), short_base_qty=D("1"))
    strat1.live_quotes = {spec_l.instrument_id: bbo_l, spec_s.instrument_id: bbo_s}
    strat1.live_quote_ts = {spec_l.instrument_id: clock[0], spec_s.instrument_id: clock[0]}
    strat1.live_mids = {spec_l.instrument_id: 100.25, spec_s.instrument_id: 100.0}
    strat1.live_mid_ts = {spec_l.instrument_id: clock[0], spec_s.instrument_id: clock[0]}

    ll1 = replace(_make_leg("BYBIT", "AAA", interval_h=8, next_settle_ts=byb_settle, r8=-1.5, r24=-1.5, cur_rate=-2.0, bid=bbo_l[0], ask=bbo_l[1]), fetched_ts=t0)
    ls1 = replace(_make_leg("OKX", "AAA", interval_h=8, next_settle_ts=byb_settle + 2400, r8=0.5, r24=0.5, cur_rate=1.0, bid=bbo_s[0], ask=bbo_s[1]), fetched_ts=t0)
    strat1._apply_slow_snapshot({"AAA": {"BYBIT": ll1, "OKX": ls1}}, poll_ts_s=t0)
    assert led.active_positions()["BH-DEF"]["status"] == "OPEN"
    assert led.get_exit_defer_target_ts("BH-DEF") == byb_settle

    # Verify _on_fast_risk_timer does not prematurely clear carry_decay pin if BBO disappears
    strat1.live_quotes.pop(spec_l.instrument_id, None)
    strat1._on_fast_risk_timer(None)
    assert led.get_exit_defer_target_ts("BH-DEF") == byb_settle

    # Restart after BYBIT settled while OKX is now in window -> harvests immediately (no second defer)
    clock[0] = float(byb_settle + 1800)
    strat2 = _create_carry_strategy(plan, led, mode="paper")
    strat2._specs_from_cache = lambda: specs
    strat2.live_quotes = {spec_l.instrument_id: bbo_l, spec_s.instrument_id: bbo_s}
    strat2.live_quote_ts = {spec_l.instrument_id: clock[0], spec_s.instrument_id: clock[0]}
    strat2.live_mids = {spec_l.instrument_id: 100.25, spec_s.instrument_id: 100.0}
    strat2.live_mid_ts = {spec_l.instrument_id: clock[0], spec_s.instrument_id: clock[0]}
    ll2 = replace(ll1, next_settle_ts=byb_settle + 8 * HOUR, fetched_ts=int(clock[0]))
    ls2 = replace(ls1, next_settle_ts=int(clock[0]) + 600, fetched_ts=int(clock[0]))
    strat2._apply_slow_snapshot({"AAA": {"BYBIT": ll2, "OKX": ls2}}, poll_ts_s=int(clock[0]))
    pos_row = led.active_positions()["BH-DEF"]
    assert pos_row["status"] == "CLOSING"
    assert pos_row["close_reason"] == "basis_harvest"
    assert led.get_exit_defer_target_ts("BH-DEF") is None
    led.close()


def test_ledger_priority_entry_exec_vwap_and_sliced_close(tmp_path: Path) -> None:
    assert (
        close_reason_priority("basis_harvest")
        < close_reason_priority("carry_decay")
        < close_reason_priority("carry_inversion_30m")
        < close_reason_priority("basis_stop_30m")
        < close_reason_priority("soft_margin_guard_20pct")
        < close_reason_priority("margin_guard_25pct")
        < close_reason_priority("unhedged_timeout_kill")
    )
    assert is_risk_close_reason("basis_harvest") is False
    assert is_sliced_risk_close_reason("basis_harvest", basis_stop_via_closing=True) is False

    plan_base = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(plan_base, state_path=tmp_path / "vwap_sliced.sqlite3")
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    t0 = 1_800_000_000

    # Fallback to entry_basis_bps when no opening orders exist
    led.create_position(
        position_id="FB-1",
        symbol="ETH",
        long_venue="HL",
        short_venue="OKX",
        iid_long="ETH-USD-PERP.HYPERLIQUID",
        iid_short="ETH-USDT-SWAP.OKX",
        opened_ts=t0,
        entry_l=2000.0,
        entry_s=2004.0,
        entry_basis_bps=19.98,
        target_base_qty=D("0.1"),
    )
    assert led.compute_position_entry_exec_basis_bps("FB-1") == pytest.approx(19.98)
    assert led.compute_position_entry_exec_basis_bps("UNKNOWN-PID") is None

    # Actual opening fill VWAPs supersede mid entry_basis_bps
    led.create_position(
        position_id="BH-1",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long="SOL-USD-PERP.HYPERLIQUID",
        iid_short="SOL-USDT-SWAP.OKX",
        opened_ts=t0,
        entry_l=100.0,
        entry_s=100.2,
        entry_basis_bps=19.98,
        target_base_qty=D("1.0"),
    )
    led.register_order_intent(
        client_order_id="op-l", position_id="BH-1", venue="HL", instrument_id="SOL-USD-PERP.HYPERLIQUID",
        side="BUY", role="MAKER_OPEN", order_type="POST_ONLY", qty_contracts=D("1.0"), base_qty=D("1.0"), price=D("99.90"), ts_s=t0 + 1,
    )
    led.update_order_state("op-l", status="FILLED", filled_base_qty=D("1.0"), fill_price=D("99.90"), venue_order_id="V1", ts_s=t0 + 1)
    led.register_order_intent(
        client_order_id="op-s", position_id="BH-1", venue="OKX", instrument_id="SOL-USDT-SWAP.OKX",
        side="SELL", role="HEDGE_OPEN", order_type="IOC", qty_contracts=D("1.0"), base_qty=D("1.0"), price=D("100.40"), ts_s=t0 + 2,
    )
    led.update_order_state("op-s", status="FILLED", filled_base_qty=D("1.0"), fill_price=D("100.40"), venue_order_id="V2", ts_s=t0 + 2)
    led.update_position_status("BH-1", status="OPEN", ts_s=t0 + 2, long_base_qty=D("1.0"), short_base_qty=D("1.0"))

    vwap_basis = led.compute_position_entry_exec_basis_bps("BH-1")
    expected_vwap_basis = (100.40 - 99.90) / (0.5 * (99.90 + 100.40)) * 1e4
    assert vwap_basis == pytest.approx(expected_vwap_basis)

    # Sliced Maker-First close completion via PaperVenueGateway
    gw = PaperVenueGateway(fill_maker_immediately=True, use_realistic_bbo=True)
    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    gw.register_spec(spec_l, D("100.20"))
    gw.register_spec(spec_s, D("100.00"))
    gw.update_quote(spec_l.instrument_id, D("100.19"), D("100.21"))
    gw.update_quote(spec_s.instrument_id, D("99.99"), D("100.01"))
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}
    ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=plan.runtime, policy=plan.policy)

    quotes = {spec_l.instrument_id: (100.19, 100.21), spec_s.instrument_id: (99.99, 100.01)}
    mids = {spec_l.instrument_id: 100.20, spec_s.instrument_id: 100.00}
    assert ctrl.start_sliced_close("BH-1", specs=specs, quotes=quotes, mids=mids, reason="basis_harvest", now_s=t0 + 100) is True
    while "BH-1" in led.active_positions():
        ctrl.advance_pending_slices(specs=specs, quotes=quotes, mids=mids, now_s=t0 + 101)
    row = dict(led.conn.execute("SELECT status, close_reason, realized_pnl_usd FROM positions WHERE position_id='BH-1'").fetchone())
    assert row["status"] == "CLOSED" and row["close_reason"] == "basis_harvest"
    assert D(row["realized_pnl_usd"]) > D("0")

    # basis_harvest never triggers stop-loss cooldown
    assert "SOL" not in led.stop_loss_cooldown_symbols(now_s=t0 + 110, cooldown_hours=24, margin_guard_cooldown_hours=2)
    led.close()


def test_basis_harvest_safe_bounce_abort_and_risk_preemption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = 1_800_000_000
    plan_base = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(
        plan_base,
        state_path=tmp_path / "bounce.sqlite3",
        policy=replace(
            plan_base.policy,
            basis_harvest_min_net_bps=D("20"),
            basis_harvest_horizon_h=D("6"),
        ),
    )
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    gw = DelayedAsyncVenueGateway()
    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    gw.register_spec(spec_l)
    gw.register_spec(spec_s)
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}
    ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=plan.runtime, policy=plan.policy)

    led.create_position(
        position_id="BNC-1",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long=spec_l.instrument_id,
        iid_short=spec_s.instrument_id,
        opened_ts=t0 - 600,
        entry_l=100.0,
        entry_s=100.4,
        entry_basis_bps=40.0,
        target_base_qty=D("1.0"),
    )
    led.update_position_status("BNC-1", status="OPEN", ts_s=t0 - 590, long_base_qty=D("1.0"), short_base_qty=D("1.0"))

    quotes_conv = {spec_l.instrument_id: (100.09, 100.11), spec_s.instrument_id: (99.89, 99.91)}
    mids_conv = {spec_l.instrument_id: 100.10, spec_s.instrument_id: 99.90}
    assert ctrl.start_sliced_close("BNC-1", specs=specs, quotes=quotes_conv, mids=mids_conv, reason="basis_harvest", now_s=t0) is True
    mk_coid = gw.submitted[-1]["client_order_id"]

    # 1. Async cancel pending -> refuses revert until cancel completes, does not increment attempts
    assert ctrl.abort_basis_harvest_close("BNC-1", specs=specs, live_mids=mids_conv, live_quotes=quotes_conv, now_s=t0 + 2) == "cancel_pending"
    assert led.active_positions()["BNC-1"]["status"] == "CLOSING"
    assert mk_coid in gw.cancel_requests

    # 2. Racing partial fill (0.5 SOL) on cancel -> submits IOC hedge, refuses revert while hedge OPEN!
    gw.deliver_cancel(mk_coid, filled_base_qty=D("0.5"), avg_fill_price=D("100.10"))
    timed_out = ctrl.poll_active_orders(live_mids=mids_conv, now_s=t0 + 3, live_quotes=quotes_conv)
    assert timed_out == []
    assert ctrl._slice_attempts.get("BNC-1", 0) == 0
    hg_coid = gw.submitted[-1]["client_order_id"]
    assert gw.submitted[-1]["order_type"] == "IOC"
    assert ctrl.abort_basis_harvest_close("BNC-1", specs=specs, live_mids=mids_conv, live_quotes=quotes_conv, now_s=t0 + 4) == "refused:hedge_in_flight"

    # 3. Once hedge fills symmetrically (remaining 0.5 / 0.5 hedged), bounce abort reverts cleanly!
    gw.deliver_fill(hg_coid, filled_base_qty=D("0.5"), avg_fill_price=D("99.90"))
    ctrl.poll_active_orders(live_mids=mids_conv, now_s=t0 + 5, live_quotes=quotes_conv)
    assert ctrl.abort_basis_harvest_close("BNC-1", specs=specs, live_mids=mids_conv, live_quotes=quotes_conv, now_s=t0 + 6) == "reverted"
    pos_open = led.active_positions()["BNC-1"]
    assert pos_open["status"] == "OPEN"
    assert pos_open["close_reason"] is None
    assert pos_open["long_base_qty"] == "0.5" and pos_open["short_base_qty"] == "0.5"
    evts = [json.loads(r["payload"]) for r in led.conn.execute("SELECT payload FROM events WHERE kind='closing_reverted_to_open'").fetchall()]
    assert any(e.get("position_id") == "BNC-1" and e.get("reason") == "basis_harvest_bounce" for e in evts)

    # 4. Refusal when unhedged exposure or untracked open order exists
    led.update_position_status("BNC-1", status="CLOSING", ts_s=t0 + 10, long_base_qty=D("0.5"), short_base_qty=D("0.1"), close_reason="basis_harvest")
    assert ctrl.abort_basis_harvest_close("BNC-1", specs=specs, live_mids=mids_conv, live_quotes=quotes_conv, now_s=t0 + 11) == "refused:unhedged_exposure"

    led.update_position_status("BNC-1", status="CLOSING", ts_s=t0 + 11, long_base_qty=D("0.5"), short_base_qty=D("0.5"), close_reason="basis_harvest")
    led.register_order_intent(
        client_order_id="untracked1",
        position_id="BNC-1",
        venue="HL",
        instrument_id=spec_l.instrument_id,
        side="SELL",
        role="MAKER_CLOSE",
        order_type="POST_ONLY",
        qty_contracts=D("0.5"),
        base_qty=D("0.5"),
        price=D("100.10"),
        ts_s=t0 + 11,
    )
    assert ctrl.abort_basis_harvest_close("BNC-1", specs=specs, live_mids=mids_conv, live_quotes=quotes_conv, now_s=t0 + 11) == "refused:untracked_open_orders"
    led.update_order_state("untracked1", status="CANCELED", ts_s=t0 + 11)

    # 5. Refusal when preempted by carry_decay, sliced risk reasons, or hard emergency_close
    for higher_reason in ("carry_decay", "carry_inversion_30m", "basis_stop_30m", "soft_margin_guard_20pct"):
        ctrl.start_sliced_close("BNC-1", specs=specs, quotes=quotes_conv, mids=mids_conv, reason=higher_reason, now_s=t0 + 13)
        assert led.active_positions()["BNC-1"]["close_reason"] == higher_reason
        assert ctrl.abort_basis_harvest_close("BNC-1", specs=specs, live_mids=mids_conv, live_quotes=quotes_conv, now_s=t0 + 14) == "refused:close_reason_mismatch"
        for coid in list(ctrl._active_makers):
            gw.deliver_cancel(coid, filled_base_qty=D("0"))
        ctrl.poll_active_orders(live_mids=mids_conv, now_s=t0 + 15, live_quotes=quotes_conv)
        led.update_position_status("BNC-1", status="CLOSING", ts_s=t0 + 15, close_reason="basis_harvest")

    # 6. Graceful shutdown reverts balanced basis_harvest CLOSING to OPEN; hard emergency close preempts
    ctrl.reconcile_shutdown_positions(specs=specs, now_s=t0 + 20, live_mids=mids_conv)
    assert led.active_positions()["BNC-1"]["status"] == "OPEN"
    assert led.active_positions()["BNC-1"]["close_reason"] is None

    ctrl.start_sliced_close("BNC-1", specs=specs, quotes=quotes_conv, mids=mids_conv, reason="basis_harvest", now_s=t0 + 21)
    ctrl.emergency_close_position("BNC-1", specs=specs, reason="margin_guard_25pct", now_s=t0 + 22, live_mids=mids_conv)
    assert led.active_positions()["BNC-1"]["close_reason"] == "margin_guard_25pct"
    assert ctrl.abort_basis_harvest_close("BNC-1", specs=specs, live_mids=mids_conv, live_quotes=quotes_conv, now_s=t0 + 22) == "refused:emergency_close_active"
    led.close()

    # 7. Runtime _on_fast_risk_timer end-to-end trigger -> bounce revert -> re-trigger -> close
    clock = [float(t0)]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    plan_rt = replace(plan, state_path=tmp_path / "rt_bh.sqlite3")
    led_rt = CarryLedger(plan_rt.state_path, plan_rt.fingerprint(), ledger_domain="paper")
    strat = _create_carry_strategy(plan_rt, led_rt, mode="paper")
    strat._specs_from_cache = lambda: specs
    strat.paper_gateway.register_spec(spec_l, D("100.0"))
    strat.paper_gateway.register_spec(spec_s, D("100.4"))
    led_rt.create_position(
        position_id="RT-1",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long=spec_l.instrument_id,
        iid_short=spec_s.instrument_id,
        opened_ts=t0 - 300,
        entry_l=100.0,
        entry_s=100.4,
        entry_basis_bps=40.0,
        target_base_qty=D("1.0"),
    )
    led_rt.update_position_status("RT-1", status="OPEN", ts_s=t0 - 290, long_base_qty=D("1.0"), short_base_qty=D("1.0"))
    strat.snapshot = {
        "SOL": {
            "HL": replace(_make_leg("HL", "SOL", interval_h=1, next_settle_ts=t0 + 3600, r8=0.0, cur_rate=0.0), fetched_ts=t0),
            "OKX": replace(_make_leg("OKX", "SOL", interval_h=8, next_settle_ts=t0 + 8 * HOUR, r8=1.0, cur_rate=1.0), fetched_ts=t0),
        }
    }

    # Quotes converge -> fast risk timer opens basis_harvest CLOSING with resting maker
    strat._ingest_quote(spec_l.instrument_id, 100.09, 100.11, int(clock[0] * 1e9))
    strat._ingest_quote(spec_s.instrument_id, 99.89, 99.91, int(clock[0] * 1e9))
    strat._on_fast_risk_timer(None)
    assert led_rt.active_positions()["RT-1"]["status"] == "CLOSING"
    assert led_rt.active_positions()["RT-1"]["close_reason"] == "basis_harvest"
    assert strat.controller.has_active_maker_for_position("RT-1")

    # Quotes bounce back to wide basis (+35 bps) -> fast risk timer cancels resting maker and reverts to OPEN
    clock[0] = float(t0 + 2)
    strat._ingest_quote(spec_l.instrument_id, 99.99, 100.01, int(clock[0] * 1e9))
    strat._ingest_quote(spec_s.instrument_id, 100.34, 100.36, int(clock[0] * 1e9))
    strat._on_fast_risk_timer(None)
    assert led_rt.active_positions()["RT-1"]["status"] == "OPEN"
    assert led_rt.active_positions()["RT-1"]["close_reason"] is None
    assert not strat.controller.has_active_maker_for_position("RT-1")

    # Quotes converge again and fill both Maker-First slices -> position closes with basis_harvest
    clock[0] = float(t0 + 4)
    strat._ingest_quote(spec_l.instrument_id, 100.09, 100.11, int(clock[0] * 1e9))
    strat._ingest_quote(spec_s.instrument_id, 99.89, 99.91, int(clock[0] * 1e9))
    strat._on_fast_risk_timer(None)
    assert led_rt.active_positions()["RT-1"]["status"] == "CLOSING"
    for step_t, (b_px, a_px) in ((6, (100.15, 100.17)), (8, (100.18, 100.20))):
        clock[0] = float(t0 + step_t)
        strat._ingest_quote(spec_l.instrument_id, b_px, a_px, int(clock[0] * 1e9))
        strat._on_fast_risk_timer(None)
    rt_row = dict(led_rt.conn.execute("SELECT status, close_reason, realized_pnl_usd FROM positions WHERE position_id='RT-1'").fetchone())
    assert rt_row["status"] == "CLOSED" and rt_row["close_reason"] == "basis_harvest"
    assert D(rt_row["realized_pnl_usd"]) > D("0")
    led_rt.close()


def test_replay_basis_harvest_parity_and_param_scan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"

    # Build tape where basis converges strongly at +2h (+40 -> -20 bps) then bounces back (+40 bps) before 7h carry_decay
    tape_dir = tmp_path / "tape_bh"
    tape_dir.mkdir()
    _write_gz(
        tape_dir / "slow_snapshots_20270115.jsonl.gz",
        [
            {
                "ts": t0,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=2.0, b=100.38, a=100.42),
                ],
            },
            {
                "ts": t0 + 2 * HOUR,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 3 * HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=1.0, cr=1.0, b=99.99, a=100.01),
                ],
            },
            {
                "ts": t0 + 4 * HOUR,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 5 * HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=1.0, cr=1.0, b=100.38, a=100.42),
                ],
            },
            {
                "ts": t0 + 7 * HOUR,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 8 * HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=0.1, cr=0.1, b=100.38, a=100.42),
                ],
            },
        ],
    )
    _write_gz(
        tape_dir / "fast_bbo_20270115.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            {"ts": t0 + 2 * HOUR + 0.4, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
            {"ts": t0 + 2 * HOUR + 0.5, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
            {"ts": t0 + 2 * HOUR + 1.0, "iid": hl_iid, "b": 100.28, "a": 100.30, "m": 100.29},
            {"ts": t0 + 2 * HOUR + 2.0, "iid": hl_iid, "b": 100.31, "a": 100.33, "m": 100.32},
            {"ts": t0 + 2 * HOUR + 3.0, "iid": hl_iid, "b": 100.34, "a": 100.36, "m": 100.35},
            {"ts": t0 + 7 * HOUR + 0.4, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 7 * HOUR + 0.5, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t0 + 7 * HOUR + 1.0, "iid": hl_iid, "b": 100.42, "a": 100.44, "m": 100.43},
            {"ts": t0 + 7 * HOUR + 2.0, "iid": hl_iid, "b": 100.45, "a": 100.47, "m": 100.46},
            {"ts": t0 + 7 * HOUR + 3.0, "iid": hl_iid, "b": 100.48, "a": 100.50, "m": 100.49},
        ],
    )

    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    rep_off = replay_tape(tape_dir=tape_dir, plan=plan, execution_mode="hybrid")
    assert rep_off["summary"]["total_trades"] == 1
    assert rep_off["summary"]["basis_harvest_trades"] == 0
    assert "carry_decay" in rep_off["by_close_reason"]

    rep_on = replay_tape(
        tape_dir=tape_dir,
        plan=plan,
        policy_override=replace(plan.policy, basis_harvest_min_net_bps=D("25"), basis_harvest_horizon_h=D("6")),
        execution_mode="hybrid",
    )
    assert rep_on["summary"]["total_trades"] >= 1
    assert rep_on["summary"]["basis_harvest_trades"] >= 1
    assert rep_on["diagnostics"]["basis_harvest_triggers"] >= 1
    assert D(rep_on["summary"]["net_pnl_usd"]) > D(rep_off["summary"]["net_pnl_usd"])
    assert rep_on["summary"]["avg_hold_hours"] < rep_off["summary"]["avg_hold_hours"]
    assert rep_on["summary"]["capital_turnover"] > 0.0

    # Parameter scan API + CLI validation (both JSON and text table output)
    scan = scan_basis_harvest_params(
        tape_dir=tape_dir,
        plan=plan,
        min_net_bps_values=(D("20"), D("40")),
        horizon_h_values=(D("0"), D("6")),
    )
    assert scan["baseline"]["basis_harvest_min_net_bps"] == "0"
    assert len(scan["candidates"]) == 4
    for row in scan["candidates"]:
        assert "delta_net_pnl_usd" in row
        assert "delta_avg_hold_hours" in row
        assert "delta_capital_turnover" in row

    scan_json = tmp_path / "scan.json"
    rc_scan = replay_main([
        "--tape-dir", str(tape_dir),
        "--config", str(REPO_ROOT / "config" / "carry-paper.toml"),
        "--scan-basis-harvest",
        "--scan-min-net-bps", "20,40",
        "--scan-horizon-h", "0,6",
        "--json-out", str(scan_json),
    ])
    assert rc_scan == 0
    text_out = capsys.readouterr().out
    assert "Baseline (disabled):" in text_out and "DELTA_NET" in text_out
    scan_loaded = json.loads(scan_json.read_text(encoding="utf-8"))
    assert len(scan_loaded["candidates"]) == 4

    rc_bad = replay_main([
        "--tape-dir", str(tape_dir),
        "--config", str(REPO_ROOT / "config" / "carry-paper.toml"),
        "--basis-harvest-horizon-h", "6",
    ])
    assert rc_bad == 2

    # Replay bounce abort mid-closing + CEX settlement deferral
    tape_bounce = tmp_path / "tape_bounce"
    tape_bounce.mkdir()
    _write_gz(
        tape_bounce / "slow_snapshots_20270116.jsonl.gz",
        [
            {
                "ts": t0,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=2.0, b=100.38, a=100.42),
                ],
            },
            {
                "ts": t0 + 2 * HOUR,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 3 * HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=1.0, cr=1.0, b=99.99, a=100.01),
                ],
            },
            {
                "ts": t0 + 7 * HOUR + 2700,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 8 * HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=1.0, cr=2.0, b=99.99, a=100.01),
                ],
            },
            {
                "ts": t0 + 9 * HOUR,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 10 * HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 17 * HOUR, r8=1.0, cr=1.0, b=99.99, a=100.01),
                ],
            },
        ],
    )
    _write_gz(
        tape_bounce / "fast_bbo_20270116.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            {"ts": t0 + 2 * HOUR - 0.5, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
            {"ts": t0 + 2 * HOUR - 0.4, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
            # Wide bounce BEFORE maker crosses -> aborts CLOSING back to OPEN!
            {"ts": t0 + 2 * HOUR + 1.2, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 2 * HOUR + 1.3, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            # At +7h+2700s (15m before OKX settlement at +8h), converges again -> defers until settlement
            {"ts": t0 + 7 * HOUR + 2700 - 0.5, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
            {"ts": t0 + 7 * HOUR + 2700 - 0.4, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
            # After OKX settlement at +9h, harvests cleanly via slices
            {"ts": t0 + 9 * HOUR - 0.5, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
            {"ts": t0 + 9 * HOUR - 0.4, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
            {"ts": t0 + 9 * HOUR + 1.0, "iid": hl_iid, "b": 100.28, "a": 100.30, "m": 100.29},
            {"ts": t0 + 9 * HOUR + 2.0, "iid": hl_iid, "b": 100.31, "a": 100.33, "m": 100.32},
            {"ts": t0 + 9 * HOUR + 3.0, "iid": hl_iid, "b": 100.34, "a": 100.36, "m": 100.35},
        ],
    )
    rep_bnc = replay_tape(
        tape_dir=tape_bounce,
        plan=plan,
        policy_override=replace(plan.policy, basis_harvest_min_net_bps=D("25"), basis_harvest_horizon_h=D("6")),
        execution_mode="hybrid",
    )
    assert rep_bnc["diagnostics"]["basis_harvest_bounces"] >= 1
    assert rep_bnc["diagnostics"]["basis_harvest_defers"] >= 1
    assert "basis_harvest" in rep_bnc["by_close_reason"]


def test_basis_harvest_missing_bbo_blocks_rest_mid_dual_taker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = 1_800_000_000
    plan_base = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(
        plan_base,
        state_path=tmp_path / "guard_bbo.sqlite3",
        policy=replace(
            plan_base.policy,
            basis_harvest_min_net_bps=D("20"),
            basis_harvest_horizon_h=D("0"),
        ),
        runtime=replace(
            plan_base.runtime,
            maker_max_attempts=1,
            close_vacuum_defer_max_secs=5,
            max_close_cross_spread_bps=D("10"),
        ),
    )
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    gw = DelayedAsyncVenueGateway()
    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    gw.register_spec(spec_l)
    gw.register_spec(spec_s)
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}
    ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=plan.runtime, policy=plan.policy)

    led.create_position(
        position_id="GRD-1",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long=spec_l.instrument_id,
        iid_short=spec_s.instrument_id,
        opened_ts=t0 - 300,
        entry_l=100.0,
        entry_s=100.4,
        entry_basis_bps=40.0,
        target_base_qty=D("1.0"),
    )
    led.update_position_status(
        "GRD-1", status="CLOSING", ts_s=t0 - 1, long_base_qty=D("1.0"), short_base_qty=D("1.0"), close_reason="basis_harvest"
    )
    # Force exhausted maker attempts AND expired vacuum defer while OKX live BBO is missing and REST mids exist
    ctrl._slice_attempts["GRD-1"] = plan.runtime.maker_max_attempts
    led.record_close_vacuum_defer_start(
        "GRD-1",
        reason="basis_harvest:missing_bbo",
        spread_bps=D("0"),
        deadline_secs=plan.runtime.close_vacuum_defer_max_secs,
        ts_s=t0 - 20,
    )
    partial_quotes = {spec_l.instrument_id: (100.19, 100.21)}
    rest_mids = {spec_l.instrument_id: 100.20, spec_s.instrument_id: 100.00}
    submitted_before = len(gw.submitted)
    assert ctrl.advance_pending_slices(specs=specs, quotes=partial_quotes, mids=rest_mids, now_s=t0) == []
    assert len(gw.submitted) == submitted_before
    pos_grd = led.active_positions()["GRD-1"]
    assert pos_grd["status"] == "OPEN"
    assert pos_grd["close_reason"] is None

    # Disappeared harvest edge also refuses subsequent dual-taker slice and reverts safely to OPEN
    led.update_position_status("GRD-1", status="CLOSING", ts_s=t0 + 1, close_reason="basis_harvest")
    ctrl._slice_attempts["GRD-1"] = plan.runtime.maker_max_attempts
    wide_quotes = {spec_l.instrument_id: (99.99, 100.01), spec_s.instrument_id: (100.39, 100.41)}
    assert ctrl.advance_pending_slices(
        specs=specs,
        quotes=wide_quotes,
        mids={spec_l.instrument_id: 100.00, spec_s.instrument_id: 100.40},
        now_s=t0 + 2,
    ) == []
    assert len(gw.submitted) == submitted_before
    assert led.active_positions()["GRD-1"]["status"] == "OPEN"

    # Risk-preempted CLOSING(soft_margin_guard_20pct) STILL falls back to REST-mid dual-taker
    led.update_position_status("GRD-1", status="CLOSING", ts_s=t0 + 3, close_reason="soft_margin_guard_20pct")
    ctrl._slice_attempts["GRD-1"] = plan.runtime.maker_max_attempts
    led.record_close_vacuum_defer_start(
        "GRD-1",
        reason="soft_margin_guard_20pct:missing_bbo",
        spread_bps=D("0"),
        deadline_secs=plan.runtime.close_vacuum_defer_max_secs,
        ts_s=t0 - 20,
    )
    assert "GRD-1" in ctrl.advance_pending_slices(specs=specs, quotes=partial_quotes, mids=rest_mids, now_s=t0 + 4)
    assert len(gw.submitted) == submitted_before + 2
    assert {o["order_type"] for o in gw.submitted[-2:]} == {"IOC"}
    last_roles = {
        r["role"]
        for r in led.conn.execute(
            "SELECT role FROM orders WHERE client_order_id IN (?, ?)",
            (gw.submitted[-2]["client_order_id"], gw.submitted[-1]["client_order_id"]),
        ).fetchall()
    }
    assert last_roles == {"TAKER_CLOSE"}

    # Imbalanced CLOSING(basis_harvest) STILL closes the residual leg using REST mids when opposite BBO is missing
    led.create_position(
        position_id="IMB-1",
        symbol="ETH",
        long_venue="HL",
        short_venue="OKX",
        iid_long="ETH-USD-PERP.HYPERLIQUID",
        iid_short="ETH-USDT-SWAP.OKX",
        opened_ts=t0 - 300,
        entry_l=2000.0,
        entry_s=2008.0,
        entry_basis_bps=40.0,
        target_base_qty=D("1.0"),
    )
    eth_l = InstrumentSpec("ETH-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    eth_s = InstrumentSpec("ETH-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    gw.register_spec(eth_l)
    gw.register_spec(eth_s)
    specs_imb = {**specs, eth_l.instrument_id: eth_l, eth_s.instrument_id: eth_s}
    led.update_position_status(
        "IMB-1", status="CLOSING", ts_s=t0 + 5, long_base_qty=D("0.8"), short_base_qty=D("0.2"), close_reason="basis_harvest"
    )
    sub_before_imb = len(gw.submitted)
    assert "IMB-1" in ctrl.advance_pending_slices(
        specs=specs_imb,
        quotes={eth_l.instrument_id: (2000.0, 2000.5)},  # eth_s missing
        mids={eth_l.instrument_id: 2000.25, eth_s.instrument_id: 2000.0},
        now_s=t0 + 6,
    )
    assert len(gw.submitted) == sub_before_imb + 2
    led.close()

    # Runtime _on_fast_risk_timer cancels resting maker & reverts when one BBO goes stale/missing
    clock = [float(t0)]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    plan_rt = replace(plan, state_path=tmp_path / "rt_missing_bbo.sqlite3")
    led_rt = CarryLedger(plan_rt.state_path, plan_rt.fingerprint(), ledger_domain="paper")
    strat = _create_carry_strategy(plan_rt, led_rt, mode="paper")
    strat._specs_from_cache = lambda: specs
    strat.paper_gateway.register_spec(spec_l, D("100.10"))
    strat.paper_gateway.register_spec(spec_s, D("99.90"))
    led_rt.create_position(
        position_id="RT-MISS",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long=spec_l.instrument_id,
        iid_short=spec_s.instrument_id,
        opened_ts=t0 - 300,
        entry_l=100.0,
        entry_s=100.4,
        entry_basis_bps=40.0,
        target_base_qty=D("1.0"),
    )
    led_rt.update_position_status("RT-MISS", status="OPEN", ts_s=t0 - 290, long_base_qty=D("1.0"), short_base_qty=D("1.0"))
    strat._ingest_quote(spec_l.instrument_id, 100.09, 100.11, int(clock[0] * 1e9))
    strat._ingest_quote(spec_s.instrument_id, 99.89, 99.91, int(clock[0] * 1e9))
    strat._on_fast_risk_timer(None)
    assert led_rt.active_positions()["RT-MISS"]["status"] == "CLOSING"
    assert strat.controller.has_active_maker_for_position("RT-MISS")

    # Expire OKX BBO past quote_stale_secs while keeping REST mid available
    clock[0] = float(t0 + plan_rt.runtime.quote_stale_secs + 2)
    strat._ingest_quote(spec_l.instrument_id, 100.09, 100.11, int(clock[0] * 1e9))
    strat._on_fast_risk_timer(None)
    assert led_rt.active_positions()["RT-MISS"]["status"] == "OPEN"
    assert not strat.controller.has_active_maker_for_position("RT-MISS")
    led_rt.close()

    # Replay: missing/stale BBO on balanced CLOSING(basis_harvest) must NOT fall back to REST-mid dual-taker
    hl_iid, okx_iid = spec_l.instrument_id, spec_s.instrument_id
    tape_miss = tmp_path / "tape_miss_bbo"
    tape_miss.mkdir()
    _write_gz(
        tape_miss / "slow_snapshots_20270120.jsonl.gz",
        [
            {
                "ts": t0,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=2.0, b=100.38, a=100.42),
                ],
            },
            {
                "ts": t0 + 1800,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=0.5, cr=0.5, b=99.99, a=100.01),
                ],
            },
        ],
    )
    _write_gz(
        tape_miss / "fast_bbo_20270120.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            # At +1798s both BBOs converge -> starts CLOSING(basis_harvest); slice 1 fills at +1799s leaving 0.5 SOL open
            {"ts": t0 + 1798.0, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
            {"ts": t0 + 1798.1, "iid": hl_iid, "b": 100.19, "a": 100.21, "m": 100.20},
            {"ts": t0 + 1799.0, "iid": hl_iid, "b": 100.22, "a": 100.24, "m": 100.23},
            # Now stop sending OKX ticks while HL refreshes past quote_stale_secs (15s) -> OKX BBO goes stale, REST mid exists
            {"ts": t0 + 1825.0, "iid": hl_iid, "b": 100.19, "a": 100.21, "m": 100.20},
        ],
    )
    rep_miss = replay_tape(
        tape_dir=tape_miss,
        plan=plan,
        runtime_override=replace(plan.runtime, maker_max_attempts=1, close_vacuum_defer_max_secs=2),
        execution_mode="hybrid",
    )
    assert rep_miss["summary"]["total_trades"] == 0
    assert rep_miss["summary"]["open_positions_count"] == 1
    assert rep_miss["open_positions"][0]["status"] == "OPEN"
    assert D(rep_miss["open_positions"][0]["long_base_qty"]) > D("0")


def test_basis_harvest_pinned_defer_survives_stale_slow_legs_horizon_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = 1_800_000_000
    defer_ts = t0 + 900
    pol = CarryPolicy(basis_harvest_min_net_bps=D("20"), basis_harvest_horizon_h=D("0"))
    bbo_l = (100.24, 100.26)
    bbo_s = (99.99, 100.01)

    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=None,
        leg_s=None,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        rt_fee_bps=D("18"),
        policy=pol,
        now_s=t0 + 300,
        pinned_defer_ts=defer_ts,
    ) == (False, "defer_collect_cex_settlement")

    assert should_exit_basis_harvest(
        entry_exec_basis_bps=40.0,
        leg_l=None,
        leg_s=None,
        long_bbo=bbo_l,
        short_bbo=bbo_s,
        rt_fee_bps=D("18"),
        policy=pol,
        now_s=defer_ts,
        pinned_defer_ts=defer_ts,
    ) == (True, "basis_harvest")

    # End-to-end runtime check with stale slow snapshot & horizon_h=0
    plan_base = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(
        plan_base,
        state_path=tmp_path / "stale_pin.sqlite3",
        policy=replace(plan_base.policy, basis_harvest_min_net_bps=D("20"), basis_harvest_horizon_h=D("0")),
    )
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    clock = [float(t0 + 300)]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    spec_l = InstrumentSpec("AAAUSDT-LINEAR.BYBIT", "BYBIT", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("AAA-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}
    strat = _create_carry_strategy(plan, led, mode="paper")
    strat._specs_from_cache = lambda: specs
    led.create_position(
        position_id="PIN-STALE",
        symbol="AAA",
        long_venue="BYBIT",
        short_venue="OKX",
        iid_long=spec_l.instrument_id,
        iid_short=spec_s.instrument_id,
        opened_ts=t0 - 1800,
        entry_l=100.0,
        entry_s=100.4,
        entry_basis_bps=40.0,
        target_base_qty=D("1"),
    )
    led.update_position_status("PIN-STALE", status="OPEN", ts_s=t0 - 1790, long_base_qty=D("1"), short_base_qty=D("1"))
    led.record_exit_defer_target("PIN-STALE", target_ts=defer_ts, ts_s=t0)
    # Slow legs fetched long ago (stale)
    strat.snapshot = {
        "AAA": {
            "BYBIT": replace(_make_leg("BYBIT", "AAA", interval_h=8, next_settle_ts=defer_ts), fetched_ts=t0 - 5000),
            "OKX": replace(_make_leg("OKX", "AAA", interval_h=8, next_settle_ts=defer_ts + 3600), fetched_ts=t0 - 5000),
        }
    }
    strat._ingest_quote(spec_l.instrument_id, bbo_l[0], bbo_l[1], int(clock[0] * 1e9))
    strat._ingest_quote(spec_s.instrument_id, bbo_s[0], bbo_s[1], int(clock[0] * 1e9))
    strat._on_fast_risk_timer(None)
    assert led.active_positions()["PIN-STALE"]["status"] == "OPEN"
    assert led.get_exit_defer_target_ts("PIN-STALE") == defer_ts

    clock[0] = float(defer_ts)
    strat._ingest_quote(spec_l.instrument_id, bbo_l[0], bbo_l[1], int(clock[0] * 1e9))
    strat._ingest_quote(spec_s.instrument_id, bbo_s[0], bbo_s[1], int(clock[0] * 1e9))
    strat._on_fast_risk_timer(None)
    assert led.active_positions()["PIN-STALE"]["status"] == "CLOSING"
    assert led.active_positions()["PIN-STALE"]["close_reason"] == "basis_harvest"
    led.close()


def test_post_settlement_fast_close_funding_entitlement_live_and_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = 1_800_000_000
    settle_ts = t0 + HOUR
    plan_base = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(plan_base, state_path=tmp_path / "settle_entitle.sqlite3")
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    clock = [float(t0)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}

    snap_legs = {
        "SOL": {
            "HL": replace(_make_leg("HL", "SOL", interval_h=1, next_settle_ts=settle_ts + HOUR, r8=-1.0, cur_rate=-1.0, bid=99.99, ask=100.01), fetched_ts=settle_ts + 120),
            "OKX": replace(_make_leg("OKX", "SOL", interval_h=8, next_settle_ts=settle_ts + 8 * HOUR, r8=2.0, cur_rate=2.0, bid=99.99, ask=100.01), fetched_ts=settle_ts + 120),
        }
    }
    strat = _create_carry_strategy(plan, led, mode="paper")
    strat._specs_from_cache = lambda: specs
    strat.feed = SimpleNamespace(
        recent_settlements=lambda venue, _sym: ((settle_ts, -10.0),) if venue == "HL" else ((settle_ts, 20.0),),
    )

    # Scenario A: Active position PART-1 held 1.0 SOL across settle_ts, partially closed to 0.4 before slow poll,
    # plus a late fee reconciliation event on opening order that must NOT shift filled_ts!
    led.create_position(
        position_id="PART-1",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long=spec_l.instrument_id,
        iid_short=spec_s.instrument_id,
        opened_ts=t0,
        entry_l=100.0,
        entry_s=100.4,
        entry_basis_bps=40.0,
        target_base_qty=D("1.0"),
    )
    for coid, iid, venue, side, role, px in (
        ("p-op-l", spec_l.instrument_id, "HL", "BUY", "MAKER_OPEN", D("100.0")),
        ("p-op-s", spec_s.instrument_id, "OKX", "SELL", "HEDGE_OPEN", D("100.4")),
    ):
        led.register_order_intent(
            client_order_id=coid, position_id="PART-1", venue=venue, instrument_id=iid,
            side=side, role=role, order_type="LIMIT", qty_contracts=D("1.0"), base_qty=D("1.0"), price=px, ts_s=t0 + 1,
        )
        led.update_order_state(coid, status="FILLED", filled_base_qty=D("1.0"), fill_price=px, ts_s=t0 + 2)
    for coid, iid, venue, side, role, px in (
        ("p-cl-l", spec_l.instrument_id, "HL", "SELL", "MAKER_CLOSE", D("100.2")),
        ("p-cl-s", spec_s.instrument_id, "OKX", "BUY", "HEDGE_CLOSE", D("100.0")),
    ):
        led.register_order_intent(
            client_order_id=coid, position_id="PART-1", venue=venue, instrument_id=iid,
            side=side, role=role, order_type="LIMIT", qty_contracts=D("0.6"), base_qty=D("0.6"), price=px, ts_s=settle_ts + 3,
        )
        led.update_order_state(coid, status="FILLED", filled_base_qty=D("0.6"), fill_price=px, ts_s=settle_ts + 4)
    led.update_position_status("PART-1", status="CLOSING", ts_s=settle_ts + 4, long_base_qty=D("0.4"), short_base_qty=D("0.4"), close_reason="basis_harvest")
    led.set_order_fee_and_reconcile_closed(
        "p-op-l", D("0.0150"),
        maker_fee_bps_by_venue=plan.policy.maker_fee_bps_by_venue,
        taker_fee_bps_by_venue=plan.policy.taker_fee_bps_by_venue,
        ts_s=settle_ts + 50,
    )

    # Scenario B: Position FAST-1 fast-closed completely right at settle_ts (+2s) BEFORE slow poll
    led.create_position(
        position_id="FAST-1",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long=spec_l.instrument_id,
        iid_short=spec_s.instrument_id,
        opened_ts=t0,
        entry_l=100.0,
        entry_s=100.4,
        entry_basis_bps=40.0,
        target_base_qty=D("1.0"),
    )
    for coid, iid, venue, side, role, px, ts_fill in (
        ("f-op-l", spec_l.instrument_id, "HL", "BUY", "MAKER_OPEN", D("100.0"), t0 + 2),
        ("f-op-s", spec_s.instrument_id, "OKX", "SELL", "HEDGE_OPEN", D("100.4"), t0 + 3),
        ("f-cl-l", spec_l.instrument_id, "HL", "SELL", "MAKER_CLOSE", D("100.2"), settle_ts + 2),
        ("f-cl-s", spec_s.instrument_id, "OKX", "BUY", "HEDGE_CLOSE", D("100.0"), settle_ts + 2),
    ):
        led.register_order_intent(
            client_order_id=coid, position_id="FAST-1", venue=venue, instrument_id=iid,
            side=side, role=role, order_type="LIMIT", qty_contracts=D("1.0"), base_qty=D("1.0"), price=px, ts_s=ts_fill - 1,
        )
        led.update_order_state(coid, status="FILLED", filled_base_qty=D("1.0"), fill_price=px, ts_s=ts_fill)
    led.update_position_status(
        "FAST-1", status="CLOSED", ts_s=settle_ts + 2,
        long_base_qty=D("0"), short_base_qty=D("0"),
        price_pnl_usd=D("0.6000"), funding_pnl_usd=D("0.0000"), fee_usd=D("0.1000"), realized_pnl_usd=D("0.5000"),
        close_reason="basis_harvest",
    )

    # Scenario C: Position PRE-1 closed BEFORE settle_ts -> must receive 0 funding
    led.create_position(
        position_id="PRE-1",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long=spec_l.instrument_id,
        iid_short=spec_s.instrument_id,
        opened_ts=t0,
        entry_l=100.0,
        entry_s=100.4,
        entry_basis_bps=40.0,
        target_base_qty=D("1.0"),
    )
    led.update_position_status(
        "PRE-1", status="CLOSED", ts_s=settle_ts - 60,
        long_base_qty=D("0"), short_base_qty=D("0"),
        price_pnl_usd=D("0.1000"), funding_pnl_usd=D("0.0000"), fee_usd=D("0.1000"), realized_pnl_usd=D("0.0000"),
        close_reason="basis_harvest",
    )
    initial_day_pnl = led.daily_stats(settle_ts + 2)[0]
    assert initial_day_pnl == D("0.5000")

    # Verify _on_slow_timer includes recently CLOSED position symbol in priority_symbols
    captured_prio: list[frozenset[str]] = []
    strat._trigger_slow_poll = lambda *, now_s, priority_symbols: captured_prio.append(priority_symbols) or True  # type: ignore[assignment]
    clock[0] = float(settle_ts + 120)
    strat._on_slow_timer(None)
    assert captured_prio and "SOL" in captured_prio[-1]

    # Run slow snapshot reconciliation (and verify strict idempotence on 2nd run)
    strat._apply_slow_snapshot(snap_legs, poll_ts_s=settle_ts + 120)
    strat._apply_slow_snapshot(snap_legs, poll_ts_s=settle_ts + 120)

    # Expected: HL -(-10bps) * 1.0 * 100 = +0.1000; OKX +(+20bps) * 1.0 * 100 = +0.2000 -> +0.3000 on BOTH PART-1 and FAST-1
    assert led.get_position_funding_pnl("PART-1") == D("0.3000")
    part_qtys = [
        r["base_qty"]
        for r in led.conn.execute("SELECT base_qty FROM funding_settlements WHERE position_id='PART-1'").fetchall()
    ]
    assert part_qtys == ["1.0", "1.0"]

    fast_row = dict(
        led.conn.execute("SELECT funding_pnl_usd, realized_pnl_usd FROM positions WHERE position_id='FAST-1'").fetchone()
    )
    assert D(fast_row["funding_pnl_usd"]) == D("0.3000")
    assert D(fast_row["realized_pnl_usd"]) == D("0.8000")
    assert led.daily_stats(settle_ts + 2)[0] == D("0.8000")
    assert led.get_position_funding_pnl("PRE-1") == D("0.0000")
    led.close()

    # Replay: deferred exit across CEX settle_ts (OKX +8h) fast-closed right after settle_ts (with and without trailing slow snapshot)
    hl_iid, okx_iid = spec_l.instrument_id, spec_s.instrument_id
    for include_trailing_slow in (True, False):
        tape_dir = tmp_path / f"tape_fast_settle_{include_trailing_slow}"
        tape_dir.mkdir()
        slow_rows = [
            {
                "ts": t0,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=2.0, b=100.38, a=100.42),
                ],
            },
            {
                "ts": t0 + 7 * HOUR + 2700,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 8 * HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=2.0, b=99.99, a=100.01),
                ],
            },
        ]
        if include_trailing_slow:
            slow_rows.append(
                {
                    "ts": t0 + 8 * HOUR + 300,
                    "legs": [
                        _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 9 * HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                        _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 16 * HOUR, r8=2.0, cr=2.0, b=99.99, a=100.01),
                    ],
                }
            )
        _write_gz(tape_dir / "slow_snapshots_20270121.jsonl.gz", slow_rows)
        _write_gz(
            tape_dir / "fast_bbo_20270121.jsonl.gz",
            [
                {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
                {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
                # Converged inside CEX defer window BEFORE slow snapshot -> pinned to t0 + 8*HOUR
                {"ts": t0 + 7 * HOUR + 2700 - 0.5, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
                {"ts": t0 + 7 * HOUR + 2700 - 0.4, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
                # Pin expires at t0 + 8*HOUR and closes completely by +8h+2s
                {"ts": t0 + 8 * HOUR + 0.2, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
                {"ts": t0 + 8 * HOUR + 0.4, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
                {"ts": t0 + 8 * HOUR + 1.0, "iid": hl_iid, "b": 100.28, "a": 100.30, "m": 100.29},
                {"ts": t0 + 8 * HOUR + 2.0, "iid": hl_iid, "b": 100.31, "a": 100.33, "m": 100.32},
                {"ts": t0 + 8 * HOUR + 3.0, "iid": hl_iid, "b": 100.34, "a": 100.36, "m": 100.35},
            ],
        )
        rep = replay_tape(
            tape_dir=tape_dir,
            plan=plan,
            policy_override=replace(plan.policy, basis_harvest_min_net_bps=D("25"), basis_harvest_horizon_h=D("0")),
            execution_mode="hybrid",
        )
        assert rep["diagnostics"]["basis_harvest_defers"] >= 1
        assert rep["summary"]["basis_harvest_trades"] == 1
        assert D(rep["summary"]["funding_pnl_usd"]) > D("0")
        t_row = rep["trades"][0]
        assert t_row["closed_ts"] <= t0 + 8 * HOUR + 10
        assert D(t_row["funding_pnl_usd"]) == D(rep["summary"]["funding_pnl_usd"])
        assert D(t_row["net_pnl_usd"]) == D(t_row["price_pnl_usd"]) + D(t_row["funding_pnl_usd"]) - D(t_row["fee_usd"])

    # Replay: partial close right after settle_ts still credits full pre-close qty at settle_ts
    tape_part = tmp_path / "tape_part_settle"
    tape_part.mkdir()
    _write_gz(
        tape_part / "slow_snapshots_20270122.jsonl.gz",
        [
            {
                "ts": t0,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=-1.0, cr=-1.0, b=99.98, a=100.02),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=2.0, b=100.38, a=100.42),
                ],
            },
            {
                "ts": t0 + 8 * HOUR + 300,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 9 * HOUR, r8=-1.0, cr=-1.0, b=99.98, a=100.02),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 16 * HOUR, r8=2.0, cr=2.0, b=100.38, a=100.42),
                ],
            },
        ],
    )
    _write_gz(
        tape_part / "fast_bbo_20270122.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            # Close slice 1 right after settle_ts (leaving half qty open before slow snapshot at +8h+300s)
            {"ts": t0 + 8 * HOUR + 1.0, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
            {"ts": t0 + 8 * HOUR + 1.1, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
            {"ts": t0 + 8 * HOUR + 2.0, "iid": hl_iid, "b": 100.28, "a": 100.30, "m": 100.29},
            # Bounce wide so second half stays open at +8h+300s
            {"ts": t0 + 8 * HOUR + 3.0, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 8 * HOUR + 3.1, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
        ],
    )
    rep_part = replay_tape(
        tape_dir=tape_part,
        plan=plan,
        policy_override=replace(plan.policy, basis_harvest_min_net_bps=D("25"), basis_harvest_horizon_h=D("0")),
        execution_mode="hybrid",
    )
    assert rep_part["summary"]["open_positions_count"] == 1
    # Open pos was 1.0 SOL across HL +1h and OKX +8h: HL -(-1)*100/10k*1 = +0.01, OKX +2*8*100/10k*1 = +0.16 -> ~0.17 (NOT 0.5* = 0.085)
    assert D(rep_part["open_positions"][0]["funding_pnl_usd"]) >= D("0.15")


def test_replay_bounce_cadence_parity(tmp_path: Path) -> None:
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")

    def _run_case(bounce_ticks: list[dict], name: str) -> dict:
        td = tmp_path / name
        td.mkdir()
        _write_gz(
            td / "slow_snapshots_20270123.jsonl.gz",
            [
                {
                    "ts": t0,
                    "legs": [
                        _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                        _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=2.0, b=100.38, a=100.42),
                    ],
                },
                {
                    "ts": t0 + 2 * HOUR,
                    "legs": [
                        _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 3 * HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                        _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=1.0, cr=1.0, b=99.99, a=100.01),
                    ],
                },
            ],
        )
        _write_gz(
            td / "fast_bbo_20270123.jsonl.gz",
            [
                {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
                {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
                # Converged right before +2h -> slow snapshot at +2h submits CLOSING(basis_harvest) maker at ts=t0+2h
                {"ts": t0 + 2 * HOUR - 0.5, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
                {"ts": t0 + 2 * HOUR - 0.4, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
                *bounce_ticks,
            ],
        )
        return replay_tape(
            tape_dir=td,
            plan=plan,
            policy_override=replace(plan.policy, basis_harvest_min_net_bps=D("25"), basis_harvest_horizon_h=D("6")),
            execution_mode="hybrid",
        )

    # Sub-second flicker within (t0+2h, t0+2h+1) must NOT abort resting maker before next 1s risk poll
    rep_flicker = _run_case(
        [
            {"ts": t0 + 2 * HOUR + 0.2, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 2 * HOUR + 0.3, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t0 + 2 * HOUR + 0.5, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
            {"ts": t0 + 2 * HOUR + 0.6, "iid": hl_iid, "b": 100.28, "a": 100.30, "m": 100.29},
            {"ts": t0 + 2 * HOUR + 0.7, "iid": hl_iid, "b": 100.31, "a": 100.33, "m": 100.32},
            {"ts": t0 + 2 * HOUR + 0.8, "iid": hl_iid, "b": 100.34, "a": 100.36, "m": 100.35},
        ],
        "tape_cadence_flicker",
    )
    assert rep_flicker["diagnostics"]["basis_harvest_bounces"] == 0
    assert rep_flicker["summary"]["basis_harvest_trades"] == 1

    # Persistent bounce past 1s fast_risk_poll boundary DOES abort resting maker
    rep_persist = _run_case(
        [
            {"ts": t0 + 2 * HOUR + 1.2, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 2 * HOUR + 1.3, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t0 + 2 * HOUR + 2.0, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
        ],
        "tape_cadence_persist",
    )
    assert rep_persist["diagnostics"]["basis_harvest_bounces"] == 1
    assert rep_persist["summary"]["total_trades"] == 0


def test_replay_slow_snapshot_carry_exit_priority_over_basis_harvest(tmp_path: Path) -> None:
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")

    for case_name, slow_extra, expected_reason in (
        (
            "decay_priority",
            [
                {
                    "ts": t0 + 7 * HOUR,
                    "legs": [
                        _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 8 * HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                        _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 16 * HOUR, r8=0.1, cr=0.1, b=99.99, a=100.01),
                    ],
                },
            ],
            "carry_decay",
        ),
        (
            "inversion_priority",
            [
                {
                    "ts": t0 + 1800,
                    "legs": [
                        _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 2 * HOUR, r8=2.0, cr=2.5, b=99.98, a=100.02),
                        _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=-2.5, b=100.38, a=100.42),
                    ],
                },
                {
                    "ts": t0 + 1860,
                    "legs": [
                        _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 2 * HOUR, r8=2.0, cr=2.5, b=99.98, a=100.02),
                        _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=-2.5, b=100.38, a=100.42),
                    ],
                },
                {
                    "ts": t0 + 1920,
                    "legs": [
                        _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 2 * HOUR, r8=2.0, cr=2.5, b=100.24, a=100.26),
                        _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=-2.5, b=99.99, a=100.01),
                    ],
                },
            ],
            "carry_inversion_2m",
        ),
    ):
        td = tmp_path / f"tape_{case_name}"
        td.mkdir()
        trigger_ts = int(slow_extra[-1]["ts"])
        # Place converged BBO at (trigger_ts - 1) + 0.2s AFTER a wide tick at (trigger_ts - 1) + 0.0s,
        # so fast_risk already polled at trigger_ts - 1 and the slow snapshot at trigger_ts is the first
        # check at ts_s = trigger_ts where BOTH basis_harvest AND carry_decay/inversion simultaneously qualify.
        _write_gz(
            td / "slow_snapshots_20270124.jsonl.gz",
            [
                {
                    "ts": t0,
                    "legs": [
                        _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                        _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=2.0, b=100.38, a=100.42),
                    ],
                },
                *slow_extra,
            ],
        )
        _write_gz(
            td / "fast_bbo_20270124.jsonl.gz",
            [
                {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
                {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
                {"ts": trigger_ts - 1.0, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
                {"ts": trigger_ts - 0.8, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
                {"ts": trigger_ts - 0.7, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
                {"ts": trigger_ts + 1.0, "iid": hl_iid, "b": 100.28, "a": 100.30, "m": 100.29},
                {"ts": trigger_ts + 2.0, "iid": hl_iid, "b": 100.31, "a": 100.33, "m": 100.32},
                {"ts": trigger_ts + 3.0, "iid": hl_iid, "b": 100.34, "a": 100.36, "m": 100.35},
            ],
        )
        rep = replay_tape(
            tape_dir=td,
            plan=plan,
            policy_override=replace(plan.policy, basis_harvest_min_net_bps=D("25"), basis_harvest_horizon_h=D("0")),
            risk_override=replace(plan.risk, carry_inversion_persist_mins=2),
            execution_mode="hybrid",
        )
        assert rep["summary"]["total_trades"] == 1
        assert rep["trades"][0]["close_reason"] == expected_reason
        assert rep["diagnostics"]["basis_harvest_triggers"] == 0


def test_split_closing_order_partial_fills_across_settlement_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = 1_800_000_000
    settle_ts = t0 + HOUR
    plan_base = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(plan_base, state_path=tmp_path / "split_fills.sqlite3")
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    clock = [float(t0)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}

    led.create_position(
        position_id="SPLIT-CL",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long=spec_l.instrument_id,
        iid_short=spec_s.instrument_id,
        opened_ts=t0,
        entry_l=100.0,
        entry_s=100.4,
        entry_basis_bps=40.0,
        target_base_qty=D("1.0"),
    )
    for coid, iid, venue, side, role, px in (
        ("s-op-l", spec_l.instrument_id, "HL", "BUY", "MAKER_OPEN", D("100.0")),
        ("s-op-s", spec_s.instrument_id, "OKX", "SELL", "HEDGE_OPEN", D("100.4")),
    ):
        led.register_order_intent(
            client_order_id=coid, position_id="SPLIT-CL", venue=venue, instrument_id=iid,
            side=side, role=role, order_type="LIMIT", qty_contracts=D("1.0"), base_qty=D("1.0"), price=px, ts_s=t0 + 1,
        )
        led.update_order_state(coid, status="FILLED", filled_base_qty=D("1.0"), fill_price=px, ts_s=t0 + 2)
    led.update_position_status("SPLIT-CL", status="OPEN", ts_s=t0 + 2, long_base_qty=D("1.0"), short_base_qty=D("1.0"))

    # ONE closing order per leg fills 0.4 BEFORE settle_ts and remaining 0.6 AFTER settle_ts
    for coid, iid, venue, side, role, px in (
        ("s-cl-l", spec_l.instrument_id, "HL", "SELL", "MAKER_CLOSE", D("100.2")),
        ("s-cl-s", spec_s.instrument_id, "OKX", "BUY", "HEDGE_CLOSE", D("100.0")),
    ):
        led.register_order_intent(
            client_order_id=coid, position_id="SPLIT-CL", venue=venue, instrument_id=iid,
            side=side, role=role, order_type="LIMIT", qty_contracts=D("1.0"), base_qty=D("1.0"), price=px, ts_s=settle_ts - 15,
        )
        led.update_order_state(coid, status="PARTIAL", filled_base_qty=D("0.4"), fill_price=px, ts_s=settle_ts - 10)
        # Idempotent repeat poll with unchanged filled qty must not duplicate order_fills delta
        led.update_order_state(coid, status="PARTIAL", filled_base_qty=D("0.4"), fill_price=px, ts_s=settle_ts - 5)
        led.update_order_state(coid, status="FILLED", filled_base_qty=D("1.0"), fill_price=px, ts_s=settle_ts + 5)

    led.update_position_status(
        "SPLIT-CL",
        status="CLOSED",
        ts_s=settle_ts + 5,
        long_base_qty=D("0"),
        short_base_qty=D("0"),
        price_pnl_usd=D("0.6000"),
        funding_pnl_usd=D("0.0000"),
        fee_usd=D("0.1000"),
        realized_pnl_usd=D("0.5000"),
        close_reason="basis_harvest",
    )

    assert led.leg_base_qty_at_ts("SPLIT-CL", side="LONG", at_ts=settle_ts) == D("0.6")
    assert led.leg_base_qty_at_ts("SPLIT-CL", side="SHORT", at_ts=settle_ts) == D("0.6")

    # Opening order split across settle_ts: 0.4 filled before, 0.6 filled after -> only 0.4 held at settle_ts
    led.create_position(
        position_id="SPLIT-OP",
        symbol="ETH",
        long_venue="HL",
        short_venue="OKX",
        iid_long="ETH-USD-PERP.HYPERLIQUID",
        iid_short="ETH-USDT-SWAP.OKX",
        opened_ts=t0,
        entry_l=2000.0,
        entry_s=2004.0,
        entry_basis_bps=20.0,
        target_base_qty=D("1.0"),
    )
    led.register_order_intent(
        client_order_id="so-op-l", position_id="SPLIT-OP", venue="HL", instrument_id="ETH-USD-PERP.HYPERLIQUID",
        side="BUY", role="MAKER_OPEN", order_type="LIMIT", qty_contracts=D("1.0"), base_qty=D("1.0"), price=D("2000.0"), ts_s=settle_ts - 25,
    )
    led.update_order_state("so-op-l", status="PARTIAL", filled_base_qty=D("0.4"), fill_price=D("2000.0"), ts_s=settle_ts - 20)
    led.update_order_state("so-op-l", status="FILLED", filled_base_qty=D("1.0"), fill_price=D("2000.0"), ts_s=settle_ts + 10)
    led.update_position_status("SPLIT-OP", status="OPEN", ts_s=settle_ts + 10, long_base_qty=D("1.0"), short_base_qty=D("1.0"))
    assert led.leg_base_qty_at_ts("SPLIT-OP", side="LONG", at_ts=settle_ts) == D("0.4")

    # Run slow-poll settlement booking: HL 0.0 bps, OKX +10.0 bps at mark_price=100.0 -> 0.6 * 100 * 10/10000 = 0.0600 USD
    strat = _create_carry_strategy(plan, led, mode="paper")
    strat._specs_from_cache = lambda: specs
    strat.feed = SimpleNamespace(
        recent_settlements=lambda venue, _sym: ((settle_ts, 0.0),) if venue == "HL" else ((settle_ts, 10.0),),
    )
    snap_legs = {
        "SOL": {
            "HL": replace(_make_leg("HL", "SOL", interval_h=1, next_settle_ts=settle_ts + HOUR, r8=0.0, cur_rate=0.0, bid=99.99, ask=100.01), fetched_ts=settle_ts + 60),
            "OKX": replace(_make_leg("OKX", "SOL", interval_h=8, next_settle_ts=settle_ts + 8 * HOUR, r8=1.25, cur_rate=1.25, bid=99.99, ask=100.01), fetched_ts=settle_ts + 60),
        }
    }
    clock[0] = float(settle_ts + 60)
    strat._apply_slow_snapshot(snap_legs, poll_ts_s=settle_ts + 60)
    strat._apply_slow_snapshot(snap_legs, poll_ts_s=settle_ts + 60)

    pos_row = dict(
        led.conn.execute("SELECT funding_pnl_usd, realized_pnl_usd FROM positions WHERE position_id='SPLIT-CL'").fetchone()
    )
    assert pos_row["funding_pnl_usd"] == "0.0600"
    assert D(pos_row["realized_pnl_usd"]) == D("0.5600")
    assert led.daily_stats(settle_ts + 5)[0] == D("0.5600")
    okx_settle = led.conn.execute(
        "SELECT base_qty, funding_usd FROM funding_settlements WHERE position_id='SPLIT-CL' AND venue='OKX'"
    ).fetchone()
    assert okx_settle["base_qty"] == "0.6"
    assert okx_settle["funding_usd"] == "0.0600"
    led.close()


def test_replay_elapsed_fast_risk_bounce_cancels_maker_before_later_crossing_tick(tmp_path: Path) -> None:
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")

    td = tmp_path / "tape_elapsed_bounce"
    td.mkdir()
    _write_gz(
        td / "slow_snapshots_20270125.jsonl.gz",
        [
            {
                "ts": t0,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=2.0, b=100.38, a=100.42),
                ],
            },
            {
                # Slow snapshot at T = t0 + 2*HOUR opens CLOSING(basis_harvest) resting SELL maker on HL at 100.26
                "ts": t0 + 2 * HOUR,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 3 * HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=1.0, cr=1.0, b=99.99, a=100.01),
                ],
            },
        ],
    )
    _write_gz(
        td / "fast_bbo_20270125.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            # Converge just before T = t0 + 2*HOUR so slow snapshot opens CLOSING(basis_harvest) at T
            {"ts": t0 + 2 * HOUR - 0.5, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
            {"ts": t0 + 2 * HOUR - 0.4, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
            # Edge lost at T + 0.2s / T + 0.25s; NO tick at T + 1.0s
            {"ts": t0 + 2 * HOUR + 0.2, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 2 * HOUR + 0.25, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            # At T + 1.3s (after 1s fast-risk boundary elapsed), a crossing HL tick arrives.
            # Elapsed T + 1.0s fast-risk check must abort & cancel the resting maker BEFORE T + 1.3s can fill it!
            {"ts": t0 + 2 * HOUR + 1.3, "iid": hl_iid, "b": 100.28, "a": 100.30, "m": 100.29},
        ],
    )
    rep = replay_tape(
        tape_dir=td,
        plan=plan,
        policy_override=replace(plan.policy, basis_harvest_min_net_bps=D("25"), basis_harvest_horizon_h=D("6")),
        execution_mode="hybrid",
    )
    assert rep["diagnostics"]["basis_harvest_bounces"] == 1
    assert rep["summary"]["total_trades"] == 0
    assert rep["summary"]["basis_harvest_trades"] == 0
    assert rep["summary"]["open_positions_count"] == 1
    assert rep["open_positions"][0]["status"] == "OPEN"
    assert D(rep["open_positions"][0]["long_base_qty"]) == D("0.9980")
    assert D(rep["open_positions"][0]["short_base_qty"]) == D("0.9980")
    assert rep["summary"]["maker_orders_submitted"] == 1
    assert rep["summary"]["maker_orders_filled"] == 0  # closing maker was canceled at T+1.0s before T+1.3s


def test_replay_unchanged_1s_tick_equivalence_on_subsecond_transient_bounce(tmp_path: Path) -> None:
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")

    def _run_with_optional_1s_tick(include_1s_tick: bool) -> dict:
        td = tmp_path / f"tape_1s_eq_{include_1s_tick}"
        td.mkdir()
        _write_gz(
            td / "slow_snapshots_20270126.jsonl.gz",
            [
                {
                    "ts": t0,
                    "legs": [
                        _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                        _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=2.0, b=100.38, a=100.42),
                    ],
                },
                {
                    # Opens CLOSING(basis_harvest) maker at T = t0 + 2*HOUR (SELL HL @ 100.26)
                    "ts": t0 + 2 * HOUR,
                    "legs": [
                        _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 3 * HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                        _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=1.0, cr=1.0, b=99.99, a=100.01),
                    ],
                },
            ],
        )
        fast_rows = [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            {"ts": t0 + 2 * HOUR - 0.5, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
            {"ts": t0 + 2 * HOUR - 0.4, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
        ]
        if include_1s_tick:
            # Benign unchanged quote right on T + 1.0s
            fast_rows.append({"ts": t0 + 2 * HOUR + 1.0, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25})
        fast_rows.extend(
            [
                # Transient edge loss at T + 1.3s, recovery + cross by T + 1.8s (all inside [T+1, T+2))
                {"ts": t0 + 2 * HOUR + 1.3, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
                {"ts": t0 + 2 * HOUR + 1.35, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
                {"ts": t0 + 2 * HOUR + 1.5, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
                {"ts": t0 + 2 * HOUR + 1.6, "iid": hl_iid, "b": 100.28, "a": 100.30, "m": 100.29},
                {"ts": t0 + 2 * HOUR + 1.7, "iid": hl_iid, "b": 100.31, "a": 100.33, "m": 100.32},
                {"ts": t0 + 2 * HOUR + 1.8, "iid": hl_iid, "b": 100.34, "a": 100.36, "m": 100.35},
            ]
        )
        _write_gz(td / "fast_bbo_20270126.jsonl.gz", fast_rows)
        return replay_tape(
            tape_dir=td,
            plan=plan,
            policy_override=replace(plan.policy, basis_harvest_min_net_bps=D("25"), basis_harvest_horizon_h=D("6")),
            execution_mode="hybrid",
        )

    rep_with = _run_with_optional_1s_tick(True)
    rep_without = _run_with_optional_1s_tick(False)
    for rep in (rep_with, rep_without):
        assert rep["diagnostics"]["basis_harvest_bounces"] == 0
        assert rep["summary"]["total_trades"] == 1
        assert rep["summary"]["basis_harvest_trades"] == 1
    assert rep_with["summary"]["net_pnl_usd"] == rep_without["summary"]["net_pnl_usd"]


def test_scan_basis_harvest_parallel_workers_parity(tmp_path: Path) -> None:
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    td = tmp_path / "tape_parallel"
    td.mkdir()
    _write_gz(
        td / "slow_snapshots_20270127.jsonl.gz",
        [
            {
                "ts": t0,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=2.0, b=100.38, a=100.42),
                ],
            },
            {
                "ts": t0 + 2 * HOUR,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 3 * HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=1.0, cr=1.0, b=99.99, a=100.01),
                ],
            },
            {
                "ts": t0 + 7 * HOUR,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 8 * HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=0.1, cr=0.1, b=100.38, a=100.42),
                ],
            },
        ],
    )
    _write_gz(
        td / "fast_bbo_20270127.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            {"ts": t0 + 2 * HOUR + 0.4, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
            {"ts": t0 + 2 * HOUR + 0.5, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
            {"ts": t0 + 2 * HOUR + 1.0, "iid": hl_iid, "b": 100.28, "a": 100.30, "m": 100.29},
            {"ts": t0 + 2 * HOUR + 2.0, "iid": hl_iid, "b": 100.31, "a": 100.33, "m": 100.32},
            {"ts": t0 + 2 * HOUR + 3.0, "iid": hl_iid, "b": 100.34, "a": 100.36, "m": 100.35},
            {"ts": t0 + 7 * HOUR + 0.4, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 7 * HOUR + 0.5, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t0 + 7 * HOUR + 1.0, "iid": hl_iid, "b": 100.42, "a": 100.44, "m": 100.43},
            {"ts": t0 + 7 * HOUR + 2.0, "iid": hl_iid, "b": 100.45, "a": 100.47, "m": 100.46},
            {"ts": t0 + 7 * HOUR + 3.0, "iid": hl_iid, "b": 100.48, "a": 100.50, "m": 100.49},
        ],
    )

    scan_seq = scan_basis_harvest_params(
        tape_dir=td,
        plan=plan,
        min_net_bps_values=(D("20"), D("40")),
        horizon_h_values=(D("0"), D("6")),
        workers=1,
    )
    scan_par = scan_basis_harvest_params(
        tape_dir=td,
        plan=plan,
        min_net_bps_values=(D("20"), D("40")),
        horizon_h_values=(D("0"), D("6")),
        workers=2,
    )
    assert scan_par == scan_seq
    assert scan_par["candidates"][0]["basis_harvest_trades"] >= 1
    assert scan_par["candidates"][0]["basis_harvest_triggers"] >= 1
    for row in [scan_par["baseline"], *scan_par["candidates"]]:
        assert "basis_harvest_triggers" in row
        assert "basis_harvest_bounces" in row
        assert "basis_harvest_defers" in row

    json_seq = tmp_path / "scan_seq.json"
    json_par = tmp_path / "scan_par.json"
    assert (
        replay_main(
            [
                "--tape-dir",
                str(td),
                "--config",
                str(REPO_ROOT / "config" / "carry-paper.toml"),
                "--scan-basis-harvest",
                "--scan-min-net-bps",
                "20,40",
                "--scan-horizon-h",
                "0,6",
                "--workers",
                "1",
                "--json-out",
                str(json_seq),
            ]
        )
        == 0
    )
    assert (
        replay_main(
            [
                "--tape-dir",
                str(td),
                "--config",
                str(REPO_ROOT / "config" / "carry-paper.toml"),
                "--scan-basis-harvest",
                "--scan-min-net-bps",
                "20,40",
                "--scan-horizon-h",
                "0,6",
                "--workers",
                "2",
                "--json-out",
                str(json_par),
            ]
        )
        == 0
    )
    assert json.loads(json_par.read_text(encoding="utf-8")) == json.loads(json_seq.read_text(encoding="utf-8"))

    assert (
        replay_main(
            [
                "--tape-dir",
                str(td),
                "--config",
                str(REPO_ROOT / "config" / "carry-paper.toml"),
                "--scan-basis-harvest",
                "--workers",
                "0",
            ]
        )
        == 2
    )
    with pytest.raises((CarryConfigError, ValueError), match="workers"):
        scan_basis_harvest_params(tape_dir=td, plan=plan, workers=0)


def test_issue204_config_validation_and_fingerprint_invariance(tmp_path: Path) -> None:
    default_pol = CarryPolicy()
    assert default_pol.basis_harvest_confirm_secs == 0
    assert default_pol.basis_harvest_bounce_cooldown_secs == 0
    assert default_pol.basis_harvest_reentry_cooldown_mins == 0
    assert default_pol.entry_min_edge_cost_ratio == D("0")

    for cfg_7v_name in ("carry-paper-7v.toml", "carry-live.toml"):
        p_7v = load_carry_plan(REPO_ROOT / "config" / cfg_7v_name)
        assert p_7v.policy.basis_harvest_confirm_secs == 10
        assert p_7v.policy.basis_harvest_bounce_cooldown_secs == 60
        assert p_7v.policy.basis_harvest_reentry_cooldown_mins == 30
        assert p_7v.policy.entry_min_edge_cost_ratio == D("0.9")

    for name in (
        "carry-paper.toml",
        "carry-paper-bitget.toml",
        "carry-paper-gate.toml",
    ):
        base_plan = load_carry_plan(REPO_ROOT / "config" / name)
        base_text = (REPO_ROOT / "config" / name).read_text(encoding="utf-8")
        cfg_z = tmp_path / f"{name}_204_zero.toml"
        cfg_z.write_text(
            base_text.replace(
                'min_24h_vol_usd = "500000"',
                'min_24h_vol_usd = "500000"\n'
                'basis_harvest_confirm_secs = 0\n'
                'basis_harvest_bounce_cooldown_secs = 0\n'
                'basis_harvest_reentry_cooldown_mins = 0\n'
                'entry_min_edge_cost_ratio = "0.0"',
            ),
            encoding="utf-8",
        )
        p_z = load_carry_plan(cfg_z)
        assert replace(p_z, state_path=base_plan.state_path).fingerprint() == base_plan.fingerprint()
        assert replace(p_z, state_path=base_plan.state_path).legacy_fingerprint() == base_plan.legacy_fingerprint()

    base_text = (REPO_ROOT / "config" / "carry-paper.toml").read_text(encoding="utf-8")
    paper_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    cfg_on = tmp_path / "bh_204_on.toml"
    cfg_on.write_text(
        base_text.replace(
            'min_24h_vol_usd = "500000"',
            'min_24h_vol_usd = "500000"\n'
            'basis_harvest_min_net_bps = "25"\n'
            'basis_harvest_horizon_h = "4"\n'
            'basis_harvest_confirm_secs = 10\n'
            'basis_harvest_bounce_cooldown_secs = 60\n'
            'basis_harvest_reentry_cooldown_mins = 30\n'
            'entry_min_edge_cost_ratio = "1.2"',
        ),
        encoding="utf-8",
    )
    p_on = load_carry_plan(cfg_on)
    assert p_on.policy.basis_harvest_confirm_secs == 10
    assert p_on.policy.basis_harvest_bounce_cooldown_secs == 60
    assert p_on.policy.basis_harvest_reentry_cooldown_mins == 30
    assert p_on.policy.entry_min_edge_cost_ratio == D("1.2")
    assert replace(p_on, state_path=paper_plan.state_path).fingerprint() != paper_plan.fingerprint()

    # Nonzero debounce/cooldown must fail if basis_harvest_min_net_bps == 0
    for bad_line in (
        "basis_harvest_confirm_secs = 5",
        "basis_harvest_bounce_cooldown_secs = 30",
        "basis_harvest_reentry_cooldown_mins = 15",
    ):
        bad_cfg = tmp_path / f"bad_{bad_line.split('=')[0].strip()}.toml"
        bad_cfg.write_text(
            base_text.replace('min_24h_vol_usd = "500000"', f'min_24h_vol_usd = "500000"\n{bad_line}'),
            encoding="utf-8",
        )
        with pytest.raises(CarryConfigError, match="basis_harvest_min_net_bps"):
            load_carry_plan(bad_cfg)

    for bad_line in (
        'basis_harvest_min_net_bps = "25"\nbasis_harvest_confirm_secs = 301',
        'basis_harvest_min_net_bps = "25"\nbasis_harvest_bounce_cooldown_secs = -1',
        'basis_harvest_min_net_bps = "25"\nbasis_harvest_reentry_cooldown_mins = 1441',
        'entry_min_edge_cost_ratio = "-0.5"',
    ):
        bad_cfg = tmp_path / f"bad_range_{abs(hash(bad_line))}.toml"
        bad_cfg.write_text(
            base_text.replace('min_24h_vol_usd = "500000"', f'min_24h_vol_usd = "500000"\n{bad_line}'),
            encoding="utf-8",
        )
        with pytest.raises((CarryConfigError, LimitValidationError)):
            load_carry_plan(bad_cfg)


def test_basis_harvest_debounce_tracker_lifecycle() -> None:
    tr_off = BasisHarvestDebounceTracker(confirm_secs=0, bounce_cooldown_secs=0)
    assert tr_off.observe(position_id="P0", eligible=True, now_s=100) == (True, "basis_harvest")

    tr = BasisHarvestDebounceTracker(confirm_secs=5, bounce_cooldown_secs=30, max_gap_secs=15)
    assert tr.observe(position_id="P1", eligible=True, now_s=100) == (False, "basis_harvest_confirming")
    assert tr.observe(position_id="P1", eligible=True, now_s=104) == (False, "basis_harvest_confirming")
    # Flicker resets confirm window
    assert tr.observe(position_id="P1", eligible=False, now_s=105) == (False, "not_eligible")
    assert tr.observe(position_id="P1", eligible=True, now_s=106) == (False, "basis_harvest_confirming")
    assert tr.observe(position_id="P1", eligible=True, now_s=110) == (False, "basis_harvest_confirming")
    assert tr.observe(position_id="P1", eligible=True, now_s=111) == (True, "basis_harvest")

    # Gap > max_gap_secs resets streak start
    assert tr.observe(position_id="P2", eligible=True, now_s=200) == (False, "basis_harvest_confirming")
    assert tr.observe(position_id="P2", eligible=True, now_s=220) == (False, "basis_harvest_confirming")
    assert tr.observe(position_id="P2", eligible=True, now_s=225) == (True, "basis_harvest")

    # Bounce arms cooldown; post-cooldown still requires fresh confirm_secs
    tr.record_bounce("P1", 300)
    assert tr.observe(position_id="P1", eligible=True, now_s=310) == (False, "basis_harvest_bounce_cooldown")
    assert tr.observe(position_id="P1", eligible=True, now_s=329) == (False, "basis_harvest_bounce_cooldown")
    assert tr.observe(position_id="P1", eligible=True, now_s=330) == (False, "basis_harvest_confirming")
    assert tr.observe(position_id="P1", eligible=True, now_s=334) == (False, "basis_harvest_confirming")
    assert tr.observe(position_id="P1", eligible=True, now_s=335) == (True, "basis_harvest")


def test_runtime_and_executor_debounce_cooldown_and_guard_preservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = 1_800_100_000
    clock = [float(t0)]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    plan_base = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(
        plan_base,
        state_path=tmp_path / "rt_debounce.sqlite3",
        policy=replace(
            plan_base.policy,
            basis_harvest_min_net_bps=D("20"),
            basis_harvest_horizon_h=D("6"),
            basis_harvest_confirm_secs=5,
            basis_harvest_bounce_cooldown_secs=20,
            basis_harvest_reentry_cooldown_mins=30,
        ),
    )
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}

    strat = _create_carry_strategy(plan, led, mode="paper")
    strat._specs_from_cache = lambda: specs
    strat.paper_gateway.register_spec(spec_l, D("100.0"))
    strat.paper_gateway.register_spec(spec_s, D("100.4"))

    led.create_position(
        position_id="DB-1",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long=spec_l.instrument_id,
        iid_short=spec_s.instrument_id,
        opened_ts=t0 - 300,
        entry_l=100.0,
        entry_s=100.4,
        entry_basis_bps=40.0,
        target_base_qty=D("1.0"),
    )
    led.update_position_status("DB-1", status="OPEN", ts_s=t0 - 290, long_base_qty=D("1.0"), short_base_qty=D("1.0"))
    strat.snapshot = {
        "SOL": {
            "HL": replace(_make_leg("HL", "SOL", interval_h=1, next_settle_ts=t0 + 3600, r8=0.0, cur_rate=0.0), fetched_ts=t0),
            "OKX": replace(_make_leg("OKX", "SOL", interval_h=8, next_settle_ts=t0 + 8 * HOUR, r8=1.0, cur_rate=1.0), fetched_ts=t0),
        }
    }

    # Converged quotes at t0 -> confirming, must NOT submit maker until t0 + 5
    strat._ingest_quote(spec_l.instrument_id, 100.09, 100.11, int(clock[0] * 1e9))
    strat._ingest_quote(spec_s.instrument_id, 99.89, 99.91, int(clock[0] * 1e9))
    strat._on_fast_risk_timer(None)
    assert led.active_positions()["DB-1"]["status"] == "OPEN"
    assert not strat.controller.has_active_maker_for_position("DB-1")

    clock[0] = float(t0 + 5)
    strat._ingest_quote(spec_l.instrument_id, 100.09, 100.11, int(clock[0] * 1e9))
    strat._ingest_quote(spec_s.instrument_id, 99.89, 99.91, int(clock[0] * 1e9))
    strat._on_fast_risk_timer(None)
    assert led.active_positions()["DB-1"]["status"] == "CLOSING"
    assert led.active_positions()["DB-1"]["close_reason"] == "basis_harvest"

    # Bounce at t0 + 7 MUST abort immediately (never delayed by confirm/cooldown) and arm 20s bounce cooldown
    clock[0] = float(t0 + 7)
    strat._ingest_quote(spec_l.instrument_id, 99.99, 100.01, int(clock[0] * 1e9))
    strat._ingest_quote(spec_s.instrument_id, 100.34, 100.36, int(clock[0] * 1e9))
    strat._on_fast_risk_timer(None)
    assert led.active_positions()["DB-1"]["status"] == "OPEN"
    assert not strat.controller.has_active_maker_for_position("DB-1")

    # Converged again during cooldown (t0 + 15) -> blocked by bounce cooldown
    clock[0] = float(t0 + 15)
    strat._ingest_quote(spec_l.instrument_id, 100.09, 100.11, int(clock[0] * 1e9))
    strat._ingest_quote(spec_s.instrument_id, 99.89, 99.91, int(clock[0] * 1e9))
    strat._on_fast_risk_timer(None)
    assert led.active_positions()["DB-1"]["status"] == "OPEN"

    # Missing-BBO abort does NOT arm bounce cooldown: verify via executor directly
    assert strat.harvest_debouncer.observe(position_id="DB-1", eligible=True, now_s=t0 + 27) == (False, "basis_harvest_confirming")
    assert strat.harvest_debouncer.observe(position_id="DB-1", eligible=True, now_s=t0 + 32) == (True, "basis_harvest")
    assert strat.controller.start_sliced_close("DB-1", specs=specs, quotes=strat.live_quotes, mids={spec_l.instrument_id: 100.1, spec_s.instrument_id: 99.9}, reason="basis_harvest", now_s=t0 + 32)
    assert strat.controller.abort_basis_harvest_close("DB-1", specs=specs, live_mids={spec_l.instrument_id: 100.1, spec_s.instrument_id: 99.9}, live_quotes=strat.live_quotes, now_s=t0 + 33, abort_reason="basis_harvest_missing_bbo") == "reverted"
    assert strat.harvest_debouncer.observe(position_id="DB-1", eligible=True, now_s=t0 + 34)[1] == "basis_harvest_confirming"
    assert strat.harvest_debouncer.observe(position_id="DB-1", eligible=True, now_s=t0 + 39) == (True, "basis_harvest")

    # Ledger post-harvest reentry cooldown excludes basis_harvest symbols within window and expires cleanly
    led.update_position_status("DB-1", status="CLOSED", ts_s=t0 + 100, long_base_qty=D("0"), short_base_qty=D("0"), close_reason="basis_harvest")
    led.create_position(
        position_id="CD-1",
        symbol="ETH",
        long_venue="HL",
        short_venue="OKX",
        iid_long="ETH-USD-PERP.HYPERLIQUID",
        iid_short="ETH-USDT-SWAP.OKX",
        opened_ts=t0,
        entry_l=2000.0,
        entry_s=2002.0,
        entry_basis_bps=10.0,
        target_base_qty=D("0.1"),
    )
    led.update_position_status("CD-1", status="CLOSED", ts_s=t0 + 100, long_base_qty=D("0"), short_base_qty=D("0"), close_reason="carry_decay")
    assert "SOL" in led.stop_loss_cooldown_symbols(now_s=t0 + 1000, cooldown_hours=24, basis_harvest_cooldown_mins=30)
    assert "ETH" not in led.stop_loss_cooldown_symbols(now_s=t0 + 1000, cooldown_hours=24, basis_harvest_cooldown_mins=30)
    assert "SOL" not in led.stop_loss_cooldown_symbols(now_s=t0 + 100 + 30 * 60, cooldown_hours=24, basis_harvest_cooldown_mins=30)
    led.close()


def test_compute_entry_edge_cost_ratio_and_entry_filtering() -> None:
    t0 = 1_800_200_000
    base_pol = CarryPolicy(entry_min_edge_cost_ratio=D("1.2"), min_hold_h=6)
    risk = CarryRiskPolicy()

    # 1. Narrow basis (12 bps) + low carry (1.0 bps/h) on OKX->BYBIT (rt_cost=18, fee=15, sp=1+1)
    # edge = 1.0*6 + ~11.0 = 17.0 < 1.2 * 18.0 (21.6) -> rejected with low_edge_cost_ratio
    leg_l_okx = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=t0 + 8 * HOUR, r8=0.5, r24=0.5, cur_rate=0.5, bid=99.99, ask=100.01)
    leg_s_byb = _make_leg("BYBIT", "SOL", interval_h=8, next_settle_ts=t0 + 8 * HOUR, r8=1.5, r24=1.5, cur_rate=1.5, bid=100.11, ask=100.13)
    skips: dict[str, int] = {}
    cands = evaluate_entry_candidates(
        {"SOL": {"OKX": leg_l_okx, "BYBIT": leg_s_byb}},
        open_symbols=set(),
        venue_notional_used={},
        excluded_symbols=set(),
        policy=base_pol,
        risk=risk,
        now_s=t0,
        skip_reasons_out=skips,
    )
    assert cands == []
    assert skips.get("low_edge_cost_ratio", 0) == 1

    # 2. Same low carry (1.0 bps/h) with wide basis (30 bps) -> edge ~35 > 21.6 -> accepted
    leg_s_byb_wide = _make_leg("BYBIT", "SOL", interval_h=8, next_settle_ts=t0 + 8 * HOUR, r8=1.5, r24=1.5, cur_rate=1.5, bid=100.29, ask=100.31)
    assert len(
        evaluate_entry_candidates(
            {"SOL": {"OKX": leg_l_okx, "BYBIT": leg_s_byb_wide}},
            open_symbols=set(),
            venue_notional_used={},
            excluded_symbols=set(),
            policy=base_pol,
            risk=risk,
            now_s=t0,
        )
    ) == 1

    # 3. Wide spreads (sp_l=8 + sp_s=8 = 16, raw_rt_fee=14 -> friction=30) raise hurdle above static reserve
    leg_l_sp = _make_leg("OKX", "BTC", interval_h=8, next_settle_ts=t0 + 8 * HOUR, r8=0.5, r24=0.5, cur_rate=0.5, bid=99.96, ask=100.04)
    leg_s_sp = _make_leg("BYBIT", "BTC", interval_h=8, next_settle_ts=t0 + 8 * HOUR, r8=3.5, r24=3.5, cur_rate=3.5, bid=100.16, ask=100.24)
    edge, fric, ratio = compute_entry_edge_cost_ratio(
        leg_l_sp, leg_s_sp, carry_bps_h=3.0, exec_basis_bps=12.0, entry_tax_bps=0.0, policy=base_pol
    )
    assert fric == pytest.approx(30.0, abs=0.2)
    assert edge == pytest.approx(30.0, abs=0.2)
    assert ratio < 1.2

    # 4. DEX legs with spread_bps == 0 fall back to static rt_cost reserve (HL->OKX: raw=13, static=21)
    leg_hl_zero = _make_leg("HL", "ETH", interval_h=1, next_settle_ts=t0 + HOUR, r8=0.0, r24=0.0, cur_rate=0.0, bid=100.0, ask=100.0)
    leg_okx_zero = _make_leg("OKX", "ETH", interval_h=8, next_settle_ts=t0 + 8 * HOUR, r8=3.0, r24=3.0, cur_rate=3.0, bid=100.12, ask=100.12)
    _, fric_dex, _ = compute_entry_edge_cost_ratio(
        leg_hl_zero, leg_okx_zero, carry_bps_h=3.0, exec_basis_bps=12.0, entry_tax_bps=0.0, policy=base_pol
    )
    assert fric_dex == float(base_pol.fee_pair_rt_bps("HL", "OKX"))


def test_replay_basis_harvest_debounce_reentry_and_edge_cost_ratio_parity(tmp_path: Path) -> None:
    t0 = 1_800_250_000
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")

    # Part A: 1s transient convergence flicker must be suppressed by confirm_secs=5, while sustained convergence fires
    td_conf = tmp_path / "tape_confirm"
    td_conf.mkdir()
    _write_gz(
        td_conf / "slow_snapshots_20270201.jsonl.gz",
        [
            {
                "ts": t0,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=99.98, a=100.02),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=2.0, cr=2.0, b=100.38, a=100.42),
                ],
            },
            {
                "ts": t0 + 2 * HOUR,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + 3 * HOUR, r8=0.0, cr=0.0, b=100.24, a=100.26),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=1.0, cr=1.0, b=99.99, a=100.01),
                ],
            },
        ],
    )
    _write_gz(
        td_conf / "fast_bbo_20270201.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            # Transient 1s convergence at +1h (immediately reverts at +1h+2s)
            {"ts": t0 + HOUR - 0.1, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
            {"ts": t0 + HOUR, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
            {"ts": t0 + HOUR + 2.0, "iid": okx_iid, "b": 100.38, "a": 100.42, "m": 100.40},
            {"ts": t0 + HOUR + 2.1, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            # Sustained convergence at +2h -> +2h+6s
            {"ts": t0 + 2 * HOUR + 0.1, "iid": okx_iid, "b": 99.99, "a": 100.01, "m": 100.00},
            {"ts": t0 + 2 * HOUR + 0.2, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
            {"ts": t0 + 2 * HOUR + 1.0, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
            {"ts": t0 + 2 * HOUR + 6.0, "iid": hl_iid, "b": 100.28, "a": 100.30, "m": 100.29},
            {"ts": t0 + 2 * HOUR + 7.0, "iid": hl_iid, "b": 100.32, "a": 100.34, "m": 100.33},
            {"ts": t0 + 2 * HOUR + 8.0, "iid": hl_iid, "b": 100.35, "a": 100.37, "m": 100.36},
        ],
    )
    rep_no_deb = replay_tape(
        tape_dir=td_conf,
        plan=plan,
        policy_override=replace(plan.policy, basis_harvest_min_net_bps=D("25"), basis_harvest_horizon_h=D("0")),
        execution_mode="hybrid",
    )
    rep_deb = replay_tape(
        tape_dir=td_conf,
        plan=plan,
        policy_override=replace(
            plan.policy,
            basis_harvest_min_net_bps=D("25"),
            basis_harvest_horizon_h=D("0"),
            basis_harvest_confirm_secs=5,
            basis_harvest_bounce_cooldown_secs=30,
        ),
        execution_mode="hybrid",
    )
    assert rep_no_deb["diagnostics"]["basis_harvest_bounces"] >= 1
    assert rep_deb["diagnostics"]["basis_harvest_bounces"] == 0
    assert rep_deb["diagnostics"]["basis_harvest_confirm_skips"] >= 1
    assert rep_deb["summary"]["basis_harvest_trades"] == 1

    # Part B: Reentry cooldown blocks re-opening same symbol on slow snapshot within window, and edge_cost_ratio blocks marginal entries
    td_re = tmp_path / "tape_reentry"
    td_re.mkdir()
    _write_gz(
        td_re / "slow_snapshots_20270202.jsonl.gz",
        [
            {
                "ts": t0,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=99.99, a=100.01),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=1.0, cr=1.0, b=100.14, a=100.16),
                ],
            },
            {
                "ts": t0 + 600,
                "legs": [
                    _snap_leg("SOL", "HL", hl_iid, ih=1, ns=t0 + HOUR, r8=0.0, cr=0.0, b=99.99, a=100.01),
                    _snap_leg("SOL", "OKX", okx_iid, ih=8, ns=t0 + 8 * HOUR, r8=1.0, cr=1.0, b=100.14, a=100.16),
                ],
            },
        ],
    )
    _write_gz(
        td_re / "fast_bbo_20270202.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.14, "a": 100.16, "m": 100.15},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.97, "a": 99.99, "m": 99.98},
            {"ts": t0 + 1.5, "iid": hl_iid, "b": 99.95, "a": 99.97, "m": 99.96},
            {"ts": t0 + 2.0, "iid": hl_iid, "b": 99.93, "a": 99.95, "m": 99.94},
            # Rapid convergence closes position at t0 + 30..32
            {"ts": t0 + 29.0, "iid": okx_iid, "b": 99.74, "a": 99.76, "m": 99.75},
            {"ts": t0 + 30.0, "iid": hl_iid, "b": 100.24, "a": 100.26, "m": 100.25},
            {"ts": t0 + 31.0, "iid": hl_iid, "b": 100.30, "a": 100.32, "m": 100.31},
            {"ts": t0 + 32.0, "iid": hl_iid, "b": 100.34, "a": 100.36, "m": 100.35},
        ],
    )
    rep_re_off = replay_tape(
        tape_dir=td_re,
        plan=plan,
        policy_override=replace(plan.policy, basis_harvest_min_net_bps=D("20"), basis_harvest_horizon_h=D("0")),
        execution_mode="hybrid",
    )
    rep_re_on = replay_tape(
        tape_dir=td_re,
        plan=plan,
        policy_override=replace(
            plan.policy,
            basis_harvest_min_net_bps=D("20"),
            basis_harvest_horizon_h=D("0"),
            basis_harvest_reentry_cooldown_mins=30,
        ),
        execution_mode="hybrid",
    )
    assert rep_re_off["summary"]["total_trades"] == 1
    assert rep_re_off["summary"]["open_positions_count"] == 1  # re-opened at t0+600
    assert rep_re_on["summary"]["total_trades"] == 1
    assert rep_re_on["summary"]["open_positions_count"] == 0  # blocked by 30m reentry cooldown

    rep_edge = replay_tape(
        tape_dir=td_re,
        plan=plan,
        policy_override=replace(plan.policy, entry_min_edge_cost_ratio=D("1.2")),
        execution_mode="hybrid",
    )
    assert rep_edge["summary"]["total_trades"] == 0
    assert rep_edge["summary"]["open_positions_count"] == 0
    assert rep_edge["diagnostics"]["skip_low_edge_cost_ratio"] >= 1

    # CLI validation parity
    assert (
        replay_main(
            [
                "--tape-dir",
                str(td_conf),
                "--config",
                str(REPO_ROOT / "config" / "carry-paper.toml"),
                "--basis-harvest-confirm-secs",
                "5",
            ]
        )
        == 2
    )
    out_json = tmp_path / "cli_204.json"
    assert (
        replay_main(
            [
                "--tape-dir",
                str(td_conf),
                "--config",
                str(REPO_ROOT / "config" / "carry-paper.toml"),
                "--basis-harvest-min-net-bps",
                "25",
                "--basis-harvest-confirm-secs",
                "5",
                "--basis-harvest-bounce-cooldown-secs",
                "30",
                "--basis-harvest-reentry-cooldown-mins",
                "30",
                "--entry-min-edge-cost-ratio",
                "0.8",
                "--json-out",
                str(out_json),
            ]
        )
        == 0
    )
    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert loaded["policy"]["basis_harvest_confirm_secs"] == 5
    assert loaded["policy"]["entry_min_edge_cost_ratio"] == "0.8"
