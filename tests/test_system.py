"""System page: resources, backup / restore, upkeep, scheduled restart, update and recovery."""
import io
import json
import os
import sqlite3
import subprocess
import time
import zipfile
from datetime import datetime

import pytest

import app as appmod
import recover
import system_tools as st


def make_db(path, note="hello"):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)")
        db.execute("CREATE TABLE speeches (id INTEGER PRIMARY KEY, text TEXT, filename TEXT)")
        db.execute("INSERT INTO speeches (text) VALUES (?)", (note,))


def note(path):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT text FROM speeches").fetchone()[0]


@pytest.fixture()
def home(tmp_path):
    base = tmp_path / "app"
    (base / "certs").mkdir(parents=True)
    (base / "certs" / "ca.crt").write_text("CERT")
    (base / ".secret_key").write_text("k1")
    (base / "audio").mkdir()
    (base / "audio" / "a.mp3").write_bytes(b"ID3")
    make_db(str(base / "tts.db"))
    return base


# ---------- resources ----------
def test_resources_snapshot(home):
    r = st.resources(st.CpuSampler(), str(home), str(home / "audio"), str(home / "tts.db"))
    for k in ("cpu_percent", "mem_total_mb", "disk_free_mb", "app_rss_mb", "audio_files", "db_kb", "uptime_s"):
        assert k in r
    assert r["audio_files"] == 1 and 0 <= r["cpu_percent"] <= 100


def test_warnings():
    r = {"temp_c": 82.0, "disk_free_mb": 300, "disk_total_mb": 30000, "throttled": 0x50001, "mem_available_mb": 40}
    assert [w[0] for w in st.warnings(r)] == ["temp", "disk", "power", "memory"]
    r = {"temp_c": 50.0, "disk_free_mb": 20000, "disk_total_mb": 30000, "throttled": 0, "mem_available_mb": 400}
    assert st.warnings(r) == []


# ---------- backup / restore ----------
def test_backup_and_restore_round_trip(home, tmp_path):
    bdir = str(tmp_path / "backups")
    name = st.make_backup(bdir, str(home / "tts.db"), str(home), include_audio=True,
                          audio_dir=str(home / "audio"), label="manual")
    assert st.BACKUP_RE.match(name) and oct(os.stat(os.path.join(bdir, name)).st_mode)[-3:] == "600"
    with zipfile.ZipFile(os.path.join(bdir, name)) as z:
        assert {"tts.db", ".secret_key", "certs/ca.crt", "audio/a.mp3", "manifest.json"} <= set(z.namelist())
    # change everything, then restore
    with sqlite3.connect(home / "tts.db") as db:
        db.execute("UPDATE speeches SET text = 'changed'")
    (home / ".secret_key").write_text("k2")
    (home / "certs" / "ca.crt").write_text("OTHER")
    (home / "audio" / "a.mp3").unlink()
    keep = sqlite3.connect(home / "tts.db")              # an open connection, like the running app
    man = st.restore_backup(os.path.join(bdir, name), str(home / "tts.db"), str(home), str(home / "audio"))
    assert man["app"] == "app-msn"
    assert keep.execute("SELECT text FROM speeches").fetchone()[0] == "hello"
    keep.close()
    assert (home / ".secret_key").read_text() == "k1" and (home / "certs" / "ca.crt").read_text() == "CERT"
    assert (home / "audio" / "a.mp3").exists()
    assert st.list_backups(bdir)[0]["audio"] is True


def _zip(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, data in files.items():
            z.writestr(n, data)
    buf.seek(0)
    return buf


def test_bad_backups_are_refused(home):
    man = json.dumps({"app": "app-msn"})
    db = (home / "tts.db").read_bytes()
    with pytest.raises(st.BackupError, match="not a zip"):
        st.check_backup(io.BytesIO(b"hello"))
    with pytest.raises(st.BackupError, match="manifest"):
        st.check_backup(_zip({"tts.db": db}))
    with pytest.raises(st.BackupError, match="Unexpected"):
        st.check_backup(_zip({"manifest.json": man, "tts.db": db, "certs/../../etc/x": "x"}))
    with pytest.raises(st.BackupError, match="damaged"):
        st.check_backup(_zip({"manifest.json": man, "tts.db": b"not a database" * 100}))
    other = home / "other.db"
    with sqlite3.connect(other) as c:
        c.execute("CREATE TABLE t (x)")
    with pytest.raises(st.BackupError, match="not an app-msn"):
        st.check_backup(_zip({"manifest.json": man, "tts.db": other.read_bytes()}))


def test_prune_keeps_newest_auto_backups_only(home, tmp_path):
    bdir = str(tmp_path / "b")
    manual = st.make_backup(bdir, str(home / "tts.db"), str(home), label="manual")
    autos = [st.make_backup(bdir, str(home / "tts.db"), str(home), label="auto") for _ in range(4)]
    removed = st.prune_backups(bdir, 2)
    left = {b["name"] for b in st.list_backups(bdir)}
    assert len(removed) == 2 and manual in left and len(left) == 3
    assert set(autos[-2:]) <= left


# ---------- upkeep ----------
def test_trim_audio(tmp_path):
    d = tmp_path / "audio"
    d.mkdir()
    old = time.time() - 3600
    for name, size in (("used1.mp3", 600_000), ("used2.mp3", 600_000), ("orphan.mp3", 100), ("_chime_bell.mp3", 10),
                       ("new-orphan.mp3", 10)):
        (d / name).write_bytes(b"x" * size)
        if name != "new-orphan.mp3":
            os.utime(d / name, (old, old))
    os.utime(d / "used1.mp3", (old - 100, old - 100))               # the oldest
    n, freed, used = st.trim_audio(str(d), {"used1.mp3", "used2.mp3"}, max_mb=1)
    left = set(os.listdir(d))
    assert left == {"used2.mp3", "_chime_bell.mp3", "new-orphan.mp3"} and used == ["used1.mp3"] and n == 2


def test_db_maintenance(home):
    with sqlite3.connect(home / "tts.db") as db:
        db.executemany("INSERT INTO speeches (text) VALUES (?)", [("x" * 1000,)] * 2000)
    with sqlite3.connect(home / "tts.db") as db:
        db.execute("DELETE FROM speeches")
    assert st.db_maintenance(str(home / "tts.db")) > 1_000_000


# ---------- update (git) ----------
def git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), *a], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def repos(tmp_path):
    origin, work, dev = tmp_path / "origin.git", tmp_path / "work", tmp_path / "dev"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(dev)], check=True, capture_output=True)
    for c in (dev,):
        git(c, "config", "user.email", "t@example.com")
        git(c, "config", "user.name", "t")
    (dev / "app.py").write_text("print('v1')\n")
    (dev / "requirements.txt").write_text("flask\n")
    git(dev, "add", ".")
    git(dev, "commit", "-qm", "v1")
    git(dev, "push", "-q", "origin", "HEAD:main")
    subprocess.run(["git", "clone", "-q", str(origin), str(work)], check=True, capture_output=True)
    return work, dev


def push(dev, text, msg):
    (dev / "app.py").write_text(text)
    git(dev, "commit", "-qam", msg)
    git(dev, "push", "-q", "origin", "HEAD:main")


def test_update_and_roll_back(repos, tmp_path):
    work, dev = repos
    state = str(tmp_path / "upd.json")
    assert st.check_updates(str(work))["behind"] == 0
    push(dev, "print('v2')\n", "v2")
    info = st.check_updates(str(work))
    assert info["behind"] == 1 and info["new"][0].endswith("v2")
    old, new = st.apply_update(str(work), state, log=lambda m: None)
    assert (work / "app.py").read_text() == "print('v2')\n"
    assert st.read_json(state)["previous"] == old
    with pytest.raises(st.UpdateError, match="up to date"):
        st.apply_update(str(work), state, log=lambda m: None)
    st.rollback(str(work), state, log=lambda m: None)
    assert (work / "app.py").read_text() == "print('v1')\n"
    with pytest.raises(st.UpdateError, match="no earlier version"):
        st.rollback(str(work), state, log=lambda m: None)


def test_broken_update_is_undone(repos, tmp_path):
    work, dev = repos
    push(dev, "def broken(:\n", "broken")
    with pytest.raises(st.UpdateError, match="does not compile"):
        st.apply_update(str(work), str(tmp_path / "upd.json"), log=lambda m: None)
    assert (work / "app.py").read_text() == "print('v1')\n"


def test_update_refuses_local_changes(repos, tmp_path):
    work, dev = repos
    push(dev, "print('v2')\n", "v2")
    (work / "app.py").write_text("print('mine')\n")
    with pytest.raises(st.UpdateError, match="local changes"):
        st.apply_update(str(work), str(tmp_path / "upd.json"), log=lambda m: None)


# ---------- recover.py (start-up checks) ----------
@pytest.fixture()
def rec(home, tmp_path, monkeypatch):
    for k, v in {"BASE": str(home), "DB": str(home / "tts.db"), "BACKUPS": str(tmp_path / "backups"),
                 "BOOT": str(tmp_path / "boot.json"), "UPDATE": str(tmp_path / "upd.json"),
                 "EVENTS": str(tmp_path / "events.json")}.items():
        monkeypatch.setattr(recover, k, v)
    return recover


def test_damaged_database_is_restored(rec, home):
    st.make_backup(rec.BACKUPS, rec.DB, str(home), label="auto")
    (home / "tts.db").write_bytes(b"garbage" * 1000)
    rec.main()
    assert note(rec.DB) == "hello"
    assert any(n.startswith("tts.db.damaged-") for n in os.listdir(home))
    ev = st.read_json(rec.EVENTS)["events"]
    assert ev[0]["action"] == "database restored" and not ev[0]["seen"]


def test_crashing_update_is_undone_after_three_starts(rec, repos, monkeypatch):
    work, dev = repos
    push(dev, "print('v2')\n", "v2")
    st.apply_update(str(work), rec.UPDATE, log=lambda m: None)
    monkeypatch.setattr(rec, "BASE", str(work))
    rec.main()
    rec.main()
    assert (work / "app.py").read_text() == "print('v2')\n"          # 2 starts: wait
    rec.main()
    assert (work / "app.py").read_text() == "print('v1')\n"          # 3rd start: undone
    assert st.read_json(rec.BOOT)["starts"] == 0
    assert st.read_json(rec.EVENTS)["events"][-1]["action"] == "update undone"


# ---------- the page and the app ----------
def test_system_page_admin_only(app, client, user_client):
    page = client.get("/system").get_data(as_text=True)
    assert "Backup and restore" in page and "Restart app" in page
    assert user_client.get("/system").status_code in (302, 403)
    assert user_client.post("/system/restart").status_code in (302, 403)
    r = client.get("/api/system/resources").get_json()
    assert "cpu_percent" in r and "warnings" in r


def wait_job():
    for _ in range(100):
        if appmod.JOBS.current["state"] != "running":
            return appmod.JOBS.current
        time.sleep(0.05)
    raise AssertionError("job still running")


def test_backup_download_restore(app, client, monkeypatch):
    restarts = []
    monkeypatch.setattr(appmod, "restart_app", lambda reason, delay=1.5: restarts.append(reason))
    client.post("/speak", data={"text": "ก่อนสำรอง"})
    assert client.post("/system/backup", json={"audio": False}).status_code == 200
    assert wait_job()["state"] == "ok"
    name = st.list_backups(appmod.BACKUP_DIR)[0]["name"]
    r = client.get(f"/system/backup/{name}")
    assert r.status_code == 200 and r.data[:2] == b"PK"
    data = r.data
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        db.execute("DELETE FROM speeches")
    r = client.post(f"/system/backup/{name}/restore")
    assert r.status_code == 200 and restarts == ["restored a backup"]
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        assert db.execute("SELECT text FROM speeches").fetchone()[0] == "ก่อนสำรอง"
    assert any("before-restore" in b["name"] for b in st.list_backups(appmod.BACKUP_DIR))
    # upload the downloaded file
    r = client.post("/system/restore-upload", data={"file": (io.BytesIO(data), "b.zip")},
                    content_type="multipart/form-data")
    assert r.status_code == 200
    r = client.post("/system/restore-upload", data={"file": (io.BytesIO(b"nope"), "x.zip")},
                    content_type="multipart/form-data")
    assert r.status_code == 400
    assert client.get("/system/backup/..%2Ftts.db").status_code == 404
    assert client.post(f"/system/backup/{name}/delete").get_json()["ok"]


def test_system_settings_validation(app, client):
    client.post("/system/settings", data={"sys_backup_time": "02:15", "sys_restart_time": "05:00",
                                          "sys_backup_keep": "3", "sys_audio_max_mb": "200",
                                          "sys_restart_enabled": "on", "sys_restart_days": ["0", "6"],
                                          "sys_backup_enabled": "on", "sys_alerts": "on"})
    with app.app_context():
        s = appmod.get_settings()
        assert (s["sys_backup_time"], s["sys_restart_days"], s["sys_backup_keep"]) == ("02:15", "06", 3)
        assert s["sys_restart_enabled"] and s["sys_audio_max_mb"] == 200
    r = client.post("/system/settings", data={"sys_backup_time": "25:00", "sys_restart_time": "05:00",
                                              "sys_backup_keep": "0", "sys_audio_max_mb": "1"}, follow_redirects=True)
    assert "HH:MM" in r.get_data(as_text=True)
    with app.app_context():
        assert appmod.get_settings()["sys_backup_time"] == "02:15"


def test_system_tick_runs_nightly_and_restart(app, monkeypatch):
    started, restarts = [], []
    monkeypatch.setattr(appmod.JOBS, "start", lambda name, fn: started.append(name) or True)
    monkeypatch.setattr(appmod, "restart_app", lambda reason, delay=1.5: restarts.append(reason))
    if os.path.exists(appmod.SYS_STATE):
        os.remove(appmod.SYS_STATE)
    with app.app_context():
        appmod.save_settings({"sys_backup_time": "03:00", "sys_restart_enabled": True,
                              "sys_restart_time": "04:30", "sys_restart_days": "0123456"})
        appmod.system_tick(datetime(2026, 12, 3, 2, 59, 30))
        assert started == []
        appmod.system_tick(datetime(2026, 12, 3, 3, 0, 15))
        appmod.system_tick(datetime(2026, 12, 3, 3, 10, 15))           # once a day
        assert started == ["nightly"]
        monkeypatch.setattr(appmod, "player_status", lambda: {"playing": True, "queued": 0})
        appmod.system_tick(datetime(2026, 12, 3, 4, 30, 15))
        assert restarts == []                                            # waits for playback
        monkeypatch.setattr(appmod, "player_status", lambda: {"playing": False, "queued": 0})
        appmod.system_tick(datetime(2026, 12, 3, 4, 31, 0))
        appmod.system_tick(datetime(2026, 12, 3, 4, 32, 0))
        assert restarts == ["scheduled restart"]


def test_health_alert_once(app, monkeypatch):
    monkeypatch.setattr(appmod.system_tools, "warnings", lambda r: [("temp", "CPU temperature is {n} °C. Check the cooling.", {"n": 85})])
    appmod._alerted.clear()
    with app.app_context():
        appmod.save_settings({"sys_backup_time": "03:00", "default_lang": "en"})
        appmod.system_tick(datetime(2026, 12, 3, 12, 5, 0))
        appmod.system_tick(datetime(2026, 12, 3, 12, 10, 0))
        rows = appmod.get_db().execute("SELECT text, source FROM speeches WHERE category = 'noti'").fetchall()
    assert len(rows) == 1 and rows[0]["source"] == "system" and "85" in rows[0]["text"]


def test_optimize_job(app, client):
    os.makedirs(appmod.AUDIO_DIR, exist_ok=True)
    orphan = os.path.join(appmod.AUDIO_DIR, "orphan-test.mp3")
    with open(orphan, "wb") as f:
        f.write(b"x")
    os.utime(orphan, (time.time() - 3600,) * 2)
    client.post("/system/optimize")
    job = wait_job()
    assert job["state"] == "ok", job["log"]
    assert not os.path.exists(orphan)


def test_recovery_events_become_one_alert(app):
    st.write_json(appmod.RECOVERY_FILE, {"events": [{"time": "t", "action": "update undone", "detail": "went back", "seen": False}]})
    with app.app_context():
        appmod.save_settings({"default_lang": "en"})
        appmod.announce_recovery()
        appmod.announce_recovery()
        n = appmod.get_db().execute("SELECT COUNT(*) FROM speeches WHERE source = 'system'").fetchone()[0]
    assert n == 1
    os.remove(appmod.RECOVERY_FILE)
