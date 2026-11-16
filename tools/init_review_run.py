#!/usr/bin/env python3
"""
init_review_run.py — RUN.json lifecycle manager for non-outbound skills.

Preserves flat `review-stage/` compatibility (`REVIEW_STATE.json`, `AUTO_REVIEW.md`,
`MANIFEST.md`, verify JSONs) while recording per-run `RUN.json` manifests and
archiving completed flat runs into `review-stage/<skill>/runs/<run_id>/` so
`generate_run_report.py` and `review-stage/index.html` work across all skills.

Subcommands:
    init --skill=<blog|social|linkedin|business-plan|application|cv|slides|market-research>
         --draft=<path-or-topic> [--stage-dir=review-stage] [--trace-dir=...] [--timestamp=...]
    finalize --status=<approved|rejected|partial|stalled|completed>
             [--approved-file=...] [--stage-dir=review-stage] [--run-dir=...]
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

TOOL_NAME = "init_review_run"
SCHEMA_VERSION = 2

VALID_SKILLS = {
    "blog",
    "social",
    "linkedin",
    "business-plan",
    "application",
    "cv",
    "slides",
    "market-research",
    "essay",
}

VALID_FINAL_STATUSES = {"approved", "rejected", "partial", "stalled", "completed"}

_FLAT_ARTIFACTS = (
    "RUN.json",
    "REVIEW_STATE.json",
    "AUTO_REVIEW.md",
    "MANIFEST.md",
    "report.html",
)


def now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return s[:48].rstrip("-") or "run"


def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _archive_prior_flat_run(stage_dir: Path) -> str | None:
    """Move a prior flat review-stage/RUN.json + sibling artifacts into an immutable archive dir."""
    run_json = stage_dir / "RUN.json"
    if not run_json.is_file():
        return None
    try:
        prev = json.loads(run_json.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(prev, dict):
        return None

    prev_skill = slugify(str(prev.get("skill") or "review"))
    prev_id = slugify(str(prev.get("run_id") or now_stamp())).replace("-", "_", 1)
    archive_dir = stage_dir / prev_skill / "runs" / prev_id
    if not archive_dir.exists():
        archive_dir.mkdir(parents=True, exist_ok=True)
        for fname in _FLAT_ARTIFACTS:
            src = stage_dir / fname
            if src.is_file():
                shutil.copy2(src, archive_dir / fname)

        for pat in ("verify_*.json", "count_chars*.json", "market_size*.json", "*_approved_*.*"):
            for src in stage_dir.glob(pat):
                if src.is_file():
                    shutil.copy2(src, archive_dir / src.name)

        archived_manifest = dict(prev)
        paths = dict(archived_manifest.get("paths") or {})
        paths["run_dir"] = str(archive_dir)
        paths["review_stage"] = str(archive_dir)
        paths["output_dir"] = str(archive_dir)
        if archived_manifest.get("approved_file"):
            af = Path(str(archived_manifest["approved_file"]))
            cand = archive_dir / af.name
            if cand.is_file():
                archived_manifest["approved_file"] = str(cand)
        archived_manifest["paths"] = paths
        atomic_write_json(archive_dir / "RUN.json", archived_manifest)

    # Clean flat prior-run artifacts from stage_dir so the new run starts uncontaminated.
    for fname in _FLAT_ARTIFACTS:
        src = stage_dir / fname
        if src.is_file():
            src.unlink(missing_ok=True)
    for pat in ("verify_*.json", "count_chars*.json", "market_size*.json", "*_approved_*.*"):
        for src in stage_dir.glob(pat):
            if src.is_file():
                src.unlink(missing_ok=True)

    return str(archive_dir)


def cmd_init(opts: dict) -> tuple[dict, int]:
    skill = opts["skill"]
    draft = opts["draft"]
    stage_dir = Path(opts["stage_dir"])
    stamp = opts["timestamp"] or now_stamp()
    draft_path = Path(draft)
    name_basis = draft_path.stem if draft.endswith((".md", ".txt", ".pptx")) else draft
    run_id = f"{stamp}_{slugify(name_basis)}"

    archived = None
    if skill == "market-research":
        run_dir = stage_dir / "market-research" / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        research_dir = Path(opts.get("research_dir") or "market-research")
        manifest = {
            "tool": TOOL_NAME,
            "schema_version": SCHEMA_VERSION,
            "skill": skill,
            "status": "in_progress",
            "started_at": now_iso(),
            "run_id": run_id,
            "campaign_name": name_basis,
            "topic": draft,
            "research_dir": str(research_dir),
            "paths": {
                "run_dir": str(run_dir),
                "research_dir": str(research_dir),
            },
        }
        atomic_write_json(run_dir / "RUN.json", manifest)
    else:
        stage_dir.mkdir(parents=True, exist_ok=True)
        existing_run = stage_dir / "RUN.json"
        if existing_run.is_file():
            try:
                cur = json.loads(existing_run.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                cur = None
            if (
                isinstance(cur, dict)
                and cur.get("status") == "in_progress"
                and cur.get("skill") == skill
                and cur.get("draft_path") == draft
            ):
                # Resuming the same active run — preserve flat REVIEW_STATE.json & RUN.json.
                return (
                    {
                        "tool": TOOL_NAME,
                        "schema_version": SCHEMA_VERSION,
                        "passed": True,
                        "checks": [
                            {
                                "name": "run_manifest_resumed",
                                "passed": True,
                                "detail": f"reused in-progress {existing_run}",
                            }
                        ],
                        "flags": [],
                        "run_id": str(cur.get("run_id") or run_id),
                        "run_dir": str(stage_dir),
                        "archived_prior_run": None,
                        "summary": f"resumed {skill} run {cur.get('run_id')}",
                    },
                    0,
                )
        archived = _archive_prior_flat_run(stage_dir)
        run_dir = stage_dir
        trace_dir = opts.get("trace_dir") or ""
        manifest = {
            "tool": TOOL_NAME,
            "schema_version": SCHEMA_VERSION,
            "skill": skill,
            "status": "in_progress",
            "started_at": now_iso(),
            "run_id": run_id,
            "campaign_name": draft_path.stem if draft_path.name else name_basis,
            "draft_path": draft,
            "paths": {
                "run_dir": str(run_dir),
                "review_stage": str(stage_dir),
                **({"trace_dir": str(trace_dir)} if trace_dir else {}),
            },
        }
        atomic_write_json(run_dir / "RUN.json", manifest)

    return (
        {
            "tool": TOOL_NAME,
            "schema_version": SCHEMA_VERSION,
            "passed": True,
            "checks": [
                {
                    "name": "run_manifest_initialized",
                    "passed": True,
                    "detail": f"wrote {run_dir / 'RUN.json'} for skill={skill}",
                }
            ],
            "flags": [],
            "run_id": run_id,
            "run_dir": str(run_dir),
            "archived_prior_run": archived,
            "summary": f"initialized {skill} run {run_id}",
        },
        0,
    )


def cmd_finalize(opts: dict) -> tuple[dict, int]:
    stage_dir = Path(opts["stage_dir"])
    run_dir = Path(opts["run_dir"]) if opts.get("run_dir") else stage_dir
    run_json = run_dir / "RUN.json"
    if not run_json.is_file():
        return (
            {
                "tool": TOOL_NAME,
                "schema_version": SCHEMA_VERSION,
                "passed": False,
                "checks": [],
                "flags": ["run_not_found"],
                "summary": f"RUN.json not found in {run_dir}",
                "error": "FileNotFoundError",
            },
            2,
        )

    try:
        manifest = json.loads(run_json.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return (
            {
                "tool": TOOL_NAME,
                "schema_version": SCHEMA_VERSION,
                "passed": False,
                "checks": [],
                "flags": ["manifest_invalid"],
                "summary": f"could not parse RUN.json: {exc}",
                "error": type(exc).__name__,
            },
            2,
        )
    if not isinstance(manifest, dict):
        return (
            {
                "tool": TOOL_NAME,
                "schema_version": SCHEMA_VERSION,
                "passed": False,
                "checks": [],
                "flags": ["manifest_invalid"],
                "summary": "RUN.json must be a JSON object",
                "error": "TypeError",
            },
            2,
        )

    req_status = opts["status"]
    manifest["outcome"] = req_status
    manifest["status"] = "completed" if req_status in ("approved", "completed") else req_status
    manifest["completed_at"] = now_iso()
    if opts.get("approved_file"):
        manifest["approved_file"] = opts["approved_file"]

    # Snapshot market-research artifacts into the per-run dir when finalizing market-research.
    if manifest.get("skill") == "market-research":
        res_dir = Path(str(manifest.get("research_dir") or "market-research"))
        for fname in ("MARKET_RESEARCH.md", "MARKET_RESEARCH.json", "RESEARCH_PLAN.json"):
            src = res_dir / fname
            if src.is_file() and (run_dir / fname).resolve() != src.resolve():
                shutil.copy2(src, run_dir / fname)

    atomic_write_json(run_json, manifest)
    return (
        {
            "tool": TOOL_NAME,
            "schema_version": SCHEMA_VERSION,
            "passed": True,
            "checks": [
                {
                    "name": "run_manifest_finalized",
                    "passed": True,
                    "detail": f"updated {run_json} outcome={req_status}",
                }
            ],
            "flags": [],
            "run_dir": str(run_dir),
            "status": manifest["status"],
            "outcome": req_status,
            "summary": f"finalized {run_json} with outcome={req_status}",
        },
        0,
    )


def parse_args(argv: list[str]) -> dict:
    if len(argv) < 2 or argv[1] not in ("init", "finalize"):
        raise SystemExit(
            "usage: init_review_run.py <init|finalize> [options]"
        )
    cmd = argv[1]
    opts: dict[str, str] = {"cmd": cmd, "stage_dir": "review-stage", "timestamp": ""}
    for arg in argv[2:]:
        if arg.startswith("--skill="):
            val = arg.split("=", 1)[1]
            if val not in VALID_SKILLS:
                raise SystemExit(f"unknown skill '{val}'; expected one of {sorted(VALID_SKILLS)}")
            opts["skill"] = val
        elif arg.startswith("--draft="):
            opts["draft"] = arg.split("=", 1)[1]
        elif arg.startswith("--stage-dir="):
            opts["stage_dir"] = arg.split("=", 1)[1]
        elif arg.startswith("--trace-dir="):
            opts["trace_dir"] = arg.split("=", 1)[1]
        elif arg.startswith("--research-dir="):
            opts["research_dir"] = arg.split("=", 1)[1]
        elif arg.startswith("--timestamp="):
            opts["timestamp"] = arg.split("=", 1)[1]
        elif arg.startswith("--status="):
            val = arg.split("=", 1)[1]
            if val not in VALID_FINAL_STATUSES:
                raise SystemExit(
                    f"invalid --status='{val}'; expected one of {sorted(VALID_FINAL_STATUSES)}"
                )
            opts["status"] = val
        elif arg.startswith("--approved-file="):
            opts["approved_file"] = arg.split("=", 1)[1]
        elif arg.startswith("--run-dir="):
            opts["run_dir"] = arg.split("=", 1)[1]
        else:
            raise SystemExit(f"unknown flag: {arg}")

    if cmd == "init":
        if not opts.get("skill") or not opts.get("draft"):
            raise SystemExit("init requires --skill=<name> and --draft=<path-or-topic>")
    elif cmd == "finalize":
        if not opts.get("status"):
            raise SystemExit("finalize requires --status=<approved|rejected|partial|stalled|completed>")
    return opts


def main(argv: list[str]) -> int:
    try:
        opts = parse_args(argv)
    except SystemExit as exc:
        sys.stdout.write(
            json.dumps(
                {
                    "tool": TOOL_NAME,
                    "schema_version": SCHEMA_VERSION,
                    "passed": False,
                    "checks": [],
                    "flags": ["argument_error"],
                    "summary": str(exc),
                    "error": "ArgumentError",
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )
        return 2

    try:
        if opts["cmd"] == "init":
            payload, code = cmd_init(opts)
        else:
            payload, code = cmd_finalize(opts)
    except OSError as exc:
        payload = {
            "tool": TOOL_NAME,
            "schema_version": SCHEMA_VERSION,
            "passed": False,
            "checks": [],
            "flags": ["io_error"],
            "summary": str(exc),
            "error": type(exc).__name__,
        }
        code = 2

    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv))
