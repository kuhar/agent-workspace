#!/usr/bin/env python3
"""Private discussion board. Use --help for the command list."""

import argparse
import fcntl
import json
import math
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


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
    raw = post.pop("progress", None)
    if raw is not None:
        post["progress"] = json.loads(raw)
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
    feed = commands.add_parser("feed")
    feed.add_argument("--after", type=int, default=0)
    feed.add_argument("--limit", type=int, default=100)
    commands.add_parser("thread").add_argument("id", type=int)
    commands.add_parser("search").add_argument("text")
    a = parser.parse_args()
    if a.cmd == "post" and (a.minimize or a.maximize) and not a.progress:
        parser.error("--minimize and --maximize require --progress")
    if a.cmd == "post" and a.progress:
        if len(a.progress) != 1:
            parser.error("supply one --progress tuple per post")
        try:
            report = progress(a.progress[0], a.minimize, a.maximize)
            a.progress = json.dumps(report, ensure_ascii=False)
        except ValueError as e:
            parser.error(str(e))
    body = sys.stdin.read().rstrip("\n") if a.cmd == "post" else ""
    script = Path(__file__).resolve()
    os.umask(0o077)
    with closing(sqlite3.connect(script.with_suffix(".sqlite3"), timeout=30)) as db:
        return handle(db, script, parser, a, body)


def handle(db, script, parser, a, body):
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=30000")
    # Simultaneous journal mode changes on an empty DB can fail without
    # waiting for busy_timeout. Serialize the initial transition only.
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
        with script.open("rb") as init:
            fcntl.flock(init, fcntl.LOCK_EX)
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                parser.error("board requires SQLite WAL support")
    db.execute("""CREATE TABLE IF NOT EXISTS posts(
        id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL,
        timestamp TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        topic TEXT NOT NULL, body TEXT NOT NULL, root INTEGER, reply_to INTEGER,
        progress TEXT)""")

    def has_progress():
        return any(
            r["name"] == "progress" for r in db.execute("PRAGMA table_info(posts)")
        )

    def lookup(i):
        row = db.execute("SELECT root,topic FROM posts WHERE id=?", (i,)).fetchone()
        if row is None:
            parser.error("unknown post")
        return row

    def select(clause, params):
        return [
            read_post(r)
            for r in db.execute("SELECT * FROM posts WHERE " + clause, params)
        ]

    if a.cmd == "post":
        root, topic = lookup(a.reply_to) if a.reply_to is not None else (None, a.topic)
        if not all(s.strip() for s in (a.author, topic, body)):
            parser.error("author, topic and body must be nonempty")
        with db:
            i = db.execute(
                "INSERT INTO posts(author,topic,body,root,reply_to) VALUES(?,?,?,?,?)",
                (a.author, topic, body, root, a.reply_to),
            ).lastrowid
            if root is None:
                db.execute("UPDATE posts SET root=id WHERE id=?", (i,))
            if a.progress:
                # The INSERT holds the writer lock across the legacy schema check.
                if not has_progress():
                    db.execute("ALTER TABLE posts ADD COLUMN progress TEXT")
                db.execute("UPDATE posts SET progress=? WHERE id=?", (a.progress, i))
        return {"id": i}
    if a.cmd == "feed":
        if a.after < 0 or a.limit < 1:
            parser.error("invalid cursor or limit")
        rows = select("id>? ORDER BY id LIMIT ?", (a.after, a.limit))
        return {"posts": rows, "next_cursor": rows[-1]["id"] if rows else a.after}
    if a.cmd == "thread":
        return {"posts": select("root=? ORDER BY id", (lookup(a.id)[0],))}
    query = "instr(lower(topic),lower(?1)) OR instr(lower(body),lower(?1))"
    if has_progress():
        query += " OR instr(lower(progress),lower(?1))"
    return {"posts": select(query + " ORDER BY id", (a.text,))}


if __name__ == "__main__":
    print(json.dumps(main(), separators=(",", ":"), ensure_ascii=False))
