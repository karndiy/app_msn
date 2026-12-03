"""The standard message format (text / link / noti / sms / stop) over the HTTP API and MQTT."""
import pytest
from test_play_link import rows, web  # noqa: F401  (web: autouse fake network for links)

import app as appmod
from messages import PayloadError, normalize
from mqtt_sub import parse_payload


@pytest.fixture()
def spoken(monkeypatch):
    """Record what the voice is asked to say."""
    said = []

    def fake_synth(text, lang, speed, voice_id, path):
        said.append((text, lang))
        with open(path, "wb") as f:
            f.write(b"ID3fake")
        return voice_id
    monkeypatch.setattr(appmod, "synthesize", fake_synth)
    return said


def post(c, key, payload, path="/api/message"):
    return c.post(path, json=payload, headers={"X-API-Key": key})


def db_rows(sql="SELECT text, category, level, sender, source FROM speeches ORDER BY id"):
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        return db.execute(sql).fetchall()


# ---------- the format ----------
def test_normalize_types_and_aliases():
    assert normalize({"type": "text", "text": "hi"})["kind"] == "tts"
    assert normalize({"text": "hi"})["kind"] == "tts"                       # older payloads
    assert normalize({"type": "tts", "text": "hi"})["kind"] == "tts"
    assert normalize({"url": "http://n.local/a.mp3"})["kind"] == "audio"
    assert normalize({"type": "link", "url": "http://n.local/a.mp4"})["kind"] == "video"
    assert normalize({"type": "video", "url": "http://n.local/live"})["kind"] == "video"
    n = normalize({"type": "alert", "text": "x", "level": "warning"})
    assert n["kind"] == "noti" and n["sound"] == "bell" and n["title"] == ""
    assert normalize({"type": "noti", "text": "x"})["level"] == "info"
    assert normalize({"type": "noti", "text": "x", "level": "critical"})["sound"] == "alarm"
    s = normalize({"type": "sms", "message": "x", "sender": "+66 81 234 5678", "name": "Ann"})
    assert (s["kind"], s["text"], s["sender"], s["name"]) == ("sms", "x", "+66 81 234 5678", "Ann")
    assert normalize({"mode": "stop"}) == {"kind": "stop"}


@pytest.mark.parametrize("payload,error", [
    ({"type": "fax", "text": "x"}, "Unknown type"),
    ({"type": "noti"}, "'text' is required"),
    ({"type": "sms", "from": "081"}, "'text' is required"),
    ({"type": "noti", "text": "x", "level": "panic"}, "'level'"),
    ({"type": "link"}, "'url'"),
    ({"type": "link", "url": "ftp://x/a.mp3"}, "'url'"),
    (["not", "an", "object"], "JSON object"),
])
def test_normalize_errors(payload, error):
    with pytest.raises(PayloadError, match=error):
        normalize(payload)


# ---------- noti ----------
def test_noti_critical(anon, api_key, app, spoken, monkeypatch):
    monkeypatch.setattr(appmod, "in_quiet_hours", lambda s, now=None: True)   # night time
    r = post(anon, api_key, {"type": "noti", "text": "Server is down", "title": "NAS", "level": "critical",
                             "lang": "en", "repeat": 2})
    assert r.status_code == 201
    d = r.get_json()
    assert d["category"] == "noti" and d["level"] == "critical" and d["played_on_server"] is True
    assert d["text"] == "NAS: Server is down"
    assert spoken == [("Urgent alert. NAS: Server is down", "en")]
    alarm = appmod.chime_file("alarm")
    assert [p[1] for p in app.played] == [alarm, appmod.os.path.join(appmod.AUDIO_DIR, db_rows(
        "SELECT filename FROM speeches")[0][0])] * 2                       # alarm before each repeat


def test_noti_info_respects_quiet_hours_and_thai_words(anon, api_key, app, spoken, monkeypatch):
    monkeypatch.setattr(appmod, "in_quiet_hours", lambda s, now=None: True)
    d = post(anon, api_key, {"type": "noti", "text": "ประชุม 10 โมง", "level": "warning", "lang": "th"}).get_json()
    assert d["played_on_server"] is False and app.played == []
    assert spoken == [("คำเตือน. ประชุม 10 โมง", "th")]
    post(anon, api_key, {"type": "noti", "text": "x", "lang": "th"})        # info: no lead word
    assert spoken[-1] == ("x", "th")


def test_noti_sound(anon, api_key, app, spoken):
    post(anon, api_key, {"type": "noti", "text": "quiet one", "sound": "none"})
    assert len(app.played) == 1                                             # no chime
    r = post(anon, api_key, {"type": "noti", "text": "x", "sound": "trumpet"})
    assert r.status_code == 400 and "Unknown sound" in r.get_json()["error"]


# ---------- sms ----------
def test_sms_with_name(anon, api_key, spoken):
    d = post(anon, api_key, {"type": "sms", "text": "ถึงแล้วครับ", "from": "0812345678", "name": "สมชาย",
                             "lang": "th"}).get_json()
    assert spoken == [("ข้อความ SMS จาก สมชาย: ถึงแล้วครับ", "th")]
    assert (d["text"], d["category"], d["sender"]) == ("ถึงแล้วครับ", "sms", "สมชาย (0812345678)")


def test_sms_number_read_digit_by_digit(anon, api_key, spoken):
    post(anon, api_key, {"type": "sms", "text": "On my way", "from": "+66-81-234", "lang": "en"})
    assert spoken == [("SMS from + 6 6 8 1 2 3 4: On my way", "en")]
    post(anon, api_key, {"type": "sms", "text": "hi", "lang": "en"})
    assert spoken[-1] == ("New SMS: hi", "en")


# ---------- text / link / stop over /api/message ----------
def test_text_link_stop(anon, api_key, app, spoken, monkeypatch):
    assert post(anon, api_key, {"type": "text", "text": "hello", "lang": "en"}).status_code == 201
    d = post(anon, api_key, {"type": "link", "url": "https://x.test/a.mp3", "title": "A"}).get_json()
    assert d["kind"] == "audio" and d["local"] is True
    stopped = []
    monkeypatch.setattr(appmod, "stop_playback", lambda: stopped.append(1))
    r = post(anon, api_key, {"type": "stop"})
    assert r.status_code == 200 and r.get_json()["ok"] is True and stopped == [1]


def test_api_message_needs_key(anon, client):
    assert anon.post("/api/message", json={"type": "text", "text": "x"}).status_code == 401
    assert client.post("/api/message", json={"type": "text", "text": "x"}).status_code == 401


def test_api_speak_accepts_the_standard_format(anon, api_key, spoken):
    assert post(anon, api_key, {"type": "sms", "text": "x", "from": "081"}, "/api/speak").status_code == 201
    assert post(anon, api_key, {"text": "plain"}, "/api/speak").status_code == 201          # unchanged
    r = post(anon, api_key, {"type": "noti"}, "/api/speak")
    assert r.status_code == 400 and r.get_json()["error"] == "'text' is required"


# ---------- MQTT ----------
def test_mqtt_noti_and_sms(app, spoken):
    s = appmod.handle_mqtt_payload(parse_payload('{"type":"noti","text":"Door open","level":"warning"}'.encode()))["summary"]
    assert s.startswith("noti #")
    s = appmod.handle_mqtt_payload(parse_payload('{"type":"sms","text":"hi","from":"0811111111"}'.encode()))["summary"]
    assert s.startswith("sms #")
    assert [r[1:] for r in db_rows()] == [("noti", "warning", "", "mqtt"), ("sms", "", "0811111111", "mqtt")]
    assert appmod.handle_mqtt_payload(parse_payload(b'{"type":"stop"}'))["summary"] == "stop playback"


# ---------- pages ----------
def test_history_tags_and_filters(client, api_key, spoken):
    post(client, api_key, {"type": "noti", "text": "Server down", "level": "critical"})
    post(client, api_key, {"type": "sms", "text": "Hello there", "from": "0812345678"})
    post(client, api_key, {"type": "text", "text": "Plain one"})
    html = client.get("/history").get_data(as_text=True)
    assert "tag noti lvl-critical" in html and "alert-critical" in html and "SMS · 0812345678" in html
    alerts = client.get("/history?source=noti").get_data(as_text=True)
    assert "Server down" in alerts and "Hello there" not in alerts and "Plain one" not in alerts
    sms = client.get("/history?source=sms").get_data(as_text=True)
    assert "Hello there" in sms and "Server down" not in sms
    feed = client.get("/api/speeches?after_id=0").get_json()
    assert {x["category"] for x in feed} == {"noti", "sms", ""}


def test_keys_page_builder(client):
    client.set_cookie("ui_lang", "th")
    html = client.get("/keys").get_data(as_text=True)
    assert 'id="pbTypes"' in html and "/api/message" in html and "ข้อความมาตรฐาน" in html
    for t in ("text", "link", "noti", "sms", "stop"):
        assert f'data-type="{t}"' in html


def test_alarm_is_a_chime_choice(client):
    assert "alarm" in appmod.CHIMES
    assert 'value="alarm"' in client.get("/settings").get_data(as_text=True)
