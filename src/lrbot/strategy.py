"""Pure Mode 4 Dynamic EMA 9/21 Line-Touch Reaction, Top-Down SMC & Quantum Timing Engine.

Implements the complete Top-Down + 6-Scenario Mode 4 Playbook:
  0. Session-Level Gate: London, New York & London/NY Overlap (DST-aware).
  1. Top-Down Market Structure & SMC Surroundings:
     - Regime & Internal Trend Phase: UPTREND / DOWNTREND vs RANGING (blocked),
       CONTINUATION (post-LL/HH pullback) vs REVERSAL (post-CHoCH), plus HTF bias.
     - Core Dealing-Range Rule: BUY at Discount (<= 50%), SELL at Premium (>= 50%).
     - Order Blocks (never trade directly into an opposing OB consolidation wall;
       reward aligned OB backing), FVGs & flipped iFVGs (pullback confluence),
       and Liquidity Levels / Sweeps (EQH/EQL, BSL/SSL, Asian H/L, PDH/PDL).
     - Prior-Candle Momentum Shift check (blocks early jump against opposing displacement).
     - Mode 4 (FC_ImpulseDisplacement_Pro v1.11) indicator signal refinement.
  2. Active-Wave Fibonacci Pullback validation on EMA 9 / EMA 21 contact.
  3. Quantum Candle-Timing + Multi-LTF (M1 + M5) Momentum Inspection:
     - Early/mid-candle contact: watch M1 & M5 for genuine trend momentum off the line.
     - Late-candle contact: wait for parent candle close, verify EMA respect, then inspect
       the next candle's opening M1/M5 momentum before entering.
  4. EMA 9 Disrespect -> Watch EMA 21 Second-Line Defense (when Internal Structure holds).
  5. Open-Trade Protection: immediate close on EMA 9/21 close disrespect, intrabar fakeout
     snapback, or opposing Internal Market Structure CHoCH.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Sequence

from .config import SessionsConfig, StrategyConfig
from .indicators import (
    Bar,
    FibContext,
    IndicatorSnapshot,
    calc_ema,
    evaluate_trend_fibonacci,
    project_live_ema,
)
from .ltf import LTFAnalysis, analyze_ltf_structure
from .smc import (
    SMCContext,
    SurroundingsVerdict,
    compute_smc_context,
    evaluate_entry_surroundings,
    find_aligned_ob_bridge_touch,
)

LanePhase = Literal[
    "IDLE",
    "WATCHING_EMA21",
    "PENDING_EARLY_LTF",
    "AWAIT_CLOSE_FOR_NEXT_BAR",
    "PENDING_NEXT_OPEN_LTF",
]
EntryZone = Literal["EMA9", "EMA21", "OB_EMA9", "SWEEP_EMA"]


@dataclass
class LaneState:
    phase: LanePhase = "IDLE"
    trend_dir: int = 0               # +1 BUY, -1 SELL
    zone: EntryZone = "EMA9"
    contact_bar_t: int = 0           # parent bar open timestamp where contact occurred
    contact_time_s: float = 0.0      # epoch seconds when contact was first detected
    contact_extreme: float = 0.0     # wick extreme (high for SELL, low for BUY)
    contact_ema_level: float = 0.0   # EMA 9 or EMA 21 price at contact
    fib_retrace: float | None = None
    fib_nearest: float | None = None
    last_closed_bar_t: int = 0
    last_entry_bar_t: int = 0
    last_entry_bar_idx: int = -10_000
    notes: str = ""

    def reset_to_idle(self, reason: str = "") -> None:
        self.phase = "IDLE"
        self.trend_dir = 0
        self.zone = "EMA9"
        self.contact_bar_t = 0
        self.contact_time_s = 0.0
        self.contact_extreme = 0.0
        self.contact_ema_level = 0.0
        self.fib_retrace = None
        self.fib_nearest = None
        self.notes = reason

    def arm_ema21_watch(self, trend_dir: int, bar_t: int, reason: str = "") -> None:
        self.phase = "WATCHING_EMA21"
        self.trend_dir = trend_dir
        self.zone = "EMA21"
        self.contact_bar_t = bar_t
        self.contact_time_s = 0.0
        self.contact_extreme = 0.0
        self.contact_ema_level = 0.0
        self.fib_retrace = None
        self.fib_nearest = None
        self.notes = reason

    def to_dict(self) -> dict:
        return {
            "phase": self.phase,
            "trend_dir": self.trend_dir,
            "zone": self.zone,
            "contact_bar_t": self.contact_bar_t,
            "contact_time_s": self.contact_time_s,
            "contact_extreme": self.contact_extreme,
            "contact_ema_level": self.contact_ema_level,
            "fib_retrace": self.fib_retrace,
            "fib_nearest": self.fib_nearest,
            "last_closed_bar_t": self.last_closed_bar_t,
            "last_entry_bar_t": self.last_entry_bar_t,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "LaneState":
        s = cls()
        for k in (
            "phase",
            "trend_dir",
            "zone",
            "contact_bar_t",
            "contact_time_s",
            "contact_extreme",
            "contact_ema_level",
            "fib_retrace",
            "fib_nearest",
            "last_closed_bar_t",
            "last_entry_bar_t",
        ):
            if k in data:
                setattr(s, k, data[k])
        return s


@dataclass(frozen=True, slots=True)
class StrategyDecision:
    action: Literal["NONE", "ENTER", "STATE_CHANGE", "VETO"]
    side: int = 0                    # +1 BUY, -1 SELL
    zone: EntryZone = "EMA9"
    timing_branch: str = ""
    reason: str = ""
    touch_extreme: float = 0.0
    ema_fast_live: float = 0.0
    ema_slow_live: float = 0.0
    atr: float = 0.0
    fib: FibContext | None = None
    phase_after: LanePhase = "IDLE"
    # Top-Down Session & SMC telemetry
    session: str = ""
    regime: str = ""
    trend_phase: str = ""
    swing_state: str = ""
    pd_position: float | None = None
    pd_zone: str | None = None
    confluence_score: int = 0
    confluence_tags: tuple[str, ...] = field(default_factory=tuple)
    mode4_reason: str = ""
    draw_on_liquidity: float | None = None
    ltf_struct_bias: int = 0
    ltf_ema_stack: int = 0
    momentum_decay_note: str = ""
    sweep_level: float = 0.0


@dataclass
class TrackedPosition:
    ticket: int
    symbol: str
    timeframe: str
    side: int                        # +1 BUY, -1 SELL
    zone: EntryZone                  # "EMA9", "EMA21", "OB_EMA9", or "SWEEP_EMA"
    entry_price: float
    initial_sl: float
    tp: float
    entry_bar_t: int
    entry_atr: float
    best_favorable_px: float = 0.0
    breakeven_done: bool = False
    sweep_level: float = 0.0
    batch_id: str = ""
    batch_index: int = 1
    batch_size: int = 1
    extra: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.best_favorable_px <= 0.0:
            self.best_favorable_px = self.entry_price


@dataclass(frozen=True, slots=True)
class ProtectionAction:
    action: Literal["HOLD", "CLOSE", "MOVE_SL"]
    reason: str = ""
    new_sl: float | None = None


def _trend_is_valid(
    snap: IndicatorSnapshot,
    cfg: StrategyConfig,
    *,
    allow_ema9_pullback_bend: bool = False,
) -> int:
    """Return +1 (valid Mode 4 uptrend), -1 (valid Mode 4 downtrend), or 0."""
    ind = cfg.indicator
    lr = cfg.line_reaction
    d = snap.trend_dir
    if d == 0 or not snap.ready or snap.atr <= 0.0:
        return 0
    if snap.adx < ind.min_adx:
        return 0
    if abs(snap.ema_fast - snap.ema_slow) < lr.min_ema_sep_atr * snap.atr:
        return 0

    if d == 1:
        if snap.ema_slow < snap.ema_slow_prev2:
            return 0
        if not allow_ema9_pullback_bend and snap.ema_fast < snap.ema_fast_prev2:
            return 0
        if ind.require_macro_align and snap.last_bar.c <= snap.ema_macro:
            return 0
    else:
        if snap.ema_slow > snap.ema_slow_prev2:
            return 0
        if not allow_ema9_pullback_bend and snap.ema_fast > snap.ema_fast_prev2:
            return 0
        if ind.require_macro_align and snap.last_bar.c >= snap.ema_macro:
            return 0
    return d


def _ltf_momentum_state(
    ltf_closed: Sequence[Bar],
    ltf_forming: Bar | None,
    trend_dir: int,
    ema_level: float,
    live_bid: float,
    contact_time_s: float,
    min_reject_move: float,
    min_wick_ratio: float,
    require_ltf: bool,
    *,
    ltf_mid_closed: Sequence[Bar] | None = None,
    ltf_mid_forming: Bar | None = None,
    ltf_analysis: LTFAnalysis | None = None,
    require_ltf_structure_guard: bool = True,
    strict_ltf_structure: bool = False,
    block_ltf_squeeze: bool = False,
) -> tuple[Literal["CONFIRMED", "OPPOSING_VETO", "WAIT"], str]:
    """Inspect Primary LTF (M1 structure + EMA 9/21 + bars) & optional Mid-LTF (M5) for real momentum.

    Returns:
      - "CONFIRMED": price is back on trend side of EMA/OB with genuine trend-aligned LTF momentum.
      - "OPPOSING_VETO": M1 structure/EMA flipped against trend OR strong opposing M1/M5 blast-through.
      - "WAIT": still indecisive; continue watching within the active window.
    """
    recent_closed = [b for b in ltf_closed if b.t >= int(contact_time_s) - 60][-3:]
    last_ltf = recent_closed[-1] if recent_closed else (ltf_closed[-1] if ltf_closed else None)

    on_trend_side = (
        (live_bid > ema_level + min_reject_move)
        if trend_dir == 1
        else (live_bid < ema_level - min_reject_move)
    )

    if not require_ltf:
        if on_trend_side:
            return "CONFIRMED", "price_rejected_off_ema"
        return "WAIT", "awaiting_price_rejection"

    # -1. Full M1 Internal Structure & EMA 9/21 Stack Guard (catches V-bottom / V-top M1 reversals!)
    ltf_struct_ready = ltf_analysis is not None and ltf_analysis.ready
    if ltf_struct_ready and ltf_analysis is not None:
        if require_ltf_structure_guard and ltf_analysis.opposing_reversal_active(trend_dir):
            return "OPPOSING_VETO", "ltf_structure_and_ema_flipped_against_trend"
        if block_ltf_squeeze and ltf_analysis.in_squeeze:
            return "WAIT", "ltf_in_squeeze_awaiting_expansion"

    # 0. Check Mid-LTF (e.g. M5 on M15) for unmistakable opposing momentum shift
    mid_aligned = False
    if ltf_mid_closed:
        recent_mid = [b for b in ltf_mid_closed if b.t >= int(contact_time_s) - 300]
        last_mid = recent_mid[-1] if recent_mid else None
        if last_mid is not None:
            if trend_dir == -1:
                if last_mid.is_bull and last_mid.c > ema_level and last_mid.clv_bull >= 0.62:
                    return "OPPOSING_VETO", "mid_ltf_bullish_break_above_ema"
                if (
                    (last_mid.is_bear and last_mid.c < ema_level and last_mid.clv_bear >= 0.55)
                    or (last_mid.upper_wick_ratio >= min_wick_ratio and last_mid.c < ema_level)
                ):
                    mid_aligned = True
            else:
                if last_mid.is_bear and last_mid.c < ema_level and last_mid.clv_bear >= 0.62:
                    return "OPPOSING_VETO", "mid_ltf_bearish_break_below_ema"
                if (
                    (last_mid.is_bull and last_mid.c > ema_level and last_mid.clv_bull >= 0.55)
                    or (last_mid.lower_wick_ratio >= min_wick_ratio and last_mid.c > ema_level)
                ):
                    mid_aligned = True

    if ltf_mid_forming is not None and ltf_mid_forming.range > 0.0:
        if trend_dir == -1:
            if ltf_mid_forming.is_bull and ltf_mid_forming.c > ema_level + min_reject_move and ltf_mid_forming.clv_bull >= 0.72:
                return "OPPOSING_VETO", "mid_ltf_forming_bullish_thrust_above_ema"
            if ltf_mid_forming.is_bear and ltf_mid_forming.c < ema_level and ltf_mid_forming.clv_bear >= 0.58:
                mid_aligned = True
        else:
            if ltf_mid_forming.is_bear and ltf_mid_forming.c < ema_level - min_reject_move and ltf_mid_forming.clv_bear >= 0.72:
                return "OPPOSING_VETO", "mid_ltf_forming_bearish_thrust_below_ema"
            if ltf_mid_forming.is_bull and ltf_mid_forming.c > ema_level and ltf_mid_forming.clv_bull >= 0.58:
                mid_aligned = True

    # 1. Check Primary LTF (e.g. M1) closed bar for unmistakable opposing breakout through EMA
    if last_ltf is not None and last_ltf.t >= int(contact_time_s):
        if trend_dir == -1:
            if last_ltf.is_bull and last_ltf.c > ema_level and last_ltf.clv_bull >= 0.60:
                return "OPPOSING_VETO", "ltf_bullish_break_above_ema"
            if (
                last_ltf.is_bull
                and last_ltf.body > 0.0
                and last_ltf.clv_bull >= 0.65
                and live_bid >= last_ltf.c
            ):
                return "OPPOSING_VETO", "ltf_bullish_momentum_against_sell"
        else:
            if last_ltf.is_bear and last_ltf.c < ema_level and last_ltf.clv_bear >= 0.60:
                return "OPPOSING_VETO", "ltf_bearish_break_below_ema"
            if (
                last_ltf.is_bear
                and last_ltf.body > 0.0
                and last_ltf.clv_bear >= 0.65
                and live_bid <= last_ltf.c
            ):
                return "OPPOSING_VETO", "ltf_bearish_momentum_against_buy"

    # 2. Check Primary LTF forming bar for clean opposing thrust without rejection
    if ltf_forming is not None and ltf_forming.range > 0.0:
        if trend_dir == -1 and ltf_forming.is_bull and ltf_forming.c > ema_level + min_reject_move:
            if ltf_forming.clv_bull >= 0.75:
                return "OPPOSING_VETO", "ltf_forming_bullish_thrust_above_ema"
        if trend_dir == 1 and ltf_forming.is_bear and ltf_forming.c < ema_level - min_reject_move:
            if ltf_forming.clv_bear >= 0.75:
                return "OPPOSING_VETO", "ltf_forming_bearish_thrust_below_ema"

    # 3. Positive trend-aligned LTF confirmation!
    ltf_aligned_closed = False
    if last_ltf is not None and last_ltf.t >= int(contact_time_s) - 60:
        if trend_dir == -1:
            ltf_aligned_closed = (
                (last_ltf.is_bear and last_ltf.c < ema_level and last_ltf.clv_bear >= 0.55)
                or (last_ltf.upper_wick_ratio >= min_wick_ratio and last_ltf.c < ema_level)
            )
        else:
            ltf_aligned_closed = (
                (last_ltf.is_bull and last_ltf.c > ema_level and last_ltf.clv_bull >= 0.55)
                or (last_ltf.lower_wick_ratio >= min_wick_ratio and last_ltf.c > ema_level)
            )

    ltf_aligned_forming = False
    if ltf_forming is not None and ltf_forming.range > 0.0:
        if trend_dir == -1:
            ltf_aligned_forming = (
                ltf_forming.is_bear
                and ltf_forming.c < ema_level
                and ltf_forming.clv_bear >= 0.60
            )
        else:
            ltf_aligned_forming = (
                ltf_forming.is_bull
                and ltf_forming.c > ema_level
                and ltf_forming.clv_bull >= 0.60
            )

    # Under climax absorption warning, require M1 structure itself to confirm resumption when M1 history is available!
    if strict_ltf_structure and ltf_struct_ready and ltf_analysis is not None:
        if not ltf_analysis.shift_back_into_trend(trend_dir):
            return "WAIT", "climax_warning_awaiting_ltf_structure_shift"

    if on_trend_side and (ltf_aligned_closed or ltf_aligned_forming):
        if ltf_struct_ready and ltf_analysis is not None and ltf_analysis.trend_aligned(trend_dir):
            why = "dual_ltf_m1_m5_structure_confirmed" if mid_aligned else "ltf_structure_and_momentum_confirmed"
        elif mid_aligned:
            why = "dual_ltf_m1_m5_momentum_confirmed"
        else:
            why = "ltf_closed_rejection_confirmed" if ltf_aligned_closed else "ltf_live_momentum_confirmed"
        return "CONFIRMED", why

    return "WAIT", "awaiting_ltf_trend_momentum"


def _parent_bar_respected_ema(bar: Bar, trend_dir: int, ema_level: float, max_stretch: float) -> bool:
    if trend_dir == 1:
        return bar.c > ema_level and (bar.c - ema_level) <= max_stretch
    return bar.c < ema_level and (ema_level - bar.c) <= max_stretch


def _parent_bar_disrespected_ema(bar: Bar, trend_dir: int, ema_level: float) -> bool:
    if trend_dir == 1:
        return bar.c < ema_level
    return bar.c > ema_level


def _bar_touched_ema(
    bar: Bar,
    trend_dir: int,
    ema_level: float,
    tol: float,
    ema_slow: float,
    zone: EntryZone,
    atr: float,
) -> bool:
    if trend_dir == 1:
        if zone == "EMA9":
            return bar.l <= ema_level + tol and bar.l >= ema_slow - 0.55 * atr
        return bar.l <= ema_level + tol and bar.l >= ema_level - 0.75 * atr
    else:
        if zone == "EMA9":
            return bar.h >= ema_level - tol and bar.h <= ema_slow + 0.55 * atr
        return bar.h >= ema_level - tol and bar.h <= ema_level + 0.75 * atr


def _telemetry(
    session_name: str,
    smc: SMCContext | None,
    verdict: SurroundingsVerdict | None = None,
    ltf_an: LTFAnalysis | None = None,
) -> dict:
    pd_obj = (verdict.pd_contact if verdict and verdict.pd_contact else (smc.pd_at_close if smc else None))
    return {
        "session": session_name,
        "regime": smc.trend.regime if smc else "",
        "trend_phase": smc.trend.phase if smc else "",
        "swing_state": smc.trend.swing_state if smc else "",
        "pd_position": pd_obj.position if pd_obj and pd_obj.valid else None,
        "pd_zone": pd_obj.zone if pd_obj and pd_obj.valid else None,
        "confluence_score": verdict.confluence_score if verdict else 0,
        "confluence_tags": verdict.confluence_tags if verdict else (),
        "mode4_reason": smc.mode4_signal.reason if smc else "",
        "draw_on_liquidity": verdict.draw_on_liquidity if verdict else None,
        "ltf_struct_bias": ltf_an.struct_bias if ltf_an and ltf_an.ready else 0,
        "ltf_ema_stack": ltf_an.ema_stack if ltf_an and ltf_an.ready else 0,
        "momentum_decay_note": smc.momentum_decay.note if smc else "",
    }


def htf_ema_bias(
    closed_bars: Sequence[Bar] | None,
    *,
    fast: int = 9,
    slow: int = 21,
    macro: int | None = 50,
) -> int:
    """Strictly causal closed-bar HTF EMA stack alignment (+1 bull, -1 bear, 0 neutral)."""
    if not closed_bars:
        return 0
    min_req = (macro + 2) if macro is not None else (slow + 2)
    if len(closed_bars) < min_req:
        return 0
    import numpy as np

    closes = np.fromiter((b.c for b in closed_bars), dtype=np.float64, count=len(closed_bars))
    ef = calc_ema(closes, fast)[-1]
    es = calc_ema(closes, slow)[-1]
    if not (np.isfinite(ef) and np.isfinite(es)):
        return 0
    if macro is not None:
        em = calc_ema(closes, macro)[-1]
        if not np.isfinite(em):
            return 0
        if ef > es > em:
            return 1
        if ef < es < em:
            return -1
        return 0
    if ef > es:
        return 1
    if ef < es:
        return -1
    return 0


def evaluate_sweep_line_reaction(
    state: LaneState,
    closed_bars: Sequence[Bar],
    forming_bar: Bar,
    snap: IndicatorSnapshot,
    live_bid: float,
    live_ask: float,
    now_s: float,
    parent_bar_sec: int,
    cfg: StrategyConfig,
    *,
    new_bar_closed: bool,
    has_open_position: bool,
    session_name: str,
    h1_closed: Sequence[Bar] | None = None,
    h4_closed: Sequence[Bar] | None = None,
    h1_bias_override: int | None = None,
    h4_bias_override: int | None = None,
) -> StrategyDecision:
    """Empirically validated Pullback Liquidity-Sweep + EMA 9/21 Line-Reaction trigger.

    Evaluates strictly once on each newly closed parent candle (M30 default):
      1. H1 EMA 9/21/50 + optional H4 EMA 9/21 trend alignment.
      2. Symbol-agnostic spread-to-ATR efficiency guard (`spread <= max_spread_atr * ATR`).
      3. Completed candle sweeps prior `sweep_lookback_bars` (6h on M30) pullback extreme,
         reclaims cleanly back inside, prints a genuine rejection wick (`>= min_wick_ratio`),
         and interacts with the EMA 9/21 dynamic zone.
      4. Returns `ENTER` with `zone="SWEEP_EMA"`, `touch_extreme` = sweep wick tip (exact tight
         SL anchor), and `sweep_level` = swept liquidity price (exact early-invalidation close level).
    """
    sr = cfg.sweep_reaction
    ind = cfg.indicator
    atr = snap.atr
    ef = snap.ema_fast
    es = snap.ema_slow

    if not new_bar_closed:
        return StrategyDecision(
            "NONE",
            reason="awaiting_parent_bar_close",
            ema_fast_live=ef,
            ema_slow_live=es,
            atr=atr,
            phase_after=state.phase,
            session=session_name,
        )

    if has_open_position:
        return StrategyDecision(
            "NONE",
            reason="lane_already_has_open_position",
            ema_fast_live=ef,
            ema_slow_live=es,
            atr=atr,
            phase_after=state.phase,
            session=session_name,
        )

    if not snap.ready or atr <= 0.0 or len(closed_bars) < max(65, sr.sweep_lookback_bars + 2):
        return StrategyDecision(
            "NONE",
            reason="insufficient_history_for_sweep",
            ema_fast_live=ef,
            ema_slow_live=es,
            atr=atr,
            phase_after=state.phase,
            session=session_name,
        )

    # Cooldown in parent bars
    if state.last_entry_bar_t > 0 and sr.cooldown_bars > 0:
        bars_since = (forming_bar.t - state.last_entry_bar_t) // max(1, parent_bar_sec)
        if bars_since < sr.cooldown_bars:
            return StrategyDecision(
                "NONE",
                reason="sweep_cooldown_active",
                ema_fast_live=ef,
                ema_slow_live=es,
                atr=atr,
                phase_after=state.phase,
                session=session_name,
            )

    # Symbol-agnostic spread-to-ATR efficiency guard (skips dead spread-heavy bars on ANY asset!)
    spread = max(0.0, live_ask - live_bid)
    if spread > sr.max_spread_atr * atr:
        return StrategyDecision(
            "VETO",
            zone="SWEEP_EMA",
            timing_branch="sweep_close_confirm",
            reason="spread_to_atr_too_wide",
            ema_fast_live=ef,
            ema_slow_live=es,
            atr=atr,
            phase_after=state.phase,
            session=session_name,
        )

    # Higher-timeframe order-flow alignment (H1 EMA 9/21/50 + optional H4 EMA 9/21)
    h1_dir = (
        h1_bias_override
        if h1_bias_override is not None
        else htf_ema_bias(h1_closed, fast=ind.ema_fast, slow=ind.ema_slow, macro=ind.ema_macro)
    )
    if h1_dir == 0:
        return StrategyDecision(
            "NONE",
            reason="htf_h1_not_aligned",
            ema_fast_live=ef,
            ema_slow_live=es,
            atr=atr,
            phase_after=state.phase,
            session=session_name,
        )
    if sr.require_h4_alignment:
        h4_dir = (
            h4_bias_override
            if h4_bias_override is not None
            else htf_ema_bias(h4_closed, fast=ind.ema_fast, slow=ind.ema_slow, macro=None)
        )
        if h4_dir != h1_dir:
            return StrategyDecision(
                "NONE",
                side=h1_dir,
                reason="htf_h4_not_aligned_with_h1",
                ema_fast_live=ef,
                ema_slow_live=es,
                atr=atr,
                phase_after=state.phase,
                session=session_name,
            )

    bar = closed_bars[-1]
    rng = bar.range
    if rng < sr.min_range_atr * atr or rng <= 0.0:
        return StrategyDecision(
            "NONE",
            side=h1_dir,
            reason="sweep_bar_range_too_small",
            ema_fast_live=ef,
            ema_slow_live=es,
            atr=atr,
            phase_after=state.phase,
            session=session_name,
        )

    lookback_slice = closed_bars[-(sr.sweep_lookback_bars + 1) : -1]
    if h1_dir == 1:
        pool_low = min(b.l for b in lookback_slice)
        swept = bar.l < pool_low and bar.c > pool_low
        if not swept:
            return StrategyDecision(
                "NONE",
                side=1,
                reason="no_bullish_liquidity_sweep",
                ema_fast_live=ef,
                ema_slow_live=es,
                atr=atr,
                phase_after=state.phase,
                session=session_name,
            )
        if bar.lower_wick_ratio < sr.min_wick_ratio:
            return StrategyDecision(
                "VETO",
                side=1,
                zone="SWEEP_EMA",
                timing_branch="sweep_close_confirm",
                reason="sweep_rejection_wick_too_small",
                ema_fast_live=ef,
                ema_slow_live=es,
                atr=atr,
                phase_after=state.phase,
                session=session_name,
            )
        if sr.require_trend_candle_color and not bar.is_bull:
            return StrategyDecision(
                "VETO",
                side=1,
                zone="SWEEP_EMA",
                timing_branch="sweep_close_confirm",
                reason="sweep_candle_not_bullish",
                ema_fast_live=ef,
                ema_slow_live=es,
                atr=atr,
                phase_after=state.phase,
                session=session_name,
            )
        if sr.require_ema_zone_touch and not (
            bar.l <= ef + sr.ema9_touch_tol_atr * atr
            and bar.c > es - sr.ema21_close_tol_atr * atr
        ):
            return StrategyDecision(
                "VETO",
                side=1,
                zone="SWEEP_EMA",
                timing_branch="sweep_close_confirm",
                reason="sweep_outside_ema9_21_zone",
                ema_fast_live=ef,
                ema_slow_live=es,
                atr=atr,
                phase_after=state.phase,
                session=session_name,
            )
        sweep_ext = bar.l
        sweep_lvl = pool_low
    else:
        pool_high = max(b.h for b in lookback_slice)
        swept = bar.h > pool_high and bar.c < pool_high
        if not swept:
            return StrategyDecision(
                "NONE",
                side=-1,
                reason="no_bearish_liquidity_sweep",
                ema_fast_live=ef,
                ema_slow_live=es,
                atr=atr,
                phase_after=state.phase,
                session=session_name,
            )
        if bar.upper_wick_ratio < sr.min_wick_ratio:
            return StrategyDecision(
                "VETO",
                side=-1,
                zone="SWEEP_EMA",
                timing_branch="sweep_close_confirm",
                reason="sweep_rejection_wick_too_small",
                ema_fast_live=ef,
                ema_slow_live=es,
                atr=atr,
                phase_after=state.phase,
                session=session_name,
            )
        if sr.require_trend_candle_color and not bar.is_bear:
            return StrategyDecision(
                "VETO",
                side=-1,
                zone="SWEEP_EMA",
                timing_branch="sweep_close_confirm",
                reason="sweep_candle_not_bearish",
                ema_fast_live=ef,
                ema_slow_live=es,
                atr=atr,
                phase_after=state.phase,
                session=session_name,
            )
        if sr.require_ema_zone_touch and not (
            bar.h >= ef - sr.ema9_touch_tol_atr * atr
            and bar.c < es + sr.ema21_close_tol_atr * atr
        ):
            return StrategyDecision(
                "VETO",
                side=-1,
                zone="SWEEP_EMA",
                timing_branch="sweep_close_confirm",
                reason="sweep_outside_ema9_21_zone",
                ema_fast_live=ef,
                ema_slow_live=es,
                atr=atr,
                phase_after=state.phase,
                session=session_name,
            )
        sweep_ext = bar.h
        sweep_lvl = pool_high

    state.last_entry_bar_t = forming_bar.t
    state.reset_to_idle("entered_sweep_ema_reaction")
    tags = ("HTF_H1_H4_ALIGNED" if sr.require_h4_alignment else "HTF_H1_ALIGNED", "LIQ_SWEEP_RECLAIM", "EMA9_21_ZONE")
    return StrategyDecision(
        "ENTER",
        side=h1_dir,
        zone="SWEEP_EMA",
        timing_branch="sweep_close_confirm",
        reason="pullback_liquidity_sweep_ema_reclaim",
        touch_extreme=sweep_ext,
        ema_fast_live=ef,
        ema_slow_live=es,
        atr=atr,
        phase_after=state.phase,
        session=session_name,
        regime="UPTREND" if h1_dir == 1 else "DOWNTREND",
        trend_phase="SWEEP_CONTINUATION",
        confluence_score=len(tags),
        confluence_tags=tags,
        sweep_level=sweep_lvl,
    )


def step_lane_strategy(
    state: LaneState,
    closed_bars: Sequence[Bar],
    forming_bar: Bar,
    snap: IndicatorSnapshot,
    ltf_closed: Sequence[Bar],
    ltf_forming: Bar | None,
    live_bid: float,
    now_s: float,
    parent_bar_sec: int,
    cfg: StrategyConfig,
    *,
    has_open_position: bool = False,
    ltf_mid_closed: Sequence[Bar] | None = None,
    ltf_mid_forming: Bar | None = None,
    htf_closed: Sequence[Bar] | None = None,
    htf_bar_sec: int = 3600,
    sessions_cfg: SessionsConfig | None = None,
    market_tz: str = "Etc/GMT-2",
    smc_ctx: SMCContext | None = None,
    ltf_analysis: LTFAnalysis | None = None,
    ltf_bar_sec: int = 60,
    live_ask: float | None = None,
    h1_closed: Sequence[Bar] | None = None,
    h4_closed: Sequence[Bar] | None = None,
    h1_bias_override: int | None = None,
    h4_bias_override: int | None = None,
) -> StrategyDecision:
    """Advance the strategy state machine by one tick/poll (supports sweep_reaction & line_reaction)."""
    lr = cfg.line_reaction
    atr = snap.atr
    ef_live = project_live_ema(snap.ema_fast, live_bid, cfg.indicator.ema_fast)
    es_live = project_live_ema(snap.ema_slow, live_bid, cfg.indicator.ema_slow)

    just_closed = snap.last_bar
    new_bar_closed = just_closed.t > state.last_closed_bar_t
    prev_closed_t = state.last_closed_bar_t
    state.last_closed_bar_t = just_closed.t

    # ------------------------------------------------------------------
    # -1. Top-Down Session Gate (London, New York & LDN/NY Overlap)
    # ------------------------------------------------------------------
    session_name = ""
    if sessions_cfg is not None:
        sess = sessions_cfg.evaluate_session(now_s, market_tz)
        session_name = sess.active_session
        if not sess.entry_allowed:
            if state.phase != "IDLE":
                state.reset_to_idle(sess.block_reason or "outside_trading_session")
            return StrategyDecision(
                "NONE",
                reason=sess.block_reason or "outside_trading_session",
                ema_fast_live=ef_live,
                ema_slow_live=es_live,
                atr=atr,
                phase_after=state.phase,
                session=session_name,
            )

    # ------------------------------------------------------------------
    # -0.5. v0.5.0 Pullback Liquidity-Sweep + EMA 9/21 Reaction Mode
    # ------------------------------------------------------------------
    if cfg.entry_mode == "sweep_reaction":
        return evaluate_sweep_line_reaction(
            state=state,
            closed_bars=closed_bars,
            forming_bar=forming_bar,
            snap=snap,
            live_bid=live_bid,
            live_ask=live_ask if live_ask is not None else live_bid,
            now_s=now_s,
            parent_bar_sec=parent_bar_sec,
            cfg=cfg,
            new_bar_closed=new_bar_closed,
            has_open_position=has_open_position,
            session_name=session_name,
            h1_closed=h1_closed if h1_closed is not None else htf_closed,
            h4_closed=h4_closed,
            h1_bias_override=h1_bias_override,
            h4_bias_override=h4_bias_override,
        )

    # Compute causal SMC + Regime + P/D + Prior Momentum + Mode 4 Indicator Context
    smc: SMCContext | None = smc_ctx
    if smc is None and cfg.smc.enabled:
        smc = compute_smc_context(
            closed_bars=closed_bars,
            snap=snap,
            bar_seconds=parent_bar_sec,
            now_s=now_s,
            cfg=cfg,
            forming_bar=forming_bar,
            htf_closed=htf_closed,
            htf_bar_seconds=htf_bar_sec,
        )

    # Lazy causal LTF (M1/M3) Internal Structure + EMA 9/21 helper (computed only when LTF monitor is active)
    ltf_an: LTFAnalysis | None = ltf_analysis

    def _get_ltf_an() -> LTFAnalysis | None:
        nonlocal ltf_an
        if ltf_an is None and len(ltf_closed) >= 24:
            ltf_an = analyze_ltf_structure(
                ltf_closed,
                live_bid,
                ltf_bar_sec=ltf_bar_sec,
                ema_fast=cfg.indicator.ema_fast,
                ema_slow=cfg.indicator.ema_slow,
                atr_period=cfg.indicator.atr_period,
                swing_depth=lr.ltf_swing_depth,
            )
        return ltf_an

    climax_strict_ltf = bool(smc is not None and smc.momentum_decay.climax_absorption_warning)

    # Allow EMA 9 to bend slightly toward EMA 21 during a 21 EMA fallback pullback (Rules 4 & 5)
    ema21_pullback_active = lr.enable_ema21_second_line and (
        state.phase == "WATCHING_EMA21"
        or state.zone == "EMA21"
        or (
            snap.trend_dir != 0
            and _parent_bar_disrespected_ema(just_closed, snap.trend_dir, snap.ema_fast)
            and not _parent_bar_disrespected_ema(just_closed, snap.trend_dir, snap.ema_slow)
        )
    )
    trend_dir = _trend_is_valid(snap, cfg, allow_ema9_pullback_bend=ema21_pullback_active)

    # Compute parent candle timing fractions
    elapsed_s = max(0.0, now_s - forming_bar.t)
    elapsed_frac = min(1.0, elapsed_s / max(1, parent_bar_sec))
    remaining_frac = max(0.0, 1.0 - elapsed_frac)

    tol = lr.touch_tol_atr * atr
    max_stretch = lr.max_close_from_ema_atr * atr
    min_reject = lr.min_reject_move_atr * atr

    # ------------------------------------------------------------------
    # 0. Structure flip / trend invalidation / RANGING clears stale states
    # ------------------------------------------------------------------
    if trend_dir == 0 or (smc is not None and cfg.smc.block_ranging_regime and smc.trend.regime == "RANGING"):
        why_stop = "ranging_market_regime" if (smc is not None and smc.trend.regime == "RANGING") else "trend_or_structure_invalidated"
        if state.phase != "IDLE":
            state.reset_to_idle(why_stop)
            return StrategyDecision(
                "STATE_CHANGE",
                reason=why_stop,
                ema_fast_live=ef_live,
                ema_slow_live=es_live,
                atr=atr,
                phase_after=state.phase,
                **_telemetry(session_name, smc, None, ltf_an),
            )
        return StrategyDecision(
            "NONE",
            reason=why_stop if trend_dir != 0 else "no_valid_mode4_trend",
            ema_fast_live=ef_live,
            ema_slow_live=es_live,
            atr=atr,
            phase_after=state.phase,
            **_telemetry(session_name, smc, None, ltf_an),
        )

    if state.phase != "IDLE" and state.trend_dir != trend_dir:
        state.reset_to_idle("trend_direction_flipped")

    # ------------------------------------------------------------------
    # 1. Handle parent-bar close transitions FIRST (before live checks)
    # ------------------------------------------------------------------
    if new_bar_closed and prev_closed_t > 0:
        ema9_disrespected = _parent_bar_disrespected_ema(just_closed, trend_dir, snap.ema_fast)
        ema21_disrespected = _parent_bar_disrespected_ema(just_closed, trend_dir, snap.ema_slow)

        if state.phase == "AWAIT_CLOSE_FOR_NEXT_BAR":
            watched_ema = snap.ema_slow if state.zone == "EMA21" else snap.ema_fast
            if _parent_bar_respected_ema(just_closed, trend_dir, watched_ema, max_stretch):
                state.phase = "PENDING_NEXT_OPEN_LTF"
                state.contact_bar_t = forming_bar.t
                state.contact_time_s = float(forming_bar.t)
                state.contact_extreme = just_closed.h if trend_dir == -1 else just_closed.l
                state.contact_ema_level = watched_ema
                state.notes = f"closed_respected_{state.zone}_inspecting_next_open"
            elif state.zone in ("EMA9", "OB_EMA9") and lr.enable_ema21_second_line and not ema21_disrespected:
                state.arm_ema21_watch(trend_dir, just_closed.t, "ema9_disrespected_on_close_watch_ema21")
                return StrategyDecision(
                    "STATE_CHANGE",
                    side=trend_dir,
                    zone="EMA21",
                    reason="ema9_disrespected_on_close_watch_ema21",
                    ema_fast_live=ef_live,
                    ema_slow_live=es_live,
                    atr=atr,
                    phase_after=state.phase,
                    **_telemetry(session_name, smc, None, ltf_an),
                )
            else:
                zone_prev = state.zone
                state.reset_to_idle("closed_disrespected_watched_ema")
                return StrategyDecision(
                    "VETO",
                    side=trend_dir,
                    zone=zone_prev,
                    reason="closed_disrespected_watched_ema",
                    ema_fast_live=ef_live,
                    ema_slow_live=es_live,
                    atr=atr,
                    phase_after=state.phase,
                    **_telemetry(session_name, smc, None, ltf_an),
                )

        elif state.phase == "PENDING_EARLY_LTF" and state.contact_bar_t < forming_bar.t:
            watched_ema = snap.ema_slow if state.zone == "EMA21" else snap.ema_fast
            if _parent_bar_respected_ema(just_closed, trend_dir, watched_ema, max_stretch):
                state.phase = "PENDING_NEXT_OPEN_LTF"
                state.contact_bar_t = forming_bar.t
                state.contact_time_s = float(forming_bar.t)
                state.contact_extreme = just_closed.h if trend_dir == -1 else just_closed.l
                state.contact_ema_level = watched_ema
                state.notes = "early_touch_closed_clean_inspecting_next_open"
            elif state.zone in ("EMA9", "OB_EMA9") and lr.enable_ema21_second_line and not ema21_disrespected:
                state.arm_ema21_watch(trend_dir, just_closed.t, "early_touch_disrespected_ema9_watch_ema21")
            else:
                state.reset_to_idle("early_touch_expired_on_bar_close")

        elif state.phase == "PENDING_NEXT_OPEN_LTF" and state.contact_bar_t < forming_bar.t:
            state.reset_to_idle("next_open_window_closed_without_confirmation")

        elif state.phase == "IDLE":
            if ema9_disrespected and not ema21_disrespected and lr.enable_ema21_second_line:
                state.arm_ema21_watch(trend_dir, just_closed.t, "closed_past_ema9_watch_ema21")
            elif not has_open_position:
                # Mode 4 Indicator closed-bar signal OR clean EMA 9 bounce -> route to next-open LTF verification!
                mode4_closed_hit = smc is not None and smc.mode4_signal.signal_dir == trend_dir
                generic_closed_hit = (
                    _bar_touched_ema(just_closed, trend_dir, snap.ema_fast, tol, snap.ema_slow, "EMA9", atr)
                    and _parent_bar_respected_ema(just_closed, trend_dir, snap.ema_fast, max_stretch)
                    and (
                        (trend_dir == 1 and (just_closed.is_bull or just_closed.lower_wick_ratio >= lr.min_rejection_wick_ratio))
                        or (trend_dir == -1 and (just_closed.is_bear or just_closed.upper_wick_ratio >= lr.min_rejection_wick_ratio))
                    )
                )
                if mode4_closed_hit or generic_closed_hit:
                    test_px = just_closed.l if trend_dir == 1 else just_closed.h
                    fib = evaluate_trend_fibonacci(
                        closed_bars, trend_dir, test_px, atr, cfg.fibonacci, struct=snap.struct
                    )
                    surr_ok = True
                    if smc is not None:
                        v_cl = evaluate_entry_surroundings(
                            smc, closed_bars, snap.struct, trend_dir, test_px, live_bid, atr, cfg, is_final_entry=False, zone="EMA9"
                        )
                        surr_ok = v_cl.allowed
                    if fib.pullback_valid and surr_ok:
                        state.phase = "PENDING_NEXT_OPEN_LTF"
                        state.trend_dir = trend_dir
                        state.zone = "EMA9"
                        state.contact_bar_t = forming_bar.t
                        state.contact_time_s = float(forming_bar.t)
                        state.contact_extreme = test_px
                        state.contact_ema_level = snap.ema_fast
                        state.fib_retrace = fib.retrace_frac
                        state.fib_nearest = fib.nearest_fib
                        state.notes = "mode4_indicator_signal_inspecting_next_open" if mode4_closed_hit else "closed_mode4_bounce_inspecting_next_open"

        elif state.phase == "WATCHING_EMA21":
            if ema21_disrespected:
                state.reset_to_idle("ema21_disrespected_on_close")
            elif (
                (trend_dir == 1 and just_closed.c > snap.ema_fast + 0.5 * atr)
                or (trend_dir == -1 and just_closed.c < snap.ema_fast - 0.5 * atr)
            ):
                state.reset_to_idle("resumed_beyond_ema9_back_to_idle")

    # Never open a second position on a lane that already has an open trade
    if has_open_position:
        return StrategyDecision(
            "NONE",
            side=trend_dir,
            reason="lane_already_has_open_position",
            ema_fast_live=ef_live,
            ema_slow_live=es_live,
            atr=atr,
            phase_after=state.phase,
            **_telemetry(session_name, smc),
        )

    # Cooldown guard (in parent bars)
    if state.last_entry_bar_t > 0 and lr.cooldown_bars > 0:
        bars_since = (forming_bar.t - state.last_entry_bar_t) // max(1, parent_bar_sec)
        if bars_since < lr.cooldown_bars:
            return StrategyDecision(
                "NONE",
                side=trend_dir,
                reason="lane_cooldown_active",
                ema_fast_live=ef_live,
                ema_slow_live=es_live,
                atr=atr,
                phase_after=state.phase,
                **_telemetry(session_name, smc),
            )

    # ------------------------------------------------------------------
    # 2. Active state handlers (PENDING_EARLY_LTF / AWAIT_CLOSE / PENDING_NEXT_OPEN_LTF)
    # ------------------------------------------------------------------
    if state.phase == "AWAIT_CLOSE_FOR_NEXT_BAR":
        if trend_dir == -1:
            state.contact_extreme = max(state.contact_extreme, forming_bar.h)
        else:
            state.contact_extreme = min(state.contact_extreme, forming_bar.l) if state.contact_extreme > 0 else forming_bar.l
        return StrategyDecision(
            "NONE",
            side=trend_dir,
            zone=state.zone,
            timing_branch="late_contact_awaiting_close",
            reason="late_candle_contact_waiting_for_close",
            ema_fast_live=ef_live,
            ema_slow_live=es_live,
            atr=atr,
            phase_after=state.phase,
            **_telemetry(session_name, smc),
        )

    if state.phase == "PENDING_EARLY_LTF":
        if state.zone == "EMA21":
            watched_ema = es_live
        elif state.zone == "OB_EMA9" and state.contact_ema_level > 0.0:
            watched_ema = state.contact_ema_level
        else:
            watched_ema = ef_live
        if trend_dir == -1:
            state.contact_extreme = max(state.contact_extreme, forming_bar.h)
        else:
            state.contact_extreme = min(state.contact_extreme, forming_bar.l) if state.contact_extreme > 0 else forming_bar.l

        if remaining_frac <= lr.late_candle_wait_frac or elapsed_frac >= lr.early_confirm_window_frac:
            state.phase = "AWAIT_CLOSE_FOR_NEXT_BAR"
            state.notes = "early_touch_unconfirmed_waiting_for_close"
            return StrategyDecision(
                "STATE_CHANGE",
                side=trend_dir,
                zone=state.zone,
                timing_branch="handoff_to_wait_close",
                reason="early_touch_unconfirmed_waiting_for_close",
                ema_fast_live=ef_live,
                ema_slow_live=es_live,
                atr=atr,
                phase_after=state.phase,
                **_telemetry(session_name, smc, None, ltf_an),
            )

        dist_from_ema = (live_bid - watched_ema) if trend_dir == 1 else (watched_ema - live_bid)
        if dist_from_ema > max_stretch:
            zone_before = state.zone
            state.reset_to_idle("momentum_already_extended_skip")
            return StrategyDecision(
                "VETO",
                side=trend_dir,
                zone=zone_before,
                timing_branch="early_ltf_confirm",
                reason="momentum_already_extended_skip",
                ema_fast_live=ef_live,
                ema_slow_live=es_live,
                atr=atr,
                phase_after=state.phase,
                **_telemetry(session_name, smc, None, ltf_an),
            )

        ltf_an = _get_ltf_an()
        verdict_ltf, why = _ltf_momentum_state(
            ltf_closed=ltf_closed,
            ltf_forming=ltf_forming,
            trend_dir=trend_dir,
            ema_level=watched_ema,
            live_bid=live_bid,
            contact_time_s=state.contact_time_s,
            min_reject_move=min_reject,
            min_wick_ratio=lr.min_rejection_wick_ratio,
            require_ltf=lr.require_ltf_momentum,
            ltf_mid_closed=ltf_mid_closed,
            ltf_mid_forming=ltf_mid_forming,
            ltf_analysis=ltf_an,
            require_ltf_structure_guard=lr.require_ltf_structure_guard,
            strict_ltf_structure=climax_strict_ltf,
            block_ltf_squeeze=lr.block_ltf_squeeze,
        )
        if verdict_ltf == "OPPOSING_VETO":
            zone_before = state.zone
            if zone_before in ("EMA9", "OB_EMA9") and lr.enable_ema21_second_line and why != "ltf_structure_and_ema_flipped_against_trend":
                state.arm_ema21_watch(trend_dir, forming_bar.t, f"ema9_vetoed_{why}_watch_ema21")
            else:
                state.reset_to_idle(f"vetoed_{why}")
            return StrategyDecision(
                "VETO",
                side=trend_dir,
                zone=zone_before,
                timing_branch="early_ltf_confirm",
                reason=why,
                ema_fast_live=ef_live,
                ema_slow_live=es_live,
                atr=atr,
                phase_after=state.phase,
                **_telemetry(session_name, smc, None, ltf_an),
            )
        if verdict_ltf == "CONFIRMED":
            # Final Top-Down Surroundings & Mode 4 Refinement Gate before firing ENTER!
            surr = (
                evaluate_entry_surroundings(
                    smc,
                    closed_bars,
                    snap.struct,
                    trend_dir,
                    state.contact_extreme,
                    live_bid,
                    atr,
                    cfg,
                    is_final_entry=True,
                    zone=state.zone,
                )
                if smc is not None
                else SurroundingsVerdict(allowed=True)
            )
            if not surr.allowed:
                zone_before = state.zone
                state.reset_to_idle(f"surroundings_veto_{surr.veto_reason}")
                return StrategyDecision(
                    "VETO",
                    side=trend_dir,
                    zone=zone_before,
                    timing_branch="early_ltf_confirm",
                    reason=surr.veto_reason or "surroundings_veto",
                    ema_fast_live=ef_live,
                    ema_slow_live=es_live,
                    atr=atr,
                    phase_after=state.phase,
                    **_telemetry(session_name, smc, surr, ltf_an),
                )

            zone_used = state.zone
            ext = state.contact_extreme
            fib_ctx = FibContext(
                has_leg=state.fib_retrace is not None,
                leg_dir=trend_dir if state.fib_retrace is not None else 0,
                maj_high=None,
                maj_low=None,
                retrace_frac=state.fib_retrace,
                nearest_fib=state.fib_nearest,
                pullback_valid=True,
            )
            state.last_entry_bar_t = forming_bar.t
            state.reset_to_idle("entered_early_ltf")
            return StrategyDecision(
                "ENTER",
                side=trend_dir,
                zone=zone_used,
                timing_branch="early_ltf_confirm",
                reason=why,
                touch_extreme=ext,
                ema_fast_live=ef_live,
                ema_slow_live=es_live,
                atr=atr,
                fib=fib_ctx,
                phase_after=state.phase,
                **_telemetry(session_name, smc, surr, ltf_an),
            )
        return StrategyDecision(
            "NONE",
            side=trend_dir,
            zone=state.zone,
            timing_branch="early_ltf_confirm",
            reason=why,
            ema_fast_live=ef_live,
            ema_slow_live=es_live,
            atr=atr,
            phase_after=state.phase,
            **_telemetry(session_name, smc, None, ltf_an),
        )

    if state.phase == "PENDING_NEXT_OPEN_LTF":
        watched_ema = es_live if state.zone == "EMA21" else ef_live
        if trend_dir == -1:
            state.contact_extreme = max(state.contact_extreme, forming_bar.h)
        else:
            state.contact_extreme = min(state.contact_extreme, forming_bar.l) if state.contact_extreme > 0 else forming_bar.l

        if elapsed_frac > lr.next_bar_inspect_frac:
            zone_before = state.zone
            state.reset_to_idle("next_open_inspect_window_expired")
            return StrategyDecision(
                "VETO",
                side=trend_dir,
                zone=zone_before,
                timing_branch="next_candle_open_ltf",
                reason="next_open_inspect_window_expired",
                ema_fast_live=ef_live,
                ema_slow_live=es_live,
                atr=atr,
                phase_after=state.phase,
                **_telemetry(session_name, smc, None, ltf_an),
            )

        dist_from_ema = (live_bid - watched_ema) if trend_dir == 1 else (watched_ema - live_bid)
        if dist_from_ema > max_stretch:
            zone_before = state.zone
            state.reset_to_idle("next_open_already_overextended")
            return StrategyDecision(
                "VETO",
                side=trend_dir,
                zone=zone_before,
                timing_branch="next_candle_open_ltf",
                reason="next_open_already_overextended",
                ema_fast_live=ef_live,
                ema_slow_live=es_live,
                atr=atr,
                phase_after=state.phase,
                **_telemetry(session_name, smc, None, ltf_an),
            )

        ltf_an = _get_ltf_an()
        verdict_ltf, why = _ltf_momentum_state(
            ltf_closed=ltf_closed,
            ltf_forming=ltf_forming,
            trend_dir=trend_dir,
            ema_level=watched_ema,
            live_bid=live_bid,
            contact_time_s=state.contact_time_s,
            min_reject_move=min_reject,
            min_wick_ratio=lr.min_rejection_wick_ratio,
            require_ltf=lr.require_ltf_momentum,
            ltf_mid_closed=ltf_mid_closed,
            ltf_mid_forming=ltf_mid_forming,
            ltf_analysis=ltf_an,
            require_ltf_structure_guard=lr.require_ltf_structure_guard,
            strict_ltf_structure=climax_strict_ltf,
            block_ltf_squeeze=lr.block_ltf_squeeze,
        )
        if verdict_ltf == "OPPOSING_VETO":
            zone_before = state.zone
            if (
                zone_before in ("EMA9", "OB_EMA9")
                and lr.enable_ema21_second_line
                and why != "ltf_structure_and_ema_flipped_against_trend"
                and ((trend_dir == -1 and live_bid > ef_live) or (trend_dir == 1 and live_bid < ef_live))
            ):
                state.arm_ema21_watch(trend_dir, forming_bar.t, f"next_open_opposing_{why}_watch_ema21")
            else:
                state.reset_to_idle(f"next_open_vetoed_{why}")
            return StrategyDecision(
                "VETO",
                side=trend_dir,
                zone=zone_before,
                timing_branch="next_candle_open_ltf",
                reason=why,
                ema_fast_live=ef_live,
                ema_slow_live=es_live,
                atr=atr,
                phase_after=state.phase,
                **_telemetry(session_name, smc, None, ltf_an),
            )

        if verdict_ltf == "CONFIRMED":
            surr = (
                evaluate_entry_surroundings(
                    smc,
                    closed_bars,
                    snap.struct,
                    trend_dir,
                    state.contact_extreme,
                    live_bid,
                    atr,
                    cfg,
                    is_final_entry=True,
                    zone=state.zone,
                )
                if smc is not None
                else SurroundingsVerdict(allowed=True)
            )
            if not surr.allowed:
                zone_before = state.zone
                state.reset_to_idle(f"surroundings_veto_{surr.veto_reason}")
                return StrategyDecision(
                    "VETO",
                    side=trend_dir,
                    zone=zone_before,
                    timing_branch="next_candle_open_ltf",
                    reason=surr.veto_reason or "surroundings_veto",
                    ema_fast_live=ef_live,
                    ema_slow_live=es_live,
                    atr=atr,
                    phase_after=state.phase,
                    **_telemetry(session_name, smc, surr, ltf_an),
                )

            zone_used = state.zone
            ext = state.contact_extreme
            fib_ctx = FibContext(
                has_leg=state.fib_retrace is not None,
                leg_dir=trend_dir if state.fib_retrace is not None else 0,
                maj_high=None,
                maj_low=None,
                retrace_frac=state.fib_retrace,
                nearest_fib=state.fib_nearest,
                pullback_valid=True,
            )
            state.last_entry_bar_t = forming_bar.t
            state.reset_to_idle("entered_next_open_ltf")
            return StrategyDecision(
                "ENTER",
                side=trend_dir,
                zone=zone_used,
                timing_branch="next_candle_open_ltf",
                reason=why,
                touch_extreme=ext,
                ema_fast_live=ef_live,
                ema_slow_live=es_live,
                atr=atr,
                fib=fib_ctx,
                phase_after=state.phase,
                **_telemetry(session_name, smc, surr, ltf_an),
            )

        return StrategyDecision(
            "NONE",
            side=trend_dir,
            zone=state.zone,
            timing_branch="next_candle_open_ltf",
            reason=why,
            ema_fast_live=ef_live,
            ema_slow_live=es_live,
            atr=atr,
            phase_after=state.phase,
            **_telemetry(session_name, smc, None, ltf_an),
        )

    # ------------------------------------------------------------------
    # 3. Scanning states: IDLE (EMA 9 OR aligned OB bridge) or WATCHING_EMA21
    # ------------------------------------------------------------------
    target_zone: EntryZone = "EMA21" if state.phase == "WATCHING_EMA21" else "EMA9"
    target_ema = es_live if target_zone == "EMA21" else ef_live

    touched = _bar_touched_ema(
        forming_bar, trend_dir, target_ema, tol, es_live, target_zone, atr
    )

    # Aligned Order Block Reaction Bridge: if an aligned OB sits just below/above EMA 9
    # (e.g. last green candle before a bearish BOS), tapping it arms the LTF watcher!
    if not touched and target_zone == "EMA9" and smc is not None:
        ob_hit = find_aligned_ob_bridge_touch(
            smc, forming_bar, trend_dir, ef_live, es_live, atr, cfg.smc
        )
        if ob_hit is not None:
            touched = True
            target_zone = "OB_EMA9"
            target_ema = min(ob_hit.top, ef_live) if trend_dir == -1 else max(ob_hit.bottom, ef_live)

    if not touched:
        return StrategyDecision(
            "NONE",
            side=trend_dir,
            zone=target_zone,
            reason=f"waiting_for_{target_zone.lower()}_contact",
            ema_fast_live=ef_live,
            ema_slow_live=es_live,
            atr=atr,
            phase_after=state.phase,
            **_telemetry(session_name, smc, None, ltf_an),
        )

    # Confirm pullback against active structural-wave Fibonacci retracement
    test_px = forming_bar.l if trend_dir == 1 else forming_bar.h
    fib = evaluate_trend_fibonacci(
        closed_bars,
        trend_dir,
        test_px,
        atr,
        cfg.fibonacci,
        struct=snap.struct,
        pullback_max_override=0.886 if target_zone == "EMA21" else None,
    )
    if not fib.pullback_valid:
        return StrategyDecision(
            "VETO",
            side=trend_dir,
            zone=target_zone,
            timing_branch="fib_filter",
            reason=f"fib_retrace_out_of_band_{fib.retrace_frac}",
            ema_fast_live=ef_live,
            ema_slow_live=es_live,
            atr=atr,
            fib=fib,
            phase_after=state.phase,
            **_telemetry(session_name, smc, None, ltf_an),
        )

    # Top-Down SMC Surroundings Check: Premium/Discount, Opposing OB wall, Regime, Prior Momentum!
    surr_touch = (
        evaluate_entry_surroundings(
            smc,
            closed_bars,
            snap.struct,
            trend_dir,
            test_px,
            live_bid,
            atr,
            cfg,
            is_final_entry=False,
            zone=target_zone,
        )
        if smc is not None
        else SurroundingsVerdict(allowed=True)
    )
    if not surr_touch.allowed:
        return StrategyDecision(
            "VETO",
            side=trend_dir,
            zone=target_zone,
            timing_branch="smc_surroundings_filter",
            reason=surr_touch.veto_reason or "smc_surroundings_veto",
            ema_fast_live=ef_live,
            ema_slow_live=es_live,
            atr=atr,
            fib=fib,
            phase_after=state.phase,
            **_telemetry(session_name, smc, surr_touch, ltf_an),
        )

    # Contact validated! Branch by candle timing AND prior-candle opposing displacement check!
    state.trend_dir = trend_dir
    state.zone = target_zone
    state.contact_bar_t = forming_bar.t
    state.contact_time_s = now_s
    state.contact_extreme = test_px
    state.contact_ema_level = target_ema
    state.fib_retrace = fib.retrace_frac
    state.fib_nearest = fib.nearest_fib

    if remaining_frac <= lr.late_candle_wait_frac or surr_touch.force_wait_close:
        why_wait = (
            f"prior_opposing_displacement_wait_close_{target_zone.lower()}"
            if surr_touch.force_wait_close and remaining_frac > lr.late_candle_wait_frac
            else f"late_{target_zone}_contact_wait_close"
        )
        state.phase = "AWAIT_CLOSE_FOR_NEXT_BAR"
        state.notes = why_wait
        return StrategyDecision(
            "STATE_CHANGE",
            side=trend_dir,
            zone=target_zone,
            timing_branch="late_contact_awaiting_close",
            reason=why_wait,
            touch_extreme=test_px,
            ema_fast_live=ef_live,
            ema_slow_live=es_live,
            atr=atr,
            fib=fib,
            phase_after=state.phase,
            **_telemetry(session_name, smc, surr_touch, ltf_an),
        )

    state.phase = "PENDING_EARLY_LTF"
    state.notes = f"early_{target_zone}_contact_watching_ltf"
    return StrategyDecision(
        "STATE_CHANGE",
        side=trend_dir,
        zone=target_zone,
        timing_branch="early_ltf_confirm",
        reason=f"early_{target_zone}_contact_armed_ltf",
        touch_extreme=test_px,
        ema_fast_live=ef_live,
        ema_slow_live=es_live,
        atr=atr,
        fib=fib,
        phase_after=state.phase,
        **_telemetry(session_name, smc, surr_touch, ltf_an),
    )


def evaluate_open_position_protection(
    pos: TrackedPosition,
    snap: IndicatorSnapshot,
    ltf_closed: Sequence[Bar],
    live_bid: float,
    live_ask: float,
    cfg: StrategyConfig,
    *,
    new_parent_bar_closed: bool,
) -> ProtectionAction:
    """Protect open trades: sweep-level failure close (SWEEP_EMA) or CHoCH/EMA/fakeout (Mode 4)."""
    risk = cfg.risk
    atr = snap.atr if snap.atr > 0.0 else pos.entry_atr
    mark = live_bid if pos.side == 1 else live_ask

    if pos.side == 1:
        pos.best_favorable_px = max(pos.best_favorable_px, mark)
    else:
        pos.best_favorable_px = min(pos.best_favorable_px, mark)

    # 0. SWEEP_EMA Active Early-Invalidation: if a subsequent completed parent bar closes
    #    cleanly back beyond the swept liquidity level, the institutional sweep has failed ->
    #    exit early instead of waiting passively for the full hard broker SL!
    if pos.zone == "SWEEP_EMA":
        if (
            risk.early_exit_on_sweep_failure
            and pos.sweep_level > 0.0
            and new_parent_bar_closed
            and snap.last_bar.t >= pos.entry_bar_t
        ):
            buf = risk.sweep_failure_buffer_atr * atr
            if pos.side == 1 and snap.last_bar.c < pos.sweep_level - buf:
                return ProtectionAction("CLOSE", reason="sweep_level_invalidated_on_close")
            if pos.side == -1 and snap.last_bar.c > pos.sweep_level + buf:
                return ProtectionAction("CLOSE", reason="sweep_level_invalidated_on_close")

        if risk.breakeven_rr > 0.0 and not pos.breakeven_done:
            sl_dist = abs(pos.entry_price - pos.initial_sl)
            if sl_dist > 0.0:
                fav_now = (mark - pos.entry_price) if pos.side == 1 else (pos.entry_price - mark)
                if fav_now >= risk.breakeven_rr * sl_dist:
                    spread = max(0.0, live_ask - live_bid)
                    be_sl = (
                        pos.entry_price + 0.1 * spread
                        if pos.side == 1
                        else pos.entry_price - 0.1 * spread
                    )
                    if (pos.side == 1 and be_sl > pos.initial_sl) or (
                        pos.side == -1 and be_sl < pos.initial_sl
                    ):
                        return ProtectionAction("MOVE_SL", reason="breakeven_rr_reached", new_sl=be_sl)
        return ProtectionAction("HOLD", reason="sweep_position_healthy")

    # 1. Opposing Internal Market Structure CHoCH exit (classic Mode 4 line_reaction trades)
    if risk.exit_on_choch and snap.struct.bias == -pos.side and snap.struct.is_choch:
        return ProtectionAction("CLOSE", reason="opposing_choch_structure_flip")

    # 2. Parent candle closed on the WRONG side of the respected EMA (Rule 4 Key Point!)
    if new_parent_bar_closed and snap.last_bar.t >= pos.entry_bar_t:
        if pos.zone in ("EMA9", "OB_EMA9") and risk.early_exit_on_ema9_disrespect:
            if _parent_bar_disrespected_ema(snap.last_bar, pos.side, snap.ema_fast):
                return ProtectionAction("CLOSE", reason="parent_candle_closed_beyond_ema9_disrespect")
        if pos.zone == "EMA21" and risk.early_exit_on_ema21_disrespect:
            if _parent_bar_disrespected_ema(snap.last_bar, pos.side, snap.ema_slow):
                return ProtectionAction("CLOSE", reason="parent_candle_closed_beyond_ema21_disrespect")

    # 3. Intrabar Fakeout Snapback Rescue
    if pos.zone in ("EMA9", "OB_EMA9") and risk.early_exit_on_ema9_disrespect and atr > 0.0:
        mfe = (
            (pos.best_favorable_px - pos.entry_price)
            if pos.side == 1
            else (pos.entry_price - pos.best_favorable_px)
        )
        if mfe >= risk.fakeout_mfe_atr * atr and ltf_closed:
            ef_live = project_live_ema(snap.ema_fast, live_bid, cfg.indicator.ema_fast)
            last_ltf = ltf_closed[-1]
            if last_ltf.t >= pos.entry_bar_t:
                snapback = (
                    (last_ltf.is_bear and last_ltf.c < ef_live - risk.fakeout_snapback_atr * atr)
                    if pos.side == 1
                    else (last_ltf.is_bull and last_ltf.c > ef_live + risk.fakeout_snapback_atr * atr)
                )
                if snapback:
                    return ProtectionAction("CLOSE", reason="intrabar_fakeout_snapback_beyond_ema9")

    # 4. Optional Breakeven SL tighten (never loosens stop)
    if risk.breakeven_rr > 0.0 and not pos.breakeven_done:
        sl_dist = abs(pos.entry_price - pos.initial_sl)
        if sl_dist > 0.0:
            fav_now = (mark - pos.entry_price) if pos.side == 1 else (pos.entry_price - mark)
            if fav_now >= risk.breakeven_rr * sl_dist:
                spread = max(0.0, live_ask - live_bid)
                be_sl = (
                    pos.entry_price + 0.1 * spread
                    if pos.side == 1
                    else pos.entry_price - 0.1 * spread
                )
                if (pos.side == 1 and be_sl > pos.initial_sl) or (
                    pos.side == -1 and be_sl < pos.initial_sl
                ):
                    return ProtectionAction("MOVE_SL", reason="breakeven_rr_reached", new_sl=be_sl)

    return ProtectionAction("HOLD", reason="position_healthy")
