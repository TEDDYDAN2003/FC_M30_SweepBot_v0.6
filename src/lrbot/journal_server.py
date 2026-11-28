"""Local Loopback Web Journal & Batch Control Server (http://127.0.0.1:8765/).

Provides:
  - Real-time MT5 account, live quotes, open positions & closed-trade journal polling (~2s).
  - Table-like multi-symbol checklist with per-symbol lot size, batch entry count (1..20),
    session filter & Exness M30 parameters saved atomically to `config.journal.overrides.json`.
  - Seamless operation alongside PowerShell (`Start-Bot.ps1`) via hot-reload + optional
    in-browser Start/Stop/Preflight/Emergency Kill Switch controls.
  - Strictly bound to loopback (`127.0.0.1`) with zero third-party web framework dependencies.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import urlparse
import webbrowser

from . import __version__
from .accounts import discover_mt5_accounts, record_known_account, switch_mt5_account
from .broker import describe_account
from .desk import account_runtime_dir, parse_batch_comment, resolve_symbol_catalogue
from .feed import fetch_bars, fetch_tick
from .journal_db import JournalStore, account_journal_dir
from .overrides import (
    JournalOverrides,
    SymbolOverride,
    apply_overrides,
    load_effective_config,
    save_overrides,
)
from .sessions import (
    SESSION_PRESETS,
    preset_to_session_rule,
    session_label_for,
    session_preset_for,
)
from .strategy import htf_ema_bias
from .terminal import run_preflight

_UI_HTML_PATH = Path(__file__).resolve().parent / "ui" / "journal.html"


def _tail_jsonl(path: Path | None, limit: int = 40) -> list[dict[str, Any]]:
    if path is None or not path.exists():
        return []
    buf: deque[str] = deque(maxlen=limit)
    try:
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                s = line.strip()
                if s:
                    buf.append(s)
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for raw in reversed(buf):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                out.append(obj)
        except json.JSONDecodeError:
            continue
    return out


def _detect_latest_journal_dir(base_data_dir: Path) -> Path:
    if base_data_dir.exists():
        dbs = sorted(
            base_data_dir.glob("*/journal.sqlite3"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if dbs:
            return dbs[0].parent
    return base_data_dir / "offline"


class ManagedBotProcess:
    """Supervises an optional `lrbot run` child process launched from the Web Journal."""

    def __init__(self, root_dir: Path, config_path: Path) -> None:
        self.root_dir = root_dir
        self.config_path = config_path
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._armed: bool = False
        self._target_login: int | None = None
        self._target_server: str = ""
        self._started_utc: str = ""
        self._command: list[str] = []
        self._logs: deque[str] = deque(maxlen=200)

    def _reader(self, proc: subprocess.Popen[str]) -> None:
        if proc.stdout is None:
            return
        try:
            for line in proc.stdout:
                txt = line.rstrip("\r\n")
                if txt:
                    with self._lock:
                        self._logs.append(txt)
        except OSError:
            pass

    def start(
        self,
        *,
        armed: bool,
        login: int | None = None,
        server: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                raise RuntimeError("Bot process is already running.")
            cmd = [
                sys.executable,
                "-m",
                "lrbot.cli",
                "run",
                "--config",
                str(self.config_path),
            ]
            if login is not None and int(login) > 0:
                cmd.extend(["--login", str(int(login))])
                if server:
                    cmd.extend(["--server", str(server).strip()])
            if armed:
                cmd.append("--arm")
            env = dict(os.environ)
            src_dir = str((self.root_dir / "src").resolve())
            existing_pp = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir
            env["PYTHONUNBUFFERED"] = "1"

            proc = subprocess.Popen(
                cmd,
                cwd=str(self.root_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
            )
            self._proc = proc
            self._armed = armed
            self._target_login = int(login) if login and int(login) > 0 else None
            self._target_server = str(server or "").strip()
            self._started_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._command = cmd
            self._logs.clear()
            acct_tag = f" on MT5 #{self._target_login}" + (f" ({self._target_server})" if self._target_server else "") if self._target_login else ""
            self._logs.append(
                f"[{self._started_utc}] Launched PID={proc.pid} ({'ARMED LIVE (DEMO/REAL)' if armed else 'PAPER SHADOW'}{acct_tag})"
            )
            t = threading.Thread(target=self._reader, args=(proc,), daemon=True)
            t.start()
            return self.status_unlocked()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            proc = self._proc
            if proc is None or proc.poll() is not None:
                self._proc = None
                return self.status_unlocked()
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=3.0)
            ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._logs.append(f"[{ts}] Stopped PID={proc.pid} (exit={proc.returncode})")
            return self.status_unlocked()

    def status_unlocked(self) -> dict[str, Any]:
        proc = self._proc
        running = proc is not None and proc.poll() is None
        return {
            "managed_running": running,
            "pid": proc.pid if running else None,
            "exit_code": None if running else (proc.returncode if proc is not None else None),
            "armed": self._armed if running else False,
            "target_login": self._target_login if running else None,
            "target_server": self._target_server if running else "",
            "started_utc": self._started_utc,
            "command": " ".join(self._command),
            "console_tail": list(self._logs)[-80:],
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return self.status_unlocked()


class JournalService:
    """Thread-safe coordinator for MT5 polling, SQLite journal, overrides & bot control."""

    def __init__(
        self,
        config_path: str | Path,
        *,
        mt5_module: Any | None = None,
        auto_import_mt5: bool = True,
        extra_terminal_dirs: list[Path] | None = None,
    ) -> None:
        self.config_path = Path(config_path).resolve()
        self.root_dir = self.config_path.parent
        self.base_cfg, self.eff_cfg, self.overrides_path, self.overrides = load_effective_config(self.config_path)

        self._lock = threading.RLock()
        self._mt5 = mt5_module
        self._auto_import_mt5 = auto_import_mt5
        self._extra_terminal_dirs = list(extra_terminal_dirs) if extra_terminal_dirs else []
        self._mt5_connected = False
        self._mt5_error = ""
        self._mt5_initialized_by_us = False

        raw_data_dir = Path(self.eff_cfg.journal.data_dir)
        self.base_data_dir = raw_data_dir if raw_data_dir.is_absolute() else (self.root_dir / raw_data_dir).resolve()
        self.base_data_dir.mkdir(parents=True, exist_ok=True)
        self._registry_path = self.base_data_dir / "known_accounts.json"

        self._store: JournalStore = JournalStore(_detect_latest_journal_dir(self.base_data_dir))
        self._account: dict[str, Any] | None = None
        self._available_accounts: list[dict[str, Any]] = []
        self._last_accounts_scan_s: float = 0.0
        self._broker_catalogue: dict[str, str | None] = {}
        self._quotes: dict[str, dict[str, Any]] = {}
        self._bias_cache: dict[str, dict[str, str]] = {}
        self._last_bias_refresh_s: float = 0.0
        self._open_positions: list[dict[str, Any]] = []
        self._last_poll_utc: str = ""
        self._last_sync_result: dict[str, Any] = {}
        self._include_all_magic: bool = False
        self._stop_event = threading.Event()
        self._poll_thread: threading.Thread | None = None
        self.bot = ManagedBotProcess(self.root_dir, self.config_path)
        self._refresh_accounts_unlocked(force=True)

    def _ensure_mt5(self) -> Any | None:
        if self._mt5 is not None:
            if not self._mt5_connected:
                kwargs = {"path": self.eff_cfg.mt5.terminal_path} if self.eff_cfg.mt5.terminal_path else {}
                try:
                    ok = self._mt5.initialize(**kwargs) if hasattr(self._mt5, "initialize") else True
                    if ok:
                        self._mt5_connected = True
                        self._mt5_error = ""
                    else:
                        err = self._mt5.last_error() if hasattr(self._mt5, "last_error") else "initialize_failed"
                        self._mt5_error = f"MT5 initialize failed: {err}"
                        return None
                except Exception as exc:
                    self._mt5_error = f"MT5 init error: {exc}"
                    return None
            return self._mt5

        if not self._auto_import_mt5:
            self._mt5_error = "MT5 disabled (offline preview mode)"
            return None

        try:
            import MetaTrader5 as mt5_mod  # type: ignore[import-not-found]
        except ImportError:
            self._mt5_error = "MetaTrader5 Python package not installed (install on Windows with MetaTrader 5 open)"
            return None

        kwargs = {"path": self.eff_cfg.mt5.terminal_path} if self.eff_cfg.mt5.terminal_path else {}
        if not mt5_mod.initialize(**kwargs):
            err = mt5_mod.last_error() if hasattr(mt5_mod, "last_error") else "unknown"
            self._mt5_error = f"Waiting for MetaTrader 5 terminal ({err})"
            return None

        self._mt5 = mt5_mod
        self._mt5_connected = True
        self._mt5_initialized_by_us = True
        self._mt5_error = ""
        return self._mt5

    def _reload_config_unlocked(self) -> None:
        self.base_cfg, self.eff_cfg, self.overrides_path, self.overrides = load_effective_config(self.config_path)

    def _refresh_accounts_unlocked(self, *, force: bool = False) -> None:
        now_s = time.time()
        if not force and (now_s - self._last_accounts_scan_s) < 20.0:
            return
        self._last_accounts_scan_s = now_s
        try:
            self._available_accounts = discover_mt5_accounts(
                self._mt5 if self._mt5_connected else None,
                self.base_data_dir,
                active_account=self._account,
                registry_path=self._registry_path,
                extra_terminal_dirs=self._extra_terminal_dirs,
            )
        except Exception:
            pass

    def poll_once(self, *, force_bias: bool = False) -> dict[str, Any]:
        """Execute one live MT5 poll + real-time closed-trade journal sync."""
        with self._lock:
            self._reload_config_unlocked()
            mt5 = self._ensure_mt5()
            now_s = time.time()
            self._last_poll_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")

            if mt5 is None:
                self._refresh_accounts_unlocked(force=force_bias)
                return {"connected": False, "error": self._mt5_error}

            acct = mt5.account_info()
            if acct is None:
                self._mt5_connected = False
                self._mt5_error = "MT5 terminal disconnected — waiting for reconnect..."
                self._refresh_accounts_unlocked(force=force_bias)
                return {"connected": False, "error": self._mt5_error}

            term = mt5.terminal_info() if hasattr(mt5, "terminal_info") else None
            acct_desc = describe_account(mt5, acct, term)
            login = int(acct_desc["login"])
            server = str(acct_desc["server"])
            self._account = {
                **acct_desc,
                "trade_mode": acct_desc["account_type"],
            }
            try:
                record_known_account(self._registry_path, self._account, source="mt5_live")
            except Exception:
                pass
            self._refresh_accounts_unlocked(force=force_bias)

            # Ensure SQLite store is bound to this exact MT5 account
            target_jdir = account_journal_dir(self.base_data_dir, login, server)
            if self._store.journal_dir.resolve() != target_jdir.resolve():
                self._store = JournalStore(target_jdir)

            # Resolve catalogue & quotes
            self._broker_catalogue = resolve_symbol_catalogue(mt5, self.eff_cfg)
            broker_to_key: dict[str, str] = {}
            for sk, bsym in self._broker_catalogue.items():
                if bsym:
                    broker_to_key[bsym] = sk
                    try:
                        mt5.symbol_select(bsym, True)
                        info = mt5.symbol_info(bsym)
                        tick = fetch_tick(mt5, bsym)
                        if info is not None and tick is not None:
                            digits = int(getattr(info, "digits", 5))
                            bid = float(tick.bid)
                            ask = float(tick.ask)
                            self._quotes[sk] = {
                                "broker_symbol": bsym,
                                "bid": round(bid, digits),
                                "ask": round(ask, digits),
                                "spread": round(ask - bid, digits),
                                "digits": digits,
                                "vol_min": float(getattr(info, "volume_min", 0.01)),
                                "vol_max": float(getattr(info, "volume_max", 100.0)),
                                "vol_step": float(getattr(info, "volume_step", 0.01)),
                            }
                    except Exception:
                        pass

            # Refresh H1/H4 directional bias for enabled symbols every ~15s
            if force_bias or (now_s - self._last_bias_refresh_s >= 15.0):
                self._last_bias_refresh_s = now_s
                ind = self.eff_cfg.strategy.indicator
                for sk in self.eff_cfg.strategy.enabled:
                    bsym = self._broker_catalogue.get(sk)
                    if not bsym:
                        continue
                    try:
                        h1_c, _ = fetch_bars(mt5, bsym, "H1", 80, now_s)
                        h4_c, _ = fetch_bars(mt5, bsym, "H4", 50, now_s)
                        h1_d = htf_ema_bias(h1_c, fast=ind.ema_fast, slow=ind.ema_slow, macro=ind.ema_macro)
                        h4_d = htf_ema_bias(h4_c, fast=ind.ema_fast, slow=ind.ema_slow, macro=None)
                        lbl = {1: "BULL", -1: "BEAR", 0: "FLAT"}
                        self._bias_cache[sk] = {"h1": lbl[h1_d], "h4": lbl[h4_d]}
                    except Exception:
                        pass

            # Open positions snapshot
            raw_pos = mt5.positions_get() or ()
            magic = self.eff_cfg.strategy.magic
            pos_list: list[dict[str, Any]] = []
            for p in raw_pos:
                p_magic = int(getattr(p, "magic", 0))
                p_sym = str(getattr(p, "symbol", ""))
                p_side = "BUY" if int(getattr(p, "type", 0)) == int(getattr(mt5, "POSITION_TYPE_BUY", 0)) else "SELL"
                p_comment = str(getattr(p, "comment", "") or "")
                parsed = parse_batch_comment(p_comment)
                pos_list.append(
                    {
                        "ticket": int(getattr(p, "ticket", 0)),
                        "symbol": p_sym,
                        "symbol_key": broker_to_key.get(p_sym, p_sym),
                        "side": p_side,
                        "volume": float(getattr(p, "volume", 0.0)),
                        "price_open": float(getattr(p, "price_open", 0.0)),
                        "price_current": float(getattr(p, "price_current", 0.0)),
                        "sl": float(getattr(p, "sl", 0.0)),
                        "tp": float(getattr(p, "tp", 0.0)),
                        "profit": round(float(getattr(p, "profit", 0.0)), 2),
                        "swap": round(float(getattr(p, "swap", 0.0)), 2),
                        "magic": p_magic,
                        "owned": p_magic == magic,
                        "comment": p_comment,
                        "batch_index": parsed.get("batch_index", 1),
                        "batch_size": parsed.get("batch_size", 1),
                        "time_utc": datetime.fromtimestamp(
                            int(getattr(p, "time", 0)), timezone.utc
                        ).strftime("%Y-%m-%d %H:%M:%S")
                        if int(getattr(p, "time", 0)) > 0
                        else "",
                    }
                )
            pos_list.sort(key=lambda x: (not x["owned"], -x["ticket"]))
            self._open_positions = pos_list

            # Real-time closed-trade journal sync (reads real.jsonl or demo.jsonl automatically)
            rdir = account_runtime_dir(self.root_dir, login, server)
            preferred_log = rdir / ("real.jsonl" if acct_desc["is_real"] else "demo.jsonl")
            fallback_log = rdir / ("demo.jsonl" if acct_desc["is_real"] else "real.jsonl")
            audit_log = preferred_log if preferred_log.exists() else (fallback_log if fallback_log.exists() else None)
            self._last_sync_result = self._store.sync_from_mt5(
                mt5,
                magic=magic,
                account_login=login,
                account_server=server,
                broker_to_key=broker_to_key,
                demo_log_path=audit_log,
                backfill_days=self.eff_cfg.journal.backfill_days,
                include_all_magic=self._include_all_magic,
                now_s=now_s,
            )
            return {"connected": True, "sync": self._last_sync_result}

    def start_background_poller(self) -> None:
        if self._poll_thread is not None and self._poll_thread.is_alive():
            return
        self._stop_event.clear()

        def _loop() -> None:
            while not self._stop_event.is_set():
                try:
                    self.poll_once()
                except Exception as exc:
                    with self._lock:
                        self._mt5_error = f"Poll error: {exc}"
                self._stop_event.wait(self.eff_cfg.journal.poll_seconds)

        self._poll_thread = threading.Thread(target=_loop, name="lrbot-journal-poller", daemon=True)
        self._poll_thread.start()

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._poll_thread is not None:
            self._poll_thread.join(timeout=3.0)
        self.bot.stop()
        if self._mt5_initialized_by_us and self._mt5 is not None and hasattr(self._mt5, "shutdown"):
            try:
                self._mt5.shutdown()
            except Exception:
                pass

    def _detect_external_bot_activity(self) -> dict[str, Any]:
        """Detect if a PowerShell `lrbot run` process is active on this account."""
        rdir = None
        if self._account:
            rdir = account_runtime_dir(self.root_dir, self._account["login"], self._account["server"])
        state_files = []
        if rdir and rdir.exists():
            for name in ("state_real.json", "real.jsonl", "state_demo.json", "demo.jsonl", "state_shadow.json", "shadow.jsonl"):
                p = rdir / name
                if p.exists():
                    state_files.append(p)
        recent_log = None
        external_active = False
        last_activity_utc = ""
        if state_files:
            newest = max(state_files, key=lambda p: p.stat().st_mtime)
            age_s = time.time() - newest.stat().st_mtime
            last_activity_utc = datetime.fromtimestamp(newest.stat().st_mtime, timezone.utc).isoformat(timespec="seconds")
            external_active = age_s <= 180.0
            for candidate in ("real.jsonl", "demo.jsonl", "shadow.jsonl"):
                p = rdir / candidate if rdir else None
                if p and p.exists():
                    recent_log = p
                    break
        return {
            "external_active": external_active,
            "last_activity_utc": last_activity_utc,
            "recent_events": _tail_jsonl(recent_log, limit=30),
        }

    def build_snapshot(self) -> dict[str, Any]:
        """Return full real-time state for the local web journal UI."""
        with self._lock:
            self._reload_config_unlocked()
            now_s = time.time()
            eff = self.eff_cfg
            enabled_set = set(eff.strategy.enabled)
            sess_global = eff.sessions.evaluate_session(now_s, eff.run.market_close_timezone)
            sess_advisory = eff.sessions.session_advisory(now_s, eff.run.market_close_timezone)

            symbol_rows: list[dict[str, Any]] = []
            for sk, prof in eff.strategy.symbols.items():
                sym_strat = eff.strategy.for_symbol(sk)
                sym_sess_cfg = eff.sessions_for_symbol(sk)
                sym_ts = sym_sess_cfg.trading_sessions
                sym_sess = sym_sess_cfg.evaluate_session(now_s, eff.run.market_close_timezone)
                base_ts = self.base_cfg.sessions_for_symbol(sk).trading_sessions
                q = self._quotes.get(sk)
                bias = self._bias_cache.get(sk, {"h1": "—", "h4": "—"})
                symbol_rows.append(
                    {
                        "symbol_key": sk,
                        "enabled": sk in enabled_set,
                        "validation_tier": prof.validation_tier,
                        "broker_symbol": self._broker_catalogue.get(sk) or prof.broker_symbol or (prof.aliases[0] if prof.aliases else sk),
                        "broker_matched": bool(self._broker_catalogue.get(sk)),
                        "lots": prof.lots,
                        "batch_count": prof.batch_count,
                        "total_batch_lots": round(prof.lots * prof.batch_count, 8),
                        "use_session_filter": sym_ts.enabled,
                        "allowed_sessions": list(sym_ts.allowed_sessions),
                        "session_preset": session_preset_for(sym_ts.enabled, sym_ts.allowed_sessions),
                        "session_label": session_label_for(sym_ts.enabled, sym_ts.allowed_sessions),
                        "default_session_preset": session_preset_for(base_ts.enabled, base_ts.allowed_sessions),
                        "default_session_label": session_label_for(base_ts.enabled, base_ts.allowed_sessions),
                        "session_allowed_now": sym_sess.entry_allowed,
                        "session_block_reason": sym_sess.block_reason,
                        "sweep_lookback_bars": sym_strat.sweep_reaction.sweep_lookback_bars,
                        "tp_rr": sym_strat.risk.tp_rr,
                        "breakeven_rr": sym_strat.risk.breakeven_rr,
                        "max_spread": prof.max_spread,
                        "notes": prof.notes,
                        "quote": q,
                        "h1_bias": bias["h1"],
                        "h4_bias": bias["h4"],
                    }
                )

            ledger = self._store.read_ledger()
            kill_path = Path(eff.safety.emergency_flatten_hotkey_file)
            if not kill_path.is_absolute():
                kill_path = (self.root_dir / kill_path).resolve()

            bot_status = self.bot.status()
            ext = self._detect_external_bot_activity()
            cfg_rel = self.config_path.name
            login_arg = f" -Login {self._account['login']}" if self._account and self._account.get("login") else ""
            ps_commands = {
                "preflight": f".\\Start-Bot.ps1 -Mode Preflight -Config .\\{cfg_rel}{login_arg}",
                "paper": f".\\Start-Bot.ps1 -Mode Paper -Config .\\{cfg_rel}{login_arg}",
                "live": f".\\Start-Bot.ps1 -Mode Live -Config .\\{cfg_rel}{login_arg}",
                "journal": f".\\Start-Journal.ps1 -Config .\\{cfg_rel}",
                "all": f".\\Start-All.ps1 -BotMode Live -Config .\\{cfg_rel}",
            }

            return {
                "version": __version__,
                "server_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "last_poll_utc": self._last_poll_utc,
                "config_path": str(self.config_path),
                "overrides_path": str(self.overrides_path),
                "overrides_updated_utc": self.overrides.updated_utc,
                "run_mode": eff.run.mode,
                "entry_mode": eff.strategy.entry_mode,
                "timeframes": list(eff.strategy.timeframes),
                "magic": eff.strategy.magic,
                "include_all_magic": self._include_all_magic,
                "limits": {
                    "max_positions_per_lane": eff.strategy.limits.max_positions_per_lane,
                    "max_total_positions": eff.strategy.limits.max_total_positions,
                    "daily_loss_usd": eff.strategy.limits.daily_loss_usd,
                },
                "session_now": {
                    "active_session": sess_global.active_session,
                    "entry_allowed": sess_global.entry_allowed,
                    "block_reason": sess_global.block_reason,
                },
                "session_advisory": sess_advisory,
                "session_presets": [dict(p) for p in SESSION_PRESETS],
                "mt5": {
                    "connected": self._mt5_connected,
                    "error": self._mt5_error,
                    "account": self._account,
                    "accounts": list(self._available_accounts),
                    "last_sync": self._last_sync_result,
                },
                "symbols": symbol_rows,
                "open_positions": self._open_positions,
                "ledger": ledger,
                "bot": {
                    **bot_status,
                    "external_active": ext["external_active"] and not bot_status["managed_running"],
                    "last_activity_utc": ext["last_activity_utc"],
                    "kill_switch_active": kill_path.exists(),
                    "kill_switch_path": str(kill_path),
                },
                "recent_events": ext["recent_events"],
                "powershell": ps_commands,
            }

    def update_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate and atomically save user overrides from the web journal UI."""
        with self._lock:
            self._reload_config_unlocked()
            enabled_raw = payload.get("enabled_symbols")
            if not isinstance(enabled_raw, list) or not enabled_raw:
                raise ValueError("Select at least one symbol in the trading checklist.")
            enabled_symbols = [str(x).strip() for x in enabled_raw if str(x).strip()]

            sym_overrides: dict[str, SymbolOverride] = {}
            raw_syms = payload.get("symbols") or {}
            if not isinstance(raw_syms, dict):
                raise ValueError("symbols must be an object mapping symbol key -> settings.")
            for sk, row in raw_syms.items():
                if sk not in self.base_cfg.strategy.symbols:
                    raise ValueError(f"Unknown symbol key: {sk}")
                if not isinstance(row, dict):
                    continue
                use_sf: bool | None = (
                    bool(row["use_session_filter"])
                    if row.get("use_session_filter") is not None
                    else None
                )
                allowed_sess: list[Any] | None = (
                    list(row["allowed_sessions"])
                    if isinstance(row.get("allowed_sessions"), list) and row.get("allowed_sessions")
                    else None
                )
                preset_raw = row.get("session_preset")
                if isinstance(preset_raw, str) and preset_raw.strip() and preset_raw.strip().upper() != "CUSTOM":
                    use_sf, allowed_sess = preset_to_session_rule(preset_raw)

                sym_overrides[sk] = SymbolOverride(
                    lots=float(row["lots"]) if row.get("lots") is not None else None,
                    batch_count=int(row["batch_count"]) if row.get("batch_count") is not None else None,
                    use_session_filter=use_sf,
                    allowed_sessions=allowed_sess,
                    sweep_lookback_bars=int(row["sweep_lookback_bars"]) if row.get("sweep_lookback_bars") is not None else None,
                    tp_rr=float(row["tp_rr"]) if row.get("tp_rr") is not None else None,
                    breakeven_rr=float(row["breakeven_rr"]) if row.get("breakeven_rr") is not None else None,
                )

            max_pos = payload.get("max_total_positions")
            daily_loss = payload.get("daily_loss_usd")
            ov = JournalOverrides(
                enabled_symbols=enabled_symbols,
                max_total_positions=int(max_pos) if max_pos is not None else None,
                daily_loss_usd=float(daily_loss) if daily_loss is not None else None,
                symbols=sym_overrides,
            )
            # Optional include_all_magic toggle for viewing manual/EA deals in journal
            if "include_all_magic" in payload:
                self._include_all_magic = bool(payload["include_all_magic"])

            saved = save_overrides(self.overrides_path, ov, self.base_cfg)
            self.overrides = saved
            self.eff_cfg = apply_overrides(self.base_cfg, saved)
            return self.build_snapshot()

    def reset_config(self) -> dict[str, Any]:
        with self._lock:
            if self.overrides_path.exists():
                self.overrides_path.unlink()
            self._reload_config_unlocked()
            return self.build_snapshot()

    def run_live_preflight(self) -> dict[str, Any]:
        with self._lock:
            self._reload_config_unlocked()
            mt5 = self._ensure_mt5()
            if mt5 is None:
                raise RuntimeError(self._mt5_error or "MT5 terminal is not connected.")
            return run_preflight(mt5, self.eff_cfg)

    def rescan_accounts(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_mt5()
            self._refresh_accounts_unlocked(force=True)
            return self.build_snapshot()

    def switch_account(self, login: int, server: str = "") -> dict[str, Any]:
        """Switch the connected MT5 terminal to a saved MT5 account & rebind journal DB."""
        with self._lock:
            if self.bot.status()["managed_running"]:
                raise RuntimeError("Stop the running bot before switching MT5 accounts.")
            mt5 = self._ensure_mt5()
            if mt5 is None:
                raise RuntimeError(self._mt5_error or "MT5 terminal is not connected.")
            target_login = int(login)
            target_server = (server or "").strip()
            if not target_server:
                for row in self._available_accounts:
                    if int(row.get("login") or 0) == target_login and row.get("server"):
                        target_server = str(row["server"])
                        break
            acct_desc = switch_mt5_account(mt5, target_login, target_server)
            self._account = {**acct_desc, "trade_mode": acct_desc["account_type"]}
            self._quotes.clear()
            self._bias_cache.clear()
            self._open_positions = []
            try:
                record_known_account(self._registry_path, self._account, source="mt5_live")
            except Exception:
                pass
            self.poll_once(force_bias=True)
            return self.build_snapshot()

    def start_bot_for_account(
        self,
        *,
        armed: bool,
        login: int | None = None,
        server: str | None = None,
    ) -> dict[str, Any]:
        """Ensure MT5 is connected to the chosen account, then launch the bot on it."""
        with self._lock:
            target_login = int(login) if login and int(login) > 0 else None
            target_server = (server or "").strip()
            if target_login is not None:
                if not target_server:
                    for row in self._available_accounts:
                        if int(row.get("login") or 0) == target_login and row.get("server"):
                            target_server = str(row["server"])
                            break
                cur_login = int(self._account["login"]) if self._account and self._account.get("login") else 0
                if cur_login != target_login:
                    self.switch_account(target_login, target_server)
                    if self._account and self._account.get("server"):
                        target_server = str(self._account["server"])
            elif self._account and self._account.get("login"):
                target_login = int(self._account["login"])
                target_server = str(self._account.get("server") or "")

            bot_st = self.bot.start(armed=armed, login=target_login, server=target_server or None)
            return {"bot": bot_st, "snapshot": self.build_snapshot()}

    def toggle_kill_switch(self, active: bool) -> dict[str, Any]:
        with self._lock:
            kill_path = Path(self.eff_cfg.safety.emergency_flatten_hotkey_file)
            if not kill_path.is_absolute():
                kill_path = (self.root_dir / kill_path).resolve()
            if active:
                kill_path.write_text(
                    f"KILL_SWITCH activated from Web Journal at {datetime.now(timezone.utc).isoformat()}\n",
                    encoding="utf-8",
                )
            else:
                if kill_path.exists():
                    kill_path.unlink()
            return {"kill_switch_active": kill_path.exists(), "path": str(kill_path)}

    def set_note(self, position_id: int, note: str) -> dict[str, Any]:
        with self._lock:
            return self._store.set_ticket_note(position_id, note)

    def read_csv_bytes(self, kind: str) -> tuple[str, bytes]:
        with self._lock:
            path = self._store.tickets_csv if kind == "tickets" else self._store.setups_csv
            if not path.exists():
                return path.name, b""
            return path.name, path.read_bytes()


def make_handler(service: JournalService):
    class JournalHTTPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # Keep terminal clean unless debugging

        def _send_bytes(self, status: int, content_type: str, data: bytes, *, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, status: int, obj: Any) -> None:
            raw = json.dumps(obj, default=str).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", raw)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            if length > 2_000_000:
                raise ValueError("Payload too large")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object")
            return data

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            try:
                if path in ("/", "/index.html"):
                    html = _UI_HTML_PATH.read_bytes()
                    self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html)
                    return
                if path == "/api/health":
                    self._send_json(HTTPStatus.OK, {"status": "ok", "version": __version__})
                    return
                if path == "/api/snapshot":
                    self._send_json(HTTPStatus.OK, service.build_snapshot())
                    return
                if path == "/api/export/tickets.csv":
                    fname, data = service.read_csv_bytes("tickets")
                    self._send_bytes(
                        HTTPStatus.OK,
                        "text/csv; charset=utf-8",
                        data,
                        extra_headers={"Content-Disposition": f'attachment; filename="{fname}"'},
                    )
                    return
                if path == "/api/export/setups.csv":
                    fname, data = service.read_csv_bytes("setups")
                    self._send_bytes(
                        HTTPStatus.OK,
                        "text/csv; charset=utf-8",
                        data,
                        extra_headers={"Content-Disposition": f'attachment; filename="{fname}"'},
                    )
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
                if path == "/api/config":
                    snap = service.update_config(body)
                    self._send_json(HTTPStatus.OK, {"ok": True, "snapshot": snap})
                    return
                if path == "/api/config/reset":
                    snap = service.reset_config()
                    self._send_json(HTTPStatus.OK, {"ok": True, "snapshot": snap})
                    return
                if path == "/api/preflight":
                    report = service.run_live_preflight()
                    self._send_json(HTTPStatus.OK, {"ok": True, "preflight": report})
                    return
                if path == "/api/journal/sync":
                    if "include_all_magic" in body:
                        service._include_all_magic = bool(body["include_all_magic"])
                    res = service.poll_once(force_bias=True)
                    self._send_json(HTTPStatus.OK, {"ok": True, "result": res, "snapshot": service.build_snapshot()})
                    return
                if path == "/api/journal/note":
                    pos_id = int(body["position_id"])
                    note = str(body.get("note", ""))
                    res = service.set_note(pos_id, note)
                    self._send_json(HTTPStatus.OK, {"ok": True, "note": res})
                    return
                if path == "/api/account/select":
                    login = int(body["login"])
                    server = str(body.get("server") or "")
                    snap = service.switch_account(login, server)
                    self._send_json(HTTPStatus.OK, {"ok": True, "snapshot": snap})
                    return
                if path == "/api/account/rescan":
                    snap = service.rescan_accounts()
                    self._send_json(HTTPStatus.OK, {"ok": True, "snapshot": snap})
                    return
                if path == "/api/bot/start":
                    armed = bool(body.get("armed", False))
                    raw_login = body.get("login")
                    login = int(raw_login) if raw_login not in (None, "", 0, "0") else None
                    server = str(body.get("server") or "").strip() or None
                    res = service.start_bot_for_account(armed=armed, login=login, server=server)
                    self._send_json(HTTPStatus.OK, {"ok": True, **res})
                    return
                if path == "/api/bot/stop":
                    st = service.bot.stop()
                    self._send_json(HTTPStatus.OK, {"ok": True, "bot": st})
                    return
                if path == "/api/bot/kill":
                    active = bool(body.get("active", True))
                    res = service.toggle_kill_switch(active)
                    self._send_json(HTTPStatus.OK, {"ok": True, **res})
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
            except (ValueError, KeyError, RuntimeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})

    return JournalHTTPHandler


def serve_journal(
    config_path: str | Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    mt5_module: Any | None = None,
) -> None:
    """Start the local loopback web journal server and block until Ctrl+C."""
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError(f"Refusing non-loopback host {host!r}; Journal must bind strictly to 127.0.0.1.")

    service = JournalService(config_path, mt5_module=mt5_module)
    service.poll_once(force_bias=True)
    service.start_background_poller()

    server = ThreadingHTTPServer((host, int(port)), make_handler(service))
    url = f"http://{host}:{int(port)}/"
    print(f"FC M30 Sweep Bot — Local Web Journal v{__version__}", flush=True)
    print(f"  URL:       {url}", flush=True)
    print(f"  Config:    {service.config_path}", flush=True)
    print(f"  Overrides: {service.overrides_path}", flush=True)
    print(f"  Press Ctrl+C to stop.", flush=True)

    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Web Journal...", flush=True)
    finally:
        server.shutdown()
        server.server_close()
        service.shutdown()
