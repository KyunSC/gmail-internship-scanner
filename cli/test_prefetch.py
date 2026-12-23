"""Checks for prefetching LinkedIn and Greenhouse postings. No network.

    venv/bin/python -m unittest test_prefetch -v
"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock

import prefetch as pf

FIXTURES = Path(__file__).parent / "fixtures"
OPEN = (FIXTURES / "prefetch_linkedin_open.html").read_text()
CLOSED = (FIXTURES / "prefetch_linkedin_closed.html").read_text()
GREENHOUSE = (FIXTURES / "prefetch_greenhouse.json").read_text()
LI = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{}"
GH = "https://boards-api.greenhouse.io/v1/boards/{}/jobs/{}"


class TargetTests(unittest.TestCase):
    def target(self, link=None, key="other:1"):
        return pf.target({"id": "p1", "key": key, **({"link": link} if link is not None else {})})

    def test_linkedin(self):
        self.assertEqual(pf.target({"key": "linkedin:42"}), ("linkedin", LI.format(42)))
        for link in ("https://www.linkedin.com/jobs/view/42", "https://linkedin.com/jobs/view/42/",
                     "https://www.linkedin.com/comm/jobs/view/42/?trackingId=x%3D&refId=y",
                     "https://WWW.LinkedIn.com/jobs/view/42"):
            with self.subTest(link=link):
                self.assertEqual(self.target(link), ("linkedin", LI.format(42)))

    def test_greenhouse(self):
        for link in ("https://boards.greenhouse.io/acme-co/jobs/77", "https://job-boards.greenhouse.io/acme_co2/jobs/77?gh_src=x",
                     "https://boards.greenhouse.io/embed/job_app?for=acme-co&token=77",
                     "https://app.careerpuck.com/job-board/acme-co/job/77"):
            with self.subTest(link=link):
                board = "acme_co2" if "acme_co2" in link else "acme-co"
                self.assertEqual(self.target(link), ("greenhouse", GH.format(board, 77)))

    def test_anything_else_is_none(self):
        for link in ("", "http://www.linkedin.com/jobs/view/42", "https://evil-linkedin.com/jobs/view/42",
                     "https://www.linkedin.com.evil.com/jobs/view/42", "https://ca.linkedin.com/jobs/view/42",
                     "https://www.linkedin.com@evil.com/jobs/view/42", "https://www.linkedin.com:8443/jobs/view/42",
                     "https://www.linkedin.com/jobs/view/software-intern-42", "https://www.linkedin.com/jobs/view/42/apply",
                     "https://evil.com/?u=https://www.linkedin.com/jobs/view/42",
                     "https://greenhouse.io.evil.com/acme/jobs/77", "https://evilgreenhouse.io/acme/jobs/77",
                     "http://boards.greenhouse.io/acme/jobs/77", "https://boards.greenhouse.io/ac%2Fme/jobs/77",
                     "https://boards.greenhouse.io/ac.me/jobs/77", "https://boards.greenhouse.io/acme/jobs/77x",
                     "https://boards.greenhouse.io/embed/job_app?for=ac.me&token=77",
                     "https://boards.greenhouse.io/embed/job_app?for=acme&token=77&token=78",
                     "https://boards.greenhouse.io/embed/job_app?for=acme",
                     "https://job-boards.greenhouse.io/embed/job_app?for=acme&token=77",
                     "https://app.careerpuck.com.evil.com/job-board/acme/job/77",
                     "javascript:alert(1)", "ftp://boards.greenhouse.io/acme/jobs/77", "https://[::1/x"):
            with self.subTest(link=link):
                self.assertIsNone(self.target(link))
        for key in ("linkedin:", "linkedin:42x", "glassdoor:42", " linkedin:42"):
            with self.subTest(key=key):
                self.assertIsNone(pf.target({"key": key}))


class ParseTests(unittest.TestCase):
    def test_linkedin_open(self):
        self.assertEqual(pf.parse_linkedin(OPEN) | {"description": ""}, {
            "title": "Software Developer Intern & Tester (Summer 2027)",
            "company": "Example & Co",
            "location": "Toronto, Ontario, Canada",
            "criteria": ["Seniority level: Internship", "Employment type: Internship"],
            "apply_url": "https://jobs.example.com/apply?id=42&src=li",
            "closed": False,  # the phrase is only in the description
            "description": "",
        })

    def test_linkedin_closed(self):
        posting = pf.parse_linkedin(CLOSED)
        self.assertEqual((posting["title"], posting["company"], posting["location"], posting["closed"]),
                         ("Data Engineering Intern", "Sample Labs", "Montreal, Quebec, Canada", True))
        self.assertIsNone(posting["apply_url"])

    def test_linkedin_apply_url_must_be_external_http(self):
        def apply_url(code):
            return pf.parse_linkedin(OPEN.replace(
                OPEN[OPEN.index('<code id="applyUrl"'):], f'<code id="applyUrl" style="display: none"><!--"{code}"--></code>'))["apply_url"]
        ext = "https://www.linkedin.com/jobs/view/externalApply/1?url="
        self.assertEqual(apply_url(ext + "http%3A%2F%2Fa.example%2Fx"), "http://a.example/x")
        for code in (ext + "javascript%3Aalert(1)", ext, "https://evil.com/jobs/view/externalApply/1?url=https%3A%2F%2Fa.example",
                     "https://www.linkedin.com/jobs/view/1?url=https%3A%2F%2Fa.example", "not a url"):
            with self.subTest(code=code):
                self.assertIsNone(apply_url(code))

    def test_not_a_linkedin_posting(self):
        for page in ("", "<html>Sign in</html>", OPEN.replace("topcard__title", "other"),
                     OPEN.replace('<button class="show-more-less-html__button', "<span")):
            self.assertIsNone(pf.parse_linkedin(page))

    def test_greenhouse(self):
        self.assertEqual(pf.parse_greenhouse(GREENHOUSE) | {"description": ""}, {
            "title": "Software Engineering Intern (Summer 2027)",
            "company": "Example Robotics",
            "location": "Vancouver, British Columbia, Canada",
            "criteria": ["Department: Engineering", "Workplace Type: Hybrid"],
            "apply_url": "https://careers.example.com/jobs/5550001?gh_jid=5550001",
            "closed": False,
            "description": "",
        })
        self.assertTrue(pf.parse_greenhouse(GREENHOUSE)["description"].startswith('<div class="content-intro"><p>'))
        for url in ("javascript:alert(1)", "/jobs/1", None, 5):
            body = GREENHOUSE.replace('"https://careers.example.com/jobs/5550001?gh_jid=5550001"', json.dumps(url))
            self.assertIsNone(pf.parse_greenhouse(body)["apply_url"])

    def test_not_a_greenhouse_job(self):
        for body in ("", "not json", "[]", '{"status":404,"error":"Job not found"}',
                     '{"title": "Intern", "content": ""}', '{"title": "", "content": "x"}', '{"title": 1, "content": "x"}'):
            self.assertIsNone(pf.parse_greenhouse(body))


class RenderTests(unittest.TestCase):
    def test_greenhouse_file(self):
        text = pf.render(pf.parse_greenhouse(GREENHOUSE), "greenhouse", GH.format("example", 5550001))
        self.assertEqual(text, "\n".join([
            pf.HEADER,
            "Source: " + GH.format("example", 5550001),
            "Title: Software Engineering Intern (Summer 2027)",
            "Company: Example Robotics",
            "Location: Vancouver, British Columbia, Canada",
            "Details: Department: Engineering; Workplace Type: Hybrid",
            "Apply URL: https://careers.example.com/jobs/5550001?gh_jid=5550001",
            "",
            "Description:",
            "We build robots & the software that runs them.",
            "",
            "Responsibilities",
            "",
            "- Ship C++ code",
            "- Write tests",
            "",
            "Start date: May 2027",
            "Length: 4 months",
            "",
        ]))

    def test_linkedin_file(self):
        text = pf.render(pf.parse_linkedin(OPEN), "linkedin", LI.format(1))
        self.assertTrue(text.startswith(pf.HEADER + "\n"))
        self.assertIn("\nApply URL: https://jobs.example.com/apply?id=42&src=li\n", text)
        self.assertIn("\nDescription:\nAbout the role\n\nJoin a small team building data tools.\n\nWhat you will do\n\n"
                      "- Write Python services\n- Review code & tests\n", text)
        self.assertNotIn("<", text.split("Description:")[1])

    def test_no_apply_url_and_cap(self):
        posting = {"title": "T", "company": "C", "location": "L", "criteria": [], "apply_url": None,
                   "description": "<p>" + "x" * 20000 + "</p>"}
        text = pf.render(posting, "linkedin", "u")
        self.assertIn("\nApply URL: none\n", text)
        self.assertEqual(len(text.split("Description:\n")[1].strip()), pf.MAX_DESCRIPTION_CHARS)

    def test_blank_lines_collapse(self):
        self.assertEqual(pf.html_to_text("<p>a</p><p></p><br><br><div> </div><p>b<script>bad()</script></p>"), "a\n\nb")


class FetchTests(unittest.TestCase):
    """get is a fake keyed by URL; each value is a list of replies, one per call
    (a status code with the page, or an exception)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.calls, self.sleeps = [], []

    def fetch(self, items, replies, clock=lambda: 0):
        replies = {url: list(r) for url, r in replies.items()}

        def get(url, **kwargs):
            self.assertEqual(kwargs, {"timeout": 20, "allow_redirects": False})
            self.calls.append(url)
            reply = replies[url].pop(0)
            if isinstance(reply, Exception):
                raise reply
            status, body = reply
            return MagicMock(status_code=status, text=body)

        out = io.StringIO()
        with redirect_stdout(out):
            result = pf.fetch_all(items, out_dir=self.dir, get=get, sleep=self.sleeps.append, clock=clock)
        self.assertEqual(out.getvalue(), "")
        return result

    @staticmethod
    def li(pid, job):
        return {"id": pid, "key": f"linkedin:{job}"}

    @staticmethod
    def gh(pid, job):
        return {"id": pid, "key": "other", "link": f"https://boards.greenhouse.io/acme/jobs/{job}"}

    def test_writes_open_settles_closed_and_clears_old_files(self):
        (self.dir / "p9.txt").write_text("old")
        (self.dir / "keep.json").write_text("{}")
        files, closed = self.fetch([self.li("p1", 1), self.li("p2", 2), self.gh("g1", 3)], {
            LI.format(1): [(200, OPEN)], LI.format(2): [(200, CLOSED)], GH.format("acme", 3): [(200, GREENHOUSE)]})
        self.assertEqual(files, {"p1": str(self.dir.resolve() / "p1.txt"), "g1": str(self.dir.resolve() / "g1.txt")})
        self.assertEqual(closed, ["p2"])
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["g1.txt", "keep.json", "p1.txt"])
        self.assertTrue(Path(files["p1"]).read_text().startswith(pf.HEADER + "\nSource: " + LI.format(1) + "\n"))
        self.assertEqual(self.sleeps, [pf.DELAY_S])

    def test_creates_the_folder(self):
        self.dir = self.dir / "new"
        self.assertEqual(self.fetch([], {}), ({}, []))
        self.assertTrue(self.dir.is_dir())

    def test_anything_but_a_parsed_page_is_left_out(self):
        n = len(pf.RETRY_WAITS_S)
        files, closed = self.fetch([self.li("p1", 1), self.li("p2", 2), self.gh("g1", 3), self.gh("g2", 4),
                                    self.gh("g3", 5), self.li("p3", 6), self.li("p4", 7)], {
            LI.format(1): [(404, OPEN)],
            LI.format(2): [(429, "")] * (n + 1),
            GH.format("acme", 3): [(302, "")],
            GH.format("acme", 4): [pf.requests.ConnectionError()],
            GH.format("acme", 5): [(200, "<html>not json</html>")],
            LI.format(6): [(429, ""), (200, OPEN)],
            LI.format(7): [(200, "<html>auth wall</html>")]})
        self.assertEqual((list(files), closed), (["p3"], []))
        self.assertEqual(self.calls.count(LI.format(2)), n + 1)
        self.assertEqual(self.calls.count(GH.format("acme", 3)), 1)  # Greenhouse 429s and redirects aren't retried

    def test_failure_streak_stops_linkedin_but_not_greenhouse(self):
        items = [self.li(f"p{n}", n) for n in range(1, 6)] + [self.gh("g1", 9)]
        files, _ = self.fetch(items, {**{LI.format(n): [(500, "")] for n in range(1, 4)},
                                      GH.format("acme", 9): [(200, GREENHOUSE)]})
        self.assertEqual(list(files), ["g1"])
        self.assertEqual(self.calls, [LI.format(1), LI.format(2), LI.format(3), GH.format("acme", 9)])

    def test_a_success_resets_the_streak(self):
        items = [self.li(f"p{n}", n) for n in range(1, 6)]
        files, _ = self.fetch(items, {LI.format(1): [(500, "")], LI.format(2): [(500, "")], LI.format(3): [(200, OPEN)],
                                      LI.format(4): [(500, "")], LI.format(5): [(200, OPEN)]})
        self.assertEqual(list(files), ["p3", "p5"])

    def test_budget_stops_everything(self):
        ticks = iter([0, 0, pf.BUDGET_S + 1])
        files, _ = self.fetch([self.gh("g1", 1), self.gh("g2", 2), self.li("p1", 3)],
                              {GH.format("acme", 1): [(200, GREENHOUSE)]}, clock=lambda: next(ticks))
        self.assertEqual((list(files), self.calls), (["g1"], [GH.format("acme", 1)]))

    def test_budget_ends_rate_limit_retries(self):
        ticks = iter([0, 0, pf.BUDGET_S + 1])
        files, _ = self.fetch([self.li("p1", 1)], {LI.format(1): [(429, "")]}, clock=lambda: next(ticks))
        self.assertEqual((files, self.calls, self.sleeps), ({}, [LI.format(1)], []))

    def test_bad_ids_and_untargeted_items_are_skipped(self):
        items = [{"id": "x1", "key": "linkedin:1"}, {"id": "p1/../x", "key": "linkedin:1"}, {"key": "linkedin:1"},
                 {"id": "p", "key": "linkedin:1"}, {"id": "p2", "key": "glassdoor:5", "link": "https://example.com/job"}]
        self.assertEqual(self.fetch(items, {}), ({}, []))
        self.assertEqual(self.calls, [])

    def test_same_url_is_fetched_once(self):
        items = [self.li("p1", 1), {"id": "g1", "key": "other", "link": "https://www.linkedin.com/jobs/view/1"},
                 self.li("p2", 2), {"id": "g2", "key": "other", "link": "https://www.linkedin.com/comm/jobs/view/2/"}]
        files, closed = self.fetch(items, {LI.format(1): [(200, OPEN)], LI.format(2): [(200, CLOSED)]})
        self.assertEqual((sorted(files), closed), (["g1", "p1"], ["p2", "g2"]))
        self.assertEqual(self.calls, [LI.format(1), LI.format(2)])
        self.assertEqual(Path(files["p1"]).read_text(), Path(files["g1"]).read_text())


if __name__ == "__main__":
    unittest.main()
