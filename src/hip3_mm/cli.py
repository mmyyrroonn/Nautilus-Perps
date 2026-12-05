"""CLI entry point for isolated hip3_mm pure-io Growth Mode market maker."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, replace
from datetime import time as dt_time
from decimal import Decimal
import json
import os
from pathlib import Path
import signal
import sys
import time
from typing import Any

from dotenv import load_dotenv

from .config import Hip3MmConfigError, coin_dex, load_hip3_mm_plan
from .engine import Hip3MmRuntime, discover_coins
from .ledger import Hip3MmLedger, LedgerOwnershipError, utc_day_from_ms
from .limits import LimitValidationError
from .quoting import BboQuote, CoinInventory, compute_grid_open_quotes
from .wire import KeepAliveInfoClient, WsMmExecClient


def _serialize(obj: Any) -> Any:
    if isinstance(obj, dt_time):
        return obj.strftime("%H:%M")
    if isinstance(obj, (Decimal, Path)):
        return str(obj)
    if isinstance(obj, tuple):
        return [_serialize(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    if hasattr(obj, "__dataclass_fields__"):
        return {k: _serialize(getattr(obj, k)) for k in obj.__dataclass_fields__}
    return obj


def _resolve_mode_plan(plan: Any, mode_override: str | None) -> tuple[Any, str]:
    mode = mode_override or plan.mode
    if mode_override == "live" and plan.mode == "paper":
        raise Hip3MmConfigError("Refusing --mode live with a paper config; use a live config file")
    if mode == "paper" and plan.mode == "live":
        paper_state = plan.state_path.with_name(f"{plan.state_path.stem}.paper{plan.state_path.suffix}")
        return replace(plan, mode="paper", state_path=paper_state), mode
    return plan, mode


def _run_status(config_path: Path, mode_override: str | None = None) -> int:
    try:
        plan = load_hip3_mm_plan(config_path)
        plan, _ = _resolve_mode_plan(plan, mode_override)
    except (Hip3MmConfigError, LimitValidationError) as exc:
        print(f"[hip3_mm] ConfigError: {exc}", file=sys.stderr)
        return 2
    try:
        ledger = Hip3MmLedger(plan.state_path, plan.log_dir, readonly=True)
    except FileNotFoundError as exc:
        print(f"[hip3_mm] StatusError: {exc}", file=sys.stderr)
        return 2
    try:
        utc_day = utc_day_from_ms(int(time.time() * 1000))
        daily = ledger.get_or_init_daily(utc_day)
        total_base = ledger.get_total_start_equity()
        total_pnl = ledger.get_total_realized_pnl_usd(plan.mode)
        total_halted, total_halt_reason = ledger.is_total_halted()
        positions = ledger.get_positions()
        recent = ledger.recent_fills(limit=15)
        out = {
            "mode": plan.mode,
            "state_path": str(plan.state_path),
            "daily": _serialize(asdict(daily)),
            "total": {
                "start_equity_usd": str(total_base) if total_base is not None else None,
                "realized_pnl_usd": str(total_pnl),
                "halted": total_halted,
                "halt_reason": total_halt_reason,
            },
            "positions": [_serialize(asdict(p)) for p in positions],
            "recent_fills": recent,
        }
        print(json.dumps(out, indent=2), flush=True)
        return 0
    finally:
        ledger.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pure-io Growth Mode Coarse-Grid Market Maker (hip3_mm)")
    parser.add_argument("--config", type=Path, required=True, help="Path to config/hip3-mm-*.toml")
    parser.add_argument("--mode", choices=("paper", "live"), help="Override configured mode")
    parser.add_argument("--dry-run", action="store_true", help="Validate config, Growth Mode, and grid preview")
    parser.add_argument("--run", action="store_true", help="Run paper mode")
    parser.add_argument("--execute-live", action="store_true", help="Explicitly authorize mainnet live orders")
    parser.add_argument("--flatten", action="store_true", help="Cancel open orders & flatten tracked io positions")
    parser.add_argument("--status", action="store_true", help="Print SQLite ledger state and exit")
    parser.add_argument("--duration-secs", type=int, default=None, help="Optional runtime limit in seconds")
    args = parser.parse_args(argv)

    try:
        plan = load_hip3_mm_plan(args.config)
    except (Hip3MmConfigError, LimitValidationError) as exc:
        print(f"[hip3_mm] ConfigError: {exc}", file=sys.stderr)
        return 2

    if args.status:
        return _run_status(args.config, args.mode)

    try:
        plan, mode = _resolve_mode_plan(plan, args.mode)
    except Hip3MmConfigError as exc:
        print(f"[hip3_mm] ConfigError: {exc}", file=sys.stderr)
        return 2

    if args.flatten and mode == "paper":
        print("[hip3_mm] Refusing --flatten in paper mode", file=sys.stderr)
        return 2
    if (mode == "live" or args.flatten) and not args.execute_live and not args.dry_run:
        if args.run or args.flatten:
            print("[hip3_mm] Refusing live/flatten execution without explicit --execute-live", file=sys.stderr)
            return 2

    should_run = (args.run or args.execute_live or args.flatten) and not args.dry_run
    summary = {
        "action": "flatten" if args.flatten else ("run" if should_run else "dry_run"),
        "mode": mode,
        "fingerprint": plan.fingerprint(),
        "plan": _serialize(asdict(plan)),
    }
    print(json.dumps(summary, indent=2, sort_keys=True), flush=True)

    load_dotenv(dotenv_path=Path.cwd() / ".env", override=False)
    pk = os.environ.get("HIP3_MM_PK", "").strip()
    acct_addr = os.environ.get("HIP3_MM_ACCOUNT_ADDRESS", "").strip()

    info = KeepAliveInfoClient()
    if not should_run:
        try:
            coins_meta = discover_coins(info, plan)
            preview: dict[str, Any] = {}
            now_ms = int(time.time() * 1000)
            for cfg in plan.coins:
                cm = coins_meta[cfg.coin]
                bk = info.l2_book(cfg.coin)
                lv = bk.get("levels", [[], []])
                if lv[0] and lv[1]:
                    bbo = BboQuote(
                        coin=cfg.coin,
                        l1_ms=int(bk.get("time", now_ms)),
                        local_ms=now_ms,
                        bid_px=Decimal(str(lv[0][0]["px"])),
                        bid_sz=Decimal(str(lv[0][0]["sz"])),
                        ask_px=Decimal(str(lv[1][0]["px"])),
                        ask_sz=Decimal(str(lv[1][0]["sz"])),
                    )
                    oq = compute_grid_open_quotes(
                        coin_meta=cm,
                        coin_cfg=cfg,
                        bbo=bbo,
                        inventory=CoinInventory(),
                        portfolio_gross_usd=Decimal("0"),
                        max_gross_notional_usd=plan.limits.max_gross_notional_usd,
                        min_order_notional_usd=plan.limits.min_order_notional_usd,
                    )
                    preview[cfg.coin] = {
                        "asset": cm.asset,
                        "growthMode": cm.growth_mode_enabled,
                        "bbo": f"{bbo.bid_px}/{bbo.ask_px}",
                        "grid_bid": f"{oq['bid_open'].sz}@{oq['bid_open'].px}" if "bid_open" in oq else None,
                        "grid_ask": f"{oq['ask_open'].sz}@{oq['ask_open'].px}" if "ask_open" in oq else None,
                    }
            dry_meta: dict[str, Any] = {
                "discovered_coins": len(coins_meta),
                "grid_preview": preview,
            }
            if acct_addr:
                abstr = info.user_abstraction(acct_addr)
                dex_avs: dict[str, str] = {}
                for dex in sorted({coin_dex(c.coin) for c in plan.coins if coin_dex(c.coin)}):
                    st = info.clearinghouse_state(acct_addr, dex=dex)
                    dex_avs[dex] = str((st.get("marginSummary") or {}).get("accountValue", "0"))
                spot_usdc = "0"
                if abstr == "unifiedAccount":
                    spot = info.spot_clearinghouse_state(acct_addr)
                    spot_usdc = next(
                        (b["total"] for b in spot.get("balances", []) if b.get("coin") == "USDC"),
                        "0",
                    )
                dry_meta["account"] = acct_addr
                dry_meta["userAbstraction"] = abstr
                dry_meta["io_account_value"] = dex_avs.get("io", "0")
                dry_meta["dex_account_values"] = dex_avs
                dry_meta["spot_usdc"] = spot_usdc
                rl = info.user_rate_limit(acct_addr)
                dry_meta["rate_limit"] = {
                    "cum_vlm_usd": str(rl.cum_vlm_usd),
                    "requests_used": rl.requests_used,
                    "requests_cap": rl.requests_cap,
                    "headroom": rl.headroom,
                }
            print(json.dumps({"dry_run_check": dry_meta}, indent=2), flush=True)
            return 0
        except Exception as exc:
            print(f"[hip3_mm] DryRunError: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        finally:
            info.close()

    if mode == "live" or args.flatten:
        if not pk or not acct_addr:
            print("[hip3_mm] Live execution requires HIP3_MM_PK and HIP3_MM_ACCOUNT_ADDRESS", file=sys.stderr)
            info.close()
            return 2

    try:
        ledger = Hip3MmLedger(plan.state_path, plan.log_dir, readonly=False)
    except LedgerOwnershipError as exc:
        print(f"[hip3_mm] LedgerOwnershipError: {exc}", file=sys.stderr)
        info.close()
        return 2

    exec_client = (
        WsMmExecClient(pk, heartbeat_secs=float(plan.runtime.heartbeat_secs))
        if (mode == "live" or args.flatten)
        else None
    )
    runtime = Hip3MmRuntime(
        plan=plan,
        info_client=info,
        ledger=ledger,
        account_address=acct_addr,
        exec_client=exec_client,
        execute_live=((mode == "live" or args.flatten) and args.execute_live),
    )

    async def _runner() -> int:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with __import__("contextlib").suppress(NotImplementedError):
                loop.add_signal_handler(sig, runtime.stop_event.set)
        if args.flatten:
            return await runtime.flatten_all()
        return await runtime.run(duration_secs=args.duration_secs)

    try:
        return asyncio.run(_runner())
    except Exception as exc:
        print(f"[hip3_mm] RuntimeError: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        ledger.close()
        info.close()


if __name__ == "__main__":
    raise SystemExit(main())
