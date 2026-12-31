"""Tests for POST /api/v2/sync/moodle/stored.

Calls the endpoint function directly with a fake DB session and a
monkeypatched process_moodle_link, so no network/MinIO/Moodle is touched.
Run from backend/:  python -m pytest tests/test_moodle_stored_sync.py
Requires JWT_SECRET/SECRET_KEY/MOODLE_LINK_ENCRYPTION_KEY in env (set below
to throwaway test values before importing main).
"""
import os
import sys

os.environ.setdefault("JWT_SECRET", "test-jwt-secret")
os.environ.setdefault("SECRET_KEY", "test-app-secret")
# Keep main.py's import-time MinIO bucket check offline/local in tests.
os.environ.setdefault("MINIO_ENDPOINT", "http://127.0.0.1:9")
os.environ.setdefault("MINIO_ACCESS_KEY", "test")
os.environ.setdefault("MINIO_SECRET_KEY", "test")
for _proxy_var in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
    os.environ.pop(_proxy_var, None)
if "MOODLE_LINK_ENCRYPTION_KEY" not in os.environ:
    from cryptography.fernet import Fernet

    os.environ["MOODLE_LINK_ENCRYPTION_KEY"] = Fernet.generate_key().decode()

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# main.py checks/creates MinIO buckets at import time and only tolerates
# ClientError there; stub boto3 so tests need no object storage.
from unittest.mock import MagicMock

sys.modules.setdefault("boto3", MagicMock())

import pytest
from fastapi import HTTPException

import main

STORED_URL = "https://moodle26.technion.ac.il/calendar/export_execute.php?userid=1&authtoken=test-token"


class FakeQuery:
    def __init__(self, user):
        self._user = user

    def filter(self, *args, **kwargs):
        return self

    def first(self):
        return self._user


class FakeUser:
    def __init__(self, moodle_ics_url):
        self.id = 7
        self.moodle_ics_url = moodle_ics_url


class FakeDB:
    def __init__(self, user):
        self._user = user
        self.rolled_back = False

    def query(self, *args, **kwargs):
        return FakeQuery(self._user)

    def rollback(self):
        self.rolled_back = True

    def commit(self):
        pass


def call(db):
    return main.sync_moodle_stored_link_api(db=db, current_user={"id": 7})


def test_no_saved_link_returns_400(monkeypatch):
    monkeypatch.setattr(main, "process_moodle_link", lambda *a: pytest.fail("must not sync"))
    with pytest.raises(HTTPException) as exc:
        call(FakeDB(FakeUser(None)))
    assert exc.value.status_code == 400
    assert "No saved Moodle" in exc.value.detail


def test_missing_user_returns_400(monkeypatch):
    monkeypatch.setattr(main, "process_moodle_link", lambda *a: pytest.fail("must not sync"))
    with pytest.raises(HTTPException) as exc:
        call(FakeDB(None))
    assert exc.value.status_code == 400


def test_stored_link_decrypted_and_synced(monkeypatch):
    seen = {}

    def fake_process(url, user_id, db):
        seen["url"] = url
        seen["user_id"] = user_id
        return 3

    monkeypatch.setattr(main, "process_moodle_link", fake_process)
    user = FakeUser(main.encrypt_moodle_link(STORED_URL))
    result = call(FakeDB(user))
    assert result == {"status": "success", "synced_count": 3, "link_saved": True}
    assert seen == {"url": STORED_URL, "user_id": 7}
    # The token must never be echoed back to the client.
    assert "test-token" not in str(result)


def test_timeout_maps_to_502_like_pasted_link(monkeypatch):
    def fake_process(url, user_id, db):
        raise main.MoodleFetchError("timeout", "Moodle did not respond in time (moodle26)")

    monkeypatch.setattr(main, "process_moodle_link", fake_process)
    db = FakeDB(FakeUser(main.encrypt_moodle_link(STORED_URL)))
    with pytest.raises(HTTPException) as exc:
        call(db)
    assert exc.value.status_code == 502
    assert exc.value.detail["link_saved"] is True
    assert "timeout" in exc.value.detail["message"]
    assert "test-token" not in str(exc.value.detail)
    assert db.rolled_back


def test_pasted_link_timeout_reports_link_saved(monkeypatch):
    """Pasted link commits before sync; a 502 must carry link_saved=True
    so the UI shows the saved state without a page reload."""
    def fake_process(url, user_id, db):
        raise main.MoodleFetchError("timeout", "Moodle did not respond in time (moodle26)")

    monkeypatch.setattr(main, "process_moodle_link", fake_process)
    user = FakeUser(None)
    db = FakeDB(user)
    req = main.MoodleSyncRequest(ics_url=STORED_URL)
    with pytest.raises(HTTPException) as exc:
        main.sync_moodle_calendar_api(req=req, db=db, current_user={"id": 7})
    assert exc.value.status_code == 502
    assert exc.value.detail["link_saved"] is True
    assert "timeout" in exc.value.detail["message"]
    assert "test-token" not in str(exc.value.detail)
    # Link really was saved (encrypted) despite the failed sync.
    assert user.moodle_ics_url and "test-token" not in user.moodle_ics_url
    assert main.decrypt_moodle_link(user.moodle_ics_url) == STORED_URL
