"""One-way import of a Beads SQLite snapshot. Never open the source for writing."""

import json
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from board_issues import check_dependencies
from board_model import edit_labels, validate, work_type


def stamp(raw):
    # br comments can use SQLite UTC timestamps without a zone.
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def version(path):
    try:
        st = path.stat()
        return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
    except FileNotFoundError:
        return None


def snapshot(source, run):
    source = Path(source).expanduser().resolve(strict=True)
    if source.is_dir():
        source = source / (
            "beads.db" if (source / "beads.db").is_file() else ".beads/beads.db"
        )
    source = source.resolve(strict=True)
    # A read-only SQLite connection can still create or change WAL sidecars.
    # Open only a stable private copy, including uncheckpointed commits.
    paths = [Path(str(source) + suffix) for suffix in ("", "-wal", "-journal")]
    before = list(map(version, paths))
    if before[-1] and before[-1][2]:
        raise ValueError("active rollback journal, import a finished Beads snapshot")
    with tempfile.TemporaryDirectory(dir=run) as tmp:
        for path, st in zip(paths[:2], before):
            if st:
                shutil.copyfile(path, Path(tmp) / path.name)
        if list(map(version, paths)) != before:
            raise ValueError(
                "source changed during snapshot, retry with a quiet database"
            )
        uri = (Path(tmp) / source.name).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as src:
            src.row_factory = sqlite3.Row
            src.execute("PRAGMA trusted_schema=OFF")
            tables = {
                r[0]
                for r in src.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "issues" not in tables:
                raise ValueError(
                    "expected a Beads SQLite database with an issues table"
                )
            return {
                t: [dict(row) for row in src.execute("SELECT * FROM " + t)]
                for t in ("issues", "labels", "comments", "dependencies")
                if t in tables
            }


def records(data):
    items = {}
    now = datetime.now(timezone.utc)
    for row in data["issues"]:
        if (
            row.get("ephemeral")
            or row.get("deleted_at")
            or row["status"] == "tombstone"
        ):
            continue
        key = row["id"]
        if not isinstance(key, str) or not key or key.isdecimal() or key in items:
            raise ValueError("expected unique nonnumeric Beads IDs")
        created = stamp(row["created_at"])
        updated = stamp(row.get("updated_at") or row["created_at"])
        state = {
            "source_id": key,
            "priority": int(row["priority"]),
            "issue_type": work_type(row["issue_type"]),
            "status": row["status"],
            "labels": [],
            "needs": [],
        }
        description = row.get("description") or ""
        extra = {"updated_at": updated}
        parts = [description] if description else []
        if row.get("defer_until"):
            until = stamp(row["defer_until"])
            if (
                state["status"] in ("open", "in_progress")
                and datetime.fromisoformat(until) > now
            ):
                state["status"] = "deferred"
            parts.append("Deferred until " + until)
        for k, title in (
            ("prerequisites", "Prerequisites"),
            ("design", "Design"),
            ("acceptance_criteria", "Acceptance criteria"),
            ("due_at", "Due"),
            ("agent_context", "Original agent context"),
            ("notes", "Notes"),
            ("close_reason", "Resolution"),
            ("external_ref", "External reference"),
        ):
            if row.get(k):
                parts.append(title + "\n" + row[k])
        if state["status"] == "closed":
            state["close_reason"] = row.get("close_reason") or ""
        # Preserve source statuses such as blocked without marking them ready.
        validate(state, retained_status=row["status"])
        for field in ("notes", "closed_at", "assignee"):
            if row.get(field):
                extra[field] = row[field]
        extra["description_length"] = len(description)
        items[key] = {
            "title": row["title"],
            "author": row.get("created_by") or "beads",
            "created": created,
            "updated": updated,
            "state": state,
            "extra": extra,
            "parts": parts,
            "comments": [],
        }
    for row in data.get("labels", []):
        if item := items.get(row["issue_id"]):
            item["state"]["labels"].append(row["label"])
    for row in data.get("comments", []):
        if item := items.get(row["issue_id"]):
            item["comments"].append(
                (
                    stamp(row["created_at"]),
                    row["id"],
                    row["author"] or "beads",
                    row["text"],
                )
            )
    # Keep unsupported or external relationships visible as text.
    unlinked = 0
    for row in data.get("dependencies", []):
        if not (item := items.get(row["issue_id"])):
            continue
        kind, dep = row["type"], row["depends_on_id"]
        state = item["state"]
        if kind in ("blocks", "waits-for", "conditional-blocks"):
            if dep not in items:
                raise ValueError(f"missing blocker {dep}")
            state["needs"].append(dep)
        elif dep in items and kind == "parent-child" and "parent" not in state:
            state["parent"] = dep
        else:
            item["parts"].append(f"{kind} {dep}")
            unlinked += dep not in items
    check_dependencies({k: v["state"] for k, v in items.items()})
    return sorted(
        items.values(), key=lambda v: (v["updated"], v["state"]["source_id"])
    ), unlinked


def import_db(db, run, source):
    try:
        items, unlinked = records(snapshot(source, run))
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"unsupported Beads schema or value: {exc}") from exc
    # Reserve the numeric IDs and append the whole snapshot atomically.
    # Import data as history without sending any pings.
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {r["name"] for r in db.execute("PRAGMA table_info(posts)")}
        for field in ("issue", "imported"):
            if field not in columns:
                db.execute(f"ALTER TABLE posts ADD COLUMN {field} TEXT")
        seen = {
            json.loads(r[0]).get("source_id")
            for r in db.execute(
                "SELECT issue FROM posts WHERE root=id AND issue IS NOT NULL"
            )
        }
        ids = {}
        last = db.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='posts'"
        ).fetchone()
        start = pos = last[0] + 1 if last else 1
        for item in items:
            key = item["state"]["source_id"]
            if key in seen:
                raise ValueError(f"already imported {key}, no changes made")
            ids[key] = pos
            pos += 1 + len(item["comments"])
        insert = """INSERT INTO posts(id,root,reply_to,author,timestamp,topic,body,issue,imported)
                    VALUES(?,?,?,?,?,?,?,?,?)"""
        for item in items:
            state = item["state"]
            i = ids[state["source_id"]]
            state["labels"] = edit_labels([], state["labels"])
            state["needs"] = sorted({ids[k] for k in state["needs"]})
            if "parent" in state:
                state["parent"] = ids[state["parent"]]
            title = item["title"]
            db.execute(
                insert,
                (
                    i,
                    i,
                    None,
                    item["author"],
                    item["created"],
                    title,
                    "\n\n".join(item["parts"]),
                    json.dumps(state),
                    json.dumps(item["extra"]),
                ),
            )
            for j, (date, key, actor, text) in enumerate(sorted(item["comments"]), 1):
                db.execute(
                    insert,
                    (
                        i + j,
                        i,
                        i,
                        actor,
                        date,
                        title,
                        text,
                        None,
                        json.dumps({"comment": key}),
                    ),
                )
    return {
        "issues": len(items),
        "comments": pos - start - len(items),
        "external_links": unlinked,
    }
