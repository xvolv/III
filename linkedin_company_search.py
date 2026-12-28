"""Find remote jobs, and the companies behind them, on Himalayas. Free public API: no login, no key.

    python linkedin_company_search.py                                  uses the settings below
    python linkedin_company_search.py python "react developer" AI      your own searches
    python linkedin_company_search.py --country KE --level Senior      another country or level
    python linkedin_company_search.py --local                          skip jobs that are open to the whole world
    python linkedin_company_search.py --help                           everything you can change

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
SEARCHES = ["python", "full stack developer", "backend", "frontend", "AI engineer", "automation"]
COUNTRY = "Ethiopia"  # a name or a two-letter code
MAX_PAGES = 5         # per search, 20 jobs a page
# ----------------------

API = "https://himalayas.app/jobs/api/search"
FILE = Path(__file__).parent / "himalayas_jobs.csv"
COLUMNS = ["found", "company", "title", "level", "type", "salary", "open_to", "posted", "expires", "search", "link"]


def options():
    p = argparse.ArgumentParser(description="Find remote jobs on Himalayas.")
    p.add_argument("searches", nargs="*", default=SEARCHES, help="what to search for; put phrases in quotes")
    p.add_argument("--country", default=COUNTRY)
    p.add_argument("--pages", type=int, default=MAX_PAGES, help="most pages per search")
    p.add_argument("--level", help="Entry-level, Mid-level, Senior, Manager, Director or Executive")
    p.add_argument("--type", help='"Full Time", "Part Time", Contractor, Temporary or Intern')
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
    pay = "-".join(str(x) for x in (low, high) if x)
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
    filters = {"country": o.country, "sort": "recent", "seniority": o.level, "employment_type": o.type,
               "exclude_worldwide": "true" if o.local else None, "ai_training": None if o.ai_training else "hide"}
    filters = {k: v for k, v in filters.items() if v}
    jobs, fresh = load(), []
    with httpx.Client(timeout=40, headers={"User-Agent": "CompanyRadar/0.1 (personal research)"}) as http:
        for search in o.searches:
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
