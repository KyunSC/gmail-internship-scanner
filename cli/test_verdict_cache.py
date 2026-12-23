"""Checks for the verdict cache: which keys are remembered, when an entry
still applies, pruning, and the decided file tied to one plan. No network.

    venv/bin/python -m unittest test_verdict_cache -v
"""

import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import verdict_cache as vc

TODAY = date(2026, 12, 19)
FP = "a" * 64
OTHER_FP = "b" * 64


def posting(pid, key, merged=()):
    return {"id": pid, "key": key, "merged_keys": list(merged)}


def plan_of(*postings, generated_at=1766150000.25):
    return {"generated_at": generated_at, "postings": list(postings), "emails": []}


class TmpDirTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()


class FingerprintTests(TmpDirTest):
    def test_changes_with_either_file_and_missing_is_empty(self):
        profile, criteria = self.dir / "profile.md", self.dir / "criteria.md"
        missing = vc.fingerprint(profile, criteria)
        profile.write_text("")
        criteria.write_text("")
        self.assertEqual(vc.fingerprint(profile, criteria), missing)
        profile.write_text("GPA 3.9")
        one = vc.fingerprint(profile, criteria)
        self.assertNotEqual(one, missing)
        criteria.write_text("Summer 2027")
        self.assertNotEqual(vc.fingerprint(profile, criteria), one)

    def test_moving_bytes_between_files_changes_it(self):
        profile, criteria = self.dir / "profile.md", self.dir / "criteria.md"
        profile.write_text("ab")
        criteria.write_text("c")
        first = vc.fingerprint(profile, criteria)
        profile.write_text("a")
        criteria.write_text("bc")
        self.assertNotEqual(vc.fingerprint(profile, criteria), first)


class CacheableTests(unittest.TestCase):
    def test_only_linkedin_and_glassdoor_ids(self):
        self.assertTrue(vc.cacheable("linkedin:4012345678"))
        self.assertTrue(vc.cacheable("glassdoor:1009"))
        self.assertFalse(vc.cacheable("interninsider:abc"))
        self.assertFalse(vc.cacheable("wellfound.com|software intern acme"))
        self.assertFalse(vc.cacheable(None))


class RecordTests(unittest.TestCase):
    def test_text_keys_are_never_recorded(self):
        plan = plan_of(posting("p1", "wellfound.com|software intern acme",
                               merged=["simplify.jobs|software intern acme"]))
        cache = {"entries": {}}
        self.assertEqual(vc.record(cache, plan, ["p1"], "checked", FP, TODAY), 0)
        self.assertEqual(cache["entries"], {})

    def test_writes_only_the_own_key_never_merged_keys(self):
        plan = plan_of(posting("p1", "linkedin:1", merged=["glassdoor:2", "wellfound.com|x"]))
        cache = {"entries": {}}
        self.assertEqual(vc.record(cache, plan, ["p1"], "checked", FP, TODAY), 1)
        self.assertEqual(set(cache["entries"]), {"linkedin:1"})
        self.assertEqual(cache["entries"]["linkedin:1"],
                         {"verdict": "mismatch", "why": "checked", "date": "2026-12-19", "fp": FP})

    def test_intern_insider_keys_are_never_recorded(self):
        plan = plan_of(posting("p1", "interninsider:abc", merged=["linkedin:5"]))
        cache = {"entries": {}}
        for why in ("checked", "closed"):
            with self.subTest(why=why):
                self.assertEqual(vc.record(cache, plan, ["p1"], why, FP, TODAY), 0)
                self.assertEqual(cache["entries"], {})

    def test_unknown_why_is_refused(self):
        with self.assertRaises(ValueError):
            vc.record({"entries": {}}, plan_of(posting("p1", "linkedin:1")), ["p1"], "guess", FP, TODAY)

    def test_closed_stores_no_fingerprint(self):
        plan = plan_of(posting("p1", "linkedin:1"))
        cache = {"entries": {}}
        vc.record(cache, plan, ["p1"], "closed", FP, TODAY)
        self.assertIsNone(cache["entries"]["linkedin:1"]["fp"])

    def test_closed_is_never_downgraded(self):
        plan = plan_of(posting("p1", "linkedin:1"))
        cache = {"entries": {}}
        vc.record(cache, plan, ["p1"], "closed", FP, TODAY - timedelta(days=3))
        self.assertEqual(vc.record(cache, plan, ["p1"], "checked", FP, TODAY), 0)
        self.assertEqual(cache["entries"]["linkedin:1"]["why"], "closed")
        self.assertIsNone(cache["entries"]["linkedin:1"]["fp"])

    def test_checked_is_upgraded_to_closed(self):
        plan = plan_of(posting("p1", "linkedin:1"))
        cache = {"entries": {}}
        vc.record(cache, plan, ["p1"], "checked", FP, TODAY)
        self.assertEqual(vc.record(cache, plan, ["p1"], "closed", FP, TODAY), 1)
        self.assertEqual(cache["entries"]["linkedin:1"]["why"], "closed")

    def test_ids_not_in_the_plan_are_ignored(self):
        plan = plan_of(posting("p1", "linkedin:1"))
        cache = {"entries": {}}
        self.assertEqual(vc.record(cache, plan, ["p9", "g1"], "checked", FP, TODAY), 0)
        self.assertEqual(cache["entries"], {})


class FailedIdsTests(unittest.TestCase):
    def test_own_key_only_not_merged_keys(self):
        cache = {"entries": {"glassdoor:2": {"verdict": "mismatch", "why": "checked",
                                             "date": "2026-12-01", "fp": FP}}}
        plan = plan_of(posting("p1", "linkedin:1", merged=["glassdoor:2"]))
        self.assertEqual(vc.failed_ids(plan, cache, FP, TODAY), {})
        plan = plan_of(posting("p1", "glassdoor:2"))
        self.assertEqual(vc.failed_ids(plan, cache, FP, TODAY), {"p1": "checked"})

    def test_other_fingerprint_drops_checked_but_keeps_closed(self):
        cache = {"entries": {
            "linkedin:1": {"verdict": "mismatch", "why": "checked", "date": "2026-12-01", "fp": OTHER_FP},
            "linkedin:2": {"verdict": "mismatch", "why": "closed", "date": "2026-12-01", "fp": None}}}
        plan = plan_of(posting("p1", "linkedin:1"), posting("p2", "linkedin:2"))
        self.assertEqual(vc.failed_ids(plan, cache, FP, TODAY), {"p2": "closed"})
        self.assertEqual(vc.failed_ids(plan, cache, OTHER_FP, TODAY), {"p1": "checked", "p2": "closed"})

    def test_text_key_in_the_file_is_ignored(self):
        cache = {"entries": {"wellfound.com|x": {"verdict": "mismatch", "why": "closed",
                                                 "date": "2026-12-01", "fp": None}}}
        self.assertEqual(vc.failed_ids(plan_of(posting("p1", "wellfound.com|x")), cache, FP, TODAY), {})

    def test_intern_insider_entry_is_ignored(self):
        cache = {"entries": {"interninsider:abc": {"verdict": "mismatch", "why": "closed",
                                                   "date": "2026-12-01", "fp": None}}}
        plan = plan_of(posting("p1", "interninsider:abc"))
        self.assertEqual(vc.failed_ids(plan, cache, FP, TODAY), {})

    def test_checked_entry_counts_for_checked_keep_days_only(self):
        self.assertEqual(vc.CHECKED_KEEP_DAYS, 30)
        plan = plan_of(posting("p1", "linkedin:1"))
        for age, settled in [(0, True), (vc.CHECKED_KEEP_DAYS, True), (vc.CHECKED_KEEP_DAYS + 1, False)]:
            with self.subTest(age=age):
                day = (TODAY - timedelta(days=age)).isoformat()
                cache = {"entries": {"linkedin:1": {"verdict": "mismatch", "why": "checked",
                                                    "date": day, "fp": FP}}}
                self.assertEqual(vc.failed_ids(plan, cache, FP, TODAY), {"p1": "checked"} if settled else {})

    def test_closed_entry_is_not_bounded_by_checked_keep_days(self):
        plan = plan_of(posting("p1", "linkedin:1"))
        day = (TODAY - timedelta(days=vc.KEEP_DAYS)).isoformat()
        cache = {"entries": {"linkedin:1": {"verdict": "mismatch", "why": "closed", "date": day, "fp": None}}}
        self.assertEqual(vc.failed_ids(plan, cache, FP, TODAY), {"p1": "closed"})

    def test_today_defaults_to_the_real_date(self):
        plan = plan_of(posting("p1", "linkedin:1"), posting("p2", "linkedin:2"))
        real = date.today()
        cache = {"entries": {
            "linkedin:1": {"verdict": "mismatch", "why": "checked", "date": real.isoformat(), "fp": FP},
            "linkedin:2": {"verdict": "mismatch", "why": "checked",
                           "date": (real - timedelta(days=vc.CHECKED_KEEP_DAYS + 1)).isoformat(), "fp": FP}}}
        self.assertEqual(vc.failed_ids(plan, cache, FP), {"p1": "checked"})

    def test_malformed_entries_are_absent(self):
        bad = [{"verdict": "match", "why": "checked", "date": "2026-12-01", "fp": FP},
               {"verdict": "mismatch", "why": "guess", "date": "2026-12-01", "fp": FP},
               {"verdict": "mismatch", "why": "checked", "date": "yesterday", "fp": FP},
               {"verdict": "mismatch", "why": "checked", "date": "2026-12-01", "fp": None},
               "mismatch"]
        for entry in bad:
            with self.subTest(entry=entry):
                cache = {"entries": {"linkedin:1": entry}}
                self.assertEqual(vc.failed_ids(plan_of(posting("p1", "linkedin:1")), cache, FP, TODAY), {})


class ForgetTests(unittest.TestCase):
    def checked(self, day="2026-12-10"):
        return {"verdict": "mismatch", "why": "checked", "date": day, "fp": FP}

    def closed(self):
        return {"verdict": "mismatch", "why": "closed", "date": "2026-12-10", "fp": None}

    def test_drops_the_checked_entry_of_the_own_key(self):
        plan = plan_of(posting("p1", "linkedin:1"), posting("p2", "glassdoor:2"))
        cache = {"entries": {"linkedin:1": self.checked(), "glassdoor:2": self.checked()}}
        self.assertEqual(vc.forget(cache, plan, ["p1", "p2"]), 2)
        self.assertEqual(cache["entries"], {})

    def test_never_drops_a_closed_entry(self):
        plan = plan_of(posting("p1", "linkedin:1"))
        cache = {"entries": {"linkedin:1": self.closed()}}
        self.assertEqual(vc.forget(cache, plan, ["p1"]), 0)
        self.assertEqual(cache["entries"], {"linkedin:1": self.closed()})

    def test_leaves_merged_keys_alone(self):
        plan = plan_of(posting("p1", "linkedin:1", merged=["glassdoor:2"]))
        cache = {"entries": {"glassdoor:2": self.checked()}}
        self.assertEqual(vc.forget(cache, plan, ["p1"]), 0)
        self.assertEqual(set(cache["entries"]), {"glassdoor:2"})

    def test_ignores_unknown_ids_and_uncacheable_keys(self):
        plan = plan_of(posting("p1", "wellfound.com|x"), posting("p2", "interninsider:abc"),
                       posting("p3", "linkedin:3"))
        cache = {"entries": {"wellfound.com|x": self.checked(), "interninsider:abc": self.checked(),
                             "linkedin:3": self.checked()}}
        self.assertEqual(vc.forget(cache, plan, ["p1", "p2", "p9", "g1"]), 0)
        self.assertEqual(set(cache["entries"]), {"wellfound.com|x", "interninsider:abc", "linkedin:3"})

    def test_missing_entry_and_repeated_ids_count_once(self):
        plan = plan_of(posting("p1", "linkedin:1"), posting("p2", "linkedin:2"))
        cache = {"entries": {"linkedin:1": self.checked()}}
        self.assertEqual(vc.forget(cache, plan, ["p1", "p1", "p2"]), 1)
        self.assertEqual(cache["entries"], {})
        self.assertEqual(vc.forget({}, plan, ["p1"]), 0)


class LoadSaveTests(TmpDirTest):
    def test_missing_corrupt_or_wrong_shape_is_empty(self):
        path = self.dir / "cache.json"
        self.assertEqual(vc.load(path), {"entries": {}})
        for text in ["{not json", "[]", '{"entries": []}', '{"other": {}}', "null"]:
            with self.subTest(text=text):
                path.write_text(text)
                self.assertEqual(vc.load(path), {"entries": {}})

    def test_load_drops_malformed_entries(self):
        path = self.dir / "cache.json"
        good = {"verdict": "mismatch", "why": "closed", "date": "2026-12-01", "fp": None}
        path.write_text(json.dumps({"entries": {"linkedin:1": good, "linkedin:2": {"why": 3},
                                                "wellfound.com|x": good, "interninsider:abc": good,
                                                "glassdoor:3": good}}))
        self.assertEqual(vc.load(path), {"entries": {"linkedin:1": good, "glassdoor:3": good}})

    def test_round_trip_and_pruning(self):
        path = self.dir / "cache.json"
        plan = plan_of(posting("p1", "linkedin:1"), posting("p2", "linkedin:2"),
                       posting("p3", "linkedin:3"))
        cache = vc.load(path)
        vc.record(cache, plan, ["p1"], "checked", FP, TODAY - timedelta(days=vc.KEEP_DAYS + 1))
        vc.record(cache, plan, ["p2"], "closed", FP, TODAY - timedelta(days=vc.KEEP_DAYS))
        vc.record(cache, plan, ["p3"], "checked", FP, TODAY)
        vc.save(cache, path, today=TODAY)
        self.assertEqual(set(vc.load(path)["entries"]), {"linkedin:2", "linkedin:3"})
        self.assertEqual(vc.failed_ids(plan, vc.load(path), FP, TODAY), {"p2": "closed", "p3": "checked"})
        self.assertEqual([f.name for f in self.dir.iterdir()], ["cache.json"])


class DecidedTests(TmpDirTest):
    EMPTY_RUN = {"failed": {}, "fp": None, "cacheable": []}

    def setUp(self):
        super().setUp()
        self.path = self.dir / "decided.json"
        self.plan = plan_of(posting("p1", "linkedin:1"), posting("p2", "linkedin:2"))

    def test_round_trip(self):
        vc.write_decided(self.plan, {"p1": "checked", "p2": "closed"}, self.path)
        self.assertEqual(vc.read_decided(self.plan, self.path), {"p1": "checked", "p2": "closed"})

    def test_missing_or_corrupt_is_empty(self):
        self.assertEqual(vc.read_decided(self.plan, self.path), {})
        self.path.write_text("{oops")
        self.assertEqual(vc.read_decided(self.plan, self.path), {})

    def test_other_plan_is_rejected(self):
        vc.write_decided(self.plan, {"p1": "checked"}, self.path)
        other = plan_of(*self.plan["postings"], generated_at=self.plan["generated_at"] + 0.001)
        self.assertEqual(vc.read_decided(other, self.path), {})

    def test_unknown_ids_reject_the_whole_file(self):
        vc.write_decided(self.plan, {"p1": "checked", "p9": "closed"}, self.path)
        self.assertEqual(vc.read_decided(self.plan, self.path), {})

    def test_wrong_types_are_rejected(self):
        stamp = self.plan["generated_at"]
        for data in [{"generated_at": stamp, "failed": {"p1": 1}},
                     {"generated_at": stamp, "failed": ["p1"]},
                     {"generated_at": str(stamp), "failed": {"p1": "checked"}},
                     {"generated_at": True, "failed": {}},
                     {"failed": {"p1": "checked"}},
                     {"generated_at": stamp, "failed": {}, "fp": 5},
                     {"generated_at": stamp, "failed": {}, "cacheable": "p1"},
                     {"generated_at": stamp, "failed": {}, "cacheable": [1]},
                     {"generated_at": stamp, "failed": {}, "cacheable": None},
                     ["p1"]]:
            with self.subTest(data=data):
                self.path.write_text(json.dumps(data))
                self.assertEqual(vc.read_decided(self.plan, self.path), {})
                self.assertEqual(vc.read_run(self.plan, self.path), self.EMPTY_RUN)

    def test_write_decided_writes_fp_and_cacheable(self):
        vc.write_decided(self.plan, {"p1": "closed"}, self.path, fp=FP, cacheable_ids=["p2"])
        self.assertEqual(json.loads(self.path.read_text()),
                         {"generated_at": self.plan["generated_at"], "fp": FP,
                          "failed": {"p1": "closed"}, "cacheable": ["p2"]})

    def test_write_decided_defaults(self):
        vc.write_decided(self.plan, {}, self.path)
        self.assertEqual(json.loads(self.path.read_text()),
                         {"generated_at": self.plan["generated_at"], "fp": None, "failed": {}, "cacheable": []})

    def test_read_run_round_trip(self):
        vc.write_decided(self.plan, {"p1": "checked"}, self.path, fp=FP, cacheable_ids=iter(["p2"]))
        self.assertEqual(vc.read_run(self.plan, self.path),
                         {"failed": {"p1": "checked"}, "fp": FP, "cacheable": ["p2"]})

    def test_read_run_missing_corrupt_or_other_plan_is_empty(self):
        self.assertEqual(vc.read_run(self.plan, self.path), self.EMPTY_RUN)
        self.path.write_text("{oops")
        self.assertEqual(vc.read_run(self.plan, self.path), self.EMPTY_RUN)
        vc.write_decided(self.plan, {"p1": "checked"}, self.path, fp=FP, cacheable_ids=["p2"])
        other = plan_of(*self.plan["postings"], generated_at=self.plan["generated_at"] + 0.001)
        self.assertEqual(vc.read_run(other, self.path), self.EMPTY_RUN)
        self.assertEqual(vc.read_run({"postings": self.plan["postings"]}, self.path), self.EMPTY_RUN)

    def test_read_run_unknown_failed_or_cacheable_id_rejects_the_whole_file(self):
        for failed, ids in [({"p9": "closed"}, ["p1"]), ({"p1": "closed"}, ["p2", "p9"]),
                            ({}, ["g1"])]:
            with self.subTest(failed=failed, ids=ids):
                vc.write_decided(self.plan, failed, self.path, fp=FP, cacheable_ids=ids)
                self.assertEqual(vc.read_run(self.plan, self.path), self.EMPTY_RUN)
                self.assertEqual(vc.read_decided(self.plan, self.path), {})

    def test_read_run_accepts_the_old_format(self):
        self.path.write_text(json.dumps({"generated_at": self.plan["generated_at"], "failed": {"p1": "closed"}}))
        self.assertEqual(vc.read_run(self.plan, self.path),
                         {"failed": {"p1": "closed"}, "fp": None, "cacheable": []})
        self.assertEqual(vc.read_decided(self.plan, self.path), {"p1": "closed"})

    def test_read_decided_is_read_runs_failed(self):
        vc.write_decided(self.plan, {"p2": "closed"}, self.path, fp=FP, cacheable_ids=["p1"])
        self.assertEqual(vc.read_decided(self.plan, self.path), {"p2": "closed"})


class ReviewScenarioTests(unittest.TestCase):
    def test_a_merged_key_failure_never_settles_another_plan(self):
        """Plan A's p1 (linkedin:111, merged glassdoor:222) fails; plan B's
        posting whose own key is glassdoor:222 is not settled by it."""
        plan_a = plan_of(posting("p1", "linkedin:111", merged=["glassdoor:222"]))
        cache = {"entries": {}}
        vc.record(cache, plan_a, ["p1"], "checked", FP, TODAY)
        plan_b = plan_of(posting("p1", "glassdoor:222"), posting("p2", "linkedin:111"))
        self.assertEqual(vc.failed_ids(plan_b, cache, FP, TODAY), {"p2": "checked"})


if __name__ == "__main__":
    unittest.main()
