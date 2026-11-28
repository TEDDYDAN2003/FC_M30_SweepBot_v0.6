"""DST-aware institutional trading session classifier & session liquidity extractor.

Supports Top-Down Session Analysis:
  - London session (Europe/London local clock — automatically handles GMT/BST DST)
  - New York session (America/New_York local clock — automatically handles EST/EDT DST)
  - London / New York Overlap (LDN_NY_OVERLAP — peak XAUUSD & GBPJPY liquidity)
  - Asian range tracking (for Asian High / Asian Low liquidity sweep levels)
  - Prior Day High / Low (PDH / PDL) and Current Session High / Low extraction
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from typing import TYPE_CHECKING, Literal, Sequence
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from .indicators import Bar

SessionName = Literal["LONDON", "LDN_NY_OVERLAP", "NEW_YORK", "ASIA", "OFF_SESSION"]
TradableSessionName = Literal["ASIA", "LONDON", "LDN_NY_OVERLAP", "NEW_YORK"]

CANONICAL_SESSION_ORDER: tuple[SessionName, ...] = (
    "ASIA",
    "LONDON",
    "LDN_NY_OVERLAP",
    "NEW_YORK",
)

# Dropdown presets shared by config, preflight, and the Web Journal UI.
SESSION_PRESETS: tuple[dict[str, object], ...] = (
    {
        "key": "ASIA_LONDON_OVERLAP",
        "label": "Asia + London + Overlap",
        "use_session_filter": True,
        "allowed_sessions": ["ASIA", "LONDON", "LDN_NY_OVERLAP"],
    },
    {
        "key": "LONDON_OVERLAP",
        "label": "London + Overlap",
        "use_session_filter": True,
        "allowed_sessions": ["LONDON", "LDN_NY_OVERLAP"],
    },
    {
        "key": "OVERLAP_ONLY",
        "label": "Overlap Only (Peak)",
        "use_session_filter": True,
        "allowed_sessions": ["LDN_NY_OVERLAP"],
    },
    {
        "key": "OVERLAP_NY",
        "label": "Overlap + NY (US Cash)",
        "use_session_filter": True,
        "allowed_sessions": ["LDN_NY_OVERLAP", "NEW_YORK"],
    },
    {
        "key": "LONDON_OVERLAP_NY",
        "label": "London + Overlap + NY",
        "use_session_filter": True,
        "allowed_sessions": ["LONDON", "LDN_NY_OVERLAP", "NEW_YORK"],
    },
    {
        "key": "ALL_24H",
        "label": "24h (All Sessions)",
        "use_session_filter": False,
        "allowed_sessions": ["ASIA", "LONDON", "LDN_NY_OVERLAP", "NEW_YORK"],
    },
    {
        "key": "ASIA_ONLY",
        "label": "Asia Only",
        "use_session_filter": True,
        "allowed_sessions": ["ASIA"],
    },
    {
        "key": "LONDON_ONLY",
        "label": "London Only",
        "use_session_filter": True,
        "allowed_sessions": ["LONDON"],
    },
    {
        "key": "NY_ONLY",
        "label": "Post-London NY Only",
        "use_session_filter": True,
        "allowed_sessions": ["NEW_YORK"],
    },
)

_PRESET_BY_KEY: dict[str, dict[str, object]] = {str(p["key"]): p for p in SESSION_PRESETS}
_SESSION_SHORT_LABELS: dict[str, str] = {
    "ASIA": "Asia",
    "LONDON": "London",
    "LDN_NY_OVERLAP": "Overlap",
    "NEW_YORK": "NY",
    "OFF_SESSION": "Off-Session",
}


def normalize_allowed_sessions(sessions: Sequence[str]) -> list[SessionName]:
    """Deduplicate and order session names canonically."""
    upper = {str(s).strip().upper() for s in sessions if str(s).strip()}
    ordered: list[SessionName] = [s for s in CANONICAL_SESSION_ORDER if s in upper]
    if "OFF_SESSION" in upper:
        ordered.append("OFF_SESSION")
    return ordered


def session_preset_for(enabled: bool, allowed_sessions: Sequence[str]) -> str:
    """Resolve (enabled, allowed_sessions) to a preset key or 'CUSTOM'."""
    if not enabled:
        return "ALL_24H"
    norm = tuple(normalize_allowed_sessions(allowed_sessions))
    for p in SESSION_PRESETS:
        if bool(p["use_session_filter"]) and tuple(p["allowed_sessions"]) == norm:  # type: ignore[arg-type]
            return str(p["key"])
    return "CUSTOM"


def session_label_for(enabled: bool, allowed_sessions: Sequence[str]) -> str:
    """Return a clean human-readable label for a symbol's session rule."""
    key = session_preset_for(enabled, allowed_sessions)
    if key in _PRESET_BY_KEY:
        return str(_PRESET_BY_KEY[key]["label"])
    norm = normalize_allowed_sessions(allowed_sessions)
    if not norm:
        return "Custom"
    return " + ".join(_SESSION_SHORT_LABELS.get(s, s) for s in norm)


def preset_to_session_rule(preset_key: str) -> tuple[bool, list[SessionName]]:
    """Map a dropdown preset key to (use_session_filter, allowed_sessions)."""
    key = str(preset_key).strip().upper()
    p = _PRESET_BY_KEY.get(key)
    if p is None:
        raise ValueError(f"Unknown session preset: {preset_key!r}")
    return bool(p["use_session_filter"]), list(p["allowed_sessions"])  # type: ignore[arg-type]


LONDON_TZ = ZoneInfo("Europe/London")
NEW_YORK_TZ = ZoneInfo("America/New_York")
UTC_TZ = timezone.utc


def parse_hhmm(raw: str) -> dtime:
    parts = raw.strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Expected HH:MM time string, got {raw!r}")
    h, m = int(parts[0]), int(parts[1])
    return dtime(hour=h, minute=m)


def in_clock_window(now_t: dtime, start_t: dtime, end_t: dtime) -> bool:
    if start_t == end_t:
        return False
    if start_t < end_t:
        return start_t <= now_t < end_t
    return now_t >= start_t or now_t < end_t


@dataclass(frozen=True, slots=True)
class SessionState:
    active_session: SessionName
    in_london: bool
    in_new_york: bool
    is_overlap: bool
    in_asia: bool
    entry_allowed: bool
    block_reason: str | None = None


@dataclass(frozen=True, slots=True)
class SessionLiquidity:
    pdh: float | None = None          # Prior UTC day high
    pdl: float | None = None          # Prior UTC day low
    asian_high: float | None = None   # Today's Asian session high (completed or in-progress)
    asian_low: float | None = None    # Today's Asian session low
    london_high: float | None = None  # Today's London session high
    london_low: float | None = None   # Today's London session low
    session_high: float | None = None # Current active session high
    session_low: float | None = None  # Current active session low


def classify_session(
    now_epoch_s: float,
    *,
    london_start: str = "08:00",
    london_end: str = "16:30",
    ny_start: str = "08:00",
    ny_end: str = "17:00",
    asia_start_utc: str = "00:00",
    asia_end_utc: str = "07:00",
    enabled: bool = True,
    allowed_sessions: Sequence[str] = ("LONDON", "LDN_NY_OVERLAP", "NEW_YORK"),
    blackout_reason: str | None = None,
) -> SessionState:
    """Classify the exact institutional session at `now_epoch_s` with full DST handling."""
    dt_utc = datetime.fromtimestamp(now_epoch_s, UTC_TZ)
    dt_ldn = dt_utc.astimezone(LONDON_TZ)
    dt_ny = dt_utc.astimezone(NEW_YORK_TZ)

    in_ldn = in_clock_window(dt_ldn.time(), parse_hhmm(london_start), parse_hhmm(london_end))
    in_ny = in_clock_window(dt_ny.time(), parse_hhmm(ny_start), parse_hhmm(ny_end))
    in_asia = in_clock_window(dt_utc.time(), parse_hhmm(asia_start_utc), parse_hhmm(asia_end_utc))
    is_overlap = in_ldn and in_ny

    if is_overlap:
        active: SessionName = "LDN_NY_OVERLAP"
    elif in_ldn:
        active = "LONDON"
    elif in_ny:
        active = "NEW_YORK"
    elif in_asia:
        active = "ASIA"
    else:
        active = "OFF_SESSION"

    if blackout_reason:
        return SessionState(
            active_session=active,
            in_london=in_ldn,
            in_new_york=in_ny,
            is_overlap=is_overlap,
            in_asia=in_asia,
            entry_allowed=False,
            block_reason=blackout_reason,
        )

    if not enabled:
        return SessionState(
            active_session=active,
            in_london=in_ldn,
            in_new_york=in_ny,
            is_overlap=is_overlap,
            in_asia=in_asia,
            entry_allowed=True,
            block_reason=None,
        )

    allowed_set = {s.upper() for s in allowed_sessions}
    # Allow if the exact active session is enabled (overlap also matches if LONDON or NEW_YORK is allowed
    # only when LDN_NY_OVERLAP itself is in allowed_set — keep explicit!)
    if active in allowed_set:
        return SessionState(
            active_session=active,
            in_london=in_ldn,
            in_new_york=in_ny,
            is_overlap=is_overlap,
            in_asia=in_asia,
            entry_allowed=True,
            block_reason=None,
        )

    return SessionState(
        active_session=active,
        in_london=in_ldn,
        in_new_york=in_ny,
        is_overlap=is_overlap,
        in_asia=in_asia,
        entry_allowed=False,
        block_reason=f"outside_allowed_sessions_{active.lower()}",
    )


def extract_session_liquidity(
    closed_bars: Sequence[Bar],
    now_epoch_s: float,
    *,
    london_start: str = "08:00",
    london_end: str = "16:30",
    ny_start: str = "08:00",
    ny_end: str = "17:00",
    asia_start_utc: str = "00:00",
    asia_end_utc: str = "07:00",
) -> SessionLiquidity:
    """Causally derive Prior Day H/L, Asian H/L, London H/L & active Session H/L from closed bars."""
    if not closed_bars:
        return SessionLiquidity()

    now_utc = datetime.fromtimestamp(now_epoch_s, UTC_TZ)
    today_date = now_utc.date()
    prev_date = today_date - timedelta(days=1)

    ldn_s, ldn_e = parse_hhmm(london_start), parse_hhmm(london_end)
    ny_s, ny_e = parse_hhmm(ny_start), parse_hhmm(ny_end)
    as_s, as_e = parse_hhmm(asia_start_utc), parse_hhmm(asia_end_utc)

    cur_sess = classify_session(
        now_epoch_s,
        london_start=london_start,
        london_end=london_end,
        ny_start=ny_start,
        ny_end=ny_end,
        asia_start_utc=asia_start_utc,
        asia_end_utc=asia_end_utc,
        enabled=False,
    ).active_session

    pdh = pdl = asian_h = asian_l = ldn_h = ldn_l = sess_h = sess_l = None

    # Find the most recent trading day strictly before today (handles Mondays -> Friday PDH/PDL!)
    prior_day_date = None
    for b in reversed(closed_bars):
        b_date = datetime.fromtimestamp(b.t, UTC_TZ).date()
        if b_date < today_date:
            prior_day_date = b_date
            break
    if prior_day_date is None:
        prior_day_date = prev_date

    for b in closed_bars:
        if b.t >= now_epoch_s:
            continue
        dt_u = datetime.fromtimestamp(b.t, UTC_TZ)
        b_date = dt_u.date()

        if b_date == prior_day_date:
            pdh = b.h if pdh is None else max(pdh, b.h)
            pdl = b.l if pdl is None else min(pdl, b.l)
            continue

        if b_date != today_date:
            continue

        dt_l = dt_u.astimezone(LONDON_TZ)
        dt_n = dt_u.astimezone(NEW_YORK_TZ)
        b_in_asia = in_clock_window(dt_u.time(), as_s, as_e)
        b_in_ldn = in_clock_window(dt_l.time(), ldn_s, ldn_e)
        b_in_ny = in_clock_window(dt_n.time(), ny_s, ny_e)

        if b_in_asia:
            asian_h = b.h if asian_h is None else max(asian_h, b.h)
            asian_l = b.l if asian_l is None else min(asian_l, b.l)
        if b_in_ldn:
            ldn_h = b.h if ldn_h is None else max(ldn_h, b.h)
            ldn_l = b.l if ldn_l is None else min(ldn_l, b.l)

        # Track active session's running range
        if (
            (cur_sess == "LONDON" and b_in_ldn)
            or (cur_sess == "NEW_YORK" and b_in_ny)
            or (cur_sess == "LDN_NY_OVERLAP" and (b_in_ldn or b_in_ny))
            or (cur_sess == "ASIA" and b_in_asia)
        ):
            sess_h = b.h if sess_h is None else max(sess_h, b.h)
            sess_l = b.l if sess_l is None else min(sess_l, b.l)

    return SessionLiquidity(
        pdh=pdh,
        pdl=pdl,
        asian_high=asian_h,
        asian_low=asian_l,
        london_high=ldn_h,
        london_low=ldn_l,
        session_high=sess_h,
        session_low=sess_l,
    )


def _today_window_epochs(
    now_utc: datetime,
    tz: ZoneInfo | timezone,
    start_hhmm: str,
    end_hhmm: str,
) -> tuple[int, int]:
    """Compute today's DST-accurate (start_epoch_s, end_epoch_s) for a local clock window."""
    local_now = now_utc.astimezone(tz)
    s_t = parse_hhmm(start_hhmm)
    e_t = parse_hhmm(end_hhmm)
    start_dt = datetime.combine(local_now.date(), s_t, tzinfo=tz)
    end_dt = datetime.combine(local_now.date(), e_t, tzinfo=tz)
    if end_dt <= start_dt:
        end_dt = end_dt + timedelta(days=1)
    return int(start_dt.timestamp()), int(end_dt.timestamp())


def build_session_advisory(
    now_epoch_s: float,
    *,
    london_start: str = "08:00",
    london_end: str = "16:30",
    ny_start: str = "08:00",
    ny_end: str = "17:00",
    asia_start_utc: str = "00:00",
    asia_end_utc: str = "07:00",
    rollover_start: str | None = "21:55",
    rollover_end: str | None = "23:05",
    rollover_tz: str = "UTC",
    blackout_reason: str | None = None,
) -> dict[str, object]:
    """Return a clear, plain-English live session warning (no stats) for the Journal UI.

    Explicitly warns the trader during the specific do-not-trade windows:
      - Weekend market closure (Fri 17:00 NY -> Sun 17:00 NY)
      - Daily rollover / maintenance blackout (spread widening)
      - Post-London New York afternoon (after London closes at 16:30 UK until 17:00 NY)
      - Quiet off-session gaps (Pre-London & Late US before Asia open)
      - Asia session (Gold & Silver OK; avoid FX pairs until London opens)
    """
    dt_utc = datetime.fromtimestamp(now_epoch_s, UTC_TZ)
    dt_ny = dt_utc.astimezone(NEW_YORK_TZ)
    dt_ldn = dt_utc.astimezone(LONDON_TZ)

    st = classify_session(
        now_epoch_s,
        london_start=london_start,
        london_end=london_end,
        ny_start=ny_start,
        ny_end=ny_end,
        asia_start_utc=asia_start_utc,
        asia_end_utc=asia_end_utc,
        enabled=False,
        blackout_reason=blackout_reason,
    )

    # Exact today windows in epoch seconds so the browser converts cleanly to local time
    ldn_close_dt = datetime.combine(dt_ldn.date(), parse_hhmm(london_end), tzinfo=LONDON_TZ)
    ny_close_dt = datetime.combine(dt_ny.date(), parse_hhmm(ny_end), tzinfo=NEW_YORK_TZ)
    if ny_close_dt <= ldn_close_dt:
        ny_close_dt = ny_close_dt + timedelta(days=1)

    asia_s, asia_e = _today_window_epochs(dt_utc, UTC_TZ, asia_start_utc, asia_end_utc)
    avoid_windows: list[dict[str, object]] = [
        {
            "key": "POST_LONDON_NY",
            "label": "Post-London NY (Avoid Gold & FX)",
            "start_epoch_s": int(ldn_close_dt.timestamp()),
            "end_epoch_s": int(ny_close_dt.timestamp()),
        }
    ]
    if rollover_start and rollover_end:
        ro_s, ro_e = _today_window_epochs(dt_utc, ZoneInfo(rollover_tz), rollover_start, rollover_end)
        avoid_windows.append(
            {
                "key": "ROLLOVER",
                "label": "Daily Rollover (Avoid All)",
                "start_epoch_s": ro_s,
                "end_epoch_s": ro_e,
            }
        )
    avoid_windows.append(
        {
            "key": "ASIA_FX",
            "label": "Asia (Avoid FX — Gold OK)",
            "start_epoch_s": asia_s,
            "end_epoch_s": asia_e,
        }
    )

    # FX/Gold weekend check (Fri >= 17:00 NY through Sun < 17:00 NY)
    ny_close_t = parse_hhmm(ny_end)
    is_weekend_closed = (
        dt_ny.weekday() == 5
        or (dt_ny.weekday() == 4 and dt_ny.time() >= ny_close_t)
        or (dt_ny.weekday() == 6 and dt_ny.time() < ny_close_t)
    )

    if is_weekend_closed:
        severity = "block"
        active_code = "WEEKEND"
        active_label = "Weekend Closed"
        is_dnt = True
        headline = "Do Not Trade — Weekend Market Close"
        message = "Gold and FX markets are closed for the weekend. Wait for market open before taking new trades."
    elif blackout_reason == "rollover_blackout":
        severity = "block"
        active_code = "ROLLOVER"
        active_label = "Daily Rollover"
        is_dnt = True
        headline = "Do Not Trade — Daily Rollover Window"
        message = "Spreads widen sharply during daily broker rollover. Stay out of new entries until rollover finishes."
    elif blackout_reason == "maintenance_blackout":
        severity = "block"
        active_code = "MAINTENANCE"
        active_label = "Broker Maintenance"
        is_dnt = True
        headline = "Do Not Trade — Broker Maintenance Window"
        message = "Daily broker maintenance is active. Avoid new entries until normal market hours resume."
    elif st.active_session == "NEW_YORK":
        severity = "avoid"
        active_code = "NEW_YORK"
        active_label = "Post-London NY"
        is_dnt = True
        headline = "Do Not Trade Gold or FX — Post-London NY Afternoon"
        message = "London has closed and Gold/FX follow-through tends to fade into chop. Sit out new Gold & FX entries until Asia or London reopens."
    elif st.active_session == "OFF_SESSION":
        severity = "avoid"
        active_code = "OFF_SESSION"
        active_label = "Quiet Gap"
        is_dnt = True
        headline = "Do Not Trade — Quiet Off-Session Gap"
        message = "Liquidity is thin between major sessions. Wait for Asia (Gold) or London (Gold & FX) to open."
    elif st.active_session == "ASIA":
        severity = "caution"
        active_code = "ASIA"
        active_label = "Asia Session"
        is_dnt = False
        headline = "Asia Session — Gold OK, Do Not Trade FX Pairs"
        message = "Good window for Gold and Silver, but keep FX pairs paused until London opens."
    elif st.active_session == "LONDON":
        severity = "good"
        active_code = "LONDON"
        active_label = "London Session"
        is_dnt = False
        headline = "Good Window — London Session"
        message = "Active session liquidity. Clear to trade Gold and FX majors."
    else:
        severity = "prime"
        active_code = "LDN_NY_OVERLAP"
        active_label = "London–NY Overlap"
        is_dnt = False
        headline = "Prime Trading Window — London–NY Overlap"
        message = "Best liquidity and cleanest moves of the day across Gold, FX, and US Indices."

    return {
        "severity": severity,
        "active_session": active_code,
        "active_label": active_label,
        "is_do_not_trade": is_dnt,
        "headline": headline,
        "message": message,
        "avoid_windows": avoid_windows,
    }

