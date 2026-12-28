"""Find remote jobs, and the companies behind them, on Himalayas. Free public API: no login, no key.

The filters work like a job search page: keywords, location, experience, job type, date posted.

    python himalayas_search.py                                              uses the settings below
    python himalayas_search.py --keywords python "react developer"          your own keywords
    python himalayas_search.py --location Kenya --experience mid-senior     another place and level
    python himalayas_search.py --job-type contract --date-posted week       recent contract work
    python himalayas_search.py --local                                      skip jobs open to the whole world
    python himalayas_search.py --help                           everything you can change
Results are added to himalayas_jobs.csv. Each run keeps the old jobs, adds new ones and drops expired ones.
API: https://himalayas.app/api   Terms: apply through the given link, name Himalayas as the source,
and do not pass the jobs on to other job boards.
"""
import argparse
import csv
import sys
import time
from datetime import date, datetime
from pathlib import Path

import httpx

# ---- change these ----
KEYWORDS = ["python", "full stack developer", "backend", "frontend", "AI engineer", "automation"]
LOCATION = "Ethiopia"  # a country name or two-letter code
MAX_PAGES = 5          # per keyword, 20 jobs a page
# ----------------------

API = "https://himalayas.app/jobs/api/search"
FILE = Path(__file__).parent / "himalayas_jobs.csv"
EXPERIENCE = {"internship": "Entry-level", "entry": "Entry-level", "associate": "Mid-level", "mid-senior": "Mid-level,Senior",
              "manager": "Manager", "director": "Director", "executive": "Executive"}
JOB_TYPE = {"full-time": "Full Time", "part-time": "Part Time", "contract": "Contractor", "temporary": "Temporary",
            "internship": "Intern", "volunteer": "Volunteer"}
DATE_POSTED = {"any": 0, "day": 1, "week": 7, "month": 30}
COLUMNS = ["found", "company", "title", "level", "type", "salary", "open_to", "posted", "expires", "search", "link"]


def options():
    p = argparse.ArgumentParser(description="Find remote jobs on Himalayas.")
    p.add_argument("--keywords", nargs="+", default=KEYWORDS, help="one or more; put phrases in quotes")
    p.add_argument("--location", default=LOCATION)
    p.add_argument("--experience", choices=EXPERIENCE)
    p.add_argument("--job-type", choices=JOB_TYPE)
    p.add_argument("--date-posted", choices=DATE_POSTED, default="any")
    p.add_argument("--pages", type=int, default=MAX_PAGES, help="most pages per keyword")
    p.add_argument("--local", action="store_true", help="skip jobs that are open to the whole world")
    p.add_argument("--ai-training", action="store_true", help="include data annotation and AI tutoring gigs")
    return p.parse_args()


def get(http, params):
    for wait in (5, 20, 60, None):
        r = http.get(API, params=params)
        if r.status_code != 429 or wait is None:
            r.raise_for_status()
            return r.json()["jobs"]
        after = r.headers.get("Retry-After", "")
        wait = min(int(after), 120) if after.isdigit() else wait
        print(f"  Himalayas asked us to slow down, waiting {wait}s")
        time.sleep(wait)


def day(stamp):
    return datetime.fromtimestamp(int(stamp)).date().isoformat() if stamp else ""


def row(job, search):
    places = job.get("locationRestrictions") or []
    low, high = job.get("minSalary"), job.get("maxSalary")
    pay = "-".join(str(x) for x in dict.fromkeys((low, high)) if x)
    return {"found": date.today().isoformat(), "company": job["companyName"], "title": job["title"],
            "level": ", ".join(job.get("seniority") or []), "type": job.get("employmentType") or "",
            "salary": f"{pay} {job.get('currency') or ''} {job.get('salaryPeriod') or ''}".strip() if pay else "",
            "open_to": "Worldwide" if not places else ", ".join(places) if len(places) <= 5 else f"{len(places)} countries",
            "posted": day(job.get("pubDate")), "expires": day(job.get("expiryDate")), "search": search,
            "link": job["applicationLink"]}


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
    o = options()
    filters = {"country": o.location, "sort": "recent", "seniority": EXPERIENCE.get(o.experience), "employment_type": JOB_TYPE.get(o.job_type),
               "exclude_worldwide": "true" if o.local else None, "ai_training": None if o.ai_training else "hide"}
    filters = {k: v for k, v in filters.items() if v}
    oldest = time.time() - DATE_POSTED[o.date_posted] * 86400 if DATE_POSTED[o.date_posted] else 0
    jobs, fresh = load(), []
    with httpx.Client(timeout=40, headers={"User-Agent": "CompanyRadar/0.1 (personal research)"}) as http:
        for search in o.keywords:
            seen = new = 0
            for page in range(1, o.pages + 1):
                try:
                    found = get(http, {**filters, "q": search, "page": page})
                except httpx.HTTPError as e:
                    print(f"  {search}: stopped at page {page} ({type(e).__name__}: {e})")
                    break
                if not found:
                    break
                for job in found:
                    if int(job.get("pubDate") or 0) < oldest:
                        continue
                    r = row(job, search)
                    seen += 1
                    if r["link"] not in jobs:
                        jobs[r["link"]] = r
                        fresh.append(r)
                        new += 1
                save(jobs)  # after every page, so nothing is lost if it stops
                time.sleep(1)
            print(f"{search}: {seen} jobs, {new} new")
    save(jobs)
    print(f"\n{len(fresh)} new jobs. {len(jobs)} jobs at {len({r['company'] for r in jobs.values()})} companies in {FILE}")
    for r in fresh[:15]:
        print(f"  {r['company']}: {r['title']} ({r['open_to']}{', ' + r['salary'] if r['salary'] else ''})")


if __name__ == "__main__":
    main()
