"""Orchestrator for the Autonomous PR system.

Drives the full failing-test → opened-PR loop:

    1. Run pytest in the target repo and capture output.
    2. Materialize a fix_request.json artifact.
    3. Triage  → scoped_prompt.json (LLM if API key present, else deterministic).
    4. Build a bare clone of the target and spawn the sandbox container, which
       writes /out/result.json and /out/diff.patch.
       (--local-sandbox bypasses Docker for the demo and runs the same logic
        in-process; useful when Docker is unavailable.)
    5. Hand the diff to pr_poster.py to create branch+commit+PR (or print a
       local summary in --dry-run / no-token mode).

Every stage emits a JSON-line event to stdout so an entire run is auditable
with ``jq``. All artifacts land in ``runs/<iso-timestamp>/``.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Local import keeps the demo fix logic in one place (also used by
# sandbox/entrypoint.sh inside the Docker image).
sys.path.insert(0, str(Path(__file__).resolve().parent))
from demo_fixer import apply_demo_fix  # noqa: E402

LOG = logging.getLogger("orchestrator")

FIX_REQUEST_FILENAME = "fix_request.json"
SCOPED_PROMPT_FILENAME = "scoped_prompt.json"
RESULT_FILENAME = "result.json"
DIFF_FILENAME = "diff.patch"
PR_RESULT_FILENAME = "pr_result.json"

DEFAULT_IMAGE = "claude-code-fix:latest"
DEFAULT_TIMEOUT_SECS = 300
DEFAULT_CONFIDENCE = 0.5
DEFAULT_REPO_PATH = "broken-calc"

# Wall-clock cap on every git invocation in target prep. Cheap local ops
# (init, config, commit) finish in milliseconds; clone of a typical demo
# repo finishes in seconds. 60s is generous enough for slow filesystems
# and short enough to surface a hung subprocess instead of stalling
# the whole pipeline.
GIT_TIMEOUT_SECS = 60

REPO_ROOT = Path(__file__).resolve().parent.parent


# ── event emitter ─────────────────────────────────────────────────────────────


def _emit(event: str, **payload: Any) -> None:
    obj = {"ts": datetime.now(timezone.utc).isoformat(), "event": event}
    obj.update(payload)
    print(json.dumps(obj), flush=True)


# ── pytest ────────────────────────────────────────────────────────────────────


def _run_pytest(repo: Path) -> tuple[str, str, int]:
    _emit("stage", stage="pytest", status="started", repo=str(repo))
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "--tb=long"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        timeout=180,
    )
    elapsed = round(time.monotonic() - t0, 2)
    _emit(
        "stage",
        stage="pytest",
        status="completed",
        exit_code=proc.returncode,
        duration_sec=elapsed,
    )
    return proc.stdout, proc.stderr, proc.returncode


def _build_fix_request(stdout: str, stderr: str, exit_code: int, repo: Path) -> dict[str, Any]:
    failing: list[str] = []
    failing_detail: list[dict[str, str]] = []
    for line in stdout.splitlines():
        if line.startswith("FAILED "):
            rest = line[len("FAILED ") :]
            test_id, _, detail = rest.partition(" - ")
            failing.append(test_id.strip())
            failing_detail.append({"test_id": test_id.strip(), "error_detail": detail.strip()})
    return {
        "repo_path": str(repo),
        "exit_code": exit_code,
        "failing_tests": failing,
        "failing_test_details": failing_detail,
        "stdout": stdout,
        "stderr": stderr,
    }


# ── target repo prep (bare clone) ─────────────────────────────────────────────


def _is_own_git_repo(path: Path) -> bool:
    """True iff ``path`` itself is a git repository (not just nested in one)."""
    return (path / ".git").exists()


def _git_capture(args: list[str], cwd: Path) -> str | None:
    """Run a git command and return stripped stdout, or None on failure.

    A timeout is applied to defend against hung git processes (e.g. a
    repo with a stale ``index.lock`` or a filesystem stuck on I/O).
    """
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECS,
        )
    except subprocess.TimeoutExpired:
        LOG.warning("git %s timed out in %s", " ".join(args), cwd)
        return None
    if proc.returncode != 0:
        return None
    out = proc.stdout.strip()
    return out or None


def _get_remote_url(repo: Path, remote: str = "origin") -> str | None:
    return _git_capture(["remote", "get-url", remote], repo)


def _get_current_branch(repo: Path) -> str | None:
    """Return current branch name, or None when in detached-HEAD state."""
    branch = _git_capture(["rev-parse", "--abbrev-ref", "HEAD"], repo)
    if branch in (None, "HEAD"):
        return None
    return branch


def _materialize_target(repo_path: Path, run_dir: Path) -> tuple[Path, str | None]:
    """Return ``(source, base_branch)`` — an isolated working copy + its base.

    Two paths:

    * **Git repo input** — ``repo_path`` already contains a ``.git/``. We
      ``git clone`` it into ``run_dir/source`` so the user's repo is never
      touched, then rewrite the clone's ``origin`` URL to the user's
      original origin (if any). That preserves enough remote metadata for
      ``pr_poster`` to ``git push`` and ``gh pr create`` against the real
      GitHub remote, while keeping all branch/ref churn inside ``run_dir``.
      If the source has no ``origin`` we drop the clone-of-local origin
      so pr_poster cleanly falls back to a local summary.
    * **Plain directory input** — copy the files into ``run_dir/source``
      and initialize a one-commit git history (the broken-calc demo path).
      No origin remote is configured, so pr_poster prints a local summary.

    In both cases the working copy lives under ``runs/<ts>/source`` and
    the user's source tree is never mutated.

    ``base_branch`` is the branch the user is currently on in the source
    repo (e.g. ``main``); ``None`` if the source is detached or not a
    git repo. It is forwarded to ``pr_poster`` so ``gh pr create`` opens
    the PR against the right base instead of the GitHub default.
    """
    source = run_dir / "source"
    if source.exists():
        shutil.rmtree(source)

    if _is_own_git_repo(repo_path):
        origin_url = _get_remote_url(repo_path, "origin")
        base_branch = _get_current_branch(repo_path)
        _git_run(
            ["git", "clone", "--quiet", str(repo_path), str(source)],
            check=True,
        )
        # Reset the cloned origin (which currently points back at the
        # local user repo) so pr_poster pushes to the real GitHub remote
        # — or to nothing, in which case it prints a local summary.
        if origin_url:
            _git_run(
                ["git", "-C", str(source), "remote", "set-url", "origin", origin_url],
                check=True,
            )
        else:
            _git_run(
                ["git", "-C", str(source), "remote", "remove", "origin"],
                capture_output=True,
            )
        # Local commit identity for any sandbox-side commits; never used for push.
        _git_run(
            ["git", "-C", str(source), "config", "user.email", "autopr@local"],
            check=True,
        )
        _git_run(
            ["git", "-C", str(source), "config", "user.name", "Autonomous PR"],
            check=True,
        )
        _emit(
            "stage",
            stage="target_clone",
            status="completed",
            source=str(source),
            origin=origin_url,
            base_branch=base_branch,
        )
        return source, base_branch

    # Plain directory input — snapshot + fresh git init.
    shutil.copytree(
        repo_path,
        source,
        ignore=shutil.ignore_patterns(
            "__pycache__", ".pytest_cache", "*.pyc", ".venv", "venv", "runs", ".git"
        ),
    )
    _git_run(["git", "init", "-q", "-b", "main"], cwd=source, check=True)
    _git_run(["git", "config", "user.email", "autopr@local"], cwd=source, check=True)
    _git_run(["git", "config", "user.name", "Autonomous PR"], cwd=source, check=True)
    _git_run(["git", "add", "-A"], cwd=source, check=True)
    _git_run(
        ["git", "commit", "-q", "-m", "initial: snapshot of target repo"],
        cwd=source,
        check=True,
    )
    _emit("stage", stage="target_init", status="completed", source=str(source))
    # Plain-dir path is initialized with --initial-branch=main above.
    return source, "main"


def _git_run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    check: bool = False,
    capture_output: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    """``subprocess.run`` wrapper that always applies ``GIT_TIMEOUT_SECS``.

    A hung git process (broken hooks, stale lock, hostile remote) used
    to be able to wedge the whole pipeline indefinitely; the timeout
    surfaces it as a clean failure instead.
    """
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            check=check,
            capture_output=capture_output,
            timeout=GIT_TIMEOUT_SECS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"git timed out after {GIT_TIMEOUT_SECS}s: {' '.join(cmd)}"
        ) from exc


def _make_bare_clone(working: Path, run_dir: Path) -> Path:
    bare = run_dir / "repo.git"
    if bare.exists():
        shutil.rmtree(bare)
    _git_run(
        ["git", "clone", "--bare", "--quiet", str(working), str(bare)],
        check=True,
    )
    _emit("stage", stage="bare_clone", status="completed", bare=str(bare))
    return bare


# ── triage ────────────────────────────────────────────────────────────────────


def _run_triage(fix_request: dict[str, Any], run_dir: Path, threshold: float) -> dict[str, Any] | None:
    _emit("stage", stage="triage", status="started")
    fix_request_path = run_dir / FIX_REQUEST_FILENAME
    scoped_path = run_dir / SCOPED_PROMPT_FILENAME
    fix_request_path.write_text(json.dumps(fix_request, indent=2))

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            [
                sys.executable,
                str(Path(__file__).parent / "triage_agent.py"),
                "--input", str(fix_request_path),
                "--output", str(scoped_path),
            ],
            capture_output=True,
            text=True,
            timeout=90,
        )
    except subprocess.TimeoutExpired:
        _emit("stage", stage="triage", status="timeout")
        return None
    elapsed = round(time.monotonic() - t0, 2)

    if proc.returncode != 0:
        _emit(
            "stage",
            stage="triage",
            status="failed",
            exit_code=proc.returncode,
            duration_sec=elapsed,
            stderr=proc.stderr.strip()[-400:],
        )
        return None

    if not scoped_path.exists():
        _emit("stage", stage="triage", status="failed", reason="no output file")
        return None

    scoped = json.loads(scoped_path.read_text())
    confidence = float(scoped.get("confidence", 0))
    _emit(
        "stage",
        stage="triage",
        status="completed",
        duration_sec=elapsed,
        confidence=confidence,
        allowed_files=scoped.get("allowed_files", []),
    )

    if confidence < threshold:
        _emit(
            "stage",
            stage="triage",
            status="rejected",
            reason=f"confidence {confidence:.2f} < threshold {threshold:.2f}",
        )
        return None

    return scoped


# ── sandbox: docker ──────────────────────────────────────────────────────────


def _ensure_docker_image(image: str, skip_build: bool) -> bool:
    """Return True if ``image`` is present (after building if allowed)."""
    inspect = subprocess.run(
        ["docker", "image", "inspect", image],
        capture_output=True,
    )
    if inspect.returncode == 0:
        return True
    if skip_build:
        return False
    build_script = REPO_ROOT / "sandbox" / "build.sh"
    _emit("stage", stage="docker_build", status="started", image=image)
    rc = subprocess.run([str(build_script)], cwd=str(REPO_ROOT)).returncode
    _emit("stage", stage="docker_build", status="completed", exit_code=rc)
    if rc != 0:
        return False
    return subprocess.run(
        ["docker", "image", "inspect", image], capture_output=True
    ).returncode == 0


def _run_sandbox_docker(
    run_dir: Path, bare_repo: Path, image: str, container_timeout: int
) -> tuple[dict[str, Any], str]:
    _emit("stage", stage="sandbox", status="started", mode="docker")

    in_dir = run_dir / "in"
    out_dir = run_dir / "out"
    in_dir.mkdir(exist_ok=True)
    out_dir.mkdir(exist_ok=True)
    shutil.copy2(run_dir / SCOPED_PROMPT_FILENAME, in_dir / SCOPED_PROMPT_FILENAME)

    container = f"autopr-sandbox-{run_dir.name}"
    cmd = [
        "docker", "run", "--rm",
        f"--name={container}",
        f"--stop-timeout={container_timeout}",
        "-v", f"{bare_repo}:/repo",
        "-v", f"{in_dir}:/in:ro",
        "-v", f"{out_dir}:/out",
        "-e", f"CLAUDE_TIMEOUT={container_timeout}",
    ]
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        if os.environ.get(key):
            cmd.extend(["-e", key])
    if not os.environ.get("ANTHROPIC_API_KEY"):
        cmd.extend(["-e", "DEMO_FALLBACK=1"])
    cmd.append(image)

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=container_timeout + 60
        )
        rc = proc.returncode
        stderr_tail = proc.stderr.strip()[-400:]
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "kill", container], capture_output=True)
        _emit("stage", stage="sandbox", status="timeout")
        return {"success": False, "test_output": "container timed out", "diff": ""}, ""

    elapsed = round(time.monotonic() - t0, 2)
    _emit("stage", stage="sandbox", status="completed", exit_code=rc, duration_sec=elapsed,
          stderr=stderr_tail)
    return _read_sandbox_outputs(out_dir)


# ── sandbox: local (no docker) ───────────────────────────────────────────────


def _run_sandbox_local(
    run_dir: Path, bare_repo: Path, container_timeout: int
) -> tuple[dict[str, Any], str]:
    """Run the sandbox flow in-process, no Docker.

    Mirrors the entrypoint: create a worktree off the bare repo, install
    requirements (best-effort), invoke claude (if available + API key),
    or fall back to the deterministic demo fixer, then run pytest and
    capture the diff.
    """
    _emit("stage", stage="sandbox", status="started", mode="local")
    in_dir = run_dir / "in"
    out_dir = run_dir / "out"
    in_dir.mkdir(exist_ok=True)
    out_dir.mkdir(exist_ok=True)
    shutil.copy2(run_dir / SCOPED_PROMPT_FILENAME, in_dir / SCOPED_PROMPT_FILENAME)

    work = run_dir / "work"
    if work.exists():
        shutil.rmtree(work)
    subprocess.run(
        ["git", "worktree", "add", "--detach", "-q", str(work), "HEAD"],
        cwd=str(bare_repo), check=True,
    )

    try:
        scoped = json.loads((in_dir / SCOPED_PROMPT_FILENAME).read_text())
        prompt = scoped.get("prompt", "")
        allowed = scoped.get("allowed_files", []) or []

        # Best-effort: install requirements.txt if present.
        reqs = work / "requirements.txt"
        if reqs.exists():
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "-r", str(reqs)],
                check=False, capture_output=True, timeout=120,
            )

        applied_via = _local_fixer(work, prompt, allowed)
        _emit("stage", stage="local_fix", applied_via=applied_via)

        # Capture diff and run pytest.
        subprocess.run(["git", "add", "-N", "."], cwd=work, capture_output=True)
        diff_proc = subprocess.run(
            ["git", "diff", "HEAD"], cwd=work, capture_output=True, text=True
        )
        diff_text = diff_proc.stdout
        subprocess.run(["git", "reset", "-q"], cwd=work, capture_output=True)

        t0 = time.monotonic()
        pytest_proc = subprocess.run(
            [sys.executable, "-m", "pytest"],
            cwd=work, capture_output=True, text=True, timeout=container_timeout,
        )
        elapsed = round(time.monotonic() - t0, 2)
        success = pytest_proc.returncode == 0

        result = {
            "success": success,
            "test_output": (pytest_proc.stdout + pytest_proc.stderr)[-32_000:],
            "diff": diff_text,
        }
        (out_dir / RESULT_FILENAME).write_text(json.dumps(result, indent=2))
        (out_dir / DIFF_FILENAME).write_text(diff_text)
        _emit(
            "stage", stage="sandbox", status="completed", mode="local",
            success=success, duration_sec=elapsed,
        )
        return result, diff_text
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(work)],
            cwd=str(bare_repo), capture_output=True,
        )
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)


def _local_fixer(work: Path, prompt: str, allowed_files: list[str]) -> str:
    """Try Claude Code CLI first; otherwise apply the deterministic demo fix."""
    if os.environ.get("ANTHROPIC_API_KEY") and shutil.which("claude"):
        try:
            proc = subprocess.run(
                ["claude", "--dangerously-skip-permissions", "--print"],
                cwd=str(work), input=prompt, text=True,
                capture_output=True, timeout=300,
            )
            if proc.returncode == 0:
                return "claude"
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass
    apply_demo_fix(work, allowed_files)
    return "demo_fallback"


# ── shared sandbox output reader ─────────────────────────────────────────────


def _read_sandbox_outputs(out_dir: Path) -> tuple[dict[str, Any], str]:
    result: dict[str, Any] = {"success": False, "test_output": "", "diff": ""}
    diff_text = ""
    rp = out_dir / RESULT_FILENAME
    dp = out_dir / DIFF_FILENAME
    if rp.exists():
        try:
            result = json.loads(rp.read_text())
        except json.JSONDecodeError:
            result = {"success": False, "test_output": "result.json was not valid JSON", "diff": ""}
    if dp.exists():
        diff_text = dp.read_text()
    return result, diff_text


# ── pr_poster ────────────────────────────────────────────────────────────────


def _post_pr(
    run_dir: Path,
    target_repo: Path,
    dry_run: bool,
    reasoning: str | None,
    base_branch: str | None,
) -> int:
    diff_path = run_dir / DIFF_FILENAME
    pr_result_path = run_dir / PR_RESULT_FILENAME
    args = [
        sys.executable,
        str(Path(__file__).parent / "pr_poster.py"),
        "--repo-path", str(target_repo),
        "--diff", str(diff_path),
        "--run-timestamp", run_dir.name,
        "--result-file", str(pr_result_path),
    ]
    if reasoning:
        args.extend(["--reasoning", reasoning])
    if base_branch:
        args.extend(["--base-branch", base_branch])
    if dry_run:
        args.append("--dry-run")

    _emit("stage", stage="pr_poster", status="started", dry_run=dry_run)
    t0 = time.monotonic()
    proc = subprocess.run(args, capture_output=True, text=True, timeout=120)
    elapsed = round(time.monotonic() - t0, 2)

    if proc.stdout:
        sys.stdout.write(proc.stdout)
    if proc.stderr:
        sys.stderr.write(proc.stderr)

    # Canonical channel is the result file pr_poster writes; fall back to a
    # stdout scan only if the file is unreadable (older pr_poster, race, etc.)
    pr_url = _read_pr_result(pr_result_path)
    if pr_url is _UNSET:
        pr_url = _scan_pr_url_from_stdout(proc.stdout)

    _emit(
        "stage",
        stage="pr_poster",
        status="completed" if proc.returncode == 0 else "failed",
        exit_code=proc.returncode,
        duration_sec=elapsed,
        pr_url=pr_url,
    )
    return proc.returncode


# Sentinel used by _read_pr_result to distinguish "no pr_url yet" from
# "result file unreadable, fall back to stdout scan".
_UNSET: Any = object()


def _read_pr_result(path: Path) -> Any:
    """Return the pr_url from ``path`` (None if the run didn't produce one),
    or ``_UNSET`` when the file is missing or unparseable so the caller can
    fall back to the legacy stdout-scan behavior.
    """
    if not path.is_file():
        return _UNSET
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return _UNSET
    return payload.get("pr_url")


def _scan_pr_url_from_stdout(stdout: str) -> str | None:
    """Best-effort fallback: pull pr_url out of pr_poster's stdout JSON."""
    start = stdout.find("{")
    end = stdout.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        payload = json.loads(stdout[start : end + 1])
    except json.JSONDecodeError:
        return None
    return payload.get("pr_url")


# ── main ─────────────────────────────────────────────────────────────────────


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Autonomous PR Generation Loop")
    p.add_argument(
        "--repo-path", default=DEFAULT_REPO_PATH,
        help=f"Target repo containing failing tests (default: {DEFAULT_REPO_PATH})",
    )
    p.add_argument("--dry-run", action="store_true", help="Skip git push / gh pr create")
    p.add_argument(
        "--confidence-threshold", type=float, default=DEFAULT_CONFIDENCE,
        help=f"Minimum triage confidence to proceed (default: {DEFAULT_CONFIDENCE})",
    )
    p.add_argument(
        "--timeout", type=int, default=DEFAULT_TIMEOUT_SECS,
        help=f"Sandbox wall-clock timeout in seconds (default: {DEFAULT_TIMEOUT_SECS})",
    )
    p.add_argument(
        "--skip-docker-build", action="store_true",
        help="Don't try to build the sandbox image; assume it already exists.",
    )
    p.add_argument(
        "--local-sandbox", action="store_true",
        help="Run sandbox logic in-process instead of in Docker (demo / no-docker mode).",
    )
    p.add_argument("--image", default=os.environ.get("SANDBOX_IMAGE", DEFAULT_IMAGE))
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    repo_path = Path(args.repo_path).resolve()
    if not repo_path.is_dir():
        LOG.error("Repo path does not exist: %s", repo_path)
        return 2

    _emit("run_start", repo_path=str(repo_path), dry_run=args.dry_run,
          local_sandbox=args.local_sandbox)

    # 1. Run pytest in target repo.
    stdout, stderr, exit_code = _run_pytest(repo_path)
    if exit_code == 0:
        _emit("done", status="noop", reason="all tests pass")
        return 0

    fix_request = _build_fix_request(stdout, stderr, exit_code, repo_path)
    if not fix_request["failing_tests"]:
        _emit("done", status="noop", reason="no FAILED lines parsed from pytest output")
        return 0

    # 2. Set up run dir.
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_dir = REPO_ROOT / "runs" / timestamp
    run_dir.mkdir(parents=True, exist_ok=True)
    _emit("run_dir", path=str(run_dir))

    # 3. Triage.
    scoped = _run_triage(fix_request, run_dir, args.confidence_threshold)
    if scoped is None:
        _emit("done", status="rejected", reason="triage rejected the fix request")
        return 0

    # 4. Materialize bare clone of target repo.
    working, base_branch = _materialize_target(repo_path, run_dir)
    bare = _make_bare_clone(working, run_dir)

    # 5. Run sandbox.
    if args.local_sandbox:
        result, diff = _run_sandbox_local(run_dir, bare, args.timeout)
    else:
        if not _ensure_docker_image(args.image, args.skip_docker_build):
            _emit(
                "done", status="failed",
                reason=f"docker image '{args.image}' missing; "
                       "use --local-sandbox or drop --skip-docker-build",
            )
            return 1
        result, diff = _run_sandbox_docker(run_dir, bare, args.image, args.timeout)

    # Mirror sandbox outputs into the run dir top-level so downstream stages
    # (and humans) have a single canonical location to look.
    (run_dir / RESULT_FILENAME).write_text(json.dumps(result, indent=2))
    (run_dir / DIFF_FILENAME).write_text(diff or "")

    if not result.get("success"):
        _emit("done", status="failed", reason="sandbox did not produce passing tests")
        return 1
    if not (diff or "").strip():
        _emit("done", status="failed", reason="empty diff")
        return 1

    # 6. PR poster.
    rc = _post_pr(
        run_dir, working, args.dry_run, scoped.get("reasoning"), base_branch
    )
    if rc != 0:
        _emit("done", status="failed", reason="pr_poster non-zero exit")
        return rc

    _emit("done", status="ok", run_dir=str(run_dir))
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(main())
