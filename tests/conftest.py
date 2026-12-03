import os
import sys
import tempfile

import pytest

# Point the app at a throw-away database and audio folder before it is imported.
_TMP = tempfile.mkdtemp(prefix="appmsn-test-")
os.environ["APPMSN_DB"] = os.path.join(_TMP, "test.db")
os.environ["APPMSN_AUDIO"] = os.path.join(_TMP, "audio")
os.environ["APPMSN_BACKUPS"] = os.path.join(_TMP, "backups")
os.environ["APPMSN_STATE"] = _TMP
os.environ["SECRET_KEY"] = "test"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as appmod  # noqa: E402


@pytest.fixture()
def app(monkeypatch):
    # No network, no real speaker: fake the speech engine and the player.
    def fake_synth(text, lang, speed, voice_id, path):
        with open(path, "wb") as f:
            f.write(b"ID3fake")
        return voice_id
    played = []
    monkeypatch.setattr(appmod, "synthesize", fake_synth)
    monkeypatch.setattr(appmod, "FFPLAY", "/usr/bin/true")
    monkeypatch.setattr(appmod._play_queue, "put", lambda item: played.append(item))
    monkeypatch.setattr(appmod, "_player_started", True)
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        for t in ("speeches", "phrases", "schedules", "settings", "api_keys", "users"):
            db.execute(f"DELETE FROM {t}")
        for name, role in (("admin", "admin"), ("user", "user")):
            db.execute("INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, 'now')",
                       (name, appmod.generate_password_hash(PASSWORD, method="pbkdf2:sha256:1000"), role))
    appmod._login_failures.clear()
    appmod.app.config["TESTING"] = True
    appmod.app.played = played
    yield appmod.app


PASSWORD = "secret123"


def login(c, username, password=PASSWORD):
    return c.post("/login", data={"username": username, "password": password})


@pytest.fixture()
def anon(app):
    """A browser that is not logged in."""
    return app.test_client()


@pytest.fixture()
def client(app):
    """Logged in as an admin (can do everything)."""
    c = app.test_client()
    assert login(c, "admin").status_code == 302
    return c


@pytest.fixture()
def user_client(app):
    """Logged in with the normal 'user' role."""
    c = app.test_client()
    assert login(c, "user").status_code == 302
    return c


@pytest.fixture()
def api_key(app):
    key = "tts_testkey"
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        db.execute("INSERT INTO api_keys (name, key_hash, created_at) VALUES ('t', ?, 'now')",
                   (appmod.hash_key(key),))
    return key
