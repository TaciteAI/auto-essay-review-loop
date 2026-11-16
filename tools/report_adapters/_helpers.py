"""Shared helpers for report adapters."""

from __future__ import annotations

import difflib
import json
import os
import re
import tempfile
import urllib.parse
from pathlib import Path

from .model import ReportItem

TRACE_TRUNCATE_BYTES = 5 * 1024
MAX_INLINE_TRACES = 12
MAX_INLINE_CARDS = 100

_SECRET_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{16,}"), "[REDACTED]"),
    (re.compile(r"sk-[A-Za-z0-9_-]{16,}"), "[REDACTED]"),
    (re.compile(r"apify_api_[A-Za-z0-9_-]{12,}"), "[REDACTED]"),
    (re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"), "[REDACTED]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "[REDACTED]"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED]"),
    (re.compile(r"AIza[0-9A-Za-z_-]{30,}"), "[REDACTED]"),
    (re.compile(r"xox[baprs]-[A-Za-z0-9-]{16,}"), "[REDACTED]"),
    (
        re.compile(
            r"([?&](?:token|api_key|apikey|access_token)=)[^&\s\"'<>]+",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"\b((?:OPENAI_API_KEY|APIFY_TOKEN|ANTHROPIC_API_KEY|GITHUB_TOKEN|GH_TOKEN)\s*=\s*)[^\s\"'<>]+"
        ),
        r"\1[REDACTED]",
    ),
]

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def load_json_strict(path: Path) -> dict:
    """Raises FileNotFoundError, JSONDecodeError, or ValueError if non-object."""
    text = Path(path).read_text(encoding="utf-8")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"{Path(path).name}: expected a JSON object")
    return data


def load_json_safe(path: Path) -> tuple[object | None, str | None]:
    """Returns (data, None) on success, (None, error_msg) on miss/malformed."""
    p = Path(path)
    if not p.exists():
        return None, f"FileNotFoundError: {p.name}"
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"{type(exc).__name__}: {p.name}: {exc}"
    try:
        return json.loads(text), None
    except json.JSONDecodeError as exc:
        return None, f"JSONDecodeError ({p.name}): line {exc.lineno} col {exc.colno}: {exc.msg}"


def build_item_skeleton(
    slug: str,
    *,
    title: str = "",
    subtitle: str = "",
    status: str = "in_progress",
) -> ReportItem:
    """Minimal ReportItem scaffold adapters fill in."""
    return ReportItem(
        slug=slug,
        title=title or slug,
        subtitle=subtitle,
        status=status,
    )


def mask_secrets(text: str) -> str:
    """Redact known secret patterns."""
    if not text:
        return text
    out = text
    for pattern, repl in _SECRET_REPLACEMENTS:
        out = pattern.sub(repl, out)
    return out


def truncate_trace(content: str, *, max_bytes: int = TRACE_TRUNCATE_BYTES) -> tuple[str, bool]:
    """Truncate trace text to max_bytes (UTF-8). Returns (text, was_truncated)."""
    if not content:
        return content, False
    encoded = content.encode("utf-8")
    if len(encoded) <= max_bytes:
        return content, False
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return truncated + "\n[truncated]", True


def mask_and_truncate_trace(
    content: str, *, max_bytes: int = TRACE_TRUNCATE_BYTES
) -> tuple[str, bool]:
    """Mask secrets BEFORE truncating so tokens crossing max_bytes never leak."""
    if not content:
        return content, False
    return truncate_trace(mask_secrets(content), max_bytes=max_bytes)


def snapshot_read_jsonl(path: Path) -> tuple[list[dict], list[str]]:
    """
    Read JSONL in memory without creating temporary files inside run_dir.
    Drops an incomplete trailing line without warning (in-flight write),
    while accepting valid final JSON objects without a trailing newline and
    warning on malformed complete lines or non-object rows.
    """
    p = Path(path)
    if not p.exists():
        return [], [f"FileNotFoundError: {p.name}"]

    try:
        raw = p.read_bytes().decode("utf-8", errors="replace")
    except OSError as exc:
        return [], [f"{type(exc).__name__}: {p.name}: {exc}"]

    has_trailing_newline = raw.endswith("\n")
    lines = raw.splitlines()
    rows: list[dict] = []
    warnings: list[str] = []
    for i, line in enumerate(lines):
        is_last = i == len(lines) - 1
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            if is_last and not has_trailing_newline:
                # Trailing partial write in flight — ignore silently.
                continue
            warnings.append(f"{p.name}:{i + 1}: {exc}")
            continue
        if not isinstance(parsed, dict):
            warnings.append(f"{p.name}:{i + 1}: expected JSON object")
            continue
        rows.append(parsed)
    return rows, warnings


def atomic_write(content: str, target: Path) -> None:
    """Same-dir temp file + fsync + os.replace for atomic replacement."""
    target_path = Path(target)
    if target_path.is_symlink():
        raise ValueError(f"refusing to overwrite symlink target: {target_path}")
    target_resolved = target_path.resolve()
    target_resolved.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=target_resolved.parent,
        delete=False,
        suffix=".tmp",
        prefix=target_resolved.name + ".",
    ) as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())
        tmp_path = Path(handle.name)
    os.replace(tmp_path, target_resolved)


def resolve_under(base: Path, candidate: Path) -> Path | None:
    """Resolve candidate; return None if it escapes base (path traversal guard)."""
    try:
        base_resolved = base.resolve()
        resolved = candidate.resolve()
    except OSError:
        return None
    try:
        resolved.relative_to(base_resolved)
    except ValueError:
        return None
    return resolved


def allowed_roots_for_run(run_dir: Path, repo_root: Path | None = None) -> list[Path]:
    """Return allowed containment roots: always run_dir; include repo_root only when run_dir resides inside repo_root."""
    run_resolved = run_dir.resolve()
    roots = [run_resolved]
    if repo_root is not None:
        repo_resolved = repo_root.resolve()
        if resolve_under(repo_resolved, run_resolved) is not None and repo_resolved != run_resolved:
            roots.append(repo_resolved)
    return roots


def resolve_allowed(candidate: Path, allowed_roots: list[Path]) -> Path | None:
    """Resolve candidate and return it iff it sits inside at least one allowed root."""
    for base in allowed_roots:
        resolved = resolve_under(base, candidate)
        if resolved is not None:
            return resolved
    return None


def display_rel_path(path: Path, run_dir: Path, repo_root: Path | None = None) -> str:
    """Format a path relative to run_dir or repo_root so host paths never leak into HTML."""
    try:
        resolved = path.resolve()
    except OSError:
        return path.name
    for base in (run_dir, repo_root):
        if base is None:
            continue
        try:
            return resolved.relative_to(base.resolve()).as_posix()
        except ValueError:
            continue
    return path.name


def safe_http_url(raw: object) -> str | None:
    """Allow only clean http(s) URLs with a hostname (blocks javascript:/data:/vbscript:)."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or _CONTROL_RE.search(s):
        return None
    try:
        parsed = urllib.parse.urlparse(s)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return s


def compute_diff_lines(old_text: str, new_text: str) -> list[tuple[str, str]]:
    """Sequence-aware line diff returning [('ctx'|'del'|'add', line), ...]."""
    old_lines = (old_text or "").splitlines()
    new_lines = (new_text or "").splitlines()
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines)
    ops: list[tuple[str, str]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for line in old_lines[i1:i2]:
                ops.append(("ctx", line))
        elif tag == "delete":
            for line in old_lines[i1:i2]:
                ops.append(("del", line))
        elif tag == "insert":
            for line in new_lines[j1:j2]:
                ops.append(("add", line))
        elif tag == "replace":
            for line in old_lines[i1:i2]:
                ops.append(("del", line))
            for line in new_lines[j1:j2]:
                ops.append(("add", line))
    return ops
