"""Unified collection view — combines Library (owned ROMs) and Wanted (hunting list).

Status vocabulary:
  verified  — WantedGame.status == verified (RA hash confirmed)
  found     — has a LibraryEntry linked by ra_game_id or title+system, wanted entry unverified
  library   — LibraryEntry only, no corresponding WantedGame
  wanted    — WantedGame only, no LibraryEntry yet
"""
import json
import math
from datetime import datetime
from fastapi import APIRouter, Request, Depends, BackgroundTasks, Query, Form
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlmodel import Session, select

PER_PAGE_CARDS = 50
PER_PAGE_LIST = 100

from app.db.database import engine, get_session
from app.db import repository
from app.db.models import AppSetting, LibraryEntry, LibraryRoot, WantedGame, HuntStatus, RAGameProgress, RAAchievement
from app.services import logger as applog
from app.services import cover_sources as cover_source_registry
from app.services import settings as app_settings
from app.services.ra_client import is_ra_unsupported, RA_UNSUPPORTED_SYSTEMS

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")


def _get_setting(session: Session, key: str, default: str = "") -> str:
    s = session.get(AppSetting, key)
    return s.value if s else default


# RA returns "beaten-hardcore"/"beaten-softcore"; both (plus plain "beaten" + softcore
# "completed") count as "beaten" for the collection's Beaten count/filter.
_BEATEN_KINDS = ("beaten", "beaten-hardcore", "beaten-softcore", "completed")

# Sort options for the collection toolbar: (key, label). `_SORT_KEYS` maps each key to
# an item sort-function + reverse flag. Progress/points/achievements come from the RA
# mirror; file_size from scan/rehash. All LOCAL — applied to the in-memory item list.
_SORT_OPTIONS: list[tuple[str, str]] = [
    ("added_desc", "Newest added"),
    ("added_asc", "Oldest added"),
    ("size_desc", "Largest size"),
    ("size_asc", "Smallest size"),
    ("progress_desc", "Most complete"),
    ("points_desc", "Most points"),
    ("achievements_desc", "Most achievements"),
    ("title_asc", "Title A–Z"),
    ("system_asc", "System"),
]
_SORT_KEYS = {
    "added_desc": (lambda i: i["added_at"], True),
    "added_asc": (lambda i: i["added_at"], False),
    "size_desc": (lambda i: i.get("file_size") or 0, True),
    "size_asc": (lambda i: i.get("file_size") or 0, False),
    "progress_desc": (lambda i: i.get("progress") or 0, True),
    "points_desc": (lambda i: i.get("points") or 0, True),
    "achievements_desc": (lambda i: i.get("achievements") or 0, True),
    "title_asc": (lambda i: i["game_title"].lower(), False),
    "system_asc": (lambda i: (i["system"].lower(), i["game_title"].lower()), False),
}


def _subset_view(entry) -> tuple[bool, int]:
    """(subset_compatible, subsets_available) from entry.subset_info JSON — guarded so a
    corrupted value never 500s the page. available = compatible subsets not yet mastered."""
    if not entry or not entry.subset_info:
        return False, 0
    try:
        info = json.loads(entry.subset_info)
    except (ValueError, TypeError):
        return False, 0
    return bool(info), sum(1 for s in info if not s.get("mastered"))


def _build_collection(session: Session) -> list[dict]:
    library_entries = session.exec(select(LibraryEntry)).all()
    wanted_games = session.exec(select(WantedGame)).all()

    # Mirror joins for sorting (LOCAL — the dashboard mirror, no RA calls): per-game
    # completion % + achievement count, and earned points summed per game.
    prog_by_game = {p.game_id: p for p in session.exec(select(RAGameProgress)).all()}
    points_by_game: dict[int, int] = {}
    for a in session.exec(select(RAAchievement)).all():
        points_by_game[a.game_id] = points_by_game.get(a.game_id, 0) + (a.points or 0)

    def _meta(ra_game_id):
        # (pct_complete, total base achievements, earned points, earned base achievements).
        # max_possible/num_awarded are the BASE (core) set — RA files subsets under their
        # own game ids, so the matched id's counts are inherently base.
        p = prog_by_game.get(ra_game_id) if ra_game_id else None
        return (p.pct_complete if p else 0.0,
                p.max_possible if p else 0,
                points_by_game.get(ra_game_id, 0),
                p.num_awarded if p else 0)

    lib_by_ra: dict[int, LibraryEntry] = {}
    lib_by_key: dict[tuple, LibraryEntry] = {}
    # Treat every member of a duplicate group equally — a canonical with dependents
    # gets the same badge as the entries that point at it, so the UI doesn't suggest
    # one is "the right one to keep". The user picks.
    in_dup_group: set[int] = {e.duplicate_of for e in library_entries if e.duplicate_of}
    for e in library_entries:
        if e.ra_game_id:
            lib_by_ra[e.ra_game_id] = e
        lib_by_key[(e.game_title.lower(), e.system.lower())] = e
        if e.duplicate_of is not None and e.id is not None:
            in_dup_group.add(e.id)

    # Directory (LibraryRoot) labels + cross-directory duplicate detection. A duplicate
    # group is keyed by its canonical id (duplicate_of, or own id for the canonical);
    # a group whose members span >1 distinct root is a "cross-directory" duplicate.
    roots = {r.id: r for r in session.exec(select(LibraryRoot)).all()}
    group_roots: dict[int, set] = {}
    for e in library_entries:
        if e.root_id is not None:
            group_roots.setdefault(e.duplicate_of or e.id, set()).add(e.root_id)

    def _root_label(lib) -> str:
        if lib and lib.root_id is not None:
            r = roots.get(lib.root_id)
            if r:
                return r.label or r.path
        return ""

    def _cross_dir(lib) -> bool:
        if not lib:
            return False
        return len(group_roots.get(lib.duplicate_of or lib.id, set())) > 1

    items: list[dict] = []
    seen_lib_ids: set[int] = set()

    for w in wanted_games:
        lib = lib_by_ra.get(w.ra_game_id) or lib_by_key.get((w.game_title.lower(), w.system.lower()))
        if w.status == HuntStatus.verified:
            status = "verified"
        elif lib:
            status = "found"
        else:
            status = "wanted"
        items.append({
            "game_title": w.game_title,
            "system": w.system,
            "status": status,
            "cover_path": w.cover_path or "",
            "file_hash": lib.file_hash if lib else None,
            "ra_matched": lib.ra_matched if lib else False,
            "ra_game_id": w.ra_game_id,
            "library_id": lib.id if lib else None,
            "wanted_id": w.id,
            "missing": lib.missing if lib else False,
            "duplicate": bool(lib and lib.id in in_dup_group),
            "duplicate_of": lib.duplicate_of if lib else None,
            "root_id": lib.root_id if lib else None,
            "root_label": _root_label(lib),
            "cross_dir_dup": _cross_dir(lib),
            "has_save": bool(lib and lib.save_count),
            "save_count": lib.save_count if lib else 0,
            "ra_award": lib.ra_award if lib else "",
            "mastered": bool(lib and lib.ra_award == "mastered"),
            "is_subset_rom": bool(lib and lib.is_subset_rom),
            "subset_compatible": _subset_view(lib)[0],
            "subsets_available": _subset_view(lib)[1],
            "file_size": lib.file_size if lib else 0,
            "time_to_beat_min": lib.time_to_beat_min if lib else 0,
            "bad_chd": bool(lib and lib.chd_codec in ("cdzs", "zstd")),
            "progress": _meta(w.ra_game_id)[0],
            "achievements": _meta(w.ra_game_id)[1],
            "points": _meta(w.ra_game_id)[2],
            "achievements_earned": _meta(w.ra_game_id)[3],
            "unsupported": is_ra_unsupported(w.system),
            "added_at": w.added_at,
        })
        if lib:
            seen_lib_ids.add(lib.id)

    for e in library_entries:
        if e.id not in seen_lib_ids:
            items.append({
                "game_title": e.game_title,
                "system": e.system,
                "status": "library",
                "cover_path": e.cover_path or "",
                "file_hash": e.file_hash,
                "ra_matched": e.ra_matched,
                "ra_game_id": e.ra_game_id,
                "library_id": e.id,
                "wanted_id": None,
                "missing": e.missing,
                "duplicate": bool(e.id in in_dup_group),
                "duplicate_of": e.duplicate_of,
                "root_id": e.root_id,
                "root_label": _root_label(e),
                "cross_dir_dup": _cross_dir(e),
                "has_save": bool(e.save_count),
                "save_count": e.save_count,
                "ra_award": e.ra_award,
                "mastered": e.ra_award == "mastered",
                "is_subset_rom": e.is_subset_rom,
                "subset_compatible": _subset_view(e)[0],
                "subsets_available": _subset_view(e)[1],
                "file_size": e.file_size,
                "time_to_beat_min": e.time_to_beat_min,
                "bad_chd": e.chd_codec in ("cdzs", "zstd"),
                "progress": _meta(e.ra_game_id)[0],
                "achievements": _meta(e.ra_game_id)[1],
                "points": _meta(e.ra_game_id)[2],
                "achievements_earned": _meta(e.ra_game_id)[3],
                "unsupported": is_ra_unsupported(e.system),
                "added_at": e.added_at,
            })

    items.sort(key=lambda x: x["added_at"], reverse=True)
    return items


@router.get("/collection", response_class=HTMLResponse)
async def collection_page(
    request: Request,
    q: str = Query(default=""),
    system: str = Query(default=""),
    status: str = Query(default=""),
    root: int = Query(default=0),
    view: str = Query(default="cards"),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=0),
    sort: str = Query(default="added_desc"),
    session: Session = Depends(get_session),
):
    from app.services import library_roots
    roots = library_roots.get_roots(session)
    all_items = _build_collection(session)
    systems = sorted({i["system"] for i in all_items if i["system"]})

    filtered = all_items
    if q:
        ql = q.lower()
        filtered = [i for i in filtered if ql in i["game_title"].lower()]
    if system:
        filtered = [i for i in filtered if i["system"] == system]
    if root:
        filtered = [i for i in filtered if i.get("root_id") == root]
    if status == "no_ra":
        filtered = [i for i in filtered if i.get("file_hash") and not i.get("ra_matched") and not i.get("unsupported")]
    elif status == "unsupported":
        filtered = [i for i in filtered if i.get("unsupported")]
    elif status == "missing":
        filtered = [i for i in filtered if i.get("missing")]
    elif status == "duplicate":
        filtered = [i for i in filtered if i.get("duplicate")]
    elif status == "has_save":
        filtered = [i for i in filtered if i.get("has_save")]
    elif status == "has_mastered":
        filtered = [i for i in filtered if i.get("mastered")]
    elif status == "beaten":
        filtered = [i for i in filtered if i.get("ra_award") in _BEATEN_KINDS and not i.get("mastered")]
    elif status == "subset_available":
        filtered = [i for i in filtered if i.get("subsets_available")]
    elif status == "bad_chd":
        filtered = [i for i in filtered if i.get("bad_chd")]
    elif status == "cross_dir_dup":
        filtered = [i for i in filtered if i.get("cross_dir_dup")]
    elif status:
        filtered = [i for i in filtered if i["status"] == status]

    keyfn, rev = _SORT_KEYS.get(sort, _SORT_KEYS["added_desc"])
    filtered = sorted(filtered, key=keyfn, reverse=rev)

    allowed_per_page = {50, 100, 250, 500, 1000}
    per = per_page if per_page in allowed_per_page else (PER_PAGE_CARDS if view == "cards" else PER_PAGE_LIST)
    total_filtered = len(filtered)
    total_pages = max(1, math.ceil(total_filtered / per))
    page = min(page, total_pages)
    start = (page - 1) * per
    items = filtered[start:start + per]

    # IDs for select-all / filtered-view bulk actions. Sent in the request BODY
    # (hx-vals), not the URL, so the old ~500 URL-length cap is lifted.
    all_filtered_lib_ids = [i["library_id"] for i in filtered if i.get("library_id")]
    if len(all_filtered_lib_ids) > 5000:
        all_filtered_lib_ids = []

    applog.log_navigation("collection", {
        "total": len(all_items), "filtered": total_filtered,
        "q": q, "system": system, "status": status, "view": view, "page": page,
    })

    covers_enabled = any(
        session.get(AppSetting, f"cover_source_{src.source_id}_enabled") and
        session.get(AppSetting, f"cover_source_{src.source_id}_enabled").value == "true"
        for src in cover_source_registry.all_sources()
    )

    return templates.TemplateResponse(
        request, "collection.html",
        {
            "items": items,
            "systems": systems,
            "roots": roots,
            "q": q,
            "selected_system": system,
            "selected_status": status,
            "selected_root": root,
            "view": view,
            "covers_enabled": covers_enabled,
            "page": page,
            "total_pages": total_pages,
            "total_filtered": total_filtered,
            "page_start": start + 1 if total_filtered else 0,
            "page_end": min(start + per, total_filtered),
            "per_page": per,
            "selected_sort": sort,
            "sort_options": _SORT_OPTIONS,
            "all_filtered_lib_ids": all_filtered_lib_ids,
            "counts": {
                "total": len(all_items),
                "library": sum(1 for i in all_items if i["status"] == "library"),
                "wanted": sum(1 for i in all_items if i["status"] == "wanted"),
                "found": sum(1 for i in all_items if i["status"] == "found"),
                "verified": sum(1 for i in all_items if i["status"] == "verified"),
                "no_ra": sum(1 for i in all_items if i.get("file_hash") and not i.get("ra_matched") and not i.get("unsupported")),
                "unsupported": sum(1 for i in all_items if i.get("unsupported")),
                "duplicate": sum(1 for i in all_items if i.get("duplicate")),
                "has_save": sum(1 for i in all_items if i.get("has_save")),
                "mastered": sum(1 for i in all_items if i.get("mastered")),
                "beaten": sum(1 for i in all_items if i.get("ra_award") in _BEATEN_KINDS and not i.get("mastered")),
                "subset_available": sum(1 for i in all_items if i.get("subsets_available")),
                "bad_chd": sum(1 for i in all_items if i.get("bad_chd")),
                "cross_dir_dup": sum(1 for i in all_items if i.get("cross_dir_dup")),
            },
        },
    )


# ---------------------------------------------------------------------------
# Counts (polled by header bar)
# ---------------------------------------------------------------------------

@router.get("/collection/counts", response_class=HTMLResponse)
async def collection_counts(session: Session = Depends(get_session)):
    all_items = _build_collection(session)
    counts = {
        "total": len(all_items),
        "library": sum(1 for i in all_items if i["status"] == "library"),
        "wanted": sum(1 for i in all_items if i["status"] == "wanted"),
        "found": sum(1 for i in all_items if i["status"] == "found"),
        "verified": sum(1 for i in all_items if i["status"] == "verified"),
        "no_ra": sum(1 for i in all_items if i.get("file_hash") and not i.get("ra_matched") and not i.get("unsupported")),
        "unsupported": sum(1 for i in all_items if i.get("unsupported")),
        "duplicate": sum(1 for i in all_items if i.get("duplicate")),
        "has_save": sum(1 for i in all_items if i.get("has_save")),
        "mastered": sum(1 for i in all_items if i.get("mastered")),
        "beaten": sum(1 for i in all_items if i.get("ra_award") in _BEATEN_KINDS and not i.get("mastered")),
        "subset_available": sum(1 for i in all_items if i.get("subsets_available")),
        "bad_chd": sum(1 for i in all_items if i.get("bad_chd")),
        "cross_dir_dup": sum(1 for i in all_items if i.get("cross_dir_dup")),
    }
    parts = [f'<span>{counts["total"]} total</span>']
    if counts["verified"]:
        parts.append(f'<span class="text-green-500">{counts["verified"]} verified</span>')
    if counts["found"]:
        parts.append(f'<span class="text-blue-400">{counts["found"]} found</span>')
    if counts["library"]:
        parts.append(f'<span class="text-gray-400">{counts["library"]} library only</span>')
    if counts["wanted"]:
        parts.append(f'<span class="text-yellow-500">{counts["wanted"]} wanted</span>')
    if counts["no_ra"]:
        parts.append(f'<span class="text-orange-400">{counts["no_ra"]} no RA match</span>')
    if counts["unsupported"]:
        parts.append(f'<span class="text-slate-500">{counts["unsupported"]} unsupported</span>')
    if counts["duplicate"]:
        parts.append(f'<span class="text-purple-400">{counts["duplicate"]} duplicate</span>')
    if counts["has_save"]:
        parts.append(f'<span class="text-cyan-400">{counts["has_save"]} with save</span>')
    if counts["mastered"]:
        parts.append(f'<span class="text-yellow-300">{counts["mastered"]} mastered</span>')
    if counts["beaten"]:
        parts.append(f'<span class="text-slate-400">{counts["beaten"]} beaten</span>')
    if counts["subset_available"]:
        parts.append(f'<span class="text-amber-400" title="Mastered/owned games with a hash-compatible subset still to play">{counts["subset_available"]} subset avail.</span>')
    if counts.get("bad_chd"):
        parts.append(f'<span class="text-rose-400" title="CHDs using the Zstandard codec (cdzs/zstd) — RetroArch can\'t hash them for achievements until re-encoded">{counts["bad_chd"]} CHD codec</span>')
    if counts.get("cross_dir_dup"):
        parts.append(f'<span class="text-fuchsia-400" title="Duplicate copies that exist across more than one directory">{counts["cross_dir_dup"]} across dirs</span>')
    return HTMLResponse(" ".join(parts))


# ---------------------------------------------------------------------------
# Bulk actions
# ---------------------------------------------------------------------------

@router.post("/collection/recompute-duplicates", response_class=HTMLResponse)
async def recompute_duplicates_endpoint(session: Session = Depends(get_session)):
    """Re-derive the duplicate tags across the whole library (LOCAL — no RA calls)."""
    from app.services.duplicates import recompute_duplicates
    result = recompute_duplicates(session)
    applog.log_action("recompute_duplicates", result)
    n = result["duplicates"]
    msg = (f'&#10003; Tagged {n} duplicate{"s" if n != 1 else ""} '
           f'across {result["groups"]} group{"s" if result["groups"] != 1 else ""}.'
           if n else "&#10003; No duplicates found.")
    return HTMLResponse(f'<span class="text-green-400 text-xs">{msg}</span>')


@router.post("/collection/scan-saves", response_class=HTMLResponse)
async def scan_saves_endpoint(session: Session = Depends(get_session)):
    """Detect which games have an emulator save (LOCAL, READ-ONLY — saves are never
    edited or deleted). Matches saves to ROMs by filename stem."""
    from app.services.saves import scan_saves
    result = scan_saves(session)
    applog.log_action("scan_saves", result)
    if not result["roots"]:
        return HTMLResponse('<span class="text-yellow-400 text-xs">No saves/ROM directory found — set a Saves directory in Settings.</span>')
    g = result["games"]
    return HTMLResponse(
        f'<span class="text-green-400 text-xs">&#10003; {g} game{"s" if g != 1 else ""} with a save '
        f'({result["matched"]} save file{"s" if result["matched"] != 1 else ""} matched of {result["found"]} found).</span>'
    )


@router.post("/collection/bulk/scan", response_class=HTMLResponse)
async def bulk_scan(session: Session = Depends(get_session)):
    """Scan every registered ROM directory and import untracked files into the library."""
    from collections import defaultdict
    from pathlib import Path
    from app.routers.library import is_disc_track
    from app.services import library_roots

    library_roots.reconcile_primary_path(session)
    roots = library_roots.get_roots(session)
    if not roots:
        return HTMLResponse('<span class="text-yellow-400 text-xs">No ROMs directory configured. Set it in Settings first.</span>')

    # Top-level system subfolders across all roots (for the "across M folders" tally).
    folders = 0
    for root in roots:
        base = Path(root.path)
        if base.exists() and base.is_dir():
            folders += sum(1 for d in base.iterdir() if d.is_dir())

    # Files renamed/moved outside the app keep their entry (and hash) instead of re-importing.
    library_roots.reconcile_moved(session, roots)

    existing_entries = session.exec(select(LibraryEntry)).all()
    existing_paths = {e.file_path for e in existing_entries}

    # --- Import new ROMs on disk (all roots) -------------------------------
    cue_cache: dict[str, bool] = {}
    added = 0
    scanned = 0
    new_paths: list[str] = []
    for root, system, title, fname, fpath in library_roots.iter_rom_files(roots, cue_cache):
        scanned += 1
        if fpath in existing_paths:
            continue
        new_paths.append(fpath)
        session.add(LibraryEntry(
            game_title=title, system=system, file_name=fname, file_path=fpath,
            file_size=Path(fpath).stat().st_size, root_id=root.id,
        ))
        existing_paths.add(fpath)
        added += 1

    # --- Clean up disc-track artifacts already in the library --------------
    # Tracks imported before this rule are real files on disk (so they'd never be
    # flagged "missing"), but they're not games — drop the unmatched ones so they
    # stop sitting in no_ra. (Never touch an RA-matched entry, just in case.)
    removed_tracks = 0
    track_ids: set[int] = set()
    for e in existing_entries:
        p = Path(e.file_path)
        if not e.ra_matched and p.exists() and is_disc_track(p, cue_cache):
            track_ids.add(e.id)
            session.delete(e)
            removed_tracks += 1
    live_entries = [e for e in existing_entries if e.id not in track_ids]

    # --- Reconcile against disk: flag missing / resurrect reappeared ------
    existing_entries = live_entries
    on_disk: dict[int, bool] = {}
    for e in existing_entries:
        try:
            st = Path(e.file_path).stat()
            on_disk[id(e)] = True
            if e.file_size != st.st_size:   # backfill / refresh size for the size sort
                e.file_size = st.st_size
                session.add(e)
        except OSError:
            on_disk[id(e)] = False
    restored = 0
    for e in existing_entries:
        if e.missing and on_disk[id(e)]:
            # ROM reappeared on disk → bring it back to life.
            e.missing = False
            e.missing_at = None
            session.add(e)
            restored += 1

    # Flag missing files. The >50%-of-present safety guard (an unmounted drive
    # shouldn't mass-flag the library) is applied PER ROOT, so one offline directory
    # doesn't suppress flagging in the others — nor flag the whole library.
    gone_by_root: dict = defaultdict(list)
    present_by_root: dict = defaultdict(int)
    for e in existing_entries:
        if not e.missing:
            present_by_root[e.root_id] += 1
        if not on_disk[id(e)] and not e.missing:
            gone_by_root[e.root_id].append(e)
    flagged = 0
    for rid, gone in gone_by_root.items():
        present_count = present_by_root.get(rid, 0)
        if gone and len(gone) > max(5, present_count // 2):
            applog.warning(
                "library",
                f"Scan: {len(gone)} of {present_count} files missing in directory "
                f"#{rid} — skipping missing-flag (possible unmounted drive).",
            )
            continue
        for e in gone:
            e.missing = True
            e.missing_at = datetime.utcnow()
            session.add(e)
            flagged += 1

    session.commit()
    from app.services import romm
    romm.request_scan_for_paths(new_paths)
    if added or restored:
        from app.services.duplicates import recompute_duplicates
        recompute_duplicates(session)
    from app.services.saves import scan_saves   # refresh save flags (read-only)
    scan_saves(session)
    applog.log_action("bulk_scan", {
        "roots": len(roots), "scanned": scanned, "folders": folders,
        "added": added, "flagged_missing": flagged, "restored": restored,
        "removed_tracks": removed_tracks,
    })

    summary = f"Scanned {scanned:,} file{'s' if scanned != 1 else ''} across {folders} folder{'s' if folders != 1 else ''}"
    parts = []
    if added:
        parts.append(f"{added} imported")
    if flagged:
        parts.append(f"{flagged} marked missing")
    if restored:
        parts.append(f"{restored} restored")
    if removed_tracks:
        parts.append(f"{removed_tracks} disc-track artifacts removed")
    detail = " — " + ", ".join(parts) if parts else " — no changes"
    return HTMLResponse(f'<span class="text-green-400 text-xs">&#10003; {summary}{detail}.</span>')


def _delete_rom_file(session: Session, e: LibraryEntry) -> tuple[bool, str, int]:
    """Delete the ROM file (and, for a .cue/.gdi, its sibling data/audio tracks) from
    disk. Refuses if the file sits under a read-only root. Returns (ok, error, removed)."""
    import glob
    from pathlib import Path
    if not e.file_path:
        return True, "", 0
    p = Path(e.file_path)

    def _under(root: str) -> bool:
        if not root:
            return False
        try:
            return Path(root) == p.parent or Path(root) in p.parents
        except Exception:
            return False

    if _under(_get_setting(session, "download_dir", "")) and _get_setting(session, "download_dir_readonly", "false") == "true":
        return False, "ROMs directory is read-only (Settings → locks) — file not deleted.", 0
    if _under(_get_setting(session, "check_dir", "")) and _get_setting(session, "check_dir_readonly", "false") == "true":
        return False, "Review directory is read-only (Settings → locks) — file not deleted.", 0

    removed = 0
    try:
        if p.exists():
            p.unlink()
            removed += 1
        # A disc descriptor is only half the rip — drop its same-stem tracks too.
        if p.suffix.lower() in (".cue", ".gdi", ".ccd"):
            for sib in p.parent.glob(glob.escape(p.stem) + ".*"):
                if sib != p and sib.suffix.lower() in (".bin", ".img", ".iso", ".sub", ".ccd", ".cue") and sib.exists():
                    sib.unlink()
                    removed += 1
    except OSError as exc:
        return False, f"Could not delete file: {exc}", removed
    finally:
        if removed:
            from app.services import romm
            romm.request_scan_for_path(str(p))   # no-op for a path outside every library root
    return True, "", removed


def _disc_siblings(p: "Path") -> list:
    """Same-stem data/audio tracks of a .cue/.gdi/.ccd descriptor (so a disc moves as one
    unit). Mirrors the sibling set _delete_rom_file removes."""
    import glob
    from pathlib import Path
    if p.suffix.lower() not in (".cue", ".gdi", ".ccd"):
        return []
    out = []
    for sib in p.parent.glob(glob.escape(p.stem) + ".*"):
        if sib != p and sib.suffix.lower() in (".bin", ".img", ".iso", ".sub", ".ccd", ".cue") and sib.exists():
            out.append(sib)
    return out


async def _relocate(library_id: int, dest_root_id: int) -> tuple[bool, str]:
    """Move one ROM (+ its disc tracks) into `dest_root`, updating file_path + root_id.
    Refuses a read-only source/dest, a same-directory no-op, or a name conflict at the
    destination. Fresh sessions only; the blocking shutil.move runs in an executor with
    NO session held (so the pool isn't drained on a large cross-filesystem copy)."""
    import asyncio
    import shutil
    from pathlib import Path
    from app.services import library_roots
    loop = asyncio.get_event_loop()

    # 1) Read + validate, then release the session before the copy.
    with Session(engine) as session:
        e = session.get(LibraryEntry, library_id)
        if not e:
            return False, "Entry not found."
        roots = library_roots.get_roots(session)
        dest_root = next((r for r in roots if r.id == dest_root_id), None)
        if dest_root is None:
            return False, "Destination directory not found."
        if dest_root.readonly:
            return False, f"Destination '{dest_root.label or dest_root.path}' is read-only."
        src_root = library_roots.root_for_path(roots, e.file_path)
        if src_root is not None and src_root.readonly:
            return False, f"Source '{src_root.label or src_root.path}' is read-only."
        if src_root is not None and src_root.id == dest_root.id:
            return False, "Already in that directory."
        src = Path(e.file_path)
        folder = library_roots.dest_folder_for_system(dest_root, e.system)
        dest_dir = Path(dest_root.path) / folder
        dest = dest_dir / src.name
        if str(dest) == str(e.file_path):
            return False, "Source and destination are the same."
        conflict = dest.exists() or session.exec(
            select(LibraryEntry).where(LibraryEntry.file_path == str(dest), LibraryEntry.id != e.id)
        ).first() is not None
        if conflict:
            return False, f"A file named '{src.name}' already exists in '{dest_root.label or folder}'."
        siblings = _disc_siblings(src)
        game_title = e.game_title

    # 2) Move with NO session held.
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        if src.exists():
            await loop.run_in_executor(None, shutil.move, str(src), str(dest))
        for sib in siblings:
            await loop.run_in_executor(None, shutil.move, str(sib), str(dest_dir / sib.name))
    except Exception as exc:
        applog.error("library", f"Move failed: {exc}", {"library_id": library_id})
        return False, f"Move failed: {exc}"

    # 3) Update the DB in a fresh session.
    with Session(engine) as session:
        e = session.get(LibraryEntry, library_id)
        if e:
            e.file_path = str(dest)
            e.file_name = dest.name
            e.root_id = dest_root_id
            e.missing = False
            e.missing_at = None
            session.add(e)
            session.commit()
    applog.log_action("library_move", {"game": game_title, "dest": str(dest), "root_id": dest_root_id})
    from app.services import romm
    romm.request_scan_for_paths([str(src), str(dest)])
    return True, ""


async def _bulk_move(ids: list[int], dest_root_id: int) -> None:
    """Background batch move — one activity-tray progress entry, per-file fresh session,
    so cards drain as they complete and a mid-batch restart loses at most the in-flight file."""
    from app.services import activity as activity_store
    task_id = "move-batch"
    activity_store.start_batch(task_id, f"Moving {len(ids)} ROM(s)…", len(ids), "move", entry_ids=ids)
    moved = skipped = 0
    try:
        for lid in ids:
            if activity_store.is_cancelled(task_id):
                break
            ok, _err = await _relocate(lid, dest_root_id)
            moved += 1 if ok else 0
            skipped += 0 if ok else 1
            activity_store.complete_entry(task_id, lid)
    finally:
        activity_store.finish(task_id)
    _refresh_duplicates()
    applog.log_action("bulk_move", {"requested": len(ids), "moved": moved, "skipped": skipped, "dest_root_id": dest_root_id})


def _wanted_for_entry(session: Session, e: LibraryEntry) -> WantedGame | None:
    """The WantedGame this library entry satisfies (mirrors _build_collection's
    wanted→library match: by ra_game_id, else title+system), or None."""
    w = None
    if e.ra_game_id:
        w = session.exec(select(WantedGame).where(WantedGame.ra_game_id == e.ra_game_id)).first()
    if w is None:
        w = session.exec(select(WantedGame).where(
            WantedGame.game_title == e.game_title, WantedGame.system == e.system)).first()
    return w


def _purge_orphaned_wanted(session: Session, wanted_ids: list[int]) -> int:
    """Delete each given WantedGame ONLY if no remaining LibraryEntry still satisfies it —
    so a duplicate or subset copy that's still on disk keeps the Wanted record alive, and
    it's removed only once every owned copy of the game/subset is gone. Returns count removed."""
    ids = {w for w in wanted_ids if w}
    if not ids:
        return 0
    remaining = session.exec(select(LibraryEntry)).all()
    by_ra = {e.ra_game_id for e in remaining if e.ra_game_id}
    by_key = {(e.game_title.lower(), e.system.lower()) for e in remaining}
    removed = 0
    for wid in ids:
        w = session.get(WantedGame, wid)
        if not w:
            continue
        still_owned = (w.ra_game_id in by_ra) or ((w.game_title.lower(), w.system.lower()) in by_key)
        if not still_owned:
            session.delete(w)
            removed += 1
    if removed:
        session.commit()
    return removed


@router.post("/collection/library/{library_id}/delete", response_class=HTMLResponse)
async def delete_library_entry(
    library_id: int,
    delete_file: bool = Query(default=False),
    session: Session = Depends(get_session),
):
    """Remove a library entry. `delete_file=true` also deletes the ROM file from disk
    (refused if its root is read-only). On success, HX-Refresh updates the grid/counts;
    on a file-delete refusal the entry is kept and the reason is returned."""
    e = session.get(LibraryEntry, library_id)
    if not e:
        return HTMLResponse("", headers={"HX-Refresh": "true"})
    if delete_file:
        ok, err, removed = _delete_rom_file(session, e)
        if not ok:
            return HTMLResponse(f'<span class="text-red-400 text-xs">{err}</span>')
        applog.log_action("library_delete_file", {
            "game": e.game_title, "file": e.file_name, "removed_files": removed,
        })
    wanted = _wanted_for_entry(session, e)
    wanted_id = wanted.id if wanted else None
    applog.log_action("library_delete", {
        "game": e.game_title, "system": e.system, "was_missing": e.missing, "file_deleted": delete_file,
    })
    session.delete(e)
    session.commit()
    # Drop the matching Wanted record too — but only if no other owned copy (duplicate /
    # subset) still satisfies it, so the game truly leaves the collection.
    _purge_orphaned_wanted(session, [wanted_id] if wanted_id else [])
    _refresh_duplicates()   # a group may collapse or re-elect its canonical
    return HTMLResponse("", headers={"HX-Refresh": "true"})


@router.post("/collection/library/{library_id}/to-wanted", response_class=HTMLResponse)
async def library_to_wanted(library_id: int, session: Session = Depends(get_session)):
    """Move a (missing) library entry to the Wanted hunt list, then remove it."""
    e = session.get(LibraryEntry, library_id)
    if not e:
        return HTMLResponse("")
    if not e.ra_game_id and not is_ra_unsupported(e.system):
        return HTMLResponse(
            '<span class="text-yellow-400 text-xs">No RetroAchievements ID on this entry — can\'t add it to Wanted.</span>'
        )
    # A platform RA can't verify (Switch, PS4…) re-hunts as a non-RA wanted game,
    # keyed on title+console instead of an RA id.
    if e.ra_game_id:
        w = session.exec(select(WantedGame).where(WantedGame.ra_game_id == e.ra_game_id)).first()
    else:
        w = repository.wanted_non_ra(session, e.game_title, e.system)
    if w:
        w.status = HuntStatus.hunting
        w.updated_at = datetime.utcnow()
        session.add(w)
    else:
        session.add(WantedGame(
            game_title=e.game_title, system=e.system, ra_game_id=e.ra_game_id,
            cover_path=e.cover_path or "", status=HuntStatus.hunting,
        ))
    applog.log_action("library_to_wanted", {"game": e.game_title, "system": e.system})
    session.delete(e)
    session.commit()
    return HTMLResponse("")


@router.post("/collection/bulk/fetch-covers", response_class=HTMLResponse)
async def bulk_fetch_covers(
    background_tasks: BackgroundTasks,
    library_ids: str = Form(default=""),
    session: Session = Depends(get_session),
):
    """Queue cover fetches. With `library_ids` (a selection) only those library entries
    that have no cover are fetched; otherwise every tracked game missing a cover is."""
    if _get_setting(session, "covers_dir_readonly", "false") == "true":
        return HTMLResponse('<span class="text-red-400 text-xs">Covers directory is read-only. Disable it in Settings first.</span>')

    from app.routers.wanted import _fetch_cover
    if library_ids:
        ids = [int(x) for x in library_ids.split(",") if x.strip().isdigit()]
        games_needing_cover = []
        library_needing_cover = session.exec(
            select(LibraryEntry).where(LibraryEntry.id.in_(ids), LibraryEntry.cover_path == "")
        ).all()
    else:
        games_needing_cover = session.exec(
            select(WantedGame).where(WantedGame.cover_path == "")
        ).all()
        library_needing_cover = session.exec(
            select(LibraryEntry).where(LibraryEntry.cover_path == "")
        ).all()

    queued = len(games_needing_cover) + len(library_needing_cover)
    if queued:
        from app.services import activity as activity_store
        activity_store.start_batch("cover-batch", "Fetching covers", queued, "cover")
    for game in games_needing_cover:
        background_tasks.add_task(_fetch_cover, game.id, game.ra_game_id, game.game_title, game.system, "cover-batch")
    for entry in library_needing_cover:
        background_tasks.add_task(_fetch_cover_for_library, entry.id, entry.ra_game_id, entry.game_title, entry.system, "cover-batch")

    applog.log_action("bulk_fetch_covers", {"queued": queued, "scoped": bool(library_ids)})
    if queued:
        return HTMLResponse(f'<span class="text-green-400 text-xs">&#10003; Fetching covers for {queued} game{"s" if queued != 1 else ""}…</span>')
    msg = "All selected games already have covers." if library_ids else "All tracked games already have covers."
    return HTMLResponse(f'<span class="text-gray-400 text-xs">{msg}</span>')


@router.post("/collection/bulk/rehash", response_class=HTMLResponse)
async def bulk_rehash(
    background_tasks: BackgroundTasks,
    library_ids: str = Form(default=""),
    unhashed_only: bool = Form(default=False),
    unmatched_only: bool = Form(default=False),
    session: Session = Depends(get_session),
):
    """Re-hash library entries (LOCAL — no RA calls). library_ids scopes to a
    subset; unhashed_only = only entries with no hash; unmatched_only = only
    not-yet-RA-matched entries (fixes disc/arcade/NDS that carry stale plain-MD5
    hashes, without disturbing already-matched cartridge games)."""
    stmt = select(LibraryEntry)
    if library_ids:
        ids = [int(x) for x in library_ids.split(",") if x.strip().isdigit()]
        stmt = stmt.where(LibraryEntry.id.in_(ids))
    if unhashed_only:
        stmt = stmt.where(LibraryEntry.file_hash.is_(None))
    if unmatched_only:
        stmt = stmt.where(LibraryEntry.ra_matched == False)  # noqa: E712
    entries = session.exec(stmt).all()

    if not entries:
        return HTMLResponse('<span class="text-gray-400 text-xs">No matching entries to hash.</span>')

    background_tasks.add_task(_do_rehash, [e.id for e in entries])
    applog.log_action("bulk_rehash", {"count": len(entries), "unhashed_only": unhashed_only, "unmatched_only": unmatched_only})
    label = "un-hashed" if unhashed_only else "unmatched" if unmatched_only else ""
    return HTMLResponse(f'<span class="text-blue-400 text-xs">&#8635; Hashing {len(entries)} {label} ROM{"s" if len(entries) != 1 else ""}… (local, no RA calls)</span>')


@router.post("/collection/bulk/verify", response_class=HTMLResponse)
async def bulk_verify(
    background_tasks: BackgroundTasks,
    library_ids: str = Form(default=""),          # scope to the selection / filtered view
    include_matched: bool = Form(default=False),  # re-verify already RA-matched too
    session: Session = Depends(get_session),
):
    """Verify library hashes against RetroAchievements.

    Scope: `library_ids` limits to the current filtered view (else the entire
    library). By default already-RA-matched ROMs are SKIPPED so we don't re-hammer
    RA for games already verified; `include_matched=true` re-verifies them too.
    """
    username = _get_setting(session, "ra_username")
    api_key = _get_setting(session, "ra_api_key")
    if not username or not api_key:
        return HTMLResponse('<span class="text-yellow-400 text-xs">Add RetroAchievements credentials in Settings to verify hashes.</span>')

    stmt = select(LibraryEntry).where(
        LibraryEntry.file_hash.is_not(None),
        LibraryEntry.system.not_in(RA_UNSUPPORTED_SYSTEMS),  # never call RA for unverifiable platforms
    )
    if library_ids:
        ids = [int(x) for x in library_ids.split(",") if x.strip().isdigit()]
        stmt = stmt.where(LibraryEntry.id.in_(ids))
    if not include_matched:
        stmt = stmt.where(LibraryEntry.ra_matched == False)  # noqa: E712
    entries = session.exec(stmt).all()

    scope = "filtered view" if library_ids else "entire library"
    if not entries:
        none_msg = "Nothing to verify in this view." if library_ids else "All hashed ROMs are already verified."
        return HTMLResponse(f'<span class="text-gray-400 text-xs">{none_msg}</span>')

    background_tasks.add_task(_do_verify, [e.id for e in entries], username, api_key)
    applog.log_action("bulk_verify", {"count": len(entries), "scope": scope, "include_matched": include_matched})
    mode = "re-verifying incl. matched" if include_matched else "unmatched only"
    return HTMLResponse(
        f'<span class="text-blue-400 text-xs">&#10003; Checking {len(entries)} hash{"es" if len(entries) != 1 else ""} '
        f'against RetroAchievements ({scope}, {mode})…</span>'
    )


@router.post("/collection/bulk/delete", response_class=HTMLResponse)
async def bulk_delete(
    library_ids: str = Form(default=""),
    delete_file: bool = Form(default=False),
    session: Session = Depends(get_session),
):
    """Delete a selection of library entries. `delete_file=true` also removes the ROM
    file(s) from disk via _delete_rom_file (honours read-only locks, deletes .cue/.gdi
    sibling tracks, never touches saves); entries whose file is locked are kept + counted."""
    ids = [int(x) for x in library_ids.split(",") if x.strip().isdigit()]
    if not ids:
        return HTMLResponse('<span class="text-gray-400 text-xs">No entries selected.</span>')
    deleted = files_removed = skipped = 0
    affected_wanted: list[int] = []
    for lid in ids:
        e = session.get(LibraryEntry, lid)
        if not e:
            continue
        if delete_file:
            ok, _err, removed = _delete_rom_file(session, e)
            if not ok:
                skipped += 1     # locked root — keep the entry
                continue
            files_removed += removed
        w = _wanted_for_entry(session, e)
        if w:
            affected_wanted.append(w.id)
        session.delete(e)
        deleted += 1
    session.commit()
    removed_wanted = _purge_orphaned_wanted(session, affected_wanted)  # only if no copy remains
    _refresh_duplicates()   # groups may collapse
    applog.log_action("bulk_delete", {
        "requested": len(ids), "deleted": deleted, "files_removed": files_removed,
        "skipped_locked": skipped, "wanted_removed": removed_wanted, "delete_file": delete_file,
    })
    parts = [f'{deleted} entr{"y" if deleted == 1 else "ies"} removed']
    if delete_file:
        parts.append(f'{files_removed} file{"s" if files_removed != 1 else ""} deleted')
    if removed_wanted:
        parts.append(f'{removed_wanted} cleared from Wanted')
    if skipped:
        parts.append(f'{skipped} skipped (read-only lock)')
    return HTMLResponse(
        f'<span class="text-green-400 text-xs">&#10003; {", ".join(parts)}.</span>',
        headers={"HX-Refresh": "true"},
    )


@router.post("/collection/library/{library_id}/move", response_class=HTMLResponse)
async def move_library_entry(library_id: int, dest_root_id: int = Form(...)):
    """Move a single ROM (+ disc tracks) to another directory. Opens its own sessions
    (no Depends, so the pool isn't held across the file copy). Returns HX-Refresh on
    success (grid/badges/duplicate flags update) or an inline error on refusal."""
    ok, err = await _relocate(library_id, dest_root_id)
    if not ok:
        return HTMLResponse(f'<span class="text-red-400 text-xs">{err}</span>')
    _refresh_duplicates()   # a cross-directory group may re-elect its canonical
    return HTMLResponse("", headers={"HX-Refresh": "true"})


@router.post("/collection/bulk/move", response_class=HTMLResponse)
async def bulk_move(
    background_tasks: BackgroundTasks,
    library_ids: str = Form(default=""),
    dest_root_id: int = Form(...),
    session: Session = Depends(get_session),
):
    """Move a selection of ROMs to another directory in the background (one activity-tray
    progress entry). Read-only/conflict/same-dir entries are skipped per-file."""
    ids = [int(x) for x in library_ids.split(",") if x.strip().isdigit()]
    if not ids:
        return HTMLResponse('<span class="text-gray-400 text-xs">No entries selected.</span>')
    from app.services import library_roots
    dest_root = next((r for r in library_roots.get_roots(session) if r.id == dest_root_id), None)
    if dest_root is None:
        return HTMLResponse('<span class="text-red-400 text-xs">Destination directory not found.</span>')
    if dest_root.readonly:
        return HTMLResponse('<span class="text-red-400 text-xs">Destination directory is read-only.</span>')
    background_tasks.add_task(_bulk_move, ids, dest_root_id)
    return HTMLResponse(
        f'<span class="text-blue-400 text-xs">&#8635; Moving {len(ids)} ROM{"s" if len(ids) != 1 else ""} '
        f'to {dest_root.label or dest_root.path}… reload when the activity tray clears.</span>'
    )


@router.post("/collection/sync-subsets", response_class=HTMLResponse)
async def sync_subsets_endpoint(background_tasks: BackgroundTasks, session: Session = Depends(get_session)):
    """On-demand full subset-cache refresh from RetroAchievements (cached locally).
    Enumerates each owned game's subsets + their accepted hashes, then re-derives flags."""
    username = _get_setting(session, "ra_username")
    api_key = _get_setting(session, "ra_api_key")
    if not username or not api_key:
        return HTMLResponse('<span class="text-yellow-400 text-xs">Add RetroAchievements credentials in Settings to detect subsets.</span>')
    from app.services.subsets import refresh_subset_cache
    from app.services.game_sets import refresh_game_sets
    background_tasks.add_task(refresh_subset_cache)              # V1 hash-match subsets
    background_tasks.add_task(refresh_game_sets)                 # V2 set-aware (compatibility + patch links)
    return HTMLResponse('<span class="text-blue-400 text-xs">&#8635; Detecting subsets from RetroAchievements… reload when the activity tray clears.</span>')


@router.post("/collection/sync-awards", response_class=HTMLResponse)
async def sync_awards_endpoint(session: Session = Depends(get_session)):
    """Re-derive Mastered/Beaten awards (from the local RA mirror) and subset flags
    (from the cached subset hashes) — LOCAL only, no RA calls."""
    from app.services.mastery import sync_library_awards
    from app.services.subsets import recompute_subset_flags
    a = sync_library_awards(session)
    f = recompute_subset_flags(session)
    applog.log_action("sync_awards", {**a, **f})
    return HTMLResponse(
        f'<span class="text-green-400 text-xs">&#10003; {a["mastered"]} mastered, {a["beaten"]} beaten · '
        f'{f["subset_available"]} with a subset available.</span>'
    )


# ---------------------------------------------------------------------------
# Per-entry cover refresh
# ---------------------------------------------------------------------------

@router.post("/library/{library_id}/refresh-cover", response_class=HTMLResponse)
async def refresh_library_cover(
    library_id: int,
    background_tasks: BackgroundTasks,
    session: Session = Depends(get_session),
):
    """Delete existing cover for a library entry and re-fetch from enabled sources."""
    if _get_setting(session, "covers_dir_readonly", "false") == "true":
        return HTMLResponse(
            '<button disabled class="absolute bottom-2 left-2 bg-red-900/50 border border-red-800 '
            'rounded-full px-1.5 py-0.5 text-xs text-red-300" title="Covers directory is read-only">Read-only</button>'
        )
    from pathlib import Path
    entry = session.get(LibraryEntry, library_id)
    if not entry:
        return HTMLResponse("")

    if entry.cover_path:
        covers_dir = Path(_get_setting(session, "covers_dir", "static/covers"))
        cover_file = covers_dir / Path(entry.cover_path).name
        cover_file.unlink(missing_ok=True)
        entry.cover_path = ""
        session.add(entry)
        session.commit()

    background_tasks.add_task(
        _fetch_cover_for_library, library_id, entry.ra_game_id, entry.game_title, entry.system
    )
    applog.log_action("refresh_cover_library", {"id": library_id, "game": entry.game_title})
    return HTMLResponse(
        '<button disabled class="absolute bottom-2 left-2 bg-blue-900/50 border border-blue-800 '
        'rounded-full px-1.5 py-0.5 text-xs text-blue-300">Fetching…</button>'
    )


# ---------------------------------------------------------------------------
# Background task implementations
# ---------------------------------------------------------------------------

async def _do_rehash(entry_ids: list[int]) -> None:
    from app.services.hasher import hash_rom
    from app.services.rahasher import ra_hash_or_fallback
    from app.services import activity as activity_store
    from pathlib import Path

    batch_id = "rehash-batch"
    activity_store.start_batch(
        batch_id,
        f"Hashing {len(entry_ids)} ROM{'s' if len(entry_ids) != 1 else ''}",
        len(entry_ids), "rehash", entry_ids=entry_ids,
    )

    # Read each entry, hash with NO session held across the await, then commit the
    # result on its own. Holding one session across the whole batch kept SQLite's
    # write lock for minutes, so concurrent writes (e.g. extension Add-to-Wanted)
    # failed with "database is locked" → HTTP 500.
    processed = 0
    for eid in entry_ids:
        if activity_store.is_cancelled(batch_id):
            break
        with Session(engine) as session:
            entry = session.get(LibraryEntry, eid)
            if not entry:
                activity_store.complete_entry(batch_id, eid)
                continue
            fpath, system = entry.file_path, entry.system
            game_title, old_hash = entry.game_title, entry.file_hash
        p = Path(fpath)
        if not p.exists():
            activity_store.complete_entry(batch_id, eid)
            continue
        try:
            result, used_rahasher = await ra_hash_or_fallback(p, system)
        except Exception as exc:
            applog.warning("hash", f"Rehash failed for {fpath}: {exc}")
            activity_store.complete_entry(batch_id, eid)
            continue
        applog.log_action("rehash_entry", {
            "game": game_title,
            "system": system,
            "hasher": "rahasher" if used_rahasher else "python_md5",
            "old_hash": old_hash or "none",
            "new_hash": result,
            "hash_changed": old_hash != result,
        })
        try:
            file_size = p.stat().st_size
        except OSError:
            file_size = None
        with Session(engine) as session:
            entry = session.get(LibraryEntry, eid)
            if entry:
                entry.file_hash = result
                entry.hashed_at = datetime.utcnow()
                entry.hash_verified = False
                entry.ra_matched = False
                entry.ra_checked_at = None   # hash changed → the old RA check is void; re-check it
                if file_size is not None:
                    entry.file_size = file_size
                session.add(entry)
                session.commit()
                processed += 1
        activity_store.complete_entry(batch_id, eid)
    activity_store.finish(batch_id)
    applog.log_action("bulk_rehash_done", {"count": processed, "cancelled": activity_store.is_cancelled(batch_id)})
    _refresh_duplicates()


async def _fetch_cover_for_library(library_id: int, ra_game_id: int, game_title: str, system: str, batch_id: str = "") -> None:
    """Fetch cover art for a library-only entry (no WantedGame record)."""
    import json as _json
    from datetime import datetime as _dt
    from app.services import cover_sources as cover_source_registry
    from app.services import activity as activity_store
    from app.db.models import AppSetting

    task_id = f"cover-lib-{library_id}"
    activity_store.start(task_id, f"Cover art: {game_title}", task_type="cover")

    with Session(engine) as s:
        def _gs(key: str, default: str = "") -> str:
            setting = s.get(AppSetting, key)
            return setting.value if setting else default

        from pathlib import Path
        covers_dir = Path(_gs("covers_dir", "static/covers"))
        if _gs("covers_dir_readonly", "false") == "true":
            activity_store.finish(task_id)
            return

        config: dict = {
            "ra_username": _gs("ra_username"),
            "ra_api_key": _gs("ra_api_key"),
        }
        for src in cover_source_registry.all_sources():
            if src.requires_api_key:
                k = f"cover_source_{src.source_id}_api_key"
                config[k] = _gs(k)

        order_raw = _gs("cover_sources_order", "")
        all_srcs = cover_source_registry.all_sources()
        if order_raw:
            try:
                order = _json.loads(order_raw)
                src_map = {s.source_id: s for s in all_srcs}
                ordered = [src_map[sid] for sid in order if sid in src_map]
                ordered_ids = {s.source_id for s in ordered}
                ordered += [s for s in all_srcs if s.source_id not in ordered_ids]
            except (ValueError, KeyError):
                ordered = all_srcs
        else:
            ordered = all_srcs

        enabled_srcs = [
            s for s in ordered
            if _gs(f"cover_source_{s.source_id}_enabled", "false") == "true"
        ]

    covers_dir.mkdir(parents=True, exist_ok=True)
    cover_filename = f"{ra_game_id}.png" if ra_game_id else f"lib_{library_id}.png"
    cover_file = covers_dir / cover_filename

    # Reuse an already-downloaded cover without a network round-trip
    if cover_file.exists():
        with Session(engine) as session:
            entry = session.get(LibraryEntry, library_id)
            if entry:
                entry.cover_path = f"covers/{cover_filename}"
                session.add(entry)
                session.commit()
        activity_store.finish(task_id)
        if batch_id:
            activity_store.increment(batch_id)
        return

    image_bytes: bytes | None = None
    for src in enabled_srcs:
        try:
            image_bytes = await src.fetch_cover(ra_game_id, game_title, system, config)
            if image_bytes:
                break
        except Exception:
            continue

    try:
        if image_bytes:
            cover_file.write_bytes(image_bytes)
            with Session(engine) as session:
                entry = session.get(LibraryEntry, library_id)
                if entry:
                    entry.cover_path = f"covers/{cover_filename}"
                    session.add(entry)
                    session.commit()
    finally:
        activity_store.finish(task_id)
        if batch_id:
            activity_store.increment(batch_id)


async def _do_verify(entry_ids: list[int], username: str, api_key: str) -> None:
    from app.services.ra_client import RAClient
    from app.services import activity as activity_store
    from app.services.sources.errors import SourceRateLimitError

    batch_id = "verify-batch"
    activity_store.start_batch(
        batch_id,
        f"Verifying {len(entry_ids)} hash{'es' if len(entry_ids) != 1 else ''}",
        len(entry_ids), "verify", entry_ids=entry_ids,
    )

    ra = RAClient(username, api_key)
    matched = 0
    checked = 0
    matched_ids: list[int] = []

    # Fresh session per entry — never hold one open across the lookup await (SQLite
    # lock safety), and commit each result so progress is live + durable: no_ra drops
    # as we go, and a restart loses at most the in-flight entry, not the whole batch.
    for eid in entry_ids:
        if activity_store.is_cancelled(batch_id):
            break
        with Session(engine) as session:
            entry = session.get(LibraryEntry, eid)
            file_hash = entry.file_hash if entry else None
            file_name = entry.file_name if entry else str(eid)
        if not file_hash:
            activity_store.complete_entry(batch_id, eid)
            continue
        try:
            match = await ra.lookup_hash(file_hash)
        except SourceRateLimitError:
            # Stop rather than hammer RA — the rest is left to a later run or the
            # scheduled resumable re-verify.
            applog.warning("hash", "Bulk verify hit RA rate-limit (429) — stopping early to avoid hammering RA.")
            break
        except Exception as exc:
            applog.warning("hash", f"RA verify failed for {file_name}: {exc}")
            activity_store.complete_entry(batch_id, eid)
            continue
        checked += 1
        with Session(engine) as session:
            entry = session.get(LibraryEntry, eid)
            if entry:
                if match:
                    entry.ra_matched = True
                    entry.hash_verified = True
                    entry.ra_game_id = entry.ra_game_id or match.get("ID")
                    if entry.ra_game_id:
                        matched_ids.append(entry.ra_game_id)
                    matched += 1
                entry.ra_checked_at = datetime.utcnow()  # leaves the resumable-verify work set
                session.add(entry)
                session.commit()
        activity_store.complete_entry(batch_id, eid)
    activity_store.finish(batch_id)
    applog.log_action("bulk_verify_done", {"checked": checked, "matched": matched})
    _refresh_duplicates()
    # Determine subsets for the games this pass matched (scoped — the full sweep that
    # catches newly-published subsets rides autodiscover).
    if matched_ids:
        try:
            from app.services.subsets import refresh_subset_cache
            await refresh_subset_cache(game_ids=list(set(matched_ids)))
        except Exception as exc:
            applog.warning("hash", f"Subset cache refresh after verify failed: {exc}")


def _refresh_duplicates() -> None:
    """Re-derive duplicate tags after a pass that may change hashes/RA ids. Best-effort
    — a tagging hiccup must never fail the hashing/verify batch that just succeeded."""
    try:
        from app.services.duplicates import recompute_duplicates
        with Session(engine) as session:
            recompute_duplicates(session)
    except Exception as exc:
        applog.warning("hash", f"recompute_duplicates failed: {exc}")
