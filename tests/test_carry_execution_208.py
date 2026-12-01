"""Unit and regression tests for Issue #208 (Maker execution efficiency & DEX spread fusion)."""
from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
import json
from pathlib import Path

import pytest

from scripts.replay_carry_tape import _anchored_maker_px, main as replay_main, replay_tape
from src.carry.config import CarryConfigError, CarryPolicy, CarryRuntimePolicy, load_carry_plan
from src.carry.executor import CarryExecutionController, PaperVenueGateway
from src.carry.funding_feed import HOUR, LegMarketInfo
from src.carry.ledger import CarryLedger
from src.carry.limits import LimitValidationError
from src.carry.recorder import CarryRecorder
from src.carry.runtime import _create_carry_strategy
from src.carry.signal import (
    BasisHarvestDebounceTracker,
    InstrumentSpec,
    ObservedSpreadCache,
    apply_dex_spread_to_leg,
    effective_price_tick,
    evaluate_entry_candidates,
)
from tests.test_carry_mvp import DelayedAsyncVenueGateway, _make_leg
from tests.test_carry_replay import _leg as _tape_leg, _write_gz

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[1]


def _setup_open_pos(
    led: CarryLedger,
    *,
    pid: str = "POS-208",
    symbol: str = "SOL",
    long_venue: str = "HL",
    short_venue: str = "OKX",
    iid_long: str = "SOL-USD-PERP.HYPERLIQUID",
    iid_short: str = "SOL-USDT-SWAP.OKX",
    entry_l: float = 100.0,
    entry_s: float = 100.2,
    qty: Decimal = D("1.0"),
    opened_ts: int = 1_800_000_000,
) -> None:
    entry_basis = (entry_s - entry_l) / (0.5 * (entry_l + entry_s)) * 1e4
    led.create_position(
        position_id=pid,
        symbol=symbol,
        long_venue=long_venue,
        short_venue=short_venue,
        iid_long=iid_long,
        iid_short=iid_short,
        opened_ts=opened_ts,
        entry_l=entry_l,
        entry_s=entry_s,
        entry_basis_bps=entry_basis,
        target_base_qty=qty,
    )
    led.register_order_intent(
        client_order_id=f"{pid}-op-l",
        position_id=pid,
        venue=long_venue,
        instrument_id=iid_long,
        side="BUY",
        role="MAKER_OPEN",
        order_type="POST_ONLY",
        qty_contracts=qty,
        base_qty=qty,
        price=D(str(entry_l)),
        ts_s=opened_ts + 1,
    )
    led.update_order_state(
        f"{pid}-op-l",
        status="FILLED",
        filled_base_qty=qty,
        fill_price=D(str(entry_l)),
        venue_order_id=f"V-{pid}-L",
        ts_s=opened_ts + 1,
    )
    led.register_order_intent(
        client_order_id=f"{pid}-op-s",
        position_id=pid,
        venue=short_venue,
        instrument_id=iid_short,
        side="SELL",
        role="HEDGE_OPEN",
        order_type="IOC",
        qty_contracts=qty,
        base_qty=qty,
        price=D(str(entry_s)),
        ts_s=opened_ts + 2,
    )
    led.update_order_state(
        f"{pid}-op-s",
        status="FILLED",
        filled_base_qty=qty,
        fill_price=D(str(entry_s)),
        venue_order_id=f"V-{pid}-S",
        ts_s=opened_ts + 2,
    )
    led.update_position_status(pid, status="OPEN", ts_s=opened_ts + 2, long_base_qty=qty, short_base_qty=qty)


def test_issue208_config_validation_and_fingerprint_preservation(tmp_path: Path) -> None:
    pol = CarryPolicy()
    rt = CarryRuntimePolicy()
    assert pol.dex_default_spread_bps == D("0")
    assert rt.regular_close_maker_requote_secs == 0
    assert rt.regular_close_maker_max_attempts == 0
    assert rt.maker_price_improve_ticks == 0
    assert rt.basis_harvest_maker_timeout_revert is False
    assert rt.maker_requote_preserve_queue is False

    plan_7v = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")
    assert plan_7v.policy.dex_default_spread_bps == D("6.0")
    assert plan_7v.runtime.regular_close_maker_requote_secs == 30
    assert plan_7v.runtime.regular_close_maker_max_attempts == 8
    assert plan_7v.runtime.maker_price_improve_ticks == 0
    assert plan_7v.runtime.basis_harvest_maker_timeout_revert is True
    assert plan_7v.runtime.maker_requote_preserve_queue is True

    # Stripping #208 fields from 7v reproduces exact pre-#208 fingerprints.
    canon_dir = Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry")
    pre208_7v = replace(
        plan_7v,
        state_path=canon_dir / "paper-7v.sqlite3",
        policy=replace(plan_7v.policy, dex_default_spread_bps=D("0")),
        runtime=replace(
            plan_7v.runtime,
            regular_close_maker_requote_secs=0,
            regular_close_maker_max_attempts=0,
            maker_price_improve_ticks=0,
            basis_harvest_maker_timeout_revert=False,
            maker_requote_preserve_queue=False,
        ),
    )
    assert pre208_7v.fingerprint() == "7fd5474142a72f93885fcc6b26c391e4926e11e868131d6e7550c66f75e05d19"
    assert pre208_7v.legacy_fingerprint() == "6c6b2cc901ab61cde4f961090bec0d9f1a0fbfd4113b04a82c943aab8ec2ea55"

    # Explicit disabled defaults on carry-paper.toml preserve identical fingerprints.
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    base_txt = (REPO_ROOT / "config" / "carry-paper.toml").read_text(encoding="utf-8")
    cfg_dis = tmp_path / "dis.toml"
    cfg_dis.write_text(
        base_txt.replace(
            'min_24h_vol_usd = "500000"',
            'min_24h_vol_usd = "500000"\ndex_default_spread_bps = "0.0"',
        ).replace(
            "maker_requote_secs = 15",
            "maker_requote_secs = 15\n"
            "regular_close_maker_requote_secs = 0\n"
            "regular_close_maker_max_attempts = 0\n"
            "maker_price_improve_ticks = 0\n"
            "basis_harvest_maker_timeout_revert = false\n"
            "maker_requote_preserve_queue = false",
        ),
        encoding="utf-8",
    )
    p_dis = load_carry_plan(cfg_dis)
    assert replace(p_dis, state_path=base_plan.state_path).fingerprint() == base_plan.fingerprint()
    assert replace(p_dis, state_path=base_plan.state_path).legacy_fingerprint() == base_plan.legacy_fingerprint()

    # Invalid bounds raise CarryConfigError.
    bad_cases = [
        base_txt.replace('min_24h_vol_usd = "500000"', 'min_24h_vol_usd = "500000"\ndex_default_spread_bps = "-1"'),
        base_txt.replace('min_24h_vol_usd = "500000"', 'min_24h_vol_usd = "500000"\ndex_default_spread_bps = "201"'),
        base_txt.replace("maker_requote_secs = 15", "maker_requote_secs = 15\nregular_close_maker_requote_secs = 2"),
        base_txt.replace("maker_requote_secs = 15", "maker_requote_secs = 15\nregular_close_maker_requote_secs = 301"),
        base_txt.replace("maker_requote_secs = 15", "maker_requote_secs = 15\nregular_close_maker_max_attempts = 41"),
        base_txt.replace("maker_requote_secs = 15", "maker_requote_secs = 15\nmaker_price_improve_ticks = 6"),
        base_txt.replace("maker_requote_secs = 15", 'maker_requote_secs = 15\nbasis_harvest_maker_timeout_revert = "true"'),
        base_txt.replace("maker_requote_secs = 15", 'maker_requote_secs = 15\nmaker_requote_preserve_queue = 1'),
    ]
    for i, txt in enumerate(bad_cases):
        bad_cfg = tmp_path / f"bad_{i}.toml"
        bad_cfg.write_text(txt, encoding="utf-8")
        with pytest.raises((CarryConfigError, LimitValidationError)):
            load_carry_plan(bad_cfg)


def test_slow_dex_spread_cache_fusion_and_runtime_no_synthetic_paper_seed(tmp_path: Path) -> None:
    cache = ObservedSpreadCache(ttl_secs=60)
    iid_hl = "SOL-USD-PERP.HYPERLIQUID"
    # Degenerate / invalid / stale observations are ignored.
    cache.observe(iid_hl, 100.0, 100.0, 1000.0)
    assert cache.get_spread_bps(iid_hl, 1001.0) is None
    cache.observe(iid_hl, -1.0, 100.0, 1000.0)
    assert cache.get_spread_bps(iid_hl, 1001.0) is None

    # Positive spread observed at t=1000 (~10 bps) -> out-of-order t=999 ignored -> TTL expires after 60s.
    cache.observe(iid_hl, 99.95, 100.05, 1000.0)
    cache.observe(iid_hl, 99.5, 100.5, 999.0)
    sp_obs = cache.get_spread_bps(iid_hl, 1030.0)
    assert sp_obs == pytest.approx(10.0, rel=1e-6)
    assert cache.get_spread_bps(iid_hl, 1061.0) is None

    degen_hl = _make_leg("HL", "SOL", bid=100.0, ask=100.0)
    non_degen_hl = _make_leg("HL", "SOL", bid=99.99, ask=100.01)
    degen_okx = _make_leg("OKX", "SOL", bid=100.0, ask=100.0)

    # Disabled prior (0), CEX leg, and non-degenerate DEX leg are skipped.
    assert apply_dex_spread_to_leg(degen_hl, observed_cache=cache, default_spread_bps=0.0, now_s=1030.0) == (degen_hl, None)
    assert apply_dex_spread_to_leg(degen_okx, observed_cache=cache, default_spread_bps=6.0, now_s=1030.0) == (degen_okx, None)
    assert apply_dex_spread_to_leg(non_degen_hl, observed_cache=cache, default_spread_bps=6.0, now_s=1030.0) == (non_degen_hl, None)

    # Fresh observed spread preferred over prior, mid preserved.
    fused_obs, src_obs = apply_dex_spread_to_leg(degen_hl, observed_cache=cache, default_spread_bps=6.0, now_s=1030.0)
    assert src_obs == "observed"
    assert fused_obs.mid == pytest.approx(100.0)
    assert fused_obs.spread_bps == pytest.approx(10.0, rel=1e-6)

    # Expired observation falls back to prior.
    fused_pri, src_pri = apply_dex_spread_to_leg(degen_hl, observed_cache=cache, default_spread_bps=6.0, now_s=1065.0)
    assert src_pri == "prior"
    assert fused_pri.mid == pytest.approx(100.0)
    assert fused_pri.spread_bps == pytest.approx(6.0, rel=1e-6)

    # Runtime _overlay_fresh_quotes fuses DEX spreads into snapshot without seeding synthetic quotes into PaperVenueGateway.
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(base_plan, policy=replace(base_plan.policy, dex_default_spread_bps=D("8.0")))
    led = CarryLedger(tmp_path / "rt.sqlite3", plan.fingerprint(), ledger_domain="paper")
    strat = _create_carry_strategy(plan, led, mode="paper")
    assert strat.paper_gateway is not None

    lt_iid = "ETH-PERP.LIGHTER"
    degen_lt = LegMarketInfo(
        venue="LIGHTER", symbol="ETH", raw_symbol="ETH", instrument_id=lt_iid,
        asset_class="CRYPTO", interval_h=1, next_settle_ts=1_800_003_600,
        r8_bps_h=0.0, r24_bps_h=0.0, current_rate_bps_h=0.0,
        mark_price=2000.0, prev_1h_price=2000.0, bid=2000.0, ask=2000.0,
        vol24_usd=2_000_000.0, vol1h_usd=50_000.0, fetched_ts=1_800_000_000,
    )
    strat.observed_spreads.observe(iid_hl, 99.90, 100.10, 1_799_999_900.0)  # ~20 bps observed, stale for live_quotes
    strat.snapshot = {"SOL": {"HL": degen_hl}, "ETH": {"LIGHTER": degen_lt}}
    strat._overlay_fresh_quotes(1_800_000_000.0)

    assert strat.snapshot["SOL"]["HL"].spread_bps == pytest.approx(20.0, rel=1e-6)
    assert strat.snapshot["ETH"]["LIGHTER"].spread_bps == pytest.approx(8.0, rel=1e-6)
    # PaperVenueGateway must retain ONLY raw quotes (b == a), never synthetic prior spreads.
    assert strat.paper_gateway.quotes[iid_hl] == (D("100.0"), D("100.0"))
    assert strat.paper_gateway.quotes[lt_iid] == (D("2000.0"), D("2000.0"))


def test_regular_vs_risk_close_patience_and_midflight_escalation(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    rt = replace(
        plan.runtime,
        maker_requote_secs=15,
        maker_max_attempts=2,
        regular_close_maker_requote_secs=40,
        regular_close_maker_max_attempts=5,
        maker_requote_preserve_queue=True,
    )
    led = CarryLedger(tmp_path / "patience.sqlite3", plan.fingerprint(), ledger_domain="paper")
    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}
    quotes = {spec_l.instrument_id: (100.09, 100.11), spec_s.instrument_id: (99.99, 100.01)}
    mids = {spec_l.instrument_id: 100.10, spec_s.instrument_id: 100.00}
    t0 = 1_800_000_000

    # 1. Regular close (carry_decay) respects 40s requote & 5 attempts, NOT 15s / 2 attempts.
    _setup_open_pos(led, pid="REG-1", opened_ts=t0 - 1000)
    gw = DelayedAsyncVenueGateway()
    ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=rt, policy=plan.policy)
    assert ctrl.start_sliced_close("REG-1", specs=specs, quotes=quotes, mids=mids, reason="carry_decay", now_s=t0) is True

    # At t0 + 20s (< 40s): NOT canceled or requoted.
    timed_out = ctrl.poll_active_orders(live_mids=mids, now_s=t0 + 20, live_quotes=quotes)
    assert timed_out == []
    assert len(ctrl._active_makers) == 1
    assert ctrl._slice_attempts.get("REG-1", 0) == 0

    # At t0 + 40s, t0 + 80s, t0 + 120s: preserves queue (3 times -> _slice_attempts == 3 > risk maker_max_attempts=2).
    for dt in (40, 80, 120):
        assert ctrl.poll_active_orders(live_mids=mids, now_s=t0 + dt, live_quotes=quotes) == []
    assert ctrl._slice_attempts["REG-1"] == 3
    assert len(ctrl._active_makers) == 1  # Still only 1 resting order; NOT escalated to dual-taker!

    # Mid-flight risk escalation to soft_margin_guard_20pct at t0 + 125s:
    # _slice_attempts (3) >= risk maker_max_attempts (2) -> risk_budget_exhausted cancels IMMEDIATELY without waiting 15s!
    ctrl.start_sliced_close("REG-1", specs=specs, quotes=quotes, mids=mids, reason="soft_margin_guard_20pct", now_s=t0 + 125)
    assert led.active_positions()["REG-1"]["close_reason"] == "soft_margin_guard_20pct"
    coid_esc = next(iter(ctrl._active_makers))
    timed_out_esc = ctrl.poll_active_orders(live_mids=mids, now_s=t0 + 125, live_quotes=quotes)
    assert timed_out_esc == []  # async cancel pending
    gw.deliver_cancel(coid_esc, filled_base_qty=D("0"))
    ctrl.poll_active_orders(live_mids=mids, now_s=t0 + 126, live_quotes=quotes)
    assert ctrl._slice_attempts["REG-1"] == 4
    # Next advance falls back to dual-taker TAKER_CLOSE under risk close!
    ctrl.advance_pending_slices(specs=specs, quotes=quotes, mids=mids, now_s=t0 + 126)
    taker_rows = led.conn.execute("SELECT role FROM orders WHERE position_id='REG-1' AND role='TAKER_CLOSE'").fetchall()
    assert len(taker_rows) == 2

    # 2. Direct risk close (basis_stop_30m) uses tight 15s timeout from the start.
    _setup_open_pos(led, pid="RISK-1", symbol="ETH", iid_long="ETH-USD-PERP.HYPERLIQUID", iid_short="ETH-USDT-SWAP.OKX", opened_ts=t0 - 1000)
    spec_el = InstrumentSpec("ETH-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_es = InstrumentSpec("ETH-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    specs_e = {spec_el.instrument_id: spec_el, spec_es.instrument_id: spec_es}
    quotes_e = {spec_el.instrument_id: (100.09, 100.11), spec_es.instrument_id: (99.99, 100.01)}
    mids_e = {spec_el.instrument_id: 100.10, spec_es.instrument_id: 100.00}
    gw2 = PaperVenueGateway(fill_maker_immediately=False, use_realistic_bbo=True)
    for sp in specs_e.values():
        gw2.register_spec(sp, D("100"))
    gw2.update_quote(spec_el.instrument_id, D("100.09"), D("100.11"))
    gw2.update_quote(spec_es.instrument_id, D("99.99"), D("100.01"))
    ctrl2 = CarryExecutionController(ledger=led, gateway=gw2, risk=plan.risk, runtime=replace(rt, maker_requote_preserve_queue=False), policy=plan.policy)
    ctrl2.start_sliced_close("RISK-1", specs=specs_e, quotes=quotes_e, mids=mids_e, reason="basis_stop_30m", now_s=t0 + 200)
    timed_out_risk = ctrl2.poll_active_orders(live_mids=mids_e, now_s=t0 + 215, live_quotes=quotes_e)
    assert len(timed_out_risk) == 1


def test_basis_harvest_maker_timeout_reverts_to_open_and_risk_still_takers(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    pol = replace(plan.policy, basis_harvest_min_net_bps=D("10"), basis_harvest_bounce_cooldown_secs=120)
    rt = replace(
        plan.runtime,
        maker_requote_secs=10,
        maker_max_attempts=2,
        regular_close_maker_requote_secs=20,
        regular_close_maker_max_attempts=2,
        basis_harvest_maker_timeout_revert=True,
    )
    debouncer = BasisHarvestDebounceTracker(confirm_secs=0, bounce_cooldown_secs=120, max_gap_secs=15)
    led = CarryLedger(tmp_path / "bh_rev.sqlite3", plan.fingerprint(), ledger_domain="paper")
    gw = PaperVenueGateway(fill_maker_immediately=False, use_realistic_bbo=True)
    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    for sp in (spec_l, spec_s):
        gw.register_spec(sp, D("100"))
    gw.update_quote(spec_l.instrument_id, D("100.39"), D("100.41"))
    gw.update_quote(spec_s.instrument_id, D("99.99"), D("100.01"))
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}
    quotes = {spec_l.instrument_id: (100.39, 100.41), spec_s.instrument_id: (99.99, 100.01)}
    mids = {spec_l.instrument_id: 100.40, spec_s.instrument_id: 100.00}
    t0 = 1_800_000_000
    _setup_open_pos(led, pid="BH-TO", opened_ts=t0 - 500, entry_l=99.90, entry_s=100.40)

    ctrl = CarryExecutionController(
        ledger=led, gateway=gw, risk=plan.risk, runtime=rt, policy=pol, harvest_debouncer=debouncer
    )
    assert ctrl.start_sliced_close("BH-TO", specs=specs, quotes=quotes, mids=mids, reason="basis_harvest", now_s=t0) is True
    # Attempt 1 timeout at t0 + 20 -> requotes attempt 2
    assert len(ctrl.poll_active_orders(live_mids=mids, now_s=t0 + 20, live_quotes=quotes)) == 1
    ctrl.advance_pending_slices(specs=specs, quotes=quotes, mids=mids, now_s=t0 + 20)
    assert led.active_positions()["BH-TO"]["status"] == "CLOSING"

    # Attempt 2 timeout at t0 + 40 -> reverts to OPEN instead of dual-taker fallback
    assert len(ctrl.poll_active_orders(live_mids=mids, now_s=t0 + 40, live_quotes=quotes)) == 1
    ctrl.advance_pending_slices(specs=specs, quotes=quotes, mids=mids, now_s=t0 + 40)

    pos = led.active_positions()["BH-TO"]
    assert pos["status"] == "OPEN"
    assert pos["close_reason"] is None
    assert all(o.get("post_only") is True for o in gw.orders.values())
    assert not any(
        str(row["role"]) == "TAKER_CLOSE"
        for row in led.conn.execute("SELECT role FROM orders WHERE position_id='BH-TO'").fetchall()
    )
    ev = led.conn.execute(
        "SELECT payload FROM events WHERE kind='closing_reverted_to_open' ORDER BY seq DESC LIMIT 1"
    ).fetchone()
    assert ev is not None and json.loads(str(ev["payload"]))["reason"] == "basis_harvest_maker_timeout"

    # Bounce cooldown blocks immediate re-trigger on debouncer.
    ok_retrig, rsn_retrig = debouncer.observe(position_id="BH-TO", eligible=True, now_s=t0 + 50)
    assert ok_retrig is False and rsn_retrig == "basis_harvest_bounce_cooldown"

    # Imbalanced position during basis_harvest must still fall back to dual-taker instead of reverting.
    _setup_open_pos(led, pid="BH-IMB", symbol="ETH", iid_long="ETH-USD-PERP.HYPERLIQUID", iid_short="ETH-USDT-SWAP.OKX", opened_ts=t0 - 500)
    led.update_position_status("BH-IMB", status="OPEN", ts_s=t0, long_base_qty=D("1.0"), short_base_qty=D("0.5"))
    spec_el = InstrumentSpec("ETH-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_es = InstrumentSpec("ETH-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    specs_e = {spec_el.instrument_id: spec_el, spec_es.instrument_id: spec_es}
    quotes_e = {spec_el.instrument_id: (100.39, 100.41), spec_es.instrument_id: (99.99, 100.01)}
    mids_e = {spec_el.instrument_id: 100.40, spec_es.instrument_id: 100.00}
    for sp in specs_e.values():
        gw.register_spec(sp, D("100"))
    gw.update_quote(spec_el.instrument_id, D("100.39"), D("100.41"))
    gw.update_quote(spec_es.instrument_id, D("99.99"), D("100.01"))
    ctrl.start_sliced_close("BH-IMB", specs=specs_e, quotes=quotes_e, mids=mids_e, reason="basis_harvest", now_s=t0 + 60)
    assert not any(
        json.loads(str(r["payload"])).get("position_id") == "BH-IMB"
        for r in led.conn.execute("SELECT payload FROM events WHERE kind='closing_reverted_to_open'").fetchall()
    )


def test_one_tick_price_improvement_close_anchoring_and_opening_fallback(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    pol = replace(plan.policy, min_entry_basis_bps=D("10"), min_exec_basis_bps=D("10"), taker_fast_entry_basis_bps=D("0"))
    rt = replace(plan.runtime, maker_price_improve_ticks=1)
    led = CarryLedger(tmp_path / "imp.sqlite3", plan.fingerprint(), ledger_domain="paper")
    gw = PaperVenueGateway(fill_maker_immediately=False, use_realistic_bbo=True)
    ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=rt, policy=pol)

    spec_m = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_h = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))

    # Wide spread (100.00 / 100.10): 1-tick step-in stays strictly passive inside BBO.
    assert ctrl._anchored_maker_price(
        hedge_mid=D("100.20"), maker_bid=D("100.00"), maker_ask=D("100.10"),
        side="BUY", spec_maker=spec_m, is_opening=True, improve_ticks=1,
    ) == D("100.01")
    assert ctrl._anchored_maker_price(
        hedge_mid=D("99.90"), maker_bid=D("100.00"), maker_ask=D("100.10"),
        side="SELL", spec_maker=spec_m, is_opening=True, improve_ticks=1,
    ) == D("100.09")

    # 1-tick spread (100.00 / 100.01) & locked book (100.00 / 100.00): never crosses opposite BBO.
    assert ctrl._anchored_maker_price(
        hedge_mid=D("100.20"), maker_bid=D("100.00"), maker_ask=D("100.01"),
        side="BUY", spec_maker=spec_m, is_opening=True, improve_ticks=1,
    ) == D("100.00")
    assert ctrl._anchored_maker_price(
        hedge_mid=D("100.20"), maker_bid=D("100.00"), maker_ask=D("100.00"),
        side="BUY", spec_maker=spec_m, is_opening=False, improve_ticks=1,
    ) == D("99.99")
    assert ctrl._anchored_maker_price(
        hedge_mid=D("99.80"), maker_bid=D("100.00"), maker_ask=D("100.00"),
        side="SELL", spec_maker=spec_m, is_opening=False, improve_ticks=1,
    ) == D("100.01")

    # Closing with improve_ticks=1 must NOT let hedge_mid push order deep away from maker BBO.
    assert ctrl._anchored_maker_price(
        hedge_mid=D("100.50"), maker_bid=D("100.00"), maker_ask=D("100.10"),
        side="SELL", spec_maker=spec_m, is_opening=False, improve_ticks=1,
    ) == D("100.09")
    assert ctrl._anchored_maker_price(
        hedge_mid=D("99.50"), maker_bid=D("100.00"), maker_ask=D("100.10"),
        side="BUY", spec_maker=spec_m, is_opening=False, improve_ticks=1,
    ) == D("100.01")

    # Opening fallback to improve_ticks=0 when 1-tick step-in would breach min_exec_basis_bps=10.
    spec_l3 = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s3 = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    # HL bid=99.98, ask=100.00 (mid=99.99, spread=2 ticks); OKX bid=100.082, ask=100.12 (mid=100.101):
    # - mid_basis = 11.1 bps >= 10, taker_b = 8.2 bps < 20.
    # - at px=99.98 (0 ticks): (100.082 - 99.98) / 100.031 * 1e4 = 10.197 bps >= 10 -> PASS.
    # - at px=99.99 (1 tick): (100.082 - 99.99) / 100.036 * 1e4 =  9.197 bps < 10 -> FALLBACK to 99.98!
    t0 = 1_800_000_000
    for sp in (spec_l3, spec_s3):
        gw.register_spec(sp, D("100"))
    gw.update_quote(spec_l3.instrument_id, D("99.98"), D("100.00"))
    gw.update_quote(spec_s3.instrument_id, D("100.082"), D("100.12"))
    led.create_position(
        position_id="FB-OPEN", symbol="SOL", long_venue="HL", short_venue="OKX",
        iid_long=spec_l3.instrument_id, iid_short=spec_s3.instrument_id,
        opened_ts=t0, entry_l=99.99, entry_s=100.101, entry_basis_bps=11.1, target_base_qty=D("0.5"),
    )
    ok, err = ctrl._submit_next_slice(
        position_id="FB-OPEN", is_opening=True, spec_l=spec_l3, spec_s=spec_s3,
        leg_l_bid=D("99.98"), leg_l_ask=D("100.00"), leg_l_mid=D("99.99"),
        leg_s_bid=D("100.082"), leg_s_ask=D("100.12"), leg_s_mid=D("100.101"),
        remaining_base=D("0.5"), sp_l=2.0, sp_s=3.8, now_s=t0,
    )
    assert ok is True and err is None
    active_mk = next(iter(ctrl._active_makers.values()))
    assert active_mk.limit_price == D("99.98")


def test_queue_preservation_on_unchanged_price_and_guards(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    rt = replace(plan.runtime, maker_requote_secs=15, maker_max_attempts=3, maker_requote_preserve_queue=True)
    led = CarryLedger(tmp_path / "pq.sqlite3", plan.fingerprint(), ledger_domain="paper")
    gw = PaperVenueGateway(fill_maker_immediately=False, use_realistic_bbo=True)
    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    for sp in (spec_l, spec_s):
        gw.register_spec(sp, D("100"))
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}
    quotes = {spec_l.instrument_id: (100.09, 100.11), spec_s.instrument_id: (99.99, 100.01)}
    mids = {spec_l.instrument_id: 100.10, spec_s.instrument_id: 100.00}
    gw.update_quote(spec_l.instrument_id, D("100.09"), D("100.11"))
    gw.update_quote(spec_s.instrument_id, D("99.99"), D("100.01"))

    t0 = 1_800_000_000
    _setup_open_pos(led, pid="PQ-CLOSE", opened_ts=t0 - 500)
    ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=rt, policy=plan.policy)
    ctrl.start_sliced_close("PQ-CLOSE", specs=specs, quotes=quotes, mids=mids, reason="carry_decay", now_s=t0)
    orig_coid = next(iter(ctrl._active_makers))

    # Attempt 1 & 2 timeouts with unchanged BBO -> preserved (same order ID, _slice_attempts -> 1 -> 2).
    assert ctrl.poll_active_orders(live_mids=mids, now_s=t0 + 15, live_quotes=quotes) == []
    assert orig_coid in ctrl._active_makers and ctrl._slice_attempts["PQ-CLOSE"] == 1
    assert ctrl.poll_active_orders(live_mids=mids, now_s=t0 + 30, live_quotes=quotes) == []
    assert orig_coid in ctrl._active_makers and ctrl._slice_attempts["PQ-CLOSE"] == 2

    # Attempt 3 (final attempt: (2 + 1) < 3 is False) -> cancels cleanly!
    timed_out = ctrl.poll_active_orders(live_mids=mids, now_s=t0 + 45, live_quotes=quotes)
    assert timed_out == [orig_coid]
    assert orig_coid not in ctrl._active_makers and ctrl._slice_attempts["PQ-CLOSE"] == 3

    # BBO drift immediately cancels instead of preserving.
    _setup_open_pos(led, pid="PQ-DRIFT", opened_ts=t0 - 500)
    ctrl.start_sliced_close("PQ-DRIFT", specs=specs, quotes=quotes, mids=mids, reason="carry_decay", now_s=t0 + 60)
    drift_coid = next(iter(ctrl._active_makers))
    moved_quotes = {spec_l.instrument_id: (100.08, 100.10), spec_s.instrument_id: (99.99, 100.01)}
    assert ctrl.poll_active_orders(live_mids=mids, now_s=t0 + 75, live_quotes=moved_quotes) == [drift_coid]

    # Phase mismatch guard refuses to preserve.
    _setup_open_pos(led, pid="PQ-PHASE", opened_ts=t0 - 500)
    ctrl.start_sliced_close("PQ-PHASE", specs=specs, quotes=quotes, mids=mids, reason="carry_decay", now_s=t0 + 90)
    phase_coid = next(iter(ctrl._active_makers))
    ctx_phase = ctrl._active_makers[phase_coid]
    assert ctrl._can_preserve_resting_maker(
        ctx_phase,
        pos_cur={"status": "OPEN", "close_reason": None},
        live_quotes=quotes,
        eff_max_attempts=3,
    ) is False
    ctrl._active_makers.pop(phase_coid)

    # Opening fast-taker gate breach cancels instead of preserving.
    pol_fast = replace(plan.policy, taker_fast_entry_basis_bps=D("20"))
    ctrl_open = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=rt, policy=pol_fast)
    led.create_position(
        position_id="PQ-OPEN", symbol="SOL", long_venue="HL", short_venue="OKX",
        iid_long=spec_l.instrument_id, iid_short=spec_s.instrument_id,
        opened_ts=t0 + 100, entry_l=100.00, entry_s=100.15, entry_basis_bps=15.0, target_base_qty=D("0.5"),
    )
    q_open = {spec_l.instrument_id: (99.99, 100.01), spec_s.instrument_id: (100.14, 100.16)}
    ok_o, _ = ctrl_open._submit_next_slice(
        position_id="PQ-OPEN", is_opening=True, spec_l=spec_l, spec_s=spec_s,
        leg_l_bid=D("99.99"), leg_l_ask=D("100.01"), leg_l_mid=D("100.00"),
        leg_s_bid=D("100.14"), leg_s_ask=D("100.16"), leg_s_mid=D("100.15"),
        remaining_base=D("0.5"), sp_l=2.0, sp_s=2.0, now_s=t0 + 100,
    )
    assert ok_o is True
    open_coid = next(iter(ctrl_open._active_makers))
    # Taker basis widens to 25 bps (>= 20 bps) while HL bid stays 99.99 -> must NOT preserve!
    q_fast = {spec_l.instrument_id: (99.99, 100.01), spec_s.instrument_id: (100.26, 100.28)}
    assert ctrl_open.poll_active_orders(live_mids=mids, now_s=t0 + 115, live_quotes=q_fast) == [open_coid]


def test_replay_208_features_sensitivity_and_cli(tmp_path: Path) -> None:
    # Build synthetic tape verifying:
    # 1) DEX b==a slow leg gets fused with prior/observed spread -> wide prior skips phantom entry, valid passes.
    # 2) conservative maker_fill_cross_bps & maker_min_rest_secs suppress premature touch fill while queue-preserve keeps rest credit.
    # 3) regular close patience & basis_harvest_maker_timeout_revert work in replay + per-phase metrics.
    tape_dir = tmp_path / "tape208"
    tape_dir.mkdir()
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    _write_gz(
        tape_dir / "slow_snapshots_20270115.jsonl.gz",
        [
            {"ts": t0, "legs": [
                # Degenerate DEX b == a = 100.0 without fast BBO -> fused with prior, skipped by Fix #2.
                _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 100.0, 100.0),
                _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.14, 100.16),
            ]},
            {"ts": t0 + 60, "legs": [
                # Slow at t0+60 after quote_stale_secs -> fused with observed spread, still skipped by Fix #2.
                _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 100.0, 100.0),
                _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.14, 100.16),
            ]},
            {"ts": t0 + 65, "legs": [
                # Real fresh fast BBOs exist at t0+65 -> opens cleanly.
                _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 100.0, 100.0),
                _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.14, 100.16),
            ]},
            {"ts": t0 + 240, "legs": [
                _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 100.0, 100.0),
                _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 0.0, 0.0, 100.14, 100.16),
            ]},
        ],
    )
    # Fast BBO ticks: populate observed_spreads at t0+0.6, then fresh BBOs before t0+65 open & t0+240 harvest.
    _write_gz(
        tape_dir / "fast_bbo_20270115.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.14, "a": 100.16, "m": 100.15},
            {"ts": t0 + 0.6, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t0 + 61.0, "iid": okx_iid, "b": 100.14, "a": 100.16, "m": 100.15},
            {"ts": t0 + 61.1, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t0 + 67.0, "iid": hl_iid, "b": 99.97, "a": 99.98, "m": 99.975},  # touch at 99.98 after 2s rest
            {"ts": t0 + 75.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},  # >2bps cross
            {"ts": t0 + 82.0, "iid": okx_iid, "b": 100.14, "a": 100.16, "m": 100.15},
            {"ts": t0 + 83.0, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t0 + 91.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            {"ts": t0 + 239.0, "iid": okx_iid, "b": 100.00, "a": 100.02, "m": 100.01},
            {"ts": t0 + 239.1, "iid": hl_iid, "b": 100.20, "a": 100.24, "m": 100.22},
            {"ts": t0 + 241.5, "iid": okx_iid, "b": 100.00, "a": 100.02, "m": 100.01},
            {"ts": t0 + 241.6, "iid": hl_iid, "b": 100.20, "a": 100.24, "m": 100.22},
            {"ts": t0 + 252.0, "iid": okx_iid, "b": 100.00, "a": 100.02, "m": 100.01},
            {"ts": t0 + 264.0, "iid": okx_iid, "b": 100.00, "a": 100.02, "m": 100.01},
            {"ts": t0 + 265.0, "iid": hl_iid, "b": 100.25, "a": 100.27, "m": 100.26},
            {"ts": t0 + 275.0, "iid": okx_iid, "b": 100.00, "a": 100.02, "m": 100.01},
            {"ts": t0 + 276.0, "iid": hl_iid, "b": 100.25, "a": 100.27, "m": 100.26},
        ],
    )

    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    # 1) Excessively wide DEX prior (> max_leg_spread_bps=25) prevents phantom entry.
    rep_blocked = replay_tape(
        tape_dir=tape_dir,
        plan=base_plan,
        policy_override=replace(base_plan.policy, dex_default_spread_bps=D("30.0"), max_leg_spread_bps=D("25")),
    )
    assert rep_blocked["diagnostics"]["dex_spread_prior_fused"] >= 1
    assert rep_blocked["summary"]["total_trades"] == 0

    # 2) Valid prior (6 bps) + regular close patience + queue preservation + conservative switches.
    pol_ok = replace(base_plan.policy, dex_default_spread_bps=D("6.0"), min_hold_h=1, basis_harvest_min_net_bps=D("5"))
    rt_ok = replace(
        base_plan.runtime,
        maker_requote_secs=15,
        maker_max_attempts=3,
        regular_close_maker_requote_secs=30,
        regular_close_maker_max_attempts=4,
        maker_requote_preserve_queue=True,
        basis_harvest_maker_timeout_revert=True,
    )
    rep_opt = replay_tape(tape_dir=tape_dir, plan=base_plan, policy_override=pol_ok, runtime_override=rt_ok)
    rep_cons = replay_tape(
        tape_dir=tape_dir,
        plan=base_plan,
        policy_override=pol_ok,
        runtime_override=rt_ok,
        maker_fill_cross_bps=D("2.0"),
        maker_min_rest_secs=6,
    )
    assert rep_opt["diagnostics"]["dex_spread_prior_fused"] >= 1
    assert rep_opt["diagnostics"]["dex_spread_observed_fused"] >= 1
    assert rep_opt["summary"]["maker_open_submitted"] >= 1
    assert rep_opt["summary"]["maker_close_submitted"] >= 1
    assert "taker_fee_share" in rep_opt["summary"]
    assert "maker_open_fill_rate" in rep_opt["summary"]
    assert "maker_close_fill_rate" in rep_opt["summary"]
    assert rep_cons["summary"]["maker_orders_filled"] <= rep_opt["summary"]["maker_orders_filled"]

    # 3) Dedicated timeout-revert tape: close maker rests without fill until regular_close_maker_max_attempts=2 -> reverts to OPEN.
    tape_rev = tmp_path / "tape_rev"
    tape_rev.mkdir()
    _write_gz(
        tape_rev / "slow_snapshots_20270115.jsonl.gz",
        [
            {"ts": t0, "legs": [
                _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 99.98, 100.02),
                _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.14, 100.16),
            ]},
            {"ts": t0 + 60, "legs": [
                _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 100.20, 100.24),
                _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.00, 100.02),
            ]},
        ],
    )
    _write_gz(
        tape_rev / "fast_bbo_20270115.jsonl.gz",
        [
            {"ts": t0 + 0.5, "iid": okx_iid, "b": 100.14, "a": 100.16, "m": 100.15},
            {"ts": t0 + 0.6, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            {"ts": t0 + 61.0, "iid": okx_iid, "b": 100.00, "a": 100.02, "m": 100.01},
            {"ts": t0 + 61.1, "iid": hl_iid, "b": 100.20, "a": 100.24, "m": 100.22},
            {"ts": t0 + 70.0, "iid": okx_iid, "b": 100.00, "a": 100.02, "m": 100.01},
            {"ts": t0 + 70.1, "iid": hl_iid, "b": 100.20, "a": 100.24, "m": 100.22},
            {"ts": t0 + 85.0, "iid": okx_iid, "b": 100.00, "a": 100.02, "m": 100.01},
            {"ts": t0 + 85.1, "iid": hl_iid, "b": 100.20, "a": 100.24, "m": 100.22},
        ],
    )
    rep_rev = replay_tape(
        tape_dir=tape_rev,
        plan=base_plan,
        policy_override=replace(base_plan.policy, min_hold_h=1, basis_harvest_min_net_bps=D("5")),
        runtime_override=replace(
            base_plan.runtime,
            quote_stale_secs=30,
            regular_close_maker_requote_secs=5,
            regular_close_maker_max_attempts=2,
            basis_harvest_maker_timeout_revert=True,
            maker_requote_preserve_queue=True,
        ),
        risk_override=replace(base_plan.risk, slice_usd=D("100")),
    )
    assert rep_rev["summary"]["basis_harvest_timeout_reverts"] >= 1
    assert rep_rev["summary"]["open_positions_count"] == 1

    # 3) CLI flags parsing & validation.
    out_json = tmp_path / "cli208.json"
    rc = replay_main(
        [
            "--tape-dir", str(tape_dir),
            "--config", str(REPO_ROOT / "config" / "carry-paper.toml"),
            "--dex-default-spread-bps", "6.0",
            "--regular-close-maker-requote-secs", "30",
            "--regular-close-maker-max-attempts", "8",
            "--maker-price-improve-ticks", "1",
            "--basis-harvest-maker-timeout-revert",
            "--maker-requote-preserve-queue",
            "--maker-fill-cross-bps", "1.0",
            "--maker-min-rest-secs", "5",
            "--json-out", str(out_json),
        ]
    )
    assert rc == 0
    cli_rep = json.loads(out_json.read_text(encoding="utf-8"))
    assert cli_rep["policy"]["dex_default_spread_bps"] == "6.0"
    assert cli_rep["diagnostics"]["dex_spread_prior_fused"] >= 1


def test_round1_fix1_no_phantom_fill_on_improved_unchanged_bbo(tmp_path: Path) -> None:
    # PaperVenueGateway must NOT fill an inside-spread improved order on identical unchanged BBO.
    gw = PaperVenueGateway(fill_maker_immediately=False, use_realistic_bbo=True)
    spec = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    gw.register_spec(spec, D("100.05"))
    gw.update_quote(spec.instrument_id, D("100.00"), D("100.10"))

    # Improved BUY at 100.01 (> submit bid 100.00)
    gw.submit_limit(
        client_order_id="mk-buy-1", venue="HL", instrument_id=spec.instrument_id,
        side="BUY", qty_contracts=D("1"), price=D("100.01"), post_only=True, ioc=False, reduce_only=False,
    )
    assert gw.update_quote(spec.instrument_id, D("100.00"), D("100.10")) == []
    assert gw.update_quote(spec.instrument_id, D("100.01"), D("100.10")) == []
    # Now that bid touched 100.01, dropping back < 100.01 fills.
    assert gw.update_quote(spec.instrument_id, D("100.00"), D("100.10")) == ["mk-buy-1"]

    # Sweeping below submit bid fills immediately even without touching 100.01 first.
    gw.update_quote(spec.instrument_id, D("100.00"), D("100.10"))
    gw.submit_limit(
        client_order_id="mk-buy-2", venue="HL", instrument_id=spec.instrument_id,
        side="BUY", qty_contracts=D("1"), price=D("100.01"), post_only=True, ioc=False, reduce_only=False,
    )
    assert gw.update_quote(spec.instrument_id, D("99.99"), D("100.09")) == ["mk-buy-2"]

    # Same invariant for improved SELL at 100.09 (< submit ask 100.10).
    gw.update_quote(spec.instrument_id, D("100.00"), D("100.10"))
    gw.submit_limit(
        client_order_id="mk-sell-1", venue="HL", instrument_id=spec.instrument_id,
        side="SELL", qty_contracts=D("1"), price=D("100.09"), post_only=True, ioc=False, reduce_only=False,
    )
    assert gw.update_quote(spec.instrument_id, D("100.00"), D("100.10")) == []
    assert gw.update_quote(spec.instrument_id, D("100.00"), D("100.09")) == []
    assert gw.update_quote(spec.instrument_id, D("100.00"), D("100.10")) == ["mk-sell-1"]

    # Replay must also NOT fill improved BUY (100.01) on repeated identical (100.00, 100.10) quotes.
    tape = tmp_path / "tape_fix1"
    tape.mkdir()
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    _write_gz(
        tape / "slow_snapshots_20270115.jsonl.gz",
        [{"ts": t0, "legs": [
            _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 100.00, 100.10),
            _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.20, 100.22),
        ]}],
    )
    _write_gz(
        tape / "fast_bbo_20270115.jsonl.gz",
        [
            {"ts": t0 - 1.0, "iid": okx_iid, "b": 100.20, "a": 100.22, "m": 100.21},
            {"ts": t0 - 0.9, "iid": hl_iid, "b": 100.00, "a": 100.10, "m": 100.05},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 100.00, "a": 100.10, "m": 100.05},
            {"ts": t0 + 2.0, "iid": hl_iid, "b": 100.00, "a": 100.10, "m": 100.05},
        ],
    )
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    rep = replay_tape(
        tape_dir=tape,
        plan=plan,
        policy_override=replace(plan.policy, taker_fast_entry_basis_bps=D("50")),
        risk_override=replace(plan.risk, slice_usd=D("100")),
        runtime_override=replace(plan.runtime, maker_price_improve_ticks=1),
    )
    assert rep["summary"]["maker_open_submitted"] == 1
    assert rep["summary"]["maker_open_filled"] == 0


def test_round1_fix2_replay_skips_synthetic_dex_open_without_fresh_bbo(tmp_path: Path) -> None:
    tape = tmp_path / "tape_fix2"
    tape.mkdir()
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    _write_gz(
        tape / "slow_snapshots_20270115.jsonl.gz",
        [{"ts": t0, "legs": [
            _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 100.0, 100.0),
            _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.14, 100.16),
        ]}],
    )
    # Only OKX fast BBO exists; HL only has slow b == a fused via prior.
    _write_gz(
        tape / "fast_bbo_20270115.jsonl.gz",
        [{"ts": t0 - 1.0, "iid": okx_iid, "b": 100.14, "a": 100.16, "m": 100.15}],
    )
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    rep = replay_tape(
        tape_dir=tape,
        plan=plan,
        policy_override=replace(plan.policy, dex_default_spread_bps=D("6.0")),
    )
    assert rep["diagnostics"]["dex_spread_prior_fused"] >= 1
    assert rep["summary"]["maker_open_submitted"] == 0
    assert rep["summary"]["open_positions_count"] == 0


def test_round1_fix3_queue_preservation_enforces_refreshed_oi_gates(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    rt = replace(plan.runtime, maker_requote_secs=15, maker_max_attempts=3, maker_requote_preserve_queue=True)
    led = CarryLedger(tmp_path / "fix3.sqlite3", plan.fingerprint(), ledger_domain="paper")
    gw = PaperVenueGateway(fill_maker_immediately=False, use_realistic_bbo=True)
    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    for sp in (spec_l, spec_s):
        gw.register_spec(sp, D("100"))
    quotes = {spec_l.instrument_id: (99.99, 100.01), spec_s.instrument_id: (100.14, 100.16)}
    mids = {spec_l.instrument_id: 100.00, spec_s.instrument_id: 100.15}
    gw.update_quote(spec_l.instrument_id, D("99.99"), D("100.01"))
    gw.update_quote(spec_s.instrument_id, D("100.14"), D("100.16"))

    t0 = 1_800_000_000
    ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=rt, policy=plan.policy)
    led.create_position(
        position_id="OI-PRES", symbol="SOL", long_venue="HL", short_venue="OKX",
        iid_long=spec_l.instrument_id, iid_short=spec_s.instrument_id,
        opened_ts=t0, entry_l=100.00, entry_s=100.15, entry_basis_bps=15.0, target_base_qty=D("0.5"),
    )
    snap_ok = {
        "SOL": {
            "HL": replace(_make_leg("HL", "SOL", bid=99.99, ask=100.01), at_oi_cap=False),
            "OKX": replace(_make_leg("OKX", "SOL", bid=100.14, ask=100.16), at_oi_cap=False),
        }
    }
    ctrl.set_latest_snapshot(snap_ok)
    ok, _ = ctrl._submit_next_slice(
        position_id="OI-PRES", is_opening=True, spec_l=spec_l, spec_s=spec_s,
        leg_l_bid=D("99.99"), leg_l_ask=D("100.01"), leg_l_mid=D("100.00"),
        leg_s_bid=D("100.14"), leg_s_ask=D("100.16"), leg_s_mid=D("100.15"),
        remaining_base=D("0.5"), sp_l=2.0, sp_s=2.0, now_s=t0,
    )
    assert ok is True
    coid = next(iter(ctrl._active_makers))

    snap_cap = {
        "SOL": {
            "HL": replace(_make_leg("HL", "SOL", bid=99.99, ask=100.01), at_oi_cap=True),
            "OKX": replace(_make_leg("OKX", "SOL", bid=100.14, ask=100.16), at_oi_cap=False),
        }
    }
    assert ctrl.poll_active_orders(live_mids=mids, now_s=t0 + 15, live_quotes=quotes, snapshot=snap_cap) == [coid]


def test_round1_fix4_improve_ticks_fallback_checks_entry_min_edge_cost_ratio(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    pol = replace(
        plan.policy,
        min_hold_h=6,
        min_entry_basis_bps=D("10"),
        min_exec_basis_bps=D("10"),
        taker_fast_entry_basis_bps=D("0"),
        entry_min_edge_cost_ratio=D("1.25"),
    )
    rt = replace(plan.runtime, maker_price_improve_ticks=1)
    led = CarryLedger(tmp_path / "fix4.sqlite3", plan.fingerprint(), ledger_domain="paper")
    gw = PaperVenueGateway(fill_maker_immediately=False, use_realistic_bbo=True)
    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    for sp in (spec_l, spec_s):
        gw.register_spec(sp, D("100"))
    gw.update_quote(spec_l.instrument_id, D("99.98"), D("100.01"))
    gw.update_quote(spec_s.instrument_id, D("100.125"), D("100.145"))
    t0 = 1_800_000_000

    snap = {
        "SOL": {
            "HL": replace(_make_leg("HL", "SOL", interval_h=1, next_settle_ts=t0 + HOUR, r8=0.0, r24=0.0, cur_rate=0.0, bid=99.98, ask=100.01, prev_1h=100.0), fetched_ts=t0),
            "OKX": replace(_make_leg("OKX", "SOL", interval_h=8, next_settle_ts=t0 + 6 * HOUR, r8=2.0, r24=2.0, cur_rate=2.0, bid=100.125, ask=100.145, prev_1h=100.135), fetched_ts=t0),
        }
    }
    cands = evaluate_entry_candidates(
        snap, open_symbols=set(), venue_notional_used={}, excluded_symbols=set(),
        policy=pol, risk=plan.risk, now_s=t0,
    )
    assert len(cands) == 1
    ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=rt, policy=pol)
    pid, err = ctrl.start_entry(cands[0], specs={spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}, now_s=t0)
    assert err is None and pid is not None
    # At 1 tick (99.99): exec_basis=13.49 >= 10, but edge/cost ratio = 25.49/21.0 = 1.214 < 1.25 -> falls back to 99.98!
    assert next(iter(ctrl._active_makers.values())).limit_price == D("99.98")

    # Replay path enforces the same fallback.
    tape = tmp_path / "tape_fix4"
    tape.mkdir()
    hl_iid, okx_iid = spec_l.instrument_id, spec_s.instrument_id
    _write_gz(
        tape / "slow_snapshots_20270115.jsonl.gz",
        [{"ts": t0, "legs": [
            _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 99.98, 100.01),
            _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 6 * HOUR, 2.0, 2.0, 100.125, 100.145),
        ]}],
    )
    _write_gz(
        tape / "fast_bbo_20270115.jsonl.gz",
        [
            {"ts": t0 - 1.0, "iid": hl_iid, "b": 99.98, "a": 100.01, "m": 99.995},
            {"ts": t0 - 0.9, "iid": okx_iid, "b": 100.125, "a": 100.145, "m": 100.135},
            # Touch 99.98 only -> if improved to 99.99 it would have filled at ask=99.99; fallback to 99.98 stays OPEN!
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.98, "a": 99.99, "m": 99.985},
        ],
    )
    rep = replay_tape(tape_dir=tape, plan=plan, policy_override=pol, runtime_override=rt)
    assert rep["summary"]["maker_open_submitted"] == 1
    assert rep["summary"]["maker_open_filled"] == 0


def test_round1_fix5_hl_5sigfig_tick_grid_and_replay_observed_ticks(tmp_path: Path) -> None:
    assert effective_price_tick("HL", D("0.01"), D("3000.5")) == D("0.1")
    assert effective_price_tick("OKX", D("0.01"), D("3000.5")) == D("0.01")

    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    led = CarryLedger(tmp_path / "fix5.sqlite3", plan.fingerprint(), ledger_domain="paper")
    gw = PaperVenueGateway(fill_maker_immediately=False, use_realistic_bbo=True)
    ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=replace(plan.runtime, maker_price_improve_ticks=1), policy=plan.policy)
    spec_hl = InstrumentSpec("ETH-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.01"), price_increment=D("0.01"))
    # Around 3000 on HL, effective step is 0.1 (5 sig figs), not 0.01.
    assert ctrl._anchored_maker_price(
        hedge_mid=D("3005.0"), maker_bid=D("3000.0"), maker_ask=D("3001.0"),
        side="BUY", spec_maker=spec_hl, is_opening=True, improve_ticks=1,
    ) == D("3000.1")
    # 0.1-wide HL book at 3000.0 / 3000.1 cannot step in without violating 5 sig figs -> stays 3000.0.
    assert ctrl._anchored_maker_price(
        hedge_mid=D("3005.0"), maker_bid=D("3000.0"), maker_ask=D("3000.1"),
        side="BUY", spec_maker=spec_hl, is_opening=True, improve_ticks=1,
    ) == D("3000.0")

    # Replay tracks finest observed tick per iid (so 100.01 history prevents jumping to 100.1 on round 100.0/100.1 quote).
    tape = tmp_path / "tape_fix5"
    tape.mkdir()
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    _write_gz(
        tape / "slow_snapshots_20270115.jsonl.gz",
        [{"ts": t0, "legs": [
            _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 100.0, 100.1),
            _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.19, 100.21),
        ]}],
    )
    _write_gz(
        tape / "fast_bbo_20270115.jsonl.gz",
        [
            {"ts": t0 - 2.0, "iid": hl_iid, "b": 99.99, "a": 100.09, "m": 100.04},  # teaches 0.01 tick
            {"ts": t0 - 1.0, "iid": okx_iid, "b": 100.19, "a": 100.21, "m": 100.20},
            {"ts": t0 - 0.5, "iid": hl_iid, "b": 100.0, "a": 100.1, "m": 100.05},  # trailing zeros
            # Drops ask to 100.01: fills ONLY if limit was 100.01 (not 100.10).
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 100.00, "a": 100.01, "m": 100.005},
        ],
    )
    rep = replay_tape(
        tape_dir=tape,
        plan=plan,
        policy_override=replace(plan.policy, taker_fast_entry_basis_bps=D("50")),
        risk_override=replace(plan.risk, slice_usd=D("100")),
        runtime_override=replace(plan.runtime, maker_price_improve_ticks=1),
    )
    assert rep["summary"]["maker_open_submitted"] == 1
    assert rep["summary"]["maker_open_filled"] == 1


def test_round1_fix6_runtime_recorder_preserves_raw_dex_legs(tmp_path: Path) -> None:
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(base_plan, state_path=tmp_path / "rt_rec.sqlite3", policy=replace(base_plan.policy, dex_default_spread_bps=D("6.0")))
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    rec_dir = tmp_path / "rec"
    recorder = CarryRecorder(rec_dir)
    captured: list[LegMarketInfo] = []
    orig_rec = recorder.record_slow_snapshot

    def _capture(*, ts_s: int, snapshot: dict, candidates: list, active_count: int, subscribed_count: int) -> bool:
        captured.append(snapshot["SOL"]["HL"])
        return orig_rec(
            ts_s=ts_s, snapshot=snapshot, candidates=candidates,
            active_count=active_count, subscribed_count=subscribed_count,
        )

    recorder.record_slow_snapshot = _capture  # type: ignore[method-assign]
    strat = _create_carry_strategy(plan, led, mode="paper", recorder=recorder)
    strat._specs_from_cache = lambda: {}  # type: ignore[method-assign]
    t0 = 1_800_000_000
    # Use a fixed poll_ts within freshness window via monkeypatch? Set fetched_ts=0 & poll_ts_s=None to use time.time().
    degen_hl = replace(_make_leg("HL", "SOL", bid=100.0, ask=100.0, r8=0.0, r24=0.0), fetched_ts=0)
    okx_leg = replace(_make_leg("OKX", "SOL", bid=100.14, ask=100.16, r8=2.0, r24=2.0), fetched_ts=0)
    strat._apply_slow_snapshot({"SOL": {"HL": degen_hl, "OKX": okx_leg}}, poll_ts_s=None)
    recorder.close()

    assert strat.snapshot["SOL"]["HL"].spread_bps == pytest.approx(6.0, rel=1e-6)
    assert len(captured) == 1
    assert captured[0].bid == 100.0 and captured[0].ask == 100.0


def test_round1_fix7_queue_preservation_recomputes_maker_venue(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    rt = replace(plan.runtime, maker_requote_secs=15, maker_max_attempts=3, maker_requote_preserve_queue=True)
    led = CarryLedger(tmp_path / "fix7.sqlite3", plan.fingerprint(), ledger_domain="paper")
    gw = PaperVenueGateway(fill_maker_immediately=False, use_realistic_bbo=True)
    spec_l = InstrumentSpec("SOLUSDT-LINEAR.BYBIT", "BYBIT", size_increment=D("0.1"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), price_increment=D("0.01"))
    for sp in (spec_l, spec_s):
        gw.register_spec(sp, D("100"))
    # Initially OKX has wider spread (10 bps) vs BYBIT (2 bps) -> OKX is chosen as Maker SELL at 100.20.
    quotes_init = {spec_l.instrument_id: (99.99, 100.01), spec_s.instrument_id: (100.10, 100.20)}
    mids = {spec_l.instrument_id: 100.00, spec_s.instrument_id: 100.15}
    gw.update_quote(spec_l.instrument_id, D("99.99"), D("100.01"))
    gw.update_quote(spec_s.instrument_id, D("100.10"), D("100.20"))

    t0 = 1_800_000_000
    ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=rt, policy=plan.policy)
    led.create_position(
        position_id="VENUE-FLIP", symbol="SOL", long_venue="BYBIT", short_venue="OKX",
        iid_long=spec_l.instrument_id, iid_short=spec_s.instrument_id,
        opened_ts=t0, entry_l=100.00, entry_s=100.15, entry_basis_bps=15.0, target_base_qty=D("0.5"),
    )
    ok, _ = ctrl._submit_next_slice(
        position_id="VENUE-FLIP", is_opening=True, spec_l=spec_l, spec_s=spec_s,
        leg_l_bid=D("99.99"), leg_l_ask=D("100.01"), leg_l_mid=D("100.00"),
        leg_s_bid=D("100.10"), leg_s_ask=D("100.20"), leg_s_mid=D("100.15"),
        remaining_base=D("0.5"), sp_l=2.0, sp_s=10.0, now_s=t0,
    )
    assert ok is True
    coid = next(iter(ctrl._active_makers))
    assert ctrl._active_makers[coid].maker_venue == "OKX"

    # Now BYBIT spread widens (99.90 / 100.10 = 20 bps > OKX 10 bps) while OKX quotes stay identical -> must cancel!
    quotes_flipped = {spec_l.instrument_id: (99.90, 100.10), spec_s.instrument_id: (100.10, 100.20)}
    assert ctrl.poll_active_orders(live_mids=mids, now_s=t0 + 15, live_quotes=quotes_flipped) == [coid]


def test_round1_fix8_replay_fee_breakdown_reconciles_with_closed_trades(tmp_path: Path) -> None:
    tape = tmp_path / "tape_fix8"
    tape.mkdir()
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    _write_gz(
        tape / "slow_snapshots_20270115.jsonl.gz",
        [{"ts": t0, "legs": [
            _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 99.98, 100.02),
            _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.14, 100.16),
        ]}],
    )
    _write_gz(
        tape / "fast_bbo_20270115.jsonl.gz",
        [
            {"ts": t0 - 1.0, "iid": okx_iid, "b": 100.14, "a": 100.16, "m": 100.15},
            {"ts": t0 - 0.9, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            # Cross open maker so open position incurs maker + taker fees, but never closes before EOF.
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
        ],
    )
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    rep = replay_tape(tape_dir=tape, plan=plan)
    s = rep["summary"]
    assert s["total_trades"] == 0
    assert s["open_positions_count"] == 1
    assert s["fee_usd"] == "0.0000"
    assert s["maker_fee_usd"] == "0.0000"
    assert s["taker_fee_usd"] == "0.0000"
    assert s["taker_fee_share"] == 0.0
    assert D(s["all_fills_maker_fee_usd"]) > D("0")
    assert D(s["all_fills_taker_fee_usd"]) > D("0")
    assert s["all_fills_taker_fee_share"] > 0.0

    # Mixed closed trade + unclosed trade: summary maker/taker fees match closed fee_usd only.
    tape_mix = tmp_path / "tape_fix8_mix"
    tape_mix.mkdir()
    _write_gz(
        tape_mix / "slow_snapshots_20270115.jsonl.gz",
        [
            {"ts": t0, "legs": [
                _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 99.98, 100.02),
                _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.14, 100.16),
            ]},
            {"ts": t0 + 3700, "legs": [
                _tape_leg("SOL", "HL", hl_iid, 1, t0 + 2 * HOUR, 0.0, 0.0, 100.20, 100.24),
                _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 4 * HOUR, 0.0, 0.0, 100.00, 100.02),
            ]},
            {"ts": t0 + 3800, "legs": [
                _tape_leg("ETH", "HL", "ETH-USD-PERP.HYPERLIQUID", 1, t0 + 2 * HOUR, 0.0, 0.0, 99.98, 100.02),
                _tape_leg("ETH", "OKX", "ETH-USDT-SWAP.OKX", 8, t0 + 4 * HOUR, 2.0, 2.0, 100.14, 100.16),
            ]},
        ],
    )
    eth_hl, eth_okx = "ETH-USD-PERP.HYPERLIQUID", "ETH-USDT-SWAP.OKX"
    _write_gz(
        tape_mix / "fast_bbo_20270115.jsonl.gz",
        [
            {"ts": t0 - 1.0, "iid": okx_iid, "b": 100.14, "a": 100.16, "m": 100.15},
            {"ts": t0 - 0.9, "iid": hl_iid, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t0 + 1.0, "iid": hl_iid, "b": 99.94, "a": 99.96, "m": 99.95},
            {"ts": t0 + 3699.0, "iid": okx_iid, "b": 100.00, "a": 100.02, "m": 100.01},
            {"ts": t0 + 3699.1, "iid": hl_iid, "b": 100.20, "a": 100.24, "m": 100.22},
            {"ts": t0 + 3701.0, "iid": hl_iid, "b": 100.25, "a": 100.27, "m": 100.26},
            {"ts": t0 + 3799.0, "iid": eth_hl, "b": 99.98, "a": 100.02, "m": 100.00},
            {"ts": t0 + 3799.1, "iid": eth_okx, "b": 100.14, "a": 100.16, "m": 100.15},
            {"ts": t0 + 3801.0, "iid": eth_hl, "b": 99.94, "a": 99.96, "m": 99.95},
        ],
    )
    rep_mix = replay_tape(
        tape_dir=tape_mix,
        plan=plan,
        policy_override=replace(plan.policy, min_hold_h=1, basis_harvest_min_net_bps=D("0")),
        risk_override=replace(plan.risk, slice_usd=D("120")),
    )
    sm = rep_mix["summary"]
    assert sm["total_trades"] == 1
    assert sm["open_positions_count"] == 1
    assert abs((D(sm["maker_fee_usd"]) + D(sm["taker_fee_usd"])) - D(sm["fee_usd"])) <= D("0.0002")
    assert (D(sm["all_fills_maker_fee_usd"]) + D(sm["all_fills_taker_fee_usd"])) > D(sm["fee_usd"])


def test_round2_fix1_degenerate_dex_slow_requires_fresh_bbo_regardless_of_prior(tmp_path: Path) -> None:
    tape = tmp_path / "tape_r2_fix1"
    tape.mkdir()
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    _write_gz(
        tape / "slow_snapshots_20270115.jsonl.gz",
        [{"ts": t0, "legs": [
            _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 100.00, 100.00),
            _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.25, 100.27),
        ]}],
    )
    # Only OKX has fresh fast BBO (exceeding taker_fast_entry_basis_bps=20); HL has no fast BBO.
    _write_gz(
        tape / "fast_bbo_20270115.jsonl.gz",
        [{"ts": t0 - 1.0, "iid": okx_iid, "b": 100.25, "a": 100.27, "m": 100.26}],
    )
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    for prior in (D("0"), D("0.0001"), D("6.0")):
        rep = replay_tape(
            tape_dir=tape,
            plan=plan,
            policy_override=replace(plan.policy, dex_default_spread_bps=prior),
        )
        assert rep["diagnostics"]["candidates_passed"] == 1
        assert rep["summary"]["maker_orders_submitted"] == 0
        assert rep["summary"]["taker_orders_submitted"] == 0
        assert rep["summary"]["open_positions_count"] == 0


def test_round2_fix2_hl_direction_aware_decade_and_integer_stepping(tmp_path: Path) -> None:
    assert effective_price_tick("HL", D("1"), D("123456")) == D("1")
    assert effective_price_tick("HL", D("0.01"), D("999.98")) == D("0.01")
    assert effective_price_tick("HL", D("0.01"), D("1000.00")) == D("0.1")

    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    led = CarryLedger(tmp_path / "r2_fix2.sqlite3", plan.fingerprint(), ledger_domain="paper")
    gw = PaperVenueGateway(fill_maker_immediately=False, use_realistic_bbo=True)
    ctrl = CarryExecutionController(
        ledger=led, gateway=gw, risk=plan.risk, runtime=replace(plan.runtime, maker_price_improve_ticks=1), policy=plan.policy
    )
    spec_eth = InstrumentSpec("ETH-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.01"), price_increment=D("0.01"))
    spec_btc = InstrumentSpec("BTC-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.001"), price_increment=D("1"))

    # 1) ETH 999.98 / 1000.00 (decade boundary): both closing BUY and SELL step passively to 999.99, never away from book.
    for side in ("BUY", "SELL"):
        px_ctrl = ctrl._anchored_maker_price(
            hedge_mid=D("1000.00"), maker_bid=D("999.98"), maker_ask=D("1000.00"),
            side=side, spec_maker=spec_eth, is_opening=False, improve_ticks=1,
        )
        px_rep = _anchored_maker_px(
            1000.00, 999.98, 1000.00, side,
            is_opening=False, improve_ticks=1, venue="HL", observed_tick=D("0.01"),
        )
        assert px_ctrl == D("999.99")
        assert px_rep == D("999.99")

    # 2) Multi-tick step across decade boundary 999.99 -> 1000.00 -> 1000.1 on 999.99 / 1000.50.
    assert ctrl._anchored_maker_price(
        hedge_mid=D("1005.0"), maker_bid=D("999.99"), maker_ask=D("1000.50"),
        side="BUY", spec_maker=spec_eth, is_opening=False, improve_ticks=2,
    ) == D("1000.1")
    assert _anchored_maker_px(
        1005.0, 999.99, 1000.50, "BUY",
        is_opening=False, improve_ticks=2, venue="HL", observed_tick=D("0.01"),
    ) == D("1000.1")

    # 3) BTC >= 100,000 integer prices: 123456 / 123457 stays at BBO; 123456 / 123459 steps 1 integer tick inward.
    for b, a, side, exp in (
        ("123456", "123457", "BUY", D("123456")),
        ("123456", "123457", "SELL", D("123457")),
        ("123456", "123459", "BUY", D("123457")),
        ("123456", "123459", "SELL", D("123458")),
    ):
        px_c = ctrl._anchored_maker_price(
            hedge_mid=D(a), maker_bid=D(b), maker_ask=D(a),
            side=side, spec_maker=spec_btc, is_opening=False, improve_ticks=1,
        )
        px_r = _anchored_maker_px(
            float(a), float(b), float(a), side,
            is_opening=False, improve_ticks=1, venue="HL", observed_tick=D("1"),
        )
        assert px_c == exp
        assert px_r == exp


def test_round3_fix1_rejected_slow_quote_cannot_satisfy_fast_bbo_check(tmp_path: Path) -> None:
    tape = tmp_path / "tape_r3_fix1"
    tape.mkdir()
    t0 = 1_800_050_400
    hl_iid, okx_iid = "SOL-USD-PERP.HYPERLIQUID", "SOL-USDT-SWAP.OKX"
    # t0: non-degenerate HL passes signal filter (mid_basis=58.8 <= 60), but maker_ioc exec_basis (62.8 > 60) aborts slice.
    # t0+10 (< quote_stale_secs=15s): locked HL slow (100.00/100.00) with NO HL fast BBO must NOT reuse t0 cache.
    _write_gz(
        tape / "slow_snapshots_20270115.jsonl.gz",
        [
            {"ts": t0, "legs": [
                _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 99.95, 100.05),
                _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.58, 100.60),
            ]},
            {"ts": t0 + 10, "legs": [
                _tape_leg("SOL", "HL", hl_iid, 1, t0 + HOUR, 0.0, 0.0, 100.00, 100.00),
                _tape_leg("SOL", "OKX", okx_iid, 8, t0 + 2 * HOUR, 2.0, 2.0, 100.25, 100.27),
            ]},
        ],
    )
    _write_gz(
        tape / "fast_bbo_20270115.jsonl.gz",
        [{"ts": t0 + 9.5, "iid": okx_iid, "b": 100.25, "a": 100.27, "m": 100.26}],
    )
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    for prior in (D("0"), D("6.0")):
        rep = replay_tape(
            tape_dir=tape,
            plan=plan,
            policy_override=replace(plan.policy, dex_default_spread_bps=prior),
            runtime_override=replace(plan.runtime, slow_poll_secs=10),
            execution_mode="maker_ioc",
        )
        assert rep["summary"]["aborted_entries"] == 1
        assert rep["summary"]["maker_orders_submitted"] == 0
        assert rep["summary"]["taker_orders_submitted"] == 0
        assert rep["summary"]["open_positions_count"] == 0
