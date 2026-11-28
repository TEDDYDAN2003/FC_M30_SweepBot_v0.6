"""Causal indicator math & Internal Market Structure matching FC_ImpulseDisplacement_Pro v1.11.

Zero look-ahead bias: closed bars drive Internal Market Structure (BOS/CHoCH),
EMA(9/21/50), Wilder ATR(14), Wilder ADX(14), BB/KC Squeeze, and Major-Leg Fibonacci.
Live tick projections of EMA 9/21 are pure read-only helpers that never mutate closed state.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from typing import Sequence

import numpy as np

from .config import FibonacciConfig, IndicatorConfig

CLASSIC_FIB_LEVELS: tuple[float, ...] = (0.236, 0.382, 0.500, 0.618, 0.786)


@dataclass(frozen=True, slots=True)
class Bar:
    t: int  # bar open timestamp (epoch seconds)
    o: float
    h: float
    l: float
    c: float
    v: float = 0.0

    @property
    def range(self) -> float:
        return max(0.0, self.h - self.l)

    @property
    def body(self) -> float:
        return abs(self.c - self.o)

    @property
    def is_bull(self) -> bool:
        return self.c > self.o

    @property
    def is_bear(self) -> bool:
        return self.c < self.o

    @property
    def upper_wick_ratio(self) -> float:
        r = self.range
        return (self.h - max(self.o, self.c)) / r if r > 0.0 else 0.0

    @property
    def lower_wick_ratio(self) -> float:
        r = self.range
        return (min(self.o, self.c) - self.l) / r if r > 0.0 else 0.0

    @property
    def clv_bull(self) -> float:
        r = self.range
        return (self.c - self.l) / r if r > 0.0 else 0.5

    @property
    def clv_bear(self) -> float:
        r = self.range
        return (self.h - self.c) / r if r > 0.0 else 0.5


@dataclass(frozen=True, slots=True)
class Pivot:
    price: float
    bar_s: int
    known_s: int


@dataclass(frozen=True, slots=True)
class StructView:
    closed_s: int | None = None
    bias: int = 0            # +1 Bullish, -1 Bearish, 0 Neutral/Init
    event_code: int = 0      # +-1 BOS, +-2 CHoCH (MSS), +-3 INIT
    broken: Pivot | None = None
    guard: Pivot | None = None
    leg_tip: Pivot | None = None
    last_choch_s: int | None = None

    @property
    def is_choch(self) -> bool:
        return abs(self.event_code) == 2

    @property
    def phase(self) -> str:
        return {1: "BULL", -1: "BEAR", 0: "INIT"}[self.bias]


class InternalStructure:
    """Exact causal Internal Market Structure engine (BOS / CHoCH / INIT / protected guard).

    Matches both FC_ImpulseDisplacement_Pro.mq5 (StructStepCore) and moneyprinterbot's
    InternalStructure without any look-ahead.
    """

    def __init__(self, depth: int = 3) -> None:
        self.depth = max(1, int(depth))
        self.history: deque[Bar] = deque(maxlen=2 * self.depth + 1)
        self.view = StructView()
        self.hi: Pivot | None = None
        self.lo: Pivot | None = None
        self.last_h: Pivot | None = None
        self.last_l: Pivot | None = None
        self.pull_l: Pivot | None = None
        self.pull_h: Pivot | None = None
        self.guard: Pivot | None = None
        self.leg_tip: Pivot | None = None
        self.last_break: float | None = None
        self.leg_start: int | None = None
        self.leg_origin: int | None = None
        self.break_window: int | None = None
        self.has_hi = False
        self.has_lo = False
        self.has_pull_h = False
        self.has_pull_l = False
        self.last_choch_s: int | None = None

    def update(self, bar: Bar, closed_s: int) -> StructView:
        if self.history and bar.t <= self.history[-1].t:
            raise ValueError("InternalStructure requires strictly increasing bar timestamps.")
        self.history.append(bar)
        span = list(self.history)
        pt = span[-1 - self.depth].t if len(span) > self.depth else None
        ph: Pivot | None = None
        pl: Pivot | None = None

        if len(span) == self.history.maxlen:
            s = self.depth
            mid = span[s]
            left = span[:s]
            right = span[s + 1 :]
            if all(mid.h >= q.h for q in left) and all(mid.h > q.h for q in right):
                ph = Pivot(mid.h, mid.t, closed_s)
            if all(mid.l <= q.l for q in left) and all(mid.l < q.l for q in right):
                pl = Pivot(mid.l, mid.t, closed_s)

        d = self.view.bias
        ev = 0
        level: Pivot | None = None

        if d != 0 and self.guard is not None and d * (bar.c - self.guard.price) < 0.0:
            ev = -2 * d
            level = self.guard
            self.guard = self.leg_tip
        elif (
            d >= 0
            and self.hi is not None
            and bar.c > self.hi.price
            and (d == 1 or (self.last_l is not None and self.last_l.price < bar.c))
        ):
            ev = 3 if d == 0 else 1
            level = self.hi
            if d == 0 or (
                self.pull_l is not None
                and (self.guard is None or self.pull_l.price > self.guard.price)
            ):
                self.guard = self.pull_l or self.last_l
        elif (
            d <= 0
            and self.lo is not None
            and bar.c < self.lo.price
            and (d == -1 or (self.last_h is not None and self.last_h.price > bar.c))
        ):
            ev = -3 if d == 0 else -1
            level = self.lo
            if d == 0 or (
                self.pull_h is not None
                and (self.guard is None or self.pull_h.price < self.guard.price)
            ):
                self.guard = self.pull_h or self.last_h

        if ev != 0 and level is not None:
            d = 1 if ev > 0 else -1
            self.last_break = level.price
            self.leg_start = bar.t
            self.leg_origin = level.bar_s
            self.break_window = pt
            self.hi = self.lo = self.pull_l = self.pull_h = None
            self.has_hi = self.has_lo = self.has_pull_h = self.has_pull_l = False
            self.leg_tip = Pivot(bar.h if d == 1 else bar.l, bar.t, closed_s)
            if abs(ev) == 2:
                self.last_choch_s = closed_s
        elif d != 0:
            x = bar.h if d == 1 else bar.l
            if self.leg_tip is None or d * (x - self.leg_tip.price) >= 0.0:
                self.leg_tip = Pivot(x, bar.t, closed_s)

        in_leg = self.leg_start is None or (pt is not None and pt >= self.leg_start)
        in_window = (
            self.break_window is not None
            and pt is not None
            and pt >= self.break_window
            and (self.leg_origin is None or pt > self.leg_origin)
        )

        if ph is not None:
            self.last_h = ph
            if (
                d > 0
                and self.pull_l is not None
                and pt is not None
                and pt > self.pull_l.bar_s
                and (self.guard is None or self.pull_l.price > self.guard.price)
            ):
                self.guard = self.pull_l
            beyond = self.last_break is None or ph.price > self.last_break
            across_break = (
                d > 0
                and self.hi is None
                and self.last_break is not None
                and beyond
                and in_window
            )
            if (
                (in_leg or across_break)
                and d >= 0
                and beyond
                and (self.hi is None or ph.price >= self.hi.price)
            ):
                self.has_hi = True
                self.hi = ph
                self.pull_l = None
                self.has_pull_l = False
            if (
                in_leg
                and d <= 0
                and self.lo is not None
                and pt is not None
                and pt > self.lo.bar_s
                and (self.pull_h is None or ph.price >= self.pull_h.price)
            ):
                if d < 0:
                    self.has_pull_h = True
                    self.has_lo = False
                self.pull_h = ph

        if pl is not None:
            self.last_l = pl
            if (
                d < 0
                and self.pull_h is not None
                and pt is not None
                and pt > self.pull_h.bar_s
                and (self.guard is None or self.pull_h.price < self.guard.price)
            ):
                self.guard = self.pull_h
            beyond = self.last_break is None or pl.price < self.last_break
            across_break = (
                d < 0
                and self.lo is None
                and self.last_break is not None
                and beyond
                and in_window
            )
            if (
                (in_leg or across_break)
                and d <= 0
                and beyond
                and (self.lo is None or pl.price <= self.lo.price)
            ):
                self.has_lo = True
                self.lo = pl
                self.pull_h = None
                self.has_pull_h = False
            if (
                in_leg
                and d >= 0
                and self.hi is not None
                and pt is not None
                and pt > self.hi.bar_s
                and (self.pull_l is None or pl.price <= self.pull_l.price)
            ):
                if d > 0:
                    self.has_pull_l = True
                    self.has_hi = False
                self.pull_l = pl

        self.view = StructView(
            closed_s=closed_s,
            bias=d,
            event_code=ev,
            broken=level,
            guard=self.guard,
            leg_tip=self.leg_tip,
            last_choch_s=self.last_choch_s,
        )
        return self.view


def calc_ema(values: np.ndarray, period: int) -> np.ndarray:
    n = len(values)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < period or period < 1:
        return out
    alpha = 2.0 / (period + 1.0)
    out[period - 1] = float(np.mean(values[:period]))
    for i in range(period, n):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def project_live_ema(prev_closed_ema: float, live_price: float, period: int) -> float:
    """Project forming-bar EMA value using current tick price without mutating closed EMA."""
    alpha = 2.0 / (period + 1.0)
    return alpha * live_price + (1.0 - alpha) * prev_closed_ema


def calc_wilder_atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int) -> np.ndarray:
    n = len(close)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < period + 1:
        return out
    tr = np.empty(n, dtype=np.float64)
    tr[0] = high[0] - low[0]
    for i in range(1, n):
        tr[i] = max(
            high[i] - low[i],
            abs(high[i] - close[i - 1]),
            abs(low[i] - close[i - 1]),
        )
    out[period] = float(np.mean(tr[1 : period + 1]))
    for i in range(period + 1, n):
        out[i] = ((period - 1.0) * out[i - 1] + tr[i]) / period
    return out


def calc_wilder_adx(high: np.ndarray, low: np.ndarray, close: np.ndarray, period: int) -> np.ndarray:
    n = len(close)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < 2 * period + 1:
        return out

    tr = np.zeros(n, dtype=np.float64)
    pdm = np.zeros(n, dtype=np.float64)
    ndm = np.zeros(n, dtype=np.float64)
    for i in range(1, n):
        up = high[i] - high[i - 1]
        dn = low[i - 1] - low[i]
        pdm[i] = up if (up > dn and up > 0.0) else 0.0
        ndm[i] = dn if (dn > up and dn > 0.0) else 0.0
        tr[i] = max(
            high[i] - low[i],
            abs(high[i] - close[i - 1]),
            abs(low[i] - close[i - 1]),
        )

    sm_tr = float(np.sum(tr[1 : period + 1]))
    sm_p = float(np.sum(pdm[1 : period + 1]))
    sm_n = float(np.sum(ndm[1 : period + 1]))

    dx = np.full(n, np.nan, dtype=np.float64)
    for i in range(period, n):
        if i > period:
            sm_tr = sm_tr - (sm_tr / period) + tr[i]
            sm_p = sm_p - (sm_p / period) + pdm[i]
            sm_n = sm_n - (sm_n / period) + ndm[i]
        if sm_tr <= 0.0:
            dx[i] = 0.0
            continue
        pdi = 100.0 * sm_p / sm_tr
        ndi = 100.0 * sm_n / sm_tr
        denom = pdi + ndi
        dx[i] = 100.0 * abs(pdi - ndi) / denom if denom > 0.0 else 0.0

    start = 2 * period - 1
    out[start] = float(np.nanmean(dx[period : start + 1]))
    for i in range(start + 1, n):
        out[i] = ((period - 1.0) * out[i - 1] + dx[i]) / period
    return out


def is_bb_kc_squeeze(
    close: np.ndarray,
    atr_last: float,
    bb_period: int,
    bb_dev: float,
    kc_mult: float,
) -> bool:
    if len(close) < bb_period or not math.isfinite(atr_last) or atr_last <= 0.0:
        return False
    win = close[-bb_period:]
    std = float(np.std(win, ddof=0))
    return (bb_dev * std) < (kc_mult * atr_last)


@dataclass(frozen=True, slots=True)
class FibContext:
    has_leg: bool
    leg_dir: int                 # +1 bull impulse leg, -1 bear impulse leg, 0 none
    maj_high: float | None
    maj_low: float | None
    retrace_frac: float | None   # 0.0 = at impulse tip, 0.5 = 50% pullback, 1.0 = full retrace
    nearest_fib: float | None
    pullback_valid: bool


def evaluate_trend_fibonacci(
    bars: Sequence[Bar],
    trend_dir: int,
    test_price: float,
    atr: float,
    cfg: FibonacciConfig,
    *,
    struct: StructView | None = None,
    pullback_max_override: float | None = None,
) -> FibContext:
    """Confirm pullback touching EMA sits in a valid active-wave Fibonacci retracement.

    Primary anchor: the active causal structural wave (struct.guard -> struct.leg_tip),
    matching how a discretionary trader draws Fibs on the live impulse leg (LH -> LL or HL -> HH).
    Fallback: rolling major_swing_lookback window if no active structural wave is tall enough yet.
    """
    if not cfg.enabled or trend_dir not in (-1, 1) or not math.isfinite(atr) or atr <= 0.0:
        return FibContext(False, 0, None, None, None, None, True)

    pb_max = max(cfg.pullback_max, pullback_max_override) if pullback_max_override is not None else cfg.pullback_max

    # 1. Primary: Active structural impulse wave (guard -> leg_tip)
    if (
        struct is not None
        and struct.bias == trend_dir
        and struct.guard is not None
        and struct.leg_tip is not None
    ):
        g_px = struct.guard.price
        t_px = struct.leg_tip.price
        if trend_dir == 1 and t_px > g_px and (t_px - g_px) >= 1.5 * atr:
            height = t_px - g_px
            retrace = (t_px - test_price) / height
            nearest = min(CLASSIC_FIB_LEVELS, key=lambda lvl: abs(lvl - retrace))
            valid = cfg.pullback_min <= retrace <= pb_max
            return FibContext(True, 1, t_px, g_px, round(retrace, 4), nearest, valid)
        if trend_dir == -1 and g_px > t_px and (g_px - t_px) >= 1.5 * atr:
            height = g_px - t_px
            retrace = (test_price - t_px) / height
            nearest = min(CLASSIC_FIB_LEVELS, key=lambda lvl: abs(lvl - retrace))
            valid = cfg.pullback_min <= retrace <= pb_max
            return FibContext(True, -1, g_px, t_px, round(retrace, 4), nearest, valid)

    # 2. Fallback: Rolling major impulse leg window
    n = len(bars)
    start = max(0, n - cfg.major_swing_lookback)
    sub = bars[start:]
    if len(sub) < 5:
        return FibContext(False, 0, None, None, None, None, cfg.allow_if_no_major_leg)

    hi_idx = max(range(len(sub)), key=lambda k: sub[k].h)
    lo_idx = min(range(len(sub)), key=lambda k: sub[k].l)
    maj_hi = sub[hi_idx].h
    maj_lo = sub[lo_idx].l
    height = maj_hi - maj_lo

    if height < cfg.min_major_leg_atr * atr:
        return FibContext(False, 0, maj_hi, maj_lo, None, None, cfg.allow_if_no_major_leg)

    leg_dir = 1 if hi_idx > lo_idx else (-1 if lo_idx > hi_idx else 0)
    if leg_dir != trend_dir:
        return FibContext(False, leg_dir, maj_hi, maj_lo, None, None, cfg.allow_if_no_major_leg)

    retrace = (
        (maj_hi - test_price) / height
        if trend_dir == 1
        else (test_price - maj_lo) / height
    )
    nearest = min(CLASSIC_FIB_LEVELS, key=lambda lvl: abs(lvl - retrace))
    valid = cfg.pullback_min <= retrace <= pb_max
    return FibContext(
        has_leg=True,
        leg_dir=leg_dir,
        maj_high=maj_hi,
        maj_low=maj_lo,
        retrace_frac=round(retrace, 4),
        nearest_fib=nearest,
        pullback_valid=valid,
    )


@dataclass(frozen=True, slots=True)
class IndicatorSnapshot:
    bar_index: int
    last_bar: Bar
    prev_bar: Bar
    ema_fast: float
    ema_fast_prev: float
    ema_fast_prev2: float
    ema_slow: float
    ema_slow_prev: float
    ema_slow_prev2: float
    ema_macro: float
    atr: float
    adx: float
    in_squeeze: bool
    struct: StructView
    ready: bool

    @property
    def trend_dir(self) -> int:
        """Return +1 (bullish), -1 (bearish), or 0 (non-trending / misaligned)."""
        if not self.ready or self.in_squeeze:
            return 0
        if self.struct.bias == 1 and self.ema_fast > self.ema_slow:
            return 1
        if self.struct.bias == -1 and self.ema_fast < self.ema_slow:
            return -1
        return 0


def compute_snapshot(
    closed_bars: Sequence[Bar],
    bar_seconds: int,
    cfg: IndicatorConfig,
) -> IndicatorSnapshot | None:
    """Compute strictly causal closed-bar indicators and Internal Market Structure."""
    min_req = max(cfg.ema_macro + 3, 2 * cfg.adx_period + 3, 2 * cfg.swing_depth + 5)
    if len(closed_bars) < min_req:
        return None

    high = np.array([b.h for b in closed_bars], dtype=np.float64)
    low = np.array([b.l for b in closed_bars], dtype=np.float64)
    close = np.array([b.c for b in closed_bars], dtype=np.float64)

    ef = calc_ema(close, cfg.ema_fast)
    es = calc_ema(close, cfg.ema_slow)
    em = calc_ema(close, cfg.ema_macro)
    atr = calc_wilder_atr(high, low, close, cfg.atr_period)
    adx = calc_wilder_adx(high, low, close, cfg.adx_period)

    struct_engine = InternalStructure(cfg.swing_depth)
    view = StructView()
    for b in closed_bars:
        view = struct_engine.update(b, b.t + bar_seconds)

    i = len(closed_bars) - 1
    vals = (ef[i], ef[i - 1], ef[i - 2], es[i], es[i - 1], es[i - 2], em[i], atr[i], adx[i])
    ready = all(math.isfinite(x) for x in vals) and atr[i] > 0.0
    squeeze = is_bb_kc_squeeze(close, float(atr[i]), cfg.bb_period, cfg.bb_dev, cfg.kc_mult)

    return IndicatorSnapshot(
        bar_index=i,
        last_bar=closed_bars[i],
        prev_bar=closed_bars[i - 1],
        ema_fast=float(ef[i]),
        ema_fast_prev=float(ef[i - 1]),
        ema_fast_prev2=float(ef[i - 2]),
        ema_slow=float(es[i]),
        ema_slow_prev=float(es[i - 1]),
        ema_slow_prev2=float(es[i - 2]),
        ema_macro=float(em[i]),
        atr=float(atr[i]),
        adx=float(adx[i]),
        in_squeeze=squeeze,
        struct=view,
        ready=ready,
    )
