"""PreToolUse hook for Chrome navigate and WebFetch (verify-postings flow).

Reads the hook payload on stdin and answers with a permission decision:
- allow: https URL on a job board / ATS from the verify-postings allowlist
- deny:  Gmail, Google sign-in, Intern Insider's sign-in wall, non-http(s)
- ask:   anything else (e.g. a company's own career site), so you decide;
         in auto or bypass mode this becomes deny, since nobody may be
         watching (the posting then comes back unsure)

It only sees the URL being requested, not where a redirect lands; the agent
still has to check the landing page's domain.

It also sets the browsing lock (browsing_lock.py) when a verify-postings run
is active, so Bash in that session is limited to mark_read.py from then on.
"""

import json
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import browsing_lock  # noqa: E402

# The one allowlist: work_list.py and the generated checker agent files
# (sync_agents.py) read these, so change hosts here only.
BOARDS = (
    "linkedin.com",
    "glassdoor.com",
    "glassdoor.ca",
    "indeed.com",
    "wellfound.com",
    "jobright.ai",
)
ATS = (
    "greenhouse.io",
    "lever.co",
    "ashbyhq.com",
    "myworkdayjobs.com",
    "careerpuck.com",
    "recruitee.com",
)
ALLOW = BOARDS + ATS

DENY = (
    "mail.google.com",
    "gmail.com",
    "accounts.google.com",
    "interninsider.me",
)


def on(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def decide(url):
    if not url:
        return "ask", "no URL in the request"
    if url in ("back", "forward"):
        return "ask", "history navigation lands on an unknown page"
    scheme = re.match(r"([a-z][a-z0-9+.-]*):(?!\d)", url, re.I)
    if scheme and scheme.group(1).lower() not in ("http", "https"):
        return "deny", f"scheme {scheme.group(1)!r} is not http(s)"
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return "deny", "URL could not be parsed"
    if parts.scheme not in ("http", "https"):
        return "deny", f"scheme {parts.scheme!r} is not http(s)"
    if not host:
        return "deny", "URL has no host"
    if on(host, DENY):
        return "deny", f"{host} is blocked for the verify-postings flow"
    if on(host, ALLOW):
        return "allow", f"{host} is on the job-board/ATS allowlist"
    return "ask", f"{host} is not on the allowlist"


# Modes where a person approves each prompt; anywhere else "ask" is denied.
ATTENDED_MODES = ("default", "plan", "acceptEdits")


def main():
    try:
        payload = json.load(sys.stdin)
        url = str((payload.get("tool_input") or {}).get("url") or "").strip()
        mode = str(payload.get("permission_mode") or "")
        session = payload.get("session_id")
    except (ValueError, AttributeError):
        url, mode, session = "", "", None
    browsing_lock.lock_if_run_active(session)
    decision, reason = decide(url)
    if decision == "ask" and mode not in ATTENDED_MODES:
        decision, reason = "deny", f"{reason} (unattended mode {mode!r})"
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                "permissionDecisionReason": reason,
            }
        },
        sys.stdout,
    )


if __name__ == "__main__":
    main()
