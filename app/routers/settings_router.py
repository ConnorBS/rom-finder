import json
from html import escape
import os
import re
import signal
from fastapi import APIRouter, Request, Form, Depends, Query, BackgroundTasks
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select
from pathlib import Path

APP_VERSION = os.environ.get("APP_VERSION", "dev")

from app.db.database import get_session
from app.db.models import AppSetting, InstalledExtension, LibraryEntry, LibraryRoot
from app.services import sources as source_registry
from app.services import cover_sources as cover_source_registry
from app.services import consoles
from app.services.ra_client import DEFAULT_FOLDER_MAP
from app.services import logger as applog
from app.services import extension_loader
from app.services import settings as app_settings
from app.services import romm
from app.services.rahasher import rahasher_status

router = APIRouter(prefix="/settings")
templates = Jinja2Templates(directory="app/templates")

# Legacy typical-folder-name table, reversed (folder -> system) for auto-mapping.
_DEFAULT_FOLDER_TO_SYSTEM: dict[str, str] = {f: s for s, f in DEFAULT_FOLDER_MAP.items()}


def get_setting(session: Session, key: str, default: str = "") -> str:
    s = session.get(AppSetting, key)
    return s.value if s else default


def set_setting(session: Session, key: str, value: str) -> None:
    s = session.get(AppSetting, key) or AppSetting(key=key)
    s.value = value
    session.add(s)


def _romm_status_ctx(session: Session) -> dict:
    try:
        from app.services.romm import romm_status
        return romm_status(session)
    except Exception:
        return {}


def _chd_status_ctx(session: Session) -> dict:
    """CHD-format-check status for the Settings panel (DB-only; safe if the service errors)."""
    try:
        from app.services.chd_format import chd_format_status
        return chd_format_status(session)
    except Exception:
        return {"enabled": False, "chdman_available": False, "checked_chd": 0, "bad": 0, "last_run": ""}


def _scan_folders(path_str: str) -> list[str]:
    """Return sorted list of subdirectory names under path_str."""
    try:
        p = Path(path_str)
        if not p.exists() or not p.is_dir():
            return []
        return sorted(d.name for d in p.iterdir() if d.is_dir())
    except Exception:
        return []


def _automap_folder(folder_name: str, allowed: set[str]) -> str:
    """Best-match console (among the enabled ones) for a folder name, or '' if no match."""
    return consoles.automap_folder(folder_name, allowed, _DEFAULT_FOLDER_TO_SYSTEM)


@router.get("", response_class=HTMLResponse)
async def settings_page(request: Request, session: Session = Depends(get_session)):
    applog.log_navigation("settings")
    download_dir = get_setting(session, "download_dir", "/roms")
    raw_map = get_setting(session, "folder_map", "{}")
    folder_map = json.loads(raw_map) or dict(DEFAULT_FOLDER_MAP)
    current = {
        "download_dir": download_dir,
        "check_dir": get_setting(session, "check_dir", "/rom-check"),
        "covers_dir": get_setting(session, "covers_dir", "static/covers"),
        "saves_dir": get_setting(session, "saves_dir", ""),
        "ra_enabled": get_setting(session, "ra_enabled", "false"),
        "ra_username": get_setting(session, "ra_username"),
        "ra_api_key": get_setting(session, "ra_api_key"),
        "verbose_logging": get_setting(session, "verbose_logging", "false"),
        "use_review_dir": get_setting(session, "use_review_dir", "true"),
        "download_dir_readonly": get_setting(session, "download_dir_readonly", "false"),
        "check_dir_readonly": get_setting(session, "check_dir_readonly", "false"),
        "covers_dir_readonly": get_setting(session, "covers_dir_readonly", "false"),
        "ra_autodiscover_enabled": get_setting(session, "ra_autodiscover_enabled", "false"),
        "ra_autodiscover_last_checked": get_setting(session, "ra_autodiscover_last_checked", ""),
        "chd_format_check_enabled": get_setting(session, "chd_format_check_enabled", "false"),
        "chd_status": _chd_status_ctx(session),
        "romm_enabled": get_setting(session, "romm_enabled", "false"),
        "romm_url": get_setting(session, "romm_url"),
        "romm_api_token": get_setting(session, "romm_api_token"),
        "romm_status": _romm_status_ctx(session),
        "catalog_contact": get_setting(session, "catalog_contact"),
    }
    all_srcs = source_registry.all_sources()
    src_enabled = {
        src.source_id: get_setting(session, f"source_{src.source_id}_enabled", "false") == "true"
        for src in all_srcs
    }

    # Cover sources — reorder by saved priority
    all_cover_srcs = cover_source_registry.all_sources()
    order_raw = get_setting(session, "cover_sources_order", "")
    if order_raw:
        try:
            order = json.loads(order_raw)
            src_map = {s.source_id: s for s in all_cover_srcs}
            ordered = [src_map[sid] for sid in order if sid in src_map]
            ordered_ids = {s.source_id for s in ordered}
            ordered += [s for s in all_cover_srcs if s.source_id not in ordered_ids]
            all_cover_srcs = ordered
        except (ValueError, KeyError):
            pass
    cover_src_enabled = {
        src.source_id: get_setting(session, f"cover_source_{src.source_id}_enabled", "false") == "true"
        for src in all_cover_srcs
    }
    cover_src_api_keys = {
        src.source_id: get_setting(session, f"cover_source_{src.source_id}_api_key", "")
        for src in all_cover_srcs
        if src.requires_api_key
    }

    roms_folders = _scan_folders(download_dir)

    # Library directories (LibraryRoot) — the combined collection is the union of these.
    # The primary root is the download target; its path mirrors the download_dir field above.
    from app.services import library_roots
    roots = library_roots.get_roots(session)
    primary = next((r for r in roots if r.is_primary), roots[0] if roots else None)
    if primary:
        current["download_dir"] = primary.path
    enabled = consoles.enabled_names(session)
    roots_ctx = []
    for r in roots:
        try:
            fmap = json.loads(r.folder_map or "{}")
        except (ValueError, TypeError):
            fmap = {}
        rows = [{"folder": f, "system": fmap.get(f) or _automap_folder(f, enabled)} for f in _scan_folders(r.path)]
        roots_ctx.append({"root": r, "rows": rows})
    # Folder dropdowns offer the enabled consoles plus any value a folder is already mapped to.
    known_systems = consoles.picker_names(session, {row["system"] for rc in roots_ctx for row in rc["rows"]})

    # Extension settings — only extensions with at least one setting
    raw_ext_schemas = extension_loader.get_settings_schemas()
    ext_schemas = {k: v for k, v in raw_ext_schemas.items() if v}
    ext_names: dict[str, str] = {}
    ext_values: dict[str, dict] = {}
    if ext_schemas:
        installed_exts = session.exec(select(InstalledExtension)).all()
        ext_names = {e.ext_id: e.name for e in installed_exts}
        for ext_id, schema in ext_schemas.items():
            ext_values[ext_id] = {}
            for setting in schema:
                key = f"ext_{ext_id}_{setting['key']}"
                default = str(setting.get("default", ""))
                ext_values[ext_id][setting["key"]] = get_setting(session, key, default)

    return templates.TemplateResponse(
        request, "settings.html",
        {
            "settings": current,
            "sources": all_srcs,
            "source_enabled": src_enabled,
            "cover_sources": all_cover_srcs,
            "cover_source_enabled": cover_src_enabled,
            "cover_source_api_keys": cover_src_api_keys,
            "roms_folders": roms_folders,
            "folder_map": folder_map,
            "roots_ctx": roots_ctx,
            "known_systems": known_systems,
            "console_groups": consoles.grouped(session),
            "console_enabled_count": len(enabled),
            "ext_schemas": ext_schemas,
            "ext_names": ext_names,
            "ext_values": ext_values,
            "version": APP_VERSION,
            "rahasher": rahasher_status(),
        },
    )


@router.post("", response_class=HTMLResponse)
async def save_settings(
    request: Request,
    session: Session = Depends(get_session),
    download_dir: str = Form(...),
    check_dir: str = Form(...),
    covers_dir: str = Form(default="static/covers"),
    saves_dir: str = Form(default=""),
    ra_username: str = Form(default=""),
    ra_api_key: str = Form(default=""),
    romm_url: str = Form(default=""),
    romm_api_token: str = Form(default=""),
    catalog_contact: str = Form(default=""),
):
    set_setting(session, "catalog_contact", " ".join(catalog_contact.split()))
    set_setting(session, "romm_url", romm.normalize_url(romm_url))
    set_setting(session, "romm_api_token", romm_api_token.strip())
    set_setting(session, "download_dir", download_dir)
    # The ROMs-directory field edits the PRIMARY library root's path — keep them in sync.
    from app.services import library_roots
    primary = library_roots.primary_root(session)
    if primary and primary.path != os.path.normpath(download_dir):
        primary.path = os.path.normpath(download_dir)
        session.add(primary)
    set_setting(session, "check_dir", check_dir)
    set_setting(session, "covers_dir", covers_dir)
    set_setting(session, "saves_dir", saves_dir)
    from pathlib import Path as _Path
    _Path(covers_dir).mkdir(parents=True, exist_ok=True)
    set_setting(session, "ra_username", ra_username)
    set_setting(session, "ra_api_key", ra_api_key)

    form_data = await request.form()

    ra_enabled = "true" if form_data.get("ra_enabled") == "true" else "false"
    set_setting(session, "ra_enabled", ra_enabled)

    verbose_logging = "true" if form_data.get("verbose_logging") == "true" else "false"
    set_setting(session, "verbose_logging", verbose_logging)

    # Review directory toggle + per-directory read-only toggles + autodiscover enable flag
    for key in ("use_review_dir", "download_dir_readonly", "check_dir_readonly", "covers_dir_readonly", "ra_autodiscover_enabled", "chd_format_check_enabled", "romm_enabled"):
        set_setting(session, key, "true" if form_data.get(key) == "true" else "false")

    # ROM source toggles
    for src in source_registry.all_sources():
        key = f"source_{src.source_id}_enabled"
        value = "true" if form_data.get(key) == "true" else "false"
        set_setting(session, key, value)

    # Cover art source order + toggles + API keys
    cover_order = form_data.getlist("cover_source_order[]")
    if cover_order:
        set_setting(session, "cover_sources_order", json.dumps(cover_order))
    for src in cover_source_registry.all_sources():
        enabled_key = f"cover_source_{src.source_id}_enabled"
        set_setting(session, enabled_key, "true" if form_data.get(enabled_key) == "true" else "false")
        if src.requires_api_key:
            api_key_val = form_data.get(f"cover_source_{src.source_id}_api_key", "")
            set_setting(session, f"cover_source_{src.source_id}_api_key", str(api_key_val))

    # Legacy global folder_map — per-directory maps now live on each LibraryRoot
    # (Library Directories section), so only rewrite the legacy key if the old global
    # table is still posting folder_names[] (it no longer is; guard prevents a wipe).
    folder_names = form_data.getlist("folder_names[]")
    folder_systems = form_data.getlist("folder_systems[]")
    folder_map: dict[str, str] = {}
    if folder_names:
        for fname, fsys in zip(folder_names, folder_systems):
            if fsys:
                folder_map[fsys] = fname
        set_setting(session, "folder_map", json.dumps(folder_map))

    # Extension settings — save ext_{ext_id}_{key} and re-configure loaded extensions
    ext_schemas = extension_loader.get_settings_schemas()
    for ext_id, schema in ext_schemas.items():
        config: dict[str, str] = {}
        for setting in schema:
            field_name = f"ext_{ext_id}_{setting['key']}"
            if setting.get("type") == "checkbox":
                value = "true" if form_data.get(field_name) == "true" else "false"
            else:
                value = str(form_data.get(field_name, setting.get("default", "")))
            set_setting(session, field_name, value)
            config[setting["key"]] = value
        if config:
            extension_loader.configure_extension(ext_id, config)

    session.commit()
    from app.services import redact
    redact.refresh_secrets()   # a new/changed key is masked in logs from now on

    enabled_srcs = [
        src.source_id for src in source_registry.all_sources()
        if form_data.get(f"source_{src.source_id}_enabled") == "true"
    ]
    applog.log_settings("Settings saved", {
        "download_dir": download_dir,
        "check_dir": check_dir,
        "covers_dir": covers_dir,
        "ra_enabled": ra_enabled,
        "ra_username": ra_username,
        "enabled_sources": enabled_srcs,
        "folder_map": folder_map,
    })

    return HTMLResponse(
        '<div id="settings-toast" class="bg-green-900/50 border border-green-700 '
        'text-green-300 px-4 py-3 rounded-lg text-sm">'
        'Settings saved.</div>'
    )


@router.post("/roots/add", response_class=HTMLResponse)
async def add_root(
    path: str = Form(...),
    label: str = Form(default=""),
    session: Session = Depends(get_session),
):
    """Register a new ROM directory. The first one becomes primary (download target)."""
    from app.services import library_roots
    p = (path or "").strip()
    if not p:
        return HTMLResponse('<span class="text-red-400 text-xs">Enter a directory path.</span>')
    norm = os.path.normpath(p)
    if not os.path.isdir(norm):
        return HTMLResponse(f'<span class="text-red-400 text-xs">Directory not found: {norm}</span>')
    if session.exec(select(LibraryRoot).where(LibraryRoot.path == norm)).first():
        return HTMLResponse('<span class="text-yellow-400 text-xs">That directory is already registered.</span>')
    roots = library_roots.get_roots(session)
    is_primary = len(roots) == 0
    max_pos = max((r.position for r in roots), default=-1)
    session.add(LibraryRoot(path=norm, label=(label or "").strip(), is_primary=is_primary,
                            position=max_pos + 1, folder_map="{}"))
    if is_primary:
        set_setting(session, "download_dir", norm)
    session.commit()
    applog.log_settings("Library directory added", {"path": norm, "label": label, "primary": is_primary})
    return HTMLResponse("", headers={"HX-Refresh": "true"})


@router.post("/roots/{root_id}/remove", response_class=HTMLResponse)
async def remove_root(root_id: int, session: Session = Depends(get_session)):
    """De-register a directory (files stay on disk). If it was primary, promote the next."""
    from app.services import library_roots
    r = session.get(LibraryRoot, root_id)
    if not r:
        return HTMLResponse("", headers={"HX-Refresh": "true"})
    was_primary = r.is_primary
    for e in session.exec(select(LibraryEntry).where(LibraryEntry.root_id == root_id)).all():
        e.root_id = None
        session.add(e)
    session.delete(r)
    session.commit()
    if was_primary:
        remaining = library_roots.get_roots(session)
        if remaining:
            remaining[0].is_primary = True
            session.add(remaining[0])
            set_setting(session, "download_dir", remaining[0].path)
            session.commit()
    applog.log_settings("Library directory removed", {"root_id": root_id})
    return HTMLResponse("", headers={"HX-Refresh": "true"})


@router.post("/roots/{root_id}/primary", response_class=HTMLResponse)
async def set_primary_root(root_id: int, session: Session = Depends(get_session)):
    """Make a directory the primary download target (and sync the download_dir setting)."""
    target = session.get(LibraryRoot, root_id)
    if not target:
        return HTMLResponse("", headers={"HX-Refresh": "true"})
    for r in session.exec(select(LibraryRoot)).all():
        r.is_primary = (r.id == root_id)
        session.add(r)
    set_setting(session, "download_dir", target.path)
    session.commit()
    applog.log_settings("Primary library directory changed", {"root_id": root_id, "path": target.path})
    return HTMLResponse("", headers={"HX-Refresh": "true"})


@router.post("/roots/{root_id}/readonly", response_class=HTMLResponse)
async def toggle_root_readonly(
    root_id: int,
    readonly: str = Form(default=""),
    session: Session = Depends(get_session),
):
    """Toggle a directory's read-only lock (no writes/moves into or out of it)."""
    r = session.get(LibraryRoot, root_id)
    if r:
        r.readonly = (readonly == "true")
        session.add(r)
        session.commit()
    return HTMLResponse("", headers={"HX-Refresh": "true"})


@router.post("/roots/{root_id}/mapping", response_class=HTMLResponse)
async def save_root_mapping(
    root_id: int,
    request: Request,
    session: Session = Depends(get_session),
):
    """Save a directory's per-folder console mapping (stored folder→system on the root)."""
    r = session.get(LibraryRoot, root_id)
    if not r:
        return HTMLResponse('<span class="text-red-400 text-xs">Directory not found.</span>')
    form = await request.form()
    folder_names = form.getlist("folder_names[]")
    folder_systems = form.getlist("folder_systems[]")
    fmap: dict[str, str] = {}
    for fname, fsys in zip(folder_names, folder_systems):
        if fsys:
            fmap[fname] = fsys     # folder → system (per-directory direction)
    r.folder_map = json.dumps(fmap)
    session.add(r)
    session.commit()
    applog.log_settings("Directory console mapping saved", {"root_id": root_id, "mapped": len(fmap)})
    return HTMLResponse(f'<span class="text-green-400 text-xs">&#10003; Mapping saved for {r.label or r.path} ({len(fmap)} folder(s) mapped).</span>')


@router.post("/consoles", response_class=HTMLResponse)
async def save_consoles(request: Request, session: Session = Depends(get_session)):
    """Save which consoles the app offers in its console pickers."""
    form = await request.form()
    known = set(consoles.CONSOLE_BY_NAME) | set(consoles.custom_consoles(session))
    chosen = [n for n in form.getlist("consoles") if n in known]
    app_settings.set(session, "enabled_consoles", json.dumps(chosen))
    session.commit()
    applog.log_settings("Enabled consoles saved", {"count": len(chosen)})
    return HTMLResponse(f'<span class="text-green-400 text-xs">&#10003; {len(chosen)} console(s) enabled.</span>')


@router.post("/consoles/custom", response_class=HTMLResponse)
async def add_custom_console(name: str = Form(default=""), session: Session = Depends(get_session)):
    """Add a console the catalog doesn't have; it's enabled immediately."""
    name = " ".join(name.split())
    if not name:
        return HTMLResponse('<span class="text-yellow-400 text-xs">Enter a console name.</span>')
    if len(name) > 80:
        return HTMLResponse('<span class="text-red-400 text-xs">Name is too long (80 characters max).</span>')
    existing = next((c for c in consoles.CONSOLE_BY_NAME if c.lower() == name.lower()), None)
    existing = existing or next((c for c in consoles.custom_consoles(session) if c.lower() == name.lower()), None)
    enabled = consoles.enabled_names(session)
    if existing:
        if existing in enabled:
            return HTMLResponse(f'<span class="text-yellow-400 text-xs">{escape(existing)} is already in the list and enabled.</span>')
        enabled.add(existing)
    else:
        app_settings.set(session, "custom_consoles", json.dumps(consoles.custom_consoles(session) + [name]))
        enabled.add(name)
    app_settings.set(session, "enabled_consoles", json.dumps(sorted(enabled)))
    session.commit()
    applog.log_settings("Custom console added", {"name": existing or name})
    return HTMLResponse("", headers={"HX-Refresh": "true"})


@router.post("/consoles/custom/remove", response_class=HTMLResponse)
async def remove_custom_console(name: str = Form(default=""), session: Session = Depends(get_session)):
    """Remove a custom console from the list. ROMs already filed under it are untouched."""
    customs = consoles.custom_consoles(session)
    if name not in customs:
        return HTMLResponse('<span class="text-red-400 text-xs">Custom console not found.</span>')
    enabled = consoles.enabled_names(session) - {name}
    app_settings.set(session, "custom_consoles", json.dumps([c for c in customs if c != name]))
    app_settings.set(session, "enabled_consoles", json.dumps(sorted(enabled)))
    session.commit()
    applog.log_settings("Custom console removed", {"name": name})
    return HTMLResponse("", headers={"HX-Refresh": "true"})


@router.post("/ra-test", response_class=HTMLResponse)
async def test_ra_credentials(
    ra_username: str = Form(default=""),
    ra_api_key: str = Form(default=""),
):
    if not ra_username or not ra_api_key:
        return HTMLResponse('<span class="text-yellow-400 text-xs">Enter username and API key first.</span>')
    from app.services.ra_client import RAClient
    ra = RAClient(ra_username, ra_api_key)
    ok, msg = await ra.test_credentials()
    applog.log_settings(f"RA credential test: {'passed' if ok else 'failed'}", {
        "username": ra_username, "result": msg,
    })
    if ok:
        return HTMLResponse(f'<span class="text-green-400 text-xs">&#10003; {msg}</span>')
    return HTMLResponse(f'<span class="text-red-400 text-xs">&#10007; {msg}</span>')


@router.get("/folder-scan", response_class=HTMLResponse)
async def folder_scan(
    path: str = Query(default=""),
    session: Session = Depends(get_session),
):
    """Rescan the download_dir and return updated folder rows partial."""
    scan_path = path or get_setting(session, "download_dir", "")
    folder_map = app_settings.get_json(session, "folder_map", {})
    folders = _scan_folders(scan_path)
    known = consoles.picker_names(session, set(folder_map))
    rows = _build_folder_rows(folders, folder_map, known)
    return HTMLResponse(rows)


@router.get("/folder-automap", response_class=HTMLResponse)
async def folder_automap(
    path: str = Query(default=""),
    session: Session = Depends(get_session),
):
    """Auto-suggest system mappings for each folder based on name matching."""
    scan_path = path or get_setting(session, "download_dir", "")
    folder_map = app_settings.get_json(session, "folder_map", {})
    folders = _scan_folders(scan_path)

    # Apply auto-mapping: prefer existing user map, then auto-detect
    enabled = consoles.enabled_names(session)
    suggested: dict[str, str] = {}
    for folder in folders:
        existing = next((sys for sys, f in folder_map.items() if f == folder), "")
        suggested[folder] = existing or _automap_folder(folder, enabled)

    known = consoles.picker_names(session, set(suggested.values()))
    rows = _build_folder_rows(folders, {sys: f for f, sys in suggested.items() if sys}, known, suggested)
    return HTMLResponse(rows)


@router.post("/autodiscover/run-now", response_class=HTMLResponse)
async def autodiscover_run_now(session: Session = Depends(get_session)):
    """Immediately run one autodiscover pass and return a result summary."""
    username = get_setting(session, "ra_username")
    api_key = get_setting(session, "ra_api_key")
    if not username or not api_key:
        return HTMLResponse('<span class="text-yellow-400 text-xs">Configure RetroAchievements credentials first.</span>')
    from app.services.autodiscover import run_autodiscover
    result = await run_autodiscover()
    if "error" in result:
        return HTMLResponse(f'<span class="text-red-400 text-xs">&#10007; {result["error"]}</span>')
    added = result.get("added", 0)
    systems = result.get("systems_checked", 0)
    if added > 0:
        return HTMLResponse(
            f'<span class="text-green-400 text-xs">&#10003; Added {added} game{"s" if added != 1 else ""}'
            f' across {systems} system{"s" if systems != 1 else ""}.</span>'
        )
    return HTMLResponse(
        f'<span class="text-gray-400 text-xs">No new games found across {systems} system{"s" if systems != 1 else ""}.</span>'
    )


@router.post("/restart", response_class=HTMLResponse)
async def restart_app(background_tasks: BackgroundTasks):
    """Gracefully stop the uvicorn process. Docker restarts the container
    automatically when the restart policy is 'unless-stopped' or 'always'."""
    applog.info("system", "Container restart requested from Settings")
    background_tasks.add_task(_delayed_restart)
    return HTMLResponse(
        '<span class="text-green-400 text-xs">&#10003; Restarting… the page will reload in a few seconds.</span>'
        '<script>setTimeout(()=>location.reload(),4000)</script>'
    )


async def _delayed_restart() -> None:
    import asyncio as _asyncio
    await _asyncio.sleep(1)
    os.kill(os.getpid(), signal.SIGTERM)


@router.post("/pull-update", response_class=HTMLResponse)
async def pull_update():
    """Trigger the Unraid redeploy webhook to pull the latest image and restart."""
    import httpx as _httpx
    webhook_url = os.environ.get("DEPLOY_WEBHOOK_URL", "")
    webhook_token = os.environ.get("DEPLOY_WEBHOOK_TOKEN", "")
    if not webhook_url:
        return HTMLResponse(
            '<span class="text-yellow-400 text-xs">'
            'No webhook configured — set DEPLOY_WEBHOOK_URL in your container environment to enable this.'
            '</span>'
        )
    try:
        async with _httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{webhook_url}?tag=latest",
                headers={"X-Deploy-Token": webhook_token},
            )
        if resp.status_code // 100 == 2:
            return HTMLResponse(
                '<span class="text-green-400 text-xs">&#10003; Update triggered — container will pull latest image and restart.</span>'
            )
        return HTMLResponse(
            f'<span class="text-red-400 text-xs">Webhook returned HTTP {resp.status_code}.</span>'
        )
    except Exception as exc:
        return HTMLResponse(f'<span class="text-red-400 text-xs">Failed: {exc}</span>')


def _build_folder_rows(
    folders: list[str],
    folder_map: dict[str, str],
    known_systems: list[str],
    suggested: dict[str, str] | None = None,
) -> str:
    """Build HTML table rows for the folder mapping table."""
    rows = ""
    for folder in folders:
        assigned = next((sys for sys, f in folder_map.items() if f == folder), "")
        if suggested is not None:
            assigned = suggested.get(folder, assigned)
        options = '<option value="">— Not mapped —</option>'
        for sys in known_systems:
            sel = "selected" if sys == assigned else ""
            options += f'<option value="{escape(sys)}" {sel}>{escape(sys)}</option>'
        rows += (
            f'<tr class="border-t border-gray-800">'
            f'<td class="py-2 pr-4 text-sm text-gray-300 font-mono">{folder}</td>'
            f'<td class="py-2">'
            f'<input type="hidden" name="folder_names[]" value="{folder}">'
            f'<select name="folder_systems[]" class="bg-gray-800 border border-gray-700 text-gray-200 rounded px-2 py-1 text-xs focus:outline-none focus:border-blue-500">'
            f'{options}</select>'
            f'</td>'
            f'</tr>'
        )
    if not rows:
        rows = '<tr><td colspan="2" class="py-4 text-gray-600 text-sm text-center">No subfolders found at that path.</td></tr>'
    return rows
