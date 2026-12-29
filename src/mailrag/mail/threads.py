"""Read-only conversation navigation using explicit header links, not subject guesses."""

import re

from mailrag.documents.document_store import catalog_path, readonly
from mailrag.search.filters import sent_at


def conversation(db, row, root):
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='mail_features'"
    ).fetchone():
        return db.execute(
            "SELECT * FROM mail WHERE digest=? OR (message_id=? AND message_id!='')",
            (row["digest"], root or row["message_id"]),
        ).fetchall()
    root = root or row["message_id"]
    # Follow stored parent/root edges both ways. UNION breaks cycles. Missing IDs can bridge replies.
    rows = db.execute(
        """WITH RECURSIVE edges(child,parent) AS MATERIALIZED (
        SELECT m.message_id,f.thread_root FROM mail_features f JOIN mail m USING(digest)
        WHERE f.thread_root!='' AND m.message_id!='' AND f.thread_root!=m.message_id),
        chain(key) AS (SELECT ? UNION SELECT ? UNION SELECT thread_root FROM mail_features WHERE digest=?
          UNION SELECT parent FROM edges JOIN chain ON child=key
          UNION SELECT child FROM edges JOIN chain ON parent=key LIMIT 512)
        SELECT m.id,m.digest,m.message_id,m.subject,m.sender,m.date FROM mail m LEFT JOIN mail_features f USING(digest)
        WHERE m.digest=? OR (m.message_id!='' AND m.message_id IN chain) OR (f.thread_root!='' AND f.thread_root IN chain)
        LIMIT 512""",
        (root, row["message_id"], row["digest"], row["digest"]),
    ).fetchall()

    def order(item):
        dt = sent_at(item["date"])
        return dt is None, dt.timestamp() if dt else 0, item["digest"]

    return sorted(rows, key=order)


def blocks(text, evidence):
    # Only collapse quote lines that have an indexed counterpart. Keep unique lines visible.
    if not evidence or len(text) > 250000:
        return [(False, text)]
    result = []
    for line in text.splitlines(keepends=True):
        quote = (
            " ".join(line.lstrip()[1:].split()) if line.lstrip().startswith(">") else ""
        )
        folded = 24 <= len(quote) <= 2000 and quote in evidence
        if not result or result[-1][0] != folded:
            result.append((folded, []))
        result[-1][1].append(line)
    return [(folded, "".join(lines)) for folded, lines in result]


def context(db, index, row, item, parts, term):
    thread = conversation(db, row, item["root"])
    refs = set(item.get("references", []))
    missing = refs - {m["message_id"] for m in thread}
    files = []
    matches = []
    evidence = []
    ids = {m["id"]: m for m in thread}
    if len(thread) > 1 and catalog_path(index).is_file():
        import sqlite3

        try:
            with readonly(catalog_path(index)) as catalog:
                keys = [m["digest"] for m in thread]
                files = catalog.execute(
                    "SELECT digest,part,name FROM links WHERE digest IN ("
                    + ",".join("?" * len(keys))
                    + ") ORDER BY rowid LIMIT 100",
                    keys,
                ).fetchall()
        except sqlite3.Error:
            pass
    check = bool(re.search(r"(?m)^\s*>", parts[0] + parts[2])) and bool(refs)
    if term or check:
        rows = db.execute(
            "SELECT mail_id,id,text FROM chunks WHERE mail_id IN ("
            + ",".join("?" * len(ids))
            + ") ORDER BY id LIMIT 3000",
            tuple(ids),
        )
        for mid, cid, excerpt in rows:
            message = ids[mid]
            if (
                check
                and message["message_id"] in refs
                and mid != row["id"]
                and len(evidence) < 80
            ):
                evidence.append(" ".join(excerpt.split()))
            if term and term.casefold() in excerpt.casefold() and len(matches) < 30:
                matches.append((message["digest"], cid, excerpt))
    verified = "\n".join(evidence)
    return {
        "thread": thread,
        "missing": len(missing),
        "thread_files": files,
        "thread_matches": matches,
        "term": term,
        "before": blocks(parts[0], verified),
        "after": blocks(parts[2], verified),
    }
