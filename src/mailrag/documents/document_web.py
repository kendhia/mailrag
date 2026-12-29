"""Read-only document views and grouped search. No MIME or parser access."""

import re
import sqlite3
from contextlib import contextmanager
from threading import Lock

import numpy as np
from flask import abort, current_app, has_app_context, render_template, request

from mailrag.documents.document_store import (
    KINDS,
    STATES,
    catalog_path,
    identity,
    readonly,
    validate_vectors,
    vector_path,
)
from mailrag.inference import vector_scan
from mailrag.search.filters import Query, sent_at
from mailrag.search.library import bookmarks
from mailrag.search.query_rules import file_matches, headers

PAGE = 20
TEXT = 12000


@contextmanager
def opened(index):
    path = catalog_path(index)
    with readonly(path) as db:
        db.row_factory = sqlite3.Row
        db.execute("ATTACH DATABASE ? AS inbox", (index.as_uri() + "?mode=ro",))
        db.execute("BEGIN")
        identity(db)
        yield db


def lexical(db, text):
    terms = re.findall(r"\w+", text)[:32]
    if not terms:
        return {}
    expression = " AND ".join(f'"{term}"' for term in terms)
    rows = db.execute(
        """SELECT s.hash,s.id,snippet(words,0,'','',' … ',32) FROM words JOIN sections s ON s.id=words.rowid
          WHERE words MATCH ? ORDER BY rank""",
        (expression,),
    )
    hits = {}
    for digest, sid, snippet in rows:
        hits.setdefault(digest, (sid, snippet[:650]))
    return hits


def batches(vectors, question, cache=None):
    cursor = vectors.execute(
        "SELECT section,position,vector FROM passages ORDER BY section,position"
    )
    while batch := cursor.fetchmany(4096):
        if any(len(row[2]) != 1536 for row in batch):
            raise ValueError("Invalid document vector")
        rows = np.frombuffer(b"".join(row[2] for row in batch), dtype="<f2").reshape(
            len(batch), -1
        )
        loc = np.array([(r[0], r[1]) for r in batch], dtype=np.int64)
        scale = vector_scan.scales(rows)
        if cache is not None:
            cache.append((loc, rows, scale))
        yield loc, vector_scan.search(rows, scale, question)


class VectorCache:
    """One app, one model. Above the budget scan in blocks, never cache connections."""

    def __init__(self):
        self.lock = Lock()
        self.version = None
        self.blocks = []

    def scores(self, vectors, stamp, question):
        with self.lock:
            if self.version == stamp:
                for loc, rows, scale in self.blocks:
                    yield loc, vector_scan.search(rows, scale, question)
                return
            self.blocks = []
            self.version = None
            count = vectors.execute("SELECT count(*) FROM passages").fetchone()[0]
            if count * 1556 > 256 * 1024**2:
                yield from batches(vectors, question)
                return
            yield from batches(vectors, question, self.blocks)
            self.version = stamp


def semantic(db, catalog, question, permitted=None):
    # Only the best passage identifier per file survives.
    best = {}
    if question is None or not vector_path(catalog).is_file():
        return best
    with readonly(vector_path(catalog)) as vectors:
        vectors.execute("BEGIN")
        validate_vectors(vectors, identity(db))
        mapping = (
            permitted
            if permitted is not None
            else dict(db.execute("SELECT id,hash FROM sections"))
        )
        stat = vector_path(catalog).stat()
        stamp = (
            identity(db),
            stat.st_dev,
            stat.st_ino,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        )
        cache = (
            current_app.extensions.get("file_vectors") if has_app_context() else None
        )
        stream = (
            cache.scores(vectors, stamp, question)
            if cache
            else batches(vectors, question)
        )
        for locations, scores in stream:
            for (sid, pos), score in zip(locations.tolist(), scores, strict=True):
                key = mapping.get(sid)
                if key and (key not in best or score > best[key][0]):
                    best[key] = (float(score), sid, pos)
    return best


def allowed(row, filters):
    if filters.get("has", "attachment") != "attachment":
        return False
    if not headers(
        filters, row["sender"], row["recipient"], row["subject"]
    ) or not file_matches(filters, row["name"], row["size"]):
        return False
    if "after" in filters or "before" in filters:
        date = sent_at(row["date"])
        if (
            not date
            or ("after" in filters and date.date() < filters["after"])
            or ("before" in filters and date.date() >= filters["before"])
        ):
            return False
    return True


def results(
    db,
    index,
    parsed,
    question=None,
    *,
    kind="",
    state="",
    offset=0,
    limit=5,
    neighbors=None,
):
    text = parsed.text.casefold()
    literal = parsed.phrases
    f = parsed.filters
    if f.get("in") == "emails":
        return [], 0
    marked = bookmarks(index, "files") if "is" in f else None
    language_sections = None
    if "lang" in f:
        db.create_function("permitted", 1, parsed.matches)
        language_sections = {
            sid: key
            for sid, key in db.execute(
                "SELECT id,hash FROM sections WHERE permitted(text)"
            )
        }
    words = lexical(db, text) if not parsed.strict else {}
    if parsed.strict:
        db.create_function("literal", 1, parsed.matches)
        for key, sid, snippet in db.execute(
            "SELECT hash,id,substr(text,1,650) FROM sections WHERE literal(text)"
        ):
            words.setdefault(key, (sid, snippet))
    word_rank = {key: i for i, key in enumerate(words)}
    dense = (
        semantic(db, catalog_path(index), question, language_sections)
        if (text or neighbors is not None) and not parsed.strict
        else {}
    )
    refs = [
        w
        for w in re.findall(r"\w+", text)
        if any(c.isalpha() for c in w) and sum(c.isdigit() for c in w) >= 4
    ]
    exact = lexical(db, refs[0]) if len(refs) == 1 and not parsed.strict else {}
    if language_sections is not None:
        words = {
            key: item for key, item in words.items() if item[0] in language_sections
        }
        exact = {
            key: item for key, item in exact.items() if item[0] in language_sections
        }
        allowed_keys = set(language_sections.values())
    if len(exact) != 1:
        exact = {}
    order = f.get("sort", "relevance" if text else "newest")
    choices = {}
    for row in db.execute(
        """SELECT l.*,m.sender,m.recipient,m.subject,m.date,f.status,f.size,f.kind
        FROM links l JOIN inbox.mail m ON m.digest=l.digest JOIN files f ON f.hash=l.hash
        WHERE (?='' OR f.kind=?) AND (?='' OR f.status=?) ORDER BY l.rowid DESC""",
        (kind, kind, state, state),
    ):
        key = row["hash"]
        if neighbors is not None and (
            key == neighbors[0] or (key not in dense and key not in neighbors[1])
        ):
            continue
        if marked is not None and key not in marked:
            continue
        if language_sections is not None and key not in allowed_keys:
            continue
        name = row["name"].casefold()
        by_name = bool(text) and (
            parsed.expression.matches(name) if parsed.strict else text in name
        )
        if text and not (by_name or key in words or key in dense or key in exact):
            continue
        if not allowed(row, f):
            continue
        when = sent_at(row["date"]) if order != "relevance" else None
        date_rank = when.timestamp() * (-1 if order == "newest" else 1) if when else 0
        score = dense[key][0] if key in dense else -2
        if neighbors is not None and key in neighbors[1]:
            score += 5
        rank = (
            when is None,
            date_rank,
            not (by_name or key in exact),
            -score,
            word_rank.get(key, len(words)),
        )
        if key not in choices or rank < choices[key][0]:
            choices[key] = (rank, row)
    selected = sorted(choices, key=lambda key: choices[key][0])[offset : offset + limit]
    hits = []
    for key in selected:
        item = dict(choices[key][1])
        if neighbors is not None and key in neighbors[1]:
            item["connection"] = "Attached to a source email"
        item["copies"] = db.execute(
            "SELECT count(*) FROM links WHERE hash=?", (key,)
        ).fetchone()[0]
        if key in exact or (key in words and key not in dense):
            sid, excerpt = exact[key] if key in exact else words[key]
        elif key in dense:
            _, sid, pos = dense[key]
            with readonly(vector_path(catalog_path(index))) as vectors:
                validate_vectors(vectors, identity(db))
                excerpt = vectors.execute(
                    "SELECT text FROM passages WHERE section=? AND position=?",
                    (sid, pos),
                ).fetchone()[0]
        else:
            sid, excerpt = 0, ""
        if sid:
            label, ocr = db.execute(
                "SELECT label,ocr FROM sections WHERE id=? AND hash=?", (sid, key)
            ).fetchone()
            # Jump directly to the matching block in long plain text and DOCX sections.
            anchor = literal[0] if literal else excerpt.strip(" …")[:150]
            body = db.execute(
                "SELECT text FROM sections WHERE id=?", (sid,)
            ).fetchone()[0]
            pos = max(0, body.casefold().find(anchor.casefold()))
            if literal and pos > 300:
                excerpt = body[pos - 150 : pos + 500]
            item.update(
                label=label,
                ocr=ocr,
                section=sid,
                excerpt=excerpt,
                offset=max(0, pos - 200),
            )
        hits.append(item)
    return hits, len(choices)


def unified(index, query, question):
    if not catalog_path(index).is_file() or not query or len(query) > 2000:
        return [], None
    try:
        with opened(index) as db:
            parsed = Query(query)
            try:
                return results(db, index, parsed, question)[0], None
            except (sqlite3.Error, ValueError, OSError):
                if question is None:
                    raise
                return results(db, index, parsed)[
                    0
                ], "Document vectors unavailable. Showing keyword results."
    except (sqlite3.Error, ValueError, OSError):
        return [], "Document search is temporarily unavailable."


def number(key):
    value = request.form.get(key, "0")
    if not re.fullmatch(r"[0-9]{1,12}", value):
        abort(400)
    return int(value)


def detail(db):
    key = request.form.get("hash", "")
    if not re.fullmatch(r"[a-f0-9]{64}", key):
        abort(400)
    info = db.execute("SELECT * FROM files WHERE hash=?", (key,)).fetchone()
    if not info:
        abort(404)
    sid = number("section")
    if label := request.form.get("label"):
        place = db.execute(
            "SELECT id FROM sections WHERE hash=? AND label=?", (key, label)
        ).fetchone()
        if not place:
            abort(404)
        sid = place[0]
    page = number("page")
    offset = number("offset")
    sources = db.execute(
        """SELECT l.*,m.subject,m.sender,m.date FROM links l JOIN inbox.mail m USING(digest)
       WHERE hash=? ORDER BY l.rowid DESC LIMIT ? OFFSET ?""",
        (key, PAGE + 1, page * PAGE),
    ).fetchall()
    if not sources:
        abort(404)
    section = db.execute(
        """SELECT id,label,substr(text,?,?) AS body,length(text) AS size,ocr FROM sections WHERE hash=? AND (?=0 OR id=?) ORDER BY id LIMIT 1""",
        (offset + 1, TEXT, key, sid, sid),
    ).fetchone()
    if sid and not section:
        abort(404)
    prev = nxt = None
    if section:
        sid = section["id"]
        prev, nxt = db.execute(
            "SELECT max(id) FILTER(WHERE id<?),min(id) FILTER(WHERE id>?) FROM sections WHERE hash=?",
            (sid, sid, key),
        ).fetchone()
    return render_template(
        "document.html",
        info=info,
        sources=sources[:PAGE],
        more=len(sources) > PAGE,
        page=page,
        section=section,
        prev=prev,
        nxt=nxt,
        offset=offset,
        width=TEXT,
    )


def register(app, index):
    app.extensions["file_vectors"] = VectorCache()

    @app.route("/documents", methods=["GET", "POST"])
    @app.post("/document")
    def documents():
        path = catalog_path(index)
        if not path.is_file():
            if request.path == "/document":
                abort(404)
            return render_template("documents.html", empty=True)
        try:
            with opened(index) as db:
                if request.path == "/document":
                    return detail(db)
                query = request.form.get("q", "").strip()
                kind = request.form.get("kind", "")
                state = request.form.get("state", "")
                page = number("page")
                if (
                    len(query) > 2000
                    or kind not in ("", "other", *KINDS)
                    or state not in ("", *STATES)
                ):
                    abort(400)
                try:
                    parsed = Query(query)
                except ValueError as error:
                    return render_template("documents.html", problem=str(error)), 400
                items, total = results(
                    db,
                    index,
                    parsed,
                    kind=kind,
                    state=state,
                    offset=page * PAGE,
                    limit=PAGE,
                )
                stats = db.execute("""SELECT count(*) AS files,coalesce(sum(status='ready'),0) AS ready,
                    (SELECT count(*) FROM links) AS copies,(SELECT count(*) FROM scanned) AS scanned,
                    (SELECT count(*) FROM scanned WHERE status!='ok') AS skipped,
                    (SELECT count(*) FROM sections WHERE ocr) AS ocr FROM files""").fetchone()
                vectors = 0
                if vector_path(path).is_file():
                    try:
                        with readonly(vector_path(path)) as v:
                            validate_vectors(v, identity(db))
                            vectors = v.execute(
                                "SELECT count(*) FROM passages"
                            ).fetchone()[0]
                    except (sqlite3.Error, ValueError, OSError):
                        vectors = None
                return render_template(
                    "documents.html",
                    items=items,
                    total=total,
                    page=page,
                    more=(page + 1) * PAGE < total,
                    stats=stats,
                    vectors=vectors,
                    query=query,
                    kind=kind,
                    state=state,
                    kinds=(*KINDS, "other"),
                    states=STATES,
                )
        except (sqlite3.Error, ValueError, OSError):
            return render_template(
                "documents.html", problem="Document catalog unavailable. Retry shortly."
            ), 503
