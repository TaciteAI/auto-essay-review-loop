#!/usr/bin/env python3
"""
verify_links.py — Phase B.7 link verifier for Markdown drafts (stdlib-only).

Features:
  - Ignores URLs inside fenced code blocks (``` / ~~~) and inline code spans (`...`).
  - Preserves balanced/escaped parentheses in Markdown links (e.g. Wikipedia URLs)
    and strips only unmatched trailing punctuation on bare prose URLs.
  - Blocks SSRF against localhost, loopback, private, link-local, and non-global
    IPv4/IPv6 addresses (including IPv4-mapped IPv6) on the initial URL and on
    every redirect hop, pinning the validated IP per connection.
  - Supports `.linkcheck-allowlist` (exact domains and explicit `http(s)://` globs).
  - Classifies failures into `transient` (429/502/503/504/timeout), `permanent`
    (404/410/DNS/other 4xx/5xx/redirect loop), or `blocked` (SSRF policy).
"""
from __future__ import annotations

import fnmatch
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

TOOL_NAME = "verify_links"
SCHEMA_VERSION = 1
MAX_REDIRECTS = 5
DEFAULT_TIMEOUT = 10.0

_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
_AUTOLINK_RE = re.compile(r"<(https?://[^>\s]+)>", re.IGNORECASE)
_BARE_URL_RE = re.compile(r"https?://[^\s<>\"`]+", re.IGNORECASE)
_TRAILING_PUNCT = ".,;:!?'\"`>"


def now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def slugify_url(url: str) -> str:
    s = re.sub(r"^https?://", "", url, flags=re.IGNORECASE)
    s = re.sub(r"[^A-Za-z0-9]", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    return s[:80] or "link"


def strip_code_regions(markdown: str) -> str:
    """Replace fenced code blocks and inline code spans with spaces."""
    lines = markdown.splitlines(keepends=True)
    out_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in lines:
        if not in_fence:
            m = _FENCE_OPEN_RE.match(line)
            if m:
                marker = m.group(1)
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                out_lines.append("\n")
                continue
            out_lines.append(line)
        else:
            stripped = line.lstrip(" ")
            leading = len(line) - len(stripped)
            if leading <= 3 and stripped.startswith(fence_char * fence_len):
                rest = stripped.rstrip("\r\n")
                if all(ch == fence_char for ch in rest.rstrip(" \t")) and len(rest.rstrip(" \t")) >= fence_len:
                    in_fence = False
            out_lines.append("\n")

    no_fences = "".join(out_lines)

    # Mask inline code spans with matching backtick runs (`...`, ``...``, etc.).
    chars = list(no_fences)
    i = 0
    n = len(chars)
    while i < n:
        if chars[i] != "`":
            i += 1
            continue
        run_start = i
        while i < n and chars[i] == "`":
            i += 1
        ticks = i - run_start
        # Find matching run of exact length `ticks`.
        j = i
        matched_end = -1
        while j < n:
            if chars[j] != "`":
                j += 1
                continue
            close_start = j
            while j < n and chars[j] == "`":
                j += 1
            if j - close_start == ticks:
                matched_end = j
                break
        if matched_end != -1:
            for k in range(run_start, matched_end):
                if chars[k] != "\n":
                    chars[k] = " "
            i = matched_end
    return "".join(chars)


def _trim_prose_url(raw: str) -> str:
    s = raw
    while s:
        if s[-1] in _TRAILING_PUNCT:
            s = s[:-1]
            continue
        if s[-1] == ")" and s.count(")") > s.count("("):
            s = s[:-1]
            continue
        if s[-1] == "]" and s.count("]") > s.count("["):
            s = s[:-1]
            continue
        break
    return s


def extract_urls(markdown: str) -> list[str]:
    """Extract unique rendered http(s) URLs in deterministic sorted order."""
    cleaned = strip_code_regions(markdown)
    found: list[str] = []
    chars = list(cleaned)
    n = len(cleaned)
    i = 0

    # 1. Extract Markdown inline links `[...](destination)` with balanced parens.
    while i < n:
        if cleaned[i] == "]" and i + 1 < n and cleaned[i + 1] == "(":
            j = i + 2
            while j < n and cleaned[j] in " \t":
                j += 1
            if j < n and cleaned[j] == "<":
                end_angle = cleaned.find(">", j + 1)
                close_paren = cleaned.find(")", end_angle + 1) if end_angle != -1 else -1
                if end_angle != -1 and close_paren != -1:
                    dest = cleaned[j + 1 : end_angle].strip()
                    if re.match(r"^https?://", dest, flags=re.IGNORECASE):
                        found.append(dest)
                    for k in range(i + 1, close_paren + 1):
                        if chars[k] != "\n":
                            chars[k] = " "
                    i = close_paren + 1
                    continue
            else:
                depth = 1
                pos = j
                dest_chars: list[str] = []
                while pos < n and depth > 0:
                    ch = cleaned[pos]
                    if ch in "\r\n":
                        break
                    if ch == "\\" and pos + 1 < n and cleaned[pos + 1] in "()":
                        dest_chars.append(cleaned[pos + 1])
                        pos += 2
                        continue
                    if ch == "(":
                        depth += 1
                        dest_chars.append(ch)
                    elif ch == ")":
                        depth -= 1
                        if depth > 0:
                            dest_chars.append(ch)
                    elif ch in " \t" and depth == 1:
                        # Optional title `[text](url "title")` — skip to closing paren.
                        pos += 1
                        while pos < n and depth > 0 and cleaned[pos] not in "\r\n":
                            if cleaned[pos] == "(":
                                depth += 1
                            elif cleaned[pos] == ")":
                                depth -= 1
                            pos += 1
                        break
                    else:
                        dest_chars.append(ch)
                    pos += 1
                if depth == 0:
                    dest = "".join(dest_chars).strip()
                    if re.match(r"^https?://", dest, flags=re.IGNORECASE):
                        found.append(dest)
                    for k in range(i + 1, pos):
                        if chars[k] != "\n":
                            chars[k] = " "
                    i = pos
                    continue
        i += 1

    remainder = "".join(chars)

    # 2. Extract `<https://...>` autolinks.
    def _consume_autolink(m: re.Match[str]) -> str:
        found.append(m.group(1).strip())
        return " " * len(m.group(0))

    remainder = _AUTOLINK_RE.sub(_consume_autolink, remainder)

    # 3. Extract remaining bare prose URLs.
    for m in _BARE_URL_RE.finditer(remainder):
        candidate = _trim_prose_url(m.group(0))
        if re.match(r"^https?://", candidate, flags=re.IGNORECASE):
            found.append(candidate)

    return sorted({u for u in found if u})


def load_allowlist(allowlist_path: Path | None) -> list[str]:
    if allowlist_path is None or not allowlist_path.is_file():
        return []
    try:
        lines = allowlist_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    patterns: list[str] = []
    for raw in lines:
        entry = raw.split("#", 1)[0].strip()
        if entry:
            patterns.append(entry)
    return patterns


def is_allowlisted(url: str, host: str, patterns: list[str]) -> bool:
    host_l = host.lower().rstrip(".")
    for pat in patterns:
        p = pat.strip()
        if not p:
            continue
        if p.lower().startswith(("http://", "https://")):
            if fnmatch.fnmatchcase(url, p):
                return True
        else:
            dom = p.lower().lstrip(".").rstrip("/")
            if "/" not in dom and ":" not in dom and "*" not in dom:
                if host_l == dom or host_l.endswith("." + dom):
                    return True
    return False


def _is_global_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(
        addr.is_global
        and not addr.is_loopback
        and not addr.is_private
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def _resolve_global_ip(
    host: str, port: int, mock_dns: dict[str, list[str]] | None = None
) -> tuple[str | None, str | None, str | None]:
    """Return (pinned_ip, error_detail, classification)."""
    host_l = host.lower().rstrip(".")
    if not host_l:
        return None, "missing hostname", "permanent"
    if host_l == "localhost" or host_l.endswith(".localhost"):
        return None, f"blocked non-public host '{host}'", "blocked"

    # Literal IP check before DNS.
    try:
        ipaddress.ip_address(host_l)
        if not _is_global_ip(host_l):
            return None, f"blocked non-global IP '{host}'", "blocked"
        return host_l, None, None
    except ValueError:
        pass

    # RFC 2606 / 6761 non-routable special-use TLDs.
    if host_l == "invalid" or host_l.endswith((".example", ".invalid", ".test")):
        return None, f"unresolvable reserved domain '{host}'", "permanent"

    if mock_dns is not None and host_l in mock_dns:
        ips = mock_dns[host_l]
    else:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            return None, f"DNS resolution failed ({exc})", "permanent"
        except OSError as exc:
            return None, f"DNS lookup error ({exc})", "transient"
        ips = []
        for info in infos:
            sockaddr = info[4]
            if sockaddr and isinstance(sockaddr[0], str):
                ip = sockaddr[0].split("%", 1)[0]
                if ip not in ips:
                    ips.append(ip)

    if not ips:
        return None, f"DNS returned no addresses for '{host}'", "permanent"

    for ip in ips:
        if not _is_global_ip(ip):
            return None, f"blocked non-global resolved address {ip} for '{host}'", "blocked"

    return ips[0], None, None


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, pinned_ip: str, server_host: str, port: int, timeout: float):
        super().__init__(server_host, port=port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        pinned_ip: str,
        server_host: str,
        port: int,
        timeout: float,
        context: ssl.SSLContext,
    ):
        super().__init__(server_host, port=port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip
        self._server_host = server_host

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._server_host)


def _create_ssl_context() -> ssl.SSLContext:
    try:
        import certifi  # type: ignore

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _single_request(
    scheme: str,
    host: str,
    port: int,
    pinned_ip: str,
    path_and_query: str,
    method: str,
    timeout: float,
    ssl_ctx: ssl.SSLContext,
) -> tuple[int, str | None]:
    headers = {
        "User-Agent": "auto-essay-review-loop/verify_links",
        "Accept": "*/*",
        "Connection": "close",
    }
    if method == "GET":
        headers["Range"] = "bytes=0-0"

    conn: http.client.HTTPConnection
    if scheme == "https":
        conn = _PinnedHTTPSConnection(pinned_ip, host, port, timeout, ssl_ctx)
    else:
        conn = _PinnedHTTPConnection(pinned_ip, host, port, timeout)
    try:
        conn.request(method, path_and_query, headers=headers)
        resp = conn.getresponse()
        loc = resp.getheader("Location")
        resp.read(1024)
        return resp.status, loc
    finally:
        conn.close()


def check_single_url(
    url: str,
    *,
    allowlist: list[str],
    timeout: float,
    ssl_ctx: ssl.SSLContext,
    mock_cfg: dict | None = None,
) -> dict:
    slug = f"url_{slugify_url(url)}"
    mock_responses = (mock_cfg or {}).get("responses") or {}
    mock_dns = (mock_cfg or {}).get("dns")

    current = url
    visited: set[str] = set()

    for hop in range(MAX_REDIRECTS + 1):
        if current in visited:
            return {
                "name": slug,
                "url": url,
                "passed": False,
                "status_code": None,
                "classification": "permanent",
                "flag": "redirect_loop",
                "detail": f"redirect loop detected ({url})",
            }
        visited.add(current)

        try:
            parsed = urllib.parse.urlparse(current)
        except ValueError:
            return {
                "name": slug,
                "url": url,
                "passed": False,
                "status_code": None,
                "classification": "permanent",
                "flag": "invalid_url",
                "detail": f"malformed URL ({url})",
            }

        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            return {
                "name": slug,
                "url": url,
                "passed": False,
                "status_code": None,
                "classification": "blocked",
                "flag": "blocked_url",
                "detail": f"blocked unsupported scheme '{scheme}' ({url})",
            }

        raw_host = parsed.hostname or ""
        host = _ascii_host(raw_host)
        if not host:
            return {
                "name": slug,
                "url": url,
                "passed": False,
                "status_code": None,
                "classification": "permanent",
                "flag": "invalid_url",
                "detail": f"invalid or missing hostname ({url})",
            }
        try:
            port = parsed.port or (443 if scheme == "https" else 80)
        except ValueError:
            return {
                "name": slug,
                "url": url,
                "passed": False,
                "status_code": None,
                "classification": "permanent",
                "flag": "invalid_url",
                "detail": f"invalid port in URL ({url})",
            }

        # Validate SSRF BEFORE consulting `.linkcheck-allowlist` so allowlists
        # can never authorize internal/private probes.
        pinned_ip, err_detail, err_class = _resolve_global_ip(host, port, mock_dns=mock_dns)
        if pinned_ip is None:
            flag = "blocked_url" if err_class == "blocked" else "broken_link"
            return {
                "name": slug,
                "url": url,
                "passed": False,
                "status_code": None,
                "classification": err_class or "permanent",
                "flag": flag,
                "detail": f"{err_detail} ({url})",
            }

        if hop == 0 and is_allowlisted(url, host, allowlist):
            return {
                "name": slug,
                "url": url,
                "passed": True,
                "skipped": True,
                "allowlisted": True,
                "status_code": None,
                "classification": "allowlisted",
                "detail": f"allowlisted ({url})",
            }

        if current in mock_responses:
            entry = mock_responses[current]
            if isinstance(entry, dict) and entry.get("error"):
                err_kind = str(entry["error"])
                cls = "transient" if "timeout" in err_kind.lower() else "permanent"
                return {
                    "name": slug,
                    "url": url,
                    "passed": False,
                    "status_code": None,
                    "classification": cls,
                    "flag": "broken_link",
                    "detail": f"{err_kind} ({url})",
                }
            status = int(entry.get("status", 200)) if isinstance(entry, dict) else int(entry)
            loc = entry.get("location") if isinstance(entry, dict) else None
        else:
            path_q = _encode_request_target(parsed.path or "/", parsed.query)
            try:
                status, loc = _single_request(
                    scheme, host, port, pinned_ip, path_q, "HEAD", timeout, ssl_ctx
                )
                if status in (403, 405, 501):
                    status, loc = _single_request(
                        scheme, host, port, pinned_ip, path_q, "GET", timeout, ssl_ctx
                    )
            except (http.client.InvalidURL, UnicodeError, ValueError) as exc:
                return {
                    "name": slug,
                    "url": url,
                    "passed": False,
                    "status_code": None,
                    "classification": "permanent",
                    "flag": "invalid_url",
                    "detail": f"invalid HTTP request target: {exc} ({url})",
                }
            except (socket.timeout, TimeoutError):
                return {
                    "name": slug,
                    "url": url,
                    "passed": False,
                    "status_code": None,
                    "classification": "transient",
                    "flag": "broken_link",
                    "detail": f"network timeout ({url})",
                }
            except (http.client.HTTPException, OSError) as exc:
                return {
                    "name": slug,
                    "url": url,
                    "passed": False,
                    "status_code": None,
                    "classification": "transient",
                    "flag": "broken_link",
                    "detail": f"network error: {exc} ({url})",
                }

        if status in (301, 302, 303, 307, 308) and loc:
            if hop == MAX_REDIRECTS:
                return {
                    "name": slug,
                    "url": url,
                    "passed": False,
                    "status_code": status,
                    "classification": "permanent",
                    "flag": "broken_link",
                    "detail": f"exceeded max redirects ({MAX_REDIRECTS}) ({url})",
                }
            current = urllib.parse.urljoin(current, loc)
            continue

        if 200 <= status <= 299:
            return {
                "name": slug,
                "url": url,
                "passed": True,
                "status_code": status,
                "classification": "ok",
                "detail": f"{status} OK ({url})",
            }

        cls = "transient" if status in (408, 425, 429, 500, 502, 503, 504) else "permanent"
        return {
            "name": slug,
            "url": url,
            "passed": False,
            "status_code": status,
            "classification": cls,
            "flag": "broken_link",
            "detail": f"HTTP {status} ({url})",
        }

    return {
        "name": slug,
        "url": url,
        "passed": False,
        "status_code": None,
        "classification": "permanent",
        "flag": "broken_link",
        "detail": f"exceeded max redirects ({url})",
    }


def _ascii_host(host: str) -> str | None:
    h = host.strip().rstrip(".")
    if not h:
        return None
    try:
        return h.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None


def _encode_request_target(path: str, query: str) -> str:
    enc_path = urllib.parse.quote(path or "/", safe="/:@!$&'()*+,;=-._~%")
    enc_query = urllib.parse.quote(query or "", safe="=/:@!$&'()*+,;-._~%?")
    return f"{enc_path}?{enc_query}" if enc_query else enc_path


def _default_allowlist_path(input_path: Path) -> Path | None:
    repo_root = Path(__file__).resolve().parent.parent
    candidates = [
        repo_root / ".linkcheck-allowlist",
        input_path.resolve().parent / ".linkcheck-allowlist",
        Path.cwd() / ".linkcheck-allowlist",
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def parse_args(argv: list[str]) -> dict:
    positionals: list[str] = []
    allowlist: str | None = None
    timeout = DEFAULT_TIMEOUT
    for arg in argv[1:]:
        if arg.startswith("--allowlist="):
            allowlist = arg.split("=", 1)[1]
        elif arg.startswith("--timeout="):
            try:
                timeout = float(arg.split("=", 1)[1])
            except ValueError as exc:
                raise SystemExit(f"invalid --timeout value: {arg}") from exc
        elif arg.startswith("--"):
            raise SystemExit(f"unknown flag: {arg}")
        else:
            positionals.append(arg)
    if len(positionals) != 1:
        raise SystemExit(
            "verify_links: usage: verify_links.sh <markdown-file> [--allowlist=path] [--timeout=10]"
        )
    return {
        "input_file": positionals[0],
        "allowlist": allowlist,
        "timeout": timeout,
    }


def emit_error(input_file: str, summary: str, error: str, flag: str) -> int:
    payload = {
        "tool": TOOL_NAME,
        "schema_version": SCHEMA_VERSION,
        "timestamp": now_iso(),
        "input_file": input_file,
        "passed": False,
        "checks": [],
        "flags": [flag],
        "summary": summary,
        "error": error,
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return 2


def main(argv: list[str]) -> int:
    try:
        opts = parse_args(argv)
    except SystemExit as exc:
        inferred = next((a for a in argv[1:] if not a.startswith("--")), "")
        return emit_error(inferred, str(exc), "ArgumentError", "argument_error")

    input_file = opts["input_file"]
    p = Path(input_file)
    if not p.is_file():
        return emit_error(
            input_file,
            f"verify_links: input file not found: {input_file}",
            "FileNotFoundError",
            "file_not_found",
        )

    try:
        markdown = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return emit_error(
            input_file,
            f"verify_links: could not read file: {exc}",
            type(exc).__name__,
            "file_read_error",
        )

    urls = extract_urls(markdown)
    if not urls:
        payload = {
            "tool": TOOL_NAME,
            "schema_version": SCHEMA_VERSION,
            "timestamp": now_iso(),
            "input_file": input_file,
            "passed": True,
            "checks": [],
            "flags": [],
            "summary": "0 of 0 links broken (no http(s) URLs found)",
        }
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return 0

    allowlist_path = (
        Path(opts["allowlist"]) if opts["allowlist"] else _default_allowlist_path(p)
    )
    allowlist = load_allowlist(allowlist_path)

    mock_cfg = None
    mock_env = os.environ.get("VERIFY_LINKS_MOCK_JSON", "").strip()
    if mock_env:
        try:
            mock_cfg = json.loads(mock_env)
        except json.JSONDecodeError:
            mock_cfg = None

    ssl_ctx = _create_ssl_context()
    checks: list[dict] = []
    flags: list[str] = []
    broken = 0

    for u in urls:
        chk = check_single_url(
            u,
            allowlist=allowlist,
            timeout=opts["timeout"],
            ssl_ctx=ssl_ctx,
            mock_cfg=mock_cfg,
        )
        flag = chk.pop("flag", None)
        if not chk["passed"]:
            broken += 1
            if flag and flag not in flags:
                flags.append(flag)
            if chk.get("classification") == "transient" and "transient_link_failure" not in flags:
                flags.append("transient_link_failure")
        checks.append(chk)

    passed = broken == 0
    payload = {
        "tool": TOOL_NAME,
        "schema_version": SCHEMA_VERSION,
        "timestamp": now_iso(),
        "input_file": input_file,
        "passed": passed,
        "checks": checks,
        "flags": flags,
        "summary": f"{broken} of {len(urls)} links broken",
    }
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
