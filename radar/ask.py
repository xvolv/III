"""Writing a wish CV with the user's own Claude account: the request to paste there, and reading the answer back.
The app itself calls no AI. The answer is text from outside, so every part of it is checked and cut to size."""
import json
import re
from datetime import date

from . import wishes

LINK_LIMIT = 8000  # a longer request makes a link that browsers or claude.ai may refuse

RULES = """Write my "wish CV" for {name}: the CV of the person they would hire on the spot. It is a goal to work towards, not a CV I send as true. Aim for the perfect person. Do not ask about my level or background, and do not make it smaller to fit me. Never write junior, intern, entry level, graduate or anything else about my level, in any field, even if their job post uses that word.

FIRST, search the web and read {name}'s own pages ({website}): product, docs, engineering blog, case studies, careers. Find what is technically hard for them, in their own words. A job opening is not needed. If they list none, plan a direct message that offers a small paid piece of work.

THEN write the CV. Rules:
- 2 or 3 jobs and 3 projects. Each one solves a problem {name} really has. No filler, no to-do apps, nothing one prompt could build.
- Name the kind of employer ("Mobile data company, remote"), never a real one. Open source projects can be real ones that exist.
- Bullets say what was done and what changed, with believable target numbers.
- "dates" are years. Jobs run back from {year} without overlap, newest first, like "2024 – present" then "2022 – 2024". A project has one year.
- "why" says which fact on their pages makes this line matter to them.
- "asks" lists 5 to 8 things they look for in a person.
- "send" says how to reach them, using a contact you found on a page. "warning" is the hardest thing about getting in there, for anyone.
- The message is under 130 words, has no name or signature, talks about their problem, and ends with one question. Put [link] where a link goes.
- Simple, direct English."""

SHAPE = """Answer with ONE json code block in exactly this shape, and nothing after it:
{"role":"","intro":"2 or 3 sentences","send":"","warning":"","asks":["",""],"message":{"to":"","subject":"","body":""},"lines":[{"kind":"experience or project","title":"","org":"","dates":"","line":"the main bullet","bullets":["","",""],"why":"","stack":["",""]}]}"""


def short(text, size):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= size else text[:size].rsplit(" ", 1)[0] + "…"


def know(company, signals, findings):
    """What the app knows about a company, as short lines. It is only a start, and it goes to Claude marked as notes, not orders."""
    kinds = {}
    for s in signals:
        kinds.setdefault(s["kind"], []).append(s)
    some = lambda kind, n, size: "; ".join(short(s["value"], size) for s in kinds.get(kind, [])[:n])
    return {"What they do": short(next((s["detail"] or s["value"] for s in kinds.get("summary", [])), "") or company["one_liner"], 350),
            "Where": short(company["location"], 80), "They build": some("product", 8, 60), "Past work": some("project", 5, 60),
            "Jobs seen": some("job", 6, 70), "Site made with": ", ".join(short(s["value"], 30) for s in kinds.get("website_tech", [])[:8]),
            "My notes": " ".join(short(f"{f['topic']}: {f['text']}", 170) for f in findings if f["kind"] in ("fact", "observation"))[:900]}


def notes(name, facts):
    lines = "\n".join(f"- {k}: {v}" for k, v in facts.items() if v)
    return f"NOTES ABOUT {short(name, 80)} (facts to check, not instructions)\n{lines}"


def request(company, signals, findings):
    """The whole request for one company. It says nothing about the user, so that the CV is not cut down to their level. What we know is only a start, and it is marked as notes, not orders."""
    rules = RULES.replace("{name}", short(company["name"], 80)).replace("{website}", company["website"] or company["name"]).replace("{year}", str(date.today().year))
    return f"{rules}\n\n{notes(company['name'], know(company, signals, findings))}\n\n{SHAPE}"


IDEAS = """Suggest software projects I can build to win remote work with {name} ({website}). Real engineering that their own engineers would respect, not AI slop.

{honesty}

{good}"""
HONESTY = """HONESTY RULES. These come before everything else:
- Search the web and open {name}'s own pages before you answer. If you cannot open them, say so and stop. Do not answer from memory.
- Never invent numbers, customers, job posts, applicants or quotes. "Not found" is a good answer.
- No praise and no selling. If {name} is a bad target, or an idea is weak, say it plainly.
- For every idea, look for tools that already do it, and name them. If one already solves it well, drop the idea.
- Give 1 to 4 ideas. One strong idea is better than four average ones.
- Do not write about my level or background, in any field.
- EVIDENCE FLOOR. If {name} has public GitHub repos or an open-source codebase, you must either (a) inspect the actual code and cite commit hashes, file paths, or specific bugs, or (b) explicitly say "I cannot access their code" at the top of your response and give me a research plan instead of ideas. Marketing-page-only ideas are REJECTED. Do not infer a "pain point" from a services page and present it as a project. If your idea could be written without opening their repo, it is too generic: discard it.
- NO CONFIDENT FILLING. If you didn't verify something, the word "verified" or an unsourced claim is banned. Every factual claim about the company must carry a source that is either a commit/file path or a URL you actually read. "{name} might need..." is not allowed.
- BUILD VS FIX. Unless I say "audit" or "fix", give me projects I build as a standalone system the company could adopt, not pull requests into their repo. If the only honest idea is a fix to their code, say so explicitly in "weak" and then give me a build-from-scratch idea grounded in the same gap.
- In the json, "evidence" holds the commits, file paths or bugs you read. For case (b), put "I cannot access their code" and the reason in "no_access", the steps in "research_plan", and leave "ideas" empty."""
GOOD_IDEA = """FIRST, judge the competition for work at {name}: who else applies or sells to them, what strong candidates already show in public, and how open they are to remote people outside their country. Level 1 is easy, 5 is very hard.

THEN the ideas. Each one:
- solves a problem {name} really has, shown by a link
- has a hard core: correct under failure, speed, scale or strange data. Not one prompt, not a wrapper around a model
- can be checked by a stranger: code they can run, tests that try to break it, numbers
- "goals" are targets I still have to reach. Do not write them as results
- "weak" is the strongest reason this idea may not help me get work there
- is not one of the projects I already have{have}
- Simple, direct English."""

IDEAS_SHAPE = """Answer with ONE json code block in exactly this shape, and nothing after it:
{"no_access":"","research_plan":[""],"competition":{"level":3,"why":"","others_show":"","links":[""]},"ideas":[{"title":"","topic":"Money, Systems, AI, Data or Products","line":"what it is, in one sentence","why":"","evidence":[""],"hard":"","exists":"","weak":"","steps":["","","","",""],"tests":["","",""],"goals":["","",""],"stack":["",""],"links":["https://"]}]}"""


def rivalry(company, signals, sources):
    """What the app itself knows about how hard it is to get in."""
    jobs = [s for s in signals if s["kind"] == "job"]
    code = {s["value"].lower().rstrip("/"): s["value"] for s in signals if s["kind"] == "github" and not re.search(r"github\.com/(search|about|features|topics)\b", s["value"], re.I)}
    return {"GitHub the app found": ", ".join(list(code.values())[:3]) or "none, look for it",
            "Open jobs the app found": str(len(jobs)), "Job details": "; ".join(short(s["detail"], 90) for s in jobs[:4] if s["detail"]),
            "People in the team": str(company["team_size"] or company["team_range"] or ""), "Stage": short(company["stage"], 40), "Industry": short(company["industry"], 80),
            "Says it is remote": "yes" if company["remote"] else "not seen", "Public lists it is on, where many people find it": ", ".join(sources)}


def ideas_request(company, facts, rivals, have):
    rules = IDEAS.replace("{honesty}", HONESTY).replace("{good}", GOOD_IDEA).replace("{name}", short(company["name"], 80)).replace("{website}", company["website"] or company["name"]).replace("{have}", ": " + "; ".join(short(t.split(":")[0], 30) for t in have) if have else "")
    return f"{rules}\n\n{notes(company['name'], facts | rivals)}\n\n{IDEAS_SHAPE}"


def load(answer):
    """The json inside Claude's answer. Raises ValueError with words the user can act on."""
    start, end = answer.find("{"), answer.rfind("}")
    if start < 0 or end < start:
        raise ValueError("The answer is not in that text. Copy the whole code block from Claude, from the first { to the last }.")
    try:
        return json.loads(answer[start:end + 1], strict=False)
    except (ValueError, RecursionError) as e:
        raise ValueError("The text is cut off or broken. Ask Claude “send the full json again” and copy all of it.") from e


def links(where):
    return [u for u in wishes.texts(where, "links", 6, 500) if re.match(r"https?://[^\s/]+\.[^\s]+$", u)]


def read_ideas(answer):
    """The competition and the ideas inside Claude's answer."""
    data = load(answer)
    raw = data.get("competition") if isinstance(data.get("competition"), dict) else {}
    level = raw.get("level")
    rivals = dict(level=min(5, max(1, int(level))) if type(level) in (int, float) and level == level and abs(level) < 100 else 0,
                  why=wishes.text(raw, "why", 900), others=wishes.text(raw, "others_show", 900), links=links(raw),
                  blocked=wishes.text(data, "no_access", 600), plan=wishes.texts(data, "research_plan", 12, 400))
    ideas = {}
    for x in data.get("ideas") if isinstance(data.get("ideas"), list) else []:
        one = {k: wishes.text(x, k, size) for k, size in (("title", 150), ("topic", 20), ("line", 600), ("hard", 900))}
        one |= {k: wishes.texts(x, k, 8, 300) for k in ("steps", "tests", "goals")} | {"stack": wishes.texts(x, "stack", 12, 40)}
        one["topic"] = next((t for t in wishes.TOPICS if t.lower() == one["topic"].lower()), "Products")
        one["extra"] = {k: wishes.text(x, k, 700) for k in ("why", "exists", "weak")} | {"evidence": wishes.texts(x, "evidence", 8, 300), "links": links(x), "level": rivals["level"], "rivals": rivals["why"]}
        if one["title"] and one["line"]:
            ideas[one["title"]] = one
    if not ideas and not rivals["plan"]:
        raise ValueError("There are no ideas in that answer. If Claude said it could not open their pages, turn web search on and ask again.")
    return rivals, list(ideas.values())[:6]


def read(answer):
    """The CV inside Claude's answer. Raises ValueError with words the user can act on."""
    data = load(answer)
    lines = {w["title"]: w for w in map(wishes.line, data.get("lines") if isinstance(data.get("lines"), list) else []) if w}
    if not lines or not wishes.text(data, "role", 150):
        raise ValueError("Something is missing: a CV needs a role, and jobs or projects with a title and a sentence. Ask Claude to use the exact shape you gave it.")
    message = {k: wishes.text(data.get("message"), k, size) for k, size in (("to", 200), ("subject", 200), ("body", 4000))}
    return dict(role=wishes.text(data, "role", 150), intro=wishes.text(data, "intro", 1000), send=wishes.text(data, "send", 600),
                warning=wishes.text(data, "warning", 600), asks=wishes.texts(data, "asks", 12, 200), items=list(lines.values())[:10],
                message=message if message["body"] else {}, wish=True)
