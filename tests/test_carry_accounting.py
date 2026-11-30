"""Unit tests for Issue #182: equity/margin snapshots, open MTM, attribution & funding bill reconcile."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from typing import Any

import pytest

from src.carry.account_reader import (
    CarryStartupAccountReader,
    StartupSnapshotError,
    VenueEquitySnapshot,
    VenueFundingBill,
)
from src.carry.config import load_carry_plan
from src.carry.ledger import CarryLedger
from src.carry.notifier import (
    CarryNotifier,
    build_daily_report_data,
    load_email_config,
    render_daily_report_email,
)
from src.carry.recorder import CarryRecorder
from src.carry.review import format_review_text, load_review_report, main as review_main
from src.carry.runtime import _create_carry_strategy
from tests.test_carry_email_notifier import RecordingSender, _enabled_env
from tests.test_carry_mvp import _make_leg

D = Decimal
REPO_ROOT = Path(__file__).resolve().parents[1]


def _placeholder_env() -> dict[str, str]:
    return {
        "HYPERLIQUID_ACCOUNT_ADDRESS": "0x" + "11" * 20,
        "LIGHTER_ACCOUNT_INDEX": "42",
        "LIGHTER_AUTH_TOKEN": "placeholder-lighter-auth-1",
        "OKX_API_KEY": "placeholder-okx-key-1",
        "OKX_API_SECRET": "placeholder-okx-sec-1",
        "OKX_API_PASSPHRASE": "placeholder-okx-pass-1",
        "BYBIT_API_KEY": "placeholder-bybit-key-1",
        "BYBIT_API_SECRET": "placeholder-bybit-sec-1",
        "BITGET_API_KEY": "placeholder-bitget-key-1",
        "BITGET_API_SECRET": "placeholder-bitget-sec-1",
        "BITGET_API_PASSPHRASE": "placeholder-bitget-pass-1",
    }


def _create_95ba5a1_legacy_db(db_path: Path, *, fingerprint: str, domain: str) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE meta (id INTEGER PRIMARY KEY CHECK (id=1), fingerprint TEXT NOT NULL, created_ts INTEGER NOT NULL, ledger_domain TEXT);
            CREATE TABLE positions (
                position_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, long_venue TEXT NOT NULL, short_venue TEXT NOT NULL,
                iid_long TEXT NOT NULL, iid_short TEXT NOT NULL, status TEXT NOT NULL, opened_ts INTEGER NOT NULL,
                closed_ts INTEGER, entry_l REAL NOT NULL, entry_s REAL NOT NULL, entry_basis_bps REAL NOT NULL,
                target_base_qty TEXT NOT NULL, long_base_qty TEXT NOT NULL, short_base_qty TEXT NOT NULL,
                realized_pnl_usd TEXT NOT NULL DEFAULT '0', close_reason TEXT
            );
            CREATE TABLE orders (
                client_order_id TEXT PRIMARY KEY, position_id TEXT NOT NULL, venue TEXT NOT NULL, instrument_id TEXT NOT NULL,
                side TEXT NOT NULL, role TEXT NOT NULL, order_type TEXT NOT NULL, qty_contracts TEXT NOT NULL,
                base_qty TEXT NOT NULL, price TEXT, status TEXT NOT NULL, filled_base_qty TEXT NOT NULL DEFAULT '0',
                venue_order_id TEXT, created_ts INTEGER NOT NULL, updated_ts INTEGER NOT NULL
            );
            CREATE TABLE funding_settlements (
                position_id TEXT NOT NULL, symbol TEXT NOT NULL, venue TEXT NOT NULL, side TEXT NOT NULL,
                settle_ts INTEGER NOT NULL, rate_bps REAL NOT NULL, base_qty TEXT NOT NULL, mark_price REAL NOT NULL,
                funding_usd TEXT NOT NULL, source TEXT NOT NULL, recorded_ts INTEGER NOT NULL,
                PRIMARY KEY (position_id, venue, settle_ts)
            );
            CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE daily_stats (utc_day TEXT PRIMARY KEY, realized_pnl_usd TEXT NOT NULL, consecutive_unhedged INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE runtime_flags (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """
        )
        conn.execute("INSERT INTO meta VALUES (1, ?, 1800000000, ?)", (fingerprint, domain))
        conn.execute(
            "INSERT INTO positions VALUES ('LEG-1', 'SOL', 'HL', 'OKX', 'SOL-USD-PERP.HYPERLIQUID', 'SOL-USDT-SWAP.OKX', 'OPEN', 1800000000, NULL, 100.0, 100.2, 20.0, '1.0', '1.0', '1.0', '0', NULL)"
        )
        conn.execute(
            "INSERT INTO funding_settlements VALUES ('LEG-1', 'SOL', 'OKX', 'SHORT', 1800003600, 10.0, '1.0', 100.0, '0.1000', 'okx_public_history', 1800003610)"
        )


def test_account_reader_five_venue_equity_paper_skip_and_sanitization() -> None:
    env = _placeholder_env()
    now_s = 1_800_000_500

    # Ensure zero I/O or credential checks on instantiation
    reader_no_env = CarryStartupAccountReader(
        environment="mainnet",
        environ={},
        http_request=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected network call")),
    )
    assert reader_no_env.fetch_venue_equity("GATE", now_s=now_s) is None
    assert reader_no_env.fetch_venue_equity("BINANCE", now_s=now_s) is None
    assert reader_no_env.fetch_equity_snapshots(("GATE", "BINANCE"), now_s=now_s) == []

    def ok_http(method: str, url: str, *, headers=None, body=None, timeout=10.0) -> Any:
        if "hyperliquid.xyz" in url:
            assert body["type"] == "clearinghouseState"
            # HL with open long position: totalRawUsd is negative while equity_usd - total_upl gives wallet balance
            return {
                "marginSummary": {
                    "accountValue": "512.50",
                    "totalMarginUsed": "102.50",
                    "totalRawUsd": "-387.50",
                },
                "withdrawable": "410.00",
                "assetPositions": [{"position": {"coin": "ETH", "szi": "0.5", "unrealizedPnl": "12.50"}}],
            }
        if "zklighter.elliot.ai/api/v1/account" in url:
            return {
                "code": 200,
                "accounts": [
                    {
                        "account_index": 42,
                        "index": 42,
                        "collateral": "500.00",
                        "total_asset_value": "508.00",
                        "available_balance": "406.40",
                    }
                ],
            }
        if "okx.com/api/v5/account/balance" in url:
            # OKX mgnRatio=20.5 (>100% maintenance coverage); margin_ratio must use imr / totalEq = 0.25, NOT 20.5
            return {
                "code": "0",
                "data": [
                    {
                        "totalEq": "600.00",
                        "imr": "150.00",
                        "mgnRatio": "20.5",
                        "details": [{"ccy": "USDT", "cashBal": "595.00", "availEq": "450.00", "eqUsd": "600.00"}],
                    }
                ],
            }
        if "bybit.com/v5/account/wallet-balance" in url:
            return {
                "retCode": 0,
                "result": {
                    "list": [
                        {
                            "totalWalletBalance": "490.00",
                            "totalEquity": "500.00",
                            "totalAvailableBalance": "375.00",
                            "totalInitialMargin": "125.00",
                            "accountIMRate": "0.25",
                        }
                    ]
                },
            }
        if "api.bitget.com/api/v2/mix/account/accounts" in url:
            return {
                "code": "00000",
                "data": [
                    {
                        "marginCoin": "USDT",
                        "accountEquity": "520.00",
                        "unrealizedPL": "20.00",
                        "crossedMaxAvailable": "416.00",
                        "crossedRiskRate": "0.20",
                    }
                ],
            }
        raise AssertionError(f"unexpected {method} {url}")

    reader = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=ok_http)
    snaps = reader.fetch_equity_snapshots(
        ("HL", "LIGHTER", "OKX", "BYBIT", "BITGET", "GATE", "BINANCE", "HL"),
        now_s=now_s,
    )
    by_v = {s.venue: s for s in snaps}
    assert list(by_v.keys()) == ["HL", "LIGHTER", "OKX", "BYBIT", "BITGET"]
    assert by_v["HL"] == VenueEquitySnapshot("HL", D("500.00"), D("512.50"), D("410.00"), D("0.200000"), now_s)
    assert by_v["LIGHTER"] == VenueEquitySnapshot("LIGHTER", D("500.00"), D("508.00"), D("406.40"), D("0.200000"), now_s)
    assert by_v["OKX"] == VenueEquitySnapshot("OKX", D("595.00"), D("600.00"), D("450.00"), D("0.250000"), now_s)
    assert by_v["BYBIT"] == VenueEquitySnapshot("BYBIT", D("490.00"), D("500.00"), D("375.00"), D("0.250000"), now_s)
    assert by_v["BITGET"] == VenueEquitySnapshot("BITGET", D("500.00"), D("520.00"), D("416.00"), D("0.200000"), now_s)

    # Error isolation + strict sanitization (no credentials, URLs, or payloads leak)
    def leaky_error_http(method: str, url: str, *, headers=None, body=None, timeout=10.0) -> Any:
        if "bybit.com" in url:
            raise StartupSnapshotError(
                "BYBIT error at https://private.example.invalid/signed?sig=placeholder-sig-1 "
                f"key={env['BYBIT_API_KEY']} sec={env['BYBIT_API_SECRET']} Bearer placeholder-bearer-99"
            )
        if "api.bitget.com" in url:
            return {"code": "40085", "msg": "Unified account is not supported"}
        return ok_http(method, url, headers=headers, body=body, timeout=timeout)

    err_reader = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=leaky_error_http)
    errors_out: dict[str, str] = {}
    partial_snaps = err_reader.fetch_equity_snapshots(("HL", "BYBIT", "BITGET"), now_s=now_s, errors_out=errors_out)
    assert [s.venue for s in partial_snaps] == ["HL"]
    assert set(errors_out.keys()) == {"BYBIT", "BITGET"}
    assert "placeholder-bybit-key-1" not in errors_out["BYBIT"]
    assert "placeholder-bybit-sec-1" not in errors_out["BYBIT"]
    assert "private.example.invalid" not in errors_out["BYBIT"]
    assert "placeholder-bearer-99" not in errors_out["BYBIT"]
    assert "[redacted]" in errors_out["BYBIT"]
    assert "[redacted-url]" in errors_out["BYBIT"]
    assert "UTA" in errors_out["BITGET"]

    # Without errors_out, sanitized error propagates
    with pytest.raises(StartupSnapshotError) as exc_info:
        err_reader.fetch_equity_snapshots(("BYBIT",), now_s=now_s)
    assert "placeholder-bybit-sec-1" not in str(exc_info.value)
    assert "private.example.invalid" not in str(exc_info.value)


def test_account_reader_five_venue_funding_bills_filtering_and_sanitization() -> None:
    env = _placeholder_env()
    t0 = 1_800_000_000
    seen_lighter_auth: list[str | None] = []

    def bills_http(method: str, url: str, *, headers=None, body=None, timeout=10.0) -> Any:
        if "hyperliquid.xyz" in url:
            assert body["type"] == "userFunding"
            return [
                {
                    "time": (t0 + 3600) * 1000,
                    "hash": "0xabc1",
                    "delta": {"type": "funding", "coin": "xyz:NVDA", "usdc": "-0.1200", "szi": "1.0", "fundingRate": "0.0002"},
                },
                {
                    "time": (t0 - 7200) * 1000,
                    "hash": "0xold",
                    "delta": {"type": "funding", "coin": "SOL", "usdc": "0.50", "szi": "-2.0", "fundingRate": "0.0005"},
                },
            ]
        if "zklighter.elliot.ai/api/v1/positionFunding" in url:
            seen_lighter_auth.append((headers or {}).get("Authorization"))
            if "cursor=" not in url:
                return {
                    "code": 200,
                    "position_fundings": [
                        {"market_id": 7, "timestamp": t0 + 3600, "change": "0.2500", "rate": "0.0001", "position_size": "5.0", "funding_id": "lf-1"}
                    ],
                    "next_cursor": "p2",
                }
            return {
                "code": 200,
                "position_fundings": [
                    {"symbol": "ETH", "timestamp": t0 + 3600, "change": "-0.05", "funding_id": "lf-2"}
                ],
                "next_cursor": "",
            }
        if "okx.com/api/v5/account/bills" in url:
            return {
                "code": "0",
                "data": [
                    {"billId": "okx-b1", "type": "8", "subType": "174", "ccy": "USDT", "instId": "SOL-USDT-SWAP", "balChg": "0.1800", "ts": str((t0 + 3600) * 1000)}
                ],
            }
        if "bybit.com/v5/account/transaction-log" in url:
            return {
                "retCode": 0,
                "result": {
                    "list": [
                        {
                            "id": "byb-t1",
                            "type": "SETTLEMENT",
                            "symbol": "SOLUSDT",
                            "currency": "USDT",
                            "funding": "-0.0900",
                            "fundingRate": "0.0001",
                            "size": "1.0",
                            "transactionTime": str((t0 + 3600) * 1000),
                        }
                    ],
                    "nextPageCursor": "",
                },
            }
        if "api.bitget.com/api/v2/mix/account/bill" in url:
            return {
                "code": "00000",
                "data": {
                    "bills": [
                        {
                            "billId": "bg-1",
                            "symbol": "NVDAUSDT",
                            "businessType": "contract_settle_fee",
                            "amount": "0.3100",
                            "coin": "USDT",
                            "cTime": str((t0 + 3600) * 1000),
                        }
                    ],
                    "endId": "",
                },
            }
        raise AssertionError(f"unexpected {method} {url}")

    reader = CarryStartupAccountReader(
        environment="mainnet",
        environ=env,
        http_request=bills_http,
        lighter_auth_token_provider=lambda: "placeholder-provider-tok-9",
    )
    bills = reader.fetch_funding_bills(
        ("HL", "LIGHTER", "OKX", "BYBIT", "BITGET", "GATE", "BINANCE"),
        start_ts=t0,
        end_ts=t0 + 7200,
        symbols=("NVDA", "SOL"),
        market_id_to_symbol={7: "SOL"},
    )
    assert seen_lighter_auth == ["placeholder-provider-tok-9", "placeholder-provider-tok-9"]
    by_key = {(b.venue, b.symbol): b for b in bills}
    assert set(by_key.keys()) == {
        ("HL", "NVDA"),
        ("LIGHTER", "SOL"),
        ("OKX", "SOL"),
        ("BYBIT", "SOL"),
        ("BITGET", "NVDA"),
    }
    assert by_key[("HL", "NVDA")].instrument_id == "xyz:NVDA-USD-PERP.HYPERLIQUID"
    assert by_key[("HL", "NVDA")].funding_usd == D("-0.1200")
    assert by_key[("LIGHTER", "SOL")].funding_usd == D("0.2500")
    assert by_key[("OKX", "SOL")].funding_usd == D("0.1800")
    assert by_key[("BYBIT", "SOL")].funding_usd == D("-0.0900")
    assert by_key[("BITGET", "NVDA")].funding_usd == D("0.3100")

    # Provider token sanitization on error
    def fail_lighter(_m, _u, **_kw):
        raise StartupSnapshotError("auth failed token=placeholder-provider-tok-9 https://private.example.invalid/x")

    bad_reader = CarryStartupAccountReader(
        environment="mainnet",
        environ=env,
        http_request=fail_lighter,
        lighter_auth_token_provider=lambda: "placeholder-provider-tok-9",
    )
    with pytest.raises(StartupSnapshotError) as exc_info:
        bad_reader.fetch_venue_funding_bills("LIGHTER", start_ts=t0, end_ts=t0 + 7200)
    assert "placeholder-provider-tok-9" not in str(exc_info.value)
    assert "private.example.invalid" not in str(exc_info.value)


def test_ledger_migration_equity_history_and_funding_reconciliation(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")

    # 1. Upgrade 95ba5a1-style DB with funding_settlements lacking reconcile columns and no equity_snapshots
    db_legacy = tmp_path / "legacy_upgrade.sqlite3"
    _create_95ba5a1_legacy_db(db_legacy, fingerprint=plan.fingerprint(), domain="paper")
    led = CarryLedger(db_legacy, plan.fingerprint(), ledger_domain="paper")
    assert led.is_halted() == (False, None)
    fs_cols = {r["name"] for r in led.conn.execute("PRAGMA table_info(funding_settlements)").fetchall()}
    assert {"actual_funding_usd", "reconcile_diff_usd", "reconciled_bill_id", "reconciled_ts", "reconcile_status"} <= fs_cols
    eq_cols = {r["name"] for r in led.conn.execute("PRAGMA table_info(equity_snapshots)").fetchall()}
    assert {"ts_s", "venue", "wallet_balance_usd", "equity_usd", "available_margin_usd", "margin_ratio", "source"} <= eq_cols

    # Matched reconcile within tolerance (inferred=0.1000, actual=0.1100, diff=0.0100 <= abs 0.05) -> no event
    res_match = led.reconcile_funding_settlement(
        position_id="LEG-1",
        venue="OKX",
        settle_ts=1_800_003_600,
        actual_funding_usd=D("0.1100"),
        bill_id="okx-bill-1",
        reconciled_ts=1_800_003_650,
    )
    assert res_match is not None and res_match["status"] == "MATCHED" and res_match["deviation"] is False
    # Idempotent repeat returns None
    assert led.reconcile_funding_settlement(
        position_id="LEG-1",
        venue="OKX",
        settle_ts=1_800_003_600,
        actual_funding_usd=D("0.9999"),
        bill_id="okx-bill-2",
        reconciled_ts=1_800_003_660,
    ) is None
    assert led.conn.execute("SELECT COUNT(*) FROM events WHERE kind='funding_reconcile_deviation'").fetchone()[0] == 0

    # Deviation exceeding tolerance emits sanitized audit event
    assert led.record_funding_settlement(
        position_id="LEG-1",
        symbol="SOL",
        venue="HL",
        side="LONG",
        settle_ts=1_800_003_600,
        rate_bps=10.0,
        base_qty=D("1.0"),
        mark_price=100.0,
        source="hl_public_history",
        recorded_ts=1_800_003_610,
    )
    res_dev = led.reconcile_funding_settlement(
        position_id="LEG-1",
        venue="HL",
        settle_ts=1_800_003_600,
        actual_funding_usd=D("-0.2500"),
        bill_id="hl-bill-9",
        reconciled_ts=1_800_003_655,
    )
    assert res_dev is not None and res_dev["status"] == "DEVIATION" and res_dev["deviation"] is True
    assert res_dev["diff_usd"] == "-0.1500"
    dev_rows = led.conn.execute("SELECT payload FROM events WHERE kind='funding_reconcile_deviation'").fetchall()
    assert len(dev_rows) == 1
    assert json.loads(dev_rows[0]["payload"])["bill_id"] == "hl-bill-9"
    led.close()

    # 2. Pre-#182 manually created equity_snapshots(ts NOT NULL, ...) table migration & insertion
    db_pre182 = tmp_path / "pre182_eq.sqlite3"
    led_pre = CarryLedger(db_pre182, plan.fingerprint(), ledger_domain="paper")
    with led_pre.conn:
        led_pre.conn.execute("DROP TABLE equity_snapshots")
        led_pre.conn.execute(
            "CREATE TABLE equity_snapshots (ts INTEGER NOT NULL, venue TEXT NOT NULL, equity_usd TEXT NOT NULL, available_margin_usd TEXT NOT NULL, margin_ratio REAL)"
        )
        led_pre.conn.execute("INSERT INTO equity_snapshots VALUES (1800000000, 'HL', '500.00', '450.00', 0.10)")
    led_pre.close()

    led_migrated = CarryLedger(db_pre182, plan.fingerprint(), ledger_domain="paper")
    led_migrated.record_equity_snapshot(
        ts_s=1_800_000_300,
        venue="HL",
        wallet_balance_usd=D("510.00"),
        equity_usd=D("512.00"),
        available_margin_usd=D("460.00"),
        margin_ratio=D("0.101563"),
    )
    latest = led_migrated.latest_equity_snapshots()
    assert len(latest) == 1 and latest[0]["equity_usd"] == "512.0000"
    hist = led_migrated.equity_snapshots_history(venue="HL")
    assert len(hist) == 2 and hist[0]["ts_s"] == 1_800_000_000 and hist[1]["ts_s"] == 1_800_000_300
    led_migrated.close()


def test_config_fingerprint_and_legacy_fingerprint_invariance(tmp_path: Path) -> None:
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
        "carry-paper-gate.toml": (
            "/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper-gate.sqlite3",
            "df25a458172843194323fc36fd47c419499af385837d8c4bc0b401fd92b244e8",
        ),
    }
    for name, (canon_sp, fp) in expected.items():
        plan = load_carry_plan(REPO_ROOT / "config" / name)
        canon_plan = replace(plan, state_path=Path(canon_sp))
        assert canon_plan.fingerprint() == fp
        overridden = replace(
            canon_plan,
            runtime=replace(
                canon_plan.runtime,
                equity_poll_secs=60,
                funding_reconcile_poll_secs=120,
                funding_reconcile_abs_threshold_usd=D("0.25"),
                funding_reconcile_rel_threshold_pct=D("25.0"),
            ),
        )
        assert overridden.fingerprint() == canon_plan.fingerprint()
        assert overridden.legacy_fingerprint() == canon_plan.legacy_fingerprint()

    toml_copy = tmp_path / "custom.toml"
    base_txt = (REPO_ROOT / "config" / "carry-live.toml").read_text(encoding="utf-8")
    toml_copy.write_text(
        base_txt
        + "\nequity_poll_secs = 90\nfunding_reconcile_poll_secs = 180\n"
        + 'funding_reconcile_abs_threshold_usd = "0.10"\nfunding_reconcile_rel_threshold_pct = "20.0"\n',
        encoding="utf-8",
    )
    loaded = load_carry_plan(toml_copy)
    assert loaded.runtime.equity_poll_secs == 90
    assert loaded.runtime.funding_reconcile_poll_secs == 180
    assert loaded.runtime.funding_reconcile_abs_threshold_usd == D("0.10")
    assert loaded.runtime.funding_reconcile_rel_threshold_pct == D("20.0")
    assert (
        replace(loaded, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/live.sqlite3")).fingerprint()
        == expected["carry-live.toml"][1]
    )


def test_runtime_accounting_paper_skip_flat_readonly_and_live_reconcile(tmp_path: Path) -> None:
    # 1. Paper mode must never trigger private account reads
    paper_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    paper_led = CarryLedger(tmp_path / "paper_acct.sqlite3", paper_plan.fingerprint(), ledger_domain="paper")

    class _ExplodingReader:
        def fetch_equity_snapshots(self, *_a, **_kw):
            raise AssertionError("paper mode must never call fetch_equity_snapshots")

        def fetch_funding_bills(self, *_a, **_kw):
            raise AssertionError("paper mode must never call fetch_funding_bills")

    paper_strat = _create_carry_strategy(paper_plan, paper_led, mode="paper", account_reader=_ExplodingReader())  # type: ignore[arg-type]
    res_paper = paper_strat.poll_accounting_once(now_s=1_800_000_000)
    assert res_paper == {
        "equity_saved": 0,
        "equity_errors": 0,
        "funding_reconciled": 0,
        "funding_deviations": 0,
        "funding_errors": 0,
    }
    assert paper_led.latest_equity_snapshots() == []
    paper_led.close()

    # 2. Readonly/live with empty positions: polls equity (isolating per-venue errors) and skips funding bills
    live_plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    live_led = CarryLedger(tmp_path / "live_acct.sqlite3", live_plan.fingerprint(), ledger_domain="live")
    now_s = 1_800_000_000

    class _MockReader:
        def __init__(self) -> None:
            self.equity_calls = 0
            self.bill_calls = 0
            self.bills_to_return: list[VenueFundingBill] = []

        def fetch_equity_snapshots(self, venues, *, now_s=None, errors_out=None):
            self.equity_calls += 1
            if errors_out is not None:
                errors_out["BYBIT"] = "HTTP 503 during startup account read"
            return [
                VenueEquitySnapshot("HL", D("500.00"), D("505.00"), D("405.00"), D("0.198020"), now_s or 0),
                VenueEquitySnapshot("OKX", D("500.00"), D("498.00"), D("398.00"), D("0.200803"), now_s or 0),
            ]

        def fetch_funding_bills(self, venues, *, start_ts, end_ts, symbols=None, market_id_to_symbol=None, errors_out=None):
            self.bill_calls += 1
            return list(self.bills_to_return)

    mock_reader = _MockReader()
    live_strat = _create_carry_strategy(live_plan, live_led, mode="readonly", account_reader=mock_reader)  # type: ignore[arg-type]
    live_strat.reconciled = True
    res_flat = live_strat.poll_accounting_once(now_s=now_s)
    assert res_flat["equity_saved"] == 2
    assert res_flat["equity_errors"] == 1
    assert mock_reader.equity_calls == 1
    assert mock_reader.bill_calls == 0  # flat / no unreconciled settlements -> skips private funding bills!
    assert len(live_led.latest_equity_snapshots()) == 2
    assert live_led.is_halted() == (False, None)

    # 3. Active position crosses settlements -> reconciles one MATCHED (OKX) and one DEVIATION (HL)
    live_led.create_position(
        position_id="SOL-REC-1",
        symbol="SOL",
        long_venue="HL",
        short_venue="OKX",
        iid_long="SOL-USD-PERP.HYPERLIQUID",
        iid_short="SOL-USDT-SWAP.OKX",
        opened_ts=now_s - 100,
        entry_l=100.0,
        entry_s=100.2,
        entry_basis_bps=20.0,
        target_base_qty=D("1.0"),
    )
    live_led.update_position_status("SOL-REC-1", status="OPEN", ts_s=now_s - 90, long_base_qty=D("1.0"), short_base_qty=D("1.0"))
    live_led.record_funding_settlement(
        position_id="SOL-REC-1", symbol="SOL", venue="HL", side="LONG",
        settle_ts=now_s + 3600, rate_bps=10.0, base_qty=D("1.0"), mark_price=100.0,
        source="hl_public_history", recorded_ts=now_s + 3605,
    )
    live_led.record_funding_settlement(
        position_id="SOL-REC-1", symbol="SOL", venue="OKX", side="SHORT",
        settle_ts=now_s + 3600, rate_bps=20.0, base_qty=D("1.0"), mark_price=100.0,
        source="okx_public_history", recorded_ts=now_s + 3605,
    )
    mock_reader.bills_to_return = [
        VenueFundingBill("HL", "SOL", "SOL-USD-PERP.HYPERLIQUID", "hl-b1", now_s + 3602, D("-0.2500")),
        VenueFundingBill("OKX", "SOL", "SOL-USDT-SWAP.OKX", "okx-b1", now_s + 3600, D("0.2050")),
    ]
    res_rec = live_strat.poll_accounting_once(now_s=now_s + 3620)
    assert mock_reader.bill_calls == 1
    assert res_rec["funding_reconciled"] == 2
    assert res_rec["funding_deviations"] == 1
    statuses = {
        str(r["venue"]): (str(r["reconcile_status"]), str(r["actual_funding_usd"]))
        for r in live_led.conn.execute("SELECT venue, reconcile_status, actual_funding_usd FROM funding_settlements").fetchall()
    }
    assert statuses["HL"] == ("DEVIATION", "-0.2500")
    assert statuses["OKX"] == ("MATCHED", "0.2050")
    assert live_led.conn.execute("SELECT COUNT(*) FROM events WHERE kind='funding_reconcile_deviation'").fetchone()[0] == 1
    live_led.close()


def test_review_open_mtm_close_bbo_fallback_and_attribution_tables(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    rec_dir = tmp_path / "tape"
    rec = CarryRecorder(rec_dir)
    t0 = 1_800_000_000
    # Record older slow_snapshot, superseded by fresher fast_bbo L1 bid/ask quotes
    rec.record_slow_snapshot(
        ts_s=t0 + 100,
        snapshot={
            "SOL": {
                "HL": _make_leg("HL", "SOL", bid=100.0, ask=101.0),
                "OKX": _make_leg("OKX", "SOL", bid=101.0, ask=102.0),
            }
        },
        candidates=[],
        active_count=1,
        subscribed_count=2,
    )
    # Long closes at bid=105.0 (NOT mid 106.0), Short closes at ask=100.0 (NOT mid 99.0)
    rec.record_bbo(instrument_id="SOL-USD-PERP.HYPERLIQUID", bid=105.0, ask=107.0, mid=106.0, now_s=float(t0 + 200))
    rec.record_bbo(instrument_id="SOL-USDT-SWAP.OKX", bid=98.0, ask=100.0, mid=99.0, now_s=float(t0 + 200))
    rec.close()

    db_path = tmp_path / "review_mtm.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")

    # 1. OPEN SOL HL->OKX (opening VWAPs 100.0 long, 102.0 short -> MTM = (105 - 100) + (102 - 100) = +7.0000)
    led.create_position(
        position_id="SOL-OPEN-1", symbol="SOL", long_venue="HL", short_venue="OKX",
        iid_long="SOL-USD-PERP.HYPERLIQUID", iid_short="SOL-USDT-SWAP.OKX",
        opened_ts=t0, entry_l=100.0, entry_s=102.0, entry_basis_bps=198.0, target_base_qty=D("1.0"),
    )
    led.update_position_status("SOL-OPEN-1", status="OPEN", ts_s=t0 + 5, long_base_qty=D("1.0"), short_base_qty=D("1.0"))
    led.record_funding_settlement(
        position_id="SOL-OPEN-1", symbol="SOL", venue="OKX", side="SHORT", settle_ts=t0 + 150,
        rate_bps=10.0, base_qty=D("1.0"), mark_price=100.0, source="okx_public_history", recorded_ts=t0 + 155,
    )

    # 2. CLOSED positions across routes & close_reasons + 1 zero-fill abort (excluded from attribution)
    led.create_position(
        position_id="ETH-CL-1", symbol="ETH", long_venue="HL", short_venue="BITGET",
        iid_long="ETH-USD-PERP.HYPERLIQUID", iid_short="ETHUSDT-PERP.BITGET",
        opened_ts=t0 - 14400, entry_l=2000.0, entry_s=2004.0, entry_basis_bps=20.0, target_base_qty=D("0.5"),
    )
    led.update_position_status(
        "ETH-CL-1", status="CLOSED", ts_s=t0 - 7200,
        price_pnl_usd=D("1.0000"), funding_pnl_usd=D("0.5000"), fee_usd=D("0.3000"), realized_pnl_usd=D("1.2000"),
        close_reason="carry_decay",
    )
    led.create_position(
        position_id="BTC-CL-2", symbol="BTC", long_venue="LIGHTER", short_venue="OKX",
        iid_long="BTC-PERP.LIGHTER", iid_short="BTC-USDT-SWAP.OKX",
        opened_ts=t0 - 20000, entry_l=50000.0, entry_s=50100.0, entry_basis_bps=20.0, target_base_qty=D("0.01"),
    )
    led.update_position_status(
        "BTC-CL-2", status="CLOSED", ts_s=t0 - 16400,
        price_pnl_usd=D("-0.8000"), funding_pnl_usd=D("0.2000"), fee_usd=D("0.1000"), realized_pnl_usd=D("-0.7000"),
        close_reason="basis_stop_30m",
    )
    led.create_position(
        position_id="XRP-ABORT", symbol="XRP", long_venue="HL", short_venue="BITGET",
        iid_long="XRP-USD-PERP.HYPERLIQUID", iid_short="XRPUSDT-PERP.BITGET",
        opened_ts=t0 - 3000, entry_l=1.0, entry_s=1.002, entry_basis_bps=20.0, target_base_qty=D("100"),
    )
    led.update_position_status("XRP-ABORT", status="CLOSED", ts_s=t0 - 2950, close_reason="entry_maker_timeout")

    led.record_equity_snapshot(
        ts_s=t0 + 200, venue="HL", wallet_balance_usd=D("500.00"), equity_usd=D("505.00"), available_margin_usd=D("400.00"), margin_ratio=0.2079
    )

    rep = load_review_report(db_path, record_dir=rec_dir, now_s=t0 + 250)
    open_row = next(p for p in rep["positions"] if p["position_id"] == "SOL-OPEN-1")
    assert open_row["price_pnl_usd"] == "0.0000"  # backward compatible!
    assert open_row["mtm_price_pnl_usd"] == "7.0000"
    assert open_row["mtm_long_bid"] == 105.0
    assert open_row["mtm_short_ask"] == 100.0
    assert open_row["mtm_net_pnl_usd"] == "7.1000"  # 7.0000 + 0.1000 funding - 0 fee
    assert rep["summary"]["open_mtm_quoted_count"] == 1
    assert rep["summary"]["total_mtm_price_pnl_usd"] == "7.0000"
    assert rep["summary"]["total_floating_net_pnl_usd"] == "7.6000"  # 0.6000 tot_net + 7.0000 mtm_price
    assert rep["summary"]["latest_total_equity_usd"] == "505.0000"

    routes = {r["route"]: r for r in rep["by_route"]}
    assert set(routes.keys()) == {"HL->BITGET", "LIGHTER->OKX"}  # XRP-ABORT excluded
    assert routes["HL->BITGET"]["trade_count"] == 1
    assert routes["HL->BITGET"]["win_rate_pct"] == 100.0
    assert routes["HL->BITGET"]["avg_hold_hours"] == 2.0
    assert routes["HL->BITGET"]["net_expectancy_usd"] == "1.2000"
    assert routes["LIGHTER->OKX"]["win_rate_pct"] == 0.0
    assert routes["LIGHTER->OKX"]["net_expectancy_usd"] == "-0.7000"

    reasons = {r["close_reason"]: r for r in rep["by_close_reason"]}
    assert set(reasons.keys()) == {"basis_stop_30m", "carry_decay"}
    assert reasons["carry_decay"]["total_net_pnl_usd"] == "1.2000"
    assert reasons["basis_stop_30m"]["total_net_pnl_usd"] == "-0.7000"

    text = format_review_text(rep)
    assert "Attribution by Route Pair:" in text
    assert "Attribution by Close Reason:" in text
    assert "HL->BITGET" in text
    assert "LIGHTER->OKX" in text
    assert "basis_stop_30m" in text
    assert "7.0000" in text

    # Missing quote fallback degrades gracefully without error
    rep_no_q = load_review_report(db_path, now_s=t0 + 250)
    open_no_q = next(p for p in rep_no_q["positions"] if p["position_id"] == "SOL-OPEN-1")
    assert open_no_q["mtm_price_pnl_usd"] is None
    assert open_no_q["mtm_net_pnl_usd"] is None
    assert rep_no_q["summary"]["open_mtm_quoted_count"] == 0

    assert review_main(["--state", str(db_path), "--record-dir", str(rec_dir), "--json"]) == 0
    cli_json = json.loads(capsys.readouterr().out)
    assert cli_json["summary"]["total_mtm_price_pnl_usd"] == "7.0000"
    led.close()


def test_notifier_equity_delta_margin_imbalance_and_funding_deviation_alerts(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    db_path = tmp_path / "notif_acct.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="live")

    t_day0 = int(datetime(2026, 11, 29, 0, 5, 0, tzinfo=timezone.utc).timestamp())
    t_day1 = int(datetime(2026, 11, 30, 0, 5, 0, tzinfo=timezone.utc).timestamp())

    # 1. Empty equity_snapshots: no margin alerts and safe daily report rendering
    cfg = load_email_config(_enabled_env(CARRY_DAILY_REPORT_HOUR_UTC="00:05", CARRY_EMAIL_ALERT_COOLDOWN_SECS="1800"))
    sender = RecordingSender(cfg)
    notifier = CarryNotifier(state_path=db_path, config=cfg, plan=plan, sender=sender, skip_existing_on_first_run=True)
    res_empty = notifier.poll_once(now_s=t_day0)
    assert res_empty.error is None
    assert res_empty.daily_report_sent is True
    assert "no equity snapshots recorded yet" in sender.sent[0][1]

    # 2. Seed day0 and day1 equity snapshots: HL healthy (idle), OKX tight (imbalance!)
    led.record_equity_snapshot(
        ts_s=t_day0, venue="HL", wallet_balance_usd=D("500.00"), equity_usd=D("500.00"), available_margin_usd=D("450.00"), margin_ratio=0.10
    )
    led.record_equity_snapshot(
        ts_s=t_day0, venue="OKX", wallet_balance_usd=D("500.00"), equity_usd=D("500.00"), available_margin_usd=D("450.00"), margin_ratio=0.10
    )
    led.record_equity_snapshot(
        ts_s=t_day1 - 60, venue="HL", wallet_balance_usd=D("515.00"), equity_usd=D("520.00"), available_margin_usd=D("430.00"), margin_ratio=0.17
    )
    led.record_equity_snapshot(
        ts_s=t_day1 - 60, venue="OKX", wallet_balance_usd=D("490.00"), equity_usd=D("500.00"), available_margin_usd=D("70.00"), margin_ratio=0.86
    )

    # Emit funding deviation event
    led.create_position(
        position_id="SOL-DEV-1", symbol="SOL", long_venue="HL", short_venue="OKX",
        iid_long="SOL-USD-PERP.HYPERLIQUID", iid_short="SOL-USDT-SWAP.OKX",
        opened_ts=t_day1 - 7200, entry_l=100.0, entry_s=100.2, entry_basis_bps=20.0, target_base_qty=D("1.0"),
    )
    led.record_funding_settlement(
        position_id="SOL-DEV-1", symbol="SOL", venue="OKX", side="SHORT", settle_ts=t_day1 - 3600,
        rate_bps=10.0, base_qty=D("1.0"), mark_price=100.0, source="okx_public_history", recorded_ts=t_day1 - 3590,
    )
    led.reconcile_funding_settlement(
        position_id="SOL-DEV-1", venue="OKX", settle_ts=t_day1 - 3600,
        actual_funding_usd=D("0.3500"), bill_id="okx-bill-77", reconciled_ts=t_day1 - 3500,
    )

    rep_data = build_daily_report_data(db_path, plan=plan, now_s=t_day1)
    assert rep_data["equity_summary"]["total_equity_usd"] == "1020.0000"
    assert rep_data["equity_summary"]["equity_delta_usd"] == "20.0000"
    assert rep_data["equity_summary"]["delta_kind"] == "prev_day"
    assert rep_data["equity_summary"]["equity_delta_pct"] == pytest.approx(2.0)

    # Also verify short-window (< 24h) falls back to "baseline" delta
    rep_baseline = build_daily_report_data(db_path, plan=plan, now_s=t_day0 + 3600)
    assert rep_baseline["equity_summary"]["delta_kind"] == "baseline"
    assert rep_baseline["equity_summary"]["equity_delta_usd"] == "20.0000"

    subj_daily, body_daily = render_daily_report_email(rep_data)
    assert "Daily Report 2026-11-29" in subj_daily
    assert "Total Equity: $1020.00" in body_daily
    assert "delta vs prev_day=+20.0000 USD (+2.00%)" in body_daily
    assert "Rebalance hint: OKX tight" in body_daily

    # Poll on day1 -> sends funding deviation alert, margin imbalance alert, and day1 daily report
    res_day1 = notifier.poll_once(now_s=t_day1)
    assert res_day1.error is None
    assert res_day1.daily_report_sent is True
    subjects = "\n".join(s for s, _ in sender.sent)
    assert "Funding Bill Deviation (OKX SOL | SOL-DEV-1)" in subjects
    assert "Cross-Venue Margin Imbalance (OKX tight vs HL idle)" in subjects
    assert "Daily Report 2026-11-29" in subjects

    # Re-poll within cooldown -> 0 new alerts
    res_cooldown = notifier.poll_once(now_s=t_day1 + 60)
    assert res_cooldown.emails_sent == 0
    assert res_cooldown.throttled >= 1

    # Single-venue tight margin (no idle counterpart) triggers Low Available Margin watermark alert
    db_single = tmp_path / "notif_single.sqlite3"
    led_single = CarryLedger(db_single, plan.fingerprint(), ledger_domain="live")
    led_single.record_equity_snapshot(
        ts_s=t_day1 - 30, venue="BYBIT", wallet_balance_usd=D("500.00"), equity_usd=D("500.00"), available_margin_usd=D("40.00"), margin_ratio=0.92
    )
    sender_single = RecordingSender(cfg)
    notifier_single = CarryNotifier(state_path=db_single, config=cfg, plan=plan, sender=sender_single, skip_existing_on_first_run=True)
    res_single = notifier_single.poll_once(now_s=t_day1)
    assert res_single.error is None
    assert any("BYBIT Low Available Margin" in s for s, _ in sender_single.sent)
    led_single.close()
    led.close()
