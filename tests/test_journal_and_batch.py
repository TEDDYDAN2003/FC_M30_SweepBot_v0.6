"""End-to-end tests for v0.6.0 M30 batch execution, hot-reload overrides, SQLite MT5 journal & HTTP API."""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace
from urllib.request import Request, urlopen

import pytest

from lrbot.config import load_config
from lrbot.desk import Desk, make_batch_comment, parse_batch_comment, resolve_symbols
from lrbot.journal_db import JournalStore
from lrbot.journal_server import JournalService, make_handler
from lrbot.overrides import JournalOverrides, SymbolOverride, apply_overrides, load_effective_config, save_overrides
from lrbot.strategy import StrategyDecision
from lrbot.terminal import run_scanner


def _sym_info(name: str, *, tick: float = 0.01, digits: int = 2, vmin: float = 0.01, vmax: float = 100.0, vstep: float = 0.01):
    return SimpleNamespace(
        name=name,
        trade_tick_size=tick,
        point=tick,
        digits=digits,
        trade_stops_level=10,
        trade_freeze_level=0,
        volume_min=vmin,
        volume_max=vmax,
        volume_step=vstep,
        trade_mode=4,
        filling_mode=1,
    )


class RichMockMT5:
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_CONTEST = 1
    ACCOUNT_TRADE_MODE_REAL = 2
    ACCOUNT_MARGIN_MODE_RETAIL_NETTING = 0
    ACCOUNT_MARGIN_MODE_EXCHANGE = 1
    ACCOUNT_MARGIN_MODE_RETAIL_HEDGING = 2
    SYMBOL_TRADE_MODE_DISABLED = 0
    SYMBOL_TRADE_MODE_LONGONLY = 1
    SYMBOL_TRADE_MODE_SHORTONLY = 2
    SYMBOL_TRADE_MODE_CLOSEONLY = 3
    SYMBOL_TRADE_MODE_FULL = 4
    ORDER_FILLING_FOK = 0
    ORDER_FILLING_IOC = 1
    ORDER_FILLING_RETURN = 2
    ORDER_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TIME_GTC = 0
    POSITION_TYPE_BUY = 0
    POSITION_TYPE_SELL = 1
    TRADE_ACTION_DEAL = 1
    TRADE_ACTION_SLTP = 6
    TRADE_RETCODE_DONE = 10009
    DEAL_ENTRY_IN = 0
    DEAL_ENTRY_OUT = 1
    DEAL_ENTRY_INOUT = 2
    DEAL_ENTRY_OUT_BY = 3
    TIMEFRAME_M1 = 1
    TIMEFRAME_M5 = 5
    TIMEFRAME_M15 = 15
    TIMEFRAME_M30 = 30
    TIMEFRAME_H1 = 60
    TIMEFRAME_H4 = 240

    def __init__(self) -> None:
        self._acct = SimpleNamespace(
            login=90012345,
            server="Exness-MT5Trial8",
            name="Exness M30 Demo",
            currency="USD",
            balance=10000.0,
            equity=10045.0,
            profit=45.0,
            margin=120.0,
            margin_free=9925.0,
            leverage=500,
            trade_mode=self.ACCOUNT_TRADE_MODE_DEMO,
            margin_mode=self.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING,
            trade_allowed=True,
            trade_expert=True,
        )
        self._infos = {
            "XAUUSDm": _sym_info("XAUUSDm", tick=0.01, digits=2),
            "EURUSDm": _sym_info("EURUSDm", tick=0.00001, digits=5),
            "AUDUSDm": _sym_info("AUDUSDm", tick=0.00001, digits=5),
        }
        now_ms = int(time.time() * 1000)
        self._ticks = {
            "XAUUSDm": SimpleNamespace(bid=3250.00, ask=3250.20, time_msc=now_ms),
            "EURUSDm": SimpleNamespace(bid=1.10500, ask=1.10510, time_msc=now_ms),
            "AUDUSDm": SimpleNamespace(bid=0.66500, ask=0.66512, time_msc=now_ms),
        }
        self._rates: dict[tuple[str, int], list[dict]] = {}
        self.positions: list[Any] = []
        self.deals: list[Any] = []
        self.sent_requests: list[dict] = []
        self._next_ticket = 50000
        self._next_deal = 80000

    def initialize(self, **kwargs):
        return True

    def shutdown(self):
        return True

    def last_error(self):
        return (1, "ok")

    def account_info(self):
        return self._acct

    def terminal_info(self):
        return SimpleNamespace(connected=True, trade_allowed=True)

    def symbols_get(self):
        return list(self._infos.values())

    def symbol_select(self, name, enable=True):
        return name in self._infos

    def symbol_info(self, name):
        return self._infos.get(name)

    def symbol_info_tick(self, name):
        return self._ticks.get(name)

    def copy_rates_from_pos(self, symbol, tf_const, start, count):
        return self._rates.get((symbol, tf_const), [])[-count:]

    def positions_get(self):
        return tuple(self.positions)

    def orders_get(self):
        return ()

    def history_deals_get(self, *args, **kwargs):
        if "position" in kwargs:
            pid = int(kwargs["position"])
            return tuple(d for d in self.deals if int(d.position_id) == pid)
        return tuple(self.deals)

    def order_calc_profit(self, otype, symbol, lots, entry, exit_px):
        mult = 100.0 if "XAU" in symbol else 100000.0
        sign = 1.0 if otype == self.ORDER_TYPE_BUY else -1.0
        return round(sign * (exit_px - entry) * lots * mult, 2)

    def order_send(self, req):
        self.sent_requests.append(dict(req))
        if req["action"] == self.TRADE_ACTION_DEAL:
            if "position" in req:
                pid = int(req["position"])
                self.positions = [p for p in self.positions if int(p.ticket) != pid]
                return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=pid, deal=self._next_deal, price=req["price"], comment="closed")
            self._next_ticket += 1
            self._next_deal += 1
            t = self._next_ticket
            p_type = self.POSITION_TYPE_BUY if req["type"] == self.ORDER_TYPE_BUY else self.POSITION_TYPE_SELL
            now_s = int(time.time())
            self.positions.append(
                SimpleNamespace(
                    ticket=t,
                    symbol=req["symbol"],
                    type=p_type,
                    volume=req["volume"],
                    price_open=req["price"],
                    price_current=req["price"],
                    sl=req["sl"],
                    tp=req["tp"],
                    profit=0.0,
                    swap=0.0,
                    magic=req["magic"],
                    comment=req["comment"],
                    time=now_s,
                )
            )
            self.deals.append(
                SimpleNamespace(
                    ticket=self._next_deal,
                    order=t,
                    position_id=t,
                    symbol=req["symbol"],
                    magic=req["magic"],
                    entry=self.DEAL_ENTRY_IN,
                    type=req["type"],
                    volume=req["volume"],
                    price=req["price"],
                    profit=0.0,
                    commission=-0.35,
                    swap=0.0,
                    fee=0.0,
                    reason=3,
                    time=now_s,
                    comment=req["comment"],
                )
            )
            return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, order=t, deal=self._next_deal, price=req["price"], comment="filled")
        return SimpleNamespace(retcode=self.TRADE_RETCODE_DONE, comment="ok")

    def close_position_with_deal(self, ticket: int, exit_px: float, *, close_vol: float | None = None, reason: int = 5, close_time: int | None = None):
        pos = next(p for p in self.positions if int(p.ticket) == ticket)
        vol = float(close_vol if close_vol is not None else pos.volume)
        side = 1 if pos.type == self.POSITION_TYPE_BUY else -1
        gross = self.order_calc_profit(self.ORDER_TYPE_BUY if side == 1 else self.ORDER_TYPE_SELL, pos.symbol, vol, pos.price_open, exit_px)
        self._next_deal += 1
        ct = int(close_time if close_time is not None else time.time() + 120)
        self.deals.append(
            SimpleNamespace(
                ticket=self._next_deal,
                order=self._next_deal,
                position_id=ticket,
                symbol=pos.symbol,
                magic=pos.magic,
                entry=self.DEAL_ENTRY_OUT,
                type=self.ORDER_TYPE_SELL if side == 1 else self.ORDER_TYPE_BUY,
                volume=vol,
                price=exit_px,
                profit=gross,
                commission=-0.35,
                swap=-0.10,
                fee=0.0,
                reason=reason,
                time=ct,
                comment="[tp]" if reason == 5 else "[sl]",
            )
        )
        rem = round(float(pos.volume) - vol, 8)
        if rem <= 1e-6:
            self.positions = [p for p in self.positions if int(p.ticket) != ticket]
        else:
            pos.volume = rem


def test_per_symbol_m30_config_and_overrides(tmp_path: Path):
    repo_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    cfg = load_config(repo_cfg)
    assert cfg.strategy.entry_mode == "sweep_reaction"
    assert cfg.strategy.timeframes == ["M30"]
    assert cfg.strategy.enabled == ["XAUUSD", "EURUSD"]

    # Exness per-symbol overrides verified
    xau_strat = cfg.strategy.for_symbol("XAUUSD")
    eur_strat = cfg.strategy.for_symbol("EURUSD")
    assert xau_strat.sweep_reaction.sweep_lookback_bars == 10
    assert xau_strat.risk.tp_rr == 2.25
    assert xau_strat.risk.breakeven_rr == 1.0
    assert cfg.sessions_for_symbol("XAUUSD").trading_sessions.enabled is True
    assert cfg.sessions_for_symbol("XAUUSD").trading_sessions.allowed_sessions == [
        "ASIA",
        "LONDON",
        "LDN_NY_OVERLAP",
    ]
    assert eur_strat.sweep_reaction.sweep_lookback_bars == 12
    assert eur_strat.risk.tp_rr == 1.75
    assert eur_strat.risk.breakeven_rr == 0.0
    assert cfg.sessions_for_symbol("EURUSD").trading_sessions.enabled is True
    assert cfg.sessions_for_symbol("EURUSD").trading_sessions.allowed_sessions == [
        "LONDON",
        "LDN_NY_OVERLAP",
    ]
    # Unsupported indices, crypto & retired pairs are excluded from the catalogue
    assert list(cfg.strategy.symbols.keys()) == ["XAUUSD", "EURUSD", "AUDUSD", "USDCAD", "EURJPY"]
    for removed in ("US30", "NAS100", "BTCUSD", "GBPUSD", "USDJPY", "GBPJPY", "XAGUSD"):
        assert removed not in cfg.strategy.symbols

    # Stale override files referencing removed symbols load gracefully without crashing
    stale_ov = JournalOverrides(enabled_symbols=["XAUUSD", "US30"])
    eff_stale = apply_overrides(cfg, stale_ov)
    assert eff_stale.strategy.enabled == ["XAUUSD"]

    # Sibling overrides save/apply without touching YAML
    ov_path = tmp_path / "config.journal.overrides.json"
    ov = JournalOverrides(
        enabled_symbols=["XAUUSD", "EURUSD", "AUDUSD"],
        max_total_positions=25,
        daily_loss_usd=400.0,
        symbols={
            "XAUUSD": SymbolOverride(lots=0.03, batch_count=5),
            "EURUSD": SymbolOverride(lots=0.08, batch_count=3),
        },
    )
    save_overrides(ov_path, ov, cfg)
    eff = apply_overrides(cfg, ov)
    assert eff.strategy.enabled == ["XAUUSD", "EURUSD", "AUDUSD"]
    assert eff.strategy.symbols["XAUUSD"].lots == 0.03
    assert eff.strategy.symbols["XAUUSD"].batch_count == 5
    assert eff.strategy.symbols["EURUSD"].batch_count == 3
    assert eff.strategy.limits.max_total_positions == 25
    assert eff.strategy.limits.daily_loss_usd == 400.0

    # Fail-closed on empty checklist
    with pytest.raises(ValueError, match="at least 1 symbol"):
        save_overrides(ov_path, JournalOverrides(enabled_symbols=[]), cfg)


def test_five_entry_batch_execution_and_realtime_sqlite_journal(tmp_path: Path):
    repo_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    cfg = load_config(repo_cfg).model_copy(deep=True)
    cfg.run.mode = "demo"
    cfg.sessions.maintenance_start = None
    cfg.sessions.maintenance_end = None
    cfg.sessions.rollover_blackout = None
    cfg.strategy.symbols["XAUUSD"].lots = 0.02
    cfg.strategy.symbols["XAUUSD"].batch_count = 5
    cfg.strategy.limits.max_total_positions = 20

    mt = RichMockMT5()
    now_s = float(int(datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc).timestamp()))
    mt._ticks["XAUUSDm"] = SimpleNamespace(bid=3250.00, ask=3250.20, time_msc=int(now_s * 1000))

    resolved = resolve_symbols(mt, cfg, ["XAUUSD"])
    desk = Desk(mt, cfg, resolved, (90012345, "Exness-MT5Trial8"), tmp_path / "rt", armed=True)

    decision = StrategyDecision(
        action="ENTER",
        side=1,
        zone="SWEEP_EMA",
        timing_branch="m30_sweep_close",
        reason="sweep_buy_confirmed",
        touch_extreme=3244.00,
        ema_fast_live=3249.50,
        ema_slow_live=3247.00,
        atr=5.0,
        sweep_level=3245.50,
        session="LDN_NY_OVERLAP",
    )

    # Execute 1 signal -> MUST place 5 separate market orders with compact LR6 comments!
    bar_t = int(now_s)
    plan = desk.execute_entry("XAUUSDm", "M30", decision, bar_t, now_s, [])
    assert plan is not None
    assert len(mt.sent_requests) == 5
    assert len(mt.positions) == 5
    assert len(desk.tracked) == 5

    comments = [r["comment"] for r in mt.sent_requests]
    assert all(len(c) <= 31 for c in comments)
    assert comments[0].endswith("_1of5")
    assert comments[4].endswith("_5of5")
    parsed0 = parse_batch_comment(comments[0])
    assert parsed0["tf"] == "M30" and parsed0["batch_index"] == 1 and parsed0["batch_size"] == 5

    batch_ids = {tp.batch_id for tp in desk.tracked.values()}
    assert len(batch_ids) == 1
    shared_bid = next(iter(batch_ids))

    # A second signal while the batch is open MUST be blocked by lane occupancy
    blocked = desk.execute_entry("XAUUSDm", "M30", decision, bar_t + 1800, now_s + 1800, mt.positions)
    assert blocked is None
    assert len(mt.positions) == 5

    # Real-time Journal sync tests:
    store = JournalStore(tmp_path / "journal_db")
    tickets = [int(p.ticket) for p in mt.positions]

    # 1. Partial exit on ticket 0 (0.01 of 0.02 closed) -> MUST NOT appear in closed tickets yet!
    mt.close_position_with_deal(tickets[0], 3255.00, close_vol=0.01, reason=5, close_time=int(now_s + 300))
    res1 = store.sync_from_mt5(
        mt,
        magic=cfg.strategy.magic,
        account_login=90012345,
        account_server="Exness-MT5Trial8",
        broker_to_key={"XAUUSDm": "XAUUSD"},
        demo_log_path=desk.log_path,
        now_s=now_s + 305,
    )
    assert res1["new_closed_tickets"] == 0
    assert len(store.read_ledger()["tickets"]) == 0

    # 2. Finish closing ticket 0 + tickets 1..3 (4 of 5 closed; 1 still open -> setup is PARTIAL_OPEN)
    mt.close_position_with_deal(tickets[0], 3260.00, close_vol=0.01, reason=5, close_time=int(now_s + 600))
    for t in tickets[1:4]:
        mt.close_position_with_deal(t, 3264.00, reason=5, close_time=int(now_s + 700))

    res2 = store.sync_from_mt5(
        mt,
        magic=cfg.strategy.magic,
        account_login=90012345,
        account_server="Exness-MT5Trial8",
        broker_to_key={"XAUUSDm": "XAUUSD"},
        demo_log_path=desk.log_path,
        now_s=now_s + 705,
    )
    assert res2["new_closed_tickets"] == 4
    led2 = store.read_ledger()
    assert len(led2["tickets"]) == 4
    assert led2["setups"][0]["status"] == "PARTIAL_OPEN"
    # setups.csv only exports CLOSED setups!
    with store.setups_csv.open("r", encoding="utf-8") as fh:
        assert len(list(csv.DictReader(fh))) == 0

    # Save a user note on ticket 0 and verify it persists after ticket 4 closes & re-syncs
    store.set_ticket_note(tickets[0], "Clean M30 sweep off H1 bullish trend")

    # 3. Close 5th leg -> batch becomes CLOSED and exports atomically to tickets.csv & setups.csv!
    mt.close_position_with_deal(tickets[4], 3265.00, reason=5, close_time=int(now_s + 900))
    res3 = store.sync_from_mt5(
        mt,
        magic=cfg.strategy.magic,
        account_login=90012345,
        account_server="Exness-MT5Trial8",
        broker_to_key={"XAUUSDm": "XAUUSD"},
        demo_log_path=desk.log_path,
        now_s=now_s + 905,
    )
    assert res3["new_closed_tickets"] == 1
    led3 = store.read_ledger()
    assert led3["kpis"]["closed_tickets"] == 5
    assert led3["kpis"]["completed_setups"] == 1
    assert led3["kpis"]["win_rate"] == 100.0
    assert led3["kpis"]["net_pnl"] > 0
    assert led3["setups"][0]["batch_id"] == shared_bid
    assert led3["setups"][0]["status"] == "CLOSED"
    assert led3["setups"][0]["closed_legs"] == 5
    assert led3["setups"][0]["total_lots"] == pytest.approx(0.10)
    t0_row = next(r for r in led3["tickets"] if r["position_id"] == tickets[0])
    assert t0_row["note"] == "Clean M30 sweep off H1 bullish trend"

    with store.tickets_csv.open("r", encoding="utf-8") as fh:
        assert len(list(csv.DictReader(fh))) == 5
    with store.setups_csv.open("r", encoding="utf-8") as fh:
        srows = list(csv.DictReader(fh))
        assert len(srows) == 1
        assert srows[0]["batch_id"] == shared_bid


def test_http_journal_server_api_end_to_end(tmp_path: Path):
    # Copy config.yaml into tmp_path so overrides/data stay isolated
    repo_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    local_cfg = tmp_path / "config.yaml"
    local_cfg.write_text(repo_cfg.read_text(encoding="utf-8"), encoding="utf-8")

    mt = RichMockMT5()
    svc = JournalService(local_cfg, mt5_module=mt, auto_import_mt5=False)
    svc.poll_once(force_bias=True)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc))
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()

    base = f"http://127.0.0.1:{port}"
    try:
        # 1. GET / serves offline institutional HTML UI (sidebar, theme switcher, dashboards)
        with urlopen(f"{base}/") as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "FC M30 Sweep Desk" in html
            assert 'class="sidebar"' in html
            assert '[data-theme="light"]' in html
            assert 'id="view-overview"' in html
            assert 'id="sessionAdvisory"' in html
            assert "Batch Entries" in html

        # 2. GET /api/snapshot returns live MT5 account & clean 5-symbol Gold/FX checklist
        with urlopen(f"{base}/api/snapshot") as resp:
            snap = json.loads(resp.read().decode("utf-8"))
            assert snap["mt5"]["connected"] is True
            assert snap["mt5"]["account"]["login"] == 90012345
            assert len(snap["symbols"]) == 5

        # 3. POST /api/config updates checklist to XAUUSD (batch=5, lots=0.04) + AUDUSD (batch=2)
        payload = json.dumps(
            {
                "enabled_symbols": ["XAUUSD", "AUDUSD"],
                "max_total_positions": 25,
                "daily_loss_usd": 300.0,
                "symbols": {
                    "XAUUSD": {"lots": 0.04, "batch_count": 5},
                    "AUDUSD": {"lots": 0.06, "batch_count": 2},
                },
            }
        ).encode("utf-8")
        req = Request(f"{base}/api/config", data=payload, headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(req) as resp:
            out = json.loads(resp.read().decode("utf-8"))
            assert out["ok"] is True
            xau = next(r for r in out["snapshot"]["symbols"] if r["symbol_key"] == "XAUUSD")
            assert xau["enabled"] is True
            assert xau["batch_count"] == 5
            assert xau["lots"] == 0.04
            assert xau["total_batch_lots"] == pytest.approx(0.20)

        # Verify load_effective_config sees the saved overrides immediately
        _, eff, ov_path, _ = load_effective_config(local_cfg)
        assert ov_path.exists()
        assert eff.strategy.enabled == ["XAUUSD", "AUDUSD"]
        assert eff.strategy.symbols["XAUUSD"].batch_count == 5

        # 4. POST /api/bot/kill toggles KILL_SWITCH on & off
        req_k = Request(f"{base}/api/bot/kill", data=b'{"active": true}', headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(req_k) as resp:
            assert json.loads(resp.read().decode("utf-8"))["kill_switch_active"] is True
        req_k2 = Request(f"{base}/api/bot/kill", data=b'{"active": false}', headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(req_k2) as resp:
            assert json.loads(resp.read().decode("utf-8"))["kill_switch_active"] is False

        # 5. CSV exports return 200
        with urlopen(f"{base}/api/export/tickets.csv") as resp:
            assert resp.status == 200
            assert "position_id" in resp.read().decode("utf-8")
        with urlopen(f"{base}/api/export/setups.csv") as resp:
            assert resp.status == 200
            assert "batch_id" in resp.read().decode("utf-8")

        # 6. POST /api/config/reset clears overrides cleanly
        req_r = Request(f"{base}/api/config/reset", data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(req_r) as resp:
            out = json.loads(resp.read().decode("utf-8"))
            assert out["ok"] is True
            assert not ov_path.exists()
    finally:
        httpd.shutdown()
        httpd.server_close()
        svc.shutdown()


def test_hot_reload_and_unchecked_open_position_stays_owned(tmp_path: Path):
    repo_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    local_cfg = tmp_path / "config.yaml"
    local_cfg.write_text(repo_cfg.read_text(encoding="utf-8"), encoding="utf-8")

    mt = RichMockMT5()
    base_cfg, eff_cfg, ov_path, _ = load_effective_config(local_cfg)

    # Open an existing EURUSD position BEFORE user unchecks EURUSD via overrides!
    mt.positions.append(
        SimpleNamespace(
            ticket=77701,
            symbol="EURUSDm",
            type=mt.POSITION_TYPE_BUY,
            volume=0.05,
            price_open=1.10400,
            price_current=1.10500,
            sl=1.10200,
            tp=1.10800,
            profit=5.0,
            swap=0.0,
            magic=eff_cfg.strategy.magic,
            comment=make_batch_comment("M30", 1780001400, 1, 2),
            time=int(time.time()),
        )
    )

    step = {"i": 0}

    def _sleep(_s):
        step["i"] += 1
        if step["i"] == 1:
            # User unchecks EURUSD and sets XAUUSD to batch_count=4 while scanner is running!
            save_overrides(
                ov_path,
                JournalOverrides(
                    enabled_symbols=["XAUUSD"],
                    symbols={"XAUUSD": SymbolOverride(lots=0.03, batch_count=4)},
                ),
                base_cfg,
            )

    events = run_scanner(
        mt,
        eff_cfg,
        root_dir=tmp_path,
        base_cfg=base_cfg,
        config_path=local_cfg,
        armed=False,
        max_iterations=2,
        sleep_fn=_sleep,
    )
    assert any(ev.get("event") == "config_hot_reloaded" and ev.get("enabled") == ["XAUUSD"] for ev in events)


def test_preflight_and_armed_execution_work_on_both_demo_and_real_accounts(tmp_path: Path):
    from lrbot.broker import DemoSafetyError, account_check
    from lrbot.terminal import run_preflight

    repo_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    live_cfg = load_config(repo_cfg).model_copy(deep=True)
    live_cfg.run.mode = "live"
    live_cfg.sessions.maintenance_start = None
    live_cfg.sessions.maintenance_end = None
    live_cfg.sessions.rollover_blackout = None
    live_cfg.strategy.symbols["XAUUSD"].lots = 0.02
    live_cfg.strategy.symbols["XAUUSD"].batch_count = 3

    now_s = float(int(datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc).timestamp()))

    # --- 1. DEMO account preflight & execution ---
    mt_demo = RichMockMT5()
    mt_demo._ticks["XAUUSDm"] = SimpleNamespace(bid=3250.00, ask=3250.20, time_msc=int(now_s * 1000))
    mt_demo._ticks["EURUSDm"] = SimpleNamespace(bid=1.10500, ask=1.10510, time_msc=int(now_s * 1000))

    pf_demo = run_preflight(mt_demo, live_cfg, selected_symbols=["XAUUSD", "EURUSD"], now_fn=lambda: now_s)
    assert pf_demo["status"] == "ok"
    assert pf_demo["account"]["account_type"] == "DEMO"
    assert pf_demo["account"]["is_demo"] is True
    assert pf_demo["account"]["is_real"] is False
    assert pf_demo["account"]["ready_to_trade"] is True
    assert pf_demo["can_execute_live"] is True
    assert pf_demo["warnings"] == []

    # --- 2. REAL account preflight (Exness-MT5Real14, Hedging) ---
    mt_real = RichMockMT5()
    mt_real._acct = SimpleNamespace(
        login=77889900,
        server="Exness-MT5Real14",
        name="Exness Real Live",
        company="Exness Technologies Ltd",
        currency="USD",
        balance=5000.0,
        equity=5025.0,
        profit=25.0,
        margin=50.0,
        margin_free=4975.0,
        leverage=500,
        trade_mode=mt_real.ACCOUNT_TRADE_MODE_REAL,
        margin_mode=mt_real.ACCOUNT_MARGIN_MODE_RETAIL_HEDGING,
        trade_allowed=True,
        trade_expert=True,
    )
    mt_real._ticks["XAUUSDm"] = SimpleNamespace(bid=3250.00, ask=3250.20, time_msc=int(now_s * 1000))
    mt_real._ticks["EURUSDm"] = SimpleNamespace(bid=1.10500, ask=1.10510, time_msc=int(now_s * 1000))

    pf_real = run_preflight(mt_real, live_cfg, selected_symbols=["XAUUSD", "EURUSD"], now_fn=lambda: now_s)
    assert pf_real["status"] == "ok"
    assert pf_real["account"]["account_type"] == "REAL"
    assert pf_real["account"]["is_real"] is True
    assert pf_real["account"]["is_demo"] is False
    assert pf_real["account"]["ready_to_trade"] is True
    assert pf_real["can_execute_live"] is True
    assert pf_real["warnings"] == []

    # --- 3. Armed 3-ticket batch execution on REAL account works without hesitation ---
    resolved_real = resolve_symbols(mt_real, live_cfg, ["XAUUSD"])
    desk_real = Desk(mt_real, live_cfg, resolved_real, (77889900, "Exness-MT5Real14"), tmp_path / "rt_real", armed=True)
    assert desk_real.is_real_account is True
    assert desk_real.log_path.name == "real.jsonl"
    assert desk_real.state_path.name == "state_real.json"

    decision = StrategyDecision(
        action="ENTER",
        side=1,
        zone="SWEEP_EMA",
        timing_branch="m30_sweep_close",
        reason="sweep_buy_confirmed",
        touch_extreme=3244.00,
        ema_fast_live=3249.50,
        ema_slow_live=3247.00,
        atr=5.0,
        sweep_level=3245.50,
        session="LDN_NY_OVERLAP",
    )
    plan = desk_real.execute_entry("XAUUSDm", "M30", decision, int(now_s), now_s, [])
    assert plan is not None
    assert len(mt_real.sent_requests) == 3
    assert len(mt_real.positions) == 3

    # --- 4. REAL Netting account STILL passes preflight cleanly (non-blocking warning only) ---
    mt_real._acct.margin_mode = mt_real.ACCOUNT_MARGIN_MODE_RETAIL_NETTING
    pf_net = run_preflight(mt_real, live_cfg, selected_symbols=["XAUUSD"], now_fn=lambda: now_s)
    assert pf_net["status"] == "ok"
    assert pf_net["account"]["margin_mode"] == "NETTING"
    assert any("NETTING" in w for w in pf_net["warnings"])

    # --- 5. JournalService connects cleanly to REAL account and reports REAL badge ---
    local_cfg = tmp_path / "config.live.local.yaml"
    local_cfg.write_text(
        repo_cfg.read_text(encoding="utf-8").replace("mode: paper", "mode: live", 1),
        encoding="utf-8",
    )
    svc = JournalService(local_cfg, mt5_module=mt_real, auto_import_mt5=False)
    try:
        svc.poll_once(force_bias=True)
        snap = svc.build_snapshot()
        assert snap["mt5"]["connected"] is True
        assert snap["mt5"]["account"]["account_type"] == "REAL"
        assert snap["mt5"]["account"]["is_real"] is True
        assert snap["mt5"]["account"]["login"] == 77889900
    finally:
        svc.shutdown()

    # --- 6. Mid-session silent account swap STILL fails closed safely ---
    with pytest.raises(DemoSafetyError, match="MT5 account changed"):
        account_check(mt_real, "live", True, identity=(90012345, "Exness-MT5Trial8"))


def test_per_symbol_session_dropdown_and_live_do_not_trade_advisory(tmp_path: Path):
    import re
    from lrbot.sessions import build_session_advisory

    repo_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    cfg = load_config(repo_cfg)
    tz = cfg.run.market_close_timezone

    # 1. Verify exact per-symbol session gating across all major windows (Wednesday 2026-06-10, BST/EDT)
    ts_asia = datetime(2026, 6, 10, 3, 0, tzinfo=timezone.utc).timestamp()       # Asia
    ts_london = datetime(2026, 6, 10, 9, 0, tzinfo=timezone.utc).timestamp()     # London
    ts_overlap = datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc).timestamp()   # LDN-NY Overlap
    ts_post_ldn = datetime(2026, 6, 10, 18, 0, tzinfo=timezone.utc).timestamp()  # Post-London NY afternoon
    ts_rollover = datetime(2026, 6, 10, 22, 30, tzinfo=timezone.utc).timestamp() # Rollover blackout
    ts_weekend = datetime(2026, 6, 13, 12, 0, tzinfo=timezone.utc).timestamp()   # Saturday

    # Asia: XAUUSD allowed; FX majors blocked
    assert cfg.sessions_for_symbol("XAUUSD").evaluate_session(ts_asia, tz).entry_allowed is True
    assert cfg.sessions_for_symbol("EURUSD").evaluate_session(ts_asia, tz).entry_allowed is False
    assert cfg.sessions_for_symbol("AUDUSD").evaluate_session(ts_asia, tz).entry_allowed is False
    assert cfg.sessions_for_symbol("USDCAD").evaluate_session(ts_asia, tz).entry_allowed is False
    assert cfg.sessions_for_symbol("EURJPY").evaluate_session(ts_asia, tz).entry_allowed is False

    # London-NY Overlap: all supported Gold & FX symbols allowed
    assert cfg.sessions_for_symbol("XAUUSD").evaluate_session(ts_overlap, tz).entry_allowed is True
    assert cfg.sessions_for_symbol("EURUSD").evaluate_session(ts_overlap, tz).entry_allowed is True
    assert cfg.sessions_for_symbol("AUDUSD").evaluate_session(ts_overlap, tz).entry_allowed is True

    # Post-London NY: ALL supported Gold & FX symbols blocked by default
    assert cfg.sessions_for_symbol("XAUUSD").evaluate_session(ts_post_ldn, tz).entry_allowed is False
    assert cfg.sessions_for_symbol("EURUSD").evaluate_session(ts_post_ldn, tz).entry_allowed is False
    assert cfg.sessions_for_symbol("AUDUSD").evaluate_session(ts_post_ldn, tz).entry_allowed is False

    # Daily Rollover: ALL symbols blocked
    assert cfg.sessions_for_symbol("XAUUSD").evaluate_session(ts_rollover, tz).entry_allowed is False
    assert cfg.sessions_for_symbol("EURUSD").evaluate_session(ts_rollover, tz).entry_allowed is False

    # 2. Live Journal dropdown presets + save + reset round-trip
    local_cfg = tmp_path / "config.live.local.yaml"
    local_cfg.write_text(repo_cfg.read_text(encoding="utf-8"), encoding="utf-8")
    svc = JournalService(local_cfg, mt5_module=None, auto_import_mt5=False)
    try:
        snap0 = svc.build_snapshot()
        assert len(snap0["session_presets"]) >= 6
        assert "session_advisory" in snap0
        by_sym0 = {r["symbol_key"]: r for r in snap0["symbols"]}
        assert list(by_sym0.keys()) == ["XAUUSD", "EURUSD", "AUDUSD", "USDCAD", "EURJPY"]
        assert by_sym0["XAUUSD"]["session_preset"] == "ASIA_LONDON_OVERLAP"
        assert by_sym0["XAUUSD"]["default_session_preset"] == "ASIA_LONDON_OVERLAP"
        assert by_sym0["EURUSD"]["session_preset"] == "LONDON_OVERLAP"
        assert by_sym0["AUDUSD"]["session_preset"] == "LONDON_OVERLAP"
        assert by_sym0["USDCAD"]["session_preset"] == "LONDON_OVERLAP"
        assert by_sym0["EURJPY"]["session_preset"] == "LONDON_OVERLAP"

        # User changes EURUSD -> OVERLAP_ONLY and XAUUSD -> ALL_24H from dropdown
        snap1 = svc.update_config(
            {
                "enabled_symbols": ["XAUUSD", "EURUSD"],
                "symbols": {
                    "XAUUSD": {"session_preset": "ALL_24H"},
                    "EURUSD": {"session_preset": "OVERLAP_ONLY"},
                },
            }
        )
        by_sym1 = {r["symbol_key"]: r for r in snap1["symbols"]}
        assert by_sym1["XAUUSD"]["session_preset"] == "ALL_24H"
        assert by_sym1["XAUUSD"]["use_session_filter"] is False
        assert by_sym1["XAUUSD"]["default_session_preset"] == "ASIA_LONDON_OVERLAP"
        assert by_sym1["EURUSD"]["session_preset"] == "OVERLAP_ONLY"
        assert by_sym1["EURUSD"]["allowed_sessions"] == ["LDN_NY_OVERLAP"]
        assert by_sym1["EURUSD"]["default_session_preset"] == "LONDON_OVERLAP"

        # Verify persisted effective config honors the dropdown change
        assert svc.eff_cfg.sessions_for_symbol("EURUSD").evaluate_session(ts_london, tz).entry_allowed is False
        assert svc.eff_cfg.sessions_for_symbol("EURUSD").evaluate_session(ts_overlap, tz).entry_allowed is True
        assert svc.eff_cfg.sessions_for_symbol("XAUUSD").evaluate_session(ts_post_ldn, tz).entry_allowed is True

        # Reset restores defaults
        snap_reset = svc.reset_config()
        by_reset = {r["symbol_key"]: r for r in snap_reset["symbols"]}
        assert by_reset["XAUUSD"]["session_preset"] == "ASIA_LONDON_OVERLAP"
        assert by_reset["EURUSD"]["session_preset"] == "LONDON_OVERLAP"
    finally:
        svc.shutdown()

    # 3. Clear, plain-English live Do-Not-Trade warnings (no stats / PF / win-rate numbers!)
    cases = [
        (ts_weekend, "block", True, "Weekend"),
        (ts_rollover, "block", True, "Rollover"),
        (ts_post_ldn, "avoid", True, "Post-London NY"),
        (ts_asia, "caution", False, "Do Not Trade FX"),
        (ts_london, "good", False, "London"),
        (ts_overlap, "prime", False, "Overlap"),
    ]
    for ts_val, exp_sev, exp_dnt, keyword in cases:
        adv = cfg.sessions.session_advisory(ts_val, tz)
        assert adv["severity"] == exp_sev
        assert adv["is_do_not_trade"] is exp_dnt
        text_all = f"{adv['headline']} {adv['message']}"
        assert keyword.lower() in text_all.lower()
        # Explicitly guarantee NO stats/PF/win-rate numbers clutter the advisory
        assert not re.search(r"(PF|win\s*rate|\d+%|\+\d+R|-\d+R)", text_all, re.IGNORECASE)
        assert len(adv["avoid_windows"]) == 3

    # Quiet off-session gap check (07:30 UTC in winter GMT is between Asia 07:00 UTC and London 08:00 GMT)
    ts_gap = datetime(2026, 1, 14, 7, 30, tzinfo=timezone.utc).timestamp()
    adv_gap = build_session_advisory(ts_gap)
    assert adv_gap["severity"] == "avoid"
    assert adv_gap["is_do_not_trade"] is True
    assert "Do Not Trade" in str(adv_gap["headline"])


class MultiAccountMockMT5(RichMockMT5):
    """Mock MT5 terminal with multiple saved DEMO & REAL accounts supporting mt5.login()."""

    def __init__(self, data_path: Path | None = None):
        super().__init__()
        self._data_path = str(data_path) if data_path else ""
        self._saved_accounts: dict[int, SimpleNamespace] = {
            90012345: SimpleNamespace(
                login=90012345,
                server="Exness-MT5Trial8",
                trade_mode=0,  # DEMO
                margin_mode=2,
                balance=10000.0,
                equity=10000.0,
                margin_free=10000.0,
                leverage=500,
                currency="USD",
                trade_allowed=True,
                trade_expert=True,
                name="Demo Desk",
                company="Exness Technologies Ltd",
            ),
            77889900: SimpleNamespace(
                login=77889900,
                server="Exness-MT5Real14",
                trade_mode=2,  # REAL
                margin_mode=2,
                balance=4250.0,
                equity=4295.5,
                margin_free=4100.0,
                leverage=200,
                currency="USD",
                trade_allowed=True,
                trade_expert=True,
                name="Live Funding",
                company="Exness Technologies Ltd",
            ),
            55443322: SimpleNamespace(
                login=55443322,
                server="Exness-MT5Trial9",
                trade_mode=0,  # DEMO
                margin_mode=2,
                balance=25000.0,
                equity=25000.0,
                margin_free=25000.0,
                leverage=500,
                currency="USD",
                trade_allowed=True,
                trade_expert=True,
                name="Demo Sandbox 2",
                company="Exness Technologies Ltd",
            ),
        }
        self._active_login = 90012345
        self.login_calls: list[tuple[int, str | None]] = []

    def terminal_info(self):
        return SimpleNamespace(
            connected=True,
            trade_allowed=True,
            community_account=False,
            data_path=self._data_path,
        )

    def account_info(self):
        return self._saved_accounts[self._active_login]

    def login(self, login: int, *, server: str | None = None, password: str | None = None):
        self.login_calls.append((int(login), server))
        acct = self._saved_accounts.get(int(login))
        if acct is None:
            return False
        if server and acct.server.lower() != server.lower():
            return False
        self._active_login = int(login)
        return True


def test_mt5_account_discovery_from_logs_common_ini_and_connect(tmp_path: Path):
    from lrbot.accounts import discover_mt5_accounts
    from lrbot.terminal import connect_mt5

    # Build a realistic Windows MT5 terminal data folder (UTF-16LE logs + common.ini)
    term_dir = tmp_path / "MT5_Terminal_A1B2C3D4E5F67890"
    (term_dir / "config").mkdir(parents=True)
    (term_dir / "logs").mkdir(parents=True)
    (term_dir / "origin.txt").write_bytes("C:\\Program Files\\MetaTrader 5".encode("utf-16"))
    (term_dir / "config" / "common.ini").write_bytes(
        "[Common]\r\nLogin=55443322\r\nServer=Exness-MT5Trial9\r\n".encode("utf-16")
    )
    log_text = (
        "0\t08:01:02.123\tNetwork\t'90012345': authorized on Exness-MT5Trial8 through Access Point 1\r\n"
        "0\t09:14:22.456\tNetwork\t'77889900': authorized on Exness-MT5Real14 through Access Point 2\r\n"
    )
    (term_dir / "logs" / "20261128.log").write_bytes(log_text.encode("utf-16"))

    mt = MultiAccountMockMT5(data_path=term_dir)
    base_data = tmp_path / "journal_data"
    base_data.mkdir()

    accts = discover_mt5_accounts(
        mt,
        base_data,
        active_account={"login": 90012345, "server": "Exness-MT5Trial8", "account_type": "DEMO", "equity": 10000.0},
        extra_terminal_dirs=[term_dir],
    )
    by_login = {a["login"]: a for a in accts}
    assert set(by_login.keys()) == {90012345, 77889900, 55443322}
    # Active account is first
    assert accts[0]["login"] == 90012345
    assert accts[0]["is_active"] is True
    assert by_login[77889900]["server"] == "Exness-MT5Real14"
    assert by_login[77889900]["account_type"] == "REAL"
    assert by_login[55443322]["server"] == "Exness-MT5Trial9"
    assert by_login[55443322]["account_type"] == "DEMO"

    # CLI connect_mt5(login=..., server=...) switches MT5 cleanly to the requested saved account
    connect_mt5(mt, login=77889900, server="Exness-MT5Real14")
    assert mt.account_info().login == 77889900


def test_http_journal_account_selector_switch_and_start_bot_on_selected(tmp_path: Path):
    from urllib.error import HTTPError

    repo_cfg = Path(__file__).resolve().parents[1] / "config.yaml"
    local_cfg = tmp_path / "config.yaml"
    local_cfg.write_text(repo_cfg.read_text(encoding="utf-8"), encoding="utf-8")

    term_dir = tmp_path / "MT5_Terminal_9988776655443322"
    (term_dir / "config").mkdir(parents=True)
    (term_dir / "logs").mkdir(parents=True)
    (term_dir / "config" / "common.ini").write_text(
        "[Common]\nLogin=55443322\nServer=Exness-MT5Trial9\n",
        encoding="utf-8",
    )
    (term_dir / "logs" / "20261128.log").write_bytes(
        "0\t09:14:22.456\tNetwork\t'77889900': authorized on Exness-MT5Real14\r\n".encode("utf-16")
    )

    mt = MultiAccountMockMT5(data_path=term_dir)
    svc = JournalService(
        local_cfg,
        mt5_module=mt,
        auto_import_mt5=False,
        extra_terminal_dirs=[term_dir],
    )
    svc.poll_once(force_bias=True)

    # Stub ManagedBotProcess.start/status so test never spawns a real subprocess
    started_calls: list[dict[str, object]] = []
    fake_running = {"running": False, "armed": False, "login": None, "server": ""}

    def _fake_start(*, armed: bool, login: int | None = None, server: str | None = None):
        started_calls.append({"armed": armed, "login": login, "server": server})
        fake_running.update({"running": True, "armed": armed, "login": login, "server": server or ""})
        return svc.bot.status()

    def _fake_status():
        return {
            "managed_running": fake_running["running"],
            "pid": 4242 if fake_running["running"] else None,
            "exit_code": None,
            "armed": fake_running["armed"],
            "target_login": fake_running["login"],
            "target_server": fake_running["server"],
            "started_utc": "2026-11-28T09:00:00+00:00" if fake_running["running"] else "",
            "command": "",
            "console_tail": [],
        }

    svc.bot.start = _fake_start  # type: ignore[method-assign]
    svc.bot.status = _fake_status  # type: ignore[method-assign]

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(svc))
    port = httpd.server_address[1]
    th = threading.Thread(target=httpd.serve_forever, daemon=True)
    th.start()
    base = f"http://127.0.0.1:{port}"

    try:
        # 1. HTML includes account selector UI
        with urlopen(f"{base}/") as resp:
            html = resp.read().decode("utf-8")
            assert 'id="acctSelect"' in html
            assert "switchSelectedAccount" in html
            assert "/api/account/select" in html
            assert 'id="connectAcctModal"' in html

        # 2. Snapshot exposes all 3 discovered MT5 accounts (active 90012345 + 77889900 + 55443322)
        with urlopen(f"{base}/api/snapshot") as resp:
            snap0 = json.loads(resp.read().decode("utf-8"))
            logins0 = [a["login"] for a in snap0["mt5"]["accounts"]]
            assert logins0[0] == 90012345
            assert set(logins0) == {90012345, 77889900, 55443322}

        # 3. POST /api/account/select switches MT5 to REAL #77889900 & isolates journal DB
        req = Request(
            f"{base}/api/account/select",
            data=json.dumps({"login": 77889900, "server": "Exness-MT5Real14"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req) as resp:
            out = json.loads(resp.read().decode("utf-8"))
            assert out["ok"] is True
            assert out["snapshot"]["mt5"]["account"]["login"] == 77889900
            assert out["snapshot"]["mt5"]["account"]["account_type"] == "REAL"
            assert "77889900" in str(svc._store.db_path)
            assert "-Login 77889900" in out["snapshot"]["powershell"]["live"]

        # Verify known_accounts.json contains zero passwords
        reg_text = (svc.base_data_dir / "known_accounts.json").read_text(encoding="utf-8")
        assert "77889900" in reg_text
        assert "password" not in reg_text.lower()

        # 4. POST /api/bot/start on #55443322 switches MT5 automatically AND passes --login/--server to bot!
        req_start = Request(
            f"{base}/api/bot/start",
            data=json.dumps({"armed": False, "login": 55443322, "server": "Exness-MT5Trial9"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req_start) as resp:
            out_start = json.loads(resp.read().decode("utf-8"))
            assert out_start["ok"] is True
            assert mt.account_info().login == 55443322
            assert out_start["snapshot"]["mt5"]["account"]["login"] == 55443322
            assert started_calls == [{"armed": False, "login": 55443322, "server": "Exness-MT5Trial9"}]

        # 5. While bot is running, POST /api/account/select MUST refuse switching!
        req_blocked = Request(
            f"{base}/api/account/select",
            data=json.dumps({"login": 90012345}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(HTTPError) as exc_info:
            urlopen(req_blocked)
        assert exc_info.value.code == 400
        err_body = json.loads(exc_info.value.read().decode("utf-8"))
        assert "Stop the running bot" in err_body["error"]
    finally:
        httpd.shutdown()
        svc.shutdown()



