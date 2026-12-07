#!/usr/bin/env python3
"""Private discussion board. Use --help for the command list."""

import argparse
import errno
import fcntl
import json
import math
import os
import re
import select
import sqlite3
import stat
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path

import board_issues
import board_search

HERE = Path(__file__).resolve().parent
NAME = r"[A-Za-z0-9_][A-Za-z0-9_-]*"


def window(run=HERE):
    try:
        return json.loads((run / "window.json").read_text())
    except FileNotFoundError:
        return {}


def roster(run=HERE):
    count = window(run).get("agents")
    if count is not None:
        return {"coordinator"} | {f"w{i:02}" for i in range(1, count + 1)}


def pipe(name, run=HERE):
    if not re.fullmatch(NAME, name) or len(name) > 80:
        raise ValueError("invalid inbox name")
    return run / f".ping-{name}"


def signal(name, run, *, check=False):
    # A named pipe has a reader only for the lifetime of the foreground wait.
    try:
        fd = os.open(pipe(name, run), os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENXIO):
            return False
        raise
    try:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise ValueError("expected a notification pipe")
        if not check:
            os.write(fd, b"!")
        return True
    except BlockingIOError:
        return True  # Already signaled, the reader catches up by ID.
    except BrokenPipeError:
        return False
    finally:
        os.close(fd)


def here(run=HERE):
    return {
        p.name[6:] for p in run.glob(".ping-*") if signal(p.name[6:], run, check=True)
    }


def recipients(db, run, author, body):
    # Only an address list at the start sends pings. Quoted examples,
    # inherited topics, email addresses and mentions in prose don't notify.
    header = re.match(rf"^(@{NAME}(?:[ ,\t]+@{NAME})*)(?=[\s,:]|$)", body)
    if not header:
        return None
    addresses = set(re.findall(rf"@({NAME})", header[0]))
    members = roster(run)
    names = addresses - {"everyone", "here"}
    if members is not None and (unknown := names - members - {"user"}):
        raise ValueError("unknown recipient: " + ", ".join(sorted(unknown)))
    if "here" in addresses:
        names.update(here(run))
    if "everyone" in addresses:
        if members is None:
            members = here(run) | {
                r[0] for r in db.execute("SELECT DISTINCT author FROM posts")
            }
        names.update(members)
    names.discard(author)
    for name in names:
        pipe(name)
    return sorted(names)


@contextmanager
def listener(name):
    path = pipe(name)
    try:
        os.mkfifo(path, 0o600)
    except FileExistsError:
        pass
    # Keep the inode for re-entry. Closing the FD also clears presence on a crash.
    fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            raise ValueError("expected a notification pipe")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("inbox already has a listener") from None
        yield fd
    finally:
        os.close(fd)


def page(rows, after):
    return {"posts": rows, "next_cursor": rows[-1]["id"] if rows else after}


def inbox(db, args):
    members = roster()
    pipe(args.author)
    if members is not None and args.author not in members | {"user"}:
        raise ValueError("unknown inbox")

    def read(after):
        if not any(
            r["name"] == "recipients" for r in db.execute("PRAGMA table_info(posts)")
        ):
            return page([], args.after)
        # Names contain no JSON escapes. Match the entire quoted name.
        rows = db.execute(
            "SELECT * FROM posts WHERE id>? AND instr(recipients,?) ORDER BY id LIMIT ?",
            (after, json.dumps(args.author), args.limit),
        )
        return page([read_post(row) for row in rows], args.after)

    if not args.wait:
        return read(args.after)
    until = time.monotonic() + args.wait
    # Arm before reading, so a racing post is either in the query or wakes us.
    with listener(args.author) as fd:
        after = args.after
        result = page([], after)
        while True:
            # Sample the upper bound before reading. Skip old rows on later
            # checks without missing a commit racing the read.
            newest = db.execute("SELECT max(id) FROM posts").fetchone()[0] or 0
            if newest > after:
                result = read(after)
                after = newest
            state = window()
            left = (state.get("deadline") or math.inf) - time.time()
            if state.get("closed") or left <= 0:
                return {**result, "closed": True}
            timeout = min(until - time.monotonic(), left)
            if result["posts"] or timeout <= 0:
                return result
            # Recheck for early close or a writer that died just after COMMIT.
            if select.select([fd], [], [], min(2, timeout))[0]:
                os.read(fd, 4096)


def progress(fields, minimize=(), maximize=()):
    candidate, *pairs = fields
    if not candidate.strip() or not pairs:
        raise ValueError("--progress requires a candidate and at least one NAME=NUMBER")
    metrics = {}
    for pair in pairs:
        name, sep, number = pair.partition("=")
        name = name.strip()
        if not sep or not name or name in metrics:
            raise ValueError("progress metrics must have distinct nonempty names")
        try:
            value = float(number)
        except ValueError:
            raise ValueError(f"expected a number for {name}") from None
        if not math.isfinite(value):
            raise ValueError(f"expected a finite number for {name}")
        if value.is_integer() and abs(value) <= 2**53 - 1:
            value = int(value)
        elif number.strip().lstrip("+-").isdecimal():
            raise ValueError(f"{name} exceeds the browser's safe integer range")
        metrics[name] = value
    # Pairs preserve the display order even for numeric metric names.
    report = {"candidate": candidate.strip(), "metrics": list(metrics.items())}
    goals = {}
    for direction, names in (("min", minimize), ("max", maximize)):
        for name in names:
            if name not in metrics or name in goals:
                raise ValueError(f"expected a distinct reported metric for {name!r}")
            goals[name] = direction
    if goals:
        report["goals"] = goals
    return report


def read_post(row):
    post = dict(row)
    for field in ("progress", "recipients", "issue"):
        raw = post.pop(field, None)
        if raw is not None:
            post[field] = json.loads(raw)
    return post


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="cmd", required=True)
    post = commands.add_parser("post")
    post.add_argument("--as", dest="author", required=True)
    where = post.add_mutually_exclusive_group(required=True)
    where.add_argument("--topic")
    where.add_argument("--reply-to", type=int)
    post.add_argument(
        "--progress",
        nargs="+",
        action="append",
        metavar="FIELD",
        help="attach CANDIDATE NAME=NUMBER [NAME=NUMBER ...] in display order",
    )
    for option in ("minimize", "maximize"):
        post.add_argument(
            "--" + option,
            nargs="+",
            action="extend",
            default=[],
            metavar="NAME",
            help=f"declare which reported metrics to {option} (once per metric)",
        )
    commands.add_parser("here", help="list agents currently waiting for a ping")
    receive = commands.add_parser(
        "inbox", help="read pings, optionally waiting for one"
    )
    receive.add_argument("--as", dest="author", required=True)
    receive.add_argument("--wait", type=int, default=0, metavar="SECONDS")
    lookup = commands.add_parser("search")
    lookup.add_argument(
        "text",
        help='words, "phrases", -omit, from:, to:, topic:, id:, thread:, has:progress or has:ping',
    )
    lookup.add_argument("--offset", type=int, default=0)
    lookup.add_argument("--limit", type=int, default=100, help="0 means all")
    board_issues.arguments(commands)
    for cmd in (commands.add_parser("feed"), receive):
        cmd.add_argument("--after", type=int, default=0)
        cmd.add_argument("--limit", type=int, default=100)
    commands.add_parser("thread").add_argument("id", type=int)
    a = parser.parse_args()
    if a.cmd in ("feed", "inbox") and (a.after < 0 or a.limit < 1):
        parser.error("invalid cursor or limit")
    if a.cmd == "search" and (a.offset < 0 or a.limit < 0):
        parser.error("invalid offset or limit")
    if a.cmd == "inbox" and a.wait < 0:
        parser.error("invalid wait")
    if a.cmd == "post" and (a.minimize or a.maximize) and not a.progress:
        parser.error("--minimize and --maximize require --progress")
    if a.cmd == "post" and a.progress:
        if len(a.progress) != 1:
            parser.error("supply one --progress tuple per post")
        try:
            a.progress = progress(a.progress[0], a.minimize, a.maximize)
        except ValueError as e:
            parser.error(str(e))
    body = sys.stdin.read().rstrip("\n") if a.cmd == "post" else ""
    os.umask(0o077)
    try:
        with connect(HERE) as db:
            return handle(db, a, body)
    except (ValueError, OSError, sqlite3.Error, OverflowError) as exc:
        parser.error(str(exc))


@contextmanager
def connect(run):
    with closing(sqlite3.connect(run / "board.sqlite3", timeout=30)) as db:
        db.row_factory = sqlite3.Row
        # Serialize the initial WAL transition. It can otherwise race despite
        # the busy timeout. No file lock is held for normal reads and writes.
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            with (run / "board.py").open("rb") as init:
                fcntl.flock(init, fcntl.LOCK_EX)
                if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                    raise ValueError("board requires SQLite WAL support")
        db.execute("""CREATE TABLE IF NOT EXISTS posts(
            id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL,
            timestamp TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
            topic TEXT NOT NULL, body TEXT NOT NULL, root INTEGER, reply_to INTEGER,
            progress TEXT, recipients TEXT, issue TEXT)""")
        yield db


def lookup(db, i):
    row = db.execute("SELECT root,topic FROM posts WHERE id=?", (i,)).fetchone()
    if row is None:
        raise ValueError("unknown post")
    return row


def post(db, run, author, body, topic=None, reply_to=None, progress=None, change=None):
    state = None
    with db:
        if change:
            db.execute("BEGIN IMMEDIATE")
            topic, reply_to, body, state = board_issues.change(db, change)
        root, topic = lookup(db, reply_to) if reply_to is not None else (None, topic)
        if not all(s.strip() for s in (author, topic, body)):
            raise ValueError("author, topic and body must be nonempty")
        names = recipients(db, run, author, body)
        i = db.execute(
            "INSERT INTO posts(author,topic,body,root,reply_to) VALUES(?,?,?,?,?)",
            (author, topic, body, root, reply_to),
        ).lastrowid
        if root is None:
            db.execute("UPDATE posts SET root=id WHERE id=?", (i,))
        extra = {"progress": progress, "recipients": names, "issue": state}
        # The INSERT holds the writer lock across the legacy schema check.
        columns = {r["name"] for r in db.execute("PRAGMA table_info(posts)")}
        for key, value in extra.items():
            if value is None:
                continue
            if key not in columns:
                db.execute(f"ALTER TABLE posts ADD COLUMN {key} TEXT")
            db.execute(f"UPDATE posts SET {key}=? WHERE id=?", (json.dumps(value), i))
    result = {"id": i}
    if names is not None:
        # Wake readers only after the post and recipient snapshot are durable.
        result.update(recipients=names, notified=[])
        for name in names:
            try:
                if signal(name, run):
                    result["notified"].append(name)
            except (ValueError, OSError) as exc:
                print(f"{name} notification failed: {exc}", file=sys.stderr)
    if change:
        if change.action == "comments":
            return {**result, "issue_id": root, "text": body, "author": author}
        item = {**result, "id": root or i, "post_id": i, "title": topic, **state}
        if change.action == "create":
            return i if change.silent else item
        return [item]
    return result


def handle(db, a, body):
    if a.cmd == "post":
        return post(db, HERE, a.author, body, a.topic, a.reply_to, a.progress)
    if a.cmd == "here":
        return {"here": sorted(here())}
    if a.cmd == "inbox":
        return inbox(db, a)
    if a.cmd == "feed":
        rows = db.execute(
            "SELECT * FROM posts WHERE id>? ORDER BY id LIMIT ?", (a.after, a.limit)
        )
        return page([read_post(r) for r in rows], a.after)
    if a.cmd == "thread":
        root = lookup(db, a.id)[0]
        rows = db.execute("SELECT * FROM posts WHERE root=? ORDER BY id", (root,))
        return {"posts": [read_post(r) for r in rows]}
    if a.cmd in ("issue", "br") and board_issues.writing(a):
        board_issues.prepare(a)
        return post(db, HERE, a.author, None, change=a)
    posts = [read_post(r) for r in db.execute("SELECT * FROM posts ORDER BY id")]
    if a.cmd == "search":
        hits = board_search.search(posts, board_issues.states(posts), a.text)
        return board_search.results(hits, "posts", a)
    return board_issues.inspect(posts, a)


if __name__ == "__main__":
    print(json.dumps(main(), separators=(",", ":"), ensure_ascii=False))
