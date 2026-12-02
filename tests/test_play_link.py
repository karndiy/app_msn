"""Play an mp3 (or video) link on the server: Dashboard form and HTTP API."""
import app as appmod


def rows():
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        return db.execute("SELECT text, kind, url, source FROM speeches ORDER BY id").fetchall()


def test_user_plays_mp3_link(user_client, app):
    r = user_client.post("/play-link", json={"url": "https://example.com/song.mp3", "title": "Song", "repeat": 2})
    assert r.status_code == 201
    d = r.get_json()
    assert d["kind"] == "audio" and d["text"] == "Song" and d["played_on_server"] is True
    assert d["audio_url"] == "https://example.com/song.mp3"
    assert app.played == [("audio", "https://example.com/song.mp3", 100)] * 2
    assert rows() == [("Song", "audio", "https://example.com/song.mp3", "web")]


def test_title_defaults_to_link_and_video_detected(client, app):
    d = client.post("/play-link", json={"url": "http://192.168.1.5/clip.mp4"}).get_json()
    assert d["text"] == "http://192.168.1.5/clip.mp4" and d["kind"] == "video"


def test_bad_links_rejected(client, app):
    for url in ["", "song.mp3", "file:///etc/passwd", "ftp://x/a.mp3", "javascript:alert(1)",
                "https://exa mple.com/a.mp3", "https://x/" + "a" * 2100]:
        r = client.post("/play-link", json={"url": url})
        assert r.status_code == 400 and r.get_json()["error"], url
    assert rows() == [] and app.played == []


def test_link_error_in_thai(client):
    client.set_cookie("ui_lang", "th")
    r = client.post("/play-link", json={"url": "song.mp3"})
    assert r.get_json()["error"].startswith("ลิงก์ต้องขึ้นต้นด้วย")


def test_quiet_hours_saves_but_does_not_play(client, app, monkeypatch):
    monkeypatch.setattr(appmod, "in_quiet_hours", lambda s, now=None: True)
    d = client.post("/play-link", json={"url": "https://example.com/a.mp3"}).get_json()
    assert d["played_on_server"] is False and "not played" in d["message"]
    assert app.played == [] and len(rows()) == 1


def test_form_post_without_javascript(client, app):
    r = client.post("/play-link", data={"url": "https://example.com/a.mp3", "title": "A"})
    assert r.status_code == 302 and rows()[0][0] == "A"
    r = client.post("/play-link", data={"url": "nope"}, follow_redirects=True)
    assert "must start with http" in r.get_data(as_text=True)


def test_api_plays_link_with_key(anon, api_key, app):
    r = anon.post("/api/speak", json={"url": "https://example.com/news.mp3", "title": "News"},
                  headers={"X-API-Key": api_key})
    assert r.status_code == 201 and r.get_json()["kind"] == "audio"
    assert rows() == [("News", "audio", "https://example.com/news.mp3", "api")]
    assert anon.post("/play-link", json={"url": "https://example.com/a.mp3"}).status_code == 401


def test_replay_link(client, app):
    sid = client.post("/play-link", json={"url": "https://example.com/a.mp3"}).get_json()["id"]
    app.played.clear()
    assert client.post(f"/player/replay/{sid}").status_code == 200
    assert app.played == [("audio", "https://example.com/a.mp3", 100)]


def test_dashboard_shows_link_form(user_client):
    html = user_client.get("/").get_data(as_text=True)
    assert 'id="linkForm"' in html and 'action="/play-link"' in html


def test_mqtt_link_still_plays(app):
    from mqtt_sub import parse_payload
    summary = appmod.handle_mqtt_payload(parse_payload(b"https://example.com/m.mp3"))
    assert summary.startswith("audio #")
    assert rows() == [("https://example.com/m.mp3", "audio", "https://example.com/m.mp3", "mqtt")]
    assert app.played == [("audio", "https://example.com/m.mp3", 100)]
