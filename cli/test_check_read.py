"""Checks for the Read hook (.claude/hooks/check_read.py): posting-reader may
read only cli/.prefetch/, and any read there, or of any path naming
".prefetch" in any letter case, sets the browsing lock.

    venv/bin/python -m unittest test_check_read -v
"""

import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_spec = importlib.util.spec_from_file_location(
    "check_read", Path(__file__).resolve().parent.parent / ".claude/hooks/check_read.py")
cr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cr)


class HookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(os.path.realpath(tmp.name))
        self.prefetch = self.project / "cli" / ".prefetch"
        self.prefetch.mkdir(parents=True)
        (self.prefetch / "p1.txt").write_text("x\n", encoding="utf-8")
        patcher = patch.object(cr, "PREFETCH", self.prefetch)
        patcher.start()
        self.addCleanup(patcher.stop)
        lock = patch.object(cr.browsing_lock, "lock_if_run_active")
        self.lock = lock.start()
        self.addCleanup(lock.stop)

    def run_hook(self, file_path=None, agent_type=None, raw=None):
        payload = {"session_id": "abcdef12-3456", "tool_input": {}}
        if file_path is not None:
            payload["tool_input"]["file_path"] = str(file_path)
        if agent_type is not None:
            payload["agent_type"] = agent_type
        stdin = io.StringIO(raw if raw is not None else json.dumps(payload))
        out = io.StringIO()
        with patch("sys.stdin", stdin), contextlib.redirect_stdout(out):
            cr.main()
        return json.loads(out.getvalue()) if out.getvalue() else None

    def assertDenied(self, result):
        self.assertIsNotNone(result)
        spec = result["hookSpecificOutput"]
        self.assertEqual(spec["hookEventName"], "PreToolUse")
        self.assertEqual(spec["permissionDecision"], "deny")
        self.assertEqual(spec["permissionDecisionReason"],
                         "posting-reader may read only cli/.prefetch/")

    def test_reader_inside_locks_and_gives_no_decision(self):
        self.assertIsNone(self.run_hook(self.prefetch / "p1.txt", "posting-reader"))
        self.lock.assert_called_once_with("abcdef12-3456")

    def test_reader_inside_missing_file_still_inside(self):
        self.assertIsNone(self.run_hook(self.prefetch / "nope.txt", "posting-reader"))
        self.lock.assert_called_once()

    def test_reader_outside_denied(self):
        self.assertDenied(self.run_hook(self.project / "cli" / "profile.md", "posting-reader"))
        self.lock.assert_not_called()

    def test_reader_dotdot_out_denied_and_locks(self):
        self.assertDenied(self.run_hook(
            f"{self.prefetch}/../profile.md", "posting-reader"))
        self.lock.assert_called_once_with("abcdef12-3456")

    def test_reader_sibling_with_same_prefix_denied_and_locks(self):
        evil = self.project / "cli" / ".prefetch-evil"
        evil.mkdir()
        (evil / "p1.txt").write_text("x\n", encoding="utf-8")
        self.assertDenied(self.run_hook(evil / "p1.txt", "posting-reader"))
        self.lock.assert_called_once_with("abcdef12-3456")

    def test_reader_symlink_out_of_prefetch_denied_and_locks(self):
        secret = self.project / "secret.txt"
        secret.write_text("s\n", encoding="utf-8")
        link = self.prefetch / "p2.txt"
        link.symlink_to(secret)
        self.assertDenied(self.run_hook(link, "posting-reader"))
        self.lock.assert_called_once_with("abcdef12-3456")

    def test_reader_case_variant_path_denied_and_locks(self):
        for path in (f"{self.project}/CLI/.PREFETCH/p1.txt", f"{self.project}/cli/.PreFetch/p1.txt"):
            with self.subTest(path=path):
                self.lock.reset_mock()
                self.assertDenied(self.run_hook(path, "posting-reader"))
                self.lock.assert_called_once_with("abcdef12-3456")

    def test_reader_relative_path_denied_and_locks(self):
        self.assertDenied(self.run_hook(".prefetch/p1.txt", "posting-reader"))
        self.lock.assert_called_once_with("abcdef12-3456")

    def test_reader_missing_or_empty_path_denied(self):
        self.assertDenied(self.run_hook(None, "posting-reader"))
        self.assertDenied(self.run_hook("", "posting-reader"))

    def test_main_session_outside_nothing(self):
        self.assertIsNone(self.run_hook(self.project / "cli" / "profile.md"))
        self.lock.assert_not_called()

    def test_main_session_inside_locks(self):
        self.assertIsNone(self.run_hook(self.prefetch / "p1.txt"))
        self.lock.assert_called_once_with("abcdef12-3456")

    def test_main_session_case_variant_or_relative_path_locks(self):
        for path in (f"{self.project}/CLI/.PREFETCH/p1.txt", ".prefetch/p1.txt", "cli/.PREFETCH/p1.txt"):
            with self.subTest(path=path):
                self.lock.reset_mock()
                self.assertIsNone(self.run_hook(path))
                self.lock.assert_called_once_with("abcdef12-3456")

    def test_other_agent_case_variant_path_locks_without_a_decision(self):
        self.assertIsNone(self.run_hook(f"{self.project}/CLI/.PREFETCH/p1.txt", "posting-checker-chrome"))
        self.lock.assert_called_once_with("abcdef12-3456")

    def test_other_agent_inside_locks(self):
        self.assertIsNone(self.run_hook(self.prefetch / "p1.txt", "posting-checker-chrome"))
        self.lock.assert_called_once_with("abcdef12-3456")

    def test_decide_locks_on_case_variant_for_reader_and_main_session(self):
        path = f"{self.project}/CLI/.PREFETCH/p1.txt"
        self.assertEqual(cr.decide(path, "s1", "posting-reader"),
                         ("deny", "posting-reader may read only cli/.prefetch/"))
        self.assertEqual(cr.decide(path, "s2", None), (None, ""))
        self.assertEqual([c.args for c in self.lock.call_args_list], [("s1",), ("s2",)])

    def test_path_without_prefetch_outside_never_locks(self):
        for path in (self.project / "cli" / "profile.md", "profile.md", self.project / "cli" / "prefetch.py"):
            for agent in (None, "posting-reader", "posting-checker-chrome"):
                with self.subTest(path=path, agent=agent):
                    self.run_hook(path, agent)
        self.lock.assert_not_called()

    def test_other_agent_outside_nothing(self):
        self.assertIsNone(self.run_hook(self.project / "cli" / "profile.md",
                                        "posting-checker-chrome"))
        self.lock.assert_not_called()

    def test_garbage_stdin_nothing(self):
        for raw in ("not json", "[1, 2]", '{"tool_input": "x"}', ""):
            with self.subTest(raw=raw):
                self.assertIsNone(self.run_hook(raw=raw))
        self.lock.assert_not_called()


class DefaultPathTests(unittest.TestCase):
    def test_prefetch_is_project_cli_prefetch(self):
        project = Path(__file__).resolve().parent.parent
        self.assertEqual(Path(os.path.realpath(cr.PREFETCH)),
                         Path(os.path.realpath(project / "cli" / ".prefetch")))


if __name__ == "__main__":
    unittest.main()
