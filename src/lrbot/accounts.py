"""MetaTrader 5 account discovery, safe saved-credential switching & local registry.

Uses the official MetaTrader5 Python API (`mt5.login(login, server=server)`), which
automatically applies the password already saved in the MT5 terminal database —
ZERO trading passwords are ever requested or stored on disk.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Sequence

from .broker import atomic_save_json, describe_account

# Standard MT5 terminal log authorization lines, e.g.:
#   '90012345': authorized on Exness-MT5Trial8
#   '77889900': authorized on Exness-MT5Real14 through Access Point 2
#   '90012345': connect to Exness-MT5Trial8
_LOG_AUTH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"['\"](\d{4,15})['\"]\s*:\s*(?:authorized|connect(?:ed)?|login)\s+(?:on|to)\s+([A-Za-z0-9][A-Za-z0-9._-]{2,80})",
        re.IGNORECASE,
    ),
    re.compile(
        r"account\s+#?(\d{4,15})\s+(?:authorized|connected)\s+(?:on|to)\s+([A-Za-z0-9][A-Za-z0-9._-]{2,80})",
        re.IGNORECASE,
    ),
)

_INI_LOGIN_RE = re.compile(r"^\s*Login\s*=\s*(\d{4,15})\s*$", re.IGNORECASE | re.MULTILINE)
_INI_SERVER_RE = re.compile(r"^\s*Server\s*=\s*([^\r\n]+?)\s*$", re.IGNORECASE | re.MULTILINE)


def infer_account_type_from_server(server: str) -> str:
    """Best-effort DEMO/REAL tag from a broker server name when account is not active."""
    s = (server or "").strip().lower()
    if not s:
        return "MT5"
    if any(tok in s for tok in ("demo", "trial", "practice", "contest", "paper", "sim")):
        return "DEMO"
    if any(tok in s for tok in ("real", "live", "prod")):
        return "REAL"
    return "MT5"


def _read_mt5_text(path: Path, max_bytes: int = 2_000_000) -> str:
    """Read an MT5 log/ini file supporting UTF-16LE (Windows MT5 default) and UTF-8."""
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    if len(raw) > max_bytes:
        raw = raw[-max_bytes:]
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        try:
            return raw.decode("utf-16", errors="ignore")
        except UnicodeDecodeError:
            pass
    # Heuristic for BOM-less UTF-16LE (many null bytes)
    if b"\x00" in raw[:400]:
        try:
            return raw.decode("utf-16-le", errors="ignore")
        except UnicodeDecodeError:
            pass
    return raw.decode("utf-8", errors="ignore")


def scan_terminal_data_dir(data_dir: Path, *, max_log_files: int = 25) -> list[dict[str, Any]]:
    """Discover MT5 login/server pairs from a terminal data directory (common.ini + logs)."""
    found: dict[int, dict[str, Any]] = {}
    if not data_dir.exists() or not data_dir.is_dir():
        return []

    terminal_path = ""
    origin_file = data_dir / "origin.txt"
    if origin_file.exists():
        origin_txt = _read_mt5_text(origin_file, max_bytes=4096).strip()
        if origin_txt:
            terminal_path = origin_txt.splitlines()[0].strip()

    # 1. config/common.ini (active or last-used login in this terminal)
    common_ini = data_dir / "config" / "common.ini"
    if common_ini.exists():
        txt = _read_mt5_text(common_ini, max_bytes=200_000)
        m_login = _INI_LOGIN_RE.search(txt)
        m_server = _INI_SERVER_RE.search(txt)
        if m_login:
            login = int(m_login.group(1))
            server = m_server.group(1).strip() if m_server else ""
            if login > 0:
                found[login] = {
                    "login": login,
                    "server": server,
                    "account_type": infer_account_type_from_server(server),
                    "terminal_path": terminal_path,
                    "source": "mt5_common_ini",
                }

    # 2. logs/*.log (every account authorized in this terminal)
    logs_dir = data_dir / "logs"
    if logs_dir.exists() and logs_dir.is_dir():
        try:
            log_files = sorted(
                logs_dir.glob("*.log"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:max_log_files]
        except OSError:
            log_files = []
        for lf in log_files:
            txt = _read_mt5_text(lf)
            if not txt:
                continue
            for pat in _LOG_AUTH_PATTERNS:
                for m in pat.finditer(txt):
                    login = int(m.group(1))
                    server = m.group(2).strip().rstrip(",;:")
                    if login <= 0:
                        continue
                    prev = found.get(login)
                    if prev is None or (not prev.get("server") and server):
                        found[login] = {
                            "login": login,
                            "server": server,
                            "account_type": infer_account_type_from_server(server),
                            "terminal_path": terminal_path,
                            "source": "mt5_logs",
                        }

    return list(found.values())


def load_known_accounts(registry_path: Path) -> dict[int, dict[str, Any]]:
    """Load non-sensitive known MT5 accounts registry (never contains passwords)."""
    if not registry_path.exists():
        return {}
    try:
        raw = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    items = raw.get("accounts", []) if isinstance(raw, dict) else []
    out: dict[int, dict[str, Any]] = {}
    for row in items:
        if not isinstance(row, dict):
            continue
        try:
            login = int(row["login"])
        except (KeyError, TypeError, ValueError):
            continue
        if login <= 0:
            continue
        out[login] = {
            "login": login,
            "server": str(row.get("server") or ""),
            "account_type": str(row.get("account_type") or infer_account_type_from_server(str(row.get("server") or ""))),
            "name": str(row.get("name") or ""),
            "company": str(row.get("company") or ""),
            "currency": str(row.get("currency") or ""),
            "balance": row.get("balance"),
            "equity": row.get("equity"),
            "margin_mode": str(row.get("margin_mode") or ""),
            "last_seen_utc": str(row.get("last_seen_utc") or ""),
            "source": str(row.get("source") or "registry"),
        }
    return out


def record_known_account(
    registry_path: Path,
    acct: dict[str, Any],
    *,
    source: str = "mt5_live",
) -> None:
    """Persist non-sensitive account metadata atomically to known_accounts.json."""
    login = int(acct.get("login") or 0)
    if login <= 0:
        return
    known = load_known_accounts(registry_path)
    prev = known.get(login, {})
    server = str(acct.get("server") or prev.get("server") or "")
    acct_type = str(
        acct.get("account_type")
        or prev.get("account_type")
        or infer_account_type_from_server(server)
    )
    known[login] = {
        "login": login,
        "server": server,
        "account_type": acct_type,
        "name": str(acct.get("name") or prev.get("name") or ""),
        "company": str(acct.get("company") or prev.get("company") or ""),
        "currency": str(acct.get("currency") or prev.get("currency") or ""),
        "balance": acct.get("balance") if acct.get("balance") is not None else prev.get("balance"),
        "equity": acct.get("equity") if acct.get("equity") is not None else prev.get("equity"),
        "margin_mode": str(acct.get("margin_mode") or prev.get("margin_mode") or ""),
        "last_seen_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": source,
    }
    payload = {
        "version": 1,
        "updated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "accounts": sorted(known.values(), key=lambda x: str(x.get("last_seen_utc") or ""), reverse=True),
    }
    atomic_save_json(registry_path, payload)


def _scan_journal_sqlite_accounts(base_data_dir: Path) -> list[dict[str, Any]]:
    """Recover account logins & servers from existing local journal SQLite databases."""
    out: list[dict[str, Any]] = []
    if not base_data_dir.exists():
        return out
    for db_path in sorted(base_data_dir.glob("*/journal.sqlite3")):
        try:
            conn = sqlite3.connect(str(db_path), timeout=2.0)
            try:
                rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            finally:
                conn.close()
            login = int(rows.get("account_login") or 0)
            server = str(rows.get("account_server") or "")
            if login > 0:
                out.append(
                    {
                        "login": login,
                        "server": server,
                        "account_type": infer_account_type_from_server(server),
                        "source": "journal_db",
                    }
                )
        except Exception:
            continue
    return out


def _collect_mt5_terminal_dirs(mt5: Any | None, extra_dirs: Sequence[Path] | None = None) -> list[Path]:
    dirs: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        try:
            key = str(p.resolve()).lower()
        except OSError:
            key = str(p).lower()
        if key not in seen and p.exists() and p.is_dir():
            seen.add(key)
            dirs.append(p)

    if extra_dirs:
        for p in extra_dirs:
            _add(Path(p))

    if mt5 is not None and hasattr(mt5, "terminal_info"):
        try:
            term = mt5.terminal_info()
            if term is not None:
                dp = str(getattr(term, "data_path", "") or "").strip()
                if dp:
                    _add(Path(dp))
        except Exception:
            pass

    # Standard Windows MetaQuotes terminal data root (all installed MT5 terminals)
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        mq_root = Path(appdata) / "MetaQuotes" / "Terminal"
        if mq_root.exists() and mq_root.is_dir():
            try:
                for child in mq_root.iterdir():
                    if child.is_dir() and len(child.name) >= 16:
                        _add(child)
            except OSError:
                pass

    return dirs


def discover_mt5_accounts(
    mt5: Any | None,
    base_data_dir: Path,
    *,
    active_account: dict[str, Any] | None = None,
    registry_path: Path | None = None,
    extra_terminal_dirs: Sequence[Path] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate all available MT5 accounts (active + saved MT5 logs/ini + registry + journals)."""
    reg_path = registry_path or (base_data_dir / "known_accounts.json")
    merged: dict[int, dict[str, Any]] = {}

    def _upsert(entry: dict[str, Any], *, prefer_incoming: bool = False) -> None:
        login = int(entry.get("login") or 0)
        if login <= 0:
            return
        cur = merged.get(login)
        if cur is None:
            merged[login] = {
                "login": login,
                "server": str(entry.get("server") or ""),
                "account_type": str(
                    entry.get("account_type")
                    or infer_account_type_from_server(str(entry.get("server") or ""))
                ),
                "name": str(entry.get("name") or ""),
                "company": str(entry.get("company") or ""),
                "currency": str(entry.get("currency") or ""),
                "balance": entry.get("balance"),
                "equity": entry.get("equity"),
                "margin_mode": str(entry.get("margin_mode") or ""),
                "last_seen_utc": str(entry.get("last_seen_utc") or ""),
                "is_active": bool(entry.get("is_active", False)),
                "source": str(entry.get("source") or "discovered"),
            }
            return
        for k in ("server", "account_type", "name", "company", "currency", "margin_mode", "last_seen_utc"):
            val = str(entry.get(k) or "")
            if val and (prefer_incoming or not cur.get(k) or (k == "account_type" and cur.get(k) == "MT5")):
                cur[k] = val
        for k in ("balance", "equity"):
            if entry.get(k) is not None and (prefer_incoming or cur.get(k) is None):
                cur[k] = entry.get(k)
        if entry.get("is_active"):
            cur["is_active"] = True
            cur["source"] = str(entry.get("source") or "mt5_live")

    # 1. Existing local journal SQLite DBs
    for row in _scan_journal_sqlite_accounts(base_data_dir):
        _upsert(row)

    # 2. MT5 terminal data directories (common.ini + logs/*.log)
    for tdir in _collect_mt5_terminal_dirs(mt5, extra_dirs=extra_terminal_dirs):
        for row in scan_terminal_data_dir(tdir):
            _upsert(row)

    # 3. Persistent known accounts registry (richer metadata from prior connections)
    for row in load_known_accounts(reg_path).values():
        _upsert(row, prefer_incoming=True)

    # 4. Currently active connected MT5 account (authoritative live state)
    if active_account and int(active_account.get("login") or 0) > 0:
        _upsert({**active_account, "is_active": True, "source": "mt5_live"}, prefer_incoming=True)

    # Sort: active account first, then most recently seen, then login ascending
    accounts = list(merged.values())
    accounts.sort(
        key=lambda a: (
            not bool(a.get("is_active")),
            "" if a.get("last_seen_utc") else "z",
            "" if not a.get("last_seen_utc") else "".join(chr(255 - ord(c)) for c in str(a["last_seen_utc"])[:19]),
            int(a["login"]),
        )
    )
    return accounts


def switch_mt5_account(mt5: Any, login: int, server: str = "") -> dict[str, Any]:
    """Switch the open MT5 terminal to a saved account using MT5's stored password.

    Calls the official `mt5.login(login, server=server)` API without a password so MT5
    applies the saved credential from its own terminal database.
    """
    target_login = int(login)
    if target_login <= 0:
        raise ValueError("MT5 account login must be a positive integer.")
    target_server = (server or "").strip()

    # Check if MT5 is already connected to this exact account
    cur = mt5.account_info() if hasattr(mt5, "account_info") else None
    if cur is not None and int(getattr(cur, "login", 0) or 0) == target_login:
        cur_srv = str(getattr(cur, "server", "") or "")
        if not target_server or cur_srv.lower() == target_server.lower():
            term = mt5.terminal_info() if hasattr(mt5, "terminal_info") else None
            return describe_account(mt5, cur, term)

    if not hasattr(mt5, "login"):
        raise RuntimeError("Connected MT5 interface does not support account switching (mt5.login missing).")

    authorized = False
    if target_server:
        try:
            authorized = bool(mt5.login(target_login, server=target_server))
        except TypeError:
            authorized = bool(mt5.login(target_login))
    if not authorized:
        # Retry with bare login so MT5 resolves both server & saved password from accounts.dat
        authorized = bool(mt5.login(target_login))

    if not authorized:
        err = mt5.last_error() if hasattr(mt5, "last_error") else "login_failed"
        raise RuntimeError(
            f"MT5 could not switch to account #{target_login}"
            f"{f' ({target_server})' if target_server else ''}: {err}. "
            "Ensure 'Save password' is enabled for this account in MetaTrader 5 Navigator, "
            "or log into it once inside MT5."
        )

    acct = mt5.account_info()
    if acct is None or int(getattr(acct, "login", 0) or 0) != target_login:
        actual = int(getattr(acct, "login", 0) or 0) if acct is not None else 0
        raise RuntimeError(
            f"MT5 login returned success but active account is #{actual}, expected #{target_login}."
        )

    term = mt5.terminal_info() if hasattr(mt5, "terminal_info") else None
    return describe_account(mt5, acct, term)
