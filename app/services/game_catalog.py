"""Game search for titles RetroAchievements doesn't have (Switch 2, PS4, PC…).

RA's game list only covers games with an achievement set, so a non-RA game (e.g.
"Mario Kart World" on Nintendo Switch 2) is looked up in **Wikidata** instead —
public, no API key, and it records each game's platforms (P400) and release date
(P577). Three requests per search:

  1. full-text search restricted to video games (`haswbstatement:P31=Q7889`; if that
     finds nothing, the same search unrestricted)
  2. `wbgetentities` for those items → English label, platform ids, release date
  3. `wbgetentities` for the platform ids → platform labels + aliases

Results are filtered to the chosen console by EXACT name/alias match
(`consoles.match_names`), so "Nintendo Switch" never matches a "Nintendo Switch 2"
game. Pure network + parsing — no DB access (callers read settings first and hold
no session across these awaits).
"""

import httpx

from app.services import consoles

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
VIDEO_GAME_QID = "Q7889"
# Wikimedia asks API clients for a descriptive User-Agent.
_HEADERS = {"User-Agent": "rom-finder/1.0 (self-hosted game library manager)"}
_TIMEOUT = 15.0
_SEARCH_LIMIT = 50   # wide enough that a franchise query still reaches the right console
_IDS_PER_CALL = 50   # wbgetentities cap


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


async def _get_entities(client: httpx.AsyncClient, ids: list[str], props: str) -> dict:
    entities: dict = {}
    for chunk in _chunks(ids, _IDS_PER_CALL):
        r = await client.get(WIKIDATA_API, params={
            "action": "wbgetentities", "ids": "|".join(chunk), "props": props,
            "languages": "en", "languagefallback": "1", "format": "json",
        })
        r.raise_for_status()
        entities.update(r.json().get("entities", {}))
    return entities


async def search_games(query: str, system: str = "") -> list[dict]:
    """Video games matching `query`, as `[{title, year, platforms, qid, url}]`.
    With `system`, only games released on that console are returned."""
    query = (query or "").strip()
    if not query:
        return []
    async with httpx.AsyncClient(timeout=_TIMEOUT, headers=_HEADERS) as client:
        async def _search(srsearch: str) -> list[str]:
            r = await client.get(WIKIDATA_API, params={
                "action": "query", "list": "search", "format": "json",
                "srsearch": srsearch, "srnamespace": "0", "srlimit": str(_SEARCH_LIMIT),
            })
            r.raise_for_status()
            return [h["title"] for h in r.json().get("query", {}).get("search", [])
                    if str(h.get("title", "")).startswith("Q")]

        qids = await _search(f"{query} haswbstatement:P31={VIDEO_GAME_QID}")
        if not qids:
            # A new release can be typed as something narrower than "video game" (or
            # not typed yet); the platform match below still keeps results on-console.
            qids = await _search(query)
        if not qids:
            return []
        games = await _get_entities(client, qids, "labels|claims")
        platform_ids = sorted({p for q in qids for p in _claim_ids(games.get(q, {}), "P400")})
        platforms = await _get_entities(client, platform_ids, "labels|aliases") if platform_ids else {}

    def _platform_names(pid: str) -> tuple[str, set[str]]:
        ent = platforms.get(pid, {})
        label = _label(ent)
        names = {label} | {a.get("value", "") for a in ent.get("aliases", {}).get("en", [])}
        return label, {consoles._clean(n) for n in names if n}

    want = consoles.match_names(system) if system else set()
    results = []
    for q in qids:   # keep Wikidata's relevance order
        ent = games.get(q)
        title = _label(ent or {})
        if not ent or not title:
            continue
        plats = [_platform_names(p) for p in _claim_ids(ent, "P400")]
        if want and not any(names & want for _, names in plats):
            continue
        results.append({
            "title": title,
            "year": _year(ent),
            "platforms": [label for label, _ in plats if label],
            "qid": q,
            "url": f"https://www.wikidata.org/wiki/{q}",
        })
    return results
