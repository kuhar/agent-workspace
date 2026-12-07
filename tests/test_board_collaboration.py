"""Exercise the private board across processes, the web API and offline search."""

import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/local-swarm/scripts"


class CollaborationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run_dir = Path(tmp.name) / "run"
        shutil.copytree(SCRIPTS, self.run_dir)
        self.state = self.run_dir / "window.json"
        self.state.write_text('{"agents":3}')
        self.cli = [sys.executable, self.run_dir / "board.py"]

    def call(self, *args, text=None):
        result = subprocess.run(
            [*self.cli, *map(str, args)],
            text=True,
            input=text,
            capture_output=True,
            check=True,
            timeout=10,
        )
        return json.loads(result.stdout)

    def issue(self, *args, actor="w01"):
        return self.call("issue", "--actor", actor, *args)

    def send(self, text, *args, author="w02"):
        return self.call(
            "post", "--as", author, *(args or ["--topic", "results"]), text=text
        )

    def start(self, cmd):
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, text=True, cwd=self.run_dir
        )
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(proc.terminate)
        return proc

    def waiting(self, name, after=0):
        task = self.start(
            [*self.cli, "inbox", "--as", name, "--wait", "30", "--after", str(after)]
        )
        end = time.monotonic() + 5
        while name not in self.call("here")["here"]:
            self.assertLess(time.monotonic(), end)
        return task

    def test_delivery(self):
        one = self.waiting("w01")
        with self.assertRaises(subprocess.CalledProcessError):
            self.call("inbox", "--as", "w01", "--wait", "1")
        with self.assertRaises(subprocess.CalledProcessError):
            self.send("@w10 typo")
        self.assertEqual(self.send("quoted @everyone and someone@here"), {"id": 1})
        sent = self.send("@here, @w03 @w01 @w02: Review #1", "--reply-to", 1)
        self.assertEqual(
            sent, {"id": 2, "recipients": ["w01", "w03"], "notified": ["w01"]}
        )
        reply = json.loads(one.communicate(timeout=4)[0])
        self.assertEqual(reply["next_cursor"], 2)
        self.assertEqual(reply["posts"][0]["reply_to"], 1)
        self.assertEqual(self.call("inbox", "--as", "w03"), reply)
        self.assertFalse(self.call("inbox", "--as", "coordinator")["posts"])
        self.assertEqual(
            self.send("@everyone stop")["recipients"], ["coordinator", "w01", "w03"]
        )
        self.assertEqual(self.call("inbox", "--as", "w01", "--limit", 1), reply)
        self.assertEqual(
            self.call("inbox", "--as", "w01", "--after", 2)["next_cursor"], 3
        )
        self.assertEqual(
            self.call("inbox", "--as", "w02", "--after", 2),
            {"posts": [], "next_cursor": 2},
        )
        gone = self.waiting("w02")
        gone.kill()
        gone.wait(timeout=5)
        self.assertEqual(self.call("here"), {"here": []})
        waiter = self.waiting("w02")
        self.state.write_text('{"agents":3,"closed":true}')
        self.assertTrue(json.loads(waiter.communicate(timeout=4)[0])["closed"])

    def test_issues(self):
        one = self.issue("create", "Parser", "-t", "bug", "-p", "P0", "--silent")
        two = self.issue("create", "--title", "Cache", "--parent", one, "--json")["id"]
        self.issue("dep", "add", one, two, "--type", "blocks")
        self.assertEqual(
            self.issue("list", "--parent", one, "--title-contains", "ca")["total"], 1
        )
        self.assertEqual(self.issue("list", "-s", "blocked")["issues"][0]["id"], one)
        self.assertEqual(self.issue("ready")[0]["id"], two)
        for args in (
            ("dep", "add", two, one),
            ("close", one),
            ("update", one, "-s", "closed"),
            ("create", "bad", "--parent", 20),
            ("comments", "add", two, "@w99 bad"),
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                self.issue(*args)
        self.assertEqual(self.call("feed")["next_cursor"], 3)
        self.issue("update", two, "-s", "in_progress", "--notes", "original")

        def edit(n):
            return self.issue(
                "update",
                two,
                "--append-notes",
                str(n),
                "--add-label",
                str(n),
                actor=f"w0{n}",
            )

        with ThreadPoolExecutor(3) as pool:
            list(pool.map(edit, range(1, 4)))
        (state,) = self.issue("show", two)
        self.assertEqual(state["status"], "in_progress")
        self.assertEqual(state["labels"], ["1", "2", "3"])
        self.assertCountEqual(state["notes"].splitlines(), ["original", "1", "2", "3"])
        self.assertEqual(self.issue("show", one)[0]["children"], [two])
        comment = self.issue("comments", "add", two, "@w02 cache scoreboard #1")
        self.issue("close", two, "-r", "See #" + str(comment["id"]))
        self.assertEqual(self.issue("ready")[0]["id"], one)
        self.assertEqual(self.issue("list", "--all")["total"], 2)
        self.assertEqual(self.issue("list")["total"], 1)
        query = "label:3 status:closed to:w02 scorebaord"
        self.assertEqual(self.call("search", query)["posts"][0]["id"], comment["id"])
        match = self.issue("search", query)
        self.assertEqual(match["issues"][0]["match_id"], comment["id"])
        self.assertEqual(match["corrections"], [["scorebaord", "scoreboard"]])
        self.issue("reopen", two, "--reason", "Check guard")
        self.assertEqual(self.issue("list", "-s", "blocked")["total"], 1)
        self.issue("dep", "remove", one, two)
        self.issue("close", one, "--reason", "Verified independently")
        self.assertEqual(self.issue("list", "-s", "blocked")["total"], 0)

    def test_search(self):
        self.send("vector scoreboard")
        self.send("scoreboard " + "log " * 50 + "vector", "--reply-to", 1)
        self.send("scoreboard near vector #10")
        self.send("Scoreboard near vector #1", "--topic", "cache path")
        self.issue("create", "test", "-d", "vector", "-l", "parser,io")
        self.send(
            "@w01 scoreboard gfx1250 123abc45",
            "--reply-to",
            5,
            "--progress",
            "candidate-A",
            "rows=42",
            "rate=0.000001",
            "tiny=1e-7",
        )
        self.issue("update", 5, "--notes", "stable latency")
        self.send("stale")
        cases = {
            "vector scoreboard": [1, 4, 3, 2],
            "vector scorebaord": [1, 4, 3, 2],
            "scorebord vector": [4, 3, 1, 2],
            '"vector scoreboard"': [1],
            '"scorebaord"': [],
            "stale latency": [],
            "gfx1251": [],
            "123acb4": [],
            "123abc": [6],
            "#1": [1, 4, 2],
            "#10": [3],
            "id:#1": [1],
            'topic:"cache path" -failed': [4],
            "thread:5 from:w02 has:ping has:issue label:io": [6],
            "has:progress candidate-a rows=42": [6],
            "rate=0.000001 tiny=1e-7": [6],
            "to:w01 status:ready": [6],
            "status:open vector scoreboard": [],
        }
        for query, ids in cases.items():
            with self.subTest(query=query):
                self.assertEqual(
                    [p["id"] for p in self.call("search", query)["posts"]], ids
                )
        page = self.call("search", "vector scoreboard", "--limit", 2)
        self.assertEqual(page["next_offset"], 2)
        page = self.call("search", "vector scoreboard", "--offset", 2)
        self.assertEqual([p["id"] for p in page["posts"]], [3, 2])
        self.assertIsNone(page["next_offset"])
        # Test the identical fixtures against the HTML export's JS when available.
        if shutil.which("node"):
            engine = (SCRIPTS / "board_search.js").read_text()
            engine += """
                const {posts,queries} = JSON.parse(require('fs').readFileSync(0));
                const issues = new Map();
                for (const p of posts) {
                  if (p.issue) issues.set(p.root,p.issue);
                  p.index=indexPost(p);
                }
                console.log(JSON.stringify(queries.map(q =>
                  offlineSearch(posts,issues,q,posts).map(([id]) => id))));
            """
            data = json.dumps(
                {"posts": self.call("feed")["posts"], "queries": list(cases)}
            )
            js = subprocess.check_output(["node", "-e", engine], input=data, text=True)
            self.assertEqual(json.loads(js), list(cases.values()))

    def test_web_posts_and_search(self):
        # Serve with the installed code, writing only to the specified run.
        srv = [sys.executable, SCRIPTS / "serve_board.py", self.run_dir, "--write"]
        for option in ("--archive", "--dump"):
            self.assertNotEqual(
                subprocess.run(
                    [*srv, option], capture_output=True, check=False
                ).returncode,
                0,
            )
        url = self.start(srv).stdout.readline().strip()
        origin = "http://" + urlsplit(url).netloc
        http = build_opener(ProxyHandler({}))

        def web(data, source=origin, content="application/json"):
            req = Request(
                url + "post",
                json.dumps(data).encode(),
                {"Origin": source, "Content-Type": content},
            )
            with http.open(req, timeout=5) as resp:
                return json.load(resp)

        body = {"topic": "Evidence", "body": "@w01 vector scoreboard"}
        for args in (
            (body, "null"),
            (body, origin, "text/plain"),
            ({**body, "author": "w02"},),
            ({"reply_to": True, "body": "bad"},),
            ({"reply_to": 30, "body": "unknown"},),
        ):
            with self.assertRaises(HTTPError) as error:
                web(*args)
            self.assertIn(error.exception.code, (400, 403))
            error.exception.close()
        waiter = self.waiting("w01")
        self.assertEqual(web(body)["notified"], ["w01"])
        post = json.loads(waiter.communicate(timeout=4)[0])["posts"][0]
        self.assertEqual((post["id"], post["author"]), (1, "user"))
        self.issue("create", "Guard", "--silent")
        self.assertEqual(web({"reply_to": 2, "body": "scoreboard #1"})["id"], 3)

        def hits(**args):
            with http.open(url + "search?" + urlencode(args), timeout=5) as resp:
                return json.load(resp)

        self.assertEqual(
            hits(q="from:user scorebaord", through=2),
            [[1, {"scorebaord": "scoreboard"}]],
        )
        self.assertEqual(hits(q="#1", through=3, view="issues"), [[3, {}]])
        self.assertEqual(hits(q="#1", through=3, agent="w01"), [])
        self.assertEqual(self.call("thread", 3)["posts"][-1]["author"], "user")
