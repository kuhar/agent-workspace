import fcntl
import os
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path

import pytest
from test_cleanup_script import LAUNCHER


@pytest.mark.parametrize("project", ["rocjitsu", "iree", "llvm"])
@pytest.mark.parametrize("build_status", [0, 17])
def test_review_launcher_waits_for_and_releases_build_lock(
    tmp_path: Path, project: str, build_status: int
) -> None:
    workspace = LAUNCHER.parents[1]
    script = (workspace / project / "review-pr.sh").read_text()
    if project == "rocjitsu":
        stages = script.split('phase_start "Build"\n', 1)[1].split('phase_start "Python tests"', 1)[
            0
        ]
    else:
        stages = script.split('echo "== Build =="\n', 1)[1].split('echo "== Session =="', 1)[0]

    harness = r"""
set -euo pipefail
phase_start() { :; }
phase_end() { :; }
setup_rocjitsu_env() { :; }
python3() {
  # Run the mocked CMake and Ninja functions in the shell.
  while [[ "$1" != -- ]]; do shift; done
  shift
  "$@"
}
check_build_lock() {
  if [[ ! -f "$TEST_UNLOCKED" ]]; then
    echo 'build started before previous review released lock'
    return 1
  fi
  if flock --nonblock "$REVIEW_BUILD_LOCK_DIR" true; then
    echo 'build ran without owning the lock'
    return 1
  fi
  echo 'build command ran under lock'
}
compile() {
  check_build_lock || return
  if [[ "$TEST_BUILD_STATUS" != 0 ]]; then
    # Model a long-lived helper that inherits the build lock descriptor.
    sleep 30 &
    echo "build helper pid: $!"
  fi
  return "$TEST_BUILD_STATUS"
}
cmake() {
  if [[ "$*" == '--build --preset asan --target all' ]]; then
    compile
  else
    check_build_lock
  fi
}
ninja() { compile; }
NO_BUILD=0
CCACHE_STATS_LOG=""
CMAKE_BUILD_PRESETS=(default asan)
CMAKE_CONFIGURE_ARGS_ARRAY=()
CMAKE_BUILD_TARGET=all
BUILD_TARGETS=check-mlir
"""
    lock_dir = tmp_path / "lock"
    lock_dir.mkdir()
    unlocked = tmp_path / "unlocked"
    log = tmp_path / "launcher.log"
    fd = os.open(lock_dir, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with (
            log.open("w") as output,
            subprocess.Popen(
                [
                    "bash",
                    "-c",
                    harness + stages + '\nflock --nonblock "$REVIEW_BUILD_LOCK_DIR" true\n',
                ],
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=os.environ
                | {
                    "AGENT_WORKSPACE_DIR": str(workspace),
                    "REVIEW_BUILD_LOCK_DIR": str(lock_dir),
                    "TEST_UNLOCKED": str(unlocked),
                    "TEST_BUILD_STATUS": str(build_status),
                    "ROCJITSU_SOURCE": str(tmp_path),
                    "BUILD_DIR": str(tmp_path),
                },
            ) as process,
        ):
            try:
                deadline = time.monotonic() + 5
                while "waiting for review build lock:" not in log.read_text():
                    assert process.poll() is None and time.monotonic() < deadline, log.read_text()
                    time.sleep(0.01)
                unlocked.touch()
                fcntl.flock(fd, fcntl.LOCK_UN)
                expected_status = 0 if project == "rocjitsu" else build_status
                assert process.wait(timeout=5) == expected_status, log.read_text()
                if build_status:
                    helper_pid = int(log.read_text().split("build helper pid: ", 1)[1].split()[0])
                    os.kill(helper_pid, 0)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
    finally:
        os.close(fd)

    expected_commands = 4 if project == "rocjitsu" else 1
    assert log.read_text().count("build command ran under lock") == expected_commands


def test_build_deadline_stops_build_and_releases_lock(tmp_path: Path) -> None:
    workspace = LAUNCHER.parents[1]
    script = r"""
source "$AGENT_WORKSPACE_DIR/scripts/review-build-lock.sh"
acquire_review_build_lock
(( REVIEW_BUILD_DEADLINE - SECONDS == 600 ))
REVIEW_BUILD_DEADLINE=$((SECONDS + 1))
status=0
run_review_build_command sleep 30 || status=$?
[[ "$status" == 124 ]]
status=0
run_review_build_command touch "$REVIEW_BUILD_LOCK_DIR/extra-preset" || status=$?
[[ "$status" == 124 && ! -e "$REVIEW_BUILD_LOCK_DIR/extra-preset" ]]
release_review_build_lock
flock --nonblock "$REVIEW_BUILD_LOCK_DIR" true
"""
    result = subprocess.run(
        ["bash", "-euc", script],
        env=os.environ
        | {"AGENT_WORKSPACE_DIR": str(workspace), "REVIEW_BUILD_LOCK_DIR": str(tmp_path / "lock")},
        capture_output=True,
        text=True,
        timeout=8,
    )
    assert result.returncode == 0, result.stdout + result.stderr
