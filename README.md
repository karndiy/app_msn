# Text to Speech (MVP)

Flask + SQLite + gTTS. Type text, pick a language, get an MP3. History is stored in SQLite (`tts.db`), audio files in `audio/`.

## Run
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py        # http://appmsn.local (waitress; FLASK_DEBUG=1 for dev reload)
```
Run as a boot service + Pi tuning: `sudo bash optimize_pi.sh` (add `--headless` to drop the desktop).
Note: gTTS calls Google's TTS service, so internet access is required.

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

Send a message from another program (needs an API key):
```bash
curl -X POST http://appmsn.local/api/speak -H 'X-API-Key: <your-key>' \
     -H 'Content-Type: application/json' \
     -d '{"text":"มีข้อความใหม่", "lang":"th", "slow":false, "voice":"male"}'
```
`Authorization: Bearer <your-key>` also works. Missing or wrong key → `401`.

## API keys
Keys are stored in SQLite as SHA-256 hashes; the key itself is shown only once.
```bash
.venv/bin/flask --app app create-key <name>   # create (prints the key)
.venv/bin/flask --app app list-keys           # list, with last-used time
.venv/bin/flask --app app revoke-key <id>     # revoke
```
`GET /api/speeches?after_id=N` returns messages newer than id N.

## Dashboard
macOS-style UI with a collapsible left sidebar:
- **Dashboard** – stats, 7-day chart, composer, live feed (auto-updates).
- **History** – search, filter by language / source (Web, API), pagination.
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
| `{"url":"https://host/x","type":"audio\|video","title":"Name"}` | played; `type` (or `mode`) overrides the guess from the file extension |
| `{"type":"stop"}` | stops playback and clears the queue |

Only `http(s)` links are accepted. Messages show in the dashboard/history with an **MQTT** tag.
Video needs the desktop session (don't use `--headless`). Settings → **Stop** also stops playback.

```bash
mosquitto_pub -h broker.example.com -p 8883 -u user -P pass -t appmsn/speak -m 'มีข้อความใหม่'
mosquitto_pub -h broker.example.com -p 8883 -u user -P pass -t appmsn/speak \
  -m '{"url":"https://example.com/clip.mp4","type":"video","title":"Clip"}'
```
