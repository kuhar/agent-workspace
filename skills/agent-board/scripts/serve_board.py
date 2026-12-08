#!/usr/bin/env python3
"""Serve a private message board locally or export it to one HTML file."""

import argparse
import json
import os
import re
import secrets
import sqlite3
import sys
from contextlib import closing
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from board import connect, post, read_post
from board_issues import states
from board_search import Index, ranked

HERE = Path(__file__).resolve().parent
BATCH = 500


def metadata(folder):
    return folder / ("board.json" if folder.name == ".agent-board" else "window.json")


def board_name(db):
    window = metadata(db.parent)
    if window.is_file():
        state = json.loads(window.read_text(encoding="utf-8"))
        if isinstance(state, dict) and state.get("name"):
            return state["name"]
    return db.parent.parent.name if db.parent.name == "harness" else db.parent.name


def updates(db, after, archive, name, limit=BATCH):
    if db.is_symlink():
        raise sqlite3.OperationalError("refusing a linked board database")
    data = {"name": name, "archive": archive, "posts": [], "more": False}
    if db.parent.name == ".agent-board":
        data["workspace"] = True
    if not after and not db.exists() and metadata(db.parent).is_file():
        return data  # Prepared, no posts yet.
    # Open fresh snapshots so writers can checkpoint and WAL commits are visible.
    uri = db.as_uri() + "?mode=ro" + ("&immutable=1" if archive else "")
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM posts WHERE id > ? ORDER BY id LIMIT ?", (after, limit)
        ).fetchall()
    data.update(posts=[read_post(row) for row in rows], more=len(rows) == limit)
    return data


def document(snapshot=None):
    page = (HERE / "viewer.html").read_text(encoding="utf-8")
    page = page.replace(
        "@SEARCH@", (HERE / "board_search.js").read_text(encoding="utf-8")
    )
    page = page.replace("@NONCE@", secrets.token_urlsafe(18))
    page = page.replace("@CONNECT@", "'self'" if snapshot is None else "'none'")
    # The HTML parser must never see a closing script tag in a post.
    data = json.dumps(snapshot, separators=(",", ":")).replace("<", r"\u003c")
    return page.replace("@DATA@", data)


def matches(index_at, args):
    def get(key):
        return args.get(key, [""])[0]

    # Keep ranks and issue status consistent with the displayed feed cursor.
    through = int(get("through"))
    query = get("q")
    if through < 0 or len(query) > 1024:
        raise ValueError("invalid search")
    index = index_at(through)
    issues = index.issues
    topic, view = get("topic"), get("view")
    allowed = {
        p["id"]
        for p, _, _ in index.docs
        if p["id"] == p["root"]
        and (not topic or p["topic"] == topic)
        and (
            view != "submissions"
            or p["topic"] == "submission"
            and p["id"] not in issues
        )
        and (view != "issues" or p["id"] in issues)
    }
    hits = ranked(index, query, allowed, args.get("agent"))
    return [[p["id"], fixes] for _, p, fixes in hits]


def serve(db, port, archive, name, write):
    prefix = "/" + secrets.token_urlsafe(18) + "/"
    page = document()

    @lru_cache(maxsize=1)
    def index_at(through):
        rows = updates(db, 0, archive, name, limit=-1)["posts"]
        if through and (not rows or through > rows[-1]["id"]):
            raise ValueError("cursor ahead of board")
        rows = [p for p in rows if p["id"] <= through]
        return Index(rows, states(rows))

    class Handler(BaseHTTPRequestHandler):
        def local(self):
            # A loopback port forward may use a different browser-side port.
            return re.fullmatch(
                r"(127\.0\.0\.1|localhost)(:[0-9]{1,5})?", self.headers.get("Host", "")
            )

        def log_message(self, *_args):
            pass  # Keep the private URL out of access logs.

        def respond(self, content_type, content, status=200):
            payload = content.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            path, _, query = self.path.partition("?")
            if not self.local():
                self.send_error(403)
                return
            if path == prefix:
                self.respond("text/html", page)
            elif path == prefix + "updates":
                try:
                    after = int(parse_qs(query).get("after", ["0"])[0])
                    if not 0 <= after < 2**63:
                        raise ValueError
                except ValueError:
                    self.send_error(400)
                    return
                try:
                    data = updates(db, after, archive, name)
                    data["write"] = write
                except sqlite3.Error:
                    self.send_error(503, "Board unavailable")
                    return
                self.respond("application/json", json.dumps(data))
            elif path == prefix + "search":
                try:
                    data = matches(index_at, parse_qs(query))
                except ValueError:
                    self.send_error(400)
                    return
                except sqlite3.Error:
                    self.send_error(503, "Board unavailable")
                    return
                self.respond("application/json", json.dumps(data))
            else:
                self.send_error(404)

        def do_POST(self):
            if not write:
                self.send_error(405)
                return
            if (
                not self.local()
                or self.headers.get("Origin") != "http://" + self.headers["Host"]
            ):
                self.send_error(403)
                return
            if self.path != prefix + "post":
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if (
                    not 0 < length <= 65536
                    or self.headers.get_content_type() != "application/json"
                ):
                    raise ValueError("expected JSON up to 64 KiB")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict) or set(data) not in (
                    {"topic", "body"},
                    {"reply_to", "body"},
                ):
                    raise ValueError("send a topic or a reply ID and a body")
                if not isinstance(data["body"], str) or not data["body"].strip():
                    raise ValueError("invalid body")
                if "topic" in data and (
                    not isinstance(data["topic"], str) or len(data["topic"]) > 200
                ):
                    raise ValueError("invalid topic")
                if "reply_to" in data and (
                    type(data["reply_to"]) is not int
                    or not 0 < data["reply_to"] < 2**63
                ):
                    raise ValueError("invalid reply ID")
                with connect(db.parent) as conn:
                    result = post(conn, db.parent, "user", **data)
            except (ValueError, RecursionError) as exc:
                self.respond("application/json", json.dumps({"error": str(exc)}), 400)
                return
            except (OSError, sqlite3.Error):
                self.send_error(503, "Board unavailable")
                return
            self.respond("application/json", json.dumps(result), 201)

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"http://127.0.0.1:{server.server_port}{prefix}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def main(argv=None, *, discover=None):
    parser = argparse.ArgumentParser(
        prog="board serve" if discover else None, description=__doc__
    )
    if discover is None:
        parser.add_argument(
            "board",
            nargs="?",
            type=Path,
            default=HERE,
            help="run directory or SQLite file (default: beside this script)",
        )
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--port", type=int, default=0, help="local port (default: automatic)"
    )
    output.add_argument(
        "--dump",
        metavar="FILE",
        nargs="?",
        const="-",
        help="export offline HTML to a new file or stdout (-) and exit",
    )
    parser.add_argument(
        "--archive",
        action="store_true",
        help="read a finished SQLite snapshot without polling or creating WAL files",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="let anyone with the private live URL post and reply as user",
    )
    args = parser.parse_args(argv)
    path = discover() if discover else args.board.expanduser().resolve()
    db = path / "board.sqlite3" if path.is_dir() else path
    if db.is_symlink():
        parser.error("refusing a linked board database")
    if not db.is_file() and not metadata(path).is_file():
        parser.error(f"no board at {db}. Specify a run directory or SQLite file")
    wal = db.with_name(db.name + "-wal")
    if args.archive and (not db.is_file() or (wal.exists() and wal.stat().st_size)):
        parser.error(
            "--archive needs a finished snapshot. Use live mode for an active board"
        )
    if not 0 <= args.port <= 65535:
        parser.error("invalid port")
    if args.write and (
        args.archive
        or args.dump is not None
        or db.name != "board.sqlite3"
        or not (
            (db.parent / "board.py").is_file()
            or (db.parent.name == ".agent-board" and metadata(db.parent).is_file())
        )
    ):
        parser.error(
            "--write needs a live board and cannot be combined with --dump or --archive"
        )
    os.umask(0o077)
    try:
        name = board_name(db)
        if args.dump is None:
            serve(db, args.port, args.archive, name, args.write)
        else:
            # A single SELECT captures all committed posts at the same instant.
            page = document(updates(db, 0, args.archive, name, limit=-1))
            if args.dump == "-":
                sys.stdout.buffer.write(page.encode())
            else:
                with Path(args.dump).expanduser().open("x", encoding="utf-8") as f:
                    f.write(page)
    except (OSError, sqlite3.Error) as e:
        parser.exit(1, f"{e}\n")


if __name__ == "__main__":
    main()
