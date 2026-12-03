from fastapi import APIRouter, Request, Query, Depends, HTTPException
from fastapi.responses import HTMLResponse, FileResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pathlib import Path
from sqlmodel import Session

from app.db.database import get_session, engine
from app.db.models import AppSetting
from app.services import sources as source_registry
from app.services import consoles
from app.services.ra_client import SYSTEMS, RAClient
from app.services.title_utils import (
    search_variations, stem_from_rom_name, significant_terms, title_is_relevant,
)
from app.services import logger as applog
from app.services import settings as app_settings

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")


def _get_setting(session: Session, key: str, default: str = "") -> str:
    s = session.get(AppSetting, key)
    return s.value if s else default


def _enabled_source_ids(session: Session) -> set[str]:
    """Return the set of source IDs the user has enabled."""
    enabled = set()
    for src in source_registry.all_sources():
        key = f"source_{src.source_id}_enabled"
        if _get_setting(session, key, "false") == "true":
            enabled.add(src.source_id)
    return enabled


def _get_ra_client(session: Session) -> RAClient | None:
    username = _get_setting(session, "ra_username")
    api_key = _get_setting(session, "ra_api_key")
    if not username or not api_key:
        return None
    return RAClient(username, api_key)


@router.get("/covers/{filename}")
async def serve_cover(filename: str, session: Session = Depends(get_session)):
    """Serve a cover image from the configured covers_dir."""
    covers_dir = _get_setting(session, "covers_dir", "static/covers")
    file_path = Path(covers_dir) / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Cover not found")
    return FileResponse(file_path)


@router.get("/", response_class=RedirectResponse)
async def home():
    return RedirectResponse(url="/collection", status_code=302)


@router.get("/search", response_class=HTMLResponse)
async def search_page(request: Request, session: Session = Depends(get_session)):
    enabled_ids = _enabled_source_ids(session)
    all_srcs = source_registry.all_sources()
    applog.log_navigation("search", {"enabled_sources": list(enabled_ids)})
    return templates.TemplateResponse(
        request, "index.html",
        {
            "systems": consoles.picker_names(session),
            "sources": all_srcs,
            "enabled_source_ids": enabled_ids,
        },
    )


@router.get("/search", response_class=HTMLResponse)
async def search(
    request: Request,
    q: str = Query(default=""),
    system: str = Query(default=""),
    source_id: str = Query(default=""),
):
    """HTMX: search enabled sources and return a results partial."""
    results = []
    error = None

    if q:
        # Read enabled sources in a short session and release it before the slow
        # source searches below — never hold a pooled connection across an await.
        with Session(engine) as session:
            enabled_ids = _enabled_source_ids(session)
        if source_id and source_id in enabled_ids:
            srcs = [source_registry.get(source_id)]
        else:
            srcs = source_registry.enabled_sources(enabled_ids)

        # Per-source: one source failing (403/429/dead mirror) must not wipe out
        # results from the others, and the failure is surfaced, not swallowed.
        source_errors = []
        for src in srcs:
            if src is None:
                continue
            try:
                results.extend(await src.search(q, system))
            except Exception as exc:
                source_errors.append(f"{getattr(src, 'name', '?')}: {exc}")
        if source_errors:
            error = "; ".join(source_errors)

    if q:
        applog.log_search(
            source_id or "all",
            q,
            system,
            len(results),
            error or "",
        )

    return templates.TemplateResponse(
        request, "partials/search_results.html",
        {"results": results, "query": q, "error": error},
    )


@router.get("/games/{identifier}/files", response_class=HTMLResponse)
async def browse_files(
    request: Request,
    identifier: str,
    q: str = Query(default=""),
    system: str = Query(default=""),
    game_title: str = Query(default=""),
    source_id: str = Query(default="archive_org"),
    ra_game_id: int = Query(default=0),
):
    """HTMX: list ROM files inside a source result."""
    files = []
    error = None

    src = source_registry.get(source_id)
    if src is None:
        error = f"Unknown source: {source_id}"
    else:
        try:
            files = await src.get_files(identifier, name_filter=q)
        except Exception as exc:
            error = str(exc)

    applog.verbose("navigation", f"Browse files: {identifier}", {
        "identifier": identifier, "source": source_id, "game": game_title,
        "system": system, "file_count": len(files), "error": error,
    })

    return templates.TemplateResponse(
        request, "partials/file_list.html",
        {
            "files": files,
            "identifier": identifier,
            "query": q,
            "system": system,
            "game_title": game_title,
            "source_id": source_id,
            "ra_game_id": ra_game_id,
            "error": error,
        },
    )


@router.get("/ra/search", response_class=HTMLResponse)
async def ra_search(
    request: Request,
    system_id: str = Query(default=""),
    q: str = Query(default=""),
    mode: str = Query(default="lookup"),
):
    """HTMX: search RA game list for a system by title.
    mode='add'    → 'Add to Wanted' button (Wanted page)
    mode='lookup' → 'Find Sources' button (default)
    """
    # Read RA creds in a short session, then release it before the RA call.
    with Session(engine) as session:
        ra = _get_ra_client(session)
    if not ra:
        return HTMLResponse(
            '<p class="text-yellow-500 text-sm">Add your RetroAchievements credentials in '
            '<a href="/settings" class="underline">Settings</a> to search games.</p>'
        )

    # system_id arrives as an empty string when nothing is selected
    sid: int | None = int(system_id) if system_id.strip() else None

    games = []
    error = None
    system_name = SYSTEMS.get(sid, "") if sid else ""

    if q and not sid:
        return HTMLResponse(
            '<p class="text-gray-500 text-sm">Select a console above to search.</p>'
        )

    if q and sid:
        try:
            games = await ra.search_games(sid, q)
        except Exception as exc:
            error = str(exc)

    if q:
        applog.verbose("search", f"RA game search: \"{q}\" [{system_name}] → {len(games)} result(s)", {
            "query": q, "system_id": sid, "system": system_name,
            "results": len(games), "mode": mode, "error": error,
        })

    return templates.TemplateResponse(
        request, "partials/ra_game_results.html",
        {"games": games, "query": q, "system_name": system_name, "mode": mode, "error": error},
    )


@router.get("/catalog/search", response_class=HTMLResponse)
async def catalog_search(
    request: Request,
    q: str = Query(default=""),
    system: str = Query(default=""),
):
    """HTMX: search for a game RetroAchievements doesn't have (Switch 2, PS4, PC…) via
    Wikidata, for the Wanted page's "Not on RA" tab. No DB access and no RA creds
    needed. Always offers a manual "add as typed" row, so a catalog outage or a
    missing entry never blocks adding the game."""
    from app.services import game_catalog
    q = q.strip()
    games: list[dict] = []
    error = None
    if len(q) >= game_catalog.MIN_QUERY_LEN and system:
        with Session(engine) as session:
            contact = app_settings.get(session, "catalog_contact", "")
        try:
            games = await game_catalog.search_games(q, system, contact=contact)
        except game_catalog.CatalogRateLimited as exc:
            error = str(exc)
            # Log the moment the limit is hit, not every keystroke while paused.
            (applog.warning if exc.fresh else applog.verbose)(
                "search", f"Non-RA game search: {error}", {"query": q, "system": system})
        except Exception as exc:
            error = f"Game catalog (Wikidata) unavailable: {str(exc) or type(exc).__name__}"
            applog.warning("search", f"Non-RA game search failed: \"{q}\" [{system}]: {error}", {
                "query": q, "system": system, "error_type": type(exc).__name__,
            })
        applog.verbose("search", f"Non-RA game search: \"{q}\" [{system}] → {len(games)} result(s)", {
            "query": q, "system": system, "results": len(games), "error": error,
        })
    return templates.TemplateResponse(
        request, "partials/catalog_results.html",
        {"games": games[:30], "query": q, "system": system, "error": error},
    )


@router.get("/ra/games/{game_id}/achievements", response_class=HTMLResponse)
async def ra_game_achievements(
    request: Request,
    game_id: int,
    game_title: str = Query(default=""),
    system_name: str = Query(default=""),
):
    """HTMX: list a game's achievements so the Goals page can set a goal for a
    specific one. Reads creds in a short session, then releases it before the RA call."""
    with Session(engine) as session:
        ra = _get_ra_client(session)
    if not ra:
        return HTMLResponse('<p class="text-yellow-500 text-xs">Add RA credentials in Settings to list achievements.</p>')

    achievements: list[dict] = []
    error = None
    try:
        achievements = await ra.get_achievements(game_id)
    except Exception as exc:
        error = str(exc)

    applog.verbose("navigation", f"Achievements listed: {game_title} → {len(achievements)}", {
        "game_id": game_id, "count": len(achievements), "error": error,
    })
    return templates.TemplateResponse(
        request, "partials/ra_achievements.html",
        {"achievements": achievements, "game_id": game_id, "game_title": game_title,
         "system_name": system_name, "error": error},
    )


@router.get("/ra/events/search", response_class=HTMLResponse)
async def ra_events_search(request: Request, q: str = Query(default="")):
    """HTMX: search RA events by name (Events console) so the Goals page can import
    one without pasting a URL/id. Reads creds in a short session, then releases it."""
    with Session(engine) as session:
        ra = _get_ra_client(session)
    if not ra:
        return HTMLResponse('<p class="text-yellow-500 text-xs">Add RA credentials in Settings to search events.</p>')
    events: list[dict] = []
    error = None
    try:
        events = await ra.search_events(q)
    except Exception as exc:
        error = str(exc)
    events = events[:50]
    applog.verbose("navigation", f"RA event search: \"{q}\" → {len(events)}", {"query": q, "error": error})
    return templates.TemplateResponse(
        request, "partials/ra_event_results.html",
        {"events": events, "query": q, "error": error},
    )


@router.get("/ra/games/{game_id}/sources", response_class=HTMLResponse)
async def ra_game_sources(
    request: Request,
    game_id: int,
    game_title: str = Query(default=""),
    system_name: str = Query(default=""),
):
    """HTMX: fetch RA hashes, then search enabled sources for matching collections."""
    # Read RA creds + enabled sources in a short session and release it before the
    # RA hash fetch + per-source searches below (no connection held across awaits).
    with Session(engine) as session:
        ra = _get_ra_client(session)
        enabled_ids = _enabled_source_ids(session) if ra else set()
    if not ra:
        return HTMLResponse('<p class="text-red-400 text-sm">RA not configured.</p>')

    error = None
    hashes = []
    collections = []
    rom_names = []

    try:
        hashes = await ra.get_game_hashes_full(game_id)
        seen_names: set[str] = set()
        for h in hashes:
            name = h.get("Name", "")
            if name and name not in seen_names:
                rom_names.append({
                    "name": name,
                    "md5": h.get("MD5", ""),
                    "labels": h.get("Labels", []),
                })
                seen_names.add(name)

        # Build search query candidates: ROM filename stems first, then title variants
        queries: list[str] = []
        seen_queries: set[str] = set()
        for rom in rom_names[:3]:  # use up to 3 ROM names
            stem = stem_from_rom_name(rom["name"])
            if stem and stem not in seen_queries:
                queries.append(stem)
                seen_queries.add(stem)
        for variant in search_variations(game_title):
            if variant not in seen_queries:
                queries.append(variant)
                seen_queries.add(variant)

        seen_ids: set[str] = set()
        # Keep only results that actually name the game, so the source list
        # matches what the auto-hunt would accept (a loose site search surfaces
        # sibling titles — a different 'Pajama Sam' game).
        want_terms = significant_terms(game_title)
        for query in queries:
            for src in source_registry.enabled_sources(enabled_ids):
                try:
                    results = await src.search(query, system_name)
                except Exception as exc:
                    # Best-effort multi-query sweep — don't abort, but don't hide it.
                    applog.verbose("source", f"{src.name} search failed for '{query}': {exc}")
                    continue
                for r in results:
                    uid = r.get("identifier", r.get("title", ""))
                    if uid in seen_ids:
                        continue
                    if want_terms and not title_is_relevant(r.get("title") or uid, want_terms):
                        continue  # sibling/unrelated game — drop it
                    seen_ids.add(uid)
                    r["_source_name"] = src.name
                    collections.append(r)
            if collections:
                break  # stop once a query variant yields a relevant result
    except Exception as exc:
        error = str(exc)

    applog.verbose("source", f"RA sources lookup: {game_title} → {len(collections)} collection(s)", {
        "game_id": game_id, "game_title": game_title, "system": system_name,
        "rom_names": [r["name"] for r in rom_names], "collections": len(collections), "error": error,
    })

    return templates.TemplateResponse(
        request, "partials/ra_sources.html",
        {
            "game_id": game_id,
            "game_title": game_title,
            "system_name": system_name,
            "rom_names": rom_names,
            "collections": collections,
            "error": error,
        },
    )
