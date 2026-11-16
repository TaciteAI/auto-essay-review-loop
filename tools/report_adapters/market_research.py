"""market-research run dir → ReportRun."""

from __future__ import annotations

import re
from pathlib import Path

from . import infer_skill_from_path, register
from ._helpers import (
    allowed_roots_for_run,
    build_item_skeleton,
    display_rel_path,
    load_json_safe,
    resolve_allowed,
)
from .model import ReportCheck, ReportRound, ReportRun

SKILL_KEY = "market-research"
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _resolve_candidate_dir(
    raw_value: str, run_dir: Path, allowed_roots: list[Path]
) -> Path | None:
    p = Path(raw_value)
    candidates = [p] if p.is_absolute() else [run_dir / p, _REPO_ROOT / p]
    for cand in candidates:
        resolved = resolve_allowed(cand, allowed_roots)
        if resolved is not None and resolved.is_dir():
            return resolved
    return None


def _search_roots(
    run_dir: Path, manifest: dict, allowed_roots: list[Path], warnings: list[str]
) -> list[Path]:
    roots: list[Path] = [run_dir]
    paths_obj = manifest.get("paths") if isinstance(manifest.get("paths"), dict) else {}
    for src in (manifest, paths_obj):
        for key in ("output_dir", "research_dir", "market_research_dir"):
            if src.get(key):
                resolved = _resolve_candidate_dir(str(src[key]), run_dir, allowed_roots)
                if resolved is not None:
                    roots.append(resolved)
                else:
                    warnings.append(f"skipped {key} outside allowed roots or missing")
    if run_dir.name == "runs" and run_dir.parent.exists():
        cand = resolve_allowed(run_dir.parent.parent, allowed_roots)
        if cand is not None:
            roots.append(cand)
    parent = run_dir.parent
    if parent.name == "runs" and parent.parent.exists():
        cand = resolve_allowed(parent.parent, allowed_roots)
        if cand is not None:
            roots.append(cand)
    nested = resolve_allowed(run_dir / "market-research", allowed_roots)
    if nested is not None and nested.is_dir():
        roots.append(nested)
    if _REPO_ROOT.resolve() in allowed_roots and (_REPO_ROOT / "market-research").is_dir():
        roots.append((_REPO_ROOT / "market-research").resolve())

    seen: set[str] = set()
    out: list[Path] = []
    for root in roots:
        key = str(root.resolve())
        if key not in seen:
            seen.add(key)
            out.append(root.resolve())
    return out


def _find_artifact(
    roots: list[Path], name: str, allowed_roots: list[Path]
) -> tuple[Path | None, str | None]:
    for root in roots:
        for cand in (root / name, root / "market-research" / name):
            resolved = resolve_allowed(cand, allowed_roots)
            if resolved is not None and resolved.is_file():
                return resolved, None
    return None, f"not found: {name}"


def _title_from_md(path: Path | None) -> str | None:
    if not path or not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()
    return None


def _checks_from_json(data: dict | None, fallback_name: str) -> list[ReportCheck]:
    if not isinstance(data, dict):
        return []
    checks: list[ReportCheck] = []
    raw_checks = data.get("checks")
    if isinstance(raw_checks, list):
        for row in raw_checks:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or row.get("flag") or "check")
            passed = row.get("passed")
            if passed is None:
                passed = not bool(row.get("severity") in ("critical", "error"))
            checks.append(
                ReportCheck(
                    name=name,
                    passed=bool(passed),
                    detail=str(row.get("detail") or row.get("message") or ""),
                )
            )
    if not checks and "passed" in data:
        checks.append(
            ReportCheck(
                name=str(data.get("tool", fallback_name)),
                passed=bool(data.get("passed")),
                detail=str(data.get("summary", "")),
            )
        )
    return checks


def _normalize_topic(raw_topic: object, fallback: str) -> tuple[str, str | None, str | None]:
    if isinstance(raw_topic, dict):
        cat = str(raw_topic.get("category") or fallback).strip() or fallback
        icp = str(raw_topic.get("icp")).strip() if raw_topic.get("icp") else None
        geo = str(raw_topic.get("geo")).strip() if raw_topic.get("geo") else None
        return cat, icp, geo
    if isinstance(raw_topic, str) and raw_topic.strip():
        return raw_topic.strip(), None, None
    return fallback, None, None


@register(SKILL_KEY)
def build(run_dir: Path) -> ReportRun:
    run_dir = Path(run_dir).resolve()
    warnings: list[str] = []
    allowed_roots = allowed_roots_for_run(run_dir, _REPO_ROOT)

    manifest_raw, err = load_json_safe(run_dir / "RUN.json")
    if err:
        warnings.append(err)
    manifest = manifest_raw if isinstance(manifest_raw, dict) else {}

    skill = str(manifest.get("skill") or infer_skill_from_path(run_dir) or SKILL_KEY)
    roots = _search_roots(run_dir, manifest, allowed_roots, warnings)

    json_path, json_miss = _find_artifact(roots, "MARKET_RESEARCH.json", allowed_roots)
    if json_miss:
        warnings.append(json_miss)
    md_path, md_miss = _find_artifact(roots, "MARKET_RESEARCH.md", allowed_roots)
    if md_miss:
        warnings.append(md_miss)
    plan_path, plan_miss = _find_artifact(roots, "RESEARCH_PLAN.json", allowed_roots)
    if plan_miss:
        warnings.append(plan_miss)

    research_raw, r_err = load_json_safe(json_path) if json_path else (None, None)
    if r_err:
        warnings.append(r_err)
    research_data = research_raw if isinstance(research_raw, dict) else None

    plan_raw, p_err = load_json_safe(plan_path) if plan_path else (None, None)
    if p_err:
        warnings.append(p_err)
    plan_data = plan_raw if isinstance(plan_raw, dict) else None

    raw_topic = (
        (research_data or {}).get("topic")
        or (plan_data or {}).get("topic")
        or manifest.get("topic")
        or manifest.get("campaign_name")
        or manifest.get("campaign")
    )
    topic_label, topic_icp, topic_geo = _normalize_topic(raw_topic, run_dir.name)
    title = _title_from_md(md_path) or topic_label
    raw_slug = str(manifest.get("run_id") or run_dir.name)
    slug = re.sub(r"[^a-z0-9-]+", "-", raw_slug.lower()).strip("-") or "market-research"

    checks = _checks_from_json(
        research_data, json_path.stem if json_path else "market_research_fetch"
    )

    outcome = str(manifest.get("outcome") or "").strip().lower()
    if outcome in ("rejected", "failed") or (
        research_data is not None and research_data.get("passed") is False
    ):
        status = "rejected"
    elif md_path and research_data is not None and research_data.get("passed") is True:
        status = "approved"
    elif outcome == "approved" and md_path:
        status = "approved"
    else:
        status = "in_progress"

    final_message: str | None = None
    if md_path and status == "approved":
        try:
            final_message = md_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            warnings.append(f"{md_path.name}: {exc}")

    metadata: dict[str, str] = {"topic": topic_label}
    if topic_icp:
        metadata["profile_icp"] = topic_icp
    if topic_geo:
        metadata["profile_geo"] = topic_geo
    if md_path:
        metadata["research_doc"] = display_rel_path(md_path, run_dir, _REPO_ROOT)
    if json_path:
        metadata["research_json"] = display_rel_path(json_path, run_dir, _REPO_ROOT)
    if plan_path:
        metadata["research_plan"] = display_rel_path(plan_path, run_dir, _REPO_ROOT)

    raw_dir: Path | None = None
    for r in roots:
        for cand in (r / "raw", r / "market-research" / "raw"):
            resolved = resolve_allowed(cand, allowed_roots)
            if resolved is not None and resolved.is_dir():
                raw_dir = resolved
                break
        if raw_dir:
            break
    if raw_dir:
        raw_files = [
            p
            for pat in ("*.json", "local-*.md")
            for p in raw_dir.glob(pat)
            if resolve_allowed(p, allowed_roots) is not None and p.is_file()
        ]
        metadata["profile_raw_sources"] = str(len(raw_files))

    if status == "rejected" and research_data and research_data.get("flags"):
        flags_list = [str(f) for f in (research_data.get("flags") or [])]
        if flags_list:
            metadata["blockers"] = "; ".join(flags_list)

    item = build_item_skeleton(slug, title=title, subtitle=SKILL_KEY, status=status)
    item.final_message = final_message
    item.rounds = [ReportRound(n=1, message=final_message or "", checks=checks)]
    item.metadata = metadata

    run_id = str(manifest.get("run_id") or run_dir.name)
    started = str(
        manifest.get("started_at")
        or (research_data or {}).get("timestamp")
        or (plan_data or {}).get("timestamp")
        or ""
    )
    completed = manifest.get("completed_at")
    if status in ("approved", "rejected") and not completed:
        completed = (research_data or {}).get("timestamp")

    run_status = "completed" if status in ("approved", "rejected") else status
    items = [] if status == "rejected" else [item]
    rejected_items = [item] if status == "rejected" else []

    manifest_md = resolve_allowed(run_dir / "MANIFEST.md", allowed_roots)
    return ReportRun(
        run_id=run_id,
        skill=skill,
        campaign=topic_label,
        status=run_status,
        started_at=started,
        completed_at=str(completed) if completed else None,
        funnel=[
            ("gathered", 1 if (plan_path or raw_dir or json_path) else 0),
            ("synthesized", 1 if md_path else 0),
            ("approved", 1 if status == "approved" else 0),
        ],
        items=items,
        rejected_items=rejected_items,
        warnings=warnings,
        manifest_path=display_rel_path(manifest_md, run_dir, _REPO_ROOT)
        if (manifest_md and manifest_md.is_file())
        else None,
        schema_version=int(manifest.get("schema_version", 1)),
    )
