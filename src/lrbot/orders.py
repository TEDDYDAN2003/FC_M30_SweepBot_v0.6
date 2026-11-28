"""Broker tick-grid pricing, spread-adjusted SELL stops & Mode 4 SL/TP planner.

Borrows moneyprinterbot's exact Decimal tick-grid and spread-translation discipline:
  - Illegal lot sizes fail closed (never silently resized).
  - BUY SL triggers on Bid (same side as chart OHLC).
  - SELL SL triggers on Ask, so the current spread is added ONCE to the Bid-chart stop.
  - Every order has mandatory, broker-valid SL and TP before send.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
from typing import Callable

from .config import RiskConfig, SymbolProfile
from .strategy import EntryZone


class OrderBlock(ValueError):
    """Fail-closed reason to skip an order rather than remove or loosen protection."""


@dataclass(frozen=True, slots=True)
class Grid:
    tick: float
    point: float
    digits: int
    stops_gap: float
    vmin: float
    vmax: float
    vstep: float

    @classmethod
    def from_info(cls, info) -> "Grid":
        if info is None:
            raise OrderBlock("missing_symbol_info")
        g = cls(
            tick=float(info.trade_tick_size),
            point=float(info.point),
            digits=int(info.digits),
            stops_gap=float(max(info.trade_stops_level, info.trade_freeze_level)) * float(info.point),
            vmin=float(info.volume_min),
            vmax=float(info.volume_max),
            vstep=float(info.volume_step),
        )
        if (
            not all(math.isfinite(x) for x in (g.tick, g.point, g.stops_gap, g.vmin, g.vmax, g.vstep))
            or min(g.tick, g.point, g.vmin, g.vstep) <= 0.0
            or g.vmax < g.vmin
            or g.stops_gap < 0.0
            or not (0 <= g.digits <= 12)
        ):
            raise OrderBlock("invalid_symbol_spec")
        return g

    def validate_volume(self, lots: float) -> float:
        if (
            not math.isfinite(lots)
            or not (self.vmin - 1e-10 <= lots <= self.vmax + 1e-10)
            or abs((lots - self.vmin) / self.vstep - round((lots - self.vmin) / self.vstep)) > 1e-7
        ):
            raise OrderBlock(f"illegal_lot_size_{lots}")
        return round(lots, 8)

    def index(self, price: float | Decimal, up: bool) -> int:
        return int(
            (Decimal(str(price)) / Decimal(str(self.tick))).to_integral_value(
                rounding=ROUND_CEILING if up else ROUND_FLOOR
            )
        )

    def price(self, idx: int) -> float:
        return round(idx * self.tick, self.digits)

    def snap(self, price: float, up: bool) -> float:
        return self.price(self.index(price, up))


def quote_spread(bid: float, ask: float) -> Decimal:
    if not (math.isfinite(bid) and math.isfinite(ask) and 0.0 < bid <= ask):
        raise OrderBlock("bad_quote")
    return Decimal(str(ask)) - Decimal(str(bid))


def spread_adjusted_stop(
    grid: Grid,
    side: int,
    raw_chart_sl: float,
    bid: float,
    ask: float,
) -> tuple[float, float]:
    """Translate Bid-chart SL to broker trigger side (adds spread once for SELL)."""
    spread = quote_spread(bid, ask)
    if side not in (-1, 1) or not math.isfinite(raw_chart_sl) or raw_chart_sl <= 0.0:
        raise OrderBlock("invalid_stop_price")
    if side == -1 and spread > 0:
        raw = Decimal(str(raw_chart_sl))
        adj_idx = grid.index(raw + spread, up=True)
        adj = grid.price(adj_idx)
        return adj, float(Decimal(str(adj)) - raw)
    snapped = grid.snap(raw_chart_sl, up=(side == -1))
    return snapped, 0.0


def _valid_cash(fn: Callable, side: int, lots: float, entry: float, exit_px: float) -> float:
    x = fn(side, lots, entry, exit_px)
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        raise OrderBlock("cash_conversion_unavailable")
    return float(x)


def solve_cash_tp(
    grid: Grid,
    side: int,
    lots: float,
    bid: float,
    ask: float,
    base_usd: float,
    cash_fn: Callable[[int, float, float, float], float],
) -> tuple[float, float, float]:
    """Find first favorable broker tick reaching base_usd + entry spread cushion."""
    entry, mark = (ask, bid) if side == 1 else (bid, ask)
    spread_pnl = _valid_cash(cash_fn, side, lots, entry, mark) if bid != ask else 0.0
    if spread_pnl > 0.0:
        raise OrderBlock("invalid_spread_valuation")
    spread_usd = abs(spread_pnl)
    goal = base_usd + spread_usd
    if not (base_usd > 0.0 and math.isfinite(goal)):
        raise OrderBlock("invalid_cash_target")

    start = grid.index(entry, up=(side == -1))
    max_steps = start - 1 if side == -1 else 10_000_000

    def profit_at(steps: int) -> float:
        px = grid.price(start + side * steps)
        return _valid_cash(cash_fn, side, lots, entry, px)

    # Probe 10 ticks to estimate slope safely
    probe = min(max_steps, 10)
    p_probe = profit_at(probe)
    if p_probe <= 0.0:
        raise OrderBlock("non_positive_tick_profit")
    hi = max(1, min(max_steps, int(math.ceil(probe * (goal / p_probe))) + 2))
    while profit_at(hi) + 1e-9 < goal:
        if hi >= max_steps:
            raise OrderBlock("unreachable_cash_target")
        hi = min(max_steps, hi * 2)

    lo = 0
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if profit_at(mid) + 1e-9 >= goal:
            hi = mid
        else:
            lo = mid

    tp_px = grid.price(start + side * hi)
    return tp_px, spread_usd, profit_at(hi)


@dataclass(frozen=True, slots=True)
class OrderPlan:
    side: int
    zone: EntryZone
    lots: float
    entry: float
    raw_chart_sl: float
    sl: float
    tp: float
    spread_buffer_price: float
    risk_usd: float | None
    reward_usd: float | None
    rr_ratio: float


def compute_line_reaction_plan(
    grid: Grid,
    side: int,
    zone: EntryZone,
    lots: float,
    bid: float,
    ask: float,
    ema_slow: float,
    touch_extreme: float,
    atr: float,
    risk_cfg: RiskConfig,
    sym_cfg: SymbolProfile,
    cash_fn: Callable[[int, float, float, float], float] | None = None,
    *,
    draw_on_liquidity: float | None = None,
) -> OrderPlan:
    """Compute tight structural line-invalidation SL & non-exaggerated TP on the broker grid."""
    if side not in (-1, 1):
        raise OrderBlock("invalid_side")
    if not math.isfinite(atr) or atr <= 0.0:
        raise OrderBlock("invalid_atr")
    grid.validate_volume(lots)
    spread_dec = quote_spread(bid, ask)
    if sym_cfg.max_spread is not None and float(spread_dec) > sym_cfg.max_spread:
        raise OrderBlock(f"spread_exceeds_max_{float(spread_dec):.6f}_gt_{sym_cfg.max_spread}")

    entry = ask if side == 1 else bid
    chart_entry = bid  # chart OHLC is Bid

    min_dist = risk_cfg.min_sl_atr * atr
    if zone == "SWEEP_EMA" or risk_cfg.sl_mode == "sweep_wick_invalidation":
        # Tight structural invalidation right past the tip of the sweep rejection wick!
        # Once price breaks beyond that sweep wick tip, institutional absorption has failed.
        max_dist = max(min_dist, risk_cfg.max_sl_atr * atr)
        anchor = touch_extreme if touch_extreme > 0.0 else ema_slow
        raw_dist = (
            ((chart_entry - anchor) if side == 1 else (anchor - chart_entry))
            + risk_cfg.sl_buffer_atr * atr
        )
    elif risk_cfg.sl_mode == "tight_invalidation" and zone in ("EMA9", "OB_EMA9"):
        # Tight invalidation right beyond touch-bar extreme; only extends behind EMA 21
        # when EMA 21 sits reasonably close (never bloated out to distant swings!).
        max_dist = max(min_dist, risk_cfg.max_ema9_sl_atr * atr)
        if side == 1:
            touch_anchor = touch_extreme if touch_extreme > 0.0 else ema_slow
            touch_dist = (chart_entry - touch_anchor) + risk_cfg.sl_buffer_atr * atr
            ema_dist = (chart_entry - ema_slow) + 0.12 * atr if ema_slow < chart_entry else 0.0
        else:
            touch_anchor = touch_extreme if touch_extreme > 0.0 else ema_slow
            touch_dist = (touch_anchor - chart_entry) + risk_cfg.sl_buffer_atr * atr
            ema_dist = (ema_slow - chart_entry) + 0.12 * atr if ema_slow > chart_entry else 0.0
        raw_dist = max(touch_dist, min(ema_dist, max_dist))
    else:
        # EMA 21 defense or legacy ema21_anchor mode: beyond BOTH touch extreme & EMA 21
        max_dist = max(min_dist, risk_cfg.max_sl_atr * atr)
        if side == 1:
            anchor = min(touch_extreme, ema_slow) if touch_extreme > 0.0 else ema_slow
            raw_dist = (chart_entry - anchor) + risk_cfg.sl_buffer_atr * atr
        else:
            anchor = max(touch_extreme, ema_slow) if touch_extreme > 0.0 else ema_slow
            raw_dist = (anchor - chart_entry) + risk_cfg.sl_buffer_atr * atr

    sl_dist = max(min_dist, min(max_dist, raw_dist))

    raw_chart_sl = round((chart_entry - sl_dist) if side == 1 else (chart_entry + sl_dist), grid.digits + 2)
    sl, spread_buf = spread_adjusted_stop(grid, side, raw_chart_sl, bid, ask)

    # Enforce broker minimum stops distance
    min_stop_gap = max(grid.stops_gap, grid.tick)
    if side == 1 and (bid - sl) < min_stop_gap:
        sl = grid.snap(bid - min_stop_gap, up=False)
    elif side == -1 and (sl - ask) < min_stop_gap:
        sl = grid.snap(ask + min_stop_gap, up=True)

    if (side == 1 and sl >= entry) or (side == -1 and sl <= entry) or sl <= 0.0:
        raise OrderBlock("stop_not_on_protective_side")

    eff_risk_price = abs(entry - sl)
    reward_usd: float | None = None
    risk_usd: float | None = None

    if risk_cfg.tp_mode == "cash_usd":
        if cash_fn is None:
            raise OrderBlock("cash_fn_required_for_cash_usd_tp")
        tp, _sp_usd, reward_usd = solve_cash_tp(
            grid, side, lots, bid, ask, sym_cfg.target_usd, cash_fn
        )
    elif risk_cfg.tp_mode == "structure_capped":
        # Non-exaggerated target: aim just ahead of the nearest structural liquidity pool
        # when it lies within realistic [min_tp_rr, max_tp_rr], else clamp cleanly!
        target_rr = risk_cfg.tp_rr
        if draw_on_liquidity is not None and eff_risk_price > 0.0:
            raw_draw_dist = (
                (draw_on_liquidity - entry - 0.05 * atr)
                if side == 1
                else (entry - draw_on_liquidity - 0.05 * atr)
            )
            if raw_draw_dist > 0.0:
                draw_rr = raw_draw_dist / eff_risk_price
                target_rr = max(risk_cfg.min_tp_rr, min(risk_cfg.max_tp_rr, draw_rr))
        raw_tp = entry + side * (eff_risk_price * target_rr)
        tp = grid.snap(raw_tp, up=(side == 1))
    else:
        raw_tp = entry + side * (eff_risk_price * risk_cfg.tp_rr)
        tp = grid.snap(raw_tp, up=(side == 1))

    if side == 1 and (tp - ask) < min_stop_gap:
        tp = grid.snap(ask + min_stop_gap, up=True)
    elif side == -1 and (bid - tp) < min_stop_gap:
        tp = grid.snap(bid - min_stop_gap, up=False)

    if (side == 1 and tp <= entry) or (side == -1 and tp >= entry) or tp <= 0.0:
        raise OrderBlock("tp_not_on_favorable_side")

    if cash_fn is not None:
        try:
            risk_usd = abs(_valid_cash(cash_fn, side, lots, entry, sl))
            if reward_usd is None:
                reward_usd = _valid_cash(cash_fn, side, lots, entry, tp)
        except OrderBlock:
            risk_usd = None

    rr = abs(tp - entry) / eff_risk_price if eff_risk_price > 0.0 else 0.0
    return OrderPlan(
        side=side,
        zone=zone,
        lots=lots,
        entry=round(entry, grid.digits),
        raw_chart_sl=round(raw_chart_sl, grid.digits),
        sl=sl,
        tp=tp,
        spread_buffer_price=spread_buf,
        risk_usd=round(risk_usd, 2) if risk_usd is not None else None,
        reward_usd=round(reward_usd, 2) if reward_usd is not None else None,
        rr_ratio=round(rr, 3),
    )
