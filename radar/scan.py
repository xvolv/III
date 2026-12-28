"""Read a company's own public website and record what is there. Obeys robots.txt."""
import hashlib
import html
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
from urllib.parse import unquote, urldefrag, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from . import db
from .discover import UA, client

KINDS = [  # order = priority
    ("careers", r"career|jobs?\b|join-us|hiring|work-with-us"), ("pricing", r"pricing|plans"),
    ("about", r"about|company|team"), ("docs", r"docs|documentation|developer|/api\b"),
    ("product", r"product|features|platform|solutions|how-it-works"), ("integrations", r"integrations"),
    ("contact", r"contact"), ("changelog", r"changelog|release"), ("blog", r"blog|engineering"),
]
MAX_PAGES = 8
MAX_BYTES = 3_000_000
EMAIL_RE = re.compile(r"\b[a-z0-9][a-z0-9._+-]*@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b", re.I)
ATS = {
    "greenhouse": r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([\w-]+)",
    "lever": r"jobs\.lever\.co/([\w-]+)", "ashby": r"jobs\.ashbyhq\.com/([\w.%-]+)",
}
TECH = {
    "Next.js": r"/_next/static", "Nuxt": r"/_nuxt/", "Webflow": r"website-files\.com|data-wf-site",
    "Framer": r"framerusercontent", "WordPress": r"wp-content/", "Shopify": r"cdn\.shopify\.com",
    "Stripe": r"js\.stripe\.com", "Intercom": r"widget\.intercom\.io", "PostHog": r"posthog",
    "Segment": r"cdn\.segment\.com", "HubSpot": r"js\.hs-scripts\.com", "Supabase": r"\.supabase\.co",
    "Sentry": r"sentry-cdn|ingest\.sentry\.io",
}


class Page(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "template"}
    BLOCK = {"p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "tr", "section", "td", "a", "button"}

    def __init__(self, markup):
        super().__init__(convert_charrefs=True)
        self.links, self.out, self.chunks, self.title, self._skip, self._title = [], [], [], "", 0, False
        self.feed(markup)
        lines = (re.sub(r"\s+", " ", x).strip() for x in "".join(self.out).split("\n"))
        self.text = "\n".join(x for x in lines if x)

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "title" and not self._skip:
            self._title = True
        elif tag == "a" and (href := dict(attrs).get("href")):
            self.links.append(href.strip())
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._title = False
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self._title:
            self.title += data
        elif not self._skip:
            self.out.append(data)
            self.chunks.append(data)


def fetch(http, url):
    """Return (final_url, html) or raise. Caps size; only HTML."""
    with http.stream("GET", url) as r:
        r.raise_for_status()
        if "html" not in r.headers.get("content-type", ""):
            raise ValueError("not html")
        body = b""
        for chunk in r.iter_bytes():
            body += chunk
            if len(body) > MAX_BYTES:
                break
        return str(r.url), body.decode(r.encoding or "utf-8", "replace")


def robots(http, root):
    rp = RobotFileParser()
    r = http.get(urljoin(root, "/robots.txt"))
    if r.status_code >= 500:
        raise ValueError(f"robots.txt returned {r.status_code}")
    rp.parse(r.text.splitlines() if r.status_code == 200 else [])
    return rp


def same_site(host, domain):
    return bool(host) and (host == domain or host.endswith("." + domain) or domain.endswith("." + host))


def pick_links(base, links, domain):
    """Choose at most one page of each kind, preferring the shortest URL."""
    found = {}
    for link in links:
        try:
            url = urldefrag(urljoin(base, link))[0]
            parts = urlsplit(url)
        except ValueError:
            continue
        if (parts.scheme not in ("http", "https") or not same_site(db.host_of(url), domain)
                or url.rstrip("/") == base.rstrip("/")):
            continue
        where = (parts.hostname or "").split(".")[0] + parts.path.lower()
        kind = next((k for k, rx in KINDS if re.search(rx, where)), None)
        if kind and (kind not in found or len(url) < len(found[kind])):
            found[kind] = url
    return [(k, found[k]) for k, _ in KINDS if k in found][:MAX_PAGES - 1]


def owns_board(slug, *names):
    """Sites also link to other companies' job boards, so the board name must resemble this company."""
    def flat(s):
        return re.sub(r"[^a-z0-9]", "", unquote(s or "").lower())
    slug = flat(slug)
    return any(slug == n or (min(len(slug), len(n)) >= 4 and (slug in n or n in slug)) for n in map(flat, names) if n)


def extract(markup, page, domain, name=""):
    """Yield (kind, value, detail) signals that are literally present in the page."""
    blob = html.unescape(markup)
    for e in {m.lower() for m in EMAIL_RE.findall(" ".join([*page.chunks, *map(unquote, page.links)]))}:
        if same_site(e.split("@")[1], domain):
            yield "email", e, ""
    for link in page.links:
        host = db.host_of(link) if "://" in link else None
        if not host:
            continue
        path = [p for p in urlsplit(link).path.split("/") if p]
        if host == "github.com" and path and path[0] not in ("features", "sponsors", "login", "apps", "marketplace", "orgs"):
            yield "github", f"https://github.com/{path[0]}", ""
        elif host.endswith("linkedin.com") and path[:1] == ["company"] and len(path) > 1:
            yield "linkedin", f"https://www.linkedin.com/company/{path[1]}", ""
        elif host in ("x.com", "twitter.com") and len(path) == 1 and path[0] not in ("share", "home", "intent"):
            yield "x", f"https://x.com/{path[0]}", ""
        elif host in ("discord.gg", "discord.com"):
            yield "community", link, ""
    for name, rx in ATS.items():
        for board in set(re.findall(rx, blob)) - {"embed"}:
            if owns_board(board, name, domain.rsplit(".", 1)[0]):
                yield "ats", f"{name}:{board}", ""
    for name, rx in TECH.items():
        if re.search(rx, markup):
            yield "website_tech", name, ""


def ats_jobs(http, board):
    name, slug = board.split(":", 1)
    if name == "greenhouse":
        for j in http.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs").json().get("jobs", []):
            yield j["title"], j["location"]["name"], j["absolute_url"]
    elif name == "lever":
        for j in http.get(f"https://api.lever.co/v0/postings/{slug}?mode=json").json():
            yield j["text"], j.get("categories", {}).get("location") or "", j["hostedUrl"]
    else:
        for j in http.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}").json().get("jobs", []):
            yield j["title"], (j.get("location") or "") + (" (remote)" if j.get("isRemote") else ""), j["jobUrl"]


def yc_page(http, url):
    """Founders and jobs from the company's public YC profile."""
    _, markup = fetch(http, url)
    m = re.search(r'data-page="([^"]+)"', markup)
    if not m:
        return
    props = json.loads(html.unescape(m[1]))["props"]
    for f in props["company"].get("founders") or []:
        if f.get("is_active") and f.get("full_name"):
            yield "person", f["full_name"], f.get("title") or "Founder", url
    for j in props.get("jobPostings") or []:
        detail = " · ".join(filter(None, (j.get("location"), j.get("salaryRange"), j.get("minExperience"))))
        yield "job", j["title"], detail, urljoin(url, j["url"])


def scan_company(company, yc_url=None):
    """Network only, no database. Returns (pages, signals, error)."""
    pages, signals, error = [], {}, None

    def add(kind, value, detail, source):
        signals.setdefault((kind, value), (detail, source))

    with client() as http:
        http.timeout = httpx.Timeout(12)
        rules = {}

        def allowed(url):
            root = "{0.scheme}://{0.netloc}".format(urlsplit(url))
            if root not in rules:
                rules[root] = robots(http, root)
            return rules[root].can_fetch(UA, url)

        try:
            start = company["website"] if "://" in company["website"] else "https://" + company["website"]
            if not allowed(start):
                raise ValueError("robots.txt disallows")
            home, markup = fetch(http, start)
            first = Page(markup)
            todo = [("home", home, markup, first)]
            domain = db.host_of(home) or company["domain"]
            for kind, url in pick_links(home, first.links, domain):
                try:
                    if allowed(url):
                        time.sleep(0.3)
                        final, m = fetch(http, url)
                        todo.append((kind, final, m, Page(m)))
                except (httpx.HTTPError, ValueError):
                    continue
            for kind, url, m, page in todo:
                pages.append((url, kind, page.title.strip()[:300], page.text[:60000]))
                for s in extract(m, page, domain, company["name"]):
                    add(*s, url)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
            error = f"{type(e).__name__}: {e}"[:200]
        for board in [v for k, v in signals if k == "ats"]:
            try:
                for title, where, url in ats_jobs(http, board):
                    add("job", title, where, url)
            except (httpx.HTTPError, ValueError, KeyError, AttributeError, TypeError):
                pass
        if yc_url:
            try:
                for kind, value, detail, url in yc_page(http, yc_url):
                    add(kind, value, detail, url)
            except (httpx.HTTPError, ValueError, KeyError):
                pass
    return pages, signals, error


def save(con, cid, pages, signals, error):
    t = db.now()
    with con:
        for url, kind, title, text in pages:
            digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
            con.execute("""INSERT INTO pages(company_id,url,kind,title,text,hash,fetched_at,changed_at)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(company_id,url) DO UPDATE SET fetched_at=excluded.fetched_at,
                changed_at=CASE WHEN hash=excluded.hash THEN changed_at ELSE excluded.changed_at END,
                title=excluded.title, text=excluded.text, hash=excluded.hash""",
                        (cid, url, kind, title, text, digest, t, t))
        if not error:
            con.execute("DELETE FROM signals WHERE company_id=?", (cid,))  # drop closed jobs, old contacts
        for (kind, value), (detail, source) in signals.items():
            con.execute("""INSERT INTO signals(company_id,kind,value,detail,source_url,seen_at) VALUES(?,?,?,?,?,?)
                ON CONFLICT(company_id,kind,value) DO UPDATE SET detail=excluded.detail,
                source_url=excluded.source_url, seen_at=excluded.seen_at""", (cid, kind, value, detail, source, t))
        con.execute("UPDATE companies SET scanned_at=?, scan_error=? WHERE id=?", (t, error, cid))


def save_page(con, domain, url):
    """Keep one extra public page (job post, issue, article) as evidence for a study."""
    row = con.execute("SELECT id FROM companies WHERE key=?", (domain,)).fetchone()
    if not row:
        raise SystemExit(f"unknown company: {domain}")
    with client() as http:
        if not robots(http, "{0.scheme}://{0.netloc}".format(urlsplit(url))).can_fetch(UA, url):
            raise SystemExit(f"robots.txt disallows {url}")
        final, markup = fetch(http, url)
    page, t = Page(markup), db.now()
    text = page.text[:60000]
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    with con:
        con.execute("""INSERT OR REPLACE INTO pages(company_id,url,kind,title,text,hash,fetched_at,changed_at)
            VALUES(?,?,'evidence',?,?,?,?,?)""", (row["id"], final, page.title.strip()[:300], text, digest, t, t))
    print(f"saved {final} ({len(text)} characters)")


def run(con, limit=100, domain=None, workers=16, stale_days=None):
    if domain:
        where, args = "domain=?", [domain]
    elif stale_days:  # read again, to notice new jobs and changes
        where = "domain IS NOT NULL AND status<>'skip' AND julianday(scanned_at) < julianday('now') - ?"
        args = [stale_days]
    else:
        where, args = "domain IS NOT NULL AND scanned_at IS NULL AND status<>'skip'", []
    # Take turns between sources, so one big source (YC) cannot push agencies and small shops to the back.
    rows = con.execute(f"""SELECT *, (SELECT url FROM sources s WHERE s.company_id=c.id AND source='yc') yc_url
        FROM companies c WHERE {where} ORDER BY (status='interesting') DESC, ROW_NUMBER() OVER (
            PARTITION BY (SELECT MIN(source) FROM sources s WHERE s.company_id=c.id)
            ORDER BY remote+hiring DESC, COALESCE(team_size,20)>100, (id*7919)%10007) LIMIT ?""", (*args, limit)).fetchall()
    ok = 0
    with ThreadPoolExecutor(workers) as pool:
        jobs = {pool.submit(scan_company, dict(r), r["yc_url"]): r["id"] for r in rows}
        for job in as_completed(jobs):
            try:
                result = job.result()
            except Exception as e:  # one broken site must not stop the batch
                result = ([], {}, f"{type(e).__name__}: {e}"[:200])
            save(con, jobs[job], *result)
            ok += result[2] is None
    print(f"scanned {len(rows)}: {ok} ok, {len(rows) - ok} unreachable or blocked")
