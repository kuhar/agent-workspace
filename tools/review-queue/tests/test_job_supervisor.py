from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest


def test_supervisor_terminates_child_process_group(tmp_path: Path) -> None:
    child_pid_file = tmp_path / "child.pid"
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "review_queue.job_supervisor",
            "--grace-seconds",
            "0.2",
            "--",
            "bash",
            "-c",
            f"echo $$ > {child_pid_file}; exec sleep 60",
        ]
    )
    deadline = time.monotonic() + 5
    while not child_pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text())

    process.terminate()
    assert process.wait(timeout=5) == 143
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, 0)


@pytest.mark.parametrize("outcome", ["failure", "cancel", "timeout"])
def test_supervisor_reaps_detached_child_holding_output(tmp_path: Path, outcome: str) -> None:
    ready = tmp_path / "helper.pid"
    helper = (
        "import os, signal, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"Path({str(ready)!r}).write_text(str(os.getpid())); time.sleep(60)"
    )
    launcher = (
        "import subprocess, sys, time; from pathlib import Path; "
        f"subprocess.Popen([sys.executable, '-c', {helper!r}], start_new_session=True)\n"
        f"while not Path({str(ready)!r}).exists(): time.sleep(0.01)\n"
        + ("sys.exit(17)" if outcome == "failure" else "time.sleep(60)")
    )
    with subprocess.Popen(
        [
            sys.executable,
            "-m",
            "review_queue.job_supervisor",
            "--grace-seconds",
            "0.1",
            "--timeout-seconds",
            "1",
            "--",
            sys.executable,
            "-c",
            launcher,
        ],
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            deadline = time.monotonic() + 5
            while not ready.exists():
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.01)
            pid = int(ready.read_text())
            if outcome == "cancel":
                process.terminate()
            stdout, _ = process.communicate(timeout=5)
            assert process.returncode == {"failure": 17, "cancel": 143, "timeout": 124}[outcome]
            if outcome == "timeout":
                assert "launcher timed out" in stdout
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        finally:
            if process.poll() is None:
                process.terminate()
            if ready.exists():
                with suppress(ProcessLookupError):
                    os.kill(int(ready.read_text()), signal.SIGKILL)
