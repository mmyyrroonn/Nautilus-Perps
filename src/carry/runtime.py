"""NautilusTrader LiveNode assembly and dynamic Strategy lifecycle for Route A Carry."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
import math
import os
from pathlib import Path
import signal
import threading
import time
from types import MappingProxyType
from typing import Any, Mapping, Sequence
import uuid

from .account_reader import (
    CarryStartupAccountReader,
    StartupSnapshotError,
    VenueEquitySnapshot,
    VenueFundingBill,
)
from .bitget_gateway import (
    BitgetPreflightError,
    BitgetPublicQuoteFeed,
    BitgetVenueGateway,
    RoutingVenueGateway,
)
from .config import CarryPlan, CarryPolicy, ledger_domain_for_mode, validate_mode_venues
from .executor import CarryExecutionController, OrderAck, PaperVenueGateway
from .funding_feed import LegMarketInfo, PublicCarryFeed
from .gate_feed import GatePublicQuoteFeed
from .gate_gateway import GatePreflightError, GateVenueGateway
from .ledger import CarryLedger, LedgerOwnershipError
from .recorder import CarryRecorder
from .risk import BasisStopTracker, CarryInversionTracker, FastRiskEvaluator
from .signal import (
    BasisHarvestDebounceTracker,
    InstrumentSpec,
    MarkPriceWindowTracker,
    ObservedSpreadCache,
    SubscriptionManager,
    apply_dex_spread_to_leg,
    compute_basis_harvest_net_gain_bps,
    evaluate_entry_candidates,
    evaluate_watch_candidates,
    select_cex_exit_defer_ts,
    should_exit_basis_harvest,
    should_exit_carry_decay,
)


_GRACEFUL_SHUTDOWN_DRAIN_SECS = 30.0

OKX_WS_PUBLIC_LIVE = "wss://ws.okx.com/ws/v5/public"
OKX_WS_PRIVATE_LIVE = "wss://ws.okx.com/ws/v5/private"
OKX_WS_BUSINESS_LIVE = "wss://ws.okx.com/ws/v5/business"
OKX_WS_PUBLIC_DEMO = "wss://wspap.okx.com/ws/v5/public"
OKX_WS_PRIVATE_DEMO = "wss://wspap.okx.com/ws/v5/private"
OKX_WS_BUSINESS_DEMO = "wss://wspap.okx.com/ws/v5/business"


@dataclass(frozen=True)
class _SlowPollResult:
    poll_ts_s: int
    snapshot: Mapping[str, Mapping[str, LegMarketInfo]] | None
    error: str | None = None
    partial_errors: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class _AccountingPollResult:
    poll_ts_s: int
    equity_snapshots: tuple[VenueEquitySnapshot, ...] = ()
    equity_errors: tuple[tuple[str, str], ...] = ()
    funding_bills: tuple[VenueFundingBill, ...] = ()
    funding_errors: tuple[tuple[str, str], ...] = ()


def _resolve_quote_event_ts_ns(raw_ns: Any, now_s: float) -> float:
    if raw_ns is None:
        return now_s
    try:
        ev_s = float(raw_ns) / 1e9
    except (TypeError, ValueError):
        return now_s
    if not math.isfinite(ev_s):
        return 0.0
    return min(now_s, ev_s)


def _resolve_quote_event_ts(tick: Any, now_s: float) -> float:
    return _resolve_quote_event_ts_ns(getattr(tick, "ts_event", None), now_s)


def _extract_money_decimal(raw: Any) -> Decimal:
    """Extract a non-negative Decimal from Nautilus Money or numeric/string test mocks."""
    if raw is None:
        return Decimal("0")
    as_dec = getattr(raw, "as_decimal", None)
    if callable(as_dec):
        val = as_dec()
        return max(Decimal("0"), val if isinstance(val, Decimal) else Decimal(str(val)))
    if isinstance(raw, Decimal):
        return max(Decimal("0"), raw)
    text = str(raw).strip()
    if not text:
        return Decimal("0")
    return max(Decimal("0"), Decimal(text.split()[0]))


_STABLECOIN_FEE_CCYS = frozenset({"USD", "USDT", "USDC"})


def _extract_usd_commission(raw: Any) -> Decimal | None:
    """Extract a non-negative USD/USDT/USDC commission amount, else None for fee-map fallback."""
    if raw is None:
        return None
    if hasattr(raw, "currency"):
        code = str(getattr(raw.currency, "code", raw.currency)).upper()
        if code not in _STABLECOIN_FEE_CCYS:
            return None
        as_dec = getattr(raw, "as_decimal", None)
        try:
            val = as_dec() if callable(as_dec) else Decimal(str(raw).split()[0])
        except Exception:
            return None
        val_dec = val if isinstance(val, Decimal) else Decimal(str(val))
        return max(Decimal("0"), val_dec)
    if isinstance(raw, str):
        parts = raw.strip().split()
        if len(parts) != 2 or parts[1].upper() not in _STABLECOIN_FEE_CCYS:
            return None
        try:
            return max(Decimal("0"), Decimal(parts[0]))
        except Exception:
            return None
    return None


class _NautilusStrategyGateway:
    """Thin adapter translating CarryExecutionController calls to Nautilus Strategy order APIs."""

    def __init__(self, strategy: Any) -> None:
        self.strategy = strategy
        self._orders: dict[str, Any] = {}

    def submit_limit(
        self,
        *,
        client_order_id: str,
        venue: str,
        instrument_id: str,
        side: str,
        qty_contracts: Decimal,
        price: Decimal,
        post_only: bool,
        ioc: bool,
        reduce_only: bool,
    ) -> OrderAck:
        from nautilus_trader.model import ClientOrderId, InstrumentId, OrderSide, Price, Quantity, TimeInForce

        iid = InstrumentId.from_str(instrument_id)
        inst = self.strategy.cache.instrument(iid)
        if inst is None:
            return OrderAck(client_order_id, "", "REJECTED", reason="instrument_not_in_cache")
        tif = TimeInForce.IOC if ioc else TimeInForce.GTC
        order = self.strategy.order_factory.limit(
            instrument_id=iid,
            order_side=OrderSide.BUY if side == "BUY" else OrderSide.SELL,
            quantity=Quantity(float(qty_contracts), inst.size_precision),
            price=Price(float(price), inst.price_precision),
            time_in_force=tif,
            post_only=post_only,
            reduce_only=reduce_only,
            client_order_id=ClientOrderId(client_order_id),
        )
        self._orders[client_order_id] = order
        self.strategy.submit_order(order)
        return OrderAck(client_order_id, "", "OPEN", Decimal("0"), None)

    def submit_market(
        self,
        *,
        client_order_id: str,
        venue: str,
        instrument_id: str,
        side: str,
        qty_contracts: Decimal,
        reduce_only: bool,
    ) -> OrderAck:
        from nautilus_trader.model import ClientOrderId, InstrumentId, OrderSide, Quantity

        iid = InstrumentId.from_str(instrument_id)
        inst = self.strategy.cache.instrument(iid)
        if inst is None:
            return OrderAck(client_order_id, "", "REJECTED", reason="instrument_not_in_cache")
        order = self.strategy.order_factory.market(
            instrument_id=iid,
            order_side=OrderSide.BUY if side == "BUY" else OrderSide.SELL,
            quantity=Quantity(float(qty_contracts), inst.size_precision),
            reduce_only=reduce_only,
            client_order_id=ClientOrderId(client_order_id),
        )
        self._orders[client_order_id] = order
        self.strategy.submit_order(order)
        return OrderAck(client_order_id, "", "OPEN", Decimal("0"), None)

    def cancel_order(self, *, client_order_id: str, venue: str, instrument_id: str) -> OrderAck:
        from nautilus_trader.model import ClientOrderId

        coid = ClientOrderId(client_order_id)
        cached = self.strategy.cache.order(coid)
        order = cached if cached is not None else self._orders.get(client_order_id)
        if order is not None and not order.is_closed:
            self.strategy.cancel_order(coid)
        return self.poll_order(client_order_id=client_order_id, venue=venue, instrument_id=instrument_id)

    def poll_order(self, *, client_order_id: str, venue: str, instrument_id: str) -> OrderAck:
        from nautilus_trader.model import ClientOrderId

        order = self.strategy.cache.order(ClientOrderId(client_order_id)) or self._orders.get(client_order_id)
        if order is None:
            return OrderAck(client_order_id, "", "OPEN", Decimal("0"))
        inst = self.strategy.cache.instrument(order.instrument_id)
        mult = Decimal(str(getattr(inst, "multiplier", 1))) if inst is not None else Decimal("1")
        filled = Decimal(str(order.filled_qty)) * mult
        avg_px_raw = getattr(order, "avg_px", None)
        avg_px = Decimal(str(avg_px_raw)) if avg_px_raw is not None and float(avg_px_raw) > 0 else None
        status_str = str(order.status).upper()
        if "FILLED" in status_str and "PARTIAL" not in status_str:
            st = "FILLED"
        elif "PARTIAL" in status_str:
            st = "PARTIAL"
        elif "CANCELED" in status_str or "CANCELLED" in status_str or "EXPIRED" in status_str:
            st = "CANCELED"
        elif "REJECTED" in status_str or "DENIED" in status_str:
            st = "REJECTED"
        else:
            st = "OPEN"
        fee_usd: Decimal | None = None
        invalid_set = getattr(self.strategy, "_order_fee_invalid", ())
        fee_map = getattr(self.strategy, "_order_fill_fees_usd", None)
        if client_order_id not in invalid_set and isinstance(fee_map, Mapping) and client_order_id in fee_map:
            fee_usd = fee_map[client_order_id]
        elif filled > 0 and callable(getattr(order, "commissions", None)):
            comms_raw = order.commissions()
            if isinstance(comms_raw, Mapping):
                items = list(comms_raw.values())
            elif isinstance(comms_raw, (list, tuple, set)):
                items = list(comms_raw)
            else:
                items = []
            if items:
                parsed = [_extract_usd_commission(item) for item in items]
                if all(val is not None for val in parsed):
                    fee_usd = sum((val for val in parsed if val is not None), Decimal("0"))
        return OrderAck(client_order_id, str(order.venue_order_id or ""), st, filled, avg_px, fee_usd=fee_usd)


def build_data_clients(plan: CarryPlan) -> list[tuple[str, Any, Any]]:
    """Build native public DataClient (factory, config) tuples for all configured venues."""
    clients: list[tuple[str, Any, Any]] = []
    iv_mins = plan.runtime.update_instruments_interval_mins
    is_main = plan.environment == "mainnet"

    for venue in plan.venues:
        if venue == "HL":
            from nautilus_trader.adapters.hyperliquid import (
                HyperliquidDataClientConfig, HyperliquidDataClientFactory, HyperliquidEnvironment,
            )
            clients.append((
                "HYPERLIQUID",
                HyperliquidDataClientFactory(),
                HyperliquidDataClientConfig(
                    environment=HyperliquidEnvironment.MAINNET if is_main else HyperliquidEnvironment.TESTNET,
                    bbo_cache_only=False,
                    update_instruments_interval_mins=iv_mins,
                ),
            ))
        elif venue == "LIGHTER":
            from nautilus_trader.adapters.lighter import (
                LighterDataClientConfig, LighterDataClientFactory, LighterEnvironment,
            )
            clients.append((
                "LIGHTER",
                LighterDataClientFactory(),
                LighterDataClientConfig(
                    environment=LighterEnvironment.MAINNET if is_main else LighterEnvironment.TESTNET,
                    update_instruments_interval_mins=iv_mins,
                ),
            ))
        elif venue == "OKX":
            from nautilus_trader.adapters.okx import (
                OKXDataClientConfig, OKXDataClientFactory, OKXEnvironment, OKXInstrumentType,
            )
            clients.append((
                "OKX",
                OKXDataClientFactory(),
                OKXDataClientConfig(
                    instrument_types=[OKXInstrumentType.SWAP],
                    environment=OKXEnvironment.LIVE if is_main else OKXEnvironment.DEMO,
                    base_url_ws_public=OKX_WS_PUBLIC_LIVE if is_main else OKX_WS_PUBLIC_DEMO,
                    base_url_ws_business=OKX_WS_BUSINESS_LIVE if is_main else OKX_WS_BUSINESS_DEMO,
                    update_instruments_interval_mins=iv_mins,
                ),
            ))
        elif venue == "BYBIT":
            from nautilus_trader.adapters.bybit import (
                BybitDataClientConfig, BybitDataClientFactory, BybitEnvironment, BybitProductType,
            )
            clients.append((
                "BYBIT",
                BybitDataClientFactory(),
                BybitDataClientConfig(
                    product_types=[BybitProductType.LINEAR],
                    environment=BybitEnvironment.MAINNET if is_main else BybitEnvironment.TESTNET,
                    update_instruments_interval_mins=iv_mins,
                ),
            ))
        elif venue == "BINANCE":
            from nautilus_trader.adapters.binance import (
                BinanceDataClientConfig,
                BinanceDataClientFactory,
                BinanceEnvironment,
                BinanceInstrumentProviderConfig,
                BinanceProductType,
            )
            clients.append((
                "BINANCE",
                BinanceDataClientFactory(),
                BinanceDataClientConfig(
                    product_type=BinanceProductType.USD_M,
                    environment=BinanceEnvironment.LIVE if is_main else BinanceEnvironment.TESTNET,
                    instrument_provider=BinanceInstrumentProviderConfig(load_all=True, log_warnings=False),
                    instrument_refresh_interval_secs=max(60, int(iv_mins) * 60),
                ),
            ))
        elif venue in ("BITGET", "GATE"):
            continue
        else:
            raise ValueError(f"unsupported venue {venue}")
    return clients


def _require_env(env: Mapping[str, str], keys: tuple[str, ...], venue: str) -> dict[str, str]:
    missing = [k for k in keys if not env.get(k)]
    if missing:
        raise ValueError(f"{venue} credentials missing from environment: {', '.join(missing)}")
    return {k: env[k] for k in keys}


def build_execution_clients(plan: CarryPlan, *, environ: Mapping[str, str] | None = None) -> list[tuple[str, Any, Any]]:
    """Build native ExecutionClient configs for readonly / live modes with strict env resolution."""
    validate_mode_venues(plan.venues, "live")
    env = os.environ if environ is None else environ
    is_main = plan.environment == "mainnet"
    from nautilus_trader import model as nt_model

    clients: list[tuple[str, Any, Any]] = []
    for venue in plan.venues:
        if venue == "HL":
            from nautilus_trader.adapters.hyperliquid import (
                HyperliquidEnvironment, HyperliquidExecutionClientConfig, HyperliquidExecutionClientFactory,
            )
            pfx = "HYPERLIQUID_" if is_main else "HYPERLIQUID_TESTNET_"
            creds = _require_env(env, (pfx + "ACCOUNT_ADDRESS", pfx + "PK"), "HL")
            clients.append((
                "HYPERLIQUID",
                HyperliquidExecutionClientFactory(),
                HyperliquidExecutionClientConfig(
                    account_id=nt_model.AccountId.from_str("HYPERLIQUID-001"),
                    environment=HyperliquidEnvironment.MAINNET if is_main else HyperliquidEnvironment.TESTNET,
                    private_key=creds[pfx + "PK"],
                    account_address=creds[pfx + "ACCOUNT_ADDRESS"],
                    vault_address=env.get(pfx + "VAULT"),
                    include_builder_attribution=False,
                ),
            ))
        elif venue == "LIGHTER":
            from nautilus_trader.adapters.lighter import (
                LighterEnvironment, LighterExecutionClientConfig, LighterExecutionClientFactory, LighterExecutionControl,
            )
            pfx = "LIGHTER_" if is_main else "LIGHTER_TESTNET_"
            creds = _require_env(env, (pfx + "ACCOUNT_INDEX", pfx + "API_KEY_INDEX", pfx + "API_SECRET"), "LIGHTER")
            clients.append((
                "LIGHTER",
                LighterExecutionClientFactory(),
                LighterExecutionClientConfig(
                    account_id=nt_model.AccountId.from_str("LIGHTER-001"),
                    control=LighterExecutionControl(),
                    environment=LighterEnvironment.MAINNET if is_main else LighterEnvironment.TESTNET,
                    account_index=int(creds[pfx + "ACCOUNT_INDEX"]),
                    api_key_index=int(creds[pfx + "API_KEY_INDEX"]),
                    private_key=creds[pfx + "API_SECRET"],
                    sendtx_quota_per_min=36,
                ),
            ))
        elif venue == "OKX":
            from nautilus_trader.adapters.okx import (
                OKXEnvironment, OKXExecutionClientConfig, OKXExecutionClientFactory, OKXInstrumentType, OKXMarginMode,
            )
            pfx = "OKX_" if is_main else "OKX_DEMO_"
            creds = _require_env(env, (pfx + "API_KEY", pfx + "API_SECRET", pfx + "API_PASSPHRASE"), "OKX")
            clients.append((
                "OKX",
                OKXExecutionClientFactory(),
                OKXExecutionClientConfig(
                    account_id=nt_model.AccountId.from_str("OKX-001"),
                    instrument_types=[OKXInstrumentType.SWAP],
                    environment=OKXEnvironment.LIVE if is_main else OKXEnvironment.DEMO,
                    base_url_ws_private=OKX_WS_PRIVATE_LIVE if is_main else OKX_WS_PRIVATE_DEMO,
                    base_url_ws_business=OKX_WS_BUSINESS_LIVE if is_main else OKX_WS_BUSINESS_DEMO,
                    api_key=creds[pfx + "API_KEY"],
                    api_secret=creds[pfx + "API_SECRET"],
                    api_passphrase=creds[pfx + "API_PASSPHRASE"],
                    margin_mode=OKXMarginMode.CROSS,
                ),
            ))
        elif venue == "BYBIT":
            from nautilus_trader.adapters.bybit import (
                BybitEnvironment, BybitExecutionClientConfig, BybitExecutionClientFactory, BybitMarginMode, BybitProductType,
            )
            pfx = "BYBIT_" if is_main else "BYBIT_TESTNET_"
            creds = _require_env(env, (pfx + "API_KEY", pfx + "API_SECRET"), "BYBIT")
            clients.append((
                "BYBIT",
                BybitExecutionClientFactory(),
                BybitExecutionClientConfig(
                    account_id=nt_model.AccountId.from_str("BYBIT-001"),
                    product_types=[BybitProductType.LINEAR],
                    environment=BybitEnvironment.MAINNET if is_main else BybitEnvironment.TESTNET,
                    api_key=creds[pfx + "API_KEY"],
                    api_secret=creds[pfx + "API_SECRET"],
                    margin_mode=BybitMarginMode.REGULAR_MARGIN,
                ),
            ))
        elif venue == "BINANCE":
            from nautilus_trader.adapters.binance import (
                BinanceEnvironment,
                BinanceExecutionClientConfig,
                BinanceExecutionClientFactory,
                BinanceInstrumentProviderConfig,
                BinanceProductType,
            )
            pfx = "BINANCE_" if is_main else "BINANCE_TESTNET_"
            creds = _require_env(env, (pfx + "API_KEY", pfx + "API_SECRET"), "BINANCE")
            iv_mins = plan.runtime.update_instruments_interval_mins
            clients.append((
                "BINANCE",
                BinanceExecutionClientFactory(),
                BinanceExecutionClientConfig(
                    account_id=nt_model.AccountId.from_str("BINANCE-001"),
                    product_type=BinanceProductType.USD_M,
                    environment=BinanceEnvironment.LIVE if is_main else BinanceEnvironment.TESTNET,
                    api_key=creds[pfx + "API_KEY"],
                    api_secret=creds[pfx + "API_SECRET"],
                    oms_type=nt_model.OmsType.NETTING,
                    instrument_provider=BinanceInstrumentProviderConfig(load_all=True, log_warnings=False),
                    instrument_refresh_interval_secs=max(60, int(iv_mins) * 60),
                ),
            ))
        elif venue in ("BITGET", "GATE"):
            continue
    return clients


def _create_carry_strategy(
    plan: CarryPlan,
    ledger: CarryLedger,
    *,
    mode: str,
    recorder: CarryRecorder | None = None,
    environ: Mapping[str, str] | None = None,
    account_reader: CarryStartupAccountReader | None = None,
    bitget_quote_feed: BitgetPublicQuoteFeed | None = None,
    bitget_gateway: BitgetVenueGateway | None = None,
    gate_quote_feed: GatePublicQuoteFeed | None = None,
    gate_gateway: GateVenueGateway | None = None,
):
    validate_mode_venues(plan.venues, mode)
    from nautilus_trader.model import InstrumentId
    from nautilus_trader.trading import Strategy, StrategyConfig

    class CarryStrategy(Strategy):
        def __init__(self) -> None:
            claims: list[InstrumentId] = []
            if mode in ("readonly", "live"):
                raw_claim_iids: set[str] = set()
                for pos in ledger.active_positions().values():
                    for k in ("iid_long", "iid_short"):
                        iid_str = str(pos.get(k) or "").strip()
                        if iid_str and not iid_str.endswith((".BITGET", ".GATE")):
                            raw_claim_iids.add(iid_str)
                for iid_str in sorted(raw_claim_iids):
                    try:
                        claims.append(InstrumentId.from_str(iid_str))
                    except Exception:
                        continue
            strat_cfg = StrategyConfig(external_order_claims=claims) if claims else StrategyConfig()
            super().__init__(strat_cfg)
            self.plan = plan
            self.ledger = ledger
            self.mode = mode
            self.recorder = recorder
            self.has_bitget = "BITGET" in plan.venues
            self.has_gate = "GATE" in plan.venues
            self.account_reader = (
                account_reader
                if account_reader is not None
                else CarryStartupAccountReader(environment=plan.environment, environ=environ)
            )
            oi_prio_carry = (
                min(float(plan.runtime.watch_fill_min_carry_bps_h), float(plan.policy.entry_carry_bps_h))
                if plan.runtime.watch_fill_min_carry_bps_h > Decimal("0")
                else float(plan.policy.entry_carry_bps_h)
            )
            self.feed = PublicCarryFeed(
                venues=plan.venues,
                environment=plan.environment,
                min_binance_oi_priority_carry_bps_h=oi_prio_carry,
            )
            self.subs = SubscriptionManager(
                top_k=plan.runtime.watch_top_k,
                unsubscribe_hysteresis_secs=plan.runtime.unsubscribe_hysteresis_secs,
            )
            self.basis_tracker = BasisStopTracker(
                basis_stop_bps=plan.risk.basis_stop_bps,
                persist_mins=plan.risk.basis_persist_mins,
                max_gap_secs=max(30, plan.runtime.slow_poll_secs + 15),
            )
            self.inversion_tracker = CarryInversionTracker(
                inversion_stop_bps_h=plan.risk.carry_inversion_stop_bps_h,
                persist_mins=plan.risk.carry_inversion_persist_mins,
                max_gap_secs=max(180, plan.runtime.slow_poll_secs * 2 + 30),
                prefer_predicted_rate=plan.policy.prefer_predicted_funding_rate,
            )
            self.harvest_debouncer = BasisHarvestDebounceTracker(
                confirm_secs=plan.policy.basis_harvest_confirm_secs,
                bounce_cooldown_secs=plan.policy.basis_harvest_bounce_cooldown_secs,
                max_gap_secs=max(int(plan.runtime.quote_stale_secs), 15),
            )
            self.price_window_tracker = MarkPriceWindowTracker(
                window_mins=plan.policy.price_range_window_mins,
                require_multi_venue_init=True,
            )
            self._exit_defer_target_ts: dict[str, int] = {}
            self._exit_defer_loaded: set[str] = set()
            self.fast_risk = FastRiskEvaluator(plan.risk)
            self.bitget_quote_feed: BitgetPublicQuoteFeed | None = (
                bitget_quote_feed
                if bitget_quote_feed is not None
                else (BitgetPublicQuoteFeed(environment=plan.environment) if self.has_bitget else None)
            )
            self.bitget_gateway: BitgetVenueGateway | None = (
                bitget_gateway
                if bitget_gateway is not None
                else (BitgetVenueGateway(environment=plan.environment, environ=environ) if (self.has_bitget and mode == "live") else None)
            )
            self.gate_quote_feed: GatePublicQuoteFeed | None = (
                gate_quote_feed
                if gate_quote_feed is not None
                else (GatePublicQuoteFeed(environment=plan.environment) if self.has_gate else None)
            )
            self.gate_gateway: GateVenueGateway | None = (
                gate_gateway
                if gate_gateway is not None
                else (GateVenueGateway(environment=plan.environment, environ=environ) if (self.has_gate and mode == "live") else None)
            )
            self.paper_gateway = PaperVenueGateway(fill_maker_immediately=False, use_realistic_bbo=True) if mode == "paper" else None
            if self.paper_gateway is not None:
                self.gateway = self.paper_gateway
            else:
                ext_gateways: dict[str, Any] = {}
                if self.bitget_gateway is not None:
                    ext_gateways["BITGET"] = self.bitget_gateway
                if self.gate_gateway is not None:
                    ext_gateways["GATE"] = self.gate_gateway
                if ext_gateways:
                    self.gateway = RoutingVenueGateway(
                        native_gateway=_NautilusStrategyGateway(self),
                        venue_gateways=ext_gateways,
                    )
                else:
                    self.gateway = _NautilusStrategyGateway(self)
            self.controller = CarryExecutionController(
                ledger=ledger,
                gateway=self.gateway,
                risk=plan.risk,
                runtime=plan.runtime,
                policy=plan.policy,
                harvest_debouncer=self.harvest_debouncer,
            )
            self.live_mids: dict[str, float] = {}
            self.live_mid_ts: dict[str, float] = {}
            self.live_quotes: dict[str, tuple[float, float]] = {}
            self.live_quote_ts: dict[str, float] = {}
            self.observed_spreads = ObservedSpreadCache()
            self._synthetic_dex_raw_legs: dict[tuple[str, str], LegMarketInfo] = {}
            self._quote_invalidated_ts: dict[str, float] = {}
            self.snapshot: dict[str, dict[str, LegMarketInfo]] = {}
            self.reconciled = mode == "paper"
            self._shutdown_requested = threading.Event()
            self._shutdown_drain_started_ts: float | None = None
            self._shutdown_drain_timeout_secs: float = _GRACEFUL_SHUTDOWN_DRAIN_SECS
            self._stop_node_cb: Any = None
            self._stop_node_triggered: bool = False
            self._slow_poll_lock = threading.Lock()
            self._slow_poll_executor: ThreadPoolExecutor | None = None
            self._slow_poll_inflight: bool = False
            self._slow_poll_stopped: bool = False
            self._pending_slow_result: _SlowPollResult | None = None
            self._last_slow_poll_error: str | None = None
            self._consecutive_slow_poll_failures: int = 0
            self._stale_meta_venues: set[str] = set()
            self._notifier_snap_lock = threading.Lock()
            self._notifier_snapshot_enabled: bool = False
            self._notifier_market_snap: Mapping[str, Mapping[str, Mapping[str, Any]]] = MappingProxyType({})
            self._order_fill_fees_usd: dict[str, Decimal] = {}
            self._order_fee_invalid: set[str] = set()
            self._seen_fill_keys: set[tuple[str, str]] = set()
            self._acct_poll_lock = threading.Lock()
            self._acct_poll_executor: ThreadPoolExecutor | None = None
            self._acct_poll_inflight: bool = False
            self._acct_poll_stopped: bool = False
            self._pending_acct_result: _AccountingPollResult | None = None
            self._last_equity_poll_ts: int = 0
            self._last_funding_reconcile_ts: int = 0
            self._last_equity_errors: dict[str, str] = {}
            self._last_funding_reconcile_errors: dict[str, str] = {}

        def close_accounting_poller(self, *, wait: bool = False) -> None:
            with self._acct_poll_lock:
                self._acct_poll_stopped = True
                self._pending_acct_result = None
                inflight = self._acct_poll_inflight
                executor = self._acct_poll_executor
                self._acct_poll_executor = None
            if executor is not None:
                executor.shutdown(wait=(wait or not inflight), cancel_futures=True)

        def close_slow_poller(self, *, wait: bool = False) -> None:
            with self._slow_poll_lock:
                self._slow_poll_stopped = True
                self._pending_slow_result = None
                inflight = self._slow_poll_inflight
                executor = self._slow_poll_executor
                self._slow_poll_executor = None
            if executor is not None:
                executor.shutdown(wait=(wait or not inflight), cancel_futures=True)
            self.close_accounting_poller(wait=wait)

        def close_external_gateways(self, *, timeout: float = 2.0) -> None:
            for ext in (
                getattr(self, "bitget_quote_feed", None),
                getattr(self, "bitget_gateway", None),
                getattr(self, "gate_quote_feed", None),
                getattr(self, "gate_gateway", None),
            ):
                if ext is not None:
                    try:
                        ext.stop(timeout=timeout)
                    except Exception:
                        pass

        def _can_trade(self) -> bool:
            if self.mode not in ("paper", "live") or not self.reconciled:
                return False
            rec_halted, _ = self.ledger.is_reconcile_halted()
            return not rec_halted

        def _can_book_in_flight_orders(self) -> bool:
            return self.mode in ("paper", "live") and self.reconciled

        def request_graceful_shutdown(
            self,
            *,
            stop_cb: Any = None,
            drain_timeout_secs: float = _GRACEFUL_SHUTDOWN_DRAIN_SECS,
        ) -> None:
            self._stop_node_cb = stop_cb
            self._shutdown_drain_timeout_secs = max(0.0, float(drain_timeout_secs))
            self._shutdown_requested.set()

        def _start_graceful_shutdown_drain(self, now_s: int) -> None:
            if self._shutdown_drain_started_ts is None:
                self._shutdown_drain_started_ts = time.monotonic()
            if self._can_trade():
                self.controller.begin_shutdown(now_s=now_s, live_mids=self.live_mids, live_quotes=self.live_quotes)
            else:
                self.controller._stopping = True

        def _drive_graceful_shutdown(self, now_s: int) -> None:
            if not self._shutdown_requested.is_set() or self._stop_node_triggered:
                return
            self._start_graceful_shutdown_drain(now_s)
            if self._can_trade() and self.ledger.active_positions():
                try:
                    specs = self._specs_from_cache()
                except RuntimeError:
                    specs = {}
                self.controller.reconcile_shutdown_positions(specs=specs, now_s=now_s, live_mids=self.live_mids)
            else:
                specs = {}
            ready, blockers = self.controller.is_shutdown_ready(specs=specs, live_mids=self.live_mids)
            elapsed = time.monotonic() - (self._shutdown_drain_started_ts or time.monotonic())
            reconcile_halted = self.ledger.is_reconcile_halted()[0]
            if ready or (reconcile_halted and not self.controller.has_any_in_flight_orders()):
                self._stop_node_triggered = True
                if self._stop_node_cb is not None:
                    self._stop_node_cb()
                return
            if elapsed >= self._shutdown_drain_timeout_secs:
                if not reconcile_halted:
                    reason = f"shutdown_timeout:{';'.join(blockers[:3])}"[:240]
                    self.ledger.set_halt("HALTED_RECONCILE", reason, now_s)
                    self.ledger.record_event(
                        "graceful_shutdown_timeout",
                        {"blockers": blockers, "elapsed_secs": round(elapsed, 2)},
                        now_s,
                    )
                self._stop_node_triggered = True
                if self._stop_node_cb is not None:
                    self._stop_node_cb()

        def on_stop(self) -> None:
            now_s = int(time.time())
            for timer_name in ("carry_external_drain", "carry_accounting_poll"):
                try:
                    self.clock.cancel_timer(timer_name)
                except Exception:
                    pass
            try:
                self._drain_external_events()
            except Exception:
                pass
            if self._can_trade():
                canceled = self.controller.begin_shutdown(now_s=now_s, live_mids=self.live_mids, live_quotes=self.live_quotes)
            else:
                self.controller._stopping = True
                canceled = []
            self.close_slow_poller(wait=False)
            self.close_accounting_poller(wait=False)
            self.close_external_gateways(timeout=2.0)
            try:
                self.log.info(
                    f"[carry] on_stop canceled_makers={len(canceled)} open_positions={len(self.ledger.active_positions())}"
                )
            except Exception:
                pass

        def on_start(self) -> None:
            if not self.reconciled:
                self._reconcile_on_start()
            bitget_feed = getattr(self, "bitget_quote_feed", None)
            if bitget_feed is not None:
                bitget_feed.start()
            bitget_gw = getattr(self, "bitget_gateway", None)
            if bitget_gw is not None and self._can_trade():
                bitget_gw.start()
            gate_feed = getattr(self, "gate_quote_feed", None)
            if gate_feed is not None:
                gate_feed.start()
            gate_gw = getattr(self, "gate_gateway", None)
            if gate_gw is not None and self._can_trade():
                gate_gw.start()
            if (
                bitget_feed is not None
                or bitget_gw is not None
                or gate_feed is not None
                or gate_gw is not None
            ):
                self.clock.set_timer(
                    "carry_external_drain",
                    timedelta(milliseconds=50),
                    callback=self._drain_external_events,
                )
            self.clock.set_timer(
                "carry_fast_risk",
                timedelta(seconds=self.plan.runtime.fast_risk_poll_secs),
                callback=self._on_fast_risk_timer,
            )
            self.clock.set_timer(
                "carry_basis_sample",
                timedelta(seconds=self.plan.runtime.basis_sample_secs),
                callback=self._on_basis_timer,
            )
            self.clock.set_timer(
                "carry_slow_poll",
                timedelta(seconds=self.plan.runtime.slow_poll_secs),
                callback=self._on_slow_timer,
            )
            if self.mode in ("readonly", "live"):
                acct_iv = min(self.plan.runtime.equity_poll_secs, self.plan.runtime.funding_reconcile_poll_secs)
                self.clock.set_timer(
                    "carry_accounting_poll",
                    timedelta(seconds=acct_iv),
                    callback=self._on_accounting_timer,
                )
                self._trigger_accounting_poll(now_s=int(time.time()), force_equity=True, force_funding=True)
            # Run initial slow discovery immediately so dynamic subscriptions start right away
            self._on_slow_timer(None)

        def _emit_queued_logs(self, source: Any) -> None:
            drain_fn = getattr(source, "drain_logs", None)
            if not callable(drain_fn):
                return
            for level, msg in drain_fn():
                lvl = str(level).upper()
                if lvl == "ERROR":
                    self.log.error(msg)
                elif lvl == "WARNING":
                    self.log.warning(msg)
                else:
                    self.log.info(msg)

        def _drain_external_events(self, _event: Any = None) -> None:
            for quote_feed in (
                getattr(self, "bitget_quote_feed", None),
                getattr(self, "gate_quote_feed", None),
            ):
                if quote_feed is not None:
                    self._emit_queued_logs(quote_feed)
                    for iid, bid, ask, ts_ns in quote_feed.drain_quotes():
                        self._ingest_quote(iid, bid, ask, ts_ns)

            should_poll = False
            now_s_evt = int(time.time())
            for ext_gw in (
                getattr(self, "bitget_gateway", None),
                getattr(self, "gate_gateway", None),
            ):
                if ext_gw is None:
                    continue
                self._emit_queued_logs(ext_gw)
                events = ext_gw.drain_events()
                if events and self._can_book_in_flight_orders():
                    for evt in events:
                        coid = str(evt.client_order_id or "")
                        if not coid:
                            continue
                        if evt.fee_invalid:
                            self.ledger.set_order_fee_and_reconcile_closed(
                                coid,
                                None,
                                maker_fee_bps_by_venue=self.plan.policy.maker_fee_bps_by_venue,
                                taker_fee_bps_by_venue=self.plan.policy.taker_fee_bps_by_venue,
                                ts_s=now_s_evt,
                            )
                            self._order_fee_invalid.add(coid)
                            self._order_fill_fees_usd.pop(coid, None)
                        elif evt.fee_cleared:
                            self.ledger.set_order_fee_and_reconcile_closed(
                                coid,
                                None,
                                maker_fee_bps_by_venue=self.plan.policy.maker_fee_bps_by_venue,
                                taker_fee_bps_by_venue=self.plan.policy.taker_fee_bps_by_venue,
                                ts_s=now_s_evt,
                            )
                            self._order_fill_fees_usd.pop(coid, None)
                        elif evt.fee_usd is not None and coid not in self._order_fee_invalid:
                            fee_val = max(Decimal("0"), evt.fee_usd)
                            self.ledger.set_order_fee_and_reconcile_closed(
                                coid,
                                fee_val,
                                maker_fee_bps_by_venue=self.plan.policy.maker_fee_bps_by_venue,
                                taker_fee_bps_by_venue=self.plan.policy.taker_fee_bps_by_venue,
                                ts_s=now_s_evt,
                            )
                            self._order_fill_fees_usd[coid] = fee_val
                        if evt.cancel_rejected:
                            self.controller.on_cancel_rejected(coid)
                        if self.controller.is_tracked_order(coid):
                            should_poll = True
            if should_poll:
                now_f = time.time()
                now_s = int(now_f)
                self._prune_stale_quotes(now_f)
                self.controller.poll_active_orders(
                    live_mids=self._exec_fresh_mids(now_f),
                    now_s=now_s,
                    live_quotes=self.live_quotes,
                )
                if self._shutdown_requested.is_set():
                    self._drive_graceful_shutdown(now_s)

        def _ingest_quote(self, iid: str, bid: float, ask: float, ts_event_ns: int | None) -> None:
            ts_now = time.time()
            quote_ts = _resolve_quote_event_ts_ns(ts_event_ns, ts_now)
            prev_ts = max(
                self.live_quote_ts.get(iid, -math.inf),
                self._quote_invalidated_ts.get(iid, -math.inf),
            )
            if not (math.isfinite(bid) and math.isfinite(ask)) or bid <= 0.0 or ask <= 0.0 or ask < bid:
                if quote_ts < prev_ts:
                    return
                self._evict_quote(iid)
                self._quote_invalidated_ts[iid] = quote_ts
                return
            stale_s = float(self.plan.runtime.quote_stale_secs)
            if ts_now - quote_ts > stale_s:
                existing_ts = self.live_quote_ts.get(iid)
                if existing_ts is not None and ts_now - existing_ts > stale_s:
                    self.live_quotes.pop(iid, None)
                    self.live_quote_ts.pop(iid, None)
                return
            if quote_ts < prev_ts:
                return
            self._quote_invalidated_ts.pop(iid, None)
            mid = float((Decimal(str(bid)) + Decimal(str(ask))) * Decimal("0.5"))
            self.live_quotes[iid] = (bid, ask)
            self.live_quote_ts[iid] = quote_ts
            self.observed_spreads.observe(iid, bid, ask, quote_ts)
            self.live_mids[iid] = mid
            self.live_mid_ts[iid] = quote_ts
            if self.paper_gateway is not None:
                filled_coids = self.paper_gateway.update_quote(iid, Decimal(str(bid)), Decimal(str(ask)))
                if filled_coids and self._can_book_in_flight_orders():
                    self._prune_stale_quotes(ts_now)
                    self.controller.poll_active_orders(
                        live_mids=self._exec_fresh_mids(ts_now),
                        now_s=int(ts_now),
                        live_quotes=self.live_quotes,
                    )
            if self.recorder is not None:
                self.recorder.record_bbo(
                    instrument_id=iid,
                    bid=bid,
                    ask=ask,
                    mid=mid,
                    now_s=ts_now,
                    event_ts_ns=ts_event_ns,
                )

        def on_quote(self, tick: Any) -> None:
            bid_size = getattr(tick, "bid_size", None)
            ask_size = getattr(tick, "ask_size", None)
            bid_sz = float(bid_size) if bid_size is not None else None
            ask_sz = float(ask_size) if ask_size is not None else None
            bid = 0.0 if (bid_sz is not None and (not math.isfinite(bid_sz) or bid_sz <= 0.0)) else float(tick.bid_price)
            ask = 0.0 if (ask_sz is not None and (not math.isfinite(ask_sz) or ask_sz <= 0.0)) else float(tick.ask_price)
            self._ingest_quote(
                str(tick.instrument_id),
                bid,
                ask,
                getattr(tick, "ts_event", None),
            )

        def _evict_quote(self, iid: str) -> None:
            self._quote_invalidated_ts.pop(iid, None)
            self.live_quotes.pop(iid, None)
            self.live_quote_ts.pop(iid, None)
            self.live_mids.pop(iid, None)
            self.live_mid_ts.pop(iid, None)
            if self.paper_gateway is not None:
                self.paper_gateway.evict_quote(iid)

        def _fresh_mid_max_age_secs(self) -> float:
            return max(float(self.plan.runtime.quote_stale_secs), float(self.plan.runtime.slow_poll_secs) + 15.0)

        def _exec_fresh_mids(self, now_f: float) -> dict[str, float]:
            max_age = self._fresh_mid_max_age_secs()
            return {
                iid: px
                for iid, px in self.live_mids.items()
                if iid in self.live_mid_ts and (now_f - self.live_mid_ts[iid]) <= max_age
            }

        def _prune_stale_quotes(self, now_ts: float) -> list[str]:
            stale_s = float(self.plan.runtime.quote_stale_secs)
            stale_iids = [k for k in list(self.live_quotes) if now_ts - self.live_quote_ts.get(k, 0.0) > stale_s]
            for iid in stale_iids:
                self.live_quotes.pop(iid, None)
                self.live_quote_ts.pop(iid, None)
            return stale_iids

        def _overlay_fresh_quotes(self, now_s: float) -> None:
            stale_s = float(self.plan.runtime.quote_stale_secs)
            self._prune_stale_quotes(now_s)
            self._synthetic_dex_raw_legs.clear()
            dex_prior = float(self.plan.policy.dex_default_spread_bps)
            for sym, vmap in self.snapshot.items():
                for v, leg in list(vmap.items()):
                    iid = leg.instrument_id
                    q = self.live_quotes.get(iid)
                    ts = self.live_quote_ts.get(iid, 0.0)
                    if q is not None and (now_s - ts) <= stale_s:
                        vmap[v] = LegMarketInfo(**{**leg.__dict__, "bid": q[0], "ask": q[1]})
                    else:
                        rest_ts = min(float(now_s), float(leg.fetched_ts)) if leg.fetched_ts > 0 else float(now_s)
                        if (
                            not (math.isfinite(leg.bid) and math.isfinite(leg.ask))
                            or leg.bid <= 0.0
                            or leg.ask <= 0.0
                            or leg.ask < leg.bid
                        ):
                            if rest_ts >= self.live_mid_ts.get(iid, 0.0):
                                prev_inval = self._quote_invalidated_ts.get(iid, 0.0)
                                self._evict_quote(iid)
                                self._quote_invalidated_ts[iid] = max(rest_ts, prev_inval)
                        elif (
                            rest_ts >= self.live_mid_ts.get(iid, 0.0)
                            and rest_ts > self._quote_invalidated_ts.get(iid, 0.0)
                        ):
                            self.live_mids[iid] = leg.mid
                            self.live_mid_ts[iid] = rest_ts
                            if self.paper_gateway is not None:
                                self.paper_gateway.seed_quote(iid, Decimal(str(leg.bid)), Decimal(str(leg.ask)))
                        if dex_prior > 0.0:
                            fused_leg, _ = apply_dex_spread_to_leg(
                                leg,
                                observed_cache=self.observed_spreads,
                                default_spread_bps=dex_prior,
                                now_s=now_s,
                            )
                            if fused_leg is not leg:
                                self._synthetic_dex_raw_legs[(sym, v)] = leg
                                vmap[v] = fused_leg

        def _handle_order_event(self, event: Any) -> None:
            if not self._can_book_in_flight_orders():
                return
            coid = str(getattr(event, "client_order_id", ""))
            now_f = time.time()
            now_s = int(now_f)
            if coid and self.controller.is_tracked_order(coid):
                self._prune_stale_quotes(now_f)
                self.controller.poll_active_orders(
                    live_mids=self._exec_fresh_mids(now_f), now_s=now_s, live_quotes=self.live_quotes
                )
            if self._shutdown_requested.is_set():
                self._drive_graceful_shutdown(now_s)

        def _record_fill_commission(self, event: Any) -> None:
            if not self._can_book_in_flight_orders():
                return
            coid = str(getattr(event, "client_order_id", ""))
            if not coid:
                return
            trade_key = getattr(event, "trade_id", None) or getattr(event, "event_id", None)
            if trade_key is not None:
                dedup_key = (coid, str(trade_key))
                if dedup_key in self._seen_fill_keys:
                    return
                self._seen_fill_keys.add(dedup_key)
            comm_usd = _extract_usd_commission(getattr(event, "commission", None))
            if comm_usd is None:
                self._order_fee_invalid.add(coid)
                self._order_fill_fees_usd.pop(coid, None)
                self.ledger.set_order_fee_usd(coid, None)
                return
            if coid in self._order_fee_invalid:
                return
            new_total = self._order_fill_fees_usd.get(coid, Decimal("0")) + comm_usd
            self._order_fill_fees_usd[coid] = new_total
            self.ledger.set_order_fee_usd(coid, new_total)

        def on_order_filled(self, event: Any) -> None:
            self._record_fill_commission(event)
            self._handle_order_event(event)

        def on_order_canceled(self, event: Any) -> None:
            self._handle_order_event(event)

        def on_order_expired(self, event: Any) -> None:
            self._handle_order_event(event)

        def on_order_rejected(self, event: Any) -> None:
            self._handle_order_event(event)

        def on_order_denied(self, event: Any) -> None:
            self._handle_order_event(event)

        def on_order_cancel_rejected(self, event: Any) -> None:
            coid = str(getattr(event, "client_order_id", ""))
            if coid:
                self.controller.on_cancel_rejected(coid)
            self._handle_order_event(event)

        def _reconcile_on_start(self) -> None:
            now_s = int(time.time())
            if getattr(self, "mode", None) == "live":
                for gw_attr, label_pfx, preflight_exc_cls in (
                    ("bitget_gateway", "bitget", BitgetPreflightError),
                    ("gate_gateway", "gate", GatePreflightError),
                ):
                    ext_gw = getattr(self, gw_attr, None)
                    if ext_gw is None:
                        continue
                    try:
                        ext_gw.preflight_check()
                    except preflight_exc_cls as exc:
                        reason = f"{label_pfx}_preflight_failed:{exc}"[:240]
                        self.ledger.set_halt("HALTED_RECONCILE", reason, now_s)
                        self.reconciled = False
                        self.log.error(f"[carry] HALTED_RECONCILE: {reason}")
                        return
                    except Exception as exc:
                        reason = f"{label_pfx}_preflight_failed:{type(exc).__name__}"[:240]
                        self.ledger.set_halt("HALTED_RECONCILE", reason, now_s)
                        self.reconciled = False
                        self.log.error(f"[carry] HALTED_RECONCILE: {reason}")
                        return
                if "BINANCE" in self.plan.venues:
                    verify_bn_fn = getattr(self.account_reader, "verify_binance_can_trade", None)
                    if callable(verify_bn_fn):
                        try:
                            verify_bn_fn()
                        except StartupSnapshotError as exc:
                            reason = f"binance_preflight_failed:{exc}"[:240]
                            self.ledger.set_halt("HALTED_RECONCILE", reason, now_s)
                            self.reconciled = False
                            self.log.error(f"[carry] HALTED_RECONCILE: {reason}")
                            return
                        except Exception as exc:
                            reason = f"binance_preflight_failed:{type(exc).__name__}"[:240]
                            self.ledger.set_halt("HALTED_RECONCILE", reason, now_s)
                            self.reconciled = False
                            self.log.error(f"[carry] HALTED_RECONCILE: {reason}")
                            return
            okx_multipliers: dict[str, Decimal] = {}
            try:
                for inst in self.cache.instruments():
                    iid = str(inst.id)
                    if iid.endswith(".OKX"):
                        mult = Decimal(str(getattr(inst, "multiplier", 1)))
                        if mult > 0:
                            okx_multipliers[iid] = mult
            except Exception:
                pass
            gate_multipliers: dict[str, Decimal] = {}
            gate_gw = getattr(self, "gate_gateway", None)
            if gate_gw is not None:
                try:
                    for k, v in gate_gw.contract_multipliers.items():
                        if isinstance(v, Decimal) and v > 0:
                            gate_multipliers[k] = v
                except Exception:
                    pass
            feed = getattr(self, "feed", None)
            gate_specs_fn = getattr(feed, "gate_instrument_specs", None)
            if callable(gate_specs_fn):
                try:
                    for iid, spec in (gate_specs_fn() or {}).items():
                        if spec.contract_multiplier > 0:
                            gate_multipliers[iid] = spec.contract_multiplier
                except Exception:
                    pass
            try:
                snap_kwargs: dict[str, Any] = {"okx_multipliers": okx_multipliers}
                if gate_multipliers:
                    snap_kwargs["gate_multipliers"] = gate_multipliers
                snap = self.account_reader.fetch_startup_snapshot(
                    self.plan.venues, **snap_kwargs
                )
            except StartupSnapshotError as exc:
                reason = f"startup_snapshot_failed:{exc}"[:240]
                self.ledger.set_halt("HALTED_RECONCILE", reason, now_s)
                self.reconciled = False
                self.log.error(f"[carry] HALTED_RECONCILE: {reason}")
                return
            except Exception as exc:
                reason = f"startup_snapshot_failed:{type(exc).__name__}"[:240]
                self.ledger.set_halt("HALTED_RECONCILE", reason, now_s)
                self.reconciled = False
                self.log.error(f"[carry] HALTED_RECONCILE: {reason}")
                return

            res = self.ledger.reconcile_startup(
                venue_positions=snap.positions,
                venue_open_orders=snap.open_orders,
                tolerance_pct=self.plan.risk.reconcile_tolerance_pct,
                max_qty_mismatch_pct=self.plan.risk.max_qty_mismatch_pct,
                max_unhedged_usd=self.plan.risk.max_unhedged_usd,
                basis_stop_via_closing=self.plan.risk.basis_stop_via_closing,
                ts_s=now_s,
            )
            rec_halted, _ = self.ledger.is_reconcile_halted()
            self.reconciled = res.ok and not rec_halted
            if not self.reconciled:
                self.log.error(f"[carry] HALTED_RECONCILE: {res.discrepancies}")

        def _specs_from_cache(self) -> dict[str, InstrumentSpec]:
            feed = getattr(self, "feed", None)
            stale_venues: set[str] = set(getattr(self, "_stale_meta_venues", ()))
            stale_fn = getattr(feed, "stale_metadata_venues", None)
            if callable(stale_fn):
                try:
                    stale_venues.update((stale_fn() or {}).keys())
                except Exception:
                    pass
            specs: dict[str, InstrumentSpec] = {}
            for inst in self.cache.instruments():
                iid = str(inst.id)
                venue = str(inst.id.venue)
                norm_v = "HL" if venue == "HYPERLIQUID" else venue
                spec = InstrumentSpec(
                    instrument_id=iid,
                    venue=norm_v,
                    size_increment=Decimal(str(inst.size_increment)),
                    contract_multiplier=Decimal(str(getattr(inst, "multiplier", 1))),
                    min_quantity=Decimal(str(getattr(inst, "min_quantity", 0) or 0)),
                    min_notional_usd=_extract_money_decimal(getattr(inst, "min_notional", None)),
                    price_increment=Decimal(str(inst.price_increment)),
                    close_only=(norm_v in stale_venues),
                )
                specs[iid] = spec
                if self.paper_gateway is not None and iid in self.live_mids:
                    self.paper_gateway.register_spec(spec, Decimal(str(self.live_mids[iid])))
            gate_gw = getattr(self, "gate_gateway", None)
            for spec_getter in ("bitget_instrument_specs", "gate_instrument_specs"):
                fn = getattr(feed, spec_getter, None)
                if callable(fn):
                    extra_specs = fn()
                    if extra_specs:
                        for iid, spec in extra_specs.items():
                            specs[iid] = spec
                            if self.paper_gateway is not None:
                                mid_dec = Decimal(str(self.live_mids[iid])) if iid in self.live_mids else None
                                self.paper_gateway.register_spec(spec, mid_dec)
                        if spec_getter == "gate_instrument_specs" and gate_gw is not None:
                            gate_gw.update_contract_multipliers(
                                {iid: spec.contract_multiplier for iid, spec in extra_specs.items()}
                            )
            return specs

        def _on_fast_risk_timer(self, _event: Any) -> None:
            now_f = time.time()
            now_s = int(now_f)
            if self._shutdown_requested.is_set() and self._shutdown_drain_started_ts is None:
                self._start_graceful_shutdown_drain(now_s)
            self._prune_stale_quotes(now_f)
            fresh_mids = self._exec_fresh_mids(now_f)
            if self._can_book_in_flight_orders():
                self.controller.poll_active_orders(
                    live_mids=fresh_mids, now_s=now_s, live_quotes=self.live_quotes
                )
            active = self.ledger.active_positions()
            daily_pnl, streak = self.ledger.daily_stats(now_s)
            dec = self.fast_risk.evaluate(
                positions=active,
                live_mids=fresh_mids,
                daily_realized_pnl_usd=daily_pnl,
                consecutive_unhedged=streak,
                now_s=now_s,
                live_quotes=self.live_quotes,
            )
            if dec.halt_system and dec.halt_reason:
                if not self.ledger.is_kill_halted()[0]:
                    self.ledger.set_halt("HALTED_KILL", dec.halt_reason, now_s)
            if self._can_trade() and dec.close_positions:
                specs = self._specs_from_cache()
                for pid, reason in dec.close_positions:
                    if str(active[pid]["iid_long"]) in specs and str(active[pid]["iid_short"]) in specs:
                        self.controller.emergency_close_position(
                            pid, specs=specs, reason=reason, now_s=now_s, live_mids=fresh_mids
                        )
            if not self._shutdown_requested.is_set() and not self.controller.is_stopping:
                self._consume_pending_slow_snapshot()
                self._consume_pending_accounting_result()
            if self._can_trade():
                halted_now, _ = self.ledger.is_halted()
                if not halted_now and not self._shutdown_requested.is_set() and not self.controller.is_stopping:
                    specs_now = self._specs_from_cache()
                    fresh_mids_now = self._exec_fresh_mids(time.time())
                    active_now = self.ledger.active_positions()
                    for pid, reason in dec.soft_close_positions:
                        if pid in active_now and str(active_now[pid]["iid_long"]) in specs_now and str(active_now[pid]["iid_short"]) in specs_now:
                            self.controller.start_sliced_close(
                                pid, specs=specs_now, quotes=self.live_quotes, mids=fresh_mids_now, reason=reason, now_s=now_s
                            )
                    self._evaluate_basis_harvest_exits(
                        specs=specs_now,
                        fresh_mids=fresh_mids_now,
                        now_s=now_s,
                    )
                    self.controller.advance_pending_slices(
                        specs=specs_now,
                        quotes=self.live_quotes,
                        mids=fresh_mids_now,
                        now_s=now_s,
                        snapshot=self.snapshot or None,
                    )
            if self._shutdown_requested.is_set():
                self._drive_graceful_shutdown(now_s)

        def _on_basis_timer(self, _event: Any) -> None:
            now_f = time.time()
            now_s = int(now_f)
            max_age = self._fresh_mid_max_age_secs()
            active = self.ledger.active_positions()
            specs = self._specs_from_cache() if active else {}
            for pid, pos in active.items():
                iid_l = str(pos["iid_long"])
                iid_s = str(pos["iid_short"])
                ml = self.live_mids.get(iid_l)
                ms = self.live_mids.get(iid_s)
                ts_l = self.live_mid_ts.get(iid_l)
                ts_s = self.live_mid_ts.get(iid_s)
                fresh = (
                    ml is not None
                    and ms is not None
                    and ml > 0
                    and ms > 0
                    and ts_l is not None
                    and ts_s is not None
                    and (now_f - ts_l) <= max_age
                    and (now_f - ts_s) <= max_age
                )
                b_now = ((ms - ml) / (0.5 * (ml + ms)) * 1e4) if fresh else None
                sample_ts = int(min(ts_l, ts_s)) if fresh and ts_l is not None and ts_s is not None else None
                hit, _ = self.basis_tracker.observe(
                    position_id=pid,
                    entry_basis_bps=float(pos["entry_basis_bps"]),
                    basis_now_bps=b_now,
                    now_s=now_s,
                    sample_ts=sample_ts,
                )
                if hit and self._can_trade():
                    if iid_l in specs and iid_s in specs:
                        reason = f"basis_stop_{self.plan.risk.basis_persist_mins}m"
                        if self.plan.risk.basis_stop_via_closing:
                            halted_now, _ = self.ledger.is_halted()
                            if not halted_now and not self._shutdown_requested.is_set() and not self.controller.is_stopping:
                                self._prune_stale_quotes(time.time())
                                self.controller.start_sliced_close(
                                    pid, specs=specs, quotes=self.live_quotes, mids=self._exec_fresh_mids(now_f), reason=reason, now_s=now_s
                                )
                        else:
                            self.controller.emergency_close_position(
                                pid, specs=specs, reason=reason, now_s=now_s, live_mids=self._exec_fresh_mids(now_f)
                            )

        def _is_basis_harvest_bounced(
            self,
            *,
            pos: Mapping[str, Any],
            entry_exec_basis: float,
            bbo_l: tuple[float, float],
            bbo_s: tuple[float, float],
            ll: LegMarketInfo | None,
            ls: LegMarketInfo | None,
            now_s: int,
        ) -> bool:
            rt_fee = self.plan.policy.fee_pair_rt_bps(str(pos["long_venue"]), str(pos["short_venue"]))
            net_gain = compute_basis_harvest_net_gain_bps(
                entry_exec_basis_bps=entry_exec_basis,
                long_bbo=bbo_l,
                short_bbo=bbo_s,
                rt_fee_bps=rt_fee,
            )
            if net_gain is None:
                return True
            if net_gain < float(self.plan.policy.basis_harvest_min_net_bps):
                return True
            if self.plan.policy.basis_harvest_horizon_h > Decimal("0") and ll is not None and ls is not None:
                _, h_rsn = should_exit_basis_harvest(
                    entry_exec_basis_bps=entry_exec_basis,
                    leg_l=ll,
                    leg_s=ls,
                    policy=self.plan.policy,
                    now_s=now_s,
                    long_bbo=bbo_l,
                    short_bbo=bbo_s,
                    rt_fee_bps=rt_fee,
                )
                if h_rsn == "carry_opportunity_exceeds_harvest":
                    return True
            return False

        def _evaluate_basis_harvest_exits(
            self,
            *,
            specs: Mapping[str, InstrumentSpec],
            fresh_mids: Mapping[str, float],
            now_s: int,
            allow_open_trigger: bool = True,
        ) -> None:
            if self.plan.policy.basis_harvest_min_net_bps <= Decimal("0"):
                return
            max_slow_age_s = max(2 * self.plan.runtime.slow_poll_secs, 180)
            for pid, pos in sorted(self.ledger.active_positions().items()):
                iid_l = str(pos["iid_long"])
                iid_s = str(pos["iid_short"])
                if iid_l not in specs or iid_s not in specs:
                    continue
                bbo_l = self.live_quotes.get(iid_l)
                bbo_s = self.live_quotes.get(iid_s)
                status = str(pos["status"])
                close_reason = str(pos.get("close_reason") or "").strip().lower()
                if status == "CLOSING" and close_reason == "basis_harvest":
                    if bbo_l is None or bbo_s is None:
                        res = self.controller.abort_basis_harvest_close(
                            pid,
                            specs=specs,
                            live_mids=fresh_mids,
                            live_quotes=self.live_quotes,
                            now_s=now_s,
                            abort_reason="basis_harvest_missing_bbo",
                        )
                        if res == "reverted":
                            self._exit_defer_target_ts.pop(pid, None)
                            self._exit_defer_loaded.discard(pid)
                        continue
                    vmap = self.snapshot.get(str(pos["symbol"]), {})
                    raw_l = vmap.get(str(pos["long_venue"]))
                    raw_s = vmap.get(str(pos["short_venue"]))
                    ll = raw_l if (raw_l is not None and (raw_l.fetched_ts <= 0 or (now_s - raw_l.fetched_ts) <= max_slow_age_s)) else None
                    ls = raw_s if (raw_s is not None and (raw_s.fetched_ts <= 0 or (now_s - raw_s.fetched_ts) <= max_slow_age_s)) else None
                    entry_exec_basis = self.ledger.compute_position_entry_exec_basis_bps(pid)
                    if entry_exec_basis is None or self._is_basis_harvest_bounced(
                        pos=pos,
                        entry_exec_basis=entry_exec_basis,
                        bbo_l=bbo_l,
                        bbo_s=bbo_s,
                        ll=ll,
                        ls=ls,
                        now_s=now_s,
                    ):
                        res = self.controller.abort_basis_harvest_close(
                            pid,
                            specs=specs,
                            live_mids=fresh_mids,
                            live_quotes=self.live_quotes,
                            now_s=now_s,
                            abort_reason="basis_harvest_bounce",
                        )
                        if res == "reverted":
                            self._exit_defer_target_ts.pop(pid, None)
                            self._exit_defer_loaded.discard(pid)
                elif allow_open_trigger and status == "OPEN":
                    if bbo_l is None or bbo_s is None:
                        self.harvest_debouncer.reset_confirm(pid)
                        continue
                    vmap = self.snapshot.get(str(pos["symbol"]), {})
                    raw_l = vmap.get(str(pos["long_venue"]))
                    raw_s = vmap.get(str(pos["short_venue"]))
                    ll = raw_l if (raw_l is not None and (raw_l.fetched_ts <= 0 or (now_s - raw_l.fetched_ts) <= max_slow_age_s)) else None
                    ls = raw_s if (raw_s is not None and (raw_s.fetched_ts <= 0 or (now_s - raw_s.fetched_ts) <= max_slow_age_s)) else None
                    entry_exec_basis = self.ledger.compute_position_entry_exec_basis_bps(pid)
                    if entry_exec_basis is None:
                        self.harvest_debouncer.reset_confirm(pid)
                        continue
                    if Decimal(str(pos["long_base_qty"])) <= Decimal("0") or Decimal(str(pos["short_base_qty"])) <= Decimal("0"):
                        self.harvest_debouncer.reset_confirm(pid)
                        continue
                    if pid not in self._exit_defer_loaded:
                        self._exit_defer_loaded.add(pid)
                        persisted_pin = self.ledger.get_exit_defer_target_ts(pid)
                        if persisted_pin is not None:
                            self._exit_defer_target_ts[pid] = persisted_pin
                    rt_fee = self.plan.policy.fee_pair_rt_bps(str(pos["long_venue"]), str(pos["short_venue"]))
                    do_h, h_rsn = should_exit_basis_harvest(
                        entry_exec_basis_bps=entry_exec_basis,
                        leg_l=ll,
                        leg_s=ls,
                        policy=self.plan.policy,
                        now_s=now_s,
                        long_bbo=bbo_l,
                        short_bbo=bbo_s,
                        rt_fee_bps=rt_fee,
                        pinned_defer_ts=self._exit_defer_target_ts.get(pid),
                    )
                    if (
                        h_rsn == "defer_collect_cex_settlement"
                        and pid not in self._exit_defer_target_ts
                        and ll is not None
                        and ls is not None
                    ):
                        defer_ts = select_cex_exit_defer_ts(ll, ls, self.plan.policy, now_s)
                        if defer_ts is not None:
                            self._exit_defer_target_ts[pid] = defer_ts
                            self.ledger.record_exit_defer_target(pid, target_ts=defer_ts, ts_s=now_s)
                    if do_h:
                        confirmed, _ = self.harvest_debouncer.observe(
                            position_id=pid,
                            eligible=True,
                            now_s=now_s,
                        )
                        if confirmed:
                            self.controller.start_sliced_close(
                                pid,
                                specs=specs,
                                quotes=self.live_quotes,
                                mids=fresh_mids,
                                reason="basis_harvest",
                                now_s=now_s,
                                snapshot=self.snapshot or None,
                            )
                            self._exit_defer_target_ts.pop(pid, None)
                            self._exit_defer_loaded.discard(pid)
                    else:
                        self.harvest_debouncer.reset_confirm(pid)

        def _trigger_slow_poll(
            self,
            *,
            now_s: int,
            priority_symbols: frozenset[str],
            watch_instrument_ids: frozenset[str] = frozenset(),
        ) -> bool:
            with self._slow_poll_lock:
                if self._slow_poll_stopped or self._slow_poll_inflight:
                    return False
                if self._slow_poll_executor is None:
                    self._slow_poll_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="carry-slow-poll")
                self._slow_poll_inflight = True
                executor = self._slow_poll_executor
                feed = self.feed
                min_vol = float(self.plan.policy.min_24h_vol_usd)

            def _worker() -> None:
                result: _SlowPollResult | None = None
                try:
                    poll_kwargs: dict[str, Any] = {
                        "now_s": now_s,
                        "priority_symbols": set(priority_symbols),
                        "min_24h_vol_usd": min_vol,
                    }
                    if isinstance(feed, PublicCarryFeed) and watch_instrument_ids:
                        poll_kwargs["watch_instrument_ids"] = set(watch_instrument_ids)
                    raw = feed.poll_snapshot(**poll_kwargs)
                    frozen = MappingProxyType({sym: MappingProxyType(dict(vmap)) for sym, vmap in raw.items()})
                    partial = tuple(sorted(getattr(feed, "last_venue_errors", {}).items()))
                    result = _SlowPollResult(poll_ts_s=now_s, snapshot=frozen, partial_errors=partial)
                except Exception as exc:
                    result = _SlowPollResult(poll_ts_s=now_s, snapshot=None, error=f"{type(exc).__name__}: {exc}")
                finally:
                    with self._slow_poll_lock:
                        self._slow_poll_inflight = False
                        if not self._slow_poll_stopped and result is not None:
                            self._pending_slow_result = result

            try:
                executor.submit(_worker)
            except Exception as exc:
                with self._slow_poll_lock:
                    self._slow_poll_inflight = False
                try:
                    self.log.warning(f"[carry] slow poll dispatch failed: {exc}")
                except Exception:
                    pass
                return False
            return True

        def enable_notifier_snapshots(self, enabled: bool = True) -> None:
            self._notifier_snapshot_enabled = bool(enabled)
            if not enabled:
                with self._notifier_snap_lock:
                    self._notifier_market_snap = MappingProxyType({})

        def notifier_market_snapshot(self) -> Mapping[str, Mapping[str, Mapping[str, Any]]]:
            with self._notifier_snap_lock:
                return self._notifier_market_snap

        def _record_notifier_event_safe(self, kind: str, payload: dict[str, Any], ts_s: int) -> None:
            try:
                self.ledger.record_event(kind, payload, ts_s)
            except Exception:
                pass

        def _consume_pending_slow_snapshot(self) -> bool:
            with self._slow_poll_lock:
                res = self._pending_slow_result
                self._pending_slow_result = None
            if res is None:
                return False
            if res.error is not None:
                self._last_slow_poll_error = res.error
                self._consecutive_slow_poll_failures += 1
                self.log.warning(f"[carry] slow poll failed: {res.error}")
                self._record_notifier_event_safe(
                    "slow_poll_failed",
                    {"consecutive_failures": self._consecutive_slow_poll_failures, "error": str(res.error)[:240]},
                    int(time.time()),
                )
                return False
            if res.snapshot is None:
                return False
            now_s = int(time.time())
            max_slow_age_s = max(2 * self.plan.runtime.slow_poll_secs, 180)
            if res.poll_ts_s <= 0 or (now_s - res.poll_ts_s) > max_slow_age_s:
                age_s = now_s - res.poll_ts_s
                self._last_slow_poll_error = f"stale_slow_snapshot:age={age_s}s"
                self._consecutive_slow_poll_failures += 1
                self.log.warning(f"[carry] discarding stale slow poll snapshot: age={age_s}s > {max_slow_age_s}s")
                self._record_notifier_event_safe(
                    "slow_poll_failed",
                    {
                        "consecutive_failures": self._consecutive_slow_poll_failures,
                        "error": f"stale_slow_snapshot:age={age_s}s",
                    },
                    now_s,
                )
                return False
            self._consecutive_slow_poll_failures = 0
            stale_fn = getattr(self.feed, "stale_metadata_venues", None)
            if callable(stale_fn):
                try:
                    stale_venues = stale_fn() or {}
                except Exception:
                    stale_venues = {}
                for venue, reason in sorted(stale_venues.items()):
                    if venue not in self._stale_meta_venues:
                        self._stale_meta_venues.add(venue)
                        self._record_notifier_event_safe(
                            "venue_metadata_stale",
                            {"venue": venue, "reason": str(reason)[:240], "entry_paused": True},
                            now_s,
                        )
                self._stale_meta_venues &= set(stale_venues)
            if res.partial_errors:
                summary = "; ".join(f"{v}={err}" for v, err in res.partial_errors)
                self._last_slow_poll_error = f"partial_venue_failures:{summary}"
                self.log.warning(f"[carry] slow poll partial venue failures: {summary}")
            else:
                self._last_slow_poll_error = None
            self._apply_slow_snapshot(res.snapshot, poll_ts_s=res.poll_ts_s)
            return True

        def _record_active_funding_settlements(
            self,
            active: Mapping[str, Mapping[str, Any]],
            now_s: int,
        ) -> int:
            if not self._can_book_in_flight_orders():
                return 0
            recent_fn = getattr(self.feed, "recent_settlements", None)
            if not callable(recent_fn):
                return 0
            recent_window_s = max(48 * 3600, 4 * int(self.plan.runtime.slow_poll_secs))
            positions_to_check = dict(self.ledger.recently_closed_positions(since_ts=now_s - recent_window_s))
            positions_to_check.update(active)
            booked = 0
            for pid, pos in sorted(positions_to_check.items()):
                status = str(pos["status"])
                if status not in ("OPENING", "OPEN", "CLOSING", "CLOSED"):
                    continue
                sym = str(pos["symbol"])
                opened_ts = int(pos["opened_ts"])
                if status == "CLOSED":
                    closed_ts_raw = pos.get("closed_ts")
                    if closed_ts_raw is None:
                        continue
                    max_settle_ts = min(now_s, int(closed_ts_raw))
                else:
                    max_settle_ts = now_s
                if max_settle_ts <= opened_ts:
                    continue
                legs = (
                    ("LONG", str(pos["long_venue"]), str(pos["iid_long"]), float(pos["entry_l"])),
                    ("SHORT", str(pos["short_venue"]), str(pos["iid_short"]), float(pos["entry_s"])),
                )
                for side, venue, iid, entry_px in legs:
                    snap_leg = self.snapshot.get(sym, {}).get(venue)
                    mark_px = float(snap_leg.mark_price) if (snap_leg is not None and snap_leg.mark_price > 0) else 0.0
                    if mark_px <= 0.0:
                        mark_px = float(self.live_mids.get(iid) or 0.0)
                    if mark_px <= 0.0:
                        mark_px = float(entry_px or 0.0)
                    if mark_px <= 0.0:
                        continue
                    for settle_ts, rate_bps in recent_fn(venue, sym):
                        s_ts = int(settle_ts)
                        if not (opened_ts < s_ts <= max_settle_ts):
                            continue
                        qty = self.ledger.leg_base_qty_at_ts(pid, side=side, at_ts=s_ts)
                        if qty <= Decimal("0"):
                            continue
                        inserted = self.ledger.record_funding_settlement(
                            position_id=pid,
                            symbol=sym,
                            venue=venue,
                            side=side,
                            settle_ts=s_ts,
                            rate_bps=float(rate_bps),
                            base_qty=qty,
                            mark_price=mark_px,
                            source=f"{venue.lower()}_public_history",
                            recorded_ts=now_s,
                        )
                        if inserted:
                            booked += 1
            return booked

        def _apply_slow_snapshot(
            self,
            frozen_snapshot: Mapping[str, Mapping[str, LegMarketInfo]],
            *,
            poll_ts_s: int | None = None,
        ) -> None:
            now_s = int(time.time())
            max_slow_age_s = max(2 * self.plan.runtime.slow_poll_secs, 180)
            if poll_ts_s is not None and (poll_ts_s <= 0 or (now_s - poll_ts_s) > max_slow_age_s):
                return
            active = self.ledger.active_positions()
            open_syms = {str(p["symbol"]) for p in active.values()}
            self.snapshot = {sym: dict(vmap) for sym, vmap in frozen_snapshot.items()}

            # Overlay only fresh WS BBO quotes onto slow snapshot; stale quotes are evicted to REST
            self._overlay_fresh_quotes(time.time())
            gate_gw = getattr(self, "gate_gateway", None)
            gate_specs_fn = getattr(getattr(self, "feed", None), "gate_instrument_specs", None)
            if gate_gw is not None and callable(gate_specs_fn):
                gate_specs = gate_specs_fn()
                if gate_specs:
                    gate_gw.update_contract_multipliers(
                        {iid: spec.contract_multiplier for iid, spec in gate_specs.items()}
                    )
            self.controller.set_latest_snapshot(self.snapshot or None)
            if self._notifier_snapshot_enabled:
                notifier_snap = MappingProxyType(
                    {
                        sym: MappingProxyType(
                            {
                                v: MappingProxyType(
                                    {
                                        "bid": leg.bid,
                                        "ask": leg.ask,
                                        "mid": leg.mid,
                                        "mark_price": leg.mark_price,
                                        "r8_bps_h": leg.r8_bps_h,
                                        "r24_bps_h": leg.r24_bps_h,
                                        "current_rate_bps_h": leg.current_rate_bps_h,
                                        "predicted_rate_bps_h": leg.predicted_rate_bps_h,
                                        "premium_bps": leg.premium_bps,
                                        "fetched_ts": leg.fetched_ts,
                                    }
                                )
                                for v, leg in vmap.items()
                            }
                        )
                        for sym, vmap in self.snapshot.items()
                    }
                )
                with self._notifier_snap_lock:
                    self._notifier_market_snap = notifier_snap
            self._record_active_funding_settlements(active, now_s)

            entry_snapshot = {
                sym: {
                    v: leg
                    for v, leg in vmap.items()
                    if leg.fetched_ts <= 0 or (now_s - leg.fetched_ts) <= max_slow_age_s
                }
                for sym, vmap in self.snapshot.items()
            }
            self.price_window_tracker.observe_snapshot(entry_snapshot, now_s=now_s)

            venue_used: dict[str, Decimal] = {}
            for pos in active.values():
                lv, sv = str(pos["long_venue"]), str(pos["short_venue"])
                venue_used[lv] = venue_used.get(lv, Decimal("0")) + self.plan.risk.leg_notional_usd
                venue_used[sv] = venue_used.get(sv, Decimal("0")) + self.plan.risk.leg_notional_usd

            cooldown_syms = self.ledger.stop_loss_cooldown_symbols(
                now_s=now_s,
                cooldown_hours=self.plan.risk.stop_loss_cooldown_hours,
                margin_guard_cooldown_hours=self.plan.risk.margin_guard_cooldown_hours,
                basis_harvest_cooldown_mins=self.plan.policy.basis_harvest_reentry_cooldown_mins,
            )
            base_excl = set(self.plan.excluded_symbols)
            skip_reasons: dict[str, int] = {}
            strict_cands = evaluate_entry_candidates(
                entry_snapshot,
                open_symbols=open_syms,
                venue_notional_used=venue_used,
                excluded_symbols=base_excl | cooldown_syms,
                policy=self.plan.policy,
                risk=self.plan.risk,
                now_s=now_s,
                respect_capacity=False,
                skip_reasons_out=skip_reasons,
                price_window_tracker=self.price_window_tracker,
            )
            watch_cands = evaluate_watch_candidates(
                self.snapshot,
                strict_candidates=strict_cands,
                open_symbols=open_syms,
                excluded_symbols=base_excl,
                policy=self.plan.policy,
                top_k=self.plan.runtime.watch_top_k,
                min_watch_carry_bps_h=float(self.plan.runtime.watch_fill_min_carry_bps_h),
            )

            open_iids = {str(p["iid_long"]) for p in active.values()} | {str(p["iid_short"]) for p in active.values()}
            to_sub, to_unsub = self.subs.reconcile(open_instrument_ids=open_iids, ranked_candidates=watch_cands, now_s=now_s)
            bitget_feed = getattr(self, "bitget_quote_feed", None)
            gate_feed = getattr(self, "gate_quote_feed", None)
            for iid in to_sub:
                if iid.endswith(".BITGET"):
                    if bitget_feed is not None:
                        try:
                            bitget_feed.subscribe(iid)
                        except Exception:
                            pass
                    continue
                if iid.endswith(".GATE"):
                    if gate_feed is not None:
                        try:
                            gate_feed.subscribe(iid)
                        except Exception:
                            pass
                    continue
                try:
                    self.subscribe_quotes(InstrumentId.from_str(iid))
                except Exception:
                    pass
            for iid in to_unsub:
                self._evict_quote(iid)
                if iid.endswith(".BITGET"):
                    if bitget_feed is not None:
                        try:
                            bitget_feed.unsubscribe(iid)
                        except Exception:
                            pass
                    continue
                if iid.endswith(".GATE"):
                    if gate_feed is not None:
                        try:
                            gate_feed.unsubscribe(iid)
                        except Exception:
                            pass
                    continue
                try:
                    self.unsubscribe_quotes(InstrumentId.from_str(iid))
                except Exception:
                    pass

            if self.recorder is not None:
                rec_snapshot: Mapping[str, Mapping[str, LegMarketInfo]] = self.snapshot
                if self._synthetic_dex_raw_legs:
                    raw_syms = {sym for sym, _ in self._synthetic_dex_raw_legs}
                    mutable_rec = {
                        sym: (dict(vmap) if sym in raw_syms else vmap)
                        for sym, vmap in self.snapshot.items()
                    }
                    for (sym, v), raw_leg in self._synthetic_dex_raw_legs.items():
                        if sym in mutable_rec and v in mutable_rec[sym]:
                            mutable_rec[sym][v] = raw_leg
                    rec_snapshot = mutable_rec
                self.recorder.record_slow_snapshot(
                    ts_s=now_s,
                    snapshot=rec_snapshot,
                    candidates=strict_cands,
                    active_count=len(active),
                    subscribed_count=len(self.subs.active_instruments),
                )

            oi_skips = {
                k: skip_reasons[k]
                for k in ("dex_oi_cap", "dex_oi_cap_unavailable", "oi_missing", "low_oi")
                if skip_reasons.get(k)
            }
            pred_skips = {
                k: skip_reasons[k]
                for k in ("predicted_rate_missing", "low_predicted_carry")
                if skip_reasons.get(k)
            }
            guard_skips = {
                k: skip_reasons[k]
                for k in (
                    "live_rate_missing",
                    "low_live_carry",
                    "extreme_leg_funding",
                    "price_range_exceeded",
                    "price_range_warmup",
                )
                if skip_reasons.get(k)
            }
            oi_suffix = f" oi_skip=({','.join(f'{k}:{v}' for k, v in oi_skips.items())})" if oi_skips else ""
            pred_suffix = f" pred_skip=({','.join(f'{k}:{v}' for k, v in pred_skips.items())})" if pred_skips else ""
            edge_cnt = skip_reasons.get("low_edge_cost_ratio", 0)
            edge_suffix = f" edge_skip={edge_cnt}" if edge_cnt else ""
            guard_suffix = f" guard_skip=({','.join(f'{k}:{v}' for k, v in guard_skips.items())})" if guard_skips else ""
            self.log.info(
                f"[carry] active={len(active)} strict={len(strict_cands)} watch={len(watch_cands)} sub={len(self.subs.active_instruments)} (+{len(to_sub)}/-{len(to_unsub)}){oi_suffix}{pred_suffix}{edge_suffix}{guard_suffix}"
            )
            if not self._can_trade():
                return
            halted, _ = self.ledger.is_halted()
            if halted or self._shutdown_requested.is_set() or self.controller.is_stopping:
                return

            active_pids = set(active)
            self.inversion_tracker.prune(active_pids)
            self.harvest_debouncer.prune(active_pids)
            for stale_pid in list(self._exit_defer_target_ts):
                if stale_pid not in active_pids:
                    self._exit_defer_target_ts.pop(stale_pid, None)
            self._exit_defer_loaded &= active_pids
            specs = self._specs_from_cache()
            exec_mids = self._exec_fresh_mids(time.time())
            # Check carry_inversion (bypasses min_hold_h) then normal carry_decay exits
            for pid, pos in list(active.items()):
                vmap = self.snapshot.get(str(pos["symbol"]), {})
                ll, ls = vmap.get(str(pos["long_venue"])), vmap.get(str(pos["short_venue"]))
                if ll and ls and str(pos["iid_long"]) in specs and str(pos["iid_short"]) in specs:
                    inv_hit, _ = self.inversion_tracker.observe_legs(
                        position_id=pid,
                        leg_l=ll,
                        leg_s=ls,
                        now_s=now_s,
                        max_slow_age_s=max_slow_age_s,
                    )
                    if inv_hit:
                        self.controller.start_sliced_close(
                            pid,
                            specs=specs,
                            quotes=self.live_quotes,
                            mids=exec_mids,
                            reason=f"carry_inversion_{self.plan.risk.carry_inversion_persist_mins}m",
                            now_s=now_s,
                        )
                        self._exit_defer_target_ts.pop(pid, None)
                        self._exit_defer_loaded.discard(pid)
                        continue
                    if str(pos["status"]) == "CLOSING":
                        self._exit_defer_target_ts.pop(pid, None)
                        self._exit_defer_loaded.discard(pid)
                        if str(pos.get("close_reason") or "").strip().lower() == "basis_harvest":
                            do_decay, decay_rsn = should_exit_carry_decay(
                                opened_ts=int(pos["opened_ts"]),
                                leg_l=ll,
                                leg_s=ls,
                                policy=self.plan.policy,
                                now_s=now_s,
                            )
                            if do_decay:
                                self.controller.start_sliced_close(
                                    pid, specs=specs, quotes=self.live_quotes, mids=exec_mids, reason=decay_rsn, now_s=now_s
                                )
                        continue
                    if str(pos["status"]) not in ("OPEN", "OPENING"):
                        self._exit_defer_target_ts.pop(pid, None)
                        self._exit_defer_loaded.discard(pid)
                        continue
                    if pid not in self._exit_defer_loaded:
                        self._exit_defer_loaded.add(pid)
                        persisted_pin = self.ledger.get_exit_defer_target_ts(pid)
                        if persisted_pin is not None:
                            self._exit_defer_target_ts[pid] = persisted_pin
                    do_exit, rsn = should_exit_carry_decay(
                        opened_ts=int(pos["opened_ts"]),
                        leg_l=ll,
                        leg_s=ls,
                        policy=self.plan.policy,
                        now_s=now_s,
                        pinned_defer_ts=self._exit_defer_target_ts.get(pid),
                    )
                    do_harvest = False
                    h_rsn = "basis_harvest_disabled"
                    if (
                        not do_exit
                        and str(pos["status"]) == "OPEN"
                        and self.plan.policy.basis_harvest_min_net_bps > Decimal("0")
                        and Decimal(str(pos["long_base_qty"])) > Decimal("0")
                        and Decimal(str(pos["short_base_qty"])) > Decimal("0")
                    ):
                        bbo_l = self.live_quotes.get(str(pos["iid_long"]))
                        bbo_s = self.live_quotes.get(str(pos["iid_short"]))
                        entry_exec_basis = self.ledger.compute_position_entry_exec_basis_bps(pid)
                        fresh_l = ll.fetched_ts <= 0 or (now_s - ll.fetched_ts) <= max_slow_age_s
                        fresh_s = ls.fetched_ts <= 0 or (now_s - ls.fetched_ts) <= max_slow_age_s
                        if bbo_l is not None and bbo_s is not None and entry_exec_basis is not None:
                            do_harvest, h_rsn = should_exit_basis_harvest(
                                entry_exec_basis_bps=entry_exec_basis,
                                leg_l=ll if fresh_l else None,
                                leg_s=ls if fresh_s else None,
                                policy=self.plan.policy,
                                now_s=now_s,
                                long_bbo=bbo_l,
                                short_bbo=bbo_s,
                                rt_fee_bps=self.plan.policy.fee_pair_rt_bps(str(pos["long_venue"]), str(pos["short_venue"])),
                                pinned_defer_ts=self._exit_defer_target_ts.get(pid),
                            )
                        elif bbo_l is None or bbo_s is None:
                            h_rsn = "invalid_close_bbo"
                    if do_exit:
                        self.harvest_debouncer.clear(pid)
                        self.controller.start_sliced_close(
                            pid, specs=specs, quotes=self.live_quotes, mids=exec_mids, reason=rsn, now_s=now_s
                        )
                        self._exit_defer_target_ts.pop(pid, None)
                        self._exit_defer_loaded.discard(pid)
                    elif do_harvest:
                        confirmed, _ = self.harvest_debouncer.observe(
                            position_id=pid,
                            eligible=True,
                            now_s=now_s,
                        )
                        if confirmed:
                            self.controller.start_sliced_close(
                                pid,
                                specs=specs,
                                quotes=self.live_quotes,
                                mids=exec_mids,
                                reason="basis_harvest",
                                now_s=now_s,
                                snapshot=self.snapshot or None,
                            )
                            self._exit_defer_target_ts.pop(pid, None)
                            self._exit_defer_loaded.discard(pid)
                    else:
                        if str(pos["status"]) == "OPEN":
                            self.harvest_debouncer.reset_confirm(pid)
                        if (
                            (rsn == "defer_collect_cex_settlement" and self.plan.policy.cex_exit_defer_dual_leg_net)
                            or h_rsn == "defer_collect_cex_settlement"
                        ):
                            if pid not in self._exit_defer_target_ts:
                                defer_ts = select_cex_exit_defer_ts(ll, ls, self.plan.policy, now_s)
                                if defer_ts is not None:
                                    self._exit_defer_target_ts[pid] = defer_ts
                                    self.ledger.record_exit_defer_target(pid, target_ts=defer_ts, ts_s=now_s)
                        elif (
                            rsn in ("carry_healthy", "min_hold_active")
                            and h_rsn not in ("defer_collect_cex_settlement", "invalid_close_bbo", "missing_carry_rate")
                        ):
                            if pid in self._exit_defer_target_ts:
                                self._exit_defer_target_ts.pop(pid, None)
                                self.ledger.clear_exit_defer_target(pid, ts_s=now_s)
                else:
                    self.inversion_tracker.observe(position_id=pid, live_carry_bps_h=None, now_s=now_s)
            if self.plan.policy.basis_harvest_min_net_bps > Decimal("0"):
                self._evaluate_basis_harvest_exits(
                    specs=specs,
                    fresh_mids=exec_mids,
                    now_s=now_s,
                    allow_open_trigger=False,
                )

            daily_pnl_now, streak_now = self.ledger.daily_stats(now_s)
            kill_dec = self.fast_risk.evaluate_account_guards(
                daily_realized_pnl_usd=daily_pnl_now,
                consecutive_unhedged=streak_now,
            )
            if kill_dec.halt_system and kill_dec.halt_reason:
                if not self.ledger.is_kill_halted()[0]:
                    self.ledger.set_halt("HALTED_KILL", kill_dec.halt_reason, now_s)
                return

            # Open highest-ranked entry candidate if slots & venue/gross capacity remain
            active_after = self.ledger.active_positions()
            open_syms_after = {str(p["symbol"]) for p in active_after.values()}
            venue_used_after: dict[str, Decimal] = {}
            for pos in active_after.values():
                lv, sv = str(pos["long_venue"]), str(pos["short_venue"])
                venue_used_after[lv] = venue_used_after.get(lv, Decimal("0")) + self.plan.risk.leg_notional_usd
                venue_used_after[sv] = venue_used_after.get(sv, Decimal("0")) + self.plan.risk.leg_notional_usd
            gross_used_after = sum(venue_used_after.values(), Decimal("0"))
            leg_n = self.plan.risk.leg_notional_usd
            if (
                len(active_after) < self.plan.risk.max_slots
                and gross_used_after + Decimal("2") * leg_n <= self.plan.risk.max_gross_notional_usd
            ):
                for cand in strict_cands:
                    if cand.symbol in open_syms_after:
                        continue
                    if venue_used_after.get(cand.long_venue, Decimal("0")) + leg_n > self.plan.risk.max_venue_notional_usd:
                        continue
                    if venue_used_after.get(cand.short_venue, Decimal("0")) + leg_n > self.plan.risk.max_venue_notional_usd:
                        continue
                    if (
                        cand.long_leg.instrument_id in specs
                        and cand.short_leg.instrument_id in specs
                        and cand.long_leg.instrument_id in self.live_quotes
                        and cand.short_leg.instrument_id in self.live_quotes
                    ):
                        pid, err = self.controller.start_entry(cand, specs=specs, now_s=now_s)
                        if pid:
                            self.log.info(f"[carry] opened {cand.symbol} {cand.long_venue}->{cand.short_venue} score={cand.net_score_bps_h:.2f}")
                            break
                        if err:
                            self.log.debug(f"[carry] skip {cand.symbol}: {err}")

        def _lighter_market_id_map(self) -> dict[int, str]:
            mapping: dict[int, str] = {}
            for sym, vmap in self.snapshot.items():
                leg = vmap.get("LIGHTER")
                if leg is not None and leg.market_id is not None:
                    mapping[int(leg.market_id)] = sym
            return mapping

        def _poll_equity_and_funding_sync(
            self,
            *,
            now_s: int,
            do_equity: bool,
            do_funding: bool,
            unreconciled_rows: Sequence[Mapping[str, Any]],
            market_id_to_symbol: Mapping[int, str],
        ) -> _AccountingPollResult:
            if self.mode not in ("readonly", "live"):
                return _AccountingPollResult(poll_ts_s=now_s)
            eq_snaps: list[VenueEquitySnapshot] = []
            eq_errors: dict[str, str] = {}
            if do_equity and callable(getattr(self.account_reader, "fetch_equity_snapshots", None)):
                try:
                    eq_snaps = self.account_reader.fetch_equity_snapshots(
                        self.plan.venues,
                        now_s=now_s,
                        errors_out=eq_errors,
                    )
                except Exception as exc:
                    eq_errors["ALL"] = f"equity read failed: {type(exc).__name__}"

            bills: list[VenueFundingBill] = []
            fund_errors: dict[str, str] = {}
            if (
                do_funding
                and unreconciled_rows
                and callable(getattr(self.account_reader, "fetch_funding_bills", None))
            ):
                rows_by_venue: dict[str, list[Mapping[str, Any]]] = {}
                for row in unreconciled_rows:
                    rv = str(row.get("venue") or "").strip().upper()
                    if rv:
                        rows_by_venue.setdefault(rv, []).append(row)
                batches: dict[tuple[int, int], list[str]] = {}
                for rv, vrows in sorted(rows_by_venue.items()):
                    v_start = min(int(r["settle_ts"]) for r in vrows) - 300
                    v_end = max(int(r["settle_ts"]) for r in vrows) + 300
                    batches.setdefault((v_start, v_end), []).append(rv)
                for (b_start, b_end), b_venues in sorted(batches.items()):
                    b_syms = sorted(
                        {
                            str(r["symbol"]).upper()
                            for rv in b_venues
                            for r in rows_by_venue[rv]
                            if r.get("symbol")
                        }
                    )
                    if not b_syms:
                        continue
                    try:
                        b_bills = self.account_reader.fetch_funding_bills(
                            b_venues,
                            start_ts=b_start,
                            end_ts=b_end,
                            symbols=b_syms,
                            market_id_to_symbol=market_id_to_symbol,
                            errors_out=fund_errors,
                        )
                        bills.extend(b_bills)
                    except Exception as exc:
                        for rv in b_venues:
                            fund_errors[rv] = f"funding bills read failed: {type(exc).__name__}"
            return _AccountingPollResult(
                poll_ts_s=now_s,
                equity_snapshots=tuple(eq_snaps),
                equity_errors=tuple(sorted(eq_errors.items())),
                funding_bills=tuple(bills),
                funding_errors=tuple(sorted(fund_errors.items())),
            )

        def _apply_accounting_result(self, res: _AccountingPollResult, *, now_s: int | None = None) -> dict[str, int]:
            apply_ts = int(time.time()) if now_s is None else int(now_s)
            eq_saved = 0
            for snap in res.equity_snapshots:
                try:
                    self.ledger.record_equity_snapshot(
                        ts_s=snap.fetched_ts or res.poll_ts_s,
                        venue=snap.venue,
                        wallet_balance_usd=snap.wallet_balance_usd,
                        equity_usd=snap.equity_usd,
                        available_margin_usd=snap.available_margin_usd,
                        margin_ratio=snap.margin_ratio,
                        source="rest_account",
                    )
                    eq_saved += 1
                except Exception as exc:
                    try:
                        self.log.warning(
                            f"[carry] failed recording equity snapshot for {snap.venue}: {type(exc).__name__}"
                        )
                    except Exception:
                        pass
            self._last_equity_errors = dict(res.equity_errors)
            for venue, err in res.equity_errors:
                try:
                    self.log.warning(f"[carry] equity snapshot read failed ({venue}): {err}")
                except Exception:
                    pass

            self._last_funding_reconcile_errors = dict(res.funding_errors)
            for venue, err in res.funding_errors:
                try:
                    self.log.warning(f"[carry] funding bill read failed ({venue}): {err}")
                except Exception:
                    pass

            reconciled_cnt = 0
            deviation_cnt = 0
            if res.funding_bills:
                pending: list[dict[str, Any]] = []
                for b_venue in sorted({b.venue.upper() for b in res.funding_bills}):
                    pending.extend(
                        self.ledger.unreconciled_funding_settlements(
                            venue=b_venue,
                            since_ts=apply_ts - 7 * 86400,
                            before_ts=apply_ts,
                            limit=200,
                        )
                    )
                pending.sort(key=lambda r: (int(r["settle_ts"]), str(r["venue"]), str(r["position_id"])))
                used_bill_keys: set[tuple[str, str]] = set()
                for row in pending:
                    r_venue = str(row["venue"]).upper()
                    r_sym = str(row["symbol"]).upper()
                    r_ts = int(row["settle_ts"])
                    matched: list[VenueFundingBill] = []
                    for bill in res.funding_bills:
                        b_key = (bill.venue, bill.bill_id)
                        if b_key in used_bill_keys:
                            continue
                        if (
                            bill.venue.upper() == r_venue
                            and bill.symbol.upper() == r_sym
                            and abs(bill.settle_ts - r_ts) <= 300
                        ):
                            matched.append(bill)
                    if not matched:
                        continue
                    for bill in matched:
                        used_bill_keys.add((bill.venue, bill.bill_id))
                    total_actual = sum((b.funding_usd for b in matched), Decimal("0"))
                    bill_ids = ",".join(b.bill_id for b in matched)
                    rec = self.ledger.reconcile_funding_settlement(
                        position_id=str(row["position_id"]),
                        venue=r_venue,
                        settle_ts=r_ts,
                        actual_funding_usd=total_actual,
                        bill_id=bill_ids,
                        reconciled_ts=apply_ts,
                        abs_threshold_usd=self.plan.runtime.funding_reconcile_abs_threshold_usd,
                        rel_threshold_pct=self.plan.runtime.funding_reconcile_rel_threshold_pct,
                    )
                    if rec is not None:
                        reconciled_cnt += 1
                        if rec["deviation"]:
                            deviation_cnt += 1
                            try:
                                self.log.warning(
                                    f"[carry] funding reconcile deviation {rec['position_id']} {rec['venue']} {rec['symbol']} "
                                    f"inferred={rec['inferred_funding_usd']} actual={rec['actual_funding_usd']} diff={rec['diff_usd']}"
                                )
                            except Exception:
                                pass
            return {
                "equity_saved": eq_saved,
                "equity_errors": len(res.equity_errors),
                "funding_reconciled": reconciled_cnt,
                "funding_deviations": deviation_cnt,
                "funding_errors": len(res.funding_errors),
            }

        def _trigger_accounting_poll(
            self,
            *,
            now_s: int,
            force_equity: bool = False,
            force_funding: bool = False,
        ) -> bool:
            if self.mode not in ("readonly", "live"):
                return False
            if self._shutdown_requested.is_set() or self.controller.is_stopping:
                return False
            with self._acct_poll_lock:
                if self._acct_poll_stopped or self._acct_poll_inflight:
                    return False
                do_equity = (
                    force_equity
                    or self._last_equity_poll_ts <= 0
                    or (now_s - self._last_equity_poll_ts) >= self.plan.runtime.equity_poll_secs
                )
                do_funding = (
                    force_funding
                    or self._last_funding_reconcile_ts <= 0
                    or (now_s - self._last_funding_reconcile_ts) >= self.plan.runtime.funding_reconcile_poll_secs
                )
                if not do_equity and not do_funding:
                    return False

            unreconciled_rows = (
                self.ledger.unreconciled_funding_settlements(
                    since_ts=now_s - 7 * 86400,
                    before_ts=now_s,
                    per_venue_limit=50,
                )
                if do_funding
                else []
            )
            if not do_equity and not unreconciled_rows:
                with self._acct_poll_lock:
                    self._last_funding_reconcile_ts = now_s
                return False
            market_id_map = self._lighter_market_id_map()

            with self._acct_poll_lock:
                if self._acct_poll_stopped or self._acct_poll_inflight:
                    return False
                if self._acct_poll_executor is None:
                    self._acct_poll_executor = ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="carry-accounting-poll"
                    )
                self._acct_poll_inflight = True
                if do_equity:
                    self._last_equity_poll_ts = now_s
                if do_funding:
                    self._last_funding_reconcile_ts = now_s
                executor = self._acct_poll_executor

            def _worker() -> None:
                res: _AccountingPollResult | None = None
                try:
                    res = self._poll_equity_and_funding_sync(
                        now_s=now_s,
                        do_equity=do_equity,
                        do_funding=do_funding,
                        unreconciled_rows=unreconciled_rows,
                        market_id_to_symbol=market_id_map,
                    )
                finally:
                    with self._acct_poll_lock:
                        self._acct_poll_inflight = False
                        if not self._acct_poll_stopped and res is not None:
                            self._pending_acct_result = res

            try:
                executor.submit(_worker)
            except Exception as exc:
                with self._acct_poll_lock:
                    self._acct_poll_inflight = False
                try:
                    self.log.warning(f"[carry] accounting poll dispatch failed: {type(exc).__name__}")
                except Exception:
                    pass
                return False
            return True

        def _consume_pending_accounting_result(self) -> bool:
            with self._acct_poll_lock:
                res = self._pending_acct_result
                self._pending_acct_result = None
            if res is None:
                return False
            self._apply_accounting_result(res)
            return True

        def _on_accounting_timer(self, _event: Any) -> None:
            self._consume_pending_accounting_result()
            if self._shutdown_requested.is_set() or self.controller.is_stopping:
                return
            self._trigger_accounting_poll(now_s=int(time.time()))

        def poll_accounting_once(self, *, now_s: int | None = None, force: bool = True) -> dict[str, int]:
            """Synchronously poll equity/margin and reconcile funding bills in readonly/live modes."""
            if self.mode not in ("readonly", "live"):
                return {
                    "equity_saved": 0,
                    "equity_errors": 0,
                    "funding_reconciled": 0,
                    "funding_deviations": 0,
                    "funding_errors": 0,
                }
            ts_now = int(time.time()) if now_s is None else int(now_s)
            do_equity = (
                force
                or self._last_equity_poll_ts <= 0
                or (ts_now - self._last_equity_poll_ts) >= self.plan.runtime.equity_poll_secs
            )
            do_funding = (
                force
                or self._last_funding_reconcile_ts <= 0
                or (ts_now - self._last_funding_reconcile_ts) >= self.plan.runtime.funding_reconcile_poll_secs
            )
            unreconciled_rows = (
                self.ledger.unreconciled_funding_settlements(
                    since_ts=ts_now - 7 * 86400,
                    before_ts=ts_now,
                    per_venue_limit=50,
                )
                if do_funding
                else []
            )
            if do_equity:
                self._last_equity_poll_ts = ts_now
            if do_funding:
                self._last_funding_reconcile_ts = ts_now
            res = self._poll_equity_and_funding_sync(
                now_s=ts_now,
                do_equity=do_equity,
                do_funding=do_funding,
                unreconciled_rows=unreconciled_rows,
                market_id_to_symbol=self._lighter_market_id_map(),
            )
            return self._apply_accounting_result(res, now_s=ts_now)

        def _on_slow_timer(self, _event: Any) -> None:
            self._consume_pending_slow_snapshot()
            self._consume_pending_accounting_result()
            if self._shutdown_requested.is_set() or self.controller.is_stopping:
                return
            now_s = int(time.time())
            recent_window_s = max(4 * int(self.plan.runtime.slow_poll_secs), 3600)
            open_syms = frozenset(
                str(p["symbol"])
                for p in (
                    list(self.ledger.active_positions().values())
                    + list(self.ledger.recently_closed_positions(since_ts=now_s - recent_window_s).values())
                )
            )
            watch_bn_iids = frozenset(
                iid for iid in self.subs.active_instruments if iid.endswith(".BINANCE")
            )
            if watch_bn_iids:
                started = self._trigger_slow_poll(
                    now_s=now_s,
                    priority_symbols=open_syms,
                    watch_instrument_ids=watch_bn_iids,
                )
            else:
                started = self._trigger_slow_poll(now_s=now_s, priority_symbols=open_syms)
            if not started and self._slow_poll_inflight:
                try:
                    self.log.warning("[carry] slow poll still in flight; skipping overlapping poll")
                except Exception:
                    pass

    return CarryStrategy()


def _live_exec_engine_config(mode: str):
    from nautilus_trader.live import LiveExecutionEngineConfig

    enable_reconcile = mode in ("readonly", "live")
    if mode == "live":
        return LiveExecutionEngineConfig(
            reconciliation=True,
            reconciliation_lookback_mins=60,
            generate_missing_orders=True,
            inflight_check_interval_ms=2000,
            inflight_check_threshold_ms=5000,
            inflight_check_retries=5,
        )
    return LiveExecutionEngineConfig(
        reconciliation=enable_reconcile,
        reconciliation_lookback_mins=60 if enable_reconcile else None,
        generate_missing_orders=enable_reconcile,
        inflight_check_interval_ms=0,
    )


def build_live_node(plan: CarryPlan, *, mode: str, environ: Mapping[str, str] | None = None):
    """Build Nautilus LiveNode for paper (no exec clients) or readonly/live (with exec clients)."""
    validate_mode_venues(plan.venues, mode)
    from nautilus_trader.common import CacheConfig, Environment, LoggerConfig, LogLevel
    from nautilus_trader.live import LiveDataEngineConfig, LiveNode
    from nautilus_trader.model import TraderId

    plan_domain = ledger_domain_for_mode(plan.mode)
    run_domain = ledger_domain_for_mode(mode)
    if plan_domain != run_domain:
        raise LedgerOwnershipError(
            f"cannot run mode '{mode}' (domain={run_domain}) against '{plan.mode}' config state_path {plan.state_path} (domain={plan_domain})"
        )

    ledger = CarryLedger(
        plan.state_path,
        plan.fingerprint(),
        ledger_domain=run_domain,
        legacy_fingerprint=plan.legacy_fingerprint(),
    )
    try:
        builder = (
            LiveNode.builder(f"CARRY-{mode.upper()}", TraderId.from_str("CARRY-001"), Environment.LIVE)
            .with_logging(LoggerConfig(stdout_level=LogLevel.INFO, fileout_level=LogLevel.OFF, print_config=False))
            .with_cache_config(CacheConfig(tick_capacity=1, bar_capacity=1, save_market_data=False, persist_account_events=False))
            .with_data_engine_config(LiveDataEngineConfig(emit_quotes_from_book=False, emit_quotes_from_book_depths=False))
            .with_exec_engine_config(_live_exec_engine_config(mode))
            .with_reconciliation(mode in ("readonly", "live"))
            .with_load_state(False)
            .with_save_state(False)
            .with_timeout_connection(60)
            .with_timeout_disconnection_secs(15)
        )
        for client_id, factory, config in build_data_clients(plan):
            builder = builder.add_data_client(client_id, factory, config)
        if mode in ("readonly", "live"):
            for client_id, factory, config in build_execution_clients(plan, environ=environ):
                builder = builder.add_exec_client(client_id, factory, config)
        node = builder.build()
        recorder = (
            CarryRecorder(plan.runtime.record_dir, bbo_interval_secs=plan.runtime.bbo_record_interval_secs)
            if plan.runtime.record_dir is not None
            else None
        )
        strategy = _create_carry_strategy(plan, ledger, mode=mode, recorder=recorder, environ=environ)
        node.add_strategy(strategy)
        return node, ledger, strategy
    except BaseException:
        ledger.close()
        raise


def run_node(
    plan: CarryPlan,
    *,
    mode: str,
    execute_live: bool = False,
    duration_secs: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    validate_mode_venues(plan.venues, mode)
    plan_domain = ledger_domain_for_mode(plan.mode)
    run_domain = ledger_domain_for_mode(mode)
    if plan_domain != run_domain:
        raise LedgerOwnershipError(
            f"cannot run mode '{mode}' (domain={run_domain}) against '{plan.mode}' config state_path {plan.state_path} (domain={plan_domain})"
        )
    if mode == "live" and not execute_live:
        raise ValueError("--mode live refuses to start without explicit --execute-live")
    dur = plan.runtime.duration_secs if duration_secs is None else duration_secs
    node, ledger, strategy = build_live_node(plan, mode=mode)
    notifier = None
    try:
        from .notifier import CarryNotifier, load_email_config

        email_cfg = load_email_config(environ, load_env=(environ is None))
        if email_cfg.enabled:
            if hasattr(strategy, "enable_notifier_snapshots"):
                strategy.enable_notifier_snapshots(True)
            notifier = CarryNotifier(
                state_path=plan.state_path,
                config=email_cfg,
                plan=plan,
                market_snapshot_provider=getattr(strategy, "notifier_market_snapshot", None),
            )
            notifier.start()
    except Exception:
        notifier = None
    handle = node.handle()
    timer = None
    hard_timer = None
    timers_lock = threading.RLock()
    stopped_evt = threading.Event()
    graceful_started = False

    def _hard_stop() -> None:
        if not stopped_evt.is_set():
            stopped_evt.set()
            handle.stop()

    def _trigger_graceful_stop() -> None:
        nonlocal hard_timer, graceful_started
        with timers_lock:
            if stopped_evt.is_set() or graceful_started:
                return
            graceful_started = True
        if hasattr(strategy, "request_graceful_shutdown"):
            strategy.request_graceful_shutdown(
                stop_cb=_hard_stop,
                drain_timeout_secs=_GRACEFUL_SHUTDOWN_DRAIN_SECS,
            )
            with timers_lock:
                if not stopped_evt.is_set() and hard_timer is None:
                    hard_timer = threading.Timer(_GRACEFUL_SHUTDOWN_DRAIN_SECS + 5.0, _hard_stop)
                    hard_timer.daemon = True
                    hard_timer.start()
        else:
            _hard_stop()

    def _on_stop_signal(_signum: int = 0, _frame: Any = None) -> None:
        with timers_lock:
            already_graceful = graceful_started
        if not already_graceful:
            _trigger_graceful_stop()
        else:
            _hard_stop()

    if dur > 0:
        timer = threading.Timer(dur, _trigger_graceful_stop)
        timer.daemon = True
        timer.start()
    try:
        if callable(getattr(node, "run_async", None)):
            async def _run_hosted() -> None:
                loop = asyncio.get_running_loop()
                installed_sigs: list[signal.Signals] = []
                sigs = [signal.SIGINT]
                if hasattr(signal, "SIGTERM"):
                    sigs.append(signal.SIGTERM)
                for sig in sigs:
                    try:
                        loop.add_signal_handler(sig, _on_stop_signal)
                        installed_sigs.append(sig)
                    except (NotImplementedError, RuntimeError, ValueError):
                        pass
                try:
                    await node.run_async()
                finally:
                    for sig in installed_sigs:
                        try:
                            loop.remove_signal_handler(sig)
                        except (NotImplementedError, RuntimeError, ValueError):
                            pass

            try:
                asyncio.run(_run_hosted())
            except KeyboardInterrupt:
                _hard_stop()
        else:
            prev_handlers: dict[signal.Signals, Any] = {}
            if threading.current_thread() is threading.main_thread():
                sigs = [signal.SIGINT]
                if hasattr(signal, "SIGTERM"):
                    sigs.append(signal.SIGTERM)
                for sig in sigs:
                    try:
                        prev_handlers[sig] = signal.getsignal(sig)
                        signal.signal(sig, _on_stop_signal)
                    except (ValueError, OSError, RuntimeError):
                        pass
            try:
                node.run()
            except KeyboardInterrupt:
                _hard_stop()
            finally:
                for sig, prev in prev_handlers.items():
                    try:
                        signal.signal(sig, prev)
                    except (ValueError, OSError, RuntimeError):
                        pass
    finally:
        stopped_evt.set()
        if timer is not None:
            timer.cancel()
        with timers_lock:
            if hard_timer is not None:
                hard_timer.cancel()
        if hasattr(strategy, "close_slow_poller"):
            try:
                strategy.close_slow_poller(wait=False)
            except Exception:
                pass
        if hasattr(strategy, "close_accounting_poller"):
            try:
                strategy.close_accounting_poller(wait=False)
            except Exception:
                pass
        if hasattr(strategy, "close_external_gateways"):
            try:
                strategy.close_external_gateways(timeout=2.0)
            except Exception:
                pass
        if getattr(strategy, "recorder", None) is not None:
            try:
                strategy.recorder.close()
            except Exception:
                pass
        if notifier is not None:
            try:
                notifier.stop(timeout=3.0)
            except Exception:
                pass
            if hasattr(strategy, "enable_notifier_snapshots"):
                try:
                    strategy.enable_notifier_snapshots(False)
                except Exception:
                    pass
        ledger.close()
    return 0
