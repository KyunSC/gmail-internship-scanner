#!/usr/bin/env python3
"""Keep/drop cases for TARGET_TERM_REGEX, the Summer-2027 season gate.

Plain script, no pytest (requirements.txt has none). Run from cli/:

    venv/bin/python test_target_term.py

Exits non-zero on the first failing set. Imports the real constant so it tests
the shipped regex rather than a copy of it. `python -m unittest` runs the same
cases through TermTests.
"""

import sys
import unittest

from rules import OTHER_TERM_REGEX, TARGET_TERM_REGEX, is_off_target_term

# Listings that DO target Summer 2027 — dropping any of these marks a real
# internship read and loses it, which is the failure this gate exists to avoid.
MUST_KEEP = [
    "Summer 2027 Software Engineer Intern",
    "Summer Internship 2027",
    "2027 Summer Internship Program",
    "Summer Analyst 2027",
    "2027 Summer Analyst Program",
    "Summer Technology Analyst 2027",
    "Stage été 2027",
    "Summer '27 internship",
    "summer2027",
    "Summer  2027 internship",
    "SU27 co-op term",
    "S2027 internship",
    "S-2027 internship",
    "S 2027 internship",
    "Software Intern (S2027)",
    "SU-27 co-op",
    "SU'27 co-op",
    "May 2027 - August 2027 internship",
    "May 2027 start",
    "Internship starting June 2027",
    "June 2027 - August 2027 internship",
    "Jun 2027 – Aug 2027",
    "Term: June - August 2027",
    "May to September 2027",
    "Start date: June 1, 2027",
    "starts May 3rd, 2027",
    "Duration: 05/2027 - 08/2027",
    "Start date: 2027-06-01",
    "4-month internship beginning June 2027",
    "16-week term, April 2027 through August 2027",
    "Stage mai 2027",
    "de mai à août 2027",
    "Fall 2026 and Summer 2027 openings",
]

# Listings for some other term (or no term at all). Keeping one of these only
# costs an unread email, but each is a case the gate is meant to catch.
MUST_DROP = [
    "Fall 2027 internship",
    "Winter 2027 (January - April)",
    "Winter 2027 term (Jan 2027 - Apr 2027)",
    "September 2027 - December 2027 co-op",
    "August 2027 - December 2027",
    "Summer 2026 internship",
    "May 2026 - August 2026",
    "Summer 2028 internship",
    "Full-time starting January 2027",
    "Apply by December 2027",
    "internship from July 2027 through September 2027",
    "Start date: 2027-09-01",
    "Duration: 09/2027 - 12/2027",
    "Class of 2027 graduates",
    "we hired 2027 interns last year",
    "reference number 05/2027",
    "version 6/2027",
    "ticket #2027",
    # A possessive is not the season code "S 2027".
    "Shopify's 2027 Fall Internship",
    "Shopify’s 2027 Fall Internship",
    "Shopify's-2027 cohort",
]

# The same possessive in the other-term season codes (OTHER_TERM_REGEX).
OTHER_TERM = [
    "S2026 internship",
    "S-26 co-op",
    "(SU26)",
    "S '26 term",
    "F2026 co-op",
]
NOT_OTHER_TERM = [
    "Shopify's 26 interns",
    "Shopify's 2026 interns",
    "Shopify’s 2026 interns",
    "S2027 internship",
]

# Explicit Winter/Fall postings the possessive must not rescue.
OFF_TARGET = [
    "Shopify's 2027 Fall Internship",
    "Shopify’s 2027 Fall Internship",
]
NOT_OFF_TARGET = [
    "S2027 and Fall 2026 internships",
    "Shopify's Summer 2027 Internship",
]


def main() -> int:
    failures = []

    for text in MUST_KEEP:
        if not TARGET_TERM_REGEX.search(text):
            failures.append(f"  should KEEP but dropped: {text!r}")

    for text in MUST_DROP:
        m = TARGET_TERM_REGEX.search(text)
        if m:
            failures.append(f"  should DROP but kept: {text!r} (matched {m.group(0)!r})")

    for text in OTHER_TERM:
        if not OTHER_TERM_REGEX.search(text):
            failures.append(f"  should read as another term: {text!r}")

    for text in NOT_OTHER_TERM:
        m = OTHER_TERM_REGEX.search(text)
        if m:
            failures.append(f"  should not read as another term: {text!r} (matched {m.group(0)!r})")

    for text in OFF_TARGET:
        if not is_off_target_term(text):
            failures.append(f"  should be off-target: {text!r}")

    for text in NOT_OFF_TARGET:
        if is_off_target_term(text):
            failures.append(f"  should not be off-target: {text!r}")

    total = (len(MUST_KEEP) + len(MUST_DROP) + len(OTHER_TERM) + len(NOT_OTHER_TERM)
             + len(OFF_TARGET) + len(NOT_OFF_TARGET))
    if failures:
        print(f"FAILED {len(failures)}/{total} cases:")
        print("\n".join(failures))
        return 1

    print(f"OK — {total}/{total} cases pass "
          f"({len(MUST_KEEP)} keep, {len(MUST_DROP)} drop)")
    return 0


class TermTests(unittest.TestCase):
    def test_target_term_keep(self):
        for text in MUST_KEEP:
            with self.subTest(text=text):
                self.assertTrue(TARGET_TERM_REGEX.search(text))

    def test_target_term_drop(self):
        for text in MUST_DROP:
            with self.subTest(text=text):
                self.assertFalse(TARGET_TERM_REGEX.search(text))

    def test_other_term_season_codes(self):
        for text in OTHER_TERM:
            with self.subTest(text=text):
                self.assertTrue(OTHER_TERM_REGEX.search(text))
        for text in NOT_OTHER_TERM:
            with self.subTest(text=text):
                self.assertFalse(OTHER_TERM_REGEX.search(text))

    def test_possessive_does_not_rescue_fall_posting(self):
        for text in OFF_TARGET:
            with self.subTest(text=text):
                self.assertTrue(is_off_target_term(text))
        for text in NOT_OFF_TARGET:
            with self.subTest(text=text):
                self.assertFalse(is_off_target_term(text))


if __name__ == "__main__":
    sys.exit(main())
