"""CI/PR integration: provider-neutral context, reporting and summaries."""

from traceimpact.ci.context import PrContext, detect_pr_context
from traceimpact.ci.gitlab import GitLabProvider
from traceimpact.ci.provider import CiProvider, LocalProvider, NoopProvider, PublishResult, get_provider
from traceimpact.ci.summary import SUMMARY_MARKER, build_pr_summary, check_conclusion, check_title

__all__ = [
    "CiProvider",
    "GitLabProvider",
    "LocalProvider",
    "NoopProvider",
    "PrContext",
    "PublishResult",
    "SUMMARY_MARKER",
    "build_pr_summary",
    "check_conclusion",
    "check_title",
    "detect_pr_context",
    "get_provider",
]
