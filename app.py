"""Text-to-Speech dashboard: Flask + SQLite + gTTS."""
import functools
import hashlib
import os
import queue
import secrets
import shutil
import sqlite3
import subprocess
import threading
import uuid
from datetime import date, datetime, timedelta
from importlib.metadata import PackageNotFoundError, version as pkg_version

import click
from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, send_from_directory, url_for)
from gtts import gTTS

from mqtt_sub import MqttSubscriber

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "tts.db")
AUDIO_DIR = os.path.join(BASE_DIR, "audio")
MAX_TEXT_LEN = 5000
HISTORY_PAGE_SIZE = 20

LANGUAGES = {
    "th": "Thai",
    "en": "English",
    "ja": "Japanese",
    "zh-CN": "Chinese (Mandarin)",
    "ko": "Korean",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
}

TEST_PHRASES = {
    "th": "ทดสอบเสียง หนึ่ง สอง สาม",
    "en": "Sound test. One, two, three.",
}

# Settings stored in SQLite. Value type comes from the default.
DEFAULT_SETTINGS = {
    "default_lang": "th",
    "default_slow": False,
    "play_on_server": os.environ.get("PLAY_ON_SERVER", "1") == "1",
    "server_volume": 100,       # 0-100, passed to ffplay
    "poll_seconds": 2,          # how often browsers check for new messages
    "theme": "system",          # light | warm | dark | system
    # MQTT / MQTTS subscriber (see mqtt_sub.py for payload formats)
    "mqtt_enabled": False,
    "mqtt_host": "",
    "mqtt_port": 8883,
    "mqtt_tls": True,
    "mqtt_tls_insecure": False,  # skip certificate check (self-signed brokers)
    "mqtt_ca_file": "",          # path to the broker's CA certificate (.crt/.pem), if private
    "mqtt_username": "",
    "mqtt_password": "",
    "mqtt_topic": "appmsn/speak",
    "mqtt_qos": 1,
    "mqtt_client_id": "",
}
SOURCES = {"web": "Web", "api": "API", "mqtt": "MQTT"}
THEMES = {"light": "Light", "warm": "Warm", "dark": "Dark", "system": "System"}

try:
    GTTS_VERSION = pkg_version("gTTS")
except PackageNotFoundError:
    GTTS_VERSION = "unknown"

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-change-me")
os.makedirs(AUDIO_DIR, exist_ok=True)


# ---------- Database ----------
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA synchronous=NORMAL")  # fewer SD-card fsyncs (safe with WAL)
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    with sqlite3.connect(DB_PATH) as db:
        db.execute("PRAGMA journal_mode=WAL")  # readers don't block the writer
        db.execute(
            """CREATE TABLE IF NOT EXISTS speeches (
                   id         INTEGER PRIMARY KEY AUTOINCREMENT,
                   text       TEXT    NOT NULL,
                   lang       TEXT    NOT NULL,
                   slow       INTEGER NOT NULL DEFAULT 0,
                   filename   TEXT    NOT NULL UNIQUE,
                   created_at TEXT    NOT NULL,
                   source     TEXT    NOT NULL DEFAULT 'web'
               )"""
        )
        cols = {r[1] for r in db.execute("PRAGMA table_info(speeches)")}
        if "source" not in cols:  # migrate databases created before this column existed
            db.execute("ALTER TABLE speeches ADD COLUMN source TEXT NOT NULL DEFAULT 'web'")
        if "kind" not in cols:  # tts | audio | video (audio/video = played from a link)
            db.execute("ALTER TABLE speeches ADD COLUMN kind TEXT NOT NULL DEFAULT 'tts'")
        if "url" not in cols:
            db.execute("ALTER TABLE speeches ADD COLUMN url TEXT")
        db.execute("CREATE INDEX IF NOT EXISTS idx_speeches_created ON speeches(created_at)")
        db.execute("CREATE INDEX IF NOT EXISTS idx_speeches_source ON speeches(source)")
        db.execute(
            """CREATE TABLE IF NOT EXISTS api_keys (
                   id           INTEGER PRIMARY KEY AUTOINCREMENT,
                   name         TEXT    NOT NULL,
                   key_hash     TEXT    NOT NULL UNIQUE,
                   created_at   TEXT    NOT NULL,
                   last_used_at TEXT,
                   revoked      INTEGER NOT NULL DEFAULT 0
               )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS settings (
                   key   TEXT PRIMARY KEY,
                   value TEXT NOT NULL
               )"""
        )


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


# ---------- Settings ----------
def _decode(default, raw):
    if isinstance(default, bool):
        return raw == "1"
    if isinstance(default, int):
        try:
            return int(raw)
        except ValueError:
            return default
    return raw


def get_settings():
    if "settings" not in g:
        stored = dict(get_db().execute("SELECT key, value FROM settings").fetchall())
        g.settings = {k: _decode(d, stored[k]) if k in stored else d
                      for k, d in DEFAULT_SETTINGS.items()}
    return g.settings


def save_settings(values):
    db = get_db()
    for k, v in values.items():
        raw = ("1" if v else "0") if isinstance(v, bool) else str(v)
        db.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                   "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (k, raw))
    db.commit()
    g.pop("settings", None)


@app.context_processor
def inject_globals():
    last_id = get_db().execute("SELECT COALESCE(MAX(id), 0) FROM speeches").fetchone()[0]
    return {"settings": get_settings(), "languages": LANGUAGES, "themes": THEMES,
            "sources": SOURCES, "last_id": last_id}


# ---------- API keys ----------
def hash_key(key):
    return hashlib.sha256(key.encode()).hexdigest()


def _key_from_request():
    key = request.headers.get("X-API-Key", "")
    if not key:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            key = auth[7:]
    return key.strip()


def require_api_key(view):
    """Reject the request with 401 unless it carries a valid, non-revoked API key."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        key = _key_from_request()
        if not key:
            return jsonify(error="Missing API key. Send it in the X-API-Key header."), 401
        db = get_db()
        row = db.execute(
            "SELECT id FROM api_keys WHERE key_hash = ? AND revoked = 0", (hash_key(key),)
        ).fetchone()
        if row is None:
            return jsonify(error="Invalid or revoked API key."), 401
        db.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now_iso(), row["id"]))
        db.commit()
        return view(*args, **kwargs)
    return wrapped


# ---------- Server-side playback (queued, one at a time) ----------
_play_queue: "queue.Queue[tuple[str, str, int]]" = queue.Queue()  # (kind, path/url, volume)
_player_started = False
_player_lock = threading.Lock()
_current_proc = None
FFPLAY = shutil.which("ffplay")
CVLC = shutil.which("cvlc")  # VLC uses the Pi's hardware video decoder


def _player_cmd(kind, target, volume):
    if kind == "video":
        if CVLC:
            return [CVLC, "--play-and-exit", "--fullscreen", "--no-video-title-show",
                    "--quiet", "--gain", f"{volume / 100:.2f}", target]
        return [FFPLAY, "-fs", "-autoexit", "-loglevel", "quiet", "-volume", str(volume), target]
    return [FFPLAY, "-nodisp", "-autoexit", "-loglevel", "quiet", "-volume", str(volume), target]


def _player_env():
    """Let video players find the desktop (Wayland) even when run from systemd."""
    env = os.environ.copy()
    run_dir = env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    if "WAYLAND_DISPLAY" not in env and os.path.exists(os.path.join(run_dir, "wayland-0")):
        env["WAYLAND_DISPLAY"] = "wayland-0"
    return env


def _player_worker():
    global _current_proc
    while True:
        kind, target, volume = _play_queue.get()
        try:
            proc = subprocess.Popen(_player_cmd(kind, target, volume), env=_player_env(),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
            _current_proc = proc
            try:
                proc.wait(timeout=4 * 3600 if kind == "video" else 1800)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        except Exception:
            app.logger.exception("Playback failed")
        finally:
            _current_proc = None
            _play_queue.task_done()


def play_on_server(target, kind="tts", force=False):
    """Queue a file path or http(s) link for the server speaker/screen. Returns True if queued."""
    s = get_settings()
    if not (s["play_on_server"] or force) or not FFPLAY:
        return False
    global _player_started
    with _player_lock:
        if not _player_started:
            threading.Thread(target=_player_worker, daemon=True).start()
            _player_started = True
    _play_queue.put((kind, target, s["server_volume"]))
    return True


def stop_playback():
    """Stop whatever is playing on the server and drop everything queued."""
    while True:
        try:
            _play_queue.get_nowait()
            _play_queue.task_done()
        except queue.Empty:
            break
    proc = _current_proc
    if proc is not None and proc.poll() is None:
        proc.terminate()


# ---------- Core ----------
class SpeechError(ValueError):
    pass


def create_speech(text, lang=None, slow=None, source="web"):
    """Validate, synthesize, store, and queue playback. Returns the DB row."""
    s = get_settings()
    lang = lang or s["default_lang"]
    slow = s["default_slow"] if slow is None else slow
    text = (text or "").strip()
    if not text:
        raise SpeechError("Please enter some text.")
    if len(text) > MAX_TEXT_LEN:
        raise SpeechError(f"Text too long (max {MAX_TEXT_LEN} characters).")
    if lang not in LANGUAGES:
        raise SpeechError("Unsupported language.")

    filename = f"{uuid.uuid4().hex}.mp3"
    try:
        gTTS(text=text, lang=lang, slow=slow).save(os.path.join(AUDIO_DIR, filename))
    except Exception as exc:  # network errors, gTTS API errors
        app.logger.exception("TTS failed")
        raise SpeechError(f"Could not generate speech: {exc}") from exc

    db = get_db()
    cur = db.execute(
        "INSERT INTO speeches (text, lang, slow, filename, created_at, source) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (text, lang, int(slow), filename, now_iso(), source),
    )
    db.commit()
    play_on_server(os.path.join(AUDIO_DIR, filename))
    return db.execute("SELECT * FROM speeches WHERE id = ?", (cur.lastrowid,)).fetchone()


def create_link(url, kind, title, source="mqtt"):
    """Store an audio/video link in history and queue it on the server player."""
    if kind not in ("audio", "video"):
        raise SpeechError("Link type must be audio or video.")
    title = (title or url).strip()[:MAX_TEXT_LEN]
    db = get_db()
    cur = db.execute(
        "INSERT INTO speeches (text, lang, slow, filename, created_at, source, kind, url) "
        "VALUES (?, '', 0, ?, ?, ?, ?, ?)",
        (title, f"link-{uuid.uuid4().hex}", now_iso(), source, kind, url),
    )
    db.commit()
    play_on_server(url, kind=kind)
    return db.execute("SELECT * FROM speeches WHERE id = ?", (cur.lastrowid,)).fetchone()


def handle_mqtt_payload(p):
    """Called on the MQTT thread with a parsed payload. Returns a short summary for the status."""
    with app.app_context():
        if p["kind"] == "stop":
            stop_playback()
            return "stop playback"
        if p["kind"] == "tts":
            row = create_speech(p["text"], p["lang"], p["slow"], source="mqtt")
        else:
            row = create_link(p["url"], p["kind"], p["title"])
        return f"{row['kind']} #{row['id']}: {row['text'][:60]}"


mqtt_client = MqttSubscriber(handle_mqtt_payload, app.logger)


def kind_label(row):
    return {"audio": "Audio link", "video": "Video link"}.get(
        row["kind"], LANGUAGES.get(row["lang"], row["lang"]))


def media_url(row, download=False):
    if row["kind"] != "tts":
        return row["url"]
    return url_for("audio", filename=row["filename"], download=1 if download else None)


app.jinja_env.globals.update(kind_label=kind_label, media_url=media_url)


def to_dict(row):
    return {
        "id": row["id"],
        "text": row["text"],
        "lang": row["lang"],
        "lang_name": kind_label(row),
        "kind": row["kind"],
        "slow": bool(row["slow"]),
        "source": row["source"],
        "created_at": row["created_at"],
        "audio_url": media_url(row),
        "download_url": media_url(row, download=True),
        "delete_url": url_for("delete", speech_id=row["id"]),
    }


def get_stats():
    db = get_db()
    today = date.today()
    start = (today - timedelta(days=6)).isoformat()
    per_day = dict(db.execute(
        "SELECT substr(created_at, 1, 10) d, COUNT(*) FROM speeches "
        "WHERE created_at >= ? GROUP BY d", (start,)).fetchall())
    days = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        days.append({"label": d.strftime("%a"), "date": d.isoformat(),
                     "count": per_day.get(d.isoformat(), 0)})
    peak = max((d["count"] for d in days), default=0) or 1
    for d in days:
        d["pct"] = round(d["count"] * 100 / peak)
    return {
        "total": db.execute("SELECT COUNT(*) FROM speeches").fetchone()[0],
        "today": per_day.get(today.isoformat(), 0),
        "api": db.execute("SELECT COUNT(*) FROM speeches WHERE source = 'api'").fetchone()[0],
        "active_keys": db.execute("SELECT COUNT(*) FROM api_keys WHERE revoked = 0").fetchone()[0],
        "days": days,
    }


# ---------- Pages ----------
@app.route("/")
def index():
    recent = get_db().execute("SELECT * FROM speeches ORDER BY id DESC LIMIT 10").fetchall()
    return render_template("dashboard.html", page="dashboard", speeches=recent,
                           stats=get_stats(), ffplay_ok=bool(FFPLAY))


@app.route("/history")
def history():
    q = request.args.get("q", "").strip()
    lang = request.args.get("lang", "")
    source = request.args.get("source", "")
    page = max(request.args.get("page", 1, type=int), 1)

    where, params = [], []
    if q:
        where.append("text LIKE ?")
        params.append(f"%{q}%")
    if lang in LANGUAGES:
        where.append("lang = ?")
        params.append(lang)
    if source in SOURCES:
        where.append("source = ?")
        params.append(source)
    clause = f"WHERE {' AND '.join(where)}" if where else ""

    db = get_db()
    total = db.execute(f"SELECT COUNT(*) FROM speeches {clause}", params).fetchone()[0]
    pages = max((total + HISTORY_PAGE_SIZE - 1) // HISTORY_PAGE_SIZE, 1)
    page = min(page, pages)
    rows = db.execute(
        f"SELECT * FROM speeches {clause} ORDER BY id DESC LIMIT ? OFFSET ?",
        params + [HISTORY_PAGE_SIZE, (page - 1) * HISTORY_PAGE_SIZE],
    ).fetchall()
    return render_template("history.html", page="history", speeches=rows, total=total,
                           page_no=page, pages=pages, q=q, lang=lang, source=source,
                           filtered=bool(where))


@app.route("/keys")
def keys():
    rows = get_db().execute("SELECT * FROM api_keys ORDER BY revoked, id DESC").fetchall()
    return render_template("keys.html", page="keys", keys=rows,
                           host_url=request.host_url.rstrip("/"),
                           gtts_version=GTTS_VERSION, mqtt=get_settings())


@app.route("/settings", methods=["GET", "POST"])
def settings_page():
    if request.method == "POST":
        f = request.form
        errors = []
        lang = f.get("default_lang", "th")
        if lang not in LANGUAGES:
            errors.append("Unsupported default language.")
        try:
            volume = int(f.get("server_volume", 100))
            poll = int(f.get("poll_seconds", 2))
        except ValueError:
            volume, poll = -1, -1
        if not 0 <= volume <= 100:
            errors.append("Volume must be between 0 and 100.")
        if not 1 <= poll <= 60:
            errors.append("Check interval must be between 1 and 60 seconds.")
        theme = f.get("theme", "system")
        if theme not in THEMES:
            errors.append("Unknown theme.")
        cur = get_settings()
        mqtt = {
            "mqtt_enabled": f.get("mqtt_enabled") == "on",
            "mqtt_host": f.get("mqtt_host", "").strip(),
            "mqtt_tls": f.get("mqtt_tls") == "on",
            "mqtt_tls_insecure": f.get("mqtt_tls_insecure") == "on",
            "mqtt_ca_file": f.get("mqtt_ca_file", "").strip(),
            "mqtt_username": f.get("mqtt_username", "").strip(),
            # blank password field = keep the saved one (it is never sent back to the page)
            "mqtt_password": ("" if f.get("mqtt_password_clear") == "on"
                              else f.get("mqtt_password") or cur["mqtt_password"]),
            "mqtt_topic": f.get("mqtt_topic", "").strip(),
            "mqtt_client_id": f.get("mqtt_client_id", "").strip(),
        }
        try:
            mqtt["mqtt_port"] = int(f.get("mqtt_port", 8883))
            mqtt["mqtt_qos"] = int(f.get("mqtt_qos", 1))
        except ValueError:
            mqtt["mqtt_port"], mqtt["mqtt_qos"] = 0, -1
        if not 1 <= mqtt["mqtt_port"] <= 65535:
            errors.append("MQTT port must be between 1 and 65535.")
        if mqtt["mqtt_qos"] not in (0, 1, 2):
            errors.append("MQTT QoS must be 0, 1 or 2.")
        if mqtt["mqtt_ca_file"] and not os.path.isfile(mqtt["mqtt_ca_file"]):
            errors.append("CA certificate file not found on the server.")
        if mqtt["mqtt_enabled"] and not (mqtt["mqtt_host"] and mqtt["mqtt_topic"]):
            errors.append("MQTT needs a broker host and a topic.")
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            save_settings({
                "default_lang": lang,
                "default_slow": f.get("default_slow") == "on",
                "play_on_server": f.get("play_on_server") == "on",
                "server_volume": volume,
                "poll_seconds": poll,
                "theme": theme,
                **mqtt,
            })
            mqtt_client.reconfigure(get_settings())
            flash("Settings saved.", "success")
        return redirect(url_for("settings_page"))
    return render_template("settings.html", page="settings", ffplay_ok=bool(FFPLAY),
                           mqtt=mqtt_client.status)


@app.get("/api/mqtt/status")
def mqtt_status():
    return jsonify(mqtt_client.status)


@app.post("/player/stop")
def player_stop():
    stop_playback()
    return jsonify(ok=True, message="Playback stopped.")


@app.post("/settings/test-sound")
def test_sound():
    """Play a short phrase on the server speaker (not saved to history)."""
    lang = get_settings()["default_lang"]
    phrase = TEST_PHRASES.get(lang, TEST_PHRASES["en"])
    path = os.path.join(AUDIO_DIR, f"_test_{lang}.mp3")
    try:
        if not os.path.exists(path):
            gTTS(text=phrase, lang=lang if lang in TEST_PHRASES else "en").save(path)
    except Exception as exc:
        return jsonify(error=f"Could not generate test sound: {exc}"), 502
    if not play_on_server(path, force=True):
        return jsonify(error="ffplay is not installed on the server."), 500
    return jsonify(ok=True, message="Playing test sound on the server speaker.")


# ---------- Actions / API ----------
def _speak_json(source):
    data = request.get_json(silent=True) or request.form
    slow = data.get("slow")
    if isinstance(slow, str):
        slow = slow.lower() in ("1", "true", "on", "yes")
    try:
        row = create_speech(data.get("text"), data.get("lang"),
                            None if slow is None else bool(slow), source=source)
    except SpeechError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(to_dict(row)), 201


@app.post("/speak")
def speak():
    """Used by the web page: JSON (fetch) or a plain HTML form post (no JavaScript)."""
    if request.is_json:
        return _speak_json("web")
    try:
        create_speech(request.form.get("text"), request.form.get("lang"),
                      request.form.get("slow") == "on")
        flash("Speech generated!", "success")
    except SpeechError as exc:
        flash(str(exc), "error")
    return redirect(url_for("index"))


@app.post("/api/speak")
@require_api_key
def api_speak():
    """For other programs. Header X-API-Key: <key>. Body: {"text": "...", "lang": "th", "slow": false}"""
    return _speak_json("api")


@app.get("/api/speeches")
def api_speeches():
    """List speeches newer than ?after_id=N (used by the page to auto-play new messages)."""
    after_id = request.args.get("after_id", 0, type=int)
    rows = get_db().execute(
        "SELECT * FROM speeches WHERE id > ? ORDER BY id ASC LIMIT 50", (after_id,)
    ).fetchall()
    return jsonify([to_dict(r) for r in rows])


@app.get("/audio/<path:filename>")
def audio(filename):
    download = request.args.get("download") == "1"
    return send_from_directory(AUDIO_DIR, filename, mimetype="audio/mpeg",
                               as_attachment=download)


@app.post("/delete/<int:speech_id>")
def delete(speech_id):
    db = get_db()
    row = db.execute("SELECT filename FROM speeches WHERE id = ?", (speech_id,)).fetchone()
    if row is None:
        abort(404)
    path = os.path.join(AUDIO_DIR, row["filename"])
    if os.path.exists(path):
        os.remove(path)
    db.execute("DELETE FROM speeches WHERE id = ?", (speech_id,))
    db.commit()
    flash("Deleted.", "success")
    nxt = request.form.get("next", "")
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("index"))


# ---------- CLI: flask --app app create-key|list-keys|revoke-key ----------
@app.cli.command("create-key")
@click.argument("name")
def create_key_cmd(name):
    """Create an API key. It is shown only once."""
    key = "tts_" + secrets.token_urlsafe(32)
    with sqlite3.connect(DB_PATH) as db:
        db.execute("INSERT INTO api_keys (name, key_hash, created_at) VALUES (?, ?, ?)",
                   (name, hash_key(key), now_iso()))
    click.echo(f"API key for '{name}' (save it now, it will not be shown again):\n{key}")


@app.cli.command("list-keys")
def list_keys_cmd():
    """List API keys (the keys themselves are not stored, only their hashes)."""
    with sqlite3.connect(DB_PATH) as db:
        rows = db.execute("SELECT id, name, created_at, last_used_at, revoked FROM api_keys").fetchall()
    if not rows:
        click.echo("No API keys. Create one with: flask --app app create-key <name>")
    for r in rows:
        status = "REVOKED" if r[4] else "active"
        click.echo(f"#{r[0]}  {r[1]:<20} {status:<8} created {r[2]}  last used {r[3] or '-'}")


@app.cli.command("revoke-key")
@click.argument("key_id", type=int)
def revoke_key_cmd(key_id):
    """Revoke an API key by its id (see list-keys)."""
    with sqlite3.connect(DB_PATH) as db:
        n = db.execute("UPDATE api_keys SET revoked = 1 WHERE id = ?", (key_id,)).rowcount
    click.echo(f"Revoked key #{key_id}." if n else f"No key #{key_id}.")


init_db()

def start_mqtt():
    with app.app_context():
        mqtt_client.reconfigure(get_settings())


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 80))
    if os.environ.get("FLASK_DEBUG") == "1":  # dev only: auto-reload + debugger
        if os.environ.get("WERKZEUG_RUN_MAIN") == "true":  # only in the reloader's child
            start_mqtt()
        app.run(host="0.0.0.0", port=port, debug=True)
    else:
        from waitress import serve  # production server, low memory on the Pi
        start_mqtt()
        serve(app, host="0.0.0.0", port=port, threads=4)
