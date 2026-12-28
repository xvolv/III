"""Find companies. Every source works without an account or API key."""
import html
import io
import json
import re
import tarfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from psycopg.types.json import Jsonb

from . import db

UA = "Mozilla/5.0 (compatible; CompanyRadar/0.1; personal research)"
YET = "https://www.yet.et"
HAHU = "https://hahu.jobs"
MERKATO = "https://www.2merkato.com/directory/"
JICA = "https://www.jica.go.jp/english/our_work/thematic_issues/private/information/pdf/Startup_Ecosystem_Report_Summary_Ethiopia_2023_Final_compressed_compressed_version_for_digital.pdf"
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


def et_startups():
    """Startups mapped in Addis Ababa by JICA and Ethiopia's Ministry of Innovation and Technology (2023 report)."""
    for r in json.loads((Path(__file__).parent / "ethiopia_startups.json").read_text(encoding="utf-8")):
        url = r.get("url") or ""
        yield dict(name=r["name"], source="et_startups", external_id=r["name"].lower(), source_url=JICA,
                   website=url, industry=r.get("industry"), location="Addis Ababa, Ethiopia",
                   linkedin=url.split("?")[0] if "linkedin.com/company/" in url else None)


def et_linkedin():
    """Ethiopian tech companies and their LinkedIn pages, from BigPicture's free company dataset (2023 Q4, ODC-BY)."""
    for r in json.loads((Path(__file__).parent / "ethiopia_linkedin.json").read_text(encoding="utf-8")):
        page = "https://www.linkedin.com/" + r["handle"]
        yield dict(name=r["name"], source="et_linkedin", external_id=r["handle"], source_url=page, linkedin=page,
                   website=r.get("website"), industry=r.get("industry"), team_range=r.get("size"), location="Ethiopia")


def parse_yet(markup, url):
    data = [json.loads(x) for x in re.findall(r'<script type="application/ld\+json">(.*?)</script>', markup, re.S)]
    c = next((x for x in data if x.get("@type") == "Organization"), None)
    if not c:
        return None
    place = c.get("address") or {}
    founders = ", ".join(f["name"].strip() for f in c.get("founder") or [] if f.get("name"))
    links = re.findall(r"https://[a-z.]*linkedin\.com/company/[^\"/?]+", markup)
    return dict(name=c["name"].strip(), source="yet_et", external_id=url.strip("/").rsplit("/", 1)[1], source_url=url,
                website=c.get("url"), one_liner=c.get("description"),
                location=", ".join(filter(None, (place.get("addressLocality"), place.get("addressCountry")))),
                description=f"Founders: {founders}" if founders else None,
                linkedin=next((x for x in links if not x.endswith("/yet-ethiopia")), None))


def yet_et(http):
    r = http.get(YET + "/startups")
    r.raise_for_status()
    urls = [YET + path for path in sorted(set(re.findall(r'href="(/startups/[^"#?]+)"', r.text)))]
    with ThreadPoolExecutor(4) as pool:
        yield from filter(None, pool.map(lambda url: parse_yet(http.get(url).text, url), urls))


def parse_merkato(markup):
    for block in re.split(r'listing-summary[\w-]*">', markup)[1:]:
        link = re.search(r'<h4><a href="(/directory/(\d+)-[^"]*)"[^>]*>([^<]+)</a>', block)
        if not link:
            continue
        full = re.search(r'<img[^>]*alt="([^"]+)"', block)  # the heading is cut short when the name is long
        name = html.unescape(full[1] if full and link[3].rstrip().endswith("...") else link[3]).strip()
        site = re.search(r'<a href="(https?://[^"]+)"[^>]*><small>Visit Website', block)
        about = re.search(r'<div class="span9">(.*?)<h5', block, re.S)
        where = re.search(r'icon-map-marker"></i>([^<]+)<', block)
        yield dict(name=name, source="et_directory", external_id=link[2], source_url="https://www.2merkato.com" + link[1],
                   website=html.unescape(site[1]) if site else None, one_liner=plain(about[1]) if about else None,
                   location=html.unescape(where[1]).strip() if where else "Ethiopia")


def et_directory(http):
    def page(n):
        for _ in range(3):  # now and then the site answers with an empty list
            r = http.get(MERKATO + (f"page:{n}" if n > 1 else ""))
            r.raise_for_status()
            if "listing-summary" in r.text:
                return r.text
        print(f"et_directory: page {n} came back empty")
        return ""

    first = page(1)
    last = max(map(int, re.findall(r"/directory/page:(\d+)", first)), default=1)
    with ThreadPoolExecutor(3) as pool:
        for markup in [first, *pool.map(page, range(2, last + 1))]:
            yield from parse_merkato(markup)


def parse_hahu(markup):
    """Employers with open jobs on a HaHuJobs page, each with its jobs. The job board states the real employer."""
    rows = {}
    for block in re.split(r'itemtype="https?://schema\.org/JobPosting"', markup)[1:]:
        def prop(name):
            m = re.search(rf'itemprop="{name}"[^>]*>\s*(?:<[^>]+>\s*)*([^<]+)', block)
            return html.unescape(m[1]).strip() if m else ""

        company, title, link = prop("hiringOrganization"), prop("title"), re.search(r'href="(/jobs/[0-9a-f]+)"', block)
        until = prop("validThrough")[:10]
        if not (company and title and link) or "" < until < db.now()[:10]:
            continue
        page = re.search(r'href="(/companies/[\w-]+)"', block)
        row = rows.setdefault(company.lower(), dict(
            name=company, source="hahu_jobs", external_id=company.lower()[:120], location="Ethiopia", hiring=1,
            source_url=HAHU + (page or link)[1], jobs={}))
        detail = [prop("jobLocation"), f"posted {prop('datePosted')[:10]}" if prop("datePosted") else "", f"apply by {until}" if until else ""]
        row["jobs"][title[:120]] = (" · ".join(filter(None, detail)), HAHU + link[1])
    return list(rows.values())


def hahu_jobs(http):
    """Employers in Ethiopia looking for software and IT people now."""
    home = http.get(HAHU + "/")
    home.raise_for_status()
    ict = next((path for path, label in re.findall(r'href="(/jobs\?sid=[\w-]+)[^"]*"[^>]*>(.*?)</a>', home.text, re.S)
                if re.match(r"ICT\s*\d", plain(label).strip())), None)
    if not ict:
        raise ValueError("the ICT section was not found")
    r = http.get(HAHU + ict)
    r.raise_for_status()
    return parse_hahu(r.text)


def save_jobs(con, rows):
    """Replace the jobs read from HaHuJobs last time with today's."""
    t = db.now()
    with con.transaction():
        before = [r[0] for r in con.execute(
            "DELETE FROM signals WHERE kind='job' AND source_url LIKE 'https://hahu.jobs/%' RETURNING company_id")]
        jobs = [dict(source=r["external_id"], value=db.clean(title), detail=db.clean(detail), source_url=url)
                for r in rows for title, (detail, url) in r["jobs"].items()]
        con.execute("""INSERT INTO signals(company_id,kind,value,detail,source_url,seen_at)
            SELECT s.company_id,'job',x.value,x.detail,x.source_url,%s
            FROM jsonb_to_recordset(%s) x(source text, value text, detail text, source_url text)
            JOIN sources s ON s.source='hahu_jobs' AND s.external_id=x.source ON CONFLICT DO NOTHING""", (t, Jsonb(jobs)))
        con.execute("""UPDATE companies c SET hiring=0 WHERE id=ANY(%s)
            AND NOT EXISTS(SELECT 1 FROM signals g WHERE g.company_id=c.id AND g.kind='job')
            AND NOT EXISTS(SELECT 1 FROM sources s WHERE s.company_id=c.id AND s.source IN ('yc','hn_hiring'))""", (before,))


def same_name(name):
    """A name without its legal form, so that 'Alta Computec PLC' and 'ALTA Computec' are one company."""
    name = re.sub(r"\bs\s*\.\s*c\b\.?", " ", name.lower())
    name = re.sub(r"\b(p\.?l\.?c|share company|pvt|private limited company|ltd|limited|inc|llc)\b\.?", " ", name)
    return re.sub(r"[\W_]+", "", name)


def match_known(con, rows):
    """Join each row to the Ethiopian company we already have under the same name, unless both have a website:
    then only the website decides."""
    known = {}
    for r in con.execute(f"""SELECT c.key, c.name, s.name other FROM companies c LEFT JOIN sources s ON s.company_id=c.id
            WHERE {db.IN_ETHIOPIA} ORDER BY c.domain IS NULL, c.id""", []):
        for name in (r["name"], r["other"]):
            if name and same_name(name):
                known.setdefault(same_name(name), r["key"])
    for row in rows:
        key = known.get(same_name(row["name"]))
        if key and (key.startswith("name:") or not db.domain_of(row.get("website"))):
            row["key"] = key


def agencies(http):
    r = http.get(AGENCIES)
    r.raise_for_status()
    return parse_agencies(r.text)


def run(con, only=None):
    from . import resolve  # it imports this module
    with client() as http:
        sources = {"yc": lambda: list(yc_rows(get_json(http, YC))),
                   "hn_hiring": lambda: list(hn_hiring(http)), "show_hn": lambda: list(show_hn(http)),
                   "ai_agencies": lambda: list(agencies(http)), "n8n_partners": lambda: list(n8n_partners(http)),
                   "remote_companies": lambda: list(remote_companies(http)),
                   "et_startups": lambda: list(et_startups()), "et_directory": lambda: list(et_directory(http)),
                   "yet_et": lambda: list(yet_et(http)),
                   "hahu_jobs": lambda: hahu_jobs(http), "et_linkedin": lambda: list(et_linkedin())}
        if only:
            sources = {only: sources[only]}
        elif con.execute("SELECT 1 FROM sources WHERE source='et_directory' AND seen_at > %s LIMIT 1", (db.ago(6),)).fetchone():
            del sources["et_directory"]  # a small, slow website: once a week is enough
            print("et_directory: read less than a week ago")
        with ThreadPoolExecutor(len(sources)) as pool:
            jobs = {name: pool.submit(fn) for name, fn in sources.items()}
        for name, job in jobs.items():
            try:
                rows = job.result()
            except (httpx.HTTPError, KeyError, ValueError, tarfile.TarError) as e:
                print(f"{name}: FAILED {type(e).__name__}: {e}")
                continue
            if not rows:
                print(f"{name}: WARNING returned nothing, its page format may have changed")
            if name in ("hahu_jobs", "et_linkedin"):
                match_known(con, rows)
            new = db.upsert_many(con, [{k: v for k, v in r.items() if k != "jobs"} for r in rows])
            for r in rows:  # a company known only by name now has a website
                if r.get("key", "").startswith("name:") and (domain := db.domain_of(r.get("website"))):
                    if cid := con.execute("SELECT id FROM companies WHERE key=%s", (r["key"],)).fetchone():
                        resolve.attach(con, cid[0], domain)
            if name == "hahu_jobs" and rows:
                save_jobs(con, rows)
            print(f"{name}: {len(rows)} found, {new} new companies")
