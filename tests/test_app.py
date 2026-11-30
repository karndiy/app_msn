from datetime import datetime

import pytest

import app as appmod
from mqtt_sub import parse_payload


def sch(**kw):
    row = {"enabled": 1, "time": "08:00", "days": "01234", "on_date": None, "last_run": None}
    row.update(kw)
    return row


# ---------- pages ----------
@pytest.mark.parametrize("path", ["/", "/history", "/keys", "/settings", "/phrases", "/schedule"])
def test_pages_render(client, path):
    assert client.get(path).status_code == 200


def test_health(client):
    data = client.get("/api/health").get_json()
    assert data["ok"] is True and "player" in data


# ---------- speaking ----------
def test_web_speak_with_voice_and_repeat(client, app):
    r = client.post("/speak", json={"text": "สวัสดี", "lang": "th", "voice": "male", "repeat": 3})
    assert r.status_code == 201
    assert r.get_json()["voice"] == "th-TH-NiwatNeural"
    assert len(app.played) == 3  # chime off: just the message, 3 times


def test_repeat_out_of_range(client):
    r = client.post("/speak", json={"text": "hi", "lang": "en", "repeat": 9})
    assert r.status_code == 400


def test_api_requires_key(client, api_key):
    assert client.post("/api/speak", json={"text": "hi"}).status_code == 401
    r = client.post("/api/speak", json={"text": "hi", "lang": "en"}, headers={"X-API-Key": api_key})
    assert r.status_code == 201 and r.get_json()["source"] == "api"


def test_replay_and_delete(client, app):
    sid = client.post("/speak", json={"text": "again", "lang": "en"}).get_json()["id"]
    app.played.clear()
    assert client.post(f"/player/replay/{sid}").status_code == 200
    assert len(app.played) == 1
    assert client.post(f"/delete/{sid}").status_code == 302
    assert client.post(f"/player/replay/{sid}").status_code == 404


# ---------- quiet hours & chime ----------
@pytest.mark.parametrize("start,end,hm,quiet", [
    ("22:00", "07:00", "23:30", True), ("22:00", "07:00", "06:59", True),
    ("22:00", "07:00", "07:00", False), ("12:00", "13:00", "12:30", True),
    ("12:00", "13:00", "13:30", False), ("08:00", "08:00", "08:00", False),
])
def test_quiet_hours(start, end, hm, quiet):
    s = {"quiet_enabled": True, "quiet_start": start, "quiet_end": end}
    now = datetime.strptime(f"2026-01-05 {hm}", "%Y-%m-%d %H:%M")
    assert appmod.in_quiet_hours(s, now) is quiet


def test_quiet_hours_blocks_server_play(client, app, monkeypatch):
    monkeypatch.setattr(appmod, "in_quiet_hours", lambda s, now=None: True)
    client.post("/speak", json={"text": "shh", "lang": "en"})
    assert app.played == []


def test_chime_is_queued_before_message(client, app, monkeypatch):
    monkeypatch.setattr(appmod, "chime_file", lambda name: "/tmp/chime.mp3" if name != "none" else None)
    with app.app_context():
        appmod.save_settings({"chime": "dingdong"})
    client.post("/speak", json={"text": "hello", "lang": "en", "repeat": 2})
    assert [p[1] for p in app.played][0::2] == ["/tmp/chime.mp3"] * 2


# ---------- phrases ----------
def test_phrase_create_and_speak(client):
    client.post("/phrases", data={"label": "Lunch", "text": "พักเที่ยง", "lang": "th", "voice": "female"})
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        pid = db.execute("SELECT id FROM phrases").fetchone()[0]
    r = client.post(f"/phrases/{pid}/speak")
    assert r.status_code == 201 and r.get_json()["source"] == "phrase"
    assert b"Lunch" in client.get("/").data


# ---------- schedules ----------
def test_schedule_due_logic():
    mon_8 = datetime(2026, 11, 30, 8, 0)  # a Monday
    assert appmod.schedule_is_due(sch(), mon_8)
    assert not appmod.schedule_is_due(sch(days="56"), mon_8)
    assert not appmod.schedule_is_due(sch(time="08:01"), mon_8)
    assert not appmod.schedule_is_due(sch(last_run="2026-11-30 08:00"), mon_8)
    assert appmod.schedule_is_due(sch(on_date="2026-11-30", days="0123456"), mon_8)
    assert not appmod.schedule_is_due(sch(on_date="2026-12-01"), mon_8)
    assert not appmod.schedule_is_due(sch(enabled=0), mon_8)


def test_next_run():
    fri_9 = datetime(2026, 12, 4, 9, 0)
    assert appmod.next_run(sch(), fri_9) == datetime(2026, 12, 7, 8, 0)  # next Monday
    assert appmod.next_run(sch(on_date="2026-12-01"), fri_9) is None


def test_scheduler_runs_once_and_disables_one_time(client):
    client.post("/schedule", data={"text": "Bell", "lang": "en", "time": "08:00", "mode": "once",
                                   "on_date": "2026-11-30"})
    now = datetime(2026, 11, 30, 8, 0, 5)
    appmod.scheduler_tick(now)
    appmod.scheduler_tick(now)  # same minute: must not run twice
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        assert db.execute("SELECT COUNT(*) FROM speeches WHERE source='schedule'").fetchone()[0] == 1
        assert db.execute("SELECT enabled FROM schedules").fetchone()[0] == 0


def test_schedule_form_validation(client):
    client.post("/schedule", data={"text": "x", "lang": "en", "time": "25:00", "mode": "repeat",
                                   "days": ["0"]})
    client.post("/schedule", data={"text": "x", "lang": "en", "time": "08:00", "mode": "repeat"})
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        assert db.execute("SELECT COUNT(*) FROM schedules").fetchone()[0] == 0


# ---------- cleanup ----------
def test_cleanup_old(client, app):
    client.post("/speak", json={"text": "old", "lang": "en"})
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        db.execute("UPDATE speeches SET created_at = '2020-01-01T00:00:00'")
    client.post("/speak", json={"text": "new", "lang": "en"})
    with app.app_context():
        assert appmod.cleanup_old(appmod.get_db(), 30) == 1
        assert appmod.get_db().execute("SELECT COUNT(*) FROM speeches").fetchone()[0] == 1


# ---------- MQTT payloads ----------
def test_mqtt_payloads():
    assert parse_payload("สวัสดี".encode())["kind"] == "tts"
    assert parse_payload(b"https://x.com/a.mp4")["kind"] == "video"
    assert parse_payload(b'{"text":"hi","repeat":2}')["repeat"] == 2
    assert parse_payload(b'{"type":"stop"}') == {"kind": "stop"}
