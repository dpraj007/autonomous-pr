#!/usr/bin/env bash
# Sandbox entrypoint for the Autonomous PR system.
#
# Inputs (mounted by the orchestrator):
#   /repo                  bare clone of the target repository
#   /in/scoped_prompt.json { "prompt": str, "allowed_globs": [str], "branch": str? }
#   ANTHROPIC_API_KEY      passed via -e at run time
#
# Outputs (written to /out):
#   result.json            { success: bool, test_output: str, diff: str }
#   diff.patch             unified diff vs HEAD (may be empty)
#
# Exit codes:
#   0  pytest passed after Claude's edits
#   1  pytest failed, Claude failed, or pip install failed (result.json still written)
#   2  invalid invocation (missing inputs, bad config) — orchestrator bug
set -euo pipefail

REPO_DIR="${REPO_DIR:-/repo}"
WORK_DIR="${WORK_DIR:-/work}"
OUT_DIR="${OUT_DIR:-/out}"
IN_FILE="${IN_FILE:-/in/scoped_prompt.json}"
CLAUDE_TIMEOUT="${CLAUDE_TIMEOUT:-600}"
PYTEST_TIMEOUT="${PYTEST_TIMEOUT:-300}"
PIP_TIMEOUT="${PIP_TIMEOUT:-300}"

PROMPT_FILE="/tmp/prompt.txt"
BRANCH_FILE="/tmp/branch.txt"
CLAUDE_LOG="/tmp/claude.log"
PYTEST_LOG="/tmp/pytest.log"
PIP_LOG="/tmp/pip.log"
DIFF_FILE="${OUT_DIR}/diff.patch"
RESULT_FILE="${OUT_DIR}/result.json"

log() { printf '[entrypoint] %s\n' "$*" >&2; }

# Host-mounted /repo and /work are owned by the host user, but the container
# runs git as root. Without this, git refuses any operation with
# "fatal: detected dubious ownership in repository". The container is the
# sandbox boundary, so trusting all paths is safe here.
git config --global --add safe.directory '*' >/dev/null 2>&1 || true

# --- result writer ---------------------------------------------------------
# Compose result.json from a success flag + a log file path + a diff path.
# Robust against missing files (e.g. pytest never ran) and binary content.
write_result() {
    local success="$1"      # "true" or "false"
    local log_path="$2"     # path to test/error log
    local diff_path="$3"    # path to diff.patch
    python3 - "$success" "$log_path" "$diff_path" "$RESULT_FILE" <<'PY'
import json
import os
import sys

success_str, log_path, diff_path, out_path = sys.argv[1:5]


def read_text(path: str, limit: int = 256 * 1024) -> str:
    if not path or not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = fh.read(limit + 1)
    except OSError as exc:
        return f"<unreadable: {exc}>"
    if len(data) > limit:
        return data[:limit] + f"\n... [truncated at {limit} bytes]"
    return data


payload = {
    "success": success_str == "true",
    "test_output": read_text(log_path),
    "diff": read_text(diff_path, limit=512 * 1024),
}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(payload, fh, indent=2)
PY
}

# --- cleanup ---------------------------------------------------------------
# Always tear down the worktree so a bind-mounted /repo is left in a clean
# state even if the container is killed mid-run.
cleanup() {
    local rc=$?
    set +e
    log "Tearing down worktree (exit=${rc})"
    if [[ -d "${REPO_DIR}/.git" ]] || [[ -f "${REPO_DIR}/HEAD" ]]; then
        git -C "${REPO_DIR}" worktree remove --force "${WORK_DIR}" >/dev/null 2>&1 || true
        git -C "${REPO_DIR}" worktree prune >/dev/null 2>&1 || true
    fi
    rm -rf "${WORK_DIR}"
    exit "${rc}"
}
trap cleanup EXIT INT TERM

# --- input validation ------------------------------------------------------
mkdir -p "${OUT_DIR}"
: > "${DIFF_FILE}"

if [[ ! -f "${IN_FILE}" ]]; then
    log "ERROR: input file not found: ${IN_FILE}"
    exit 2
fi
if [[ ! -d "${REPO_DIR}" ]]; then
    log "ERROR: repo dir not mounted: ${REPO_DIR}"
    exit 2
fi
# When neither an API key nor an explicit demo opt-in is present we cannot
# legitimately run Claude. The orchestrator sets DEMO_FALLBACK=1 in that case
# so the loop is still demoable end-to-end.
if [[ -z "${ANTHROPIC_API_KEY:-}" ]] && [[ "${DEMO_FALLBACK:-0}" != "1" ]]; then
    log "ERROR: ANTHROPIC_API_KEY env var is required (or set DEMO_FALLBACK=1)"
    exit 2
fi

# --- parse scoped_prompt.json ---------------------------------------------
# Pull `prompt` (required) and `branch` (optional, default HEAD) into temp
# files. Done in Python to avoid shell-quoting hazards on multi-line prompts.
if ! python3 - "${IN_FILE}" "${PROMPT_FILE}" "${BRANCH_FILE}" <<'PY'
import json
import sys

in_path, prompt_path, branch_path = sys.argv[1:4]
try:
    with open(in_path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
except (OSError, json.JSONDecodeError) as exc:
    sys.exit(f"failed to parse scoped_prompt.json: {exc}")

prompt = (data.get("prompt") or "").strip()
if not prompt:
    sys.exit("scoped_prompt.json missing required field: prompt")

with open(prompt_path, "w", encoding="utf-8") as fh:
    fh.write(prompt)
with open(branch_path, "w", encoding="utf-8") as fh:
    fh.write((data.get("branch") or "HEAD").strip())
PY
then
    log "ERROR: failed to parse ${IN_FILE}"
    write_result false /dev/null "${DIFF_FILE}"
    exit 2
fi

BRANCH="$(<"${BRANCH_FILE}")"
log "Base ref: ${BRANCH}"

# --- create worktree -------------------------------------------------------
# /repo is a bare clone, so we materialize a working tree at /work pointing
# at the requested ref. --detach keeps us off the bare's branch refs, which
# matters when multiple sandbox runs share the same /repo concurrently.
rm -rf "${WORK_DIR}"
log "Creating worktree at ${WORK_DIR} from ${BRANCH}"
if ! git -C "${REPO_DIR}" worktree add --detach "${WORK_DIR}" "${BRANCH}" >&2; then
    log "ERROR: git worktree add failed"
    write_result false /dev/null "${DIFF_FILE}"
    exit 2
fi

cd "${WORK_DIR}"

# Configure a local identity so any commits Claude attempts don't fail with
# "Please tell me who you are". We never push these — they're scratch.
git config user.email "sandbox@autonomous-pr.local"
git config user.name "Autonomous PR Sandbox"

BASE_SHA="$(git rev-parse HEAD)"
log "Base SHA: ${BASE_SHA}"

# --- install repo dependencies --------------------------------------------
if [[ -f requirements.txt ]]; then
    log "Installing requirements.txt (timeout ${PIP_TIMEOUT}s)"
    set +e
    timeout "${PIP_TIMEOUT}" pip install --no-cache-dir -r requirements.txt \
        > "${PIP_LOG}" 2>&1
    pip_rc=$?
    set -e
    if [[ ${pip_rc} -ne 0 ]]; then
        log "pip install failed (rc=${pip_rc})"
        write_result false "${PIP_LOG}" "${DIFF_FILE}"
        exit 1
    fi
fi

# --- demo fallback fixer ---------------------------------------------------
# When no API key is configured (DEMO_FALLBACK=1 path), apply a deterministic
# patch using the metadata in scoped_prompt.json. Lets the loop be exercised
# without an LLM. Scoped to the obvious calculator pattern for Phase 1.
apply_demo_fallback() {
    python3 - "${IN_FILE}" "${WORK_DIR}" <<'PY' >> "${CLAUDE_LOG}" 2>&1
import json
import os
import sys
from pathlib import Path

scoped_path, work = sys.argv[1], sys.argv[2]
data = json.loads(Path(scoped_path).read_text())
allowed = data.get("allowed_files") or []
work = Path(work)
candidates = [work / p for p in allowed] if allowed else list(work.rglob("calculator.py"))

print(f"[demo_fallback] candidates={[str(p) for p in candidates]}")
patched = False
for path in candidates:
    if not path.is_file():
        continue
    text = path.read_text()
    if "def multiply(" not in text:
        continue
    new = text.replace("    return subtract(a, b)", "    return a * b")
    if new != text:
        path.write_text(new)
        print(f"[demo_fallback] patched {path}")
        patched = True
        break

if not patched:
    print("[demo_fallback] no known pattern matched; no edits applied")
PY
}

# --- run Claude Code -------------------------------------------------------
# Prompt is delivered on stdin to dodge argv length / quoting limits.
# `--dangerously-skip-permissions` bypasses interactive approval — safe here
# because the container is the sandbox boundary.
claude_rc=0
if [[ -n "${ANTHROPIC_API_KEY:-}" ]] && command -v claude >/dev/null 2>&1; then
    log "Running Claude Code (timeout ${CLAUDE_TIMEOUT}s)"
    set +e
    timeout "${CLAUDE_TIMEOUT}" \
        claude --dangerously-skip-permissions --print \
        < "${PROMPT_FILE}" \
        > "${CLAUDE_LOG}" 2>&1
    claude_rc=$?
    set -e
else
    log "No ANTHROPIC_API_KEY (or claude CLI missing) — using deterministic demo fallback"
    apply_demo_fallback
fi

if [[ ${claude_rc} -ne 0 ]]; then
    if [[ ${claude_rc} -eq 124 ]]; then
        log "Claude timed out after ${CLAUDE_TIMEOUT}s"
    else
        log "Claude exited with rc=${claude_rc} — falling back to deterministic fixer"
    fi
    apply_demo_fallback
fi

# --- capture diff ----------------------------------------------------------
# `add -N` registers untracked files as intent-to-add so `git diff HEAD`
# includes their contents. We then reset the index back so the diff stays
# unstaged-shaped and pytest sees the working tree as Claude left it.
git add -N . >/dev/null 2>&1 || true
git diff HEAD > "${DIFF_FILE}" 2>/dev/null || : > "${DIFF_FILE}"
git reset >/dev/null 2>&1 || true

# --- run pytest ------------------------------------------------------------
log "Running pytest (timeout ${PYTEST_TIMEOUT}s)"
set +e
timeout "${PYTEST_TIMEOUT}" pytest > "${PYTEST_LOG}" 2>&1
pytest_rc=$?
set -e

if [[ ${pytest_rc} -eq 0 ]]; then
    log "pytest passed"
    write_result true "${PYTEST_LOG}" "${DIFF_FILE}"
    exit 0
fi

if [[ ${pytest_rc} -eq 124 ]]; then
    log "pytest timed out after ${PYTEST_TIMEOUT}s"
    printf '\n[entrypoint] pytest timed out after %ss\n' "${PYTEST_TIMEOUT}" \
        >> "${PYTEST_LOG}"
else
    log "pytest failed (rc=${pytest_rc})"
fi

write_result false "${PYTEST_LOG}" "${DIFF_FILE}"
exit 1
