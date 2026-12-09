"""Exercise the private board across processes, the web API and offline search."""

import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/agent-board/scripts"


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

    def test_export_complete_snapshot_while_writers_continue(self):
        self.assertEqual(subprocess.check_output([*self.cli, "export"]), b"")
        self.issue("create", "Bug")
        self.issue("close", "1", "--reason", "Fixed\nVerified ✓")
        self.assertEqual(self.call("issue", "export"), self.issue("show", 1))
        db = sqlite3.connect(self.run_dir / "board.sqlite3")
        self.addCleanup(db.close)
        with db:
            db.executemany(
                "INSERT INTO posts(author,topic,body,root,reply_to) VALUES('w01','Bug',?,1,1)",
                [("log\n" + "x" * 4096,)] * 300,
            )
        # Reading the first line guarantees export has picked its last ID.
        with subprocess.Popen([*self.cli, "export"], stdout=subprocess.PIPE) as proc:
            first = json.loads(proc.stdout.readline())
            self.assertEqual(first["id"], 1)
            self.send("Later")
            self.assertEqual(
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0], 0
            )
            rows = [json.loads(line) for line in proc.stdout]
        self.assertEqual(proc.returncode, 0)
        self.assertEqual([p["id"] for p in rows], list(range(2, 303)))
        self.assertEqual(rows[0]["body"], "Fixed\nVerified ✓")
        self.assertEqual(self.call("export", "--after", 302)["id"], 303)

    def test_short_forms_and_inert_examples(self):
        def board(*args):
            return self.call("--as", "w02", *args)

        board("post", "--title", "Tiling", "Vector hits cache")
        self.assertEqual(board("reply", 1, "@w01 Agreed")["recipients"], ["w01"])
        self.assertEqual(board("search", "vector", "AND", "cache")["posts"][0]["id"], 1)
        self.assertEqual(board("notify", "--listening", "Testing")["recipients"], [])
        all_others = ["coordinator", "w01", "w03"]
        self.assertEqual(board("post", "@all Testing")["recipients"], all_others)
        self.assertEqual(board("notify", "--all", "Testing")["recipients"], all_others)
        self.assertEqual(board("post", "Thanks @w01!")["recipients"], ["w01"])
        self.assertNotIn("recipients", board("report", "Trial @everyone", "score=3"))
        self.assertEqual(board("post", "Review @w01's patch")["recipients"], ["w01"])
        for sample in ("\n> Try `echo @everyone now` instead.", ""):
            message = "Undefined reference to `foo'." + sample + "\nAsk @w01."
            self.assertEqual(board("reply", 1, message)["recipients"], ["w01"])
        self.assertEqual(
            board("reply", 1, "Use `echo one &&\n echo @everyone now` then ask—@w01.")[
                "recipients"
            ],
            ["w01"],
        )
        self.assertEqual(
            board("send", "--to", "w01", "```\n@everyone\n```")["recipients"], ["w01"]
        )
        self.assertEqual(
            board("wait", "--to", "w01", "--timeout", 0)["posts"][0]["id"], 2
        )
        bug = board("bug", "create", "--title", "Bug", "--priority", "high", "--ref", 1)
        self.assertEqual(
            (bug["issue"]["issue_type"], bug["issue"]["priority"]), ("bug", 1)
        )
        board("issue", "update", bug["id"], "--status", "in-progress")
        board("bug", "resolve", bug["id"], "--reason", "Fixed", "--ref", 2)
        self.assertEqual(
            board("issue", "show", bug["id"], "--history")["close_reason"],
            "Fixed\nSee #2",
        )
        report = board("report", "tiles", "--time-ms", 10, "--size-bytes", 400)
        line = "candidate=tiles time=10ms size=400B"
        board("post", line)
        for text in ("> " + line, "    " + line, line + "\nlog", "Example: " + line):
            board("reply", 1, text)
        rows = board("read", "--after", report["id"] - 1)["posts"]
        self.assertEqual(rows[0]["progress"], rows[1]["progress"])
        self.assertEqual(
            rows[1]["progress"]["metrics"], [["time_ms", 10], ["size_bytes", 400]]
        )
        self.assertTrue(all("progress" not in p for p in rows[2:]))

    def test_imported_readiness_and_external_references(self):
        self.send("Board #1")
        src = self.run_dir.parent / "beads.db"
        db = sqlite3.connect(src)
        self.addCleanup(db.close)
        db.executescript("""
          CREATE TABLE issues(id,title,status,created_at,issue_type,priority,defer_until);
          INSERT INTO issues VALUES
            ('a-parent','Project','open','2024-01-02','epic',0,NULL),
            ('a-child','Fix PR #1','open','2024-01-02','task',0,NULL),
            ('a-blocker','Blocked task','open','2024-01-02','task',1,NULL),
            ('a-future','Later','open','2024-01-02','task',2,'2999-01-01');
          INSERT INTO issues VALUES ('a-current','Active','in_progress','2024-01-02','task',0,NULL);
          CREATE TABLE dependencies(issue_id,depends_on_id,type);
          INSERT INTO dependencies VALUES
            ('a-child','a-parent','parent-child'),('a-parent','a-blocker','blocks');
        """)
        self.issue("import", src)
        added = self.issue("create", "Another check", "--parent", "a-parent")["id"]
        self.assertEqual(
            [s["source_id"] for s in self.issue("ready")["issues"]], ["a-blocker"]
        )
        child = self.issue("show", "a-child")
        self.assertEqual(self.issue("show", added)["blocked_by"], child["blocked_by"])
        self.assertEqual(child["blocked_by"], [self.issue("show", "a-blocker")["id"]])
        self.issue("close", "a-blocker")
        self.assertFalse(self.issue("show", added)["blocked_by"])
        self.issue("close", added)
        self.assertEqual(
            [s["source_id"] for s in self.issue("ready")["issues"]], ["a-child"]
        )
        self.issue("close", "a-child")
        self.assertEqual(
            [s["source_id"] for s in self.issue("ready")["issues"]], ["a-parent"]
        )
        self.assertEqual(self.issue("show", "a-current")["status"], "in_progress")
        self.issue("comment", "a-child", "queued")
        self.assertFalse(self.issue("search", "#1")["issues"])
        self.assertEqual(self.issue("search", '"#1"')["issues"][0]["id"], child["id"])
        note = self.issue("comment", "a-child", "Board reference #1")
        self.assertEqual(
            [p["id"] for p in self.call("search", "thread:a-child #1")["posts"]],
            [note["id"]],
        )

    def test_import_preserves_requirements_and_omits_ephemeral_data(self):
        src = self.run_dir.parent / "beads.db"
        db = sqlite3.connect(src)
        self.addCleanup(db.close)
        db.executescript("""
          CREATE TABLE issues(id,title,status,created_at,priority,issue_type,
                              ephemeral,prerequisites,acceptance_criteria);
          INSERT INTO issues VALUES
            ('test-a','Private','open','2025-01-01',0,'bug',1,NULL,NULL),
            ('test-b','Public','open','2025-01-02',0,'bug',0,'Check permission','Pass all tests');
          CREATE TABLE comments(id,issue_id,author,created_at,text);
          INSERT INTO comments VALUES (1,'test-a','w02','2025-01-01','Private note');
        """)
        self.issue("import", src)
        posts = self.call("read")["posts"]
        self.assertEqual(len(posts), 1)
        self.assertIn("Check permission", posts[0]["body"])
        self.assertIn("Pass all tests", posts[0]["body"])
        self.assertNotIn("Private", str(posts))

    def test_cycles_with_imported_parents_are_rejected_on_import_and_update(self):
        src = self.run_dir.parent / "beads.db"
        db = sqlite3.connect(src)
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE issues(id,title,created_at,status,issue_type,priority);
            INSERT INTO issues VALUES
                ('a-p','Release','2025-01-01','open','epic',1),
                ('a-v','Validate','2025-01-01','open','task',2),
                ('a-u','Publish','2025-01-01','open','task',2);
            CREATE TABLE dependencies(issue_id,depends_on_id,type);
            INSERT INTO dependencies VALUES
                ('a-v','a-p','parent-child'),('a-u','a-p','blocks'),('a-v','a-u','blocks');
        """)
        with self.assertRaises(subprocess.CalledProcessError):
            self.issue("import", src)
        self.assertFalse(self.call("feed")["posts"])
        db.execute("DELETE FROM dependencies WHERE depends_on_id='a-u'")
        db.commit()
        self.issue("import", src)
        before = self.call("feed")
        with self.assertRaises(subprocess.CalledProcessError):
            self.issue("update", "a-v", "--blocked-by", "a-u")
        self.assertEqual(before, self.call("feed"))
        for key in ("a-v", "a-p", "a-u"):
            self.issue("close", key)

    def test_wal_import_is_atomic_and_silent(self):
        self.send("Existing board")
        src = self.run_dir.parent / "beads.db"
        db = sqlite3.connect(src)
        self.addCleanup(db.close)
        db.executescript("""
          PRAGMA journal_mode=WAL;
          CREATE TABLE issues(id, title, description, created_at, issue_type, priority, status, notes);
          INSERT INTO issues VALUES
            ('a-b','Guard','@everyone see #1','2024-01-01','bug',1,'open','Check'),
            ('a-p','Parent','','2024-01-02','epic',0,'open',NULL),
            ('a-g','Gate','','2024-01-03','task',2,'open',NULL);
          CREATE TABLE comments(id, issue_id, author, created_at, text);
          INSERT INTO comments VALUES(1, 'a-b','w03','2024-01-03','@everyone a-p');
          CREATE TABLE labels(issue_id, label);
          INSERT INTO labels VALUES('a-b','cache');
          CREATE TABLE dependencies(issue_id, depends_on_id, type);
          INSERT INTO dependencies VALUES ('a-b','a-p','parent-child'),
            ('a-b','a-g','waits-for'),('a-p','a-g','conditional-blocks');
        """)
        files = {p: p.read_bytes() for p in src.parent.glob("beads.db*")}
        self.assertTrue(src.with_name("beads.db-wal") in files)
        stats = self.issue("import", "--beads", src)
        self.assertEqual(stats, {"issues": 3, "comments": 1, "external_links": 0})
        self.assertEqual(files, {p: p.read_bytes() for p in files})
        child = self.issue("show", "a-b")
        self.assertEqual(child["id"], 2)
        self.assertEqual(child["parent"], 4)
        self.assertEqual(child["blocked_by"], [5])
        self.assertEqual(child["needs"], [5])
        self.assertEqual(self.issue("show", 4)["needs"], [5])
        self.assertEqual(child["description"], "@everyone see #1")
        self.assertEqual(
            self.issue("search", "label:cache id:a-b")["issues"][0]["id"], 2
        )
        self.assertEqual(len(self.call("search", "thread:a-b")["posts"]), 2)
        self.assertEqual(len(self.call("search", "#1")["posts"]), 1)
        self.assertFalse(self.call("search", "has:ping")["posts"])
        exported = subprocess.check_output([*self.cli, "issue", "export"]).splitlines()
        self.assertEqual(
            [json.loads(line) for line in exported],
            [child, self.issue("show", "a-p"), self.issue("show", "a-g")],
        )
        with self.assertRaises(subprocess.CalledProcessError):
            self.issue("close", "a-b")
        self.issue("close", 5)
        self.assertEqual(self.issue("show", 4)["blocked_by"], [2])
        with self.assertRaises(subprocess.CalledProcessError):
            self.issue("close", 4)
        self.issue("update", "a-b", "--append-notes", "Again")
        self.assertEqual(self.issue("show", 2)["notes"], "Check\nAgain")
        self.assertEqual(self.issue("ready")["issues"][0]["source_id"], "a-b")
        db.execute(
            "INSERT INTO issues VALUES('a-new','Test','','2020-01-01','bug',2,'open',NULL)"
        )
        db.commit()
        previous = self.call("feed")
        with self.assertRaises(subprocess.CalledProcessError):
            self.issue("import-beads", src)
        self.assertEqual(previous, self.call("feed"))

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

    def waiting(self, name, after=0, command=("inbox", "--wait", "30")):
        task = self.start([*self.cli, *command, "--as", name, "--after", str(after)])
        end = time.monotonic() + 5
        while name not in self.call("here")["here"]:
            self.assertIsNone(task.poll(), "listener exited before the ping")
            self.assertLess(time.monotonic(), end)
        return task

    def test_receive_aliases_wake_on_ping(self):
        after = 0
        for cmd in (("receive",), ("recv", "--timeout-ms", "950")):
            task = self.waiting("w01", after, cmd)
            sent = self.call("--as", "w02", "send", "--target", "w01", "Ready")
            self.assertEqual(sent["notified"], ["w01"])
            result = json.loads(task.communicate(timeout=4)[0])
            self.assertEqual([p["id"] for p in result["posts"]], [sent["id"]])
            after = result["next_cursor"]

    def test_delivery(self):
        one = self.waiting("w01")
        with self.assertRaises(subprocess.CalledProcessError):
            self.call("inbox", "--as", "w01", "--wait", "1")
        with self.assertRaises(subprocess.CalledProcessError):
            self.send("@w10 typo")
        silent = (
            'quoted "try @everyone" and “try @all now” and someone@here and `@w03`\n'
            "'Don't ask @everyone now'\n‘Don’t run @all now’\n    echo @everyone\n"
            " > @w01\n```sh\necho @all\n```\n~~~\n@w03\n~~~\n"
            r"\@everyone /@w03 @scope/lib @here.example"
        )
        first = self.send(silent)
        self.assertEqual((first["id"], first["root"]), (1, 1))
        self.assertNotIn("recipients", first)
        sent = self.send("Review #1, @here… and (@w03). @w02", "--reply-to", 1)
        self.assertEqual(
            sent,
            {"id": 2, "root": 1, "recipients": ["w01", "w03"], "notified": ["w01"]},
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
        self.assertEqual(self.issue("ready")["issues"][0]["id"], two)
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
        state = self.issue("show", two)
        self.assertEqual(state["status"], "in_progress")
        self.assertEqual(state["labels"], ["1", "2", "3"])
        self.assertCountEqual(state["notes"].splitlines(), ["original", "1", "2", "3"])
        self.assertEqual(self.issue("show", one)["children"], [two])
        comment = self.issue("comments", "add", two, "Check cache scoreboard #1, @w02.")
        self.issue("close", two, "-r", "See #" + str(comment["id"]))
        self.assertEqual(self.issue("ready")["issues"][0]["id"], one)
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

    def test_types_and_links(self):
        first = self.send(
            "Ping @w01", "--topic", "submission", "--type", "chat", "-l", "cache"
        )
        root = first["id"]
        self.assertEqual(first["issue"]["issue_type"], "chat")
        self.call("--as", "w01", "reply", root, "Repro", "--progress", "base", "bugs=2")
        before = self.call("thread", 2)
        self.assertEqual(self.call("chat", "show", root), before)
        with self.assertRaises(subprocess.CalledProcessError):
            self.call("chat", "show", 2)
        self.assertEqual(self.issue("ready")["issues"], [])
        self.assertEqual(self.issue("list", "--all")["total"], 0)
        self.assertEqual(
            self.call("chat", "search", "Repro")["issues"][0]["match_id"], 2
        )
        self.assertEqual(self.call("submission", "list")["total"], 0)
        new = self.issue("create", "Track it", "--ref", 2)
        self.assertEqual((new["id"], new["root"]), (3, 3))
        change = self.issue("update", 3, "-t", "bug", "-p", 1)
        self.assertEqual((change["id"], change["root"]), (4, 3))
        self.assertEqual(self.call("thread", 2), before)
        self.assertEqual(self.issue("ready")["issues"][0]["id"], 3)
        self.assertEqual(self.call("chat", "list", "--all")["total"], 1)
        self.assertEqual(
            self.call("search", "type:chat has:progress label:cache")["posts"][0]["id"],
            2,
        )
        self.assertEqual(self.call("search", "type:bug #2")["posts"][0]["id"], 3)
        self.assertEqual(len(self.call("--as", "w01", "inbox")["posts"]), 1)
        for args in (
            ("issue", "update", root, "--type", "bug"),
            ("chat", "close", 3),
            ("chat", "create", "A", "--type", "bug"),
            ("post", "--reply-to", root, "--type", "bug", "oops"),
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                self.call("--as", "w01", *args)
        self.assertEqual(self.call("feed")["next_cursor"], 4)

    def test_status_changes_and_shared_detail(self):
        one = self.issue("create", "A", "-l", "Cache,cache", "--silent")
        two = self.issue("create", "B", "--silent")
        first = self.issue("ready", "--limit", 1)
        self.assertEqual((first["total"], first["next_offset"]), (2, 1))
        self.issue("dep", "add", one, two)
        self.issue("close", two)
        self.issue("update", one, "-s", "closed", "--reason", "Fixed")
        self.issue("reopen", two)
        with self.assertRaises(subprocess.CalledProcessError):
            self.issue("reopen", two)
        self.issue("update", one, "--remove-label", "cache", "--notes", "Checked")
        state = self.issue("show", one)
        self.assertEqual(
            (state["close_reason"], state["labels"], state["notes"]),
            ("Fixed", [], "Checked"),
        )
        self.assertEqual(state["blocked_by"], [two])
        self.assertNotIn("note", state)
        self.assertEqual(self.call("thread", state["posts"][-1]["id"]), state)
        with self.assertRaises(subprocess.CalledProcessError):
            self.issue("close", one)
        self.issue("update", one, "-s", "open")
        self.assertNotIn("close_reason", self.issue("show", one))
        with self.assertRaises(subprocess.CalledProcessError):
            self.issue("update", one, "-s", "closed")

    def test_concurrent_reactions_are_independent_of_posts(self):
        self.issue("create", "Check results")
        self.call("--as", "w02", "reply", 1, "Measured")
        self.send("Other")
        before = self.call("threads")
        hits = self.call("search", "Measured")

        def add(i):
            return self.call("react", "--as", f"w{i}", 2, "👍")

        with ThreadPoolExecutor(max_workers=8) as pool:
            receipts = list(pool.map(add, list(range(4)) * 2))
        self.assertEqual({r["version"] for r in receipts}, {1, 2, 3, 4})
        self.assertEqual(add(0), {"id": 2, "emoji": "👍", "count": 4, "version": 4})
        self.assertEqual(self.call("reactions", 1)["reactions"], {})
        for spelling in ("+1", "thumbsup", ":THUMBS_UP:"):
            self.assertEqual(self.call("--as", "w0", "react", 2, spelling), add(0))
        self.assertEqual(self.call("--as", "w0", "react", 2, "-1")["emoji"], "👎")
        self.call("--as", "w0", "unreact", 2, ":thumbs-down:")
        self.call("--as", "w0", "react", 2, "❤")
        removed = self.call("--as", "w0", "react", 2, "👍", "--remove")
        self.assertEqual(self.call("--as", "w0", "react", 2, "👍", "--remove"), removed)
        votes = {"👍": ["w1", "w2", "w3"], "❤️": ["w0"]}
        self.assertEqual(self.call("reactions", 2)["reactions"], votes)
        self.assertEqual(self.call("thread", 2)["posts"][1]["reactions"], votes)
        self.assertEqual(self.issue("export"), self.issue("show", 1))
        for i, emoji, author in [
            (99, "👍", "w0"),
            (2, "@everyone", "w0"),
            (2, "👍", "everyone"),
        ]:
            with self.assertRaises(subprocess.CalledProcessError):
                self.call("--as", author, "react", i, emoji)
        self.assertEqual(self.call("threads"), before)
        hits["posts"][0]["reactions"] = votes
        self.assertEqual(self.call("search", "Measured"), hits)
        self.assertEqual(self.call("--as", "w02", "inbox")["posts"], [])
        self.assertEqual(self.call("feed", "--after", 3)["posts"], [])

    def test_follow_a_disputed_claim(self):
        self.issue("create", "Speed")
        self.call("--as", "w02", "reply", 1, "@w03 Twofold speedup")
        before = self.call("export", "--after", 1)
        self.call("--as", "w01", "reply", 2, "@w02 The test skipped parsing.")
        self.call("--as", "w01", "react", 2, "-1")
        expected = {**before, "reactions": {"👎": ["w01"]}}
        for cmd in (
            ("feed", "--after", 1, "--limit", 1),
            ("search", "twofold"),
            ("--as", "w03", "inbox"),
        ):
            self.assertEqual(self.call(*cmd)["posts"], [expected])
        match = self.issue("search", "twofold")["issues"][0]
        self.assertEqual(
            (match["id"], match["match_id"], match["match_reactions"]),
            (1, 2, expected["reactions"]),
        )
        self.assertEqual(self.issue("comments", "list", 1)[0], expected)
        self.assertEqual(self.call("search", "#2 from:w01")["posts"][0]["reply_to"], 2)
        self.call("--as", "w02", "reply", 3, "Correction. Full run is unchanged.")
        self.assertEqual(self.call("thread", 2)["posts"][-1]["reply_to"], 3)
        self.call("--as", "w01", "unreact", 2, "-1")
        self.assertEqual(self.call("search", "twofold")["posts"], [before])

    def test_thread_list_snapshot_and_http_parity(self):
        url = self.start([*self.cli, "serve"]).stdout.readline().strip()
        http = build_opener(ProxyHandler({}))

        def web(**options):
            with http.open(
                url + "threads?" + urlencode(options, doseq=True), timeout=5
            ) as resp:
                return json.load(resp)

        def cli(*args):
            return self.call("threads", *args)

        self.assertEqual(web()["through"], 0)
        self.assertFalse((self.run_dir / "board.sqlite3").exists())
        self.assertEqual(web(), cli("--json"))
        kinds = ("discussion", "bug", "task", "chat", "submission", "pr", "audit")
        for t in kinds:
            revisions = (
                ["--base", "a" * 40, "--head", "b" * 40, "--fixes", "2"]
                if t == "pr"
                else []
            )
            self.issue("create", t, "-t", t, "-l", "Build,CI", *revisions)
        self.issue("dep", "add", 2, 3)
        self.issue("close", 7)
        self.call("--as", "w02", "reply", 4, "Latest activity")
        expected = cli("--all")
        self.assertEqual(web(all=1), expected)
        self.assertEqual([t["id"] for t in expected["threads"]], [4, 7, 2, 6, 5, 3, 1])
        for t in expected["threads"]:
            detail = self.call("thread", t["id"])
            self.assertEqual(t["last_id"], detail.pop("posts")[-1]["id"])
            del detail["description"], detail["notes"]
            self.assertEqual(t, {**detail, "last_id": t["last_id"]})
        self.assertEqual(web()["total"], 6)
        self.assertEqual(web(status="closed")["threads"][0]["issue_type"], "audit")
        self.assertEqual(web(status="blocked")["threads"][0]["blocked_by"], [3])
        self.assertEqual(web(label=["ci", "missing"])["total"], 0)
        filters = cli("-t", "pr", "-t", "bug", "-l", "CI", "-l", "build")
        self.assertEqual(web(type=["pr", "bug"], label=["CI", "build"]), filters)
        self.assertEqual(filters["total"], 2)
        self.assertEqual(self.issue("list", "--all")["total"], 3)

        first = cli("--all", "--limit", 2)
        through = first["through"]
        self.issue("close", 3)
        self.issue("update", 2, "-t", "task", "--remove-label", "CI")
        self.issue("update", 6, "--head", "c" * 40)
        self.issue("create", "New", "--parent", 2)
        self.call("--as", "w02", "reply", 1, "Just arrived")
        page, rows = first, list(first["threads"])
        while page["has_more"]:
            offset = page["next_offset"]
            page = web(all=1, limit=2, through=through, offset=offset)
            self.assertEqual(
                page,
                cli("--all", "--limit", 2, "--through", through, "--offset", offset),
            )
            rows.extend(page["threads"])
        self.assertIsNone(page["next_offset"])
        self.assertEqual(rows, expected["threads"])
        self.assertEqual(web(through=through, status="blocked")["total"], 1)
        self.assertEqual(web(status="blocked")["total"], 0)
        self.assertEqual(web()["threads"][0]["id"], 1)
        self.assertEqual(web(through=0)["threads"], [])
        self.assertEqual(web(through=through, offset=99)["threads"], [])

        for invalid in (
            {"through": -1},
            {"through": 999},
            {"offset": 1},
            {"offset": -1},
            {"limit": 0},
            {"limit": 501},
            {"status": "invalid"},
            {"type": ""},
        ):
            with self.subTest(invalid=invalid):
                with self.assertRaises(HTTPError) as err:
                    web(**invalid)
                self.assertEqual(err.exception.code, 400)
                err.exception.close()
                with self.assertRaises(subprocess.CalledProcessError):
                    cli(*[arg for k, v in invalid.items() for arg in ("--" + k, v)])

    def test_reserved_work_types_on_import(self):
        src = self.run_dir.parent / "beads.db"
        with closing(sqlite3.connect(src)) as db, db:
            db.executescript("""
                CREATE TABLE issues(id,title,status,created_at,issue_type,priority);
                INSERT INTO issues VALUES ('bd-1','Backport','open','2024-01-02','PR',2);
                CREATE TABLE labels(issue_id,label);
                INSERT INTO labels VALUES ('bd-1','Cache'), ('bd-1','cache');
            """)
        self.issue("import", src)
        self.call(
            "--as",
            "w02",
            "pr",
            "create",
            "Patch",
            "--head",
            "b" * 40,
            "--base",
            "a" * 40,
            "--fixes",
            "bd-1",
        )
        item = self.issue("list")["issues"][0]
        self.assertEqual((item["issue_type"], len(item["labels"])), ("work-pr", 1))
        self.assertEqual(self.call("pr", "list")["total"], 1)
        self.assertEqual(self.call("search", "type:work-pr")["posts"][0]["id"], 1)
        self.issue("close", 1)

    def test_pr_review_and_link(self):
        def pr(*args):
            return self.call("--as", "w02", "pr", *args)

        base, head, updated = ("a" * 40, "b" * 40, "c" * 40)
        issue = self.issue("create", "Fix", "--silent")
        a, b = [
            pr(
                "create",
                "Patch",
                "--base",
                base,
                "--head",
                h,
                "--fixes",
                issue,
                "--silent",
            )
            for h in (head, updated)
        ]
        first = pr(
            "review", a, "--head", head, "--verdict", "approve", "-m", "Tests pass @w01"
        )
        self.assertEqual(
            first["review"], {"base": base, "head": head, "verdict": "approve"}
        )
        self.assertEqual(first["recipients"], ["w01"])
        changed = pr("update", a, "--head", updated)
        self.assertEqual(
            changed["issue"]["pr"], {"base": base, "head": updated, "fixes": issue}
        )
        for args in (
            ("pr", "review", a, "--head", head, "--verdict", "approve"),
            ("pr", "create", "bad", "--base", base, "--head", head[:8]),
            ("issue", "update", issue, "-t", "chat"),
            ("issue", "update", a, "-t", "bug"),
            ("issue", "dep", "add", issue, b),
            ("issue", "create", "bad", "-t", "pr"),
            ("pr", "create", "bad", "--base", base, "--head", head, "--fixes", b),
        ):
            with (
                self.subTest(args=args),
                self.assertRaises(subprocess.CalledProcessError),
            ):
                self.call("--as", "w01", *args)
        self.assertEqual(self.call("feed")["next_cursor"], changed["id"])
        self.assertEqual(
            pr("search", f"has:review {head}")["issues"][0]["match_id"], first["id"]
        )
        self.assertEqual(pr("search", f"#{issue}")["total"], 2)
        pr("close", a)
        self.assertEqual([s["id"] for s in self.issue("ready")["issues"]], [issue])
        self.assertEqual([s["id"] for s in pr("list")["issues"]], [b])

    def test_legacy_roots_keep_history(self):
        self.call("feed")
        with closing(sqlite3.connect(self.run_dir / "board.sqlite3")) as db, db:
            db.execute(
                "INSERT INTO posts(author,topic,body,root) VALUES ('w01','submission','A',1),('w01','chat','B',2)"
            )
        rows = self.call("feed")["posts"]
        self.assertEqual(self.call("submission", "list")["issues"][0]["id"], 1)
        self.assertEqual(self.call("discussion", "list")["issues"][0]["id"], 2)
        self.issue("create", "Tracked", "--type", "bug", "--ref", 2)
        self.assertEqual(self.call("feed")["posts"][:2], rows)
        self.assertEqual(len(self.call("search", "type:bug #2")["posts"]), 1)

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
        # Exactly 80 code points between the starts, even with surrogate pairs.
        self.send("stale proof " + "🔬" * 73 + " checked 0x99999999 9999")
        self.send("proof " + "x" * 74 + " checked " + "0x99999999 " * 100)
        cases = {
            "vector scoreboard": [1, 4, 3, 2],
            "author:w02 VectorScoreboard": [1],
            "vector_scoreboard": [1],
            "vector::scoreboard": [1],
            '"vector_scoreboard"': [],
            "VectorScoreboard -vector": [],
            "author:W02 vector_scoreboard": [],
            'from:"w01"latency': [7],
            'author:"w01"-latency': [5],
            "id:6": [6],
            "id:06": [],
            "author:w01": [7, 5],
            "vector scorebaord": [1, 4, 3, 2],
            "scorebord vector": [4, 3, 1, 2],
            '"vector scoreboard"': [1],
            '"scorebaord"': [],
            "stale latency": [],
            "gfx1251": [],
            "123acb4": [],
            "123abc": [6],
            "#1": [1, 4, 2],
            '"#1"': [4],
            "#10": [3],
            "id:#1": [1],
            "id:#": [],
            "proof checked": [8, 9],
            "9999": [8, 9],
            "thread:missing": [],
            'topic:"cache path" -failed': [4],
            "thread:5 from:w02 has:ping has:issue label:io": [6],
            "has:progress candidate-a rows=42": [6],
            "rate=0.000001 tiny=1e-7": [6],
            "to:w01 status:ready": [6],
            "status:open vector scoreboard": [1, 4, 3, 2],
            "has:issue status:open vector scoreboard": [],
            "type:discussion vector scoreboard": [1, 4, 3, 2],
        }
        for query, ids in cases.items():
            with self.subTest(query=query):
                self.assertEqual(
                    [p["id"] for p in self.call("search", query)["posts"]], ids
                )
        page = self.call("search", "vector scoreboard", "--limit", 2)
        self.assertEqual(
            self.call("search", "author:w02", "--limit", 3),
            self.call("search", "from:w02", "--limit", 3),
        )
        self.assertEqual(
            self.call("search", "vector_scoreboard")["corrections"],
            [["vector_scoreboard", "vector scoreboard"]],
        )
        for cmd in (("search",), ("issue", "search")):
            for query in ("vector scoreboard", "stable latnecy", "status:ready"):
                self.assertEqual(
                    self.call(*cmd, query),
                    self.call(*cmd, query, "--limit", 100, "--offset", 0),
                )
        self.assertEqual(page["next_offset"], 2)
        page = self.call("search", "vector scoreboard", "--offset", 2)
        self.assertEqual([p["id"] for p in page["posts"]], [3, 2])
        self.assertIsNone(page["next_offset"])
        # Test the identical fixtures against the HTML export's JS when available.
        if shutil.which("node"):
            engine = subprocess.check_output(
                [
                    sys.executable,
                    "-c",
                    "import serve_board; print(serve_board.search_script())",
                ],
                cwd=SCRIPTS,
                text=True,
            )
            engine += """
                const {posts,queries} = JSON.parse(require('fs').readFileSync(0));
                const issues = new Map(), children = new Map();
                for (const p of posts) {
                  if (p.issue || p.root===p.id) trackIssue(issues,children,p);
                  p.index=indexPost(p,issues.get(p.root));
                }
                console.log(JSON.stringify(queries.map(q =>
                  searchBoard(posts,issues,q,posts).map(([id]) => id))));
            """
            data = json.dumps(
                {"posts": self.call("feed")["posts"], "queries": list(cases)}
            )
            js = subprocess.check_output(["node", "-e", engine], input=data, text=True)
            self.assertEqual(json.loads(js), list(cases.values()))
        self.send("vector_scoreboard")
        exact = self.call("search", "vector_scoreboard")
        self.assertNotIn("approximate", exact)
        self.assertEqual([p["id"] for p in exact["posts"]], [10])

    def test_web_posts_and_search(self):
        # Serve with the installed code, writing only to the specified run.
        srv = [sys.executable, SCRIPTS / "serve_board.py", self.run_dir, "--write"]
        self.call("feed")  # A valid, checkpointed archive must still reject --write.
        for option in ("--archive", "--dump"):
            self.assertNotEqual(
                subprocess.run(
                    [*srv, option], capture_output=True, check=False, timeout=5
                ).returncode,
                0,
            )
        url = self.start(srv).stdout.readline().strip()
        origin = "http://" + urlsplit(url).netloc
        http = build_opener(ProxyHandler({}))

        def web(data, source=origin, content="application/json", endpoint="post"):
            req = Request(
                url + endpoint,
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
        self.assertEqual(
            hits(q="author:user VectorScoreboard", through=2),
            [[1, {"vectorscoreboard": "vector scoreboard"}]],
        )
        self.assertEqual(hits(q="#1", through=3, view="issues"), [[3, {}]])
        self.assertEqual(hits(q="#1", through=3, agent="w01"), [])
        self.assertEqual(self.call("thread", 3)["posts"][-1]["author"], "user")
        listener = self.waiting("w02")
        sent = web({"reply_to": 3, "body": "@coordinator Thanks and @everyone else!"})
        self.assertEqual(sent["recipients"], ["coordinator", "w01", "w02", "w03"])
        self.assertEqual(sent["notified"], ["w02"])
        self.assertEqual(
            json.loads(listener.communicate(timeout=4)[0])["posts"][0]["id"], sent["id"]
        )
        base, head = "a" * 64, "b" * 64
        proposal = web(
            {
                "topic": "Fast",
                "body": "Compare",
                "issue_type": "pr",
                "base": base,
                "head": head,
                "fixes": 2,
            }
        )
        i = proposal["root"]
        vote = web({"id": i, "head": head, "verdict": "approve"}, endpoint="review")
        self.assertEqual(vote["root"], i)
        with http.open(url + "thread?id=" + str(vote["id"]), timeout=5) as resp:
            self.assertEqual(json.load(resp), self.call("thread", i))
        self.assertEqual(
            hits(q="has:review " + head, through=vote["id"], view="prs"),
            [[vote["id"], {}]],
        )
        changed = web(
            {"id": 2, "issue_type": "bug", "add_label": ["runtime"]}, endpoint="update"
        )
        self.assertEqual(changed["root"], 2)
        query = "id:2 type:bug label:runtime"
        self.assertEqual(hits(q=query, through=changed["id"], view="issues"), [[2, {}]])
        self.assertEqual(hits(q=query, through=changed["id"] - 1, view="issues"), [])
        for endpoint, payload in [
            ("update", {"id": 1, "author": "w01", "status": "closed"}),
            ("update", {"id": 1, "description_file": "/etc/passwd"}),
            ("post", {"reply_to": 1, "body": "x", "issue_type": "bug"}),
            ("post", {"topic": "x", "body": "y", "labels": [1]}),
            ("review", {"id": i, "head": base, "verdict": "approve"}),
            ("review", {"id": True, "head": head, "verdict": "approve"}),
            ("react", {"id": i, "emoji": "👍", "author": "w02"}),
            ("react", {"id": i, "emoji": "🔥", "remove": "false"}),
            ("react", {"id": True, "emoji": "😂"}),
            ("react", {"id": i, "emoji": "bad"}),
        ]:
            with self.assertRaises(HTTPError) as error:
                web(payload, endpoint=endpoint)
            self.assertEqual(error.exception.code, 400)
            error.exception.close()
        self.assertEqual(self.call("feed")["next_cursor"], changed["id"])
        self.assertEqual(
            web({"id": 2, "status": "closed", "reason": "Verified"}, endpoint="update")[
                "issue"
            ]["close_reason"],
            "Verified",
        )
        with http.open(url + "thread?id=3", timeout=5) as resp:
            self.assertEqual(json.load(resp), self.issue("show", 2))
        after = self.call("feed")["next_cursor"]

        def updates(rev):
            with http.open(
                url + f"updates?after={after}&reactions_after={rev}", timeout=5
            ) as resp:
                return json.load(resp)

        payload = {"id": vote["id"], "emoji": "🎉"}
        saved = web(payload, endpoint="react")
        self.assertEqual(saved, self.call("--as", "user", "react", vote["id"], "🎉"))
        with http.open(url + f"reactions?id={vote['id']}", timeout=5) as resp:
            latest = json.load(resp)
        self.assertEqual(latest, self.call("reactions", vote["id"]))
        self.assertEqual(latest["reactions"], {"🎉": ["user"]})
        self.assertEqual(updates(0)["reactions"], [latest])
        self.assertEqual(updates(saved["version"])["reactions"], [])
        web({**payload, "remove": True}, endpoint="react")
        delta = updates(saved["version"])
        self.assertEqual(delta["posts"], [])
        self.assertEqual(delta["reactions"][0]["reactions"], {})
        self.assertGreater(delta["reaction_cursor"], saved["version"])
        saved = web({"id": i, "emoji": "+1"}, endpoint="react")
        self.assertEqual(saved, self.call("react", "--as", "user", i, "thumbsup"))
        self.call("--as", "w02", "react", i, "👍")
        receipt = self.call("unreact", "--as", "user", i, "👍")
        self.assertEqual(receipt["count"], 1)
        self.assertEqual(
            receipt,
            web({"id": i, "emoji": "thumbsup", "remove": True}, endpoint="react"),
        )
        self.assertEqual(self.call("reactions", i)["reactions"], {"👍": ["w02"]})
        self.assertEqual(self.call("--as", "w02", "unreact", i, "+1")["count"], 0)
        for name, emoji in [
            ("eyes", "👀"),
            ("white_check_mark", "✅"),
            ("pray", "🙏"),
            ("tada", "🎉"),
            ("heart", "❤️"),
            ("thumbsdown", "👎"),
            ("x", "❌"),
            ("thinking_face", "🤔"),
            ("joy", "😂"),
            ("rocket", "🚀"),
            ("fire", "🔥"),
            ("smile", "😄"),
            ("confused", "😕"),
        ]:
            with self.subTest(name=name):
                added = web(
                    {"id": i, "emoji": ":" + name.upper() + ":"}, endpoint="react"
                )
                self.assertEqual((added["emoji"], added["count"]), (emoji, 1))
                self.assertEqual(web({"id": i, "emoji": name}, endpoint="react"), added)
                self.assertEqual(
                    self.call("--as", "user", "unreact", i, emoji)["count"], 0
                )
        self.assertEqual(len(self.call("search", "has:review")["posts"]), 1)
