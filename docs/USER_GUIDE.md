# appmsn User Guide (English)

[ภาษาไทย](USER_GUIDE.th.md)

appmsn turns text into speech and plays it on the Raspberry Pi's speaker. You can type messages,
save one-click phrases, schedule announcements, and send messages from other programs (API or MQTT).
Everyone logs in with their own account. There are two roles: **admin** and **user**.

## Opening the app
- On the same network, open **http://appmsn.local** in a browser (or the Pi's IP address).
- **Language:** switch between **English** and **ไทย** at the bottom of the left sidebar, or in
  Settings → Appearance. Each browser remembers its own choice. On first visit the app follows the
  browser's language.

## Logging in
- The first time the app starts, it asks you to **create the admin account** (username and password).
  Do this straight away: until then, anyone on the network could create it.
- After that, open the app and log in with your username and password. You stay logged in on that
  browser for 30 days, or until you click the **log out** button (bottom of the left sidebar).
- Your name and role show at the bottom of the sidebar. Click your name to open **My account** and
  change your password. Changing it logs you out in your other browsers.
- Forgot the password? Ask an admin to set a new one. If the only admin forgot theirs, see
  [For administrators](#for-administrators).

## Users and roles
| | User | Admin |
|---|---|---|
| Dashboard: speak, Stop, Auto-play, play again, download | ✓ | ✓ |
| Play quick phrases | ✓ | ✓ |
| See History, Schedule and Help | ✓ | ✓ |
| Add / delete quick phrases | | ✓ |
| Add, switch on/off, run now, delete announcements | | ✓ |
| Delete messages | | ✓ |
| Users, API Keys, Settings | | ✓ |

Admins manage accounts on the **Users** page (Configure section of the sidebar):
- **Add user:** username (letters, numbers, `.` `-` `_`), password (at least 6 characters) and role.
- **Role:** change it from the list; it applies immediately.
- **New password → Set:** gives the account a new password and logs it out everywhere.
- 🗑 deletes the account. You cannot delete yourself, and there is always at least one admin.

Programs that send messages through the HTTP API or MQTT do not log in: they keep using API keys and
the MQTT settings.

## Help (this manual)
Click **Help** at the bottom of the left sidebar to read this manual inside the app. It opens in the
interface language; use the **English / ไทย** switch at the top right to read the other language.
**Contents** on the left jumps to each section.

## Dashboard
| Part | What it does |
|---|---|
| **New message** | Type text, choose language, voice (default / woman / man), how many times to play (1–5×) and **Slow**, then **Speak** (or Ctrl + Enter). |
| **Play from link** | Paste a link to an MP3 (e.g. `https://example.com/song.mp3`), add a name if you like, choose 1–5×, then **Play**. The Pi downloads the file, checks it is audio (MP3, M4A, OGG, WAV, FLAC) and plays it; download links without `.mp3` in the name work too, and the Pi keeps a copy for **play again**. Internet radio streams play directly. MP4 and other video links play full screen on the Pi. |
| **Quick phrases** | Your saved phrases as buttons. One click speaks it. |
| **Live feed** | The latest messages. ▶ plays in the browser, ↻ plays again on the Pi speaker, ⬇ downloads the MP3, 🗑 deletes. |
| **Last 7 days** | Messages per day. |
| **Next announcements** | The next scheduled announcements. |
| **Status** | Server speaker, default voice, chime, quiet hours. |

Toolbar (every page):
- **Stop** stops what the Pi is playing and clears the queue.
- **Auto-play** makes this browser also play every new message. Click it once so the browser allows sound.

## Quick phrases
1. Open **Quick phrases**.
2. Enter a button name (optional) and the message, then pick language, voice and repeat.
3. **Save phrase**. It now appears as a button on the Dashboard.

## Schedule (timed announcements)
1. Open **Schedule**.
2. Type the message and the **Time**.
3. Pick **Repeat** (choose weekdays, or **Every day** / **Mon–Fri**) or **One time** (choose a date).
4. Pick language, voice and repeat, then **Schedule**.

In the list: **Now** speaks it immediately, the switch turns it on/off, 🗑 deletes it.
One-time announcements switch themselves off after they run.

> Schedules use the Pi's clock and only run while the app is running. If the Pi is off at that
> time, the announcement is skipped.

## History
Search all messages, filter by language and by source: Web, API, MQTT, Schedule, Phrase.

## Settings
| Section | Settings |
|---|---|
| Appearance | Theme (Light, Warm, Dark, System) and interface language |
| Voice | Default language; Thai and English voice (women / men, **Preview**); speed 50–200%; slow by default |
| Server speaker | Play on the Pi on/off, volume, **chime** before messages (Ding-dong, Bell, Beep), **quiet hours** (e.g. 22:00–07:00: messages are saved but not played), **Play test** |
| MQTT subscriber | Receive messages from an MQTT broker (see below) |
| Storage | **Keep messages for N days**: older messages and MP3s are deleted every hour. 0 = forever. Recommended on a small SD card. |
| Browser | How often pages check for new messages |

Press **Save** at the bottom to apply.

## Sending from other programs
### Standard message format (MQTT and API)
Every system can send the same JSON, either on the MQTT topic or with `POST /api/message` (API key).
The **API Keys** page has a builder: pick a type, fill in the fields, and copy the ready JSON, `curl`
and `mosquitto_pub` commands.

| Type | Example | What happens |
|---|---|---|
| `text` | `{"type": "text", "text": "สวัสดีครับ", "lang": "th"}` | Speaks the text. |
| `link` | `{"type": "link", "url": "http://nas.local/bell.mp3", "title": "Bell"}` | Downloads and plays the MP3 (video / radio play from the link). |
| `noti` | `{"type": "noti", "text": "Server is down", "title": "NAS", "level": "critical"}` | Alert sound, then "Urgent alert. NAS: Server is down"; highlighted in History, pop-up in open browsers. |
| `sms` | `{"type": "sms", "text": "ถึงแล้วครับ", "from": "0812345678", "name": "สมชาย"}` | Reads "SMS from สมชาย: ถึงแล้วครับ" (a number is read digit by digit). |
| `stop` | `{"type": "stop"}` | Stops playback and clears the queue. |

- All types (except `stop`) take `repeat` (1–5). Text, alerts and SMS also take `lang`, `voice`, `speed`.
- **Alert levels:** `info` (Ding-dong), `warning` (Bell, says "Warning"), `critical` (Alarm, says
  "Urgent alert", and **plays even in quiet hours**). Choose another sound with `"sound"`:
  `dingdong`, `bell`, `beep`, `alarm` or `none`.
- History has **Alert** and **SMS** filters. Old payloads (plain text, a plain link, JSON without
  `type`) still work, and so do `/api/speak` and `/api/play`.

### HTTP API (needs an API key)
Create a key on the Pi:
```bash
.venv/bin/flask --app app create-key my-program
```
Send a message:
```bash
curl -X POST http://appmsn.local/api/speak \
  -H 'X-API-Key: <your-key>' -H 'Content-Type: application/json' \
  -d '{"text": "มีข้อความใหม่", "lang": "th", "voice": "female", "repeat": 2}'
```
Optional fields: `lang`, `voice` (`male` / `female` / voice id), `speed` (50–200), `slow`, `repeat` (1–5).

Play an MP3 link instead of speaking text:
```bash
curl -X POST http://appmsn.local/api/play \
  -H 'X-API-Key: <your-key>' -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/song.mp3", "title": "Song", "repeat": 1}'
```
Optional: `title` (name in History), `repeat` (1–5), `type` (`audio` / `video`). The reply's
`played_on_server` is `false` when the speaker is off or in quiet hours. Sending `url` to `/api/speak`
also works. The **API Keys** page lists all fields and examples.

### MQTT
Turn on **Settings → MQTT subscriber** and enter the broker, port, login and topic. Then publish:
- plain text, e.g. `สวัสดีครับ`, to speak it
- `{"text": "Hello", "lang": "en", "repeat": 2}`
- an mp3/mp4 link, which is played (video goes full screen on the Pi), e.g. `http://nas.local/bell.mp3`
- `{"url": "http://nas.local/download/bell.mp3", "title": "Bell", "repeat": 2}`: a link with a name, played twice

Links over MQTT work like **Play from link**: audio is downloaded and checked first. Messages are handled
one at a time in the order they arrive; a problem (for example a link behind a login) shows as
**last error** in Settings → MQTT subscriber.
- `{"type": "stop"}`, which stops playback

## Troubleshooting
| Problem | Fix |
|---|---|
| No sound from the Pi | Settings → Server speaker is on? Volume > 0? Not in quiet hours? Try **Play test**. |
| No sound in the browser | Click **Auto-play** once (browsers block sound until you click). |
| A link doesn't play | The app shows why. **"asks for a login"**: the file is behind a login page (for example on another web app), so the Pi can't download it; use a public download link. **"opened a web page"**: the link is a page, not the file; copy the direct file link. **"cannot reach"**: the Pi can't reach that address (check the name/IP and network). |
| "Could not generate speech" | The Pi needs internet (Google / Microsoft voices are online). |
| Microsoft voice sounds like Google | Microsoft was unreachable, so Google was used instead. Check the internet. |
| Announcement didn't play | Is it switched on? Is the Pi's clock right? Was the app running at that time? Quiet hours? |
| Thai text looks wrong | The app ships its own Thai font. Reload the page (Ctrl + F5). |

## For administrators
- Add an account from the Pi: `.venv/bin/flask --app app create-user <name> --role admin`
  (asks for the password; leave out `--role admin` for a normal user)
- Forgotten password: `.venv/bin/flask --app app set-password <name>`
- List accounts: `.venv/bin/flask --app app list-users`
- Restart after an update: `sudo systemctl restart app-msn`
- Logs: `journalctl -u app-msn -f`
- Health check: `GET /api/health`
- Tests: `.venv/bin/python -m pytest -q`
