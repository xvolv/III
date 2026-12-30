"""Company logos: the YC directory's logo when there is one, otherwise the icon on the company's own website."""
import base64
import hashlib
import io
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import unquote_to_bytes, urljoin, urlsplit

import httpx
from PIL import Image

from . import db, scan
from .discover import UA, YC, get_json

SIZE = 128
SHARP = 48  # anything at least this wide is good enough to stop looking
MAX_BYTES = 2_000_000
MAX_PIXELS = 25_000_000
GENERIC_AT = 3  # the same picture on this many websites is a website builder's default, not a logo
RETRY_DAYS = 3
# The site or our own connection was down for a moment, which says nothing about the logo.
PASSING = r"getaddrinfo|Timeout|timed out|WinError|RemoteProtocolError|ReadError| 429 | 50[0-9] |returned 5"
FORMATS = ("PNG", "ICO", "JPEG", "GIF", "WEBP", "BMP")


class Icons(HTMLParser):
    """Collects (href, score) for every icon the page declares."""

    def __init__(self, markup):
        super().__init__(convert_charrefs=True)
        self.found = []
        self.pictures = []
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        rel = a.get("rel", "").lower().split()
        if tag == "img" and a.get("src", "").strip():
            self.pictures.append((a["src"].strip(), a.get("alt", "")))
        if tag != "link" or not a.get("href", "").strip():
            return
        if "apple-touch-icon" in rel or "apple-touch-icon-precomposed" in rel:
            default = 180
        elif "icon" in rel:
            default = 32
        else:
            return
        size = re.match(r"(\d+)x\d+", a.get("sizes", "").lower())
        score = min(int(size[1]), 512) if size else default
        if "svg" in a.get("type", "") or urlsplit(a["href"]).path.lower().endswith(".svg"):
            score = 40  # sharp, but its colours cannot be checked against a white page
        self.found.append((a["href"].strip(), score))


def candidates(base, markup):
    urls = []
    for href, _ in sorted(Icons(markup).found, key=lambda x: -x[1])[:5]:
        try:
            urls.append(href if href.startswith("data:image/") else urljoin(base, href))
        except ValueError:
            continue
    return list(dict.fromkeys(urls + [urljoin(base, "/apple-touch-icon.png"), urljoin(base, "/favicon.ico")]))


def own_logos(base, markup):
    """The logo drawn on the page. It must carry the company's name, because pages also show their clients' logos."""
    host = (urlsplit(base).hostname or "").removeprefix("www.")
    name = re.sub(r"[^a-z0-9]", "", host.split(".")[0])
    urls = []
    for src, alt in Icons(markup).pictures:
        file = src.split("?")[0].rsplit("/", 1)[-1].lower()
        if len(name) < 3 or src.startswith("data:") or "logo" not in file + alt.lower():
            continue
        if name in re.sub(r"[^a-z0-9]", "", file) or name in re.sub(r"[^a-z0-9]", "", alt.lower()):
            try:
                urls.append(urljoin(base, src))
            except ValueError:
                continue
    return urls[:3]


def normalise(raw):
    """Return (image bytes, mime, width), or None when this is not a usable picture."""
    if re.search(rb"<svg[\s>]", raw[:2000], re.I) and not re.search(rb"<html[\s>]", raw[:2000], re.I):
        return raw, "image/svg+xml", SHARP
    try:
        im = Image.open(io.BytesIO(raw), formats=FORMATS)
        if im.width * im.height > MAX_PIXELS:
            return None
        im = im.convert("RGBA")
    except Exception:  # Pillow raises many types on damaged files
        return None
    width = im.width
    im.thumbnail((SIZE, SIZE))
    pixels = [p for p in im.getdata() if p[3] > 40]
    if width < 8 or not pixels:
        return None  # tracking pixel, or fully transparent
    see_through = len(pixels) < im.width * im.height
    if not see_through and all(hi - lo < 8 for lo, hi in im.convert("RGB").getextrema()):
        return None  # a blank square
    if see_through and sum(min(p[:3]) > 215 for p in pixels) > 0.9 * len(pixels):
        back = Image.new("RGBA", im.size, "#222222")  # a white logo would vanish on the white page
        im = Image.alpha_composite(back, im)
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    return out.getvalue(), "image/png", width


def download(http, url):
    if url.startswith("data:"):
        head, _, body = url.partition(",")
        return base64.b64decode(unquote_to_bytes(body)) if ";base64" in head else unquote_to_bytes(body)
    if urlsplit(url).scheme not in ("http", "https") or not db.host_of(url):
        raise ValueError("not a public web address")
    with http.stream("GET", url) as r:
        r.raise_for_status()
        raw = b""
        for chunk in r.iter_bytes():
            raw += chunk
            if len(raw) > MAX_BYTES:
                raise ValueError("picture too large")
        return raw


def from_site(http, website):
    """Network only. Returns (data, mime, source_url) from the company's own website, or raises."""
    start = website if "://" in website else "https://" + website
    rules = {}

    def allowed(url):
        root = "{0.scheme}://{0.netloc}".format(urlsplit(url))
        if root not in rules:
            rules[root] = scan.robots(http, root)
        return rules[root].can_fetch(UA, url)

    if not allowed(start):
        raise ValueError("robots.txt disallows")
    home, markup = scan.fetch(http, start)
    title = re.search(r"<title[^>]*>([^<]*)", markup, re.I)
    if title and re.search(r"for sale|buy this domain|domain (?:name )?is available|parked", title[1], re.I):
        raise ValueError("domain is parked or for sale")
    best = None
    drawn = own_logos(home, markup)
    for url in candidates(home, markup) + drawn:
        if best and url in drawn:
            break  # a wide logo is hard to read in a small square, so any real icon wins
        try:
            if not url.startswith("data:") and not allowed(url):
                continue
            got = normalise(download(http, url))
        except (httpx.HTTPError, httpx.InvalidURL, ValueError):
            continue
        if got and (best is None or got[2] > best[0][2]):
            best = got, home if url.startswith("data:") else url
        if best and best[0][2] >= SHARP:
            break
    if not best:
        raise ValueError("no usable icon on the website")
    return best[0][0], best[0][1], best[1]


def from_picture(http, url):
    got = normalise(download(http, url))
    if not got:
        raise ValueError("unusable picture")
    return got[0], got[1], url


def save(con, cid, origin, result, error=None):
    data, mime, url = result or (None, None, None)
    keep = "" if data else " WHERE logos.data IS NULL"  # a failed refresh must not erase a good logo
    con.execute(f"""INSERT INTO logos(company_id,data,mime,hash,origin,source_url,error,fetched_at)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(company_id) DO UPDATE SET data=excluded.data, mime=excluded.mime,
        hash=excluded.hash, origin=excluded.origin, source_url=excluded.source_url, error=excluded.error,
        fetched_at=excluded.fetched_at{keep}""",
                (cid, data, mime, hashlib.sha256(data).hexdigest()[:16] if data else None, origin, db.clean(url),
                 db.clean(error), db.now()))


def batch(con, http, fetcher, jobs, origin, workers):
    """jobs: [(company id, url)]. Returns how many logos were saved."""
    ok = 0
    with ThreadPoolExecutor(workers) as pool:
        futures = {pool.submit(fetcher, http, url): cid for cid, url in jobs}
        for n, job in enumerate(as_completed(futures), 1):
            try:
                save(con, futures[job], origin, job.result())
                ok += 1
            except Exception as e:  # one broken site must not stop the batch
                save(con, futures[job], origin, None, f"{type(e).__name__}: {e}"[:200])
            if n % 250 == 0:
                print(f"  {origin}: {n}/{len(jobs)} checked, {ok} logos", flush=True)
    return ok


def drop_generic(con):
    return con.execute("""UPDATE logos SET data=NULL, mime=NULL, hash=NULL, error='website builder default icon'
        WHERE origin='website' AND hash IN (SELECT hash FROM logos WHERE origin='website' AND hash IS NOT NULL
        GROUP BY hash HAVING COUNT(*)>=%s)""", (GENERIC_AT,)).rowcount


def run(con, limit=10000, domain=None, retry=False, workers=32):
    only, args = ("AND c.domain=%s", [domain]) if domain else ("", [])
    limits = httpx.Limits(max_connections=workers * 4, max_keepalive_connections=workers)
    with httpx.Client(headers={"User-Agent": UA}, follow_redirects=True, limits=limits,
                      timeout=httpx.Timeout(12, pool=None)) as http:
        yc = 0
        untried = "l.data IS NULL" if retry or domain else "l.company_id IS NULL"
        missing = con.execute(f"""SELECT s.external_id, c.id FROM companies c JOIN sources s ON s.company_id=c.id
            AND s.source='yc' LEFT JOIN logos l ON l.company_id=c.id WHERE {untried} {only}""", args).fetchall()
        if missing:
            try:
                known = {str(c["id"]): c.get("small_logo_thumb_url") or "" for c in get_json(http, YC)}
            except (httpx.HTTPError, ValueError) as e:
                print(f"YC directory unavailable: {type(e).__name__}")
                known = {}
            jobs = {r["id"]: known[r["external_id"]] for r in missing
                    if known.get(r["external_id"], "").startswith("https://")}
            yc = batch(con, http, from_picture, list(jobs.items()), "yc", workers)
        untried, again = "TRUE" if domain else "l.data IS NULL", []
        if not domain and not retry:
            untried += " AND (l.origin IS DISTINCT FROM 'website' OR (l.error ~ %s AND l.fetched_at < %s))"
            again = [PASSING, (datetime.now(timezone.utc) - timedelta(days=RETRY_DAYS)).isoformat(timespec="seconds")]
        rows = con.execute(f"""SELECT c.id, c.website FROM companies c LEFT JOIN logos l ON l.company_id=c.id
            WHERE c.domain IS NOT NULL AND {untried} AND (l.data IS NULL OR l.origin='website') {only}
            ORDER BY c.scanned_at IS NULL, c.hiring+c.remote DESC, c.id DESC LIMIT %s""", (*again, *args, limit)).fetchall()
        site = batch(con, http, from_site, [(r["id"], r["website"]) for r in rows], "website", workers)
        generic = drop_generic(con)
    print(f"logos: {yc} from the YC directory, {site} from {len(rows)} websites ({generic} default icons dropped)")
