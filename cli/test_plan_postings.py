"""Checks for plan_postings (per-posting skip/check, link matching, the plan)
and the verify-postings mark_read selection. No network or Gmail.

    venv/bin/python -m unittest test_plan_postings -v
"""

import importlib.util
import time
import unittest
from pathlib import Path

import plan_postings as pp
import digests

_spec = importlib.util.spec_from_file_location(
    "mark_read", Path(__file__).parent / ".claude/skills/verify-postings/mark_read.py")
mark_read = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mark_read)

WELLFOUND = "Wellfound <team@hi.wellfound.com>"
GLASSDOOR = "Glassdoor Jobs <noreply@glassdoor.com>"
LINKEDIN = "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>"
INTERNINSIDER = "Intern Insider <alerts@interninsider.me>"


def wf_card(title, city="Montreal"):
    return (f"{title} Nimbus Labs / 11-50 Employees | In office, {city} | "
            f"0 years of exp | Internship Actively Hiring Learn More")


def gd_link(text, jl):
    return (text, f"https://www.glassdoor.ca/partner/jobListing.htm?jobListingId={jl}&utm_source=x")


class SkipReasonTests(unittest.TestCase):
    def test_reasons_in_order(self):
        cases = [
            ("Software Developer Nimbus Montreal", "not an internship"),
            ("Marketing Intern Nimbus Montreal", "not software/tech"),
            ("Software Developer Intern Nimbus Seattle, WA", "not in Canada"),
            ("Software QA Engineer Intern Nimbus Montreal", "QA/testing role"),
            ("Software Developer Intern (Winter 2027) Nimbus Montreal", "Winter/Fall term"),
            ("Software Developer Intern Nimbus Montreal", None),
            ("Software Developer Intern (Summer 2027) Nimbus Montreal", None),
        ]
        for chunk, reason in cases:
            with self.subTest(chunk=chunk):
                self.assertEqual(pp.skip_reason(chunk), reason)

    def test_non_aggregator_skips_location(self):
        self.assertIsNone(pp.skip_reason("Software Developer Intern Nimbus Seattle", aggregator=False))


class JobLinkTests(unittest.TestCase):
    def test_chrome_dropped_titles_kept(self):
        raw = [("Unsubscribe", "https://x.example/u"), ("Manage alerts", "https://x.example/m"),
               ("Help Desk Intern", "https://x.example/j1"), ("Help", "https://x.example/h"),
               ("Your job alert for Engineer Intern", "https://x.example/a")]
        self.assertEqual(pp.job_links(raw, WELLFOUND), [("Help Desk Intern", "https://x.example/j1")])

    def test_linkedin_only_job_pages_without_tracking(self):
        raw = [("Software Developer Intern", "https://www.linkedin.com/comm/jobs/view/123?trk=x"),
               ("Jobs for you", "https://www.linkedin.com/comm/jobs/search?x=1"),
               ("Messaging", "https://www.linkedin.com/comm/messaging/")]
        self.assertEqual(pp.job_links(raw, LINKEDIN),
                         [("Software Developer Intern", "https://www.linkedin.com/jobs/view/123/")])

    def test_glassdoor_only_listing_links(self):
        raw = [gd_link("Acme 4.1 ★ Software Intern Montreal", 1),
               ("Interview question of the week", "https://www.glassdoor.ca/Interview/q.htm")]
        self.assertEqual([t for t, _ in pp.job_links(raw, GLASSDOOR)], ["Acme 4.1 ★ Software Intern Montreal"])


class AssignLinkTests(unittest.TestCase):
    def test_containment_prefix_and_star(self):
        chunks = ["Software Developer Intern Acme · Montreal, QC",
                  "Safety Methodologies Intern/Co-op Waabi Toronto, Ontario, Canada",
                  "Backend Developer Intern Montreal 3d Beta 4.0"]
        links = [("Software Developer Intern", "u1"),
                 ("Safety Methodologies Intern/Co-op Waabi Toronto, Ontario, Canada just now", "u2"),
                 ("Acme 4.1 ★ Backend Developer Intern Montreal", "u3")]
        got = pp.assign_links(chunks, links)
        self.assertEqual({i: [u for _, u in v] for i, v in got.items()},
                         {0: ["u1"], 1: ["u2"], 2: ["u3"]})

    def test_repeated_title_goes_to_next_posting_in_order(self):
        chunks = ["Machine Learning Intern Acme · Montreal", "Machine Learning Intern Beta · Toronto"]
        links = [("Machine Learning Intern", "a"), ("Machine Learning Intern", "b")]
        got = pp.assign_links(chunks, links)
        self.assertEqual({i: [u for _, u in v] for i, v in got.items()}, {0: ["a"], 1: ["b"]})

    def test_short_cta_links_are_ignored(self):
        self.assertEqual(pp.assign_links(["Software Intern Montreal"], [("Learn More", "x")]), {})


class PlanEmailTests(unittest.TestCase):
    def test_wellfound_digest(self):
        body = " ".join([wf_card("Software Engineer Intern"),
                         wf_card("Software Engineer Intern (Winter 2027)"),
                         wf_card("Software Engineer Intern", city="Seattle")])
        links = [("Software Engineer Intern", "https://wellfound.com/jobs/1"),
                 ("Learn More", "https://wellfound.com/jobs/1"),
                 ("Software Engineer Intern (Winter 2027)", "https://wellfound.com/jobs/2")]
        e = pp.plan_email("m1", WELLFOUND, "New jobs", "d", body, links)
        self.assertEqual([p["skip"] for p in e["postings"]], [None, "Winter/Fall term", "not in Canada"])
        self.assertEqual(e["postings"][0]["links"][0]["url"], "https://wellfound.com/jobs/1")

    def test_glassdoor_links_are_the_postings(self):
        # The second card has no rating, so a ★ split would merge it into the first.
        body = ("Acme 4.1 ★ Senior Developer Montreal $90K 1d Beta Stage developer intern Montreal 3d")
        links = [gd_link("Acme 4.1 ★ Senior Developer Montreal $90K 1d", 11),
                 gd_link("Beta Stage developer intern Montreal 3d", 22)]
        e = pp.plan_email("m1", GLASSDOOR, "Jobs for you", "d", body, links)
        self.assertEqual([(p["skip"], p["key"]) for p in e["postings"]],
                         [("not an internship", "glassdoor:11"), (None, "glassdoor:22")])

    def test_title_link_overrides_borrowed_intern_keyword(self):
        chunk = "Summer Intern Manage alerts C-GE-900 Développeur Unreal Acme · Montreal, QC"
        e = pp.plan_email("m1", "x <jobs@example.com>", "s", "d", chunk,
                          [("C-GE-900 Développeur Unreal", "https://example.com/j/1")])
        self.assertEqual(e["postings"][0]["skip"], "not an internship (title)")

    def test_account_nudges_are_skipped(self):
        e = pp.plan_email("m1", "Indeed <no-reply@indeed.com>", "Confirm your interest", "d",
                          "Software Developer Intern Montreal", [])
        self.assertEqual(e["postings"][0]["skip"], "not a job posting (account nudge)")


def planned(msg_id, subject, postings):
    return {"id": msg_id, "from": WELLFOUND, "subject": subject, "date": "d",
            "postings": [{"text": t, "skip": s, "links": [], "key": k} for t, s, k in postings]}


class BuildPlanTests(unittest.TestCase):
    def setUp(self):
        self.plan = pp.build_plan([
            planned("a", "New jobs", [("A", None, "k1"), ("B", "not in Canada", "k2")]),
            planned("b", "New jobs", [("A again", None, "k1"), ("C", None, "k3")]),
            planned("c", "New jobs", [("D", "Winter/Fall term", "k4")]),
            planned("d", "Software Developer Intern (Summer 2027)", [("E", "not in Canada", "k5")]),
        ], days=30, unread_only=True)

    def test_postings_deduped_across_emails(self):
        self.assertEqual([(p["id"], p["emails"]) for p in self.plan["postings"]],
                         [("p1", ["a", "b"]), ("p2", ["b"])])
        self.assertEqual({e["id"]: e["check"] for e in self.plan["emails"]},
                         {"a": ["p1"], "b": ["p1", "p2"], "c": [], "d": []})

    def test_all_skipped_and_subject_hold(self):
        by_id = {e["id"]: e for e in self.plan["emails"]}
        self.assertTrue(by_id["c"]["all_skipped"] and not by_id["c"]["hold"])
        self.assertTrue(by_id["d"]["hold"])

    def test_mark_read_selection(self):
        to_mark, kept = mark_read.emails_to_mark(self.plan, set())
        self.assertEqual([e["id"] for e in to_mark], ["c"])
        to_mark, kept = mark_read.emails_to_mark(self.plan, {"p1"})
        self.assertEqual([e["id"] for e in to_mark], ["a", "c"])
        to_mark, kept = mark_read.emails_to_mark(self.plan, {"p1", "p2"})
        self.assertEqual([e["id"] for e in to_mark], ["a", "b", "c"])
        self.assertEqual([e["id"] for e, _ in kept], ["d"])

    def test_mark_read_refuses_unknown_ids_and_other_senders(self):
        with self.assertRaises(ValueError):
            mark_read.emails_to_mark(self.plan, {"p99"})
        self.plan["emails"][2]["from"] = "Friend <friend@example.com>"
        to_mark, _ = mark_read.emails_to_mark(self.plan, set())
        self.assertEqual(to_mark, [])

    def test_plan_is_timestamped(self):
        self.assertLessEqual(abs(self.plan["generated_at"] - time.time()), 5)


class IdentityHelperTests(unittest.TestCase):
    def test_name_folds_spelling_and_the_target_term_only(self):
        self.assertEqual(digests.posting_name("Software Engineering Intern (Summer 2027) Acme Inc"),
                         digests.posting_name("Software Engineer Intern Acme"))
        self.assertIn("spring 2027", digests.posting_name("Intern (Spring 2027) Acme"))

    def test_words_between_season_and_year_are_not_erased(self):
        self.assertNotEqual(digests.posting_name("Summer Data Intern 2027 Acme"),
                            digests.posting_name("Summer Software Intern 2027 Acme"))

    def test_city_drops_mode_and_province(self):
        self.assertEqual(digests.location_city("Montréal, QC (Hybrid) Actively recruiting"), "montreal")
        self.assertEqual(digests.location_city("Toronto, ON, Canada"), "toronto")
        self.assertEqual(digests.location_city("Canada (Remote)"), "canada")

    def test_missing_part_has_no_identity(self):
        self.assertIsNone(digests.posting_identity("", "Toronto"))
        self.assertIsNone(digests.posting_identity("Intern Acme", ""))


class CardIdentityTests(unittest.TestCase):
    def test_linkedin(self):
        self.assertEqual(
            pp.card_identity(LINKEDIN, "Software Developer Intern Nuovo Artistic Photography · "
                                       "Montreal, QC (On-site) Easy Apply Fast growing", []),
            "software developer intern nuovo artistic photography|montreal")

    def test_linkedin_link_title_trims_a_neighbours_text(self):
        chunk = "Engineer Intern Embedded Software Intern Dana Incorporated · Boucherville, QC Actively recruiting"
        self.assertEqual(pp.card_identity(LINKEDIN, chunk, [("Embedded Software Intern", "u")]),
                         "embedded software intern dana incorporated|boucherville")

    def test_linkedin_link_running_past_the_title(self):
        chunk = "Software Developer Intern Exegy · Montreal, QC (Hybrid)"
        self.assertEqual(pp.card_identity(LINKEDIN, chunk, [(chunk, "u")]),
                         "software developer intern exegy|montreal")

    def test_linkedin_without_separator_is_unknown(self):
        self.assertIsNone(pp.card_identity(LINKEDIN, "AI/ML Research Intern: Our formula for success", []))

    def test_glassdoor_drops_salary_and_age(self):
        want = "stagiaire en programmation ui ui programming intern krafton montreal studio|montreal"
        for tail in ("$43K - $97K (Glassdoor Est.) 6d", "$43K - $97K ( Glassdoor Est. ) Just posted",
                     "Easy Apply 3d", "24h"):
            with self.subTest(tail=tail):
                self.assertEqual(pp.card_identity(
                    GLASSDOOR, "KRAFTON Montréal Studio 3.4 ★ Stagiaire en programmation UI / "
                               f"UI programming intern Montreal {tail}", []), want)

    def test_glassdoor_unknown_shapes(self):
        cases = ["Beta Stage developer intern Montreal 3d",            # no rating
                 "Acme 4.1 ★ Software Engineer Intern Remote 3d",      # no location
                 "Acme 4.1 ★ Montreal Software Intern 3d",             # location first
                 "Acme 4.1 ★ Software Developer Montreal Intern 3d"]   # cut before "Intern"
        for chunk in cases:
            with self.subTest(chunk=chunk):
                self.assertIsNone(pp.card_identity(GLASSDOOR, chunk, []))

    def test_wellfound(self):
        self.assertEqual(pp.card_identity(WELLFOUND, wf_card("Software Engineer Intern"), []),
                         "software engineer intern nimbus labs|montreal")

    def test_wellfound_keeps_the_city_when_a_province_follows(self):
        self.assertEqual(pp.card_identity(WELLFOUND, wf_card("Software Engineer Intern", city="Toronto, ON"), []),
                         "software engineer intern nimbus labs|toronto")

    def test_wellfound_link_title_trims_the_greeting(self):
        chunk = "Hi Sunny! Closed to Offers " + wf_card("Software Engineer Intern")
        self.assertEqual(pp.card_identity(WELLFOUND, chunk, [("Software Engineer Intern", "u")]),
                         "software engineer intern nimbus labs|montreal")

    def test_wellfound_other_mail_is_unknown(self):
        self.assertIsNone(pp.card_identity(WELLFOUND, "Your application to Nimbus was viewed", []))

    def test_interninsider(self):
        chunk = "Software Engineering Intern Trimble Inc. Toronto, Ontario, Canada ·"
        self.assertEqual(pp.card_identity(INTERNINSIDER, chunk, [("Software Engineering Intern", "u")]),
                         "software engineer intern trimble|toronto")

    def test_interninsider_link_wrapping_the_card(self):
        # The usual shape: the link holds the whole card, often plus its age.
        chunk = "Software Developer Intern SOTI Toronto, Ontario, Canada Enhance programming skills"
        for links in ([(chunk, "u")], [(f"{chunk} just now", "u")], []):
            self.assertEqual(pp.card_identity(INTERNINSIDER, chunk, links),
                             "software developer intern soti|toronto")
        chunk = "Intern Waabi Toronto, Ontario, Canada • Pittsburgh, Pennsylvania, United States Python"
        self.assertEqual(pp.card_identity(INTERNINSIDER, chunk, [(chunk, "u")]), "intern waabi|toronto")

    def test_interninsider_unknown_shapes(self):
        self.assertIsNone(pp.card_identity(INTERNINSIDER, "Software Engineering Intern Trimble Inc. ·",
                                           [("Software Engineering Intern", "u")]))
        # A city in the title must not stand in for the location: these two
        # would otherwise both read "software intern|montreal".
        for card in ("Software Intern Montreal, Backend Acme Toronto, Ontario, Canada",
                     "Software Intern Montreal, Frontend Beta Toronto, Ontario, Canada"):
            self.assertIsNone(pp.card_identity(INTERNINSIDER, card, [(card, "u")]))
        # An unknown city can't be told from the company.
        card = "Content Designer Intern IBM Markham, Ontario, Canada Write documentation"
        self.assertIsNone(pp.card_identity(INTERNINSIDER, card, [(card, "u")]))

    def test_other_senders_are_unknown(self):
        chunk = "Software Developer Intern Acme · Montreal, QC"
        for sender in ("Jobright <jobs@jobright.ai>", "Indeed <donotreply@match.indeed.com>",
                       "Friend <friend@example.com>"):
            with self.subTest(sender=sender):
                self.assertIsNone(pp.card_identity(sender, chunk, []))


def carded(msg_id, sender, chunk, links=()):
    """A one-posting email whose key and identity come from the real functions."""
    identity = pp.card_identity(sender, chunk, list(links))
    return {"id": msg_id, "from": sender, "subject": "New jobs", "date": "d",
            "postings": [{"text": chunk, "skip": None, "identity": identity,
                          "links": [{"text": t, "url": u} for t, u in links],
                          "key": pp.posting_key(sender, chunk, list(links), identity)}]}


def li_card(job_id, company="Trimble Inc.", title="Software Engineering Intern"):
    return (f"{title} {company} · Toronto, ON (Hybrid)",
            [(title, f"https://www.linkedin.com/jobs/view/{job_id}/")])


def ii_card(company="Trimble Inc.", title="Software Engineering Intern"):
    return (f"{title} {company} Toronto, Ontario, Canada ·",
            [(title, "https://u54760918.ct.sendgrid.net/ls/click?upn=x")])


class PostingKeyTests(unittest.TestCase):
    def test_job_ids_win(self):
        chunk, links = li_card(123)
        self.assertEqual(pp.posting_key(LINKEDIN, chunk, links), "linkedin:123")

    def test_interninsider_jobs_sharing_a_title_stay_separate(self):
        a, b = carded("a", INTERNINSIDER, *ii_card("Trimble Inc.")), carded("b", INTERNINSIDER, *ii_card("Waabi"))
        plan = pp.build_plan([a, b], days=30, unread_only=True)
        self.assertEqual(len(plan["postings"]), 2)

    def test_interninsider_job_repeated_across_digests_is_one(self):
        plan = pp.build_plan([carded("a", INTERNINSIDER, *ii_card()), carded("b", INTERNINSIDER, *ii_card())],
                             days=30, unread_only=True)
        self.assertEqual([p["emails"] for p in plan["postings"]], [["a", "b"]])

    def test_without_identity_the_whole_card_keeps_jobs_apart(self):
        title = [("Software Developer Intern", "https://jobright.ai/x")]
        keys = {pp.posting_key("Jobright <jobs@jobright.ai>", f"Software Developer Intern {co} Montreal", title)
                for co in ("Acme", "Beta")}
        self.assertEqual(len(keys), 2)

    def test_same_job_in_two_cities_stays_separate(self):
        body = " ".join([wf_card("Software Engineer Intern"), wf_card("Software Engineer Intern", city="Toronto")])
        e = pp.plan_email("m1", WELLFOUND, "New jobs", "d", body, [])
        plan = pp.build_plan([e], days=30, unread_only=True)
        self.assertEqual(len(plan["postings"]), 2)


def ii_tracked(job_id, query="terms=Summer%2B2027%26locations=Canada%26"):
    """An Intern Insider link as sent since Dec 2026, wrapped by Amazon SES."""
    return ("https://9g338bqx.r.ca-central-1.awstrack.me/L0/https:%2F%2Fapp.interninsider.me%2F%3F"
            f"{query}jobId={job_id}%26src=alert_email/1/010d01a2-000000/Xv8_yl=258")


class InternInsiderLinkTests(unittest.TestCase):
    BODY = ("2 newest internships The newest internships posted. 2 newest internships Hey Sunny, "
            "Here are the newest internships posted. Co-op, Robotics Research Rockwell Automation "
            "Waterloo, Ontario, Canada · 8h ago Co-op, Robotics Research Rockwell Automation "
            "Waterloo, Ontario, Canada · 8h ago View 8 more matches → Edit this alert Intern Insider "
            "Technologies Inc. Suite 170 - 422 Richards St., Vancouver, BC")
    LINKS = [("Co-op, Robotics Research", ii_tracked("aaa-1")),
             ("Co-op, Robotics Research", ii_tracked("bbb-2")),
             ("View 8 more matches →", ii_tracked("x").replace("jobId=x%26", "")),
             ("Edit this alert", ii_tracked("x").replace("jobId=x", "editAlert=1"))]

    def test_tracking_is_unwrapped_to_the_job(self):
        self.assertEqual(pp.job_links(self.LINKS, INTERNINSIDER),
                         [("Co-op, Robotics Research", "https://app.interninsider.me/?jobId=aaa-1"),
                          ("Co-op, Robotics Research", "https://app.interninsider.me/?jobId=bbb-2")])

    def test_other_links_still_show_their_real_host(self):
        sendgrid = "https://u5.ct.sendgrid.net/ls/click?upn=x"
        self.assertEqual(pp.job_links([("Backend Intern", sendgrid),
                                       ("Frontend Intern", ii_tracked("x").replace("jobId=x%26", ""))],
                                      INTERNINSIDER),
                         [("Backend Intern", sendgrid),
                          ("Frontend Intern", "https://app.interninsider.me/"
                                              "?terms=Summer+2027&locations=Canada&src=alert_email")])
        # Only Intern Insider's links are unwrapped.
        self.assertEqual(pp.job_links([("Backend Intern", ii_tracked("a"))], "Friend <f@example.com>"),
                         [("Backend Intern", ii_tracked("a"))])

    def test_one_title_posted_twice_is_two_postings(self):
        e = pp.plan_email("m1", INTERNINSIDER, "2 newest internships", "d", self.BODY, self.LINKS)
        plan = pp.build_plan([e], days=30, unread_only=True)
        self.assertEqual([p["key"] for p in plan["postings"]], ["interninsider:aaa-1", "interninsider:bbb-2"])
        self.assertEqual([pp._link_rank(p) for p in plan["postings"]], [2, 2])

    def test_linkedin_copy_is_the_one_checked(self):
        chunk, links = li_card(123)
        card = ("Software Engineering Intern Trimble Inc. Toronto, Ontario, Canada • Ottawa, Ontario, Canada")
        ours = pp.job_links([("Software Engineering Intern", ii_tracked("aaa-1"))], INTERNINSIDER)
        plan = pp.build_plan([carded("a", INTERNINSIDER, card, ours), carded("b", LINKEDIN, chunk, links)],
                             days=30, unread_only=True)
        self.assertEqual([(p["key"], p["merged_keys"], p["emails"]) for p in plan["postings"]],
                         [("linkedin:123", ["interninsider:aaa-1"], ["a", "b"])])


class MergeAcrossSendersTests(unittest.TestCase):
    def build(self, *emails):
        return pp.build_plan(list(emails), days=30, unread_only=True)

    def test_linkedin_beats_interninsider(self):
        chunk, links = li_card(123)
        plan = self.build(carded("a", INTERNINSIDER, *ii_card()), carded("b", LINKEDIN, chunk, links))
        self.assertEqual(len(plan["postings"]), 1)
        p = plan["postings"][0]
        self.assertEqual((p["id"], p["key"], p["emails"]), ("p1", "linkedin:123", ["a", "b"]))
        self.assertEqual(p["links"][0]["url"], "https://www.linkedin.com/jobs/view/123/")
        self.assertEqual(p["identity"], "software engineer intern trimble|toronto")
        self.assertEqual(len(p["merged_keys"]), 1)
        self.assertTrue(p["merged_keys"][0].startswith("interninsider.me|"))
        self.assertEqual([e["check"] for e in plan["emails"]], [["p1"], ["p1"]])

    def test_link_ranking(self):
        board = {"key": "glassdoor:1", "links": [{"text": "t", "url": "https://www.glassdoor.ca/j"}]}
        wall = {"key": "interninsider.me|x", "links": [{"text": "t", "url": "https://u5.ct.sendgrid.net/ls"}]}
        self.assertEqual([pp._link_rank(e) for e in ({"key": "linkedin:1", "links": []}, board, wall,
                                                     {"key": "linkedin.com|x", "links": []})], [0, 1, 2, 3])

    def test_ties_go_to_the_first_seen(self):
        a = carded("a", INTERNINSIDER, *ii_card())
        b = carded("b", WELLFOUND, wf_card("Software Engineering Intern", city="Toronto").replace(
            "Nimbus Labs", "Trimble"), [("Software Engineering Intern", "https://u5.ct.sendgrid.net/ls")])
        plan = self.build(a, b)
        self.assertEqual(len(plan["postings"]), 1)
        self.assertTrue(plan["postings"][0]["key"].startswith("interninsider.me|"))

    def test_linkless_card_folds_into_the_one_with_a_job_id(self):
        # p15 into p4 of a real plan: the same card, one copy without its link.
        title = "Software Developer Intern"
        card = f"{title} Nuovo Artistic Photography · Montreal, QC (On-site)"
        plan = self.build(carded("a", LINKEDIN, card),
                          carded("b", LINKEDIN, f"{card} Easy Apply Fast growing",
                                 [(title, "https://www.linkedin.com/jobs/view/4481275256/")]))
        self.assertEqual([(p["key"], p["emails"]) for p in plan["postings"]],
                         [("linkedin:4481275256", ["a", "b"])])

    def test_two_ids_from_one_board_leave_the_whole_group_alone(self):
        plan = self.build(carded("a", LINKEDIN, *li_card(1)), carded("b", LINKEDIN, *li_card(2)),
                          carded("c", INTERNINSIDER, *ii_card()))
        self.assertEqual([p["id"] for p in plan["postings"]], ["p1", "p2", "p3"])
        self.assertEqual([p["merged_keys"] for p in plan["postings"]], [[], [], []])
        self.assertEqual([e["check"] for e in plan["emails"]], [["p1"], ["p2"], ["p3"]])

    def test_one_id_each_from_two_boards_is_not_a_conflict(self):
        gd = carded("b", GLASSDOOR, "Trimble Inc. 4.1 ★ Software Engineering Intern Toronto, ON $40K 3d",
                    [gd_link("Trimble Inc. 4.1 ★ Software Engineering Intern Toronto, ON $40K 3d", 9)])
        plan = self.build(carded("a", LINKEDIN, *li_card(1)), gd)
        self.assertEqual([(p["key"], p["merged_keys"]) for p in plan["postings"]],
                         [("linkedin:1", ["glassdoor:9"])])

    def test_no_identity_never_merges(self):
        plan = self.build(planned("a", "New jobs", [("A", None, "k1")]), planned("b", "New jobs", [("B", None, "k2")]))
        self.assertEqual(len(plan["postings"]), 2)

    def test_ids_stay_unbroken_after_a_merge(self):
        plan = self.build(carded("a", INTERNINSIDER, *ii_card()), carded("b", LINKEDIN, *li_card(1)),
                          carded("c", LINKEDIN, *li_card(2, company="Waabi")))
        self.assertEqual([p["id"] for p in plan["postings"]], ["p1", "p2"])

    def test_email_listing_both_copies_checks_one_id(self):
        chunk, links = li_card(1)
        email = carded("a", LINKEDIN, chunk, links)
        email["postings"] += carded("a", INTERNINSIDER, *ii_card())["postings"]
        plan = self.build(email)
        self.assertEqual(plan["emails"][0]["check"], ["p1"])
        self.assertEqual(plan["postings"][0]["emails"], ["a"])

    def test_failing_the_merged_posting_marks_every_copys_email_read(self):
        plan = self.build(carded("a", INTERNINSIDER, *ii_card()), carded("b", LINKEDIN, *li_card(1)),
                          carded("c", LINKEDIN, *li_card(2, company="Waabi")))
        self.assertEqual([e["id"] for e in mark_read.emails_to_mark(plan, set())[0]], [])
        to_mark, kept = mark_read.emails_to_mark(plan, {"p1"})
        self.assertEqual([e["id"] for e in to_mark], ["a", "b"])
        self.assertEqual([e["id"] for e, _ in kept], ["c"])


if __name__ == "__main__":
    unittest.main()
