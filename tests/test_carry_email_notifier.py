"""Unit tests for Issue #181 out-of-band Email Notifier, Risk Alerts & Daily Report."""
from __future__ import annotations

import base64
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
from pathlib import Path
import smtplib
import subprocess
import sys
import threading
import time
from typing import Any, Sequence

import pytest

from src.carry.cli import main as carry_cli_main
from src.carry.config import load_carry_plan
from src.carry.executor import CarryExecutionController
from src.carry.ledger import CarryLedger
from src.carry.notifier import (
    CarryNotifier,
    EmailSendError,
    PartialEmailSendError,
    SmtpEmailSender,
    _load_latest_recorded_market_snapshot,
    build_daily_report_data,
    default_notifier_state_path,
    load_email_config,
    main as notifier_cli_main,
    render_daily_report_email,
    render_risk_alert_email,
    sanitize_error,
)
from src.carry.recorder import CarryRecorder
from src.carry.signal import EntryCandidate, InstrumentSpec
from tests.test_carry_mvp import DelayedAsyncVenueGateway, _make_leg

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[1]


class RecordingSender:
    """In-memory mock sender matching SmtpEmailSender interface."""

    def __init__(
        self,
        config,
        *,
        fail_on_indices: set[int] | None = None,
        partial_refuse_on_indices: dict[int, tuple[str, ...]] | None = None,
        delay_secs: float = 0.0,
    ) -> None:
        self.config = config
        self.sent: list[tuple[str, str]] = []
        self.send_calls: list[dict[str, Any]] = []
        self.attempts = 0
        self.fail_on_indices = set(fail_on_indices or ())
        self.partial_refuse_on_indices = dict(partial_refuse_on_indices or {})
        self.delay_secs = float(delay_secs)
        self._lock = threading.Lock()

    def _collect_secrets(self) -> list[str]:
        return SmtpEmailSender(self.config)._collect_secrets()

    def send(
        self,
        subject: str,
        body: str,
        *,
        recipients: Sequence[str] | None = None,
        timeout_secs: float | None = None,
    ) -> None:
        if self.delay_secs > 0:
            time.sleep(self.delay_secs)
        with self._lock:
            idx = self.attempts
            self.attempts += 1
            targets = tuple(self.config.recipients if recipients is None else recipients)
            if idx in self.fail_on_indices:
                raise EmailSendError(f"simulated smtp failure at #{idx}")
            if idx in self.partial_refuse_on_indices:
                refused = tuple(self.partial_refuse_on_indices[idx])
                raise PartialEmailSendError(
                    f"simulated partial refusal at #{idx}",
                    refused_recipients=refused,
                )
            full_subj = SmtpEmailSender(self.config).build_subject(subject)
            self.sent.append((full_subj, body))
            self.send_calls.append(
                {"subject": full_subj, "body": body, "recipients": targets, "timeout_secs": timeout_secs}
            )


def _enabled_env(**extra: str) -> dict[str, str]:
    base = {
        "ENABLE_EMAIL_ALERTS": "true",
        "ALERT_SMTP_HOST": "smtp.example.invalid",
        "ALERT_SMTP_PORT": "587",
        "ALERT_SMTP_USER": "alerts@example.invalid",
        "ALERT_SMTP_PASS": "placeholder-not-a-secret",
        "ALERT_EMAIL_TO": "ops1@example.invalid, ops2@example.invalid",
    }
    base.update(extra)
    return base


def _load_isolated_plan(name: str = "carry-paper.toml"):
    plan = load_carry_plan(REPO_ROOT / "config" / name)
    return replace(plan, runtime=replace(plan.runtime, record_dir=None))


def test_env_parsing_m6_monitor_aliases_and_secret_hiding() -> None:
    placeholder_a = "-".join(("placeholder", "value", "alpha"))
    placeholder_b = "-".join(("placeholder", "value", "legacy"))
    # m6 ALERT_* schema
    cfg_a = load_email_config(
        {
            "ENABLE_EMAIL_ALERTS": "1",
            "ALERT_SMTP_HOST": "smtp.m6.invalid",
            "ALERT_SMTP_PORT": "465",
            "ALERT_SMTP_USER": "bot@m6.invalid",
            "ALERT_SMTP_PASS": placeholder_a,
            "ALERT_EMAIL_FROM": "Carry Bot <bot@m6.invalid>",
            "ALERT_EMAIL_TO": "a@example.invalid, B@example.invalid, a@example.invalid, invalid_addr",
            "ALERT_EMAIL_SUBJECT_PREFIX": "[carry-live]",
            "CARRY_DAILY_REPORT_HOUR_UTC": "02:30",
        }
    )
    assert cfg_a.enabled is True
    assert cfg_a.host == "smtp.m6.invalid"
    assert cfg_a.port == 465
    assert cfg_a.secure is True
    assert cfg_a.from_addr == "Carry Bot <bot@m6.invalid>"
    assert cfg_a.recipients == ("a@example.invalid", "B@example.invalid")
    assert cfg_a.subject_prefix == "[carry-live]"
    assert (cfg_a.daily_report_hour_utc, cfg_a.daily_report_minute_utc) == (2, 30)
    assert placeholder_a not in repr(cfg_a)
    summary = cfg_a.safe_summary()
    assert summary["password_set"] is True
    assert placeholder_a not in json.dumps(summary)

    # Legacy SMTP_* / EMAIL_* aliases matching monitor/src/notify/config.ts
    cfg_b = load_email_config(
        {
            "ENABLE_ALERT_EMAILS": "yes",
            "SMTP_HOST": "legacy.smtp.invalid",
            "SMTP_PORT": "2525",
            "SMTP_USE_SSL": "false",
            "SMTP_USE_TLS": "true",
            "SMTP_USERNAME": "mailer@legacy.invalid",
            "SMTP_PASSWORD": placeholder_b,
            "EMAIL_TO": "one@legacy.invalid,two@legacy.invalid",
            "SMTP_SUBJECT_PREFIX": "[m6-carry]",
            "CARRY_DAILY_REPORT_HOUR_UTC": "1",
        }
    )
    assert cfg_b.enabled is True
    assert cfg_b.host == "legacy.smtp.invalid"
    assert cfg_b.port == 2525
    assert cfg_b.secure is False
    assert cfg_b.use_tls is True
    assert cfg_b.user == "mailer@legacy.invalid"
    assert cfg_b.password == placeholder_b
    assert cfg_b.from_addr == "mailer@legacy.invalid"
    assert cfg_b.recipients == ("one@legacy.invalid", "two@legacy.invalid")
    assert cfg_b.subject_prefix == "[m6-carry]"
    assert (cfg_b.daily_report_hour_utc, cfg_b.daily_report_minute_utc) == (1, 0)

    # Default enabled when host & recipients set without toggle, fallback from_addr
    cfg_c = load_email_config({"SMTP_HOST": "relay.example.invalid", "SMTP_TO": "ops@relay.example.invalid"})
    assert cfg_c.enabled is True
    assert cfg_c.from_addr == "no-reply@localhost"
    assert cfg_c.subject_prefix == "[carry]"


def test_silent_disable_when_unconfigured_or_disabled(tmp_path: Path) -> None:
    db_path = tmp_path / "paper.sqlite3"
    for env in (
        {},
        {"ALERT_SMTP_HOST": "smtp.example.invalid"},
        {"ALERT_EMAIL_TO": "ops@example.invalid"},
        {**_enabled_env(), "ENABLE_EMAIL_ALERTS": "false"},
    ):
        cfg = load_email_config(env)
        assert cfg.enabled is False
        sender = RecordingSender(cfg)
        notifier = CarryNotifier(state_path=db_path, config=cfg, sender=sender)
        assert notifier.start() is False
        res = notifier.poll_once(now_s=1_800_000_000)
        assert res.emails_sent == 0
        assert res.error is None
        assert sender.sent == []


def test_idempotent_seq_cursor_across_restarts_and_mid_batch_failure(tmp_path: Path) -> None:
    plan = _load_isolated_plan()
    db_path = tmp_path / "cursor.sqlite3"
    cfg = load_email_config(_enabled_env(CARRY_EMAIL_ALERT_COOLDOWN_SECS="0"))
    sender1 = RecordingSender(cfg)
    notifier1 = CarryNotifier(state_path=db_path, config=cfg, plan=plan, sender=sender1)

    # Missing DB before first write -> graceful silent no-op
    assert notifier1.poll_once(now_s=1_800_000_000).processed_events == 0

    # Hold CarryLedger FileLock concurrently while notifier reads mode=ro
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    t0 = 1_800_000_000
    led.set_halt("HALTED_KILL", "daily_loss_kill", t0)
    led.create_position(
        position_id="SOL-C1",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long="SOL-USD-PERP.HYPERLIQUID",
        iid_short="SOL-USDT-SWAP.OKX",
        opened_ts=t0 + 10,
        entry_l=100.0,
        entry_s=100.2,
        entry_basis_bps=20.0,
        target_base_qty=D("1.0"),
        entry_context={"signal_basis_bps": 20.0, "c8_bps_h": 1.2, "c24_bps_h": 1.1, "live_carry_bps_h": 1.4, "rt_cost_bps": 14.5},
    )
    led.update_position_status(
        "SOL-C1", status="OPEN", ts_s=t0 + 20, long_base_qty=D("1.0"), short_base_qty=D("1.0")
    )

    res1 = notifier1.poll_once(now_s=t0 + 25)
    assert res1.error is None
    assert res1.emails_sent == 2  # HALTED_KILL + OPEN SOL-C1
    assert len(sender1.sent) == 2

    state_file = default_notifier_state_path(db_path)
    assert state_file.is_file()
    saved_seq = json.loads(state_file.read_text(encoding="utf-8"))["last_seq"]
    assert saved_seq >= 3

    # Restart new CarryNotifier -> 0 duplicates
    sender2 = RecordingSender(cfg)
    notifier2 = CarryNotifier(state_path=db_path, config=cfg, plan=plan, sender=sender2)
    res2 = notifier2.poll_once(now_s=t0 + 30)
    assert res2.emails_sent == 0
    assert sender2.sent == []

    # Append 2 new events; fail on the 2nd send -> 1st advances cursor, 2nd retried cleanly
    led.record_event("hedge_fallback_unhedged", {"position_id": "SOL-C1", "target": "1.0", "filled": "0.5"}, t0 + 40)
    led.update_position_status(
        "SOL-C1",
        status="CLOSED",
        ts_s=t0 + 3620,
        long_base_qty=D("0"),
        short_base_qty=D("0"),
        price_pnl_usd=D("0.1000"),
        funding_pnl_usd=D("0.0500"),
        fee_usd=D("0.0300"),
        realized_pnl_usd=D("0.1200"),
        close_reason="carry_decay",
    )

    sender3 = RecordingSender(cfg, fail_on_indices={1})
    notifier3 = CarryNotifier(state_path=db_path, config=cfg, plan=plan, sender=sender3)
    res3 = notifier3.poll_once(now_s=t0 + 3625)
    assert res3.emails_sent == 1
    assert res3.error is not None
    assert "单腿未对冲敞口" in sender3.sent[0][0]

    # Retry on new instance after restart: sends ONLY the failed CLOSED email, no duplicate Unhedged!
    sender4 = RecordingSender(cfg)
    notifier4 = CarryNotifier(state_path=db_path, config=cfg, plan=plan, sender=sender4)
    res4 = notifier4.poll_once(now_s=t0 + 3630)
    assert res4.error is None
    assert res4.emails_sent == 1
    assert "平仓通知 SOL HL->OKX" in sender4.sent[0][0]
    led.close()


def test_open_closed_and_zero_fill_abort_emails_via_controller(tmp_path: Path) -> None:
    plan = _load_isolated_plan()
    db_path = tmp_path / "exec_emails.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    gw = DelayedAsyncVenueGateway()
    spec_l = InstrumentSpec("SOL-USD-PERP.HYPERLIQUID", "HL", size_increment=D("0.01"), price_increment=D("0.01"))
    spec_s = InstrumentSpec("SOL-USDT-SWAP.OKX", "OKX", size_increment=D("0.1"), contract_multiplier=D("0.1"), price_increment=D("0.01"))
    gw.register_spec(spec_l)
    gw.register_spec(spec_s)
    specs = {spec_l.instrument_id: spec_l, spec_s.instrument_id: spec_s}

    ctrl = CarryExecutionController(ledger=led, gateway=gw, risk=plan.risk, runtime=plan.runtime, policy=plan.policy)
    t0 = 1_800_000_000
    leg_l = _make_leg("HL", "SOL", interval_h=1, next_settle_ts=t0 + 3600, r8=0.10, r24=0.20, cur_rate=-0.15, bid=100.0, ask=100.02)
    leg_s = _make_leg("OKX", "SOL", interval_h=8, next_settle_ts=t0 + 7200, r8=1.60, r24=1.50, cur_rate=1.85, bid=100.18, ask=100.20)
    cand = EntryCandidate(
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        long_leg=leg_l,
        short_leg=leg_s,
        route_cat="DEX-CEX",
        carry_8h_bps_h=1.50,
        carry_24h_bps_h=1.30,
        basis_bps=17.98,
        rt_cost_bps=float(plan.policy.fee_pair_rt_bps("HL", "OKX")),
        net_score_bps_h=0.69,
    )
    pid, err = ctrl.start_entry(cand, specs=specs, now_s=t0)
    assert err is None and pid is not None

    # Fill maker & hedge with realistic VWAPs differing slightly from signal basis
    # Slice 1 (50 USD -> 0.49/0.50 -> target_base_qty=0.99; drive 2 slices to reach OPEN)
    for step_idx in range(2):
        ts_step = t0 + step_idx * 10 + 1
        mk = next(o for o in reversed(gw.submitted) if o["order_type"] == "POST_ONLY" and o["side"] == "BUY")
        gw.deliver_fill(mk["client_order_id"], filled_base_qty=mk["base_qty"], avg_fill_price=D("99.98"))
        ctrl.poll_active_orders(live_mids={spec_l.instrument_id: 100.01, spec_s.instrument_id: 100.19}, now_s=ts_step, live_quotes={spec_l.instrument_id: (100.0, 100.02), spec_s.instrument_id: (100.18, 100.20)})
        hg = next(o for o in reversed(gw.submitted) if o["order_type"] == "IOC" and o["side"] == "SELL")
        gw.deliver_fill(hg["client_order_id"], filled_base_qty=hg["base_qty"], avg_fill_price=D("100.22"))
        ctrl.poll_active_orders(live_mids={spec_l.instrument_id: 100.01, spec_s.instrument_id: 100.19}, now_s=ts_step + 1, live_quotes={spec_l.instrument_id: (100.0, 100.02), spec_s.instrument_id: (100.18, 100.20)})
        if led.active_positions()[pid]["status"] == "OPEN":
            break
        ctrl.advance_pending_slices(specs=specs, quotes={spec_l.instrument_id: (100.0, 100.02), spec_s.instrument_id: (100.18, 100.20)}, mids={spec_l.instrument_id: 100.01, spec_s.instrument_id: 100.19}, now_s=ts_step + 2)

    assert led.active_positions()[pid]["status"] == "OPEN"

    # Also test a zero-fill aborted entry -> must NOT send CLOSED email
    led.create_position(
        position_id="DOGE-ABORT",
        symbol="DOGE",
        long_venue="HL",
        short_venue="OKX",
        iid_long="DOGE-USD-PERP.HYPERLIQUID",
        iid_short="DOGE-USDT-SWAP.OKX",
        opened_ts=t0 + 100,
        entry_l=0.20,
        entry_s=0.2004,
        entry_basis_bps=20.0,
        target_base_qty=D("500"),
    )
    led.update_position_status("DOGE-ABORT", status="CLOSED", ts_s=t0 + 160, close_reason="entry_maker_timeout")

    cfg = load_email_config(_enabled_env())
    sender = RecordingSender(cfg)
    notifier = CarryNotifier(state_path=db_path, config=cfg, plan=plan, sender=sender)
    res_open = notifier.poll_once(now_s=t0 + 200)
    assert res_open.emails_sent == 1
    subj_open, body_open = sender.sent[0]
    assert subj_open == "[carry] 开仓通知 SOL HL->OKX"
    assert "99.980000" in body_open
    assert "100.220000" in body_open
    assert "锁定入场基差：+23.98 bps" in body_open
    assert "信号预期：+17.98 bps" in body_open
    assert "c8=+1.500" in body_open
    assert "c24=+1.300" in body_open
    assert "实时资费差=+2.000" in body_open
    assert "预计手续费回本：10.5h" in body_open

    # Settle funding and close SOL position
    led.record_funding_settlement(
        position_id=pid, symbol="SOL", venue="OKX", side="SHORT", settle_ts=t0 + 3600,
        rate_bps=10.0, base_qty=D("1.0"), mark_price=100.0, source="okx_public_history", recorded_ts=t0 + 3605,
    )
    ctrl.emergency_close_position(pid, specs=specs, reason="carry_decay", now_s=t0 + 7200, live_mids={spec_l.instrument_id: 100.10, spec_s.instrument_id: 100.15})
    for o in gw.submitted[-2:]:
        qty_b = D(o["qty_contracts"]) * (spec_l.contract_multiplier if o["side"] == "SELL" else spec_s.contract_multiplier)
        gw.deliver_fill(o["client_order_id"], filled_base_qty=qty_b, avg_fill_price=D("100.10") if o["side"] == "SELL" else D("100.15"))
    ctrl.poll_active_orders(live_mids={spec_l.instrument_id: 100.10, spec_s.instrument_id: 100.15}, now_s=t0 + 7205)

    res_close = notifier.poll_once(now_s=t0 + 7210)
    assert res_close.emails_sent == 1
    subj_close, body_close = sender.sent[1]
    assert subj_close.startswith("[carry] 平仓通知 SOL HL->OKX")
    assert "carry_decay" in subj_close and "carry_decay" in body_close
    assert "持仓时长：2.00h" in body_close
    assert "价差盈亏" in body_close and "资金费盈亏" in body_close and "手续费" in body_close and "净盈亏" in body_close
    assert "DOGE-ABORT" not in body_close
    led.close()


def test_risk_alerts_and_anti_storm_throttling(tmp_path: Path) -> None:
    plan = _load_isolated_plan()
    db_path = tmp_path / "alerts.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    t0 = 1_800_000_000

    # 1. Below-threshold slow poll failures (1, 2) must NOT alert; 3rd alerts
    led.record_event("slow_poll_failed", {"consecutive_failures": 1, "error": "timeout 1"}, t0 + 1)
    led.record_event("slow_poll_failed", {"consecutive_failures": 2, "error": "timeout 2"}, t0 + 2)

    cfg = load_email_config(_enabled_env(CARRY_EMAIL_ALERT_COOLDOWN_SECS="1800", CARRY_SLOW_POLL_FAIL_ALERT_THRESHOLD="3"))
    sender = RecordingSender(cfg)
    snap_data = {"ETH": {"HL": {"bid": 1660.0, "ask": 1660.0, "mid": 1660.0}, "OKX": {"bid": 2000.0, "ask": 2000.0, "mid": 2000.0}}}
    notifier = CarryNotifier(
        state_path=db_path,
        config=cfg,
        plan=plan,
        sender=sender,
        market_snapshot_provider=lambda: snap_data,
    )
    assert notifier.poll_once(now_s=t0 + 3).emails_sent == 0

    # 2. Emit all critical risk alert types
    led.record_event("slow_poll_failed", {"consecutive_failures": 3, "error": "SlowPollError: all failed"}, t0 + 10)
    led.record_event("slow_poll_failed", {"consecutive_failures": 4, "error": "SlowPollError: storm"}, t0 + 20)  # throttled
    led.record_event("venue_metadata_stale", {"venue": "BITGET", "reason": "contracts_refresh_failed", "entry_paused": True}, t0 + 25)
    led.record_event("emergency_close_manual_takeover", {"position_id": "P-MT", "reason": "basis_stop_30m", "remaining_long": "1", "remaining_short": "0", "long_failures": 4, "short_failures": 0}, t0 + 30)
    led.record_event("hedge_fallback_unhedged", {"position_id": "P-UH", "target": "1", "filled": "0.4"}, t0 + 35)
    # Direct runtime_flags HALTED_RECONCILE without an event (simulating fingerprint_mismatch)
    with led.conn:
        led.conn.execute("INSERT OR REPLACE INTO runtime_flags(key, value) VALUES ('HALTED_RECONCILE', 'fingerprint_mismatch')")
    # Position approaching soft_margin_guard (20% threshold, 17% adverse move >= 80%*20%=16%) and another triggering soft_margin_guard
    led.create_position(
        position_id="ETH-WARN", symbol="ETH", long_venue="HL", short_venue="OKX",
        iid_long="ETH-USD-PERP.HYPERLIQUID", iid_short="ETH-USDT-SWAP.OKX",
        opened_ts=t0, entry_l=2000.0, entry_s=2002.0, entry_basis_bps=10.0, target_base_qty=D("0.1"),
    )
    led.update_position_status("ETH-WARN", status="OPEN", ts_s=t0 + 1, long_base_qty=D("0.1"), short_base_qty=D("0.1"))
    led.create_position(
        position_id="SOL-SMG", symbol="SOL", long_venue="HL", short_venue="OKX",
        iid_long="SOL-USD-PERP.HYPERLIQUID", iid_short="SOL-USDT-SWAP.OKX",
        opened_ts=t0, entry_l=100.0, entry_s=100.2, entry_basis_bps=20.0, target_base_qty=D("1.0"),
    )
    led.update_position_status("SOL-SMG", status="CLOSING", ts_s=t0 + 40, close_reason="soft_margin_guard_20pct")

    res = notifier.poll_once(now_s=t0 + 50)
    assert res.error is None
    assert res.throttled >= 1
    assert res.emails_sent == 8  # 7 distinct alerts + 1 OPEN email for ETH-WARN
    subjects = "\n".join(s for s, _ in sender.sent)
    assert "[告警][高危] 慢轮询连续失败（已连续 3 次错误）" in subjects
    assert "[告警][高危] BITGET 合约元数据过期 — 已暂停新开仓" in subjects
    assert "[告警][严重] 需人工接管平仓 (P-MT)" in subjects
    assert "[告警][高危] 单腿未对冲敞口" in subjects
    assert "[告警][高危] SOL (SOL-SMG) 触发软保证金保护 (soft_margin_guard)" in subjects
    assert "[告警][严重] 对账异常停机 (HALTED_RECONCILE): fingerprint_mismatch" in subjects
    assert "[告警][高危] ETH (ETH-WARN) 接近软保证金保护 (soft_margin_guard)" in subjects

    # Re-polling within cooldown produces 0 emails; after cooldown elapses (>1800s), repeated event alerts again
    assert notifier.poll_once(now_s=t0 + 100).emails_sent == 0
    led.record_event("slow_poll_failed", {"consecutive_failures": 5, "error": "still down"}, t0 + 1900)
    res_after = notifier.poll_once(now_s=t0 + 1905)
    assert res_after.emails_sent >= 1
    assert any("已连续 5 次错误" in s for s, _ in sender.sent)
    led.close()


def test_daily_report_content_schedule_and_equity_rebalance_hints(tmp_path: Path) -> None:
    plan = _load_isolated_plan()
    rec_dir = tmp_path / "tape"
    rec = CarryRecorder(rec_dir)
    # Record a slow snapshot for standalone fallback verification
    day0_noon = int(datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp())
    day1_midnight_05 = int(datetime(2026, 11, 30, 0, 5, 0, tzinfo=timezone.utc).timestamp())
    rec.record_slow_snapshot(
        ts_s=day1_midnight_05 - 60,
        snapshot={
            "SOL": {
                "HL": _make_leg("HL", "SOL", r8=2.0, cur_rate=2.5, bid=83.0, ask=83.0),
                "OKX": _make_leg("OKX", "SOL", r8=0.5, cur_rate=-1.0, bid=83.5, ask=83.5),
            }
        },
        candidates=[],
        active_count=1,
        subscribed_count=2,
    )
    rec.close()
    plan_with_rec = replace(plan, runtime=replace(plan.runtime, record_dir=rec_dir))

    db_path = tmp_path / "daily.sqlite3"
    led = CarryLedger(db_path, plan_with_rec.fingerprint(), ledger_domain="paper")
    # Closed win yesterday (2026-11-29) + closed loss earlier (2026-11-28) + zero-fill abort
    led.create_position(
        position_id="BTC-OLD-LOSS", symbol="BTC", long_venue="HL", short_venue="OKX",
        iid_long="BTC-USD-PERP.HYPERLIQUID", iid_short="BTC-USDT-SWAP.OKX",
        opened_ts=day0_noon - 90000, entry_l=50000.0, entry_s=50100.0, entry_basis_bps=20.0, target_base_qty=D("0.01"),
    )
    led.update_position_status(
        "BTC-OLD-LOSS", status="CLOSED", ts_s=day0_noon - 80000,
        price_pnl_usd=D("-0.5000"), funding_pnl_usd=D("0.1000"), fee_usd=D("0.1000"), realized_pnl_usd=D("-0.5000"), close_reason="basis_stop_30m",
    )
    led.create_position(
        position_id="ETH-YEST-WIN", symbol="ETH", long_venue="HL", short_venue="OKX",
        iid_long="ETH-USD-PERP.HYPERLIQUID", iid_short="ETH-USDT-SWAP.OKX",
        opened_ts=day0_noon - 7200, entry_l=2000.0, entry_s=2004.0, entry_basis_bps=20.0, target_base_qty=D("0.5"),
    )
    led.update_position_status(
        "ETH-YEST-WIN", status="CLOSED", ts_s=day0_noon,
        price_pnl_usd=D("0.8000"), funding_pnl_usd=D("0.4000"), fee_usd=D("0.1500"), realized_pnl_usd=D("1.0500"), close_reason="carry_decay",
    )
    led.create_position(
        position_id="ZERO-ABORT", symbol="DOGE", long_venue="HL", short_venue="OKX",
        iid_long="DOGE-USD-PERP.HYPERLIQUID", iid_short="DOGE-USDT-SWAP.OKX",
        opened_ts=day0_noon + 10, entry_l=0.2, entry_s=0.2004, entry_basis_bps=20.0, target_base_qty=D("100"),
    )
    led.update_position_status("ZERO-ABORT", status="CLOSED", ts_s=day0_noon + 30, close_reason="entry_aborted:exec_basis_below_min")

    # Open SOL position whose long leg dropped 17% (near soft_margin_guard 20%) and carry inverted (-3.5 bps/h)
    led.create_position(
        position_id="SOL-OPEN-RISK", symbol="SOL", long_venue="HL", short_venue="OKX",
        iid_long="SOL-USD-PERP.HYPERLIQUID", iid_short="SOL-USDT-SWAP.OKX",
        opened_ts=day0_noon + 3600, entry_l=100.0, entry_s=100.1, entry_basis_bps=10.0, target_base_qty=D("1.0"),
    )
    led.update_position_status("SOL-OPEN-RISK", status="OPEN", ts_s=day0_noon + 3605, long_base_qty=D("1.0"), short_base_qty=D("1.0"))
    led.record_funding_settlement(
        position_id="SOL-OPEN-RISK", symbol="SOL", venue="OKX", side="SHORT", settle_ts=day0_noon + 7200,
        rate_bps=5.0, base_qty=D("1.0"), mark_price=95.0, source="okx_public_history", recorded_ts=day0_noon + 7205,
    )

    # First check placeholder when equity_snapshots table does NOT exist
    rep_no_eq = build_daily_report_data(db_path, plan=plan_with_rec, now_s=day1_midnight_05)
    subj_0, body_0 = render_daily_report_email(rep_no_eq)
    assert "每日播报 2026-11-29" in subj_0
    assert "昨日 +1.0500 USD" in subj_0
    assert "累计 +0.5500 USD" in subj_0
    assert "在持 1" in subj_0
    assert "HL->OKX" in body_0 and "50.0%" in body_0  # 1 win / 2 non-aborted closed
    assert "待接入 #182 equity_snapshots" in body_0
    assert "[预警] SOL (SOL-OPEN-RISK)" in body_0
    assert "soft_margin_guard" in body_0 and "carry_inversion" in body_0

    # Add #182-style equity_snapshots table to test rebalance hint integration
    with led.conn:
        led.conn.execute(
            "CREATE TABLE equity_snapshots (ts INTEGER NOT NULL, venue TEXT NOT NULL, equity_usd TEXT NOT NULL, available_margin_usd TEXT NOT NULL, margin_ratio REAL)"
        )
        led.conn.execute("INSERT INTO equity_snapshots VALUES (?, 'HL', '500.00', '420.00', 0.16)", (day1_midnight_05,))
        led.conn.execute("INSERT INTO equity_snapshots VALUES (?, 'OKX', '500.00', '70.00', 0.86)", (day1_midnight_05,))

    # Scheduled trigger test: start before midnight, advance past 00:05 UTC -> fires once, never twice on restart
    cfg = load_email_config(_enabled_env(CARRY_DAILY_REPORT_HOUR_UTC="00:05"))
    sender = RecordingSender(cfg)
    notifier = CarryNotifier(state_path=db_path, config=cfg, plan=plan_with_rec, sender=sender, skip_existing_on_first_run=True)
    res_before = notifier.poll_once(now_s=day1_midnight_05 - 600)
    assert res_before.daily_report_sent is False

    res_at = notifier.poll_once(now_s=day1_midnight_05)
    assert res_at.daily_report_sent is True
    daily_msgs = [m for m in sender.sent if "每日播报" in m[0]]
    assert len(daily_msgs) == 1
    assert "[调仓] 调仓建议：OKX 保证金偏紧" in daily_msgs[0][1]
    assert "从闲置的 HL" in daily_msgs[0][1]

    # Restarting same UTC day must NOT resend daily report
    notifier_restart = CarryNotifier(state_path=db_path, config=cfg, plan=plan_with_rec, sender=sender, skip_existing_on_first_run=True)
    assert notifier_restart.poll_once(now_s=day1_midnight_05 + 120).daily_report_sent is False
    assert len([m for m in sender.sent if "每日播报" in m[0]]) == 1
    led.close()


def test_smtp_timeout_auth_failure_isolation_and_credential_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    dummy_pw = "-".join(("dummy", "redact", "value", "42"))
    b64_auth = base64.b64encode(f"\x00bot@example.invalid\x00{dummy_pw}".encode("utf-8")).decode("ascii")
    b64_pw = base64.b64encode(dummy_pw.encode("utf-8")).decode("ascii")

    # Direct sanitize_error redaction test
    dirty = (
        f"AUTH PLAIN {b64_auth} failed pass={dummy_pw} "
        f"url=https://user:{dummy_pw}@smtp.example.invalid/send Authorization: Bearer tok12345"
    )
    clean = sanitize_error(dirty, secrets=[dummy_pw, b64_auth])
    assert dummy_pw not in clean
    assert b64_auth not in clean
    assert b64_pw not in clean
    assert "tok12345" not in clean
    assert "[redacted-secret]" in clean

    # Mock smtplib.SMTP raising SMTPAuthenticationError with secret & b64 embedded
    calls: list[str] = []

    class FakeStartTlsSmtp:
        def __init__(self, host, port, timeout=None) -> None:
            calls.append(f"SMTP:{host}:{port}:{timeout}")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            calls.append("ehlo")

        def has_extn(self, name):
            return name == "starttls"

        def starttls(self, context=None):
            calls.append("starttls")

        def login(self, user, password):
            calls.append(f"login:{user}")
            raise smtplib.SMTPAuthenticationError(535, f"5.7.8 Auth failed for {password} ({b64_auth})".encode())

        def send_message(self, *args, **kwargs):
            calls.append("send_message")
            return {}

    monkeypatch.setattr(smtplib, "SMTP", FakeStartTlsSmtp)
    cfg = load_email_config(
        {
            "ENABLE_EMAIL_ALERTS": "true",
            "ALERT_SMTP_HOST": "smtp.example.invalid",
            "ALERT_SMTP_PORT": "587",
            "ALERT_SMTP_USER": "bot@example.invalid",
            "ALERT_SMTP_PASS": dummy_pw,
            "ALERT_EMAIL_TO": "ops@example.invalid",
        }
    )
    sender = SmtpEmailSender(cfg)
    with pytest.raises(EmailSendError) as exc_info:
        sender.send("Test", "Body")
    assert dummy_pw not in str(exc_info.value)
    assert b64_auth not in str(exc_info.value)
    assert b64_pw not in str(exc_info.value)
    assert "SMTPAuthenticationError" in str(exc_info.value)
    assert "starttls" in calls

    # Mock smtplib.SMTP_SSL raising TimeoutError and verify CarryNotifier.poll_once isolates cleanly
    ssl_calls: list[str] = []

    class FakeSslSmtp:
        def __init__(self, host, port, timeout=None, context=None) -> None:
            ssl_calls.append(f"SMTP_SSL:{host}:{port}")
            raise TimeoutError(f"timed out connecting with {dummy_pw}")

    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSslSmtp)
    cfg_ssl = load_email_config(
        {
            "ENABLE_EMAIL_ALERTS": "true",
            "ALERT_SMTP_HOST": "smtp.example.invalid",
            "ALERT_SMTP_PORT": "465",
            "ALERT_SMTP_USER": "bot@example.invalid",
            "ALERT_SMTP_PASS": dummy_pw,
            "ALERT_EMAIL_TO": "ops@example.invalid",
        }
    )
    db_path = tmp_path / "err_iso.sqlite3"
    plan = _load_isolated_plan()
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    led.set_halt("HALTED_KILL", "daily_loss_kill", 1_800_000_000)

    caplog.set_level(logging.WARNING)
    notifier = CarryNotifier(state_path=db_path, config=cfg_ssl, plan=plan)
    res = notifier.poll_once(now_s=1_800_000_010)
    assert res.error is not None
    assert dummy_pw not in res.error
    assert ssl_calls == ["SMTP_SSL:smtp.example.invalid:465"]
    assert all(dummy_pw not in rec.getMessage() for rec in caplog.records)
    # Cursor must NOT advance past failed event
    assert json.loads(default_notifier_state_path(db_path).read_text())["last_seq"] == 0
    led.close()


def test_send_test_email_cli_and_run_node_daemon_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Unconfigured -> exit 2
    for key in ("ENABLE_EMAIL_ALERTS", "ENABLE_ALERT_EMAILS", "ALERT_SMTP_HOST", "SMTP_HOST", "ALERT_EMAIL_TO", "EMAIL_TO", "SMTP_TO"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr("src.carry.notifier.load_dotenv_if_available", lambda *_a, **_kw: False)
    assert carry_cli_main(["--send-test-email"]) == 2
    assert "disabled" in capsys.readouterr().err

    # 2. Mocked SMTP success via carry.cli and carry.notifier
    sent_msgs: list[Any] = []

    class OkSmtp:
        def __init__(self, host, port, timeout=None) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            pass

        def has_extn(self, name):
            return False

        def login(self, user, password):
            pass

        def send_message(self, msg, from_addr=None, to_addrs=None):
            sent_msgs.append((msg["Subject"], msg.get_content(), from_addr, to_addrs))

    cli_pw = "-".join(("placeholder", "cli", "pass"))
    monkeypatch.setattr(smtplib, "SMTP", OkSmtp)
    monkeypatch.setenv("ENABLE_EMAIL_ALERTS", "true")
    monkeypatch.setenv("ALERT_SMTP_HOST", "smtp.mock.invalid")
    monkeypatch.setenv("ALERT_SMTP_PORT", "587")
    monkeypatch.setenv("ALERT_SMTP_USER", "sender@mock.invalid")
    monkeypatch.setenv("ALERT_SMTP_PASS", cli_pw)
    monkeypatch.setenv("ALERT_EMAIL_TO", "dest@mock.invalid")

    rc1 = carry_cli_main(["--config", str(REPO_ROOT / "config" / "carry-paper.toml"), "--send-test-email"])
    assert rc1 == 0
    assert "Test email sent" in capsys.readouterr().out
    rc2 = notifier_cli_main(["--state", str(tmp_path / "x.sqlite3"), "--send-test-email"])
    assert rc2 == 0
    assert len(sent_msgs) == 2
    assert "测试邮件" in sent_msgs[0][0]

    # 3. Auth failure redacts password on stderr and returns 1
    class FailSmtp(OkSmtp):
        def login(self, user, password):
            raise smtplib.SMTPAuthenticationError(535, f"bad pass {password}".encode())

    monkeypatch.setattr(smtplib, "SMTP", FailSmtp)
    rc_fail = carry_cli_main(["--send-test-email"])
    assert rc_fail == 1
    err_out = capsys.readouterr().err
    assert cli_pw not in err_out
    assert "[redacted-secret]" in err_out

    # 4. run_node starts and stops notifier daemon thread cleanly without blocking
    import src.carry.runtime as carry_runtime

    plan = replace(
        _load_isolated_plan(),
        state_path=tmp_path / "run_node.sqlite3",
    )
    led = CarryLedger(plan.state_path, plan.fingerprint(), ledger_domain="paper")
    monkeypatch.setattr(smtplib, "SMTP", OkSmtp)
    seen_threads: list[str] = []

    class FakeHandle:
        def stop(self) -> None:
            pass

    class FakeNode:
        def handle(self):
            return FakeHandle()

        def run(self) -> None:
            seen_threads.extend(t.name for t in threading.enumerate() if t.name == "carry-email-notifier")

    class FakeStrat:
        recorder = None

        def notifier_market_snapshot(self):
            return {}

        def close_slow_poller(self, wait: bool = False) -> None:
            pass

        def close_external_gateways(self, timeout: float = 2.0) -> None:
            pass

    monkeypatch.setattr(carry_runtime, "build_live_node", lambda _plan, mode: (FakeNode(), led, FakeStrat()))
    rc_node = carry_runtime.run_node(plan, mode="paper", duration_secs=0, environ=_enabled_env(CARRY_EMAIL_POLL_SECS="1"))
    assert rc_node == 0
    assert "carry-email-notifier" in seen_threads
    assert not any(t.name == "carry-email-notifier" and t.is_alive() for t in threading.enumerate())


def test_baseline_config_fingerprints_unchanged_with_smtp_env(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = {
        "carry-live.toml": (
            "/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/live.sqlite3",
            "d90851835399132a5d8631b0957970704301853e4c3b146ff5d4497eb274571c",
        ),
        "carry-paper.toml": (
            "/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper.sqlite3",
            "8a000727ac1d0ca2f466ac61c3237c20837bfe2557490b02cffa9542427b7481",
        ),
        "carry-paper-bitget.toml": (
            "/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper-bitget.sqlite3",
            "f704411754bd2e38351f0611b30b37add00aadb1d84280ad3359072ccabc8a84",
        ),
    }
    for env_patch in ({}, _enabled_env(CARRY_DAILY_REPORT_HOUR_UTC="04:00")):
        for k, v in env_patch.items():
            monkeypatch.setenv(k, v)
        for name, (canon_sp, fp) in expected.items():
            plan = load_carry_plan(REPO_ROOT / "config" / name)
            assert replace(plan, state_path=Path(canon_sp)).fingerprint() == fp


def test_strategy_slow_poll_stale_meta_events_and_notifier_cli_once_daily(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from src.carry.funding_feed import PublicCarryFeed
    from src.carry.runtime import _SlowPollResult, _create_carry_strategy

    plan = _load_isolated_plan("carry-paper-bitget.toml")
    db_path = tmp_path / "strat_events.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    strat = _create_carry_strategy(plan, led, mode="paper")

    # 1. Consecutive slow poll errors increment and emit slow_poll_failed events
    for i in range(1, 4):
        strat._pending_slow_result = _SlowPollResult(poll_ts_s=1_800_000_000 + i, snapshot=None, error=f"err_{i}")
        assert strat._consume_pending_slow_snapshot() is False
    ev_rows = led.conn.execute("SELECT payload FROM events WHERE kind='slow_poll_failed' ORDER BY seq ASC").fetchall()
    assert [json.loads(r["payload"])["consecutive_failures"] for r in ev_rows] == [1, 2, 3]

    # 2. Fresh snapshot resets failure count, exports immutable snapshot only when enabled, emits venue_metadata_stale once
    strat.feed = PublicCarryFeed(venues=("HL", "OKX", "BITGET"))
    strat.feed._bitget_entry_paused = True
    strat.feed._bitget_contracts_refresh_error = "contracts_refresh_failed:TimeoutError"
    strat._specs_from_cache = lambda: {}
    now_s = int(time.time())
    snap = {"SOL": {"HL": _make_leg("HL", "SOL", bid=100.0, ask=100.1), "OKX": _make_leg("OKX", "SOL", bid=100.2, ask=100.3)}}
    strat._pending_slow_result = _SlowPollResult(poll_ts_s=now_s, snapshot=snap)
    assert strat._consume_pending_slow_snapshot() is True
    assert strat._consecutive_slow_poll_failures == 0
    assert dict(strat.notifier_market_snapshot()) == {}

    strat.enable_notifier_snapshots(True)
    strat._pending_slow_result = _SlowPollResult(poll_ts_s=now_s + 1, snapshot=snap)
    assert strat._consume_pending_slow_snapshot() is True
    assert strat.notifier_market_snapshot()["SOL"]["HL"]["bid"] == 100.0
    stale_rows = led.conn.execute("SELECT payload FROM events WHERE kind='venue_metadata_stale'").fetchall()
    assert len(stale_rows) == 1
    assert json.loads(stale_rows[0]["payload"])["venue"] == "BITGET"

    # 3. Notifier CLI --once and --send-daily-report
    sent_cli: list[tuple[str, str]] = []

    class OkCliSmtp:
        def __init__(self, host, port, timeout=None) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            pass

        def has_extn(self, name):
            return False

        def login(self, user, password):
            pass

        def send_message(self, msg, from_addr=None, to_addrs=None):
            sent_cli.append((msg["Subject"], msg.get_content()))
            return {}

    monkeypatch.setattr(smtplib, "SMTP", OkCliSmtp)
    for k, v in _enabled_env(CARRY_SLOW_POLL_FAIL_ALERT_THRESHOLD="3").items():
        monkeypatch.setenv(k, v)

    assert notifier_cli_main(["--state", str(db_path), "--once"]) == 0
    once_out = json.loads(capsys.readouterr().out)
    assert once_out["emails_sent"] == 2  # slow_poll_failed (#3) + venue_metadata_stale
    assert notifier_cli_main(["--state", str(db_path), "--send-daily-report"]) == 0
    assert "Daily report sent" in capsys.readouterr().out
    assert any("每日播报" in s for s, _ in sent_cli)
    led.close()


def test_shutdown_stop_performs_bounded_final_flush_and_preserves_pending_on_timeout(tmp_path: Path) -> None:
    plan = _load_isolated_plan()
    db_path = tmp_path / "flush_shutdown.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")

    cfg = load_email_config(_enabled_env(CARRY_EMAIL_POLL_SECS="60", CARRY_EMAIL_TIMEOUT_SECS="15"))
    sender = RecordingSender(cfg)
    notifier = CarryNotifier(state_path=db_path, config=cfg, plan=plan, sender=sender)
    assert notifier.start() is True
    # Wait briefly until initial poll finishes and thread sleeps on _stop_event.wait(60)
    deadline = time.monotonic() + 2.0
    while notifier._thread is not None and not notifier._stop_event.is_set():
        if (default_notifier_state_path(db_path).exists() or time.monotonic() > deadline):
            break
        time.sleep(0.02)

    t0 = int(time.time())
    led.set_halt("HALTED_RECONCILE", "shutdown_timeout:pos1", t0)
    led.record_event("graceful_shutdown_timeout", {"blockers": ["pos1"], "elapsed_secs": 30.0}, t0 + 1)

    t_start = time.monotonic()
    notifier.stop(timeout=2.0)
    elapsed = time.monotonic() - t_start
    assert elapsed < 2.0
    assert len(sender.sent) == 2
    assert any("HALTED_RECONCILE" in s for s, _ in sender.sent)
    assert any("优雅停机排空超时" in s for s, _ in sender.sent)
    assert all(c["timeout_secs"] is not None and c["timeout_secs"] <= 2.0 for c in sender.send_calls)
    assert json.loads(default_notifier_state_path(db_path).read_text())["last_seq"] == 2

    # Slow sender exceeding stop timeout must not block shutdown and must preserve unsent cursor
    led.record_event("emergency_close_manual_takeover", {"position_id": "P-SLOW", "reason": "test"}, t0 + 2)
    slow_sender = RecordingSender(cfg, delay_secs=0.6)
    notifier2 = CarryNotifier(state_path=db_path, config=cfg, plan=plan, sender=slow_sender)
    assert notifier2.start() is True
    time.sleep(0.05)
    t_slow_start = time.monotonic()
    notifier2.stop(timeout=0.3)
    assert (time.monotonic() - t_slow_start) < 1.0
    assert json.loads(default_notifier_state_path(db_path).read_text())["last_seq"] == 2
    led.close()


def test_daily_open_mtm_uses_opening_fill_vwaps_and_plan_fee_fallback(tmp_path: Path) -> None:
    from src.carry.review import load_review_report

    plan = _load_isolated_plan()
    db_path = tmp_path / "mtm_vwap.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    t0 = int(datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp())

    # Signal mids were 100 / 101, but opening fills occurred at 99 (long) and 102 (short) with unreported fees
    led.create_position(
        position_id="SOL-VWAP",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long="SOL-USD-PERP.HYPERLIQUID",
        iid_short="SOL-USDT-SWAP.OKX",
        opened_ts=t0,
        entry_l=100.0,
        entry_s=101.0,
        entry_basis_bps=99.5,
        target_base_qty=D("1.0"),
    )
    led.register_order_intent(
        client_order_id="mk-vwap-l",
        position_id="SOL-VWAP",
        venue="HL",
        instrument_id="SOL-USD-PERP.HYPERLIQUID",
        side="BUY",
        role="MAKER_OPEN",
        order_type="POST_ONLY",
        qty_contracts=D("1.0"),
        base_qty=D("1.0"),
        price=D("99.0"),
        ts_s=t0 + 1,
    )
    led.update_order_state(
        "mk-vwap-l",
        status="FILLED",
        filled_base_qty=D("1.0"),
        fill_price=D("99.0"),
        venue_order_id="V-L",
        fee_usd=None,
        ts_s=t0 + 2,
    )
    led.register_order_intent(
        client_order_id="hg-vwap-s",
        position_id="SOL-VWAP",
        venue="OKX",
        instrument_id="SOL-USDT-SWAP.OKX",
        side="SELL",
        role="HEDGE_OPEN",
        order_type="IOC",
        qty_contracts=D("10.0"),
        base_qty=D("1.0"),
        price=D("102.0"),
        ts_s=t0 + 3,
    )
    led.update_order_state(
        "hg-vwap-s",
        status="FILLED",
        filled_base_qty=D("1.0"),
        fill_price=D("102.0"),
        venue_order_id="V-S",
        fee_usd=None,
        ts_s=t0 + 4,
    )
    led.update_position_status("SOL-VWAP", status="OPEN", ts_s=t0 + 5, long_base_qty=D("1.0"), short_base_qty=D("1.0"))

    now_s = t0 + 3600
    snap = {
        "SOL": {
            "HL": {"bid": 100.0, "ask": 100.0, "mid": 100.0, "fetched_ts": now_s},
            "OKX": {"bid": 101.0, "ask": 101.0, "mid": 101.0, "fetched_ts": now_s},
        }
    }
    rev_expected = load_review_report(db_path, plan=plan, now_s=now_s)
    rep = build_daily_report_data(db_path, plan=plan, now_s=now_s, market_snapshot=snap)
    assert len(rep["open_positions"]) == 1
    op = rep["open_positions"][0]
    assert op["mtm_price_pnl_usd"] == "2.0000"
    assert op["fee_usd"] == rev_expected["positions"][0]["fee_usd"] == "0.0658"
    assert op["mtm_net_pnl_usd"] == "1.9342"
    # Stored strategy entry basis is +99.5 bps while fill VWAPs (99 / 102) drive MTM price PnL
    assert op["entry_basis_bps"] == pytest.approx(99.5)
    assert op["margin_headroom_pct"] == pytest.approx(20.0)
    led.close()


def test_cross_process_state_lock_prevents_duplicate_delivery(tmp_path: Path) -> None:
    plan = _load_isolated_plan()
    db_path = tmp_path / "lock_dedup.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    led.record_event(
        "emergency_close_manual_takeover",
        {"position_id": "P-LOCK", "reason": "basis_stop_30m", "remaining_long": "1", "remaining_short": "0", "long_failures": 4, "short_failures": 0},
        1_800_000_000,
    )

    cfg = load_email_config(_enabled_env())
    shared_state = tmp_path / "shared.notifier_state.json"
    sender_a = RecordingSender(cfg, delay_secs=0.15)
    sender_b = RecordingSender(cfg, delay_secs=0.15)
    n_a = CarryNotifier(state_path=db_path, notifier_state_path=shared_state, config=cfg, plan=plan, sender=sender_a)
    n_b = CarryNotifier(state_path=db_path, notifier_state_path=shared_state, config=cfg, plan=plan, sender=sender_b)

    results: list[Any] = []
    t1 = threading.Thread(target=lambda: results.append(n_a.poll_once(now_s=1_800_000_010)))
    t2 = threading.Thread(target=lambda: results.append(n_b.poll_once(now_s=1_800_000_010)))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)
    assert sum(r.emails_sent for r in results) == 1
    assert len(sender_a.sent) + len(sender_b.sent) == 1

    # Verify true cross-process OS flock blocks concurrent process until released
    lock_file = Path(f"{shared_state.resolve()}.lock")
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import fcntl, sys, time; "
                "fh = open(sys.argv[1], 'a+b'); "
                "fh.write(b'0'); fh.flush(); "
                "fcntl.flock(fh.fileno(), fcntl.LOCK_EX); "
                "print('LOCKED', flush=True); "
                "sys.stdin.read(1)"
            ),
            str(lock_file),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "LOCKED"
        led.record_event("hedge_fallback_unhedged", {"position_id": "P-LOCK2", "target": "1", "filled": "0.5"}, 1_800_000_020)
        res_blocked = n_a.poll_once(now_s=1_800_000_025, timeout_budget_secs=0.15)
        assert res_blocked.emails_sent == 0
        assert res_blocked.error is not None and "lock" in res_blocked.error
    finally:
        if holder.stdin is not None:
            holder.stdin.close()
        holder.wait(timeout=5.0)

    res_unblocked = n_a.poll_once(now_s=1_800_000_030)
    assert res_unblocked.error is None
    assert res_unblocked.emails_sent == 1
    led.close()


def test_partial_smtp_refusal_retries_only_refused_recipient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _load_isolated_plan()
    db_path = tmp_path / "partial_refusal.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    led.record_event("hedge_fallback_unhedged", {"position_id": "P-PARTIAL", "target": "1", "filled": "0.2"}, 1_800_000_000)

    send_attempts: list[list[str]] = []

    class PartialSmtp:
        def __init__(self, host, port, timeout=None) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            pass

        def has_extn(self, name):
            return False

        def login(self, user, password):
            pass

        def send_message(self, msg, from_addr=None, to_addrs=None):
            addrs = list(to_addrs or ())
            send_attempts.append(addrs)
            if len(send_attempts) == 1:
                return {"ops2@example.invalid": (450, b"4.2.1 try again later")}
            return {}

    monkeypatch.setattr(smtplib, "SMTP", PartialSmtp)
    cfg = load_email_config(_enabled_env())
    notifier = CarryNotifier(state_path=db_path, config=cfg, plan=plan)

    res1 = notifier.poll_once(now_s=1_800_000_010)
    assert res1.error is not None and "partial SMTP refusal" in res1.error
    assert res1.emails_sent == 0
    assert send_attempts == [["ops1@example.invalid", "ops2@example.invalid"]]
    saved1 = json.loads(default_notifier_state_path(db_path).read_text())
    assert saved1["last_seq"] == 0
    assert saved1["pending_recipients"] == {"seq:1": ["ops2@example.invalid"]}

    # Retry on a fresh instance (simulating restart) must mail ONLY ops2@example.invalid
    notifier2 = CarryNotifier(state_path=db_path, config=cfg, plan=plan)
    res2 = notifier2.poll_once(now_s=1_800_000_040)
    assert res2.error is None
    assert res2.emails_sent == 1
    assert send_attempts[1] == ["ops2@example.invalid"]
    saved2 = json.loads(default_notifier_state_path(db_path).read_text())
    assert saved2["last_seq"] == 1
    assert saved2["pending_recipients"] == {}
    led.close()


def test_open_gzip_rollover_preserves_todays_complete_record(tmp_path: Path) -> None:
    rec_dir = tmp_path / "tape"
    rec = CarryRecorder(rec_dir)
    t_yest = int(datetime(2026, 11, 29, 23, 59, 0, tzinfo=timezone.utc).timestamp())
    t_today = int(datetime(2026, 11, 30, 0, 1, 0, tzinfo=timezone.utc).timestamp())

    rec.record_slow_snapshot(
        ts_s=t_yest,
        snapshot={"SOL": {"HL": _make_leg("HL", "SOL", bid=100.0, ask=100.0), "OKX": _make_leg("OKX", "SOL", bid=100.2, ask=100.2)}},
        candidates=[],
        active_count=0,
        subscribed_count=0,
    )
    rec.record_slow_snapshot(
        ts_s=t_today,
        snapshot={"SOL": {"HL": _make_leg("HL", "SOL", bid=110.0, ask=110.0), "OKX": _make_leg("OKX", "SOL", bid=110.2, ask=110.2)}},
        candidates=[],
        active_count=0,
        subscribed_count=0,
    )
    # Keep today's gzip stream open & unclosed while testing both pointer fast path and gzip fallback
    try:
        assert (rec_dir / "latest_slow_snapshot.json").is_file()
        snap_fast = _load_latest_recorded_market_snapshot(rec_dir, now_s=t_today + 30, max_age_secs=300)
        assert snap_fast["_meta"]["ts"] == t_today
        assert snap_fast["SOL"]["HL"]["bid"] == 110.0

        (rec_dir / "latest_slow_snapshot.json").unlink()
        snap = _load_latest_recorded_market_snapshot(rec_dir, now_s=t_today + 30, max_age_secs=300)
        assert snap["_meta"]["ts"] == t_today
        assert snap["SOL"]["HL"]["bid"] == 110.0
    finally:
        rec.close()


def test_stale_per_leg_quotes_rejected_in_alerts_and_daily_mtm(tmp_path: Path) -> None:
    plan = _load_isolated_plan()
    db_path = tmp_path / "stale_legs.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    now_s = int(datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp())
    stale_ts = now_s - 86400

    led.create_position(
        position_id="ETH-STALE",
        symbol="ETH",
        long_venue="HL",
        short_venue="OKX",
        iid_long="ETH-USD-PERP.HYPERLIQUID",
        iid_short="ETH-USDT-SWAP.OKX",
        opened_ts=now_s - 3600,
        entry_l=2000.0,
        entry_s=2002.0,
        entry_basis_bps=10.0,
        target_base_qty=D("0.1"),
    )
    led.update_position_status("ETH-STALE", status="OPEN", ts_s=now_s - 3590, long_base_qty=D("0.1"), short_base_qty=D("0.1"))

    stale_snap = {
        "ETH": {
            "HL": {"bid": 1660.0, "ask": 1660.0, "mid": 1660.0, "fetched_ts": stale_ts},
            "OKX": {"bid": 2000.0, "ask": 2000.0, "mid": 2000.0, "fetched_ts": stale_ts},
        }
    }
    cfg = load_email_config(_enabled_env())
    sender = RecordingSender(cfg)
    notifier = CarryNotifier(
        state_path=db_path,
        config=cfg,
        plan=plan,
        sender=sender,
        skip_existing_on_first_run=True,
        market_snapshot_provider=lambda: stale_snap,
    )
    res = notifier.poll_once(now_s=now_s)
    assert res.emails_sent == 0
    assert not any("接近" in s for s, _ in sender.sent)

    rep = build_daily_report_data(db_path, plan=plan, now_s=now_s, market_snapshot=stale_snap)
    op = rep["open_positions"][0]
    assert op["mtm_price_pnl_usd"] is None
    assert op["basis_now_bps"] is None
    assert op["margin_headroom_pct"] is None
    assert op["warnings"] == []
    led.close()


def test_disabled_strategy_skips_snapshot_export_and_enabled_swaps_reference(tmp_path: Path) -> None:
    from types import MappingProxyType
    from src.carry.runtime import _create_carry_strategy

    plan = _load_isolated_plan()
    led = CarryLedger(tmp_path / "snap_gate.sqlite3", plan.fingerprint(), ledger_domain="paper")
    strat = _create_carry_strategy(plan, led, mode="paper")
    strat._specs_from_cache = lambda: {}
    now_s = int(time.time())
    snap = {"SOL": {"HL": _make_leg("HL", "SOL", bid=100.0, ask=100.1), "OKX": _make_leg("OKX", "SOL", bid=100.2, ask=100.3)}}

    strat._apply_slow_snapshot(snap, poll_ts_s=now_s)
    assert isinstance(strat.notifier_market_snapshot(), MappingProxyType)
    assert len(strat.notifier_market_snapshot()) == 0

    strat.enable_notifier_snapshots(True)
    strat._apply_slow_snapshot(snap, poll_ts_s=now_s)
    ref1 = strat.notifier_market_snapshot()
    ref2 = strat.notifier_market_snapshot()
    assert isinstance(ref1, MappingProxyType)
    assert ref1 is ref2
    assert ref1["SOL"]["HL"]["bid"] == 100.0

    strat.enable_notifier_snapshots(False)
    assert len(strat.notifier_market_snapshot()) == 0
    led.close()


def test_risk_headroom_and_approaching_alert_match_strategy_stored_entry_while_mtm_uses_vwap(
    tmp_path: Path,
) -> None:
    plan = _load_isolated_plan()
    db_path = tmp_path / "risk_anchor.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    t0 = int(datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc).timestamp())

    # Strategy recorded entry_l=100, entry_s=100.5, entry_basis_bps=50.0, whereas actual fills had VWAPs 90 and 105.
    led.create_position(
        position_id="SOL-RISK-ANCHOR",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long="SOL-USD-PERP.HYPERLIQUID",
        iid_short="SOL-USDT-SWAP.OKX",
        opened_ts=t0,
        entry_l=100.0,
        entry_s=100.5,
        entry_basis_bps=50.0,
        target_base_qty=D("1.0"),
    )
    led.register_order_intent(
        client_order_id="mk-risk-l",
        position_id="SOL-RISK-ANCHOR",
        venue="HL",
        instrument_id="SOL-USD-PERP.HYPERLIQUID",
        side="BUY",
        role="MAKER_OPEN",
        order_type="POST_ONLY",
        qty_contracts=D("1.0"),
        base_qty=D("1.0"),
        price=D("90.0"),
        ts_s=t0 + 1,
    )
    led.update_order_state(
        "mk-risk-l",
        status="FILLED",
        filled_base_qty=D("1.0"),
        fill_price=D("90.0"),
        venue_order_id="V-RISK-L",
        fee_usd=D("0"),
        ts_s=t0 + 2,
    )
    led.register_order_intent(
        client_order_id="hg-risk-s",
        position_id="SOL-RISK-ANCHOR",
        venue="OKX",
        instrument_id="SOL-USDT-SWAP.OKX",
        side="SELL",
        role="HEDGE_OPEN",
        order_type="IOC",
        qty_contracts=D("10.0"),
        base_qty=D("1.0"),
        price=D("105.0"),
        ts_s=t0 + 3,
    )
    led.update_order_state(
        "hg-risk-s",
        status="FILLED",
        filled_base_qty=D("1.0"),
        fill_price=D("105.0"),
        venue_order_id="V-RISK-S",
        fee_usd=D("0"),
        ts_s=t0 + 4,
    )
    led.update_position_status(
        "SOL-RISK-ANCHOR",
        status="OPEN",
        ts_s=t0 + 5,
        long_base_qty=D("1.0"),
        short_base_qty=D("1.0"),
    )

    # At mid_l=83.0, adv_l from stored entry_l=100 is 17.0% (>= 0.80 * 20% = 16% -> triggers Approaching alert),
    # whereas from fill VWAP=90.0 it would only be 7.78% and miss the approaching warning.
    # Meanwhile mid_l=83, mid_s=85 widens current basis above stored entry_basis_bps=50.0 cleanly for basis_headroom.
    now_s = t0 + 3600
    snap = {
        "SOL": {
            "HL": {"bid": 83.0, "ask": 83.0, "mid": 83.0, "fetched_ts": now_s},
            "OKX": {"bid": 85.0, "ask": 85.0, "mid": 85.0, "fetched_ts": now_s},
        }
    }
    guard_pct = float(
        plan.risk.soft_margin_guard_pct if plan.risk.soft_margin_guard_pct > 0 else plan.risk.margin_guard_pct
    )
    basis_stop_bps = float(plan.risk.basis_stop_bps)
    basis_now = (85.0 - 83.0) / 84.0 * 1e4

    rep = build_daily_report_data(db_path, plan=plan, now_s=now_s, market_snapshot=snap)
    op = rep["open_positions"][0]
    assert op["mtm_price_pnl_usd"] == "13.0000"
    assert rep["venue_used_notional_usd"]["HL"] == pytest.approx(90.0)
    assert rep["venue_used_notional_usd"]["OKX"] == pytest.approx(105.0)
    assert op["entry_basis_bps"] == pytest.approx(50.0)
    assert op["basis_headroom_bps"] == pytest.approx(basis_stop_bps - (basis_now - 50.0))
    assert op["margin_headroom_pct"] == pytest.approx(guard_pct - 17.0)
    assert any("基差止损 (basis_stop) 剩余空间=" in w for w in op["warnings"])
    assert any("剩余空间=3.00%（不利波动=17.00%）" in w for w in op["warnings"])

    cfg = load_email_config(_enabled_env())
    sender = RecordingSender(cfg)
    notifier = CarryNotifier(
        state_path=db_path,
        config=cfg,
        plan=plan,
        sender=sender,
        skip_existing_on_first_run=True,
        market_snapshot_provider=lambda: snap,
    )
    res = notifier.poll_once(now_s=now_s)
    assert res.emails_sent == 1
    assert any("接近" in subj and "17.00%" in body for subj, body in sender.sent)
    led.close()


def test_permanent_550_and_bounded_450_partial_refusal_do_not_block_later_critical_alerts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    plan = _load_isolated_plan()
    db_path = tmp_path / "bounded_partial.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    led.record_event("hedge_fallback_unhedged", {"position_id": "P-1", "target": "1", "filled": "0.2"}, 1_800_000_000)
    led.record_event("graceful_shutdown_timeout", {"elapsed_secs": 30, "blockers": ["P-1"]}, 1_800_000_001)

    delivered_to_healthy: list[str] = []
    send_attempts: list[list[str]] = []

    class BoundedRefusalSmtp:
        def __init__(self, host, port, timeout=None) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            pass

        def has_extn(self, name):
            return False

        def login(self, user, password):
            pass

        def send_message(self, msg, from_addr=None, to_addrs=None):
            addrs = list(to_addrs or ())
            send_attempts.append(addrs)
            subj = str(msg["Subject"])
            # All-refused retry for only flaky450@example.invalid -> SMTPRecipientsRefused
            if addrs == ["flaky450@example.invalid"]:
                raise smtplib.SMTPRecipientsRefused({"flaky450@example.invalid": (450, b"4.2.1 try again later")})

            refused: dict[str, tuple[int, bytes]] = {}
            accepted: list[str] = []
            for a in addrs:
                if a == "bad550@example.invalid":
                    refused[a] = (550, b"5.1.1 user unknown")
                elif a == "flaky450@example.invalid" and "优雅停机排空超时" not in subj:
                    refused[a] = (450, b"4.2.1 mailbox temporarily unavailable")
                else:
                    accepted.append(a)
            if "ops1@example.invalid" in accepted:
                delivered_to_healthy.append(subj)
            if not accepted:
                raise smtplib.SMTPRecipientsRefused(refused)
            return refused

    monkeypatch.setattr(smtplib, "SMTP", BoundedRefusalSmtp)
    cfg = load_email_config(
        _enabled_env(ALERT_EMAIL_TO="ops1@example.invalid, bad550@example.invalid, flaky450@example.invalid")
    )
    caplog.set_level("WARNING")
    notifier = CarryNotifier(state_path=db_path, config=cfg, plan=plan, max_partial_retries=3)

    # Attempt 1 on seq:1 -> ops1 receives seq:1, bad550 (5xx) is dropped immediately, only flaky450 (4xx) is queued.
    res1 = notifier.poll_once(now_s=1_800_000_010)
    assert res1.error is not None and "partial SMTP refusal" in res1.error
    saved1 = json.loads(default_notifier_state_path(db_path).read_text())
    assert saved1["last_seq"] == 0
    assert saved1["pending_recipients"] == {"seq:1": ["flaky450@example.invalid"]}
    assert "bad550@example.invalid" in caplog.text

    # Retries 1 and 2 on flaky450 remain queued (max_partial_retries=3)
    res2 = notifier.poll_once(now_s=1_800_000_030, respect_backoff=True)
    assert res2.error is not None
    assert json.loads(default_notifier_state_path(db_path).read_text())["pending_retry_counts"] == {"seq:1": 1}

    res3 = notifier.poll_once(now_s=1_800_000_100, respect_backoff=True)
    assert res3.error is not None
    assert json.loads(default_notifier_state_path(db_path).read_text())["pending_retry_counts"] == {"seq:1": 2}

    # Retry 3 hits max_partial_retries=3 -> drops flaky450 for seq:1, clears backoff, and immediately delivers seq:2!
    res4 = notifier.poll_once(now_s=1_800_000_200, respect_backoff=True)
    assert res4.error is None
    assert notifier._consecutive_send_failures == 0
    assert notifier._next_retry_ts == 0
    saved4 = json.loads(default_notifier_state_path(db_path).read_text())
    assert saved4["last_seq"] == 2
    assert saved4["pending_recipients"] == {}
    assert saved4["pending_retry_counts"] == {}
    assert any("优雅停机排空超时" in s for s in delivered_to_healthy)

    # Pure 550 partial refusal (healthy recipient accepts, only bad550 refused) advances immediately with zero retry.
    led.record_event("halt:custom_test", {"reason": "pure_550_drop_check"}, 1_800_000_250)
    cfg_two = load_email_config(_enabled_env(ALERT_EMAIL_TO="ops1@example.invalid, bad550@example.invalid"))
    notifier_two = CarryNotifier(state_path=db_path, config=cfg_two, plan=plan, max_partial_retries=3)
    before_attempts = len(send_attempts)
    res5 = notifier_two.poll_once(now_s=1_800_000_260)
    assert res5.error is None
    assert res5.emails_sent == 1
    assert len(send_attempts) - before_attempts == 1
    saved5 = json.loads(default_notifier_state_path(db_path).read_text())
    assert saved5["last_seq"] == 3
    assert saved5["pending_recipients"] == {}
    assert "placeholder-not-a-secret" not in caplog.text
    led.close()


def test_latest_snapshot_pointer_fast_path_and_stale_day_skip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gzip
    import os
    import src.carry.notifier as carry_notifier

    rec_dir = tmp_path / "tape"
    rec_dir.mkdir()
    now_s = int(datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp())

    # 1. Corrupt gzip is bypassed when latest_slow_snapshot.json is fresh and not older than gz
    gz_today = rec_dir / "slow_snapshots_20261130.jsonl.gz"
    gz_today.write_bytes(b"not-valid-gzip-bytes")
    ptr = rec_dir / "latest_slow_snapshot.json"
    ptr.write_text(
        json.dumps(
            {
                "ts": now_s - 30,
                "legs": [
                    {"s": "BTC", "v": "HL", "b": 90000.0, "a": 90010.0, "mp": 90005.0},
                ],
            }
        ),
        encoding="utf-8",
    )
    os.utime(gz_today, (1_800_000_000, 1_800_000_000))
    os.utime(ptr, (1_800_000_000, 1_800_000_000))

    gzip_calls: list[Path] = []
    real_gzip_open = gzip.open

    def tracking_gzip_open(filename, *args, **kwargs):
        gzip_calls.append(Path(filename))
        return real_gzip_open(filename, *args, **kwargs)

    monkeypatch.setattr(carry_notifier.gzip, "open", tracking_gzip_open)

    snap_fresh = _load_latest_recorded_market_snapshot(rec_dir, now_s=now_s, max_age_secs=300)
    assert snap_fresh["_meta"]["ts"] == now_s - 30
    assert snap_fresh["BTC"]["HL"]["bid"] == 90000.0
    assert gzip_calls == []

    # 2. Stale pointer (mtime >= gz mtime) short-circuits to {} without decompressing gz
    ptr.write_text(
        json.dumps(
            {
                "ts": now_s - 3600,
                "legs": [{"s": "BTC", "v": "HL", "b": 90000.0, "a": 90010.0, "mp": 90005.0}],
            }
        ),
        encoding="utf-8",
    )
    os.utime(ptr, (1_800_000_005, 1_800_000_005))
    assert _load_latest_recorded_market_snapshot(rec_dir, now_s=now_s, max_age_secs=300) == {}
    assert gzip_calls == []

    # 3. Fallback path skips old-date YYYYMMDD .jsonl.gz files before opening them
    gz_today.unlink()
    ptr.unlink()
    gz_old = rec_dir / "slow_snapshots_20200101.jsonl.gz"
    gz_old.write_bytes(b"corrupt-should-never-open")
    assert _load_latest_recorded_market_snapshot(rec_dir, now_s=now_s, max_age_secs=300) == {}
    assert gzip_calls == []


def test_chinese_email_utf8_wire_encoding_and_alert_rendering(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_msgs: list[Any] = []

    class CaptureSmtp:
        def __init__(self, host, port, timeout=None) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            pass

        def has_extn(self, name):
            return False

        def login(self, user, password):
            pass

        def send_message(self, msg, from_addr=None, to_addrs=None):
            captured_msgs.append(msg)
            return {}

    monkeypatch.setattr(smtplib, "SMTP", CaptureSmtp)
    cfg = load_email_config(_enabled_env())
    sender = SmtpEmailSender(cfg)
    assert sender.build_subject("") == "[carry] 通知"

    cn_subject = "[告警][严重] 对账异常停机"
    cn_body = "风险告警 [严重]：对账异常停机\n详情：余额不匹配，请立即核查"
    sender.send(cn_subject, cn_body)

    assert len(captured_msgs) == 1
    msg = captured_msgs[0]
    assert msg.as_bytes().isascii() is True
    assert msg["Content-Transfer-Encoding"] == "base64"
    assert msg.get_content_charset() == "utf-8"
    assert str(msg["Subject"]) == f"[carry] {cn_subject}"
    assert msg.get_content().rstrip("\n") == cn_body

    secret_tok = "dummy-alert-secret-999"
    subj_crit, body_crit = render_risk_alert_email(
        severity="CRITICAL",
        alert_type="HALTED_KILL",
        title="触发日内亏损熔断",
        ts_s=1_800_000_000,
        details=f"触发熔断，详情包含 api_key={secret_tok} 需脱敏",
        halts={},
        open_positions_count=2,
        seq=42,
        action_hint="请人工核查未平仓持仓",
    )
    assert subj_crit == "[告警][严重] 触发日内亏损熔断"
    assert "风险告警 [严重]：触发日内亏损熔断" in body_crit
    assert "告警类型：风控熔断停机 (HALTED_KILL)" in body_crit
    assert "活跃持仓=2 | 活跃停机标记=无" in body_crit
    assert "建议操作：请人工核查未平仓持仓" in body_crit
    assert secret_tok not in body_crit
    assert "[redacted]" in body_crit

    subj_high, body_high = render_risk_alert_email(
        severity="HIGH",
        alert_type="slow_poll_failed",
        title="慢轮询异常",
        ts_s=1_800_000_010,
        details="连续超时",
        halts={"HALTED_KILL": "daily_loss"},
        open_positions_count=1,
    )
    assert subj_high == "[告警][高危] 慢轮询异常"
    assert "告警类型：慢轮询连续失败 (slow_poll_failed)" in body_high
    assert "活跃停机标记=HALTED_KILL=daily_loss" in body_high
