"""Search rules for discussions and issues. Mirrored in board_search.js."""

import re
from decimal import Decimal

QUERY = re.compile(
    r'(-(?!-)|)(?:(from|to|topic|thread|id|has|status|label|type|priority):)?(?:"([^"]*)"?|(\S+))'
)
REF = re.compile(r"(?<![\w/])#([1-9][0-9]*)\b", re.ASCII)
WORD = re.compile("[a-z0-9]+")


def blocked(issue, issues):
    return [i for i in issue["needs"] if issues[i]["status"] != "closed"]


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
        "from": [p["author"].lower()],
        "to": [n.lower() for n in p.get("recipients", [])],
        "topic": [p["topic"].lower()],
        "id": [str(p["id"])],
        "thread": [str(p["root"])],
        "has": has,
    }
    if issue:
        status = [issue["status"]]
        if issue["status"] != "closed":
            status.append("blocked" if blocked(issue, issues) else "ready")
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
    header = "\n".join([p["topic"], report.get("candidate", "")]).lower()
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


def rank(p, header, text, terms, attrs, alternatives):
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
        elif re.fullmatch("#[0-9]+", value):
            key = value[1:]
            own += key == str(p["id"])
            found = (
                key in (str(p["id"]), str(p["reply_to"]))
                or key in REF.findall(text)
                or key == str(p.get("issue", {}).get("parent"))
                or key in map(str, p.get("issue", {}).get("needs", []))
            )
        else:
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


def search(posts, issues, query, allowed=None, names=()):
    terms = QUERY.findall(query.lower())
    docs = [(p, *document(p, issues.get(p["root"]))) for p in posts]

    def match(alternatives):
        hits = []
        for p, header, text in docs:
            if allowed is not None and p["root"] not in allowed:
                continue
            if names and p["author"] not in names:
                continue
            attrs = fields(p, issues.get(p["root"]), issues)
            result = rank(p, header, text, terms, attrs, alternatives)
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
    vocab = {w for _, _, text in docs for w in WORD.findall(text) if len(w) >= 4}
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
