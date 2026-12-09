"""Exercise a disposable copy of the board from two working directories."""

import concurrent.futures
import json
import pathlib
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing


def check(temp):
    p = pathlib.Path(temp)
    script = p / "board.py"
    for source in pathlib.Path(__file__).parent.glob("board*.py"):
        shutil.copyfile(source, p / source.name)
    for c in "ab":
        (p / c).mkdir()

    def call(c, *args, body=None):
        return json.loads(
            subprocess.check_output(
                [sys.executable, script, *map(str, args)],
                cwd=p / c,
                input=body,
                text=True,
            )
        )

    def start(c):
        return call(c, "post", "--as", c, "--topic", "test" + c, body=c)["id"]

    def reply(c):
        return call(
            c,
            "post",
            "--as",
            c,
            "--reply-to",
            ids[0],
            "--progress",
            "variant-" + c,
            "score=0",
            "delta=-1.25",
            body="hi",
        )["id"]

    with concurrent.futures.ThreadPoolExecutor(2) as workers:
        ids = list(workers.map(start, "ab"))
        for c in "ab":
            page = call(c, "feed", "--after", 0)
            assert {r["author"] for r in page["posts"]} == set("ab")
            assert page["next_cursor"] == 2
        replies = list(workers.map(reply, "ab"))
        call("a", "post", "--as", "a", "--reply-to", replies[1], body="nested")
    for c in "ab":
        posts = call(c, "thread", 5)["posts"]
        assert [m["id"] for m in posts] == [ids[0], 3, 4, 5] and all(
            m["root"] == ids[0] and m["topic"] == "testa" and m["timestamp"]
            for m in posts
        )
        for i in range(2, 5):
            page = call(c, "feed", "--after", i, "--limit", 1)
            assert [m["id"] for m in page["posts"]] == [i + 1]
            assert page["next_cursor"] == i + 1
        assert call(c, "feed", "--after", 5) == {"posts": [], "next_cursor": 5}
        assert call(c, "search", "TESTa")["posts"] == posts[::-1]
        assert call(c, "search", "nested")["posts"] == posts[-1:]
        assert "progress" not in posts[0] and "progress" not in posts[-1]
        (row,) = call(c, "search", "variant-" + c)["posts"]
        assert row["progress"] == {
            "candidate": "variant-" + c,
            "metrics": [["score", 0], ["delta", -1.25]],
        }
    call("a", "--as", "a", "react", 5, "👍")
    assert call("b", "reactions", 5)["reactions"] == {"👍": ["a"]}
    with closing(sqlite3.connect(p / "board.sqlite3")) as db:
        assert db.execute("pragma journal_mode").fetchone()[0] == "wal"


def test_board():
    if not __debug__:
        raise RuntimeError("Run the board test without Python optimization")
    with tempfile.TemporaryDirectory() as temp:
        check(temp)


if __name__ == "__main__":
    test_board()
    print(
        "passed concurrent writers, cross-directory readers, nested replies, cursor, search, WAL"
    )
