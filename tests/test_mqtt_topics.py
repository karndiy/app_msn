"""MQTT topic layout (<topic>/<type>), replies and online status."""
import json
import logging
from types import SimpleNamespace

import pytest

import app as appmod
from mqtt_sub import (MqttSubscriber, PayloadError, base_topic, parse_message, parse_payload,
                      reply_target, topic_type)


def test_base_topic_and_types():
    assert base_topic("appmsn/speak") == "appmsn/speak"
    assert base_topic("appmsn/speak/#") == "appmsn/speak"
    assert base_topic("appmsn/+/speak") is None
    assert topic_type("appmsn/speak", "appmsn/speak") is None
    assert topic_type("appmsn/speak/noti", "appmsn/speak") == "noti"
    with pytest.raises(PayloadError, match="Unknown topic"):
        topic_type("appmsn/speak/other", "appmsn/speak")


def test_type_from_topic():
    assert parse_payload(b"Server down", "noti")["kind"] == "noti"
    assert parse_payload("ประชุม".encode(), "text") == parse_payload("ประชุม".encode())
    assert parse_payload(b"https://h/a.mp3", "link")["kind"] == "audio"
    assert parse_payload(b"anything", "stop") == {"kind": "stop"}
    p = parse_payload(b'{"text": "Door open", "level": "warning"}', "noti")
    assert p["kind"] == "noti" and p["level"] == "warning"
    assert parse_payload(b'{"type": "text", "text": "x"}', "noti")["kind"] == "tts"   # payload wins
    with pytest.raises(PayloadError):
        parse_payload(b"not a link", "link")


def test_reply_target():
    b = "appmsn/speak"
    assert reply_target({"reply": True}, b) == "appmsn/speak/reply"
    assert reply_target({}, b) is None and reply_target({}, b, reply_all=True) == "appmsn/speak/reply"
    assert reply_target({"reply_to": "erp/replies/7"}, b) == "erp/replies/7"
    for loop in ("appmsn/speak", "appmsn/speak/noti", "x/#", "x/+/y"):
        assert reply_target({"reply_to": loop}, b) is None
    assert reply_target(None, b) is None


class FakeClient:
    def __init__(self):
        self.published = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, json.loads(payload), retain))


def subscriber(on_payload, reply_all=False):
    sub = MqttSubscriber(on_payload, logging.getLogger("t"))
    sub._client, sub._topic, sub._base, sub._client_id = FakeClient(), "appmsn/speak", "appmsn/speak", "appmsn-t"
    sub._reply_all = reply_all
    return sub


def deliver(sub, topic, payload):
    sub._on_message(None, None, SimpleNamespace(topic=topic, payload=payload.encode() if isinstance(payload, str) else payload))
    sub._jobs.join()


def test_reply_with_id_and_result():
    got = []
    sub = subscriber(lambda p: got.append(p) or {"summary": "ok", "status": "queued", "message_id": 42})
    deliver(sub, "appmsn/speak/noti", '{"text": "Server down", "id": "a1", "reply": true}')
    assert got[0]["kind"] == "noti"
    topic, body, _r = sub._client.published[0]
    assert topic == "appmsn/speak/reply"
    assert body["id"] == "a1" and body["ok"] and body["status"] == "queued" and body["type"] == "noti"
    assert body["message_id"] == 42 and body["topic"] == "appmsn/speak/noti" and body["client"] == "appmsn-t"


def test_no_reply_unless_asked_and_errors_are_replied():
    sub = subscriber(lambda p: "ok")
    deliver(sub, "appmsn/speak", "สวัสดี")
    assert sub._client.published == []
    deliver(sub, "appmsn/speak", '{"type": "link", "url": "nope", "id": 7, "reply_to": "erp/r"}')
    topic, body, _ = sub._client.published[0]
    assert topic == "erp/r" and body["id"] == "7" and body["status"] == "error" and "url" in body["error"]

    def boom(p):
        raise ValueError("speaker broken")
    sub = subscriber(boom, reply_all=True)
    deliver(sub, "appmsn/speak/text", "hi")
    assert sub._client.published[0][1]["error"] == "speaker broken"


def test_own_reply_and_status_topics_are_ignored():
    got = []
    sub = subscriber(lambda p: got.append(p) or "ok")
    deliver(sub, "appmsn/speak/reply", '{"ok": true}')
    deliver(sub, "appmsn/speak/status", '{"online": true}')
    assert got == [] and sub.status["received"] == 0
    deliver(sub, "appmsn/speak/bogus", "x")
    assert "Unknown topic" in sub.status["last_error"]


def test_status_topic_will_and_subscriptions(monkeypatch):
    sub = MqttSubscriber(lambda p: "ok", logging.getLogger("t"))
    s = dict(appmod.DEFAULT_SETTINGS, mqtt_enabled=True, mqtt_host="127.0.0.1", mqtt_port=1,
             mqtt_topic="appmsn/speak", mqtt_auto_reconnect=False)
    sub.reconfigure(s)
    c = sub._client
    assert c._will_topic == b"appmsn/speak/status" and json.loads(c._will_payload)["online"] is False
    assert sub.topics()["listen"][1:] == [f"appmsn/speak/{t}" for t in ("text", "link", "noti", "sms", "stop")]
    calls = []
    fake = SimpleNamespace(subscribe=lambda subs: calls.append(subs),
                           publish=lambda *a, **k: calls.append((a, k)))
    sub._on_connect(fake, None, None, SimpleNamespace(is_failure=False), None)
    assert calls[0] == [("appmsn/speak", 1), ("appmsn/speak/+", 1)]
    (topic, payload), kw = calls[1]
    assert topic == "appmsn/speak/status" and json.loads(payload)["online"] and kw["retain"]
    sub.stop()
    sub.reconfigure(dict(s, mqtt_status=False))
    assert sub._client._will_topic is None or sub._client._will_topic == b""
    sub.stop()


def test_app_reports_status(app):
    out = appmod.handle_mqtt_payload(parse_message(b'{"type":"text","text":"hi"}')[0])
    assert out["status"] in ("queued", "saved") and isinstance(out["message_id"], int)
    assert appmod.handle_mqtt_payload({"kind": "stop"})["status"] == "stopped"


def test_settings_and_keys_page(app, client, monkeypatch):
    monkeypatch.setattr(appmod.mqtt_client, "reconfigure", lambda s: None)
    form = appmod.settings_as_form(dict(appmod.DEFAULT_SETTINGS))
    form.update(mqtt_reply_all="on")
    form.pop("mqtt_status", None)
    client.post("/settings", data=form)
    with app.app_context():
        s = appmod.get_settings()
        assert s["mqtt_reply_all"] is True and s["mqtt_status"] is False
    page = client.get("/keys").get_data(as_text=True)
    assert "appmsn/speak/noti" in page and "appmsn/speak/reply" in page and "appmsn/speak/status" in page
