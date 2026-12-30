"""Tests for PR context detection, summaries and the GitHub reporting provider."""

from __future__ import annotations

import json

from traceimpact.ci import (
    SUMMARY_MARKER,
    build_pr_summary,
    check_conclusion,
    check_title,
    detect_pr_context,
    get_provider,
)
from traceimpact.ci.context import PrContext
from traceimpact.ci.github import GitHubProvider
from traceimpact.ci.provider import LocalProvider, NoopProvider
from traceimpact.config import Config
from traceimpact.impact.selection import ChangeSelection
from traceimpact.models.impact import (
    FixCandidate,
    ImpactChange,
    ImpactRecord,
    QueryImpact,
    SourceReference,
    VerificationResult,
)
from traceimpact.models.regression import ComparisonReport, Diagnosis, RegressionFinding


def _config(tmp_path, **ci) -> Config:
    config = Config(project="demo", ci=ci)
    config.project_root = str(tmp_path)
    return config


# ---------------------------------------------------------------------------
# Context detection
# ---------------------------------------------------------------------------


def test_detect_local_context_without_ci_environment(tmp_path, monkeypatch):
    for name in (
        "GITHUB_ACTIONS",
        "GITHUB_REPOSITORY",
        "GITHUB_EVENT_NAME",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "TRACEIMPACT_PR_NUMBER",
        "TRACEIMPACT_BASE_REF",
        "TRACEIMPACT_REPOSITORY",
        "TRACEIMPACT_GITHUB_TOKEN",
        "GITHUB_SHA",
    ):
        monkeypatch.delenv(name, raising=False)
    context = detect_pr_context(_config(tmp_path), env={}, cwd=tmp_path)
    assert context.provider == "local"
    assert context.is_pull_request is False
    assert context.pr_number is None
    assert context.token is None


def test_detect_github_pull_request_context(tmp_path):
    event = {
        "number": 42,
        "pull_request": {
            "base": {"ref": "main", "sha": "base123"},
            "head": {"ref": "feature/perf", "sha": "head456"},
        },
    }
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event), encoding="utf-8")
    env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(event_path),
        "GITHUB_REF": "refs/pull/42/merge",
        "GITHUB_SHA": "merge789",
        "GITHUB_ACTOR": "octocat",
        "GITHUB_RUN_ID": "1234",
        "GITHUB_TOKEN": "ghs_secret",
        "GITHUB_API_URL": "https://github.example/api/v3",
        "GITHUB_SERVER_URL": "https://github.example",
    }
    context = detect_pr_context(_config(tmp_path), env=env, cwd=tmp_path)
    assert context.provider == "github"
    assert context.event_name == "pull_request"
    assert context.pr_number == 42
    assert context.is_pull_request is True
    assert context.base_ref == "main"
    assert context.head_ref == "feature/perf"
    # The event payload head SHA wins over GITHUB_SHA (which is the merge commit).
    assert context.head_sha == "head456"
    assert context.base_sha == "base123"
    assert context.owner == "acme"
    assert context.repo == "shop"
    assert context.token == "ghs_secret"
    assert context.actor == "octocat"
    assert context.run_id == "1234"
    assert context.api_url == "https://github.example/api/v3"
    assert context.server_url == "https://github.example"
    serialized = context.to_dict()
    assert serialized["pr_number"] == 42
    assert "token" not in serialized
    assert "ghs_secret" not in json.dumps(serialized)


def test_detect_github_push_context_uses_ref_and_sha(tmp_path):
    env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REF_NAME": "main",
        "GITHUB_SHA": "abc123",
        "GITHUB_TOKEN": "tok",
    }
    context = detect_pr_context(_config(tmp_path), env=env, cwd=tmp_path)
    assert context.provider == "github"
    assert context.is_pull_request is False
    assert context.pr_number is None
    assert context.head_sha == "abc123"


def test_detect_context_without_token_falls_back_to_local(tmp_path):
    env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REF": "refs/pull/9/merge",
        "GITHUB_SHA": "sha",
    }
    context = detect_pr_context(_config(tmp_path), env=env, cwd=tmp_path)
    assert context.is_pull_request is True
    assert context.pr_number == 9
    assert context.provider == "local"
    assert any("GITHUB_TOKEN" in note for note in context.notes)


def test_detect_context_provider_config_overrides(tmp_path):
    env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_TOKEN": "tok",
        "GITHUB_SHA": "sha",
    }
    none_ctx = detect_pr_context(_config(tmp_path, provider="none"), env=env, cwd=tmp_path)
    assert none_ctx.provider == "none"
    local_ctx = detect_pr_context(_config(tmp_path, provider="local"), env=env, cwd=tmp_path)
    assert local_ctx.provider == "local"
    forced_gh = detect_pr_context(_config(tmp_path, provider="github"), env={}, cwd=tmp_path)
    assert forced_gh.provider == "github"
    assert any("no token" in note.lower() for note in forced_gh.notes)


def test_detect_context_simulated_pr_overrides(tmp_path):
    env = {
        "TRACEIMPACT_PR_NUMBER": "7",
        "TRACEIMPACT_BASE_REF": "main",
        "TRACEIMPACT_HEAD_REF": "fix/index",
        "TRACEIMPACT_REPOSITORY": "acme/shop",
        "TRACEIMPACT_GITHUB_TOKEN": "local-token",
    }
    context = detect_pr_context(_config(tmp_path), env=env, cwd=tmp_path)
    assert context.pr_number == 7
    assert context.is_pull_request is True
    assert context.base_ref == "main"
    assert context.head_ref == "fix/index"
    assert context.repository == "acme/shop"
    assert context.token == "local-token"
    assert context.provider == "github"

    # Invalid numbers are ignored rather than raising.
    bad = detect_pr_context(_config(tmp_path), env={"TRACEIMPACT_PR_NUMBER": "abc"}, cwd=tmp_path)
    assert bad.pr_number is None


def test_detect_context_ignores_unreadable_event_file(tmp_path):
    env = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_REPOSITORY": "acme/shop",
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_EVENT_PATH": str(tmp_path / "missing.json"),
        "GITHUB_REF": "refs/pull/5/merge",
        "GITHUB_SHA": "sha",
        "GITHUB_TOKEN": "tok",
    }
    context = detect_pr_context(_config(tmp_path), env=env, cwd=tmp_path)
    assert context.pr_number == 5
    assert context.is_pull_request is True


# ---------------------------------------------------------------------------
# Summary rendering
# ---------------------------------------------------------------------------


def _sample_impact() -> ImpactRecord:
    return ImpactRecord(
        id="impact123",
        project="demo",
        summary="2 schema change(s) affect 1 of 3 query(ies); 1 require re-benchmarking.",
        changes=[
            ImpactChange(
                operation="index_dropped",
                table="orders",
                index="idx_orders_status_created_at",
                columns=["status", "created_at"],
                file="migrations/002.sql",
                line=3,
                risk="critical",
            )
        ],
        affected_queries=[
            QueryImpact(
                query_id="orders_by_status#1",
                query_name="orders_by_status",
                priority="critical",
                priority_score=92.0,
                requires_rebenchmark=True,
                reasons=["Index idx_orders_status_created_at on orders was dropped."],
                source_references=[SourceReference(file="queries.sql", line=12)],
            )
        ],
        fix_candidates=[
            FixCandidate(
                id="impact123-restore_index_abc",
                kind="restore_index",
                title="Restore idx_orders_status_created_at on orders",
                target_queries=["orders_by_status#1"],
                status="proposed",
            )
        ],
        counts={"changes": 2, "affected_queries": 1, "critical": 1, "high": 0, "fix_candidates": 1},
    )


def _sample_comparison() -> ComparisonReport:
    return ComparisonReport(
        id="cmp-1",
        baseline_label="main",
        verdict="fail",
        findings=[
            RegressionFinding(
                query_id="orders_by_status#1",
                query_name="orders_by_status",
                classification="regression",
                severity="critical",
                score=92.0,
                latency_before_ms=1.2,
                latency_after_ms=9.5,
                latency_change_pct=691.7,
                buffer_read_change_pct=150.0,
                plan_changed=True,
                diagnosis=Diagnosis(
                    summary="Seq Scan replaced Index Scan on orders.",
                    root_cause="scan_strategy_change",
                    evidence=["Node seq_scan on orders read 1200 buffers (was 40)."],
                ),
                reasons=["Latency increased 691.7%"],
            ),
            RegressionFinding(
                query_id="product_search",
                query_name="product_search",
                classification="improvement",
                severity="info",
                score=0.0,
                latency_before_ms=5.0,
                latency_after_ms=3.0,
                latency_change_pct=-40.0,
            ),
        ],
        counts={"regressions": 1, "critical": 1},
    )


def test_build_pr_summary_full(tmp_path):
    config = _config(tmp_path, baseline="main", changed_queries_only=True)
    context = PrContext(
        provider="github",
        repository="acme/shop",
        pr_number=42,
        base_ref="main",
        head_sha="abcdef1234567890",
    )
    selection = ChangeSelection(
        changed_files=["migrations/002.sql", "queries.sql"],
        migration_files=["migrations/002.sql"],
        query_files=["queries.sql"],
        affected_query_ids=["orders_by_status#1"],
        all_query_ids=["orders_by_status#1", "product_search", "top_products"],
        mode="changed",
    )
    verification = VerificationResult(
        fix_title="Restore index",
        verdict="partially_resolved",
        summary="Resolved 1 of 2 regressions; 1 remains.",
        tradeoffs=["Write cost increased 4.0%."],
    )
    summary = build_pr_summary(
        config=config,
        context=context,
        selection=selection,
        pairs=[(object(), _sample_comparison())],
        impact=_sample_impact(),
        fail_on="warning",
        failing=True,
        report_paths=[str(tmp_path / "reports" / "traceimpact-report.html")],
        verification=verification,
        extra_notes=["Note from context"],
    )

    assert summary.startswith(SUMMARY_MARKER)
    assert "## TraceImpact performance check" in summary
    assert "Gate failed" in summary and "fail_on: warning" in summary
    assert "PR #42" in summary and "base `main`" in summary and "commit `abcdef1234`" in summary
    assert "baseline `main`" in summary
    assert "**Changed-query selection:** benchmarking 1 of 3" in summary
    assert "migrations/002.sql" in summary
    assert "### Regressions" in summary
    assert "| orders_by_status | critical | 1.20 ms | 9.50 ms | +691.7% | +150.0% | 92 | scan_strategy_change |" in summary
    assert "Seq Scan replaced Index Scan" in summary
    assert "Node seq_scan on orders" in summary
    assert "**Improvements:** 1 (product_search)" in summary
    assert "### Change impact" in summary
    assert "idx_orders_status_created_at" in summary
    assert "queries.sql:12" in summary
    assert "impact123-restore_index_abc" in summary
    assert "### Fix verification" in summary
    assert "partially_resolved" in summary
    assert "Write cost increased 4.0%." in summary
    assert "traceimpact-report.html" in summary
    assert "> Note from context" in summary
    assert "No telemetry was sent." in summary
    assert "isolated `scratch` mode" in summary


def test_build_pr_summary_none_selection_and_no_pairs(tmp_path):
    config = _config(tmp_path)
    selection = ChangeSelection(
        changed_files=["README.md"],
        all_query_ids=["q1"],
        mode="none",
        notes=["1 changed file(s) detected, but none affect the configured queries."],
    )
    summary = build_pr_summary(
        config=config,
        selection=selection,
        pairs=[],
        impact=None,
        fail_on="critical",
        failing=False,
    )
    assert "Gate passed" in summary
    assert "benchmarking all 1 configured query(ies)" not in summary
    assert "none affect the configured queries" in summary
    assert "No queries were benchmarked" in summary
    assert "No performance regressions" not in summary


def test_build_pr_summary_multiple_datasets_and_no_regressions(tmp_path):
    config = _config(tmp_path)
    comparison = ComparisonReport(
        baseline_label="main",
        verdict="pass",
        findings=[RegressionFinding(query_id="q1", query_name="q1", classification="unchanged")],
    )
    run1 = type("Run", (), {"dataset_size": 1000})()
    run2 = type("Run", (), {"dataset_size": 10000})()
    summary = build_pr_summary(
        config=config,
        pairs=[(run1, comparison), (run2, comparison)],
        fail_on="warning",
        failing=False,
    )
    assert "2 dataset size(s)" in summary
    assert "### Dataset: dataset size 1000" in summary
    assert "### Dataset: dataset size 10000" in summary
    assert "No performance regressions or improvements were detected" in summary
    assert "Gate passed" in summary


def test_build_pr_summary_truncates_long_tables(tmp_path):
    config = _config(tmp_path)
    impact = ImpactRecord(
        changes=[
            ImpactChange(operation="index_dropped", table=f"t{i}", index=f"idx{i}", risk="critical")
            for i in range(12)
        ],
        affected_queries=[
            QueryImpact(query_id=f"q{i}", priority="high", reasons=["r"], requires_rebenchmark=True)
            for i in range(15)
        ],
        fix_candidates=[FixCandidate(id=f"c{i}", title=f"candidate {i}") for i in range(9)],
    )
    summary = build_pr_summary(config=config, impact=impact, pairs=[], fail_on="warning", failing=False)
    assert "… 4 more change(s)" in summary
    assert "… 5 more affected query(ies)" in summary
    assert "… and 3 more candidate(s)." in summary


def test_check_title_and_conclusion():
    failing_pairs = [(object(), _sample_comparison())]
    assert check_conclusion(True) == "failure"
    assert check_conclusion(False) == "success"
    assert check_title(failing_pairs, True, "warning") == "TraceImpact: 1 regression(s) exceed fail_on=warning"
    assert check_title(failing_pairs, False, "critical") == "TraceImpact: 1 regression(s) below fail_on=critical threshold"
    assert check_title([], False, "warning") == "TraceImpact: no regressions detected"
    assert check_title(None, False, "warning") == "TraceImpact: no regressions detected"


# ---------------------------------------------------------------------------
# GitHub provider (stubbed HTTP transport)
# ---------------------------------------------------------------------------


def _github_context(**overrides) -> PrContext:
    data = dict(
        provider="github",
        repository="acme/shop",
        pr_number=42,
        is_pull_request=True,
        token="test-token",
        head_sha="deadbeef",
        api_url="https://api.github.com",
    )
    data.update(overrides)
    return PrContext(**data)


class _Recorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, payload):
        self.calls.append({"method": method, "url": url, "headers": headers, "payload": payload})
        if not self.responses:
            return 500, {"message": "unexpected request"}
        return self.responses.pop(0)


def test_github_provider_creates_check_run(tmp_path):
    recorder = _Recorder(
        [
            (200, {"check_runs": []}),
            (201, {"id": 99, "html_url": "https://github.com/acme/shop/runs/99"}),
        ]
    )
    provider = GitHubProvider(_github_context(), _config(tmp_path), request=recorder)
    result = provider.publish_check(
        name="TraceImpact",
        head_sha="deadbeef",
        conclusion="failure",
        title="1 regression",
        summary="summary text",
        text="full text",
        details_url="https://example.test/report",
        external_id="impact123",
    )
    assert result.ok is True
    assert result.kind == "check"
    assert result.id == "99"
    assert result.url == "https://github.com/acme/shop/runs/99"

    get_call, post_call = recorder.calls
    assert get_call["method"] == "GET"
    assert get_call["url"] == "https://api.github.com/repos/acme/shop/commits/deadbeef/check-runs?check_name=TraceImpact&per_page=50"
    assert get_call["headers"]["Authorization"] == "Bearer test-token"
    assert get_call["headers"]["X-GitHub-Api-Version"] == "2022-11-28"
    assert get_call["headers"]["Accept"] == "application/vnd.github+json"

    assert post_call["method"] == "POST"
    assert post_call["url"] == "https://api.github.com/repos/acme/shop/check-runs"
    payload = post_call["payload"]
    assert payload["name"] == "TraceImpact"
    assert payload["status"] == "completed"
    assert payload["conclusion"] == "failure"
    assert payload["head_sha"] == "deadbeef"
    assert payload["external_id"] == "impact123"
    assert payload["details_url"] == "https://example.test/report"
    assert payload["output"] == {"title": "1 regression", "summary": "summary text", "text": "full text"}


def test_github_provider_updates_existing_check_run(tmp_path):
    recorder = _Recorder(
        [
            (
                200,
                {
                    "check_runs": [
                        {"id": 5, "name": "Other", "external_id": "impact123"},
                        {"id": 77, "name": "TraceImpact", "external_id": "impact123"},
                    ]
                },
            ),
            (200, {"id": 77, "html_url": "https://github.com/acme/shop/runs/77"}),
        ]
    )
    provider = GitHubProvider(_github_context(), _config(tmp_path), request=recorder)
    result = provider.publish_check(
        name="TraceImpact",
        head_sha="deadbeef",
        conclusion="success",
        title="ok",
        summary="all good",
        external_id="impact123",
    )
    assert result.ok is True
    patch_call = recorder.calls[1]
    assert patch_call["method"] == "PATCH"
    assert patch_call["url"] == "https://api.github.com/repos/acme/shop/check-runs/77"
    assert "head_sha" not in patch_call["payload"]
    assert "text" not in patch_call["payload"]["output"]


def test_github_provider_skips_check_run_without_required_context(tmp_path):
    recorder = _Recorder([])
    provider = GitHubProvider(_github_context(token=None), _config(tmp_path), request=recorder)
    result = provider.publish_check(name="TraceImpact", head_sha="sha", conclusion="success", title="t", summary="s")
    assert result.skipped is True and result.ok is False
    assert "token" in result.detail.lower()

    provider = GitHubProvider(_github_context(repository=None), _config(tmp_path), request=recorder)
    result = provider.publish_check(name="TraceImpact", head_sha="sha", conclusion="success", title="t", summary="s")
    assert result.skipped is True
    assert "GITHUB_REPOSITORY" in result.detail

    provider = GitHubProvider(_github_context(), _config(tmp_path), request=recorder)
    result = provider.publish_check(name="TraceImpact", head_sha=None, conclusion="success", title="t", summary="s")
    assert result.skipped is True
    assert "SHA" in result.detail
    assert recorder.calls == []


def test_github_provider_reports_api_error(tmp_path):
    recorder = _Recorder([(200, {"check_runs": []}), (422, {"message": "Validation Failed"})])
    provider = GitHubProvider(_github_context(), _config(tmp_path), request=recorder)
    result = provider.publish_check(name="TraceImpact", head_sha="sha", conclusion="success", title="t", summary="s")
    assert result.ok is False and result.skipped is False
    assert result.detail == "HTTP 422: Validation Failed"

    network = _Recorder([(200, {"check_runs": []}), (0, {"message": "timed out"})])
    provider = GitHubProvider(_github_context(), _config(tmp_path), request=network)
    result = provider.publish_check(name="TraceImpact", head_sha="sha", conclusion="success", title="t", summary="s")
    assert result.ok is False
    assert "network error: timed out" in result.detail


def test_github_provider_redacts_token_from_errors_and_rate_limit_responses(tmp_path):
    token = "ghs_super-secret-token"
    context = _github_context(token=token)
    assert token not in json.dumps(context.to_dict())

    echoed = _Recorder(
        [
            (200, {"check_runs": []}),
            (429, {"message": f"rate limited for Bearer {token}", "documentation_url": f"https://x/{token}"}),
        ]
    )
    provider = GitHubProvider(context, _config(tmp_path), request=echoed)
    result = provider.publish_check(name="TraceImpact", head_sha="sha", conclusion="success", title="t", summary="s")
    assert result.ok is False and result.skipped is False
    assert "HTTP 429" in result.detail
    assert token not in result.detail
    assert "[REDACTED]" in result.detail

    def failing_transport(method, url, headers, payload):
        raise RuntimeError(f"proxy rejected Authorization: Bearer {token}")

    provider = GitHubProvider(context, _config(tmp_path), request=failing_transport)
    result = provider.publish_check(name="TraceImpact", head_sha="sha", conclusion="success", title="t", summary="s")
    assert result.ok is False
    assert token not in result.detail
    assert "network error" in result.detail


def test_github_provider_creates_and_updates_pr_comment(tmp_path):
    recorder = _Recorder(
        [
            (200, []),
            (201, {"id": 500, "html_url": "https://github.com/acme/shop/pull/42#issuecomment-500"}),
        ]
    )
    provider = GitHubProvider(_github_context(), _config(tmp_path), request=recorder)
    result = provider.publish_comment(pr_number=42, body="## Check\nAll good")
    assert result.ok is True
    assert result.kind == "comment"
    assert result.id == "500"
    assert "created" in result.detail
    post_call = recorder.calls[1]
    assert post_call["method"] == "POST"
    assert post_call["url"] == "https://api.github.com/repos/acme/shop/issues/42/comments"
    assert post_call["payload"]["body"].startswith(SUMMARY_MARKER)
    assert "## Check" in post_call["payload"]["body"]

    # Existing marker comment is updated in place (idempotent re-runs).
    recorder = _Recorder(
        [
            (
                200,
                [
                    {"id": 1, "body": "unrelated"},
                    {"id": 123, "body": f"old\n{SUMMARY_MARKER}\nold summary"},
                ],
            ),
            (200, {"id": 123, "html_url": "https://github.com/acme/shop/pull/42#issuecomment-123"}),
        ]
    )
    provider = GitHubProvider(_github_context(), _config(tmp_path), request=recorder)
    result = provider.publish_comment(pr_number=42, body=f"{SUMMARY_MARKER}\nnew summary")
    assert result.ok is True
    assert result.id == "123"
    assert "updated" in result.detail
    patch_call = recorder.calls[1]
    assert patch_call["method"] == "PATCH"
    assert patch_call["url"] == "https://api.github.com/repos/acme/shop/issues/comments/123"
    # Marker is not duplicated.
    assert patch_call["payload"]["body"].count(SUMMARY_MARKER) == 1


def test_github_provider_comment_pagination_and_skips(tmp_path):
    page1 = [{"id": i, "body": "chatter"} for i in range(100)]
    page2 = [{"id": 777, "body": f"found {SUMMARY_MARKER}"}]
    recorder = _Recorder(
        [
            (200, page1),
            (200, page2),
            (200, {"id": 777}),
        ]
    )
    provider = GitHubProvider(_github_context(), _config(tmp_path), request=recorder)
    result = provider.publish_comment(pr_number=42, body="updated")
    assert result.ok is True
    assert "page=1" in recorder.calls[0]["url"]
    assert "page=2" in recorder.calls[1]["url"]
    assert recorder.calls[2]["method"] == "PATCH"
    assert recorder.calls[2]["url"].endswith("/issues/comments/777")

    recorder = _Recorder([])
    provider = GitHubProvider(_github_context(token=None), _config(tmp_path), request=recorder)
    assert provider.publish_comment(pr_number=42, body="x").skipped is True
    provider = GitHubProvider(_github_context(), _config(tmp_path), request=recorder)
    result = provider.publish_comment(pr_number=None, body="x")
    assert result.skipped is True and "pull request" in result.detail.lower()
    assert recorder.calls == []


def test_github_provider_comment_error(tmp_path):
    recorder = _Recorder([(200, []), (403, {"message": "Resource not accessible"})])
    provider = GitHubProvider(_github_context(), _config(tmp_path), request=recorder)
    result = provider.publish_comment(pr_number=42, body="x")
    assert result.ok is False
    assert result.detail == "HTTP 403: Resource not accessible"


def test_local_and_noop_providers(tmp_path):
    config = _config(tmp_path)
    local = get_provider(PrContext(provider="local"), config)
    assert isinstance(local, LocalProvider)
    local_result = local.publish_check(name="x", head_sha=None, conclusion="success", title="t", summary="s")
    assert local_result.skipped is True and local_result.ok is True
    assert local.publish_comment(pr_number=1, body="x").skipped is True

    noop = get_provider(PrContext(provider="none"), config)
    assert isinstance(noop, NoopProvider)
    assert "publishing disabled" in noop.publish_check().detail

    github = get_provider(_github_context(), config)
    assert isinstance(github, GitHubProvider)
