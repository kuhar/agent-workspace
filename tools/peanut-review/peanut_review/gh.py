"""GitHub PR integration via the `gh` CLI.

Every call shells out to `gh` (or `$PEANUT_REVIEW_GH_BIN` for tests). The
caller's existing `gh auth` is reused; we never touch tokens. Push/pull
primitives pass JSON bodies via stdin (`gh api --input -`) so multi-line
bodies, backticks, and shell metacharacters travel verbatim.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass


GH_BIN_ENV = "PEANUT_REVIEW_GH_BIN"

# Spec parser: accepts `owner/repo#123`, `owner/repo/pull/123`, and
# `https://github.com/owner/repo/pull/123` (plus `http://` and trailing /).
_SPEC_RE = re.compile(
    r"^(?:https?://[^/]+/)?"
    r"(?P<owner>[^/\s#]+)/(?P<repo>[^/\s#]+?)"
    r"(?:#|/pull/|/pulls/)(?P<num>\d+)/?$"
)


def _gh_bin() -> str:
    return os.environ.get(GH_BIN_ENV) or shutil.which("gh") or "gh"


class GhError(RuntimeError):
    """Raised when a `gh` invocation fails. Carries stderr + stdout for
    diagnosis — `gh api` writes the structured GitHub error body to stdout
    (e.g. the `errors[]` array on a 422), so dropping it would hide the
    most actionable signal.
    """

    def __init__(self, cmd: list[str], rc: int,
                 stderr: str, stdout: str = "") -> None:
        detail = stderr.strip()
        body = stdout.strip()
        if body:
            # Parse and pretty-print the GitHub error body when it's JSON,
            # otherwise include it raw. The errors[] array is what tells the
            # caller which field / code triggered the validation failure.
            try:
                parsed = json.loads(body)
                msg = parsed.get("message") if isinstance(parsed, dict) else None
                errors = parsed.get("errors") if isinstance(parsed, dict) else None
                if msg or errors:
                    extras = [msg] if msg else []
                    if errors:
                        extras.append(json.dumps(errors, separators=(",", ":")))
                    body = " ".join(extras)
            except (ValueError, TypeError):
                pass
            detail = f"{detail} | body: {body}" if detail else body
        super().__init__(
            f"{' '.join(cmd[:3])}... failed (rc={rc}): {detail}"
        )
        self.cmd = cmd
        self.rc = rc
        self.stderr = stderr
        self.stdout = stdout


def parse_pr_spec(spec: str) -> tuple[str, int]:
    """Return (`owner/repo`, pr_number). Raises ValueError on bad input."""
    m = _SPEC_RE.match(spec.strip())
    if not m:
        raise ValueError(
            f"invalid PR spec: {spec!r} "
            f"(expected owner/repo#N, owner/repo/pull/N, or a github.com URL)"
        )
    return f"{m['owner']}/{m['repo']}", int(m["num"])


def _run(args: list[str], *, input: str | None = None,
         timeout: int = 60, cwd: str | None = None) -> str:
    """Invoke `gh` and return stdout. Raises GhError on non-zero exit."""
    cmd = [_gh_bin(), *args]
    res = subprocess.run(
        cmd, input=input, capture_output=True, text=True, timeout=timeout,
        cwd=cwd,
    )
    if res.returncode != 0:
        raise GhError(cmd, res.returncode, res.stderr, res.stdout)
    return res.stdout


def resolve_pr_spec(spec: str, *, workspace: str | None = None) -> tuple[str, int]:
    """Resolve a user PR argument to (`owner/repo`, pr_number).

    Full GitHub PR specs are parsed directly. A bare number is resolved with
    `gh` from the workspace checkout so project configs do not need to repeat
    `owner/repo`. If the current branch/repo context is insufficient, fall back
    to `gh repo view` and retry with the detected repository.
    """
    stripped = spec.strip()
    try:
        return parse_pr_spec(stripped)
    except ValueError:
        if not stripped.isdigit():
            raise

    number = int(stripped)
    try:
        out = _run([
            "pr", "view", stripped,
            "--json", "url",
        ], cwd=workspace)
    except GhError:
        repo_out = _run([
            "repo", "view",
            "--json", "nameWithOwner",
        ], cwd=workspace)
        repo = json.loads(repo_out).get("nameWithOwner")
        if not repo:
            raise ValueError("gh repo view did not return nameWithOwner")
        out = _run([
            "pr", "view", stripped,
            "--repo", repo,
            "--json", "url",
        ], cwd=workspace)

    url = json.loads(out).get("url")
    if not url:
        raise ValueError("gh pr view did not return a PR url")
    repo, parsed_number = parse_pr_spec(url)
    if parsed_number != number:
        raise ValueError(
            f"gh resolved PR {number} to unexpected PR {parsed_number}: {url}"
        )
    return repo, number


def _api(endpoint: str, *, method: str = "GET",
         payload: dict | None = None,
         paginate: bool = False) -> str:
    args = ["api", endpoint]
    if method != "GET":
        args += ["-X", method]
    if paginate:
        args.append("--paginate")
    if payload is not None:
        args += ["--input", "-"]
        return _run(args, input=json.dumps(payload))
    return _run(args)


class GraphQLQuotaExceeded(GhError):
    """The failed response identified an exhausted GraphQL quota and reset time."""

    def __init__(self, error: GhError, body: str, reset_at: int) -> None:
        super().__init__(error.cmd, error.rc, error.stderr, body)
        self.reset_at = reset_at


def _graphql(query: str, variables: dict) -> dict:
    args = ["api", "graphql", "-X", "POST", "--input", "-"]
    queued = os.environ.get("REVIEW_QUEUE_PROTOCOL") == "1"
    if queued:
        args.append("--include")
    try:
        out = _run(args, input=json.dumps({"query": query, "variables": variables}))
    except GhError as error:
        if not queued:
            raise
        headers, sep, body = error.stdout.partition("\n\n")
        if not headers.startswith("HTTP/"):
            raise
        if not sep:
            raise GhError(error.cmd, error.rc, error.stderr) from None
        # Use this request's headers. A separate /rate_limit call can report
        # a different quota window. Never include HTTP headers in diagnostics.
        fields = {k.lower(): v.strip() for k, _, v in
                  (line.partition(":") for line in headers.splitlines()[1:])}
        reset = fields.get("x-ratelimit-reset", "")
        if (fields.get("x-ratelimit-resource") == "graphql"
                and fields.get("x-ratelimit-remaining") == "0"
                and reset.isdecimal() and len(reset) <= 12
                and "rate limit" in (error.stderr + body).lower()):
            raise GraphQLQuotaExceeded(error, body, int(reset)) from None
        raise GhError(error.cmd, error.rc, error.stderr, body) from None
    if queued and out.startswith("HTTP/"):
        out = out.partition("\n\n")[2]
    parsed = json.loads(out)
    if isinstance(parsed, dict) and parsed.get("errors"):
        raise GhError([_gh_bin(), "api", "graphql"], 1, "", json.dumps(parsed))
    return parsed


@dataclass
class PRInfo:
    repo: str
    number: int
    url: str
    title: str
    head_sha: str
    base_sha: str
    head_ref_name: str = ""
    body: str = ""


def fetch_pr_info(repo: str, number: int) -> PRInfo:
    if os.environ.get("REVIEW_QUEUE_PROTOCOL") == "1":
        # Keep queued launches independent of the GraphQL discovery budget.
        pr = json.loads(_api(f"repos/{repo}/pulls/{number}"))
        if pr.get("number") != number:
            raise ValueError("unexpected PR number in GitHub response")
        return PRInfo(
            repo=repo, number=number, url=pr["html_url"], title=pr["title"],
            head_sha=pr["head"]["sha"], base_sha=pr["base"]["sha"],
            head_ref_name=pr["head"]["ref"], body=pr.get("body") or "",
        )
    out = _run([
        "pr", "view", str(number),
        "--repo", repo,
        "--json", "number,headRefOid,baseRefOid,headRefName,url,title,body",
    ])
    d = json.loads(out)
    return PRInfo(
        repo=repo,
        number=int(d["number"]),
        url=d["url"],
        title=d["title"],
        head_sha=d["headRefOid"],
        base_sha=d["baseRefOid"],
        head_ref_name=d.get("headRefName") or "",
        body=d.get("body") or "",
    )


def fetch_pr_files(repo: str, number: int) -> list[dict]:
    """Changed files and available patches, including every API page."""
    raw = _api(f"repos/{repo}/pulls/{number}/files?per_page=100", paginate=True)
    return _parse_paginated(raw)


def fetch_review_comments(repo: str, number: int) -> list[dict]:
    """Inline (line-anchored) review comments. Paginated."""
    raw = _api(f"repos/{repo}/pulls/{number}/comments", paginate=True)
    return _parse_paginated(raw)


def fetch_issue_comments(repo: str, number: int) -> list[dict]:
    """PR-level (issue) comments. Paginated."""
    raw = _api(f"repos/{repo}/issues/{number}/comments", paginate=True)
    return _parse_paginated(raw)


def fetch_pr_reviews(repo: str, number: int) -> list[dict]:
    """Submitted PR reviews. Non-empty bodies are review summaries."""
    raw = _api(f"repos/{repo}/pulls/{number}/reviews", paginate=True)
    return _parse_paginated(raw)


def fetch_pr_review_comments(repo: str, number: int, review_id: str) -> list[dict]:
    """Inline comments belonging to one submitted PR review."""
    raw = _api(
        f"repos/{repo}/pulls/{number}/reviews/{review_id}/comments",
        paginate=True,
    )
    return _parse_paginated(raw)


_REVIEW_THREAD_RESOLUTIONS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $cursor) {
        nodes {
          isResolved
          resolvedBy { login }
          comments(first: 100) {
            nodes { databaseId }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def fetch_review_thread_resolutions(repo: str, number: int) -> list[dict]:
    """Review-thread resolution state from GraphQL.

    GitHub REST review comments do not include thread resolution state. The
    GraphQL thread connection does, keyed back to REST comments by
    PullRequestReviewComment.databaseId, which matches the REST `id`.
    """
    owner, name = repo.split("/", 1)
    cursor = None
    threads: list[dict] = []

    while True:
        payload = _graphql(_REVIEW_THREAD_RESOLUTIONS_QUERY, {
            "owner": owner,
            "name": name,
            "number": int(number),
            "cursor": cursor,
        })
        connection = (
            payload.get("data", {})
            .get("repository", {})
            .get("pullRequest", {})
            .get("reviewThreads", {})
        )
        for node in connection.get("nodes", []) or []:
            comment_ids = [
                str(c["databaseId"])
                for c in (node.get("comments", {}).get("nodes", []) or [])
                if c.get("databaseId") is not None
            ]
            resolved_by = node.get("resolvedBy") or {}
            threads.append({
                "comment_ids": comment_ids,
                "resolved": bool(node.get("isResolved")),
                "resolved_by": resolved_by.get("login"),
            })

        page_info = connection.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")
    return threads


def _parse_paginated(raw: str) -> list[dict]:
    """`gh api --paginate` concatenates JSON arrays back-to-back as
    `][`. Split and merge. Empty result returns []."""
    raw = raw.strip()
    if not raw:
        return []
    # Sequential JSON arrays from paginate: `[...][...]` → `[...,...]`.
    merged = "[" + raw[1:-1].replace("][", ",") + "]" if raw.startswith("[") else raw
    parsed = json.loads(merged)
    return parsed if isinstance(parsed, list) else [parsed]


def post_review_comment(
    repo: str,
    number: int,
    *,
    body: str,
    commit_id: str,
    path: str,
    line: int,
    side: str = "RIGHT",
    start_line: int | None = None,
) -> dict:
    """POST an inline review comment. Returns the created comment dict
    (id, html_url, etc.). `commit_id` must be a SHA the PR knows about
    — usually `Session.current_head`.
    """
    payload: dict = {
        "body": body,
        "commit_id": commit_id,
        "path": path,
        "line": line,
        "side": side,
    }
    if start_line is not None and start_line != line:
        payload["start_line"] = start_line
        payload["start_side"] = side
    out = _api(
        f"repos/{repo}/pulls/{number}/comments",
        method="POST", payload=payload,
    )
    return json.loads(out)


def post_issue_comment(repo: str, number: int, *, body: str) -> dict:
    """POST a PR-level (top-of-PR) comment. Returns the created comment dict."""
    out = _api(
        f"repos/{repo}/issues/{number}/comments",
        method="POST", payload={"body": body},
    )
    return json.loads(out)


def post_review_reply(repo: str, number: int, parent_id: str, *,
                      body: str) -> dict:
    """POST a reply to an existing review comment. The reply auto-inherits
    path/line/commit from the parent — only `body` is needed.
    """
    out = _api(
        f"repos/{repo}/pulls/{number}/comments/{parent_id}/replies",
        method="POST", payload={"body": body},
    )
    return json.loads(out)


def patch_review_comment(repo: str, ext_id: str, *, body: str) -> dict:
    """PATCH an existing review comment's body. Note the endpoint omits the
    PR number — review comments are addressed globally by id within a repo.
    """
    out = _api(
        f"repos/{repo}/pulls/comments/{ext_id}",
        method="PATCH", payload={"body": body},
    )
    return json.loads(out)


def patch_issue_comment(repo: str, ext_id: str, *, body: str) -> dict:
    """PATCH an existing issue/PR-level comment's body. Endpoint omits the
    issue number — issue comments are addressed globally by id within a repo.
    """
    out = _api(
        f"repos/{repo}/issues/comments/{ext_id}",
        method="PATCH", payload={"body": body},
    )
    return json.loads(out)


def post_pr_review(
    repo: str,
    number: int,
    *,
    event: str,
    body: str = "",
    commit_id: str | None = None,
    comments: list[dict] | None = None,
) -> dict:
    """Submit a PR review (verdict). `event` must be one of APPROVE,
    REQUEST_CHANGES, COMMENT (GitHub's enum). `body` is optional except
    REQUEST_CHANGES which requires it. `comments` batches inline review
    comments into the same submitted review.
    """
    if event not in {"APPROVE", "REQUEST_CHANGES", "COMMENT"}:
        raise ValueError(f"event must be APPROVE/REQUEST_CHANGES/COMMENT, got {event!r}")
    payload: dict = {"event": event}
    if body:
        payload["body"] = body
    if commit_id:
        payload["commit_id"] = commit_id
    if comments:
        payload["comments"] = comments
    out = _api(
        f"repos/{repo}/pulls/{number}/reviews",
        method="POST", payload=payload,
    )
    return json.loads(out)
