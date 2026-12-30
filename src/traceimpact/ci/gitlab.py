"""GitLab commit status and merge-request note provider (stdlib HTTP).

Publishes:

* a commit status for the pipeline commit (``POST /statuses/:sha``) — GitLab
  deliberately has no updateable "check run" object, the latest status is what
  the merge request widget displays;
* an idempotent merge-request summary note, found by the TraceImpact marker and
  updated in place on re-runs.

The transport is injectable for tests
(``request=callable(method, url, headers, payload) -> (status, body)``).
"""

from __future__ import annotations

from typing import Any, Optional
from urllib import parse as urlparse

from traceimpact.ci.context import PrContext
from traceimpact.ci.http import HttpTransport, default_transport, error_detail, redact_secret
from traceimpact.ci.provider import CiProvider, PublishResult
from traceimpact.config import Config
from traceimpact.legacy import CANONICAL_SUMMARY_MARKER, comment_markers


class GitLabProvider(CiProvider):
    """Publish commit statuses and idempotent merge-request summary notes."""

    name = "gitlab"

    def __init__(
        self,
        context: PrContext,
        config: Config,
        *,
        request: Optional[HttpTransport] = None,
    ) -> None:
        self.context = context
        self.config = config
        self._request: HttpTransport = request or default_transport

    # -- low level ---------------------------------------------------------
    def _api(self, method: str, path: str, payload: Optional[dict[str, Any]] = None) -> tuple[int, dict[str, Any]]:
        url = self.context.api_url.rstrip("/") + path
        headers = {
            "Accept": "application/json",
            "User-Agent": "traceimpact",
            "Content-Type": "application/json",
        }
        if self.context.token:
            headers["PRIVATE-TOKEN"] = self.context.token
        try:
            status, body = self._request(method, url, headers, payload)
        except Exception as exc:  # pragma: no cover - defensive around custom transports
            message = redact_secret(str(exc), self.context.token)
            return 0, {"message": message}
        return status, redact_secret(body, self.context.token)

    def _project_path(self) -> Optional[str]:
        project = self.context.project_id or self.context.repository
        if not project:
            return None
        return urlparse.quote(str(project), safe="")

    @staticmethod
    def _status_state(conclusion: str) -> str:
        return "success" if conclusion == "success" else "failed"

    # -- commit statuses ---------------------------------------------------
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
                detail="GitLab token not configured; commit status not published.",
            )
        project = self._project_path()
        if project is None:
            return PublishResult(
                kind="check",
                ok=False,
                skipped=True,
                detail="CI_PROJECT_ID / CI_PROJECT_PATH is not set; commit status not published.",
            )
        if not head_sha:
            return PublishResult(
                kind="check",
                ok=False,
                skipped=True,
                detail="No head commit SHA available; commit status not published.",
            )
        state = self._status_state(conclusion)
        description = (title or summary or "TraceImpact").strip()
        if len(description) > 255:
            description = description[:252] + "..."
        payload: dict[str, Any] = {
            "state": state,
            "name": name[:255],
            "description": description,
        }
        if details_url:
            payload["target_url"] = details_url
        del text, external_id
        status, body = self._api(
            "POST", f"/projects/{project}/statuses/{urlparse.quote(head_sha, safe='')}", payload
        )
        if 200 <= status < 300:
            return PublishResult(
                kind="check",
                ok=True,
                detail=f"commit status '{name}' published ({state})",
                url=(body.get("target_url") if isinstance(body, dict) else None) or details_url,
                id=str(body.get("id")) if isinstance(body, dict) and body.get("id") is not None else None,
            )
        return PublishResult(kind="check", ok=False, detail=error_detail(status, body))

    # -- merge-request notes ----------------------------------------------
    def publish_comment(
        self,
        *,
        pr_number: Optional[int],
        body: str,
        marker: str = CANONICAL_SUMMARY_MARKER,
    ) -> PublishResult:
        if not self.context.token:
            return PublishResult(
                kind="comment",
                ok=False,
                skipped=True,
                detail="GitLab token not configured; merge-request note not published.",
            )
        project = self._project_path()
        if project is None:
            return PublishResult(
                kind="comment",
                ok=False,
                skipped=True,
                detail="CI_PROJECT_ID / CI_PROJECT_PATH is not set; merge-request note not published.",
            )
        if pr_number is None:
            return PublishResult(
                kind="comment",
                ok=False,
                skipped=True,
                detail="Not a merge request event; merge-request note not published.",
            )
        content = body if marker in body else f"{marker}\n{body}"
        markers = comment_markers(marker)
        notes_path = f"/projects/{project}/merge_requests/{pr_number}/notes"
        existing_id: Optional[str] = None
        page = 1
        while page <= 5 and existing_id is None:
            query = urlparse.urlencode(
                {"per_page": 100, "page": page, "sort": "asc", "order_by": "created_at"}
            )
            status, payload = self._api("GET", f"{notes_path}?{query}")
            if not (200 <= status < 300):
                break
            notes = payload if isinstance(payload, list) else payload.get("data", [])
            if not isinstance(notes, list):
                break
            for note in notes:
                body_text = str(note.get("body") or "") if isinstance(note, dict) else ""
                if any(candidate in body_text for candidate in markers):
                    if note.get("id") is not None:
                        existing_id = str(note["id"])
                        break
            if len(notes) < 100:
                break
            page += 1

        if existing_id:
            status, payload = self._api("PUT", f"{notes_path}/{existing_id}", {"body": content})
        else:
            status, payload = self._api("POST", notes_path, {"body": content})
        if 200 <= status < 300:
            url = payload.get("html_url") if isinstance(payload, dict) else None
            return PublishResult(
                kind="comment",
                ok=True,
                detail="merge-request note updated" if existing_id else "merge-request note created",
                url=url,
                id=str(payload.get("id")) if isinstance(payload, dict) and payload.get("id") is not None else existing_id,
            )
        return PublishResult(kind="comment", ok=False, detail=error_detail(status, payload))


__all__ = ["GitLabProvider"]
