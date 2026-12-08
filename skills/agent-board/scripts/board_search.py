"""Search rules for discussions and issues. Mirrored in board_search.js."""

import re
from decimal import Decimal
from functools import cached_property

QUERY = re.compile(
    r'(-(?!-)|)(?:(from|to|topic|thread|id|has|status|label|type|priority):)?(?:"([^"]*)"?|(\S+))',
    re.IGNORECASE,
)
REF = re.compile(r"(?<![\w/])#([1-9][0-9]*)\b", re.ASCII)
WORD = re.compile("[a-z0-9]+")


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


def fields(p, issue, issues):
    has = [
        key
        for key, present in (
            ("progress", p.get("progress")),
            ("ping", p.get("recipients")),
            ("issue", issue),
        )
        if present
    ]
    result = {
        "from": [p["author"]],
        "to": p.get("recipients", []),
        "topic": [p["topic"].lower()],
        "id": [str(p["id"])],
        "thread": [str(p["root"])],
        "has": has,
    }
    if issue:
        status = [issue["status"]]
        if issue["status"] in ("open", "in_progress"):
            if blocked(issue, issues):
                status.append("blocked")
            elif not issue.get("source_id") or issue["status"] == "open":
                status.append("ready")
        if "source_id" in issue:
            key = issue["source_id"].lower()
            if p["id"] == p["root"]:
                result["id"].append(key)
            result["thread"].append(key)
        result.update(
            status=status,
            type=[issue["issue_type"]],
            priority=[str(issue["priority"])],
            label=[s.lower() for s in issue["labels"]],
        )
    return result


def number(value):
    # Use the same notation as the offline browser's String(number).
    if isinstance(value, float):
        if 1e-6 <= abs(value) < 1e21:
            return format(Decimal(str(value)), "f").removesuffix(".0")
        return str(value).replace("e-0", "e-")
    return str(value)


def document(p, issue):
    report = p.get("progress", {})
    key = issue.get("source_id", "") if issue else ""
    header = "\n".join([p["topic"], report.get("candidate", ""), key]).lower()
    text = "\n".join(
        [
            header,
            p["author"],
            p["body"],
            *(f"{k}={number(v)}" for k, v in report.get("metrics", [])),
            *(issue["labels"] if issue else []),
        ]
    ).lower()
    return header, text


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


def rank(p, header, text, terms, attrs, alternatives, source):
    words, fixes = [], {}
    own = 0
    for neg, field, quote, bare in terms:
        value = quote or bare
        if not value:
            continue
        if field:
            if field in ("thread", "id"):
                value = value.removeprefix("#")
            found = value in attrs.get(field, [])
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
            own += (
                p["root"] == p["id"]
                and p.get("issue", {}).get("source_id", "").lower() == value
            )
            found = value in text
            if not found and not neg and bare:
                fix = next((s for s in alternatives.get(bare, []) if s in text), None)
                if fix:
                    fixes[bare] = value = fix
                    found = True
            if not neg:
                words.append(value)
        if bool(neg) == found:
            return None
    phrase = len(words) > 1 and " ".join(words) in text
    tokens = set(WORD.findall(text)) if words else set()
    score = (
        own,
        -len(fixes),
        phrase,
        sum(w in tokens for w in words),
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
        return {
            w for _, _, text in self.docs for w in WORD.findall(text) if len(w) >= 4
        }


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
    has_fields = any(t[1] for t in terms)
    issues = index.issues

    def match(alternatives):
        hits = []
        for p, header, text in index.docs:
            if allowed is not None and p["root"] not in allowed:
                continue
            if names and p["author"] not in names:
                continue
            issue = issues.get(p["root"])
            attrs = fields(p, issue, issues) if has_fields else {}
            result = rank(
                p,
                header,
                text,
                terms,
                attrs,
                alternatives,
                issue and issue.get("source_id"),
            )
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
            if s.isalpha() and not re.fullmatch("[a-f]+", s) and one_edit(w, s)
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
