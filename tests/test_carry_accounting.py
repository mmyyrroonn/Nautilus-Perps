"""Unit tests for Issue #182: equity/margin snapshots, open MTM, attribution & funding bill reconcile."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import time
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
        "BINANCE_API_KEY": "placeholder-binance-key-1",
        "BINANCE_API_SECRET": "placeholder-binance-sec-1",
        "GATE_API_KEY": "placeholder-gate-key-1",
        "GATE_API_SECRET": "placeholder-gate-sec-1",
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

    # Ensure zero I/O or credential checks on instantiation; missing creds fail closed without network I/O
    reader_no_env = CarryStartupAccountReader(
        environment="mainnet",
        environ={},
        http_request=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected network call")),
    )
    with pytest.raises(StartupSnapshotError, match="GATE_API_KEY"):
        reader_no_env.fetch_venue_equity("GATE", now_s=now_s)
    with pytest.raises(StartupSnapshotError, match="BINANCE_API_KEY"):
        reader_no_env.fetch_venue_equity("BINANCE", now_s=now_s)
    eq_errs_missing: dict[str, str] = {}
    assert reader_no_env.fetch_equity_snapshots(("GATE", "BINANCE"), now_s=now_s, errors_out=eq_errs_missing) == []
    assert set(eq_errs_missing.keys()) == {"GATE", "BINANCE"}

    def ok_http(method: str, url: str, *, headers=None, body=None, timeout=10.0) -> Any:
        if "hyperliquid.xyz" in url:
            assert body["type"] == "clearinghouseState"
            if body.get("dex") == "xyz":
                return {
                    "marginSummary": {"accountValue": "0", "totalMarginUsed": "0", "totalRawUsd": "0"},
                    "withdrawable": "0",
                    "assetPositions": [],
                }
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
        if "fapi.binance.com/fapi/v2/account" in url:
            return {
                "totalWalletBalance": "400.00",
                "totalUnrealizedProfit": "25.00",
                "totalMarginBalance": "425.00",
                "totalInitialMargin": "85.00",
                "availableBalance": "340.00",
            }
        if "api.gateio.ws/api/v4/futures/usdt/accounts" in url:
            return {
                "currency": "USDT",
                "total": "300.00",
                "unrealised_pnl": "10.00",
                "available": "248.00",
                "position_margin": "50.00",
                "order_margin": "12.00",
                "in_dual_mode": False,
            }
        raise AssertionError(f"unexpected {method} {url}")

    reader = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=ok_http)
    snaps = reader.fetch_equity_snapshots(
        ("HL", "LIGHTER", "OKX", "BYBIT", "BITGET", "GATE", "BINANCE", "HL"),
        now_s=now_s,
    )
    by_v = {s.venue: s for s in snaps}
    assert list(by_v.keys()) == ["HL", "LIGHTER", "OKX", "BYBIT", "BITGET", "GATE", "BINANCE"]
    assert by_v["HL"] == VenueEquitySnapshot("HL", D("500.00"), D("512.50"), D("410.00"), D("0.200000"), now_s)
    assert by_v["LIGHTER"] == VenueEquitySnapshot("LIGHTER", D("500.00"), D("508.00"), D("406.40"), D("0.200000"), now_s)
    assert by_v["OKX"] == VenueEquitySnapshot("OKX", D("595.00"), D("600.00"), D("450.00"), D("0.250000"), now_s)
    assert by_v["BYBIT"] == VenueEquitySnapshot("BYBIT", D("490.00"), D("500.00"), D("375.00"), D("0.250000"), now_s)
    assert by_v["BITGET"] == VenueEquitySnapshot("BITGET", D("500.00"), D("520.00"), D("416.00"), D("0.200000"), now_s)
    assert by_v["GATE"] == VenueEquitySnapshot("GATE", D("300.00"), D("310.00"), D("248.00"), D("0.200000"), now_s)
    assert by_v["BINANCE"] == VenueEquitySnapshot("BINANCE", D("400.00"), D("425.00"), D("340.00"), D("0.200000"), now_s)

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
    assert errors_out["BYBIT"] == "startup account read failed: transport error"
    assert "placeholder-bybit-key-1" not in errors_out["BYBIT"]
    assert "placeholder-bybit-sec-1" not in errors_out["BYBIT"]
    assert "private.example.invalid" not in errors_out["BYBIT"]
    assert "placeholder-bearer-99" not in errors_out["BYBIT"]
    assert "UTA" in errors_out["BITGET"]
    direct_sanitized = err_reader._sanitize_error_message(
        f"fail https://private.example.invalid/x key={env['BYBIT_API_SECRET']} Bearer placeholder-bearer-99"
    )
    assert "[redacted]" in direct_sanitized
    assert "[redacted-url]" in direct_sanitized
    assert "placeholder-bearer-99" not in direct_sanitized

    # Without errors_out, sanitized error propagates
    with pytest.raises(StartupSnapshotError) as exc_info:
        err_reader.fetch_equity_snapshots(("BYBIT",), now_s=now_s)
    assert str(exc_info.value) == "startup account read failed: transport error"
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
        if "fapi.binance.com/fapi/v1/income" in url:
            return [
                {
                    "symbol": "SOLUSDT",
                    "incomeType": "FUNDING_FEE",
                    "income": "0.2200",
                    "asset": "USDT",
                    "time": (t0 + 3600) * 1000,
                    "tranId": 99001,
                }
            ]
        if "api.gateio.ws/api/v4/futures/usdt/account_book" in url:
            return [
                {
                    "id": "gt-1",
                    "time": t0 + 3600,
                    "change": "-0.1400",
                    "type": "fund",
                    "text": "SOL_USDT:8821",
                }
            ]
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
        ("BINANCE", "SOL"),
        ("GATE", "SOL"),
    }
    assert by_key[("HL", "NVDA")].instrument_id == "xyz:NVDA-USD-PERP.HYPERLIQUID"
    assert by_key[("HL", "NVDA")].funding_usd == D("-0.1200")
    assert by_key[("LIGHTER", "SOL")].funding_usd == D("0.2500")
    assert by_key[("OKX", "SOL")].funding_usd == D("0.1800")
    assert by_key[("BYBIT", "SOL")].funding_usd == D("-0.0900")
    assert by_key[("BITGET", "NVDA")].funding_usd == D("0.3100")
    assert by_key[("BINANCE", "SOL")].funding_usd == D("0.2200")
    assert by_key[("GATE", "SOL")].funding_usd == D("-0.1400")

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
    assert hist[0]["wallet_balance_usd"] is None
    assert hist[1]["wallet_balance_usd"] == "510.0000"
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
        "carry-paper-7v.toml": (
            "/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper-7v.sqlite3",
            "41d866090b3ed1aac7653e5280fc2557af1bdc6c39481812ea0b31b8a171f3bf",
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
    plan_7v = load_carry_plan(REPO_ROOT / "config" / "carry-paper-7v.toml")
    canon_7v = replace(plan_7v, state_path=Path("/Volumes/Expansion/perpsarb/Nautilus-Perps/reports/carry/paper-7v.sqlite3"))
    assert canon_7v.legacy_fingerprint() == "09e1bcbf2f1fc88a1d05e5f3b59831fc42dd16dc1156afb8bbaa6a0919884ca9"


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
    t0 = int(time.time()) - 250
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
    assert "暂无权益快照记录" in sender.sent[0][1]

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
    assert "每日播报 2026-11-29" in subj_daily
    assert "总权益：$1020.00" in body_daily
    assert "较前日变动=+20.0000 USD (+2.00%)" in body_daily
    assert "调仓建议：OKX 保证金偏紧" in body_daily

    # Poll on day1 -> sends funding deviation alert, margin imbalance alert, and day1 daily report
    res_day1 = notifier.poll_once(now_s=t_day1)
    assert res_day1.error is None
    assert res_day1.daily_report_sent is True
    subjects = "\n".join(s for s, _ in sender.sent)
    assert "实盘资费对账偏差 (OKX SOL | SOL-DEV-1)" in subjects
    assert "跨所保证金失衡（OKX 偏紧 vs HL 闲置）" in subjects
    assert "每日播报 2026-11-29" in subjects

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
    assert any("BYBIT 可用保证金偏低" in s for s, _ in sender_single.sent)
    led_single.close()
    led.close()



def test_r2_f1_hl_multi_dex_and_unified_account_equity() -> None:
    env = _placeholder_env() | {"HYPERLIQUID_TESTNET_ACCOUNT_ADDRESS": "0x" + "22" * 20}
    now_s = 1_800_000_500

    # 1. Mainnet standard / dexAbstraction aggregates main dex + xyz without double-counting
    def dex_abs_http(_m: str, url: str, *, body=None, **_kw):
        assert "hyperliquid.xyz" in url
        if body.get("type") == "userAbstraction":
            return "dexAbstraction"
        if body.get("type") == "clearinghouseState":
            if body.get("dex") == "xyz":
                return {
                    "marginSummary": {"accountValue": "200.00", "totalMarginUsed": "40.00"},
                    "withdrawable": "160.00",
                    "assetPositions": [{"position": {"coin": "xyz:NVDA", "szi": "2.0", "unrealizedPnl": "5.00"}}],
                }
            return {
                "marginSummary": {"accountValue": "300.00", "totalMarginUsed": "60.00"},
                "withdrawable": "240.00",
                "assetPositions": [{"position": {"coin": "SOL", "szi": "1.0", "unrealizedPnl": "10.00"}}],
            }
        raise AssertionError(body)

    snap_dex = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=dex_abs_http).fetch_venue_equity(
        "HL", now_s=now_s
    )
    assert snap_dex == VenueEquitySnapshot("HL", D("485.00"), D("500.00"), D("400.00"), D("0.200000"), now_s)

    # 2. Mainnet unifiedAccount uses spot USDC collateral + perp unrealized PnL without double-counting dexes
    def unified_http(mode_payload: Any):
        def _http(_m: str, _u: str, *, body=None, **_kw):
            rtype = body.get("type")
            if rtype == "userAbstraction":
                return mode_payload
            if rtype == "clearinghouseState":
                if body.get("dex") == "xyz":
                    return {
                        "marginSummary": {"accountValue": "615.00", "totalMarginUsed": "40.00"},
                        "withdrawable": "515.00",
                        "assetPositions": [{"position": {"coin": "xyz:NVDA", "szi": "2.0", "unrealizedPnl": "5.00"}}],
                    }
                return {
                    "marginSummary": {"accountValue": "615.00", "totalMarginUsed": "60.00"},
                    "withdrawable": "515.00",
                    "assetPositions": [{"position": {"coin": "SOL", "szi": "1.0", "unrealizedPnl": "10.00"}}],
                }
            if rtype == "spotClearinghouseState":
                return {
                    "balances": [
                        {"coin": "USDC", "total": "615.00", "hold": "20.00"},
                        {"coin": "PURR", "total": "500.00", "hold": "0.00"},
                    ]
                }
            raise AssertionError(body)

        return _http

    snap_uni = CarryStartupAccountReader(
        environment="mainnet", environ=env, http_request=unified_http("unifiedAccount")
    ).fetch_venue_equity("HL", now_s=now_s)
    assert snap_uni == VenueEquitySnapshot("HL", D("600.00"), D("615.00"), D("515.00"), D("0.162602"), now_s)

    # 3. Mainnet portfolioMargin with higher spot hold uses max(perp_margin, spot_hold)
    def pm_http(_m: str, _u: str, *, body=None, **_kw):
        rtype = body.get("type")
        if rtype == "spotClearinghouseState":
            return {"balances": [{"coin": "USDC", "total": "615.00", "hold": "150.00"}]}
        return unified_http({"userAbstraction": "portfolioMargin"})(_m, _u, body=body)

    snap_pm = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=pm_http).fetch_venue_equity(
        "HL", now_s=now_s
    )
    assert snap_pm == VenueEquitySnapshot("HL", D("600.00"), D("615.00"), D("465.00"), D("0.243902"), now_s)

    # 4. Testnet only queries primary dex (no dex="xyz")
    seen_bodies: list[dict[str, Any]] = []

    def testnet_http(_m: str, url: str, *, body=None, **_kw):
        assert "hyperliquid-testnet.xyz" in url
        seen_bodies.append(dict(body or {}))
        if body.get("type") == "clearinghouseState":
            assert "dex" not in body
            return {
                "marginSummary": {"accountValue": "100.00", "totalMarginUsed": "10.00"},
                "withdrawable": "90.00",
                "assetPositions": [],
            }
        raise StartupSnapshotError("HTTP 404 during startup account read")

    snap_tn = CarryStartupAccountReader(environment="testnet", environ=env, http_request=testnet_http).fetch_venue_equity(
        "HL", now_s=now_s
    )
    assert snap_tn == VenueEquitySnapshot("HL", D("100.00"), D("100.00"), D("90.00"), D("0.100000"), now_s)
    assert [b["type"] for b in seen_bodies] == ["userAbstraction", "clearinghouseState"]


def test_r2_f2_review_genuine_fresh_bbo_requirement(tmp_path: Path) -> None:
    from src.carry.review import load_latest_recorded_quotes

    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    db_path = tmp_path / "f2_mtm.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    t0 = 1_800_000_000
    led.create_position(
        position_id="SOL-F2", symbol="SOL", long_venue="HL", short_venue="OKX",
        iid_long="SOL-USD-PERP.HYPERLIQUID", iid_short="SOL-USDT-SWAP.OKX",
        opened_ts=t0, entry_l=100.0, entry_s=102.0, entry_basis_bps=198.0, target_base_qty=D("1.0"),
    )
    led.update_position_status("SOL-F2", status="OPEN", ts_s=t0 + 5, long_base_qty=D("1.0"), short_base_qty=D("1.0"))

    # 1. Synthetic slow_snapshot / latest_slow_snapshot rows (b == a) must NOT satisfy executable BBO
    rec_syn = tmp_path / "tape_syn"
    rec = CarryRecorder(rec_syn)
    rec.record_slow_snapshot(
        ts_s=t0 + 50,
        snapshot={
            "SOL": {
                "HL": _make_leg("HL", "SOL", bid=105.0, ask=105.0),
                "OKX": _make_leg("OKX", "SOL", bid=100.0, ask=100.0),
            }
        },
        candidates=[],
        active_count=1,
        subscribed_count=2,
    )
    rec.close()
    assert load_latest_recorded_quotes(rec_syn, now_s=t0 + 60, max_age_secs=300) == {}
    rep_syn = load_review_report(db_path, record_dir=rec_syn, now_s=t0 + 60)
    assert rep_syn["positions"][0]["mtm_price_pnl_usd"] is None

    # 2. Newer synthetic slow_snapshot (or even genuine slow_snapshot) must NOT overwrite existing fast_bbo
    rec_mix = tmp_path / "tape_mix"
    rec2 = CarryRecorder(rec_mix)
    rec2.record_bbo(instrument_id="SOL-USD-PERP.HYPERLIQUID", bid=104.0, ask=106.0, mid=105.0, now_s=float(t0 + 100))
    rec2.record_bbo(instrument_id="SOL-USDT-SWAP.OKX", bid=99.0, ask=100.0, mid=99.5, now_s=float(t0 + 100))
    rec2.record_slow_snapshot(
        ts_s=t0 + 200,
        snapshot={
            "SOL": {
                "HL": _make_leg("HL", "SOL", bid=120.0, ask=120.0),
                "OKX": _make_leg("OKX", "SOL", bid=90.0, ask=91.0),
            }
        },
        candidates=[],
        active_count=1,
        subscribed_count=2,
    )
    rec2.close()
    rep_mix = load_review_report(db_path, record_dir=rec_mix, now_s=t0 + 220)
    assert rep_mix["positions"][0]["mtm_long_bid"] == 104.0
    assert rep_mix["positions"][0]["mtm_short_ask"] == 100.0
    assert rep_mix["positions"][0]["mtm_price_pnl_usd"] == "6.0000"

    # 3. Default max_quote_age_secs (300s) rejects stale quotes; explicit override & market_quotes work
    rep_stale = load_review_report(db_path, record_dir=rec_mix, now_s=t0 + 500)
    assert rep_stale["positions"][0]["mtm_price_pnl_usd"] is None
    rep_override = load_review_report(db_path, record_dir=rec_mix, now_s=t0 + 500, max_quote_age_secs=600)
    assert rep_override["positions"][0]["mtm_price_pnl_usd"] == "6.0000"
    rep_explicit = load_review_report(
        db_path,
        now_s=t0 + 99999,
        market_quotes={
            "SOL-USD-PERP.HYPERLIQUID": (103.0, 105.0),
            "SOL-USDT-SWAP.OKX": (99.0, 101.0),
        },
    )
    assert rep_explicit["positions"][0]["mtm_price_pnl_usd"] == "4.0000"
    led.close()


def test_r2_f3_lighter_position_funding_window_and_newest_first_stop() -> None:
    env = _placeholder_env()
    t0 = 1_800_000_000
    seen_urls: list[str] = []

    def lighter_http(_m: str, url: str, **_kw):
        seen_urls.append(url)
        assert f"start_timestamp={t0}" in url
        assert f"end_timestamp={t0 + 3600}" in url
        if "cursor=" not in url:
            return {
                "code": 200,
                "position_fundings": [
                    {"symbol": "SOL", "timestamp": t0 + 3600, "change": "0.25", "funding_id": "lf-1"},
                    {"symbol": "SOL", "timestamp": t0 + 1800, "change": "0.15", "funding_id": "lf-2"},
                ],
                "next_cursor": "p2",
            }
        if "cursor=p2" in url:
            return {
                "code": 200,
                "position_fundings": [
                    {"symbol": "SOL", "timestamp": t0 - 60, "change": "0.10", "funding_id": "lf-old-1"},
                    {"symbol": "SOL", "timestamp": t0 - 3600, "change": "0.10", "funding_id": "lf-old-2"},
                ],
                "next_cursor": "p3",
            }
        raise AssertionError("newest-first termination should prevent fetching page 3+")

    bills = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=lighter_http).fetch_venue_funding_bills(
        "LIGHTER", start_ts=t0, end_ts=t0 + 3600
    )
    assert len(seen_urls) == 2
    assert [b.bill_id for b in bills] == ["lf-2", "lf-1"]


def test_r2_f4_transport_and_provider_error_sanitization() -> None:
    env = _placeholder_env()
    t0 = 1_800_000_000

    # 1. Free-form transport StartupSnapshotError cannot smuggle headers/tokens/URLs/payloads
    def leaky_transport(_m: str, _u: str, **_kw):
        raise StartupSnapshotError(
            "secret leak https://internal.example.invalid/x?sig=abc Bearer placeholder-bearer-tok {\"k\":\"v\"}"
        )

    r_leaky = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=leaky_transport)
    with pytest.raises(StartupSnapshotError) as exc1:
        r_leaky.fetch_venue_equity("OKX", now_s=t0)
    assert str(exc1.value) == "startup account read failed: transport error"

    # 2. Safe transport messages (HTTP NNN, Bitget UTA) and internal validation messages still pass through
    r_http = CarryStartupAccountReader(
        environment="mainnet",
        environ=env,
        http_request=lambda *_a, **_kw: (_ for _ in ()).throw(StartupSnapshotError("HTTP 503 during startup account read")),
    )
    with pytest.raises(StartupSnapshotError, match="^HTTP 503 during startup account read$"):
        r_http.fetch_venue_equity("BYBIT", now_s=t0)

    r_no_env = CarryStartupAccountReader(environment="mainnet", environ={}, http_request=leaky_transport)
    with pytest.raises(StartupSnapshotError, match="OKX credentials missing from environment"):
        r_no_env.fetch_venue_equity("OKX", now_s=t0)

    # 3. Malformed provider error codes are normalized to "unknown"
    def bad_code_http(_m: str, url: str, **_kw):
        if "okx.com" in url:
            return {"code": "500 https://evil.invalid/leak", "data": []}
        if "bybit.com" in url:
            return {"retCode": {"nested": "bad-payload"}, "result": {"list": []}}
        if "api.bitget.com" in url:
            return {"code": "40085 secret/payload", "msg": "Unified account is not supported"}
        raise AssertionError(url)

    r_codes = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=bad_code_http)
    errs: dict[str, str] = {}
    assert r_codes.fetch_equity_snapshots(("OKX", "BYBIT", "BITGET"), now_s=t0, errors_out=errs) == []
    assert errs["OKX"] == "OKX API error code=unknown"
    assert errs["BYBIT"] == "BYBIT API error retCode=unknown"
    assert errs["BITGET"] == "BITGET UTA account not supported (code=unknown); Classic v2 account required"


def test_r2_f5_review_closing_partial_realized_mtm(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    db_path = tmp_path / "f5_closing.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="paper")
    t0 = 1_800_000_000
    led.create_position(
        position_id="SOL-CLOSING", symbol="SOL", long_venue="HL", short_venue="OKX",
        iid_long="SOL-USD-PERP.HYPERLIQUID", iid_short="SOL-USDT-SWAP.OKX",
        opened_ts=t0, entry_l=100.0, entry_s=102.0, entry_basis_bps=198.0, target_base_qty=D("2.0"),
    )
    for cid, iid, side, role, px, qty, ts_o in (
        ("o-l", "SOL-USD-PERP.HYPERLIQUID", "BUY", "MAKER_OPEN", D("100.0"), D("2.0"), t0 + 1),
        ("o-s", "SOL-USDT-SWAP.OKX", "SELL", "HEDGE_OPEN", D("102.0"), D("2.0"), t0 + 2),
        ("c-l", "SOL-USD-PERP.HYPERLIQUID", "SELL", "MAKER_CLOSE", D("103.0"), D("1.0"), t0 + 100),
        ("c-s", "SOL-USDT-SWAP.OKX", "BUY", "HEDGE_CLOSE", D("101.0"), D("1.0"), t0 + 101),
    ):
        led.register_order_intent(
            client_order_id=cid, position_id="SOL-CLOSING", venue=("HL" if "HYPERLIQUID" in iid else "OKX"),
            instrument_id=iid, side=side, role=role, order_type="MARKET",
            qty_contracts=qty, base_qty=qty, price=px, ts_s=ts_o,
        )
        led.update_order_state(
            cid, status="FILLED", filled_base_qty=qty, fill_price=px, venue_order_id=f"v-{cid}",
            fee_usd=D("0.0500"), ts_s=ts_o + 1,
        )
    led.update_position_status(
        "SOL-CLOSING", status="CLOSING", ts_s=t0 + 105, long_base_qty=D("1.0"), short_base_qty=D("1.0"),
        close_reason="carry_decay",
    )
    led.record_funding_settlement(
        position_id="SOL-CLOSING", symbol="SOL", venue="OKX", side="SHORT", settle_ts=t0 + 60,
        rate_bps=25.0, base_qty=D("2.0"), mark_price=100.0, source="okx_public_history", recorded_ts=t0 + 65,
    )  # +0.5000 USD

    # With executable close BBO: realized=+4.0000, unrealized=(104-100)+(102-100)=+6.0000 -> mtm_price=10.0000, floating_net=10.3000 (no double count!)
    rep_q = load_review_report(
        db_path,
        now_s=t0 + 120,
        market_quotes={"SOL-USD-PERP.HYPERLIQUID": (104.0, 105.0), "SOL-USDT-SWAP.OKX": (99.0, 100.0)},
    )
    row_q = rep_q["positions"][0]
    assert row_q["price_pnl_usd"] == "4.0000"
    assert row_q["partial_realized_price_pnl_usd"] == "4.0000"
    assert row_q["mtm_price_pnl_usd"] == "10.0000"
    assert row_q["mtm_net_pnl_usd"] == "10.3000"
    assert rep_q["summary"]["total_floating_net_pnl_usd"] == "10.3000"

    # Without quotes: realized slice (+4.0000) still reflected without MTM double count
    rep_nq = load_review_report(db_path, now_s=t0 + 120)
    row_nq = rep_nq["positions"][0]
    assert row_nq["price_pnl_usd"] == "4.0000"
    assert row_nq["mtm_price_pnl_usd"] is None
    assert rep_nq["summary"]["total_floating_net_pnl_usd"] == "4.3000"

    # One remaining leg (short only) needs only short ask quote
    led.update_position_status("SOL-CLOSING", status="CLOSING", ts_s=t0 + 130, long_base_qty=D("0"), short_base_qty=D("1.0"))
    rep_one_leg = load_review_report(db_path, now_s=t0 + 140, market_quotes={"SOL-USDT-SWAP.OKX": (99.0, 100.0)})
    row_1l = rep_one_leg["positions"][0]
    assert row_1l["mtm_long_bid"] is None
    assert row_1l["mtm_short_ask"] == 100.0
    assert row_1l["mtm_price_pnl_usd"] == "6.0000"  # 4.0 realized + 2.0 unrealized short

    # Zero remaining qty on both legs before CLOSED status still reports partial realized MTM without quotes
    led.update_position_status("SOL-CLOSING", status="CLOSING", ts_s=t0 + 150, long_base_qty=D("0"), short_base_qty=D("0"))
    rep_zero = load_review_report(db_path, now_s=t0 + 160, market_quotes={})
    assert rep_zero["positions"][0]["mtm_price_pnl_usd"] == "4.0000"
    assert rep_zero["summary"]["total_floating_net_pnl_usd"] == "4.3000"
    led.close()


def test_r2_f6_per_venue_fair_paging_no_starvation(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    led = CarryLedger(tmp_path / "f6_fair.sqlite3", plan.fingerprint(), ledger_domain="live")
    now_s = 1_800_500_000
    led.create_position(
        position_id="POS-STARVE", symbol="SOL", long_venue="HL", short_venue="OKX",
        iid_long="SOL-USD-PERP.HYPERLIQUID", iid_short="SOL-USDT-SWAP.OKX",
        opened_ts=now_s - 6 * 86400, entry_l=100.0, entry_s=100.2, entry_basis_bps=20.0, target_base_qty=D("1.0"),
    )
    # Seed 250 old unmatchable settlements on OKX
    for i in range(250):
        led.record_funding_settlement(
            position_id="POS-STARVE", symbol="SOL", venue="OKX", side="SHORT",
            settle_ts=now_s - 5 * 86400 + i * 600, rate_bps=5.0, base_qty=D("1.0"),
            mark_price=100.0, source="okx_public_history", recorded_ts=now_s - 5 * 86400 + i * 600,
        )
    # Plus 2 fresh settlements on HL
    for ts_off in (-3600, -120):
        led.record_funding_settlement(
            position_id="POS-STARVE", symbol="SOL", venue="HL", side="LONG",
            settle_ts=now_s + ts_off, rate_bps=10.0, base_qty=D("1.0"),
            mark_price=100.0, source="hl_public_history", recorded_ts=now_s + ts_off,
        )

    fair = led.unreconciled_funding_settlements(since_ts=now_s - 7 * 86400, before_ts=now_s, per_venue_limit=50)
    hl_fair = [r for r in fair if r["venue"] == "HL"]
    okx_fair = [r for r in fair if r["venue"] == "OKX"]
    assert len(hl_fair) == 2
    assert len(okx_fair) == 50

    seen_calls: list[tuple[tuple[str, ...], int, int]] = []

    class _FairReader:
        def fetch_equity_snapshots(self, *_a, **_kw):
            return []

        def fetch_funding_bills(self, venues, *, start_ts, end_ts, symbols=None, market_id_to_symbol=None, errors_out=None):
            seen_calls.append((tuple(venues), start_ts, end_ts))
            if "HL" in venues:
                return [
                    VenueFundingBill("HL", "SOL", "SOL-USD-PERP.HYPERLIQUID", "hl-f1", now_s - 3600, D("-0.1000")),
                    VenueFundingBill("HL", "SOL", "SOL-USD-PERP.HYPERLIQUID", "hl-f2", now_s - 120, D("-0.1000")),
                ]
            return []

    strat = _create_carry_strategy(plan, led, mode="readonly", account_reader=_FairReader())  # type: ignore[arg-type]
    strat.reconciled = True
    res = strat.poll_accounting_once(now_s=now_s)
    assert res["funding_reconciled"] == 2
    assert any(v == ("HL",) and (e - s) <= 4200 for v, s, e in seen_calls)
    hl_status = led.conn.execute(
        "SELECT reconcile_status FROM funding_settlements WHERE venue='HL' ORDER BY settle_ts ASC"
    ).fetchall()
    assert [r["reconcile_status"] for r in hl_status] == ["MATCHED", "MATCHED"]
    led.close()


def test_r2_f7_hl_user_funding_pagination() -> None:
    env = _placeholder_env()
    t0 = 1_800_000_000
    seen_starts: list[int] = []

    def paged_hl_http(_m: str, _u: str, *, body=None, **_kw):
        assert body["type"] == "userFunding"
        st = int(body["startTime"])
        seen_starts.append(st)
        if len(seen_starts) == 1:
            return [
                {
                    "time": (t0 + i) * 1000,
                    "hash": f"0x{i:04x}",
                    "delta": {"type": "funding", "coin": "SOL", "usdc": "0.01"},
                }
                for i in range(500)
            ]
        assert st == (t0 + 499) * 1000
        return [
            # Overlap row (must deduplicate) + 2 new rows (< 500 -> terminate)
            {"time": (t0 + 499) * 1000, "hash": "0x01f3", "delta": {"type": "funding", "coin": "SOL", "usdc": "0.01"}},
            {"time": (t0 + 500) * 1000, "hash": "0x01f4", "delta": {"type": "funding", "coin": "SOL", "usdc": "0.02"}},
            {"time": (t0 + 501) * 1000, "hash": "0x01f5", "delta": {"type": "funding", "coin": "SOL", "usdc": "0.03"}},
        ]

    bills = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=paged_hl_http).fetch_venue_funding_bills(
        "HL", start_ts=t0, end_ts=t0 + 1000
    )
    assert len(seen_starts) == 2
    assert len(bills) == 502
    assert bills[-1].funding_usd == D("0.03")


def test_r2_f8_bitget_margin_ratio_utilization() -> None:
    env = _placeholder_env()

    def bitget_http(_m: str, _u: str, **_kw):
        return {
            "code": "00000",
            "data": [
                {
                    "marginCoin": "USDT",
                    "accountEquity": "500.00",
                    "unrealizedPL": "0.00",
                    "crossedMaxAvailable": "100.00",
                    "crossedRiskRate": "0.05",
                }
            ],
        }

    snap = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=bitget_http).fetch_venue_equity(
        "BITGET", now_s=1_800_000_000
    )
    assert snap is not None
    # Utilization = (500 - 100) / 500 = 0.800000 (ignores crossedRiskRate=0.05)
    assert snap.margin_ratio == D("0.800000")


def test_r2_f9_okx_multi_currency_wallet_balance() -> None:
    env = _placeholder_env()

    def okx_http(_m: str, _u: str, **_kw):
        return {
            "code": "0",
            "data": [
                {
                    "totalEq": "3205.00",
                    "availEq": "2500.00",
                    "imr": "705.00",
                    "details": [
                        {"ccy": "USDT", "cashBal": "200.00", "eq": "205.00", "eqUsd": "205.00"},
                        {"ccy": "BTC", "cashBal": "0.01", "eq": "0.01", "eqUsd": "900.00"},
                        {"ccy": "ETH", "cashBal": "0.50", "eq": "0.60", "eqUsd": "1800.00"},
                    ],
                }
            ],
        }

    snap = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=okx_http).fetch_venue_equity(
        "OKX", now_s=1_800_000_000
    )
    assert snap is not None
    # USDT=200 + BTC=900 + ETH=(0.50 * 3000 = 1500) -> 2600.00 USD
    assert snap.wallet_balance_usd == D("2600.00")
    assert snap.equity_usd == D("3205.00")


def test_r2_f10_legacy_equity_snapshots_null_wallet_balance_fallback(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    db_path = tmp_path / "f10_null_wb.sqlite3"
    t0 = 1_800_000_000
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
            CREATE TABLE equity_snapshots (
                ts INTEGER NOT NULL, venue TEXT NOT NULL, equity_usd TEXT NOT NULL, available_margin_usd TEXT NOT NULL, margin_ratio REAL
            );
            CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE TABLE daily_stats (utc_day TEXT PRIMARY KEY, realized_pnl_usd TEXT NOT NULL, consecutive_unhedged INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE runtime_flags (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO equity_snapshots VALUES (1800000000, 'HL', '500.00', '450.00', 0.10);
            """
        )
        conn.execute("INSERT INTO meta VALUES (1, ?, 1800000000, 'live')", (plan.fingerprint(),))

    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="live")
    raw_row = led.conn.execute("SELECT wallet_balance_usd FROM equity_snapshots WHERE venue='HL'").fetchone()
    assert raw_row["wallet_balance_usd"] is None
    led.close()

    rev = load_review_report(db_path, now_s=t0 + 60)
    assert rev["equity_summary"]["total_wallet_balance_usd"] == "500.0000"
    assert rev["equity_summary"]["latest_by_venue"][0]["wallet_balance_usd"] == "500.0000"

    daily = build_daily_report_data(db_path, plan=plan, now_s=t0 + 60)
    assert daily["equity_summary"]["total_wallet_balance_usd"] == "500.0000"
    _, daily_body = render_daily_report_email(daily)
    assert "钱包余额=$500.00" in daily_body
    assert "钱包=$500.00" in daily_body
    assert "钱包余额=$0.00" not in daily_body
    assert "钱包=$0.00" not in daily_body


def test_r2_f11_daily_report_equity_delta_coverage(tmp_path: Path) -> None:
    plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    db_path = tmp_path / "f11_cov.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="live")
    t_day0 = int(datetime(2026, 11, 29, 0, 5, 0, tzinfo=timezone.utc).timestamp())
    t_day1 = int(datetime(2026, 11, 30, 0, 5, 0, tzinfo=timezone.utc).timestamp())

    # Only HL has prev_day snapshot, while Day 1 has 5 venues
    led.record_equity_snapshot(
        ts_s=t_day0, venue="HL", wallet_balance_usd=D("500.00"), equity_usd=D("500.00"), available_margin_usd=D("450.00")
    )
    for venue, eq in (("HL", "505.00"), ("LIGHTER", "500.00"), ("OKX", "500.00"), ("BYBIT", "500.00"), ("BITGET", "500.00")):
        led.record_equity_snapshot(
            ts_s=t_day1 - 60, venue=venue, wallet_balance_usd=D(eq), equity_usd=D(eq), available_margin_usd=D("400.00")
        )

    rep_partial = build_daily_report_data(db_path, plan=plan, now_s=t_day1)
    es_p = rep_partial["equity_summary"]
    assert es_p["venue_count"] == 5
    assert es_p["delta_venue_count"] == 1
    assert es_p["delta_venues"] == ["HL"]
    assert es_p["delta_partial"] is True
    assert es_p["equity_delta_usd"] == "5.0000"
    _, body_partial = render_daily_report_email(rep_partial)
    assert "较前日变动=+5.0000 USD (+1.00%)（覆盖 1/5 家交易所）" in body_partial

    # Adding baseline history for remaining 4 venues switches delta to full 5/5 coverage baseline
    for venue in ("LIGHTER", "OKX", "BYBIT", "BITGET"):
        led.record_equity_snapshot(
            ts_s=t_day0 + 3600, venue=venue, wallet_balance_usd=D("490.00"), equity_usd=D("490.00"), available_margin_usd=D("400.00")
        )
    rep_full = build_daily_report_data(db_path, plan=plan, now_s=t_day1)
    es_f = rep_full["equity_summary"]
    assert es_f["delta_kind"] == "baseline"
    assert es_f["delta_venue_count"] == 5
    assert es_f["delta_partial"] is False
    assert es_f["equity_delta_usd"] == "45.0000"
    _, body_full = render_daily_report_email(rep_full)
    assert "5/5" not in body_full
    assert "较基线变动=+45.0000 USD" in body_full
    led.close()


def test_r2_f12_depleted_zero_negative_equity_alerts(tmp_path: Path) -> None:
    from src.carry.notifier import _compute_rebalance_hints

    # Single depleted venue produces CRITICAL hint without ZeroDivisionError
    hints_single = _compute_rebalance_hints(
        [{"venue": "HL", "equity_usd": "0", "available_margin_usd": "0", "margin_ratio": None}],
        leg_notional_usd=100.0,
    )
    assert len(hints_single) == 1
    assert hints_single[0].startswith("严重预警：HL 保证金已耗尽")

    # Negative equity + zero available + idle counterpart
    hints_multi = _compute_rebalance_hints(
        [
            {"venue": "OKX", "equity_usd": "-25.00", "available_margin_usd": "0.00", "margin_ratio": None},
            {"venue": "BYBIT", "equity_usd": "1000.00", "available_margin_usd": "800.00", "margin_ratio": 0.20},
        ],
        leg_notional_usd=100.0,
    )
    assert len(hints_multi) == 1
    assert hints_multi[0].startswith("严重预警：OKX 保证金已耗尽")
    assert "从闲置的 BYBIT" in hints_multi[0]

    plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    db_path = tmp_path / "f12_depleted.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="live")
    now_s = int(datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp())
    led.record_equity_snapshot(
        ts_s=now_s - 30, venue="HL", wallet_balance_usd=D("0"), equity_usd=D("0"), available_margin_usd=D("0"), margin_ratio=None
    )
    led.record_equity_snapshot(
        ts_s=now_s - 30, venue="OKX", wallet_balance_usd=D("-25"), equity_usd=D("-25"), available_margin_usd=D("0"), margin_ratio=None
    )
    led.record_equity_snapshot(
        ts_s=now_s - 30, venue="BYBIT", wallet_balance_usd=D("500"), equity_usd=D("500"), available_margin_usd=D("0"), margin_ratio=1.0
    )

    cfg = load_email_config(_enabled_env(CARRY_DAILY_REPORT_HOUR_UTC="00:05", CARRY_EMAIL_ALERT_COOLDOWN_SECS="1800"))
    sender = RecordingSender(cfg)
    notifier = CarryNotifier(state_path=db_path, config=cfg, plan=plan, sender=sender, skip_existing_on_first_run=True)
    res = notifier.poll_once(now_s=now_s)
    assert res.error is None
    assert res.emails_sent == 3
    subjects = [s for s, _ in sender.sent]
    assert any("[告警][严重] HL 账户权益耗尽" in s for s in subjects)
    assert any("[告警][严重] OKX 账户权益耗尽" in s for s in subjects)
    assert any("[告警][严重] BYBIT 可用保证金偏低" in s for s in subjects)
    led.close()



def test_r3_f1_hl_unified_no_cross_upl_double_count_and_isolated_positions() -> None:
    env = _placeholder_env()
    now_s = 1_800_000_500

    # Case A: cross-only unifiedAccount (USDC.total=615 already includes +15 open cross unrealizedPnl)
    def cross_only_http(_m: str, _u: str, *, body=None, **_kw):
        rtype = body.get("type")
        if rtype == "userAbstraction":
            return "unifiedAccount"
        if rtype == "clearinghouseState":
            if body.get("dex") == "xyz":
                return {
                    "marginSummary": {"accountValue": "615.00", "totalMarginUsed": "40.00"},
                    "withdrawable": "515.00",
                    "assetPositions": [
                        {
                            "position": {
                                "coin": "xyz:NVDA",
                                "szi": "2.0",
                                "unrealizedPnl": "5.00",
                                "leverage": {"type": "cross", "value": 5},
                            }
                        }
                    ],
                }
            return {
                "marginSummary": {"accountValue": "615.00", "totalMarginUsed": "60.00"},
                "withdrawable": "515.00",
                "assetPositions": [
                    {
                        "position": {
                            "coin": "SOL",
                            "szi": "1.0",
                            "unrealizedPnl": "10.00",
                            "leverage": {"type": "cross", "value": 5},
                        }
                    }
                ],
            }
        if rtype == "spotClearinghouseState":
            return {"balances": [{"coin": "USDC", "total": "615.00", "hold": "20.00"}]}
        raise AssertionError(body)

    snap_cross = CarryStartupAccountReader(
        environment="mainnet", environ=env, http_request=cross_only_http
    ).fetch_venue_equity("HL", now_s=now_s)
    assert snap_cross is not None
    assert snap_cross.equity_usd == D("615.00")
    assert snap_cross.wallet_balance_usd == D("600.00")
    assert snap_cross.available_margin_usd == D("515.00")

    # Case B: mixed cross (+15 uPnL inside USDC.total=615) and isolated (marginUsed=100, uPnL=-10)
    def mixed_http(_m: str, _u: str, *, body=None, **_kw):
        rtype = body.get("type")
        if rtype == "userAbstraction":
            return "unifiedAccount"
        if rtype == "clearinghouseState":
            if body.get("dex") == "xyz":
                return {
                    "marginSummary": {"accountValue": "0.00", "totalMarginUsed": "0.00"},
                    "withdrawable": "0.00",
                    "assetPositions": [],
                }
            return {
                "marginSummary": {"accountValue": "705.00", "totalMarginUsed": "150.00"},
                "withdrawable": "555.00",
                "assetPositions": [
                    {
                        "position": {
                            "coin": "SOL",
                            "szi": "1.0",
                            "unrealizedPnl": "15.00",
                            "leverage": {"type": "cross", "value": 5},
                        }
                    },
                    {
                        "position": {
                            "coin": "ETH",
                            "szi": "-0.5",
                            "unrealizedPnl": "-10.00",
                            "marginUsed": "100.00",
                            "leverage": {"type": "isolated", "value": 3},
                        }
                    },
                ],
            }
        if rtype == "spotClearinghouseState":
            return {"balances": [{"coin": "USDC", "total": "615.00", "hold": "0.00"}]}
        raise AssertionError(body)

    snap_mixed = CarryStartupAccountReader(
        environment="mainnet", environ=env, http_request=mixed_http
    ).fetch_venue_equity("HL", now_s=now_s)
    assert snap_mixed is not None
    assert snap_mixed.equity_usd == D("615.00")
    assert snap_mixed.wallet_balance_usd == D("610.00")
    assert snap_mixed.available_margin_usd == D("465.00")

    # Case C: isolated-only unifiedAccount (USDC.total=600 already includes isolated margin; never double-counted)
    def isolated_only_http(_m: str, _u: str, *, body=None, **_kw):
        rtype = body.get("type")
        if rtype == "userAbstraction":
            return "unifiedAccount"
        if rtype == "clearinghouseState":
            if body.get("dex") == "xyz":
                return {
                    "marginSummary": {"accountValue": "0.00", "totalMarginUsed": "0.00"},
                    "withdrawable": "0.00",
                    "assetPositions": [],
                }
            return {
                "marginSummary": {"accountValue": "600.00", "totalMarginUsed": "100.00"},
                "withdrawable": "500.00",
                "assetPositions": [
                    {
                        "position": {
                            "coin": "ETH",
                            "szi": "1.0",
                            "unrealizedPnl": "0.00",
                            "marginUsed": "100.00",
                            "leverage": {"type": "isolated", "value": 3},
                        }
                    }
                ],
            }
        if rtype == "spotClearinghouseState":
            return {"balances": [{"coin": "USDC", "total": "600.00", "hold": "100.00"}]}
        raise AssertionError(body)

    snap_iso = CarryStartupAccountReader(
        environment="mainnet", environ=env, http_request=isolated_only_http
    ).fetch_venue_equity("HL", now_s=now_s)
    assert snap_iso is not None
    assert snap_iso.equity_usd == D("600.00")
    assert snap_iso.wallet_balance_usd == D("600.00")
    assert snap_iso.available_margin_usd == D("500.00")


def test_r3_f2_hl_portfolio_margin_non_usdc_collateral_fails_safely(tmp_path: Path) -> None:
    env = _placeholder_env()
    now_s = int(datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc).timestamp())

    def hype_pm_http(_m: str, _u: str, *, body=None, **_kw):
        rtype = body.get("type")
        if rtype == "userAbstraction":
            return "portfolioMargin"
        if rtype == "clearinghouseState":
            return {
                "marginSummary": {"accountValue": "300.00", "totalMarginUsed": "50.00"},
                "withdrawable": "250.00",
                "assetPositions": [],
            }
        if rtype == "spotClearinghouseState":
            return {
                "balances": [
                    {"coin": "HYPE", "total": "10", "hold": "0"},
                    {"coin": "USDC", "total": "0", "hold": "0"},
                ]
            }
        raise AssertionError(body)

    reader = CarryStartupAccountReader(environment="mainnet", environ=env, http_request=hype_pm_http)
    with pytest.raises(StartupSnapshotError, match="non-USDC collateral valuation unavailable"):
        reader.fetch_venue_equity("HL", now_s=now_s)

    plan = load_carry_plan(REPO_ROOT / "config" / "carry-live.toml")
    db_path = tmp_path / "r3_f2_pm.sqlite3"
    led = CarryLedger(db_path, plan.fingerprint(), ledger_domain="live")

    class _PmOnlyReader:
        def fetch_equity_snapshots(self, venues, *, now_s=None, errors_out=None):
            return reader.fetch_equity_snapshots(("HL",), now_s=now_s, errors_out=errors_out)

    strat = _create_carry_strategy(plan, led, mode="readonly", account_reader=_PmOnlyReader())  # type: ignore[arg-type]
    strat.reconciled = True
    poll_res = strat.poll_accounting_once(now_s=now_s)
    assert poll_res["equity_saved"] == 0
    assert poll_res["equity_errors"] == 1
    assert "non-USDC collateral valuation unavailable" in strat._last_equity_errors["HL"]
    assert led.latest_equity_snapshots() == []

    cfg = load_email_config(_enabled_env(CARRY_DAILY_REPORT_HOUR_UTC="00:05", CARRY_EMAIL_ALERT_COOLDOWN_SECS="1800"))
    sender = RecordingSender(cfg)
    notifier = CarryNotifier(state_path=db_path, config=cfg, plan=plan, sender=sender, skip_existing_on_first_run=True)
    notif_res = notifier.poll_once(now_s=now_s + 5)
    assert notif_res.error is None
    assert not any("权益耗尽" in s for s, _ in sender.sent)
    led.close()

    # PortfolioMargin with zero non-USDC balance succeeds cleanly
    def zero_hype_pm_http(_m: str, _u: str, *, body=None, **_kw):
        if body.get("type") == "spotClearinghouseState":
            return {
                "balances": [
                    {"coin": "HYPE", "total": "0", "hold": "0"},
                    {"coin": "USDC", "total": "500.00", "hold": "0"},
                ]
            }
        return hype_pm_http(_m, _u, body=body)

    snap_ok = CarryStartupAccountReader(
        environment="mainnet", environ=env, http_request=zero_hype_pm_http
    ).fetch_venue_equity("HL", now_s=now_s)
    assert snap_ok == VenueEquitySnapshot("HL", D("500.00"), D("500.00"), D("400.00"), D("0.200000"), now_s)
