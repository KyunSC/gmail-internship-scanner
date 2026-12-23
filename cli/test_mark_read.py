"""Checks for mark_read.py with the verdict cache: settled postings from
work_list.py count as failed, and only a real run under unchanged rules
remembers the --failed ids that work_list.py listed as cacheable (and forgets
the cacheable ones that no longer failed). No network or Gmail: the Gmail
calls are patched out.

    venv/bin/python -m unittest test_mark_read -v
"""

import contextlib
import importlib.util
import io
import json
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

_spec = importlib.util.spec_from_file_location(
    "mark_read", Path(__file__).parent / ".claude/skills/verify-postings/mark_read.py")
mr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mr)
vc = mr.verdict_cache

SENDER = "Glassdoor Jobs <noreply@glassdoor.com>"
OTHER_FP = "0" * 64
CHANGED_RULES = "profile.md or criteria.md changed since work_list.py ran"


def email(eid, check):
    return {"id": eid, "from": SENDER, "subject": f"Alert {eid}", "date": "2026-12-18",
            "check": check, "skipped": [], "all_skipped": not check, "hold": None}


class MainTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.plan = {
            "generated_at": time.time(),
            "postings": [
                {"id": "p1", "key": "glassdoor:1", "merged_keys": []},
                {"id": "p2", "key": "linkedin:2", "merged_keys": ["glassdoor:22"]},
                {"id": "p3", "key": "wellfound.com|software intern acme", "merged_keys": []},
            ],
            "emails": [email("e1", ["p1"]), email("e2", ["p2"]), email("e3", ["p3"])],
        }
        self.plan_path = self.dir / "plan.json"
        self.plan_path.write_text(json.dumps(self.plan))
        self.cache_path = self.dir / "cache.json"
        self.decided_path = self.dir / "decided.json"
        for name, path in [("CACHE_PATH", self.cache_path), ("DECIDED_PATH", self.decided_path),
                           ("PROFILE_PATH", self.dir / "profile.md"),
                           ("CRITERIA_PATH", self.dir / "criteria.md")]:
            p = patch.object(vc, name, path)
            p.start()
            self.addCleanup(p.stop)
        self.gmail = patch.object(mr, "get_gmail_service", return_value="service")
        self.mark = patch.object(mr, "mark_messages_read")
        self.gmail_mock = self.gmail.start()
        self.mark_mock = self.mark.start()
        self.addCleanup(self.gmail.stop)
        self.addCleanup(self.mark.stop)
        self.addCleanup(self._tmp.cleanup)

    def run_main(self, *args):
        out = io.StringIO()
        with patch("sys.argv", ["mark_read.py", "--plan", str(self.plan_path), *args]), \
                contextlib.redirect_stdout(out):
            mr.main()
        return out.getvalue()

    def marked(self):
        return [eid for call in self.mark_mock.call_args_list for eid in call.args[1]]

    def current_fp(self):
        return vc.fingerprint(vc.PROFILE_PATH, vc.CRITERIA_PATH)

    def decide(self, failed, cacheable=(), fp=None):
        """The decided file as work_list.py writes it, by default under the
        current rules."""
        vc.write_decided(self.plan, failed, self.decided_path,
                         fp=self.current_fp() if fp is None else fp, cacheable_ids=list(cacheable))

    def write_plan(self):
        self.plan_path.write_text(json.dumps(self.plan))

    def checked_entry(self):
        return {"verdict": "mismatch", "why": "checked", "date": date.today().isoformat(),
                "fp": self.current_fp()}

    def test_decided_ids_count_as_failed(self):
        self.decide({"p1": "closed"})
        out = self.run_main("--failed", "p2")
        self.assertEqual(sorted(self.marked()), ["e1", "e2"])
        self.assertIn("1 posting(s) settled by work_list.py (cached or closed): p1", out)

    def test_email_whose_only_posting_is_decided_is_marked(self):
        self.decide({"p1": "checked"})
        self.run_main()
        self.assertEqual(self.marked(), ["e1"])

    def test_decided_file_from_another_plan_is_ignored(self):
        vc.write_decided({**self.plan, "generated_at": self.plan["generated_at"] - 60},
                         {"p1": "closed"}, self.decided_path)
        out = self.run_main("--dry-run")
        self.assertNotIn("settled", out)
        self.assertIn("0 email(s) to mark read", out)

    def test_dry_run_writes_nothing(self):
        self.decide({"p1": "closed"}, cacheable=["p2"])
        out = self.run_main("--failed", "p2", "--dry-run")
        self.assertFalse(self.cache_path.exists())
        self.mark_mock.assert_not_called()
        self.assertIn("2 email(s) to mark read", out)

    def test_real_run_records_only_failed_args_under_their_own_key(self):
        self.decide({"p1": "closed"}, cacheable=["p2", "p3"])
        out = self.run_main("--failed", "p2", "p3")
        entries = vc.load(self.cache_path)["entries"]
        self.assertEqual(set(entries), {"linkedin:2"})
        self.assertTrue(all(e["why"] == "checked" for e in entries.values()))
        self.assertIn("Remembered 1 failed posting key(s) for later runs.", out)
        self.assertNotIn("forgot", out)

    def test_records_before_gmail(self):
        self.decide({}, cacheable=["p1"])
        self.mark_mock.side_effect = lambda *_: self.assertTrue(self.cache_path.exists())
        self.run_main("--failed", "p1")
        self.mark_mock.assert_called_once()

    def test_records_even_when_nothing_is_marked(self):
        self.plan["emails"] = [email("e1", ["p1", "p3"])]
        self.write_plan()
        self.decide({}, cacheable=["p1"])
        out = self.run_main("--failed", "p1")
        self.mark_mock.assert_not_called()
        self.assertIn("Gmail not changed.", out)
        self.assertEqual(set(vc.load(self.cache_path)["entries"]), {"glassdoor:1"})

    def test_no_cache_ignores_decided_and_records_nothing(self):
        self.decide({"p1": "closed"}, cacheable=["p2"])
        out = self.run_main("--failed", "p2", "--no-cache")
        self.assertEqual(self.marked(), ["e2"])
        self.assertNotIn("settled", out)
        self.assertFalse(self.cache_path.exists())

    def test_no_cache_leaves_an_existing_cache_untouched(self):
        vc.save({"entries": {"glassdoor:1": self.checked_entry()}}, self.cache_path)
        before = self.cache_path.read_bytes()
        self.decide({"p3": "checked"}, cacheable=["p1", "p2"])
        out = self.run_main("--failed", "p2", "--no-cache")
        self.assertEqual(self.cache_path.read_bytes(), before)
        self.assertEqual(self.marked(), ["e2"])
        self.assertNotIn("Remembered", out)

    def test_cache_write_failure_only_warns(self):
        self.decide({}, cacheable=["p1"])
        with patch.object(vc, "save", side_effect=PermissionError("denied")):
            out = self.run_main("--failed", "p1")
        self.assertIn("Warning: verdict cache not saved", out)
        self.assertEqual(self.marked(), ["e1"])

    def test_unknown_failed_id_is_refused_before_any_write(self):
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stdout(io.StringIO()):
            self.run_main("--failed", "p1", "p9")
        self.assertIn("not in the plan: p9", str(cm.exception.code))
        self.assertFalse(self.cache_path.exists())
        self.mark_mock.assert_not_called()


    def test_no_decided_file_remembers_nothing(self):
        out = self.run_main("--failed", "p1", "p2")
        self.assertEqual(sorted(self.marked()), ["e1", "e2"])
        self.assertFalse(self.cache_path.exists())
        self.assertNotIn("Remembered", out)
        self.assertNotIn(CHANGED_RULES, out)

    def test_old_format_decided_file_applies_closed_only_and_remembers_nothing(self):
        self.decided_path.write_text(json.dumps(
            {"generated_at": self.plan["generated_at"], "failed": {"p1": "checked", "p2": "closed"}}))
        out = self.run_main("--failed", "p3")
        self.assertEqual(sorted(self.marked()), ["e2", "e3"])
        self.assertIn(CHANGED_RULES, out)
        self.assertFalse(self.cache_path.exists())

    def test_changed_rules_with_nothing_decided_remember_nothing_without_a_note(self):
        self.decide({}, cacheable=["p1"], fp=OTHER_FP)
        out = self.run_main("--failed", "p1")
        self.assertEqual(self.marked(), ["e1"])
        self.assertFalse(self.cache_path.exists())
        self.assertNotIn(CHANGED_RULES, out)
        self.assertNotIn("Remembered", out)

    def test_forget_message_counts_the_dropped_entries(self):
        vc.save({"entries": {"glassdoor:1": self.checked_entry(), "linkedin:2": self.checked_entry()}},
                self.cache_path)
        self.decide({}, cacheable=["p1", "p2", "p3"])
        out = self.run_main("--failed", "p3")
        self.assertIn("Remembered 0 failed posting key(s) for later runs, forgot 2 that no longer failed.", out)
        self.assertEqual(vc.load(self.cache_path)["entries"], {})

    # The end-to-end cases from the review; each must now be impossible.

    def test_a_merged_key_failure_does_not_settle_another_plan(self):
        self.plan["postings"][0] = {"id": "p1", "key": "linkedin:111", "merged_keys": ["glassdoor:222"]}
        self.write_plan()
        self.decide({}, cacheable=["p1"])
        self.run_main("--failed", "p1")
        cache = vc.load(self.cache_path)
        self.assertEqual(set(cache["entries"]), {"linkedin:111"})
        plan_b = {"generated_at": self.plan["generated_at"],
                  "postings": [{"id": "p1", "key": "glassdoor:222", "merged_keys": []}], "emails": []}
        self.assertEqual(vc.failed_ids(plan_b, cache, self.current_fp()), {})

    def test_c_cacheable_posting_that_no_longer_fails_is_forgotten(self):
        self.plan["postings"][0] = {"id": "p1", "key": "linkedin:111", "merged_keys": []}
        self.write_plan()
        vc.save({"entries": {"linkedin:111": self.checked_entry()}}, self.cache_path)
        self.decide({}, cacheable=["p1"])
        out = self.run_main("--failed", "p2")
        self.assertNotIn("linkedin:111", vc.load(self.cache_path)["entries"])
        self.assertIn("forgot 1 that no longer failed.", out)
        self.assertEqual(self.marked(), ["e2"])

    def test_c_dry_run_does_not_forget(self):
        self.plan["postings"][0] = {"id": "p1", "key": "linkedin:111", "merged_keys": []}
        self.write_plan()
        vc.save({"entries": {"linkedin:111": self.checked_entry()}}, self.cache_path)
        before = self.cache_path.read_bytes()
        self.decide({}, cacheable=["p1"])
        self.run_main("--failed", "p2", "--dry-run")
        self.assertEqual(self.cache_path.read_bytes(), before)
        self.assertIn("linkedin:111", vc.load(self.cache_path)["entries"])
        self.mark_mock.assert_not_called()

    def test_d_changed_rules_drop_checked_decided_ids_and_leave_the_cache(self):
        vc.save({"entries": {"linkedin:2": self.checked_entry()}}, self.cache_path)
        before = self.cache_path.read_bytes()
        self.decide({"p1": "checked", "p2": "closed"}, cacheable=["p3"], fp=OTHER_FP)
        out = self.run_main("--failed", "p3")
        self.assertEqual(sorted(self.marked()), ["e2", "e3"])
        self.assertIn("keep  Alert e1\n        (posting(s) p1 not failed)", out)
        self.assertIn(CHANGED_RULES, out)
        self.assertIn("1 posting(s) settled by work_list.py (cached or closed): p2", out)
        self.assertEqual(self.cache_path.read_bytes(), before)
        self.assertNotIn("Remembered", out)

    def test_e_failed_id_not_cacheable_counts_as_failed_but_is_not_remembered(self):
        self.decide({}, cacheable=["p1"])
        self.run_main("--failed", "p1", "p2")
        self.assertEqual(sorted(self.marked()), ["e1", "e2"])
        self.assertEqual(set(vc.load(self.cache_path)["entries"]), {"glassdoor:1"})


if __name__ == "__main__":
    unittest.main()
