"""Chat AI with a Local AI server (OpenAI-compatible /chat/completions, faked here)."""
import json

import requests

import app as appmod
import chat_ai


class Resp:
    def __init__(self, data, status=200):
        self.data, self.status_code, self.text = data, status, json.dumps(data)

    def json(self):
        return self.data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)


def answer(content="", calls=None, finish=None):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = [{"id": f"call_{i}", "type": "function",
                              "function": {"name": n, "arguments": json.dumps(a)}}
                             for i, (n, a) in enumerate(calls)]
    return {"choices": [{"message": msg, "finish_reason": finish or ("tool_calls" if calls else "stop")}]}


class FakeServer:
    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def post(self, url, json=None, headers=None, timeout=None):
        self.requests.append({"url": url, "body": __import__("json").loads(__import__("json").dumps(json)),
                              "headers": headers})
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        return r if isinstance(r, Resp) else Resp(r)


def test_chat_url():
    assert chat_ai.chat_url("https://ai.x/api/v1/") == "https://ai.x/api/v1"
    assert chat_ai.chat_url("https://ai.x/api/v1/chat/completions") == "https://ai.x/api/v1"


def test_local_tool_loop():
    srv = FakeServer(answer("<think>hmm</think>", [("get_status", {})]), answer("<think>x</think>MQTT is connected."))
    messages, calls = [], []
    out = chat_ai.run_turn_local("https://ai.x/api/v1", "sk-1", "qwen3", messages, "status?",
                                 lambda n, i: (calls.append(n) or '{"mqtt":"connected"}', False), post=srv.post)
    assert out["reply"] == "MQTT is connected." and calls == ["get_status"]
    req = srv.requests[0]
    assert req["url"] == "https://ai.x/api/v1/chat/completions"
    assert req["headers"] == {"Authorization": "Bearer sk-1"}
    assert req["body"]["model"] == "qwen3" and req["body"]["messages"][0]["role"] == "system"
    assert {t["function"]["name"] for t in req["body"]["tools"]} == chat_ai.TOOL_NAMES
    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "assistant"]
    assert messages[2] == {"role": "tool", "tool_call_id": "call_0", "content": '{"mqtt":"connected"}'}
    assert "<think>" not in json.dumps(messages)


def test_local_bad_arguments_and_unknown_tool():
    bad = answer("", [("get_status", {})])
    bad["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = "{not json"
    srv = FakeServer(bad, answer("", [("run_shell", {"cmd": "ls"})]), answer("ok"))
    ran = []
    out = chat_ai.run_turn_local("http://h/v1", "", "m", [], "x", lambda n, i: ran.append(n) or ("", False), post=srv.post)
    assert ran == [] and all(t["error"] for t in out["tools"])
    assert srv.requests[0]["headers"] == {}                       # no key: no Authorization header


def test_local_errors():
    messages = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    srv = FakeServer(Resp({"error": {"message": "bad key"}}, 401))
    try:
        chat_ai.run_turn_local("http://h/v1", "k", "m", messages, "x", lambda n, i: ("", False), post=srv.post)
    except chat_ai.ChatError as e:
        assert "API key" in str(e)
    else:
        raise AssertionError("no error")
    assert len(messages) == 2                                     # nothing ran: history unchanged
    srv = FakeServer(requests.ConnectionError("down"))
    try:
        chat_ai.run_turn_local("http://h/v1", "k", "m", [], "x", lambda n, i: ("", False), post=srv.post)
    except chat_ai.ChatError as e:
        assert "Cannot reach" in str(e)


def test_local_settings_saved_and_key_hidden(app, client, monkeypatch):
    monkeypatch.setattr(appmod.mqtt_client, "reconfigure", lambda s: None)
    form = appmod.settings_as_form(dict(appmod.DEFAULT_SETTINGS))
    form.update(ai_enabled="on", ai_provider="local", ai_local_url="https://ai.esm-solution.com/api/v1/",
                ai_local_key="sk-local-secret-68b5",
                ai_local_models="qwen3/qwen3.6-35b\n radiance/qwen3.8:27b \nqwen3/qwen3.6-35b\n",
                ai_local_model="radiance/qwen3.8:27b")
    client.post("/settings", data=form)
    with app.app_context():
        s = appmod.get_settings()
        assert s["ai_local_url"] == "https://ai.esm-solution.com/api/v1"
        assert s["ai_local_models"] == "qwen3/qwen3.6-35b\nradiance/qwen3.8:27b"
        assert s["ai_local_model"] == "radiance/qwen3.8:27b" and s["ai_local_key"] == "sk-local-secret-68b5"
    page = client.get("/settings").get_data(as_text=True)
    assert "sk-local-secret-68b5" not in page and "68b5" in page
    form = appmod.settings_as_form(appmod.DEFAULT_SETTINGS | {"ai_provider": "local", "ai_local_models": "",
                                                             "ai_enabled": True})
    client.post("/settings", data=form)
    with app.app_context():
        assert appmod.get_settings()["ai_local_models"] != ""     # rejected: local needs a model
    out, _ = TestTools.run(app, "get_settings", {})
    assert "sk-local-secret" not in out


class TestTools:
    @staticmethod
    def run(app, name, inp):
        with app.test_request_context():
            return appmod.ai_tool(name, inp)


def test_chat_with_local_ai(app, client, monkeypatch):
    with app.app_context():
        appmod.save_settings({"ai_enabled": True, "ai_provider": "local", "ai_local_url": "http://ai/v1",
                              "ai_local_models": "radiance/qwen3.8:27b", "ai_local_model": "radiance/qwen3.8:27b"})
    srv = FakeServer(answer("", [("send_message", {"type": "text", "text": "ประชุม"})]), answer("ประกาศแล้ว"))
    monkeypatch.setattr(chat_ai.requests, "post", srv.post)
    monkeypatch.setattr(chat_ai.run_turn_local, "__defaults__", (srv.post,))
    assert "radiance/qwen3.8:27b" in client.get("/chat").get_data(as_text=True)
    r = client.post("/chat/send", json={"message": "ประกาศ ประชุม"})
    assert r.status_code == 200 and r.get_json()["text"] == "ประกาศแล้ว"
    srv.replies.append(answer("ok"))
    client.post("/chat/send", json={"message": "again"})
    assert len(srv.requests[-1]["body"]["messages"]) == 1 + 5       # system + earlier turn + new message


def test_switching_provider_starts_model_fresh_keeps_log(app, client, monkeypatch):
    uid = 1
    with app.app_context():
        appmod._chat_save(uid, [{"role": "user", "content": "hi"}], [{"role": "user", "text": "hi"}], "claude")
        assert appmod._chat_thread(uid, "claude")[0]
        msgs, log = appmod._chat_thread(uid, "local")
        assert msgs == [] and log
        db = appmod.get_db()                                          # rows saved before Local AI: a plain list
        db.execute("UPDATE chat_threads SET messages = ? WHERE user_id = ?", (json.dumps([{"role": "user"}]), uid))
        db.commit()
        assert appmod._chat_thread(uid, "claude")[0] == [{"role": "user"}]


def test_load_models_button(app, client, monkeypatch):
    seen = {}

    def get(url, headers=None, timeout=None):
        seen.update(url=url, headers=headers)
        return Resp({"data": [{"id": "qwen3.6:35b-a3b"}, {"id": "claude-sonnet-5-5"}]})
    monkeypatch.setattr(chat_ai.list_models, "__defaults__", (get,))
    r = client.post("/settings/ai/models", json={"url": "https://ai.x/api/v1", "key": "sk-9"})
    assert r.get_json()["models"] == ["qwen3.6:35b-a3b", "claude-sonnet-5-5"]
    assert seen == {"url": "https://ai.x/api/v1/models", "headers": {"Authorization": "Bearer sk-9"}}
    assert client.post("/settings/ai/models", json={"url": "ftp://x"}).status_code == 400
