"""
Remember the postings that came back ❌, so later /internships runs don't
check them again. Used by the verify-postings work list and mark_read.py.

Only a board's own job id is remembered (keys starting with BOARD_PREFIXES,
e.g. "linkedin:4012345678"), and only when the page that was judged is that
id's own page. Text keys ("wellfound.com|software intern acme ...") never
are: an employer can repost the same words for a different term, and a
remembered ❌ would then mark the new posting's email read unchecked. For the
same reason a ❌ is never spread to a posting's merged_keys (another board's
copy, matched on title, company and city only), and Intern Insider ids are
left out altogether: their own page is a sign-in wall, so any verdict on one
was reached on some other page. The caller (work_list.py) says which postings
were judged on their own page.

An entry is a ❌ with why "closed" (the board said it no longer takes
applications; that holds whatever the profile says) or "checked" (a checker
judged it against the filter and profile). A "checked" entry counts only
while profile.md and criteria.md are unchanged (fingerprint), since either
can turn a ❌ into a match, and only for CHECKED_KEEP_DAYS: a checker reads
untrusted pages and can be wrong, so its ❌ shouldn't outlive the usual
30-day window of digests. A later run that checks the posting again and
doesn't get ❌ forgets the entry. Anything malformed in the file is treated as
absent: a lost entry only costs a re-check, while a misread one could mark a
real internship's email read.

work_list.py writes the postings it settled this way to DECIDED_PATH, tied to
the plan's generated_at, with the fingerprint it used and the ids whose ❌
may be remembered; mark_read.py adds the settled ones to its --failed ids.
"""

import hashlib
import json
import os
import tempfile
from collections.abc import Iterable
from datetime import date, timedelta
from pathlib import Path

CLI_DIR = Path(__file__).resolve().parent
CACHE_PATH = CLI_DIR / ".verdict_cache.json"
DECIDED_PATH = CLI_DIR / ".work_decided.json"
PROFILE_PATH = CLI_DIR / "profile.md"
CRITERIA_PATH = CLI_DIR / ".claude/skills/verify-postings/criteria.md"
BOARD_PREFIXES = ("linkedin:", "glassdoor:")
KEEP_DAYS = 180
CHECKED_KEEP_DAYS = 30

_WHYS = ("closed", "checked")


def fingerprint(profile_path: Path = PROFILE_PATH, criteria_path: Path = CRITERIA_PATH) -> str:
    """sha256 over both files; a missing file counts as empty."""
    digest = hashlib.sha256()
    for path in (profile_path, criteria_path):
        try:
            data = Path(path).read_bytes()
        except FileNotFoundError:
            data = b""
        # Length prefix: moving bytes from one file to the other changes the hash.
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def cacheable(key: str) -> bool:
    return isinstance(key, str) and key.startswith(BOARD_PREFIXES)


def _valid_entry(entry: object) -> bool:
    if not isinstance(entry, dict) or entry.get("verdict") != "mismatch":
        return False
    why, fp, day = entry.get("why"), entry.get("fp"), entry.get("date")
    if why not in _WHYS or not isinstance(day, str):
        return False
    if why == "checked" and not isinstance(fp, str):
        return False
    if fp is not None and not isinstance(fp, str):
        return False
    try:
        date.fromisoformat(day)
    except ValueError:
        return False
    return True


def load(path: Path = CACHE_PATH) -> dict:
    """The cache, keeping only well-formed entries; {"entries": {}} on any problem."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {"entries": {}}
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        return {"entries": {}}
    return {"entries": {k: v for k, v in entries.items() if cacheable(k) and _valid_entry(v)}}


def _applies(entry: object, fp: str, today: date) -> bool:
    if not _valid_entry(entry):
        return False
    if entry["why"] == "closed":
        return True
    age = (today - date.fromisoformat(entry["date"])).days
    return entry["fp"] == fp and age <= CHECKED_KEEP_DAYS


def failed_ids(plan: dict, cache: dict, fp: str, today: date | None = None) -> dict[str, str]:
    """{posting id: why} for postings whose own key has a valid entry.

    merged_keys are not looked up: a posting is settled by its own id only.
    """
    today = today or date.today()
    entries = cache.get("entries", {})
    out = {}
    for p in plan.get("postings", []):
        key = p.get("key")
        if cacheable(key) and _applies(entries.get(key), fp, today):
            out[p["id"]] = entries[key]["why"]
    return out


def record(cache: dict, plan: dict, ids: Iterable[str], why: str, fp: str, today: date) -> int:
    """Remember the given postings as ❌, each under its own key only.

    The caller passes only postings judged on their own page. Ids not in the
    plan are ignored, and a "closed" entry is never downgraded to "checked".
    Returns the number of entries written.
    """
    if why not in _WHYS:
        raise ValueError(f"unknown why: {why!r}")
    by_id = {p["id"]: p for p in plan.get("postings", [])}
    entries = cache.setdefault("entries", {})
    written = 0
    for pid in dict.fromkeys(ids):
        posting = by_id.get(pid)
        if posting is None:
            continue
        key = posting.get("key")
        if not cacheable(key):
            continue
        old = entries.get(key)
        if why == "checked" and _valid_entry(old) and old["why"] == "closed":
            continue
        entries[key] = {"verdict": "mismatch", "why": why, "date": today.isoformat(),
                        "fp": None if why == "closed" else fp}
        written += 1
    return written


def forget(cache: dict, plan: dict, ids: Iterable[str]) -> int:
    """Drop the "checked" entry of each given posting's own key: it was checked
    again and didn't come back ❌. Returns the number of entries dropped."""
    by_id = {p["id"]: p for p in plan.get("postings", [])}
    entries = cache.get("entries", {})
    dropped = 0
    for pid in dict.fromkeys(ids):
        key = (by_id.get(pid) or {}).get("key")
        old = entries.get(key) if cacheable(key) else None
        if _valid_entry(old) and old["why"] == "checked":
            del entries[key]
            dropped += 1
    return dropped


def _write_json(data: dict, path: Path) -> None:
    """Write atomically: a crash leaves the old file or the new one, never half."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def save(cache: dict, path: Path = CACHE_PATH, today: date | None = None) -> None:
    """Drop entries older than KEEP_DAYS (and malformed ones), then write."""
    cutoff = (today or date.today()) - timedelta(days=KEEP_DAYS)
    kept = {k: v for k, v in cache.get("entries", {}).items()
            if cacheable(k) and _valid_entry(v) and date.fromisoformat(v["date"]) >= cutoff}
    cache["entries"] = kept
    _write_json({"entries": kept}, path)


def write_decided(plan: dict, failed: dict[str, str], path: Path = DECIDED_PATH,
                  fp: str | None = None, cacheable_ids: Iterable[str] = ()) -> None:
    """What work_list.py settled for this plan: the ❌ postings, the fingerprint
    it judged the cache by, and the ids sent to a checker on their own page
    (the only ones whose ❌ mark_read.py may remember)."""
    _write_json({"generated_at": plan["generated_at"], "fp": fp, "failed": failed,
                 "cacheable": list(cacheable_ids)}, path)


_NO_RUN = {"failed": {}, "fp": None, "cacheable": []}


def read_run(plan: dict, path: Path = DECIDED_PATH) -> dict:
    """{"failed": {posting id: why}, "fp", "cacheable": [ids]} as work_list.py
    wrote it, only if written for this very plan and wholly well-formed; else
    the empty run. Never raises."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return dict(_NO_RUN)
    if not isinstance(data, dict) or "generated_at" not in plan:
        return dict(_NO_RUN)
    stamp, failed = data.get("generated_at"), data.get("failed")
    fp, ids = data.get("fp"), data.get("cacheable", [])
    if isinstance(stamp, bool) or stamp != plan["generated_at"] or not isinstance(failed, dict):
        return dict(_NO_RUN)
    known = {p.get("id") for p in plan.get("postings", [])}
    if not all(pid in known and isinstance(why, str) for pid, why in failed.items()):
        return dict(_NO_RUN)
    if not (fp is None or isinstance(fp, str)) or not isinstance(ids, list) \
            or not all(isinstance(i, str) and i in known for i in ids):
        return dict(_NO_RUN)
    return {"failed": dict(failed), "fp": fp, "cacheable": list(ids)}


def read_decided(plan: dict, path: Path = DECIDED_PATH) -> dict[str, str]:
    """The settled {posting id: why}, only if written for this very plan; else {}."""
    return read_run(plan, path)["failed"]
