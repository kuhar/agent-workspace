"""Route each board to one stable SQLite file and one private control directory."""

import json
import os
import re
import stat
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIRS = (".agent-board", "_agent-board")
MAIN = "main.sqlite3"
LEGACY = "board.sqlite3"
SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
CAMPAIGN = "campaign."


def private(path):
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError(
            f"expected a private board directory owned by this user: {path}"
        )
    return path


def outside_git(path):
    for p in (path, *path.parents):
        # Linked worktrees have a .git file. Some sandboxes mount empty .git directories.
        if (p / ".git").is_file() or (p / ".git/HEAD").exists():
            path = p.parent
    return path


def named(run):
    return run.parent.name in DIRS and run.name.startswith(CAMPAIGN)


def marker(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"missing or linked board metadata: {path}")
    data = json.loads(path.read_text())
    if isinstance(data, dict):
        return data
    raise ValueError(f"invalid board metadata: {path}")


def project(path):
    seen = set()
    while True:
        if path.name not in DIRS or outside_git(path) != path:
            raise ValueError(f"expected a board directory outside Git: {path}")
        private(path)
        redirect = path / "redirect"
        if not redirect.exists() and not redirect.is_symlink():
            marker(path / "board.json")
            return path
        if (path / "board.json").exists():
            raise ValueError(f"redirect would hide an existing board: {path}")
        if path in seen or len(seen) >= 10:
            raise ValueError(f"board redirect loop or too many redirects: {path}")
        seen.add(path)
        if (
            redirect.is_symlink()
            or not redirect.is_file()
            or redirect.stat().st_size > 4096
        ):
            raise ValueError(f"invalid board redirect: {redirect}")
        target = redirect.read_text().strip()
        if not target or "\n" in target:
            raise ValueError(f"invalid board redirect: {redirect}")
        path = absolute(path / target)


def absolute(path):
    # Canonicalize parents but never follow a symlink at the destination.
    path = Path(path).expanduser()
    if path.parent.name in DIRS and path.parent.is_symlink():
        raise ValueError(f"linked board directory: {path.parent}")
    return path.parent.resolve(strict=True) / path.name


def campaign(run):
    if project(run.parent) != run.parent:
        raise ValueError(f"unexpected redirect: {run.parent}")
    private(run)
    data = marker(run / "board.json")
    if "swarm" not in data or not isinstance(data["swarm"], bool):
        raise ValueError(f"invalid campaign metadata: {run}")
    if data.get("swarm") and (
        not (run / "window.json").is_file() or not (run / "board.py").is_file()
    ):
        raise ValueError(f"incomplete swarm board: {run}")
    return run


def local_run(cwd):
    path = outside_git(cwd)
    for p in (path, *path.parents):
        if named(p):
            return campaign(p)
        if p.name.startswith("local-swarm."):
            private(p)
            link = p / "campaign"
            if link.is_symlink():
                run = link.resolve(strict=True)
                if (
                    not named(run)
                    or outside_git(run) != run
                    or marker(campaign(run) / "window.json").get("scratch") != str(p)
                ):
                    raise ValueError(f"wrong swarm board for {p}")
                return run
            if not (p / "window.json").is_file() or not (p / "board.py").is_file():
                raise ValueError(f"incomplete swarm board: {p}")
            return p  # Existing runs kept their scripts and data here.
    return None


def nearest(cwd):
    root = outside_git(cwd)
    for p in (root, *root.parents):
        if p.stat().st_mode & stat.S_IWOTH:
            break  # Don't share an implicit /tmp board among unrelated projects.
        for name in DIRS:
            board = p / name
            if board.exists() or board.is_symlink():
                return project(board)
    return None


def discover(cwd):
    if path := os.environ.get("AGENT_BOARD_DIR"):
        return project(absolute(path))
    if found := nearest(cwd):
        return found
    # An out-of-tree linked worktree cannot walk up to the primary checkout.
    # Accept only real Git worktree records with a matching back pointer.
    for p in (cwd, *cwd.parents):
        git = p / ".git"
        if git.is_file():
            line = git.read_text().strip()
            if not line.startswith("gitdir: "):
                continue
            admin = (p / line[8:]).resolve()
            common, back = admin / "commondir", admin / "gitdir"
            if (
                common.is_file()
                and back.is_file()
                and (admin / back.read_text().strip()).resolve() == git
            ):
                primary = (admin / common.read_text().strip()).resolve()
                if primary.name == ".git" and primary.is_dir():
                    return nearest(primary.parent)
    return None


def database(run):
    if named(run):
        key = slug(run.name[len(CAMPAIGN) :])
        if key in ("main", "board"):
            raise ValueError("reserved campaign filename")
        return run.parent / (key + ".sqlite3")
    if run.name in DIRS:
        # An existing board retains its filename and WAL. Never shadow it.
        filename = marker(run / "board.json").get("database", LEGACY)
        if filename not in (MAIN, LEGACY):
            raise ValueError("invalid project database name")
        return run / filename
    return run / LEGACY


def from_db(path):
    path = absolute(path)
    if path.is_symlink():
        raise ValueError("refusing a linked board database")
    if path.parent.name in DIRS:
        store = project(path.parent)
        if database(store).name == path.name:
            return store
        if path.suffix == ".sqlite3" and re.fullmatch(SLUG, path.stem):
            return campaign(store / (CAMPAIGN + path.stem))
    elif (
        path.name == LEGACY
        and not named(path.parent)
        and outside_git(path.parent) == path.parent
        and (path.parent / "window.json").is_file()
    ):
        return private(path.parent)
    raise ValueError(f"unrecognized board database: {path}")


def run_path(db=None):
    if HERE.name != "scripts" and not (
        named(HERE) or HERE.name.startswith("local-swarm.")
    ):
        return HERE  # Standalone copies, including the disposable self-test.
    pinned = local_run(Path.cwd())
    if named(HERE) or HERE.name.startswith("local-swarm."):
        if pinned and pinned != HERE:
            raise ValueError("agent-board on PATH belongs to another campaign")
        pinned = local_run(HERE)
    if override := db or os.environ.get("AGENT_BOARD_DB"):
        selected = from_db(override)
        if pinned and selected != pinned:
            raise ValueError("database override belongs to another campaign")
        return selected
    if pinned:
        if os.environ.get("AGENT_BOARD_DIR"):
            raise ValueError("unset AGENT_BOARD_DIR inside an assigned campaign")
        return pinned
    if found := discover(Path.cwd()):
        return found
    raise ValueError(
        'No board here. Run agent-board init "$project_root" outside Git or enter your assigned worktree.'
    )


def location(run):
    db = database(run)
    if db.is_symlink():
        raise ValueError("refusing a linked board database")
    if db.name != LEGACY and not db.is_file():
        raise ValueError(f"missing database: {db}")
    return {"run": str(run), "db": str(db)}


def slug(name):
    if not re.fullmatch(SLUG, name):
        raise ValueError("use lowercase letters, digits and single hyphens for names")
    return name


def workspace(root, name=None):
    root = root.expanduser().resolve(strict=True)
    if root.stat().st_mode & stat.S_IWOTH:
        raise ValueError("choose a workspace below the shared directory")
    if (
        outside_git(root) != root
        or root == root.parent
        or not root.is_dir()
        or any(p in DIRS for p in root.parts)
        or local_run(root)
    ):
        raise ValueError("choose a project root outside Git and campaign directories")
    for dirname in DIRS:
        path = root / dirname
        if path.exists() or path.is_symlink():
            return project(path)
    name = (
        slug(name)
        if name is not None
        else re.sub("[^a-z0-9]+", "-", root.name.lower()).strip("-") or "workspace"
    )
    store = root / DIRS[0]
    store.mkdir(mode=0o700)
    (store / "board.json").write_text(json.dumps({"name": name, "database": MAIN}))
    (store / MAIN).touch(mode=0o600, exist_ok=False)
    return store


def new_campaign(store, key, name, *, swarm=False):
    slug(key)
    run = store / (CAMPAIGN + key)
    data = {"name": slug(name), "swarm": swarm}
    db = database(run)
    if db.exists() or db.is_symlink():
        raise ValueError(f"campaign already exists: {db}")
    run.mkdir(mode=0o700)
    db.touch(mode=0o600, exist_ok=False)
    (run / "board.json").write_text(json.dumps(data))
    return run


def initialize(root, name, db):
    if named(HERE) or (HERE / "window.json").is_file() or local_run(Path.cwd()):
        raise ValueError("use the assigned board inside a run")
    if db:
        if root is not None:
            raise ValueError("choose a project root or --db, not both")
        path = absolute(db)
        store = project(path.parent)
        if path.suffix != ".sqlite3":
            raise ValueError("use a .sqlite3 campaign filename")
        return new_campaign(store, path.stem, name or path.stem)
    if os.environ.get("AGENT_BOARD_DB") or os.environ.get("AGENT_BOARD_DIR"):
        raise ValueError("unset the board environment override before init")
    if root is None:
        if found := discover(Path.cwd()):
            return found
        root = outside_git(Path.cwd())
    return workspace(root, name)
