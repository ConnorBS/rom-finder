"""Wanted games RetroAchievements doesn't have (e.g. Mario Kart World on Switch 2):
nullable ra_game_id (migration 0028), the Wikidata catalog search, add-to-Wanted,
the unverified hunt path, and approval linkage by title+console."""
import asyncio

import httpx
import pytest
from sqlmodel import Session, select, text

from app.db import repository
from app.db.database import engine
from app.db.migrations import run_migrations
from app.db.models import (
    AppSetting, Download, DownloadStatus, HuntAttempt, HuntStatus, LibraryEntry, WantedGame,
)
from app.services import game_catalog, hunter


# --- migration ---------------------------------------------------------------

_LEGACY_DDL = (
    "CREATE TABLE wanted_games (id INTEGER NOT NULL, game_title VARCHAR NOT NULL, "
    "system VARCHAR NOT NULL, ra_game_id INTEGER NOT NULL, cover_path VARCHAR NOT NULL, "
    "status VARCHAR(17) NOT NULL, last_hunt_at DATETIME, added_at DATETIME NOT NULL, "
    "updated_at DATETIME NOT NULL, PRIMARY KEY (id))"
)


def test_migration_drops_not_null_and_keeps_rows_and_indexes(fresh_engine):
    with Session(engine) as s:
        s.exec(text("DROP TABLE wanted_games"))
        s.exec(text(_LEGACY_DDL))
        s.exec(text("CREATE INDEX ix_wanted_games_ra_game_id ON wanted_games (ra_game_id)"))
        s.exec(text("CREATE UNIQUE INDEX ux_wanted_ra_system ON wanted_games(ra_game_id, system)"))
        s.exec(text(
            "INSERT INTO wanted_games VALUES (7, 'Sonic', 'Sega Genesis / Mega Drive', 1, "
            "'covers/1.png', 'hunting', NULL, '2026-01-01 00:00:00', '2026-01-01 00:00:00')"))
        s.exec(text("DELETE FROM schema_migrations WHERE version = '0028_wanted_nullable_ra_id'"))
        s.commit()

    run_migrations()

    with Session(engine) as s:
        cols = {r[1]: r for r in s.exec(text("PRAGMA table_info(wanted_games)")).all()}
        assert cols["ra_game_id"][3] == 0, "ra_game_id must be nullable after 0028"
        idx = {r[0] for r in s.exec(text(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='wanted_games'")).all()}
        assert {"ix_wanted_games_ra_game_id", "ux_wanted_ra_system",
                "ux_wanted_nora_title_system"} <= idx
        g = s.get(WantedGame, 7)
        assert g.game_title == "Sonic" and g.ra_game_id == 1 and g.cover_path == "covers/1.png"
        # Non-RA rows now insert; the partial index stops a same-title duplicate.
        s.add(WantedGame(game_title="Mario Kart World", system="Nintendo Switch 2"))
        s.commit()
        s.add(WantedGame(game_title="mario kart world", system="Nintendo Switch 2"))
        with pytest.raises(Exception):
            s.commit()


# --- catalog search ------------------------------------------------------------

CALLS: list[dict] = []


def _wikidata_handler(request: httpx.Request) -> httpx.Response:
    p = dict(request.url.params)
    CALLS.append(p)
    if p.get("action") == "wbsearchentities":
        # Console resolution: an exact-label item plus a decoy that must be ignored.
        if p["search"] == "Nintendo Switch 2":
            return httpx.Response(200, json={"search": [{"id": "Q_DECOY"}, {"id": "Q_NS2"}]})
        if p["search"] == "Nintendo Switch":
            return httpx.Response(200, json={"search": [{"id": "Q_NS"}, {"id": "Q_NS2"}]})
        if p["search"].lower().startswith("pok"):   # label prefix search
            return httpx.Response(200, json={"search": [{"id": "Q4"}]})
        return httpx.Response(200, json={"search": []})
    if p.get("action") == "query":
        s = p["srsearch"]
        if s.startswith("nothing"):
            return httpx.Response(200, json={"query": {"search": []}})
        if "P400=Q_NS2" in s:
            hits = ["Q1", "Q3"]
        elif "P400=Q_NS" in s:
            hits = ["Q2", "Q3"]
        else:
            assert "haswbstatement:P31=Q7889" in s
            hits = ["Q1", "Q2", "Q3"]
        return httpx.Response(200, json={"query": {"search": [{"title": h} for h in hits]}})
    ids = p["ids"].split("|")
    if set(ids) & {"Q1", "Q2", "Q3", "Q4"}:   # game entities
        def game(label, plats, date):
            return {"labels": {"en": {"value": label}}, "claims": {
                "P400": [{"mainsnak": {"datavalue": {"value": {"id": x}}}} for x in plats],
                "P577": [{"mainsnak": {"datavalue": {"value": {"time": date}}}}]}}
        return httpx.Response(200, json={"entities": {
            "Q1": game("Mario Kart World", ["Q_NS2"], "+2025-06-05T00:00:00Z"),
            "Q2": game("Mario Kart 8 Deluxe", ["Q_NS"], "+2017-04-28T00:00:00Z"),
            "Q3": game("Mario Kart Live", ["Q_NS", "Q_NS2"], "+2020-10-16T00:00:00Z"),
            "Q4": game("Pokémon Pokopia", ["Q_NS2"], "+2026-03-05T00:00:00Z"),
        }})
    return httpx.Response(200, json={"entities": {
        "Q_NS": {"labels": {"en": {"value": "Nintendo Switch"}}, "aliases": {"en": [{"value": "Switch"}]}},
        "Q_NS2": {"labels": {"en": {"value": "Nintendo Switch 2"}}, "aliases": {"en": [{"value": "Switch 2"}]}},
        "Q_DECOY": {"labels": {"en": {"value": "Nintendo Switch 2 Welcome Tour"}}},
    }})


@pytest.fixture()
def fake_wikidata(monkeypatch):
    real = httpx.AsyncClient
    game_catalog.clear_caches()
    monkeypatch.setattr(game_catalog, "_MIN_INTERVAL", 0)
    CALLS.clear()

    def _client(*a, **k):
        k["transport"] = httpx.MockTransport(_wikidata_handler)
        return real(*a, **k)
    monkeypatch.setattr(game_catalog.httpx, "AsyncClient", _client)
    yield
    game_catalog.clear_caches()


def test_catalog_filters_by_exact_console(fake_wikidata):
    ns2 = asyncio.run(game_catalog.search_games("mario kart", "Nintendo Switch 2"))
    assert [g["title"] for g in ns2] == ["Mario Kart World", "Mario Kart Live"]
    assert ns2[0]["year"] == "2025" and ns2[0]["platforms"] == ["Nintendo Switch 2"]
    # "Nintendo Switch" must NOT pick up Switch-2-only games.
    ns = asyncio.run(game_catalog.search_games("mario kart", "Nintendo Switch"))
    assert [g["title"] for g in ns] == ["Mario Kart 8 Deluxe", "Mario Kart Live"]
    assert asyncio.run(game_catalog.search_games("  ", "Nintendo Switch")) == []
    assert asyncio.run(game_catalog.search_games("x", "Nintendo Switch")) == []   # too short
    assert asyncio.run(game_catalog.search_games("nothing here", "Nintendo Switch")) == []


def test_catalog_search_is_platform_scoped_and_prefix(fake_wikidata):
    ns2 = asyncio.run(game_catalog.search_games("Pokop", "Nintendo Switch 2"))
    assert "Pokémon Pokopia" in [g["title"] for g in ns2]
    full = [c["srsearch"] for c in CALLS if c.get("action") == "query"]
    # Last word becomes a prefix and the search is restricted to the console item
    # (the decoy "Welcome Tour" item is not mistaken for the console).
    assert full == ["Pokop* haswbstatement:P400=Q_NS2"]


def test_catalog_caches_results_and_platform(fake_wikidata):
    asyncio.run(game_catalog.search_games("mario kart", "Nintendo Switch 2"))
    n = len(CALLS)
    asyncio.run(game_catalog.search_games("Mario  Kart", "Nintendo Switch 2"))   # same query
    assert len(CALLS) == n
    asyncio.run(game_catalog.search_games("mario", "Nintendo Switch 2"))
    # Console already resolved: no second wbsearchentities for "Nintendo Switch 2".
    assert sum(1 for c in CALLS if c.get("search") == "Nintendo Switch 2") == 1


def test_catalog_unknown_console_returns_nothing_without_searching(fake_wikidata):
    assert asyncio.run(game_catalog.search_games("mario kart", "Nintendo Switch 3")) == []
    assert not [c for c in CALLS if c.get("action") == "query"]
    # The "no such console" answer is cached too.
    n = len(CALLS)
    asyncio.run(game_catalog.search_games("zelda", "Nintendo Switch 3"))
    assert len(CALLS) == n


def test_catalog_request_budget(fake_wikidata):
    asyncio.run(game_catalog.search_games("mario kart", "Nintendo Switch 2"))
    # console resolution (prefix + labels) + full-text + prefix + ONE details call;
    # never a per-platform label lookup for the games' other platforms.
    assert [c["action"] for c in CALLS] == [
        "wbsearchentities", "wbgetentities", "query", "wbsearchentities", "wbgetentities"]
    CALLS.clear()
    asyncio.run(game_catalog.search_games("mario", "Nintendo Switch 2"))
    assert [c["action"] for c in CALLS] == ["query", "wbsearchentities", "wbgetentities"]


def test_catalog_429_pauses_searching_instead_of_retrying(monkeypatch):
    game_catalog.clear_caches()
    monkeypatch.setattr(game_catalog, "_MIN_INTERVAL", 0)
    hits = []

    def handler(request):
        hits.append(request.url.params.get("action"))
        return httpx.Response(429, headers={"Retry-After": "120"})

    real = httpx.AsyncClient
    monkeypatch.setattr(game_catalog.httpx, "AsyncClient",
                        lambda *a, **k: real(*a, **{**k, "transport": httpx.MockTransport(handler)}))
    with pytest.raises(game_catalog.CatalogRateLimited) as ei:
        asyncio.run(game_catalog.search_games("mario kart", "Nintendo Switch 2"))
    assert ei.value.fresh and ei.value.retry_in == 120 and len(hits) == 1
    with pytest.raises(game_catalog.CatalogRateLimited) as ei:
        asyncio.run(game_catalog.search_games("zelda", "Nintendo Switch 2"))
    assert not ei.value.fresh and len(hits) == 1     # paused: no request sent
    game_catalog.clear_caches()


def test_catalog_retries_once_on_timeout(monkeypatch):
    game_catalog.clear_caches()
    monkeypatch.setattr(game_catalog, "_MIN_INTERVAL", 0)
    state = {"n": 0}

    def handler(request):
        state["n"] += 1
        if state["n"] == 1:
            raise httpx.ReadTimeout("slow")
        return _wikidata_handler(request)

    real = httpx.AsyncClient
    monkeypatch.setattr(game_catalog.httpx, "AsyncClient",
                        lambda *a, **k: real(*a, **{**k, "transport": httpx.MockTransport(handler)}))
    res = asyncio.run(game_catalog.search_games("mario kart", "Nintendo Switch 2"))
    assert [g["title"] for g in res] == ["Mario Kart World", "Mario Kart Live"]
    game_catalog.clear_caches()


def test_catalog_user_agent_contact_is_opt_in():
    assert game_catalog.user_agent() == "rom-finder/1.0 (self-hosted game library manager)"
    assert game_catalog.user_agent(" me@x.org ").endswith("; me@x.org)")


def test_catalog_route_shows_rate_limit(client, monkeypatch):
    async def limited(q, system="", contact=""):
        raise game_catalog.CatalogRateLimited(60, fresh=True)
    monkeypatch.setattr(game_catalog, "search_games", limited)
    r = client.get("/catalog/search", params={"q": "Mario Kart World", "system": "Nintendo Switch 2"})
    assert "rate limit" in r.text and "Add manually" in r.text


def test_catalog_route_renders_add_forms_and_manual_row(client, fake_wikidata):
    r = client.get("/catalog/search", params={"q": "mario kart", "system": "Nintendo Switch 2"})
    assert r.status_code == 200
    assert "Mario Kart World" in r.text and "(2025)" in r.text
    assert 'name="ra_game_id"' not in r.text
    assert "Add manually" in r.text
    assert "Select a console" in client.get("/catalog/search", params={"q": "x"}).text


def test_catalog_outage_still_offers_manual_add(client, monkeypatch):
    async def boom(q, system="", contact=""):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(game_catalog, "search_games", boom)
    r = client.get("/catalog/search", params={"q": "Mario Kart World", "system": "Nintendo Switch 2"})
    assert "unavailable" in r.text and "Add manually" in r.text
    # An exception with an empty message still names what went wrong.
    async def timeout(q, system="", contact=""):
        raise httpx.ReadTimeout("")
    monkeypatch.setattr(game_catalog, "search_games", timeout)
    r = client.get("/catalog/search", params={"q": "Mario Kart World", "system": "Nintendo Switch 2"})
    assert "ReadTimeout" in r.text


# --- add to Wanted ---------------------------------------------------------------

def test_add_non_ra_wanted_and_dedup(client):
    r = client.post("/wanted/add", data={"game_title": "  Mario  Kart World ", "system": "Nintendo Switch 2"})
    assert "Added to Wanted" in r.text
    with Session(engine) as s:
        g = s.exec(select(WantedGame)).one()
        assert (g.game_title, g.system, g.ra_game_id) == ("Mario Kart World", "Nintendo Switch 2", None)
    r = client.post("/wanted/add", data={"game_title": "mario kart world", "system": "Nintendo Switch 2"})
    assert "Already in Wanted" in r.text
    # Same title on a different console is a different game.
    r = client.post("/wanted/add", data={"game_title": "Mario Kart World", "system": "Nintendo Switch"})
    assert "Added to Wanted" in r.text
    assert "Unknown console" in client.post(
        "/wanted/add", data={"game_title": "X", "system": "Not A Console"}).text
    assert "required" in client.post("/wanted/add", data={"game_title": " ", "system": "Nintendo Switch"}).text
    page = client.get("/wanted").text
    assert "No RA" in page and "retroachievements.org/game/None" not in page


def test_add_non_ra_refuses_owned(client):
    with Session(engine) as s:
        s.add(LibraryEntry(game_title="Mario Kart World", system="Nintendo Switch 2",
                           file_name="mkw.nsp", file_path="/roms/mkw.nsp"))
        s.commit()
    r = client.post("/wanted/add", data={"game_title": "MARIO KART WORLD", "system": "Nintendo Switch 2"})
    assert "Already in your library" in r.text


def test_add_ra_wanted_unchanged(client):
    r = client.post("/wanted/add", data={"ra_game_id": "1", "game_title": "Sonic", "system": "Sega Genesis / Mega Drive"})
    assert "Added to Wanted" in r.text
    with Session(engine) as s:
        assert s.exec(select(WantedGame)).one().ra_game_id == 1


def test_non_ra_detail_and_sources_render(client):
    client.post("/wanted/add", data={"game_title": "Mario Kart World", "system": "Nintendo Switch 2"})
    with Session(engine) as s:
        gid = s.exec(select(WantedGame)).one().id
    d = client.get(f"/wanted/{gid}/detail")
    assert d.status_code == 200 and "Not on RA" in d.text
    assert client.get(f"/wanted/{gid}/sources").status_code == 200


# --- hunt ----------------------------------------------------------------------

class _Src:
    source_id = "fakesrc"
    name = "Fake"
    available = True

    def __init__(self, files):
        self.files = files
        self.downloaded = []

    async def search(self, query, system=""):
        return [{"identifier": "coll", "title": "Mario Kart collection"}]

    async def get_files(self, identifier, name_filter=""):
        return [{"name": f, "identifier": identifier} for f in self.files]

    def get_download_url(self, identifier, filename):
        return f"http://fake/{identifier}/{filename}"

    async def download_file(self, url, dest, progress_callback=None):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"switch")
        self.downloaded.append(dest.name)


class _NoRA:
    def __init__(self, *a, **k):
        raise AssertionError("a non-RA hunt must not touch RetroAchievements")


def _seed_hunt(tmp_path, use_review="false"):
    roms, check = tmp_path / "roms", tmp_path / "check"
    roms.mkdir(); check.mkdir()
    with Session(engine) as s:
        for k, v in {"download_dir": str(roms), "check_dir": str(check),
                     "use_review_dir": use_review}.items():   # no RA creds at all
            s.add(AppSetting(key=k, value=v))
        g = WantedGame(game_title="Mario Kart World", system="Nintendo Switch 2")
        s.add(g)
        s.commit()
        s.refresh(g)
        return g.id, check


def test_non_ra_hunt_stages_unverified_for_review(fresh_engine, tmp_path, monkeypatch):
    wid, check = _seed_hunt(tmp_path, use_review="false")   # review forced anyway
    src = _Src(["Mario Kart 8 Deluxe [0100152000022000].nsp",   # all-but-one words: rejected
                "Mario Kart World [01007E0012345000].nsp"])
    monkeypatch.setattr(hunter, "_enabled_srcs", lambda session: [src])
    monkeypatch.setattr(hunter, "RAClient", _NoRA)

    async def _hash(path, system):
        return "abc123", False
    monkeypatch.setattr(hunter, "ra_hash_or_fallback", _hash)

    asyncio.run(hunter.auto_hunt(wid))

    assert src.downloaded == ["Mario Kart World [01007E0012345000].nsp"]
    with Session(engine) as s:
        d = s.exec(select(Download)).one()
        assert d.status == DownloadStatus.pending_approval
        assert d.hash_verified is False and d.ra_game_id is None
        assert d.file_path.startswith(str(check))
        assert [a.result for a in s.exec(select(HuntAttempt)).all()] == ["unverified"]
        assert s.get(WantedGame, wid).status == HuntStatus.verified
        assert s.exec(select(LibraryEntry)).first() is None   # never straight into the library


def test_non_ra_hunt_exhausts_when_no_exact_title(fresh_engine, tmp_path, monkeypatch):
    wid, _ = _seed_hunt(tmp_path)
    src = _Src(["Mario Kart 8 Deluxe.nsp"])
    monkeypatch.setattr(hunter, "_enabled_srcs", lambda session: [src])
    monkeypatch.setattr(hunter, "RAClient", _NoRA)
    asyncio.run(hunter.auto_hunt(wid))
    assert src.downloaded == []
    with Session(engine) as s:
        assert s.get(WantedGame, wid).status == HuntStatus.exhausted


def test_retry_keeps_unverified_attempts(client):
    client.post("/wanted/add", data={"game_title": "Mario Kart World", "system": "Nintendo Switch 2"})
    with Session(engine) as s:
        g = s.exec(select(WantedGame)).one()
        g.status = HuntStatus.exhausted
        s.add(g)
        s.add(HuntAttempt(wanted_game_id=g.id, source_id="x", identifier="i",
                          file_name="wrong.nsp", result="unverified"))
        s.add(HuntAttempt(wanted_game_id=g.id, source_id="x", identifier="i",
                          file_name="broken.nsp", result="download_failed"))
        s.commit()
        gid = g.id
    import app.services.hunter as h

    async def _noop(_):
        return None
    h_orig = h.auto_hunt
    h.auto_hunt = _noop
    try:
        client.post(f"/wanted/{gid}/auto-hunt")
    finally:
        h.auto_hunt = h_orig
    with Session(engine) as s:
        assert [a.result for a in s.exec(select(HuntAttempt)).all()] == ["unverified"]


# --- approval linkage ------------------------------------------------------------

def test_mark_wanted_verified_falls_back_to_title_and_console(fresh_engine):
    with Session(engine) as s:
        s.add(WantedGame(game_title="Mario Kart World", system="Nintendo Switch 2"))
        s.add(WantedGame(game_title="Mario Kart World", system="Nintendo Switch"))
        s.commit()
        w = repository.mark_wanted_verified(s, None, "mario kart world", "Nintendo Switch 2")
        s.commit()
        assert w is not None and w.system == "Nintendo Switch 2"
        rows = {g.system: g.status for g in s.exec(select(WantedGame)).all()}
        assert rows == {"Nintendo Switch 2": HuntStatus.verified, "Nintendo Switch": HuntStatus.hunting}
        assert repository.mark_wanted_verified(s, None, "", "") is None


def test_library_to_wanted_allows_unsupported_platform(client):
    with Session(engine) as s:
        e = LibraryEntry(game_title="Mario Kart World", system="Nintendo Switch 2",
                         file_name="mkw.nsp", file_path="/gone/mkw.nsp", missing=True)
        s.add(e)
        s.commit()
        eid = e.id
    r = client.post(f"/collection/library/{eid}/to-wanted")
    assert r.status_code == 200 and "can't add" not in r.text
    with Session(engine) as s:
        g = s.exec(select(WantedGame)).one()
        assert (g.game_title, g.ra_game_id, g.status) == ("Mario Kart World", None, HuntStatus.hunting)


def test_empty_hunt_logs_warning_with_per_source_diagnostics(fresh_engine, tmp_path, monkeypatch):
    from app.db.models import AppLog
    wid, _ = _seed_hunt(tmp_path)
    src = _Src(["Mario Kart 8 Deluxe.nsp"])
    monkeypatch.setattr(hunter, "_enabled_srcs", lambda session: [src])
    monkeypatch.setattr(hunter, "RAClient", _NoRA)
    asyncio.run(hunter.auto_hunt(wid))
    with Session(engine) as s:
        rows = s.exec(select(AppLog).where(AppLog.message.contains("No downloadable files found"))).all()
    assert len(rows) == 1 and rows[0].level == "warning"
    assert f"{src.source_id}:" in rows[0].message and "missing title words" in rows[0].message


def test_external_search_retries_unaccented_and_logs_why_nothing_fit(fresh_engine, monkeypatch):
    from app.db.models import AppLog
    from app.services import external_hunt
    from app.services.title_utils import significant_terms

    class _Client:
        client_id = "download_client"
        protocols = {"torrent"}

        def __init__(self):
            self.queries = []

        async def search(self, q, system=""):
            self.queries.append(q)
            # Only the accent-free query finds anything — and it's the wrong game.
            return [{"title": "Pokemon Scarlet NSW", "protocol": "torrent"}] if "é" not in q else []

    c = _Client()
    monkeypatch.setattr(external_hunt, "_enabled_client", lambda session: c)
    ok = asyncio.run(external_hunt.submit_external(
        1, set(), significant_terms("Pokémon Pokopia"), set(), "Nintendo Switch 2", "Pokémon Pokopia",
        strict=True))
    assert ok is False
    assert c.queries == ["Pokémon Pokopia", "Pokemon Pokopia"]
    with Session(engine) as s:
        row = s.exec(select(AppLog).where(AppLog.message.contains("no acceptable release"))).one()
    assert row.level == "warning" and "1 release(s)" in row.message and "1 irrelevant" in row.message


# --- file-type guard for unverifiable finds ------------------------------------------

def test_is_dump_file_per_console():
    from app.services import consoles
    assert consoles.is_dump_file("Nintendo Switch 2", "Mario Kart World.xci")
    assert not consoles.is_dump_file("Nintendo Switch 2", "OotGBDemo31.exe")
    assert not consoles.is_dump_file("Nintendo Switch 2", "Zelda.gb")        # other console's format
    assert not consoles.is_dump_file("Nintendo Switch 2", "Zelda.zip")
    assert consoles.is_dump_file("Nintendo Switch 2", "Zelda.zip", allow_archive=True)
    assert consoles.is_dump_file("PlayStation 4", "Game.PKG")
    assert consoles.is_dump_file("Windows PC", "setup.exe")
    # No fixed list: only clearly-not-a-dump types are refused.
    assert consoles.is_dump_file("Game Boy", "Homebrew.gb")
    assert not consoles.is_dump_file("Game Boy", "Homebrew.exe")
    assert not consoles.is_dump_file("Game Boy", "README")


class _ZipSrc(_Src):
    """Serves a zip named after the game whose contents are given by `members`."""
    def __init__(self, files, members):
        super().__init__(files)
        self.members = members

    async def download_file(self, url, dest, progress_callback=None):
        import zipfile
        dest.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(dest, "w") as z:
            for name, data in self.members.items():
                z.writestr(name, data)
        self.downloaded.append(dest.name)


def test_non_ra_hunt_rejects_zip_holding_an_exe(fresh_engine, tmp_path, monkeypatch):
    from app.db.models import AppLog, Download, HuntAttempt
    wid, check = _seed_hunt(tmp_path)
    src = _ZipSrc(["Mario Kart World.zip", "Mario Kart World Setup.exe"],
                  {"OotGBDemo31.exe": b"MZ" * 100, "readme.txt": b"hi"})
    monkeypatch.setattr(hunter, "_enabled_srcs", lambda session: [src])
    monkeypatch.setattr(hunter, "RAClient", _NoRA)
    asyncio.run(hunter.auto_hunt(wid))
    assert src.downloaded == ["Mario Kart World.zip"]      # the bare .exe is never downloaded
    with Session(engine) as s:
        assert s.get(WantedGame, wid).status == HuntStatus.exhausted
        attempts = s.exec(select(HuntAttempt)).all()
        assert [a.result for a in attempts] == ["wrong_type"]
        assert s.exec(select(Download)).all() == []
        assert s.exec(select(AppLog).where(AppLog.message.contains("Rejected Mario Kart World.zip"))).one()
    assert not any(check.rglob("*.exe"))
    # Blocked for this game: a re-hunt doesn't download the same zip again.
    asyncio.run(hunter.auto_hunt(wid))
    assert src.downloaded == ["Mario Kart World.zip"]


def test_non_ra_hunt_extracts_the_dump_not_the_largest_file(fresh_engine, tmp_path, monkeypatch):
    from app.db.models import Download
    wid, check = _seed_hunt(tmp_path)
    src = _ZipSrc(["Mario Kart World.zip"],
                  {"Mario Kart World.xci": b"x" * 10, "bonus_trailer.mp4": b"y" * 1000})
    monkeypatch.setattr(hunter, "_enabled_srcs", lambda session: [src])
    monkeypatch.setattr(hunter, "RAClient", _NoRA)
    asyncio.run(hunter.auto_hunt(wid))
    with Session(engine) as s:
        d = s.exec(select(Download)).one()
        assert d.file_name == "Mario Kart World.xci" and d.hash_verified is False
