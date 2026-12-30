"""GitLab CI provider, GitLab context detection and shared HTTP transport."""

from __future__ import annotations

import json
from urllib import error as urlerror

from traceimpact.ci import SUMMARY_MARKER, get_provider
from traceimpact.ci.context import PrContext, detect_pr_context
from traceimpact.ci.gitlab import GitLabProvider
from traceimpact.ci.http import default_transport, error_detail
from traceimpact.ci.provider import LocalProvider
from traceimpact.config import Config


def _config(tmp_path, **ci) -> Config:
    config = Config(project="demo", ci=ci)
    config.project_root = str(tmp_path)
    return config


def test_gitlab_env_detected_as_merge_request_context(tmp_path):
    env = {
        "GITLAB_CI": "true",
        "CI_PROJECT_PATH": "acme/shop",
        "CI_PROJECT_ID": "77",
        "CI_MERGE_REQUEST_IID": "12",
        "CI_MERGE_REQUEST_TARGET_BRANCH_NAME": "main",
        "CI_MERGE_REQUEST_SOURCE_BRANCH_NAME": "feature/x",
        "CI_COMMIT_SHA": "abc123",
        "CI_API_V4_URL": "https://gitlab.example/api/v4",
        "CI_SERVER_URL": "https://gitlab.example",
        "GITLAB_TOKEN": "glpat-secret",
        "CI_PIPELINE_SOURCE": "merge_request_event",
        "CI_PIPELINE_ID": "9001",
        "GITLAB_USER_LOGIN": "alice",
        "CI_MERGE_REQUEST_DIFF_BASE_SHA": "base999",
    }
    context = detect_pr_context(_config(tmp_path), env=env, cwd=tmp_path)
    assert context.provider == "gitlab"
    assert context.event_name == "merge_request_event"
    assert context.repository == "acme/shop"
    assert context.project_id == "77"
    assert context.pr_number == 12
    assert context.is_pull_request is True
    assert context.base_ref == "main"
    assert context.head_ref == "feature/x"
    assert context.head_sha == "abc123"
    assert context.base_sha == "base999"
    assert context.token == "glpat-secret"
    assert context.run_id == "9001"
    assert context.actor == "alice"
    assert context.server_url == "https://gitlab.example"
    assert context.api_url == "https://gitlab.example/api/v4"
    serialized = json.dumps(context.to_dict())
    assert "glpat-secret" not in serialized
    assert context.to_dict()["project_id"] == "77"


def test_gitlab_context_token_sources_and_auto_fallback(tmp_path):
    base = {
        "GITLAB_CI": "true",
        "CI_PROJECT_PATH": "acme/shop",
        "CI_API_V4_URL": "https://gitlab.example/api/v4",
    }
    no_token = detect_pr_context(_config(tmp_path), env=base, cwd=tmp_path)
    assert no_token.provider == "local"
    assert no_token.head_sha is None
    assert any("TRACEIMPACT_GITLAB_TOKEN" in note for note in no_token.notes)

    traceimpact_token = detect_pr_context(
        _config(tmp_path),
        env={**base, "TRACEIMPACT_GITLAB_TOKEN": "pl-token", "GL_TOKEN": "gl-token"},
        cwd=tmp_path,
    )
    assert traceimpact_token.provider == "gitlab"
    assert traceimpact_token.token == "pl-token"

    gl_token = detect_pr_context(
        _config(tmp_path), env={**base, "GL_TOKEN": "gl-token"}, cwd=tmp_path
    )
    assert gl_token.token == "gl-token"

    # A non-MR pipeline remains non-PR context.
    branch_pipeline = detect_pr_context(
        _config(tmp_path),
        env={
            **base,
            "TRACEIMPACT_GITLAB_TOKEN": "tok",
            "CI_COMMIT_REF_NAME": "main",
            "CI_COMMIT_SHA": "abc",
        },
        cwd=tmp_path,
    )
    assert branch_pipeline.provider == "gitlab"
    assert branch_pipeline.is_pull_request is False
    assert branch_pipeline.pr_number is None
    assert branch_pipeline.head_ref == "main"

    # Invalid MR IID is ignored.
    invalid = detect_pr_context(
        _config(tmp_path),
        env={**base, "TRACEIMPACT_GITLAB_TOKEN": "tok", "CI_MERGE_REQUEST_IID": "not-a-number"},
        cwd=tmp_path,
    )
    assert invalid.pr_number is None
    assert invalid.is_pull_request is False


def test_gitlab_config_forces_provider_and_github_env_wins(tmp_path):
    forced = detect_pr_context(_config(tmp_path, provider="gitlab"), env={}, cwd=tmp_path)
    assert forced.provider == "gitlab"
    assert any("no token" in note.lower() for note in forced.notes)

    local = detect_pr_context(
        _config(tmp_path, provider="local"),
        env={"GITLAB_CI": "true", "TRACEIMPACT_GITLAB_TOKEN": "tok"},
        cwd=tmp_path,
    )
    assert local.provider == "local"

    # GitHub Actions environment takes precedence over stray GitLab-like vars.
    github = detect_pr_context(
        _config(tmp_path),
        env={
            "GITHUB_ACTIONS": "true",
            "GITHUB_REPOSITORY": "acme/shop",
            "GITHUB_TOKEN": "gh-token",
            "GITLAB_CI": "true",
            "CI_PROJECT_PATH": "acme/other",
        },
        cwd=tmp_path,
    )
    assert github.provider == "github"
    assert github.repository == "acme/shop"


def test_get_provider_returns_gitlab_provider(tmp_path):
    provider = get_provider(PrContext(provider="gitlab", token="t"), _config(tmp_path))
    assert isinstance(provider, GitLabProvider)
    local = get_provider(PrContext(provider="local"), _config(tmp_path))
    assert isinstance(local, LocalProvider)


# ---------------------------------------------------------------------------
# GitLabProvider transport tests
# ---------------------------------------------------------------------------


def _gitlab_context(**overrides) -> PrContext:
    data = dict(
        provider="gitlab",
        repository="acme/shop",
        project_id=None,
        token="glpat-token",
        head_sha="abc123",
        pr_number=12,
        api_url="https://gitlab.example/api/v4",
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


def test_gitlab_provider_publishes_commit_status(tmp_path):
    recorder = _Recorder([(201, {"id": 9, "target_url": "https://gitlab.example/pipelines/1"})])
    provider = GitLabProvider(_gitlab_context(), _config(tmp_path), request=recorder)
    result = provider.publish_check(
        name="TraceImpact",
        head_sha="abc123",
        conclusion="success",
        title="All checks passed",
        summary="summary",
        details_url="https://example.test/report",
    )
    assert result.ok is True
    assert result.kind == "check"
    assert result.id == "9"
    assert result.url == "https://gitlab.example/pipelines/1"
    assert "commit status" in result.detail
    assert "published" in result.detail

    call = recorder.calls[0]
    assert call["method"] == "POST"
    # Project path is URL-encoded and the SHA sits in /statuses/:sha.
    assert call["url"] == "https://gitlab.example/api/v4/projects/acme%2Fshop/statuses/abc123"
    assert call["headers"]["PRIVATE-TOKEN"] == "glpat-token"
    assert call["payload"] == {
        "state": "success",
        "name": "TraceImpact",
        "description": "All checks passed",
        "target_url": "https://example.test/report",
    }


def test_gitlab_provider_maps_non_success_state_and_long_description(tmp_path):
    recorder = _Recorder([(200, {"id": 10}), (200, {"id": 11})])
    provider = GitLabProvider(_gitlab_context(), _config(tmp_path), request=recorder)
    provider.publish_check(
        name="TraceImpact",
        head_sha="abc123",
        conclusion="failure",
        title="x" * 400,
        summary="summary",
    )
    payload = recorder.calls[0]["payload"]
    assert payload["state"] == "failed"
    assert len(payload["description"]) == 255
    assert payload["description"].endswith("...")

    warning = provider.publish_check(
        name="TraceImpact",
        head_sha="abc123",
        conclusion="warning",  # only "success" maps to success
        title="warn",
        summary="summary",
    )
    assert warning.ok is True
    assert recorder.calls[1]["payload"]["state"] == "failed"


def test_gitlab_provider_check_skips_and_errors(tmp_path):
    recorder = _Recorder([])
    provider = GitLabProvider(_gitlab_context(token=None), _config(tmp_path), request=recorder)
    result = provider.publish_check(name="n", head_sha="sha", conclusion="success", title="t", summary="s")
    assert result.skipped is True and result.ok is False
    assert "token" in result.detail.lower()

    provider = GitLabProvider(_gitlab_context(repository=None, project_id=None), _config(tmp_path), request=recorder)
    result = provider.publish_check(name="n", head_sha="sha", conclusion="success", title="t", summary="s")
    assert result.skipped is True
    assert "CI_PROJECT_ID" in result.detail

    provider = GitLabProvider(_gitlab_context(), _config(tmp_path), request=recorder)
    result = provider.publish_check(name="n", head_sha=None, conclusion="success", title="t", summary="s")
    assert result.skipped is True
    assert "SHA" in result.detail
    assert recorder.calls == []

    for response, expected in (
        ((400, {"message": {"error": "state is invalid"}}), "HTTP 400: state is invalid"),
        ((0, {"message": "connection refused"}), "network error: connection refused"),
        ((500, {}), "HTTP 500"),
    ):
        error_recorder = _Recorder([response])
        error_provider = GitLabProvider(_gitlab_context(), _config(tmp_path), request=error_recorder)
        result = error_provider.publish_check(
            name="n", head_sha="abc", conclusion="success", title="t", summary="s"
        )
        assert result.ok is False and result.skipped is False
        assert result.detail == expected


def test_gitlab_provider_redacts_token_from_errors_and_rate_limit_responses(tmp_path):
    token = "glpat-super-secret-token"
    context = _gitlab_context(token=token)
    assert token not in json.dumps(context.to_dict())

    echoed = _Recorder(
        [
            (429, {"message": f"rate limited for {token}", "error": f"token {token}"}),
        ]
    )
    provider = GitLabProvider(context, _config(tmp_path), request=echoed)
    result = provider.publish_check(name="n", head_sha="abc", conclusion="success", title="t", summary="s")
    assert result.ok is False and result.skipped is False
    assert "HTTP 429" in result.detail
    assert token not in result.detail
    assert "[REDACTED]" in result.detail

    def failing_transport(method, url, headers, payload):
        raise RuntimeError(f"proxy rejected PRIVATE-TOKEN {token}")

    provider = GitLabProvider(context, _config(tmp_path), request=failing_transport)
    result = provider.publish_comment(pr_number=12, body="x")
    assert result.ok is False
    assert token not in result.detail
    assert "network error" in result.detail


def test_gitlab_provider_uses_project_id_when_present(tmp_path):
    recorder = _Recorder([(201, {})])
    provider = GitLabProvider(_gitlab_context(project_id="77"), _config(tmp_path), request=recorder)
    provider.publish_check(name="n", head_sha="abc", conclusion="success", title="t", summary="s")
    assert "/projects/77/statuses/abc" in recorder.calls[0]["url"]


def test_gitlab_provider_creates_merge_request_note_with_marker(tmp_path):
    recorder = _Recorder(
        [
            (200, []),
            (201, {"id": 500, "html_url": "https://gitlab.example/acme/shop/-/merge_requests/12#note_500"}),
        ]
    )
    provider = GitLabProvider(_gitlab_context(), _config(tmp_path), request=recorder)
    result = provider.publish_comment(pr_number=12, body="## Summary\nAll good")
    assert result.ok is True
    assert result.kind == "comment"
    assert result.id == "500"
    assert result.url.endswith("#note_500")
    assert "created" in result.detail

    list_call, post_call = recorder.calls
    assert list_call["method"] == "GET"
    assert list_call["url"].startswith("https://gitlab.example/api/v4/projects/acme%2Fshop/merge_requests/12/notes?")
    assert "per_page=100" in list_call["url"]
    assert list_call["headers"]["PRIVATE-TOKEN"] == "glpat-token"
    assert post_call["method"] == "POST"
    assert post_call["url"] == "https://gitlab.example/api/v4/projects/acme%2Fshop/merge_requests/12/notes"
    assert post_call["payload"]["body"] == f"{SUMMARY_MARKER}\n## Summary\nAll good"


def test_gitlab_provider_updates_existing_note_and_paginates(tmp_path):
    page1 = [{"id": i, "body": "chatter"} for i in range(100)]
    page2 = [{"id": 777, "body": f"old\n{SUMMARY_MARKER}\nold"}]
    recorder = _Recorder([(200, page1), (200, page2), (200, {"id": 777})])
    provider = GitLabProvider(_gitlab_context(), _config(tmp_path), request=recorder)
    result = provider.publish_comment(pr_number=12, body=f"{SUMMARY_MARKER}\nnew")
    assert result.ok is True
    assert result.id == "777"
    assert "updated" in result.detail
    assert "page=1" in recorder.calls[0]["url"]
    assert "page=2" in recorder.calls[1]["url"]
    put_call = recorder.calls[2]
    assert put_call["method"] == "PUT"
    assert put_call["url"].endswith("/merge_requests/12/notes/777")
    assert put_call["payload"]["body"].count(SUMMARY_MARKER) == 1


def test_gitlab_provider_note_skips_and_errors(tmp_path):
    recorder = _Recorder([])
    provider = GitLabProvider(_gitlab_context(token=None), _config(tmp_path), request=recorder)
    result = provider.publish_comment(pr_number=12, body="x")
    assert result.skipped is True and "token" in result.detail.lower()

    provider = GitLabProvider(_gitlab_context(repository=None, project_id=None), _config(tmp_path), request=recorder)
    result = provider.publish_comment(pr_number=12, body="x")
    assert result.skipped is True

    provider = GitLabProvider(_gitlab_context(), _config(tmp_path), request=recorder)
    result = provider.publish_comment(pr_number=None, body="x")
    assert result.skipped is True
    assert "merge request" in result.detail.lower()
    assert recorder.calls == []

    notebook = _Recorder([(200, [{"id": 3, "body": "unrelated"}]), (403, {"message": "Forbidden"})])
    provider = GitLabProvider(_gitlab_context(), _config(tmp_path), request=notebook)
    result = provider.publish_comment(pr_number=12, body="x")
    assert result.ok is False and result.skipped is False
    assert result.detail == "HTTP 403: Forbidden"

    # A note listing failure falls through to create rather than crashing.
    list_error = _Recorder([(500, {"message": "boom"}), (201, {"id": 1})])
    provider = GitLabProvider(_gitlab_context(), _config(tmp_path), request=list_error)
    result = provider.publish_comment(pr_number=12, body="x")
    assert result.ok is True
    assert list_error.calls[1]["method"] == "POST"


# ---------------------------------------------------------------------------
# Shared HTTP transport
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200):
        self.body = body
        self.status = status

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        return None


def test_default_transport_success_and_request_encoding(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return _FakeResponse(b'{"id": 5}')

    monkeypatch.setattr("traceimpact.ci.http._open_url", fake_urlopen)
    status, body = default_transport(
        "POST",
        "https://gitlab.example/api/v4/projects/1/statuses/abc",
        {"Content-Type": "application/json"},
        {"state": "success"},
    )
    assert status == 200
    assert body == {"id": 5}
    request = captured["request"]
    assert request.full_url == "https://gitlab.example/api/v4/projects/1/statuses/abc"
    assert request.get_method() == "POST"
    assert json.loads(request.data.decode("utf-8")) == {"state": "success"}
    assert captured["timeout"] == 20.0


def test_default_transport_empty_body_and_non_dict_payload(monkeypatch):
    monkeypatch.setattr(
        "traceimpact.ci.http._open_url",
        lambda request, timeout=None: _FakeResponse(b""),
    )
    assert default_transport("PUT", "https://example.test/x", {}, None) == (200, {})

    monkeypatch.setattr(
        "traceimpact.ci.http._open_url",
        lambda request, timeout=None: _FakeResponse(b"[1, 2]"),
    )
    status, body = default_transport("GET", "https://example.test/x", {}, None)
    assert status == 200
    assert body == {"data": [1, 2]}


def test_default_transport_http_error_and_network_error(monkeypatch):
    def http_error(request, timeout=None):
        raise urlerror.HTTPError(
            "https://example.test/x",
            422,
            "Unprocessable Entity",
            hdrs=None,
            fp=_FakeResponse(b'{"message": "Validation Failed"}'),
        )

    monkeypatch.setattr("traceimpact.ci.http._open_url", http_error)
    assert default_transport("POST", "https://example.test/x", {}, {}) == (
        422,
        {"message": "Validation Failed"},
    )

    def html_error(request, timeout=None):
        raise urlerror.HTTPError(
            "https://example.test/x", 502, "Bad Gateway", hdrs=None, fp=_FakeResponse(b"<html>bad</html>")
        )

    monkeypatch.setattr("traceimpact.ci.http._open_url", html_error)
    status, body = default_transport("GET", "https://example.test/x", {}, None)
    assert status == 502
    assert body == {"message": "<html>bad</html>"}

    def network_error(request, timeout=None):
        raise urlerror.URLError("timed out")

    monkeypatch.setattr("traceimpact.ci.http._open_url", network_error)
    status, body = default_transport("GET", "https://example.test/x", {}, None)
    assert status == 0
    assert "timed out" in body["message"]


def test_error_detail_formatting():
    assert error_detail(422, {"message": "Validation Failed"}) == "HTTP 422: Validation Failed"
    assert error_detail(403, {}) == "HTTP 403"
    assert error_detail(0, {"message": "timed out"}) == "network error: timed out"
    assert error_detail(0, {}) == "network error: request failed"
    assert error_detail(400, {"message": {"a": "b"}}) == 'HTTP 400: {"a": "b"}'
    assert error_detail(400, {"message": {"error": "nested"}}) == "HTTP 400: nested"


def test_redirect_handler_refuses_cross_origin_and_downgrade():
    import pytest
    from urllib import request as urlrequest

    from traceimpact.ci.http import _SameOriginRedirectHandler

    handler = _SameOriginRedirectHandler()
    req = urlrequest.Request(
        "https://api.github.com/repos/acme/shop/check-runs",
        headers={"Authorization": "Bearer secret"},
        method="GET",
    )
    fp = _FakeResponse(b"")
    allowed = handler.redirect_request(req, fp, 302, "Found", {}, "https://api.github.com/repos/acme/shop")
    assert allowed.full_url == "https://api.github.com/repos/acme/shop"
    assert allowed.get_header("Authorization") == "Bearer secret"

    for target in (
        "https://evil.example/collect",
        "http://api.github.com/repos/acme/shop",
        "https://api.github.com:8443/repos/acme/shop",
    ):
        with pytest.raises(urlerror.HTTPError):
            handler.redirect_request(req, fp, 302, "Found", {}, target)
