"""Read a company's own public website and record what is there. Obeys robots.txt."""
import hashlib
import html
import json
import re
import time
import unicodedata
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
MAX_JOBS = 25
CAREERS = re.compile(r"careers?\b|\bjobs\b|vacanc|open (?:roles|positions)|join (?:our|the) (?:\w+ )?team|work with us|we.re hiring", re.I)
JOB_PATH = re.compile(r"/(?:careers?|jobs?|vacanc(?:y|ies)|positions?|openings?|roles?|opportunities)/[^/]+", re.I)
NOT_A_JOB = re.compile(r"general[- ]application|/apply/?$|/(?:page|category|tag|department|location)s?/|privacy|terms|benefits|culture|\.(?:pdf|png|jpe?g|webp|svg|js|css)$", re.I)
JOB_WORDS = re.compile(r"responsibilit|requirement|qualification|what you.ll do|about the role|job description|years of experience", re.I)
MAX_PRODUCTS = 8
# Single products, or else finished work, or else services. The first group is what a company builds most plainly.
PRODUCT_PATHS = [re.compile(rf"^(?:/[a-z]{{2}}(?:-[a-z]{{2}})?)?/(?:{x})/([^/]+)/?$", re.I) for x in (
    "(?:our-)?products?|platform|apps", "(?:our-)?(?:projects?|portfolio|work)|case-stud(?:y|ies)", "(?:our-)?(?:solutions?|services?)|features?")]
NOT_A_PRODUCT = re.compile(r"^(?:\d+|all|page|index|overview|category|tag|pricing|contact|demo|login|sign-?up|search|faq|case-stud(?:y|ies)|portfolio)(?:\.\w+)?$|\.(?:pdf|png|jpe?g|webp|svg|zip)$", re.I)
VAGUE_LABEL = re.compile(r"\b(?:more|view|see|read|explore|details|discover|visit|click|get started|case study|try|demo|book|go to|check|back to|skip to|scroll)\b|[→>]", re.I)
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
        self.labels, self._link = {}, None  # the words on each link
        self.about = ""  # the site's own one-sentence summary, written for search engines
        self.feed(markup)
        lines = (re.sub(r"\s+", " ", x).strip() for x in "".join(self.out).split("\n"))
        self.text = "\n".join(x for x in lines if x)

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag == "title" and not self._skip:
            self._title = True
        elif tag == "meta" and not self.about:
            a = dict(attrs)
            if (a.get("name") or a.get("property") or "").lower() in ("description", "og:description"):
                self.about = re.sub(r"\s+", " ", a.get("content") or "").strip()[:400]
        elif tag == "a" and (href := dict(attrs).get("href")):
            self.links.append(href.strip())
            self._link = href.strip()
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self._skip = max(0, self._skip - 1)
        elif tag == "title":
            self._title = False
        elif tag == "a":
            self._link = None
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self._title:
            self.title += data
        elif not self._skip:
            self.out.append(data)
            self.chunks.append(data)
            if self._link:
                self.labels[self._link] = (self.labels.get(self._link, "") + " " + data.strip()).strip()[:200]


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


def pick_links(base, links, domain, labels=None):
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
        label = (labels or {}).get(link, "")
        if len(label) < 40 and CAREERS.search(label):
            kind = "careers"  # some sites keep their jobs at an address such as /team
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


def plain_letters(s):
    """Job titles are sometimes written in fancy Unicode letters, which nobody can search for."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", html.unescape(s))).strip(" -–|:")


def structured_jobs(markup):
    """(title, place) of every job the page declares for search engines."""
    for block in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', markup, re.S | re.I):
        try:
            todo = [json.loads(block)]
        except ValueError:
            continue
        while todo:
            x = todo.pop()
            if isinstance(x, list):
                todo += x
            elif isinstance(x, dict):
                if x.get("@type") == "JobPosting" and isinstance(x.get("title"), str):
                    if "" < str(x.get("validThrough") or "")[:10] < db.now()[:10]:
                        continue  # too late to apply
                    place = x.get("jobLocation")
                    place = place[0] if isinstance(place, list) and place else place
                    place = place.get("address") if isinstance(place, dict) else None
                    city = place.get("addressLocality") if isinstance(place, dict) else place
                    posted = str(x.get("datePosted") or "")[:10]
                    yield plain_letters(x["title"]), " · ".join(filter(None, (
                        city.strip() if isinstance(city, str) else "", posted and f"posted {posted}")))
                else:
                    todo += [v for v in x.values() if isinstance(v, (dict, list))]


MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")


def too_late(text):
    """True when the text states a deadline that has passed. A date it cannot read counts as open."""
    m = re.search(r"(?:deadline|closing date|apply (?:before|by))(.*)", text, re.I | re.S)
    if not m:
        return False
    if d := re.search(r"\b(20\d\d)[-/.](\d{1,2})[-/.](\d{1,2})", m[1]):
        year, month, day = map(int, d.groups())
    else:
        name = re.search(rf"\b({'|'.join(MONTHS)})[a-z]*", m[1], re.I)
        year, day = re.search(r"\b20\d\d\b", m[1]), re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\b", m[1])
        if not (name and year and day):
            return False
        year, month, day = int(year[0]), MONTHS.index(name[1].lower()) + 1, int(day[1])
    return f"{year}-{month:0>2}-{day:0>2}" < db.now()[:10]


def job_links(url, page, domain, elsewhere=()):
    """Links on a careers page that may be single jobs: {address: looks like a job address}.
    Links that are also on the home page (elsewhere) are only the site's menu."""
    menu = {urldefrag(x)[0].rstrip("/") for x in elsewhere}
    here = urlsplit(url).path.rstrip("/")
    out = {}
    for link in page.links:
        try:
            target = urldefrag(urljoin(url, link))[0].split("?")[0]
            path = unquote(urlsplit(target).path)
        except ValueError:
            continue
        if (same_site(db.host_of(target), domain) and not NOT_A_JOB.search(path) and path.strip("/") and path.rstrip("/") != here):
            sure = bool((here and path.startswith(unquote(here) + "/")) or JOB_PATH.search(path))
            if sure or target.rstrip("/") not in menu:
                out.setdefault(target.rstrip("/"), sure)
    return dict(sorted(out.items(), key=lambda x: not x[1])[:MAX_JOBS])


def job_on_page(url, markup, sure=True):
    """(title, place and date) when the page describes one job, or None."""
    declared = list(structured_jobs(markup))
    if len(declared) == 1:
        return declared[0]
    page = Page(markup)
    text = unicodedata.normalize("NFKC", page.text)
    if len({w.lower() for w in JOB_WORDS.findall(text)}) < (1 if sure else 2):
        return None
    date = re.search(r"(?:posted|deadline|closing date|apply (?:before|by))\b[^\n]{0,40}\n?[^\n]{0,40}?\b20\d\d\b(?:[-/.]\d{1,2}[-/.]\d{1,2})?", text, re.I)
    if date and too_late(date[0]):
        return None  # too late to apply
    title = plain_letters(re.split(r"\s[|–—·-]\s", page.title.strip())[0])
    if not title or CAREERS.search(title) or len(title) > 120:  # a general title: use the address instead
        title = plain_letters(re.sub(r"[-_]+", " ", unquote(url.rstrip("/").rsplit("/", 1)[1]))).capitalize()
    return title, re.sub(r"\s+", " ", date[0]).replace(" | ", " ") if date else ""


def product_links(pages, domain):
    """(kind, {address: (name, is it only guessed from the address)}) of what the (url, page) pairs link to.
    The kind is "product", or "project" for finished work and customer stories."""
    groups = [{} for _ in PRODUCT_PATHS]
    for base, page in pages:
        for link in page.links:
            try:
                target = urldefrag(urljoin(base, link))[0].split("?")[0].rstrip("/")
                path = unquote(urlsplit(target).path)
            except ValueError:
                continue
            for group, rx in zip(groups, PRODUCT_PATHS):
                m = rx.match(path)
                if not m or NOT_A_PRODUCT.search(m[1]) or not same_site(db.host_of(target), domain):
                    continue
                label = re.sub(r"\s+", " ", page.labels.get(link, "")).strip()
                label = re.sub(r"^(.{2,}?)(?: \1)+(?: .*)?$", r"\1", label)  # the same link in the menu and the page
                good = 2 <= len(label) <= 45 and not VAGUE_LABEL.search(label)
                name = plain_letters(label if good else re.sub(r"[-_]+", " ", re.sub(r"\.\w+$", "", m[1])))
                if good or target not in group:
                    group[target] = name[:1].upper() + name[1:], not good
    n = next((i for i, g in enumerate(groups) if g), 0)
    return "project" if n == 1 else "product", dict(list(groups[n].items())[:MAX_PRODUCTS])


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
            if any(rx.match(urlsplit(start).path) for rx in PRODUCT_PATHS):
                start = urljoin(start, "/")  # a directory linked to one product, not to the company
            if not allowed(start):
                raise ValueError("robots.txt disallows")
            home, markup = fetch(http, start)
            first = Page(markup)
            todo = [("home", home, markup, first)]
            domain = db.host_of(home) or company["domain"]
            for kind, url in pick_links(home, first.links, domain, first.labels):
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
        if not error:
            if len(first.about) >= 30:
                add("summary", first.about, "", home)
            seen = {p.about for _, _, _, p in todo}  # a sentence repeated on every page says nothing about one product
            made, found = product_links([(u, p) for k, u, _, p in todo if k in ("home", "product")], domain)
            for target, (name, guessed) in found.items():
                about = ""
                try:
                    if allowed(target):
                        time.sleep(0.3)
                        page = Page(fetch(http, target)[1])
                        about = page.about
                        title = plain_letters(re.split(r"\s[|–—·-]\s|: ", page.title.strip())[0])
                        if guessed and 2 <= len(title) <= 45 and set(title.lower().split()) & set(name.lower().split()):
                            name = title  # its own spelling
                except (httpx.HTTPError, ValueError):
                    pass
                add(made, name, "" if about in seen else about, target)
                seen.add(about)
        if not error and not any(k == "ats" for k, _ in signals):
            for kind, url, m, page in todo:
                if kind != "careers":
                    continue
                for title, place in structured_jobs(m):
                    add("job", title, place, url)
                for target, sure in job_links(url, page, domain, [urljoin(home, x) for x in first.links if not x.startswith("javascript")]).items():
                    try:
                        if allowed(target):
                            time.sleep(0.3)
                            final, m2 = fetch(http, target)
                            if job := job_on_page(target, m2, sure):
                                add("job", *job, final)
                    except (httpx.HTTPError, ValueError):
                        continue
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


SAVE_PAGE = """INSERT INTO pages(company_id,url,kind,title,text,hash,fetched_at,changed_at)
    VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(company_id,url) DO UPDATE SET fetched_at=excluded.fetched_at,
    changed_at=CASE WHEN pages.hash=excluded.hash THEN pages.changed_at ELSE excluded.changed_at END,
    kind=excluded.kind, title=excluded.title, text=excluded.text, hash=excluded.hash"""


def page_row(cid, url, kind, title, text, t):
    text = db.clean(text)
    return cid, db.clean(url), kind, db.clean(title), text, hashlib.sha256(text.encode()).hexdigest(), t, t


def save(con, cid, pages, signals, error):
    t = db.now()
    with con.pipeline(), con.transaction():  # one trip to the database for the whole company
        for url, kind, title, text in pages:
            con.execute(SAVE_PAGE, page_row(cid, url, kind, title, text, t))
        if not error:
            # Drop closed jobs and old contacts, but keep a LinkedIn page that came from a directory or from you.
            # Jobs read from HaHuJobs are renewed by discover.py.
            con.execute("""DELETE FROM signals WHERE company_id=%s AND kind<>'linkedin'
                AND NOT (kind='job' AND source_url LIKE 'https://hahu.jobs/%%')""", (cid,))
        for (kind, value), (detail, source) in signals.items():
            con.execute("""INSERT INTO signals(company_id,kind,value,detail,source_url,seen_at) VALUES(%s,%s,%s,%s,%s,%s)
                ON CONFLICT(company_id,kind,value) DO UPDATE SET detail=excluded.detail,
                source_url=excluded.source_url, seen_at=excluded.seen_at""",
                        (cid, kind, db.clean(value), db.clean(detail or ""), db.clean(source), t))
        con.execute("UPDATE companies SET scanned_at=%s, scan_error=%s, hiring=GREATEST(hiring,%s) WHERE id=%s",
                    (t, db.clean(error), int(any(k == "job" for k, _ in signals)), cid))


def save_page(con, domain, url):
    """Keep one extra public page (job post, issue, article) as evidence for a study."""
    row = con.execute("SELECT id FROM companies WHERE key=%s", (domain,)).fetchone()
    if not row:
        raise SystemExit(f"unknown company: {domain}")
    with client() as http:
        if not robots(http, "{0.scheme}://{0.netloc}".format(urlsplit(url))).can_fetch(UA, url):
            raise SystemExit(f"robots.txt disallows {url}")
        final, markup = fetch(http, url)
    page = Page(markup)
    text = page.text[:60000]
    con.execute(SAVE_PAGE, page_row(row["id"], final, "evidence", page.title.strip()[:300], text, db.now()))
    print(f"saved {final} ({len(text)} characters)")


def run(con, limit=100, domain=None, workers=16, stale_days=None, source=None, ethiopian=False):
    if domain:
        where, args = "domain=%s", [domain]
    elif ethiopian:  # read again, whether or not they were read before
        where, args = f"domain IS NOT NULL AND status<>'skip' AND COALESCE(scan_error,'') NOT LIKE '%%getaddrinfo%%' AND {db.IN_ETHIOPIA}", []
    elif stale_days:  # read again, to notice new jobs and changes
        where = "domain IS NOT NULL AND status<>'skip' AND scanned_at < %s"
        args = [db.ago(stale_days)]
    else:
        where, args = "domain IS NOT NULL AND scanned_at IS NULL AND status<>'skip'", []
    if source:
        where += " AND EXISTS(SELECT 1 FROM sources s WHERE s.company_id=c.id AND s.source=%s)"
        args.append(source)
    # Take turns between sources, so one big source (YC) cannot push agencies and small shops to the back.
    rows = con.execute(f"""SELECT *, (SELECT url FROM sources s WHERE s.company_id=c.id AND source='yc') yc_url
        FROM companies c WHERE {where} ORDER BY (status='interesting') DESC, ROW_NUMBER() OVER (
            PARTITION BY (SELECT MIN(source) FROM sources s WHERE s.company_id=c.id)
            ORDER BY remote+hiring DESC, COALESCE(team_size,20)>100, (id*7919)%%10007) LIMIT %s""", (*args, limit)).fetchall()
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
