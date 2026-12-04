"""CLI entry point for cross-HIP3 micro-live arbitrage (defaults safely to --dry-run)."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
from decimal import Decimal
import json
import os
from pathlib import Path
import signal
import sys
import time
from typing import Any

from dotenv import load_dotenv

from .config import Hip3ArbConfigError, load_hip3_arb_plan
from .engine import Hip3ArbRuntime, discover_pairs
from .hl_wire import KeepAliveInfoClient, WsExecClient
from .ledger import Hip3ArbLedger, LedgerOwnershipError, utc_day_from_ms
from .limits import LimitValidationError


def _serialize(obj: Any) -> Any:
    if isinstance(obj, (Decimal, Path)):
        return str(obj)
    if isinstance(obj, tuple):
        return [_serialize(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    if hasattr(obj, "__dataclass_fields__"):
        return {k: _serialize(getattr(obj, k)) for k in obj.__dataclass_fields__}
    return obj


def _run_status(config_path: Path) -> int:
    plan = load_hip3_arb_plan(config_path)
    ledger = Hip3ArbLedger(plan.state_path, plan.log_dir, readonly=True)
    try:
        utc_day = utc_day_from_ms(int(time.time() * 1000))
        daily = ledger.get_or_init_daily(utc_day)
        open_pos = ledger.open_positions()
        recent = ledger.recent_executions(limit=10)
        out = {
            "mode": plan.mode,
            "state_path": str(plan.state_path),
            "daily": _serialize(asdict(daily)),
            "open_positions": [_serialize(asdict(p)) for p in open_pos],
            "recent_executions": recent,
        }
        print(json.dumps(out, indent=2), flush=True)
        return 0
    finally:
        ledger.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cross-HIP3 (para/io <-> xyz) Arbitrage Runner")
    parser.add_argument("--config", type=Path, required=True, help="Path to config/hip3-arb-*.toml")
    parser.add_argument("--mode", choices=("paper", "live"), help="Override configured mode")
    parser.add_argument("--dry-run", action="store_true", help="Validate config & live preflight without trading")
    parser.add_argument("--run", action="store_true", help="Run paper mode")
    parser.add_argument("--execute-live", action="store_true", help="Explicitly authorize mainnet live orders")
    parser.add_argument("--flatten", action="store_true", help="Flatten all live open HIP-3 positions cleanly")
    parser.add_argument("--status", action="store_true", help="Print SQLite ledger state and exit")
    parser.add_argument("--duration-secs", type=int, default=None, help="Optional hard runtime limit in seconds")
    args = parser.parse_args(argv)

    try:
        plan = load_hip3_arb_plan(args.config)
    except (Hip3ArbConfigError, LimitValidationError) as exc:
        print(f"[hip3_arb] ConfigError: {exc}", file=sys.stderr)
        return 2

    if args.status:
        return _run_status(args.config)

    mode = args.mode or plan.mode
    if (mode == "live" or args.flatten) and not args.execute_live and not args.dry_run:
        if args.run or args.flatten:
            print("[hip3_arb] Refusing live/flatten execution without explicit --execute-live", file=sys.stderr)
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
    pk = os.environ.get("HYPERLIQUID_PK", "").strip()
    acct_addr = os.environ.get("HYPERLIQUID_ACCOUNT_ADDRESS", "").strip()

    info = KeepAliveInfoClient()
    if not should_run:
        try:
            pairs = discover_pairs(info, plan)
            dry_meta: dict[str, Any] = {
                "discovered_pairs_count": len(pairs),
                "discovered_pairs": [f"{p.pair}({p.thin_coin}<->{p.xyz_coin})" for p in pairs],
            }
            if acct_addr:
                abstr = info.user_abstraction(acct_addr)
                spot = info.spot_clearinghouse_state(acct_addr)
                usdc = next(
                    (b["total"] for b in spot.get("balances", []) if b.get("coin") == "USDC"),
                    "0",
                )
                dry_meta["account"] = acct_addr
                dry_meta["userAbstraction"] = abstr
                dry_meta["spot_usdc"] = usdc
            print(json.dumps({"dry_run_check": dry_meta}, indent=2), flush=True)
            return 0
        except Exception as exc:
            print(f"[hip3_arb] DryRunError: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        finally:
            info.close()

    if mode == "live" or args.flatten:
        if not pk or not acct_addr:
            print("[hip3_arb] Live execution requires HYPERLIQUID_PK and HYPERLIQUID_ACCOUNT_ADDRESS", file=sys.stderr)
            info.close()
            return 2

    try:
        ledger = Hip3ArbLedger(plan.state_path, plan.log_dir, readonly=False)
    except LedgerOwnershipError as exc:
        print(f"[hip3_arb] LedgerOwnershipError: {exc}", file=sys.stderr)
        info.close()
        return 2

    exec_client = (
        WsExecClient(pk, heartbeat_secs=float(plan.runtime.heartbeat_secs))
        if (mode == "live" or args.flatten)
        else None
    )
    runtime = Hip3ArbRuntime(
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
        print(f"[hip3_arb] RuntimeError: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        ledger.close()
        info.close()


if __name__ == "__main__":
    raise SystemExit(main())
