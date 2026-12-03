"""Play an mp3 (or video) link on the server: Dashboard form, HTTP API and MQTT.
Audio links are downloaded first (checked, kept for replay); a fake web server stands in for the network."""
import os

import pytest
import requests

import app as appmod

MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" * 200
HTML = b"<!doctype html><html><body>Please log in</body></html>"


class FakeResponse:
    def __init__(self, url, status=200, body=MP3, ctype="audio/mpeg", headers=None, final_url=None):
        self.url = final_url or url
        self.status_code = status
        self.body = body
        self.headers = {"Content-Type": ctype, "Content-Length": str(len(body)), **(headers or {})}

    def iter_content(self, size):
        for i in range(0, len(self.body), 7):            # small chunks, like a slow server
            yield self.body[i:i + 7]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def web(monkeypatch):
    """URL -> FakeResponse kwargs. Unknown URLs serve a small MP3."""
    routes = {}

    def fake_get(url, **kw):
        r = routes.get(url, {})
        if r == "down":
            raise requests.ConnectionError("no route")
        return FakeResponse(url, **r)
    monkeypatch.setattr(appmod.requests, "get", fake_get)
    return routes


def rows():
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        return db.execute("SELECT text, kind, url, source, filename FROM speeches ORDER BY id").fetchall()


def saved_path(row):
    return os.path.join(appmod.AUDIO_DIR, row[4])


def test_user_plays_mp3_link(user_client, app):
    r = user_client.post("/play-link", json={"url": "https://example.com/song.mp3", "title": "Song", "repeat": 2})
    assert r.status_code == 201
    d = r.get_json()
    assert d["kind"] == "audio" and d["text"] == "Song" and d["played_on_server"] is True and d["local"] is True
    (text, kind, url, source, filename), = rows()
    assert (text, kind, url, source) == ("Song", "audio", "https://example.com/song.mp3", "web")
    assert filename.endswith(".mp3") and open(saved_path(rows()[0]), "rb").read() == MP3
    assert d["audio_url"] == f"/audio/{filename}"                # browsers play the Pi's copy
    assert app.played == [("audio", saved_path(rows()[0]), 100)] * 2
    assert user_client.get(d["audio_url"]).data == MP3


def test_download_link_without_mp3_in_name(client, web):
    web["http://netappz.local/download?id=7"] = {"ctype": "application/octet-stream"}
    d = client.post("/play-link", json={"url": "http://netappz.local/download?id=7"}).get_json()
    assert d["kind"] == "audio" and rows()[0][4].endswith(".mp3")


def test_format_from_content_type_and_bytes(client, web):
    web["https://x.test/a"] = {"body": b"OggS" + b"\x00" * 50, "ctype": "application/octet-stream"}
    web["https://x.test/b"] = {"body": b"\x00\x01\x02\x03" * 10, "ctype": "audio/x-m4a"}
    client.post("/play-link", json={"url": "https://x.test/a"})
    client.post("/play-link", json={"url": "https://x.test/b"})
    assert [r[4][-4:] for r in rows()] == [".ogg", ".m4a"]


def test_login_page_gives_clear_error(client, web, app):
    url = "http://netappz.local/download/emer.mp3"
    web[url] = {"body": HTML, "ctype": "text/html; charset=utf-8",
                "final_url": "http://netappz.local/login?next=/download/emer.mp3"}
    r = client.post("/play-link", json={"url": url})
    assert r.status_code == 400 and "asks for a login" in r.get_json()["error"]
    assert rows() == [] and app.played == []
    client.set_cookie("ui_lang", "th")
    assert "ต้องเข้าสู่ระบบ" in client.post("/play-link", json={"url": url}).get_json()["error"]


@pytest.mark.parametrize("route,message", [
    ({"body": HTML, "ctype": "text/html"}, "opened a web page"),
    ({"body": b"%PDF-1.4 hello", "ctype": "application/pdf"}, "not an audio file"),
    ({"status": 404, "body": b"nope", "ctype": "text/plain"}, "error 404"),
    ("down", "cannot reach x.test"),
])
def test_download_errors(client, web, app, route, message):
    web["https://x.test/a.mp3"] = route
    r = client.post("/play-link", json={"url": "https://x.test/a.mp3"})
    assert r.status_code == 400 and message in r.get_json()["error"]
    assert rows() == [] and app.played == []
    assert [f for f in os.listdir(appmod.AUDIO_DIR) if f.endswith(".part")] == []


def test_radio_stream_is_played_from_link(client, web, app):
    web["http://radio.test/live"] = {"headers": {"icy-name": "Radio"}, "ctype": "audio/mpeg"}
    d = client.post("/play-link", json={"url": "http://radio.test/live"}).get_json()
    assert d["local"] is False and d["audio_url"] == "http://radio.test/live"
    assert app.played == [("audio", "http://radio.test/live", 100)]


def test_too_big_is_streamed(client, web, app, monkeypatch):
    monkeypatch.setattr(appmod, "LINK_MAX_BYTES", 100)
    d = client.post("/play-link", json={"url": "https://x.test/big.mp3"}).get_json()
    assert d["local"] is False and app.played == [("audio", "https://x.test/big.mp3", 100)]
    web["https://x.test/nolen.mp3"] = {"headers": {"Content-Length": ""}}   # size unknown until read
    d = client.post("/play-link", json={"url": "https://x.test/nolen.mp3"}).get_json()
    assert d["local"] is False
    assert [f for f in os.listdir(appmod.AUDIO_DIR) if f.endswith(".part")] == []


def test_video_is_not_downloaded(client, web, app):
    web["http://192.168.1.5/clip.mp4"] = "down"                  # would fail if fetched
    d = client.post("/play-link", json={"url": "http://192.168.1.5/clip.mp4"}).get_json()
    assert d["kind"] == "video" and d["local"] is False
    assert app.played == [("video", "http://192.168.1.5/clip.mp4", 100)]


def test_bad_links_rejected(client, app):
    for url in ["", "song.mp3", "file:///etc/passwd", "ftp://x/a.mp3", "javascript:alert(1)",
                "https://exa mple.com/a.mp3", "https://x/" + "a" * 2100]:
        r = client.post("/play-link", json={"url": url})
        assert r.status_code == 400 and r.get_json()["error"], url
    assert rows() == [] and app.played == []


def test_quiet_hours_saves_but_does_not_play(client, app, monkeypatch):
    monkeypatch.setattr(appmod, "in_quiet_hours", lambda s, now=None: True)
    d = client.post("/play-link", json={"url": "https://example.com/a.mp3"}).get_json()
    assert d["played_on_server"] is False and "not played" in d["message"]
    assert app.played == [] and len(rows()) == 1


def test_form_post_without_javascript(client, app, web):
    r = client.post("/play-link", data={"url": "https://example.com/a.mp3", "title": "A"})
    assert r.status_code == 302 and rows()[0][0] == "A"
    web["https://example.com/page"] = {"body": HTML, "ctype": "text/html"}
    r = client.post("/play-link", data={"url": "https://example.com/page"}, follow_redirects=True)
    assert "opened a web page" in r.get_data(as_text=True)


def test_api_plays_link_with_key(anon, api_key, app):
    r = anon.post("/api/speak", json={"url": "https://example.com/news.mp3", "title": "News"},
                  headers={"X-API-Key": api_key})
    assert r.status_code == 201 and r.get_json()["kind"] == "audio"
    assert rows()[0][:4] == ("News", "audio", "https://example.com/news.mp3", "api")
    assert anon.post("/play-link", json={"url": "https://example.com/a.mp3"}).status_code == 401


def test_replay_uses_saved_copy_and_delete_removes_it(client, app, web):
    sid = client.post("/play-link", json={"url": "https://example.com/a.mp3"}).get_json()["id"]
    path = saved_path(rows()[0])
    app.played.clear()
    web["https://example.com/a.mp3"] = "down"                    # source gone: replay still works
    assert client.post(f"/player/replay/{sid}").status_code == 200
    assert app.played == [("audio", path, 100)]
    client.post(f"/delete/{sid}")
    assert not os.path.exists(path)


def test_cleanup_removes_downloaded_files(client, app):
    client.post("/play-link", json={"url": "https://example.com/a.mp3"})
    path = saved_path(rows()[0])
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        db.execute("UPDATE speeches SET created_at = '2000-01-01T00:00:00'")
    with app.app_context():
        assert appmod.cleanup_old(appmod.get_db(), 30) == 1
    assert not os.path.exists(path)


def test_dashboard_shows_link_form(user_client):
    html = user_client.get("/").get_data(as_text=True)
    assert 'id="linkForm"' in html and 'action="/play-link"' in html


def test_mqtt_link_still_plays(app):
    from mqtt_sub import parse_payload
    summary = appmod.handle_mqtt_payload(parse_payload(b"https://example.com/m.mp3"))["summary"]
    assert summary.startswith("audio #")
    assert rows()[0][:4] == ("https://example.com/m.mp3", "audio", "https://example.com/m.mp3", "mqtt")
    assert app.played == [("audio", saved_path(rows()[0]), 100)]


def test_sniff_audio():
    assert appmod.sniff_audio(b"ID3\x04") == ".mp3"
    assert appmod.sniff_audio(b"\xff\xfb\x90\x00") == ".mp3"
    assert appmod.sniff_audio(b"\xff\xf1\x50\x80") == ".aac"
    assert appmod.sniff_audio(b"RIFF\x00\x00\x00\x00WAVEfmt ") == ".wav"
    assert appmod.sniff_audio(b"\x00\x00\x00\x20ftypM4A ") == ".m4a"
    assert appmod.sniff_audio(b"  \n<!DOCTYPE html>") == "html"
    assert appmod.sniff_audio(b"%PDF-1.4") is None


# ---------- edge cases found in QA ----------
class BrokenAfterStart(FakeResponse):
    def iter_content(self, size):
        raise requests.ConnectionError("dropped")
        yield b""


def test_bad_content_length_header(client, web):
    web["https://x.test/a.mp3"] = {"headers": {"Content-Length": "abc"}}
    r = client.post("/play-link", json={"url": "https://x.test/a.mp3"})
    assert r.status_code == 201 and r.get_json()["local"] is True


def test_connection_drops_while_reading(client, app, monkeypatch):
    monkeypatch.setattr(appmod.requests, "get", lambda url, **kw: BrokenAfterStart(url))
    r = client.post("/play-link", json={"url": "https://x.test/a.mp3"})
    assert r.status_code == 400 and "cannot reach x.test" in r.get_json()["error"]
    assert rows() == []


def test_real_audio_wins_over_wrong_content_type(client, web):
    web["https://x.test/a.mp3"] = {"ctype": "text/html"}       # body is a real MP3
    r = client.post("/play-link", json={"url": "https://x.test/a.mp3"})
    assert r.status_code == 201 and rows()[0][4].endswith(".mp3")


def test_empty_file_rejected(client, web, app):
    web["https://x.test/a.mp3"] = {"body": b""}
    r = client.post("/play-link", json={"url": "https://x.test/a.mp3"})
    assert r.status_code == 400 and "empty" in r.get_json()["error"]
    assert rows() == []
    assert [f for f in os.listdir(appmod.AUDIO_DIR) if f.endswith(".part")] == []


def test_disk_error_has_its_own_message(client, web, app, monkeypatch):
    real_open = open

    def fail_open(path, *a, **kw):
        if str(path).endswith(".part"):
            raise OSError(28, "No space left on device")
        return real_open(path, *a, **kw)
    monkeypatch.setattr("builtins.open", fail_open)
    r = client.post("/play-link", json={"url": "https://x.test/a.mp3"})
    assert r.status_code == 400 and "save" in r.get_json()["error"]
    assert rows() == []
