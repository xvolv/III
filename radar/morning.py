"""The whole update in one go: back up, find companies, read websites, get logos. Safe to run at any time."""
import os
import shutil
import socket
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import db, discover, logos, resolve, scan

KEEP_BACKUPS = 3
BACKUP_EVERY = timedelta(days=6)  # a backup downloads the whole database, so not on every run
LOCK_PORT = 8021  # held while running, and released by Windows even if the run is killed


def pg_dump():
    """The newest installed pg_dump, or None."""
    installed = Path(os.environ.get("ProgramFiles", "")).glob("PostgreSQL/*/bin/pg_dump.exe")
    return shutil.which("pg_dump") or max(installed, key=lambda p: float(p.parts[-3]), default=None)


def backup(url=None, folder=None):
    """Save a full copy on this computer, about once a week. Restore it with pg_restore."""
    folder = folder or db.DATA
    copies = sorted(folder.glob("radar-auto-*.dump"))
    if copies and datetime.now() - datetime.fromtimestamp(copies[-1].stat().st_mtime) < BACKUP_EVERY:
        print(f"{copies[-1].name} is recent enough")
        return
    tool = pg_dump()
    if not tool:
        raise RuntimeError("pg_dump is not installed on this computer")
    target = folder / f"radar-auto-{datetime.now():%Y%m%d-%H%M%S}.dump"
    part = target.with_suffix(".part")
    url = url or db.setting("DATABASE_URL_UNPOOLED") or db.setting("DATABASE_URL")
    try:  # the link holds the password, so it goes in the environment and not on the command line
        subprocess.run([str(tool), "--format=custom", "--no-owner", "--no-privileges", f"--file={part}"], check=True,
                       env={**os.environ, **db.pg_env(url)})
        part.rename(target)
    finally:
        part.unlink(missing_ok=True)
    for old in (copies + [target])[:-KEEP_BACKUPS]:
        old.unlink()
    print(f"saved {target.name} ({target.stat().st_size / 1e6:.0f} MB)")


def totals(con):
    return con.execute("""SELECT COUNT(*) companies, COUNT(*) FILTER(WHERE scanned_at IS NOT NULL AND scan_error IS NULL) read,
        COUNT(*) FILTER(WHERE domain IS NOT NULL AND scanned_at IS NULL AND status<>'skip') waiting,
        (SELECT COUNT(*) FROM signals WHERE kind='job') jobs,
        (SELECT COUNT(*) FROM logos WHERE data IS NOT NULL) logos FROM companies""").fetchone()


def run_steps(steps):
    """Run every step even when one breaks. Returns the names of the steps that failed."""
    failed = []
    for n, (name, step) in enumerate(steps, 1):
        print(f"\n[{n}/{len(steps)}] {name}", flush=True)
        start = time.monotonic()
        try:
            step()
        except Exception as e:
            print(f"FAILED: {type(e).__name__}: {e}")
            failed.append(name)
        print(f"    took {time.monotonic() - start:.0f}s", flush=True)
    return failed


def fresh(step, *args, **kw):
    """Each step gets its own connection, so one dropped connection cannot spoil the rest."""
    def go():
        with db.connect() as con:
            step(con, *args, **kw)
    return go


def run(limit=300, reread=100):
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
    except OSError:
        lock.close()
        print("Company Radar is already updating in another window.")
        return False
    with lock:
        with db.connect() as con:
            before = totals(con)
        failed = run_steps([
            ("Backing up the database", backup),
            ("Finding new companies", fresh(discover.run)),
            ("Finding missing websites", fresh(resolve.run)),
            (f"Reading up to {limit} new websites", fresh(scan.run, limit)),
            (f"Checking up to {reread} older websites again", fresh(scan.run, reread, stale_days=14)),
            ("Getting logos", fresh(logos.run)),
        ])
        with db.connect() as con:
            after = totals(con)
        changes = ", ".join(f"{after[k] - before[k]:+d} {label}" for k, label in (
            ("companies", "companies"), ("read", "websites read"), ("jobs", "open jobs"), ("logos", "logos")))
        line = f"{changes}. {after['waiting']} websites still to read. " + (
            "FAILED: " + ", ".join(failed) if failed else "All steps finished.")
        print("\n" + line)
        with open(db.DATA / "runs.log", "a", encoding="utf-8") as log:
            log.write(f"{datetime.now():%Y-%m-%d %H:%M} {line}\n")
    return not failed
