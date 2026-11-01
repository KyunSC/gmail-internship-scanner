"""
Split the postings to check into small checker batches, so the /internships
main session never has to read the whole plan (it can be over 1 MB).

    cd cli
    venv/bin/python .claude/skills/verify-postings/work_list.py [--strict]

Reads .postings_plan.json and .github_new.json, merges GitHub listings into
the Gmail postings they repeat, vets every link, and writes .work_batches.jsonl:
one batch per line, so line N is batch N and the main session can read one
batch at a time. Prints a short summary, the merges, and the postings that are
❓ without being opened (no link, Intern Insider sign-in wall, or, with
--strict, a host off the allowlist).

Gmail has priority: a GitHub listing whose identity matches exactly one Gmail
posting is not checked on its own, and its URL is used only when the Gmail
posting's link can't be opened. A listing matching several Gmail postings can't
be pinned to one, so it stays a posting of its own.

Read-only: changes nothing in Gmail and marks nothing seen.
"""

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

CLI_DIR = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(CLI_DIR))

from scanner import SIGN_IN_WALL_HOSTS, listing_identities  # noqa: E402

PLAN_PATH = CLI_DIR / ".postings_plan.json"
GITHUB_PATH = CLI_DIR / ".github_new.json"
OUT_PATH = CLI_DIR / ".work_batches.jsonl"

# Same list as the skill's Guardrails.
ALLOW = (
    "linkedin.com", "glassdoor.com", "glassdoor.ca", "indeed.com",
    "wellfound.com", "jobright.ai", "greenhouse.io", "lever.co",
    "ashbyhq.com", "myworkdayjobs.com", "careerpuck.com",
)


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def on(host: str, domains) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def unopenable(link: str, strict: bool) -> str | None:
    """Why a checker can't open this link, or None if it can."""
    host = host_of(link)
    if not link:
        return "no link"
    if on(host, SIGN_IN_WALL_HOSTS):
        return "Intern Insider sign-in wall"
    if not host or (strict and not on(host, ALLOW)):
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


def main() -> None:
    ap = argparse.ArgumentParser(description="Split postings into checker batches")
    ap.add_argument("--strict", action="store_true",
                    help="Mark off-allowlist hosts ❓ instead of batching them (auto mode)")
    ap.add_argument("--chrome-size", type=int, default=4, help="Postings per Chrome checker")
    ap.add_argument("--linkedin-size", type=int, default=8, help="Postings per LinkedIn checker")
    args = ap.parse_args()

    plan = json.loads(PLAN_PATH.read_text())
    github = json.loads(GITHUB_PATH.read_text()) if GITHUB_PATH.exists() else []

    linkedin, chrome, unsure, merges = classify(plan, github, args.strict)

    batches = (
        [{"agent": "linkedin-fetcher", "items": b} for b in chunks(linkedin, args.linkedin_size)]
        + [{"agent": "posting-checker-chrome", "items": b}
           for b in chunks(interleave(chrome), args.chrome_size)]
    )
    with OUT_PATH.open("w") as f:
        for n, b in enumerate(batches, 1):
            f.write(json.dumps({"batch": n, **b}, separators=(",", ":")) + "\n")

    n_li = sum(b["agent"] == "linkedin-fetcher" for b in batches)
    print(f"{len(linkedin) + len(chrome) + len(unsure)} postings: {len(linkedin)} LinkedIn, "
          f"{len(chrome)} Chrome, {len(unsure)} ❓ without opening, "
          f"{len(merges)} GitHub merged into Gmail")
    print(f"{len(batches)} batches in {OUT_PATH.name}: lines 1-{n_li} linkedin-fetcher, "
          f"lines {n_li + 1}-{len(batches)} posting-checker-chrome (line N = batch N)")
    for gid, pid, link_used in merges:
        print(f"{gid} merged into {pid} (Gmail wins)" + (", GitHub link used" if link_used else ""))
    if unsure:
        print("❓ without opening:")
        for pid, why in unsure:
            print(f"  {pid}: {why}")


if __name__ == "__main__":
    try:
        main()
    except FileNotFoundError as exc:
        sys.exit(f"Missing {exc.filename}: run plan_postings.py first.")
