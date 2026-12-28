"""SQLite storage. One company = one website domain (or one name, if no website is known)."""
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "radar.db"
STATUSES = ("new", "interesting", "studied", "contacted", "replied", "skip")
FINDING_KINDS = ("fact", "observation", "hypothesis", "proposal")

# A link on one of these hosts does not identify the company that posted it.
SHARED_HOSTS = (
    "github.com", "github.io", "gitlab.com", "google.com", "goo.gl", "youtube.com", "youtu.be",
    "apple.com", "linkedin.com", "twitter.com", "x.com", "medium.com", "substack.com", "notion.so",
    "notion.site", "ycombinator.com", "workatastartup.com", "greenhouse.io", "lever.co", "ashbyhq.com",
    "workable.com", "bamboohr.com", "breezy.hr", "recruitee.com", "teamtailor.com", "smartrecruiters.com",
    "myworkdayjobs.com", "rippling.com", "gem.com", "bit.ly", "airtable.com", "typeform.com", "tally.so",
    "huggingface.co", "vercel.app", "netlify.app", "pages.dev", "npmjs.com", "pypi.org", "reddit.com",
    "wikipedia.org", "archive.org", "facebook.com", "instagram.com", "calendly.com", "loom.com",
    "techcrunch.com", "dover.com", "polymer.co", "wellfound.com", "crates.io", "itch.io", "herokuapp.com",
    "personio.de", "personio.com", "join.com", "welcometothejungle.com", "forms.gle",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies(
  id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, name TEXT NOT NULL, domain TEXT, website TEXT,
  one_liner TEXT, description TEXT, team_size INTEGER, location TEXT, industry TEXT, stage TEXT,
  hiring INTEGER NOT NULL DEFAULT 0, remote INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'new', notes TEXT NOT NULL DEFAULT '',
  first_seen TEXT NOT NULL, scanned_at TEXT, scan_error TEXT);
CREATE TABLE IF NOT EXISTS sources(
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id), source TEXT NOT NULL,
  external_id TEXT NOT NULL, url TEXT NOT NULL, excerpt TEXT, seen_at TEXT NOT NULL,
  UNIQUE(source, external_id));
CREATE TABLE IF NOT EXISTS pages(
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id), url TEXT NOT NULL,
  kind TEXT NOT NULL, title TEXT, text TEXT NOT NULL, hash TEXT NOT NULL,
  fetched_at TEXT NOT NULL, changed_at TEXT NOT NULL, UNIQUE(company_id, url));
CREATE TABLE IF NOT EXISTS signals(
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id), kind TEXT NOT NULL,
  value TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', source_url TEXT NOT NULL, seen_at TEXT NOT NULL,
  UNIQUE(company_id, kind, value));
CREATE TABLE IF NOT EXISTS findings(
  id INTEGER PRIMARY KEY, company_id INTEGER NOT NULL REFERENCES companies(id), kind TEXT NOT NULL,
  topic TEXT NOT NULL, text TEXT NOT NULL, quote TEXT, source_url TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS logos(
  company_id INTEGER PRIMARY KEY REFERENCES companies(id), data BLOB, mime TEXT, hash TEXT,
  origin TEXT NOT NULL, source_url TEXT, error TEXT, fetched_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_sources_company ON sources(company_id);
CREATE INDEX IF NOT EXISTS ix_findings_company ON findings(company_id);
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path=None):
    con = sqlite3.connect(path or DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    have = {r["name"] for r in con.execute("PRAGMA table_info(companies)")}
    for column in ("team_range", "resolved_at"):  # added after the first version
        if column not in have:
            con.execute(f"ALTER TABLE companies ADD COLUMN {column} TEXT")
    return con


def host_of(url):
    if not url:
        return None
    try:
        host = urlsplit(url if "://" in url else "https://" + url).hostname or ""
    except ValueError:
        return None
    host = host.lower().rstrip(".").removeprefix("www.")
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z][a-z0-9-]+", host):
        return None  # no dot, IP address, or junk
    return host


def is_shared(host):
    return any(host == s or host.endswith("." + s) for s in SHARED_HOSTS)


def domain_of(url):
    """The company's own domain, or None when the link is on a shared platform."""
    host = host_of(url)
    if not host or is_shared(host):
        return None
    return re.sub(r"^(careers?|jobs|apply|hiring|docs|blog|app)\.(?=[^.]{4,}\.)", "", host)


def upsert(con, *, name, source, external_id, source_url, website=None, excerpt=None, linkedin=None, **fields):
    """Insert or enrich a company. Returns True when new. Never overwrites known values with blanks."""
    domain = domain_of(website)
    key = domain or "name:" + re.sub(r"[^\w]+", "-", name.lower()).strip("-")
    row = con.execute("SELECT company_id FROM sources WHERE source=? AND external_id=?",
                      (source, external_id)).fetchone()
    row = row or con.execute("SELECT id AS company_id FROM companies WHERE key=?", (key,)).fetchone()
    fields = {k: v for k, v in fields.items() if v not in (None, "")}
    if row:
        cid = row["company_id"]
        for k, v in fields.items():
            merge = f"MAX({k},?)" if k in ("hiring", "remote") else f"COALESCE({k},?)"
            con.execute(f"UPDATE companies SET {k}={merge} WHERE id=?", (v, cid))
    else:
        data = {"key": key, "name": name, "domain": domain, "website": website if domain else None,
                "first_seen": now(), **fields}
        cid = con.execute(f"INSERT INTO companies({','.join(data)}) VALUES({','.join('?' * len(data))})",
                          tuple(data.values())).lastrowid
    con.execute("""INSERT INTO sources(company_id,source,external_id,url,excerpt,seen_at) VALUES(?,?,?,?,?,?)
        ON CONFLICT(source,external_id) DO UPDATE SET seen_at=excluded.seen_at, excerpt=excluded.excerpt""",
                (cid, source, external_id, source_url, excerpt, now()))
    if linkedin:
        con.execute("INSERT OR IGNORE INTO signals(company_id,kind,value,source_url,seen_at) VALUES(?,'linkedin',?,?,?)",
                    (cid, linkedin, source_url, now()))
    return row is None
