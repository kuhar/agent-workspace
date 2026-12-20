from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from test_cleanup_script import LAUNCHER


def test_launcher_locale_shares_ccache_across_environments(tmp_path: Path) -> None:
    compiler = shutil.which("clang++-23")
    ccache = shutil.which("ccache")
    if compiler is None or ccache is None:
        pytest.skip("clang++-23 and ccache are required for the locale integration test")
    source = tmp_path / "probe.cpp"
    source.write_text("int value() { return 42; }\n")
    config = tmp_path / "ccache.conf"
    config.write_text("")
    # Run the launcher's startup before its argument handling and review side effects.
    startup = LAUNCHER.read_text().split("\nusage() {", 1)[0]
    env = {key: value for key, value in os.environ.items() if not key.startswith("CCACHE_")}
    env.update(CCACHE_DIR=str(tmp_path / "cache"), CCACHE_CONFIGPATH=str(config))
    for inherited in ("C", "C.UTF-8"):
        subprocess.run(
            [
                "bash",
                "-euc",
                startup + '\nexec "$@"',
                "probe",
                ccache,
                compiler,
                "-c",
                str(source),
                "-o",
                str(tmp_path / "probe.o"),
            ],
            env=env | dict.fromkeys(("LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES"), inherited),
            check=True,
            capture_output=True,
        )
    result = subprocess.run(
        [ccache, "--print-stats"], env=env, check=True, capture_output=True, text=True
    )
    stats = {
        key: int(value) for key, value in (line.split() for line in result.stdout.splitlines())
    }
    assert stats["cache_miss"] == 1
    assert stats["direct_cache_hit"] == 1


def test_launcher_environment_runs_shared_asan_binary(tmp_path: Path) -> None:
    compiler = shutil.which("clang++-23")
    if compiler is None:
        pytest.skip("clang++-23 is required for the sanitizer runtime integration test")
    source = tmp_path / "probe.cpp"
    source.write_text("int main() { return 0; }\n")
    binary = tmp_path / "probe"
    subprocess.run(
        [compiler, "-fsanitize=address", "-shared-libsan", str(source), "-o", str(binary)],
        check=True,
        capture_output=True,
    )
    # Exercise the actual setup function without fetching a PR or launching reviewers.
    script = LAUNCHER.read_text()
    setup = (
        "setup_rocjitsu_env() {"
        + script.split("setup_rocjitsu_env() {", 1)[1].split("\n}\n", 1)[0]
        + "\n}\n"
    )
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(
        REVIEW_PARENT=str(tmp_path),
        BUILD_DIR=str(tmp_path / "build"),
        VENV_DIR=str(tmp_path / "venv"),
        ASAN_OPTIONS="detect_leaks=0",
    )
    result = subprocess.run(
        ["bash", "-euc", setup + '\nsetup_rocjitsu_env\nexec "$1"', "probe", str(binary)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
