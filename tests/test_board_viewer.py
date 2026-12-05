"""Exercise the copied viewer against an active board and a finished snapshot."""

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/slop-swarm/scripts"


class BoardViewerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="board ?# ")
        self.addCleanup(tmp.cleanup)
        self.run_dir = Path(
            subprocess.check_output(
                [
                    sys.executable,
                    SCRIPTS / "swarm.py",
                    "prepare",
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
        self.db = self.run_dir / "board.sqlite3"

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
                return json.load(resp)["posts"]

        self.assertEqual(read(0), [])
        self.assertFalse(self.db.exists())
        self.post("--as", "a", "--topic", "old")
        with closing(sqlite3.connect(self.db)) as reader:
            # Keep an older snapshot open while new commits reside in the WAL.
            reader.execute("begin")
            reader.execute("select * from posts").fetchall()
            self.post("--as", "b", "--reply-to", "1")
            (reply,) = read(1)
            self.assertEqual((reply["id"], reply["author"], reply["root"]), (2, "b", 1))
            self.assertEqual(read(2), [])
        for request, code in [
            (Request(url + "board.sqlite3"), 404),
            (Request(url + "updates?after=-1"), 400),
            (Request(url + "updates", headers={"Host": "example.com"}), 403),
            (Request(url, method="POST"), 501),
        ]:
            with self.assertRaises(HTTPError) as error:
                http.open(request, timeout=5)
            self.assertEqual(error.exception.code, code)
            error.exception.close()

    def test_dump(self):
        text = "</script><img src=x> & π @NONCE@"
        self.post("--as", "a", "--topic", "test", text=text)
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
            rows = json.loads(payload)["posts"]
            self.assertEqual(
                (len(rows), rows[0]["body"], rows[-1]["body"]), (511, text, "509")
            )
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
        self.assertFalse(self.db.with_name("board.sqlite3-wal").exists())
