"""Changed-query selection for PR checks.

Combines schema/migration impact, changed SQL files and changed application
code into a minimal set of queries to benchmark. If no changes are detected
(e.g. a local run on a clean checkout) the selection falls back to all
configured queries; if changes exist but none can affect a query, nothing is
benchmarked.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from traceimpact.config import Config
from traceimpact.git_utils import changed_files as working_tree_changed_files
from traceimpact.git_utils import changed_files_from_ref, is_git_repo, merge_base, ref_exists
from traceimpact.impact.analyzer import _norm_path, analyze_impact
from traceimpact.models.impact import ImpactRecord
from traceimpact.models.query import Query


@dataclass
class ChangeSelection:
    changed_files: list[str] = field(default_factory=list)
    migration_files: list[str] = field(default_factory=list)
    query_files: list[str] = field(default_factory=list)
    sql_files: list[str] = field(default_factory=list)
    affected_query_ids: list[str] = field(default_factory=list)
    all_query_ids: list[str] = field(default_factory=list)
    mode: str = "all"  # changed | all | none
    reasons: dict[str, list[str]] = field(default_factory=dict)
    impact: Optional[ImpactRecord] = None
    notes: list[str] = field(default_factory=list)

    def selected_queries(self, queries: list[Query]) -> list[Query]:
        if self.mode == "all":
            return list(queries)
        if self.mode == "none":
            return []
        wanted = set(self.affected_query_ids)
        return [q for q in queries if q.id in wanted]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "changed_files": self.changed_files,
            "migration_files": self.migration_files,
            "query_files": self.query_files,
            "sql_files": self.sql_files,
            "affected_query_ids": self.affected_query_ids,
            "all_query_ids": self.all_query_ids,
            "reasons": self.reasons,
            "notes": self.notes,
            "impact_id": self.impact.id if self.impact else None,
        }


def resolve_base_ref(root: str | Path, base_ref: Optional[str]) -> Optional[str]:
    """Return a local git ref for ``base_ref`` (trying ``origin/<base>`` too)."""
    if not base_ref or not is_git_repo(root):
        return None
    for candidate in (base_ref, f"origin/{base_ref}"):
        if ref_exists(candidate, cwd=root):
            return candidate
    return None


def detect_changed_files(config: Config, base_ref: Optional[str] = None) -> list[str]:
    """Return changed files relative to ``base_ref`` (or HEAD + working tree).

    When ``base_ref`` resolves to a local ref the merge-base with ``HEAD`` is
    used, so only commits on the current branch plus uncommitted/untracked
    files are reported. On GitHub PR merge checkouts the merge-base equals the
    base tip, giving the same result as ``git diff base``.
    """
    root = Path(config.project_root or Path.cwd())
    if not is_git_repo(root):
        return []
    if base_ref:
        resolved = resolve_base_ref(root, base_ref)
        if resolved:
            anchor = merge_base(resolved, "HEAD", cwd=root) or resolved
            return changed_files_from_ref(anchor, cwd=root)
        return []
    return working_tree_changed_files(cwd=root)


def select_changed_queries(
    config: Config,
    queries: list[Query],
    *,
    changed_files: Optional[list[str]] = None,
    base_ref: Optional[str] = None,
    changed_queries_only: bool = True,
    include_code: bool = True,
    store: Any = None,
) -> ChangeSelection:
    """Determine which queries a change set can affect."""
    root = Path(config.project_root or Path.cwd())
    effective_base = resolve_base_ref(root, base_ref) if base_ref else None
    if base_ref and effective_base is None:
        selection = ChangeSelection(changed_files=[], all_query_ids=[q.id for q in queries])
        selection.mode = "all"
        selection.notes.append(
            f"Base ref '{base_ref}' was not found locally; benchmarking the full workload. "
            "Fetch the base branch (e.g. actions/checkout with fetch-depth: 0) to enable changed-query selection."
        )
        return selection
    raw_changed = list(changed_files) if changed_files is not None else detect_changed_files(config, effective_base)
    normalized_changed = sorted({_norm_path(path, root) for path in raw_changed})
    selection = ChangeSelection(
        changed_files=normalized_changed,
        all_query_ids=[q.id for q in queries],
    )

    if not changed_queries_only:
        selection.mode = "all"
        selection.notes.append("changed_queries_only is disabled; benchmarking the full workload.")
        return selection
    if not normalized_changed:
        selection.mode = "all"
        selection.notes.append("No changed files detected; benchmarking the full workload.")
        return selection

    impact = analyze_impact(
        config,
        queries,
        changed_files=normalized_changed,
        base_ref=effective_base,
        include_code=include_code,
        include_latest=False,
        store=store,
    )
    selection.impact = impact
    selection.migration_files = list(impact.migration_files)
    selection.sql_files = list(impact.metadata.get("changed_sql_files") or [])
    query_sources = {_norm_path(q.source_file, root) for q in queries if q.source_file}
    selection.query_files = sorted(rel for rel in normalized_changed if rel in query_sources)

    selection.affected_query_ids = [q.query_id for q in impact.affected_queries]
    selection.reasons = {q.query_id: list(q.reasons) for q in impact.affected_queries}
    if selection.affected_query_ids:
        selection.mode = "changed"
    else:
        selection.mode = "none"
        selection.notes.append(
            f"{len(normalized_changed)} changed file(s) detected, but none affect the configured queries."
        )
    return selection


__all__ = ["ChangeSelection", "detect_changed_files", "resolve_base_ref", "select_changed_queries"]
