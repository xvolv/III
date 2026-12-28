"""The whole update in one go: back up, find companies, read websites, get logos. Safe to run at any time."""
import socket
import sqlite3
import time
from datetime import datetime

from . import db, discover, logos, resolve, scan

KEEP_BACKUPS = 3
LOCK_PORT = 8021  # held while running, and released by Windows even if the run is killed


def backup(con, folder=None):
    folder = folder or db.DB_PATH.parent
    target = folder / f"radar-auto-{datetime.now():%Y%m%d-%H%M%S}.db"
    copy = sqlite3.connect(target)
    try:
        con.backup(copy)
    finally:
        copy.close()
    for old in sorted(folder.glob("radar-auto-*.db"))[:-KEEP_BACKUPS]:
        old.unlink()
    print(f"saved {target.name}")


def totals(con):
    return con.execute("""SELECT COUNT(*) companies, COALESCE(SUM(scanned_at IS NOT NULL AND scan_error IS NULL),0) read,
        COALESCE(SUM(domain IS NOT NULL AND scanned_at IS NULL AND status<>'skip'),0) waiting,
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


def run(con, limit=300, reread=100):
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", LOCK_PORT))
    except OSError:
        lock.close()
        print("Company Radar is already updating in another window.")
        return False
    with lock:
        before = totals(con)
        failed = run_steps([
            ("Backing up the database", lambda: backup(con)),
            ("Finding new companies", lambda: discover.run(con)),
            ("Finding missing websites", lambda: resolve.run(con)),
            (f"Reading up to {limit} new websites", lambda: scan.run(con, limit)),
            (f"Checking up to {reread} older websites again", lambda: scan.run(con, reread, stale_days=14)),
            ("Getting logos", lambda: logos.run(con)),
        ])
        after = totals(con)
        changes = ", ".join(f"{after[k] - before[k]:+d} {label}" for k, label in (
            ("companies", "companies"), ("read", "websites read"), ("jobs", "open jobs"), ("logos", "logos")))
        line = f"{changes}. {after['waiting']} websites still to read. " + (
            "FAILED: " + ", ".join(failed) if failed else "All steps finished.")
        print("\n" + line)
        with open(db.DB_PATH.parent / "runs.log", "a", encoding="utf-8") as log:
            log.write(f"{datetime.now():%Y-%m-%d %H:%M} {line}\n")
    return not failed
