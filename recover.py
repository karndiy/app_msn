"""Runs before every start of app-msn (ExecStartPre in deploy/app-msn.service).

It does not import app.py, so it still works when an update broke the app.
1. If the database is damaged, it is moved aside and the newest backup's database is put back.
2. The app clears a start counter once it has run for 2 minutes. If the counter shows the app
   failed to stay up 3 times in a row and the last thing that happened was an update, the
   update is undone (git reset --keep to the previous version).
What it did is written to .recovery.json; the app shows it on the System page and as an alert.
"""
import os
import sqlite3
import sys
from datetime import datetime

import system_tools as st

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("APPMSN_DB", os.path.join(BASE, "tts.db"))
BACKUPS = os.path.join(BASE, "backups")
BOOT = os.path.join(BASE, ".boot_state.json")
UPDATE = os.path.join(BASE, ".update_state.json")
EVENTS = os.path.join(BASE, ".recovery.json")
FAILED_STARTS = 3


def record(action, detail):
    print(f"recover: {action}: {detail}", flush=True)
    data = st.read_json(EVENTS)
    events = data.get("events", [])
    events.append({"time": datetime.now().isoformat(timespec="seconds"), "action": action,
                   "detail": detail, "seen": False})
    st.write_json(EVENTS, {"events": events[-50:]})


def db_ok(path):
    if not os.path.exists(path):
        return True                  # first start: the app creates it
    try:
        with sqlite3.connect(path, timeout=30) as db:
            return db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    except sqlite3.DatabaseError:
        return False


def restore_db():
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for b in st.list_backups(BACKUPS):
        if b.get("broken"):
            continue
        try:
            z, _man = st.check_backup(os.path.join(BACKUPS, b["name"]))
        except st.BackupError:
            continue
        with z:
            aside = f"{DB}.damaged-{stamp}"
            os.replace(DB, aside)
            for ext in ("-wal", "-shm"):
                if os.path.exists(DB + ext):
                    os.replace(DB + ext, aside + ext)
            with open(DB + ".part", "wb") as f, z.open("tts.db") as src:
                f.write(src.read())
            os.replace(DB + ".part", DB)
        record("database restored", f"The database was damaged and was restored from {b['name']}. "
                                    f"The damaged file was kept as {os.path.basename(aside)}.")
        return True
    record("database damaged", "The database is damaged and there is no usable backup to restore.")
    return False


def main():
    if not db_ok(DB):
        restore_db()
    boot = st.read_json(BOOT)
    starts = boot.get("starts", 0) + 1
    if starts >= FAILED_STARTS:
        upd = st.read_json(UPDATE)
        prev = upd.get("previous")
        try:
            head = st._git(BASE, "rev-parse", "HEAD")
        except Exception:
            head = None
        if prev and head and head == upd.get("current") and head != prev:
            try:
                st.rollback(BASE, UPDATE, python=sys.executable, log=lambda m: print("recover:", m))
                record("update undone", f"The app kept stopping after the update to {head[:7]}, "
                                        f"so it was put back to {prev[:7]}.")
                starts = 0
            except Exception as exc:
                record("update not undone", f"The app keeps stopping; going back failed: {exc}")
    st.write_json(BOOT, {"starts": starts, "last_start": datetime.now().isoformat(timespec="seconds")})


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:          # never stop the app from starting
        print(f"recover: skipped: {exc}", flush=True)
