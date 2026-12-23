"""
Split the postings to check into small checker batches, so the /internships
main session never has to read the whole plan (it can be over 1 MB).

    cd cli
    venv/bin/python .claude/skills/verify-postings/work_list.py [--strict] [--no-cache] [--no-prefetch]

Reads .postings_plan.json and .github_new.json, merges GitHub listings into
the Gmail postings they repeat, vets every link, and writes .work_batches.jsonl:
one batch per line, so line N is batch N and the main session can read one
batch at a time. Batches go posting-reader first, then linkedin-fetcher, then
posting-checker-chrome. Prints counts, the line range of each agent, the
merges, and the postings that are settled or ❓ without being opened (no
link, Intern Insider sign-in wall, or, with --strict, a host off the
allowlist). It prints ids and counts only, never page or email text.

Refuses to run while the checker files in .claude/agents/ differ from their
templates (sync_agents.py rebuilds them), so the batches never go to agents
that judge by an older filter or allowlist.

Postings settled here never reach a checker:
- cached: a posting whose board job id came back ❌ in an earlier run
  (verdict_cache.py); --no-cache ignores the cache.
- closed: a prefetched LinkedIn page that no longer accepts applications.
  Gmail ones are remembered in .verdict_cache.json.
Both go to .work_decided.json, written on every run for this plan, which
mark_read.py adds to its --failed ids.

Prefetch (prefetch.py) saves the text of LinkedIn and Greenhouse postings to
.prefetch/<id>.txt for the posting-reader agent, which reads the file instead
of loading the page; anything it can't fetch stays with linkedin-fetcher or
Chrome. --no-prefetch skips it but still clears old files.

An Intern Insider posting with no other copy is looked up on LinkedIn's public
job search (linkedin_lookup.py) and, if exactly one job there is the same,
goes to the LinkedIn checker under its own id. Lookup and prefetch take up to
about 5 minutes each when there are many; --no-lookup skips the lookup.

Gmail has priority: a GitHub listing whose identity matches exactly one Gmail
posting is not checked on its own, and its URL is used only when the Gmail
posting's link can't be opened. A listing matching several Gmail postings can't
be pinned to one, so it stays a posting of its own.

Changes nothing in Gmail and marks nothing seen. The lookup sends LinkedIn only
a posting's title, company and city; the prefetch sends only job ids.
"""

import argparse
import json
import re
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

SKILL_DIR = Path(__file__).resolve().parent
CLI_DIR = SKILL_DIR.parents[2]
sys.path.insert(0, str(CLI_DIR))
sys.path.insert(0, str(SKILL_DIR))

from plan_postings import PLAN_PATH  # noqa: E402
from digests import listing_identities  # noqa: E402
from linkedin_lookup import find_jobs  # noqa: E402
from rules import SIGN_IN_WALL_HOSTS, host_on  # noqa: E402
import prefetch  # noqa: E402
import sync_agents  # noqa: E402
import verdict_cache  # noqa: E402

GITHUB_PATH = CLI_DIR / ".github_new.json"
OUT_PATH = CLI_DIR / ".work_batches.jsonl"
PREFETCH_DIR = prefetch.PREFETCH_DIR
AGENTS_DIR = sync_agents.AGENTS_DIR
SIGN_IN_WALL = "Intern Insider sign-in wall"
READER, FETCHER, CHROME = "posting-reader", "linkedin-fetcher", "posting-checker-chrome"

# The hook's list (.claude/hooks/check_url.py), so the two can't drift.
ALLOW = sync_agents.load_hosts()[2]

_LINKEDIN_KEY_RE = re.compile(r"^linkedin:(\d+)$")


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def unopenable(link: str, strict: bool) -> str | None:
    """Why a checker can't open this link, or None if it can."""
    host = host_of(link)
    if not link:
        return "no link"
    if host_on(host, SIGN_IN_WALL_HOSTS):
        return SIGN_IN_WALL
    if not host or (strict and not host_on(host, ALLOW)):
        return f"off-list domain {host or '?'}"
    return None


def interleave(items: list[dict]) -> list[dict]:
    """Round-robin by site, so parallel checkers don't all hit one site."""
    by_site = defaultdict(list)
    for it in items:
        by_site[".".join(host_of(it["link"]).split(".")[-2:])].append(it)
    queues = list(by_site.values())
    out = []
    while any(queues):
        for q in queues:
            if q:
                out.append(q.pop(0))
    return out


def chunks(items: list, size: int) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def merge_github(postings: list[dict], github: list[dict]) -> tuple[list[dict], dict]:
    """(GitHub items that stay, {Gmail id: [(GitHub id, url) merged into it]}).
    GitHub ids are positions in .github_new.json, so they don't shift."""
    by_identity = defaultdict(set)
    for p in postings:
        if p.get("identity"):
            by_identity[p["identity"]].add(p["id"])
    kept, merged = [], defaultdict(list)
    for n, g in enumerate(github, 1):
        gid, url = f"g{n}", g.get("url") or ""
        identities = listing_identities(g.get("company") or "", g.get("title") or "",
                                        g.get("locations") or [])
        hits = {pid for i in identities for pid in by_identity.get(i, ())}
        if len(hits) == 1:
            merged[hits.pop()].append((gid, url))
        else:
            kept.append({"id": gid, "key": "github", "link": url})
    return kept, merged


def classify(plan: dict, github: list[dict], strict: bool) -> tuple[list, list, list, list]:
    """(LinkedIn items, Chrome items, [(id, why ❓)], [(GitHub id, Gmail id,
    whether its link is the one to open)])."""
    kept, merged = merge_github(plan["postings"], github)
    borrowed = set()
    linkedin, chrome, unsure = [], [], []
    for p in plan["postings"]:
        links = p.get("links") or []
        pid, key, link = p["id"], p.get("key") or "", links[0]["url"] if links else ""
        if key.startswith("linkedin:"):
            linkedin.append({"id": pid, "key": key})
            continue
        why = unopenable(link, strict)
        if why:
            fallback = next((m for m in merged.get(pid, []) if not unopenable(m[1], strict)), None)
            if fallback is None:
                unsure.append((pid, why))
                continue
            borrowed.add(fallback[0])
            link = fallback[1]
        chrome.append({"id": pid, "key": key, "link": link})
    for it in kept:
        why = unopenable(it["link"], strict)
        if why:
            unsure.append((it["id"], why))
        else:
            chrome.append(it)
    merges = sorted(((gid, pid, gid in borrowed) for pid, ms in merged.items() for gid, _ in ms),
                    key=lambda m: int(m[0][1:]))
    return linkedin, chrome, unsure, merges


def drop(ids, linkedin: list[dict], chrome: list[dict],
         unsure: list[tuple[str, str]]) -> tuple[list, list, list]:
    """The three lists without the given posting ids."""
    ids = set(ids)
    return ([it for it in linkedin if it["id"] not in ids],
            [it for it in chrome if it["id"] not in ids],
            [(pid, why) for pid, why in unsure if pid not in ids])


def cached_failures(plan: dict, fp: str) -> dict[str, str]:
    """{posting id: why} for postings that came back ❌ in an earlier run."""
    return verdict_cache.failed_ids(plan, verdict_cache.load(verdict_cache.CACHE_PATH), fp)


def look_up(plan: dict, linkedin: list[dict], unsure: list[tuple[str, str]]) -> tuple[list, list, list[str]]:
    """Move sign-in-wall postings with a LinkedIn copy to the LinkedIn items.
    (LinkedIn items, [(id, why ❓)], lines to print)."""
    walled = {pid for pid, why in unsure if why == SIGN_IN_WALL}
    if not walled:
        return linkedin, unsure, []
    found, unanswered = find_jobs([p for p in plan["postings"] if p["id"] in walled])
    planned = {it["key"]: it["id"] for it in linkedin}
    linkedin = linkedin + [{"id": pid, "key": f"linkedin:{job}"} for pid, job in found.items()]
    left = [(pid, why + (", LinkedIn didn't answer" if pid in unanswered else
                         ", no exact LinkedIn match" if pid in walled else ""))
            for pid, why in unsure if pid not in found]
    lines = [f"{pid} found on LinkedIn (linkedin:{job})"
             + (f", same job as {planned[f'linkedin:{job}']}" if f"linkedin:{job}" in planned else "")
             for pid, job in found.items()]
    return linkedin, left, lines


def reader_link(item: dict) -> str:
    """The posting's page for people: LinkedIn's job view, else its own link."""
    m = _LINKEDIN_KEY_RE.match(item.get("key") or "")
    return f"https://www.linkedin.com/jobs/view/{m[1]}/" if m else item.get("link") or ""


def prefetch_postings(linkedin: list[dict], chrome: list[dict]) -> tuple[list, list, list, list[str]]:
    """(posting-reader items, LinkedIn items left, Chrome items left, closed ids).

    Chrome items go first: Greenhouse answers at once, while LinkedIn is paced,
    and the prefetch stops at its time budget.
    """
    items = chrome + linkedin
    files, closed = prefetch.fetch_all(items, PREFETCH_DIR)
    reader = [{"id": it["id"], "key": it["key"], "file": files[it["id"]], "link": reader_link(it)}
              for it in items if it["id"] in files]
    linkedin, chrome, _ = drop(set(files) | set(closed), linkedin, chrome, [])
    return reader, linkedin, chrome, closed


def own_page_ids(plan: dict, items: list[dict]) -> set[str]:
    """Ids of the items whose page is their plan key's own: a LinkedIn job
    fetched by its own id, or a Glassdoor posting opened by its own link. A
    borrowed GitHub link, or a LinkedIn job found by the Intern Insider lookup,
    is the same job only by title, company and city, so its verdict settles
    this run but is never remembered (see verdict_cache.py)."""
    by_id = {p["id"]: p for p in plan["postings"]}
    own = set()
    for it in items:
        p = by_id.get(it["id"])
        key = (p or {}).get("key") or ""
        if key.startswith("linkedin:") and it.get("key") == key:
            own.add(it["id"])
        elif key.startswith("glassdoor:") and p.get("links") and it.get("link") == p["links"][0]["url"]:
            own.add(it["id"])
    return own


def remember_closed(plan: dict, ids: list[str], fp: str) -> None:
    """Record closed Gmail postings in the verdict cache; a failed write only warns."""
    try:
        cache = verdict_cache.load(verdict_cache.CACHE_PATH)
        verdict_cache.record(cache, plan, ids, "closed", fp, date.today())
        verdict_cache.save(cache, verdict_cache.CACHE_PATH)
    except OSError as exc:
        print(f"Warning: verdict cache not saved ({type(exc).__name__}); closed postings are still settled.")


def check_agents() -> None:
    """Exit if a checker file in .claude/agents/ differs from its template."""
    names = sync_agents.stale(AGENTS_DIR)
    if names:
        sys.exit(f"Agent files are out of date ({', '.join(names)}): run "
                 "venv/bin/python .claude/skills/verify-postings/sync_agents.py, then work_list.py again.")


def line_ranges(batches: list[dict]) -> str:
    """'lines 1-2 posting-reader, line 3 linkedin-fetcher, ...' (agents without batches left out)."""
    parts, start = [], 1
    for agent in (READER, FETCHER, CHROME):
        n = sum(b["agent"] == agent for b in batches)
        if n:
            end = start + n - 1
            parts.append(f"line {start} {agent}" if n == 1 else f"lines {start}-{end} {agent}")
            start = end + 1
    return ", ".join(parts)


def load_plan() -> dict:
    try:
        return json.loads(PLAN_PATH.read_text())
    except FileNotFoundError:
        sys.exit(f"Missing {PLAN_PATH}: run plan_postings.py first.")


def main() -> None:
    ap = argparse.ArgumentParser(description="Split postings into checker batches")
    ap.add_argument("--strict", action="store_true",
                    help="Mark off-allowlist hosts ❓ instead of batching them (auto mode)")
    ap.add_argument("--no-lookup", action="store_true",
                    help="Don't look Intern Insider postings up on LinkedIn")
    ap.add_argument("--no-cache", action="store_true",
                    help="Check postings that came back ❌ in earlier runs again")
    ap.add_argument("--no-prefetch", action="store_true",
                    help="Don't fetch LinkedIn/Greenhouse postings for posting-reader")
    ap.add_argument("--chrome-size", type=int, default=4, help="Postings per Chrome checker")
    ap.add_argument("--linkedin-size", type=int, default=8, help="Postings per LinkedIn checker")
    ap.add_argument("--reader-size", type=int, default=8, help="Postings per posting-reader")
    args = ap.parse_args()

    check_agents()
    plan = load_plan()
    github = json.loads(GITHUB_PATH.read_text()) if GITHUB_PATH.exists() else []
    fp = verdict_cache.fingerprint(verdict_cache.PROFILE_PATH, verdict_cache.CRITERIA_PATH)

    linkedin, chrome, unsure, merges = classify(plan, github, args.strict)

    cached = {} if args.no_cache else cached_failures(plan, fp)
    linkedin, chrome, unsure = drop(cached, linkedin, chrome, unsure)

    looked_up = []
    if not args.no_lookup:
        linkedin, unsure, looked_up = look_up(plan, linkedin, unsure)

    own = own_page_ids(plan, linkedin + chrome)
    reader, closed = [], []
    if args.no_prefetch:
        prefetch.fetch_all([], PREFETCH_DIR)  # only clears old files
    else:
        reader, linkedin, chrome, closed = prefetch_postings(linkedin, chrome)
    closed_gmail = [pid for pid in closed if pid.startswith("p")]
    closed_own = [pid for pid in closed_gmail if pid in own]
    if closed_own:
        remember_closed(plan, closed_own, fp)
    verdict_cache.write_decided(plan, {**cached, **{pid: "closed" for pid in closed_gmail}},
                                verdict_cache.DECIDED_PATH, fp=fp,
                                cacheable_ids=sorted(own - set(closed), key=lambda i: int(i[1:])))

    batches = (
        [{"agent": READER, "items": b} for b in chunks(reader, args.reader_size)]
        + [{"agent": FETCHER, "items": b} for b in chunks(linkedin, args.linkedin_size)]
        + [{"agent": CHROME, "items": b} for b in chunks(interleave(chrome), args.chrome_size)]
    )
    with OUT_PATH.open("w") as f:
        for n, b in enumerate(batches, 1):
            f.write(json.dumps({"batch": n, **b}, separators=(",", ":")) + "\n")

    total = len(reader) + len(linkedin) + len(chrome) + len(cached) + len(closed) + len(unsure)
    print(f"{total} postings: {len(reader)} reader, {len(linkedin)} LinkedIn, {len(chrome)} Chrome, "
          f"{len(cached)} cached ❌, {len(closed)} closed ❌, {len(unsure)} ❓ without opening, "
          f"{len(merges)} GitHub merged into Gmail")
    ranges = line_ranges(batches)
    print(f"{len(batches)} batches in {OUT_PATH.name}" + (f": {ranges} (line N = batch N)" if ranges else ""))
    if cached:
        print(f"cached ❌ (not re-checked): {' '.join(cached)}")
    if closed:
        print(f"closed ❌ (LinkedIn: no longer accepting applications): {' '.join(closed)}")
    for gid, pid, link_used in merges:
        print(f"{gid} merged into {pid} (Gmail wins)" + (", GitHub link used" if link_used else ""))
    for line in looked_up:
        print(line)
    if unsure:
        print("❓ without opening:")
        for pid, why in unsure:
            print(f"  {pid}: {why}")


if __name__ == "__main__":
    main()
