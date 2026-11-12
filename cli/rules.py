"""
Text-level rules shared by the scanner, the digest planner and the GitHub
watcher: sender lists, keyword, location and term patterns, and the predicates
on a piece of text. Imports nothing from the project and no third-party
package, so it loads without Gmail or Ollama.
"""

import json
import re

# LinkedIn's job-alert addresses; its newsletters and personal messages come
# from other ones.
LINKEDIN_JOB_SENDERS = (
    "jobalerts-noreply@linkedin.com",
    "jobs-listings@linkedin.com",
    "jobs-noreply@linkedin.com",
)

# Job-aggregator senders that --clean-inbox may mark as read. LinkedIn entries are
# restricted to job-alert addresses (so newsletters / personal LinkedIn messages
# are not touched).
CLEAN_INBOX_SENDERS = (
    *LINKEDIN_JOB_SENDERS,
    "noreply@glassdoor.com",
    "noreply@jobright.ai",
    "alert@indeed.com",
    "noreply@indeed.com",
    "no-reply@indeed.com",
    # Indeed's job-match subdomain — uses donotreply@match.indeed.com and similar.
    # Substring matches `from:` so any address under match.indeed.com is caught.
    "match.indeed.com",
    # ZipRecruiter uses many automated personas (alerts@, noreply@, phil@, etc.).
    # Domain match catches all of them, including future ones. Real recruiter
    # outreach via seekerteam@ziprecruiter.com is also caught — the subject
    # safety net keeps any internship-mentioning ones unread regardless.
    "ziprecruiter.com",
    # Wellfound (ex-AngelList) job digests. Restricted to the hi. subdomain that
    # sends them — team@wellfound.com (bare domain) carries account mail such as
    # email-verification codes, which must stay unread. Wellfound subjects
    # ("New jobs: <first listing> and 1 more jobs") never name a term, so the
    # subject safety net below will not rescue these: every digest the scanner
    # does not surface gets marked read.
    "team@hi.wellfound.com",
    # Saved-filter digests; keep account mail from other addresses out of cleanup.
    "alerts@interninsider.me",
)


AGGREGATOR_SENDERS = (
    "linkedin.com",
    "glassdoor.com",
    "jobright.ai",
    "match.indeed.com",  # Indeed job alerts (not Indeed Apply confirmations)
    # Wellfound (ex-AngelList) startup digests, from team@hi.wellfound.com.
    # Strictly a tightening: every card is stamped "| Internship" regardless of
    # the real role (a "Senior (Level 3) Quality Analyst | 12 years of exp" is
    # labelled Internship too), so the intern keyword carries no signal here and
    # the per-listing software + location + season gates do all the work.
    "wellfound.com",
    # Intern Insider saved-filter alerts (alerts@interninsider.me). Its weekly
    # "[JUST DROPPED] 45+ New Internships" newsletters come from the same domain
    # and have no card structure; they fall through to the whole-body chunk,
    # which the per-listing gate then judges as one listing.
    "interninsider.me",
)

# Software / tech terms used to require a relevant field on aggregator-digest
# listings. A buried internship chunk must also mention one of these to be
# surfaced — drops Finance/HR/Business student opportunities that otherwise
# slip through on a bare "student" hit. Phrases are intentionally specific
# (e.g. "software engineering", not bare "engineering", which would match
# "Bachelor of Commerce or Engineering degree").
SOFTWARE_KEYWORDS = (
    "software", "developer", "développeur", "developpeur",
    "développement", "developpement",
    "programmer", "programming", "coding",
    "artificial intelligence", "intelligence artificielle",
    "computer science", "computer engineering", "computer engineer",
    "informatique", "génie logiciel", "genie logiciel",
    "frontend", "front-end",
    "backend", "back-end",
    "full-stack", "fullstack", "full stack",
    "devops", "site reliability",
    "data science", "data scientist", "data analyst", "data engineer",
    "machine learning", "deep learning",
    # Research roles are common in AI/software internship alerts. Include both
    # English and French title variants so the shared rule pre-filter, LLM
    # pre-filter, and cleanup subject safety net all recognize them.
    "research", "researcher", "research assistant",
    "research scientist", "research engineering", "research engineer",
    "research and development", "r&d", "r & d",
    "recherche", "chercheur", "chercheuse",
    "assistant de recherche", "assistante de recherche",
    "auxiliaire de recherche", "ingénieur de recherche", "ingenieur de recherche",
    "cybersecurity", "cyber security",
    "cloud engineer", "cloud developer",
    "embedded systems", "embedded software", "embedded engineer", "firmware",
    "robotics",
    "ios developer", "ios engineer", "android developer", "android engineer",
    "mobile developer", "mobile engineer",
    "python", "javascript", "typescript",
    "automation engineer",
    "tech intern", "technology intern", "it intern",
    "software engineer", "software engineering",
    "systems engineer", "systems engineering",
    "hardware engineer", "fpga",
    "sde intern", "swe intern",
    "web developer", "web engineer",
    # NOTE: bare "engineering intern" / "engineering internship" /
    # "engineering co-op" / "engineering student" USED to live here as "title
    # phrases". They were removed: they are effectively bare "engineering",
    # which the comment above this list explicitly rules out, and on real
    # LinkedIn digests they matched a construction firm (Aecon "Co-op
    # Engineering Student"), a baking-ingredients maker (AB Mauri "Engineering
    # Intern"), and an aerospace supplier (Howmet "engineering intern"). None
    # were software. Software-qualified titles still match through the
    # "software engineering" / "computer engineering" entries above, so nothing
    # genuinely wanted is lost — only the unqualified word.
    "stage en génie", "stage en informatique", "stagiaire en informatique",
)

# Phrases that LOOK like a software keyword but name another field. Blanked out
# of the text before keyword matching (see body_mentions_software) so the
# discipline, not the bare noun, decides.
#
# "<discipline> engineering" covers the qualified half of the problem above —
# "Electrical Engineering Intern" (AeroCardia), "Industrial Engineering Intern"
# (Signify). "test engineering" is also handled by _EXCLUDED_ROLE_RES; it is
# repeated here so this pass stands on its own.
_NON_SOFTWARE_ENGINEERING_RE = re.compile(
    r"\b(?:civil|mechanical|electrical|industrial|chemical|structural|mining|"
    r"production|manufacturing|aerospace|environmental|materials|biomedical|test)"
    r"\s+engineer(?:ing|s)?\b",
    re.IGNORECASE,
)

# "research" is in SOFTWARE_KEYWORDS because AI/ML research roles are a real
# source of hits, but bare it also matches "Equity Research Intern" (Wall
# Street Oasis, surfaced by a real LinkedIn digest). Veto the finance/medical
# senses; "AI research", "research engineer", "research scientist" still match.
_NON_SOFTWARE_RESEARCH_RE = re.compile(
    r"\b(?:equity|market(?:ing)?|investment|economic|econometric|clinical|"
    r"medical|pharmaceutical|legal|policy|consumer|user|art|historical|"
    r"literary|humanities)\s+research\b",
    re.IGNORECASE,
)

# Location filter — the user wants internships anywhere in Canada, including
# remote roles based in Canada. Those need no pattern of their own: "Canada
# (Remote)" and "Remote in Canada" match on "Canada". A bare "remote" still does
# not count — it also matched job blurbs ("onsite and remote IT support") and
# US-only rows ("Remote only, Austin"). Application confirmations, recruiter
# outreach, and interview invites are kept regardless of location (enforced via
# the LLM prompt, and by leaving non-aggregator emails un-location-filtered in
# the rule path).
#
# Cities that are also surnames, first names, or common elsewhere (London,
# Victoria, Hamilton, Surrey, Regina, Markham, Halifax) are left out; they still
# match when written with their province code ("London, ON"). Names shared with
# US places are rejected when a state code follows: "New Brunswick, NJ",
# "Ontario, CA", "Waterloo, IA". The state list is case-sensitive so "Toronto,
# in person" still matches.
_NOT_US_STATE = (
    r"(?!,\s*(?-i:A[KLRZ]|C[AOT]|D[CE]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]"
    r"|N[CDEHJMVY]|O[HKR]|PA|RI|S[CD]|T[NX]|UT|V[AT]|W[AIVY])\b)"
)
# Province and territory postal codes, shared with _LINKEDIN_CARD_END_RE.
PROVINCE_CODES = "QC|ON|BC|AB|MB|SK|NS|NB|NL|PE|YT|NT|NU"
CANADA_LOCATION_REGEXES = (
    re.compile(r"\bmontr[eé]al\b", re.IGNORECASE),
    re.compile(r"\bmtl\b", re.IGNORECASE),
    re.compile(r"\bgreater montreal\b", re.IGNORECASE),
    re.compile(r"\bgrand montr[eé]al\b", re.IGNORECASE),
    re.compile(r"\b(?:laval|longueuil|brossard)\b", re.IGNORECASE),
    # "KPMG Canada · Seattle" names the company, not the place — a location is
    # never immediately followed by the "·" that introduces one (the same rule
    # _LINKEDIN_CARD_END_RE relies on). \b keeps "Canadian Tire" out.
    re.compile(r"\bcanada\b(?!\s*·)", re.IGNORECASE),
    # Case-sensitive, and only after a comma: "Toronto, ON" but not "focus on".
    re.compile(rf",\s*(?:{PROVINCE_CODES})\b"),
    re.compile(
        r"\b(?:qu[eé]bec|ontario|british columbia|alberta|manitoba|saskatchewan"
        r"|nova scotia|new brunswick|newfoundland|prince edward island)\b"
        + _NOT_US_STATE,
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:toronto|ottawa|gatineau|vancouver|burnaby|calgary|edmonton"
        r"|waterloo|kitchener|mississauga|brampton|winnipeg|saskatoon"
        r"|sherbrooke)\b" + _NOT_US_STATE,
        re.IGNORECASE,
    ),
)

# "stage" alone matches English "Late Stage", "Early Stage", etc.
# Only treat it as an internship signal in the body when French context surrounds it.
STAGE_FRENCH_RE = re.compile(
    r"(?:(?:un|de|du|en|le|la|au|bénévole|offre|recherche|cherche|propose)\s+stage\b"
    r"|\bstage\s+(?:en|de|du|chez|pour|rémunéré|développeur|developer|informatique|logiciel|étudiant|pratique))",
    re.IGNORECASE,
)

# Exclude QA/testing-focused titles without dropping normal software roles that
# merely mention writing tests as part of the work.
_EXCLUDED_ROLE_RES = (
    re.compile(
        r"\bq\.?\s*a\.?\s+(?:engineer|analyst|automation|tester|testing|intern|"
        r"internship|co-?op|student|role|position|technician|specialist|"
        r"associate|assistant|lead|coordinator)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:intern|internship|co-?op|student)\s+q\.?\s*a\.?\b", re.IGNORECASE),
    re.compile(r"\bquality\s+assurance\b", re.IGNORECASE),
    re.compile(
        r"\bquality\s+(?:engineer|analyst|intern|internship|co-?op|student|"
        r"technician|specialist|associate|assistant|lead|coordinator|control)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bautomation\s+tester\b", re.IGNORECASE),
    re.compile(r"\bmanual\s+tester\b", re.IGNORECASE),
    re.compile(r"\bsoftware\s+tester\b", re.IGNORECASE),
    re.compile(r"\bsoftware\s+test\s+(?:intern|internship|co-?op|student|role|position)\b", re.IGNORECASE),
    re.compile(r"\btest\s+engineer\b", re.IGNORECASE),
    re.compile(r"\btest\s+automation\b", re.IGNORECASE),
    re.compile(r"\btest\s+(?:intern|internship|co-?op|student|role|position)\b", re.IGNORECASE),
    re.compile(r"\btester\s+(?:intern|internship|co-?op|student|role|position)\b", re.IGNORECASE),
    re.compile(r"\btesting\s+(?:intern|internship|co-?op|student|role|position)\b", re.IGNORECASE),
    re.compile(r"\b(?:intern|internship|co-?op|student)\s+(?:tester|testing)\b", re.IGNORECASE),
    re.compile(r"\bsdet\b", re.IGNORECASE),
)

# The internship term the user IS targeting: Summer <TARGET_YEAR> starts.
# Listings express this term three ways — the season word ("Summer 2027"), a
# season code ("S2027"), or a literal date range ("June 2027 - August 2027") —
# and all three must match or a real internship gets marked read by cleanup.
TARGET_YEAR = "2027"
_YY = TARGET_YEAR[-2:]

# Months a summer term can start in ON THEIR OWN. July onward is absent: a
# July/August start is a Fall term. April is absent too — it would misread
# "Winter 2027 term (Jan 2027 - Apr 2027)" as summer — and only qualifies as
# the head of a range (see _EARLY_START).
_START = r"(?:may|mai|jun(?:e)?|juin)"
# Early starts that count only as the head of a range ending in summer:
# "April 2027 through August 2027" is a 16-week summer term.
_EARLY_START = r"(?:apr(?:il)?|avr(?:il)?|may|mai|jun(?:e)?|juin)"
# Months a summer term can END in. Never qualifying on their own — only as the
# tail of a range whose head already qualified. Matching August alone would let
# "August 2027 - December 2027" through as summer.
_END = r"(?:jul(?:y)?|juil(?:let)?|aug(?:ust)?|ao[uû]t|sep(?:t)?(?:ember|embre)?)"
_SEP = r"(?:\s*(?:[-–—]|to|through|thru|until|till|au|jusqu['’]au|à|/)\s*)"
_DAY = r"(?:\s*\d{1,2}(?:st|nd|rd|th)?\s*,?)?"

TARGET_TERM_REGEX = re.compile(
    # "Summer 2027" / "Summer Internship 2027" / "2027 summer" / "été 2027"
    rf"\b(?:summer|[ée]t[ée])\b.{{0,20}}\b{TARGET_YEAR}\b"
    rf"|\b{TARGET_YEAR}\b.{{0,20}}\b(?:summer|[ée]t[ée])\b"
    # the unspaced form "summer2027", which the \b above rejects
    rf"|(?:summer|[ée]t[ée]){TARGET_YEAR}\b"
    # "Summer '27" / "Summer 27"
    rf"|\b(?:summer|[ée]t[ée])\s*['’]?{_YY}\b"
    # Season codes: S2027, S-2027, SU27. Not the possessive in "Shopify's 2027
    # Fall Internship", which would make a Fall posting read as Summer.
    rf"|(?<!['’])\bs[-\s]?{TARGET_YEAR}\b"
    rf"|\bsu[-\s]?['’]?{_YY}\b"
    # Qualifying start month + year: "May 2027", "June 4, 2027", "Jun. 2027"
    rf"|\b{_START}\.?{_DAY}\s*{TARGET_YEAR}\b"
    # Range whose year trails the end month: "June - August 2027", "Apr to Aug 2027"
    rf"|\b{_EARLY_START}\.?{_DAY}{_SEP}{_END}\.?{_DAY}\s*{TARGET_YEAR}\b"
    # ...and the same range with the year on both ends: "May 2027 - Aug 2027"
    rf"|\b{_EARLY_START}\.?{_DAY}\s*{TARGET_YEAR}{_SEP}{_END}"
    # ISO dates: 2027-05, 2027/06/01
    rf"|\b{TARGET_YEAR}[-/]0?[456]\b"
    # Numeric ranges only — a bare "05/2027" is too often a reference number
    rf"|\b0?[456]/{TARGET_YEAR}\s*[-–—]\s*0?\d{{1,2}}/{TARGET_YEAR}\b",
    re.IGNORECASE,
)

# A term other than the target, which github_watcher.py uses to tell termed
# postings from termless ones. Bound each year before excluding the target so a
# four-digit target cannot backtrack into a two-digit or partial-year match.
_OTHER_YEAR = rf"(?!{TARGET_YEAR}\b)\d{{4}}\b"
_OTHER_SHORT_YEAR = rf"(?!{_YY}\b)\d{{2}}\b"
OTHER_TERM_REGEX = re.compile(
    r"\b(?:winter|fall|autumn|spring|hiver|automne|printemps)\b.{0,20}\b\d{4}\b"
    r"|\b\d{4}\b.{0,20}\b(?:winter|fall|autumn|spring|hiver|automne|printemps)\b"
    rf"|\b(?:summer|[ée]t[ée])\b.{{0,20}}\b{_OTHER_YEAR}"
    rf"|\b{_OTHER_YEAR}.{{0,20}}\b(?:summer|[ée]t[ée])\b"
    rf"|\b(?:summer|[ée]t[ée]){_OTHER_YEAR}"
    rf"|\b(?:summer|[ée]t[ée])\s*['’]?{_OTHER_SHORT_YEAR}"
    r"|\b[wf]\s*[-–—]?\s*['’]?(?:\d{4}|\d{2})\b"
    # (?<!['’]): a possessive ("Shopify's 2026 interns") is not a season code
    rf"|(?<!['’])\bsu?\s*[-–—]?\s*['’]?(?:{_OTHER_YEAR}|{_OTHER_SHORT_YEAR})",
    re.IGNORECASE,
)

# The only terms that disqualify a listing: an explicit Winter or Fall one.
# Termless, Spring and other-year listings pass and are checked on the posting
# page by the verify-postings skill. The season word needs a year, a term noun
# or a season code beside it, so prose like "falls under" never matches.
_WF = r"(?:winter|fall|autumn|hiver|automne)"
EXCLUDED_SEASON_REGEX = re.compile(
    # "Winter 2027", "Fall '26", "(Fall, 2026)", "2027 Fall", "hiver 2027".
    # Only punctuation may separate season and year: "fall under the 2027
    # roadmap" is prose, not a term.
    rf"\b{_WF}[\s,/()\-–—]*(?:\b20\d{{2}}\b|['’]\d{{2}}\b)"
    rf"|\b20\d{{2}}[\s,/()\-–—]*{_WF}\b"
    # "Fall Co-op", "Winter internship", "Fall work term"
    rf"|\b{_WF}\s+(?:intern(?:ship)?s?|co-?ops?|(?:work\s+)?terms?|semesters?|sessions?|stages?)\b"
    # "stage d'hiver", "stage d'automne"
    r"|\bstages?\s+d['’]\s*(?:hiver|automne)\b"
    # Season codes: W27, F2026, F-26
    r"|\b[wf][-–—]?['’]?(?:20)?2\d\b",
    re.IGNORECASE,
)

# Only the plain "Summer 2027" form: TARGET_TERM_REGEX allows words between the
# season and the year, so removing its matches could erase the title itself.
TERM_IN_TITLE_RE = re.compile(
    rf"\b(?:summer|[ée]t[ée])\s*['’]?(?:{TARGET_YEAR[:2]})?{_YY}\b", re.IGNORECASE)


def is_off_target_term(chunk: str) -> bool:
    """True only if a listing explicitly names a Winter or Fall term.

    An explicit Summer 2027 wins even alongside one ("Winter 2027 and Summer
    2027"). Termless and other-term listings pass; the verify-postings skill
    checks their term on the posting page in Chrome.
    """
    return bool(EXCLUDED_SEASON_REGEX.search(chunk)) and not TARGET_TERM_REGEX.search(chunk)


# Intern Insider links end on a sign-in wall, so its postings can't be opened.
SIGN_IN_WALL_HOSTS = ("ct.sendgrid.net", "interninsider.me")


def host_on(host: str, domains) -> bool:
    """True if host is one of the domains or a subdomain of one."""
    return any(host == d or host.endswith("." + d) for d in domains)


RECRUITER_SENDER_HINTS = (
    "talent@", "careers@", "career@", "hr@", "recruiter@", "recruiting@",
    "hiring@", "jobs@", "noreply@", "no-reply@",
    "lever.co", "greenhouse.io", "workday.com", "myworkday.com",
    "icims.com", "smartrecruiters", "ashbyhq", "bamboohr",
    "successfactors", "taleo.net",
)


def is_aggregator(sender: str) -> bool:
    s = (sender or "").lower()
    return any(domain in s for domain in AGGREGATOR_SENDERS)


def is_recruiter_sender(sender: str) -> bool:
    """Recruiter/career-address senders worth keeping even without a subject keyword
    (e.g. application status updates, interview invites)."""
    s = (sender or "").lower()
    return any(h in s for h in RECRUITER_SENDER_HINTS)


# Indeed sends engagement/marketing nudges from no-reply@indeed.com — e.g.
# "Stand out by sending a quick message to {company}" / "Confirm your interest".
# Their bodies reference a role + location, so the normal intern+software+location
# co-occurrence wrongly surfaces them as internships. These are never job
# postings: real job alerts come from match.indeed.com and application
# confirmations from indeedapply@indeed.com, both of which keep normal handling.
INDEED_NOISE_SENDERS = ("no-reply@indeed.com", "noreply@indeed.com")


def is_indeed_noise_sender(sender: str) -> bool:
    s = (sender or "").lower()
    return any(addr in s for addr in INDEED_NOISE_SENDERS)


# LinkedIn's non-job mail, which shares the linkedin.com domain that puts the
# sender in AGGREGATOR_SENDERS. Connection invitations are the damaging case:
# the card splitter fires on their "Accept View profile · N connections" chrome,
# and the first chunk is the sender's own profile headline — "Angelo El Hajj
# Computer Engineering Co-op Student | Concordia University Laval, QC" carries
# an intern keyword, a software keyword and a location, so it reads as a
# qualifying listing. 8 of 31 invitations in a 60-day sample were surfaced as
# internships. The term filter no longer covers for this — a headline states no
# term, so it is off-target now — but the sender check is the honest fix: these
# are not job mail at all, whatever term a headline happens to mention.
# Real job mail comes from jobalerts-noreply@, jobs-noreply@ and jobs-listings@,
# none of which match here, so they keep normal handling. None of these
# addresses is in CLEAN_INBOX_SENDERS either — they are never marked read, just
# no longer mistaken for job listings.
LINKEDIN_NOISE_SENDERS = (
    "invitations@linkedin.com",
    "notifications-noreply@linkedin.com",
    "messages-noreply@linkedin.com",
    "newsletters-noreply@linkedin.com",
    "editors-noreply@linkedin.com",
    "member@linkedin.com",
)


def is_linkedin_noise_sender(sender: str) -> bool:
    s = (sender or "").lower()
    return any(addr in s for addr in LINKEDIN_NOISE_SENDERS)


# Word-boundary patterns for internship keywords. Plain substring matching wrongly
# fires on superstrings: "intern" inside "international/internal/internet", "coop"
# inside "cooperative", "co-op" inside "co-operative". Anchored alternatives with
# explicit plural handling avoid that while still catching plurals. "stage" is
# excluded here — too noisy in English ("late/early stage") — and handled
# separately (subject: bare word; body: French context only, via STAGE_FRENCH_RE).
INTERNSHIP_WORD_RE = re.compile(
    r"\b(?:interns?|internships?|stagiaires?|students?|co-?ops?)\b",
    re.IGNORECASE,
)
_STAGE_WORD_RE = re.compile(r"\bstages?\b", re.IGNORECASE)


def subject_mentions_internship(subject: str) -> bool:
    s = subject or ""
    return bool(INTERNSHIP_WORD_RE.search(s) or _STAGE_WORD_RE.search(s))


def body_mentions_internship(body: str) -> bool:
    b = body or ""
    return bool(INTERNSHIP_WORD_RE.search(b) or STAGE_FRENCH_RE.search(b))


def body_mentions_software(body: str) -> bool:
    """True if the text names a software/tech field.

    Non-software senses of otherwise-matching nouns are blanked first, so
    "Electrical Engineering Intern" and "Equity Research Intern" no longer read
    as software. Substituting a space (not the empty string) keeps the
    surrounding words from fusing into a new false match."""
    b = (body or "").lower()
    b = _NON_SOFTWARE_ENGINEERING_RE.sub(" ", b)
    b = _NON_SOFTWARE_RESEARCH_RE.sub(" ", b)
    return any(kw in b for kw in SOFTWARE_KEYWORDS)


def mentions_excluded_role(text: str) -> bool:
    return bool(text and any(rx.search(text) for rx in _EXCLUDED_ROLE_RES))


def mentions_location(text: str) -> bool:
    """True if a listing is located in Canada (remote-in-Canada included)."""
    return bool(text) and any(rx.search(text) for rx in CANADA_LOCATION_REGEXES)


def is_qualifying_listing(chunk: str) -> bool:
    """True if a single listing is one the user actually wants: an internship,
    in software/tech, at an acceptable location, and not an excluded (QA /
    testing) role. Shared by the surfacing check and the season filter so both
    judge an email by the same listing."""
    return (body_mentions_internship(chunk) and body_mentions_software(chunk)
            and mentions_location(chunk) and not mentions_excluded_role(chunk))


def subject_hold(subject: str) -> bool:
    """The cleanup safety net: a subject naming a Summer 2027 software
    internship keeps the email unread whatever was decided about its body.
    Covers emails the scanner missed because a result cap cut them off, while
    still dropping non-tech internships (accounting, marketing). Subject-only,
    so cleanup needs no body."""
    return bool(subject_mentions_internship(subject) and body_mentions_software(subject)
                and TARGET_TERM_REGEX.search(subject))


RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"

# Cap on how many seen-email records the cache retains, so the file stays bounded
# across many runs. Far above a personal inbox's unread volume within the scan
# window, so IDs only fall out of the seen set long after they've aged out of the
# Gmail queries anyway. Oldest records are dropped first.
SEEN_CACHE_MAX = 5000


# ── Export ──────────────────────────────────────────────────────────────────

def export_json(results: list[dict], path: str):
    """Export results to a JSON file."""
    with open(path, "w") as f:
        json.dump(results, f, indent=2)
    print(f"  Exported {len(results)} results to {path}")
