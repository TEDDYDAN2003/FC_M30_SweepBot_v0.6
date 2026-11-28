"""Order execution desk, symbol resolver, position ownership, protection & JSONL audit log."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from .broker import (
    DemoSafetyError,
    account_check,
    account_order_lock,
    atomic_save_json,
    broker_snapshot,
    describe_account,
    filling_mode,
    quote_is_fresh,
    side_is_allowed,
)
from .config import RootConfig, SymbolProfile
from .orders import Grid, OrderBlock, OrderPlan, compute_line_reaction_plan
from .strategy import EntryZone, LaneState, ProtectionAction, StrategyDecision, TrackedPosition


_LR6_COMMENT_RE = re.compile(r"^LR6_([A-Z0-9]+)_(\d{6})_(\d+)of(\d+)$")


def make_batch_comment(tf_name: str, forming_bar_t: int, leg_idx: int, batch_size: int) -> str:
    """Build compact MT5-safe (<=31 char) comment encoding timeframe, bar tag & batch leg."""
    btag = f"{int(forming_bar_t) % 1_000_000:06d}"
    comment = f"LR6_{tf_name.upper()}_{btag}_{int(leg_idx)}of{int(batch_size)}"
    return comment[:31]


def parse_batch_comment(comment: str) -> dict[str, Any]:
    """Parse LR6 / LR5 / LR4 MT5 order/deal comment into structured batch metadata."""
    c = str(comment or "").strip()
    m = _LR6_COMMENT_RE.match(c)
    if m:
        return {
            "tf": m.group(1),
            "bar_tag": m.group(2),
            "batch_index": int(m.group(3)),
            "batch_size": int(m.group(4)),
            "zone": "SWEEP_EMA",
            "format": "LR6",
        }
    parts = c.split("_")
    if len(parts) >= 3 and parts[0] in ("LR4", "LR5"):
        zone_rest = "_".join(parts[2:])
        zone: EntryZone = (
            "SWEEP_EMA"
            if "SWEEP" in zone_rest
            else ("EMA21" if "EMA21" in zone_rest else ("OB_EMA9" if "OB_EMA9" in zone_rest else "EMA9"))
        )
        return {
            "tf": parts[1],
            "bar_tag": "",
            "batch_index": 1,
            "batch_size": 1,
            "zone": zone,
            "format": parts[0],
        }
    return {}


def resolve_symbols(
    mt5: Any,
    cfg: RootConfig,
    selected_keys: list[str] | None = None,
    *,
    check_lots: bool = True,
) -> dict[str, tuple[str, SymbolProfile]]:
    """Map enabled config keys to exact broker Market Watch symbol names (fail closed)."""
    infos = mt5.symbols_get()
    if infos is None:
        raise DemoSafetyError("Cannot read MT5 symbol catalogue (symbols_get returned None).")
    broker_names = {str(v.name) for v in infos}

    keys = selected_keys if selected_keys is not None else list(cfg.strategy.enabled)
    resolved: dict[str, tuple[str, SymbolProfile]] = {}

    for key in keys:
        if key not in cfg.strategy.symbols:
            raise DemoSafetyError(f"Unknown symbol key {key!r} (not in strategy.symbols).")
        profile = cfg.strategy.symbols[key]
        candidates = (
            {profile.broker_symbol}
            if profile.broker_symbol
            else {key, *profile.aliases}
        )
        matches = sorted(broker_names & candidates)
        if len(matches) != 1:
            raise DemoSafetyError(
                f"{key}: expected 1 broker symbol match, found {matches}. "
                f"Set strategy.symbols.{key}.broker_symbol explicitly."
            )
        bname = matches[0]
        if bname in resolved or not mt5.symbol_select(bname, True):
            raise DemoSafetyError(f"{key}: duplicate or unselectable broker symbol {bname!r}.")
        if check_lots:
            Grid.from_info(mt5.symbol_info(bname)).validate_volume(profile.lots)
        resolved[bname] = (key, profile)

    return resolved


def resolve_symbol_catalogue(
    mt5: Any,
    cfg: RootConfig,
) -> dict[str, str | None]:
    """Best-effort map of every config symbol key to its broker Market Watch symbol (or None)."""
    infos = mt5.symbols_get()
    if infos is None:
        return {k: None for k in cfg.strategy.symbols}
    broker_names = {str(v.name) for v in infos}
    out: dict[str, str | None] = {}
    for key, profile in cfg.strategy.symbols.items():
        candidates = (
            {profile.broker_symbol}
            if profile.broker_symbol
            else {key, *profile.aliases}
        )
        matches = sorted(broker_names & candidates)
        out[key] = matches[0] if len(matches) == 1 else None
    return out


def account_runtime_dir(root_dir: Path, login: int, server: str) -> Path:
    digest = hashlib.sha256(f"{login}:{server}".encode("utf-8")).hexdigest()[:12]
    return root_dir / "reports" / "lrbot_runtime" / digest


class Desk:
    """Manages state persistence, audit logging, order execution & protective exits."""

    def __init__(
        self,
        mt5: Any,
        cfg: RootConfig,
        symbols: dict[str, tuple[str, SymbolProfile]],
        identity: tuple[int, str],
        runtime_dir: Path,
        *,
        armed: bool,
    ) -> None:
        self.mt5 = mt5
        self.cfg = cfg
        self.strat = cfg.strategy
        self.symbols: dict[str, tuple[str, SymbolProfile]] = dict(symbols)
        # Keep managing any previously resolved symbol that still has open positions
        self.managed_symbols: dict[str, tuple[str, SymbolProfile]] = dict(symbols)
        self.identity = identity
        self.runtime_dir = runtime_dir
        self.armed = armed
        self.runtime_dir.mkdir(parents=True, exist_ok=True)

        self.kill_path = Path(cfg.safety.emergency_flatten_hotkey_file)
        self.lock_path = self.runtime_dir / "order.lock"

        acct_raw = mt5.account_info() if hasattr(mt5, "account_info") else None
        acct_desc = describe_account(mt5, acct_raw) if acct_raw is not None else {"account_type": "DEMO", "is_real": False}
        self.account_type: str = str(acct_desc["account_type"])
        self.is_real_account: bool = bool(acct_desc["is_real"])

        if armed:
            tag = "real" if self.is_real_account else "demo"
            self.state_path = self.runtime_dir / f"state_{tag}.json"
            self.log_path = self.runtime_dir / f"{tag}.jsonl"
        else:
            self.state_path = self.runtime_dir / "state_shadow.json"
            self.log_path = self.runtime_dir / "shadow.jsonl"

        self.state: dict[str, Any] = self._load_state()
        self.lanes: dict[tuple[str, str], LaneState] = {}
        self.tracked: dict[int, TrackedPosition] = {}
        self._restore_from_state()

    def apply_hot_reload(
        self,
        new_cfg: RootConfig,
        new_symbols: dict[str, tuple[str, SymbolProfile]],
    ) -> None:
        """Hot-reload updated checklist, lot sizes, batch counts & limits safely."""
        self.cfg = new_cfg
        self.strat = new_cfg.strategy
        self.symbols = dict(new_symbols)
        # Keep existing managed symbols for open-position protection, updated with fresh profiles
        updated_managed: dict[str, tuple[str, SymbolProfile]] = {}
        for bsym, (key, old_prof) in self.managed_symbols.items():
            updated_managed[bsym] = (key, new_cfg.strategy.symbols.get(key, old_prof))
        updated_managed.update(new_symbols)
        self.managed_symbols = updated_managed
        self.emit(
            "config_hot_reloaded",
            enabled=list(new_cfg.strategy.enabled),
            max_total_positions=new_cfg.strategy.limits.max_total_positions,
            daily_loss_usd=new_cfg.strategy.limits.daily_loss_usd,
            profiles={
                key: {"lots": prof.lots, "batch_count": prof.batch_count}
                for _b, (key, prof) in new_symbols.items()
            },
        )

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.exists():
            try:
                data = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError):
                pass
        return {"lanes": {}, "positions": {}, "seen_deals": {}, "daily_pnl": {}}

    def _restore_from_state(self) -> None:
        for key_str, raw in self.state.get("lanes", {}).items():
            if "|" in key_str and isinstance(raw, dict):
                sym, tf = key_str.split("|", 1)
                self.lanes[(sym, tf)] = LaneState.from_dict(raw)
        for t_str, raw in self.state.get("positions", {}).items():
            if isinstance(raw, dict):
                try:
                    tp = TrackedPosition(
                        ticket=int(t_str),
                        symbol=str(raw["symbol"]),
                        timeframe=str(raw["timeframe"]),
                        side=int(raw["side"]),
                        zone=raw["zone"],
                        entry_price=float(raw["entry_price"]),
                        initial_sl=float(raw["initial_sl"]),
                        tp=float(raw["tp"]),
                        entry_bar_t=int(raw["entry_bar_t"]),
                        entry_atr=float(raw["entry_atr"]),
                        best_favorable_px=float(raw.get("best_favorable_px", raw["entry_price"])),
                        breakeven_done=bool(raw.get("breakeven_done", False)),
                        sweep_level=float(raw.get("sweep_level", 0.0)),
                        batch_id=str(raw.get("batch_id", "")),
                        batch_index=int(raw.get("batch_index", 1)),
                        batch_size=int(raw.get("batch_size", 1)),
                    )
                    self.tracked[tp.ticket] = tp
                except (KeyError, ValueError, TypeError):
                    continue

    def persist(self) -> None:
        self.state["lanes"] = {
            f"{sym}|{tf}": st.to_dict() for (sym, tf), st in self.lanes.items()
        }
        self.state["positions"] = {
            str(t): {
                "symbol": p.symbol,
                "timeframe": p.timeframe,
                "side": p.side,
                "zone": p.zone,
                "entry_price": p.entry_price,
                "initial_sl": p.initial_sl,
                "tp": p.tp,
                "entry_bar_t": p.entry_bar_t,
                "entry_atr": p.entry_atr,
                "best_favorable_px": p.best_favorable_px,
                "breakeven_done": p.breakeven_done,
                "sweep_level": p.sweep_level,
                "batch_id": p.batch_id,
                "batch_index": p.batch_index,
                "batch_size": p.batch_size,
            }
            for t, p in self.tracked.items()
        }
        atomic_save_json(self.state_path, self.state)

    def emit(self, event: str, **fields: Any) -> dict[str, Any]:
        mode_lbl = (
            ("real_armed" if self.is_real_account else "demo_armed")
            if self.armed
            else "paper_observe"
        )
        record = {
            "ts_utc": datetime.now(timezone.utc).isoformat(),
            "mode": mode_lbl,
            "account_type": self.account_type,
            "event": event,
            **fields,
        }
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, default=str) + "\n")
        return record

    def lane_state(self, broker_symbol: str, tf_name: str) -> LaneState:
        key = (broker_symbol, tf_name)
        if key not in self.lanes:
            self.lanes[key] = LaneState()
        return self.lanes[key]

    def owned(self, pos: Any) -> bool:
        sym = str(getattr(pos, "symbol", ""))
        return (
            (sym in self.symbols or sym in self.managed_symbols)
            and int(getattr(pos, "magic", -1)) == self.strat.magic
        )

    def cash_fn(self, broker_symbol: str):
        def _calc(side: int, lots: float, entry: float, exit_px: float) -> float:
            otype = self.mt5.ORDER_TYPE_BUY if side == 1 else self.mt5.ORDER_TYPE_SELL
            return self.mt5.order_calc_profit(otype, broker_symbol, lots, entry, exit_px)

        return _calc

    def check_account(self) -> Any:
        return account_check(
            self.mt5,
            self.cfg.run.mode,
            self.armed,
            self.identity,
            require_usd_hedging_demo=self.cfg.safety.require_usd_hedging_demo,
            allow_real_accounts=self.cfg.safety.allow_real_accounts,
        )

    def reconcile_positions(self) -> list[Any]:
        """Return currently open bot-owned positions and retire closed ones from tracking."""
        positions, _orders = broker_snapshot(self.mt5)
        owned_open = [p for p in positions if self.owned(p)]
        open_tickets = {int(p.ticket) for p in owned_open}

        retired = [t for t in list(self.tracked) if t not in open_tickets]
        for t in retired:
            old = self.tracked.pop(t)
            self.emit(
                "position_closed_detected",
                ticket=t,
                symbol=old.symbol,
                tf=old.timeframe,
                side="BUY" if old.side == 1 else "SELL",
                zone=old.zone,
            )

        # Adopt any owned broker position missing from state (e.g. after clean restart)
        for p in owned_open:
            t = int(p.ticket)
            if t not in self.tracked:
                comment = str(getattr(p, "comment", ""))
                parsed = parse_batch_comment(comment)
                tf_guess = str(parsed.get("tf") or self.strat.timeframes[0])
                zone_guess: EntryZone = parsed.get("zone") or (
                    "SWEEP_EMA"
                    if "SWEEP" in comment
                    else ("EMA21" if "EMA21" in comment else ("OB_EMA9" if "OB_EMA9" in comment else "EMA9"))
                )
                side = 1 if int(p.type) == int(self.mt5.POSITION_TYPE_BUY) else -1
                btag = str(parsed.get("bar_tag") or "")
                bsize = int(parsed.get("batch_size") or 1)
                bidx = int(parsed.get("batch_index") or 1)
                bid_guess = f"ADOPT_{p.symbol}_{tf_guess}_{btag}" if btag else ""
                self.tracked[t] = TrackedPosition(
                    ticket=t,
                    symbol=str(p.symbol),
                    timeframe=tf_guess,
                    side=side,
                    zone=zone_guess,
                    entry_price=float(p.price_open),
                    initial_sl=float(p.sl),
                    tp=float(p.tp),
                    entry_bar_t=int(getattr(p, "time", 0)),
                    entry_atr=0.0,
                    batch_id=bid_guess,
                    batch_index=bidx,
                    batch_size=bsize,
                )

        if retired:
            self.persist()
        return owned_open

    def open_positions_for_lane(self, owned_open: list[Any], broker_symbol: str, tf_name: str) -> list[Any]:
        matched = []
        for p in owned_open:
            if str(p.symbol) != broker_symbol:
                continue
            tp = self.tracked.get(int(p.ticket))
            if tp is None or tp.timeframe == tf_name:
                matched.append(p)
        return matched

    def daily_loss_exceeded(self, now_s: float) -> bool:
        cap = self.strat.limits.daily_loss_usd
        if cap <= 0.0:
            return False
        day_key = datetime.fromtimestamp(now_s, timezone.utc).strftime("%Y-%m-%d")
        pnl = float(self.state.get("daily_pnl", {}).get(day_key, 0.0))
        return pnl <= -cap

    def sync_closed_deals(self, now_s: float) -> None:
        """Record realized broker deals for owned positions into JSONL and daily PnL."""
        since = int(self.state.get("deal_cursor", int(now_s) - 86400))
        deals = self.mt5.history_deals_get(
            datetime.fromtimestamp(since, timezone.utc),
            datetime.fromtimestamp(now_s + 1, timezone.utc),
        )
        if deals is None:
            return
        seen = self.state.setdefault("seen_deals", {})
        daily = self.state.setdefault("daily_pnl", {})
        changed = False
        for d in deals:
            dsym = str(getattr(d, "symbol", ""))
            if dsym not in self.symbols and dsym not in self.managed_symbols:
                continue
            if int(getattr(d, "magic", -1)) != self.strat.magic:
                continue
            if int(getattr(d, "entry", -1)) not in (
                int(self.mt5.DEAL_ENTRY_OUT),
                int(self.mt5.DEAL_ENTRY_OUT_BY),
            ):
                continue
            dticket = str(d.ticket)
            if dticket in seen:
                continue
            net = (
                float(getattr(d, "profit", 0.0))
                + float(getattr(d, "commission", 0.0))
                + float(getattr(d, "swap", 0.0))
                + float(getattr(d, "fee", 0.0))
            )
            day_key = datetime.fromtimestamp(int(d.time), timezone.utc).strftime("%Y-%m-%d")
            daily[day_key] = round(float(daily.get(day_key, 0.0)) + net, 4)
            seen[dticket] = int(d.time)
            self.emit(
                "broker_deal_closed",
                ticket=int(d.ticket),
                position_id=int(getattr(d, "position_id", 0)),
                symbol=str(d.symbol),
                volume=float(getattr(d, "volume", 0.0)),
                price=float(getattr(d, "price", 0.0)),
                net_usd=round(net, 2),
                day_pnl_usd=round(daily[day_key], 2),
            )
            changed = True
        self.state["deal_cursor"] = int(now_s) - 120
        if changed:
            self.persist()

    def handle_kill_switch(self, owned_open: list[Any]) -> bool:
        if not self.kill_path.exists():
            return False
        self.emit("kill_switch_detected", path=str(self.kill_path), open_positions=len(owned_open))
        if self.armed:
            for p in owned_open:
                self.close_position(p, reason="kill_switch_emergency_flatten")
        return True

    def close_position(self, pos: Any, *, reason: str) -> bool:
        ticket = int(pos.ticket)
        symbol = str(pos.symbol)
        side = 1 if int(pos.type) == int(self.mt5.POSITION_TYPE_BUY) else -1
        if not self.armed:
            self.emit(
                "paper_close_preview",
                ticket=ticket,
                symbol=symbol,
                side="BUY" if side == 1 else "SELL",
                reason=reason,
            )
            return False

        self.check_account()
        info = self.mt5.symbol_info(symbol)
        tick = self.mt5.symbol_info_tick(symbol)
        if info is None or tick is None:
            self.emit("close_failed", ticket=ticket, symbol=symbol, reason="missing_info_or_tick")
            return False

        close_type = self.mt5.ORDER_TYPE_SELL if side == 1 else self.mt5.ORDER_TYPE_BUY
        close_px = float(tick.bid) if side == 1 else float(tick.ask)
        req = {
            "action": self.mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(pos.volume),
            "type": close_type,
            "position": ticket,
            "price": close_px,
            "deviation": self.strat.limits.deviation_points,
            "magic": self.strat.magic,
            "comment": f"LR4_EXIT_{reason[:18]}",
            "type_time": self.mt5.ORDER_TIME_GTC,
            "type_filling": filling_mode(self.mt5, info),
        }
        with account_order_lock(self.lock_path):
            res = self.mt5.order_send(req)
        ok = res is not None and int(getattr(res, "retcode", -1)) == int(self.mt5.TRADE_RETCODE_DONE)
        self.emit(
            "position_closed" if ok else "close_failed",
            ticket=ticket,
            symbol=symbol,
            reason=reason,
            price=close_px,
            retcode=int(getattr(res, "retcode", -1)) if res is not None else None,
            comment=str(getattr(res, "comment", "")) if res is not None else "none",
        )
        if ok:
            self.tracked.pop(ticket, None)
            self.persist()
        return ok

    def modify_position_sl(self, pos: Any, new_sl: float, *, reason: str) -> bool:
        ticket = int(pos.ticket)
        symbol = str(pos.symbol)
        info = self.mt5.symbol_info(symbol)
        if info is None:
            return False
        grid = Grid.from_info(info)
        side = 1 if int(pos.type) == int(self.mt5.POSITION_TYPE_BUY) else -1
        snapped = grid.snap(new_sl, up=(side == -1))

        # Never widen SL
        cur_sl = float(pos.sl)
        if cur_sl > 0.0:
            if side == 1 and snapped <= cur_sl:
                return False
            if side == -1 and snapped >= cur_sl:
                return False

        if not self.armed:
            self.emit("paper_move_sl_preview", ticket=ticket, symbol=symbol, new_sl=snapped, reason=reason)
            return False

        req = {
            "action": self.mt5.TRADE_ACTION_SLTP,
            "symbol": symbol,
            "position": ticket,
            "sl": snapped,
            "tp": float(pos.tp),
            "magic": self.strat.magic,
        }
        with account_order_lock(self.lock_path):
            res = self.mt5.order_send(req)
        ok = res is not None and int(getattr(res, "retcode", -1)) == int(self.mt5.TRADE_RETCODE_DONE)
        self.emit(
            "position_sl_modified" if ok else "modify_sl_failed",
            ticket=ticket,
            symbol=symbol,
            new_sl=snapped,
            reason=reason,
            retcode=int(getattr(res, "retcode", -1)) if res is not None else None,
        )
        if ok and ticket in self.tracked:
            self.tracked[ticket].breakeven_done = True
            self.persist()
        return ok

    def execute_protection(self, pos: Any, action: ProtectionAction) -> bool:
        if action.action == "CLOSE":
            return self.close_position(pos, reason=action.reason)
        if action.action == "MOVE_SL" and action.new_sl is not None:
            return self.modify_position_sl(pos, action.new_sl, reason=action.reason)
        return False

    def execute_entry(
        self,
        broker_symbol: str,
        tf_name: str,
        decision: StrategyDecision,
        forming_bar_t: int,
        now_s: float,
        owned_open: list[Any],
    ) -> OrderPlan | None:
        if broker_symbol not in self.symbols:
            self.emit("entry_blocked", symbol=broker_symbol, tf=tf_name, reason="symbol_not_enabled")
            return None

        key, sym_cfg = self.symbols[broker_symbol]
        sym_strat = self.strat.for_symbol(key)
        sym_sessions = self.cfg.sessions_for_symbol(key)
        side_str = "BUY" if decision.side == 1 else "SELL"
        requested_batch = max(1, int(sym_cfg.batch_count))
        batch_id = f"B{int(forming_bar_t)}_{key}_{tf_name.upper()}_{side_str}"

        # Per-symbol Session & Blackout Gate (e.g. XAUUSD 24h vs EURUSD/AUDUSD London+NY)
        sess = sym_sessions.evaluate_session(now_s, self.cfg.run.market_close_timezone)
        if not sess.entry_allowed:
            self.emit(
                "entry_blocked",
                symbol=broker_symbol,
                symbol_key=key,
                tf=tf_name,
                side=side_str,
                session=sess.active_session,
                reason=sess.block_reason or "outside_trading_session",
            )
            return None

        if self.daily_loss_exceeded(now_s):
            self.emit("entry_blocked", symbol=broker_symbol, symbol_key=key, tf=tf_name, side=side_str, reason="daily_loss_limit_reached")
            return None

        remaining_slots = self.strat.limits.max_total_positions - len(owned_open)
        if remaining_slots <= 0:
            self.emit("entry_blocked", symbol=broker_symbol, symbol_key=key, tf=tf_name, side=side_str, reason="max_total_positions_reached")
            return None

        if len(self.open_positions_for_lane(owned_open, broker_symbol, tf_name)) >= self.strat.limits.max_positions_per_lane:
            self.emit("entry_blocked", symbol=broker_symbol, symbol_key=key, tf=tf_name, side=side_str, reason="max_lane_positions_reached")
            return None

        effective_batch = min(requested_batch, remaining_slots)

        info = self.mt5.symbol_info(broker_symbol)
        tick = self.mt5.symbol_info_tick(broker_symbol)
        if info is None or not quote_is_fresh(tick, now_s, self.strat.limits.max_quote_age_s):
            self.emit("entry_blocked", symbol=broker_symbol, symbol_key=key, tf=tf_name, side=side_str, reason="stale_or_missing_quote")
            return None

        if not side_is_allowed(self.mt5, info, side_str):
            self.emit("entry_blocked", symbol=broker_symbol, symbol_key=key, tf=tf_name, side=side_str, reason="symbol_trade_mode_disallows_side")
            return None

        try:
            grid = Grid.from_info(info)
            plan = compute_line_reaction_plan(
                grid=grid,
                side=decision.side,
                zone=decision.zone,
                lots=sym_cfg.lots,
                bid=float(tick.bid),
                ask=float(tick.ask),
                ema_slow=decision.ema_slow_live,
                touch_extreme=decision.touch_extreme,
                atr=decision.atr,
                risk_cfg=sym_strat.risk,
                sym_cfg=sym_cfg,
                cash_fn=self.cash_fn(broker_symbol),
                draw_on_liquidity=decision.draw_on_liquidity,
            )
        except OrderBlock as exc:
            self.emit("entry_blocked", symbol=broker_symbol, symbol_key=key, tf=tf_name, side=side_str, reason=str(exc))
            return None

        audit = {
            "batch_id": batch_id,
            "requested_batch_count": requested_batch,
            "batch_size": effective_batch,
            "batch_clamped": effective_batch < requested_batch,
            "total_lots": round(plan.lots * effective_batch, 8),
            "symbol": broker_symbol,
            "symbol_key": key,
            "tf": tf_name,
            "side": side_str,
            "zone": decision.zone,
            "timing_branch": decision.timing_branch,
            "reason": decision.reason,
            "session": decision.session or sess.active_session,
            "regime": decision.regime,
            "trend_phase": decision.trend_phase,
            "swing_state": decision.swing_state,
            "pd_position": decision.pd_position,
            "pd_zone": decision.pd_zone,
            "confluence_score": decision.confluence_score,
            "confluence_tags": list(decision.confluence_tags),
            "mode4_reason": decision.mode4_reason,
            "draw_on_liquidity": decision.draw_on_liquidity,
            "sweep_level": decision.sweep_level,
            "entry_mode": sym_strat.entry_mode,
            "tp_rr": sym_strat.risk.tp_rr,
            "breakeven_rr": sym_strat.risk.breakeven_rr,
            "sweep_lookback_bars": sym_strat.sweep_reaction.sweep_lookback_bars,
            "ltf_struct_bias": decision.ltf_struct_bias,
            "ltf_ema_stack": decision.ltf_ema_stack,
            "momentum_decay_note": decision.momentum_decay_note,
            "fib_retrace": decision.fib.retrace_frac if decision.fib else None,
            "fib_nearest": decision.fib.nearest_fib if decision.fib else None,
            "plan": asdict(plan),
        }

        if not self.armed:
            self.emit("paper_entry_preview", **audit)
            self.persist()
            return plan

        # Armed DEMO batch execution — re-verify safety inside OS lock before sending legs 1..N
        self.check_account()
        otype = self.mt5.ORDER_TYPE_BUY if decision.side == 1 else self.mt5.ORDER_TYPE_SELL
        fill_mode = filling_mode(self.mt5, info)
        filled_tickets: list[int] = []
        rejected_count = 0
        first_filled_plan: OrderPlan | None = None

        with account_order_lock(self.lock_path):
            # Re-verify lane & total slot occupancy ONCE right before firing the batch
            live_pos, _ = broker_snapshot(self.mt5)
            live_owned = [p for p in live_pos if self.owned(p)]
            if len(self.open_positions_for_lane(live_owned, broker_symbol, tf_name)) >= self.strat.limits.max_positions_per_lane:
                self.emit("entry_blocked", symbol=broker_symbol, symbol_key=key, tf=tf_name, side=side_str, reason="lane_occupied_inside_lock")
                return None

            live_slots = self.strat.limits.max_total_positions - len(live_owned)
            if live_slots <= 0:
                self.emit("entry_blocked", symbol=broker_symbol, symbol_key=key, tf=tf_name, side=side_str, reason="max_total_positions_inside_lock")
                return None
            run_count = min(effective_batch, live_slots)

            for leg_idx in range(1, run_count + 1):
                leg_plan = plan
                if leg_idx > 1:
                    fresh_tick = self.mt5.symbol_info_tick(broker_symbol)
                    if not quote_is_fresh(fresh_tick, now_s, self.strat.limits.max_quote_age_s):
                        rejected_count += 1
                        self.emit(
                            "order_rejected",
                            **{
                                **audit,
                                "batch_index": leg_idx,
                                "batch_size": run_count,
                                "retcode": None,
                                "broker_comment": "stale_quote_during_batch",
                            },
                        )
                        continue
                    try:
                        leg_plan = compute_line_reaction_plan(
                            grid=grid,
                            side=decision.side,
                            zone=decision.zone,
                            lots=sym_cfg.lots,
                            bid=float(fresh_tick.bid),
                            ask=float(fresh_tick.ask),
                            ema_slow=decision.ema_slow_live,
                            touch_extreme=decision.touch_extreme,
                            atr=decision.atr,
                            risk_cfg=sym_strat.risk,
                            sym_cfg=sym_cfg,
                            cash_fn=self.cash_fn(broker_symbol),
                            draw_on_liquidity=decision.draw_on_liquidity,
                        )
                    except OrderBlock as exc:
                        rejected_count += 1
                        self.emit(
                            "order_rejected",
                            **{
                                **audit,
                                "batch_index": leg_idx,
                                "batch_size": run_count,
                                "retcode": None,
                                "broker_comment": f"batch_leg_blocked:{exc}",
                            },
                        )
                        continue

                req = {
                    "action": self.mt5.TRADE_ACTION_DEAL,
                    "symbol": broker_symbol,
                    "volume": leg_plan.lots,
                    "type": otype,
                    "price": leg_plan.entry,
                    "sl": leg_plan.sl,
                    "tp": leg_plan.tp,
                    "deviation": self.strat.limits.deviation_points,
                    "magic": self.strat.magic,
                    "comment": make_batch_comment(tf_name, forming_bar_t, leg_idx, run_count),
                    "type_time": self.mt5.ORDER_TIME_GTC,
                    "type_filling": fill_mode,
                }
                res = self.mt5.order_send(req)
                ok = res is not None and int(getattr(res, "retcode", -1)) == int(self.mt5.TRADE_RETCODE_DONE)
                if not ok:
                    rejected_count += 1
                    self.emit(
                        "order_rejected",
                        **{
                            **audit,
                            "batch_index": leg_idx,
                            "batch_size": run_count,
                            "retcode": int(getattr(res, "retcode", -1)) if res is not None else None,
                            "broker_comment": str(getattr(res, "comment", "")) if res is not None else "none",
                        },
                    )
                    continue

                ticket = int(getattr(res, "order", 0) or getattr(res, "deal", 0))
                fill_px = float(getattr(res, "price", 0.0) or leg_plan.entry)
                self.tracked[ticket] = TrackedPosition(
                    ticket=ticket,
                    symbol=broker_symbol,
                    timeframe=tf_name,
                    side=decision.side,
                    zone=decision.zone,
                    entry_price=fill_px,
                    initial_sl=leg_plan.sl,
                    tp=leg_plan.tp,
                    entry_bar_t=forming_bar_t,
                    entry_atr=decision.atr,
                    sweep_level=decision.sweep_level,
                    batch_id=batch_id,
                    batch_index=leg_idx,
                    batch_size=run_count,
                )
                filled_tickets.append(ticket)
                if first_filled_plan is None:
                    first_filled_plan = leg_plan
                self.emit(
                    "order_filled",
                    **{
                        **audit,
                        "plan": asdict(leg_plan),
                        "ticket": ticket,
                        "fill_price": fill_px,
                        "batch_index": leg_idx,
                        "batch_size": run_count,
                        "mt5_comment": req["comment"],
                    },
                )

        if filled_tickets:
            self.emit(
                "batch_completed",
                batch_id=batch_id,
                symbol=broker_symbol,
                symbol_key=key,
                tf=tf_name,
                side=side_str,
                requested_batch_count=requested_batch,
                filled_count=len(filled_tickets),
                rejected_count=rejected_count,
                tickets=filled_tickets,
                lots_per_entry=plan.lots,
                total_filled_lots=round(plan.lots * len(filled_tickets), 8),
            )
            self.persist()
            return first_filled_plan
        return None
