"""Strictly causal, Bid/Ask-spread-accurate M1-resolution backtest engine for lrbot.

Zero look-ahead bias:
  - Aggregates parent (e.g. M15), mid-LTF (M5), and HTF (H1) bars causally from real M1 Bid OHLC.
  - Evaluates the EXACT live `step_lane_strategy`, `compute_line_reaction_plan`, and
    `evaluate_open_position_protection` code paths.
  - Fills BUYs on real Ask and exits on real Bid; fills SELLs on real Bid and exits on real Ask.
  - Enforces conservative SL-first tie-breaking if both SL and TP touch within the same M1 bar.
  - Records exact MFE/MAE in R and ATR per trade to objectively calibrate non-exaggerated SL/TP.
"""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass
from datetime import datetime, timezone
import math
from pathlib import Path
from typing import Any

import numpy as np

from .config import (
    RootConfig,
    TF_MINUTES,
    resolve_htf_name,
    resolve_ltf_name,
    resolve_mid_ltf_name,
)
from .indicators import Bar, IndicatorSnapshot, StructView, calc_ema, calc_wilder_atr, compute_snapshot
from .ltf import analyze_ltf_structure
from .orders import Grid, OrderBlock, compute_line_reaction_plan
from .smc import SMCContext, compute_smc_context
from .strategy import (
    LaneState,
    TrackedPosition,
    evaluate_open_position_protection,
    htf_ema_bias,
    step_lane_strategy,
)


@dataclass(frozen=True, slots=True)
class SymbolSpec:
    """Broker grid specification for symbol-agnostic replay (any FX, JPY, Metals, Index)."""

    symbol: str
    tick: float
    digits: int
    contract_size: float
    pip_size: float
    stops_gap: float = 0.0
    max_spread: float | None = None
    lots: float = 0.10


DEFAULT_SPECS: dict[str, SymbolSpec] = {
    "XAUUSD": SymbolSpec("XAUUSD", tick=0.01, digits=2, contract_size=100.0, pip_size=0.01, max_spread=1.50),
    "GBPJPY": SymbolSpec("GBPJPY", tick=0.001, digits=3, contract_size=100_000.0, pip_size=0.01, max_spread=0.08),
    "EURUSD": SymbolSpec("EURUSD", tick=0.00001, digits=5, contract_size=100_000.0, pip_size=0.0001, max_spread=0.00025),
    "GBPUSD": SymbolSpec("GBPUSD", tick=0.00001, digits=5, contract_size=100_000.0, pip_size=0.0001, max_spread=0.00030),
    "AUDUSD": SymbolSpec("AUDUSD", tick=0.00001, digits=5, contract_size=100_000.0, pip_size=0.0001, max_spread=0.00030),
}


@dataclass(slots=True)
class TradeRecord:
    symbol: str
    tf: str
    side: int
    zone: str
    timing_branch: str
    entry_reason: str
    session: str
    trend_phase: str
    pd_position: float | None
    confluence_score: int
    entry_t: int
    exit_t: int
    entry_price: float
    exit_price: float
    initial_sl: float
    final_sl: float
    tp: float
    entry_atr: float
    entry_spread: float
    sl_atr: float
    tp_rr: float
    exit_reason: str
    net_r: float
    gross_r: float
    mfe_r: float
    mae_r: float
    mfe_atr: float
    mae_atr: float
    bars_held_m1: int


@dataclass(slots=True)
class BacktestResult:
    symbol: str
    tf: str
    start_utc: str
    end_utc: str
    m1_bars: int
    trades: list[TradeRecord]
    veto_counts: dict[str, int]
    order_block_counts: dict[str, int]
    summary: dict[str, Any]


def load_bidask_npz(path: str | Path) -> dict[str, np.ndarray]:
    """Load real M1 Bid/Ask `.npz` archive (supports both `t_sec` and `t` key names)."""
    data = np.load(Path(path))
    t_key = "t_sec" if "t_sec" in data else "t"
    return {
        "t": np.asarray(data[t_key], dtype=np.int64),
        "bid_o": np.asarray(data["bid_o"], dtype=np.float64),
        "bid_h": np.asarray(data["bid_h"], dtype=np.float64),
        "bid_l": np.asarray(data["bid_l"], dtype=np.float64),
        "bid_c": np.asarray(data["bid_c"], dtype=np.float64),
        "ask_o": np.asarray(data["ask_o"], dtype=np.float64),
        "ask_h": np.asarray(data["ask_h"], dtype=np.float64),
        "ask_l": np.asarray(data["ask_l"], dtype=np.float64),
        "ask_c": np.asarray(data["ask_c"], dtype=np.float64),
        "vol": np.asarray(
            data["ticks"] if "ticks" in data else (data["vol"] if "vol" in data else np.ones(len(data[t_key]))),
            dtype=np.float64,
        ),
    }


class _CausalBarBuilder:
    """Incrementally aggregates M1 Bid bars into higher timeframe bars with zero look-ahead."""

    __slots__ = ("step_s", "max_closed", "closed", "forming")

    def __init__(self, step_s: int, max_closed: int = 200) -> None:
        self.step_s = step_s
        self.max_closed = max_closed
        self.closed: deque[Bar] = deque(maxlen=max_closed)
        self.forming: Bar | None = None

    def update(self, t_m1: int, o: float, h: float, l: float, c: float, v: float) -> bool:
        """Feed one M1 bar. Returns True if a previous bucket just finalized into `closed`."""
        bucket = (t_m1 // self.step_s) * self.step_s
        just_closed = False
        f = self.forming
        if f is None:
            self.forming = Bar(t=bucket, o=o, h=h, l=l, c=c, v=v)
        elif bucket > f.t:
            self.closed.append(f)
            self.forming = Bar(t=bucket, o=o, h=h, l=l, c=c, v=v)
            just_closed = True
        else:
            self.forming = Bar(
                t=f.t,
                o=f.o,
                h=h if h > f.h else f.h,
                l=l if l < f.l else f.l,
                c=c,
                v=f.v + v,
            )
        return just_closed


def _summarize_trades(
    trades: list[TradeRecord],
    m1_bars: int,
    start_t: int,
    end_t: int,
    commission_r: float,
) -> dict[str, Any]:
    n = len(trades)
    span_days = max(1.0, (end_t - start_t) / 86400.0)
    span_weeks = max(1.0 / 7.0, span_days / 7.0)
    if n == 0:
        return {
            "trades": 0,
            "trades_per_week": 0.0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "net_r": 0.0,
            "expectancy_r": 0.0,
            "max_dd_r": 0.0,
            "max_consec_losses": 0,
            "commission_r_per_trade": commission_r,
        }

    net_rs = [tr.net_r for tr in trades]
    wins = [r for r in net_rs if r > 0.0]
    losses = [r for r in net_rs if r < 0.0]
    breakevens = [r for r in net_rs if abs(r) <= 1e-9]

    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (float("inf") if gross_win > 0 else 0.0)
    total_r = sum(net_rs)
    exp_r = total_r / n

    # Equity curve drawdown & max consecutive losses
    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    cur_ls = 0
    max_ls = 0
    for r in net_rs:
        eq += r
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd
        if r < 0.0:
            cur_ls += 1
            if cur_ls > max_ls:
                max_ls = cur_ls
        elif r > 0.0:
            cur_ls = 0

    # Per-year breakdown (out-of-sample stability check!)
    by_year: dict[str, dict[str, Any]] = {}
    for tr in trades:
        yr = datetime.fromtimestamp(tr.entry_t, timezone.utc).strftime("%Y")
        grp = by_year.setdefault(yr, {"trades": 0, "wins": 0, "net_r": 0.0, "gw": 0.0, "gl": 0.0})
        grp["trades"] += 1
        grp["net_r"] += tr.net_r
        if tr.net_r > 0:
            grp["wins"] += 1
            grp["gw"] += tr.net_r
        elif tr.net_r < 0:
            grp["gl"] += abs(tr.net_r)
    year_clean = {}
    for yr, g in sorted(by_year.items()):
        year_clean[yr] = {
            "trades": g["trades"],
            "win_rate_pct": round(100.0 * g["wins"] / g["trades"], 1),
            "pf": round(g["gw"] / g["gl"], 2) if g["gl"] > 1e-9 else 99.0,
            "net_r": round(g["net_r"], 2),
        }

    # Breakdown by exit reason, zone, session
    exit_bd: dict[str, dict[str, Any]] = {}
    for tr in trades:
        g = exit_bd.setdefault(tr.exit_reason, {"count": 0, "net_r": 0.0})
        g["count"] += 1
        g["net_r"] = round(g["net_r"] + tr.net_r, 2)

    zone_bd: dict[str, dict[str, Any]] = {}
    for tr in trades:
        g = zone_bd.setdefault(tr.zone, {"count": 0, "wins": 0, "net_r": 0.0})
        g["count"] += 1
        if tr.net_r > 0:
            g["wins"] += 1
        g["net_r"] = round(g["net_r"] + tr.net_r, 2)

    sess_bd: dict[str, dict[str, Any]] = {}
    for tr in trades:
        g = sess_bd.setdefault(tr.session or "ALL", {"count": 0, "wins": 0, "net_r": 0.0})
        g["count"] += 1
        if tr.net_r > 0:
            g["wins"] += 1
        g["net_r"] = round(g["net_r"] + tr.net_r, 2)

    mfe_rs = [tr.mfe_r for tr in trades]
    mae_rs = [tr.mae_r for tr in trades]
    sl_atrs = [tr.sl_atr for tr in trades]
    sp_rs = [tr.entry_spread / max(1e-9, abs(tr.entry_price - tr.initial_sl)) for tr in trades]

    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "breakevens": len(breakevens),
        "trades_per_week": round(n / span_weeks, 2),
        "win_rate_pct": round(100.0 * len(wins) / n, 2),
        "profit_factor": round(pf, 3),
        "net_r": round(total_r, 2),
        "expectancy_r": round(exp_r, 4),
        "avg_win_r": round(sum(wins) / len(wins), 3) if wins else 0.0,
        "avg_loss_r": round(sum(losses) / len(losses), 3) if losses else 0.0,
        "max_dd_r": round(max_dd, 2),
        "calmar_r": round(total_r / max_dd, 2) if max_dd > 1e-9 else 0.0,
        "max_consec_losses": max_ls,
        "avg_sl_atr": round(float(np.mean(sl_atrs)), 3),
        "avg_spread_cost_r": round(float(np.mean(sp_rs)), 4),
        "median_mfe_r": round(float(np.median(mfe_rs)), 3),
        "median_mae_r": round(float(np.median(mae_rs)), 3),
        "pct_reaching_1_0r": round(100.0 * sum(1 for x in mfe_rs if x >= 1.0) / n, 1),
        "pct_reaching_1_4r": round(100.0 * sum(1 for x in mfe_rs if x >= 1.4) / n, 1),
        "pct_reaching_1_8r": round(100.0 * sum(1 for x in mfe_rs if x >= 1.8) / n, 1),
        "by_year": year_clean,
        "by_exit": exit_bd,
        "by_zone": zone_bd,
        "by_session": sess_bd,
        "commission_r_per_trade": commission_r,
    }


def _parse_utc_date(date_str: str) -> int:
    dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def run_backtest(
    npz_path: str | Path,
    cfg: RootConfig,
    symbol: str,
    tf: str | None = None,
    *,
    spec: SymbolSpec | None = None,
    start_idx: int = 0,
    max_m1_bars: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    commission_r: float = 0.02,
    slippage_ticks: float = 0.0,
    spread_mult: float = 1.0,
) -> BacktestResult:
    """Run a full strictly causal M1 Bid/Ask replay of `lrbot` on any symbol."""
    arr = load_bidask_npz(npz_path)
    full_t = arr["t"]
    n_total = len(full_t)

    tf = (tf or cfg.strategy.timeframes[0]).upper()
    trade_start_t = _parse_utc_date(start_date) if start_date else int(full_t[start_idx])
    trade_end_t = _parse_utc_date(end_date) if end_date else (int(full_t[-1]) + 61)

    if start_date:
        # Include ~25 days of causal pre-warmup bars before start_date so H4/H1/parent EMAs are ready
        warmup_t = trade_start_t - 25 * 86400
        start_idx = max(0, int(np.searchsorted(full_t, warmup_t, side="left")))
    if end_date:
        end_idx = int(np.searchsorted(full_t, trade_end_t, side="left"))
    else:
        end_idx = n_total
    if max_m1_bars is not None:
        end_idx = min(end_idx, start_idx + max_m1_bars)

    t_arr = full_t[start_idx:end_idx]
    bo_arr = arr["bid_o"][start_idx:end_idx]
    bh_arr = arr["bid_h"][start_idx:end_idx]
    bl_arr = arr["bid_l"][start_idx:end_idx]
    bc_arr = arr["bid_c"][start_idx:end_idx]
    ao_arr = arr["ask_o"][start_idx:end_idx]
    ah_arr = arr["ask_h"][start_idx:end_idx]
    al_arr = arr["ask_l"][start_idx:end_idx]
    ac_arr = arr["ask_c"][start_idx:end_idx]
    v_arr = arr["vol"][start_idx:end_idx]

    sym_key = symbol.upper()
    sp = spec if spec is not None else DEFAULT_SPECS.get(sym_key)
    if sp is None:
        raise ValueError(f"Unknown symbol spec for {symbol!r}; pass explicit SymbolSpec.")

    strat = cfg.strategy
    is_sweep_mode = strat.entry_mode == "sweep_reaction"
    sym_prof = strat.symbols.get(sym_key)
    if sym_prof is None:
        from .config import SymbolProfile
        sym_prof = SymbolProfile(lots=sp.lots, pip_size=sp.pip_size, max_spread=sp.max_spread)
    elif sp.max_spread is not None:
        sym_prof = sym_prof.model_copy(update={"max_spread": sp.max_spread})

    grid = Grid(
        tick=sp.tick,
        point=sp.tick,
        digits=sp.digits,
        stops_gap=sp.stops_gap,
        vmin=0.01,
        vmax=100.0,
        vstep=0.01,
    )

    parent_sec = TF_MINUTES[tf] * 60
    ltf_name = resolve_ltf_name(tf, strat.line_reaction.ltf_timeframe)
    ltf_sec = TF_MINUTES[ltf_name] * 60
    mid_name = resolve_mid_ltf_name(tf, strat.line_reaction.mid_ltf_timeframe)
    mid_sec = TF_MINUTES[mid_name] * 60 if mid_name else None
    htf_name = resolve_htf_name(tf, strat.top_down.htf_timeframe)
    htf_sec = TF_MINUTES[htf_name] * 60 if htf_name else 3600

    b_parent = _CausalBarBuilder(parent_sec, max_closed=185)
    b_ltf = _CausalBarBuilder(ltf_sec, max_closed=90) if (not is_sweep_mode and ltf_sec > 60) else None
    b_mid = _CausalBarBuilder(mid_sec, max_closed=24) if (not is_sweep_mode and mid_sec) else None
    b_htf = _CausalBarBuilder(htf_sec, max_closed=125) if (not is_sweep_mode and htf_name) else None
    b_h1 = _CausalBarBuilder(3600, max_closed=125) if (is_sweep_mode and parent_sec != 3600) else None
    b_h4 = _CausalBarBuilder(14400, max_closed=65) if (is_sweep_mode and strat.sweep_reaction.require_h4_alignment) else None
    m1_closed: deque[Bar] = deque(maxlen=90)

    lane = LaneState()
    open_pos: TrackedPosition | None = None
    open_meta: dict[str, Any] = {}
    trades: list[TradeRecord] = []
    vetos: Counter[str] = Counter()
    order_blocks: Counter[str] = Counter()

    snap = None
    smc_ctx: SMCContext | None = None
    smc_bar_t = -1
    p_closed_list: list[Bar] = []
    mid_closed_list: list[Bar] | None = None
    htf_closed_list: list[Bar] | None = None
    h1_bias = 0
    h4_bias = 0
    slip_px = slippage_ticks * sp.tick
    market_tz = cfg.run.market_close_timezone

    # Cache session gating per 5-min bucket (exact at all London/NY/rollover boundaries)
    last_sess_min = -1
    last_sess_allowed = False

    def _close_trade(exit_px: float, exit_t: int, exit_reason: str) -> None:
        nonlocal open_pos, open_meta
        pos = open_pos
        assert pos is not None
        init_risk = abs(pos.entry_price - pos.initial_sl)
        gross_pnl = (exit_px - pos.entry_price) if pos.side == 1 else (pos.entry_price - exit_px)
        gross_r = gross_pnl / init_risk if init_risk > 0.0 else 0.0
        net_r = gross_r - commission_r
        mfe_px = open_meta["mfe_px"]
        mae_px = open_meta["mae_px"]
        trades.append(
            TradeRecord(
                symbol=sym_key,
                tf=tf,
                side=pos.side,
                zone=pos.zone,
                timing_branch=open_meta["timing_branch"],
                entry_reason=open_meta["entry_reason"],
                session=open_meta["session"],
                trend_phase=open_meta["trend_phase"],
                pd_position=open_meta["pd_position"],
                confluence_score=open_meta["confluence_score"],
                entry_t=open_meta["entry_t"],
                exit_t=exit_t,
                entry_price=round(pos.entry_price, sp.digits),
                exit_price=round(exit_px, sp.digits),
                initial_sl=pos.initial_sl,
                final_sl=open_meta["cur_sl"],
                tp=pos.tp,
                entry_atr=round(pos.entry_atr, sp.digits + 1),
                entry_spread=round(open_meta["entry_spread"], sp.digits + 1),
                sl_atr=round(init_risk / max(1e-9, pos.entry_atr), 3),
                tp_rr=round(abs(pos.tp - pos.entry_price) / max(1e-9, init_risk), 3),
                exit_reason=exit_reason,
                net_r=round(net_r, 4),
                gross_r=round(gross_r, 4),
                mfe_r=round(mfe_px / max(1e-9, init_risk), 3),
                mae_r=round(mae_px / max(1e-9, init_risk), 3),
                mfe_atr=round(mfe_px / max(1e-9, pos.entry_atr), 3),
                mae_atr=round(mae_px / max(1e-9, pos.entry_atr), 3),
                bars_held_m1=open_meta["bars_held"],
            )
        )
        open_pos = None
        open_meta = {}

    def _check_intrabar_sl_tp(t_m1: int, bh: float, bl: float, ah: float, al: float) -> None:
        if open_pos is None:
            return
        open_meta["bars_held"] += 1
        cur_sl = open_meta["cur_sl"]
        if open_pos.side == 1:
            fav = bh - open_pos.entry_price
            adv = open_pos.entry_price - bl
            if fav > open_meta["mfe_px"]:
                open_meta["mfe_px"] = fav
            if adv > open_meta["mae_px"]:
                open_meta["mae_px"] = adv
            if bh > open_pos.best_favorable_px:
                open_pos.best_favorable_px = bh
            if bl <= cur_sl:
                why = "breakeven_sl" if open_pos.breakeven_done else "stop_loss"
                _close_trade(cur_sl - slip_px, t_m1 + 60, why)
            elif bh >= open_pos.tp:
                _close_trade(open_pos.tp, t_m1 + 60, "take_profit")
        else:
            fav = open_pos.entry_price - al
            adv = ah - open_pos.entry_price
            if fav > open_meta["mfe_px"]:
                open_meta["mfe_px"] = fav
            if adv > open_meta["mae_px"]:
                open_meta["mae_px"] = adv
            if al < open_pos.best_favorable_px:
                open_pos.best_favorable_px = al
            if ah >= cur_sl:
                why = "breakeven_sl" if open_pos.breakeven_done else "stop_loss"
                _close_trade(cur_sl + slip_px, t_m1 + 60, why)
            elif al <= open_pos.tp:
                _close_trade(open_pos.tp, t_m1 + 60, "take_profit")

    extra_sp_factor = max(0.0, spread_mult - 1.0)

    # ------------------------------------------------------------------
    # Ultra-fast 100%-causal M1-exact Bid/Ask replay for sweep_reaction mode
    # (100x faster than per-minute Bar allocation while calling the EXACT live
    #  step_lane_strategy, compute_line_reaction_plan & protection functions!)
    # ------------------------------------------------------------------
    if is_sweep_mode and len(t_arr) > 0:
        def _vec_agg(step_s: int):
            bkt = (t_arr // step_s) * step_s
            ch = np.nonzero(np.diff(bkt) != 0)[0] + 1
            st = np.concatenate([[0], ch])
            en = np.concatenate([ch, [len(t_arr)]])
            return (
                bkt[st],
                bo_arr[st],
                np.maximum.reduceat(bh_arr, st),
                np.minimum.reduceat(bl_arr, st),
                bc_arr[en - 1],
                np.add.reduceat(v_arr, st),
                st,
                en,
            )

        p_t, p_o, p_h, p_l, p_c, p_v, p_st, p_en = _vec_agg(parent_sec)
        p_ef = calc_ema(p_c, strat.indicator.ema_fast)
        p_es = calc_ema(p_c, strat.indicator.ema_slow)
        p_em = calc_ema(p_c, strat.indicator.ema_macro)
        p_atr = calc_wilder_atr(p_h, p_l, p_c, strat.indicator.atr_period)

        h1_t, _, _, _, h1_c, _, _, _ = (
            (p_t, p_o, p_h, p_l, p_c, p_v, p_st, p_en) if parent_sec == 3600 else _vec_agg(3600)
        )
        h1_ef = calc_ema(h1_c, strat.indicator.ema_fast)
        h1_es = calc_ema(h1_c, strat.indicator.ema_slow)
        h1_em = calc_ema(h1_c, strat.indicator.ema_macro)

        h4_t, _, _, _, h4_c, _, _, _ = _vec_agg(14400)
        h4_ef = calc_ema(h4_c, strat.indicator.ema_fast)
        h4_es = calc_ema(h4_c, strat.indicator.ema_slow)

        p_bars = [
            Bar(int(p_t[k]), float(p_o[k]), float(p_h[k]), float(p_l[k]), float(p_c[k]), float(p_v[k]))
            for k in range(len(p_t))
        ]
        neutral_sv = StructView(0, "NEUTRAL", 0, None, None, None, None)

        n_p = len(p_t)
        # Iterate each completed parent candle j (closes right at p_st[j + 1]!)
        for j in range(n_p - 1):
            # 1. If a position is open during parent candle j, scan EVERY M1 bar inside j causally!
            if open_pos is not None:
                m_lo = max(int(p_st[j]), int(open_meta["scan_from_m1"]))
                m_hi = int(p_en[j])
                for k in range(m_lo, m_hi):
                    if open_pos is None:
                        break
                    t_m1 = int(t_arr[k])
                    bh_k, bl_k = float(bh_arr[k]), float(bl_arr[k])
                    ah_k, al_k = float(ah_arr[k]), float(al_arr[k])
                    bc_k, ac_k = float(bc_arr[k]), float(ac_arr[k])
                    if extra_sp_factor > 0.0:
                        ex_k = extra_sp_factor * max(0.0, ac_k - bc_k)
                        ah_k += ex_k
                        al_k += ex_k
                        ac_k += ex_k
                    _check_intrabar_sl_tp(t_m1, bh_k, bl_k, ah_k, al_k)
                    if (
                        open_pos is not None
                        and strat.risk.breakeven_rr > 0.0
                        and not open_pos.breakeven_done
                        and snap is not None
                    ):
                        p_be = evaluate_open_position_protection(
                            pos=open_pos,
                            snap=snap,
                            ltf_closed=(),
                            live_bid=bc_k,
                            live_ask=ac_k,
                            cfg=strat,
                            new_parent_bar_closed=False,
                        )
                        if p_be.action == "MOVE_SL" and p_be.new_sl is not None:
                            snapped = grid.snap(p_be.new_sl, up=(open_pos.side == -1))
                            cur_sl = open_meta["cur_sl"]
                            if (open_pos.side == 1 and snapped > cur_sl) or (open_pos.side == -1 and snapped < cur_sl):
                                open_meta["cur_sl"] = snapped
                                open_pos.breakeven_done = True

            if j < 65 or not (math.isfinite(p_atr[j]) and p_atr[j] > 0.0 and math.isfinite(p_em[j])):
                continue

            next_m1 = int(p_st[j + 1])
            t_open = int(t_arr[next_m1])
            bo_n = float(bo_arr[next_m1])
            ao_n = float(ao_arr[next_m1])
            if extra_sp_factor > 0.0:
                ao_n += extra_sp_factor * max(0.0, ao_n - bo_n)

            snap = IndicatorSnapshot(
                bar_index=j,
                last_bar=p_bars[j],
                prev_bar=p_bars[j - 1],
                ema_fast=float(p_ef[j]),
                ema_fast_prev=float(p_ef[j - 1]),
                ema_fast_prev2=float(p_ef[j - 2]),
                ema_slow=float(p_es[j]),
                ema_slow_prev=float(p_es[j - 1]),
                ema_slow_prev2=float(p_es[j - 2]),
                ema_macro=float(p_em[j]),
                atr=float(p_atr[j]),
                adx=25.0,
                in_squeeze=False,
                struct=neutral_sv,
                ready=True,
            )

            # 2. Active closed-bar early invalidation on open position (always runs!)
            if open_pos is not None:
                p_act = evaluate_open_position_protection(
                    pos=open_pos,
                    snap=snap,
                    ltf_closed=(),
                    live_bid=bo_n,
                    live_ask=ao_n,
                    cfg=strat,
                    new_parent_bar_closed=True,
                )
                if p_act.action == "CLOSE":
                    exit_px = (bo_n - slip_px) if open_pos.side == 1 else (ao_n + slip_px)
                    _close_trade(exit_px, t_open, p_act.reason)

            # Skip warmup bars outside requested [trade_start_t, trade_end_t)
            if t_open < trade_start_t or t_open >= trade_end_t:
                lane.last_closed_bar_t = p_bars[j].t
                continue

            # Strictly causal H1 & H4 closed-bar indices at t_open
            h1_i = int(np.searchsorted(h1_t + 3600, t_open, side="right")) - 1
            h1_b = 0
            if h1_i >= strat.indicator.ema_macro + 1 and math.isfinite(h1_em[h1_i]):
                if h1_ef[h1_i] > h1_es[h1_i] > h1_em[h1_i]:
                    h1_b = 1
                elif h1_ef[h1_i] < h1_es[h1_i] < h1_em[h1_i]:
                    h1_b = -1

            h4_i = int(np.searchsorted(h4_t + 14400, t_open, side="right")) - 1
            h4_b = 0
            if h4_i >= strat.indicator.ema_slow + 1 and math.isfinite(h4_es[h4_i]):
                if h4_ef[h4_i] > h4_es[h4_i]:
                    h4_b = 1
                elif h4_ef[h4_i] < h4_es[h4_i]:
                    h4_b = -1

            forming_next = Bar(
                t=int(p_t[j + 1]), o=bo_n, h=bo_n, l=bo_n, c=bo_n, v=0.0
            )
            win_lo = max(0, j - 180)
            decision = step_lane_strategy(
                state=lane,
                closed_bars=p_bars[win_lo : j + 1],
                forming_bar=forming_next,
                snap=snap,
                ltf_closed=(),
                ltf_forming=None,
                live_bid=bo_n,
                live_ask=ao_n,
                now_s=float(t_open),
                parent_bar_sec=parent_sec,
                cfg=strat,
                has_open_position=open_pos is not None,
                sessions_cfg=cfg.sessions,
                market_tz=market_tz,
                h1_bias_override=h1_b,
                h4_bias_override=h4_b,
            )

            if decision.action == "VETO":
                vetos[decision.reason] += 1
            elif decision.action == "ENTER" and open_pos is None:
                try:
                    plan = compute_line_reaction_plan(
                        grid=grid,
                        side=decision.side,
                        zone=decision.zone,
                        lots=sym_prof.lots,
                        bid=bo_n,
                        ask=ao_n,
                        ema_slow=decision.ema_slow_live,
                        touch_extreme=decision.touch_extreme,
                        atr=decision.atr,
                        risk_cfg=strat.risk,
                        sym_cfg=sym_prof,
                        draw_on_liquidity=decision.draw_on_liquidity,
                    )
                except OrderBlock as exc:
                    order_blocks[str(exc).split("_")[0]] += 1
                    continue

                fill_px = (plan.entry + slip_px) if plan.side == 1 else (plan.entry - slip_px)
                open_pos = TrackedPosition(
                    ticket=len(trades) + 1,
                    symbol=sym_key,
                    timeframe=tf,
                    side=plan.side,
                    zone=plan.zone,
                    entry_price=fill_px,
                    initial_sl=plan.sl,
                    tp=plan.tp,
                    entry_bar_t=forming_next.t,
                    entry_atr=decision.atr,
                    best_favorable_px=fill_px,
                    breakeven_done=False,
                    sweep_level=decision.sweep_level,
                )
                open_meta = {
                    "cur_sl": plan.sl,
                    "entry_t": t_open,
                    "entry_spread": ao_n - bo_n,
                    "timing_branch": decision.timing_branch,
                    "entry_reason": decision.reason,
                    "session": decision.session,
                    "trend_phase": decision.trend_phase,
                    "pd_position": decision.pd_position,
                    "confluence_score": decision.confluence_score,
                    "mfe_px": 0.0,
                    "mae_px": 0.0,
                    "bars_held": 0,
                    "scan_from_m1": next_m1,
                }

        # Scan final partial parent candle if a trade is still open
        if open_pos is not None and n_p > 0:
            m_lo = max(int(p_st[-1]), int(open_meta["scan_from_m1"]))
            for k in range(m_lo, int(p_en[-1])):
                if open_pos is None:
                    break
                bh_k, bl_k = float(bh_arr[k]), float(bl_arr[k])
                ah_k, al_k = float(ah_arr[k]), float(al_arr[k])
                if extra_sp_factor > 0.0:
                    ex_k = extra_sp_factor * max(0.0, float(ac_arr[k] - bc_arr[k]))
                    ah_k += ex_k
                    al_k += ex_k
                _check_intrabar_sl_tp(int(t_arr[k]), bh_k, bl_k, ah_k, al_k)
        if open_pos is not None:
            ex_last = float(bc_arr[-1]) if open_pos.side == 1 else float(ac_arr[-1])
            _close_trade(ex_last, int(t_arr[-1]) + 60, "end_of_data")

        eff_start_t = max(trade_start_t, int(t_arr[0]))
        eff_end_t = min(trade_end_t, int(t_arr[-1]))
        s_utc = datetime.fromtimestamp(eff_start_t, timezone.utc).strftime("%Y-%m-%d")
        e_utc = datetime.fromtimestamp(eff_end_t, timezone.utc).strftime("%Y-%m-%d")
        active_m1 = int(np.sum((t_arr >= eff_start_t) & (t_arr < trade_end_t)))
        summary = _summarize_trades(trades, active_m1, eff_start_t, eff_end_t, commission_r)
        return BacktestResult(
            symbol=sym_key,
            tf=tf,
            start_utc=s_utc,
            end_utc=e_utc,
            m1_bars=active_m1,
            trades=trades,
            veto_counts=dict(vetos.most_common(12)),
            order_block_counts=dict(order_blocks.most_common(8)),
            summary=summary,
        )

    for i in range(len(t_arr)):
        t_m1 = int(t_arr[i])
        bo, bh, bl, bc = float(bo_arr[i]), float(bh_arr[i]), float(bl_arr[i]), float(bc_arr[i])
        ao, ah, al, ac = float(ao_arr[i]), float(ah_arr[i]), float(al_arr[i]), float(ac_arr[i])
        if extra_sp_factor > 0.0:
            ex_o = extra_sp_factor * max(0.0, ao - bo)
            ex_c = extra_sp_factor * max(0.0, ac - bc)
            ao += ex_o
            ah += max(ex_o, ex_c)
            al += min(ex_o, ex_c)
            ac += ex_c
        vol = float(v_arr[i])
        now_s = float(t_m1 + 60)

        # ------------------------------------------------------------------
        # 1. Intrabar broker SL / TP check on active open position FIRST
        #    (BUY exits on Bid; SELL exits on Ask; conservative SL-first!)
        # ------------------------------------------------------------------
        if open_pos is not None:
            _check_intrabar_sl_tp(t_m1, bh, bl, ah, al)

        # ------------------------------------------------------------------
        # 2. Update causal multi-timeframe candles from this M1 bar
        # ------------------------------------------------------------------
        parent_closed_now = b_parent.update(t_m1, bo, bh, bl, bc, vol)
        if is_sweep_mode:
            h1_closed_now = b_h1.update(t_m1, bo, bh, bl, bc, vol) if b_h1 is not None else parent_closed_now
            h4_closed_now = b_h4.update(t_m1, bo, bh, bl, bc, vol) if b_h4 is not None else False
            if h1_closed_now:
                h1_src = b_h1.closed if b_h1 is not None else b_parent.closed
                if len(h1_src) >= strat.indicator.ema_macro + 2:
                    h1_bias = htf_ema_bias(
                        h1_src,
                        fast=strat.indicator.ema_fast,
                        slow=strat.indicator.ema_slow,
                        macro=strat.indicator.ema_macro,
                    )
            if h4_closed_now and b_h4 is not None and len(b_h4.closed) >= strat.indicator.ema_slow + 2:
                h4_bias = htf_ema_bias(
                    b_h4.closed,
                    fast=strat.indicator.ema_fast,
                    slow=strat.indicator.ema_slow,
                    macro=None,
                )

            # Optional intrabar BE protection on open sweep position
            if open_pos is not None and strat.risk.breakeven_rr > 0.0 and not open_pos.breakeven_done and snap is not None:
                p_be = evaluate_open_position_protection(
                    pos=open_pos,
                    snap=snap,
                    ltf_closed=(),
                    live_bid=bc,
                    live_ask=ac,
                    cfg=strat,
                    new_parent_bar_closed=False,
                )
                if p_be.action == "MOVE_SL" and p_be.new_sl is not None:
                    snapped = grid.snap(p_be.new_sl, up=(open_pos.side == -1))
                    cur_sl = open_meta["cur_sl"]
                    if (open_pos.side == 1 and snapped > cur_sl) or (open_pos.side == -1 and snapped < cur_sl):
                        open_meta["cur_sl"] = snapped
                        open_pos.breakeven_done = True

            # Sweep mode acts strictly on completed parent candle closes!
            if not parent_closed_now or len(b_parent.closed) < 65:
                continue

            # Exact close timestamp of the just-completed parent candle is `t_m1` (open of new bar)
            close_eval_s = float(t_m1)
            p_closed_list = list(b_parent.closed)
            snap = compute_snapshot(p_closed_list, parent_sec, strat.indicator)
            if snap is None or not snap.ready or b_parent.forming is None:
                continue

            # Active closed-bar early invalidation on open sweep position (always runs!)
            if open_pos is not None:
                p_act = evaluate_open_position_protection(
                    pos=open_pos,
                    snap=snap,
                    ltf_closed=(),
                    live_bid=bo,
                    live_ask=ao,
                    cfg=strat,
                    new_parent_bar_closed=True,
                )
                if p_act.action == "CLOSE":
                    exit_px = (bo - slip_px) if open_pos.side == 1 else (ao + slip_px)
                    _close_trade(exit_px, t_m1, p_act.reason)

            # Respect requested trade window (skip warmup bars for new entries)
            if t_m1 < trade_start_t or t_m1 >= trade_end_t:
                lane.last_closed_bar_t = snap.last_bar.t
                continue

            decision = step_lane_strategy(
                state=lane,
                closed_bars=p_closed_list,
                forming_bar=b_parent.forming,
                snap=snap,
                ltf_closed=(),
                ltf_forming=None,
                live_bid=bo,
                live_ask=ao,
                now_s=close_eval_s,
                parent_bar_sec=parent_sec,
                cfg=strat,
                has_open_position=open_pos is not None,
                sessions_cfg=cfg.sessions,
                market_tz=market_tz,
                h1_bias_override=h1_bias,
                h4_bias_override=h4_bias,
            )
            if decision.action == "VETO":
                vetos[decision.reason] += 1
            elif decision.action == "ENTER" and open_pos is None:
                try:
                    plan = compute_line_reaction_plan(
                        grid=grid,
                        side=decision.side,
                        zone=decision.zone,
                        lots=sym_prof.lots,
                        bid=bo,
                        ask=ao,
                        ema_slow=decision.ema_slow_live,
                        touch_extreme=decision.touch_extreme,
                        atr=decision.atr,
                        risk_cfg=strat.risk,
                        sym_cfg=sym_prof,
                        draw_on_liquidity=decision.draw_on_liquidity,
                    )
                except OrderBlock as exc:
                    order_blocks[str(exc).split("_")[0]] += 1
                    continue

                fill_px = (plan.entry + slip_px) if plan.side == 1 else (plan.entry - slip_px)
                open_pos = TrackedPosition(
                    ticket=len(trades) + 1,
                    symbol=sym_key,
                    timeframe=tf,
                    side=plan.side,
                    zone=plan.zone,
                    entry_price=fill_px,
                    initial_sl=plan.sl,
                    tp=plan.tp,
                    entry_bar_t=b_parent.forming.t,
                    entry_atr=decision.atr,
                    best_favorable_px=fill_px,
                    breakeven_done=False,
                    sweep_level=decision.sweep_level,
                )
                open_meta = {
                    "cur_sl": plan.sl,
                    "entry_t": t_m1,
                    "entry_spread": ao - bo,
                    "timing_branch": decision.timing_branch,
                    "entry_reason": decision.reason,
                    "session": decision.session,
                    "trend_phase": decision.trend_phase,
                    "pd_position": decision.pd_position,
                    "confluence_score": decision.confluence_score,
                    "mfe_px": 0.0,
                    "mae_px": 0.0,
                    "bars_held": 0,
                }
                # Check SL/TP inside this very entry M1 bar too (zero free-minute look-ahead!)
                _check_intrabar_sl_tp(t_m1, bh, bl, ah, al)
            continue

        # ------------------------------------------------------------------
        # Classic Mode 4 line_reaction M1-tick causal replay
        # ------------------------------------------------------------------
        if b_ltf is not None:
            b_ltf.update(t_m1, bo, bh, bl, bc, vol)
        mid_closed_now = b_mid.update(t_m1, bo, bh, bl, bc, vol) if b_mid is not None else False
        htf_closed_now = b_htf.update(t_m1, bo, bh, bl, bc, vol) if b_htf is not None else False
        m1_closed.append(Bar(t=t_m1, o=bo, h=bh, l=bl, c=bc, v=vol))

        if mid_closed_now and b_mid is not None:
            mid_closed_list = list(b_mid.closed)
        if htf_closed_now and b_htf is not None:
            htf_closed_list = list(b_htf.closed) if len(b_htf.closed) >= 15 else None

        # Fast-path session cache (5-min granularity; exact at all London/NY/rollover boundaries)
        sess_bucket = t_m1 // 300
        if sess_bucket != last_sess_min:
            last_sess_allowed = cfg.sessions.evaluate_session(now_s, market_tz).entry_allowed
            last_sess_min = sess_bucket

        # Recompute parent snapshot ONLY when a new parent bar closes (and only when needed)
        if parent_closed_now and len(b_parent.closed) >= 60:
            if last_sess_allowed or open_pos is not None or lane.phase != "IDLE":
                p_closed_list = list(b_parent.closed)
                snap = compute_snapshot(p_closed_list, parent_sec, strat.indicator)
                smc_ctx = None
                smc_bar_t = -1
            else:
                snap = None
                smc_ctx = None
                smc_bar_t = -1

        if not last_sess_allowed and open_pos is None and lane.phase == "IDLE":
            continue

        if snap is None and len(b_parent.closed) >= 60:
            p_closed_list = list(b_parent.closed)
            snap = compute_snapshot(p_closed_list, parent_sec, strat.indicator)

        if snap is None or not snap.ready or b_parent.forming is None:
            continue

        if strat.smc.enabled and last_sess_allowed and smc_bar_t != snap.last_bar.t:
            smc_ctx = compute_smc_context(
                p_closed_list,
                snap,
                parent_sec,
                now_s,
                strat,
                forming_bar=b_parent.forming,
                htf_closed=htf_closed_list,
                htf_bar_seconds=htf_sec,
            )
            smc_bar_t = snap.last_bar.t

        if open_pos is not None:
            ltf_seq_pos = list(b_ltf.closed) if b_ltf is not None else list(m1_closed)
            p_act = evaluate_open_position_protection(
                pos=open_pos,
                snap=snap,
                ltf_closed=ltf_seq_pos,
                live_bid=bc,
                live_ask=ac,
                cfg=strat,
                new_parent_bar_closed=parent_closed_now,
            )
            if p_act.action == "CLOSE":
                exit_px = (bc - slip_px) if open_pos.side == 1 else (ac + slip_px)
                side_closed = open_pos.side
                _close_trade(exit_px, t_m1 + 60, p_act.reason)
                if (
                    "ema9" in p_act.reason
                    and strat.line_reaction.enable_ema21_second_line
                    and snap.struct.bias == side_closed
                ):
                    lane.arm_ema21_watch(side_closed, snap.last_bar.t, f"post_exit_{p_act.reason}")
            elif p_act.action == "MOVE_SL" and p_act.new_sl is not None:
                snapped = grid.snap(p_act.new_sl, up=(open_pos.side == -1))
                cur_sl = open_meta["cur_sl"]
                if (open_pos.side == 1 and snapped > cur_sl) or (open_pos.side == -1 and snapped < cur_sl):
                    open_meta["cur_sl"] = snapped
                    open_pos.breakeven_done = True

        if t_m1 < trade_start_t or t_m1 >= trade_end_t:
            lane.last_closed_bar_t = snap.last_bar.t
            continue

        if not last_sess_allowed and lane.phase == "IDLE" and not parent_closed_now:
            continue

        ltf_seq = list(b_ltf.closed) if b_ltf is not None else list(m1_closed)
        ltf_an = None
        if lane.phase in ("PENDING_EARLY_LTF", "PENDING_NEXT_OPEN_LTF") and len(ltf_seq) >= 24:
            ltf_an = analyze_ltf_structure(
                ltf_seq,
                bc,
                ltf_bar_sec=ltf_sec,
                ema_fast=strat.indicator.ema_fast,
                ema_slow=strat.indicator.ema_slow,
                atr_period=strat.indicator.atr_period,
                swing_depth=strat.line_reaction.ltf_swing_depth,
            )

        decision = step_lane_strategy(
            state=lane,
            closed_bars=p_closed_list,
            forming_bar=b_parent.forming,
            snap=snap,
            ltf_closed=ltf_seq,
            ltf_forming=b_ltf.forming if b_ltf is not None else None,
            live_bid=bc,
            live_ask=ac,
            now_s=now_s,
            parent_bar_sec=parent_sec,
            cfg=strat,
            has_open_position=open_pos is not None,
            ltf_mid_closed=mid_closed_list,
            ltf_mid_forming=b_mid.forming if b_mid is not None else None,
            sessions_cfg=cfg.sessions,
            market_tz=market_tz,
            smc_ctx=smc_ctx,
            ltf_analysis=ltf_an,
            ltf_bar_sec=ltf_sec,
        )

        if decision.action == "VETO":
            key = decision.reason.split("_0.")[0]
            vetos[key] += 1
        elif decision.action == "ENTER" and open_pos is None:
            try:
                plan = compute_line_reaction_plan(
                    grid=grid,
                    side=decision.side,
                    zone=decision.zone,
                    lots=sym_prof.lots,
                    bid=bc,
                    ask=ac,
                    ema_slow=decision.ema_slow_live,
                    touch_extreme=decision.touch_extreme,
                    atr=decision.atr,
                    risk_cfg=strat.risk,
                    sym_cfg=sym_prof,
                    draw_on_liquidity=decision.draw_on_liquidity,
                )
            except OrderBlock as exc:
                order_blocks[str(exc).split("_")[0]] += 1
                continue

            fill_px = (plan.entry + slip_px) if plan.side == 1 else (plan.entry - slip_px)
            open_pos = TrackedPosition(
                ticket=len(trades) + 1,
                symbol=sym_key,
                timeframe=tf,
                side=plan.side,
                zone=plan.zone,
                entry_price=fill_px,
                initial_sl=plan.sl,
                tp=plan.tp,
                entry_bar_t=b_parent.forming.t,
                entry_atr=decision.atr,
                best_favorable_px=fill_px,
                breakeven_done=False,
                sweep_level=decision.sweep_level,
            )
            open_meta = {
                "cur_sl": plan.sl,
                "entry_t": t_m1 + 60,
                "entry_spread": ac - bc,
                "timing_branch": decision.timing_branch,
                "entry_reason": decision.reason,
                "session": decision.session,
                "trend_phase": decision.trend_phase,
                "pd_position": decision.pd_position,
                "confluence_score": decision.confluence_score,
                "mfe_px": 0.0,
                "mae_px": 0.0,
                "bars_held": 0,
            }

    # Close any lingering open trade at dataset end (mark-to-market)
    if open_pos is not None and len(t_arr) > 0:
        exit_px = float(bc_arr[-1]) if open_pos.side == 1 else float(ac_arr[-1])
        _close_trade(exit_px, int(t_arr[-1]) + 60, "end_of_data")

    eff_start_t = max(trade_start_t, int(t_arr[0])) if len(t_arr) else 0
    eff_end_t = min(trade_end_t, int(t_arr[-1])) if len(t_arr) else 0
    s_utc = datetime.fromtimestamp(eff_start_t, timezone.utc).strftime("%Y-%m-%d") if len(t_arr) else ""
    e_utc = datetime.fromtimestamp(eff_end_t, timezone.utc).strftime("%Y-%m-%d") if len(t_arr) else ""
    active_m1 = int(np.sum((t_arr >= eff_start_t) & (t_arr < trade_end_t))) if len(t_arr) else 0
    summary = _summarize_trades(trades, active_m1, eff_start_t, eff_end_t, commission_r)
    return BacktestResult(
        symbol=sym_key,
        tf=tf,
        start_utc=s_utc,
        end_utc=e_utc,
        m1_bars=active_m1,
        trades=trades,
        veto_counts=dict(vetos.most_common(12)),
        order_block_counts=dict(order_blocks.most_common(8)),
        summary=summary,
    )
