"""Tests for report models and renderers (Markdown, HTML, JSON, terminal)."""

from __future__ import annotations

import io
import json

import pytest
from rich.console import Console

from traceimpact.analysis.regression import compare_query
from traceimpact.analysis.statistics import latency_stats
from traceimpact.cli.helpers import build_report
from traceimpact.config import Config
from traceimpact.models.benchmark import BenchmarkRun, BufferStats, QueryMetrics
from traceimpact.models.diagnostics import DiagnosticFinding
from traceimpact.models.index import ExistingIndex, IndexRecommendation, IndexReport, RedundantIndex
from traceimpact.models.regression import ComparisonReport, RegressionFinding
from traceimpact.reporting.renderers import (
    render_html,
    render_markdown,
    render_terminal,
    to_json,
    write_report,
)


def metrics(qid, latencies, *, plan=None, buffers=None, error=None, name=None):
    return QueryMetrics(
        query_id=qid,
        query_name=name or qid,
        query_fingerprint=f"fp-{qid}",
        sql="SELECT 1",
        stats=latency_stats(latencies),
        latencies_ms=list(latencies),
        plan=plan,
        buffers=buffers,
        execution_time_ms=plan.execution_time_ms if plan else None,
        throughput_qps=123.4 if latencies and not error else None,
        error=error,
    )


@pytest.fixture
def sample_report(plan_factory):
    fast_plan = plan_factory("plan_index_scan.json")
    slow_plan = plan_factory("plan_regressed.json")

    before = metrics("order_history", [10.0, 10.1, 9.9, 10.2, 9.8, 10.05], plan=fast_plan, buffers=BufferStats(shared_hit=100))
    after = metrics(
        "order_history",
        [20.0, 20.2, 19.8, 20.1, 19.9, 20.05],
        plan=slow_plan,
        buffers=BufferStats(shared_hit=17, shared_read=604),
    )
    finding = compare_query(before, after)
    comparison = ComparisonReport(
        id="cmp1",
        created_at="2026-01-01T00:00:00+00:00",
        baseline_label="main",
        environment="ci",
        verdict="fail",
        summary="1 regression(s) detected; worst: order_history (score 95, critical). Verdict: FAIL.",
        findings=[
            finding,
            RegressionFinding(query_id="new_q", query_fingerprint="fp-new", query_name="new_q", classification="new", severity="info", reasons=["No baseline found for this query; it will be treated as new."]),
        ],
        counts={"total": 2, "regressions": 1, "critical": 1, "new": 1},
    )
    run = BenchmarkRun(
        id="run1",
        environment="ci",
        git_commit="abcdef1234567890",
        git_branch="feature/x",
        queries=[after, metrics("broken_query", [], error="relation \"missing\" does not exist")],
    )
    diagnostics = [
        DiagnosticFinding(
            code="seq_scan_large_table",
            severity="warning",
            category="plan",
            title="Sequential scan on a large table",
            message="Sequential scan on 'orders' processed 20,000 rows.",
            relation="orders",
            recommendation="Check whether a selective index on the filter/join columns is beneficial.",
        ),
        DiagnosticFinding(
            code="leading_wildcard_like",
            severity="info",
            category="sql",
            title="Leading-wildcard LIKE prevents B-tree index usage",
            message="Pattern starts with a wildcard.",
        ),
    ]
    index_report = IndexReport(
        recommendations=[
            IndexRecommendation(
                table="orders",
                columns=["customer_id", "created_at"],
                method="btree",
                reason="composite index matches equality filter + ordering",
                benefit="high",
                confidence=0.9,
                sql="CREATE INDEX idx_orders_customer_id_created_at ON orders (customer_id, created_at);",
                related_queries=["order_history"],
                estimated_read_improvement_pct=92.5,
                hypothetical_tested=True,
                write_overhead_pct=4.2,
            )
        ],
        redundant_indexes=[
            RedundantIndex(
                redundant="idx_orders_customer",
                covered_by="idx_orders_customer_created_at",
                table="orders",
                reason="Index 'idx_orders_customer' is a prefix of 'idx_orders_customer_created_at'.",
            )
        ],
        existing_indexes=[ExistingIndex(name="idx_orders_customer_created_at", table="orders", columns=["customer_id", "created_at"])],
        notes=["HypoPG is installed: candidate indexes were verified with hypothetical plans."],
    )
    return build_report(
        config=Config(project="report-test"),
        title="TraceImpact Report — ci",
        kind="gate",
        run=run,
        comparison=comparison,
        diagnostics=diagnostics,
        index_report=index_report,
    )


def test_summary_counts(sample_report):
    counts = sample_report.summary_counts()
    assert counts["queries"] == 2
    assert counts["diagnostics"] == 2
    assert counts["warning"] == 1
    assert counts["info"] == 1
    assert counts["critical"] == 0
    assert counts["regressions"] == 1
    assert counts["improvements"] == 0


def test_build_report_metadata(sample_report):
    assert sample_report.kind == "gate"
    assert sample_report.title == "TraceImpact Report — ci"
    assert sample_report.environment == "ci"
    assert sample_report.git_commit == "abcdef1234567890"
    assert sample_report.git_branch == "feature/x"
    assert sample_report.id
    assert sample_report.created_at.tzinfo is not None


def test_markdown_contains_all_sections(sample_report):
    md = render_markdown(sample_report)

    assert md.startswith("# TraceImpact Report — ci")
    assert "**Environment:** `ci`" in md
    assert "**Branch:** `feature/x`" in md
    assert "**Commit:** `abcdef1234`" in md
    assert "| Queries | Critical | Warnings | Info | Regressions | Improvements |" in md
    assert "| 2 | 0 | 1 | 1 | 1 | 0 |" in md

    assert "## Regression comparison — FAIL" in md
    assert "Baseline: `main`" in md
    assert "1 regression(s) detected" in md
    assert "| order_history | regression | critical |" in md
    assert "| new_q | new | info |" in md
    assert "Root cause: `scan_strategy_change`" in md
    assert "### " in md and "order_history — regression" in md
    assert "**Suggestions**" in md
    assert "**Reasons**" in md
    assert "**Plan changes**" in md
    assert "Scan on 'orders' changed from Index Scan to Seq Scan" in md
    # New findings do not get a detailed diagnosis section.
    assert "new_q — regression" not in md

    assert "## Query performance" in md
    assert "| order_history |" in md and "123.4 qps" in md
    assert "### Errors" in md
    assert "relation \"missing\" does not exist" in md

    assert "## Diagnostics" in md
    assert "`seq_scan_large_table`" in md
    assert "Sequential scan on a large table" in md

    assert "## Index recommendations" in md
    assert "CREATE INDEX idx_orders_customer_id_created_at ON orders (customer_id, created_at);" in md
    assert "+92.5%" in md and "+4.2%" in md
    assert "### Redundant indexes" in md
    assert "`idx_orders_customer`" in md and "`idx_orders_customer_created_at`" in md
    assert "> HypoPG is installed" in md
    assert "*Generated by TraceImpact" in md


def test_html_contains_all_sections_and_escapes_content(sample_report):
    html = render_html(sample_report)

    assert html.lstrip().startswith("<!DOCTYPE html>")
    assert '<html lang="en">' in html
    assert "<title>TraceImpact Report — ci</title>" in html
    assert "Regression comparison" in html
    assert "FAIL" in html
    assert "order_history" in html
    assert "Query performance" in html
    assert "Diagnostics" in html
    assert "Index recommendations" in html
    assert "Redundant indexes" in html
    assert "CREATE INDEX idx_orders_customer_id_created_at" in html
    assert "HypoPG" in html
    assert "relation &#34;missing&#34; does not exist" in html or "relation &quot;missing&quot; does not exist" in html
    assert "{{" not in html
    assert "{%" not in html


def test_json_is_valid_and_roundtrips(sample_report):
    payload = to_json(sample_report)
    data = json.loads(payload)
    assert data["title"] == sample_report.title
    assert data["comparison"]["verdict"] == "fail"
    assert data["comparison"]["findings"][0]["diagnosis"]["root_cause"] == "scan_strategy_change"
    assert data["run"]["queries"][0]["query_id"] == "order_history"
    assert data["diagnostics"][0]["code"] == "seq_scan_large_table"
    assert data["index_report"]["recommendations"][0]["hypothetical_tested"] is True

    from traceimpact.models.report import AnalysisReport

    restored = AnalysisReport.model_validate_json(payload)
    assert restored.comparison.verdict == "fail"
    assert restored.run.queries[1].error is not None


def test_write_report_formats(tmp_path, sample_report):
    md_path = write_report(sample_report, tmp_path / "out" / "report.md")
    assert md_path.is_file()
    assert md_path.read_text(encoding="utf-8").startswith("# TraceImpact Report")

    html_path = write_report(sample_report, tmp_path / "report.html")
    assert "<!DOCTYPE html>" in html_path.read_text(encoding="utf-8")

    json_path = write_report(sample_report, tmp_path / "report.json")
    assert json.loads(json_path.read_text(encoding="utf-8"))["title"] == sample_report.title

    txt_path = write_report(sample_report, tmp_path / "report.txt")
    assert txt_path.read_text(encoding="utf-8").startswith("# TraceImpact Report")

    # Explicit format overrides the extension.
    explicit = write_report(sample_report, tmp_path / "report.out", fmt="markdown")
    assert explicit.read_text(encoding="utf-8").startswith("# TraceImpact Report")

    with pytest.raises(ValueError, match="Unsupported report format"):
        write_report(sample_report, tmp_path / "report.pdf")


def test_terminal_renderer_outputs_key_information(sample_report):
    buffer = io.StringIO()
    console = Console(file=buffer, width=160, force_terminal=False, color_system=None, legacy_windows=False)
    render_terminal(sample_report, console=console)
    output = buffer.getvalue()

    assert "TraceImpact Report — ci" in output
    assert "environment: ci" in output
    assert "commit: abcdef12" in output
    assert "branch: feature/x" in output
    assert "2 queries" in output
    assert "2 diagnostics" in output
    assert "Verdict: FAIL" in output
    assert "baseline: main" in output
    assert "Regression comparison" in output
    assert "order_history" in output
    assert "scan_strategy_change" in output or "Root cause" in output
    assert "Query performance" in output
    assert "Diagnostics" in output
    assert "Index recommendations" in output
    assert "idx_orders_customer_id_created_at" in output
    assert "HypoPG" in output
    assert "error" in output  # failed query row


def test_terminal_renderer_handles_minimal_report():
    from traceimpact.models.report import AnalysisReport

    report = AnalysisReport(title="Empty report", environment="local")
    buffer = io.StringIO()
    console = Console(file=buffer, width=120, force_terminal=False, color_system=None, legacy_windows=False)
    render_terminal(report, console=console)
    output = buffer.getvalue()
    assert "Empty report" in output
    assert "0 queries" in output
    assert "0 diagnostics" in output
    assert "Verdict" not in output
