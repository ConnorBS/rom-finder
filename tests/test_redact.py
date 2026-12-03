"""API keys/tokens must never reach app_logs or stdout logs.

The original leak: an RA HTTP error's text carries the request URL, whose query
string holds the key (`?z=user&y=<key>`), and that text was logged verbatim.
"""
import json
import logging

from sqlmodel import Session, select, text

from app.db.database import engine
from app.db.models import AppLog, AppSetting
from app.services import logger as applog
from app.services import redact

KEY = "FAKEk3yF0rTest1ngOnly0000000000"
RA_ERR = (f"Client error '404 Not Found' for url 'https://retroachievements.org/API/"
          f"API_GetGameInfoByMD5.php?z=someuser&y={KEY}&m=0123456789abcdef0123456789abcdef'")


def test_query_param_secrets_masked():
    out = redact.redact(RA_ERR, values=[])
    assert KEY not in out
    assert "y=***" in out
    assert "z=someuser" in out and "m=0123456789abcdef0123456789abcdef" in out  # non-secrets kept
    sab = "http://sab:8080/api?output=json&apikey=abcdef123456&mode=history"
    assert redact.redact(sab, values=[]) == "http://sab:8080/api?output=json&apikey=***&mode=history"
    assert "key=***" in redact.redact("https://x/y?key=supersecret1", values=[])


def test_header_and_bearer_masked():
    assert redact.redact("Authorization: Bearer abc.def-ghi_123", values=[]) == "Authorization: Bearer ***"
    assert redact.redact("{'X-Api-Key': 'deadbeefcafe'}", values=[]) == "{'X-Api-Key': '***'}"


def test_configured_value_masked_anywhere():
    out = redact.redact(f"token was {KEY} in a body", values=[KEY])
    assert out == "token was *** in a body"


def test_ordinary_text_untouched():
    for s in ("RA verify failed for Game (USA).chd", "query=mario kart", "Settings saved",
              "Pokémon Pokopia (Nintendo Switch 2)", ""):
        assert redact.redact(s, values=[]) == s
    assert redact.redact(None) is None


def test_short_values_ignored():
    redact.set_secrets(["abc", "", None, "longenough1"])
    assert redact.redact("abc longenough1") == "abc ***"
    redact.set_secrets([])


def test_secret_setting_names():
    for k in ("ra_api_key", "cover_source_steamgriddb_api_key", "romm_api_token",
              "ext_download_client_prowlarr_api_key", "ext_download_client_qbit_password",
              "ext_download_client_sab_api_key"):
        assert redact.is_secret_setting(k), k
    for k in ("ra_username", "download_dir", "romm_url", "catalog_contact"):
        assert not redact.is_secret_setting(k), k


def test_applog_write_is_scrubbed(fresh_engine):
    with Session(engine) as s:
        s.add(AppSetting(key="ra_api_key", value=KEY))
        s.commit()
    redact.refresh_secrets()
    applog.warning("hash", f"RA verify failed for X: {RA_ERR}",
                   {"url": f"https://h/p?y={KEY}", "note": f"raw {KEY}"})
    with Session(engine) as s:
        row = s.exec(select(AppLog)).all()[-1]
    assert KEY not in row.message and KEY not in row.details
    assert json.loads(row.details)["url"] == "https://h/p?y=***"
    redact.set_secrets([])


def test_stdlib_records_scrubbed(caplog):
    redact.install_logging_redaction()
    log = logging.getLogger("test.redact")
    with caplog.at_level(logging.WARNING, logger="test.redact"):
        log.warning("request failed: %s", RA_ERR)
        try:
            raise RuntimeError(RA_ERR)
        except RuntimeError:
            log.exception("boom")
    assert KEY not in caplog.text
    assert "y=***" in caplog.text


def test_migration_scrubs_existing_rows(fresh_engine):
    from app.db.migrations import _m_0029_scrub_log_secrets
    with Session(engine) as s:
        s.add(AppSetting(key="ext_download_client_sab_api_key", value="sabkey987654"))
        s.add(AppLog(level="warning", category="hash", message=f"RA verify failed: {RA_ERR}",
                     details=json.dumps({"err": "sab said sabkey987654 is bad"})))
        s.add(AppLog(level="info", category="search", message="ordinary row", details="{}"))
        s.commit()
        _m_0029_scrub_log_secrets(s)
        s.commit()
        rows = s.exec(select(AppLog)).all()
        assert all(KEY not in r.message for r in rows)
        assert all("sabkey987654" not in r.details for r in rows)
        assert any(r.message == "ordinary row" for r in rows)
    redact.set_secrets([])
