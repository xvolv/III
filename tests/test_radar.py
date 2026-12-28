import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from radar import db, discover, logos, morning, resolve, scan, study, web


class RadarTest(unittest.TestCase):
    def setUp(self):
        self.con = db.connect(":memory:")
        self.addCleanup(self.con.close)

    def add(self, **kw):
        base = dict(name="Acme", source="yc", external_id="1", source_url="https://yc/1", website="https://www.acme.io/x")
        return db.upsert(self.con, **(base | kw))

    def count(self, table):
        return self.con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_domain(self):
        self.assertEqual(db.domain_of("https://www.Acme.io/a?b"), "acme.io")
        self.assertEqual(db.domain_of("https://netflix.com"), "netflix.com")  # must not match "x.com"
        self.assertEqual(db.domain_of("https://careers.acme.io/job/1"), "acme.io")
        self.assertEqual(db.domain_of("https://app.co.uk"), "app.co.uk")
        for bad in ("https://github.com/acme", "https://jobs.lever.co/a", "http://127.0.0.1/", "http://localhost",
                    "", None, "https://[bad"):
            self.assertIsNone(db.domain_of(bad), bad)

    def test_morning_continues_after_a_failure(self):
        done = []
        self.assertEqual(morning.run_steps([("a", lambda: 1 / 0), ("b", lambda: done.append(1))]), ["a"])
        self.assertEqual(done, [1])

    def test_backup_keeps_three_and_leaves_other_files(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            for name in ("radar.db", "radar-backup-mine.db", *(f"radar-auto-2020010{n}-000000.db" for n in range(1, 5))):
                (folder / name).touch()
            morning.backup(self.con, folder)
            left = sorted(p.name for p in folder.iterdir())
            self.assertEqual(len([n for n in left if n.startswith("radar-auto-")]), 3)
            self.assertIn("radar.db", left)
            self.assertIn("radar-backup-mine.db", left)

    def test_stale_scan_picks_only_old_ones(self):
        for n, age in enumerate(("-20 days", "-2 days", None)):
            self.add(name=f"S{n}", external_id=str(n), website=f"https://s{n}.io")
            self.con.execute("UPDATE companies SET scanned_at=strftime('%Y-%m-%dT%H:%M:%S+00:00','now',?) WHERE id=?",
                             (age, n + 1) if age else ("bad", n + 1))
        seen = []
        with mock.patch.object(scan, "scan_company", lambda c, yc: seen.append(c["domain"]) or ([], {}, None)):
            scan.run(self.con, stale_days=14)
        self.assertEqual(seen, ["s0.io"])

    def test_page_numbers(self):
        self.assertEqual(web.page_numbers(1, 1), [1])
        self.assertEqual(web.page_numbers(1, 147), [1, 2, 3, None, 147])
        self.assertEqual(web.page_numbers(5, 147), [1, 2, 3, 4, 5, 6, 7, None, 147])
        self.assertEqual(web.page_numbers(70, 147), [1, None, 68, 69, 70, 71, 72, None, 147])

    def test_logo_candidates(self):
        got = logos.candidates("https://acme.io/en/", """<link rel="shortcut icon" href="/f.png" sizes="16x16">
            <link rel="stylesheet" href="/a.css"><link rel="apple-touch-icon" href="//cdn.x.io/t.png"><link rel=icon href="i.svg">""")
        self.assertEqual(got, ["https://cdn.x.io/t.png", "https://acme.io/en/i.svg", "https://acme.io/f.png",
                               "https://acme.io/apple-touch-icon.png", "https://acme.io/favicon.ico"])

    def test_logo_pictures(self):
        def png(color, box=None):
            im = Image.new("RGBA", (64, 64), (0, 0, 0, 0) if box else color)
            if box:
                im.paste(color, box)
            out = io.BytesIO()
            im.save(out, "PNG")
            return out.getvalue()
        self.assertIsNone(logos.normalise(b"<html>not found</html>"))
        self.assertIsNone(logos.normalise(png("white")))
        self.assertIsNone(logos.normalise(png((0, 0, 0, 0))))
        white = Image.open(io.BytesIO(logos.normalise(png("white", (8, 8, 40, 40)))[0]))
        self.assertEqual(white.getpixel((0, 0)), (34, 34, 34, 255))  # white logo gets a dark backing
        red = Image.open(io.BytesIO(logos.normalise(png("red", (8, 8, 40, 40)))[0]))
        self.assertEqual(red.getpixel((0, 0))[3], 0)

    def test_shared_default_icon_is_dropped(self):
        for n in range(4):
            self.add(name=f"C{n}", external_id=str(n), website=f"https://c{n}.io")
            logos.save(self.con, n + 1, "website", (b"same" if n < 3 else b"own", "image/png", "https://x.io/i.png"))
        self.assertEqual(logos.drop_generic(self.con), 3)
        self.assertEqual([r[0] for r in self.con.execute("SELECT company_id FROM logos WHERE data IS NOT NULL")], [4])

    def test_dedupe_and_rerun(self):
        self.assertTrue(self.add())
        self.assertFalse(self.add())
        self.assertFalse(self.add(source="hn_hiring", external_id="9", website="http://acme.io", hiring=1))
        self.assertEqual((self.count("companies"), self.count("sources")), (1, 2))
        self.assertEqual(self.con.execute("SELECT hiring FROM companies").fetchone()[0], 1)

    def test_hn_post(self):
        r = discover.parse_hn_post({"id": 5, "text": "Acme (YC W21) | Dev | REMOTE | <a>https:&#x2F;&#x2F;jobs.lever.co&#x2F;acme</a><p>See https://acme.io."})
        self.assertEqual((r["name"], r["website"], r["remote"]), ("Acme", "https://acme.io", 1))
        self.assertIsNone(discover.parse_hn_post({"id": 6, "text": "Is this still open?"}))

    def test_page_and_signals(self):
        m = ('<title>Acme</title><script>evil@acme.io</script><p>Write hi@acme.io or a@other.com</p>'
             '<a href="/careers">Jobs</a><a href="https://github.com/acme/x">gh</a><a href="https://evil.com/pricing">p</a>')
        p = scan.Page(m)
        got = {(k, v) for k, v, _ in scan.extract(m, p, "acme.io")}
        self.assertEqual(got, {("email", "hi@acme.io"), ("github", "https://github.com/acme")})
        self.assertEqual(scan.pick_links("https://acme.io/", p.links, "acme.io"), [("careers", "https://acme.io/careers")])

    def test_job_board_must_belong_to_company(self):
        self.assertTrue(scan.owns_board("aleph", "Aleph", "getaleph"))
        self.assertTrue(scan.owns_board("prosper-ai", "Prosper AI", "getprosper"))
        self.assertFalse(scan.owns_board("Pear-VC", "Phase", "phase"))
        self.assertFalse(scan.owns_board("spacex", "Vector", "vector"))

    def test_email_not_glued_to_label(self):
        m = "<p><span>Email</span><span>hi@acme.io</span></p>"
        self.assertEqual([v for _, v, _ in scan.extract(m, scan.Page(m), "acme.io")], ["hi@acme.io"])

    def test_site_must_belong_to_company(self):
        li = "https://www.linkedin.com/company/ay-automate/"
        def page(title, link=""):
            return scan.Page(f'<title>{title}</title><a href="{link}">in</a>')
        self.assertIn("ayautomate.com", list(resolve.candidates("Ay Automate", li)))
        self.assertTrue(resolve.is_theirs(page("Home", "https://linkedin.com/company/ay-automate"), "Ay Automate", li, "ayautomate.com"))
        self.assertTrue(resolve.is_theirs(page("AY Automate | AI"), "Ay Automate", li, "ayautomate.com"))
        self.assertFalse(resolve.is_theirs(page("AY Automate", "https://linkedin.com/company/other"), "Ay Automate", li, "ayautomate.com"))
        self.assertFalse(resolve.is_theirs(page("ayautomate.com is for sale"), "Ay Automate", li, "ayautomate.com"))

        self.assertEqual(next(resolve.candidates("Shield AI", None)), "shield.ai")
        self.assertTrue(resolve.is_theirs(page("Shield AI"), "Shield AI", None, "shield.ai"))
        self.assertFalse(resolve.is_theirs(page("Shield AI"), "Shield AI", None, "shieldai.dev"))

    def test_attach_merges_duplicate(self):
        self.add()
        self.add(name="Acme Agency", source="ai_agencies", external_id="a", website=None)
        self.assertEqual(self.count("companies"), 2)
        resolve.attach(self.con, 2, "acme.io")
        self.assertEqual((self.count("companies"), self.count("sources")), (1, 2))

    def test_remote_company(self):
        r = discover.parse_remote_company("acme", '---\ntitle: "Acme"\nwebsite: https://acme.io\nregion: worldwide\nremote_policy: fully-remote\n---\n\n## Company blurb\n\n> We [make](http://x.y) anvils.\n\n## Region\n')
        self.assertEqual((r["name"], r["website"], r["remote"], r["one_liner"]), ("Acme", "https://acme.io", 1, "We make anvils."))

    def test_agency_directory(self):
        a = {"name": "Ay", "slug": "ay", "employeeCount": "1-10", "website": "https://hidden.io",
             "linkedinUrl": "https://www.linkedin.com/company/ay/", "services": [{"name": "Bots"}]}
        m = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps({"p": {"x": [a, a]}}) + "</script>"
        (r,) = discover.parse_agencies(m)
        self.assertEqual((r["name"], r["team_size"], r["industry"], r.get("website")), ("Ay", 10, "Agency: Bots", None))

    def test_study_rejects_invented_quote(self):
        self.add()
        scan.save(self.con, 1, [("https://acme.io/", "home", "Acme", "We sell anvils\nto coyotes")], {}, None)
        fact = dict(kind="fact", topic="Business", text="Sells anvils", quote="We sell anvils to coyotes",
                    source_url="https://acme.io/")
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "s.json"
            f.write_text(json.dumps({"company": "acme.io", "findings": [fact]}))
            study.load(self.con, f)
            f.write_text(json.dumps({"company": "acme.io", "findings": [fact | {"quote": "We sell rockets"}]}))
            with self.assertRaises(SystemExit):
                study.load(self.con, f)
        self.assertEqual(self.count("findings"), 1)


if __name__ == "__main__":
    unittest.main()
