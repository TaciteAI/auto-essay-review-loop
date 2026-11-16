"""Report adapter registry and Jinja2 environment."""

from __future__ import annotations

import base64
import hashlib
import importlib
import pkgutil
import re
from collections.abc import Callable
from pathlib import Path

from . import _helpers
from .model import (
    ReportCheck,
    ReportItem,
    ReportRound,
    ReportRun,
    ReportScore,
    ReportTrace,
)

_REGISTRY: dict[str, Callable[[Path], ReportRun]] = {}

# Belt-and-suspenders path inference when RUN.json lacks skill (migration race).
_SKILL_PATH_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"review-stage/outbound(?:/|$)"), "linkedin-outbound"),
    (re.compile(r"review-stage/essay(?:/|$)"), "essay"),
    (re.compile(r"review-stage/blog(?:/|$)"), "blog"),
    (re.compile(r"review-stage/cv(?:/|$)"), "cv"),
    (re.compile(r"review-stage/slides(?:/|$)"), "slides"),
    (re.compile(r"review-stage/business-plan(?:/|$)"), "business-plan"),
    (re.compile(r"review-stage/application(?:/|$)"), "application"),
    (re.compile(r"review-stage/social(?:/|$)"), "social"),
    (re.compile(r"review-stage/linkedin(?:/|$)"), "linkedin"),
    (re.compile(r"(?:review-stage/)?market-research(?:/|$)"), "market-research"),
]


def register(skill_name: str):
    """Decorator: register build(run_dir) -> ReportRun under skill_name."""

    def decorator(fn: Callable[[Path], ReportRun]):
        _REGISTRY[skill_name] = fn
        return fn

    return decorator


def get_adapter(skill: str) -> Callable[[Path], ReportRun] | None:
    return _REGISTRY.get(skill)


def list_adapters() -> list[str]:
    return sorted(_REGISTRY.keys())


def infer_skill_from_path(run_dir: Path) -> str | None:
    """Infer skill key from run_dir path when RUN.json lacks skill field."""
    path_str = str(run_dir.resolve()).replace("\\", "/")
    for pattern, skill in _SKILL_PATH_PATTERNS:
        if pattern.search(path_str):
            return skill
    return None


def _compute_script_csp_hash(templates_dir: Path) -> str:
    js_path = templates_dir / "_js.html.j2"
    if not js_path.is_file():
        return "'none'"
    raw = js_path.read_text(encoding="utf-8")
    m = re.search(r"<script>(.*)</script>", raw, flags=re.DOTALL)
    if not m:
        return "'none'"
    digest = hashlib.sha256(m.group(1).encode("utf-8")).digest()
    b64 = base64.b64encode(digest).decode("ascii")
    return f"'sha256-{b64}'"


def make_jinja_env(templates_dir: Path):
    """Jinja2 environment: autoescape ON + universal finalize secret masking."""
    from jinja2 import Environment, FileSystemLoader
    from markupsafe import Markup

    def _finalize_mask(value):
        if value is None:
            return ""
        if isinstance(value, (int, float, bool)):
            return value
        if isinstance(value, Markup):
            return Markup(_helpers.mask_secrets(str(value)))
        return _helpers.mask_secrets(str(value))

    def _secure_filter(value):
        if value is None:
            return ""
        if isinstance(value, Markup):
            return Markup(_helpers.mask_secrets(str(value)))
        return _helpers.mask_secrets(str(value))

    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=True,
        finalize=_finalize_mask,
    )
    env.filters["mask_secrets"] = _helpers.mask_secrets
    env.filters["secure"] = _secure_filter
    env.globals["script_csp_hash"] = Markup(_compute_script_csp_hash(templates_dir))
    env.globals["diff_lines"] = _helpers.compute_diff_lines
    return env


def _auto_import_adapters() -> None:
    package_dir = Path(__file__).parent
    for module_info in pkgutil.iter_modules([str(package_dir)]):
        if module_info.name.startswith("_"):
            continue
        if module_info.name in ("model",):
            continue
        importlib.import_module(f"{__name__}.{module_info.name}")


_auto_import_adapters()

__all__ = [
    "ReportCheck",
    "ReportItem",
    "ReportRound",
    "ReportRun",
    "ReportScore",
    "ReportTrace",
    "get_adapter",
    "infer_skill_from_path",
    "list_adapters",
    "make_jinja_env",
    "register",
]
