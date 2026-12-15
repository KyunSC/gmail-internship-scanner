"""Checks for the LinkedIn lookup of Intern Insider postings. No network.

    venv/bin/python -m unittest test_linkedin_lookup -v
"""

import unittest
from datetime import date
from unittest.mock import MagicMock, patch

import linkedin_lookup as ll

TODAY = date(2026, 12, 15)
RYAN = "Intern, Software Engineering Ryan North York, Ontario, Canada"


def job(job_id="1", title="Summer 2027 Intern, Software Engineering", company="Ryan",
        location="North York, Ontario, Canada", posted="2026-11-19"):
    return {"id": job_id, "title": title, "company": company, "location": location, "posted": posted}


def card(j):
    return (f'<li> <div class="base-card" data-entity-urn="urn:li:jobPosting:{j["id"]}">'
            f'<h3 class="base-search-card__title"> {j["title"]} </h3>'
            f'<h4 class="base-search-card__subtitle"> <a href="x"> {j["company"]} </a> </h4>'
            f'<span class="job-search-card__location"> {j["location"]} </span>'
            f'<time class="job-search-card__listdate" datetime="{j["posted"]}"> 3 weeks ago </time></div></li>')


def match(text, *jobs):
    return ll.match_job(ll.card_head(text), list(jobs), TODAY)


class ParseTests(unittest.TestCase):
    def test_cards(self):
        jobs = [job(), job("2", title="R&amp;D Intern", company="AT&amp;T")]
        page = "<!DOCTYPE html>" + "".join(map(card, jobs)) + "<li>promo without a job</li>"
        self.assertEqual(ll.parse_results(page), [job(), job("2", title="R&D Intern", company="AT&T")])

    def test_card_head(self):
        self.assertEqual(ll.card_head(RYAN), "Intern, Software Engineering Ryan North York")
        self.assertEqual(ll.card_head("Data Intern RBC Halifax, Nova Scotia, Canada • Bedford, Nova Scotia, Canada"),
                         "Data Intern RBC Halifax")
        for text in ("Jonas Internship Jonas Software Canada • United States",
                     "Software Intern Acme Seattle, Washington, United States • Toronto, Ontario, Canada", "", None):
            self.assertIsNone(ll.card_head(text))


class MatchTests(unittest.TestCase):
    def test_same_job_with_the_term_and_suffix_spelled_differently(self):
        self.assertEqual(match(RYAN, job()), "1")
        self.assertEqual(match("Software Engineer Intern TRC Montréal, Quebec, Canada",
                               job(title="Software Engineering Intern (Summer 2027)", company="TRC Companies",
                                   location="Montreal, Quebec, Canada")), "1")

    def test_anything_else_is_a_miss(self):
        for other in (job(title="Intern, Software Engineering - Backend"),
                      job(title="Intern, Software Engineering, 8 Months"),
                      job(title="Winter 2027 Intern, Software Engineering"),
                      job(company="Ryan Specialty"),
                      job(location="Toronto, Ontario, Canada"),
                      job(location="York, Ontario, Canada"),
                      job(location="Greater Toronto Area, Canada"),
                      job(location=""),
                      job(posted="2026-01-12")):
            with self.subTest(other=other):
                self.assertIsNone(match(RYAN, other))

    def test_two_linkedin_jobs_are_ambiguous(self):
        self.assertIsNone(match(RYAN, job("1"), job("2")))
        self.assertEqual(match(RYAN, job("1"), job("1")), "1")


class FindTests(unittest.TestCase):
    def find(self, postings, *results, clock=lambda: 0):
        with patch.object(ll, "search", side_effect=list(results)) as search:
            out = ll.find_jobs(postings, TODAY, sleep=lambda s: None, clock=clock)
        return out, search.call_count

    @staticmethod
    def posting(pid, title="Intern, Software Engineering"):
        return {"id": pid, "text": f"{title} Ryan North York, Ontario, Canada"}

    def test_found(self):
        self.assertEqual(self.find([self.posting("p1")], [job("7")]), (({"p1": "7"}, []), 1))

    def test_identical_cards_are_not_searched(self):
        self.assertEqual(self.find([self.posting("p1"), self.posting("p2")]), (({}, []), 0))

    def test_two_postings_on_one_linkedin_job_both_miss(self):
        pair = [self.posting("p1"), self.posting("p2", "Intern, Software Engineer")]
        self.assertEqual(self.find(pair, [job("7")], [job("7")]), (({}, []), 2))

    def test_stops_when_linkedin_keeps_refusing(self):
        many = [self.posting(f"p{n}", f"Intern {n}") for n in range(1, 6)]
        self.assertEqual(self.find(many, None, None, None), (({}, ["p1", "p2", "p3", "p4", "p5"]), 3))

    def test_stops_at_the_time_budget(self):
        ticks = iter([0, 0, ll.BUDGET_S + 1])
        pair = [self.posting("p1"), self.posting("p2", "Data Intern")]
        self.assertEqual(self.find(pair, [job("7")], clock=lambda: next(ticks)), (({"p1": "7"}, ["p2"]), 1))


class SearchTests(unittest.TestCase):
    def search(self, *statuses):
        waits = []
        replies = [MagicMock(status_code=s, text=card(job())) for s in statuses]
        with patch.object(ll.requests, "get", side_effect=replies) as get:
            return ll.search("Intern Ryan", waits.append), get.call_count, len(waits)

    def test_retries_only_rate_limits(self):
        self.assertEqual(self.search(429, 429, 200), ([job()], 3, 2))
        self.assertEqual(self.search(404), (None, 1, 0))
        n = len(ll.RETRY_WAITS_S)
        self.assertEqual(self.search(*[429] * (n + 1)), (None, n + 1, n))

    def test_network_error_is_no_answer(self):
        with patch.object(ll.requests, "get", side_effect=ll.requests.ConnectionError):
            self.assertIsNone(ll.search("Intern Ryan", lambda s: None))


if __name__ == "__main__":
    unittest.main()
