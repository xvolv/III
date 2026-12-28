# Company Radar

Finds companies, reads their public websites, and keeps sourced studies of what they do and need.
The data is in a Neon Postgres database, the website can run on Vercel, and this computer does the reading.

**Settings** go in `.env`, which is never put in git:
`DATABASE_URL` and `DATABASE_URL_UNPOOLED` (from Neon) and `APP_PASSWORD` (to log in to the website; online it needs 8 characters or more).
On Vercel, set `DATABASE_URL` and `APP_PASSWORD`; the website stays closed without a password.

```
pip install -r requirements.txt
python -m radar discover             # find companies (safe to repeat)
python -m radar add ayautomate.com # add one company you know about
python -m radar scan --limit 300     # read the next 300 websites
python -m radar scan --domain x.com  # re-read one company
python -m radar logos               # get logos for companies that have none yet (--retry for failures)
python -m radar page x.com URL       # save an extra public page as evidence
python -m radar study data/studies/x.com.json
python -m radar web                  # open http://127.0.0.1:8020
python -m unittest tests.test_radar
```

**Everyday use:** double-click `update-radar.bat`. It backs up the database about once a week (keeps the last 3), finds new companies,
reads 300 new websites, checks 100 older ones again and gets logos. Each run adds a line to `data/runs.log`.

**Sources:** YC directory, Hacker News "Who is hiring" (last 6 months), popular Show HN launches,
AI Agents Directory agencies, n8n partner agencies, the remoteintech list of remote-friendly companies,
the Addis Ababa startups mapped by JICA and MInT in 2023, the Yet.et startup directory, the 2merkato directory of Ethiopian businesses, employers with open ICT jobs on HaHuJobs,
and 1039 Ethiopian tech companies with their LinkedIn pages from the [BigPicture free company dataset](https://huggingface.co/datasets/bigpictureio/companies-2023-q4-sm) (late 2023, licence ODC-BY).
StartupList Africa is not used: its policy forbids copying its list.
Agencies are listed without a website, so `discover` looks for it and keeps it only if the site proves it is theirs.

**Studies** are JSON files with `fact`, `observation`, `hypothesis` and `proposal` entries. Facts and
observations need a quote and URL, and are rejected if the quote is not on the saved page.
To study more companies, ask Claude Code: "study x.com the same way as data/studies/distr.sh.json".

**Limits:** pages that need JavaScript come back nearly empty; sites that block robots are skipped;
"hiring" and "remote" are what the source says, not proof. LinkedIn and Wellfound are not scraped.
`data/` is not in git. Restore a backup with `pg_restore`.
The tests start their own temporary Postgres and never touch the real data.

**Hosting:** https://company-radar-beta.vercel.app (Vercel project `company-radar`, same Neon database). Publish code changes with `vercel deploy --prod`.
New companies appear without a deploy. A changed `APP_PASSWORD` must also be changed in the Vercel project settings, then redeployed.
