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

import board_reactions
import board_store as store
from board import MENTIONS, connect, post, read_post, thread
from board_issues import thread_page, update_fields
from board_model import VIEWS, in_view, initial, states, status_matches, type_name
from board_search import Index, ranked

HERE = Path(__file__).resolve().parent
BATCH = 500


def metadata(folder):
    return folder / (
        "board.json"
        if folder.name in store.DIRS or store.named(folder)
        else "window.json"
    )


def board_name(db, run):
    window = metadata(run)
    if window.is_file():
        state = json.loads(window.read_text(encoding="utf-8"))
        if isinstance(state, dict) and state.get("name"):
            return state["name"]
    return db.parent.parent.name if db.parent.name == "harness" else db.parent.name


def prepared_empty(db, run):
    return metadata(run).is_file() and (
        (db.name == store.LEGACY and not db.exists())
        or (db.is_file() and not db.stat().st_size)
    )


def read_board(db, archive):
    # Fresh snapshots let writers checkpoint and make WAL commits visible.
    uri = db.as_uri() + "?mode=ro" + ("&immutable=1" if archive else "")
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def updates(db, after, archive, name, limit=BATCH, *, run=None, reactions_after=None):
    if db.is_symlink():
        raise sqlite3.OperationalError("refusing a linked board database")
    run = run or db.parent
    data = {
        "name": name,
        "archive": archive,
        "posts": [],
        "more": False,
    }
    if reactions_after is not None:
        data.update(reactions=[], reaction_cursor=reactions_after)
    if (
        run.name in store.DIRS
        or store.named(run)
        and not (run / "window.json").is_file()
    ):
        data["workspace"] = True
    if not after and prepared_empty(db, run):
        return data  # Prepared, no posts yet.
    with read_board(db, archive) as conn:
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT * FROM posts WHERE id > ? ORDER BY id LIMIT ?", (after, limit)
        ).fetchall()
        if reactions_after is not None:
            changes = board_reactions.changes(conn, reactions_after, limit)
            if changes:
                data.update(reactions=changes, reaction_cursor=changes[-1]["version"])
                data["more"] = len(changes) == limit
    data["posts"] = [read_post(row) for row in rows]
    data["more"] |= len(rows) == limit
    return data


def search_script():
    return (
        f"const viewTypes = {json.dumps(VIEWS)};\n"
        f"const legacy = {json.dumps([initial(''), initial('submission')])};\n"
        + (HERE / "board_search.js").read_text(encoding="utf-8")
    )


def document(snapshot=None):
    page = (HERE / "viewer.html").read_text(encoding="utf-8")
    page = page.replace("@SEARCH@", search_script())
    page = page.replace("@PALETTE@", json.dumps(board_reactions.PALETTE))
    page = page.replace("@NONCE@", secrets.token_urlsafe(18))
    # Python's word characters include Unicode letters and numbers. JS \w
    # is ASCII even in Unicode mode, which can split quoted contractions.
    pattern = MENTIONS.pattern.replace(r"\w", r"[\p{L}\p{N}_]")
    page = page.replace("@MENTIONS@", json.dumps(pattern))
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
    topic, view, status = get("topic"), get("view") or "threads", get("status")
    if view not in ("threads", "feed", "issues", *VIEWS):
        raise ValueError("unknown view")
    allowed = {
        p["id"]
        for p, _, _ in index.docs
        if p["id"] == p["root"]
        and (not topic or p["topic"] == topic)
        and in_view(issues[p["id"]], view)
        and (not status or status_matches(issues[p["id"]], issues, status))
    }
    hits = ranked(index, query, allowed, args.get("agent"))
    return [[p["id"], fixes] for _, p, fixes in hits]


def thread_list(db, run, archive, query):
    args = parse_qs(query, keep_blank_values=True)
    options = {"types": args.pop("type", ()), "tags": args.pop("label", ())}
    for key, values in args.items():
        if len(values) != 1:
            raise ValueError(f"duplicate {key}")
        value = values[0]
        if key in ("limit", "offset", "through"):
            options[key] = int(value)
        elif key == "status":
            options[key] = value
        elif key == "all" and value in ("0", "1"):
            options["include_closed"] = value == "1"
        else:
            raise ValueError(f"invalid thread list option: {key}")
    if prepared_empty(db, run):
        return thread_page(None, **options)
    with read_board(db, archive) as conn:
        return thread_page(conn, **options)


def write_request(db, run, action, data):
    """Accept only public fields. Identity, file input and board selection stay local."""
    if not isinstance(data, dict):
        raise TypeError("expected a JSON object")
    if action == "post" and "reply_to" in data:
        required, optional = {"body", "reply_to"}, set()
    elif action == "post":
        required = {"topic", "body"}
        optional = {
            "issue_type",
            "labels",
            "base",
            "head",
            "fixes",
            "priority",
            "status",
            "parent",
            "ref",
        }
    elif action == "update":
        required = {"id"}
        optional = {
            "issue_type",
            "head",
            "priority",
            "status",
            "reason",
            "add_label",
            "remove_label",
        }
    elif action == "review":
        required, optional = {"id", "head", "verdict"}, {"body"}
    elif action == "react":
        required, optional = {"id", "emoji"}, {"remove"}
    else:
        raise ValueError("unknown action")
    if not required <= data.keys() <= required | optional:
        raise ValueError(f"missing or unexpected fields for {action}")
    for k, v in data.items():
        if k in ("id", "reply_to", "parent", "fixes", "ref"):
            valid = type(v) is int and 0 < v < 2**63
        elif k == "priority":
            valid = type(v) is int
        elif k == "remove":
            valid = isinstance(v, bool)
        elif k in ("labels", "add_label", "remove_label"):
            valid = isinstance(v, list) and all(isinstance(s, str) for s in v)
        else:
            valid = isinstance(v, str)
        if not valid:
            raise ValueError(f"invalid {k}")
    if "issue_type" in data:
        data["issue_type"] = type_name(data["issue_type"])
    if action == "react":
        return board_reactions.set_reaction(
            db, "user", data["id"], data["emoji"], data.get("remove", False)
        )
    if action == "post":
        if len(data.get("topic", "")) > 200:
            raise ValueError("topic too long")
        return post(db, run, "user", **data)
    if action == "review":
        change = argparse.Namespace(action=action, message=data.pop("body", ""), **data)
    else:
        change = update_fields(**data)
    return post(db, run, "user", None, change=change)


def serve(db, port, archive, name, write, run):
    prefix = "/" + secrets.token_urlsafe(18) + "/"
    page = document()

    @lru_cache(maxsize=1)
    def index_at(through):
        rows = updates(db, 0, archive, name, limit=-1, run=run)["posts"]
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
            elif path in (prefix + "thread", prefix + "threads", prefix + "reactions"):
                try:
                    if db.is_symlink():
                        raise ValueError("invalid board")
                    if path == prefix + "threads":
                        data = thread_list(db, run, archive, query)
                    else:
                        i = int(parse_qs(query).get("id", [""])[0])
                        if not 0 < i < 2**63:
                            raise ValueError("invalid post")
                        with read_board(db, archive) as conn:
                            data = (
                                board_reactions.get(conn, i)
                                if path == prefix + "reactions"
                                else thread(conn, i)
                            )
                except ValueError as exc:
                    self.respond(
                        "application/json", json.dumps({"error": str(exc)}), 400
                    )
                    return
                except sqlite3.Error:
                    self.send_error(503, "Board unavailable")
                    return
                self.respond("application/json", json.dumps(data))
            elif path == prefix + "updates":
                try:
                    args = parse_qs(query, keep_blank_values=True)
                    after = int(args.get("after", ["0"])[0])
                    rev = (
                        int(args["reactions_after"][0])
                        if "reactions_after" in args
                        else None
                    )
                    if (
                        not 0 <= after < 2**63
                        or rev is not None
                        and not 0 <= rev < 2**63
                    ):
                        raise ValueError
                except ValueError:
                    self.send_error(400)
                    return
                try:
                    data = updates(
                        db, after, archive, name, run=run, reactions_after=rev
                    )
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
            action = self.path.removeprefix(prefix)
            if not self.path.startswith(prefix) or action not in (
                "post",
                "update",
                "review",
                "react",
            ):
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
                if store.database(run) != db:
                    raise ValueError("board path changed")
                with connect(run) as conn:
                    result = write_request(conn, run, action, data)
            except (TypeError, ValueError, RecursionError) as exc:
                self.respond("application/json", json.dumps({"error": str(exc)}), 400)
                return
            except (OSError, sqlite3.Error):
                self.send_error(503, "Board unavailable")
                return
            self.respond(
                "application/json",
                json.dumps(result),
                200 if action == "react" else 201,
            )

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        print(f"http://127.0.0.1:{server.server_port}{prefix}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def main(argv=None, *, discover=None):
    parser = argparse.ArgumentParser(
        prog="agent-board serve" if discover else None, description=__doc__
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
    path = discover() if discover else store.absolute(args.board)
    if path.is_dir():
        # The scratch link and other directory aliases must select and
        # validate exactly the same store as its canonical directory.
        if path.name in store.DIRS and path.is_symlink():
            parser.error("refusing a linked board directory")
        run = path.resolve(strict=True)
        if run.name in store.DIRS:
            run = store.project(run)
        elif store.named(run):
            store.campaign(run)
        db = store.database(run)
    else:
        db = path
        run = store.from_db(db) if db.parent.name in store.DIRS else db.parent
    if db.is_symlink():
        parser.error("refusing a linked board database")
    if not db.is_file() and (db.name != store.LEGACY or not metadata(run).is_file()):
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
        or db != store.database(run)
        or not (
            (run / "board.py").is_file()
            or (db.parent.name in store.DIRS and metadata(run).is_file())
        )
    ):
        parser.error(
            "--write needs a live board and cannot be combined with --dump or --archive"
        )
    os.umask(0o077)
    try:
        name = board_name(db, run)
        if args.dump is None:
            serve(db, args.port, args.archive, name, args.write, run)
        else:
            # Read posts and reactions in one snapshot.
            page = document(
                updates(db, 0, args.archive, name, limit=-1, run=run, reactions_after=0)
            )
            if args.dump == "-":
                sys.stdout.buffer.write(page.encode())
            else:
                with Path(args.dump).expanduser().open("x", encoding="utf-8") as f:
                    f.write(page)
    except (OSError, sqlite3.Error) as e:
        parser.exit(1, f"{e}\n")


if __name__ == "__main__":
    main()
