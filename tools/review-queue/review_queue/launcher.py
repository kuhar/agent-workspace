from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import stat
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile

from .job_supervisor import TIMEOUT_EXIT, UNCLEAN_EXIT
from .models import ProjectConfig
from .phases import PhaseChange, PhaseStack
from .util import process_start_ticks


class LauncherError(RuntimeError):
    pass


class LauncherTimeout(LauncherError):
    pass


async def _kill_supervisor(process: asyncio.subprocess.Process) -> None:
    with suppress(ProcessLookupError):
        process.kill()
    with suppress(TimeoutError):
        await asyncio.wait_for(process.wait(), timeout=2)


async def capture_command(
    *command: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 60,
) -> tuple[int, bytes, bytes]:
    with TemporaryFile() as stdout, TemporaryFile() as stderr:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "review_queue.job_supervisor",
            "--grace-seconds",
            "1",
            "--completion-grace-seconds",
            "0",
            "--timeout-seconds",
            str(timeout),
            "--",
            *command,
            cwd=cwd,
            env=env,
            stdout=stdout,
            stderr=stderr,
        )
        try:
            code = await asyncio.wait_for(process.wait(), timeout=timeout + 8)
        except TimeoutError as error:
            await _kill_supervisor(process)
            raise LauncherError(f"command supervisor did not exit: {' '.join(command)}") from error
        except asyncio.CancelledError:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=8)
            except TimeoutError:
                await _kill_supervisor(process)
            raise
        if code == TIMEOUT_EXIT:
            raise LauncherTimeout(f"command timed out: {' '.join(command)}")
        if code == UNCLEAN_EXIT:
            raise LauncherError(f"command descendants could not be stopped: {' '.join(command)}")
        stdout.seek(0)
        stderr.seek(0)
        return code, stdout.read(), stderr.read()


def failure_details(
    *,
    log_path: Path,
    result_path: Path,
    operation: str,
    exit_code: int,
    repo: str,
    number: int,
    head: str,
    log_offset: int = 0,
    phase: str = "",
) -> tuple[str, str]:
    """Read an optional failure result, falling back to bounded launcher output."""
    if exit_code in {TIMEOUT_EXIT, UNCLEAN_EXIT}:
        reason = "launcher timed out" if exit_code == TIMEOUT_EXIT else "launcher could not stop"
        return "failed", f"{phase or operation}: {reason}; see job log"
    try:
        payload = json.loads(result_path.read_text())
    except (OSError, ValueError):
        payload = None
    if isinstance(payload, dict) and all(
        payload.get(key) == value
        for key, value in {
            "protocol": 1,
            "repository": repo,
            "pr": number,
            "requested_head": head,
            "exit_code": exit_code,
        }.items()
    ):
        status, reason = payload.get("status"), payload.get("error")
        if (
            isinstance(status, str)
            and status in {"failed", "ineligible"}
            and isinstance(reason, str)
            and reason.strip()
        ):
            context = f"{phase}: " if phase else ""
            return status, context + " ".join(reason.split())[:1200]

    fallback = (
        f"{phase} failed (exit {exit_code})"
        if phase
        else f"launcher {operation} exited {exit_code}"
    )
    try:
        with log_path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(log_offset, stream.tell() - 131072))
            output = stream.read().decode(errors="replace")
    except OSError:
        return "failed", fallback
    output = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    errors = [line for line in lines if re.search(r"\berror\b|\bfatal\b", line, re.I)]
    diagnostics = errors or [
        line
        for line in lines
        if re.search(r"\bfailed\b|timed? out|timeout|permission denied", line, re.I)
        and not line.startswith(("FAILED:", "ninja: build stopped:"))
    ]
    # Keep the compiler diagnostic, even when an EXIT trap prints a happy checkout footer.
    details = diagnostics[:3] or lines[-3:]
    summary = "; ".join(line[:350] for line in details)
    return "failed", f"{fallback}: {summary}"[:1200] if summary else fallback


@dataclass(frozen=True, slots=True)
class Protocol:
    version: int
    repository: str
    operations: frozenset[str]


class LauncherClient:
    def __init__(
        self,
        *,
        grace_seconds: float = 30,
        prepare_timeout: float = 1800,
        run_timeout: float = 21600,
    ):
        self.grace_seconds = grace_seconds
        self.operation_timeouts = {"prepare": prepare_timeout, "run": run_timeout}
        self.processes: dict[int, asyncio.subprocess.Process] = {}
        self._cancel_deadlines: dict[int, float] = {}

    async def protocol(self, project: ProjectConfig) -> Protocol:
        code, stdout, stderr = await capture_command(
            str(project.launcher), "queue", "protocol", timeout=15
        )
        if code:
            raise LauncherError(
                stderr.decode(errors="replace").strip() or f"protocol probe exited {code}"
            )
        try:
            payload = json.loads(stdout)
            protocol = Protocol(
                version=int(payload["version"]),
                repository=str(payload["repository"]),
                operations=frozenset(str(value) for value in payload["operations"]),
            )
        except (KeyError, TypeError, ValueError) as error:
            raise LauncherError(f"invalid launcher protocol: {error}") from error
        required = {"prepare", "run", "cleanup-check", "cleanup"}
        if protocol.version != 1 or protocol.repository != project.repo:
            raise LauncherError(
                f"launcher identity mismatch: version={protocol.version}, "
                f"repo={protocol.repository}"
            )
        if not required <= protocol.operations:
            missing = ", ".join(sorted(required - protocol.operations))
            raise LauncherError(f"launcher is missing operations: {missing}")
        return protocol

    async def run_logged(
        self,
        *,
        job_id: int,
        project: ProjectConfig,
        operation: str,
        pr_url: str,
        cwd: Path,
        env: dict[str, str],
        log_path: Path,
        on_started: Callable[[int, int | None], None],
        on_phase: Callable[[PhaseChange], None] | None = None,
    ) -> int:
        phases = PhaseStack()
        if on_phase:
            on_phase(PhaseChange())
        timeout = self.operation_timeouts[operation]
        command = [
            sys.executable,
            "-m",
            "review_queue.job_supervisor",
            "--grace-seconds",
            str(self.grace_seconds),
            "--timeout-seconds",
            str(timeout),
            "--",
            str(project.launcher),
            "queue",
            operation,
            pr_url,
        ]
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("ab") as log:
            start_offset = os.fstat(log.fileno()).st_size
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=cwd,
                env=env,
                stdout=log,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
            )
        self.processes[job_id] = process
        supervisor_deadline = time.monotonic() + timeout + self.grace_seconds + 12
        try:
            on_started(process.pid, process_start_ticks(process.pid))
            with log_path.open("rb", buffering=0) as log:
                if not stat.S_ISREG(os.fstat(log.fileno()).st_mode):
                    raise OSError(f"launcher log must be a regular file: {log_path}")
                log.seek(start_offset)
                pending: bytes | None = b""
                final_offset = None
                while True:
                    deadline = min(
                        supervisor_deadline, self._cancel_deadlines.get(job_id, float("inf"))
                    )
                    if process.returncode is None and time.monotonic() >= deadline:
                        await _kill_supervisor(process)
                        return UNCLEAN_EXIT
                    offset = log.tell()
                    if process.returncode is not None and final_offset is None:
                        final_offset = os.fstat(log.fileno()).st_size
                    remaining = 65536 if final_offset is None else min(65536, final_offset - offset)
                    if remaining <= 0:
                        break
                    chunk = log.read(remaining)
                    if not chunk:
                        if final_offset is not None:
                            break
                        await asyncio.sleep(0.05)
                        continue
                    parts = chunk.split(b"\n")
                    for index, part in enumerate(parts):
                        complete = index < len(parts) - 1
                        offset += len(part) + int(complete)
                        # Bound marker parsing without limiting or truncating the log.
                        # None skips an oversized line until its next newline.
                        if pending is not None:
                            pending = pending + part if len(pending) + len(part) <= 4096 else None
                        if complete:
                            if pending is not None:
                                change = phases.consume(
                                    pending.decode(errors="replace"), log_offset=offset
                                )
                                if change is not None and on_phase:
                                    on_phase(change)
                            pending = b""
                    await asyncio.sleep(0)
                if pending:
                    change = phases.consume(pending.decode(errors="replace"), log_offset=log.tell())
                    if change is not None and on_phase:
                        on_phase(change)
            return int(await process.wait())
        except BaseException:
            await self._terminate(process)
            raise
        finally:
            self.processes.pop(job_id, None)
            self._cancel_deadlines.pop(job_id, None)

    async def _terminate(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        with suppress(ProcessLookupError):
            process.send_signal(signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), timeout=self.grace_seconds + 7)
        except TimeoutError:
            await _kill_supervisor(process)

    async def cleanup_check(
        self, project: ProjectConfig, *, cwd: Path, env: dict[str, str]
    ) -> dict[str, object]:
        code, stdout, stderr = await capture_command(
            str(project.launcher),
            "queue",
            "cleanup",
            "--check",
            cwd=cwd,
            env=env,
            timeout=120,
        )
        if code:
            detail = (stderr.strip() or stdout.strip()).decode(errors="replace")
            raise LauncherError(detail or f"cleanup check exited {code}")
        try:
            payload = json.loads(stdout)
        except ValueError as error:
            raise LauncherError(f"invalid cleanup check JSON: {error}") from error
        if not isinstance(payload, dict) or not isinstance(payload.get("safe"), bool):
            raise LauncherError("cleanup check did not return a boolean safe field")
        return payload

    async def cleanup(self, project: ProjectConfig, *, cwd: Path, env: dict[str, str]) -> None:
        code, stdout, stderr = await capture_command(
            str(project.launcher),
            "queue",
            "cleanup",
            cwd=cwd,
            env=env,
            timeout=600,
        )
        if code:
            detail = (stderr.strip() or stdout.strip()).decode(errors="replace")
            raise LauncherError(detail or f"cleanup exited {code}")

    def cancel(self, job_id: int) -> bool:
        process = self.processes.get(job_id)
        if process is None or process.returncode is not None:
            return False
        self._cancel_deadlines.setdefault(job_id, time.monotonic() + self.grace_seconds + 7)
        with suppress(ProcessLookupError):
            process.send_signal(signal.SIGTERM)
        return True

    async def shutdown(self) -> None:
        active = list(self.processes.values())
        if active:
            await asyncio.gather(
                *(self._terminate(process) for process in active), return_exceptions=True
            )


def launcher_environment(
    *,
    project: ProjectConfig,
    wrapper: Path,
    target_head: str,
    result: Path,
    token: str,
    manual_include: bool = False,
) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "REVIEW_QUEUE_PROTOCOL": "1",
            "REVIEW_QUEUE_WRAPPER": str(wrapper),
            "REVIEW_QUEUE_ROOT": str(project.wrapper_root),
            "REVIEW_QUEUE_TARGET_HEAD": target_head,
            "REVIEW_QUEUE_RESULT": str(result),
            "REVIEW_QUEUE_OWNER_TOKEN": token,
            "REVIEW_QUEUE_MANUAL_INCLUDE": "1" if manual_include else "0",
        }
    )
    return env
