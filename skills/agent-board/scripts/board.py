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
import board_model
import board_reactions
import board_search
import board_store as store

HERE = Path(__file__).resolve().parent
NAME = r"[A-Za-z0-9_][A-Za-z0-9_-]*"
ADDRESS = re.compile(rf"^(@{NAME}(?:[ ,\t]+@{NAME})*)(?=[\s,:]|$)")
# The viewer uses this same expression. Consume literal text before looking
# for standalone addresses, so pasted examples cannot accidentally broadcast.
MENTIONS = re.compile(
    r"^(?: {4}| {0,3}[>\t])[^\n]*"
    r"|^[ \t]*(`{3,}|~{3,})[^`~\n]*\n[\s\S]*?(?:^[ \t]*\1[`~]*[ \t]*\r?$|(?![\s\S]))"
    # Inline code can wrap within a paragraph. Never consume the start of a
    # quote or fence. A stray backtick protects just the rest of its line.
    r"|(`+)(?!`)(?:(?:[^\n]|\n(?![ \t]*(?:\r?$|>|`{3}|~{3})))*?(?<!`)\2(?!`)|[^\n]*)"
    r"""|(?<!\w)(?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.|(?<=\w)'(?=\w))*')"""
    r"|“[^”\n]*”|‘(?:[^’\n]|(?<=\w)’(?=\w))*’"
    rf"|(?<![^\s,;:(!?*\[{{—–…])@{NAME}(?=$|[\s,:;!?)\]}}*—–…]|['’]s(?!\w)|\.(?!\w|-))",
    re.MULTILINE,
)


def mentions(body):
    if "@" in body:
        for m in MENTIONS.finditer(body):
            if m[0].startswith("@"):
                yield m[0][1:]


def window(run=HERE):
    try:
        return json.loads((run / "window.json").read_text())
    except FileNotFoundError:
        return {}


def roster(run=HERE):
    count = window(run).get("agents")
    if count is not None:
        return {"coordinator"} | {f"w{i:02}" for i in range(1, count + 1)}


def valid_inbox(name):
    return (
        bool(re.fullmatch(NAME, name))
        and len(name) <= 80
        and name not in {"here", "everyone", "all"}
    )


def pipe(name, run=HERE):
    if not valid_inbox(name):
        raise ValueError("invalid or reserved inbox name")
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
        name
        for p in run.glob(".ping-*")
        if valid_inbox(name := p.name[6:]) and signal(name, run, check=True)
    }


def participants(db, run):
    members = roster(run)
    if members is not None:
        return members
    # Workspace boards have no fixed roster. Exclude imported history
    # and the human, who is addressed explicitly.
    columns = {r["name"] for r in db.execute("PRAGMA table_info(posts)")}
    where = " WHERE imported IS NULL" if "imported" in columns else ""
    authors = {
        r[0]
        for r in db.execute("SELECT DISTINCT author FROM posts" + where)
        if valid_inbox(r[0])
    }
    return (authors | here(run)) - {"user"}


def recipients(db, run, author, body):
    addresses = set(mentions(body))
    if not addresses:
        return None
    if "all" in addresses:
        addresses.remove("all")
        addresses.add("everyone")
    members = roster(run)
    names = addresses - {"everyone", "here"}
    if members is not None and (unknown := names - members - {"user"}):
        raise ValueError("unknown recipient: " + ", ".join(sorted(unknown)))
    if "here" in addresses:
        names.update(here(run))
    if "everyone" in addresses:
        names.update(members if members is not None else participants(db, run))
    names.discard(author)
    for name in names:
        pipe(name)
    return sorted(names)


@contextmanager
def listener(name, run):
    path = pipe(name, run)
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


def page(db, rows, after):
    board_reactions.attach(db, rows)
    return {"posts": rows, "next_cursor": rows[-1]["id"] if rows else after}


def inbox(db, args, run):
    members = roster(run)
    pipe(args.author, run)
    if members is not None and args.author not in members | {"user"}:
        raise ValueError("unknown inbox")

    def read(after):
        if not any(
            r["name"] == "recipients" for r in db.execute("PRAGMA table_info(posts)")
        ):
            return page(db, [], args.after)
        # Names contain no JSON escapes. Match the entire quoted name.
        rows = db.execute(
            "SELECT * FROM posts WHERE id>? AND instr(recipients,?) ORDER BY id LIMIT ?",
            (after, json.dumps(args.author), args.limit),
        )
        return page(db, [read_post(row) for row in rows], args.after)

    if not args.wait:
        return read(args.after)
    until = time.monotonic() + args.wait
    # Arm before reading, so a racing post is either in the query or wakes us.
    with listener(args.author, run) as fd:
        after = args.after
        result = page(db, [], after)
        while True:
            # Sample the upper bound before reading. Skip old rows on later
            # checks without missing a commit racing the read.
            newest = db.execute("SELECT max(id) FROM posts").fetchone()[0] or 0
            if newest > after:
                result = read(after)
                after = newest
            state = window(run)
            left = (state.get("deadline") or math.inf) - time.time()
            if state.get("closed") or left <= 0:
                return {**read(args.after), "closed": True}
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


def read_post(row, *, searching=False):
    post = dict(row)
    state = post.pop("issue", None)
    if state:
        post["issue"] = board_model.decode_state(state)
    for field in ("progress", "recipients", "imported", "review"):
        raw = post.pop(field, None)
        if raw is not None:
            # Ranking only needs to know whether this came from an import.
            # Decode its notes and other metadata only for the returned page.
            post[field] = raw if searching and field == "imported" else json.loads(raw)
    return post


def tuple_line(text):
    """An explicit single-line tuple. Prose, quotations and logs are inert."""
    if not text.startswith("candidate=") or len(text.splitlines()) != 1:
        return None
    first, *rest = text.split()
    if not rest or first == "candidate=":
        return None
    fields = [first.removeprefix("candidate=")]
    for token in rest:
        match = re.fullmatch(
            r"([\w-]+)=([+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?)([A-Za-z]*)", token
        )
        if not match:
            return None
        name, number, unit = match.groups()
        if unit:
            name += "_" + ("bytes" if unit == "B" else unit)
        fields.append(f"{name}={number}")
    return progress(fields)


def report_fields(values):
    args = iter(values)
    for s in args:
        if s.startswith("--"):
            key, sep, number = s[2:].partition("=")
            if not sep:
                number = next(args, "")
            yield key.replace("-", "_") + "=" + number
        else:
            yield s


def worker(run):
    scratch = Path(window(run).get("scratch", run))
    if Path.cwd().is_relative_to(scratch):
        parts = Path.cwd().relative_to(scratch).parts
        if parts and parts[0].startswith("w") and parts[0] in (roster(run) or ()):
            return parts[0]


def arguments():
    parser = argparse.ArgumentParser(
        description="Private local board. Use --as NAME, your worker directory, or BOARD_ACTOR in that order.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples (body argument or stdin)
  post --title Plans 'Try tiles'
  read --after 7 --limit 10
  threads --all --limit 10
  reply 7 'See #12, @w01'
  react 7 👍
  reactions 7
  unreact 7 👍
  agents
  send --to w02 'See #12'   (visible to the whole board)
  post --to here 'Waiting agents only'   (--to everyone pings the roster)
  wait --after 7 --timeout 30
  post -t submission --title Tiles 'Evidence' --progress tiles ms=17 bytes=400
  chat create Build -d '@w01 @w02 Ready?'
  pr create Tiles --base BASE_SHA --head HEAD_SHA --fixes 7
  pr review 12 --head HEAD_SHA --verdict approve
  report tiles time_ms=17 size_bytes=400
  issue create 'Stale cache' -t bug -p 1 -d 'Repro in #7'
  issue update 12 --status in_progress
  issue close 12 --reason 'Verified in #17'""",
    )
    parser.add_argument("--as", "--agent", dest="author")
    parser.add_argument(
        "--db",
        type=Path,
        metavar="PATH",
        help="select a board file (env AGENT_BOARD_DB)",
    )
    commands = parser.add_subparsers(dest="cmd", required=True)
    init = commands.add_parser("init", help="create a private .agent-board outside Git")
    init.add_argument(
        "workspace",
        type=Path,
        nargs="?",
        help="durable project root outside Git (if omitted, reuse nearest or create outside checkout)",
    )
    init.add_argument("--name", help="board slug (default: workspace name)")
    commands.add_parser(
        "where", help="show the selected board directory and database path"
    )
    commands.add_parser(
        "serve", add_help=False, help="open the local viewer or --dump HTML"
    )
    identity = argparse.ArgumentParser(add_help=False)
    identity.add_argument("--as", "--from", dest="author", default=argparse.SUPPRESS)
    react = commands.add_parser("react", parents=[identity], help="react to a post")
    unreact = commands.add_parser(
        "unreact", parents=[identity], help="remove your reaction"
    )
    unreact.set_defaults(cmd="react", remove=True)
    for cmd in (react, unreact):
        cmd.add_argument("id", type=int)
        cmd.add_argument("emoji", help="emoji or name, e.g. 👍, +1 or :thumbsup:")
        cmd.formatter_class = argparse.RawDescriptionHelpFormatter
        cmd.epilog = "Accepted names (case-insensitive)\n" + "\n".join(
            f"  {emoji}  {names}"
            for emoji, (_, names) in board_reactions.CHOICES.items()
        )
    react.add_argument("--remove", action="store_true", help="remove your reaction")
    reactions = commands.add_parser("reactions", help="show who reacted to a post")
    reactions.add_argument("id", type=int)
    writer = argparse.ArgumentParser(add_help=False, parents=[identity])
    writer.add_argument(
        "--to",
        "--target",
        action="append",
        default=[],
        help="name, here or everyone (repeatable)",
    )
    writer.add_argument(
        "--progress",
        nargs="+",
        action="append",
        metavar="FIELD",
        help="attach CANDIDATE NAME=NUMBER [NAME=NUMBER ...] in display order",
    )
    for option in ("minimize", "maximize"):
        writer.add_argument(
            "--" + option,
            nargs="+",
            action="extend",
            default=[],
            metavar="NAME",
            help=f"declare which reported metrics to {option} (once per metric)",
        )
    post = commands.add_parser(
        "post",
        aliases=["send"],
        parents=[writer],
        help="start a topic or post a reply visible to everyone on this board",
    )
    where = post.add_mutually_exclusive_group()
    where.add_argument("--topic", "--title")
    where.add_argument("--reply-to", type=int)
    post.add_argument(
        "-t", "--type", dest="issue_type", help="thread type (default discussion)"
    )
    board_issues.creation_options(post)
    post.add_argument("--ref", type=int, help="cite an existing post")
    reply = commands.add_parser("reply", parents=[writer], help="reply to a post by ID")
    reply.add_argument("reply_to", type=int)
    reply.set_defaults(topic=None)
    notify = commands.add_parser(
        "notify",
        aliases=["alert"],
        parents=[identity],
        help="address listeners or the roster",
    )
    group = notify.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--listening",
        "--listeners",
        "--online",
        dest="to",
        action="store_const",
        const=["here"],
    )
    group.add_argument("--all", dest="to", action="store_const", const=["everyone"])
    broadcast = commands.add_parser(
        "broadcast", parents=[identity], help="notify the roster"
    )
    broadcast.set_defaults(to=["everyone"])
    for cmd in (notify, broadcast):
        cmd.set_defaults(
            topic=None, reply_to=None, minimize=[], maximize=[], progress=None
        )
    report = argparse.ArgumentParser(add_help=False, parents=[identity])
    report.add_argument(
        "--name", "--candidate", action="store_true", help="optional before candidate"
    )
    report.add_argument("candidate")
    report.add_argument(
        "fields", nargs=argparse.REMAINDER, help="NAME=NUMBER or --name NUMBER"
    )
    commands.add_parser(
        "report", parents=[report], help="chart a candidate and numeric metrics"
    )
    candidate = commands.add_parser("candidate", help="candidate report or add")
    candidate.add_subparsers(required=True).add_parser(
        "report", aliases=["add"], parents=[report]
    ).set_defaults(cmd="report")
    for cmd in (post, reply, notify, broadcast):
        message = cmd.add_mutually_exclusive_group()
        message.add_argument("body", nargs="?", help="message (default: stdin)")
        message.add_argument("--body", "--message", "--text", dest="body_flag")
    commands.add_parser(
        "agents", aliases=["peers"], help="list the roster addressed by @everyone"
    )
    commands.add_parser("here", help="list agents currently waiting for a ping")
    receive = commands.add_parser(
        "inbox",
        aliases=["wait", "receive", "recv"],
        help="read pings (wait, receive and recv wait up to 60 seconds)",
    )
    receive.add_argument("--as", "--to", dest="author", default=argparse.SUPPRESS)
    receive.add_argument(
        "--mentions", action="store_true", help="addressed messages (default)"
    )
    timeout = receive.add_mutually_exclusive_group()
    timeout.add_argument("--wait", "--timeout", type=int, metavar="SECONDS")
    timeout.add_argument("--timeout-ms", type=int, metavar="MILLISECONDS")
    lookup = commands.add_parser("search", help="search posts and issues")
    lookup.add_argument(
        "text",
        nargs="+",
        help='words, "phrases", -omit, from:, to:, topic:, id:, thread:, has:progress or has:ping',
    )
    lookup.add_argument("--offset", type=int, default=0)
    lookup.add_argument("--limit", type=int, default=100, help="0 means all")
    board_issues.arguments(commands)
    export = commands.add_parser(
        "export", help="write one JSON line per post to stdout, in ID order"
    )
    export.add_argument("--after", type=int, default=0)
    feed = commands.add_parser(
        "feed", aliases=["read"], help="read new posts after a cursor"
    )
    for cmd in (feed, receive):
        cmd.add_argument("--after", "--since", type=int, default=0)
        cmd.add_argument("--limit", type=int, default=100)
    thread = commands.add_parser("thread", help="show the discussion containing a post")
    thread.add_argument("id", type=board_issues.issue_id)
    for cmd in (thread, feed, lookup):
        cmd.add_argument(
            "--as", dest="author", default=argparse.SUPPRESS, help=argparse.SUPPRESS
        )
    # Accept the global database flag on either side of subcommands.
    opts = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    opts.add_argument("--db", type=Path)
    global_args, remaining = opts.parse_known_args()
    a, extra = parser.parse_known_args(remaining)
    a.db = global_args.db or a.db
    if extra and a.cmd != "serve":
        parser.error("unrecognized arguments: " + " ".join(extra))
    return a, extra, parser


def main():
    argv = sys.argv[1:]
    # Plain searches need no option parsing. Avoid constructing every parser
    # and its help text in a fresh process. Options always take the normal path.
    start = 1 if argv[:1] == ["search"] else 2 if argv[:2] == ["issue", "search"] else 0
    if start and argv[start:] and not any(t.startswith("-") for t in argv[start:]):
        a = argparse.Namespace(
            cmd=argv[0],
            action="search",
            text=" ".join(argv[start:]),
            limit=100,
            offset=0,
            label=(),
            status=None,
            priority=None,
            issue_type=None,
            parent=None,
            title_contains=None,
        )
        os.umask(0o077)
        try:
            run = store.run_path()
            with connect(run) as db:
                return handle(db, a, "", run)
        except (OSError, ValueError, sqlite3.Error, OverflowError) as exc:
            arguments()[2].error(str(exc))
    a, extra, parser = arguments()
    os.umask(0o077)
    try:
        if a.cmd == "init":
            return store.location(store.initialize(a.workspace, a.name, a.db))
        if a.cmd == "serve":
            import serve_board

            serve_board.main(extra, discover=lambda: store.run_path(a.db))
            return None
        run = store.run_path(a.db)
        a.author = a.author or worker(run) or os.environ.get("BOARD_ACTOR")
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if a.cmd in board_issues.COMMANDS:
        try:
            board_issues.normalize(a)
        except ValueError as exc:
            parser.error(str(exc))
    if a.cmd in ("inbox", "wait", "recv", "receive"):
        if a.timeout_ms is not None:
            a.wait = a.timeout_ms / 1000
        if a.wait is None:
            a.wait = 0 if a.cmd == "inbox" else 60
        a.cmd = "inbox"
    if a.cmd in ("send", "notify", "alert", "broadcast", "reply"):
        a.cmd = "post"
    a.cmd = {"read": "feed", "peers": "agents"}.get(a.cmd, a.cmd)
    if a.cmd in ("post", "inbox", "report", "react") and not a.author:
        parser.error("specify --as NAME or set BOARD_ACTOR")
    if a.cmd == "search":
        a.text = " ".join(a.text)
    if a.cmd in ("feed", "inbox") and (a.after < 0 or a.limit < 1):
        parser.error("invalid cursor or limit")
    if a.cmd == "export" and a.after < 0:
        parser.error("invalid cursor")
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
    body = ""
    if a.cmd == "post":
        body = a.body if a.body is not None else a.body_flag
        if body is None:
            body = sys.stdin.read().rstrip("\n")
        if a.to:
            if not body.strip() or any(not re.fullmatch(NAME, n) for n in a.to):
                parser.error("supply a valid --to NAME and message")
            # Keep quote and code-block openers at the beginning of a line.
            sep = ":\n" if "\n" in body or body.startswith((" ", "\t", ">")) else ": "
            body = " ".join("@" + n for n in a.to) + sep + body
        if a.topic is None and a.reply_to is None:
            header = ADDRESS.match(body)
            if header:
                text = body[header.end() :].lstrip(" ,:\t\r\n")
                a.topic = text.splitlines()[0][:80] if text else header[0]
            elif body.startswith("candidate="):
                a.topic = "progress"
            elif any(mentions(body)):
                a.topic = body.strip().splitlines()[0][:80]
            else:
                parser.error("supply --title or mention @NAME")
    try:
        if a.cmd == "where":
            return store.location(run)
        with connect(run) as db:
            if a.cmd == "export" or (a.cmd == "issue" and a.action == "export"):
                rows = history(db, getattr(a, "after", 0))
                if a.cmd == "issue":
                    posts = list(rows)
                    board_reactions.attach(db, posts)
                    rows = board_issues.inspect(posts, a)
                for row in rows:
                    dump(row)
                sys.stdout.flush()
                return None
            return handle(db, a, body, run)
    except BrokenPipeError:
        # The consumer (e.g. head) stopped early. Avoid another flush on exit.
        with open(os.devnull, "w") as null:
            os.dup2(null.fileno(), sys.stdout.fileno())
        return None
    except (ValueError, OSError, sqlite3.Error, OverflowError) as exc:
        parser.error(str(exc))


@contextmanager
def connect(run):
    db_path = store.database(run)
    if db_path.is_symlink():
        raise ValueError("refusing a linked board database")
    # Named boards and main.sqlite3 are created only by explicit setup.
    mode = "rwc" if db_path.name == store.LEGACY else "rw"
    uri = db_path.absolute().as_uri() + "?mode=" + mode
    with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        # Serialize the initial WAL transition. It can otherwise race despite
        # the busy timeout. No file lock is held for normal reads and writes.
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            lock = "board.json" if (run / "board.json").is_file() else "board.py"
            with (run / lock).open("rb") as init:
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


def history(db, after):
    # Posts are immutable. Freeze the last ID, then release each read before
    # yielding so a slow consumer doesn't prevent WAL checkpoints.
    through = db.execute("SELECT max(id) FROM posts").fetchone()[0] or 0
    while after < through:
        rows = db.execute(
            "SELECT * FROM posts WHERE id>? AND id<=? ORDER BY id LIMIT 256",
            (after, through),
        ).fetchall()
        yield from map(read_post, rows)
        after = rows[-1]["id"]


def post(
    db,
    run,
    author,
    body,
    topic=None,
    reply_to=None,
    progress=None,
    change=None,
    **fields,
):
    if not valid_inbox(author) and not window(run):
        raise ValueError("invalid or reserved inbox name. Use a name like sam-dev")
    state = review = None
    if fields and reply_to is not None:
        raise ValueError("replies inherit thread fields")
    if not change and (topic is None) == (reply_to is None):
        raise ValueError("supply a topic or reply ID")
    with db:
        if change:
            db.execute("BEGIN IMMEDIATE")
            if change.action == "review":
                review = board_issues.review(db, change)
                reply_to = change.id
                body = change.message or review["verdict"]
            else:
                topic, reply_to, body, state = board_issues.change(db, change)
        elif reply_to is None:
            if "ref" in fields:
                body = board_issues.reference(db, fields.pop("ref"), body)
            if fields.get("fixes") is not None or fields.get("parent") is not None:
                db.execute("BEGIN IMMEDIATE")
            state = board_issues.create(db, topic, **fields)
        if progress is None and (not change or change.action in ("create", "comments")):
            progress = tuple_line(body)
        root, topic = lookup(db, reply_to) if reply_to is not None else (None, topic)
        if not all(s.strip() for s in (author, topic, body)):
            raise ValueError("author, topic and body must be nonempty")
        # A generated report label is metadata, even if it contains an address.
        report_only = progress and body == "candidate=" + progress["candidate"]
        names = None if report_only else recipients(db, run, author, body)
        i = db.execute(
            "INSERT INTO posts(author,topic,body,root,reply_to) VALUES(?,?,?,?,?)",
            (author, topic, body, root, reply_to),
        ).lastrowid
        if root is None:
            db.execute("UPDATE posts SET root=id WHERE id=?", (i,))
        extra = {
            "progress": progress,
            "recipients": names,
            "issue": state,
            "review": review,
        }
        # The INSERT holds the writer lock across the legacy schema check.
        columns = {r["name"] for r in db.execute("PRAGMA table_info(posts)")}
        for key, value in extra.items():
            if value is None:
                continue
            if key not in columns:
                db.execute(f"ALTER TABLE posts ADD COLUMN {key} TEXT")
            db.execute(f"UPDATE posts SET {key}=? WHERE id=?", (json.dumps(value), i))
    result = {"id": i, "root": root or i}
    if state is not None:
        result["issue"] = state
    if review is not None:
        result["review"] = review
    if names is not None:
        # Wake readers only after the post and recipient snapshot are durable.
        result.update(recipients=names, notified=[])
        for name in names:
            try:
                if signal(name, run):
                    result["notified"].append(name)
            except (ValueError, OSError) as exc:
                print(f"{name} notification failed: {exc}", file=sys.stderr)
    if change and change.action == "create" and change.silent:
        return i
    return result


def search_rows(db, query):
    # Standalone author and local ID lookups need no other posts for
    # ranking, issue state or spelling correction. Imported IDs are nonnumeric.
    m = board_search.QUERY.match(query)
    if m and m.end() == len(query) and not m[1] and m[2] and (value := m[3] or m[4]):
        field = m[2].lower()
        if field in ("from", "author"):
            return db.execute(
                "SELECT * FROM posts WHERE author=? ORDER BY id", (value,)
            )
        if field == "id" and re.fullmatch(r"#?[1-9][0-9]{0,17}", value):
            return db.execute(
                "SELECT * FROM posts WHERE id=?", (value.removeprefix("#"),)
            )
    return db.execute("SELECT * FROM posts ORDER BY id")


def handle(db, a, body, run):
    if a.cmd == "react":
        if not valid_inbox(a.author):
            raise ValueError("invalid or reserved name")
        return board_reactions.set_reaction(db, a.author, a.id, a.emoji, a.remove)
    if a.cmd == "reactions":
        return board_reactions.get(db, a.id)
    if a.cmd == "report":
        data = progress([a.candidate, *report_fields(a.fields)])
        return post(
            db,
            run,
            a.author,
            "candidate=" + data["candidate"],
            topic="progress",
            progress=data,
        )
    if a.cmd == "post":
        fields = {
            k: v
            for k in ("issue_type", "base", "head", "fixes", "labels", "ref")
            if (v := getattr(a, k, None)) is not None and v != []
        }
        return post(db, run, a.author, body, a.topic, a.reply_to, a.progress, **fields)
    if a.cmd == "agents":
        return {"agents": sorted(participants(db, run))}
    if a.cmd == "here":
        return {"here": sorted(here(run))}
    if a.cmd == "inbox":
        return inbox(db, a, run)
    if a.cmd == "feed":
        rows = db.execute(
            "SELECT * FROM posts WHERE id>? ORDER BY id LIMIT ?", (a.after, a.limit)
        )
        return page(db, [read_post(r) for r in rows], a.after)
    if a.cmd == "thread":
        return thread(db, a.id)
    if a.cmd == "threads":
        return board_issues.thread_page(
            db,
            types=a.type or (),
            tags=a.label or (),
            status=a.status,
            include_closed=a.all,
            through=a.through,
            offset=a.offset,
            limit=a.limit,
        )
    if a.cmd in ("issue", "br") and a.action == "import":
        from board_import import import_db

        return import_db(db, run, a.path)
    if a.cmd in ("issue", "br") and board_issues.writing(a):
        board_issues.prepare(a)
        return post(db, run, a.author, None, change=a)
    if a.cmd == "issue" and a.action == "show":
        return thread(db, a.id, a.scope, root_only=True)
    if a.cmd == "issue" and a.action in ("list", "ready", "dep"):
        with db:
            db.execute("BEGIN")
            issues = board_model.with_children(board_issues.current(db))
            roots = db.execute(
                "SELECT id, root, author, topic FROM posts WHERE id=root"
            ).fetchall()
        return board_issues.inspect(roots, a, issues)
    searching = a.cmd == "search" or a.action == "search"
    posts = [
        read_post(r, searching=searching)
        for r in search_rows(db, a.text if a.cmd == "search" else "")
    ]
    if a.cmd == "search":
        hits = board_search.search(posts, board_issues.states(posts), a.text)
        data = board_search.results(hits, "posts", a)
        board_reactions.attach(db, data["posts"])
        for p in data["posts"]:
            if "imported" in p:
                p["imported"] = json.loads(p["imported"])
        return data
    data = board_issues.inspect(posts, a)
    if a.action == "search" and a.text:
        board_reactions.attach(db, data["issues"], match=True)
    elif a.action == "comments":
        board_reactions.attach(db, data)
    return data


def thread(db, i, scope=None, *, root_only=False):
    with db:
        db.execute("BEGIN")
        current = None
        if isinstance(i, str):
            current = board_issues.current(db)
            a = argparse.Namespace(id=i)
            board_issues.resolve_ids(current, a)
            i = a.id
        root, _ = lookup(db, i)
        if root_only and i != root:
            raise ValueError(f"use thread ID #{root} for tracker commands")
        rows = [
            read_post(r)
            for r in db.execute("SELECT * FROM posts WHERE root=? ORDER BY id", (root,))
        ]
        issues = board_model.states(rows)
        board_reactions.attach(db, rows)
        if board_model.is_work(board_issues.require(issues, root, scope)):
            issues = board_model.with_children(current or board_issues.current(db))
    return board_issues.detail(issues, rows)


def dump(record):
    print(json.dumps(record, separators=(",", ":"), ensure_ascii=False))


if __name__ == "__main__":
    data = main()
    if data is not None:
        dump(data)
