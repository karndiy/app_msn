# Text to Speech (MVP)

**User guide:** [English](docs/USER_GUIDE.md) · [ภาษาไทย](docs/USER_GUIDE.th.md)

Flask + SQLite + gTTS. Type text, pick a language, get an MP3. History is stored in SQLite (`tts.db`), audio files in `audio/`.

## Run
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py        # http://appmsn.local (waitress; FLASK_DEBUG=1 for dev reload)
```
Run as a boot service + Pi tuning: `sudo bash optimize_pi.sh` (add `--headless` to drop the desktop).
Note: gTTS calls Google's TTS service, so internet access is required.

## Login and roles
- First start: the app asks for the **admin account** (`/setup`). Create it right away.
- **admin** can do everything (Users, API Keys, Settings, phrases, schedules, delete messages).
  **user** can speak, stop, replay, play quick phrases and view History / Schedule / Help.
- Admins manage accounts on the **Users** page; everyone changes their own password under **My account**.
- Passwords are hashed (werkzeug scrypt); sessions last 30 days and end when the password changes.
  10 wrong passwords from one address in 5 minutes blocks login for a while.
- `/api/speak` (API key), `/api/health` and MQTT need no login. `GET /api/speeches` needs a logged-in browser.
```bash
.venv/bin/flask --app app create-user <name> --role admin   # or --role user (default)
.venv/bin/flask --app app set-password <name>               # forgotten password
.venv/bin/flask --app app list-users
```

## Voices (Thai / English, men & women)
Choose them in **Settings → Voice**, with a **Preview** button for each:
- Thai: Google (woman), Microsoft Premwadee (woman), Microsoft Niwat (man)
- English: Google, Microsoft Jenny / Aria / Emma / Sonia (women), Guy / Andrew / Christopher / Ryan (men)

Microsoft voices come from `edge-tts` (online; text is sent to Microsoft). If they can't be reached,
the message is spoken with Google instead. Other languages always use Google.
API and MQTT payloads can override per message: `"voice": "male"` / `"female"` (or `ชาย` / `หญิง`)
or a voice id such as `th-TH-NiwatNeural`.

**Speed:** Settings → Voice → Speed (50–200 %, quick levels Very slow 60 % … Very fast 150 %) applies to
every voice; Preview plays at that speed. Per message: `"speed": 125`. `"slow": true` = 70 % of the speed.
Microsoft voices change speed natively; Google audio is re-timed with ffmpeg (pitch kept).

## Auto-play new messages
Every new message is spoken automatically:
- **Server speaker** (Pi headphone jack / HDMI) via `ffplay`, one message at a time. Disable with `PLAY_ON_SERVER=0`.
- **Browser**: click **Auto-play** once; the page checks for new messages every 2 s and plays them in order.

## Standard message format (MQTT and API)
One JSON format for every system, on the MQTT topic or `POST /api/message` (API key); defined in
`messages.py`, with a builder on the **API Keys** page:
```json
{"type": "text", "text": "สวัสดีครับ", "lang": "th"}
{"type": "link", "url": "http://nas.local/bell.mp3", "title": "Bell", "repeat": 2}
{"type": "noti", "text": "Server is down", "title": "NAS", "level": "info|warning|critical", "sound": "alarm"}
{"type": "sms",  "text": "ถึงแล้วครับ", "from": "0812345678", "name": "Somchai"}
{"type": "stop"}
```
`noti` plays an alert sound first (by level: Ding-dong / Bell / Alarm, or `sound`), speaks the title and
text, is highlighted in History and pops up in open browsers; `critical` also plays in quiet hours.
`sms` reads "SMS from <name or number>: <text>" and keeps the sender. History stores `category`
(`noti` / `sms`), `level` and `sender`, with Alert / SMS filters. `/api/speak` accepts the same format;
plain text, plain links and JSON without `type` still work.
Sender: `mqtt_speak_sender.py "Server down" --noti --level critical`, `... --sms-from 0812345678`.

Send a message from another program (needs an API key):
```bash
curl -X POST http://appmsn.local/api/speak -H 'X-API-Key: <your-key>' \
     -H 'Content-Type: application/json' \
     -d '{"text":"มีข้อความใหม่", "lang":"th", "slow":false, "voice":"male", "repeat":2}'
```
`Authorization: Bearer <your-key>` also works. Missing or wrong key → `401`.

Play an MP3 (or video) link on the Pi: `POST /api/play` (same API key) with `{"url": "https://host/song.mp3",
"title": "Song", "repeat": 1}` (optional `"type": "audio" | "video"`; otherwise guessed from the extension;
sending `url` to `/api/speak` also works). The reply includes `played_on_server`. Logged-in
users can do the same from **Play from link** on the Dashboard (`POST /play-link`).
Audio links are downloaded first (max 50 MB / 60 s), checked by content (MP3, AAC/M4A, OGG, WAV, FLAC;
a login or web page is rejected with a clear error) and kept in `audio/` for replay and cleanup.
Internet radio (icy / playlist), files that are too big, and video links are played from the link.

## API keys
Keys are stored in SQLite as SHA-256 hashes; the key itself is shown only once.
```bash
.venv/bin/flask --app app create-key <name>   # create (prints the key)
.venv/bin/flask --app app list-keys           # list, with last-used time
.venv/bin/flask --app app revoke-key <id>     # revoke
```
`GET /api/speeches?after_id=N` returns messages newer than id N.

## Announcements
- **Quick phrases** – save messages you use often (button name, text, language, man/woman voice,
  repeat 1–5×). They show as one-click buttons on the Dashboard.
- **Schedule** – speak a message at a set time: on chosen weekdays (Every day, Mon–Fri, …) or once on
  a date. Uses the Pi's clock; checked every 15 s. "Now" speaks it immediately; the switch turns it on/off.
  The Dashboard lists the next announcements.
- **Chime** (Settings → Server speaker): Ding-dong, Bell or Beep before every spoken message, made
  once with ffmpeg. Preview plays it in the browser.
- **Quiet hours** (Settings → Server speaker): e.g. 22:00–07:00. Messages are still saved but not
  played on the server; Stop / Replay / Play test still work.
- **Repeat**: composer, phrases, schedules and API/MQTT `"repeat": 1-5`.
- **Replay on server**: the ↻ button on any message in the feed or History.
- **Stop** button in the toolbar on every page; the sidebar shows when the server is playing.
- **Keep messages for N days** (Settings → Storage): older messages and MP3s are deleted hourly. 0 = forever.

`GET /api/health` – status JSON (player, MQTT, ffmpeg, disk free) for monitoring.
`GET /api/player` – `{"playing": true, "queued": 2}`.

## Development
```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q        # uses a temp database, no network, no sound
```
The Flask session secret is read from `SECRET_KEY`, else generated once into `.secret_key`.
`APPMSN_DB` / `APPMSN_AUDIO` override the database and audio paths.

## Thai interface · ภาษาไทย
The whole interface is in English and Thai. Switch with **English / ไทย** at the bottom of the
sidebar (or Settings → Appearance); each browser remembers its choice in a cookie, and a first
visit follows the browser's language. Error messages from the web pages are translated too
(API clients get English unless they send `Accept-Language: th`).
Translations live in `i18n.py` (English text → Thai); `tests/test_i18n.py` fails if a string has
no Thai entry. Thai text uses the bundled Noto Sans Thai font (`static/fonts`, SIL OFL), so it
looks the same on every device, even offline.

## Dashboard
macOS-style UI with a collapsible left sidebar:
- **Dashboard** – stats, 7-day chart, composer, live feed (auto-updates).
- **History** – search, filter by language / source (Web, API, MQTT), pagination.
- **Quick phrases** / **Schedule** – see Announcements above.
- **API Keys** – read-only list + usage examples (keys are managed with the CLI).
- **Settings** – default language & speed, server speaker on/off, volume, test sound, browser check interval. Stored in SQLite (`settings` table).

## MQTT / MQTTS mode
Turn it on in **Settings → MQTT subscriber**: broker host, port (8883 = MQTTS/TLS, 1883 = plain),
username/password, topic (wildcards OK, e.g. `appmsn/#`), QoS. Optional CA certificate file for brokers
with a private CA; "Allow self-signed certificate" skips checks (trusted networks only).
Status, message count and last error are shown on the same page (`GET /api/mqtt/status` as JSON).

Every message on the topic is played on the server (needs "Play new messages on the server" on):

| Payload | Result |
|---|---|
| `สวัสดีครับ` (plain text) | spoken with the default language |
| `https://host/song.mp3` (plain link) | played as audio (ffplay) |
| `https://host/clip.mp4` | played as fullscreen video on the Pi screen (VLC) |
| `{"text":"Hello","lang":"en","slow":false}` | spoken |
| `{"url":"https://host/x","type":"audio\|video","title":"Name","repeat":2}` | played (twice); `type` (or `mode`) overrides the guess from the file extension; `"type":"link"` = guess |
| `{"type":"stop"}` | stops playback and clears the queue |

Only `http(s)` links are accepted; audio links are downloaded and checked first, like Play from link.
Messages are queued and handled one at a time on a worker thread (in order), so slow downloads or speech
never block the MQTT connection; `{"type":"stop"}` acts at once and drops queued messages. The status
shows `pending`. Messages show in the dashboard/history with an **MQTT** tag.
Sender: `python3 mqtt_speak_sender.py --url http://nas.local/bell.mp3 --title Bell --repeat 2`.
Video needs the desktop session (don't use `--headless`). Settings → **Stop** also stops playback.

```bash
mosquitto_pub -h broker.example.com -p 8883 -u user -P pass -t appmsn/speak -m 'มีข้อความใหม่'
mosquitto_pub -h broker.example.com -p 8883 -u user -P pass -t appmsn/speak \
  -m '{"url":"https://example.com/clip.mp4","type":"video","title":"Clip"}'
```
