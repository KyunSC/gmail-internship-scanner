"""Checks for the Gmail fetch path: list-then-fetch, the on-disk message
cache, where bodies are truncated, and how failures are reported. The service
is a mock; no network, Gmail or Ollama.

    venv/bin/python -m unittest test_gmail_fetch -v
"""

import base64
import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import compare
import gmail as gm
import plan_postings as pp
import rules
import scanner

_spec = importlib.util.spec_from_file_location(
    "mark_read", Path(__file__).parent / ".claude/skills/verify-postings/mark_read.py")
mark_read = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mark_read)

WELLFOUND = "Wellfound <team@hi.wellfound.com>"
CARD = ("Nimbus Labs / 11-50 Employees | In office, Montreal | 0 years of exp | "
        "Internship Actively Hiring Learn More")
DIGEST_HTML = (
    f'<html><body><a href="https://wellfound.com/jobs/1">Software Developer Intern</a> {CARD} '
    f'<a href="https://wellfound.com/jobs/2">Marketing Intern</a> {CARD} '
    '<a href="https://wellfound.com/unsubscribe">Unsubscribe</a></body></html>')


def b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode()


def message(msg_id, html=DIGEST_HTML, sender=WELLFOUND, subject="New jobs"):
    return {"id": msg_id, "payload": {
        "mimeType": "multipart/alternative",
        "headers": [{"name": "From", "value": sender}, {"name": "Subject", "value": subject},
                    {"name": "Date", "value": "Mon, 21 Sep 2026 10:00:00 +0000"}],
        "parts": [{"mimeType": "text/html", "body": {"data": b64(html)}}]}}


def gmail(pages_by_query, failing=()):
    """Mock service. pages_by_query maps a query substring to its list pages
    (each a list of ids); get() serves message(id) or raises for failing ids."""
    service = MagicMock()
    messages = service.users.return_value.messages.return_value

    def list_(userId, q, maxResults, pageToken=None):
        pages = next(p for key, p in pages_by_query.items() if key in q)
        i = int(pageToken or 0)
        resp = {"messages": [{"id": x} for x in pages[i][:maxResults]]}
        if i + 1 < len(pages):
            resp["nextPageToken"] = str(i + 1)
        call = MagicMock()
        call.execute.return_value = resp
        return call

    def get(userId, id, format):
        call = MagicMock()
        if id in failing:
            call.execute.side_effect = RuntimeError(f"quota exceeded for {id}")
        else:
            call.execute.return_value = message(id)
        return call

    messages.list.side_effect = list_
    messages.get.side_effect = get
    return service, messages


def downloaded(messages):
    return [c.kwargs["id"] for c in messages.get.call_args_list]


class FetchTestCase(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        quiet = contextlib.redirect_stdout(self.out)
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for module, name in ((scanner, "CACHE_PATH"), (scanner, "RESULTS_PATH"),
                             (gm, "MESSAGE_CACHE_PATH")):
            patcher = patch.object(module, name, self.tmp / f"{name}.json")
            patcher.start()
            self.addCleanup(patcher.stop)


class ListThenFetchTests(FetchTestCase):
    def test_pagination_follows_tokens_up_to_max_results(self):
        service, messages = gmail({"q": [["a", "b"], ["c", "d"], ["e"]]})
        self.assertEqual(gm.list_message_ids(service, "q"), ["a", "b", "c", "d", "e"])
        self.assertEqual([c.kwargs["pageToken"] for c in messages.list.call_args_list], [None, "1", "2"])
        messages.list.reset_mock()
        self.assertEqual(gm.list_message_ids(service, "q", 3), ["a", "b", "c"])
        self.assertEqual([c.kwargs["maxResults"] for c in messages.list.call_args_list], [3, 1])
        self.assertEqual([e["id"] for e in gm.search_emails(service, "q", 4)], ["a", "b", "c", "d"])

    def test_seen_ids_are_not_downloaded(self):
        service, messages = gmail({"q": [["a", "b", "c"]]})
        emails = gm.search_emails(service, "q", skip_ids={"b"})
        self.assertEqual([e["id"] for e in emails], ["a", "c"])
        self.assertEqual(emails.skipped_ids, ["b"])
        self.assertEqual(downloaded(messages), ["a", "c"])

    def test_id_in_two_queries_is_downloaded_once(self):
        service, messages = gmail({"(intern OR": [["a", "b"]], "subject:(": [["b", "c"]],
                                   "from:(recruiter": [["a", "c", "seen"]]})
        emails = gm.run_gmail_search(service, skip_ids={"seen"})
        self.assertEqual([e["id"] for e in emails], ["a", "b", "c"])
        self.assertEqual(downloaded(messages), ["a", "b", "c"])
        self.assertEqual(emails.skipped_ids, ["seen"])
        self.assertFalse(gm.MESSAGE_CACHE_PATH.exists())  # may be personal mail

    def test_scanner_main_skips_seen_unless_rescan(self):
        scanner.save_scan_cache([{"id": "a", "subject": "s", "from": "f", "date": "d"}], [])
        for argv, expected in ((["scanner.py", "--fast"], ["b"]),
                               (["scanner.py", "--fast", "--rescan"], ["a", "b"])):
            with self.subTest(argv=argv):
                service, messages = gmail({"after:": [["a", "b"]]})
                with patch("sys.argv", argv), patch.object(scanner, "get_gmail_service", return_value=service):
                    scanner.main()
                self.assertEqual(downloaded(messages), expected)
        self.assertIn("Skipping 1 email(s) already scanned (in cache); 1 new to analyze", self.out.getvalue())

    def test_compare_cleans_against_cache_when_nothing_is_new(self):
        scanner.save_scan_cache([{"id": "a", "subject": "s", "from": "f", "date": "d"}], [])
        service, messages = gmail({"after:": [["a"]]})
        with patch("sys.argv", ["compare.py"]), patch.object(compare, "get_gmail_service", return_value=service), \
             patch.object(compare, "clean_inbox", return_value=[]) as clean:
            compare.main()
        messages.get.assert_not_called()
        self.assertEqual(clean.call_args.kwargs["evaluated_ids"], {"a"})
        self.assertEqual(set(clean.call_args.kwargs["email_cache"]), {"a"})


class MessageCacheTests(FetchTestCase):
    def plan(self, service):
        return pp.build_plan([pp.plan_message(m) for m in pp.fetch_messages(service, 30, True)],
                             30, True, now=0)

    def test_cached_message_is_not_downloaded_again_and_plans_the_same(self):
        pages = {"after:": [["a", "b"]]}
        service, messages = gmail(pages)
        first = self.plan(service)
        self.assertEqual(downloaded(messages), ["a", "b"])
        self.assertEqual([(p["links"][0]["url"], p["emails"]) for p in first["postings"]],
                         [("https://wellfound.com/jobs/1", ["a", "b"])])
        self.assertEqual(first["emails"][0]["skipped"][0]["reason"], "not software/tech")

        messages.get.reset_mock()
        pages["after:"] = [["a", "b", "c"]]
        second = pp.fetch_messages(service, 30, True)
        self.assertEqual(downloaded(messages), ["c"])  # ids are still listed every run
        self.assertEqual(second.cached, 2)
        messages.get.reset_mock()
        pages["after:"] = [["a", "b"]]
        self.assertEqual(self.plan(service), first)
        messages.get.assert_not_called()

    def test_entry_holds_untruncated_body_and_links(self):
        html = DIGEST_HTML.replace("</body>", "filler " * 1500 + "</body>")
        service, messages = gmail({"q": [["a"]]})
        messages.get.side_effect = None
        messages.get.return_value.execute.return_value = message("a", html)
        gm.search_emails(service, "q", use_message_cache=True)
        entry = json.loads(gm.MESSAGE_CACHE_PATH.read_text())["a"]
        self.assertEqual(set(entry), {"from", "subject", "date", "body", "links", "stamp", "fetched_at"})
        self.assertGreater(len(entry["body"]), scanner.BODY_MAX_CHARS)
        self.assertEqual(entry["links"][0], ["Software Developer Intern", "https://wellfound.com/jobs/1"])
        self.assertEqual(entry["from"], WELLFOUND)

    def test_aggregator_fetch_uses_cache_and_skips(self):
        service, messages = gmail({"after:": [["a", "b"]]})
        emails = gm.fetch_aggregator_emails(service, 30, True, 500, skip_ids={"b"})
        self.assertEqual(downloaded(messages), ["a"])
        self.assertNotIn("links", emails[0])
        messages.get.reset_mock()
        again = gm.fetch_aggregator_emails(service)
        self.assertEqual(downloaded(messages), ["b"])
        self.assertEqual(again[0], emails[0])

    def test_entry_from_older_extraction_code_is_downloaded_again(self):
        service, messages = gmail({"q": [["a"]]})
        gm.search_emails(service, "q", use_message_cache=True)
        messages.get.reset_mock()
        with patch.object(gm, "_FOOTER_MARKERS", gm._FOOTER_MARKERS + ("New footer",)):
            gm.search_emails(service, "q", use_message_cache=True)
        self.assertEqual(downloaded(messages), ["a"])

    def test_old_entries_dropped_and_corrupt_file_tolerated(self):
        day = 86400
        entry = {"from": "f", "subject": "s", "date": "d", "body": "b", "links": []}
        gm.save_message_cache({"old": {**entry, "fetched_at": 0},
                                    "new": {**entry, "fetched_at": 50 * day},
                                    "undated": entry}, now=91 * day)
        self.assertEqual(set(gm.load_message_cache()), {"new"})
        self.assertEqual(list(self.tmp.glob("*.tmp")), [])
        for text in ("{not json", "[1, 2]"):
            gm.MESSAGE_CACHE_PATH.write_text(text)
            self.assertEqual(gm.load_message_cache(), {})
        gm.MESSAGE_CACHE_PATH.write_text(json.dumps({"a": {"body": 3}, "b": "x"}))
        service, messages = gmail({"q": [["a", "b"]]})
        gm.search_emails(service, "q", use_message_cache=True)
        self.assertEqual(downloaded(messages), ["a", "b"])

    def test_clear_cache_removes_message_cache(self):
        gm.save_message_cache({})
        scanner.save_scan_cache([], [])
        self.assertEqual(set(scanner.clear_scan_cache()),
                         {scanner.CACHE_PATH.name, gm.MESSAGE_CACHE_PATH.name})
        self.assertFalse(gm.MESSAGE_CACHE_PATH.exists())


class TruncationTests(FetchTestCase):
    def test_long_body_reaches_rules_whole_but_prompt_is_cut(self):
        tail = "Software Developer Intern Summer 2027 Nimbus Labs · Montreal, QC"
        html = f"<p>{'Chef Acme · Toronto, ON ' * 300}{tail}</p>"
        service, messages = gmail({"q": [["a"]]})
        messages.get.side_effect = None
        messages.get.return_value.execute.return_value = message(
            "a", html, sender="LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>")
        emails = gm.search_emails(service, "q")
        body = emails[0]["body"]
        self.assertGreater(body.index(tail), scanner.BODY_MAX_CHARS)
        self.assertEqual([e["id"] for e in compare.rule_based_filter(emails)[0]], ["a"])
        cut = dict(emails[0], body=body[:scanner.BODY_MAX_CHARS])
        self.assertEqual(compare.rule_based_filter([cut])[0], [])

        reply = MagicMock()
        reply.json.return_value = {"response": '{"results": []}'}
        with patch.object(scanner.requests, "post", return_value=reply) as post:
            scanner._analyze_batch(emails, 1)
        prompt = post.call_args.kwargs["json"]["prompt"]
        self.assertIn(" …[truncated]\n", prompt)
        self.assertNotIn(tail, prompt)
        self.assertIn(body[:scanner.BODY_MAX_CHARS], prompt)
        self.assertNotIn(body[:scanner.BODY_MAX_CHARS + 1], prompt)


class FailureTests(FetchTestCase):
    def test_failed_download_is_reported_and_the_rest_returned(self):
        service, messages = gmail({"q": [["a", "bad", "c", "worse"]]}, failing={"bad", "worse"})
        emails = gm.search_emails(service, "q", use_message_cache=True)
        self.assertEqual([e["id"] for e in emails], ["a", "c"])
        self.assertEqual(emails.failed_ids, ["bad", "worse"])
        self.assertIsNone(emails.list_error)
        self.assertIn("[!] 2 of 4 message(s) failed to download", self.out.getvalue())
        self.assertIn("quota exceeded for bad", self.out.getvalue())
        self.assertEqual(set(gm.load_message_cache()), {"a", "c"})

    def test_failed_search_is_not_an_empty_result(self):
        service = MagicMock()
        service.users.return_value.messages.return_value.list.return_value.execute.side_effect = RuntimeError("rate limit")
        emails = gm.search_emails(service, "q")
        self.assertEqual(emails, [])
        self.assertIn("rate limit", str(emails.list_error))
        self.assertIn("rate limit", str(gm.run_gmail_search(service).list_error))
        self.assertIsNone(gm.search_emails(gmail({"q": [[]]})[0], "q").list_error)
        with self.assertRaises(RuntimeError):
            pp.fetch_messages(service, 30, True)
        for module, argv in ((scanner, ["scanner.py", "--fast"]), (compare, ["compare.py"]),
                             (pp, ["plan_postings.py", "-o", str(self.tmp / "plan.json")])):
            with self.subTest(module=module.__name__), patch("sys.argv", argv), \
                 patch.object(module, "get_gmail_service", return_value=service), \
                 self.assertRaises(SystemExit) as exit_:
                module.main()
            self.assertNotIn(exit_.exception.code, (0, None))
        self.assertNotIn("No emails", self.out.getvalue())
        self.assertFalse((self.tmp / "plan.json").exists())


class SharedHelperTests(FetchTestCase):
    def test_mark_messages_read_batches_by_1000(self):
        service = MagicMock()
        batch = service.users.return_value.messages.return_value.batchModify
        gm.mark_messages_read(service, [str(i) for i in range(1001)])
        self.assertEqual([len(c.kwargs["body"]["ids"]) for c in batch.call_args_list], [1000, 1])
        self.assertEqual(batch.call_args.kwargs["body"]["removeLabelIds"], ["UNREAD"])
        self.assertIs(mark_read.mark_messages_read, gm.mark_messages_read)

    def test_subject_hold_is_one_definition(self):
        self.assertIs(pp.subject_hold, rules.subject_hold)
        self.assertTrue(rules.subject_hold("Software Developer Intern Summer 2027 at Tower"))
        self.assertFalse(rules.subject_hold("Marketing Intern Summer 2027"))
        self.assertFalse(rules.subject_hold("Software Developer Intern"))

    def test_seen_ids_exclude_failures(self):
        cache = {"emails": [{"id": "a"}, {"id": "b"}, {}], "failed_ids": ["b"]}
        self.assertEqual(scanner.seen_email_ids(cache), {"a"})
        self.assertEqual(scanner.seen_email_ids(None), set())
        self.assertEqual(scanner.cached_emails_by_id(cache), {"a": {"id": "a"}, "b": {"id": "b"}})


if __name__ == "__main__":
    unittest.main()
