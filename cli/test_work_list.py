"""Checks for the verify-postings work list: GitHub listings merged into the
Gmail postings they repeat, link vetting, the verdict cache, the prefetch,
the agent-file check and the batch file. No network or Gmail.

    venv/bin/python -m unittest test_work_list -v
"""

import contextlib
import importlib.util
import io
import json
import re
import tempfile
import unittest
from datetime import date
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock, patch

_spec = importlib.util.spec_from_file_location(
    "work_list", Path(__file__).parent / ".claude/skills/verify-postings/work_list.py")
wl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wl)
real_fetch_all = wl.prefetch.fetch_all

WALL = "https://u54760918.ct.sendgrid.net/ls/click?upn=abc"
ACME_ID = "software engineer intern acme|toronto"


def gmail(pid, key, link=None, identity=ACME_ID):
    return {"id": pid, "key": key, "identity": identity, "merged_keys": [],
            "links": [{"text": "Software Engineer Intern", "url": link}] if link else []}


def listing(url, company="Acme", title="Software Engineer Intern", locations=("Toronto, ON, Canada",)):
    return {"company": company, "title": title, "locations": list(locations), "url": url}


def classify(postings, github, strict=False):
    return wl.classify({"postings": postings}, github, strict)


class MergeTests(unittest.TestCase):
    def test_merge_drops_the_listing_and_keeps_other_numbers(self):
        github = [listing("https://boards.greenhouse.io/other/1", company="Other"),
                  listing("https://boards.greenhouse.io/acme/2"),
                  listing("https://boards.greenhouse.io/third/3", company="Third")]
        posting = gmail("p1", "wellfound.com|x", "https://wellfound.com/jobs/1")
        _, chrome, unsure, merges = classify([posting], github)
        self.assertEqual([it["id"] for it in chrome], ["p1", "g1", "g3"])
        self.assertEqual(chrome[0]["link"], "https://wellfound.com/jobs/1")
        self.assertEqual(merges, [("g2", "p1", False)])
        self.assertEqual(unsure, [])

    def test_no_hit_stays_a_github_item(self):
        github = [listing("https://boards.greenhouse.io/x/1", locations=["Montreal, QC, Canada"])]
        _, chrome, _, merges = classify([gmail("p1", "wellfound.com|x", "https://wellfound.com/j")], github)
        self.assertEqual([it["id"] for it in chrome], ["p1", "g1"])
        self.assertEqual(merges, [])

    def test_several_gmail_hits_stay_a_github_item(self):
        postings = [gmail("p1", "glassdoor:1", "https://www.glassdoor.ca/j?jobListingId=1"),
                    gmail("p2", "glassdoor:2", "https://www.glassdoor.ca/j?jobListingId=2")]
        _, chrome, _, merges = classify(postings, [listing("https://boards.greenhouse.io/x/1")])
        self.assertEqual([it["id"] for it in chrome], ["p1", "p2", "g1"])
        self.assertEqual(merges, [])

    def test_two_cities_hitting_two_postings_stay_a_github_item(self):
        postings = [gmail("p1", "a", "https://wellfound.com/1"),
                    gmail("p2", "b", "https://wellfound.com/2",
                          identity="software engineer intern acme|montreal")]
        github = [listing("https://boards.greenhouse.io/x/1",
                          locations=["Toronto, ON, Canada", "Montreal, QC, Canada"])]
        _, chrome, _, merges = classify(postings, github)
        self.assertEqual([it["id"] for it in chrome], ["p1", "p2", "g1"])
        self.assertEqual(merges, [])

    def test_multi_city_listing_matches_on_any_city(self):
        posting = gmail("p1", "a", "https://wellfound.com/1",
                        identity="software engineer intern acme|montreal")
        github = [listing("https://boards.greenhouse.io/x/1",
                          locations=["Toronto, ON, Canada", "Montreal, QC, Canada"])]
        self.assertEqual(classify([posting], github)[3], [("g1", "p1", False)])

    def test_listing_spelling_differences_still_match(self):
        github = [listing("https://boards.greenhouse.io/x/1", company="Acme Inc",
                          title="Software Engineering Intern (Summer 2027)", locations=["Toronto, ON"])]
        posting = gmail("p1", "a", "https://wellfound.com/1")
        self.assertEqual(classify([posting], github)[3], [("g1", "p1", False)])

    def test_posting_without_identity_never_merges(self):
        posting = gmail("p1", "a", "https://wellfound.com/1", identity=None)
        _, chrome, _, merges = classify([posting], [listing("https://boards.greenhouse.io/x/1")])
        self.assertEqual([it["id"] for it in chrome], ["p1", "g1"])
        self.assertEqual(merges, [])

    def test_plan_without_identity_still_works(self):
        posting = {"id": "p1", "key": "wellfound.com|x", "links": [{"text": "t", "url": "https://wellfound.com/1"}]}
        _, chrome, _, merges = classify([posting], [listing("https://boards.greenhouse.io/x/1")])
        self.assertEqual([it["id"] for it in chrome], ["p1", "g1"])
        self.assertEqual(merges, [])


class GmailPriorityTests(unittest.TestCase):
    def test_linkedin_posting_stays_with_the_fetcher(self):
        posting = gmail("p1", "linkedin:42", "https://www.linkedin.com/jobs/view/42/")
        linkedin, chrome, unsure, merges = classify([posting], [listing("https://boards.greenhouse.io/x/1")])
        self.assertEqual(linkedin, [{"id": "p1", "key": "linkedin:42"}])
        self.assertEqual((chrome, unsure), ([], []))
        self.assertEqual(merges, [("g1", "p1", False)])

    def test_sign_in_wall_falls_back_to_the_github_link(self):
        url = "https://boards.greenhouse.io/acme/1"
        posting = gmail("p1", "interninsider.me|x", WALL)
        _, chrome, unsure, merges = classify([posting], [listing(url)])
        self.assertEqual(chrome, [{"id": "p1", "key": "interninsider.me|x", "link": url}])
        self.assertEqual(unsure, [])
        self.assertEqual(merges, [("g1", "p1", True)])

    def test_missing_link_falls_back_to_the_github_link(self):
        url = "https://boards.greenhouse.io/acme/1"
        _, chrome, _, merges = classify([gmail("p1", "x")], [listing(url)])
        self.assertEqual(chrome[0]["link"], url)
        self.assertEqual(merges, [("g1", "p1", True)])

    def test_first_openable_github_link_is_used(self):
        bad, good = WALL, "https://boards.greenhouse.io/acme/2"
        _, chrome, _, merges = classify([gmail("p1", "x", WALL)], [listing(bad), listing(good)])
        self.assertEqual(chrome[0]["link"], good)
        self.assertEqual(merges, [("g1", "p1", False), ("g2", "p1", True)])

    def test_nothing_openable_is_unsure_with_the_gmail_reason(self):
        posting = gmail("p1", "x", WALL)
        _, chrome, unsure, merges = classify([posting], [listing("")])
        self.assertEqual(chrome, [])
        self.assertEqual(unsure, [("p1", "Intern Insider sign-in wall")])
        self.assertEqual(merges, [("g1", "p1", False)])

    def test_strict_falls_back_from_an_off_list_gmail_link(self):
        url = "https://boards.greenhouse.io/acme/1"
        posting = gmail("p1", "x", "https://careers.acme.example/1")
        _, chrome, unsure, _ = classify([posting], [listing(url)], strict=True)
        self.assertEqual((chrome[0]["link"], unsure), (url, []))

    def test_strict_with_both_links_off_list_is_unsure(self):
        posting = gmail("p1", "x", "https://careers.acme.example/1")
        _, chrome, unsure, _ = classify([posting], [listing("https://other.example/1")], strict=True)
        self.assertEqual(chrome, [])
        self.assertEqual(unsure, [("p1", "off-list domain careers.acme.example")])

    def test_off_list_gmail_link_is_kept_when_not_strict(self):
        link = "https://careers.acme.example/1"
        _, chrome, _, _ = classify([gmail("p1", "x", link)], [listing("https://boards.greenhouse.io/x/1")])
        self.assertEqual(chrome[0]["link"], link)


class LinkVettingTests(unittest.TestCase):
    def test_reasons(self):
        cases = [("", False, "no link"),
                 (WALL, False, "Intern Insider sign-in wall"),
                 ("https://app.interninsider.me/?jobId=aaa-1", False, "Intern Insider sign-in wall"),
                 ("not a url", False, "off-list domain ?"),
                 ("https://careers.acme.example/1", True, "off-list domain careers.acme.example"),
                 ("https://careers.acme.example/1", False, None),
                 ("https://boards.greenhouse.io/acme/1", True, None)]
        for link, strict, reason in cases:
            with self.subTest(link=link, strict=strict):
                self.assertEqual(wl.unopenable(link, strict), reason)

    def test_unopenable_github_listing_is_unsure(self):
        github = [listing("", company="Other")]
        self.assertEqual(classify([], github)[2], [("g1", "no link")])


class MainHarness(unittest.TestCase):
    """Runs main() against temp files: plan, GitHub list, batch file, agent
    files, verdict cache, decided file and prefetch folder. The prefetch is a
    fake (self.fetched / self.closed) unless a test patches its own in, and
    find_jobs is always a mock, so nothing touches the network."""

    STAMP = 1766000000.5

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.agents = self.root / "agents"
        wl.sync_agents.write_all(self.agents)
        self.prefetch_dir = self.root / "prefetch"
        self.cache_path, self.decided_path = self.root / "cache.json", self.root / "decided.json"
        self.profile, self.criteria = self.root / "profile.md", self.root / "criteria.md"
        self.profile.write_text("## Education\nTest profile\n")
        self.criteria.write_text("Test criteria\n")
        self.out = self.root / "batches.jsonl"
        self.fetched, self.closed, self.fetch_calls = {}, [], []
        self.finder = MagicMock(return_value=({}, []))

    def fake_fetch(self, items, out_dir):
        self.fetch_calls.append(([it["id"] for it in items], out_dir))
        real_fetch_all([], out_dir)  # clears old files, fetches nothing
        return dict(self.fetched), list(self.closed)

    def reader_file(self, pid):
        return str(self.prefetch_dir.resolve() / f"{pid}.txt")

    def fp(self):
        return wl.verdict_cache.fingerprint(self.profile, self.criteria)

    def write_cache(self, entries):
        self.cache_path.write_text(json.dumps({"entries": entries}))

    def entry(self, why="checked", fp=None):
        return {"verdict": "mismatch", "why": why, "date": date.today().isoformat(),
                "fp": None if why == "closed" else (fp or self.fp())}

    def decided(self):
        return json.loads(self.decided_path.read_text())

    def run_main(self, postings, github, *argv, fetch=None):
        plan, gh = self.root / "plan.json", self.root / "github.json"
        plan.write_text(json.dumps({"generated_at": self.STAMP, "postings": postings}))
        gh.write_text(json.dumps(github))
        vc = wl.verdict_cache
        stdout = io.StringIO()
        with patch.object(wl, "PLAN_PATH", plan), patch.object(wl, "GITHUB_PATH", gh), \
                patch.object(wl, "OUT_PATH", self.out), patch.object(wl, "AGENTS_DIR", self.agents), \
                patch.object(wl, "PREFETCH_DIR", self.prefetch_dir), \
                patch.object(wl.prefetch, "fetch_all", fetch or self.fake_fetch), \
                patch.object(wl, "find_jobs", self.finder), \
                patch.object(vc, "CACHE_PATH", self.cache_path), patch.object(vc, "DECIDED_PATH", self.decided_path), \
                patch.object(vc, "PROFILE_PATH", self.profile), patch.object(vc, "CRITERIA_PATH", self.criteria), \
                patch("sys.argv", ["work_list.py", *argv]), contextlib.redirect_stdout(stdout):
            wl.main()
        return [json.loads(line) for line in self.out.read_text().splitlines()], stdout.getvalue()


def ids(batches, agent):
    return [it["id"] for b in batches if b["agent"] == agent for it in b["items"]]


class BatchFileTests(MainHarness):
    def test_line_n_is_batch_n_and_agents_are_grouped(self):
        postings = [gmail(f"p{n}", f"linkedin:{n}", identity=None) for n in range(1, 10)]
        github = [listing(f"https://boards.greenhouse.io/x/{n}", company=f"Co{n}") for n in range(1, 6)]
        batches, out = self.run_main(postings, github)
        self.assertEqual([b["batch"] for b in batches], [1, 2, 3, 4])
        self.assertEqual([b["agent"] for b in batches],
                         ["linkedin-fetcher"] * 2 + ["posting-checker-chrome"] * 2)
        self.assertEqual([len(b["items"]) for b in batches], [8, 1, 4, 1])
        self.assertIn("14 postings: 0 reader, 9 LinkedIn, 5 Chrome, 0 cached ❌, 0 closed ❌, "
                      "0 ❓ without opening, 0 GitHub merged", out)
        self.assertIn("4 batches in batches.jsonl: lines 1-2 linkedin-fetcher, "
                      "lines 3-4 posting-checker-chrome (line N = batch N)", out)

    def test_merged_listing_is_reported_but_not_batched(self):
        batches, out = self.run_main([gmail("p1", "x", WALL)],
                                     [listing("https://boards.greenhouse.io/acme/1")])
        self.assertEqual(batches[0]["items"], [
            {"id": "p1", "key": "x", "link": "https://boards.greenhouse.io/acme/1"}])
        self.assertIn("1 postings: 0 reader, 0 LinkedIn, 1 Chrome, 0 cached ❌, 0 closed ❌, "
                      "0 ❓ without opening, 1 GitHub merged", out)
        self.assertIn("g1 merged into p1 (Gmail wins), GitHub link used", out)

    def test_reader_batches_come_first_and_the_range_line_names_each_agent(self):
        postings = [gmail("p1", "linkedin:1", identity=None), gmail("p2", "linkedin:2", identity=None),
                    gmail("p3", "linkedin:3", identity=None),
                    gmail("p4", "wellfound.com|x", "https://wellfound.com/jobs/4", identity=None)]
        self.fetched = {"p1": self.reader_file("p1"), "p2": self.reader_file("p2")}
        batches, out = self.run_main(postings, [], "--reader-size", "1")
        self.assertEqual([(b["batch"], b["agent"]) for b in batches],
                         [(1, "posting-reader"), (2, "posting-reader"), (3, "linkedin-fetcher"),
                          (4, "posting-checker-chrome")])
        self.assertIn("4 batches in batches.jsonl: lines 1-2 posting-reader, line 3 linkedin-fetcher, "
                      "line 4 posting-checker-chrome (line N = batch N)", out)
        self.assertIn("4 postings: 2 reader, 1 LinkedIn, 1 Chrome, 0 cached ❌, 0 closed ❌", out)

    def test_agents_without_batches_are_left_out_of_the_range_line(self):
        batches, out = self.run_main([gmail("p1", "x", "https://wellfound.com/jobs/1")], [])
        self.assertIn("1 batches in batches.jsonl: line 1 posting-checker-chrome (line N = batch N)", out)
        _, out = self.run_main([], [])
        self.assertIn("0 batches in batches.jsonl\n", out)
        self.assertEqual(self.out.read_text(), "")


class AgentCheckTests(MainHarness):
    def test_stale_agent_files_stop_the_run_with_one_line(self):
        (self.agents / "posting-reader.md").write_text("edited by hand\n")
        with self.assertRaises(SystemExit) as stop:
            self.run_main([gmail("p1", "linkedin:1")], [])
        message = str(stop.exception.code)
        self.assertTrue(message.startswith("Agent files are out of date"))
        self.assertIn("posting-reader.md", message)
        self.assertIn("sync_agents.py", message)
        self.assertNotIn("\n", message)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.decided_path.exists())
        self.assertEqual(self.fetch_calls, [])

    def test_missing_agent_files_count_as_stale(self):
        with patch.object(wl, "AGENTS_DIR", self.root / "none"), self.assertRaises(SystemExit) as stop:
            wl.check_agents()
        self.assertIn("agent files are out of date", str(stop.exception.code).lower())

    def test_current_agent_files_pass(self):
        with patch.object(wl, "AGENTS_DIR", self.agents):
            wl.check_agents()

    def test_allowlist_is_the_hooks(self):
        self.assertEqual(wl.ALLOW, wl.sync_agents.load_hosts()[2])
        self.assertIn("greenhouse.io", wl.ALLOW)


class CacheTests(MainHarness):
    POSTINGS = [gmail("p1", "linkedin:1", identity=None),
                gmail("p2", "glassdoor:2", "https://www.glassdoor.ca/job?jobListingId=2", identity=None),
                gmail("p3", "interninsider:3", WALL, identity=None),
                gmail("p4", "interninsider:4", WALL, identity=None),
                gmail("p5", "linkedin:5", identity=None),
                gmail("p6", "linkedin:6", identity=None)]

    def setUp(self):
        super().setUp()
        self.write_cache({"linkedin:1": self.entry(), "glassdoor:2": self.entry(),
                          "interninsider:3": self.entry("closed"), "linkedin:6": self.entry(fp="old")})

    def test_cached_board_ids_leave_every_list_and_intern_insider_entries_are_ignored(self):
        batches, out = self.run_main(self.POSTINGS, [])
        self.assertEqual([p["id"] for p in self.finder.call_args.args[0]], ["p3", "p4"])
        self.assertEqual(self.fetch_calls[0][0], ["p5", "p6"])
        self.assertEqual(ids(batches, "linkedin-fetcher"), ["p5", "p6"])
        self.assertEqual(ids(batches, "posting-checker-chrome"), [])
        self.assertIn("cached ❌ (not re-checked): p1 p2\n", out)
        self.assertIn("6 postings: 0 reader, 2 LinkedIn, 0 Chrome, 2 cached ❌, 0 closed ❌, 2 ❓", out)
        self.assertIn("  p3: Intern Insider sign-in wall, no exact LinkedIn match", out)
        self.assertIn("  p4: Intern Insider sign-in wall, no exact LinkedIn match", out)
        self.assertEqual(self.decided(), {"generated_at": self.STAMP, "fp": self.fp(),
                                          "failed": {"p1": "checked", "p2": "checked"},
                                          "cacheable": ["p5", "p6"]})

    def test_cached_ids_skip_the_lookup(self):
        walled = gmail("p1", "glassdoor:1", WALL, identity=None)
        self.write_cache({"glassdoor:1": self.entry("closed")})
        _, out = self.run_main([walled, gmail("p2", "interninsider:2", WALL, identity=None)], [])
        self.assertEqual([p["id"] for p in self.finder.call_args.args[0]], ["p2"])
        self.assertIn("cached ❌ (not re-checked): p1\n", out)
        self.assertEqual(self.decided()["failed"], {"p1": "closed"})

    def test_no_cache_checks_everything_again(self):
        batches, out = self.run_main(self.POSTINGS, [], "--no-cache")
        self.assertEqual([p["id"] for p in self.finder.call_args.args[0]], ["p3", "p4"])
        self.assertEqual(ids(batches, "linkedin-fetcher"), ["p1", "p5", "p6"])
        self.assertEqual(ids(batches, "posting-checker-chrome"), ["p2"])
        self.assertNotIn("cached", out.split("\n", 1)[1])
        self.assertEqual(self.decided()["failed"], {})

    def test_decided_file_is_rewritten_even_when_nothing_is_settled(self):
        self.write_cache({})
        self.decided_path.write_text(json.dumps({"generated_at": 1.0, "failed": {"p1": "checked"}}))
        self.run_main([gmail("p1", "linkedin:1")], [])
        self.assertEqual(self.decided(), {"generated_at": self.STAMP, "fp": self.fp(), "failed": {},
                                          "cacheable": ["p1"]})

    def test_decided_file_carries_the_fingerprint_work_list_used(self):
        self.write_cache({})
        self.run_main([], [])
        self.assertEqual(self.decided()["fp"], self.fp())
        self.criteria.write_text("Changed criteria\n")
        self.run_main([], [])
        self.assertEqual(self.decided()["fp"], self.fp())
        self.assertEqual(self.decided()["fp"],
                         wl.verdict_cache.fingerprint(self.profile, self.criteria))

    def test_cacheable_lists_own_page_ids_sent_to_a_checker_in_numeric_order(self):
        glassdoor = "https://www.glassdoor.ca/job?jobListingId=9"
        postings = [gmail("p10", "linkedin:10", identity=None),
                    gmail("p2", "linkedin:2", identity=None),
                    gmail("p9", "glassdoor:9", glassdoor, identity=None),
                    gmail("p3", "linkedin:3", identity=None),       # cached
                    gmail("p4", "linkedin:4", identity=None),       # closed
                    gmail("p5", "wellfound.com|x", "https://wellfound.com/jobs/5", identity=None),
                    gmail("p6", "interninsider:6", WALL, identity=None),   # looked up
                    gmail("p11", "linkedin:11", identity=None)]     # prefetched for the reader
        self.write_cache({"linkedin:3": self.entry()})
        self.finder.return_value = ({"p6": "66"}, [])
        self.closed = ["p4"]
        self.fetched = {"p11": self.reader_file("p11")}
        batches, _ = self.run_main(postings, [listing("https://boards.greenhouse.io/x/1", company="Other")])
        self.assertEqual(ids(batches, "posting-reader"), ["p11"])
        self.assertEqual(self.decided()["cacheable"], ["p2", "p9", "p10", "p11"])
        self.assertEqual(self.decided()["failed"], {"p3": "checked", "p4": "closed"})


class PrefetchTests(MainHarness):
    GH = "https://boards.greenhouse.io/acme/jobs/7"

    def test_fetched_postings_go_to_the_reader_and_failures_stay(self):
        postings = [gmail("p1", "linkedin:1", identity=None), gmail("p2", "linkedin:2", identity=None),
                    gmail("p3", "other|x", "https://boards.greenhouse.io/acme/jobs/3", identity=None)]
        github = [listing(self.GH, company="Other")]
        self.fetched = {"p1": self.reader_file("p1"), "g1": self.reader_file("g1")}
        batches, out = self.run_main(postings, github)
        self.assertEqual(self.fetch_calls, [(["p3", "g1", "p1", "p2"], self.prefetch_dir)])
        self.assertEqual(batches[0], {"batch": 1, "agent": "posting-reader", "items": [
            {"id": "g1", "key": "github", "file": self.reader_file("g1"), "link": self.GH},
            {"id": "p1", "key": "linkedin:1", "file": self.reader_file("p1"),
             "link": "https://www.linkedin.com/jobs/view/1/"}]})
        self.assertEqual(batches[1], {"batch": 2, "agent": "linkedin-fetcher",
                                      "items": [{"id": "p2", "key": "linkedin:2"}]})
        self.assertEqual(batches[2]["items"], [
            {"id": "p3", "key": "other|x", "link": "https://boards.greenhouse.io/acme/jobs/3"}])
        self.assertIn("4 postings: 2 reader, 1 LinkedIn, 1 Chrome", out)

    def test_closed_gmail_postings_are_remembered_under_their_own_key_and_github_ones_only_dropped(self):
        p1 = gmail("p1", "linkedin:1", identity=None)
        p1["merged_keys"] = ["linkedin:99", "wellfound.com|software intern acme"]
        self.closed = ["p1", "g1"]
        batches, out = self.run_main([p1, gmail("p2", "linkedin:2", identity=None)],
                                     [listing("https://www.linkedin.com/jobs/view/5/", company="Other")])
        self.assertEqual(ids(batches, "linkedin-fetcher"), ["p2"])
        self.assertEqual(ids(batches, "posting-checker-chrome"), [])
        self.assertIn("closed ❌ (LinkedIn: no longer accepting applications): p1 g1\n", out)
        self.assertIn("3 postings: 0 reader, 1 LinkedIn, 0 Chrome, 0 cached ❌, 2 closed ❌", out)
        entries = json.loads(self.cache_path.read_text())["entries"]
        self.assertEqual(sorted(entries), ["linkedin:1"])
        self.assertEqual({e["why"] for e in entries.values()}, {"closed"})
        self.assertEqual(self.decided()["failed"], {"p1": "closed"})
        self.assertEqual(self.decided()["cacheable"], ["p2"])

    def test_b_closed_intern_insider_posting_settles_this_run_only(self):
        """A posting keyed interninsider:777 reported closed, via the LinkedIn
        lookup or a borrowed GitHub link: ❌ for this run, never cached."""
        greenhouse = "https://boards.greenhouse.io/acme/jobs/1"
        cases = {"lookup": ([], {"p1": "777"}), "borrowed link": ([listing(greenhouse)], {})}
        for name, (github, found) in cases.items():
            with self.subTest(name):
                self.cache_path.unlink(missing_ok=True)
                self.finder.return_value = (found, [])
                self.closed = ["p1"]
                batches, out = self.run_main([gmail("p1", "interninsider:777", WALL)], github)
                self.assertEqual(batches, [])
                self.assertIn("closed ❌ (LinkedIn: no longer accepting applications): p1\n", out)
                self.assertEqual(self.decided()["failed"], {"p1": "closed"})
                self.assertEqual(self.decided()["cacheable"], [])
                self.assertFalse(self.cache_path.exists())

    def test_closed_glassdoor_posting_is_remembered_only_on_its_own_link(self):
        own = "https://www.glassdoor.ca/job?jobListingId=1"
        postings = [gmail("p1", "glassdoor:1", own, identity=None),
                    gmail("p2", "glassdoor:2")]    # no link: borrows the GitHub one
        self.closed = ["p1", "p2"]
        _, out = self.run_main(postings, [listing("https://boards.greenhouse.io/acme/jobs/2")])
        self.assertIn("g1 merged into p2 (Gmail wins), GitHub link used", out)
        self.assertEqual(sorted(json.loads(self.cache_path.read_text())["entries"]), ["glassdoor:1"])
        self.assertEqual(self.decided()["failed"], {"p1": "closed", "p2": "closed"})
        self.assertEqual(self.decided()["cacheable"], [])

    def test_closed_postings_are_remembered_with_no_cache(self):
        self.closed = ["p1"]
        self.run_main([gmail("p1", "linkedin:1")], [], "--no-cache")
        self.assertIn("linkedin:1", json.loads(self.cache_path.read_text())["entries"])
        self.assertEqual(self.decided()["failed"], {"p1": "closed"})

    def test_closed_postings_are_settled_when_the_cache_cant_be_saved(self):
        self.closed = ["p1"]
        with patch.object(wl.verdict_cache, "save", side_effect=PermissionError("x")):
            _, out = self.run_main([gmail("p1", "linkedin:1")], [])
        self.assertIn("Warning: verdict cache not saved (PermissionError)", out)
        self.assertEqual(self.decided()["failed"], {"p1": "closed"})

    def test_no_prefetch_still_clears_old_files(self):
        self.prefetch_dir.mkdir()
        (self.prefetch_dir / "p9.txt").write_text("old page text")
        self.fetched = {"p1": self.reader_file("p1")}
        batches, _ = self.run_main([gmail("p1", "linkedin:1")], [], "--no-prefetch")
        self.assertEqual(self.fetch_calls, [([], self.prefetch_dir)])
        self.assertEqual(list(self.prefetch_dir.iterdir()), [])
        self.assertEqual(ids(batches, "linkedin-fetcher"), ["p1"])
        self.assertEqual(ids(batches, "posting-reader"), [])

    def test_reader_link(self):
        self.assertEqual(wl.reader_link({"key": "linkedin:42"}), "https://www.linkedin.com/jobs/view/42/")
        self.assertEqual(wl.reader_link({"key": "github", "link": self.GH}), self.GH)
        self.assertEqual(wl.reader_link({"key": "linkedin:x", "link": "https://a.example/1"}), "https://a.example/1")

    def test_no_page_or_email_text_reaches_stdout(self):
        """Real fetch_all with a fake get serving the fixtures."""
        fixtures = Path(__file__).parent / "fixtures"
        open_page = (fixtures / "prefetch_linkedin_open.html").read_text()
        closed_page = (fixtures / "prefetch_linkedin_closed.html").read_text()
        greenhouse = (fixtures / "prefetch_greenhouse.json").read_text()
        pages = {wl.prefetch.LINKEDIN_URL.format(1): open_page, wl.prefetch.LINKEDIN_URL.format(2): closed_page,
                 wl.prefetch.GREENHOUSE_URL.format("acme", 7): greenhouse}

        def get(url, **kwargs):
            return MagicMock(status_code=200 if url in pages else 404, text=pages.get(url, ""))

        postings = [gmail(f"p{n}", f"linkedin:{n}", identity=None) for n in (1, 2, 3)]
        for p in postings:
            p["text"] = "EMAIL BODY Secret Corp Junior Wizard"
        fetch = partial(real_fetch_all, get=get, sleep=lambda s: None)
        batches, out = self.run_main(postings, [listing(self.GH, company="Other")], fetch=fetch)

        self.assertEqual(ids(batches, "posting-reader"), ["g1", "p1"])
        self.assertEqual(ids(batches, "linkedin-fetcher"), ["p3"])
        self.assertIn("closed ❌ (LinkedIn: no longer accepting applications): p2\n", out)
        reader_file = Path(batches[0]["items"][1]["file"])
        self.assertTrue(reader_file.read_text().startswith(wl.prefetch.HEADER + "\n"))
        leaked = ["EMAIL BODY", "Secret Corp", "Wizard"]
        for page in (wl.prefetch.parse_linkedin(open_page), wl.prefetch.parse_linkedin(closed_page),
                     wl.prefetch.parse_greenhouse(greenhouse)):
            leaked += [page[f] for f in ("title", "company", "location") if page[f]]
            leaked += wl.prefetch.html_to_text(page["description"]).split("\n")[:3]
        for text in filter(None, leaked):
            self.assertNotIn(text, out)
        allowed = re.compile(r"^(\d+ postings: .*|\d+ batches in batches\.jsonl.*|cached ❌ .*|closed ❌ .*"
                             r"|g\d+ merged into p\d+.*|p\d+ found on LinkedIn .*|❓ without opening:"
                             r"|  [gp]\d+: .*)$")
        for line in out.splitlines():
            self.assertRegex(line, allowed)


class OwnPageTests(unittest.TestCase):
    GD = "https://www.glassdoor.ca/job?jobListingId=2"
    PLAN = {"postings": [gmail("p1", "linkedin:1"), gmail("p2", "glassdoor:2", GD),
                         gmail("p3", "interninsider:777", WALL), gmail("p4", "glassdoor:4"),
                         gmail("p5", "wellfound.com|x", "https://wellfound.com/jobs/5"),
                         gmail("p6", "linkedin:6")]}

    def test_own_page_ids(self):
        items = [{"id": "p1", "key": "linkedin:1"},
                 {"id": "p2", "key": "glassdoor:2", "link": self.GD},
                 {"id": "p3", "key": "linkedin:777"},
                 {"id": "p4", "key": "glassdoor:4", "link": "https://boards.greenhouse.io/acme/1"},
                 {"id": "p5", "key": "wellfound.com|x", "link": "https://wellfound.com/jobs/5"},
                 {"id": "p6", "key": "linkedin:7"},
                 {"id": "g1", "key": "github", "link": "https://boards.greenhouse.io/x/1"}]
        self.assertEqual(wl.own_page_ids(self.PLAN, items), {"p1", "p2"})

    def test_glassdoor_with_a_borrowed_link_is_not_own_page(self):
        plan = {"postings": [gmail("p1", "glassdoor:1", "https://www.glassdoor.ca/job?jobListingId=1")]}
        item = {"id": "p1", "key": "glassdoor:1", "link": "https://boards.greenhouse.io/acme/1"}
        self.assertEqual(wl.own_page_ids(plan, [item]), set())

    def test_no_items_no_ids(self):
        self.assertEqual(wl.own_page_ids(self.PLAN, []), set())


class LookupTests(unittest.TestCase):
    PLAN = {"postings": [gmail("p1", "linkedin:42"), gmail("p2", "interninsider:a", WALL),
                         gmail("p3", "interninsider:b", WALL), gmail("p4", "interninsider:c", WALL),
                         gmail("p5", "jobright.ai|x")]}

    def look_up(self, found, unanswered=()):
        linkedin, _, unsure, _ = wl.classify(self.PLAN, [], True)
        with patch.object(wl, "find_jobs", return_value=(found, list(unanswered))) as finder:
            result = wl.look_up(self.PLAN, linkedin, unsure)
        self.assertEqual([p["id"] for p in finder.call_args.args[0]], ["p2", "p3", "p4"])
        return result

    def test_found_postings_go_to_the_fetcher_under_their_own_id(self):
        linkedin, unsure, lines = self.look_up({"p2": "77", "p3": "42"}, ["p4"])
        self.assertEqual(linkedin, [{"id": "p1", "key": "linkedin:42"}, {"id": "p2", "key": "linkedin:77"},
                                    {"id": "p3", "key": "linkedin:42"}])
        self.assertEqual(unsure, [("p4", "Intern Insider sign-in wall, LinkedIn didn't answer"),
                                  ("p5", "no link")])
        self.assertEqual(lines, ["p2 found on LinkedIn (linkedin:77)",
                                 "p3 found on LinkedIn (linkedin:42), same job as p1"])

    def test_nothing_found_stays_unsure(self):
        _, unsure, lines = self.look_up({})
        self.assertEqual(unsure[0], ("p2", "Intern Insider sign-in wall, no exact LinkedIn match"))
        self.assertEqual(lines, [])

    def test_no_search_without_a_sign_in_wall(self):
        with patch.object(wl, "find_jobs") as finder:
            self.assertEqual(wl.look_up({"postings": []}, [], [("g1", "no link")]), ([], [("g1", "no link")], []))
        finder.assert_not_called()


if __name__ == "__main__":
    unittest.main()
