"""Find companies. Every source works without an account or API key."""
import html
import io
import json
import re
import tarfile
from concurrent.futures import ThreadPoolExecutor

import httpx

from . import db

UA = "Mozilla/5.0 (compatible; CompanyRadar/0.1; personal research)"
YC = "https://yc-oss.github.io/api/companies/all.json"
HN = "https://hn.algolia.com/api/v1/"
URL_RE = re.compile(r"https?://[^\s<>\"')\]|]+")


def client():
    return httpx.Client(headers={"User-Agent": UA}, timeout=60, follow_redirects=True)


def get_json(http, url, **params):
    r = http.get(url, params=params or None)
    r.raise_for_status()
    return r.json()


def yc_rows(companies):
    for c in companies:
        if c.get("status") != "Active":
            continue
        yield dict(name=c["name"], source="yc", external_id=str(c["id"]), source_url=c["url"],
                   website=c.get("website"), one_liner=c.get("one_liner"),
                   description=c.get("long_description"), team_size=c.get("team_size") or None,
                   location=c.get("all_locations"), industry=c.get("subindustry") or c.get("industry"),
                   stage=" ".join(filter(None, ("YC", c.get("batch")))), hiring=int(bool(c.get("isHiring"))),
                   remote=int(any("Remote" in r for r in c.get("regions") or [])))


def plain(markup):
    text = re.sub(r"<p>|<br\s*/?>", "\n", markup or "")
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def parse_hn_post(item):
    """Hiring posts conventionally start 'Company | Role | Location | ...'. Others are skipped."""
    text = plain(item.get("text"))
    head = text.split("\n")[0]
    if "|" not in head:
        return None
    name = re.sub(r"\(.*?\)|https?://\S+", "", head.split("|")[0]).strip(" -:,")
    if not 1 < len(name) <= 60:
        return None
    domain = next(filter(None, map(db.domain_of, URL_RE.findall(text))), None)
    return dict(name=name, source="hn_hiring", external_id=str(item["id"]),
                source_url=f"https://news.ycombinator.com/item?id={item['id']}",
                website=domain and f"https://{domain}", excerpt=text[:6000],
                one_liner=head[:300], hiring=1, remote=int(bool(re.search(r"\bremote\b", head, re.I))))


def hn_hiring(http, months=6):
    hits = get_json(http, HN + "search_by_date", tags="story,author_whoishiring", hitsPerPage=months * 3 + 3)["hits"]
    threads = [h["objectID"] for h in hits if "who is hiring" in h["title"].lower()][:months]
    with ThreadPoolExecutor(3) as pool:
        for thread in pool.map(lambda i: get_json(http, f"{HN}items/{i}"), threads):
            yield from filter(None, map(parse_hn_post, thread["children"]))


def show_hn(http):
    """Product launches by small teams. Includes hobby projects, so treat these as leads."""
    data = get_json(http, HN + "search_by_date", tags="show_hn", numericFilters="points>=50", hitsPerPage=1000)
    for h in data["hits"]:
        host = db.domain_of(h.get("url"))
        if not host:
            continue
        title = re.sub(r"^Show HN:\s*", "", h["title"])
        name = re.split(r"\s+[–—-]\s+|,|:", title)[0].strip()
        yield dict(name=name if 1 < len(name) <= 40 else host, source="show_hn", external_id=h["objectID"],
                   source_url=f"https://news.ycombinator.com/item?id={h['objectID']}",
                   website=h["url"], one_liner=title, excerpt=title)


AGENCIES = "https://aiagentsdirectory.com/agency"
N8N = "https://experts.n8n.io/"
REMOTE_LIST = "https://codeload.github.com/remoteintech/remote-jobs/tar.gz/refs/heads/main"


def parse_agencies(markup):
    """The directory reserves website links for verified listings, so we do not take them; resolve.py finds sites."""
    data = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', markup, re.S)
    todo, seen = [json.loads(data[1])] if data else [], set()
    while todo:
        a = todo.pop()
        if isinstance(a, (dict, list)):
            todo.extend(a.values() if isinstance(a, dict) else a)
        if not isinstance(a, dict) or "employeeCount" not in a or not a.get("slug") or not a.get("name") or a["slug"] in seen:
            continue
        seen.add(a["slug"])
        size = re.findall(r"\d+", str(a.get("employeeCount") or "").replace(",", ""))
        li = a.get("linkedinUrl") or ""
        yield dict(name=a["name"].strip(), source="ai_agencies", external_id=a["slug"],
                   source_url=f"{AGENCIES}/{a['slug']}", one_liner=a.get("shortDescription"),
                   description=a.get("description"), team_size=int(size[-1]) if size else None,
                   team_range=a.get("employeeCount"), industry="Agency: " + ", ".join(
                       s["name"] for s in (a.get("services") or [])[:4] if isinstance(s, dict) and s.get("name")),
                   linkedin=li if "linkedin.com/company/" in li else None)


def n8n_partners(http):
    r = http.get(N8N + "sitemap.xml")
    r.raise_for_status()
    urls = sorted(set(re.findall(r"https://experts\.n8n\.io/partner/[\w-]+", r.text)))

    def one(url):
        page = http.get(url).text
        title = re.search(r'property="og:title" content="([^"|]+)\|', page)
        name = html.unescape(title[1]).strip(" #.") if title else url.rsplit("/", 1)[1].replace("-", " ").title()
        return dict(name=name, source="n8n_partners", external_id=url.rsplit("/", 1)[1], source_url=url,
                    one_liner="Certified n8n automation partner", industry="Agency: automation")

    with ThreadPoolExecutor(4) as pool:
        yield from pool.map(one, urls)


def parse_remote_company(slug, text):
    head, _, body = text.removeprefix("---").partition("\n---")

    def field(key):
        m = re.search(rf"^{key}:[ ]*(.+)$", head, re.M)
        return m[1].strip().strip("\"'") if m else None

    if not field("title"):
        return None
    blurb = re.search(r"## Company blurb\s+(.+?)(?=\n## |\Z)", body, re.S)
    about = re.sub(r"(?m)^#+ .*$|[>*_]|\[([^\]]*)\]\([^)]*\)", r"\1", blurb[1]).strip() if blurb else None
    return dict(name=field("title"), source="remote_companies", external_id=slug,
                source_url=f"https://github.com/remoteintech/remote-jobs/blob/main/src/companies/{slug}.md",
                website=field("website"), one_liner=about.split("\n")[0][:300] if about else None, description=about,
                team_range=field("company_size"), location=f"hiring region: {field('region') or 'not stated'}",
                remote=int((field("remote_policy") or "") in ("fully-remote", "remote-first", "remote-friendly")),
                excerpt=body.strip()[:6000])


def remote_companies(http):
    r = http.get(REMOTE_LIST)
    r.raise_for_status()
    with tarfile.open(fileobj=io.BytesIO(r.content)) as tar:  # read in memory, nothing is unpacked to disk
        for m in tar:
            if m.isfile() and "/src/companies/" in m.name and m.name.endswith(".md"):
                row = parse_remote_company(m.name.rsplit("/", 1)[1][:-3], tar.extractfile(m).read().decode("utf-8", "replace"))
                if row:
                    yield row


def agencies(http):
    r = http.get(AGENCIES)
    r.raise_for_status()
    return parse_agencies(r.text)


def run(con):
    with client() as http:
        sources = {"yc": lambda: list(yc_rows(get_json(http, YC))),
                   "hn_hiring": lambda: list(hn_hiring(http)), "show_hn": lambda: list(show_hn(http)),
                   "ai_agencies": lambda: list(agencies(http)), "n8n_partners": lambda: list(n8n_partners(http)),
                   "remote_companies": lambda: list(remote_companies(http))}
        with ThreadPoolExecutor(6) as pool:
            jobs = {name: pool.submit(fn) for name, fn in sources.items()}
        for name, job in jobs.items():
            try:
                rows = job.result()
            except (httpx.HTTPError, KeyError, ValueError, tarfile.TarError) as e:
                print(f"{name}: FAILED {type(e).__name__}: {e}")
                continue
            if not rows:
                print(f"{name}: WARNING returned nothing, its page format may have changed")
            with con:
                new = sum(db.upsert(con, **r) for r in rows)
            print(f"{name}: {len(rows)} found, {new} new companies")
