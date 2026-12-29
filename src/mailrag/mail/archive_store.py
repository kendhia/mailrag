"""Private source storage. Only ingestion processes open this database for writing."""

import hashlib
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path


@dataclass(frozen=True)
class Document:
    digest: str
    source: str
    headers: tuple[str, ...]
    body: str | None
    # Old passages overlap. Do not concatenate them into a fabricated original.
    passages: tuple[str, ...] = ()


def archive_path(index):
    return index.with_name(index.name + ".archive") / "sources.sqlite"


def _private_file(path):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    for item in (path.parent, path):
        if item.is_symlink():
            raise PermissionError("Unexpected link in archive path")
        if item.exists():
            info = item.stat()
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise PermissionError(
                    "Archive must be private to the importing account"
                )
    # SQLite can inherit the main database permissions for attached files.
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    os.close(fd)


def attach(db, index=None):
    """Attach beside the active index. Never call this from the search service."""
    files = {name: path for _, name, path in db.execute("PRAGMA database_list")}
    if "archive" in files:
        return
    filename = index or files["main"]
    target = ":memory:"
    if filename:
        path = archive_path(Path(filename))
        _private_file(path)
        target = str(path)
    db.execute("ATTACH DATABASE ? AS archive", (target,))
    db.execute(
        "CREATE TABLE IF NOT EXISTS archive.pending_refresh(digest TEXT PRIMARY KEY)"
    )
    db.execute("""CREATE TABLE IF NOT EXISTS archive.originals(
        digest TEXT PRIMARY KEY, source TEXT NOT NULL, message_id TEXT, sender TEXT,
        recipient TEXT, date TEXT, subject TEXT, body TEXT NOT NULL,
        raw_source TEXT NOT NULL, raw_digest TEXT NOT NULL UNIQUE, raw BLOB NOT NULL)""")


def retain(db, key, source, headers, body, raw_source, raw_digest, raw):
    """Keep the first available MIME copy and preserve both source identities."""
    return db.execute(
        """INSERT INTO archive.originals
        (digest,source,message_id,sender,recipient,date,subject,body,raw_source,raw_digest,raw)
        VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(digest) DO NOTHING""",
        (key, source, *headers, body, raw_source, raw_digest, raw),
    ).rowcount


def match(db, digest, source, headers, *, recovery=False):
    """Prefer exact bytes. Don't choose between ambiguous cross-source matches."""
    table = "existing.mail" if recovery else "main.mail"
    exact = db.execute(
        f"SELECT digest,source FROM {table} WHERE digest=?", (digest,)
    ).fetchone()
    if exact or not headers[0].strip() or not source.startswith(("takeout:", "gmail:")):
        return exact
    other = "gmail:*" if source.startswith("takeout:") else "takeout:*"
    rows = db.execute(
        f"""SELECT digest,source FROM {table} WHERE message_id=? AND sender=?
        AND recipient=? AND date=? AND subject=? AND source GLOB ? LIMIT 2""",
        (*headers, other),
    ).fetchall()
    return rows[0] if len(rows) == 1 else None


def recover(index, records, parse, *, checkpoint=16):
    """Retain matching originals only. The active database is opened read-only.

    No model, network, cursor updates or writes to the searchable index.
    """
    index = index.resolve(strict=True)
    counts = {"recovered": 0, "present": 0, "unmatched": 0, "invalid": 0}
    with closing(sqlite3.connect(":memory:", uri=True, timeout=120)) as db:
        db.execute("ATTACH DATABASE ? AS existing", (index.as_uri() + "?mode=ro",))
        attach(db, index)
        with db:
            for position, (source, raw) in enumerate(records):
                if position and position % checkpoint == 0:
                    db.commit()
                digest = hashlib.sha256(raw).hexdigest()
                if db.execute(
                    "SELECT 1 FROM archive.originals WHERE raw_digest=?", (digest,)
                ).fetchone():
                    counts["present"] += 1
                    continue
                try:
                    headers, body = parse(raw)
                except (ValueError, TypeError, UnicodeError, IndexError):
                    counts["invalid"] += 1
                    continue
                existing = match(db, digest, source, headers, recovery=True)
                if not existing:
                    counts["unmatched"] += 1
                    continue
                saved = retain(db, *existing, headers, body, source, digest, raw)
                if saved:
                    db.execute(
                        "INSERT OR IGNORE INTO archive.pending_refresh VALUES(?)",
                        (existing[0],),
                    )
                counts["recovered" if saved else "present"] += 1
    return counts


def documents(index):
    """Stream model-independent inputs, including old passage-only records.

    No model is loaded. The original index is optional for fully archived mail.
    """
    path = archive_path(index.resolve())
    with closing(sqlite3.connect(":memory:", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        if path.is_file():
            db.execute("ATTACH DATABASE ? AS archive", (path.as_uri() + "?mode=ro",))
            for key, source, *fields, body in db.execute("""SELECT digest,source,
                    message_id,sender,recipient,date,subject,body FROM archive.originals"""):
                yield Document(key, source, tuple(fields), body)
        if not index.is_file():
            if not path.is_file():
                raise FileNotFoundError(index)
            return
        db.execute(
            "ATTACH DATABASE ? AS existing", (index.resolve().as_uri() + "?mode=ro",)
        )
        missing = (
            "WHERE NOT EXISTS (SELECT 1 FROM archive.originals a WHERE a.digest=m.digest)"
            if path.is_file()
            else ""
        )
        rows = db.execute(f"""SELECT m.digest,m.source,m.message_id,m.sender,m.recipient,
            m.date,m.subject,c.text FROM existing.chunks c JOIN existing.mail m ON m.id=c.mail_id
            {missing} ORDER BY c.id""")
        for key, group in groupby(rows, key=lambda row: row[:7]):
            yield Document(
                key[0], key[1], key[2:], None, tuple(row[7] for row in group)
            )
