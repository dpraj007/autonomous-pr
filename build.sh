#!/usr/bin/env bash
# Convenience wrapper that delegates to sandbox/build.sh so users can build
# from the repo root without remembering the subdirectory.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${SCRIPT_DIR}/sandbox/build.sh" "$@"
