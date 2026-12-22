"""Everything specific to Azure DevOps: the pull request comment, links to code and the pipeline's verdict variable."""
from __future__ import annotations

import json
import os
import urllib.request
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

from .github_comment import MARKER

MAX_BODY = 140_000  # Azure DevOps rejects comments over 150,000 characters.
API_VERSION = "api-version=7.1"


def running() -> bool:
    """Azure Pipelines sets TF_BUILD on every agent."""
    return os.environ.get("TF_BUILD", "").lower() == "true"


def _project_url() -> str:
    """e.g. https://dev.azure.com/my-org/My%20Project"""
    return f"{os.environ['SYSTEM_COLLECTIONURI'].rstrip('/')}/{quote(os.environ['SYSTEM_TEAMPROJECT'])}"


def _request(method: str, url: str, token: str, body: Optional[Dict[str, Any]] = None) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def _find_existing(threads_url: str, token: str) -> Optional[Tuple[int, int]]:
    """(thread ID, comment ID) of the review posted by an earlier run."""
    for thread in _request("GET", f"{threads_url}?{API_VERSION}", token)["value"]:
        if thread.get("isDeleted"):
            continue
        for comment in thread.get("comments") or []:
            if not comment.get("isDeleted") and (comment.get("content") or "").startswith(MARKER):
                return thread["id"], comment["id"]
    return None


def upsert_comment(pr_id: int, body: str, token: str) -> str:
    """Post the review as one comment thread, replacing the previous text so each push updates in place."""
    body = f"{MARKER}\n{body}"
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY] + "\n\n_…truncated, see the pipeline run for the full report._"

    repo = f"{_project_url()}/_apis/git/repositories/{os.environ['BUILD_REPOSITORY_ID']}"
    threads = f"{repo}/pullRequests/{pr_id}/threads"
    existing = _find_existing(threads, token)
    if existing:
        thread_id, comment_id = existing
        _request("PATCH", f"{threads}/{thread_id}/comments/{comment_id}?{API_VERSION}", token, {"content": body})
    else:
        comment = {"parentCommentId": 0, "content": body, "commentType": 1}
        _request("POST", f"{threads}?{API_VERSION}", token, {"comments": [comment], "status": "active"})
    return f"{_repository_url()}/pullrequest/{pr_id}"


def upload_attachment(pr_id: int, file_name: str, data: bytes, token: str) -> str:
    """Attach a file to the pull request, as pasting an image into a comment does; returns its URL."""
    url = (f"{_project_url()}/_apis/git/repositories/{os.environ['BUILD_REPOSITORY_ID']}"
           f"/pullRequests/{pr_id}/attachments/{quote(file_name)}?{API_VERSION}")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/json")
    req.add_header("Content-Type", "application/octet-stream")
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)["url"]


def _repository_url() -> str:
    return f"{_project_url()}/_git/{quote(os.environ['BUILD_REPOSITORY_NAME'])}"


def file_link(path: str, commit: str, start: int, end: int) -> str:
    """Link to lines of a file at one commit."""
    return (f"{_repository_url()}?path={quote('/' + path)}&version=GC{commit}&_a=contents"
            f"&line={start}&lineEnd={end + 1}&lineStartColumn=1&lineEndColumn=1")


def set_verdict(verdict: str) -> None:
    """Expose the verdict to later pipeline steps as $(ProvisionGuardVerdict)."""
    print(f"##vso[task.setvariable variable=ProvisionGuardVerdict]{verdict}")
