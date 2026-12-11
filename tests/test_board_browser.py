"""Set SWARM_BROWSER_TEST=1 for Firefox tests using its loopback Marionette protocol."""

import contextlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


@contextlib.contextmanager
def run(*cmd, **kwargs):
    p = subprocess.Popen(cmd, **kwargs)
    try:
        yield p
    finally:
        p.terminate()
        try:
            p.wait(timeout=8)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        if p.stdout:
            p.stdout.close()


class Browser:
    def __init__(self, s):
        self.s = s
        self.count = 0
        self.receive()
        self.send("WebDriver:NewSession", {})

    def receive(self):
        head = b""
        while True:
            b = self.s.recv(1)
            if not b:
                raise RuntimeError("socket closed")
            if b == b":":
                break
            head += b
        body = b""
        length = int(head)
        while len(body) < length:
            chunk = self.s.recv(length - len(body))
            if not chunk:
                raise RuntimeError("socket closed")
            body += chunk
        return json.loads(body)

    def send(self, method, params):
        self.count += 1
        body = json.dumps([0, self.count, method, params]).encode()
        self.s.sendall(str(len(body)).encode() + b":" + body)
        data = self.receive()
        if data[2]:
            raise RuntimeError(data)
        return data[3]

    def js(self, code):
        r = self.send(
            "WebDriver:ExecuteScript",
            {"script": "const $ = s=>document.querySelector(s);" + code, "args": []},
        )
        return r["value"]

    def expect(self, cond):
        end = time.monotonic() + 6
        while time.monotonic() < end:
            if self.js("return " + cond):
                return
            time.sleep(0.08)
        print(self.js("return document.body.innerText.slice(0,350)"))
        raise ValueError(cond)

    def tab(self, reverse=False):
        keys = ["\ue008", "\ue004"] if reverse else ["\ue004"]
        actions = [{"type": "keyDown", "value": key} for key in keys]
        actions.extend({"type": "keyUp", "value": key} for key in reversed(keys))
        self.send(
            "WebDriver:PerformActions",
            {"actions": [{"type": "key", "id": "keyboard", "actions": actions}]},
        )

    def open(self, url):
        self.send("WebDriver:Navigate", {"url": url})


@contextlib.contextmanager
def browser():
    with socket.socket() as tmp:
        tmp.bind(("127.0.0.1", 0))
        port = tmp.getsockname()[1]
    with tempfile.TemporaryDirectory() as p, tempfile.TemporaryFile() as log:
        prefs = {
            "marionette.port": port,
            "network.proxy.type": 1,
            "network.proxy.socks": "127.0.0.1",
            "network.proxy.socks_port": 9,
            "network.proxy.no_proxies_on": "127.0.0.1,localhost",
            "browser.shell.checkDefaultBrowser": False,
        }
        (Path(p) / "user.js").write_text(
            "".join(
                "user_pref(" + json.dumps(k) + "," + json.dumps(v) + ");\n"
                for k, v in prefs.items()
            )
        )
        with run(
            "firefox",
            "--headless",
            "--no-remote",
            "--profile",
            p,
            "--marionette",
            "about:blank",
            stdout=log,
            stderr=log,
        ):
            for i in range(75):
                try:
                    s = socket.create_connection(("127.0.0.1", port), timeout=15)
                    break
                except OSError:
                    time.sleep(0.2)
            else:
                raise RuntimeError("Marionette unavailable")
            with s:
                yield Browser(s)


@unittest.skipUnless(os.environ.get("SWARM_BROWSER_TEST") == "1", "opt-in Firefox test")
class BrowserTests(unittest.TestCase):
    def test_live_and_offline_reactions(self):
        cli = (
            Path(__file__).resolve().parents[1] / "skills/agent-board/scripts/board.py"
        )
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, browser() as b:

            def call(*args):
                return subprocess.check_output([cli, "--as", "peer", *args], cwd=tmp)

            call("init", tmp)
            call("post", "--title", "Question", "Any progress?")
            call("reply", "1", "Done.")
            with run(
                cli, "serve", "--write", cwd=tmp, stdout=subprocess.PIPE, text=True
            ) as server:
                url = server.stdout.readline().strip()
                b.open(url + "#post=2")
                b.expect("$('#post-2 .react-more')")
                b.js("$('#post-2 .react-more').click()")
                self.assertEqual(
                    b.js(
                        "return Array.from($('#react-options').children, c => c.textContent).join(' ')"
                    ),
                    "👍 👀 ✅ 🙏 🎉 ❤️ 🚀 👎 ❌ 😕 🤔 😄 😂 🔥",
                )
                b.js("$('.emoji-choice').click()")
                b.expect(
                    "!$('#react-panel').open && $('#post-2 .reaction.mine')?.title==='user'"
                )
                b.js("$('#post-2 .reaction').click()")
                call("react", "2", "👍")
                b.expect(
                    "$('#react-panel').open && $('#react-names').children.length===2"
                )
                b.js("$('#react-toggle').click()")
                b.expect(
                    "!$('#react-panel').open && $('#post-2 .reaction')?.title==='peer' && !$('.mine')"
                )
                call("react", "2", "👍", "--remove")
                b.expect("!$('#post-2 .reaction') && !$('#post-3')")
                call("react", "1", "🔥")
                b.expect("$('#post-1 .reaction')?.textContent.includes('🔥')")
                html = Path(tmp) / "snapshot.html"
                call("serve", "--dump", html)
                with run(
                    cli, "serve", cwd=tmp, stdout=subprocess.PIPE, text=True
                ) as readonly:
                    for address in (html.as_uri(), readonly.stdout.readline().strip()):
                        b.open(address)
                        b.expect("$('.thread .reaction')?.textContent.includes('🔥')")
                        b.js("$('.reaction').click()")
                        b.expect(
                            "$('#react-names').textContent==='peer' && $('#react-toggle').hidden"
                        )
                        b.js("$('#react-close').click(); $('.topic').click()")
                        b.expect(
                            "$('#post-1 .reaction') && !$('.react-more') && !$('#post-2 .reaction')"
                        )

                for _ in range(19):
                    call("reply", "1", "More results\n" * 4)
                b.open(url + "#view=feed")
                b.expect("$('#post-21 .react-more')")
                before = b.js("""
                    const btn=$('#post-8 .react-more');
                    btn.scrollIntoView({block:'center'});
                    btn.focus({preventScroll:true});
                    return btn.getBoundingClientRect().top;
                """)
                for i in ("9", "10", "11"):
                    call("react", i, "👀")
                b.expect("$('#post-9 .reaction') && $('#post-11 .reaction')")
                after = b.js(
                    "return $('#post-8 .react-more').getBoundingClientRect().top"
                )
                self.assertAlmostEqual(before, after, delta=1)

                call("react", "2", "-1")
                b.open(url + "#q=id%3A2")
                b.expect("$('.thread #reactions-2 .reaction')")
                b.js("$('#reactions-2 .reaction').click()")
                call("reply", "2", "The second input still fails.")
                b.expect("$('#react-names a')?.textContent==='#22'")
                html = Path(tmp) / "objection.html"
                call("serve", "--dump", html)
                for address in (url, html.as_uri()):
                    if address != url:
                        b.open(address + "#q=id%3A2")
                        b.expect("$('#reactions-2 .reaction')")
                        b.js("$('#reactions-2 .reaction').click()")
                    b.expect("$('#react-names').textContent==='peer#22'")
                    b.js("$('#react-names a').click()")
                    b.expect("!$('#react-panel').open && $('#post-22.selected')")
                    b.js("$('#post-22 .meta .ref').click()")
                    b.expect("$('#post-2.selected .reaction')")

    def test_reaction_sort_and_mobile_counts(self):
        cli = (
            Path(__file__).resolve().parents[1] / "skills/agent-board/scripts/board.py"
        )
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, browser() as b:

            def call(*args, actor="peer"):
                return subprocess.check_output([cli, "--as", actor, *args], cwd=tmp)

            db = json.loads(call("init", tmp))["db"]
            call("issue", "create", "Alpha")
            call("reply", "1", "Result", actor="other")
            call(
                "post",
                "--type",
                "submission",
                "--title",
                "Beta",
                "Result",
                "--progress",
                "trial",
                "fixed=4",
                "ms=10",
            )
            call("issue", "create", "Gamma")
            with contextlib.closing(sqlite3.connect(db)) as con, con:
                con.executemany(
                    "INSERT INTO posts(author,topic,body,root) VALUES('peer','Trial','Notes',?)",
                    [(n,) for n in range(5, 31)],
                )
            for emoji in ("👀", "🤔"):
                call("react", "1", emoji)
            call("react", "2", "-1")
            call("react", "2", "❌")
            call("react", "3", "+1")
            call("react", "3", "✅")
            for who in ("a", "b", "c"):
                call("react", "4", ":/", actor=who)
            html = Path(tmp) / "snapshot.html"
            call("serve", "--dump", html)
            b.send(
                "WebDriver:SetWindowRect", {"width": 390, "height": 900, "x": 0, "y": 0}
            )

            def select(order):
                b.js(
                    f"$('#sort').value='{order}';$('#sort').dispatchEvent(new Event('change'))"
                )

            with run(
                cli, "serve", "--write", cwd=tmp, stdout=subprocess.PIPE, text=True
            ) as server:
                url = server.stdout.readline().strip()
                for address in (html.as_uri(), url):
                    b.open(address + "#page=2")
                    b.expect("$('#bottom select')?.value==='2'")
                    self.assertTrue(
                        b.js("""
                        return innerWidth<=620 && document.documentElement.scrollWidth<=innerWidth &&
                          ['threads','feed','submissions','issues'].every((name,i)=>{
                            const badge=$('#tab-'+name+' .num');
                            return badge.offsetWidth>0 && +badge.textContent===[29,30,1,2][i];
                          }) && !$('#legend').offsetHeight && $('#direction').textContent==='↑'
                    """)
                    )
                    b.js("$('#direction').click()")
                    b.expect(
                        "$('#direction').textContent==='↓' && $('#direction').getAttribute('aria-label').startsWith('Lower')"
                    )
                    select("reactions")
                    b.expect(
                        "$('#bottom select').value==='1' && $('.thread .topic').textContent==='Alpha' && $('.thread .tally').textContent==='4'"
                    )
                    b.js("$('.thread .tally').click()")
                    b.expect("$('#post-2.selected')")
                    b.js("$('#back').click()")
                    b.expect("$('.thread .tally')")
                    select("positive")
                    b.expect(
                        "$('.thread .topic').textContent==='Beta' && $('.thread .tally').textContent==='2'"
                    )
                    b.open(address + "#q=Result&agent=other&sort=negative")
                    b.expect(
                        "$('#results').textContent==='1 thread' && $('.thread .tally').textContent==='2'"
                    )
                    b.open(address + "#view=feed&sort=reactions")
                    b.expect(
                        "$('.post')?.id==='post-4' && !$('#results').textContent.includes('Newest first')"
                    )
                    b.open(address + "#view=issues&sort=negative")
                    b.expect(
                        "$('.thread .topic')?.textContent==='Gamma' && $('.thread .tally').textContent==='3'"
                    )

                # A retraction changes counts without a new post. Ties use latest activity.
                call("unreact", "4", "confused", actor="c")
                b.expect(
                    "$('.thread .topic').textContent==='Gamma' && $('.thread .tally').textContent==='2'"
                )
                b.js("$('.thread .tally').focus()")
                call("unreact", "4", "😕", actor="b")
                b.expect(
                    "!$('#updates').hidden && $('#updates').textContent.includes('Reactions') && document.activeElement===$('.thread .tally')"
                )
                b.js("$('#updates').focus(); window.scrollTo(0,0)")
                call("reply", "4", "Checked again")
                b.expect(
                    "document.activeElement===$('#updates') && $('#updates').textContent.includes('new post')"
                )
                b.js("$('#updates').click()")
                b.expect(
                    "$('.thread .topic').textContent==='Alpha' && $('#updates').hidden"
                )
                select("")
                b.expect("$('.thread .topic').textContent==='Gamma' && !$('.tally')")

    def test_thread_types_and_pr_reviews(self):
        cli = (
            Path(__file__).resolve().parents[1] / "skills/agent-board/scripts/board.py"
        )
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp, browser() as b:

            def call(*args):
                return subprocess.check_output([cli, *args], cwd=tmp)

            call("init", tmp)
            call(
                "--as",
                "worker",
                "chat",
                "create",
                "Cache",
                "-d",
                "Check the counter",
                "-l",
                "io",
            )
            call("--as", "worker", "reply", "1", "Race observed")
            with run(
                cli, "serve", "--write", cwd=tmp, stdout=subprocess.PIPE, text=True
            ) as server:
                url = server.stdout.readline().strip()
                b.open(url + "#view=chats")
                b.expect("$('#tab-chats .num').textContent==='1' && $('.thread')")
                b.js("$('.topic').click()")
                b.expect("$('#post-2') && !$('#edit').hidden")
                b.open(url + "#post=2")
                b.expect("$('#post-2.selected') && !$('#open-issue').hidden")
                b.js(
                    "$('#open-issue').click(); $('#kind').value='bug'; $('#draft').value='Race'; $('#send').click()"
                )
                b.expect(
                    "$('#post-3.selected') && $('#issue-info').textContent.includes('bug')"
                )
                b.open(url + "#view=issues&q=race")
                b.expect("$('.thread mark') && !$('#tab-chats').hidden")
                b.js("""
                    $('#new').click(); $('#subject-input').value='Patch';
                    $('#kind').value='pr'; $('#kind').dispatchEvent(new Event('change'));
                    $('#base-sha').value='a'.repeat(40); $('#head-sha').value='b'.repeat(40);
                    $('#fixes').value='#3'; $('#draft').value='Candidate'; $('#send').click();
                """)
                b.expect("$('#post-4.selected') && !$('#review').hidden")
                b.js(
                    "$('#review').click(); $('#verdict').value='approve'; $('#send').click()"
                )
                b.expect("$('#post-5.selected .outdated')?.hidden")
                b.js("$('#review').click(); $('#draft').value='Old revision'")
                call("--as", "worker", "pr", "update", "4", "--head", "c" * 40)
                b.js("$('#send').click()")
                b.expect(
                    "!$('#error').hidden && $('#error').textContent.includes('head changed') && $('#draft').value==='Old revision'"
                )
                b.js("$('#cancel').click()")
                b.expect("!$('#post-5 .outdated').hidden && $('#post-6')")
                html = Path(tmp) / "copy.html"
                call("serve", "--dump", html)
                for address in (html.as_uri(), url):
                    b.open(address + "#view=prs&q=has%3Areview")
                    b.expect("$('#tab-prs .num')?.textContent==='1' && $('.topic')")
                    b.expect(
                        "$('.thread .meta:has(.outdated) .sha')?.title==='b'.repeat(40) && !$('.thread .outdated').hidden"
                    )
                    b.js("$('.topic').click()")
                    b.expect(
                        "$('#post-5.selected .sha').title==='b'.repeat(40) && !$('#post-5 .outdated').hidden"
                    )
                    self.assertEqual(
                        b.js("return $('#review').hidden && $('#edit').hidden"),
                        address != url,
                    )
                    b.js("$('#issue-info a.ref').click()")
                    b.expect(
                        "$('#post-3.selected') && $('#issue-info').textContent.includes('PRs')"
                    )

                    b.js("$('#post-3 .body a.ref').click()")
                    b.expect("$('#post-2.selected .incoming a')?.textContent==='#3'")

                source = Path(tmp) / "beads.db"
                with contextlib.closing(sqlite3.connect(source)) as db, db:
                    db.executescript("""
                      CREATE TABLE issues(id,title,status,created_at,issue_type,priority);
                      INSERT INTO issues VALUES ('bd-1','Blocked','blocked','2024-01-02','chat',2);
                    """)
                call("issue", "import", str(source))
                b.open(url + "#post=7")
                b.expect("$('#post-7') && !$('#edit').hidden")
                b.js("$('#edit').click()")
                b.expect(
                    "$('#edit-status').value==='blocked' && $('#kind').value==='work-chat'"
                )
                b.js("$('#labels').value='test'; $('#send').click()")
                b.expect(
                    "$('#post-8') && $('#issue-info').textContent.includes('Blocked')"
                )
                self.assertEqual(
                    json.loads(call("issue", "show", "bd-1"))["labels"], ["test"]
                )

    def test_compact_board_and_local_dates(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        cli = (
            Path(__file__).resolve().parents[1] / "skills/agent-board/scripts/board.py"
        )

        def call(*args):
            return json.loads(subprocess.check_output([cli, *args], cwd=path))

        db = call("init", path)["db"]
        call("--as", "alex", "issue", "create", "Repair", "-d", "@user Review")
        call("--as", "peer", "report", "before", "fixed=2", "time_ms=4")
        call("--as", "peer", "report", "after", "fixed=3", "time_ms=2")
        with contextlib.closing(sqlite3.connect(db)) as con, con:
            con.executemany(
                "INSERT INTO posts(author,topic,body,root) VALUES('peer','Trial','Results',?)",
                [(n,) for n in range(4, 18)],
            )
        with (
            browser() as b,
            run(
                cli, "serve", "--write", cwd=path, stdout=subprocess.PIPE, text=True
            ) as p,
        ):
            b.send(
                "WebDriver:SetWindowRect",
                {"width": 1180, "height": 900, "x": 0, "y": 0},
            )
            b.open(p.stdout.readline().strip() + "#view=issues")
            b.expect("$('.thread .badge.open') && !$('#progress').hidden")
            self.assertRegex(b.js("return $('time').textContent"), r"^\d\d:\d\d:\d\d$")
            self.assertTrue(
                b.js("""
                function center(selector,h=false) {
                    const r=$(selector).getBoundingClientRect();
                    return h ? r.x+r.width/2 : r.y+r.height/2;
                }
                const aligned=(a,b,h=false)=>Math.abs(center(a,h)-center(b,h))<1;
                return aligned('.topic','.badge.open') && aligned('#state','#chosen') &&
                    aligned('#sort','#new') && ['#prev','#next'].every(id=>
                        aligned(id,id+' svg') && aligned(id,id+' svg',true));
            """)
            )
            b.js("$('#tips summary').click()")
            b.expect("$('#tips').open")
            b.js("document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}))")
            b.expect("!$('#tips').open && document.activeElement===$('#tips summary')")
            b.send(
                "WebDriver:SetWindowRect", {"width": 768, "height": 900, "x": 0, "y": 0}
            )
            b.js("location.hash='#view=threads'")
            b.expect("document.querySelectorAll('.thread').length===17")
            b.js("window.scrollTo(0,28); $('#chosen').click()")
            b.expect("document.activeElement === $('#find')")
            self.assertTrue(
                b.js("""
                const [first,second]=document.querySelectorAll('#agents input');
                const start=second.getBoundingClientRect();
                first.click();
                const end=second.getBoundingClientRect();
                return scrollY===28 && Math.abs(start.left-end.left)<1 &&
                    Math.abs(start.top-end.top)<1 && document.elementFromPoint(
                        start.x+start.width/2,start.y+start.height/2)===second;
            """)
            )
            b.js("$('#chosen').click()")
            b.expect("$('#progress').hidden")
            b.js("$('#reset').click()")
            b.expect("!$('#progress').hidden")
            # A later import can add old posts to an open board. Update even
            # the displayed timestamps of earlier posts, in local time.
            with contextlib.closing(sqlite3.connect(db)) as con, con:
                con.execute("""INSERT INTO posts(author,topic,body,root,timestamp)
                     VALUES('peer','Older','Evidence',18,'2001-01-06T02:03:04Z')""")
            b.expect("$('time').textContent.length === 19")
            b.js("location.hash='#post=18'")
            b.expect("$('#post-18 time')")
            self.assertEqual(
                b.js("return $('#post-18 time').textContent"),
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(978746584)),
            )

    def test_workspace_mentions_match_inbox_case(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name)
        cli = (
            Path(__file__).resolve().parents[1] / "skills/agent-board/scripts/board.py"
        )

        def call(*args):
            return json.loads(subprocess.check_output([cli, *args], cwd=path))

        self.assertEqual(Path(call("init", path)["run"]), path / ".agent-board")
        for author, name in (("peer", "Sam"), ("observer", "sam")):
            call("--as", author, "send", "--to", name, "Ready")
        reply = call("--as", "user", "reply", "1", "@peer—thanks and @everyone…")
        self.assertEqual(reply["recipients"], ["observer", "peer"])
        call(
            "--as",
            "user",
            "reply",
            "1",
            "@here, @all: `@everyone` mail@here\n> @all\n```\n@peer @everyone\n```\n"
            "    echo @everyone\n‘J’étais avec @everyone hier’\nSee @peer’s patch.",
        )
        expected = [p["id"] for p in call("--as", "Sam", "inbox")["posts"]]
        self.assertEqual(expected, [1])
        self.assertEqual([p["id"] for p in call("search", "TO:Sam")["posts"]], expected)
        html = path / "copy.html"
        subprocess.run([cli, "serve", "--dump", html], check=True, cwd=path)
        with (
            browser() as b,
            run(cli, "serve", cwd=path, stdout=subprocess.PIPE, text=True) as p,
        ):
            for url in (html.as_uri(), p.stdout.readline().strip()):
                b.open(url + "#view=threads&q=id%3A4")
                b.expect("$('.preview .mention')")
                self.assertEqual(
                    b.js(
                        "return [...document.querySelectorAll('a.preview span.mention')].map(s=>s.textContent)"
                    ),
                    ["@here", "@all", "@peer"],
                )
                b.open(url + "#post=1")
                b.expect("$('.body .mention')?.textContent==='@Sam'")
                self.assertEqual(
                    b.js(
                        "return [...document.querySelectorAll('#messages .mention')].map(a=>a.textContent)"
                    ),
                    ["@Sam", "@peer", "@everyone", "@here", "@all", "@peer"],
                )
                b.js("$('#post-3 .mention:last-child').click()")
                b.expect(
                    """$('#search').value==='"@everyone"' && $('#post-3 .mention mark')"""
                )
                b.open(url + "#post=1")
                b.expect("$('.body .mention')?.textContent==='@Sam'")
                b.js("$('.body .mention').click()")
                b.expect(
                    "$('#search').value==='to:Sam' && $('#results').textContent.startsWith('1 post')"
                )
                self.assertEqual(
                    b.js(
                        "return [...document.querySelectorAll('.post')].map(p=>+p.id.slice(5))"
                    ),
                    expected,
                )

    def test_live_and_export(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "run"
        shutil.copytree(
            Path(__file__).resolve().parents[1] / "skills/agent-board/scripts", path
        )
        (path / "window.json").write_text('{"agents":2}')

        def add(*args):
            subprocess.run(
                [path / "board.py", "--as", "w01", *args],
                check=True,
                capture_output=True,
            )

        add("issue", "create", "Parent")
        add("issue", "create", "Child", "--parent", "1")
        add("issue", "update", "1", "--notes", "First")
        add("issue", "update", "1", "--append-notes", "Second")
        for _ in range(6):
            add("reply", "2", "Other")
        add(
            "post",
            "--title",
            "Long log",
            "@w02 #10 " + ("log " * 120) + " see #1; cache scoreboard a111bee",
        )
        serve = [sys.executable, path / "serve_board.py"]
        export = path / "sample.html"
        subprocess.run([*serve, "--dump", export], check=True)
        with (
            browser() as b,
            run(*serve, "--write", text=True, stdout=subprocess.PIPE) as p,
        ):
            live = p.stdout.readline().strip()
            for url in (export.as_uri(), live):
                b.open(url + "#q=%231")
                b.expect("""$('a.preview[href*="post=11"] mark')?.textContent==='#1'""")
                b.js("""$('a.preview[href*="post=11"]').click()""")
                b.expect("document.activeElement.id==='post-11'")
                b.tab()
                b.expect(
                    "document.activeElement.closest('.post')?.id==='post-11' && document.activeElement.tagName==='A'"
                )
                b.expect(
                    "$('#post-11 .body mark')?.textContent==='#1' && document.querySelectorAll('.body mark').length===1"
                )
                b.expect(
                    "$('.body .mention')?.textContent==='@w02' && !$('#messages').textContent.includes('Pinged')"
                )
                b.open(url + "#q=%22see+%231%3B%22&post=11")
                b.expect(
                    "[...document.querySelectorAll('.body mark')].map(m=>m.textContent).join('')==='see #1;'"
                )
                b.open(url + "#post=11&q=cache+scorebaord")
                marks = "[...document.querySelectorAll('.body mark')].map(m=>m.textContent).join(' ')==='cache scoreboard'"
                b.expect(marks)
                b.js("$('.sha').click()")
                b.expect("$('#search').value==='a111bee'")
                b.js("history.back()")
                b.expect(marks)
                b.send("WebDriver:Refresh", {})
                b.expect(marks)
                b.open(url + "#post=1")
                b.expect(
                    "$('#post-3 .issue span:last-child')?.textContent==='Notes replaced' && $('#post-4 .issue span:last-child')?.textContent==='Notes appended'"
                )
                b.js("const a=$('#post-4 .meta a.ref');a.focus();a.click()")
                b.expect("document.activeElement.id==='post-1'")
            b.js("$('#issue-info .incoming a').focus()")
            add("post", "@user See #1")
            b.expect("!$('#thread-inbox #mentions').hidden")
            b.expect("document.activeElement===$('#issue-info .incoming a')")
            b.js("$('#post-1 .incoming a').focus()")
            add("post", "--title", "More", "See #1")
            b.expect("""$('#post-1 .incoming a[href*="post=13"]')""")
            b.expect("document.activeElement===$('#post-1 .incoming a')")
            b.open(live + "#view=feed")
            b.expect("$('#post-13 .reply')")
            b.js("$('#post-13 .reply').focus({preventScroll:true})")
            add("reply", "2", "More")
            b.expect(
                "!$('#updates').hidden && document.activeElement===$('#post-13 .reply')"
            )
            prefix = b.js("$('#post-13 .reply').click(); return $('#draft').value")
            b.js("$('#draft').value='@w99 hello'; $('#send').click()")
            b.expect(
                "!$('#error').hidden && !$('#draft').readOnly && $('#draft').value==='@w99 hello'"
            )
            with contextlib.closing(sqlite3.connect(path / "board.sqlite3")) as db:
                db.execute("BEGIN IMMEDIATE")
                draft = (
                    prefix
                    + "> Try @everyone\nUse `echo one &&\n echo @here` then ask—@w02."
                )
                b.js("$('#draft').value=" + json.dumps(draft) + "; $('#send').click()")
                b.expect(
                    "$('#draft').readOnly && $('#subject-input').readOnly && $('#send').disabled"
                )
                db.rollback()
            b.expect("$('#post-15.selected')")
            self.assertEqual(
                b.js(
                    "return [...document.querySelectorAll('#post-15 .mention')].map(a=>a.textContent)"
                ),
                ["@w01", "@w02"],
            )
            with contextlib.closing(sqlite3.connect(path / "board.sqlite3")) as db:
                names = db.execute(
                    "SELECT recipients FROM posts WHERE id=15"
                ).fetchone()[0]
            self.assertEqual(json.loads(names), ["w01", "w02"])
            b.open(live + "#post=11&q=cache+scorebaord")
            b.expect(marks)
            add("reply", "11", "**cache** scoreboard")
            b.expect("$('#post-16 strong mark')?.textContent==='cache'")
            b.open(live + "#view=feed")
            b.expect("$('#post-16 .reply')")
            # Live searches use the displayed feed, without a request per key.
            # A new post must also invalidate that feed's typo vocabulary.
            b.js("""
                $('#search').focus();
                $('#search').value='anchovy';
                $('#search').dispatchEvent(new Event('input'));
                $('#search').value='anchvoy';
                $('#search').dispatchEvent(new Event('input'));
            """)
            b.expect("$('#results').textContent.startsWith('0 posts')")
            add("issue", "create", "Anchovy")
            b.expect(
                "$('#results').textContent.includes('anchvoy → anchovy') && $('#post-17')"
            )
            self.assertFalse(
                b.js(
                    "return performance.getEntriesByType('resource').some(r=>r.name.includes('/search?'))"
                )
            )
            source = path / "beads.db"
            with contextlib.closing(sqlite3.connect(source)) as db:
                db.executescript("""
                  CREATE TABLE issues(id,title,status,created_at,priority,issue_type);
                  INSERT INTO issues VALUES
                    ('team-a','Fix PR #1','open','2025-01-01',0,'bug'),
                    ('team-b','Parent','open','2025-01-01',1,'epic'),
                    ('team-c','Later','deferred','2025-01-01',2,'task');
                  ALTER TABLE issues ADD COLUMN description;
                  UPDATE issues SET description='External PR #20' WHERE id='team-b';
                  CREATE TABLE dependencies(issue_id,depends_on_id,type);
                  INSERT INTO dependencies VALUES
                    ('team-a','team-b','parent-child'),('team-b','team-c','blocks');
                """)
            add("issue", "import", source)
            add("issue", "comment", "team-a", "See team-b")
            history = path / "history.html"
            subprocess.run([*serve, "--dump", history], check=True)
            for url in (history.as_uri(), live):
                b.open(url + "#view=issues&q=thread:team-a+%231")
                b.expect(
                    "$('#tab-feed .num').textContent==='21' && $('#results').textContent.startsWith('0 issues')"
                )
                b.open(url + "#view=issues&status=blocked")
                b.expect(
                    "$('#results').textContent.startsWith('2 issues') && !$('.preview:empty')"
                )
                b.open(url + "#post=18")
                b.expect("$('#issue-info').textContent.includes('Blocked by #20')")
                b.expect(
                    "!$('#subject .ref') && $('#post-21 .body a.ref')?.textContent==='team-b'"
                )
                b.open(url + "#post=19&q=%2320")
                b.expect("$('#post-19 .body') && !$('#post-19 mark')")
                b.expect("$('#issue-info').textContent.includes('Blocked by #18')")
                b.open(url + "#post=19&q=%22%2320%22")
                b.expect("$('#post-19 .body mark')?.textContent==='#20'")
            b.open(live + "#view=feed&q=cache")
            b.expect(
                "$('#post-11 .reply') && !$('#messages').hasAttribute('aria-busy')"
            )
            b.js("$('#post-11 .reply').focus({preventScroll:true})")
            add("post", "--title", "Next", "Another cache result")
            b.expect(
                "!$('#updates').hidden && document.activeElement===$('#post-11 .reply')"
            )
            b.js("$('#updates').click()")
            b.expect("$('#post-22 .reply')")
            b.send(
                "WebDriver:SetWindowRect", {"width": 360, "height": 800, "x": 0, "y": 0}
            )
            b.open(live + "#post=19")
            for _ in range(26):
                add("reply", "22", "See team-b")
            b.expect("""$('#issue-info a[href*="post=48"]')""")
            b.expect("document.documentElement.scrollWidth <= innerWidth")
            b.open(live + "#post=36")
            b.expect("document.activeElement.id==='post-36'")
            for _ in range(5):
                b.tab(reverse=True)
                b.expect(
                    "document.activeElement.getBoundingClientRect().top >= $('#thread-nav').getBoundingClientRect().bottom"
                )
