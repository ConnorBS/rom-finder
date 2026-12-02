"""Automation window: automated work is confined to a daily time range; manual work
is never held back and keeps all of its usual activity/progress records.

Time is controlled by replacing `automation_window.now` (the one clock the feature
reads) — nothing here sleeps or depends on the real time of day.
"""
import asyncio
from datetime import datetime, time, timedelta

import pytest
from sqlmodel import Session, select

from app.db.database import engine
from app.db.models import (
    AppLog, Download, DownloadStatus, ExternalDownload, HuntStatus, LibraryEntry, WantedGame,
)
from app.services import activity as activity_store
from app.services import automation_window as aw
from app.services import scheduler
from app.services import settings as app_settings

TASKS = ("scan", "hash", "autodiscover", "verify", "eventsync", "chdcheck")


class Clock:
    def __init__(self, hhmm: str):
        self.set(hhmm)

    def set(self, hhmm: str, days: int = 0):
        h, m = (int(x) for x in hhmm.split(":"))
        self.t = (datetime.now() + timedelta(days=days)).replace(hour=h, minute=m, second=0, microsecond=0)


@pytest.fixture()
def clock(monkeypatch):
    c = Clock("12:00")
    monkeypatch.setattr(aw, "now", lambda: c.t)
    monkeypatch.setattr(scheduler, "_automation_open", None)
    activity_store._tasks.clear()
    return c


def _settings(**kv):
    with Session(engine) as s:
        for k, v in kv.items():
            app_settings.set(s, k, v)


def _window(start, end):
    _settings(automation_window_start=start, automation_window_end=end)


def _only(*enabled, at="04:00"):
    """Enable just the named scheduler tasks (all due at `at`, never run)."""
    for t in TASKS:
        _settings(**{f"sched_{t}_enabled": "true" if t in enabled else "false",
                     f"sched_{t}_time": at, f"sched_{t}_last_run": ""})


def _stub_runners(monkeypatch):
    calls = []
    for name, attr in (("scan", "run_scan"), ("hash", "run_hash_check"),
                       ("autodiscover", "run_autodiscover"), ("verify", "run_verify"),
                       ("eventsync", "run_event_sync"), ("chdcheck", "run_chd_check")):
        async def _stub(should_continue=None, _n=name):
            calls.append((_n, should_continue))
            return {}
        monkeypatch.setattr(scheduler, attr, _stub)
    return calls


def _alert_logs():
    with Session(engine) as s:
        return [(r.level, r.message) for r in s.exec(
            select(AppLog).where(AppLog.level.in_(("warning", "error")))).all()]


def _info_logs(needle):
    with Session(engine) as s:
        return [r.message for r in s.exec(select(AppLog).where(AppLog.level == "info")).all()
                if needle in r.message]


def _tick():
    asyncio.run(scheduler.scheduler_tick())


def _library(tmp_path, n, hashed=False):
    ids = []
    with Session(engine) as s:
        for i in range(n):
            f = tmp_path / f"game{i}.nes"
            f.write_bytes(b"rom%d" % i)
            e = LibraryEntry(game_title=f"G{i}", system="NES", file_name=f.name, file_path=str(f),
                             file_hash=f"h{i}" if hashed else None,
                             hashed_at=datetime.utcnow() + timedelta(days=1) if hashed else None)
            s.add(e); s.flush(); ids.append(e.id)
        s.commit()
    return ids


def _unhashed():
    with Session(engine) as s:
        return len(s.exec(select(LibraryEntry).where(LibraryEntry.file_hash == None)).all())  # noqa: E711


# --------------------------------------------------------------------------- pure

def test_is_open_same_day_and_across_midnight():
    d = datetime(2026, 1, 5)
    at = lambda h, m=0: d.replace(hour=h, minute=m)
    assert aw.is_open(at(9), time(9), time(17)) is True          # start inclusive
    assert aw.is_open(at(16, 59), time(9), time(17)) is True
    assert aw.is_open(at(17), time(9), time(17)) is False         # end exclusive
    assert aw.is_open(at(8, 59), time(9), time(17)) is False
    # 23:00 → 06:00 crosses midnight
    assert aw.is_open(at(23), time(23), time(6)) is True
    assert aw.is_open(at(2), time(23), time(6)) is True
    assert aw.is_open(at(6), time(23), time(6)) is False
    assert aw.is_open(at(12), time(23), time(6)) is False


def test_unset_halfset_malformed_and_zero_length_mean_no_restriction(fresh_engine, clock):
    with Session(engine) as s:
        assert aw.get_window(s) is None
    assert aw.allowed() is True
    for start, end in (("23:00", ""), ("", "06:00"), ("nope", "06:00"), ("05:00", "05:00")):
        _window(start, end)
        clock.set("12:00")
        assert aw.allowed() is True, (start, end)


def test_should_run_catch_up_counts_yesterdays_slot():
    now = datetime(2026, 1, 5, 1, 5)                       # 01:05; slot is 22:00
    ran_before_slot = datetime(2026, 1, 4, 3, 0).isoformat()
    assert scheduler._should_run(ran_before_slot, "22:00", now=now) is False            # as today
    assert scheduler._should_run(ran_before_slot, "22:00", now=now, catch_up=True) is True
    ran_after_slot = datetime(2026, 1, 4, 23, 30).isoformat()
    assert scheduler._should_run(ran_after_slot, "22:00", now=now, catch_up=True) is False


# ---------------------------------------------------------------- scheduler gating

def test_no_window_automated_tasks_run_as_before(fresh_engine, clock, monkeypatch):
    calls = _stub_runners(monkeypatch)
    _only("scan", "hash", "autodiscover", "verify", "eventsync")
    clock.set("12:00")
    _tick()
    assert [n for n, _ in calls] == ["scan", "hash", "autodiscover", "verify", "eventsync"]
    assert _info_logs("Automation window") == []           # feature is invisible when unset
    # ...and a slot that hasn't arrived yet is still not run early (no catch-up).
    calls.clear()
    clock.set("03:00")
    _tick()
    assert calls == []


def test_inside_window_runs(fresh_engine, clock, monkeypatch):
    calls = _stub_runners(monkeypatch)
    _only("scan", "hash")
    _window("01:00", "06:00")
    clock.set("04:30")
    _tick()
    assert [n for n, _ in calls] == ["scan", "hash"]
    # The loop hands the window check to the task so it can stop between items.
    assert all(sc is aw.allowed for _, sc in calls)
    assert _alert_logs() == []


def test_outside_window_defers_quietly_then_runs_when_it_opens(fresh_engine, clock, monkeypatch):
    calls = _stub_runners(monkeypatch)
    _only("scan", "hash", at="14:00")                      # due mid-afternoon, window is overnight
    _window("23:00", "06:00")
    clock.set("14:05")
    for _ in range(5):
        _tick()
        clock.t += timedelta(minutes=1)
    assert calls == []                                     # deferred, not started
    with Session(engine) as s:                             # ...and not dropped: still un-stamped
        assert app_settings.get(s, "sched_scan_last_run") == ""
        assert app_settings.get(s, "sched_hash_last_run") == ""
    assert _alert_logs() == []                             # nothing at warning/error
    assert len(_info_logs("Automation window closed")) == 1   # one line, not one per tick
    assert "23:00" in _info_logs("Automation window closed")[0]

    clock.set("23:00")                                     # window opens → deferred work runs
    _tick()
    assert [n for n, _ in calls] == ["scan", "hash"]
    assert len(_info_logs("Automation window open")) == 1
    assert _alert_logs() == []


def test_window_crossing_midnight(fresh_engine, clock, monkeypatch):
    calls = _stub_runners(monkeypatch)
    _only("hash", at="04:00")
    _window("23:00", "06:00")
    clock.set("12:00")
    _tick()
    assert calls == []                                     # midday: outside
    clock.set("02:00", days=1)
    _tick()
    assert [n for n, _ in calls] == ["hash"]               # 02:00: inside (catch-up of the 04:00 slot)


def test_late_slot_still_runs_after_midnight_when_window_opens(fresh_engine, clock, monkeypatch):
    """A 22:00 task with a 01:00–06:00 window comes due while closed and must survive
    midnight (today's 22:00 hasn't happened yet at 01:00)."""
    calls = _stub_runners(monkeypatch)
    _only("hash", at="22:00")
    _settings(sched_hash_last_run=(datetime.now() - timedelta(days=3)).isoformat())
    _window("01:00", "06:00")
    clock.set("22:30")
    _tick()
    assert calls == []
    clock.set("01:00", days=1)
    _tick()
    assert [n for n, _ in calls] == ["hash"]


# ------------------------------------------------------------------ manual paths

def test_run_now_outside_window_runs_with_its_usual_activity_record(client, clock, monkeypatch, tmp_path):
    _window("23:00", "06:00")
    clock.set("12:00")
    assert aw.allowed() is False
    ids = _library(tmp_path, 3)

    async def _hash(path, system):
        return "hash-" + path.name, True
    monkeypatch.setattr(scheduler, "ra_hash_or_fallback", _hash)

    r = client.post("/scheduler/run/hash")
    assert r.status_code == 200
    assert "3 hashed" in r.text
    assert "window" not in r.text.lower()                  # no "outside the schedule" notice
    assert _unhashed() == 0
    with Session(engine) as s:
        assert app_settings.get(s, "sched_hash_last_run") != ""
    # The usual progress tracker (tray batch + per-card overlay ids) was created and
    # ran to completion, exactly as it does with no window.
    batch = activity_store._tasks["sched-hash-batch"]
    assert batch.total == 3 and batch.completed == 3 and batch.task_type == "rehash"
    assert batch.entry_ids == set(ids)
    # Its normal info log row is still written; nothing mentions the window.
    assert _info_logs("Hash check")
    assert _info_logs("Automation window") == []
    assert [m for _, m in _alert_logs() if "window" in m.lower()] == []


def test_manual_hunt_outside_window_runs_with_progress_card(fresh_engine, clock, monkeypatch, tmp_path):
    import test_hunt_progress as hp
    _window("23:00", "06:00")
    clock.set("12:00")
    assert aw.allowed() is False
    wid = hp._seed(tmp_path)
    hp._FakeRA.match_id = None
    src = hp._patch(monkeypatch, file_hash="aacc11")

    asyncio.run(hp.hunter.auto_hunt(wid))                  # what every Hunt button backgrounds

    with Session(engine) as s:
        d = s.exec(select(Download)).one()                 # the live progress card, promoted
        assert d.status == DownloadStatus.pending_approval and d.hash_verified
        assert s.get(WantedGame, wid).status == HuntStatus.verified
    assert src.progress_seen == [0.5]                      # real progress callback fired
    assert [m for _, m in _alert_logs() if "window" in m.lower()] == []


def test_hunt_endpoints_outside_window_start_the_hunt(client, clock, monkeypatch):
    import app.services.hunter as hunter_mod
    _window("23:00", "06:00")
    clock.set("12:00")
    calls = []
    monkeypatch.setattr(hunter_mod, "auto_hunt", lambda game_id: calls.append(game_id))

    r = client.post("/api/wanted", json={"ra_game_id": 1234, "game_title": "Some Game",
                                         "system": "NES", "system_id": 7, "hunt": True})
    body = r.json()
    assert body["status"] == "added" and body["hunting"] is True
    assert calls == [body["id"]]

    r = client.post(f"/wanted/{body['id']}/auto-hunt")     # the Wanted page's Hunt button
    assert r.status_code == 200 and "window" not in r.text.lower()
    assert calls == [body["id"], body["id"]]


def test_manual_batch_is_never_cut_short(fresh_engine, clock, monkeypatch, tmp_path):
    """Called the way every manual path calls it (no should_continue), a batch runs to
    the end even though the window is closed the whole time."""
    _window("23:00", "06:00")
    clock.set("12:00")
    _library(tmp_path, 4)

    async def _hash(path, system):
        return "h-" + path.name, True
    monkeypatch.setattr(scheduler, "ra_hash_or_fallback", _hash)
    res = asyncio.run(scheduler.run_hash_check())
    assert res["hashed"] == 4 and "interrupted" not in res


# ------------------------------------------------- in-progress job when it closes

def test_automated_batch_stops_between_items_and_resumes_next_window(fresh_engine, clock, monkeypatch, tmp_path):
    _only("hash", at="04:00")
    _window("23:00", "06:00")
    _library(tmp_path, 4)
    clock.set("05:58")
    hashed_names = []

    async def _hash(path, system):
        hashed_names.append(path.name)
        clock.t += timedelta(minutes=1)                    # each file takes a minute
        return "h-" + path.name, True
    monkeypatch.setattr(scheduler, "ra_hash_or_fallback", _hash)

    _tick()                                                # 05:58, 05:59 hashed; 06:00 = closed
    assert len(hashed_names) == 2                          # the in-flight file finished, then it stopped
    assert _unhashed() == 2                                # the rest are still pending
    with Session(engine) as s:
        assert app_settings.get(s, "sched_hash_last_run") == ""   # not stamped → still due
    assert activity_store._tasks["sched-hash-batch"].done is True  # tray batch closed, not stuck
    assert _info_logs("Hash check paused")
    assert _alert_logs() == []

    clock.set("12:00")
    _tick()                                                # closed: nothing moves
    assert len(hashed_names) == 2 and _unhashed() == 2

    clock.set("23:00")
    _tick()                                                # next window: the remainder runs
    assert len(hashed_names) == 4 and _unhashed() == 0
    with Session(engine) as s:
        assert app_settings.get(s, "sched_hash_last_run") != ""
    assert _alert_logs() == []


def test_interrupted_scan_remembers_and_resumes_its_new_roms(fresh_engine, clock, monkeypatch, tmp_path):
    roms = tmp_path / "roms"
    (roms / "NES").mkdir(parents=True)
    for i in range(3):
        (roms / "NES" / f"Game {i}.nes").write_bytes(b"x%d" % i)
    _settings(download_dir=str(roms), covers_dir_readonly="true")
    from app.services.library_roots import ensure_primary_and_backfill
    with Session(engine) as s:
        ensure_primary_and_backfill(s)

    async def _hash(path, system):
        return "h-" + path.name, True
    monkeypatch.setattr(scheduler, "ra_hash_or_fallback", _hash)

    answers = iter([True, False])                          # allow one file, then "window closed"
    res = asyncio.run(scheduler.run_scan(should_continue=lambda: next(answers, False)))
    assert res["added"] == 3 and res["hashed"] == 1 and res["interrupted"] is True
    assert _unhashed() == 2
    with Session(engine) as s:
        assert app_settings.get(s, "sched_scan_last_run") == ""
        assert len(app_settings.get_json(s, "sched_scan_resume_ids", [])) == 3

    res = asyncio.run(scheduler.run_scan(should_continue=lambda: True))   # next window
    assert res["added"] == 0 and res["hashed"] == 2 and "interrupted" not in res
    assert _unhashed() == 0
    with Session(engine) as s:
        assert app_settings.get(s, "sched_scan_last_run") != ""
        assert app_settings.get_json(s, "sched_scan_resume_ids", None) == []
    assert _alert_logs() == []


def test_ra_verify_pass_stops_between_lookups(fresh_engine, clock, monkeypatch, tmp_path):
    from app.services import ra_verify

    class _RA:
        def __init__(self, *a, **k): pass
        async def lookup_hash(self, h):
            return None
    monkeypatch.setattr(ra_verify, "RAClient", _RA)
    _settings(ra_username="u", ra_api_key="k")
    _library(tmp_path, 3, hashed=True)

    answers = iter([True, False])
    res = asyncio.run(scheduler.run_verify(should_continue=lambda: next(answers, False)))
    assert res["checked"] == 1 and res["remaining"] == 2 and res["interrupted"] is True
    with Session(engine) as s:
        assert app_settings.get(s, "sched_verify_last_run") == ""

    res = asyncio.run(scheduler.run_verify())              # manual Run now: runs to the end
    assert res["checked"] == 2 and res["remaining"] == 0 and "interrupted" not in res
    with Session(engine) as s:
        assert app_settings.get(s, "sched_verify_last_run") != ""


def test_finished_external_download_ingest_waits_for_window(fresh_engine, clock, monkeypatch, tmp_path):
    import test_external_poll as ep
    content = tmp_path / "qbit" / "Game"
    content.mkdir(parents=True)
    (content / "Test Game (USA).nes").write_bytes(b"rom")
    fake = ep._FakeClient(content)
    ep.client_registry.register(fake)
    try:
        wid, dlid, eid = ep._seed(tmp_path, accepted={"aacc11"})
        ep._patch_ra(monkeypatch, file_hash="aacc11", matched_id=None)
        _only()                                            # no daily tasks; just the poll
        _window("23:00", "06:00")
        with Session(engine) as s:                         # long past the stall limit
            ext = s.get(ExternalDownload, eid)
            ext.progress = 1.0
            ext.updated_at = datetime.utcnow() - timedelta(minutes=600)
            s.add(ext); s.commit()

        clock.set("12:00")
        _tick()                                            # closed: download is done, ingest waits
        with Session(engine) as s:
            assert s.get(ExternalDownload, eid).status == "downloading"   # not failed as "stalled"
            assert s.get(Download, dlid).status == DownloadStatus.downloading
            assert s.get(WantedGame, wid).status == HuntStatus.awaiting_external
        assert (content / "Test Game (USA).nes").exists()
        assert _alert_logs() == []

        clock.set("23:00")
        _tick()                                            # open: ingested + verified
        with Session(engine) as s:
            assert s.get(ExternalDownload, eid).status == "verified"
            assert s.get(Download, dlid).status == DownloadStatus.pending_approval
            assert s.get(WantedGame, wid).status == HuntStatus.verified
    finally:
        ep.client_registry.unregister("download_client")


# ------------------------------------------------------------ status + settings

def test_api_status_automation_shape(client, clock):
    clock.set("12:00")
    a = client.get("/api/status").json()["automation"]
    assert a == {"window_start": "", "window_end": "", "configured": False, "allowed": True,
                 "now": clock.t.isoformat(), "next_open": None, "next_close": None}

    _window("23:00", "06:00")
    a = client.get("/api/status").json()["automation"]
    assert a["configured"] is True and a["allowed"] is False
    assert (a["window_start"], a["window_end"]) == ("23:00", "06:00")
    assert a["next_open"] == clock.t.replace(hour=23).isoformat()
    assert a["next_close"] == (clock.t + timedelta(days=1)).replace(hour=6).isoformat()

    clock.set("02:00")
    a = client.get("/api/status").json()["automation"]
    assert a["allowed"] is True
    assert a["next_close"] == clock.t.replace(hour=6).isoformat()
    assert a["next_open"] == clock.t.replace(hour=23).isoformat()


def _form(**extra):
    data = {}
    for t in ("scan", "hash", "autodiscover", "verify", "eventsync"):
        data[f"sched_{t}_enabled"] = "true"
        data[f"sched_{t}_time"] = "04:00"
    data["sched_chdcheck_time"] = "04:30"
    data.update(extra)
    return data


def test_settings_round_trip_on_scheduler_page(client, clock):
    page = client.get("/scheduler").text
    assert 'name="automation_window_start"' in page and 'name="automation_window_end"' in page
    assert "No restriction" in page

    r = client.post("/scheduler/save", data=_form(automation_window_start="23:00", automation_window_end="06:00"))
    assert "Schedule saved" in r.text
    with Session(engine) as s:
        assert app_settings.get(s, "automation_window_start") == "23:00"
        assert app_settings.get(s, "automation_window_end") == "06:00"
    page = client.get("/scheduler").text
    assert 'value="23:00"' in page and 'value="06:00"' in page
    assert "Waiting" in page                               # 12:00 is outside 23:00–06:00

    # Half a window is rejected and nothing changes.
    r = client.post("/scheduler/save", data=_form(automation_window_start="08:00", automation_window_end=""))
    assert "Nothing was saved" in r.text
    with Session(engine) as s:
        assert app_settings.get(s, "automation_window_start") == "23:00"

    # Clearing both removes the restriction.
    r = client.post("/scheduler/save", data=_form(automation_window_start="", automation_window_end=""))
    assert "Schedule saved" in r.text
    with Session(engine) as s:
        assert app_settings.get(s, "automation_window_start") == ""
        assert app_settings.get(s, "automation_window_end") == ""
    assert aw.allowed() is True


def test_defaults_are_seeded_unrestricted(client):
    assert app_settings.DEFAULT_SETTINGS["automation_window_start"] == ""
    assert app_settings.DEFAULT_SETTINGS["automation_window_end"] == ""
    with Session(engine) as s:
        assert aw.get_window(s) is None
