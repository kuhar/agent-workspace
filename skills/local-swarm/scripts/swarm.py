#!/usr/bin/env python3
"""Prepare a private board and coordinate one shared exploration window."""

import argparse
import fcntl
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = HERE / "window.json"
QUEUE = HERE / "queue"


def prepare(args):
    if args.name is not None and not re.fullmatch(
        r"[a-z0-9]+(?:-[a-z0-9]+)*", args.name
    ):
        raise SystemExit("--name must use lowercase letters, digits and single hyphens")
    if args.agents < 1 or args.seconds < 1:
        raise SystemExit("agents and seconds must be positive")
    if args.arrival_timeout is not None and args.arrival_timeout < 1:
        raise SystemExit("arrival timeout must be positive")
    root = args.root.expanduser().resolve(strict=True)
    if args.lock and not args.lock.is_file():
        raise SystemExit("--lock must name an existing shared lock file")
    board_dir = HERE.parent.parent / "agent-board" / "scripts"
    files = (
        "board.py",
        "board_issues.py",
        "board_model.py",
        "board_reactions.py",
        "board_import.py",
        "board_search.py",
        "board_search.js",
        "board_store.py",
        "test_board.py",
        "serve_board.py",
        "viewer.html",
    )
    if not all((board_dir / name).is_file() for name in files):
        raise SystemExit(
            "install the agent-board skill beside local-swarm before preparing a run"
        )
    sys.path.insert(0, str(board_dir))
    import board_store as store

    if (
        store.outside_git(root) != root
        or store.local_run(root)
        or any(part in store.DIRS for part in root.parts)
    ):
        raise SystemExit("--root must be outside Git checkouts and boards")
    if os.environ.get("AGENT_BOARD_DB") or os.environ.get("AGENT_BOARD_DIR"):
        raise SystemExit(
            "unset board environment overrides before preparing a new campaign"
        )
    name = args.name or "swarm"
    # Give the database a permanent name. Never rotate a file under live writers.
    project = store.workspace(args.project_root)
    key = f"{name[:64].rstrip('-')}-{time.strftime('%Y%m%d')}-{secrets.token_hex(4)}"
    run = store.new_campaign(project, key, name, swarm=True)
    shutil.copyfile(HERE / "swarm.py", run / "swarm.py")
    for file in files:
        shutil.copyfile(board_dir / file, run / file)
    (run / "board.py").chmod(0o700)
    (run / "bin").mkdir()
    (run / "bin" / "agent-board").symlink_to("../board.py")
    with (run / "test_board.log").open("w") as log:
        subprocess.run(
            [sys.executable, run / "test_board.py"],
            env={**os.environ, "TMPDIR": str(root)},
            stdout=log,
            check=True,
        )
    lock = args.lock.resolve() if args.lock else run / "compute.lock"
    if not args.lock:
        lock.touch()
    (run / QUEUE.name).mkdir()
    scratch = Path(tempfile.mkdtemp(prefix="local-swarm.", dir=root))
    state = {
        "name": name,
        "scratch": str(scratch),
        "db": str(store.database(run)),
        "agents": args.agents,
        "waiting": [f"w{i:02}" for i in range(1, args.agents + 1)],
        "seconds": args.seconds,
        "arrival_timeout": args.arrival_timeout,
        "lock": str(lock),
        "start": None,
        "deadline": None,
        "closed": False,
    }
    (run / STATE.name).write_text(json.dumps(state))
    (scratch / "campaign").symlink_to(run, target_is_directory=True)
    print(run)


def read():
    return json.loads(STATE.read_text())


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(
        timespec="milliseconds"
    )


def status(state):
    if state["start"] is not None:
        state["remaining"] = max(0, round(state["deadline"] - time.time(), 3))
        state["start_utc"] = utc(state["start"])
        state["deadline_utc"] = utc(state["deadline"])
    print(json.dumps(state, separators=(",", ":")))


def post(author, topic, body):
    subprocess.run(
        [sys.executable, HERE / "board.py", "post", "--as", author, "--topic", topic],
        input=body,
        text=True,
        stdout=subprocess.DEVNULL,
        check=True,
    )


def update(name, timed_out=False):
    # Use a stable lock inode. Readers see either complete version via replace.
    with (HERE / "window.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read()
        if timed_out and state["start"] is not None:
            return state  # The last arrival won the lock.
        if state["closed"]:
            raise SystemExit("exploration closed")
        if name is None:
            state["closed"] = True
            if state["deadline"] is not None:
                state["deadline"] = min(state["deadline"], time.time())
            reason = "Exploration closed."
            if timed_out:
                reason = f"Arrival timeout waiting for {', '.join(state['waiting'])}."
            post("coordinator", "stop", reason + " Release your slot.")
        else:
            if name not in state["waiting"]:
                raise SystemExit("unknown or already ready worker")
            post(name, "ready", "Ready.")
            state["waiting"].remove(name)
            if not state["waiting"]:
                state["start"] = time.time()
                state["deadline"] = state["start"] + state["seconds"]
                post("clock", "start", f"Submit before {utc(state['deadline'])}.")
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(STATE)
    return state


def ready(name):
    state = update(name)
    timeout = state.get("arrival_timeout")
    since = time.monotonic()
    while state["start"] is None and not state["closed"]:
        if timeout and time.monotonic() - since >= timeout:
            state = update(None, timed_out=True)
            break
        time.sleep(0.5)
        state = read()
    require_open(state)
    status(state)


def require_open(state):
    if state["closed"] or state["start"] is None or time.time() >= state["deadline"]:
        raise SystemExit("outside exploration window")


@contextmanager
def queue_guard():
    with (HERE / "queue.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        yield


def live_tickets():
    # Each owner keeps an exclusive flock through the command. Unlike PIDs,
    # these locks work across PID namespaces and disappear on process exit.
    for path in sorted(QUEUE.glob("*.job")):
        with path.open() as ticket:
            try:
                fcntl.flock(ticket, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                yield path
            else:
                path.unlink()


def wait_for(lock, mode):
    while True:
        require_open(read())
        try:
            fcntl.flock(lock, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            time.sleep(0.25)


def locked(command, label):
    if not command:
        raise SystemExit("locked requires a command")
    state = read()
    require_open(state)
    job = {
        "cwd": os.path.relpath(Path.cwd(), state["scratch"]),
        "label": label or Path(command[0]).name,
        "queued": time.time(),
        "start": None,
    }
    with queue_guard():
        ahead = list(live_tickets())
        ticket = (QUEUE / f"{time.monotonic_ns():020d}.job").open("x")
        fcntl.flock(ticket, fcntl.LOCK_EX)
        json.dump(job, ticket)
        ticket.flush()
    with ticket, open(state["lock"], "rb") as lock:
        # Normally only the nearest predecessor is still live when it
        # becomes our turn. Check the others too in case a waiter cancelled.
        for path in reversed(ahead):
            try:
                older = path.open()
            except FileNotFoundError:
                continue
            with older:
                wait_for(older, fcntl.LOCK_SH)
        wait_for(lock, fcntl.LOCK_EX)
        with queue_guard():
            job["start"] = time.time()
            ticket.seek(0)
            json.dump(job, ticket)
            ticket.flush()
        require_open(read())
        # The foreground command retains both locks if its wrapper dies.
        result = subprocess.run(
            command, pass_fds=(ticket.fileno(), lock.fileno()), check=False
        )
        job.update(end=time.time(), returncode=result.returncode)
        with (HERE / "jobs.jsonl").open("a") as history:
            print(json.dumps(job, separators=(",", ":")), file=history)
        return result.returncode if result.returncode >= 0 else 128 - result.returncode


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="cmd", required=True)
    setup = cmds.add_parser("prepare")
    setup.add_argument("--name", help="board name, e.g. parser-bug-fixes")
    setup.add_argument(
        "--project-root", type=Path, required=True, help="durable workspace outside Git"
    )
    setup.add_argument(
        "--root",
        type=Path,
        default=Path("/tmp"),
        help="parent for worktrees and scratch only",
    )
    setup.add_argument("--agents", type=int, required=True)
    setup.add_argument("--seconds", type=int, required=True)
    setup.add_argument(
        "--arrival-timeout",
        type=int,
        metavar="SECONDS",
        help="close if a ready worker waits this long for its peers",
    )
    setup.add_argument("--lock", type=Path)
    cmds.add_parser("ready").add_argument("name")
    cmds.add_parser("status")
    cmds.add_parser("close")
    cmds.add_parser("queue", help="show running and waiting jobs in arrival order")
    job = cmds.add_parser("locked", help="queue a foreground command under flock")
    job.add_argument("--label", help="short job name, e.g. build or benchmark")
    job.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.cmd == "prepare":
        try:
            prepare(args)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    elif not STATE.is_file():
        parser.error("use the copy of swarm.py in the private run directory")
    elif args.cmd == "status":
        status(read())
    elif args.cmd == "queue":
        with queue_guard():
            jobs = [json.loads(path.read_text()) for path in live_tickets()]
        print(json.dumps(jobs, separators=(",", ":")))
    elif args.cmd == "locked":
        sys.exit(locked(args.command, args.label))
    elif args.cmd == "ready":
        ready(args.name)
    else:
        status(update(None))


if __name__ == "__main__":
    main()
