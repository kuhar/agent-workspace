from __future__ import annotations

import argparse
import ctypes
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

TIMEOUT_EXIT = 124
UNCLEAN_EXIT = 125


def _prctl(option: int, value: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(option, value, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def supervise(
    command: list[str],
    grace_seconds: float,
    timeout_seconds: float | None = None,
    completion_grace_seconds: float = 6,
    keep_fd: int | None = None,
) -> int:
    parent = os.getppid()
    requested_signal = 0

    def stop(signum: int, _frame: object) -> None:
        nonlocal requested_signal
        requested_signal = requested_signal or signum

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGHUP, stop)
    _prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    _prctl(36, 1)  # PR_SET_CHILD_SUBREAPER, including reviewers in their own sessions
    if requested_signal or os.getppid() != parent:
        return 128 + (requested_signal or signal.SIGTERM)

    try:
        child = subprocess.Popen(
            command, start_new_session=True, pass_fds=() if keep_fd is None else (keep_fd,)
        )
    except FileNotFoundError:
        print(f"missing command: {command[0]}", file=sys.stderr)
        return 127
    deadline = None if timeout_seconds is None else time.monotonic() + timeout_seconds
    children = Path(f"/proc/self/task/{os.getpid()}/children")
    timed_out = False
    cleanup_started: float | None = None
    completed_at: float | None = None
    term_sent: set[int] = set()
    while True:
        now = time.monotonic()
        code = child.poll()
        if code is None and deadline is not None and now >= deadline and not requested_signal:
            timed_out = True
        if not (requested_signal or timed_out or code is not None):
            time.sleep(0.05)
            continue

        if code is not None:
            try:
                while os.waitpid(-1, os.WNOHANG)[0]:
                    pass
            except ChildProcessError:
                if requested_signal:
                    return 128 + requested_signal
                if timed_out:
                    return TIMEOUT_EXIT
                return code if code >= 0 else 128 - code
            # Give successful reviewers time to exit and persist their status.
            if code == 0 and cleanup_started is None and not requested_signal and not timed_out:
                completed_at = now if completed_at is None else completed_at
                if now < completed_at + completion_grace_seconds:
                    time.sleep(0.05)
                    continue

        if cleanup_started is None:
            cleanup_started = now
            if timed_out:
                print(f"review queue: launcher timed out after {timeout_seconds:g}s", flush=True)
            if code is None:
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGTERM)
                term_sent.add(child.pid)

        force = now >= cleanup_started + grace_seconds
        if force and code is None:
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
        # Detached descendants reparent here once their parents exit. Stop and
        # reap them even when the original launcher has already exited.
        for pid in map(int, children.read_text().split()):
            if force or pid not in term_sent:
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
                term_sent.add(pid)
        if now >= cleanup_started + grace_seconds + 5:
            print("review queue: launcher descendants could not be stopped", flush=True)
            return UNCLEAN_EXIT
        time.sleep(0.05)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--grace-seconds", type=float, default=30.0)
    parser.add_argument("--timeout-seconds", type=float)
    parser.add_argument("--completion-grace-seconds", type=float, default=6)
    parser.add_argument("--keep-fd", type=int)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("a command is required after --")
    return supervise(
        command,
        args.grace_seconds,
        args.timeout_seconds,
        args.completion_grace_seconds,
        args.keep_fd,
    )


if __name__ == "__main__":
    raise SystemExit(main())
