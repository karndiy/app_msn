"""Text-to-Speech dashboard: Flask + SQLite + gTTS / Microsoft neural voices (edge-tts)."""
import asyncio
import functools
import hashlib
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from importlib.metadata import PackageNotFoundError, version as pkg_version
from urllib.parse import urlparse

import click
from flask import (Flask, abort, flash, g, has_request_context, jsonify, make_response,
                   redirect, render_template, request, send_from_directory, session, url_for)
import requests
from gtts import gTTS
from werkzeug.security import check_password_hash, generate_password_hash

try:
    import edge_tts  # Microsoft neural voices (online), men and women for Thai and English
except ImportError:  # app still works with Google only
    edge_tts = None

import chat_ai
from chat_ai import anthropic  # loaded on first use (saves ~60 MB when Chat AI uses Local AI or is off)
import docs
import system_tools
from i18n import UI_LANGS, js_strings, translate
from messages import FIELDS as MESSAGE_FIELDS, PayloadError, normalize
from mqtt_sub import MqttSubscriber, base_topic, guess_kind, is_link

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("APPMSN_DB", os.path.join(BASE_DIR, "tts.db"))
AUDIO_DIR = os.environ.get("APPMSN_AUDIO", os.path.join(BASE_DIR, "audio"))
SECRET_FILE = os.path.join(BASE_DIR, ".secret_key")
BACKUP_DIR = os.environ.get("APPMSN_BACKUPS", os.path.join(BASE_DIR, "backups"))
STATE_DIR = os.environ.get("APPMSN_STATE", BASE_DIR)          # .update_state.json, .recovery.json, …
MAX_TEXT_LEN = 5000
HISTORY_PAGE_SIZE = 20
REPEAT_MAX = 5           # play a message up to 5 times in a row on the server
SCHEDULER_TICK = 15      # seconds between schedule checks
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
CHIMES = {"none": "None", "dingdong": "Ding-dong", "bell": "Bell (3 notes)", "beep": "Short beep",
          "alarm": "Alarm"}
# (frequency Hz, seconds) notes for each chime, generated once with ffmpeg
CHIME_NOTES = {"dingdong": [(784, .45), (622, .8)],
               "bell": [(523, .3), (659, .3), (784, .7)],
               "beep": [(1000, .25)],
               "alarm": [(880, .22), (660, .22)] * 4}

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

# Selectable voices for Thai and English (Settings -> Voice). Other languages use Google.
# "google" = gTTS; any other id is a Microsoft neural voice name for edge-tts.
GOOGLE = "google"
VOICES = {
    "th": [
        {"id": GOOGLE, "name": "Google", "gender": "female", "engine": "Google"},
        {"id": "th-TH-PremwadeeNeural", "name": "Premwadee", "gender": "female", "engine": "Microsoft"},
        {"id": "th-TH-NiwatNeural", "name": "Niwat", "gender": "male", "engine": "Microsoft"},
    ],
    "en": [
        {"id": GOOGLE, "name": "Google", "gender": "female", "engine": "Google"},
        {"id": "en-US-JennyNeural", "name": "Jenny (US)", "gender": "female", "engine": "Microsoft"},
        {"id": "en-US-AriaNeural", "name": "Aria (US)", "gender": "female", "engine": "Microsoft"},
        {"id": "en-US-EmmaNeural", "name": "Emma (US)", "gender": "female", "engine": "Microsoft"},
        {"id": "en-GB-SoniaNeural", "name": "Sonia (UK)", "gender": "female", "engine": "Microsoft"},
        {"id": "en-US-GuyNeural", "name": "Guy (US)", "gender": "male", "engine": "Microsoft"},
        {"id": "en-US-AndrewNeural", "name": "Andrew (US)", "gender": "male", "engine": "Microsoft"},
        {"id": "en-US-ChristopherNeural", "name": "Christopher (US)", "gender": "male", "engine": "Microsoft"},
        {"id": "en-GB-RyanNeural", "name": "Ryan (UK)", "gender": "male", "engine": "Microsoft"},
    ],
}
GENDER_WORDS = {"male": "male", "man": "male", "men": "male", "m": "male", "ชาย": "male",
                "female": "female", "woman": "female", "women": "female", "f": "female", "หญิง": "female"}
EDGE_TIMEOUT = 30  # seconds
SPEED_MIN, SPEED_MAX = 50, 200  # speech speed in % of normal
SLOW_FACTOR = 0.7               # "slow": true = 70% of the chosen speed
SPEED_LEVELS = [(60, "Very slow"), (80, "Slow"), (100, "Normal"), (125, "Fast"), (150, "Very fast")]
FFMPEG = shutil.which("ffmpeg")

TEST_PHRASES = {
    "th": "ทดสอบเสียง หนึ่ง สอง สาม",
    "en": "Sound test. One, two, three.",
}

# Settings stored in SQLite. Value type comes from the default.
DEFAULT_SETTINGS = {
    "default_lang": "th",
    "default_slow": False,
    "speech_speed": 100,        # % of normal (SPEED_MIN-SPEED_MAX), all voices
    "voice_th": GOOGLE,         # see VOICES
    "voice_en": GOOGLE,
    "play_on_server": os.environ.get("PLAY_ON_SERVER", "1") == "1",
    "server_volume": 100,       # 0-100, passed to ffplay
    "poll_seconds": 2,          # how often browsers check for new messages
    "theme": "system",          # light | warm | dark | system
    "chime": "none",            # sound played on the server before each spoken message (CHIMES)
    "quiet_enabled": False,     # don't play on the server between quiet_start and quiet_end
    "quiet_start": "22:00",
    "quiet_end": "07:00",
    "retention_days": 0,        # delete messages (and MP3s) older than this; 0 = keep forever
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
    # Advanced (same as MQTTX): connect timeout s, keep alive s, auto reconnect, reconnect period ms
    "mqtt_connect_timeout": 10,
    "mqtt_keepalive": 60,
    "mqtt_auto_reconnect": True,
    "mqtt_reconnect_period": 4000,
    "mqtt_alert": True,          # alert (chime + speech + pop-up) when the connection is lost / back
    "mqtt_reply_all": False,     # reply to every message on <topic>/reply (else only when the payload asks)
    "mqtt_status": True,         # publish {"online": true|false} on <topic>/status (retained, last will)
    # Chat AI (Claude). The key can also come from the ANTHROPIC_API_KEY environment variable.
    "ai_enabled": False,
    "ai_model": "claude-opus-5-5",
    "ai_api_key": "",
    # "claude" (Claude API) or "local" (an OpenAI-compatible server: Open WebUI, vLLM, LM Studio, Ollama)
    "ai_provider": "claude",
    "ai_local_url": "https://ai.esm-solution.com/api/v1",
    "ai_local_key": "",
    "ai_local_models": "",      # one model id per line
    "ai_local_model": "",
    # System page: backup, scheduled restart, storage limits, health alerts
    "sys_backup_enabled": True,
    "sys_backup_time": "03:00",
    "sys_backup_keep": 7,
    "sys_backup_audio": False,
    "sys_restart_enabled": False,
    "sys_restart_time": "04:30",
    "sys_restart_days": "0123456",
    "sys_audio_max_mb": 500,        # audio folder limit; oldest files go first (0 = no limit)
    "sys_alerts": True,
}
SOURCES = {"web": "Web", "api": "API", "mqtt": "MQTT", "schedule": "Schedule", "phrase": "Phrase", "ai": "AI",
           "system": "System"}
CATEGORIES = {"noti": "Alert", "sms": "SMS"}     # standard message types kept in History
LEVEL_LABELS = {"info": "Info", "warning": "Warning", "critical": "Critical"}
THEMES = {"light": "Light", "warm": "Warm", "dark": "Dark", "system": "System"}

try:
    GTTS_VERSION = pkg_version("gTTS")
except PackageNotFoundError:
    GTTS_VERSION = "unknown"


def _secret_key():
    """SECRET_KEY env, else a random key kept in .secret_key (survives restarts)."""
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    try:
        with open(SECRET_FILE) as f:
            key = f.read().strip()
        if key:
            return key
    except OSError:
        pass
    key = secrets.token_hex(32)
    try:
        with open(SECRET_FILE, "w") as f:
            f.write(key)
        os.chmod(SECRET_FILE, 0o600)
    except OSError:
        pass
    return key


app = Flask(__name__)
app.config["SECRET_KEY"] = _secret_key()
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"   # other sites can't post forms with our login
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
LANG_COOKIE = "ui_lang"


def ui_lang():
    """Interface language for this browser: cookie, else the browser's preference, else English."""
    if not has_request_context():
        return "en"
    if "ui_lang" not in g:
        chosen = request.cookies.get(LANG_COOKIE)
        if chosen not in UI_LANGS:
            chosen = request.accept_languages.best_match(list(UI_LANGS), default="en")
        g.ui_lang = chosen
    return g.ui_lang


def _(text, /, **kw):
    """Translate `text` (English) into the browser's interface language."""
    return translate(text, ui_lang(), **kw)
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
        if "speed" not in cols:  # effective speed in % (100 = normal)
            db.execute("ALTER TABLE speeches ADD COLUMN speed INTEGER NOT NULL DEFAULT 100")
        if "voice" not in cols:  # voice id actually used (see VOICES); '' = Google
            db.execute("ALTER TABLE speeches ADD COLUMN voice TEXT NOT NULL DEFAULT ''")
        if "category" not in cols:  # '' | noti | sms  (standard message type, see messages.py)
            db.execute("ALTER TABLE speeches ADD COLUMN category TEXT NOT NULL DEFAULT ''")
            db.execute("ALTER TABLE speeches ADD COLUMN level TEXT NOT NULL DEFAULT ''")
            db.execute("ALTER TABLE speeches ADD COLUMN sender TEXT NOT NULL DEFAULT ''")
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
        db.execute(
            """CREATE TABLE IF NOT EXISTS phrases (
                   id         INTEGER PRIMARY KEY AUTOINCREMENT,
                   label      TEXT    NOT NULL,
                   text       TEXT    NOT NULL,
                   lang       TEXT    NOT NULL,
                   voice      TEXT    NOT NULL DEFAULT '',
                   repeat     INTEGER NOT NULL DEFAULT 1,
                   created_at TEXT    NOT NULL
               )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS schedules (
                   id         INTEGER PRIMARY KEY AUTOINCREMENT,
                   text       TEXT    NOT NULL,
                   lang       TEXT    NOT NULL,
                   voice      TEXT    NOT NULL DEFAULT '',
                   repeat     INTEGER NOT NULL DEFAULT 1,
                   time       TEXT    NOT NULL,          -- HH:MM
                   days       TEXT    NOT NULL DEFAULT '0123456',  -- weekdays, Monday = 0
                   on_date    TEXT,                      -- YYYY-MM-DD = one time only
                   enabled    INTEGER NOT NULL DEFAULT 1,
                   last_run   TEXT,                      -- YYYY-MM-DD HH:MM
                   created_at TEXT    NOT NULL
               )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS users (
                   id            INTEGER PRIMARY KEY AUTOINCREMENT,
                   username      TEXT    NOT NULL UNIQUE COLLATE NOCASE,
                   password_hash TEXT    NOT NULL,
                   role          TEXT    NOT NULL DEFAULT 'user',   -- admin | user
                   created_at    TEXT    NOT NULL,
                   last_login_at TEXT
               )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS chat_threads (
                   user_id    INTEGER PRIMARY KEY,      -- one conversation per user
                   messages   TEXT    NOT NULL,         -- Messages API history (JSON), kept unchanged
                   log        TEXT    NOT NULL,         -- what the page shows (JSON)
                   updated_at TEXT    NOT NULL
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
            "categories": CATEGORIES, "level_labels": LEVEL_LABELS, "message_fields": MESSAGE_FIELDS,
            "sources": SOURCES, "last_id": last_id, "voices": VOICES,
            "edge_ok": edge_tts is not None, "speed_levels": SPEED_LEVELS,
            "speed_min": SPEED_MIN, "speed_max": SPEED_MAX, "chimes": CHIMES,
            "weekdays": WEEKDAYS, "repeat_max": REPEAT_MAX, "_": _, "ui_lang": ui_lang(),
            "ui_langs": UI_LANGS, "js_i18n": js_strings(ui_lang()),
            "current_user": current_user(), "is_admin": is_admin(), "roles": ROLES,
            "mqtt_side": mqtt_brief() if current_user() else None}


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
            return jsonify(error=_("Missing API key. Send it in the X-API-Key header.")), 401
        db = get_db()
        row = db.execute(
            "SELECT id FROM api_keys WHERE key_hash = ? AND revoked = 0", (hash_key(key),)
        ).fetchone()
        if row is None:
            return jsonify(error=_("Invalid or revoked API key.")), 401
        db.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now_iso(), row["id"]))
        db.commit()
        return view(*args, **kwargs)
    return wrapped


# ---------- Login and roles ----------
ROLES = {"admin": "Admin", "user": "User"}
PASSWORD_MIN = 6
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{2,32}$")

# Who may open what. Everything not listed needs a logged-in user (role "user" or "admin").
PUBLIC_ENDPOINTS = {"static", "login", "setup", "set_lang", "api_health", "api_speak", "api_play", "api_message"}  # api_*: API key
ADMIN_ENDPOINTS = {
    "keys", "settings_page", "test_sound", "preview_voice", "test_chime", "mqtt_status", "mqtt_reconnect",
    "chat_page", "chat_send", "chat_reset", "ai_local_models",
    "system_page", "system_resources", "system_settings", "system_optimize", "system_backup",
    "system_backup_download", "system_backup_restore", "system_backup_delete", "system_restore_upload",
    "system_restart", "system_reboot", "system_update_check", "system_update", "system_rollback",
    "system_os_update", "system_job",
    "phrase_delete", "schedule_toggle", "schedule_run", "schedule_delete", "delete",
    "users", "user_update", "user_delete",
}
ADMIN_POST_ENDPOINTS = {"phrases", "schedule"}   # anyone may view these pages, only admins change them

_login_failures: dict[str, list[float]] = {}
LOGIN_MAX_FAILS, LOGIN_WINDOW = 10, 300          # 10 wrong passwords in 5 minutes -> wait


def user_count():
    return get_db().execute("SELECT COUNT(*) FROM users").fetchone()[0]


def admin_count():
    return get_db().execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0]


def _session_tag(row):
    """Changes when the password changes, so other logged-in browsers are signed out."""
    return hashlib.sha256(row["password_hash"].encode()).hexdigest()[:16]


def current_user():
    if "user" not in g:
        g.user = None
        uid = session.get("uid")
        if uid is not None:
            row = get_db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if row is not None and session.get("tag") == _session_tag(row):
                g.user = row
            else:
                session.clear()
    return g.user


def is_admin():
    u = current_user()
    return u is not None and u["role"] == "admin"


def login_user(row):
    session.clear()
    session.permanent = True
    session["uid"], session["tag"] = row["id"], _session_tag(row)
    db = get_db()
    db.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now_iso(), row["id"]))
    db.commit()
    g.pop("user", None)


def create_user(username, password, role="user", db=None):
    """Add an account; returns an error message (translated) or None."""
    db = db or get_db()
    username = (username or "").strip()
    if not USERNAME_RE.match(username):
        return _("Username: 2–32 letters, numbers, dot, dash or underscore.")
    if len(password or "") < PASSWORD_MIN:
        return _("Password must be at least {n} characters.", n=PASSWORD_MIN)
    if role not in ROLES:
        return _("Unknown role.")
    if db.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
        return _("That username is already taken.")
    db.execute("INSERT INTO users (username, password_hash, role, created_at) VALUES (?, ?, ?, ?)",
               (username, generate_password_hash(password), role, now_iso()))
    db.commit()
    return None


def _wants_json():
    return (request.path.startswith("/api/") or request.is_json
            or request.accept_mimetypes.best == "application/json"
            or request.headers.get("Sec-Fetch-Mode") == "cors"
            or (request.method == "POST" and request.headers.get("Sec-Fetch-Dest") == "empty"))


def _safe_next(nxt):
    return nxt if nxt and nxt.startswith("/") and not nxt.startswith("//") else url_for("index")


@app.before_request
def check_access():
    ep = request.endpoint
    if ep is None or ep in PUBLIC_ENDPOINTS:
        return None
    if user_count() == 0:                      # first start: create the first admin
        return redirect(url_for("setup"))
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("Origin")
        if origin and origin.split("://", 1)[-1] != request.host:
            return jsonify(error=_("Request from another site was blocked.")), 403
    user = current_user()
    if user is None:
        if _wants_json():
            return jsonify(error=_("Please log in again.")), 401
        return redirect(url_for("login", next=request.full_path.rstrip("?")))
    need_admin = ep in ADMIN_ENDPOINTS or (ep in ADMIN_POST_ENDPOINTS and request.method == "POST")
    if need_admin and user["role"] != "admin":
        if _wants_json():
            return jsonify(error=_("Only an admin can do this.")), 403
        return render_template("denied.html", page=""), 403
    return None


@app.route("/login", methods=["GET", "POST"])
def login():
    if user_count() == 0:
        return redirect(url_for("setup"))
    nxt = request.values.get("next", "")
    error = None
    if request.method == "POST":
        ip = request.remote_addr or "?"
        now = time.monotonic()
        fails = [t for t in _login_failures.get(ip, []) if now - t < LOGIN_WINDOW]
        _login_failures[ip] = fails
        username = request.form.get("username", "").strip()
        if len(fails) >= LOGIN_MAX_FAILS:
            error = _("Too many failed attempts. Try again in a few minutes.")
        else:
            row = get_db().execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            if row and check_password_hash(row["password_hash"], request.form.get("password", "")):
                _login_failures.pop(ip, None)
                login_user(row)
                return redirect(_safe_next(nxt))
            fails.append(now)
            error = _("Wrong username or password.")
        return render_template("login.html", mode="login", error=error, next=nxt,
                               username=username), 401
    if current_user():
        return redirect(_safe_next(nxt))
    return render_template("login.html", mode="login", error=None, next=nxt, username="")


@app.route("/setup", methods=["GET", "POST"])
def setup():
    """First start only: create the first admin account."""
    if user_count() > 0:
        return redirect(url_for("login"))
    error = None
    username = request.form.get("username", "admin").strip()
    if request.method == "POST":
        if request.form.get("password") != request.form.get("password2"):
            error = _("The two passwords are different.")
        else:
            error = create_user(username, request.form.get("password"), "admin")
        if error is None:
            login_user(get_db().execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone())
            flash(_("Admin account created. Welcome!"), "success")
            return redirect(url_for("index"))
    return render_template("login.html", mode="setup", error=error, next="", username=username)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/account", methods=["GET", "POST"])
def account():
    """Every user can change their own password."""
    user = current_user()
    if request.method == "POST":
        f = request.form
        if not check_password_hash(user["password_hash"], f.get("current", "")):
            flash(_("Current password is wrong."), "error")
        elif len(f.get("password", "")) < PASSWORD_MIN:
            flash(_("Password must be at least {n} characters.", n=PASSWORD_MIN), "error")
        elif f.get("password") != f.get("password2"):
            flash(_("The two passwords are different."), "error")
        else:
            db = get_db()
            db.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                       (generate_password_hash(f["password"]), user["id"]))
            db.commit()
            login_user(db.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone())
            flash(_("Password changed. Other browsers using this account were logged out."), "success")
        return redirect(url_for("account"))
    return render_template("account.html", page="account")


@app.route("/users", methods=["GET", "POST"])
def users():
    if request.method == "POST":
        f = request.form
        error = create_user(f.get("username"), f.get("password"), f.get("role", "user"))
        if error:
            flash(error, "error")
        else:
            flash(_("Account {name} added.", name=f.get("username", "").strip()), "success")
        return redirect(url_for("users"))
    rows = get_db().execute("SELECT * FROM users ORDER BY role, username COLLATE NOCASE").fetchall()
    return render_template("users.html", page="users", users=rows, me=current_user()["id"])


def _get_user(user_id):
    row = get_db().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        abort(404)
    return row


@app.post("/users/<int:user_id>")
def user_update(user_id):
    """Change an account's role and/or set a new password."""
    row = _get_user(user_id)
    db = get_db()
    role = request.form.get("role", row["role"])
    password = request.form.get("password", "")
    if role not in ROLES:
        flash(_("Unknown role."), "error")
    elif row["role"] == "admin" and role != "admin" and admin_count() <= 1:
        flash(_("There must always be at least one admin."), "error")
    elif password and len(password) < PASSWORD_MIN:
        flash(_("Password must be at least {n} characters.", n=PASSWORD_MIN), "error")
    else:
        db.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
        if password:
            db.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                       (generate_password_hash(password), user_id))
        db.commit()
        if user_id == current_user()["id"] and password:
            login_user(_get_user(user_id))
        flash(_("Account {name} updated.", name=row["username"]), "success")
    return redirect(url_for("users"))


@app.post("/users/<int:user_id>/delete")
def user_delete(user_id):
    row = _get_user(user_id)
    if user_id == current_user()["id"]:
        flash(_("You cannot delete your own account."), "error")
    elif row["role"] == "admin" and admin_count() <= 1:
        flash(_("There must always be at least one admin."), "error")
    else:
        db = get_db()
        db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        db.commit()
        flash(_("Account {name} deleted.", name=row["username"]), "success")
    return redirect(url_for("users"))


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


def parse_hhmm(value):
    """'7:05' -> '07:05'. Raises ValueError."""
    t = datetime.strptime(str(value).strip(), "%H:%M")
    return t.strftime("%H:%M")


def in_quiet_hours(s, now=None):
    if not s["quiet_enabled"]:
        return False
    hm = (now or datetime.now()).strftime("%H:%M")
    start, end = s["quiet_start"], s["quiet_end"]
    if start == end:
        return False
    if start < end:                       # e.g. 12:00-13:00
        return start <= hm < end
    return hm >= start or hm < end        # crosses midnight, e.g. 22:00-07:00


def chime_file(name):
    """MP3 for a chime (made once with ffmpeg). None if 'none' or ffmpeg is missing."""
    notes = CHIME_NOTES.get(name)
    if not notes or not FFMPEG:
        return None
    path = os.path.join(AUDIO_DIR, f"_chime_{name}.mp3")
    if os.path.exists(path):
        return path
    args, labels = [FFMPEG, "-y", "-loglevel", "error"], ""
    for i, (freq, dur) in enumerate(notes):
        args += ["-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}"]
    parts = "".join(f"[{i}]afade=t=in:d=0.02,afade=t=out:st={dur * .4:.2f}:d={dur * .6:.2f}[n{i}];"
                    for i, (_f, dur) in enumerate(notes))
    labels = "".join(f"[n{i}]" for i in range(len(notes)))
    args += ["-filter_complex", f"{parts}{labels}concat=n={len(notes)}:v=0:a=1,volume=0.6",
             "-q:a", "4", path + ".tmp.mp3"]
    try:
        subprocess.run(args, check=True, timeout=30, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        os.replace(path + ".tmp.mp3", path)
    except Exception:
        app.logger.exception("Could not make chime %s", name)
        return None
    return path


def play_on_server(target, kind="tts", force=False, repeat=1, chime=None, ignore_quiet=False):
    """Queue a file path or http(s) link for the server speaker/screen. Returns True if queued.
    Spoken messages get the chosen chime first; `repeat` plays it several times.
    `ignore_quiet` (critical alerts) plays during quiet hours but still respects the speaker switch."""
    s = get_settings()
    if not (s["play_on_server"] or force) or not FFPLAY:
        return False
    if not (force or ignore_quiet) and in_quiet_hours(s):
        return False
    global _player_started
    with _player_lock:
        if not _player_started:
            threading.Thread(target=_player_worker, daemon=True).start()
            _player_started = True
    chime_path = chime_file(s["chime"] if chime is None else chime) if kind == "tts" else None
    for _ in range(max(1, min(REPEAT_MAX, repeat))):
        if chime_path:
            _play_queue.put(("tts", chime_path, s["server_volume"]))
        _play_queue.put((kind, target, s["server_volume"]))
    return True


def player_status():
    proc = _current_proc
    return {"playing": proc is not None and proc.poll() is None, "queued": _play_queue.qsize()}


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


def find_voice(lang, voice_id):
    return next((v for v in VOICES.get(lang, []) if v["id"].lower() == (voice_id or "").lower()), None)


def resolve_voice(lang, requested=None):
    """Pick the voice id for a message. `requested` may be a voice id or male/female (ชาย/หญิง)."""
    options = VOICES.get(lang)
    if not options:
        return GOOGLE
    default = get_settings().get(f"voice_{lang}", GOOGLE)
    if not find_voice(lang, default):
        default = GOOGLE
    req = str(requested or "").strip()
    if not req:
        return default
    gender = GENDER_WORDS.get(req.lower())
    if gender:  # keep the chosen default if it already matches, else the first voice of that gender
        if find_voice(lang, default)["gender"] == gender:
            return default
        return next(v["id"] for v in options if v["gender"] == gender)
    voice = find_voice(lang, req)
    if voice is None:
        raise SpeechError(_("Unknown voice '{voice}' for {lang}.", voice=req, lang=_(LANGUAGES[lang])))
    return voice["id"]


def clamp_speed(speed):
    return max(SPEED_MIN, min(SPEED_MAX, int(round(speed))))


def parse_speed(value):
    """API/MQTT "speed": number (%), e.g. 80 or "125". None when missing."""
    if value is None or value == "":
        return None
    try:
        return clamp_speed(float(str(value).strip().rstrip("%")))
    except ValueError:
        raise SpeechError(_("Speed must be a number from {min} to {max} (%).", min=SPEED_MIN, max=SPEED_MAX)) from None


def _google_tts(text, lang, speed, path):
    """gTTS only has normal/slow, so other speeds are made with ffmpeg's atempo (pitch kept)."""
    if speed == 100 or not FFMPEG:
        gTTS(text=text, lang=lang, slow=speed < 85).save(path)
        return
    raw = path + ".raw.mp3"
    gTTS(text=text, lang=lang).save(raw)
    try:
        subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-i", raw, "-filter:a",
                        f"atempo={speed / 100:.2f}", "-f", "mp3", "-q:a", "4", path],
                       check=True, timeout=120, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    finally:
        os.remove(raw)


def synthesize(text, lang, speed, voice_id, path):
    """Write an MP3 to `path` at `speed` % of normal.
    Returns the voice id actually used (falls back to Google)."""
    if voice_id != GOOGLE and edge_tts is not None:
        try:
            comm = edge_tts.Communicate(text, voice_id, rate=f"{speed - 100:+d}%")
            asyncio.run(asyncio.wait_for(comm.save(path), EDGE_TIMEOUT))
            if os.path.getsize(path) > 0:
                return voice_id
        except Exception as exc:  # network / service errors: still speak, with Google
            app.logger.warning("Microsoft voice %s failed (%s); using Google", voice_id, exc)
    _google_tts(text, lang, speed, path)
    return GOOGLE


def parse_repeat(value):
    """API/MQTT "repeat": 1-REPEAT_MAX (how many times the server plays it)."""
    if value is None or value == "":
        return 1
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise SpeechError(_("Repeat must be a number from 1 to {max}.", max=REPEAT_MAX)) from None
    if not 1 <= n <= REPEAT_MAX:
        raise SpeechError(_("Repeat must be a number from 1 to {max}.", max=REPEAT_MAX))
    return n


def create_speech(text, lang=None, slow=None, source="web", voice=None, speed=None, repeat=1):
    """Validate, synthesize, store, and queue playback. Returns the DB row."""
    return speak_message(text, lang, slow, source, voice, speed, repeat)[0]


def speak_message(text, lang=None, slow=None, source="web", voice=None, speed=None, repeat=1,
                  spoken=None, category="", level="", sender="", chime=None, ignore_quiet=False):
    """create_speech with the extras of the standard message types. `text` is what History
    shows, `spoken` (default: text) is what the voice says. Returns (row, queued)."""
    s = get_settings()
    lang = lang or s["default_lang"]
    slow = s["default_slow"] if slow is None else slow
    text = (text or "").strip()
    if not text:
        raise SpeechError(_("Please enter some text."))
    if len(text) > MAX_TEXT_LEN:
        raise SpeechError(_("Text too long (max {max} characters).", max=MAX_TEXT_LEN))
    if lang not in LANGUAGES:
        raise SpeechError(_("Unsupported language."))

    voice_id = resolve_voice(lang, voice)
    speed = s["speech_speed"] if speed is None else speed
    speed = clamp_speed(speed * SLOW_FACTOR if slow else speed)
    filename = f"{uuid.uuid4().hex}.mp3"
    try:
        used = synthesize(spoken or text, lang, speed, voice_id, os.path.join(AUDIO_DIR, filename))
    except Exception as exc:  # network errors, gTTS API errors
        app.logger.exception("TTS failed")
        raise SpeechError(_("Could not generate speech: {error}", error=exc)) from exc

    db = get_db()
    cur = db.execute(
        "INSERT INTO speeches (text, lang, slow, filename, created_at, source, voice, speed, "
        "category, level, sender) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (text, lang, int(slow), filename, now_iso(), source, "" if used == GOOGLE else used, speed,
         category, level, sender),
    )
    db.commit()
    queued = play_on_server(os.path.join(AUDIO_DIR, filename), repeat=repeat, chime=chime,
                            ignore_quiet=ignore_quiet)
    return db.execute("SELECT * FROM speeches WHERE id = ?", (cur.lastrowid,)).fetchone(), queued


MAX_URL_LEN = 2000
LINK_MAX_BYTES = 50 * 1024 * 1024       # bigger downloads are streamed instead
LINK_TIMEOUT = (5, 20)                  # seconds: connect, between chunks
LINK_TOTAL_SECONDS = 60
AUDIO_TYPES = {"audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/x-mpeg": ".mp3", "audio/aac": ".aac",
               "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/ogg": ".ogg", "audio/opus": ".ogg",
               "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/wave": ".wav", "audio/flac": ".flac",
               "audio/x-flac": ".flac", "audio/webm": ".webm"}
AUDIO_EXTS = set(AUDIO_TYPES.values())
STREAM_TYPES = ("audio/x-mpegurl", "audio/mpegurl", "application/vnd.apple.mpegurl",
                "application/x-mpegurl", "audio/x-scpls")


def sniff_audio(head):
    """File extension for the audio format in the first bytes, 'html' for a web page, or None."""
    if head.startswith(b"ID3"):
        return ".mp3"
    if len(head) > 1 and head[0] == 0xFF and head[1] & 0xF6 == 0xF0:
        return ".aac"                                    # ADTS AAC (checked before MP3 frames)
    if len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0:
        return ".mp3"
    if head.startswith(b"OggS"):
        return ".ogg"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return ".wav"
    if head.startswith(b"fLaC"):
        return ".flac"
    if head[4:8] == b"ftyp":
        return ".m4a"
    if head.startswith(b"\x1aE\xdf\xa3"):
        return ".webm"
    start = head.lstrip()[:15].lower()
    if start.startswith((b"<!doctype", b"<html", b"<head", b"<?xml", b"<body", b"<")) or start.startswith(b"{"):
        return "html"
    return None


def download_link(url):
    """Download an audio link into AUDIO_DIR. Returns the saved file name, or None when the
    link is a live stream (or too big) and should be streamed instead. Raises SpeechError."""
    host = urlparse(url).hostname or url
    started = time.monotonic()
    try:
        resp = requests.get(url, stream=True, timeout=LINK_TIMEOUT, allow_redirects=True,
                            headers={"User-Agent": "appmsn/1.0", "Accept": "audio/*, */*;q=0.5"})
    except requests.RequestException:
        raise SpeechError(_("Could not download the link: the Pi cannot reach {host}.", host=host))
    unreachable = _("Could not download the link: the Pi cannot reach {host}.", host=host)
    with resp:
        if resp.status_code >= 400:
            raise SpeechError(_("The link answered with error {code}.", code=resp.status_code))
        ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if ctype in STREAM_TYPES or any(h.lower().startswith("icy-") for h in resp.headers):
            return None                                   # internet radio / playlist: stream it
        try:
            size = int(resp.headers.get("Content-Length") or 0)
        except ValueError:
            size = 0                                      # broken header: find out while reading
        if size > LINK_MAX_BYTES:
            return None
        chunks = resp.iter_content(64 * 1024)
        head = b""
        try:
            for chunk in chunks:
                head += chunk
                if len(head) >= 16:
                    break
        except requests.RequestException:
            raise SpeechError(unreachable)
        if not head:
            raise SpeechError(_("The link gave an empty file."))
        kind = sniff_audio(head)
        if kind == "html" or (kind is None and ctype in ("text/html", "application/xhtml+xml")):
            if urlparse(resp.url).path != urlparse(url).path and "login" in resp.url.lower():
                raise SpeechError(_("The link asks for a login, so the Pi cannot download it. Use a public download link."))
            raise SpeechError(_("The link opened a web page, not an audio file. Use a direct link to the file."))
        ext = kind or AUDIO_TYPES.get(ctype)
        if ext is None:
            raise SpeechError(_("The link is not an audio file (MP3, M4A, OGG, WAV or FLAC)."))
        filename = f"{uuid.uuid4().hex}{ext}"
        part = os.path.join(AUDIO_DIR, filename) + ".part"
        total = len(head)
        error = None
        try:
            with open(part, "wb") as f:
                f.write(head)
                for chunk in chunks:
                    total += len(chunk)
                    if total > LINK_MAX_BYTES or time.monotonic() - started > LINK_TOTAL_SECONDS:
                        raise OverflowError
                    f.write(chunk)
            os.replace(part, os.path.join(AUDIO_DIR, filename))
        except OverflowError:
            filename = None                               # endless stream or huge file: stream it
        except requests.RequestException:
            error = unreachable
        except OSError:
            error = _("Could not save the file on the Pi (is the storage full?).")
        if os.path.exists(part):
            os.remove(part)
        if error:
            raise SpeechError(error)
    return filename


def is_local(row):
    """True when the message has its own file in AUDIO_DIR (spoken text or a downloaded link)."""
    return not row["filename"].startswith("link-")


def create_link(url, kind=None, title=None, source="mqtt", repeat=1):
    """Store an audio/video link in history and queue it on the server player. Audio links are
    downloaded first (checked, kept for replay); live streams and videos are played from the link.
    Returns (row, queued): queued is False when the server speaker is off or in quiet hours."""
    url = (url or "").strip()
    if not url:
        raise SpeechError(_("Please enter a link."))
    if len(url) > MAX_URL_LEN or not is_link(url):
        raise SpeechError(_("The link must start with http:// or https://, e.g. https://example.com/song.mp3"))
    kind = kind or guess_kind(url)
    if kind not in ("audio", "video"):
        raise SpeechError(_("Link type must be audio or video."))
    filename = download_link(url) if kind == "audio" else None
    title = (title or "").strip()[:MAX_TEXT_LEN] or url
    db = get_db()
    cur = db.execute(
        "INSERT INTO speeches (text, lang, slow, filename, created_at, source, kind, url) "
        "VALUES (?, '', 0, ?, ?, ?, ?, ?)",
        (title, filename or f"link-{uuid.uuid4().hex}", now_iso(), source, kind, url),
    )
    db.commit()
    target = os.path.join(AUDIO_DIR, filename) if filename else url
    queued = play_on_server(target, kind=kind, repeat=repeat)
    return db.execute("SELECT * FROM speeches WHERE id = ?", (cur.lastrowid,)).fetchone(), queued


def _in_lang(text, lang, **kw):
    """Words the Pi says around a message, in the message's language (Thai or English)."""
    return translate(text, "th" if lang == "th" else "en", **kw)


def handle_message(p, source):
    """Act on a message in the standard shape (messages.normalize). Returns (row, queued);
    row is None for "stop". Raises SpeechError."""
    if p["kind"] == "stop":
        stop_playback()
        return None, True
    repeat = parse_repeat(p.get("repeat"))
    if p["kind"] in ("audio", "video"):
        return create_link(p["url"], p["kind"], p["title"], source=source, repeat=repeat)
    speech = dict(lang=p.get("lang"), slow=p.get("slow"), source=source, voice=p.get("voice"),
                  speed=parse_speed(p.get("speed")), repeat=repeat)
    if p["kind"] == "tts":
        return speak_message(p["text"], **speech)
    lang = p.get("lang") or get_settings()["default_lang"]
    if p["kind"] == "noti":
        if p["sound"] not in CHIMES:
            raise SpeechError(_("Unknown sound. Use one of: {names}", names=", ".join(CHIMES)))
        shown = f"{p['title']}: {p['text']}" if p["title"] else p["text"]
        lead = {"critical": "Urgent alert", "warning": "Warning"}.get(p["level"])
        spoken = f"{_in_lang(lead, lang)}. {shown}" if lead else shown
        return speak_message(shown, spoken=spoken, category="noti", level=p["level"],
                             chime=p["sound"], ignore_quiet=p["level"] == "critical", **speech)
    # sms: say who it is from; digits one by one so a phone number is read clearly
    number, name = p["sender"], p["name"]
    who = name or " ".join(ch for ch in number if ch.isdigit() or ch == "+")
    sender = f"{name} ({number})" if name and number else (name or number)
    spoken = (_in_lang("SMS from {who}", lang, who=who) if who else _in_lang("New SMS", lang)) + f": {p['text']}"
    return speak_message(p["text"], spoken=spoken, category="sms", sender=sender, **speech)


def message_summary(row, queued):
    """One line for the MQTT status / logs."""
    if row is None:
        return "stop playback"
    what = row["category"] or row["kind"]
    how = []
    if row["kind"] != "tts":
        how.append("saved copy" if is_local(row) else "streamed")
    if not queued:
        how.append("not played: speaker off or quiet hours")
    details = f" ({', '.join(how)})" if how else ""
    return f"{what} #{row['id']}{details}: {row['text'][:60]}"


def handle_mqtt_payload(p):
    """Called on the MQTT worker thread with a parsed payload. Returns the outcome for the status
    line and the MQTT reply: {"summary", "status": queued | saved | stopped, "message_id"}."""
    with app.app_context():
        row, queued = handle_message(p, "mqtt")
        return {"summary": message_summary(row, queued), "message_id": row["id"] if row is not None else None,
                "status": "stopped" if row is None else ("queued" if queued else "saved")}


def handle_mqtt_event(event, detail):
    """The broker connection was lost ("down") or is back ("up"): raise an alert if Settings say so.
    Runs on the MQTT worker thread. Returns a short summary for the status."""
    with app.app_context():
        s = get_settings()
        if not s["mqtt_alert"]:
            return f"connection {event} (alert off)"
        lang = s["default_lang"]
        if event == "down":
            text, level = _in_lang("Lost connection to the MQTT server. Reconnecting automatically.", lang), "warning"
        else:
            text, level = _in_lang("Connected to the MQTT server again.", lang), "info"
        p = normalize({"type": "noti", "title": "MQTT", "text": text, "level": level})
        app.logger.info("MQTT connection %s: %s", event, detail)
        return message_summary(*handle_message(p, "mqtt"))


mqtt_client = MqttSubscriber(handle_mqtt_payload, app.logger, on_event=handle_mqtt_event)


def voice_label(row):
    v = find_voice(row["lang"], row["voice"]) if row["voice"] else None
    return f'{v["name"]} ({_("Man") if v["gender"] == "male" else _("Woman")})' if v else ""


def kind_label(row):
    if row["kind"] != "tts":
        return _({"audio": "Audio link", "video": "Video link"}.get(row["kind"], row["kind"]))
    name = _(LANGUAGES.get(row["lang"], row["lang"]))
    vl = voice_label(row)
    label = f"{name} · {vl}" if vl else name
    if row["speed"] != 100 and not row["slow"]:  # slow ones already say "· slow"
        label += f' · {row["speed"]}%'
    return label


def media_url(row, download=False):
    if not is_local(row):
        return row["url"]
    return url_for("audio", filename=row["filename"], download=1 if download else None)


app.jinja_env.globals.update(kind_label=kind_label, media_url=media_url, is_local=is_local)


def to_dict(row):
    return {
        "id": row["id"],
        "text": row["text"],
        "lang": row["lang"],
        "lang_name": kind_label(row),
        "kind": row["kind"],
        "slow": bool(row["slow"]),
        "voice": row["voice"] or GOOGLE,
        "speed": row["speed"],
        "source": row["source"],
        "created_at": row["created_at"],
        "audio_url": media_url(row),
        "download_url": media_url(row, download=True),
        "delete_url": url_for("delete", speech_id=row["id"]),
        "replay_url": url_for("replay", speech_id=row["id"]),
        "local": is_local(row),
        "category": row["category"],
        "level": row["level"],
        "sender": row["sender"],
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
        days.append({"label": _(WEEKDAYS[d.weekday()]), "date": d.isoformat(),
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
    db = get_db()
    recent = db.execute("SELECT * FROM speeches ORDER BY id DESC LIMIT 10").fetchall()
    phrases = db.execute("SELECT * FROM phrases ORDER BY label COLLATE NOCASE").fetchall()
    upcoming = upcoming_schedules(db.execute("SELECT * FROM schedules WHERE enabled = 1").fetchall())
    return render_template("dashboard.html", page="dashboard", speeches=recent, phrases=phrases,
                           upcoming=upcoming[:5], stats=get_stats(), ffplay_ok=bool(FFPLAY),
                           quiet_now=in_quiet_hours(get_settings()))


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
    elif source in CATEGORIES:                  # Alert / SMS filter
        where.append("category = ?")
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
                           gtts_version=GTTS_VERSION, mqtt=get_settings(),
                           mqtt_base=base_topic(get_settings()["mqtt_topic"]) or "appmsn/speak")


def validate_settings_form(f):
    """Settings form (or a dict shaped like it) -> (values to save, errors). Shared by the
    Settings page and the Chat AI "update_settings" tool, so both follow the same rules."""
    errors = []
    lang = f.get("default_lang", "th")
    if lang not in LANGUAGES:
        errors.append(_("Unsupported default language."))
    try:
        volume = int(f.get("server_volume", 100))
        poll = int(f.get("poll_seconds", 2))
        speed = int(f.get("speech_speed", 100))
    except ValueError:
        volume, poll, speed = -1, -1, -1
    if not SPEED_MIN <= speed <= SPEED_MAX:
        errors.append(_("Speed must be between {min}% and {max}%.", min=SPEED_MIN, max=SPEED_MAX))
    if not 0 <= volume <= 100:
        errors.append(_("Volume must be between 0 and 100."))
    if not 1 <= poll <= 60:
        errors.append(_("Check interval must be between 1 and 60 seconds."))
    voice_th = f.get("voice_th", GOOGLE)
    voice_en = f.get("voice_en", GOOGLE)
    if not (find_voice("th", voice_th) and find_voice("en", voice_en)):
        errors.append(_("Unknown voice."))
    theme = f.get("theme", "system")
    if theme not in THEMES:
        errors.append(_("Unknown theme."))
    chime = f.get("chime", "none")
    if chime not in CHIMES:
        errors.append(_("Unknown chime."))
    try:
        quiet_start = parse_hhmm(f.get("quiet_start", "22:00"))
        quiet_end = parse_hhmm(f.get("quiet_end", "07:00"))
    except ValueError:
        errors.append(_("Quiet hours must be times like 22:00."))
        quiet_start = quiet_end = "00:00"
    try:
        retention = int(f.get("retention_days", 0) or 0)
    except ValueError:
        retention = -1
    if not 0 <= retention <= 3650:
        errors.append(_("Keep messages: 0 (forever) to 3650 days."))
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
    mqtt["mqtt_alert"] = f.get("mqtt_alert") == "on"
    mqtt["mqtt_reply_all"] = f.get("mqtt_reply_all") == "on"
    mqtt["mqtt_status"] = f.get("mqtt_status") == "on"
    mqtt["mqtt_auto_reconnect"] = f.get("mqtt_auto_reconnect") == "on"
    for key, default, lo, hi, msg in (
            ("mqtt_connect_timeout", 10, 1, 300, _("Connect timeout: 1–300 seconds.")),
            ("mqtt_keepalive", 60, 0, 65535, _("Keep alive: 0–65535 seconds.")),
            ("mqtt_reconnect_period", 4000, 100, 3600000, _("Reconnect period: 100–3600000 ms."))):
        try:
            mqtt[key] = int(f.get(key, default))
        except ValueError:
            mqtt[key] = lo - 1
        if not lo <= mqtt[key] <= hi:
            errors.append(msg)
    if not 1 <= mqtt["mqtt_port"] <= 65535:
        errors.append(_("MQTT port must be between 1 and 65535."))
    if mqtt["mqtt_qos"] not in (0, 1, 2):
        errors.append(_("MQTT QoS must be 0, 1 or 2."))
    if mqtt["mqtt_ca_file"] and not os.path.isfile(mqtt["mqtt_ca_file"]):
        errors.append(_("CA certificate file not found on the server."))
    if mqtt["mqtt_enabled"] and not (mqtt["mqtt_host"] and mqtt["mqtt_topic"]):
        errors.append(_("MQTT needs a broker host and a topic."))
    ai_model = f.get("ai_model", "").strip() or DEFAULT_SETTINGS["ai_model"]
    if not re.fullmatch(r"[a-z0-9][a-z0-9.\-]{2,63}", ai_model):
        errors.append(_("Unknown AI model name."))
    ai_provider = f.get("ai_provider", cur["ai_provider"])
    if ai_provider not in ("claude", "local"):
        errors.append(_("Unknown AI provider."))
    local_url = chat_ai.chat_url(f.get("ai_local_url", cur["ai_local_url"]))
    if local_url and not re.fullmatch(r"https?://[^\s/]+(/\S*)?", local_url):
        errors.append(_("Local AI: the API base URL must start with http:// or https://"))
    local_models = []
    for m in str(f.get("ai_local_models", cur["ai_local_models"])).splitlines():
        m = m.strip()
        if m and m not in local_models:
            local_models.append(m)
    if any(len(m) > 200 or any(c.isspace() for c in m) for m in local_models) or len(local_models) > 100:
        errors.append(_("Local AI: model IDs must be one per line, without spaces."))
    local_model = (f.get("ai_local_model", cur["ai_local_model"]) or "").strip()
    if local_model not in local_models:
        local_model = local_models[0] if local_models else ""
    if f.get("ai_enabled") == "on" and ai_provider == "local" and not (local_url and local_model):
        errors.append(_("Local AI needs an API base URL and at least one model."))
    values = {
        "default_lang": lang,
        "default_slow": f.get("default_slow") == "on",
        "voice_th": voice_th,
        "voice_en": voice_en,
        "speech_speed": speed,
        "play_on_server": f.get("play_on_server") == "on",
        "server_volume": volume,
        "poll_seconds": poll,
        "theme": theme,
        "chime": chime,
        "quiet_enabled": f.get("quiet_enabled") == "on",
        "quiet_start": quiet_start,
        "quiet_end": quiet_end,
        "retention_days": retention,
        **mqtt,
        "ai_enabled": f.get("ai_enabled") == "on",
        "ai_model": ai_model,
        # blank = keep the saved key (it is never sent back to the page)
        "ai_api_key": ("" if f.get("ai_api_key_clear") == "on"
                       else f.get("ai_api_key", "").strip() or cur["ai_api_key"]),
        "ai_provider": ai_provider,
        "ai_local_url": local_url,
        "ai_local_key": ("" if f.get("ai_local_key_clear") == "on"
                         else f.get("ai_local_key", "").strip() or cur["ai_local_key"]),
        "ai_local_models": "\n".join(local_models),
        "ai_local_model": local_model,
    }
    return values, errors


def settings_as_form(s):
    """Saved settings -> the form fields that would save them unchanged (secrets left blank = keep)."""
    form = {}
    for k, v in s.items():
        if k in SECRET_SETTINGS:
            continue
        if isinstance(v, bool):
            if v:
                form[k] = "on"
        else:
            form[k] = str(v)
    return form


@app.route("/settings", methods=["GET", "POST"])
def settings_page():
    if request.method == "POST":
        values, errors = validate_settings_form(request.form)
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            save_settings(values)
            mqtt_client.reconfigure(get_settings())
            flash(_("Settings saved."), "success")
        return redirect(url_for("settings_page"))
    return render_template("settings.html", page="settings", ffplay_ok=bool(FFPLAY),
                           mqtt=mqtt_client.status)


@app.get("/api/mqtt/status")
def mqtt_status():
    return jsonify(mqtt_client.status)


def mqtt_brief():
    """What the sidebar shows about the MQTT connection (no secrets). None when MQTT is off."""
    s = get_settings()
    if not s["mqtt_enabled"]:
        return None
    st = mqtt_client.status
    last = st.get("last_message") or ""
    return {
        "state": st["state"], "detail": st["detail"],
        "broker": f"{'mqtts' if s['mqtt_tls'] else 'mqtt'}://{s['mqtt_host']}:{s['mqtt_port']}",
        "topic": s["mqtt_topic"], "qos": s["mqtt_qos"], "username": s["mqtt_username"],
        "received": st["received"], "pending": st["pending"], "attempts": st.get("attempts", 0),
        "last_connected": st.get("last_connected"), "next_retry": st.get("next_retry"),
        "last_message": last[:19] if last else None,       # just its time
        "auto_reconnect": s["mqtt_auto_reconnect"],
    }


@app.get("/api/mqtt/brief")
def mqtt_brief_api():
    """Sidebar status for any logged-in user (the full status is admin only)."""
    return jsonify(mqtt_brief() or {"state": "off"})


@app.post("/settings/mqtt/reconnect")
def mqtt_reconnect():
    """Try to connect again now instead of waiting for the next retry."""
    if mqtt_client.status["state"] == "off":
        return jsonify(error=_("MQTT is turned off.")), 400
    mqtt_client.reconnect_now()
    return jsonify(message=_("Reconnecting…"), status=mqtt_client.status)


@app.post("/player/stop")
def player_stop():
    stop_playback()
    return jsonify(ok=True, message=_("Playback stopped."))


@app.post("/settings/test-sound")
def test_sound():
    """Play a short phrase on the server speaker (not saved to history)."""
    lang = get_settings()["default_lang"]
    if lang not in TEST_PHRASES:
        lang = "en"
    try:
        path = _sample_file(lang, resolve_voice(lang), get_settings()["speech_speed"])
    except Exception as exc:
        return jsonify(error=_("Could not generate test sound: {error}", error=exc)), 502
    if not play_on_server(path, force=True):
        return jsonify(error=_("ffplay is not installed on the server.")), 500
    return jsonify(ok=True, message=_("Playing test sound on the server speaker."))


def _sample_file(lang, voice_id, speed=100):
    """Cached short test phrase for a voice and speed (not saved to history)."""
    path = os.path.join(AUDIO_DIR, f"_sample_{lang}_{voice_id}_{speed}.mp3")
    if not os.path.exists(path):
        tmp = path + ".tmp"
        if synthesize(TEST_PHRASES[lang], lang, speed, voice_id, tmp) != voice_id:
            os.remove(tmp)
            raise SpeechError(_("Microsoft voices are unreachable right now (check internet)."))
        os.replace(tmp, path)
    return path


@app.post("/settings/preview-voice")
def preview_voice():
    """Return a short sample of a voice for the browser to play (Settings page)."""
    data = request.get_json(silent=True) or {}
    lang, voice_id = data.get("lang"), data.get("voice")
    if lang not in VOICES or not find_voice(lang, voice_id):
        return jsonify(error=_("Unknown voice.")), 400
    try:
        speed = parse_speed(data.get("speed")) or 100
    except SpeechError as exc:
        return jsonify(error=str(exc)), 400
    speed = speed - speed % 5  # keep the sample cache small
    try:
        path = _sample_file(lang, find_voice(lang, voice_id)["id"], speed)
    except Exception as exc:
        return jsonify(error=_("Could not generate sample: {error}", error=exc)), 502
    return jsonify(url=url_for("audio", filename=os.path.basename(path)))


@app.post("/settings/test-chime")
def test_chime():
    name = (request.get_json(silent=True) or {}).get("chime", "")
    path = chime_file(name)
    if path is None:
        return jsonify(error=_("Pick a chime (ffmpeg is needed to make it).")), 400
    return jsonify(url=url_for("audio", filename=os.path.basename(path)))


# ---------- Chat AI (Claude runs the app through tools; see chat_ai.py) ----------
SECRET_SETTINGS = ("mqtt_password", "ai_api_key", "ai_local_key")


def _ai_key():
    return get_settings()["ai_api_key"] or os.environ.get("ANTHROPIC_API_KEY", "")


def ai_choice(s):
    """(provider, model name to show, ready?) for the current settings."""
    if s["ai_provider"] == "local":
        return "local", s["ai_local_model"], bool(s["ai_enabled"] and s["ai_local_url"] and s["ai_local_model"])
    return "claude", s["ai_model"], bool(s["ai_enabled"] and _ai_key())


def _row_brief(r):
    d = {"id": r["id"], "time": r["created_at"], "source": r["source"], "kind": r["kind"],
         "text": r["text"][:300]}
    if r["category"]:
        d["category"] = r["category"]
    if r["level"]:
        d["level"] = r["level"]
    if r["url"]:
        d["url"] = r["url"]
    return d


def ai_tool(name, a):
    """Run one Chat AI tool. Returns (text for Claude, is_error). Same rules as the web pages."""
    db = get_db()
    J = chat_ai.as_json
    if name == "send_message":
        data = {k: v for k, v in a.items() if v is not None}
        try:
            row, queued = handle_message(normalize(data), "ai")
        except (PayloadError, SpeechError) as exc:
            return str(exc), True
        return message_summary(row, queued), False
    if name == "get_history":
        q, args = "SELECT * FROM speeches WHERE 1=1", []
        if a.get("source"):
            q += " AND source = ?"; args.append(a["source"])
        if a.get("category"):
            q += " AND category = ?"; args.append(a["category"])
        if a.get("search"):
            q += " AND text LIKE ?"; args.append(f"%{a['search']}%")
        limit = max(1, min(50, int(a.get("limit") or 10)))
        rows = db.execute(q + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
        return J([_row_brief(r) for r in rows]), False
    if name == "get_status":
        st = get_stats()
        return J({"now": now_iso(), "player": player_status(), "play_on_server": get_settings()["play_on_server"],
                  "quiet_hours_now": in_quiet_hours(get_settings()),
                  "messages_total": st["total"], "messages_today": st["today"],
                  "mqtt": mqtt_client.status}), False
    if name == "get_settings":
        s = dict(get_settings())
        for k in SECRET_SETTINGS:
            s[k] = "(set)" if s[k] else "(not set)"
        return J(s), False
    if name == "update_settings":
        changes = a.get("changes")
        if not isinstance(changes, dict) or not changes:
            return "Give 'changes' as an object of setting names and new values.", True
        cur = get_settings()
        bad = [k for k in changes if k not in DEFAULT_SETTINGS or k.startswith(("ai_", "sys_"))]
        if bad:
            return f"Cannot change: {', '.join(bad)} (unknown setting or a Chat AI setting).", True
        form = settings_as_form(cur)
        for k, v in changes.items():
            if isinstance(DEFAULT_SETTINGS[k], bool):
                form.pop(k, None)
                if v is True or str(v).strip().lower() in ("1", "true", "on", "yes"):
                    form[k] = "on"
            else:
                form[k] = "" if v is None else str(v)
        values, errors = validate_settings_form(form)
        if errors:
            return "Not saved: " + " ".join(errors), True
        save_settings(values)
        new = get_settings()
        if any(k.startswith("mqtt_") for k in changes):
            mqtt_client.reconfigure(new)
        shown = {k: ("(set)" if k in SECRET_SETTINGS else new[k]) for k in changes}
        return "Saved: " + J(shown), False
    if name == "mqtt_reconnect":
        if mqtt_client.status["state"] == "off":
            return "MQTT is turned off (mqtt_enabled is false).", True
        mqtt_client.reconnect_now()
        return J({"ok": True, "status": mqtt_client.status}), False
    if name == "list_phrases":
        rows = db.execute("SELECT * FROM phrases ORDER BY label COLLATE NOCASE").fetchall()
        return J([{k: r[k] for k in ("id", "label", "text", "lang", "voice", "repeat")} for r in rows]), False
    if name == "add_phrase":
        v, errors = _form_message({k: a.get(k) for k in ("text", "lang", "voice", "repeat")})
        if errors:
            return " ".join(errors), True
        label = (a.get("label") or "").strip()[:60] or v["text"][:40]
        cur = db.execute("INSERT INTO phrases (label, text, lang, voice, repeat, created_at) "
                         "VALUES (?, ?, ?, ?, ?, ?)",
                         (label, v["text"], v["lang"], v["voice"], v["repeat"], now_iso()))
        db.commit()
        return J({"saved_phrase_id": cur.lastrowid, "label": label}), False
    if name == "speak_phrase":
        p = db.execute("SELECT * FROM phrases WHERE id = ?", (a.get("id"),)).fetchone()
        if p is None:
            return "Phrase not found.", True
        try:
            row = create_speech(p["text"], p["lang"], source="ai", voice=p["voice"] or None, repeat=p["repeat"])
        except SpeechError as exc:
            return str(exc), True
        return f"Playing phrase '{p['label']}' (message #{row['id']}).", False
    if name == "list_schedules":
        rows = db.execute("SELECT * FROM schedules ORDER BY enabled DESC, time").fetchall()
        return J([{k: r[k] for k in ("id", "time", "days", "on_date", "enabled", "text", "lang", "repeat", "last_run")}
                  for r in rows]), False
    if name == "add_schedule":
        v, errors = _form_message({k: a.get(k) for k in ("text", "lang", "voice", "repeat")})
        try:
            at = parse_hhmm(a.get("time", ""))
        except ValueError:
            errors.append("Time must look like 08:30.")
            at = ""
        on_date, days = None, "0123456"
        if a.get("on_date"):
            try:
                on_date = datetime.strptime(a["on_date"], "%Y-%m-%d").strftime("%Y-%m-%d")
            except ValueError:
                errors.append("on_date must look like 2026-12-31.")
        elif a.get("days") is not None:
            days = "".join(sorted({d for d in str(a["days"]) if d in "0123456"}))
            if not days:
                errors.append("Pick at least one day (0 = Monday … 6 = Sunday).")
        if errors:
            return " ".join(errors), True
        cur = db.execute("INSERT INTO schedules (text, lang, voice, repeat, time, days, on_date, created_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (v["text"], v["lang"], v["voice"], v["repeat"], at, days, on_date, now_iso()))
        db.commit()
        return J({"saved_schedule_id": cur.lastrowid, "time": at, "days": days, "on_date": on_date}), False
    if name in ("set_schedule_enabled", "delete_schedule"):
        if db.execute("SELECT 1 FROM schedules WHERE id = ?", (a.get("id"),)).fetchone() is None:
            return "Schedule not found.", True
        if name == "delete_schedule":
            db.execute("DELETE FROM schedules WHERE id = ?", (a["id"],))
        else:
            db.execute("UPDATE schedules SET enabled = ? WHERE id = ?", (1 if a.get("enabled") else 0, a["id"]))
        db.commit()
        return "Done.", False
    return f"Unknown tool: {name}", True


def _chat_thread(uid, provider="claude"):
    """(messages to send the model, log shown on the page). The two providers store messages in
    different formats, so after switching provider the model starts fresh; the page log stays."""
    row = get_db().execute("SELECT messages, log FROM chat_threads WHERE user_id = ?", (uid,)).fetchone()
    if not row:
        return [], []
    stored = json.loads(row["messages"])
    if isinstance(stored, list):                     # saved before Local AI existed: Claude format
        stored = {"provider": "claude", "messages": stored}
    msgs = stored["messages"] if stored.get("provider") == provider else []
    return msgs, json.loads(row["log"])


def _chat_save(uid, messages, log, provider="claude"):
    messages = {"provider": provider, "messages": messages}
    db = get_db()
    db.execute("INSERT INTO chat_threads (user_id, messages, log, updated_at) VALUES (?, ?, ?, ?) "
               "ON CONFLICT(user_id) DO UPDATE SET messages = excluded.messages, log = excluded.log, "
               "updated_at = excluded.updated_at",
               (uid, json.dumps(messages, ensure_ascii=False), json.dumps(log, ensure_ascii=False), now_iso()))
    db.commit()


@app.get("/chat")
def chat_page():
    s = get_settings()
    _msgs, log = _chat_thread(current_user()["id"])
    provider, model, ready = ai_choice(s)
    return render_template("chat.html", page="chat", log=log, ai_ready=ready, ai_model=model,
                           ai_provider=provider)


_chat_locks: dict[int, threading.Lock] = {}


@app.post("/chat/send")
def chat_send():
    s = get_settings()
    text = ((request.get_json(silent=True) or {}).get("message") or "").strip()
    if not text:
        return jsonify(error=_("Type a message first.")), 400
    if len(text) > 4000:
        return jsonify(error=_("Message too long (max {max} characters).", max=4000)), 400
    provider, model, ready = ai_choice(s)
    if not ready:
        return jsonify(error=_("Chat AI is off. Turn it on and set up Local AI (URL and model) in Settings.")
                       if provider == "local" else
                       _("Chat AI is off. Turn it on and add a Claude API key in Settings.")), 400
    uid = current_user()["id"]
    lock = _chat_locks.setdefault(uid, threading.Lock())
    if not lock.acquire(blocking=False):
        return jsonify(error=_("Still working on your last message…")), 409
    try:
        messages, log = _chat_thread(uid, provider)
        log.append({"role": "user", "text": text, "time": now_iso()})
        try:
            if provider == "local":
                out = chat_ai.run_turn_local(s["ai_local_url"], s["ai_local_key"], model, messages, text, ai_tool)
            else:
                client = anthropic.Anthropic(api_key=_ai_key(), timeout=120.0)
                out = chat_ai.run_turn(client, model, messages, text, ai_tool)
            entry = {"role": "assistant", "text": out["reply"], "tools": out["tools"], "time": now_iso(),
                     "model": model}
            status = 200
        except chat_ai.ChatError as exc:
            entry = {"role": "error", "text": str(exc), "tools": getattr(exc, "tools", []), "time": now_iso()}
            status = 502
        log.append(entry)
        if status != 200 and not entry["tools"]:
            log.pop()                          # nothing happened: forget the failed question too
            log.pop()
        else:
            _chat_save(uid, messages, log, provider)
        return jsonify(entry), status
    finally:
        lock.release()


@app.post("/settings/ai/models")
def ai_local_models():
    """Ask the local AI server which models it has (the "Load from server" button). Uses the URL and
    key typed on the page, or the saved ones when the key field is left empty."""
    s = get_settings()
    f = request.get_json(silent=True) or {}
    url = chat_ai.chat_url(f.get("url") or s["ai_local_url"])
    if not re.fullmatch(r"https?://[^\s/]+(/\S*)?", url):
        return jsonify(error=_("Local AI: the API base URL must start with http:// or https://")), 400
    try:
        models = chat_ai.list_models(url, (f.get("key") or "").strip() or s["ai_local_key"])
    except Exception as exc:
        return jsonify(error=chat_ai._local_error(exc)), 502
    return jsonify(models=models)


@app.post("/chat/reset")
def chat_reset():
    db = get_db()
    db.execute("DELETE FROM chat_threads WHERE user_id = ?", (current_user()["id"],))
    db.commit()
    return jsonify(ok=True)


# ---------- Phrases (one-click messages) ----------
def _form_message(f):
    """Shared validation for phrase and schedule forms. Returns (values, errors)."""
    errors = []
    text = (f.get("text") or "").strip()
    lang = f.get("lang") or "th"
    voice = (f.get("voice") or "").strip()
    if not text:
        errors.append(_("Please enter the message text."))
    elif len(text) > MAX_TEXT_LEN:
        errors.append(_("Text too long (max {max} characters).", max=MAX_TEXT_LEN))
    if lang not in LANGUAGES:
        errors.append(_("Unsupported language."))
    elif voice and voice not in ("male", "female") and not find_voice(lang, voice):
        errors.append(_("Unknown voice for this language."))
    try:
        repeat = parse_repeat(f.get("repeat"))
    except SpeechError as exc:
        errors.append(str(exc))
        repeat = 1
    return {"text": text, "lang": lang, "voice": voice, "repeat": repeat}, errors


@app.route("/phrases", methods=["GET", "POST"])
def phrases():
    db = get_db()
    if request.method == "POST":
        v, errors = _form_message(request.form)
        label = (request.form.get("label") or "").strip()[:60] or v["text"][:40]
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            db.execute("INSERT INTO phrases (label, text, lang, voice, repeat, created_at) "
                       "VALUES (?, ?, ?, ?, ?, ?)",
                       (label, v["text"], v["lang"], v["voice"], v["repeat"], now_iso()))
            db.commit()
            flash(_("Phrase saved."), "success")
        return redirect(url_for("phrases"))
    rows = db.execute("SELECT * FROM phrases ORDER BY label COLLATE NOCASE").fetchall()
    return render_template("phrases.html", page="phrases", phrases=rows)


@app.post("/phrases/<int:phrase_id>/speak")
def phrase_speak(phrase_id):
    p = get_db().execute("SELECT * FROM phrases WHERE id = ?", (phrase_id,)).fetchone()
    if p is None:
        return jsonify(error=_("Phrase not found.")), 404
    try:
        row = create_speech(p["text"], p["lang"], source="phrase",
                            voice=p["voice"] or None, repeat=p["repeat"])
    except SpeechError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(to_dict(row)), 201


@app.post("/phrases/<int:phrase_id>/delete")
def phrase_delete(phrase_id):
    db = get_db()
    db.execute("DELETE FROM phrases WHERE id = ?", (phrase_id,))
    db.commit()
    flash(_("Phrase deleted."), "success")
    return redirect(url_for("phrases"))


# ---------- Schedules (timed announcements) ----------
def schedule_is_due(sch, now):
    """True when schedule row `sch` should run at minute `now` (and hasn't run this minute)."""
    if not sch["enabled"] or sch["time"] != now.strftime("%H:%M"):
        return False
    if sch["last_run"] == now.strftime("%Y-%m-%d %H:%M"):
        return False
    if sch["on_date"]:
        return sch["on_date"] == now.strftime("%Y-%m-%d")
    return str(now.weekday()) in sch["days"]


def next_run(sch, now=None):
    """Next datetime the schedule fires, or None (one-time date passed / no days)."""
    now = (now or datetime.now()).replace(second=0, microsecond=0)
    hh, mm = map(int, sch["time"].split(":"))
    if sch["on_date"]:
        when = datetime.strptime(sch["on_date"], "%Y-%m-%d").replace(hour=hh, minute=mm)
        return when if when >= now else None
    for add in range(8):
        when = (now + timedelta(days=add)).replace(hour=hh, minute=mm)
        if when >= now and str(when.weekday()) in sch["days"]:
            return when
    return None


def upcoming_schedules(rows):
    items = [(next_run(r), r) for r in rows if r["enabled"]]
    return sorted([(w, r) for w, r in items if w], key=lambda x: x[0])


def days_label(sch):
    if sch["on_date"]:
        return _("Once on {date}", date=sch["on_date"])
    d = sch["days"]
    if d == "0123456":
        return _("Every day")
    if d == "01234":
        return _("Mon–Fri")
    if d == "56":
        return _("Sat–Sun")
    return ", ".join(_(WEEKDAYS[int(c)]) for c in d) or _("No days")


def day_time(when, fmt="%H:%M"):
    """'Mon 08:00' with the weekday name in the interface language."""
    return f"{_(WEEKDAYS[when.weekday()])} {when.strftime(fmt)}"


app.jinja_env.globals.update(days_label=days_label, next_run=next_run, day_time=day_time)


def run_schedule(sch):
    return create_speech(sch["text"], sch["lang"], source="schedule",
                         voice=sch["voice"] or None, repeat=sch["repeat"])


@app.route("/schedule", methods=["GET", "POST"])
def schedule():
    db = get_db()
    if request.method == "POST":
        f = request.form
        v, errors = _form_message(f)
        try:
            at = parse_hhmm(f.get("time", ""))
        except ValueError:
            errors.append(_("Time must look like 08:30."))
            at = ""
        on_date = None
        if f.get("mode") == "once":
            try:
                on_date = datetime.strptime(f.get("on_date", ""), "%Y-%m-%d").strftime("%Y-%m-%d")
            except ValueError:
                errors.append(_("Pick a date for a one-time announcement."))
            days = "0123456"
        else:
            days = "".join(sorted({d for d in f.getlist("days") if d in "0123456" and len(d) == 1}))
            if not days:
                errors.append(_("Pick at least one day."))
        if errors:
            for e in errors:
                flash(e, "error")
        else:
            db.execute("INSERT INTO schedules (text, lang, voice, repeat, time, days, on_date, "
                       "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (v["text"], v["lang"], v["voice"], v["repeat"], at, days, on_date, now_iso()))
            db.commit()
            flash(_("Announcement scheduled."), "success")
        return redirect(url_for("schedule"))
    rows = db.execute("SELECT * FROM schedules ORDER BY enabled DESC, time").fetchall()
    return render_template("schedule.html", page="schedule", schedules=rows,
                           today=date.today().isoformat(), now_hm=datetime.now().strftime("%H:%M"))


@app.post("/schedule/<int:sch_id>/toggle")
def schedule_toggle(sch_id):
    db = get_db()
    db.execute("UPDATE schedules SET enabled = 1 - enabled WHERE id = ?", (sch_id,))
    db.commit()
    return redirect(url_for("schedule"))


@app.post("/schedule/<int:sch_id>/run")
def schedule_run(sch_id):
    sch = get_db().execute("SELECT * FROM schedules WHERE id = ?", (sch_id,)).fetchone()
    if sch is None:
        return jsonify(error=_("Schedule not found.")), 404
    try:
        row = run_schedule(sch)
    except SpeechError as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(to_dict(row)), 201


@app.post("/schedule/<int:sch_id>/delete")
def schedule_delete(sch_id):
    db = get_db()
    db.execute("DELETE FROM schedules WHERE id = ?", (sch_id,))
    db.commit()
    flash(_("Schedule deleted."), "success")
    return redirect(url_for("schedule"))


def cleanup_old(db, days):
    """Delete messages older than `days` days and their MP3 files. Returns the count."""
    if days <= 0:
        return 0
    cutoff = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    rows = db.execute("SELECT id, filename, kind FROM speeches WHERE created_at < ?",
                      (cutoff,)).fetchall()
    for r in rows:
        if is_local(r):
            try:
                os.remove(os.path.join(AUDIO_DIR, r["filename"]))
            except OSError:
                pass
    db.execute("DELETE FROM speeches WHERE created_at < ?", (cutoff,))
    db.commit()
    return len(rows)


def scheduler_tick(now=None):
    """Run due schedules; once an hour, clean up old messages. Safe to call any time."""
    now = now or datetime.now()
    with app.app_context():
        db = get_db()
        for sch in db.execute("SELECT * FROM schedules WHERE enabled = 1").fetchall():
            if not schedule_is_due(sch, now):
                continue
            db.execute("UPDATE schedules SET last_run = ?, enabled = ? WHERE id = ?",
                       (now.strftime("%Y-%m-%d %H:%M"), 0 if sch["on_date"] else 1, sch["id"]))
            db.commit()
            try:
                run_schedule(sch)
            except Exception:
                app.logger.exception("Scheduled announcement #%s failed", sch["id"])
        if now.minute == 0 and now.second < SCHEDULER_TICK:
            n = cleanup_old(db, get_settings()["retention_days"])
            if n:
                app.logger.info("Cleanup: deleted %d old messages", n)
        system_tick(now)


def _scheduler_loop():
    while True:
        try:
            scheduler_tick()
        except Exception:
            app.logger.exception("Scheduler tick failed")
        time.sleep(SCHEDULER_TICK - time.time() % SCHEDULER_TICK)


def start_scheduler():
    threading.Thread(target=_scheduler_loop, daemon=True, name="scheduler").start()


# ---------- System: resources, backup / restore, restart, update, recovery (see system_tools.py) ----------
CPU = system_tools.CpuSampler()
JOBS = system_tools.Jobs()
UPDATE_STATE = os.path.join(STATE_DIR, ".update_state.json")    # previous version, for "Roll back"
RECOVERY_FILE = os.path.join(STATE_DIR, ".recovery.json")       # what recover.py did at start-up
BOOT_FILE = os.path.join(STATE_DIR, ".boot_state.json")         # recover.py's failed-start counter
SYS_STATE = os.path.join(STATE_DIR, ".system_state.json")       # day of the last automatic backup / restart
OS_UPDATE_CMD = ["/usr/local/sbin/app-msn-os-update"]           # installed by setup_system.sh
REBOOT_CMD = ["/usr/bin/systemctl", "reboot"]
SYS_WINDOW_MIN = 30              # an automatic backup/restart still runs this many minutes after its time
RESTART_WAIT_MAX = 15 * 60       # a scheduled restart waits for playback to end, at most this long
HEALTHY_AFTER = 120              # s up before the failed-start counter is cleared
ALERT_EVERY = 6 * 3600           # the same health warning at most every 6 hours
APP_START = time.time()
_alerted: dict[str, float] = {}
_restart_due_since = None


def system_alert(text, level="warning", **kw):
    """An alert from the Pi itself (chime, spoken, History), if System alerts are on."""
    s = get_settings()
    if not s["sys_alerts"]:
        return None
    p = normalize({"type": "noti", "title": "System", "text": _in_lang(text, s["default_lang"], **kw),
                   "level": level})
    return handle_message(p, "system")


def restart_app(reason, delay=1.5):
    """Start the app again in the same process (systemd keeps watching it): stop playback and
    MQTT, then exec. The delay lets the web page get its answer first."""
    app.logger.warning("Restarting app-msn: %s", reason)

    def go():
        time.sleep(delay)
        try:
            stop_playback()
            mqtt_client.stop()
        except Exception:
            pass
        os.execv(sys.executable, [sys.executable, *sys.argv])
    threading.Thread(target=go, daemon=True, name="restart").start()


def _referenced_files():
    return {r[0] for r in get_db().execute("SELECT filename FROM speeches WHERE filename IS NOT NULL AND filename != ''")}


def run_maintenance(log, backup=False, include_audio=False):
    """Nightly upkeep (also the "Optimize now" button): backup, database tidy-up, audio clean-up."""
    with app.app_context():
        s = get_settings()
        if backup:
            name = system_tools.make_backup(BACKUP_DIR, DB_PATH, BASE_DIR, include_audio, AUDIO_DIR, "auto")
            log(f"Backup saved: {name}")
            for old in system_tools.prune_backups(BACKUP_DIR, s["sys_backup_keep"]):
                log(f"Old backup removed: {old}")
        n = cleanup_old(get_db(), s["retention_days"])
        if n:
            log(f"Deleted {n} messages older than {s['retention_days']} days")
        files, freed, used = system_tools.trim_audio(AUDIO_DIR, _referenced_files(), s["sys_audio_max_mb"])
        log(f"Audio folder: removed {files} files ({freed / 2**20:.1f} MB)"
            + (f", {len(used)} of them oldest messages over the {s['sys_audio_max_mb']} MB limit" if used else ""))
        saved = system_tools.db_maintenance(DB_PATH)
        log(f"Database optimized ({saved // 1024} KB saved)")
    return "Done."


def _in_window(now, hhmm):
    try:
        h, m = map(int, parse_hhmm(hhmm).split(":"))
    except ValueError:
        return False
    start = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return start <= now < start + timedelta(minutes=SYS_WINDOW_MIN)


def system_tick(now):
    """Called by the scheduler every tick: nightly backup, scheduled restart, health alerts."""
    global _restart_due_since
    s = get_settings()
    state = system_tools.read_json(SYS_STATE)
    today = now.strftime("%Y-%m-%d")
    if _in_window(now, s["sys_backup_time"]) and state.get("maintenance_day") != today:
        if JOBS.start("nightly", lambda log: run_maintenance(log, s["sys_backup_enabled"], s["sys_backup_audio"])):
            system_tools.write_json(SYS_STATE, {**state, "maintenance_day": today})
    if (s["sys_restart_enabled"] and str(now.weekday()) in s["sys_restart_days"]
            and _in_window(now, s["sys_restart_time"]) and state.get("restart_day") != today):
        _restart_due_since = _restart_due_since or time.time()
        busy = player_status()["playing"] or player_status()["queued"] or (
            JOBS.current and JOBS.current["state"] == "running")
        if not busy or time.time() - _restart_due_since > RESTART_WAIT_MAX:
            system_tools.write_json(SYS_STATE, {**system_tools.read_json(SYS_STATE), "restart_day": today})
            _restart_due_since = None
            restart_app("scheduled restart")
    if now.minute % 5 == 0 and now.second < SCHEDULER_TICK:
        r = system_tools.resources(CPU, BASE_DIR, AUDIO_DIR, DB_PATH)
        for key, text, kw in system_tools.warnings(r):
            if time.time() - _alerted.get(key, 0) > ALERT_EVERY:
                _alerted[key] = time.time()
                app.logger.warning("System: " + text.format(**kw))
                system_alert(text, **kw)


def announce_recovery():
    """Alert once about what recover.py did before this start (database restored, update undone)."""
    data = system_tools.read_json(RECOVERY_FILE)
    events = data.get("events", [])
    new = [e for e in events if not e.get("seen")]
    if not new:
        return
    for e in new:
        e["seen"] = True
        app.logger.warning("Recovery at start-up: %s: %s", e["action"], e["detail"])
        try:
            system_alert("Recovery at start-up: {detail}", level="critical", detail=e["detail"])
        except Exception:
            app.logger.exception("Could not raise the recovery alert")
    system_tools.write_json(RECOVERY_FILE, {"events": events})


def _watchdog_loop():
    """Tell systemd the app is alive (only while its web server answers), and clear recover.py's
    failed-start counter once the app has been up for a while."""
    wd = system_tools.watchdog_seconds()
    system_tools.sd_notify("READY=1")
    port = int(os.environ.get("PORT", 80))
    healthy = False
    while True:
        try:
            ok = requests.get(f"http://127.0.0.1:{port}/api/health", timeout=10).ok
        except Exception:
            ok = False
        if ok:
            system_tools.sd_notify("WATCHDOG=1")
            if not healthy and time.time() - APP_START > HEALTHY_AFTER:
                healthy = True
                if os.path.exists(BOOT_FILE):
                    system_tools.write_json(BOOT_FILE, {**system_tools.read_json(BOOT_FILE), "starts": 0})
        if healthy and not wd:
            return                   # nothing more to do without a systemd watchdog
        time.sleep(wd / 3 if wd else 30)


def _sudo_ok(cmd):
    try:
        return system_tools.sudo_allowed(cmd)
    except Exception:
        return False


def _job_json():
    return JOBS.current or {}


@app.get("/system")
def system_page():
    s = get_settings()
    return render_template(
        "system.html", page="system", backups=system_tools.list_backups(BACKUP_DIR),
        version=system_tools.version_info(BASE_DIR), update_state=system_tools.read_json(UPDATE_STATE),
        recovery=list(reversed(system_tools.read_json(RECOVERY_FILE).get("events", [])))[:10],
        sys_state=system_tools.read_json(SYS_STATE),
        systemd=bool(os.environ.get("INVOCATION_ID")), watchdog=system_tools.watchdog_seconds(),
        recover_on=os.path.exists(BOOT_FILE), can_reboot=_sudo_ok(REBOOT_CMD),
        can_os_update=_sudo_ok(OS_UPDATE_CMD), reboot_required=os.path.exists("/var/run/reboot-required"),
        job=_job_json(), weekdays=WEEKDAYS, s=s)


@app.get("/api/system/resources")
def system_resources():
    r = system_tools.resources(CPU, BASE_DIR, AUDIO_DIR, DB_PATH)
    r["warnings"] = [_(text, **kw) for _k, text, kw in system_tools.warnings(r)]
    r["throttle_problems"] = [_(p) for p in r["throttle_problems"]]
    return jsonify(r)


@app.get("/api/system/job")
def system_job():
    return jsonify(_job_json())


@app.post("/system/settings")
def system_settings():
    f = request.form
    errors = []
    times = {}
    for k in ("sys_backup_time", "sys_restart_time"):
        try:
            times[k] = parse_hhmm(f.get(k, ""))
        except ValueError:
            errors.append(_("Times must be HH:MM (24-hour)."))
    days = "".join(sorted(set(d for d in f.getlist("sys_restart_days") if d in "0123456" and len(d) == 1)))
    try:
        keep, max_mb = int(f.get("sys_backup_keep", 7)), int(f.get("sys_audio_max_mb", 0))
    except ValueError:
        keep, max_mb = -1, -1
    if not 1 <= keep <= 60:
        errors.append(_("Keep between 1 and 60 automatic backups."))
    if not 0 <= max_mb <= 100000:
        errors.append(_("Audio folder limit must be between 0 and 100000 MB."))
    if f.get("sys_restart_enabled") == "on" and not days:
        errors.append(_("Pick at least one day for the scheduled restart."))
    if errors:
        for e in dict.fromkeys(errors):
            flash(e, "error")
    else:
        save_settings({"sys_backup_enabled": f.get("sys_backup_enabled") == "on",
                       "sys_backup_audio": f.get("sys_backup_audio") == "on",
                       "sys_backup_keep": keep, "sys_audio_max_mb": max_mb,
                       "sys_restart_enabled": f.get("sys_restart_enabled") == "on",
                       "sys_restart_days": days or "0123456", "sys_alerts": f.get("sys_alerts") == "on",
                       **times})
        flash(_("Settings saved."), "success")
    return redirect(url_for("system_page"))


def _start_job(name, fn):
    if not JOBS.start(name, fn):
        return jsonify(error=_("Another task is still running. Wait for it to finish.")), 409
    return jsonify(ok=True, job=_job_json())


@app.post("/system/optimize")
def system_optimize():
    return _start_job("optimize", run_maintenance)


@app.post("/system/backup")
def system_backup():
    audio = (request.get_json(silent=True) or {}).get("audio") is True

    def job(log):
        name = system_tools.make_backup(BACKUP_DIR, DB_PATH, BASE_DIR, audio, AUDIO_DIR, "manual")
        log(f"Backup saved: {name}")
    return _start_job("backup", job)


def _backup_path(name):
    if not system_tools.BACKUP_RE.match(name) or not os.path.isfile(os.path.join(BACKUP_DIR, name)):
        abort(404)
    return os.path.join(BACKUP_DIR, name)


@app.get("/system/backup/<name>")
def system_backup_download(name):
    _backup_path(name)
    return send_from_directory(BACKUP_DIR, name, as_attachment=True, mimetype="application/zip")


@app.post("/system/backup/<name>/delete")
def system_backup_delete(name):
    os.remove(_backup_path(name))
    return jsonify(ok=True)


def _check_backup_file(path):
    z, _man = system_tools.check_backup(path)
    z.close()


def _restore(path):
    """Check, keep a copy of the current data, restore, restart."""
    try:
        _check_backup_file(path)
    except system_tools.BackupError as exc:
        return jsonify(error=_(str(exc))), 400
    if JOBS.current and JOBS.current["state"] == "running":
        return jsonify(error=_("Another task is still running. Wait for it to finish.")), 409
    safety = system_tools.make_backup(BACKUP_DIR, DB_PATH, BASE_DIR, label="before-restore")
    try:
        man = system_tools.restore_backup(path, DB_PATH, BASE_DIR, AUDIO_DIR)
    except Exception as exc:
        app.logger.exception("Restore failed")
        return jsonify(error=_("Restore failed: {error}. Your data before the restore is in {name}.",
                               error=exc, name=safety)), 500
    restart_app("restored a backup")
    return jsonify(ok=True, message=_("Backup from {date} restored. The app restarts now; log in again if asked.",
                                      date=(man.get("created") or "?").replace("T", " ")), safety=safety)


@app.post("/system/backup/<name>/restore")
def system_backup_restore(name):
    return _restore(_backup_path(name))


@app.post("/system/restore-upload")
def system_restore_upload():
    up = request.files.get("file")
    if not up or not up.filename:
        return jsonify(error=_("Choose a backup file first.")), 400
    os.makedirs(BACKUP_DIR, mode=0o700, exist_ok=True)
    name = f"appmsn-{datetime.now():%Y%m%d-%H%M%S}-uploaded.zip"
    path = os.path.join(BACKUP_DIR, name)
    up.save(path + ".part")
    try:
        _check_backup_file(path + ".part")
    except system_tools.BackupError as exc:
        os.remove(path + ".part")
        return jsonify(error=_(str(exc))), 400
    os.replace(path + ".part", path)
    return _restore(path)


@app.post("/system/restart")
def system_restart():
    restart_app(f"by {current_user()['username']}")
    return jsonify(ok=True, message=_("Restarting the app… The page reloads in a few seconds."))


@app.post("/system/reboot")
def system_reboot():
    if not _sudo_ok(REBOOT_CMD):
        return jsonify(error=_("Not allowed yet: run sudo bash setup_system.sh on the Pi once.")), 400
    app.logger.warning("Reboot requested by %s", current_user()["username"])

    def go():
        time.sleep(2)
        stop_playback()
        subprocess.run(["sudo", "-n", *REBOOT_CMD], timeout=60)
    threading.Thread(target=go, daemon=True).start()
    return jsonify(ok=True, message=_("The Pi is restarting. It is back in about a minute."))


@app.post("/system/update/check")
def system_update_check():
    try:
        return jsonify(system_tools.check_updates(BASE_DIR))
    except (system_tools.UpdateError, OSError, subprocess.TimeoutExpired) as exc:
        return jsonify(error=str(exc)), 400


@app.post("/system/update")
def system_update():
    def job(log):
        name = system_tools.make_backup(BACKUP_DIR, DB_PATH, BASE_DIR, label="before-update")
        log(f"Backup saved: {name}")
        system_tools.apply_update(BASE_DIR, UPDATE_STATE, log=log)
        log("Restarting the app with the new version …")
        restart_app("update")
    return _start_job("update", job)


@app.post("/system/rollback")
def system_rollback():
    def job(log):
        system_tools.rollback(BASE_DIR, UPDATE_STATE, log=log)
        log("Restarting the app with the earlier version …")
        restart_app("roll back")
    return _start_job("rollback", job)


@app.post("/system/os-update")
def system_os_update():
    if not _sudo_ok(OS_UPDATE_CMD):
        return jsonify(error=_("Not allowed yet: run sudo bash setup_system.sh on the Pi once.")), 400

    def job(log):
        system_tools.run_logged(["sudo", "-n", *OS_UPDATE_CMD], log)
        if os.path.exists("/var/run/reboot-required"):
            log("A restart of the Pi is needed to finish the update.")
    return _start_job("os-update", job)


@app.post("/player/replay/<int:speech_id>")
def replay(speech_id):
    """Play a saved message again on the server speaker/screen."""
    row = get_db().execute("SELECT * FROM speeches WHERE id = ?", (speech_id,)).fetchone()
    if row is None:
        return jsonify(error=_("Message not found.")), 404
    target = os.path.join(AUDIO_DIR, row["filename"]) if is_local(row) else row["url"]
    if is_local(row) and not os.path.exists(target):
        return jsonify(error=_("The audio file is gone.")), 410
    if not play_on_server(target, kind=row["kind"], force=True):
        return jsonify(error=_("ffplay is not installed on the server.")), 500
    return jsonify(ok=True, message=_("Playing on the server."))


@app.get("/api/player")
def api_player():
    return jsonify(player_status())


@app.get("/api/health")
def api_health():
    s = get_settings()
    disk = shutil.disk_usage(AUDIO_DIR)
    get_db().execute("SELECT 1").fetchone()
    return jsonify(ok=True, player=player_status(), mqtt=mqtt_client.status["state"],
                   ffplay=bool(FFPLAY), ffmpeg=bool(FFMPEG), microsoft_voices=edge_tts is not None,
                   quiet_now=in_quiet_hours(s), disk_free_mb=disk.free // 2**20)


@app.get("/lang/<code>")
def set_lang(code):
    """Switch the interface language for this browser (no login: stored in a cookie)."""
    if code not in UI_LANGS:
        abort(404)
    nxt = request.args.get("next", "")
    resp = make_response(redirect(nxt if nxt.startswith("/") and not nxt.startswith("//")
                                  else url_for("index")))
    resp.set_cookie(LANG_COOKIE, code, max_age=5 * 365 * 24 * 3600, samesite="Lax")
    return resp


@app.route("/help")
def help_page():
    """The user manual, in English or Thai (defaults to the interface language)."""
    doc_lang = request.args.get("doc")
    if doc_lang not in docs.GUIDES:
        doc_lang = ui_lang()
    title, toc, body = docs.guide(doc_lang)
    return render_template("help.html", page="help", doc_lang=doc_lang, doc_title=title,
                           toc=toc, body=body)


# ---------- Actions / API ----------
def _played_json(row, queued, status=201):
    out = to_dict(row)
    out["played_on_server"] = queued
    out["message"] = (_("Playing on the server: {title}", title=row["text"][:60]) if queued else
                      _("Saved, but not played on the server speaker (it is off or in quiet hours)."))
    return jsonify(out), status


def _message_json(source, data):
    """The standard message format (messages.py) from the HTTP API."""
    try:
        row, queued = handle_message(normalize(data), source)
    except (PayloadError, SpeechError) as exc:
        return jsonify(error=_(str(exc))), 400
    if row is None:
        return jsonify(ok=True, message=_("Stopped playback and cleared the queue.")), 200
    return _played_json(row, queued)


def _link_json(source, data):
    kind = str(data.get("type") or "").lower()
    try:
        row, queued = create_link(data.get("url") or data.get("link"), kind if kind in ("audio", "video") else None,
                                  data.get("title"), source=source,
                                  repeat=parse_repeat(data.get("repeat")))
    except SpeechError as exc:
        return jsonify(error=str(exc)), 400
    return _played_json(row, queued)


def _speak_json(source):
    data = request.get_json(silent=True) or request.form
    slow = data.get("slow")
    if isinstance(slow, str):
        slow = slow.lower() in ("1", "true", "on", "yes")
    try:
        row = create_speech(data.get("text"), data.get("lang"),
                            None if slow is None else bool(slow), source=source,
                            voice=data.get("voice") or data.get("gender"),
                            speed=parse_speed(data.get("speed")),
                            repeat=parse_repeat(data.get("repeat")))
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
                      request.form.get("slow") == "on", voice=request.form.get("voice") or None,
                      repeat=parse_repeat(request.form.get("repeat")))
        flash(_("Speech generated!"), "success")
    except SpeechError as exc:
        flash(str(exc), "error")
    return redirect(url_for("index"))


@app.post("/play-link")
def play_link():
    """Play an mp3 (or other audio/video) link on the server, from the Dashboard."""
    if request.is_json:
        return _link_json("web", request.get_json(silent=True) or {})
    resp, _status = _link_json("web", request.form)
    data = resp.get_json()
    flash(data.get("message") or data.get("error"), "success" if "error" not in data else "error")
    return redirect(url_for("index"))


@app.post("/api/play")
@require_api_key
def api_play():
    """For other programs: play an mp3 (or other audio/video) link. Header X-API-Key: <key>.
    Body: {"url": "https://host/song.mp3", "title": "Song", "type": "audio" | "video", "repeat": 1-5}"""
    data = request.get_json(silent=True) or request.form
    return _link_json("api", data)


@app.post("/api/message")
@require_api_key
def api_message():
    """For other programs, the standard message format (same as MQTT). Header X-API-Key: <key>.
    {"type": "text" | "link" | "noti" | "sms" | "stop", ...}: see messages.py and the API Keys page."""
    return _message_json("api", request.get_json(silent=True) or request.form)


@app.post("/api/speak")
@require_api_key
def api_speak():
    """Older name for /api/message (kept for existing programs): text, links and every type."""
    return _message_json("api", request.get_json(silent=True) or request.form)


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
    mime = "audio/mpeg" if filename.endswith(".mp3") else mimetypes.guess_type(filename)[0]
    return send_from_directory(AUDIO_DIR, filename, mimetype=mime or "application/octet-stream",
                               as_attachment=download)


@app.post("/delete/<int:speech_id>")
def delete(speech_id):
    db = get_db()
    row = db.execute("SELECT filename, kind FROM speeches WHERE id = ?", (speech_id,)).fetchone()
    if row is None:
        abort(404)
    path = os.path.join(AUDIO_DIR, row["filename"])
    if is_local(row) and os.path.exists(path):
        os.remove(path)
    db.execute("DELETE FROM speeches WHERE id = ?", (speech_id,))
    db.commit()
    flash(_("Deleted."), "success")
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

def start_background():
    with app.app_context():
        mqtt_client.reconfigure(get_settings())
        announce_recovery()
    start_scheduler()
    threading.Thread(target=_watchdog_loop, daemon=True, name="watchdog").start()

@app.cli.command("create-user")
@click.argument("username")
@click.option("--role", type=click.Choice(list(ROLES)), default="user", show_default=True)
@click.password_option()
def create_user_cmd(username, role, password):
    """Add a login account (use --role admin for an administrator)."""
    error = create_user(username, password, role)
    if error:
        raise click.ClickException(error)
    click.echo(f"Created {role} {username}")


@app.cli.command("set-password")
@click.argument("username")
@click.password_option()
def set_password_cmd(username, password):
    """Reset a user's password (e.g. a forgotten admin password)."""
    if len(password) < PASSWORD_MIN:
        raise click.ClickException(f"Password must be at least {PASSWORD_MIN} characters.")
    db = get_db()
    cur = db.execute("UPDATE users SET password_hash = ? WHERE username = ?",
                     (generate_password_hash(password), username))
    db.commit()
    if cur.rowcount == 0:
        raise click.ClickException(f"No user named {username}")
    click.echo(f"Password changed for {username}")


@app.cli.command("list-users")
def list_users_cmd():
    """Show all login accounts."""
    for r in get_db().execute("SELECT * FROM users ORDER BY id"):
        click.echo(f"{r['id']:>3}  {r['role']:<6} {r['username']:<20} last login: {r['last_login_at'] or '-'}")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 80))
    if os.environ.get("FLASK_DEBUG") == "1":  # dev only: auto-reload + debugger
        if os.environ.get("WERKZEUG_RUN_MAIN") == "true":  # only in the reloader's child
            start_background()
        app.run(host="0.0.0.0", port=port, debug=True)
    else:
        from waitress import serve  # production server, low memory on the Pi
        start_background()
        # Listen on IPv4 and IPv6: avahi advertises appmsn.local with an IPv6
        # address too, and clients that try it first get "connection refused".
        serve(app, listen=f"0.0.0.0:{port} [::]:{port}", threads=4)

