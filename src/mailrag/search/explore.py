"""Evidence navigation. Seed from stored vectors; never turn a result into a new prompt."""

import re

import numpy as np
from flask import abort, render_template, request
from markupsafe import Markup, escape

from mailrag.documents import document_web
from mailrag.documents.document_store import (
    catalog_path,
    identity,
    readonly,
    validate_vectors,
    vector_path,
)
from mailrag.search.filters import Query, sent_at


def emphasize(text, terms=""):
    if not terms:
        return escape(text)
    words = sorted(set(re.findall(r"\w{2,60}", terms)[:32]), key=len, reverse=True)
    if not words:
        return escape(text)
    pattern = re.compile(
        r"(?<!\w)(?:" + "|".join(map(re.escape, words)) + r")(?!\w)", re.IGNORECASE
    )
    pieces = []
    last = 0
    for match in pattern.finditer(text):
        pieces.extend(
            [
                escape(text[last : match.start()]),
                Markup("<mark>"),
                escape(match[0]),
                Markup("</mark>"),
            ]
        )
        last = match.end()
    pieces.append(escape(text[last:]))
    return Markup("").join(pieces)


def focus(search, key):
    query = request.form.get("q", "")
    if not query or len(query) > 2000:
        abort(400)
    text = Query(query).text
    if not text:
        abort(400)
    row = search.db.execute(
        """SELECT subject,sender,text,chunks.id FROM mail JOIN chunks ON mail.id=chunks.mail_id
       WHERE digest=? AND chunks.id=?""",
        (key, request.form.get("part", "")),
    ).fetchone()
    if not row:
        abort(404)
    passage = row[2].removeprefix(f"{row[0]}\n{row[1]}\n")
    sentences = [
        s.strip() for s in re.split(r"(?<=[.!?؟。])\s+|\n+", passage) if s.strip()
    ]
    candidates = sorted(
        range(len(sentences)),
        key=lambda i: len(
            set(sentences[i].casefold().split()) & set(text.casefold().split())
        ),
        reverse=True,
    )[:8]
    if not candidates:
        abort(404)
    question = search.encoder.query_vector(text)
    batch = [next(iter(search.encoder.chunks(sentences[i])))[1] for i in candidates]
    scores = np.concatenate(
        [
            search.encoder.embed(batch[i : i + 2]) @ question
            for i in range(0, len(batch), 2)
        ]
    )
    winner = candidates[int(scores.argmax())]
    facts = re.findall(
        r"\b(?:[A-Z]+[-/]?\d{3,}|\d+(?:[.,:/-]\d+)*(?:\s?(?:EUR|USD|TND|€|\$))?)(?!\w)",
        sentences[winner],
    )
    return render_template(
        "focus.html",
        sentences=sentences,
        winner=winner,
        facts=facts,
        terms=text,
        key=key,
        part=row[3],
        subject=row[0],
    )


def seed(search, index, kind, key, part):
    if kind == "mail":
        row = search.db.execute(
            "SELECT id,subject FROM mail WHERE digest=?", (key,)
        ).fetchone()
        if not row:
            abort(404)
        pos = np.flatnonzero(search.parents == row[0])
        if part:
            pos = pos[search.ids[pos] == part]
        if not len(pos):
            abort(404)
        return (
            search.vectors[pos[:12]].astype(np.float32).mean(axis=0),
            row[0],
            row[1],
            {key},
        )
    if kind != "document":
        abort(400)
    path = catalog_path(index)
    if not vector_path(path).is_file():
        raise ValueError("No document embeddings yet.")
    with readonly(path) as db, readonly(vector_path(path)) as vectors:
        validate_vectors(vectors, identity(db))
        copies = db.execute(
            "SELECT digest,name FROM links WHERE hash=?", (key,)
        ).fetchall()
        if not copies:
            abort(404)
        samples = []
        for (sid,) in db.execute(
            "SELECT id FROM sections WHERE hash=? AND (?=0 OR id=?) ORDER BY id LIMIT 12",
            (key, part, part),
        ):
            for (blob,) in vectors.execute(
                "SELECT vector FROM passages WHERE section=? ORDER BY position LIMIT 2",
                (sid,),
            ):
                if len(blob) != 1536:
                    raise ValueError("Invalid stored vector")
                samples.append(np.frombuffer(blob, dtype="<f2"))
        if not samples:
            raise ValueError("This file or section has not been embedded yet.")
        return (
            np.mean(samples, axis=0, dtype=np.float32),
            None,
            copies[0][1],
            {r[0] for r in copies},
        )


def connections(index, db, keys):
    reasons = {key: "Source email" for key in keys}
    files = set()
    path = catalog_path(index)
    if path.is_file():
        with readonly(path) as catalog:
            for key in keys:
                files.update(
                    r[0]
                    for r in catalog.execute(
                        "SELECT hash FROM links WHERE digest=?", (key,)
                    )
                )
            for digest in files:
                for (key,) in catalog.execute(
                    "SELECT digest FROM links WHERE hash=?", (digest,)
                ):
                    reasons.setdefault(key, "Same attachment")
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='mail_features'").fetchone():
        roots = {
            r[0]
            for key in keys
            for r in db.execute(
                "SELECT thread_root FROM mail_features WHERE digest=?", (key,)
            )
            if r[0]
        }
        if roots:
            for key, root in db.execute("SELECT digest,thread_root FROM mail_features"):
                if root in roots:
                    reasons.setdefault(key, "Conversation link")
    for key in sorted(keys)[:3]:
        rows = db.execute(
            "SELECT text FROM chunks JOIN mail ON mail.id=chunks.mail_id WHERE digest=? LIMIT 3",
            (key,),
        )
        refs = {
            t
            for (text,) in rows
            for t in re.findall(r"\w+", text)
            if any(c.isalpha() for c in t) and sum(c.isdigit() for c in t) >= 4
        }
        for ref in sorted(refs)[:3]:
            hits = db.execute(
                "SELECT DISTINCT digest FROM terms JOIN chunks ON chunks.id=terms.rowid JOIN mail ON mail.id=chunks.mail_id WHERE terms MATCH ? LIMIT 21",
                (f'"{ref}"',),
            ).fetchall()
            if len(hits) <= 20:
                for (link,) in hits:
                    reasons.setdefault(link, "Shared reference: " + ref[:60])
    linked = {
        mid
        for mid, digest in db.execute("SELECT id,digest FROM mail")
        if digest in reasons
    }
    return linked, reasons, files


def explore(search, index):
    key = request.form.get("key", "")
    kind = request.form.get("kind", "mail")
    mode = request.form.get("mode", "similar")
    if not re.fullmatch("[0-9a-f]{64}", key):
        abort(400)
    if mode == "focus":
        return focus(search, key)
    if mode not in ("similar", "related"):
        abort(400)
    title, hits, documents = discover(
        search, index, kind, key, document_web.number("part"), mode
    )
    return render_template(
        "explore.html",
        title=title,
        mode=mode,
        results=hits,
        files=documents,
        reader_enabled=True,
    )


def discover(search, index, kind, key, part, mode):
    vector, excluded, title, keys = seed(search, index, kind, key, part)
    norm = np.linalg.norm(vector)
    if not np.isfinite(norm) or norm < 1e-6:
        raise ValueError("No usable seed vector")
    vector /= norm
    linked, reasons, files = (
        connections(index, search.db, keys) if mode == "related" else (set(), {}, set())
    )
    hits = search.query(
        "sort:relevance",
        30 if mode == "related" else 10,
        reader_links=True,
        question=vector,
        neighbors=(excluded, linked),
    )
    if mode == "related":
        seed_row = search.db.execute(
            "SELECT sender,date FROM mail WHERE digest=?", (min(keys),)
        ).fetchone()
        for hit in hits:
            hit["connection"] = reasons.get(hit["digest"], "Similar content")
            if seed_row and hit["digest"] not in reasons:
                when, other = sent_at(seed_row[1]), sent_at(hit["date"])
                if seed_row[0] and hit["sender"] == seed_row[0]:
                    hit["connection"] += " · same sender"
                    hit["score"] += 0.03
                if when and other and abs((when - other).total_seconds()) <= 7 * 86400:
                    hit["connection"] += " · within a week"
                    hit["score"] += 0.02
        hits.sort(key=lambda hit: hit["score"], reverse=True)
    documents = []
    if catalog_path(index).is_file():
        with document_web.opened(index) as db:
            documents = document_web.results(
                db,
                index,
                Query("sort:relevance"),
                vector,
                neighbors=(key if kind == "document" else None, files),
            )[0]
    return title, hits[:10], documents
