from __future__ import annotations

import json
import os
import re
import signal
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def utc_now() -> datetime:
    return datetime.now(UTC)


def isoformat(value: datetime | None = None) -> str:
    return (value or utc_now()).isoformat().replace("+00:00", "Z")


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def slugify(value: str, *, fallback: str = "pr", limit: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return (slug or fallback)[:limit].rstrip("-")


def atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def process_start_ticks(pid: int) -> int | None:
    try:
        # The comm field may contain spaces and parentheses; fields after the
        # final ')' start at proc field 3. Start time is field 22.
        tail = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(tail[19])
    except (FileNotFoundError, PermissionError, ProcessLookupError, ValueError, IndexError):
        return None


def process_has_token(pid: int, token: str) -> bool:
    try:
        entries = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        return False
    expected = f"REVIEW_QUEUE_OWNER_TOKEN={token}".encode()
    return expected in entries


def owned_processes(token: str, *, stop: bool = False) -> tuple[int, ...]:
    """Find queue-owned survivors and optionally stop them without racing PID reuse."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        pid = int(entry.name)
        if not process_has_token(pid, token):
            continue
        found.append(pid)
        if stop:
            with suppress(ProcessLookupError):
                fd = os.pidfd_open(pid)
                try:
                    if process_has_token(pid, token):
                        signal.pidfd_send_signal(fd, signal.SIGKILL)
                finally:
                    os.close(fd)
    return tuple(found)


def free_bytes(path: Path) -> int:
    existing = path
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    return os.statvfs(existing).f_bavail * os.statvfs(existing).f_frsize
