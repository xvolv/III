"""Local browser UI."""
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import db, resolve

app = FastAPI(title="Company Radar", docs_url=None, redoc_url=None)
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["safe_url"] = lambda u: u if (u or "").startswith(("http://", "https://")) else "#"
SIZES = {"1-10": (1, 10), "11-50": (11, 50), "51-100": (51, 100), "100+": (101, 10**9)}
PER_PAGE = 48  # fills whole rows of three
SOURCES = {"yc": "Y Combinator", "hn_hiring": "Hacker News hiring", "show_hn": "Show HN launches",
           "ai_agencies": "AI agencies", "n8n_partners": "n8n partner agencies",
           "remote_companies": "Remote-friendly companies", "manual": "Added by me"}
templates.env.filters["source"] = lambda s: ", ".join(SOURCES.get(x, x) for x in (s or "").split(","))


def page_numbers(page, last):
    """First, last and the pages around this one; None marks a gap."""
    out = []
    for n in sorted({1, last, *range(max(1, page - 2), min(last, page + 2) + 1)}):
        if out and n - out[-1] == 2:
            out.append(n - 1)  # a gap of one page: show the page itself
        elif out and n - out[-1] > 2:
            out.append(None)
        out.append(n)
    return out


@app.get("/")
def index(request: Request, q: str = "", status: str = "", source: str = "", size: str = "",
          hiring: str = "", remote: str = "", email: str = "", fresh: str = "", page: int = 1):
    where, args = [], []
    if q:
        where.append("(name LIKE ? OR one_liner LIKE ? OR description LIKE ? OR domain LIKE ? OR industry LIKE ?"
                     " OR REPLACE(REPLACE(LOWER(name),' ',''),'-','') LIKE ?)")
        args += [f"%{q}%"] * 5 + ["%" + q.lower().replace(" ", "").replace("-", "") + "%"]
    if status in db.STATUSES:
        where.append("status=?")
        args.append(status)
    else:
        where.append("status<>'skip'")
    if source:
        where.append("EXISTS(SELECT 1 FROM sources s WHERE s.company_id=c.id AND s.source=?)")
        args.append(source)
    if size in SIZES:
        where.append("team_size BETWEEN ? AND ?")
        args += SIZES[size]
    if hiring:
        where.append("hiring=1")
    if remote:
        where.append("remote=1")
    if email:
        where.append("EXISTS(SELECT 1 FROM signals g WHERE g.company_id=c.id AND g.kind='email')")
    if fresh:
        where.append("julianday(first_seen) > julianday('now') - 1")
    clause = " AND ".join(where)
    con = db.connect()
    try:
        total = con.execute(f"SELECT COUNT(*) FROM companies c WHERE {clause}", args).fetchone()[0]
        last = max(1, -(-total // PER_PAGE))
        page = min(max(1, page), last)
        rows = con.execute(f"""SELECT c.*,
            (SELECT COUNT(*) FROM signals g WHERE g.company_id=c.id AND g.kind='job') jobs,
            (SELECT GROUP_CONCAT(DISTINCT source) FROM sources s WHERE s.company_id=c.id) found_in,
            (SELECT hash FROM logos l WHERE l.company_id=c.id) logo
            FROM companies c WHERE {clause} ORDER BY (status='studied') DESC, (status='interesting') DESC,
            scanned_at IS NULL, hiring+remote DESC, id DESC LIMIT ? OFFSET ?""",
                           (*args, PER_PAGE, (page - 1) * PER_PAGE)).fetchall()
        stats = con.execute("""SELECT COUNT(*) total, SUM(hiring) hiring, SUM(remote) remote,
            SUM(scanned_at IS NOT NULL AND scan_error IS NULL) scanned,
            (SELECT COUNT(DISTINCT company_id) FROM findings) studied FROM companies""").fetchone()
        srcs = [r[0] for r in con.execute("SELECT DISTINCT source FROM sources ORDER BY 1")]
    finally:
        con.close()
    f = dict(q=q, status=status, source=source, size=size, hiring=hiring, remote=remote, email=email, fresh=fresh)

    def link(n):
        return "/?" + urlencode({k: v for k, v in f.items() if v} | {"page": n})

    return templates.TemplateResponse(request, "index.html", dict(
        rows=rows, total=total, bad_url=request.query_params.get("bad_url"), stats=stats, f=f, srcs=srcs, sizes=SIZES, statuses=db.STATUSES, page=page,
        first_row=(page - 1) * PER_PAGE + 1, last_row=min(page * PER_PAGE, total),
        numbers=[(n, link(n) if n else None) for n in page_numbers(page, last)] if last > 1 else [],
        prev=link(page - 1) if page > 1 else None, next=link(page + 1) if page < last else None))


@app.get("/company/{cid}")
def company(request: Request, cid: int):
    con = db.connect()
    try:
        c = con.execute("SELECT * FROM companies WHERE id=?", (cid,)).fetchone()
        if not c:
            raise HTTPException(404)
        signals, findings = {}, {}
        for s in con.execute("SELECT * FROM signals WHERE company_id=? ORDER BY kind,value", (cid,)):
            signals.setdefault(s["kind"], []).append(s)
        for x in con.execute("SELECT * FROM findings WHERE company_id=? ORDER BY id", (cid,)):
            findings.setdefault(x["kind"], []).append(x)
        sources = con.execute("SELECT * FROM sources WHERE company_id=?", (cid,)).fetchall()
        pages = con.execute("SELECT * FROM pages WHERE company_id=? ORDER BY id", (cid,)).fetchall()
        logo = con.execute("SELECT hash,origin,source_url FROM logos WHERE company_id=? AND data IS NOT NULL",
                           (cid,)).fetchone()
    finally:
        con.close()
    return templates.TemplateResponse(request, "company.html", dict(
        c=c, signals=signals, findings=findings, sources=sources, pages=pages, logo=logo, statuses=db.STATUSES))


@app.get("/logo/{cid}")
def logo_image(cid: int):
    con = db.connect()
    try:
        row = con.execute("SELECT data, mime FROM logos WHERE company_id=? AND data IS NOT NULL", (cid,)).fetchone()
    finally:
        con.close()
    if not row:
        raise HTTPException(404)
    return Response(row["data"], media_type=row["mime"], headers={
        "Cache-Control": "max-age=31536000, immutable",  # the page adds ?v=hash, so a new logo gets a new address
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})  # SVGs can hold scripts


async def read_form(request):
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403)  # another website must not be able to edit this
    return parse_qs((await request.body()).decode(), keep_blank_values=True)


def add_company(url):
    con = db.connect()
    try:
        return resolve.add(con, url)
    finally:
        con.close()


@app.post("/add")
async def add(request: Request):
    form = await read_form(request)
    cid = await run_in_threadpool(add_company, form.get("url", [""])[0])
    return RedirectResponse(f"/company/{cid}" if cid else "/?bad_url=1", 303)


@app.post("/company/{cid}")
async def update(request: Request, cid: int):
    form = await read_form(request)
    status = form.get("status", [""])[0]
    if status not in db.STATUSES:
        raise HTTPException(422, "bad status")
    con = db.connect()
    try:
        with con:
            con.execute("UPDATE companies SET status=?, notes=? WHERE id=?",
                        (status, form.get("notes", [""])[0], cid))
    finally:
        con.close()
    return RedirectResponse(f"/company/{cid}", 303)
