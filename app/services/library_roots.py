"""Multiple ROM directories ("library roots") — registration, console mapping, and
the one shared on-disk walk.

The library is the UNION of all registered `LibraryRoot`s (the combined collection
view). Exactly one root is `is_primary` — the default download/file target. Each root
carries its OWN folder→system map (manual per-directory mapping), so the same console
can live under different folder names in different directories (`psx` here, `Sony
PlayStation` there) and still group as one system.

Direction note: a root's `folder_map` JSON is **folder→system** (the scanner's direct
lookup + the natural shape for "assign a console to each folder"), NOT the legacy global
`folder_map` setting's system→folder. `dest_folder_for_system` inverts it when filing a
download.

Leaf-ish: imports `app.db`, `app.services.settings`, and `DEFAULT_FOLDER_MAP` (a plain
dict) from `ra_client`. The on-disk walk lazily imports the scan helpers from
`routers.library` (same pattern scheduler.run_scan already uses) to avoid a module-load
services→routers import.
"""
import json
import os
from pathlib import Path
from typing import Iterator, Optional

from sqlmodel import Session, select

from app.db.models import LibraryEntry, LibraryRoot
from app.services import settings as app_settings
from app.services.ra_client import DEFAULT_FOLDER_MAP


# DEFAULT_FOLDER_MAP is {system: folder}; reverse it once for folder→system fallback.
_DEFAULT_FOLDER_TO_SYSTEM: dict[str, str] = {
    folder: system for system, folder in DEFAULT_FOLDER_MAP.items()
}


def _norm(path: str) -> str:
    """Case/separator-normalized absolute-ish path for prefix comparison."""
    return os.path.normcase(os.path.normpath(path))


# --- Queries ---------------------------------------------------------------

def get_roots(session: Session) -> list[LibraryRoot]:
    return list(session.exec(select(LibraryRoot).order_by(LibraryRoot.position, LibraryRoot.id)).all())


def primary_root(session: Session) -> Optional[LibraryRoot]:
    roots = get_roots(session)
    for r in roots:
        if r.is_primary:
            return r
    return roots[0] if roots else None


def root_for_path(roots: list[LibraryRoot], path: str) -> Optional[LibraryRoot]:
    """Longest-prefix match of an absolute file path to its owning root."""
    target = _norm(path)
    best: Optional[LibraryRoot] = None
    best_len = -1
    for r in roots:
        rp = _norm(r.path)
        if target == rp or target.startswith(rp + os.sep):
            if len(rp) > best_len:
                best, best_len = r, len(rp)
    return best


# --- Console mapping -------------------------------------------------------

def _root_folder_map(root: LibraryRoot) -> dict[str, str]:
    """The root's folder→system map (guarded against corrupt JSON)."""
    try:
        data = json.loads(root.folder_map or "{}")
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def resolve_system(root: LibraryRoot, folder_name: str) -> str:
    """folder_name → canonical system, using the root's map first, then the built-in
    default aliases, then the folder name itself (matches the legacy single-root behaviour)."""
    fm = _root_folder_map(root)
    if folder_name in fm and fm[folder_name]:
        return fm[folder_name]
    if folder_name in _DEFAULT_FOLDER_TO_SYSTEM:
        return _DEFAULT_FOLDER_TO_SYSTEM[folder_name]
    return folder_name


def dest_folder_for_system(root: LibraryRoot, system: str) -> str:
    """Folder name (under `root`) to FILE a ROM of `system` into. Inverts the root's
    folder→system map (first folder that maps to this system, deterministic), then the
    global default, then the system name itself."""
    fm = _root_folder_map(root)
    matches = sorted(folder for folder, sys in fm.items() if sys == system)
    if matches:
        return matches[0]
    return DEFAULT_FOLDER_MAP.get(system, system)


def reconcile_primary_path(session: Session) -> None:
    """Keep the primary root's path == the `download_dir` setting (the field that edits
    it). The Settings form syncs them explicitly, but anything that sets `download_dir`
    directly (tests, env-seeded defaults, the legacy single-dir flow) should still drive
    the primary directory — so scan/download chokepoints call this first. Seeds the
    primary if none exists yet."""
    root = primary_root(session)
    if root is None:
        ensure_primary_and_backfill(session)
        return
    dd = app_settings.get(session, "download_dir", "")
    if dd:
        norm = os.path.normpath(dd)
        if root.path != norm:
            root.path = norm
            session.add(root)
            session.commit()


def download_target(session: Session, system: str) -> tuple[str, str, Optional[int]]:
    """Where to FILE a downloaded/moved ROM of `system`: (base_dir, folder_name, root_id).
    Uses the primary root; falls back to the legacy `download_dir` setting when no roots
    exist yet (a fresh install before seeding)."""
    reconcile_primary_path(session)
    root = primary_root(session)
    if root is not None:
        return root.path, dest_folder_for_system(root, system), root.id
    download_dir = app_settings.get(session, "download_dir", "/roms")
    legacy = app_settings.get_json(session, "folder_map", {})
    folder = (legacy.get(system) if isinstance(legacy, dict) else None) or DEFAULT_FOLDER_MAP.get(system, system)
    return download_dir, folder, None


# --- Shared on-disk walk ---------------------------------------------------

def iter_rom_files(
    roots: list[LibraryRoot], cue_cache: dict | None = None
) -> Iterator[tuple[LibraryRoot, str, str, str, str]]:
    """Yield (root, system, title, file_name, file_path) for every standalone ROM file
    across ALL roots — the single walk reused by every scan path. Skips disc tracks
    (.bin/.img of a cuesheet) and non-ROM extensions. `cue_cache` memoises the per-folder
    cuesheet check across the whole sweep."""
    from app.routers.library import ROM_EXTENSIONS, _rom_title, is_disc_track

    if cue_cache is None:
        cue_cache = {}
    for root in roots:
        base = Path(root.path)
        if not base.exists() or not base.is_dir():
            continue
        for subdir in sorted(base.iterdir()):
            if not subdir.is_dir():
                continue
            system = resolve_system(root, subdir.name)
            for f in sorted(subdir.rglob("*")):
                if not f.is_file() or f.suffix.lower() not in ROM_EXTENSIONS:
                    continue
                if is_disc_track(f, cue_cache):
                    continue
                yield root, system, _rom_title(f), f.name, str(f)


# --- Relinking files that moved outside the app ----------------------------

def _size(path: str) -> int:
    try:
        return Path(path).stat().st_size
    except OSError:
        return -1


def _same_file(old: LibraryEntry, size: int, other_hash: Optional[str] = None) -> bool:
    """Could the on-disk file of `size` be the one `old` tracked? Name already matched;
    a recorded size must match, and two known hashes must agree."""
    if size < 0:
        return False
    if old.file_size and old.file_size != size:
        return False
    if old.file_hash and other_hash and old.file_hash != other_hash:
        return False
    return True


def reconcile_moved(session: Session, roots: list[LibraryRoot]) -> dict:
    """Recognise ROMs that were renamed/moved on disk OUTSIDE the app (a console folder
    renamed, files shifted between drives by hand) instead of importing them as new and
    re-hashing them. Called at the top of every scan path. Two passes, both keyed on
    file name + size:

    1. **merge** — an earlier scan already imported the moved file as a NEW entry: there
       is an old entry whose file is gone and a newer entry, same name, whose file exists.
       Keep the old one (it carries the hash, RA match, awards and cover), point it at the
       new path, delete the newer twin.
    2. **relink** — an untracked file on disk has the same name + size as exactly one
       entry whose file is gone: update that entry's path in place.

    Ambiguous cases (several gone entries could match, sizes differ, hashes disagree) are
    left alone and fall through to the normal import. Returns {"merged": n, "relinked": n}.
    """
    from collections import defaultdict

    merged = relinked = 0

    # --- 1. merge re-imported twins ------------------------------------------
    by_name: dict[str, list[LibraryEntry]] = defaultdict(list)
    for e in session.exec(select(LibraryEntry)).all():
        by_name[e.file_name].append(e)
    exists_cache: dict[str, bool] = {}

    def _exists(path: str) -> bool:
        if path not in exists_cache:
            exists_cache[path] = Path(path).exists()
        return exists_cache[path]

    for name, group in by_name.items():
        if len(group) < 2:
            continue
        gone = [e for e in group if not _exists(e.file_path)]
        present = [e for e in group if _exists(e.file_path)]
        if not gone or not present:
            continue
        for old in sorted(gone, key=lambda e: e.id or 0):
            twins = [p for p in present
                     if (p.id or 0) > (old.id or 0)
                     and _same_file(old, _size(p.file_path), p.file_hash)]
            if len(twins) != 1:
                continue
            twin = twins[0]
            # More than one gone entry could claim this twin → ambiguous, skip.
            claimants = [g for g in gone
                         if (twin.id or 0) > (g.id or 0)
                         and _same_file(g, _size(twin.file_path), twin.file_hash)]
            if len(claimants) != 1:
                continue
            new_path, new_root, new_size = twin.file_path, twin.root_id, _size(twin.file_path)
            new_hash, new_hashed_at = twin.file_hash, getattr(twin, "hashed_at", None)
            present.remove(twin)
            session.delete(twin)
            session.flush()                  # free the unique file_path before reusing it
            old.file_path = new_path
            old.root_id = new_root
            old.file_size = new_size
            old.missing = False
            old.missing_at = None
            if not old.file_hash and new_hash:
                old.file_hash = new_hash
                old.hashed_at = new_hashed_at
            session.add(old)
            exists_cache[new_path] = True
            merged += 1
    if merged:
        session.commit()

    # --- 2. relink untracked files to their gone entry -----------------------
    tracked = set(session.exec(select(LibraryEntry.file_path)).all())
    untracked: list[tuple[str, str, Optional[int]]] = []
    for root, _system, _title, fname, fpath in iter_rom_files(roots):
        if fpath not in tracked:
            untracked.append((fname, fpath, root.id))
    if untracked:
        names = sorted({u[0] for u in untracked})
        gone_by_name: dict[str, list[LibraryEntry]] = defaultdict(list)
        for i in range(0, len(names), 400):
            chunk = names[i:i + 400]
            for e in session.exec(
                select(LibraryEntry).where(LibraryEntry.file_name.in_(chunk))
            ).all():
                if not _exists(e.file_path):
                    gone_by_name[e.file_name].append(e)
        files_by_name: dict[str, list[tuple[str, Optional[int]]]] = defaultdict(list)
        for fname, fpath, root_id in untracked:
            files_by_name[fname].append((fpath, root_id))
        for fname, files in files_by_name.items():
            pool = gone_by_name.get(fname) or []
            if not pool:
                continue
            for fpath, root_id in files:
                size = _size(fpath)
                matches = [e for e in pool if _same_file(e, size)]
                rivals = [f for f in files if _size(f[0]) == size]
                if len(matches) != 1 or len(rivals) != 1:
                    continue                 # ambiguous → normal import
                e = matches[0]
                pool.remove(e)
                e.file_path = fpath
                e.root_id = root_id
                e.file_size = size
                e.missing = False
                e.missing_at = None
                session.add(e)
                relinked += 1
        if relinked:
            session.commit()

    if merged or relinked:
        from app.services import logger as applog
        applog.info("library", f"Recognised moved ROMs: {relinked} relinked, {merged} duplicate "
                               f"entries merged (no re-hash)", {"relinked": relinked, "merged": merged})
    return {"merged": merged, "relinked": relinked}


# --- Startup seeding + backfill --------------------------------------------

def ensure_primary_and_backfill(session: Session) -> None:
    """Idempotent, run every startup. Seeds the primary root from the legacy
    `download_dir` setting (migrating the reversed global folder_map into its folder→system
    map) when no roots exist, guarantees exactly one primary, then backfills any
    LibraryEntry.root_id that's still NULL by longest-prefix path match."""
    roots = get_roots(session)
    if not roots:
        download_dir = app_settings.get(session, "download_dir", "")
        if download_dir:
            # Migrate the legacy global {system: folder} map → per-root {folder: system}.
            legacy = app_settings.get_json(session, "folder_map", {})
            folder_to_system = {
                folder: system for system, folder in legacy.items() if folder
            } if isinstance(legacy, dict) else {}
            session.add(LibraryRoot(
                path=os.path.normpath(download_dir),
                label="Main",
                is_primary=True,
                position=0,
                folder_map=json.dumps(folder_to_system),
            ))
            session.commit()
            roots = get_roots(session)
    elif not any(r.is_primary for r in roots):
        roots[0].is_primary = True
        session.add(roots[0])
        session.commit()

    if not roots:
        return

    # Backfill root_id for legacy entries (or any left null).
    unassigned = session.exec(
        select(LibraryEntry).where(LibraryEntry.root_id == None)  # noqa: E711
    ).all()
    changed = False
    for entry in unassigned:
        r = root_for_path(roots, entry.file_path)
        if r is not None:
            entry.root_id = r.id
            session.add(entry)
            changed = True
    if changed:
        session.commit()
