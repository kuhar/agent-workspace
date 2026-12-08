"""Search rules for discussions and issues. Mirrored in board_search.js."""

import re
from decimal import Decimal
from functools import cached_property

QUERY = re.compile(
    r'(-(?!-)|)(?:(from|to|topic|thread|id|has|status|label|type|priority):)?(?:"([^"]*)"?|(\S+))',
    re.IGNORECASE,
)
REF = re.compile(r"(?<![\w/])#([1-9][0-9]*)\b", re.ASCII)
ALNUM = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")
SEPARATORS = bytes(i if chr(i) in ALNUM else 32 for i in range(256))


def blocked(issue, issues, *, direct=False):
    # br children inherit readiness constraints. Grouping by parent does
    # not require closing the parent, and only direct blockers guard closure.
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
    if value not in ("ready", "blocked") or issue["status"] not in (
        "open",
        "in_progress",
    ):
        return False
    if blocked(issue, issues):
        return value == "blocked"
    return value == "ready" and (
        not issue.get("source_id") or issue["status"] == "open"
    )


def matches_field(p, issue, issues, field, value):
    # Check only the requested attribute. In particular, only readiness
    # queries need to walk dependencies.
    if field == "from":
        return p["author"] == value
    if field == "to":
        return value in p.get("recipients", ())
    if field == "topic":
        return p["topic"].lower() == value
    if field in ("thread", "id"):
        key = p["id"] if field == "id" else p["root"]
        return value == str(key) or (
            issue is not None
            and "source_id" in issue
            and key == p["root"]
            and issue["source_id"].lower() == value
        )
    if field == "has":
        if value == "issue":
            return bool(issue)
        if value == "ping":
            return bool(p.get("recipients"))
        return value == "progress" and bool(p.get("progress"))
    if not issue:
        return False
    if field == "status":
        return status_matches(issue, issues, value)
    if field == "type":
        return issue["issue_type"] == value
    if field == "priority":
        return str(issue["priority"]) == value
    if field == "label":
        return any(label.lower() == value for label in issue["labels"])
    return False


def number(value):
    # Use the same notation as the offline browser's String(number).
    if isinstance(value, float):
        if 1e-6 <= abs(value) < 1e21:
            return format(Decimal(str(value)), "f").removesuffix(".0")
        return str(value).replace("e-0", "e-")
    return str(value)


def document(p, issue):
    report = p.get("progress")
    key = issue.get("source_id", "") if issue else ""
    header = "\n".join((p["topic"], report["candidate"] if report else "", key)).lower()
    parts = [header, p["author"], p["body"]]
    if report:
        parts.extend(f"{k}={number(v)}" for k, v in report["metrics"])
    if issue:
        parts.extend(issue["labels"])
    return header, "\n".join(parts).lower()


def editable(word):
    return bool(re.fullmatch("[a-z]{5,32}", word) and not re.fullmatch("[a-f]+", word))


def one_edit(a, b):
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > 1:
        return False
    i = next((i for i, c in enumerate(a) if c != b[i]), len(a))
    if len(a) != len(b):
        return a[i:] == b[i + 1 :]
    return a[i + 1 :] == b[i + 1 :] or (
        a[i : i + 2] == b[i : i + 2][::-1] and a[i + 2 :] == b[i + 2 :]
    )


def clustered(text, words):
    """All terms within 80 characters, in any order, even deep in a log."""
    if len(words) < 2:
        return False
    positions = [text.find(w) for w in words]
    while min(positions) >= 0:
        end = max(positions)
        if end - min(positions) <= 80:
            return True
        for i, pos in enumerate(positions):
            if pos < end - 80:
                positions[i] = text.find(words[i], end - 80)
    return False


def whole(text, word):
    """Test for a complete [a-z0-9]+ word without tokenizing long logs."""
    if not word.isascii() or not word.isalnum():
        return False
    pos = text.find(word)
    if pos < 0:
        return False
    end = pos + len(word)
    if (not pos or text[pos - 1] not in ALNUM) and (
        end == len(text) or text[end] not in ALNUM
    ):
        return True
    if text.find(word, end) < 0:
        return False
    # Dense logs can have millions of embedded matches. Scan for a delimited
    # token in bulk instead of examining each overlapping substring in Python.
    normalized = text.encode("ascii", "replace").translate(SEPARATORS)
    return b" " + word.encode() + b" " in b" " + normalized + b" "


def rank(p, header, text, terms, issues, alternatives):
    issue = issues.get(p["root"])
    source = issue and issue.get("source_id")
    words, fixes = [], {}
    own = 0
    for neg, field, quote, bare in terms:
        value = quote or bare
        if not value:
            continue
        if field:
            if field in ("thread", "id"):
                value = value.removeprefix("#")
            found = matches_field(p, issue, issues, field, value)
        elif value.startswith("#") and re.fullmatch("#[0-9]+", value):
            key = value[1:]
            own += not quote and key == str(p["id"])
            # Imported titles and labels may refer to external PRs. Replies
            # inherit the title, but may add their own local references.
            cited = (
                text
                if quote or not source
                else ("" if p.get("imported") else p["body"])
            )
            found = (
                key in REF.findall(cited)
                or not quote
                and (
                    key in (str(p["id"]), str(p["reply_to"]))
                    or key == str(p.get("issue", {}).get("parent"))
                    or key in map(str, p.get("issue", {}).get("needs", []))
                )
            )
        else:
            if source and p["root"] == p["id"] and source.lower() == value:
                own += 1
            found = value in text
            if alternatives and not found and not neg and bare:
                fix = next((s for s in alternatives.get(bare, []) if s in text), None)
                if fix:
                    fixes[bare] = value = fix
                    found = True
            if not neg:
                words.append(value)
        if bool(neg) == found:
            return None
    if len(words) <= 1:
        word = words[0] if words else ""
        return (
            own,
            -len(fixes),
            False,
            whole(text, word),
            False,
            bool(word and word in header),
            p["id"],
        ), fixes
    phrase = " ".join(words) in text
    score = (
        own,
        -len(fixes),
        phrase,
        sum(whole(text, w) for w in words),
        clustered(text, words),
        sum(w in header for w in words),
        p["id"],
    )
    return score, fixes


class Index:
    """One immutable feed cursor. Reuse normalized text between keystrokes."""

    def __init__(self, posts, issues):
        self.issues = issues
        self.docs = [(p, *document(p, issues.get(p["root"]))) for p in posts]

    @cached_property
    def vocabulary(self):
        # Only ASCII alphanumeric tokens are eligible. Split in bulk and
        # decode each unique token once. Non-ASCII characters are separators.
        words = set()
        for _, _, text in self.docs:
            words.update(text.encode("ascii", "replace").translate(SEPARATORS).split())
        return {word.decode() for word in words if len(word) >= 4}


def search(posts, issues, query, allowed=None):
    return ranked(Index(posts, issues), query, allowed)


def ranked(index, query, allowed=None, names=()):
    parsed = QUERY.findall(query)
    terms = [
        (t[0], t[1].lower(), t[2], t[3])
        if t[1].lower() in ("from", "to")
        else tuple(x.lower() for x in t)
        for i, t in enumerate(parsed)
        if not (0 < i < len(parsed) - 1 and t == ("", "", "", "AND"))
    ]
    issues = index.issues

    def match(alternatives):
        hits = []
        for p, header, text in index.docs:
            if allowed is not None and p["root"] not in allowed:
                continue
            if names and p["author"] not in names:
                continue
            result = rank(p, header, text, terms, issues, alternatives)
            if result is not None:
                score, fixes = result
                hits.append((score, p, fixes))
        return sorted(hits, key=lambda hit: hit[0], reverse=True)

    literal = match({})
    eligible = {
        w for neg, field, _, w in terms if not neg and not field and editable(w)
    }
    if literal or not eligible:
        return literal
    # Correct only unknown words, using the vocabulary of the whole board.
    # "stale" must not become "stable" just because another term didn't match.
    vocab = index.vocabulary
    alternatives = {
        w: sorted(
            s
            for s in vocab
            if s.isalpha() and one_edit(w, s) and not re.fullmatch("[a-f]+", s)
        )
        for w in eligible - vocab
    }
    return match(alternatives) if any(alternatives.values()) else []


def results(hits, key, args):
    end = args.offset + args.limit if args.limit else len(hits)
    page = hits[args.offset : end]
    data = {
        key: [row for _, row, _ in page],
        "total": len(hits),
        "next_offset": end if end < len(hits) else None,
    }
    if hits and hits[0][2]:
        data["approximate"] = True
        data["corrections"] = sorted(
            {(k, v) for _, _, fixes in page for k, v in fixes.items()}
        )
    return data
