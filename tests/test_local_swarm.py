"""Test explicit invocation, the shared window and the exclusive flock."""

import fcntl
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "skills/local-swarm"
SCRIPT = SKILL / "scripts/swarm.py"


class InvocationTests(unittest.TestCase):
    def test_explicit_only(self):
        header = (SKILL / "SKILL.md").read_text().split("---", 2)[1]
        self.assertIn("disable-model-invocation: true", header.splitlines())
        policy = (SKILL / "agents/openai.yaml").read_text()
        self.assertIn("policy:\n  allow_implicit_invocation: false", policy)


class SwarmTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="swarm test ", dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.lock = self.root / "suite.lock"
        self.lock.touch()

    def prepare(self, count, seconds, *options):
        result = subprocess.check_output(
            [
                sys.executable,
                SCRIPT,
                "prepare",
                "--agents",
                str(count),
                "--seconds",
                str(seconds),
                "--project-root",
                self.root,
                "--root",
                self.root,
                "--lock",
                self.lock,
                *options,
            ],
            text=True,
            timeout=30,
        )
        self.path = Path(result.strip())
        self.assertEqual(self.path.parent, self.root.resolve() / ".agent-board")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o700)

    def call(self, *args):
        return subprocess.run(
            [sys.executable, self.path / "swarm.py", *args],
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )

    def test_plain_command_and_worker_identity_in_two_runs(self):
        self.prepare(1, 60)
        first = self.path
        self.prepare(1, 60)
        second = self.path
        (self.root / "agent-board").symlink_to(
            SKILL.parent / "agent-board/scripts/board.py"
        )

        def board(bin_dir, cwd, *args):
            env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
            env.pop("BOARD_ACTOR", None)
            return json.loads(
                subprocess.check_output(
                    ["agent-board", *args],
                    cwd=cwd,
                    env=env,
                    stderr=subprocess.PIPE,
                    timeout=5,
                )
            )

        for run in (first, second):
            self.assertFalse((run / "bin/board").exists())
            scratch = Path(json.loads((run / "window.json").read_text())["scratch"])
            work = scratch / "w01" / "build"
            work.mkdir(parents=True)
            self.assertEqual(board(run / "bin", work, "where")["run"], str(run))
            self.assertEqual(board(self.root, work, "where")["run"], str(run))
            board(self.root, work, "post", "--title", "Test", run.name)
            rows = board(run / "bin", work, "read")["posts"]
            self.assertEqual(
                [(p["author"], p["body"]) for p in rows], [("w01", run.name)]
            )
            self.assertEqual(scratch.parent, self.root)
            self.assertFalse(list(scratch.rglob("*.sqlite3")))
            db = Path(board(self.root, work, "where")["db"])
            self.assertEqual(db.parent, self.root / ".agent-board")
            subprocess.run(
                [sys.executable, run / "swarm.py", "close"],
                check=True,
                capture_output=True,
            )
            viewer = [sys.executable, run / "serve_board.py", scratch / "campaign"]
            self.assertIn(
                run.name, subprocess.check_output([*viewer, "--dump"], text=True)
            )
            self.assertFalse((run / "board.sqlite3").exists())
            (scratch / "campaign").unlink()
            with self.assertRaises(subprocess.CalledProcessError):
                board(self.root, work, "where")
            work.rmdir()
            work.parent.rmdir()
            scratch.rmdir()
            self.assertEqual(
                board(self.root, self.root, "--db", db, "thread", "1")["posts"], rows
            )
            board(
                self.root,
                self.root,
                "--db",
                db,
                "--as",
                "coordinator",
                "reply",
                "1",
                "Follow-up",
            )
            html = subprocess.check_output(
                [self.root / "agent-board", "--db", db, "serve", "--dump"],
                cwd=self.root,
                text=True,
            )
            self.assertIn(run.name, html)
            self.assertIn("Follow-up", html)
        with self.assertRaises(subprocess.CalledProcessError):
            board(first / "bin", second, "read")
        # Isolate discovery even if a tracker exists above the fixture.
        board(self.root, self.root, "init", self.root)
        self.assertEqual(
            board(self.root, self.root, "where")["run"], str(self.root / ".agent-board")
        )

    def test_barrier_lock_and_close(self):
        self.prepare(2, 60, "--arrival-timeout", "10")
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

    def test_missing_worker_releases_peers_without_starting(self):
        self.prepare(3, 60, "--arrival-timeout", "2")
        with ThreadPoolExecutor(2) as pool:
            workers = [pool.submit(self.call, "ready", w) for w in ("w01", "w02")]
            for worker in workers:
                self.assertNotEqual(worker.result().returncode, 0)
        state = json.loads(self.call("status").stdout)
        self.assertTrue(state["closed"])
        self.assertIsNone(state["start"])
        self.assertEqual(state["waiting"], ["w03"])
        self.assertNotEqual(self.call("ready", "w03").returncode, 0)
        feed = json.loads(
            subprocess.check_output(
                [sys.executable, self.path / "board.py", "feed", "--after", "0"]
            )
        )
        stops = [p["body"] for p in feed["posts"] if p["topic"] == "stop"]
        self.assertEqual(len(stops), 1)
        self.assertIn("w03", stops[0])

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
