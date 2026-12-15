"""
Plan the Chrome pass over unread job-alert digests, read-only.

Splits each unread aggregator email into its postings, marks each posting
"skip" (with the reason) or "check", and attaches the posting's own link from
the email's HTML. The same posting repeated across digests is checked once,
and so is one sent by two senders when its title, company and city agree.
Never changes Gmail: emails are marked read later by
.claude/skills/verify-postings/mark_read.py, and only once Chrome has found
that none of an email's postings work.

    venv/bin/python plan_postings.py                # unread digests, last 30 days
    venv/bin/python plan_postings.py --days 60      # widen the window
    venv/bin/python plan_postings.py --all          # include read emails
"""

import argparse
import json
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from digests import (
    location_start,
    posting_identity,
    split_aggregator_listings,
)
from gmail import (
    aggregator_query,
    fetch_emails,
    get_gmail_service,
    list_message_ids,
    normalize_body,
)
from rules import (
    AGGREGATOR_SENDERS,
    BOLD, DIM, RESET,
    SIGN_IN_WALL_HOSTS,
    TARGET_TERM_REGEX,
    body_mentions_internship,
    body_mentions_software,
    host_on,
    is_aggregator,
    is_indeed_noise_sender,
    is_linkedin_noise_sender,
    is_off_target_term,
    mentions_excluded_role,
    mentions_location,
    subject_hold,
    subject_mentions_internship,
)

PLAN_PATH = Path(__file__).parent / ".postings_plan.json"
SNIPPET_CHARS = 240

# Footer and account links, never a posting. Matched against the whole anchor
# text so a real title that merely starts with "Help" ("Help Desk Intern")
# survives.
_CHROME_LINK_TEXT_RE = re.compile(
    r"(?:unsubscribe|privacy(?: policy)?|help(?: cent(?:re|er))?|settings|preferences"
    r"|terms\b.*|view in browser|manage\b.*|see (?:all|more)\b.*|view more jobs"
    r"|view \d+ more match.*"
    r"|find jobs|sign in|pause these emails|edit\b.*|create|your job alert.*"
    r"|jobs similar to.*|this is a (?:bad|good) match|yes|no|app store|google play"
    r"|add widget|learn why.*|glassdoor|indeed|linkedin)",
    re.IGNORECASE,
)
_LINKEDIN_JOB_RE = re.compile(r"https://www\.linkedin\.com/(?:comm/)?jobs/view/(\d+)")
# Amazon SES click tracking, which Intern Insider's links go through since Dec
# 2026: ".../L0/<percent-encoded target>/1/<message id>/<signature>".
_AWS_TRACKED_RE = re.compile(r"https://[^/]+\.awstrack\.me/[A-Z0-9]*L0/([^/]+)/", re.IGNORECASE)
# Prefix length used when a posting's link text and its body text differ in
# what they include (Intern Insider's link wraps the whole card; the card text
# drops its posting age).
_MATCH_PREFIX = 40
_MIN_MATCH = 12
# "Company 4.1 ★ Title City $40K (Glassdoor Est.) 6d": what follows the city.
_GLASSDOOR_CARD_RE = re.compile(r"(?P<company>.+?)\s+\d\.\d\s*★\s*(?P<rest>.+)")
_GLASSDOOR_LOCATION_END_RE = re.compile(
    r"\s+(?:(?:CA)?\$|Easy Apply|Just posted|\d+[dh]\+?(?!\w))", re.IGNORECASE)
# "<title> <company> / 11-50 Employees | In office, Montreal | …"
_WELLFOUND_CARD_RE = re.compile(
    r"(?P<head>.+?)\s*/\s*[\d,+\-–\s]*Employees\s*\|\s*(?P<location>[^|]+?)\s*\|")
# "Toronto, Ontario, Canada": every Intern Insider location has all three parts.
_INTERNINSIDER_LOCATION_RE = re.compile(
    r"[^,]+,\s*(?:ontario|qu[eé]bec|british columbia|alberta|manitoba|saskatchewan"
    r"|nova scotia|new brunswick|newfoundland(?: and labrador)?|prince edward island)"
    r",\s*canada\b", re.IGNORECASE)
# Job ids from these boards are postings in the board's own words.
_BOARD_KEY_PREFIXES = ("linkedin:", "glassdoor:", "interninsider:")


def _norm(text: str) -> str:
    return normalize_body(text).casefold()


# ── Postings and their links ────────────────────────────────────────────────

def skip_reason(chunk: str, aggregator: bool = True) -> str | None:
    """Why a posting is skipped without opening it, or None to check it.
    Non-aggregator mail isn't split into listings, so its one chunk is not
    location-checked (see _season_checked_chunks)."""
    if not body_mentions_internship(chunk):
        return "not an internship"
    if not body_mentions_software(chunk):
        return "not software/tech"
    if aggregator and not mentions_location(chunk):
        return "not in Canada"
    if mentions_excluded_role(chunk):
        return "QA/testing role"
    if is_off_target_term(chunk):
        return "Winter/Fall term"
    return None


def _interninsider_job_id(href: str) -> str | None:
    parts = urlsplit(href)
    if not host_on((parts.hostname or "").lower(), ("interninsider.me",)):
        return None
    return parse_qs(parts.query).get("jobId", [None])[0]


def _untracked_interninsider(href: str) -> str:
    """An Intern Insider link without its click tracking and search filters.
    Left wrapped, its host would hide that it ends on the sign-in wall. Older
    SendGrid links are opaque and come back unchanged."""
    m = _AWS_TRACKED_RE.match(href)
    if m:
        href = unquote(m.group(1))
    job_id = _interninsider_job_id(href)
    return f"https://app.interninsider.me/?jobId={job_id}" if job_id else href


def job_links(raw_links: list[tuple[str, str]], sender: str) -> list[tuple[str, str]]:
    """The links that can point at a posting: chrome text dropped, LinkedIn
    and Intern Insider tracking stripped, and for LinkedIn/Glassdoor only their
    job-page paths."""
    s = (sender or "").lower()
    out, seen = [], set()
    for text, href in raw_links:
        if len(text) < 4 or _CHROME_LINK_TEXT_RE.fullmatch(text.strip()):
            continue
        m = _LINKEDIN_JOB_RE.match(href)
        if m:
            href = f"https://www.linkedin.com/jobs/view/{m.group(1)}/"
        elif "linkedin.com" in s:
            continue
        if "interninsider.me" in s:
            href = _untracked_interninsider(href)
        if "glassdoor" in s and "jobListing" not in href and "/job-listing/" not in href:
            continue
        if (text, href) in seen:
            continue
        seen.add((text, href))
        out.append((text, href))
    return out


def assign_links(chunks: list[str], links: list[tuple[str, str]]) -> dict[int, list[tuple[str, str]]]:
    """Map each link to the posting chunk it belongs to.

    A link matches a chunk when its text sits in the chunk, or (failing that)
    when the two share a prefix. Glassdoor anchors span its ★ separator
    ("Company 4.1 ★ Title Montreal …"), so the part after ★ is tried first.
    Ties go to the first match at or after the previous link's chunk, since
    links and postings run in the same document order, skipping a chunk that
    already holds a link with the same text: two jobs titled "Machine Learning
    Intern" are two postings."""
    nchunks = [_norm(c) for c in chunks]
    out: dict[int, list[tuple[str, str]]] = {}
    texts: dict[int, set[str]] = {}
    cursor = 0
    for text, href in links:
        for part in reversed([p.strip() for p in _norm(text).split("★")]):
            if len(part) < _MIN_MATCH:
                continue
            hits = [i for i, c in enumerate(nchunks) if part in c]
            if not hits:
                hits = [i for i, c in enumerate(nchunks)
                        if part[:_MATCH_PREFIX] in c
                        or (len(c) >= _MIN_MATCH and c[:_MATCH_PREFIX] in part)]
            if hits:
                key = _norm(text)
                i = next((h for h in hits if h >= cursor and key not in texts.get(h, ())), None)
                if i is not None:
                    out.setdefault(i, []).append((text, href))
                    texts.setdefault(i, set()).add(key)
                    cursor = i
                break
    return out


def _title_span(text: str, links: list[tuple[str, str]]) -> re.Match | None:
    """Where the first link's title sits in text. Link text can run on past
    the title ("Title Company · Montreal, QC"), so it stops at the "·"."""
    for link_text, _ in links:
        title = " ".join(link_text.split("·", 1)[0].split())
        m = re.search(re.escape(title), text, re.IGNORECASE) if title else None
        if m:
            return m
    return None


def card_identity(sender: str, chunk: str, links: list[tuple[str, str]]) -> str | None:
    """The identity shared with other senders, or None when this card's title,
    company or city can't be told apart reliably. None never merges, so every
    doubtful shape lands there. Unknown cities ("Richmond Hill") stay in the
    name, which only stops a merge."""
    s = (sender or "").lower()
    text = " ".join(chunk.split())
    if "linkedin.com" in s:
        if "·" not in text:
            return None
        head, tail = text.split("·", 1)
        # Text before the link's title is a neighbour's, not this card's.
        m = _title_span(head, links)
        return posting_identity(head[m.start():] if m else head, tail)
    if "glassdoor" in s:
        m = _GLASSDOOR_CARD_RE.fullmatch(text)
        if not m:
            return None
        rest = m["rest"]
        start = location_start(rest)
        if not start or not body_mentions_internship(rest[:start]):
            return None  # a location inside the title cut it short
        location = _GLASSDOOR_LOCATION_END_RE.split(rest[start:], maxsplit=1)[0]
        return posting_identity(f"{rest[:start]} {m['company']}", location)
    if "wellfound.com" in s:
        m = _WELLFOUND_CARD_RE.search(text)
        if not m:
            return None
        title = _title_span(m["head"], links)
        location = m["location"].split(",", 1)[-1]  # after the work mode
        return posting_identity(m["head"][title.start():] if title else m["head"], location)
    if "interninsider.me" in s:
        text = text.rstrip(" ·")
        # A link holding only the title says where it ends. One wrapping the
        # whole card, the usual shape, doesn't, so the location must fit exactly:
        # a title like "Intern Montreal, Backend" can't pass for a city.
        title = _title_span(text, links)
        lead, after = (title.start(), title.end()) if title and title.end() < len(text) else (0, 0)
        start = location_start(text[after:])
        if not start or not _INTERNINSIDER_LOCATION_RE.match(text, after + start):
            return None
        return posting_identity(text[lead:after + start], text[after + start:])
    return None


def posting_key(sender: str, chunk: str, links: list[tuple[str, str]],
                identity: str | None = None) -> str:
    """Identity of a posting across digests: the job id when the link has one,
    else the sender family plus the card's identity or, failing that, its whole
    text. Never the link text alone: most senders' links hold only the title,
    and two companies can share one."""
    for _, href in links:
        m = _LINKEDIN_JOB_RE.match(href)
        if m:
            return f"linkedin:{m.group(1)}"
        jl = parse_qs(urlsplit(href).query).get("jobListingId")
        if jl:
            return f"glassdoor:{jl[0]}"
        ii = _interninsider_job_id(href)
        if ii:
            return f"interninsider:{ii}"
    family = next((d for d in AGGREGATOR_SENDERS if d in (sender or "").lower()),
                  (sender or "").lower())
    return f"{family}|{' '.join(_norm(identity or chunk).split())[:SNIPPET_CHARS]}"


def _title_says_internship(links: list[tuple[str, str]]) -> bool:
    """False only when the posting's own link text, its title, names no
    internship and no Summer 2027. A chunk can borrow "Intern" from a
    neighbouring card or the alert header ("Summer Intern Manage alerts
    C-GE-900 – Développeur(se) …"); the link text can't. Short CTA links
    ("Learn More") say nothing either way, so with no title link it's True."""
    titles = [t for t, _ in links if len(t) >= _MIN_MATCH]
    return not titles or any(subject_mentions_internship(t) or TARGET_TERM_REGEX.search(t)
                             for t in titles)


def plan_email(msg_id: str, sender: str, subject: str, date: str, body: str,
               raw_links: list[tuple[str, str]]) -> dict:
    """One email's postings, each with its skip reason (None = check) and links."""
    found = job_links(raw_links, sender)
    if is_indeed_noise_sender(sender) or is_linkedin_noise_sender(sender):
        chunks, reasons = [body], ["not a job posting (account nudge)"]
        links = {}
    elif "glassdoor" in (sender or "").lower() and found:
        # Each Glassdoor job link wraps its whole card ("Company 4.1 ★ Title
        # Montreal $40K … 3d"), so the links ARE the postings. The ★ split
        # merges a card that has no rating into the one before it.
        by_text: dict[str, list[tuple[str, str]]] = {}
        for text, href in found:
            by_text.setdefault(" ".join(_norm(text).split()), []).append((text, href))
        groups = list(by_text.values())
        chunks = [g[0][0] for g in groups]
        reasons = [skip_reason(c) for c in chunks]
        links = dict(enumerate(groups))
    else:
        aggregator = is_aggregator(sender)
        chunks = split_aggregator_listings(sender, body, subject) if aggregator else [body]
        reasons = [skip_reason(c, aggregator) for c in chunks]
        links = assign_links(chunks, found)
    postings = []
    for i, (chunk, reason) in enumerate(zip(chunks, reasons)):
        if not chunk.strip():
            continue
        own = links.get(i, [])
        if reason is None and not _title_says_internship(own):
            reason = "not an internship (title)"
        identity = card_identity(sender, chunk, own)
        postings.append({
            "text": chunk[:SNIPPET_CHARS],
            "skip": reason,
            "links": [{"text": t[:SNIPPET_CHARS], "url": u} for t, u in own],
            "key": posting_key(sender, chunk, own, identity),
            "identity": identity,
        })
    return {"id": msg_id, "from": sender, "subject": subject, "date": date,
            "postings": postings}


def _link_rank(entry: dict) -> int:
    """Which copy of a merged posting gets checked, lowest first: LinkedIn goes
    to the fetcher, a sign-in wall or a missing link is ❓ without opening."""
    if entry["key"].startswith("linkedin:"):
        return 0
    if not entry["links"]:
        return 3
    host = (urlsplit(entry["links"][0]["url"]).hostname or "").lower()
    return 2 if host_on(host, SIGN_IN_WALL_HOSTS) else 1


def merge_across_senders(postings: dict[str, dict]) -> dict[str, str]:
    """Fold postings that share an identity into the copy _link_rank prefers,
    in place, and return {absorbed key: winner's key}.

    A group holding two job ids from one board is left alone: that board calls
    them separate postings, and employers post one title twice for different
    terms, so a ❌ on one must not mark the other's email read."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for entry in postings.values():
        if entry["identity"]:
            groups[entry["identity"]].append(entry)
    absorbed: dict[str, str] = {}
    for group in groups.values():
        boards = [e["key"].split(":", 1)[0] for e in group
                  if e["key"].startswith(_BOARD_KEY_PREFIXES)]
        if len(group) < 2 or len(boards) != len(set(boards)):
            continue
        winner = min(group, key=_link_rank)  # ties go to the first seen
        for entry in group:
            if entry is not winner:
                winner["merged_keys"].append(entry["key"])
                absorbed[entry["key"]] = winner["key"]
                del postings[entry["key"]]
    return absorbed


def build_plan(planned: list[dict], days: int, unread_only: bool,
               now: float | None = None) -> dict:
    """Fold per-email plans into one: unique postings to check (each listing
    the emails it appears in) and, per email, its checks and skips. Postings
    fold by key within a sender family, then by identity across senders (see
    merge_across_senders), and ids are given last so they run unbroken."""
    now = time.time() if now is None else now
    postings: dict[str, dict] = {}
    folded = []
    for e in planned:
        check_keys, skipped = [], []
        for p in e["postings"]:
            if p["skip"]:
                skipped.append({"text": p["text"][:120], "reason": p["skip"]})
                continue
            entry = postings.get(p["key"])
            if entry is None:
                entry = postings[p["key"]] = {
                    "key": p["key"], "identity": p.get("identity"), "text": p["text"],
                    "links": p["links"], "emails": [], "merged_keys": []}
            else:
                entry["identity"] = entry["identity"] or p.get("identity")
                if not entry["links"] and p["links"]:
                    entry["links"] = p["links"]
            check_keys.append(p["key"])
        folded.append((e, check_keys, skipped))

    absorbed = merge_across_senders(postings)
    final = [{"id": f"p{n}", **entry} for n, entry in enumerate(postings.values(), 1)]
    by_key = {p["key"]: p for p in final}

    emails = []
    for e, check_keys, skipped in folded:
        winners = dict.fromkeys(absorbed.get(k, k) for k in check_keys)
        check_ids = [by_key[k]["id"] for k in winners]
        for k in winners:
            by_key[k]["emails"].append(e["id"])
        hold = not check_ids and subject_hold(e["subject"])
        emails.append({"id": e["id"], "from": e["from"], "subject": e["subject"],
                       "date": e["date"], "check": check_ids, "skipped": skipped,
                       "all_skipped": not check_ids,
                       "hold": "subject names a Summer 2027 software internship" if hold else None})
    return {"generated_at": now, "days": days, "unread_only": unread_only,
            "postings": final, "emails": emails}


# ── Gmail (read-only) ───────────────────────────────────────────────────────

def fetch_messages(service, days: int, unread_only: bool) -> list[dict]:
    """Every aggregator email cleanup could touch, as email dicts with "links".
    Ids are listed every run, since UNREAD changes; a digest already in the
    message cache is not downloaded again. format=full does not change the
    UNREAD label. Raises if the listing fails."""
    ids = list_message_ids(service, aggregator_query(days, unread_only), num_retries=8)
    return fetch_emails(service, ids, use_message_cache=True, num_retries=8)


def plan_message(email: dict) -> dict:
    return plan_email(email["id"], email["from"], email["subject"], email["date"],
                      email["body"], email["links"])


def write_plan(plan: dict, path: Path = PLAN_PATH) -> None:
    path.write_text(json.dumps(plan, indent=2, ensure_ascii=False))


def display(plan: dict, path: Path = PLAN_PATH) -> None:
    emails, postings = plan["emails"], plan["postings"]
    skipped_only = [e for e in emails if e["all_skipped"] and not e["hold"]]
    held = [e for e in emails if e["hold"]]
    print(f"\n{'='*70}")
    print(f"  {len(emails)} email(s) · {len(postings)} unique posting(s) to check in Chrome")
    print(f"  {len(skipped_only)} email(s) where every posting was skipped · {len(held)} held on subject")
    print(f"  {sum(len(p['merged_keys']) for p in postings)} duplicate(s) merged across senders")
    print(f"{'='*70}\n")
    for p in postings:
        link = p["links"][0]["url"] if p["links"] else "(no link — will be ❓)"
        title = p["links"][0]["text"] if p["links"] else p["text"]
        print(f"  {BOLD}{p['id']}{RESET} {title[:90]}")
        print(f"     {DIM}{link[:110]} · in {len(p['emails'])} email(s){RESET}")
    print(f"\n  {DIM}Gmail was not changed. Plan written to {path.name}.{RESET}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Plan the Chrome pass over unread job-alert digests (read-only)")
    parser.add_argument("-d", "--days", type=int, default=30, help="Look back N days (default: 30)")
    parser.add_argument("--all", action="store_true", help="Include read emails")
    parser.add_argument("-o", "--output", default=str(PLAN_PATH), help="Plan file (default: .postings_plan.json)")
    args = parser.parse_args()

    service = get_gmail_service()
    print(f"Fetching aggregator emails (last {args.days} days, {'all' if args.all else 'unread only'})…")
    try:
        messages = fetch_messages(service, args.days, not args.all)
    except Exception as exc:
        # An empty plan would read as "no unread digests".
        sys.exit(f"[!] Gmail search failed, no plan written: {exc}")
    print(f"  {len(messages)} email(s), {messages.cached} from the message cache")
    plan = build_plan([plan_message(m) for m in messages], args.days, not args.all)
    write_plan(plan, Path(args.output))
    display(plan, Path(args.output))


if __name__ == "__main__":
    main()
