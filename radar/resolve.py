"""Find the website of companies known only by name, and add companies by hand."""
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import unquote, urlsplit

import httpx

from . import db, logos, scan
from .discover import UA, client

TLDS = ("com", "ai", "io", "co", "dev", "agency")
ETHIOPIA = re.compile(r"ethiopia|addis ab[ae]ba|\+\s?\(?251", re.I)
PARKED = re.compile(r"for sale|buy this domain|domain (?:name )?is available|parked|coming soon", re.I)


def flat(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def short(name):
    """The name people use: no brackets, no second name after a bar, no legal ending."""
    cut = re.sub(r"\([^)]*\)?", " ", name).split("|")[0]
    cut = re.sub(r"\b(?:p\.?\s?l\.?\s?c|s\.c|pvt|ltd|llc|inc)\b\.?|\bshare company\b", " ", cut, flags=re.I)
    cut = " ".join(cut.split()).strip(" ,.-&")
    return cut if len(flat(cut)) >= 3 else name


def linkedin_slug(url):
    path = [p for p in urlsplit(url or "").path.split("/") if p]
    return unquote(path[1]).lower() if len(path) > 1 and path[0] == "company" else None


def candidates(name, linkedin, ethiopian=False):
    if db.domain_of(name.strip()):  # the name is itself a domain, such as "acme.studio"
        yield db.domain_of(name.strip())
    base = re.sub(r"\b(inc|llc|ltd|gmbh|pvt|limited|corp)\b\.?", "", name.lower())
    words = re.findall(r"[a-z0-9]+", base)
    if len(words) > 1 and words[-1] in TLDS:  # "Shield AI" is probably shield.ai
        yield f"{''.join(words[:-1])}.{words[-1]}"
    for label in dict.fromkeys(filter(None, (flat(base), flat(linkedin_slug(linkedin))))):
        if len(label) >= 3:
            for tld in (("com", "et", "com.et") + TLDS[1:] if ethiopian else TLDS):
                yield f"{label}.{tld}"


def is_theirs(page, name, linkedin, host, ethiopian=False):
    """Proof is a link to the same LinkedIn page. A title match alone counts only on a .com or a name such as shield.ai.
    An Ethiopian company's page must also show Ethiopia, because a foreign company often has the same name."""
    if PARKED.search(page.title) or PARKED.search(page.text[:400]):
        return False
    linked = {linkedin_slug(u) for u in page.links if "linkedin.com/company/" in u} - {None}
    want = linkedin_slug(linkedin)
    if want and want in linked:
        return True
    if want and linked:
        return False  # the site belongs to a company with a different LinkedIn page
    if ethiopian and not host.endswith(".et") and not ETHIOPIA.search(page.title + " " + page.text):
        return False
    if flat(host) == flat(name):  # the whole address is the name, as in "Shield AI" and shield.ai
        return flat(host.split(".")[0]) in flat(page.title)
    long_enough = len(flat(name)) >= (5 if host.endswith(".et") else 8)
    return host.endswith((".com", ".et")) and long_enough and flat(name) in flat(page.title)


def find_site(name, linkedin, ethiopian=False):
    name = short(name) if ethiopian else name
    with client() as http:
        http.timeout = httpx.Timeout(8)
        for host in candidates(name, linkedin, ethiopian):
            url = f"https://{host}/"
            try:
                if not scan.robots(http, url).can_fetch(UA, url):
                    continue
                final, markup = scan.fetch(http, url)
                domain = db.domain_of(final)
                if domain and is_theirs(scan.Page(markup), name, linkedin, domain, ethiopian):
                    return domain
            except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                continue
    return None


MOVES = {"sources": (), "pages": ("url",), "signals": ("kind", "value"), "findings": (), "logos": None}


def attach(con, cid, domain):
    """Give a company its domain, merging it into an existing entry for the same domain."""
    with con.transaction():
        same = con.execute("SELECT id FROM companies WHERE key=%s", (domain,)).fetchone()
        if not same:
            con.execute("UPDATE companies SET key=%s, domain=%s, website=%s WHERE id=%s",
                        (domain, domain, f"https://{domain}", cid))
            return
        mine = con.execute("SELECT status, notes FROM companies WHERE id=%s", (cid,)).fetchone()
        if mine["status"] != "new" or mine["notes"]:
            return  # you have worked on this entry; never merge it away
        for t, unique in MOVES.items():
            clash = ""  # what the other entry already has stays as it is there
            if unique != ():
                match = "".join(f" AND o.{k}=t.{k}" for k in unique or ())
                clash = f" AND NOT EXISTS(SELECT 1 FROM {t} o WHERE o.company_id=%(to)s{match})"
            con.execute(f"UPDATE {t} t SET company_id=%(to)s WHERE company_id=%(cid)s{clash}", {"to": same["id"], "cid": cid})
            con.execute(f"DELETE FROM {t} WHERE company_id=%s", (cid,))
        con.execute("DELETE FROM companies WHERE id=%s", (cid,))


def run(con, limit=1000, workers=32):
    rows = con.execute(f"""SELECT id, name, {db.IN_ETHIOPIA} ethiopian, (SELECT MIN(value) FROM signals g WHERE g.company_id=c.id AND kind='linkedin') li
        FROM companies c WHERE domain IS NULL AND resolved_at IS NULL LIMIT %s""", (limit,)).fetchall()
    found = 0
    with ThreadPoolExecutor(workers) as pool:
        for r, domain in zip(rows, pool.map(lambda r: find_site(r["name"], r["li"], r["ethiopian"]), rows)):
            con.execute("UPDATE companies SET resolved_at=%s WHERE id=%s", (db.now(), r["id"]))
            if domain:
                attach(con, r["id"], domain)
                found += 1
    print(f"websites: {found} confirmed out of {len(rows)} companies that had none")


def add_many(con, text, ethiopian=False):
    """Add companies from pasted lines: names, websites or LinkedIn company links. The next update reads them."""
    known, unusable, items = [], [], {}
    for line in dict.fromkeys(x.strip() for x in text.splitlines()[:500]):
        if not line:
            continue
        slug = linkedin_slug(found[0]) if (found := re.findall(r"https?://[\w.]*linkedin\.com/company/[^\s,;|?]+", line)) else None
        label = re.split(r"[\t|,]|https?://", line)[0].strip(" \"'-:")
        site = next((d for w in re.split(r"[\s,;|]+", line) if re.fullmatch(r"\S+\.\S{2,}", w) and (d := db.domain_of(w))), None)
        name = label if label and not db.host_of(label) else slug.replace("-", " ").title() if slug else site
        if not name or not flat(name) or (db.host_of(line) and not slug and not site):
            unusable.append(line[:80])
            continue
        items[flat(name)] = dict(name=name[:120], source="manual", external_id=site or name.lower()[:120],
                                 source_url=found[0] if slug else f"https://{site}" if site else "", website=site,
                                 linkedin=f"https://www.linkedin.com/company/{slug}" if slug else None,
                                 location="Ethiopia" if ethiopian else None)
    have = {r[0] for r in con.execute("SELECT regexp_replace(LOWER(name),'[^a-z0-9]','','g') FROM companies WHERE "
                                      "regexp_replace(LOWER(name),'[^a-z0-9]','','g')=ANY(%s)", (list(items),))}
    sites = {r[0] for r in con.execute("SELECT key FROM companies WHERE key=ANY(%s)",
                                       ([i["website"] for i in items.values() if i["website"]],))}
    fresh = []
    for key, item in items.items():
        if key in have or item["website"] in sites:
            known.append(item["name"])
        else:
            fresh.append(item)
    return dict(added=db.upsert_many(con, fresh), known=known, unusable=unusable)


def add(con, url):
    """Add one company by its website and read it now. Returns the company id, or None for an unusable URL."""
    domain = db.domain_of(url.strip())
    if not domain:
        return None
    row = con.execute("SELECT id FROM companies WHERE key=%s", (domain,)).fetchone()
    if row:
        return row["id"]
    db.upsert(con, name=domain, source="manual", external_id=domain, source_url=f"https://{domain}",
              website=f"https://{domain}")
    cid = con.execute("SELECT id FROM companies WHERE key=%s", (domain,)).fetchone()["id"]
    pages, signals, error = scan.scan_company({"website": f"https://{domain}", "domain": domain,
                                               "name": domain.split(".")[0]})
    scan.save(con, cid, pages, signals, error)
    if pages:
        title = pages[0][2]
        parts = [p.strip() for p in re.split(r"\s[|–—·-]\s|:\s", title) if p.strip()]
        name = next((p for p in parts if flat(p) == flat(domain.split(".")[0])), domain)
        con.execute("UPDATE companies SET name=%s, one_liner=%s WHERE id=%s", (db.clean(name), db.clean(title), cid))
    logos.run(con, domain=domain)
    return cid
