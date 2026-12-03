"""Game search for titles RetroAchievements doesn't have (Switch 2, PS4, PC…).

RA's game list only covers games with an achievement set, so a non-RA game (e.g.
"Mario Kart World" on Nintendo Switch 2) is looked up in **Wikidata** instead —
public, no API key, and it records each game's platforms (P400) and release date
(P577).

Search flow (with a console chosen):

  1. resolve the console to its Wikidata item(s) (`wbsearchentities` on the console
     name, kept only on an EXACT label/alias match; cached per console)
  2. two searches run in parallel and are merged:
       - full-text, restricted to that platform:
         `Mario Kart* haswbstatement:P400=Q…` — the trailing `*` makes the last word a
         prefix, so "Pok"/"Pokop" find "Pokopia"; the platform filter means a franchise
         word ("Mario") isn't crowded out of the result window by other consoles' games
       - label/alias prefix search (`wbsearchentities`), which also catches games not
         yet tagged with a platform-typed statement the full-text index knows about
     If the console can't be resolved, the full-text search is restricted to video
     games (`haswbstatement:P31=Q7889`) instead, falling back to unrestricted.
  3. `wbgetentities` for the hits → label, platforms, release year; platform labels
     are cached.

Results are then filtered to the chosen console by EXACT name/alias match
(`consoles.match_names`), so "Nintendo Switch" never matches a "Nintendo Switch 2"
game. Results are cached for a few minutes (typing re-sends the same queries), and a
timeout / 429 / 5xx is retried once. Pure network + parsing — no DB access (callers
hold no session across these awaits).
"""

import asyncio
import re
import time

import httpx

from app.services import consoles

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
VIDEO_GAME_QID = "Q7889"
# Wikimedia asks API clients for a descriptive User-Agent.
_HEADERS = {"User-Agent": "rom-finder/1.0 (self-hosted game library manager)"}
_TIMEOUT = httpx.Timeout(20.0, connect=10.0)
_SEARCH_LIMIT = 50   # wide enough that a franchise query still reaches the right console
_IDS_PER_CALL = 50   # wbgetentities cap
_MAX_IDS = 100       # merged hits fetched per search
MIN_QUERY_LEN = 2
_RESULT_TTL = 600            # seconds
_PLATFORM_TTL = 6 * 3600     # console → Wikidata item(s), incl. "not found"
_RETRY_STATUSES = {429, 500, 502, 503, 504}

_result_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_platform_qid_cache: dict[str, tuple[float, list[str]]] = {}
_platform_names_cache: dict[str, tuple[str, set[str]]] = {}


def clear_caches() -> None:
    _result_cache.clear()
    _platform_qid_cache.clear()
    _platform_names_cache.clear()


def _chunks(items: list[str], n: int):
    for i in range(0, len(items), n):
        yield items[i:i + n]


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


async def _get(client: httpx.AsyncClient, params: dict) -> dict:
    """GET with ONE retry on timeout / 429 / 5xx (a single slow Wikidata response
    otherwise surfaces as a failed search)."""
    for attempt in (1, 2):
        try:
            r = await client.get(WIKIDATA_API, params={**params, "format": "json"})
            if r.status_code in _RETRY_STATUSES and attempt == 1:
                wait = r.headers.get("Retry-After", "")
                await asyncio.sleep(min(float(wait), 5.0) if wait.isdigit() else 1.0)
                continue
            r.raise_for_status()
            return r.json()
        except httpx.TimeoutException:
            if attempt == 2:
                raise
    raise RuntimeError("unreachable")


async def _get_entities(client: httpx.AsyncClient, ids: list[str], props: str) -> dict:
    entities: dict = {}
    for chunk in _chunks(ids, _IDS_PER_CALL):
        data = await _get(client, {
            "action": "wbgetentities", "ids": "|".join(chunk), "props": props,
            "languages": "en", "languagefallback": "1",
        })
        entities.update(data.get("entities", {}))
    return entities


async def _fulltext(client: httpx.AsyncClient, srsearch: str) -> list[str]:
    data = await _get(client, {
        "action": "query", "list": "search", "srsearch": srsearch,
        "srnamespace": "0", "srlimit": str(_SEARCH_LIMIT),
    })
    return [h["title"] for h in data.get("query", {}).get("search", [])
            if str(h.get("title", "")).startswith("Q")]


async def _prefix(client: httpx.AsyncClient, text: str, limit: int = _SEARCH_LIMIT) -> list[str]:
    data = await _get(client, {
        "action": "wbsearchentities", "search": text, "language": "en",
        "uselang": "en", "type": "item", "limit": str(limit),
    })
    return [h["id"] for h in data.get("search", []) if str(h.get("id", "")).startswith("Q")]


async def _platform_qids(client: httpx.AsyncClient, system: str) -> list[str]:
    """Wikidata item(s) whose label/alias exactly equals the console's name/alias."""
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


async def _gather_ids(client: httpx.AsyncClient, *coros) -> list[str]:
    """Run searches in parallel; merge in order, de-duplicated. One failing search is
    tolerated; only when all fail is the first error raised."""
    results = await asyncio.gather(*coros, return_exceptions=True)
    errors = [r for r in results if isinstance(r, BaseException)]
    if errors and len(errors) == len(results):
        raise errors[0]
    merged: list[str] = []
    for r in results:
        if isinstance(r, BaseException):
            continue
        for q in r:
            if q not in merged:
                merged.append(q)
    return merged[:_MAX_IDS]


async def search_games(query: str, system: str = "") -> list[dict]:
    """Video games matching `query`, as `[{title, year, platforms, qid, url}]`.
    With `system`, only games released on that console are returned."""
    query = " ".join((query or "").split())
    if len(query) < MIN_QUERY_LEN:
        return []
    key = (query.lower(), system)
    hit = _result_cache.get(key)
    if hit and time.monotonic() - hit[0] < _RESULT_TTL:
        return hit[1]

    text = _fulltext_query(query)
    async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS) as client:
        plat_qids = await _platform_qids(client, system) if system else []
        if plat_qids:
            filt = "|".join(f"P400={q}" for q in plat_qids)
            qids = await _gather_ids(
                client, _fulltext(client, f"{text} haswbstatement:{filt}"), _prefix(client, query))
        else:
            qids = await _gather_ids(
                client, _fulltext(client, f"{text} haswbstatement:P31={VIDEO_GAME_QID}"),
                _prefix(client, query))
            if not qids:
                # A new release can be typed as something narrower than "video game" (or
                # not typed yet); the platform match below still keeps results on-console.
                qids = await _fulltext(client, text)
        if not qids:
            _result_cache[key] = (time.monotonic(), [])
            return []
        games = await _get_entities(client, qids, "labels|claims")
        platform_ids = sorted({p for q in qids for p in _claim_ids(games.get(q, {}), "P400")})
        missing = [p for p in platform_ids if p not in _platform_names_cache]
        if missing:
            for pid, ent in (await _get_entities(client, missing, "labels|aliases")).items():
                _platform_names_cache[pid] = _names(ent)

    want = consoles.match_names(system) if system else set()
    results = []
    for q in qids:   # keep search relevance order
        ent = games.get(q)
        title = _label(ent or {})
        if not ent or not title:
            continue
        plats = [_platform_names_cache.get(p, ("", set())) for p in _claim_ids(ent, "P400")]
        if want and not any(names & want for _, names in plats):
            continue
        results.append({
            "title": title,
            "year": _year(ent),
            "platforms": [label for label, _ in plats if label],
            "qid": q,
            "url": f"https://www.wikidata.org/wiki/{q}",
        })
    _result_cache[key] = (time.monotonic(), results)
    return results
