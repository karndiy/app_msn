"""Login, first-run setup, admin / user roles and account management."""
import pytest
from conftest import PASSWORD, login

import app as appmod


def db_exec(sql, args=()):
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        return db.execute(sql, args).fetchall()


def add_phrase_and_schedule():
    db_exec("INSERT INTO phrases (label, text, lang, created_at) VALUES ('L', 'hello', 'en', 'now')")
    db_exec("INSERT INTO schedules (text, lang, time, created_at) VALUES ('bell', 'en', '08:00', 'now')")
    return db_exec("SELECT id FROM phrases")[0][0], db_exec("SELECT id FROM schedules")[0][0]


# ---------- first start ----------
def test_first_start_creates_admin(anon):
    db_exec("DELETE FROM users")
    assert anon.get("/").headers["Location"].endswith("/setup")
    assert anon.get("/login").headers["Location"].endswith("/setup")
    r = anon.post("/setup", data={"username": "boss", "password": "abcdef", "password2": "nope00"})
    assert "different" in r.get_data(as_text=True)
    r = anon.post("/setup", data={"username": "boss", "password": "abc", "password2": "abc"})
    assert "at least 6" in r.get_data(as_text=True)
    r = anon.post("/setup", data={"username": "boss", "password": "abcdef", "password2": "abcdef"})
    assert r.status_code == 302
    assert db_exec("SELECT username, role FROM users") == [("boss", "admin")]
    assert anon.get("/users").status_code == 200          # logged in straight away, as admin
    # setup can never be used again
    assert anon.get("/setup").headers["Location"].endswith("/login")
    anon.post("/setup", data={"username": "evil", "password": "abcdef", "password2": "abcdef"})
    assert len(db_exec("SELECT * FROM users")) == 1


# ---------- login / logout ----------
def test_anonymous_is_sent_to_login(anon):
    r = anon.get("/history?q=x")
    assert r.status_code == 302 and "/login?next=/history?q%3Dx" in r.headers["Location"]
    assert anon.get("/api/speeches").status_code == 401
    r = anon.post("/speak", json={"text": "hi", "lang": "en"})
    assert r.status_code == 401 and r.get_json()["error"]
    assert anon.get("/help").status_code == 302


def test_public_endpoints(anon, api_key):
    assert anon.get("/api/health").status_code == 200
    assert anon.get("/login").status_code == 200
    assert anon.get("/static/style.css").status_code == 200
    assert anon.get("/lang/th?next=/login").status_code == 302
    # programs keep using API keys, no login needed
    assert anon.post("/api/speak", json={"text": "hi"}, headers={"X-API-Key": api_key}).status_code == 201


def test_login_logout(anon):
    r = login(anon, "admin", "wrong")
    assert r.status_code == 401 and "Wrong username or password" in r.get_data(as_text=True)
    r = anon.post("/login", data={"username": "ADMIN", "password": PASSWORD, "next": "/history"})
    assert r.headers["Location"].endswith("/history")         # username is not case sensitive
    assert anon.get("/").status_code == 200
    assert db_exec("SELECT last_login_at FROM users WHERE username='admin'")[0][0]
    anon.post("/logout")
    assert anon.get("/").status_code == 302


def test_login_next_cannot_leave_site(anon):
    r = anon.post("/login", data={"username": "user", "password": PASSWORD, "next": "//evil.example"})
    assert r.headers["Location"] == "/"


def test_login_rate_limit(anon):
    for _ in range(appmod.LOGIN_MAX_FAILS):
        login(anon, "admin", "wrong")
    r = login(anon, "admin")                                   # even the right password waits
    assert r.status_code == 401 and "Too many failed attempts" in r.get_data(as_text=True)


def test_cross_site_post_blocked(client):
    r = client.post("/speak", json={"text": "hi", "lang": "en"}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403
    r = client.post("/speak", json={"text": "hi", "lang": "en"}, headers={"Origin": "http://localhost"})
    assert r.status_code == 201


# ---------- roles ----------
@pytest.mark.parametrize("path", ["/", "/history", "/phrases", "/schedule", "/help", "/account"])
def test_user_can_open(user_client, path):
    assert user_client.get(path).status_code == 200


@pytest.mark.parametrize("path", ["/settings", "/keys", "/users"])
def test_user_cannot_open_admin_pages(user_client, path):
    r = user_client.get(path)
    assert r.status_code == 403 and "Admins only" in r.get_data(as_text=True)


def test_user_can_announce(user_client, app):
    r = user_client.post("/speak", json={"text": "hello", "lang": "en"})
    assert r.status_code == 201
    sid = r.get_json()["id"]
    pid, _sid = add_phrase_and_schedule()
    assert user_client.post(f"/phrases/{pid}/speak").status_code == 201
    assert user_client.post(f"/player/replay/{sid}").status_code == 200
    assert user_client.post("/player/stop").status_code == 200
    assert user_client.get("/api/speeches").status_code == 200


def test_user_cannot_change_things(user_client):
    sid = user_client.post("/speak", json={"text": "hello", "lang": "en"}).get_json()["id"]
    pid, sch = add_phrase_and_schedule()
    blocked = [
        ("/phrases", {"label": "x", "text": "x", "lang": "en"}),
        (f"/phrases/{pid}/delete", {}),
        ("/schedule", {"text": "x", "lang": "en", "time": "08:00", "mode": "repeat", "days": "0"}),
        (f"/schedule/{sch}/toggle", {}),
        (f"/schedule/{sch}/run", {}),
        (f"/schedule/{sch}/delete", {}),
        (f"/delete/{sid}", {}),
        ("/settings", {"theme": "dark"}),
        ("/settings/test-sound", {}),
        ("/users", {"username": "x2", "password": "abcdef", "role": "admin"}),
        ("/users/1", {"role": "admin"}),
    ]
    for url, data in blocked:
        assert user_client.post(url, data=data).status_code == 403, url
    assert len(db_exec("SELECT * FROM phrases")) == 1
    assert len(db_exec("SELECT * FROM schedules WHERE enabled = 1")) == 1
    assert len(db_exec("SELECT * FROM speeches")) == 1         # nothing deleted
    assert db_exec("SELECT role FROM users WHERE username='user'") == [("user",)]


def test_user_pages_hide_admin_controls(user_client, client):
    add_phrase_and_schedule()
    user_client.post("/speak", json={"text": "hello", "lang": "en"})
    for c, admin in ((user_client, False), (client, True)):
        nav = c.get("/").get_data(as_text=True)
        assert ('href="/settings"' in nav) is admin and ('href="/users"' in nav) is admin
        assert ('action="/delete/' in nav) is admin
        assert ('data-admin="1"' in nav) is admin
        page = c.get("/phrases").get_data(as_text=True)
        assert ("/delete" in page) is admin and ('name="label"' in page) is admin
        page = c.get("/schedule").get_data(as_text=True)
        assert ('id="schedForm"' in page) is admin and ("/toggle" in page) is admin


# ---------- managing accounts ----------
def test_admin_adds_and_removes_users(client, anon):
    assert client.post("/users", data={"username": "bob", "password": "abcdef", "role": "user"}).status_code == 302
    assert db_exec("SELECT role FROM users WHERE username='bob'") == [("user",)]
    client.post("/users", data={"username": "Bob", "password": "abcdef", "role": "user"})   # duplicate
    client.post("/users", data={"username": "a b", "password": "abcdef", "role": "user"})   # bad name
    client.post("/users", data={"username": "carl", "password": "abc", "role": "user"})     # too short
    client.post("/users", data={"username": "dave", "password": "abcdef", "role": "root"})  # bad role
    assert len(db_exec("SELECT * FROM users")) == 3
    assert login(anon, "bob", "abcdef").status_code == 302
    bob = db_exec("SELECT id FROM users WHERE username='bob'")[0][0]
    client.post(f"/users/{bob}/delete")
    assert db_exec("SELECT * FROM users WHERE username='bob'") == []
    assert anon.get("/").status_code == 302                     # deleted account is logged out


def test_role_change_and_password_reset(client, anon):
    uid = db_exec("SELECT id FROM users WHERE username='user'")[0][0]
    login(anon, "user")
    assert anon.get("/settings").status_code == 403
    client.post(f"/users/{uid}", data={"role": "admin"})
    assert anon.get("/settings").status_code == 200             # takes effect at once
    client.post(f"/users/{uid}", data={"role": "admin", "password": "newpass1"})
    assert anon.get("/").status_code == 302                     # new password: old login ends
    assert login(anon, "user", "newpass1").status_code == 302


def test_last_admin_is_protected(client):
    me = db_exec("SELECT id FROM users WHERE username='admin'")[0][0]
    client.post(f"/users/{me}", data={"role": "user"})
    client.post(f"/users/{me}/delete")
    assert db_exec("SELECT role FROM users WHERE id=?", (me,)) == [("admin",)]
    assert client.get("/users").status_code == 200


def test_change_own_password(user_client, app):
    other = app.test_client()
    login(other, "user")
    r = user_client.post("/account", data={"current": "bad", "password": "newpass1", "password2": "newpass1"},
                         follow_redirects=True)
    assert "Current password is wrong" in r.get_data(as_text=True)
    user_client.post("/account", data={"current": PASSWORD, "password": "newpass1", "password2": "newpass2"})
    user_client.post("/account", data={"current": PASSWORD, "password": "newpass1", "password2": "newpass1"})
    assert user_client.get("/").status_code == 200              # this browser stays logged in
    assert other.get("/").status_code == 302                    # other browsers are logged out
    assert login(other, "user", "newpass1").status_code == 302


def test_cli_user_commands(app):
    runner = app.test_cli_runner()
    r = runner.invoke(args=["create-user", "ops", "--role", "admin", "--password", "abcdef"])
    assert r.exit_code == 0, r.output
    assert db_exec("SELECT role FROM users WHERE username='ops'") == [("admin",)]
    assert runner.invoke(args=["create-user", "ops", "--password", "abcdef"]).exit_code != 0
    assert runner.invoke(args=["set-password", "ops", "--password", "zzzzzz"]).exit_code == 0
    assert runner.invoke(args=["set-password", "nobody", "--password", "zzzzzz"]).exit_code != 0
    assert "ops" in runner.invoke(args=["list-users"]).output


def test_login_page_in_thai(anon):
    anon.set_cookie("ui_lang", "th")
    html = anon.get("/login").get_data(as_text=True)
    assert "เข้าสู่ระบบ" in html and 'lang="th"' in html
