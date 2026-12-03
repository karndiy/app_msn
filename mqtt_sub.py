"""MQTT / MQTTS subscriber: turns incoming messages into speech or media playback.

Topics (with the topic set in Settings, e.g. appmsn/speak):
  appmsn/speak                    any payload below
  appmsn/speak/text | link | noti | sms | stop
                                  the type comes from the topic, so a plain payload is enough:
                                  "Server down" on appmsn/speak/noti is an alert
  appmsn/speak/reply              the app publishes replies here (see below)
  appmsn/speak/status             the app publishes {"online": true|false} here (retained)

Payloads:
  plain text            สวัสดี                              -> speak it (default language)
  plain link            https://host/song.mp3               -> play it (audio/video by extension)
  JSON                  the standard message format, the same as POST /api/message:
                        {"type": "text" | "link" | "noti" | "sms" | "stop", ...}
                        see messages.py (and the API Keys page) for the fields of each type

Replies: add "id" (your reference, returned unchanged) and "reply": true to a JSON payload, and the
app publishes the result to <topic>/reply; or give "reply_to": "your/topic". With "Reply to every
message" on in Settings, every message gets a reply. A reply looks like
  {"id": "abc", "ok": true, "status": "queued", "type": "noti", "message_id": 42, "error": null,
   "topic": "appmsn/speak/noti", "time": "2026-12-03T14:00:00", "client": "appmsn-1a2b3c4d"}
status: queued (will play on the speaker), saved (in History, not played: speaker off or quiet
hours), stopped (type stop), error (see "error").

Messages are handled one at a time on a worker thread, in the order they arrive, so a slow
download or speech service never blocks the MQTT connection. "stop" is handled at once and
also drops messages still waiting.
"""
import errno
import json
import queue
import socket
import ssl
import threading
import uuid
from datetime import datetime, timedelta

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

from messages import PayloadError, guess_kind, is_link, normalize  # noqa: F401 (re-exported)


TYPE_TOPICS = ("text", "link", "noti", "sms", "stop")    # <topic>/<type>
REPLY_SUFFIX, STATUS_SUFFIX = "reply", "status"         # published by the app, never processed
MAX_ID = 100
KIND_TYPES = {"tts": "text", "audio": "link", "video": "link"}   # internal kind -> standard type


def base_topic(topic):
    """The subscribed topic without a trailing /#, or None if it still has wildcards
    (then there are no type, reply or status subtopics)."""
    t = topic[:-2] if topic.endswith("/#") else topic
    return None if ("+" in t or "#" in t or not t) else t


def topic_type(topic, base):
    """'appmsn/speak/noti' -> 'noti'; the base topic itself -> None. Raises PayloadError for
    other subtopics."""
    if base is None or topic == base:
        return None
    sub = topic[len(base) + 1:] if topic.startswith(base + "/") else ""
    if sub in TYPE_TOPICS:
        return sub
    raise PayloadError(f"Unknown topic '{topic}'. Use {base} or {base}/" + " | ".join(TYPE_TOPICS))


def reply_target(data, base, reply_all=False):
    """Where to publish the reply for a JSON payload (dict) or None. "reply_to" may not be one of
    the topics the app listens on (that would loop)."""
    data = data if isinstance(data, dict) else {}
    to = data.get("reply_to")
    if isinstance(to, str) and to.strip():
        to = to.strip()
        mine = base is not None and (to == base or (to.startswith(base + "/") and to != f"{base}/{REPLY_SUFFIX}"))
        if "+" in to or "#" in to or len(to) > 200 or mine:
            return None
        return to
    if (data.get("reply") is True or reply_all) and base is not None:
        return f"{base}/{REPLY_SUFFIX}"
    return None


def parse_payload(raw: bytes, default_type=None) -> dict:
    """Bytes from MQTT -> a message in the standard shape (see messages.py). Raises PayloadError.
    Plain text is spoken; a plain http(s) link is played; JSON uses the standard format.
    default_type (from the topic, e.g. "noti") is used when the payload does not say its type."""
    return parse_message(raw, default_type)[0]


def parse_message(raw: bytes, default_type=None):
    """Like parse_payload, but returns (message, the JSON object or None) so the caller can read
    "id" / "reply" / "reply_to". On PayloadError, exc.data holds the JSON object if there was one."""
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
    obj = data if isinstance(data, dict) else None
    if data is None:
        if default_type == "link" or (default_type is None and is_link(text)):
            data = {"url": text}
        else:
            data = {"text": text}
    if default_type and isinstance(data, dict) and not (data.get("type") or data.get("mode")):
        data = {**data, "type": default_type}
    try:
        return normalize(data), obj
    except PayloadError as exc:
        exc.data = obj
        raise


# Defaults for the "Advanced" MQTT settings (same names and units as MQTTX)
CONNECT_TIMEOUT = 10             # s: give up on one attempt after this
KEEPALIVE = 60                   # s: a dead link is noticed within about 1.5 × this (0 = off)
RECONNECT_PERIOD_MS = 4000       # ms: wait between reconnect attempts


def describe_error(exc, host, port):
    """A connect exception -> one line that says what to fix."""
    where = f"{host}:{port}"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return (f"TLS certificate not trusted ({exc.verify_message or exc}): set the broker's CA file, "
                "or turn on 'skip certificate check'")
    if isinstance(exc, ssl.SSLError):
        return f"TLS handshake with {where} failed: {exc.reason or exc}"
    if isinstance(exc, ConnectionRefusedError):
        return (f"Connection refused by {where}: the broker is not running on that port, "
                "or it blocks this device")
    if isinstance(exc, socket.gaierror):
        return f"Host not found: {host}"
    if isinstance(exc, TimeoutError):
        return f"No answer from {where} (timed out): check the address, port and firewall"
    if isinstance(exc, OSError) and exc.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH):
        return f"Network unreachable to {where}: check this device's network connection"
    return f"Cannot connect to {where}: {exc}"


class MqttSubscriber:
    """Owns one paho client and keeps it connected.

    A connection thread connects, runs paho's loop until the link drops, then waits
    "mqtt_reconnect_period" ms and connects again, as long as "mqtt_auto_reconnect" is on (when
    it is off, it waits for reconnect_now()). Unlike paho's own retry loop this keeps the real
    reason for every failure in status["detail"].
    reconfigure() replaces the client with new settings; reconnect_now() skips the wait.

    on_event(event, detail) is told once per outage: "down" at the first failed attempt, then
    "up" when it is connected again. It runs on the message worker, like on_payload.
    """

    def __init__(self, on_payload, logger, on_event=None):
        self._on_payload = on_payload  # callable(dict) -> str (summary) ; may raise
        self._on_event = on_event      # callable("down" | "up", detail) -> str ; may raise
        self._outage = False           # a "down" event was sent and no "up" yet
        self._period, self._auto, self._keepalive = RECONNECT_PERIOD_MS / 1000, True, KEEPALIVE
        self._log = logger
        self._client = None
        self._lock = threading.Lock()
        self._gen = 0                  # bumped on every reconfigure/stop; old threads see it and quit
        self._wake = threading.Event()
        self._topic = ""
        self._base = None              # topic without wildcards: <base>/<type>, /reply, /status
        self._qos = 1
        self._reply_all = False
        self._status_on = True
        self._client_id = ""
        self._refused = None           # CONNACK failure reason from the last attempt
        self._drop = None              # disconnect reason of the last connection
        self.status = {"state": "off", "detail": "MQTT is turned off", "since": None,
                       "last_message": None, "last_error": None, "received": 0, "pending": 0,
                       "attempts": 0, "next_retry": None, "last_connected": None}
        self._jobs: "queue.Queue[tuple[str, str, dict]]" = queue.Queue()
        threading.Thread(target=self._worker, daemon=True, name="mqtt-worker").start()

    def _set(self, state, detail):
        self.status.update(state=state, detail=detail,
                           since=datetime.now().isoformat(timespec="seconds"))

    def reconfigure(self, s):
        with self._lock:
            self._stop_locked()
            self.status.update(attempts=0, next_retry=None)
            self._outage = False
            if not s["mqtt_enabled"]:
                self._set("off", "MQTT is turned off")
                return
            if not s["mqtt_host"] or not s["mqtt_topic"]:
                self._set("error", "Broker host and topic are required")
                return
            self._topic, self._qos = s["mqtt_topic"], max(0, min(2, s["mqtt_qos"]))
            self._base = base_topic(self._topic)
            self._reply_all = s.get("mqtt_reply_all", False)
            self._status_on = s.get("mqtt_status", True) and self._base is not None
            self._period = max(0.05, s.get("mqtt_reconnect_period", RECONNECT_PERIOD_MS) / 1000)
            self._auto = s.get("mqtt_auto_reconnect", True)
            self._keepalive = s.get("mqtt_keepalive", KEEPALIVE)
            self._client_id = s["mqtt_client_id"] or f"appmsn-{uuid.uuid4().hex[:8]}"
            c = mqtt.Client(CallbackAPIVersion.VERSION2, reconnect_on_failure=False, client_id=self._client_id)
            if self._status_on:            # the broker publishes this if the Pi drops off the network
                c.will_set(self.status_topic, self._status_json(False), qos=1, retain=True)
            if s["mqtt_username"]:
                c.username_pw_set(s["mqtt_username"], s["mqtt_password"] or None)
            if s["mqtt_tls"]:
                try:
                    c.tls_set(ca_certs=s["mqtt_ca_file"] or None,
                              cert_reqs=ssl.CERT_NONE if s["mqtt_tls_insecure"] else ssl.CERT_REQUIRED)
                except Exception as exc:  # CA file missing or not a certificate: retrying won't help
                    self._set("error", f"TLS setup failed (check the CA file): {exc}")
                    self._log.warning("MQTT TLS setup failed: %s", exc)
                    return
                if s["mqtt_tls_insecure"]:
                    c.tls_insecure_set(True)
            c.connect_timeout = s.get("mqtt_connect_timeout", CONNECT_TIMEOUT)
            c.on_connect = self._on_connect
            c.on_disconnect = self._on_disconnect
            c.on_message = self._on_message
            self._client = c
            self._wake = threading.Event()
            url = f"{'mqtts' if s['mqtt_tls'] else 'mqtt'}://{s['mqtt_host']}:{s['mqtt_port']}"
            threading.Thread(target=self._keep_connected, name="mqtt-conn", daemon=True,
                             args=(c, s["mqtt_host"], s["mqtt_port"], url, self._gen, self._wake)).start()

    @property
    def status_topic(self):
        return f"{self._base}/{STATUS_SUFFIX}" if self._base else None

    def _status_json(self, online):
        return json.dumps({"online": online, "client": self._client_id,
                           "time": datetime.now().isoformat(timespec="seconds")})

    def topics(self):
        """What the app listens on and publishes to, for the Settings / API Keys pages."""
        b = self._base
        return {"listen": [self._topic] + ([f"{b}/{t}" for t in TYPE_TOPICS] if b else []),
                "reply": f"{b}/{REPLY_SUFFIX}" if b else None,
                "status": self.status_topic if self._status_on else None}

    def reconnect_now(self):
        """Skip the wait before the next attempt (the Reconnect button in Settings)."""
        self._wake.set()

    def stop(self):
        with self._lock:
            self._stop_locked()

    def _stop_locked(self):
        self._gen += 1
        self._wake.set()                   # wake the old connection thread so it can quit
        if self._client is not None:
            try:
                if self._status_on and self._client.is_connected():   # a clean stop: say so
                    self._client.publish(self.status_topic, self._status_json(False), qos=1, retain=True)
                self._client.disconnect()  # makes loop_forever() return
            except Exception:
                pass
            self._client = None

    def _event(self, event, detail):
        if self._on_event is not None:
            self._jobs.put((datetime.now().isoformat(timespec="seconds"), "(connection)",
                            {"kind": "_event", "event": event, "detail": detail}))

    def _keep_connected(self, c, host, port, url, gen, wake):
        period, auto = self._period, self._auto
        while gen == self._gen:
            self.status["attempts"] += 1
            self._set("connecting", f"Connecting to {url} (attempt {self.status['attempts']})")
            self._refused = self._drop = None
            try:
                c.connect(host, port, keepalive=self._keepalive)
            except Exception as exc:
                reason = describe_error(exc, host, port)
            else:
                if gen != self._gen:
                    c.disconnect()
                    break
                c.loop_forever()           # returns when the link drops (no paho auto-retry)
                if gen != self._gen:
                    break
                if self._refused:
                    reason = self._refused
                else:
                    reason = f"Connection lost ({self._drop or 'closed by the broker'})"
            if gen != self._gen:
                break
            self._log.warning("MQTT %s: %s", url, reason)
            if not self._outage:
                self._outage = True
                self._event("down", reason)
            if auto:
                retry_at = datetime.now() + timedelta(seconds=period)
                self.status["next_retry"] = retry_at.isoformat(timespec="seconds")
                self._set("error", f"{reason}. Retrying in {period:g} s")
                wake.wait(period)
            else:
                self._set("error", f"{reason}. Auto reconnect is off: press Reconnect now")
                wake.wait()                # only reconnect_now() / reconfigure() / stop()
            wake.clear()
            self.status["next_retry"] = None

    # ----- paho callbacks (run on the connection thread) -----
    def _on_connect(self, client, _userdata, _flags, reason_code, _props):
        if reason_code.is_failure:
            self._refused = f"Broker refused the login: {reason_code} (check username and password)"
            return
        subs = [(self._topic, self._qos)]
        if self._base:
            subs.append((f"{self._base}/+", self._qos))     # <base>/<type> (and our own reply/status, ignored)
        client.subscribe(subs)
        if self._status_on:
            client.publish(self.status_topic, self._status_json(True), qos=1, retain=True)
        self.status["last_connected"] = datetime.now().isoformat(timespec="seconds")
        self._set("connected", f"Subscribed to '{self._topic}' (QoS {self._qos})")
        self._log.info("MQTT connected, subscribed to %s", self._topic)
        if self._outage:
            self._outage = False
            self._event("up", self.status["detail"])

    def _on_disconnect(self, _client, _userdata, _flags, reason_code, _props):
        self._drop = str(reason_code)

    def _on_message(self, _client, _userdata, msg):
        """Runs on paho's network thread: only parse and queue, so the connection stays alive."""
        if self._base and msg.topic in (f"{self._base}/{REPLY_SUFFIX}", f"{self._base}/{STATUS_SUFFIX}"):
            return                                   # what the app (or another app-msn) published
        self.status["received"] += 1
        now = datetime.now().isoformat(timespec="seconds")
        try:
            p, obj = parse_message(msg.payload, topic_type(msg.topic, self._base))
        except PayloadError as exc:
            self._record_error(now, msg.topic, exc)
            data = getattr(exc, "data", None)
            self._reply(reply_target(data, self._base, self._reply_all), data, msg.topic,
                        {"status": "error", "error": str(exc)})
            return
        p["_reply"] = {"to": reply_target(obj, self._base, self._reply_all),
                       "id": (obj or {}).get("id"), "topic": msg.topic}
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
            if p["kind"] == "_event":
                self._on_event(p["event"], p["detail"])
                return
            result = self._on_payload(p)
            if not isinstance(result, dict):
                result = {"summary": str(result)}
            self.status["last_message"] = f"{now} [{topic}] {result.get('summary', '')}"
            r = p.get("_reply") or {}
            self._reply(r.get("to"), {"id": r.get("id")}, r.get("topic", topic),
                        {"status": result.get("status", "queued"), "message_id": result.get("message_id"),
                         "type": p["kind"]})
        except Exception as exc:  # TTS failure, bad link, etc. Never kill the worker.
            self._record_error(now, topic, exc)
            r = p.get("_reply") or {}
            self._reply(r.get("to"), {"id": r.get("id")}, r.get("topic", topic),
                        {"status": "error", "error": str(exc), "type": p.get("kind")})

    def _reply(self, to, data, topic, result):
        """Publish the outcome of a message to `to` (nothing if None)."""
        if not to or self._client is None:
            return
        mid = (data or {}).get("id")
        body = {"id": str(mid)[:MAX_ID] if mid is not None else None, "ok": result["status"] != "error",
                "status": result["status"], "type": KIND_TYPES.get(result.get("type"), result.get("type")), "message_id": result.get("message_id"),
                "error": result.get("error"), "topic": topic,
                "time": datetime.now().isoformat(timespec="seconds"), "client": self._client_id}
        try:
            self._client.publish(to, json.dumps(body, ensure_ascii=False), qos=self._qos)
        except Exception as exc:
            self._log.warning("MQTT reply to %s failed: %s", to, exc)

    def _record_error(self, now, topic, exc):
        self.status["last_error"] = f"{now} [{topic}] {exc}"
        self._log.warning("MQTT message on %s rejected: %s", topic, exc)
