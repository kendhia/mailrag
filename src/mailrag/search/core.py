"""Append-only email ingestion and exact local retrieval."""

import hashlib
import mailbox
import re
import sys
from contextlib import closing
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser

import numpy as np

from mailrag.inference import vector_scan
from mailrag.inference.q8 import Encoder
from mailrag.mail import archive_store
from mailrag.search.filters import Query
from mailrag.search.index_profile import active_profile, verify_profile


def encoder_for(db):
    active_profile(db)
    return Encoder()


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def parse(raw, *, details=False):
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    headers = tuple(
        str(msg.get(k, "")) for k in ("Message-ID", "From", "To", "Date", "Subject")
    )
    part = msg.get_body(preferencelist=("plain", "html"))
    body = ""
    if part is not None:
        try:
            body = part.get_content()
        except LookupError:
            body = part.get_payload(decode=True).decode("utf-8", "replace")
        if part.get_content_type() == "text/html":
            parser = VisibleText()
            parser.feed(body)
            parser.close()
            body = " ".join(parser.parts)
    text = " ".join(body.split())
    if details:
        attached = any(p.is_attachment() or p.get_filename() for p in msg.walk())
        references = re.findall(
            r"<[^<>]+>", str(msg.get("References") or msg.get("In-Reply-To") or "")
        )
        return headers, text, attached, references[0] if references else headers[0]
    return headers, text


def messages(path):
    if path.is_dir():
        for file in path.rglob("*"):
            if (
                file.is_file()
                and not file.is_symlink()
                and (
                    file.suffix.lower() == ".eml" or file.parent.name in ("cur", "new")
                )
            ):
                yield str(file), file.read_bytes()
    elif path.suffix.lower() == ".eml":
        yield str(path), path.read_bytes()
    else:
        with closing(mailbox.mbox(str(path), create=False)) as box:
            for key in box.iterkeys():
                yield f"{path}#{key}", box.get_bytes(key)


SCHEMA = """
CREATE TABLE IF NOT EXISTS mail(
    id INTEGER PRIMARY KEY, digest TEXT UNIQUE, source TEXT, message_id TEXT,
    sender TEXT, recipient TEXT, date TEXT, subject TEXT);
CREATE INDEX IF NOT EXISTS mail_message_id ON mail(message_id);
CREATE TABLE IF NOT EXISTS mail_features(digest TEXT PRIMARY KEY, attached INTEGER, thread_root TEXT);
CREATE TABLE IF NOT EXISTS chunks(
    id INTEGER PRIMARY KEY, mail_id INTEGER REFERENCES mail(id), text TEXT, vector BLOB);
CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(subject, sender, recipient, body, content='');
"""


def index_documents(db, encoder, documents, *, checkpoint=128, refresh=False):
    """Index normalized documents, never MIME or credentials. None denotes a skip."""
    verify_profile(db, encoder.profile, writing=True)
    db.executescript(SCHEMA)
    added = skipped = 0
    pending = []

    def flush():
        if not pending:
            return
        vectors = encoder.embed([p[-1] for p in pending])
        if (
            vectors.shape != (len(pending), encoder.profile.dimensions)
            or vectors.dtype != np.float32
        ):
            raise ValueError("Encoder output does not match the index profile")
        if not np.allclose(np.linalg.norm(vectors, axis=1), 1, atol=0.001):
            raise ValueError("Invalid normalized embedding")
        vectors = vectors.astype("<f2")
        for (mid, headers, text, _), vec in zip(pending, vectors, strict=True):
            cid = db.execute(
                "INSERT INTO chunks(mail_id,text,vector) VALUES(?,?,?)",
                (mid, text, vec.tobytes()),
            ).lastrowid
            db.execute(
                "INSERT INTO terms(rowid,subject,sender,recipient,body) VALUES(?,?,?,?,?)",
                (cid, headers[4], headers[1], headers[2], text),
            )
        pending.clear()

    with db:
        for position, doc in enumerate(documents, 1):
            if doc is None:
                skipped += 1
            else:
                headers = doc.headers
                if refresh:
                    mid = db.execute(
                        "SELECT id FROM mail WHERE digest=?", (doc.digest,)
                    ).fetchone()[0]
                    # Contentless FTS5 needs the exact values supplied at insertion.
                    db.execute(
                        """INSERT INTO terms(terms,rowid,subject,sender,recipient,body)
                        SELECT 'delete',id,?,?,?,text FROM chunks WHERE mail_id=?""",
                        (headers[4], headers[1], headers[2], mid),
                    )
                    db.execute("DELETE FROM chunks WHERE mail_id=?", (mid,))
                else:
                    mid = db.execute(
                        "INSERT INTO mail VALUES(NULL,?,?,?,?,?,?,?)",
                        (doc.digest, doc.source, *headers),
                    ).lastrowid
                texts = (
                    doc.passages
                    if doc.body is None
                    else (
                        f"{headers[4]}\n{headers[1]}\n{doc.body}".strip() or "(empty)",
                    )
                )
                produced = False
                for text in texts:
                    for excerpt, ids in encoder.chunks(text):
                        produced = True
                        pending.append((mid, headers, excerpt, ids))
                        if len(pending) == getattr(encoder, "batch_size", 32):
                            flush()
                if not produced:
                    raise ValueError("Empty document encoding")
                added += 1
            if position % checkpoint == 0:
                flush()
                db.commit()  # Release the writer lock even on duplicate-only batches.
        flush()
    return {"added": added, "skipped": skipped}


def ingest(db, encoder, records, *, rejected=None, checkpoint=128, recovered=None):
    def incoming():
        archive_store.attach(db)
        for source, raw in records:
            digest = hashlib.sha256(raw).hexdigest()
            # Serialize duplicate checks with a concurrent Gmail or Takeout writer.
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            known = db.execute(
                """SELECT m.digest,m.source,f.digest FROM archive.originals a JOIN main.mail m
                    ON m.digest=a.digest LEFT JOIN mail_features f ON f.digest=m.digest WHERE a.raw_digest=?""",
                (digest,),
            ).fetchone()
            if known and known[2]:
                yield None
                continue
            try:
                headers, body, attached, thread_root = parse(raw, details=True)
            except (ValueError, TypeError, UnicodeError, IndexError):
                print("Skipped an unparseable message", file=sys.stderr)
                if rejected is not None:
                    rejected.add(source)
                yield None
                continue
            existing = (
                known[:2] if known else archive_store.match(db, digest, source, headers)
            )
            key, original_source = existing or (digest, source)
            saved = archive_store.retain(
                db, key, original_source, headers, body, source, digest, raw
            )
            db.execute(
                "INSERT OR IGNORE INTO mail_features VALUES(?,?,?)",
                (key, attached, thread_root),
            )
            if existing and saved:
                db.execute(
                    "INSERT OR IGNORE INTO archive.pending_refresh VALUES(?)", (key,)
                )
                if recovered is not None:
                    recovered.add(key)
            if not existing:
                from mailrag.search.preparation import prepare

                body = prepare(db, key, body, raw)
            # Only explicit reconciliation may replace existing passage vectors.
            yield (
                None if existing else archive_store.Document(key, source, headers, body)
            )

    return index_documents(db, encoder, incoming(), checkpoint=checkpoint)


def promote_reference(db, text, ids, scores):
    # One unambiguous identifier, even if repeated in overlapping passages.
    keys = [
        w
        for w in re.findall(r"\w+", text)
        if any(c.isalpha() for c in w) and sum(c.isdigit() for c in w) >= 4
    ]
    if len(keys) != 1:
        return
    rows = db.execute(
        "SELECT c.mail_id,c.id FROM terms JOIN chunks c ON c.id=terms.rowid WHERE terms MATCH ?",
        (f'"{keys[0]}"',),
    )
    found = []
    parent = None
    with closing(rows):
        for mid, cid in rows:
            if parent is not None and mid != parent:
                return
            parent = mid
            pos = np.searchsorted(ids, cid)
            if pos < len(ids) and ids[pos] == cid:
                found.append(pos)
    if found:
        scores[found] += 3


class Search:
    def __init__(self, db, encoder):
        self.db, self.encoder = db, encoder
        verify_profile(db, encoder.profile)
        n = db.execute("SELECT count(*) FROM chunks").fetchone()[0]
        self.vectors = np.empty((n, encoder.profile.dimensions), dtype="<f2")
        self.ids = np.empty(n, dtype=np.int64)
        self.parents = np.empty(n, dtype=np.int64)
        for i, (cid, mid, blob) in enumerate(
            db.execute("SELECT id,mail_id,vector FROM chunks ORDER BY id")
        ):
            self.ids[i], self.parents[i] = cid, mid
            if len(blob) != self.vectors.strides[0]:
                raise ValueError("Unexpected vector size")
            self.vectors[i] = np.frombuffer(blob, dtype=self.vectors.dtype)
        self.scale = vector_scan.scales(self.vectors)

    def query(self, query, k=5, *, reader_links=False, question=None, neighbors=None):
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            raise ValueError("Expected a nonempty query up to 2000 characters")
        if type(k) is not int or not 1 <= k <= 100:
            raise ValueError("k must be between 1 and 100")
        parsed = Query(query)
        if parsed.text or neighbors is not None:
            if question is None:
                question = self.encoder.query_vector(parsed.text)
            scores = vector_scan.search(self.vectors, self.scale, question)
        else:
            scores = np.zeros(len(self.ids), dtype=np.float32)
        promote_reference(self.db, parsed.text, self.ids, scores)
        # Chunks are contiguous per message. Keep only its best passage.
        if not len(scores):
            return []
        if neighbors is not None:
            excluded, linked = neighbors
            if linked:
                scores[np.isin(self.parents, list(linked))] += 3
            if excluded is not None:
                scores[self.parents == excluded] = -np.inf
        parsed.restrict_passages(self.db, self.ids, scores)
        starts = np.r_[0, np.flatnonzero(np.diff(self.parents)) + 1]
        best = np.maximum.reduceat(scores, starts)
        top, sizes = parsed.rank(self.db, self.parents[starts], best, k)
        results = []
        for j in top:
            start = starts[j]
            end = starts[j + 1] if j + 1 < len(starts) else len(scores)
            i = start + scores[start:end].argmax()
            row = self.db.execute(
                """SELECT message_id,source,sender,recipient,date,subject,text AS excerpt,digest,chunks.id
                FROM chunks JOIN mail ON mail.id=chunks.mail_id WHERE chunks.id=?""",
                (int(self.ids[i]),),
            )
            columns = row.description if reader_links else row.description[:-2]
            results.append(
                dict(
                    zip([d[0] for d in columns], row.fetchone(), strict=reader_links),
                    score=round(float(scores[i]), 5),
                    **({"thread_matches": sizes[j]} if sizes else {}),
                )
            )
            if reader_links and parsed.text and end - start > 1:
                nearby = []
                seen = {results[-1]["excerpt"]}
                for other in np.argsort(-scores[start:end])[:6] + start:
                    if other == i or not np.isfinite(scores[other]):
                        continue
                    cid = int(self.ids[other])
                    excerpt = self.db.execute(
                        "SELECT text FROM chunks WHERE id=?", (cid,)
                    ).fetchone()[0]
                    if excerpt not in seen:
                        nearby.append({"id": cid, "excerpt": excerpt})
                        seen.add(excerpt)
                    if len(nearby) == 2:
                        break
                results[-1]["nearby"] = nearby
        return results
