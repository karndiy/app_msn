"""Play from link over the HTTP API (/api/play) and MQTT, including the MQTT worker thread."""
import threading
import time
from types import SimpleNamespace

import pytest
from test_play_link import HTML, rows, saved_path, web  # noqa: F401  (web: autouse fake network)

import app as appmod
from mqtt_sub import MqttSubscriber, parse_payload


# ---------- HTTP API ----------
def test_api_play_needs_key(anon, client):
    assert anon.post("/api/play", json={"url": "https://x.test/a.mp3"}).status_code == 401
    assert client.post("/api/play", json={"url": "https://x.test/a.mp3"}).status_code == 401   # login is not a key
    assert rows() == []


def test_api_play(anon, api_key, app):
    r = anon.post("/api/play", json={"url": "http://nas.local/download/bell", "title": "Bell", "repeat": 2},
                  headers={"X-API-Key": api_key})
    assert r.status_code == 201
    d = r.get_json()
    assert d["local"] is True and d["played_on_server"] is True and d["source"] == "api"
    assert app.played == [("audio", saved_path(rows()[0]), 100)] * 2
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        assert db.execute("SELECT last_used_at FROM api_keys").fetchone()[0]


def test_api_play_bearer_and_form(anon, api_key):
    r = anon.post("/api/play", data={"url": "https://x.test/a.mp3"}, headers={"Authorization": f"Bearer {api_key}"})
    assert r.status_code == 201


def test_api_play_errors(anon, api_key, web):  # noqa: F811
    web["http://netappz.local/download/emer.mp3"] = {
        "body": HTML, "ctype": "text/html", "final_url": "http://netappz.local/login?next=/download/emer.mp3"}
    h = {"X-API-Key": api_key}
    r = anon.post("/api/play", json={"url": "http://netappz.local/download/emer.mp3"}, headers=h)
    assert r.status_code == 400 and "asks for a login" in r.get_json()["error"]
    assert anon.post("/api/play", json={}, headers=h).get_json()["error"] == "Please enter a link."
    assert anon.post("/api/play", json={"url": "https://x.test/a.mp3", "repeat": 9}, headers=h).status_code == 400
    assert rows() == []


# ---------- MQTT payloads ----------
def test_mqtt_link_payloads():
    p = parse_payload(b'{"url": "http://nas.local/bell.mp3", "title": "Bell", "repeat": 2}')
    assert p == {"kind": "audio", "url": "http://nas.local/bell.mp3", "title": "Bell", "repeat": 2}
    assert parse_payload(b'{"type": "link", "url": "http://nas.local/download?id=1"}')["kind"] == "audio"
    assert parse_payload(b'{"type": "link", "url": "http://nas.local/a.mp4"}')["kind"] == "video"
    assert parse_payload(b"http://nas.local/bell.mp3")["repeat"] is None


def test_mqtt_link_repeat_and_summary(app, monkeypatch):
    s = appmod.handle_mqtt_payload(parse_payload(b'{"url": "https://x.test/a.mp3", "title": "A", "repeat": 3}'))["summary"]
    assert s.startswith("audio #") and "(saved copy)" in s and s.endswith(": A")
    assert app.played == [("audio", saved_path(rows()[0]), 100)] * 3
    monkeypatch.setattr(appmod, "in_quiet_hours", lambda s, now=None: True)
    s = appmod.handle_mqtt_payload(parse_payload(b"https://x.test/b.mp3"))["summary"]
    assert "not played" in s


def test_mqtt_bad_link_is_an_error(app, web):  # noqa: F811
    web["https://x.test/page"] = {"body": HTML, "ctype": "text/html"}
    with pytest.raises(appmod.SpeechError, match="web page"):
        appmod.handle_mqtt_payload(parse_payload(b"https://x.test/page"))["summary"]
    with pytest.raises(appmod.SpeechError):
        appmod.handle_mqtt_payload(parse_payload(b'{"url": "https://x.test/a.mp3", "repeat": "lots"}'))["summary"]


# ---------- MQTT worker: slow work never blocks the connection ----------
class Log:
    def warning(self, *a):
        pass


def msg(payload, topic="appmsn/speak"):
    return SimpleNamespace(payload=payload.encode() if isinstance(payload, str) else payload, topic=topic)


def test_slow_messages_do_not_block_the_mqtt_thread():
    done, gate = [], threading.Event()

    def handler(p):
        gate.wait(5)                      # a slow download / speech service
        done.append(p.get("text") or p.get("url"))
        return "ok"
    sub = MqttSubscriber(handler, Log())
    t0 = time.monotonic()
    for text in ("one", "two", "three"):
        sub._on_message(None, None, msg(f'{{"text": "{text}"}}'))
    assert time.monotonic() - t0 < 0.5          # callback returns at once
    assert sub.status["received"] == 3
    gate.set()
    sub._jobs.join()
    assert done == ["one", "two", "three"]      # handled in order
    assert sub.status["pending"] == 0 and "ok" in sub.status["last_message"]


def test_stop_acts_at_once_and_drops_waiting_messages():
    calls, gate = [], threading.Event()

    def handler(p):
        if p["kind"] != "stop":
            gate.wait(5)
        calls.append(p["kind"] if p["kind"] == "stop" else p["text"])
        return "ok"
    sub = MqttSubscriber(handler, Log())
    for text in ("first", "second", "third"):
        sub._on_message(None, None, msg(f'{{"text": "{text}"}}'))
    time.sleep(0.1)                             # worker is busy with "first"
    sub._on_message(None, None, msg('{"type": "stop"}'))
    assert calls == ["stop"]                    # stop did not wait for the slow job
    gate.set()
    sub._jobs.join()
    assert calls == ["stop", "first"]           # "second" and "third" were dropped


def test_worker_records_errors_and_keeps_going():
    def handler(p):
        if p["text"] == "bad":
            raise ValueError("boom")
        return "fine"
    sub = MqttSubscriber(handler, Log())
    sub._on_message(None, None, msg(b"\xff\xfe"))        # not UTF-8: rejected before queueing
    assert "not UTF-8" in sub.status["last_error"]
    sub._on_message(None, None, msg('{"text": "bad"}'))
    sub._on_message(None, None, msg('{"text": "good"}'))
    sub._jobs.join()
    assert "boom" in sub.status["last_error"] and "fine" in sub.status["last_message"]
