"""Checks for the verify-postings work list: GitHub listings merged into the
Gmail postings they repeat, link vetting and the batch file. No network or Gmail.

    venv/bin/python -m unittest test_work_list -v
"""

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_spec = importlib.util.spec_from_file_location(
    "work_list", Path(__file__).parent / ".claude/skills/verify-postings/work_list.py")
wl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wl)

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


class BatchFileTests(unittest.TestCase):
    def run_main(self, postings, github, *argv):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan, gh, out = root / "plan.json", root / "github.json", root / "batches.jsonl"
            plan.write_text(json.dumps({"postings": postings}))
            gh.write_text(json.dumps(github))
            stdout = io.StringIO()
            with patch.object(wl, "PLAN_PATH", plan), patch.object(wl, "GITHUB_PATH", gh), \
                    patch.object(wl, "OUT_PATH", out), patch("sys.argv", ["work_list.py", *argv]), \
                    contextlib.redirect_stdout(stdout):
                wl.main()
            return [json.loads(line) for line in out.read_text().splitlines()], stdout.getvalue()

    def test_line_n_is_batch_n_and_agents_are_grouped(self):
        postings = [gmail(f"p{n}", f"linkedin:{n}", identity=None) for n in range(1, 10)]
        github = [listing(f"https://boards.greenhouse.io/x/{n}", company=f"Co{n}") for n in range(1, 6)]
        batches, out = self.run_main(postings, github)
        self.assertEqual([b["batch"] for b in batches], [1, 2, 3, 4])
        self.assertEqual([b["agent"] for b in batches],
                         ["linkedin-fetcher"] * 2 + ["posting-checker-chrome"] * 2)
        self.assertEqual([len(b["items"]) for b in batches], [8, 1, 4, 1])
        self.assertIn("14 postings: 9 LinkedIn, 5 Chrome, 0 ❓ without opening, 0 GitHub merged", out)
        self.assertIn("lines 1-2 linkedin-fetcher, lines 3-4 posting-checker-chrome", out)

    def test_merged_listing_is_reported_but_not_batched(self):
        batches, out = self.run_main([gmail("p1", "x", WALL)],
                                     [listing("https://boards.greenhouse.io/acme/1")])
        self.assertEqual(batches[0]["items"], [
            {"id": "p1", "key": "x", "link": "https://boards.greenhouse.io/acme/1"}])
        self.assertIn("1 postings: 0 LinkedIn, 1 Chrome, 0 ❓ without opening, 1 GitHub merged", out)
        self.assertIn("g1 merged into p1 (Gmail wins), GitHub link used", out)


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
