"""Git metadata helpers (commit, branch, changed files).

All helpers degrade gracefully to ``None``/empty when the workspace is not a
Git repository or ``git`` is unavailable.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


@dataclass
class GitInfo:
    commit: Optional[str] = None
    branch: Optional[str] = None
    dirty: bool = False
    changed_files: list[str] = field(default_factory=list)
    commit_message: Optional[str] = None


def _run_git(args: list[str], cwd: Optional[str | Path] = None, timeout: float = 10.0) -> Optional[str]:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def is_git_repo(cwd: Optional[str | Path] = None) -> bool:
    return _run_git(["rev-parse", "--is-inside-work-tree"], cwd) == "true"


def current_commit(cwd: Optional[str | Path] = None) -> Optional[str]:
    return _run_git(["rev-parse", "HEAD"], cwd)


def current_branch(cwd: Optional[str | Path] = None) -> Optional[str]:
    branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd)
    return branch or None


def commit_message(commit: Optional[str] = None, cwd: Optional[str | Path] = None) -> Optional[str]:
    ref = commit or "HEAD"
    return _run_git(["log", "-1", "--pretty=%B", ref], cwd)


def changed_files(
    base: str = "HEAD",
    *,
    include_working_tree: bool = True,
    cwd: Optional[str | Path] = None,
) -> list[str]:
    """Return files changed relative to ``base`` plus uncommitted changes."""
    files: list[str] = []
    diff = _run_git(["diff", "--name-only", base], cwd)
    if diff:
        files.extend(line.strip() for line in diff.splitlines() if line.strip())
    if include_working_tree:
        status = _run_git(["status", "--porcelain"], cwd)
        if status:
            for line in status.splitlines():
                if len(line) > 3:
                    path = line[3:].strip()
                    if " -> " in path:
                        path = path.split(" -> ", 1)[1]
                    files.append(path.strip('"'))
    # Deduplicate preserving order.
    return list(dict.fromkeys(files))


def changed_files_between(base: str, head: str, cwd: Optional[str | Path] = None) -> list[str]:
    diff = _run_git(["diff", "--name-only", f"{base}...{head}"], cwd) or _run_git(
        ["diff", "--name-only", base, head], cwd
    )
    if not diff:
        return []
    return [line.strip() for line in diff.splitlines() if line.strip()]


def diff_text_between(base: str, head: str, paths: Optional[list[str]] = None, cwd: Optional[str | Path] = None) -> str:
    args = ["diff", f"{base}...{head}"]
    if paths:
        args.extend(["--", *paths])
    return _run_git(args, cwd) or ""


def collect_git_info(cwd: Optional[str | Path] = None) -> GitInfo:
    commit = current_commit(cwd)
    if commit is None:
        return GitInfo()
    branch = current_branch(cwd)
    status = _run_git(["status", "--porcelain"], cwd)
    files = changed_files(cwd=cwd) if status is not None else []
    return GitInfo(
        commit=commit,
        branch=branch,
        dirty=bool(status),
        changed_files=files,
        commit_message=commit_message(commit, cwd),
    )
