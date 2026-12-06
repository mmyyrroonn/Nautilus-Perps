"""Offline unit tests for src/hip3_arb (wire, limits, config, engine, recovery, ledger, CLI)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

from eth_account import Account
from eth_utils import keccak
import pytest

from src.hip3_arb import cli
from src.hip3_arb.config import Hip3ArbConfigError, load_hip3_arb_plan
from src.hip3_arb.engine import (
    AssetCtx,
    BboQuote,
    EntryDecision,
    Hip3ArbRuntime,
    PairMeta,
    RestingAloOrder,
    build_pair_order_wires,
    compute_alo_exit_quote,
    compute_net_funding_bps_h,
    evaluate_entry,
    evaluate_exit,
    reconcile_positions,
    session_entry_threshold,
)
from src.hip3_arb.hl_wire import (
    ALO_CLOID_PREFIX,
    BulkOrderOutcome,
    CancelOutcome,
    LegFillResult,
    UserRateLimit,
    build_cancel_action,
    build_cancel_by_cloid_action,
    build_order_action,
    build_order_wire,
    build_update_leverage_action,
    compute_common_qty,
    format_hl_px,
    format_hl_sz,
    is_alo_cloid,
    make_alo_cloid,
    mp_pack,
    parse_cancel_status,
    parse_leg_status,
    parse_user_rate_limit,
    sign_l1_action,
    tick_size_for_px,
)
from src.hip3_arb.ledger import Hip3ArbLedger, LedgerOwnershipError, PositionRecord, utc_day_from_ms
from src.hip3_arb.limits import LimitValidationError, clamp_limits

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_PK = "0x" + "11" * 32


def _make_pair(pair: str = "ANTH_SHARE", group: str = "para") -> PairMeta:
    tc = "para:ANTH" if pair == "ANTH_SHARE" else f"{group}:{pair}"
    xc = "xyz:ANT" if pair == "ANTH_SHARE" else f"xyz:{pair}"
    return PairMeta(
        pair=pair,
        group=group,
        thin_coin=tc,
        xyz_coin=xc,
        thin_asset=180031,
        xyz_asset=110138,
        thin_sz_dec=2,
        xyz_sz_dec=2,
        thin_only_isolated=True,
        xyz_only_isolated=False,
    )


def _live_plan(tmp_path: Path):
    cfg = REPO_ROOT / "config" / "hip3-arb-500-live.toml"
    plan = load_hip3_arb_plan(cfg)
    # Redirect state/log paths to pytest tmp_path via modified config copy
    raw = cfg.read_text(encoding="utf-8")
    raw = raw.replace('state_path = "reports/hip3_arb/live_500.sqlite3"', f'state_path = "{tmp_path / "live.sqlite3"}"')
    raw = raw.replace('log_dir = "reports/hip3_arb"', f'log_dir = "{tmp_path / "logs"}"')
    p = tmp_path / "cfg.toml"
    p.write_text(raw, encoding="utf-8")
    return load_hip3_arb_plan(p)


def test_mp_pack_and_sign_order_and_update_leverage():
    # Bool must not serialize as int; dict insertion order preserved
    packed = mp_pack({"a": True, "b": 1, "c": None, "d": ["x", 256]})
    assert packed.startswith(b"\x84\xa1a\xc3\xa1b\x01\xa1c\xc0\xa1d\x92\xa1x\xcd\x01\x00")

    acct = Account.from_key(TEST_PK)
    w = build_order_wire(180031, True, "120.5", "0.2", False, "Ioc")
    act = build_order_action([w])
    sig = sign_l1_action(acct, act, 1796310000000)
    assert list(act.keys()) == ["type", "orders", "grouping"]
    assert list(w.keys()) == ["a", "b", "p", "s", "r", "t"]
    assert sig["r"].startswith("0x") and len(sig["r"]) == 66
    assert sig["s"].startswith("0x") and len(sig["s"]) == 66
    assert sig["v"] in (27, 28)

    lev_act = build_update_leverage_action(180031, is_cross=False, leverage=3)
    assert list(lev_act.keys()) == ["type", "asset", "isCross", "leverage"]
    lev_sig = sign_l1_action(acct, lev_act, 1796310000001)
    assert len(keccak(mp_pack(lev_act))) == 32
    assert lev_sig["v"] in (27, 28)


def test_hl_price_and_qty_formatting():
    # Significant figures <= 5 and max(0, 6 - szDecimals)
    assert format_hl_px(Decimal("122.6512"), sz_decimals=2, round_up=True) == "122.66"
    assert format_hl_px(Decimal("122.6599"), sz_decimals=2, round_up=False) == "122.65"
    # Never strip integer zeros of '1000' -> must remain '1000'
    assert format_hl_px(Decimal("1000.04"), sz_decimals=2, round_up=False) == "1000"
    assert format_hl_px(Decimal("12345.67"), sz_decimals=2, round_up=True) == "12346"
    assert format_hl_px(Decimal("16.7719"), sz_decimals=2, round_up=False) == "16.771"
    # Fractional limit with szDecimals=4 -> max 2 decimals
    assert format_hl_px(Decimal("9.12345"), sz_decimals=4, round_up=True) == "9.13"

    assert format_hl_sz(Decimal("0.2000"), 3) == "0.2"
    assert format_hl_sz(Decimal("12.349"), 2) == "12.34"

    # Common qty uses min(thin_sz_dec, xyz_sz_dec) and caps by thin L1 depth
    q = compute_common_qty(
        clip_usd=Decimal("25"),
        thin_px=Decimal("100"),
        xyz_px=Decimal("100"),
        thin_sz_dec=3,
        xyz_sz_dec=2,
        thin_l1_sz=Decimal("0.21"),
        max_l1_fraction=Decimal("0.8"),  # 0.168 -> quantized to 0.01 = 0.16 ($16 >= $11)
    )
    assert q == Decimal("0.16")

    # Depth too shallow (< $11 notional) -> None
    assert (
        compute_common_qty(
            clip_usd=Decimal("25"),
            thin_px=Decimal("100"),
            xyz_px=Decimal("100"),
            thin_sz_dec=2,
            xyz_sz_dec=2,
            thin_l1_sz=Decimal("0.10"),
            max_l1_fraction=Decimal("0.8"),  # $8 < $11
        )
        is None
    )


def test_limits_clamping_and_config_blacklist(tmp_path: Path):
    plan = load_hip3_arb_plan(REPO_ROOT / "config" / "hip3-arb-500-live.toml")
    paper_plan = load_hip3_arb_plan(REPO_ROOT / "config" / "hip3-arb-paper.toml")
    assert plan.mode == "live"
    assert paper_plan.mode == "paper"
    assert plan.limits.clip_notional_usd == Decimal("45")
    assert plan.limits.max_pair_notional_usd == Decimal("135")
    assert plan.limits.max_gross_notional_usd == Decimal("900")
    assert plan.limits.max_unhedged_usd == Decimal("55")
    assert plan.limits.max_concurrent_pairs == 8
    assert plan.limits.max_daily_loss_usd == Decimal("5")
    assert plan.limits.max_rolling_loss_usd == Decimal("2.0")
    assert plan.policy.rolling_loss_window_mins == 15
    assert plan.policy.bulk_entry_edge_bps == Decimal("15.0")
    assert plan.policy.bulk_lead_lag_edge_bps == Decimal("13.5")
    assert plan.policy.bulk_min_l1_mult == Decimal("2.0")
    assert plan.policy.bulk_min_locked_edge_bps == Decimal("8.0")
    assert plan.policy.bulk_unwind_cooldown_secs == 60
    assert plan.policy.bulk_fallback_serial_secs == 600
    assert plan.policy.alo_exit_enabled is True
    assert plan.policy.maker_fee_bps_per_leg == Decimal("0.30")
    assert plan.policy.alo_exit_edge_bps == Decimal("1.5")
    assert plan.policy.alo_late_exit_edge_bps == Decimal("-0.5")
    assert plan.policy.alo_decay_hold_mins == 30
    assert plan.policy.alo_max_touch_lag_bps == Decimal("8.0")
    assert plan.policy.alo_safety_buffer_bps == Decimal("1.5")
    assert plan.policy.alo_reprice_threshold_bps == Decimal("5.0")
    assert plan.policy.alo_min_reprice_ms == 15000
    assert plan.policy.alo_pullback_cooldown_ms == 10000
    assert plan.policy.alo_max_places_per_cycle == 60
    assert plan.policy.min_rate_limit_headroom == 2000
    assert plan.policy.high_edge_entry_bps == Decimal("14.0")
    assert plan.policy.high_edge_close_cost_bps == Decimal("2.5")
    assert plan.para_pairs == ("ANTH_SHARE", "NET", "IREN", "TTWO", "AVGO", "AAOI", "CRWD", "SMH")
    assert plan.clip_for_pair("TTWO") == Decimal("30")
    assert plan.clip_for_pair("ANTH_SHARE") == Decimal("45")
    assert plan.clip_for_pair("SMH") == Decimal("45")

    # Attempt to loosen every limit above hard bounds -> strictly clamped
    clamped = clamp_limits(
        clip_notional_usd="999",
        max_pair_notional_usd="999",
        max_gross_notional_usd="99999",
        max_concurrent_pairs=50,
        max_unhedged_usd="500",
        max_daily_loss_usd="500",
        max_rolling_loss_usd="500",
        max_consecutive_unhedged=20,
        min_entry_edge_bps="2.0",
        max_oracle_divergence_bps="100.0",
        min_net_funding_bps_h="-5.0",
        thin_ioc_slippage_bps="99.0",
        xyz_ioc_slippage_bps="99.0",
        max_hold_hours=200,
        target_isolated_leverage=20,
        min_start_usdc="10",
    )
    assert clamped.clip_notional_usd == Decimal("50")
    assert clamped.max_pair_notional_usd == Decimal("150")
    assert clamped.max_gross_notional_usd == Decimal("1000")
    assert clamped.max_concurrent_pairs == 8
    assert clamped.max_daily_loss_usd == Decimal("25")
    assert clamped.max_rolling_loss_usd == Decimal("25")
    assert clamped.min_entry_edge_bps == Decimal("8.0")
    assert clamped.min_net_funding_bps_h == Decimal("-1.0")
    assert clamped.target_isolated_leverage == 5
    assert clamped.min_start_usdc == Decimal("100")

    # Blacklisted pair or io:ANTH must be rejected
    base_txt = (REPO_ROOT / "config" / "hip3-arb-500-live.toml").read_text(encoding="utf-8")
    for bad_replacement in ('"SKHX"', '"UNITREE"', '"SOXL"', '"NVDA"'):
        p = tmp_path / "bad_pair.toml"
        p.write_text(base_txt.replace('"TTWO"', bad_replacement), encoding="utf-8")
        with pytest.raises(LimitValidationError):
            load_hip3_arb_plan(p)

    p_anth = tmp_path / "bad_io_anth.toml"
    p_anth.write_text(base_txt.replace("io_pairs = []", 'io_pairs = ["ANTH"]'), encoding="utf-8")
    with pytest.raises(LimitValidationError, match="io:ANTH"):
        load_hip3_arb_plan(p_anth)

    p_unknown = tmp_path / "unknown_key.toml"
    p_unknown.write_text(base_txt + "\nunknown_extra = 1\n", encoding="utf-8")
    with pytest.raises(Hip3ArbConfigError):
        load_hip3_arb_plan(p_unknown)


def test_session_funding_oracle_entry_and_exit_rules(tmp_path: Path):
    plan = _live_plan(tmp_path)
    pm_para = _make_pair("ANTH_SHARE", "para")
    pm_io = _make_pair("SNDK", "io")

    # EST 09:30 weekday = 14:30 UTC (Dec 3 2026 is Thursday) -> RTH 12.5 bps
    req, is_wk = session_entry_threshold(datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc), plan, "para")
    assert (req, is_wk) == (Decimal("12.5"), False)
    # EST 03:00 weekday = 08:00 UTC -> offhours 13.5 bps
    req, is_wk = session_entry_threshold(datetime(2026, 12, 3, 8, 0, tzinfo=timezone.utc), plan, "para")
    assert (req, is_wk) == (Decimal("13.5"), False)
    # CST Sunday 12:00 = 04:00 UTC (Dec 6 2026 is Sunday) -> weekend 15 bps (para) / max(15, io_min=16)=16 bps (io)
    assert session_entry_threshold(datetime(2026, 12, 6, 4, 0, tzinfo=timezone.utc), plan, "para") == (Decimal("15.0"), True)
    assert session_entry_threshold(datetime(2026, 12, 6, 4, 0, tzinfo=timezone.utc), plan, "io") == (Decimal("16.0"), True)

    # Funding sign: buy_thin (long thin, short xyz) earns xyz - thin
    assert compute_net_funding_bps_h("buy_thin", Decimal("-0.0001"), Decimal("0.0001")) == Decimal("2.0000")
    assert compute_net_funding_bps_h("sell_thin", Decimal("0.0001"), Decimal("-0.0001")) == Decimal("2.0000")

    now_ms = 1796310000000
    now_utc = datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc)  # 09:30 EST (RTH threshold 12.5 bps)
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        daily = ledger.get_or_init_daily("2026-12-03")
        # Construct +13 bps buy_thin quote: thin ask=100.00, xyz bid=100.13 ($45 clip -> 0.44)
        tq = BboQuote("para:ANTH", now_ms, now_ms, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2"))
        xq = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.13"), Decimal("5"), Decimal("100.14"), Decimal("5"))
        tc = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), now_ms)
        xc = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), now_ms)

        dec = evaluate_entry(
            pair_meta=pm_para,
            thin_quote=tq,
            xyz_quote=xq,
            thin_ctx=tc,
            xyz_ctx=xc,
            xyz_prev_mid_1s=None,
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert dec.approved and dec.direction == "buy_thin" and dec.qty == Decimal("0.44")

        # Verify $45 live clip against realistic $110 para:ANTH L1 (0.866 @ 127.00) still qualifies for 2.0x OPEN_BULK
        tq_anth = BboQuote("para:ANTH", now_ms, now_ms, Decimal("126.90"), Decimal("0.866"), Decimal("127.00"), Decimal("0.866"))
        xq_anth = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("127.20"), Decimal("5"), Decimal("127.22"), Decimal("5"))
        tc_anth = AssetCtx("para:ANTH", Decimal("127.0"), Decimal("127.0"), Decimal("0.00001"), now_ms)
        xc_anth = AssetCtx("xyz:ANT", Decimal("127.0"), Decimal("127.0"), Decimal("0.00002"), now_ms)
        dec_anth = evaluate_entry(
            pair_meta=pm_para,
            thin_quote=tq_anth,
            xyz_quote=xq_anth,
            thin_ctx=tc_anth,
            xyz_ctx=xc_anth,
            xyz_prev_mid_1s=None,
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert dec_anth.approved and dec_anth.qty == Decimal("0.35") and dec_anth.use_bulk is True

        # 3 lots of 0.35 @ 127 ($133.35 <= $135) fit inside max_pair_notional_usd; 4th lot blocked
        two_lots = [
            PositionRecord(
                id=i, pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="buy_thin", qty=Decimal("0.35"), thin_qty=Decimal("0.35"), xyz_qty=Decimal("0.35"),
                thin_entry_px=Decimal("127.00"), xyz_entry_px=Decimal("127.20"), entry_edge_bps=Decimal("15.7"),
                opened_ms=now_ms - 60_000, neg_funding_since_ms=None, thin_exit_px=None, xyz_exit_px=None,
                exit_edge_bps=None, closed_ms=None, realized_pnl_usd=None, est_fee_usd=None, status="OPEN", close_reason=None,
            )
            for i in (1, 2)
        ]
        dec_3rd = evaluate_entry(
            pair_meta=pm_para, thin_quote=tq_anth, xyz_quote=xq_anth, thin_ctx=tc_anth, xyz_ctx=xc_anth,
            xyz_prev_mid_1s=None, now_ms=now_ms, now_utc=now_utc, plan=plan, daily_state=daily,
            open_positions=two_lots, last_pair_action_ms=None,
        )
        assert dec_3rd.approved and dec_3rd.qty == Decimal("0.35")
        three_lots = two_lots + [
            PositionRecord(
                id=3, pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="buy_thin", qty=Decimal("0.35"), thin_qty=Decimal("0.35"), xyz_qty=Decimal("0.35"),
                thin_entry_px=Decimal("127.00"), xyz_entry_px=Decimal("127.20"), entry_edge_bps=Decimal("15.7"),
                opened_ms=now_ms - 30_000, neg_funding_since_ms=None, thin_exit_px=None, xyz_exit_px=None,
                exit_edge_bps=None, closed_ms=None, realized_pnl_usd=None, est_fee_usd=None, status="OPEN", close_reason=None,
            )
        ]
        dec_4th = evaluate_entry(
            pair_meta=pm_para, thin_quote=tq_anth, xyz_quote=xq_anth, thin_ctx=tc_anth, xyz_ctx=xc_anth,
            xyz_prev_mid_1s=None, now_ms=now_ms, now_utc=now_utc, plan=plan, daily_state=daily,
            open_positions=three_lots, last_pair_action_ms=None,
        )
        assert (not dec_4th.approved) and dec_4th.reason == "max_pair_notional"

        # $900 two-leg gross boundary: $810 existing (9 lots across NET+IREN+AVGO) + $90 ($45*2) <= $900 admits; >$810 rejects
        paper_plan_chk = load_hip3_arb_plan(REPO_ROOT / "config" / "hip3-arb-paper.toml")
        pair_cycle = ("NET", "IREN", "AVGO")
        gross_810_lots = [
            PositionRecord(
                id=10 + i,
                pair=pair_cycle[i // 3],
                group_name="para",
                thin_coin=f"para:{pair_cycle[i // 3]}",
                xyz_coin=f"xyz:{pair_cycle[i // 3]}",
                direction="buy_thin",
                qty=Decimal("0.45"),
                thin_qty=Decimal("0.45"),
                xyz_qty=Decimal("0.45"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.00"),
                entry_edge_bps=Decimal("15.0"),
                opened_ms=now_ms - 60_000,
                neg_funding_since_ms=None,
                thin_exit_px=None,
                xyz_exit_px=None,
                exit_edge_bps=None,
                closed_ms=None,
                realized_pnl_usd=None,
                est_fee_usd=None,
                status="OPEN",
                close_reason=None,
            )
            for i in range(9)
        ]
        gross_over_lots = gross_810_lots[:-1] + [
            PositionRecord(
                id=18,
                pair="AVGO",
                group_name="para",
                thin_coin="para:AVGO",
                xyz_coin="xyz:AVGO",
                direction="buy_thin",
                qty=Decimal("0.45"),
                thin_qty=Decimal("0.45"),
                xyz_qty=Decimal("0.45"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.10"),
                entry_edge_bps=Decimal("15.0"),
                opened_ms=now_ms - 60_000,
                neg_funding_since_ms=None,
                thin_exit_px=None,
                xyz_exit_px=None,
                exit_edge_bps=None,
                closed_ms=None,
                realized_pnl_usd=None,
                est_fee_usd=None,
                status="OPEN",
                close_reason=None,
            )
        ]
        for chk_plan in (plan, paper_plan_chk):
            dec_gross_ok = evaluate_entry(
                pair_meta=pm_para, thin_quote=tq_anth, xyz_quote=xq_anth, thin_ctx=tc_anth, xyz_ctx=xc_anth,
                xyz_prev_mid_1s=None, now_ms=now_ms, now_utc=now_utc, plan=chk_plan, daily_state=daily,
                open_positions=gross_810_lots, last_pair_action_ms=None,
            )
            assert dec_gross_ok.approved and dec_gross_ok.qty == Decimal("0.35")
            dec_gross_over = evaluate_entry(
                pair_meta=pm_para, thin_quote=tq_anth, xyz_quote=xq_anth, thin_ctx=tc_anth, xyz_ctx=xc_anth,
                xyz_prev_mid_1s=None, now_ms=now_ms, now_utc=now_utc, plan=chk_plan, daily_state=daily,
                open_positions=gross_over_lots, last_pair_action_ms=None,
            )
            assert (not dec_gross_over.approved) and dec_gross_over.reason == "max_gross_notional"

        # Oracle divergence > 15 bps blocks entry
        tc_bad = AssetCtx("para:ANTH", Decimal("100.20"), Decimal("100.20"), Decimal("0"), now_ms)
        assert (
            evaluate_entry(
                pair_meta=pm_para,
                thin_quote=tq,
                xyz_quote=xq,
                thin_ctx=tc_bad,
                xyz_ctx=xc,
                xyz_prev_mid_1s=None,
                now_ms=now_ms,
                now_utc=now_utc,
                plan=plan,
                daily_state=daily,
                open_positions=[],
                last_pair_action_ms=None,
            ).reason
            == "oracle_divergence"
        )

        # Negative funding < -0.5 bps/h blocks entry
        tc_neg = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00010"), now_ms)
        xc_neg = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.0"), now_ms)
        assert (
            evaluate_entry(
                pair_meta=pm_para,
                thin_quote=tq,
                xyz_quote=xq,
                thin_ctx=tc_neg,
                xyz_ctx=xc_neg,
                xyz_prev_mid_1s=None,
                now_ms=now_ms,
                now_utc=now_utc,
                plan=plan,
                daily_state=daily,
                open_positions=[],
                last_pair_action_ms=None,
            ).reason
            == "neg_funding_gate"
        )

        # V2.1 live config sets lead_lag_boost_bps = 0.0 (boost disabled), while non-zero boost still works when enabled
        xq_105 = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.105"), Decimal("5"), Decimal("100.115"), Decimal("5"))
        dec_no_boost = evaluate_entry(
            pair_meta=pm_para,
            thin_quote=tq,
            xyz_quote=xq_105,
            thin_ctx=tc,
            xyz_ctx=xc,
            xyz_prev_mid_1s=Decimal("100.00"),
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert not dec_no_boost.approved and not dec_no_boost.lead_lag_boosted and dec_no_boost.req_edge_bps == Decimal("12.5")

        boost_cfg = tmp_path / "boost.toml"
        boost_cfg.write_text(
            (REPO_ROOT / "config" / "hip3-arb-500-live.toml")
            .read_text(encoding="utf-8")
            .replace('lead_lag_boost_bps = "0.0"', 'lead_lag_boost_bps = "2.0"'),
            encoding="utf-8",
        )
        plan_boost = load_hip3_arb_plan(boost_cfg)
        dec_boost = evaluate_entry(
            pair_meta=pm_para,
            thin_quote=tq,
            xyz_quote=xq_105,
            thin_ctx=tc,
            xyz_ctx=xc,
            xyz_prev_mid_1s=Decimal("100.00"),
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan_boost,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert dec_boost.approved and dec_boost.lead_lag_boosted and dec_boost.req_edge_bps == Decimal("10.5")

        # Weekend blocks slightly negative funding (-0.1 bps/h) even though > -0.5 bps/h
        sunday_utc = datetime(2026, 12, 6, 4, 0, tzinfo=timezone.utc)
        xq_wk = BboQuote("xyz:SNDK", now_ms, now_ms, Decimal("100.16"), Decimal("5"), Decimal("100.17"), Decimal("5"))
        tc_sl_neg = AssetCtx("io:SNDK", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), now_ms)
        xc_sl_neg = AssetCtx("xyz:SNDK", Decimal("100.0"), Decimal("100.0"), Decimal("0.0"), now_ms)
        assert (
            evaluate_entry(
                pair_meta=pm_io,
                thin_quote=tq,
                xyz_quote=xq_wk,
                thin_ctx=tc_sl_neg,
                xyz_ctx=xc_sl_neg,
                xyz_prev_mid_1s=None,
                now_ms=now_ms,
                now_utc=sunday_utc,
                plan=plan,
                daily_state=daily,
                open_positions=[],
                last_pair_action_ms=None,
            ).reason
            == "weekend_neg_funding"
        )

        # Exit rules: convergence (-3bp >= -4bp close_cost) and negative funding exit after 4h+2h
        pid = ledger.add_open_position(
            pair="ANTH_SHARE",
            group_name="para",
            thin_coin="para:ANTH",
            xyz_coin="xyz:ANT",
            direction="buy_thin",
            qty=Decimal("0.24"),
            thin_qty=Decimal("0.24"),
            xyz_qty=Decimal("0.24"),
            thin_entry_px=Decimal("100.00"),
            xyz_entry_px=Decimal("100.13"),
            entry_edge_bps=Decimal("13.0"),
            opened_ms=now_ms - 5 * 3600 * 1000,
        )
        pos = ledger.open_positions()[0]
        assert pos.id == pid

        # Convergence check: sell thin @ 100.00, buy xyz @ 100.005 => close_bps = -0.50 >= -1.0
        tq_conv = BboQuote("para:ANTH", now_ms, now_ms, Decimal("100.00"), Decimal("2"), Decimal("100.05"), Decimal("2"))
        xq_conv = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("99.995"), Decimal("5"), Decimal("100.005"), Decimal("5"))
        ex, _ = evaluate_exit(pos=pos, thin_quote=tq_conv, xyz_quote=xq_conv, thin_ctx=tc, xyz_ctx=xc, now_ms=now_ms, plan=plan)
        assert ex.should_exit and ex.reason == "converged"

        # Negative funding exit: -3.5 bps close cost, held 5h, neg_funding persisted > 2h (>= -4.0 bps)
        ledger.update_neg_funding_since(pid, now_ms - 3 * 3600 * 1000)
        pos_neg = ledger.open_positions()[0]
        tq_wide = BboQuote("para:ANTH", now_ms, now_ms, Decimal("100.00"), Decimal("2"), Decimal("100.08"), Decimal("2"))
        xq_wide = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.025"), Decimal("5"), Decimal("100.035"), Decimal("5"))
        ex_nf, _ = evaluate_exit(
            pos=pos_neg, thin_quote=tq_wide, xyz_quote=xq_wide, thin_ctx=tc_neg, xyz_ctx=xc_neg, now_ms=now_ms, plan=plan
        )
        assert ex_nf.should_exit and ex_nf.reason == "neg_funding_exit"

        # Order wires check: Entry buy_thin uses +thin -xyz non-reduceOnly; Exit uses -thin +xyz reduceOnly=True
        entry_wires = build_pair_order_wires(
            pair_meta=pm_para,
            direction="buy_thin",
            is_exit=False,
            qty=Decimal("0.24"),
            thin_quote=tq,
            xyz_quote=xq,
            thin_slippage_bps=Decimal("15"),
            xyz_slippage_bps=Decimal("25"),
        )
        assert entry_wires[0]["b"] is True and entry_wires[0]["r"] is False
        assert entry_wires[1]["b"] is False and entry_wires[1]["r"] is False

        exit_wires = build_pair_order_wires(
            pair_meta=pm_para,
            direction="buy_thin",
            is_exit=True,
            qty=Decimal("0.24"),
            thin_quote=tq_conv,
            xyz_quote=xq_conv,
            thin_slippage_bps=Decimal("15"),
            xyz_slippage_bps=Decimal("25"),
        )
        assert exit_wires[0]["b"] is False and exit_wires[0]["r"] is True
        assert exit_wires[1]["b"] is True and exit_wires[1]["r"] is True
    finally:
        ledger.close()


class _FakeInfo:
    def __init__(self, *, abstraction: str = "unifiedAccount", usdc: str = "500.08", iso_lev: int = 10):
        self.abstraction = abstraction
        self.usdc = usdc
        self.iso_lev = iso_lev
        self.exchange_sizes: dict[str, str] = {}
        self.open_orders_list: list[dict[str, Any]] = []

    def perp_dexs(self):
        return [None, {"name": "xyz"}, *([{"name": f"d{i}"} for i in range(6)]), {"name": "para"}, {"name": "d9"}, {"name": "io"}]

    def meta(self, dex: str | None = None):
        if dex == "xyz":
            return {"universe": [{"name": "xyz:ANT", "szDecimals": 2, "onlyIsolated": False}]}
        if dex == "para":
            return {"universe": [{"name": "para:ANTH", "szDecimals": 2, "onlyIsolated": True}]}
        if dex == "io":
            return {"universe": [{"name": "io:SNDK", "szDecimals": 2, "onlyIsolated": False}]}
        return {"universe": []}

    def meta_and_asset_ctxs(self, dex: str | None = None):
        m = self.meta(dex)
        ctxs = [{"oraclePx": "100.0", "markPx": "100.0", "funding": "0.00001"} for _ in m["universe"]]
        return m, ctxs

    def user_abstraction(self, user: str) -> str:
        return self.abstraction

    def spot_clearinghouse_state(self, user: str):
        return {"balances": [{"coin": "USDC", "total": self.usdc}]}

    def clearinghouse_state(self, user: str, dex: str | None = None):
        positions = []
        for c, sz in self.exchange_sizes.items():
            if c.startswith(f"{dex}:"):
                positions.append({"position": {"coin": c, "szi": sz}})
        return {"marginSummary": {"accountValue": "0.0"}, "assetPositions": positions}

    def open_orders(self, user: str, dex: str | None = None):
        return [o for o in self.open_orders_list if str(o.get("coin", "")).startswith(f"{dex}:")]

    def active_asset_data(self, user: str, coin: str):
        if coin == "para:ANTH":
            return {"leverage": {"type": "isolated", "value": self.iso_lev}}
        return {"leverage": {"type": "cross", "value": 10}}

    def l2_book(self, coin: str):
        if coin == "para:ANTH":
            return {"time": int(time.time() * 1000), "levels": [[{"px": "100.0", "sz": "2"}], [{"px": "100.02", "sz": "2"}]]}
        return {"time": int(time.time() * 1000), "levels": [[{"px": "100.14", "sz": "5"}], [{"px": "100.15", "sz": "5"}]]}


class _FakeExec:
    def __init__(self, responses: list[BulkOrderOutcome]):
        self.responses = list(responses)
        self.sent_batches: list[list[dict[str, Any]]] = []
        self.leverage_updates: list[tuple[int, bool, int]] = []
        self.connected = False
        self.pong_count = 3

    async def connect(self) -> None:
        self.connected = True

    async def close(self) -> None:
        self.connected = False

    async def update_leverage(self, asset: int, *, is_cross: bool, leverage: int) -> tuple[bool, str]:
        self.leverage_updates.append((asset, is_cross, leverage))
        return True, "ok"

    async def send_bulk_orders(self, wires: list[dict[str, Any]]) -> BulkOrderOutcome:
        self.sent_batches.append(wires)
        if not self.responses:
            return BulkOrderOutcome(True, "ok", 700.0, tuple(LegFillResult(Decimal("0"), Decimal("0"), None, "error", "empty") for _ in wires), ())
        return self.responses.pop(0)


def test_runtime_preflight_execution_recovery_and_flatten(tmp_path: Path):
    plan = _live_plan(tmp_path)
    # Trim universe to ANTH_SHARE only for crisp runtime tests
    raw = (REPO_ROOT / "config" / "hip3-arb-500-live.toml").read_text(encoding="utf-8")
    raw = raw.replace('state_path = "reports/hip3_arb/live_500.sqlite3"', f'state_path = "{tmp_path / "rt.sqlite3"}"')
    raw = raw.replace('log_dir = "reports/hip3_arb"', f'log_dir = "{tmp_path / "logs"}"')
    raw = raw.replace(
        'para_pairs = ["ANTH_SHARE", "NET", "IREN", "TTWO", "AVGO", "AAOI", "CRWD", "SMH"]',
        'para_pairs = ["ANTH_SHARE"]',
    )
    raw = raw.replace("io_pairs = []", "io_pairs = []")
    raw = raw.replace('pair_clip_overrides_usd = { TTWO = "30" }', "pair_clip_overrides_usd = {}")
    cfg_p = tmp_path / "rt.toml"
    cfg_p.write_text(raw, encoding="utf-8")
    plan = load_hip3_arb_plan(cfg_p)

    # 1. Ledger exclusive flock rejects second writer
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    with pytest.raises(LedgerOwnershipError):
        Hip3ArbLedger(plan.state_path, plan.log_dir)

    try:
        info = _FakeInfo()
        exec_cli = _FakeExec(
            responses=[
                # Test 1: Normal bilateral fill on bulk_orders
                BulkOrderOutcome(
                    True,
                    "ok",
                    705.0,
                    (
                        LegFillResult(Decimal("0.24"), Decimal("100.02"), 101, "filled"),
                        LegFillResult(Decimal("0.24"), Decimal("100.14"), 102, "filled"),
                    ),
                    ({"filled": {}}, {"filled": {}}),
                ),
                # Test 2: Opening thin rejected, xyz filled -> chase fails -> unwind xyz cleanly!
                BulkOrderOutcome(
                    True,
                    "ok",
                    710.0,
                    (
                        LegFillResult(Decimal("0"), Decimal("0"), None, "error", "iocCancelRejected"),
                        LegFillResult(Decimal("0.24"), Decimal("100.14"), 202, "filled"),
                    ),
                    ({"error": "ioc"}, {"filled": {}}),
                ),
                BulkOrderOutcome(
                    True,
                    "ok",
                    700.0,
                    (LegFillResult(Decimal("0"), Decimal("0"), None, "error", "chase missed"),),
                    ({"error": "chase"},),
                ),
                BulkOrderOutcome(
                    True,
                    "ok",
                    690.0,
                    (LegFillResult(Decimal("0.24"), Decimal("100.15"), 203, "filled"),),
                    ({"filled": {}},),
                ),
            ]
        )

        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run_cases():
            await rt.preflight(live_mode=True)
            # Preflight must have lowered para:ANTH isolated leverage 10x -> 3x
            assert exec_cli.leverage_updates == [(180000, False, 3)]

            now_ms = int(time.time() * 1000)
            pm = rt.pairs[0]
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", now_ms, now_ms, Decimal("99.90"), Decimal("2"), Decimal("100.02"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.16"), Decimal("5"), Decimal("100.17"), Decimal("5"))

            # Entry #1: bilateral fill on Route A bulk (>=25bp) -> 1 OPEN lot
            dec1 = EntryDecision(True, "ok", "buy_thin", Decimal("0.24"), Decimal("26.0"), Decimal("12.5"), Decimal("0"), Decimal("100.02"), Decimal("100.28"))
            await rt.execute_entry(pm, dec1)
            assert len(ledger.open_positions()) == 1
            assert ledger.expected_net_coin_sizes() == {"para:ANTH": Decimal("0.24"), "xyz:ANT": Decimal("-0.24")}

            # Entry #2: thin rejected + xyz filled -> chase fail -> xyz reduceOnly BUY unwind!
            await rt.execute_entry(pm, dec1)
            # Check unwind wire had is_buy=True (to close short xyz) and reduce_only=True
            unwind_wire = exec_cli.sent_batches[-1][0]
            assert unwind_wire["a"] == pm.xyz_asset and unwind_wire["b"] is True and unwind_wire["r"] is True
            assert len(ledger.open_positions()) == 1  # No orphan row added!

            # Reconcile verification & --flatten
            assert reconcile_positions({"para:ANTH": Decimal("0.24"), "xyz:ANT": Decimal("-0.24")}, ledger.expected_net_coin_sizes(), rt.sz_decimals_by_coin, []) == []
            assert reconcile_positions({"para:ANTH": Decimal("0.50")}, ledger.expected_net_coin_sizes(), rt.sz_decimals_by_coin, []) != []

            info.exchange_sizes = {"para:ANTH": "0.24", "xyz:ANT": "-0.24"}
            exec_cli.responses = [
                BulkOrderOutcome(
                    True,
                    "ok",
                    680.0,
                    (
                        LegFillResult(Decimal("0.24"), Decimal("100.0"), 301, "filled"),
                        LegFillResult(Decimal("0.24"), Decimal("100.14"), 302, "filled"),
                    ),
                    ({"filled": {}}, {"filled": {}}),
                ),
            ]
            # Simulate exchange becoming flat after flatten orders
            orig_fetch = rt.fetch_exchange_snapshot
            calls = 0

            def _fetch_flatten():
                nonlocal calls
                calls += 1
                if calls >= 2:
                    info.exchange_sizes = {}
                return orig_fetch()

            rt.fetch_exchange_snapshot = _fetch_flatten  # type: ignore[method-assign]
            rc = await rt.flatten_all(retry_delay_s=0.0)
            assert rc == 0
            assert len(ledger.open_positions()) == 0
            assert exec_cli.connected is False
            flat_batch = exec_cli.sent_batches[-1]
            assert len(flat_batch) == 2
            assert {w["a"]: (w["b"], w["r"]) for w in flat_batch} == {
                pm.thin_asset: (False, True),
                pm.xyz_asset: (True, True),
            }
            assert ledger.recent_executions(1)[0]["action"] == "FLATTEN_1"

        asyncio.run(_run_cases())

        # Preflight must fail if mismatch or wrong abstraction
        info.abstraction = "disabled"
        with pytest.raises(RuntimeError, match="unifiedAccount"):
            asyncio.run(rt.preflight(live_mode=True))
    finally:
        ledger.close()


def test_parse_leg_status_and_cli_safety_gates(tmp_path: Path, monkeypatch, capsys):
    assert parse_leg_status({"filled": {"totalSz": "0.1", "avgPx": "120.5", "oid": 99}}).status == "filled"
    assert parse_leg_status({"resting": {"oid": 100}}).status == "resting"
    assert parse_leg_status({"error": "bad"}).status == "error"

    cfg = REPO_ROOT / "config" / "hip3-arb-500-live.toml"
    # Refuses --run on live config without --execute-live
    assert cli.main(["--config", str(cfg), "--run"]) == 2
    assert cli.main(["--config", str(cfg), "--flatten"]) == 2

    # Dry-run defaults cleanly using mocked KeepAliveInfoClient (0 network calls)
    class _DryFakeInfo(_FakeInfo):
        def close(self):
            pass

    monkeypatch.setattr(cli, "KeepAliveInfoClient", _DryFakeInfo)
    monkeypatch.setenv("HYPERLIQUID_ACCOUNT_ADDRESS", "0x" + "22" * 20)
    rc = cli.main(["--config", str(cfg)])
    assert rc == 0
    out = capsys.readouterr().out
    assert '"action": "dry_run"' in out
    assert '"userAbstraction": "unifiedAccount"' in out

    # --status works on fresh DB
    p = _live_plan(tmp_path)
    raw = (REPO_ROOT / "config" / "hip3-arb-500-live.toml").read_text(encoding="utf-8")
    raw = raw.replace('state_path = "reports/hip3_arb/live_500.sqlite3"', f'state_path = "{p.state_path}"')
    raw = raw.replace('log_dir = "reports/hip3_arb"', f'log_dir = "{p.log_dir}"')
    cfg_st = tmp_path / "status.toml"
    cfg_st.write_text(raw, encoding="utf-8")
    assert cli.main(["--config", str(cfg_st), "--status"]) == 0
    assert json.loads(capsys.readouterr().out)["open_positions"] == []


def _single_pair_runtime_cfg(tmp_path: Path, name: str = "rt") -> Path:
    raw = (REPO_ROOT / "config" / "hip3-arb-500-live.toml").read_text(encoding="utf-8")
    raw = raw.replace('state_path = "reports/hip3_arb/live_500.sqlite3"', f'state_path = "{tmp_path / f"{name}.sqlite3"}"')
    raw = raw.replace('log_dir = "reports/hip3_arb"', f'log_dir = "{tmp_path / f"{name}_logs"}"')
    raw = raw.replace(
        'para_pairs = ["ANTH_SHARE", "NET", "IREN", "TTWO", "AVGO", "AAOI", "CRWD", "SMH"]',
        'para_pairs = ["ANTH_SHARE"]',
    )
    raw = raw.replace("io_pairs = []", "io_pairs = []")
    raw = raw.replace('pair_clip_overrides_usd = { TTWO = "30" }', "pair_clip_overrides_usd = {}")
    raw = raw.replace('clip_notional_usd = "45"', 'clip_notional_usd = "30"')
    raw = raw.replace('max_pair_notional_usd = "135"', 'max_pair_notional_usd = "90"')
    raw = raw.replace('max_gross_notional_usd = "900"', 'max_gross_notional_usd = "300"')
    raw = raw.replace("max_concurrent_pairs = 8", "max_concurrent_pairs = 5")
    raw = raw.replace('max_unhedged_usd = "55"', 'max_unhedged_usd = "40"')
    raw = raw.replace('alo_reprice_threshold_bps = "5.0"', 'alo_reprice_threshold_bps = "3.0"')
    raw = raw.replace("alo_min_reprice_ms = 15000", "alo_min_reprice_ms = 3000")
    raw = raw.replace("alo_pullback_cooldown_ms = 10000", "alo_pullback_cooldown_ms = 0")
    raw = raw.replace("alo_max_places_per_cycle = 60", "alo_max_places_per_cycle = 0")
    raw = raw.replace("min_rate_limit_headroom = 2000", "min_rate_limit_headroom = 0")
    cfg_p = tmp_path / f"{name}.toml"
    cfg_p.write_text(raw, encoding="utf-8")
    return cfg_p


def test_unresolved_unhedged_and_consecutive_mismatch_halts(tmp_path: Path):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "unhedged"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        info = _FakeInfo()
        err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "iocRejected")
        fill_leg = LegFillResult(Decimal("0.24"), Decimal("100.0"), 10, "filled")

        # Part A: unresolved unhedged leg (thin filled, xyz missed, all recovery orders fail) -> immediate halt
        exec_unresolved = _FakeExec(
            responses=[
                BulkOrderOutcome(True, "ok", 700.0, (fill_leg, err_leg), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_unresolved,
            execute_live=True,
        )

        async def _case_unresolved():
            await rt.preflight(live_mode=True)
            now_ms = int(time.time() * 1000)
            pm = rt.pairs[0]
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", now_ms, now_ms, Decimal("99.90"), Decimal("2"), Decimal("100.02"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.28"), Decimal("5"), Decimal("100.29"), Decimal("5"))
            dec = EntryDecision(True, "ok", "buy_thin", Decimal("0.24"), Decimal("26.0"), Decimal("12.5"), Decimal("0"), Decimal("100.02"), Decimal("100.28"))
            await rt.execute_entry(pm, dec)

            today = utc_day_from_ms(now_ms)
            daily = ledger.get_or_init_daily(today)
            assert daily.halted is True
            assert (daily.halt_reason or "").startswith("unresolved_unhedged:ANTH_SHARE:")
            actions = [r["action"] for r in ledger.recent_executions(10)]
            assert "RECOVER_UNWIND_THIN" in actions

        asyncio.run(_case_unresolved())
    finally:
        ledger.close()

    # Part B: recovered mismatch increments consecutive_unhedged, clean bilateral fill resets it,
    # 2 consecutive recovered mismatches halt with consecutive_unhedged:2, and exit recovery logs all orders
    plan2 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "consec"))
    ledger2 = Hip3ArbLedger(plan2.state_path, plan2.log_dir)
    try:
        info2 = _FakeInfo()
        err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "iocRejected")
        fill_t = LegFillResult(Decimal("0.24"), Decimal("100.0"), 11, "filled")
        fill_x = LegFillResult(Decimal("0.24"), Decimal("100.15"), 12, "filled")
        fill_partial = LegFillResult(Decimal("0.10"), Decimal("100.10"), 13, "filled")
        exec2 = _FakeExec(
            responses=[
                # 1) Mismatch #1 recovered cleanly via unwind thin
                BulkOrderOutcome(True, "ok", 700.0, (fill_t, err_leg), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (fill_t,), ()),
                # 2) Clean bilateral fill resets consecutive_unhedged to 0
                BulkOrderOutcome(True, "ok", 700.0, (fill_t, fill_x), ()),
                # 3) Mismatch #1 again -> consec = 1 (not halted)
                BulkOrderOutcome(True, "ok", 700.0, (fill_t, err_leg), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (fill_t,), ()),
                # 4) Clean OPEN_BULK thin-miss xyz-unwind -> does NOT increment consec, enables pair fallback
                BulkOrderOutcome(True, "ok", 700.0, (err_leg, fill_x), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (fill_x,), ()),
                # 5) Second real xyz-hedge reject mismatch -> consec = 2 -> HALT
                BulkOrderOutcome(True, "ok", 700.0, (fill_t, err_leg), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (fill_t,), ()),
                # 6) Serial exit mismatch: thin closes 0.24, xyz fails -> RECOVER_CHASE_XYZ_1 fills 0.10, _2 fails
                BulkOrderOutcome(True, "ok", 700.0, (fill_t,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (fill_partial,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                # 6) Direct _recover_mismatch(is_exit=True) Case A: RECOVER_EXIT_THIN_1/2 logging check
                BulkOrderOutcome(True, "ok", 700.0, (fill_partial,), ()),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
            ]
        )
        rt2 = Hip3ArbRuntime(
            plan=plan2,
            info_client=info2,
            ledger=ledger2,
            account_address="0x" + "22" * 20,
            exec_client=exec2,
            execute_live=True,
        )

        async def _case_consec():
            await rt2.preflight(live_mode=True)
            now_ms = int(time.time() * 1000)
            today = utc_day_from_ms(now_ms)
            pm = rt2.pairs[0]
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", now_ms, now_ms, Decimal("99.90"), Decimal("2"), Decimal("100.02"), Decimal("2"))
            rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.28"), Decimal("5"), Decimal("100.29"), Decimal("5"))
            dec = EntryDecision(True, "ok", "buy_thin", Decimal("0.24"), Decimal("26.0"), Decimal("12.5"), Decimal("0"), Decimal("100.02"), Decimal("100.28"))

            await rt2.execute_entry(pm, dec)
            assert ledger2.get_or_init_daily(today).consecutive_unhedged == 1
            assert ledger2.get_or_init_daily(today).halted is False

            await rt2.execute_entry(pm, dec)
            assert ledger2.get_or_init_daily(today).consecutive_unhedged == 0
            assert len(ledger2.open_positions()) == 1

            await rt2.execute_entry(pm, dec)
            assert ledger2.get_or_init_daily(today).consecutive_unhedged == 1
            assert ledger2.get_or_init_daily(today).halted is False

            await rt2.execute_entry(pm, dec)
            assert ledger2.get_or_init_daily(today).consecutive_unhedged == 1
            assert ledger2.get_or_init_daily(today).halted is False
            assert rt2.bulk_disabled_until_ms.get(pm.pair, 0) > now_ms
            assert rt2.entry_cooldown_until_ms.get(pm.pair, 0) > now_ms

            await rt2.execute_entry(pm, dec)
            daily_end = ledger2.get_or_init_daily(today)
            assert daily_end.consecutive_unhedged == 2
            assert daily_end.halted is True
            assert daily_end.halt_reason == "consecutive_unhedged:2"

            # Check serial exit mismatch recovery logs & tracks partial reduction cleanly
            pos = ledger2.open_positions()[0]
            from src.hip3_arb.engine import ExitDecision

            await rt2.execute_exit(pm, pos, ExitDecision(True, "converged", Decimal("0"), Decimal("0")))
            rem_pos = ledger2.open_positions()[0]
            assert rem_pos.thin_qty == Decimal("0")
            assert rem_pos.xyz_qty == Decimal("0.14")
            await rt2._recover_mismatch(
                pair_meta=pm,
                direction="buy_thin",
                is_exit=True,
                thin_fill=err_leg,
                xyz_fill=fill_x,
                utc_day=today,
            )
            actions = [r["action"] for r in ledger2.recent_executions(12)]
            assert "RECOVER_EXIT_THIN_1" in actions and "RECOVER_EXIT_THIN_2" in actions

        asyncio.run(_case_consec())
    finally:
        ledger2.close()


def test_periodic_reconcile_skips_during_in_flight_execution(tmp_path: Path):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "rec_race"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        info = _FakeInfo()
        exec_cli = _FakeExec(responses=[])
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _case_race():
            await rt.preflight(live_mode=True)
            today = utc_day_from_ms(int(time.time() * 1000))
            # Exchange reports an open fill while SQLite has not yet committed it
            info.exchange_sizes = {"para:ANTH": "0.24", "xyz:ANT": "-0.24"}

            # 1. Execution currently in flight -> reconcile skipped, no halt
            rt._exec_in_flight = 1
            await rt._run_periodic_reconcile()
            assert ledger.get_or_init_daily(today).halted is False

            # 2. Execution finishes during fetch_exchange_snapshot (epoch advances mid-fetch) -> skipped, no halt
            rt._exec_in_flight = 0
            orig_fetch = rt.fetch_exchange_snapshot

            def _fetch_epoch_bump():
                rt._exec_epoch += 1
                return orig_fetch()

            rt.fetch_exchange_snapshot = _fetch_epoch_bump  # type: ignore[method-assign]
            await rt._run_periodic_reconcile()
            assert ledger.get_or_init_daily(today).halted is False

            # 3. Clean quiescent mismatch -> must halt
            rt.fetch_exchange_snapshot = orig_fetch  # type: ignore[method-assign]
            await rt._run_periodic_reconcile()
            daily = ledger.get_or_init_daily(today)
            assert daily.halted is True
            assert (daily.halt_reason or "").startswith("reconcile_mismatch:")

        asyncio.run(_case_race())
    finally:
        ledger.close()


def test_flatten_residual_preserves_sqlite_and_widens_slippage(tmp_path: Path):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "flat_res"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        ledger.add_open_position(
            pair="ANTH_SHARE",
            group_name="para",
            thin_coin="para:ANTH",
            xyz_coin="xyz:ANT",
            direction="buy_thin",
            qty=Decimal("0.24"),
            thin_qty=Decimal("0.24"),
            xyz_qty=Decimal("0.24"),
            thin_entry_px=Decimal("100.0"),
            xyz_entry_px=Decimal("100.15"),
            entry_edge_bps=Decimal("15.0"),
            opened_ms=int(time.time() * 1000),
        )
        info = _FakeInfo()
        info.exchange_sizes = {"para:ANTH": "0.24"}
        err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "iocRejected")
        exec_cli = _FakeExec(
            responses=[BulkOrderOutcome(True, "ok", 680.0, (err_leg,), ({"error": "ioc"},)) for _ in range(3)]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        rc = asyncio.run(rt.flatten_all(max_attempts=3, retry_delay_s=0.0))
        assert rc == 1
        assert len(ledger.open_positions()) == 1
        assert exec_cli.connected is False
        assert len(exec_cli.sent_batches) == 3

        # Long para:ANTH -> selling with widening slippage (0.4% -> 1.0% -> 2.5%), so limit px strictly drops
        prices = [Decimal(b[0]["p"]) for b in exec_cli.sent_batches]
        assert prices[0] > prices[1] > prices[2]

        events = [json.loads(line) for line in ledger.events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        flat_ev = [e for e in events if e["kind"] == "flatten_result"][-1]
        assert flat_ev["clean"] is False
        assert flat_ev["attempts"] == 3
        assert flat_ev["sqlite_closed_rows"] == 0
        assert flat_ev["residual_sizes"] == {"para:ANTH": "0.24"}
    finally:
        ledger.close()


def test_flatten_emergency_bypasses_preflight_gates(tmp_path: Path):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "flat_emerg"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        ledger.add_open_position(
            pair="ANTH_SHARE",
            group_name="para",
            thin_coin="para:ANTH",
            xyz_coin="xyz:ANT",
            direction="buy_thin",
            qty=Decimal("0.24"),
            thin_qty=Decimal("0.24"),
            xyz_qty=Decimal("0.24"),
            thin_entry_px=Decimal("100.0"),
            xyz_entry_px=Decimal("100.15"),
            entry_edge_bps=Decimal("15.0"),
            opened_ms=int(time.time() * 1000),
        )
        info = _FakeInfo(abstraction="disabled", usdc="10.0", iso_lev=10)
        info.exchange_sizes = {"para:ANTH": "0.24", "xyz:ANT": "-0.24"}

        class _NoLevExec(_FakeExec):
            async def update_leverage(self, asset: int, *, is_cross: bool, leverage: int) -> tuple[bool, str]:
                raise AssertionError("must not adjust leverage during flatten")

        exec_cli = _NoLevExec(
            responses=[
                BulkOrderOutcome(
                    True,
                    "ok",
                    650.0,
                    (
                        LegFillResult(Decimal("0.24"), Decimal("100.0"), 401, "filled"),
                        LegFillResult(Decimal("0.24"), Decimal("100.14"), 402, "filled"),
                    ),
                    ({"filled": {}}, {"filled": {}}),
                )
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )
        orig_fetch = rt.fetch_exchange_snapshot
        calls = 0

        def _fetch():
            nonlocal calls
            calls += 1
            if calls >= 2:
                info.exchange_sizes = {}
            return orig_fetch()

        rt.fetch_exchange_snapshot = _fetch  # type: ignore[method-assign]
        rc = asyncio.run(rt.flatten_all(retry_delay_s=0.0))
        assert rc == 0
        assert len(ledger.open_positions()) == 0
        assert exec_cli.connected is False
    finally:
        ledger.close()


def test_flatten_retry_refreshes_l2_quote(tmp_path: Path):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "flat_l2"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        class _CountingInfo(_FakeInfo):
            def __init__(self):
                super().__init__()
                self.l2_calls = 0

            def l2_book(self, coin: str):
                self.l2_calls += 1
                bid = "100.0" if self.l2_calls == 1 else "90.0"
                return {
                    "time": int(time.time() * 1000),
                    "levels": [[{"px": bid, "sz": "2"}], [{"px": "101.0", "sz": "2"}]],
                }

        info = _CountingInfo()
        info.exchange_sizes = {"para:ANTH": "0.24"}
        exec_cli = _FakeExec(
            responses=[
                BulkOrderOutcome(True, "ok", 680.0, (LegFillResult(Decimal("0"), Decimal("0"), None, "error", "ioc"),), ()),
                BulkOrderOutcome(True, "ok", 680.0, (LegFillResult(Decimal("0.24"), Decimal("89.5"), 501, "filled"),), ()),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )
        now_ms = int(time.time() * 1000)
        # Fresh cached quote must be bypassed by force_refresh=True on every flatten attempt
        rt.quotes["para:ANTH"] = BboQuote("para:ANTH", now_ms, now_ms, Decimal("105.0"), Decimal("2"), Decimal("105.5"), Decimal("2"))

        orig_fetch = rt.fetch_exchange_snapshot
        calls = 0

        def _fetch():
            nonlocal calls
            calls += 1
            if calls >= 3:
                info.exchange_sizes = {}
            return orig_fetch()

        rt.fetch_exchange_snapshot = _fetch  # type: ignore[method-assign]
        rc = asyncio.run(rt.flatten_all(max_attempts=3, retry_delay_s=0.0))
        assert rc == 0
        assert info.l2_calls == 2
        assert len(exec_cli.sent_batches) == 2
        assert exec_cli.sent_batches[0][0]["p"] == format_hl_px(Decimal("100.0") * Decimal("0.996"), 2, round_up=False)
        assert exec_cli.sent_batches[1][0]["p"] == format_hl_px(Decimal("90.0") * Decimal("0.990"), 2, round_up=False)
    finally:
        ledger.close()


def test_flatten_paired_batching_isolation_and_untracked_warning(tmp_path: Path):
    raw = (REPO_ROOT / "config" / "hip3-arb-500-live.toml").read_text(encoding="utf-8")
    raw = raw.replace('state_path = "reports/hip3_arb/live_500.sqlite3"', f'state_path = "{tmp_path / "iso.sqlite3"}"')
    raw = raw.replace('log_dir = "reports/hip3_arb"', f'log_dir = "{tmp_path / "iso_logs"}"')
    raw = raw.replace(
        'para_pairs = ["ANTH_SHARE", "NET", "IREN", "TTWO", "AVGO", "AAOI", "CRWD", "SMH"]',
        'para_pairs = ["ANTH_SHARE"]',
    )
    raw = raw.replace("io_pairs = []", 'io_pairs = ["SNDK"]')
    raw = raw.replace('pair_clip_overrides_usd = { TTWO = "30" }', "pair_clip_overrides_usd = {}")
    cfg_p = tmp_path / "iso.toml"
    cfg_p.write_text(raw, encoding="utf-8")
    plan = load_hip3_arb_plan(cfg_p)
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)

    try:
        class _TwoPairInfo(_FakeInfo):
            def meta(self, dex: str | None = None):
                if dex == "xyz":
                    return {
                        "universe": [
                            {"name": "xyz:ANT", "szDecimals": 2, "onlyIsolated": False},
                            {"name": "xyz:SNDK", "szDecimals": 2, "onlyIsolated": False},
                            {"name": "xyz:OTHER", "szDecimals": 2, "onlyIsolated": False},
                        ]
                    }
                return super().meta(dex)

            def l2_book(self, coin: str):
                if coin == "io:SNDK":
                    raise RuntimeError("Empty l2Book on io:SNDK")
                return super().l2_book(coin)

        info = _TwoPairInfo()
        info.exchange_sizes = {
            "para:ANTH": "0.24",
            "xyz:ANT": "-0.24",
            "io:SNDK": "0.50",
            "xyz:SNDK": "-0.50",
            "xyz:OTHER": "1.0",
        }
        exec_cli = _FakeExec(
            responses=[
                BulkOrderOutcome(
                    True,
                    "ok",
                    650.0,
                    (
                        LegFillResult(Decimal("0.24"), Decimal("100.0"), 601, "filled"),
                        LegFillResult(Decimal("0.24"), Decimal("100.14"), 602, "filled"),
                    ),
                    ({"filled": {}}, {"filled": {}}),
                ),
                BulkOrderOutcome(
                    True,
                    "ok",
                    650.0,
                    (LegFillResult(Decimal("0.50"), Decimal("100.15"), 603, "filled"),),
                    ({"filled": {}},),
                ),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )
        orig_fetch = rt.fetch_exchange_snapshot
        calls = 0

        def _fetch():
            nonlocal calls
            calls += 1
            if calls >= 2:
                info.exchange_sizes = {"io:SNDK": "0.50", "xyz:OTHER": "1.0"}
            return orig_fetch()

        rt.fetch_exchange_snapshot = _fetch  # type: ignore[method-assign]
        rc = asyncio.run(rt.flatten_all(max_attempts=1, retry_delay_s=0.0))
        assert rc == 1
        assert len(exec_cli.sent_batches) == 2
        # Batch 1: ANTH_SHARE paired (2 legs)
        assert len(exec_cli.sent_batches[0]) == 2
        # Batch 2: io:SNDK l2_book threw, yet xyz:SNDK still sent cleanly and xyz:OTHER never touched
        assert len(exec_cli.sent_batches[1]) == 1
        assert exec_cli.sent_batches[1][0]["a"] == rt.asset_by_coin["xyz:SNDK"]
        all_assets = {w["a"] for b in exec_cli.sent_batches for w in b}
        assert 110002 not in all_assets  # xyz:OTHER asset index

        events = [json.loads(line) for line in ledger.events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        flat_ev = [e for e in events if e["kind"] == "flatten_result"][-1]
        assert flat_ev["untracked_positions"] == {"xyz:OTHER": "1.0"}
        assert flat_ev["residual_sizes"] == {"io:SNDK": "0.50"}
    finally:
        ledger.close()


def test_cli_flatten_execute_live_on_paper_config(tmp_path: Path, monkeypatch):
    raw = (REPO_ROOT / "config" / "hip3-arb-paper.toml").read_text(encoding="utf-8")
    raw = raw.replace('state_path = "reports/hip3_arb/paper.sqlite3"', f'state_path = "{tmp_path / "p.sqlite3"}"')
    raw = raw.replace('log_dir = "reports/hip3_arb"', f'log_dir = "{tmp_path / "p_logs"}"')
    raw = raw.replace(
        'para_pairs = ["ANTH_SHARE", "NET", "IREN", "TTWO", "AVGO", "AAOI", "CRWD", "SMH"]',
        'para_pairs = ["ANTH_SHARE"]',
    )
    raw = raw.replace("io_pairs = []", "io_pairs = []")
    raw = raw.replace('pair_clip_overrides_usd = { TTWO = "30" }', "pair_clip_overrides_usd = {}")
    cfg_p = tmp_path / "paper_flat.toml"
    cfg_p.write_text(raw, encoding="utf-8")

    class _CliFakeInfo(_FakeInfo):
        def __init__(self):
            super().__init__()
            self.exchange_sizes = {"para:ANTH": "0.24"}

        def close(self):
            pass

    fake_info = _CliFakeInfo()
    sent: list[list[dict[str, Any]]] = []

    class _CliFakeExec(_FakeExec):
        def __init__(self, pk: str, *, heartbeat_secs: float = 20.0):
            super().__init__(
                responses=[
                    BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.24"), Decimal("100.0"), 701, "filled"),), ())
                ]
            )

        async def send_bulk_orders(self, wires: list[dict[str, Any]]) -> BulkOrderOutcome:
            out = await super().send_bulk_orders(wires)
            sent.extend(self.sent_batches[-1:])
            fake_info.exchange_sizes = {}
            return out

    monkeypatch.setattr(cli, "KeepAliveInfoClient", lambda: fake_info)
    monkeypatch.setattr(cli, "WsExecClient", _CliFakeExec)
    monkeypatch.setenv("HYPERLIQUID_PK", TEST_PK)
    monkeypatch.setenv("HYPERLIQUID_ACCOUNT_ADDRESS", "0x" + "22" * 20)

    rc = cli.main(["--config", str(cfg_p), "--flatten", "--execute-live"])
    assert rc == 0
    assert len(sent) == 1
    assert sent[0][0]["r"] is True


def test_route_c_tiered_entry_adverse_guard_and_patient_exit(tmp_path: Path):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "route_c"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        info = _FakeInfo()
        pm = _make_pair("ANTH_SHARE", "para")
        now_ms = 1796310000000
        now_utc = datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc)
        daily = ledger.get_or_init_daily("2026-12-03")
        tq = BboQuote("para:ANTH", now_ms, now_ms, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2"))
        xq = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.14"), Decimal("5"), Decimal("100.15"), Decimal("5"))
        tc = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), now_ms)
        xc = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), now_ms)

        # Adverse xyz 1s drop >= 4bp blocks buy_thin
        dec_adv = evaluate_entry(
            pair_meta=pm,
            thin_quote=tq,
            xyz_quote=xq,
            thin_ctx=tc,
            xyz_ctx=xc,
            xyz_prev_mid_1s=Decimal("100.20"),
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert not dec_adv.approved and dec_adv.reason == "adverse_xyz_momentum"

        # Patient exit rules: <20s holds both -0.5bp and +2.5bp; >=20s @ +2.5bp fast_profit & @ -0.8bp converged
        pid = ledger.add_open_position(
            pair="ANTH_SHARE",
            group_name="para",
            thin_coin="para:ANTH",
            xyz_coin="xyz:ANT",
            direction="buy_thin",
            qty=Decimal("0.20"),
            thin_qty=Decimal("0.20"),
            xyz_qty=Decimal("0.20"),
            thin_entry_px=Decimal("100.00"),
            xyz_entry_px=Decimal("100.14"),
            entry_edge_bps=Decimal("14.0"),
            opened_ms=now_ms - 5000,
        )
        pos_fresh = ledger.open_positions()[0]
        assert pos_fresh.id == pid
        xq_m05 = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.00"), Decimal("5"), Decimal("100.005"), Decimal("5"))
        tq_sell = BboQuote("para:ANTH", now_ms, now_ms, Decimal("100.00"), Decimal("2"), Decimal("100.05"), Decimal("2"))
        ex_hold, _ = evaluate_exit(pos=pos_fresh, thin_quote=tq_sell, xyz_quote=xq_m05, thin_ctx=tc, xyz_ctx=xc, now_ms=now_ms, plan=plan)
        assert not ex_hold.should_exit

        xq_p25 = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("99.96"), Decimal("5"), Decimal("99.975"), Decimal("5"))
        ex_fast_early, _ = evaluate_exit(pos=pos_fresh, thin_quote=tq_sell, xyz_quote=xq_p25, thin_ctx=tc, xyz_ctx=xc, now_ms=now_ms, plan=plan)
        assert not ex_fast_early.should_exit

        t_later = now_ms + 20000
        tq_sell_later = BboQuote("para:ANTH", t_later, t_later, Decimal("100.00"), Decimal("2"), Decimal("100.05"), Decimal("2"))
        xq_p25_later = BboQuote("xyz:ANT", t_later, t_later, Decimal("99.96"), Decimal("5"), Decimal("99.975"), Decimal("5"))
        ex_fast, _ = evaluate_exit(pos=pos_fresh, thin_quote=tq_sell_later, xyz_quote=xq_p25_later, thin_ctx=tc, xyz_ctx=xc, now_ms=t_later, plan=plan)
        assert ex_fast.should_exit and ex_fast.reason == "fast_profit"

        xq_m08 = BboQuote("xyz:ANT", t_later, t_later, Decimal("100.00"), Decimal("5"), Decimal("100.008"), Decimal("5"))
        ex_conv, _ = evaluate_exit(pos=pos_fresh, thin_quote=tq_sell_later, xyz_quote=xq_m08, thin_ctx=tc, xyz_ctx=xc, now_ms=t_later, plan=plan)
        assert ex_conv.should_exit and ex_conv.reason == "converged"
        ledger.mark_all_open_flattened("reset", now_ms)

        err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "iocRejected")
        exec_cli = _FakeExec(
            responses=[
                # 1) Route B (14bp) thin misses -> 0 xyz order, consecutive_unhedged stays 0
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                # 2) Route B (14bp) partial thin fill 0.12 -> immediate xyz hedge 0.12
                BulkOrderOutcome(True, "ok", 700.0, (LegFillResult(Decimal("0.12"), Decimal("100.0"), 11, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 710.0, (LegFillResult(Decimal("0.12"), Decimal("100.14"), 12, "filled"),), ()),
                # 3) Serial exit thin miss -> no xyz order sent, position remains open
                BulkOrderOutcome(True, "ok", 680.0, (err_leg,), ()),
                # 4) Serial exit success -> thin 0.12 + xyz 0.12 -> position closed
                BulkOrderOutcome(True, "ok", 680.0, (LegFillResult(Decimal("0.12"), Decimal("100.05"), 13, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 690.0, (LegFillResult(Decimal("0.12"), Decimal("100.04"), 14, "filled"),), ()),
                # 5) Route A bulk (>=18bp) -> single 2-leg bulk packet
                BulkOrderOutcome(
                    True,
                    "ok",
                    690.0,
                    (
                        LegFillResult(Decimal("0.20"), Decimal("100.00"), 15, "filled"),
                        LegFillResult(Decimal("0.20"), Decimal("100.20"), 16, "filled"),
                    ),
                    ({"filled": {}}, {"filled": {}}),
                ),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm_rt = rt.pairs[0]
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.14"), Decimal("5"), Decimal("100.15"), Decimal("5"))

            # 1) Thin reject in Route B -> 1 wire only, no consecutive mismatch
            dec_b = EntryDecision(True, "ok", "buy_thin", Decimal("0.24"), Decimal("14.0"), Decimal("12.0"), Decimal("0"), Decimal("100.00"), Decimal("100.14"))
            await rt.execute_entry(pm_rt, dec_b)
            assert len(exec_cli.sent_batches) == 1 and len(exec_cli.sent_batches[-1]) == 1
            assert exec_cli.sent_batches[-1][0]["p"] == format_hl_px(Decimal("100.00") * Decimal("1.0004"), 2, round_up=True)
            assert ledger.get_or_init_daily(today).consecutive_unhedged == 0
            assert len(ledger.open_positions()) == 0

            # 2) Partial thin 0.12 -> xyz hedge automatically uses 0.12
            await rt.execute_entry(pm_rt, dec_b)
            assert len(exec_cli.sent_batches) == 3
            assert exec_cli.sent_batches[2][0]["a"] == pm_rt.xyz_asset and exec_cli.sent_batches[2][0]["s"] == "0.12"
            assert ledger.expected_net_coin_sizes() == {"para:ANTH": Decimal("0.12"), "xyz:ANT": Decimal("-0.12")}

            # 3) Serial exit miss keeps position open and sets per-position 3s cooldown
            pos_open = ledger.open_positions()[0]
            await rt.execute_exit(pm_rt, pos_open, ex_fast)
            assert len(ledger.open_positions()) == 1
            assert len(exec_cli.sent_batches) == 4  # no xyz order on thin miss
            # Quotes WITH +3bp fast_profit (>= 2bp threshold) so only the 3s cooldown blocks exit
            now_cd = int(time.time() * 1000)
            rt.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), now_cd)
            rt.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), now_cd)
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", now_cd, now_cd, Decimal("100.07"), Decimal("2"), Decimal("100.11"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", now_cd, now_cd, Decimal("100.02"), Decimal("5"), Decimal("100.04"), Decimal("5"))
            await rt._on_pair_update(pm_rt)
            assert len(exec_cli.sent_batches) == 4

            # 4) Once min_hold_secs & 3s cooldown elapse, _on_pair_update itself fires serial exit and closes position
            ledger._conn.execute("UPDATE positions SET opened_ms = ? WHERE id = ?", (now_cd - 25000, pos_open.id))
            ledger._conn.commit()
            rt.last_exit_attempt_ms[pos_open.id] = now_cd - 3500
            await rt._on_pair_update(pm_rt)
            assert len(ledger.open_positions()) == 0
            assert len(exec_cli.sent_batches) == 6
            assert exec_cli.sent_batches[4][0]["r"] is True and exec_cli.sent_batches[5][0]["r"] is True

            # 5) Route A bulk (>=25bp) -> single 2-leg batch
            dec_a = EntryDecision(True, "ok", "buy_thin", Decimal("0.20"), Decimal("26.0"), Decimal("12.5"), Decimal("0"), Decimal("100.00"), Decimal("100.26"))
            await rt.execute_entry(pm_rt, dec_a)
            assert len(exec_cli.sent_batches) == 7 and len(exec_cli.sent_batches[6]) == 2

        asyncio.run(_run())
    finally:
        ledger.close()


def test_unified_account_true_equity_and_dust_sweep(tmp_path: Path):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "eq_dust"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        class _UnifiedInfo(_FakeInfo):
            def clearinghouse_state(self, user: str, dex: str | None = None):
                if dex == "para":
                    return {
                        "marginSummary": {"accountValue": "38.58"},
                        "assetPositions": [{"position": {"coin": "para:ANTH", "szi": "0.12", "unrealizedPnl": "0.10"}}],
                    }
                if dex == "xyz":
                    return {
                        "marginSummary": {"accountValue": "19.48"},
                        "assetPositions": [{"position": {"coin": "xyz:ANT", "szi": "-0.12", "unrealizedPnl": "-0.02"}}],
                    }
                return {"marginSummary": {"accountValue": "0.0"}, "assetPositions": []}

        info = _UnifiedInfo(usdc="500.00")
        err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "ioc")
        exec_cli = _FakeExec(
            responses=[
                # 1) High-priced ($300) coin leaves 0.01 ($3.00 > $2) dust on thin -> chase skips, unwind fails, DUST_SWEEP succeeds -> NOT halted!
                BulkOrderOutcome(
                    True,
                    "ok",
                    700.0,
                    (LegFillResult(Decimal("0.01"), Decimal("300.0"), 81, "filled"), err_leg),
                    ({"filled": {}}, {"error": "ioc"}),
                ),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.01"), Decimal("299.8"), 82, "filled"),), ()),
                # 2) Rejected DUST_SWEEP leaves 0.01 on thin -> persisted in SQLite AND halts!
                BulkOrderOutcome(
                    True,
                    "ok",
                    700.0,
                    (LegFillResult(Decimal("0.01"), Decimal("100.0"), 83, "filled"), err_leg),
                    ({"filled": {}}, {"error": "ioc"}),
                ),
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run():
            await rt.preflight(live_mode=True, allow_positions=True)
            _, _, _, true_eq = rt.fetch_exchange_snapshot()
            # unifiedAccount spot USDC already includes cross + isolated unrealizedPnl (never double-count).
            assert true_eq == Decimal("500.00")

            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt.pairs[0]
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("299.80"), Decimal("2"), Decimal("300.00"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("300.60"), Decimal("5"), Decimal("300.70"), Decimal("5"))
            dec_a = EntryDecision(True, "ok", "buy_thin", Decimal("0.08"), Decimal("20.0"), Decimal("12.0"), Decimal("0"), Decimal("300.00"), Decimal("300.60"))
            await rt.execute_entry(pm, dec_a)
            assert len(ledger.open_positions()) == 0
            assert ledger.get_or_init_daily(today).halted is False
            actions = [r["action"] for r in ledger.recent_executions(10)]
            assert "DUST_SWEEP" in actions

            # Rejected DUST_SWEEP must retain 0.01 in ledger AND halt
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.20"), Decimal("5"), Decimal("100.21"), Decimal("5"))
            dec_b = EntryDecision(True, "ok", "buy_thin", Decimal("0.20"), Decimal("20.0"), Decimal("12.0"), Decimal("0"), Decimal("100.00"), Decimal("100.20"))
            await rt.execute_entry(pm, dec_b)
            assert ledger.expected_net_coin_sizes() == {"para:ANTH": Decimal("0.01")}
            assert ledger.get_or_init_daily(today).halted is True

        asyncio.run(_run())
    finally:
        ledger.close()


def test_serial_hedge_timeout_persists_fill_and_halts(tmp_path: Path):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "serial_timeout"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        info = _FakeInfo()

        class _TimeoutExec(_FakeExec):
            async def send_bulk_orders(self, wires: list[dict[str, Any]]) -> BulkOrderOutcome:
                self.sent_batches.append(wires)
                nxt = self.responses.pop(0)
                if isinstance(nxt, BaseException):
                    raise nxt
                return nxt

        exec_cli = _TimeoutExec(
            responses=[
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.12"), Decimal("100.0"), 91, "filled"),), ()),
                asyncio.TimeoutError("xyz timeout on entry"),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,  # type: ignore[arg-type]
            execute_live=True,
        )

        async def _run_entry():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt.pairs[0]
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.14"), Decimal("5"), Decimal("100.15"), Decimal("5"))
            dec = EntryDecision(True, "ok", "buy_thin", Decimal("0.20"), Decimal("14.0"), Decimal("12.0"), Decimal("0"), Decimal("100.00"), Decimal("100.14"))
            await rt.execute_entry(pm, dec)
            assert ledger.expected_net_coin_sizes() == {"para:ANTH": Decimal("0.12")}
            ds = ledger.get_or_init_daily(today)
            assert ds.halted is True and "serial_entry_hedge_unknown" in (ds.halt_reason or "")
            actions = [r["action"] for r in ledger.recent_executions(5)]
            assert "OPEN_SERIAL_THIN" in actions and "OPEN_SERIAL_XYZ_ERR" in actions

        asyncio.run(_run_entry())
    finally:
        ledger.close()

    # Same protection on serial exit timeout
    plan2 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "serial_exit_timeout"))
    ledger2 = Hip3ArbLedger(plan2.state_path, plan2.log_dir)
    try:
        info2 = _FakeInfo()

        class _TimeoutExec2(_FakeExec):
            async def send_bulk_orders(self, wires: list[dict[str, Any]]) -> BulkOrderOutcome:
                self.sent_batches.append(wires)
                nxt = self.responses.pop(0)
                if isinstance(nxt, BaseException):
                    raise nxt
                return nxt

        exec_cli2 = _TimeoutExec2(
            responses=[
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.12"), Decimal("100.05"), 92, "filled"),), ()),
                asyncio.TimeoutError("xyz timeout on exit"),
            ]
        )
        rt2 = Hip3ArbRuntime(
            plan=plan2,
            info_client=info2,
            ledger=ledger2,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli2,  # type: ignore[arg-type]
            execute_live=True,
        )

        async def _run_exit():
            await rt2.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt2.pairs[0]
            ledger2.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.12"),
                thin_qty=Decimal("0.12"),
                xyz_qty=Decimal("0.12"),
                thin_entry_px=Decimal("100.0"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 30000,
            )
            pos = ledger2.open_positions()[0]
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.05"), Decimal("2"), Decimal("100.09"), Decimal("2"))
            rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.03"), Decimal("5"), Decimal("100.04"), Decimal("5"))
            from src.hip3_arb.engine import ExitDecision

            await rt2.execute_exit(pm, pos, ExitDecision(True, "converged", Decimal("1.0"), Decimal("0")))
            rem = ledger2.open_positions()[0]
            assert rem.thin_qty == Decimal("0") and rem.xyz_qty == Decimal("0.12")
            ds = ledger2.get_or_init_daily(today)
            assert ds.halted is True and "serial_exit_hedge_unknown" in (ds.halt_reason or "")
            actions = [r["action"] for r in ledger2.recent_executions(5)]
            assert "CLOSE_SERIAL_THIN" in actions and "CLOSE_SERIAL_XYZ_ERR" in actions

        asyncio.run(_run_exit())
    finally:
        ledger2.close()


def test_retired_io_position_blocks_startup_and_preserves_during_flatten(tmp_path: Path):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "retired_io"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        ledger.add_open_position(
            pair="SNDK",
            group_name="io",
            thin_coin="io:SNDK",
            xyz_coin="xyz:SNDK",
            direction="buy_thin",
            qty=Decimal("0.50"),
            thin_qty=Decimal("0.50"),
            xyz_qty=Decimal("0.50"),
            thin_entry_px=Decimal("20.0"),
            xyz_entry_px=Decimal("20.04"),
            entry_edge_bps=Decimal("20.0"),
            opened_ms=int(time.time() * 1000) - 60000,
        )
        info = _FakeInfo()
        exec_cli = _FakeExec(responses=[])
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )
        with pytest.raises(RuntimeError, match="outside configured universe"):
            asyncio.run(rt.preflight(live_mode=True, allow_positions=False))

        rc = asyncio.run(rt.flatten_all(retry_delay_s=0.0))
        assert rc == 1
        assert [p.pair for p in ledger.open_positions()] == ["SNDK"]
        events = [json.loads(ln) for ln in ledger.events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        flat_ev = [e for e in events if e["kind"] == "flatten_result"][-1]
        assert flat_ev["clean"] is False
        assert flat_ev["untracked_open_pairs"] == ["SNDK"]
    finally:
        ledger.close()


def test_asymmetric_sz_decimals_serial_exit_hedges_from_remaining(tmp_path: Path):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "asym_exit"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        class _AsymInfo(_FakeInfo):
            def meta(self, dex: str | None = None):
                if dex == "xyz":
                    return {"universe": [{"name": "xyz:ANT", "szDecimals": 1, "onlyIsolated": False}]}
                return super().meta(dex)

        info = _AsymInfo()
        exec_cli = _FakeExec(
            responses=[
                # Exit #1: thin closes 0.15 (step 0.01) -> xyz closes 0.1 (step 0.1), leaving 0.05 / 0.10
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.15"), Decimal("100.05"), 1, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.1"), Decimal("100.04"), 2, "filled"),), ()),
                # Exit #2: thin finishes remaining 0.05 -> xyz closes full remaining 0.1!
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.05"), Decimal("100.05"), 3, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.1"), Decimal("100.04"), 4, "filled"),), ()),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt.pairs[0]
            assert pm.thin_sz_dec == 2 and pm.xyz_sz_dec == 1
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.20"),
                thin_qty=Decimal("0.20"),
                xyz_qty=Decimal("0.20"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 30000,
            )
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.05"), Decimal("2"), Decimal("100.09"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.03"), Decimal("5"), Decimal("100.04"), Decimal("5"))
            from src.hip3_arb.engine import ExitDecision

            ex = ExitDecision(True, "fast_profit", Decimal("1.0"), Decimal("0"))
            await rt.execute_exit(pm, ledger.open_positions()[0], ex)
            mid_pos = ledger.open_positions()[0]
            assert mid_pos.thin_qty == Decimal("0.05")
            assert mid_pos.xyz_qty == Decimal("0.10")
            assert ledger.get_or_init_daily(today).halted is False

            await rt.execute_exit(pm, mid_pos, ex)
            assert ledger.open_positions() == []
            assert ledger.expected_net_coin_sizes() == {}
            assert ledger.get_or_init_daily(today).halted is False
            assert exec_cli.sent_batches[3][0]["s"] == "0.1"

        asyncio.run(_run())
    finally:
        ledger.close()


def test_serial_max_unhedged_usd_and_v1_config_compat(tmp_path: Path):
    # Legacy schema_version = 1 config without V2 keys loads cleanly
    raw = (REPO_ROOT / "config" / "hip3-arb-500-live.toml").read_text(encoding="utf-8")
    v1_lines = [
        ln
        for ln in raw.splitlines()
        if not any(
            ln.strip().startswith(k)
            for k in (
                "bulk_entry_edge_bps",
                "bulk_lead_lag_edge_bps",
                "bulk_min_l1_mult",
                "bulk_min_locked_edge_bps",
                "bulk_unwind_cooldown_secs",
                "bulk_fallback_serial_secs",
                "adverse_xyz_1s_block_bps",
                "min_hold_secs",
                "fast_profit_exit_bps",
                "alo_exit_enabled",
                "maker_fee_bps_per_leg",
                "alo_exit_edge_bps",
                "alo_late_exit_edge_bps",
                "alo_decay_hold_mins",
                "alo_max_touch_lag_bps",
                "alo_safety_buffer_bps",
                "alo_reprice_threshold_bps",
                "alo_min_reprice_ms",
                "alo_pullback_cooldown_ms",
                "alo_max_places_per_cycle",
                "min_rate_limit_headroom",
                "serial_thin_entry_slippage_bps",
                "serial_thin_exit_slippage_bps",
                "serial_xyz_hedge_slippage_bps",
                "high_edge_entry_bps",
                "high_edge_close_cost_bps",
                "rolling_loss_window_mins",
                "max_rolling_loss_usd",
            )
        )
    ]
    v1_cfg = tmp_path / "v1_compat.toml"
    v1_cfg.write_text("\n".join(v1_lines) + "\n", encoding="utf-8")
    v1_plan = load_hip3_arb_plan(v1_cfg)
    assert v1_plan.policy.min_hold_secs == 0
    assert v1_plan.policy.bulk_entry_edge_bps == v1_plan.limits.min_entry_edge_bps
    assert v1_plan.policy.high_edge_entry_bps == Decimal("9999.0")
    assert v1_plan.policy.high_edge_close_cost_bps == v1_plan.policy.close_cost_bps
    assert v1_plan.policy.rolling_loss_window_mins == 0
    assert v1_plan.policy.alo_safety_buffer_bps == Decimal("1.5")
    assert v1_plan.policy.alo_reprice_threshold_bps == Decimal("3.0")
    assert v1_plan.policy.alo_min_reprice_ms == 3000
    assert v1_plan.policy.alo_pullback_cooldown_ms == 0
    assert v1_plan.policy.alo_max_places_per_cycle == 0
    assert v1_plan.policy.min_rate_limit_headroom == 0
    assert v1_plan.limits.max_rolling_loss_usd == v1_plan.limits.max_daily_loss_usd

    bad_buf_cfg = tmp_path / "bad_alo_buf.toml"
    bad_buf_cfg.write_text(
        raw.replace('alo_safety_buffer_bps = "1.5"', 'alo_safety_buffer_bps = "12.0"'),
        encoding="utf-8",
    )
    with pytest.raises(Hip3ArbConfigError, match="alo_safety_buffer_bps"):
        load_hip3_arb_plan(bad_buf_cfg)

    # Tight max_unhedged_usd caps BOTH serial and non-atomic bulk entries so a single-leg fill never breaches max_unhedged_usd
    tight_cfg = _single_pair_runtime_cfg(tmp_path, "tight_unhedged")
    tight_txt = tight_cfg.read_text(encoding="utf-8").replace('max_unhedged_usd = "40"', 'max_unhedged_usd = "15"')
    tight_cfg.write_text(tight_txt, encoding="utf-8")
    plan = load_hip3_arb_plan(tight_cfg)

    too_tight_cfg = _single_pair_runtime_cfg(tmp_path, "too_tight_unhedged")
    too_tight_txt = too_tight_cfg.read_text(encoding="utf-8").replace('max_unhedged_usd = "40"', 'max_unhedged_usd = "8"')
    too_tight_cfg.write_text(too_tight_txt, encoding="utf-8")
    plan_small = load_hip3_arb_plan(too_tight_cfg)

    pm = _make_pair("ANTH_SHARE", "para")
    now_ms = 1796310000000
    now_utc = datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc)
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        daily = ledger.get_or_init_daily("2026-12-03")
        tc = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), now_ms)
        xc = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), now_ms)
        tq = BboQuote("para:ANTH", now_ms, now_ms, Decimal("99.90"), Decimal("5"), Decimal("100.00"), Decimal("5"))
        xq_serial = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.14"), Decimal("5"), Decimal("100.15"), Decimal("5"))
        xq_bulk = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.26"), Decimal("5"), Decimal("100.27"), Decimal("5"))

        dec_ser = evaluate_entry(
            pair_meta=pm,
            thin_quote=tq,
            xyz_quote=xq_serial,
            thin_ctx=tc,
            xyz_ctx=xc,
            xyz_prev_mid_1s=None,
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert dec_ser.approved and dec_ser.qty == Decimal("0.14")

        dec_blk = evaluate_entry(
            pair_meta=pm,
            thin_quote=tq,
            xyz_quote=xq_bulk,
            thin_ctx=tc,
            xyz_ctx=xc,
            xyz_prev_mid_1s=None,
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert dec_blk.approved and dec_blk.use_bulk is True and dec_blk.qty == Decimal("0.14")

        dec_declined = evaluate_entry(
            pair_meta=pm,
            thin_quote=tq,
            xyz_quote=xq_serial,
            thin_ctx=tc,
            xyz_ctx=xc,
            xyz_prev_mid_1s=None,
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan_small,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert not dec_declined.approved and dec_declined.reason == "insufficient_depth_or_min_notional"
    finally:
        ledger.close()


def test_paper_serial_ioc_limit_and_1s_momentum_via_on_pair_update(tmp_path: Path, monkeypatch):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "paper_and_1s"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        info = _FakeInfo()
        exec_cli = _FakeExec(responses=[])
        rt_live = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _check_1s_momentum():
            await rt_live.preflight(live_mode=True)
            pm = rt_live.pairs[0]
            now_ms = int(time.time() * 1000)
            rt_live.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), now_ms)
            rt_live.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), now_ms)
            # Drop happened at -850ms; -1200ms holds pre-drop 100.20 while -700ms already shows 100.14
            hist = rt_live.xyz_mid_hist["xyz:ANT"]
            hist.extend(
                [
                    (now_ms - 1200, Decimal("100.20")),
                    (now_ms - 850, Decimal("100.14")),
                    (now_ms - 700, Decimal("100.14")),
                ]
            )
            rt_live.quotes["para:ANTH"] = BboQuote("para:ANTH", now_ms, now_ms, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2"))
            rt_live.quotes["xyz:ANT"] = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.13"), Decimal("5"), Decimal("100.15"), Decimal("5"))
            await rt_live._on_pair_update(pm)
            assert len(exec_cli.sent_batches) == 0

        asyncio.run(_check_1s_momentum())

        # Paper serial IOC limit check: parallel +10bp move preserves spread but breaches +4bp thin buy limit
        rt_paper = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="",
            exec_client=None,
            execute_live=False,
        )

        async def _check_paper_ioc():
            await rt_paper.preflight(live_mode=False)
            pm = rt_paper.pairs[0]
            now_ms = int(time.time() * 1000)
            rt_paper.quotes["para:ANTH"] = BboQuote("para:ANTH", now_ms, now_ms, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2"))
            rt_paper.quotes["xyz:ANT"] = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.14"), Decimal("5"), Decimal("100.15"), Decimal("5"))

            async def _fake_sleep(_s: float):
                t2 = int(time.time() * 1000)
                rt_paper.quotes["para:ANTH"] = BboQuote("para:ANTH", t2, t2, Decimal("100.00"), Decimal("2"), Decimal("100.10"), Decimal("2"))
                rt_paper.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t2, t2, Decimal("100.24"), Decimal("5"), Decimal("100.25"), Decimal("5"))

            monkeypatch.setattr("src.hip3_arb.engine.asyncio.sleep", _fake_sleep)
            dec = EntryDecision(True, "ok", "buy_thin", Decimal("0.20"), Decimal("14.0"), Decimal("12.0"), Decimal("0"), Decimal("100.00"), Decimal("100.14"))
            await rt_paper.execute_entry(pm, dec)
            assert len(ledger.open_positions()) == 0

            # Seed an open position and verify serial exit thin IOC limit miss
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.20"),
                thin_qty=Decimal("0.20"),
                xyz_qty=Decimal("0.20"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=now_ms - 30000,
            )
            pos = ledger.open_positions()[0]
            rt_paper.quotes["para:ANTH"] = BboQuote("para:ANTH", now_ms, now_ms, Decimal("100.07"), Decimal("2"), Decimal("100.11"), Decimal("2"))
            rt_paper.quotes["xyz:ANT"] = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.02"), Decimal("5"), Decimal("100.04"), Decimal("5"))

            async def _fake_exit_sleep(_s: float):
                t2 = int(time.time() * 1000)
                rt_paper.quotes["para:ANTH"] = BboQuote("para:ANTH", t2, t2, Decimal("99.97"), Decimal("2"), Decimal("100.01"), Decimal("2"))
                rt_paper.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t2, t2, Decimal("99.92"), Decimal("5"), Decimal("99.94"), Decimal("5"))

            monkeypatch.setattr("src.hip3_arb.engine.asyncio.sleep", _fake_exit_sleep)
            from src.hip3_arb.engine import ExitDecision

            await rt_paper.execute_exit(pm, pos, ExitDecision(True, "fast_profit", Decimal("3.0"), Decimal("0")))
            assert len(ledger.open_positions()) == 1
            evs = [json.loads(ln) for ln in ledger.events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert any(e["kind"] == "paper_miss" and e.get("reason") == "thin_ioc_limit" for e in evs)
            assert any(e["kind"] == "paper_exit_miss" and e.get("reason") == "thin_ioc_limit" for e in evs)

        asyncio.run(_check_paper_ioc())
    finally:
        ledger.close()


class _ScriptedExec(_FakeExec):
    def __init__(self, outcomes: list[Any]):
        super().__init__(responses=[])
        self._outcomes = list(outcomes)

    async def send_bulk_orders(self, wires: list[dict[str, Any]]) -> BulkOrderOutcome:
        self.sent_batches.append(wires)
        nxt = self._outcomes.pop(0)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt


def test_lost_ack_and_halt_gate_blocks_exits_and_restarts(tmp_path: Path):
    # R2-1: Lost ack on initial serial entry thin IOC OR serial exit thin IOC records *_ERR, halts, sets reconciliation_lock
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "lost_ack"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        info = _FakeInfo()
        exec_cli = _ScriptedExec([asyncio.TimeoutError("entry thin timeout")])
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,  # type: ignore[arg-type]
            execute_live=True,
        )

        async def _run_entry_lost_ack():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt.pairs[0]
            rt.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_live)
            rt.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_live)
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.14"), Decimal("5"), Decimal("100.15"), Decimal("5"))
            dec = EntryDecision(True, "ok", "buy_thin", Decimal("0.20"), Decimal("14.0"), Decimal("12.0"), Decimal("0"), Decimal("100.00"), Decimal("100.14"))
            await rt.execute_entry(pm, dec)
            assert ledger.get_or_init_daily(today).halted is True
            assert ledger.reconciliation_lock() is not None
            assert ledger.recent_executions(1)[0]["action"] == "OPEN_SERIAL_THIN_ERR"
            # Subsequent _on_pair_update must not submit orders while locked
            await rt._on_pair_update(pm)
            assert len(exec_cli.sent_batches) == 1

        asyncio.run(_run_entry_lost_ack())
    finally:
        ledger.close()

    # R2-2: Exit xyz timeout with two 0.24 lots -> _on_pair_update does NOT retry after 3s cooldown;
    # and startup refuses both reconciliation_lock AND provisional unhedged lot matching exchange inventory
    plan2 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "exit_lock"))
    ledger2 = Hip3ArbLedger(plan2.state_path, plan2.log_dir)
    try:
        info2 = _FakeInfo()
        exec2 = _ScriptedExec(
            [
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.12"), Decimal("100.05"), 1, "filled"),), ()),
                asyncio.TimeoutError("xyz timeout on exit"),
            ]
        )
        rt2 = Hip3ArbRuntime(
            plan=plan2,
            info_client=info2,
            ledger=ledger2,
            account_address="0x" + "22" * 20,
            exec_client=exec2,  # type: ignore[arg-type]
            execute_live=True,
        )

        async def _run_exit_lock():
            await rt2.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            pm = rt2.pairs[0]
            for _ in range(2):
                ledger2.add_open_position(
                    pair="ANTH_SHARE",
                    group_name="para",
                    thin_coin="para:ANTH",
                    xyz_coin="xyz:ANT",
                    direction="buy_thin",
                    qty=Decimal("0.24"),
                    thin_qty=Decimal("0.24"),
                    xyz_qty=Decimal("0.24"),
                    thin_entry_px=Decimal("100.00"),
                    xyz_entry_px=Decimal("100.14"),
                    entry_edge_bps=Decimal("14.0"),
                    opened_ms=t_live - 30000,
                )
            rt2.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_live)
            rt2.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_live)
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.07"), Decimal("2"), Decimal("100.11"), Decimal("2"))
            rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.02"), Decimal("5"), Decimal("100.04"), Decimal("5"))

            await rt2._on_pair_update(pm)
            assert len(exec2.sent_batches) == 2
            assert ledger2.reconciliation_lock() is not None
            # Even after clearing 3s cooldown, _on_pair_update must send 0 further exit orders
            rt2.last_exit_attempt_ms.clear()
            await rt2._on_pair_update(pm)
            assert len(exec2.sent_batches) == 2

        asyncio.run(_run_exit_lock())

        # Refuses startup when reconciliation_lock is set or unhedged provisional row exists
        info2.exchange_sizes = {"para:ANTH": "0.36", "xyz:ANT": "-0.48"}
        with pytest.raises(RuntimeError, match="persistent reconciliation lock"):
            asyncio.run(rt2.preflight(live_mode=True, allow_positions=False))

        # Even if lock were cleared on a fresh DB containing an unhedged (0.12 / 0) row matching exchange, startup refuses!
        ledger2.clear_reconciliation_lock()
        ledger2.mark_all_open_flattened("test_reset", int(time.time() * 1000))
        ledger2.add_open_position(
            pair="ANTH_SHARE",
            group_name="para",
            thin_coin="para:ANTH",
            xyz_coin="xyz:ANT",
            direction="buy_thin",
            qty=Decimal("0"),
            thin_qty=Decimal("0.12"),
            xyz_qty=Decimal("0"),
            thin_entry_px=Decimal("100.0"),
            xyz_entry_px=Decimal("0"),
            entry_edge_bps=Decimal("14.0"),
            opened_ms=int(time.time() * 1000),
        )
        info2.exchange_sizes = {"para:ANTH": "0.12"}
        with pytest.raises(RuntimeError, match="unhedged lot"):
            asyncio.run(rt2.preflight(live_mode=True, allow_positions=False))
    finally:
        ledger2.close()

    # R2-1 exit thin IOC timeout
    plan3 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "exit_thin_timeout"))
    ledger3 = Hip3ArbLedger(plan3.state_path, plan3.log_dir)
    try:
        info3 = _FakeInfo()
        exec3 = _ScriptedExec([asyncio.TimeoutError("exit thin timeout")])
        rt3 = Hip3ArbRuntime(
            plan=plan3,
            info_client=info3,
            ledger=ledger3,
            account_address="0x" + "22" * 20,
            exec_client=exec3,  # type: ignore[arg-type]
            execute_live=True,
        )

        async def _run_exit_thin_lost():
            await rt3.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt3.pairs[0]
            ledger3.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.20"),
                thin_qty=Decimal("0.20"),
                xyz_qty=Decimal("0.20"),
                thin_entry_px=Decimal("100.0"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 30000,
            )
            rt3.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.07"), Decimal("2"), Decimal("100.11"), Decimal("2"))
            rt3.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.02"), Decimal("5"), Decimal("100.04"), Decimal("5"))
            from src.hip3_arb.engine import ExitDecision

            await rt3.execute_exit(pm, ledger3.open_positions()[0], ExitDecision(True, "fast_profit", Decimal("3.0"), Decimal("0")))
            assert ledger3.get_or_init_daily(today).halted is True
            assert ledger3.reconciliation_lock() is not None
            assert ledger3.recent_executions(1)[0]["action"] == "CLOSE_SERIAL_THIN_ERR"

        asyncio.run(_run_exit_thin_lost())
    finally:
        ledger3.close()


def test_recovery_timeout_preserves_earlier_partial_fill_entry_and_exit(tmp_path: Path):
    # R2-3: 0.24 thin -> RECOVER_CHASE_XYZ_1 fills 0.12 -> _2 times out -> OPEN row keeps 0.24 / 0.12!
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "rec_timeout_entry"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        info = _FakeInfo()
        err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "ioc")
        exec_cli = _ScriptedExec(
            [
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.24"), Decimal("100.0"), 11, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.12"), Decimal("100.14"), 12, "filled"),), ()),
                asyncio.TimeoutError("chase 2 timeout"),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,  # type: ignore[arg-type]
            execute_live=True,
        )

        async def _run():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt.pairs[0]
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.14"), Decimal("5"), Decimal("100.15"), Decimal("5"))
            dec = EntryDecision(True, "ok", "buy_thin", Decimal("0.24"), Decimal("14.0"), Decimal("12.0"), Decimal("0"), Decimal("100.00"), Decimal("100.14"))
            await rt.execute_entry(pm, dec)
            pos = ledger.open_positions()[0]
            assert pos.thin_qty == Decimal("0.24") and pos.xyz_qty == Decimal("0.12")
            assert ledger.get_or_init_daily(today).halted is True
            assert ledger.reconciliation_lock() is not None

        asyncio.run(_run())
    finally:
        ledger.close()

    # Exit: 0.24 / 0.24 -> thin closes 0.24, initial xyz fails -> RECOVER_CHASE_XYZ_1 closes 0.12 -> _2 times out -> 0 / 0.12
    plan2 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "rec_timeout_exit"))
    ledger2 = Hip3ArbLedger(plan2.state_path, plan2.log_dir)
    try:
        info2 = _FakeInfo()
        err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "ioc")
        exec2 = _ScriptedExec(
            [
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.24"), Decimal("100.05"), 21, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.12"), Decimal("100.04"), 22, "filled"),), ()),
                asyncio.TimeoutError("exit chase 2 timeout"),
            ]
        )
        rt2 = Hip3ArbRuntime(
            plan=plan2,
            info_client=info2,
            ledger=ledger2,
            account_address="0x" + "22" * 20,
            exec_client=exec2,  # type: ignore[arg-type]
            execute_live=True,
        )

        async def _run2():
            await rt2.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt2.pairs[0]
            ledger2.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.24"),
                thin_qty=Decimal("0.24"),
                xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.0"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 30000,
            )
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.07"), Decimal("2"), Decimal("100.11"), Decimal("2"))
            rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.02"), Decimal("5"), Decimal("100.04"), Decimal("5"))
            from src.hip3_arb.engine import ExitDecision

            await rt2.execute_exit(pm, ledger2.open_positions()[0], ExitDecision(True, "fast_profit", Decimal("3.0"), Decimal("0")))
            rem = ledger2.open_positions()[0]
            assert rem.thin_qty == Decimal("0") and rem.xyz_qty == Decimal("0.12")
            assert ledger2.get_or_init_daily(today).halted is True
            assert ledger2.reconciliation_lock() is not None

        asyncio.run(_run2())
    finally:
        ledger2.close()


def test_coarser_thin_step_exit_and_xyz_step_recovery(tmp_path: Path):
    # R2-4: thin_sz_dec=1 (0.1), xyz_sz_dec=2 (0.01)
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "coarse_thin"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        class _CoarseThinInfo(_FakeInfo):
            def meta(self, dex: str | None = None):
                if dex == "para":
                    return {"universe": [{"name": "para:ANTH", "szDecimals": 1, "onlyIsolated": True}]}
                return super().meta(dex)

        info = _CoarseThinInfo()
        err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "ioc")
        exec_cli = _FakeExec(
            responses=[
                # Case 1: valid (0.1, 0.09) closes 0.1 thin + 0.09 xyz without Size quantized to zero
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.1"), Decimal("100.05"), 1, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.09"), Decimal("100.04"), 2, "filled"),), ()),
                # Case 2: (0.2, 0.20) partial exit: thin closes 0.1, xyz fills 0.05 -> leaves (0.1, 0.15)
                # Must chase 0.05 on xyz (attempt 1 succeeds)!
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.1"), Decimal("100.05"), 3, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.05"), Decimal("100.04"), 4, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.05"), Decimal("100.04"), 5, "filled"),), ()),
                # Case 3: same leaving (0.1, 0.15) when chase fails -> must halt & lock!
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.1"), Decimal("100.05"), 6, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.05"), Decimal("100.04"), 7, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt.pairs[0]
            assert pm.thin_sz_dec == 1 and pm.xyz_sz_dec == 2
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.05"), Decimal("2"), Decimal("100.09"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.03"), Decimal("5"), Decimal("100.04"), Decimal("5"))
            from src.hip3_arb.engine import ExitDecision

            ex = ExitDecision(True, "fast_profit", Decimal("1.0"), Decimal("0"))

            # Case 1: (0.10, 0.09)
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.09"),
                thin_qty=Decimal("0.1"),
                xyz_qty=Decimal("0.09"),
                thin_entry_px=Decimal("100.0"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 30000,
            )
            await rt.execute_exit(pm, ledger.open_positions()[0], ex)
            assert ledger.open_positions() == []
            assert exec_cli.sent_batches[0][0]["s"] == "0.1"
            assert exec_cli.sent_batches[1][0]["s"] == "0.09"

            # Case 2: (0.2, 0.20) with 0.05 xyz partial -> chases remaining 0.05 cleanly
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.20"),
                thin_qty=Decimal("0.2"),
                xyz_qty=Decimal("0.20"),
                thin_entry_px=Decimal("100.0"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 30000,
            )
            await rt.execute_exit(pm, ledger.open_positions()[0], ex)
            pos2 = ledger.open_positions()[0]
            assert pos2.thin_qty == Decimal("0.1") and pos2.xyz_qty == Decimal("0.10")
            assert ledger.get_or_init_daily(today).halted is False

            # Case 3: if 0.05 xyz chase fails -> halts cleanly ($5 > $2)
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.20"),
                thin_qty=Decimal("0.2"),
                xyz_qty=Decimal("0.20"),
                thin_entry_px=Decimal("100.0"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 30000,
            )
            pos3 = [p for p in ledger.open_positions() if p.thin_qty == Decimal("0.2")][0]
            await rt.execute_exit(pm, pos3, ex)
            assert ledger.get_or_init_daily(today).halted is True
            assert ledger.reconciliation_lock() is not None

        asyncio.run(_run())
    finally:
        ledger.close()


def test_serial_exit_unhedged_cap_partial_pnl_and_flatten_identity(tmp_path: Path):
    # R2-5 + R2-6: max_unhedged_usd caps exit slice; thin-only partial close books exact PnL & fee
    cfg_p = _single_pair_runtime_cfg(tmp_path, "exit_cap_pnl")
    cfg_p.write_text(
        cfg_p.read_text(encoding="utf-8").replace('max_unhedged_usd = "40"', 'max_unhedged_usd = "15"'),
        encoding="utf-8",
    )
    plan = load_hip3_arb_plan(cfg_p)
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        info = _FakeInfo()
        exec_cli = _FakeExec(
            responses=[
                # Test R2-5: $24 lot (0.24 @ 100.05) capped at 0.14 ($14.01 <= $15), then remaining 0.10 closed cleanly
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.14"), Decimal("100.05"), 1, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.14"), Decimal("100.04"), 2, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.10"), Decimal("100.05"), 3, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.10"), Decimal("100.04"), 4, "filled"),), ()),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run_r25():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            pm = rt.pairs[0]
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.24"),
                thin_qty=Decimal("0.24"),
                xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.0"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 30000,
            )
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.05"), Decimal("5"), Decimal("100.09"), Decimal("5"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.03"), Decimal("5"), Decimal("100.04"), Decimal("5"))
            from src.hip3_arb.engine import ExitDecision

            ex = ExitDecision(True, "fast_profit", Decimal("1.0"), Decimal("0"))
            await rt.execute_exit(pm, ledger.open_positions()[0], ex)
            assert exec_cli.sent_batches[0][0]["s"] == "0.14"
            await rt.execute_exit(pm, ledger.open_positions()[0], ex)
            assert exec_cli.sent_batches[2][0]["s"] == "0.1"
            assert ledger.open_positions() == []

        asyncio.run(_run_r25())
    finally:
        ledger.close()

    # R2-6 exact partial-leg PnL & fee accounting with asym xyz_sz_dec=1 (deferred xyz on 0.05 thin close)
    plan2 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "partial_pnl"))
    ledger2 = Hip3ArbLedger(plan2.state_path, plan2.log_dir)
    try:
        class _AsymPnlInfo(_FakeInfo):
            def meta(self, dex: str | None = None):
                if dex == "xyz":
                    return {"universe": [{"name": "xyz:ANT", "szDecimals": 1, "onlyIsolated": False}]}
                return super().meta(dex)

        info2 = _AsymPnlInfo()
        exec2 = _FakeExec(
            responses=[
                # Exit #1: thin closes 0.05 @ 100.05, xyz deferred (0.1 step)
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.05"), Decimal("100.05"), 11, "filled"),), ()),
                # Exit #2: thin closes 0.15 @ 100.05, xyz closes 0.2 @ 100.04
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.15"), Decimal("100.05"), 12, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.2"), Decimal("100.04"), 13, "filled"),), ()),
            ]
        )
        rt2 = Hip3ArbRuntime(
            plan=plan2,
            info_client=info2,
            ledger=ledger2,
            account_address="0x" + "22" * 20,
            exec_client=exec2,
            execute_live=True,
        )

        async def _run_r26():
            await rt2.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt2.pairs[0]
            ledger2.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.20"),
                thin_qty=Decimal("0.20"),
                xyz_qty=Decimal("0.20"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 30000,
            )
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.05"), Decimal("5"), Decimal("100.09"), Decimal("5"))
            rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.03"), Decimal("5"), Decimal("100.04"), Decimal("5"))
            from src.hip3_arb.engine import ExitDecision

            ex = ExitDecision(True, "fast_profit", Decimal("1.0"), Decimal("0"))
            await rt2.execute_exit(pm, ledger2.open_positions()[0], ex)
            ds1 = ledger2.get_or_init_daily(today)
            assert ds1.realized_pnl_usd != Decimal("0") and ds1.est_fees_usd > Decimal("0")
            await rt2.execute_exit(pm, ledger2.open_positions()[0], ex)
            ds2 = ledger2.get_or_init_daily(today)
            # Exact analytical PnL & fee across full 0.20 round-trip
            expected_gross = (Decimal("100.05") - Decimal("100.00")) * Decimal("0.20") + (Decimal("100.14") - Decimal("100.04")) * Decimal("0.20")
            expected_ntl = (Decimal("100.00") + Decimal("100.05") + Decimal("100.14") + Decimal("100.04")) * Decimal("0.20")
            expected_fee = expected_ntl * plan2.policy.taker_fee_bps_per_leg / Decimal("10000")
            assert ds2.est_fees_usd == expected_fee
            assert ds2.realized_pnl_usd == expected_gross - expected_fee

        asyncio.run(_run_r26())
    finally:
        ledger2.close()

    # R2-7: Old io:SNDK row preserved even when SNDK is tracked on para (para:SNDK)
    para_sndk_cfg = _single_pair_runtime_cfg(tmp_path, "flatten_sndk")
    para_sndk_cfg.write_text(
        para_sndk_cfg.read_text(encoding="utf-8").replace('para_pairs = ["ANTH_SHARE"]', 'para_pairs = ["ANTH_SHARE", "SNDK"]'),
        encoding="utf-8",
    )
    plan3 = load_hip3_arb_plan(para_sndk_cfg)
    ledger3 = Hip3ArbLedger(plan3.state_path, plan3.log_dir)
    try:
        class _ParaSndkInfo(_FakeInfo):
            def meta(self, dex: str | None = None):
                if dex == "xyz":
                    return {
                        "universe": [
                            {"name": "xyz:ANT", "szDecimals": 2, "onlyIsolated": False},
                            {"name": "xyz:SNDK", "szDecimals": 2, "onlyIsolated": False},
                        ]
                    }
                if dex == "para":
                    return {
                        "universe": [
                            {"name": "para:ANTH", "szDecimals": 2, "onlyIsolated": True},
                            {"name": "para:SNDK", "szDecimals": 2, "onlyIsolated": True},
                        ]
                    }
                return super().meta(dex)

        info3 = _ParaSndkInfo()
        info3.exchange_sizes = {"io:SNDK": "0.50", "xyz:SNDK": "-0.50"}
        ledger3.add_open_position(
            pair="SNDK",
            group_name="io",
            thin_coin="io:SNDK",
            xyz_coin="xyz:SNDK",
            direction="buy_thin",
            qty=Decimal("0.50"),
            thin_qty=Decimal("0.50"),
            xyz_qty=Decimal("0.50"),
            thin_entry_px=Decimal("20.0"),
            xyz_entry_px=Decimal("20.04"),
            entry_edge_bps=Decimal("20.0"),
            opened_ms=int(time.time() * 1000) - 60000,
        )
        exec3_sndk = _FakeExec(responses=[])
        rt3 = Hip3ArbRuntime(
            plan=plan3,
            info_client=info3,
            ledger=ledger3,
            account_address="0x" + "22" * 20,
            exec_client=exec3_sndk,
            execute_live=True,
        )
        assert asyncio.run(rt3.flatten_all(retry_delay_s=0.0)) == 1
        assert exec3_sndk.sent_batches == []  # shared xyz:SNDK hedge NEVER closed
        assert [p.thin_coin for p in ledger3.open_positions()] == ["io:SNDK"]
        assert asyncio.run(rt3.flatten_all(retry_delay_s=0.0)) == 1
        assert exec3_sndk.sent_batches == []
        assert [p.thin_coin for p in ledger3.open_positions()] == ["io:SNDK"]
    finally:
        ledger3.close()


def test_ws_no_resend_concurrent_reservation_and_startup_imbalance(tmp_path: Path, monkeypatch):
    # R3-P1-1: Uncertain ws.send failure must NOT re-sign/resend a second order with new nonce
    from src.hip3_arb.hl_wire import WsExecClient

    cli_ws = WsExecClient(TEST_PK, heartbeat_secs=20.0)

    class _ResettingWs:
        closed = False

        def __init__(self):
            self.send_calls = 0

        async def send(self, _frame: str) -> None:
            self.send_calls += 1
            raise ConnectionResetError("connection reset after write")

    fake_ws = _ResettingWs()
    cli_ws._ws = fake_ws
    connect_calls = 0

    async def _fake_connect() -> None:
        nonlocal connect_calls
        connect_calls += 1

    cli_ws.connect = _fake_connect  # type: ignore[method-assign]
    wire = build_order_wire(180031, True, "100", "0.2", False, "Ioc")
    with pytest.raises(ConnectionResetError):
        asyncio.run(cli_ws.send_bulk_orders([wire]))
    assert fake_ws.send_calls == 1
    assert connect_calls == 0
    assert cli_ws._ws is None

    # R3-P1-2: Concurrent pair updates must respect max_unhedged_usd (serial) and max_concurrent_pairs (bulk)
    cfg_multi = _single_pair_runtime_cfg(tmp_path, "concurrent_cap")
    cfg_multi.write_text(
        cfg_multi.read_text(encoding="utf-8")
        .replace('para_pairs = ["ANTH_SHARE"]', 'para_pairs = ["ANTH_SHARE", "NET", "IREN", "TTWO", "AVGO"]')
        .replace('max_concurrent_pairs = 5', 'max_concurrent_pairs = 4'),
        encoding="utf-8",
    )
    plan = load_hip3_arb_plan(cfg_multi)
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        class _MultiInfo(_FakeInfo):
            def meta(self, dex: str | None = None):
                names = ["ANT", "NET", "IREN", "TTWO", "AVGO"]
                if dex == "xyz":
                    return {"universe": [{"name": f"xyz:{n}", "szDecimals": 2, "onlyIsolated": False} for n in names]}
                if dex == "para":
                    return {
                        "universe": [
                            {"name": f"para:{'ANTH' if n == 'ANT' else n}", "szDecimals": 2, "onlyIsolated": True}
                            for n in names
                        ]
                    }
                return super().meta(dex)

        info = _MultiInfo()
        serial_submitted = 0
        bulk_submitted = 0

        class _BarrierExec(_FakeExec):
            async def send_bulk_orders(self, wires: list[dict[str, Any]]) -> BulkOrderOutcome:
                nonlocal serial_submitted, bulk_submitted
                if len(wires) == 1:
                    serial_submitted += 1
                else:
                    bulk_submitted += 1
                await asyncio.sleep(0.05)
                self.sent_batches.append(wires)
                if len(wires) == 1:
                    return BulkOrderOutcome(True, "ok", 10.0, (LegFillResult(Decimal("0.25"), Decimal("100.0"), 1, "filled"),), ())
                return BulkOrderOutcome(
                    True,
                    "ok",
                    10.0,
                    (
                        LegFillResult(Decimal("0.25"), Decimal("100.0"), 1, "filled"),
                        LegFillResult(Decimal("0.25"), Decimal("100.20"), 2, "filled"),
                    ),
                    ({"filled": {}}, {"filled": {}}),
                )

        exec_cli = _BarrierExec(responses=[])
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run_concurrent():
            await rt.preflight(live_mode=True)
            # Pin wall-clock to weekday US RTH so 14bp serial entry is deterministic on weekends
            t_live = int(datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc).timestamp() * 1000)
            monkeypatch.setattr("src.hip3_arb.engine.time.time", lambda: t_live / 1000.0)
            for pm in rt.pairs:
                rt.ctxs[pm.thin_coin] = AssetCtx(pm.thin_coin, Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_live)
                rt.ctxs[pm.xyz_coin] = AssetCtx(pm.xyz_coin, Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_live)
                rt.quotes[pm.thin_coin] = BboQuote(pm.thin_coin, t_live, t_live, Decimal("99.90"), Decimal("5"), Decimal("100.00"), Decimal("5"))
                rt.quotes[pm.xyz_coin] = BboQuote(pm.xyz_coin, t_live, t_live, Decimal("100.14"), Decimal("5"), Decimal("100.15"), Decimal("5"))

            # Serial (14bp, $25 each) vs max_unhedged_usd=$40 -> at most 1 concurrent serial pair (2 single-leg wires: thin + xyz)
            await asyncio.gather(*(rt._on_pair_update(pm) for pm in rt.pairs))
            assert serial_submitted == 2 and len(ledger.open_positions()) == 1

            # Clear and test 5 concurrent bulk entries (>=25bp) vs max_concurrent_pairs=4
            ledger.mark_all_open_flattened("reset", t_live)
            rt.last_pair_action_ms.clear()
            for pm in rt.pairs:
                rt.quotes[pm.xyz_coin] = BboQuote(pm.xyz_coin, t_live, t_live, Decimal("100.26"), Decimal("5"), Decimal("100.27"), Decimal("5"))
            await asyncio.gather(*(rt._on_pair_update(pm) for pm in rt.pairs))
            assert bulk_submitted == 4 and len(ledger.open_positions()) == 4

        asyncio.run(_run_concurrent())
    finally:
        ledger.close()

    # R3-P1-3: Interrupted recovery leaving (0.24, 0.12) both nonzero must be blocked on startup preflight
    plan3 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "interrupted_rec_start"))
    ledger3 = Hip3ArbLedger(plan3.state_path, plan3.log_dir)
    try:
        ledger3.add_open_position(
            pair="ANTH_SHARE",
            group_name="para",
            thin_coin="para:ANTH",
            xyz_coin="xyz:ANT",
            direction="buy_thin",
            qty=Decimal("0.12"),
            thin_qty=Decimal("0.24"),
            xyz_qty=Decimal("0.12"),
            thin_entry_px=Decimal("100.0"),
            xyz_entry_px=Decimal("100.14"),
            entry_edge_bps=Decimal("14.0"),
            opened_ms=int(time.time() * 1000) - 30000,
        )
        info3 = _FakeInfo()
        info3.exchange_sizes = {"para:ANTH": "0.24", "xyz:ANT": "-0.12"}
        rt3 = Hip3ArbRuntime(
            plan=plan3,
            info_client=info3,
            ledger=ledger3,
            account_address="0x" + "22" * 20,
            exec_client=_FakeExec(responses=[]),
            execute_live=True,
        )
        with pytest.raises(RuntimeError, match="unhedged lot"):
            asyncio.run(rt3.preflight(live_mode=True, allow_positions=False))
    finally:
        ledger3.close()


def test_serial_exit_carried_imbalance_recovery_pnl_stale_exit_and_open_orders_flatten(tmp_path: Path):
    # R3-P2-1: Carried imbalance shrinks exit slice; zero-step fit aborts instead of exceeding max_unhedged_usd
    cfg_cap = _single_pair_runtime_cfg(tmp_path, "carried_imbalance")
    cfg_cap.write_text(
        cfg_cap.read_text(encoding="utf-8").replace('max_unhedged_usd = "40"', 'max_unhedged_usd = "15"'),
        encoding="utf-8",
    )
    plan = load_hip3_arb_plan(cfg_cap)
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        info = _FakeInfo()
        exec_cli = _FakeExec(
            responses=[
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.09"), Decimal("100.05"), 1, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.14"), Decimal("100.04"), 2, "filled"),), ()),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run_cap():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            pm = rt.pairs[0]
            # 0.15 / 0.20 already carries 0.05 excess ($5.00) -> max_unhedged_usd=$15 leaves $10.00 -> 0.09 thin max!
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.15"),
                thin_qty=Decimal("0.15"),
                xyz_qty=Decimal("0.20"),
                thin_entry_px=Decimal("100.0"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 30000,
            )
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.05"), Decimal("5"), Decimal("100.09"), Decimal("5"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.03"), Decimal("5"), Decimal("100.04"), Decimal("5"))
            from src.hip3_arb.engine import ExitDecision

            ex = ExitDecision(True, "fast_profit", Decimal("1.0"), Decimal("0"))
            await rt.execute_exit(pm, ledger.open_positions()[0], ex)
            assert exec_cli.sent_batches[0][0]["s"] == "0.09"

            # Coarser $20 thin step (szDec=1 @ $200) under $15 limit must skip serial exit instead of overshooting
            pm_coarse = PairMeta("ANTH_SHARE", "para", "para:ANTH", "xyz:ANT", 180031, 110138, 1, 2, True, False)
            ledger.mark_all_open_flattened("reset", t_live)
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.1"),
                thin_qty=Decimal("0.1"),
                xyz_qty=Decimal("0.10"),
                thin_entry_px=Decimal("200.0"),
                xyz_entry_px=Decimal("200.30"),
                entry_edge_bps=Decimal("15.0"),
                opened_ms=t_live - 30000,
            )
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("200.10"), Decimal("5"), Decimal("200.20"), Decimal("5"))
            batches_before = len(exec_cli.sent_batches)
            await rt.execute_exit(pm_coarse, ledger.open_positions()[0], ex)
            assert len(exec_cli.sent_batches) == batches_before

        asyncio.run(_run_cap())
    finally:
        ledger.close()

    # R3-P2-2: Exit timeout after recovery fill AND full entry unwind must both book realized PnL & fees
    plan2 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "rec_pnl"))
    ledger2 = Hip3ArbLedger(plan2.state_path, plan2.log_dir)
    try:
        info2 = _FakeInfo()
        err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "ioc")
        exec2 = _ScriptedExec(
            [
                # 1) Exit: 0.24 thin @ 100.05, xyz err -> RECOVER_CHASE_XYZ_1 fills 0.12 @ 100.04 -> _2 times out
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.24"), Decimal("100.05"), 11, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.12"), Decimal("100.04"), 12, "filled"),), ()),
                asyncio.TimeoutError("chase 2 timeout"),
                # 2) Full entry unwind: 0.24 thin buys @ 100.02, xyz misses, chase x2 err, unwind sells @ 100.00
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.24"), Decimal("100.02"), 21, "filled"), err_leg), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.24"), Decimal("100.00"), 22, "filled"),), ()),
            ]
        )
        rt2 = Hip3ArbRuntime(
            plan=plan2,
            info_client=info2,
            ledger=ledger2,
            account_address="0x" + "22" * 20,
            exec_client=exec2,  # type: ignore[arg-type]
            execute_live=True,
        )

        async def _run_pnl():
            await rt2.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt2.pairs[0]
            ledger2.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.24"),
                thin_qty=Decimal("0.24"),
                xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 30000,
            )
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.05"), Decimal("5"), Decimal("100.09"), Decimal("5"))
            rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.03"), Decimal("5"), Decimal("100.04"), Decimal("5"))
            from src.hip3_arb.engine import ExitDecision

            await rt2.execute_exit(pm, ledger2.open_positions()[0], ExitDecision(True, "fast_profit", Decimal("1.0"), Decimal("0")))
            ds_after_exit = ledger2.get_or_init_daily(today)
            assert ds_after_exit.est_fees_usd > Decimal("0") and ds_after_exit.realized_pnl_usd != Decimal("0")

            # Unwound bulk entry adds negative unwind PnL + fees
            pnl_before = ds_after_exit.realized_pnl_usd
            fee_before = ds_after_exit.est_fees_usd
            dec_unw = EntryDecision(True, "ok", "buy_thin", Decimal("0.24"), Decimal("26.0"), Decimal("12.5"), Decimal("0"), Decimal("100.02"), Decimal("100.28"))
            await rt2.execute_entry(pm, dec_unw)
            ds_after_unw = ledger2.get_or_init_daily(today)
            assert ds_after_unw.est_fees_usd > fee_before
            assert ds_after_unw.realized_pnl_usd < pnl_before

        asyncio.run(_run_pnl())
    finally:
        ledger2.close()

    # R3-P2-3 + R3-P2-4: Stale quote blocks live exit; open_orders blocks flatten lock release
    plan3 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "stale_exit_oo"))
    ledger3 = Hip3ArbLedger(plan3.state_path, plan3.log_dir)
    try:
        info3 = _FakeInfo()
        info3.open_orders_list = [{"coin": "para:ANTH", "oid": 999}]
        ledger3.set_reconciliation_lock("prior_halt")
        exec3 = _FakeExec(responses=[])
        rt3 = Hip3ArbRuntime(
            plan=plan3,
            info_client=info3,
            ledger=ledger3,
            account_address="0x" + "22" * 20,
            exec_client=exec3,
            execute_live=True,
        )
        t_now = int(time.time() * 1000)
        pm = _make_pair("ANTH_SHARE", "para")
        ledger3.add_open_position(
            pair="ANTH_SHARE",
            group_name="para",
            thin_coin="para:ANTH",
            xyz_coin="xyz:ANT",
            direction="buy_thin",
            qty=Decimal("0.20"),
            thin_qty=Decimal("0.20"),
            xyz_qty=Decimal("0.20"),
            thin_entry_px=Decimal("100.00"),
            xyz_entry_px=Decimal("100.14"),
            entry_edge_bps=Decimal("14.0"),
            opened_ms=t_now - 30000,
        )
        pos3 = ledger3.open_positions()[0]
        tq_fresh = BboQuote("para:ANTH", t_now, t_now, Decimal("100.07"), Decimal("2"), Decimal("100.11"), Decimal("2"))
        xq_stale = BboQuote("xyz:ANT", t_now - 60000, t_now - 60000, Decimal("100.00"), Decimal("5"), Decimal("100.02"), Decimal("5"))
        tc = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_now)
        xc = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_now)
        ex_stale, _ = evaluate_exit(pos=pos3, thin_quote=tq_fresh, xyz_quote=xq_stale, thin_ctx=tc, xyz_ctx=xc, now_ms=t_now, plan=plan3)
        assert not ex_stale.should_exit and ex_stale.reason == "stale_bbo"

        # flatten_all with open working order must keep lock and return 1
        assert asyncio.run(rt3.flatten_all(retry_delay_s=0.0)) == 1
        assert ledger3.reconciliation_lock() == "prior_halt"
    finally:
        ledger3.close()


def test_v21_dst_session_exit_whipsaw_and_high_edge_turnover(tmp_path: Path):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "v21_rules"))

    # 1. DST-aware America/New_York RTH (09:30-16:00 ET) vs offhours vs CST weekend
    # Winter EST (UTC-5): 2026-12-03 Thursday -> RTH is 14:30-21:00 UTC
    assert session_entry_threshold(datetime(2026, 12, 3, 14, 29, tzinfo=timezone.utc), plan, "para") == (Decimal("13.5"), False)
    assert session_entry_threshold(datetime(2026, 12, 3, 14, 30, tzinfo=timezone.utc), plan, "para") == (Decimal("12.5"), False)
    assert session_entry_threshold(datetime(2026, 12, 3, 20, 59, tzinfo=timezone.utc), plan, "para") == (Decimal("12.5"), False)
    assert session_entry_threshold(datetime(2026, 12, 3, 21, 0, tzinfo=timezone.utc), plan, "para") == (Decimal("13.5"), False)

    # Summer EDT (UTC-4): 2026-07-02 Thursday -> RTH is 13:30-20:00 UTC
    assert session_entry_threshold(datetime(2026, 7, 2, 13, 29, tzinfo=timezone.utc), plan, "para") == (Decimal("13.5"), False)
    assert session_entry_threshold(datetime(2026, 7, 2, 13, 30, tzinfo=timezone.utc), plan, "para") == (Decimal("12.5"), False)
    assert session_entry_threshold(datetime(2026, 7, 2, 19, 59, tzinfo=timezone.utc), plan, "para") == (Decimal("12.5"), False)
    assert session_entry_threshold(datetime(2026, 7, 2, 20, 0, tzinfo=timezone.utc), plan, "para") == (Decimal("13.5"), False)

    # Weekend (Sat 08:00 CST = 2026-12-05 00:00 UTC)
    assert session_entry_threshold(datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc), plan, "para") == (Decimal("15.0"), True)

    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        now_ms = 1796310000000
        tc = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), now_ms)
        xc = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), now_ms)

        # 2. fast_profit blocked at 19s (< min_hold_secs=20s), allowed at 20s
        pid_buy = ledger.add_open_position(
            pair="ANTH_SHARE",
            group_name="para",
            thin_coin="para:ANTH",
            xyz_coin="xyz:ANT",
            direction="buy_thin",
            qty=Decimal("0.20"),
            thin_qty=Decimal("0.20"),
            xyz_qty=Decimal("0.20"),
            thin_entry_px=Decimal("100.00"),
            xyz_entry_px=Decimal("100.14"),
            entry_edge_bps=Decimal("14.0"),
            opened_ms=now_ms - 19000,
        )
        pos_buy = ledger.open_positions()[0]
        assert pos_buy.id == pid_buy
        tq_fp = BboQuote("para:ANTH", now_ms, now_ms, Decimal("100.03"), Decimal("2"), Decimal("100.06"), Decimal("2"))
        xq_fp = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("99.99"), Decimal("5"), Decimal("100.00"), Decimal("5"))
        ex_19, _ = evaluate_exit(pos=pos_buy, thin_quote=tq_fp, xyz_quote=xq_fp, thin_ctx=tc, xyz_ctx=xc, now_ms=now_ms, plan=plan)
        assert not ex_19.should_exit and ex_19.reason == "hold"

        t_20 = now_ms + 1000
        tq_fp20 = BboQuote("para:ANTH", t_20, t_20, Decimal("100.03"), Decimal("2"), Decimal("100.06"), Decimal("2"))
        xq_fp20 = BboQuote("xyz:ANT", t_20, t_20, Decimal("99.99"), Decimal("5"), Decimal("100.00"), Decimal("5"))
        ex_20, _ = evaluate_exit(pos=pos_buy, thin_quote=tq_fp20, xyz_quote=xq_fp20, thin_ctx=tc, xyz_ctx=xc, now_ms=t_20, plan=plan)
        assert ex_20.should_exit and ex_20.reason == "fast_profit"

        # 3. Adverse 1s xyz momentum (>= 4bp) blocks fast_profit & converged on buy_thin (xyz jumped +5bp)
        #    but NEVER blocks neg_funding_exit, max_hold, or max_hold_emergency
        ex_fp_blk, _ = evaluate_exit(
            pos=pos_buy,
            thin_quote=tq_fp20,
            xyz_quote=xq_fp20,
            thin_ctx=tc,
            xyz_ctx=xc,
            now_ms=t_20,
            plan=plan,
            xyz_prev_mid_1s=Decimal("99.94"),  # mid jumped from 99.94 -> 99.995 (+5.5bp)
        )
        assert not ex_fp_blk.should_exit and ex_fp_blk.reason == "adverse_xyz_momentum"

        tq_conv = BboQuote("para:ANTH", t_20, t_20, Decimal("100.00"), Decimal("2"), Decimal("100.04"), Decimal("2"))
        xq_conv = BboQuote("xyz:ANT", t_20, t_20, Decimal("99.995"), Decimal("5"), Decimal("100.005"), Decimal("5"))
        ex_cv_blk, _ = evaluate_exit(
            pos=pos_buy,
            thin_quote=tq_conv,
            xyz_quote=xq_conv,
            thin_ctx=tc,
            xyz_ctx=xc,
            now_ms=t_20,
            plan=plan,
            xyz_prev_mid_1s=Decimal("99.94"),
        )
        assert not ex_cv_blk.should_exit and ex_cv_blk.reason == "adverse_xyz_momentum"

        # Favorable xyz move (-5bp for buy_thin exit) does NOT block
        ex_cv_fav, _ = evaluate_exit(
            pos=pos_buy,
            thin_quote=tq_conv,
            xyz_quote=xq_conv,
            thin_ctx=tc,
            xyz_ctx=xc,
            now_ms=t_20,
            plan=plan,
            xyz_prev_mid_1s=Decimal("100.06"),
        )
        assert ex_cv_fav.should_exit and ex_cv_fav.reason == "converged"

        # neg_funding_exit and max_hold bypass adverse xyz momentum gate
        t_5h = now_ms + 5 * 3600 * 1000
        ledger.update_neg_funding_since(pid_buy, t_5h - 3 * 3600 * 1000)
        pos_nf = ledger.open_positions()[0]
        tc_neg = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00010"), t_5h)
        xc_neg = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.0"), t_5h)
        tq_nf = BboQuote("para:ANTH", t_5h, t_5h, Decimal("100.00"), Decimal("2"), Decimal("100.05"), Decimal("2"))
        xq_nf = BboQuote("xyz:ANT", t_5h, t_5h, Decimal("100.025"), Decimal("5"), Decimal("100.035"), Decimal("5"))
        ex_nf, _ = evaluate_exit(
            pos=pos_nf,
            thin_quote=tq_nf,
            xyz_quote=xq_nf,
            thin_ctx=tc_neg,
            xyz_ctx=xc_neg,
            now_ms=t_5h,
            plan=plan,
            xyz_prev_mid_1s=Decimal("99.95"),
        )
        assert ex_nf.should_exit and ex_nf.reason == "neg_funding_exit"

        t_25h = now_ms + 25 * 3600 * 1000
        tq_mh = BboQuote("para:ANTH", t_25h, t_25h, Decimal("100.00"), Decimal("2"), Decimal("100.05"), Decimal("2"))
        xq_mh = BboQuote("xyz:ANT", t_25h, t_25h, Decimal("100.06"), Decimal("5"), Decimal("100.07"), Decimal("5"))
        ex_mh, _ = evaluate_exit(
            pos=pos_nf,
            thin_quote=tq_mh,
            xyz_quote=xq_mh,
            thin_ctx=tc,
            xyz_ctx=xc,
            now_ms=t_25h,
            plan=plan,
            xyz_prev_mid_1s=Decimal("99.95"),
        )
        assert ex_mh.should_exit and ex_mh.reason == "max_hold"

        # sell_thin exit (selling long xyz): xyz drop >= 4bp blocks, xyz rise allows
        ledger.mark_all_open_flattened("reset", t_20)
        ledger.add_open_position(
            pair="ANTH_SHARE",
            group_name="para",
            thin_coin="para:ANTH",
            xyz_coin="xyz:ANT",
            direction="sell_thin",
            qty=Decimal("0.20"),
            thin_qty=Decimal("0.20"),
            xyz_qty=Decimal("0.20"),
            thin_entry_px=Decimal("100.14"),
            xyz_entry_px=Decimal("100.00"),
            entry_edge_bps=Decimal("14.0"),
            opened_ms=t_20 - 30000,
        )
        pos_sell = ledger.open_positions()[0]
        tq_st = BboQuote("para:ANTH", t_20, t_20, Decimal("99.96"), Decimal("2"), Decimal("100.00"), Decimal("2"))
        xq_st = BboQuote("xyz:ANT", t_20, t_20, Decimal("100.03"), Decimal("5"), Decimal("100.04"), Decimal("5"))
        ex_st_blk, _ = evaluate_exit(
            pos=pos_sell,
            thin_quote=tq_st,
            xyz_quote=xq_st,
            thin_ctx=tc,
            xyz_ctx=xc,
            now_ms=t_20,
            plan=plan,
            xyz_prev_mid_1s=Decimal("100.09"),  # mid dropped ~5.5bp -> adverse for selling xyz
        )
        assert not ex_st_blk.should_exit and ex_st_blk.reason == "adverse_xyz_momentum"
        ex_st_ok, _ = evaluate_exit(
            pos=pos_sell,
            thin_quote=tq_st,
            xyz_quote=xq_st,
            thin_ctx=tc,
            xyz_ctx=xc,
            now_ms=t_20,
            plan=plan,
            xyz_prev_mid_1s=Decimal("99.98"),  # mid rose ~5.5bp -> favorable for selling xyz
        )
        assert ex_st_ok.should_exit and ex_st_ok.reason == "fast_profit"

        # 4. High-edge accelerated convergence: entry_edge >= 14.0 closes at -2.2bp, while 12.6bp holds
        ledger.mark_all_open_flattened("reset", t_20)
        ledger.add_open_position(
            pair="ANTH_SHARE",
            group_name="para",
            thin_coin="para:ANTH",
            xyz_coin="xyz:ANT",
            direction="buy_thin",
            qty=Decimal("0.20"),
            thin_qty=Decimal("0.20"),
            xyz_qty=Decimal("0.20"),
            thin_entry_px=Decimal("100.00"),
            xyz_entry_px=Decimal("100.14"),
            entry_edge_bps=Decimal("14.0"),
            opened_ms=t_20 - 30000,
        )
        ledger.add_open_position(
            pair="ANTH_SHARE",
            group_name="para",
            thin_coin="para:ANTH",
            xyz_coin="xyz:ANT",
            direction="buy_thin",
            qty=Decimal("0.20"),
            thin_qty=Decimal("0.20"),
            xyz_qty=Decimal("0.20"),
            thin_entry_px=Decimal("100.00"),
            xyz_entry_px=Decimal("100.126"),
            entry_edge_bps=Decimal("12.6"),
            opened_ms=t_20 - 30000,
        )
        pos_hi, pos_lo = ledger.open_positions()
        tq_m22 = BboQuote("para:ANTH", t_20, t_20, Decimal("100.00"), Decimal("2"), Decimal("100.05"), Decimal("2"))
        xq_m22 = BboQuote("xyz:ANT", t_20, t_20, Decimal("100.012"), Decimal("5"), Decimal("100.022"), Decimal("5"))
        ex_hi, _ = evaluate_exit(pos=pos_hi, thin_quote=tq_m22, xyz_quote=xq_m22, thin_ctx=tc, xyz_ctx=xc, now_ms=t_20, plan=plan)
        ex_lo, _ = evaluate_exit(pos=pos_lo, thin_quote=tq_m22, xyz_quote=xq_m22, thin_ctx=tc, xyz_ctx=xc, now_ms=t_20, plan=plan)
        assert ex_hi.should_exit and ex_hi.reason == "converged"
        assert not ex_lo.should_exit and ex_lo.reason == "hold"

        xq_m08 = BboQuote("xyz:ANT", t_20, t_20, Decimal("99.998"), Decimal("5"), Decimal("100.008"), Decimal("5"))
        ex_lo_ok, _ = evaluate_exit(pos=pos_lo, thin_quote=tq_m22, xyz_quote=xq_m08, thin_ctx=tc, xyz_ctx=xc, now_ms=t_20, plan=plan)
        assert ex_lo_ok.should_exit and ex_lo_ok.reason == "converged"
    finally:
        ledger.close()


def test_v21_sub10_dust_lot_deferral_piggyback_and_full_bundle_exit(tmp_path: Path):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "v21_dust"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        class _Asym32Info(_FakeInfo):
            def meta(self, dex: str | None = None):
                if dex == "para":
                    return {"universe": [{"name": "para:ANTH", "szDecimals": 3, "onlyIsolated": True}]}
                if dex == "xyz":
                    return {"universe": [{"name": "xyz:ANT", "szDecimals": 2, "onlyIsolated": False}]}
                return super().meta(dex)

        info = _Asym32Info()
        exec_cli = _FakeExec(
            responses=[
                # Case A: All-dust full-pair close (0.015 thin + 0.03 xyz)
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.015"), Decimal("100.00"), 1, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.03"), Decimal("100.02"), 2, "filled"),), ()),
                # Case B: Normal lot (0.30/0.30) + piggybacked dust (0.014/0.02) -> single 0.314 thin + 0.32 xyz
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.314"), Decimal("100.05"), 3, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.32"), Decimal("100.03"), 4, "filled"),), ()),
                # Case C: Bundled partial thin fill 0.10 + xyz hedge 0.10 -> consumes dust first, leaves normal valid
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.100"), Decimal("100.05"), 5, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.10"), Decimal("100.03"), 6, "filled"),), ()),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt.pairs[0]
            assert pm.thin_sz_dec == 3 and pm.xyz_sz_dec == 2

            # Case A: Two dust lots alone (0.014/0.02 high-edge + 0.001/0.01 normal-edge mature) -> full pair bundle
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.014"),
                thin_qty=Decimal("0.014"),
                xyz_qty=Decimal("0.02"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 60000,
            )
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.001"),
                thin_qty=Decimal("0.001"),
                xyz_qty=Decimal("0.01"),
                thin_entry_px=Decimal("100.02"),
                xyz_entry_px=Decimal("100.15"),
                entry_edge_bps=Decimal("12.6"),
                opened_ms=t_live - 50000,
            )
            rt.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_live)
            rt.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_live)
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("2"), Decimal("100.05"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.01"), Decimal("5"), Decimal("100.02"), Decimal("5"))

            await rt._on_pair_update(pm)
            assert ledger.open_positions() == []
            assert len(exec_cli.sent_batches) == 2
            assert exec_cli.sent_batches[0][0]["s"] == "0.015" and exec_cli.sent_batches[0][0]["r"] is True
            assert exec_cli.sent_batches[1][0]["s"] == "0.03" and exec_cli.sent_batches[1][0]["r"] is True
            assert ledger.get_or_init_daily(today).trades_closed == 2
            assert ledger.get_or_init_daily(today).halted is False

            # Case B: Dust lot alongside an unready normal lot -> defer silently, then piggyback once normal is ready
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.014"),
                thin_qty=Decimal("0.014"),
                xyz_qty=Decimal("0.02"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 60000,
            )
            normal_id = ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.300"),
                thin_qty=Decimal("0.300"),
                xyz_qty=Decimal("0.30"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 5000,  # < 20s min_hold_secs -> NOT ready
            )
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.05"), Decimal("2"), Decimal("100.09"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.02"), Decimal("5"), Decimal("100.03"), Decimal("5"))

            # Dust deferred -> zero orders sent!
            await rt._on_pair_update(pm)
            assert len(exec_cli.sent_batches) == 2
            assert len(ledger.open_positions()) == 2

            # Once normal lot matures past min_hold_secs -> normal exits and piggybacks dust in 1 bundle
            ledger._conn.execute("UPDATE positions SET opened_ms = ? WHERE id = ?", (t_live - 30000, normal_id))
            ledger._conn.commit()
            await rt._on_pair_update(pm)
            assert ledger.open_positions() == []
            assert len(exec_cli.sent_batches) == 4
            assert exec_cli.sent_batches[2][0]["s"] == "0.314" and exec_cli.sent_batches[2][0]["r"] is True
            assert exec_cli.sent_batches[3][0]["s"] == "0.32" and exec_cli.sent_batches[3][0]["r"] is True
            assert ledger.get_or_init_daily(today).trades_closed == 4

            # Case C: Partial thin fill on bundled normal + dust consumes dust first, leaving normal valid
            dust_c_id = ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.014"),
                thin_qty=Decimal("0.014"),
                xyz_qty=Decimal("0.02"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 60000,
            )
            norm_c_id = ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.300"),
                thin_qty=Decimal("0.300"),
                xyz_qty=Decimal("0.30"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 40000,
            )
            await rt._on_pair_update(pm)
            rem_open = ledger.open_positions()
            assert [p.id for p in rem_open] == [norm_c_id]
            assert rem_open[0].id != dust_c_id
            assert rem_open[0].thin_qty == Decimal("0.214")
            assert rem_open[0].xyz_qty == Decimal("0.22")
            assert ledger.get_or_init_daily(today).halted is False

        asyncio.run(_run())
    finally:
        ledger.close()


def test_v21_rolling_fast_loss_breaker_and_entry_unwound_log(tmp_path: Path, capsys):
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "v21_rolling"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        info = _FakeInfo()
        err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "iocRejected")
        exec_cli = _FakeExec(
            responses=[
                # 1) Exit loss of -$1.20 (thin buys@100 sells@95 => -$1.20 on 0.24, xyz flat)
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.24"), Decimal("95.00"), 1, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.24"), Decimal("100.00"), 2, "filled"),), ()),
                # 2) Bulk entry mismatch unwound cleanly at -$1.20 loss -> logs [LIVE ENTRY UNWOUND_BULK] & trips -$2 rolling breaker
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.24"), Decimal("100.00"), 3, "filled"), err_leg), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.24"), Decimal("95.00"), 4, "filled"),), ()),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt.pairs[0]

            # Old loss 20 minutes ago is outside the 15-minute rolling window
            ledger.record_daily_trade(today, pnl_usd=Decimal("-1.80"), ts_ms=t_live - 20 * 60 * 1000)
            assert ledger.rolling_realized_pnl(t_live - 15 * 60 * 1000) == Decimal("0")
            assert ledger.get_or_init_daily(today).halted is False

            # First recent loss (~ -$1.20) stays above -$2.0 threshold
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.24"),
                thin_qty=Decimal("0.24"),
                xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.00"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 60000,
            )
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("95.00"), Decimal("5"), Decimal("95.05"), Decimal("5"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("99.98"), Decimal("5"), Decimal("100.00"), Decimal("5"))
            from src.hip3_arb.engine import ExitDecision

            await rt.execute_exit(pm, ledger.open_positions()[0], ExitDecision(True, "max_hold", Decimal("0"), Decimal("0")))
            ds1 = ledger.get_or_init_daily(today)
            assert ds1.halted is False
            assert ledger.rolling_realized_pnl(t_live - 15 * 60 * 1000) < Decimal("-1.0")

            # Second recent loss (~ -$1.20 from clean bulk entry unwind) -> total 15m rolling loss <= -$2.0 -> HALT!
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("99.90"), Decimal("5"), Decimal("100.00"), Decimal("5"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.26"), Decimal("5"), Decimal("100.27"), Decimal("5"))
            dec_unw = EntryDecision(True, "ok", "buy_thin", Decimal("0.24"), Decimal("26.0"), Decimal("12.5"), Decimal("0"), Decimal("100.00"), Decimal("100.26"))
            await rt.execute_entry(pm, dec_unw)
            ds2 = ledger.get_or_init_daily(today)
            assert ds2.halted is True
            assert (ds2.halt_reason or "").startswith("rolling_loss:")
            assert ledger.open_positions() == []

        asyncio.run(_run())
        out = capsys.readouterr().out
        assert "[LIVE ENTRY UNWOUND_BULK]" in out
        assert "[KILL] rolling 15m realized loss" in out
    finally:
        ledger.close()


def test_v21_codex_r1_bundle_invariants_and_rolling_midnight_guard(tmp_path: Path, monkeypatch):
    # 1. Finding #1 & #7: Partial bundle fill on (0.050/0.05, 0.060/0.06, 0.294/0.30) with (0.105/0.11)
    #    must preserve FIFO among dust lots, consolidate unbalanced remainder atomically, and pass live preflight.
    plan = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "v21_codex_r1"))
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        class _Asym32Info(_FakeInfo):
            def meta(self, dex: str | None = None):
                if dex == "para":
                    return {"universe": [{"name": "para:ANTH", "szDecimals": 3, "onlyIsolated": True}]}
                if dex == "xyz":
                    return {"universe": [{"name": "xyz:ANT", "szDecimals": 2, "onlyIsolated": False}]}
                return super().meta(dex)

        info = _Asym32Info()
        exec_cli = _FakeExec(
            responses=[
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.105"), Decimal("100.05"), 1, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.11"), Decimal("100.04"), 2, "filled"),), ()),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run_bundle_consol():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            pm = rt.pairs[0]
            # Older dust 0.060/0.06 vs newer dust 0.050/0.05 -> FIFO must consume older 0.060 first!
            older_dust = ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.060"),
                thin_qty=Decimal("0.060"),
                xyz_qty=Decimal("0.06"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 90000,
            )
            newer_dust = ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.050"),
                thin_qty=Decimal("0.050"),
                xyz_qty=Decimal("0.05"),
                thin_entry_px=Decimal("100.02"),
                xyz_entry_px=Decimal("100.16"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 60000,
            )
            norm_id = ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.294"),
                thin_qty=Decimal("0.294"),
                xyz_qty=Decimal("0.30"),
                thin_entry_px=Decimal("100.04"),
                xyz_entry_px=Decimal("100.18"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 30000,
            )
            rt.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_live)
            rt.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_live)
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.05"), Decimal("5"), Decimal("100.09"), Decimal("5"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.03"), Decimal("5"), Decimal("100.04"), Decimal("5"))

            await rt._on_pair_update(pm)
            rem_open = ledger.open_positions()
            assert len(rem_open) == 1
            assert rem_open[0].id == norm_id
            assert rem_open[0].thin_qty == Decimal("0.299")
            assert rem_open[0].xyz_qty == Decimal("0.30")
            # Older dust closed completely first; newer dust absorbed 0.005 thin into norm_id with exact weighted cost
            expected_w_px = (Decimal("0.005") * Decimal("100.02") + Decimal("0.294") * Decimal("100.04")) / Decimal("0.299")
            assert abs(rem_open[0].thin_entry_px - expected_w_px) < Decimal("1e-12")
            row_old = ledger._conn.execute("SELECT status, close_reason FROM positions WHERE id=?", (older_dust,)).fetchone()
            row_new = ledger._conn.execute("SELECT status, close_reason FROM positions WHERE id=?", (newer_dust,)).fetchone()
            assert row_old["status"] == "CLOSED" and row_old["close_reason"] == "converged"
            assert row_new["status"] == "CLOSED" and row_new["close_reason"] == "converged:consolidated"

            # Simulated restart preflight with matching exchange totals MUST PASS!
            info.exchange_sizes = {"para:ANTH": "0.299", "xyz:ANT": "-0.30"}
            await rt.preflight(live_mode=True)

        asyncio.run(_run_bundle_consol())
    finally:
        ledger.close()

    # 2. Finding #2 & #3: Dual-leg dust check (0.10/0.09 @ $108 -> xyz=$9.72 < $10.5 deferred)
    #    and all-dust full-pair close of two 0.10/0.09 lots @ $90 with thin_step=0.1 sends full 0.2 thin + 0.18 xyz.
    plan2 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "v21_codex_coarse"))
    ledger2 = Hip3ArbLedger(plan2.state_path, plan2.log_dir)
    try:
        class _Coarse12Info(_FakeInfo):
            def meta(self, dex: str | None = None):
                if dex == "para":
                    return {"universe": [{"name": "para:ANTH", "szDecimals": 1, "onlyIsolated": True}]}
                if dex == "xyz":
                    return {"universe": [{"name": "xyz:ANT", "szDecimals": 2, "onlyIsolated": False}]}
                return super().meta(dex)

        info2 = _Coarse12Info()
        exec2 = _FakeExec(
            responses=[
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.2"), Decimal("90.05"), 11, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.18"), Decimal("90.04"), 12, "filled"),), ()),
            ]
        )
        rt2 = Hip3ArbRuntime(
            plan=plan2,
            info_client=info2,
            ledger=ledger2,
            account_address="0x" + "22" * 20,
            exec_client=exec2,
            execute_live=True,
        )

        async def _run_coarse():
            await rt2.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            pm = rt2.pairs[0]
            # Finding #2: 0.10/0.09 @ $108 (thin=$10.80, xyz=$9.72 < $10.5) alongside unready normal -> deferred!
            ledger2.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.09"),
                thin_qty=Decimal("0.1"),
                xyz_qty=Decimal("0.09"),
                thin_entry_px=Decimal("108.00"),
                xyz_entry_px=Decimal("108.16"),
                entry_edge_bps=Decimal("14.8"),
                opened_ms=t_live - 60000,
            )
            ledger2.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.20"),
                thin_qty=Decimal("0.2"),
                xyz_qty=Decimal("0.20"),
                thin_entry_px=Decimal("108.00"),
                xyz_entry_px=Decimal("108.16"),
                entry_edge_bps=Decimal("14.8"),
                opened_ms=t_live - 5000,  # unready normal
            )
            rt2.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("108.0"), Decimal("108.0"), Decimal("0.00001"), t_live)
            rt2.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("108.0"), Decimal("108.0"), Decimal("0.00002"), t_live)
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("108.05"), Decimal("5"), Decimal("108.09"), Decimal("5"))
            rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("108.03"), Decimal("5"), Decimal("108.04"), Decimal("5"))
            await rt2._on_pair_update(pm)
            assert len(exec2.sent_batches) == 0

            # Finding #3: Two 0.10/0.09 dust lots @ $90 -> full_close sends 0.2 thin + 0.18 xyz (NOT 0.1 thin!)
            ledger2.mark_all_open_flattened("reset", t_live)
            for age in (60000, 45000):
                ledger2.add_open_position(
                    pair="ANTH_SHARE",
                    group_name="para",
                    thin_coin="para:ANTH",
                    xyz_coin="xyz:ANT",
                    direction="buy_thin",
                    qty=Decimal("0.09"),
                    thin_qty=Decimal("0.1"),
                    xyz_qty=Decimal("0.09"),
                    thin_entry_px=Decimal("90.00"),
                    xyz_entry_px=Decimal("90.14"),
                    entry_edge_bps=Decimal("15.5"),
                    opened_ms=t_live - age,
                )
            rt2.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("90.0"), Decimal("90.0"), Decimal("0.00001"), t_live)
            rt2.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("90.0"), Decimal("90.0"), Decimal("0.00002"), t_live)
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("90.05"), Decimal("5"), Decimal("90.09"), Decimal("5"))
            rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("90.03"), Decimal("5"), Decimal("90.04"), Decimal("5"))
            await rt2._on_pair_update(pm)
            assert ledger2.open_positions() == []
            assert len(exec2.sent_batches) == 2
            assert exec2.sent_batches[0][0]["s"] == "0.2"
            assert exec2.sent_batches[1][0]["s"] == "0.18"

        asyncio.run(_run_coarse())
    finally:
        ledger2.close()

    # 3. Findings #4, #5, #6: Rolling loss across UTC midnight blocks new entries immediately,
    #    mid-flight heartbeat skips rolling halt check, and post-snapshot timestamp prevents >900s window creep.
    plan3 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "v21_codex_roll"))
    ledger3 = Hip3ArbLedger(plan3.state_path, plan3.log_dir)
    try:
        info3 = _FakeInfo()
        exec3 = _FakeExec(responses=[])
        rt3 = Hip3ArbRuntime(
            plan=plan3,
            info_client=info3,
            ledger=ledger3,
            account_address="0x" + "22" * 20,
            exec_client=exec3,
            execute_live=True,
        )

        async def _run_roll_guards():
            await rt3.preflight(live_mode=True)
            pm = rt3.pairs[0]
            # 2026-12-04 00:00:01 UTC = 1796342401000 ms; loss at 23:59:59 UTC = -2000ms
            t_day2_ms = int(datetime(2026, 12, 4, 0, 0, 1, tzinfo=timezone.utc).timestamp() * 1000)
            t_day1_ms = t_day2_ms - 2000

            # Finding #5: While _exec_in_flight > 0 (mid-flight between thin and xyz fills), heartbeat must NOT halt!
            ledger3.record_daily_trade("2026-12-03", pnl_usd=Decimal("-2.10"), ts_ms=t_day1_ms)
            fake_clock = [t_day2_ms / 1000.0]
            monkeypatch.setattr("src.hip3_arb.engine.time.time", lambda: fake_clock[0])

            rt3._exec_in_flight = 1
            await rt3._run_periodic_reconcile()
            assert ledger3.get_or_init_daily("2026-12-04").halted is False
            rt3._exec_in_flight = 0

            # Finding #4: Crossing UTC midnight with -$2.10 in last 15m -> _on_pair_update halts day 2 & sends 0 orders!
            rt3.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_day2_ms)
            rt3.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_day2_ms)
            rt3.quotes["para:ANTH"] = BboQuote("para:ANTH", t_day2_ms, t_day2_ms, Decimal("99.90"), Decimal("5"), Decimal("100.00"), Decimal("5"))
            rt3.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_day2_ms, t_day2_ms, Decimal("100.26"), Decimal("5"), Decimal("100.27"), Decimal("5"))
            await rt3._on_pair_update(pm)
            assert len(exec3.sent_batches) == 0
            ds_day2 = ledger3.get_or_init_daily("2026-12-04")
            assert ds_day2.halted is True and (ds_day2.halt_reason or "").startswith("rolling_loss:")

            # Finding #6: Two -$1.10 losses 901s apart with a 2s snapshot delay must NOT trip a 900s window halt!
            ledger3._conn.execute("DELETE FROM pnl_events")
            ledger3._conn.execute("DELETE FROM daily_state")
            ledger3._conn.commit()
            t0 = int(datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
            ledger3.record_daily_trade("2026-12-05", pnl_usd=Decimal("-1.10"), ts_ms=t0)
            ledger3.record_daily_trade("2026-12-05", pnl_usd=Decimal("-1.10"), ts_ms=t0 + 901_000)
            # Heartbeat starts at t0 + 899.5s, snapshot takes 2s -> finishes at t0 + 901.5s (>900s after first loss)
            fake_clock[0] = (t0 + 899_500) / 1000.0
            orig_snap = rt3.fetch_exchange_snapshot

            def _slow_snap():
                fake_clock[0] = (t0 + 901_500) / 1000.0
                return orig_snap()

            rt3.fetch_exchange_snapshot = _slow_snap  # type: ignore[method-assign]
            await rt3._run_periodic_reconcile()
            assert ledger3.get_or_init_daily("2026-12-05").halted is False

        asyncio.run(_run_roll_guards())
    finally:
        ledger3.close()


def test_v21_codex_r2_concurrent_rolling_and_coarse_consolidation(tmp_path: Path, monkeypatch):
    # 1. Findings #1 & #2: Settled-only pnl_events prevents mid-flight false halts during concurrent exits
    #    AND enforces rolling-loss halt across UTC midnight even while another pair is in flight.
    cfg_two = _single_pair_runtime_cfg(tmp_path, "v21_r2_two")
    cfg_two.write_text(
        cfg_two.read_text(encoding="utf-8").replace('para_pairs = ["ANTH_SHARE"]', 'para_pairs = ["ANTH_SHARE", "NET"]'),
        encoding="utf-8",
    )
    plan = load_hip3_arb_plan(cfg_two)
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        class _TwoInfo(_FakeInfo):
            def meta(self, dex: str | None = None):
                if dex == "xyz":
                    return {
                        "universe": [
                            {"name": "xyz:ANT", "szDecimals": 2, "onlyIsolated": False},
                            {"name": "xyz:NET", "szDecimals": 2, "onlyIsolated": False},
                        ]
                    }
                if dex == "para":
                    return {
                        "universe": [
                            {"name": "para:ANTH", "szDecimals": 2, "onlyIsolated": True},
                            {"name": "para:NET", "szDecimals": 2, "onlyIsolated": True},
                        ]
                    }
                return super().meta(dex)

        info = _TwoInfo()
        net_leg1_done = asyncio.Event()
        release_net_leg2 = asyncio.Event()

        class _ConcurrentExitExec(_FakeExec):
            async def send_bulk_orders(self, wires: list[dict[str, Any]]) -> BulkOrderOutcome:
                self.sent_batches.append(wires)
                w = wires[0]
                # NET thin exit (asset 180001): fills at $98 (-$0.48 single-leg loss vs $100 entry)
                if w["a"] == 180001:
                    net_leg1_done.set()
                    return BulkOrderOutcome(True, "ok", 10.0, (LegFillResult(Decimal("0.24"), Decimal("98.00"), 1, "filled"),), ())
                # NET xyz exit (asset 110001): waits until ANTH exit finishes, then fills at $97.80 (+$0.528 offsetting gain)
                if w["a"] == 110001:
                    await release_net_leg2.wait()
                    return BulkOrderOutcome(True, "ok", 10.0, (LegFillResult(Decimal("0.24"), Decimal("97.80"), 2, "filled"),), ())
                # ANTH thin & xyz exits: small -$0.02 loss
                if w["a"] == 180000:
                    return BulkOrderOutcome(True, "ok", 10.0, (LegFillResult(Decimal("0.24"), Decimal("99.95"), 3, "filled"),), ())
                if w["a"] == 110000:
                    return BulkOrderOutcome(True, "ok", 10.0, (LegFillResult(Decimal("0.24"), Decimal("100.00"), 4, "filled"),), ())
                raise AssertionError(f"Unexpected asset {w['a']}")

        exec_cli = _ConcurrentExitExec(responses=[])
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run_concurrent():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm_anth = rt.pairs_by_name["ANTH_SHARE"]
            pm_net = rt.pairs_by_name["NET"]

            # Seed -$1.90 prior rolling loss (within 15m)
            ledger.record_daily_trade(today, pnl_usd=Decimal("-1.90"), ts_ms=t_live - 10_000)
            ledger.add_open_position(
                pair="NET",
                group_name="para",
                thin_coin="para:NET",
                xyz_coin="xyz:NET",
                direction="buy_thin",
                qty=Decimal("0.24"),
                thin_qty=Decimal("0.24"),
                xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.00"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 60_000,
            )
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.24"),
                thin_qty=Decimal("0.24"),
                xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.00"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 60_000,
            )
            for c, p_bid, p_ask in (
                ("para:NET", "98.00", "98.05"),
                ("xyz:NET", "97.75", "97.80"),
                ("para:ANTH", "99.95", "100.00"),
                ("xyz:ANT", "99.95", "100.00"),
            ):
                rt.ctxs[c] = AssetCtx(c, Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_live)
                rt.quotes[c] = BboQuote(c, t_live, t_live, Decimal(p_bid), Decimal("5"), Decimal(p_ask), Decimal("5"))

            from src.hip3_arb.engine import ExitDecision

            net_pos = [p for p in ledger.open_positions() if p.pair == "NET"][0]
            anth_pos = [p for p in ledger.open_positions() if p.pair == "ANTH_SHARE"][0]
            t_net = asyncio.create_task(rt.execute_exit(pm_net, net_pos, ExitDecision(True, "converged", Decimal("0"), Decimal("0"))))
            await net_leg1_done.wait()
            # NET leg-1 booked -$0.48 to daily_state, but NOT yet to pnl_events -> ANTH exit sees only -$1.92 > -$2.00!
            await rt.execute_exit(pm_anth, anth_pos, ExitDecision(True, "converged", Decimal("0"), Decimal("0")))
            assert ledger.get_or_init_daily(today).halted is False
            release_net_leg2.set()
            await t_net
            assert ledger.get_or_init_daily(today).halted is False

            # Finding #1: Settled -$2.10 loss at 23:59:59 UTC blocks new entry at 00:00:01 UTC EVEN when _exec_in_flight > 0!
            t_day2_ms = int(datetime(2026, 12, 4, 0, 0, 1, tzinfo=timezone.utc).timestamp() * 1000)
            ledger.record_pnl_event("2026-12-03", Decimal("-2.10"), ts_ms=t_day2_ms - 2000)
            monkeypatch.setattr("src.hip3_arb.engine.time.time", lambda: t_day2_ms / 1000.0)
            rt.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_day2_ms)
            rt.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_day2_ms)
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_day2_ms, t_day2_ms, Decimal("99.90"), Decimal("5"), Decimal("100.00"), Decimal("5"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_day2_ms, t_day2_ms, Decimal("100.26"), Decimal("5"), Decimal("100.27"), Decimal("5"))
            batches_before = len(exec_cli.sent_batches)
            rt._exec_in_flight = 1
            await rt._on_pair_update(pm_anth)
            rt._exec_in_flight = 0
            assert len(exec_cli.sent_batches) == batches_before
            assert ledger.get_or_init_daily("2026-12-04").halted is True

        asyncio.run(_run_concurrent())
    finally:
        ledger.close()

    # 2. Finding #3: Coarse thin_step=0.1 exits send full orig_thin (0.2) for both:
    #    (a) two ready 0.1/0.09 dust lots alongside an unready normal lot ($108) -> 0.2 thin + 0.18 xyz
    #    (b) lone normal 0.2/0.19 lot ($108) -> 0.2 thin + 0.19 xyz
    plan2 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "v21_r2_coarse"))
    ledger2 = Hip3ArbLedger(plan2.state_path, plan2.log_dir)
    try:
        class _Coarse12Info(_FakeInfo):
            def meta(self, dex: str | None = None):
                if dex == "para":
                    return {"universe": [{"name": "para:ANTH", "szDecimals": 1, "onlyIsolated": True}]}
                if dex == "xyz":
                    return {"universe": [{"name": "xyz:ANT", "szDecimals": 2, "onlyIsolated": False}]}
                return super().meta(dex)

        info2 = _Coarse12Info()
        exec2 = _FakeExec(
            responses=[
                # (a) two dust lots -> 0.2 thin + 0.18 xyz
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.2"), Decimal("108.05"), 11, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.18"), Decimal("108.04"), 12, "filled"),), ()),
                # (b) lone normal 0.2/0.19 -> 0.2 thin + 0.19 xyz
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.2"), Decimal("108.05"), 13, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.19"), Decimal("108.04"), 14, "filled"),), ()),
            ]
        )
        rt2 = Hip3ArbRuntime(
            plan=plan2,
            info_client=info2,
            ledger=ledger2,
            account_address="0x" + "22" * 20,
            exec_client=exec2,
            execute_live=True,
        )

        async def _run_coarse_r2():
            await rt2.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            pm = rt2.pairs[0]
            # (a) two 0.1/0.09 dust lots (mature) + unready 0.3/0.30 normal lot
            for age in (60_000, 45_000):
                ledger2.add_open_position(
                    pair="ANTH_SHARE",
                    group_name="para",
                    thin_coin="para:ANTH",
                    xyz_coin="xyz:ANT",
                    direction="buy_thin",
                    qty=Decimal("0.09"),
                    thin_qty=Decimal("0.1"),
                    xyz_qty=Decimal("0.09"),
                    thin_entry_px=Decimal("108.00"),
                    xyz_entry_px=Decimal("108.16"),
                    entry_edge_bps=Decimal("14.8"),
                    opened_ms=t_live - age,
                )
            unready_id = ledger2.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.30"),
                thin_qty=Decimal("0.3"),
                xyz_qty=Decimal("0.30"),
                thin_entry_px=Decimal("108.00"),
                xyz_entry_px=Decimal("108.16"),
                entry_edge_bps=Decimal("14.8"),
                opened_ms=t_live - 5000,
            )
            rt2.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("108.0"), Decimal("108.0"), Decimal("0.00001"), t_live)
            rt2.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("108.0"), Decimal("108.0"), Decimal("0.00002"), t_live)
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("108.05"), Decimal("5"), Decimal("108.09"), Decimal("5"))
            rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("108.03"), Decimal("5"), Decimal("108.04"), Decimal("5"))
            await rt2._on_pair_update(pm)
            assert [p.id for p in ledger2.open_positions()] == [unready_id]
            assert exec2.sent_batches[0][0]["s"] == "0.2"
            assert exec2.sent_batches[1][0]["s"] == "0.18"

            # (b) lone normal 0.2/0.19 lot -> 0.2 thin + 0.19 xyz
            ledger2.mark_all_open_flattened("reset", t_live)
            ledger2.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.19"),
                thin_qty=Decimal("0.2"),
                xyz_qty=Decimal("0.19"),
                thin_entry_px=Decimal("108.00"),
                xyz_entry_px=Decimal("108.16"),
                entry_edge_bps=Decimal("14.8"),
                opened_ms=t_live - 60_000,
            )
            await rt2._on_pair_update(pm)
            assert ledger2.open_positions() == []
            assert exec2.sent_batches[2][0]["s"] == "0.2"
            assert exec2.sent_batches[3][0]["s"] == "0.19"

        asyncio.run(_run_coarse_r2())
    finally:
        ledger2.close()

    # 3. Finding #4: Bundled (0.01/0.01 + 0.30/0.30) partial thin 0.01 + rejected xyz consolidates into (0.30/0.31),
    #    so Attempt 2 closes 0.30 thin + 0.31 xyz cleanly back to 0 open and restart preflight passes.
    plan3 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "v21_r2_strand"))
    ledger3 = Hip3ArbLedger(plan3.state_path, plan3.log_dir)
    try:
        class _Asym32Info(_FakeInfo):
            def meta(self, dex: str | None = None):
                if dex == "para":
                    return {"universe": [{"name": "para:ANTH", "szDecimals": 3, "onlyIsolated": True}]}
                if dex == "xyz":
                    return {"universe": [{"name": "xyz:ANT", "szDecimals": 2, "onlyIsolated": False}]}
                return super().meta(dex)

        info3 = _Asym32Info()
        err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "minimum notional")
        exec3 = _FakeExec(
            responses=[
                # Attempt 1: thin fills 0.01, xyz + 2 chases rejected ($1 < $10) -> tolerated $1 residual -> consolidated to (0.30, 0.31)
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.010"), Decimal("100.05"), 21, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
                BulkOrderOutcome(True, "ok", 650.0, (err_leg,), ()),
                # Attempt 2: closes remaining 0.30 thin + 0.31 xyz cleanly!
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.300"), Decimal("100.05"), 22, "filled"),), ()),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.31"), Decimal("100.04"), 23, "filled"),), ()),
            ]
        )
        rt3 = Hip3ArbRuntime(
            plan=plan3,
            info_client=info3,
            ledger=ledger3,
            account_address="0x" + "22" * 20,
            exec_client=exec3,
            execute_live=True,
        )

        async def _run_strand():
            await rt3.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            pm = rt3.pairs[0]
            ledger3.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.010"),
                thin_qty=Decimal("0.010"),
                xyz_qty=Decimal("0.01"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 90_000,
            )
            ledger3.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="buy_thin",
                qty=Decimal("0.300"),
                thin_qty=Decimal("0.300"),
                xyz_qty=Decimal("0.30"),
                thin_entry_px=Decimal("100.00"),
                xyz_entry_px=Decimal("100.14"),
                entry_edge_bps=Decimal("14.0"),
                opened_ms=t_live - 60_000,
            )
            rt3.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_live)
            rt3.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_live)
            rt3.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.05"), Decimal("5"), Decimal("100.09"), Decimal("5"))
            rt3.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.03"), Decimal("5"), Decimal("100.04"), Decimal("5"))

            await rt3._on_pair_update(pm)
            rem = ledger3.open_positions()
            assert len(rem) == 1
            assert rem[0].thin_qty == Decimal("0.300") and rem[0].xyz_qty == Decimal("0.31")

            rt3.last_exit_attempt_ms.clear()
            await rt3._on_pair_update(pm)
            assert ledger3.open_positions() == []
            assert exec3.sent_batches[-2][0]["s"] == "0.3"
            assert exec3.sent_batches[-1][0]["s"] == "0.31"
            info3.exchange_sizes = {}
            await rt3.preflight(live_mode=True)

        asyncio.run(_run_strand())
    finally:
        ledger3.close()



def test_v22_hl_wire_cloid_tick_and_cancel_actions():
    cloid = make_alo_cloid()
    assert len(cloid) == 34 and cloid.startswith(ALO_CLOID_PREFIX)
    assert is_alo_cloid(cloid) is True
    assert is_alo_cloid(cloid.upper()) is True
    assert is_alo_cloid("0x" + "00" * 16) is False
    assert is_alo_cloid(ALO_CLOID_PREFIX + "zz" * 14) is False
    assert is_alo_cloid(None) is False

    # Tick increments honor 5 sig figs and max(0, 6 - sz_decimals)
    assert tick_size_for_px(Decimal("127.19"), 2) == Decimal("0.01")
    assert tick_size_for_px(Decimal("38.123"), 2) == Decimal("0.001")
    assert tick_size_for_px(Decimal("14.015"), 1) == Decimal("0.001")
    assert tick_size_for_px(Decimal("9.12"), 4) == Decimal("0.01")

    w_plain = build_order_wire(180031, True, "127.19", "0.24", True, "Alo")
    assert list(w_plain.keys()) == ["a", "b", "p", "s", "r", "t"]
    w_cloid = build_order_wire(180031, True, "127.19", "0.24", True, "Alo", cloid=cloid)
    assert list(w_cloid.keys()) == ["a", "b", "p", "s", "r", "t", "c"]
    assert w_cloid["c"] == cloid

    act_c = build_cancel_action([(180031, 987654)])
    assert list(act_c.keys()) == ["type", "cancels"]
    assert act_c["type"] == "cancel" and list(act_c["cancels"][0].keys()) == ["a", "o"]

    act_cc = build_cancel_by_cloid_action([(180031, cloid)])
    assert list(act_cc.keys()) == ["type", "cancels"]
    assert act_cc["type"] == "cancelByCloid" and list(act_cc["cancels"][0].keys()) == ["asset", "cloid"]

    acct = Account.from_key(TEST_PK)
    sig_cc = sign_l1_action(acct, act_cc, 1796400000000)
    assert sig_cc["v"] in (27, 28)

    assert parse_cancel_status("success") == "success"
    assert parse_cancel_status({"error": "Order already filled"}) == "error:Order already filled"


def test_v22_opt1_gated_bulk_entry_dynamic_slippage_and_clean_unwind(tmp_path: Path):
    cfg_p = _single_pair_runtime_cfg(tmp_path, "v22_opt1")
    plan = load_hip3_arb_plan(cfg_p)
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        pm = _make_pair("ANTH_SHARE", "para")
        now_ms = int(datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc).timestamp() * 1000)
        now_utc = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)
        daily = ledger.get_or_init_daily("2026-12-03")
        tc = AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), now_ms)
        xc = AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), now_ms)

        # 1) 14.0bp without lead-lag -> approved SERIAL (use_bulk=False); zero lost entries!
        tq_deep = BboQuote("para:ANTH", now_ms, now_ms, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2"))
        xq_14 = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.14"), Decimal("5"), Decimal("100.15"), Decimal("5"))
        dec_14 = evaluate_entry(
            pair_meta=pm,
            thin_quote=tq_deep,
            xyz_quote=xq_14,
            thin_ctx=tc,
            xyz_ctx=xc,
            xyz_prev_mid_1s=None,
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert dec_14.approved and dec_14.use_bulk is False

        # 2) 14.0bp WITH favorable xyz 1s lead-lag (>=1.5bp) and deep L1 (>=2x qty) -> promoted to BULK!
        dec_14_ll = evaluate_entry(
            pair_meta=pm,
            thin_quote=tq_deep,
            xyz_quote=xq_14,
            thin_ctx=tc,
            xyz_ctx=xc,
            xyz_prev_mid_1s=Decimal("100.12"),  # +2.5bp favorable
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert dec_14_ll.approved and dec_14_ll.lead_lag_boosted is True and dec_14_ll.use_bulk is True

        # 3) 16.0bp with shallow L1 (0.45 < 2.0 * 0.29) -> falls back to SERIAL (approved=True, use_bulk=False)
        tq_shallow = BboQuote("para:ANTH", now_ms, now_ms, Decimal("99.90"), Decimal("0.45"), Decimal("100.00"), Decimal("0.45"))
        xq_16 = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.16"), Decimal("5"), Decimal("100.17"), Decimal("5"))
        dec_shallow = evaluate_entry(
            pair_meta=pm,
            thin_quote=tq_shallow,
            xyz_quote=xq_16,
            thin_ctx=tc,
            xyz_ctx=xc,
            xyz_prev_mid_1s=None,
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert dec_shallow.approved and dec_shallow.use_bulk is False

        # 4) 16.0bp with deep L1 -> BULK (use_bulk=True)
        dec_16 = evaluate_entry(
            pair_meta=pm,
            thin_quote=tq_deep,
            xyz_quote=xq_16,
            thin_ctx=tc,
            xyz_ctx=xc,
            xyz_prev_mid_1s=None,
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert dec_16.approved and dec_16.use_bulk is True

        # 5) Dynamic edge-capped thin bulk slippage + clean xyz unwind -> 0 consec_unhedged, 60s entry cooldown, 600s serial fallback
        info = _FakeInfo()
        err_leg = LegFillResult(Decimal("0"), Decimal("0"), None, "error", "iocRejected")
        fill_x = LegFillResult(Decimal("0.29"), Decimal("100.135"), 301, "filled")
        unwind_x = LegFillResult(Decimal("0.29"), Decimal("100.145"), 302, "filled")
        exec_cli = _FakeExec(
            responses=[
                # OPEN_BULK: thin rejected, xyz filled
                BulkOrderOutcome(True, "ok", 700.0, (err_leg, fill_x), ({"error": "ioc"}, {"filled": {}})),
                # RECOVER_CHASE_THIN rejected
                BulkOrderOutcome(True, "ok", 700.0, (err_leg,), ({"error": "ioc"},)),
                # RECOVER_UNWIND_XYZ cleanly unwinds 0.29 -> (0, 0)
                BulkOrderOutcome(True, "ok", 700.0, (unwind_x,), ({"filled": {}},)),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run_opt1():
            await rt.preflight(live_mode=True)
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm_rt = rt.pairs[0]
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.135"), Decimal("5"), Decimal("100.145"), Decimal("5"))
            dec_135 = EntryDecision(
                True,
                "ok",
                "buy_thin",
                Decimal("0.29"),
                Decimal("13.5"),
                Decimal("12.5"),
                Decimal("0"),
                Decimal("100.00"),
                Decimal("100.135"),
                lead_lag_boosted=True,
                use_bulk=True,
            )
            await rt.execute_entry(pm_rt, dec_135)

            # Verify dynamic thin bulk slippage cap: min(6.0, 13.5 - 8.0) = 5.5bp -> 100.00 * 1.00055 = 100.06
            bulk_wires = exec_cli.sent_batches[0]
            assert len(bulk_wires) == 2
            assert bulk_wires[0]["p"] == format_hl_px(Decimal("100.00") * Decimal("1.00055"), 2, round_up=True)

            # Clean bulk thin-miss xyz unwind does NOT increment consecutive_unhedged, DOES book PnL & fees
            ds = ledger.get_or_init_daily(today)
            assert ds.consecutive_unhedged == 0
            assert ds.halted is False
            assert ds.realized_pnl_usd < Decimal("0")
            assert ds.est_fees_usd > Decimal("0")
            assert len(ledger.open_positions()) == 0

            # Inside 60s cooldown -> evaluate_entry returns bulk_unwind_cooldown
            t_in_cd = t_live + 10_000
            dec_cd = evaluate_entry(
                pair_meta=pm_rt,
                thin_quote=BboQuote("para:ANTH", t_in_cd, t_in_cd, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2")),
                xyz_quote=BboQuote("xyz:ANT", t_in_cd, t_in_cd, Decimal("100.20"), Decimal("5"), Decimal("100.21"), Decimal("5")),
                thin_ctx=AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_in_cd),
                xyz_ctx=AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_in_cd),
                xyz_prev_mid_1s=None,
                now_ms=t_in_cd,
                now_utc=now_utc,
                plan=plan,
                daily_state=ds,
                open_positions=[],
                last_pair_action_ms=None,
                entry_cooldown_until_ms=rt.entry_cooldown_until_ms.get(pm_rt.pair),
                bulk_disabled_until_ms=rt.bulk_disabled_until_ms.get(pm_rt.pair),
            )
            assert not dec_cd.approved and dec_cd.reason == "bulk_unwind_cooldown"

            # After 60s entry cooldown passes (still inside 600s fallback) -> 20bp entry routes to SERIAL!
            t_post_cd = t_live + 70_000
            dec_fb = evaluate_entry(
                pair_meta=pm_rt,
                thin_quote=BboQuote("para:ANTH", t_post_cd, t_post_cd, Decimal("99.90"), Decimal("2"), Decimal("100.00"), Decimal("2")),
                xyz_quote=BboQuote("xyz:ANT", t_post_cd, t_post_cd, Decimal("100.20"), Decimal("5"), Decimal("100.21"), Decimal("5")),
                thin_ctx=AssetCtx("para:ANTH", Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_post_cd),
                xyz_ctx=AssetCtx("xyz:ANT", Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_post_cd),
                xyz_prev_mid_1s=None,
                now_ms=t_post_cd,
                now_utc=now_utc,
                plan=plan,
                daily_state=ds,
                open_positions=[],
                last_pair_action_ms=None,
                entry_cooldown_until_ms=rt.entry_cooldown_until_ms.get(pm_rt.pair),
                bulk_disabled_until_ms=rt.bulk_disabled_until_ms.get(pm_rt.pair),
            )
            assert dec_fb.approved and dec_fb.use_bulk is False

        asyncio.run(_run_opt1())
    finally:
        ledger.close()


def test_v22_opt2_alo_pricing_partial_fills_asymmetric_fees_and_substep(tmp_path: Path):
    cfg_p = _single_pair_runtime_cfg(tmp_path, "v22_opt2_alo")
    plan = load_hip3_arb_plan(cfg_p)
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        # 1) Pure pricing unit tests: top-of-book join, anti-self-pennying, 30m decay, safety pullback
        now_ms = 1796400000000
        # Wide AAOI-like para spread (37.973 / 38.218) vs xyz (38.069 / 38.220), sell_thin (Buy Alo on para)
        tq_wide = BboQuote("para:ANTH", now_ms, now_ms, Decimal("37.973"), Decimal("5"), Decimal("38.218"), Decimal("5"))
        xq_wide = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("38.069"), Decimal("10"), Decimal("38.220"), Decimal("10"))
        q_res = compute_alo_exit_quote(
            direction="sell_thin",
            thin_quote=tq_wide,
            xyz_quote=xq_wide,
            thin_sz_dec=2,
            oldest_opened_ms=now_ms - 60_000,  # 1m < 30m -> +1.5bp target
            now_ms=now_ms,
            plan=plan,
            current_resting=None,
        )
        assert q_res is not None
        alo_px, lag_bps, breached = q_res
        # Steps 1 tick above para_bid (37.973 + 0.001 = 37.974) instead of overpaying up to 38.063!
        assert alo_px == Decimal("37.974")
        assert lag_bps < Decimal("0")  # improving para L1
        assert breached is False

        # Anti-self-pennying: once our own resting order IS para_bid (37.974, sz=0.76), hold 37.974 steady
        ro_self = RestingAloOrder(
            pair="ANTH_SHARE",
            thin_coin="para:ANTH",
            thin_asset=180000,
            direction="sell_thin",
            is_buy=True,
            oid=501,
            cloid=make_alo_cloid(),
            px=Decimal("37.974"),
            orig_qty=Decimal("0.76"),
            rem_qty=Decimal("0.76"),
            placed_ms=now_ms - 1000,
        )
        tq_own = BboQuote("para:ANTH", now_ms, now_ms, Decimal("37.974"), Decimal("0.76"), Decimal("38.218"), Decimal("5"))
        q_hold = compute_alo_exit_quote(
            direction="sell_thin",
            thin_quote=tq_own,
            xyz_quote=xq_wide,
            thin_sz_dec=2,
            oldest_opened_ms=now_ms - 60_000,
            now_ms=now_ms,
            plan=plan,
            current_resting=ro_self,
        )
        assert q_hold is not None and q_hold[0] == Decimal("37.974") and q_hold[2] is False

        # Safety pullback: xyz_bid drops to 37.960 -> ceiling < ro_self.px (37.974) -> breached_safety_cap=True!
        xq_drop = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("37.960"), Decimal("10"), Decimal("37.980"), Decimal("10"))
        q_pull = compute_alo_exit_quote(
            direction="sell_thin",
            thin_quote=tq_own,
            xyz_quote=xq_drop,
            thin_sz_dec=2,
            oldest_opened_ms=now_ms - 60_000,
            now_ms=now_ms,
            plan=plan,
            current_resting=ro_self,
        )
        assert q_pull is not None and q_pull[2] is True and q_pull[0] < Decimal("37.960")

        # 30m decay switches target from +1.5bp to -0.5bp
        tq_tight = BboQuote("para:ANTH", now_ms, now_ms, Decimal("100.00"), Decimal("5"), Decimal("100.10"), Decimal("5"))
        xq_tight = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("100.00"), Decimal("5"), Decimal("100.02"), Decimal("5"))
        q_early = compute_alo_exit_quote(
            direction="sell_thin",
            thin_quote=tq_tight,
            xyz_quote=xq_tight,
            thin_sz_dec=2,
            oldest_opened_ms=now_ms - 60_000,
            now_ms=now_ms,
            plan=plan,
        )
        q_late = compute_alo_exit_quote(
            direction="sell_thin",
            thin_quote=tq_tight,
            xyz_quote=xq_tight,
            thin_sz_dec=2,
            oldest_opened_ms=now_ms - 40 * 60_000,  # 40m >= 30m -> -0.5bp target
            now_ms=now_ms,
            plan=plan,
        )
        assert q_early is not None and q_late is not None
        assert q_early[0] == Decimal("99.985")  # 100 * (1 - 1.5bp) = 99.985 (5 sig figs below 100)
        assert q_late[0] == Decimal("100")  # min(100.005, 100.01) floored to 0.01 tick = 100

        # Safety-pullback hysteresis (alo_safety_buffer_bps = 1.5bp) absorbs 1-tick xyz micro-jitter without churn
        ro_sell_alo = RestingAloOrder(
            pair="ANTH_SHARE",
            thin_coin="para:ANTH",
            thin_asset=180000,
            direction="buy_thin",
            is_buy=False,
            oid=502,
            cloid=make_alo_cloid(),
            px=Decimal("126.66"),
            orig_qty=Decimal("0.31"),
            rem_qty=Decimal("0.31"),
            placed_ms=now_ms - 1000,
        )
        tq_anth = BboQuote("para:ANTH", now_ms, now_ms, Decimal("126.40"), Decimal("5"), Decimal("126.66"), Decimal("0.31"))
        # xyz_ask ticks up +0.8bp above resting target (floor=126.67, but safety_floor=126.65 <= 126.66) -> NO pullback!
        xq_jitter = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("126.60"), Decimal("5"), Decimal("126.65"), Decimal("5"))
        q_jit = compute_alo_exit_quote(
            direction="buy_thin",
            thin_quote=tq_anth,
            xyz_quote=xq_jitter,
            thin_sz_dec=2,
            oldest_opened_ms=now_ms - 60_000,
            now_ms=now_ms,
            plan=plan,
            current_resting=ro_sell_alo,
        )
        assert q_jit is not None and q_jit[2] is False
        # xyz_ask jumps +2.5bp to 126.70 (safety_floor=126.70 > 126.66) -> pulls back immediately!
        xq_jump = BboQuote("xyz:ANT", now_ms, now_ms, Decimal("126.65"), Decimal("5"), Decimal("126.70"), Decimal("5"))
        q_jmp = compute_alo_exit_quote(
            direction="buy_thin",
            thin_quote=tq_anth,
            xyz_quote=xq_jump,
            thin_sz_dec=2,
            oldest_opened_ms=now_ms - 60_000,
            now_ms=now_ms,
            plan=plan,
            current_resting=ro_sell_alo,
        )
        assert q_jmp is not None and q_jmp[2] is True and q_jmp[0] > Decimal("126.70")

        # Tick-boundary regression (100.00 ask with 0.01 tick vs 99.992 resting bid with 0.001 tick): NO spurious pullback!
        ro_tick_bd = RestingAloOrder(
            pair="ANTH_SHARE",
            thin_coin="para:ANTH",
            thin_asset=180000,
            direction="sell_thin",
            is_buy=True,
            oid=503,
            cloid=make_alo_cloid(),
            px=Decimal("99.992"),
            orig_qty=Decimal("0.25"),
            rem_qty=Decimal("0.25"),
            placed_ms=now_ms - 50,
        )
        q_bd = compute_alo_exit_quote(
            direction="sell_thin",
            thin_quote=BboQuote("para:ANTH", now_ms, now_ms, Decimal("99.992"), Decimal("0.25"), Decimal("100.00"), Decimal("2")),
            xyz_quote=BboQuote("xyz:ANT", now_ms, now_ms, Decimal("99.988"), Decimal("5"), Decimal("99.990"), Decimal("5")),
            thin_sz_dec=2,
            oldest_opened_ms=now_ms - 40 * 60_000,
            now_ms=now_ms,
            plan=plan,
            current_resting=ro_tick_bd,
        )
        assert q_bd is not None and q_bd[2] is False

        # 2) Full Alo lifecycle: placement -> 2 partial WS fills (with dup tid ignored) -> xyz IOC hedges -> exact 3.00bp fee
        class _AloInfo(_FakeInfo):
            def __init__(self):
                super().__init__()
                self.fills_rest: list[dict[str, Any]] = []
                self.status_resp: dict[str, Any] = {"status": "unknownOid"}

            def user_fills_by_time(self, user: str, start_time: int, *, aggregate_by_time: bool = False):
                return list(self.fills_rest)

            def order_status(self, user: str, oid: int | str):
                return dict(self.status_resp)

        class _AloExec(_FakeExec):
            def __init__(self, responses):
                super().__init__(responses)
                self.cancel_cloids: list[tuple[int, str]] = []
                self.cancel_oids: list[tuple[int, int]] = []
                self.cancel_outcomes: list[CancelOutcome] = []

            async def cancel_by_cloid(self, cancels):
                self.cancel_cloids.extend(cancels)
                if self.cancel_outcomes:
                    return self.cancel_outcomes.pop(0)
                return CancelOutcome(True, "ok", 100.0, tuple("success" for _ in cancels), tuple("success" for _ in cancels))

            async def cancel_orders(self, cancels):
                self.cancel_oids.extend(cancels)
                if self.cancel_outcomes:
                    return self.cancel_outcomes.pop(0)
                return CancelOutcome(True, "ok", 100.0, tuple("success" for _ in cancels), tuple("success" for _ in cancels))

        info = _AloInfo()
        exec_cli = _AloExec(
            responses=[
                # 1) Alo resting ACK
                BulkOrderOutcome(True, "ok", 220.0, (LegFillResult(Decimal("0"), Decimal("0"), 7001, "resting"),), ({"resting": {"oid": 7001}},)),
                # 2) xyz IOC hedge for partial fill #1 (0.11 = $11.01 >= $10.5)
                BulkOrderOutcome(True, "ok", 680.0, (LegFillResult(Decimal("0.11"), Decimal("100.10"), 7002, "filled"),), ({"filled": {}},)),
                # 3) xyz IOC hedge for partial fill #2 (0.13)
                BulkOrderOutcome(True, "ok", 690.0, (LegFillResult(Decimal("0.13"), Decimal("100.10"), 7003, "filled"),), ({"filled": {}},)),
            ]
        )
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )

        async def _run_alo_fills():
            await rt.preflight(live_mode=True)
            rt._alo_stream_ready = True
            t_live = int(time.time() * 1000)
            today = utc_day_from_ms(t_live)
            pm = rt.pairs[0]
            # Open sell_thin position (short para @ 100.20, long xyz @ 100.00 -> +20bp entry)
            ledger.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="sell_thin",
                qty=Decimal("0.24"),
                thin_qty=Decimal("0.24"),
                xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.20"),
                xyz_entry_px=Decimal("100.00"),
                entry_edge_bps=Decimal("20.0"),
                opened_ms=t_live - 60_000,
            )
            rt.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            # Wide para spread (100.00 / 100.30) vs xyz (100.10 / 100.12) -> Taker exit is -20bp (should_exit=False), Alo joins 100.01!
            rt.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))

            await rt._on_pair_update(pm)
            assert pm.pair in rt.resting_alo
            ro = rt.resting_alo[pm.pair]
            assert ro.oid == 7001 and ro.is_buy is True and ro.px == Decimal("100.01") and is_alo_cloid(ro.cloid)
            sent_w = exec_cli.sent_batches[0][0]
            assert sent_w["r"] is True and sent_w["t"] == {"limit": {"tif": "Alo"}} and sent_w["c"] == ro.cloid

            # Partial WS fill #1 (0.11) + duplicate tid ignored
            f1 = {"coin": "para:ANTH", "oid": 7001, "cloid": ro.cloid, "tid": 9001, "sz": "0.11", "px": "100.01", "time": t_live + 100}
            assert rt._ingest_alo_fill(f1) == pm.pair
            assert rt._ingest_alo_fill(f1) is None  # deduplicated
            async with rt.pair_locks[pm.pair]:
                await rt._drain_alo_fills_locked(pm)
            assert pm.pair in rt.resting_alo and rt.resting_alo[pm.pair].rem_qty == Decimal("0.13")
            assert ledger.expected_net_coin_sizes() == {"para:ANTH": Decimal("-0.13"), "xyz:ANT": Decimal("0.13")}

            # Partial WS fill #2 (0.13) -> completes order and closes SQLite lot
            f2 = {"coin": "para:ANTH", "oid": 7001, "cloid": ro.cloid, "tid": 9002, "sz": "0.13", "px": "100.01", "time": t_live + 500}
            assert rt._ingest_alo_fill(f2) == pm.pair
            async with rt.pair_locks[pm.pair]:
                await rt._drain_alo_fills_locked(pm)
            assert pm.pair not in rt.resting_alo
            assert ledger.open_positions() == []

            # Verify exact asymmetric fees on BOTH daily_state AND closed positions row (P2 #2 cumulative across partial fills)
            expected_fee = (
                (Decimal("100.20") * Decimal("0.90") + Decimal("100.01") * Decimal("0.30")) * Decimal("0.24")
                + (Decimal("100.00") + Decimal("100.10")) * Decimal("0.90") * Decimal("0.24")
            ) / Decimal("10000")
            expected_gross = ((Decimal("100.20") - Decimal("100.01")) + (Decimal("100.10") - Decimal("100.00"))) * Decimal("0.24")
            ds = ledger.get_or_init_daily(today)
            assert abs(ds.est_fees_usd - expected_fee) < Decimal("1e-10")
            assert abs(ds.realized_pnl_usd - (expected_gross - expected_fee)) < Decimal("1e-10")
            assert ds.trades_closed == 1
            closed_row = ledger._conn.execute(
                "SELECT realized_pnl_usd, est_fee_usd FROM positions WHERE status='CLOSED'"
            ).fetchone()
            assert closed_row is not None
            assert abs(Decimal(closed_row["est_fee_usd"]) - expected_fee) < Decimal("1e-10")
            assert abs(Decimal(closed_row["realized_pnl_usd"]) - (expected_gross - expected_fee)) < Decimal("1e-10")

        asyncio.run(_run_alo_fills())

        # 3) Asymmetric szDecimals (para=3, xyz=2): sub-step Alo fill 0.004 defers xyz, final 0.236 hedges full 0.24
        class _AsymAloInfo(_AloInfo):
            def meta(self, dex: str | None = None):
                if dex == "para":
                    return {"universe": [{"name": "para:ANTH", "szDecimals": 3, "onlyIsolated": True}]}
                if dex == "xyz":
                    return {"universe": [{"name": "xyz:ANT", "szDecimals": 2, "onlyIsolated": False}]}
                return super().meta(dex)

        ledger2 = Hip3ArbLedger(tmp_path / "asym_alo.sqlite3", tmp_path / "asym_logs")
        try:
            info2 = _AsymAloInfo()
            exec2 = _AloExec(
                responses=[
                    BulkOrderOutcome(True, "ok", 220.0, (LegFillResult(Decimal("0"), Decimal("0"), 8001, "resting"),), ({"resting": {"oid": 8001}},)),
                    # Fill 1 (0.004) defers xyz -> 0 xyz order sent!
                    # Fill 2 (0.236) triggers full 0.24 xyz IOC hedge!
                    BulkOrderOutcome(True, "ok", 680.0, (LegFillResult(Decimal("0.24"), Decimal("100.10"), 8002, "filled"),), ({"filled": {}},)),
                ]
            )
            rt2 = Hip3ArbRuntime(
                plan=plan,
                info_client=info2,
                ledger=ledger2,
                account_address="0x" + "22" * 20,
                exec_client=exec2,
                execute_live=True,
            )

            async def _run_substep():
                await rt2.preflight(live_mode=True)
                rt2._alo_stream_ready = True
                t_live = int(time.time() * 1000)
                pm = rt2.pairs[0]
                ledger2.add_open_position(
                    pair="ANTH_SHARE",
                    group_name="para",
                    thin_coin="para:ANTH",
                    xyz_coin="xyz:ANT",
                    direction="sell_thin",
                    qty=Decimal("0.24"),
                    thin_qty=Decimal("0.240"),
                    xyz_qty=Decimal("0.24"),
                    thin_entry_px=Decimal("100.20"),
                    xyz_entry_px=Decimal("100.00"),
                    entry_edge_bps=Decimal("20.0"),
                    opened_ms=t_live - 60_000,
                )
                rt2.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
                rt2.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
                rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
                rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
                await rt2._on_pair_update(pm)
                ro = rt2.resting_alo[pm.pair]

                # Tiny 0.004 fill (< 0.01 xyz step) -> deferred cleanly, not halted
                rt2._ingest_alo_fill({"coin": "para:ANTH", "oid": 8001, "cloid": ro.cloid, "tid": 9101, "sz": "0.004", "px": "100.01", "time": t_live + 100})
                async with rt2.pair_locks[pm.pair]:
                    await rt2._drain_alo_fills_locked(pm)
                assert len(exec2.sent_batches) == 1  # no xyz order yet
                assert ledger2.get_or_init_daily(utc_day_from_ms(t_live)).halted is False
                rem = ledger2.open_positions()[0]
                assert rem.thin_qty == Decimal("0.236") and rem.xyz_qty == Decimal("0.24")

                # Remaining 0.236 fills -> hedges entire 0.24 xyz and closes cleanly
                rt2._ingest_alo_fill({"coin": "para:ANTH", "oid": 8001, "cloid": ro.cloid, "tid": 9102, "sz": "0.236", "px": "100.01", "time": t_live + 300})
                async with rt2.pair_locks[pm.pair]:
                    await rt2._drain_alo_fills_locked(pm)
                assert len(exec2.sent_batches) == 2 and exec2.sent_batches[1][0]["s"] == "0.24"
                assert ledger2.open_positions() == []
                assert pm.pair not in rt2.resting_alo

            asyncio.run(_run_substep())
        finally:
            ledger2.close()
    finally:
        ledger.close()


def test_v22_opt2_cancel_before_taker_race_unconfirmed_halt_reconcile_and_flatten(tmp_path: Path):
    cfg_p = _single_pair_runtime_cfg(tmp_path, "v22_opt2_race")
    plan = load_hip3_arb_plan(cfg_p)

    class _RaceInfo(_FakeInfo):
        def __init__(self):
            super().__init__()
            self.fills_rest: list[dict[str, Any]] = []
            self.status_resp: dict[str, Any] = {"status": "unknownOid"}

        def user_fills_by_time(self, user: str, start_time: int, *, aggregate_by_time: bool = False):
            return list(self.fills_rest)

        def order_status(self, user: str, oid: int | str):
            return dict(self.status_resp)

    class _RaceExec(_FakeExec):
        def __init__(self, responses, cancel_outcomes=None, info_ref=None):
            super().__init__(responses)
            self.cancel_outcomes = list(cancel_outcomes or [])
            self.canceled_cloids: list[tuple[int, str]] = []
            self.canceled_oids: list[tuple[int, int]] = []
            self.info_ref = info_ref

        async def cancel_by_cloid(self, cancels):
            self.canceled_cloids.extend(cancels)
            if self.cancel_outcomes:
                return self.cancel_outcomes.pop(0)
            return CancelOutcome(True, "ok", 90.0, tuple("success" for _ in cancels), tuple("success" for _ in cancels))

        async def cancel_orders(self, cancels):
            self.canceled_oids.extend(cancels)
            if self.info_ref is not None:
                c_oids = {oid for _, oid in cancels}
                self.info_ref.open_orders_list = [o for o in self.info_ref.open_orders_list if o.get("oid") not in c_oids]
            if self.cancel_outcomes:
                return self.cancel_outcomes.pop(0)
            return CancelOutcome(True, "ok", 90.0, tuple("success" for _ in cancels), tuple("success" for _ in cancels))

    # 1) Cancel-before-Taker race: Alo filled on L1 5ms before cancel landed -> REST catches fill, hedges xyz, sends 0 duplicate Taker exit!
    ledger1 = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        info1 = _RaceInfo()
        exec1 = _RaceExec(
            responses=[
                # 1) Alo placed
                BulkOrderOutcome(True, "ok", 200.0, (LegFillResult(Decimal("0"), Decimal("0"), 9001, "resting"),), ({"resting": {"oid": 9001}},)),
                # 2) xyz IOC hedge triggered by REST fill discovered during cancel
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.24"), Decimal("100.10"), 9002, "filled"),), ({"filled": {}},)),
            ],
            cancel_outcomes=[
                CancelOutcome(True, "ok", 90.0, ("error:Order was never placed, already canceled, or filled",), ({"error": "already filled"},)),
            ],
        )
        rt1 = Hip3ArbRuntime(
            plan=plan,
            info_client=info1,
            ledger=ledger1,
            account_address="0x" + "22" * 20,
            exec_client=exec1,
            execute_live=True,
        )

        async def _run_race():
            await rt1.preflight(live_mode=True)
            rt1._alo_stream_ready = True
            t_live = int(time.time() * 1000)
            pm = rt1.pairs[0]
            ledger1.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="sell_thin",
                qty=Decimal("0.24"),
                thin_qty=Decimal("0.24"),
                xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.20"),
                xyz_entry_px=Decimal("100.00"),
                entry_edge_bps=Decimal("20.0"),
                opened_ms=t_live - 60_000,
            )
            rt1.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt1.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            rt1.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt1.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt1._on_pair_update(pm)
            ro = rt1.resting_alo[pm.pair]

            # Now quotes jump into Taker fast_profit (+5bp), AND L1 filled our Alo 5ms before cancel!
            info1.fills_rest = [
                {"coin": "para:ANTH", "oid": 9001, "cloid": ro.cloid, "tid": 9901, "sz": "0.24", "px": "100.01", "time": t_live + 200}
            ]
            rt1.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live + 300, t_live + 300, Decimal("99.95"), Decimal("5"), Decimal("100.05"), Decimal("5"))
            rt1.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live + 300, t_live + 300, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt1._on_pair_update(pm)

            assert len(exec1.canceled_cloids) == 1
            # Only 2 order batches total: [0]=Alo placement, [1]=xyz IOC hedge; ZERO duplicate Taker exit!
            assert len(exec1.sent_batches) == 2
            assert exec1.sent_batches[1][0]["a"] == pm.xyz_asset and exec1.sent_batches[1][0]["r"] is True
            assert ledger1.open_positions() == []
            assert pm.pair not in rt1.resting_alo
            assert ledger1.get_or_init_daily(utc_day_from_ms(t_live)).halted is False

        asyncio.run(_run_race())
    finally:
        ledger1.close()

    # 2) Unconfirmed cancel (order_status still "open") -> halts + reconciliation_lock, sends 0 Taker exit!
    ledger2 = Hip3ArbLedger(tmp_path / "unc_cancel.sqlite3", tmp_path / "unc_logs")
    try:
        info2 = _RaceInfo()
        info2.status_resp = {"status": "order", "order": {"status": "open", "order": {"oid": 9101}}}
        exec2 = _RaceExec(
            responses=[
                BulkOrderOutcome(True, "ok", 200.0, (LegFillResult(Decimal("0"), Decimal("0"), 9101, "resting"),), ({"resting": {"oid": 9101}},)),
            ],
            cancel_outcomes=[
                CancelOutcome(False, "ws_error", 90.0, ("error:timeout",), ("timeout",), "timeout"),
            ],
        )
        rt2 = Hip3ArbRuntime(
            plan=plan,
            info_client=info2,
            ledger=ledger2,
            account_address="0x" + "22" * 20,
            exec_client=exec2,
            execute_live=True,
        )

        async def _run_unconfirmed():
            await rt2.preflight(live_mode=True)
            rt2._alo_stream_ready = True
            t_live = int(time.time() * 1000)
            pm = rt2.pairs[0]
            ledger2.add_open_position(
                pair="ANTH_SHARE",
                group_name="para",
                thin_coin="para:ANTH",
                xyz_coin="xyz:ANT",
                direction="sell_thin",
                qty=Decimal("0.24"),
                thin_qty=Decimal("0.24"),
                xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.20"),
                xyz_entry_px=Decimal("100.00"),
                entry_edge_bps=Decimal("20.0"),
                opened_ms=t_live - 60_000,
            )
            rt2.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt2.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt2._on_pair_update(pm)
            assert pm.pair in rt2.resting_alo

            # Quotes jump to Taker fast_profit -> cancel fails & order_status says "open" -> HALT & 0 Taker orders!
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live + 200, t_live + 200, Decimal("99.95"), Decimal("5"), Decimal("100.05"), Decimal("5"))
            await rt2._on_pair_update(pm)
            assert len(exec2.sent_batches) == 1  # only the initial Alo placement, NO Taker close!
            assert ledger2.get_or_init_daily(utc_day_from_ms(t_live)).halted is True
            assert (ledger2.reconciliation_lock() or "").startswith("alo_cancel_unconfirmed:")

        asyncio.run(_run_unconfirmed())
    finally:
        ledger2.close()

    # 3) reconcile_positions expected_alo_orders validation
    ro_ok = RestingAloOrder(
        pair="ANTH_SHARE",
        thin_coin="para:ANTH",
        thin_asset=180000,
        direction="sell_thin",
        is_buy=True,
        oid=555,
        cloid=make_alo_cloid(),
        px=Decimal("100.01"),
        orig_qty=Decimal("0.24"),
        rem_qty=Decimal("0.24"),
        placed_ms=1000,
    )
    exch_s = {"para:ANTH": Decimal("-0.24"), "xyz:ANT": Decimal("0.24")}
    db_s = {"para:ANTH": Decimal("-0.24"), "xyz:ANT": Decimal("0.24")}
    sz_d = {"para:ANTH": 2, "xyz:ANT": 2}
    oo_good = [{"coin": "para:ANTH", "side": "B", "sz": "0.24", "oid": 555}]
    assert reconcile_positions(exch_s, db_s, sz_d, oo_good, expected_alo_orders={555: ro_ok}) == []
    # Unexpected oid, wrong side, non-reduceOnly, or oversized -> flagged!
    assert reconcile_positions(exch_s, db_s, sz_d, [{"coin": "para:ANTH", "side": "B", "sz": "0.24", "oid": 999}], expected_alo_orders={555: ro_ok}) != []
    assert reconcile_positions(exch_s, db_s, sz_d, [{"coin": "para:ANTH", "side": "A", "sz": "0.24", "oid": 555}], expected_alo_orders={555: ro_ok}) != []
    assert reconcile_positions(exch_s, db_s, sz_d, [{"coin": "para:ANTH", "side": "B", "sz": "0.24", "oid": 555, "reduceOnly": False}], expected_alo_orders={555: ro_ok}) != []
    assert reconcile_positions(exch_s, db_s, sz_d, [{"coin": "para:ANTH", "side": "B", "sz": "0.50", "oid": 555}], expected_alo_orders={555: ro_ok}) != []

    # 4) flatten_all cancels 0xa4b0* Alo orders cleanly (rc=0, clears lock) while preserving non-0xa4b0 external orders (rc=1)
    ledger3 = Hip3ArbLedger(tmp_path / "flat_alo.sqlite3", tmp_path / "flat_logs")
    try:
        info3 = _RaceInfo()
        alo_cloid = make_alo_cloid()
        info3.open_orders_list = [{"coin": "para:ANTH", "side": "B", "sz": "0.24", "oid": 701, "cloid": alo_cloid}]
        ledger3.set_reconciliation_lock("prior_alo_halt")
        exec3 = _RaceExec(responses=[], info_ref=info3)
        rt3 = Hip3ArbRuntime(
            plan=plan,
            info_client=info3,
            ledger=ledger3,
            account_address="0x" + "22" * 20,
            exec_client=exec3,
            execute_live=True,
        )
        assert asyncio.run(rt3.flatten_all(retry_delay_s=0.0)) == 0
        assert exec3.canceled_oids == [(180000, 701)]
        assert info3.open_orders_list == []
        assert ledger3.reconciliation_lock() is None

        # Non-0xa4b0 external order must NOT be canceled and must keep lock + rc=1
        info3.open_orders_list = [{"coin": "para:ANTH", "side": "B", "sz": "0.24", "oid": 702, "cloid": "0x" + "99" * 16}]
        ledger3.set_reconciliation_lock("ext_lock")
        exec3.canceled_oids.clear()
        assert asyncio.run(rt3.flatten_all(retry_delay_s=0.0)) == 1
        assert exec3.canceled_oids == []
        assert ledger3.reconciliation_lock() == "ext_lock"
    finally:
        ledger3.close()


def test_v22_codex_r1_race_accounting_and_min_ntl_guards(tmp_path: Path):
    cfg_p = _single_pair_runtime_cfg(tmp_path, "v22_codex_r1")
    plan = load_hip3_arb_plan(cfg_p)

    class _R1Info(_FakeInfo):
        def __init__(self):
            super().__init__()
            self.fills_rest: list[dict[str, Any]] = []
            self.status_resp: dict[str, Any] = {"status": "unknownOid"}

        def user_fills_by_time(self, user: str, start_time: int, *, aggregate_by_time: bool = False):
            return list(self.fills_rest)

        def order_status(self, user: str, oid: int | str):
            return dict(self.status_resp)

    class _R1Exec(_FakeExec):
        def __init__(self, responses, cancel_outcomes=None, on_cancel=None):
            super().__init__(responses)
            self.cancel_outcomes = list(cancel_outcomes or [])
            self.canceled_cloids: list[tuple[int, str]] = []
            self.on_cancel = on_cancel

        async def send_bulk_orders(self, wires):
            self.sent_batches.append(wires)
            nxt = self.responses.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        async def cancel_by_cloid(self, cancels):
            self.canceled_cloids.extend(cancels)
            if self.on_cancel is not None:
                self.on_cancel()
            if self.cancel_outcomes:
                return self.cancel_outcomes.pop(0)
            return CancelOutcome(True, "ok", 80.0, tuple("success" for _ in cancels), tuple("success" for _ in cancels))

    # 1) P1 #1: Lost xyz hedge ACK on fill #1 (0.11) + fill #2 (0.11) during post-halt cancel -> 0 duplicate xyz hedges!
    ledger1 = Hip3ArbLedger(tmp_path / "r1_p1_1.sqlite3", tmp_path / "r1_logs_1")
    try:
        info1 = _R1Info()
        exec1 = _R1Exec(
            responses=[
                BulkOrderOutcome(True, "ok", 180.0, (LegFillResult(Decimal("0"), Decimal("0"), 101, "resting"),), ({"resting": {"oid": 101}},)),
                TimeoutError("lost_xyz_ack"),
            ]
        )
        rt1 = Hip3ArbRuntime(plan=plan, info_client=info1, ledger=ledger1, account_address="0x" + "22" * 20, exec_client=exec1, execute_live=True)

        async def _run_p1_1():
            await rt1.preflight(live_mode=True)
            rt1._alo_stream_ready = True
            t_live = int(time.time() * 1000)
            pm = rt1.pairs[0]
            ledger1.add_open_position(
                pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="sell_thin", qty=Decimal("0.30"), thin_qty=Decimal("0.30"), xyz_qty=Decimal("0.30"),
                thin_entry_px=Decimal("100.20"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("20.0"), opened_ms=t_live - 60_000,
            )
            rt1.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt1.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            rt1.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt1.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt1._on_pair_update(pm)
            ro = rt1.resting_alo[pm.pair]

            # Fill #2 arrives in REST during post-halt cancel after Fill #1's xyz hedge times out
            info1.fills_rest = [
                {"coin": "para:ANTH", "oid": 101, "cloid": ro.cloid, "tid": 5002, "sz": "0.11", "px": "100.01", "time": t_live + 200}
            ]
            rt1._ingest_alo_fill({"coin": "para:ANTH", "oid": 101, "cloid": ro.cloid, "tid": 5001, "sz": "0.11", "px": "100.01", "time": t_live + 100})
            async with rt1.pair_locks[pm.pair]:
                await rt1._drain_alo_fills_locked(pm)

            # Only 2 order batches total: Alo placement + 1 timed-out xyz hedge; ZERO second xyz hedge!
            assert len(exec1.sent_batches) == 2
            assert len(exec1.canceled_cloids) == 1
            assert ledger1.reconciliation_lock() is not None
            # Confirmed thin fills (0.11 + 0.11 = 0.22) persisted accurately -> 0.08 remaining on para, 0.30 on xyz
            assert ledger1.expected_net_coin_sizes() == {"para:ANTH": Decimal("-0.08"), "xyz:ANT": Decimal("0.30")}

        asyncio.run(_run_p1_1())
    finally:
        ledger1.close()

    # 2) P1 #2 + P2 #6: Lost Alo placement ACK retains provisional cloid, tries cancel_by_cloid, and shutdown returns rc=1 if still open
    ledger2 = Hip3ArbLedger(tmp_path / "r1_p1_2.sqlite3", tmp_path / "r1_logs_2")
    try:
        info2 = _R1Info()
        info2.status_resp = {"status": "order", "order": {"status": "open", "order": {"oid": 201, "origSz": "0.24", "sz": "0.24"}}}
        exec2 = _R1Exec(
            responses=[TimeoutError("lost_alo_place_ack")],
            cancel_outcomes=[
                CancelOutcome(False, "ws_error", 80.0, ("error:timeout",), ("timeout",), "timeout"),
                CancelOutcome(False, "ws_error", 80.0, ("error:timeout",), ("timeout",), "timeout"),
            ],
        )
        rt2 = Hip3ArbRuntime(plan=plan, info_client=info2, ledger=ledger2, account_address="0x" + "22" * 20, exec_client=exec2, execute_live=True)

        async def _run_p1_2():
            await rt2.preflight(live_mode=True)
            rt2._alo_stream_ready = True
            t_live = int(time.time() * 1000)
            pm = rt2.pairs[0]
            ledger2.add_open_position(
                pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="sell_thin", qty=Decimal("0.24"), thin_qty=Decimal("0.24"), xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.20"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("20.0"), opened_ms=t_live - 60_000,
            )
            rt2.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt2.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt2._on_pair_update(pm)
            # Immediate cancel attempted via provisional cloid; orderStatus bound oid=201 and confirmed open so retained in resting_alo
            assert len(exec2.canceled_cloids) == 1
            assert pm.pair in rt2.resting_alo and rt2.resting_alo[pm.pair].oid == 201
            # Shutdown cancel also fails -> returns False (propagating rc=1 in run())
            assert await rt2._cancel_all_resting_alo(reason="shutdown") is False
            assert len(exec2.canceled_cloids) == 2

        asyncio.run(_run_p1_2())
    finally:
        ledger2.close()

    # 3) P1 #3: Terminal orderStatus='filled' (origSz=0.24, sz=0) with empty REST fills halts with alo_terminal_fills_missing
    ledger3 = Hip3ArbLedger(tmp_path / "r1_p1_3.sqlite3", tmp_path / "r1_logs_3")
    try:
        info3 = _R1Info()
        info3.status_resp = {"status": "order", "order": {"status": "filled", "order": {"oid": 301, "origSz": "0.24", "sz": "0.0"}}}
        exec3 = _R1Exec(
            responses=[BulkOrderOutcome(True, "ok", 180.0, (LegFillResult(Decimal("0"), Decimal("0"), 301, "resting"),), ({"resting": {"oid": 301}},))],
            cancel_outcomes=[CancelOutcome(True, "ok", 80.0, ("error:already filled",), ({"error": "already filled"},))],
        )
        rt3 = Hip3ArbRuntime(plan=plan, info_client=info3, ledger=ledger3, account_address="0x" + "22" * 20, exec_client=exec3, execute_live=True)

        async def _run_p1_3():
            await rt3.preflight(live_mode=True)
            rt3._alo_stream_ready = True
            t_live = int(time.time() * 1000)
            pm = rt3.pairs[0]
            ledger3.add_open_position(
                pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="sell_thin", qty=Decimal("0.24"), thin_qty=Decimal("0.24"), xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.20"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("20.0"), opened_ms=t_live - 60_000,
            )
            rt3.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt3.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            rt3.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt3.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt3._on_pair_update(pm)
            async with rt3.pair_locks[pm.pair]:
                ok = await rt3._cancel_resting_alo_locked(pm, reason="test_missing_fills")
            assert ok is False
            assert (ledger3.reconciliation_lock() or "").startswith("alo_terminal_fills_missing:")
            assert pm.pair in rt3.resting_alo

        asyncio.run(_run_p1_3())
    finally:
        ledger3.close()

    # 4) P1 #4: BBO deteriorates during awaited cancel -> Taker handoff aborts & Maker reprice refreshes to fresh quotes
    ledger4 = Hip3ArbLedger(tmp_path / "r1_p1_4.sqlite3", tmp_path / "r1_logs_4")
    try:
        info4 = _R1Info()
        t_holder = [0]
        rt4_ref: list[Hip3ArbRuntime] = []

        def _shift_quotes_on_cancel():
            rt_cur = rt4_ref[0]
            ts = t_holder[0] + 1000
            # Drop xyz bid to 99.85 (kills +5bp taker signal to -20bp AND drops Alo ceiling to ~99.835!)
            rt_cur.quotes["xyz:ANT"] = BboQuote("xyz:ANT", ts, ts, Decimal("99.85"), Decimal("5"), Decimal("99.87"), Decimal("5"))
            rt_cur.quotes["para:ANTH"] = BboQuote("para:ANTH", ts, ts, Decimal("99.80"), Decimal("5"), Decimal("100.05"), Decimal("5"))

        exec4 = _R1Exec(
            responses=[
                BulkOrderOutcome(True, "ok", 180.0, (LegFillResult(Decimal("0"), Decimal("0"), 401, "resting"),), ({"resting": {"oid": 401}},)),
                BulkOrderOutcome(True, "ok", 180.0, (LegFillResult(Decimal("0"), Decimal("0"), 402, "resting"),), ({"resting": {"oid": 402}},)),
            ],
            on_cancel=_shift_quotes_on_cancel,
        )
        rt4 = Hip3ArbRuntime(plan=plan, info_client=info4, ledger=ledger4, account_address="0x" + "22" * 20, exec_client=exec4, execute_live=True)
        rt4_ref.append(rt4)

        async def _run_p1_4():
            await rt4.preflight(live_mode=True)
            rt4._alo_stream_ready = True
            t_live = int(time.time() * 1000)
            t_holder[0] = t_live
            pm = rt4.pairs[0]
            ledger4.add_open_position(
                pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="sell_thin", qty=Decimal("0.24"), thin_qty=Decimal("0.24"), xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.20"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("20.0"), opened_ms=t_live - 60_000,
            )
            rt4.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt4.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            rt4.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt4.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt4._on_pair_update(pm)
            assert rt4.resting_alo[pm.pair].oid == 401

            # Trigger Taker fast_profit (+5bp) -> during cancel, xyz drops to 99.85 -> Taker aborted cleanly!
            rt4.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live + 100, t_live + 100, Decimal("99.95"), Decimal("5"), Decimal("100.05"), Decimal("5"))
            await rt4._on_pair_update(pm)
            assert len(exec4.sent_batches) == 1  # Zero Taker IOC sent!
            assert pm.pair not in rt4.resting_alo
            assert len(ledger4.open_positions()) == 1

            # After 3000ms Alo rate-limit elapses, replacement Alo 402 places at fresh <= 99.835 (99.801), NOT stale 99.96!
            rt4.last_alo_action_ms[pm.pair] -= 3500
            await rt4._on_pair_update(pm)
            assert len(exec4.sent_batches) == 2
            assert exec4.sent_batches[1][0]["t"] == {"limit": {"tif": "Alo"}}
            assert Decimal(exec4.sent_batches[1][0]["p"]) <= Decimal("99.835")
            assert rt4.resting_alo[pm.pair].oid == 402

            # Maker safety-pullback reprice: while canceling 402, xyz drops further to 99.70 -> pass 1 refreshes quote <= 99.685!
            def _shift_further():
                ts2 = t_holder[0] + 2000
                rt4.quotes["xyz:ANT"] = BboQuote("xyz:ANT", ts2, ts2, Decimal("99.70"), Decimal("5"), Decimal("99.72"), Decimal("5"))
                rt4.quotes["para:ANTH"] = BboQuote("para:ANTH", ts2, ts2, Decimal("99.65"), Decimal("5"), Decimal("99.90"), Decimal("5"))

            exec4.on_cancel = _shift_further
            exec4.responses.append(
                BulkOrderOutcome(True, "ok", 180.0, (LegFillResult(Decimal("0"), Decimal("0"), 403, "resting"),), ({"resting": {"oid": 403}},))
            )
            # Trigger safety pullback on 402 (xyz drops to 99.78 < 402 px 99.801)
            rt4.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live + 1500, t_live + 1500, Decimal("99.78"), Decimal("5"), Decimal("99.80"), Decimal("5"))
            await rt4._on_pair_update(pm)
            assert len(exec4.sent_batches) == 3
            assert Decimal(exec4.sent_batches[2][0]["p"]) <= Decimal("99.685")
            assert rt4.resting_alo[pm.pair].oid == 403

            # 5) P2 #1: Delayed WS orderUpdates ('canceled') for old oid 401/402 must NOT cancel replacement oid 403!
            cancels_before = len(exec4.canceled_cloids)
            rt4._handle_order_updates([{"order": {"oid": 401}, "status": "canceled"}, {"order": {"oid": 402}, "status": "canceled"}])
            if rt4.in_flight_tasks:
                await asyncio.gather(*list(rt4.in_flight_tasks))
            assert len(exec4.canceled_cloids) == cancels_before
            assert pm.pair in rt4.resting_alo and rt4.resting_alo[pm.pair].oid == 403

        asyncio.run(_run_p1_4())
    finally:
        ledger4.close()

    # 6) P2 #3 + P2 #4: Eligible mature lot prioritized over immature dust lot; sub-$10.5 partial Maker fill defers xyz cleanly, passes preflight, then bundles next fill!
    ledger5 = Hip3ArbLedger(tmp_path / "r1_p2_34.sqlite3", tmp_path / "r1_logs_5")
    try:
        info5 = _R1Info()
        exec5 = _R1Exec(
            responses=[
                BulkOrderOutcome(True, "ok", 180.0, (LegFillResult(Decimal("0"), Decimal("0"), 501, "resting"),), ({"resting": {"oid": 501}},)),
                # Fill #1 (0.05 = $5.00 < $10.5) defers xyz -> ZERO xyz order!
                # Fill #2 (0.06) bundles 0.05 + 0.06 = 0.11 ($11.01 >= $10.5) in ONE xyz IOC order!
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.11"), Decimal("100.10"), 502, "filled"),), ({"filled": {}},)),
            ]
        )
        rt5 = Hip3ArbRuntime(plan=plan, info_client=info5, ledger=ledger5, account_address="0x" + "22" * 20, exec_client=exec5, execute_live=True)

        async def _run_p2_34():
            await rt5.preflight(live_mode=True)
            rt5._alo_stream_ready = True
            t_live = int(time.time() * 1000)
            pm = rt5.pairs[0]
            mature_id = ledger5.add_open_position(
                pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="sell_thin", qty=Decimal("0.24"), thin_qty=Decimal("0.24"), xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.20"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("20.0"), opened_ms=t_live - 60_000,
            )
            immature_dust_id = ledger5.add_open_position(
                pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="sell_thin", qty=Decimal("0.07"), thin_qty=Decimal("0.07"), xyz_qty=Decimal("0.07"),
                thin_entry_px=Decimal("100.22"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("22.0"), opened_ms=t_live - 1_000,  # < 20s min_hold
            )
            rt5.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt5.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            rt5.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt5.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt5._on_pair_update(pm)
            ro = rt5.resting_alo[pm.pair]
            assert ro.eligible_lot_ids == (mature_id,)

            # Fill #1: 0.05 ($5 < $10.5) -> reduces mature_id ONLY (immature dust untouched!), defers xyz cleanly
            rt5._ingest_alo_fill({"coin": "para:ANTH", "oid": 501, "cloid": ro.cloid, "tid": 6001, "sz": "0.05", "px": "100.01", "time": t_live + 100})
            async with rt5.pair_locks[pm.pair]:
                await rt5._drain_alo_fills_locked(pm)
            assert len(exec5.sent_batches) == 1  # zero doomed <$10 xyz retries
            assert ledger5.reconciliation_lock() is None
            open_by_id = {p.id: p for p in ledger5.open_positions()}
            assert open_by_id[immature_dust_id].thin_qty == Decimal("0.07")
            assert open_by_id[mature_id].thin_qty == Decimal("0.19") and open_by_id[mature_id].xyz_qty == Decimal("0.24")

            # Clean restart preflight allows valid <$10.5 deferred xyz excess
            info5.exchange_sizes = {"para:ANTH": "-0.26", "xyz:ANT": "0.31"}
            await rt5.preflight(live_mode=True)

            # Fill #2: 0.06 -> combined 0.05 + 0.06 = 0.11 ($11.01) hedged in 1 xyz IOC; immature dust STILL untouched!
            rt5._ingest_alo_fill({"coin": "para:ANTH", "oid": 501, "cloid": ro.cloid, "tid": 6002, "sz": "0.06", "px": "100.01", "time": t_live + 300})
            async with rt5.pair_locks[pm.pair]:
                await rt5._drain_alo_fills_locked(pm)
            assert len(exec5.sent_batches) == 2
            assert exec5.sent_batches[1][0]["s"] == "0.11" and exec5.sent_batches[1][0]["r"] is True
            open_by_id2 = {p.id: p for p in ledger5.open_positions()}
            assert open_by_id2[immature_dust_id].thin_qty == Decimal("0.07")
            assert open_by_id2[mature_id].thin_qty == Decimal("0.13") and open_by_id2[mature_id].xyz_qty == Decimal("0.13")

        asyncio.run(_run_p2_34())
    finally:
        ledger5.close()


def test_v22_codex_r2_boundary_and_cross_pair_guards(tmp_path: Path, monkeypatch):
    # Pin clock to weekday US RTH so entry thresholds are deterministic regardless of test run day
    rth_ts = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr("src.hip3_arb.engine.time.time", lambda: rth_ts)
    t_live = int(rth_ts * 1000)

    cfg_p = _single_pair_runtime_cfg(tmp_path, "v22_codex_r2")
    plan = load_hip3_arb_plan(cfg_p)

    class _R2Info(_FakeInfo):
        def __init__(self):
            super().__init__()
            self.fills_rest: list[dict[str, Any]] = []
            self.status_resp: dict[str, Any] = {"status": "unknownOid"}
            self.fail_open_orders: bool = False
            self.fail_l2_book: bool = False

        def user_fills_by_time(self, user: str, start_time: int, *, aggregate_by_time: bool = False):
            return list(self.fills_rest)

        def order_status(self, user: str, oid: int | str):
            return dict(self.status_resp)

        def open_orders(self, user: str, dex: str | None = None):
            if self.fail_open_orders:
                raise TimeoutError("openOrders_timeout")
            return super().open_orders(user, dex)

        def l2_book(self, coin: str):
            if self.fail_l2_book:
                raise TimeoutError("l2Book_timeout")
            return super().l2_book(coin)

    class _R2Exec(_FakeExec):
        def __init__(self, responses, cancel_outcomes=None):
            super().__init__(responses)
            self.cancel_outcomes = list(cancel_outcomes or [])
            self.canceled_cloids: list[tuple[int, str]] = []

        async def send_bulk_orders(self, wires):
            self.sent_batches.append(wires)
            nxt = self.responses.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt

        async def cancel_by_cloid(self, cancels):
            self.canceled_cloids.extend(cancels)
            if self.cancel_outcomes:
                out = self.cancel_outcomes.pop(0)
                if isinstance(out, BaseException):
                    raise out
                return out
            return CancelOutcome(True, "ok", 70.0, tuple("success" for _ in cancels), tuple("success" for _ in cancels))

    # 1) R2 #1: Maker cancel partial fill sets reconciliation_lock -> _on_pair_update must NOT fall through to new entry!
    ledger1 = Hip3ArbLedger(tmp_path / "r2_1.sqlite3", tmp_path / "r2_logs_1")
    try:
        info1 = _R2Info()
        exec1 = _R2Exec(
            responses=[
                BulkOrderOutcome(True, "ok", 180.0, (LegFillResult(Decimal("0"), Decimal("0"), 8101, "resting"),), ({"resting": {"oid": 8101}},)),
                TimeoutError("xyz_hedge_timeout_during_cancel"),
            ]
        )
        rt1 = Hip3ArbRuntime(plan=plan, info_client=info1, ledger=ledger1, account_address="0x" + "22" * 20, exec_client=exec1, execute_live=True)

        async def _run_r2_1():
            await rt1.preflight(live_mode=True)
            rt1._alo_stream_ready = True
            pm = rt1.pairs[0]
            ledger1.add_open_position(
                pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="sell_thin", qty=Decimal("0.24"), thin_qty=Decimal("0.24"), xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.20"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("20.0"), opened_ms=t_live - 60_000,
            )
            rt1.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt1.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            rt1.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt1.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt1._on_pair_update(pm)
            ro = rt1.resting_alo[pm.pair]

            # Drift > 2*max_lag triggers cancel inside _manage_resting_alo_locked; during cancel a 0.12 fill arrives & xyz times out -> sets lock!
            # Quotes simultaneously show a +18bp sell_thin entry opportunity; _on_pair_update must NOT enter!
            info1.fills_rest = [{"coin": "para:ANTH", "oid": 8101, "cloid": ro.cloid, "tid": 81001, "sz": "0.12", "px": "100.01", "time": t_live}]
            rt1.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.30"), Decimal("5"), Decimal("100.40"), Decimal("5"))
            rt1.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.08"), Decimal("5"), Decimal("100.10"), Decimal("5"))
            await rt1._on_pair_update(pm)
            assert ledger1.reconciliation_lock() is not None
            assert len(exec1.sent_batches) == 2  # Alo place + timed-out xyz hedge ONLY; ZERO new entry!

        asyncio.run(_run_r2_1())
    finally:
        ledger1.close()

    # 2) R2 #2: (a) unknownOid + openOrders timeout retains order & locks; (b) WS 'filled' 0.30 + empty REST halts with alo_terminal_fills_missing
    ledger2 = Hip3ArbLedger(tmp_path / "r2_2.sqlite3", tmp_path / "r2_logs_2")
    try:
        info2 = _R2Info()
        exec2 = _R2Exec(
            responses=[BulkOrderOutcome(True, "ok", 180.0, (LegFillResult(Decimal("0"), Decimal("0"), 8201, "resting"),), ({"resting": {"oid": 8201}},))],
            cancel_outcomes=[
                TimeoutError("cancel_timeout"),
                CancelOutcome(True, "ok", 70.0, ("error:Order was never placed, already canceled, or filled",), ()),
            ],
        )
        rt2 = Hip3ArbRuntime(plan=plan, info_client=info2, ledger=ledger2, account_address="0x" + "22" * 20, exec_client=exec2, execute_live=True)

        async def _run_r2_2():
            await rt2.preflight(live_mode=True)
            info2.fail_open_orders = True
            rt2._alo_stream_ready = True
            pm = rt2.pairs[0]
            ledger2.add_open_position(
                pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="sell_thin", qty=Decimal("0.30"), thin_qty=Decimal("0.30"), xyz_qty=Decimal("0.30"),
                thin_entry_px=Decimal("100.20"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("20.0"), opened_ms=t_live - 60_000,
            )
            rt2.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt2.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            rt2.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt2.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt2._on_pair_update(pm)
            ro = rt2.resting_alo[pm.pair]

            # (a) cancel timeout + unknownOid + openOrders timeout -> NOT terminal, retains ro, sets lock!
            async with rt2.pair_locks[pm.pair]:
                ok_a = await rt2._cancel_resting_alo_locked(pm, reason="test_open_orders_timeout")
            assert ok_a is False
            assert pm.pair in rt2.resting_alo
            assert (ledger2.reconciliation_lock() or "").startswith("alo_cancel_unconfirmed:")

            # (b) Clear lock, enable openOrders=[], deliver WS 'filled' 0.30 while REST userFillsByTime=[] & orderStatus=unknownOid -> halts fills_missing!
            ledger2.clear_reconciliation_lock()
            info2.fail_open_orders = False
            rt2._handle_order_updates([{"order": {"oid": ro.oid, "origSz": "0.30", "sz": "0", "cloid": ro.cloid}, "status": "filled"}])
            if rt2.in_flight_tasks:
                await asyncio.gather(*list(rt2.in_flight_tasks))
            assert pm.pair in rt2.resting_alo
            assert (ledger2.reconciliation_lock() or "").startswith("alo_terminal_fills_missing:")

        asyncio.run(_run_r2_2())
    finally:
        ledger2.close()

    # 3) R2 #3: Stale xyz quote + l2Book failure inside defer_sub_min_ntl check sets halted + reconciliation_lock!
    ledger3 = Hip3ArbLedger(tmp_path / "r2_3.sqlite3", tmp_path / "r2_logs_3")
    try:
        info3 = _R2Info()
        info3.fail_l2_book = True
        exec3 = _R2Exec(responses=[BulkOrderOutcome(True, "ok", 180.0, (LegFillResult(Decimal("0"), Decimal("0"), 8301, "resting"),), ({"resting": {"oid": 8301}},))])
        rt3 = Hip3ArbRuntime(plan=plan, info_client=info3, ledger=ledger3, account_address="0x" + "22" * 20, exec_client=exec3, execute_live=True)

        async def _run_r2_3():
            await rt3.preflight(live_mode=True)
            rt3._alo_stream_ready = True
            pm = rt3.pairs[0]
            ledger3.add_open_position(
                pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="sell_thin", qty=Decimal("0.30"), thin_qty=Decimal("0.30"), xyz_qty=Decimal("0.30"),
                thin_entry_px=Decimal("100.20"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("20.0"), opened_ms=t_live - 60_000,
            )
            rt3.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt3.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            rt3.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt3.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt3._on_pair_update(pm)
            ro = rt3.resting_alo[pm.pair]

            # Make xyz quote stale (>5s old) so _current_quote_fresh hits l2_book() and raises TimeoutError
            rt3.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live - 20_000, t_live - 20_000, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            rt3._ingest_alo_fill({"coin": "para:ANTH", "oid": 8301, "cloid": ro.cloid, "tid": 83001, "sz": "0.15", "px": "100.01", "time": t_live})
            async with rt3.pair_locks[pm.pair]:
                await rt3._drain_alo_fills_locked(pm)
            assert (ledger3.reconciliation_lock() or "").startswith("alo_exit_hedge_unknown:")
            assert ledger3.get_or_init_daily(utc_day_from_ms(t_live)).halted is True

        asyncio.run(_run_r2_3())
    finally:
        ledger3.close()

    # 4) R2 #4 + R2 #5: Multi-pair: (a) carried exposure blocks new serial entry exceeding $40; (b) pair A REST sync schedules pair B's drain!
    cfg_m = _single_pair_runtime_cfg(tmp_path, "v22_codex_r2_multi")
    cfg_m.write_text(
        cfg_m.read_text(encoding="utf-8").replace('para_pairs = ["ANTH_SHARE"]', 'para_pairs = ["ANTH_SHARE", "NET"]'),
        encoding="utf-8",
    )
    plan_m = load_hip3_arb_plan(cfg_m)
    ledger4 = Hip3ArbLedger(tmp_path / "r2_4.sqlite3", tmp_path / "r2_logs_4")
    try:
        class _TwoPairInfo(_R2Info):
            def meta(self, dex: str | None = None):
                if dex == "para":
                    return {"universe": [
                        {"name": "para:ANTH", "szDecimals": 2, "onlyIsolated": True},
                        {"name": "para:NET", "szDecimals": 2, "onlyIsolated": True},
                    ]}
                if dex == "xyz":
                    return {"universe": [
                        {"name": "xyz:ANT", "szDecimals": 2, "onlyIsolated": False},
                        {"name": "xyz:NET", "szDecimals": 2, "onlyIsolated": False},
                    ]}
                return super().meta(dex)

            def meta_and_asset_ctxs(self, dex: str | None = None):
                if dex == "para":
                    return [self.meta("para"), [
                        {"oraclePx": "100.0", "markPx": "100.0", "funding": "0.00001"},
                        {"oraclePx": "100.0", "markPx": "100.0", "funding": "0.00001"},
                    ]]
                if dex == "xyz":
                    return [self.meta("xyz"), [
                        {"oraclePx": "100.0", "markPx": "100.0", "funding": "0.00002"},
                        {"oraclePx": "100.0", "markPx": "100.0", "funding": "0.00002"},
                    ]]
                return super().meta_and_asset_ctxs(dex)

        info4 = _TwoPairInfo()
        exec4 = _R2Exec(
            responses=[
                BulkOrderOutcome(True, "ok", 180.0, (LegFillResult(Decimal("0"), Decimal("0"), 8401, "resting"),), ({"resting": {"oid": 8401}},)),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.30"), Decimal("100.10"), 8402, "filled"),), ({"filled": {}},)),
            ]
        )
        rt4 = Hip3ArbRuntime(plan=plan_m, info_client=info4, ledger=ledger4, account_address="0x" + "22" * 20, exec_client=exec4, execute_live=True)

        async def _run_r2_45():
            await rt4.preflight(live_mode=True)
            rt4._alo_stream_ready = True
            pm_a, pm_b = rt4.pairs_by_name["ANTH_SHARE"], rt4.pairs_by_name["NET"]
            for pm in (pm_a, pm_b):
                rt4.ctxs[pm.thin_coin] = AssetCtx(pm.thin_coin, Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_live)
                rt4.ctxs[pm.xyz_coin] = AssetCtx(pm.xyz_coin, Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_live)

            # (a) Pair B carries 0.15 ($15) unhedged xyz -> Pair A's $29 serial entry ($15+$29=$44 > $40) MUST be blocked!
            ledger4.add_open_position(
                pair="NET", group_name="para", thin_coin="para:NET", xyz_coin="xyz:NET",
                direction="sell_thin", qty=Decimal("0.15"), thin_qty=Decimal("0.15"), xyz_qty=Decimal("0.30"),
                thin_entry_px=Decimal("100.20"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("20.0"), opened_ms=t_live - 60_000,
            )
            rt4.quotes["para:NET"] = BboQuote("para:NET", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt4.quotes["xyz:NET"] = BboQuote("xyz:NET", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            rt4.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("99.90"), Decimal("5"), Decimal("100.00"), Decimal("5"))
            rt4.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.14"), Decimal("5"), Decimal("100.15"), Decimal("5"))
            await rt4._on_pair_update(pm_a)
            assert len(exec4.sent_batches) == 0  # blocked by carried exposure + clip > $40!

            # (b) Pair B rests Alo 8401; Pair A runs REST sync which sees Pair B's fill -> MUST schedule Pair B's hedge drain!
            await rt4._on_pair_update(pm_b)
            ro_b = rt4.resting_alo["NET"]
            info4.fills_rest = [
                {"coin": "para:NET", "oid": 8401, "cloid": ro_b.cloid, "tid": 84001, "sz": "0.15", "px": "100.01", "time": t_live}
            ]
            async with rt4.pair_locks[pm_a.pair]:
                await rt4._sync_alo_fills_from_rest_locked(pm_a, since_ms=t_live - 5000)
            if rt4.in_flight_tasks:
                await asyncio.gather(*list(rt4.in_flight_tasks))
            assert len(exec4.sent_batches) == 2  # Alo place on NET + xyz hedge on NET!
            assert exec4.sent_batches[1][0]["a"] == pm_b.xyz_asset and exec4.sent_batches[1][0]["s"] == "0.3"
            assert ledger4.open_positions() == []

        asyncio.run(_run_r2_45())
    finally:
        ledger4.close()

    # 5) R2 #6: Lost placement ACK recovery binds oid from orderStatus(cloid) and ingests oid-only REST fill!
    ledger5 = Hip3ArbLedger(tmp_path / "r2_5.sqlite3", tmp_path / "r2_logs_5")
    try:
        info5 = _R2Info()
        info5.status_resp = {"status": "order", "order": {"status": "filled", "order": {"oid": 8601, "origSz": "0.15", "sz": "0"}}}
        info5.fills_rest = [{"coin": "para:ANTH", "oid": 8601, "tid": 86001, "sz": "0.15", "px": "100.01", "time": t_live}]  # oid ONLY, no cloid!
        exec5 = _R2Exec(
            responses=[TimeoutError("place_ack_lost")],
            cancel_outcomes=[CancelOutcome(True, "ok", 70.0, ("error:already filled",), ())],
        )
        rt5 = Hip3ArbRuntime(plan=plan, info_client=info5, ledger=ledger5, account_address="0x" + "22" * 20, exec_client=exec5, execute_live=True)

        async def _run_r2_6():
            await rt5.preflight(live_mode=True)
            rt5._alo_stream_ready = True
            pm = rt5.pairs[0]
            ledger5.add_open_position(
                pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="sell_thin", qty=Decimal("0.30"), thin_qty=Decimal("0.30"), xyz_qty=Decimal("0.30"),
                thin_entry_px=Decimal("100.20"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("20.0"), opened_ms=t_live - 60_000,
            )
            rt5.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt5.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            rt5.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt5.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt5._on_pair_update(pm)
            # oid=8601 was bound from orderStatus -> oid-only REST fill 0.15 ingested & persisted on para:ANTH (0.30->0.15)!
            assert 8601 in rt5._alo_oid_to_pair
            assert pm.pair not in rt5.resting_alo
            assert ledger5.expected_net_coin_sizes() == {"para:ANTH": Decimal("-0.15"), "xyz:ANT": Decimal("0.30")}

        asyncio.run(_run_r2_6())
    finally:
        ledger5.close()

    # 6) R2 #7: Final 0.06 ($6 < $10.5) fill of eligible lot while sibling 0.07 lot remains open defers xyz & consolidates cleanly into (0.07, 0.13)!
    ledger6 = Hip3ArbLedger(tmp_path / "r2_6.sqlite3", tmp_path / "r2_logs_6")
    try:
        info6 = _R2Info()
        exec6 = _R2Exec(
            responses=[
                BulkOrderOutcome(True, "ok", 180.0, (LegFillResult(Decimal("0"), Decimal("0"), 8701, "resting"),), ({"resting": {"oid": 8701}},)),
                BulkOrderOutcome(True, "ok", 650.0, (LegFillResult(Decimal("0.18"), Decimal("100.10"), 8702, "filled"),), ({"filled": {}},)),
            ]
        )
        rt6 = Hip3ArbRuntime(plan=plan, info_client=info6, ledger=ledger6, account_address="0x" + "22" * 20, exec_client=exec6, execute_live=True)

        async def _run_r2_7():
            await rt6.preflight(live_mode=True)
            rt6._alo_stream_ready = True
            pm = rt6.pairs[0]
            mature_id = ledger6.add_open_position(
                pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="sell_thin", qty=Decimal("0.24"), thin_qty=Decimal("0.24"), xyz_qty=Decimal("0.24"),
                thin_entry_px=Decimal("100.20"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("20.0"), opened_ms=t_live - 60_000,
            )
            immature_id = ledger6.add_open_position(
                pair="ANTH_SHARE", group_name="para", thin_coin="para:ANTH", xyz_coin="xyz:ANT",
                direction="sell_thin", qty=Decimal("0.07"), thin_qty=Decimal("0.07"), xyz_qty=Decimal("0.07"),
                thin_entry_px=Decimal("100.22"), xyz_entry_px=Decimal("100.00"), entry_edge_bps=Decimal("22.0"), opened_ms=t_live - 1_000,
            )
            rt6.ctxs["para:ANTH"] = AssetCtx("para:ANTH", Decimal("100.10"), Decimal("100.10"), Decimal("0.00001"), t_live)
            rt6.ctxs["xyz:ANT"] = AssetCtx("xyz:ANT", Decimal("100.10"), Decimal("100.10"), Decimal("0.00002"), t_live)
            rt6.quotes["para:ANTH"] = BboQuote("para:ANTH", t_live, t_live, Decimal("100.00"), Decimal("5"), Decimal("100.30"), Decimal("5"))
            rt6.quotes["xyz:ANT"] = BboQuote("xyz:ANT", t_live, t_live, Decimal("100.10"), Decimal("5"), Decimal("100.12"), Decimal("5"))
            await rt6._on_pair_update(pm)
            ro = rt6.resting_alo[pm.pair]

            # Fill #1: 0.18 hedged normally -> mature_id left at (0.06, 0.06), immature_id untouched at (0.07, 0.07)
            rt6._ingest_alo_fill({"coin": "para:ANTH", "oid": 8701, "cloid": ro.cloid, "tid": 87001, "sz": "0.18", "px": "100.01", "time": t_live})
            async with rt6.pair_locks[pm.pair]:
                await rt6._drain_alo_fills_locked(pm)
            assert len(exec6.sent_batches) == 2

            # Fill #2: final 0.06 ($6 < $10.5) of mature_id -> defers xyz (no 3 doomed MinTradeNtl retries!), consolidates (0,0.06)+(0.07,0.07)->(0.07,0.13)!
            rt6._ingest_alo_fill({"coin": "para:ANTH", "oid": 8701, "cloid": ro.cloid, "tid": 87002, "sz": "0.06", "px": "100.01", "time": t_live + 100})
            async with rt6.pair_locks[pm.pair]:
                await rt6._drain_alo_fills_locked(pm)
            assert len(exec6.sent_batches) == 2  # ZERO doomed $6 xyz IOC!
            assert ledger6.reconciliation_lock() is None
            rem_open = ledger6.open_positions()
            assert len(rem_open) == 1 and rem_open[0].id == immature_id
            assert rem_open[0].thin_qty == Decimal("0.07") and rem_open[0].xyz_qty == Decimal("0.13")
            # R3 #5: Consolidated lot preserves immature sibling's opened_ms (does NOT bypass 20s min_hold_secs!)
            assert rem_open[0].opened_ms == t_live - 1_000
            # Restart preflight passes cleanly!
            info6.exchange_sizes = {"para:ANTH": "-0.07", "xyz:ANT": "0.13"}
            await rt6.preflight(live_mode=True)

        asyncio.run(_run_r2_7())
    finally:
        ledger6.close()


def test_v22_codex_r3_final_guards(tmp_path: Path, monkeypatch):
    rth_ts = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr("src.hip3_arb.engine.time.time", lambda: rth_ts)
    t_live = int(rth_ts * 1000)

    cfg_m = _single_pair_runtime_cfg(tmp_path, "v22_codex_r3")
    cfg_m.write_text(
        cfg_m.read_text(encoding="utf-8").replace('para_pairs = ["ANTH_SHARE"]', 'para_pairs = ["ANTH_SHARE", "NET"]'),
        encoding="utf-8",
    )
    plan_m = load_hip3_arb_plan(cfg_m)

    class _R3Info(_FakeInfo):
        def __init__(self):
            super().__init__()
            self.fills_rest: list[dict[str, Any]] = []
            self.status_resp: dict[str, Any] = {"status": "unknownOid"}
            self.open_orders_dex_calls: list[str | None] = []

        def meta(self, dex: str | None = None):
            if dex == "para":
                return {"universe": [
                    {"name": "para:ANTH", "szDecimals": 2, "onlyIsolated": True},
                    {"name": "para:NET", "szDecimals": 2, "onlyIsolated": True},
                ]}
            if dex == "xyz":
                return {"universe": [
                    {"name": "xyz:ANT", "szDecimals": 2, "onlyIsolated": False},
                    {"name": "xyz:NET", "szDecimals": 2, "onlyIsolated": False},
                ]}
            return super().meta(dex)

        def meta_and_asset_ctxs(self, dex: str | None = None):
            if dex == "para":
                return [self.meta("para"), [
                    {"oraclePx": "100.0", "markPx": "100.0", "funding": "0.00001"},
                    {"oraclePx": "100.0", "markPx": "100.0", "funding": "0.00001"},
                ]]
            if dex == "xyz":
                return [self.meta("xyz"), [
                    {"oraclePx": "100.0", "markPx": "100.0", "funding": "0.00002"},
                    {"oraclePx": "100.0", "markPx": "100.0", "funding": "0.00002"},
                ]]
            return super().meta_and_asset_ctxs(dex)

        def user_fills_by_time(self, user: str, start_time: int, *, aggregate_by_time: bool = False):
            return list(self.fills_rest)

        def order_status(self, user: str, oid: int | str):
            return dict(self.status_resp)

        def open_orders(self, user: str, dex: str | None = None):
            self.open_orders_dex_calls.append(dex)
            return super().open_orders(user, dex)

    class _R3Exec(_FakeExec):
        def __init__(self, responses, cancel_outcomes=None):
            super().__init__(responses)
            self.cancel_outcomes = list(cancel_outcomes or [])

        async def cancel_by_cloid(self, cancels):
            if self.cancel_outcomes:
                return self.cancel_outcomes.pop(0)
            return CancelOutcome(True, "ok", 60.0, tuple("success" for _ in cancels), tuple("success" for _ in cancels))

    ledger = Hip3ArbLedger(tmp_path / "r3.sqlite3", tmp_path / "r3_logs")
    try:
        info = _R3Info()
        exec_cli = _R3Exec(
            responses=[],
            cancel_outcomes=[CancelOutcome(False, "ws_err", 60.0, ("error:timeout",), (), "timeout")],
        )
        rt = Hip3ArbRuntime(plan=plan_m, info_client=info, ledger=ledger, account_address="0x" + "22" * 20, exec_client=exec_cli, execute_live=True)

        async def _run_r3():
            await rt.preflight(live_mode=True)
            rt._alo_stream_ready = True
            pm_a, pm_b = rt.pairs_by_name["ANTH_SHARE"], rt.pairs_by_name["NET"]
            for pm in (pm_a, pm_b):
                rt.ctxs[pm.thin_coin] = AssetCtx(pm.thin_coin, Decimal("100.0"), Decimal("100.0"), Decimal("0.00001"), t_live)
                rt.ctxs[pm.xyz_coin] = AssetCtx(pm.xyz_coin, Decimal("100.0"), Decimal("100.0"), Decimal("0.00002"), t_live)

            # 1) R3 #1: Pending serial entry ($29) + $5 carried blocks concurrent $29 bulk entry (5+29+29=63 > 40)
            ledger.add_open_position(
                pair="NET", group_name="para", thin_coin="para:NET", xyz_coin="xyz:NET",
                direction="buy_thin", qty=Decimal("0.20"), thin_qty=Decimal("0.20"), xyz_qty=Decimal("0.25"),
                thin_entry_px=Decimal("100.00"), xyz_entry_px=Decimal("100.25"), entry_edge_bps=Decimal("25.0"), opened_ms=t_live - 1_000,
            )
            rt._pending_entries["ANTH_SHARE"] = (Decimal("29.0"), True)
            rt.quotes["para:NET"] = BboQuote("para:NET", t_live, t_live, Decimal("99.90"), Decimal("5"), Decimal("100.00"), Decimal("5"))
            rt.quotes["xyz:NET"] = BboQuote("xyz:NET", t_live, t_live, Decimal("100.25"), Decimal("5"), Decimal("100.26"), Decimal("5"))
            await rt._on_pair_update(pm_b)
            assert len(exec_cli.sent_batches) == 0
            rt._pending_entries.clear()

            # 2) R3 #3: Provisional order (oid=None) whose oid=9301 came via WS orderUpdates matches oid-only openOrders on pair_meta.group
            cloid_p = make_alo_cloid()
            ro_p = RestingAloOrder(
                pair="ANTH_SHARE", thin_coin="para:ANTH", thin_asset=pm_a.thin_asset,
                direction="sell_thin", is_buy=True, oid=None, cloid=cloid_p,
                px=Decimal("100.01"), orig_qty=Decimal("0.24"), rem_qty=Decimal("0.24"), placed_ms=t_live,
            )
            rt.resting_alo["ANTH_SHARE"] = ro_p
            rt._alo_cloid_to_pair[cloid_p.lower()] = "ANTH_SHARE"
            rt._handle_order_updates([{"order": {"oid": 9301, "cloid": cloid_p}, "status": "open"}])
            assert ro_p.oid == 9301
            info.open_orders_list = [{"coin": "para:ANTH", "side": "B", "sz": "0.24", "oid": 9301}]  # oid ONLY!
            info.open_orders_dex_calls.clear()
            async with rt.pair_locks["ANTH_SHARE"]:
                ok_c = await rt._cancel_resting_alo_locked(pm_a, reason="test_oid_only_oo")
            assert ok_c is False
            assert info.open_orders_dex_calls[-1] == pm_a.group
            assert "ANTH_SHARE" in rt.resting_alo

            # 3) R3 #2: Late WS 'filled' (0.30) AFTER order already left resting_alo, with empty REST fills -> locks alo_terminal_fills_missing!
            rt.resting_alo.pop("ANTH_SHARE", None)
            ledger.clear_reconciliation_lock()
            rt._handle_order_updates([{"order": {"oid": 9301, "cloid": cloid_p, "origSz": "0.30", "sz": "0"}, "status": "filled"}])
            if rt.in_flight_tasks:
                await asyncio.gather(*list(rt.in_flight_tasks))
            assert (ledger.reconciliation_lock() or "").startswith("alo_terminal_fills_missing:")

        asyncio.run(_run_r3())
    finally:
        ledger.close()


def test_xyz_l1_depth_caps_common_qty_and_bulk_entry(tmp_path: Path, monkeypatch):
    """xyz L1 depth caps common_qty and gates OPEN_BULK so thin weekend xyz stub quotes never trigger chase fills."""
    # Direct compute_common_qty checks: None preserves legacy behavior; <=0 and non-finite reject; stub xyz rejects; moderate xyz caps
    for bad_xyz in (Decimal("0"), Decimal("Infinity"), Decimal("-Infinity"), Decimal("NaN")):
        assert (
            compute_common_qty(
                clip_usd=Decimal("45"),
                thin_px=Decimal("100"),
                xyz_px=Decimal("100"),
                thin_sz_dec=2,
                xyz_sz_dec=2,
                thin_l1_sz=Decimal("2.0"),
                max_l1_fraction=Decimal("0.8"),
                xyz_l1_sz=bad_xyz,
            )
            is None
        )
    assert (
        compute_common_qty(
            clip_usd=Decimal("45"),
            thin_px=Decimal("100"),
            xyz_px=Decimal("100"),
            thin_sz_dec=2,
            xyz_sz_dec=2,
            thin_l1_sz=Decimal("NaN"),
            max_l1_fraction=Decimal("0.8"),
        )
        is None
    )
    assert (
        compute_common_qty(
            clip_usd=Decimal("45"),
            thin_px=Decimal("100"),
            xyz_px=Decimal("100"),
            thin_sz_dec=2,
            xyz_sz_dec=2,
            thin_l1_sz=Decimal("2.0"),
            max_l1_fraction=Decimal("0.8"),
        )
        == Decimal("0.45")
    )
    assert (
        compute_common_qty(
            clip_usd=Decimal("45"),
            thin_px=Decimal("100"),
            xyz_px=Decimal("100"),
            thin_sz_dec=2,
            xyz_sz_dec=2,
            thin_l1_sz=Decimal("2.0"),
            max_l1_fraction=Decimal("0.8"),
            xyz_l1_sz=Decimal("0"),
        )
        is None
    )
    assert (
        compute_common_qty(
            clip_usd=Decimal("45"),
            thin_px=Decimal("378.32"),
            xyz_px=Decimal("378.95"),
            thin_sz_dec=2,
            xyz_sz_dec=2,
            thin_l1_sz=Decimal("2.0"),
            max_l1_fraction=Decimal("0.8"),
            xyz_l1_sz=Decimal("0.02"),
        )
        is None
    )
    assert (
        compute_common_qty(
            clip_usd=Decimal("45"),
            thin_px=Decimal("14.00"),
            xyz_px=Decimal("14.00"),
            thin_sz_dec=1,
            xyz_sz_dec=1,
            thin_l1_sz=Decimal("130.0"),
            max_l1_fraction=Decimal("0.8"),
            xyz_l1_sz=Decimal("1.7"),
        )
        == Decimal("1.3")
    )

    plan = _live_plan(tmp_path)
    now_utc = datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc)
    now_ms = int(now_utc.timestamp() * 1000)
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        daily = ledger.get_or_init_daily(utc_day_from_ms(now_ms))

        # 1) Weekend NET buy_thin stub quote on xyz bid (0.02 @ 378.95 = $7.58) blocked despite deep para ask
        pm_net = _make_pair("NET", "para")
        tc_net = AssetCtx("para:NET", Decimal("378.5"), Decimal("378.5"), Decimal("0.00001"), now_ms)
        xc_net = AssetCtx("xyz:NET", Decimal("378.5"), Decimal("378.5"), Decimal("0.00002"), now_ms)
        dec_net_buy = evaluate_entry(
            pair_meta=pm_net,
            thin_quote=BboQuote("para:NET", now_ms, now_ms, Decimal("378.20"), Decimal("2.0"), Decimal("378.32"), Decimal("2.0")),
            xyz_quote=BboQuote("xyz:NET", now_ms, now_ms, Decimal("378.95"), Decimal("0.02"), Decimal("379.10"), Decimal("5.0")),
            thin_ctx=tc_net,
            xyz_ctx=xc_net,
            xyz_prev_mid_1s=None,
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert (not dec_net_buy.approved) and dec_net_buy.reason == "insufficient_depth_or_min_notional"

        # 2) Symmetric sell_thin stub quote on xyz ask (0.02 @ 378.60) blocked despite deep para bid
        dec_net_sell = evaluate_entry(
            pair_meta=pm_net,
            thin_quote=BboQuote("para:NET", now_ms, now_ms, Decimal("379.56"), Decimal("2.0"), Decimal("379.70"), Decimal("2.0")),
            xyz_quote=BboQuote("xyz:NET", now_ms, now_ms, Decimal("378.50"), Decimal("5.0"), Decimal("378.60"), Decimal("0.02")),
            thin_ctx=tc_net,
            xyz_ctx=xc_net,
            xyz_prev_mid_1s=None,
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert (not dec_net_sell.approved) and dec_net_sell.reason == "insufficient_depth_or_min_notional"

        # 3) ANTH_SHARE with deep para ask (5.0) and moderate xyz bid (0.50): 0.50*0.8=0.40 >= 0.35 approves serial, but 0.50 < 0.70 blocks OPEN_BULK
        pm_anth = _make_pair("ANTH_SHARE", "para")
        tq_anth = BboQuote("para:ANTH", now_ms, now_ms, Decimal("126.90"), Decimal("5.0"), Decimal("127.00"), Decimal("5.0"))
        tc_anth = AssetCtx("para:ANTH", Decimal("127.0"), Decimal("127.0"), Decimal("0.00001"), now_ms)
        xc_anth = AssetCtx("xyz:ANT", Decimal("127.0"), Decimal("127.0"), Decimal("0.00002"), now_ms)
        dec_serial = evaluate_entry(
            pair_meta=pm_anth,
            thin_quote=tq_anth,
            xyz_quote=BboQuote("xyz:ANT", now_ms, now_ms, Decimal("127.25"), Decimal("0.50"), Decimal("127.27"), Decimal("5.0")),
            thin_ctx=tc_anth,
            xyz_ctx=xc_anth,
            xyz_prev_mid_1s=None,
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert dec_serial.approved and dec_serial.qty == Decimal("0.35") and dec_serial.use_bulk is False

        # 4) Once xyz bid depth reaches 2.0x clip (0.70 >= 0.35*2), OPEN_BULK is enabled
        dec_bulk = evaluate_entry(
            pair_meta=pm_anth,
            thin_quote=tq_anth,
            xyz_quote=BboQuote("xyz:ANT", now_ms, now_ms, Decimal("127.25"), Decimal("0.70"), Decimal("127.27"), Decimal("5.0")),
            thin_ctx=tc_anth,
            xyz_ctx=xc_anth,
            xyz_prev_mid_1s=None,
            now_ms=now_ms,
            now_utc=now_utc,
            plan=plan,
            daily_state=daily,
            open_positions=[],
            last_pair_action_ms=None,
        )
        assert dec_bulk.approved and dec_bulk.qty == Decimal("0.35") and dec_bulk.use_bulk is True
    finally:
        ledger.close()

    # 5) One-sided WS bbo update invalidates cached xyz quote so a thin-leg tick cannot authorize entry against withdrawn depth
    plan_ws = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "bbo_onesided"))
    ledger_ws = Hip3ArbLedger(plan_ws.state_path, plan_ws.log_dir)
    try:
        exec_ws = _FakeExec(responses=[])
        rt = Hip3ArbRuntime(
            plan=plan_ws,
            info_client=_FakeInfo(),
            ledger=ledger_ws,
            account_address="0x" + "22" * 20,
            exec_client=exec_ws,
            execute_live=True,
        )

        async def _run_onesided():
            await rt.preflight(live_mode=True)
            monkeypatch.setattr("src.hip3_arb.engine.time.time", lambda: now_ms / 1000.0)
            pm = rt.pairs_by_name["ANTH_SHARE"]
            rt.ctxs[pm.thin_coin] = AssetCtx(pm.thin_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00001"), now_ms)
            rt.ctxs[pm.xyz_coin] = AssetCtx(pm.xyz_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00002"), now_ms)

            # Ingest valid two-sided xyz BBO -> cached
            pms = rt._ingest_bbo_message(
                {
                    "coin": pm.xyz_coin,
                    "time": now_ms,
                    "bbo": [{"px": "127.25", "sz": "5.0"}, {"px": "127.27", "sz": "5.0"}],
                },
                now_ms,
            )
            assert len(pms) == 1 and pm.xyz_coin in rt.quotes

            # Exchange withdraws xyz bid (one-sided bbo with None) -> cache immediately invalidated
            pms_null = rt._ingest_bbo_message(
                {
                    "coin": pm.xyz_coin,
                    "time": now_ms + 50,
                    "bbo": [None, {"px": "127.27", "sz": "5.0"}],
                },
                now_ms + 50,
            )
            assert pms_null == [] and pm.xyz_coin not in rt.quotes

            # Subsequent thin-leg tick within freshness window must NOT fire against the withdrawn xyz quote
            rt._ingest_bbo_message(
                {
                    "coin": pm.thin_coin,
                    "time": now_ms + 100,
                    "bbo": [{"px": "126.90", "sz": "5.0"}, {"px": "127.00", "sz": "5.0"}],
                },
                now_ms + 100,
            )
            await rt._on_pair_update(pm)
            assert len(exec_ws.sent_batches) == 0

        asyncio.run(_run_onesided())
    finally:
        ledger_ws.close()

    # 6) Codex R2 regressions: (a) serial hedge succeeds when non-executable xyz side withdraws;
    # (b) fully filled bulk entry (delta==0) does not halt on empty book;
    # (c) queued one_sided_bbo cleanup does not cancel replacement Alo order 402.
    plan_r2 = load_hip3_arb_plan(_single_pair_runtime_cfg(tmp_path, "bbo_onesided_r2"))
    ledger_r2 = Hip3ArbLedger(plan_r2.state_path, plan_r2.log_dir)
    try:
        class _EmptyBookInfo(_FakeInfo):
            def __init__(self):
                super().__init__()
                self.empty_xyz_book = False

            def l2_book(self, coin: str):
                if self.empty_xyz_book and coin == "xyz:ANT":
                    return {"time": now_ms, "levels": [[], []]}
                return super().l2_book(coin)

            def user_fills_by_time(self, address: str, start_time: int, end_time: int | None = None):
                return []

            def order_status(self, address: str, oid: int | str):
                return {
                    "status": "order",
                    "order": {"status": "canceled", "order": {"oid": oid, "origSz": "0.23", "sz": "0.23"}},
                }

        info_r2 = _EmptyBookInfo()
        alo_orders: list[str] = []
        alo_cancels: list[str] = []

        class _R2Exec(_FakeExec):
            def __init__(self):
                super().__init__(responses=[])
                self.mode = "serial_onesided"
                self.rt_ref: Hip3ArbRuntime | None = None
                self.pm_ref: PairMeta | None = None

            async def send_bulk_orders(self, wires: list[dict[str, Any]]) -> BulkOrderOutcome:
                self.sent_batches.append(wires)
                assert self.rt_ref is not None and self.pm_ref is not None
                if self.mode == "serial_onesided":
                    if len(self.sent_batches) == 1:
                        # Withdraw xyz ASK while xyz BID stays live for the SELL hedge
                        self.rt_ref._ingest_bbo_message(
                            {
                                "coin": self.pm_ref.xyz_coin,
                                "time": now_ms + 10,
                                "bbo": [{"px": "127.18", "sz": "5.0"}, None],
                            },
                            now_ms + 10,
                        )
                        return BulkOrderOutcome(True, "ok", 5.0, (LegFillResult(Decimal("0.23"), Decimal("127.00"), 11, "filled"),), ())
                    return BulkOrderOutcome(True, "ok", 5.0, (LegFillResult(Decimal("0.23"), Decimal("127.18"), 12, "filled"),), ())
                if self.mode == "bulk_empty_book":
                    # Both sides vanish mid-flight + REST book empty, yet both legs filled cleanly (delta == 0)
                    info_r2.empty_xyz_book = True
                    self.rt_ref._ingest_bbo_message(
                        {"coin": self.pm_ref.xyz_coin, "time": now_ms + 20, "bbo": [None, None]},
                        now_ms + 20,
                    )
                    return BulkOrderOutcome(
                        True,
                        "ok",
                        5.0,
                        (
                            LegFillResult(Decimal("0.23"), Decimal("127.00"), 21, "filled"),
                            LegFillResult(Decimal("0.23"), Decimal("127.25"), 22, "filled"),
                        ),
                        ({"filled": {}}, {"filled": {}}),
                    )
                alo_orders.append(str(wires[0]["c"]))
                return BulkOrderOutcome(True, "ok", 1.0, (LegFillResult(Decimal("0"), Decimal("0"), 400 + len(alo_orders), "resting"),), ())

            async def cancel_by_cloid(self, cancels: list[tuple[int, str]]) -> CancelOutcome:
                alo_cancels.append(cancels[0][1])
                assert self.rt_ref is not None and self.pm_ref is not None
                if len(alo_cancels) == 1:
                    # One-sided withdrawal queues cleanup for order 401, then book recovers before 402 is placed
                    self.rt_ref._ingest_bbo_message(
                        {"coin": self.pm_ref.xyz_coin, "time": now_ms + 50, "bbo": [{"px": "126.70", "sz": "5.0"}, None]},
                        now_ms + 50,
                    )
                    self.rt_ref._ingest_bbo_message(
                        {
                            "coin": self.pm_ref.xyz_coin,
                            "time": now_ms + 55,
                            "bbo": [{"px": "126.70", "sz": "5.0"}, {"px": "126.72", "sz": "5.0"}],
                        },
                        now_ms + 55,
                    )
                    self.rt_ref._ingest_bbo_message(
                        {
                            "coin": self.pm_ref.thin_coin,
                            "time": now_ms + 56,
                            "bbo": [{"px": "126.65", "sz": "5.0"}, {"px": "126.90", "sz": "5.0"}],
                        },
                        now_ms + 56,
                    )
                return CancelOutcome(True, "ok", 1.0, ("success",), ())

        exec_r2 = _R2Exec()
        rt2 = Hip3ArbRuntime(
            plan=plan_r2,
            info_client=info_r2,
            ledger=ledger_r2,
            account_address="0x" + "22" * 20,
            exec_client=exec_r2,
            execute_live=True,
        )
        exec_r2.rt_ref = rt2

        async def _run_r2_cases():
            await rt2.preflight(live_mode=True)
            monkeypatch.setattr("src.hip3_arb.engine.time.time", lambda: now_ms / 1000.0)
            pm = rt2.pairs_by_name["ANTH_SHARE"]
            exec_r2.pm_ref = pm
            rt2.ctxs[pm.thin_coin] = AssetCtx(pm.thin_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00001"), now_ms)
            rt2.ctxs[pm.xyz_coin] = AssetCtx(pm.xyz_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00002"), now_ms)

            # (a) Serial entry (14bp < 15bp bulk) with xyz ask disappearing mid-flight -> hedges on live xyz bid, no halt
            info_r2.empty_xyz_book = True
            rt2._ingest_bbo_message(
                {"coin": pm.thin_coin, "time": now_ms, "bbo": [{"px": "126.90", "sz": "5.0"}, {"px": "127.00", "sz": "5.0"}]},
                now_ms,
            )
            rt2._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": now_ms, "bbo": [{"px": "127.18", "sz": "5.0"}, {"px": "127.20", "sz": "5.0"}]},
                now_ms,
            )
            await rt2._on_pair_update(pm)
            assert len(exec_r2.sent_batches) == 2
            assert pm.xyz_coin not in rt2.quotes
            open_a = ledger_r2.open_positions()
            assert len(open_a) == 1 and open_a[0].thin_qty == Decimal("0.23") and open_a[0].xyz_qty == Decimal("0.23")
            assert not ledger_r2.get_or_init_daily(utc_day_from_ms(now_ms)).halted

            # (b) Fully filled OPEN_BULK (19.7bp) with empty book mid-flight -> delta==0 skips quote fetch, no halt
            exec_r2.mode = "bulk_empty_book"
            rt2.last_pair_action_ms.clear()
            rt2._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": now_ms + 15, "bbo": [{"px": "127.25", "sz": "5.0"}, {"px": "127.27", "sz": "5.0"}]},
                now_ms + 15,
            )
            await rt2._on_pair_update(pm)
            open_b = ledger_r2.open_positions()
            assert len(open_b) == 2 and open_b[-1].thin_qty == Decimal("0.23") and open_b[-1].xyz_qty == Decimal("0.23")
            assert not ledger_r2.get_or_init_daily(utc_day_from_ms(now_ms)).halted

            # (c) Queued one_sided_bbo cleanup during reprice (401 -> 402) must NOT cancel replacement order 402
            info_r2.empty_xyz_book = False
            ledger_r2.mark_all_open_flattened("reset", now_ms)
            ledger_r2.add_open_position(
                pair=pm.pair,
                group_name="para",
                thin_coin=pm.thin_coin,
                xyz_coin=pm.xyz_coin,
                direction="sell_thin",
                qty=Decimal("0.23"),
                thin_qty=Decimal("0.23"),
                xyz_qty=Decimal("0.23"),
                thin_entry_px=Decimal("127.20"),
                xyz_entry_px=Decimal("127.00"),
                entry_edge_bps=Decimal("15.7"),
                opened_ms=now_ms - 60_000,
            )
            exec_r2.mode = "alo_reprice"
            rt2._alo_stream_ready = True
            rt2.last_pair_action_ms.clear()
            rt2._ingest_bbo_message(
                {"coin": pm.thin_coin, "time": now_ms + 30, "bbo": [{"px": "126.80", "sz": "5.0"}, {"px": "127.05", "sz": "5.0"}]},
                now_ms + 30,
            )
            rt2._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": now_ms + 30, "bbo": [{"px": "126.85", "sz": "5.0"}, {"px": "126.87", "sz": "5.0"}]},
                now_ms + 30,
            )
            await rt2._on_pair_update(pm)
            assert len(alo_orders) == 1 and pm.pair in rt2.resting_alo and rt2.resting_alo[pm.pair].oid == 401
            # Move xyz down -> safety_pullback cancels 401 (during which one-sided withdrawal queues cleanup) and places 402
            rt2._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": now_ms + 40, "bbo": [{"px": "126.78", "sz": "5.0"}, {"px": "126.80", "sz": "5.0"}]},
                now_ms + 40,
            )
            await rt2._on_pair_update(pm)
            if rt2.in_flight_tasks:
                await asyncio.gather(*list(rt2.in_flight_tasks))
            assert len(alo_orders) == 2 and alo_cancels == [alo_orders[0]]
            assert pm.pair in rt2.resting_alo and rt2.resting_alo[pm.pair].oid == 402

            # (e) Queued periodic_stale_bbo bound to 401 (or after fresh quotes return) must NOT cancel replacement order 402
            rt2._schedule_alo_reconcile_cleanup(
                pm,
                reason="periodic_stale_bbo",
                target_oid=401,
                target_cloid=alo_orders[0],
            )
            rt2._schedule_alo_reconcile_cleanup(
                pm,
                reason="periodic_stale_bbo",
                target_oid=402,
                target_cloid=alo_orders[1],
            )
            if rt2.in_flight_tasks:
                await asyncio.gather(*list(rt2.in_flight_tasks))
            assert alo_cancels == [alo_orders[0]]
            assert pm.pair in rt2.resting_alo and rt2.resting_alo[pm.pair].oid == 402

            # (d) Serial buy_thin where BOTH xyz bid and ask disappear mid-flight -> pre-submit empty_xyz_book unwinds thin cleanly without hedge_unknown halt
            rt2.resting_alo.clear()
            ledger_r2.mark_all_open_flattened("reset2", now_ms + 60)
            rt2.last_pair_action_ms.clear()
            info_r2.empty_xyz_book = True

            class _EmptyXyzUnwindExec(_FakeExec):
                async def send_bulk_orders(self, wires: list[dict[str, Any]]) -> BulkOrderOutcome:
                    self.sent_batches.append(wires)
                    if len(self.sent_batches) == 1:
                        # Thin leg fills 0.23; simultaneously xyz book goes completely empty [None, None]
                        rt2._ingest_bbo_message(
                            {"coin": pm.xyz_coin, "time": now_ms + 70, "bbo": [None, None]},
                            now_ms + 70,
                        )
                        return BulkOrderOutcome(True, "ok", 5.0, (LegFillResult(Decimal("0.23"), Decimal("127.00"), 31, "filled"),), ())
                    # Second order must be RECOVER_UNWIND_THIN (sell thin, reduceOnly=True), NOT an xyz hedge!
                    assert wires[0]["a"] == pm.thin_asset and wires[0]["b"] is False and wires[0]["r"] is True
                    return BulkOrderOutcome(True, "ok", 5.0, (LegFillResult(Decimal("0.23"), Decimal("126.95"), 32, "filled"),), ())

            unwind_exec = _EmptyXyzUnwindExec(responses=[])
            rt2.exec_client = unwind_exec
            rt2._ingest_bbo_message(
                {"coin": pm.thin_coin, "time": now_ms + 65, "bbo": [{"px": "126.90", "sz": "5.0"}, {"px": "127.00", "sz": "5.0"}]},
                now_ms + 65,
            )
            rt2._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": now_ms + 65, "bbo": [{"px": "127.18", "sz": "5.0"}, {"px": "127.20", "sz": "5.0"}]},
                now_ms + 65,
            )
            await rt2._on_pair_update(pm)
            assert len(unwind_exec.sent_batches) == 2
            assert ledger_r2.open_positions() == []
            assert not ledger_r2.get_or_init_daily(utc_day_from_ms(now_ms)).halted
            assert ledger_r2.reconciliation_lock() is None

        asyncio.run(_run_r2_cases())
    finally:
        ledger_r2.close()


def test_alo_quota_efficiency_rate_limit_guard_and_cycle_budget(tmp_path: Path, monkeypatch):
    """Verify quiet-book REST refresh, pullback cooldown, per-cycle Alo budget, and userRateLimit guard."""
    # 1) parse_user_rate_limit validation & headroom math (including nRequestsSurplus)
    rl_ok = parse_user_rate_limit(
        {"cumVlm": "3700.6", "nRequestsUsed": 7483, "nRequestsCap": 13700, "nRequestsSurplus": 50}
    )
    assert rl_ok == UserRateLimit(Decimal("3700.6"), 7483, 13700, 50)
    assert rl_ok.headroom == 6267
    for bad_payload in (
        {"nRequestsUsed": 10},
        {"nRequestsUsed": True, "nRequestsCap": 100},
        {"nRequestsUsed": 10, "nRequestsCap": 100, "nRequestsSurplus": False},
        {"nRequestsUsed": 10, "nRequestsCap": 100, "cumVlm": "NaN"},
    ):
        with pytest.raises(ValueError):
            parse_user_rate_limit(bad_payload)

    # Build runtime config matching live timer interplay: min_reprice=15s, threshold=5bp, pullback=10s, cycle cap=2/lot, rl_floor=2000
    cfg_p = _single_pair_runtime_cfg(tmp_path, "quota_guard")
    cfg_p.write_text(
        cfg_p.read_text(encoding="utf-8")
        .replace('alo_reprice_threshold_bps = "3.0"', 'alo_reprice_threshold_bps = "5.0"')
        .replace("alo_min_reprice_ms = 3000", "alo_min_reprice_ms = 15000")
        .replace("alo_pullback_cooldown_ms = 0", "alo_pullback_cooldown_ms = 10000")
        .replace("alo_max_places_per_cycle = 0", "alo_max_places_per_cycle = 2")
        .replace("min_rate_limit_headroom = 0", "min_rate_limit_headroom = 2000"),
        encoding="utf-8",
    )
    plan = load_hip3_arb_plan(cfg_p)
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir)
    try:
        now_s = [float(datetime(2026, 12, 3, 16, 0, tzinfo=timezone.utc).timestamp())]

        class _QuotaInfo(_FakeInfo):
            def __init__(self):
                super().__init__()
                self.rl = UserRateLimit(Decimal("3700"), 9000, 13700, 0)  # headroom=4700
                self.fail_rl = True  # Test R1 #6 fail-closed startup first
                self.on_rl_hook = None
                self.l2_calls = 0
                self.thin_book = (Decimal("126.80"), Decimal("5.0"), Decimal("127.05"), Decimal("5.0"))
                self.xyz_book = (Decimal("126.85"), Decimal("5.0"), Decimal("126.87"), Decimal("5.0"))
                self.on_l2_hook = None

            def user_rate_limit(self, user: str) -> UserRateLimit:
                if self.fail_rl:
                    raise RuntimeError("transient_rl_503")
                if self.on_rl_hook is not None:
                    self.on_rl_hook()
                return self.rl

            def l2_book(self, coin: str):
                self.l2_calls += 1
                if self.on_l2_hook is not None:
                    self.on_l2_hook(coin)
                bp, bs, ap, asz = self.thin_book if coin == "para:ANTH" else self.xyz_book
                return {
                    "time": int(now_s[0] * 1000),
                    "levels": [[{"px": str(bp), "sz": str(bs)}], [{"px": str(ap), "sz": str(asz)}]],
                }

            def user_fills_by_time(self, address: str, start_time: int, end_time: int | None = None):
                return []

            def order_status(self, address: str, oid: int | str):
                return {
                    "status": "order",
                    "order": {"status": "canceled", "order": {"oid": oid, "origSz": "0.23", "sz": "0.23"}},
                }

        info = _QuotaInfo()
        placed_oids: list[int] = []
        canceled_cloids: list[str] = []
        logs: list[str] = []

        class _QuotaExec(_FakeExec):
            async def send_bulk_orders(self, wires: list[dict[str, Any]]) -> BulkOrderOutcome:
                self.sent_batches.append(wires)
                if wires[0].get("t", {}).get("limit", {}).get("tif") == "Alo":
                    oid = 500 + len(placed_oids) + 1
                    placed_oids.append(oid)
                    return BulkOrderOutcome(True, "ok", 2.0, (LegFillResult(Decimal("0"), Decimal("0"), oid, "resting"),), ())
                return BulkOrderOutcome(True, "ok", 2.0, (LegFillResult(Decimal("0.23"), Decimal("126.85"), 900, "filled"),), ())

            async def cancel_by_cloid(self, cancels: list[tuple[int, str]]) -> CancelOutcome:
                canceled_cloids.append(cancels[0][1])
                return CancelOutcome(True, "ok", 2.0, ("success",), ())

        exec_cli = _QuotaExec(responses=[])
        rt = Hip3ArbRuntime(
            plan=plan,
            info_client=info,
            ledger=ledger,
            account_address="0x" + "22" * 20,
            exec_client=exec_cli,
            execute_live=True,
        )
        orig_log = rt._log

        def _cap_log(msg: str) -> None:
            logs.append(msg)
            orig_log(msg)

        rt._log = _cap_log  # type: ignore[method-assign]

        async def _run_quota():
            monkeypatch.setattr("src.hip3_arb.engine.time.time", lambda: now_s[0])
            # 1b) R1 #6: initial user_rate_limit failure holds passive Alo fail-closed until first snapshot succeeds
            await rt.preflight(live_mode=True)
            assert rt._effective_rl_headroom() is None
            rt._alo_stream_ready = True
            pm = rt.pairs_by_name["ANTH_SHARE"]
            t0 = int(now_s[0] * 1000)
            rt.ctxs[pm.thin_coin] = AssetCtx(pm.thin_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00001"), t0)
            rt.ctxs[pm.xyz_coin] = AssetCtx(pm.xyz_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00002"), t0)
            ledger.add_open_position(
                pair=pm.pair,
                group_name="para",
                thin_coin=pm.thin_coin,
                xyz_coin=pm.xyz_coin,
                direction="sell_thin",
                qty=Decimal("0.23"),
                thin_qty=Decimal("0.23"),
                xyz_qty=Decimal("0.23"),
                thin_entry_px=Decimal("127.20"),
                xyz_entry_px=Decimal("127.00"),
                entry_edge_bps=Decimal("15.7"),
                opened_ms=t0 - 60_000,
            )
            rt._ingest_bbo_message(
                {"coin": pm.thin_coin, "time": t0, "bbo": [{"px": "126.80", "sz": "5.0"}, {"px": "127.05", "sz": "5.0"}]},
                t0,
            )
            rt._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": t0, "bbo": [{"px": "126.85", "sz": "5.0"}, {"px": "126.87", "sz": "5.0"}]},
                t0,
            )
            await rt._on_pair_update(pm)
            assert placed_oids == [] and pm.pair not in rt.resting_alo

            # First valid userRateLimit snapshot (headroom=4700) unlocks passive Alo -> places 501 (placed_count=1/2)
            info.fail_rl = False
            info.exchange_sizes = {pm.thin_coin: "-0.23", pm.xyz_coin: "0.23"}
            await rt._run_periodic_reconcile()
            assert rt._effective_rl_headroom() == 4700
            await rt._on_pair_update(pm)
            assert placed_oids == [501] and pm.pair in rt.resting_alo

            # 2) Quiet-book >15s without WS ticks -> silent REST refresh keeps resting Alo alive with ZERO cancels and updates xyz_mid_hist (R2 #3)
            now_s[0] += 20.0
            t1 = int(now_s[0] * 1000)
            rt.ctxs[pm.thin_coin] = AssetCtx(pm.thin_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00001"), t1)
            rt.ctxs[pm.xyz_coin] = AssetCtx(pm.xyz_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00002"), t1)
            hist_len_before = len(rt.xyz_mid_hist[pm.xyz_coin])
            await rt._on_pair_update(pm)
            assert info.l2_calls >= 2
            assert len(rt.xyz_mid_hist[pm.xyz_coin]) > hist_len_before
            assert rt.xyz_mid_hist[pm.xyz_coin][-1] == (t1, Decimal("126.86"))
            assert canceled_cloids == [] and placed_oids == [501] and rt.resting_alo[pm.pair].oid == 501

            # 2b) Race guard: newer WS update arriving during in-flight REST refresh must NOT be overwritten
            now_s[0] += 20.0
            t1b = int(now_s[0] * 1000)

            def _inject_newer_ws(coin: str):
                if coin == pm.xyz_coin:
                    rt._ingest_bbo_message(
                        {"coin": pm.xyz_coin, "time": t1b + 5, "bbo": [{"px": "126.99", "sz": "5.0"}, {"px": "127.01", "sz": "5.0"}]},
                        t1b + 5,
                    )

            info.on_l2_hook = _inject_newer_ws
            q_after = await rt._refresh_quote_from_rest_if_quiet(pm.xyz_coin)
            info.on_l2_hook = None
            assert q_after is not None and q_after.bid_px == Decimal("126.99")
            assert rt.quotes[pm.xyz_coin].bid_px == Decimal("126.99")

            # 3) R1 #1 + R2 #1: BOTH thin and xyz start stale; WS xyz breach arriving DURING thin REST must skip xyz REST and cancel 501!
            now_s[0] += 20.0
            t2 = int(now_s[0] * 1000)
            rt.ctxs[pm.thin_coin] = AssetCtx(pm.thin_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00001"), t2)
            rt.ctxs[pm.xyz_coin] = AssetCtx(pm.xyz_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00002"), t2)
            xyz_l2_called = [False]

            def _inject_xyz_drop(coin: str):
                if coin == pm.thin_coin:
                    rt._ingest_bbo_message(
                        {"coin": pm.xyz_coin, "time": t2 + 10, "bbo": [{"px": "126.70", "sz": "5.0"}, {"px": "126.72", "sz": "5.0"}]},
                        t2 + 10,
                    )
                elif coin == pm.xyz_coin:
                    xyz_l2_called[0] = True

            info.on_l2_hook = _inject_xyz_drop
            await rt._on_pair_update(pm)
            info.on_l2_hook = None
            assert xyz_l2_called[0] is False
            assert rt.quotes[pm.xyz_coin].bid_px == Decimal("126.70")
            assert len(canceled_cloids) == 1 and pm.pair not in rt.resting_alo

            # 4) R1 #4: After pullback cancel, 5s is blocked, and 11s (< 15s alo_min_reprice_ms!) succeeds -> places 502 (2/2)
            now_s[0] += 5.0
            t3 = int(now_s[0] * 1000)
            rt._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": t3, "bbo": [{"px": "126.70", "sz": "5.0"}, {"px": "126.72", "sz": "5.0"}]},
                t3,
            )
            rt._ingest_bbo_message(
                {"coin": pm.thin_coin, "time": t3, "bbo": [{"px": "126.65", "sz": "5.0"}, {"px": "126.90", "sz": "5.0"}]},
                t3,
            )
            await rt._on_pair_update(pm)
            assert placed_oids == [501] and pm.pair not in rt.resting_alo

            now_s[0] += 6.0  # 11s total > 10s pullback cooldown, < 15s min_reprice_ms
            t4 = int(now_s[0] * 1000)
            rt._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": t4, "bbo": [{"px": "126.70", "sz": "5.0"}, {"px": "126.72", "sz": "5.0"}]},
                t4,
            )
            rt._ingest_bbo_message(
                {"coin": pm.thin_coin, "time": t4, "bbo": [{"px": "126.65", "sz": "5.0"}, {"px": "126.90", "sz": "5.0"}]},
                t4,
            )
            await rt._on_pair_update(pm)
            assert placed_oids == [501, 502] and rt.resting_alo[pm.pair].oid == 502

            # 5) R1 #3: At 2/2 budget, ordinary favorable reprice (>=5bp after 20s) must NOT cancel safe resting order 502!
            now_s[0] += 20.0
            t4b = int(now_s[0] * 1000)
            rt.ctxs[pm.thin_coin] = AssetCtx(pm.thin_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00001"), t4b)
            rt.ctxs[pm.xyz_coin] = AssetCtx(pm.xyz_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00002"), t4b)
            rt._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": t4b, "bbo": [{"px": "126.82", "sz": "5.0"}, {"px": "126.84", "sz": "5.0"}]},
                t4b,
            )
            rt._ingest_bbo_message(
                {"coin": pm.thin_coin, "time": t4b, "bbo": [{"px": "126.75", "sz": "5.0"}, {"px": "126.95", "sz": "5.0"}]},
                t4b,
            )
            await rt._on_pair_update(pm)
            assert len(canceled_cloids) == 1 and rt.resting_alo[pm.pair].oid == 502

            # Safety pullback STILL cancels 502 immediately even at 2/2 budget; 3rd open blocked until lot #2 added
            now_s[0] += 2.0
            t5 = int(now_s[0] * 1000)
            rt._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": t5, "bbo": [{"px": "126.55", "sz": "5.0"}, {"px": "126.57", "sz": "5.0"}]},
                t5,
            )
            rt._ingest_bbo_message(
                {"coin": pm.thin_coin, "time": t5, "bbo": [{"px": "126.50", "sz": "5.0"}, {"px": "126.75", "sz": "5.0"}]},
                t5,
            )
            await rt._on_pair_update(pm)
            assert len(canceled_cloids) == 2 and pm.pair not in rt.resting_alo
            now_s[0] += 15.0
            t6 = int(now_s[0] * 1000)
            rt._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": t6, "bbo": [{"px": "126.55", "sz": "5.0"}, {"px": "126.57", "sz": "5.0"}]},
                t6,
            )
            rt._ingest_bbo_message(
                {"coin": pm.thin_coin, "time": t6, "bbo": [{"px": "126.50", "sz": "5.0"}, {"px": "126.75", "sz": "5.0"}]},
                t6,
            )
            await rt._on_pair_update(pm)
            assert placed_oids == [501, 502] and pm.pair not in rt.resting_alo

            # Adding lot #2 scales peak_lots to 2 (cap=4) -> allows placing 503
            ledger.add_open_position(
                pair=pm.pair,
                group_name="para",
                thin_coin=pm.thin_coin,
                xyz_coin=pm.xyz_coin,
                direction="sell_thin",
                qty=Decimal("0.23"),
                thin_qty=Decimal("0.23"),
                xyz_qty=Decimal("0.23"),
                thin_entry_px=Decimal("127.20"),
                xyz_entry_px=Decimal("127.00"),
                entry_edge_bps=Decimal("15.7"),
                opened_ms=t6 - 60_000,
            )
            await rt._on_pair_update(pm)
            assert placed_oids == [501, 502, 503] and rt.resting_alo[pm.pair].oid == 503

            # 6) R1 #7: Include live order 503 in openOrders so rate_limit_headroom (NOT missing_in_reconcile) cancels it!
            ro_503 = rt.resting_alo[pm.pair]
            info.open_orders_list = [
                {
                    "coin": pm.thin_coin,
                    "side": "B",
                    "sz": str(ro_503.rem_qty),
                    "oid": 503,
                    "cloid": ro_503.cloid,
                    "reduceOnly": True,
                }
            ]
            info.rl = UserRateLimit(Decimal("3700"), 11800, 13700, 0)  # headroom=1900 < 2000
            info.exchange_sizes = {pm.thin_coin: "-0.46", pm.xyz_coin: "0.46"}
            logs.clear()
            await rt._run_periodic_reconcile()
            if rt.in_flight_tasks:
                await asyncio.gather(*list(rt.in_flight_tasks))
            assert rt._rl_suppress_alo is True
            assert len(canceled_cloids) == 3 and pm.pair not in rt.resting_alo
            assert any("reason=rate_limit_headroom" in m for m in logs)
            assert not any("reason=missing_in_reconcile" in m for m in logs)
            info.open_orders_list = []

            # 7) R1 #2: Concurrent L1 deductions submitted during user_rate_limit query are preserved (3002 - 3 = 2999 < 3000 stays suppressed)
            info.rl = UserRateLimit(Decimal("4802"), 11800, 14802, 0)  # raw headroom=3002
            info.on_rl_hook = lambda: rt._note_l1_actions(3)
            await rt._run_periodic_reconcile()
            info.on_rl_hook = None
            assert rt._effective_rl_headroom() == 2999
            assert rt._rl_suppress_alo is True

            # 7b) R2 #2: Pre-existing in-flight action (_exec_in_flight > 0) stays conservatively deducted across reconcile
            info.rl = UserRateLimit(Decimal("4800"), 11800, 14800, 0)  # raw headroom=3000
            rt._rl_local_actions_since_sync = 1
            rt._exec_in_flight = 1
            try:
                await rt._run_periodic_reconcile()
            finally:
                rt._exec_in_flight = 0
            assert rt._effective_rl_headroom() == 2999
            assert rt._rl_suppress_alo is True

            # Clean idle sync with headroom=3002 (>= resume_hr=3000) resumes passive Alo -> places 504
            info.rl = UserRateLimit(Decimal("4802"), 11800, 14802, 0)
            await rt._run_periodic_reconcile()
            assert rt._effective_rl_headroom() == 3002
            assert rt._rl_suppress_alo is False
            now_s[0] += 16.0
            t7 = int(now_s[0] * 1000)
            rt.ctxs[pm.thin_coin] = AssetCtx(pm.thin_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00001"), t7)
            rt.ctxs[pm.xyz_coin] = AssetCtx(pm.xyz_coin, Decimal("127.0"), Decimal("127.0"), Decimal("0.00002"), t7)
            rt._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": t7, "bbo": [{"px": "126.55", "sz": "5.0"}, {"px": "126.57", "sz": "5.0"}]},
                t7,
            )
            rt._ingest_bbo_message(
                {"coin": pm.thin_coin, "time": t7, "bbo": [{"px": "126.50", "sz": "5.0"}, {"px": "126.75", "sz": "5.0"}]},
                t7,
            )
            await rt._on_pair_update(pm)
            assert placed_oids == [501, 502, 503, 504] and rt.resting_alo[pm.pair].oid == 504

            # R3 #2: In-flight quiet REST refresh must NOT overwrite a newer _current_quote_fresh REST quote or xyz_mid_hist
            now_s[0] += 20.0
            t7b = int(now_s[0] * 1000)
            info.xyz_book = ("126.85", "5.0", "126.87", "5.0")
            in_nested_fresh = [False]

            def _inject_concurrent_fresh_rest(coin: str):
                if coin == pm.xyz_coin and not in_nested_fresh[0]:
                    in_nested_fresh[0] = True
                    try:
                        info.xyz_book = ("126.20", "5.0", "126.22", "5.0")
                        now_s[0] += 0.01
                        rt._current_quote_fresh(pm.xyz_coin, force_refresh=True)
                    finally:
                        info.xyz_book = ("126.85", "5.0", "126.87", "5.0")

            info.on_l2_hook = _inject_concurrent_fresh_rest
            q_r3 = await rt._refresh_quote_from_rest_if_quiet(pm.xyz_coin)
            info.on_l2_hook = None
            assert q_r3 is not None and q_r3.bid_px == Decimal("126.20")
            assert rt.quotes[pm.xyz_coin].bid_px == Decimal("126.20")
            assert rt.xyz_mid_hist[pm.xyz_coin][-1][1] == Decimal("126.21")

            # R3 #1: Slow (>1s) thin REST refresh must NOT erase a fresh adverse xyz momentum signal
            cur_504 = rt.resting_alo[pm.pair]
            rt.resting_alo[pm.pair] = RestingAloOrder(
                pair=cur_504.pair,
                thin_coin=cur_504.thin_coin,
                thin_asset=cur_504.thin_asset,
                direction=cur_504.direction,
                is_buy=cur_504.is_buy,
                oid=cur_504.oid,
                cloid=cur_504.cloid,
                px=Decimal("125.00"),  # far below safety cap so only adverse_xyz_momentum can cancel
                orig_qty=cur_504.orig_qty,
                rem_qty=cur_504.rem_qty,
                placed_ms=t7b,
                eligible_lot_ids=cur_504.eligible_lot_ids,
            )
            now_s[0] += 20.0  # make thin stale
            t8_prev = int(now_s[0] * 1000)
            rt._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": t8_prev, "bbo": [{"px": "126.55", "sz": "5.0"}, {"px": "126.57", "sz": "5.0"}]},
                t8_prev,
            )
            now_s[0] += 1.0  # 1s later, xyz drops ~15bp (exceeds 10bp adverse_xyz_1s_block_bps) while thin is still stale
            t8 = int(now_s[0] * 1000)
            rt.ctxs[pm.thin_coin] = AssetCtx(pm.thin_coin, Decimal("126.5"), Decimal("126.5"), Decimal("0.00001"), t8)
            rt.ctxs[pm.xyz_coin] = AssetCtx(pm.xyz_coin, Decimal("126.5"), Decimal("126.5"), Decimal("0.00002"), t8)
            rt._ingest_bbo_message(
                {"coin": pm.xyz_coin, "time": t8, "bbo": [{"px": "126.36", "sz": "5.0"}, {"px": "126.38", "sz": "5.0"}]},
                t8,
            )
            thin_l2_called = [False]

            def _slow_thin_l2(coin: str):
                if coin == pm.thin_coin:
                    thin_l2_called[0] = True
                    now_s[0] += 1.5

            cancels_before_r3 = len(canceled_cloids)
            info.on_l2_hook = _slow_thin_l2
            await rt._on_pair_update(pm)
            info.on_l2_hook = None
            assert thin_l2_called[0] is False
            assert len(canceled_cloids) == cancels_before_r3 + 1 and pm.pair not in rt.resting_alo

            # Local optimistic deduction between reconciles triggers suppression right below 2000
            rt._apply_rate_limit_snapshot(UserRateLimit(Decimal("3700"), 11700, 13700, 0))  # headroom=2000
            assert rt._rl_suppress_alo is False
            rt._note_l1_actions(1)  # eff_hr=1999 < 2000
            assert rt._rl_suppress_alo is True

        asyncio.run(_run_quota())
    finally:
        ledger.close()
