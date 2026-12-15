"""
Find the LinkedIn copy of an Intern Insider posting, whose own link ends on a
sign-in wall. Used by the verify-postings work list.

Searches LinkedIn's public (signed-out) job search for the card's own words and
accepts a result only when title, company and city all agree. A wrong match
lets one ❌ mark a real internship read, while a missed one only leaves the
posting ❓, so every doubtful case is a miss:
- several LinkedIn jobs match (one title posted twice, e.g. for two terms);
- two postings match the same LinkedIn job;
- the LinkedIn title adds anything but the target term ("…, 8 Months");
- the LinkedIn job is over MAX_AGE_DAYS old (last year's posting).

Sends LinkedIn only the posting's title, company and city. Page text is never
returned or printed, only numeric job ids.
"""

import html
import re
import time
from collections import Counter
from datetime import date, timedelta

import requests

from digests import location_city, normalize_key_part, posting_name

SEARCH_URL = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
MAX_AGE_DAYS = 90
# LinkedIn answers about half of all searches with 429, however far apart they
# are (tested 2026-12-15), so a few steady retries beat one long wait.
DELAY_S = 6
RETRY_WAITS_S = (6, 6, 6, 6, 6)
MAX_FAILURES_IN_A_ROW = 3
BUDGET_S = 240

# "<title> <company> <city>, Ontario, Canada[ • <city>, …]": everything up to
# the first city. Nothing marks where the company ends.
_CARD_HEAD_RE = re.compile(
    r"(?P<head>[^•]+?),\s*(?:ontario|qu[eé]bec|british columbia|alberta|manitoba|saskatchewan"
    r"|nova scotia|new brunswick|newfoundland(?: and labrador)?|prince edward island)"
    r",\s*canada\b", re.IGNORECASE)

_JOB_ID_RE = re.compile(r"urn:li:jobPosting:(\d+)")
_FIELD_RES = {
    "title": re.compile(r'base-search-card__title[^>]*>(.*?)</h3', re.DOTALL),
    "company": re.compile(r'base-search-card__subtitle[^>]*>(.*?)</h4', re.DOTALL),
    "location": re.compile(r'job-search-card__location[^>]*>(.*?)</span', re.DOTALL),
    "posted": re.compile(r'<time[^>]*\bdatetime="(\d{4}-\d{2}-\d{2})"'),
}


def card_head(text: str) -> str | None:
    """"<title> <company> <city>" of an Intern Insider card, or None when its
    first location isn't a Canadian city."""
    m = _CARD_HEAD_RE.match(" ".join((text or "").split()))
    return m["head"] if m else None


def parse_results(page: str) -> list[dict]:
    """The search page's job cards; one missing any field is left out."""
    jobs = []
    for card in re.split(r"<li\b", page)[1:]:
        job_id = _JOB_ID_RE.search(card)
        found = {name: rx.search(card) for name, rx in _FIELD_RES.items()}
        if job_id and all(found.values()):
            jobs.append({"id": job_id.group(1),
                         **{name: " ".join(html.unescape(re.sub(r"<[^>]+>", " ", m.group(1))).split())
                            for name, m in found.items()}})
    return jobs


def same_job(head: str, job: dict) -> bool:
    """Whether a LinkedIn job is the card's: its city must end the head, and
    its title and company must be exactly what is left."""
    city, words = location_city(job["location"]), normalize_key_part(head)
    if not city or not words.endswith(f" {city}"):
        return False
    return posting_name(words[:-len(city)]) == posting_name(f"{job['title']} {job['company']}")


def match_job(head: str, jobs: list[dict], today: date) -> str | None:
    """The id of the one recent LinkedIn job that is this card, else None."""
    oldest = (today - timedelta(days=MAX_AGE_DAYS)).isoformat()
    ids = {j["id"] for j in jobs if j["posted"] >= oldest and same_job(head, j)}
    return ids.pop() if len(ids) == 1 else None


def search(head: str, sleep=time.sleep) -> list[dict] | None:
    """Public search results for a card, or None if LinkedIn wouldn't answer."""
    for wait in (*RETRY_WAITS_S, None):
        try:
            resp = requests.get(SEARCH_URL, timeout=20, allow_redirects=False,
                                params={"keywords": head, "location": "Canada", "start": 0})
        except requests.RequestException:
            return None
        if resp.status_code == 200:
            return parse_results(resp.text)
        if resp.status_code != 429 or wait is None:
            return None
        sleep(wait)
    return None


def find_jobs(postings: list[dict], today: date | None = None, sleep=time.sleep,
              clock=time.monotonic) -> tuple[dict[str, str], list[str]]:
    """({posting id: LinkedIn job id}, [ids LinkedIn never answered for])."""
    today = today or date.today()
    heads = [(p["id"], head) for p in postings if (head := card_head(p.get("text") or ""))]
    # Two postings with the same words could only match the same job.
    times = Counter(head for _, head in heads)
    heads = [(pid, head) for pid, head in heads if times[head] == 1]
    found, unanswered, failures, start = {}, [], 0, clock()
    for n, (pid, head) in enumerate(heads):
        if failures >= MAX_FAILURES_IN_A_ROW or clock() - start > BUDGET_S:
            unanswered += [i for i, _ in heads[n:]]
            break
        if n:
            sleep(DELAY_S)
        jobs = search(head, sleep)
        if jobs is None:
            failures += 1
            unanswered.append(pid)
            continue
        failures = 0
        job_id = match_job(head, jobs, today)
        if job_id:
            found[pid] = job_id
    times = Counter(found.values())
    return {pid: j for pid, j in found.items() if times[j] == 1}, unanswered
