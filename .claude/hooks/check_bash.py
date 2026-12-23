"""Bash hooks for the verify-postings flow.

PreToolUse (no arguments):
- deny: while this session's browsing lock is set (its run has started
  reading pages), anything but a plain mark_read.py command. This enforces
  the skill's "no shell commands after the first checker starts" rule, so text
  injected by a page can't reach the shell.
- deny: any command that names token.json or credentials.json, except the
  scope-names one-liner the skill runs in pre-flight. The Read deny rules in
  settings.json don't cover shell commands.
- ask:  mark_read.py without --dry-run (it marks emails read), auto mode
  included.
- otherwise no decision, so the normal permission rules apply.

PostToolUse (--post): clears this session's browsing lock after the real
mark_read.py run, which ends the flow.

The secrets check matches text, so it is a backstop; the lock is the real
guard during a run.
"""

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import browsing_lock  # noqa: E402

SCOPE_CHECK = (
    "venv/bin/python -c \"import json;print(json.load(open('token.json'))"
    ".get('scopes'))\""
)

SECRET = re.compile(r"token\.json|credentials\.json|client_secret", re.I)

# A bare mark_read.py call: optional `cd cli && `, then only flags and
# posting ids. No pipes, redirects, `;`, `$()` or other shell syntax.
MARK_READ = re.compile(
    r"(?:cd (?:\S*/)?cli && )?venv/bin/python "
    r"\.claude/skills/verify-postings/mark_read\.py(?: (?:--[a-z-]+|[gp]\d+))*"
)


def is_real_mark_read(cmd):
    return bool(MARK_READ.fullmatch(cmd)) and "--dry-run" not in cmd


def decide(command, session=None):
    cmd = command.strip()
    if browsing_lock.is_locked(session) and not MARK_READ.fullmatch(cmd):
        return "deny", (
            "verify-postings run in progress: only mark_read.py may run until "
            "it finishes. To unlock by hand, the user deletes cli/.browsing_locks/."
        )
    if cmd in (SCOPE_CHECK, "cd cli && " + SCOPE_CHECK):
        return None, ""
    if SECRET.search(cmd):
        return "deny", "commands that touch token.json/credentials.json are blocked"
    if "mark_read.py" in cmd and "--dry-run" not in cmd:
        return "ask", "mark_read.py changes Gmail; confirm the --failed ids"
    return None, ""


def main():
    try:
        payload = json.load(sys.stdin)
        command = str((payload.get("tool_input") or {}).get("command") or "")
        session = payload.get("session_id")
    except (ValueError, AttributeError):
        return
    if "--post" in sys.argv[1:]:
        if is_real_mark_read(command.strip()):
            browsing_lock.clear(session)
        return
    decision, reason = decide(command, session)
    if decision is None:
        return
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
