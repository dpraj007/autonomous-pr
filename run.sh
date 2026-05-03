#!/usr/bin/env bash
# Autonomous PR Generation — one-command demo entry point.
#
# Default behavior: targets ./broken-calc, runs the full loop, posts a real PR
# only when both ANTHROPIC_API_KEY (or OPENAI_API_KEY) and GITHUB_TOKEN are set.
# Otherwise prints a local-only summary so the demo is always reproducible.
#
# Usage:
#   ./run.sh                                # full loop (auto-detects env)
#   ./run.sh --dry-run                      # never push or open a PR
#   ./run.sh --local-sandbox --dry-run      # bypass Docker entirely
#   ./run.sh --confidence-threshold 0.7     # stricter triage gate
#   ./run.sh --timeout 600                  # longer sandbox timeout
#   ./run.sh --repo-path path/to/repo       # different target
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${SCRIPT_DIR}"

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; CYAN='\033[0;36m'; NC='\033[0m'

# Auto-source .env if present so secrets land in this shell's env without a
# user-facing footgun. Lines starting with `#` and blank lines are ignored.
if [[ -f .env ]]; then
    set -a
    # shellcheck disable=SC1091
    . ./.env
    set +a
fi

want_local_sandbox=0
forwarded_args=()
for arg in "$@"; do
    if [[ "$arg" == "--local-sandbox" ]]; then
        want_local_sandbox=1
    fi
    forwarded_args+=("$arg")
done

# ── Preflight ────────────────────────────────────────────────────────────────

failures=0
check_cmd() {
    if command -v "$1" >/dev/null 2>&1; then
        echo -e "${GREEN}[OK]${NC} $1"
    else
        echo -e "${RED}[MISSING]${NC} $1${2:+ ($2)}"
        failures=$((failures + 1))
    fi
}

echo "=== Preflight ==="
check_cmd python3
check_cmd git
if [[ ${want_local_sandbox} -eq 0 ]]; then
    check_cmd docker "needed unless you pass --local-sandbox"
fi
if command -v gh >/dev/null 2>&1; then
    echo -e "${GREEN}[OK]${NC} gh"
else
    echo -e "${YELLOW}[note]${NC} gh CLI not found — PRs cannot be created (dry-run still works)"
fi

if [[ -n "${ANTHROPIC_API_KEY:-}" ]]; then
    echo -e "${GREEN}[OK]${NC} ANTHROPIC_API_KEY is set"
elif [[ -n "${OPENAI_API_KEY:-}" ]]; then
    echo -e "${GREEN}[OK]${NC} OPENAI_API_KEY is set (Anthropic preferred)"
else
    echo -e "${YELLOW}[note]${NC} no LLM API key — triage + sandbox use deterministic fallback (demo mode)"
fi

if [[ -n "${GITHUB_TOKEN:-}" ]]; then
    echo -e "${GREEN}[OK]${NC} GITHUB_TOKEN is set"
else
    echo -e "${YELLOW}[note]${NC} GITHUB_TOKEN unset — pr_poster will print a local summary instead of pushing"
fi

if [[ $failures -gt 0 ]]; then
    echo -e "\n${RED}${failures} missing dependencies.${NC} Install them and re-run."
    exit 1
fi

# ── Build sandbox image (skip if --local-sandbox or --skip-docker-build) ─────

skip_build=0
for arg in "$@"; do
    if [[ "$arg" == "--skip-docker-build" ]]; then skip_build=1; fi
done

IMAGE="${SANDBOX_IMAGE:-claude-code-fix:latest}"
if [[ ${want_local_sandbox} -eq 0 && ${skip_build} -eq 0 ]]; then
    if ! docker image inspect "${IMAGE}" >/dev/null 2>&1; then
        echo -e "\n${CYAN}=== Building sandbox image: ${IMAGE} ===${NC}"
        ./sandbox/build.sh
    else
        echo -e "\n${GREEN}=== Sandbox image ${IMAGE} already present ===${NC}"
    fi
fi

# ── Run orchestrator ─────────────────────────────────────────────────────────

echo -e "\n${CYAN}=== Running orchestrator ===${NC}"
python3 orchestrator/orchestrator.py "${forwarded_args[@]}"
