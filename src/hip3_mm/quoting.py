"""Pure deterministic quoting, coarse-grid open pricing, BBO-fronting unwind, and risk gates."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time as dt_time, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo

from .config import BlackoutWindow, CoinQuoteConfig, Hip3MmPolicy
from .limits import ClampedMmLimits
from .wire import format_hl_px, format_hl_sz, tick_size_for_px

ET_TZ = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class CoinMeta:
    coin: str
    asset: int
    sz_decimals: int
    only_isolated: bool
    max_leverage: int
    growth_mode_enabled: bool
    xyz_twin: str = ""


@dataclass(frozen=True)
class BboQuote:
    coin: str
    l1_ms: int
    local_ms: int
    bid_px: Decimal
    bid_sz: Decimal
    ask_px: Decimal
    ask_sz: Decimal

    @property
    def mid_px(self) -> Decimal:
        return (self.bid_px + self.ask_px) / Decimal("2")


@dataclass(frozen=True)
class RestingOrder:
    slot: str  # "bid_open" | "ask_open" | "unwind_ro"
    oid: int
    cloid: str
    is_buy: bool
    px: Decimal
    sz: Decimal
    reduce_only: bool
    placed_ms: int
    queued_ahead_sz: Decimal | None = Decimal("0")
    placed_exch_ms: int | None = None


@dataclass(frozen=True)
class CoinInventory:
    szi: Decimal = Decimal("0")
    entry_px: Decimal = Decimal("0")
    opened_ms: int | None = None
    unrealized_pnl: Decimal = Decimal("0")


@dataclass(frozen=True)
class DesiredQuote:
    slot: str
    is_buy: bool
    px: Decimal
    sz: Decimal
    reduce_only: bool


@dataclass(frozen=True)
class QuoteActionPlan:
    desired_slots: dict[str, DesiredQuote]
    suppress_open_reason: str | None
    emergency_flatten_reason: str | None
    session_phase: str
    new_xyz_freeze_until_ms: int | None = None
    new_vol_freeze_until_ms: int | None = None


def rolling_range_bps(
    hist: Sequence[tuple[int, Decimal]],
    now_ms: int,
    window_ms: int,
    ref_px: Decimal,
) -> Decimal | None:
    """Compute (max - min) / ref_px * 10000 across samples inside [now_ms - window_ms, now_ms]."""
    if ref_px <= 0 or not hist:
        return None
    cutoff = now_ms - window_ms
    lo: Decimal | None = None
    hi: Decimal | None = None
    cnt = 0
    for ts, px in hist:
        if ts >= cutoff and px > 0:
            cnt += 1
            if lo is None or px < lo:
                lo = px
            if hi is None or px > hi:
                hi = px
    if cnt < 2 or lo is None or hi is None:
        return None
    return (hi - lo) / ref_px * Decimal("10000")


def _secs_of_day(t: dt_time) -> int:
    return t.hour * 3600 + t.minute * 60 + t.second


def evaluate_session_phase(
    now_utc: datetime,
    coin_cfg: CoinQuoteConfig,
    blackout_windows: Sequence[BlackoutWindow],
    wind_down_mins: int,
) -> str:
    """Return 'blackout' | 'rth_disabled' | 'wind_down' | 'active' in US Eastern time (DST-aware)."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    now_et = now_utc.astimezone(ET_TZ)
    wd = now_et.weekday()
    now_s = _secs_of_day(now_et.time())
    wind_s = max(0, int(wind_down_mins)) * 60

    for bw in blackout_windows:
        if wd not in bw.weekdays:
            continue
        start_s = _secs_of_day(bw.start_et)
        end_s = _secs_of_day(bw.end_et)
        if start_s <= now_s < end_s:
            return "blackout"

    rth_start_s = 9 * 3600 + 15 * 60
    rth_end_s = 16 * 3600 + 15 * 60
    if coin_cfg.disable_during_us_rth and wd in (0, 1, 2, 3, 4):
        if rth_start_s <= now_s < rth_end_s:
            return "rth_disabled"

    for bw in blackout_windows:
        if wd not in bw.weekdays:
            continue
        start_s = _secs_of_day(bw.start_et)
        if max(0, start_s - wind_s) <= now_s < start_s:
            return "wind_down"

    if coin_cfg.disable_during_us_rth and wd in (0, 1, 2, 3, 4):
        if max(0, rth_start_s - wind_s) <= now_s < rth_start_s:
            return "wind_down"

    return "active"


def evaluate_xyz_gate(
    *,
    coin_meta: CoinMeta,
    io_quote: BboQuote,
    xyz_quote: BboQuote | None,
    xyz_mid_hist: Sequence[tuple[int, Decimal]],
    xyz_freeze_until_ms: int | None,
    now_ms: int,
    quote_stale_ms: int,
    policy: Hip3MmPolicy,
) -> tuple[bool, bool, str | None, int | None]:
    """Return (block_bid, block_ask, reason, updated_freeze_until_ms). Never blocks ro=True."""
    if not coin_meta.xyz_twin:
        return False, False, None, None

    if xyz_quote is None or (now_ms - xyz_quote.local_ms) > quote_stale_ms:
        return True, True, "xyz_stale", xyz_freeze_until_ms

    if xyz_freeze_until_ms is not None and now_ms < xyz_freeze_until_ms:
        return True, True, "xyz_freeze", xyz_freeze_until_ms

    jump_win_ms = int(policy.xyz_jump_window_secs * Decimal("1000"))
    xyz_rng = rolling_range_bps(xyz_mid_hist, now_ms, jump_win_ms, xyz_quote.mid_px)
    if xyz_rng is not None and xyz_rng >= policy.xyz_jump_block_bps:
        new_freeze = now_ms + int(policy.xyz_freeze_secs * Decimal("1000"))
        return True, True, "xyz_jump", new_freeze

    if io_quote.mid_px > 0:
        lead_bps = (xyz_quote.mid_px - io_quote.mid_px) / io_quote.mid_px * Decimal("10000")
        if lead_bps >= policy.xyz_lead_block_bps:
            return False, True, "xyz_lead_up", None
        if lead_bps <= -policy.xyz_lead_block_bps:
            return True, False, "xyz_lead_down", None

    return False, False, None, None


def compute_grid_open_quotes(
    *,
    coin_meta: CoinMeta,
    coin_cfg: CoinQuoteConfig,
    bbo: BboQuote,
    inventory: CoinInventory,
    portfolio_gross_usd: Decimal,
    max_gross_notional_usd: Decimal,
    min_order_notional_usd: Decimal,
    block_bid: bool = False,
    block_ask: bool = False,
    xyz_mid_px: Decimal | None = None,
    use_xyz_fair_anchor: bool = False,
    inventory_skew_mult: Decimal = Decimal("0"),
    existing_orders: Mapping[str, RestingOrder] | None = None,
    open_reprice_deadband_ratio: Decimal = Decimal("0"),
) -> dict[str, DesiredQuote]:
    """Compute sticky coarse-grid ro=False open quotes with linear inventory size throttling."""
    if bbo.bid_px <= 0 or bbo.ask_px <= bbo.bid_px:
        return {}

    mid = bbo.mid_px
    anchor_valid = use_xyz_fair_anchor and xyz_mid_px is not None and xyz_mid_px > 0
    bid_anchor = min(mid, xyz_mid_px) if anchor_valid else mid
    ask_anchor = max(mid, xyz_mid_px) if anchor_valid else mid
    if inventory_skew_mult > 0 and coin_cfg.max_coin_notional_usd > 0 and inventory.szi != 0:
        pos_ratio = max(
            Decimal("-1"),
            min(Decimal("1"), (inventory.szi * mid) / coin_cfg.max_coin_notional_usd),
        )
        skew_frac = abs(pos_ratio) * (coin_cfg.min_half_spread_bps * inventory_skew_mult) / Decimal("10000")
        if pos_ratio > 0:
            bid_anchor = max(Decimal("0"), bid_anchor * (Decimal("1") - skew_frac))
        elif pos_ratio < 0:
            ask_anchor = ask_anchor * (Decimal("1") + skew_frac)
    tick = tick_size_for_px(mid, coin_meta.sz_decimals)
    raw_step = mid * coin_cfg.grid_step_bps / Decimal("10000")
    step_ticks = max(
        coin_cfg.min_grid_ticks,
        int((raw_step / tick).to_integral_value(rounding=ROUND_HALF_UP)),
    )
    step = tick * Decimal(step_ticks)
    if step <= 0:
        return {}

    raw_bid = bid_anchor * (Decimal("1") - coin_cfg.min_half_spread_bps / Decimal("10000"))
    raw_ask = ask_anchor * (Decimal("1") + coin_cfg.min_half_spread_bps / Decimal("10000"))
    bid_px = step * (raw_bid / step).to_integral_value(rounding=ROUND_FLOOR)
    ask_px = step * (raw_ask / step).to_integral_value(rounding=ROUND_CEILING)

    bid_tick = tick_size_for_px(bbo.bid_px, coin_meta.sz_decimals)
    ask_tick = tick_size_for_px(bbo.ask_px, coin_meta.sz_decimals)
    behind = Decimal(coin_cfg.ro_false_behind_bbo_ticks)

    max_safe_bid = min(bbo.bid_px - behind * bid_tick, bbo.ask_px - ask_tick)
    while bid_px > max_safe_bid and bid_px > step:
        bid_px -= step

    min_safe_ask = max(bbo.ask_px + behind * ask_tick, bbo.bid_px + bid_tick)
    while ask_px < min_safe_ask:
        ask_px += step

    pos_usd = inventory.szi * mid
    abs_pos_usd = abs(pos_usd)
    gross_headroom = max(Decimal("0"), max_gross_notional_usd - portfolio_gross_usd)
    opp_gross_cap = max(Decimal("0"), abs_pos_usd + (max_gross_notional_usd - portfolio_gross_usd))

    if pos_usd > 0:
        throttled_bid = max(
            Decimal("0"),
            coin_cfg.base_order_notional_usd - coin_cfg.inventory_size_slope * abs_pos_usd,
        )
        bid_ntl = min(
            throttled_bid,
            max(Decimal("0"), coin_cfg.max_coin_notional_usd - abs_pos_usd),
            gross_headroom,
        )
        ask_ntl = min(
            coin_cfg.base_order_notional_usd,
            coin_cfg.max_coin_notional_usd + abs_pos_usd,
            opp_gross_cap,
        )
    elif pos_usd < 0:
        throttled_ask = max(
            Decimal("0"),
            coin_cfg.base_order_notional_usd - coin_cfg.inventory_size_slope * abs_pos_usd,
        )
        ask_ntl = min(
            throttled_ask,
            max(Decimal("0"), coin_cfg.max_coin_notional_usd - abs_pos_usd),
            gross_headroom,
        )
        bid_ntl = min(
            coin_cfg.base_order_notional_usd,
            coin_cfg.max_coin_notional_usd + abs_pos_usd,
            opp_gross_cap,
        )
    else:
        bid_ntl = min(coin_cfg.base_order_notional_usd, coin_cfg.max_coin_notional_usd, gross_headroom)
        ask_ntl = min(coin_cfg.base_order_notional_usd, coin_cfg.max_coin_notional_usd, gross_headroom)

    out: dict[str, DesiredQuote] = {}

    if not block_bid and bid_px > 0 and bid_ntl >= min_order_notional_usd:
        for _ in range(3):
            if bid_px <= 0:
                break
            wire_bid = Decimal(format_hl_px(bid_px, coin_meta.sz_decimals, round_up=False))
            if wire_bid < bbo.ask_px and wire_bid <= bbo.bid_px - behind * bid_tick:
                bid_px = wire_bid
                break
            bid_px -= step
        else:
            bid_px = Decimal("0")

        if bid_px > 0 and bid_px < bbo.ask_px and bid_px <= bbo.bid_px - behind * bid_tick:
            if open_reprice_deadband_ratio > 0 and existing_orders:
                eb = existing_orders.get("bid_open")
                if (
                    eb is not None
                    and eb.is_buy
                    and (not eb.reduce_only)
                    and eb.px > 0
                    and Decimal(format_hl_px(eb.px, coin_meta.sz_decimals, round_up=False)) == eb.px
                    and eb.px < bbo.ask_px
                    and eb.px <= bbo.bid_px - behind * bid_tick
                    and eb.px
                    <= bid_anchor
                    * (
                        Decimal("1")
                        - coin_cfg.min_half_spread_bps
                        * (Decimal("1") - open_reprice_deadband_ratio)
                        / Decimal("10000")
                    )
                    and (
                        (eb.px - bid_px <= step)
                        if eb.px > bid_px
                        else (bid_px - eb.px <= step * Decimal("2"))
                    )
                ):
                    bid_px = eb.px
            try:
                sz_str = format_hl_sz(bid_ntl / bid_px, coin_meta.sz_decimals)
                sz = Decimal(sz_str)
                if sz * bid_px >= min_order_notional_usd:
                    out["bid_open"] = DesiredQuote("bid_open", True, bid_px, sz, False)
            except ValueError:
                pass

    if not block_ask and ask_px > 0 and ask_ntl >= min_order_notional_usd:
        for _ in range(3):
            wire_ask = Decimal(format_hl_px(ask_px, coin_meta.sz_decimals, round_up=True))
            if wire_ask > bbo.bid_px and wire_ask >= bbo.ask_px + behind * ask_tick:
                ask_px = wire_ask
                break
            ask_px += step
        else:
            ask_px = Decimal("0")

        if ask_px > 0 and ask_px > bbo.bid_px and ask_px >= bbo.ask_px + behind * ask_tick:
            if open_reprice_deadband_ratio > 0 and existing_orders:
                ea = existing_orders.get("ask_open")
                if (
                    ea is not None
                    and (not ea.is_buy)
                    and (not ea.reduce_only)
                    and ea.px > 0
                    and Decimal(format_hl_px(ea.px, coin_meta.sz_decimals, round_up=True)) == ea.px
                    and ea.px > bbo.bid_px
                    and ea.px >= bbo.ask_px + behind * ask_tick
                    and ea.px
                    >= ask_anchor
                    * (
                        Decimal("1")
                        + coin_cfg.min_half_spread_bps
                        * (Decimal("1") - open_reprice_deadband_ratio)
                        / Decimal("10000")
                    )
                    and (
                        (ask_px - ea.px <= step)
                        if ea.px < ask_px
                        else (ea.px - ask_px <= step * Decimal("2"))
                    )
                ):
                    ask_px = ea.px
            try:
                sz_str = format_hl_sz(ask_ntl / ask_px, coin_meta.sz_decimals)
                sz = Decimal(sz_str)
                if sz * ask_px >= min_order_notional_usd:
                    out["ask_open"] = DesiredQuote("ask_open", False, ask_px, sz, False)
            except ValueError:
                pass

    return out


def compute_unwind_quote(
    *,
    coin_meta: CoinMeta,
    bbo: BboQuote,
    inventory: CoinInventory,
    existing_unwind: RestingOrder | None,
    ro_true_improve_bbo: bool,
    now_ms: int | None = None,
    unwind_min_profit_bps: Decimal = Decimal("0"),
    unwind_profit_hold_secs: int = 0,
    unwind_breakeven_hold_secs: int = 0,
    coin_cfg: CoinQuoteConfig | None = None,
    xyz_mid_px: Decimal | None = None,
    use_xyz_fair_anchor: bool = False,
    unwind_start_spread_ratio: Decimal = Decimal("0"),
    unwind_end_spread_bps: Decimal = Decimal("0"),
    unwind_decay_secs: int = 0,
    unwind_step_bps: Decimal = Decimal("1.5"),
    force_bbo_unwind: bool = False,
) -> DesiredQuote | None:
    """Compute reduceOnly Alo unwind quote with optional cost-protected or smooth-decay spread."""
    if bbo.bid_px <= 0 or bbo.ask_px <= bbo.bid_px:
        return None
    lot_step = Decimal(10) ** (-coin_meta.sz_decimals)
    abs_szi = (abs(inventory.szi) // lot_step) * lot_step
    if abs_szi <= 0:
        return None

    min_edge_bps: Decimal | None = None
    if unwind_profit_hold_secs > 0 or unwind_breakeven_hold_secs > 0:
        if inventory.entry_px <= 0:
            return None
        elapsed_s = (
            (now_ms - inventory.opened_ms) / 1000.0
            if (now_ms is not None and inventory.opened_ms is not None)
            else 0.0
        )
        if elapsed_s < unwind_profit_hold_secs:
            min_edge_bps = unwind_min_profit_bps
        elif elapsed_s < unwind_breakeven_hold_secs:
            min_edge_bps = Decimal("0")

    is_buy = inventory.szi < 0

    if unwind_start_spread_ratio > 0 and coin_cfg is not None:
        mid = bbo.mid_px
        fair_mid = (
            xyz_mid_px
            if (use_xyz_fair_anchor and xyz_mid_px is not None and xyz_mid_px > 0)
            else mid
        )
        start_bps = max(unwind_end_spread_bps, coin_cfg.min_half_spread_bps * unwind_start_spread_ratio)
        abs_pos_usd = abs(inventory.szi) * mid
        if (
            abs_pos_usd > coin_cfg.base_order_notional_usd
            and coin_cfg.max_coin_notional_usd > coin_cfg.base_order_notional_usd
        ):
            extra_ratio = min(
                Decimal("1"),
                (abs_pos_usd - coin_cfg.base_order_notional_usd)
                / (coin_cfg.max_coin_notional_usd - coin_cfg.base_order_notional_usd),
            )
            start_bps = unwind_end_spread_bps + (start_bps - unwind_end_spread_bps) * (
                Decimal("1") - Decimal("0.5") * extra_ratio
            )

        elapsed_decay_s = (
            max(0.0, (now_ms - inventory.opened_ms) / 1000.0)
            if (now_ms is not None and inventory.opened_ms is not None)
            else 0.0
        )
        if force_bbo_unwind or unwind_decay_secs <= 0:
            progress = Decimal("1")
        else:
            progress = min(Decimal("1"), Decimal(str(round(elapsed_decay_s, 3))) / Decimal(unwind_decay_secs))

        bid_tick = tick_size_for_px(bbo.bid_px, coin_meta.sz_decimals)
        ask_tick = tick_size_for_px(bbo.ask_px, coin_meta.sz_decimals)
        mid_tick = tick_size_for_px(fair_mid, coin_meta.sz_decimals)
        step_bps_eff = unwind_step_bps if unwind_step_bps > 0 else Decimal("1.5")
        step_ticks = max(
            1,
            int((fair_mid * step_bps_eff / Decimal("10000") / mid_tick).to_integral_value(rounding=ROUND_HALF_UP)),
        )
        u_step = mid_tick * Decimal(step_ticks)

        if progress < Decimal("1"):
            raw_u_bps = max(unwind_end_spread_bps, start_bps - (start_bps - unwind_end_spread_bps) * progress)
            u_bps = unwind_end_spread_bps + ((raw_u_bps - unwind_end_spread_bps) // step_bps_eff) * step_bps_eff
            if is_buy:
                raw_px = fair_mid * (Decimal("1") - u_bps / Decimal("10000"))
                snapped = max(mid_tick, u_step * (raw_px / u_step).to_integral_value(rounding=ROUND_FLOOR))
                target_px = Decimal(format_hl_px(snapped, coin_meta.sz_decimals, round_up=False))
            else:
                raw_px = fair_mid * (Decimal("1") + u_bps / Decimal("10000"))
                snapped = max(mid_tick, u_step * (raw_px / u_step).to_integral_value(rounding=ROUND_CEILING))
                target_px = Decimal(format_hl_px(snapped, coin_meta.sz_decimals, round_up=True))
        else:
            if is_buy:
                base_px = Decimal(format_hl_px(bbo.bid_px, coin_meta.sz_decimals, round_up=False))
                end_px = Decimal(
                    format_hl_px(
                        max(mid_tick, fair_mid * (Decimal("1") - unwind_end_spread_bps / Decimal("10000"))),
                        coin_meta.sz_decimals,
                        round_up=False,
                    )
                )
                target_px = base_px if force_bbo_unwind else max(base_px, end_px)
            else:
                base_px = Decimal(format_hl_px(bbo.ask_px, coin_meta.sz_decimals, round_up=True))
                end_px = Decimal(
                    format_hl_px(
                        max(mid_tick, fair_mid * (Decimal("1") + unwind_end_spread_bps / Decimal("10000"))),
                        coin_meta.sz_decimals,
                        round_up=True,
                    )
                )
                target_px = base_px if force_bbo_unwind else min(base_px, end_px)

        cap_px: Decimal | None = None
        floor_px: Decimal | None = None
        if min_edge_bps is not None:
            if is_buy:
                raw_cap = inventory.entry_px * (Decimal("1") - min_edge_bps / Decimal("10000"))
                if raw_cap <= 0:
                    return None
                cap_px = Decimal(format_hl_px(raw_cap, coin_meta.sz_decimals, round_up=False))
                target_px = min(target_px, cap_px)
            else:
                raw_floor = inventory.entry_px * (Decimal("1") + min_edge_bps / Decimal("10000"))
                floor_px = Decimal(format_hl_px(raw_floor, coin_meta.sz_decimals, round_up=True))
                target_px = max(target_px, floor_px)

        if (
            not force_bbo_unwind
            and existing_unwind is not None
            and existing_unwind.reduce_only
            and existing_unwind.is_buy == is_buy
            and existing_unwind.px > 0
            and abs(target_px - existing_unwind.px) < u_step
        ):
            if (
                is_buy
                and existing_unwind.px < bbo.ask_px
                and (cap_px is None or existing_unwind.px <= cap_px)
                and Decimal(format_hl_px(existing_unwind.px, coin_meta.sz_decimals, round_up=False))
                == existing_unwind.px
            ):
                target_px = existing_unwind.px
            elif (
                (not is_buy)
                and existing_unwind.px > bbo.bid_px
                and (floor_px is None or existing_unwind.px >= floor_px)
                and Decimal(format_hl_px(existing_unwind.px, coin_meta.sz_decimals, round_up=True))
                == existing_unwind.px
            ):
                target_px = existing_unwind.px

        # Solo-BBO anti-self-penny guard: never outbid/undercut our own solo top-of-book quote.
        if is_buy:
            if (
                existing_unwind is not None
                and existing_unwind.is_buy
                and bbo.bid_px == existing_unwind.px
                and bbo.bid_sz <= existing_unwind.sz * Decimal("1.05")
            ):
                target_px = min(target_px, existing_unwind.px)
            if target_px >= bbo.ask_px:
                target_px = Decimal(format_hl_px(bbo.ask_px - ask_tick, coin_meta.sz_decimals, round_up=False))
            if target_px <= 0 or target_px >= bbo.ask_px:
                return None
        else:
            if (
                existing_unwind is not None
                and (not existing_unwind.is_buy)
                and bbo.ask_px == existing_unwind.px
                and bbo.ask_sz <= existing_unwind.sz * Decimal("1.05")
            ):
                target_px = max(target_px, existing_unwind.px)
            if target_px <= bbo.bid_px:
                target_px = Decimal(format_hl_px(bbo.bid_px + bid_tick, coin_meta.sz_decimals, round_up=True))
            if target_px <= 0 or target_px <= bbo.bid_px:
                return None

        return DesiredQuote(
            slot="unwind_ro",
            is_buy=is_buy,
            px=target_px,
            sz=abs_szi,
            reduce_only=True,
        )

    if is_buy:
        bid_tick = tick_size_for_px(bbo.bid_px, coin_meta.sz_decimals)
        ask_tick = tick_size_for_px(bbo.ask_px, coin_meta.sz_decimals)
        base_px = Decimal(format_hl_px(bbo.bid_px, coin_meta.sz_decimals, round_up=False))
        improved_px = Decimal(format_hl_px(bbo.bid_px + bid_tick, coin_meta.sz_decimals, round_up=False))
        target_px = base_px
        if ro_true_improve_bbo and improved_px > base_px and improved_px < bbo.ask_px:
            # Self-penny guard: if we already own the solo BBO at base_px, hold position.
            if (
                existing_unwind is not None
                and existing_unwind.is_buy
                and existing_unwind.px == base_px
                and bbo.bid_sz <= existing_unwind.sz * Decimal("1.05")
            ):
                target_px = base_px
            else:
                target_px = improved_px
        if min_edge_bps is not None:
            raw_cap = inventory.entry_px * (Decimal("1") - min_edge_bps / Decimal("10000"))
            if raw_cap <= 0:
                return None
            cap_px = Decimal(format_hl_px(raw_cap, coin_meta.sz_decimals, round_up=False))
            target_px = min(target_px, cap_px)
        if target_px >= bbo.ask_px:
            target_px = Decimal(format_hl_px(bbo.ask_px - ask_tick, coin_meta.sz_decimals, round_up=False))
        if target_px <= 0 or target_px >= bbo.ask_px:
            return None
    else:
        ask_tick = tick_size_for_px(bbo.ask_px, coin_meta.sz_decimals)
        bid_tick = tick_size_for_px(bbo.bid_px, coin_meta.sz_decimals)
        base_px = Decimal(format_hl_px(bbo.ask_px, coin_meta.sz_decimals, round_up=True))
        improved_px = Decimal(format_hl_px(bbo.ask_px - ask_tick, coin_meta.sz_decimals, round_up=True))
        target_px = base_px
        if ro_true_improve_bbo and improved_px < base_px and improved_px > bbo.bid_px:
            if (
                existing_unwind is not None
                and (not existing_unwind.is_buy)
                and existing_unwind.px == base_px
                and bbo.ask_sz <= existing_unwind.sz * Decimal("1.05")
            ):
                target_px = base_px
            else:
                target_px = improved_px
        if min_edge_bps is not None:
            raw_floor = inventory.entry_px * (Decimal("1") + min_edge_bps / Decimal("10000"))
            floor_px = Decimal(format_hl_px(raw_floor, coin_meta.sz_decimals, round_up=True))
            target_px = max(target_px, floor_px)
        if target_px <= bbo.bid_px:
            target_px = Decimal(format_hl_px(bbo.bid_px + bid_tick, coin_meta.sz_decimals, round_up=True))
        if target_px <= 0 or target_px <= bbo.bid_px:
            return None

    return DesiredQuote(
        slot="unwind_ro",
        is_buy=is_buy,
        px=target_px,
        sz=abs_szi,
        reduce_only=True,
    )


def needs_order_replace(
    *,
    desired: DesiredQuote | None,
    resting: RestingOrder | None,
    now_ms: int,
    min_refresh_ms: int,
    size_reprice_threshold: Decimal,
    last_attempt_ms: int | None = None,
    open_chase_refresh_ms: int = 0,
    unwind_refresh_ms: int = 0,
) -> tuple[bool, bool]:
    """Return (should_place, should_cancel) honoring stickiness and refresh cooldown."""
    if desired is None:
        return False, resting is not None

    if resting is None:
        if last_attempt_ms is not None and (now_ms - last_attempt_ms) < min_refresh_ms:
            return False, False
        return True, False

    sz_diff_ratio = (
        abs(desired.sz - resting.sz) / resting.sz
        if resting.sz > 0
        else Decimal("1")
    )
    changed = (
        desired.is_buy != resting.is_buy
        or desired.px != resting.px
        or desired.reduce_only != resting.reduce_only
        or sz_diff_ratio >= size_reprice_threshold
    )
    if not changed:
        return False, False

    if (
        desired.slot == "unwind_ro"
        and desired.is_buy == resting.is_buy
        and desired.reduce_only == resting.reduce_only
    ):
        eff_refresh_ms = max(min_refresh_ms, unwind_refresh_ms)
    else:
        is_adverse_open = (
            desired.is_buy != resting.is_buy
            or desired.reduce_only != resting.reduce_only
            or (desired.sz < resting.sz and sz_diff_ratio >= size_reprice_threshold)
            or (desired.is_buy and desired.px < resting.px)
            or ((not desired.is_buy) and desired.px > resting.px)
        )
        eff_refresh_ms = (
            min_refresh_ms if is_adverse_open else max(min_refresh_ms, open_chase_refresh_ms)
        )
    if (now_ms - resting.placed_ms) < eff_refresh_ms:
        return False, False
    return True, True


def evaluate_coin_quotes(
    *,
    coin_meta: CoinMeta,
    coin_cfg: CoinQuoteConfig,
    bbo: BboQuote,
    xyz_bbo: BboQuote | None,
    inventory: CoinInventory,
    existing_orders: dict[str, RestingOrder],
    portfolio_gross_usd: Decimal,
    io_mid_hist: Sequence[tuple[int, Decimal]],
    xyz_mid_hist: Sequence[tuple[int, Decimal]],
    xyz_freeze_until_ms: int | None,
    coin_cooldown_until_ms: int | None,
    growth_mode_lost_ms: int | None,
    growth_mode_stale: bool = False,
    pending_fill_delta_szi: Decimal = Decimal("0"),
    pending_entry_px: Decimal = Decimal("0"),
    md_unavailable: bool = False,
    ambiguous_cancel_pending: bool = False,
    blackout_windows: Sequence[BlackoutWindow],
    limits: ClampedMmLimits,
    policy: Hip3MmPolicy,
    quote_stale_ms: int,
    now_ms: int,
    now_utc: datetime,
    halted: bool,
    vol_freeze_until_ms: int | None = None,
    rate_limit_low: bool = False,
) -> QuoteActionPlan:
    """Evaluate all session, toxicity, volatility, stop-loss, and quoting rules for one coin."""
    session_phase = evaluate_session_phase(now_utc, coin_cfg, blackout_windows, policy.wind_down_mins)
    lot_step = Decimal(10) ** (-coin_meta.sz_decimals)
    eff_szi = inventory.szi + pending_fill_delta_szi
    if pending_fill_delta_szi != 0:
        same_dir_existing = abs(inventory.szi) >= lot_step and (eff_szi > 0) == (inventory.szi > 0)
        eff_inv = CoinInventory(
            szi=eff_szi,
            entry_px=(
                inventory.entry_px
                if same_dir_existing
                else (pending_entry_px if pending_entry_px > 0 else Decimal("0"))
            ),
            opened_ms=inventory.opened_ms if same_dir_existing else None,
            unrealized_pnl=inventory.unrealized_pnl,
        )
    else:
        eff_inv = inventory
    has_pos = abs(eff_inv.szi) >= lot_step

    live_upnl = (
        eff_inv.szi * (bbo.mid_px - eff_inv.entry_px)
        if has_pos and eff_inv.entry_px > 0 and bbo.mid_px > 0
        else eff_inv.unrealized_pnl
    )
    io_rng_5m = rolling_range_bps(io_mid_hist, now_ms, 300_000, bbo.mid_px)
    io_rng_1m = rolling_range_bps(io_mid_hist, now_ms, 60_000, bbo.mid_px)
    vol_5m_hit = io_rng_5m is not None and io_rng_5m >= policy.vol_emergency_5m_bps
    vol_1m_hit = io_rng_1m is not None and io_rng_1m >= policy.vol_pause_1m_bps
    if (vol_5m_hit or vol_1m_hit) and policy.vol_pause_cooldown_secs > 0:
        cand_vol_freeze = now_ms + int(policy.vol_pause_cooldown_secs * Decimal("1000"))
        updated_vol_freeze: int | None = max(vol_freeze_until_ms or 0, cand_vol_freeze)
    elif vol_freeze_until_ms is not None and now_ms >= vol_freeze_until_ms:
        updated_vol_freeze = None
    else:
        updated_vol_freeze = vol_freeze_until_ms

    if has_pos:
        emerg_reason: str | None = None
        if halted:
            emerg_reason = "daily_halted"
        elif live_upnl <= -limits.max_coin_stop_loss_usd:
            emerg_reason = "coin_stop_loss"
        elif (
            eff_inv.opened_ms is not None
            and (now_ms - eff_inv.opened_ms) >= policy.max_hold_secs * 1000
            and live_upnl <= -policy.slow_bleed_stop_usd
        ):
            emerg_reason = "slow_bleed_stop"
        elif vol_5m_hit:
            emerg_reason = "vol_5m_emergency"
        elif session_phase == "blackout":
            emerg_reason = "blackout_flatten"
        elif (
            limits.require_growth_mode
            and not coin_meta.growth_mode_enabled
            and growth_mode_lost_ms is not None
            and (now_ms - growth_mode_lost_ms) >= policy.wind_down_mins * 60_000
        ):
            emerg_reason = "growth_mode_lost_flatten"

        if emerg_reason is not None:
            return QuoteActionPlan(
                desired_slots={},
                suppress_open_reason=emerg_reason,
                emergency_flatten_reason=emerg_reason,
                session_phase=session_phase,
                new_xyz_freeze_until_ms=xyz_freeze_until_ms,
                new_vol_freeze_until_ms=updated_vol_freeze,
            )

    desired: dict[str, DesiredQuote] = {}
    if has_pos:
        fresh_xyz_mid = (
            xyz_bbo.mid_px
            if (
                xyz_bbo is not None
                and not md_unavailable
                and (now_ms - xyz_bbo.local_ms) <= quote_stale_ms
                and (now_ms - xyz_bbo.l1_ms) <= quote_stale_ms
            )
            else None
        )
        unwind_q = compute_unwind_quote(
            coin_meta=coin_meta,
            bbo=bbo,
            inventory=eff_inv,
            existing_unwind=existing_orders.get("unwind_ro"),
            ro_true_improve_bbo=policy.ro_true_improve_bbo,
            now_ms=now_ms,
            unwind_min_profit_bps=policy.unwind_min_profit_bps,
            unwind_profit_hold_secs=policy.unwind_profit_hold_secs,
            unwind_breakeven_hold_secs=policy.unwind_breakeven_hold_secs,
            coin_cfg=coin_cfg,
            xyz_mid_px=fresh_xyz_mid,
            use_xyz_fair_anchor=policy.use_xyz_fair_anchor,
            unwind_start_spread_ratio=policy.unwind_start_spread_ratio,
            unwind_end_spread_bps=policy.unwind_end_spread_bps,
            unwind_decay_secs=policy.unwind_decay_secs,
            unwind_step_bps=policy.unwind_step_bps,
            force_bbo_unwind=(session_phase == "wind_down"),
        )
        if unwind_q is not None:
            desired["unwind_ro"] = unwind_q

    suppress_reason: str | None = None
    if halted:
        suppress_reason = "daily_halted"
    elif limits.require_growth_mode and not coin_meta.growth_mode_enabled:
        suppress_reason = "growth_mode_disabled"
    elif limits.require_growth_mode and growth_mode_stale:
        suppress_reason = "growth_mode_unconfirmed"
    elif md_unavailable:
        suppress_reason = "md_disconnected"
    elif ambiguous_cancel_pending:
        suppress_reason = "ambiguous_cancel_pending"
    elif rate_limit_low:
        suppress_reason = "rate_limit_low"
    elif session_phase != "active":
        suppress_reason = f"session_{session_phase}"
    elif coin_cooldown_until_ms is not None and now_ms < coin_cooldown_until_ms:
        suppress_reason = "coin_cooldown"
    elif policy.pause_opens_while_positioned and has_pos:
        suppress_reason = "positioned_unwind_only"
    elif vol_5m_hit:
        suppress_reason = "vol_5m_pause"
    elif vol_1m_hit:
        suppress_reason = "vol_1m_pause"
    elif updated_vol_freeze is not None and now_ms < updated_vol_freeze:
        suppress_reason = "vol_pause_cooldown"
    elif (now_ms - bbo.local_ms) > quote_stale_ms:
        suppress_reason = "io_stale"

    if suppress_reason is not None:
        return QuoteActionPlan(
            desired_slots=desired,
            suppress_open_reason=suppress_reason,
            emergency_flatten_reason=None,
            session_phase=session_phase,
            new_xyz_freeze_until_ms=xyz_freeze_until_ms,
            new_vol_freeze_until_ms=updated_vol_freeze,
        )

    block_bid, block_ask, xyz_reason, new_freeze = evaluate_xyz_gate(
        coin_meta=coin_meta,
        io_quote=bbo,
        xyz_quote=xyz_bbo,
        xyz_mid_hist=xyz_mid_hist,
        xyz_freeze_until_ms=xyz_freeze_until_ms,
        now_ms=now_ms,
        quote_stale_ms=quote_stale_ms,
        policy=policy,
    )

    if not (block_bid and block_ask):
        open_quotes = compute_grid_open_quotes(
            coin_meta=coin_meta,
            coin_cfg=coin_cfg,
            bbo=bbo,
            inventory=eff_inv,
            portfolio_gross_usd=portfolio_gross_usd,
            max_gross_notional_usd=limits.max_gross_notional_usd,
            min_order_notional_usd=limits.min_order_notional_usd,
            block_bid=block_bid,
            block_ask=block_ask,
            xyz_mid_px=(xyz_bbo.mid_px if xyz_bbo is not None else None),
            use_xyz_fair_anchor=policy.use_xyz_fair_anchor,
            inventory_skew_mult=policy.inventory_skew_mult,
            existing_orders=existing_orders,
            open_reprice_deadband_ratio=policy.open_reprice_deadband_ratio,
        )
        desired.update(open_quotes)

    return QuoteActionPlan(
        desired_slots=desired,
        suppress_open_reason=xyz_reason,
        emergency_flatten_reason=None,
        session_phase=session_phase,
        new_xyz_freeze_until_ms=new_freeze,
        new_vol_freeze_until_ms=updated_vol_freeze,
    )
