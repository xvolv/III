import argparse
import sys
from pathlib import Path

from . import db, discover, logos, morning, resolve, scan, study, wishes

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
p = argparse.ArgumentParser(prog="python -m radar")
sub = p.add_subparsers(dest="cmd", required=True)
sub.add_parser("discover", help="find companies from all sources").add_argument("--source", help="only this source, e.g. hahu_jobs")
n = sub.add_parser("add", help="add one company by website")
n.add_argument("url")
s = sub.add_parser("scan", help="read company websites")
s.add_argument("--limit", type=int, default=100)
s.add_argument("--domain")
s.add_argument("--ethiopia", action="store_true", help="read all Ethiopian companies again")
s.add_argument("--source", help="only companies from this source, such as et_startups")
g = sub.add_parser("logos", help="get company logos")
g.add_argument("--limit", type=int, default=10000)
g.add_argument("--domain")
g.add_argument("--retry", action="store_true", help="try again where no logo was found")
m = sub.add_parser("morning", help="do the whole update: find, read, logos")
m.add_argument("--limit", type=int, default=300, help="new websites to read")
m.add_argument("--reread", type=int, default=100, help="older websites to check again")
e = sub.add_parser("page", help="save one extra public page as evidence")
e.add_argument("domain")
e.add_argument("url")
i = sub.add_parser("study", help="import study JSON files")
i.add_argument("files", nargs="+", type=Path)
v = sub.add_parser("wishes", help="load wish CV lines from a JSON file")
v.add_argument("file", type=Path)
w = sub.add_parser("web", help="open the local UI")
w.add_argument("--port", type=int, default=8020)
a = p.parse_args()

if a.cmd == "web":
    import uvicorn
    uvicorn.run("radar.web:app", host="127.0.0.1", port=a.port)
else:
    con = db.connect()
    db.setup(con)
    if a.cmd == "discover":
        discover.run(con, a.source)
        resolve.run(con)
    elif a.cmd == "add":
        print("http://127.0.0.1:8020/company/%s" % cid if (cid := resolve.add(con, a.url)) else "not a company website")
    elif a.cmd == "scan":
        scan.run(con, a.limit, a.domain, source=a.source, ethiopian=a.ethiopia)
    elif a.cmd == "logos":
        logos.run(con, a.limit, a.domain, a.retry)
    elif a.cmd == "morning":
        morning.run(a.limit, a.reread)
    elif a.cmd == "wishes":
        wishes.load(con, a.file)
    elif a.cmd == "page":
        scan.save_page(con, a.domain, a.url)
    else:
        for f in a.files:
            study.load(con, f)
    con.close()
