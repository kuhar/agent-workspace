#!/usr/bin/env python3
"""Serve a private, read-only message board or export it to one HTML file."""

import argparse
import json
import os
import secrets
import sqlite3
import sys
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from board import read_post

HERE = Path(__file__).resolve().parent
BATCH = 500


def board_name(db):
    window = db.parent / "window.json"
    if window.is_file():
        state = json.loads(window.read_text(encoding="utf-8"))
        if isinstance(state, dict) and state.get("name"):
            return state["name"]
    return db.parent.parent.name if db.parent.name == "harness" else db.parent.name


def updates(db, after, archive, name, limit=BATCH):
    data = {"name": name, "archive": archive, "posts": [], "more": False}
    if not after and not db.exists() and (db.parent / "window.json").is_file():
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
    page = page.replace("@NONCE@", secrets.token_urlsafe(18))
    page = page.replace("@CONNECT@", "'self'" if snapshot is None else "'none'")
    # The HTML parser must never see a closing script tag in a post.
    data = json.dumps(snapshot, separators=(",", ":")).replace("<", r"\u003c")
    return page.replace("@DATA@", data)


def serve(db, port, archive, name):
    prefix = "/" + secrets.token_urlsafe(18) + "/"
    page = document()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass  # Keep the private URL out of access logs.

        def respond(self, content_type, content):
            payload = content.encode()
            self.send_response(200)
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
            if self.headers.get("Host", "").partition(":")[0] not in (
                "127.0.0.1",
                "localhost",
            ):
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
                except sqlite3.Error:
                    self.send_error(503, "Board unavailable")
                    return
                self.respond("application/json", json.dumps(data))
            else:
                self.send_error(404)

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"http://127.0.0.1:{server.server_port}{prefix}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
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
    args = parser.parse_args()
    path = args.board.expanduser().resolve()
    db = path / "board.sqlite3" if path.is_dir() else path
    if not db.is_file() and not (path / "window.json").is_file():
        parser.error(f"no board at {db}. Specify a run directory or SQLite file")
    wal = db.with_name(db.name + "-wal")
    if args.archive and (not db.is_file() or (wal.exists() and wal.stat().st_size)):
        parser.error(
            "--archive needs a finished snapshot. Use live mode for an active board"
        )
    if not 0 <= args.port <= 65535:
        parser.error("invalid port")
    os.umask(0o077)
    try:
        name = board_name(db)
        if args.dump is None:
            serve(db, args.port, args.archive, name)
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
