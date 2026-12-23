"""GitHub Checks API and PR comment provider (stdlib HTTP, no SDK dependency).

The provider talks to the REST API using :mod:`urllib` so PlanGuard keeps its
small dependency footprint. The transport is injectable for tests
(``request=callable(method, url, headers, payload) -> (status, body)``).
"""

from __future__ import annotations

from typing import Any, Callable, Optional
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

from planguard.ci.context import PrContext
from planguard.ci.provider import CiProvider, PublishResult
from planguard.config import Config

HttpTransport = Callable[[str, str, dict[str, str], Optional[dict[str, Any]]], tuple[int, dict[str, Any]]]


def _default_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    payload: Optional[dict[str, Any]],
    *,
    timeout: float = 20.0,
) -> tuple[int, dict[str, Any]]:
    data = None
    if payload is not None:
        import json

        data = json.dumps(payload).encode("utf-8")
    request = urlrequest.Request(url, data=data, headers=headers, method=method)
    try:
        with urlrequest.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https API host
            raw = response.read().decode("utf-8", errors="replace")
            try:
                body = __import__("json").loads(raw) if raw else {}
            except ValueError:
                body = {"raw": raw}
            return int(response.status), body if isinstance(body, dict) else {"data": body}
    except urlerror.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            raw = ""
        try:
            body = __import__("json").loads(raw) if raw else {}
        except ValueError:
            body = {"message": raw}
        return int(exc.code), body if isinstance(body, dict) else {"message": raw}
    except (urlerror.URLError, OSError, ValueError) as exc:
        return 0, {"message": str(exc)}


def _error_detail(status: int, body: dict[str, Any]) -> str:
    message = body.get("message") if isinstance(body, dict) else None
    if status == 0:
        return f"network error: {message or 'request failed'}"
    if message:
        return f"HTTP {status}: {message}"
    return f"HTTP {status}"


class GitHubProvider(CiProvider):
    """Publish commit check runs and idempotent PR summary comments."""

    name = "github"

    def __init__(
        self,
        context: PrContext,
        config: Config,
        *,
        request: Optional[HttpTransport] = None,
    ) -> None:
        self.context = context
        self.config = config
        self._request: HttpTransport = request or _default_transport

    # -- low level ---------------------------------------------------------
    def _api(self, method: str, path: str, payload: Optional[dict[str, Any]] = None) -> tuple[int, dict[str, Any]]:
        url = self.context.api_url.rstrip("/") + path
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "planguard",
            "Content-Type": "application/json",
        }
        if self.context.token:
            headers["Authorization"] = f"Bearer {self.context.token}"
        try:
            return self._request(method, url, headers, payload)
        except Exception as exc:  # pragma: no cover - defensive around custom transports
            return 0, {"message": str(exc)}

    def _repo_path(self) -> Optional[str]:
        owner, repo = self.context.owner, self.context.repo
        if not owner or not repo:
            return None
        return f"/repos/{urlparse.quote(owner)}/{urlparse.quote(repo)}"

    # -- check runs --------------------------------------------------------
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
        if not self.context.token:
            return PublishResult(
                kind="check",
                ok=False,
                skipped=True,
                detail="GitHub token not configured; check run not published.",
            )
        repo_path = self._repo_path()
        if repo_path is None:
            return PublishResult(
                kind="check",
                ok=False,
                skipped=True,
                detail="GITHUB_REPOSITORY is not set; check run not published.",
            )
        if not head_sha:
            return PublishResult(
                kind="check",
                ok=False,
                skipped=True,
                detail="No head commit SHA available; check run not published.",
            )
        output: dict[str, Any] = {"title": title[:255], "summary": summary}
        if text:
            output["text"] = text
        payload: dict[str, Any] = {
            "name": name,
            "status": "completed",
            "conclusion": conclusion,
            "output": output,
        }
        if details_url:
            payload["details_url"] = details_url
        if external_id:
            payload["external_id"] = external_id

        # Update an existing check run for this commit/name when possible so
        # re-runs do not pile up duplicate checks.
        existing_id: Optional[str] = None
        query = urlparse.urlencode({"check_name": name, "per_page": 50})
        status, body = self._api("GET", f"{repo_path}/commits/{head_sha}/check-runs?{query}")
        if 200 <= status < 300:
            runs = body.get("check_runs") if isinstance(body, dict) else None
            if isinstance(runs, list):
                for run in runs:
                    if not isinstance(run, dict):
                        continue
                    if run.get("name") != name:
                        continue
                    if external_id and run.get("external_id") and run.get("external_id") != external_id:
                        continue
                    if run.get("id") is not None:
                        existing_id = str(run["id"])
                        break

        if existing_id:
            status, body = self._api("PATCH", f"{repo_path}/check-runs/{existing_id}", payload)
        else:
            payload["head_sha"] = head_sha
            status, body = self._api("POST", f"{repo_path}/check-runs", payload)
        if 200 <= status < 300:
            return PublishResult(
                kind="check",
                ok=True,
                detail=f"check run '{name}' published ({conclusion})",
                url=body.get("html_url") if isinstance(body, dict) else None,
                id=str(body.get("id")) if isinstance(body, dict) and body.get("id") is not None else existing_id,
            )
        return PublishResult(kind="check", ok=False, detail=_error_detail(status, body))

    # -- PR comments -------------------------------------------------------
    def publish_comment(
        self,
        *,
        pr_number: Optional[int],
        body: str,
        marker: str = "<!-- planguard:summary -->",
    ) -> PublishResult:
        if not self.context.token:
            return PublishResult(
                kind="comment",
                ok=False,
                skipped=True,
                detail="GitHub token not configured; PR comment not published.",
            )
        repo_path = self._repo_path()
        if repo_path is None:
            return PublishResult(
                kind="comment",
                ok=False,
                skipped=True,
                detail="GITHUB_REPOSITORY is not set; PR comment not published.",
            )
        if pr_number is None:
            return PublishResult(
                kind="comment",
                ok=False,
                skipped=True,
                detail="Not a pull request event; PR comment not published.",
            )
        content = body if marker in body else f"{marker}\n{body}"
        existing_id: Optional[str] = None
        page = 1
        while page <= 5 and existing_id is None:
            query = urlparse.urlencode({"per_page": 100, "page": page})
            status, payload = self._api("GET", f"{repo_path}/issues/{pr_number}/comments?{query}")
            if not (200 <= status < 300):
                break
            comments = payload if isinstance(payload, list) else payload.get("data", [])
            if not isinstance(comments, list):
                break
            for comment in comments:
                if isinstance(comment, dict) and marker in str(comment.get("body") or ""):
                    if comment.get("id") is not None:
                        existing_id = str(comment["id"])
                        break
            if len(comments) < 100:
                break
            page += 1

        if existing_id:
            status, payload = self._api("PATCH", f"{repo_path}/issues/comments/{existing_id}", {"body": content})
        else:
            status, payload = self._api("POST", f"{repo_path}/issues/{pr_number}/comments", {"body": content})
        if 200 <= status < 300:
            url = payload.get("html_url") if isinstance(payload, dict) else None
            return PublishResult(
                kind="comment",
                ok=True,
                detail="PR summary comment updated" if existing_id else "PR summary comment created",
                url=url,
                id=str(payload.get("id")) if isinstance(payload, dict) and payload.get("id") is not None else existing_id,
            )
        return PublishResult(kind="comment", ok=False, detail=_error_detail(status, payload))


__all__ = ["GitHubProvider", "HttpTransport"]
