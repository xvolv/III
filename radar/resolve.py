"""Find the website of companies known only by name, and add companies by hand."""
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlsplit

import httpx

from . import db, logos, scan
from .discover import UA, client

TLDS = ("com", "ai", "io", "co", "dev", "agency")
PARKED = re.compile(r"for sale|buy this domain|domain (?:name )?is available|parked|coming soon", re.I)


def flat(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def linkedin_slug(url):
    path = [p for p in urlsplit(url or "").path.split("/") if p]
    return unquote(path[1]).lower() if len(path) > 1 and path[0] == "company" else None


def candidates(name, linkedin):
    if db.domain_of(name.strip()):  # the name is itself a domain, such as "acme.studio"
        yield db.domain_of(name.strip())
    base = re.sub(r"\b(inc|llc|ltd|gmbh|pvt|limited|corp)\b\.?", "", name.lower())
    words = re.findall(r"[a-z0-9]+", base)
    if len(words) > 1 and words[-1] in TLDS:  # "Shield AI" is probably shield.ai
        yield f"{''.join(words[:-1])}.{words[-1]}"
    for label in dict.fromkeys(filter(None, (flat(base), flat(linkedin_slug(linkedin))))):
        if len(label) >= 3:
            for tld in TLDS:
                yield f"{label}.{tld}"


def is_theirs(page, name, linkedin, host):
    """Proof is a link to the same LinkedIn page. A title match alone counts only on a .com or a name such as shield.ai."""
    if PARKED.search(page.title) or PARKED.search(page.text[:400]):
        return False
    linked = {linkedin_slug(u) for u in page.links if "linkedin.com/company/" in u} - {None}
    want = linkedin_slug(linkedin)
    if want and want in linked:
        return True
    if want and linked:
        return False  # the site belongs to a company with a different LinkedIn page
    if flat(host) == flat(name):  # the whole address is the name, as in "Shield AI" and shield.ai
        return flat(host.split(".")[0]) in flat(page.title)
    return host.endswith(".com") and len(flat(name)) >= 8 and flat(name) in flat(page.title)


def find_site(name, linkedin):
    with client() as http:
        http.timeout = httpx.Timeout(8)
        for host in candidates(name, linkedin):
            url = f"https://{host}/"
            try:
                if not scan.robots(http, url).can_fetch(UA, url):
                    continue
                final, markup = scan.fetch(http, url)
                domain = db.domain_of(final)
                if domain and is_theirs(scan.Page(markup), name, linkedin, domain):
                    return domain
            except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                continue
    return None


def attach(con, cid, domain):
    """Give a company its domain, merging it into an existing entry for the same domain."""
    with con:
        same = con.execute("SELECT id FROM companies WHERE key=?", (domain,)).fetchone()
        if not same:
            con.execute("UPDATE companies SET key=?, domain=?, website=? WHERE id=?",
                        (domain, domain, f"https://{domain}", cid))
            return
        mine = con.execute("SELECT status, notes FROM companies WHERE id=?", (cid,)).fetchone()
        if mine["status"] != "new" or mine["notes"]:
            return  # you have worked on this entry; never merge it away
        for t in ("sources", "pages", "signals", "findings", "logos"):
            con.execute(f"UPDATE OR IGNORE {t} SET company_id=? WHERE company_id=?", (same["id"], cid))
            con.execute(f"DELETE FROM {t} WHERE company_id=?", (cid,))
        con.execute("DELETE FROM companies WHERE id=?", (cid,))


def run(con, limit=1000, workers=32):
    rows = con.execute("""SELECT id, name, (SELECT value FROM signals g WHERE g.company_id=c.id AND kind='linkedin') li
        FROM companies c WHERE domain IS NULL AND resolved_at IS NULL LIMIT ?""", (limit,)).fetchall()
    with ThreadPoolExecutor(workers) as pool:
        found = list(pool.map(lambda r: find_site(r["name"], r["li"]), rows))
    for r, domain in zip(rows, found):
        with con:
            con.execute("UPDATE companies SET resolved_at=? WHERE id=?", (db.now(), r["id"]))
        if domain:
            attach(con, r["id"], domain)
    print(f"websites: {sum(map(bool, found))} confirmed out of {len(rows)} companies that had none")


def add(con, url):
    """Add one company by its website and read it now. Returns the company id, or None for an unusable URL."""
    domain = db.domain_of(url.strip())
    if not domain:
        return None
    row = con.execute("SELECT id FROM companies WHERE key=?", (domain,)).fetchone()
    if row:
        return row["id"]
    with con:
        db.upsert(con, name=domain, source="manual", external_id=domain, source_url=f"https://{domain}",
                  website=f"https://{domain}")
    cid = con.execute("SELECT id FROM companies WHERE key=?", (domain,)).fetchone()["id"]
    pages, signals, error = scan.scan_company({"website": f"https://{domain}", "domain": domain,
                                               "name": domain.split(".")[0]})
    scan.save(con, cid, pages, signals, error)
    if pages:
        title = pages[0][2]
        parts = [p.strip() for p in re.split(r"\s[|–—·-]\s|:\s", title) if p.strip()]
        name = next((p for p in parts if flat(p) == flat(domain.split(".")[0])), domain)
        with con:
            con.execute("UPDATE companies SET name=?, one_liner=? WHERE id=?", (name, title, cid))
    logos.run(con, domain=domain)
    return cid
