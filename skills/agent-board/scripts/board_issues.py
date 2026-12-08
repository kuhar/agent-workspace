"""A br-style subset. Every change is a post in the issue's thread."""

import argparse
import json
import os
import sys
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from board_search import blocked, results, search, status_matches

STATUSES = ("open", "in_progress", "deferred", "closed")


def issue_id(text):
    key = text.removeprefix("#")
    return int(key) if key.isdecimal() else key


def priority(text):
    names = ("critical", "high", "medium", "low", "backlog")
    if text.lower() in names:
        return names.index(text.lower())
    number = int(text.lower().removeprefix("p"))
    if not 0 <= number <= 4:
        raise ValueError("priority must be 0-4")
    return number


def arguments(commands):
    # --actor and --json work on either side of the subcommand, as in br.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--actor", "--as", dest="author", default=argparse.SUPPRESS)
    common.add_argument(
        "--json", action="store_true", help="compact JSON (the default)"
    )
    parser = commands.add_parser(
        "issue",
        aliases=["br", "bug"],
        parents=[common],
        help="track shared issues (bug defaults to -t bug)",
    )
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser(
        "export",
        help="write one JSON line per issue with its current state and history",
    )
    load = actions.add_parser(
        "import",
        aliases=["import-beads"],
        parents=[common],
        help="copy a Beads SQLite snapshot",
    )
    load.add_argument("--beads", "--from-beads", action="store_true")
    load.add_argument("--from", choices=["beads"])
    load.add_argument(
        "path", help="beads.db, .beads directory or workspace containing it"
    )
    comment = actions.add_parser(
        "comment", parents=[common], help="alias for comments add"
    )
    comment.add_argument("id", type=issue_id)
    comment.add_argument("text")
    comment.set_defaults(operation="add", message=None)
    block = actions.add_parser("block", parents=[common], help="alias for dep add")
    block.add_argument("id", type=issue_id)
    block.add_argument("--by", required=True, dest="needs", type=issue_id)
    block.set_defaults(operation="add")
    for name in (
        "create",
        "update",
        "close",
        "reopen",
        "comments",
        "dep",
        "show",
        "list",
        "ready",
        "search",
    ):
        aliases = {"create": ["new"], "close": ["resolve"]}.get(name, [])
        cmd = actions.add_parser(name, parents=[common], aliases=aliases)
        if name == "create":
            cmd.add_argument("--from", dest="author", default=argparse.SUPPRESS)
            title = cmd.add_mutually_exclusive_group(required=True)
            title.add_argument("title", nargs="?")
            title.add_argument("--title", dest="title_flag")
            desc = cmd.add_mutually_exclusive_group()
            desc.add_argument("-d", "--description", "--body", default="")
            desc.add_argument("--description-file", help="path or - for stdin")
            cmd.add_argument("-l", "--labels", "--label", action="append", default=[])
            cmd.add_argument("--parent", type=issue_id)
            cmd.add_argument(
                "--silent", action="store_true", help="print the issue ID alone"
            )
        if name in ("create", "update", "list", "ready", "search"):
            cmd.add_argument(
                "-p",
                "--priority",
                type=priority,
                help="0–4, P0–P4 or critical/high/medium/low/backlog",
            )
            cmd.add_argument("-t", "--type", dest="issue_type")
            cmd.add_argument(
                "-s",
                "--status",
                type=lambda s: s.replace("-", "_"),
                choices=STATUSES
                + (("blocked", "ready") if name in ("list", "search") else ()),
            )
        if name in ("update", "close", "reopen", "show"):
            cmd.add_argument("id", type=issue_id)
        if name == "show":
            cmd.add_argument(
                "--history",
                action="store_true",
                help="include post history (the default)",
            )
        if name == "update":
            cmd.add_argument("--blocked-by", dest="needs", type=issue_id)
            cmd.set_defaults(operation="add")
            note = cmd.add_mutually_exclusive_group()
            note.add_argument("--notes")
            note.add_argument("--append-notes", action="append")
            cmd.add_argument("--add-label", action="append", default=[])
            cmd.add_argument("--remove-label", action="append", default=[])
        if name in ("create", "close", "reopen"):
            cmd.add_argument("--ref", "--message", type=int, help="cite a board post")
        if name in ("close", "reopen"):
            reason = cmd.add_mutually_exclusive_group()
            reason.add_argument("-r", "--reason", "--note", default="")
            reason.add_argument("explanation", nargs="?")
        if name in ("list", "ready", "search"):
            cmd.add_argument(
                "-a", "--all", action="store_true", help="include closed issues"
            )
            cmd.add_argument("-l", "--label", action="append", default=[])
            cmd.add_argument("--parent", type=issue_id)
            cmd.add_argument("--title-contains")
            cmd.add_argument("--limit", type=int, default=100, help="0 means all")
            cmd.add_argument("--offset", type=int, default=0)
            if name == "search":
                cmd.add_argument("text", nargs="+")
        if name == "comments":
            cmd.add_argument("operation", choices=("add", "list"))
            cmd.add_argument("id", type=issue_id)
            cmd.add_argument("text", nargs="?")
            cmd.add_argument("-m", "--message", "--content")
        if name == "dep":
            cmd.add_argument("operation", choices=("add", "remove", "rm", "list"))
            cmd.add_argument("id", type=issue_id)
            need = cmd.add_mutually_exclusive_group()
            need.add_argument("needs", nargs="?", type=issue_id)
            need.add_argument("--blocked-by", dest="needs_flag", type=issue_id)
            cmd.add_argument("-t", "--type", choices=["blocks"])


def normalize(a):
    a.action = {
        "new": "create",
        "resolve": "close",
        "comment": "comments",
        "block": "dep",
        "import-beads": "import",
    }.get(a.action, a.action)
    if a.cmd == "bug" and a.action == "create" and a.issue_type is None:
        a.issue_type = "bug"
    if a.action == "search":
        a.text = " ".join(a.text)
    if a.action == "dep" and a.needs is None:
        a.needs = a.needs_flag
    if a.action in ("close", "reopen"):
        a.reason = a.reason or a.explanation or ""
    a.cmd = "issue"


def states(posts):
    # Derive child lists once per snapshot. Keep immutable post history intact.
    issues = {p["root"]: dict(p["issue"], children=[]) for p in posts if "issue" in p}
    for i, state in issues.items():
        if state.get("parent") in issues:
            issues[state["parent"]]["children"].append(i)
    return issues


def current(db):
    if not any(r["name"] == "issue" for r in db.execute("PRAGMA table_info(posts)")):
        return {}
    return {
        r[0]: json.loads(r[1])
        for r in db.execute(
            "SELECT root, issue FROM posts WHERE issue IS NOT NULL ORDER BY id"
        )
    }


def labels(values):
    return {s.strip() for v in values for s in v.split(",") if s.strip()}


def require(issues, i):
    if i not in issues:
        raise ValueError(f"unknown issue #{i}")
    return issues[i]


def resolve_ids(issues, a):
    for key in ("id", "parent", "needs"):
        name = getattr(a, key, None)
        if isinstance(name, str):
            i = next((n for n, s in issues.items() if s.get("source_id") == name), None)
            if i is None:
                raise ValueError(f"unknown issue {name}")
            setattr(a, key, i)


def inspect(posts, a):
    issues = states(posts)
    resolve_ids(issues, a)
    roots = {p["id"]: p for p in posts if p["id"] in issues}

    def summary(i):
        return {
            "id": i,
            "title": roots[i]["topic"],
            "created_by": roots[i]["author"],
            **issues[i],
            "blocked_by": blocked(issues[i], issues),
        }

    def detail(i, thread):
        original = roots[i].get("imported", {})
        notes = [original["notes"]] if original.get("notes") else []
        for p in thread:
            action = p.get("issue", {}).get("note")
            if action == "set":
                notes.clear()
            if action:
                notes.append(p["body"])
        return {
            **summary(i),
            "description": thread[0]["body"][: original.get("description_length")],
            "posts": thread,
            "notes": "\n".join(notes),
        }

    if a.action == "export":
        threads = {i: [] for i in roots}
        for p in posts:
            if p["root"] in threads:
                threads[p["root"]].append(p)
        return (detail(i, threads[i]) for i in roots)

    if hasattr(a, "id"):
        issue = require(issues, a.id)
        thread = [p for p in posts if p["root"] == a.id]
        if a.action == "dep":
            return [summary(i) for i in issue["needs"]]
        if a.action == "comments":
            return [p for p in thread if "issue" not in p]
        return [detail(a.id, thread)]

    if a.limit < 0 or a.offset < 0:
        raise ValueError("negative limit or offset")
    query = getattr(a, "text", "")
    allowed = set()
    requested_labels = labels(a.label)
    for i, issue in issues.items():
        if a.action == "ready" and not status_matches(issue, issues, "ready"):
            continue
        if (
            a.action == "list"
            and not (a.status or a.all)
            and issue["status"] == "closed"
        ):
            continue
        if a.status and not status_matches(issue, issues, a.status):
            continue
        if a.priority is not None and a.priority != issue["priority"]:
            continue
        if a.issue_type and a.issue_type.lower() != issue["issue_type"]:
            continue
        if a.parent is not None and a.parent != issue.get("parent"):
            continue
        if (
            a.title_contains
            and a.title_contains.lower() not in roots[i]["topic"].lower()
        ):
            continue
        if not requested_labels.issubset(issue["labels"]):
            continue
        allowed.add(i)
    hits = []
    if query:
        seen = set()
        for score, p, fixes in search(posts, issues, query, allowed):
            i = p["root"]
            if i not in seen:
                hits.append((score, (i, p["id"]), fixes))
                seen.add(i)
    else:
        for i in sorted(allowed, key=lambda i: (issues[i]["priority"], -i)):
            hits.append((None, (i, None), {}))
    data = results(hits, "issues", a)
    data["issues"] = [
        {**summary(i), "match_id": match} if match is not None else summary(i)
        for i, match in data["issues"]
    ]
    data.update(
        limit=a.limit, offset=a.offset, has_more=data["next_offset"] is not None
    )
    return data["issues"] if a.action == "ready" else data


def writing(a):
    return (
        a.action in ("create", "update", "close", "reopen")
        or a.action in ("dep", "comments")
        and a.operation != "list"
    )


def prepare(a):
    # Never wait for input while holding the SQLite writer lock.
    a.author = getattr(a, "author", os.environ.get("BOARD_ACTOR"))
    if not a.author:
        raise ValueError("specify --actor NAME or set BOARD_ACTOR")
    if a.action == "create" and a.description_file:
        a.description = (
            sys.stdin.read()
            if a.description_file == "-"
            else Path(a.description_file).read_text()
        )


def check_dependencies(issues):
    """Check all closure constraints, including children of imported parents."""
    graph = TopologicalSorter()
    for key, state in issues.items():
        graph.add(key, *state["needs"])
        parent = state.get("parent")
        if parent in issues and issues[parent].get("source_id"):
            graph.add(parent, key)
    try:
        graph.prepare()
    except CycleError as error:
        raise ValueError(
            "cyclic dependency: " + " -> ".join(map(str, error.args[1]))
        ) from None


def dependency(issues, a, state):
    require(issues, a.needs)
    needs = set(state["needs"])
    if a.operation == "add":
        needs.add(a.needs)
    else:
        needs.discard(a.needs)
    state["needs"] = sorted(needs)
    if a.operation == "add":
        check_dependencies({**issues, a.id: state})


def change(db, a):
    """Called under the same writer lock as the resulting post."""
    if getattr(a, "ref", None) is not None:
        if not db.execute("SELECT 1 FROM posts WHERE id=?", (a.ref,)).fetchone():
            raise ValueError(f"unknown reference #{a.ref}")
        attr = "description" if a.action == "create" else "reason"
        text = getattr(a, attr)
        setattr(a, attr, (text + "\n" if text else "") + f"See #{a.ref}")
    if a.action == "create":
        state = {
            "status": a.status or "open",
            "priority": 2 if a.priority is None else a.priority,
            "issue_type": (a.issue_type or "task").lower(),
            "needs": [],
            "labels": sorted(labels(a.labels)),
        }
        if a.parent is not None:
            issues = current(db)
            resolve_ids(issues, a)
            require(issues, a.parent)
            state["parent"] = a.parent
        return (
            a.title or a.title_flag or "",
            None,
            a.description or "Issue created.",
            state,
        )

    issues = current(db)
    resolve_ids(issues, a)
    state = dict(require(issues, a.id))
    state.pop("note", None)
    previous = dict(state)
    if a.action == "comments":
        if bool(a.message) == bool(a.text):
            raise ValueError("supply one comment")
        return None, a.id, a.message or a.text, None
    if a.action == "dep":
        dependency(issues, a, state)
        body = (
            "Depends on" if a.operation == "add" else "Removed dependency on"
        ) + f" #{a.needs}"
    elif a.action == "update":
        for key in ("status", "priority"):
            if getattr(a, key) is not None:
                state[key] = getattr(a, key)
        if a.issue_type:
            state["issue_type"] = a.issue_type.lower()
        state["labels"] = sorted(
            (set(state["labels"]) | labels(a.add_label)) - labels(a.remove_label)
        )
        body = "Issue updated."
        if a.needs is not None:
            dependency(issues, a, state)
            body = f"Depends on #{a.needs}"
        if a.notes is not None:
            state["note"] = "set"
            body = a.notes
        elif a.append_notes:
            state["note"] = "append"
            body = "\n".join(a.append_notes)
    else:
        state["status"] = "closed" if a.action == "close" else "open"
        body = a.reason or (
            "Issue closed." if a.action == "close" else "Issue reopened."
        )
        if a.action == "close":
            state["close_reason"] = a.reason
    if state["status"] != "closed":
        state.pop("close_reason", None)
    elif blocked(state, issues, direct=True):
        raise ValueError("cannot close an issue with unresolved blockers")
    elif (
        state.get("source_id")
        and previous["status"] != "closed"
        and any(
            s.get("parent") == a.id and s["status"] != "closed" for s in issues.values()
        )
    ):
        raise ValueError("close unfinished children before closing a Beads parent")
    if state == previous:
        raise ValueError("no change to issue")
    return None, a.id, body, state
