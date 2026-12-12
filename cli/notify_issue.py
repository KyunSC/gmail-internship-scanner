#!/usr/bin/env python3
"""
Turn the postings github_watcher.py exported with -o into a GitHub issue body.

Used by .github/workflows/github-watcher.yml, which opens the issue and
assigns it to the repo owner, so GitHub emails them. Prints the issue title
and writes the body (Markdown) to the second path. Writes nothing when there
are no postings.

  python notify_issue.py .github_new.json issue.md
"""

import json
import sys
from datetime import datetime, timezone

BODY_LIMIT = 60000  # GitHub rejects issue bodies over 65536 characters


def _term_note(listing: dict) -> str:
    terms = [t for t in listing.get("terms") or [] if t and t != "N/A"]
    return ", ".join(terms) if terms else "term not stated"


def _posted(listing: dict) -> str:
    ts = listing.get("date_posted") or 0
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%b %d") if ts else "date unknown"


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ").strip()


def build_body(listings: list[dict]) -> str:
    lines = ["| Company | Role | Location | Term | Posted |", "|---|---|---|---|---|"]
    note = "\nWinter/Fall postings are excluded; the term isn't checked on the posting page."
    for i, l in enumerate(listings):
        where = "; ".join(l.get("locations") or []) or "not stated"
        row = (f"| {_cell(l['company'])} | [{_cell(l['title'])}]({l['url']}) | {_cell(where)} "
               f"| {_cell(_term_note(l))} | {_posted(l)} |")
        if sum(len(x) + 1 for x in lines) + len(row) > BODY_LIMIT:
            note = f"\n…and {len(listings) - i} more not shown." + note
            break
        lines.append(row)
    return "\n".join(lines) + "\n" + note + "\n"


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    with open(sys.argv[1]) as f:
        listings = json.load(f)
    if not listings:
        return 0
    with open(sys.argv[2], "w") as f:
        f.write(build_body(listings))
    count = len(listings)
    today = datetime.now(timezone.utc).strftime("%b %d")
    print(f"{count} new internship posting{'s' if count != 1 else ''} ({today})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
