"""Test the shared window and compatibility with an existing exclusive flock."""

import fcntl
import json
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "skills/slop-swarm/scripts/swarm.py"


class SwarmTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="swarm test ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lock = self.root / "suite.lock"
        self.lock.touch()

    def prepare(self, count, seconds):
        result = subprocess.check_output(
            [
                sys.executable,
                SCRIPT,
                "prepare",
                "--agents",
                str(count),
                "--seconds",
                str(seconds),
                "--root",
                self.root,
                "--lock",
                self.lock,
            ],
            text=True,
            timeout=30,
        )
        self.path = Path(result.strip())
        self.assertEqual(self.path.parent, self.root.resolve())
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o700)

    def call(self, *args):
        return subprocess.run(
            [sys.executable, self.path / "swarm.py", *args],
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )

    def test_barrier_lock_and_close(self):
        self.prepare(2, 60)
        self.assertNotEqual(self.call("locked", "true").returncode, 0)
        with ThreadPoolExecutor(1) as pool:
            first = pool.submit(self.call, "ready", "w01")
            until = time.monotonic() + 5
            while True:
                state = json.loads(self.call("status").stdout)
                if state["waiting"] == ["w02"]:
                    break
                self.assertLess(time.monotonic(), until)
            self.assertIsNone(state["start"])
            self.assertFalse(first.done())
            self.assertNotEqual(self.call("ready", "w01").returncode, 0)
            second = json.loads(self.call("ready", "w02").stdout)
            self.assertEqual(
                json.loads(first.result().stdout)["deadline"], second["deadline"]
            )
            self.assertEqual(second["deadline"] - second["start"], 60)
        # A separate open of the same lock must conflict in the child.
        held = self.call("locked", "flock", "-n", "-E", "42", self.lock, "true")
        self.assertEqual(held.returncode, 42, held.stderr)
        self.call("locked", "true").check_returncode()
        self.call("close").check_returncode()
        self.assertNotEqual(self.call("locked", "true").returncode, 0)

    def test_waiter_cannot_run_past_deadline(self):
        self.prepare(1, 2)
        with self.lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.call("ready", "w01").check_returncode()
            result = self.call("locked", "touch", self.path / "late")
            self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.path / "late").exists())
        self.assertEqual(json.loads(self.call("status").stdout)["remaining"], 0)
        self.assertEqual(json.loads(self.call("queue").stdout), [])

    def enqueue(self, label):
        job = subprocess.Popen(
            [
                sys.executable,
                self.path / "swarm.py",
                "locked",
                "--label",
                label,
                "true",
            ]
        )
        self.addCleanup(job.wait, timeout=10)
        self.addCleanup(job.kill)
        until = time.monotonic() + 5
        while True:
            waiting = json.loads(self.call("queue").stdout)
            if any(j["label"] == label for j in waiting):
                return job
            self.assertLess(time.monotonic(), until)

    def test_builds_and_benchmarks_queue_together(self):
        self.prepare(1, 60)
        self.call("ready", "w01").check_returncode()
        with self.lock.open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            build = self.enqueue("build")
            cancelled = self.enqueue("cancelled")
            bench = self.enqueue("benchmark")
            cancelled.kill()
            cancelled.wait(timeout=5)
            jobs = json.loads(self.call("queue").stdout)
            self.assertEqual([j["label"] for j in jobs], ["build", "benchmark"])
            self.assertTrue(all(j["start"] is None for j in jobs))
        self.assertEqual(build.wait(timeout=5), 0)
        self.assertEqual(bench.wait(timeout=5), 0)
        jobs = [
            json.loads(s) for s in (self.path / "jobs.jsonl").read_text().splitlines()
        ]
        self.assertEqual([j["label"] for j in jobs], ["build", "benchmark"])
        self.assertLessEqual(jobs[0]["end"], jobs[1]["start"])
        self.assertEqual(json.loads(self.call("queue").stdout), [])
