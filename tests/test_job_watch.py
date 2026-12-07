"""job-watch: ATS URL parsing, role/term/location filters, feed normalizers, an offline poll."""

import datetime as dt
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "job-watch" / "scripts"))

import job_watch as jw  # noqa: E402

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 7, 18, 0, tzinfo=UTC)
CFG = dict(jw.DEFAULTS, terms=["Summer 2027"], tracks=["swe", "ml", "pm"], max_age_days=21)


class ParseAts(unittest.TestCase):
    def test_board_urls(self):
        self.assertEqual(jw.parse_ats("https://boards.greenhouse.io/oscar/jobs/8407472"),
                         ("greenhouse", "oscar", "8407472"))
        self.assertEqual(jw.parse_ats("https://job-boards.greenhouse.io/stripe/jobs/123?gh_src=x"),
                         ("greenhouse", "stripe", "123"))
        self.assertEqual(jw.parse_ats("https://job-boards.greenhouse.io/embed/job_app?for=pinterest&token=8443043"),
                         ("greenhouse", "pinterest", "8443043"))
        self.assertEqual(jw.parse_ats("https://jobs.lever.co/veeva/4738ae75-9f7b-4082-b129-69fb82f6d7b2"),
                         ("lever", "veeva", "4738ae75-9f7b-4082-b129-69fb82f6d7b2"))
        self.assertEqual(jw.parse_ats("https://jobs.ashbyhq.com/P-1%20AI/edebb33e-8f1a-4430-b6ad-ad60baf911e5"),
                         ("ashby", "P-1 AI", "edebb33e-8f1a-4430-b6ad-ad60baf911e5"))
        self.assertEqual(jw.parse_ats("https://jobs.smartrecruiters.com/LuxeMediaLLC/743999659136348-editor"),
                         ("smartrecruiters", "LuxeMediaLLC", "743999659136348"))
        self.assertEqual(jw.parse_ats("https://jobs.ashbyhq.com/notion"), ("ashby", "notion", None))

    def test_unsupported(self):
        self.assertIsNone(jw.parse_ats("https://careers.ibm.com/job/1"))
        self.assertIsNone(jw.parse_ats("https://jobs.eu.lever.co/acme/4738ae75-9f7b-4082-b129-69fb82f6d7b2"))
        self.assertIsNone(jw.parse_ats(""))


class Tracks(unittest.TestCase):
    def test_classify(self):
        cases = {
            "Software Engineer Intern (Summer 2027)": "swe",
            "Product Manager Intern": "pm",
            "Associate Product Manager Intern": "pm",
            "Technical Program Manager Intern": "pm",
            "Machine Learning Intern": "ml",
            "Data Science Intern": "ml",
            "Software Engineer Intern, Machine Learning": "swe+ml",
            "Quantitative Developer Intern": "swe",
            "Quantitative Research Intern": "quant",
            "Product Engineer Intern": "swe",
            "Engineering Intern": "swe",
            "Mechanical Engineering Intern": None,
            "Marketing Intern": None,
            "Product Design Intern": None,
            "Hardware Engineering Intern": None,
            "Product Marketing Intern - AI & Automation": None,
            "Simulation Engineer Intern - CFD - Summer 2027": None,
            "Sales Engineer Intern": None,
            "AI Engineering Intern": "ml",
            "Software Engineer Intern, Sales Platform": "swe",
        }
        for title, want in cases.items():
            self.assertEqual(jw.classify_track(title), want, title)

    def test_allowed(self):
        self.assertTrue(jw.track_allowed("swe+ml", ["ml"]))
        self.assertFalse(jw.track_allowed("quant", ["swe", "ml", "pm"]))
        self.assertFalse(jw.track_allowed(None, ["swe"]))


class Terms(unittest.TestCase):
    def test_terms(self):
        t = ["Summer 2027"]
        self.assertTrue(jw.term_ok("Software Engineer Intern", t)[0])
        self.assertTrue(jw.term_ok("2027 Summer Internship, SWE", t)[0])
        self.assertFalse(jw.term_ok("Software Engineer Intern (Fall 2026)", t)[0])
        self.assertFalse(jw.term_ok("Summer 2026 Intern", t)[0])
        self.assertFalse(jw.term_ok("Editorial Intern - Winter 2026/2027", t)[0])
        self.assertTrue(jw.term_ok("Intern, Spring 2027", ["Summer 2027", "Spring 2027"])[0])


class Locations(unittest.TestCase):
    def test_tiers(self):
        self.assertEqual(jw.location_tier(["New York, NY"])[0], "nyc")
        self.assertEqual(jw.location_tier(["San Francisco, CA", "New York, New York"])[0], "nyc")
        self.assertEqual(jw.location_tier(["Brooklyn Navy Yard, Brooklyn, NY, USA"])[0], "nyc")
        self.assertEqual(jw.location_tier(["Jersey City, NJ"])[0], "nyc-area")
        self.assertEqual(jw.location_tier(["Boston, MA"])[0], "boston")
        self.assertEqual(jw.location_tier(["Seattle, WA"])[0], "big-city")
        self.assertEqual(jw.location_tier(["Columbia, MO"])[0], "us")
        self.assertEqual(jw.location_tier([], remote=True)[0], "remote")
        self.assertEqual(jw.location_tier(["Remote - US"])[0], "remote")

    def test_best_location_first(self):
        self.assertEqual(jw.best_locations(["London", "Paris", "New York"])[0], "New York")

    def test_non_us_dropped(self):
        self.assertIsNone(jw.location_tier(["Gurugram, Haryana, India"])[0])
        self.assertIsNone(jw.location_tier(["Bengaluru, IN"])[0])
        self.assertIsNone(jw.location_tier(["London, UK"])[0])
        self.assertIsNone(jw.location_tier(["Remote - Canada"])[0])
        self.assertIsNone(jw.location_tier(["Tallinn (abroad)"])[0])
        self.assertEqual(jw.location_tier(["London, UK", "New York, NY"])[0], "nyc")
        self.assertNotEqual(jw.location_tier(["Rochester, New York"])[0], "nyc")


class Evaluate(unittest.TestCase):
    def post(self, **kw):
        base = jw._post(key="greenhouse:acme:1", company="Acme", title="Software Engineer Intern",
                        locations=["New York, NY"], published=(NOW - dt.timedelta(days=2)).isoformat())
        base.update(kw)
        return base

    def test_keeps_fit(self):
        self.assertEqual(jw.evaluate(self.post(), CFG, NOW), (True, ""))

    def test_drops(self):
        self.assertFalse(jw.evaluate(self.post(title="Software Engineer"), CFG, NOW)[0])
        self.assertFalse(jw.evaluate(self.post(title="Software Engineering Intern (PhD)"), CFG, NOW)[0])
        self.assertFalse(jw.evaluate(self.post(title="Software Engineering Intern – Master’s"), CFG, NOW)[0])
        self.assertFalse(jw.evaluate(self.post(locations=["Paris, France"]), CFG, NOW)[0])
        self.assertEqual(jw.evaluate(self.post(title="P-TECH Summer Intern 2027, Software"), CFG, NOW)[1],
                         "not for college students")
        old = (NOW - dt.timedelta(days=60)).isoformat()
        self.assertEqual(jw.evaluate(self.post(published=old), CFG, NOW)[1], "older than max_age_days")
        cfg = dict(CFG, exclude_companies=["Acme Inc"])
        self.assertEqual(jw.evaluate(self.post(), cfg, NOW)[1], "excluded company")

    def test_employment_type_counts(self):
        self.assertTrue(jw.evaluate(self.post(title="Cohort 0, Software", intern_type=True), CFG, NOW)[0])

    def test_score_prefers_nyc_fresh_niche(self):
        nyc = self.post()
        far = self.post(locations=["Columbia, MO"], crowded=True,
                        published=(NOW - dt.timedelta(days=15)).isoformat())
        self.assertGreater(jw.score_post(nyc, NOW)[0], jw.score_post(far, NOW)[0])
        self.assertIn("not on big lists", jw.score_post(nyc, NOW)[1])
        generic = self.post(title="Project Engineering Intern")
        self.assertLess(jw.score_post(generic, NOW)[0], jw.score_post(nyc, NOW)[0])
        self.assertIn("generic engineering title", jw.score_post(generic, NOW)[1])


class Normalizers(unittest.TestCase):
    def test_greenhouse(self):
        data = {"jobs": [{"id": 8407472, "title": "Software Engineering Intern", "company_name": "Oscar Health",
                          "location": {"name": "New York, NY"}, "absolute_url": "https://x/8407472",
                          "first_published": "2026-12-01T10:00:00-05:00", "updated_at": "2026-12-05T10:00:00-05:00"}]}
        p = jw.norm_greenhouse("oscar", data)[0]
        self.assertEqual(p["key"], "greenhouse:oscar:8407472")
        self.assertEqual(p["published"], "2026-12-01T15:00:00+00:00")
        self.assertEqual(p["company"], "Oscar Health")

    def test_lever(self):
        data = [{"id": "abc", "text": "Intern Software Engineer (Summer 2027)", "createdAt": 1796680460000,
                 "categories": {"location": "Boston, MA", "commitment": "Intern"}, "country": "US",
                 "hostedUrl": "https://jobs.lever.co/veeva/abc", "workplaceType": "onsite"}]
        p = jw.norm_lever("veeva", data)[0]
        self.assertTrue(p["intern_type"])
        self.assertEqual(p["locations"], ["Boston, MA, US"])

    def test_ashby(self):
        data = {"jobs": [{"id": "u1", "title": "Software Engineer Intern (Summer 2027)", "employmentType": "Intern",
                          "location": "San Francisco, California",
                          "secondaryLocations": [{"location": "New York, New York"}],
                          "address": {"postalAddress": {"addressCountry": "United States"}},
                          "publishedAt": "2026-08-14T19:07:13.459+00:00", "isListed": True, "isRemote": False,
                          "jobUrl": "https://jobs.ashbyhq.com/notion/u1"},
                         {"id": "u2", "title": "Hidden", "isListed": False}]}
        posts = jw.norm_ashby("notion", data)
        self.assertEqual(len(posts), 1)
        self.assertEqual(jw.location_tier(posts[0]["locations"])[0], "nyc")

    def test_smartrecruiters_abroad(self):
        data = {"content": [{"id": "1", "name": "Editorial Intern", "company": {"name": "Luxe"},
                             "location": {"city": "London", "country": "gb"}, "typeOfEmployment": {"id": "intern"},
                             "releasedDate": "2026-12-01T00:00:00.000Z"}]}
        p = jw.norm_smartrecruiters("Luxe", data)[0]
        self.assertTrue(p["intern_type"])
        self.assertIsNone(jw.location_tier(p["locations"])[0])

    def test_getro_and_kadoa_use_ats_keys(self):
        blob = {"props": {"pageProps": {"initialState": {"jobs": {"found": [
            {"id": 9, "title": "Software Engineering Intern", "organization": {"name": "Oscar Health"},
             "url": "https://boards.greenhouse.io/oscar/jobs/8407472", "locations": ["New York, NY, USA"],
             "createdAt": 1796680460, "workMode": "on_site"}]}}}}}
        page = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(blob)}</script>'
        g = jw.norm_getro("jobs.lererhippeau.com", page)[0]
        self.assertEqual(g["key"], "greenhouse:oscar:8407472")
        self.assertEqual(g["source"], "getro:jobs.lererhippeau.com")
        k = jw.norm_kadoa([{"id": "k1", "firmName": "Jane Street", "jobTitle": "Software Engineer Intern",
                            "applyUrl": "https://www.janestreet.com/join/1", "locations": ["New York"],
                            "datePosted": "2026-12-01", "seniorityLevel": "intern"}])[0]
        self.assertEqual(k["key"], "kadoa:k1")
        self.assertTrue(k["intern_type"])


class Applied(unittest.TestCase):
    def test_formats(self):
        rows = [{"row": 90, "values": ["Pinterest", "SWE Intern", "Summer"]},
                {"company": "Oscar Health", "position": "Software Engineering Intern (Summer 2027)"},
                ["Ramp", "Software Engineering Intern, Backend"]]
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "rows.json"
            p.write_text(json.dumps(rows))
            pairs, cos = jw.load_applied(str(p))
        self.assertIn("pinterest", cos)
        self.assertIn(("oscar health", "software engineering"), pairs)


class OfflinePoll(unittest.TestCase):
    def test_poll_reports_new_once(self):
        boards = {
            "https://boards-api.greenhouse.io/v1/boards/oscar/jobs": {"jobs": [
                {"id": 1, "title": "Software Engineering Intern", "company_name": "Oscar Health",
                 "location": {"name": "New York, NY"}, "absolute_url": "https://g/1",
                 "first_published": (dt.datetime.now(UTC) - dt.timedelta(days=1)).isoformat()},
                {"id": 2, "title": "Account Executive", "company_name": "Oscar Health",
                 "location": {"name": "New York, NY"}, "absolute_url": "https://g/2",
                 "first_published": dt.datetime.now(UTC).isoformat()}]},
        }
        orig_json, orig_fetch = jw.fetch_json, jw.fetch
        jw.fetch_json = lambda url, timeout=25: (200, boards[url]) if url in boards else (404, None)
        jw.fetch = lambda url, timeout=25: (404, "")
        try:
            with tempfile.TemporaryDirectory() as d:
                ws = Path(d)
                (ws / "profile").mkdir()
                (ws / "profile" / "preferences.yaml").write_text(
                    "watch:\n  sources: []\n  terms: [Summer 2027]\n")
                st = ws / "state" / "watch"
                st.mkdir(parents=True)
                jw.write_json(st / "companies.json", {"greenhouse:oscar": {
                    "ats": "greenhouse", "slug": "oscar", "name": "Oscar Health", "sources": ["test"],
                    "fails": 0, "dead": False}})
                buf = io.StringIO()
                with redirect_stdout(buf):
                    jw.main(["--workspace", d, "poll", "--no-sync"])
                self.assertIn("New matches: 1", buf.getvalue())
                self.assertIn("Oscar Health | Software Engineering Intern", buf.getvalue())
                buf = io.StringIO()
                with redirect_stdout(buf):
                    jw.main(["--workspace", d, "poll", "--no-sync"])
                self.assertIn("New matches: 0", buf.getvalue())
                with redirect_stdout(io.StringIO()):
                    jw.main(["--workspace", d, "mark", "--key", "greenhouse:oscar:1", "--status", "opened"])
                seen = json.loads((st / "seen.json").read_text())
                self.assertEqual(seen["greenhouse:oscar:1"]["status"], "opened")
        finally:
            jw.fetch_json, jw.fetch = orig_json, orig_fetch


if __name__ == "__main__":
    unittest.main()
