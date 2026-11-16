#!/usr/bin/env python3
"""
generate_run_report.py — self-contained HTML report for auto-*-review-loop runs.

Usage:
    bash tools/run.sh generate_run_report.py <run_dir>
    bash tools/run.sh generate_run_report.py --index
    bash tools/run.sh generate_run_report.py <run_dir> --update-golden
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools.report_adapters import get_adapter, infer_skill_from_path, make_jinja_env
from tools.report_adapters._helpers import (
    atomic_write,
    load_json_safe,
    load_json_strict,
    resolve_under,
)
from tools.report_adapters.model import ReportRun

TOOL_NAME = "generate_run_report"
SCHEMA_VERSION = 1
CACHE_SCHEMA_VERSION = 2
DEFAULT_REVIEW_STAGE = Path("review-stage")
CACHE_FILENAME = ".report-index.cache.json"
INDEX_FILENAME = "index.html"
REPORT_FILENAME = "report.html"

_WATCHED_ARTIFACTS = (
    "RUN.json",
    "prospect_state.jsonl",
    "REVIEW_STATE.json",
    "AUTO_REVIEW.md",
    "02_enrichment/enriched_profiles.normalized.json",
    "03_qualification/qualified_prospects.json",
    "03_qualification/rejected_prospects.json",
    "04_messages/candidate_messages.jsonl",
    "06_exports/approved_messages.jsonl",
    "06_exports/approved_messages.csv",
    "06_exports/rejected_messages.jsonl",
    "MARKET_RESEARCH.json",
    "MARKET_RESEARCH.md",
    "report.html",
)


@dataclass
class IndexRow:
    run_id: str
    skill: str
    campaign: str
    status: str
    started_at: str
    run_dir: str
    report_path: str | None
    qualified: int
    approved: int
    enriched: int
    error: str | None = None


def repo_root() -> Path:
    return _REPO_ROOT


def templates_dir() -> Path:
    return repo_root() / "templates" / "report"


def review_stage_root() -> Path:
    return repo_root() / DEFAULT_REVIEW_STAGE


def cache_path(review_root: Path | None = None) -> Path:
    root = review_root.resolve() if review_root is not None else review_stage_root()
    return root / CACHE_FILENAME


def resolve_run_dir(path: Path) -> Path:
    cand = Path(path)
    if not cand.exists() and not cand.is_absolute():
        alt = repo_root() / cand
        if alt.exists():
            cand = alt
    resolved = cand.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"run directory not found: {path}")
    if not resolved.is_dir():
        raise NotADirectoryError(f"not a directory: {path}")
    return resolved


def read_skill(run_dir: Path) -> str:
    run_json = run_dir / "RUN.json"
    if not run_json.exists():
        raise FileNotFoundError(f"RUN.json not found in {run_dir}")
    data = load_json_strict(run_json)
    skill = data.get("skill")
    if skill:
        return str(skill)
    inferred = infer_skill_from_path(run_dir)
    if inferred:
        return inferred
    raise ValueError(f"RUN.json in {run_dir} has no skill field and path inference failed")


def render_run_html(run: ReportRun, env) -> str:
    template = env.get_template("run.html.j2")
    return template.render(run=run)


def render_index_html(rows: list[IndexRow], env) -> str:
    template = env.get_template("index.html.j2")
    return template.render(rows=rows, generated_at=_now_iso())


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _run_fingerprint(run_dir: Path) -> str:
    h = hashlib.sha256()
    for rel in _WATCHED_ARTIFACTS:
        p = run_dir / rel
        if p.exists():
            try:
                st = p.stat()
                h.update(f"{rel}:1:{st.st_mtime_ns}:{st.st_size}\n".encode("utf-8"))
            except OSError:
                h.update(f"{rel}:err\n".encode("utf-8"))
        else:
            h.update(f"{rel}:0\n".encode("utf-8"))
    return h.hexdigest()


def _load_cache(review_root: Path) -> dict:
    path = cache_path(review_root)
    if not path.exists():
        return {"schema_version": CACHE_SCHEMA_VERSION, "entries": {}}
    data, err = load_json_safe(path)
    if err or not isinstance(data, dict):
        return {"schema_version": CACHE_SCHEMA_VERSION, "entries": {}}
    if data.get("schema_version") != CACHE_SCHEMA_VERSION:
        return {"schema_version": CACHE_SCHEMA_VERSION, "entries": {}}
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return {"schema_version": CACHE_SCHEMA_VERSION, "entries": {}}
    return {"schema_version": CACHE_SCHEMA_VERSION, "entries": entries}


def _save_cache(review_root: Path, cache: dict) -> None:
    cpath = cache_path(review_root)
    cpath.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(
        json.dumps(cache, ensure_ascii=False, indent=2) + "\n",
        cpath,
    )


def _funnel_count(funnel: list[tuple[str, int]], *stages: str) -> int:
    for stage in stages:
        for name, count in funnel:
            if name == stage:
                return count
    return 0


def _compute_report_href(run_dir: Path, review_root: Path) -> str | None:
    report_file = run_dir / REPORT_FILENAME
    if not report_file.is_file():
        return None
    resolved_report = resolve_under(review_root.resolve(), report_file)
    if resolved_report is None:
        return None
    return resolved_report.relative_to(review_root.resolve()).as_posix()


def _build_index_row(
    run_dir: Path,
    report: ReportRun | None,
    error: str | None,
    review_root: Path,
) -> IndexRow:
    run_json_path = run_dir / "RUN.json"
    manifest_raw, _ = load_json_safe(run_json_path)
    manifest = manifest_raw if isinstance(manifest_raw, dict) else {}
    funnel = report.funnel if report else []
    status = report.status if report else str(manifest.get("status", "error"))
    if error:
        status = "error"
    report_href = _compute_report_href(run_dir, review_root)
    enriched = _funnel_count(funnel, "enriched", "submitted", "init", "gathered")
    qualified = _funnel_count(funnel, "qualified", "reviewed", "synthesized")
    approved = _funnel_count(funnel, "approved")
    return IndexRow(
        run_id=str(manifest.get("run_id") or run_dir.name),
        skill=str(
            report.skill
            if report
            else manifest.get("skill") or infer_skill_from_path(run_dir) or "unknown"
        ),
        campaign=str(
            report.campaign
            if report
            else manifest.get("campaign_name") or manifest.get("campaign") or run_dir.name
        ),
        status=status,
        started_at=str(report.started_at if report else manifest.get("started_at") or ""),
        run_dir=str(run_dir),
        report_path=report_href,
        enriched=enriched,
        qualified=qualified,
        approved=approved,
        error=error,
    )


def scan_runs(review_root: Path, env, *, rebuild_all: bool = False) -> list[IndexRow]:
    review_root_resolved = review_root.resolve()
    if not review_root_resolved.exists():
        return []

    cache = _load_cache(review_root_resolved)
    entries: dict = cache.setdefault("entries", {})
    rows: list[IndexRow] = []
    seen_dirs: set[str] = set()

    run_json_files = sorted(review_root_resolved.glob("**/RUN.json"))
    for run_json in run_json_files:
        if run_json.is_symlink() or run_json.parent.is_symlink():
            continue
        resolved_dir = resolve_under(review_root_resolved, run_json.parent)
        if resolved_dir is None:
            continue
        key = str(resolved_dir)
        if key in seen_dirs:
            continue
        seen_dirs.add(key)

        fingerprint = _run_fingerprint(resolved_dir)
        cached = entries.get(key)
        cached_row = cached.get("row") if isinstance(cached, dict) else None
        # Only cache terminal runs; in_progress runs can transition to `stalled`
        # purely from elapsed wall-clock time without any file modification.
        use_cache = (
            not rebuild_all
            and isinstance(cached, dict)
            and cached.get("fingerprint") == fingerprint
            and isinstance(cached_row, dict)
            and cached_row.get("status") in ("completed", "failed")
            and not cached.get("error")
        )
        if use_cache:
            try:
                row_data = dict(cached["row"])
                row_data["report_path"] = _compute_report_href(
                    resolved_dir, review_root_resolved
                )
                rows.append(IndexRow(**row_data))
                continue
            except TypeError:
                pass

        error: str | None = None
        report: ReportRun | None = None
        try:
            skill = read_skill(resolved_dir)
            adapter = get_adapter(skill)
            if adapter is None:
                raise ValueError(f"no adapter registered for skill: {skill}")
            report = adapter(resolved_dir)
            row = _build_index_row(resolved_dir, report, None, review_root_resolved)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            row = _build_index_row(resolved_dir, None, error, review_root_resolved)

        rows.append(row)
        entries[key] = {
            "fingerprint": fingerprint,
            "row": asdict(row),
            "error": error,
        }

    pinned: list[IndexRow] = []
    rest: list[IndexRow] = []
    busy = {"in_progress", "partial", "stalled"}
    for row in rows:
        (pinned if row.status in busy else rest).append(row)
    pinned.sort(key=lambda r: r.started_at or "", reverse=True)
    rest.sort(key=lambda r: r.started_at or "", reverse=True)
    rows = pinned + rest
    _save_cache(review_root_resolved, cache)
    return rows


def generate_single_run(
    run_dir: Path,
    env,
    *,
    update_golden: bool = False,
) -> ReportRun:
    skill = read_skill(run_dir)
    adapter = get_adapter(skill)
    if adapter is None:
        raise ValueError(f"no adapter registered for skill: {skill!r}")
    report = adapter(run_dir)
    html = render_run_html(report, env)
    target = run_dir / REPORT_FILENAME
    atomic_write(html, target)

    if update_golden:
        golden = run_dir / "expected_report.html"
        atomic_write(html, golden)

    return report


def write_index(review_root: Path, env) -> Path:
    review_root_resolved = review_root.resolve()
    review_root_resolved.mkdir(parents=True, exist_ok=True)
    rows = scan_runs(review_root_resolved, env)
    html = render_index_html(rows, env)
    index_path = review_root_resolved / INDEX_FILENAME
    atomic_write(html, index_path)
    return index_path


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        emit_result(
            False,
            f"argument error: {message}",
            flags=["argument_error"],
            error="ArgumentError",
        )
        raise SystemExit(2)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = _JsonArgumentParser(description="Generate HTML run reports")
    parser.add_argument(
        "run_dir",
        nargs="?",
        help="Run directory containing RUN.json",
    )
    parser.add_argument(
        "--index",
        action="store_true",
        help="Regenerate review-stage/index.html only",
    )
    parser.add_argument(
        "--update-golden",
        action="store_true",
        help="Write expected_report.html beside report.html (fixture re-baseline)",
    )
    parser.add_argument(
        "--review-root",
        default=str(DEFAULT_REVIEW_STAGE),
        help="Review stage root for index scan (default: review-stage)",
    )
    return parser.parse_args(argv[1:])


def emit_result(passed: bool, summary: str, **extra) -> None:
    payload = {
        "tool": TOOL_NAME,
        "schema_version": SCHEMA_VERSION,
        "passed": passed,
        "checks": extra.pop("checks", []),
        "flags": extra.pop("flags", []),
        "summary": summary,
        **extra,
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def main(argv: list[str]) -> int:
    try:
        args = parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        env = make_jinja_env(templates_dir())
    except ModuleNotFoundError as exc:
        if exc.name in ("jinja2", "markupsafe"):
            emit_result(
                False,
                f"missing optional dependency '{exc.name}' required for HTML reports (pip install -r requirements-optional.txt)",
                flags=["missing_dependency"],
                error=f"ModuleNotFoundError: {exc}",
            )
            return 2
        emit_result(False, f"{type(exc).__name__}: {exc}", flags=["render_error"])
        return 1

    review_root = Path(args.review_root)
    if not review_root.is_absolute():
        review_root = repo_root() / review_root

    try:
        if args.index and not args.run_dir:
            index_path = write_index(review_root.resolve(), env)
            emit_result(
                True,
                f"wrote {index_path}",
                index_path=str(index_path),
            )
            return 0

        if not args.run_dir:
            emit_result(
                False,
                "usage: generate_run_report.py <run_dir> | --index",
                flags=["argument_error"],
            )
            return 2

        run_dir = resolve_run_dir(Path(args.run_dir))
        report = generate_single_run(run_dir, env, update_golden=args.update_golden)
        index_path = write_index(review_root.resolve(), env)
        emit_result(
            True,
            f"wrote {run_dir / REPORT_FILENAME} and {index_path}",
            run_dir=str(run_dir),
            report_path=str(run_dir / REPORT_FILENAME),
            index_path=str(index_path),
            skill=report.skill,
            status=report.status,
        )
        return 0

    except (FileNotFoundError, NotADirectoryError) as exc:
        emit_result(False, str(exc), flags=["run_not_found"])
        return 2
    except ValueError as exc:
        emit_result(False, str(exc), flags=["adapter_error"])
        return 2
    except Exception as exc:
        emit_result(False, f"{type(exc).__name__}: {exc}", flags=["render_error"])
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
