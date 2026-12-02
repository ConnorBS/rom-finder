"""RomM scan hook (services/romm.py): off = no HTTP, on = the documented scan request
(URL, Bearer token, ScanPayload), bursts coalesce into one request per platform, a RomM
failure never reaches the caller, and /api/status.romm reports the state. HTTP is mocked
with httpx.MockTransport — nothing here talks to a real RomM."""
import asyncio
import json

import httpx
import pytest
from sqlmodel import Session

from app.services import romm
from app.services import settings as app_settings

PLATFORMS = [
    {"id": 7, "slug": "ps2", "fs_slug": "Sony Playstation 2"},
    {"id": 3, "slug": "nes", "fs_slug": "nes"},
]


@pytest.fixture()
def fake_romm(monkeypatch):
    """Route romm.py's httpx client to an in-memory RomM; returns the request log."""
    calls: list[httpx.Request] = []
    state = {"platforms_status": 200, "scan_status": 202}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/api/platforms":
            return httpx.Response(state["platforms_status"], json=PLATFORMS)
        return httpx.Response(state["scan_status"], json={"task_id": "t1", "status": "queued"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        romm.httpx, "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    monkeypatch.setattr(romm, "QUIET_SECONDS", 0.05)
    romm._pending.clear()
    romm._first_pending_at = None
    romm._timer = None
    romm._busy_retries = 0
    yield calls, state
    romm._pending.clear()
    romm._first_pending_at = None
    romm._timer = None


def _configure(engine, enabled="true", url="http://romm.test:8080/", token="rmm_secret"):
    with Session(engine) as s:
        app_settings.set(s, "romm_enabled", enabled)
        app_settings.set(s, "romm_url", url)
        app_settings.set(s, "romm_api_token", token)


def _burst(*folders, wait=0.3):
    async def go():
        for f in folders:
            romm.request_scan(f)
            await asyncio.sleep(0)
        await asyncio.sleep(wait)
    asyncio.run(go())


def _scans(calls):
    return [json.loads(c.content) for c in calls if c.url.path == "/api/tasks/scan"]


def test_disabled_makes_no_http_and_logs_nothing(fresh_engine, fake_romm):
    from sqlmodel import select
    from app.db.models import AppLog
    calls, _ = fake_romm
    _configure(fresh_engine, enabled="false")
    _burst("nes")
    assert calls == []
    assert romm._pending == {}
    with Session(fresh_engine) as s:
        assert s.exec(select(AppLog)).all() == []


@pytest.mark.parametrize("url,token", [("", "tok"), ("http://romm.test", "")])
def test_unconfigured_makes_no_http(fresh_engine, fake_romm, url, token):
    calls, _ = fake_romm
    _configure(fresh_engine, url=url, token=token)
    _burst("nes")
    assert calls == []


def test_enabled_sends_scan_for_matched_platform(fresh_engine, fake_romm):
    calls, _ = fake_romm
    _configure(fresh_engine)
    _burst("sony playstation 2")          # fs_slug match is case-insensitive

    assert [(c.method, str(c.url)) for c in calls] == [
        ("GET", "http://romm.test:8080/api/platforms"),
        ("POST", "http://romm.test:8080/api/tasks/scan"),
    ]
    for c in calls:
        assert c.headers["authorization"] == "Bearer rmm_secret"
    assert calls[1].headers["content-type"] == "application/json"
    assert _scans(calls) == [{"type": "quick", "platforms": [7]}]

    with Session(fresh_engine) as s:
        st = romm.romm_status(s)
    assert st["last_result"] == "ok" and st["last_error"] is None and st["last_request"]


def test_unknown_folder_falls_back_to_new_platforms_scan(fresh_engine, fake_romm):
    calls, _ = fake_romm
    _configure(fresh_engine)
    _burst("nes", "Sega Dreamcast")
    assert _scans(calls) == [{"type": "quick", "platforms": [3]}, {"type": "new_platforms"}]


def test_burst_coalesces_to_one_request_per_platform(fresh_engine, fake_romm):
    calls, _ = fake_romm
    _configure(fresh_engine)
    _burst(*(["nes"] * 20 + ["Sony Playstation 2"] * 20 + ["NES"] * 5))
    assert sum(1 for c in calls if c.url.path == "/api/platforms") == 1
    assert _scans(calls) == [{"type": "quick", "platforms": [3, 7]}]


def test_quiet_period_restarts_on_each_new_file(fresh_engine, fake_romm, monkeypatch):
    calls, _ = fake_romm
    _configure(fresh_engine)
    monkeypatch.setattr(romm, "QUIET_SECONDS", 0.2)

    async def go():
        for _ in range(4):                 # 0.4s of activity, never 0.2s quiet
            romm.request_scan("nes")
            await asyncio.sleep(0.1)
            assert calls == []
        await asyncio.sleep(0.4)
    asyncio.run(go())
    assert len(_scans(calls)) == 1


@pytest.mark.parametrize("failing", ["platforms_status", "scan_status"])
def test_romm_error_does_not_propagate(fresh_engine, fake_romm, failing):
    from sqlmodel import select
    from app.db.models import AppLog
    calls, state = fake_romm
    state[failing] = 500
    _configure(fresh_engine)
    _burst("nes")                          # must not raise
    assert calls
    with Session(fresh_engine) as s:
        st = romm.romm_status(s)
        logs = s.exec(select(AppLog).where(AppLog.category == "romm")).all()
    assert st["last_result"] == "error" and "500" in st["last_error"]
    assert [l.level for l in logs] == ["warning"]
    assert "rmm_secret" not in json.dumps([l.message + l.details for l in logs])


def test_unreachable_romm_does_not_propagate(fresh_engine, monkeypatch):
    def handler(request):
        raise httpx.ConnectError("connection refused")
    real_client = httpx.AsyncClient
    monkeypatch.setattr(romm.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(romm, "QUIET_SECONDS", 0.05)
    _configure(fresh_engine)
    _burst("nes")
    with Session(fresh_engine) as s:
        assert romm.romm_status(s)["last_result"] == "error"


def test_paths_resolve_to_on_disk_console_folder(fresh_engine, fake_romm, tmp_path):
    """The folder sent is the top-level folder under the library root (what RomM sees),
    not rom-finder's system name; files outside every root are ignored."""
    from app.db.models import LibraryRoot
    calls, _ = fake_romm
    _configure(fresh_engine)
    root = tmp_path / "roms"
    with Session(fresh_engine) as s:
        s.add(LibraryRoot(path=str(root), label="Main", is_primary=True, position=0,
                          folder_map=json.dumps({"Sony Playstation 2": "PlayStation 2"})))
        s.commit()

    async def go():
        romm.request_scan_for_paths([
            str(root / "Sony Playstation 2" / "sub" / "Game (USA).chd"),
            str(tmp_path / "rom-check" / "nes" / "staged.nes"),     # review dir — not a root
            str(root / "loose.nes"),                                # no console folder
        ])
        await asyncio.sleep(0.3)
    asyncio.run(go())
    assert _scans(calls) == [{"type": "quick", "platforms": [7]}]


def test_delete_file_endpoint_requests_scan(client, monkeypatch, tmp_path):
    """Call-site wiring: deleting a ROM file from a library root queues its console folder."""
    from sqlmodel import select
    from app.db.database import engine
    from app.db.models import LibraryEntry, LibraryRoot
    queued: list[str] = []
    monkeypatch.setattr(romm, "_enqueue", lambda loop, folders: queued.extend(folders))
    rom = tmp_path / "roms" / "Sony Playstation 2" / "Game.iso"
    rom.parent.mkdir(parents=True)
    rom.write_bytes(b"x")
    with Session(engine) as s:
        _configure(engine)
        for r in s.exec(select(LibraryRoot)).all():
            s.delete(r)
        app_settings.set(s, "download_dir", str(tmp_path / "roms"))
        s.add(LibraryRoot(path=str(tmp_path / "roms"), label="Main", is_primary=True, position=0))
        e = LibraryEntry(game_title="Game", system="PlayStation 2", file_name="Game.iso", file_path=str(rom))
        s.add(e)
        s.commit()
        lid = e.id
    r = client.post(f"/collection/library/{lid}/delete?delete_file=true")
    assert r.status_code == 200
    assert not rom.exists()
    assert queued == ["Sony Playstation 2"]


def test_approve_from_pending_requests_scan_of_library_folder(client, monkeypatch, tmp_path):
    """Call-site wiring: a review-staged download only reaches the library on approval,
    so that move (not the staging) is what queues the scan — with the on-disk folder."""
    from app.db.database import engine
    from app.db.models import Download, DownloadStatus
    queued: list[str] = []
    monkeypatch.setattr(romm, "_enqueue", lambda loop, folders: queued.extend(folders))
    roms, review = tmp_path / "roms", tmp_path / "rom-check"
    (review / "PlayStation").mkdir(parents=True)
    src = review / "PlayStation" / "Mort (USA).chd"
    src.write_bytes(b"x")
    with Session(engine) as s:
        _configure(engine)
        app_settings.set(s, "download_dir", str(roms))
        app_settings.set(s, "check_dir", str(review))
        d = Download(game_title="Mort", system="PlayStation", file_name=src.name, file_path=str(src),
                     source_url="http://x/y", source_id="archive_org", archive_identifier="x",
                     status=DownloadStatus.pending_approval, file_hash="abc", hash_verified=True)
        s.add(d)
        s.commit()
        did = d.id
    assert client.post(f"/downloads/{did}/approve").status_code == 200
    landed = list(roms.rglob("Mort (USA).chd"))
    assert len(landed) == 1
    assert queued == [landed[0].parent.name]


def test_move_requests_scan_of_source_and_destination_folders(client, monkeypatch, tmp_path):
    from app.db.database import engine
    from app.db.models import LibraryEntry, LibraryRoot
    queued: list[str] = []
    monkeypatch.setattr(romm, "_enqueue", lambda loop, folders: queued.extend(folders))
    a, b = tmp_path / "a", tmp_path / "b"
    rom = a / "psx" / "Game.chd"
    rom.parent.mkdir(parents=True)
    b.mkdir()
    rom.write_bytes(b"x")
    with Session(engine) as s:
        _configure(engine)
        app_settings.set(s, "download_dir", str(a))
        from app.services import library_roots
        library_roots.reconcile_primary_path(s)
        dest = LibraryRoot(path=str(b), label="B", position=1,
                           folder_map=json.dumps({"Sony Playstation": "PlayStation"}))
        s.add(dest)
        e = LibraryEntry(game_title="Game", system="PlayStation", file_name="Game.chd",
                         file_path=str(rom), root_id=library_roots.primary_root(s).id)
        s.add(e)
        s.commit()
        lid, dest_id = e.id, dest.id
    r = client.post(f"/collection/library/{lid}/move", data={"dest_root_id": dest_id})
    assert r.status_code == 200 and r.headers.get("HX-Refresh") == "true"
    assert (b / "Sony Playstation" / "Game.chd").exists()
    assert sorted(queued) == ["Sony Playstation", "psx"]


def test_status_reports_romm_section(client):
    from app.db.database import engine
    body = client.get("/api/status").json()
    assert body["romm"] == {
        "enabled": False, "configured": False, "url": "", "pending_folders": [],
        "last_request": None, "last_result": None, "last_error": None,
    }
    _configure(engine)
    st = client.get("/api/status").json()["romm"]
    assert st["enabled"] is True and st["configured"] is True
    assert st["url"] == "http://romm.test:8080"   # shown normalized
    assert "rmm_secret" not in json.dumps(st)


def test_settings_page_saves_romm_fields(client):
    from app.db.database import engine
    page = client.get("/settings")
    assert page.status_code == 200 and 'name="romm_api_token"' in page.text
    with Session(engine) as s:
        dd = app_settings.get(s, "download_dir")
        cd = app_settings.get(s, "check_dir")
    r = client.post("/settings", data={
        "download_dir": dd, "check_dir": cd,
        "romm_enabled": "true", "romm_url": " http://romm.test:8080/ ", "romm_api_token": " tok ",
    })
    assert r.status_code == 200
    with Session(engine) as s:
        assert app_settings.get_bool(s, "romm_enabled") is True
        assert app_settings.get(s, "romm_url") == "http://romm.test:8080"
        assert app_settings.get(s, "romm_api_token") == "tok"


def test_busy_romm_is_retried_not_dropped(fresh_engine, fake_romm, monkeypatch):
    """409 = RomM is mid-scan: keep the folders and ask again, then succeed."""
    calls, state = fake_romm
    monkeypatch.setattr(romm, "RETRY_SECONDS", 0.2)
    _configure(fresh_engine)
    state["scan_status"] = 409

    async def go():
        romm.request_scan("nes")
        await asyncio.sleep(0.15)                      # first attempt → 409
        assert romm._pending == {"nes": "nes"}         # still queued, not dropped
        with Session(fresh_engine) as s:
            assert romm.romm_status(s)["last_result"] == "busy"
        state["scan_status"] = 202                     # RomM's scan finished
        await asyncio.sleep(0.4)
    asyncio.run(go())

    assert _scans(calls) == [{"type": "quick", "platforms": [3]}] * 2
    assert romm._pending == {} and romm._busy_retries == 0
    with Session(fresh_engine) as s:
        st = romm.romm_status(s)
    assert st["last_result"] == "ok" and st["last_error"] is None


def test_busy_romm_gives_up_after_max_retries(fresh_engine, fake_romm, monkeypatch):
    calls, state = fake_romm
    monkeypatch.setattr(romm, "RETRY_SECONDS", 0.02)
    monkeypatch.setattr(romm, "MAX_BUSY_RETRIES", 2)
    _configure(fresh_engine)
    state["scan_status"] = 409
    _burst("nes", wait=0.6)
    assert len(_scans(calls)) == 3                     # first try + 2 retries
    assert romm._pending == {}
    with Session(fresh_engine) as s:
        st = romm.romm_status(s)
    assert st["last_result"] == "error" and "gave up" in st["last_error"]


@pytest.mark.parametrize("typed,stored", [
    ("romm.example.test", "https://romm.example.test"),
    ("  romm.example.test/ ", "https://romm.example.test"),
    ("http://192.168.0.5:8080/", "http://192.168.0.5:8080"),
    ("https://romm.example.test", "https://romm.example.test"),
    ("", ""),
])
def test_url_without_scheme_defaults_to_https(typed, stored):
    assert romm.normalize_url(typed) == stored


def test_schemeless_stored_url_still_works(fresh_engine, fake_romm):
    """A URL saved before the scheme default existed must not break the hook."""
    calls, _ = fake_romm
    _configure(fresh_engine, url="romm.test")
    _burst("nes")
    assert str(calls[0].url) == "https://romm.test/api/platforms"
