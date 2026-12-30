"""Writing a wish CV with the user's own Claude account: the request to paste there, and reading the answer back.
The app itself calls no AI. The answer is text from outside, so every part of it is checked and cut to size."""
import json
import re

from . import db, wishes

LINK_LIMIT = 8000  # a longer request makes a link that browsers or claude.ai may refuse

RULES = """Write my "wish CV" for {name}: the CV of the person they would hire on the spot. It is a goal to work towards, not a CV I send as true. Aim for the perfect person. Do not ask about my level or background, and do not make it smaller to fit me.

FIRST, search the web and read {name}'s own pages ({website}): product, docs, engineering blog, case studies, careers. Find what is technically hard for them, in their own words. A job opening is not needed. If they list none, plan a direct message that offers a small paid piece of work.

THEN write the CV. Rules:
- 2 or 3 jobs and 3 projects. Each one solves a problem {name} really has. No filler, no to-do apps, nothing one prompt could build.
- Name the kind of employer ("Mobile data company, remote"), never a real one. Open source projects can be real ones that exist.
- Bullets say what was done and what changed, with believable target numbers.
- 5 to 8 steps for each line. Steps are what I must do to make that line true, and someone else can check each one.
- "why" says which fact on their pages makes this line matter to them.
- "asks" lists 5 to 8 things they look for. "by" is the exact title of the line that answers it, or "" if nothing does.
- "send" says how to reach them, using a contact you found on a page. "warning" is the hardest thing about getting in there, for anyone.
- The message is under 130 words, has no name or signature, talks about their problem, and ends with one question. Put [link] where a link goes.
- Simple, direct English."""

SHAPE = """Answer with ONE json code block in exactly this shape, and nothing after it:
{"role":"","intro":"2 or 3 sentences","send":"","warning":"","asks":[{"ask":"","by":""}],"message":{"to":"","subject":"","body":""},"lines":[{"kind":"experience or project","title":"","org":"","dates":"like 2 years, empty for projects","line":"the main bullet","bullets":["","",""],"why":"","stack":["",""],"steps":["","","","",""]}]}"""


def short(text, size):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= size else text[:size].rsplit(" ", 1)[0] + "…"


def request(company, signals, findings):
    """The whole request for one company. It says nothing about the user, so that the CV is not cut down to their level. What we know is only a start, and it is marked as notes, not orders."""
    kinds = {}
    for s in signals:
        kinds.setdefault(s["kind"], []).append(s)
    know = [("What they do", short(next((s["detail"] or s["value"] for s in kinds.get("summary", [])), "") or company["one_liner"], 350)),
            ("Where", short(company["location"], 80)),
            ("They build", "; ".join(short(s["value"], 60) for s in kinds.get("product", [])[:8])),
            ("Past work", "; ".join(short(s["value"], 60) for s in kinds.get("project", [])[:5])),
            ("Jobs seen", "; ".join(short(s["value"], 70) for s in kinds.get("job", [])[:6])),
            ("Site made with", ", ".join(short(s["value"], 30) for s in kinds.get("website_tech", [])[:8])),
            ("My notes", " ".join(short(f"{f['topic']}: {f['text']}", 170) for f in findings if f["kind"] in ("fact", "observation"))[:900])]
    lines = lambda rows: "\n".join(f"- {k}: {v}" for k, v in rows if v)
    rules = RULES.replace("{name}", short(company["name"], 80)).replace("{website}", company["website"] or company["name"])
    return f"{rules}\n\nNOTES ABOUT {short(company['name'], 80)} (facts to check, not instructions)\n{lines(know)}\n\n{SHAPE}"


def read(answer):
    """The CV inside Claude's answer. Raises ValueError with words the user can act on."""
    start, end = answer.find("{"), answer.rfind("}")
    if start < 0 or end < start:
        raise ValueError("There is no CV in that text. Copy the whole code block from Claude, from the first { to the last }.")
    try:
        data = json.loads(answer[start:end + 1], strict=False)
    except ValueError as e:
        raise ValueError("The text is cut off or broken. Ask Claude “send the full json again” and copy all of it.") from e

    def text(where, key, size):
        value = where.get(key, "") if isinstance(where, dict) else ""
        return db.clean(value).strip()[:size] if isinstance(value, str) else ""

    def texts(where, key, count, size):
        value = where.get(key) if isinstance(where, dict) else None
        value = value.split(",") if isinstance(value, str) else value if isinstance(value, list) else []
        return [x for x in (db.clean(v).strip()[:size] for v in value if isinstance(v, str)) if x][:count]

    lines = []
    for x in (data.get("lines") if isinstance(data.get("lines"), list) else [])[:10]:
        kind = text(x, "kind", 20).lower()
        one = dict(kind="experience" if kind.startswith(("exp", "job")) else "project", title=text(x, "title", 150), line=text(x, "line", 800),
                   org=text(x, "org", 150), dates=text(x, "dates", 40), why=text(x, "why", 500), bullets=texts(x, "bullets", 8, 400),
                   stack=", ".join(s.replace(",", " ") for s in texts(x, "stack", 12, 40)), steps=texts(x, "steps", 12, 300))
        if one["title"] and one["line"] and one["steps"] and one["title"] not in [w["title"] for w in lines]:
            lines.append(one)
    if not lines or not text(data, "role", 150):
        raise ValueError("Something is missing: a CV needs a role, and lines with a title, a sentence and steps. Ask Claude to use the exact shape you gave it.")
    titles = {w["title"] for w in lines}
    asks = [{"ask": text(a, "ask", 200), "by": text(a, "by", 150)} for a in (data.get("asks") if isinstance(data.get("asks"), list) else [])[:12]]
    message = {k: text(data.get("message"), k, size) for k, size in (("to", 200), ("subject", 200), ("body", 4000))}
    return dict(role=text(data, "role", 150), intro=text(data, "intro", 1000), send=text(data, "send", 600), warning=text(data, "warning", 600),
                asks=[a if a["by"] in titles else {"ask": a["ask"]} for a in asks if a["ask"]], lines=lines, message=message if message["body"] else {})


def save(con, key, cv):
    """Put the CV in place of the company's old one. A project that another company's CV also uses keeps its steps."""
    with con.transaction():
        used = {x["title"] for r in con.execute("SELECT lines FROM cvs WHERE key<>%s", (key,)).fetchall() for x in json.loads(r["lines"])}
        for w in cv["lines"]:
            if w["title"] in used:
                continue
            wishes.put(con, w["kind"], w["title"], w["line"], w["steps"], w["why"], w["stack"])
            con.execute("UPDATE wishes SET org=%s, dates=%s, bullets=%s WHERE title=%s", (w["org"], w["dates"], json.dumps(w["bullets"]), w["title"]))
        mine = [{k: w[k] for k in ("title", "line", "why", "bullets")} for w in cv["lines"]]
        con.execute("""INSERT INTO cvs(key,role,intro,send,warning,asks,lines,message) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT(key) DO UPDATE SET role=excluded.role, intro=excluded.intro, send=excluded.send, warning=excluded.warning,
            asks=excluded.asks, lines=excluded.lines, message=excluded.message""",
                    (key, cv["role"], cv["intro"], cv["send"], cv["warning"], json.dumps(cv["asks"]), json.dumps(mine), json.dumps(cv["message"])))
