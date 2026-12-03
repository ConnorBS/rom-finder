# app/routers/ — Router Patterns & Gotchas

## Downloads & Pending Approval Flow

### Status lifecycle
`pending` → `downloading` → `hashing` → `verifying` (if RA creds set) → `pending_approval` (if check_dir on) or `completed`

On approval: `pending_approval` → **`moving`** → row deleted (LibraryEntry created). `moving` exists so the card flips to a "Moving…" spinner the instant you click, and the file move runs in the **background** instead of inline (see below).

**Auto-hunt downloads now appear as cards too.** `hunter.auto_hunt` creates a transient `Download` (`status=downloading`, `hunt_task_id="hunt-{wanted_id}"`, `file_path=None`) per attempt with a real `progress_callback`, so the Downloads page + tray show live hunt-download progress and a **Cancel** button (`hx-post /activity/cancel/{hunt_task_id}`). Cancel **aborts the in-flight download within ~2s** (the hunt polls the flag during the download, not only between candidates) and **stops the hunt without the torrent/usenet fallback** (it no longer parks the game in `awaiting_external` — the reported "can't cancel from the queue" bug). On verify the row is reused (→ `pending_approval`, `hunt_task_id` cleared); on bad_hash/fail it's deleted (the `HuntAttempt` is the record); on cancel it's deleted with no `HuntAttempt`. See `app/services/CLAUDE.md` → hunter.

**Orphaned-card reaper (un-cancellable "Downloading 0%" after a redeploy).** The above only cleans up if the hunt coroutine *runs to its `finally`* — but a **hard restart** (the SIGKILL Watchtower issues on a redeploy) kills the coroutine without it, stranding the transient card; and the in-memory hunt task is gone too, so its Cancel button (which only signals that task — `POST /activity/cancel/{task_id}` → `activity_store.cancel`) becomes a permanent no-op (the user's "Learning with the Pooyoos keeps downloading and I can't cancel it"). Fixed three ways, all via `hunter.reap_orphaned_hunt_downloads(task_id=None)` (deletes transient `downloading`/`hashing`/`verifying` rows with a `hunt_task_id` and **no live `ExternalDownload` backing them**): (1) **startup** — `main.py` lifespan reaps every orphan (a restart kills *all* hunt coroutines); (2) **Cancel fallback** — the cancel endpoint checks `activity_store.is_active(task_id)`; if the hunt task is already gone it reaps that `hunt-{id}`'s orphaned card directly instead of no-opping; (3) the hunt's own `finally` calls the same helper. External torrent/usenet cards are preserved (the scheduler poll resumes them across restarts), and the poller no longer **resurrects** a card the user deleted (`external_hunt._ingest` guard).

### Approve / Approve-all move in the background (not inline)
The file move (`check_dir` → `download_dir`) was previously done **synchronously inside the request**, holding the response until every file finished. On Unraid those dirs are usually on **different filesystems**, so `shutil.move` is a full copy+delete — multi-hundred-MB `.rvz`/`.chd` files froze the page (and blocked the event loop) with zero feedback. The user-visible symptom: "Approve all does nothing."

Now both `POST /downloads/{id}/approve` and `POST /downloads/approve-all`:
1. Flip the row(s) to `DownloadStatus.moving`, commit, and return immediately (single approve returns the "Moving…" card; approve-all re-renders the page with all cards in the moving state).
2. Kick a `BackgroundTask` (`_approve_move` / `_approve_all_move`) that registers an **activity-tray entry** — an individual task (`approve-{id}`) or a progress batch (`approve-all`, "Moving N approved file(s)…") — and calls `_do_approve_move` per file. `_do_approve_move` uses a **fresh session** and offloads the blocking `shutil.move` via `run_in_executor` so the loop isn't held, then creates the LibraryEntry, marks the Wanted verified, and deletes the row (commit per file). On failure it reverts the row to `pending_approval` with an `error_message` so the user can retry.
3. The `moving` card polls `/downloads/{id}/status` every 2s; when the row is gone that endpoint returns **`""`** (not "Download not found") so the card removes itself. The `/api/changes` `downloads` token also moves (pending_approval count drops, then total drops) so the live morph drains cards even with the per-item poll off.

`moving` items render in the **Pending Approval** section (grouped via `_APPROVAL_STATUSES`, not the Active list), and the **Approve all** button is gated on there being at least one still-`pending_approval` item (`selectattr` in the template), so it hides once everything is moving. `moving` is deliberately **NOT** in `activity.py`'s `_ACTIVE_STATUSES` — the activity batch/individual task already represents the work in the tray; adding it would double-count each row.

### Automatic pipeline (`_run_download` in `downloads.py`)
1. File saved to `check_dir` or `download_dir`
2. Status → `hashing`: RAHasher binary first, falls back to Python MD5
3. Status → `verifying` (only if `ra_username` + `ra_api_key` configured)
4. Status → `pending_approval` or `completed`

### Pending approval card UI
- Truncated hash value (or "Not hashed" if missing)
- "RA verified" link to `https://retroachievements.org/game/{id}` if matched, else "Not in RA database"
- **Hash button**: visible only when `file_hash is None` → `POST /downloads/{id}/hash`
- **Check RA button**: visible when `file_hash` exists + `not hash_verified` + `ra_configured` → `POST /downloads/{id}/verify-ra`
- Approve / Reject buttons

### Manual hash endpoint (`POST /downloads/{id}/hash`)
Sets status → `hashing`, kicks `_run_hash()` background task. Task stores hash, clears `hash_verified`, returns to `pending_approval`.

### Manual RA verify endpoint (`POST /downloads/{id}/verify-ra`)
Sets status → `verifying`, kicks `_run_verify_ra()`. Task calls `lookup_hash()`, sets `hash_verified` + `ra_game_id` on match, returns to `pending_approval`. Returns yellow warning if RA creds missing.

---

## Non-RA wanted games (`wanted.py`, `games.py`)

- **`GET /catalog/search?q=&system=`** (`games.py`, async, no DB, no RA creds) → `services/game_catalog.search_games` (Wikidata) → `partials/catalog_results.html`: one **+ Add to Wanted** form per result (no `ra_game_id`) plus an always-present **Add manually** row (the typed title); a catalog error is shown but never hides the manual row (and is logged as `applog.warning`, category `search`, naming the exception type when its text is empty; a Wikidata rate-limit pause logs once as a warning, then verbose). Reads the optional `catalog_contact` setting (Settings → Game catalog) in a short session for the User-Agent. Requires a console and ≥2 characters (`game_catalog.MIN_QUERY_LEN`).
- **`POST /wanted/add`** — `ra_game_id` is now an optional string Form; blank/0 → `_add_non_ra`: title whitespace-collapsed (≤200), console must be a catalog or custom console, refuses a title already owned on that console, dedups via `repository.wanted_non_ra` (+ `IntegrityError` on the partial unique index for a race). Cover fetch runs with `ra_game_id=None` → `covers/wanted_{id}.png`.
- Wanted page passes `non_ra_systems = consoles.non_ra_picker(session)` (no-RA platforms, RA platforms). The source panel skips the RA hash fetch for a non-RA game; `wanted_source_section.html` sends `ra_game_id=0` (not `None`, which 422'd `browse_files`).
- **Re-hunt keeps `unverified` attempts** (both `auto-hunt` retry and `DELETE /{id}/attempts` keep `verified` + `unverified`), so after rejecting a wrong non-RA find the next hunt tries a different file.
- `POST /collection/library/{id}/to-wanted` now accepts an entry with no RA id when its system is RA-unsupported (re-hunts as a non-RA wanted).

## Cover Refresh Endpoints

- `POST /wanted/{id}/refresh-cover` (`wanted.py`) — deletes file, clears `WantedGame.cover_path`, re-queues fetch
- `POST /library/{id}/refresh-cover` (`collection.py`) — same for `LibraryEntry`
- Response replaces the button with disabled "Fetching…"; card-states overlay shows progress
- Button only renders when `covers_enabled` is True (at least one source configured)

---

## Router Gotchas

### `ra_configured` template context
All endpoints rendering `download_item.html` must pass `ra_configured = bool(ra_username and ra_api_key)`. Missing it silently hides the "Check RA" button.

### `_ACTIVE_STATUSES` in `activity.py` router
Must include `DownloadStatus.verifying` so the sidebar tray shows RA-lookup progress. If a new in-progress `DownloadStatus` is added, add it here too.

### Collection `no_ra` filter
`status == "no_ra"` is a special filter condition handled separately from the four real statuses. Backend checks: `file_hash` is set AND `ra_matched` is False AND **not unsupported**. Not a DB column value.

### Collection `duplicate` filter + tag
`status == "duplicate"` filters to entries whose `LibraryEntry.duplicate_of` is set —
redundant copies (same content by hash, or same title+system — `ra_game_id` is NOT used, since RA files many distinct ROMs under one id). Computed by
`services/duplicates.py::recompute_duplicates` (full rebuild; LOCAL, no RA calls), which
is auto-run after `bulk_scan`/`_do_rehash`/`_do_verify`/scheduler `run_scan`, and on demand
via **`POST /collection/recompute-duplicates`** (the "Find duplicates" button). The fix that
made archive-wrapped discs hashable (`rahasher` unwrap) is what lets a `.7z`/`.zip` copy match
its `.cue` sibling's hash and get tagged. `.bin`/`.img` tracks and different discs are never
tagged (subsets — deleting a track would break its `.cue`). Card view shows a purple
`⧉ Duplicate` badge; `/api/status.db.duplicates` carries the count.

### Collection `has_save` filter + save detection (read-only)
`status == "has_save"` filters to entries with `LibraryEntry.save_count > 0`. Saves are matched to ROMs by filename stem in `services/saves.py::scan_saves`, run after scan/folder-scan and via **`POST /collection/scan-saves`** (the "Scan saves" button). A 💾 **Save** badge shows on cards, a header count ("N with save"), and the card detail slide-over lists the actual save filenames + kind (battery/state). **There is deliberately NO save edit/delete UI or endpoint — saves are read-only.** The delete-file action (`_delete_rom_file`) only removes ROM/disc-track extensions, never `.srm`/`.sav`/`.state`/etc.

### Collection `unsupported` filter (platforms RA can't verify)
`status == "unsupported"` is another computed filter: the entry's `system` is in `ra_client.RA_UNSUPPORTED_SYSTEMS` (the console catalog's `ra=False` entries — e.g. `Nintendo 3DS`, Switch, Vita — plus `Archipelago`; RA has no console for them, so they can NEVER hash-match). These are **excluded from the `no_ra` count/filter** (so they stop looking like failures) and get a slate `⊘ No RA platform` badge + an "Unsupported" filter chip + a count in the header bar. Every verify path skips them so RA is never called for an unverifiable platform: the resumable verify (`library_pending_ra_check(exclude_systems=...)`), `bulk_verify` (SQL `system.not_in(...)`), and the single `/library/{id}/verify-ra` (early return). Curated, not derived from `SYSTEMS` — misnamed-but-supported folders like `tg16`/`mega-duck-slash-cougar-boy` do verify, so a "not in SYSTEMS" heuristic would wrongly hide real matches.

### ROM scan is recursive
All three scan paths (`bulk_scan`, `/library/scan`, `run_scan` in scheduler) use `subdir.rglob('*')` to find ROMs nested inside system subfolders (e.g. `NES/No-Intro/game.nes`). System name is always the top-level folder under `download_dir`.

### Disc tracks are not separate ROMs (`is_disc_track` in `library.py`)
A disc rip is one logical game: a `.cue`/`.gdi` (the canonical, hashable entry) plus one or more `.bin`/`.img` tracks (incl. audio). `is_disc_track(f, cue_cache)` returns True for a `.bin`/`.img` that has a sibling cuesheet, and **all three scan paths skip those** — otherwise each track imports as its own entry and clutters no_ra (they can never RA-hash-match). This surfaces when a disc is **unzipped** (e.g. for an Android handheld) so the recursive walk hits each track file. `bulk_scan` additionally **deletes already-imported track artifacts** (unmatched `.bin`/`.img` with a sibling `.cue`, file still on disk) and reports "N disc-track artifacts removed". The `cue_cache` dict memoises the per-folder cuesheet check so big folders aren't globbed once per file.

### Award / subset filters (Mastered / Beaten / Subset avail.)
Three more computed filters (LOCAL, no RA): `has_mastered` (`LibraryEntry.ra_award == "mastered"` — hardcore 100%), `beaten` (ra_award in beaten/beaten-softcore/completed, NOT mastered), `subset_available` (a `subset_info` subset still unmastered). Cards show **🏅 Mastered** (gold; supersedes) / **✅ Completed** / **🏆 Beaten** + subset markers (**⊂ Subset** copy, **⊕ N subset** available). `ra_award` comes from `mastery.sync_library_awards`; `subset_info` from `subsets.recompute_subset_flags`. Two buttons: **Detect subsets** (`POST /collection/sync-subsets` → RA-backed `refresh_subset_cache` as a background task) and **Sync awards** (`POST /collection/sync-awards` → LOCAL re-derive). Header/counts carry `mastered`/`beaten`/`subset_available`; `/api/status.db` + `/api/status.subsets` mirror them.

### Consoles (Settings → Consoles)
`POST /settings/consoles` (Form `consoles` list) saves `enabled_consoles` (unknown names dropped) → `#console-feedback` snippet. `POST /settings/consoles/custom` (Form `name`, whitespace-collapsed, ≤80 chars) adds a custom console and enables it — a case-insensitive match to a catalog/custom name just enables that one; `POST /settings/consoles/custom/remove` drops it (files filed under it are untouched). Both return `HX-Refresh`. The settings page's folder dropdowns use `consoles.picker_names` + `_automap_folder(folder, enabled)`; Search/Wanted/Goals console selects use `consoles.ra_picker(session)`. `_build_folder_rows` (legacy table) HTML-escapes option values since custom names are user text.

### Multiple directories — directory filter, cross-dir-dup filter, move endpoints
The collection combines every `LibraryRoot` (see `services/CLAUDE.md` → *Library roots*).
`_build_collection` joins each item to its root → `root_label` (a `⌂` badge on cards/rows, shown only
when >1 root) and computes `cross_dir_dup` (a duplicate group spanning >1 directory → a fuchsia ⧉ badge).
Filters: **`?root=<id>`** (a `#col-root` `<select>`, threaded through every nav link + `hx-include` like
`#col-system`; a hidden `#col-root` input stands in when there's a single root) and **`status=cross_dir_dup`**
(a computed filter, like `duplicate`). Counts add `cross_dir_dup`. **Move endpoints** (`collection.py`):
- **`POST /collection/library/{id}/move`** (Form `dest_root_id`) — single move via `_relocate`. **No
  `Depends(get_session)`** (opens its own sessions, so the pool isn't held across the file copy);
  returns `HX-Refresh: true` on success or an inline error (read-only source/dest, name conflict, same-dir).
- **`POST /collection/bulk/move`** (Form `library_ids`, `dest_root_id`) — background `_bulk_move`
  (activity batch `move-batch`, per-file fresh session); selection-bar **Move to →** dropdown + the
  detail panel's per-entry **Move to** control post here. `_relocate` reuses the `.cue`/`.gdi` sibling
  logic and re-runs `recompute_duplicates`. **Settings** manages directories:
  `POST /settings/roots/{add,/{id}/remove,/{id}/primary,/{id}/readonly,/{id}/mapping}` (the
  *Library Directories* section; per-directory folder→console mapping saves to `LibraryRoot.folder_map`).

### Collection `bad_chd` filter (CHD codec)
`status == "bad_chd"` filters to entries whose `LibraryEntry.chd_codec in ("cdzs","zstd")` — CHDs on
the Zstandard codec that RetroArch can't hash for achievements. Computed from the column stamped by
`services/chd_format.run_chd_check` (the opt-in **CHD format check** scheduler `chdcheck` task / its
Run-now button; convert when `chdman` is present, else flag-only). Surfaces as a `⚠ CHD codec` rose
badge (card + list), a `CHD codec` filter chip, a header count, and `/api/status.chd`
(`{enabled, chdman_available, checked_chd, bad, last_run}`). See `app/services/CLAUDE.md` → *CHD format check*.

### Sorting
`collection_page` takes a `sort` param (default `added_desc`), applied to the filtered list before pagination via `_SORT_KEYS`: `added_desc/asc`, `size_desc/asc` (from `LibraryEntry.file_size`), `progress_desc` / `achievements_desc` / `points_desc` (from the RA mirror — `pct_complete` / `max_possible` / earned points summed per game, joined in `_build_collection`), `title_asc`, `system_asc`. A `#col-sort` select sits with the other filter controls; every nav link threads `&sort`.

**Sort/System/Per-page must preserve the active status filter.** Those `<select>`s carry the current filter to the server via `hx-include="…,#col-status,…"`, and `hx-include` only reads a **value** from a form field. The status filter is a row of `<a>` pills (no value), so there's a **hidden `<input id="col-status" name="status" value="{{ selected_status }}">`** carrying it — without it, changing the sort (or system/per-page) dropped the filter (the reported "Duplicate filter + sort by size clears the filter" bug). The pills must NOT reuse `id="col-status"` (it has to be unique to the hidden input); they navigate via their own href which already threads `&status&sort&…`. **`file_size` is populated on scan (`bulk_scan` stats every present entry) + rehash + download-approval** (`create_library_entry_from_download` stats the file) — a library that predates migration 0018 has `file_size = 0` until a scan/rehash, so the size sort ties everything at 0 (looks unsorted); **run "Scan folder" once** to backfill existing entries. The detail slide-over also shows a **Size** row (FILE section) and each duplicate copy's size (Same content), via the same `fsize` formatter as the cards.

### Delete also clears Wanted (when no copy remains)
Deleting a library entry (single `delete_library_entry` and `bulk_delete`) now also removes its matching **WantedGame** via `_purge_orphaned_wanted` — but ONLY if no remaining `LibraryEntry` still satisfies that wanted (mirrors `_build_collection`'s match: by `ra_game_id`, else title+system). So a duplicate or subset copy that's still on disk keeps the Wanted record alive; it's cleared only once every owned copy is gone. This stops a deleted game from lingering in the collection as a "Wanted" card. `→ Wanted` remains the explicit keep-hunting path.

### Multi-select + page size
Per-card/row checkboxes (`.sel-check[data-lib-id]`) + a **selection bar** (small inline JS keeps a `Set`; **Select all (filtered)** uses server-injected `window.allFilteredLibIds`, which now lifts the old 500 cap to 5000). Selection bar runs **Hash / Fetch covers / Verify / Delete** on the selection. `per_page` (50/100/250/500/1000) is a filter control threaded through every link. **Bulk endpoints read `library_ids` (+ `delete_file`/`include_matched`/`unhashed_only`/`unmatched_only`) from the request BODY via `Form`** (HTMX `hx-vals`), NOT the query string — that's why the dropdown buttons use `hx-vals` and why the selection toolbar can send 1000+ ids. **`POST /collection/bulk/delete`** (Form `library_ids`,`delete_file`) reuses `_delete_rom_file` (honours read-only locks → counts skipped; deletes `.cue`/`.gdi` tracks; never touches saves), then `recompute_duplicates`, and returns `HX-Refresh: true`.

### Bulk actions: scope model
Collection bulk actions (Hashes, Verify) are dropdowns scoped two ways: **Filtered view** (passes `library_ids` = the current filtered set, in the request body via `hx-vals`) and **Entire library** (no `library_ids`). **Verify** (`/collection/bulk/verify`) additionally **skips already-RA-matched ROMs by default** (`include_matched=false`) so it doesn't re-hammer RA for verified games; `include_matched=true` re-verifies them. It also excludes `RA_UNSUPPORTED_SYSTEMS` (SQL `not_in`) so RA is never called for unverifiable platforms. `_do_verify` stops early on a 429 (`SourceRateLimitError`) instead of hammering — the rest is left to retry or the scheduled resumable re-verify. **Commit discipline:** it opens a FRESH session per entry and commits each result immediately (never holds a session across the `lookup_hash` await) — so `no_ra` drops live, cards clear as they go, and a mid-batch restart loses at most the in-flight entry instead of the whole batch. It stamps `ra_checked_at` per entry so the resumable nightly pass won't re-check them until stale.

### Scan = sync (Collection `bulk_scan`)
The Collection "Scan folder" button is a 3-way sync. It reports scope: *"Scanned N files across M folders — X imported, Y marked missing, Z restored."*
- **Import** new ROM files on disk.
- **Flag missing** (soft, `LibraryEntry.missing` / `missing_at`, migration 0012) entries whose file left disk — NOT deleted. Safety guard: if >half the present library (and >5) is missing, assume an unmounted drive and **skip flagging**, logging a warning.
- **Resurrect** a missing entry automatically if its file reappears (`missing` cleared).

Missing entries show in the collection with a `⊘ Missing` badge + a `missing` filter, and two actions: **Delete** (`POST /collection/library/{id}/delete`) and **→ Wanted** (`POST /collection/library/{id}/to-wanted`, creates/resets the wanted game to `hunting` and removes the entry; requires an `ra_game_id`). Scan is metadata only — no hashing/verifying (scheduler Hash/RA-verify tasks). `/library/scan` and scheduler `run_scan` don't flag missing yet — only `bulk_scan`.

### Deleting library entries (entry vs entry + file)
`POST /collection/library/{id}/delete` removes the DB entry. With **`?delete_file=true`** it also deletes the ROM **file** from disk (and, for a `.cue`/`.gdi`, its same-stem `.bin`/`.img`/`.iso`/`.sub` tracks via `_delete_rom_file`) — **refused** (entry kept, reason returned) if the file's root (`download_dir`/`check_dir`) is locked read-only. On success it returns an empty body with **`HX-Refresh: true`** (grid + counts update, slide-over resets) and re-runs `recompute_duplicates` (a group may collapse / re-elect its canonical). Surfaced two ways: the **list view** Actions column (Remove / Delete file), and the **card detail slide-over** (`/library/{id}/detail`), which also renders the full **duplicate group** — every copy that shares this entry's canonical, listed **neutrally** (no "Kept" / "dup" labels — the user picks which to remove). Because the group keys on **hash OR title+system**, a group can mix truly byte-identical copies with same-title-but-different-dump copies (e.g. Dragon Quest MSX1 #16399 vs MSX2 #16400). The panel labels each non-current member **`identical copy`** (hash == this entry's) vs **`different dump`** (hash differs — also shows that member's `RA #id` link), and `library_detail` passes a **`mixed_dump`** flag so the header reads "Duplicate group — ⚠ some are different dumps" instead of "Same content" whenever any member's hash differs. The card badge appears on **every** group member (canonical included): `_build_collection` sets `item.duplicate = (id in in_dup_group)` where `in_dup_group` is the union of canonical ids that have dependents and entries with `duplicate_of` set. Errors render into the panel's `#dz-feedback`.

### Archive support (.zip/.7z)
Both in `ROM_EXTENSIONS`, scanned like any ROM. Hashing extracts to temp dir, hashes the ROM-like file inside (prefers a member matching the expected name, else largest — see `prefer_name` in `hasher.py`), cleans up — archive stays on disk. RAHasher handles zips natively; Python fallback uses `_hash_from_archive` in `hasher.py`. `_rom_title()` in `library.py` strips inner extension: `game.nes.zip` → title `game`.

### Source errors are surfaced, not swallowed (Phase 4)
Search endpoints (`games.search`, `api.api_search`) query each enabled source in its own try/except: one source's 403/429/dead-mirror failure is logged + shown in the results partial, but never aborts the others or hides as "no results". Sources raise the typed errors in `app/services/sources/errors.py`.

---

## Browser-extension endpoints (`api.py`)

The `rom-finder-extension/` Chrome extension (floating panel on `retroachievements.org/game/*`) talks to these JSON endpoints, proxied through its background service worker (so HTTPS RA pages can reach the HTTP app):

- **`POST /api/wanted`** (`WantedAddRequest{ra_game_id, game_title, system, system_id, hunt}`) — adds to Wanted; returns `{status: "added"|"exists", id, game_title, hunting}`. System is resolved server-side via `canonical_system(system, system_id)` (the RA console id wins), so a wrong/empty scraped name is fixed at the source. **`hunt: true`** (the extension panel's "Hunt immediately after adding" checkbox) backgrounds `hunter.auto_hunt(id)` right after adding — also honoured on the `exists` path (unless already verified or a hunt is already running). **Cover gotcha:** the cover BackgroundTask is `_fetch_cover(game.id, ra_game_id, game.game_title, system)` — pass the **title + canonical system**, never the RA creds. Passing `username` as `game_title` made title-based cover sources (SteamGridDB) fetch one identical image for *every* extension-added game (regression fixed; `tests/test_api_extension.py` guards it).
- **`GET /api/game-status?ra_game_id=N`** → `{ra_game_id, wanted: bool, wanted_status, owned: bool}`. The panel calls this on load to advise before you click Add (badges the floating icon, disables/relabels the button). `owned` = a `LibraryEntry` matched to that id exists — RA files many ROMs under one id and an unverified dump has no `ra_game_id`, so it's the "verified copy on hand" signal, not raw file presence.
- **`GET /api/search?q=&system=`** — runs enabled sources (same relevance rules as the hunt); one source's failure is logged, not fatal.
- **`POST /api/goal`** (`GoalAddRequest{ra_game_id, game_title, system, system_id, objective, achievement_id, achievement_title, event_name, category, deadline}`) — creates a `Goal` from the extension. `category` (optional) assigns the goal to a sub-category within the event (both content.js's game-goal widget and achievement.js post it). `objective` ∈ `master|beaten|achievement`; **`achievement` requires `achievement_id`** and auto-completes on a HARDCORE unlock. System resolved via `canonical_system`, title via `clean_title`, `deadline` parsed `YYYY-MM-DD` (""→None). De-dups on (`ra_game_id`,`objective`,`achievement_id`) → `{status:"exists"}`; else `{status:"added", id, objective}`. For an **achievement** goal it backgrounds `goals._enrich_achievement_goal` (RA `API_GetGameExtended` → canonical title + description + **badge image** stored as an absolute `cover_path`); for master/beat it reuses `covers/{ra_game_id}.png` or backgrounds `goals._fetch_cover_goal`. The achievement-page content script (`rom-finder-extension/achievement.js`, match `/achievement/*`) posts here (objective=achievement). A game page posts a **game-level** goal here too: `content.js`'s own **🎯 Set Goal** floating button (`buildGameGoalWidget`, game pages only — gated `!onAchPage` so it never double-stacks with achievement.js) opens a mini panel (Beat/Master + event datalist + deadline) → `objective=beaten|master`. It is **NOT** inside the ROM Finder panel — the in-panel goal row was removed once goal-setting became its own stacked button (manifest 1.8.4). So both page types show **🎯 Set Goal** (bottom:68px) stacked above **🎮 ROM Finder** (bottom:20px).
- **`GET /api/goal-status?ra_game_id=N[&achievement_id=M]`** → `{goal, completed, objective}`. With `achievement_id` it checks that specific achievement goal; without it, a game-level (master/beat) goal for the game. The extension calls it on load to relabel the button.
- **`GET /api/events`** → `{events: [...]}` distinct non-empty `Goal.event_name`s. Powers the extension's event datalist so an achievement goal lands in the SAME event group as the game's master/beat goals (near-miss typos otherwise split a group).
- **`POST /api/import-event`** (`EventImportRequest{ra_game_id|event_ref, event_name, deadline, include_completed}`) — JSON twin of `POST /goals/import-event` for the extension's **event-page panel** (`rom-finder-extension/event.js`, match `/event/*`). Reuses `events.sync_event` (one `API_GetGameExtended` call; records an auto-sync `GoalEvent`); returns `{status, created, skipped_*, event}`. `ra_game_id` (on an `/event/` page) or a pasted `event_ref` URL/id.
- **`GET /ra/events/search?q=`** (`games.py`, HTMX) — search RA events by NAME (`RAClient.search_events` → `get_game_list(101)` Events console + title filter) → `partials/ra_event_results.html`; each result's button calls `prepImportEvent(id,title)` to fill the Goals page's Import-event form. Lets you find an event without pasting a URL/id.

**The widget's `RA_SYSTEMS` map (content.js) must mirror `ra_client.SYSTEMS` ids** — GameCube=16, Wii=19, Wii U=20 (NOT 80/20). A wrong id shows "Unknown system" in the panel even though the server still stores the right console (it resolves from `system_id`). Bump `manifest.json` `version` when `content.js` changes — it's a separately-loaded client, reloaded in `chrome://extensions`, not deployed with the app.

**Achievement-page stacking (1.8.3):** `content.js` now injects on **`/achievement/*`** too (manifest match + `background.js` re-inject, delayed 500ms so RA's breadcrumb renders first), deriving the **parent game** from the page's `/game/` link (`scrapeGameLink`; `getGameTitle` prefers that link's text since the `<h1>` is the achievement). So an achievement page shows the **🎮 ROM Finder** game panel (wanted/search) at `bottom:20px` with `achievement.js`'s **🎯 Set Goal** button stacked above it at `bottom:68px` (panel id `rf-ach-panel-root` vs `rf-panel-root` — no collision). `content.js`'s own game-goal Set Goal button is gated `!onAchPage`, so it doesn't double-stack here.

**Subset pages (content.js `isSubsetContext`/`stripSubsetTag`/`updateSubsetUI`)** — the panel detects an achievement subset (URL `?set=NNNN`, or a `[Subset …]` title) and treats it as its **base game**: the URL game id IS the base id for multiset subsets, so the existing `game-status?ra_game_id={gameId}` check already answers "do we own the base game" (relabelled "Base game owned"/"in Wanted"). Add-to-Wanted and the source search send the **sanitized base name** (`effectiveTitle()` = `stripSubsetTag(title)`), and a purple advisory warns that patch-required subsets must be patched by the user (RA's "Download Compatibility Patch"). We intentionally do NOT try to resolve which specific subsets a ROM unlocks — V1 has no per-set hash data; that's the V2 roadmap item in the root CLAUDE.md. The server's `api_add_wanted` `clean_title` keeps any `[Subset]` tag (for old-style separate-game subsets that legitimately carry it); the extension is what strips it for multiset pages.

## Goals (`goals.py`)

### Sub-categories, failed status & custom card art
- **Sub-categories** (`GoalCategory`): `POST /goals/category` (create/upsert: `event_name`,`name`,`deadline`,`notes`,`ra_game_id`,`system`), `POST /goals/category/edit` (`event_name`,`old_name`,`name`,`deadline`,`notes`,`ra_game_id`,`system` — rename re-points its goals; clearing `ra_game_id` detaches the game), `POST /goals/category/delete` (goals revert to uncategorized). All return `HX-Refresh`. `_build_group` splits each event into **sub-sections** (one per category + an uncategorized section) ordered by **closest due date** (a category by its date, the uncategorized section by its earliest game). Each category is collapsible (click the name or chevron; state in `localStorage`). `notes` renders below the header via **`_render_notes`** — a tiny SAFE markdown (escape → `**bold**`/`*italic*`/`` `code` ``/`[label](http…)`/newlines), empty = no element.
- **Game-backed sub-category** (`ra_game_id`): a category can be attached to an RA game **by id or manual search**. The add/edit form embeds a compact RA game picker (`cat_game_search` macro → `GET /ra/search?mode=category` → `partials/ra_game_results.html` "Use →" button → `selectCategoryGame(btn,…)` fills the *closest form*'s `name`/`ra_game_id`/`system`). On submit, `create_category`/`edit_category` store the id+console and background **`_enrich_category`** (NOT in the request — sync route): it resolves the title (only when none was typed, via `RAClient.get_game_info` → re-points goals from the `Game #id` placeholder), console, and box art (reuse `covers/{ra_game_id}.png` on disk, else fetch via the shared `_fetch_game_cover_file`). The header then renders the box-art thumbnail + console·↗ link to RA. Detaching (empty id) clears `cover_path`/`system`.
- **Per-event category datalist** (`_category_names_for_event`): a goal card's `category` field (edit + copy forms) suggests **only its own event's** sub-categories via a per-card `<datalist id="category-names-{goal.id}">` (built from `event_categories`, threaded into the card both on the page — via the `{% with %}` include — and on single re-render in `_card_ctx`). Replaces the old global `#category-names` datalist that mixed every event's categories.
- **Failed**: `POST /goals/{id}/fail` sets `GoalStatus.failed` (manual; `evaluate_goals` only touches `active`, so it never auto-fails or un-fails). Failed goals are **hidden** unless `?show_failed=1` (a toolbar toggle), render a red ✗ overlay, and are EXCLUDED from the event tally (`_build_group` tallies `live` = non-failed). `reopen` un-fails. Default page **`sort=due`** so games + categories order by closest due date.
- **Custom art**: `POST /goals/{id}/edit` also takes `category`/`display_text`/`icon`/`icon_color` (icon validated against `goals.GOAL_ICONS` — a curated tintable glyph set). `POST /goals/{id}/image` (multipart `image`) saves `covers/goal_{id}.{ext}` → `Goal.custom_image` (refused if `covers_dir_readonly`); `POST /goals/{id}/image/clear` removes it. Card-art priority: `custom_image` > `display_text`+`icon` > cover/badge > letter.
- **Copy** (clone, not move): `POST /goals/{id}/copy` (Form `event_name`,`category`) inserts a NEW `Goal` cloning the source's tracking + art fields (`_COPY_FIELDS`) into the target event/sub-category, **leaving the original in place** — so the same objective can live in several events/categories. The copy starts `status=active`/`auto=False`/`completed_at=None` (auto-tracked master/beat/achievement copies self-heal to completed on the next `evaluate_goals` pass; a copied *custom* goal is a fresh to-do). De-dups against an identical goal already in the **target** group (same objective + ra_game_id + achievement_id + custom_text + display_text — NULL id/ach render as IS NULL so custom goals match on text), so copying onto its own group no-ops. Any uploaded `custom_image` is copied to the clone's own `goal_{newid}.{ext}` (so editing/clearing the source's image can't break the copy). Returns `HX-Refresh` so the new card lands in its group. Card button: **⧉ Copy** (toggles an inline event+category form), beside **✎ Edit**.

`/goals` tracks per-game event objectives (master/beat/custom) with deadlines. Routes:
`GET ""` (list), `POST /add` (RA-linked), `POST /add-custom`, `POST /{id}/complete`,
`POST /{id}/reopen`, `POST /{id}/fail`, `POST /{id}/edit`, `POST /{id}/copy`, `POST /{id}/image[/clear]`,
`POST /category[/edit,/delete]`, `DELETE /{id}`. All sync (`Depends(get_session)`) —
**no async-network route here**: attaching an RA game reuses the existing async `GET /ra/search`
(`games.py`) with a new **`mode="goal"`** branch in `partials/ra_game_results.html` (a "Select →"
button that JS-fills the goals add-form's hidden `ra_game_id`/`game_title`/`system`), so the
session-across-await pitfall is sidestepped. The list page calls `goals.evaluate_goals(session)`
before rendering (LOCAL), groups goals by `event_name` ("" = "No event", rendered last) with a
"N of M done" tally, and joins each goal live to its `RAGameProgress` row for the progress bar/
award badge. `_fetch_cover_goal` (mirrors `wanted._fetch_cover`) fetches a cover into the shared
`covers/{ra_game_id}.png`; `/add` reuses an existing file on disk and only backgrounds a fetch
when absent. Edit/complete/reopen return the re-rendered `partials/goal_card.html`; delete returns
`""` (delete-swap). **All auto-tracked objectives are hardcore-only** (see `services/CLAUDE.md` →
goals.py). **`achievement` goals** (objective targeting one RA achievement) are added two ways: the
extension's `POST /api/goal`, OR the page itself — clicking a search result's **achievement count**
(goal mode) hx-loads `GET /ra/games/{id}/achievements` (`games.py`, async, reads-creds-then-awaits
→ `RAClient.get_achievements` → `partials/ra_achievements.html`); a 🎯 button calls
`selectGoalAchievement(...)` which fills the add-form's hidden `achievement_id`/`achievement_title`,
so `POST /goals/add` (with an `achievement_id`) creates an `achievement` goal and backgrounds
`_enrich_achievement_goal` (badge + description). The card renders achievement goals with a 🎯 badge,
the achievement title + description, the badge image as cover, and skips the game-level progress bar.

**Import a whole event** — `POST /goals/import-event` (Form: `event_ref` URL/id, `event_name`,
`deadline`, `include_completed`) bulk-imports every achievement of an RA event/game hub in ONE
`API_GetGameExtended` call (`services/events.sync_event`; async, no `Depends(get_session)`), skipping
placeholder tiles and (optionally) already-earned ones, and records a `GoalEvent(auto_sync=True)`.
The achievement-list panel's **⇊ Import all as event** button bridges to this (`prepImportEvent` fills
the Import-event tab). **Custom events**: `POST /goals/event` (Form: `name`, `url`, `deadline`) upserts a
`GoalEvent` with a navigation link + optional deadline (no RA). **`POST /goals/event/edit`** (Form `name`,
`url`, `deadline`) updates an existing event's link + deadline (empty clears) **without touching its goals
or `auto_sync`** — works for custom AND RA events, creating the `GoalEvent` if the group existed only via
`goal.event_name`; returns `HX-Refresh`. Backs the header **✎ Edit** inline form. **`POST /goals/refresh-art`**
backgrounds a rate-limited re-pull of badges (one call per distinct game) + box art. The list page groups
by event with a header showing the event link **(rendered as an inline `<img>` when the url is an image —
`_looks_like_image`, surfaced as `group.event_image`)**, the event **deadline** badge (3-state: green done /
red overdue / amber upcoming), an ⟳ auto-sync badge, a done/total progress bar, and the achievement/points
tally; all of an event's cards render in **one flowing grid sorted achievements-first, full-games-last** (`_build_group` stable-sorts by objective — no per-game·console column subdivision; the game·console is on each card). **Add-as-goal from search:** the RA game-search
results partial (`ra_game_results.html`, `mode='add'`) now offers a **🎯 Goal** action (Beat/Master select →
`POST /goals/add`) beside **+ Add to Wanted**, so a discovered game can be tracked as a goal, not only hunted. Nightly growth is the scheduler `eventsync`
task (`POST /scheduler/run/eventsync` to run now). Goal `points` (migration 0021) and `achievement_desc`
(0020) are the new columns. `/api/events` lists distinct event names for the datalists.

The list page (`GET ""`) takes `show_completed` (default `1`), `show_past` (default `0` — overdue+incomplete hidden), and `sort` (`event|due|added|title`) query params; it filters/sorts server-side and surfaces hidden counts. **`POST /goals/event/delete`** (Form `name`) deletes a whole event (all its goals + the `GoalEvent`) and returns `HX-Refresh`.

## Agent-Observable Diagnostics (`api.py`)

These JSON endpoints let any agent confirm the running app's state over HTTP — no browser, no Docker socket, no human checking the site. They are the agent-facing twins of the UI; the verifier agents (`deploy-verifier`, `prod-health-monitor`) consume them instead of scraping HTML.

- **`GET /api/status`** → `{version, rahasher:{available,path,bin}, db:{library_total, library_ra_matched, no_ra, library_unhashed, wanted_*, downloads_*}, scheduler:{scan,hash,autodiscover → {enabled,time,last_run}}, verify:{in_progress,paused_until,last_run}, dashboard:{achievements,games,last_sync}, goals:{total,active,completed,overdue,custom,achievement}, sources[], extensions[], recent_errors:{window_hours,count,latest[]}}`. `version` is `APP_VERSION` (the deployed git SHA). `dashboard` reports the RA mirror's local counts + last manual sync. `chd` (`{enabled, chdman_available, checked_chd, bad, last_run}`) reports the CHD format check's opt-in state + how many owned CHDs are on the RA-incompatible Zstandard codec. `romm` (`{enabled, configured, url, pending_folders, last_request, last_result, last_error}`) reports the RomM scan hook (`services/romm.py`; `last_result` is `ok`/`error`, the token is never included). `automation` (`{window_start, window_end, configured, allowed, now, next_open, next_close}`; times are local server time, `next_*` are `null` when no window is set) reports the automation window (`services/automation_window.py`) — `allowed: false` means scheduled work is waiting for `next_open`. `directories` is a list of the registered `LibraryRoot`s (`{id, label, path, primary, readonly, rom_count}`). Each section is independently `try`-guarded — a failing section returns `{"error": "..."}` instead of blanking the whole report.
- **`GET /api/logs?level=&category=&since=&limit=`** → JSON array of `AppLog` rows (newest first; `limit` 1–1000, `since` is ISO-8601 UTC).
- **`GET /api/changes`** → `{scope: "<fingerprint>"}` for `library, wanted, goals, downloads, hunts, logs, scheduler, dashboard`. The **`goals`** scope is `count:completed:cover_len_sum:max(updated_at):event_total:event_touch:cat_total:cat_cover_len:cat_touch` (add/complete/reopen/edit/auto-complete bump `updated_at`; a background cover write only sets `cover_path`, hence the length sum — same reasoning as `wanted`; the `GoalCategory` tail makes a background game-enrichment landing on a sub-category morph the page). The cheap change-signal the `base.html` live-update poller diffs to decide when to morph a page in place (see `templates/CLAUDE.md` → *Live in-place updates*). Each scope is one tiny `COUNT`/`MAX`/`SUM` fingerprint, independently `try`-guarded (`err:<msg>` on failure, never a 500). **`library` is an aggregate** (`count`, hashes, `SUM(cast(ra_matched,int))`, cover-length sum, dups, missing, saves, award/subset length sums, **`SUM(root_id)`** so a move between directories morphs the page, plus `MAX(added_at/hashed_at/ra_checked_at/missing_at)`) because `LibraryEntry` has **no single `updated_at`** — cover/award/subset/dup/move writes bump no timestamp. **`downloads` deliberately EXCLUDES progress** (count + status counts + `MAX(created_at)`, not `updated_at`) so it only moves on structural change; live progress bars stay the job of the per-item `/downloads/{id}/status` poll. **Gotcha:** `SUM` over a Boolean column gets Boolean result-processing (collapses to True/False) — cast bool→`Integer` so the count stays granular (`tests/test_changes_signal.py` guards this).

**Rule:** anything that previously only went to Docker stdout (RAHasher availability in `main.py`, extension-load failures in `extension_loader.py`) must ALSO go through `applog` so it shows up here. Don't add a diagnostic signal that's only visible in stdout.

`recent_errors.window_hours` comes from the `diagnostics_recent_hours` setting (default 24).

---

## RetroAchievements Dashboard (`dashboard.py`)

`/dashboard` pages (Overview, `/timeline`, `/games`, `/insights`, `/reports`) read **only the local mirror** (`ra_dashboard.py` query helpers) — zero RA calls on page load. The single RA-touching action is **`POST /dashboard/refresh`**, which kicks `ra_dashboard.refresh()` as a `BackgroundTask` (progress in the activity tray as `ra-sync`) and returns a feedback snippet; the user reloads when it finishes.

- Filter pages (Timeline, Games) use **plain GET forms** (full re-render) rather than HTMX partial-swaps — that keeps ApexCharts init bulletproof (no re-init-on-swap).
- Charts get their series as `{{ ... | tojson }}` injected into an inline init script per page (ApexCharts loaded globally in `base.html`).
- **Reports**: `GET /dashboard/reports/preview` (hx-get → read-only textarea + Copy/Download) and `GET /dashboard/reports/download` (StreamingResponse `text/markdown`) both call `ra_report.build(...)`. Report types: `recap|lifetime|per_game|custom`.
- Empty-state CTAs render when the mirror is empty or RA creds are missing (`_ra_configured`).
