"""LinkedIn outbound run directory → ReportRun (canonical adapter)."""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import register
from ._helpers import (
    MAX_INLINE_CARDS,
    MAX_INLINE_TRACES,
    build_item_skeleton,
    display_rel_path,
    load_json_safe,
    load_json_strict,
    mask_and_truncate_trace,
    resolve_under,
    safe_http_url,
    snapshot_read_jsonl,
)
from .model import ReportCheck, ReportItem, ReportRound, ReportRun, ReportScore, ReportTrace

SKILL_KEY = "linkedin-outbound"

DIR_ENRICHMENT = "02_enrichment"
DIR_QUALIFICATION = "03_qualification"
DIR_MESSAGES = "04_messages"
DIR_VERIFICATION = "05_verification"
DIR_EXPORTS = "06_exports"
DIR_TRACES = "traces"

NORMALIZED_FILE = "enriched_profiles.normalized.json"
QUALIFIED_FILE = "qualified_prospects.json"
REJECTED_QUAL_FILE = "rejected_prospects.json"
STATE_FILE = "prospect_state.jsonl"
CANDIDATE_MESSAGES = "candidate_messages.jsonl"
APPROVED_EXPORT = "approved_messages.jsonl"
APPROVED_CSV = "approved_messages.csv"
REJECTED_EXPORT = "rejected_messages.jsonl"

PERSONAS = (
    "target-customer",
    "spam-filter",
    "sales-leader",
    "compliance-reviewer",
)

TRACE_NAME_RE = re.compile(
    r"^persona-(.+)-round-(\d+)\.(prompt|response)\.txt\Z",
    re.IGNORECASE,
)

RUN_ID_TS_RE = re.compile(r"^(\d{8})_(\d{6})_")
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]*\Z")


@register(SKILL_KEY)
def build(run_dir: Path) -> ReportRun:
    """Read an outbound run directory and produce a ReportRun model."""
    run_dir = Path(run_dir).resolve()
    warnings: list[str] = []

    run_json_path = run_dir / "RUN.json"
    run_data = load_json_strict(run_json_path)

    run_id = str(run_data.get("run_id") or run_dir.name)
    campaign = str(run_data.get("campaign_name") or run_dir.name)
    skill = str(run_data.get("skill") or SKILL_KEY)
    started_at = str(run_data.get("started_at") or _started_at_from_run_id(run_id))
    completed_at = run_data.get("completed_at")
    if completed_at is not None:
        completed_at = str(completed_at)

    profiles = _load_profiles(run_dir, warnings)
    qualified, qual_rejected = _load_qualification(run_dir, warnings)
    state_file_path = resolve_under(run_dir, run_dir / STATE_FILE)
    if state_file_path is None:
        state_rows, state_warnings = [], [f"skipped {STATE_FILE} outside run_dir"]
    else:
        state_rows, state_warnings = snapshot_read_jsonl(state_file_path)
    warnings.extend(state_warnings)

    messages_by_slug = _load_messages_by_slug(run_dir, warnings)
    verify_by_slug = _load_verification(run_dir, warnings)
    approved_export, rejected_export, exports_present = _load_exports(run_dir, warnings)
    traces_by_slug = _load_traces(run_dir, warnings)

    profile_by_slug = {p.get("profile_slug"): p for p in profiles if p.get("profile_slug")}
    qualified_by_slug = {q.get("profile_slug"): q for q in qualified if q.get("profile_slug")}

    items: list[ReportItem] = []
    rejected_items: list[ReportItem] = []

    if state_rows:
        raw_slugs = [r.get("profile_slug") for r in state_rows if r.get("profile_slug")]
    else:
        raw_slugs = [q.get("profile_slug") for q in qualified if q.get("profile_slug")]
        if raw_slugs:
            warnings.append(
                f"{STATE_FILE} missing or empty; showing qualified prospects only"
            )

    seen_slugs: set[str] = set()
    for raw_slug in raw_slugs:
        if not raw_slug:
            continue
        slug = str(raw_slug)
        if not SLUG_RE.fullmatch(slug):
            warnings.append(f"skipped invalid prospect slug: {slug!r}")
            continue
        if slug in seen_slugs:
            continue
        seen_slugs.add(slug)

        state = next((r for r in state_rows if r.get("profile_slug") == slug), {})
        profile = profile_by_slug.get(slug, {})
        qual = qualified_by_slug.get(slug, {})
        item = _build_prospect_item(
            run_dir=run_dir,
            slug=slug,
            state=state,
            profile=profile,
            qual=qual,
            messages=messages_by_slug.get(slug, []),
            verify=verify_by_slug.get(slug),
            approved_row=approved_export.get(slug),
            rejected_row=rejected_export.get(slug),
            traces=traces_by_slug.get(slug, {}),
            warnings=warnings,
        )
        if item.status == "approved":
            items.append(item)
        elif item.status == "rejected":
            rejected_items.append(item)
        else:
            items.append(item)

    status = _resolve_run_status(
        run_data=run_data,
        state_rows=state_rows,
        has_corrupt_state=any("prospect_state.jsonl:" in w for w in state_warnings),
        exports_present=exports_present,
        has_approved_export=bool(approved_export) or (run_dir / DIR_EXPORTS / APPROVED_CSV).is_file(),
        warnings=warnings,
    )
    if status in ("completed", "partial") and completed_at is None and state_rows:
        completed_at = _latest_timestamp(state_rows)

    enriched_count = len(profiles)
    qualified_count = len(qualified)
    approved_count = sum(1 for item in items if item.status == "approved")
    if approved_count == 0 and approved_export:
        approved_count = len(approved_export)

    funnel: list[tuple[str, int]] = [
        ("enriched", enriched_count),
        ("qualified", qualified_count),
        ("approved", approved_count),
    ]

    rejection_patterns = _compute_rejection_patterns(
        rejected_items,
        qual_rejected,
        approved_count,
    )

    # Cap inline cards at MAX_INLINE_CARDS (100) across both sections while keeping full counts above.
    total_cards = len(items) + len(rejected_items)
    if total_cards > MAX_INLINE_CARDS:
        omitted = total_cards - MAX_INLINE_CARDS
        if len(items) >= MAX_INLINE_CARDS:
            items = items[:MAX_INLINE_CARDS]
            rejected_items = []
        else:
            remain = MAX_INLINE_CARDS - len(items)
            rejected_items = rejected_items[:remain]
        warnings.append(
            f"[{omitted} more prospect card(s) truncated to keep report under size cap — see {STATE_FILE}]"
        )

    manifest = resolve_under(run_dir, run_dir / "MANIFEST.md")
    manifest_path = display_rel_path(manifest, run_dir) if (manifest and manifest.is_file()) else None

    return ReportRun(
        run_id=run_id,
        skill=skill,
        campaign=campaign,
        status=status,
        started_at=started_at,
        completed_at=completed_at,
        funnel=funnel,
        items=items,
        rejected_items=rejected_items,
        warnings=warnings,
        manifest_path=manifest_path,
        schema_version=int(run_data.get("schema_version") or 1),
        rejection_patterns=rejection_patterns,
    )


def _started_at_from_run_id(run_id: str) -> str:
    m = RUN_ID_TS_RE.match(run_id)
    if not m:
        return ""
    date_part, time_part = m.group(1), m.group(2)
    try:
        dt = datetime.strptime(f"{date_part}{time_part}", "%Y%m%d%H%M%S")
        return dt.isoformat() + "Z"
    except ValueError:
        return ""


def _parse_iso(ts: str) -> datetime | None:
    if not ts or not isinstance(ts, str):
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _resolve_run_status(
    *,
    run_data: dict,
    state_rows: list[dict],
    has_corrupt_state: bool,
    exports_present: bool,
    has_approved_export: bool,
    warnings: list[str],
) -> str:
    raw = str(run_data.get("status") or "").strip().lower()
    terminal = {"approved", "rejected"}
    all_terminal = bool(state_rows) and not has_corrupt_state and all(
        (r.get("status") or "qualified") in terminal for r in state_rows
    )
    any_approved = any(r.get("status") == "approved" for r in state_rows)

    if raw in ("", "in_progress"):
        if all_terminal:
            if not exports_present or (any_approved and not has_approved_export):
                return "partial"
            return "completed"
        ref_now = _parse_iso(os.environ.get("REPORT_NOW_ISO", ""))
        stale_hours = run_data.get("stalled_after_hours")
        if ref_now is not None or stale_hours is not None:
            now_dt = ref_now or datetime.now(timezone.utc)
            limit_h = float(stale_hours if stale_hours is not None else 24.0)
            latest_str = _latest_timestamp(state_rows) or str(run_data.get("started_at") or "")
            latest_dt = _parse_iso(latest_str)
            if latest_dt is not None and (now_dt - latest_dt).total_seconds() > limit_h * 3600.0:
                return "stalled"
        return "in_progress"

    if raw == "completed":
        if not exports_present:
            return "partial"
        if state_rows and not all_terminal:
            warnings.append(
                "RUN.json declares status=completed while non-terminal rows remain in prospect_state.jsonl"
            )
        return "completed"

    if raw in ("partial", "stalled", "failed", "error"):
        return raw
    return raw or "in_progress"


def _latest_timestamp(state_rows: list[dict]) -> str | None:
    best_dt: datetime | None = None
    best_raw: str | None = None
    for row in state_rows:
        raw = row.get("timestamp")
        if not raw:
            continue
        raw_str = str(raw)
        parsed = _parse_iso(raw_str)
        if parsed is not None:
            if best_dt is None or parsed > best_dt:
                best_dt = parsed
                best_raw = raw_str
        elif best_raw is None:
            best_raw = raw_str
    return best_raw


def _load_profiles(run_dir: Path, warnings: list[str]) -> list[dict]:
    path = resolve_under(run_dir, run_dir / DIR_ENRICHMENT / NORMALIZED_FILE)
    if path is None:
        warnings.append(f"skipped {NORMALIZED_FILE} outside run_dir")
        return []
    data, err = load_json_safe(path)
    if err:
        warnings.append(err)
        return []
    if not isinstance(data, list):
        warnings.append(f"{path.name}: expected a JSON array")
        return []
    return [p for p in data if isinstance(p, dict)]


def _load_qualification(run_dir: Path, warnings: list[str]) -> tuple[list[dict], list[dict]]:
    qual_path = resolve_under(run_dir, run_dir / DIR_QUALIFICATION / QUALIFIED_FILE)
    rej_path = resolve_under(run_dir, run_dir / DIR_QUALIFICATION / REJECTED_QUAL_FILE)

    if qual_path is None:
        warnings.append(f"skipped {QUALIFIED_FILE} outside run_dir")
        qualified = []
    else:
        qualified, q_err = load_json_safe(qual_path)
        if q_err:
            warnings.append(q_err)
            qualified = []
        elif not isinstance(qualified, list):
            warnings.append(f"{QUALIFIED_FILE}: expected a JSON array")
            qualified = []

    if rej_path is None:
        warnings.append(f"skipped {REJECTED_QUAL_FILE} outside run_dir")
        rejected = []
    else:
        rejected, r_err = load_json_safe(rej_path)
        if r_err:
            warnings.append(r_err)
            rejected = []
        elif not isinstance(rejected, list):
            warnings.append(f"{REJECTED_QUAL_FILE}: expected a JSON array")
            rejected = []

    return (
        [q for q in (qualified or []) if isinstance(q, dict)],
        [q for q in (rejected or []) if isinstance(q, dict)],
    )


def _load_messages_by_slug(run_dir: Path, warnings: list[str]) -> dict[str, list[dict]]:
    cand_path = resolve_under(run_dir, run_dir / DIR_MESSAGES / CANDIDATE_MESSAGES)
    if cand_path is None:
        rows, row_warnings = [], [f"skipped {CANDIDATE_MESSAGES} outside run_dir"]
    else:
        rows, row_warnings = snapshot_read_jsonl(cand_path)
    warnings.extend(row_warnings)

    by_slug: dict[str, list[dict]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        slug = row.get("profile_slug") or row.get("profileUrl")
        if not slug:
            continue
        entry = dict(row)
        entry["_source"] = "history"
        by_slug.setdefault(str(slug), []).append(entry)

    per_dir = run_dir / DIR_MESSAGES / "per_prospect"
    if per_dir.is_dir():
        for msg_path in sorted(per_dir.glob("*_message.json")):
            resolved = resolve_under(run_dir, msg_path)
            if resolved is None:
                warnings.append(f"skipped message outside run_dir: {msg_path.name}")
                continue
            data, err = load_json_safe(resolved)
            if err:
                warnings.append(err)
                continue
            if not isinstance(data, dict):
                continue
            slug = data.get("profile_slug") or msg_path.stem.replace("_message", "")
            if not slug:
                continue
            slug_s = str(slug)
            snap = dict(data)
            snap["_source"] = "snapshot"
            existing = by_slug.setdefault(slug_s, [])
            # Deduplicate identical snapshot message against the latest JSONL entry.
            snap_msg = str(snap.get("message") or "")
            snap_round = _coerce_int(snap.get("round"))
            duplicate = False
            for prev in existing:
                prev_msg = str(prev.get("message") or "")
                prev_round = _coerce_int(prev.get("round"))
                if snap_round is not None and prev_round == snap_round:
                    if prev_msg != snap_msg and prev_msg and snap_msg:
                        warnings.append(
                            f"conflicting round-{snap_round} message for {slug_s}; preferring per_prospect snapshot"
                        )
                    prev.update(snap)
                    duplicate = True
                    break
                if snap_round is None and prev_round is None and prev_msg == snap_msg:
                    prev.update(snap)
                    duplicate = True
                    break
            if not duplicate and existing and snap_round is None:
                # If the latest history entry already has the exact same message text, do not duplicate.
                if str(existing[-1].get("message") or "") == snap_msg:
                    duplicate = True
            if not duplicate:
                existing.append(snap)
    return by_slug


def _load_verification(run_dir: Path, warnings: list[str]) -> dict[str, dict]:
    verify_dir = run_dir / DIR_VERIFICATION
    if not verify_dir.is_dir():
        warnings.append(f"missing phase dir: {DIR_VERIFICATION}/")
        return {}
    out: dict[str, dict] = {}
    for path in sorted(verify_dir.glob("*_verify.json")):
        resolved = resolve_under(run_dir, path)
        if resolved is None:
            warnings.append(f"skipped verify file outside run_dir: {path.name}")
            continue
        data, err = load_json_safe(resolved)
        if err:
            warnings.append(err)
            continue
        if not isinstance(data, dict):
            continue
        slug = data.get("profile_slug") or path.stem.replace("_verify", "")
        if slug:
            out[str(slug)] = data
    return out


def _load_exports(
    run_dir: Path,
    warnings: list[str],
) -> tuple[dict[str, dict], dict[str, dict], bool]:
    exports_dir = resolve_under(run_dir, run_dir / DIR_EXPORTS)
    if exports_dir is None or not exports_dir.is_dir():
        warnings.append(f"missing phase dir: {DIR_EXPORTS}/ (partial run)")
        return {}, {}, False

    app_path = resolve_under(run_dir, exports_dir / APPROVED_EXPORT)
    rej_path = resolve_under(run_dir, exports_dir / REJECTED_EXPORT)
    approved_rows, aw = snapshot_read_jsonl(app_path) if app_path else ([], [])
    rejected_rows, rw = snapshot_read_jsonl(rej_path) if rej_path else ([], [])
    warnings.extend(aw)
    warnings.extend(rw)

    approved = {
        str(r.get("profile_slug") or r.get("profileUrl")): r
        for r in approved_rows
        if isinstance(r, dict) and (r.get("profile_slug") or r.get("profileUrl"))
    }
    rejected = {
        str(r.get("profile_slug") or r.get("profileUrl")): r
        for r in rejected_rows
        if isinstance(r, dict) and (r.get("profile_slug") or r.get("profileUrl"))
    }
    return approved, rejected, True


def _load_traces(
    run_dir: Path,
    warnings: list[str],
) -> dict[str, dict[int, dict[str, dict[str, object]]]]:
    """slug → round → persona → {prompt, response, raw_response, ...}."""
    traces_root = run_dir / DIR_TRACES
    if not traces_root.is_dir():
        return {}

    grouped: dict[str, dict[int, dict[str, dict[str, object]]]] = {}
    for path in sorted(traces_root.rglob("*.txt")):
        resolved = resolve_under(run_dir, path)
        if resolved is None:
            warnings.append(f"skipped trace outside run_dir: {path.name}")
            continue
        m = TRACE_NAME_RE.match(resolved.name)
        if not m:
            continue
        persona, round_s, kind = m.group(1), m.group(2), m.group(3).lower()
        slug = resolved.parent.name
        round_n = int(round_s)
        try:
            raw_text = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            warnings.append(f"{resolved.name}: {exc}")
            continue
        # Mask secrets BEFORE truncating so boundary secrets never leak, while
        # retaining full raw_text in memory for persona JSON score extraction.
        display_text, was_truncated = mask_and_truncate_trace(raw_text)
        rel_path = resolved.relative_to(run_dir).as_posix()

        slug_rounds = grouped.setdefault(slug, {})
        persona_bucket = slug_rounds.setdefault(round_n, {}).setdefault(
            persona,
            {
                "prompt": "",
                "response": "",
                "raw_response": "",
                "prompt_truncated": False,
                "response_truncated": False,
                "prompt_path": "",
                "response_path": "",
            },
        )
        if kind == "prompt":
            persona_bucket["prompt"] = display_text
            persona_bucket["prompt_truncated"] = was_truncated
            persona_bucket["prompt_path"] = rel_path
        else:
            persona_bucket["response"] = display_text
            persona_bucket["raw_response"] = raw_text
            persona_bucket["response_truncated"] = was_truncated
            persona_bucket["response_path"] = rel_path
    return grouped


def _normalize_status(status: str) -> str:
    s = (status or "in_progress").lower()
    if s in ("reviewing", "qualified", "pending", "drafting"):
        return "in_progress"
    return s


def _build_prospect_item(
    *,
    run_dir: Path,
    slug: str,
    state: dict,
    profile: dict,
    qual: dict,
    messages: list[dict],
    verify: dict | None,
    approved_row: dict | None,
    rejected_row: dict | None,
    traces: dict[int, dict[str, dict[str, object]]],
    warnings: list[str],
) -> ReportItem:
    status = _normalize_status(
        str(
            state.get("status")
            or (approved_row and "approved")
            or (rejected_row and "rejected")
            or "in_progress"
        )
    )
    title = (
        profile.get("fullName")
        or qual.get("fullName")
        or profile.get("firstName")
        or qual.get("firstName")
        or slug
    )
    subtitle = _format_subtitle(profile, qual)
    final_message = _final_message(approved_row, rejected_row, messages)

    item = build_item_skeleton(slug, title=str(title), subtitle=subtitle, status=status)
    item.final_message = final_message
    item.rounds = _build_rounds(
        slug=slug,
        state=state,
        messages=messages,
        verify=verify,
        traces=traces,
        warnings=warnings,
    )
    item.metadata = _build_metadata(profile, qual, state, messages, verify, slug, warnings)
    item.next_step_cta = _next_step_cta(status, slug, profile, state)
    return item


def _format_subtitle(profile: dict, qual: dict) -> str:
    role = profile.get("currentRole") or qual.get("currentRole") or ""
    company = profile.get("company") or qual.get("company") or ""
    if role and company:
        return f"{role} · {company}"
    return role or company or profile.get("headline") or qual.get("headline") or ""


def _final_message(
    approved_row: dict | None,
    rejected_row: dict | None,
    messages: list[dict],
) -> str | None:
    if approved_row and approved_row.get("message"):
        return str(approved_row["message"])
    if messages:
        return str(messages[-1].get("message") or "")
    if rejected_row and rejected_row.get("message"):
        return str(rejected_row["message"])
    return None


def _map_messages_by_round(messages: list[dict], max_round: int) -> dict[int, str]:
    """Associate candidate messages by explicit `round` when available, never fabricating deletions."""
    by_round: dict[int, str] = {}
    unnumbered: list[str] = []
    for row in messages:
        msg = str(row.get("message") or "")
        if not msg:
            continue
        r = _coerce_int(row.get("round"))
        if r is not None and r >= 1:
            by_round[r] = msg
        else:
            if not unnumbered or unnumbered[-1] != msg:
                unnumbered.append(msg)

    if unnumbered:
        if not by_round:
            if len(unnumbered) == 1 and max_round >= 1:
                # Single known version (e.g., only latest snapshot persisted): attach to final round
                # without pretending earlier rounds were empty or deleted.
                by_round[max_round] = unnumbered[0]
            else:
                for idx, msg in enumerate(unnumbered, start=1):
                    by_round[idx] = msg
        elif max_round not in by_round:
            by_round[max_round] = unnumbered[-1]
    return by_round


def _build_rounds(
    *,
    slug: str,
    state: dict,
    messages: list[dict],
    verify: dict | None,
    traces: dict[int, dict[str, dict[str, object]]],
    warnings: list[str],
) -> list[ReportRound]:
    explicit_rounds = [
        r for r in (_coerce_int(m.get("round")) for m in messages) if r is not None
    ]
    max_round = max(
        [
            _coerce_int(state.get("round")) or 0,
            max(explicit_rounds, default=0),
            len(messages) if not explicit_rounds else 0,
            max(traces.keys(), default=0),
        ]
    )
    if max_round <= 0 and (messages or traces or verify):
        max_round = 1

    msg_by_round = _map_messages_by_round(messages, max_round)
    last_scores = state.get("last_scores") or {}
    last_verdicts = state.get("last_verdicts") or {}

    # Cap total inline traces per prospect at MAX_INLINE_TRACES (12), keeping latest rounds first.
    all_round_traces: dict[int, list[ReportTrace]] = {
        rn: _traces_for_round(rn, traces.get(rn, {}))
        for rn in range(1, max_round + 1)
    }
    total_traces = sum(len(v) for v in all_round_traces.values())
    if total_traces > MAX_INLINE_TRACES:
        budget = MAX_INLINE_TRACES
        for rn in range(max_round, 0, -1):
            cur = all_round_traces[rn]
            if len(cur) <= budget:
                budget -= len(cur)
            else:
                all_round_traces[rn] = cur[:budget]
                budget = 0
        omitted = total_traces - MAX_INLINE_TRACES
        warnings.append(
            f"{slug}: [{omitted} older persona trace(s) truncated — see {DIR_TRACES}/]"
        )

    rounds: list[ReportRound] = []
    for round_n in range(1, max_round + 1):
        message = msg_by_round.get(round_n, "")
        scores = _scores_for_round(
            round_n=round_n,
            max_round=max_round,
            traces=traces,
            last_scores=last_scores if isinstance(last_scores, dict) else {},
            last_verdicts=last_verdicts if isinstance(last_verdicts, dict) else {},
        )
        checks: list[ReportCheck] = []
        if verify and round_n == max_round:
            checks = _checks_from_verify(verify)

        rounds.append(
            ReportRound(
                n=round_n,
                message=message,
                scores=scores,
                checks=checks,
                traces=all_round_traces.get(round_n, []),
            )
        )
    return rounds


def _scores_for_round(
    *,
    round_n: int,
    max_round: int,
    traces: dict[int, dict[str, dict[str, object]]],
    last_scores: dict,
    last_verdicts: dict,
) -> list[ReportScore]:
    round_traces = traces.get(round_n, {})
    personas = set(PERSONAS) | set(round_traces.keys()) | set(last_scores.keys())
    scores: list[ReportScore] = []
    for persona in sorted(personas):
        bucket = round_traces.get(persona, {})
        raw_resp = str(bucket.get("raw_response") or bucket.get("response") or "")
        parsed = _parse_persona_response(raw_resp)
        score_val = parsed.get("score")
        verdict = str(parsed.get("verdict") or "inconclusive")
        weaknesses = _weakness_strings(parsed.get("weaknesses"))
        summary = str(parsed.get("summary") or "")
        if round_n == max_round:
            raw = last_scores.get(persona)
            if isinstance(raw, dict):
                if score_val is None:
                    score_val = _coerce_int(raw.get("score"))
                verdict = str(raw.get("verdict") or verdict)
                summary = str(raw.get("summary") or summary)
                if raw.get("weaknesses"):
                    weaknesses = _weakness_strings(raw.get("weaknesses"))
            elif score_val is None:
                score_val = _coerce_int(raw)
            if verdict == "inconclusive" and last_verdicts.get(persona):
                verdict = str(last_verdicts.get(persona))
        scores.append(
            ReportScore(
                persona=persona,
                score=_coerce_int(score_val),
                verdict=verdict,
                weaknesses=weaknesses,
                summary=summary,
            )
        )
    return scores


def _parse_persona_response(text: str) -> dict:
    text = text.strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _coerce_int(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _weakness_strings(raw) -> list[str]:
    if not raw or not isinstance(raw, list):
        return []
    out: list[str] = []
    for entry in raw:
        if isinstance(entry, dict):
            issue = entry.get("issue") or entry.get("fix") or ""
            if issue:
                out.append(str(issue))
        elif entry:
            out.append(str(entry))
    return out


def _checks_from_verify(verify: dict) -> list[ReportCheck]:
    checks: list[ReportCheck] = []
    for raw in verify.get("checks") or []:
        if not isinstance(raw, dict):
            continue
        checks.append(
            ReportCheck(
                name=str(raw.get("name") or "check"),
                passed=bool(raw.get("passed")),
                detail=str(raw.get("detail") or ""),
            )
        )
    return checks


def _traces_for_round(
    round_n: int,
    persona_map: dict[str, dict[str, object]],
) -> list[ReportTrace]:
    traces: list[ReportTrace] = []
    for persona in sorted(persona_map.keys()):
        bucket = persona_map[persona]
        prompt = str(bucket.get("prompt") or "")
        response = str(bucket.get("response") or "")
        truncated = bool(
            bucket.get("prompt_truncated") or bucket.get("response_truncated")
        )
        raw_path = str(bucket.get("response_path") or bucket.get("prompt_path") or "")
        traces.append(
            ReportTrace(
                persona=persona,
                round=round_n,
                prompt=prompt,
                response=response,
                truncated=truncated,
                raw_path=raw_path,
            )
        )
    return traces


def _build_metadata(
    profile: dict,
    qual: dict,
    state: dict,
    messages: list[dict],
    verify: dict | None,
    slug: str,
    warnings: list[str],
) -> dict[str, str]:
    meta: dict[str, str] = {}
    raw_url = profile.get("profileUrl") or qual.get("profileUrl") or state.get("profileUrl")
    if raw_url:
        clean_url = safe_http_url(raw_url)
        if clean_url:
            meta["profileUrl"] = clean_url
        else:
            warnings.append(f"dropped unsafe non-http(s) profileUrl for {slug}")
    fit = qual.get("fitScore")
    if fit is None and qual.get("score") is not None:
        fit = qual.get("score")
    if fit is not None:
        meta["fitScore"] = str(fit)
    reason = qual.get("reasonMatchedIcp") or (
        messages[-1].get("reasonMatchedIcp") if messages else None
    )
    if reason:
        meta["reasonMatchedIcp"] = str(reason)
    channel = (messages[-1].get("channel") if messages else None) or (
        verify.get("channel") if verify else None
    )
    if channel:
        meta["channel"] = str(channel)
    if state.get("round") is not None:
        meta["round"] = str(state.get("round"))
        meta["current_round"] = str(state.get("round"))
    meta["max_rounds"] = "3"
    if state.get("blockers"):
        meta["blockers"] = "; ".join(str(b) for b in state.get("blockers") or [])
    return meta


def _next_step_cta(
    status: str,
    slug: str,
    profile: dict,
    state: dict,
) -> str | None:
    if status == "approved":
        return "Copy the message below, then open their LinkedIn profile and send."
    if status == "rejected":
        blockers = state.get("blockers") or []
        if blockers:
            return f"Top blockers: {'; '.join(str(b) for b in blockers[:3])}."
        return "Review persona scorecard and traces, then retry or skip this prospect."
    round_n = state.get("round") or 0
    return f"Round {round_n} of 3 in flight — pipeline still reviewing this prospect."


def _qual_rejection_reason(row: dict) -> str:
    for key in ("disqualifiers", "missingEvidence"):
        values = row.get(key) or []
        if values:
            return str(values[0])
    return row.get("reasonMatchedIcp") or "did not qualify"


def _compute_rejection_patterns(
    rejected_items: list[ReportItem],
    qual_rejected: list[dict],
    approved_count: int,
) -> list[tuple[str, int]]:
    """Group rejection reasons; top 3 when approved_count == 0 (triage callout)."""
    counter: Counter[str] = Counter()
    for item in rejected_items:
        state_blockers = item.metadata.get("blockers")
        if state_blockers:
            counter[state_blockers.split(";")[0].strip()] += 1
        else:
            counter[_primary_blocker(item)] += 1

    for row in qual_rejected:
        counter[_qual_rejection_reason(row)] += 1

    if not counter:
        return []

    ranked = counter.most_common()
    if approved_count == 0:
        return ranked[:3]
    return ranked[:10]


def _primary_blocker(item: ReportItem) -> str:
    blockers_meta = item.metadata.get("blockers")
    if blockers_meta:
        return blockers_meta.split(";")[0].strip()
    for score in reversed(item.rounds[-1].scores if item.rounds else []):
        if score.verdict in ("not ready", "inconclusive") and score.persona:
            label = score.persona
            if score.weaknesses:
                return f"{label}: {score.weaknesses[0]}"
            return f"{label}: {score.verdict}"
    for check in reversed(item.rounds[-1].checks if item.rounds else []):
        if not check.passed:
            return f"verification: {check.name}"
    return "unknown blocker"
