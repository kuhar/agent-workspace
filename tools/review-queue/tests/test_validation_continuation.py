from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from test_cleanup_script import LAUNCHER


@pytest.mark.parametrize("failure", ["configure", "compile", "pytest", "missing-workdir", "none"])
def test_validation_failures_reach_session_setup(tmp_path: Path, failure: str) -> None:
    script = LAUNCHER.read_text()
    # Run the actual validation stages, replacing only external tools and setup.
    stages = script.split('phase_start "Build"\n', 1)[1].split(
        'phase_start "Prepare review session"', 1
    )[0]
    harness = r"""
set -euo pipefail
phase_start() { printf '::group::%s\n' "$1"; }
phase_end() { echo '::endgroup::'; }
setup_rocjitsu_env() { :; }
python3() {
  while [[ "$1" != -- ]]; do shift; done
  shift
  "$@"
}
cmake() {
  local code=0
  printf 'cmake start %s\n' "$*"
  if [[ "$*" == '--preset broken' && "$FAILURE" == configure ]]; then
    code=21
  elif [[ "$*" == '--build --preset broken --target all' ]]; then
    # Give the next preset a chance to start if the first build is backgrounded.
    sleep 0.1
    if [[ "$FAILURE" == compile ]]; then
      code=22
    fi
  fi
  printf 'cmake finish %s\n' "$*"
  return "$code"
}
NO_BUILD=0
CCACHE_STATS_LOG=""
RUN_PYTEST=1
CMAKE_BUILD_PRESETS=(broken healthy)
CMAKE_CONFIGURE_ARGS_ARRAY=()
CMAKE_BUILD_TARGET=all
PYTEST_PYTHON=python
PYTEST_ARGS_SPEC=unused
if [[ "$FAILURE" == pytest ]]; then
  PYTEST_CMD='exit 23'
else
  PYTEST_CMD='exit 0'
fi
phase_start Build
"""
    result = subprocess.run(
        [
            "bash",
            "-c",
            harness
            + stages
            + '\necho "SESSION_SETUP_REACHED"\nprintf "%s\\n" "${BUILD_RESULTS[@]}"\n'
            + 'printf "pytest result: %s\\n" "$PYTEST_STATUS"\n',
        ],
        env=os.environ
        | {
            "AGENT_WORKSPACE_DIR": str(LAUNCHER.parents[1]),
            "REVIEW_BUILD_LOCK_DIR": str(tmp_path / "build-lock"),
            "FAILURE": failure,
            "ROCJITSU_SOURCE": str(tmp_path),
            "PYTEST_WORKDIR": str(
                tmp_path / "absent" if failure == "missing-workdir" else tmp_path
            ),
            # An inherited legacy override must not stop code review either.
            "PYTEST_REQUIRED": "1",
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SESSION_SETUP_REACHED" in result.stdout
    assert "healthy: passed" in result.stdout
    assert result.stdout.count("::group::") == result.stdout.count("::endgroup::")
    expected_commands = ["--preset broken"]
    if failure != "configure":
        expected_commands.append("--build --preset broken --target all")
    expected_commands.extend(["--preset healthy", "--build --preset healthy --target all"])
    assert [line for line in result.stdout.splitlines() if line.startswith("cmake ")] == [
        f"cmake {event} {command}" for command in expected_commands for event in ("start", "finish")
    ]
    if failure == "configure":
        assert "broken: configure failed (exit 21, non-blocking)" in result.stdout
    elif failure == "compile":
        assert "broken: build failed (exit 22, non-blocking)" in result.stdout
    elif failure == "pytest":
        assert "pytest result: failed (exit 23, non-blocking)" in result.stdout
    elif failure == "missing-workdir":
        assert "pytest result: failed (exit 1, non-blocking)" in result.stdout
    else:
        assert "broken: passed" in result.stdout
        assert "pytest result: passed" in result.stdout
