"""Shared build logic for auto-*-review-loop format adapters."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from . import infer_skill_from_path
from ._helpers import (
    MAX_INLINE_TRACES,
    allowed_roots_for_run,
    display_rel_path,
    load_json_safe,
    mask_and_truncate_trace,
    resolve_allowed,
)
from .model import (
    ReportCheck,
    ReportItem,
    ReportRound,
    ReportRun,
    ReportScore,
    ReportTrace,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_TRACE_RE = re.compile(
    r"persona-(.+)-round-(\d+)\.(prompt|response)\.txt\Z", re.IGNORECASE
)
_BINARY_SUFFIXES = {".pptx", ".pdf", ".docx", ".zip"}


@dataclass(frozen=True)
class ReviewLoopConfig:
    skill: str
    verify_globs: tuple[str, ...]
    approved_glob: str
    trace_subdir: str


def _resolve_candidate_path(
    raw_value: str, run_dir: Path, allowed_roots: list[Path]
) -> Path | None:
    p = Path(raw_value)
    candidates = [p] if p.is_absolute() else [run_dir / p, _REPO_ROOT / p]
    permitted: list[Path] = []
    for cand in candidates:
        resolved = resolve_allowed(cand, allowed_roots)
        if resolved is not None:
            if resolved.exists():
                return resolved
            permitted.append(resolved)
    return permitted[0] if permitted else None


def _search_roots(
    run_dir: Path, manifest: dict, allowed_roots: list[Path], warnings: list[str]
) -> list[Path]:
    roots: list[Path] = [run_dir]
    paths = manifest.get("paths") or {}
    if isinstance(paths, dict):
        for key in ("review_stage", "output_dir", "stage_dir"):
            if paths.get(key):
                resolved = _resolve_candidate_path(str(paths[key]), run_dir, allowed_roots)
                if resolved is not None and resolved.is_dir():
                    roots.append(resolved)
                elif resolved is None:
                    warnings.append(f"skipped path outside allowed roots: paths.{key}")
    if run_dir.name == "runs" and run_dir.parent.exists():
        cand = resolve_allowed(run_dir.parent.parent, allowed_roots)
        if cand is not None:
            roots.append(cand)
    parent = run_dir.parent
    if parent.name == "runs" and parent.parent.exists():
        cand = resolve_allowed(parent.parent, allowed_roots)
        if cand is not None:
            roots.append(cand)

    seen: set[str] = set()
    out: list[Path] = []
    for root in roots:
        key = str(root.resolve())
        if key not in seen:
            seen.add(key)
            out.append(root.resolve())
    return out


def _find_first(
    roots: list[Path],
    names: tuple[str, ...],
    allowed_roots: list[Path],
    run_dir: Path,
) -> tuple[Path | None, str | None]:
    for root in roots:
        for name in names:
            resolved = resolve_allowed(root / name, allowed_roots)
            if resolved is not None and resolved.is_file():
                return resolved, None
    rel_base = display_rel_path(roots[0], run_dir, _REPO_ROOT) or "."
    return None, f"not found under {rel_base}: {', '.join(names)}"


def _glob_verify(
    roots: list[Path], patterns: tuple[str, ...], allowed_roots: list[Path]
) -> list[Path]:
    if not patterns:
        return []
    found: list[Path] = []
    seen: set[str] = set()
    for pattern in patterns:
        matches: list[Path] = []
        for root in roots:
            for p in root.glob(pattern):
                resolved = resolve_allowed(p, allowed_roots)
                if resolved is not None and resolved.is_file():
                    matches.append(resolved)
        if not matches:
            continue
        chosen = max(matches, key=lambda p: p.stat().st_mtime)
        key = str(chosen)
        if key not in seen:
            seen.add(key)
            found.append(chosen)
    return found


def _checks_from_verify(path: Path) -> list[ReportCheck]:
    data, _ = load_json_safe(path)
    if not isinstance(data, dict):
        return []
    checks: list[ReportCheck] = []
    if isinstance(data.get("checks"), list):
        for row in data["checks"]:
            if not isinstance(row, dict):
                continue
            checks.append(
                ReportCheck(
                    name=str(row.get("name", "check")),
                    passed=bool(row.get("passed", False)),
                    detail=str(row.get("detail", row.get("summary", ""))),
                )
            )
    elif "passed" in data:
        checks.append(
            ReportCheck(
                name=str(data.get("tool", path.stem)),
                passed=bool(data.get("passed")),
                detail=str(data.get("summary", "")),
            )
        )
    return checks


def _title_from_markdown(path: Path | None, *, ignore_generic: bool = False) -> str | None:
    if not path or not path.is_file() or path.suffix.lower() in _BINARY_SUFFIXES:
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if not heading:
                continue
            if ignore_generic and heading.lower().startswith("auto review"):
                continue
            return heading
    return None


def _select_trace_dir(
    run_dir: Path,
    roots: list[Path],
    manifest: dict,
    state: dict | None,
    trace_subdir: str,
    allowed_roots: list[Path],
    warnings: list[str],
) -> Path | None:
    paths = manifest.get("paths") or {}
    for raw in (
        (paths.get("trace_dir") if isinstance(paths, dict) else None),
        manifest.get("trace_dir"),
        (state or {}).get("trace_dir"),
    ):
        if raw:
            resolved = _resolve_candidate_path(str(raw), run_dir, allowed_roots)
            if resolved is None:
                warnings.append("skipped trace_dir outside allowed roots")
            elif resolved.is_dir():
                return resolved

    candidate_bases: list[Path] = []
    for root in roots:
        if trace_subdir:
            candidate_bases.append(root / "traces" / trace_subdir)
        candidate_bases.append(root / "traces")
    # Also support repo-root `traces/<format>/` when run_dir resides inside repo_root.
    if _REPO_ROOT.resolve() in allowed_roots and trace_subdir:
        candidate_bases.append(_REPO_ROOT / "traces" / trace_subdir)

    for base in candidate_bases:
        resolved_base = resolve_allowed(base, allowed_roots)
        if resolved_base is None or not resolved_base.is_dir():
            continue
        direct_traces = list(resolved_base.glob("persona-*-round-*.*.txt"))
        if direct_traces:
            return resolved_base
        # Pick the single most recent run subdirectory rather than merging historical runs.
        run_subdirs = [
            d
            for d in resolved_base.iterdir()
            if d.is_dir() and resolve_allowed(d, allowed_roots) is not None
        ]
        if run_subdirs:
            chosen = max(run_subdirs, key=lambda d: (d.stat().st_mtime, d.name))
            return chosen.resolve()
    return None


def _collect_traces_by_round(
    trace_dir: Path | None,
    run_dir: Path,
    allowed_roots: list[Path],
) -> tuple[dict[int, dict[str, dict[str, object]]], list[str]]:
    if trace_dir is None or not trace_dir.is_dir():
        return {}, []

    warnings: list[str] = []
    by_round: dict[int, dict[str, dict[str, object]]] = {}
    for path in sorted(trace_dir.glob("persona-*-round-*.*.txt")):
        resolved = resolve_allowed(path, allowed_roots)
        if resolved is None:
            warnings.append(f"skipped trace outside allowed roots: {path.name}")
            continue
        match = _TRACE_RE.match(resolved.name)
        if not match:
            continue
        persona, round_n, kind = match.group(1), int(match.group(2)), match.group(3).lower()
        try:
            raw = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            warnings.append(f"{resolved.name}: {exc}")
            continue
        masked_trunc, truncated = mask_and_truncate_trace(raw)
        rel_path = display_rel_path(resolved, run_dir, _REPO_ROOT)

        bucket = by_round.setdefault(round_n, {}).setdefault(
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
            bucket["prompt"] = masked_trunc
            bucket["prompt_truncated"] = truncated
            bucket["prompt_path"] = rel_path
        else:
            bucket["response"] = masked_trunc
            bucket["raw_response"] = raw
            bucket["response_truncated"] = truncated
            bucket["response_path"] = rel_path
    return by_round, warnings


def _find_approved_artifact(
    run_dir: Path,
    roots: list[Path],
    manifest: dict,
    state: dict | None,
    approved_glob: str,
    allowed_roots: list[Path],
) -> Path | None:
    for src in (manifest, state):
        if not isinstance(src, dict):
            continue
        for key in ("approved_file", "approved_path"):
            if src.get(key):
                resolved = _resolve_candidate_path(str(src[key]), run_dir, allowed_roots)
                if resolved is not None and resolved.is_file():
                    return resolved

    if not approved_glob:
        return None
    # Search run_dir first before broader roots so another draft's older file isn't picked first.
    for root in roots:
        matches = [
            resolved
            for p in root.glob(approved_glob)
            for resolved in [resolve_allowed(p, allowed_roots)]
            if resolved is not None and resolved.is_file()
        ]
        if matches:
            return max(matches, key=lambda p: p.stat().st_mtime)
    return None


def _parse_persona_json(raw: str) -> dict:
    s = (raw or "").strip()
    if not s:
        return {}
    try:
        parsed = json.loads(s)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _coerce_int(val) -> int | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _weaknesses_list(raw) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, dict):
            msg = item.get("issue") or item.get("fix") or ""
            if msg:
                out.append(str(msg))
        elif item:
            out.append(str(item))
    return out


def _build_scores_for_round(
    round_n: int,
    max_round: int,
    round_traces: dict[str, dict[str, object]],
    state: dict | None,
) -> list[ReportScore]:
    last_scores = (state or {}).get("last_scores")
    last_verdicts = (state or {}).get("last_verdicts")
    if not isinstance(last_scores, dict):
        last_scores = {}
    if not isinstance(last_verdicts, dict):
        last_verdicts = {}

    personas = set(round_traces.keys())
    if round_n == max_round:
        personas |= set(last_scores.keys()) | set(last_verdicts.keys())

    scores: list[ReportScore] = []
    for persona in sorted(personas):
        bucket = round_traces.get(persona, {})
        parsed = _parse_persona_json(
            str(bucket.get("raw_response") or bucket.get("response") or "")
        )
        score_val = _coerce_int(parsed.get("score"))
        verdict = str(parsed.get("verdict") or "")
        weaknesses = _weaknesses_list(parsed.get("weaknesses"))
        summary = str(parsed.get("summary") or "")

        if round_n == max_round:
            ls = last_scores.get(persona)
            if isinstance(ls, dict):
                if score_val is None:
                    score_val = _coerce_int(ls.get("score"))
                verdict = str(ls.get("verdict") or verdict)
                summary = str(ls.get("summary") or summary)
                if ls.get("weaknesses") and not weaknesses:
                    weaknesses = _weaknesses_list(ls.get("weaknesses"))
            elif score_val is None:
                score_val = _coerce_int(ls)
            if not verdict and last_verdicts.get(persona):
                verdict = str(last_verdicts[persona])

        scores.append(
            ReportScore(
                persona=str(persona),
                score=score_val,
                verdict=verdict or "inconclusive",
                weaknesses=weaknesses,
                summary=summary,
            )
        )
    return scores


def _determine_item_status(
    state: dict | None,
    manifest: dict,
    approved_artifact: Path | None,
    checks: list[ReportCheck],
) -> str:
    # 1. Explicit outcome / termination_status fields take precedence.
    for src in (manifest, state):
        if not isinstance(src, dict):
            continue
        for key in ("outcome", "termination_status"):
            val = str(src.get(key) or "").strip().lower()
            if not val:
                continue
            if "approv" in val:
                return "approved"
            if "reject" in val or "fail" in val or "max_round" in val or "exhaust" in val:
                return "rejected"
            if val in ("partial", "stalled", "inconclusive"):
                return val

    # 2. Check raw `status` in state and manifest without assuming `completed == approved`.
    state_status = str((state or {}).get("status") or "").strip().lower()
    manifest_status = str(manifest.get("status") or "").strip().lower()

    for raw in (state_status, manifest_status):
        if "approv" in raw:
            return "approved"
        if "reject" in raw or "fail" in raw:
            return "rejected"
        if raw == "user_edited_mid_loop":
            return "stalled"
        if raw in ("in_progress", "running", "stalled", "partial"):
            return "in_progress" if raw == "running" else raw

    # 3. `completed` in REVIEW_STATE.json or RUN.json: inspect evidence of approval vs failure.
    if "completed" in (state_status, manifest_status):
        if any(not c.passed for c in checks):
            return "rejected"
        if approved_artifact is not None:
            return "approved"
        verdicts = (state or {}).get("last_verdicts")
        if isinstance(verdicts, dict) and verdicts:
            vals = [str(v).strip().lower() for v in verdicts.values()]
            positive = {"ready", "almost", "approve", "approved", "would take meeting", "true"}
            negative = {"not ready", "reject", "rejected", "fail", "false"}
            if any(v in negative for v in vals):
                return "rejected"
            if all(v in positive for v in vals):
                return "approved"
        scores = (state or {}).get("last_scores")
        if isinstance(scores, dict) and scores:
            nums = [n for n in (_coerce_int(v) for v in scores.values()) if n is not None]
            if nums and sum(1 for n in nums if n >= 6) >= max(1, int(0.75 * len(nums))):
                return "approved"
            if nums:
                return "rejected"
        if manifest_status == "completed" and not state:
            return "inconclusive"
        return "inconclusive"

    return "in_progress"


def build_review_loop(run_dir: Path, config: ReviewLoopConfig) -> ReportRun:
    run_dir = Path(run_dir).resolve()
    warnings: list[str] = []
    allowed_roots = allowed_roots_for_run(run_dir, _REPO_ROOT)

    manifest_raw, err = load_json_safe(run_dir / "RUN.json")
    if err:
        warnings.append(err)
    manifest = manifest_raw if isinstance(manifest_raw, dict) else {}

    skill = str(manifest.get("skill") or infer_skill_from_path(run_dir) or config.skill)
    roots = _search_roots(run_dir, manifest, allowed_roots, warnings)

    state_path, state_miss = _find_first(roots, ("REVIEW_STATE.json",), allowed_roots, run_dir)
    if state_miss:
        for root in roots:
            matches = [
                resolved
                for p in sorted(root.glob("REVIEW_STATE*.json"))
                for resolved in [resolve_allowed(p, allowed_roots)]
                if resolved is not None and resolved.is_file()
            ]
            if matches:
                state_path = matches[0]
                state_miss = None
                break
    if state_miss:
        warnings.append(state_miss)

    state_raw, state_err = load_json_safe(state_path) if state_path else (None, None)
    if state_err:
        warnings.append(state_err)
    state = state_raw if isinstance(state_raw, dict) else None

    review_doc, review_miss = _find_first(roots, ("AUTO_REVIEW.md",), allowed_roots, run_dir)
    if review_miss:
        warnings.append(review_miss)

    manifest_path, _ = _find_first(roots, ("MANIFEST.md",), allowed_roots, run_dir)

    draft_path: Path | None = None
    raw_draft_ref: str | None = None
    for src in (manifest, state):
        if not isinstance(src, dict):
            continue
        for key in ("draft_path", "input_draft", "source_draft", "draft"):
            if src.get(key):
                raw_draft_ref = str(src[key])
                draft_path = _resolve_candidate_path(raw_draft_ref, run_dir, allowed_roots)
                if draft_path is None:
                    warnings.append(f"skipped {key} outside allowed roots")
                break
        if raw_draft_ref:
            break
    if draft_path is None and not raw_draft_ref:
        draft_path, draft_miss = _find_first(
            roots, ("draft.md", "draft.txt", "draft.pptx"), allowed_roots, run_dir
        )
        if draft_miss:
            warnings.append(draft_miss)

    checks: list[ReportCheck] = []
    for verify_path in _glob_verify(roots, config.verify_globs, allowed_roots):
        checks.extend(_checks_from_verify(verify_path))
    if not checks and config.verify_globs:
        warnings.append(f"no verify JSON matched {config.verify_globs}")

    trace_dir = _select_trace_dir(
        run_dir, roots, manifest, state, config.trace_subdir, allowed_roots, warnings
    )
    traces_by_round, trace_warnings = _collect_traces_by_round(
        trace_dir, run_dir, allowed_roots
    )
    warnings.extend(trace_warnings)

    approved_artifact = _find_approved_artifact(
        run_dir, roots, manifest, state, config.approved_glob, allowed_roots
    )
    status = _determine_item_status(state, manifest, approved_artifact, checks)

    final_message: str | None = None
    if status == "approved":
        source_for_final = approved_artifact or (draft_path if draft_path and draft_path.is_file() else None)
        if source_for_final is not None:
            if source_for_final.suffix.lower() in _BINARY_SUFFIXES:
                final_message = (
                    f"[Binary {source_for_final.suffix} artifact approved: "
                    f"{display_rel_path(source_for_final, run_dir, _REPO_ROOT)}]"
                )
            else:
                try:
                    final_message = source_for_final.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    warnings.append(f"{source_for_final.name}: {exc}")

    slug = str(manifest.get("run_id") or run_dir.name)
    if draft_path and draft_path.exists():
        slug = draft_path.stem
    elif raw_draft_ref:
        slug = Path(raw_draft_ref).stem or slug
    slug = re.sub(r"[^a-z0-9-]+", "-", slug.lower()).strip("-") or "draft"

    title = (
        manifest.get("draft_title")
        or _title_from_markdown(draft_path)
        or _title_from_markdown(approved_artifact)
        or _title_from_markdown(review_doc, ignore_generic=True)
        or (draft_path.name if draft_path else None)
        or (Path(raw_draft_ref).name if raw_draft_ref else None)
        or slug
    )
    subtitle = str(state.get("format", config.skill)) if state else config.skill

    state_round = _coerce_int((state or {}).get("round")) or 0
    max_round = max([state_round, max(traces_by_round.keys(), default=0)])
    if max_round <= 0:
        max_round = 1

    # Cap total inline traces at MAX_INLINE_TRACES (12), preserving most recent rounds.
    round_trace_lists: dict[int, list[ReportTrace]] = {}
    for rn in range(1, max_round + 1):
        pmap = traces_by_round.get(rn, {})
        round_trace_lists[rn] = [
            ReportTrace(
                persona=p,
                round=rn,
                prompt=str(pmap[p].get("prompt") or ""),
                response=str(pmap[p].get("response") or ""),
                truncated=bool(
                    pmap[p].get("prompt_truncated") or pmap[p].get("response_truncated")
                ),
                raw_path=str(pmap[p].get("response_path") or pmap[p].get("prompt_path") or ""),
            )
            for p in sorted(pmap.keys())
        ]
    total_traces = sum(len(v) for v in round_trace_lists.values())
    if total_traces > MAX_INLINE_TRACES:
        budget = MAX_INLINE_TRACES
        for rn in range(max_round, 0, -1):
            cur = round_trace_lists[rn]
            if len(cur) <= budget:
                budget -= len(cur)
            else:
                round_trace_lists[rn] = cur[:budget]
                budget = 0
        warnings.append(
            f"[{total_traces - MAX_INLINE_TRACES} older persona trace(s) truncated]"
        )

    rounds: list[ReportRound] = []
    for rn in range(1, max_round + 1):
        scores = _build_scores_for_round(rn, max_round, traces_by_round.get(rn, {}), state)
        rounds.append(
            ReportRound(
                n=rn,
                message=(final_message or "") if rn == max_round else "",
                scores=scores,
                checks=checks if rn == max_round else [],
                traces=round_trace_lists.get(rn, []),
            )
        )

    metadata: dict[str, str] = {}
    if draft_path:
        metadata["draft_path"] = display_rel_path(draft_path, run_dir, _REPO_ROOT)
    if approved_artifact:
        metadata["approved_file"] = display_rel_path(approved_artifact, run_dir, _REPO_ROOT)
    if review_doc:
        metadata["review_doc"] = display_rel_path(review_doc, run_dir, _REPO_ROOT)
    if state_path:
        metadata["state_file"] = display_rel_path(state_path, run_dir, _REPO_ROOT)
    if state and state.get("format"):
        metadata["format"] = str(state["format"])
    if state_round:
        metadata["round"] = str(state_round)
        metadata["current_round"] = str(state_round)
    for src in (state, manifest):
        if not isinstance(src, dict):
            continue
        for meta_key in ("target", "platform", "scenario", "intent"):
            if src.get(meta_key) and meta_key not in metadata:
                metadata[meta_key] = str(src[meta_key])

    for suffix_key in ("target", "platform", "scenario", "intent"):
        if metadata.get(suffix_key):
            subtitle = f"{subtitle} / {metadata[suffix_key]}"
            break

    item = ReportItem(
        slug=slug,
        title=str(title),
        subtitle=subtitle,
        status=status,
        final_message=final_message,
        rounds=rounds,
        metadata=metadata,
        next_step_cta=manifest.get("next_step_cta"),
    )

    run_id = str(manifest.get("run_id") or run_dir.name)
    campaign = str(
        manifest.get("campaign_name")
        or manifest.get("campaign")
        or manifest.get("draft_name")
        or manifest.get("source_draft")
        or title
    )
    started = str(manifest.get("started_at") or (state or {}).get("timestamp") or "")
    completed = manifest.get("completed_at")
    if status in ("approved", "rejected") and not completed:
        completed = (state or {}).get("timestamp")

    reviewed_count = 1 if (state_round > 0 or traces_by_round or checks) else 0
    approved_count = 1 if status == "approved" else 0
    funnel: list[tuple[str, int]] = [
        ("submitted", 1),
        ("reviewed", reviewed_count),
        ("approved", approved_count),
    ]

    if status == "approved":
        run_status = "completed"
    elif status == "rejected":
        run_status = "completed"
    elif status == "inconclusive":
        run_status = "partial"
    else:
        run_status = status

    items = [] if status == "rejected" else [item]
    rejected_items = [item] if status == "rejected" else []

    return ReportRun(
        run_id=run_id,
        skill=skill,
        campaign=campaign,
        status=run_status,
        started_at=started,
        completed_at=str(completed) if completed else None,
        funnel=funnel,
        items=items,
        rejected_items=rejected_items,
        warnings=warnings,
        manifest_path=display_rel_path(manifest_path, run_dir, _REPO_ROOT) if manifest_path else None,
        schema_version=int(manifest.get("schema_version", 1)),
    )
