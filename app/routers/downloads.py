import asyncio
import json
import shutil
from fastapi import APIRouter, Request, Form, Depends, BackgroundTasks, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select
from pathlib import Path
from datetime import datetime

from app.db.database import get_session, engine
from app.db.models import Download, DownloadStatus, AppSetting, LibraryEntry, WantedGame, HuntStatus, HuntAttempt
from app.db import repository
from app.services import sources as source_registry
from app.services import activity as activity_store
from app.services.hasher import hash_rom, extract_rom_from_zip, DISC_SYSTEMS
from app.services.rahasher import ra_hash_or_fallback
from app.services.ra_client import DEFAULT_FOLDER_MAP
from app.services import logger as applog
from app.services import settings as app_settings

# Statuses that belong in the "Pending Approval" section: still-approvable items
# AND items currently being moved to the ROMs dir (so a 'moving' card doesn't jump
# to the Active list while its background move runs).
_APPROVAL_STATUSES = (DownloadStatus.pending_approval, DownloadStatus.moving)

router = APIRouter(prefix="/downloads")
templates = Jinja2Templates(directory="app/templates")


def _get_setting(session: Session, key: str, default: str = "") -> str:
    # Canonical impl lives in app.services.settings (leaf module, no import cycle).
    return app_settings.get(session, key, default)


def _resolve_folder(folder_map: dict, system: str) -> str:
    """Return the mapped folder name for a system.
    Priority: user folder_map → DEFAULT_FOLDER_MAP → system name as-is."""
    return folder_map.get(system) or DEFAULT_FOLDER_MAP.get(system, system)


@router.get("", response_class=HTMLResponse)
async def downloads_page(request: Request, session: Session = Depends(get_session)):
    all_downloads = session.exec(
        select(Download).order_by(Download.created_at.desc())
    ).all()
    pending = [d for d in all_downloads if d.status in _APPROVAL_STATUSES]
    active = [d for d in all_downloads if d.status not in _APPROVAL_STATUSES]
    ra_configured = bool(_get_setting(session, "ra_username") and _get_setting(session, "ra_api_key"))

    hunt_log = session.exec(
        select(HuntAttempt, WantedGame)
        .join(WantedGame, HuntAttempt.wanted_game_id == WantedGame.id)
        .order_by(HuntAttempt.tried_at.desc())
        .limit(200)
    ).all()

    applog.log_navigation("downloads", {"pending": len(pending), "active": len(active)})
    return templates.TemplateResponse(
        request, "downloads.html",
        {"pending": pending, "active": active, "ra_configured": ra_configured, "hunt_log": hunt_log},
    )


@router.post("/start", response_class=HTMLResponse)
async def start_download(
    request: Request,
    background_tasks: BackgroundTasks,
    game_title: str = Form(...),
    system: str = Form(default=""),
    file_name: str = Form(...),
    archive_identifier: str = Form(...),
    file_identifier: str = Form(default=""),
    source_id: str = Form(default="archive_org"),
    ra_game_id: int = Form(default=0),
    inline: str = Form(default="false"),
    session: Session = Depends(get_session),
):
    tag = "div" if inline == "true" else "li"
    use_review = _get_setting(session, "use_review_dir", "true") == "true"
    if use_review and _get_setting(session, "check_dir_readonly", "false") == "true":
        return HTMLResponse(
            f'<{tag} class="flex items-center px-4 py-2.5 bg-red-900/20 border-l-2 border-red-600 gap-4">'
            '<p class="text-red-400 text-xs">Review directory is read-only — disable the lock in Settings to download ROMs.</p>'
            f'</{tag}>'
        )
    if not use_review and _get_setting(session, "download_dir_readonly", "false") == "true":
        return HTMLResponse(
            f'<{tag} class="flex items-center px-4 py-2.5 bg-red-900/20 border-l-2 border-red-600 gap-4">'
            '<p class="text-red-400 text-xs">ROMs directory is read-only — disable the lock in Settings to download ROMs.</p>'
            f'</{tag}>'
        )
    src = source_registry.get(source_id) or source_registry.get("archive_org")
    # Extension sources store the CDN/mirror URL in the file's own identifier.
    # Prefer file_identifier when provided; fall back to archive_identifier for
    # Archive.org where the collection ID doubles as the download URL base.
    dl_identifier = file_identifier or archive_identifier
    source_url = src.get_download_url(dl_identifier, file_name)

    download = Download(
        game_title=game_title,
        system=system,
        file_name=file_name,
        source_url=source_url,
        source_id=source_id,
        archive_identifier=archive_identifier,
        status=DownloadStatus.pending,
        ra_game_id=ra_game_id if ra_game_id else None,
    )
    session.add(download)
    session.commit()
    session.refresh(download)

    background_tasks.add_task(_run_download, download.id)

    eid = f"queued-{download.id}"
    return HTMLResponse(
        f'<{tag} id="{eid}" class="flex items-center justify-between px-4 py-2.5 bg-green-900/20 border-l-2 border-green-600 gap-4">'
        f'<div class="min-w-0">'
        f'<p class="text-green-400 text-xs font-medium">Queued</p>'
        f'<p class="text-gray-500 text-xs font-mono truncate">{download.file_name}</p>'
        f'</div>'
        f'<a href="/downloads" class="text-blue-400 text-xs hover:underline flex-shrink-0">View queue</a>'
        f'<script>setTimeout(function(){{var e=document.getElementById("{eid}");if(e)e.remove();}},4000);</script>'
        f'</{tag}>'
    )


@router.get("/{download_id}/status", response_class=HTMLResponse)
async def download_status(
    request: Request,
    download_id: int,
    session: Session = Depends(get_session),
):
    download = session.get(Download, download_id)
    if not download:
        # Row is gone (e.g. an approved file finished moving) — return empty so the
        # polling card removes itself cleanly via hx-swap="outerHTML".
        return HTMLResponse("")
    ra_configured = bool(_get_setting(session, "ra_username") and _get_setting(session, "ra_api_key"))
    return templates.TemplateResponse(request, "partials/download_item.html", {"download": download, "ra_configured": ra_configured})


@router.post("/{download_id}/approve", response_class=HTMLResponse)
async def approve_download(
    request: Request,
    download_id: int,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
):
    if _get_setting(session, "download_dir_readonly", "false") == "true":
        return HTMLResponse(
            '<p class="text-red-400 text-xs px-4 py-2">ROMs directory is read-only — the app cannot make edits, deletes, or writes to it. Disable this in Settings to approve downloads.</p>'
        )
    download = session.get(Download, download_id)
    if not download or not download.file_path:
        return HTMLResponse("")

    # Flip the card to a "Moving…" state immediately and do the (potentially slow,
    # cross-filesystem) move in the background so the request returns at once and
    # the UI shows progress. The card polls /status and removes itself when the
    # row is deleted (move done); on failure the row reverts to pending_approval.
    download.status = DownloadStatus.moving
    download.updated_at = datetime.utcnow()
    session.add(download)
    session.commit()
    session.refresh(download)
    ra_configured = bool(_get_setting(session, "ra_username") and _get_setting(session, "ra_api_key"))
    background_tasks.add_task(_approve_move, download_id)
    return templates.TemplateResponse(
        request, "partials/download_item.html",
        {"download": download, "ra_configured": ra_configured},
    )


@router.post("/{download_id}/reject", response_class=HTMLResponse)
async def reject_download(
    download_id: int,
    session: Session = Depends(get_session),
):
    download = session.get(Download, download_id)
    if not download:
        return HTMLResponse("")
    applog.log_action("reject_download", {
        "game": download.game_title, "file": download.file_name, "system": download.system,
    })
    if download.file_path:
        p = Path(download.file_path)
        if p.exists():
            p.unlink()

    # If this was the copy that satisfied a wanted game and no other library copy
    # remains, move the wanted game back to hunting so it can be re-hunted.
    wanted = None
    if download.ra_game_id:
        wanted = repository.wanted_by_ra_game_id(session, download.ra_game_id)
    if wanted is None:
        wanted = session.exec(
            select(WantedGame).where(
                WantedGame.game_title == download.game_title,
                WantedGame.system == download.system,
            )
        ).first()
    if wanted and wanted.status == HuntStatus.verified:
        if download.ra_game_id:
            lib_q = select(LibraryEntry).where(LibraryEntry.ra_game_id == download.ra_game_id)
        else:
            lib_q = select(LibraryEntry).where(
                LibraryEntry.game_title == download.game_title,
                LibraryEntry.system == download.system,
            )
        if not session.exec(lib_q).first():
            wanted.status = HuntStatus.hunting
            wanted.updated_at = datetime.utcnow()
            session.add(wanted)
            applog.log_action("rehunt_after_reject", {"game": wanted.game_title, "system": wanted.system})

    session.delete(download)
    session.commit()
    return HTMLResponse("")


def _render_downloads_page(request: Request, session: Session, **extra):
    all_downloads = session.exec(select(Download).order_by(Download.created_at.desc())).all()
    pending_list = [d for d in all_downloads if d.status in _APPROVAL_STATUSES]
    active_list = [d for d in all_downloads if d.status not in _APPROVAL_STATUSES]
    ra_configured = bool(_get_setting(session, "ra_username") and _get_setting(session, "ra_api_key"))
    return templates.TemplateResponse(
        request, "downloads.html",
        {"pending": pending_list, "active": active_list, "ra_configured": ra_configured, **extra},
    )


@router.post("/approve-all", response_class=HTMLResponse)
async def approve_all_verified(
    request: Request,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
):
    """Approve all pending items at once. The (potentially slow, cross-filesystem)
    file moves run in a single background batch with activity-tray progress, so the
    request returns immediately and the user sees the files being moved over rather
    than a frozen page."""
    if _get_setting(session, "download_dir_readonly", "false") == "true":
        return _render_downloads_page(request, session, readonly_error=True)

    pending = session.exec(
        select(Download).where(Download.status == DownloadStatus.pending_approval)
    ).all()

    # Flip every approvable item to "Moving…" up front so the cards reflect the
    # click instantly; the background batch then moves each file and deletes the row.
    ids: list[int] = []
    for download in pending:
        if not download.file_path:
            continue
        download.status = DownloadStatus.moving
        download.updated_at = datetime.utcnow()
        session.add(download)
        ids.append(download.id)
    session.commit()

    if ids:
        background_tasks.add_task(_approve_all_move, ids)
    applog.log_action("approve_all_downloads", {"approved_count": len(ids)})

    return _render_downloads_page(request, session)


async def _do_approve_move(download_id: int) -> bool:
    """Move one approved file to the ROMs dir, create its LibraryEntry, mark the
    matching Wanted verified, and delete the Download row. Returns True on success.

    Runs in a FRESH session (never the request's) and offloads the blocking
    shutil.move to a thread so the event loop isn't held during a large
    cross-filesystem copy. On failure the row reverts to pending_approval with an
    error so the user can retry."""
    loop = asyncio.get_event_loop()
    with Session(engine) as session:
        download = session.get(Download, download_id)
        if not download:
            return False
        if not download.file_path:
            session.delete(download)
            session.commit()
            return False

        from app.services import library_roots
        base_dir, folder_name, target_root_id = library_roots.download_target(session, download.system)
        final_dir = Path(base_dir) / folder_name
        src_path = Path(download.file_path)
        dest_path = final_dir / src_path.name

        try:
            # The library already having this exact path (ux_library_path is UNIQUE)
            # means the user already owns this dump — the pending download is a
            # redundant copy. Don't overwrite the owned file or INSERT a duplicate
            # LibraryEntry (that UNIQUE violation is what made "Approve all" fail on
            # already-owned GameCube games); just discard the staged copy and drop the
            # Download. mark_wanted_verified still runs (the wanted game IS satisfied).
            existing = session.exec(
                select(LibraryEntry).where(LibraryEntry.file_path == str(dest_path))
            ).first()
            final_dir.mkdir(parents=True, exist_ok=True)
            if src_path.exists():
                if existing is not None:
                    src_path.unlink(missing_ok=True)        # redundant — keep the owned copy
                else:
                    await loop.run_in_executor(None, shutil.move, str(src_path), str(dest_path))
            if existing is None:
                repository.create_library_entry_from_download(
                    session, download, dest_path, root_id=target_root_id)
            repository.mark_wanted_verified(session, download.ra_game_id,
                                           download.game_title, download.system)
            applog.log_action("approve_download", {
                "game": download.game_title, "file": dest_path.name,
                "system": download.system, "dest": str(dest_path),
                "ra_verified": download.hash_verified, "already_owned": existing is not None,
            })
            session.delete(download)
            session.commit()
            if existing is None:
                from app.services import romm
                romm.request_scan(folder_name)   # a new file landed in the library
            return True
        except Exception as exc:
            session.rollback()
            d = session.get(Download, download_id)
            if d:
                d.status = DownloadStatus.pending_approval
                d.error_message = f"Move failed: {exc}"
                d.updated_at = datetime.utcnow()
                session.add(d)
                session.commit()
            applog.error("action", f"Approve move failed: {exc}", {"download_id": download_id})
            return False


async def _approve_move(download_id: int) -> None:
    """Background move for a single Approve, with an activity-tray entry."""
    task_id = f"approve-{download_id}"
    with Session(engine) as session:
        d = session.get(Download, download_id)
        title = d.game_title if d else "ROM"
    activity_store.start(task_id, f"Moving: {title}", task_type="approve")
    try:
        await _do_approve_move(download_id)
    finally:
        activity_store.finish(task_id)


async def _approve_all_move(download_ids: list[int]) -> None:
    """Background batch move for Approve all — one activity-tray progress entry,
    files moved one at a time (each its own session + commit) so cards drain as
    they complete and a mid-batch restart loses at most the in-flight file."""
    task_id = "approve-all"
    activity_store.start_batch(
        task_id, f"Moving {len(download_ids)} approved file(s)…",
        total=len(download_ids), task_type="approve",
    )
    try:
        for did in download_ids:
            if activity_store.is_cancelled(task_id):
                break
            await _do_approve_move(did)
            activity_store.increment(task_id)
    finally:
        activity_store.finish(task_id)


@router.delete("/{download_id}", response_class=HTMLResponse)
async def delete_download(
    download_id: int,
    session: Session = Depends(get_session),
):
    download = session.get(Download, download_id)
    if download:
        applog.log_action_verbose("delete_download", {
            "id": download_id, "game": download.game_title, "status": download.status,
        })
        session.delete(download)
        session.commit()
    return HTMLResponse("")


@router.post("/{download_id}/hash", response_class=HTMLResponse)
async def hash_download(
    request: Request,
    download_id: int,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
):
    download = session.get(Download, download_id)
    if not download or not download.file_path:
        return HTMLResponse("")
    if not Path(download.file_path).exists():
        return HTMLResponse(
            f'<div id="download-{download_id}" class="bg-gray-900 border border-red-900 rounded-lg p-4">'
            '<p class="text-red-400 text-xs">File not found on disk.</p></div>'
        )
    download.status = DownloadStatus.hashing
    download.updated_at = datetime.utcnow()
    session.add(download)
    session.commit()
    session.refresh(download)
    ra_configured = bool(_get_setting(session, "ra_username") and _get_setting(session, "ra_api_key"))
    background_tasks.add_task(_run_hash, download_id)
    return templates.TemplateResponse(request, "partials/download_item.html", {"download": download, "ra_configured": ra_configured})


@router.post("/{download_id}/verify-ra", response_class=HTMLResponse)
async def verify_ra_download(
    request: Request,
    download_id: int,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
):
    download = session.get(Download, download_id)
    if not download or not download.file_hash:
        return HTMLResponse("")
    ra_username = _get_setting(session, "ra_username")
    ra_api_key = _get_setting(session, "ra_api_key")
    if not ra_username or not ra_api_key:
        return HTMLResponse(
            f'<div id="download-{download_id}" class="bg-gray-900 border border-yellow-900 rounded-lg p-4">'
            '<p class="text-yellow-400 text-xs">RetroAchievements credentials not configured — add them in Settings.</p></div>'
        )
    download.status = DownloadStatus.verifying
    download.updated_at = datetime.utcnow()
    session.add(download)
    session.commit()
    session.refresh(download)
    ra_configured = True
    background_tasks.add_task(_run_verify_ra, download_id)
    return templates.TemplateResponse(request, "partials/download_item.html", {"download": download, "ra_configured": ra_configured})


async def _run_hash(download_id: int) -> None:
    from app.db.database import engine
    from sqlmodel import Session

    with Session(engine) as session:
        download = session.get(Download, download_id)
        if not download or not download.file_path:
            return
        rom_path = Path(download.file_path)
        if not rom_path.exists():
            download.status = DownloadStatus.pending_approval
            download.updated_at = datetime.utcnow()
            session.add(download)
            session.commit()
            return
        try:
            file_hash, _used = await ra_hash_or_fallback(rom_path, download.system)
            download.file_hash = file_hash
            download.hash_verified = False
            applog.log_action("manual_hash", {"game": download.game_title, "file": rom_path.name, "hash": file_hash})
        except Exception as exc:
            applog.warning("hash", f"Manual hash failed: {exc}", {"download_id": download_id})
        download.status = DownloadStatus.pending_approval
        download.updated_at = datetime.utcnow()
        session.add(download)
        session.commit()


async def _run_verify_ra(download_id: int) -> None:
    from app.db.database import engine
    from sqlmodel import Session

    with Session(engine) as session:
        download = session.get(Download, download_id)
        if not download or not download.file_hash:
            return
        ra_username = _get_setting(session, "ra_username")
        ra_api_key = _get_setting(session, "ra_api_key")
        if not ra_username or not ra_api_key:
            applog.warning("hash", "Manual RA verify skipped: no credentials configured", {"download_id": download_id})
        else:
            from app.services.ra_client import RAClient
            ra = RAClient(ra_username, ra_api_key)
            try:
                match = await ra.lookup_hash(download.file_hash)
                if match:
                    matched_id = match.get("ID")
                    expected_id = download.ra_game_id
                    if not expected_id or matched_id == expected_id:
                        download.hash_verified = True
                        download.ra_game_id = download.ra_game_id or matched_id
                        applog.log_action("manual_verify_ra", {
                            "game": download.game_title, "hash": download.file_hash, "ra_game_id": download.ra_game_id,
                        })
                    else:
                        applog.warning("hash",
                            f"Manual RA verify: hash matched wrong game (expected {expected_id}, got {matched_id}) for {download.game_title}",
                            {"hash": download.file_hash, "expected_id": expected_id, "matched_id": matched_id},
                        )
                else:
                    applog.info("hash", f"Manual RA verify: no match for {download.game_title}", {
                        "hash": download.file_hash, "game": download.game_title,
                    })
            except Exception as exc:
                applog.warning("hash", f"Manual RA verify failed: {exc}", {"download_id": download_id, "hash": download.file_hash})
        download.status = DownloadStatus.pending_approval
        download.updated_at = datetime.utcnow()
        session.add(download)
        session.commit()


async def _run_download(download_id: int) -> None:
    from app.db.database import engine
    from sqlmodel import Session

    with Session(engine) as session:
        download = session.get(Download, download_id)
        if not download:
            return

        from app.services import library_roots
        use_review = _get_setting(session, "use_review_dir", "true") == "true"
        check_dir = _get_setting(session, "check_dir", "/rom-check")
        # Final target = the primary root; staged downloads sit in check_dir first and
        # get their root_id assigned on approval (so target_root_id is None while review-staged).
        target_base, folder_name, primary_root_id = library_roots.download_target(session, download.system)
        base_dir = check_dir if use_review else target_base
        target_root_id = None if use_review else primary_root_id
        dest = Path(base_dir) / folder_name / download.file_name
        dest.parent.mkdir(parents=True, exist_ok=True)

        download.status = DownloadStatus.downloading
        download.updated_at = datetime.utcnow()
        session.add(download)
        session.commit()
        applog.log_download(download.game_title, download.file_name, download.source_url, "started")

        async def on_progress(fraction: float):
            with Session(engine) as s:
                d = s.get(Download, download_id)
                if d:
                    d.progress = fraction
                    d.updated_at = datetime.utcnow()
                    s.add(d)
                    s.commit()

        try:
            src = source_registry.get(download.source_id) or source_registry.get("archive_org")
            await src.download_file(download.source_url, dest, on_progress)

            # Transition to hashing so the UI can show a spinner while we compute
            download.status = DownloadStatus.hashing
            download.updated_at = datetime.utcnow()
            session.add(download)
            session.commit()
            session.refresh(download)

            rom_path = dest
            if dest.suffix.lower() in (".zip", ".7z"):
                import zipfile as _zf
                try:
                    rom_path = extract_rom_from_zip(dest, prefer_name=download.game_title)
                except _zf.BadZipFile:
                    # The downloaded file is not actually a ZIP (e.g. Vimm served
                    # a raw CHD/ISO). Strip the false extension and keep as-is.
                    real_path = dest.with_suffix("")
                    dest.rename(real_path)
                    rom_path = real_path

            # Compute RA hash — RAHasher first, fall back to Python MD5.
            # ra_hash_or_fallback logs a warning if a disc system falls back.
            file_hash, _used = await ra_hash_or_fallback(rom_path, download.system)
            hasher_used = "RAHasher" if _used else "Python"

            download.file_path = str(rom_path)
            download.file_name = rom_path.name
            download.file_hash = file_hash
            download.progress = 1.0

            # RA hash verification — runs regardless of ra_enabled so we always
            # know if a ROM is in the RA database; ra_enabled only gates whether
            # hash matching blocks/gates the approval flow in future.
            ra_username = _get_setting(session, "ra_username")
            ra_api_key = _get_setting(session, "ra_api_key")
            ra_matched = False
            ra_game_id_matched = None
            if not ra_username or not ra_api_key:
                applog.info("hash", f"RA verify skipped (no credentials): {rom_path.name}", {"hash": file_hash})
            else:
                download.status = DownloadStatus.verifying
                download.updated_at = datetime.utcnow()
                session.add(download)
                session.commit()

                from app.services.ra_client import RAClient
                ra = RAClient(ra_username, ra_api_key)
                try:
                    match = await ra.lookup_hash(file_hash)
                    if match:
                        matched_id = match.get("ID")
                        expected_id = download.ra_game_id
                        if not expected_id or matched_id == expected_id:
                            download.hash_verified = True
                            download.ra_game_id = download.ra_game_id or matched_id
                            ra_matched = True
                            ra_game_id_matched = matched_id
                        else:
                            applog.warning("hash",
                                f"Hash matched wrong RA game (expected {expected_id}, got {matched_id}): {rom_path.name}",
                                {"file": rom_path.name, "hash": file_hash, "expected_id": expected_id, "matched_id": matched_id},
                            )
                            ra_game_id_matched = matched_id
                except Exception as exc:
                    applog.warning("hash", f"RA hash lookup failed: {exc}", {"file": rom_path.name, "hash": file_hash})

            applog.log_hash(rom_path.name, download.system, file_hash or "", hasher_used, ra_matched, ra_game_id_matched)
            applog.log_download(download.game_title, rom_path.name, download.source_url, "completed")

            if use_review:
                download.status = DownloadStatus.pending_approval
            else:
                download.status = DownloadStatus.completed
                repository.create_library_entry_from_download(
                    session, download, rom_path, file_hash=file_hash, root_id=target_root_id
                )
                repository.mark_wanted_verified(session, download.ra_game_id,
                                           download.game_title, download.system)

        except Exception as exc:
            applog.log_download(download.game_title, download.file_name, download.source_url, "failed", str(exc))
            download.status = DownloadStatus.failed
            download.error_message = str(exc)

        download.updated_at = datetime.utcnow()
        session.add(download)
        session.commit()
        if download.status == DownloadStatus.completed:
            from app.services import romm
            romm.request_scan(folder_name)   # filed straight into the library (no review dir)
