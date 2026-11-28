"""Comprehensive tests for Top-Down Sessions, SMC (OB/FVG/iFVG/Liquidity), Regime, P/D, Dual-LTF & Mode 4."""

from __future__ import annotations

from datetime import datetime, timezone

from lrbot.config import SessionsConfig, StrategyConfig, SymbolProfile
from lrbot.indicators import Bar, compute_snapshot, project_live_ema
from lrbot.sessions import classify_session, extract_session_liquidity
from lrbot.smc import (
    FVGZone,
    OrderBlock,
    compute_premium_discount,
    compute_smc_context,
    evaluate_entry_surroundings,
)
from lrbot.strategy import LaneState, step_lane_strategy

from tests.test_strategy_scenarios import (
    _cfg,
    _downtrend_series,
    _premium_ema9_touch_high,
    _uptrend_series,
)


def _utc_epoch(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()


def test_topdown_dst_sessions_and_session_liquidity():
    """Verify London, NY, Overlap allowed; Asia/Off-Session blocked; UK/US DST handled; Monday gets Friday PDH/PDL."""
    scfg = SessionsConfig()

    # Winter (Jan 14, 2026: London = GMT UTC+0, NY = EST UTC-5)
    # 03:00 UTC -> ASIA (blocked)
    s_asia = scfg.evaluate_session(_utc_epoch(2026, 1, 14, 3, 0), "Etc/GMT-2")
    assert s_asia.active_session == "ASIA" and not s_asia.entry_allowed

    # 09:30 UTC -> LONDON only (09:30 London, 04:30 NY -> allowed!)
    s_ldn = scfg.evaluate_session(_utc_epoch(2026, 1, 14, 9, 30), "Etc/GMT-2")
    assert s_ldn.active_session == "LONDON" and s_ldn.entry_allowed

    # 14:30 UTC -> LDN_NY_OVERLAP (14:30 London, 09:30 NY -> allowed!)
    s_ov = scfg.evaluate_session(_utc_epoch(2026, 1, 14, 14, 30), "Etc/GMT-2")
    assert s_ov.active_session == "LDN_NY_OVERLAP" and s_ov.is_overlap and s_ov.entry_allowed

    # 18:30 UTC -> NEW_YORK only (18:30 London closed, 13:30 NY open -> blocked by safer default, allowed when NEW_YORK explicitly included!)
    s_ny = scfg.evaluate_session(_utc_epoch(2026, 1, 14, 18, 30), "Etc/GMT-2")
    assert s_ny.active_session == "NEW_YORK" and not s_ny.entry_allowed
    scfg_with_ny = scfg.model_copy(
        update={
            "trading_sessions": scfg.trading_sessions.model_copy(
                update={"allowed_sessions": ["LONDON", "LDN_NY_OVERLAP", "NEW_YORK"]}
            )
        }
    )
    assert scfg_with_ny.evaluate_session(_utc_epoch(2026, 1, 14, 18, 30), "Etc/GMT-2").entry_allowed

    # Summer DST (June 10, 2026: London = BST UTC+1, NY = EDT UTC-4)
    # 07:15 UTC -> 08:15 London (DST open!)
    s_ldn_dst = scfg.evaluate_session(_utc_epoch(2026, 6, 10, 7, 15), "Etc/GMT-2")
    assert s_ldn_dst.active_session == "LONDON" and s_ldn_dst.entry_allowed

    # 13:30 UTC -> 14:30 London & 09:30 NY -> LDN_NY_OVERLAP!
    s_ov_dst = scfg.evaluate_session(_utc_epoch(2026, 6, 10, 13, 30), "Etc/GMT-2")
    assert s_ov_dst.active_session == "LDN_NY_OVERLAP" and s_ov_dst.entry_allowed

    # 21:15 UTC -> 17:15 NY (closed) -> OFF_SESSION blocked
    s_off = scfg.evaluate_session(_utc_epoch(2026, 6, 10, 21, 15), "Etc/GMT-2")
    assert s_off.active_session == "OFF_SESSION" and not s_off.entry_allowed

    # Verify strategy step enforces session gate cleanly (Asia blocked!)
    cfg = _cfg()
    closed = _downtrend_series()
    snap = compute_snapshot(closed, 900, cfg.indicator)
    assert snap is not None
    asia_t = int(_utc_epoch(2026, 6, 10, 3, 15))
    forming = Bar(t=asia_t, o=closed[-1].c, h=snap.ema_fast + 0.02, l=closed[-1].c - 0.02, c=snap.ema_fast - 0.01)
    st = LaneState(last_closed_bar_t=closed[-1].t)
    d_asia = step_lane_strategy(
        st, closed, forming, snap, ltf_closed=[], ltf_forming=None,
        live_bid=snap.ema_fast - 0.01, now_s=asia_t + 180, parent_bar_sec=900,
        cfg=cfg, sessions_cfg=scfg,
    )
    assert d_asia.action == "NONE"
    assert d_asia.session == "ASIA"
    assert "outside_allowed_sessions_asia" in d_asia.reason

    # Verify Session Liquidity extraction carries Friday PDH/PDL onto Monday + Asian H/L
    fri_bar = Bar(t=int(_utc_epoch(2026, 6, 12, 15, 0)), o=4400.0, h=4450.0, l=4380.0, c=4420.0)
    mon_asia1 = Bar(t=int(_utc_epoch(2026, 6, 15, 2, 0)), o=4420.0, h=4435.0, l=4410.0, c=4425.0)
    mon_ldn1 = Bar(t=int(_utc_epoch(2026, 6, 15, 8, 30)), o=4425.0, h=4442.0, l=4418.0, c=4438.0)
    liq = extract_session_liquidity([fri_bar, mon_asia1, mon_ldn1], _utc_epoch(2026, 6, 15, 13, 0))
    assert liq.pdh == 4450.0 and liq.pdl == 4380.0
    assert liq.asian_high == 4435.0 and liq.asian_low == 4410.0
    assert liq.london_high == 4442.0 and liq.london_low == 4418.0


def test_core_rule_buy_at_discount_sell_at_premium():
    """Core rule: SELL in Discount -> VETO; SELL in Premium -> OK; BUY in Premium -> VETO; BUY in Discount -> OK."""
    cfg = _cfg()

    # 1. Downtrend: guard (LH) to leg_tip (LL)
    closed_dn = _downtrend_series()
    snap_dn = compute_snapshot(closed_dn, 900, cfg.indicator)
    assert snap_dn is not None and snap_dn.struct.guard is not None and snap_dn.struct.leg_tip is not None
    lo = snap_dn.struct.leg_tip.price
    hi = snap_dn.struct.guard.price
    smc_dn = compute_smc_context(closed_dn, snap_dn, 900, closed_dn[-1].t + 900, cfg)

    discount_px = lo + 0.25 * (hi - lo)  # 25% -> DISCOUNT (must block SELL!)
    premium_px = lo + 0.65 * (hi - lo)   # 65% -> PREMIUM  (must allow SELL!)

    v_sell_disc = evaluate_entry_surroundings(
        smc_dn, closed_dn, snap_dn.struct, -1, discount_px, discount_px, snap_dn.atr, cfg, is_final_entry=False
    )
    assert not v_sell_disc.allowed
    assert v_sell_disc.veto_reason and v_sell_disc.veto_reason.startswith("sell_in_discount")

    v_sell_prem = evaluate_entry_surroundings(
        smc_dn, closed_dn, snap_dn.struct, -1, premium_px, premium_px, snap_dn.atr, cfg, is_final_entry=False
    )
    assert v_sell_prem.allowed
    assert "premium_sell" in v_sell_prem.confluence_tags

    # 2. Uptrend: guard (HL) to leg_tip (HH)
    closed_up = _uptrend_series()
    snap_up = compute_snapshot(closed_up, 900, cfg.indicator)
    assert snap_up is not None and snap_up.struct.guard is not None and snap_up.struct.leg_tip is not None
    lo_u = snap_up.struct.guard.price
    hi_u = snap_up.struct.leg_tip.price
    smc_up = compute_smc_context(closed_up, snap_up, 900, closed_up[-1].t + 900, cfg)

    prem_u = lo_u + 0.75 * (hi_u - lo_u)   # 75% -> PREMIUM  (must block BUY!)
    disc_u = lo_u + 0.35 * (hi_u - lo_u)   # 35% -> DISCOUNT (must allow BUY!)

    v_buy_prem = evaluate_entry_surroundings(
        smc_up, closed_up, snap_up.struct, 1, prem_u, prem_u, snap_up.atr, cfg, is_final_entry=False
    )
    assert not v_buy_prem.allowed
    assert v_buy_prem.veto_reason and v_buy_prem.veto_reason.startswith("buy_in_premium")

    v_buy_disc = evaluate_entry_surroundings(
        smc_up, closed_up, snap_up.struct, 1, disc_u, disc_u, snap_up.atr, cfg, is_final_entry=False
    )
    assert v_buy_disc.allowed
    assert "discount_buy" in v_buy_disc.confluence_tags


def test_smc_fvg_inversion_to_ifvg_and_opposing_order_block_veto():
    """Verify causal FVG -> iFVG flip on body close through gap, and opposing OB consolidation hard veto."""
    from dataclasses import replace

    cfg = _cfg()
    closed = _downtrend_series()
    # Append a clean 3-bar Bullish FVG followed by a strong bearish bar closing below its bottom -> Bearish iFVG!
    t_last = closed[-1].t
    p0 = closed[-1].c
    b1 = Bar(t=t_last + 900, o=p0, h=p0 + 0.05, l=p0 - 0.02, c=p0 + 0.03)
    b2 = Bar(t=t_last + 1800, o=p0 + 0.03, h=p0 + 0.32, l=p0 + 0.02, c=p0 + 0.30)
    # b3.l (p0 + 0.20) > b1.h (p0 + 0.05) -> Bullish FVG [p0 + 0.05, p0 + 0.20]!
    b3 = Bar(t=t_last + 2700, o=p0 + 0.28, h=p0 + 0.35, l=p0 + 0.20, c=p0 + 0.25)
    # b4 closes cleanly BELOW p0 + 0.05 -> flips Bullish FVG into a Bearish iFVG!
    b4 = Bar(t=t_last + 3600, o=p0 + 0.24, h=p0 + 0.25, l=p0 - 0.12, c=p0 - 0.08)

    ext = [*closed, b1, b2, b3, b4]
    snap = compute_snapshot(ext, 900, cfg.indicator)
    assert snap is not None
    smc = compute_smc_context(ext, snap, 900, b4.t + 900, cfg)
    assert any(z.direction == -1 and z.inverted for z in smc.active_ifvgs)

    # Now test opposing Order Block hard veto: place a fresh Bullish OB directly below a SELL entry!
    closed_dn = _downtrend_series()
    snap_dn = compute_snapshot(closed_dn, 900, cfg.indicator)
    assert snap_dn is not None and snap_dn.struct.guard is not None and snap_dn.struct.leg_tip is not None
    smc_dn = compute_smc_context(closed_dn, snap_dn, 900, closed_dn[-1].t + 900, cfg)
    sell_px = snap_dn.struct.leg_tip.price + 0.60 * (snap_dn.struct.guard.price - snap_dn.struct.leg_tip.price)

    bull_ob_right_below = OrderBlock(
        direction=1,
        bottom=sell_px - 0.45 * snap_dn.atr,
        top=sell_px - 0.15 * snap_dn.atr,
        formed_t=closed_dn[-3].t,
        origin_event="BOS",
    )
    smc_with_wall = replace(smc_dn, active_obs=(*smc_dn.active_obs, bull_ob_right_below))
    v_wall = evaluate_entry_surroundings(
        smc_with_wall, closed_dn, snap_dn.struct, -1, sell_px, sell_px, snap_dn.atr, cfg, is_final_entry=False
    )
    assert not v_wall.allowed
    assert v_wall.veto_reason and v_wall.veto_reason.startswith("opposing_order_block_ahead")

    # Aligned Bearish FVG + Aligned Bearish OB at sell_px -> boosts confluence tags!
    bear_fvg = FVGZone(direction=-1, bottom=sell_px - 0.05, top=sell_px + 0.10, formed_t=closed_dn[-4].t)
    smc_with_fvg = replace(smc_dn, active_fvgs=(*smc_dn.active_fvgs, bear_fvg))
    v_fvg = evaluate_entry_surroundings(
        smc_with_fvg, closed_dn, snap_dn.struct, -1, sell_px, sell_px, snap_dn.atr, cfg, is_final_entry=True
    )
    assert v_fvg.allowed
    assert "aligned_fvg_pullback" in v_fvg.confluence_tags
    assert v_fvg.confluence_score >= 2


def test_ranging_regime_blocked_and_reversal_vs_continuation_classification():
    """Sideways choppy range -> RANGING & blocked; post-CHoCH -> REVERSAL; post-BOS -> CONTINUATION."""
    cfg = _cfg()
    t0 = int(_utc_epoch(2026, 6, 8, 8, 0))
    # Pure sideways oscillating range around 4400
    range_bars = []
    for i in range(95):
        p = 4400.0 + (0.40 if i % 2 == 0 else -0.40)
        c = 4400.0 + (-0.35 if i % 2 == 0 else 0.35)
        range_bars.append(Bar(t=t0 + i * 900, o=p, h=max(p, c) + 0.15, l=min(p, c) - 0.15, c=c, v=100.0))

    snap_r = compute_snapshot(range_bars, 900, cfg.indicator)
    assert snap_r is not None
    smc_r = compute_smc_context(range_bars, snap_r, 900, range_bars[-1].t + 900, cfg)
    assert smc_r.trend.regime == "RANGING"

    # Downtrend continuation vs post-CHoCH reversal
    closed_dn = _downtrend_series()
    snap_dn = compute_snapshot(closed_dn, 900, cfg.indicator)
    assert snap_dn is not None and snap_dn.struct.guard is not None
    smc_dn = compute_smc_context(closed_dn, snap_dn, 900, closed_dn[-1].t + 900, cfg)
    assert smc_dn.trend.regime == "DOWNTREND"
    assert smc_dn.trend.phase == "CONTINUATION"
    assert smc_dn.trend.swing_state == "POST_LL_PULLBACK"

    # Blast through guard upward -> fresh bullish CHoCH -> REVERSAL phase!
    g = snap_dn.struct.guard.price
    rev_bars = list(closed_dn)
    t_cur = rev_bars[-1].t
    px = rev_bars[-1].c
    for k in range(6):
        t_cur += 900
        nxt = max(px + 0.35, g + 0.15 + k * 0.25)
        rev_bars.append(Bar(t=t_cur, o=px, h=nxt + 0.04, l=px - 0.02, c=nxt, v=180.0))
        px = nxt
    snap_rev = compute_snapshot(rev_bars, 900, cfg.indicator)
    assert snap_rev is not None and snap_rev.trend_dir == 1
    smc_rev = compute_smc_context(rev_bars, snap_rev, 900, t_cur + 900, cfg)
    assert smc_rev.trend.regime == "UPTREND"
    assert smc_rev.trend.phase == "REVERSAL"


def test_prior_candle_opposing_displacement_forces_wait_close_and_dual_ltf_m5_veto():
    """Violent opposing prior candle -> AWAIT_CLOSE; opposing M5 candle overrides M1 and vetoes SELL!"""
    cfg = _cfg()
    closed = _downtrend_series()
    snap = compute_snapshot(closed, 900, cfg.indicator)
    assert snap is not None and snap.trend_dir == -1

    # 1. Violent 1.8-ATR bullish displacement bar right before current candle -> must force AWAIT_CLOSE_FOR_NEXT_BAR!
    big_bull = Bar(
        t=closed[-1].t + 900,
        o=closed[-1].c,
        h=closed[-1].c + 1.8 * snap.atr,
        l=closed[-1].c - 0.01,
        c=closed[-1].c + 1.7 * snap.atr,
    )
    closed_disp = [*closed, big_bull]
    snap_disp = compute_snapshot(closed_disp, 900, cfg.indicator)
    assert snap_disp is not None and snap_disp.trend_dir == -1
    st_w = LaneState(last_closed_bar_t=closed_disp[-1].t)
    bar_t = closed_disp[-1].t + 900
    touch_w = _premium_ema9_touch_high(snap_disp)
    forming_w = Bar(t=bar_t, o=big_bull.c, h=max(touch_w, snap_disp.ema_fast + 0.02), l=big_bull.c - 0.05, c=snap_disp.ema_fast - 0.01)
    d_wait = step_lane_strategy(
        st_w, closed_disp, forming_w, snap_disp, ltf_closed=[], ltf_forming=None,
        live_bid=snap_disp.ema_fast - 0.01, now_s=bar_t + 180, parent_bar_sec=900, cfg=cfg,
    )
    assert d_wait.action == "STATE_CHANGE"
    assert st_w.phase == "AWAIT_CLOSE_FOR_NEXT_BAR"
    assert "prior_opposing_displacement" in d_wait.reason

    # 2. Dual-LTF (M1 + M5): M5 strong bullish break above EMA 9 MUST veto SELL even if M1 ticks down!
    st = LaneState(last_closed_bar_t=closed[-1].t)
    bar_t = closed[-1].t + 900
    ef = snap.ema_fast
    touch_h = _premium_ema9_touch_high(snap)
    forming = Bar(t=bar_t, o=closed[-1].c, h=touch_h, l=closed[-1].c - 0.02, c=ef - 0.01)
    d1 = step_lane_strategy(
        st, closed, forming, snap, ltf_closed=[], ltf_forming=None,
        live_bid=ef - 0.01, now_s=bar_t + 180, parent_bar_sec=900, cfg=cfg,
    )
    assert d1.action == "STATE_CHANGE"
    assert st.phase == "PENDING_EARLY_LTF"

    live_bid = ef - 0.12 * snap.atr
    ef_live = project_live_ema(snap.ema_fast, live_bid, cfg.indicator.ema_fast)
    ltf_m1_bear = Bar(t=bar_t + 300, o=ef_live - 0.01, h=ef_live + 0.01, l=live_bid - 0.01, c=live_bid)
    # Opposing strong bullish M5 close ABOVE EMA 9!
    ltf_m5_bull = Bar(t=bar_t, o=ef_live - 0.08, h=ef_live + 0.10, l=ef_live - 0.08, c=ef_live + 0.09)
    d_m5_veto = step_lane_strategy(
        st, closed, forming, snap,
        ltf_closed=[ltf_m1_bear], ltf_forming=None,
        ltf_mid_closed=[ltf_m5_bull], ltf_mid_forming=None,
        live_bid=live_bid, now_s=bar_t + 360, parent_bar_sec=900, cfg=cfg,
    )
    assert d_m5_veto.action == "VETO"
    assert d_m5_veto.reason == "mid_ltf_bullish_break_above_ema"

    # 3. Dual-LTF (M1 + M5) ALIGNED: BOTH M1 and M5 bearish off EMA 9 -> dual_ltf_m1_m5_momentum_confirmed!
    st2 = LaneState(last_closed_bar_t=closed[-1].t)
    step_lane_strategy(
        st2, closed, forming, snap, ltf_closed=[], ltf_forming=None,
        live_bid=ef - 0.01, now_s=bar_t + 180, parent_bar_sec=900, cfg=cfg,
    )
    ltf_m5_bear = Bar(t=bar_t, o=ef_live, h=ef_live + 0.02, l=live_bid - 0.02, c=live_bid)
    d_m5_ok = step_lane_strategy(
        st2, closed, forming, snap,
        ltf_closed=[ltf_m1_bear], ltf_forming=None,
        ltf_mid_closed=[ltf_m5_bear], ltf_mid_forming=None,
        live_bid=live_bid, now_s=bar_t + 360, parent_bar_sec=900, cfg=cfg,
    )
    assert d_m5_ok.action == "ENTER"
    assert d_m5_ok.reason == "dual_ltf_m1_m5_momentum_confirmed"


def test_mode4_indicator_signal_refinement_strict_and_closed_trigger():
    """Verify FC_ImpulseDisplacement_Pro Mode 4 signal triggers next-bar LTF watch & enforces strict refinement."""
    cfg = _cfg()
    closed = _downtrend_series()
    snap = compute_snapshot(closed, 900, cfg.indicator)
    assert snap is not None and snap.trend_dir == -1

    # Craft a clean closed Mode 4 bearish Line-Touch Reaction bar wicking into Premium off EMA 9!
    t_m4 = closed[-1].t + 900
    ef = snap.ema_fast
    touch_h = _premium_ema9_touch_high(snap)
    m4_bar = Bar(
        t=t_m4,
        o=ef - 0.01,
        h=touch_h,
        l=ef - 0.16,
        c=ef - 0.14,
        v=160.0,
    )
    closed_m4 = [*closed, m4_bar]
    snap_m4 = compute_snapshot(closed_m4, 900, cfg.indicator)
    assert snap_m4 is not None and snap_m4.trend_dir == -1
    smc_m4 = compute_smc_context(closed_m4, snap_m4, 900, t_m4 + 900, cfg)
    assert smc_m4.mode4_signal.signal_dir == -1
    assert smc_m4.mode4_signal.reason == "mode4_closed_signal_sell"

    # Strict mode ALLOWS entry when Mode 4 closed signal just fired & next candle opens bearish!
    cfg_strict = cfg.model_copy(deep=True)
    cfg_strict.mode4_refinement.mode = "strict"
    st = LaneState(last_closed_bar_t=closed[-1].t)
    t_next = t_m4 + 900
    bid_bear = min(m4_bar.c - 0.05, snap_m4.ema_fast - 0.15 * snap_m4.atr)
    forming_next = Bar(t=t_next, o=m4_bar.c, h=m4_bar.c + 0.01, l=bid_bear - 0.01, c=bid_bear)
    ltf_bear = Bar(t=t_next, o=m4_bar.c, h=m4_bar.c + 0.01, l=bid_bear - 0.01, c=bid_bear)

    d = step_lane_strategy(
        st, closed_m4, forming_next, snap_m4,
        ltf_closed=[ltf_bear], ltf_forming=None,
        live_bid=bid_bear, now_s=t_next + 90, parent_bar_sec=900, cfg=cfg_strict,
    )
    assert d.action == "ENTER"
    assert d.side == -1
    assert "mode4_closed_signal" in d.confluence_tags
