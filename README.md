# Company Radar

Finds companies, reads their public websites, and keeps sourced studies of what they do and need.
No accounts or API keys. Everything stays in `data/radar.db` on this machine.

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

**Everyday use:** double-click `update-radar.bat`. It backs up the database (keeps the last 3), finds new companies,
reads 300 new websites, checks 100 older ones again and gets logos. Each run adds a line to `data/runs.log`.

**Sources:** YC directory, Hacker News "Who is hiring" (last 6 months), popular Show HN launches,
AI Agents Directory agencies, n8n partner agencies, and the remoteintech list of remote-friendly companies.
Agencies are listed without a website, so `discover` looks for it and keeps it only if the site proves it is theirs.

**Studies** are JSON files with `fact`, `observation`, `hypothesis` and `proposal` entries. Facts and
observations need a quote and URL, and are rejected if the quote is not on the saved page.
To study more companies, ask Claude Code: "study x.com the same way as data/studies/distr.sh.json".

**Limits:** pages that need JavaScript come back nearly empty; sites that block robots are skipped;
"hiring" and "remote" are what the source says, not proof. LinkedIn and Wellfound are not scraped.
`data/` is not in git, so back it up yourself.
