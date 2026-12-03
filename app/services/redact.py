"""Scrub API keys, tokens and passwords out of anything that gets logged.

The leak this closes: an HTTP error's text includes the request URL, and the RA
V1 API carries the key in the query string (`?z=user&y=<key>`) — SABnzbd too
(`apikey=`). That text flowed through `applog` into `app_logs` (and `/api/logs`).

Two layers, applied to every app_logs write (`logger.log`) and every stdlib log
record (`install_logging_redaction`):
  1. patterns — secret-named query params, `Bearer …`, `X-Api-Key: …`
  2. values  — the exact secrets configured in Settings (any setting whose key
     names a key/token/password/secret, extension settings included), so a key
     that turns up anywhere else is caught too. Cached; refreshed at startup, on
     Settings save, and at most every `_TTL` seconds from the app_logs write path.

Leaf module: imports only the stdlib (the DB is touched lazily in `refresh_secrets`).
"""

import logging
import re
import time

MASK = "***"

_SECRET_PARAMS = (
    "y", "apikey", "api_key", "api-key", "key", "token", "access_token", "auth",
    "password", "passwd", "pwd", "pass", "secret", "client_secret",
)
_PARAM_RE = re.compile(
    r"(?i)([?&;](?:" + "|".join(re.escape(p) for p in _SECRET_PARAMS) + r")=)[^&\s'\"\\#,;)\]}]+")
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{6,}")
_HEADER_RE = re.compile(
    r"(?i)((?:x-api-key|api-key|authorization)[\"']?\s*[:=]\s*[\"']?)(?!bearer\b)[^\s\"\\',}]{6,}")
_SECRET_SETTING_RE = re.compile(r"(?i)(api_?key|token|password|passwd|secret)")

_MIN_VALUE_LEN = 6      # shorter values would mask ordinary words
_TTL = 60.0

_values: list[str] = []
_loaded_at = 0.0


def is_secret_setting(key: str) -> bool:
    return bool(_SECRET_SETTING_RE.search(key or ""))


def set_secrets(values) -> None:
    global _values, _loaded_at
    vals = {v.strip() for v in values if v and len(v.strip()) >= _MIN_VALUE_LEN}
    _values = sorted(vals, key=len, reverse=True)   # longest first: no partial masks
    _loaded_at = time.monotonic()


def refresh_secrets() -> None:
    """Reload the configured secret values from AppSetting. Never raises."""
    try:
        from sqlmodel import Session, select
        from app.db.database import engine
        from app.db.models import AppSetting
        with Session(engine) as session:
            rows = session.exec(select(AppSetting)).all()
        set_secrets(r.value for r in rows if is_secret_setting(r.key))
    except Exception:
        pass


def refresh_if_stale() -> None:
    if time.monotonic() - _loaded_at > _TTL:
        refresh_secrets()


def redact(text, values=None):
    """`text` with secrets replaced by `***`. Non-strings pass through untouched."""
    if not isinstance(text, str) or not text:
        return text
    for v in (_values if values is None else values):
        if v in text:
            text = text.replace(v, MASK)
    text = _PARAM_RE.sub(lambda m: m.group(1) + MASK, text)
    text = _BEARER_RE.sub(lambda m: m.group(1) + MASK, text)
    return _HEADER_RE.sub(lambda m: m.group(1) + MASK, text)


_installed = False


def install_logging_redaction() -> None:
    """Redact every stdlib log record (uvicorn tracebacks, httpx, app loggers) as it's
    created — a record factory, so it covers all handlers without touching each one."""
    global _installed
    if _installed:
        return
    _installed = True
    base = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        record = base(*args, **kwargs)
        try:
            msg = record.getMessage()
            clean = redact(msg)
            if clean != msg:
                record.msg, record.args = clean, None
            if record.exc_info and record.exc_info[1] is not None:
                tb = logging.Formatter().formatException(record.exc_info)
                clean_tb = redact(tb)
                if clean_tb != tb:
                    record.exc_text = clean_tb   # Formatter uses exc_text when set
        except Exception:
            pass
        return record

    logging.setLogRecordFactory(factory)
