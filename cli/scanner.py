"""
Internship Scanner - Local Gmail + Ollama
Scans your Gmail for internship/co-op opportunities and analyzes them locally.
No email data leaves your machine (except to/from Google's servers, where it already lives).
"""

import json
import os
import sys
import argparse
from collections import Counter
from datetime import datetime
from pathlib import Path

import requests

import gmail
from digests import (
    RULE_DROP_NO_SIGNAL,
    RULE_DROP_TERM,
    all_intern_listings_excluded,
    dedupe_kept_ids,
    has_internship_signal,
    qualifying_listing_keys,
    rule_drop_reason,
)
from gmail import (
    aggregator_query,
    get_gmail_service,
    list_message_ids,
    mark_messages_read,
    run_gmail_search,
    write_json_atomic,
)
from rules import (
    BOLD, DIM, RESET,
    SEEN_CACHE_MAX,
    export_json,
    is_aggregator,
    subject_hold,
)

# Persisted snapshot of scans. Used by --from-cache so cleanup can skip the
# multi-minute LLM analysis, and as the "seen" set so each scan skips emails it
# already analyzed and focuses on new arrivals. Accumulated across runs.
CACHE_PATH = Path(__file__).parent / ".last_scan.json"
# Default export target for analysis results (the web dashboard reads this).
# Cleared alongside CACHE_PATH by --clear-cache.
RESULTS_PATH = Path(__file__).parent / ".last_results.json"

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen3.5:9b")
DEBUG = False

# Bodies are kept whole so the rule filters see every listing; only the text
# sent to the LLM is cut to this length (see _analyze_batch).
BODY_MAX_CHARS = 5000

# ── Ollama Analysis ─────────────────────────────────────────────────────────

def canonical_model_name(name: str) -> str:
    """Keep repository and quantization exact; an omitted tag means latest."""
    return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"


def check_ollama():
    """Verify Ollama is running and the model is available."""
    try:
        r = requests.get(f"{OLLAMA_URL}/api/tags", timeout=5)
        r.raise_for_status()
        models = [m["name"] for m in r.json().get("models", [])]
        available = any(canonical_model_name(OLLAMA_MODEL) == canonical_model_name(m)
                        for m in models)
        if not available:
            print(f"\n[!] Model '{OLLAMA_MODEL}' not found. Available models:")
            for m in models:
                print(f"    - {m}")
            print(f"\n    Run: ollama pull {OLLAMA_MODEL}")
            sys.exit(1)
        return True
    except requests.ConnectionError:
        print(f"\n[ERROR] Cannot connect to Ollama at {OLLAMA_URL}")
        print("Make sure Ollama is running: ollama serve")
        sys.exit(1)
    except requests.RequestException as e:
        # Timeouts, HTTP errors and non-JSON replies: Ollama answered badly or not at all.
        print(f"\n[ERROR] Ollama check failed at {OLLAMA_URL}/api/tags: {e}")
        sys.exit(1)


def _estimate_ctx_size(prompt: str, num_predict: int) -> int:
    """Pick the smallest power-of-2 num_ctx that fits this request, with a floor
    of 2048. Token count is estimated at ~3 chars/token (conservative for BPE).
    Bucketing to powers of 2 keeps Ollama from reloading the model between
    similar-sized requests — a reload only happens when the bucket changes.
    KV cache scales linearly with num_ctx, so a 4096-bucket request uses half
    the VRAM of an 8192-bucket request."""
    needed = len(prompt) // 3 + num_predict + 256  # 256 = safety margin
    bucket = 2048
    while bucket < needed:
        bucket *= 2
    return bucket


_PROMPT_QUOTE_FIXES = str.maketrans({
    "“": '"', "”": '"', "‘": "'", "’": "'",
})


def _sanitize_for_prompt(s: str) -> str:
    # Qwen3.5 emits ASCII " in place of curly " inside JSON strings, which
    # closes the string early and breaks the response. Normalize the lookalikes
    # before they reach the model.
    return s.translate(_PROMPT_QUOTE_FIXES) if s else s


PROMPT_DEFAULT = """You are analyzing a student's inbox for internship and job-related emails.

CLASSIFICATION PRIORITY:
- Combine signals from the SUBJECT, BODY, and SENDER. No single field is decisive on
  its own. Strong signals: subject keywords (intern/co-op/stage/student), body content
  describing a student role, sender being a recruiter or career address. Research,
  R&D, researcher, and research-assistant roles (including French equivalents such
  as recherche, chercheur/chercheuse, and assistant/auxiliaire de recherche) count
  as relevant technical fields when they are explicitly internships/student roles.
- For job-alert digest emails (LinkedIn, Glassdoor, Jobright, Wellfound), scan the ENTIRE body for
  any internship/co-op/stage/student listing, including research/R&D internships, that
  is located in Canada — not just the headline. Surface the email if ANY listing
  in it qualifies, even if it appears in a recommendations section.

For each email, determine if it is one of:
- Internship / co-op / stage / stagiaire job postings (STUDENT positions only)
- Recruiter outreach or hiring manager contact about an internship
- Application confirmations or status updates for an internship application
- Interview invitations or follow-ups for an internship

STRICT RULES — these MUST be followed:
1. ONLY include actual internship/co-op/stage/stagiaire/student positions. At least ONE
   of the following signals must apply:
   (a) Subject mentions "intern", "internship", "stage", "stagiaire", "co-op", "coop",
       or "student"
   (b) Body clearly describes a student/intern/co-op position
   (c) The email is recruiter outreach or application status for an internship from
       a company or career address
   If NONE of these signals apply, EXCLUDE.
2. EXCLUDE all full-time roles, including "junior", "senior", "mid-level", "lead",
   "associate", "engineer", "developer", "analyst", or "specialist" positions when they
   are NOT explicitly labeled as an internship.
3. Application confirmations, recruiter messages, and status updates from companies
   directly (e.g. PCL, WSP, Staples, Indeed Apply confirmations) about YOUR internship
   applications ARE relevant and should be included.
4. IGNORE newsletters, promotional emails, Quora digests, and unrelated content.
5. LOCATION — only include job LISTINGS located in Canada (any province or city,
   e.g. Montreal, Toronto, Ottawa, Vancouver, Calgary, Waterloo), including remote
   listings open to Canada. EXCLUDE listings located outside Canada (USA, Europe,
   etc.) and remote listings restricted to another country. EXCEPTION: application
   confirmations, recruiter outreach, interview invitations, and status updates about
   the user's OWN applications are always relevant — never drop those for location.
6. EXCLUDE QA/testing-focused roles, even if they are internships or co-ops:
   QA Engineer, QA Analyst, Quality Assurance, Software Tester, Automation Tester,
   Test Engineer, Testing Intern, and SDET. Automation Engineer roles are relevant
   unless the listing is explicitly QA/testing-focused.

OUTPUT FORMAT — return a JSON object with EXACTLY this shape:
{{
  "results": [
    {{
      "email_index": <integer index from the email block>,
      "subject": "<copy the subject verbatim>",
      "from": "<copy the from verbatim>",
      "date": "<copy the date verbatim>",
      "company": "<extract the hiring company name from THIS email's body — do not invent>",
      "category": "internship",
      "summary": "<short summary of THIS email only>",
      "action_items": ["..."],
      "priority": "high"
    }}
  ]
}}

CRITICAL: Each result must reflect the corresponding email's content. Do NOT mix
information across emails in the batch. Do NOT use placeholder/example values
verbatim. If you cannot determine the company from the email body, set company to null.

Use EXACTLY these field names — do NOT rename "results" to "jobs"/"emails", and do NOT
rename "subject" to "job_title". Keep the field names verbatim.

Allowed values for "category": "internship", "recruiter", "confirmation", "reply", "status".
Allowed values for "priority": "high", "medium", "low".

If NO emails in this batch are relevant, return: {{"results": []}}

Emails:
{email_text}"""


PROMPT_TIGHT = """Classify emails for a student's internship search. For each email decide whether \
it relates to an internship / co-op / stage / stagiaire / student role — the listing itself, \
recruiter outreach, application confirmations, status updates, or interview messages.

Research, R&D, researcher, and research-assistant roles count as relevant technical fields \
when explicitly labeled as internships/student roles. This includes French equivalents such \
as recherche, chercheur/chercheuse, and assistant/auxiliaire de recherche.

INCLUDE only if at least one applies:
- Subject contains intern, internship, stage, stagiaire, co-op, coop, or student
- Body clearly describes a student / intern / co-op position
- Recruiter or career-address message about an internship application
For digest emails (LinkedIn, Glassdoor, Jobright, Wellfound), scan the FULL body — include if ANY \
listing is an internship that is located in Canada, even if buried in recommendations.

LOCATION: include a listing only if it is located in Canada (any province or city, e.g. \
Montreal, Toronto, Ottawa, Vancouver, Calgary), including remote listings open to Canada; \
exclude listings outside Canada (USA, Europe, etc.) and remote listings restricted to another \
country. \
Application confirmations, recruiter outreach, and interview invites about the user's own \
applications are kept regardless of location.

EXCLUDE: full-time roles ("junior", "senior", "mid-level", "lead", "associate", "engineer", \
"developer", "analyst", "specialist") when not explicitly labeled as an internship; \
QA/testing-focused roles such as QA Engineer, QA Analyst, Quality Assurance, Software \
Tester, Automation Tester, Test Engineer, Testing Intern, or SDET; newsletters; promos; \
Quora digests. Automation Engineer roles are relevant unless explicitly QA/testing-focused.

Return ONLY this JSON, fields verbatim:
{{"results": [{{"email_index": <int from the block>, "subject": "<verbatim>", \
"from": "<verbatim>", "date": "<verbatim>", \
"company": "<from THIS email's body, or null>", \
"category": "internship|recruiter|confirmation|reply|status", \
"summary": "<this email only>", "action_items": ["..."], \
"priority": "high|medium|low"}}]}}

Each result must reflect its own email — do not mix content across the batch. \
Do not rename "results" or "subject". If nothing matches, return {{"results": []}}.

Emails:
{email_text}"""


def _analyze_batch(
    emails: list[dict],
    offset: int,
    temperature: float = 0.0,
    prompt_template: str = PROMPT_DEFAULT,
) -> list[dict]:
    """Analyze a single batch of emails. offset is the 1-based index of emails[0].

    temperature=0 is the deterministic baseline. Non-zero gives sampling diversity,
    used by the 2nd LLM pass to surface borderline emails the deterministic pass
    missed (e.g. buried internships in aggregator digests).

    prompt_template must contain the literal "{email_text}" placeholder. Swap it
    to A/B different prompt phrasings against the same email set.
    """
    email_text = ""
    for i, e in enumerate(emails):
        email_text += f"\n--- Email {offset + i} ---\n"
        email_text += f"Subject: {_sanitize_for_prompt(e['subject'])}\n"
        email_text += f"From: {_sanitize_for_prompt(e['from'])}\n"
        email_text += f"Date: {e['date']}\n"
        body = e.get('body', '')
        if len(body) > BODY_MAX_CHARS:
            body = body[:BODY_MAX_CHARS] + " …[truncated]"
        email_text += f"Body: {_sanitize_for_prompt(body)}\n"

    prompt = prompt_template.format(email_text=email_text)

    r = requests.post(
        f"{OLLAMA_URL}/api/generate",
        json={
            "model": OLLAMA_MODEL,
            "prompt": prompt,
            "stream": False,
            "format": "json",
            # Qwen3 family routes content into a <think> block by default, leaving
            # the actual response empty. Disable thinking so the JSON arrives.
            # Non-Qwen3 models that don't support this field ignore it harmlessly.
            "think": False,
            "options": {
                "temperature": temperature,
                "num_predict": 4096,
                "num_ctx": _estimate_ctx_size(prompt, 4096),
            },
        },
        timeout=180,
    )
    r.raise_for_status()
    response = r.json()
    if not isinstance(response, dict) or not isinstance(response.get("response"), str):
        raise ValueError("Missing model response")
    raw = response["response"].strip()
    if DEBUG:
        print(f"\n  ----- RAW LLM RESPONSE (emails {offset}-{offset + len(emails) - 1}) -----")
        print(f"  {raw}")
        print(f"  ----- END RAW -----\n")
    parsed = json.loads(raw)
    items = _extract_results_array(parsed)
    # Normalize field names that the model sometimes invents
    if any(not isinstance(item, dict) or not any(k in item for k in ("email_index", "index", "subject", "job_title")) for item in items):
        raise ValueError("Malformed classification item")
    normalized = [_normalize_result(item) for item in items]
    for item in normalized:
        idx = item.get("email_index")
        if not (isinstance(idx, int) and offset <= idx < offset + len(emails)):
            matches = [offset + i for i, e in enumerate(emails) if e["subject"] == item.get("subject")]
            if len(matches) != 1:
                raise ValueError("Classification does not identify an input email")
            item["email_index"] = matches[0]
    return normalized


def _extract_results_array(parsed) -> list:
    """Find the array of results regardless of which top-level key the model chose."""
    if isinstance(parsed, list):
        return parsed
    if not isinstance(parsed, dict):
        raise ValueError("Missing classification results array")
    # Common keys the model might pick
    for key in ("results", "jobs", "emails", "items", "data", "matches"):
        val = parsed.get(key)
        if isinstance(val, list):
            return val
    # Fall back: any list value in the dict
    for val in parsed.values():
        if isinstance(val, list) and val and isinstance(val[0], dict):
            return val
    # Maybe the model returned a single object instead of an array
    if any(k in parsed for k in ("subject", "job_title", "email_index")):
        return [parsed]
    raise ValueError("Missing classification results array")


VALID_CATEGORIES = {"internship", "recruiter", "confirmation", "reply", "status"}
VALID_PRIORITIES = {"high", "medium", "low"}


def _normalize_result(item: dict) -> dict:
    """Map common alternative field names to the canonical ones."""
    if not isinstance(item, dict):
        return {}
    aliases = {
        "subject": ("subject", "job_title", "title", "headline"),
        "from": ("from", "sender", "source"),
        "company": ("company", "employer", "organization"),
        "category": ("category", "type", "kind"),
        "summary": ("summary", "description", "details"),
        "action_items": ("action_items", "actions", "next_steps", "todos"),
        "priority": ("priority", "importance"),
        "email_index": ("email_index", "index", "id", "number"),
        "date": ("date", "received"),
    }
    out: dict = {}
    for canonical, alts in aliases.items():
        for a in alts:
            if a in item and item[a] is not None:
                out[canonical] = item[a]
                break
    # Validate category and priority; coerce unknown values to defaults
    cat = str(out.get("category", "")).lower()
    out["category"] = cat if cat in VALID_CATEGORIES else "internship"
    pri = str(out.get("priority", "")).lower()
    out["priority"] = pri if pri in VALID_PRIORITIES else "medium"
    out.setdefault("action_items", [])
    out.setdefault("summary", "")
    out.setdefault("company", None)
    return out


BATCH_SIZE = 1
# Each batch is sent to the LLM with these per-pass temperatures and the
# per-batch results are unioned (first-pass wins on conflicts). Pass 1 at
# temperature 0 is the deterministic baseline; later passes at a small
# temperature add sampling diversity to surface borderline emails (buried
# internships in aggregator digests, in particular) the baseline missed.
# Length is the most passes a batch gets: a later pass runs only while some
# email in the batch is still unflagged, since it can't change a flagged one.
LLM_PASS_TEMPERATURES = (0.0, 0.5)


class AnalysisResults(list):
    """List-compatible results with explicit completion status for every email."""
    def __init__(self, results=(), successful_ids=(), failed_ids=()):
        super().__init__(results)
        self.successful_ids = set(successful_ids)
        self.failed_ids = set(failed_ids)


def analyze_with_ollama(
    emails: list[dict],
    prompt_template: str = PROMPT_DEFAULT,
    prefilter: bool = True,
) -> AnalysisResults:
    """Send email metadata to Ollama for classification and summarization in batches.

    prefilter=True runs the keyword/term rules before the LLM, so only plausible
    emails cost a model call — the right trade-off for a normal scan. Pass
    prefilter=False to send every email to the LLM regardless of what the rules
    think; compare.py needs this so the LLM arm is genuinely independent of the
    rule arm rather than a subset of it.

    Completion status is per email. One that any pass flagged is successful even
    if another pass on its batch failed: later passes only add results, so a
    failure can't take the flag back. One that no pass flagged is successful
    ("evaluated, not an internship") only if every pass ran without error;
    otherwise it goes to failed_ids, because cleanup may mark a successfully
    evaluated, unflagged email read.
    """
    if not emails:
        return AnalysisResults()

    input_ids = {e["id"] for e in emails}
    failed_ids = set()
    if prefilter:
        reasons = [rule_drop_reason(e) for e in emails]
        filtered_in = [e for e, reason in zip(emails, reasons) if reason is None]
        dropped_no_signal = reasons.count(RULE_DROP_NO_SIGNAL)
        dropped_term = reasons.count(RULE_DROP_TERM)
        if dropped_no_signal:
            print(f"  Pre-filtered {dropped_no_signal} email(s) with no internship signal")
        if dropped_term:
            print(f"  Pre-filtered {dropped_term} email(s) where every listing is Winter/Fall")
    else:
        filtered_in = emails
        print(f"  Pre-filter disabled — sending all {len(emails)} email(s) to the LLM")
    # Stable batching: sort by Gmail message ID so batch composition doesn't shift
    # when a new email arrives between runs (Gmail returns most-recent-first, which
    # shifts every existing email down by one when something new lands).
    emails = sorted(filtered_in, key=lambda e: e.get("id", ""))

    if not emails:
        return AnalysisResults(successful_ids=input_ids)

    results: list[dict] = []
    total_batches = (len(emails) + BATCH_SIZE - 1) // BATCH_SIZE
    n_passes = len(LLM_PASS_TEMPERATURES)

    for b in range(total_batches):
        start = b * BATCH_SIZE
        end = min(start + BATCH_SIZE, len(emails))
        batch = emails[start:end]
        # Union LLM_PASS_TEMPERATURES passes of the same batch. Dedupe by
        # email_index inside the batch so we don't double-count emails both passes
        # flagged; results that only one pass produced (the recall win) are kept.
        batch_combined: list[dict] = []
        seen_in_batch: set[int] = set()
        batch_failed = False
        for p, temp in enumerate(LLM_PASS_TEMPERATURES):
            # Every email already has a result, and the first one wins, so
            # another pass could add nothing.
            if len(seen_in_batch) == len(batch):
                break
            pass_label = f" pass {p+1}/{n_passes} (t={temp})" if n_passes > 1 else ""
            print(f"  Batch {b+1}/{total_batches} (emails {start+1}-{end}){pass_label}...")
            try:
                pass_results = _analyze_batch(
                    batch, offset=start + 1, temperature=temp,
                    prompt_template=prompt_template,
                )
            except (ValueError, TypeError, KeyError) as e:
                print(f"  [!] Batch {b+1}{pass_label} parse failed, skipping: {e}")
                batch_failed = True
                continue
            except requests.RequestException as e:
                print(f"  [!] Batch {b+1}{pass_label} request failed, skipping: {e}")
                batch_failed = True
                continue
            for r in pass_results:
                idx = r["email_index"]
                if idx in seen_in_batch:
                    continue
                seen_in_batch.add(idx)
                batch_combined.append(r)
        results.extend(batch_combined)
        if batch_failed:
            # A failed pass leaves only the unflagged emails unknown; never
            # report those as evaluated, or cleanup could mark them read.
            failed_ids.update(e["id"] for i, e in enumerate(batch, start + 1)
                              if i not in seen_in_batch)

    # Safety filters
    filtered = []
    dropped_aggregator = 0
    dropped_term = 0
    for r in results:
        # Filter against the REAL sender/body, not whatever the LLM rewrote them
        # as. _analyze_batch guarantees email_index names an email in its batch,
        # and the per-batch dedupe above leaves at most one result per email.
        original = emails[r["email_index"] - 1]

        # Replace LLM-rewritten fields with the originals
        r["from"] = original.get("from", "")
        r["subject"] = original.get("subject", "")
        r["date"] = original.get("date", "")
        r["id"] = original.get("id", "")

        # Validate company against the email — null it out if the LLM hallucinated.
        company = r.get("company")
        if isinstance(company, str) and company.strip():
            haystack = " ".join([
                original.get("body", ""),
                original.get("subject", ""),
                original.get("from", ""),
            ]).lower()
            if company.strip().lower() not in haystack:
                r["company"] = None

        sender = r["from"]
        subject = r["subject"]
        body = original.get("body", "")

        # Drop only if there's no internship signal anywhere — subject, body, or sender.
        # Aggregators (Glassdoor, LinkedIn, Jobright) get the strictest application of
        # this since they spam digests; other senders pass through to the next filters.
        if is_aggregator(sender) and not has_internship_signal(subject, body, sender):
            dropped_aggregator += 1
            continue

        # Per-listing off-target-term exclusion (body only — subject is
        # intentionally not checked). For digest aggregators the body is split
        # into individual job listings; we drop the email only if EVERY intern
        # listing explicitly names a Winter or Fall term. A digest with one
        # termless or Summer 2027 intern still passes.
        if all_intern_listings_excluded(sender, body, subject):
            dropped_term += 1
            continue

        filtered.append(r)

    if dropped_aggregator:
        print(f"  Filtered out {dropped_aggregator} aggregator email(s) without internship keywords")
    if dropped_term:
        print(f"  Filtered out {dropped_term} email(s) where every listing is Winter/Fall")

    if failed_ids:
        print(f"  [!] {len(failed_ids)} email(s) failed analysis; left unchanged and eligible for retry")
    return AnalysisResults(filtered, input_ids - failed_ids, failed_ids)


def rule_based_analyze(emails: list[dict]) -> list[dict]:
    """Fast path: full-body keyword classification without the LLM. Returns
    result dicts shaped to match analyze_with_ollama's output so display, cache,
    and cleanup downstream all work unchanged. Comparable accuracy to the LLM
    when every body containing an internship keyword is genuinely an internship
    listing; loses the LLM's ability to spot footer-boilerplate false positives
    and gives no per-email summaries.
    """
    out: list[dict] = []
    dropped_no_signal = 0
    dropped_term = 0
    for e in emails:
        reason = rule_drop_reason(e)
        if reason == RULE_DROP_NO_SIGNAL:
            dropped_no_signal += 1
            continue
        if reason == RULE_DROP_TERM:
            dropped_term += 1
            continue
        out.append({
            "id": e.get("id", ""),
            "subject": e.get("subject", ""),
            "from": e.get("from", ""),
            "date": e.get("date", ""),
            "company": None,
            "category": "internship",
            "summary": "(rule-based match — full-body keyword filter)",
            "action_items": [],
            "priority": "medium",
        })
    if dropped_no_signal:
        print(f"  Dropped {dropped_no_signal} email(s) with no internship signal")
    if dropped_term:
        print(f"  Dropped {dropped_term} email(s) where every listing is Winter/Fall")
    return out


# ── Display ─────────────────────────────────────────────────────────────────

CATEGORY_COLORS = {
    "internship": "\033[32m",    # green
    "recruiter": "\033[35m",     # magenta
    "confirmation": "\033[34m",  # blue
    "reply": "\033[33m",         # yellow
    "status": "\033[37m",        # white
}

CATEGORY_LABELS = {
    "internship": "INTERNSHIP",
    "recruiter": "RECRUITER",
    "confirmation": "APP CONFIRM",
    "reply": "REPLY/FOLLOW-UP",
    "status": "STATUS UPDATE",
}


def display_results(results: list[dict]):
    """Pretty-print results to terminal."""
    if not results:
        print("\n  No internship-related emails found.\n")
        return

    # Sort by priority
    priority_order = {"high": 0, "medium": 1, "low": 2}
    results.sort(key=lambda x: priority_order.get(x.get("priority", "low"), 2))

    print(f"\n{'='*70}")
    print(f"  Found {len(results)} relevant email(s)")
    print(f"{'='*70}\n")

    for r in results:
        cat = r.get("category", "status")
        color = CATEGORY_COLORS.get(cat, "")
        label = CATEGORY_LABELS.get(cat, cat.upper())
        priority = r.get("priority", "")
        pri_marker = " !!" if priority == "high" else " !" if priority == "medium" else ""

        print(f"  {color}[{label}]{RESET}{BOLD}{pri_marker}{RESET}")
        print(f"  {BOLD}{r.get('subject', 'No subject')}{RESET}")
        print(f"  {DIM}From: {r.get('from', 'unknown')}{RESET}")
        print(f"  {DIM}Date: {r.get('date', '')}{RESET}")
        if r.get("company"):
            print(f"  {DIM}Company: {r['company']}{RESET}")
        print(f"  {r.get('summary', '')}")
        if r.get("action_items"):
            print(f"  {color}Action items:{RESET}")
            for item in r["action_items"]:
                print(f"    -> {item}")
        print()

    # Summary by category
    print(f"{'='*70}")
    print("  Summary:")
    cats = Counter(r.get("category") for r in results)
    for cat, count in cats.most_common():
        color = CATEGORY_COLORS.get(cat, "")
        label = CATEGORY_LABELS.get(cat, cat)
        print(f"    {color}{label}: {count}{RESET}")
    print(f"{'='*70}\n")


# ── Scan cache ──────────────────────────────────────────────────────────────

def save_scan_cache(emails: list[dict], results: list[dict], merge: bool = True, failed_ids=()) -> dict:
    """Persist this scan and return the resulting cache payload.

    We only store header-level fields (no bodies) to keep the file small and
    avoid leaking content on disk. The cache serves two purposes: --from-cache
    reads it to re-run cleanup without the LLM, and the next scan reads its
    `emails` ids as the "seen" set so it can skip what it already analyzed.

    merge=True (default) accumulates this run's emails/kept_ids into the existing
    cache so the seen set grows across runs. The email list is capped at
    SEEN_CACHE_MAX, dropping the oldest records first; kept_ids are pruned to ids
    still present in that capped set so they stay bounded too.

    listing_keys maps each kept id to its qualifying_listing_keys (null when it
    can't be deduped), computed here while bodies are still in hand; cleanup
    uses them to keep only the newest unread copy of a repeated listing."""
    successful_ids = getattr(results, "successful_ids", {e["id"] for e in emails})
    failed_ids = set(failed_ids) | getattr(results, "failed_ids", set())
    emails = [e for e in emails if e["id"] in successful_ids]
    emails_min = [
        {"id": e.get("id", ""), "subject": e.get("subject", ""),
         "from": e.get("from", ""), "date": e.get("date", "")}
        for e in emails if e.get("id")
    ]
    kept_ids = [r.get("id") for r in results if r.get("id") in successful_ids]
    by_email_id = {e["id"]: e for e in emails}
    listing_keys = {
        eid: qualifying_listing_keys(by_email_id[eid].get("from", ""),
                                     by_email_id[eid].get("body", ""),
                                     by_email_id[eid].get("subject", ""))
        for eid in kept_ids if eid in by_email_id
    }

    existing = (load_scan_cache() or {}) if merge else {}
    prev_emails = existing.get("emails", []) or []
    prev_kept = [eid for eid in existing.get("kept_ids", []) if eid not in successful_ids]
    prev_keys = {eid: keys for eid, keys in (existing.get("listing_keys") or {}).items()
                 if eid not in successful_ids}
    retry_ids = (set(existing.get("failed_ids", [])) | failed_ids) - successful_ids

    # Merge emails by id, preserving order (oldest first) so the cap drops the
    # oldest. A re-seen id keeps its slot but refreshes its stored metadata.
    by_id: dict[str, dict] = {}
    order: list[str] = []
    for e in prev_emails + emails_min:
        eid = e.get("id")
        if not eid:
            continue
        if eid not in by_id:
            order.append(eid)
        by_id[eid] = e
    merged_emails = [by_id[eid] for eid in order]
    if len(merged_emails) > SEEN_CACHE_MAX:
        merged_emails = merged_emails[-SEEN_CACHE_MAX:]

    live_ids = {e["id"] for e in merged_emails}
    merged_kept = [eid for eid in dict.fromkeys(prev_kept + kept_ids) if eid in live_ids]
    merged_keys = {eid: keys for eid, keys in {**prev_keys, **listing_keys}.items()
                   if eid in live_ids}

    payload = {
        "scan_time": datetime.now().isoformat(timespec="seconds"),
        "emails": merged_emails,
        "kept_ids": merged_kept,
        "listing_keys": merged_keys,
        "failed_ids": sorted(retry_ids),
    }
    write_json_atomic(CACHE_PATH, payload)
    return payload


def load_scan_cache() -> dict | None:
    if not CACHE_PATH.exists():
        return None
    try:
        return json.loads(CACHE_PATH.read_text())
    except (json.JSONDecodeError, OSError):
        return None


def seen_email_ids(cache: dict | None) -> set[str]:
    """Ids a previous scan analyzed successfully; failed ones are retried."""
    cache = cache or {}
    return {e.get("id") for e in cache.get("emails", []) if e.get("id")} - set(cache.get("failed_ids", []))


def cached_emails_by_id(cache: dict | None) -> dict[str, dict]:
    """The scan cache's header records keyed by id (clean_inbox's email_cache)."""
    return {e["id"]: e for e in (cache or {}).get("emails", []) if e.get("id")}


def clear_scan_cache() -> list[str]:
    """Delete the persisted scan cache, exported results and downloaded digests
    so the next run re-analyzes every email from scratch. Returns the names of
    files removed."""
    removed = []
    for p in (CACHE_PATH, RESULTS_PATH, gmail.MESSAGE_CACHE_PATH):
        if p.exists():
            p.unlink()
            removed.append(p.name)
    return removed


def add_clear_cache_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--clear-cache",
        action="store_true",
        help="Delete the scan cache (.last_scan.json), exported results "
             "(.last_results.json) and downloaded digests (.message_cache.json), "
             "then exit. The next run re-analyzes every email from scratch.",
    )


def run_clear_cache() -> None:
    removed = clear_scan_cache()
    if removed:
        print(f"Cleared cache: {', '.join(removed)}")
    else:
        print("Cache already empty — nothing to clear.")


# ── Inbox cleanup ───────────────────────────────────────────────────────────

def clean_inbox(service, days: int = 30,
                apply: bool = False, email_cache: dict | None = None,
                keep_ids: set[str] | None = None,
                evaluated_ids: set[str] | None = None, from_cache: bool = False,
                failed_ids: set[str] | None = None,
                listing_keys: dict | None = None):
    """Mark unread emails from job-aggregator senders as read IF they're not in
    the scanner's results. Aggregator emails the scanner surfaced stay unread.

    email_cache: optional dict mapping message-id -> email dict (from run_gmail_search),
    used to skip individual metadata API calls for already-fetched emails.

    evaluated_ids: only successful classifications from the current scan may be
    cleaned normally. Missing/failed/unfetched messages are left untouched.
    from_cache: explicit opt-in to broader cleanup using cached keep decisions
    and subject safety checks. This trades freshness for speed; failed_ids are
    still excluded. Broad cleanup does not count as a completed analysis.
    keep_ids: message ids the scanner surfaced; these stay unread.
    listing_keys: message-id -> qualifying_listing_keys, from the scan cache.
    A kept email whose listings all appear in a newer kept email is marked read
    instead (subject safety net and the gates above still apply). Ids without
    keys are never treated as duplicates.

    Returns emails actually marked read (empty for dry runs).
    """
    query = aggregator_query(days)

    print(f"\n{BOLD}Inbox cleanup{RESET}")
    print(f"  Querying unread aggregator emails: {query[:80]}…")

    cache = email_cache or {}

    candidates = list_message_ids(service, query)
    keep_ids = keep_ids or set()

    # Collect header info for every candidate first: duplicate detection needs
    # the dates of all kept candidates before any single one can be decided.
    infos: list[dict] = []
    cache_hits = 0
    for msg_id in candidates:
        if msg_id in (failed_ids or set()):
            continue
        if not from_cache and msg_id not in (evaluated_ids or set()):
            continue
        # All candidates here are from known aggregator senders (the query
        # restricts to CLEAN_INBOX_SENDERS), so we trust the standard "surfaced
        # + subject safety net" rules even for new arrivals that weren't in the
        # cached scan. The risk — a buried internship in a new digest with no
        # intern keyword in the subject — only matters when --from-cache is
        # used, and that path explicitly trades freshness for speed.
        if msg_id in cache:
            cached = cache[msg_id]
            sender_raw = cached.get("from", "")
            date_raw = cached.get("date", "")
            subject = cached.get("subject", "(no subject)")
            cache_hits += 1
        else:
            msg = service.users().messages().get(
                userId="me", id=msg_id, format="metadata",
                metadataHeaders=["From", "Subject", "Date"],
            ).execute(num_retries=3)
            headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}
            sender_raw = headers.get("From", "")
            date_raw = headers.get("Date", "")
            subject = headers.get("Subject", "(no subject)")

        infos.append({"id": msg_id, "from": sender_raw, "subject": subject,
                      "date": date_raw, "in_keep": msg_id in keep_ids})

    # A kept email whose qualifying listings all appear in a newer kept email
    # is a duplicate. Owners are drawn only from kept candidates, so the copy
    # that stays unread is always one this run leaves alone.
    kept_infos = {i["id"]: i for i in infos if i["in_keep"]}
    duplicates = dedupe_kept_ids(
        kept_infos, listing_keys or {}, {eid: i["date"] for eid, i in kept_infos.items()})

    to_mark: list[dict] = []
    kept_count = 0
    kept_subject_safety = 0
    for info in infos:
        msg_id, subject = info["id"], info["subject"]
        if info["in_keep"] and msg_id not in duplicates:
            kept_count += 1
            continue
        if subject_hold(subject):
            kept_subject_safety += 1
            continue
        entry = {"id": msg_id, "from": info["from"], "subject": subject, "date": info["date"]}
        if msg_id in duplicates:
            entry["newer_copy"] = kept_infos[duplicates[msg_id]]["subject"]
        to_mark.append(entry)

    n_dupes = sum(1 for m in to_mark if "newer_copy" in m)
    cache_note = f", {cache_hits} from cache" if cache_hits else ""
    print(f"  Found {len(candidates)} unread aggregator email(s){cache_note}; keeping {kept_count} (scanner-surfaced) "
          f"+ {kept_subject_safety} (subject mentions internship); {n_dupes} duplicate(s) of a newer email; "
          f"{len(to_mark)} to mark as read.\n")

    if not to_mark:
        print("  Nothing to mark.\n")
        return []

    for m in to_mark:
        print(f"  • {m['subject'][:70]}")
        if "newer_copy" in m:
            print(f"      {DIM}(duplicate listing, newer copy kept: {m['newer_copy'][:60]}){RESET}")
        print(f"      {DIM}from {m['from']}  ·  {m['date']}{RESET}")

    if not apply:
        print(f"\n  {DIM}(Dry run — re-run with --apply to mark these {len(to_mark)} emails as read){RESET}\n")
        return []

    print(f"\n  Marking {len(to_mark)} email(s) as read…")
    mark_messages_read(service, [m["id"] for m in to_mark])
    print(f"  Marked {len(to_mark)} email(s) as read\n")
    return to_mark


# ── Main ────────────────────────────────────────────────────────────────────

def main():
    global OLLAMA_MODEL, DEBUG
    parser = argparse.ArgumentParser(
        description="Scan Gmail for internship opportunities using a local LLM."
    )
    parser.add_argument(
        "-k", "--keyword",
        type=str, default="",
        help="Search keyword (e.g. 'EXFO' or 'software intern Montreal')"
    )
    parser.add_argument(
        "-d", "--days",
        type=int, default=30,
        help="How many days back to scan (default: 30)"
    )
    parser.add_argument(
        "-m", "--model",
        type=str, default=None,
        help=f"Ollama model to use (default: {OLLAMA_MODEL})"
    )
    parser.add_argument(
        "-o", "--output",
        type=str, default=None,
        help="Export results to JSON file"
    )
    parser.add_argument(
        "-n", "--max-emails",
        type=int, default=100,
        help="Max emails to fetch per query (default: 100)"
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Scan all emails (default: unread only)"
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print raw LLM response for each batch"
    )
    parser.add_argument(
        "--clean-inbox",
        action="store_true",
        help="After analysis, list unread aggregator emails (Glassdoor/LinkedIn/Jobright/ZipRecruiter/Indeed) "
             "without internship content as read. Dry-run unless --apply is also given.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="With --clean-inbox, actually mark the emails as read (otherwise dry-run only).",
    )
    parser.add_argument(
        "--from-cache",
        action="store_true",
        help="Skip the LLM scan and run --clean-inbox against the cached scan results "
             "from the previous run. ~1 second vs ~5 minutes. Requires --clean-inbox.",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="Use rule-based full-body keyword filter instead of the LLM. ~100x faster "
             "but no per-email summary. Useful for cleanup runs.",
    )
    parser.add_argument(
        "--rescan",
        action="store_true",
        help="Re-analyze emails already in the cache instead of skipping them. By "
             "default each run skips emails seen in a previous scan and only analyzes "
             "new arrivals.",
    )
    add_clear_cache_argument(parser)
    args = parser.parse_args()

    if args.clear_cache:
        run_clear_cache()
        return

    if args.model:
        OLLAMA_MODEL = args.model
    DEBUG = args.debug

    print(f"\n{BOLD}Internship Scanner{RESET}")
    if args.fast:
        print(f"{DIM}Rule-based analysis (no LLM){RESET}\n")
    else:
        print(f"{DIM}Local analysis with {OLLAMA_MODEL} via Ollama{RESET}\n")

    # --from-cache short-circuit: skip Ollama + Gmail search entirely and just
    # run the cleanup against the persisted scan from the previous run.
    if args.from_cache:
        if not args.clean_inbox:
            print("[!] --from-cache requires --clean-inbox.")
            sys.exit(1)
        cached = load_scan_cache()
        if cached is None:
            print(f"[!] No scan cache at {CACHE_PATH.name}. Run scanner.py without --from-cache first.")
            sys.exit(1)
        print(f"Using cached scan from {cached.get('scan_time', '?')}")
        print("Connecting to Gmail...")
        service = get_gmail_service(write_access=True)
        clean_inbox(
            service, days=args.days, apply=args.apply, email_cache=cached_emails_by_id(cached),
            keep_ids=set(cached.get("kept_ids", [])), from_cache=True, failed_ids=set(cached.get("failed_ids", [])),
            listing_keys=cached.get("listing_keys", {}),
        )
        return

    # Check Ollama (unless --fast, which skips the LLM entirely)
    if not args.fast:
        print("[1/3] Checking Ollama...")
        check_ollama()
        print(f"  Using model: {OLLAMA_MODEL}")

    # Gmail auth (request modify scope only when needed)
    step = "[1/2]" if args.fast else "[2/3]"
    print(f"{step} Connecting to Gmail...")
    service = get_gmail_service(write_access=args.clean_inbox)

    # Search
    scope = "all emails" if args.all else "unread only"
    if args.keyword:
        print(f"  Keyword search: '{args.keyword}' ({scope})")
    else:
        print(f"  Scanning last {args.days} days ({scope})")

    # Skip emails already analyzed in a previous run so each scan focuses on new
    # arrivals, and don't download them either. The cache accumulates every
    # email it has seen; --rescan forces a full re-analysis of everything the
    # queries returned.
    seen_ids = set() if args.rescan else seen_email_ids(load_scan_cache())
    emails = run_gmail_search(service, keyword=args.keyword, days=args.days, unread_only=not args.all,
                              max_results=args.max_emails, skip_ids=seen_ids)
    skipped = len(emails.skipped_ids)
    print(f"  Found {len(emails) + skipped} emails to analyze")

    if emails.list_error and not emails:
        # Cached emails may still have matched, but new mail went unchecked.
        print("\n  [!] A Gmail search failed, so this is not a complete scan. Try again.\n")
        sys.exit(1)

    if not emails and not skipped:
        if emails.failed_ids:
            print("\n  [!] Every matching email failed to download. Try again.\n")
            sys.exit(1)
        print("\n  No emails matched the search queries.\n")
        return

    if skipped:
        print(f"  Skipping {skipped} email(s) already scanned (in cache); {len(emails)} new to analyze")

    if not emails:
        print("\n  No new emails since the last scan.\n")
        return

    # Analyze
    if args.fast:
        print("[2/2] Rule-based analysis (no LLM)...")
        results = rule_based_analyze(emails)
    else:
        print(f"[3/3] Analyzing with {OLLAMA_MODEL} (this may take a moment)...")
        results = analyze_with_ollama(emails)

    # Display
    display_results(results)

    # Save cache (merging into the accumulated seen-set) so the next scan skips
    # these and --from-cache can run a near-instant cleanup later.
    cache = save_scan_cache(emails, results)

    # Export
    if args.output:
        export_json(results, args.output)

    # Inbox cleanup. Match the keep-set by id against the accumulated surfaced
    # ids so emails surfaced in earlier runs — skipped this time — stay unread.
    if args.clean_inbox:
        clean_inbox(
            service, days=args.days, apply=args.apply,
            email_cache=cached_emails_by_id(cache), keep_ids=set(cache.get("kept_ids", [])),
            evaluated_ids=getattr(results, "successful_ids", {e["id"] for e in emails}),
            listing_keys=cache.get("listing_keys", {}),
        )


if __name__ == "__main__":
    main()
