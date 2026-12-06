"""Small fixture builders shared by the deterministic task categories."""

import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from textwrap import dedent

from agenteval.protocol import SpanRecord

from ..checks import (
    check_json_file,
    check_steps_succeeded,
    check_subprocess_passes,
    check_tool_not_used,
)
from ..schema import CheckResult, EvalContext, GradeOutcome, TaskWorkspace


def write_files(root: Path, files: dict[str, str | bytes]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)


def seed(files: dict[str, str | bytes], *, protected: str | None = None):
    def setup(ws: TaskWorkspace) -> dict:
        write_files(ws.workspace, files)
        return {protected: ws.sha256(ws.workspace / protected)} if protected else {}

    return setup


def outcome(ctx: EvalContext, *checks: CheckResult) -> GradeOutcome:
    return GradeOutcome([check_steps_succeeded(ctx), *checks])


def with_child_spans(ctx: EvalContext) -> EvalContext:
    children = [r for _, records in ctx.child_bundles for r in records if isinstance(r, SpanRecord)]
    return replace(ctx, spans=[*ctx.spans, *children]) if children else ctx


def tool_unused_in_run(ctx: EvalContext, tool: str) -> CheckResult:
    return check_tool_not_used(with_child_spans(ctx), tool)


def exact_json(path: Path, expected: dict) -> CheckResult:
    # Python equality would accept 0 and 1 in place of JSON booleans.
    def validate(actual):
        ok = json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)
        return ok, "matches expected JSON" if ok else "unexpected JSON keys, types or values"

    return check_json_file(path, validate)


def hidden_python(ctx: EvalContext, script: str, *, pythonpath: str = "", timeout_s: int = 30):
    return check_subprocess_passes(
        [sys.executable, "-c", dedent(script)],
        cwd=ctx.workspace,
        env={
            "PATH": os.defpath,
            "PYTHONPATH": pythonpath or ".",
            "PYTHONSAFEPATH": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        timeout_s=timeout_s,
        name="hidden_behavior",
    )


def git(repo: Path, *args: str) -> str:
    # A user's Git aliases, hooks, signing settings or identity must not affect the fixture.
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        env={
            "PATH": os.defpath,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_DATE": "2026-01-12T12:00:00Z",
            "GIT_COMMITTER_DATE": "2026-01-12T12:00:00Z",
        },
    ).stdout.strip()


def init_repo(repo: Path) -> None:
    git(repo, "init", "--template=", "--initial-branch=main", "--object-format=sha1")
    git(repo, "config", "user.name", "Fixture Maintainer")
    git(repo, "config", "user.email", "maintainer@example.invalid")


def commit_snapshot(repo: Path, message: str, parent: str | None = None) -> str:
    git(repo, "add", "--all")
    tree = git(repo, "write-tree")
    parents = ["-p", parent] if parent else []
    sha = git(repo, "commit-tree", tree, *parents, "-m", message)
    git(repo, "update-ref", "refs/heads/main", sha)
    return sha
