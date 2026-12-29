"""Offline, explicitly launched document jobs. Never write the mail index or MIME."""

import ctypes
import fcntl
import hashlib
import os
import sqlite3
import sys
from contextlib import closing
from email import policy
from email.parser import BytesParser
from itertools import islice
from pathlib import Path

import numpy as np

from mailrag.documents.document_extract import MAX_INPUT
from mailrag.documents.document_sandbox import sandbox
from mailrag.documents.document_store import (
    KINDS,
    catalog_path,
    create,
    identity,
    readonly,
    validate_vectors,
    vector_path,
)
from mailrag.inference.vector_scan import scales
from mailrag.mail.archive_store import archive_path
from mailrag.mail.reader_service import MAX_RAW, attachments, payload
from mailrag.search.index_profile import Q8


def describe(name, mime, data):
    if len(data) > MAX_INPUT:
        return "other", "oversize"
    ext = Path(name).suffix.lower().lstrip(".")
    if ext == "jpeg":
        ext = "jpg"
    if not ext:
        ext = {
            "text/plain": "txt",
            "application/pdf": "pdf",
            "image/jpeg": "jpg",
            "image/png": "png",
        }.get(mime)
    if ext not in KINDS:
        return "other", "unsupported"
    return ext, "pending" if data else "empty"


def parts(raw):
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    for i, part in enumerate(attachments(msg)):
        if i >= 512:
            raise ValueError
        name = str(part.get_filename() or f"attachment-{i + 1}")[:200]
        mime = part.get_content_type()[:128]
        data = payload(part)
        yield i, name, mime, data


def inventory(key, raw):
    rows = []
    status = "oversize" if raw is None else "ok"
    if raw is not None:
        try:
            for i, name, mime, data in parts(raw):
                kind, state = describe(name, mime, data)
                rows.append(
                    (
                        hashlib.sha256(data).hexdigest(),
                        len(data),
                        kind,
                        state,
                        i,
                        name,
                        mime,
                    )
                )
        except Exception:
            status = "failed"
            rows = []
    return key, status, rows


def register(db, records):
    # Keep raw MIME out of each checkpoint and release the archive before writing.
    with db:
        for key, status, rows in records:
            insert_links(db, key, rows)
            db.execute("INSERT INTO scanned VALUES(?,?)", (key, status))


def insert_links(db, key, rows):
    for digest, size, kind, state, i, name, mime in rows:
        db.execute(
            """INSERT INTO files VALUES(?,?,?,?) ON CONFLICT(hash) DO UPDATE SET
            kind=excluded.kind,status=excluded.status WHERE files.status='unsupported' AND excluded.status='pending' """,
            (digest, size, kind, state),
        )
        db.execute("INSERT INTO links VALUES(?,?,?,?,?)", (key, i, digest, name, mime))


def scan(db, archive):
    # A bounded key page, never an archive read transaction across processing.
    db.execute("ATTACH DATABASE ? AS src", (archive.as_uri() + "?mode=ro",))
    try:
        after = 0
        while rows := db.execute(
            """SELECT o.rowid,digest FROM src.originals o WHERE o.rowid>? AND NOT EXISTS
            (SELECT 1 FROM scanned s WHERE s.digest=o.digest) ORDER BY o.rowid LIMIT 64""",
            (after,),
        ).fetchall():
            records = []
            after = rows[-1][0]
            for _, key in rows:
                raw = db.execute(
                    "SELECT CASE WHEN length(raw)<=? THEN raw END FROM src.originals WHERE digest=?",
                    (MAX_RAW, key),
                ).fetchone()[0]
                records.append(inventory(key, raw))
            register(db, records)
    finally:
        db.execute("DETACH DATABASE src")


def retrieve(src, key, part, digest):
    raw = src.execute(
        "SELECT raw FROM originals WHERE digest=? AND length(raw)<=?", (key, MAX_RAW)
    ).fetchone()[0]
    for i, _, _, data in parts(raw):
        if part == i and hashlib.sha256(data).hexdigest() == digest:
            return data
    raise ValueError("Source mismatch")


def extract(db, archive, *, parser=sandbox, retry=False):
    states = "('failed','timeout')" if retry else "('pending')"
    after = ""
    with readonly(archive) as src:
        while rows := db.execute(
            f"""SELECT hash,kind FROM files WHERE status IN {states} AND hash>? ORDER BY hash LIMIT 128""",
            (after,),
        ).fetchall():
            for digest, kind in rows:
                key, part = db.execute(
                    "SELECT digest,part FROM links WHERE hash=? LIMIT 1", (digest,)
                ).fetchone()
                sections = []
                try:
                    sections = parser(retrieve(src, key, part, digest), kind)
                    state = "ready" if sections else "empty"
                except TimeoutError:
                    state = "timeout"
                except (ValueError, LookupError, RecursionError, TypeError):
                    state = "failed"
                with db:
                    for label, text, ocr in sections:
                        sid = db.execute(
                            "INSERT INTO sections(hash,label,text,ocr) VALUES(?,?,?,?)",
                            (digest, label, text, ocr),
                        ).lastrowid
                        db.execute(
                            "INSERT INTO words(rowid,text) VALUES(?,?)", (sid, text)
                        )
                    db.execute(
                        "UPDATE files SET status=? WHERE hash=?", (state, digest)
                    )
                after = digest


def embed(catalog, encoder):
    if encoder.profile != Q8:
        raise ValueError("Q8_0 required")
    with (
        readonly(catalog) as src,
        closing(sqlite3.connect(vector_path(catalog), timeout=30)) as dst,
    ):
        catalog_id = identity(src)
        with dst:
            dst.execute(
                "CREATE TABLE IF NOT EXISTS profile(catalog TEXT PRIMARY KEY,signature TEXT NOT NULL)"
            )
            dst.execute(
                "INSERT INTO profile SELECT ?,? WHERE NOT EXISTS(SELECT 1 FROM profile)",
                (catalog_id, Q8.signature),
            )
            validate_vectors(dst, catalog_id)
            dst.execute(
                "CREATE TABLE IF NOT EXISTS passages(section INTEGER,position INTEGER,text TEXT,vector BLOB NOT NULL,PRIMARY KEY(section,position))"
            )
        # Sections are append-only. A first unfinished section resumes at its next batch.
        last = dst.execute("SELECT coalesce(max(section),0) FROM passages").fetchone()[
            0
        ]
        while row := src.execute(
            "SELECT id,text FROM sections WHERE id>=? ORDER BY id LIMIT 1", (last,)
        ).fetchone():
            sid, text = row
            offset = dst.execute(
                "SELECT count(*) FROM passages WHERE section=?", (sid,)
            ).fetchone()[0]
            chunks = islice(encoder.chunks(text), offset, None)
            while batch := list(islice(chunks, 2)):
                vectors = encoder.embed([ids for _, ids in batch])
                if (
                    vectors.shape != (len(batch), Q8.dimensions)
                    or vectors.dtype != np.float32
                ):
                    raise ValueError("Unexpected embedding shape")
                stored = vectors.astype("<f2")
                scales(stored)
                with dst:
                    dst.executemany(
                        "INSERT INTO passages VALUES(?,?,?,?)",
                        [
                            (sid, offset + i, item[0], stored[i].tobytes())
                            for i, item in enumerate(batch)
                        ],
                    )
                offset += len(batch)
            last = sid + 1
        return dst.execute("SELECT count(*) FROM passages").fetchone()[0]


def run(mode, index):
    if mode in ("check", "extract", "retry"):
        if sandbox(b"", "check") != [["Check", "Ready", False]]:
            raise RuntimeError("Sandbox failed")
        if mode == "check":
            print("Document sandbox and OCR languages ready. No archive mounted.")
            return
    catalog = catalog_path(index)
    archive = archive_path(index)
    with (catalog.parent / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if mode == "embed":
            from mailrag.inference.q8 import Encoder

            print("Semantic passages:", embed(catalog, Encoder()))
            return
        if not os.statvfs(archive.parent).f_flag & os.ST_RDONLY:
            raise RuntimeError("Read-only originals required")
        with closing(sqlite3.connect(catalog, uri=True, timeout=30)) as db:
            create(db)
            if mode == "scan":
                scan(db, archive)
            elif mode in ("extract", "retry"):
                extract(db, archive, retry=mode == "retry")
            else:
                raise ValueError
            print(
                "Messages:",
                db.execute("SELECT count(*) FROM scanned").fetchone()[0],
                "Associations:",
                db.execute("SELECT count(*) FROM links").fetchone()[0],
            )
            for state, count in db.execute(
                "SELECT status,count(*) FROM files GROUP BY status"
            ):
                print(state, count)


if __name__ == "__main__":
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
        raise SystemExit("Cannot disable process dumps")
    try:
        run(sys.argv[1], Path("/var/lib/mailrag/index.sqlite"))
    except Exception:
        raise SystemExit("Document job stopped. Committed progress retained.") from None
