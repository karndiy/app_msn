"""The standard appmsn message format, shared by MQTT and the HTTP API (/api/message).

    {"type": "text", "text": "สวัสดีครับ", "lang": "th", "voice": "female", "speed": 100, "slow": false, "repeat": 1}
    {"type": "link", "url": "http://nas.local/bell.mp3", "title": "Bell", "repeat": 1}
    {"type": "noti", "text": "Server is down", "title": "NAS", "level": "critical", "sound": "alarm", "repeat": 2}
    {"type": "sms",  "text": "ถึงแล้วครับ", "from": "0812345678", "name": "Somchai"}
    {"type": "stop"}

Only "type" plus the fields marked required below are needed; the rest fall back to Settings.
"type" may also be sent as "mode". Older payloads keep working: no type + "text" = text,
no type + "url" = link, "tts" = text, "audio" / "video" = link of that kind.
"""
from urllib.parse import urlparse

VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts", ".m3u8", ".flv", ".wmv")
LEVELS = ("info", "warning", "critical")
LEVEL_SOUNDS = {"info": "dingdong", "warning": "bell", "critical": "alarm"}   # default alert sound

TYPE_ALIASES = {
    "": "text", "text": "text", "tts": "text", "speak": "text",
    "link": "link", "url": "link", "media": "link", "audio": "link", "video": "link",
    "noti": "noti", "notification": "noti", "notify": "noti", "alert": "noti",
    "sms": "sms",
    "stop": "stop",
}

# What each type takes, for the docs and the API Keys page builder: (field, required, note)
FIELDS = {
    "text": [("text", True, "message to speak"), ("lang", False, "th, en, ja…"),
             ("voice", False, "male | female | voice id"), ("speed", False, "50–200 %"),
             ("slow", False, "true | false"), ("repeat", False, "1–5")],
    "link": [("url", True, "http(s) link to an MP3 (or video)"), ("title", False, "name in History"),
             ("type", False, "link | audio | video"), ("repeat", False, "1–5")],
    "noti": [("text", True, "alert message"), ("title", False, "e.g. the system name"),
             ("level", False, "info | warning | critical"), ("sound", False, "dingdong | bell | beep | alarm | none"),
             ("lang", False, "th, en…"), ("voice", False, "male | female"), ("repeat", False, "1–5")],
    "sms": [("text", True, "SMS text"), ("from", False, "phone number"), ("name", False, "sender name"),
            ("lang", False, "th, en…"), ("voice", False, "male | female"), ("repeat", False, "1–5")],
    "stop": [],
}


class PayloadError(ValueError):
    pass


def is_link(s):
    s = (s or "").strip()
    p = urlparse(s)
    return p.scheme in ("http", "https") and bool(p.netloc) and " " not in s


def guess_kind(url):
    path = urlparse(url).path.lower()
    return "video" if path.endswith(VIDEO_EXTS) else "audio"


def _bool(v):
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "on", "yes")
    return None if v is None else bool(v)


def _str(v, limit=200):
    return str(v).strip()[:limit] if v not in (None, "") else ""


def normalize(data):
    """Check a message (a dict) and return it in one shape:
    {"kind": tts | audio | video | noti | sms | stop, ...}. Raises PayloadError."""
    if not isinstance(data, dict):
        raise PayloadError("The message must be a JSON object")
    raw_type = str(data.get("type") or data.get("mode") or "").lower().strip()
    url = _str(data.get("url") or data.get("link"), 4000)
    if raw_type == "" and url:
        raw_type = "link"
    kind = TYPE_ALIASES.get(raw_type)
    if kind is None:
        raise PayloadError(f"Unknown type '{raw_type}'. Use text, link, noti, sms or stop")
    if kind == "stop":
        return {"kind": "stop"}
    common = {"repeat": data.get("repeat")}
    if kind == "link":
        if not url or not is_link(url):
            raise PayloadError("'url' must be an http(s) link")
        media = raw_type if raw_type in ("audio", "video") else guess_kind(url)
        return {"kind": media, "url": url, **common,
                "title": _str(data.get("title") or data.get("text"), 5000) or url}

    text = _str(data.get("text") or data.get("message"), 5000)
    if not text:
        raise PayloadError("'text' is required")
    speech = {"text": text, "lang": data.get("lang"), "voice": data.get("voice") or data.get("gender"),
              "speed": data.get("speed"), "slow": _bool(data.get("slow")), **common}
    if kind == "text":
        return {"kind": "tts", **speech}
    if kind == "noti":
        level = str(data.get("level") or data.get("priority") or "info").lower().strip()
        if level not in LEVELS:
            raise PayloadError("'level' must be info, warning or critical")
        sound = data.get("sound")
        return {"kind": "noti", **speech, "title": _str(data.get("title")), "level": level,
                "sound": LEVEL_SOUNDS[level] if sound in (None, "") else str(sound).lower().strip()}
    sender = _str(data.get("from") or data.get("sender") or data.get("phone"), 40)
    return {"kind": "sms", **speech, "sender": sender, "name": _str(data.get("name"), 80)}
