"""Causal Top-Down Smart Money Concepts (SMC), Regime, Premium/Discount & Mode 4 Refinement.

Strictly zero look-ahead bias: every Order Block, FVG, iFVG, Liquidity Level, Sweep,
Premium/Discount dealing range, Regime/Phase classification, Prior-Candle Momentum check,
and Mode 4 indicator signal is computed solely from closed candles up to the current bar.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Literal, Sequence

import numpy as np

from .config import (
    IndicatorConfig,
    LineReactionConfig,
    Mode4RefinementConfig,
    PremiumDiscountConfig,
    SMCConfig,
    StrategyConfig,
)
from .indicators import (
    Bar,
    IndicatorSnapshot,
    InternalStructure,
    StructView,
    calc_ema,
    calc_wilder_adx,
    calc_wilder_atr,
    is_bb_kc_squeeze,
)
from .sessions import SessionLiquidity, extract_session_liquidity

MarketRegime = Literal["UPTREND", "DOWNTREND", "RANGING"]
TrendPhase = Literal["CONTINUATION", "REVERSAL", "NONE"]
PDZone = Literal["DISCOUNT", "EQUILIBRIUM", "PREMIUM"]


@dataclass(frozen=True, slots=True)
class FVGZone:
    direction: int          # +1 bullish (support), -1 bearish (resistance)
    bottom: float
    top: float
    formed_t: int
    inverted: bool = False  # True => iFVG (flipped after body close through far boundary)
    tested: bool = False


@dataclass(frozen=True, slots=True)
class OrderBlock:
    direction: int          # +1 bullish demand OB, -1 bearish supply OB
    bottom: float
    top: float
    formed_t: int
    origin_event: str       # "BOS", "CHOCH", or "DISPLACEMENT"
    tested: bool = False


@dataclass(frozen=True, slots=True)
class LiquidityLevel:
    kind: str               # "BSL", "SSL", "EQH", "EQL", "PDH", "PDL", "ASIAN_HIGH", "ASIAN_LOW", "LONDON_HIGH", "LONDON_LOW"
    side: int               # +1 buy-side (above price / highs), -1 sell-side (below price / lows)
    price: float
    bar_t: int
    swept: bool = False
    sweep_t: int | None = None


@dataclass(frozen=True, slots=True)
class PremiumDiscount:
    valid: bool
    range_low: float | None
    range_high: float | None
    equilibrium: float | None
    position: float | None  # 0.0 = range_low, 0.5 = equilibrium, 1.0 = range_high
    zone: PDZone | None
    anchor: str             # "struct_leg" | "swing_lookback" | "unavailable"


@dataclass(frozen=True, slots=True)
class TrendContext:
    regime: MarketRegime
    phase: TrendPhase
    swing_state: str        # e.g. "POST_LL_PULLBACK", "POST_HH_PULLBACK", "POST_CHOCH_BEAR", "RANGING_CHOP"
    ema_cross_count: int
    overlap_ratio: float
    htf_bias: int = 0       # +1 Bull, -1 Bear, 0 Neutral/Unavailable
    htf_pd_zone: PDZone | None = None
    htf_pd_position: float | None = None


@dataclass(frozen=True, slots=True)
class PriorMomentumContext:
    pullback_orderly: bool
    opposing_displacement: bool
    momentum_shifting_with_trend: bool
    consecutive_opposing_bars: int
    note: str = ""


@dataclass(frozen=True, slots=True)
class MomentumDecayContext:
    """Tracks post-impulse momentum freshness, climax absorption wicks & LL/HH sweep-without-close."""

    bars_since_extreme: int | None
    momentum_expired: bool
    climax_absorption_warning: bool
    ll_hh_swept_without_close: bool
    note: str = ""


@dataclass(frozen=True, slots=True)
class Mode4SignalRefinement:
    signal_dir: int                 # +1 / -1 / 0 on the latest closed bar
    recent_signal_dir: int          # most recent confirmed Mode 4 signal within recent_signal_bars
    bars_since_signal: int | None   # 0 = just closed bar, 1 = prev bar, etc.
    forming_projection_dir: int     # +1 / -1 / 0 if forming bar currently meets Mode 4 line-touch geometry
    reason: str = ""


@dataclass(frozen=True, slots=True)
class SMCContext:
    active_obs: tuple[OrderBlock, ...]
    active_fvgs: tuple[FVGZone, ...]
    active_ifvgs: tuple[FVGZone, ...]
    liquidity_levels: tuple[LiquidityLevel, ...]
    recent_sweeps: tuple[LiquidityLevel, ...]
    session_liquidity: SessionLiquidity
    pd_at_close: PremiumDiscount
    trend: TrendContext
    prior_momentum: PriorMomentumContext
    momentum_decay: MomentumDecayContext
    mode4_signal: Mode4SignalRefinement


@dataclass(frozen=True, slots=True)
class SurroundingsVerdict:
    allowed: bool
    veto_reason: str | None = None
    force_wait_close: bool = False
    require_strict_ltf_structure: bool = False
    confluence_score: int = 0
    confluence_tags: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)
    pd_contact: PremiumDiscount | None = None
    pd_live: PremiumDiscount | None = None
    nearest_opposing_ob_dist_atr: float | None = None
    draw_on_liquidity: float | None = None


def compute_premium_discount(
    closed_bars: Sequence[Bar],
    price: float,
    atr: float,
    struct: StructView,
    cfg: PremiumDiscountConfig,
) -> PremiumDiscount:
    """Compute causal Premium/Discount dealing range (0.0=low, 0.5=EQ, 1.0=high)."""
    if not math.isfinite(price) or not math.isfinite(atr) or atr <= 0.0:
        return PremiumDiscount(False, None, None, None, None, None, "unavailable")

    r_low: float | None = None
    r_high: float | None = None
    anchor = "unavailable"

    # 1. Primary: active causal structural dealing leg (guard -> leg_tip)
    if struct.bias in (-1, 1) and struct.guard is not None and struct.leg_tip is not None:
        g_px = struct.guard.price
        t_px = struct.leg_tip.price
        lo = min(g_px, t_px)
        hi = max(g_px, t_px)
        if (hi - lo) >= cfg.min_range_atr * atr:
            r_low, r_high = lo, hi
            anchor = "struct_leg"

    # 2. Fallback: recent causal swing dealing range
    if r_low is None or r_high is None:
        sub = closed_bars[-cfg.swing_fallback_lookback :]
        if len(sub) >= 5:
            lo = min(b.l for b in sub)
            hi = max(b.h for b in sub)
            if (hi - lo) >= cfg.min_range_atr * atr:
                r_low, r_high = lo, hi
                anchor = "swing_lookback"

    if r_low is None or r_high is None or r_high <= r_low:
        return PremiumDiscount(False, None, None, None, None, None, "unavailable")

    height = r_high - r_low
    eq = 0.5 * (r_low + r_high)
    pos = (price - r_low) / height
    if pos < 0.50 - 1e-6:
        zone: PDZone = "DISCOUNT"
    elif pos > 0.50 + 1e-6:
        zone = "PREMIUM"
    else:
        zone = "EQUILIBRIUM"

    return PremiumDiscount(
        valid=True,
        range_low=round(r_low, 5),
        range_high=round(r_high, 5),
        equilibrium=round(eq, 5),
        position=round(pos, 4),
        zone=zone,
        anchor=anchor,
    )


def _scan_fvgs_and_ifvgs(
    bars: Sequence[Bar],
    atr_arr: np.ndarray,
    start_idx: int,
    cfg: SMCConfig,
) -> tuple[list[FVGZone], list[FVGZone]]:
    """Causally build unmitigated FVGs and flipped iFVGs across closed bars."""
    fvgs: list[dict] = []
    ifvgs: list[dict] = []
    n = len(bars)

    for i in range(max(2, start_idx), n):
        b = bars[i]
        a = float(atr_arr[i]) if math.isfinite(atr_arr[i]) and atr_arr[i] > 0.0 else 0.0

        # 1. Update existing FVGs on bar i close (mitigation or inversion into iFVG!)
        next_fvgs: list[dict] = []
        for z in fvgs:
            if z["direction"] == 1:
                if b.l <= z["top"]:
                    z["tested"] = True
                if b.c < z["bottom"]:
                    # Bullish FVG violated downward -> flips into Bearish iFVG!
                    ifvgs.append(
                        {
                            "direction": -1,
                            "bottom": z["bottom"],
                            "top": z["top"],
                            "formed_t": b.t,
                            "tested": False,
                        }
                    )
                    continue
            else:
                if b.h >= z["bottom"]:
                    z["tested"] = True
                if b.c > z["top"]:
                    # Bearish FVG violated upward -> flips into Bullish iFVG!
                    ifvgs.append(
                        {
                            "direction": 1,
                            "bottom": z["bottom"],
                            "top": z["top"],
                            "formed_t": b.t,
                            "tested": False,
                        }
                    )
                    continue
            next_fvgs.append(z)
        fvgs = next_fvgs

        # 2. Update existing iFVGs on bar i close
        next_ifvgs: list[dict] = []
        for z in ifvgs:
            if z["direction"] == 1:
                if b.l <= z["top"]:
                    z["tested"] = True
                if b.c < z["bottom"]:
                    continue  # invalidated
            else:
                if b.h >= z["bottom"]:
                    z["tested"] = True
                if b.c > z["top"]:
                    continue  # invalidated
            next_ifvgs.append(z)
        ifvgs = next_ifvgs

        # 3. Detect new causal 3-bar FVG completed at closed bar i
        if a > 0.0:
            b2 = bars[i - 2]
            min_gap = cfg.min_fvg_atr * a
            if b.l > b2.h and (b.l - b2.h) >= min_gap:
                fvgs.append(
                    {
                        "direction": 1,
                        "bottom": b2.h,
                        "top": b.l,
                        "formed_t": b.t,
                        "tested": False,
                    }
                )
            elif b.h < b2.l and (b2.l - b.h) >= min_gap:
                fvgs.append(
                    {
                        "direction": -1,
                        "bottom": b.h,
                        "top": b2.l,
                        "formed_t": b.t,
                        "tested": False,
                    }
                )

    out_fvgs = [
        FVGZone(z["direction"], z["bottom"], z["top"], z["formed_t"], False, z["tested"])
        for z in fvgs[-12:]
    ]
    out_ifvgs = [
        FVGZone(z["direction"], z["bottom"], z["top"], z["formed_t"], True, z["tested"])
        for z in ifvgs[-12:]
    ]
    return out_fvgs, out_ifvgs


def _scan_order_blocks(
    bars: Sequence[Bar],
    atr_arr: np.ndarray,
    struct_events: Sequence[int],
    start_idx: int,
    cfg: SMCConfig,
) -> list[OrderBlock]:
    """Causally detect institutional Order Blocks on BOS/CHoCH or strong displacement."""
    obs: list[dict] = []
    seen_t: set[tuple[int, int]] = set()
    n = len(bars)

    for i in range(max(1, start_idx), n):
        b = bars[i]
        a = float(atr_arr[i]) if math.isfinite(atr_arr[i]) and atr_arr[i] > 0.0 else 0.0

        # 1. Mitigate existing OBs strictly on bar i close beyond outer boundary
        alive: list[dict] = []
        for ob in obs:
            if ob["direction"] == 1:
                if b.l <= ob["top"]:
                    ob["tested"] = True
                if b.c < ob["bottom"]:
                    continue  # broken & invalidated
            else:
                if b.h >= ob["bottom"]:
                    ob["tested"] = True
                if b.c > ob["top"]:
                    continue  # broken & invalidated
            alive.append(ob)
        obs = alive

        # 2. Check if bar i produced a causal BOS/CHoCH or strong displacement candle
        ev = struct_events[i] if i < len(struct_events) else 0
        trigger_dir = 0
        origin = ""
        if abs(ev) == 2:
            trigger_dir = 1 if ev > 0 else -1
            origin = "CHOCH"
        elif abs(ev) in (1, 3):
            trigger_dir = 1 if ev > 0 else -1
            origin = "BOS"
        elif a > 0.0 and b.body >= cfg.ob_disp_atr * a:
            if b.is_bull and b.clv_bull >= 0.60:
                trigger_dir = 1
                origin = "DISPLACEMENT"
            elif b.is_bear and b.clv_bear >= 0.60:
                trigger_dir = -1
                origin = "DISPLACEMENT"

        if trigger_dir != 0:
            # Find the last opposite-color candle before bar i within ob_lookback
            lo_k = max(0, i - cfg.ob_lookback)
            for k in range(i - 1, lo_k - 1, -1):
                cand = bars[k]
                if (trigger_dir == 1 and cand.is_bear) or (trigger_dir == -1 and cand.is_bull):
                    key = (trigger_dir, cand.t)
                    if key not in seen_t:
                        seen_t.add(key)
                        obs.append(
                            {
                                "direction": trigger_dir,
                                "bottom": cand.l,
                                "top": cand.h,
                                "formed_t": cand.t,
                                "origin_event": origin,
                                "tested": False,
                            }
                        )
                    break

    return [
        OrderBlock(
            o["direction"],
            o["bottom"],
            o["top"],
            o["formed_t"],
            o["origin_event"],
            o["tested"],
        )
        for o in obs[-10:]
    ]


def _scan_liquidity_and_sweeps(
    bars: Sequence[Bar],
    atr: float,
    swing_depth: int,
    start_idx: int,
    session_liq: SessionLiquidity,
    cfg: SMCConfig,
) -> tuple[list[LiquidityLevel], list[LiquidityLevel]]:
    """Causally extract swing BSL/SSL, EQH/EQL, session levels & recent wick sweeps."""
    n = len(bars)
    s = max(1, swing_depth)
    eq_tol = cfg.eq_level_tol_atr * atr if atr > 0.0 else 0.0

    swing_highs: list[tuple[int, float, int]] = []  # (confirm_idx, price, bar_t)
    swing_lows: list[tuple[int, float, int]] = []

    for mid_i in range(max(s, start_idx), n - s):
        mid = bars[mid_i]
        left = bars[mid_i - s : mid_i]
        right = bars[mid_i + 1 : mid_i + s + 1]
        if all(mid.h >= q.h for q in left) and all(mid.h > q.h for q in right):
            swing_highs.append((mid_i + s, mid.h, mid.t))
        if all(mid.l <= q.l for q in left) and all(mid.l < q.l for q in right):
            swing_lows.append((mid_i + s, mid.l, mid.t))

    raw_levels: list[tuple[str, int, float, int, int]] = []  # (kind, side, price, bar_t, known_idx)

    # Mark EQH/EQL when two confirmed swings cluster tightly
    for idx_h, (k_idx, px, bt) in enumerate(swing_highs[-8:]):
        kind = "BSL"
        for prev_k, prev_px, _ in swing_highs[max(0, len(swing_highs) - 8) : len(swing_highs) - 8 + idx_h]:
            if abs(px - prev_px) <= eq_tol:
                kind = "EQH"
                break
        raw_levels.append((kind, 1, px, bt, k_idx))

    for idx_l, (k_idx, px, bt) in enumerate(swing_lows[-8:]):
        kind = "SSL"
        for prev_k, prev_px, _ in swing_lows[max(0, len(swing_lows) - 8) : len(swing_lows) - 8 + idx_l]:
            if abs(px - prev_px) <= eq_tol:
                kind = "EQL"
                break
        raw_levels.append((kind, -1, px, bt, k_idx))

    # Add causal session & prior-day liquidity pools
    anchor_t = bars[-1].t if bars else 0
    for kind, side, px in (
        ("PDH", 1, session_liq.pdh),
        ("PDL", -1, session_liq.pdl),
        ("ASIAN_HIGH", 1, session_liq.asian_high),
        ("ASIAN_LOW", -1, session_liq.asian_low),
        ("LONDON_HIGH", 1, session_liq.london_high),
        ("LONDON_LOW", -1, session_liq.london_low),
    ):
        if px is not None:
            raw_levels.append((kind, side, px, anchor_t, max(0, n - cfg.sweep_recent_bars - 1)))

    # Evaluate causal wick sweeps over recent closed bars
    sweep_start = max(0, n - cfg.sweep_recent_bars)
    levels_out: list[LiquidityLevel] = []
    sweeps_out: list[LiquidityLevel] = []

    for kind, side, px, bt, known_idx in raw_levels:
        swept = False
        sweep_t: int | None = None
        check_from = max(known_idx + 1, sweep_start)
        for j in range(check_from, n):
            bj = bars[j]
            if side == 1 and bj.h > px and bj.c < px:
                swept = True
                sweep_t = bj.t
            elif side == -1 and bj.l < px and bj.c > px:
                swept = True
                sweep_t = bj.t
        lvl = LiquidityLevel(kind=kind, side=side, price=px, bar_t=bt, swept=swept, sweep_t=sweep_t)
        levels_out.append(lvl)
        if swept:
            sweeps_out.append(lvl)

    return levels_out, sweeps_out


def _classify_regime_and_phase(
    bars: Sequence[Bar],
    ema_fast_arr: np.ndarray,
    snap: IndicatorSnapshot,
    bar_seconds: int,
    ind_cfg: IndicatorConfig,
    lr_cfg: LineReactionConfig,
    smc_cfg: SMCConfig,
    *,
    struct_events: Sequence[int] | None = None,
    htf_bias: int = 0,
    htf_pd: PremiumDiscount | None = None,
) -> TrendContext:
    """Explicitly classify Market Regime (UPTREND/DOWNTREND/RANGING) & Trend Phase (CONTINUATION/REVERSAL)."""
    # Compute short-window overlap & EMA-9 side-flip choppiness over last 8 closed bars
    w = min(8, len(bars))
    sub = bars[-w:]
    sum_rng = sum(b.range for b in sub)
    net_disp = abs(sub[-1].c - sub[0].o) if w >= 2 else 0.0
    overlap = max(0.0, 1.0 - (net_disp / sum_rng)) if sum_rng > 0.0 else 1.0

    crosses = 0
    prev_side = 0
    for k in range(len(bars) - w, len(bars)):
        ef_k = float(ema_fast_arr[k])
        if not math.isfinite(ef_k):
            continue
        side_k = 1 if bars[k].c > ef_k else (-1 if bars[k].c < ef_k else 0)
        if side_k != 0 and prev_side != 0 and side_k != prev_side:
            crosses += 1
        if side_k != 0:
            prev_side = side_k

    # Check if market is clearly RANGING (flat chop OR rapid back-and-forth CHoCH whipsaw!)
    ema_sep_ok = snap.atr > 0.0 and abs(snap.ema_fast - snap.ema_slow) >= lr_cfg.min_ema_sep_atr * snap.atr
    choppy_box = (
        overlap >= smc_cfg.ranging_max_overlap_ratio
        and crosses >= 3
        and snap.adx < (ind_cfg.min_adx + 6.0)
    )
    whipsaw_chop = False
    if struct_events and len(struct_events) >= 6:
        win = struct_events[-smc_cfg.choch_whipsaw_window_bars:]
        choch_flips = sum(1 for ev in win if abs(ev) == 2)
        if choch_flips >= smc_cfg.max_recent_choch_flips and (
            (snap.atr > 0.0 and abs(snap.ema_fast - snap.ema_slow) < 0.45 * snap.atr)
            or overlap >= 0.62
        ):
            whipsaw_chop = True

    if (
        not snap.ready
        or snap.in_squeeze
        or snap.adx < ind_cfg.min_adx
        or not ema_sep_ok
        or snap.trend_dir == 0
        or choppy_box
        or whipsaw_chop
    ):
        return TrendContext(
            regime="RANGING",
            phase="NONE",
            swing_state="RANGING_WHIPSAW" if whipsaw_chop else "RANGING_CHOP",
            ema_cross_count=crosses,
            overlap_ratio=round(overlap, 3),
            htf_bias=htf_bias,
            htf_pd_zone=htf_pd.zone if htf_pd and htf_pd.valid else None,
            htf_pd_position=htf_pd.position if htf_pd and htf_pd.valid else None,
        )

    d = snap.trend_dir
    regime: MarketRegime = "UPTREND" if d == 1 else "DOWNTREND"

    # Distinguish REVERSAL (fresh post-CHoCH) vs CONTINUATION (established BOS / HH-HL or LH-LL)
    last_close_s = snap.last_bar.t + bar_seconds
    is_recent_choch = (
        snap.struct.last_choch_s is not None
        and (last_close_s - snap.struct.last_choch_s) <= smc_cfg.reversal_window_bars * bar_seconds
    )

    if is_recent_choch:
        phase: TrendPhase = "REVERSAL"
        swing_state = "POST_CHOCH_BULL" if d == 1 else "POST_CHOCH_BEAR"
    else:
        phase = "CONTINUATION"
        if d == -1:
            # Check if we recently formed a fresh Lower Low (leg_tip) and are pulling back up toward EMA 9
            swing_state = (
                "POST_LL_PULLBACK"
                if (snap.struct.leg_tip is not None and snap.last_bar.c > snap.struct.leg_tip.price)
                else "DOWNTREND_IMPULSE"
            )
        else:
            swing_state = (
                "POST_HH_PULLBACK"
                if (snap.struct.leg_tip is not None and snap.last_bar.c < snap.struct.leg_tip.price)
                else "UPTREND_IMPULSE"
            )

    return TrendContext(
        regime=regime,
        phase=phase,
        swing_state=swing_state,
        ema_cross_count=crosses,
        overlap_ratio=round(overlap, 3),
        htf_bias=htf_bias,
        htf_pd_zone=htf_pd.zone if htf_pd and htf_pd.valid else None,
        htf_pd_position=htf_pd.position if htf_pd and htf_pd.valid else None,
    )


def _evaluate_prior_momentum(
    bars: Sequence[Bar],
    trend_dir: int,
    atr: float,
    smc_cfg: SMCConfig,
) -> PriorMomentumContext:
    """Inspect the last 3-4 closed parent candles for pullback exhaustion vs violent opposing shift."""
    if trend_dir not in (-1, 1) or len(bars) < 3 or atr <= 0.0:
        return PriorMomentumContext(True, False, False, 0, "insufficient_history")

    recent = bars[-4:]
    last = recent[-1]
    prev = recent[-2]

    # Count consecutive opposing closed candles leading right into the current bar
    consec_opp = 0
    for b in reversed(recent):
        if (trend_dir == -1 and b.is_bull) or (trend_dir == 1 and b.is_bear):
            consec_opp += 1
        else:
            break

    # Detect violent opposing displacement on the immediately preceding closed candle
    if trend_dir == -1:
        opp_disp = (
            last.is_bull
            and last.body >= smc_cfg.prior_opposing_disp_atr * atr
            and last.clv_bull >= 0.70
            and last.upper_wick_ratio < 0.15
        )
        shifting_with = (
            last.is_bear
            or last.upper_wick_ratio >= 0.28
            or (last.is_bull and prev.is_bull and last.body < 0.65 * prev.body)
        )
    else:
        opp_disp = (
            last.is_bear
            and last.body >= smc_cfg.prior_opposing_disp_atr * atr
            and last.clv_bear >= 0.70
            and last.lower_wick_ratio < 0.15
        )
        shifting_with = (
            last.is_bull
            or last.lower_wick_ratio >= 0.28
            or (last.is_bear and prev.is_bear and last.body < 0.65 * prev.body)
        )

    if opp_disp:
        note = "prior_bar_opposing_displacement"
    elif consec_opp >= 3 and not shifting_with:
        note = "three_bar_opposing_run"
    elif shifting_with:
        note = "momentum_aligned_or_decelerating"
    else:
        note = "orderly_pullback"

    return PriorMomentumContext(
        pullback_orderly=not opp_disp,
        opposing_displacement=opp_disp,
        momentum_shifting_with_trend=shifting_with,
        consecutive_opposing_bars=consec_opp,
        note=note,
    )


def _evaluate_momentum_decay(
    bars: Sequence[Bar],
    snap: IndicatorSnapshot,
    recent_sweeps: Sequence[LiquidityLevel],
    bar_seconds: int,
    smc_cfg: SMCConfig,
) -> MomentumDecayContext:
    """Detect stale post-impulse pullbacks, climax absorption wicks & LL/HH sweep-without-close."""
    d = snap.trend_dir
    atr = snap.atr
    if d not in (-1, 1) or atr <= 0.0 or len(bars) < 3:
        return MomentumDecayContext(None, False, False, False, "not_applicable")

    # 1. Measure bars elapsed since active structural extreme (LL in downtrend / HH in uptrend)
    bars_since: int | None = None
    if snap.struct.leg_tip is not None:
        bars_since = max(0, (snap.last_bar.t - snap.struct.leg_tip.bar_s) // max(1, bar_seconds))

    expired = (
        smc_cfg.max_pullback_bars_after_extreme > 0
        and bars_since is not None
        and bars_since > smc_cfg.max_pullback_bars_after_extreme
    )

    # 2. Detect opposing climax absorption wicks / reversal pinbars at the extreme (e.g. V-bottom!)
    climax_warn = False
    recent3 = bars[-3:]
    for b in recent3:
        if d == -1:
            # Long lower rejection wick on a big bar OR strong bullish reversal pin/engulfing off the low
            if (b.lower_wick_ratio >= smc_cfg.climax_absorption_wick_ratio and b.range >= 1.30 * atr) or (
                b.is_bull and b.body >= 0.90 * atr and b.lower_wick_ratio >= 0.30
            ):
                climax_warn = True
                break
        else:
            if (b.upper_wick_ratio >= smc_cfg.climax_absorption_wick_ratio and b.range >= 1.30 * atr) or (
                b.is_bear and b.body >= 0.90 * atr and b.upper_wick_ratio >= 0.30
            ):
                climax_warn = True
                break

    # 3. Distinguish LL/HH liquidity sweep WITHOUT close (SSL swept in downtrend / BSL swept in uptrend)
    # Check BOTH formal liquidity-level sweeps AND immediate active-wave LL/HH wick sweeps without a close!
    swept_no_close = any(
        (d == -1 and sw.side == -1 and sw.kind in ("SSL", "EQL", "PDL", "ASIAN_LOW", "LONDON_LOW"))
        or (d == 1 and sw.side == 1 and sw.kind in ("BSL", "EQH", "PDH", "ASIAN_HIGH", "LONDON_HIGH"))
        for sw in recent_sweeps
    )
    if not swept_no_close and len(bars) >= 6:
        n_bars = len(bars)
        for idx in range(max(4, n_bars - 3), n_bars):
            b = bars[idx]
            prior_win = bars[max(0, idx - 10):idx]
            if not prior_win:
                continue
            if d == -1:
                prior_ll = min(x.l for x in prior_win)
                if b.l < prior_ll and b.c > prior_ll:
                    swept_no_close = True
                    break
            else:
                prior_hh = max(x.h for x in prior_win)
                if b.h > prior_hh and b.c < prior_hh:
                    swept_no_close = True
                    break
    if swept_no_close and bars[-1].range > 0.0:
        # If the sweep candle itself printed a strong opposing rejection wick -> climax absorption!
        if (d == -1 and bars[-1].lower_wick_ratio >= 0.40) or (d == 1 and bars[-1].upper_wick_ratio >= 0.40):
            climax_warn = True

    if expired:
        note = f"impulse_momentum_expired_{bars_since}_bars_since_extreme"
    elif climax_warn:
        note = "climax_absorption_reversal_warning"
    elif swept_no_close:
        note = "extreme_liquidity_swept_no_close"
    else:
        note = "impulse_momentum_fresh"

    return MomentumDecayContext(
        bars_since_extreme=bars_since,
        momentum_expired=expired,
        climax_absorption_warning=climax_warn,
        ll_hh_swept_without_close=swept_no_close,
        note=note,
    )


def find_aligned_ob_bridge_touch(
    smc: SMCContext,
    forming_bar: Bar,
    trend_dir: int,
    ema_fast: float,
    ema_slow: float,
    atr: float,
    smc_cfg: SMCConfig,
) -> OrderBlock | None:
    """Detect when a pullback taps an aligned unmitigated Order Block sitting just below/above EMA 9.

    Example (downtrend): the last green candle before a bearish BOS formed a Bearish OB slightly
    below EMA 9; if price pulls back into that OB and starts rejecting down on M1, we can enter
    before downtrend momentum ends without waiting in vain for price to reach EMA 9.
    """
    if not smc_cfg.enabled or not smc_cfg.enable_ob_reaction_bridge or atr <= 0.0:
        return None
    bridge_dist = smc_cfg.ob_bridge_max_dist_ema_atr * atr
    tol = smc_cfg.zone_touch_tol_atr * atr

    # Prefer the most recent aligned OB sitting between live price and the EMA 9/21 zone
    for ob in reversed(smc.active_obs):
        if ob.direction != trend_dir:
            continue
        if trend_dir == -1:
            # Bearish OB near or slightly below EMA 9 (and not way above EMA 21)
            in_ema_band = (ob.top >= ema_fast - bridge_dist) and (ob.bottom <= ema_slow + 0.55 * atr)
            touched = (forming_bar.h >= ob.bottom - 0.05 * atr) and (forming_bar.h <= ob.top + tol)
            if in_ema_band and touched:
                return ob
        else:
            in_ema_band = (ob.bottom <= ema_fast + bridge_dist) and (ob.top >= ema_slow - 0.55 * atr)
            touched = (forming_bar.l <= ob.top + 0.05 * atr) and (forming_bar.l >= ob.bottom - tol)
            if in_ema_band and touched:
                return ob
    return None


def _evaluate_mode4_indicator_signal(
    bars: Sequence[Bar],
    ef_arr: np.ndarray,
    es_arr: np.ndarray,
    em_arr: np.ndarray,
    atr_arr: np.ndarray,
    adx_arr: np.ndarray,
    struct_bias_arr: Sequence[int],
    forming_bar: Bar | None,
    snap: IndicatorSnapshot,
    cfg: StrategyConfig,
) -> Mode4SignalRefinement:
    """Exact causal Python mirror of FC_ImpulseDisplacement_Pro v1.11 Mode 4 (Line-Touch Reaction)."""
    ind = cfg.indicator
    lr = cfg.line_reaction
    m4 = cfg.mode4_refinement
    n = len(bars)
    close_arr = np.array([b.c for b in bars], dtype=np.float64)

    def _check_closed_bar(i: int) -> int:
        if i < 3 or i >= n:
            return 0
        b = bars[i]
        bp = bars[i - 1]
        ef, ef_p, ef_p2 = float(ef_arr[i]), float(ef_arr[i - 1]), float(ef_arr[i - 2])
        es, es_p2 = float(es_arr[i]), float(es_arr[i - 2])
        em = float(em_arr[i])
        atr = float(atr_arr[i])
        adx = float(adx_arr[i])
        sb = struct_bias_arr[i]

        if not all(math.isfinite(x) for x in (ef, ef_p, ef_p2, es, es_p2, em, atr, adx)) or atr <= 0.0:
            return 0
        if b.range <= 0.0 or b.range > m4.max_spike_atr * atr:
            return 0
        if adx < ind.min_adx or abs(ef - es) < lr.min_ema_sep_atr * atr:
            return 0
        if is_bb_kc_squeeze(close_arr[: i + 1], atr, ind.bb_period, ind.bb_dev, ind.kc_mult):
            return 0

        # Count prior consecutive same-dir bars before i
        prior_bull = 0
        prior_bear = 0
        for k in range(i - 1, max(-1, i - 5), -1):
            if bars[k].is_bull:
                if prior_bear > 0:
                    break
                prior_bull += 1
            elif bars[k].is_bear:
                if prior_bull > 0:
                    break
                prior_bear += 1
            else:
                break

        tol = lr.touch_tol_atr * atr
        max_stretch = lr.max_close_from_ema_atr * atr

        # Bullish Mode 4 Line-Touch Reaction
        if sb == 1 and ef > es and ef >= ef_p2 and es >= es_p2 and prior_bull <= m4.max_prior_same_dir:
            if not ind.require_macro_align or b.c > em:
                touched_now = (b.l <= ef + tol) and (b.l >= es - 0.55 * atr)
                touched_prev = (bp.l <= ef_p + tol) and (bp.c <= bp.o) and (b.l <= ef + 0.35 * atr)
                reaction = (
                    b.c > ef
                    and b.c > es
                    and (b.c - ef) <= max_stretch
                    and (
                        (b.is_bull and b.clv_bull >= 0.55 and b.body >= m4.min_body_atr * atr)
                        or (b.lower_wick_ratio >= m4.min_wick_ratio and b.clv_bull >= 0.50)
                    )
                )
                if (touched_now or touched_prev) and reaction:
                    return 1

        # Bearish Mode 4 Line-Touch Reaction
        if sb == -1 and ef < es and ef <= ef_p2 and es <= es_p2 and prior_bear <= m4.max_prior_same_dir:
            if not ind.require_macro_align or b.c < em:
                touched_now = (b.h >= ef - tol) and (b.h <= es + 0.55 * atr)
                touched_prev = (bp.h >= ef_p - tol) and (bp.c >= bp.o) and (b.h >= ef - 0.35 * atr)
                reaction = (
                    b.c < ef
                    and b.c < es
                    and (ef - b.c) <= max_stretch
                    and (
                        (b.is_bear and b.clv_bear >= 0.55 and b.body >= m4.min_body_atr * atr)
                        or (b.upper_wick_ratio >= m4.min_wick_ratio and b.clv_bear >= 0.50)
                    )
                )
                if (touched_now or touched_prev) and reaction:
                    return -1

        return 0

    latest_sig = _check_closed_bar(n - 1)
    recent_dir = latest_sig
    bars_since: int | None = 0 if latest_sig != 0 else None

    if recent_dir == 0:
        for offset in range(1, min(m4.recent_signal_bars, n - 3)):
            d = _check_closed_bar(n - 1 - offset)
            if d != 0:
                recent_dir = d
                bars_since = offset
                break

    # Check live forming candle Mode 4 touch geometry (non-repainting live preview)
    form_dir = 0
    if forming_bar is not None and snap.ready and snap.atr > 0.0 and snap.trend_dir != 0:
        tol = lr.touch_tol_atr * snap.atr
        if snap.trend_dir == 1:
            if forming_bar.l <= snap.ema_fast + tol and forming_bar.l >= snap.ema_slow - 0.55 * snap.atr and forming_bar.c > snap.ema_fast:
                form_dir = 1
        else:
            if forming_bar.h >= snap.ema_fast - tol and forming_bar.h <= snap.ema_slow + 0.55 * snap.atr and forming_bar.c < snap.ema_fast:
                form_dir = -1

    if latest_sig != 0:
        why = f"mode4_closed_signal_{'buy' if latest_sig == 1 else 'sell'}"
    elif recent_dir != 0:
        why = f"mode4_recent_signal_{bars_since}bars_ago"
    elif form_dir != 0:
        why = f"mode4_forming_touch_{'buy' if form_dir == 1 else 'sell'}"
    else:
        why = "no_active_mode4_signal"

    return Mode4SignalRefinement(
        signal_dir=latest_sig,
        recent_signal_dir=recent_dir,
        bars_since_signal=bars_since,
        forming_projection_dir=form_dir,
        reason=why,
    )


def compute_smc_context(
    closed_bars: Sequence[Bar],
    snap: IndicatorSnapshot,
    bar_seconds: int,
    now_s: float,
    cfg: StrategyConfig,
    *,
    forming_bar: Bar | None = None,
    htf_closed: Sequence[Bar] | None = None,
    htf_bar_seconds: int = 3600,
) -> SMCContext:
    """Compute the complete causal Top-Down SMC + Regime + P/D + Mode 4 Refinement context."""
    n = len(closed_bars)
    ind = cfg.indicator
    smc_cfg = cfg.smc

    high = np.array([b.h for b in closed_bars], dtype=np.float64)
    low = np.array([b.l for b in closed_bars], dtype=np.float64)
    close = np.array([b.c for b in closed_bars], dtype=np.float64)

    ef_arr = calc_ema(close, ind.ema_fast)
    es_arr = calc_ema(close, ind.ema_slow)
    em_arr = calc_ema(close, ind.ema_macro)
    atr_arr = calc_wilder_atr(high, low, close, ind.atr_period)
    adx_arr = calc_wilder_adx(high, low, close, ind.adx_period)

    # Single causal InternalStructure pass to collect per-bar BOS/CHoCH events & bias history
    st_engine = InternalStructure(ind.swing_depth)
    struct_events: list[int] = []
    struct_bias_hist: list[int] = []
    for b in closed_bars:
        v = st_engine.update(b, b.t + bar_seconds)
        struct_events.append(v.event_code)
        struct_bias_hist.append(v.bias)

    start_idx = max(2, n - smc_cfg.lookback_bars)
    fvgs, ifvgs = _scan_fvgs_and_ifvgs(closed_bars, atr_arr, start_idx, smc_cfg)
    obs = _scan_order_blocks(closed_bars, atr_arr, struct_events, start_idx, smc_cfg)
    sess_liq = extract_session_liquidity(closed_bars, now_s)
    liq_levels, recent_sweeps = _scan_liquidity_and_sweeps(
        closed_bars, snap.atr, ind.swing_depth, start_idx, sess_liq, smc_cfg
    )

    # Optional Higher-Timeframe (HTF) top-down bias & P/D check
    htf_bias = 0
    htf_pd: PremiumDiscount | None = None
    if htf_closed and len(htf_closed) >= 2 * ind.swing_depth + 5:
        htf_st = InternalStructure(ind.swing_depth)
        htf_view = StructView()
        for hb in htf_closed:
            htf_view = htf_st.update(hb, hb.t + htf_bar_seconds)
        htf_bias = htf_view.bias
        htf_h = np.array([b.h for b in htf_closed], dtype=np.float64)
        htf_l = np.array([b.l for b in htf_closed], dtype=np.float64)
        htf_c = np.array([b.c for b in htf_closed], dtype=np.float64)
        htf_atr_arr = calc_wilder_atr(htf_h, htf_l, htf_c, ind.atr_period)
        htf_atr = float(htf_atr_arr[-1]) if len(htf_atr_arr) and math.isfinite(htf_atr_arr[-1]) else snap.atr
        htf_pd = compute_premium_discount(
            htf_closed, snap.last_bar.c, htf_atr, htf_view, smc_cfg.premium_discount
        )

    pd_close = compute_premium_discount(
        closed_bars, snap.last_bar.c, snap.atr, snap.struct, smc_cfg.premium_discount
    )
    trend = _classify_regime_and_phase(
        closed_bars,
        ef_arr,
        snap,
        bar_seconds,
        ind,
        cfg.line_reaction,
        smc_cfg,
        struct_events=struct_events,
        htf_bias=htf_bias,
        htf_pd=htf_pd,
    )
    prior_mom = _evaluate_prior_momentum(closed_bars, snap.trend_dir, snap.atr, smc_cfg)
    mom_decay = _evaluate_momentum_decay(closed_bars, snap, recent_sweeps, bar_seconds, smc_cfg)
    mode4 = _evaluate_mode4_indicator_signal(
        closed_bars, ef_arr, es_arr, em_arr, atr_arr, adx_arr, struct_bias_hist, forming_bar, snap, cfg
    )

    return SMCContext(
        active_obs=tuple(obs),
        active_fvgs=tuple(fvgs),
        active_ifvgs=tuple(ifvgs),
        liquidity_levels=tuple(liq_levels),
        recent_sweeps=tuple(recent_sweeps),
        session_liquidity=sess_liq,
        pd_at_close=pd_close,
        trend=trend,
        prior_momentum=prior_mom,
        momentum_decay=mom_decay,
        mode4_signal=mode4,
    )


def evaluate_entry_surroundings(
    smc: SMCContext,
    closed_bars: Sequence[Bar],
    struct: StructView,
    side: int,
    contact_price: float,
    live_bid: float,
    atr: float,
    cfg: StrategyConfig,
    *,
    is_final_entry: bool = False,
    zone: str = "EMA9",
) -> SurroundingsVerdict:
    """Evaluate all Top-Down SMC surroundings before arming or executing a Mode 4 entry.

    Checks:
      1. Market Regime (blocks RANGING) & Trend Phase (CONTINUATION vs REVERSAL).
      2. HTF Top-Down Alignment (when configured).
      3. Core Premium / Discount Rule: BUY in Discount, SELL in Premium.
      4. Opposing Order Block consolidation / obstacle guard (never trade straight into an OB wall).
      5. Aligned OB / FVG / iFVG pullback confluence & Liquidity Sweep detection.
      6. Prior-candle opposing displacement check (forces wait-for-close instead of early jump).
      7. Mode 4 (FC_ImpulseDisplacement_Pro) indicator refinement & confluence threshold.
    """
    if not cfg.smc.enabled or side not in (-1, 1) or atr <= 0.0:
        return SurroundingsVerdict(allowed=True)

    smc_cfg = cfg.smc
    pd_cfg = smc_cfg.premium_discount
    td_cfg = cfg.top_down
    m4_cfg = cfg.mode4_refinement

    tags: list[str] = []
    warnings: list[str] = []

    # 1. Market Regime & Phase
    if smc_cfg.block_ranging_regime and smc.trend.regime == "RANGING":
        return SurroundingsVerdict(
            allowed=False,
            veto_reason=f"ranging_market_regime_overlap_{smc.trend.overlap_ratio}",
        )
    if (side == 1 and smc.trend.regime != "UPTREND") or (side == -1 and smc.trend.regime != "DOWNTREND"):
        return SurroundingsVerdict(
            allowed=False,
            veto_reason=f"regime_mismatch_{smc.trend.regime.lower()}",
        )
    if smc.trend.phase == "REVERSAL" and not smc_cfg.allow_reversal_entries:
        return SurroundingsVerdict(allowed=False, veto_reason="reversal_phase_disabled")
    if smc.momentum_decay.momentum_expired:
        return SurroundingsVerdict(
            allowed=False,
            veto_reason=smc.momentum_decay.note,
        )
    require_strict_ltf = smc.momentum_decay.climax_absorption_warning
    if require_strict_ltf:
        warnings.append("climax_absorption_require_ltf_structure_confirm")
    if smc.momentum_decay.ll_hh_swept_without_close:
        warnings.append("extreme_liquidity_swept_no_close")
    if smc.trend.phase == "CONTINUATION":
        tags.append(f"trend_{smc.trend.swing_state.lower()}")
    elif smc.trend.phase == "REVERSAL":
        tags.append(f"reversal_{smc.trend.swing_state.lower()}")

    # 2. Higher-Timeframe (HTF) Top-Down Alignment
    if smc.trend.htf_bias != 0:
        if smc.trend.htf_bias == side:
            tags.append("htf_aligned")
        else:
            if td_cfg.require_htf_alignment:
                return SurroundingsVerdict(allowed=False, veto_reason="htf_bias_opposing")
            warnings.append("htf_bias_opposing")

    if td_cfg.block_htf_opposite_extreme_pd and smc.trend.htf_pd_position is not None:
        if side == 1 and smc.trend.htf_pd_position > 0.70:
            return SurroundingsVerdict(allowed=False, veto_reason="htf_deep_premium_blocks_buy")
        if side == -1 and smc.trend.htf_pd_position < 0.30:
            return SurroundingsVerdict(allowed=False, veto_reason="htf_deep_discount_blocks_sell")

    # 3. Core Value Rule: BUY in Discount, SELL in Premium
    # Strict <= 50% / >= 50% on REVERSAL & deep EMA 21 setups; realistic continuation pullback
    # value band on active BOS EMA 9 / OB_EMA9 trend rides (still blocking extreme chasing!).
    pd_contact = compute_premium_discount(closed_bars, contact_price, atr, struct, pd_cfg)
    pd_live = compute_premium_discount(closed_bars, live_bid, atr, struct, pd_cfg)
    is_cont_ema9 = smc.trend.phase == "CONTINUATION" and zone in ("EMA9", "OB_EMA9")
    eff_buy_max = pd_cfg.continuation_buy_max_pd if is_cont_ema9 else pd_cfg.buy_max_pd
    eff_sell_min = pd_cfg.continuation_sell_min_pd if is_cont_ema9 else pd_cfg.sell_min_pd
    if pd_cfg.enabled and pd_contact.valid and pd_contact.position is not None:
        if side == 1:
            if pd_contact.position > eff_buy_max:
                return SurroundingsVerdict(
                    allowed=False,
                    veto_reason=f"buy_in_premium_pd_{pd_contact.position:.3f}_gt_{eff_buy_max}",
                    pd_contact=pd_contact,
                    pd_live=pd_live,
                )
            if (
                is_final_entry
                and pd_live.valid
                and pd_live.position is not None
                and pd_live.position > 1.0 - pd_cfg.min_room_to_extreme_pd
            ):
                return SurroundingsVerdict(
                    allowed=False,
                    veto_reason=f"buy_live_chased_near_range_high_pd_{pd_live.position:.3f}",
                    pd_contact=pd_contact,
                    pd_live=pd_live,
                )
            tags.append("discount_buy" if pd_contact.position <= pd_cfg.buy_max_pd else "continuation_pullback_buy")
        else:
            if pd_contact.position < eff_sell_min:
                return SurroundingsVerdict(
                    allowed=False,
                    veto_reason=f"sell_in_discount_pd_{pd_contact.position:.3f}_lt_{eff_sell_min}",
                    pd_contact=pd_contact,
                    pd_live=pd_live,
                )
            if (
                is_final_entry
                and pd_live.valid
                and pd_live.position is not None
                and pd_live.position < pd_cfg.min_room_to_extreme_pd
            ):
                return SurroundingsVerdict(
                    allowed=False,
                    veto_reason=f"sell_live_chased_near_range_low_pd_{pd_live.position:.3f}",
                    pd_contact=pd_contact,
                    pd_live=pd_live,
                )
            tags.append("premium_sell" if pd_contact.position >= pd_cfg.sell_min_pd else "continuation_pullback_sell")

    # 4. Order Blocks: Block opposing OB wall / consolidation; reward aligned OB support/resistance
    tol = smc_cfg.zone_touch_tol_atr * atr
    min_ob_room = smc_cfg.min_room_to_opposing_ob_atr * atr
    nearest_opp_ob_atr: float | None = None

    for ob in smc.active_obs:
        if ob.direction == -side:
            # Check if live price is INSIDE the opposing OB or immediately blocked ahead of it!
            inside_opp = (ob.bottom - 0.05 * atr) <= live_bid <= (ob.top + 0.05 * atr)
            if side == 1:
                dist = 0.0 if inside_opp else (ob.bottom - live_bid if ob.bottom >= live_bid else None)
            else:
                dist = 0.0 if inside_opp else (live_bid - ob.top if ob.top <= live_bid else None)

            if dist is not None:
                dist_atr = dist / atr
                if nearest_opp_ob_atr is None or dist_atr < nearest_opp_ob_atr:
                    nearest_opp_ob_atr = round(dist_atr, 3)
                if smc_cfg.block_opposing_ob and (inside_opp or dist < min_ob_room):
                    return SurroundingsVerdict(
                        allowed=False,
                        veto_reason=f"opposing_order_block_ahead_{dist_atr:.2f}atr",
                        pd_contact=pd_contact,
                        pd_live=pd_live,
                        nearest_opposing_ob_dist_atr=nearest_opp_ob_atr,
                    )
        else:
            # Same-direction OB acting as institutional backing near our pullback contact
            if (ob.bottom - tol) <= contact_price <= (ob.top + tol):
                if "aligned_ob_zone" not in tags:
                    tags.append("aligned_ob_zone")

    # 5. FVG & iFVG Pullback Confluence + Opposing FVG Awareness
    for fvg in smc.active_fvgs:
        if fvg.direction == side:
            if (fvg.bottom - tol) <= contact_price <= (fvg.top + tol):
                if "aligned_fvg_pullback" not in tags:
                    tags.append("aligned_fvg_pullback")
        else:
            inside_opp_fvg = fvg.bottom <= live_bid <= fvg.top
            dist_fvg = (
                0.0
                if inside_opp_fvg
                else (
                    (fvg.bottom - live_bid if fvg.bottom >= live_bid else None)
                    if side == 1
                    else (live_bid - fvg.top if fvg.top <= live_bid else None)
                )
            )
            if dist_fvg is not None and dist_fvg < 0.35 * atr:
                if smc_cfg.block_opposing_fvg:
                    return SurroundingsVerdict(
                        allowed=False,
                        veto_reason="opposing_unmitigated_fvg_ahead",
                        pd_contact=pd_contact,
                        pd_live=pd_live,
                        nearest_opposing_ob_dist_atr=nearest_opp_ob_atr,
                    )
                if "opposing_fvg_nearby" not in warnings:
                    warnings.append("opposing_fvg_nearby")

    for ifvg in smc.active_ifvgs:
        if ifvg.direction == side:
            if (ifvg.bottom - tol) <= contact_price <= (ifvg.top + tol):
                if "aligned_ifvg_flip" not in tags:
                    tags.append("aligned_ifvg_flip")

    # 6. Liquidity Sweeps & Draw-on-Liquidity Target
    for sw in smc.recent_sweeps:
        # Bearish sweep of BSL (+1) supports SELL (-1); Bullish sweep of SSL (-1) supports BUY (+1)
        if (side == -1 and sw.side == 1) or (side == 1 and sw.side == -1):
            tag = f"liquidity_sweep_{sw.kind.lower()}"
            if tag not in tags:
                tags.append(tag)

    # Identify nearest unswept external liquidity pool in our trade direction (Draw on Liquidity)
    draw_target: float | None = None
    best_draw_dist = float("inf")
    for lvl in smc.liquidity_levels:
        if lvl.swept:
            continue
        if side == 1 and lvl.side == 1 and lvl.price > live_bid + 0.25 * atr:
            d_px = lvl.price - live_bid
            if d_px < best_draw_dist:
                best_draw_dist = d_px
                draw_target = lvl.price
        elif side == -1 and lvl.side == -1 and lvl.price < live_bid - 0.25 * atr:
            d_px = live_bid - lvl.price
            if d_px < best_draw_dist:
                best_draw_dist = d_px
                draw_target = lvl.price

    # 7. Prior Candles & Momentum Shift Gate
    force_wait_close = False
    if smc.prior_momentum.opposing_displacement:
        force_wait_close = True
        warnings.append("prior_bar_opposing_displacement_wait_close")
    elif smc.prior_momentum.momentum_shifting_with_trend:
        tags.append("prior_momentum_aligned")

    # 8. Mode 4 (FC_ImpulseDisplacement_Pro) Indicator Refinement
    m4 = smc.mode4_signal
    mode4_aligned = (
        m4.signal_dir == side
        or m4.recent_signal_dir == side
        or m4.forming_projection_dir == side
    )
    if m4.signal_dir == side:
        tags.append("mode4_closed_signal")
    elif m4.recent_signal_dir == side:
        tags.append("mode4_recent_signal")
    elif m4.forming_projection_dir == side:
        tags.append("mode4_forming_touch")

    # Compute institutional confluence score from independent refinement factors
    score = 0
    if mode4_aligned:
        score += 1
    if any(t in tags for t in ("aligned_fvg_pullback", "aligned_ifvg_flip")):
        score += 1
    if "aligned_ob_zone" in tags:
        score += 1
    if any(t.startswith("liquidity_sweep_") for t in tags):
        score += 1
    if "htf_aligned" in tags:
        score += 1
    if smc.trend.swing_state in ("POST_LL_PULLBACK", "POST_HH_PULLBACK"):
        score += 1

    if is_final_entry:
        if m4_cfg.mode == "strict" and not mode4_aligned:
            return SurroundingsVerdict(
                allowed=False,
                veto_reason="mode4_strict_signal_missing",
                confluence_score=score,
                confluence_tags=tuple(tags),
                warnings=tuple(warnings),
                pd_contact=pd_contact,
                pd_live=pd_live,
                nearest_opposing_ob_dist_atr=nearest_opp_ob_atr,
                draw_on_liquidity=draw_target,
            )
        if m4_cfg.mode == "confluence" and score < m4_cfg.min_confluence_score:
            return SurroundingsVerdict(
                allowed=False,
                veto_reason=f"confluence_score_{score}_below_{m4_cfg.min_confluence_score}",
                confluence_score=score,
                confluence_tags=tuple(tags),
                warnings=tuple(warnings),
                pd_contact=pd_contact,
                pd_live=pd_live,
                nearest_opposing_ob_dist_atr=nearest_opp_ob_atr,
                draw_on_liquidity=draw_target,
            )

    return SurroundingsVerdict(
        allowed=True,
        force_wait_close=force_wait_close,
        require_strict_ltf_structure=require_strict_ltf,
        confluence_score=score,
        confluence_tags=tuple(tags),
        warnings=tuple(warnings),
        pd_contact=pd_contact,
        pd_live=pd_live,
        nearest_opposing_ob_dist_atr=nearest_opp_ob_atr,
        draw_on_liquidity=draw_target,
    )
