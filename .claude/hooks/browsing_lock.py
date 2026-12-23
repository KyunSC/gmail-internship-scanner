"""Per-session lock that stops shell commands once a verify-postings run
starts browsing.

check_url.py sets it on the first navigate/WebFetch while the plan from
plan_postings.py is fresh, and check_read.py on the first Read of a
prefetched page-text file in cli/.prefetch/. check_bash.py then allows only mark_read.py in
that Claude Code session until the real mark_read.py run clears it, or it
expires. Other sessions aren't affected.

Subagents (the posting checkers) report their parent's session id, so their
page loads lock the session that started them. If a hook gets no usable
session id, the lock is written as "_all" and blocks every session, so a
missing id can't switch the guard off.

To unlock by hand, delete cli/.browsing_locks/ yourself (Claude can't, by
design).
"""

import re
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
LOCK_DIR = PROJECT / "cli" / ".browsing_locks"
PLAN = PROJECT / "cli" / ".postings_plan.json"
ALL = "_all"

PLAN_FRESH = 12 * 3600  # same window mark_read.py accepts a plan for
LOCK_TTL = 3 * 3600


def _age(path):
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return None


def _key(session_id):
    sid = str(session_id or "")
    return sid if re.fullmatch(r"[A-Za-z0-9-]{8,128}", sid) else ALL


def _active(name):
    age = _age(LOCK_DIR / name)
    return age is not None and age < LOCK_TTL


def is_locked(session_id):
    return _active(_key(session_id)) or _active(ALL)


def lock_if_run_active(session_id):
    plan_age = _age(PLAN)
    if plan_age is None or plan_age >= PLAN_FRESH:
        return
    key = _key(session_id)
    if _active(key):
        return
    try:
        LOCK_DIR.mkdir(exist_ok=True)
        for old in LOCK_DIR.iterdir():  # tidy up expired locks
            if not _active(old.name):
                old.unlink(missing_ok=True)
        (LOCK_DIR / key).touch()
    except OSError:
        pass


def clear(session_id):
    try:
        (LOCK_DIR / _key(session_id)).unlink(missing_ok=True)
    except OSError:
        pass
