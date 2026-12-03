#!/usr/bin/env python3
"""Demo MQTT sender for appmsn: publish text/links that appmsn.local will speak or play.

Runs on the broker machine (172.22.1.109) or any host that can reach it.
appmsn.local subscribes to the same broker/topic and plays every message.

Install:   pip install paho-mqtt==2.1.0
Examples:
  python3 mqtt_speak_sender.py "สวัสดีครับ"                       # speak (default language)
  python3 mqtt_speak_sender.py "Hello from 109" --lang en --slow
  python3 mqtt_speak_sender.py --url https://host/song.mp3        # play audio/video link
  python3 mqtt_speak_sender.py --url http://nas.local/bell.mp3 --title Bell --repeat 2
  python3 mqtt_speak_sender.py "Server is down" --noti --title NAS --level critical   # alert
  python3 mqtt_speak_sender.py "ถึงแล้วครับ" --sms-from 0812345678 --name Somchai      # read an SMS aloud
  python3 mqtt_speak_sender.py --stop                             # stop playback, clear queue
  python3 mqtt_speak_sender.py --demo                             # send a few demo messages
  python3 mqtt_speak_sender.py -i                                 # interactive: type lines to speak
  python3 mqtt_speak_sender.py "ทดสอบ" --reply                     # wait for appmsn's reply and print it
  python3 mqtt_speak_sender.py --watch                            # print replies and online status

Connection settings (flags override env vars):
  MQTT_HOST (172.22.1.109)  MQTT_PORT (1883)  MQTT_USER  MQTT_PASSWORD  MQTT_TOPIC (appmsn/speak)
  MQTT_TLS=1 for MQTTS (port 8883); MQTT_CA_FILE for a private CA; MQTT_INSECURE=1 skips cert checks.
"""
import argparse
import json
import os
import ssl
import sys
import time
import uuid

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion

DEMO = [
    {"text": "สวัสดีครับ นี่คือข้อความทดสอบจากเครื่อง 172.22.1.109", "lang": "th"},
    {"text": "Hello! This is a demo message sent over MQTT.", "lang": "en"},
    {"text": "ทดสอบพูดช้า", "lang": "th", "slow": True},
]


def env_bool(name):
    return os.environ.get(name, "").lower() in ("1", "true", "yes", "on")


def parse_args():
    p = argparse.ArgumentParser(description="Send speak/play commands to appmsn over MQTT")
    p.add_argument("text", nargs="*", help="text to speak")
    p.add_argument("--host", default=os.environ.get("MQTT_HOST", "172.22.1.109"))
    p.add_argument("--port", type=int, default=None, help="default 1883, or 8883 with --tls")
    p.add_argument("-u", "--username", default=os.environ.get("MQTT_USER"))
    p.add_argument("-P", "--password", default=os.environ.get("MQTT_PASSWORD"))
    p.add_argument("-t", "--topic", default=os.environ.get("MQTT_TOPIC", "appmsn/speak"))
    p.add_argument("-q", "--qos", type=int, default=1, choices=(0, 1, 2))
    p.add_argument("--tls", action="store_true", default=env_bool("MQTT_TLS"))
    p.add_argument("--ca-file", default=os.environ.get("MQTT_CA_FILE"))
    p.add_argument("--insecure", action="store_true", default=env_bool("MQTT_INSECURE"))
    p.add_argument("-l", "--lang", help="language code, e.g. th, en, ja (default: appmsn setting)")
    p.add_argument("--slow", action="store_true", help="speak slowly")
    p.add_argument("-r", "--repeat", type=int, choices=range(1, 6), metavar="1-5",
                   help="how many times appmsn plays it (text or --url)")
    p.add_argument("--title", help="name for a --url link, or the title of a --noti alert")
    p.add_argument("--noti", action="store_true", help="send the text as an alert (sound first, highlighted)")
    p.add_argument("--level", choices=("info", "warning", "critical"), help="alert level (with --noti)")
    p.add_argument("--sound", help="alert sound: dingdong | bell | beep | alarm | none (with --noti)")
    p.add_argument("--sms-from", metavar="NUMBER", help="send the text as an SMS from this phone number")
    p.add_argument("--name", help="SMS sender name (with --sms-from)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--url", help="audio/video link for appmsn to play")
    g.add_argument("--stop", action="store_true", help="stop playback and clear the queue")
    g.add_argument("--demo", action="store_true", help="send a few demo messages")
    g.add_argument("-i", "--interactive", action="store_true", help="type lines to speak")
    g.add_argument("--watch", action="store_true", help="print appmsn's replies and online status (Ctrl+C stops)")
    p.add_argument("--reply", action="store_true",
                   help="ask appmsn for a reply (on <topic>/reply) and wait up to 30 s for it")
    a = p.parse_args()
    if a.port is None:
        a.port = int(os.environ.get("MQTT_PORT", 8883 if a.tls else 1883))
    if not (a.text or a.url or a.stop or a.demo or a.interactive or a.watch):
        p.error("give text to speak, or --url / --stop / --demo / -i / --watch")
    return a


def connect(a):
    c = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=f"appmsn-sender-{uuid.uuid4().hex[:8]}")
    if a.username:
        c.username_pw_set(a.username, a.password)
    if a.tls:
        c.tls_set(ca_certs=a.ca_file, cert_reqs=ssl.CERT_NONE if a.insecure else ssl.CERT_REQUIRED)
        if a.insecure:
            c.tls_insecure_set(True)
    result = {}
    c.on_connect = lambda _c, _u, _f, rc, _p: result.setdefault("rc", rc)
    try:
        c.connect(a.host, a.port, keepalive=30)
    except Exception as exc:
        sys.exit(f"Cannot reach broker {a.host}:{a.port}: {exc}")
    c.loop_start()
    deadline = time.time() + 10
    while "rc" not in result and time.time() < deadline:
        time.sleep(0.05)
    rc = result.get("rc")
    if rc is None or rc.is_failure:
        c.loop_stop()
        sys.exit(f"Broker refused connection: {rc or 'timeout'} (check username/password)")
    print(f"Connected to mqtt{'s' if a.tls else ''}://{a.host}:{a.port}, topic '{a.topic}'")
    return c


REPLIES = {}


def listen(c, a):
    """Subscribe to <topic>/reply and <topic>/status; print what arrives."""
    base = a.topic[:-2] if a.topic.endswith("/#") else a.topic

    def on_message(_c, _u, msg):
        text = msg.payload.decode("utf-8", "replace")
        print(f"<- {msg.topic}: {text}")
        try:
            data = json.loads(text)
        except ValueError:
            return
        if isinstance(data, dict) and data.get("id"):
            REPLIES[data["id"]] = data
    c.on_message = on_message
    c.subscribe([(f"{base}/reply", 1), (f"{base}/status", 1)])
    time.sleep(0.5)


def publish(c, a, payload):
    if a.reply:
        payload = {**payload, "id": uuid.uuid4().hex[:8], "reply": True}
    body = json.dumps(payload, ensure_ascii=False)
    info = c.publish(a.topic, body.encode("utf-8"), qos=a.qos)
    info.wait_for_publish(timeout=10)
    ok = info.is_published() and info.rc == mqtt.MQTT_ERR_SUCCESS
    print(f"{'sent' if ok else 'FAILED'}: {body}")
    if ok and a.reply:
        deadline = time.time() + 30
        while payload["id"] not in REPLIES and time.time() < deadline:
            time.sleep(0.1)
        r = REPLIES.get(payload["id"])
        if r is None:
            print("no reply within 30 s (is appmsn connected? see <topic>/status)")
            return False
        return bool(r.get("ok"))
    return ok


def tts(a, text):
    """A text, alert (--noti) or SMS (--sms-from) message in the standard format."""
    msg = {"type": "text", "text": text}
    if a.noti:
        msg["type"] = "noti"
        for key in ("title", "level", "sound"):
            if getattr(a, key):
                msg[key] = getattr(a, key)
    elif a.sms_from or a.name:
        msg["type"] = "sms"
        if a.sms_from:
            msg["from"] = a.sms_from
        if a.name:
            msg["name"] = a.name
    if a.lang:
        msg["lang"] = a.lang
    if a.slow:
        msg["slow"] = True
    if a.repeat:
        msg["repeat"] = a.repeat
    return msg


def link(a):
    msg = {"type": "link", "url": a.url}
    if a.title:
        msg["title"] = a.title
    if a.repeat:
        msg["repeat"] = a.repeat
    return msg


def main():
    a = parse_args()
    c = connect(a)
    ok = True
    if a.reply or a.watch:
        listen(c, a)
    try:
        if a.watch:
            print("Watching replies and status (Ctrl+C stops) …")
            while True:
                time.sleep(1)
        elif a.stop:
            ok = publish(c, a, {"type": "stop"})
        elif a.url:
            ok = publish(c, a, link(a))
        elif a.demo:
            for m in DEMO:
                ok &= publish(c, a, m)
                time.sleep(1)
        elif a.interactive:
            print("Type a line and press Enter to speak it (Ctrl+D to quit).")
            for line in sys.stdin:
                if line.strip():
                    ok &= publish(c, a, tts(a, line.strip()))
        else:
            ok = publish(c, a, tts(a, " ".join(a.text)))
    except KeyboardInterrupt:
        pass
    finally:
        c.disconnect()
        c.loop_stop()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
