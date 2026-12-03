"""Game search for titles RetroAchievements doesn't have (Switch 2, PS4, PC…).

RA's game list only covers games with an achievement set, so a non-RA game (e.g.
"Mario Kart World" on Nintendo Switch 2) is looked up in **Wikidata** instead —
public, no API key, and it records each game's platforms (P400) and release date
(P577).

Search flow (with a console chosen), requests sent ONE AT A TIME (Wikimedia asks
API clients not to parallelise) and spaced `_MIN_INTERVAL` apart:

  1. resolve the console to its Wikidata item(s) (`wbsearchentities` on the console
     name, kept only on an EXACT label/alias match) — cached for a day
  2. full-text search restricted to that platform: `Mario Kart* haswbstatement:P400=Q…`
     (the trailing `*` makes the last word a prefix, so "Pok"/"Pokop" find "Pokopia")
  3. only if that found little: a label prefix search (`wbsearchentities`)
  4. ONE `wbgetentities` for the hits → label, platforms, release year

Games are matched to the console by platform ITEM ID — no per-platform label
lookups. A console Wikidata has no item for returns nothing. Results are cached for
30 minutes; a 429 pauses all catalog searches for Retry-After (default 60s) instead of
retrying, so typing can't keep hammering the limit. Pure network + parsing — no DB
access (callers hold no session across these awaits).
"""

import asyncio
import re
import time

import httpx

from app.services import consoles

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
VIDEO_GAME_QID = "Q7889"
_BASE_UA = "rom-finder/1.0 (self-hosted game library manager)"
_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
_FULLTEXT_LIMIT = 25     # platform-scoped, so 25 is plenty
_PREFIX_LIMIT = 20
_PREFIX_WHEN_UNDER = 5   # the prefix search only runs when full-text found fewer than this
_IDS_PER_CALL = 50       # wbgetentities cap — merged hits are kept under it: ONE details call
MIN_QUERY_LEN = 2
_RESULT_TTL = 1800           # seconds
_PLATFORM_TTL = 24 * 3600    # console → Wikidata item(s), incl. "not found"
_MIN_INTERVAL = 0.5          # seconds between requests (Wikimedia: send requests serially)
_DEFAULT_BACKOFF = 60        # seconds paused after a 429 without Retry-After
_MAX_BACKOFF = 900

_result_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_platform_qid_cache: dict[str, tuple[float, list[str]]] = {}
_platform_names_cache: dict[str, tuple[str, set[str]]] = {}
_locks: dict[int, asyncio.Lock] = {}
_last_request = 0.0
_blocked_until = 0.0


class CatalogRateLimited(RuntimeError):
    """Wikidata said "too many requests"; searching is paused until `retry_in` passes.
    `fresh` is True only for the request that hit the limit (log once, not per keystroke)."""
    def __init__(self, retry_in: int, fresh: bool):
        super().__init__(f"Wikidata rate limit reached — catalog search paused for {retry_in}s")
        self.retry_in, self.fresh = retry_in, fresh


def clear_caches() -> None:
    global _last_request, _blocked_until
    _result_cache.clear()
    _platform_qid_cache.clear()
    _platform_names_cache.clear()
    _last_request = _blocked_until = 0.0


def user_agent(contact: str = "") -> str:
    """Wikimedia throttles anonymous-looking clients harder; an optional user-supplied
    contact (setting `catalog_contact`, blank by default) is appended when given."""
    contact = " ".join((contact or "").split())
    return f"rom-finder/1.0 (self-hosted game library manager; {contact})" if contact else _BASE_UA


def _lock() -> asyncio.Lock:
    # One lock per event loop (tests run several loops; a Lock binds to the loop it waits on).
    loop = asyncio.get_running_loop()
    lk = _locks.get(id(loop))
    if lk is None:
        lk = _locks[id(loop)] = asyncio.Lock()
    return lk


def _claim_ids(entity: dict, prop: str) -> list[str]:
    out = []
    for c in entity.get("claims", {}).get(prop, []):
        v = c.get("mainsnak", {}).get("datavalue", {}).get("value")
        if isinstance(v, dict) and v.get("id"):
            out.append(v["id"])
    return out


def _year(entity: dict) -> str:
    years = []
    for c in entity.get("claims", {}).get("P577", []):
        v = c.get("mainsnak", {}).get("datavalue", {}).get("value")
        t = v.get("time", "") if isinstance(v, dict) else ""
        if len(t) >= 5 and t[1:5].isdigit():
            years.append(t[1:5])
    return min(years) if years else ""


def _label(entity: dict) -> str:
    labels = entity.get("labels", {})
    if "en" in labels:
        return labels["en"].get("value", "")
    return next((v.get("value", "") for v in labels.values()), "")


def _names(entity: dict) -> tuple[str, set[str]]:
    label = _label(entity)
    names = {label} | {a.get("value", "") for a in entity.get("aliases", {}).get("en", [])}
    return label, {consoles._clean(n) for n in names if n}


def _fulltext_query(query: str) -> str:
    """User text → CirrusSearch text with the last word as a prefix ("Pokop" → "Pokop*").
    Search operators are stripped so a stray quote or colon can't break the query."""
    words = re.sub(r'[*?"~:()\[\]{}\\]', " ", query).split()
    if not words:
        return ""
    if len(words[-1]) >= 2:
        words[-1] += "*"
    return " ".join(words)


def _retry_after(r: httpx.Response) -> int:
    v = r.headers.get("Retry-After", "")
    secs = int(v) if v.isdigit() else _DEFAULT_BACKOFF
    return max(1, min(secs, _MAX_BACKOFF))


async def _get(client: httpx.AsyncClient, params: dict) -> dict:
    """One Wikidata request: serialized and spaced `_MIN_INTERVAL` apart across the app.
    A 429 is NOT retried — it pauses all catalog searches for Retry-After (default
    60s) so typing can't keep hammering a limit. A timeout / 5xx is retried once."""
    global _last_request, _blocked_until
    now = time.monotonic()
    if now < _blocked_until:
        raise CatalogRateLimited(int(_blocked_until - now) + 1, fresh=False)
    async with _lock():
        for attempt in (1, 2):
            wait = _last_request + _MIN_INTERVAL - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                r = await client.get(WIKIDATA_API, params={**params, "format": "json"})
            except httpx.TimeoutException:
                _last_request = time.monotonic()
                if attempt == 2:
                    raise
                continue
            _last_request = time.monotonic()
            if r.status_code == 429:
                secs = _retry_after(r)
                _blocked_until = time.monotonic() + secs
                raise CatalogRateLimited(secs, fresh=True)
            if r.status_code >= 500 and attempt == 1:
                await asyncio.sleep(1.0)
                continue
            r.raise_for_status()
            return r.json()
    raise RuntimeError("unreachable")


async def _get_entities(client: httpx.AsyncClient, ids: list[str], props: str) -> dict:
    entities: dict = {}
    for i in range(0, len(ids), _IDS_PER_CALL):
        data = await _get(client, {
            "action": "wbgetentities", "ids": "|".join(ids[i:i + _IDS_PER_CALL]), "props": props,
            "languages": "en", "languagefallback": "1",
        })
        entities.update(data.get("entities", {}))
    return entities


async def _fulltext(client: httpx.AsyncClient, srsearch: str) -> list[str]:
    data = await _get(client, {
        "action": "query", "list": "search", "srsearch": srsearch,
        "srnamespace": "0", "srlimit": str(_FULLTEXT_LIMIT), "srinfo": "", "srprop": "",
    })
    return [h["title"] for h in data.get("query", {}).get("search", [])
            if str(h.get("title", "")).startswith("Q")]


async def _prefix(client: httpx.AsyncClient, text: str, limit: int = _PREFIX_LIMIT) -> list[str]:
    data = await _get(client, {
        "action": "wbsearchentities", "search": text, "language": "en",
        "uselang": "en", "type": "item", "limit": str(limit),
    })
    return [h["id"] for h in data.get("search", []) if str(h.get("id", "")).startswith("Q")]


async def _platform_qids(client: httpx.AsyncClient, system: str) -> list[str]:
    """Wikidata item(s) whose label/alias exactly equals the console's name/alias.
    Usually 2 requests, then cached for a day (also when nothing matched)."""
    hit = _platform_qid_cache.get(system)
    if hit and time.monotonic() - hit[0] < _PLATFORM_TTL:
        return hit[1]
    want = consoles.match_names(system)
    candidates: list[str] = []
    for name in [system] + sorted(n for n in want if n != consoles._clean(system)):
        for qid in await _prefix(client, name, limit=10):
            if qid not in candidates:
                candidates.append(qid)
        if candidates:
            break
    qids: list[str] = []
    if candidates:
        ents = await _get_entities(client, candidates, "labels|aliases")
        for qid in candidates:
            if qid in ents:
                _platform_names_cache[qid] = _names(ents[qid])
                if _platform_names_cache[qid][1] & want:
                    qids.append(qid)
    _platform_qid_cache[system] = (time.monotonic(), qids)
    return qids


def _merge(*lists: list[str]) -> list[str]:
    merged: list[str] = []
    for lst in lists:
        for q in lst:
            if q not in merged:
                merged.append(q)
    return merged[:_IDS_PER_CALL]


async def search_games(query: str, system: str = "", contact: str = "") -> list[dict]:
    """Video games matching `query`, as `[{title, year, platforms, qid, url}]`.
    With `system`, only games released on that console are returned.

    Request budget per (uncached) search: full-text (1) + the label-prefix search only
    when full-text found little (0–1) + one details call (1). Resolving a console costs
    ~2 more, once a day. Raises `CatalogRateLimited` while Wikidata has us paused."""
    query = " ".join((query or "").split())
    if len(query) < MIN_QUERY_LEN:
        return []
    key = (query.lower(), system)
    hit = _result_cache.get(key)
    if hit and time.monotonic() - hit[0] < _RESULT_TTL:
        return hit[1]

    text = _fulltext_query(query)
    async with httpx.AsyncClient(timeout=_TIMEOUT, headers={"User-Agent": user_agent(contact)}) as client:
        plat_qids = await _platform_qids(client, system) if system else []
        if system and not plat_qids:
            # Wikidata has no item for this console, so nothing can be matched to it.
            _result_cache[key] = (time.monotonic(), [])
            return []
        restrict = ("|".join(f"P400={q}" for q in plat_qids) if plat_qids
                    else f"P31={VIDEO_GAME_QID}")
        qids = await _fulltext(client, f"{text} haswbstatement:{restrict}")
        if len(qids) < _PREFIX_WHEN_UNDER:
            # Catches titles whose label starts with the text but that full-text
            # ranks/indexes differently; filtered to the console below.
            qids = _merge(qids, await _prefix(client, query))
        qids = _merge(qids)
        games = await _get_entities(client, qids, "labels|claims") if qids else {}

    plat_set = set(plat_qids)
    results = []
    for q in qids:   # keep search relevance order
        ent = games.get(q)
        title = _label(ent or {})
        if not ent or not title:
            continue
        game_plats = _claim_ids(ent, "P400")
        # Matched by item id — no per-platform label lookups (that was the request flood).
        if plat_set and not plat_set & set(game_plats):
            continue
        results.append({
            "title": title,
            "year": _year(ent),
            "platforms": [_platform_names_cache[p][0] for p in game_plats
                          if p in _platform_names_cache and _platform_names_cache[p][0]],
            "qid": q,
            "url": f"https://www.wikidata.org/wiki/{q}",
        })
    _result_cache[key] = (time.monotonic(), results)
    return results
