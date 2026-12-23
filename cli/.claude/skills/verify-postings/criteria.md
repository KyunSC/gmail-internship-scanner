## Filter (hard; failing one is `mismatch`)

- Still open: no "no longer accepting applications", "position filled", 404
  or redirect to a search page.
- An internship / co-op / stage / student role, not full-time.
- Not a Winter or Fall term (Jan–Apr, Sept–Dec, "hiver", "automne" are out).
- Location in Canada, or remote open to Canada.
- Software / tech role, not QA / testing / SDET.

Target (soft): the term is Summer 2027 (starts May–June 2027; ends about
Aug–Sept 2027, or Dec 2027–Jan 2028 for 8 months).

## Profile checks

Judge these against the profile facts in the prompt:

- Degree level (master's/PhD-only fails a bachelor's student).
- Graduation window / year-of-study requirements.
- Co-op program enrollment required, and whose (e.g. Ontario-only co-op).
- Work authorization, citizenship/PR, security clearance.
- Language requirements.
- The profile's deal-breakers. They decide term length and pay; a posting
  that breaks one is `mismatch`.
- Skills overlap: note it, never fail a posting on it.

## Verdicts

- `match` (✅): passes every hard filter, the term is Summer 2027, and no
  profile check fails.
- `almost` (🟡): passes every hard filter, but exactly one soft point is off
  or unclear: the page names no term, or a different non-Winter/Fall term
  (Spring 2027, Summer 2026), or one profile check is unclear or borderline
  (grad window, year of study, co-op enrollment, language). Name that one
  point in `reason`.
- `mismatch` (❌): fails a hard filter, a deal-breaker, a clear profile
  requirement, or two or more soft points. Quote the page briefly in `reason`.
- `unsure` (❓): didn't load, login wall, no link, or the page lacks the
  information to decide.
