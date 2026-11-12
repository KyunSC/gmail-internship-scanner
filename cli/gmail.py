"""
Everything that talks to Gmail or parses a raw message: auth, search and
download, body extraction, the on-disk message cache, and marking read.
"""

import base64
import hashlib
import html
import inspect
import json
import os
import re
import sys
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from rules import CLEAN_INBOX_SENDERS

# Gmail API scope (read-only)
SCOPE_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
SCOPE_MODIFY = "https://www.googleapis.com/auth/gmail.modify"

TOKEN_PATH = Path(__file__).parent / "token.json"
CREDS_PATH = Path(__file__).parent / "credentials.json"

# Downloaded job-aggregator digests, keyed by message id. Gmail messages never
# change, so a digest is downloaded once and rebuilt from here on later runs.
# Only CLEAN_INBOX_SENDERS mail is stored: personal mail never reaches disk.
# Cleared by --clear-cache too.
MESSAGE_CACHE_PATH = Path(__file__).parent / ".message_cache.json"
MESSAGE_CACHE_MAX_AGE_DAYS = 90

# ── Gmail Auth ──────────────────────────────────────────────────────────────

def get_gmail_service(write_access: bool = False):
    """Authenticate and return a Gmail API service instance.

    write_access=True requests the gmail.modify scope so we can mark emails as
    read. If the cached token only has readonly, we force a re-auth.

    A token that already carries modify is reused as-is for read-only runs
    rather than being reissued at readonly — see the comment below. That way one
    consent covers every later run of every script, in either direction.
    """
    needed = [SCOPE_MODIFY] if write_access else [SCOPE_READONLY]
    creds = None

    if TOKEN_PATH.exists():
        # Read the actual granted scopes from the file; from_authorized_user_file
        # overrides creds.scopes with whatever we pass, so we can't rely on it.
        granted = set(json.loads(TOKEN_PATH.read_text()).get("scopes", []))
        if write_access and SCOPE_MODIFY not in granted:
            # Token was issued under readonly only — force a fresh auth flow.
            creds = None
        else:
            # Load under the scopes actually GRANTED, not the narrower set this
            # run happens to need. Passing `needed` rewrites creds.scopes, and
            # if the token then needs a refresh it gets persisted back below at
            # that narrower scope — silently demoting a modify token to readonly.
            # A single read-only run (compare.py without --apply, dump_sender.py)
            # was therefore enough to force the next --apply through the consent
            # screen again. modify is a superset of readonly, so the granted
            # token serves both; only clean_inbox(apply=True) ever writes.
            creds = Credentials.from_authorized_user_file(
                str(TOKEN_PATH), sorted(granted) or needed
            )

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                creds = None
        if not creds or not creds.valid:
            if not CREDS_PATH.exists():
                print("\n[ERROR] credentials.json not found.")
                print("Follow the setup instructions in README.md to create it.")
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDS_PATH), needed)
            creds = flow.run_local_server(port=0)

        TOKEN_PATH.write_text(creds.to_json())

    return build("gmail", "v1", credentials=creds)


# ── Gmail Search ────────────────────────────────────────────────────────────

class _TextExtractor(HTMLParser):
    """Strip HTML tags and collect text content, skipping script/style blocks."""

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip_depth += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data):
        if self._skip_depth == 0:
            self.parts.append(data)


def _html_to_text(html: str) -> str:
    p = _TextExtractor()
    try:
        p.feed(html)
    except Exception:
        return html
    return " ".join(p.parts)


class _LinkExtractor(HTMLParser):
    """Collect (anchor text, href) for every <a> with an http(s) href, in
    document order."""

    def __init__(self):
        super().__init__()
        self.links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            text = " ".join(" ".join(self._text).split())
            if self._href.startswith("http"):
                self.links.append((text, self._href))
            self._href = None


# Footer boilerplate markers. Everything from one of these to the end is the
# sender's unsubscribe/identity footer, never a job listing. LinkedIn's footer
# carries the recipient's own profile tagline ("… Software Engineering Co-op @
# McGill …"), whose "Co-op" wrongly trips the internship keyword filter. The
# listings always sit above the marker, so cutting here removes the false
# positive without dropping any real posting. Each marker is sender-specific
# text, so trimming generically is safe — it only fires on that sender's mail.
_FOOTER_MARKERS = (
    "This email was intended for",  # LinkedIn
    # Wellfound — "Not finding what you had in mind? … You're receiving this
    # notification because you're looking for jobs on Wellfound … unsubscribe".
    # Written without the apostrophe so a curly-quote template variant still
    # matches. Every Wellfound mail ends with it, listings always above it.
    "receiving this notification because",
)


def strip_footer(text: str) -> str:
    cut = len(text)
    for marker in _FOOTER_MARKERS:
        i = text.find(marker)
        if i != -1:
            cut = min(cut, i)
    return text[:cut].strip()


def normalize_body(text: str) -> str:
    text = html.unescape(text)
    text = re.sub("[​-‏‪-‮⁠﻿]", "", text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\s+", " ", text)
    # Collapse runs of any single non-alphanumeric char (decorative separators like ===, ---, ***)
    text = re.sub(r"([^\w\s])\1{3,}", r"\1\1\1", text)
    return strip_footer(text.strip())


def _decoded_parts(payload: dict) -> tuple[list[str], list[str]]:
    """Walk MIME parts once and return (text/plain parts, text/html parts)."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def walk(part: dict):
        mime = part.get("mimeType", "")
        body = part.get("body", {})
        data = body.get("data")
        if data:
            try:
                decoded = base64.urlsafe_b64decode(data + "===").decode("utf-8", errors="replace")
            except Exception:
                decoded = ""
            if mime == "text/plain":
                plain_parts.append(decoded)
            elif mime == "text/html":
                html_parts.append(decoded)
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(payload)
    return plain_parts, html_parts


def _body_from_parts(plain_parts: list[str], html_parts: list[str]) -> str:
    """The cleanest text body we can find.

    Some senders (notably LinkedIn) ship a text/plain part that, after URL
    stripping, is just footer boilerplate while the actual job listings live
    only in text/html. So we extract both and return whichever yields more
    substantive text after cleanup."""
    plain_text = normalize_body("\n".join(plain_parts)) if plain_parts else ""
    html_text = normalize_body(_html_to_text("\n".join(html_parts))) if html_parts else ""

    return html_text if len(html_text) > len(plain_text) else plain_text


class FetchedEmails(list):
    """Emails from a Gmail fetch, plus what the fetch left out: ids skipped on
    request, ids whose download failed, and the error if a search itself
    failed (an empty list then means "unknown", not "no mail"). cached counts
    the emails served from the message cache."""

    def __init__(self, emails=(), skipped_ids=(), failed_ids=(), list_error=None, cached=0):
        super().__init__(emails)
        self.skipped_ids = list(skipped_ids)
        self.failed_ids = list(failed_ids)
        self.list_error = list_error
        self.cached = cached


def list_message_ids(service, query: str, max_results: int | None = None,
                     num_retries: int = 3) -> list[str]:
    """Ids of the messages matching query, following nextPageToken until
    max_results (None = all of them). Raises if a list call fails."""
    ids: list[str] = []
    page_token = None
    while max_results is None or len(ids) < max_results:
        page_size = 500 if max_results is None else min(500, max_results - len(ids))
        resp = service.users().messages().list(
            userId="me", q=query, maxResults=page_size, pageToken=page_token
        ).execute(num_retries=num_retries)
        ids.extend(m["id"] for m in resp.get("messages", []) or [])
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return ids if max_results is None else ids[:max_results]


def _message_to_email(msg_id: str, msg: dict, with_links: bool = False) -> dict:
    """Simplified email dict from a format=full message. with_links adds the
    (anchor text, href) pairs of its HTML parts."""
    payload = msg.get("payload", {})
    headers = {h["name"]: h["value"] for h in payload.get("headers", [])}
    plain_parts, html_parts = _decoded_parts(payload)
    email = {
        "id": msg_id,
        "subject": headers.get("Subject", "(no subject)"),
        "from": headers.get("From", "unknown"),
        "date": headers.get("Date", ""),
        "body": _body_from_parts(plain_parts, html_parts),
    }
    if with_links:
        parser = _LinkExtractor()
        for part in html_parts:
            parser.feed(part)
        email["links"] = parser.links
    return email


def write_json_atomic(path: Path, payload) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload))
    os.replace(tmp, path)


_MESSAGE_CACHE_FIELDS = ("subject", "from", "date", "body")


def _extraction_stamp() -> str:
    """Fingerprint of the code that turns a raw message into a cached body and
    links. Entries stored under another stamp are downloaded again, so a change
    to footer markers or body cleanup is never hidden by the cache."""
    parts = [inspect.getsource(f) for f in (
        _TextExtractor, _html_to_text, _LinkExtractor, strip_footer,
        normalize_body, _decoded_parts, _body_from_parts)]
    parts.append(repr(_FOOTER_MARKERS))
    return hashlib.sha1("".join(parts).encode()).hexdigest()[:12]


def load_message_cache() -> dict:
    """{message id: entry} from MESSAGE_CACHE_PATH; empty if missing or corrupt."""
    try:
        cache = json.loads(MESSAGE_CACHE_PATH.read_text())
    except (OSError, ValueError):
        return {}
    return cache if isinstance(cache, dict) else {}


def save_message_cache(cache: dict, now: float | None = None) -> None:
    """Write atomically, dropping entries fetched over MESSAGE_CACHE_MAX_AGE_DAYS ago."""
    now = datetime.now().timestamp() if now is None else now
    cutoff = now - MESSAGE_CACHE_MAX_AGE_DAYS * 86400
    kept = {}
    for msg_id, entry in cache.items():
        fetched_at = entry.get("fetched_at") if isinstance(entry, dict) else None
        if isinstance(fetched_at, (int, float)) and fetched_at >= cutoff:
            kept[msg_id] = entry
    write_json_atomic(MESSAGE_CACHE_PATH, kept)


def _email_from_cache(msg_id: str, entry) -> dict | None:
    """The email a cache entry holds, or None if the entry is unusable."""
    if not isinstance(entry, dict) or not isinstance(entry.get("links"), list):
        return None
    if not all(isinstance(entry.get(k), str) for k in _MESSAGE_CACHE_FIELDS):
        return None
    if entry.get("stamp") != _extraction_stamp():
        return None
    try:
        links = [(text, href) for text, href in entry["links"]]
    except (TypeError, ValueError):
        return None
    return {"id": msg_id, **{k: entry[k] for k in _MESSAGE_CACHE_FIELDS}, "links": links}


def fetch_emails(service, ids, skip_ids=None, use_message_cache: bool = False,
                 num_retries: int = 3) -> FetchedEmails:
    """Download each id once, leaving out skip_ids, and return simplified email
    dicts with the whole body.

    use_message_cache serves ids already in MESSAGE_CACHE_PATH from disk,
    stores the ones it downloads, and adds each email's "links". Pass it only
    for job-aggregator queries: it writes bodies to disk.

    A message that fails to download is reported and left out; the rest are
    still returned."""
    skip_ids = skip_ids or set()
    unique = list(dict.fromkeys(ids))
    wanted = [i for i in unique if i not in skip_ids]
    cache = load_message_cache() if use_message_cache else {}
    emails, failed, first_error = [], [], None
    cached = downloaded = 0
    try:
        for msg_id in wanted:
            email = _email_from_cache(msg_id, cache.get(msg_id))
            if email is not None:
                cached += 1
                emails.append(email)
                continue
            try:
                msg = service.users().messages().get(
                    userId="me", id=msg_id, format="full"
                ).execute(num_retries=num_retries)
                email = _message_to_email(msg_id, msg, with_links=use_message_cache)
            except Exception as e:
                failed.append(msg_id)
                first_error = first_error or e
                continue
            if use_message_cache:
                cache[msg_id] = {**{k: email[k] for k in _MESSAGE_CACHE_FIELDS},
                                 "links": email["links"],
                                 "stamp": _extraction_stamp(),
                                 "fetched_at": datetime.now().timestamp()}
                downloaded += 1
            emails.append(email)
    finally:
        # Also on Ctrl-C or a crash: what was downloaded need not be again.
        if downloaded:
            save_message_cache(cache)
    if failed:
        print(f"  [!] {len(failed)} of {len(wanted)} message(s) failed to download "
              f"and were left out (first error: {first_error})")
    return FetchedEmails(emails, skipped_ids=[i for i in unique if i in skip_ids],
                         failed_ids=failed, cached=cached)


def search_emails(service, query: str, max_results: int = 100, *, skip_ids=None,
                  use_message_cache: bool = False) -> FetchedEmails:
    """Search Gmail and return a list of simplified email dicts (with full body).

    Ids are listed first and only those not in skip_ids are downloaded. A
    failed search returns an empty FetchedEmails with list_error set."""
    try:
        ids = list_message_ids(service, query, max_results)
    except Exception as e:
        print(f"  [!] Search failed: {e}")
        return FetchedEmails(list_error=e)
    return fetch_emails(service, ids, skip_ids=skip_ids, use_message_cache=use_message_cache)


def run_gmail_search(service, keyword: str = "", days: int = 30, unread_only: bool = True,
                     max_results: int = 100, *, skip_ids=None) -> FetchedEmails:
    """Run multiple targeted searches, then download each matching email once.

    The queries overlap, so ids are deduplicated before anything is downloaded.
    Never uses the message cache: these queries can match personal mail."""
    intern_terms = "intern OR internship OR coop OR co-op OR stage OR stagiaire OR student"
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y/%m/%d")
    if keyword.strip():
        queries = [
            f"({keyword}) ({intern_terms}) after:{cutoff}",
        ]
    else:
        queries = [
            f"({intern_terms}) after:{cutoff}",
            f"subject:(application OR applied OR interview OR offer) after:{cutoff}",
            f"from:(recruiter OR talent OR hiring OR careers OR hr) after:{cutoff}",
        ]

    if unread_only:
        queries = [f"is:unread {q}" for q in queries]

    ids: list[str] = []
    list_error = None
    for q in queries:
        print(f"  Searching: {q}")
        try:
            ids.extend(list_message_ids(service, q, max_results))
        except Exception as e:
            print(f"  [!] Search failed: {e}")
            list_error = list_error or e

    emails = fetch_emails(service, ids, skip_ids=skip_ids)
    emails.list_error = list_error
    return emails


def aggregator_query(days: int = 30, unread_only: bool = True) -> str:
    """Gmail query matching only CLEAN_INBOX_SENDERS — the exact candidate set
    clean_inbox considers. Never matches personal mail."""
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y/%m/%d")
    sender_clauses = " OR ".join(f"from:{s}" for s in CLEAN_INBOX_SENDERS)
    query = f"({sender_clauses}) after:{cutoff}"
    return f"is:unread {query}" if unread_only else query


def fetch_aggregator_emails(service, days: int = 30, unread_only: bool = True,
                            max_results: int = 500, *, skip_ids=None) -> FetchedEmails:
    """Fetch every aggregator email cleanup could touch, regardless of whether
    it contains an internship keyword, so each one gets evaluated. Digests
    already in the message cache are not downloaded again."""
    query = aggregator_query(days, unread_only)
    print(f"  Searching: {query[:100]}…")
    emails = search_emails(service, query, max_results=max_results, skip_ids=skip_ids,
                           use_message_cache=True)
    for e in emails:
        e.pop("links", None)  # only plan_postings.py uses them
    return emails


def mark_messages_read(service, ids: list[str]) -> None:
    # batchModify cap is 1000 ids per call
    for i in range(0, len(ids), 1000):
        service.users().messages().batchModify(
            userId="me",
            body={"ids": ids[i:i + 1000], "removeLabelIds": ["UNREAD"]},
        ).execute(num_retries=3)
