"""RomM scan hook — ask a RomM server to rescan the platform(s) whose folder changed.

After rom-finder files, moves or deletes a ROM inside a library root, the call site
hands the affected console folder to `request_scan` (or a file path to
`request_scan_for_paths`). Requests are COALESCED: every call re-arms one quiet-period
timer, and when it fires a single flush covers every folder touched in the burst — so a
50-file approve-all is one scan, not 50.

Contract (RomM 5.4 OpenAPI): `POST /api/tasks/scan` with a `ScanPayload`, authenticated
by a client token sent as `Authorization: Bearer <token>` (scope `tasks.run`; the
platform lookup needs `platforms.read`). Folders are resolved to platform ids by matching
`GET /api/platforms` → `fs_slug` case-insensitively; a folder RomM doesn't know yet has no
id, so it is covered by a `new_platforms` scan instead.

RomM runs one scan at a time and answers `409 Conflict` while one is in progress. That is
not a failure: the folders are put back in the queue and retried every RETRY_SECONDS (up
to MAX_BUSY_RETRIES), so a change made during a long scan is still picked up afterwards.

Nothing here ever raises into a caller — a RomM outage must not fail a download or move.
"""
import asyncio
import os
import time
from datetime import datetime
from typing import Iterable, Optional

import httpx
from sqlmodel import Session

from app.services import logger as applog
from app.services import settings as app_settings

# Scan once the library has been quiet this long; MAX_WAIT bounds a never-quiet burst
# (a long bulk move) so RomM still catches up while it runs.
QUIET_SECONDS = 60.0
MAX_WAIT_SECONDS = 600.0
_HTTP_TIMEOUT = 30.0
# RomM answers 409 while another scan is running — wait this long and ask again.
RETRY_SECONDS = 300.0
MAX_BUSY_RETRIES = 36          # 36 x 5 min = 3 h, longer than any scan seen so far

_pending: dict[str, str] = {}          # folder.lower() → folder as it is on disk
_first_pending_at: Optional[float] = None
_timer: Optional[asyncio.TimerHandle] = None
_flush_task: Optional[asyncio.Task] = None
_loop: Optional[asyncio.AbstractEventLoop] = None
_busy_retries = 0


class _RommBusy(Exception):
    """RomM returned 409: a scan is already running."""


def normalize_url(url: str) -> str:
    """Trim, drop a trailing slash, and default to https:// when no scheme was typed."""
    url = (url or "").strip().rstrip("/")
    if url and "://" not in url:
        url = "https://" + url
    return url


def _config() -> tuple[bool, str, str]:
    """(enabled, base_url, token) read in a short-lived session."""
    from app.db.database import engine
    with Session(engine) as session:
        enabled = app_settings.get_bool(session, "romm_enabled", False)
        url = normalize_url(app_settings.get(session, "romm_url", ""))
        token = app_settings.get(session, "romm_api_token", "").strip()
    return enabled, url, token


def _active() -> bool:
    enabled, url, token = _config()
    return bool(enabled and url and token)


def request_scan(folder_name: str) -> None:
    """Queue a RomM scan of the platform whose on-disk folder is `folder_name`.
    A no-op when the integration is off or unconfigured. Never raises."""
    request_scans([folder_name])


def request_scans(folder_names: Iterable[str]) -> None:
    try:
        folders = [f.strip() for f in folder_names if f and f.strip()]
        if not folders or not _active():
            return
        try:
            loop = asyncio.get_running_loop()
            _enqueue(loop, folders)
        except RuntimeError:
            # Called off the event loop (a threadpool route) — hop onto the app's loop.
            if _loop is not None and not _loop.is_closed():
                _loop.call_soon_threadsafe(_enqueue, _loop, folders)
    except Exception as exc:
        applog.warning("romm", f"Could not queue RomM scan: {exc}")


def request_scan_for_paths(paths: Iterable[str]) -> None:
    """Queue a scan for the console folder of each ROM path — the top-level folder under
    its library root, i.e. the name RomM sees on disk. Paths outside every root (a file
    still staged in the review dir) are ignored. Never raises."""
    try:
        paths = [p for p in paths if p]
        if not paths or not _active():
            return
        from app.db.database import engine
        from app.services import library_roots
        with Session(engine) as session:
            roots = library_roots.get_roots(session)
            folders: dict[str, str] = {}
            for p in paths:
                root = library_roots.root_for_path(roots, str(p))
                if root is None:
                    continue
                rel = os.path.relpath(os.path.normpath(str(p)), os.path.normpath(root.path))
                parts = rel.split(os.sep)
                if len(parts) >= 2 and parts[0] not in ("", ".", ".."):
                    folders.setdefault(parts[0].lower(), parts[0])
        request_scans(folders.values())
    except Exception as exc:
        applog.warning("romm", f"Could not queue RomM scan: {exc}")


def request_scan_for_path(path: str) -> None:
    request_scan_for_paths([path])


def bind_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Remember the app's event loop (lifespan startup) for off-loop callers."""
    global _loop
    _loop = loop


def _enqueue(loop: asyncio.AbstractEventLoop, folders: list[str],
             delay: Optional[float] = None) -> None:
    global _first_pending_at, _timer, _loop
    _loop = loop
    now = time.monotonic()
    for f in folders:
        _pending.setdefault(f.lower(), f)
    if _first_pending_at is None:
        _first_pending_at = now
    if _timer is not None:
        _timer.cancel()
    if delay is None:
        delay = min(QUIET_SECONDS, max(0.0, MAX_WAIT_SECONDS - (now - _first_pending_at)))
    _timer = loop.call_later(delay, _fire, loop)


def _fire(loop: asyncio.AbstractEventLoop) -> None:
    global _flush_task, _timer
    _timer = None
    _flush_task = loop.create_task(flush())   # keep a reference so it isn't GC'd mid-flight


async def flush() -> None:
    """Send the coalesced scan request(s) for everything queued. Never raises."""
    global _first_pending_at, _busy_retries
    folders = sorted(_pending.values(), key=str.lower)
    _pending.clear()
    _first_pending_at = None
    if not folders:
        return
    try:
        enabled, url, token = _config()
        if not (enabled and url and token):
            return   # switched off while the timer was pending
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
            resp = await client.get(f"{url}/api/platforms", headers=headers)
            resp.raise_for_status()
            by_slug = {
                str(p.get("fs_slug") or "").lower(): p.get("id")
                for p in resp.json() if isinstance(p, dict)
            }
            ids = sorted({by_slug[f.lower()] for f in folders if by_slug.get(f.lower()) is not None})
            unknown = [f for f in folders if by_slug.get(f.lower()) is None]
            if ids:
                r = await client.post(f"{url}/api/tasks/scan", headers=headers,
                                      json={"type": "quick", "platforms": ids})
                if r.status_code == 409:
                    raise _RommBusy()
                r.raise_for_status()
            if unknown:
                # No platform row yet → no id to scope by; this scan type only walks
                # folders RomM hasn't registered, so it stays cheap.
                r = await client.post(f"{url}/api/tasks/scan", headers=headers,
                                      json={"type": "new_platforms"})
                if r.status_code == 409:
                    raise _RommBusy()
                r.raise_for_status()
        _busy_retries = 0
        _record("ok", "")
        applog.info("romm", f"RomM scan requested: {', '.join(folders)}", {
            "folders": folders, "platform_ids": ids, "new_platform_folders": unknown,
        })
    except _RommBusy:
        _busy_retries += 1
        if _busy_retries > MAX_BUSY_RETRIES:
            _busy_retries = 0
            err = f"RomM was still scanning after {MAX_BUSY_RETRIES} retries; gave up"
            _record("error", err)
            applog.warning("romm", f"RomM scan request failed: {err}", {"folders": folders})
            return
        _record("busy", "")
        if _busy_retries == 1:
            applog.info("romm", "RomM is already scanning; will ask again when it is free",
                        {"folders": folders})
        try:
            _enqueue(asyncio.get_running_loop(), folders, delay=RETRY_SECONDS)
        except Exception as exc:
            applog.warning("romm", f"Could not re-queue RomM scan: {exc}", {"folders": folders})
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        _record("error", err)
        applog.warning("romm", f"RomM scan request failed: {err}", {"folders": folders})


def _record(result: str, error: str) -> None:
    try:
        from app.db.database import engine
        with Session(engine) as session:
            app_settings.set(session, "romm_last_request", datetime.utcnow().isoformat())
            app_settings.set(session, "romm_last_result", result)
            app_settings.set(session, "romm_last_error", error)
    except Exception:
        pass


def romm_status(session: Session) -> dict:
    """Snapshot for /api/status.romm + the Settings panel (never includes the token)."""
    url = normalize_url(app_settings.get(session, "romm_url", ""))
    token = app_settings.get(session, "romm_api_token", "").strip()
    return {
        "enabled": app_settings.get_bool(session, "romm_enabled", False),
        "configured": bool(url and token),
        "url": url,
        "pending_folders": sorted(_pending.values(), key=str.lower),
        "last_request": app_settings.get(session, "romm_last_request", "") or None,
        "last_result": app_settings.get(session, "romm_last_result", "") or None,
        "last_error": app_settings.get(session, "romm_last_error", "") or None,
    }
