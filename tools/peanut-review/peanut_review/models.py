"""Data models for peanut-review."""
from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path


def _now_iso() -> str:
    # Microsecond precision so two comments posted in the same wall-clock
    # second by different authors still get a strict ordering. The store
    # merges per-author JSONL files by sorting on this timestamp, and the
    # `--since <id>` cursor relies on that order being deterministic.
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _short_id(prefix: str = "c") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


class CommentCategory(str, Enum):
    COMMENT = "comment"
    APPROVE = "approve"
    REQUEST_CHANGES = "request-changes"


_CATEGORY_ALIASES = {
    "": CommentCategory.COMMENT.value,
    "comment": CommentCategory.COMMENT.value,
    "approve": CommentCategory.APPROVE.value,
    "approved": CommentCategory.APPROVE.value,
    "approval": CommentCategory.APPROVE.value,
    "request-changes": CommentCategory.REQUEST_CHANGES.value,
    "request_changes": CommentCategory.REQUEST_CHANGES.value,
    "changes-requested": CommentCategory.REQUEST_CHANGES.value,
    "changes_requested": CommentCategory.REQUEST_CHANGES.value,
    "block": CommentCategory.REQUEST_CHANGES.value,
    "blocking": CommentCategory.REQUEST_CHANGES.value,
}


def normalize_comment_category(value: str | None) -> str:
    raw = (value or CommentCategory.COMMENT.value).strip().lower()
    try:
        return _CATEGORY_ALIASES[raw]
    except KeyError as e:
        allowed = ", ".join(c.value for c in CommentCategory)
        raise ValueError(f"invalid comment category: {value!r} (expected {allowed})") from e


def category_is_review_decision(category: str | None) -> bool:
    return normalize_comment_category(category) in {
        CommentCategory.APPROVE.value,
        CommentCategory.REQUEST_CHANGES.value,
    }


class AgentStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    TIMEOUT = "timeout"


class AgentRole(str, Enum):
    REVIEWER = "reviewer"
    CURATOR = "curator"


@dataclass
class SshTarget:
    """One pre-established SSH reviewer target.

    The target describes paths that already exist on the remote host. Peanut
    review verifies them before launch and never checks out, cleans, or builds
    the remote repository.
    """

    host: str = ""
    control_path: str = ""
    gateway_url: str = ""
    workspace_root: str = ""
    repo_relative: str = ""
    build_roots: list[str] = field(default_factory=list)
    peanut_review_bin: str = "peanut-review"
    runtime_root: str = "/tmp/peanut-review-ssh"

    def repo_path(self) -> str:
        if not self.repo_relative or self.repo_relative == ".":
            return self.workspace_root
        return str(Path(self.workspace_root) / self.repo_relative)

    def to_dict(self) -> dict:
        return {
            "host": self.host,
            "controlPath": self.control_path,
            "gatewayUrl": self.gateway_url,
            "workspaceRoot": self.workspace_root,
            "repoRelative": self.repo_relative or ".",
            "buildRoots": list(self.build_roots),
            "peanutReviewBin": self.peanut_review_bin,
            "runtimeRoot": self.runtime_root,
        }

    @classmethod
    def from_dict(cls, data: dict) -> SshTarget:
        raw = dict(data)
        aliases = {
            "controlPath": "control_path",
            "gatewayUrl": "gateway_url",
            "workspaceRoot": "workspace_root",
            "repoRelative": "repo_relative",
            "buildRoots": "build_roots",
            "peanutReviewBin": "peanut_review_bin",
            "runtimeRoot": "runtime_root",
        }
        for external, internal in aliases.items():
            if external in raw:
                raw.setdefault(internal, raw.pop(external))
        return cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})


@dataclass
class Comment:
    id: str = field(default_factory=lambda: _short_id("c"))
    author: str = ""
    timestamp: str = field(default_factory=_now_iso)
    file: str = ""
    line: int = 0
    end_line: int | None = None
    side: str = "right"
    body: str = ""
    # GitHub review-level semantics. `approve` and `request-changes` are only
    # valid on top-level global comments; anchored comments and replies remain
    # ordinary review comments.
    category: str = CommentCategory.COMMENT.value
    resolved: bool = False
    resolved_by: str | None = None
    resolved_at: str | None = None
    stale: bool = False
    head_sha: str | None = None
    # Soft delete — hides the comment from agents and the UI by default, but
    # the record is retained so the audit trail (and any `--include-deleted`
    # view) can show that the comment existed.
    deleted: bool = False
    deleted_by: str | None = None
    deleted_at: str | None = None
    # Threading — replies point at a top-level anchored comment id. Global
    # comments cannot have replies because GitHub does not support them.
    # Replies do not nest: setting reply_to on a reply silently re-roots to
    # its parent's parent, so trees are at most one level deep (GitHub-style).
    reply_to: str | None = None
    # External provenance — set when imported from or pushed to a remote
    # provider (currently only "github"). external_synced_body holds the body
    # at the last successful sync so we can detect local edits that need
    # PATCHing back. external_in_reply_to is the provider's reply pointer
    # (e.g. GitHub's in_reply_to_id) — kept around so reverse mappings during
    # pull don't have to scan all bodies.
    external_source: str | None = None
    external_id: str | None = None
    external_url: str | None = None
    external_in_reply_to: str | None = None
    external_synced_body: str | None = None
    # Edit history — `versions` stacks prior {body, category, edited_at,
    # edited_by} snapshots in chronological order (versions[0] is the
    # original creator's state). edited_at/edited_by reflect the most recent
    # edit, or None on a never-edited comment.
    edited_at: str | None = None
    edited_by: str | None = None
    versions: list[dict] = field(default_factory=list)

    def to_json(self) -> str:
        d = asdict(self)
        # Drop None / empty-list values for compactness on disk.
        d = {k: v for k, v in d.items() if v not in (None, [])}
        return json.dumps(d, separators=(",", ":"))

    @classmethod
    def from_json(cls, line: str) -> Comment:
        d = json.loads(line)
        if "category" in d:
            d["category"] = normalize_comment_category(d["category"])
        # Old sessions remain readable without exposing retired metadata.
        if "versions" in d:
            d["versions"] = [
                {k: v for k, v in version.items() if k != "severity"}
                for version in d["versions"]
            ]
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class Note:
    """A non-review report from a reviewer or curator.

    Notes are intentionally separate from comments: they have no review
    category, file anchor, resolution state, or GitHub synchronization fields.
    Use them for reports such as test execution and comment curation that
    should be visible in peanut-review but never pushed as PR review feedback.
    """

    id: str = field(default_factory=lambda: _short_id("n"))
    author: str = ""
    timestamp: str = field(default_factory=_now_iso)
    body: str = ""

    def to_json(self) -> str:
        d = asdict(self)
        d = {k: v for k, v in d.items() if v not in (None, [])}
        return json.dumps(d, separators=(",", ":"))

    @classmethod
    def from_json(cls, line: str) -> Note:
        d = json.loads(line)
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class AgentConfig:
    name: str = ""
    model: str = ""
    reasoning_effort: str = ""
    # Per-run Codex fast-mode override. None uses peanut-review's off default.
    fast_mode: bool | None = None
    persona: str = ""
    role: str = AgentRole.REVIEWER.value
    status: str = AgentStatus.PENDING.value
    # Runtime identity. `pid` is the top-level reviewer process PID after the
    # runner wrapper has exec'd the real agent command. `pgid` is the process
    # group owned by the Python supervisor for cleanup. `supervisor_pid` is the
    # supervising peanut-review process.
    pid: int | None = None
    pgid: int | None = None
    supervisor_pid: int | None = None
    # Backend runner: "cursor" (cursor-agent), "opencode" (opencode run),
    # or "codex" (codex exec).
    runner: str = "cursor"
    # Optional name in Session.ssh_targets. Runner selection stays orthogonal:
    # cursor/opencode/codex choose the model wrapper, ssh_target chooses where
    # that wrapper runs.
    ssh_target: str | None = None
    # Per-run Daybreak Blue override. None leaves the Codex default unchanged.
    daybreak: bool | None = None

    def to_dict(self) -> dict:
        d = asdict(self)
        reasoning_effort = d.pop("reasoning_effort")
        fast_mode = d.pop("fast_mode")
        ssh_target = d.pop("ssh_target")
        return (
            {
                k: v
                for k, v in d.items()
                if v is not None
                and not (k == "role" and v == AgentRole.REVIEWER.value)
            }
            | ({"reasoningEffort": reasoning_effort} if reasoning_effort else {})
            | ({"fastMode": fast_mode} if fast_mode is not None else {})
            | ({"sshTarget": ssh_target} if ssh_target else {})
        )

    @classmethod
    def from_dict(cls, d: dict) -> AgentConfig:
        raw = dict(d)
        if "reasoningEffort" in raw:
            raw.setdefault("reasoning_effort", raw.pop("reasoningEffort"))
        if "fastMode" in raw:
            raw.setdefault("fast_mode", raw.pop("fastMode"))
        if "sshTarget" in raw:
            raw.setdefault("ssh_target", raw.pop("sshTarget"))
        return cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})


@dataclass
class GitHubPR:
    """Provenance for a session backed by a GitHub PR.

    `head_sha`/`base_sha` are pinned at session creation; agent comments
    posted later use Session.current_head as their commit_id when pushed,
    not these. Stored to detect rebase/retarget after the fact.
    """
    repo: str = ""           # "owner/name"
    number: int = 0
    url: str = ""
    head_sha: str = ""
    base_sha: str = ""
    title: str = ""
    head_ref_name: str = ""
    # None means an older session did not capture the description; "" is empty.
    body: str | None = None

    def to_dict(self) -> dict:
        result = {k: v for k, v in asdict(self).items() if v not in (None, "", 0)}
        if self.body is not None:
            result["body"] = self.body
        return result

    @classmethod
    def from_dict(cls, d: dict) -> GitHubPR:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


@dataclass
class Session:
    version: int = 1
    id: str = ""
    created_at: str = field(default_factory=_now_iso)
    # Agent launch/workspace root. For nested checkouts, repo_relative points
    # at the Git repository under this directory.
    workspace: str = ""
    repo_relative: str = ""
    # Durable object storage, independent of the agent's recyclable checkout.
    git_common_dir: str = ""
    base_ref: str = "main"
    topic_ref: str = "HEAD"
    original_head: str = ""
    current_head: str = ""
    diff_commands: list[str] = field(default_factory=list)
    diff_stat: str = ""
    agents: list[AgentConfig] = field(default_factory=list)
    ssh_targets: dict[str, SshTarget] = field(default_factory=dict)
    timeout: int = 1200
    github: GitHubPR | None = None
    # Comment id used as the lower bound for the next curator run. Reviewer
    # launch/rerun updates this so the curator can focus on fresh findings.
    curation_since_comment_id: str | None = None
    # Start time of the most recent successful local-comment push to GitHub.
    # This is a creation-time watermark: comments deliberately omitted from
    # that push are older than it, while comments added afterward are newer.
    last_github_push_at: str | None = None

    def repo_path(self) -> str:
        if not self.repo_relative or self.repo_relative == ".":
            return self.workspace
        return str((Path(self.workspace) / self.repo_relative).resolve())

    def to_json(self) -> str:
        d = asdict(self)
        d["agents"] = [a.to_dict() for a in self.agents]
        d["sshTargets"] = {
            name: target.to_dict() for name, target in self.ssh_targets.items()
        }
        d.pop("ssh_targets", None)
        if not d["sshTargets"]:
            d.pop("sshTargets")
        if self.github is not None:
            d["github"] = self.github.to_dict()
        else:
            d.pop("github", None)
        d = {k: v for k, v in d.items() if v is not None}
        return json.dumps(d, indent=2)

    @classmethod
    def from_json(cls, text: str) -> Session:
        d = json.loads(text)
        agents = [AgentConfig.from_dict(a) for a in d.pop("agents", [])]
        ssh_targets = {
            name: SshTarget.from_dict(target)
            for name, target in d.pop("sshTargets", {}).items()
        }
        gh_raw = d.pop("github", None)
        filtered = {k: v for k, v in d.items() if k in cls.__dataclass_fields__}
        s = cls(**filtered)
        s.agents = agents
        s.ssh_targets = ssh_targets
        if gh_raw:
            s.github = GitHubPR.from_dict(gh_raw)
        return s


@dataclass
class Verdict:
    decision: str = ""  # "approve" or "request-changes"
    body: str = ""
    timestamp: str = field(default_factory=_now_iso)
    agents_summary: list[dict] = field(default_factory=list)
    # Set after a successful `gh-push-verdict` so re-runs are idempotent.
    external_review_id: str | None = None
    external_review_url: str | None = None

    def to_json(self) -> str:
        d = asdict(self)
        d = {k: v for k, v in d.items() if v not in (None, [])}
        return json.dumps(d, indent=2)

    @classmethod
    def from_json(cls, text: str) -> Verdict:
        d = json.loads(text)
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})
