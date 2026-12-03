# app/templates/ — Template Conventions & Gotchas

## Sidebar Navigation (`base.html`)

Nav order: Collection, Dashboard, Wanted, Goals, Search, Downloads, Settings, Scheduler, Extensions, Logs.

Active-link detection:
- Exact match: `/collection`, `/wanted`, `/goals`, `/search`, `/logs`
- `startsWith`: `/dashboard`, `/settings`, `/scheduler`, `/downloads` (so `/dashboard/timeline` etc. highlight Dashboard)

## Charts (ApexCharts)

`base.html` loads **ApexCharts** via CDN (the only JS charting lib — graphs need it; everything else stays HTMX/minimal-JS). Only the `dashboard/*.html` pages use it. Pattern: server injects chart series as `{{ series | tojson }}` into a per-page inline `<script>` that `new ApexCharts(el, {...}).render()`. Dashboard pages use `theme: {mode:'dark'}` + `grid.borderColor:'#1f2937'` to match the UI. Filter pages re-render fully (plain GET form) so charts re-init cleanly — avoid HTMX-swapping a chart container. Tabs come from the shared `dashboard/_tabs.html` partial (set `active_tab` before `{% include %}`).

## Activity Tray Polling

- `base.html` polls `/activity/tray` every 3s via HTMX → updates sidebar tray
- `collection.html` polls `/activity/card-states` every 2s via JS → shows per-card overlays

## Live in-place updates (idiomorph)

Pages update **in place** as background work changes the DB — no manual refresh, no
"refresh" prompt, and **without losing** scroll, an open detail panel, a multi-select,
or a half-typed input. Mechanism (all in `base.html` `<head>`, so the interval/listeners
register exactly once — a `hx-target="body"` filter nav re-runs body scripts and would
otherwise stack duplicate intervals):

1. A poller hits **`GET /api/changes`** every 4s — a cheap per-scope fingerprint feed
   (see `routers/CLAUDE.md`). It builds a fingerprint from the scopes the current page
   declares and compares to the previous poll (first poll = baseline; re-baselines when
   the page/scope changes).
2. On change it re-fetches **the current URL** (so query-string filters are preserved) and
   morphs the response's `#live-content` into the live `#live-content` via
   **idiomorph** (`hx-ext="morph"`, `swap:'morph:innerHTML'`, CDN `idiomorph-ext`). Morph
   diffs the DOM and only touches what changed — preserving focus, the active input's value,
   scroll, and untouched nodes. Then it dispatches a **`live:updated`** event.
3. The poller **defers** (skips the tick) while a text input/`select` inside `#live-content`
   is focused, so it never interrupts typing/selecting.

**Opt-in per page**: `<main id="live-content">` carries `data-live-scope` /
`data-live-mode` from two overridable Jinja blocks. Each page sets
`{% block live_scope %}…{% endblock %}` (space-separated scope names); empty ⇒ the page is
static (Settings/Extensions). Wired: collection=`library wanted`, downloads=`downloads hunts`,
wanted=`wanted library downloads`, goals=`goals`, logs=`logs`, scheduler=`scheduler`. **Dashboard** pages use
`{% block live_mode %}reload{% endblock %}` (ApexCharts can't survive a morph) so they do an
idle `location.reload()` when the mirror token changes — i.e. right after a manual RA Refresh
completes. The `dashboard` `/api/changes` token is `ach:games:last_sync:last_status`; `last_status`
(stamped with a fresh timestamp on FAILURE too) means a **rate-limited/failed** refresh — which never
advances `last_sync` — STILL moves the token, so the page auto-reloads and renders the overview's
amber **"last sync was rate-limited / didn't finish"** banner (`sync_status` ∈ `rate_limited`/`error`,
passed by `overview_page`). So the Refresh button no longer needs a manual reload (the old feedback
text said "reload when it finishes" — now it auto-updates in ~30s). Escape hatch: `localStorage.liveUpdates = 'off'`. Interval is hardcoded (4s), like
the 3s tray poll — no Settings toggle (no shared Jinja env to thread one in per route).

**`data-live-keep`**: an element carrying this attribute is skipped by the morph (a global
`Idiomorph.defaults.callbacks.beforeNodeMorphed` in `base.html` returns false for it), so it
keeps whatever the user has open. The Wanted page's **Add** and **Import hub** panels use it —
otherwise adding a game changes the `wanted` scope, and the morph re-applies the server's
`hidden` class and empty results, closing the panel right after the click.

The detail slide-over, sidebar tray, and mobile indicator live **outside** `#live-content`,
so a morph never touches them. **Charts**: never morph a chart container — dashboard uses
reload mode for exactly this reason.

## RA Badge Links

Wherever an RA match badge appears (`collection.html`, `library.html`, `download_item.html`), it is an `<a>` linking to `https://retroachievements.org/game/{ra_game_id}` when `ra_game_id` is known. Falls back to a plain `<span>` when ID is absent.

## Award badges, subset markers & multi-select (`collection.html`)

The cover top-left badge stack renders the RA award tier — **🏅 Mastered** (gold) / **✅ Completed** / **🏆 Beaten** — with **Mastered superseding** (first-match `{% if %}/{% elif %}`), plus subset markers (**⊂ Subset** copy, amber **⊕ N subset** available / muted **⊕ subset** when all compatible subsets are mastered). Driven by `item.mastered` / `item.ra_award` / `item.is_subset_rom` / `item.subsets_available`.

Each card/list row also shows **base achievements earned/total** (`🏆 {item.achievements_earned}/{item.achievements}` = `RAGameProgress.num_awarded`/`max_possible` for the matched base game id, from the local mirror — subsets are separate ids so these are inherently the core set). Gold when `earned > 0`, muted when 0; **absent when there's no progress row** (never played / not in the mirror) — so "has a count" itself means "started." Surfaces in cards (under system·size) and a list **Achievements** column.

Multi-select is minimal JS (sanctioned, like the card-states poller): `.sel-check[data-lib-id]` checkboxes (card info area — kept off the cover so they don't trigger the detail slide-over; list view first column), a `#selection-bar` shown when the `window._sel` Set is non-empty, and `selectAllFiltered()` using `window.allFilteredLibIds`. **`window._sel` is initialised in `base.html`** (not the page's inline script) so it **survives a live in-place morph**; it still **resets on a real full render** (filter/paginate/HX-Refresh) via base.html's `htmx:afterSwap` handler that clears it when the swap target is `document.body`. The collection page re-applies it to checkboxes (`bindSelChecks()`) both at load and on the `live:updated` event after each morph. Action buttons post `library_ids` via `hx-vals` (body, not URL). `#col-perpage` (50–1000) is wired like `#col-system`; every nav link threads `&per_page`.

## Multiple directories (`collection.html`, `partials/library_detail.html`, `settings.html`)

The collection combines every `LibraryRoot`. With **>1 root**, cards/rows show a `⌂ {label}` directory
badge, a fuchsia `⧉ across dirs` badge (`item.cross_dir_dup`), a `#col-root` directory `<select>`
filter, an **Across dirs** status pill, and a selection-bar **Move to →** dropdown
(`/collection/bulk/move`). With a single root those controls hide and `#col-root` becomes a hidden input
(so `hx-include` still finds it). **`&root={{ selected_root }}` is threaded through every nav link**
(view toggle, status pills, pagination) like `&system`/`&status`. The detail panel
(`library_detail.html`) shows the entry's **Directory** row + each duplicate copy's directory, and a
**Move to** control (`/collection/library/{id}/move`). **Settings → Library Directories** (a section
**outside** the main settings `<form>`, so each root's mapping is its own `<form>`) lists roots with
★-primary / read-only / remove + an add-directory form + a per-directory folder→console mapping table
(saved to `LibraryRoot.folder_map`); add/remove/primary/readonly return `HX-Refresh`, mapping returns a
`#dir-feedback` snippet.

## Goals page filters/sort + delete-event

The Goals header has a toolbar (plain query-param controls, navigate via `goalsApplyFilters()`):
**Sort** (`?sort=event|due|added|title`), **Show completed** (`?show_completed=0/1`, default on),
**Show past-deadline** (`?show_past=0/1`, default OFF — overdue+incomplete goals are hidden, with a
"N past-deadline hidden" note). Filtering/sorting is server-side in `goals_page`; params survive the
live morph because the poller re-fetches the current URL. `due` orders cards by deadline (nulls last)
and event groups by their earliest deadline. **Un-completed goal cards render greyscale+dimmed**
(`goal_card.html`, `grayscale opacity-60`, color on hover); completed = full color. Each event header
has a **🗑 Delete event** button → `POST /goals/event/delete` (Form `name`) which deletes every goal
under it + its `GoalEvent` and returns `HX-Refresh`.

## Goals page — collapsible event groups

Each event `<section>` (in `#goals-groups`, keyed by `data-event-key`) has a ▾/▸ chevron
(`.event-collapse-btn`) **and the `<h2>` event title itself** (both `onclick="toggleEventGrid(this)"`)
that toggle its `.event-grid` (`hidden`) — clicking the title collapses/expands the event (the title
was previously inert, so on mobile, where the small chevron is hard to tap, "tapping the title did
nothing"; now both work). You can navigate by headers;
a header **Collapse all / Expand all** pair calls `setAllGoalsCollapsed()`. Collapsed state persists
in `localStorage` (`goalsCollapsed:<event-name>`) and is re-applied on load AND on the **`live:updated`**
event (so an in-place morph doesn't blow it away — idiomorph drops the `hidden` class since the server
HTML lacks it, then `applyGoalsCollapsed()` restores it). Minimal JS, like the collection multi-select.

## Goals page (`goals.html`, `partials/goal_card.html`)

`/goals` lists event objectives grouped by `event_name` ("No event" last) with a "N of M done"
tally per group; opts into live morph via `{% block live_scope %}goals{% endblock %}`. The add
panel has two tabs (`switchGoalTab`): **RA game** (reuses the `/ra/search` system-select + query
inputs with `hx-vals='{"mode":"goal"}'`, results into `#goal-add-results`; a "Select →" button
calls `selectGoalGame(...)` to fill the add-form's hidden fields and enable submit) and **Custom
objective** (free-text game/system/objective). Both forms post into `#goal-feedback`; the new
goal then appears via the live morph. **`goal_card.html`** receives the per-goal `_card_ctx`
(`goal`, `progress`, `overdue`, `days_left`, `now`): objective badge (🏅 Master / 🏆 Beat / ✎
Custom), a live progress bar + `🏆 earned/total` + award badge from the joined `RAGameProgress`
row (absent when not started), and a three-state deadline line (green ✓ Completed / red ⚠ Overdue
/ amber-when-≤7d "📅 Due {date} (Nd)"). Actions: custom → "✓ Mark done"; completed → "↺ Reopen";
all → "✎ Edit" (toggles an inline event/deadline[/custom_text] form posting `/goals/{id}/edit`),
"⧉ Copy" (toggles an inline event+category form posting `/goals/{id}/copy` → clones the goal into
another event/sub-category, leaving the original; event defaults to the source's so copying to a
sibling sub-category is one field; returns `HX-Refresh`), and a hover delete.

**Cover / locked state (per objective):** an **achievement** goal shows the achievement BADGE and
swaps the **locked vs unlocked** image by completion — RA appends `_lock` before `.png`, so an
active card renders `…/Badge/{n}_lock.png` and a done card `…/Badge/{n}.png` (NO greyscale).
A **game** goal (master/beaten/custom) keeps the cover with **greyscale+dimmed until done**.
Titles link to the **source**: the achievement title → `retroachievements.org/achievement/{achievement_id}`,
and the game name (the "from {game}" line on achievement cards, or the title on game cards) →
`retroachievements.org/game/{ra_game_id}` (plain text when the id is absent).

**Sub-categories, failed & custom art:** each event group renders `group.sections` (categories +
an uncategorized section, ordered by due date). A category sub-header is **collapsible** —
`toggleCatGrid()` toggles its `.cat-grid` and persists `goalsCatCollapsed:<event>::<cat>` in
`localStorage` (re-applied on load + `live:updated`), clicking the **name OR chevron**; its `notes_html`
(safe markdown) renders below and is click-to-edit (toggles the inline `cat-edit` form → `POST /goals/category/edit`).
A category can be **backed by an RA game** — the add/edit sub-category form embeds the `cat_game_search(key)`
macro (a console `<select>` + title search → `GET /ra/search?mode=category`, plus a plain "RA game ID" field
for the by-id path). A result's **Use →** button calls `selectCategoryGame(btn, id, title, system)` which
fills the *closest form*'s hidden `name`/`ra_game_id`/`system` (so every event's form works independently).
When set, the sub-category header shows the game's **box-art thumbnail** + **console·↗** link to
`retroachievements.org/game/{ra_game_id}` (the cover/title/console land in the background via `_enrich_category`).

The toolbar has a **Show failed** toggle (`?show_failed`). On the card (`goal_card.html`): a **failed**
goal gets a red ✗ SVG overlay (`bg-black/30`) + red border; **card art priority** is `custom_image`
(`/static/…`) > `display_text`+`icon` (tinted via inline `style="color:…"`, centered) > cover/badge >
letter. The edit form gains a `category` (**per-event datalist `#category-names-{goal.id}`**, built from
the card's `event_categories` — scoped to the goal's own event, not a global list), a `display_text` input + a
`<input type=color>` + a `peer-checked` radio **icon picker** (from `goal_icons`), and a SEPARATE
`hx-encoding="multipart/form-data"` image-upload form (+ "Remove uploaded image"). Single-card
re-renders (`_render_card`) carry `goal_icons` via `_card_ctx`; the datalists live on the page.

## Wanted page — Add panel tabs (`wanted.html`)

**+ Add Game** is always shown (the Import hub button still needs RA creds). The panel has two
tabs (`switchAddTab`): **RetroAchievements** (the `/ra/search` picker, with a creds notice when RA
isn't configured) and **Not on RA** (`#nora-system-select` with optgroups *No RA platform* /
*RA platform (game not on RA)* + `#nora-query` → `GET /catalog/search` into `#nora-results`; the input fires after 1000ms with
`hx-sync="this:replace"` and the select syncs on the input, so a new keystroke aborts the
in-flight search instead of queueing it; fewer than 2 characters shows a hint).
Without RA creds the Not-on-RA tab is preselected. Non-RA cards show `· ⊘ No RA` under the
console; the detail panel shows "⊘ Not on RA · unverified" instead of the RA link and
"Found (unverified)"; hunt history shows `✓ found (unverified)`, and a `wrong_type` attempt
(not a dump format for the console) shows `✗ wrong file type` — in `hunt_attempts.html`,
`wanted_detail.html` and the Downloads page hunt log (which also gained the missing `unverified` label).

## Cover Refresh Button

Per-card "↻" hover button on collection and wanted cards.
- Only renders when `covers_enabled` is True (at least one source configured)
- Response replaces button with disabled "Fetching…" indicator
- Card-states overlay shows progress; page reload reveals new cover

## Scheduler "Run Now"

`POST /scheduler/run/{task_id}` holds the HTTP response until complete (synchronous, intentional). UI:
- Spinner via `hx-indicator` + button disabled while running
- "Last run" timestamp updates via `hx-swap-oob` — no page reload needed

## Scheduler "Automation window" card

Below the task list, inside the same `hx-post="/scheduler/save"` form: two `type="time"` inputs
(`automation_window_start` / `automation_window_end`), a one-line explanation, and a muted state text
(`#automation-window-state`: "No restriction" / "Open now — closes HH:MM" / "Waiting — opens HH:MM")
from the `automation` context (`automation_window.status`). `save_schedule` accepts both times or
neither; half a pair returns a red message and saves nothing. This is the only place the window is
shown — no page displays a banner or toast about it, and manual buttons behave the same at any hour.

## Docker Path Note

ROM file paths are stored as they appear **inside the container**. DB and covers persist at `/mnt/ssd_cache/appdata/rom-finder/` via Docker volume. Never store host-side paths in the DB.
