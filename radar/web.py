"""The website: runs on this computer and on Vercel."""
import re
import threading
from collections import Counter
from contextlib import contextmanager
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from psycopg_pool import ConnectionPool

from . import ask, auth, connector, db, resolve, wishes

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
    if auth.password() and request.url.path not in PUBLIC and not request.url.path.startswith("/claude/") and not auth.valid_cookie(request.cookies.get(auth.COOKIE)):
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


def filters(q="", source="", hiring="", remote="", email="", fresh="", ethiopia="", status=""):
    """The WHERE part, and its values, for a list of companies."""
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
    return " AND ".join(where) or "TRUE", [db.clean(a) for a in args]


@app.get("/")
def index(request: Request, q: str = "", source: str = "", hiring: str = "", remote: str = "", email: str = "", fresh: str = "", ethiopia: str = "", page: int = 1, status: str = ""):
    clause, args = filters(q, source, hiring, remote, email, fresh, ethiopia, status)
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


LIMITS = re.compile(r"limit|requirement|nationality|place of work|time zone", re.I)


def job_row(s):
    """A job's detail is one line, "place · pay · years". Only the parts that are really there are shown."""
    job = dict(title=s["value"], url=s["source_url"], place=[], pay="", needs="", remote="remote" in f"{s['value']} {s['detail']}".lower())
    for part in filter(None, (x.strip() for x in (s["detail"] or "").split(" · "))):
        if not job["pay"] and re.search(r"[$€£]\s?\d|\d\s?(USD|EUR|GBP|ETB)", part):
            job["pay"] = part
        elif not job["needs"] and re.search(r"\d\+? years", part):
            job["needs"] = part
        elif not part.lower().startswith("any"):  # "Any" is the years they ask for: none
            spots = part.split(" / ")
            spots = [x for x in spots if not x.lower().startswith("remote")] or spots  # the page says Remote itself
            job["place"] += [x for x in (re.sub(r"\bremote\b", "", y, flags=re.I).strip(" -,;:()") for y in spots) if x]
    return job | {"place": ", ".join(dict.fromkeys(job["place"]))}


def the_plan(findings):
    """The start of the company page: their main need in big letters, what to do about it, and what stands in the way."""
    facts, todo = findings.get("fact", []), {x["topic"]: x["text"] for x in findings.get("proposal", [])}
    if not todo:
        return None
    rest = [x for x in facts if x["topic"] != "What they do" and not LIMITS.search(x["topic"])]
    learn = todo.pop("What to learn", "")
    parts = re.split(r", (?:and )?", learn.rstrip("."))
    return dict(need=next((x for x in rest if x["topic"] == "What they need"), rest[0] if rest else facts[0] if facts else None), todo=todo, learn=learn,
                skills=[x[:1].upper() + x[1:] for x in parts] if len(parts) > 1 and ". " not in learn else [],
                limits=[x for k in ("fact", "observation") for x in findings.get(k, []) if LIMITS.search(x["topic"])], guesses=findings.get("hypothesis", []))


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
        cv = con.execute("SELECT v.role FROM cvs v JOIN companies c ON c.key=v.key WHERE c.id=%s AND v.lines<>'[]'", (cid,))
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
    return templates.TemplateResponse(request, "company.html", dict(
        contacts=contacts, cv=cv, plan=the_plan(findings), jobs=sorted(map(job_row, signals.get("job", [])), key=lambda j: not j["remote"]),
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
    """One company's CV (cv), the same as text (md), a form to change it (edit), the message to them, or the request for Claude.
    Without a company it is only the list to pick one from."""
    with database() as con:
        cvs = wishes.every(con)
        names = {r["key"]: r for r in con.execute("""SELECT c.key, c.id, c.name, l.hash logo FROM companies c
            LEFT JOIN logos l ON l.company_id=c.id AND l.data IS NOT NULL WHERE c.key=ANY(%s)""",
                                                  ([cv["key"] for cv in cvs] + [target],))}
        cvs, me = [cv for cv in cvs if cv["key"] in names and cv["items"]], wishes.about_me(con)
        cv = next((cv for cv in cvs if cv["key"] == target), None)
        if view not in ("edit", "claude") and not cv:
            view = "claude"
        facts = [con.execute(sql, (target,)).fetchall() for sql in (
            "SELECT * FROM companies WHERE key=%s",
            "SELECT s.* FROM signals s JOIN companies c ON c.id=s.company_id WHERE c.key=%s ORDER BY s.id",
            "SELECT f.* FROM findings f JOIN companies c ON c.id=f.company_id WHERE c.key=%s ORDER BY f.id")] if target and view == "claude" else None
    if not target:
        return templates.TemplateResponse(request, "cvs.html", dict(cvs=cvs, names=names))
    if target not in names:
        raise HTTPException(404)
    if view == "md":
        name = re.sub(r"[^a-z0-9]+", "-", names[target]["name"].lower()).strip("-") or "company"
        return Response(wishes.markdown(me, cv), media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{"wish-" if cv["wish"] else ""}cv-{name}.md"'})
    page = {"edit": "cvedit.html", "claude": "ask.html", "message": "message.html"}.get(view, "cvdoc.html")
    prompt = ask.request(*facts[0], *facts[1:]) if facts else ""
    link = "https://claude.ai/new?" + urlencode({"q": prompt}, quote_via=quote)
    return templates.TemplateResponse(request, page, dict(
        cv=cv, c=names[target], me=me, reach=wishes.reach(me["contact"]), view="message" if view == "message" else "cv", prompt=prompt, answer=answer, problem=problem,
        link=link if len(link) <= ask.LINK_LIMIT else "https://claude.ai/new", groups=wishes.skill_groups(cv["items"]) if cv else {},
        kinds=wishes.KINDS, others=[names[o["key"]] for o in cvs]))


@app.get("/projects")
def projects(request: Request, view: str = ""):
    with database() as con:
        found = wishes.projects(con)
        names = {r["key"]: r for r in con.execute("""SELECT c.key, c.id, c.name, l.hash logo FROM companies c
            LEFT JOIN logos l ON l.company_id=c.id AND l.data IS NOT NULL WHERE c.key=ANY(%s)""", (list({k for p in found for k in p["companies"]}),))}
    for p in found:
        p["brief"] = wishes.brief(p, [names[k]["name"] for k in p["companies"] if k in names])
    if view == "md":
        return Response("\n\n---\n\n".join(p["brief"] for p in found) + "\n", media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="projects.md"'})
    topics = Counter(p["topic"] for p in found if p["topic"])
    return templates.TemplateResponse(request, "projects.html", dict(projects=found, names=names, topics=topics))


@app.get("/ideas")
def ideas(request: Request, target: str = Query("", alias="for"), q: str = ""):
    return ideas_page(request, target, q)


def ideas_page(request, target, q="", answer="", problem="", found=None):
    """Project ideas for one company: choose it, ask Claude with what the app knows, then choose from the answer (found)."""
    with database() as con:
        if not target:
            word = "%" + re.sub(r"([\\%_])", r"\\\1", q.strip()[:100]) + "%"
            rows = con.execute("""SELECT c.key, c.id, c.name, c.one_liner, l.hash logo FROM companies c LEFT JOIN logos l ON l.company_id=c.id AND l.data IS NOT NULL
                LEFT JOIN cvs v ON v.key=c.key WHERE CASE WHEN %s THEN c.name ILIKE %s OR c.domain ILIKE %s ELSE v.key IS NOT NULL END
                ORDER BY lower(c.name)=lower(%s) DESC, length(c.name)*(%s)::int, v.place, c.name LIMIT 30""", (bool(q.strip()), word, word, q.strip(), bool(q.strip()))).fetchall()
            return templates.TemplateResponse(request, "ideas.html", dict(c=None, rows=rows, q=q))
        c = con.execute("SELECT c.*, l.hash logo FROM companies c LEFT JOIN logos l ON l.company_id=c.id AND l.data IS NOT NULL WHERE c.key=%s", (target,)).fetchone()
        if not c:
            raise HTTPException(404)
        signals = con.execute("SELECT * FROM signals WHERE company_id=%s ORDER BY id", (c["id"],)).fetchall()
        findings = con.execute("SELECT * FROM findings WHERE company_id=%s ORDER BY id", (c["id"],)).fetchall()
        sources = [SOURCES.get(r["source"], r["source"]) for r in con.execute("SELECT DISTINCT source FROM sources WHERE company_id=%s ORDER BY 1", (c["id"],))]
        have = [p["title"] for p in wishes.projects(con)]
    facts, rivals = ask.know(c, signals, findings), ask.rivalry(c, signals, sources)
    for size in (900, 600, 300, 0):  # the notes give way first when the link gets too long
        prompt = ask.ideas_request(c, facts | {"My notes": facts["My notes"][:size]}, rivals, have)
        link = "https://claude.ai/new?" + urlencode({"q": prompt}, quote_via=quote)
        if len(link) <= ask.LINK_LIMIT:
            break
    return templates.TemplateResponse(request, "ideas.html", dict(
        c=c, facts=facts, rivals=rivals, prompt=prompt, link=link if len(link) <= ask.LINK_LIMIT else "https://claude.ai/new", fits=len(link) <= ask.LINK_LIMIT,
        answer=answer, problem=problem, found=found, have=set(have)))


@app.post("/ideas")
async def answer_ideas(request: Request):
    """Claude's answer, pasted back. Nothing is saved until ideas are chosen: then the same text comes again, with their numbers."""
    form = await read_form(request)
    key, answer, picked = form.get("for", [""])[0], form.get("answer", [""])[0], form.get("pick", [])
    try:
        found = ask.read_ideas(answer)
    except ValueError as e:
        page = await run_in_threadpool(ideas_page, request, key, "", answer[:100000], str(e))
        page.status_code = 422
        return page
    chosen = [x for i, x in enumerate(found[1]) if str(i) in picked]
    if not chosen:
        return await run_in_threadpool(ideas_page, request, key, "", answer[:100000], "Choose at least one idea." if "choose" in form else "", found)

    def save(con):
        must_exist(con, key)
        for x in chosen:
            wishes.add_idea(con, key, x)
    await run_in_threadpool(change_wish, save)
    return RedirectResponse("/projects", 303)


@app.post("/projects/remove")
async def remove_idea(request: Request):
    """Only an added idea can be removed. The projects of a CV go when the CV changes."""
    title = (await read_form(request)).get("title", [""])[0]
    await run_in_threadpool(change_wish, lambda con: con.execute("DELETE FROM projects WHERE title=%s AND line<>''", (title,)))
    return RedirectResponse("/projects", 303)


@app.get("/connect")
def connect(request: Request):
    with database() as con:
        key = connector.secret(con)
    return templates.TemplateResponse(request, "connect.html", dict(link=f"{'https' if auth.hosted() else request.url.scheme}://{request.url.netloc}/claude/{key}" if key else "", home=not auth.hosted()))


@app.post("/connect")
async def change_link(request: Request):
    form = await read_form(request)
    await run_in_threadpool(change_wish, connector.close if "off" in form else connector.make)
    return RedirectResponse("/connect", 303)


@app.post("/claude/{key}")
async def claude(request: Request, key: str):
    """Claude's own way in. It has no cookie: the secret in the address is the key, and it can only read."""
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc not in (request.headers.get("host"), "claude.ai", "claude.com"):
        raise HTTPException(403)
    body = await request.body()
    if len(body) > 100_000:
        raise HTTPException(413)

    def reply():
        with database() as con, con.transaction():
            con.execute("SET TRANSACTION READ ONLY")  # the database itself refuses any change from here
            if not connector.allowed(con, key):
                raise HTTPException(404)
            return connector.answer(con, filters, connector.read(body), request.headers.get("mcp-protocol-version", ""))
    status, answer = await run_in_threadpool(reply)
    return Response(status_code=status) if answer is None else JSONResponse(answer, status)


@app.post("/cv/me")
async def save_me(request: Request):
    form = await read_form(request)
    await run_in_threadpool(change_wish, wishes.save_me, *(form.get(k, [""])[0] for k in ("name", "contact", "education")))
    return RedirectResponse("/cv?" + urlencode({"for": form.get("for", [""])[0]}), 303)


def change_wish(what, *args):
    with database() as con:
        return what(con, *args)


def must_exist(con, key):
    if not con.execute("SELECT 1 FROM companies WHERE key=%s", (key,)).fetchone():
        raise HTTPException(404)


@app.post("/cv/edit")
async def edit_cv(request: Request):
    """The whole CV as it stands in the form. Jobs and projects are rows: field number 3 of each name belongs to row 3."""
    form = await read_form(request)
    key, fields = form.get("for", [""])[0], ("kind", "title", "org", "dates", "points", "stack")
    one = {k: v[0] for k, v in form.items()}
    rows = [dict(zip(fields, row)) for row in zip(*(form.get(f, []) for f in fields))]
    items = []
    for row in rows[:20]:
        points = [p.strip(" \t-•") for p in row["points"].splitlines() if p.strip(" \t-•")]
        items.append(wishes.line(row | {"line": points[0] if points else "", "bullets": points[1:]}))

    def save(con):
        must_exist(con, key)
        old = next(iter(wishes.every(con, key)), None) or dict(send="", warning="", asks=[], message={}, items=[])
        why = {w["title"]: w["why"] for w in old["items"]}
        new = [w | {"why": why.get(w["title"], "")} for w in items if w]
        if not new:
            raise HTTPException(422, "a CV needs at least one job or project with a title and one point")
        body = wishes.text(one, "body", 4000).replace("\r", "")
        message = old["message"] | {"to": wishes.text(one, "to", 200), "subject": wishes.text(one, "subject", 200), "body": body} if body else {}
        wishes.save(con, key, old | dict(role=wishes.text(one, "role", 150), intro=wishes.text(one, "intro", 1000), items=new,
                                         message=message, wish="wish" in form))
    await run_in_threadpool(change_wish, save)
    return RedirectResponse("/cv?" + urlencode({"for": key}), 303)


@app.post("/cv/answer")
async def save_answer(request: Request):
    """Claude's answer, pasted back. When it cannot be read, the page comes back with the text still in the box."""
    form = await read_form(request)
    key, answer = form.get("for", [""])[0], form.get("answer", [""])[0]

    def save(con):
        must_exist(con, key)
        wishes.save(con, key, ask.read(answer))
    try:
        await run_in_threadpool(change_wish, save)
    except ValueError as e:
        page = await run_in_threadpool(cv_page, request, key, "claude", answer[:100000], str(e))
        page.status_code = 422
        return page
    return RedirectResponse("/cv?" + urlencode({"for": key}), 303)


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
