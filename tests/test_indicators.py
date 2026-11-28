"""Unit tests for causal indicators, Internal Market Structure & Fibonacci evaluation."""

from __future__ import annotations

import math
import numpy as np

from lrbot.config import FibonacciConfig, IndicatorConfig
from lrbot.indicators import (
    Bar,
    InternalStructure,
    calc_ema,
    calc_wilder_adx,
    calc_wilder_atr,
    compute_snapshot,
    evaluate_trend_fibonacci,
    project_live_ema,
)


def _make_downtrend_bars(n: int = 90, start_px: float = 212.0, step_s: int = 900) -> list[Bar]:
    """Deterministic GBPJPY-style downtrend with clean swing highs/lows (LH -> LL -> BOS v)."""
    bars: list[Bar] = []
    px = start_px
    t0 = 1_700_000_000
    # Create wave pattern: drops 10 bars, pulls back 4 bars, repeats -> establishes BEAR Internal Structure
    for i in range(n):
        phase = i % 14
        if phase < 10:
            delta = -0.14
        else:
            delta = +0.16
        o = px
        c = px + delta
        h = max(o, c) + 0.05
        l = min(o, c) - 0.05
        bars.append(Bar(t=t0 + i * step_s, o=o, h=h, l=l, c=c, v=150.0))
        px = c
    return bars


def _make_uptrend_bars(n: int = 90, start_px: float = 205.0, step_s: int = 900) -> list[Bar]:
    bars: list[Bar] = []
    px = start_px
    t0 = 1_700_000_000
    for i in range(n):
        phase = i % 14
        delta = +0.14 if phase < 10 else -0.16
        o = px
        c = px + delta
        h = max(o, c) + 0.05
        l = min(o, c) - 0.05
        bars.append(Bar(t=t0 + i * step_s, o=o, h=h, l=l, c=c, v=150.0))
        px = c
    return bars


def test_causal_ema_atr_adx_and_live_projection():
    bars = _make_downtrend_bars(80)
    high = np.array([b.h for b in bars])
    low = np.array([b.l for b in bars])
    close = np.array([b.c for b in bars])

    ef = calc_ema(close, 9)
    es = calc_ema(close, 21)
    atr = calc_wilder_atr(high, low, close, 14)
    adx = calc_wilder_adx(high, low, close, 14)

    assert math.isfinite(ef[-1]) and math.isfinite(es[-1])
    assert ef[-1] < es[-1]
    assert atr[-1] > 0.0
    assert adx[-1] > 14.0

    # Live projection must move toward live price without mutating array
    ef_before = float(ef[-1])
    proj = project_live_ema(ef_before, ef_before + 1.0, 9)
    assert proj > ef_before
    assert float(ef[-1]) == ef_before


def test_internal_structure_detects_bear_bos_and_bull_choch_causally():
    bars = _make_downtrend_bars(70)
    st = InternalStructure(depth=3)
    last_view = None
    for b in bars:
        last_view = st.update(b, b.t + 900)
    assert last_view is not None
    assert last_view.bias == -1
    assert last_view.guard is not None

    # Now blast sharply upward past the protected structural guard -> must trigger CHoCH ^ (+2)!
    guard_px = last_view.guard.price
    last_bar = bars[-1]
    choch_bar = Bar(
        t=last_bar.t + 900,
        o=last_bar.c,
        h=guard_px + 0.80,
        l=last_bar.c - 0.05,
        c=guard_px + 0.60,
    )
    v_choch = st.update(choch_bar, choch_bar.t + 900)
    assert v_choch.event_code == 2
    assert v_choch.is_choch
    assert v_choch.bias == 1


def test_snapshot_and_fibonacci_pullback_validation():
    bars = _make_downtrend_bars(90)
    snap = compute_snapshot(bars, 900, IndicatorConfig())
    assert snap is not None and snap.ready
    assert snap.struct.bias == -1
    assert snap.trend_dir == -1

    # Compute valid 50% Fib pullback vs excessive 90% deep retrace
    sub = bars[-40:]
    maj_hi = max(b.h for b in sub)
    maj_lo = min(b.l for b in sub)
    mid_px = maj_lo + 0.50 * (maj_hi - maj_lo)
    too_deep_px = maj_lo + 0.90 * (maj_hi - maj_lo)

    fib_ok = evaluate_trend_fibonacci(bars, -1, mid_px, snap.atr, FibonacciConfig())
    assert fib_ok.has_leg
    assert fib_ok.pullback_valid
    assert fib_ok.nearest_fib == 0.500

    fib_bad = evaluate_trend_fibonacci(bars, -1, too_deep_px, snap.atr, FibonacciConfig())
    assert fib_bad.has_leg
    assert not fib_bad.pullback_valid


def test_uptrend_snapshot_symmetry():
    bars = _make_uptrend_bars(90)
    snap = compute_snapshot(bars, 900, IndicatorConfig())
    assert snap is not None and snap.ready
    assert snap.struct.bias == 1
    assert snap.trend_dir == 1
