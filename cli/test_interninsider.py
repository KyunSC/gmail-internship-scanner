"""Checks for Intern Insider digest handling.

No pytest in requirements.txt — same plain-script pattern as test_wellfound.py:
import the real symbols, print failures, exit non-zero.

    venv/bin/python test_interninsider.py

Saved-filter names are stripped from cards and supply no term: a card must
state the target term itself, since the "Summer 2027" filter returns Winter
2027 roles. Posting ages must separate cards so neighbours cannot lend each
other software or location keywords.
"""

import sys

from digests import (
    all_intern_listings_excluded,
    clean_interninsider_body,
    has_internship_signal,
    split_aggregator_listings,
)
from rules import (
    OTHER_TERM_REGEX,
    is_aggregator,
    is_off_target_term,
    is_qualifying_listing,
)

SENDER = "Intern Insider <alerts@interninsider.me>"

HEADER = (
    '{n} new match{es} for "{alert}" Hourly Hi Sunny, {n} new internship{s} '
    'matching your saved filter Here are the newest roles matching your '
    '"{alert}" filter. '
)
FOOTER = (
    "Applying early is one of the biggest levers for landing an interview. "
    "These listings tend to fill fast. You're receiving this email because you "
    'created a hourly email alert for "{alert}" in Intern Insider. '
    "Edit your preferences or unsubscribe here ."
)


def digest(*cards: str, truncated: int = 0, alert: str = "Summer 2027",
           ages: list[str] | None = None) -> str:
    """Assemble a real-shaped digest body: chrome, cards each closed by their
    posting age, optional "+ N more" trailer, footer."""
    n = len(cards)
    if ages is None:
        ages = ["just now"] * n
    if len(ages) != n:
        raise ValueError("ages must contain one posting age per card")
    head = HEADER.format(alert=alert, n=n, es="es" if n > 1 else "", s="s" if n > 1 else "")
    body = head + " ".join(f"{c} {age}" for c, age in zip(cards, ages))
    if truncated:
        body += f" + {truncated} more, open in Intern Insider to view "
    return body + " " + FOOTER.format(alert=alert)


def new_digest(*cards: str, more: int = 0, alert: str | None = "Summer 2027") -> str:
    """The Dec 2026 template: title-only cards closed by " · <age>", a "View N
    more matches" trailer, and no filter name when the alert has none."""
    n = len(cards)
    intro = (f"Here are the newest roles matching your \u201c{alert}\u201d filter."
             if alert else "Here are the newest internships posted.")
    body = (f"{n} new internships New roles matching your saved search. "
            f"{n} new internships Hey Sunny, {intro} ")
    body += " ".join(f"{c} · just now" for c in cards)
    if more:
        body += f" View {more} more matches →"
    return body + (" Edit this alert Intern Insider Technologies Inc. Suite 170 - 422 Richards St., "
                   "Vancouver, BC, V6B2Z4 Privacy Policy Unsubscribe Manage this alert")


# Real listings from the live corpus: Canadian, outside Montreal. They pass
# the location gate now that it covers all of Canada.
CALGARY_SWE = ("Software Engineering Intern Hexagon Manufacturing Intelligence "
               "Calgary, Alberta, Canada Implement tools and automation to "
               "enhance developer productivity")
VANCOUVER_SWE = ("Software Engineering Intern Rivian and Volkswagen Group "
                 "Technologies Vancouver, British Columbia, Canada Design, "
                 "develop, and test software features within an existing "
                 "infotainment, mobile, or connectivity application")
TORONTO_STRATEGY = ("Student, Junior Strategy Analyst (AI Strategy) Sun Life "
                    "Toronto, Ontario, Canada Develop executive-ready "
                    "presentations and strategic recommendations for senior "
                    "leadership")
# Termless qualifying cards like these pass the season gate; only an explicit
# Winter or Fall term excludes a card.
# Out-of-country cards, shaped like the Canadian ones above: these must still
# fail the location gate. SEATTLE_IT says "remote" in its blurb (adapted from a
# real Calgary BURNCO card), which once counted as a remote location.
SEATTLE_SWE = ("Software Engineering Intern Hexagon Manufacturing Intelligence "
               "Seattle, Washington, United States Implement tools and automation "
               "to enhance developer productivity")
AUSTIN_SWE = ("Software Engineering Intern Rivian Austin, Texas, United States "
              "Design, develop, and test software features within an existing "
              "infotainment, mobile, or connectivity application")
SEATTLE_IT = ("IT Support Analyst Student Acme Rock Products Seattle, Washington, "
              "United States Provide responsive onsite and remote IT support to "
              "end-users (hardware, software, mobile, peripherals, VOIP)")
MONTREAL_SWE = ("Software Developer Intern (Summer 2027) Nimbus Labs "
                "Montreal, Quebec, Canada Build backend services in Python")

LYFT = ("Software Engineer Intern, Backend Lyft Montreal, Quebec, Canada "
        "Own your project")
PWC_SERVICE = ("Cyber as a Service - Summer Intern PwC Montreal, Quebec, Canada "
               "Learn cybersecurity concepts such as detection, response and attack patterns")
PWC_PRIVACY = ("Cyber and Privacy - Summer Intern PwC Montreal, Quebec, Canada "
               "Learn cybersecurity concepts like detection and response")
TECHNOLOGY_STRATEGY = ("Technology Strategy - Summer Intern PwC Montreal, Quebec, Canada "
                       "Work with practitioners to help clients address complex business challenges")
# Shaped like the real alert that stayed unread: a termless co-op card under
# the "Summer 2027" filter, for what was a Winter 2027 role.
BREE_COOP = ("Software Engineer, Backend (Co-op) Bree Toronto, Ontario, Canada "
             "Build and improve backend services, APIs, and integrations")
HIVER = ("Stagiaire en développement logiciel - Hiver 2027 Nimbus Labs Montreal, "
         "Quebec, Canada Build backend services in Python")

# Weekly marketing newsletter from the same domain. No card structure and no
# header sentence, so the splitter must decline it rather than shatter it on a
# stray relative-time phrase.
NEWSLETTER_BODY = (
    "View image: ( Caption: # What's up, Insider! \U0001f44b --- ### Here's what "
    "we have for you this week: * Featured internships from **NVIDIA, Figma, "
    "KPMG,** + more! * Take a look at our Summer 2027 board, updated 2 days ago "
    "* Software engineering roles in Montreal and beyond"
)


def check(failures: list[str], cond: bool, msg: str) -> None:
    if not cond:
        failures.append(f"  {msg}")


def main() -> int:
    failures: list[str] = []

    # 1. The sender is an aggregator, which is what routes it to the
    #    per-listing intern + software + location + season gate.
    check(failures, is_aggregator(SENDER),
          "interninsider.me is not recognized as an aggregator")

    # 2. Chrome is stripped: neither "Summer 2027" echo survives cleaning, and
    #    the "+ N more, open in Intern Insider to view" trailer goes too — the
    #    literal "Intern Insider" in it reads as an intern keyword.
    cleaned = clean_interninsider_body(digest(CALGARY_SWE, truncated=4))
    check(failures, "Summer 2027" not in cleaned,
          f"alert-name echo survived cleaning: {cleaned!r}")
    check(failures, "Intern Insider" not in cleaned,
          f'"+ N more" trailer survived cleaning: {cleaned!r}')
    check(failures, "Hexagon" in cleaned,
          f"cleaning ate the listing: {cleaned!r}")

    # 3. Cards split one-per-listing on their posting age.
    chunks = split_aggregator_listings(SENDER, digest(CALGARY_SWE, VANCOUVER_SWE))
    check(failures, len(chunks) == 2,
          f"expected 2 chunks, got {len(chunks)}: {chunks}")
    check(failures, all("just now" not in c for c in chunks),
          f"posting age leaked into a chunk: {chunks}")

    # 4. A digest with no qualifying card stays excluded, and termless cards
    #    are not off-target: only an explicit Winter or Fall term is.
    body = digest(SEATTLE_SWE, AUSTIN_SWE)
    check(failures, all_intern_listings_excluded(SENDER, body),
          "digest with no qualifying card was kept")
    check(failures, not any(is_off_target_term(c) for c in chunks),
          f"a termless card was judged off-target: {chunks}")

    # 5. Out-of-country internships are dropped on location, which the
    #    non-aggregator path never checked at all. Canadian ones outside
    #    Montreal surface and pass the season gate: their cards state no term.
    for label, card in (("Seattle", SEATTLE_SWE), ("Austin", AUSTIN_SWE)):
        b = digest(card)
        check(failures, not has_internship_signal("1 new match", b, SENDER),
              f"{label} internship surfaced despite the location filter")
    for label, card in (("Calgary", CALGARY_SWE), ("Vancouver", VANCOUVER_SWE)):
        b = digest(card)
        check(failures, has_internship_signal("1 new match", b, SENDER),
              f"{label} internship was dropped despite being in Canada")
        check(failures, not all_intern_listings_excluded(SENDER, b),
              f"termless {label} card was excluded")

    # 6. Toronto business-strategy roles are dropped — not on location any
    #    more, but because nothing in the card is software. The LLM arm once
    #    kept one of these.
    b = digest(TORONTO_STRATEGY)
    check(failures, not has_internship_signal("1 new match", b, SENDER),
          "Toronto strategy-analyst role surfaced")

    # 7. An explicit Summer 2027 card and a termless one both qualify; the
    #    non-software card does not.
    good = digest(MONTREAL_SWE, CALGARY_SWE, TORONTO_STRATEGY)
    check(failures, has_internship_signal("3 new matches", good, SENDER),
          "digest containing a Montreal Summer 2027 internship was dropped")
    check(failures, not all_intern_listings_excluded(SENDER, good),
          "on-target Montreal listing was rejected by the season gate")
    check(failures, all_intern_listings_excluded(SENDER, digest(HIVER, alert="Winter 2027")),
          "Hiver 2027 card passed the season gate")
    qualifying = [c for c in split_aggregator_listings(SENDER, good)
                  if is_qualifying_listing(c) and not is_off_target_term(c)]
    check(failures, len(qualifying) == 2 and "Nimbus Labs" in qualifying[0]
          and "Hexagon" in qualifying[1],
          f"expected the Nimbus Labs and Hexagon listings to qualify, got {qualifying}")

    # 8. Weekly newsletters from the same domain degrade to one chunk instead of
    #    shattering on the "2 days ago" that appears in their prose.
    check(failures,
          split_aggregator_listings(SENDER, NEWSLETTER_BODY) == [NEWSLETTER_BODY],
          "marketing newsletter was split as if it were a card digest")

    # Termless qualifying cards are surfaced and kept, whatever the alert is
    # named; per-listing gates stay mandatory.
    for card in (LYFT, PWC_SERVICE, PWC_PRIVACY, BREE_COOP):
        check(failures, has_internship_signal("1 new match", digest(card), SENDER),
              f"qualifying card has no internship signal: {card}")
        check(failures, not all_intern_listings_excluded(SENDER, digest(card)),
              f"termless card was excluded: {card}")
    check(failures, not all_intern_listings_excluded(SENDER, digest(LYFT, alert="Montreal SWE")),
          "termless Lyft was excluded under a non-target alert name")
    check(failures, not all_intern_listings_excluded(SENDER, digest(MONTREAL_SWE, alert="Montreal SWE")),
          "non-target name blocked explicit target")
    for card in (HIVER, SEATTLE_SWE, AUSTIN_SWE,
                 "Software Developer Nimbus Labs Montreal, Quebec, Canada Build backend services",
                 "Software QA Intern Nimbus Labs Montreal, Quebec, Canada Build backend services"):
        check(failures, all_intern_listings_excluded(SENDER, digest(card)),
              f"card bypassed a listing gate: {card}")
    check(failures, not is_off_target_term(LYFT), "termless card excluded")
    check(failures, not is_off_target_term("Winter 2027 and Summer 2027 Software Intern"),
          "explicit target lost precedence")

    chunks = split_aggregator_listings(SENDER, digest(TECHNOLOGY_STRATEGY, PWC_PRIVACY,
                                                     ages=["1h ago", "just now"]))
    check(failures, chunks == [TECHNOLOGY_STRATEGY, PWC_PRIVACY],
          f"abbreviated age merged cards or leaked text: {chunks}")
    check(failures, not is_qualifying_listing(TECHNOLOGY_STRATEGY), "Technology Strategy unexpectedly qualifies")
    check(failures, is_qualifying_listing(PWC_PRIVACY), "Cyber and Privacy unexpectedly fails")
    ages = [f"1{unit} ago" for unit in ("s", "m", "h", "d", "w", "mo")]
    ages += [f"2 {unit}s ago" for unit in ("second", "minute", "hour", "day", "week", "month")]
    ages += [f"1 {unit} ago" for unit in ("second", "minute", "hour", "day", "week", "month")]
    ages += ["just now", "yesterday", "3 h ago", "4 mo ago"]
    for age in ages:
        check(failures, split_aggregator_listings(SENDER, digest(LYFT, PWC_PRIVACY, ages=[age, age]))
              == [LYFT, PWC_PRIVACY], f"splitter failed {age!r}")
    for prose in ("word1h ago", "1h agog", "unjust now", "yesterdays", "word2 days ago"):
        check(failures, split_aggregator_listings(SENDER, digest(prose)) == [prose],
              f"splitter matched inside a word: {prose}")
    try:
        digest(LYFT, ages=[])
    except ValueError:
        pass
    else:
        failures.append("ages length was not validated")

    # Dec 2026 template, with and without a filter name. Unsplit, the second
    # form read as one posting, so one mismatch could mark the rest read.
    cards = ["Wealth Management Data Analyst RBC Wealth Management Toronto, Ontario, Canada "
             "• Vancouver, British Columbia, Canada",
             "Intern, Software Engineering Ryan North York, Ontario, Canada",
             "Junior Technician City of Thunder Bay Thunder Bay, Ontario, Canada"]
    for alert in ("Summer 2027", None):
        for more in (0, 1, 8):
            got = split_aggregator_listings(SENDER, new_digest(*cards, more=more, alert=alert))
            check(failures, got == cards, f"new template (alert={alert}, more={more}) split as {got}")
    check(failures, [is_qualifying_listing(c) for c in cards] == [False, True, False],
          "new-template cards judged wrongly")
    check(failures, all_intern_listings_excluded(SENDER, new_digest(cards[0], cards[2], alert=None)),
          "new-template header or footer lent a card an internship keyword")

    positives = [f"{season} 2027" for season in
                 ("winter", "fall", "autumn", "spring", "hiver", "automne", "printemps")]
    positives += [f"2027 {season}" for season in
                  ("winter", "fall", "autumn", "spring", "hiver", "automne", "printemps")]
    positives += ["Summer 2026", "2026 Summer", "été 2026", "2026 ete", "summer2026",
                  "Summer '26", "Summer ’26", "Summer 26", "Summer internship 2028",
                  "Winter internship 2027"]
    positives += [f"{code}{sep}{year}" for code, years in
                  (("W", ("27", "2027")), ("F", ("27", "2027")),
                   ("S", ("26", "2026")), ("SU", ("26", "2026")))
                  for year in years for sep in ("", " ", "-", " - ", "–")]
    negatives = ["Summer Intern", "Intern Cyber Security 2027", "Summer 2027", "2027 Summer",
                 "summer2027", "Summer '27", "Summer ’27", "Summer 27", "été 2027",
                 "Winter", "Fall", "2026", "midsummer2026", "midsummer 2026",
                 "2026 summerish", "wintergreen 2027", "2027 springboard", "XS26",
                 "SU20260", "Summer 20260", "Summer 126", "Winter 12027",
                 "20260 Summer", "S2027x", "W20270", "W27word"]
    negatives += [f"{code}{sep}{year}" for code in ("S", "SU")
                  for year in ("27", "2027") for sep in ("", " ", "-", " - ", "–")]
    for text in positives:
        check(failures, bool(OTHER_TERM_REGEX.search(text)), f"other-term regex missed {text!r}")
    for text in negatives:
        check(failures, not OTHER_TERM_REGEX.search(text), f"other-term regex falsely matched {text!r}")
    for text, excluded in ((HIVER, True), ("W27", True), ("F2026", True),
                           ("Fall Co-op", True), ("Winter internship", True),
                           ("Stage d'automne", True), ("Fall '26", True),
                           ("Summer 2026", False), ("SU26", False), ("Spring 2027", False),
                           (LYFT, False), ("Intern Cyber Security 2027", False),
                           ("Summer Intern", False), ("Summer 2027", False),
                           ("Winter 2027 and Summer 2027 Software Intern", False),
                           ("Responsibilities fall under the 2027 roadmap", False),
                           ("Winter", False), ("Fall", False), ("wintergreen 2027", False)):
        check(failures, is_off_target_term(text) == excluded,
              f"season decision incorrect for {text!r}")

    # Only Canadian locations qualify; "remote" in a US listing's blurb does not.
    check(failures, not is_qualifying_listing(SEATTLE_IT),
          "US listing qualified on the word 'remote' in its blurb")
    check(failures, not has_internship_signal('1 new match for "Summer 2027"',
                                               digest(SEATTLE_IT), SENDER),
          "US IT support digest was surfaced")

    if failures:
        print(f"FAILED {len(failures)} check(s):")
        print("\n".join(failures))
        return 1

    print("OK — Intern Insider splitter, chrome stripping, location and season gates all pass")
    return 0


if __name__ == "__main__":
    sys.exit(main())
