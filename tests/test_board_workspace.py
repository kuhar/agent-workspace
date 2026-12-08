"""Durable boards and private swarm boards must never be mixed."""

import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

SKILLS = Path(__file__).resolve().parents[1] / "skills"


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        # A developer may point TMPDIR inside a checkout or private swarm.
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.board = self.root / "board"
        self.board.symlink_to(SKILLS / "agent-board/scripts/board.py")
        self.workspace = self.root / "Agent Workspace"
        self.repo = self.workspace / "repo"
        self.repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.db = self.workspace / ".agent-board"

    def call(self, *args, cwd=None):
        out = subprocess.check_output(
            [self.board, *args], cwd=cwd or self.repo, stderr=subprocess.PIPE, timeout=5
        )
        return json.loads(out)

    def test_checkout_and_private_run(self):
        # Even a checkout with its own apparent board must not take precedence.
        decoy = self.repo / ".agent-board"
        decoy.mkdir(mode=0o700)
        (decoy / "board.json").write_text("{}")
        work = self.repo / "nested"
        work.mkdir()
        (work / ".git").write_text("gitdir: ../.git\n")
        with self.assertRaises(subprocess.CalledProcessError):
            self.call("init", self.repo)
        result = self.call("init", cwd=work)
        self.assertEqual(Path(result["run"]), self.db)
        self.assertEqual(self.call("init"), result)
        fake = self.repo / "local-swarm.fixture"
        fake.mkdir(mode=0o700)
        (fake / "window.json").write_text("{}")
        (fake / "board.py").touch()
        self.assertEqual(self.call("where", cwd=fake), result)
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o700)
        self.call(
            "--as", "worker", "issue", "create", "Durable", "--status", "in_progress"
        )
        self.assertEqual(
            self.call("issue", "show", "1", cwd=work)[0]["title"], "Durable"
        )
        self.assertFalse((decoy / "board.sqlite3").exists())
        run = Path(
            subprocess.check_output(
                [
                    SKILLS / "local-swarm/scripts/swarm.py",
                    "prepare",
                    "--root",
                    self.workspace,
                    "--seconds",
                    "10",
                    "--agents",
                    "1",
                ],
                text=True,
            ).strip()
        )
        worker = run / "w01"
        worker.mkdir()
        self.assertEqual(Path(self.call("where", cwd=worker)["run"]), run)
        self.assertEqual(
            self.call("agents", cwd=worker)["agents"], ["coordinator", "w01"]
        )
        with self.assertRaises(subprocess.CalledProcessError):
            self.call("init", cwd=worker)
        subprocess.run(["git", "init", "-q", worker], check=True)
        env = {**os.environ, "BOARD_ACTOR": "outside"}
        subprocess.run(
            [self.board, "issue", "create", "Private"],
            cwd=worker,
            env=env,
            check=True,
            capture_output=True,
        )
        self.assertEqual(self.call("feed", cwd=worker)["posts"][0]["author"], "w01")
        campaign = json.loads(
            subprocess.check_output(
                [
                    run / "bin/board",
                    "--as",
                    "coordinator",
                    "issue",
                    "create",
                    "Campaign",
                    "--silent",
                ],
                cwd=self.repo,
            )
        )
        self.assertEqual(
            self.call("issue", "show", str(campaign), cwd=worker)[0]["title"],
            "Campaign",
        )
        (run / "window.json").unlink()
        with self.assertRaises(subprocess.CalledProcessError) as error:
            subprocess.run(
                [run / "bin/board", "--as", "coordinator", "issue", "close", "1"],
                cwd=self.repo,
                check=True,
                capture_output=True,
            )
        self.assertIn(b"incomplete swarm board", error.exception.stderr)
        self.assertEqual([p["topic"] for p in self.call("feed")["posts"]], ["Durable"])

    def test_refuses_untrusted_or_incomplete_board(self):
        self.db.symlink_to(self.root)
        with self.assertRaises(subprocess.CalledProcessError):
            self.call("init")
        self.db.unlink()
        self.db.mkdir(mode=0o700)
        with self.assertRaises(subprocess.CalledProcessError):
            self.call("where")
        self.db.rmdir()
        self.assertEqual(Path(self.call("init", self.workspace)["run"]), self.db)
        target = self.root / "other.sqlite3"
        target.touch()
        link = self.db / "board.sqlite3"
        link.symlink_to(target)
        for args in (["read"], ["serve"], ["serve", "--dump"]):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                self.call(*args)
            self.assertIn(b"linked board", caught.exception.stderr)
        link.unlink()
        self.db.chmod(0o755)
        with self.assertRaises(subprocess.CalledProcessError):
            self.call("read")

    def test_shared_temporary_parent(self):
        # Simulate /tmp inside a private enclosing fixture.
        self.workspace.chmod(0o1777)
        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.call("init")
        self.assertIn(b"shared directory", error.exception.stderr)
        self.assertFalse(self.db.exists())
        self.db.mkdir(mode=0o700)
        (self.db / "board.json").write_text("{}")
        with self.assertRaises(subprocess.CalledProcessError):
            self.call("where")
        sub = self.workspace / "project"
        sub.mkdir()
        self.assertEqual(Path(self.call("init", cwd=sub)["run"]), sub / ".agent-board")

    def test_reachable_workspace_author(self):
        self.assertEqual(Path(self.call("init", self.workspace)["run"]), self.db)
        for name in ("sam.dev", "all", "here", "everyone"):
            with self.assertRaises(subprocess.CalledProcessError) as error:
                self.call("--as", name, "issue", "create", "Unreachable")
            self.assertIn(b"inbox name", error.exception.stderr)
        self.call("--as", "sam-dev", "issue", "create", "Review")
        self.assertEqual(self.call("agents")["agents"], ["sam-dev"])
        self.call("--as", "peer", "send", "--to", "sam-dev", "--text", "See #1")
        self.assertEqual(self.call("--as", "sam-dev", "inbox")["next_cursor"], 2)

    def test_workspace_broadcast_and_web(self):
        self.assertEqual(Path(self.call("init", self.workspace)["run"]), self.db)
        self.assertEqual(Path(self.call("where")["run"]), self.db)
        src = self.root / "beads.db"
        with closing(sqlite3.connect(src)) as db:
            db.executescript("""
                CREATE TABLE issues(id,title,status,priority,issue_type,created_at,created_by);
                INSERT INTO issues VALUES ('old-x','Old','open',2,'bug','2026-01-01','former-author');
            """)
        self.call("issue", "import", src)
        self.assertEqual(self.call("agents")["agents"], [])
        result = self.call(
            "--as", "peer", "send", "--target", "worker", "--message", "Local"
        )
        self.assertEqual(result["recipients"], ["worker"])
        self.assertEqual(self.call("peers")["agents"], ["peer"])
        received = self.call("--as", "worker", "recv", "--timeout-ms", "25")
        self.assertEqual(received["posts"][0]["id"], result["id"])
        self.assertEqual(
            self.call(
                "--as",
                "worker",
                "receive",
                "--after",
                str(received["next_cursor"]),
                "--timeout-ms",
                "25",
            )["posts"],
            [],
        )
        self.assertEqual(
            self.call("--as", "worker", "post", "@everyone Hello")["recipients"],
            ["peer"],
        )
        with subprocess.Popen(
            [self.board, "serve", "--write"],
            cwd=self.repo,
            stdout=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                url = proc.stdout.readline().strip()
                request = Request(
                    url + "post",
                    data=b'{"reply_to":3,"body":"@peer Done"}',
                    headers={
                        "Origin": "http://" + urlsplit(url).netloc,
                        "Content-Type": "application/json",
                    },
                )
                with urlopen(request, timeout=5) as result:
                    self.assertEqual(json.load(result)["recipients"], ["peer"])
            finally:
                proc.terminate()
                proc.wait(timeout=5)
        export = self.root / "snapshot.html"
        subprocess.run(
            [self.board, "serve", "--dump", export], cwd=self.repo, check=True
        )
        data = json.loads(
            export.read_text().split('id="snapshot">')[1].split("</script>")[0]
        )
        self.assertEqual(data["name"], "agent-workspace")
        self.assertTrue(data["workspace"])
        self.assertEqual(data["posts"][-1]["author"], "user")
        self.assertEqual(os.stat(export).st_mode & 0o077, 0)
