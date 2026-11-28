"""Causal Lower-Timeframe (M1/M3/M5) Market Structure, EMA 9/21 Stack & Momentum Engine.

Replicates what a discretionary trader watches on the M1 chart (e.g. GBPJPYm M1) while
managing an M15 EMA 9/21 pullback:
  - M1 causal Internal Market Structure (BOS / CHoCH bias, depth=2)
  - M1 EMA(9) vs EMA(21) stack & slope
  - M1 BB/KC Squeeze detection (avoids dead-chop entries)
  - M1 Reversal Detection: blocks selling into a fresh M1 bullish CHoCH / EMA 9>21 reversal
    (e.g. V-bottom reversal after an M15 climax drop), and confirms crisp continuation when
    M1 aligns or shifts character back into the parent trend!
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Sequence

import numpy as np

from .indicators import (
    Bar,
    InternalStructure,
    StructView,
    calc_ema,
    calc_wilder_atr,
    is_bb_kc_squeeze,
    project_live_ema,
)


@dataclass(frozen=True, slots=True)
class LTFAnalysis:
    ready: bool
    struct_bias: int = 0            # +1 M1 BULL, -1 M1 BEAR, 0 Neutral/Init
    ema_stack: int = 0              # +1 M1 EMA9 > EMA21, -1 M1 EMA9 < EMA21, 0 Flat
    ema_fast: float = 0.0
    ema_slow: float = 0.0
    atr: float = 0.0
    in_squeeze: bool = False
    recent_choch_dir: int = 0       # +1 / -1 if M1 printed CHoCH within recent_choch_bars
    bars_since_choch: int | None = None
    price_side_of_ltf_ema9: int = 0 # +1 above M1 EMA9, -1 below M1 EMA9, 0 at line

    def opposing_reversal_active(self, parent_dir: int) -> bool:
        """True when M1 structure AND M1 EMA 9/21 have clearly flipped AGAINST parent_dir."""
        if not self.ready or parent_dir not in (-1, 1):
            return False
        opp = -parent_dir
        # Both M1 structure AND M1 EMA stack turned opposite (textbook V-bottom / V-top shift!)
        if self.struct_bias == opp and self.ema_stack == opp:
            return True
        # Fresh opposing M1 CHoCH with live price holding on the wrong side of M1 EMA 9
        if self.recent_choch_dir == opp and self.price_side_of_ltf_ema9 == opp:
            return True
        return False

    def trend_aligned(self, parent_dir: int) -> bool:
        """True when M1 structure & EMA stack confirm momentum in parent_dir."""
        if not self.ready or parent_dir not in (-1, 1):
            return False
        return (
            self.struct_bias == parent_dir
            and self.ema_stack == parent_dir
            and self.price_side_of_ltf_ema9 == parent_dir
        )

    def shift_back_into_trend(self, parent_dir: int) -> bool:
        """True when M1 just printed a trend-aligned CHoCH or broke back to trend side of M1 EMA 9."""
        if not self.ready or parent_dir not in (-1, 1):
            return False
        if self.recent_choch_dir == parent_dir and self.price_side_of_ltf_ema9 == parent_dir:
            return True
        if self.struct_bias == parent_dir and self.price_side_of_ltf_ema9 == parent_dir:
            return True
        return False


def analyze_ltf_structure(
    ltf_closed: Sequence[Bar],
    live_bid: float,
    *,
    ltf_bar_sec: int = 60,
    ema_fast: int = 9,
    ema_slow: int = 21,
    atr_period: int = 14,
    swing_depth: int = 2,
    recent_choch_bars: int = 6,
) -> LTFAnalysis:
    """Compute causal M1/M3 Internal Market Structure, EMA 9/21 stack & squeeze state."""
    min_req = max(ema_slow + 3, atr_period + 3, 2 * swing_depth + 5)
    if len(ltf_closed) < min_req:
        return LTFAnalysis(ready=False)

    high = np.array([b.h for b in ltf_closed], dtype=np.float64)
    low = np.array([b.l for b in ltf_closed], dtype=np.float64)
    close = np.array([b.c for b in ltf_closed], dtype=np.float64)

    ef = calc_ema(close, ema_fast)
    es = calc_ema(close, ema_slow)
    atr_arr = calc_wilder_atr(high, low, close, atr_period)

    last_ef = float(ef[-1])
    last_es = float(es[-1])
    last_atr = float(atr_arr[-1])
    if not all(math.isfinite(x) for x in (last_ef, last_es, last_atr)) or last_atr <= 0.0:
        return LTFAnalysis(ready=False)

    # Project live M1 EMA 9/21 strictly read-only
    live_ef = project_live_ema(last_ef, live_bid, ema_fast)
    live_es = project_live_ema(last_es, live_bid, ema_slow)

    # Causal M1 Internal Market Structure (depth=2 for fast responsiveness on M1)
    st = InternalStructure(depth=swing_depth)
    view = StructView()
    last_choch_dir = 0
    last_choch_idx: int | None = None
    for idx, b in enumerate(ltf_closed):
        view = st.update(b, b.t + ltf_bar_sec)
        if view.is_choch:
            last_choch_dir = 1 if view.event_code > 0 else -1
            last_choch_idx = idx

    n = len(ltf_closed)
    bars_since = (n - 1 - last_choch_idx) if last_choch_idx is not None else None
    recent_choch = (
        last_choch_dir
        if (bars_since is not None and bars_since <= recent_choch_bars)
        else 0
    )

    sep_tol = 0.05 * last_atr
    if live_ef > live_es + sep_tol:
        ema_stack = 1
    elif live_ef < live_es - sep_tol:
        ema_stack = -1
    else:
        ema_stack = 0

    price_side = 1 if live_bid > live_ef else (-1 if live_bid < live_ef else 0)
    sqz = is_bb_kc_squeeze(close, last_atr, bb_period=20, bb_dev=2.0, kc_mult=1.5)

    return LTFAnalysis(
        ready=True,
        struct_bias=view.bias,
        ema_stack=ema_stack,
        ema_fast=live_ef,
        ema_slow=live_es,
        atr=last_atr,
        in_squeeze=sqz,
        recent_choch_dir=recent_choch,
        bars_since_choch=bars_since,
        price_side_of_ltf_ema9=price_side,
    )
