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
