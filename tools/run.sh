#!/usr/bin/env bash
# tools/run.sh — portable Python launcher for the auto-essay-review-loop tools.
#
# Picks an explicit $PYTHON override if provided, otherwise prefers Python >= 3.10
# across PATH and versioned binaries (with >= 3.8 fallback), and forwards arguments.
# Emits structured JSON on stdout (exit 2) if launcher preflight fails.

set -uo pipefail

json_escape() {
  local s="$1"
  s="${s//\\/\\\\}"
  s="${s//\"/\\\"}"
  s="${s//$'\n'/\\n}"
  s="${s//$'\r'/\\r}"
  s="${s//$'\t'/\\t}"
  printf '%s' "$s"
}

emit_error() {
  local err="$1"
  local msg="$2"
  local esc_err esc_msg
  esc_err="$(json_escape "$err")"
  esc_msg="$(json_escape "$msg")"
  printf '{"tool":"run.sh","passed":false,"checks":[],"flags":["launcher_error"],"summary":"%s","error":"%s"}\n' "$esc_msg" "$esc_err"
  printf 'run.sh: %s (%s)\n' "$msg" "$err" >&2
  exit 2
}

if [ "$#" -lt 1 ]; then
  emit_error "NoScriptArgument" "usage: bash tools/run.sh <script.py> [args...]"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET="$SCRIPT_DIR/$1"
shift

if [ ! -f "$TARGET" ]; then
  emit_error "FileNotFoundError" "script not found: $TARGET"
fi

py_version_ge() {
  local major="$1"; shift
  local minor="$1"; shift
  "$@" -c "import sys; sys.exit(0 if sys.version_info >= ($major, $minor) else 1)" >/dev/null 2>&1
}

PY_CMD=()

# 1. Respect explicit $PYTHON override when set.
if [ -n "${PYTHON:-}" ]; then
  if command -v "$PYTHON" >/dev/null 2>&1 && py_version_ge 3 8 "$PYTHON"; then
    PY_CMD=("$PYTHON")
  else
    emit_error "PythonNotFound" "configured PYTHON interpreter is unavailable or older than 3.8: $PYTHON"
  fi
fi

# 2. Prefer Python >= 3.10 across PATH entries, versioned binaries, and Windows py -3.
if [ "${#PY_CMD[@]}" -eq 0 ]; then
  CANDIDATES=()
  IFS=':' read -r -a _PATH_DIRS <<< "${PATH:-}"
  for _dir in "${_PATH_DIRS[@]}"; do
    [ -z "$_dir" ] && continue
    for _bin in python3 python; do
      if [ -x "$_dir/$_bin" ] && [ ! -d "$_dir/$_bin" ]; then
        CANDIDATES+=("$_dir/$_bin")
      fi
    done
  done
  for _ver in python3.14 python3.13 python3.12 python3.11 python3.10 python3 python; do
    if command -v "$_ver" >/dev/null 2>&1; then
      CANDIDATES+=("$_ver")
    fi
  done

  for _cand in "${CANDIDATES[@]}"; do
    if py_version_ge 3 10 "$_cand"; then
      PY_CMD=("$_cand")
      break
    fi
  done

  if [ "${#PY_CMD[@]}" -eq 0 ] && command -v py >/dev/null 2>&1; then
    if py_version_ge 3 10 py -3; then
      PY_CMD=(py -3)
    elif py_version_ge 3 10 py; then
      PY_CMD=(py)
    fi
  fi

  # 3. Fallback to Python >= 3.8 when 3.10+ is not installed.
  if [ "${#PY_CMD[@]}" -eq 0 ]; then
    for _cand in "${CANDIDATES[@]}"; do
      if py_version_ge 3 8 "$_cand"; then
        PY_CMD=("$_cand")
        break
      fi
    done
  fi
  if [ "${#PY_CMD[@]}" -eq 0 ] && command -v py >/dev/null 2>&1 && py_version_ge 3 8 py; then
    PY_CMD=(py)
  fi
fi

if [ "${#PY_CMD[@]}" -eq 0 ]; then
  emit_error "PythonNotFound" "no Python >= 3.8 interpreter found on PATH"
fi

exec "${PY_CMD[@]}" "$TARGET" "$@"
