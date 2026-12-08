"""A thread has one current type. Replies and state changes share its root."""

import json
import re

VIEWS = {
    "discussions": "discussion",
    "chats": "chat",
    "submissions": "submission",
    "prs": "pr",
}
SPECIAL = frozenset(VIEWS.values())
STATUSES = ("open", "in_progress", "deferred", "closed")
VERDICTS = ("approve", "request-changes", "comment")


def type_name(value):
    value = value.strip().lower()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", value):
        raise ValueError("invalid thread type")
    return value


def is_work(state):
    return state["issue_type"] not in SPECIAL


def in_view(state, view):
    if view == "issues":
        return is_work(state)
    return view in ("threads", "feed") or VIEWS.get(view) == state["issue_type"]


def commit(value):
    if not value or not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", value):
        raise ValueError("expected a full Git commit ID (40 or 64 hex digits)")
    if not value.strip("0"):
        raise ValueError("null commit ID")
    return value.lower()


def revision(base, head):
    base, head = commit(base), commit(head)
    if base == head or len(base) != len(head):
        raise ValueError("base and head must be distinct commit IDs of the same length")
    return {"base": base, "head": head}


def labels(values):
    return [s.strip() for v in values for s in v.split(",") if s.strip()]


def edit_labels(current, add=(), remove=()):
    names = {name.lower(): name for name in current}
    for name in labels(remove):
        names.pop(name.lower(), None)
    for name in labels(add):
        names.setdefault(name.lower(), name)
    return sorted(names.values())


def work_type(kind):
    # Older boards and Beads allow custom work types with these names.
    kind = kind.strip().lower()
    return "work-" + kind if kind in SPECIAL else kind


def decode_state(raw):
    state = json.loads(raw)
    if state["priority"] is not None:
        state["issue_type"] = work_type(state["issue_type"])
    if state["status"] == "closed":
        state.setdefault("close_reason", "")
    return state


def validate(state, *, retained_status=None):
    if state["status"] not in STATUSES and state["status"] != retained_status:
        raise ValueError("unknown status")
    if (state["issue_type"] == "pr") != ("pr" in state):
        raise ValueError("only PRs have a base and head")
    if is_work(state):
        if type(state["priority"]) is not int or not 0 <= state["priority"] <= 4:
            raise ValueError("priority must be 0-4")
    else:
        if state["status"] not in ("open", "closed"):
            raise ValueError("only work items can be in progress or deferred")
        if state["priority"] is not None or state.get("parent") or state["needs"]:
            raise ValueError("priority, parents and dependencies require a work item")


def initial(topic, issue_type=None, tags=(), status="open", priority=None):
    # Also interprets old roots without metadata and the original submission shortcut.
    kind = (
        type_name(issue_type)
        if issue_type is not None
        else ("submission" if topic == "submission" else "discussion")
    )
    if kind not in SPECIAL and priority is None:
        priority = 2
    return {
        "issue_type": kind,
        "status": status,
        "priority": priority,
        "labels": edit_labels([], tags),
        "needs": [],
        **({"close_reason": ""} if status == "closed" else {}),
    }


def states(posts):
    # Last event wins. Imported children can precede their parent.
    items = {}
    for p in posts:
        if "issue" in p:
            items[p["root"]] = p["issue"]
        elif p["root"] == p["id"]:
            items[p["root"]] = initial(p["topic"])
    return with_children(items)


def with_children(items):
    items = {i: dict(state, children=[]) for i, state in items.items()}
    for i, state in items.items():
        state.pop("note", None)
        if state.get("parent") in items:
            items[state["parent"]]["children"].append(i)
    return items


def blocked(issue, issues, *, direct=False):
    # Beads children inherit readiness constraints. Only direct blockers guard closure.
    needs = set(issue["needs"])
    if not direct and issue.get("source_id") and issue["issue_type"] == "epic":
        needs.update(issue["children"])
    parent = issue
    while not direct and parent.get("parent") in issues:
        parent = issues[parent["parent"]]
        if parent.get("source_id"):
            needs.update(i for i in parent["needs"] if issues.get(i) is not issue)
    return sorted(i for i in needs if issues.get(i, {}).get("status") != "closed")


def status_matches(issue, issues, value):
    if value == issue["status"]:
        return True
    if (
        value not in ("ready", "blocked")
        or not is_work(issue)
        or issue["status"] not in ("open", "in_progress")
    ):
        return False
    if blocked(issue, issues):
        return value == "blocked"
    return value == "ready" and (
        not issue.get("source_id") or issue["status"] == "open"
    )
