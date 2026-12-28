"""Search several open job sites at once for remote jobs you can do from your country. No login, no keys.

    python job_search.py                                             every site, with the settings below
    python job_search.py --keywords python "react developer"         your own keywords
    python job_search.py --sites himalayas remotive                  only these sites
    python job_search.py --experience mid-senior --job-type contract --date-posted week
    python job_search.py --list                                      show the sites that are plugged in

Results go to job_results.csv. Each run keeps old jobs, adds new ones and drops expired ones.
Apply through the link in the file, and do not repost the jobs on other job boards: the sites ask for this.

ADD A SITE: write one function like those under "SITES" and put @site("name") above it. It gets (http, o), where o
holds your options, and yields job(...) for each job. Nothing else has to change. Use sites that offer an API or feed.
"""
import argparse
import csv
import html
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

# ---- change these ----
KEYWORDS = ["python", "full stack", "backend", "frontend", "AI engineer", "automation", "developer"]
LOCATION = "Ethiopia"
REGIONS = ["Africa", "EMEA"]  # wider areas that include your country
PAGES = 3                     # per keyword, on sites that have pages
# ----------------------

HERE = Path(__file__).parent
FILE = HERE / "job_results.csv"
COLUMNS = ["found", "site", "company", "title", "level", "type", "salary", "open_to", "posted", "expires", "link"]
EXPERIENCE = {"entry": ("Entry-level", r"entry|junior|intern"), "mid-senior": ("Mid-level,Senior", r"mid|senior"),
              "manager": ("Manager", r"manager"), "director": ("Director", r"director"), "executive": ("Executive", r"executive")}
JOB_TYPE = {"full-time": ("Full Time", r"full"), "part-time": ("Part Time", r"part"),
            "contract": ("Contractor", r"contract|freelance"), "internship": ("Intern", r"intern")}
DAYS = {"any": 0, "day": 1, "week": 7, "month": 30}
SITES = {}


def site(name):
    def plug(fn):
        SITES[name] = fn
        return fn
    return plug


def job(company, title, link, open_to="", posted="", expires="", level="", type="", pay=()):
    low, high, *unit = [*pay, "", ""][:4] if pay else ("", "")
    amount = "-".join(str(x) for x in dict.fromkeys((low, high)) if x)
    return dict(company=company, title=title, link=link, open_to=open_to, posted=str(posted or "")[:10],
                expires=str(expires or "")[:10], level=level, type=type,
                salary=" ".join([amount, *(u for u in unit if u)]) if amount else "")


def day(stamp):
    return datetime.fromtimestamp(int(stamp)).date().isoformat() if stamp else ""


def get(http, url, **params):
    for wait in (5, 20, 60, None):
        r = http.get(url, params=params or None)
        if r.status_code != 429 or wait is None:
            r.raise_for_status()
            return r
        after = r.headers.get("Retry-After", "")
        time.sleep(min(int(after), 120) if after.isdigit() else wait)


def matches(o, *texts):
    """For sites without a search of their own: every word of a keyword is in the title or tags."""
    words = set(re.findall(r"[\w+#.]+", " ".join(texts).lower()))
    return any(set(k.lower().split()) <= words for k in o.keywords)


# ---------------- SITES ----------------

@site("himalayas")
def himalayas(http, o):
    extra = {"seniority": EXPERIENCE[o.experience][0]} if o.experience else {}
    if o.job_type:
        extra["employment_type"] = JOB_TYPE[o.job_type][0]
    for keyword in o.keywords:
        for page in range(1, o.pages + 1):
            found = get(http, "https://himalayas.app/jobs/api/search", q=keyword, country=o.location, sort="recent",
                        ai_training="hide", page=page, **extra).json()["jobs"]
            for x in found:
                places = x.get("locationRestrictions") or []
                # The site has already checked that people in your country can apply.
                where = "Worldwide" if not places else o.location if len(places) == 1 else f"{o.location} and {len(places) - 1} more"
                yield job(x["companyName"], x["title"], x["applicationLink"], where, day(x.get("pubDate")), day(x.get("expiryDate")),
                          ", ".join(x.get("seniority") or []), x.get("employmentType") or "",
                          (x.get("minSalary"), x.get("maxSalary"), x.get("currency"), x.get("salaryPeriod")))
            if not found:
                break
            time.sleep(1)


@site("remotive")
def remotive(http, o):
    for x in get(http, "https://remotive.com/api/remote-jobs").json()["jobs"]:
        if matches(o, x["title"], *x["tags"]):
            yield job(x["company_name"], x["title"], x["url"], x["candidate_required_location"], x["publication_date"],
                      type=x["job_type"].replace("_", " "), pay=(x["salary"], ""))


@site("remoteok")
def remoteok(http, o):
    for x in get(http, "https://remoteok.com/api").json()[1:]:  # the first item is their terms
        if matches(o, x["position"], *x["tags"]):
            yield job(x["company"], x["position"], x["url"], x.get("location") or "", x["date"],
                      pay=(x.get("salary_min"), x.get("salary_max"), "USD", "yearly"))


@site("jobicy")
def jobicy(http, o):
    for x in get(http, "https://jobicy.com/api/jobs", count=50).json()["jobs"]:
        if matches(o, x["jobTitle"]):
            yield job(x["companyName"], x["jobTitle"], x["url"], x["jobGeo"], x["pubDate"], x.get("expiryDate"), x.get("jobLevel") or "",
                      ", ".join(x.get("jobType") or []), (x.get("salaryMin"), x.get("salaryMax"), x.get("salaryCurrency"), x.get("salaryPeriod")))


@site("weworkremotely")
def weworkremotely(http, o):
    for x in ET.fromstring(get(http, "https://weworkremotely.com/remote-jobs.rss").content).iter("item"):
        company, _, title = x.findtext("title", "").partition(": ")
        if title and matches(o, title):
            countries = x.findtext("country") or ""  # when given, this is the exact list
            where = (o.location if o.location.lower() in countries.lower() else "other countries") if countries else x.findtext("region", "")
            yield job(company, title, x.findtext("link", "").strip(), where, parsedate_to_datetime(x.findtext("pubDate")).date(),
                      type=x.findtext("type") or "")


@site("linkedin")
def linkedin(http, o):
    """Companies you collected yourself. Reads linkedin.csv, one per line: name, website, linkedin link."""
    path = HERE / "linkedin.csv"
    if not path.exists():
        print("  linkedin: add names to linkedin.csv to use this one")
        return
    with path.open(encoding="utf-8-sig", newline="") as f:
        for name, *rest in filter(None, csv.reader(f, skipinitialspace=True)):
            if name.strip() and name.strip().lower() not in ("name", "company"):
                links = [x.strip() for x in rest if "." in x]
                yield job(name.strip(), "(company you collected)", links[-1] if links else f"linkedin.csv: {name.strip()}", o.location)

# ---------------------------------------


def allowed(j, o):
    """Can someone in your country apply? Says no when the job names only other places."""
    where = j["open_to"]
    areas = [o.location, "worldwide", "anywhere", "global", *(REGIONS if o.location == LOCATION else [])]
    if o.location.lower() != "south africa":
        where = re.sub(r"\bsouth africa\b", "one country", where, flags=re.I)  # not the whole of Africa
    if where and not re.search("|".join(rf"\b{re.escape(a)}\b" for a in areas), where, re.I):
        return False
    if o.date_posted != "any" and j["posted"] and j["posted"] < (date.today() - timedelta(DAYS[o.date_posted])).isoformat():
        return False
    # A site that does not state the level or type gets the benefit of the doubt.
    return not (o.experience and j["level"] and not re.search(EXPERIENCE[o.experience][1], j["level"], re.I)
                or o.job_type and j["type"] and not re.search(JOB_TYPE[o.job_type][1], j["type"], re.I))


def load():
    if not FILE.exists():
        return {}
    with FILE.open(encoding="utf-8-sig", newline="") as f:
        return {r["link"]: r for r in csv.DictReader(f) if not r["expires"] or r["expires"] >= date.today().isoformat()}


def save(jobs):
    """Write a full new copy first, so an interrupted run cannot damage the list."""
    part = FILE.with_suffix(".part")
    with part.open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.DictWriter(f, COLUMNS)
        out.writeheader()
        for r in sorted(jobs.values(), key=lambda r: (r["found"], r["posted"]), reverse=True):
            # A leading = + - or @ would make Excel run the text as a formula.
            out.writerow({k: "'" + v if v[:1] in ("=", "+", "-", "@") else v for k, v in r.items()})
    try:
        part.replace(FILE)
    except PermissionError:
        sys.exit(f"{FILE.name} is open in another program. Close it and run again. This run's results are in {part.name}")


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description="Search open job sites for remote jobs.")
    p.add_argument("--keywords", nargs="+", default=KEYWORDS, help="one or more; put phrases in quotes")
    p.add_argument("--location", default=LOCATION)
    p.add_argument("--sites", nargs="+", choices=SITES, default=list(SITES))
    p.add_argument("--experience", choices=EXPERIENCE)
    p.add_argument("--job-type", choices=JOB_TYPE)
    p.add_argument("--date-posted", choices=DAYS, default="any")
    p.add_argument("--pages", type=int, default=PAGES)
    p.add_argument("--list", action="store_true", help="show the sites that are plugged in")
    o = p.parse_args()
    if o.list:
        return print("\n".join(SITES))
    jobs, fresh = load(), []
    with httpx.Client(timeout=40, follow_redirects=True, headers={"User-Agent": "CompanyRadar/0.1 (personal research)"}) as http:
        for name in o.sites:
            seen = new = 0
            try:
                for j in SITES[name](http, o):
                    j = {k: html.unescape(str(v or "")).strip() for k, v in j.items()}
                    if not j["link"] or not allowed(j, o):
                        continue
                    seen += 1
                    if j["link"] not in jobs:
                        jobs[j["link"]] = j = {"found": date.today().isoformat(), "site": name, **j}
                        fresh.append(j)
                        new += 1
            except Exception as e:  # one broken site must not stop the others
                print(f"  {name}: stopped early, {type(e).__name__}: {e}")
            save(jobs)  # after every site, so nothing is lost if it stops
            print(f"{name}: {seen} matching, {new} new")
    print(f"\n{len(fresh)} new. {len(jobs)} in total at {len({r['company'] for r in jobs.values()})} companies, in {FILE}")


if __name__ == "__main__":
    main()
