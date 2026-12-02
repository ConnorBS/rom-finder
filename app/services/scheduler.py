"""Scheduled task runner — fires configured tasks at their daily local-time slot."""
import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from sqlmodel import Session, select

from app.db.database import engine
from app.db.models import AppSetting, LibraryEntry
from app.services import logger as applog
from app.services import settings as app_settings
from app.services.rahasher import ra_hash_or_fallback


def _get(session: Session, key: str, default: str = "") -> str:
    s = session.get(AppSetting, key)
    return s.value if s else default


def _set_last_run(key: str) -> None:
    with Session(engine) as session:
        s = session.get(AppSetting, key) or AppSetting(key=key)
        s.value = datetime.utcnow().isoformat()
        session.add(s)
        session.commit()


def _should_run(last_run_str: str, time_str: str, now: datetime | None = None,
                catch_up: bool = False) -> bool:
    """True if the local scheduled time has passed today and the task hasn't run since.

    `catch_up` (used only while an automation window is configured) also counts
    YESTERDAY's slot when today's hasn't arrived yet. Without it a task whose slot
    falls late in the day and outside the window (22:00 with a 01:00–06:00 window)
    would stop being "due" at midnight, before the window ever opened.
    """
    now = now or datetime.now()
    try:
        h, m = (int(x) for x in time_str.split(":"))
    except (ValueError, AttributeError):
        h, m = 4, 0
    scheduled_today = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if now < scheduled_today:
        if not catch_up:
            return False
        scheduled_today -= timedelta(days=1)   # most recent slot = yesterday's
    if not last_run_str:
        return True
    try:
        last = datetime.fromisoformat(last_run_str)
        return last < scheduled_today
    except ValueError:
        return True


def _stop(should_continue) -> bool:
    """True when an AUTOMATED run must stop before its next item (the automation
    window closed). `should_continue` is None for a manual run, which never stops."""
    return should_continue is not None and not should_continue()


_SCAN_RESUME_KEY = "sched_scan_resume_ids"


def _scan_resume_ids() -> list[int]:
    with Session(engine) as session:
        ids = app_settings.get_json(session, _SCAN_RESUME_KEY, [])
    return [i for i in ids if isinstance(i, int)] if isinstance(ids, list) else []


def _set_scan_resume_ids(ids: list[int]) -> None:
    import json
    with Session(engine) as session:
        app_settings.set(session, _SCAN_RESUME_KEY, json.dumps(ids))


async def run_scan(should_continue=None) -> dict:
    """Scan for new ROMs across all library roots, then hash + fetch covers + RA-verify each.

    `should_continue` is passed ONLY by the scheduler loop (never by Run now): it is
    asked before each file and, once it says no, the run finishes the file it is on,
    remembers the unfinished entries (`sched_scan_resume_ids`) and returns
    `interrupted`. The next run picks those entries up again.
    """
    from app.services import library_roots
    from app.services.hasher import hash_rom
    from app.services.rahasher import compute_ra_hash
    from app.services import activity as activity_store

    with Session(engine) as session:
        library_roots.reconcile_primary_path(session)
        roots = library_roots.get_roots(session)
        ra_username = _get(session, "ra_username")
        ra_api_key = _get(session, "ra_api_key")
        covers_readonly = _get(session, "covers_dir_readonly", "false") == "true"

    if not roots:
        return {"error": "No ROMs directory configured"}

    # Files renamed/moved outside the app keep their entry (and hash) instead of re-importing.
    with Session(engine) as session:
        library_roots.reconcile_moved(session, library_roots.get_roots(session))

    with Session(engine) as session:
        existing_paths = set(session.exec(select(LibraryEntry.file_path)).all())

    # --- Step 1: find new files across all roots ---
    cue_cache: dict[str, bool] = {}
    new_files: list[tuple[str, str, str, str, int]] = []  # (title, system, fname, fpath, root_id)
    for root, system, title, fname, fpath in library_roots.iter_rom_files(roots, cue_cache):
        if fpath in existing_paths:
            continue
        new_files.append((title, system, fname, fpath, root.id))
        existing_paths.add(fpath)

    # Entries a previous run imported but didn't finish (its automation window closed).
    existing_new = {f[3] for f in new_files}
    resume_ids = _scan_resume_ids()
    resume: list[tuple[str, str, str, str, int, int]] = []
    if resume_ids:
        with Session(engine) as session:
            for rid in resume_ids:
                e = session.get(LibraryEntry, rid)
                if e and e.file_path not in existing_new:
                    resume.append((e.game_title, e.system, e.file_name, e.file_path, e.root_id, e.id))

    if not new_files and not resume:
        if resume_ids:
            _set_scan_resume_ids([])
        _set_last_run("sched_scan_last_run")
        applog.info("scheduler", "Scan — library up to date, no new ROMs found")
        return {"added": 0, "hashed": 0, "verified": 0}

    # --- Step 2: insert into DB, collecting new IDs ---
    new_ids: list[int] = []
    with Session(engine) as session:
        for title, system, fname, fpath, root_id in new_files:
            e = LibraryEntry(game_title=title, system=system, file_name=fname,
                             file_path=fpath, root_id=root_id)
            session.add(e)
            session.flush()
            new_ids.append(e.id)
        session.commit()

    added = len(new_ids)
    if added:
        applog.info("scheduler", f"Scan: {added} new ROMs — hashing + covers + RA verify")
        from app.services import romm
        romm.request_scan_for_paths([f[3] for f in new_files])
    if resume:
        applog.info("scheduler", f"Scan: resuming {len(resume)} ROM(s) left unfinished by the last run")
        new_files = new_files + [r[:5] for r in resume]
        new_ids = new_ids + [r[5] for r in resume]
    # Persist the work set up front so a restart mid-run can't lose it either.
    _set_scan_resume_ids(new_ids)
    interrupted = False
    work_total = len(new_ids)

    # --- Step 3: hash each new entry ---
    # Hash with no session held across the await, committing each result on its own —
    # a batch-long write txn holds SQLite's write lock and 500s concurrent writes.
    batch_id = "scan-hash-batch"
    activity_store.start_batch(
        batch_id,
        f"Hashing {work_total} new ROM{'s' if work_total != 1 else ''}",
        work_total, "rehash", entry_ids=new_ids,
    )
    hashed = 0
    for (title, system, fname, fpath, root_id), eid in zip(new_files, new_ids):
        if _stop(should_continue):
            interrupted = True
            break
        with Session(engine) as session:
            entry = session.get(LibraryEntry, eid)
            already_hashed = bool(entry and entry.file_hash)
        if already_hashed:            # resumed entry that got its hash last time
            activity_store.increment(batch_id)
            continue
        p = Path(fpath)
        if not p.exists():
            activity_store.increment(batch_id)
            continue
        try:
            h, _ = await ra_hash_or_fallback(p, system)
        except Exception as exc:
            applog.warning("scheduler", f"Hash failed for {fname}: {exc}")
            activity_store.increment(batch_id)
            continue
        with Session(engine) as session:
            entry = session.get(LibraryEntry, eid)
            if entry:
                entry.file_hash = h
                entry.hashed_at = datetime.utcnow()
                session.add(entry)
                session.commit()
                hashed += 1
        activity_store.increment(batch_id)
    if interrupted:
        activity_store.finish(batch_id)   # don't leave a half-done batch in the tray

    # --- Step 4: fetch covers ---
    if not covers_readonly and not interrupted:
        from app.routers.collection import _fetch_cover_for_library
        for eid in new_ids:
            if _stop(should_continue):
                interrupted = True
                break
            with Session(engine) as session:
                entry = session.get(LibraryEntry, eid)
                if not entry or entry.cover_path:
                    continue
            await _fetch_cover_for_library(entry.id, entry.ra_game_id, entry.game_title, entry.system)

    # --- Step 5: RA verify ---
    verified = 0
    if ra_username and ra_api_key and not interrupted:
        from app.services.ra_client import RAClient
        ra = RAClient(ra_username, ra_api_key)
        with Session(engine) as session:
            verify_targets = []
            for eid in new_ids:
                entry = session.get(LibraryEntry, eid)
                if entry and entry.file_hash and not entry.ra_matched:
                    verify_targets.append((entry.id, entry.file_hash))
        # Look up with no session held across the await; commit each match on its own.
        for eid, file_hash in verify_targets:
            if _stop(should_continue):
                interrupted = True
                break
            try:
                match = await ra.lookup_hash(file_hash)
            except Exception as exc:
                applog.warning("scheduler", f"RA verify failed for entry {eid}: {exc}")
                continue
            if not match:
                continue
            with Session(engine) as session:
                entry = session.get(LibraryEntry, eid)
                if entry:
                    entry.ra_matched = True
                    entry.hash_verified = True
                    entry.ra_game_id = entry.ra_game_id or match.get("ID")
                    session.add(entry)
                    session.commit()
                    verified += 1

    if added or hashed or verified:
        from app.services.duplicates import recompute_duplicates
        with Session(engine) as session:
            recompute_duplicates(session)
    from app.services.saves import scan_saves   # refresh save flags (read-only)
    with Session(engine) as session:
        scan_saves(session)

    if interrupted:
        # Not stamped as run: the task stays due and resumes when the window reopens.
        applog.info("scheduler", f"Scan pipeline paused (automation window closed): {added} added, "
                                 f"{hashed} hashed, {verified} RA matched — the rest resumes next window")
        return {"added": added, "hashed": hashed, "verified": verified, "interrupted": True}

    _set_scan_resume_ids([])
    _set_last_run("sched_scan_last_run")
    applog.info("scheduler", f"Scan pipeline: {added} added, {hashed} hashed, {verified} RA matched")
    return {"added": added, "hashed": hashed, "verified": verified}


async def run_hash_check(should_continue=None) -> dict:
    """
    `should_continue`: see run_scan — scheduler-only; stops between files. Un-hashed
    entries are simply still un-hashed, so the next run continues from there.


    Three passes over the library:
      1. Backfill hashed_at=now for entries that have a hash but no timestamp
         (entries hashed before the hashed_at column existed).
      2. Clear hashes where the file's mtime is newer than hashed_at (file changed).
      3. Hash every entry that still has no hash.
    """
    from app.services.hasher import hash_rom
    from app.services.rahasher import compute_ra_hash
    from app.services import activity as activity_store

    backfilled = 0
    cleared = 0
    skipped = 0
    to_hash: list[tuple[int, str, str]] = []  # (id, file_path, system)

    with Session(engine) as session:
        for entry in session.exec(select(LibraryEntry)).all():
            p = Path(entry.file_path)
            if not p.exists():
                skipped += 1
                continue

            if entry.file_hash:
                if entry.hashed_at is None:
                    # Backfill timestamp so future stale checks can work
                    entry.hashed_at = datetime.utcnow()
                    session.add(entry)
                    backfilled += 1
                else:
                    mtime = datetime.fromtimestamp(p.stat().st_mtime)
                    if mtime > entry.hashed_at:
                        entry.file_hash = None
                        entry.ra_matched = False
                        entry.hash_verified = False
                        entry.hashed_at = None
                        session.add(entry)
                        cleared += 1
            else:
                to_hash.append((entry.id, entry.file_path, entry.system))

        session.commit()

    if skipped:
        applog.info("scheduler", f"Hash check: {skipped} entries skipped (files not accessible)")

    if not to_hash:
        _set_last_run("sched_hash_last_run")
        applog.info("scheduler", f"Hash check — {backfilled} timestamps backfilled, {cleared} stale cleared, no un-hashed entries")
        return {"backfilled": backfilled, "cleared": cleared, "hashed": 0, "skipped": skipped}

    batch_id = "sched-hash-batch"
    activity_store.start_batch(
        batch_id,
        f"Hashing {len(to_hash)} ROM{'s' if len(to_hash) != 1 else ''}",
        len(to_hash), "rehash", entry_ids=[eid for eid, _, _ in to_hash],
    )

    # Hash with NO session held across the await, then commit each result in its own
    # short transaction. Holding one session open for the whole batch kept SQLite's
    # write lock for minutes, so any concurrent write (e.g. the extension's
    # Add-to-Wanted insert) failed with "database is locked" → HTTP 500.
    hashed = 0
    interrupted = False
    for eid, fpath, system in to_hash:
        if _stop(should_continue):
            interrupted = True
            break
        p = Path(fpath)
        if not p.exists():
            activity_store.increment(batch_id)
            skipped += 1
            continue
        try:
            h, _ = await ra_hash_or_fallback(p, system)
        except Exception as exc:
            applog.warning("scheduler", f"Hash failed for {fpath}: {exc}")
            activity_store.increment(batch_id)
            continue
        with Session(engine) as session:
            entry = session.get(LibraryEntry, eid)
            if entry:
                entry.file_hash = h
                entry.hashed_at = datetime.utcnow()
                entry.hash_verified = False
                entry.ra_matched = False
                session.add(entry)
                session.commit()
                hashed += 1
        activity_store.increment(batch_id)

    if interrupted:
        activity_store.finish(batch_id)
        with Session(engine) as session:
            left = len(session.exec(select(LibraryEntry.id).where(LibraryEntry.file_hash == None)).all())  # noqa: E711
        applog.info("scheduler", f"Hash check paused (automation window closed) — {hashed} hashed, "
                                 f"{left} left for the next window")
        return {"backfilled": backfilled, "cleared": cleared, "hashed": hashed,
                "skipped": skipped, "interrupted": True, "remaining": left}

    _set_last_run("sched_hash_last_run")
    applog.info("scheduler", f"Hash check — {backfilled} backfilled, {cleared} cleared, {hashed} hashed, {skipped} skipped")
    return {"backfilled": backfilled, "cleared": cleared, "hashed": hashed, "skipped": skipped}


async def run_autodiscover(should_continue=None) -> dict:
    # Runs as one unit (a handful of RA list calls, no file I/O): `should_continue`
    # is accepted for a uniform runner signature but a started pass is not cut short.
    from app.services.autodiscover import run_autodiscover as _run
    result = await _run()
    _set_last_run("sched_autodiscover_last_run")
    return result


async def run_verify(should_continue=None) -> dict:
    """Resumable bulk RA re-verify pass — clears the no_ra backlog over time,
    backing off on 429 (see ra_verify.run_pass)."""
    from app.services.ra_verify import run_pass
    result = await run_pass(should_continue=should_continue)
    if not result.get("interrupted"):
        _set_last_run("sched_verify_last_run")
    return result


async def run_event_sync(should_continue=None) -> dict:
    """Nightly: re-check each auto-sync RA event for newly-added achievements (AotW,
    random rolls, etc. grow over time) and import them as goals. One RA call per event."""
    from app.services.events import sync_all_auto
    result = await sync_all_auto(should_continue=should_continue)
    if not result.get("interrupted"):
        _set_last_run("sched_eventsync_last_run")
    return result


async def run_chd_check(should_continue=None) -> dict:
    """Flag (and, when chdman is available, re-encode) CHDs whose container uses the
    RetroAchievements-incompatible Zstandard codec — the in-app twin of the R: batch
    scripts. Opt-in (`chd_format_check_enabled`); sets its own last_run when it runs."""
    from app.services.chd_format import run_chd_check as _run
    return await _run(should_continue=should_continue)


async def run_poll_external(ingest_allowed=None) -> dict:
    """One pass over in-flight torrent/usenet jobs (qBittorrent/SABnzbd): advance
    file-selection, update progress, ingest + RA-verify completed ones. Driven from
    the loop every tick while jobs are active — NOT a daily slot."""
    from app.services.external_hunt import poll_active
    return await poll_active(ingest_allowed=ingest_allowed)


# None = not observed yet; True/False = the window state the loop last saw. Used
# only to log ONE info line per pause / resume instead of a row per skipped tick.
_automation_open: bool | None = None


def _note_window_state(open_now: bool, next_open: str | None) -> None:
    global _automation_open
    if open_now == _automation_open:
        return
    if not open_now:
        until = f" until {next_open[11:16]}" if next_open else ""
        applog.info("scheduler", f"Automation window closed — scheduled work paused{until}")
    elif _automation_open is False:
        applog.info("scheduler", "Automation window open — scheduled work resumed")
    _automation_open = open_now


async def scheduler_loop() -> None:
    """Wake every minute; fire tasks whose scheduled local time has arrived."""
    while True:
        await asyncio.sleep(60)
        await scheduler_tick()


async def scheduler_tick() -> None:
    """One pass of the loop. This is the ONLY place the automation window is applied:
    it decides whether scheduled tasks may start, and hands each one
    `automation_window.allowed` as `should_continue` so a running batch stops between
    items when the window closes. Run-now and every other manual path call the
    `run_*` functions directly with no callable, so they are never held back."""
    from app.services import automation_window
    now = automation_window.now()
    with Session(engine) as session:
        window = automation_window.status(session, now)
    window_set = window["configured"]
    _note_window_state(window["allowed"], window["next_open"])

    with Session(engine) as session:
        task_configs = {
            "scan": (
                _get(session, "sched_scan_enabled", "true"),
                _get(session, "sched_scan_time", "04:00"),
                _get(session, "sched_scan_last_run", ""),
            ),
            "hash": (
                _get(session, "sched_hash_enabled", "true"),
                _get(session, "sched_hash_time", "04:00"),
                _get(session, "sched_hash_last_run", ""),
            ),
            "autodiscover": (
                _get(session, "sched_autodiscover_enabled", "true"),
                _get(session, "sched_autodiscover_time", "04:00"),
                _get(session, "sched_autodiscover_last_run", ""),
            ),
            "verify": (
                _get(session, "sched_verify_enabled", "true"),
                _get(session, "sched_verify_time", "05:00"),
                _get(session, "sched_verify_last_run", ""),
            ),
            "eventsync": (
                _get(session, "sched_eventsync_enabled", "true"),
                _get(session, "sched_eventsync_time", "05:30"),
                _get(session, "sched_eventsync_last_run", ""),
            ),
            "chdcheck": (
                _get(session, "sched_chdcheck_enabled", "false"),
                _get(session, "sched_chdcheck_time", "04:30"),
                _get(session, "sched_chdcheck_last_run", ""),
            ),
        }
        # The CHD check is double-gated: its daily toggle AND the feature opt-in flag.
        chd_master = _get(session, "chd_format_check_enabled", "false")

    runners = {"scan": run_scan, "hash": run_hash_check,
               "autodiscover": run_autodiscover, "verify": run_verify,
               "eventsync": run_event_sync, "chdcheck": run_chd_check}
    for task_name, (enabled, time_str, last_run) in task_configs.items():
        if enabled != "true":
            continue
        if task_name == "chdcheck" and chd_master != "true":
            continue
        # Outside the window nothing automated starts. The task is left un-stamped,
        # so it is still due — it runs on the first tick after the window opens.
        # Re-checked per task: an earlier task may have run past the close.
        if not automation_window.allowed():
            break
        if not _should_run(last_run, time_str, now=now, catch_up=window_set):
            continue
        try:
            await runners[task_name](should_continue=automation_window.allowed)
        except Exception as exc:
            applog.warning("scheduler", f"Task '{task_name}' failed: {exc}")

    # External torrent/usenet jobs: poll every tick (not a daily slot) while any
    # are in flight, so progress advances and completed downloads get ingested.
    # The light part of the poll (progress, pack file-selection, stall guard) runs at
    # any hour — skipping it would let a pack download every file and would trip the
    # stall guard on reopen. Only the heavy ingest (move + hash + RA verify) waits
    # for the automation window.
    with Session(engine) as session:
        poll_on = _get(session, "sched_poll_external_enabled", "true") == "true"
    if poll_on:
        from app.db.models import ExternalDownload
        with Session(engine) as session:
            has_active = session.exec(
                select(ExternalDownload).where(ExternalDownload.status.in_(
                    ("submitted", "metadata", "downloading", "verifying")))
            ).first() is not None
        if has_active:
            try:
                await run_poll_external(ingest_allowed=automation_window.allowed)
            except Exception as exc:
                applog.warning("scheduler", f"External poll failed: {exc}")
