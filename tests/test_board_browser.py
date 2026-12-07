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
    def test_live_and_export(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "run"
        shutil.copytree(
            Path(__file__).resolve().parents[1] / "skills/local-swarm/scripts", path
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
                    "$('#post-3')?.textContent.includes('Notes replaced') && $('#post-4').textContent.includes('Notes appended')"
                )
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
            b.js(
                "$('#post-13 .reply').click(); $('#draft').value='@w99 hello'; $('#send').click()"
            )
            b.expect(
                "!$('#error').hidden && !$('#draft').readOnly && $('#draft').value==='@w99 hello'"
            )
            with contextlib.closing(sqlite3.connect(path / "board.sqlite3")) as db:
                db.execute("BEGIN IMMEDIATE")
                b.js("$('#draft').value='@w02 hello'; $('#send').click()")
                b.expect(
                    "$('#draft').readOnly && $('#subject-input').readOnly && $('#send').disabled"
                )
                db.rollback()
            b.expect("$('#post-15.selected .mention')?.textContent==='@w02'")
