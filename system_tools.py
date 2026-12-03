"""System tools for the Pi: resource use, backup / restore, restart, update and recovery.

Everything here takes paths as arguments and has no Flask in it, so it can be tested on its own
and used by recover.py, which runs before the app starts (see deploy/app-msn.service).
"""
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from datetime import datetime

BACKUP_RE = re.compile(r"^appmsn-\d{8}-\d{6}(-[a-z0-9-]{1,30})?\.zip$")
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
REQUIRED_TABLES = {"settings", "users", "speeches"}


def _now():
    return datetime.now().isoformat(timespec="seconds")


# ---------------------------------------------------------------- resources
def _read(path, default=""):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return default


def _cpu_times():
    parts = _read("/proc/stat").split("\n", 1)[0].split()[1:]
    nums = [int(x) for x in parts] if parts else [0]
    idle = nums[3] + (nums[4] if len(nums) > 4 else 0) if len(nums) > 3 else 0
    return sum(nums), idle


class CpuSampler:
    """CPU use in % since the previous call (the first call measures over 0.2 s)."""

    def __init__(self):
        self._last = None
        self._lock = threading.Lock()

    def percent(self):
        with self._lock:
            if self._last is None:
                self._last = _cpu_times()
                time.sleep(0.2)
            total, idle = _cpu_times()
            t0, i0 = self._last
            self._last = (total, idle)
            dt = total - t0
            return round(100 * (1 - (idle - i0) / dt), 1) if dt > 0 else 0.0


def meminfo():
    out = {}
    for line in _read("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        if v.strip():
            out[k] = int(v.split()[0]) // 1024        # MB
    return out


def dir_size(path):
    total = files = 0
    try:
        with os.scandir(path) as it:
            for e in it:
                if e.is_file(follow_symlinks=False):
                    total += e.stat().st_size
                    files += 1
    except OSError:
        pass
    return total, files


THROTTLE_BITS = {0: "Under-voltage now", 1: "CPU speed capped now", 2: "Throttled now",
                 3: "Temperature limit now", 16: "Under-voltage happened since boot",
                 18: "Throttling happened since boot", 19: "Temperature limit reached since boot"}


def throttled():
    """(raw value, [problems]) from the Pi firmware, or (None, []) when not on a Pi."""
    if not shutil.which("vcgencmd"):
        return None, []
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=5).stdout
        val = int(out.strip().split("=")[1], 16)
    except Exception:
        return None, []
    return val, [msg for bit, msg in THROTTLE_BITS.items() if val & (1 << bit)]


def resources(cpu, data_dir, audio_dir, db_path):
    """A snapshot for the System page. `cpu` is a CpuSampler."""
    m = meminfo()
    disk = shutil.disk_usage(data_dir)
    temp = _read("/sys/class/thermal/thermal_zone0/temp").strip()
    status = dict(line.split(":", 1) for line in _read("/proc/self/status").splitlines() if ":" in line)
    uptime = float((_read("/proc/uptime") or "0").split()[0])
    audio_bytes, audio_files = dir_size(audio_dir)
    db_bytes = sum(os.path.getsize(p) for p in (db_path, db_path + "-wal") if os.path.exists(p))
    raw, problems = throttled()
    load = os.getloadavg() if hasattr(os, "getloadavg") else (0, 0, 0)
    mem_total = m.get("MemTotal", 0)
    mem_avail = m.get("MemAvailable", 0)
    return {
        "time": _now(),
        "cpu_percent": cpu.percent(), "cpu_count": os.cpu_count(),
        "load": [round(x, 2) for x in load],
        "temp_c": round(int(temp) / 1000, 1) if temp.isdigit() else None,
        "mem_total_mb": mem_total, "mem_used_mb": mem_total - mem_avail, "mem_available_mb": mem_avail,
        "swap_total_mb": m.get("SwapTotal", 0), "swap_used_mb": m.get("SwapTotal", 0) - m.get("SwapFree", 0),
        "disk_total_mb": disk.total // 2**20, "disk_free_mb": disk.free // 2**20,
        "disk_used_mb": (disk.total - disk.free) // 2**20,
        "uptime_s": int(uptime),
        "app_rss_mb": round(int(status.get("VmRSS", "0 kB").split()[0]) / 1024, 1),
        "app_threads": int(status.get("Threads", "0").strip() or 0),
        "app_pid": os.getpid(),
        "audio_mb": round(audio_bytes / 2**20, 1), "audio_files": audio_files,
        "db_kb": db_bytes // 1024,
        "throttled": raw, "throttle_problems": problems,
    }


def warnings(r):
    """Problems worth an alert: [(key, English text with {placeholders}, values)]."""
    out = []
    if r["temp_c"] is not None and r["temp_c"] >= 80:
        out.append(("temp", "CPU temperature is {n} °C. Check the cooling.", {"n": r["temp_c"]}))
    if r["disk_free_mb"] < 500 or r["disk_free_mb"] < r["disk_total_mb"] * 0.05:
        out.append(("disk", "Only {n} MB free on the SD card.", {"n": r["disk_free_mb"]}))
    if r["throttled"] is not None and r["throttled"] & 1:
        out.append(("power", "Under-voltage. Use a stronger power supply.", {}))
    if r["mem_available_mb"] and r["mem_available_mb"] < 60:
        out.append(("memory", "Only {n} MB of memory available.", {"n": r["mem_available_mb"]}))
    return out


# ---------------------------------------------------------------- database / storage upkeep
def db_maintenance(db_path, vacuum=True):
    """Checkpoint the WAL, let SQLite update its statistics, and VACUUM if much space is free.
    Returns bytes saved."""
    before = sum(os.path.getsize(p) for p in (db_path, db_path + "-wal") if os.path.exists(p))
    with sqlite3.connect(db_path, timeout=30) as db:
        db.execute("PRAGMA optimize")
        free, pages = (db.execute("PRAGMA freelist_count").fetchone()[0],
                       db.execute("PRAGMA page_count").fetchone()[0])
    db = sqlite3.connect(db_path, timeout=30, isolation_level=None)
    try:
        if vacuum and pages and free / pages > 0.2:
            db.execute("VACUUM")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        db.close()
    after = sum(os.path.getsize(p) for p in (db_path, db_path + "-wal") if os.path.exists(p))
    return max(0, before - after)


def trim_audio(audio_dir, referenced, max_mb, protect_seconds=600, keep_prefixes=("_chime_",)):
    """Delete audio files no message uses (orphans), then the oldest files until the folder fits
    in max_mb (0 = no limit). Files newer than protect_seconds are never deleted.
    Returns (files deleted, bytes freed, names of deleted files that messages still used)."""
    now = time.time()
    entries = []
    try:
        with os.scandir(audio_dir) as it:
            for e in it:
                if e.is_file(follow_symlinks=False) and not e.name.startswith(keep_prefixes):
                    st = e.stat()
                    entries.append((st.st_mtime, st.st_size, e.name, e.path))
    except OSError:
        return 0, 0, []
    deleted, freed, used = 0, 0, []
    keep = []
    for mtime, size, name, path in entries:
        if name not in referenced and now - mtime > protect_seconds:
            try:
                os.remove(path)
                deleted, freed = deleted + 1, freed + size
            except OSError:
                pass
        else:
            keep.append((mtime, size, name, path))
    if max_mb > 0:
        total = sum(e[1] for e in keep)
        for mtime, size, name, path in sorted(keep):
            if total <= max_mb * 2**20:
                break
            if now - mtime <= protect_seconds:
                continue
            try:
                os.remove(path)
            except OSError:
                continue
            total -= size
            deleted, freed = deleted + 1, freed + size
            used.append(name)
    return deleted, freed, used


# ---------------------------------------------------------------- backup / restore
def _commit(repo):
    try:
        return subprocess.run(["git", "-C", repo, "rev-parse", "--short", "HEAD"], capture_output=True,
                              text=True, timeout=10).stdout.strip() or None
    except Exception:
        return None


def make_backup(backup_dir, db_path, base_dir, include_audio=False, audio_dir=None, label=""):
    """Write appmsn-YYYYmmdd-HHMMSS[-label].zip with the database (a consistent copy, safe while
    the app runs), the secret key, the TLS certificates and, if asked, the audio files.
    Returns the file name."""
    os.makedirs(backup_dir, mode=0o700, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    label = re.sub(r"[^a-z0-9-]", "", label.lower())[:30]
    name = f"appmsn-{stamp}{'-' + label if label else ''}.zip"
    n = 1
    while os.path.exists(os.path.join(backup_dir, name)):          # two backups in one second
        n += 1
        name = f"appmsn-{stamp}-{(label + '-') if label else ''}{n}.zip"
    final = os.path.join(backup_dir, name)
    tmp_zip = final + ".part"
    files = []
    with tempfile.TemporaryDirectory() as td:
        snap = os.path.join(td, "tts.db")
        src = sqlite3.connect(db_path, timeout=30)
        dst = sqlite3.connect(snap)
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(snap, "tts.db")
            files.append("tts.db")
            secret = os.path.join(base_dir, ".secret_key")
            if os.path.isfile(secret):
                z.write(secret, ".secret_key")
                files.append(".secret_key")
            certs = os.path.join(base_dir, "certs")
            if os.path.isdir(certs):
                for f in sorted(os.listdir(certs)):
                    p = os.path.join(certs, f)
                    if os.path.isfile(p) and SAFE_NAME.match(f):
                        z.write(p, f"certs/{f}")
                        files.append(f"certs/{f}")
            if include_audio and audio_dir and os.path.isdir(audio_dir):
                for f in sorted(os.listdir(audio_dir)):
                    p = os.path.join(audio_dir, f)
                    if os.path.isfile(p) and SAFE_NAME.match(f):
                        z.write(p, f"audio/{f}", compress_type=zipfile.ZIP_STORED)   # already compressed
                        files.append(f"audio/{f}")
            z.writestr("manifest.json", json.dumps({
                "app": "app-msn", "created": _now(), "host": socket.gethostname(),
                "commit": _commit(base_dir), "audio": bool(include_audio), "files": files}, indent=1))
    os.chmod(tmp_zip, 0o600)
    os.replace(tmp_zip, final)
    return name


def list_backups(backup_dir):
    out = []
    try:
        names = os.listdir(backup_dir)
    except OSError:
        return out
    found = [(os.stat(os.path.join(backup_dir, n)).st_mtime_ns, n) for n in names if BACKUP_RE.match(n)]
    for _mtime, name in sorted(found, reverse=True):              # newest first
        p = os.path.join(backup_dir, name)
        info = {"name": name, "size_kb": os.path.getsize(p) // 1024,
                "created": datetime.fromtimestamp(os.path.getmtime(p)).isoformat(timespec="seconds")}
        try:
            with zipfile.ZipFile(p) as z:
                man = json.loads(z.read("manifest.json"))
            info.update(audio=man.get("audio", False), commit=man.get("commit"), host=man.get("host"))
        except Exception:
            info["broken"] = True
        out.append(info)
    return out


def prune_backups(backup_dir, keep):
    """Keep the newest `keep` automatic backups (labelled 'auto'); others are kept until deleted."""
    autos = [b["name"] for b in list_backups(backup_dir) if b["name"].endswith("-auto.zip")
             or re.search(r"-auto-\d+\.zip$", b["name"])]
    removed = []
    for name in autos[keep:]:
        try:
            os.remove(os.path.join(backup_dir, name))
            removed.append(name)
        except OSError:
            pass
    return removed


class BackupError(ValueError):
    pass


def check_backup(fileobj):
    """Open a backup zip (path or file object) and make sure it is an app-msn backup with a
    healthy database. Returns (zipfile, manifest). Raises BackupError."""
    try:
        z = zipfile.ZipFile(fileobj)
    except (zipfile.BadZipFile, OSError) as exc:
        raise BackupError("Not a backup file (not a zip).") from exc
    names = set(z.namelist())
    try:
        man = json.loads(z.read("manifest.json")) if "manifest.json" in names else None
    except ValueError:
        man = None
    if not man or man.get("app") != "app-msn" or "tts.db" not in names:
        raise BackupError("Not an app-msn backup (manifest.json or tts.db missing).")
    for n in names:
        top, _, rest = n.partition("/")
        if n in ("tts.db", ".secret_key", "manifest.json"):
            continue
        if top not in ("certs", "audio") or not SAFE_NAME.match(rest):
            raise BackupError(f"Unexpected file in the backup: {n}")
    if z.getinfo("tts.db").file_size > 2 * 2**30:
        raise BackupError("The database in the backup is too big.")
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "tts.db")
        with open(p, "wb") as f, z.open("tts.db") as src:
            shutil.copyfileobj(src, f)
        try:
            with sqlite3.connect(p) as db:
                ok = db.execute("PRAGMA integrity_check").fetchone()[0]
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        except sqlite3.DatabaseError as exc:
            raise BackupError(f"The database in the backup is damaged: {exc}") from exc
        if ok != "ok":
            raise BackupError(f"The database in the backup is damaged: {ok}")
        if not REQUIRED_TABLES <= tables:
            raise BackupError("The database in the backup is not an app-msn database.")
    return z, man


def restore_backup(fileobj, db_path, base_dir, audio_dir):
    """Put a backup back: the database (copied into the live file, so open connections see it),
    the secret key, certificates and audio files. The app must restart afterwards.
    Returns the manifest."""
    z, man = check_backup(fileobj)
    with z, tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "tts.db")
        with open(p, "wb") as f, z.open("tts.db") as src:
            shutil.copyfileobj(src, f)
        src = sqlite3.connect(p)
        dst = sqlite3.connect(db_path, timeout=30)
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()
        for n in z.namelist():
            if n == ".secret_key":
                target = os.path.join(base_dir, ".secret_key")
            elif n.startswith("certs/"):
                os.makedirs(os.path.join(base_dir, "certs"), exist_ok=True)
                target = os.path.join(base_dir, "certs", n[6:])
            elif n.startswith("audio/"):
                os.makedirs(audio_dir, exist_ok=True)
                target = os.path.join(audio_dir, n[6:])
            else:
                continue
            with open(target + ".part", "wb") as f, z.open(n) as src_f:
                shutil.copyfileobj(src_f, f)
            os.replace(target + ".part", target)
            if n == ".secret_key":
                os.chmod(target, 0o600)
    return man


# ---------------------------------------------------------------- version / update (git)
class UpdateError(RuntimeError):
    pass


def _git(repo, *args, timeout=60, check=True):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    if check and r.returncode:
        raise UpdateError((r.stderr or r.stdout).strip().splitlines()[-1] if (r.stderr or r.stdout).strip()
                          else f"git {args[0]} failed")
    return r.stdout.strip()


def version_info(repo):
    try:
        info = {"branch": _git(repo, "rev-parse", "--abbrev-ref", "HEAD"),
                "commit": _git(repo, "rev-parse", "--short", "HEAD"),
                "date": _git(repo, "log", "-1", "--format=%cI"),
                "subject": _git(repo, "log", "-1", "--format=%s"),
                "dirty": bool(_git(repo, "status", "--porcelain", "--untracked-files=no"))}
    except (UpdateError, OSError, subprocess.TimeoutExpired):
        return {"git": False}
    info["git"] = True
    info["upstream"] = _git(repo, "rev-parse", "--abbrev-ref", "@{u}", check=False) or None
    return info


def check_updates(repo):
    """Fetch and list the commits the upstream branch has that this one does not."""
    info = version_info(repo)
    if not info.get("git"):
        raise UpdateError("This folder is not a git checkout, so it cannot update itself.")
    if not info["upstream"]:
        raise UpdateError(f"Branch {info['branch']} does not follow a remote branch.")
    _git(repo, "fetch", "--quiet", timeout=120)
    log = _git(repo, "log", "--format=%h %s", "HEAD..@{u}", "-n", "30")
    behind = int(_git(repo, "rev-list", "--count", "HEAD..@{u}") or 0)
    ahead = int(_git(repo, "rev-list", "--count", "@{u}..HEAD") or 0)
    return {**info, "behind": behind, "ahead": ahead, "new": log.splitlines() if log else []}


def _pip_install(repo, python, log):
    req = os.path.join(repo, "requirements.txt")
    log(f"Installing Python packages from requirements.txt …")
    r = subprocess.run([python, "-m", "pip", "install", "--disable-pip-version-check", "-q", "-r", req],
                       capture_output=True, text=True, timeout=1800)
    if r.returncode:
        raise UpdateError("pip install failed: " + ((r.stderr or r.stdout).strip().splitlines() or ["?"])[-1])


def _compile_check(repo, python):
    files = [f for f in os.listdir(repo) if f.endswith(".py")]
    r = subprocess.run([python, "-m", "py_compile", *files], cwd=repo, capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise UpdateError("The new version does not compile: " + (r.stderr.strip().splitlines() or ["?"])[-1])


def apply_update(repo, state_file, python=sys.executable, log=print):
    """Fast-forward to the upstream branch, install new requirements, and check the code compiles.
    On any failure the previous version is put back. Returns (old commit, new commit)."""
    info = check_updates(repo)
    if info["dirty"]:
        raise UpdateError("There are local changes to the app's files; commit or undo them first.")
    if not info["behind"]:
        raise UpdateError("Already up to date.")
    if info["ahead"]:
        raise UpdateError("This copy has commits the server does not have; update it by hand.")
    old = _git(repo, "rev-parse", "HEAD")
    log(f"Updating {info['commit']} → {info['upstream']} ({info['behind']} new commits) …")
    _git(repo, "merge", "--ff-only", "@{u}", timeout=120)
    new = _git(repo, "rev-parse", "HEAD")
    try:
        if _git(repo, "diff", "--name-only", old, new, "--", "requirements.txt"):
            _pip_install(repo, python, log)
        _compile_check(repo, python)
    except Exception as exc:
        log(f"Failed: {exc}. Going back to {old[:7]} …")
        _git(repo, "reset", "--keep", old)
        raise
    write_json(state_file, {"previous": old, "current": new, "time": _now()})
    log(f"Updated to {new[:7]}.")
    return old, new


def rollback(repo, state_file, python=sys.executable, log=print):
    st = read_json(state_file)
    prev = st.get("previous")
    if not prev:
        raise UpdateError("There is no earlier version to go back to.")
    if version_info(repo).get("dirty"):
        raise UpdateError("There are local changes to the app's files; commit or undo them first.")
    cur = _git(repo, "rev-parse", "HEAD")
    log(f"Going back to {prev[:7]} …")
    _git(repo, "reset", "--keep", prev)
    if _git(repo, "diff", "--name-only", cur, prev, "--", "requirements.txt"):
        _pip_install(repo, python, log)
    write_json(state_file, {"previous": None, "current": prev, "rolled_back_from": cur, "time": _now()})
    return cur, prev


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_json(path, data):
    with open(path + ".part", "w") as f:
        json.dump(data, f, indent=1)
    os.replace(path + ".part", path)


# ---------------------------------------------------------------- background jobs (one at a time)
class Jobs:
    """Runs one long task at a time (update, OS update, backup) and keeps its log for the page."""

    def __init__(self):
        self._lock = threading.Lock()
        self.current = None

    def start(self, name, fn):
        """fn(log) runs on a thread; returns False if another job is running."""
        with self._lock:
            if self.current and self.current["state"] == "running":
                return False
            job = {"name": name, "state": "running", "log": [], "started": _now(), "finished": None}
            self.current = job

        def log(line):
            job["log"].append(f"{datetime.now():%H:%M:%S} {line}")
            del job["log"][:-300]

        def run():
            try:
                result = fn(log)
                job["state"] = "ok"
                if result:
                    log(str(result))
            except Exception as exc:
                job["state"] = "failed"
                log(f"Failed: {exc}")
            job["finished"] = _now()

        threading.Thread(target=run, daemon=True, name=f"job-{name}").start()
        return True


def run_logged(cmd, log, timeout=3600):
    """Run a command, sending its output to log line by line. Raises on a non-zero exit."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    start = time.time()
    for line in p.stdout:
        if line.strip():
            log(line.rstrip()[:300])
        if time.time() - start > timeout:
            p.kill()
            raise RuntimeError("timed out")
    if p.wait():
        raise RuntimeError(f"{os.path.basename(cmd[-1])} exited with code {p.returncode}")


def sudo_allowed(cmd):
    """True when `sudo -n cmd…` may run without a password (setup_system.sh allows a few)."""
    if not shutil.which("sudo"):
        return False
    r = subprocess.run(["sudo", "-n", "-l", *cmd], capture_output=True, text=True, timeout=10)
    return r.returncode == 0


# ---------------------------------------------------------------- systemd
def sd_notify(msg):
    """Tell systemd something (READY=1, WATCHDOG=1). No-op when not run by systemd."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    if addr[0] == "@":
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(msg.encode(), addr)
        return True
    except OSError:
        return False


def watchdog_seconds():
    try:
        return int(os.environ.get("WATCHDOG_USEC", "0")) / 1e6
    except ValueError:
        return 0
