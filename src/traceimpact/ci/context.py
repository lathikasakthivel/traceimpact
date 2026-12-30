"""CI/PR context detection (provider-neutral, GitHub first)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from traceimpact.config import Config
from traceimpact.git_utils import collect_git_info, is_git_repo, merge_base
from traceimpact.legacy import env_lookup


@dataclass
class PrContext:
    provider: str = "local"  # github | gitlab | local | none
    event_name: Optional[str] = None
    repository: Optional[str] = None
    project_id: Optional[str] = None
    pr_number: Optional[int] = None
    base_ref: Optional[str] = None
    head_ref: Optional[str] = None
    head_sha: Optional[str] = None
    base_sha: Optional[str] = None
    token: Optional[str] = None
    actor: Optional[str] = None
    run_id: Optional[str] = None
    server_url: str = "https://github.com"
    api_url: str = "https://api.github.com"
    is_pull_request: bool = False
    event_path: Optional[str] = None
    notes: list[str] = field(default_factory=list)

    @property
    def owner(self) -> Optional[str]:
        if not self.repository or "/" not in self.repository:
            return None
        return self.repository.split("/", 1)[0]

    @property
    def repo(self) -> Optional[str]:
        if not self.repository or "/" not in self.repository:
            return None
        return self.repository.split("/", 1)[1]

    def to_dict(self) -> dict[str, Any]:
        data = {
            "provider": self.provider,
            "event_name": self.event_name,
            "repository": self.repository,
            "project_id": self.project_id,
            "pr_number": self.pr_number,
            "base_ref": self.base_ref,
            "head_ref": self.head_ref,
            "head_sha": self.head_sha,
            "base_sha": self.base_sha,
            "actor": self.actor,
            "run_id": self.run_id,
            "is_pull_request": self.is_pull_request,
            "server_url": self.server_url,
            "api_url": self.api_url,
            "notes": list(self.notes),
        }
        # Never expose the token in serialized context.
        return data


def _read_event(event_path: Optional[str]) -> dict[str, Any]:
    if not event_path:
        return {}
    try:
        return json.loads(Path(event_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def detect_pr_context(
    config: Optional[Config] = None,
    *,
    env: Optional[dict[str, str]] = None,
    cwd: Optional[str | Path] = None,
) -> PrContext:
    """Detect GitHub Actions / PR context from environment variables.

    Works offline: when no CI environment is present the provider resolves to
    ``local`` and the ``check`` command still runs locally with clear output.
    """
    env = dict(os.environ if env is None else env)
    configured = ((config.ci.provider if config else "auto") or "auto").lower()
    context = PrContext()

    event_name = env.get("GITHUB_EVENT_NAME")
    event_path = env.get("GITHUB_EVENT_PATH")
    event = _read_event(event_path)
    pr_event = event.get("pull_request") if isinstance(event, dict) else None
    if not isinstance(pr_event, dict):
        pr_event = {}
    is_github = bool(
        env.get("GITHUB_ACTIONS") == "true"
        or env.get("GITHUB_REPOSITORY")
        or env.get("GITHUB_EVENT_NAME")
    )
    is_gitlab = not is_github and (
        str(env.get("GITLAB_CI", "")).lower() == "true"
        or str(env.get("CI_SERVER_NAME", "")).lower() == "gitlab"
        or (bool(env.get("CI_PROJECT_PATH")) and bool(env.get("CI_SERVER_URL")))
    )

    if is_gitlab:
        context.event_name = env.get("CI_PIPELINE_SOURCE") or env.get("CI_MERGE_REQUEST_EVENT_TYPE")
        context.repository = env.get("CI_PROJECT_PATH")
        context.project_id = env.get("CI_PROJECT_ID")
        context.actor = env.get("CI_PIPELINE_USER_LOGIN") or env.get("GITLAB_USER_LOGIN")
        context.run_id = env.get("CI_PIPELINE_ID") or env.get("CI_JOB_ID")
        context.server_url = env.get("CI_SERVER_URL") or "https://gitlab.com"
        context.api_url = env.get("CI_API_V4_URL") or context.server_url.rstrip("/") + "/api/v4"
        context.token = (
            env_lookup("TRACEIMPACT_GITLAB_TOKEN", env)
            or env.get("GITLAB_TOKEN")
            or env.get("GL_TOKEN")
        )
        context.head_sha = env.get("CI_COMMIT_SHA") or context.head_sha
        context.base_ref = env.get("CI_MERGE_REQUEST_TARGET_BRANCH_NAME") or context.base_ref
        context.head_ref = env.get("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME") or env.get("CI_COMMIT_REF_NAME") or context.head_ref
        iid = env.get("CI_MERGE_REQUEST_IID")
        if iid and str(iid).isdigit():
            context.pr_number = int(iid)
            context.is_pull_request = True
        context.base_sha = env.get("CI_MERGE_REQUEST_DIFF_BASE_SHA") or env.get("CI_MERGE_REQUEST_TARGET_BRANCH_SHA") or context.base_sha

    if is_github:
        context.event_name = event_name
        context.event_path = event_path
        context.repository = env.get("GITHUB_REPOSITORY") or context.repository
        context.actor = env.get("GITHUB_ACTOR")
        context.run_id = env.get("GITHUB_RUN_ID")
        context.server_url = env.get("GITHUB_SERVER_URL", "https://github.com")
        context.api_url = env.get("GITHUB_API_URL", "https://api.github.com")
        context.token = env.get("GITHUB_TOKEN") or env.get("GH_TOKEN")
        context.head_sha = env.get("GITHUB_SHA") or context.head_sha
        context.base_ref = env.get("GITHUB_BASE_REF") or context.base_ref
        context.head_ref = env.get("GITHUB_HEAD_REF") or context.head_ref

        ref = env.get("GITHUB_REF", "")
        if ref.startswith("refs/pull/") and "/" in ref[len("refs/pull/") :]:
            number = ref[len("refs/pull/") :].split("/", 1)[0]
            if number.isdigit():
                context.pr_number = int(number)
                context.is_pull_request = True
        if pr_event:
            if pr_event.get("number") is not None:
                try:
                    context.pr_number = int(pr_event["number"])
                except (TypeError, ValueError):
                    pass
            base = pr_event.get("base") or {}
            head = pr_event.get("head") or {}
            if base.get("ref"):
                context.base_ref = base["ref"]
            if base.get("sha"):
                context.base_sha = base["sha"]
            if head.get("ref"):
                context.head_ref = head["ref"]
            if head.get("sha"):
                context.head_sha = head["sha"]
            context.is_pull_request = context.pr_number is not None
        if event_name == "pull_request" or event_name == "pull_request_target":
            context.is_pull_request = context.pr_number is not None

    # Local/offline simulation overrides (useful for testing PR workflows).
    # TRACEIMPACT_* is canonical; PLANGUARD_* aliases remain supported.
    pr_number = env_lookup("TRACEIMPACT_PR_NUMBER", env)
    if pr_number and not context.pr_number:
        try:
            context.pr_number = int(pr_number)
            context.is_pull_request = True
        except ValueError:
            pass
    base_override = env_lookup("TRACEIMPACT_BASE_REF", env)
    if base_override:
        context.base_ref = base_override
    head_override = env_lookup("TRACEIMPACT_HEAD_REF", env)
    if head_override:
        context.head_ref = head_override
    repo_override = env_lookup("TRACEIMPACT_REPOSITORY", env)
    if not context.repository and repo_override:
        context.repository = repo_override
    project_override = env_lookup("TRACEIMPACT_PROJECT_ID", env)
    if not context.project_id and project_override:
        context.project_id = project_override
    if not context.token:
        if is_gitlab:
            context.token = env_lookup("TRACEIMPACT_GITLAB_TOKEN", env)
        else:
            context.token = env_lookup("TRACEIMPACT_GITHUB_TOKEN", env)

    root = Path(cwd) if cwd else Path(config.project_root if config and config.project_root else Path.cwd())
    if not context.head_sha and is_git_repo(root):
        git = collect_git_info(root)
        context.head_sha = git.commit
        if not context.head_ref and git.branch:
            context.head_ref = git.branch
    if context.base_ref and not context.base_sha and is_git_repo(root):
        context.base_sha = merge_base(context.base_ref, "HEAD", cwd=root)
    if not context.head_ref and context.is_pull_request:
        context.head_ref = env.get("GITHUB_REF_NAME")

    # Provider resolution.
    if configured == "none":
        context.provider = "none"
    elif configured == "local":
        context.provider = "local"
    elif configured == "github":
        context.provider = "github"
    elif configured == "gitlab":
        context.provider = "gitlab"
    else:  # auto
        if context.repository and context.token:
            context.provider = "gitlab" if is_gitlab else "github"
        else:
            context.provider = "local"

    if context.provider == "github" and not context.token:
        context.notes.append("GitHub provider selected but no token was found; publishing will be skipped.")
    if context.provider == "gitlab" and not context.token:
        context.notes.append(
            "GitLab provider selected but no token was found (set TRACEIMPACT_GITLAB_TOKEN; "
            "legacy PLANGUARD_GITLAB_TOKEN is also accepted); publishing will be skipped."
        )
    if context.provider == "local" and is_gitlab:
        context.notes.append(
            "Running locally against GitLab CI (set TRACEIMPACT_GITLAB_TOKEN to publish commit statuses/MR notes)."
        )
    if context.provider == "local" and is_github:
        context.notes.append("Running locally against GitHub Actions environment (set GITHUB_TOKEN to publish checks/comments).")
    return context


__all__ = ["PrContext", "detect_pr_context"]
