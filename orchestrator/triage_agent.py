"""Triage agent for the Autonomous PR system.

Takes a structured ``fix_request.json`` (built by the orchestrator from a
failing pytest run) and emits ``scoped_prompt.json`` with the contract:

    {
        "prompt":        str,    # natural-language fix instruction for the fixer
        "confidence":    float,  # 0..1 estimate that an autonomous fix is safe
        "allowed_files": [str],  # repo-relative paths the fixer may edit
        "reasoning":     str     # short rationale for the score / scope
    }

Two execution paths:

* If ``ANTHROPIC_API_KEY`` or ``OPENAI_API_KEY`` is set, the agent calls the
  corresponding API over plain HTTPS (no third-party deps).
* On any LLM error — and as the default when no key is configured — the
  agent falls back to a deterministic local triage that parses the pytest
  output, identifies the implicated source files, and produces a scoped
  prompt directly. This guarantees the loop is always demoable.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any, Final

LOGGER: Final[logging.Logger] = logging.getLogger("triage_agent")

ANTHROPIC_URL: Final[str] = "https://api.anthropic.com/v1/messages"
ANTHROPIC_MODEL: Final[str] = os.environ.get("TRIAGE_ANTHROPIC_MODEL", "claude-sonnet-4-5")
ANTHROPIC_VERSION: Final[str] = "2023-06-01"

OPENAI_URL: Final[str] = "https://api.openai.com/v1/chat/completions"
OPENAI_MODEL: Final[str] = os.environ.get("TRIAGE_OPENAI_MODEL", "gpt-4o-mini")

REQUEST_TIMEOUT_SECS: Final[int] = 60
MAX_OUTPUT_TOKENS: Final[int] = 1024

SYSTEM_PROMPT: Final[str] = """\
You are a triage agent for an autonomous bug-fixing pipeline. You analyze a
failing pytest run and decide whether an autonomous code-edit agent should
attempt a fix.

Respond with a single JSON object and nothing else:

{
  "prompt":        string,   // imperative instructions for the fixer agent
  "confidence":    number,   // 0..1, how safe an autonomous fix is here
  "allowed_files": [string], // repo-relative paths the fixer may edit
  "reasoning":     string    // short explanation of confidence + scope
}

Confidence rubric:
  >= 0.8  small, well-localized logic bug with a clear failing assertion
  0.5-0.8 likely fixable but spans multiple files or has ambiguous intent
  <  0.5  unclear, environmental, flaky, or potentially destructive

Restrict allowed_files to source files implied by the traceback. Never
include test files unless the test itself is clearly buggy. Never include
config, lockfiles, or CI files. The prompt should be concise, reference the
failing test name(s), and tell the fixer to keep the change minimal and
re-run pytest.
"""


@dataclass(frozen=True)
class ScopedPrompt:
    prompt: str
    confidence: float
    allowed_files: list[str] = field(default_factory=list)
    reasoning: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True)


class TriageError(RuntimeError):
    """Raised when triage cannot produce a valid scoped prompt."""


# ── shared helpers ────────────────────────────────────────────────────────────


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n... [truncated {len(text) - limit} chars] ...\n{text[-half:]}"


def _build_user_message(fix_request: dict[str, Any]) -> str:
    failing = fix_request.get("failing_tests") or []
    repo = fix_request.get("repo_path") or "."
    stdout = fix_request.get("stdout") or ""
    stderr = fix_request.get("stderr") or ""
    exit_code = fix_request.get("exit_code")
    lines = [
        f"Repository path: {repo}",
        f"pytest exit code: {exit_code}",
        f"Failing tests ({len(failing)}):",
    ]
    lines.extend(f"  - {n}" for n in failing[:25])
    if len(failing) > 25:
        lines.append(f"  ... and {len(failing) - 25} more")
    lines.append("\n--- pytest stdout (truncated) ---")
    lines.append(_truncate(stdout, 8_000))
    if stderr.strip():
        lines.append("\n--- pytest stderr (truncated) ---")
        lines.append(_truncate(stderr, 4_000))
    lines.append("\nRespond with the scoped JSON object only. No prose, no code fences.")
    return "\n".join(lines)


# ── LLM transports (urllib only, no third-party deps) ────────────────────────


def _http_post(url: str, headers: dict[str, str], body: dict[str, Any]) -> dict[str, Any]:
    payload = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SECS) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1_000]
        raise TriageError(f"HTTP {exc.code} from {url}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TriageError(f"network error calling {url}: {exc}") from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TriageError(f"non-JSON response from {url}: {raw[:500]}") from exc


def _call_anthropic(api_key: str, user_msg: str) -> str:
    headers = {
        "x-api-key": api_key,
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }
    body = {
        "model": ANTHROPIC_MODEL,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": user_msg}],
    }
    data = _http_post(ANTHROPIC_URL, headers, body)
    blocks = data.get("content") or []
    text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
    if not text:
        raise TriageError(f"empty Anthropic response: {json.dumps(data)[:500]}")
    return text


def _call_openai(api_key: str, user_msg: str) -> str:
    headers = {
        "authorization": f"Bearer {api_key}",
        "content-type": "application/json",
    }
    body = {
        "model": OPENAI_MODEL,
        "max_tokens": MAX_OUTPUT_TOKENS,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
    }
    data = _http_post(OPENAI_URL, headers, body)
    try:
        text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise TriageError(f"unexpected OpenAI response: {json.dumps(data)[:500]}") from exc
    if not text or not text.strip():
        raise TriageError("empty OpenAI response")
    return text.strip()


_JSON_FENCE_RE: Final[re.Pattern[str]] = re.compile(
    r"```(?:json)?\s*(?P<body>\{.*?\})\s*```", re.DOTALL
)


def _extract_json_object(text: str) -> dict[str, Any]:
    candidate = text.strip()
    fence = _JSON_FENCE_RE.search(candidate)
    if fence:
        candidate = fence.group("body")
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass
    start, end = candidate.find("{"), candidate.rfind("}")
    if start == -1 or end <= start:
        raise TriageError(f"could not locate JSON object: {text[:300]}")
    try:
        return json.loads(candidate[start : end + 1])
    except json.JSONDecodeError as exc:
        raise TriageError(f"invalid JSON in response: {exc}") from exc


def _coerce_scoped_prompt(obj: dict[str, Any]) -> ScopedPrompt:
    prompt = obj.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise TriageError("response missing string field 'prompt'")
    try:
        confidence = max(0.0, min(1.0, float(obj.get("confidence", 0.0))))
    except (TypeError, ValueError) as exc:
        raise TriageError(f"non-numeric confidence: {obj.get('confidence')!r}") from exc
    raw_files = obj.get("allowed_files") or []
    if not isinstance(raw_files, list) or not all(isinstance(p, str) for p in raw_files):
        raise TriageError("allowed_files must be a list of strings")
    reasoning = obj.get("reasoning") or ""
    if not isinstance(reasoning, str):
        reasoning = str(reasoning)
    return ScopedPrompt(
        prompt=prompt.strip(),
        confidence=confidence,
        allowed_files=[p.strip() for p in raw_files if p.strip()],
        reasoning=reasoning.strip(),
    )


# ── deterministic fallback ───────────────────────────────────────────────────

# pytest writes both deep traceback frames ("file:line: in funcname") and
# concise tail lines ("file:line: AssertionError" / "<message>"). Catch both.
_TRACEBACK_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<path>(?:[A-Za-z]:)?[^\s:]+\.py):\d+:\s+(?:in\s+\S+|.+)", re.MULTILINE
)
# pytest's `where N = func(args)` lines identify the failing function. The
# real-world line shape is "E        +  where -1 = multiply(2, 3)" with an
# "E" prefix marking captured stderr — accept either prefix.
_WHERE_RE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:E\s+)?\+\s*where\s+\S+\s*=\s*(?P<sym>\w+)\(", re.MULTILINE
)


def _normalize_paths(paths: list[str], repo_root: str) -> list[str]:
    """Strip repo_root prefix and exclude test files / cache dirs."""
    cleaned: list[str] = []
    seen: set[str] = set()
    repo_root = repo_root.rstrip("/")
    for raw in paths:
        p = raw.strip()
        if repo_root and p.startswith(repo_root + "/"):
            p = p[len(repo_root) + 1 :]
        # drop traceback frames inside the standard library / site-packages
        if "/site-packages/" in p or p.startswith("/usr/") or p.startswith("/opt/"):
            continue
        # drop test files
        base = os.path.basename(p)
        if base.startswith("test_") or base.endswith("_test.py") or "/tests/" in p:
            continue
        if p in seen:
            continue
        seen.add(p)
        cleaned.append(p)
    return cleaned


def _resolve_symbols_in_repo(repo: str, symbols: list[str]) -> list[str]:
    """Find non-test source files that ``def`` any of the given symbols.

    Used when the pytest traceback only points at the test file (typical for
    assertion-level failures) and we still need to scope the fixer.
    """
    if not symbols or not repo:
        return []
    repo_root = os.path.abspath(repo)
    if not os.path.isdir(repo_root):
        return []
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        # Skip vendored / cache / VCS dirs eagerly.
        dirnames[:] = [
            d for d in dirnames
            if d not in {".git", "__pycache__", ".pytest_cache", ".venv", "venv", "node_modules"}
        ]
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            if fn.startswith("test_") or fn.endswith("_test.py"):
                continue
            full = os.path.join(dirpath, fn)
            if "/tests/" in full or "/test/" in full:
                continue
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError:
                continue
            if any(re.search(rf"^\s*def\s+{re.escape(s)}\s*\(", text, re.MULTILINE) for s in symbols):
                rel = os.path.relpath(full, repo_root)
                found.append(rel)
    return sorted(set(found))


def _fallback_triage(fix_request: dict[str, Any]) -> ScopedPrompt:
    failing = fix_request.get("failing_tests") or []
    stdout = fix_request.get("stdout") or ""
    repo = fix_request.get("repo_path") or "."

    candidate_paths = _TRACEBACK_RE.findall(stdout)
    allowed = _normalize_paths(candidate_paths, repo)
    symbols = sorted({m.group("sym") for m in _WHERE_RE.finditer(stdout)})

    if not failing:
        return ScopedPrompt(
            prompt="No failing tests detected; nothing to do.",
            confidence=0.0,
            allowed_files=[],
            reasoning="Deterministic fallback: pytest output contained no FAILED lines.",
        )

    # If the traceback didn't yield any source files (typical for plain
    # assertion failures), grep the repo for files defining the implicated
    # symbols. Keep the search confined to non-test .py files.
    if not allowed and symbols:
        allowed = _resolve_symbols_in_repo(repo, symbols)

    # Confidence heuristics:
    #   - exactly one source file resolved → 0.85
    #   - source files + identified symbols → 0.7
    #   - source files only                 → 0.55
    #   - otherwise                          → 0.4
    if len(allowed) == 1:
        confidence = 0.85
    elif allowed and symbols:
        confidence = 0.70
    elif allowed:
        confidence = 0.55
    else:
        confidence = 0.40

    test_list = ", ".join(failing[:5]) + (
        f" (+{len(failing) - 5} more)" if len(failing) > 5 else ""
    )
    files_clause = (
        f"Edit only: {', '.join(allowed)}." if allowed else "Locate the bug from the traceback."
    )
    sym_clause = (
        f" The failing assertion implicates the function(s): {', '.join(symbols)}."
        if symbols else ""
    )

    prompt = (
        f"The pytest suite is failing. Failing test(s): {test_list}. "
        f"{files_clause}{sym_clause} "
        "Make the smallest possible change to make the assertions pass. "
        "Do not modify the test files, requirements, or CI config. "
        "After editing, re-run `pytest` and ensure every test passes."
    )
    reasoning = (
        f"Deterministic fallback: parsed {len(candidate_paths)} traceback frame(s), "
        f"resolved {len(allowed)} candidate source file(s), "
        f"observed {len(symbols)} implicated symbol(s) → confidence {confidence:.2f}."
    )
    return ScopedPrompt(
        prompt=prompt,
        confidence=confidence,
        allowed_files=allowed,
        reasoning=reasoning,
    )


# ── public entrypoint ────────────────────────────────────────────────────────


def triage(fix_request: dict[str, Any]) -> ScopedPrompt:
    """Run triage. Tries Anthropic, then OpenAI, then deterministic fallback."""
    user_msg = _build_user_message(fix_request)

    anthropic_key = os.environ.get("ANTHROPIC_API_KEY")
    openai_key = os.environ.get("OPENAI_API_KEY")

    if anthropic_key:
        try:
            text = _call_anthropic(anthropic_key, user_msg)
            return _coerce_scoped_prompt(_extract_json_object(text))
        except TriageError as exc:
            LOGGER.warning("Anthropic triage failed, falling back: %s", exc)

    if openai_key:
        try:
            text = _call_openai(openai_key, user_msg)
            return _coerce_scoped_prompt(_extract_json_object(text))
        except TriageError as exc:
            LOGGER.warning("OpenAI triage failed, falling back: %s", exc)

    LOGGER.info("Using deterministic local triage (no usable API key).")
    return _fallback_triage(fix_request)


# ── CLI ──────────────────────────────────────────────────────────────────────


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Triage a failing pytest run.")
    p.add_argument("--input", "-i", required=True, help="Path to fix_request.json")
    p.add_argument("--output", "-o", required=True, help="Path to write scoped_prompt.json")
    p.add_argument("--verbose", "-v", action="store_true")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    try:
        with open(args.input, "r", encoding="utf-8") as fh:
            fix_request = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.error("failed to read %s: %s", args.input, exc)
        return 2

    try:
        scoped = triage(fix_request)
    except TriageError as exc:
        LOGGER.error("triage failed: %s", exc)
        return 1

    try:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(scoped.to_json())
    except OSError as exc:
        LOGGER.error("failed to write %s: %s", args.output, exc)
        return 2

    LOGGER.info(
        "triage complete: confidence=%.2f files=%d",
        scoped.confidence,
        len(scoped.allowed_files),
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
