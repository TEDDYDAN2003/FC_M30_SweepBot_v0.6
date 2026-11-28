"""Direct regression tests for all 6 user Notepad scenarios + Mode 4 BUY/SELL symmetry (with Premium/Discount)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from lrbot.config import StrategyConfig, SymbolProfile
from lrbot.indicators import Bar, StructView, compute_snapshot, project_live_ema
from lrbot.strategy import (
    LaneState,
    TrackedPosition,
    evaluate_open_position_protection,
    step_lane_strategy,
)

# Anchor synthetic series so the final bars land inside LDN_NY_OVERLAP (2026-06-10 ~14:00 UTC = 15:00 London / 10:00 NY)
_OVERLAP_END_T = int(datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc).timestamp())


def _cfg() -> StrategyConfig:
    return StrategyConfig(
        enabled=["GBPJPY"],
        timeframes=["M15"],
        symbols={"GBPJPY": SymbolProfile(aliases=["GBPJPYm"], lots=0.10, pip_size=0.01)},
    )


def _downtrend_series(n: int = 84) -> list[Bar]:
    """Clean bearish BOS wave locking fresh guard (LH=208.88) -> leg_tip (LL=207.91), EQ=208.395."""
    bars: list[Bar] = []
    px = 214.0
    tail = [-0.20, -0.20, -0.20, -0.18, -0.12, +0.16]
    t0 = _OVERLAP_END_T - (n + len(tail)) * 900
    for i in range(n):
        delta = -0.15 if (i % 14) < 10 else +0.16
        o, c = px, px + delta
        bars.append(Bar(t=t0 + i * 900, o=o, h=max(o, c) + 0.04, l=min(o, c) - 0.04, c=c, v=120.0))
        px = c
    for k, delta in enumerate(tail):
        o, c = px, px + delta
        bars.append(Bar(t=t0 + (n + k) * 900, o=o, h=max(o, c) + 0.03, l=min(o, c) - 0.03, c=c, v=150.0))
        px = c
    return bars


def _uptrend_series(n: int = 84) -> list[Bar]:
    """Clean bullish BOS wave locking fresh guard (HL) -> leg_tip (HH), mirroring _downtrend_series."""
    bars: list[Bar] = []
    px = 200.0
    tail = [+0.20, +0.20, +0.20, +0.18, +0.12, -0.16]
    t0 = _OVERLAP_END_T - (n + len(tail)) * 900
    for i in range(n):
        delta = +0.15 if (i % 14) < 10 else -0.16
        o, c = px, px + delta
        bars.append(Bar(t=t0 + i * 900, o=o, h=max(o, c) + 0.04, l=min(o, c) - 0.04, c=c, v=120.0))
        px = c
    for k, delta in enumerate(tail):
        o, c = px, px + delta
        bars.append(Bar(t=t0 + (n + k) * 900, o=o, h=max(o, c) + 0.03, l=min(o, c) - 0.03, c=c, v=150.0))
        px = c
    return bars


def _premium_ema9_touch_high(snap) -> float:
    """Wick piercing EMA 9 into genuine Premium (>= 55% of guard->leg_tip) while staying below EMA 21."""
    eq = 0.5 * (snap.struct.guard.price + snap.struct.leg_tip.price)
    return max(snap.ema_fast + 0.02, eq + 0.06)


def _discount_ema9_touch_low(snap) -> float:
    """Wick piercing EMA 9 into genuine Discount (<= 45% of guard->leg_tip) while staying above EMA 21."""
    eq = 0.5 * (snap.struct.guard.price + snap.struct.leg_tip.price)
    return min(snap.ema_fast - 0.02, eq - 0.06)


def test_scenario_a1_early_contact_confirms_sell_only_after_ltf_rejection():
    """Screenshot 1 & 6: Early M15 contact (min 4) in Premium does NOT enter blindly; confirms when M1 rejects down."""
    cfg = _cfg()
    closed = _downtrend_series()
    snap = compute_snapshot(closed, 900, cfg.indicator)
    assert snap is not None and snap.trend_dir == -1

    bar_t = closed[-1].t + 900
    st = LaneState(last_closed_bar_t=closed[-1].t)
    ef = snap.ema_fast
    touch_h = _premium_ema9_touch_high(snap)

    # Minute 4 (26% elapsed): forming M15 candle wicks into Premium (>= 50%) touching EMA 9
    forming = Bar(t=bar_t, o=closed[-1].c, h=touch_h, l=closed[-1].c - 0.02, c=ef - 0.01)
    d1 = step_lane_strategy(
        st, closed, forming, snap, ltf_closed=[], ltf_forming=None,
        live_bid=ef - 0.01, now_s=bar_t + 240, parent_bar_sec=900, cfg=cfg,
    )
    assert d1.action == "STATE_CHANGE"
    assert d1.pd_zone == "PREMIUM"
    assert st.phase == "PENDING_EARLY_LTF"

    # Minute 6: M1 candle closes cleanly bearish below EMA 9 & live bid drops off the line -> ENTER SELL!
    live_bid = ef - 0.12 * snap.atr
    ef_live = project_live_ema(snap.ema_fast, live_bid, cfg.indicator.ema_fast)
    ltf_bear = Bar(t=bar_t + 300, o=ef_live - 0.005, h=ef_live + 0.01, l=live_bid - 0.01, c=live_bid)
    forming2 = Bar(t=bar_t, o=closed[-1].c, h=touch_h, l=live_bid - 0.01, c=live_bid)

    d2 = step_lane_strategy(
        st, closed, forming2, snap, ltf_closed=[ltf_bear], ltf_forming=None,
        live_bid=live_bid, now_s=bar_t + 360, parent_bar_sec=900, cfg=cfg,
    )
    assert d2.action == "ENTER"
    assert d2.side == -1
    assert d2.zone == "EMA9"
    assert d2.timing_branch == "early_ltf_confirm"
    assert "premium_sell" in d2.confluence_tags


def test_scenario_a2_screenshot3_opposing_ltf_blast_through_vetoed_and_watches_ema21():
    """Screenshot 3: Price touches EMA 9 with NO selling momentum and blasts straight up -> VETO & watch EMA 21!"""
    cfg = _cfg()
    closed = _downtrend_series()
    snap = compute_snapshot(closed, 900, cfg.indicator)
    assert snap is not None and snap.trend_dir == -1

    bar_t = closed[-1].t + 900
    st = LaneState(last_closed_bar_t=closed[-1].t)
    ef = snap.ema_fast
    touch_h = _premium_ema9_touch_high(snap)

    # Touch EMA 9 at minute 3 (in Premium)
    forming = Bar(t=bar_t, o=closed[-1].c, h=touch_h, l=closed[-1].c, c=ef)
    step_lane_strategy(
        st, closed, forming, snap, ltf_closed=[], ltf_forming=None,
        live_bid=ef, now_s=bar_t + 180, parent_bar_sec=900, cfg=cfg,
    )
    assert st.phase == "PENDING_EARLY_LTF"

    # Next M1 bar blasts bullish ABOVE EMA 9 (zero selling momentum!)
    live_bid = ef + 0.14
    ltf_bull = Bar(t=bar_t + 240, o=ef - 0.02, h=live_bid + 0.01, l=ef - 0.02, c=live_bid)
    forming2 = Bar(t=bar_t, o=closed[-1].c, h=live_bid + 0.01, l=closed[-1].c, c=live_bid)
    d2 = step_lane_strategy(
        st, closed, forming2, snap, ltf_closed=[ltf_bull], ltf_forming=None,
        live_bid=live_bid, now_s=bar_t + 300, parent_bar_sec=900, cfg=cfg,
    )
    assert d2.action == "VETO"
    assert st.phase == "WATCHING_EMA21"


def test_scenario_b_screenshot6_and_5_late_contact_waits_for_close_then_checks_next_open():
    """Screenshot 6 & 5: Touch in last 3 min waits for close; next candle bullish -> VETO, bearish -> ENTER."""
    cfg = _cfg()
    closed = _downtrend_series()
    snap = compute_snapshot(closed, 900, cfg.indicator)
    assert snap is not None and snap.trend_dir == -1

    bar_t = closed[-1].t + 900
    ef = snap.ema_fast
    touch_h = _premium_ema9_touch_high(snap)

    # --- Branch B1: Clean bearish next candle -> ENTER ---
    st1 = LaneState(last_closed_bar_t=closed[-1].t)
    forming_late = Bar(t=bar_t, o=closed[-1].c, h=touch_h, l=closed[-1].c - 0.02, c=ef - 0.04)
    # Minute 13.5 of M15 (only 90s remaining <= 22%!) -> MUST wait for close!
    d_late = step_lane_strategy(
        st1, closed, forming_late, snap, ltf_closed=[], ltf_forming=None,
        live_bid=ef - 0.04, now_s=bar_t + 810, parent_bar_sec=900, cfg=cfg,
    )
    assert d_late.action == "STATE_CHANGE"
    assert st1.phase == "AWAIT_CLOSE_FOR_NEXT_BAR"

    # Now bar_t closes cleanly BELOW EMA 9, new bar_t2 opens
    closed2 = [*closed, forming_late]
    snap2 = compute_snapshot(closed2, 900, cfg.indicator)
    assert snap2 is not None and snap2.trend_dir == -1
    bar_t2 = bar_t + 900
    bid_bear = snap2.ema_fast - 0.14 * snap2.atr
    ltf_open_bear = Bar(t=bar_t2, o=forming_late.c, h=forming_late.c + 0.01, l=bid_bear - 0.01, c=bid_bear)
    forming_next = Bar(t=bar_t2, o=forming_late.c, h=forming_late.c + 0.01, l=bid_bear - 0.01, c=bid_bear)

    d_enter = step_lane_strategy(
        st1, closed2, forming_next, snap2, ltf_closed=[ltf_open_bear], ltf_forming=None,
        live_bid=bid_bear, now_s=bar_t2 + 90, parent_bar_sec=900, cfg=cfg,
    )
    assert d_enter.action == "ENTER"
    assert d_enter.side == -1
    assert d_enter.timing_branch == "next_candle_open_ltf"

    # --- Branch B2 (Screenshot 5): Next candle opens BULLISH -> MUST VETO SELL! ---
    st2 = LaneState(last_closed_bar_t=closed[-1].t)
    step_lane_strategy(
        st2, closed, forming_late, snap, ltf_closed=[], ltf_forming=None,
        live_bid=ef - 0.04, now_s=bar_t + 810, parent_bar_sec=900, cfg=cfg,
    )
    assert st2.phase == "AWAIT_CLOSE_FOR_NEXT_BAR"

    bid_bull = forming_late.c + 0.08
    ltf_open_bull = Bar(t=bar_t2, o=forming_late.c, h=bid_bull + 0.01, l=forming_late.c, c=bid_bull)
    forming_next_bull = Bar(t=bar_t2, o=forming_late.c, h=bid_bull + 0.01, l=forming_late.c, c=bid_bull)
    d_veto = step_lane_strategy(
        st2, closed2, forming_next_bull, snap2, ltf_closed=[ltf_open_bull], ltf_forming=None,
        live_bid=bid_bull, now_s=bar_t2 + 90, parent_bar_sec=900, cfg=cfg,
    )
    assert d_veto.action == "VETO"


def test_scenario_c_rules4_and_5_ema9_disrespect_enters_on_ema21():
    """Screenshot 1 & 2 Rules 4 & 5: Orderly candle closes above EMA 9 -> watch EMA 21 -> touch & reject EMA 21 -> ENTER."""
    cfg = _cfg()
    closed = _downtrend_series()
    snap = compute_snapshot(closed, 900, cfg.indicator)
    assert snap is not None and snap.trend_dir == -1

    # Add an orderly 2-bar drift closing slightly ABOVE EMA 9 (not a giant opposing displacement) while staying below EMA 21
    t_step1 = closed[-1].t + 900
    step1 = Bar(t=t_step1, o=closed[-1].c, h=snap.ema_fast + 0.01, l=closed[-1].c - 0.01, c=snap.ema_fast - 0.01)
    t_dis = t_step1 + 900
    mid_between = 0.5 * (snap.ema_fast + snap.ema_slow)
    dis_bar = Bar(t=t_dis, o=step1.c, h=mid_between + 0.06, l=step1.c - 0.01, c=mid_between)
    closed2 = [*closed, step1, dis_bar]
    snap2 = compute_snapshot(closed2, 900, cfg.indicator)
    assert snap2 is not None and snap2.trend_dir == -1

    st = LaneState(last_closed_bar_t=step1.t)
    t_next = t_dis + 900
    es = snap2.ema_slow

    # Step 1: First tick of t_next sees dis_bar closed past EMA 9 -> switches to WATCHING_EMA21 & detects EMA 21 touch in deep Premium!
    forming = Bar(t=t_next, o=dis_bar.c, h=es + 0.02, l=dis_bar.c - 0.02, c=es - 0.02)
    d1 = step_lane_strategy(
        st, closed2, forming, snap2, ltf_closed=[], ltf_forming=None,
        live_bid=es - 0.02, now_s=t_next + 180, parent_bar_sec=900, cfg=cfg,
    )
    assert d1.action == "STATE_CHANGE"
    assert d1.zone == "EMA21"
    assert st.phase == "PENDING_EARLY_LTF"

    # Step 2: M1 confirms bearish rejection off EMA 21 -> ENTER SELL (EMA21)!
    live_bid = es - 0.14 * snap2.atr
    ltf_bear = Bar(t=t_next + 240, o=es - 0.01, h=es + 0.01, l=live_bid - 0.01, c=live_bid)
    forming2 = Bar(t=t_next, o=dis_bar.c, h=es + 0.02, l=live_bid - 0.01, c=live_bid)
    d2 = step_lane_strategy(
        st, closed2, forming2, snap2, ltf_closed=[ltf_bear], ltf_forming=None,
        live_bid=live_bid, now_s=t_next + 300, parent_bar_sec=900, cfg=cfg,
    )
    assert d2.action == "ENTER"
    assert d2.side == -1
    assert d2.zone == "EMA21"
    assert "premium_sell" in d2.confluence_tags


def test_scenario_d_screenshot1_fakeout_and_ema_disrespect_early_exits():
    """Screenshot 1 & 2 Key Point: Close immediately on EMA 9 close-above disrespect, fakeout snapback, or CHoCH."""
    cfg = _cfg()
    closed = _downtrend_series()
    snap = compute_snapshot(closed, 900, cfg.indicator)
    assert snap is not None and snap.trend_dir == -1

    entry_bar_t = closed[-1].t
    pos = TrackedPosition(
        ticket=1001,
        symbol="GBPJPYm",
        timeframe="M15",
        side=-1,
        zone="EMA9",
        entry_price=snap.ema_fast - 0.05,
        initial_sl=snap.ema_slow + 0.25 * snap.atr,
        tp=snap.ema_fast - 0.80,
        entry_bar_t=entry_bar_t,
        entry_atr=snap.atr,
    )

    fav_px = pos.entry_price - 0.40 * snap.atr
    act_hold = evaluate_open_position_protection(
        pos, snap, ltf_closed=[], live_bid=fav_px - 0.01, live_ask=fav_px,
        cfg=cfg, new_parent_bar_closed=False,
    )
    assert act_hold.action == "HOLD"
    assert pos.best_favorable_px == fav_px

    snap_px = snap.ema_fast + 0.25 * snap.atr
    ltf_snap = Bar(t=entry_bar_t + 300, o=snap.ema_fast, h=snap_px + 0.02, l=snap.ema_fast - 0.01, c=snap_px)
    act_fake = evaluate_open_position_protection(
        pos, snap, ltf_closed=[ltf_snap], live_bid=snap_px, live_ask=snap_px + 0.02,
        cfg=cfg, new_parent_bar_closed=False,
    )
    assert act_fake.action == "CLOSE"
    assert act_fake.reason == "intrabar_fakeout_snapback_beyond_ema9"

    bad_bar = Bar(t=entry_bar_t + 900, o=snap.ema_fast - 0.05, h=snap.ema_fast + 0.15, l=snap.ema_fast - 0.08, c=snap.ema_fast + 0.12)
    snap_bad = compute_snapshot([*closed, bad_bar], 900, cfg.indicator)
    assert snap_bad is not None
    pos2 = TrackedPosition(
        ticket=1002, symbol="GBPJPYm", timeframe="M15", side=-1, zone="EMA9",
        entry_price=snap.ema_fast - 0.05, initial_sl=snap.ema_slow + 0.4, tp=snap.ema_fast - 0.8,
        entry_bar_t=entry_bar_t, entry_atr=snap.atr,
    )
    act_close = evaluate_open_position_protection(
        pos2, snap_bad, ltf_closed=[], live_bid=bad_bar.c, live_ask=bad_bar.c + 0.02,
        cfg=cfg, new_parent_bar_closed=True,
    )
    assert act_close.action == "CLOSE"
    assert act_close.reason == "parent_candle_closed_beyond_ema9_disrespect"

    snap_choch = replace(snap, struct=StructView(closed_s=entry_bar_t + 900, bias=1, event_code=2))
    act_choch = evaluate_open_position_protection(
        pos2, snap_choch, ltf_closed=[], live_bid=pos2.entry_price, live_ask=pos2.entry_price + 0.02,
        cfg=cfg, new_parent_bar_closed=True,
    )
    assert act_choch.action == "CLOSE"
    assert act_choch.reason == "opposing_choch_structure_flip"


def test_scenario_e_uptrend_buy_symmetry_and_no_counter_trend():
    """Verify full bullish BUY symmetry off EMA 9 support inside Discount (<= 50%)."""
    cfg = _cfg()
    closed = _uptrend_series()
    snap = compute_snapshot(closed, 900, cfg.indicator)
    assert snap is not None and snap.trend_dir == 1

    bar_t = closed[-1].t + 900
    st = LaneState(last_closed_bar_t=closed[-1].t)
    ef = snap.ema_fast
    touch_l = _discount_ema9_touch_low(snap)

    # Early dip to EMA 9 support (inside Discount!)
    forming = Bar(t=bar_t, o=closed[-1].c, h=closed[-1].c + 0.02, l=touch_l, c=ef + 0.01)
    d1 = step_lane_strategy(
        st, closed, forming, snap, ltf_closed=[], ltf_forming=None,
        live_bid=ef + 0.01, now_s=bar_t + 180, parent_bar_sec=900, cfg=cfg,
    )
    assert d1.action == "STATE_CHANGE" and st.phase == "PENDING_EARLY_LTF"
    assert d1.pd_zone == "DISCOUNT"

    # M1 bullish bounce off EMA 9 support -> ENTER BUY!
    live_bid = ef + 0.14 * snap.atr
    ltf_bull = Bar(t=bar_t + 240, o=ef + 0.005, h=live_bid + 0.01, l=ef - 0.01, c=live_bid)
    forming2 = Bar(t=bar_t, o=closed[-1].c, h=live_bid + 0.01, l=touch_l, c=live_bid)
    d2 = step_lane_strategy(
        st, closed, forming2, snap, ltf_closed=[ltf_bull], ltf_forming=None,
        live_bid=live_bid, now_s=bar_t + 300, parent_bar_sec=900, cfg=cfg,
    )
    assert d2.action == "ENTER"
    assert d2.side == 1
    assert d2.zone == "EMA9"
    assert "discount_buy" in d2.confluence_tags
