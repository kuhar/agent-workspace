from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass, replace
from itertools import batched
from tempfile import TemporaryDirectory

from .launcher import LauncherError, LauncherTimeout, capture_command
from .models import ProjectConfig, PullRequest


class GitHubError(RuntimeError):
    pass


class PullRequestNotFound(GitHubError):
    pass


class _GitHubJSONError(GitHubError):
    pass


@dataclass(frozen=True, slots=True)
class GitHubPoll:
    records: tuple[PullRequest, ...]
    query_numbers: frozenset[int]


@dataclass(frozen=True, slots=True)
class _PathKey:
    repo: str
    number: int
    head: str
    base: str
    count: int
    paths: tuple[str, ...]


class GitHubClient:
    _batch_size = 25
    fields = "number,url,title,author,headRefOid,headRefName,isDraft,updatedAt,reviewRequests,state"

    def __init__(self, *, timeout_seconds: int = 90):
        self.timeout_seconds = timeout_seconds
        self._file_checks = asyncio.Semaphore(4)
        self._path_cache: dict[_PathKey, bool] = {}
        self._review_checks = asyncio.Semaphore(4)

    async def _query_pulls(
        self,
        repo: str,
        numbers: tuple[int, ...],
        *,
        cursor: str | None = None,
        metadata: bool = False,
    ) -> tuple[str, list[dict]]:
        # Share the first page request across PRs. Later pages use one PR's cursor.
        owner, name = repo.split("/", 1)
        keys = ["pullRequest"] if len(numbers) == 1 else [f"pr{n}" for n in numbers]
        fields = " ".join(
            f"{key}: pullRequest(number: {number}) {{ ...details }}"
            for key, number in zip(keys, numbers, strict=True)
        )
        extra = ""
        if metadata:
            extra = (
                "number url title author { login } headRefName isDraft updatedAt state "
                "baseRefOid changedFiles"
            )
        query = """
        query($owner: String!, $name: String!, $cursor: String) {
          viewer { login }
          repository(owner: $owner, name: $name) { FIELDS }
        }
        fragment details on PullRequest {
          METADATA
          headRefOid
          latestOpinionatedReviews(first: 100, after: $cursor) {
            nodes { author { login } state }
            pageInfo { hasNextPage endCursor }
          }
        }
        """.replace("FIELDS", fields).replace("METADATA", extra)
        args = (
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
        )
        if cursor:
            args += ("-f", f"cursor={cursor}")
        async with self._review_checks:
            payload = json.loads(await self._run(*args))
        if payload.get("errors"):
            raise ValueError("GitHub returned review query errors")
        data = payload["data"]
        viewer = data["viewer"]["login"]
        if not isinstance(viewer, str) or not viewer:
            raise ValueError("missing authenticated reviewer")
        return viewer, [data["repository"][key] for key in keys]

    async def _fetch_batch(
        self,
        project: ProjectConfig,
        numbers: tuple[int, ...],
        records: tuple[PullRequest, ...] | None = None,
    ) -> list[PullRequest]:
        result = []
        try:
            viewer, pages = await self._query_pulls(project.repo, numbers, metadata=records is None)
            if records is None:
                # Follow-ups have no discovery result. Fetch metadata and reviews together.
                if tuple(pull["number"] for pull in pages) != numbers:
                    raise ValueError("unexpected pull request number")
                if any(
                    pull["state"] not in ("OPEN", "CLOSED", "MERGED")
                    or not isinstance(pull["isDraft"], bool)
                    for pull in pages
                ):
                    raise ValueError("invalid pull request state")
                records = tuple(await self._filter_records(project, pages))
            for record, pull in zip(records, pages, strict=True):
                approved: set[str] = set()
                cursors: set[str] = set()
                while True:
                    if pull["headRefOid"] != record.head_sha:
                        raise ValueError("PR changed while checking approvals; retry next poll")
                    connection = pull["latestOpinionatedReviews"]
                    for review in connection["nodes"]:
                        author = review.get("author")
                        if review["state"] == "APPROVED" and author:
                            login = author["login"]
                            if not isinstance(login, str) or not login:
                                raise ValueError("invalid approving reviewer")
                            approved.add(login)
                    page = connection["pageInfo"]
                    if page["hasNextPage"] is False:
                        break
                    cursor = page["endCursor"]
                    if not isinstance(cursor, str) or not cursor or cursor in cursors:
                        raise ValueError("invalid review pagination cursor")
                    cursors.add(cursor)
                    next_viewer, (pull,) = await self._query_pulls(
                        project.repo, (record.number,), cursor=cursor
                    )
                    if next_viewer != viewer:
                        raise ValueError("authenticated reviewer changed during pagination")
                result.append(
                    replace(
                        record,
                        approval_viewer=viewer,
                        approved_by=tuple(sorted(approved, key=str.casefold)),
                    )
                )
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise GitHubError(f"cannot read approvals for {project.repo}: {error}") from error
        return result

    async def _filter_records(
        self, project: ProjectConfig, items: list[dict[str, object]]
    ) -> list[PullRequest]:
        records = [self._from_gh(project, item) for item in items]
        if not project.include_paths:
            return records
        keys = {}
        for index, record in enumerate(records):
            if record.state != "OPEN" or record.is_draft:
                continue
            base = items[index].get("baseRefOid")
            count = items[index].get("changedFiles")
            if not isinstance(base, str) or not base or type(count) is not int or count < 0:
                raise GitHubError("missing base/head file-count metadata for path filtering")
            keys[index] = _PathKey(
                project.repo, record.number, record.head_sha, base, count, project.include_paths
            )

        matches = {key: self._path_cache[key] for key in keys.values() if key in self._path_cache}
        pending = list(dict.fromkeys(key for key in keys.values() if key not in matches))
        results = await asyncio.gather(*(self._fetch_paths(key) for key in pending))
        # A moving base can invalidate the entire cache at once. Recheck each
        # snapshot after reading its files before publishing any new results.
        await asyncio.gather(
            *(self._verify_paths(batch) for batch in batched(pending, self._batch_size))
        )
        for key, result in zip(pending, results, strict=True):
            if len(self._path_cache) >= 2048:
                self._path_cache.pop(next(iter(self._path_cache)))
            self._path_cache[key] = matches[key] = result
        for index, key in keys.items():
            records[index] = replace(
                records[index],
                path_filter_key=project.path_filter_key,
                path_filter_passed=matches[key],
            )
        return records

    async def _read_records(
        self, project: ProjectConfig, items: list[dict[str, object]]
    ) -> tuple[PullRequest, ...]:
        records = await self._filter_records(project, items)
        batches = await asyncio.gather(
            *(
                self._fetch_batch(project, tuple(r.number for r in batch), batch)
                for batch in batched(records, self._batch_size)
            )
        )
        return tuple(record for batch in batches for record in batch)

    async def followups(self, project: ProjectConfig, numbers: set[int]) -> tuple[PullRequest, ...]:
        batches = await asyncio.gather(
            *(
                self._fetch_batch(project, batch)
                for batch in batched(sorted(numbers), self._batch_size)
            )
        )
        return tuple(record for batch in batches for record in batch)

    def _fields(self, project: ProjectConfig) -> str:
        return self.fields + (",baseRefOid,changedFiles" if project.include_paths else "")

    async def _fetch_paths(self, key: _PathKey) -> bool:
        count = key.count
        async with self._file_checks:
            try:
                pages = json.loads(
                    await self._run(
                        "gh",
                        "api",
                        "--paginate",
                        "--slurp",
                        f"repos/{key.repo}/pulls/{key.number}/files?per_page=100",
                    )
                )
                if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
                    raise ValueError("expected paginated file arrays")
                files = [file for page in pages for file in page]
                # GitHub caps this endpoint at 3000 files, even with pagination.
                if len(files) != min(count, 3000):
                    raise ValueError(f"incomplete PR file list: expected {count}, got {len(files)}")
                paths = []
                for file in files:
                    if not isinstance(file, dict) or not isinstance(file.get("filename"), str):
                        raise ValueError("invalid PR filename")
                    paths.append(file["filename"])
                    if "previous_filename" in file:
                        if not isinstance(file["previous_filename"], str):
                            raise ValueError("invalid previous PR filename")
                        paths.append(file["previous_filename"])
                if len({file["filename"] for file in files}) != len(files):
                    raise ValueError("duplicate entries in PR file list")
                matches = any(path.startswith(key.paths) for path in paths)
                # One observed match proves inclusion. A capped list cannot
                # prove exclusion because the remaining files are unknown.
                if len(files) < count and not matches:
                    raise ValueError(
                        "PR file list hit GitHub's 3000-file limit without a matching path"
                    )
                return matches
            except (TypeError, ValueError) as error:
                raise GitHubError(f"cannot filter {key.repo}#{key.number}: {error}") from error

    async def _verify_paths(self, keys: tuple[_PathKey, ...]) -> None:
        owner, name = keys[0].repo.split("/", 1)
        fields = " ".join(
            f"pr{key.number}: pullRequest(number: {key.number}) "
            "{ headRefOid baseRefOid changedFiles }"
            for key in keys
        )
        query = """
        query($owner: String!, $name: String!) {
          repository(owner: $owner, name: $name) { FIELDS }
        }
        """.replace("FIELDS", fields)
        async with self._review_checks:
            output = await self._run(
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
            )
        try:
            payload = json.loads(output)
            if payload.get("errors"):
                raise ValueError("GitHub returned path verification errors")
            repo = payload["data"]["repository"]
            for key in keys:
                current = repo[f"pr{key.number}"]
                if type(current["changedFiles"]) is not int or (
                    current["headRefOid"],
                    current["baseRefOid"],
                    current["changedFiles"],
                ) != (key.head, key.base, key.count):
                    raise ValueError(
                        f"#{key.number} PR changed while checking file paths; retry next poll"
                    )
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise GitHubError(f"cannot verify paths for {keys[0].repo}: {error}") from error

    async def _run(self, *command: str) -> str:
        try:
            return await self._run_once(command)
        except _GitHubJSONError:
            # gh caches schema queries across polls. A malformed cached response
            # can fail forever; retry the same read with a private, empty cache.
            with TemporaryDirectory(prefix="review-queue-gh-") as cache:
                env = dict(os.environ, XDG_CACHE_HOME=cache)
                try:
                    return await self._run_once(command, env=env)
                except PullRequestNotFound:
                    raise
                except GitHubError as error:
                    raise GitHubError(f"{error} (fresh GitHub CLI cache retry failed)") from error

    async def _run_once(
        self, command: tuple[str, ...], *, env: dict[str, str] | None = None
    ) -> str:
        label = " ".join(command[:3])
        try:
            code, stdout, stderr = await capture_command(
                *command, env=env, timeout=self.timeout_seconds
            )
        except LauncherTimeout as error:
            raise GitHubError(f"{label}: timed out after {self.timeout_seconds}s") from error
        except (LauncherError, OSError) as error:
            raise GitHubError(f"{label}: {error}") from error
        if code:
            detail = stderr.decode(errors="replace").strip()
            # Only this specific lookup failure proves the PR is absent. Repository,
            # authentication and transport failures must not hide an ambiguous number.
            if command[:3] == ("gh", "pr", "view") and re.fullmatch(
                r"GraphQL: Could not resolve to a PullRequest with the number of [0-9]+\. "
                r"\(repository\.pullRequest\)",
                detail,
            ):
                raise PullRequestNotFound(f"{label}: {detail}")
            error_type = (
                _GitHubJSONError
                if any(
                    marker in detail
                    for marker in ("invalid character ", "unexpected end of JSON input")
                )
                else GitHubError
            )
            raise error_type(f"{label}: {detail or f'exited {code}'}")
        try:
            output = stdout.decode()
            json.loads(output)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise _GitHubJSONError(f"{label}: invalid JSON response: {error}") from error
        return output

    @staticmethod
    def _from_gh(project: ProjectConfig, item: dict[str, object]) -> PullRequest:
        author = item.get("author") or {}
        login = author.get("login") if isinstance(author, dict) else None
        return PullRequest(
            project=project.name,
            repo=project.repo,
            number=int(item["number"]),
            url=str(item["url"]),
            title=str(item["title"]),
            author=str(login or "unknown"),
            head_sha=str(item["headRefOid"]),
            head_ref=str(item["headRefName"]),
            updated_at=str(item["updatedAt"]),
            state=str(item.get("state", "OPEN")),
            is_draft=bool(item.get("isDraft", False)),
        )

    async def list_project(self, project: ProjectConfig) -> GitHubPoll:
        output = await self._run(
            "gh",
            "pr",
            "list",
            "--repo",
            project.repo,
            "--state",
            "open",
            "--search",
            project.query,
            "--limit",
            "1000",
            "--json",
            self._fields(project),
        )
        try:
            payload = json.loads(output)
            if not isinstance(payload, list):
                raise GitHubError("gh pr list returned a non-list payload")
            records = await self._read_records(project, payload)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            raise GitHubError(f"invalid gh pr list response: {error}") from error
        return GitHubPoll(records=records, query_numbers=frozenset(pr.number for pr in records))

    async def view(self, project: ProjectConfig, spec: str | int) -> PullRequest:
        output = await self._run(
            "gh",
            "pr",
            "view",
            str(spec),
            "--repo",
            project.repo,
            "--json",
            self._fields(project),
        )
        try:
            payload = json.loads(output)
            if not isinstance(payload, dict):
                raise TypeError("expected an object")
            return (await self._read_records(project, [payload]))[0]
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            raise GitHubError(f"invalid gh pr view response: {error}") from error
