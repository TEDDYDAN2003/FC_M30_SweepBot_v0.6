"""MT5 live session runner: preflight inspection, paper observer & armed demo scanner."""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any

from .accounts import switch_mt5_account
from .broker import DemoSafetyError, account_check, describe_account, quote_is_fresh
from .config import (
    RootConfig,
    TF_MINUTES,
    resolve_htf_name,
    resolve_ltf_name,
    resolve_mid_ltf_name,
)
from .desk import Desk, account_runtime_dir, resolve_symbols
from .feed import fetch_bars, fetch_tick
from .indicators import compute_snapshot, evaluate_trend_fibonacci, project_live_ema
from .ltf import analyze_ltf_structure
from .orders import Grid, OrderBlock, compute_line_reaction_plan
from .overrides import apply_overrides, load_overrides, resolve_overrides_path
from .sessions import session_label_for, session_preset_for
from .smc import compute_smc_context
from .strategy import evaluate_open_position_protection, htf_ema_bias, step_lane_strategy


def connect_mt5(
    mt5: Any,
    terminal_path: str = "",
    *,
    login: int | None = None,
    server: str | None = None,
) -> None:
    kwargs = {"path": terminal_path} if terminal_path else {}
    if not mt5.initialize(**kwargs):
        err = mt5.last_error() if hasattr(mt5, "last_error") else "unknown"
        raise DemoSafetyError(f"Failed to initialize MetaTrader5 terminal: {err}")
    if login is not None and int(login) > 0:
        try:
            switch_mt5_account(mt5, int(login), server or "")
        except Exception as exc:
            raise DemoSafetyError(str(exc)) from exc


def run_preflight(
    mt5: Any,
    cfg: RootConfig,
    selected_symbols: list[str] | None = None,
    selected_tfs: list[str] | None = None,
    *,
    now_fn=time.time,
) -> dict[str, Any]:
    """Read-only inspection of connected MT5 account (DEMO or REAL), sessions, bias & sample SL/TP."""
    acct = account_check(
        mt5,
        cfg.run.mode,
        armed=False,
        require_usd_hedging_demo=cfg.safety.require_usd_hedging_demo,
        allow_real_accounts=cfg.safety.allow_real_accounts,
    )
    acct_info = describe_account(mt5, acct, mt5.terminal_info())
    resolved = resolve_symbols(mt5, cfg, selected_symbols, check_lots=True)
    tfs = selected_tfs if selected_tfs else list(cfg.strategy.timeframes)
    now_s = float(now_fn())
    sess = cfg.sessions.evaluate_session(now_s, cfg.run.market_close_timezone)

    warnings: list[str] = []
    if not acct_info["ready_to_trade"]:
        warnings.append(
            f"Algo Trading is currently OFF on {acct_info['account_type']} account #{acct_info['login']}. "
            "Enable Algo Trading in MT5 toolbar before arming live execution."
        )
    max_batch = max((prof.batch_count for _k, prof in resolved.values()), default=1)
    if acct_info["margin_mode"] == "NETTING" and max_batch > 1:
        warnings.append(
            f"Account #{acct_info['login']} is in NETTING mode while batch_count={max_batch}. "
            "Multiple batch legs will aggregate into one net position per symbol on Netting accounts "
            "(use a Hedging account for independent tickets)."
        )
    if cfg.run.mode == "paper":
        warnings.append(
            "Config run.mode is 'paper' (observe only). Use config.live.local.yaml (run.mode: live) to place orders."
        )

    lanes_report: list[dict[str, Any]] = []
    for bsym, (key, sym_cfg) in resolved.items():
        info = mt5.symbol_info(bsym)
        tick = fetch_tick(mt5, bsym)
        grid = Grid.from_info(info)
        fresh = quote_is_fresh(tick, now_s, cfg.strategy.limits.max_quote_age_s)
        spread = round(float(tick.ask) - float(tick.bid), grid.digits) if tick else None
        sym_strat = cfg.strategy.for_symbol(key)
        sym_sess_cfg = cfg.sessions_for_symbol(key)
        sym_sess = sym_sess_cfg.evaluate_session(now_s, cfg.run.market_close_timezone)
        sym_ts = sym_sess_cfg.trading_sessions

        for tf in tfs:
            step_s = TF_MINUTES[tf] * 60
            ltf = resolve_ltf_name(tf, sym_strat.line_reaction.ltf_timeframe)
            mid_ltf = resolve_mid_ltf_name(tf, sym_strat.line_reaction.mid_ltf_timeframe)
            htf = resolve_htf_name(tf, sym_strat.top_down.htf_timeframe)

            closed, forming = fetch_bars(mt5, bsym, tf, 180, now_s)
            snap = compute_snapshot(closed, step_s, sym_strat.indicator)

            htf_closed = None
            htf_sec = 3600
            if htf is not None:
                htf_sec = TF_MINUTES[htf] * 60
                htf_closed, _ = fetch_bars(mt5, bsym, htf, 120, now_s)

            h1_closed = closed if tf == "H1" else (htf_closed if htf == "H1" else fetch_bars(mt5, bsym, "H1", 120, now_s)[0])
            h4_closed = htf_closed if htf == "H4" else fetch_bars(mt5, bsym, "H4", 60, now_s)[0]
            h1_ema_d = htf_ema_bias(
                h1_closed,
                fast=sym_strat.indicator.ema_fast,
                slow=sym_strat.indicator.ema_slow,
                macro=sym_strat.indicator.ema_macro,
            )
            h4_ema_d = htf_ema_bias(
                h4_closed,
                fast=sym_strat.indicator.ema_fast,
                slow=sym_strat.indicator.ema_slow,
                macro=None,
            )

            row: dict[str, Any] = {
                "symbol_key": key,
                "broker_symbol": bsym,
                "tf": tf,
                "entry_mode": sym_strat.entry_mode,
                "validation_tier": sym_cfg.validation_tier,
                "htf": htf,
                "mid_ltf": mid_ltf,
                "ltf": ltf,
                "h1_ema_bias": {1: "BULL", -1: "BEAR", 0: "FLAT"}[h1_ema_d],
                "h4_ema_bias": {1: "BULL", -1: "BEAR", 0: "FLAT"}[h4_ema_d],
                "lots": sym_cfg.lots,
                "batch_count": sym_cfg.batch_count,
                "total_batch_lots": round(sym_cfg.lots * sym_cfg.batch_count, 8),
                "use_session_filter": sym_ts.enabled,
                "allowed_sessions": list(sym_ts.allowed_sessions),
                "session_preset": session_preset_for(sym_ts.enabled, sym_ts.allowed_sessions),
                "session_label": session_label_for(sym_ts.enabled, sym_ts.allowed_sessions),
                "session_allowed": sym_sess.entry_allowed,
                "sweep_lookback_bars": sym_strat.sweep_reaction.sweep_lookback_bars,
                "tp_rr": sym_strat.risk.tp_rr,
                "breakeven_rr": sym_strat.risk.breakeven_rr,
                "quote_fresh": fresh,
                "spread": spread,
                "max_spread": sym_cfg.max_spread,
                "bars_loaded": len(closed),
                "ready": bool(snap and snap.ready),
            }
            if snap and snap.ready and tick:
                ef_live = project_live_ema(snap.ema_fast, float(tick.bid), sym_strat.indicator.ema_fast)
                es_live = project_live_ema(snap.ema_slow, float(tick.bid), sym_strat.indicator.ema_slow)
                fib = evaluate_trend_fibonacci(
                    closed,
                    snap.struct.bias,
                    float(tick.bid),
                    snap.atr,
                    sym_strat.fibonacci,
                    struct=snap.struct,
                )
                smc = compute_smc_context(
                    closed,
                    snap,
                    step_s,
                    now_s,
                    sym_strat,
                    forming_bar=forming,
                    htf_closed=htf_closed,
                    htf_bar_seconds=htf_sec,
                )
                ltf_closed_pf, _ = fetch_bars(mt5, bsym, ltf, 80, now_s)
                ltf_an_pf = analyze_ltf_structure(
                    ltf_closed_pf,
                    float(tick.bid),
                    ltf_bar_sec=TF_MINUTES[ltf] * 60,
                    ema_fast=sym_strat.indicator.ema_fast,
                    ema_slow=sym_strat.indicator.ema_slow,
                    atr_period=sym_strat.indicator.atr_period,
                    swing_depth=sym_strat.line_reaction.ltf_swing_depth,
                )
                row.update(
                    {
                        "struct_bias": snap.struct.phase,
                        "regime": smc.trend.regime,
                        "trend_phase": smc.trend.phase,
                        "swing_state": smc.trend.swing_state,
                        "htf_bias": {1: "BULL", -1: "BEAR", 0: "NONE"}[smc.trend.htf_bias],
                        "pd_position": smc.pd_at_close.position,
                        "pd_zone": smc.pd_at_close.zone,
                        "active_obs": len(smc.active_obs),
                        "active_fvgs": len(smc.active_fvgs),
                        "active_ifvgs": len(smc.active_ifvgs),
                        "recent_sweeps": [sw.kind for sw in smc.recent_sweeps],
                        "prior_momentum": smc.prior_momentum.note,
                        "momentum_decay": smc.momentum_decay.note,
                        "ltf_struct_bias": {1: "BULL", -1: "BEAR", 0: "NONE"}[ltf_an_pf.struct_bias],
                        "ltf_ema_stack": {1: "BULL", -1: "BEAR", 0: "FLAT"}[ltf_an_pf.ema_stack],
                        "ltf_squeeze": ltf_an_pf.in_squeeze,
                        "mode4_signal": smc.mode4_signal.reason,
                        "ema_fast_9": round(ef_live, grid.digits),
                        "ema_slow_21": round(es_live, grid.digits),
                        "atr": round(snap.atr, grid.digits),
                        "adx": round(snap.adx, 2),
                        "in_squeeze": snap.in_squeeze,
                        "fib_retrace": fib.retrace_frac,
                        "fib_nearest": fib.nearest_fib,
                    }
                )
                if snap.struct.bias in (-1, 1):
                    try:
                        sample_plan = compute_line_reaction_plan(
                            grid=grid,
                            side=snap.struct.bias,
                            zone="EMA9",
                            lots=sym_cfg.lots,
                            bid=float(tick.bid),
                            ask=float(tick.ask),
                            ema_slow=es_live,
                            touch_extreme=(forming.l if snap.struct.bias == 1 else forming.h)
                            if forming
                            else float(tick.bid),
                            atr=snap.atr,
                            risk_cfg=sym_strat.risk,
                            sym_cfg=sym_cfg,
                            cash_fn=lambda s, l, e, p: mt5.order_calc_profit(
                                mt5.ORDER_TYPE_BUY if s == 1 else mt5.ORDER_TYPE_SELL,
                                bsym,
                                l,
                                e,
                                p,
                            ),
                        )
                        row["sample_sl"] = sample_plan.sl
                        row["sample_tp"] = sample_plan.tp
                        row["sample_risk_usd"] = sample_plan.risk_usd
                        row["sample_reward_usd"] = sample_plan.reward_usd
                        row["sample_batch_risk_usd"] = (
                            round(sample_plan.risk_usd * sym_cfg.batch_count, 2)
                            if sample_plan.risk_usd is not None
                            else None
                        )
                        row["sample_batch_reward_usd"] = (
                            round(sample_plan.reward_usd * sym_cfg.batch_count, 2)
                            if sample_plan.reward_usd is not None
                            else None
                        )
                    except OrderBlock as exc:
                        row["sample_plan_blocked"] = str(exc)
            lanes_report.append(row)

    return {
        "status": "ok",
        "run_mode": cfg.run.mode,
        "account": acct_info,
        "account_summary": (
            f"{acct_info['account_type']} #{acct_info['login']} ({acct_info['server']}, "
            f"{acct_info['currency']}, {acct_info['margin_mode']})"
        ),
        "can_execute_live": bool(acct_info["ready_to_trade"] and cfg.run.mode in ("live", "demo", "real")),
        "warnings": warnings,
        "magic": cfg.strategy.magic,
        "session_now": {
            "active_session": sess.active_session,
            "entry_allowed": sess.entry_allowed,
            "block_reason": sess.block_reason,
        },
        "blackout_now": cfg.sessions.blackout_reason(now_s, cfg.run.market_close_timezone),
        "lanes": lanes_report,
    }


def scan_once(
    desk: Desk,
    tfs: list[str],
    now_s: float,
    *,
    warmup_fenced: set[tuple[str, str]],
) -> tuple[bool, list[dict[str, Any]]]:
    """Run one complete protective + Top-Down SMC + Mode 4 signal pass across all lanes.

    Returns `(needs_fast_poll, events_summary)`.
    """
    desk.check_account()
    desk.sync_closed_deals(now_s)
    owned_open = desk.reconcile_positions()
    events: list[dict[str, Any]] = []

    if desk.handle_kill_switch(owned_open):
        return False, [{"event": "kill_switch_active"}]

    needs_fast_poll = len(owned_open) > 0
    cfg = desk.cfg
    strat = cfg.strategy

    # Watch enabled symbols PLUS any unchecked symbol that still has open positions
    watch_symbols = list(dict.fromkeys([*desk.symbols.keys(), *(str(p.symbol) for p in owned_open)]))

    for bsym in watch_symbols:
        sym_entry = desk.symbols.get(bsym) or desk.managed_symbols.get(bsym)
        if sym_entry is None:
            continue
        sym_key, _sym_prof = sym_entry
        sym_strat = strat.for_symbol(sym_key)
        sym_sessions = cfg.sessions_for_symbol(sym_key)
        is_enabled_for_entry = bsym in desk.symbols

        tick = fetch_tick(desk.mt5, bsym)
        if not quote_is_fresh(tick, now_s, strat.limits.max_quote_age_s):
            continue
        live_bid = float(tick.bid)
        live_ask = float(tick.ask)

        for tf in tfs:
            step_s = TF_MINUTES[tf] * 60
            ltf = resolve_ltf_name(tf, sym_strat.line_reaction.ltf_timeframe)
            mid_ltf = resolve_mid_ltf_name(tf, sym_strat.line_reaction.mid_ltf_timeframe)
            htf = resolve_htf_name(tf, sym_strat.top_down.htf_timeframe)

            closed, forming = fetch_bars(desk.mt5, bsym, tf, 180, now_s)
            if forming is None or not closed:
                continue
            snap = compute_snapshot(closed, step_s, sym_strat.indicator)
            if snap is None or not snap.ready:
                continue

            ltf_sec = TF_MINUTES[ltf] * 60
            ltf_closed, ltf_forming = fetch_bars(desk.mt5, bsym, ltf, 80, now_s)
            ltf_mid_closed = None
            ltf_mid_forming = None
            if mid_ltf is not None:
                ltf_mid_closed, ltf_mid_forming = fetch_bars(desk.mt5, bsym, mid_ltf, 20, now_s)

            htf_closed = None
            htf_sec = 3600
            if htf is not None:
                htf_sec = TF_MINUTES[htf] * 60
                htf_closed, _ = fetch_bars(desk.mt5, bsym, htf, 120, now_s)

            h1_closed = None
            h4_closed = None
            if sym_strat.entry_mode == "sweep_reaction":
                h1_closed = closed if tf == "H1" else (htf_closed if htf == "H1" else fetch_bars(desk.mt5, bsym, "H1", 120, now_s)[0])
                if sym_strat.sweep_reaction.require_h4_alignment:
                    h4_closed = htf_closed if htf == "H4" else fetch_bars(desk.mt5, bsym, "H4", 60, now_s)[0]

            lane_key = (bsym, tf)
            st = desk.lane_state(bsym, tf)

            # Startup warmup fence: never replay historical signals from before bot attachment
            if lane_key not in warmup_fenced:
                st.last_closed_bar_t = snap.last_bar.t
                warmup_fenced.add(lane_key)

            new_parent_closed = snap.last_bar.t > st.last_closed_bar_t

            # 1. PROTECTIVE ACTIONS FIRST (always run even outside entry sessions or if symbol unchecked!)
            lane_positions = desk.open_positions_for_lane(owned_open, bsym, tf)
            for pos in list(lane_positions):
                t_id = int(pos.ticket)
                tracked = desk.tracked.get(t_id)
                if tracked is None:
                    continue
                p_act = evaluate_open_position_protection(
                    pos=tracked,
                    snap=snap,
                    ltf_closed=ltf_closed,
                    live_bid=live_bid,
                    live_ask=live_ask,
                    cfg=sym_strat,
                    new_parent_bar_closed=new_parent_closed,
                )
                if p_act.action != "HOLD":
                    desk.execute_protection(pos, p_act)
                    events.append(
                        {
                            "event": f"protection_{p_act.action.lower()}",
                            "symbol": bsym,
                            "tf": tf,
                            "ticket": t_id,
                            "reason": p_act.reason,
                        }
                    )
                    if p_act.action == "CLOSE":
                        owned_open = desk.reconcile_positions()
                        lane_positions = desk.open_positions_for_lane(owned_open, bsym, tf)
                        if (
                            "ema9" in p_act.reason
                            and sym_strat.line_reaction.enable_ema21_second_line
                            and snap.struct.bias == tracked.side
                        ):
                            st.arm_ema21_watch(tracked.side, snap.last_bar.t, f"post_exit_{p_act.reason}")

            if not is_enabled_for_entry:
                st.last_closed_bar_t = snap.last_bar.t
                continue

            # 2. TOP-DOWN SMC + M30 SWEEP / MODE 4 REACTION EVALUATION
            decision = step_lane_strategy(
                state=st,
                closed_bars=closed,
                forming_bar=forming,
                snap=snap,
                ltf_closed=ltf_closed,
                ltf_forming=ltf_forming,
                live_bid=live_bid,
                now_s=now_s,
                parent_bar_sec=step_s,
                cfg=sym_strat,
                has_open_position=len(lane_positions) > 0,
                ltf_mid_closed=ltf_mid_closed,
                ltf_mid_forming=ltf_mid_forming,
                htf_closed=htf_closed,
                htf_bar_sec=htf_sec,
                sessions_cfg=sym_sessions,
                market_tz=cfg.run.market_close_timezone,
                ltf_bar_sec=ltf_sec,
                live_ask=live_ask,
                h1_closed=h1_closed,
                h4_closed=h4_closed,
            )

            if st.phase in ("PENDING_EARLY_LTF", "AWAIT_CLOSE_FOR_NEXT_BAR", "PENDING_NEXT_OPEN_LTF", "WATCHING_EMA21"):
                needs_fast_poll = True

            if decision.action == "STATE_CHANGE":
                desk.emit(
                    "lane_state_change",
                    symbol=bsym,
                    tf=tf,
                    side="BUY" if decision.side == 1 else ("SELL" if decision.side == -1 else "NONE"),
                    zone=decision.zone,
                    phase=decision.phase_after,
                    timing_branch=decision.timing_branch,
                    reason=decision.reason,
                    session=decision.session,
                    regime=decision.regime,
                    trend_phase=decision.trend_phase,
                    swing_state=decision.swing_state,
                    pd_position=decision.pd_position,
                    pd_zone=decision.pd_zone,
                    confluence_score=decision.confluence_score,
                    confluence_tags=list(decision.confluence_tags),
                    mode4_reason=decision.mode4_reason,
                    ltf_struct_bias=decision.ltf_struct_bias,
                    ltf_ema_stack=decision.ltf_ema_stack,
                    momentum_decay_note=decision.momentum_decay_note,
                    fib_retrace=decision.fib.retrace_frac if decision.fib else None,
                )
                desk.persist()
                events.append(
                    {
                        "event": "state_change",
                        "symbol": bsym,
                        "tf": tf,
                        "phase": decision.phase_after,
                        "session": decision.session,
                        "pd_zone": decision.pd_zone,
                        "reason": decision.reason,
                    }
                )

            elif decision.action == "VETO":
                desk.emit(
                    "entry_vetoed",
                    symbol=bsym,
                    tf=tf,
                    side="BUY" if decision.side == 1 else ("SELL" if decision.side == -1 else "NONE"),
                    zone=decision.zone,
                    phase=decision.phase_after,
                    timing_branch=decision.timing_branch,
                    reason=decision.reason,
                    session=decision.session,
                    regime=decision.regime,
                    pd_position=decision.pd_position,
                    pd_zone=decision.pd_zone,
                    ltf_struct_bias=decision.ltf_struct_bias,
                    ltf_ema_stack=decision.ltf_ema_stack,
                    momentum_decay_note=decision.momentum_decay_note,
                )
                desk.persist()
                events.append(
                    {
                        "event": "veto",
                        "symbol": bsym,
                        "tf": tf,
                        "session": decision.session,
                        "reason": decision.reason,
                    }
                )

            elif decision.action == "ENTER":
                plan = desk.execute_entry(bsym, tf, decision, forming.t, now_s, owned_open)
                if plan is not None:
                    owned_open = desk.reconcile_positions()
                    events.append(
                        {
                            "event": "entry_filled" if desk.armed else "paper_entry_preview",
                            "symbol": bsym,
                            "tf": tf,
                            "side": "BUY" if plan.side == 1 else "SELL",
                            "zone": plan.zone,
                            "session": decision.session,
                            "pd_zone": decision.pd_zone,
                            "confluence_score": decision.confluence_score,
                            "confluence_tags": list(decision.confluence_tags),
                            "entry": plan.entry,
                            "sl": plan.sl,
                            "tp": plan.tp,
                            "reason": decision.reason,
                        }
                    )

    return needs_fast_poll, events


def run_scanner(
    mt5: Any,
    cfg: RootConfig,
    *,
    root_dir: Path,
    base_cfg: RootConfig | None = None,
    config_path: Path | None = None,
    armed: bool = False,
    selected_symbols: list[str] | None = None,
    selected_tfs: list[str] | None = None,
    poll_seconds: float = 1.5,
    fast_poll_seconds: float = 0.5,
    max_iterations: int | None = None,
    now_fn=time.time,
    sleep_fn=time.sleep,
) -> list[dict[str, Any]]:
    """Run the continuous M30 Sweep scanner loop (paper observer or armed demo).

    When `config_path` is provided, watches the sibling `config.journal.overrides.json`
    mtime on every cycle so edits saved in the local web journal (`127.0.0.1:8765`)
    hot-reload safely without restarting the scanner.
    """
    acct = account_check(
        mt5,
        cfg.run.mode,
        armed=armed,
        require_usd_hedging_demo=cfg.safety.require_usd_hedging_demo,
        allow_real_accounts=cfg.safety.allow_real_accounts,
    )
    acct_info = describe_account(mt5, acct, mt5.terminal_info())
    identity = (int(acct.login), str(acct.server))
    resolved = resolve_symbols(mt5, cfg, selected_symbols, check_lots=True)
    tfs = selected_tfs if selected_tfs else list(cfg.strategy.timeframes)
    rdir = account_runtime_dir(root_dir, identity[0], identity[1])

    desk = Desk(mt5, cfg, resolved, identity, rdir, armed=armed)
    desk.emit(
        "scanner_started",
        login=identity[0],
        server=identity[1],
        account_type=acct_info["account_type"],
        margin_mode=acct_info["margin_mode"],
        currency=acct_info["currency"],
        armed=armed,
        symbols=list(resolved.keys()),
        profiles={
            key: {"lots": prof.lots, "batch_count": prof.batch_count}
            for _b, (key, prof) in resolved.items()
        },
        timeframes=tfs,
        magic=cfg.strategy.magic,
        log_path=str(desk.log_path),
    )

    ov_path = resolve_overrides_path(cfg, config_path.resolve()) if config_path is not None else None
    ov_mtime_ns = ov_path.stat().st_mtime_ns if (ov_path is not None and ov_path.exists()) else -1
    reload_base = base_cfg if base_cfg is not None else cfg

    warmup_fenced: set[tuple[str, str]] = set()
    all_events: list[dict[str, Any]] = []
    iters = 0

    try:
        while max_iterations is None or iters < max_iterations:
            iters += 1

            # Check for live web-journal overrides change (hot reload)
            if ov_path is not None and ov_path.exists():
                try:
                    cur_mtime = ov_path.stat().st_mtime_ns
                except OSError:
                    cur_mtime = ov_mtime_ns
                if cur_mtime != ov_mtime_ns:
                    ov_mtime_ns = cur_mtime
                    try:
                        ov = load_overrides(ov_path)
                        new_cfg = apply_overrides(reload_base, ov)
                        target_keys = selected_symbols if selected_symbols is not None else list(new_cfg.strategy.enabled)
                        new_resolved = resolve_symbols(mt5, new_cfg, target_keys, check_lots=True)
                        desk.apply_hot_reload(new_cfg, new_resolved)
                        ev_reload = {
                            "event": "config_hot_reloaded",
                            "enabled": target_keys,
                            "max_total_positions": new_cfg.strategy.limits.max_total_positions,
                        }
                        all_events.append(ev_reload)
                        print(json.dumps(ev_reload), flush=True)
                    except Exception as exc:
                        desk.emit("config_hot_reload_failed", error=str(exc))

            now_s = float(now_fn())
            fast, evs = scan_once(desk, tfs, now_s, warmup_fenced=warmup_fenced)
            all_events.extend(evs)
            for ev in evs:
                print(json.dumps(ev), flush=True)
            if max_iterations is not None and iters >= max_iterations:
                break
            sleep_fn(fast_poll_seconds if fast else poll_seconds)
    except KeyboardInterrupt:
        desk.emit("scanner_stopped", reason="keyboard_interrupt")
    finally:
        desk.persist()

    return all_events
