#!/usr/bin/env bash
# verify_links.sh — Phase B.7 link verifier entrypoint for the blog format.
#
# Delegates to tools/verify_links.py via tools/run.sh for portable, code-fence-aware,
# SSRF-safe Markdown link verification with `.linkcheck-allowlist` support.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$SCRIPT_DIR/run.sh" verify_links.py "$@"
