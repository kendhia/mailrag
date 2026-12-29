"""Local search operators; user text is always passed as data, never SQL syntax."""

from collections import Counter
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

import numpy as np

from mailrag.search.query_rules import (
    FILES,
    Expression,
    file_matches,
    headers,
    language_matches,
    parse_filters,
)


def sent_at(value):
    try:
        dt = parsedate_to_datetime(value)
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    except (TypeError, ValueError, OverflowError, OSError, IndexError):
        return None


class Query:
    def __init__(self, query, *, today=None):
        self.filters, text, self.notices = parse_filters(
            query, today or datetime.now(UTC).date()
        )
        self.expression = Expression(text)
        self.text = self.expression.text
        self.phrases = self.expression.phrases
        self.strict = bool(self.phrases or self.expression.tree)

    def matches(self, text):
        return self.expression.matches(text) and language_matches(self.filters, text)

    def restrict_passages(self, db, ids, scores):
        if not self.strict and "lang" not in self.filters:
            return
        db.create_function("matches_phrases", 1, self.matches)
        try:
            rows = db.execute("SELECT id FROM chunks WHERE matches_phrases(text)")
            allowed = np.fromiter((r[0] for r in rows), dtype=np.int64)
            scores[~np.isin(ids, allowed)] = -np.inf
        finally:
            db.create_function("matches_phrases", 1, None)

    def allowed_mail(self, db):
        f = self.filters
        if not FILES.intersection(f) and "is" not in f:
            return None
        from mailrag.documents.document_store import catalog_path, readonly
        from mailrag.search.library import bookmarks

        name = db.execute("PRAGMA database_list").fetchone()[2]
        if not name:
            return set()
        path = Path(name)
        allowed = bookmarks(path, "mail") if "is" in f else None
        if FILES.intersection(f):
            catalog = catalog_path(path)
            if not catalog.is_file():
                raise ValueError(
                    "File filters need the attachment catalog. Run the document scan first."
                )
            with readonly(catalog) as files:
                rows = files.execute(
                    "SELECT digest,name,size FROM links JOIN files USING(hash)"
                )
                matching = {
                    key for key, name, size in rows if file_matches(f, name, size)
                }
            return matching if allowed is None else matching & allowed
        return allowed

    def rank(self, db, parents, best, k):
        f = self.filters
        if f.get("in") == "documents":
            return [], {}
        if not f or f == {"sort": "relevance"} or (self.text and f == {"in": "emails"}):
            candidates = np.flatnonzero(np.isfinite(best))
            if not len(candidates):
                return [], {}
            count = min(k, len(candidates))
            top = candidates[np.argpartition(-best[candidates], count - 1)[:count]]
            return top[np.argsort(-best[top])], {}
        permitted = self.allowed_mail(db)
        available = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mail_features'"
        ).fetchone()
        fields = "f.attached,f.thread_root" if available else "NULL,NULL"
        join = " LEFT JOIN mail_features f ON m.digest=f.digest" if available else ""
        rows = db.execute(
            f"SELECT m.id,m.sender,m.recipient,m.date,m.message_id,m.subject,m.digest,{fields} FROM mail m"
            + join
        )
        group = f.get("group") == "thread"
        sort = f.get("sort", "relevance" if self.text else "newest")
        positions = {
            int(mid): i for i, mid in enumerate(parents) if np.isfinite(best[i])
        }
        choices = {}
        sizes = Counter()
        for (
            mid,
            sender,
            recipient,
            raw_date,
            message_id,
            subject,
            digest,
            attached,
            root,
        ) in rows:
            if mid not in positions or (
                permitted is not None and digest not in permitted
            ):
                continue
            if not headers(f, sender, recipient, subject):
                continue
            if (
                "has" in f
                and attached
                != {"attachment": 1, "no-attachment": 0, "unknown": None}[f["has"]]
            ):
                continue
            stamp = None
            if "after" in f or "before" in f or sort != "relevance":
                stamp = sent_at(raw_date)
            if "after" in f or "before" in f:
                if stamp is None:
                    continue
                day = stamp.date()
                if day < f.get("after", date.min) or (
                    "before" in f and day >= f["before"]
                ):
                    continue
            i = positions[mid]
            key = (root or message_id or mid) if group else mid
            sizes[key] += 1
            priority = (
                0
                if sort == "relevance" or stamp is None
                else stamp.timestamp() * (-1 if sort == "newest" else 1)
            )
            rank = (stamp is None, priority, -best[i], i)
            if key not in choices or rank < choices[key]:
                choices[key] = rank
        selected = sorted(choices, key=choices.get)[:k]
        return [choices[key][-1] for key in selected], {
            choices[key][-1]: sizes[key] for key in selected
        } if group else {}
