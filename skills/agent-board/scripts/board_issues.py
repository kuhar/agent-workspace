"""Thread commands. Every state change is an immutable post."""

import argparse
import os
import sys
from graphlib import CycleError, TopologicalSorter
from itertools import islice
from pathlib import Path

from board_model import (
    SPECIAL,
    STATUSES,
    VERDICTS,
    blocked,
    commit,
    decode_state,
    edit_labels,
    initial,
    is_work,
    labels,
    revision,
    states,
    status_matches,
    type_name,
    validate,
    with_children,
)
from board_search import results, search

SCOPES = ("bug", *sorted(SPECIAL))
COMMANDS = ("issue", "br", *SCOPES)
LIST_STATUSES = (*STATUSES, "blocked", "ready")
DEFAULT_LIMIT = 100


def update_fields(**fields):
    """Build the same partial update as the CLI, omitting unset fields."""
    defaults = {
        "issue_type": None,
        "head": None,
        "priority": None,
        "status": None,
        "reason": None,
        "add_label": (),
        "remove_label": (),
        "notes": None,
        "append_notes": None,
        "needs": None,
    }
    return argparse.Namespace(
        action="update", scope=None, operation="add", **(defaults | fields)
    )


def creation_options(cmd):
    cmd.add_argument("-l", "--labels", "--label", action="append", default=[])
    cmd.add_argument("--base", help="PR base commit ID (fixed at creation)")
    cmd.add_argument("--head", help="PR head commit ID")
    cmd.add_argument("--fixes", type=issue_id, help="link this PR to a work item")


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
    listing = commands.add_parser(
        "threads",
        parents=[common],
        help="list current threads of any type, latest activity first",
    )
    listing.add_argument("-t", "--type", action="append", help="any of these types")
    listing.add_argument("-l", "--label", action="append", help="require every label")
    listing.add_argument("-s", "--status", help=", ".join(LIST_STATUSES))
    listing.add_argument(
        "-a", "--all", action="store_true", help="include closed threads"
    )
    listing.add_argument(
        "--limit", type=int, default=DEFAULT_LIMIT, help="1-500 threads (default 100)"
    )
    listing.add_argument(
        "--offset", type=int, default=0, help="next_offset from the previous page"
    )
    listing.add_argument(
        "--through", type=int, help="post ID returned on the first page"
    )
    parser = commands.add_parser(
        "issue",
        aliases=["br", *SCOPES],
        parents=[common],
        help="shared tracker commands; a type name selects that type",
    )
    actions = parser.add_subparsers(dest="action", required=True)
    export = actions.add_parser(
        "export",
        parents=[common],
        help="write one JSON line per issue with its current state and history",
    )
    export.add_argument("-t", "--type", dest="issue_type", type=type_name)
    review = actions.add_parser("review", parents=[common], help="review a local PR")
    review.add_argument("id", type=issue_id)
    review.add_argument("--head", required=True, help="exact commit reviewed")
    review.add_argument("--verdict", required=True, choices=VERDICTS)
    review.add_argument("-m", "--message", "--body", default="")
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
            creation_options(cmd)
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
            cmd.add_argument("-t", "--type", dest="issue_type", type=type_name)
            cmd.add_argument(
                "-s",
                "--status",
                type=lambda s: s.replace("-", "_"),
                choices=LIST_STATUSES if name in ("list", "search") else STATUSES,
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
            cmd.add_argument("--head", help="new head commit of an open PR")
            cmd.add_argument("--blocked-by", dest="needs", type=issue_id)
            cmd.set_defaults(operation="add")
            note = cmd.add_mutually_exclusive_group()
            note.add_argument("-r", "--reason", help="explain a status change")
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
    a.scope = a.cmd if a.cmd in SCOPES else None
    if a.scope:
        if a.action == "review" and a.scope != "pr":
            raise ValueError("use pr review")
        if a.action == "import" or a.action == "ready" and a.scope in SPECIAL:
            raise ValueError(f"use issue {a.action}")
        if a.action in ("list", "ready", "search", "export", "create"):
            if a.issue_type and a.issue_type != a.scope:
                raise ValueError(
                    f"{a.scope} {a.action} conflicts with --type {a.issue_type}"
                )
            a.issue_type = a.scope
    if a.action == "search":
        a.text = " ".join(a.text)
    if a.action == "dep" and a.needs is None:
        a.needs = a.needs_flag
    if a.action in ("close", "reopen"):
        a.reason = a.reason or a.explanation or ""
    a.cmd = "issue"


def current(db, through=2**63 - 1):
    columns = {r["name"] for r in db.execute("PRAGMA table_info(posts)")}
    field = "issue" if "issue" in columns else "NULL"
    rows = db.execute(
        f"""
        SELECT root, {field}, topic FROM posts WHERE id IN
          (SELECT max(id) FROM posts WHERE id<=? AND (root=id OR {field} IS NOT NULL) GROUP BY root)
        ORDER BY root""",
        (through,),
    )
    items = {}
    for i, raw, topic in rows:
        state = decode_state(raw) if raw else initial(topic)
        state.pop("note", None)
        items[i] = state
    return items


def require(issues, i, scope=None):
    if i not in issues:
        raise ValueError(f"unknown issue #{i}")
    state = issues[i]
    if scope is not None and scope != state["issue_type"]:
        raise ValueError(f"#{i} has type {state['issue_type']}, expected {scope}")
    return state


def work_item(issues, i):
    if not is_work(require(issues, i)):
        raise ValueError(f"#{i} is not a work item")


def create(
    db,
    topic,
    *,
    issue_type=None,
    labels=(),
    priority=None,
    status="open",
    base=None,
    head=None,
    parent=None,
    fixes=None,
):
    state = initial(topic, issue_type, labels, status, priority)
    if state["issue_type"] == "pr":
        state["pr"] = revision(base, head)
    elif any(v is not None for v in (base, head, fixes)):
        raise ValueError("base, head and fixes require type pr")
    if parent is not None or fixes is not None:
        issues = current(db)
        refs = argparse.Namespace(parent=parent, fixes=fixes)
        resolve_ids(issues, refs)
        if parent is not None:
            work_item(issues, refs.parent)
            state["parent"] = refs.parent
        if fixes is not None:
            work_item(issues, refs.fixes)
            state["pr"]["fixes"] = refs.fixes
    validate(state)
    return state


def review(db, a):
    issues = current(db)
    resolve_ids(issues, a)
    state = require(issues, a.id, "pr")
    if state["status"] != "open":
        raise ValueError("reopen the PR before reviewing it")
    pr = state["pr"]
    if commit(a.head) != pr["head"]:
        raise ValueError(f"head changed, current head is {pr['head']}")
    if a.verdict not in VERDICTS:
        raise ValueError("unknown review verdict")
    return {"base": pr["base"], "head": pr["head"], "verdict": a.verdict}


def resolve_ids(issues, a):
    for key in ("id", "parent", "needs", "fixes"):
        name = getattr(a, key, None)
        if isinstance(name, str):
            i = next((n for n, s in issues.items() if s.get("source_id") == name), None)
            if i is None:
                raise ValueError(f"unknown issue {name}")
            setattr(a, key, i)


def summary(issues, root):
    i = root["id"]
    return {
        "id": i,
        "title": root["topic"],
        "created_by": root["author"],
        **issues[i],
        "blocked_by": blocked(issues[i], issues),
    }


def detail(issues, thread):
    root = thread[0]
    original = root.get("imported", {})
    notes = [original["notes"]] if original.get("notes") else []
    for p in thread:
        action = p.get("issue", {}).get("note")
        if action == "set":
            notes.clear()
        if action:
            notes.append(p["body"])
    return {
        **summary(issues, root),
        "description": thread[0]["body"][: original.get("description_length")],
        "posts": thread,
        "notes": "\n".join(notes),
    }


def matching(issues, status, include_closed, tags):
    required = {s.lower() for s in labels(tags)}
    for i, state in issues.items():
        if status:
            if not status_matches(state, issues, status):
                continue
        elif not include_closed and state["status"] == "closed":
            continue
        if required and not required.issubset(s.lower() for s in state["labels"]):
            continue
        yield i


def thread_page(
    db,
    *,
    types=(),
    tags=(),
    status=None,
    include_closed=False,
    limit=DEFAULT_LIMIT,
    offset=0,
    through=None,
):
    """List current state at a feed cursor. No post bodies or history are loaded."""
    types = {type_name(t) for t in types}
    if status is not None:
        status = status.replace("-", "_")
        if status not in LIST_STATUSES:
            raise ValueError("unknown status")
    if not 1 <= limit <= 500 or not 0 <= offset < 2**63:
        raise ValueError("expected limit 1-500 and a nonnegative offset")
    if offset and through is None:
        raise ValueError("use through from the first page with a nonzero offset")
    # A prepared, empty board may not have a database yet. All later reads
    # are bounded by the same ID, including blockers and parent relationships.
    last = (
        db.execute("SELECT coalesce(max(id),0) FROM posts").fetchone()[0] if db else 0
    )
    if through is None:
        through = last
    if not 0 <= through <= last:
        raise ValueError("through is outside the board history")
    rows, total = [], 0
    if through:
        issues = with_children(current(db, through))
        allowed = {
            i
            for i in matching(issues, status, include_closed, tags)
            if not types or issues[i]["issue_type"] in types
        }
        total = len(allowed)
        if offset < total:
            activity = db.execute(
                """
                SELECT p.id, p.author, p.topic, t.last_id
                FROM (SELECT root,max(id) AS last_id FROM posts WHERE id<=? GROUP BY root) AS t
                JOIN posts AS p ON p.id=t.root ORDER BY t.last_id DESC""",
                (through,),
            )
            matches = (r for r in activity if r["id"] in allowed)
            rows = [
                {**summary(issues, r), "last_id": r["last_id"]}
                for r in islice(matches, offset, offset + limit)
            ]
    end = offset + limit
    return {
        "threads": rows,
        "total": total,
        "through": through,
        "limit": limit,
        "offset": offset,
        "next_offset": end if end < total else None,
        "has_more": end < total,
    }


def inspect(posts, a, issues=None):
    if issues is None:
        issues = states(posts)
    resolve_ids(issues, a)
    roots = {p["id"]: p for p in posts if p["id"] in issues}

    def selected(state):
        return state["issue_type"] == a.issue_type if a.issue_type else is_work(state)

    if a.action == "export":
        threads = {i: [] for i in roots if selected(issues[i])}
        for p in posts:
            if p["root"] in threads:
                threads[p["root"]].append(p)
        return (detail(issues, thread) for thread in threads.values())

    if hasattr(a, "id"):
        issue = require(issues, a.id, a.scope)
        thread = [p for p in posts if p["root"] == a.id]
        if a.action == "dep":
            return [summary(issues, roots[i]) for i in issue["needs"]]
        if a.action == "comments":
            return [p for p in thread[1:] if "issue" not in p]
        raise ValueError("unknown read action")

    if a.limit < 0 or a.offset < 0:
        raise ValueError("negative limit or offset")
    query = getattr(a, "text", "")
    allowed = set()
    for i in matching(issues, a.status, a.action != "list" or a.all, a.label):
        issue = issues[i]
        if a.action == "ready" and not status_matches(issue, issues, "ready"):
            continue
        if a.priority is not None and a.priority != issue["priority"]:
            continue
        if not selected(issue):
            continue
        if a.parent is not None and a.parent != issue.get("parent"):
            continue
        if (
            a.title_contains
            and a.title_contains.lower() not in roots[i]["topic"].lower()
        ):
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
        {**summary(issues, roots[i]), "match_id": match}
        if match is not None
        else summary(issues, roots[i])
        for i, match in data["issues"]
    ]
    data.update(
        limit=a.limit, offset=a.offset, has_more=data["next_offset"] is not None
    )
    return data


def writing(a):
    return (
        a.action in ("create", "update", "close", "reopen", "review")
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
    work_item(issues, a.needs)
    needs = set(state["needs"])
    if a.operation == "add":
        needs.add(a.needs)
    else:
        needs.discard(a.needs)
    state["needs"] = sorted(needs)
    if a.operation == "add":
        check_dependencies({**issues, a.id: state})


def reference(db, i, text):
    if not db.execute("SELECT 1 FROM posts WHERE id=?", (i,)).fetchone():
        raise ValueError(f"unknown reference #{i}")
    return (text + "\n" if text else "") + f"See #{i}"


def change(db, a):
    """Called under the same writer lock as the resulting post."""
    if getattr(a, "ref", None) is not None:
        attr = "description" if a.action == "create" else "reason"
        setattr(a, attr, reference(db, a.ref, getattr(a, attr)))
    if a.action == "create":
        title = a.title or a.title_flag or ""
        state = create(
            db,
            title,
            issue_type=a.issue_type or "task",
            status=a.status or "open",
            priority=a.priority,
            labels=a.labels,
            parent=a.parent,
            base=a.base,
            head=a.head,
            fixes=a.fixes,
        )
        return (
            title,
            None,
            a.description
            or ("Issue created." if is_work(state) else "Thread created."),
            state,
        )

    issues = current(db)
    resolve_ids(issues, a)
    state = dict(require(issues, a.id, a.scope))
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
        body = "Updated."
        if a.issue_type is not None and a.issue_type != state["issue_type"]:
            if not is_work(state) or a.issue_type in SPECIAL:
                raise ValueError("start a separate thread with --ref instead")
            state["issue_type"] = a.issue_type
            body = f"Changed type to {state['issue_type']}."
        if a.head is not None:
            if state["issue_type"] != "pr" or state["status"] != "open":
                raise ValueError("only an open PR can change head")
            pr = state["pr"]
            state["pr"] = {**pr, **revision(pr["base"], a.head)}
            body = "Updated head."
        for key in ("status", "priority"):
            if getattr(a, key) is not None:
                state[key] = getattr(a, key)
        if a.add_label or a.remove_label:
            state["labels"] = edit_labels(state["labels"], a.add_label, a.remove_label)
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
        if a.action == "reopen" and state["status"] != "closed":
            raise ValueError("only closed threads can be reopened")
        state["status"] = "closed" if a.action == "close" else "open"
        body = "Updated."
    reason = getattr(a, "reason", None)
    transition = previous["status"] != state["status"]
    if reason and not transition:
        raise ValueError("a reason requires a status change")
    if transition:
        if state["status"] == "closed":
            state["close_reason"] = reason or ""
            if body == "Updated." and "note" not in state:
                body = "Closed."
        elif previous["status"] == "closed":
            state.pop("close_reason", None)
            if body == "Updated." and "note" not in state:
                body = "Reopened."
        body = reason or body
    validate(state, retained_status=previous["status"])
    closing = state["status"] == "closed" and transition
    if closing and blocked(state, issues, direct=True):
        raise ValueError("cannot close an issue with unresolved blockers")
    if state["status"] == "closed" and any(
        issues[i]["status"] != "closed"
        for i in set(state["needs"]) - set(previous["needs"])
    ):
        raise ValueError("cannot add an open blocker to a closed issue")
    if (
        closing
        and state.get("source_id")
        and any(
            s.get("parent") == a.id and s["status"] != "closed" for s in issues.values()
        )
    ):
        raise ValueError("close unfinished children before closing a Beads parent")
    if state == previous:
        raise ValueError("no change to issue")
    return None, a.id, body, state
