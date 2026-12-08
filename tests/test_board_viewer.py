"""Exercise the copied viewer against an active board and a finished snapshot."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/local-swarm/scripts"


class BoardViewerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="board ?# ", dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.run_dir = Path(
            subprocess.check_output(
                [
                    sys.executable,
                    SCRIPTS / "swarm.py",
                    "prepare",
                    "--name",
                    "parser-bug-fixes",
                    "--project-root",
                    tmp.name,
                    "--root",
                    tmp.name,
                    "--agents",
                    "1",
                    "--seconds",
                    "5",
                ],
                text=True,
            ).strip()
        )
        self.viewer = [sys.executable, self.run_dir / "serve_board.py"]
        state = json.loads(
            subprocess.check_output(
                [sys.executable, self.run_dir / "swarm.py", "status"]
            )
        )
        self.assertEqual(state["name"], "parser-bug-fixes")
        self.db = Path(state["db"])

    def post(self, *args, text="message"):
        subprocess.run(
            [sys.executable, self.run_dir / "board.py", "post", *args],
            input=text,
            text=True,
            capture_output=True,
            check=True,
        )

    def test_live(self):
        server = subprocess.Popen(self.viewer, stdout=subprocess.PIPE, text=True)
        self.addCleanup(server.stdout.close)
        self.addCleanup(server.wait, timeout=5)
        self.addCleanup(server.terminate)
        url = server.stdout.readline().strip()
        self.assertEqual(urlsplit(url).hostname, "127.0.0.1")
        self.assertNotEqual(urlsplit(url).path, "/")
        http = build_opener(ProxyHandler({}))

        def read(after):
            with http.open(url + f"updates?after={after}", timeout=5) as resp:
                data = json.load(resp)
                self.assertEqual(data["name"], "parser-bug-fixes")
                return data["posts"]

        self.assertEqual(read(0), [])
        self.assertEqual(self.db.stat().st_size, 0)
        self.post("--as", "a", "--topic", "old")
        with closing(sqlite3.connect(self.db)) as reader:
            # Keep an older snapshot open while new commits reside in the WAL.
            reader.execute("begin")
            reader.execute("select * from posts").fetchall()
            self.post("--as", "b", "--reply-to", "1", "--progress", "merged", "fixed=3")
            (reply,) = read(1)
            self.assertEqual((reply["id"], reply["author"], reply["root"]), (2, "b", 1))
            self.assertEqual(
                reply["progress"], {"candidate": "merged", "metrics": [["fixed", 3]]}
            )
            self.assertEqual(read(2), [])
        for request, code in [
            (Request(url + "board.sqlite3"), 404),
            (Request(url + "updates?after=-1"), 400),
            (Request(url + "updates", headers={"Host": "example.com"}), 403),
            (Request(url, method="POST"), 405),
        ]:
            with self.assertRaises(HTTPError) as error:
                http.open(request, timeout=5)
            self.assertEqual(error.exception.code, code)
            error.exception.close()

    def test_dump(self):
        text = "</script><img src=x> & π @NONCE@"
        self.post(
            "--as",
            "a",
            "--topic",
            "test",
            "--progress",
            text,
            "10=2",
            "2=-1e-3",
            "rows reviewed=0",
            text=text,
        )
        dest = self.run_dir / "snapshot.html"
        with closing(sqlite3.connect(self.db)) as db:
            insert = "insert into posts(author,topic,body,root,reply_to) values('b','test',?,1,1)"
            db.executemany(insert, [(str(i),) for i in range(510)])
            db.commit()
            db.execute(insert, ("unfinished",))
            subprocess.run([*self.viewer, "--dump", dest], check=True, timeout=5)
            self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
            content = dest.read_text()
            payload = content.split('id="snapshot">', 1)[1].split("</script>", 1)[0]
            data = json.loads(payload)
            self.assertEqual(data["name"], "parser-bug-fixes")
            rows = data["posts"]
            self.assertEqual(
                (len(rows), rows[0]["body"], rows[-1]["body"]), (511, text, "509")
            )
            self.assertEqual(
                rows[0]["progress"],
                {
                    "candidate": text,
                    "metrics": [["10", 2], ["2", -0.001], ["rows reviewed", 0]],
                },
            )
            self.assertNotIn("progress", rows[1])
            self.assertIn("connect-src 'none'", content)
            for args in (["--archive", "--dump"], ["--dump", self.db]):
                result = subprocess.run(
                    [*self.viewer, *args], capture_output=True, check=False, timeout=5
                )
                self.assertNotEqual(result.returncode, 0)
        html = subprocess.check_output(
            [*self.viewer, self.db, "--archive", "--dump"], timeout=5
        )
        self.assertIn(b"<!doctype html>", html)
        self.assertFalse(self.db.with_suffix(".sqlite3-wal").exists())

    def test_legacy_board(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute(
                """CREATE TABLE posts(
                id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL,
                timestamp TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                topic TEXT NOT NULL, body TEXT NOT NULL, root INTEGER, reply_to INTEGER)"""
            )
        self.post("--as", "a", "--topic", "old")
        subprocess.check_output([*self.viewer, "--archive", "--dump"])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertNotIn(
                "progress", [r[1] for r in db.execute("pragma table_info(posts)")]
            )

        def report(agent):
            self.post(
                "--as", agent, "--reply-to", "1", "--progress", "snapshot", "rows=42"
            )

        with ThreadPoolExecutor(2) as workers:
            list(workers.map(report, "ab"))
        page = json.loads(
            subprocess.check_output([sys.executable, self.run_dir / "board.py", "feed"])
        )
        first, *replies = page["posts"]
        self.assertNotIn("progress", first)
        self.assertEqual(page["next_cursor"], 3)
        self.assertEqual({r["author"] for r in replies}, set("ab"))
        for reply in replies:
            self.assertEqual(reply["progress"]["metrics"], [["rows", 42]])
            self.assertEqual(reply["root"], 1)

    def test_directions(self):
        self.post(
            "--as",
            "a",
            "--topic",
            "baseline",
            "--progress",
            "before",
            "gcc=120",
            "clang=90",
            "bugs fixed=2",
            "--minimize",
            "gcc",
            "clang",
            "--maximize",
            "bugs fixed",
        )
        self.post(
            "--as", "b", "--topic", "submission", "--progress", "after", "gcc=110"
        )
        html = subprocess.check_output([*self.viewer, "--dump"], text=True)
        payload = html.split('id="snapshot">', 1)[1].split("</script>", 1)[0]
        first, second = json.loads(payload)["posts"]
        self.assertEqual(
            first["progress"],
            {
                "candidate": "before",
                "metrics": [["gcc", 120], ["clang", 90], ["bugs fixed", 2]],
                "goals": {"gcc": "min", "clang": "min", "bugs fixed": "max"},
            },
        )
        self.assertNotIn("goals", second["progress"])

    def test_invalid_progress_is_not_posted(self):
        for fields in (
            [],
            ["name"],
            [" ", "x=3"],
            ["a", "=4"],
            ["a", "x"],
            ["a", "x=1", "x=2"],
            ["a", "x=nan"],
            ["a", "x=1e400"],
            ["a", "x=false"],
            ["a", "x=9007199254740993"],
            ["a", "x=1", "--progress", "b", "x=2"],
            ["a", "x=1", "--minimize", "y"],
            ["a", "x=1", "--minimize", "x", "--maximize", "x"],
            ["a", "x=1", "--maximize", "x", "x"],
        ):
            with (
                self.subTest(fields=fields),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                self.post("--as", "a", "--topic", "test", "--progress", *fields)
        with self.assertRaises(subprocess.CalledProcessError):
            self.post("--as", "a", "--topic", "test", "--minimize", "x")
        self.assertEqual(self.db.stat().st_size, 0)
