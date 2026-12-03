"""Chat AI: the tool loop (with a fake Claude) and the app tools it can use."""
import json
from types import SimpleNamespace

import anthropic
import pytest

import app as appmod
import chat_ai
from tests.conftest import login


class Block(SimpleNamespace):
    def to_dict(self):
        return dict(self.__dict__)


def text(t):
    return Block(type="text", text=t)


def tool(name, inp, id_="tu_1"):
    return Block(type="tool_use", id=id_, name=name, input=inp)


class FakeClient:
    """Returns the scripted responses in order and records every request."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.requests.append({**kw, "messages": json.loads(json.dumps(kw["messages"], default=str))})
        stop, blocks = self.responses.pop(0)
        if isinstance(stop, Exception):
            raise stop
        return SimpleNamespace(stop_reason=stop, content=blocks)


# ---------- the loop ----------
def test_tool_loop_runs_tools_and_returns_the_reply():
    client = FakeClient(("tool_use", [text("Checking."), tool("get_status", {})]),
                        ("end_turn", [text("MQTT is connected.")]))
    calls, messages = [], []

    def execute(name, inp):
        calls.append(name)
        return '{"mqtt": "connected"}', False
    out = chat_ai.run_turn(client, "claude-opus-5-5", messages, "status?", execute)
    assert out["reply"] == "MQTT is connected."
    assert calls == ["get_status"] and out["tools"][0]["name"] == "get_status"
    # history: user, assistant(tool_use), user(tool_result), assistant(text) — kept for next turn
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant"]
    assert messages[2]["content"][0] == {"type": "tool_result", "tool_use_id": "tu_1", "content": '{"mqtt": "connected"}'}
    req = client.requests[0]
    assert req["model"] == "claude-opus-5-5" and req["fallbacks"] == "default"
    assert {t["name"] for t in req["tools"]} == chat_ai.TOOL_NAMES


def test_tool_errors_are_sent_back_as_errors():
    client = FakeClient(("tool_use", [tool("speak_phrase", {"id": 99})]), ("end_turn", [text("No such phrase.")]))
    messages = []
    chat_ai.run_turn(client, "claude-opus-5-5", messages, "play 99", lambda n, i: ("Phrase not found.", True))
    assert messages[2]["content"][0]["is_error"] is True


def test_unknown_tool_is_refused_without_running():
    client = FakeClient(("tool_use", [tool("run_shell", {"cmd": "rm -rf /"})]), ("end_turn", [text("Sorry.")]))
    ran = []
    out = chat_ai.run_turn(client, "claude-opus-5-5", [], "x", lambda n, i: ran.append(n) or ("", False))
    assert ran == [] and out["tools"][0]["error"]


def test_api_error_before_any_tool_leaves_history_unchanged():
    err = anthropic.APIConnectionError(request=SimpleNamespace(method="POST", url="https://x"))
    messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": [{"type": "text", "text": "hello"}]}]
    with pytest.raises(chat_ai.ChatError, match="internet"):
        chat_ai.run_turn(FakeClient((err, None)), "claude-opus-5-5", messages, "x", lambda n, i: ("", False))
    assert len(messages) == 2


def test_api_error_after_a_tool_keeps_what_ran():
    err = anthropic.APIConnectionError(request=SimpleNamespace(method="POST", url="https://x"))
    client = FakeClient(("tool_use", [tool("send_message", {"type": "text", "text": "hi"})]), (err, None))
    messages = []
    with pytest.raises(chat_ai.ChatError) as e:
        chat_ai.run_turn(client, "claude-opus-5-5", messages, "say hi", lambda n, i: ("spoken #1", False))
    assert e.value.tools[0]["name"] == "send_message"
    assert messages[-1]["role"] == "user" and messages[-1]["content"][0]["type"] == "tool_result"


def test_no_fallback_param_for_models_without_it():
    client = FakeClient(("end_turn", [text("ok")]))
    chat_ai.run_turn(client, "claude-haiku-5-5", [], "x", lambda n, i: ("", False))
    assert "fallbacks" not in client.requests[0]


# ---------- the app tools ----------
def run(app, name, inp):
    with app.test_request_context():
        return appmod.ai_tool(name, inp)


def test_send_message_speaks_with_source_ai(app):
    out, err = run(app, "send_message", {"type": "text", "text": "ทดสอบ", "repeat": 2})
    assert not err and "tts" in out
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        assert db.execute("SELECT source FROM speeches").fetchone()[0] == "ai"


def test_send_message_bad_input_is_an_error(app):
    assert run(app, "send_message", {"type": "link", "url": "not a link"})[1] is True


def test_settings_hide_secrets(app):
    with app.app_context():
        appmod.save_settings({"mqtt_password": "test-secret-pw", "ai_api_key": "sk-ant-x"})
    out, _ = run(app, "get_settings", {})
    assert "test-secret-pw" not in out and "sk-ant-x" not in out
    s = json.loads(out)
    assert s["mqtt_password"] == "(set)" and s["ai_api_key"] == "(set)"


def test_update_settings_validates_and_saves(app, monkeypatch):
    reconf = []
    monkeypatch.setattr(appmod.mqtt_client, "reconfigure", lambda s: reconf.append(s))
    out, err = run(app, "update_settings", {"changes": {"mqtt_reconnect_period": 5000, "mqtt_auto_reconnect": False}})
    assert not err, out
    with app.app_context():
        s = appmod.get_settings()
        assert s["mqtt_reconnect_period"] == 5000 and s["mqtt_auto_reconnect"] is False
        assert s["server_volume"] == 100                       # untouched settings kept
    assert reconf                                              # MQTT restarted with new values
    out, err = run(app, "update_settings", {"changes": {"mqtt_reconnect_period": 5}})
    assert err and "Reconnect period" in out
    assert run(app, "update_settings", {"changes": {"ai_api_key": "sk-evil"}})[1] is True
    assert run(app, "update_settings", {"changes": {"no_such": 1}})[1] is True


def test_update_settings_keeps_saved_password(app, monkeypatch):
    monkeypatch.setattr(appmod.mqtt_client, "reconfigure", lambda s: None)
    with app.app_context():
        appmod.save_settings({"mqtt_password": "test-secret-pw"})
    run(app, "update_settings", {"changes": {"mqtt_topic": "x/y"}})
    with app.app_context():
        assert appmod.get_settings()["mqtt_password"] == "test-secret-pw"


def test_phrases_and_schedules(app):
    out, err = run(app, "add_phrase", {"text": "พักเที่ยง", "label": "Lunch"})
    pid = json.loads(out)["saved_phrase_id"]
    assert not err and "Lunch" in run(app, "list_phrases", {})[0]
    assert run(app, "speak_phrase", {"id": pid})[1] is False
    out, err = run(app, "add_schedule", {"text": "เข้างาน", "time": "08:30", "days": "01234"})
    sid = json.loads(out)["saved_schedule_id"]
    assert not err
    assert run(app, "set_schedule_enabled", {"id": sid, "enabled": False}) == ("Done.", False)
    assert json.loads(run(app, "list_schedules", {})[0])[0]["enabled"] == 0
    assert run(app, "add_schedule", {"text": "x", "time": "25:99"})[1] is True
    assert run(app, "delete_schedule", {"id": sid}) == ("Done.", False)


def test_history_and_status(app):
    run(app, "send_message", {"type": "noti", "text": "Server down", "title": "NAS", "level": "warning"})
    rows = json.loads(run(app, "get_history", {"category": "noti"})[0])
    assert rows[0]["category"] == "noti" and rows[0]["source"] == "ai"
    st = json.loads(run(app, "get_status", {})[0])
    assert "mqtt" in st and "player" in st


# ---------- the page ----------
def test_chat_needs_key_and_admin(app, client):
    assert client.get("/chat").status_code == 200
    r = client.post("/chat/send", json={"message": "hi"})
    assert r.status_code == 400 and "Settings" in r.get_json()["error"]
    u = app.test_client()
    login(u, "user")
    assert u.get("/chat").status_code in (302, 403)
    assert u.post("/chat/send", json={"message": "hi"}).status_code in (302, 403)


def test_chat_send_and_reset(app, client, monkeypatch):
    with app.app_context():
        appmod.save_settings({"ai_enabled": True, "ai_api_key": "sk-ant-test"})
    fake = FakeClient(("tool_use", [tool("send_message", {"type": "text", "text": "ประชุม 10 โมง", "repeat": 2})]),
                      ("end_turn", [text("ประกาศแล้ว 2 ครั้ง")]))
    monkeypatch.setattr(appmod.anthropic, "Anthropic", lambda **kw: fake)
    r = client.post("/chat/send", json={"message": "ประกาศ ประชุม 10 โมง 2 ครั้ง"})
    d = r.get_json()
    assert r.status_code == 200 and d["text"] == "ประกาศแล้ว 2 ครั้ง" and d["tools"][0]["name"] == "send_message"
    page = client.get("/chat").get_data(as_text=True)
    assert "ประกาศแล้ว 2 ครั้ง" in page and "send_message" in page   # conversation kept
    fake.responses.append(("end_turn", [text("ok")]))
    client.post("/chat/send", json={"message": "again"})
    assert len(fake.requests[-1]["messages"]) == 5                 # earlier turn sent back to Claude
    client.post("/chat/reset")
    assert "ประกาศแล้ว" not in client.get("/chat").get_data(as_text=True)


def test_ai_key_saved_and_hidden_on_settings_page(app, client, monkeypatch):
    monkeypatch.setattr(appmod.mqtt_client, "reconfigure", lambda s: None)
    form = appmod.settings_as_form(dict(appmod.DEFAULT_SETTINGS))
    form.update(ai_enabled="on", ai_api_key="sk-ant-secret", ai_model="claude-opus-5-5")
    client.post("/settings", data=form)
    with app.app_context():
        assert appmod.get_settings()["ai_api_key"] == "sk-ant-secret"
    assert "sk-ant-secret" not in client.get("/settings").get_data(as_text=True)
