"""A br-style subset. Every change is a post in the issue's thread."""

import argparse
import json
import os
import sys
from pathlib import Path

from board_search import blocked, fields, results, search

STATUSES = ("open", "in_progress", "closed")


def issue_id(text):
    return int(text.removeprefix("#"))


def priority(text):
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
        "issue", aliases=["br"], parents=[common], help="create or track a shared issue"
    )
    actions = parser.add_subparsers(dest="action", required=True)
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
        cmd = actions.add_parser(name, parents=[common])
        if name == "create":
            title = cmd.add_mutually_exclusive_group(required=True)
            title.add_argument("title", nargs="?")
            title.add_argument("--title", dest="title_flag")
            desc = cmd.add_mutually_exclusive_group()
            desc.add_argument("-d", "--description", "--body", default="")
            desc.add_argument("--description-file", help="path or - for stdin")
            cmd.add_argument("-l", "--labels", action="append", default=[])
            cmd.add_argument("--parent", type=issue_id)
            cmd.add_argument(
                "--silent", action="store_true", help="print the issue ID alone"
            )
        if name in ("create", "update", "list", "ready", "search"):
            cmd.add_argument("-p", "--priority", type=priority)
            cmd.add_argument("-t", "--type", dest="issue_type")
            cmd.add_argument(
                "-s",
                "--status",
                choices=STATUSES
                + (("blocked", "ready") if name in ("list", "search") else ()),
            )
        if name in ("update", "close", "reopen", "show"):
            cmd.add_argument("id", type=issue_id)
        if name == "update":
            note = cmd.add_mutually_exclusive_group()
            note.add_argument("--notes")
            note.add_argument("--append-notes", action="append")
            cmd.add_argument("--add-label", action="append", default=[])
            cmd.add_argument("--remove-label", action="append", default=[])
        if name in ("close", "reopen"):
            cmd.add_argument("-r", "--reason", default="")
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
                cmd.add_argument("text")
        if name == "comments":
            cmd.add_argument("operation", choices=("add", "list"))
            cmd.add_argument("id", type=issue_id)
            cmd.add_argument("text", nargs="?")
            cmd.add_argument("-m", "--message", "--content")
        if name == "dep":
            cmd.add_argument("operation", choices=("add", "remove", "rm", "list"))
            cmd.add_argument("id", type=issue_id)
            cmd.add_argument("needs", nargs="?", type=issue_id)
            cmd.add_argument("-t", "--type", choices=["blocks"])


def states(posts):
    return {p["root"]: p["issue"] for p in posts if "issue" in p}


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


def inspect(posts, a):
    issues = states(posts)
    roots = {p["id"]: p for p in posts if p["id"] in issues}

    def summary(i):
        return {
            "id": i,
            "title": roots[i]["topic"],
            "created_by": roots[i]["author"],
            **issues[i],
            "blocked_by": blocked(issues[i], issues),
        }

    if hasattr(a, "id"):
        issue = require(issues, a.id)
        thread = [p for p in posts if p["root"] == a.id]
        if a.action == "dep":
            return [summary(i) for i in issue["needs"]]
        if a.action == "comments":
            return [p for p in thread if "issue" not in p]
        notes = []
        for p in thread:
            action = p.get("issue", {}).get("note")
            if action == "set":
                notes.clear()
            if action:
                notes.append(p["body"])
        children = [i for i, s in issues.items() if s.get("parent") == a.id]
        return [
            {
                **summary(a.id),
                "description": thread[0]["body"],
                "posts": thread,
                "children": children,
                "notes": "\n".join(notes),
            }
        ]

    if a.limit < 0 or a.offset < 0:
        raise ValueError("negative limit or offset")
    query = getattr(a, "text", "")
    allowed = set()
    requested_labels = labels(a.label)
    for i, issue in issues.items():
        attrs = fields(roots[i], issue, issues)
        if a.action == "ready" and "ready" not in attrs["status"]:
            continue
        if (
            a.action == "list"
            and not (a.status or a.all)
            and issue["status"] == "closed"
        ):
            continue
        if a.status and a.status not in attrs["status"]:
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
                hits.append((score, {**summary(i), "match_id": p["id"]}, fixes))
                seen.add(i)
    else:
        for i in sorted(allowed, key=lambda i: (issues[i]["priority"], -i)):
            hits.append((None, summary(i), {}))
    data = results(hits, "issues", a)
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


def dependency(issues, a, state):
    require(issues, a.needs)
    needs = set(state["needs"])
    if a.operation == "add":
        stack, visited = [a.needs], set()
        while stack:
            i = stack.pop()
            if i == a.id:
                raise ValueError("cyclic dependency")
            if i not in visited:
                visited.add(i)
                stack.extend(issues[i]["needs"])
        needs.add(a.needs)
    else:
        needs.discard(a.needs)
    state["needs"] = sorted(needs)


def change(db, a):
    """Called under the same writer lock as the resulting post."""
    if a.action == "create":
        state = {
            "status": a.status or "open",
            "priority": 2 if a.priority is None else a.priority,
            "issue_type": (a.issue_type or "task").lower(),
            "needs": [],
            "labels": sorted(labels(a.labels)),
        }
        if a.parent is not None:
            require(current(db), a.parent)
            state["parent"] = a.parent
        return (
            a.title or a.title_flag or "",
            None,
            a.description or "Issue created.",
            state,
        )

    issues = current(db)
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
    elif blocked(state, issues):
        raise ValueError("cannot close an issue with unresolved blockers")
    if state == previous:
        raise ValueError("no change to issue")
    return None, a.id, body, state
