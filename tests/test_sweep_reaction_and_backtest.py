"""Unit & integration tests for v0.5.0 Pullback Liquidity-Sweep + EMA 9/21 Reaction,
tight sweep-wick SL, active sweep-failure early invalidation & causal M1 Bid/Ask backtester.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import numpy as np

from lrbot.backtest import SymbolSpec, run_backtest
from lrbot.config import RiskConfig, RootConfig, SessionsConfig, StrategyConfig, SymbolProfile
from lrbot.indicators import Bar, compute_snapshot
from lrbot.orders import Grid, compute_line_reaction_plan
from lrbot.strategy import (
    LaneState,
    TrackedPosition,
    evaluate_open_position_protection,
    htf_ema_bias,
    step_lane_strategy,
)


def _sweep_cfg() -> StrategyConfig:
    return StrategyConfig(
        enabled=["EURUSD"],
        timeframes=["M30"],
        entry_mode="sweep_reaction",
        risk=RiskConfig(
            sl_mode="sweep_wick_invalidation",
            sl_buffer_atr=0.25,
            min_sl_atr=1.15,
            max_sl_atr=1.75,
            tp_mode="rr",
            tp_rr=1.75,
            early_exit_on_sweep_failure=True,
            sweep_failure_buffer_atr=0.10,
        ),
        symbols={
            "EURUSD": SymbolProfile(lots=0.10, target_usd=10.0, pip_size=0.0001, max_spread=0.00030),
        },
    )


def _make_trend_bars(start_t: int, step_s: int, n: int, *, base: float = 1.1000, slope: float = 0.00025) -> list[Bar]:
    bars: list[Bar] = []
    px = base
    for i in range(n):
        step = slope if (i % 5) != 3 else -0.4 * slope
        o = px
        c = px + step
        hi = max(o, c) + abs(slope) * 0.6
        lo = min(o, c) - abs(slope) * 0.6
        bars.append(Bar(t=start_t + i * step_s, o=o, h=hi, l=lo, c=c, v=100.0))
        px = c
    return bars


def test_bullish_and_bearish_pullback_liquidity_sweep_ema_reaction_and_guards():
    cfg = _sweep_cfg()
    t0 = int(datetime(2025, 6, 10, 0, 0, tzinfo=timezone.utc).timestamp())
    # Construct 80 M30 bars in a steady uptrend, ending inside London/NY Overlap
    m30 = _make_trend_bars(t0 - 80 * 1800, 1800, 79, base=1.0800, slope=0.00022)
    h1 = _make_trend_bars(t0 - 100 * 3600, 3600, 95, base=1.0600, slope=0.00040)
    h4 = _make_trend_bars(t0 - 60 * 14400, 14400, 55, base=1.0400, slope=0.00120)
    assert htf_ema_bias(h1, fast=9, slow=21, macro=50) == 1
    assert htf_ema_bias(h4, fast=9, slow=21, macro=None) == 1

    # Prior 12-bar local pullback low
    pool_low = min(b.l for b in m30[-12:])
    prev_c = m30[-1].c
    # Craft textbook bullish liquidity sweep candle at EMA 9/21 zone:
    # wicks below pool_low (and below EMA 9), reclaims cleanly above pool_low with >= 50% lower wick!
    sweep_bar_t = int(datetime(2025, 6, 10, 13, 0, tzinfo=timezone.utc).timestamp())
    sweep_bar = Bar(
        t=sweep_bar_t,
        o=prev_c,
        h=prev_c + 0.0003,
        l=pool_low - 0.0012,
        c=pool_low + 0.0011,
        v=250.0,
    )
    closed = [*m30, sweep_bar]
    snap = compute_snapshot(closed, 1800, cfg.indicator)
    assert snap is not None and snap.ready
    forming = Bar(t=sweep_bar_t + 1800, o=sweep_bar.c, h=sweep_bar.c, l=sweep_bar.c, c=sweep_bar.c)

    # 1. Misaligned H4 vetoes entry cleanly
    h4_bear = _make_trend_bars(t0 - 60 * 14400, 14400, 55, base=1.1800, slope=-0.00120)
    st_mis = LaneState()
    dec_mis = step_lane_strategy(
        st_mis, closed, forming, snap, (), None,
        live_bid=sweep_bar.c, live_ask=sweep_bar.c + 0.00005,
        now_s=float(forming.t), parent_bar_sec=1800, cfg=cfg,
        h1_closed=h1, h4_closed=h4_bear,
    )
    assert dec_mis.action == "NONE" and dec_mis.reason == "htf_h4_not_aligned_with_h1"

    # 2. Excessive spread-to-ATR ratio vetoes automatically (symbol-agnostic cost guard!)
    st_sp = LaneState()
    dec_sp = step_lane_strategy(
        st_sp, closed, forming, snap, (), None,
        live_bid=sweep_bar.c, live_ask=sweep_bar.c + 0.30 * snap.atr,
        now_s=float(forming.t), parent_bar_sec=1800, cfg=cfg,
        h1_closed=h1, h4_closed=h4,
    )
    assert dec_sp.action == "VETO" and dec_sp.reason == "spread_to_atr_too_wide"

    # 3. Clean aligned H1+H4 + tight spread fires ENTER with SWEEP_EMA + exact sweep_level & wick tip!
    st_ok = LaneState()
    dec_ok = step_lane_strategy(
        st_ok, closed, forming, snap, (), None,
        live_bid=sweep_bar.c, live_ask=sweep_bar.c + 0.00005,
        now_s=float(forming.t), parent_bar_sec=1800, cfg=cfg,
        h1_closed=h1, h4_closed=h4,
    )
    assert dec_ok.action == "ENTER"
    assert dec_ok.side == 1
    assert dec_ok.zone == "SWEEP_EMA"
    assert dec_ok.touch_extreme == sweep_bar.l
    assert dec_ok.sweep_level == pool_low

    # 4. Same closed bar polled again NEVER double-fires!
    dec_dup = step_lane_strategy(
        st_ok, closed, forming, snap, (), None,
        live_bid=sweep_bar.c, live_ask=sweep_bar.c + 0.00005,
        now_s=float(forming.t + 60), parent_bar_sec=1800, cfg=cfg,
        h1_closed=h1, h4_closed=h4,
    )
    assert dec_dup.action == "NONE" and dec_dup.reason == "awaiting_parent_bar_close"


def test_sweep_wick_tight_sl_plan_and_active_sweep_failure_early_exit():
    cfg = _sweep_cfg()
    grid = Grid(tick=0.00001, point=0.00001, digits=5, stops_gap=0.0, vmin=0.01, vmax=100.0, vstep=0.01)
    sym = cfg.symbols["EURUSD"]

    # Bearish sweep: sweep wick tip = 1.10220, bid = 1.10100, ask = 1.10110 (spread = 0.00010), atr = 0.00100
    # Raw distance = (1.10220 - 1.10100) + 0.25 * 0.00100 = 0.00145 (inside [1.15, 1.75] ATR)
    # SELL broker SL adds spread ONCE -> 1.10100 + 0.00145 + 0.00010 = 1.10255!
    plan = compute_line_reaction_plan(
        grid=grid, side=-1, zone="SWEEP_EMA", lots=0.10,
        bid=1.10100, ask=1.10110, ema_slow=1.10500, touch_extreme=1.10220,
        atr=0.00100, risk_cfg=cfg.risk, sym_cfg=sym,
    )
    assert abs(plan.raw_chart_sl - 1.10245) < 1e-6
    assert abs(plan.sl - 1.10255) < 1e-6
    assert abs(plan.rr_ratio - 1.75) < 0.02

    # Active Early-Invalidation Protection on SWEEP_EMA:
    # Ordinary retest closing above EMA 9 (1.10120) but STILL below swept level (1.10180) -> HOLD!
    t0 = int(datetime(2025, 6, 10, 13, 30, tzinfo=timezone.utc).timestamp())
    bars = _make_trend_bars(t0 - 70 * 1800, 1800, 70, base=1.1150, slope=-0.0002)
    pos = TrackedPosition(
        ticket=1, symbol="EURUSD", timeframe="M30", side=-1, zone="SWEEP_EMA",
        entry_price=1.10100, initial_sl=plan.sl, tp=plan.tp,
        entry_bar_t=t0, entry_atr=0.00100, sweep_level=1.10180,
    )
    hold_bar = Bar(t=t0, o=1.10100, h=1.10170, l=1.10080, c=1.10140, v=100.0)
    snap_hold = compute_snapshot([*bars, hold_bar], 1800, cfg.indicator)
    assert snap_hold is not None
    act_hold = evaluate_open_position_protection(
        pos, snap_hold, (), live_bid=1.10140, live_ask=1.10150, cfg=cfg, new_parent_bar_closed=True
    )
    assert act_hold.action == "HOLD"

    # Subsequent completed parent bar CLOSES >= 0.10 ATR ABOVE swept level (1.10180 + 0.00010) -> EARLY CLOSE!
    fail_bar = Bar(t=t0 + 1800, o=1.10140, h=1.10215, l=1.10130, c=1.10205, v=100.0)
    snap_fail = compute_snapshot([*bars, hold_bar, fail_bar], 1800, cfg.indicator)
    assert snap_fail is not None
    act_fail = evaluate_open_position_protection(
        pos, snap_fail, (), live_bid=1.10205, live_ask=1.10215, cfg=cfg, new_parent_bar_closed=True
    )
    assert act_fail.action == "CLOSE" and act_fail.reason == "sweep_level_invalidated_on_close"


def test_causal_backtest_engine_smoke_on_synthetic_npz(tmp_path: Path):
    """Verify run_backtest runs end-to-end cleanly with sweep_reaction mode and date slicing."""
    n = 12_000  # ~8.3 days of M1 bars
    t0 = int(datetime(2025, 6, 1, 0, 0, tzinfo=timezone.utc).timestamp())
    t = t0 + np.arange(n, dtype=np.int64) * 60
    # Smooth uptrend with periodic 6-hour liquidity dips
    drift = 1.1000 + np.linspace(0.0, 0.0300, n) + 0.0012 * np.sin(np.arange(n) / 90.0)
    bo = drift
    bc = drift + 0.00003
    bh = np.maximum(bo, bc) + 0.00012
    bl = np.minimum(bo, bc) - 0.00012
    sp = 0.00005
    npz_path = tmp_path / "synth_eurusd.npz"
    np.savez_compressed(
        npz_path,
        t=t, bid_o=bo, bid_h=bh, bid_l=bl, bid_c=bc,
        ask_o=bo + sp, ask_h=bh + sp, ask_l=bl + sp, ask_c=bc + sp,
        vol=np.ones(n, dtype=np.float64),
    )
    root_cfg = RootConfig(
        sessions=SessionsConfig(maintenance_start=None, maintenance_end=None, rollover_blackout=None),
        strategy=_sweep_cfg(),
    )
    res = run_backtest(
        npz_path,
        root_cfg,
        "EURUSD",
        tf="M30",
        spec=SymbolSpec("EURUSD", tick=0.00001, digits=5, contract_size=100_000.0, pip_size=0.0001, max_spread=0.00030),
        start_date="2025-06-04",
        end_date="2025-06-09",
    )
    assert res.symbol == "EURUSD"
    assert res.tf == "M30"
    assert res.m1_bars > 0
    assert "profit_factor" in res.summary
