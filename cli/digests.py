"""
Per-sender handling of job-alert digests, built on rules.py: cleaning each
sender's chrome, splitting a body into listings, judging an email by its
listings, and the keys that tell one listing or posting from another.
"""

import re
import unicodedata
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from rules import (
    AGGREGATOR_SENDERS,
    CANADA_LOCATION_REGEXES,
    LINKEDIN_JOB_SENDERS,
    PROVINCE_CODES,
    TARGET_TERM_REGEX,
    TERM_IN_TITLE_RE,
    body_mentions_internship,
    body_mentions_software,
    is_aggregator,
    is_indeed_noise_sender,
    is_linkedin_noise_sender,
    is_off_target_term,
    is_qualifying_listing,
    is_recruiter_sender,
    mentions_excluded_role,
    mentions_location,
    subject_mentions_internship,
)

_GLASSDOOR_LISTINGS_HEAD_RE = re.compile(
    r"Your job listings for\s+\w+\s+\d+,\s+\d{4}",
    re.IGNORECASE,
)

_GLASSDOOR_LISTINGS_FOOT_RE = re.compile(
    r"See more jobs|Want more listings"
)

# The saved alert's name, as Glassdoor prints it in the header banner
# ("Job alert: Full Stack Engineer"). The same string is echoed right after the
# date line, where it would otherwise read as a job listing.
_GLASSDOOR_ALERT_NAME_RE = re.compile(
    r"Job alert:\s*(.+?)\s+Your job listings for", re.IGNORECASE
)

# The alert's location ("Mississauga, ON" / "Remote"), which trails the echoed
# alert name. Bounded to a few words so it can't swallow the first listing.
_GLASSDOOR_ECHO_LOCATION_RE = re.compile(
    r"^\s*(?:[\w.'’&-]+(?:\s+[\w.'’&-]+){0,3},\s*[A-Z]{2}|remote)\b", re.IGNORECASE
)


def _clean_glassdoor_body(body: str) -> str:
    """Strip Glassdoor digest chrome before chunk analysis. Without this, the
    user's saved alert name (e.g. "Backend Developer Internship") echoes in
    the header banner, the listings subtitle, and the footer "Sent Daily Edit"
    block — injecting "intern" + "developer" keywords into a digest whose
    actual listings are all full-time. The footer also has "Create alert"
    CTAs like "web developer intern Create" that hit the same way.

    Cuts everything through "Your job listings for [date]", then removes just
    the alert-name echo (and its trailing location) that follows. Cutting to
    the first ★ instead — as this used to — also destroyed the FIRST listing,
    because Glassdoor puts each company's rating chip BEFORE its ★ separator,
    so the headline listing sits between the date line and that first ★. That
    listing is the one Glassdoor names in "X is hiring for Y" subjects, which
    carry no location and therefore can't pass on the subject alone — so the
    email's only real listing was being thrown away before it was ever read.

    Falls back to the old star cut when the alert name can't be recovered,
    since leaving an unrecognized echo in place would reintroduce the false
    keywords this function exists to remove. Trims from "See more jobs" /
    "Want more listings" onward either way."""
    m = _GLASSDOOR_LISTINGS_HEAD_RE.search(body)
    if m:
        m_alert = _GLASSDOOR_ALERT_NAME_RE.search(body)
        alert = m_alert.group(1).strip() if m_alert else ""
        body = body[m.end():]
        rest = body.lstrip()
        if alert and rest[:len(alert)].lower() == alert.lower():
            rest = rest[len(alert):]
            loc = _GLASSDOOR_ECHO_LOCATION_RE.match(rest)
            if loc:
                rest = rest[loc.end():]
            body = rest
        else:
            star = body.find("★")
            if star >= 0:
                body = body[star + 1:]
    m2 = _GLASSDOOR_LISTINGS_FOOT_RE.search(body)
    if m2:
        body = body[:m2.start()]
    return body


# LinkedIn job-alert cards read "<title> <company> · <location> (<mode>)
# [<salary>] <badges>", where badges are any run of: Actively recruiting,
# Easy Apply, Fast growing, or a social-proof count. A single marker is NOT
# enough — cards routinely end with only "Easy Apply" or "12 connections" — so
# the separator must consume a RUN of them.
#
# The social-proof count has more shapes than it looks: the live corpus carries
# "1 connection", "95 mutual connections", "49 school alumni", "1 school alum"
# AND "1 company alum". Missing one silently fuses that card into its
# neighbour, which is the exact cross-listing leak this splitter exists to stop
# — so the qualifier and the plural are both optional rather than enumerated.
_LINKEDIN_BADGE = (
    r"(?:Actively recruiting|Easy Apply|Fast growing"
    r"|\d+\s+(?:(?:mutual|school|company)\s+)?(?:connections?|alum(?:ni)?))"
)
_LINKEDIN_CARD_SEP_RE = re.compile(rf"(?:\s*{_LINKEDIN_BADGE})+", re.IGNORECASE)

# Not every card carries a badge. LinkedIn's "Jobs that match your profile"
# format prints bare "<title> <company> · <location>" rows, so badge-run
# splitting alone fuses them — one real digest ran three cards together and
# swallowed an undated Autodesk software internship into a Fall 2026 chunk.
#
# The structural end of a card is the end of its location field. Matching that
# needs care: "Canada" is also a company-name suffix ("KPMG Canada · Montreal,
# QC"), and a mode parenthetical also appears inside titles ("Java FullStack
# Developer (Hybrid) Morgan Stanley"). Both false cuts are ruled out by the
# trailing (?!\s*·) — a real card end is never immediately followed by the
# separator that introduces a location.
#
# Salary ("$78-$78 / hour") is deliberately NOT consumed: the badge run that
# follows it supplies its own cut, and an orphaned salary fragment carries no
# internship, software, or location keyword, so it cannot qualify anything.
_LINKEDIN_CARD_END_RE = re.compile(
    # Trailing \b on every alternative is load-bearing: without it "Canada"
    # matches the first six letters of "Canadian Tire" and cuts mid-word.
    rf"(?:,\s*(?:{PROVINCE_CODES}"
    r"|Qu[ée]bec|Ontario|British Columbia|Alberta)\b(?:,\s*Canada\b)?"
    r"|\b(?:Canada|France|Area)\b)"
    r"(?:\s*\((?:On-site|Hybrid|Remote)\))?"
    rf"(?:\s*{_LINKEDIN_BADGE})*"
    r"(?!\s*·)",
    re.IGNORECASE,
)

# "Apply now You have connections at <X> Ask them about the job <Person>
# <Headline> Message <Person> <Headline> Message" — the referral block LinkedIn
# puts in "Your saved job at X is still available" mail. Those headlines are
# people's job titles ("Solution Associate", "Business Analyst", "Software
# Engineer @Google"), so left in place they hand the adjacent listing a
# software keyword it never had. Runs to the next section header, or to the end
# of what survives the footer cut.
_LINKEDIN_APPLY_CHROME_RE = re.compile(
    r"Apply now\b.*?(?:Your other saved jobs|$)",
    re.IGNORECASE | re.DOTALL,
)

# Footer chrome after the last card.
_LINKEDIN_FOOT_RE = re.compile(
    r"See all (?:saved )?jobs|Install LinkedIn Widgets", re.IGNORECASE)

# Header chrome. LinkedIn opens with "Jobs at <X> and more Your job alert for
# <ALERT NAME>" — and the alert name is user-chosen ("Software Engineer"), so
# it injects a false software keyword into the first card, exactly the echo
# problem _clean_glassdoor_body solves for Glassdoor. Some bodies continue
# "New jobs in <CITY> match your preferences.", which leaks a location too.
_LINKEDIN_PREFS_RE = re.compile(r"match your preferences\.?", re.IGNORECASE)

# "match your preferences" is only in 6 of 24 bodies, so it can't be the only
# anchor. Reliable fallback: the subject is "<first listing title> at
# <company>" and that title appears verbatim in the body — seek to it and cut.
_LINKEDIN_HEAD_FALLBACK_RE = re.compile(
    r"Your job alert for"
    r"|Based on your title and location\.\s*Update"
    r"|is still available\.",
    re.IGNORECASE,
)


def _split_linkedin_cards(text: str) -> list[str]:
    """Cut a cleaned LinkedIn body into one chunk per card.

    Cut points are the union of two independent markers — the end of a badge
    run and the end of a location field — because neither covers every format
    on its own: alert digests give every card a badge but "Jobs that match your
    profile" mail gives some cards none, while a location field is present on
    every card but only recognisable when it is not immediately followed by the
    "·" that introduces one.

    Unlike a str.split the matched text stays with the card it belongs to,
    which matters for the location field: cutting "Montreal, QC (Hybrid)" out
    of a chunk would take the only evidence of where the listing is with it."""
    cuts = {0, len(text)}
    for rx in (_LINKEDIN_CARD_END_RE, _LINKEDIN_CARD_SEP_RE):
        for m in rx.finditer(text):
            if m.end() > m.start():
                cuts.add(m.end())
    bounds = sorted(cuts)
    chunks = [text[a:b].strip(" ·-") for a, b in zip(bounds, bounds[1:])]
    return [c for c in chunks if c]


def _clean_linkedin_body(subject: str, body: str) -> str:
    """Strip LinkedIn job-alert chrome before chunk analysis.

    The header names the user's own alert ("Your job alert for Software
    Engineer") and often its city ("New jobs in Montreal match your
    preferences."). Left in place, both glue onto the first card and hand it a
    software keyword and a location it never earned — the same echo problem
    _clean_glassdoor_body exists for.

    Three anchors, most specific first: the preferences sentence (which ends
    the whole banner, alert name and city included), then the subject's listing
    title, then a generic header phrase. The title anchor is preferred over the
    generic one because cutting at "Your job alert for" leaves the alert name
    itself behind."""
    m_prefs = _LINKEDIN_PREFS_RE.search(body)
    if m_prefs:
        body = body[m_prefs.end():]
    else:
        title = subject.rsplit(" at ", 1)[0].strip() if " at " in subject else ""
        idx = body.find(title) if title else -1
        if idx > 0:
            body = body[idx:]
        else:
            m = _LINKEDIN_HEAD_FALLBACK_RE.search(body)
            if m:
                body = body[m.end():]
    m2 = _LINKEDIN_FOOT_RE.search(body)
    if m2:
        body = body[:m2.start()]
    return _LINKEDIN_APPLY_CHROME_RE.sub(" ", body)


# Intern Insider saved-filter alerts read "<n> new match(es) for "<alert>"
# <cadence> Hi <name>, <n> new internships matching your saved filter Here are
# the newest roles matching your "<alert>" filter. <card> just now <card> just
# now ... Applying early is ...".
#
# Since Dec 2026 a card is only "<title> <company> <city>[ • <city>] · <age>",
# an alert without a filter name opens "Here are the newest internships
# posted.", and the footer starts at "View <n> more matches →" or "Edit this
# alert".
#
# The saved-filter name is stripped from listing text and supplies no term.
# Cards never state one themselves, and the "Summer 2027" filter has returned
# Winter 2027 roles (Oct 2026), so trusting the name kept winter-only alerts
# unread. Like every other sender, a card needs an explicit target term of its
# own.
_INTERNINSIDER_HEAD_RE = re.compile(
    r"Here are the newest (?:roles matching your\s+.{0,80}?\s*filter|internships posted)\.",
    re.IGNORECASE,
)


# "+ N more, open in Intern Insider to view" trails a truncated digest, and the
# literal "Intern Insider" in it reads as an intern keyword. Cut it along with
# the CTA and unsubscribe blocks below it.
_INTERNINSIDER_FOOT_RE = re.compile(
    r"\+\s*\d+\s+more, open in|Applying early is|You'?re receiving this email because"
    r"|View\s+\d+\s+more\s+match(?:es)?\b|Edit this alert\b",
    re.IGNORECASE,
)

# Each card closes with its posting age. Measured on 2026-09-13 across 98
# alerts: "just now" ×165 and "Nh ago" ×14. Splitting abbreviated ages fixes
# four merged alerts, increasing total chunks from 172 to 179. Keep long forms
# too so aging cards cannot borrow keywords from their neighbours.
_INTERNINSIDER_CARD_SEP_RE = re.compile(
    r"\s*\b(?:just now|yesterday|"
    r"\d+\s*(?:mo|[smhdw])\s+ago|"
    r"\d+\s+(?:second|minute|hour|day|week|month)s?\s+ago)\b\s*",
    re.IGNORECASE,
)


def clean_interninsider_body(body: str) -> str:
    """Strip Intern Insider alert chrome before chunk analysis: the header
    through the alert-name echo, and everything from the "+ N more" / "View N
    more matches" / CTA / unsubscribe footer onward. What is left is the card run, which
    _INTERNINSIDER_CARD_SEP_RE splits on each card's posting age."""
    m = _INTERNINSIDER_HEAD_RE.search(body)
    if m:
        body = body[m.end():]
    m2 = _INTERNINSIDER_FOOT_RE.search(body)
    if m2:
        body = body[:m2.start()]
    return body.strip()


def split_aggregator_listings(sender: str, body: str, subject: str = "") -> list[str]:
    """Split a digest body into per-listing chunks. Glassdoor uses ★ as the
    listing separator (after each company's rating); Jobright closes each
    recommendation with "APPLY NOW"; Indeed match digests close each listing
    with "Easily apply"; Wellfound closes each card with "Learn More".
    Senders without a known digest format return the whole body as a single
    chunk. Glassdoor bodies are pre-cleaned to drop alert chrome that would
    otherwise inject false internship signals."""
    s = (sender or "").lower()
    if "glassdoor.com" in s and "★" in body:
        cleaned = _clean_glassdoor_body(body)
        return [c.strip() for c in cleaned.split("★") if c.strip()]
    if "jobright.ai" in s and "APPLY NOW" in body:
        return [c.strip() for c in body.split("APPLY NOW") if c.strip()]
    if "match.indeed.com" in s and "Easily apply" in body:
        return [c.strip() for c in body.split("Easily apply") if c.strip()]
    # Wellfound cards read "<title> <company> / <size> Employees | <mode>,
    # <city> | <n> years of exp | Internship Actively Hiring Learn More", so the
    # CTA closes each listing. Non-digest Wellfound mail (welcome, application
    # updates, verification codes) has no "Learn More" and falls through to the
    # whole-body chunk, which is why the marker is part of the guard.
    if "wellfound.com" in s and "Learn More" in body:
        return [c.strip() for c in body.split("Learn More") if c.strip()]
    # Intern Insider closes each card with its posting age ("just now", "1h ago"). The
    # guard is the header sentence, not the age marker: it appears only in
    # saved-filter alert digests, so the weekly newsletters from the same domain
    # fall through to the whole-body chunk instead of being split on a stray
    # "2 days ago".
    if "interninsider.me" in s and _INTERNINSIDER_HEAD_RE.search(body):
        cleaned = clean_interninsider_body(body)
        # " ·" sits between a card's location and its age.
        chunks = [c.strip(" ·") for c in _INTERNINSIDER_CARD_SEP_RE.split(cleaned) if c.strip(" ·")]
        if chunks:
            return chunks
    # LinkedIn closes each card with a run of badges rather than a single CTA.
    # Job-alert senders can carry badge-free cards. Require a location separator
    # and a structural card end, rather than interpreting arbitrary LinkedIn mail.
    linkedin_jobs = any(addr in s for addr in LINKEDIN_JOB_SENDERS)
    if "linkedin.com" in s and (_LINKEDIN_CARD_SEP_RE.search(body) or
                                (linkedin_jobs and "·" in body and _LINKEDIN_CARD_END_RE.search(body))):
        return _split_linkedin_cards(_clean_linkedin_body(subject, body)) or [body]
    return [body]


def _season_checked_chunks(sender: str, body: str, subject: str = "") -> list[str]:
    """The listings the off-target-season filter judges an email by.

    For aggregator digests these are exactly the listings that QUALIFY the
    email — the same intern + software + location + not-excluded test
    _has_software_internship_listing surfaces it on. Season-checking every
    chunk with an internship keyword instead let the two filters disagree about
    which listing mattered: a digest could be surfaced on an off-target listing
    (e.g. a Fall 2026 front-end role) and then rescued from this filter by an
    unrelated Summer 2027 one the user could not take (a QA technician posting
    in another province), so neither listing was one the user wanted.

    Non-aggregator bodies are deliberately not location-filtered (see
    mentions_location), so they fall back to a plain internship-keyword test
    over the whole body.

    Either way the test is body_mentions_internship, never the subject
    variant: that one also matches a bare "stage", which is a company-maturity
    label in these digests ("Cohere · Late Stage", "TechInsights · Growth
    Stage"), not an internship. Counting those made almost every chunk look
    like an intern listing, so one impostor that happened to sit near a
    Summer 2027 date was enough to keep an all-off-target digest alive."""
    chunks = split_aggregator_listings(sender, body, subject)
    if is_aggregator(sender):
        return [c for c in chunks if is_qualifying_listing(c)]
    return [c for c in chunks if body_mentions_internship(c)]


def all_intern_listings_excluded(sender: str, body: str, subject: str = "") -> bool:
    """True if every qualifying listing explicitly names a Winter or Fall
    term. Empty qualifying sets stay excluded."""
    chunks = _season_checked_chunks(sender, body, subject)
    if not chunks:
        return True
    return all(is_off_target_term(c) for c in chunks)


# ── Duplicate-listing keys ──────────────────────────────────────────────────
#
# Glassdoor repeats a listing across unrelated digests ("Your recently viewed
# jobs", recommendations), so one qualifying listing can keep a dozen emails
# unread. Cleanup keeps only the newest unread copy of each listing, which needs
# a key per listing. Keys err toward "different": two listings merged into one
# key marks a real internship read, while one listing split into two keys only
# leaves noise. Any listing whose key can't be derived reliably makes the whole
# email undedupable.

# Glassdoor puts each company's rating chip BEFORE its ★, so a listing's company
# is the tail of the previous chunk: "... Easy Apply 6d Tower Research Capital 4.1".
_GLASSDOOR_RATING_TAIL_RE = re.compile(r"\s+\d\.\d\s*$")
# Chrome that can directly precede that company name: section headers, the
# previous listing's badges, its posting age ("6d", "24h", "30d+") and the close
# of its salary estimate.
_GLASSDOOR_COMPANY_LEAD_RE = re.compile(
    r"Your recently viewed jobs|Jobs you might like|Just posted|Easy Apply"
    r"|\(\s*Employer Est\.\s*\)|\b\d+[dh]\+?(?!\w)",
    re.IGNORECASE,
)
# A company name longer than this means the lead token was not where we think.
_LISTING_COMPANY_MAX_WORDS = 8


def normalize_key_part(text: str) -> str:
    """Casefold, strip accents, drop punctuation and collapse whitespace."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()
    return " ".join(re.sub(r"[^\w\s]|_", " ", text).split())


def location_start(chunk: str) -> int | None:
    starts = [m.start() for rx in CANADA_LOCATION_REGEXES for m in [rx.search(chunk)] if m]
    return min(starts) if starts else None


def _glassdoor_company(prev_chunk: str) -> str:
    """The company named by a Glassdoor rating chip at the end of prev_chunk,
    or "" when it can't be isolated reliably."""
    m = _GLASSDOOR_RATING_TAIL_RE.search(prev_chunk)
    if not m:
        return ""
    head = prev_chunk[:m.start()]
    leads = list(_GLASSDOOR_COMPANY_LEAD_RE.finditer(head))
    if not leads:
        return ""
    company = head[leads[-1].end():].strip()
    if len(company.split()) > _LISTING_COMPANY_MAX_WORDS:
        return ""
    return company


def qualifying_listing_keys(sender: str, body: str, subject: str = "") -> list[str] | None:
    """Keys ("<sender domain>|<company>|<title>") for the listings that qualify
    this email, i.e. the ones all_intern_listings_excluded judges it by.

    Returns None for non-aggregator mail, or when any qualifying listing lacks
    a reliable key; [] when nothing qualifies. Either way the email must never
    be deduped. The title is the text before the listing's location, and it
    must itself carry the internship keyword and the explicit target term, so
    a location inside the title ("Intern - Montreal - Summer 2027 - Backend")
    can't truncate two different postings to the same key."""
    s = (sender or "").lower()
    family = next((d for d in AGGREGATOR_SENDERS if d in s), None)
    if family is None:
        return None
    chunks = split_aggregator_listings(sender, body, subject)
    keys: list[str] = []
    for i, chunk in enumerate(chunks):
        if not is_qualifying_listing(chunk) or is_off_target_term(chunk):
            continue
        company = ""
        if family == "glassdoor.com":
            if i == 0:
                return None
            title = chunk[:location_start(chunk)]
            company = _glassdoor_company(chunks[i - 1])
            if not company:
                return None
        elif family == "linkedin.com":
            if "·" not in chunk:
                return None
            title = chunk.split("·", 1)[0]
        else:
            title = chunk[:location_start(chunk)]
        if not (body_mentions_internship(title) and TARGET_TERM_REGEX.search(title)):
            return None
        title, company = normalize_key_part(title), normalize_key_part(company)
        if not title or (family == "glassdoor.com" and not company):
            return None
        keys.append(f"{family}|{company}|{title}")
    return list(dict.fromkeys(keys))


def dedupe_kept_ids(kept_ids, listing_keys: dict, dates: dict) -> dict[str, str]:
    """Kept emails whose qualifying listings all appear in a newer kept email.

    Returns {duplicate id: id of a newer email that keeps one of its listings}.
    Only ids with a non-empty key list and a parsable date take part; the rest
    are never dropped and never own a key. Each key is owned by its newest id
    (ties broken by id), and an id is dropped iff every one of its keys is owned
    by a different id."""
    entries: dict[str, tuple[datetime, list[str]]] = {}
    for eid in kept_ids:
        keys = (listing_keys or {}).get(eid)
        if not keys:
            continue
        try:
            dt = parsedate_to_datetime(dates.get(eid) or "")
        except (TypeError, ValueError):
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        entries[eid] = (dt, keys)

    owner: dict[str, str] = {}
    for eid in sorted(entries):
        for key in entries[eid][1]:
            cur = owner.get(key)
            if cur is None or (entries[eid][0], eid) > (entries[cur][0], cur):
                owner[key] = eid

    dupes: dict[str, str] = {}
    for eid, (_, keys) in entries.items():
        if all(owner[k] != eid for k in keys):
            dupes[eid] = max((owner[k] for k in keys), key=lambda o: (entries[o][0], o))
    return dupes


# ── Posting identity across sources ─────────────────────────────────────────
#
# One job reaches the /internships flow through several digests and GitHub repos
# that share no id, so "<title> <company>|<city>" is what they have in common.
# As with the keys above, err toward "different": a false merge lets one ❌ mark
# a real internship read, while a missed merge only checks a posting twice.

# Sources spell the same employer and role slightly differently ("TRC" vs "TRC
# Companies", "Software Engineering Intern" vs "Software Engineer Intern").
# Suffixes after " - " are NOT dropped: "Software Engineer Intern - Backend"
# and "- Fullstack" are separate postings.
_COMPANY_SUFFIX_RE = re.compile(
    r"(?:\s+(?:inc|ltd|llc|corp|corporation|co|company|companies|group"
    r"|technologies|financial|limited))+$")
_ENGINEERING_RE = re.compile(r"\bengineering\b")


def posting_name(title_and_company: str) -> str:
    """Comparable "<title> <company>", in that order so the company suffix is
    what ends the string. The target term goes because some sources put it in
    the title and others don't; any other term stays and keeps them apart."""
    name = normalize_key_part(TERM_IN_TITLE_RE.sub(" ", title_and_company or ""))
    return _ENGINEERING_RE.sub("engineer", _COMPANY_SUFFIX_RE.sub("", name))


def location_city(location: str) -> str:
    """The part of a location before its work mode and first comma, normalized:
    "Montréal, QC (Hybrid)" -> "montreal"."""
    return normalize_key_part((location or "").split("(", 1)[0].split(",", 1)[0])


def posting_identity(title_and_company: str, location: str) -> str | None:
    """Identity shared across sources, or None when a part is missing. None
    means the posting never merges with another source."""
    name, city = posting_name(title_and_company), location_city(location)
    return f"{name}|{city}" if name and city else None


def listing_identities(company: str, title: str, locations: list[str]) -> list[str]:
    """One identity per city of a GitHub listing."""
    found = (posting_identity(f"{title} {company}", loc) for loc in locations)
    return list(dict.fromkeys(i for i in found if i))


def _has_software_internship_listing(sender: str, body: str, subject: str = "") -> bool:
    """True iff at least one body chunk contains an internship keyword, a
    software/tech keyword, AND an acceptable listing location. For aggregators
    with a known digest splitter this is per-listing; without one it falls back to
    a whole-body co-occurrence check (still strictly stricter than the previous
    "any intern keyword" test)."""
    return any(is_qualifying_listing(c)
               for c in split_aggregator_listings(sender, body, subject))


def has_internship_signal(subject: str, body: str, sender: str) -> bool:
    """Combined signal check. An email must have BOTH an internship signal
    AND a software/tech signal somewhere to pass. Filters out non-tech
    internships (accounting, marketing, finance) that the subject keyword
    alone would otherwise let through. For aggregator digests, the per-chunk
    AND check (intern + software in the same listing) is the stricter form."""
    # Indeed engagement nudges (no-reply@indeed.com) aren't job postings even
    # though their bodies mention a role + location — never surface them.
    if is_indeed_noise_sender(sender) or is_linkedin_noise_sender(sender):
        return False
    if is_aggregator(sender):
        # Excluded (QA/testing) roles are filtered PER LISTING here, never on the
        # subject. A digest's subject names just one of its listings, so vetoing
        # the whole email on it threw away the others — a digest titled "Sibelius
        # - Software Test Engineer at Avid Technology and 4 more jobs in Montreal"
        # was discarded along with the two Summer 2027 Montreal internships
        # inside it. is_qualifying_listing still keeps any QA listing from
        # qualifying an email on its own; it just no longer vetoes its neighbours.
        #
        # Subject-only intern keyword is enough only if the subject itself also
        # names a software/tech role AND an acceptable listing location; otherwise rely
        # on the per-chunk body listing check (which also requires location).
        if (subject_mentions_internship(subject) and body_mentions_software(subject)
                and mentions_location(subject) and not mentions_excluded_role(subject)):
            return True
        return _has_software_internship_listing(sender, body, subject)
    if mentions_excluded_role(subject):
        return False
    if mentions_excluded_role(body):
        return False
    has_software = body_mentions_software(subject) or body_mentions_software(body)
    if subject_mentions_internship(subject) or body_mentions_internship(body):
        return has_software
    return is_recruiter_sender(sender) and has_software


RULE_DROP_NO_SIGNAL = "no internship signal"
RULE_DROP_TERM = "every listing is Winter/Fall"


def rule_drop_reason(email: dict) -> str | None:
    """Why the keyword/term rules drop this email, or None if they keep it.

    Shared by the LLM prefilter, rule_based_analyze and compare.py's rule arm so
    the three can't drift apart.
    """
    subject = email.get("subject", "")
    body = email.get("body", "")
    sender = email.get("from", "")
    if not has_internship_signal(subject, body, sender):
        return RULE_DROP_NO_SIGNAL
    if all_intern_listings_excluded(sender, body, subject):
        return RULE_DROP_TERM
    return None
