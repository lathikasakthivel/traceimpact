"""Markdown summaries for PR comments and GitHub check outputs."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from traceimpact.ci.context import PrContext
from traceimpact.config import Config
from traceimpact.legacy import CANONICAL_SUMMARY_MARKER
from traceimpact.models.impact import ImpactRecord, VerificationResult
from traceimpact.models.regression import ComparisonReport

SUMMARY_MARKER = CANONICAL_SUMMARY_MARKER


def _cell(value: Any, limit: int = 120) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _fmt_ms(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    if value >= 100:
        return f"{value:,.1f} ms"
    if value >= 1:
        return f"{value:.2f} ms"
    return f"{value * 1000:.0f} µs"


def _fmt_pct(value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.1f}%"


def _fmt_buffers(value: Optional[int]) -> str:
    if value is None:
        return "n/a"
    return f"{value:,}"


def _verdict_badge(failing: bool, fail_on: str) -> str:
    if failing:
        return f"❌ **Gate failed** (`fail_on: {fail_on}`)"
    return f"✅ **Gate passed** (`fail_on: {fail_on}`)"


def _comparison_lines(comparison: ComparisonReport) -> list[str]:
    lines: list[str] = []
    findings = comparison.findings
    regressions = [f for f in findings if f.classification in {"regression", "error"}]
    regressions.sort(key=lambda f: (f.severity != "critical", -(f.score or 0)))
    if regressions:
        lines.append("### Regressions")
        lines.append("")
        lines.append("| Query | Severity | p95 before | p95 after | Δ latency | Δ buffers | Score | Root cause |")
        lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |")
        for f in regressions[:20]:
            root = f.diagnosis.root_cause if f.diagnosis else "unknown"
            lines.append(
                "| "
                + " | ".join(
                    [
                        _cell(f.query_name or f.query_id, 60),
                        _cell(f.severity, 20),
                        _fmt_ms(f.latency_before_ms),
                        _fmt_ms(f.latency_after_ms),
                        _fmt_pct(f.latency_change_pct),
                        _fmt_pct(f.buffer_read_change_pct),
                        f"{f.score:.0f}",
                        _cell(root, 40),
                    ]
                )
                + " |"
            )
        lines.append("")
        # Explain the top regressions with evidence (first three).
        for f in regressions[:3]:
            label = f.query_name or f.query_id
            detail_parts: list[str] = []
            if f.diagnosis and f.diagnosis.summary:
                detail_parts.append(f.diagnosis.summary)
            elif f.reasons:
                detail_parts.append("; ".join(f.reasons[:3]))
            if f.diagnosis and f.diagnosis.evidence:
                detail_parts.append("Evidence: " + "; ".join(f.diagnosis.evidence[:3]))
            if f.plan_changed:
                detail_parts.append("Plan structure changed.")
            if f.error:
                detail_parts.append(f"Error: {f.error}")
            if detail_parts:
                lines.append(f"- **{_cell(label, 80)}** — " + " ".join(detail_parts))
        if len(regressions) > 3:
            lines.append(f"- … and {len(regressions) - 3} more regression(s) in the full report.")
        lines.append("")
    improvements = [f for f in findings if f.classification == "improvement"]
    if improvements:
        names = ", ".join(_cell(f.query_name or f.query_id, 40) for f in improvements[:8])
        lines.append(f"**Improvements:** {len(improvements)} ({names}{', …' if len(improvements) > 8 else ''})")
        lines.append("")
    if not regressions and not improvements:
        lines.append("No performance regressions or improvements were detected in the compared queries.")
        lines.append("")
    return lines


def _impact_lines(impact: Optional[ImpactRecord], *, limit_changes: int = 8, limit_queries: int = 10) -> list[str]:
    if impact is None:
        return []
    lines: list[str] = ["### Change impact", ""]
    lines.append(_cell(impact.summary, 400))
    lines.append("")
    if impact.changes:
        lines.append("| Schema change | Table / index | Columns | Risk | Source |")
        lines.append("| --- | --- | --- | --- | --- |")
        for change in impact.changes[:limit_changes]:
            target = change.index or change.table or ""
            if change.index and change.table:
                target = f"{change.table}.{change.index}"
            source = f"{change.file}:{change.line}" if change.file and change.line else (change.file or "")
            lines.append(
                "| "
                + " | ".join(
                    [
                        _cell(change.operation, 40),
                        _cell(target, 60),
                        _cell(", ".join(change.columns), 60),
                        _cell(change.risk, 12),
                        _cell(source, 80),
                    ]
                )
                + " |"
            )
        if len(impact.changes) > limit_changes:
            lines.append(f"| … {len(impact.changes) - limit_changes} more change(s) | | | | |")
        lines.append("")
    if impact.affected_queries:
        lines.append("| Affected query | Priority | Re-benchmark | Why | Source |")
        lines.append("| --- | --- | --- | --- | --- |")
        for q in impact.top_queries(limit_queries):
            refs = q.source_references
            ref_text = ""
            if refs:
                first = refs[0]
                ref_text = f"{first.file}:{first.line}" if first.line else first.file
                if len(refs) > 1:
                    ref_text += f" (+{len(refs) - 1})"
            lines.append(
                "| "
                + " | ".join(
                    [
                        _cell(q.query_name or q.query_id, 60),
                        _cell(q.priority, 12),
                        "yes" if q.requires_rebenchmark else "no",
                        _cell("; ".join(q.reasons[:2]), 160),
                        _cell(ref_text, 60),
                    ]
                )
                + " |"
            )
        if len(impact.affected_queries) > limit_queries:
            lines.append(f"| … {len(impact.affected_queries) - limit_queries} more affected query(ies) | | | | |")
        lines.append("")
    if impact.fix_candidates:
        lines.append("**Candidate fixes to verify** (`traceimpact verify --candidate <id>`):")
        lines.append("")
        for candidate in impact.fix_candidates[:6]:
            targets = f" → {', '.join(candidate.target_queries[:4])}" if candidate.target_queries else ""
            status = f" [{candidate.status}]" if candidate.status and candidate.status != "proposed" else ""
            lines.append(f"- `{candidate.id}` — {_cell(candidate.title, 100)}{targets}{status}")
        if len(impact.fix_candidates) > 6:
            lines.append(f"- … and {len(impact.fix_candidates) - 6} more candidate(s).")
        lines.append("")
    return lines


def _selection_lines(selection: Any) -> list[str]:
    if selection is None:
        return []
    lines: list[str] = []
    if getattr(selection, "mode", None) == "changed":
        lines.append(
            f"**Changed-query selection:** benchmarking {len(selection.affected_query_ids)} of "
            f"{len(selection.all_query_ids)} configured query(ies) affected by the change."
        )
    elif getattr(selection, "mode", None) == "none":
        lines.append(
            f"**Changed-query selection:** {len(selection.changed_files)} changed file(s) detected, "
            "but none affect the configured queries. No benchmark was required."
        )
    else:
        lines.append(
            f"**Changed-query selection:** benchmarking all {len(selection.all_query_ids)} configured query(ies) "
            "(no changed-file filter applied)."
        )
    if getattr(selection, "migration_files", None):
        lines.append(
            "- Changed migration(s): " + ", ".join(f"`{_cell(p, 80)}`" for p in selection.migration_files[:8])
        )
    if getattr(selection, "sql_files", None):
        lines.append("- Changed SQL file(s): " + ", ".join(f"`{_cell(p, 80)}`" for p in selection.sql_files[:8]))
    if getattr(selection, "query_files", None):
        lines.append("- Changed query file(s): " + ", ".join(f"`{_cell(p, 80)}`" for p in selection.query_files[:8]))
    for note in getattr(selection, "notes", []) or []:
        lines.append(f"- {_cell(note, 200)}")
    lines.append("")
    return lines


def build_pr_summary(
    *,
    config: Config,
    context: Optional[PrContext] = None,
    selection: Any = None,
    pairs: list[tuple[Any, ComparisonReport]] | None = None,
    impact: Optional[ImpactRecord] = None,
    fail_on: str = "warning",
    failing: bool = False,
    report_paths: Optional[list[str]] = None,
    verification: Optional[VerificationResult] = None,
    extra_notes: Optional[list[str]] = None,
) -> str:
    """Render a self-contained Markdown PR summary (with update marker)."""
    pairs = pairs or []
    lines: list[str] = [SUMMARY_MARKER, "## TraceImpact performance check", ""]
    lines.append(_verdict_badge(failing, fail_on))
    lines.append("")
    meta: list[str] = []
    if context is not None:
        if context.pr_number:
            meta.append(
                f"MR !{context.pr_number}" if context.provider == "gitlab" else f"PR #{context.pr_number}"
            )
        if context.base_ref:
            meta.append(f"base `{context.base_ref}`")
        if context.head_sha:
            meta.append(f"commit `{context.head_sha[:10]}`")
    if pairs:
        baseline = pairs[0][1].baseline_label or config.ci.baseline
        meta.append(f"baseline `{baseline}`")
        meta.append(f"{len(pairs)} dataset size(s)")
    if meta:
        lines.append(" · ".join(meta))
        lines.append("")

    if impact is not None:
        counts = impact.counts or {}
        lines.append(
            f"**Impact summary:** {counts.get('changes', len(impact.changes))} schema change(s), "
            f"{counts.get('affected_queries', len(impact.affected_queries))} affected query(ies) "
            f"({counts.get('critical', 0)} critical, {counts.get('high', 0)} high), "
            f"{counts.get('fix_candidates', len(impact.fix_candidates))} fix candidate(s)."
        )
        lines.append("")
    lines.extend(_selection_lines(selection))

    if pairs:
        for index, (run, comparison) in enumerate(pairs):
            if len(pairs) > 1:
                label = f"dataset size {run.dataset_size}" if run.dataset_size is not None else f"run {index + 1}"
                lines.append(f"### Dataset: {label}")
                lines.append("")
            lines.extend(_comparison_lines(comparison))
    elif selection is not None and getattr(selection, "mode", None) == "none":
        lines.append("No queries were benchmarked because the change set does not affect any configured query.")
        lines.append("")

    lines.extend(_impact_lines(impact))

    if verification is not None:
        lines.append("### Fix verification")
        lines.append("")
        lines.append(f"**{_cell(verification.fix_title, 120)}** — verdict: **{verification.verdict}**")
        lines.append("")
        lines.append(_cell(verification.summary, 300))
        lines.append("")
        for tradeoff in verification.tradeoffs[:8]:
            lines.append(f"- {_cell(tradeoff, 200)}")
        if verification.tradeoffs:
            lines.append("")

    if report_paths:
        lines.append("**Reports:** " + ", ".join(f"`{Path(p).name}`" for p in report_paths))
        lines.append("")
    for note in extra_notes or []:
        lines.append(f"> {_cell(note, 300)}")
    if extra_notes:
        lines.append("")
    lines.append(
        "<sub>Generated by TraceImpact from real query measurements"
        + (f" in isolated `{config.isolation.mode}` mode" if (config.isolation.mode or "none") != "none" else "")
        + ". No telemetry was sent.</sub>"
    )
    lines.append("")
    return "\n".join(lines)


def check_title(pairs: list[tuple[Any, ComparisonReport]] | None, failing: bool, fail_on: str) -> str:
    pairs = pairs or []
    regressions = sum(
        1 for _run, comp in pairs for f in comp.findings if f.classification in {"regression", "error"}
    )
    if failing:
        return f"TraceImpact: {regressions} regression(s) exceed fail_on={fail_on}"
    if regressions:
        return f"TraceImpact: {regressions} regression(s) below fail_on={fail_on} threshold"
    return "TraceImpact: no regressions detected"


def check_conclusion(failing: bool) -> str:
    """GitHub Checks API conclusion value."""
    return "failure" if failing else "success"


__all__ = [
    "SUMMARY_MARKER",
    "build_pr_summary",
    "check_conclusion",
    "check_title",
]
