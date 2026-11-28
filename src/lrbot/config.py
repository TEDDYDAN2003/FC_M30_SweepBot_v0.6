"""Validated Pydantic v2 configuration schema & top-down session/SMC config helpers."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from .sessions import (
    SessionName,
    SessionState,
    build_session_advisory,
    classify_session,
    in_clock_window,
    normalize_allowed_sessions,
    parse_hhmm,
)

TF_MINUTES: dict[str, int] = {
    "M1": 1,
    "M2": 2,
    "M3": 3,
    "M4": 4,
    "M5": 5,
    "M6": 6,
    "M10": 10,
    "M12": 12,
    "M15": 15,
    "M20": 20,
    "M30": 30,
    "H1": 60,
    "H4": 240,
}

ALLOWED_PARENT_TFS = ("M4", "M5", "M6", "M10", "M12", "M15", "M20", "M30", "H1")
ALLOWED_LTF_TFS = ("AUTO", "M1", "M2", "M3", "M5")
ALLOWED_MID_LTF_TFS = ("AUTO", "NONE", "M3", "M5", "M15")
ALLOWED_HTF_TFS = ("AUTO", "NONE", "M15", "M30", "H1", "H4")


def resolve_ltf_name(parent_tf: str, setting: str = "AUTO") -> str:
    """Choose the primary lower inspection timeframe (e.g. M1 for M15)."""
    if setting != "AUTO":
        if TF_MINUTES[setting] >= TF_MINUTES[parent_tf]:
            return "M1"
        return setting
    mins = TF_MINUTES[parent_tf]
    if mins <= 15:
        return "M1"
    if mins <= 30:
        return "M3"
    return "M5"


def resolve_mid_ltf_name(parent_tf: str, setting: str = "AUTO") -> str | None:
    """Choose the secondary mid-LTF inspection timeframe (e.g. M5 for M15/M30, M15 for H1)."""
    if setting == "NONE":
        return None
    p_mins = TF_MINUTES[parent_tf]
    if setting != "AUTO":
        return setting if TF_MINUTES[setting] < p_mins else None
    if p_mins >= 60:
        return "M15"
    if p_mins >= 12:
        return "M5"
    return None


def resolve_htf_name(parent_tf: str, setting: str = "AUTO") -> str | None:
    """Choose the higher timeframe for top-down structural & P/D bias (e.g. H1 for M15)."""
    if setting == "NONE":
        return None
    p_mins = TF_MINUTES[parent_tf]
    if setting != "AUTO":
        return setting if TF_MINUTES[setting] > p_mins else None
    if p_mins >= 60:
        return "H4"
    if p_mins >= 15:
        return "H1"
    return "M30"


class RunConfig(BaseModel):
    mode: Literal["paper", "live", "demo", "real"] = "paper"
    market_close_timezone: str = "Etc/GMT-2"

    @field_validator("market_close_timezone")
    @classmethod
    def _valid_tz(cls, v: str) -> str:
        ZoneInfo(v)
        return v


class Mt5Config(BaseModel):
    terminal_path: str = ""


class SafetyConfig(BaseModel):
    emergency_flatten_hotkey_file: str = "KILL_SWITCH"
    allow_real_accounts: bool = True
    require_usd_hedging_demo: bool = False


class RolloverWindow(BaseModel):
    start: str = "21:55"
    end: str = "23:05"
    tz: str = "UTC"

    @field_validator("start", "end")
    @classmethod
    def _check_hhmm(cls, v: str) -> str:
        parse_hhmm(v)
        return v

    @field_validator("tz")
    @classmethod
    def _check_tz(cls, v: str) -> str:
        ZoneInfo(v)
        return v


class TradingSessionsConfig(BaseModel):
    """Top-down institutional session filter (Asia, London, LDN/NY Overlap, New York)."""

    enabled: bool = True
    allowed_sessions: list[SessionName] = Field(
        default_factory=lambda: ["LONDON", "LDN_NY_OVERLAP"],
        min_length=1,
    )
    london_start: str = "08:00"      # Europe/London (DST-aware)
    london_end: str = "16:30"
    ny_start: str = "08:00"          # America/New_York (DST-aware)
    ny_end: str = "17:00"
    asia_start_utc: str = "00:00"    # UTC Asian range (used for Asian H/L liquidity)
    asia_end_utc: str = "07:00"

    @field_validator(
        "london_start", "london_end", "ny_start", "ny_end", "asia_start_utc", "asia_end_utc"
    )
    @classmethod
    def _check_times(cls, v: str) -> str:
        parse_hhmm(v)
        return v

    @field_validator("allowed_sessions")
    @classmethod
    def _normalize_sessions(cls, v: list[SessionName]) -> list[SessionName]:
        norm = normalize_allowed_sessions(v)
        if not norm:
            raise ValueError("allowed_sessions must contain at least one valid session.")
        return norm


class SessionsConfig(BaseModel):
    maintenance_start: str | None = "23:45"
    maintenance_end: str | None = "01:05"
    rollover_blackout: RolloverWindow | None = Field(default_factory=RolloverWindow)
    trading_sessions: TradingSessionsConfig = Field(default_factory=TradingSessionsConfig)

    @model_validator(mode="after")
    def _check_maintenance(self) -> "SessionsConfig":
        if (self.maintenance_start is None) != (self.maintenance_end is None):
            raise ValueError("Provide both maintenance_start and maintenance_end, or neither.")
        if self.maintenance_start and self.maintenance_end:
            parse_hhmm(self.maintenance_start)
            parse_hhmm(self.maintenance_end)
        return self

    def blackout_reason(self, now_epoch_s: float, market_tz: str) -> str | None:
        if self.maintenance_start and self.maintenance_end:
            local_dt = datetime.fromtimestamp(now_epoch_s, ZoneInfo(market_tz))
            if in_clock_window(
                local_dt.time(),
                parse_hhmm(self.maintenance_start),
                parse_hhmm(self.maintenance_end),
            ):
                return "maintenance_blackout"
        if self.rollover_blackout is not None:
            ro = self.rollover_blackout
            ro_dt = datetime.fromtimestamp(now_epoch_s, ZoneInfo(ro.tz))
            if in_clock_window(
                ro_dt.time(),
                parse_hhmm(ro.start),
                parse_hhmm(ro.end),
            ):
                return "rollover_blackout"
        return None

    def evaluate_session(self, now_epoch_s: float, market_tz: str) -> SessionState:
        """Return full DST-aware session classification and whether new entries are allowed."""
        bo = self.blackout_reason(now_epoch_s, market_tz)
        ts = self.trading_sessions
        return classify_session(
            now_epoch_s,
            london_start=ts.london_start,
            london_end=ts.london_end,
            ny_start=ts.ny_start,
            ny_end=ts.ny_end,
            asia_start_utc=ts.asia_start_utc,
            asia_end_utc=ts.asia_end_utc,
            enabled=ts.enabled,
            allowed_sessions=ts.allowed_sessions,
            blackout_reason=bo,
        )

    def session_advisory(self, now_epoch_s: float, market_tz: str) -> dict[str, object]:
        """Return a simple, plain-English live trading-time warning (no stats)."""
        bo = self.blackout_reason(now_epoch_s, market_tz)
        ts = self.trading_sessions
        ro = self.rollover_blackout
        return build_session_advisory(
            now_epoch_s,
            london_start=ts.london_start,
            london_end=ts.london_end,
            ny_start=ts.ny_start,
            ny_end=ts.ny_end,
            asia_start_utc=ts.asia_start_utc,
            asia_end_utc=ts.asia_end_utc,
            rollover_start=ro.start if ro is not None else None,
            rollover_end=ro.end if ro is not None else None,
            rollover_tz=ro.tz if ro is not None else "UTC",
            blackout_reason=bo,
        )


class IndicatorConfig(BaseModel):
    ema_fast: int = Field(9, ge=2, le=100)
    ema_slow: int = Field(21, ge=3, le=200)
    ema_macro: int = Field(50, ge=10, le=500)
    atr_period: int = Field(14, ge=2, le=100)
    adx_period: int = Field(14, ge=2, le=100)
    min_adx: float = Field(14.0, ge=0.0, le=60.0)
    bb_period: int = Field(20, ge=5, le=100)
    bb_dev: float = Field(2.0, gt=0.1, le=5.0)
    kc_mult: float = Field(1.5, gt=0.1, le=5.0)
    swing_depth: int = Field(3, ge=1, le=20)
    require_macro_align: bool = False

    @model_validator(mode="after")
    def _check_periods(self) -> "IndicatorConfig":
        if not (self.ema_fast < self.ema_slow < self.ema_macro):
            raise ValueError("Require ema_fast < ema_slow < ema_macro.")
        return self


class FibonacciConfig(BaseModel):
    enabled: bool = True
    major_swing_lookback: int = Field(40, ge=10, le=200)
    min_major_leg_atr: float = Field(3.0, ge=0.5, le=20.0)
    pullback_min: float = Field(0.15, ge=0.0, le=0.618)
    pullback_max: float = Field(0.786, gt=0.236, le=0.95)
    allow_if_no_major_leg: bool = True

    @model_validator(mode="after")
    def _check_bounds(self) -> "FibonacciConfig":
        if self.pullback_min >= self.pullback_max:
            raise ValueError("fibonacci.pullback_min must be < pullback_max.")
        return self


class PremiumDiscountConfig(BaseModel):
    """Core dealing-range rule: buy in Discount (<= 50%), sell in Premium (>= 50%).

    Reversal & deep EMA 21 entries enforce strict <= 50% (BUY) / >= 50% (SELL).
    Active BOS trend continuation EMA 9 / OB_EMA9 entries use the continuation
    pullback band so clean 9 EMA trend rides aren't starved waiting for deep
    reversals while extreme chasing remains blocked.
    """

    enabled: bool = True
    buy_max_pd: float = Field(0.50, gt=0.10, le=0.75)
    sell_min_pd: float = Field(0.50, ge=0.25, lt=0.90)
    continuation_buy_max_pd: float = Field(0.72, gt=0.10, le=0.95)
    continuation_sell_min_pd: float = Field(0.28, ge=0.05, lt=0.90)
    min_room_to_extreme_pd: float = Field(0.18, ge=0.0, le=0.45)
    swing_fallback_lookback: int = Field(40, ge=10, le=200)
    min_range_atr: float = Field(1.5, ge=0.5, le=15.0)


class SMCConfig(BaseModel):
    """Causal Smart Money Concepts: Order Blocks, FVGs, iFVGs, Liquidity, Regime & Momentum."""

    enabled: bool = True
    lookback_bars: int = Field(80, ge=20, le=250)
    min_fvg_atr: float = Field(0.12, ge=0.01, le=2.0)
    ob_disp_atr: float = Field(1.15, ge=0.3, le=5.0)
    ob_lookback: int = Field(6, ge=1, le=20)
    eq_level_tol_atr: float = Field(0.15, ge=0.02, le=1.0)
    sweep_recent_bars: int = Field(6, ge=1, le=30)
    block_ranging_regime: bool = True
    ranging_max_overlap_ratio: float = Field(0.72, ge=0.35, le=0.98)
    max_recent_choch_flips: int = Field(2, ge=1, le=10)
    choch_whipsaw_window_bars: int = Field(18, ge=6, le=60)
    reversal_window_bars: int = Field(8, ge=1, le=30)
    allow_reversal_entries: bool = True
    block_opposing_ob: bool = True
    min_room_to_opposing_ob_atr: float = Field(0.55, ge=0.0, le=3.0)
    block_opposing_fvg: bool = False
    zone_touch_tol_atr: float = Field(0.25, ge=0.0, le=1.5)
    enable_ob_reaction_bridge: bool = True
    ob_bridge_max_dist_ema_atr: float = Field(1.0, ge=0.0, le=2.5)
    max_pullback_bars_after_extreme: int = Field(5, ge=0, le=30)
    climax_absorption_wick_ratio: float = Field(0.40, ge=0.25, le=0.85)
    prior_opposing_disp_atr: float = Field(1.25, ge=0.5, le=5.0)
    premium_discount: PremiumDiscountConfig = Field(default_factory=PremiumDiscountConfig)


class TopDownConfig(BaseModel):
    """Higher-timeframe alignment for Top-Down Market Structure context."""

    htf_timeframe: Literal["AUTO", "NONE", "M15", "M30", "H1", "H4"] = "AUTO"
    require_htf_alignment: bool = False
    block_htf_opposite_extreme_pd: bool = False


class Mode4RefinementConfig(BaseModel):
    """Use FC_ImpulseDisplacement_Pro Mode 4 (Line-Touch Reaction) signals as refinement."""

    mode: Literal["confluence", "strict", "off"] = "confluence"
    recent_signal_bars: int = Field(3, ge=1, le=15)
    min_confluence_score: int = Field(1, ge=0, le=5)
    min_wick_ratio: float = Field(0.35, ge=0.05, le=0.85)
    min_body_atr: float = Field(0.18, ge=0.02, le=2.0)
    max_spike_atr: float = Field(3.20, ge=1.0, le=10.0)
    max_prior_same_dir: int = Field(1, ge=0, le=5)


class LineReactionConfig(BaseModel):
    touch_tol_atr: float = Field(0.25, ge=0.0, le=1.5)
    max_close_from_ema_atr: float = Field(1.85, ge=0.25, le=5.0)
    min_ema_sep_atr: float = Field(0.12, ge=0.0, le=2.0)
    enable_ema21_second_line: bool = True
    ltf_timeframe: Literal["AUTO", "M1", "M2", "M3", "M5"] = "AUTO"
    mid_ltf_timeframe: Literal["AUTO", "NONE", "M3", "M5", "M15"] = "AUTO"
    late_candle_wait_frac: float = Field(0.22, ge=0.05, le=0.45)
    next_bar_inspect_frac: float = Field(0.28, ge=0.05, le=0.60)
    early_confirm_window_frac: float = Field(0.75, ge=0.20, le=0.95)
    min_reject_move_atr: float = Field(0.08, ge=0.0, le=1.0)
    require_ltf_momentum: bool = True
    require_ltf_structure_guard: bool = True
    ltf_swing_depth: int = Field(2, ge=1, le=10)
    block_ltf_squeeze: bool = True
    min_rejection_wick_ratio: float = Field(0.30, ge=0.05, le=0.85)
    cooldown_bars: int = Field(2, ge=0, le=30)


class SweepReactionConfig(BaseModel):
    """Institutional Pullback Liquidity-Sweep + EMA 9/21 Line-Reaction parameters.

    Empirically validated across XAUUSD, GBPJPY & EURUSD on 2024-2025 causal M1
    Bid/Ask replay (positive PF & Net R across all three asset classes net of real
    spreads & commissions):
      - Requires aligned higher-timeframe order flow (H1 EMA 9/21/50 + optional H4 EMA 9/21).
      - Fires when a completed parent candle (M30 default) sweeps the prior local
        pullback liquidity pool (6h = 12 M30 bars), interacts with the EMA 9/21 dynamic
        zone, and reclaims cleanly back inside with a genuine rejection wick.
      - Enforces symbol-agnostic spread-to-ATR efficiency so dead spread-heavy bars
        are automatically skipped on ANY instrument (Metals, JPY crosses, FX, Indices).
    """

    sweep_lookback_bars: int = Field(12, ge=3, le=60)
    min_wick_ratio: float = Field(0.35, ge=0.10, le=0.85)
    min_range_atr: float = Field(0.60, ge=0.10, le=3.0)
    require_ema_zone_touch: bool = True
    ema9_touch_tol_atr: float = Field(0.15, ge=0.0, le=1.5)
    ema21_close_tol_atr: float = Field(0.50, ge=0.0, le=2.0)
    require_trend_candle_color: bool = False
    require_h4_alignment: bool = True
    max_spread_atr: float = Field(0.16, gt=0.01, le=1.0)
    cooldown_bars: int = Field(4, ge=0, le=30)


class RiskConfig(BaseModel):
    sl_mode: Literal["sweep_wick_invalidation", "tight_invalidation", "ema21_anchor"] = "tight_invalidation"
    sl_buffer_atr: float = Field(0.20, ge=0.0, le=2.0)
    min_sl_atr: float = Field(0.65, ge=0.25, le=5.0)
    max_ema9_sl_atr: float = Field(1.40, ge=0.40, le=5.0)
    max_sl_atr: float = Field(1.80, ge=0.50, le=10.0)
    tp_mode: Literal["rr", "structure_capped", "cash_usd"] = "rr"
    tp_rr: float = Field(1.40, ge=0.50, le=10.0)
    min_tp_rr: float = Field(1.15, ge=0.50, le=10.0)
    max_tp_rr: float = Field(1.85, ge=0.50, le=10.0)
    early_exit_on_sweep_failure: bool = True
    sweep_failure_buffer_atr: float = Field(0.10, ge=0.0, le=1.0)
    early_exit_on_ema9_disrespect: bool = True
    early_exit_on_ema21_disrespect: bool = True
    fakeout_mfe_atr: float = Field(0.30, ge=0.05, le=3.0)
    fakeout_snapback_atr: float = Field(0.15, ge=0.0, le=2.0)
    exit_on_choch: bool = True
    breakeven_rr: float = Field(0.0, ge=0.0, le=5.0)

    @model_validator(mode="after")
    def _check_sl_range(self) -> "RiskConfig":
        if self.min_sl_atr > self.max_sl_atr:
            raise ValueError("risk.min_sl_atr must be <= risk.max_sl_atr.")
        if self.min_sl_atr > self.max_ema9_sl_atr:
            raise ValueError("risk.min_sl_atr must be <= risk.max_ema9_sl_atr.")
        if self.min_tp_rr > self.max_tp_rr:
            raise ValueError("risk.min_tp_rr must be <= risk.max_tp_rr.")
        return self


class LimitsConfig(BaseModel):
    max_positions_per_lane: int = Field(1, ge=1, le=20)
    max_total_positions: int = Field(25, ge=1, le=100)
    daily_loss_usd: float = Field(0.0, ge=0.0)
    max_quote_age_s: float = Field(5.0, ge=1.0, le=60.0)
    deviation_points: int = Field(20, ge=1, le=200)


class JournalConfig(BaseModel):
    """Local HTTP journal & batch control desk configuration (127.0.0.1:8765)."""

    host: str = "127.0.0.1"
    port: int = Field(8765, ge=1024, le=65535)
    poll_seconds: float = Field(2.0, ge=0.5, le=30.0)
    backfill_days: int = Field(30, ge=1, le=365)
    data_dir: str = "data/journal"
    overrides_file: str = "config.journal.overrides.json"


class SymbolProfile(BaseModel):
    broker_symbol: str | None = None
    aliases: list[str] = Field(default_factory=list)
    lots: float = Field(0.05, gt=0.0)
    batch_count: int = Field(1, ge=1, le=20)
    target_usd: float = Field(10.0, gt=0.0)
    pip_size: float = Field(0.01, gt=0.0)
    max_spread: float | None = Field(default=None, gt=0.0)
    use_session_filter: bool | None = None
    allowed_sessions: list[SessionName] | None = None
    sweep_lookback_bars: int | None = Field(default=None, ge=3, le=60)
    tp_rr: float | None = Field(default=None, ge=0.5, le=10.0)
    breakeven_rr: float | None = Field(default=None, ge=0.0, le=5.0)
    validation_tier: Literal["VALIDATED", "OPTIONAL", "RETIRED", "EXPERIMENTAL"] = "EXPERIMENTAL"
    notes: str = ""

    @field_validator("allowed_sessions")
    @classmethod
    def _check_symbol_sessions(cls, v: list[SessionName] | None) -> list[SessionName] | None:
        if v is None:
            return None
        norm = normalize_allowed_sessions(v)
        if not norm:
            raise ValueError("allowed_sessions must contain at least one valid session.")
        return norm


class StrategyConfig(BaseModel):
    enabled: list[str] = Field(min_length=1)
    timeframes: list[str] = Field(default_factory=lambda: ["M30"], min_length=1)
    entry_mode: Literal["sweep_reaction", "line_reaction"] = "line_reaction"
    magic: int = Field(26112840, ge=1)
    indicator: IndicatorConfig = Field(default_factory=IndicatorConfig)
    sweep_reaction: SweepReactionConfig = Field(default_factory=SweepReactionConfig)
    fibonacci: FibonacciConfig = Field(default_factory=FibonacciConfig)
    top_down: TopDownConfig = Field(default_factory=TopDownConfig)
    smc: SMCConfig = Field(default_factory=SMCConfig)
    mode4_refinement: Mode4RefinementConfig = Field(default_factory=Mode4RefinementConfig)
    line_reaction: LineReactionConfig = Field(default_factory=LineReactionConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    symbols: dict[str, SymbolProfile]

    @field_validator("timeframes")
    @classmethod
    def _check_tfs(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for tf in v:
            name = tf.upper()
            if name not in ALLOWED_PARENT_TFS:
                raise ValueError(
                    f"Unsupported timeframe {tf!r}; choose from {ALLOWED_PARENT_TFS}."
                )
            if name not in out:
                out.append(name)
        return out

    @model_validator(mode="after")
    def _check_enabled_symbols(self) -> "StrategyConfig":
        missing = [k for k in self.enabled if k not in self.symbols]
        if missing:
            raise ValueError(f"strategy.enabled references unknown symbols: {missing}")
        return self

    def for_symbol(self, symbol_key: str) -> "StrategyConfig":
        """Return a StrategyConfig with any per-symbol sweep/risk overrides applied."""
        prof = self.symbols.get(symbol_key)
        if prof is None:
            return self
        sr_updates: dict[str, object] = {}
        if prof.sweep_lookback_bars is not None:
            sr_updates["sweep_lookback_bars"] = prof.sweep_lookback_bars
        risk_updates: dict[str, object] = {}
        if prof.tp_rr is not None:
            risk_updates["tp_rr"] = prof.tp_rr
        if prof.breakeven_rr is not None:
            risk_updates["breakeven_rr"] = prof.breakeven_rr
        if not sr_updates and not risk_updates:
            return self
        updates: dict[str, object] = {}
        if sr_updates:
            updates["sweep_reaction"] = self.sweep_reaction.model_copy(update=sr_updates)
        if risk_updates:
            updates["risk"] = self.risk.model_copy(update=risk_updates)
        return self.model_copy(update=updates)


class RootConfig(BaseModel):
    run: RunConfig = Field(default_factory=RunConfig)
    mt5: Mt5Config = Field(default_factory=Mt5Config)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    sessions: SessionsConfig = Field(default_factory=SessionsConfig)
    journal: JournalConfig = Field(default_factory=JournalConfig)
    strategy: StrategyConfig

    def sessions_for_symbol(self, symbol_key: str) -> SessionsConfig:
        """Return SessionsConfig honoring per-symbol session filter & allowed sessions.

        Note: rollover_blackout and maintenance windows ALWAYS remain active.
        """
        prof = self.strategy.symbols.get(symbol_key)
        if prof is None:
            return self.sessions
        updates: dict[str, object] = {}
        if (
            prof.use_session_filter is not None
            and prof.use_session_filter != self.sessions.trading_sessions.enabled
        ):
            updates["enabled"] = prof.use_session_filter
        if prof.allowed_sessions is not None:
            updates["allowed_sessions"] = list(prof.allowed_sessions)
        if not updates:
            return self.sessions
        ts = self.sessions.trading_sessions.model_copy(update=updates)
        return self.sessions.model_copy(update={"trading_sessions": ts})


def load_config(path: str | Path) -> RootConfig:
    p = Path(path)
    raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Config root must be a YAML mapping: {p}")
    return RootConfig.model_validate(raw)
