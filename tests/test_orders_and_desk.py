"""Tests for broker tick grid, spread-adjusted stops, paper/demo desk execution, KILL switch & preflight."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
import json
import pytest

from lrbot.broker import DemoSafetyError
from lrbot.config import RiskConfig, RootConfig, SymbolProfile, load_config
from lrbot.orders import Grid, OrderBlock, compute_line_reaction_plan, spread_adjusted_stop
from lrbot.terminal import run_preflight, run_scanner


def _symbol_info(name: str, *, tick: float = 0.01, digits: int = 2, stops_level: int = 5):
    return SimpleNamespace(
        name=name,
        trade_tick_size=tick,
        point=tick,
        digits=digits,
        trade_stops_level=stops_level,
        trade_freeze_level=0,
        volume_min=0.01,
        volume_max=100.0,
        volume_step=0.01,
        trade_mode=4,  # SYMBOL_TRADE_MODE_FULL
        filling_mode=2,  # IOC
    )


class MockMT5:
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_REAL = 2
    ACCOUNT_MARGIN_MODE_RETAIL_HEDGING = 2
    SYMBOL_TRADE_MODE_DISABLED = 0
    SYMBOL_TRADE_MODE_LONGONLY = 1
    SYMBOL_TRADE_MODE_SHORTONLY = 2
    SYMBOL_TRADE_MODE_CLOSEONLY = 3
    SYMBOL_FILLING_FOK = 1
    SYMBOL_FILLING_IOC = 2
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    POSITION_TYPE_BUY = 0
    POSITION_TYPE_SELL = 1
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_SLTP = 6
    ORDER_TIME_GTC = 0
    TRADE_RETCODE_DONE = 10009
    DEAL_ENTRY_OUT = 1
    DEAL_ENTRY_OUT_BY = 3
    TIMEFRAME_M1 = 1
    TIMEFRAME_M3 = 3
    TIMEFRAME_M5 = 5
    TIMEFRAME_M15 = 15
    TIMEFRAME_M30 = 30
    TIMEFRAME_H1 = 60
    TIMEFRAME_H4 = 240

    def __init__(self, *, trade_mode=0, currency="USD"):
        self._acct = SimpleNamespace(
            login=81991395,
            server="Exness-MT5Trial10",
            currency=currency,
            equity=10_000.0,
            trade_mode=trade_mode,
            margin_mode=self.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING,
            trade_allowed=True,
            trade_expert=True,
        )
        self._term = SimpleNamespace(connected=True, trade_allowed=True)
        self._infos = {
            "GBPJPYm": _symbol_info("GBPJPYm", tick=0.001, digits=3, stops_level=10),
            "XAUUSDm": _symbol_info("XAUUSDm", tick=0.01, digits=2, stops_level=10),
        }
        self._ticks = {}
        self._rates = {}
        self.positions = []
        self.orders = []
        self.sent_requests = []
        self._next_ticket = 50001

    def initialize(self, **kwargs):
        return True

    def shutdown(self):
        return True

    def account_info(self):
        return self._acct

    def terminal_info(self):
        return self._term

    def symbols_get(self):
        return list(self._infos.values())

    def symbol_select(self, name, enable):
        return name in self._infos

    def symbol_info(self, name):
        return self._infos.get(name)

    def symbol_info_tick(self, name):
        return self._ticks.get(name)

    def copy_rates_from_pos(self, name, period, pos, count):
        data = self._rates.get((name, period), [])
        if not data:
            return None
        return data[-count:]

    def positions_get(self):
        return list(self.positions)

    def orders_get(self):
        return list(self.orders)

    def history_deals_get(self, dt_from, dt_to):
        return []

    def order_calc_profit(self, otype, symbol, lots, entry, exit_px):
        mult = 100.0 if "XAU" in symbol else 650.0
        sign = 1.0 if otype == self.ORDER_TYPE_BUY else -1.0
        return sign * (exit_px - entry) * lots * mult

    def order_send(self, req):
        self.sent_requests.append(dict(req))
        if req["action"] == self.TRADE_ACTION_DEAL and "position" not in req:
            t = self._next_ticket
            self._next_ticket += 1
            ptype = self.POSITION_TYPE_BUY if req["type"] == self.ORDER_TYPE_BUY else self.POSITION_TYPE_SELL
            self.positions.append(
                SimpleNamespace(
                    ticket=t,
                    symbol=req["symbol"],
                    magic=req["magic"],
                    type=ptype,
                    volume=req["volume"],
                    price_open=req["price"],
                    sl=req["sl"],
                    tp=req["tp"],
                    comment=req.get("comment", ""),
                    time=1_700_000_000,
                )
            )
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=t, deal=t, price=req["price"], comment="done")
        if req["action"] == self.TRADE_ACTION_DEAL and "position" in req:
            tid = req["position"]
            self.positions = [p for p in self.positions if p.ticket != tid]
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=tid, deal=tid, price=req["price"], comment="closed")
        if req["action"] == self.TRADE_ACTION_SLTP:
            for p in self.positions:
                if p.ticket == req["position"]:
                    p.sl = req["sl"]
                    p.tp = req["tp"]
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=req["position"], comment="modified")
        return SimpleNamespace(retcode=10013, comment="unsupported")


def test_grid_illegal_lot_and_spread_adjusted_sell_stop():
    grid = Grid.from_info(_symbol_info("XAUUSDm", tick=0.01, digits=2))
    assert grid.validate_volume(0.10) == 0.10
    with pytest.raises(OrderBlock, match="illegal_lot_size"):
        grid.validate_volume(0.123)

    # SELL stop adds spread ONCE for Ask trigger; BUY stop does not
    sell_sl, sell_buf = spread_adjusted_stop(grid, -1, raw_chart_sl=4420.00, bid=4410.00, ask=4410.30)
    assert sell_sl == 4420.30
    assert abs(sell_buf - 0.30) < 1e-9

    buy_sl, buy_buf = spread_adjusted_stop(grid, 1, raw_chart_sl=4400.00, bid=4410.00, ask=4410.30)
    assert buy_sl == 4400.00
    assert buy_buf == 0.0


def test_compute_plan_rr_and_cash_usd_modes():
    grid = Grid.from_info(_symbol_info("XAUUSDm", tick=0.01, digits=2))
    sym = SymbolProfile(aliases=["XAUUSDm"], lots=0.10, target_usd=15.0, pip_size=0.01, max_spread=0.50)
    cash_fn = lambda side, lots, entry, exit_px: side * (exit_px - entry) * lots * 100.0

    # RR mode (1.5R) with line-invalidation SL beyond EMA 21
    plan_rr = compute_line_reaction_plan(
        grid=grid, side=-1, zone="EMA9", lots=0.10,
        bid=4410.00, ask=4410.20, ema_slow=4418.00, touch_extreme=4415.00,
        atr=6.00, risk_cfg=RiskConfig(tp_mode="rr", tp_rr=1.50), sym_cfg=sym, cash_fn=cash_fn,
    )
    assert plan_rr.sl > 4418.00  # strictly beyond Slow EMA 21 + buffer + spread!
    assert plan_rr.tp < plan_rr.entry
    assert abs(plan_rr.rr_ratio - 1.50) < 0.02

    # Cash USD mode ($15 base + $2 spread = $17 gross)
    plan_cash = compute_line_reaction_plan(
        grid=grid, side=-1, zone="EMA9", lots=0.10,
        bid=4410.00, ask=4410.20, ema_slow=4418.00, touch_extreme=4415.00,
        atr=6.00, risk_cfg=RiskConfig(tp_mode="cash_usd"), sym_cfg=sym, cash_fn=cash_fn,
    )
    assert plan_cash.reward_usd is not None and plan_cash.reward_usd >= 17.0


def _build_mock_downtrend_rates(end_t: int, n: int = 84):
    """Clean bearish BOS wave in LDN_NY_OVERLAP locking fresh guard (LH) -> leg_tip (LL)."""
    rows = []
    px = 214.0
    tail = [-0.20, -0.20, -0.20, -0.18, -0.12, +0.16]
    t0 = end_t - (n + len(tail)) * 900
    for i in range(n):
        delta = -0.15 if (i % 14) < 10 else +0.16
        o, c = px, px + delta
        rows.append({"time": t0 + i * 900, "open": o, "high": max(o, c) + 0.04, "low": min(o, c) - 0.04, "close": c, "tick_volume": 120})
        px = c
    for k, delta in enumerate(tail):
        o, c = px, px + delta
        rows.append({"time": t0 + (n + k) * 900, "open": o, "high": max(o, c) + 0.03, "low": min(o, c) - 0.03, "close": c, "tick_volume": 140})
        px = c
    return rows


def test_config_yaml_loads_and_preflight_and_paper_vs_armed_demo_and_kill_switch(tmp_path: Path):
    from datetime import datetime, timezone

    repo_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    cfg = load_config(repo_cfg).model_copy(deep=True)
    assert cfg.run.mode == "paper"
    assert cfg.strategy.magic == 26112840
    # Attach a test-only GBPJPY profile for the M15 synthetic fixture below
    cfg.strategy.symbols["GBPJPY"] = SymbolProfile(
        aliases=["GBPJPYm"],
        lots=0.05,
        pip_size=0.01,
        max_spread=0.04,
        use_session_filter=True,
        allowed_sessions=["LONDON", "LDN_NY_OVERLAP"],
    )

    # Prepare MockMT5 with clean downtrend on GBPJPYm M15 during London/NY Overlap (2026-06-10 14:00 UTC)
    mt = MockMT5()
    overlap_t = int(datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc).timestamp())
    m15_closed = _build_mock_downtrend_rates(overlap_t, 84)
    bar_t = m15_closed[-1]["time"] + 900

    # Compute exact EMA 9 from closed bars to craft a live touch + LTF bearish rejection
    from lrbot.indicators import Bar, compute_snapshot

    bars_obj = [Bar(r["time"], r["open"], r["high"], r["low"], r["close"]) for r in m15_closed]
    snap = compute_snapshot(bars_obj, 900, cfg.strategy.indicator)
    assert snap is not None and snap.trend_dir == -1
    ef = snap.ema_fast

    # Tick 1 (min 4): wick into Premium (>= 55%) touching EMA 9; Tick 2 (min 6): bearish M1 rejection below EMA 9
    eq = 0.5 * (snap.struct.guard.price + snap.struct.leg_tip.price)
    touch_h = max(ef + 0.02, eq + 0.06)
    forming_touch = {"time": bar_t, "open": m15_closed[-1]["close"], "high": touch_h, "low": m15_closed[-1]["close"] - 0.02, "close": ef - 0.01, "tick_volume": 40}
    mt._rates[("GBPJPYm", mt.TIMEFRAME_M15)] = [*m15_closed, forming_touch]
    mt._rates[("GBPJPYm", mt.TIMEFRAME_M1)] = []
    mt._ticks["GBPJPYm"] = SimpleNamespace(bid=ef - 0.01, ask=ef + 0.01, time_msc=(bar_t + 240) * 1000)

    # 1. Read-only Preflight works cleanly & reports Top-Down Session + Regime + SMC!
    pre = run_preflight(mt, cfg, selected_symbols=["GBPJPY"], selected_tfs=["M15"], now_fn=lambda: bar_t + 240)
    assert pre["status"] == "ok"
    assert pre["session_now"]["active_session"] == "LDN_NY_OVERLAP"
    assert pre["session_now"]["entry_allowed"] is True
    assert pre["lanes"][0]["broker_symbol"] == "GBPJPYm"
    assert pre["lanes"][0]["struct_bias"] == "BEAR"
    assert pre["lanes"][0]["regime"] == "DOWNTREND"
    assert mt.sent_requests == []

    # 2. Paper observer mode: arming on paper config MUST fail closed!
    with pytest.raises(DemoSafetyError, match="run.mode: demo"):
        run_scanner(mt, cfg, root_dir=tmp_path, armed=True, selected_symbols=["GBPJPY"], max_iterations=1, now_fn=lambda: bar_t + 240, sleep_fn=lambda _: None)

    # 3. Armed DEMO execution end-to-end (touch -> LTF confirm -> order_send -> KILL switch flatten!)
    demo_cfg = cfg.model_copy(deep=True)
    demo_cfg.run.mode = "demo"
    demo_cfg.strategy.entry_mode = "line_reaction"
    demo_cfg.safety.emergency_flatten_hotkey_file = str(tmp_path / "KILL")
    demo_cfg.sessions.maintenance_start = None
    demo_cfg.sessions.maintenance_end = None
    demo_cfg.sessions.rollover_blackout = None

    # Add a foreign position (moneyprinterbot magic 26111825) to prove KILL NEVER touches it!
    mt.positions.append(
        SimpleNamespace(
            ticket=99999, symbol="GBPJPYm", magic=26111825, type=mt.POSITION_TYPE_BUY,
            volume=0.10, price_open=209.0, sl=208.0, tp=211.0, comment="HULL", time=bar_t,
        )
    )

    step_clock = [bar_t + 240]

    def adv_sleep(_sec):
        # Advance to minute 6 with confirmed bearish M1 rejection below EMA 9
        step_clock[0] = bar_t + 360
        rej_bid = ef - 0.15 * snap.atr
        mt._ticks["GBPJPYm"] = SimpleNamespace(bid=rej_bid, ask=rej_bid + 0.02, time_msc=step_clock[0] * 1000)
        mt._rates[("GBPJPYm", mt.TIMEFRAME_M15)][-1]["close"] = rej_bid
        mt._rates[("GBPJPYm", mt.TIMEFRAME_M15)][-1]["low"] = rej_bid - 0.01
        mt._rates[("GBPJPYm", mt.TIMEFRAME_M1)] = [
            {"time": bar_t + 300, "open": ef - 0.005, "high": ef + 0.01, "low": rej_bid - 0.01, "close": rej_bid, "tick_volume": 30},
            {"time": bar_t + 360, "open": rej_bid, "high": rej_bid + 0.01, "low": rej_bid - 0.02, "close": rej_bid - 0.01, "tick_volume": 10},
        ]

    events = run_scanner(
        mt, demo_cfg, root_dir=tmp_path, armed=True,
        selected_symbols=["GBPJPY"], selected_tfs=["M15"],
        max_iterations=2, now_fn=lambda: step_clock[0], sleep_fn=adv_sleep,
    )
    assert any(e["event"] == "entry_filled" and e["side"] == "SELL" and e["zone"] == "EMA9" for e in events)
    assert len(mt.sent_requests) == 1
    sent = mt.sent_requests[0]
    assert sent["magic"] == 26112840
    assert sent["sl"] > sent["price"] and sent["tp"] < sent["price"]
    assert len(mt.positions) == 2  # 1 foreign + 1 ours

    # Activate KILL file -> flattens ONLY our magic 26112840 position, leaves foreign 26111825 untouched!
    (tmp_path / "KILL").write_text("STOP", encoding="utf-8")
    run_scanner(
        mt, demo_cfg, root_dir=tmp_path, armed=True,
        selected_symbols=["GBPJPY"], selected_tfs=["M15"],
        max_iterations=1, now_fn=lambda: step_clock[0] + 1, sleep_fn=lambda _: None,
    )
    assert len(mt.positions) == 1
    assert mt.positions[0].magic == 26111825

    # Verify JSONL audit log recorded every lifecycle event cleanly
    logs = list((tmp_path / "reports").rglob("demo.jsonl"))
    assert len(logs) == 1
    records = [json.loads(line) for line in logs[0].read_text(encoding="utf-8").splitlines()]
    ev_names = {r["event"] for r in records}
    assert {"scanner_started", "lane_state_change", "order_filled", "kill_switch_detected", "position_closed"} <= ev_names
