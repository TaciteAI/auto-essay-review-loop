# Verification Protocols

Verification is the objective layer. Persona reviews are subjective. Both
must pass before an artifact is APPROVED. A draft cannot ship with a broken
link, a 312-character tweet, or a $10T TAM fantasy — no matter how much
the personas like the prose.

## Rule

Verification runs in **Phase B.7** (after personas review, before termination
check). Failures are reported as hard rejections in the round's
`AUTO_REVIEW.md` entry and added to the fix list with `severity: CRITICAL`.

## Per-format checks

### Blog

| Check | Tool | Pass criteria |
|-------|------|---------------|
| Links resolve | `tools/verify_links.sh` | All `http(s)://` links return 200 OR 301→200; 4xx/5xx fail |
| H-tag structure | inline (count `^## ` / `^### `) | At least 2 H2s; no H4 without H3 above; no skipped levels |
| Word count | `wc -w` | Within 500–4000 (configurable per skill) |
| Code-block sanity | inline (regex) | Code blocks have language tags; no unclosed fences |

### Social (X / Threads / IG caption)

| Check | Tool | Pass criteria |
|-------|------|---------------|
| Char count | `tools/count_chars.py` | ≤280 (X), ≤500 (Threads), ≤2200 (IG) |
| Link count | inline | ≤1 link per post (link-in-bio convention) |
| Hashtag count | inline | ≤3 (X), ≤5 (Threads), ≤30 (IG) |
| Mention validity | inline | `@handle` is well-formed (no spaces, no emoji) |

### LinkedIn

| Check | Tool | Pass criteria |
|-------|------|---------------|
| Char count | `tools/count_chars.py` | ≤3000 (post limit) |
| Hook length | inline | First 2 lines ≤210 chars (mobile preview cutoff) |
| Hashtag count | inline | ≤5 (LinkedIn algorithmic preference) |
| Link count | inline | 0 or 1 (LinkedIn deprioritizes external links) |

### Business plan

| Check | Tool | Pass criteria |
|-------|------|---------------|
| Section presence | inline | All required sections exist (Executive Summary, Problem, Solution, Market, Business Model, Traction, Team, Financials) |
| Market sizing sanity | `tools/market_size_check.py` | TAM/SAM/SOM stated; SOM < SAM < TAM; TAM not absurd (>$5T flagged) |
| Unit economics presence | inline (regex for CAC/LTV/payback) | At least 2 of {CAC, LTV, payback, gross margin, churn} mentioned with numbers |
| Financial completeness | inline | 12-month and 3-year projections, named line items |

### Application

| Check | Tool | Pass criteria |
|-------|------|---------------|
| Questions found | `tools/verify_application.py` | At least one `## Q:` level-2 heading present |
| All answers present | `tools/verify_application.py` | Every question has ≥10 non-whitespace characters |
| Within length limits | `tools/verify_application.py` | Every `[max=N chars|words]` limit respected |
| First sentence not restate | `tools/verify_application.py` | Opening sentence does not parrot the question prompt |

### CV / Resume

| Check | Tool | Pass criteria |
|-------|------|---------------|
| Page estimate | `tools/verify_cv.py` | Word count within `--target-pages` ± 20% (~475 words/page) |
| Action verb first | `tools/verify_cv.py` | ≥80% of experience bullets open with a strong action verb |
| Quantified bullets | `tools/verify_cv.py` | ≥50% of experience bullets include a numeric metric |
| Cliché density | `tools/verify_cv.py` | ≤2 resume clichés per 1,000 words |
| Date format consistency | `tools/verify_cv.py` | Uniform date style across role headers; no `"till"`/`"until"` |
| Tense consistency | `tools/verify_cv.py` | Past roles use past tense; current role may use present |

### Slides

Supports both markdown slides (Marp / Slidev / reveal.js convention) and `.pptx` input. Verification is stdlib-only — no `python-pptx` dependency for parsing. The optional v0.2 round-trip writer (`tools/edit_pptx.py`) does require `python-pptx`; see "Round-trip editing" below.

| Check | Tool | Pass criteria |
|-------|------|---------------|
| Slide count | `tools/verify_slides.py` | Within `[--slide-count-min, --slide-count-max]` (defaults 5–30; pitch tightens to 5–15) |
| Words per slide max | `tools/verify_slides.py` | No slide exceeds `--max-words-per-slide` (default 50; pitch tightens to 40) |
| Bullets per slide max | `tools/verify_slides.py` | No slide exceeds `--max-bullets-per-slide` (default 7) |
| Title length | `tools/verify_slides.py` | All titles ≤ `--max-title-words` (default 12) |
| Title uniqueness | `tools/verify_slides.py` | No duplicate titles outside boilerplate (catches "Background" repeated) |
| Speaker-notes coverage | `tools/verify_slides.py` | ≥ `--notes-coverage-target`% of slides have notes (default 50; academic 70) |
| Agenda or close | `tools/verify_slides.py` | Front-2 or back-2 slides include an agenda / outline / summary / questions / takeaways slide |
| Claim-title ratio | `tools/verify_slides.py` | ≥ `--claim-title-target`% of non-boilerplate titles are claims (verb or number); default 30; pitch 40 |

#### Round-trip editing (v0.2)

`tools/edit_pptx.py` applies a structured fix list to a `.pptx` and writes a new file. Optional dependency (`python-pptx>=0.6.21`); if missing, the slides loop falls back to a manual prose fix list. Schema and full action semantics live in [auto-slides-review-loop/SKILL.md](../auto-slides-review-loop/SKILL.md#structured-fix-list-for-pptx-v02). The writer is not a verifier (it produces an `applied` / `skipped` / `warnings` report, not pass/fail check rows), so it sits beside the verification table rather than inside it.

## Calling verification from a skill

Always invoke Python tools through `bash tools/run.sh <script.py>`, never
through bare `python tools/...`. The wrapper picks an interpreter that
exists on the host (`python3` / `python` / `py`) and forwards arguments
unchanged. This keeps the loop working on Windows installs where only the
`py` launcher is on PATH.

```bash
# Phase B.7 in a format skill
bash tools/verify_links.sh review-stage/draft.md > review-stage/verify_links.json
bash tools/run.sh count_chars.py review-stage/draft.txt --format="$PLATFORM" > review-stage/count_chars.json
bash tools/run.sh market_size_check.py review-stage/draft.md > review-stage/market_size.json
```

Each tool emits JSON to stdout (or to a file if `>` is used). Skills parse
the JSON and merge results into the round's `AUTO_REVIEW.md` entry.

## JSON output schema (all tools)

Every verifier emits a single JSON object on `stdout` (even on argument or file-read errors, which exit `2` with `passed: false`, `checks: []`, and an `error` field). Completed runs satisfy `passed == all(c["passed"] for c in checks)`; non-blocking advisory warnings set `"passed": true, "warning": true` on the check row while recording the advisory label in `"flags"`.

```json
{
  "tool": "verify_links",
  "timestamp": "2026-04-28T10:00:00Z",
  "input_file": "review-stage/draft.md",
  "passed": false,
  "checks": [
    {"name": "url_example_com", "passed": true, "detail": "200 OK (https://example.com/)"},
    {"name": "url_dead_link_example", "passed": false, "detail": "HTTP 404 (https://dead-link.example/)"}
  ],
  "flags": ["broken_link"],
  "summary": "1 of 2 links broken"
}
```

## Verification failures are not opinions

If `verify_links.sh` says a link is broken, the link is broken. The persona
that says "looks great to me" doesn't override that. The fix list MUST
include the broken link before the round can pass.

## Enrichment artifacts (not gates)

Some tools produce evidence that is fed back to reviewers as ammunition,
not as a hard gate on the draft. They run BEFORE the loop, not inside
Phase B.7, and their failures don't block termination — they only weaken
the resulting fact base. Currently:

| Artifact | Producer | Validator | Consumed by |
|----------|----------|-----------|-------------|
| `MARKET_RESEARCH.md` | [/market-research](../market-research/SKILL.md) | `bash tools/run.sh market_research_fetch.py validate ...` | `auto-business-plan-review-loop` Phase B (appended to reviewer prompt as `<MARKET_DATA>`) |

The validator emits the same JSON schema as the gate tools (above) so
that any future enrichment artifact can be checked uniformly. The
distinction is **where the result is used**: gate-tool failures block
round termination; enrichment-validator failures only mean "this
evidence base is thin — surface it to the user before they trust the
review."
