"""Import a written study (JSON). A fact is rejected unless its quote is on a page we actually saved."""
import json
import re

from . import db

PLAIN = str.maketrans({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"', 0x2013: "-", 0x2014: "-"})


def norm(s):
    return re.sub(r"\s+", " ", s.translate(PLAIN)).strip().lower()


def check(con, cid, f):
    """Return the reason a finding is unacceptable, or None."""
    if f.get("kind") not in db.FINDING_KINDS:
        return f"kind must be one of {db.FINDING_KINDS}"
    if not f.get("text") or not f.get("topic"):
        return "needs topic and text"
    if f["kind"] in ("fact", "observation"):
        if not f.get("quote") or not f.get("source_url"):
            return "needs quote and source_url"
        texts = con.execute("""SELECT text FROM pages WHERE company_id=%s AND url=%s
            UNION ALL SELECT excerpt FROM sources WHERE company_id=%s AND url=%s AND excerpt IS NOT NULL""",
                            (cid, f["source_url"]) * 2)
        if not any(norm(f["quote"]) in norm(t[0]) for t in texts):
            return "quote not found on the saved source page"
    return None


def load(con, path):
    data = json.loads(path.read_text(encoding="utf-8"))
    row = con.execute("SELECT id,status FROM companies WHERE key=%s", (data["company"],)).fetchone()
    if not row:
        raise SystemExit(f"unknown company: {data['company']}")
    problems = [(f, why) for f in data["findings"] if (why := check(con, row["id"], f))]
    if problems:
        for f, why in problems:
            print(f"REJECTED ({why}): {f.get('text')}")
        raise SystemExit(f"{path.name}: nothing imported, fix {len(problems)} finding(s)")
    with con.transaction():
        con.execute("DELETE FROM findings WHERE company_id=%s", (row["id"],))
        con.cursor().executemany("""INSERT INTO findings(company_id,kind,topic,text,quote,source_url,created_at)
            VALUES(%s,%s,%s,%s,%s,%s,%s)""", [(row["id"], f["kind"], f["topic"], f["text"], f.get("quote"),
                                       f.get("source_url"), db.now()) for f in data["findings"]])
        if row["status"] in ("new", "interesting"):
            con.execute("UPDATE companies SET status='studied' WHERE id=%s", (row["id"],))
    print(f"{data['company']}: {len(data['findings'])} findings imported")
