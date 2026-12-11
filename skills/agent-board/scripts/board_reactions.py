"""Current reactions per post, with a cursor independent of the post history."""

import json

# Picker order, accessible labels and accepted shorthand share one source.
CHOICES = {
    "👍": ("Thumbs up", "+1 thumbsup thumbs_up thumbs-up"),
    "👀": ("Eyes", "eyes"),
    "✅": ("Check", "check white_check_mark"),
    "🙏": ("Thanks", "thanks pray"),
    "🎉": ("Celebrate", "tada celebrate hooray"),
    "❤️": ("Heart", "heart"),
    "🚀": ("Rocket", "rocket"),
    "👎": ("Thumbs down", "-1 thumbsdown thumbs_down thumbs-down"),
    "❌": ("Cross", "cross x cross_mark"),
    "😕": ("Confused", "confused :/"),
    "🤔": ("Thinking", "thinking thinking_face"),
    "😄": ("Smile", "smile"),
    "😂": ("Laugh", "laugh joy"),
    "🔥": ("Fire", "fire"),
}
PALETTE = {emoji: label for emoji, (label, _) in CHOICES.items()}
ALIASES = {
    name: emoji for emoji, (_, names) in CHOICES.items() for name in names.split()
}


def normalize(value):
    if value == "❤":
        return "❤️"
    if value in PALETTE:
        return value
    name = value.lower()
    if name.startswith(":") and name.endswith(":"):
        name = name[1:-1]
    if name not in ALIASES:
        raise ValueError(
            "choose one of " + " ".join(PALETTE) + " or see react --help for names"
        )
    return ALIASES[name]


def exists(db):
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reactions'"
        ).fetchone()
        is not None
    )


def record(row):
    return {
        "id": row["post"],
        "version": row["version"],
        "reactions": json.loads(row["votes"]),
    }


def get(db, i):
    if not db.execute("SELECT 1 FROM posts WHERE id=?", (i,)).fetchone():
        raise ValueError("unknown post")
    if exists(db):
        row = db.execute("SELECT * FROM reactions WHERE post=?", (i,)).fetchone()
        if row:
            return record(row)
    return {"id": i, "version": 0, "reactions": {}}


def set_reaction(db, author, i, emoji, remove=False):
    emoji = normalize(emoji)
    with db:
        db.execute("BEGIN IMMEDIATE")
        result = get(db, i)
        votes = result["reactions"]
        names = set(votes.get(emoji, ()))
        receipt = {
            "id": i,
            "emoji": emoji,
            "count": len(names),
            "version": result["version"],
        }
        if (author in names) == (not remove):
            return receipt
        if remove:
            names.remove(author)
        else:
            names.add(author)
        if names:
            votes[emoji] = sorted(names)
        else:
            del votes[emoji]
        # Replace the snapshot with a higher version, even when it becomes
        # empty. Pollers see removals and bursts coalesce into one record.
        db.execute("""CREATE TABLE IF NOT EXISTS reactions (
            version INTEGER PRIMARY KEY AUTOINCREMENT,
            post INTEGER NOT NULL UNIQUE, votes TEXT NOT NULL)""")
        receipt["count"] = len(names)
        receipt["version"] = db.execute(
            "INSERT OR REPLACE INTO reactions(post,votes) VALUES(?,?)",
            (i, json.dumps(votes, ensure_ascii=False, separators=(",", ":"))),
        ).lastrowid
    return receipt


def changes(db, after, limit):
    if not exists(db):
        return []
    rows = db.execute(
        "SELECT * FROM reactions WHERE version>? ORDER BY version LIMIT ?",
        (after, limit),
    )
    return [record(row) for row in rows]


def attach(db, posts, *, match=False):
    if not posts or not exists(db):
        return
    # Tracker search returns thread summaries. The vote belongs to the matched post.
    key, field = ("match_id", "match_reactions") if match else ("id", "reactions")
    for start in range(0, len(posts), 500):
        group = {p[key]: p for p in posts[start : start + 500]}
        slots = ",".join("?" for _ in group)
        for i, raw in db.execute(
            f"SELECT post,votes FROM reactions WHERE post IN ({slots})", tuple(group)
        ):
            if votes := json.loads(raw):
                group[i][field] = votes
