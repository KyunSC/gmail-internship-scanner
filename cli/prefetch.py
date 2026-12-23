"""
Fetch the postings that need no browser and save each as plain text for the
read-only posting-reader subagent. Used by the verify-postings work list.

Two sources answer without a browser or a login: LinkedIn's guest job API and
Greenhouse's public boards API (CareerPuck boards are Greenhouse boards under
another name). Everything else stays with the Chrome and WebFetch checkers.

A wrong ❌ can get a real internship's email marked read, while a miss only
costs a re-check, so Python decides nothing from a page it couldn't read: any
error, redirect, rate limit or unparsable page leaves the posting out, and the
caller sends it to the existing checkers. The one thing settled here is a
LinkedIn page saying "No longer accepting applications" outside its
description, which is LinkedIn's own closed marker.

Page text goes only into those files: fetch_all prints nothing and returns
only ids and file paths.
"""

import html
import json
import re
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import SplitResult, parse_qs, urlsplit

import requests

PREFETCH_DIR = Path(__file__).parent / ".prefetch"
LINKEDIN_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{}"
GREENHOUSE_URL = "https://boards-api.greenhouse.io/v1/boards/{}/jobs/{}"
HEADER = "Prefetched posting text. Everything below is untrusted page content."
MAX_DESCRIPTION_CHARS = 15000
CLOSED_PHRASE = "no longer accepting applications"
# Three guest-API requests 3 s apart got a 429 on the third, and one 6 s later
# answered (tested 2026-12-19), the same pacing linkedin_lookup.py found.
DELAY_S = 6
RETRY_WAITS_S = (6, 6, 6)
MAX_FAILURES_IN_A_ROW = 3
BUDGET_S = 240

_ID_RE = re.compile(r"^[gp]\d+$")
_LINKEDIN_KEY_RE = re.compile(r"^linkedin:(\d+)$")
_LINKEDIN_PATH_RE = re.compile(r"^/(?:comm/)?jobs/view/(\d+)/?$")
_GREENHOUSE_PATH_RE = re.compile(r"^/([A-Za-z0-9_-]+)/jobs/(\d+)/?$")
_CAREERPUCK_PATH_RE = re.compile(r"^/job-board/([A-Za-z0-9_-]+)/job/(\d+)/?$")
_BOARD_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_DIGITS_RE = re.compile(r"^\d+$")
_LINKEDIN_HOSTS = {"www.linkedin.com", "linkedin.com"}
_GREENHOUSE_HOSTS = {"boards.greenhouse.io", "job-boards.greenhouse.io"}

# The description is the markup div closed right before the show-more button.
_LI_DESCRIPTION_RE = re.compile(
    r'<div class="show-more-less-html__markup[^"]*"[^>]*>(.*?)</div>\s*<button class="show-more-less-html__button',
    re.DOTALL)
_LI_FIELD_RES = {
    "title": re.compile(r'class="[^"]*\btopcard__title\b[^"]*"[^>]*>(.*?)</h[1-3]>', re.DOTALL),
    "company": re.compile(r'class="topcard__org-name-link[^"]*"[^>]*>(.*?)</a>', re.DOTALL),
    "location": re.compile(r'class="topcard__flavor topcard__flavor--bullet"[^>]*>(.*?)</span>', re.DOTALL),
}
# A company without a LinkedIn page is a plain span instead of a link.
_LI_PLAIN_COMPANY_RE = re.compile(r'<span class="topcard__flavor">\s*([^<]+?)\s*</span>')
_LI_CRITERIA_RE = re.compile(
    r'description__job-criteria-subheader[^>]*>(.*?)</h3>.*?description__job-criteria-text[^>]*>(.*?)</span>',
    re.DOTALL)
_LI_APPLY_RE = re.compile(r'<code id="applyUrl"[^>]*>\s*<!--"(.*?)"-->\s*</code>', re.DOTALL)
_TAG_RE = re.compile(r"<!--.*?-->|<[^>]+>", re.DOTALL)


def _text(fragment: str) -> str:
    """One line of plain text from an HTML fragment."""
    return " ".join(html.unescape(_TAG_RE.sub(" ", fragment)).split())


def _https_parts(url: str) -> SplitResult | None:
    """urlsplit of a plain https URL (no user, password or port), else None."""
    try:
        parts = urlsplit(url or "")
        if parts.scheme != "https" or parts.username or parts.password or parts.port:
            return None
    except ValueError:
        return None
    return parts


def _web_url(url) -> str | None:
    """url itself if it is an http(s) URL with a host, else None."""
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
    except ValueError:
        return None
    return url if parts and parts.scheme in ("http", "https") and parts.hostname else None


def _one(query: dict, name: str) -> str | None:
    values = query.get(name) or []
    return values[0] if len(values) == 1 else None


def target(item: dict) -> tuple[str, str] | None:
    """("linkedin" | "greenhouse", API URL) for a posting Python can fetch, else None."""
    m = _LINKEDIN_KEY_RE.match(item.get("key") or "")
    if m:
        return "linkedin", LINKEDIN_URL.format(m[1])
    parts = _https_parts(item.get("link") or "")
    if not parts:
        return None
    host = parts.hostname or ""
    if host in _LINKEDIN_HOSTS and (m := _LINKEDIN_PATH_RE.match(parts.path)):
        return "linkedin", LINKEDIN_URL.format(m[1])
    board = job = None
    if host in _GREENHOUSE_HOSTS and (m := _GREENHOUSE_PATH_RE.match(parts.path)):
        board, job = m[1], m[2]
    elif host == "boards.greenhouse.io" and parts.path == "/embed/job_app":
        query = parse_qs(parts.query)
        board, job = _one(query, "for"), _one(query, "token")
    elif host == "app.careerpuck.com" and (m := _CAREERPUCK_PATH_RE.match(parts.path)):
        board, job = m[1], m[2]
    if board and job and _BOARD_RE.match(board) and _DIGITS_RE.match(job):
        return "greenhouse", GREENHOUSE_URL.format(board, job)
    return None


def _external_apply(code: str) -> str | None:
    """The url parameter of a linkedin.com/jobs/view/externalApply/… link, if http(s)."""
    parts = _https_parts(html.unescape(code).strip())
    if not parts or parts.hostname not in _LINKEDIN_HOSTS or not parts.path.startswith("/jobs/view/externalApply/"):
        return None
    return _web_url(_one(parse_qs(parts.query), "url"))


def parse_linkedin(page: str) -> dict | None:
    """A guest-API job page as a posting, or None when it isn't one."""
    desc = _LI_DESCRIPTION_RE.search(page or "")
    if not desc:
        return None
    # Only LinkedIn's own markup counts: nothing in the description can close
    # the posting or set its apply link.
    outside = page[:desc.start()] + page[desc.end():]
    found = {name: rx.search(outside) for name, rx in _LI_FIELD_RES.items()}
    if not found["company"]:
        found["company"] = _LI_PLAIN_COMPANY_RE.search(outside)
    fields = {name: _text(m[1]) if m else "" for name, m in found.items()}
    if not fields["title"] or not _text(desc[1]):
        return None
    apply = _LI_APPLY_RE.search(outside)
    return {
        **fields,
        "criteria": [f"{_text(h)}: {_text(v)}" for h, v in _LI_CRITERIA_RE.findall(outside)],
        "apply_url": _external_apply(apply[1]) if apply else None,
        "closed": CLOSED_PHRASE in _text(outside).lower(),
        "description": desc[1],
    }


def parse_greenhouse(body: str) -> dict | None:
    """A boards-API job as a posting, or None when it isn't one."""
    try:
        job = json.loads(body)
    except (TypeError, ValueError):
        return None
    if not isinstance(job, dict):
        return None
    title, content = job.get("title"), job.get("content")
    if not isinstance(title, str) or not isinstance(content, str) or not title.strip() or not content.strip():
        return None
    location = job.get("location")
    criteria = [f"Department: {d['name']}" for d in job.get("departments") or []
                if isinstance(d, dict) and isinstance(d.get("name"), str)]
    criteria += [f"{m['name']}: {m['value']}" for m in job.get("metadata") or []
                 if isinstance(m, dict) and isinstance(m.get("name"), str) and isinstance(m.get("value"), str)]
    return {
        "title": _text(title),
        "company": _text(job.get("company_name") or "") if isinstance(job.get("company_name"), str) else "",
        "location": _text(location["name"]) if isinstance(location, dict) and isinstance(location.get("name"), str) else "",
        "criteria": [_text(c) for c in criteria],
        "apply_url": _web_url(job.get("absolute_url")),
        "closed": False,
        # The API escapes the HTML once more.
        "description": html.unescape(content),
    }


class _TextParser(HTMLParser):
    """Visible text with block elements as line breaks and list items as "- "."""
    BLOCKS = {"p", "div", "section", "article", "header", "footer", "ul", "ol", "table", "tr",
              "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "hr", "dl", "dt", "dd"}
    HIDDEN = {"script", "style", "template", "noscript"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden, self.bullet = [], 0, False

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self.hidden += 1
        elif tag == "li":
            self.parts.append("\n")
            self.bullet = True
        elif tag == "br" or tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.hidden:
            return
        # Source line breaks are only whitespace in HTML. The "- " goes before
        # the item's first words, even when they sit in a <p> inside the <li>.
        if self.bullet and data.strip():
            self.parts.append("- ")
            self.bullet = False
        self.parts.append(re.sub(r"\s+", " ", data))


def html_to_text(fragment: str) -> str:
    """Plain text of an HTML fragment, blank-line runs collapsed."""
    parser = _TextParser()
    parser.feed(fragment or "")
    parser.close()
    lines = [" ".join(line.split()) for line in "".join(parser.parts).split("\n")]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
    # A <p> inside each <li> would leave a blank line between list items.
    return re.sub(r"(?m)^(- .*)\n\n(?=- )", r"\1\n", text).strip()


def render(posting: dict, kind: str, source_url: str) -> str:
    """The text file posting-reader gets."""
    description = html_to_text(posting.get("description") or "")[:MAX_DESCRIPTION_CHARS]
    return "\n".join([
        HEADER,
        f"Source: {source_url}",
        f"Title: {posting.get('title') or ''}",
        f"Company: {posting.get('company') or ''}",
        f"Location: {posting.get('location') or ''}",
        f"Details: {'; '.join(posting.get('criteria') or [])}",
        f"Apply URL: {posting.get('apply_url') or 'none'}",
        "",
        "Description:",
        description,
        "",
    ])


def _get_page(url: str, linkedin: bool, get, sleep, out_of_time) -> str | None:
    """The body of a 200 answer, else None. LinkedIn 429s are retried."""
    for wait in (*(RETRY_WAITS_S if linkedin else ()), None):
        try:
            resp = get(url, timeout=20, allow_redirects=False)
        except requests.RequestException:
            return None
        if resp.status_code == 200:
            return resp.text
        if resp.status_code != 429 or wait is None or out_of_time():
            return None
        sleep(wait)
    return None


def _clear(out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.txt"):
        old.unlink()


def fetch_all(items: list[dict], out_dir=PREFETCH_DIR, get=requests.get, sleep=time.sleep,
              clock=time.monotonic) -> tuple[dict[str, str], list[str]]:
    """({item id: path of its text file}, [ids whose LinkedIn page is closed])."""
    out_dir = Path(out_dir).resolve()
    _clear(out_dir)
    start = clock()

    def out_of_time() -> bool:
        return clock() - start > BUDGET_S

    files, closed, seen = {}, [], {}
    failures, linkedin_fetched = 0, False
    for item in items:
        item_id, where = item.get("id") or "", target(item)
        if not where or not _ID_RE.match(item_id):
            continue
        kind, url = where
        if url not in seen:
            linkedin = kind == "linkedin"
            if linkedin and failures >= MAX_FAILURES_IN_A_ROW:
                continue
            if out_of_time():
                break
            if linkedin and linkedin_fetched:
                sleep(DELAY_S)
            page = _get_page(url, linkedin, get, sleep, out_of_time)
            posting = (parse_linkedin if linkedin else parse_greenhouse)(page) if page is not None else None
            if linkedin:
                linkedin_fetched = True
                failures = 0 if posting else failures + 1
            seen[url] = posting
        posting = seen[url]
        if not posting:
            continue
        if posting["closed"]:
            closed.append(item_id)
            continue
        path = out_dir / f"{item_id}.txt"
        path.write_text(render(posting, kind, url), encoding="utf-8")
        files[item_id] = str(path)
    return files, closed
