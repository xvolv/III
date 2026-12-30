"""The website: runs on this computer and on Vercel."""
import re
import threading
from contextlib import contextmanager
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from psycopg_pool import ConnectionPool

from . import ask, auth, db, resolve, wishes

app = FastAPI(title="Company Radar", docs_url=None, redoc_url=None, openapi_url=None)
_pool, _pool_lock = None, threading.Lock()
STATIC = Path(__file__).parent / "static"
PUBLIC = {"/login", "/favicon.ico", "/icon.png"}  # the browser asks for the icon before you log in


@contextmanager
def database():
    """A connection that is kept open between requests, because opening one takes about a second from home."""
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = ConnectionPool(db.setting("DATABASE_URL"), min_size=0, max_size=6, max_idle=120, open=True,
                                   kwargs=db.OPTIONS, check=ConnectionPool.check_connection)
    with _pool.connection() as con:
        yield con


@app.middleware("http")
async def require_login(request: Request, call_next):
    if auth.problem():
        return PlainTextResponse(auth.problem(), 503)
    if auth.password() and request.url.path not in PUBLIC and not auth.valid_cookie(request.cookies.get(auth.COOKIE)):
        return RedirectResponse("/login", 303)
    response = await call_next(request)
    response.headers.setdefault("Cache-Control", "private, no-store")
    response.headers.setdefault("X-Robots-Tag", "noindex")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["safe_url"] = lambda u: u if (u or "").startswith(("http://", "https://")) else "#"
PER_PAGE = 48  # fills whole rows of three
SOURCES = {"yc": "Y Combinator", "hn_hiring": "Hacker News hiring", "show_hn": "Show HN launches",
           "ai_agencies": "AI agencies", "n8n_partners": "n8n partner agencies",
           "remote_companies": "Remote-friendly companies", "yet_et": "Yet.et startups", "et_startups": "Addis Ababa startups", "et_directory": "2merkato directory",
           "hahu_jobs": "HaHuJobs employers", "et_linkedin": "Ethiopian tech companies (LinkedIn list)",
           "manual": "Added by me"}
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
def index(request: Request, q: str = "", source: str = "", hiring: str = "", remote: str = "", email: str = "", fresh: str = "", ethiopia: str = "", page: int = 1, status: str = ""):
    where, args = [], []
    if q:
        where.append("(name ILIKE %s OR one_liner ILIKE %s OR description ILIKE %s OR domain ILIKE %s OR industry ILIKE %s"
                     " OR REPLACE(REPLACE(LOWER(name),' ',''),'-','') LIKE %s"
                     " OR EXISTS(SELECT 1 FROM sources s WHERE s.company_id=c.id AND s.name ILIKE %s)"
                     " OR EXISTS(SELECT 1 FROM signals g WHERE g.company_id=c.id AND g.kind IN ('product','summary')"
                     " AND (g.value ILIKE %s OR g.detail ILIKE %s)))")
        args += [f"%{q}%"] * 5 + ["%" + q.lower().replace(" ", "").replace("-", "") + "%"] + [f"%{q}%"] * 3
    elif status != "skip":
        where.append("status<>'skip'")  # skipped companies only show up when searched for
    if status in db.STATUSES:
        where.append("status=%s")
        args.append(status)
    if source:
        where.append("EXISTS(SELECT 1 FROM sources s WHERE s.company_id=c.id AND s.source=%s)")
        args.append(source)
    if hiring:
        where.append("hiring=1")
    if remote:
        where.append("remote=1")
    if email:
        where.append("EXISTS(SELECT 1 FROM signals g WHERE g.company_id=c.id AND g.kind='email')")
    if fresh:
        where.append("first_seen > %s")
        args.append(db.ago(1))
    if ethiopia:
        where.append(db.IN_ETHIOPIA)
    clause, args = " AND ".join(where), [db.clean(a) for a in args]
    page = min(max(1, page), 1_000_000)
    listing = f"""WITH c AS (SELECT c.*, ROW_NUMBER() OVER (ORDER BY (status='studied') DESC, (status='interesting') DESC,
            (SELECT MIN(source)='et_directory' AND MAX(source)='et_directory' FROM sources s WHERE s.company_id=c.id),
            scanned_at IS NULL, hiring+remote DESC, id DESC) place FROM companies c WHERE {clause}
            ORDER BY place LIMIT %s OFFSET %s)
        SELECT c.*, (SELECT COUNT(*) FROM signals g WHERE g.company_id=c.id AND g.kind='job') jobs,
            (SELECT STRING_AGG(value, ', ' ORDER BY id) FROM signals g WHERE g.company_id=c.id AND g.kind='product') products,
            (SELECT value FROM signals g WHERE g.company_id=c.id AND g.kind='summary' LIMIT 1) summary,
            (SELECT STRING_AGG(DISTINCT source, ',') FROM sources s WHERE s.company_id=c.id) found_in,
            (SELECT STRING_AGG(DISTINCT s.name, ', ') FROM sources s WHERE s.company_id=c.id
                AND LOWER(s.name)<>LOWER(c.name)) also,
            (SELECT hash FROM logos l WHERE l.company_id=c.id) logo
        FROM c ORDER BY place"""
    with database() as con:
        with con.pipeline():  # all four questions in one trip
            total = con.execute(f"SELECT COUNT(*) FROM companies c WHERE {clause}", args)
            rows = con.execute(listing, (*args, PER_PAGE, (page - 1) * PER_PAGE))
            stats = con.execute("""SELECT COUNT(*) total, SUM(hiring) hiring, SUM(remote) remote,
                COUNT(*) FILTER(WHERE scanned_at IS NOT NULL AND scan_error IS NULL) scanned,
                (SELECT COUNT(DISTINCT company_id) FROM findings) studied FROM companies""")
            srcs = con.execute("SELECT DISTINCT source FROM sources ORDER BY 1")
            total, rows, stats, srcs = total.fetchone()[0], rows.fetchall(), stats.fetchone(), [r[0] for r in srcs]
        last = max(1, -(-total // PER_PAGE))
        if page > last:
            page = last
            rows = con.execute(listing, (*args, PER_PAGE, (page - 1) * PER_PAGE)).fetchall()
    f = dict(q=q, status=status if status in db.STATUSES else "", source=source, hiring=hiring, remote=remote, email=email, fresh=fresh, ethiopia=ethiopia)

    def link(n):
        return "/?" + urlencode({k: v for k, v in f.items() if v} | {"page": n})

    return templates.TemplateResponse(request, "index.html", dict(
        rows=rows, total=total, bad_url=request.query_params.get("bad_url"), stats=stats, f=f, statuses=db.STATUSES, srcs=srcs, page=page,
        first_row=(page - 1) * PER_PAGE + 1, last_row=min(page * PER_PAGE, total),
        numbers=[(n, link(n) if n else None) for n in page_numbers(page, last)] if last > 1 else [],
        prev=link(page - 1) if page > 1 else None, next=link(page + 1) if page < last else None))


@app.get("/company/{cid}")
def company(request: Request, cid: int):
    with database() as con, con.pipeline():
        found = {name: con.execute(sql, (cid,)) for name, sql in {
            "company": "SELECT * FROM companies WHERE id=%s",
            "signals": "SELECT * FROM signals WHERE company_id=%s ORDER BY kind,value",
            "findings": "SELECT * FROM findings WHERE company_id=%s ORDER BY id",
            "sources": "SELECT * FROM sources WHERE company_id=%s ORDER BY id",
            "pages": "SELECT * FROM pages WHERE company_id=%s ORDER BY id",
            "logo": "SELECT hash FROM logos WHERE company_id=%s AND data IS NOT NULL"}.items()}
        cv = con.execute("SELECT v.* FROM cvs v JOIN companies c ON c.key=v.key WHERE c.id=%s", (cid,))
        wished = con.execute("SELECT * FROM wishes")
        found = {name: cur.fetchall() for name, cur in found.items()}
    if not found["company"]:
        raise HTTPException(404)
    c, logo, sources, pages = found["company"][0], next(iter(found["logo"]), None), found["sources"], found["pages"]
    also = sorted({s["name"] for s in sources if s["name"] and s["name"].lower() != c["name"].lower()})
    signals, findings = {}, {}
    for s in found["signals"]:
        signals.setdefault(s["kind"], []).append(s)
    for x in found["findings"]:
        findings.setdefault(x["kind"], []).append(x)
    # The header shows one link of each kind: the account named most like the company, and an address that is not just
    # for support. The others stay in the list below, taken out of it here so that nothing is shown twice.
    names = [n.lower().replace(" ", "-") for n in (c["name"], (c["domain"] or "").rsplit(".", 1)[0]) if n]

    def likeness(s):
        account = s["value"].rstrip("/").rsplit("/", 1)[-1].lower()
        return max((SequenceMatcher(None, account, n).ratio() for n in names), default=0)

    def for_support(s):
        return s["value"].lower().startswith(("support", "help", "privacy", "legal", "abuse", "security", "noreply", "no-reply"))

    contacts = [("website", c["website"], c["domain"])] if c["website"] else []
    for kind in ("linkedin", "x", "github", "email", "community"):
        if found_here := signals.get(kind):
            best = min(found_here, key=for_support) if kind == "email" else max(found_here, key=likeness)
            found_here.remove(best)
            url = best["value"]
            contacts.append((kind, "mailto:" + url if kind == "email" else url, re.sub(r"^https?://(www\.)?", "", url)))
    cv = cv.fetchone()
    wish = wishes.build(cv, {r["title"]: wishes.view(r) for r in wished.fetchall()})["sums"] if cv else None
    return templates.TemplateResponse(request, "company.html", dict(
        contacts=contacts, wish=wish,
        c=c, signals=signals, findings=findings, sources=sources, pages=pages, logo=logo, also=also, statuses=db.STATUSES))


@app.get("/logo/{cid}")
def logo_image(cid: int):
    with database() as con:
        row = con.execute("SELECT data, mime FROM logos WHERE company_id=%s AND data IS NOT NULL", (cid,)).fetchone()
    if not row:
        raise HTTPException(404)
    return Response(row["data"], media_type=row["mime"], headers={
        "Cache-Control": "private, max-age=31536000, immutable",  # the page adds ?v=hash, so a new logo gets a new address
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})  # SVGs can hold scripts


async def read_form(request):
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403)  # another website must not be able to edit this
    return parse_qs((await request.body()).decode(), keep_blank_values=True)


def add_company(url):
    with database() as con:
        return resolve.add(con, url)


def save_company(cid, status, notes):
    with database() as con:
        con.execute("UPDATE companies SET status=%s, notes=%s WHERE id=%s", (status, db.clean(notes), cid))


def try_password(ip, attempt):
    with database() as con:
        return auth.check_password(con, ip, attempt)


@app.get("/favicon.ico")
@app.get("/icon.png")
def icon(request: Request):
    return FileResponse(STATIC / request.url.path[1:], headers={"Cache-Control": "public, max-age=86400"})


@app.get("/login")
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None})


@app.post("/login")
async def login(request: Request):
    form = await read_form(request)
    # On Vercel this header is set by Vercel itself; elsewhere anyone could forge it.
    ip = (request.headers.get("x-real-ip") if auth.hosted() else None) or (request.client.host if request.client else "")
    ok = bool(auth.password()) and await run_in_threadpool(try_password, ip, form.get("password", [""])[0])
    if not ok:
        error = "Too many wrong passwords. Try again in 15 minutes." if ok is None else "Wrong password."
        return templates.TemplateResponse(request, "login.html", {"error": error}, status_code=429 if ok is None else 401)
    response = RedirectResponse("/", 303)
    response.set_cookie(auth.COOKIE, auth.new_cookie(), max_age=auth.DAYS * 86400, httponly=True,
                        secure=auth.hosted(), samesite="lax")
    return response


def add_companies(text, ethiopian):
    with database() as con:
        return resolve.add_many(con, text, ethiopian)


@app.get("/cv")
def wish_cv(request: Request, target: str = Query("", alias="for"), view: str = "cv"):
    return cv_page(request, target, view)


def cv_page(request, target, view, answer="", problem=""):
    """One company's CV: written out (cv), only what is proven (real), as text (md), the message to them, or what is left.
    Without a company it is only the list to pick one from."""
    with database() as con:
        cvs = wishes.every(con)
        names = {r["key"]: r for r in con.execute("""SELECT c.key, c.id, c.name, l.hash logo FROM companies c
            LEFT JOIN logos l ON l.company_id=c.id AND l.data IS NOT NULL WHERE c.key=ANY(%s)""",
                                                  ([cv["key"] for cv in cvs] + [target],))}
        me, facts = wishes.about_me(con), None
        if view in ("left", "claude") or target and not any(cv["key"] == target and cv["items"] for cv in cvs):
            facts = [con.execute(sql, (target,)).fetchall() for sql in (
                "SELECT * FROM companies WHERE key=%s",
                "SELECT s.* FROM signals s JOIN companies c ON c.id=s.company_id WHERE c.key=%s ORDER BY s.id",
                "SELECT f.* FROM findings f JOIN companies c ON c.id=f.company_id WHERE c.key=%s ORDER BY f.id")]
    if not target:
        return templates.TemplateResponse(request, "cvs.html", dict(
            cvs=[cv for cv in cvs if cv["key"] in names and cv["items"]], names=names))
    if target not in names:
        raise HTTPException(404)
    cv = next((cv for cv in cvs if cv["key"] == target), None) or dict(
        key=target, items=[], asks=[], sums=wishes.summary([]), message={})
    real = view in ("real", "realmd")
    items = [w for w in cv["items"] if not real or w["state"] == "real"]
    if view in ("md", "realmd"):
        name = re.sub(r"[^a-z0-9]+", "-", names[target]["name"].lower()).strip("-") or "company"
        return Response(wishes.markdown(me, cv, items, not real), media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{"" if real else "wish-"}cv-{name}.md"'})
    prompt = ask.request(facts[0][0], facts[1], facts[2]) if facts else ""
    link = "https://claude.ai/new?" + urlencode({"q": prompt}, quote_via=quote)
    page = "cv.html" if view in ("left", "claude") or not cv["items"] else "message.html" if view == "message" and cv["message"] else "cvdoc.html"
    return templates.TemplateResponse(request, page, dict(
        cv=cv, c=names[target], items=items, sums=cv["sums"], real=real, me=me, prompt=prompt, answer=answer, problem=problem,
        link=link if len(link) <= ask.LINK_LIMIT else "https://claude.ai/new", groups=wishes.skill_groups(items), note=wishes.WISH_NOTE,
        view="left" if page == "cv.html" else "message" if page == "message.html" else "real" if real else "cv",
        kinds=wishes.KINDS, states=wishes.STATES, others=[(o["key"], names[o["key"]]["name"]) for o in cvs if o["key"] in names]))


@app.post("/cv/me")
async def save_me(request: Request):
    form = await read_form(request)
    await run_in_threadpool(change_wish, wishes.save_me, *(form.get(k, [""])[0] for k in ("name", "contact", "education")))
    return RedirectResponse("/cv?" + urlencode({"for": form.get("for", [""])[0]}), 303)


def change_wish(what, *args):
    with database() as con:
        return what(con, *args)


def back_to_cv(key, wid=None):
    return RedirectResponse("/cv?" + urlencode({"for": key, "view": "left"}) + (f"#w{wid}" if wid else ""), 303)


@app.post("/cv")
async def add_wish(request: Request):
    form = await read_form(request)
    one = {k: form.get(k, [""])[0] for k in ("for", "kind", "title", "line", "why", "stack", "steps")}

    def add(con):
        if not con.execute("SELECT 1 FROM companies WHERE key=%s", (one["for"],)).fetchone():
            raise HTTPException(404)
        return wishes.add(con, one["for"], one["kind"], one["title"], one["line"], one["steps"].splitlines(), one["why"], one["stack"])
    if not await run_in_threadpool(change_wish, add):
        raise HTTPException(422, "needs a title, a CV line and at least one step")
    return back_to_cv(one["for"])


@app.post("/cv/answer")
async def save_answer(request: Request):
    """Claude's answer, pasted back. When it cannot be read, the page comes back with the text still in the box."""
    form = await read_form(request)
    key, answer = form.get("for", [""])[0], form.get("answer", [""])[0]

    def save(con):
        if not con.execute("SELECT 1 FROM companies WHERE key=%s", (key,)).fetchone():
            raise HTTPException(404)
        ask.save(con, key, ask.read(answer))
    try:
        await run_in_threadpool(change_wish, save)
    except ValueError as e:
        page = await run_in_threadpool(cv_page, request, key, "claude", answer[:100000], str(e))
        page.status_code = 422
        return page
    return RedirectResponse("/cv?" + urlencode({"for": key}), 303)


@app.post("/cv/{wid}")
async def mark_wish(request: Request, wid: int):
    form = await read_form(request)
    key = form.get("for", [""])[0]
    if "remove" in form:
        ok = await run_in_threadpool(change_wish, wishes.drop, key, wid)
    else:
        ok = await run_in_threadpool(change_wish, wishes.mark, wid, form.get("step", []), form.get("proof", [""])[0])
    if not ok:
        raise HTTPException(404)
    return back_to_cv(key, None if "remove" in form else wid)


@app.get("/add-many")
def add_many_page(request: Request):
    return templates.TemplateResponse(request, "add.html", {"result": None})


@app.post("/add-many")
async def add_many(request: Request):
    form = await read_form(request)
    result = await run_in_threadpool(add_companies, form.get("companies", [""])[0], "ethiopia" in form)
    return templates.TemplateResponse(request, "add.html", {"result": result})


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
    await run_in_threadpool(save_company, cid, status, form.get("notes", [""])[0])
    return RedirectResponse(f"/company/{cid}", 303)
