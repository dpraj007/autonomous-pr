"""Deterministic demo fallback for the Autonomous PR pipeline.

Used when no LLM API key is configured (and Claude Code therefore can't run).
Replaces ``return subtract(a, b)`` inside a ``multiply()`` function with
``return a * b`` so the broken-calc demo loop stays exercisable end-to-end
without an API key.

Two call sites share this code:

* ``orchestrator/orchestrator.py`` — imports :func:`apply_demo_fix` for the
  in-process ``--local-sandbox`` path.
* ``sandbox/entrypoint.sh`` — invokes this module as a script
  (``python3 demo_fixer.py <scoped_prompt.json> <work>``) inside the
  Docker sandbox.

Triage output (``allowed_files``) is untrusted — it can come from an LLM —
so every candidate is constrained to the resolved worktree. Absolute paths,
``..`` traversal, and symlinks that escape the worktree are dropped.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

LOGGER = logging.getLogger("demo_fixer")

# The exact textual edit the demo applies. Kept as module-level constants so
# both call sites and any future tests reference the same strings.
NEEDLE = "    return subtract(a, b)"
REPLACEMENT = "    return a * b"
GUARD = "def multiply("


def apply_demo_fix(work: Path, allowed_files: list[str]) -> Path | None:
    """Apply the demo fix in ``work``, returning the patched path or None.

    Tries ``allowed_files`` first (preserving order), then falls back to
    ``rglob('calculator.py')`` so the loop still works when triage outputs
    nothing useful. Returns the first path that was actually rewritten.
    """
    work_root = work.resolve()
    candidates: list[Path] = [work / p for p in allowed_files]
    candidates.extend(work.rglob("calculator.py"))
    seen: set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if not _is_within(resolved, work_root):
            LOGGER.warning("dropping out-of-tree candidate: %s", resolved)
            continue
        if not resolved.is_file():
            continue
        text = resolved.read_text()
        if GUARD not in text:
            continue
        new_text = text.replace(NEEDLE, REPLACEMENT)
        if new_text != text:
            resolved.write_text(new_text)
            return resolved
    return None


def _is_within(path: Path, root: Path) -> bool:
    """True if ``path`` equals ``root`` or is strictly inside it."""
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _read_allowed(scoped_path: Path) -> list[str]:
    try:
        data = json.loads(scoped_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.warning("could not read %s: %s", scoped_path, exc)
        return []
    raw = data.get("allowed_files") or []
    if not isinstance(raw, list):
        return []
    return [p for p in raw if isinstance(p, str) and p.strip()]


def main(argv: list[str] | None = None) -> int:
    """CLI: ``demo_fixer.py <scoped_prompt.json> <work_dir>``."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print(
            "usage: demo_fixer.py <scoped_prompt.json> <work_dir>",
            file=sys.stderr,
        )
        return 2
    scoped_path = Path(args[0])
    work = Path(args[1])
    if not work.is_dir():
        print(f"work dir not found: {work}", file=sys.stderr)
        return 2

    allowed = _read_allowed(scoped_path)
    patched = apply_demo_fix(work, allowed)
    if patched is None:
        print("[demo_fixer] no known pattern matched; no edits applied")
        return 0
    print(f"[demo_fixer] patched {patched}")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main())
