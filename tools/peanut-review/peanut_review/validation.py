"""Configuration validation for peanut-review sessions and launches."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import urlparse

from .models import AgentConfig, AgentRole, SshTarget


SUPPORTED_RUNNERS = {"cursor", "opencode", "codex"}
AGENT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class ValidationError(ValueError):
    """Raised when config validation finds one or more actionable errors."""


def _format_errors(title: str, errors: Sequence[str]) -> str:
    return title + ":\n  - " + "\n  - ".join(errors)


def _require_object(value: Any, label: str, errors: list[str]) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        errors.append(f"{label} must be a JSON object")
        return None
    return value


def _as_non_empty_string(value: Any, label: str, errors: list[str]) -> str:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{label} must be a non-empty string")
        return ""
    return value.strip()


def _resolve_config_path(raw: str, *, base: Path) -> Path:
    path = Path(os.path.expandvars(raw)).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def _validate_agent_configs(
    raw_agents: Any,
    *,
    personas_dir: Path | None,
    ssh_target_names: set[str],
    errors: list[str],
) -> list[dict[str, Any]]:
    if not isinstance(raw_agents, list) or not raw_agents:
        errors.append("agents must be a non-empty array")
        return []

    agents: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw_agent in enumerate(raw_agents):
        label = f"agents[{index}]"
        agent = _require_object(raw_agent, label, errors)
        if agent is None:
            continue

        name = _as_non_empty_string(agent.get("name"), f"{label}.name", errors)
        if name:
            if not AGENT_NAME_RE.match(name):
                errors.append(
                    f"{label}.name {name!r} must match {AGENT_NAME_RE.pattern}"
                )
            if name in seen:
                errors.append(f"duplicate agent name: {name}")
            seen.add(name)

        role = agent.get("role", AgentRole.REVIEWER.value)
        valid_roles = {role.value for role in AgentRole}
        if not isinstance(role, str) or not role.strip():
            errors.append(f"{label}.role must be a non-empty string")
        elif role not in valid_roles:
            errors.append(
                f"{label}.role {role!r} is unsupported "
                f"(expected one of {', '.join(sorted(valid_roles))})"
            )

        _as_non_empty_string(agent.get("model"), f"{label}.model", errors)
        persona_raw = agent.get("persona")
        persona = ""
        if role == AgentRole.CURATOR.value and not persona_raw:
            pass
        else:
            persona = _as_non_empty_string(persona_raw, f"{label}.persona", errors)
        if persona:
            persona_path = Path(persona)
            if persona_path.is_absolute() or ".." in persona_path.parts:
                errors.append(f"{label}.persona must be a relative filename under personasDir")
            elif personas_dir and not (personas_dir / persona_path).is_file():
                errors.append(f"{label}.persona not found: {personas_dir / persona_path}")

        runner = agent.get("runner", "cursor")
        if not isinstance(runner, str) or not runner.strip():
            errors.append(f"{label}.runner must be a non-empty string")
        elif runner not in SUPPORTED_RUNNERS:
            errors.append(
                f"{label}.runner {runner!r} is unsupported "
                f"(expected one of {', '.join(sorted(SUPPORTED_RUNNERS))})"
            )

        reasoning_effort = agent.get("reasoningEffort", agent.get("reasoning_effort", ""))
        if reasoning_effort:
            if not isinstance(reasoning_effort, str) or not reasoning_effort.strip():
                errors.append(f"{label}.reasoningEffort must be a non-empty string")
            elif runner != "codex":
                errors.append(f"{label}.reasoningEffort is only supported with runner 'codex'")

        for key, value in (
            ("fastMode", agent.get("fastMode", agent.get("fast_mode"))),
            ("daybreak", agent.get("daybreak")),
        ):
            if value is None:
                continue
            if not isinstance(value, bool):
                errors.append(f"{label}.{key} must be a boolean")
            elif runner != "codex":
                errors.append(f"{label}.{key} is only supported with runner 'codex'")

        ssh_target = agent.get("sshTarget", agent.get("ssh_target"))
        if ssh_target is not None:
            if not isinstance(ssh_target, str) or not ssh_target.strip():
                errors.append(f"{label}.sshTarget must be a non-empty string")
            elif ssh_target not in ssh_target_names:
                errors.append(f"{label}.sshTarget references unknown target {ssh_target!r}")
            elif role == AgentRole.CURATOR.value:
                errors.append(f"{label}.sshTarget is not supported for curator agents")

        try:
            agents.append(AgentConfig.from_dict(agent).to_dict())
        except TypeError as e:
            errors.append(f"{label} is not a valid agent config: {e}")

    return agents


def _absolute_posix_path(
    value: Any,
    label: str,
    errors: list[str],
    *,
    location: str = "remote",
) -> str:
    path = _as_non_empty_string(value, label, errors)
    if path and not path.startswith("/"):
        errors.append(f"{label} must be an absolute {location} POSIX path")
    return path


def _validate_ssh_targets(raw_targets: Any, errors: list[str]) -> dict[str, dict]:
    if raw_targets is None:
        return {}
    targets = _require_object(raw_targets, "sshTargets", errors)
    if targets is None:
        return {}

    normalized: dict[str, dict] = {}
    for name, raw_target in targets.items():
        label = f"sshTargets.{name}"
        if not isinstance(name, str) or not AGENT_NAME_RE.match(name):
            errors.append(f"SSH target name {name!r} must match {AGENT_NAME_RE.pattern}")
            continue
        target = _require_object(raw_target, label, errors)
        if target is None:
            continue

        host = _as_non_empty_string(target.get("host"), f"{label}.host", errors)
        if host and (host.startswith("-") or any(ch.isspace() for ch in host)):
            errors.append(
                f"{label}.host must be an SSH destination without leading options "
                "or whitespace"
            )
        control_path = _absolute_posix_path(
            target.get("controlPath"), f"{label}.controlPath", errors,
            location="local",
        )
        gateway_url = _as_non_empty_string(
            target.get("gatewayUrl"), f"{label}.gatewayUrl", errors
        )
        if gateway_url:
            parsed_gateway = urlparse(gateway_url)
            try:
                gateway_port = parsed_gateway.port
            except ValueError:
                gateway_port = None
            if (
                parsed_gateway.scheme != "http"
                or parsed_gateway.hostname not in {"127.0.0.1", "localhost"}
                or gateway_port is None
                or parsed_gateway.username is not None
                or parsed_gateway.password is not None
                or parsed_gateway.query
                or parsed_gateway.fragment
                or parsed_gateway.path not in {"", "/"}
            ):
                errors.append(
                    f"{label}.gatewayUrl must use remote IPv4 loopback HTTP "
                    "with a port"
                )
        workspace_root = _absolute_posix_path(
            target.get("workspaceRoot"), f"{label}.workspaceRoot", errors
        )
        repo_relative = _as_non_empty_string(
            target.get("repoRelative"), f"{label}.repoRelative", errors
        )
        repo_path = Path(repo_relative) if repo_relative else Path()
        if repo_relative and (repo_path.is_absolute() or ".." in repo_path.parts):
            errors.append(f"{label}.repoRelative must stay under workspaceRoot")

        raw_build_roots = target.get("buildRoots")
        build_roots: list[str] = []
        if not isinstance(raw_build_roots, list) or not raw_build_roots:
            errors.append(f"{label}.buildRoots must be a non-empty array")
        else:
            for index, raw_build in enumerate(raw_build_roots):
                build_roots.append(_absolute_posix_path(
                    raw_build, f"{label}.buildRoots[{index}]", errors
                ))

        peanut_bin = _as_non_empty_string(
            target.get("peanutReviewBin", "peanut-review"),
            f"{label}.peanutReviewBin",
            errors,
        )
        runtime_root = _absolute_posix_path(
            target.get("runtimeRoot", "/tmp/peanut-review-ssh"),
            f"{label}.runtimeRoot",
            errors,
        )
        normalized[name] = SshTarget(
            host=host,
            control_path=control_path,
            gateway_url=gateway_url,
            workspace_root=workspace_root,
            repo_relative=repo_relative,
            build_roots=build_roots,
            peanut_review_bin=peanut_bin,
            runtime_root=runtime_root,
        ).to_dict()
    return normalized


def validate_ssh_targets(raw_targets: Any) -> dict[str, dict]:
    """Validate and normalize SSH targets at any session entry point."""
    errors: list[str] = []
    normalized = _validate_ssh_targets(raw_targets, errors)
    if errors:
        raise ValidationError(_format_errors("SSH target validation failed", errors))
    return normalized


def validate_ssh_agent_references(
    agents: Iterable[AgentConfig],
    target_names: Iterable[str],
) -> None:
    """Ensure persisted agent-to-target links are complete and safe."""
    available = set(target_names)
    errors: list[str] = []
    for agent in agents:
        if not agent.ssh_target:
            continue
        if agent.ssh_target not in available:
            errors.append(
                f"agent {agent.name} references unknown SSH target "
                f"{agent.ssh_target!r}"
            )
        if agent.role == AgentRole.CURATOR.value:
            errors.append(f"curator agent {agent.name} cannot use an SSH target")
    if errors:
        raise ValidationError(
            _format_errors("Session SSH configuration validation failed", errors)
        )


def validate_project_config(
    raw: Any,
    *,
    config_path: str | Path,
    default_personas_dir: str | Path | None = None,
    personas_dir_override: str | Path | None = None,
) -> dict[str, Any]:
    """Validate and normalize `.peanut-review.json` content."""
    path = Path(config_path)
    errors: list[str] = []
    data = _require_object(raw, str(path), errors)
    if data is None:
        raise ValidationError(_format_errors(f"{path} validation failed", errors))

    required = ["reviewRoot", "workspaceRoot", "repoRelative", "agents"]
    missing = [key for key in required if key not in data]
    if missing:
        errors.append(f"missing required key(s): {', '.join(missing)}")

    base = path.parent
    review_root_raw = _as_non_empty_string(data.get("reviewRoot"), "reviewRoot", errors)
    workspace_root_raw = _as_non_empty_string(data.get("workspaceRoot"), "workspaceRoot", errors)
    repo_relative_raw = _as_non_empty_string(data.get("repoRelative"), "repoRelative", errors)

    review_root = _resolve_config_path(review_root_raw, base=base) if review_root_raw else base
    workspace_root = (
        _resolve_config_path(workspace_root_raw, base=base)
        if workspace_root_raw
        else base
    )
    repo_relative = Path(repo_relative_raw) if repo_relative_raw else Path()
    if repo_relative_raw:
        if repo_relative.is_absolute():
            errors.append("repoRelative must be relative")
        if ".." in repo_relative.parts:
            errors.append("repoRelative must stay under workspaceRoot")
    repo_path = (workspace_root / repo_relative).resolve()

    if review_root.exists() and not review_root.is_dir():
        errors.append(f"reviewRoot exists but is not a directory: {review_root}")
    if not workspace_root.is_dir():
        errors.append(f"workspaceRoot does not exist or is not a directory: {workspace_root}")
    if not repo_path.is_dir():
        errors.append(f"configured repository does not exist: {repo_path}")

    timeout = data.get("reviewAgentTimeoutSeconds", 1200)
    if not isinstance(timeout, int) or timeout <= 0:
        errors.append("reviewAgentTimeoutSeconds must be a positive integer")

    personas_raw = (
        personas_dir_override
        if personas_dir_override is not None
        else data.get("personasDir", default_personas_dir)
    )
    personas_dir: Path | None = None
    if personas_raw:
        if not isinstance(personas_raw, (str, Path)):
            errors.append("personasDir must be a path string")
        else:
            personas_dir = _resolve_config_path(str(personas_raw), base=base)
            if not personas_dir.is_dir():
                errors.append(f"personasDir does not exist or is not a directory: {personas_dir}")

    ssh_targets = _validate_ssh_targets(data.get("sshTargets"), errors)
    agents = _validate_agent_configs(
        data.get("agents"),
        personas_dir=personas_dir,
        ssh_target_names=set(ssh_targets),
        errors=errors,
    )

    if errors:
        raise ValidationError(_format_errors(f"{path} validation failed", errors))

    cfg = dict(data)
    cfg["reviewRoot"] = str(review_root)
    cfg["workspaceRoot"] = str(workspace_root)
    cfg["repoRelative"] = str(repo_relative)
    cfg["workspace"] = str(workspace_root)
    cfg["repoPath"] = str(repo_path)
    cfg["reviewAgentTimeoutSeconds"] = timeout
    cfg["agents"] = agents
    if ssh_targets:
        cfg["sshTargets"] = ssh_targets
    if personas_dir is not None:
        cfg["personasDir"] = str(personas_dir)
    return cfg


def validate_cursor_cli_json(
    workspace: str | Path,
    *,
    cli_json: str | Path | None = None,
) -> None:
    """Validate Cursor CLI permissions needed by peanut-review agents."""
    expected = Path(workspace) / ".cursor" / "cli.json"
    path = Path(cli_json) if cli_json else expected
    errors: list[str] = []
    if cli_json and path.resolve() != expected.resolve():
        errors.append(
            f"--cli-json must point to Cursor's workspace config at {expected}; "
            "cursor-agent reads permissions from that location"
        )

    if not path.is_file():
        errors.extend(
            [
                f"{path} not found",
                "copy tools/peanut-review/peanut_review/templates/cli.sample.json "
                "to <workspace>/.cursor/cli.json",
            ]
        )
    if errors:
        raise ValidationError(
            _format_errors("Cursor CLI config validation failed", errors)
        )

    try:
        data = json.loads(path.read_text())
    except OSError as e:
        raise ValidationError(f"Cursor CLI config validation failed:\n  - could not read {path}: {e}") from e
    except json.JSONDecodeError as e:
        raise ValidationError(f"Cursor CLI config validation failed:\n  - could not parse {path}: {e}") from e

    obj = _require_object(data, str(path), errors)
    permissions = _require_object(obj.get("permissions") if obj else None, "permissions", errors)
    allow = permissions.get("allow") if permissions else None
    deny = permissions.get("deny") if permissions else None

    if not isinstance(allow, list):
        errors.append("permissions.allow must be an array")
        allow = []
    if not isinstance(deny, list):
        errors.append("permissions.deny must be an array")
        deny = []

    allow_strings = [str(item) for item in allow]
    deny_strings = [str(item) for item in deny]
    if not any("peanut-review" in item for item in allow_strings):
        errors.append("permissions.allow must include Shell(peanut-review **)")
    if not deny_strings:
        errors.append("permissions.deny must not be empty")
    if "Shell(**)" in deny_strings:
        errors.append("permissions.deny must not include Shell(**)")

    if errors:
        raise ValidationError(_format_errors("Cursor CLI config validation failed", errors))


def validate_launch_prerequisites(
    *,
    workspace: str | Path,
    agents: Iterable[AgentConfig],
    cli_json: str | Path | None = None,
) -> None:
    """Validate runner-specific files needed before launching agents."""
    selected = list(agents)
    errors: list[str] = []
    runners = {agent.runner for agent in selected}
    unknown = sorted(runner for runner in runners if runner not in SUPPORTED_RUNNERS)
    if unknown:
        errors.append(
            f"unsupported runner(s): {', '.join(unknown)} "
            f"(expected one of {', '.join(sorted(SUPPORTED_RUNNERS))})"
        )

    if any(agent.runner == "cursor" and not agent.ssh_target for agent in selected):
        try:
            validate_cursor_cli_json(workspace, cli_json=cli_json)
        except ValidationError as e:
            errors.append(str(e))

    if errors:
        raise ValidationError(_format_errors("Launch configuration validation failed", errors))
