"""
Mark read the job-alert emails in which no posting works, per the plan from
plan_postings.py. The only step of the /internships flow that changes Gmail.

    cd cli
    venv/bin/python .claude/skills/verify-postings/mark_read.py --failed p3 p7 [--dry-run] [--no-cache]

An email is marked read only if every one of its postings was skipped by the
planner, is listed in --failed (❌ from a checker), or was settled by
work_list.py for this same plan (cli/.work_decided.json: ❌ in an earlier run,
or a closed LinkedIn posting). Matches, almost-matches, unsure and unchecked
postings keep their emails unread, and so does an email held on its subject.

A real run remembers the --failed postings in cli/.verdict_cache.json (see
verdict_cache.py) before touching Gmail, so later runs don't check them again;
it does so even when there is nothing to mark. Only the postings work_list.py
listed as judged on their own page are remembered, and one of those that was
checked again and is not in --failed is forgotten. If profile.md or
criteria.md changed since work_list.py ran, the ❌ it took from the cache are
not applied and nothing is remembered. A dry run writes nothing.
--no-cache ignores the settled postings and leaves the cache alone. A cache that
can't be written only prints a warning: marking emails read never depends on it.
"""

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path

CLI_DIR = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(CLI_DIR))

from plan_postings import PLAN_PATH  # noqa: E402
from gmail import get_gmail_service, mark_messages_read  # noqa: E402
from rules import CLEAN_INBOX_SENDERS  # noqa: E402
import verdict_cache  # noqa: E402

# A plan describes the inbox at one moment; older than this, re-plan.
PLAN_MAX_AGE_HOURS = 12


def emails_to_mark(plan: dict, failed: set[str]) -> tuple[list[dict], list[tuple[dict, str]]]:
    """(emails to mark read, [(email kept unread, why)])."""
    known = {p["id"] for p in plan["postings"]}
    unknown = failed - known
    if unknown:
        raise ValueError(f"not in the plan: {', '.join(sorted(unknown))}")
    to_mark, kept = [], []
    for e in plan["emails"]:
        if e.get("hold"):
            kept.append((e, e["hold"]))
            continue
        if not any(s in (e.get("from") or "").lower() for s in CLEAN_INBOX_SENDERS):
            kept.append((e, "sender is not a job-alert address"))
            continue
        working = [p for p in e["check"] if p not in failed]
        if working:
            kept.append((e, f"posting(s) {', '.join(working)} not failed"))
        else:
            to_mark.append(e)
    return to_mark, kept


def remember_failed(plan: dict, failed: list[str], cacheable: list[str], fp: str) -> None:
    """Record the checkers' ❌ in the verdict cache, and forget the entry of a
    posting that was checked again without one. Only postings judged on their
    own page (cacheable) count. A failed write only warns."""
    own = set(cacheable)
    try:
        cache = verdict_cache.load(verdict_cache.CACHE_PATH)
        n = verdict_cache.record(cache, plan, [p for p in failed if p in own], "checked", fp, date.today())
        gone = verdict_cache.forget(cache, plan, own - set(failed))
        verdict_cache.save(cache, verdict_cache.CACHE_PATH)
    except OSError as exc:
        print(f"\n  Warning: verdict cache not saved ({type(exc).__name__}); Gmail is unaffected.")
        return
    print(f"\n  Remembered {n} failed posting key(s) for later runs"
          + (f", forgot {gone} that no longer failed." if gone else "."))


def main() -> None:
    parser = argparse.ArgumentParser(description="Mark read the emails whose postings all failed")
    parser.add_argument("--failed", nargs="*", default=[], help="Posting ids that failed in Chrome (❌)")
    parser.add_argument("--plan", default=str(PLAN_PATH), help="Plan file from plan_postings.py")
    parser.add_argument("--dry-run", action="store_true", help="Show what would be marked; change nothing")
    parser.add_argument("--no-cache", action="store_true",
                        help="Ignore the postings work_list.py settled and remember nothing")
    args = parser.parse_args()

    plan = json.loads(Path(args.plan).read_text())
    age_h = (time.time() - plan["generated_at"]) / 3600
    if age_h > PLAN_MAX_AGE_HOURS:
        sys.exit(f"Plan is {age_h:.0f}h old — re-run plan_postings.py first.")
    known = {p["id"] for p in plan["postings"]}
    unknown = set(args.failed) - known
    if unknown:
        sys.exit(f"Refusing: not in the plan: {', '.join(sorted(unknown))}")
    run = verdict_cache.read_run(plan, verdict_cache.DECIDED_PATH)
    fp = verdict_cache.fingerprint(verdict_cache.PROFILE_PATH, verdict_cache.CRITERIA_PATH)
    same_rules = run["fp"] == fp
    decided = {} if args.no_cache else run["failed"]
    if decided and not same_rules:
        # The cached ❌ were judged by rules that have since changed.
        decided = {pid: why for pid, why in decided.items() if why == "closed"}
        print("\n  profile.md or criteria.md changed since work_list.py ran: its cached ❌ are "
              "not applied and nothing is remembered. Run work_list.py again to re-check them.")
    to_mark, kept = emails_to_mark(plan, set(args.failed) | set(decided))

    if decided:
        settled = [p["id"] for p in plan["postings"] if p["id"] in decided]
        print(f"\n  {len(settled)} posting(s) settled by work_list.py (cached or closed): {' '.join(settled)}")
    print(f"\n  {len(to_mark)} email(s) to mark read · {len(kept)} kept unread\n")
    for e, why in kept:
        print(f"  keep  {e['subject'][:70]}\n        ({why})")
    for e in to_mark:
        print(f"  read  {e['subject'][:70]}")
    if not args.dry_run and not args.no_cache and same_rules:
        remember_failed(plan, args.failed, run["cacheable"], fp)
    if args.dry_run or not to_mark:
        print("\n  Gmail not changed." + (" (dry run)" if args.dry_run else ""))
        return

    service = get_gmail_service(write_access=True)
    ids = [e["id"] for e in to_mark]
    mark_messages_read(service, ids)
    print(f"\n  Marked {len(ids)} email(s) read.")


if __name__ == "__main__":
    main()
