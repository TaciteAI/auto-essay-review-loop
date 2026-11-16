"""Shared LinkedIn profile URL canonicalization and deterministic slug helpers."""
from __future__ import annotations

import hashlib
import re
import urllib.parse

_HANDLE_RE = re.compile(r"^[A-Za-z0-9\-_%]+\Z")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\Z")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\s]")


def _valid_linkedin_host(host: str) -> bool:
    host = host.lower().strip()
    if ":" in host:
        return False
    if host == "linkedin.com":
        return True
    if not host.endswith(".linkedin.com"):
        return False
    prefix = host[: -len(".linkedin.com")]
    if not prefix:
        return False
    return all(_HOST_LABEL_RE.fullmatch(part) for part in prefix.split("."))


def _clean_handle(raw_handle: str) -> str | None:
    handle = raw_handle.strip()
    if not handle or not _HANDLE_RE.fullmatch(handle):
        return None
    decoded = urllib.parse.unquote(handle)
    if not decoded or any(ch in decoded for ch in ("/", "\\", "?", "#")):
        return None
    if _CONTROL_RE.search(decoded):
        return None
    # Re-encode non-ASCII safely while normalizing ASCII handle letters to lowercase.
    normalized = urllib.parse.quote(decoded.lower(), safe="-_")
    if not normalized or not _HANDLE_RE.fullmatch(normalized):
        return None
    return normalized


def canonical_profile_url(raw: str, *, allow_bare_handle: bool = False) -> str | None:
    """Canonicalize a LinkedIn profile URL (or bare publicIdentifier) to:
    `https://www.linkedin.com/in/<lowercase-handle>/`
    """
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s or _CONTROL_RE.search(s):
        return None

    if allow_bare_handle and "://" not in s and "/" not in s and ":" not in s:
        clean = _clean_handle(s)
        return f"https://www.linkedin.com/in/{clean}/" if clean else None

    try:
        parsed = urllib.parse.urlparse(s)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if not parsed.netloc or not _valid_linkedin_host(parsed.netloc):
        return None

    path = parsed.path.rstrip("/")
    parts = path.split("/")
    if len(parts) != 3 or parts[0] != "" or parts[1].lower() != "in":
        return None
    clean = _clean_handle(parts[2])
    if not clean:
        return None
    return f"https://www.linkedin.com/in/{clean}/"


def extract_handle(canonical_url: str) -> str | None:
    norm = canonical_profile_url(canonical_url)
    if not norm:
        return None
    # https://www.linkedin.com/in/<handle>/
    return norm.rstrip("/").rsplit("/", 1)[-1]


def derive_profile_slug(
    canonical_url: str,
    *,
    fallback_name: str | None = None,
    used_slugs: set[str] | None = None,
) -> str:
    """Derive a collision-safe kebab-case slug from the LinkedIn handle."""
    url_hash = hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:6]
    handle = extract_handle(canonical_url)
    if handle:
        decoded = urllib.parse.unquote(handle).strip().lower()
        clean = re.sub(r"[^a-z0-9]+", "-", decoded).strip("-")
        # Preserve exact ASCII kebab-case handles (e.g. `example-founder`),
        # while disambiguating lossy sanitizations (e.g. non-ASCII or underscored handles).
        exact_ascii = re.sub(r"-+", "-", decoded)
        if not clean:
            candidate = f"prospect-{url_hash}"
        elif clean != exact_ascii:
            candidate = f"{clean[:48].rstrip('-')}-{url_hash}"
        else:
            candidate = clean
    else:
        basis = re.sub(r"[^a-z0-9]+", "-", (fallback_name or "").strip().lower()).strip("-")
        candidate = f"{basis}-{url_hash}" if basis else f"prospect-{url_hash}"

    if used_slugs is not None:
        if candidate in used_slugs:
            candidate = f"{candidate[:48].rstrip('-')}-{url_hash}"
            counter = 2
            base_cand = candidate
            while candidate in used_slugs:
                candidate = f"{base_cand}-{counter}"
                counter += 1
        used_slugs.add(candidate)
    return candidate
