# app_msn — notes for Claude

Flask text-to-speech dashboard that runs on a Raspberry Pi 3B+ (1 GB RAM) as the systemd service `app-msn`
(waitress, SQLite WAL in `tts.db`). Messages arrive from the web UI, the HTTP API, MQTT/MQTTS, schedules
and Chat AI, are spoken with gTTS/ffplay and kept in History. The README describes the features in full,
and `docs/USER_GUIDE*.md` is the in-app Help.

## Commands
```bash
.venv/bin/python -m pytest -q          # ~190 tests, ~90 s on the Pi; temp DB, no network, no sound
.venv/bin/python app.py                # dev run (FLASK_DEBUG=1 for reload)
sudo bash setup_system.sh              # install deploy/app-msn.service + sudoers + OS-update helper, restart
sudo systemctl restart app-msn         # load new code into the running service
journalctl -u app-msn -f               # service log
```
Always use `.venv/bin/python`. The system python has no pytest or app dependencies.

## Layout
- `app.py`: the whole Flask app. Its main parts:
  - settings (`DEFAULT_SETTINGS`, `SECRET_SETTINGS`), roles and `ADMIN_ENDPOINTS`, and `SOURCES`;
  - the play queue and player thread;
  - the scheduler (`scheduler_tick` → `system_tick`);
  - `handle_mqtt_payload`, which returns `{"summary", "message_id", "status"}`;
  - Chat AI routes and the System page routes.
- `messages.py`: the standard message format (`text` / `link` / `noti` / `sms` / `stop`), shared by MQTT and `/api/message`.
- `mqtt_sub.py`: paho-mqtt 2.x subscriber. It handles:
  - TLS with the private CA, and reconnecting;
  - the subtopics `<base>/text|link|noti|sms|stop`;
  - replies on `<base>/reply`;
  - the retained online/offline status on `<base>/status` (last will).
- `mqtt_speak_sender.py`: CLI for sending messages (`--reply`, `--watch`).
- `chat_ai.py`: Chat AI through Claude (anthropic SDK, lazy-imported to save ~50 MB RAM) or a Local AI OpenAI-compatible server (`requests`).
- `system_tools.py`: CPU/memory/throttling, DB maintenance, backup/restore zips, git update/rollback, jobs, sd_notify.
- `recover.py`: ExecStartPre. It checks the DB, restores the newest backup if the DB is damaged, and undoes an update after 3 failed starts. It must not import `app.py`.
- `i18n.py`: Thai translations (`TH`) and `JS_KEYS` for browser strings. `docs.py` renders the guides.
- `templates/`, `static/app.js`, `static/style.css`: UI (Jinja; `_macros.html`, `base.html` nav).
- `tests/`: pytest. `conftest.py` points `APPMSN_DB`, `APPMSN_AUDIO`, `APPMSN_BACKUPS` and `APPMSN_STATE` at a temp dir and fakes synth and player.

## Rules
- **Every new UI string needs Thai.** Add an entry to `TH` in `i18n.py`, above the `# Strings the browser script needs`
  marker. Strings used from JS also go in `JS_KEYS`. `tests/test_i18n.py` fails otherwise.
- New admin-only routes go in `ADMIN_ENDPOINTS`. New secret settings go in `SECRET_SETTINGS` (shown as "…last4", never echoed).
- Keep memory low: the Pi has ~1 GB RAM, and the service has `MemoryHigh=350M` / `MemoryMax=500M`. Avoid heavy imports at module
  load, and lazy-import optional libraries.
- **Never commit secrets.** The broker password, the real broker IP/host and API keys live only in `tts.db` and `certs/`,
  which git ignores. Use `test-secret-pw` / `broker.example.com` in tests and examples.
- Git: work on a `feature/*` branch and open the PR against `main`. Commit, push or merge only when asked.
  - `gh pr edit` fails (Projects classic deprecation). Use `gh api -X PATCH repos/karndiy/app_msn/pulls/<n> -f base=main`.
- After merging, the running service still runs the old code. Restart it with `sudo systemctl restart app-msn`, or rerun
  `setup_system.sh` if `deploy/` changed.

## Live MQTT broker
SmartTambon MQTTS. Read the host, port, user, topic and CA path from the `settings` table in `tts.db`:
`mqtt_host`, `mqtt_port`, `mqtt_username`, `mqtt_password`, `mqtt_topic` (`appmsn/speak`), `mqtt_ca_file`.
For a live check, publish `{"text": "...", "id": "x", "reply": true}` to `<topic>/text` and watch `<topic>/reply`.
