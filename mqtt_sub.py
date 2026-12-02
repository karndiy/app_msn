"""MQTT / MQTTS subscriber: turns incoming messages into speech or media playback.

Payload formats accepted on the subscribed topic:
  plain text            สวัสดี                              -> speak it (default language)
  plain link            https://host/song.mp3               -> play it (audio/video by extension)
  JSON text             {"text": "Hello", "lang": "en", "slow": false, "voice": "male"}
                        voice (optional, th/en): male | female | ชาย | หญิง | a voice id
                        such as th-TH-NiwatNeural; default = voice chosen in Settings
                        speed (optional): 50-200 = % of normal; default = Settings speed
                        repeat (optional): 1-5 = times the server plays it
  JSON link             {"url": "https://host/song.mp3", "title": "Song", "repeat": 2}
                        audio links are downloaded first (checked, kept for replay);
                        type audio | video is guessed from the extension when omitted
  JSON stop             {"type": "stop"}                    -> stop playback, clear queue
"type" may also be sent as "mode"; values: tts | audio | video | link | stop.

Messages are handled one at a time on a worker thread, in the order they arrive, so a slow
download or speech service never blocks the MQTT connection. "stop" is handled at once and
also drops messages still waiting.
"""
import json
import queue
import ssl
import threading
import uuid
from datetime import datetime
from urllib.parse import urlparse

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

VIDEO_EXTS = (".mp4", ".mkv", ".webm", ".mov", ".avi", ".m4v", ".ts", ".m3u8", ".flv", ".wmv")


class PayloadError(ValueError):
    pass


def is_link(s):
    p = urlparse(s.strip())
    return p.scheme in ("http", "https") and bool(p.netloc) and " " not in s.strip()


def guess_kind(url):
    path = urlparse(url).path.lower()
    return "video" if path.endswith(VIDEO_EXTS) else "audio"


def parse_payload(raw: bytes) -> dict:
    """Return {"kind": tts|audio|video|stop, ...}. Raises PayloadError."""
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise PayloadError("Payload is not UTF-8 text") from exc
    if not text:
        raise PayloadError("Empty payload")

    data = None
    if text[0] in "{[":
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None  # treat as plain text
    if data is None:
        if is_link(text):
            return {"kind": guess_kind(text), "url": text, "title": text, "repeat": None}
        return {"kind": "tts", "text": text, "lang": None, "slow": None}
    if not isinstance(data, dict):
        raise PayloadError("JSON payload must be an object")

    kind = str(data.get("type") or data.get("mode") or "").lower().strip()
    url = (data.get("url") or data.get("link") or "").strip()
    if kind == "stop":
        return {"kind": "stop"}
    if url or kind in ("audio", "video", "link", "url", "media"):
        if not url or not is_link(url):
            raise PayloadError("'url' must be an http(s) link")
        if kind not in ("audio", "video"):
            kind = guess_kind(url)
        return {"kind": kind, "url": url, "title": str(data.get("title") or data.get("text") or url),
                "repeat": data.get("repeat")}
    if kind not in ("", "tts", "text"):
        raise PayloadError(f"Unknown type '{kind}'")
    slow = data.get("slow")
    if isinstance(slow, str):
        slow = slow.lower() in ("1", "true", "on", "yes")
    return {"kind": "tts", "text": data.get("text") or "", "lang": data.get("lang"),
            "slow": None if slow is None else bool(slow),
            "voice": data.get("voice") or data.get("gender"), "speed": data.get("speed"),
            "repeat": data.get("repeat")}


class MqttSubscriber:
    """Owns one paho client; reconfigure() tears it down and connects with new settings."""

    def __init__(self, on_payload, logger):
        self._on_payload = on_payload  # callable(dict) -> str (summary) ; may raise
        self._log = logger
        self._client = None
        self._lock = threading.Lock()
        self._topic = ""
        self._qos = 1
        self.status = {"state": "off", "detail": "MQTT is turned off", "since": None,
                       "last_message": None, "last_error": None, "received": 0, "pending": 0}
        self._jobs: "queue.Queue[tuple[str, str, dict]]" = queue.Queue()
        threading.Thread(target=self._worker, daemon=True, name="mqtt-worker").start()

    def _set(self, state, detail):
        self.status.update(state=state, detail=detail,
                           since=datetime.now().isoformat(timespec="seconds"))

    def reconfigure(self, s):
        with self._lock:
            self._stop_locked()
            if not s["mqtt_enabled"]:
                self._set("off", "MQTT is turned off")
                return
            if not s["mqtt_host"] or not s["mqtt_topic"]:
                self._set("error", "Broker host and topic are required")
                return
            self._topic, self._qos = s["mqtt_topic"], max(0, min(2, s["mqtt_qos"]))
            c = mqtt.Client(CallbackAPIVersion.VERSION2,
                            client_id=s["mqtt_client_id"] or f"appmsn-{uuid.uuid4().hex[:8]}")
            if s["mqtt_username"]:
                c.username_pw_set(s["mqtt_username"], s["mqtt_password"] or None)
            if s["mqtt_tls"]:
                c.tls_set(ca_certs=s["mqtt_ca_file"] or None,
                          cert_reqs=ssl.CERT_NONE if s["mqtt_tls_insecure"] else ssl.CERT_REQUIRED)
                if s["mqtt_tls_insecure"]:
                    c.tls_insecure_set(True)
            c.reconnect_delay_set(1, 60)
            c.on_connect = self._on_connect
            c.on_disconnect = self._on_disconnect
            c.on_connect_fail = self._on_connect_fail
            c.on_message = self._on_message
            self._client = c
            scheme = "mqtts" if s["mqtt_tls"] else "mqtt"
            self._set("connecting", f"Connecting to {scheme}://{s['mqtt_host']}:{s['mqtt_port']}")
            try:
                c.connect_async(s["mqtt_host"], s["mqtt_port"], keepalive=60)
                c.loop_start()
            except Exception as exc:  # bad host string, TLS setup errors
                self._set("error", f"Connect failed: {exc}")
                self._log.warning("MQTT connect failed: %s", exc)

    def stop(self):
        with self._lock:
            self._stop_locked()

    def _stop_locked(self):
        if self._client is not None:
            try:
                self._client.disconnect()
                self._client.loop_stop()
            except Exception:
                pass
            self._client = None

    # ----- paho callbacks (run on paho's network thread) -----
    def _on_connect(self, client, _userdata, _flags, reason_code, _props):
        if reason_code.is_failure:
            self._set("error", f"Broker refused connection: {reason_code}")
            return
        client.subscribe(self._topic, qos=self._qos)
        self._set("connected", f"Subscribed to '{self._topic}' (QoS {self._qos})")
        self._log.info("MQTT connected, subscribed to %s", self._topic)

    def _on_connect_fail(self, _client, _userdata):
        # paho swallows the exception; it is usually DNS, refused port, or a TLS certificate problem
        self._set("error", "Cannot connect (check host, port, TLS/certificate); retrying…")

    def _on_disconnect(self, _client, _userdata, _flags, reason_code, _props):
        if self._client is not None and self.status["state"] != "off":
            self._set("connecting", f"Disconnected ({reason_code}); retrying…")

    def _on_message(self, _client, _userdata, msg):
        """Runs on paho's network thread: only parse and queue, so the connection stays alive."""
        self.status["received"] += 1
        now = datetime.now().isoformat(timespec="seconds")
        try:
            p = parse_payload(msg.payload)
        except PayloadError as exc:
            self._record_error(now, msg.topic, exc)
            return
        if p["kind"] == "stop":                 # act at once and drop what is still waiting
            while True:
                try:
                    self._jobs.get_nowait()
                    self._jobs.task_done()
                except queue.Empty:
                    break
            self._run(now, msg.topic, p)
        else:
            self._jobs.put((now, msg.topic, p))
        self.status["pending"] = self._jobs.qsize()

    def _worker(self):
        while True:
            now, topic, p = self._jobs.get()
            try:
                self._run(now, topic, p)
            finally:
                self.status["pending"] = self._jobs.qsize()
                self._jobs.task_done()

    def _run(self, now, topic, p):
        try:
            summary = self._on_payload(p)
            self.status["last_message"] = f"{now} [{topic}] {summary}"
        except Exception as exc:  # TTS failure, bad link, etc. Never kill the worker.
            self._record_error(now, topic, exc)

    def _record_error(self, now, topic, exc):
        self.status["last_error"] = f"{now} [{topic}] {exc}"
        self._log.warning("MQTT message on %s rejected: %s", topic, exc)
