"""Provider-neutral CI reporting interfaces.

GitHub and GitLab are implemented. Other providers (Bitbucket, ...) can be
added by implementing :class:`CiProvider` and registering it in
:func:`get_provider` without touching the check workflow.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional

from traceimpact.ci.context import PrContext
from traceimpact.config import Config
from traceimpact.legacy import CANONICAL_SUMMARY_MARKER


@dataclass
class PublishResult:
    kind: str  # check | comment
    ok: bool = False
    skipped: bool = False
    detail: str = ""
    url: Optional[str] = None
    id: Optional[str] = None
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "ok": self.ok,
            "skipped": self.skipped,
            "detail": self.detail,
            "url": self.url,
            "id": self.id,
        }


class CiProvider(ABC):
    """Abstract reporting provider for checks and PR comments."""

    name: str = "base"

    @abstractmethod
    def publish_check(
        self,
        *,
        name: str,
        head_sha: Optional[str],
        conclusion: str,
        title: str,
        summary: str,
        text: Optional[str] = None,
        details_url: Optional[str] = None,
        external_id: Optional[str] = None,
    ) -> PublishResult:
        """Create/update a commit check run."""

    @abstractmethod
    def publish_comment(
        self,
        *,
        pr_number: Optional[int],
        body: str,
        marker: str = CANONICAL_SUMMARY_MARKER,
    ) -> PublishResult:
        """Create or update the PR summary comment."""


class LocalProvider(CiProvider):
    """Offline provider: nothing is published, the CLI prints the summary."""

    name = "local"

    def publish_check(self, **kwargs) -> PublishResult:  # type: ignore[override]
        return PublishResult(
            kind="check",
            ok=True,
            skipped=True,
            detail="local mode: check run not published (no remote provider configured)",
        )

    def publish_comment(self, **kwargs) -> PublishResult:  # type: ignore[override]
        return PublishResult(
            kind="comment",
            ok=True,
            skipped=True,
            detail="local mode: PR comment not published (no remote provider configured)",
        )


class NoopProvider(CiProvider):
    name = "none"

    def publish_check(self, **kwargs) -> PublishResult:  # type: ignore[override]
        return PublishResult(kind="check", ok=True, skipped=True, detail="publishing disabled (ci.provider=none)")

    def publish_comment(self, **kwargs) -> PublishResult:  # type: ignore[override]
        return PublishResult(kind="comment", ok=True, skipped=True, detail="publishing disabled (ci.provider=none)")


def get_provider(context: PrContext, config: Config) -> CiProvider:
    """Return the reporting provider for ``context``."""
    if context.provider == "github":
        from traceimpact.ci.github import GitHubProvider

        return GitHubProvider(context, config)
    if context.provider == "gitlab":
        from traceimpact.ci.gitlab import GitLabProvider

        return GitLabProvider(context, config)
    if context.provider == "none":
        return NoopProvider()
    return LocalProvider()


__all__ = ["CiProvider", "LocalProvider", "NoopProvider", "PublishResult", "get_provider"]
