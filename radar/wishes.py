"""Wish CVs: for each company, the CV it would hire, next to how much of it is true today.
A project or job is stored once, so finishing it counts in every CV that uses it. The wording is each company's own.
A line is only true when every step is done and it has a link that proves it."""
import json
import re

from . import db

WISH_NOTE = "Wish CV: the person this company would hire at once. These are goals, and the numbers are targets."
KINDS = {"experience": "Experience", "project": "Projects"}
SKILLS = {  # how a CV groups them; anything else is under Tools
    "Languages": "Python, Rust, TypeScript, JavaScript, SQL, Go, PHP, Dart",
    "Backend and data": "PostgreSQL, MySQL, FastAPI, Node.js, NestJS, Laravel, Redis, Kafka, OpenAPI, Payments, Data pipelines, Data modeling, "
                        "Database performance, Web crawling, Data matching, Static analysis, Search, Offline sync, Image processing, ERPNext, n8n, WhatsApp API, Security",
    "Frontend": "React, Next.js, Tailwind CSS, Flutter",
    "AI": "LLMs, Claude Code, AI evaluation, OCR, Computer vision, PyTorch, Speech, Hasab API, Knowledge graphs",
}
STATES = {"real": "Real", "building": "Building", "wish": "Wish"}


def words(text):
    return list(dict.fromkeys(x.strip() for x in (text or "").split(",") if x.strip()))


def view(row):
    steps = json.loads(row["steps"])
    done = sum(s["done"] for s in steps)
    proven = row["proof"].startswith(("https://", "http://"))
    state = "real" if steps and done == len(steps) and proven else "building" if done else "wish"
    return dict(id=row["id"], kind=row["kind"], title=row["title"], line=row["line"], why=row["why"], proof=row["proof"],
                stack=words(row["stack"]), steps=steps, done=done, state=state,
                org=row["org"], dates=row["dates"], bullets=json.loads(row["bullets"]), needs_proof=bool(steps) and done == len(steps) and not proven)


def build(row, wished):
    """One company's CV, from its row in cvs and all the wishes by title."""
    items = [wished[x["title"]] | {k: x[k] for k in ("line", "why", "bullets") if x.get(k)}
             for x in json.loads(row["lines"]) if x["title"] in wished]
    by_title = {w["title"]: w for w in items}
    asks = [dict(text=a["ask"], by=by_title.get(a.get("by"))) for a in json.loads(row["asks"])]
    return dict(key=row["key"], role=row["role"], intro=row["intro"], send=row["send"], warning=row["warning"],
                items=items, asks=asks, sums=summary(items), message=json.loads(row["message"]))


def skill_groups(items):
    """The skills of these lines, grouped for a CV, the most important line's first."""
    group = {s: name for name, some in SKILLS.items() for s in words(some)}
    out = {name: [] for name in (*SKILLS, "Tools")}
    for s in dict.fromkeys(s for w in items for s in w["stack"]):
        out[group.get(s, "Tools")].append(s)
    return {name: some for name, some in out.items() if some}


def about_me(con):
    row = con.execute("SELECT name, contact, education FROM me").fetchone()
    return dict(row) if row else dict(name="", contact="", education="")


def save_me(con, name, contact, education):
    con.execute("""INSERT INTO me(id,name,contact,education) VALUES(1,%s,%s,%s) ON CONFLICT(id) DO UPDATE SET
        name=excluded.name, contact=excluded.contact, education=excluded.education""",
                [db.clean(x).strip()[:1000] for x in (name, contact, education)])


def markdown(me, cv, items, wish):
    """The same CV as text, for companies that only read .md files."""
    out = [f"# {me['name'] or 'Your name'}", " · ".join(me["contact"].splitlines())]
    if wish:
        out.append(f"> {WISH_NOTE}")
    if cv.get("role") and (wish or items and len(items) == len(cv["items"])):
        out += [f"**{cv['role']}**", cv["intro"]]
    for kind, title in KINDS.items():
        mine = [w for w in items if w["kind"] == kind]
        out += [f"## {title}"] if mine else []
        for w in mine:
            out.append(f"### {w['title']}\n" + " · ".join(filter(None, (w["org"], w["dates"], "" if wish else w["proof"]))))
            out.append("\n".join(f"- {b}" for b in [w["line"], *w["bullets"]]))
    if items:
        out += ["## Skills", "\n".join(f"- **{k}:** {', '.join(v)}" for k, v in skill_groups(items).items())]
    if me["education"]:
        out += ["## Education", me["education"]]
    return "\n\n".join(x for x in out if x) + "\n"


def every(con, key=None):
    """The CVs in the order to go after them, or only the one for this company."""
    with con.pipeline():
        rows = con.execute("SELECT * FROM cvs WHERE %s::text IS NULL OR key=%s ORDER BY place, key", (key, key))
        wished = con.execute("SELECT * FROM wishes")
        rows, wished = rows.fetchall(), {r["title"]: view(r) for r in wished.fetchall()}
    return [build(r, wished) for r in rows]


def summary(items):
    """What is true today, in numbers. A skill counts once something real uses it."""
    real = [w for w in items if w["state"] == "real"]
    skills = {s: any(s in w["stack"] for w in real) for w in items for s in w["stack"]}
    return dict(lines=len(items), real=len(real), steps=sum(len(w["steps"]) for w in items), done=sum(w["done"] for w in items),
                skills=sorted(skills.items(), key=lambda x: not x[1]))


def put(con, kind, title, line, steps, why="", stack=""):
    """Add a line, or rewrite it. Steps that keep their words stay ticked, and the proof link is kept."""
    title, line = db.clean(title).strip()[:150], db.clean(line).strip()[:800]
    steps = list(dict.fromkeys(db.clean(s).strip()[:300] for s in steps if s.strip()))[:20]
    if kind not in KINDS or not title or not line or not steps:
        return None
    old = con.execute("SELECT steps FROM wishes WHERE title=%s", (title,)).fetchone()
    ticked = {s["text"] for s in json.loads(old["steps"]) if s["done"]} if old else set()
    con.execute("""INSERT INTO wishes(kind,title,line,why,stack,steps) VALUES(%s,%s,%s,%s,%s,%s)
        ON CONFLICT(title) DO UPDATE SET kind=excluded.kind, line=excluded.line, why=excluded.why, stack=excluded.stack,
        steps=excluded.steps""",
                (kind, title, line, db.clean(why).strip(), ", ".join(words(db.clean(stack))),
                 json.dumps([{"text": s, "done": s in ticked} for s in steps])))
    return title


def add(con, key, kind, title, line, steps, why="", stack=""):
    """Add a line to one company's CV, which starts here if it has none. A line already in the store keeps its words
    in the other CVs, so only this company's wording changes."""
    with con.transaction():
        known = con.execute("SELECT * FROM wishes WHERE title=%s", (db.clean(title).strip()[:150],)).fetchone()
        saved = put(con, kind, title, known["line"] if known and line.strip() else line, steps, known["why"] if known else why, stack)
        if not saved:
            return False
        con.execute("INSERT INTO cvs(key) VALUES(%s) ON CONFLICT DO NOTHING", (key,))
        lines = json.loads(con.execute("SELECT lines FROM cvs WHERE key=%s FOR UPDATE", (key,)).fetchone()["lines"])
        mine = {"title": saved, "line": db.clean(line).strip()[:800], "why": db.clean(why).strip()}
        lines = [mine if x["title"] == saved else x for x in lines]
        con.execute("UPDATE cvs SET lines=%s WHERE key=%s", (json.dumps(lines if mine in lines else lines + [mine]), key))
    return True


def drop(con, key, wid):
    """Take a line out of one company's CV. The project itself, its ticks and its proof stay for the others."""
    with con.transaction():
        row = con.execute("SELECT lines FROM cvs WHERE key=%s FOR UPDATE", (key,)).fetchone()
        wish = con.execute("SELECT title FROM wishes WHERE id=%s", (wid,)).fetchone()
        if not row or not wish:
            return False
        left = [x for x in json.loads(row["lines"]) if x["title"] != wish["title"]]
        con.execute("UPDATE cvs SET lines=%s WHERE key=%s", (json.dumps(left), key))
    return True


def mark(con, wid, ticked, proof):
    row = con.execute("SELECT steps FROM wishes WHERE id=%s", (wid,)).fetchone()
    if not row:
        return False
    steps = [{"text": s["text"], "done": str(n) in ticked} for n, s in enumerate(json.loads(row["steps"]))]
    con.execute("UPDATE wishes SET steps=%s, proof=%s WHERE id=%s", (json.dumps(steps), db.clean(proof).strip()[:500], wid))
    return True


def load(con, path):
    """{"lines": [{kind, title, line, steps, why, stack}], "cvs": [{key, role, intro, send, warning, asks, lines}]}"""
    data = json.loads(path.read_text(encoding="utf-8"))
    titles = {w["title"] for w in data["lines"]}
    with con.transaction():
        for w in data["lines"]:
            if not put(con, w["kind"], w["title"], w["line"], w["steps"], w.get("why", ""), w.get("stack", "")):
                raise SystemExit(f"needs kind, title, line and steps: {w['title']}")
            con.execute("UPDATE wishes SET org=%s, dates=%s, bullets=%s WHERE title=%s",
                        (w.get("org", ""), w.get("dates", ""), json.dumps(w.get("bullets", [])), w["title"]))
        for place, cv in enumerate(data["cvs"]):
            mine = {x["title"] for x in cv["lines"]}
            wrong = (mine - titles) | ({a["by"] for a in cv["asks"] if a.get("by")} - mine)
            if wrong:
                raise SystemExit(f"{cv['key']}: no such line: {', '.join(sorted(wrong))}")
            if not con.execute("SELECT 1 FROM companies WHERE key=%s", (cv["key"],)).fetchone():
                raise SystemExit(f"no such company: {cv['key']}")
            con.execute("""INSERT INTO cvs(key,role,intro,send,warning,asks,lines,message,place) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(key) DO UPDATE SET role=excluded.role, intro=excluded.intro, send=excluded.send,
                warning=excluded.warning, asks=excluded.asks, lines=excluded.lines, message=excluded.message,
                place=excluded.place""",
                        (cv["key"], cv["role"], cv["intro"], cv.get("send", ""), cv.get("warning", ""),
                         json.dumps(cv["asks"]), json.dumps(cv["lines"]), json.dumps(cv.get("message", {})), place))
    print(f"{len(data['cvs'])} company CVs saved, from {len(data['lines'])} projects and jobs")
