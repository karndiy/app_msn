"""The MQTT subscriber reconnects by itself, says why each attempt failed and raises alerts."""
import socket
import ssl
import threading
import time

import app as appmod
from mqtt_sub import MqttSubscriber, describe_error


class Log:
    def info(self, *a): pass
    def warning(self, *a): pass


class FakeBroker:
    """Just enough MQTT 3.1.1 for paho: CONNACK, SUBACK, PINGRESP. kick() drops every client."""

    def __init__(self, connack_rc=0):
        self.rc = connack_rc
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen()
        self.port = self.srv.getsockname()[1]
        self.clients, self.connects = [], 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            self.clients.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _read_packet(conn):
        head = conn.recv(1)
        if not head:
            raise ConnectionError
        mult, length = 1, 0
        while True:
            b = conn.recv(1)[0]
            length += (b & 0x7F) * mult
            mult *= 128
            if not b & 0x80:
                break
        body = b""
        while len(body) < length:
            body += conn.recv(length - len(body))
        return head[0] >> 4, body

    def _serve(self, conn):
        try:
            while True:
                kind, body = self._read_packet(conn)
                if kind == 1:                                   # CONNECT
                    self.connects += 1
                    conn.sendall(bytes([0x20, 2, 0, self.rc]))
                    if self.rc:
                        conn.close()
                        return
                elif kind == 8:                                 # SUBSCRIBE -> SUBACK
                    conn.sendall(bytes([0x90, 3]) + body[:2] + b"\x01")
                elif kind == 12:                                # PINGREQ
                    conn.sendall(bytes([0xD0, 0]))
                elif kind == 14:                                # DISCONNECT
                    return
        except (OSError, ConnectionError, IndexError):
            pass

    def kick(self):
        for c in self.clients:
            try:
                c.shutdown(socket.SHUT_RDWR)
                c.close()
            except OSError:
                pass
        self.clients.clear()

    def close(self):
        self.kick()
        try:
            self.srv.shutdown(socket.SHUT_RDWR)   # wakes accept(); close() alone keeps the port listening
        except OSError:
            pass
        self.srv.close()


def settings(port, **kw):
    s = {"mqtt_enabled": True, "mqtt_host": "127.0.0.1", "mqtt_port": port, "mqtt_tls": False,
         "mqtt_tls_insecure": False, "mqtt_ca_file": "", "mqtt_username": "u", "mqtt_password": "p",
         "mqtt_topic": "appmsn/speak", "mqtt_qos": 1, "mqtt_client_id": "",
         "mqtt_reconnect_period": 200, "mqtt_auto_reconnect": True,
         "mqtt_connect_timeout": 5, "mqtt_keepalive": 60}
    s.update(kw)
    return s


def wait_for(cond, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_describe_error_names_the_cause():
    assert "refused" in describe_error(ConnectionRefusedError(), "h", 1)
    assert "not found" in describe_error(socket.gaierror(), "h", 1)
    assert "timed out" in describe_error(TimeoutError(), "h", 1)
    err = ssl.SSLCertVerificationError("x")
    err.verify_message = "self-signed certificate in certificate chain"
    assert "CA file" in describe_error(err, "h", 1) and "self-signed" in describe_error(err, "h", 1)


def test_refused_port_keeps_retrying_with_the_reason():
    sub = MqttSubscriber(lambda p: "ok", Log())
    try:                                                       # long wait: only reconnect_now() retries
        sub.reconfigure(settings(free_port(), mqtt_reconnect_period=30000))
        assert wait_for(lambda: sub.status["state"] == "error")
        assert "Connection refused" in sub.status["detail"] and "Retrying in 30 s" in sub.status["detail"]
        assert sub.status["next_retry"] and sub.status["attempts"] == 1
        sub.reconnect_now()                                    # skips the 30 s wait
        assert wait_for(lambda: sub.status["attempts"] == 2)
    finally:
        sub.stop()


def test_reconnects_after_the_link_drops():
    broker = FakeBroker()
    sub = MqttSubscriber(lambda p: "ok", Log())
    try:
        sub.reconfigure(settings(broker.port))
        assert wait_for(lambda: sub.status["state"] == "connected")
        broker.kick()                                          # broker restart / network blip
        assert wait_for(lambda: broker.connects == 2 and sub.status["state"] == "connected")
        assert sub.status["last_connected"] and sub.status["next_retry"] is None
    finally:
        sub.stop()
        broker.close()


def test_broker_comes_back_after_being_down():
    port = free_port()
    sub = MqttSubscriber(lambda p: "ok", Log())
    broker = None
    try:
        sub.reconfigure(settings(port))
        assert wait_for(lambda: "refused" in sub.status["detail"])
        broker = FakeBroker.__new__(FakeBroker)                # start a broker on that same port
        broker.rc, broker.clients, broker.connects = 0, [], 0
        broker.srv = socket.socket()
        broker.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        broker.srv.bind(("127.0.0.1", port))
        broker.srv.listen()
        broker.port = port
        threading.Thread(target=broker._accept, daemon=True).start()
        assert wait_for(lambda: sub.status["state"] == "connected")
    finally:
        sub.stop()
        if broker:
            broker.close()


def test_bad_login_is_reported():
    broker = FakeBroker(connack_rc=5)                          # 5 = not authorised
    sub = MqttSubscriber(lambda p: "ok", Log())
    try:
        sub.reconfigure(settings(broker.port, mqtt_reconnect_period=30000))
        assert wait_for(lambda: sub.status["state"] == "error")
        assert "refused the login" in sub.status["detail"]
    finally:
        sub.stop()
        broker.close()


def test_missing_ca_file_is_reported_without_retrying():
    sub = MqttSubscriber(lambda p: "ok", Log())
    sub.reconfigure(settings(free_port(), mqtt_tls=True, mqtt_ca_file="/nonexistent/ca.crt"))
    assert sub.status["state"] == "error" and "CA file" in sub.status["detail"]
    assert sub.status["attempts"] == 0
    sub.stop()


def test_stop_ends_the_connection_thread():
    broker = FakeBroker()
    sub = MqttSubscriber(lambda p: "ok", Log())
    sub.reconfigure(settings(broker.port))
    assert wait_for(lambda: sub.status["state"] == "connected")
    sub.reconfigure(settings(broker.port, mqtt_enabled=False))
    assert wait_for(lambda: not any(t.name == "mqtt-conn" and t.is_alive() for t in threading.enumerate()))
    assert sub.status["state"] == "off" and broker.connects == 1
    broker.close()


def test_reconnect_period_is_a_fixed_wait():
    sub = MqttSubscriber(lambda p: "ok", Log())
    try:
        sub.reconfigure(settings(free_port(), mqtt_reconnect_period=150))
        assert wait_for(lambda: sub.status["attempts"] >= 3)
        assert "Retrying in 0.15 s" in sub.status["detail"]
    finally:
        sub.stop()


def test_auto_reconnect_off_waits_for_the_button():
    sub = MqttSubscriber(lambda p: "ok", Log())
    try:
        sub.reconfigure(settings(free_port(), mqtt_auto_reconnect=False, mqtt_reconnect_period=100))
        assert wait_for(lambda: sub.status["state"] == "error")
        assert "Auto reconnect is off" in sub.status["detail"] and sub.status["next_retry"] is None
        time.sleep(0.5)
        assert sub.status["attempts"] == 1                     # no retry by itself
        sub.reconnect_now()
        assert wait_for(lambda: sub.status["attempts"] == 2)
    finally:
        sub.stop()


def test_connect_timeout_and_keepalive_reach_paho():
    sub = MqttSubscriber(lambda p: "ok", Log())
    broker = FakeBroker()
    try:
        sub.reconfigure(settings(broker.port, mqtt_connect_timeout=7, mqtt_keepalive=25))
        assert wait_for(lambda: sub.status["state"] == "connected")
        assert sub._client.connect_timeout == 7 and sub._client.keepalive == 25
    finally:
        sub.stop()
        broker.close()


def test_one_down_alert_per_outage_then_up():
    events = []
    broker = FakeBroker()
    sub = MqttSubscriber(lambda p: "ok", Log(), on_event=lambda e, d: events.append((e, d)))
    try:
        sub.reconfigure(settings(broker.port))
        assert wait_for(lambda: sub.status["state"] == "connected")
        assert events == []                                     # no alert for a normal start
        port = broker.port
        broker.close()                                          # broker goes away for a while
        assert wait_for(lambda: sub.status["attempts"] >= 4)    # several failed retries…
        sub._jobs.join()
        assert [e for e, _d in events] == ["down"]              # …but only one alert
        assert "refused" in events[0][1] or "lost" in events[0][1]
        broker = FakeBroker.__new__(FakeBroker)                 # broker back on the same port
        broker.rc, broker.clients, broker.connects = 0, [], 0
        broker.srv = socket.socket()
        broker.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        broker.srv.bind(("127.0.0.1", port))
        broker.srv.listen()
        broker.port = port
        threading.Thread(target=broker._accept, daemon=True).start()
        assert wait_for(lambda: sub.status["state"] == "connected")
        sub._jobs.join()
        assert [e for e, _d in events] == ["down", "up"]
    finally:
        sub.stop()
        broker.close()


def test_disconnect_alert_is_a_noti_in_history(app):
    with app.app_context():
        appmod.save_settings({"mqtt_alert": True, "mqtt_host": "broker.test"})
    appmod.handle_mqtt_event("down", "Connection refused")
    appmod.handle_mqtt_event("up", "Subscribed")
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        rows = db.execute("SELECT category, level, source, text FROM speeches ORDER BY id").fetchall()
    assert [(r[0], r[1], r[2]) for r in rows] == [("noti", "warning", "mqtt"), ("noti", "info", "mqtt")]
    assert "MQTT" in rows[0][3]


def test_disconnect_alert_can_be_turned_off(app):
    with app.app_context():
        appmod.save_settings({"mqtt_alert": False})
    assert "alert off" in appmod.handle_mqtt_event("down", "x")
    with appmod.sqlite3.connect(appmod.DB_PATH) as db:
        assert db.execute("SELECT COUNT(*) FROM speeches").fetchone()[0] == 0


def _settings_form(**kw):
    f = {"default_lang": "th", "theme": "dark", "chime": "none", "speech_speed": "100",
         "mqtt_port": "8883", "mqtt_qos": "1", "mqtt_topic": "appmsn/speak",
         "mqtt_connect_timeout": "15", "mqtt_keepalive": "30", "mqtt_auto_reconnect": "on",
         "mqtt_reconnect_period": "2500", "mqtt_alert": "on"}
    f.update(kw)
    return f


def test_settings_save_advanced_mqtt(client, monkeypatch):
    monkeypatch.setattr(appmod.mqtt_client, "reconfigure", lambda s: None)
    client.post("/settings", data=_settings_form())
    with appmod.app.app_context():
        s = appmod.get_settings()
        assert (s["mqtt_connect_timeout"], s["mqtt_keepalive"], s["mqtt_auto_reconnect"],
                s["mqtt_reconnect_period"], s["mqtt_alert"]) == (15, 30, True, 2500, True)
    form = _settings_form(mqtt_reconnect_period="10")
    del form["mqtt_auto_reconnect"]
    r = client.post("/settings", data=form, follow_redirects=True)
    assert "Reconnect period" in r.get_data(as_text=True)
    with appmod.app.app_context():
        s = appmod.get_settings()
        assert s["mqtt_reconnect_period"] == 2500 and s["mqtt_auto_reconnect"]   # bad form not saved
    client.post("/settings", data={**form, "mqtt_reconnect_period": "4000"})
    with appmod.app.app_context():
        assert appmod.get_settings()["mqtt_auto_reconnect"] is False


def test_reconnect_button(client, monkeypatch):
    called = []
    monkeypatch.setattr(appmod.mqtt_client, "reconnect_now", lambda: called.append(1))
    monkeypatch.setitem(appmod.mqtt_client.status, "state", "error")
    r = client.post("/settings/mqtt/reconnect")
    assert r.status_code == 200 and called == [1]
    monkeypatch.setitem(appmod.mqtt_client.status, "state", "off")
    assert client.post("/settings/mqtt/reconnect").status_code == 400


def test_sidebar_shows_mqtt_status_when_enabled(app, client, monkeypatch):
    monkeypatch.setattr(appmod.mqtt_client, "reconfigure", lambda s: None)
    assert 'id="mqttSide"' not in client.get("/").get_data(as_text=True)     # MQTT off: no panel
    with app.app_context():
        appmod.save_settings({"mqtt_enabled": True, "mqtt_host": "broker.example.com", "mqtt_port": 58883,
                              "mqtt_topic": "appmsn/speak", "mqtt_password": "test-secret-pw"})
    monkeypatch.setitem(appmod.mqtt_client.status, "state", "error")
    monkeypatch.setitem(appmod.mqtt_client.status, "detail", "Connection refused by broker.example.com:58883")
    page = client.get("/").get_data(as_text=True)
    assert 'id="mqttSide"' in page and "mqtts://broker.example.com:58883" in page
    assert "appmsn/speak" in page and "Connection refused" in page and "test-secret-pw" not in page
    u = app.test_client()                                                    # normal users see it too
    from tests.conftest import login
    login(u, "user")
    d = u.get("/api/mqtt/brief").get_json()
    assert d["state"] == "error" and d["topic"] == "appmsn/speak" and "test-secret-pw" not in str(d)
