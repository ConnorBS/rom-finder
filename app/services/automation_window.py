"""Automation window — an optional daily time range that AUTOMATED heavy work is
confined to (scheduled tasks and the ingest of finished torrent/usenet jobs).

Leaf module: imports only `app.db`, `app.services.settings` and the stdlib.

Two settings, `automation_window_start` / `automation_window_end` (local server
time `HH:MM`, the same clock the scheduler's task times use). Both empty (the
default) = no restriction. `start > end` crosses midnight (23:00 → 06:00).
Start is inclusive, end exclusive. `start == end` has no length, so it is treated
as "no restriction" rather than "never".

Nothing in here is consulted by a manual action. The only callers are the
scheduler loop and the `should_continue` / `ingest_allowed` callables it hands to
the work it starts; a user-triggered run passes neither, so it is never held back.
"""

from datetime import datetime, time, timedelta

from sqlmodel import Session

from app.services import settings as app_settings

START_KEY = "automation_window_start"
END_KEY = "automation_window_end"


def now() -> datetime:
    """Local server time. The one clock this feature reads (tests replace it)."""
    return datetime.now()


def parse_hhmm(value: str) -> time | None:
    """`"23:00"` → `time(23, 0)`; anything else (empty, malformed) → None."""
    try:
        h, m = (int(x) for x in str(value).strip().split(":")[:2])
        return time(h, m)
    except (ValueError, TypeError, AttributeError):
        return None


def get_window(session: Session) -> tuple[time, time] | None:
    """The configured window, or None when automation is unrestricted (unset,
    half-set, malformed, or zero-length)."""
    start = parse_hhmm(app_settings.get(session, START_KEY, ""))
    end = parse_hhmm(app_settings.get(session, END_KEY, ""))
    if start is None or end is None or start == end:
        return None
    return start, end


def is_open(at: datetime, start: time, end: time) -> bool:
    t = at.time()
    if start < end:
        return start <= t < end
    return t >= start or t < end          # crosses midnight


def _next_at(at: datetime, t: time) -> datetime:
    """The next moment strictly after `at` whose clock time is `t`."""
    candidate = at.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
    return candidate if candidate > at else candidate + timedelta(days=1)


def allowed(at: datetime | None = None) -> bool:
    """True when automated work may start/continue right now. Always True with no
    window configured. Fails open: a settings read error must not stall automation."""
    try:
        from app.db.database import engine
        with Session(engine) as session:
            window = get_window(session)
    except Exception:
        return True
    if window is None:
        return True
    return is_open(at or now(), *window)


def status(session: Session, at: datetime | None = None) -> dict:
    """Snapshot for `/api/status.automation` and the Scheduler page. Times are local
    server time (naive ISO), like the scheduler's task times."""
    at = at or now()
    window = get_window(session)
    out = {
        "window_start": app_settings.get(session, START_KEY, ""),
        "window_end": app_settings.get(session, END_KEY, ""),
        "configured": window is not None,
        "allowed": True,
        "now": at.replace(microsecond=0).isoformat(),
        "next_open": None,
        "next_close": None,
    }
    if window is None:
        return out
    start, end = window
    open_now = is_open(at, start, end)
    out["allowed"] = open_now
    next_open = _next_at(at, start)
    out["next_open"] = next_open.isoformat()
    out["next_close"] = (_next_at(at, end) if open_now else _next_at(next_open, end)).isoformat()
    return out
