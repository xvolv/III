"""Wish CVs: for each company, the CV of the person it would hire on the spot. Each CV is its own text, free to edit."""
import json
import re

from . import db

KINDS = {"experience": "Experience", "project": "Projects"}
IDEA = {"why": "Why it fits them", "exists": "What already exists", "weak": "The weak point", "rivals": "The competition"}
TOPICS = ("Money", "Systems", "AI", "Data", "Products")
SKILLS = {  # how a CV groups them; anything else is under Tools
    "Languages": "Python, Rust, TypeScript, JavaScript, SQL, Go, PHP, Dart",
    "Backend and data": "PostgreSQL, MySQL, FastAPI, Node.js, NestJS, Laravel, Redis, Kafka, OpenAPI, Payments, Data pipelines, Data modeling, "
                        "Database performance, Web crawling, Data matching, Static analysis, Search, Offline sync, Image processing, ERPNext, n8n, WhatsApp API, Security",
    "Frontend": "React, Next.js, Tailwind CSS, Flutter",
    "AI": "LLMs, Claude Code, AI evaluation, OCR, Computer vision, PyTorch, Speech, Hasab API, Knowledge graphs",
}


def text(where, key, size):
    """One text field out of a form or an answer from outside, cleaned and cut to size."""
    value = where.get(key, "") if isinstance(where, dict) else ""
    return db.clean(value).strip()[:size] if isinstance(value, str) else ""


def texts(where, key, count, size):
    """The same for a list, which may also arrive as text with commas."""
    value = where.get(key) if isinstance(where, dict) else None
    value = value.split(",") if isinstance(value, str) else value if isinstance(value, list) else []
    return list(dict.fromkeys(x for x in (db.clean(v).strip()[:size] for v in value if isinstance(v, str)) if x))[:count]


def line(raw):
    """One job or project of a CV, or None when it has no title or says nothing."""
    kind = text(raw, "kind", 20).lower()
    one = dict(kind="experience" if kind.startswith(("exp", "job")) else "project", title=text(raw, "title", 150), org=text(raw, "org", 150),
               dates=text(raw, "dates", 40), line=text(raw, "line", 800), why=text(raw, "why", 500),
               bullets=texts(raw, "bullets", 10, 600), stack=texts(raw, "stack", 15, 40))
    return one if one["title"] and one["line"] else None


def every(con, key=None):
    """The CVs in the order to go after them, or only the one for this company."""
    rows = con.execute("SELECT * FROM cvs WHERE %s::text IS NULL OR key=%s ORDER BY place, key", (key, key)).fetchall()
    return [dict(key=r["key"], role=r["role"], intro=r["intro"], send=r["send"], warning=r["warning"], wish=bool(r["note"]),
                 asks=[a["ask"] for a in json.loads(r["asks"])], message=json.loads(r["message"]),
                 items=[w for w in map(line, json.loads(r["lines"])) if w]) for r in rows]


def projects(con):
    """Every project the CVs name and every added idea, once: its text, the plan to build it and the companies it is for."""
    out = {}
    for cv in every(con):
        for w in cv["items"]:
            if w["kind"] == "project":
                out.setdefault(w["title"], dict(title=w["title"], line=w["line"], stack=w["stack"], companies=[]))["companies"].append(cv["key"])
    plans = {}
    for r in con.execute("SELECT * FROM projects"):
        plans[r["title"]] = dict(topic=r["topic"], hard=r["hard"], place=r["place"], idea=bool(r["line"]),
                                 **{k: json.loads(r[k]) for k in ("steps", "tests", "goals", "extra")})
        if r["line"]:
            p = out.setdefault(r["title"], dict(title=r["title"], line=r["line"], stack=json.loads(r["stack"]), companies=[]))
            p["companies"] = list(dict.fromkeys(p["companies"] + json.loads(r["companies"])))
    none = dict(topic="", hard="", place=1000, idea=False, steps=[], tests=[], goals=[], extra={})  # a project from a newly written CV has no plan yet
    return sorted((p | plans.get(t, none) for t, p in out.items()), key=lambda p: (p["place"], -len(p["companies"]), p["title"]))


def add_idea(con, key, idea):
    """Put one idea in the list. When a project with this title is already there, it only gets one more company."""
    old = con.execute("SELECT companies, line FROM projects WHERE title=%s FOR UPDATE", (idea["title"],)).fetchone()
    companies = json.dumps(list(dict.fromkeys((json.loads(old["companies"]) if old else []) + [key])))
    if old:
        con.execute("UPDATE projects SET companies=%s, line=CASE WHEN line='' THEN %s ELSE line END WHERE title=%s", (companies, idea["line"], idea["title"]))
        return
    con.execute("""INSERT INTO projects(title,topic,line,hard,steps,tests,goals,stack,companies,extra,place) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,0)""",
                (idea["title"], idea["topic"], idea["line"], idea["hard"], *(json.dumps(idea[k]) for k in ("steps", "tests", "goals", "stack")),
                 companies, json.dumps(idea["extra"])))


def brief(p, names):
    """One project as text that any AI can work from."""
    out = [f"# {p['title']}", p["line"], f"**Skills:** {', '.join(p['stack'])}" if p["stack"] else "",
           f"**Useful for:** {', '.join(names)}" if names else "", f"## The hard part\n{p['hard']}" if p["hard"] else ""]
    out += [f"## {title}\n{p['extra'][k]}" for k, title in IDEA.items() if p["extra"].get(k)]
    if p["extra"].get("evidence"):
        out.append("## Found in their code\n" + "\n".join("- " + x for x in p["extra"]["evidence"]))
    for key, title in (("steps", "Build it"), ("tests", "Try to break it"), ("goals", "Numbers to reach")):
        if p[key]:
            out.append(f"## {title}\n" + "\n".join((f"{i}. " if key == "steps" else "- ") + x for i, x in enumerate(p[key], 1)))
    return "\n\n".join(x for x in out if x)


def skill_groups(items):
    """The skills of these lines, grouped for a CV, the most important line's first."""
    group = {s: name for name, some in SKILLS.items() for s in some.split(", ")}
    out = {name: [] for name in (*SKILLS, "Tools")}
    for s in dict.fromkeys(s for w in items for s in w["stack"]):
        out[group.get(s, "Tools")].append(s)
    return {name: some for name, some in out.items() if some}


def save(con, key, cv):
    """Put this CV in place of the company's old one."""
    con.execute("""INSERT INTO cvs(key,role,intro,send,warning,asks,lines,message,note) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT(key) DO UPDATE SET role=excluded.role, intro=excluded.intro, send=excluded.send, warning=excluded.warning,
        asks=excluded.asks, lines=excluded.lines, message=excluded.message, note=excluded.note""",
                (key, cv["role"], cv["intro"], cv["send"], cv["warning"], json.dumps([{"ask": a} for a in cv["asks"]]),
                 json.dumps(cv["items"]), json.dumps(cv["message"]), int(cv["wish"])))


def about_me(con):
    row = con.execute("SELECT name, contact, education FROM me").fetchone()
    return {k: "\n".join(filter(None, map(str.strip, row[k].splitlines()))) if row else "" for k in ("name", "contact", "education")}


def reach(contact):
    """Each contact line as what it is (which icon), its text, and the link behind it when there is one."""
    out = []
    for x in filter(None, map(str.strip, contact.splitlines())):
        bare = re.sub(r"^(https?://)?(www\.)?", "", x, flags=re.I).rstrip("/")
        host = bare.split("/")[0].lower()
        site = {"linkedin.com": "linkedin", "github.com": "github", "x.com": "x", "twitter.com": "x", "t.me": "telegram"}
        if re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", x):
            out.append(dict(kind="email", text=x, url="mailto:" + x))
        elif re.fullmatch(r"\+?[\d\s()-]{7,}", x):
            out.append(dict(kind="phone", text=x, url="tel:" + re.sub(r"[^\d+]", "", x)))
        elif re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}", host) and " " not in bare:
            out.append(dict(kind=site.get(host, "website"), text=bare, url="https://" + bare))
        else:
            out.append(dict(kind="" if "@" in x or ":" in x else "place", text=x, url=""))
    order = ("place", "phone", "email", "linkedin", "github", "website", "x", "telegram", "")
    return sorted(out, key=lambda r: order.index(r["kind"]))


def save_me(con, name, contact, education):
    con.execute("""INSERT INTO me(id,name,contact,education) VALUES(1,%s,%s,%s) ON CONFLICT(id) DO UPDATE SET
        name=excluded.name, contact=excluded.contact, education=excluded.education""",
                [db.clean(x).strip()[:1000] for x in (name, contact, education)])


def markdown(me, cv):
    """The same CV as text, for companies that only read .md files."""
    out = [f"# {me['name'] or 'Your name'}", " · ".join(me["contact"].splitlines()),
           f"**{cv['role']}**" if cv["role"] else "", cv["intro"]]
    for kind, title in KINDS.items():
        mine = [w for w in cv["items"] if w["kind"] == kind]
        out += [f"## {title}"] if mine else []
        for w in mine:
            out.append(f"### {w['title']}\n" + " · ".join(filter(None, (w["org"], w["dates"]))))
            out.append("\n".join(f"- {b}" for b in [w["line"], *w["bullets"]]))
    if skills := skill_groups(cv["items"]):
        out += ["## Skills", "\n".join(f"- **{k}:** {', '.join(v)}" for k, v in skills.items())]
    if me["education"]:
        out += ["## Education", me["education"]]
    return "\n\n".join(x for x in out if x) + "\n"
