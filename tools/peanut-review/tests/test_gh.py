"""Tests for the gh CLI wrapper, init --gh-pr, and gh-push / gh-pull.

Stubs out `gh` with a tiny Python shim pointed to via the
`PEANUT_REVIEW_GH_BIN` env var. The shim's behavior (canned response per
argv pattern) is configured per-test via files in a scratch dir.
"""
from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import tempfile
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from peanut_review import gh, gh_push, models
from peanut_review import session as sess
from peanut_review import store
from peanut_review.cli import _session_id_for_pr, main


# ---------------- gh shim ----------------

_SHIM_PY = """#!/usr/bin/env python3
import json, os, sys
shim_dir = os.environ["PEANUT_GH_SHIM_DIR"]
calls_path = os.path.join(shim_dir, "calls.jsonl")
fixtures_path = os.path.join(shim_dir, "fixtures.json")

argv = sys.argv[1:]
stdin = ""
if "--input" in argv and argv[argv.index("--input") + 1] == "-":
    stdin = sys.stdin.read()

with open(calls_path, "a") as f:
    f.write(json.dumps({"argv": argv, "stdin": stdin}) + "\\n")

with open(fixtures_path) as f:
    fixtures = json.load(f)

# Match the most-specific fixture by checking each rule's `match` (a list of
# substrings that must all appear as argv elements).
for fx in fixtures:
    if all(m in argv for m in fx["match"]):
        # Real `gh api` writes the response body to stdout on failures too —
        # mirror that so tests can exercise body-carrying GhErrors.
        sys.stdout.write(fx.get("stdout", ""))
        if fx.get("rc"):
            sys.stderr.write(fx.get("stderr", ""))
            sys.exit(fx["rc"])
        sys.exit(0)

sys.stderr.write(f"shim: no fixture matched argv={argv}\\n")
sys.exit(127)
"""


@pytest.fixture
def gh_shim(tmp_path: Path, monkeypatch):
    """Install a fake `gh` and yield helpers to set fixtures + read calls."""
    shim_dir = tmp_path / "gh-shim"
    shim_dir.mkdir()
    bin_path = shim_dir / "gh"
    bin_path.write_text(_SHIM_PY)
    bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    monkeypatch.setenv("PEANUT_REVIEW_GH_BIN", str(bin_path))
    monkeypatch.setenv("PEANUT_GH_SHIM_DIR", str(shim_dir))

    fixtures_path = shim_dir / "fixtures.json"
    calls_path = shim_dir / "calls.jsonl"
    fixtures_path.write_text("[]")

    class Shim:
        def set_fixtures(self, fxs: list[dict]) -> None:
            fixtures = list(fxs)
            has_reviews = any(
                "repos/acme/foo/pulls/42/reviews" in fx.get("match", [])
                for fx in fixtures
            )
            if not has_reviews:
                fixtures.append({
                    "match": ["api", "repos/acme/foo/pulls/42/reviews"],
                    "stdout": "[]",
                })
            has_review_threads = any(
                "graphql" in fx.get("match", [])
                for fx in fixtures
            )
            if not has_review_threads:
                fixtures.append({
                    "match": ["api", "graphql"],
                    "stdout": json.dumps({
                        "data": {
                            "repository": {
                                "pullRequest": {
                                    "reviewThreads": {
                                        "nodes": [],
                                        "pageInfo": {
                                            "hasNextPage": False,
                                            "endCursor": None,
                                        },
                                    },
                                },
                            },
                        },
                    }),
                })
            fixtures_path.write_text(json.dumps(fixtures))

        def calls(self) -> list[dict]:
            if not calls_path.exists():
                return []
            return [json.loads(line) for line in calls_path.read_text().splitlines() if line]

    return Shim()


# ---------------- parse_pr_spec ----------------


@pytest.mark.parametrize("spec,expect", [
    ("acme/foo#42", ("acme/foo", 42)),
    ("acme/foo/pull/42", ("acme/foo", 42)),
    ("https://github.com/acme/foo/pull/42", ("acme/foo", 42)),
    ("https://github.com/acme/foo/pull/42/", ("acme/foo", 42)),
])
def test_parse_pr_spec_accepts_common_forms(spec, expect):
    assert gh.parse_pr_spec(spec) == expect


@pytest.mark.parametrize("bad", [
    "acme/foo",         # no number
    "acme#42",          # no repo
    "/foo#42",          # missing owner
    "acme/foo#abc",     # non-numeric
    "",
])
def test_parse_pr_spec_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        gh.parse_pr_spec(bad)


def test_resolve_pr_spec_accepts_full_spec_without_gh(gh_shim):
    assert gh.resolve_pr_spec("acme/foo#42") == ("acme/foo", 42)
    assert gh_shim.calls() == []


def test_resolve_pr_spec_uses_gh_for_bare_number(gh_shim, tmp_path):
    gh_shim.set_fixtures([{
        "match": ["pr", "view", "42", "url"],
        "stdout": json.dumps({"url": "https://github.com/acme/foo/pull/42"}),
    }])
    assert gh.resolve_pr_spec("42", workspace=str(tmp_path)) == ("acme/foo", 42)
    [call] = gh_shim.calls()
    assert call["argv"] == ["pr", "view", "42", "--json", "url"]


def test_resolve_pr_spec_falls_back_to_repo_view(gh_shim, tmp_path):
    gh_shim.set_fixtures([
        {
            "match": ["pr", "view", "42", "--repo", "acme/foo"],
            "stdout": json.dumps({"url": "https://github.com/acme/foo/pull/42"}),
        },
        {
            "match": ["pr", "view", "42", "url"],
            "rc": 1,
            "stderr": "not on a PR branch",
        },
        {
            "match": ["repo", "view", "nameWithOwner"],
            "stdout": json.dumps({"nameWithOwner": "acme/foo"}),
        },
    ])
    assert gh.resolve_pr_spec("42", workspace=str(tmp_path)) == ("acme/foo", 42)
    calls = gh_shim.calls()
    assert calls[1]["argv"] == ["repo", "view", "--json", "nameWithOwner"]
    assert calls[2]["argv"] == [
        "pr", "view", "42", "--repo", "acme/foo", "--json", "url",
    ]


# ---------------- fetch_pr_info ----------------


@pytest.mark.parametrize("body", [None, "", "## Intent\n\nPreserve `$PATH` and $(echo test).\n"])
def test_fetch_pr_info_parses_gh_view_output(gh_shim, body):
    gh_shim.set_fixtures([{
        "match": ["pr", "view", "42"],
        "stdout": json.dumps({
            "number": 42,
            "headRefOid": "abc123",
            "baseRefOid": "def456",
            "headRefName": "feature/add-it",
            "url": "https://github.com/acme/foo/pull/42",
            "title": "Add a feature",
            "body": body,
        }),
    }])
    info = gh.fetch_pr_info("acme/foo", 42)
    assert info.repo == "acme/foo"
    assert info.number == 42
    assert info.head_sha == "abc123"
    assert info.base_sha == "def456"
    assert info.title == "Add a feature"
    assert info.head_ref_name == "feature/add-it"
    assert info.body == (body or "")
    [call] = gh_shim.calls()
    assert "body" in call["argv"][call["argv"].index("--json") + 1].split(",")


def test_fetch_pr_info_propagates_gh_errors(gh_shim):
    gh_shim.set_fixtures([{
        "match": ["pr", "view"],
        "rc": 1,
        "stderr": "could not find pull request",
    }])
    with pytest.raises(gh.GhError) as ei:
        gh.fetch_pr_info("acme/foo", 99)
    assert "could not find" in ei.value.stderr


def test_session_id_for_pr_uses_repo_change_title_convention():
    assert (
        _session_id_for_pr("acme/foo", 42, "user/feature/Add a thing")
        == "foo-user-feature-add-a-thing"
    )
    assert _session_id_for_pr("acme/foo", 42, "!!!") == "foo-pr-42"


# ---------------- post helpers ----------------


def test_post_review_comment_sends_json_via_stdin(gh_shim):
    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/comments", "-X", "POST"],
        "stdout": json.dumps({"id": 123, "html_url": "https://example/c/123"}),
    }])
    resp = gh.post_review_comment(
        "acme/foo", 42,
        body="bad take", commit_id="abc123",
        path="src/x.py", line=10,
    )
    assert resp["id"] == 123
    [call] = gh_shim.calls()
    payload = json.loads(call["stdin"])
    assert payload["body"] == "bad take"
    assert payload["commit_id"] == "abc123"
    assert payload["path"] == "src/x.py"
    assert payload["line"] == 10
    assert payload["side"] == "RIGHT"
    assert "start_line" not in payload  # single-line, no range


def test_post_review_comment_with_range_includes_start_line(gh_shim):
    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/comments"],
        "stdout": json.dumps({"id": 124, "html_url": ""}),
    }])
    gh.post_review_comment(
        "acme/foo", 42, body="b", commit_id="abc",
        path="x.py", line=20, start_line=15,
    )
    [call] = gh_shim.calls()
    payload = json.loads(call["stdin"])
    assert payload["start_line"] == 15
    assert payload["start_side"] == "RIGHT"


def test_post_issue_comment_routes_to_issues_endpoint(gh_shim):
    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/issues/42/comments", "-X", "POST"],
        "stdout": json.dumps({"id": 999, "html_url": "https://example/i/999"}),
    }])
    resp = gh.post_issue_comment("acme/foo", 42, body="overall lgtm")
    assert resp["id"] == 999
    [call] = gh_shim.calls()
    payload = json.loads(call["stdin"])
    assert payload == {"body": "overall lgtm"}


def test_post_pr_review_can_batch_inline_comments(gh_shim):
    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/reviews", "-X", "POST"],
        "stdout": json.dumps({"id": 300, "html_url": "https://example/r/300"}),
    }])
    resp = gh.post_pr_review(
        "acme/foo", 42,
        event="COMMENT",
        body="overall",
        commit_id="abc",
        comments=[{
            "path": "src/x.py",
            "line": 10,
            "side": "RIGHT",
            "body": "anchored",
        }],
    )
    assert resp["id"] == 300
    [call] = gh_shim.calls()
    payload = json.loads(call["stdin"])
    assert payload == {
        "event": "COMMENT",
        "body": "overall",
        "commit_id": "abc",
        "comments": [{
            "path": "src/x.py",
            "line": 10,
            "side": "RIGHT",
            "body": "anchored",
        }],
    }


# ---------------- fetch_*_comments paginated ----------------


def test_fetch_review_comments_concatenates_paginated_arrays(gh_shim):
    # gh api --paginate emits sequential JSON arrays back-to-back ([{...}][{...}]);
    # the wrapper must merge them into one list.
    p1 = json.dumps([{"id": 1, "body": "a"}])
    p2 = json.dumps([{"id": 2, "body": "b"}])
    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/comments", "--paginate"],
        "stdout": p1 + p2,
    }])
    out = gh.fetch_review_comments("acme/foo", 42)
    assert [c["id"] for c in out] == [1, 2]


def test_fetch_review_comments_handles_empty(gh_shim):
    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/comments"],
        "stdout": "",
    }])
    assert gh.fetch_review_comments("acme/foo", 42) == []


def test_fetch_pr_reviews_concatenates_paginated_arrays(gh_shim):
    p1 = json.dumps([{"id": 10, "body": "summary"}])
    p2 = json.dumps([{"id": 11, "body": "lgtm"}])
    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/reviews", "--paginate"],
        "stdout": p1 + p2,
    }])
    out = gh.fetch_pr_reviews("acme/foo", 42)
    assert [c["id"] for c in out] == [10, 11]


def test_fetch_pr_review_comments_scopes_to_one_review(gh_shim):
    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/reviews/300/comments"],
        "stdout": json.dumps([{"id": 100, "body": "anchored"}]),
    }])
    out = gh.fetch_pr_review_comments("acme/foo", 42, "300")
    assert out == [{"id": 100, "body": "anchored"}]


def test_fetch_review_thread_resolutions_uses_graphql(gh_shim):
    gh_shim.set_fixtures([{
        "match": ["api", "graphql"],
        "stdout": json.dumps({
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {
                            "nodes": [{
                                "isResolved": True,
                                "resolvedBy": {"login": "octocat"},
                                "comments": {
                                    "nodes": [
                                        {"databaseId": 100},
                                        {"databaseId": 101},
                                    ],
                                },
                            }],
                            "pageInfo": {
                                "hasNextPage": False,
                                "endCursor": None,
                            },
                        },
                    },
                },
            },
        }),
    }])

    out = gh.fetch_review_thread_resolutions("acme/foo", 42)

    assert out == [{
        "comment_ids": ["100", "101"],
        "resolved": True,
        "resolved_by": "octocat",
    }]
    [call] = gh_shim.calls()
    assert call["argv"] == ["api", "graphql", "-X", "POST", "--input", "-"]
    payload = json.loads(call["stdin"])
    assert payload["variables"]["owner"] == "acme"
    assert payload["variables"]["name"] == "foo"
    assert payload["variables"]["number"] == 42


# ---------------- init --gh-pr ----------------


def _stage_workspace(tmp_path: Path) -> str:
    """Create a tiny git repo with one committed file and one diff line."""
    import subprocess
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    subprocess.run(["git", "commit", "--allow-empty", "-m", "base", "-q"],
                   cwd=ws, check=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    (ws / "foo.py").write_text("a\nb\nc\n")
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-m", "topic", "-q"], cwd=ws, check=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})
    return str(ws)


def test_init_with_gh_pr_stamps_metadata_and_uses_pr_shas(gh_shim, tmp_path):
    ws = _stage_workspace(tmp_path)
    import subprocess
    head = subprocess.run(["git", "-C", ws, "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    base = subprocess.run(["git", "-C", ws, "rev-parse", "HEAD~"],
                          capture_output=True, text=True, check=True).stdout.strip()

    gh_shim.set_fixtures([{
        "match": ["pr", "view", "42"],
        "stdout": json.dumps({
            "number": 42,
            "headRefOid": head,
            "baseRefOid": base,
            "headRefName": "feature/add-it",
            "url": "https://github.com/acme/foo/pull/42",
            "title": "Add a feature",
        }),
    }])

    sd = str(tmp_path / "sess")
    rc = main([
        "--session", sd, "init",
        "--workspace", ws,
        "--gh-pr", "acme/foo#42",
        "--agents", json.dumps([
            {"name": "vera", "model": "opus", "persona": "vera.md"},
            {"name": "Curator", "model": "gpt-5.5-high", "role": "curator"},
        ]),
    ])
    assert rc == 0

    s = sess.load_session(sd)
    assert s.id == "foo-feature-add-it"  # auto-defaulted from PR branch
    assert s.github is not None
    assert s.github.repo == "acme/foo"
    assert s.github.number == 42
    assert s.github.head_sha == head
    assert s.github.base_sha == base
    assert s.github.head_ref_name == "feature/add-it"
    assert s.base_ref == base   # defaulted from PR
    assert s.topic_ref == head  # defaulted from PR
    assert [(a.name, a.model, a.role) for a in sess.curator_agents(s)] == [
        ("Curator", "gpt-5.5-high", "curator"),
    ]


def test_init_id_overrides_auto_default(gh_shim, tmp_path):
    ws = _stage_workspace(tmp_path)
    import subprocess
    head = subprocess.run(["git", "-C", ws, "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    base = subprocess.run(["git", "-C", ws, "rev-parse", "HEAD~"],
                          capture_output=True, text=True, check=True).stdout.strip()

    gh_shim.set_fixtures([{
        "match": ["pr", "view"],
        "stdout": json.dumps({
            "number": 42, "headRefOid": head, "baseRefOid": base,
            "headRefName": "feature/add-it",
            "url": "u", "title": "t",
        }),
    }])

    sd = str(tmp_path / "sess")
    rc = main([
        "--session", sd, "init",
        "--workspace", ws,
        "--gh-pr", "acme/foo#42",
        "--agents", json.dumps([
            {"name": "vera", "model": "opus", "persona": "vera.md"},
            {"name": "Curator", "model": "gpt-5.5-high", "role": "curator"},
        ]),
        "--id", "my-review",
    ])
    assert rc == 0
    assert sess.load_session(sd).id == "my-review"


def test_sync_pr_updates_pinned_snapshot_and_stales_comments(gh_shim, tmp_path):
    ws = _stage_workspace(tmp_path)
    base = subprocess.run(
        ["git", "-C", ws, "rev-parse", "HEAD~"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    old_head = subprocess.run(
        ["git", "-C", ws, "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()

    sd = str(tmp_path / "session")
    sess.create_session(
        workspace=ws,
        base_ref=base,
        topic_ref=old_head,
        session_dir=sd,
        github=models.GitHubPR(
            repo="acme/foo", number=42, url="https://github.com/acme/foo/pull/42",
            head_sha=old_head, base_sha=base, title="Old title",
        ),
    )
    store.append_comment(sd, models.Comment(
        author="vera", file="foo.py", line=2, body="check this",
        head_sha=old_head,
    ))

    Path(ws, "foo.py").write_text("a\nb\nc\nd\n")
    subprocess.run(
        ["git", "-C", ws, "commit", "-q", "-am", "updated topic"],
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
        },
    )
    new_head = subprocess.run(
        ["git", "-C", ws, "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    gh_shim.set_fixtures([{
        "match": ["pr", "view", "42"],
        "stdout": json.dumps({
            "number": 42,
            "headRefOid": new_head,
            "baseRefOid": base,
            "headRefName": "feature/add-it",
            "url": "https://github.com/acme/foo/pull/42",
            "title": "Updated title",
        }),
    }])

    rc = main(["--session", sd, "sync-pr"])

    assert rc == 0
    synced = sess.load_session(sd)
    assert synced.base_ref == base
    assert synced.topic_ref == new_head
    assert synced.current_head == new_head
    assert synced.diff_commands == [f"git diff {base}...{new_head}"]
    assert synced.github is not None
    assert synced.github.head_sha == new_head
    assert synced.github.title == "Updated title"
    assert store.read_all_comments(sd)[0].stale is True


@pytest.mark.parametrize("pin_existing_snapshot", [False, True])
def test_start_reuse_syncs_snapshot_before_pulling_comments(
    tmp_path, pin_existing_snapshot,
):
    ws = _stage_workspace(tmp_path)
    base = subprocess.check_output(
        ["git", "-C", ws, "rev-parse", "HEAD~"], text=True,
    ).strip()
    old_head = subprocess.check_output(
        ["git", "-C", ws, "rev-parse", "HEAD"], text=True,
    ).strip()
    review_root = tmp_path / "reviews"
    sd = review_root / "foo-feature-add-it"
    agents = [
        {"name": "vera", "model": "opus", "persona": "vera.md"},
        {"name": "Curator", "model": "gpt", "role": "curator"},
    ]
    sess.create_session(
        workspace=str(tmp_path),
        repo_relative="ws",
        base_ref=base,
        topic_ref=old_head,
        agents=agents,
        session_dir=str(sd),
        session_id="foo-feature-add-it",
        github=models.GitHubPR(
            repo="acme/foo", number=42,
            head_sha=old_head, base_sha=base,
        ),
        include_curator=True,
    )
    stale_session = sess.load_session(sd)
    stale_session.workspace = str(tmp_path / "previous-review-workspace")
    stale_session.repo_relative = "old-repo"
    sess.save_session(sd, stale_session)
    config = tmp_path / ".peanut-review.json"
    config.write_text(json.dumps({
        "reviewRoot": str(review_root),
        "workspaceRoot": str(tmp_path),
        "repoRelative": "ws",
        "agents": agents,
    }))

    Path(ws, "foo.py").write_text("a\nb\nc\nd\n")
    subprocess.run(
        ["git", "-C", ws, "commit", "-q", "-am", "new head"],
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
        },
    )
    new_head = subprocess.check_output(
        ["git", "-C", ws, "rev-parse", "HEAD"], text=True,
    ).strip()
    pr_info = gh.PRInfo(
        repo="acme/foo", number=42,
        url="https://github.com/acme/foo/pull/42",
        title="Add a feature", head_sha=new_head, base_sha=base,
        head_ref_name="feature/add-it",
    )
    pull_result = MagicMock()
    pull_result.summary.return_value = "Pulled 0 comments."

    with (
        patch("peanut_review.gh.resolve_pr_spec", return_value=("acme/foo", 42)),
        patch("peanut_review.gh.fetch_pr_info", return_value=pr_info),
        patch("peanut_review.gh_pull.pull_comments", return_value=pull_result) as pull,
    ):
        args = [
            "start", "acme/foo#42", "--config", str(config),
            "--reuse", "--sync", "--no-launch",
        ]
        if pin_existing_snapshot:
            args.extend(["--base", base, "--topic", old_head])
        rc = main(args)

    assert rc == 0
    synced = sess.load_session(sd)
    expected_head = old_head if pin_existing_snapshot else new_head
    assert synced.current_head == expected_head
    assert synced.workspace == str(tmp_path)
    assert synced.repo_relative == "ws"
    assert synced.github is not None
    assert synced.github.head_sha == expected_head
    pulled_session = pull.call_args.args[1]
    assert pulled_session.current_head == expected_head
    assert pulled_session.workspace == str(tmp_path)
    assert pulled_session.repo_relative == "ws"


def test_start_new_session_preserves_explicit_snapshot(tmp_path):
    ws = _stage_workspace(tmp_path)
    base = subprocess.check_output(
        ["git", "-C", ws, "rev-parse", "HEAD~"], text=True,
    ).strip()
    pinned_head = subprocess.check_output(
        ["git", "-C", ws, "rev-parse", "HEAD"], text=True,
    ).strip()
    Path(ws, "foo.py").write_text("a\nb\nc\nd\n")
    subprocess.run(
        ["git", "-C", ws, "commit", "-q", "-am", "later head"],
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
        },
    )
    later_head = subprocess.check_output(
        ["git", "-C", ws, "rev-parse", "HEAD"], text=True,
    ).strip()
    review_root = tmp_path / "reviews"
    agents = [
        {"name": "vera", "model": "opus", "persona": "vera.md"},
        {"name": "Curator", "model": "gpt", "role": "curator"},
    ]
    config = tmp_path / ".peanut-review.json"
    config.write_text(json.dumps({
        "reviewRoot": str(review_root),
        "workspaceRoot": str(tmp_path),
        "repoRelative": "ws",
        "agents": agents,
    }))
    pr_info = gh.PRInfo(
        repo="acme/foo", number=42,
        url="https://github.com/acme/foo/pull/42",
        title="Add a feature", head_sha=later_head, base_sha=base,
        head_ref_name="feature/add-it",
    )
    pull_result = MagicMock()
    pull_result.summary.return_value = "Pulled 0 comments."

    with (
        patch("peanut_review.gh.resolve_pr_spec", return_value=("acme/foo", 42)),
        patch("peanut_review.gh.fetch_pr_info", return_value=pr_info),
        patch("peanut_review.gh_pull.pull_comments", return_value=pull_result),
    ):
        rc = main([
            "start", "acme/foo#42", "--config", str(config),
            "--base", base, "--topic", pinned_head, "--no-launch",
        ])

    assert rc == 0
    created = sess.load_session(review_root / "foo-feature-add-it")
    assert created.base_ref == base
    assert created.current_head == pinned_head
    assert created.github is not None
    assert created.github.base_sha == base
    assert created.github.head_sha == pinned_head


def test_init_id_rejects_reserved_route_and_bad_chars(tmp_path):
    ws = _stage_workspace(tmp_path)
    err = io.StringIO()
    with redirect_stderr(err):
        rc = main(["--session", str(tmp_path / "s1"), "init",
                   "--workspace", ws, "--id", "api"])
    assert rc == 1
    assert "reserved" in err.getvalue()

    err = io.StringIO()
    with redirect_stderr(err):
        rc = main(["--session", str(tmp_path / "s2"), "init",
                   "--workspace", ws, "--id", "has/slash"])
    assert rc == 1
    assert "invalid session id" in err.getvalue()


def test_start_from_project_config_with_bare_pr_number(gh_shim, tmp_path):
    from peanut_review import launch

    description = "## Motivation\n\nPreserve `bits` and ${SESSION}.\n\n- Tests: café ✓\n"
    ws = _stage_workspace(tmp_path)
    import subprocess
    head = subprocess.run(["git", "-C", ws, "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()
    base = subprocess.run(["git", "-C", ws, "rev-parse", "HEAD~"],
                          capture_output=True, text=True, check=True).stdout.strip()

    config_path = tmp_path / ".peanut-review.json"
    review_root = tmp_path / "reviews"
    config_path.write_text(json.dumps({
        "reviewRoot": str(review_root),
        "workspaceRoot": str(tmp_path),
        "repoRelative": "ws",
        "reviewAgentTimeoutSeconds": 77,
        "agents": [
            {"name": "vera", "model": "opus", "persona": "vera.md"},
            {"name": "irene", "model": "gpt", "persona": "irene.md", "runner": "opencode"},
            {
                "name": "Curator", "model": "gpt-5.5-high",
                "role": "curator",
            },
        ],
    }))

    fixtures = [
        {
            "match": ["pr", "view", "42", "url"],
            "stdout": json.dumps({"url": "https://github.com/acme/foo/pull/42"}),
        },
        {
            "match": ["pr", "view", "42", "number,headRefOid,baseRefOid,headRefName,url,title,body"],
            "stdout": json.dumps({
                "number": 42,
                "headRefOid": head,
                "baseRefOid": base,
                "headRefName": "feature/add-it",
                "url": "https://github.com/acme/foo/pull/42",
                "title": "Add a feature",
                "body": description,
            }),
        },
        {
            "match": ["api", "repos/acme/foo/pulls/42/comments"],
            "stdout": json.dumps([{
                "id": 100,
                "user": {"login": "octocat"},
                "path": "foo.py",
                "line": 2,
                "body": "anchored from github",
                "html_url": "https://h/c/100",
                "commit_id": head,
            }]),
        },
        {
            "match": ["api", "repos/acme/foo/issues/42/comments"],
            "stdout": json.dumps([{
                "id": 200,
                "user": {"login": "ghost"},
                "body": "global from github",
                "html_url": "https://h/i/200",
            }]),
        },
    ]
    gh_shim.set_fixtures(fixtures)

    rc = main(["start", "42", "--config", str(config_path), "--no-launch"])
    assert rc == 0

    sd = review_root / "foo-feature-add-it"
    s = sess.load_session(sd)
    assert s.workspace == str(tmp_path)
    assert s.repo_relative == "ws"
    assert sess.repo_path(s) == ws
    assert s.timeout == 77
    assert s.github is not None
    assert s.github.repo == "acme/foo"
    assert s.github.number == 42
    assert s.github.body == description
    assert [a.name for a in sess.reviewer_agents(s)] == ["vera", "irene"]
    assert s.agents[1].runner == "opencode"
    assert [(a.name, a.role, a.model, a.runner) for a in sess.curator_agents(s)] == [
        ("Curator", "curator", "gpt-5.5-high", "cursor"),
    ]

    comments = {c.external_id: c for c in store.read_all_comments(sd)}
    assert set(comments) == {"100", "200"}
    assert comments["100"].author == "gh:octocat"
    assert comments["100"].file == "foo.py"
    assert comments["100"].line == 2
    assert comments["200"].author == "gh:ghost"
    assert comments["200"].file == ""

    for prompt in launch.render_all_prompts(sd).values():
        text = prompt.read_text()
        assert "Title: Add a feature" in text
        assert "URL: https://github.com/acme/foo/pull/42" in text
        assert description in text

    # The review-pr.sh reuse path must refresh body-only edits, even when the
    # pinned commit is unchanged, including when the author clears the body.
    for updated_description in ["Updated motivation\n\n```sh\necho $PATH\n```\n", ""]:
        pr_data = json.loads(fixtures[1]["stdout"])
        pr_data["body"] = updated_description
        fixtures[1]["stdout"] = json.dumps(pr_data)
        gh_shim.set_fixtures(fixtures)
        assert main([
            "start", "42", "--config", str(config_path),
            "--reuse", "--sync", "--no-launch",
        ]) == 0
        synced = sess.load_session(sd)
        assert synced.github.body == updated_description
        assert synced.current_head == head
        assert all(not c.stale for c in store.read_all_comments(sd))
        for prompt in launch.render_all_prompts(sd).values():
            text = prompt.read_text()
            assert description not in text
            assert (updated_description or "(The PR has no description.)") in text


def test_start_requires_curator_agent_in_project_config(tmp_path):
    _stage_workspace(tmp_path)
    config_path = tmp_path / ".peanut-review.json"
    config_path.write_text(json.dumps({
        "reviewRoot": str(tmp_path / "reviews"),
        "workspaceRoot": str(tmp_path),
        "repoRelative": "ws",
        "agents": [
            {"name": "vera", "model": "opus", "persona": "vera.md"},
        ],
    }))

    err = io.StringIO()
    with redirect_stderr(err):
        rc = main(["start", "42", "--config", str(config_path), "--no-launch"])

    assert rc == 1
    assert "curator agent is not configured" in err.getvalue()


# ---------------- gh-push ----------------


def _make_gh_session(tmp_path: Path) -> str:
    """Build a session with .github populated, no real gh fetch involved."""
    sd = tmp_path / "sess"
    (sd / "comments").mkdir(parents=True)
    (sd / "signals").mkdir()
    s = models.Session(
        id="acme-foo-pr-42",
        workspace=str(tmp_path),
        base_ref="def", topic_ref="abc",
        original_head="abc", current_head="abc",
        github=models.GitHubPR(
            repo="acme/foo", number=42, url="u",
            head_sha="abc", base_sha="def", title="t",
        ),
    )
    sess.save_session(sd, s)
    return str(sd)


def _make_gh_git_session(tmp_path: Path) -> str:
    """Build a GitHub-backed session whose diff has a narrow review hunk."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    src = repo / "src"
    src.mkdir()
    lines = [f"value_{i:02d} = {i}\n" for i in range(1, 81)]
    (src / "x.py").write_text("".join(lines))
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "base"], check=True)
    base = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        text=True,
    ).strip()
    lines[39] = "value_40 = 'changed'\n"
    (src / "x.py").write_text("".join(lines))
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "topic"], check=True)
    head = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        text=True,
    ).strip()

    sd = tmp_path / "sess"
    (sd / "comments").mkdir(parents=True)
    (sd / "signals").mkdir()
    s = models.Session(
        id="acme-foo-pr-42",
        workspace=str(repo),
        base_ref=base,
        topic_ref=head,
        original_head=head,
        current_head=head,
        github=models.GitHubPR(
            repo="acme/foo", number=42, url="u",
            head_sha=head, base_sha=base, title="t",
        ),
    )
    sess.save_session(sd, s)
    return str(sd)


def _review_post_fixture(review_id: int = 300) -> dict:
    return {
        "match": ["api", "repos/acme/foo/pulls/42/reviews", "-X", "POST"],
        "stdout": json.dumps({
            "id": review_id,
            "html_url": f"https://h/r/{review_id}",
        }),
    }


def _review_comments_fixture(review_id: int, comments: list[dict]) -> dict:
    return {
        "match": [
            "api",
            f"repos/acme/foo/pulls/42/reviews/{review_id}/comments",
        ],
        "stdout": json.dumps(comments),
    }


def _review_comment_raw(
    ext_id: int,
    *,
    body: str,
    path: str = "src/x.py",
    line: int = 10,
    html_url: str | None = None,
    start_line: int | None = None,
) -> dict:
    raw = {
        "id": ext_id,
        "path": path,
        "line": line,
        "body": body,
        "html_url": html_url if html_url is not None else f"https://h/c/{ext_id}",
    }
    if start_line is not None:
        raw["start_line"] = start_line
    return raw


def test_gh_push_anchored_and_global(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="vera", file="src/x.py", line=10, body="anchored",
    ))
    store.append_comment(sd, models.Comment(
        author="felix", file="", line=0, body="global",
    ))

    gh_shim.set_fixtures([
        _review_post_fixture(300),
        _review_comments_fixture(300, [
            _review_comment_raw(100, body="anchored", html_url="https://h/c/100"),
        ]),
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-push"])
    assert rc == 0
    assert "Pushed 2" in out.getvalue()

    # Both comments should now carry external_id + url + synced_body.
    cs = {c.body: c for c in store.read_all_comments(sd)}
    assert cs["anchored"].external_id == "100"
    assert cs["anchored"].external_url == "https://h/c/100"
    assert cs["anchored"].external_synced_body == "anchored"
    assert cs["global"].deleted is False
    assert cs["global"].deleted_by is None
    assert cs["global"].external_source == "github-review"
    assert cs["global"].external_id == "300"
    assert cs["global"].external_url == "https://h/r/300"
    assert cs["global"].external_synced_body == "global"
    assert sess.load_session(sd).last_github_push_at is not None

    review_posts = [
        c for c in gh_shim.calls()
        if c["argv"][:4] == ["api", "repos/acme/foo/pulls/42/reviews", "-X", "POST"]
    ]
    assert len(review_posts) == 1
    payload = json.loads(review_posts[0]["stdin"])
    assert payload["event"] == "COMMENT"
    assert payload["body"] == "global"
    assert payload["commit_id"] == "abc"
    assert payload["comments"] == [{
        "body": "anchored",
        "path": "src/x.py",
        "line": 10,
        "side": "RIGHT",
    }]
    assert not any(
        any("issues/42/comments" in arg for arg in c["argv"])
        for c in gh_shim.calls()
    )


def test_gh_push_concats_global_comments_and_preserves_individuals(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="vera", file="", line=0, body="first overall",
    ))
    store.append_comment(sd, models.Comment(
        author="felix", file="", line=0, body="second overall",
    ))

    gh_shim.set_fixtures([_review_post_fixture(300)])

    rc = main(["--session", sd, "gh-push"])
    assert rc == 0

    [call] = gh_shim.calls()
    payload = json.loads(call["stdin"])
    assert payload == {
        "event": "COMMENT",
        "body": "first overall\n\nsecond overall",
    }

    comments = store.read_all_comments(sd)
    assert [c.deleted for c in comments] == [False, False]
    assert [c.external_source for c in comments] == [
        "github-review", "github-review",
    ]
    assert [c.external_id for c in comments] == ["300", "300"]
    assert [c.external_synced_body for c in comments] == [
        payload["body"], payload["body"],
    ]
    assert len(store.filter_comments(comments)) == 2
    assert gh_push.plan_push(comments).total == 0

    # Pulling the aggregate review back must not replace either local
    # component with the combined body or import a third global comment.
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/comments"], "stdout": "[]"},
        {"match": ["api", "repos/acme/foo/issues/42/comments"], "stdout": "[]"},
        {
            "match": ["api", "repos/acme/foo/pulls/42/reviews"],
            "stdout": json.dumps([{
                "id": 300,
                "user": {"login": "jakub"},
                "body": payload["body"],
                "state": "COMMENTED",
                "html_url": "https://h/r/300",
                "submitted_at": "2026-08-22T18:00:00Z",
            }]),
        },
    ])
    assert main(["--session", sd, "gh-pull"]) == 0
    comments = store.read_all_comments(sd)
    assert [c.body for c in comments] == ["first overall", "second overall"]
    assert [c.external_id for c in comments] == ["300", "300"]


def test_gh_push_promotes_unreviewable_anchor_to_global(gh_shim, tmp_path):
    sd = _make_gh_git_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="vera", file="src/x.py", line=1, body="far from the hunk",
    ))

    gh_shim.set_fixtures([
        _review_post_fixture(300),
        {"match": ["api", "repos/acme/foo/pulls/42/files?per_page=100"],
         "stdout": json.dumps([{"filename": "src/x.py", "patch": "available"}])},
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-push"])
    assert rc == 0
    assert "promoted 1 to global" in out.getvalue()

    [call] = [c for c in gh_shim.calls() if "POST" in c["argv"]]
    payload = json.loads(call["stdin"])
    assert payload == {
        "event": "COMMENT",
        "body": "Original anchor: `src/x.py:1`\n\nfar from the hunk",
    }

    [stored] = store.read_all_comments(sd)
    assert stored.deleted is False
    assert stored.deleted_by is None
    assert stored.external_source == "github-review"
    assert stored.external_id == "300"
    assert stored.external_synced_body == payload["body"]


@pytest.mark.parametrize("patch_data", [{}, {"patch": None}, {"patch": ""}])
def test_gh_push_promotes_anchor_when_github_omits_patch(gh_shim, tmp_path, patch_data):
    sd = _make_gh_git_session(tmp_path)
    comment = models.Comment(
        author="vera", file="src/x.py", line=40, body="finding on changed line",
    )
    store.append_comment(sd, comment)
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/files?per_page=100"],
         "stdout": json.dumps([{"filename": "src/x.py", **patch_data}])},
        _review_post_fixture(300),
    ])

    assert main(["--session", sd, "gh-push", "--dry-run"]) == 0
    [stored] = store.read_all_comments(sd)
    assert stored.external_id is None
    assert stored.file == "src/x.py"
    assert not any("POST" in call["argv"] for call in gh_shim.calls())

    assert main(["--session", sd, "gh-push"]) == 0
    [call] = [c for c in gh_shim.calls() if "POST" in c["argv"]]
    assert json.loads(call["stdin"]) == {
        "event": "COMMENT",
        "body": "Original anchor: `src/x.py:40`\n\nfinding on changed line",
    }
    [stored] = store.read_all_comments(sd)
    assert stored.id == comment.id
    assert stored.external_id == "300"


def test_github_patch_check_preserves_local_hunk_validation(gh_shim, tmp_path):
    sd = _make_gh_git_session(tmp_path)
    session = sess.load_session(sd)
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/files?per_page=100"],
         "stdout": json.dumps([{"filename": "src/x.py", "patch": "available"}])},
    ])
    index = gh_push.build_review_anchor_index(
        session.workspace, session.base_ref, session.topic_ref, github=session.github,
    )
    assert index.can_anchor(models.Comment(author="vera", file="src/x.py", line=40, body="ok"))
    assert not index.can_anchor(models.Comment(author="vera", file="src/x.py", line=1, body="outside"))
    [call] = gh_shim.calls()
    assert "--paginate" in call["argv"]


def test_fetch_pr_files_includes_later_pages(gh_shim):
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/files?per_page=100"],
         "stdout": '[{"filename":"first","patch":"available"}][{"filename":"large"}]'},
    ])
    assert gh.fetch_pr_files("acme/foo", 42) == [
        {"filename": "first", "patch": "available"}, {"filename": "large"},
    ]


def test_patch_lookup_failure_retains_local_anchor_validation(gh_shim, tmp_path):
    sd = _make_gh_git_session(tmp_path)
    session = sess.load_session(sd)
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/files?per_page=100"],
         "rc": 1, "stderr": "GitHub unavailable"},
    ])
    index = gh_push.build_review_anchor_index(
        session.workspace, session.base_ref, session.topic_ref, github=session.github,
    )
    assert "GitHub unavailable" in index.error
    assert index.can_anchor(models.Comment(author="vera", file="src/x.py", line=40, body="ok"))
    assert not index.can_anchor(models.Comment(author="vera", file="src/x.py", line=1, body="outside"))


def test_rejected_review_is_logged_and_comments_remain_pending(gh_shim, tmp_path, caplog):
    sd = _make_gh_session(tmp_path)
    comment = models.Comment(author="vera", file="src/x.py", line=7, body="finding")
    store.append_comment(sd, comment)
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/reviews", "-X", "POST"],
         "rc": 1, "stderr": "Validation Failed (HTTP 422)",
         "stdout": json.dumps({"errors": [{"field": "line", "code": "invalid"}]})},
    ])
    assert main(["--session", sd, "gh-push"]) == 1
    assert "acme/foo#42" in caplog.text
    assert comment.id in caplog.text
    assert '"field":"line"' in caplog.text
    [stored] = store.read_all_comments(sd)
    assert stored.external_id is None
    assert not stored.deleted


def test_gh_push_global_approval_posts_pr_review(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="felix", file="", line=0, body="lgtm",
        category=models.CommentCategory.APPROVE.value,
    ))

    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/reviews", "-X", "POST"],
        "stdout": json.dumps({
            "id": 300,
            "html_url": "https://h/r/300",
        }),
    }])

    rc = main(["--session", sd, "gh-push"])
    assert rc == 0
    [call] = gh_shim.calls()
    assert call["argv"][:4] == ["api", "repos/acme/foo/pulls/42/reviews", "-X", "POST"]
    assert json.loads(call["stdin"]) == {"event": "APPROVE", "body": "lgtm"}

    [stored] = store.read_all_comments(sd)
    assert stored.external_source == "github-review"
    assert stored.external_id == "300"
    assert stored.deleted is False
    assert stored.deleted_by is None


def test_gh_push_global_request_changes_posts_blocking_review(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="felix", file="", line=0, body="fix the tests",
        category=models.CommentCategory.REQUEST_CHANGES.value,
    ))

    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/reviews", "-X", "POST"],
        "stdout": json.dumps({"id": 301, "html_url": "https://h/r/301"}),
    }])

    rc = main(["--session", sd, "gh-push"])
    assert rc == 0
    [call] = gh_shim.calls()
    assert json.loads(call["stdin"]) == {
        "event": "REQUEST_CHANGES",
        "body": "fix the tests",
    }


def test_gh_push_skips_already_pushed_comments(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="vera", file="src/x.py", line=10, body="local-only",
    ))
    # Pre-pushed: should not POST again.
    pushed = models.Comment(
        author="vera", file="src/x.py", line=11, body="already on github",
        external_source="github", external_id="55", external_synced_body="already on github",
    )
    store.append_comment(sd, pushed)

    gh_shim.set_fixtures([
        _review_post_fixture(300),
        _review_comments_fixture(300, [
            _review_comment_raw(101, body="local-only", html_url="https://h/c/101"),
        ]),
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-push"])
    assert rc == 0
    # Only the local-only one was POSTed.
    posts = [c for c in gh_shim.calls() if "-X" in c["argv"]]
    assert len(posts) == 1
    assert json.loads(posts[0]["stdin"])["comments"][0]["body"] == "local-only"


def test_gh_push_multiline_sends_end_as_line_and_start_as_start_line(gh_shim, tmp_path):
    """Web composer stores ranges as line=lo, end_line=hi. GitHub anchors
    multi-line comments at the end (line=hi) with start_line=lo strictly
    below it. Sending the values verbatim swapped this and 422'd."""
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="vera", file="src/x.py", line=10, end_line=14,
        body="range comment",
    ))

    gh_shim.set_fixtures([
        _review_post_fixture(300),
        _review_comments_fixture(300, [
            _review_comment_raw(1, body="range comment", line=14, start_line=10),
        ]),
    ])

    main(["--session", sd, "gh-push"])

    [call] = [c for c in gh_shim.calls() if "-X" in c["argv"]]
    payload = json.loads(call["stdin"])["comments"][0]
    assert payload["line"] == 14, "line must be the higher (end) bound"
    assert payload["start_line"] == 10, "start_line must be the lower bound"
    assert payload["start_side"] == "RIGHT"


def test_gh_push_single_line_omits_start_line(gh_shim, tmp_path):
    """A single-line comment (end_line is None) must not include start_line —
    GitHub treats start_line == line as a validation error."""
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="vera", file="src/x.py", line=7, body="single",
    ))

    gh_shim.set_fixtures([
        _review_post_fixture(300),
        _review_comments_fixture(300, [
            _review_comment_raw(1, body="single", line=7),
        ]),
    ])

    main(["--session", sd, "gh-push"])

    [call] = [c for c in gh_shim.calls() if "-X" in c["argv"]]
    payload = json.loads(call["stdin"])["comments"][0]
    assert payload["line"] == 7
    assert "start_line" not in payload


def test_default_review_body_has_multiple_templates_for_each_shape():
    template_pools = (
        gh_push._SINGLE_INLINE_NEUTRAL_TEMPLATES,
        gh_push._INLINE_NEUTRAL_TEMPLATES,
        gh_push._MIXED_NEUTRAL_TEMPLATES,
    )
    assert all(len(pool) > 1 for pool in template_pools)

    def bodies(inline_count: int, reply_count: int) -> set[str]:
        variants = set()
        for variant in range(64):
            inline = [
                models.Comment(id=f"c_{variant}_top_{i}")
                for i in range(inline_count)
            ]
            replies = [
                models.Comment(id=f"c_{variant}_reply_{i}")
                for i in range(reply_count)
            ]
            variants.add(gh_push._default_review_body(inline, replies))
        return variants

    for shape in ((1, 0), (3, 0), (1, 1), (1, 3), (3, 1), (3, 3)):
        assert len(bodies(*shape)) > 1


def test_default_review_body_uses_neutral_non_decision_tone():
    bodies = set()
    for variant in range(64):
        for inline_count, reply_count in ((1, 0), (3, 0), (1, 3), (3, 3)):
            bodies.add(gh_push._default_review_body(
                [models.Comment(id=f"c_{variant}_top_{index}")
                 for index in range(inline_count)],
                [models.Comment(id=f"c_{variant}_reply_{index}")
                 for index in range(reply_count)],
            ))
    assert all(
        marker not in body.lower()
        for body in bodies
        for marker in (
            "block", "must", "required", "request changes", "critical",
            "warning", "issue", "nit", "suggestion", "small", "minor",
        )
    )



@pytest.mark.parametrize(("inline_count", "reply_count", "fragments"), [
    (1, 0, ("one",)),
    (3, 0, ("comment",)),
    (6, 0, ("comment",)),
    (1, 1, ("comment", "reply")),
    (1, 3, ("comment", "repl")),
    (6, 7, ("comment", "repl")),
])
def test_default_review_body_describes_human_scaled_quantities(
    inline_count, reply_count, fragments,
):
    inline = [
        models.Comment(
            id=f"c_top_{i}",
        )
        for i in range(inline_count)
    ]
    replies = [
        models.Comment(
            id=f"c_reply_{i}",
        )
        for i in range(reply_count)
    ]

    body = gh_push._default_review_body(inline, replies).lower()

    assert all(fragment in body for fragment in fragments)


@pytest.mark.parametrize("count", [3, 5, 7])
def test_default_review_body_varies_exact_and_fuzzy_small_counts(count):
    bodies = {
        gh_push._default_review_body([
            models.Comment(
                id=f"c_{variant}_top_{index}",
            )
            for index in range(count)
        ], []).lower()
        for variant in range(128)
    }

    assert any(str(count) in body for body in bodies)
    assert any(str(count) not in body for body in bodies)


@pytest.mark.parametrize("count", [8, 18])
def test_default_review_body_never_materializes_large_counts(count):
    bodies = {
        gh_push._default_review_body([
            models.Comment(
                id=f"c_{variant}_top_{index}",
            )
            for index in range(count)
        ], []).lower()
        for variant in range(128)
    }

    assert all(str(count) not in body for body in bodies)


def test_gh_push_inline_only_uses_count_aware_review_body(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    inline = models.Comment(
        author="vera", file="src/x.py", line=7, body="single",
    )
    store.append_comment(sd, inline)

    gh_shim.set_fixtures([
        _review_post_fixture(300),
        _review_comments_fixture(300, [
            _review_comment_raw(1, body="single", line=7),
        ]),
    ])

    rc = main(["--session", sd, "gh-push"])
    assert rc == 0
    [call] = [c for c in gh_shim.calls() if "-X" in c["argv"]]
    assert json.loads(call["stdin"])["body"] == gh_push._default_review_body(
        [inline], [],
    )


def test_gh_error_surfaces_response_body(gh_shim):
    """`gh api` writes the GitHub error JSON to stdout — the body carries
    the actionable `errors[]` detail, so it must reach the caller."""
    gh_shim.set_fixtures([{
        "match": ["api"],
        "rc": 1,
        "stderr": "gh: Validation Failed (HTTP 422)",
        "stdout": json.dumps({
            "message": "Validation Failed",
            "errors": [{"resource": "PullRequestReviewComment",
                        "code": "invalid", "field": "line"}],
        }),
    }])
    with pytest.raises(gh.GhError) as ei:
        gh._api("repos/acme/foo/pulls/42/comments", method="POST", payload={"x": 1})
    msg = str(ei.value)
    assert "HTTP 422" in msg
    assert "Validation Failed" in msg
    assert "field" in msg and "line" in msg
    assert ei.value.stdout  # raw body retained on the exception too


def test_gh_push_uses_current_head_as_commit_id(gh_shim, tmp_path):
    """Push pins to the SHA agents *actually reviewed* (Session.current_head),
    not Session.github.head_sha which may have moved if the PR got force-pushed."""
    sd = _make_gh_session(tmp_path)
    s = sess.load_session(sd)
    s.current_head = "AGENTS_REVIEWED_THIS_SHA"
    sess.save_session(sd, s)

    store.append_comment(sd, models.Comment(
        author="vera", file="src/x.py", line=10, body="x",
    ))

    gh_shim.set_fixtures([
        _review_post_fixture(300),
        _review_comments_fixture(300, [
            _review_comment_raw(1, body="x"),
        ]),
    ])

    main(["--session", sd, "gh-push"])

    [call] = [c for c in gh_shim.calls() if "-X" in c["argv"]]
    assert json.loads(call["stdin"])["commit_id"] == "AGENTS_REVIEWED_THIS_SHA"


def test_gh_push_pushes_reply_after_parent(gh_shim, tmp_path):
    """Parent gets posted to the review-comments endpoint; reply gets posted
    to /comments/{parent_ext_id}/replies in the same run."""
    sd = _make_gh_session(tmp_path)
    parent = models.Comment(
        author="vera", file="src/x.py", line=10, body="parent",
    )
    store.append_comment(sd, parent)
    store.append_comment(sd, models.Comment(
        author="felix", file="src/x.py", line=10, body="reply",
        reply_to=parent.id,
    ))

    gh_shim.set_fixtures([
        _review_post_fixture(300),
        _review_comments_fixture(300, [
            _review_comment_raw(200, body="parent", html_url="https://h/c/200"),
        ]),
        {
            "match": ["api", "repos/acme/foo/pulls/42/comments/200/replies",
                      "-X", "POST"],
            "stdout": json.dumps({"id": 201, "html_url": "https://h/c/201"}),
        },
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-push"])
    assert rc == 0
    assert "Pushed 2" in out.getvalue()
    review_call = next(
        c for c in gh_shim.calls()
        if "repos/acme/foo/pulls/42/reviews" in c["argv"]
        and "-X" in c["argv"]
    )
    assert json.loads(review_call["stdin"])["body"] == (
        gh_push._default_review_body(
            [parent],
            [next(c for c in store.read_all_comments(sd) if c.body == "reply")],
        )
    )
    by_body = {c.body: c for c in store.read_all_comments(sd)}
    assert by_body["parent"].external_id == "200"
    assert by_body["reply"].external_id == "201"
    assert by_body["reply"].external_in_reply_to == "200"


def test_gh_push_rejects_legacy_global_reply_without_api_call(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    parent = models.Comment(
        author="gh:octocat", file="", line=0, body="global",
        external_source="github", external_id="100",
        external_synced_body="global",
    )
    reply = models.Comment(
        author="felix", file="", line=0, body="reply",
        reply_to=parent.id,
    )
    plan = gh_push.plan_push([parent, reply])
    session = sess.load_session(sd)
    assert session.github is not None

    result = gh_push.execute_push(sd, session, session.github, plan)

    assert result.failed == 1
    assert result.items[0].error == (
        "GitHub does not support replies to global comments"
    )
    assert gh_shim.calls() == []


def test_gh_push_skips_orphan_replies(gh_shim, tmp_path):
    """If a reply's parent has no external_id (e.g. parent was deleted or
    filtered out), the reply is skipped with an 'orphaned' counter."""
    sd = _make_gh_session(tmp_path)
    # Reply with no live parent: reply_to points at a non-existent id.
    store.append_comment(sd, models.Comment(
        author="felix", file="src/x.py", line=10, body="orphan reply",
        reply_to="c_nonexistent",
    ))

    out = io.StringIO()
    err = io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = main(["--session", sd, "gh-push"])
    assert rc == 0
    assert gh_shim.calls() == []  # no POST attempted
    assert "orphaned 1" in out.getvalue()


def test_gh_push_patches_edited_comments(gh_shim, tmp_path):
    """A comment with external_id whose body has diverged from
    external_synced_body gets PATCHed; synced_body is updated on success."""
    sd = _make_gh_session(tmp_path)
    # Pre-pushed anchored comment, locally edited.
    store.append_comment(sd, models.Comment(
        author="vera", file="src/x.py", line=10, body="rewritten body",
        external_source="github", external_id="555",
        external_synced_body="original body",
    ))

    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/comments/555", "-X", "PATCH"],
        "stdout": json.dumps({"id": 555, "html_url": ""}),
    }])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-push"])
    assert rc == 0
    [call] = gh_shim.calls()
    assert "PATCH" in call["argv"]
    assert json.loads(call["stdin"]) == {"body": "rewritten body"}
    [stored] = store.read_all_comments(sd)
    assert stored.external_synced_body == "rewritten body"


def test_gh_push_patches_edited_global_via_issues_endpoint(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="vera", file="", line=0, body="updated overall",
        external_source="github", external_id="777",
        external_synced_body="original overall",
    ))

    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/issues/comments/777", "-X", "PATCH"],
        "stdout": json.dumps({"id": 777, "html_url": ""}),
    }])

    rc = main(["--session", sd, "gh-push"])
    assert rc == 0
    [call] = gh_shim.calls()
    assert "PATCH" in call["argv"]
    assert "issues/comments/777" in call["argv"][1]


def test_gh_push_skips_unchanged_comments(gh_shim, tmp_path):
    """external_id stamped + body == synced_body → already pushed cleanly."""
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="vera", file="src/x.py", line=10, body="same",
        external_source="github", external_id="100",
        external_synced_body="same",
    ))
    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-push"])
    assert rc == 0
    assert "Nothing to push" in out.getvalue()
    assert gh_shim.calls() == []


def test_gh_push_ignores_imported_pr_review_summaries():
    plan = gh_push.plan_push([models.Comment(
        author="gh:qedawkins", file="", line=0, body="locally edited",
        external_source="github-review", external_id="4100433093",
        external_synced_body="original summary",
    )])
    assert plan.total == 0
    assert plan.skipped_imported_reviews == 1


def test_gh_push_skips_meta_comments(gh_shim, tmp_path):
    """`__meta__` is an agent-only sentinel (test exec reports). The path
    doesn't exist in the repo, so pushing it would fail at GitHub. Skip
    silently like we skip replies."""
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="vera", file="__meta__", line=0, body="## Test execution: ok",
    ))
    store.append_comment(sd, models.Comment(
        author="vera", file="src/x.py", line=10, body="real finding",
    ))

    gh_shim.set_fixtures([
        _review_post_fixture(300),
        _review_comments_fixture(300, [
            _review_comment_raw(1, body="real finding"),
        ]),
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-push"])
    assert rc == 0
    posts = [c for c in gh_shim.calls() if "-X" in c["argv"]]
    assert len(posts) == 1  # real finding only
    assert json.loads(posts[0]["stdin"])["comments"][0]["body"] == "real finding"
    assert "skipped 1 __meta__" in out.getvalue()


def test_gh_push_dry_run_does_not_call_gh(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="vera", file="src/x.py", line=10, body="x",
    ))

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-push", "--dry-run"])
    assert rc == 0
    assert "[dry-run]" in out.getvalue()
    assert gh_shim.calls() == []
    # Comment is still local-only.
    assert store.read_all_comments(sd)[0].external_id is None
    assert sess.load_session(sd).last_github_push_at is None


def test_gh_push_refuses_session_without_github_field(tmp_path):
    sd = tmp_path / "sess"
    (sd / "comments").mkdir(parents=True)
    (sd / "signals").mkdir()
    s = models.Session(id="x", workspace=str(tmp_path),
                       base_ref="m", topic_ref="HEAD",
                       original_head="abc", current_head="abc")
    sess.save_session(sd, s)

    err = io.StringIO()
    with redirect_stderr(err):
        rc = main(["--session", str(sd), "gh-push"])
    assert rc == 1
    assert "not GitHub-backed" in err.getvalue()


# ---------------- gh-pull ----------------


def test_gh_pull_appends_anchored_and_global_comments(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)

    review = [{
        "id": 100,
        "user": {"login": "octocat"},
        "path": "src/x.py",
        "line": 10,
        "body": "anchored from github",
        "html_url": "https://h/c/100",
        "commit_id": "abc",
    }]
    issue = [{
        "id": 200,
        "user": {"login": "ghost"},
        "body": "global from github",
        "html_url": "https://h/i/200",
    }]
    gh_shim.set_fixtures([
        {
            "match": ["api", "repos/acme/foo/pulls/42/comments"],
            "stdout": json.dumps(review),
        },
        {
            "match": ["api", "repos/acme/foo/issues/42/comments"],
            "stdout": json.dumps(issue),
        },
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-pull"])
    assert rc == 0
    assert "Pulled 1 anchored + 1 global" in out.getvalue()

    cs = store.read_all_comments(sd)
    assert {c.author for c in cs} == {"gh:octocat", "gh:ghost"}
    by_author = {c.author: c for c in cs}
    assert by_author["gh:octocat"].file == "src/x.py"
    assert by_author["gh:octocat"].line == 10
    assert by_author["gh:octocat"].external_id == "100"
    assert by_author["gh:ghost"].file == ""
    assert by_author["gh:ghost"].external_id == "200"


def test_gh_pull_imports_resolved_review_thread(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    gh_shim.set_fixtures([
        {
            "match": ["api", "repos/acme/foo/pulls/42/comments"],
            "stdout": json.dumps([{
                "id": 100,
                "user": {"login": "octocat"},
                "path": "src/x.py",
                "line": 10,
                "body": "anchored from github",
                "html_url": "https://h/c/100",
                "commit_id": "abc",
            }]),
        },
        {"match": ["api", "repos/acme/foo/issues/42/comments"], "stdout": "[]"},
        {
            "match": ["api", "graphql"],
            "stdout": json.dumps({
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "nodes": [{
                                    "isResolved": True,
                                    "resolvedBy": {"login": "reviewer"},
                                    "comments": {"nodes": [{"databaseId": 100}]},
                                }],
                                "pageInfo": {
                                    "hasNextPage": False,
                                    "endCursor": None,
                                },
                            },
                        },
                    },
                },
            }),
        },
    ])

    rc = main(["--session", sd, "gh-pull"])
    assert rc == 0

    [comment] = store.read_all_comments(sd)
    assert comment.resolved is True
    assert comment.resolved_by == "gh:reviewer"
    assert comment.resolved_at is None


def test_gh_pull_updates_existing_review_thread_resolution(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="gh:octocat", file="src/x.py", line=10, body="prior",
        external_source="github", external_id="100",
        external_synced_body="prior",
    ))
    gh_shim.set_fixtures([
        {
            "match": ["api", "repos/acme/foo/pulls/42/comments"],
            "stdout": json.dumps([{
                "id": 100,
                "user": {"login": "octocat"},
                "path": "src/x.py",
                "line": 10,
                "body": "prior",
                "html_url": "https://h/c/100",
                "commit_id": "abc",
            }]),
        },
        {"match": ["api", "repos/acme/foo/issues/42/comments"], "stdout": "[]"},
        {
            "match": ["api", "graphql"],
            "stdout": json.dumps({
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "nodes": [{
                                    "isResolved": True,
                                    "resolvedBy": {"login": "reviewer"},
                                    "comments": {"nodes": [{"databaseId": 100}]},
                                }],
                                "pageInfo": {
                                    "hasNextPage": False,
                                    "endCursor": None,
                                },
                            },
                        },
                    },
                },
            }),
        },
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-pull"])
    assert rc == 0
    assert "1 resolutions" in out.getvalue()

    [comment] = store.read_all_comments(sd)
    assert comment.resolved is True
    assert comment.resolved_by == "gh:reviewer"
    assert comment.versions == []


def test_gh_pull_unresolves_existing_review_thread(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="gh:octocat", file="src/x.py", line=10, body="prior",
        resolved=True, resolved_by="gh:reviewer",
        resolved_at="2026-04-13T16:57:01.000000+00:00",
        external_source="github", external_id="100",
        external_synced_body="prior",
    ))
    gh_shim.set_fixtures([
        {
            "match": ["api", "repos/acme/foo/pulls/42/comments"],
            "stdout": json.dumps([{
                "id": 100,
                "user": {"login": "octocat"},
                "path": "src/x.py",
                "line": 10,
                "body": "prior",
                "html_url": "https://h/c/100",
                "commit_id": "abc",
            }]),
        },
        {"match": ["api", "repos/acme/foo/issues/42/comments"], "stdout": "[]"},
        {
            "match": ["api", "graphql"],
            "stdout": json.dumps({
                "data": {
                    "repository": {
                        "pullRequest": {
                            "reviewThreads": {
                                "nodes": [{
                                    "isResolved": False,
                                    "resolvedBy": None,
                                    "comments": {"nodes": [{"databaseId": 100}]},
                                }],
                                "pageInfo": {
                                    "hasNextPage": False,
                                    "endCursor": None,
                                },
                            },
                        },
                    },
                },
            }),
        },
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-pull"])
    assert rc == 0
    assert "1 resolutions" in out.getvalue()

    [comment] = store.read_all_comments(sd)
    assert comment.resolved is False
    assert comment.resolved_by is None
    assert comment.resolved_at is None


def test_gh_pull_uses_github_timestamps_for_global_order(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/comments"], "stdout": "[]"},
        {
            "match": ["api", "repos/acme/foo/issues/42/comments"],
            "stdout": json.dumps([
                {
                    "id": 2,
                    "user": {"login": "octocat"},
                    "body": "newer global",
                    "html_url": "https://h/i/2",
                    "created_at": "2026-04-22T19:15:08Z",
                },
                {
                    "id": 1,
                    "user": {"login": "octocat"},
                    "body": "older global",
                    "html_url": "https://h/i/1",
                    "created_at": "2026-04-17T07:29:45Z",
                },
            ]),
        },
    ])

    rc = main(["--session", sd, "gh-pull"])
    assert rc == 0

    comments = store.read_all_comments(sd)
    assert [c.body for c in comments] == ["older global", "newer global"]
    assert comments[0].timestamp == "2026-04-17T07:29:45.000000+00:00"
    assert comments[1].timestamp == "2026-04-22T19:15:08.000000+00:00"


def test_gh_pull_appends_pr_review_summaries(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    review_summary = {
        "id": 4100433093,
        "user": {"login": "qedawkins"},
        "body": "I don't see any testing of the new constraint generation.",
        "state": "CHANGES_REQUESTED",
        "html_url": "https://github.com/acme/foo/pull/42#pullrequestreview-4100433093",
        "commit_id": "abc",
        "submitted_at": "2026-04-13T16:57:01Z",
    }
    empty_summary = {
        "id": 4100433094,
        "user": {"login": "octocat"},
        "body": "",
        "state": "COMMENTED",
        "html_url": "https://github.com/acme/foo/pull/42#pullrequestreview-4100433094",
        "commit_id": "abc",
    }
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/comments"], "stdout": "[]"},
        {"match": ["api", "repos/acme/foo/issues/42/comments"], "stdout": "[]"},
        {
            "match": ["api", "repos/acme/foo/pulls/42/reviews"],
            "stdout": json.dumps([review_summary, empty_summary]),
        },
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-pull"])
    assert rc == 0
    assert "1 review summaries" in out.getvalue()

    [comment] = store.read_all_comments(sd)
    assert comment.author == "gh:qedawkins"
    assert comment.file == ""
    assert comment.category == models.CommentCategory.REQUEST_CHANGES.value
    assert comment.external_source == "github-review"
    assert comment.external_id == "4100433093"
    assert comment.external_url.endswith("pullrequestreview-4100433093")
    assert comment.head_sha == "abc"
    assert comment.timestamp == "2026-04-13T16:57:01.000000+00:00"


def test_gh_pull_repairs_existing_import_timestamps(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="gh:qedawkins", file="", line=0, body="summary",
        timestamp="2026-04-29T21:31:31.945240+00:00",
        external_source="github-review", external_id="4100433093",
        external_synced_body="summary",
    ))
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/comments"], "stdout": "[]"},
        {"match": ["api", "repos/acme/foo/issues/42/comments"], "stdout": "[]"},
        {
            "match": ["api", "repos/acme/foo/pulls/42/reviews"],
            "stdout": json.dumps([{
                "id": 4100433093,
                "user": {"login": "qedawkins"},
                "body": "summary",
                "state": "COMMENTED",
                "html_url": "https://github.com/acme/foo/pull/42#pullrequestreview-4100433093",
                "submitted_at": "2026-04-13T16:57:01Z",
            }]),
        },
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-pull"])
    assert rc == 0
    assert "1 timestamps" in out.getvalue()

    [comment] = store.read_all_comments(sd)
    assert comment.timestamp == "2026-04-13T16:57:01.000000+00:00"
    assert comment.versions == []


def test_gh_pull_maps_approved_review_to_global_approval(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/comments"], "stdout": "[]"},
        {"match": ["api", "repos/acme/foo/issues/42/comments"], "stdout": "[]"},
        {
            "match": ["api", "repos/acme/foo/pulls/42/reviews"],
            "stdout": json.dumps([{
                "id": 10,
                "user": {"login": "octocat"},
                "body": "",
                "state": "APPROVED",
                "html_url": "https://github.com/acme/foo/pull/42#pullrequestreview-10",
                "submitted_at": "2026-04-13T16:57:01Z",
            }]),
        },
    ])

    rc = main(["--session", sd, "gh-pull"])
    assert rc == 0

    [comment] = store.read_all_comments(sd)
    assert comment.file == ""
    assert comment.body == ""
    assert comment.category == models.CommentCategory.APPROVE.value


def test_gh_pull_repairs_existing_review_categories(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="gh:qedawkins", file="", line=0, body="summary",
        timestamp="2026-04-13T16:57:01.000000+00:00",
        external_source="github-review", external_id="4100433093",
        external_synced_body="summary",
    ))
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/comments"], "stdout": "[]"},
        {"match": ["api", "repos/acme/foo/issues/42/comments"], "stdout": "[]"},
        {
            "match": ["api", "repos/acme/foo/pulls/42/reviews"],
            "stdout": json.dumps([{
                "id": 4100433093,
                "user": {"login": "qedawkins"},
                "body": "summary",
                "state": "CHANGES_REQUESTED",
                "html_url": "https://github.com/acme/foo/pull/42#pullrequestreview-4100433093",
                "submitted_at": "2026-04-13T16:57:01Z",
            }]),
        },
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-pull"])
    assert rc == 0
    assert "1 categories" in out.getvalue()

    [comment] = store.read_all_comments(sd)
    assert comment.category == models.CommentCategory.REQUEST_CHANGES.value
    assert comment.versions == []


def test_gh_pull_preserves_impact_prose_without_classifying(gh_shim, tmp_path):
    """Import the author's exact wording without deriving metadata from it."""
    sd = _make_gh_session(tmp_path)

    review = [
        {"id": 1, "user": {"login": "a"}, "path": "x.py", "line": 1,
         "body": "nit: rename this var", "commit_id": "abc"},
        {"id": 2, "user": {"login": "b"}, "path": "x.py", "line": 2,
         "body": "Nit - missing trailing newline", "commit_id": "abc"},
        {"id": 3, "user": {"login": "c"}, "path": "x.py", "line": 3,
         "body": "(nit) prefer `let` over `var`", "commit_id": "abc"},
        {"id": 4, "user": {"login": "d"}, "path": "x.py", "line": 4,
         "body": "Looks good!\nnit: also drop the blank line", "commit_id": "abc"},
        {"id": 5, "user": {"login": "e"}, "path": "x.py", "line": 5,
         "body": "this is an infinite loop", "commit_id": "abc"},
        {"id": 6, "user": {"login": "f"}, "path": "x.py", "line": 6,
         "body": "line 1\nline 2\nnit: too late", "commit_id": "abc"},
    ]
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/comments"],
         "stdout": json.dumps(review)},
        {"match": ["api", "repos/acme/foo/issues/42/comments"],
         "stdout": "[]"},
    ])

    rc = main(["--session", sd, "gh-pull"])
    assert rc == 0

    cs = {c.external_id: c for c in store.read_all_comments(sd)}
    for raw in review:
        comment = cs[str(raw["id"])]
        assert comment.body == raw["body"]
        assert comment.external_synced_body == raw["body"]
        assert comment.category == "comment"
        assert "severity" not in json.loads(comment.to_json())


def test_gh_pull_dedupes_by_external_id(gh_shim, tmp_path):
    """A pull that finds an existing external_id with matching body is a no-op
    for that comment (counted as 'already local')."""
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="gh:octocat", file="src/x.py", line=10, body="prior",
        external_source="github", external_id="100",
        external_synced_body="prior",
    ))

    gh_shim.set_fixtures([
        {
            "match": ["api", "repos/acme/foo/pulls/42/comments"],
            "stdout": json.dumps([{
                "id": 100, "user": {"login": "octocat"},
                "path": "src/x.py", "line": 10, "body": "prior",
                "html_url": "https://h/c/100", "commit_id": "abc",
            }, {
                "id": 101, "user": {"login": "octocat"},
                "path": "src/x.py", "line": 11, "body": "new",
                "html_url": "https://h/c/101", "commit_id": "abc",
            }]),
        },
        {
            "match": ["api", "repos/acme/foo/issues/42/comments"],
            "stdout": "[]",
        },
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-pull"])
    assert rc == 0
    assert "Pulled 1 anchored + 0 global" in out.getvalue()
    assert "1 already local" in out.getvalue()
    by_id = {c.external_id: c for c in store.read_all_comments(sd)}
    assert by_id["100"].body == "prior"
    assert by_id["101"].body == "new"


def test_gh_pull_dry_run_does_not_write(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    gh_shim.set_fixtures([
        {
            "match": ["api", "repos/acme/foo/pulls/42/comments"],
            "stdout": json.dumps([{
                "id": 1, "user": {"login": "x"}, "path": "a.py",
                "line": 1, "body": "b", "html_url": "", "commit_id": "abc",
            }]),
        },
        {
            "match": ["api", "repos/acme/foo/issues/42/comments"],
            "stdout": "[]",
        },
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-pull", "--dry-run"])
    assert rc == 0
    assert "[dry-run]" in out.getvalue()
    assert store.read_all_comments(sd) == []


def test_gh_pull_threads_reply_via_in_reply_to_id(gh_shim, tmp_path):
    """When a fetched comment has in_reply_to_id matching an existing
    local external_id, the new comment's reply_to is set to the local id
    of that parent (normalized to thread root)."""
    sd = _make_gh_session(tmp_path)
    parent = models.Comment(
        author="vera", file="a.py", line=1, body="parent",
        external_source="github", external_id="4",
        external_synced_body="parent",
    )
    store.append_comment(sd, parent)

    gh_shim.set_fixtures([
        {
            "match": ["api", "repos/acme/foo/pulls/42/comments"],
            "stdout": json.dumps([{
                "id": 5, "user": {"login": "octocat"}, "path": "a.py",
                "line": 1, "body": "reply on github",
                "html_url": "", "commit_id": "abc",
                "in_reply_to_id": 4,
            }]),
        },
        {
            "match": ["api", "repos/acme/foo/issues/42/comments"],
            "stdout": "[]",
        },
    ])
    main(["--session", sd, "gh-pull"])

    by_ext = {c.external_id: c for c in store.read_all_comments(sd)}
    assert by_ext["5"].reply_to == parent.id
    assert by_ext["5"].external_in_reply_to == "4"


def test_gh_pull_detects_remote_edit_and_runs_local_edit_comment(
    gh_shim, tmp_path
):
    """Existing comment matching external_id with a different body → applies
    edit_comment locally so the change shows up in versions[]."""
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="gh:octocat", file="a.py", line=1, body="v1",
        external_source="github", external_id="100",
        external_synced_body="v1",
    ))

    gh_shim.set_fixtures([
        {
            "match": ["api", "repos/acme/foo/pulls/42/comments"],
            "stdout": json.dumps([{
                "id": 100, "user": {"login": "octocat"}, "path": "a.py",
                "line": 1, "body": "v2 (edited on github)",
                "html_url": "", "commit_id": "abc",
            }]),
        },
        {
            "match": ["api", "repos/acme/foo/issues/42/comments"],
            "stdout": "[]",
        },
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-pull"])
    assert rc == 0
    assert "1 edited" in out.getvalue()

    [stored] = store.read_all_comments(sd)
    assert stored.body == "v2 (edited on github)"
    assert stored.edited_by == "gh:octocat"
    assert len(stored.versions) == 1
    assert stored.versions[0]["body"] == "v1"
    # synced_body is updated so a subsequent pull is a no-op.
    assert stored.external_synced_body == "v2 (edited on github)"


def test_gh_pull_dry_run_does_not_run_edit(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    store.append_comment(sd, models.Comment(
        author="gh:x", file="a.py", line=1, body="v1",
        external_source="github", external_id="100",
        external_synced_body="v1",
    ))
    gh_shim.set_fixtures([
        {
            "match": ["api", "repos/acme/foo/pulls/42/comments"],
            "stdout": json.dumps([{
                "id": 100, "user": {"login": "x"}, "path": "a.py",
                "line": 1, "body": "v2", "html_url": "", "commit_id": "abc",
            }]),
        },
        {
            "match": ["api", "repos/acme/foo/issues/42/comments"],
            "stdout": "[]",
        },
    ])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-pull", "--dry-run"])
    assert rc == 0
    assert "[dry-run]" in out.getvalue()
    [stored] = store.read_all_comments(sd)
    assert stored.body == "v1"  # unchanged
    assert stored.versions == []


# ---------------- gh-push-verdict ----------------


def _stage_verdict(sd: str, decision: str, body: str = "") -> Path:
    """Write result.json as cmd_verdict would."""
    v = models.Verdict(decision=decision, body=body, agents_summary=[])
    p = Path(sd) / "result.json"
    p.write_text(v.to_json() + "\n")
    return p


def test_gh_push_verdict_approve_maps_to_event(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    _stage_verdict(sd, "approve", "lgtm")

    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/reviews", "-X", "POST"],
        "stdout": json.dumps({"id": 9001, "html_url": "https://h/r/9001"}),
    }])

    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-push-verdict"])
    assert rc == 0
    [call] = gh_shim.calls()
    assert json.loads(call["stdin"]) == {"event": "APPROVE", "body": "lgtm"}

    v = models.Verdict.from_json((Path(sd) / "result.json").read_text())
    assert v.external_review_id == "9001"
    assert v.external_review_url == "https://h/r/9001"


def test_gh_push_verdict_comment_maps_to_event(gh_shim, tmp_path):
    """`decision=comment` → GitHub COMMENT event. This is the only review
    event GitHub allows on your own PR."""
    sd = _make_gh_session(tmp_path)
    _stage_verdict(sd, "comment", "non-blocking thoughts")

    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/reviews", "-X", "POST"],
        "stdout": json.dumps({"id": 9003, "html_url": ""}),
    }])

    rc = main(["--session", sd, "gh-push-verdict"])
    assert rc == 0
    [call] = gh_shim.calls()
    assert json.loads(call["stdin"]) == {"event": "COMMENT", "body": "non-blocking thoughts"}


def test_gh_push_verdict_request_changes_maps_to_event(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    _stage_verdict(sd, "request-changes", "fix the test")

    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/reviews", "-X", "POST"],
        "stdout": json.dumps({"id": 9002, "html_url": ""}),
    }])

    rc = main(["--session", sd, "gh-push-verdict"])
    assert rc == 0
    [call] = gh_shim.calls()
    assert json.loads(call["stdin"])["event"] == "REQUEST_CHANGES"


def test_gh_push_verdict_refuses_resubmit_without_force(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    p = _stage_verdict(sd, "approve", "")
    v = models.Verdict.from_json(p.read_text())
    v.external_review_id = "already"
    p.write_text(v.to_json() + "\n")

    err = io.StringIO()
    with redirect_stderr(err):
        rc = main(["--session", sd, "gh-push-verdict"])
    assert rc == 1
    assert "Already submitted" in err.getvalue()
    assert gh_shim.calls() == []


def test_gh_push_verdict_force_overrides_resubmit_guard(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    p = _stage_verdict(sd, "approve", "")
    v = models.Verdict.from_json(p.read_text())
    v.external_review_id = "stale"
    p.write_text(v.to_json() + "\n")

    gh_shim.set_fixtures([{
        "match": ["api", "repos/acme/foo/pulls/42/reviews"],
        "stdout": json.dumps({"id": "fresh", "html_url": ""}),
    }])

    rc = main(["--session", sd, "gh-push-verdict", "--force"])
    assert rc == 0
    v2 = models.Verdict.from_json(p.read_text())
    assert v2.external_review_id == "fresh"


def test_gh_push_verdict_refuses_without_result_json(tmp_path):
    sd = _make_gh_session(tmp_path)
    err = io.StringIO()
    with redirect_stderr(err):
        rc = main(["--session", sd, "gh-push-verdict"])
    assert rc == 1
    assert "no result.json" in err.getvalue()


def test_gh_push_verdict_dry_run(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    _stage_verdict(sd, "approve", "lgtm")
    out = io.StringIO()
    with redirect_stdout(out):
        rc = main(["--session", sd, "gh-push-verdict", "--dry-run"])
    assert rc == 0
    assert "[dry-run] APPROVE" in out.getvalue()
    assert gh_shim.calls() == []


def test_queue_fetch_pr_info_uses_rest_with_pinned_commits(gh_shim, monkeypatch):
    monkeypatch.setenv("REVIEW_QUEUE_PROTOCOL", "1")
    pr = {
        "number": 42, "html_url": "https://github.com/acme/foo/pull/42",
        "title": "Change", "body": None, "base": {"sha": "a"*40},
        "head": {"sha": "b"*40, "ref": "topic"},
    }
    gh_shim.set_fixtures([{"match": ["api", "repos/acme/foo/pulls/42"],
                           "stdout": json.dumps(pr)}])
    info = gh.fetch_pr_info("acme/foo", 42)
    assert (info.url, info.body, info.head_ref_name) == (pr["html_url"], "", "topic")
    assert (info.base_sha, info.head_sha) == ("a"*40, "b"*40)
    assert len(gh_shim.calls()) == 1


def test_no_graphql_for_empty_inline_comments(gh_shim, tmp_path):
    sd = _make_gh_session(tmp_path)
    gh_shim.set_fixtures([
        {"match": ["api", "repos/acme/foo/pulls/42/comments"], "stdout": "[]"},
        {"match": ["api", "repos/acme/foo/issues/42/comments"], "stdout": "[]"},
    ])
    assert main(["--session", sd, "gh-pull"]) == 0
    assert all("graphql" not in call["argv"] for call in gh_shim.calls())


@pytest.mark.parametrize("remaining,reset,queued,retries", [
    (0, 1100, True, 1), (1, 1100, True, 0), (0, 900, True, 0),
    (0, 5000, True, 0), (0, 1100, False, 0), (0, "invalid", True, 0),
])
def test_quota_wait_only_on_confirmed_queue_reset(
    gh_shim, monkeypatch, remaining, reset, queued, retries,
):
    from peanut_review import cli, gh_pull
    if queued:
        monkeypatch.setenv("REVIEW_QUEUE_PROTOCOL", "1")
    else:
        monkeypatch.delenv("REVIEW_QUEUE_PROTOCOL", raising=False)
    gh_shim.set_fixtures([{
        "match": ["api", "graphql"], "rc": 1, "stderr": "gh: API rate limit already exceeded",
        "stdout": f"HTTP/2.0 200 OK\nX-Ratelimit-Resource: graphql\n"
                  f"X-Ratelimit-Remaining: {remaining}\nX-Ratelimit-Reset: {reset}\n\n{{}}",
    }])
    def fetch(*_args):
        return gh.fetch_review_thread_resolutions("acme/foo", 42)

    monkeypatch.setattr(gh_pull, "pull_comments", fetch)
    with patch.object(cli, "time") as clock:
        clock.time.return_value = 1000
        sleep = clock.sleep
        with pytest.raises(gh.GhError, match="rate limit"):
            cli._pull_start_comments("session", None)
    assert len(gh_shim.calls()) == 1 + retries
    if retries:
        sleep.assert_called_once_with(102)
    else:
        sleep.assert_not_called()


def test_queue_graphql_success_with_headers(gh_shim, monkeypatch):
    monkeypatch.setenv("REVIEW_QUEUE_PROTOCOL", "1")
    gh_shim.set_fixtures([{
        "match": ["api", "graphql", "--include"],
        "stdout": 'HTTP/2.0 200 OK\r\nX-Ratelimit-Remaining: 1\r\n\r\n{"data":{"ok":true}}',
    }])
    assert gh._graphql("query", {}) == {"data": {"ok": True}}


def test_queued_pull_reloads_comments_after_reset_without_partial_import(gh_shim, tmp_path, monkeypatch):
    from peanut_review import cli

    monkeypatch.setenv("REVIEW_QUEUE_PROTOCOL", "1")
    sd = _make_gh_session(tmp_path)
    comment = {
        "id": 100, "user": {"login": "octocat"}, "path": "src/x.py", "line": 10,
        "html_url": "https://h/c/100", "commit_id": "abc",
    }

    def replies(body):
        return [
            {"match": ["api", "repos/acme/foo/pulls/42/comments"],
             "stdout": json.dumps([dict(comment, body=body)])},
            {"match": ["api", "repos/acme/foo/issues/42/comments"], "stdout": "[]"},
        ]

    gh_shim.set_fixtures(replies("old") + [{
        "match": ["api", "graphql", "--include"], "rc": 1,
        "stderr": "gh: API rate limit already exceeded",
        "stdout": "HTTP/2.0 200 OK\r\nX-Ratelimit-Resource: graphql\r\n"
                  "X-Ratelimit-Remaining: 0\r\nX-Ratelimit-Reset: 1100\r\n\r\n{}",
    }])

    def after_reset(seconds):
        assert seconds == 102
        assert not store.read_all_comments(sd)
        gh_shim.set_fixtures(replies("updated"))

    with patch.object(cli, "time") as clock:
        clock.time.return_value = 1000
        clock.sleep.side_effect = after_reset
        result = cli._pull_start_comments(sd, sess.load_session(sd))
        clock.sleep.assert_called_once()
    assert result.new_anchored == 1
    [imported] = store.read_all_comments(sd)
    assert imported.body == "updated"
    assert not imported.versions
