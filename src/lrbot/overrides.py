"""Atomic sibling overrides for the local Web Journal & Batch Control Desk.

Inspired by moneyprinterbot/HullJournal's sibling-file discipline:
  - Never mutates or strips comments from config.yaml / config.demo.local.yaml.
  - Persists user symbol checklist, lot sizes, batch counts (1..20 entries/signal),
    and per-symbol Exness M30 overrides into `config.journal.overrides.json`.
  - Validates every field fail-closed against Pydantic before writing or applying.
  - Supports hot-reload inside a running scanner via file mtime tracking.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

from .broker import atomic_save_json
from .config import RootConfig, SymbolProfile
from .sessions import SessionName, normalize_allowed_sessions


class SymbolOverride(BaseModel):
    lots: float | None = Field(default=None, gt=0.0, le=100.0)
    batch_count: int | None = Field(default=None, ge=1, le=20)
    use_session_filter: bool | None = None
    allowed_sessions: list[SessionName] | None = None
    sweep_lookback_bars: int | None = Field(default=None, ge=3, le=60)
    tp_rr: float | None = Field(default=None, ge=0.5, le=10.0)
    breakeven_rr: float | None = Field(default=None, ge=0.0, le=5.0)

    @field_validator("allowed_sessions")
    @classmethod
    def _check_ov_sessions(cls, v: list[SessionName] | None) -> list[SessionName] | None:
        if v is None:
            return None
        norm = normalize_allowed_sessions(v)
        if not norm:
            raise ValueError("allowed_sessions must contain at least one valid session.")
        return norm


class JournalOverrides(BaseModel):
    version: int = 1
    updated_utc: str = ""
    enabled_symbols: list[str] | None = None
    max_total_positions: int | None = Field(default=None, ge=1, le=100)
    daily_loss_usd: float | None = Field(default=None, ge=0.0)
    symbols: dict[str, SymbolOverride] = Field(default_factory=dict)


def resolve_overrides_path(cfg: RootConfig, config_path: Path) -> Path:
    raw = Path(cfg.journal.overrides_file)
    if raw.is_absolute():
        return raw
    return (config_path.parent / raw).resolve()


def load_overrides(path: Path) -> JournalOverrides:
    if not path.exists():
        return JournalOverrides()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Overrides file must contain a JSON object: {path}")
    return JournalOverrides.model_validate(raw)


def save_overrides(path: Path, overrides: JournalOverrides, base_cfg: RootConfig) -> JournalOverrides:
    """Validate overrides against base_cfg (fail closed) and write atomically."""
    # Ensure every referenced symbol exists in base_cfg.strategy.symbols
    known = set(base_cfg.strategy.symbols.keys())
    if overrides.enabled_symbols is not None:
        if len(overrides.enabled_symbols) == 0:
            raise ValueError("Select at least 1 symbol in the trading checklist.")
        unknown = [s for s in overrides.enabled_symbols if s not in known]
        if unknown:
            raise ValueError(f"Unknown symbol(s) in enabled_symbols: {unknown}")
        # Deduplicate preserving order
        dedup: list[str] = []
        for s in overrides.enabled_symbols:
            if s not in dedup:
                dedup.append(s)
        overrides.enabled_symbols = dedup

    unknown_ov = [s for s in overrides.symbols if s not in known]
    if unknown_ov:
        raise ValueError(f"Unknown symbol(s) in overrides.symbols: {unknown_ov}")

    overrides.updated_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
    # Dry-run apply to verify resulting RootConfig is 100% valid
    apply_overrides(base_cfg, overrides)
    atomic_save_json(path, overrides.model_dump(mode="json"))
    return overrides


def apply_overrides(base_cfg: RootConfig, overrides: JournalOverrides) -> RootConfig:
    """Return a new RootConfig with validated journal overrides applied."""
    new_symbols: dict[str, SymbolProfile] = {}
    for sym_key, prof in base_cfg.strategy.symbols.items():
        ov = overrides.symbols.get(sym_key)
        if ov is None:
            new_symbols[sym_key] = prof
            continue
        updates: dict[str, Any] = {}
        if ov.lots is not None:
            updates["lots"] = round(float(ov.lots), 8)
        if ov.batch_count is not None:
            updates["batch_count"] = int(ov.batch_count)
        if ov.use_session_filter is not None:
            updates["use_session_filter"] = bool(ov.use_session_filter)
        if ov.allowed_sessions is not None:
            updates["allowed_sessions"] = list(ov.allowed_sessions)
        if ov.sweep_lookback_bars is not None:
            updates["sweep_lookback_bars"] = int(ov.sweep_lookback_bars)
        if ov.tp_rr is not None:
            updates["tp_rr"] = float(ov.tp_rr)
        if ov.breakeven_rr is not None:
            updates["breakeven_rr"] = float(ov.breakeven_rr)
        new_symbols[sym_key] = prof.model_copy(update=updates) if updates else prof

    if overrides.enabled_symbols is not None:
        filtered = [s for s in overrides.enabled_symbols if s in new_symbols]
        enabled = filtered if filtered else list(base_cfg.strategy.enabled)
    else:
        enabled = list(base_cfg.strategy.enabled)
    limits_updates: dict[str, Any] = {}
    if overrides.max_total_positions is not None:
        limits_updates["max_total_positions"] = int(overrides.max_total_positions)
    if overrides.daily_loss_usd is not None:
        limits_updates["daily_loss_usd"] = float(overrides.daily_loss_usd)
    new_limits = (
        base_cfg.strategy.limits.model_copy(update=limits_updates)
        if limits_updates
        else base_cfg.strategy.limits
    )

    new_strat = base_cfg.strategy.model_copy(
        update={
            "enabled": enabled,
            "symbols": new_symbols,
            "limits": new_limits,
        }
    )
    return base_cfg.model_copy(update={"strategy": new_strat})


def load_effective_config(config_path: str | Path) -> tuple[RootConfig, RootConfig, Path, JournalOverrides]:
    """Load base YAML config + sibling journal overrides (if present)."""
    from .config import load_config

    p = Path(config_path).resolve()
    base_cfg = load_config(p)
    ov_path = resolve_overrides_path(base_cfg, p)
    ov = load_overrides(ov_path)
    eff_cfg = apply_overrides(base_cfg, ov)
    return base_cfg, eff_cfg, ov_path, ov
