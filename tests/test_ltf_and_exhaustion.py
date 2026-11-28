"""v0.3.0 regression tests driven by the GBPJPYm M15 + M1 real-chart case study.

Covers:
1. Continuous causal M1 Internal Market Structure + EMA 9/21 stack guard:
   - V-bottom bullish M1 reversal vetoes M15 SELL setup (never fight active M1 reversal).
   - Crisp bearish M1 continuation confirms SELL entry cleanly before momentum ends.
   - Tight M1 BB/KC squeeze waits instead of forcing a choppy entry.
2. Aligned Order Block Reaction Bridge (`OB_EMA9`):
   - Unmitigated aligned Bearish OB just below EMA 9 triggers `OB_EMA9` LTF watch,
     executes with valid SL/TP, and receives identical EMA 9 disrespect/fakeout protection.
   - Comment round-trip parsing (`LR4_M15_OB_EMA9`) in `Desk.reconcile_positions()`.
3. Momentum-Decay / Stale-Pullback Expiration Guard:
   - Never invent a late trade when >= 6 parent bars have drifted after the extreme.
4. Climax Opposing-Wick Absorption & LL/HH Sweep-Without-Close Distinction:
   - Detects wick-only sweep below prior LL without close + large absorption lower wick.
   - Demands strict M1 structural + EMA alignment before confirming entry.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from lrbot.config import RootConfig, StrategyConfig, SymbolProfile
from lrbot.desk import Desk
from lrbot.indicators import Bar, compute_snapshot
from lrbot.ltf import analyze_ltf_structure
from lrbot.orders import Grid, compute_line_reaction_plan
from lrbot.smc import (
    OrderBlock,
    compute_smc_context,
    evaluate_entry_surroundings,
    find_aligned_ob_bridge_touch,
)
from lrbot.strategy import (
    LaneState,
    TrackedPosition,
    evaluate_open_position_protection,
    step_lane_strategy,
)
from tests.test_strategy_scenarios import (
    _cfg,
    _downtrend_series,
    _premium_ema9_touch_high,
)


def _m1_series_from_deltas(
    t_end: int,
    start_px: float,
    deltas: list[float],
    *,
    wick: float = 0.01,
) -> list[Bar]:
    t0 = t_end - len(deltas) * 60
    px = start_px
    out: list[Bar] = []
    for i, d in enumerate(deltas):
        o = px
        c = px + d
        out.append(Bar(t=t0 + i * 60, o=o, h=max(o, c) + wick, l=min(o, c) - wick, c=c, v=25.0))
        px = c
    return out


def _m1_bullish_v_reversal(t_end: int, target_px: float) -> list[Bar]:
    """M1 drops, forms a V-bottom, then breaks structurally UP with M1 EMA 9 > EMA 21."""
    # First 30 bars grind down, then 30 bars rally in higher highs/higher lows!
    deltas = (
        [-0.03] * 12
        + [+0.015] * 4
        + [-0.03] * 10
        + [+0.04, +0.04, +0.03, +0.03, -0.02, -0.015, +0.04, +0.045, +0.04, +0.035,
           -0.02, -0.015, +0.045, +0.04, +0.04, +0.035, -0.015, +0.04, +0.04, +0.035,
           -0.015, +0.04, +0.035, +0.035, +0.03, +0.03]
    )
    total = sum(deltas)
    return _m1_series_from_deltas(t_end, target_px - total, deltas, wick=0.008)


def _m1_bearish_continuation(t_end: int, target_px: float) -> list[Bar]:
    """M1 forms a clear LH -> LL bearish BOS wave with M1 EMA 9 < EMA 21."""
    deltas = (
        [+0.03] * 6
        + [-0.04, -0.04, -0.03]          # pivot high -> swing low 1
        + [+0.025, +0.025, +0.02]        # lower high 1 (depth=2 confirms swing low 1)
        + [-0.045, -0.045, -0.04, -0.03] # breaks swing low 1 -> bearish BOS (-1)!
        + [+0.02, +0.02, +0.02]          # lower high 2
        + [-0.04, -0.04, -0.04, -0.035]  # fresh bearish BOS (-1)!
        + [+0.02, +0.02, +0.015]         # small pullback
        + [-0.04, -0.04, -0.035, -0.035] # continues bearish cleanly
        + [+0.015, +0.015]               # tiny bounce into EMA 9
        + [-0.035, -0.035, -0.03]        # crisp bearish continuation
    )
    total = sum(deltas)
    return _m1_series_from_deltas(t_end, target_px - total, deltas, wick=0.008)


def _m1_squeeze_chop(t_end: int, anchor_px: float) -> list[Bar]:
    """Dead flat M1 compression inside BB/KC squeeze."""
    deltas = ([+0.08, -0.08] * 10) + ([+0.002, -0.002] * 25)
    total = sum(deltas)
    return _m1_series_from_deltas(t_end, anchor_px - total, deltas, wick=0.002)


def test_m1_structure_guard_vetoes_v_bottom_reversal_and_confirms_crisp_continuation():
    """Case Study (image-7.png): V-bottom M1 bullish reversal vetoes M15 SELL; crisp M1 bear continuation confirms."""
    cfg = _cfg()
    closed = _downtrend_series()
    snap = compute_snapshot(closed, 900, cfg.indicator)
    assert snap is not None and snap.trend_dir == -1

    bar_t = closed[-1].t + 900
    ef = snap.ema_fast
    touch_h = _premium_ema9_touch_high(snap)

    # --- Case A: V-bottom M1 bullish reversal under M15 SELL -> HARD VETO ---
    st_a = LaneState(last_closed_bar_t=closed[-1].t)
    forming = Bar(t=bar_t, o=closed[-1].c, h=touch_h, l=closed[-1].c - 0.02, c=ef - 0.01)
    d1 = step_lane_strategy(
        st_a, closed, forming, snap, ltf_closed=[], ltf_forming=None,
        live_bid=ef - 0.01, now_s=bar_t + 180, parent_bar_sec=900, cfg=cfg,
    )
    assert d1.action == "STATE_CHANGE" and st_a.phase == "PENDING_EARLY_LTF"

    # Even if the single latest M1 bar ticks slightly red below EMA 9, M1 structure & EMA stack are BULLISH (+1)
    m1_v = _m1_bullish_v_reversal(bar_t + 300, ef - 0.04)
    # Append one small red pullback candle after contact so raw single-bar rejection would have fired without M1 guard!
    m1_v.append(Bar(t=bar_t + 300, o=ef + 0.01, h=ef + 0.02, l=ef - 0.06, c=ef - 0.05, v=30.0))
    ltf_an_v = analyze_ltf_structure(m1_v, ef - 0.05)
    assert ltf_an_v.ready and ltf_an_v.opposing_reversal_active(-1)

    d_veto = step_lane_strategy(
        st_a, closed, forming, snap, ltf_closed=m1_v, ltf_forming=None,
        live_bid=ef - 0.05, now_s=bar_t + 360, parent_bar_sec=900, cfg=cfg,
    )
    assert d_veto.action == "VETO"
    assert d_veto.reason == "ltf_structure_and_ema_flipped_against_trend"
    assert d_veto.ltf_struct_bias == 1
    assert d_veto.ltf_ema_stack == 1
    assert st_a.phase == "IDLE"

    # --- Case B: Crisp M1 bearish continuation -> CONFIRMED ENTER ---
    st_b = LaneState(last_closed_bar_t=closed[-1].t)
    d_arm = step_lane_strategy(
        st_b, closed, forming, snap, ltf_closed=[], ltf_forming=None,
        live_bid=ef - 0.01, now_s=bar_t + 180, parent_bar_sec=900, cfg=cfg,
    )
    assert d_arm.action == "STATE_CHANGE" and st_b.phase == "PENDING_EARLY_LTF"

    m1_bear = _m1_bearish_continuation(bar_t + 300, ef - 0.05)
    m1_bear.append(Bar(t=bar_t + 300, o=ef - 0.01, h=ef + 0.01, l=ef - 0.07, c=ef - 0.06, v=35.0))
    ltf_an_b = analyze_ltf_structure(m1_bear, ef - 0.06)
    assert ltf_an_b.ready and ltf_an_b.trend_aligned(-1)

    d_enter = step_lane_strategy(
        st_b, closed, forming, snap, ltf_closed=m1_bear, ltf_forming=None,
        live_bid=ef - 0.06, now_s=bar_t + 360, parent_bar_sec=900, cfg=cfg,
    )
    assert d_enter.action == "ENTER"
    assert d_enter.side == -1
    assert d_enter.ltf_struct_bias == -1
    assert d_enter.ltf_ema_stack == -1

    # --- Case C: Tight M1 BB/KC squeeze -> WAIT (do not invent trade in chop) ---
    st_c = LaneState(last_closed_bar_t=closed[-1].t)
    step_lane_strategy(
        st_c, closed, forming, snap, ltf_closed=[], ltf_forming=None,
        live_bid=ef - 0.01, now_s=bar_t + 180, parent_bar_sec=900, cfg=cfg,
    )
    m1_sq = _m1_squeeze_chop(bar_t + 300, ef - 0.05)
    ltf_an_sq = analyze_ltf_structure(m1_sq, ef - 0.05)
    assert ltf_an_sq.ready and ltf_an_sq.in_squeeze

    d_wait = step_lane_strategy(
        st_c, closed, forming, snap, ltf_closed=m1_sq, ltf_forming=None,
        live_bid=ef - 0.05, now_s=bar_t + 360, parent_bar_sec=900, cfg=cfg,
    )
    assert d_wait.action == "NONE"
    assert d_wait.reason == "ltf_in_squeeze_awaiting_expansion"
    assert st_c.phase == "PENDING_EARLY_LTF"


def test_aligned_ob_reaction_bridge_below_ema9_and_protection_and_desk_roundtrip(tmp_path):
    """Case Study: Bearish OB slightly below EMA 9 triggers OB_EMA9 watch, enters cleanly, and has EMA9 protection."""
    cfg = _cfg()
    closed = _downtrend_series()
    snap = compute_snapshot(closed, 900, cfg.indicator)
    assert snap is not None and snap.trend_dir == -1

    bar_t = closed[-1].t + 900
    ef = snap.ema_fast
    atr = snap.atr
    eq = 0.5 * (snap.struct.guard.price + snap.struct.leg_tip.price)

    # Craft a Bearish OB positioned cleanly BELOW live EMA 9 - touch_tol (within ob_bridge_max_dist_ema_atr=1.0)
    ob_top = ef - 0.55 * atr
    ob_bot = ob_top - 0.16 * atr
    # Ensure OB sits in Premium (>= EQ) by extending leg_tip in a clean snapshot copy if needed
    snap_ob = snap
    if ob_bot < eq:
        new_tip = replace(snap.struct.leg_tip, price=snap.struct.leg_tip.price - 0.65)
        snap_ob = replace(snap, struct=replace(snap.struct, leg_tip=new_tip))

    smc_base = compute_smc_context(closed, snap_ob, 900, float(bar_t + 180), cfg)
    aligned_bear_ob = OrderBlock(
        direction=-1,
        bottom=ob_bot,
        top=ob_top,
        formed_t=closed[-4].t,
        origin_event="BOS",
        tested=False,
    )
    smc_with_ob = replace(smc_base, active_obs=(aligned_bear_ob,))

    # Forming candle taps the Bearish OB (high reaches ob_bot + 0.02) while staying strictly below live EMA 9 - tol!
    touch_h = ob_bot + 0.02
    assert touch_h < ef - cfg.line_reaction.touch_tol_atr * atr
    forming = Bar(t=bar_t, o=closed[-1].c, h=touch_h, l=closed[-1].c - 0.02, c=ob_bot - 0.02)

    hit = find_aligned_ob_bridge_touch(smc_with_ob, forming, -1, ef, snap_ob.ema_slow, atr, cfg.smc)
    assert hit is not None and hit.direction == -1

    st = LaneState(last_closed_bar_t=closed[-1].t)
    d1 = step_lane_strategy(
        st, closed, forming, snap_ob, ltf_closed=[], ltf_forming=None,
        live_bid=ob_bot - 0.02, now_s=bar_t + 180, parent_bar_sec=900, cfg=cfg,
        smc_ctx=smc_with_ob,
    )
    assert d1.action == "STATE_CHANGE"
    assert d1.zone == "OB_EMA9"
    assert st.zone == "OB_EMA9"
    assert st.phase == "PENDING_EARLY_LTF"

    # M1 confirms bearish continuation off the OB -> ENTER with zone="OB_EMA9"
    live_sell = ob_bot - 0.06
    m1_bear = _m1_bearish_continuation(bar_t + 300, live_sell)
    m1_bear.append(Bar(t=bar_t + 300, o=ob_bot + 0.01, h=ob_top, l=live_sell - 0.01, c=live_sell, v=35.0))
    d2 = step_lane_strategy(
        st, closed, forming, snap_ob, ltf_closed=m1_bear, ltf_forming=None,
        live_bid=live_sell, now_s=bar_t + 360, parent_bar_sec=900, cfg=cfg,
        smc_ctx=smc_with_ob,
    )
    assert d2.action == "ENTER"
    assert d2.side == -1
    assert d2.zone == "OB_EMA9"
    assert "aligned_ob_zone" in d2.confluence_tags

    # Order plan works seamlessly for OB_EMA9
    grid = Grid.from_info(
        SimpleNamespace(
            trade_tick_size=0.001,
            point=0.001,
            digits=3,
            volume_min=0.01,
            volume_max=50.0,
            volume_step=0.01,
            trade_stops_level=10,
            trade_freeze_level=0,
        )
    )
    plan = compute_line_reaction_plan(
        grid=grid,
        side=-1,
        zone="OB_EMA9",
        lots=0.10,
        bid=live_sell,
        ask=live_sell + 0.02,
        ema_slow=snap_ob.ema_slow,
        touch_extreme=d2.touch_extreme,
        atr=atr,
        risk_cfg=cfg.risk,
        sym_cfg=cfg.symbols["GBPJPY"],
    )
    assert plan.zone == "OB_EMA9"
    # Tight invalidation: SL sits safely past the touch extreme & EMA 9 without bloating to a distant EMA 21 / swing!
    assert plan.sl > d2.touch_extreme and plan.sl > snap_ob.ema_fast and plan.sl < snap_ob.ema_slow
    assert plan.tp < live_sell and 1.35 <= plan.rr_ratio <= 1.45

    # Protection treats OB_EMA9 identically to EMA9 (closes immediately on EMA 9 disrespect close!)
    pos = TrackedPosition(
        ticket=777,
        symbol="GBPJPYm",
        timeframe="M15",
        side=-1,
        zone="OB_EMA9",
        entry_price=live_sell,
        initial_sl=plan.sl,
        tp=plan.tp,
        entry_bar_t=bar_t,
        entry_atr=atr,
        best_favorable_px=live_sell,
    )
    bad_close = Bar(t=bar_t, o=live_sell, h=ef + 0.12, l=live_sell - 0.01, c=ef + 0.08, v=100.0)
    snap_bad = replace(snap_ob, last_bar=bad_close)
    p_act = evaluate_open_position_protection(
        pos, snap_bad, [], live_bid=ef + 0.08, live_ask=ef + 0.10, cfg=cfg, new_parent_bar_closed=True,
    )
    assert p_act.action == "CLOSE"
    assert "ema9_disrespect" in p_act.reason

    # Desk reconcile parses LR4_M15_OB_EMA9 comment cleanly
    fake_mt5 = SimpleNamespace(
        POSITION_TYPE_BUY=0,
        POSITION_TYPE_SELL=1,
        positions_get=lambda: [
            SimpleNamespace(
                ticket=888,
                symbol="GBPJPYm",
                magic=cfg.magic,
                type=1,
                price_open=live_sell,
                sl=plan.sl,
                tp=plan.tp,
                time=bar_t,
                comment="LR4_M15_OB_EMA9",
            )
        ],
        orders_get=lambda: [],
    )
    root_cfg = RootConfig(strategy=cfg)
    desk = Desk(
        fake_mt5,
        root_cfg,
        {"GBPJPYm": ("GBPJPY", cfg.symbols["GBPJPY"])},
        (12345, "Demo"),
        tmp_path,
        armed=False,
    )
    desk.reconcile_positions()
    assert 888 in desk.tracked
    assert desk.tracked[888].zone == "OB_EMA9"


def test_stale_pullback_momentum_expired_vetoes_late_trade():
    """Case Study: After >= 6 parent bars without a fresh LL, momentum has died -> hard VETO, never invent a trade."""
    cfg = _cfg()
    closed = _downtrend_series()
    # Append 6 sluggish sideways/drifting bars after the LL extreme without breaking LL or reversing CHoCH
    last = closed[-1]
    t_cur = last.t
    px = last.c
    stale_bars = list(closed)
    for k in range(6):
        t_cur += 900
        d = +0.02 if k % 2 == 0 else -0.01
        o = px
        c = px + d
        stale_bars.append(Bar(t=t_cur, o=o, h=max(o, c) + 0.03, l=min(o, c) - 0.02, c=c, v=90.0))
        px = c

    snap = compute_snapshot(stale_bars, 900, cfg.indicator)
    assert snap is not None and snap.struct.bias == -1

    smc = compute_smc_context(stale_bars, snap, 900, float(t_cur + 180), cfg)
    assert smc.momentum_decay.bars_since_extreme >= 6
    assert smc.momentum_decay.momentum_expired is True
    assert "momentum_expired" in smc.momentum_decay.note

    touch_h = _premium_ema9_touch_high(snap)
    verdict = evaluate_entry_surroundings(
        smc, stale_bars, snap.struct, -1, touch_h, snap.ema_fast - 0.02, snap.atr, cfg, is_final_entry=False
    )
    assert verdict.allowed is False
    assert verdict.veto_reason is not None and verdict.veto_reason.startswith("impulse_momentum_expired_")


def test_climax_absorption_wick_and_sweep_without_close_demands_strict_ltf_structure():
    """Case Study (image-6.png): Wick-only LL sweep + large absorption lower wick forces strict M1 alignment."""
    cfg = _cfg()
    closed = list(_downtrend_series())
    snap_orig = compute_snapshot(closed, 900, cfg.indicator)
    assert snap_orig is not None and snap_orig.struct.bias == -1

    # Replace the last bar with a classic climax absorption sweep candle:
    # sweeps below prior LL wick-only, then snaps back to close ABOVE prior LL with >= 50% lower wick!
    prior_ll = min(b.l for b in closed[-10:-1])
    b_last = closed[-1]
    sweep_bar = Bar(
        t=b_last.t,
        o=prior_ll + 0.14,
        h=prior_ll + 0.18,
        l=prior_ll - 0.24,  # sweeps below LL
        c=prior_ll + 0.10,  # closes back ABOVE prior LL (sweep without close!)
        v=260.0,
    )
    assert sweep_bar.lower_wick_ratio >= 0.40
    closed[-1] = sweep_bar

    snap = compute_snapshot(closed, 900, cfg.indicator)
    assert snap is not None and snap.trend_dir == -1

    smc = compute_smc_context(closed, snap, 900, float(b_last.t + 900 + 180), cfg)
    assert smc.momentum_decay.ll_hh_swept_without_close is True
    assert smc.momentum_decay.climax_absorption_warning is True

    touch_h = _premium_ema9_touch_high(snap)
    ef = snap.ema_fast
    verdict = evaluate_entry_surroundings(
        smc, closed, snap.struct, -1, touch_h, ef - 0.02, snap.atr, cfg, is_final_entry=False
    )
    assert verdict.allowed is True
    assert verdict.require_strict_ltf_structure is True
    assert "climax_absorption_require_ltf_structure_confirm" in verdict.warnings
    assert "extreme_liquidity_swept_no_close" in verdict.warnings

    # Now run strategy: under climax_absorption_warning, an M1 chart whose structure is NOT yet aligned bearish
    # (neutral / bullish structure even with a red candle) MUST WAIT instead of firing early!
    bar_t = b_last.t + 900
    st = LaneState(last_closed_bar_t=b_last.t)
    forming = Bar(t=bar_t, o=sweep_bar.c, h=touch_h, l=sweep_bar.c - 0.02, c=ef - 0.01)
    d1 = step_lane_strategy(
        st, closed, forming, snap, ltf_closed=[], ltf_forming=None,
        live_bid=ef - 0.01, now_s=bar_t + 180, parent_bar_sec=900, cfg=cfg,
        smc_ctx=smc,
    )
    assert d1.action == "STATE_CHANGE" and st.phase == "PENDING_EARLY_LTF"

    # Build mixed M1 series where structure is bullish (+1) while EMA stack is flat/bearish (-1)
    # -> NOT opposing_reversal_active, yet NOT trend_aligned(-1) either!
    m1_mixed = _m1_bullish_v_reversal(bar_t + 240, ef + 0.03)
    # Drop 2 sudden bars so EMA 9 hasn't cleanly crossed AND/OR structure is still +1
    m1_mixed.append(Bar(t=bar_t + 240, o=ef + 0.03, h=ef + 0.04, l=ef - 0.04, c=ef - 0.03, v=30.0))
    m1_mixed.append(Bar(t=bar_t + 300, o=ef - 0.02, h=ef + 0.01, l=ef - 0.07, c=ef - 0.06, v=35.0))
    ltf_an_mixed = analyze_ltf_structure(m1_mixed, ef - 0.06)
    assert ltf_an_mixed.ready and not ltf_an_mixed.trend_aligned(-1)

    d_hold = step_lane_strategy(
        st, closed, forming, snap, ltf_closed=m1_mixed, ltf_forming=None,
        live_bid=ef - 0.06, now_s=bar_t + 360, parent_bar_sec=900, cfg=cfg,
        smc_ctx=smc,
    )
    # Either vetoed (if opposing reversal active) or held waiting for strict M1 structural alignment — NEVER enters!
    assert d_hold.action != "ENTER"

    # Once M1 breaks cleanly bearish structurally + EMA 9 < EMA 21 -> NOW confirms ENTER!
    st2 = LaneState(last_closed_bar_t=b_last.t)
    step_lane_strategy(
        st2, closed, forming, snap, ltf_closed=[], ltf_forming=None,
        live_bid=ef - 0.01, now_s=bar_t + 180, parent_bar_sec=900, cfg=cfg,
        smc_ctx=smc,
    )
    m1_clean_bear = _m1_bearish_continuation(bar_t + 300, ef - 0.06)
    m1_clean_bear.append(Bar(t=bar_t + 300, o=ef - 0.01, h=ef + 0.01, l=ef - 0.07, c=ef - 0.06, v=35.0))
    d_ok = step_lane_strategy(
        st2, closed, forming, snap, ltf_closed=m1_clean_bear, ltf_forming=None,
        live_bid=ef - 0.06, now_s=bar_t + 360, parent_bar_sec=900, cfg=cfg,
        smc_ctx=smc,
    )
    assert d_ok.action == "ENTER"
    assert d_ok.ltf_struct_bias == -1 and d_ok.ltf_ema_stack == -1
