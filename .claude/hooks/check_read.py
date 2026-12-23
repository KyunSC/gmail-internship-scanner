"""PreToolUse hook for the Read tool (verify-postings flow).

cli/.prefetch/ holds page text that work_list.py fetched without a browser,
for the posting-reader subagent. So:
- a Read inside cli/.prefetch/ (by anyone) sets the browsing lock
  (browsing_lock.py) when a verify-postings run is active, the same way a
  navigate does in check_url.py: once page text is in a context, Bash in
  that session is limited to mark_read.py. No decision is given, so the
  normal permission rules apply.
- deny: a Read by the posting-reader subagent anywhere else, or with no
  path. Its page text must not steer it into other local files.
- otherwise no decision.

"Inside" is decided on the resolved path (os.path.realpath) and compared by
path components, so a symlink out of cli/.prefetch/ or a sibling such as
cli/.prefetch-x/ doesn't count. That strict test is what the reader is held
to. The lock errs the other way: any path that names ".prefetch", in any
letter case, sets it, since macOS opens CLI/.PREFETCH/p1.txt as the same
file and a needless lock only costs a shell command. Unparseable input gives no output, like
check_bash.py.
"""

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import browsing_lock  # noqa: E402

PREFETCH = browsing_lock.PROJECT / "cli" / ".prefetch"
READER = "posting-reader"


def inside_prefetch(file_path):
    if not file_path:
        return False
    try:
        target = Path(os.path.realpath(file_path))
        root = Path(os.path.realpath(PREFETCH))
    except (OSError, ValueError):
        return False
    return target == root or root in target.parents


def decide(file_path, session=None, agent_type=None):
    inside = inside_prefetch(file_path)
    if inside or ".prefetch" in file_path.casefold():
        browsing_lock.lock_if_run_active(session)
    if inside:
        return None, ""
    if agent_type == READER:
        return "deny", "posting-reader may read only cli/.prefetch/"
    return None, ""


def main():
    try:
        payload = json.load(sys.stdin)
        file_path = str((payload.get("tool_input") or {}).get("file_path") or "")
        session = payload.get("session_id")
        agent_type = payload.get("agent_type")
    except (ValueError, AttributeError):
        return
    decision, reason = decide(file_path.strip(), session, agent_type)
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
