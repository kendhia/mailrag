"""Derived, disposable catalog. Attachments remain in immutable source MIME."""

import hashlib
import sqlite3
from contextlib import closing
from pathlib import Path

from mailrag.search.index_profile import Q8

CATALOG_VERSION = 1
KINDS = ("pdf", "docx", "pptx", "xlsx", "txt", "jpg", "png")
STATES = ("pending", "ready", "unsupported", "oversize", "empty", "failed", "timeout")


def catalog_path(index):
    return index.parent / "documents" / "catalog.sqlite"


def vector_path(catalog):
    fingerprint = hashlib.sha256(Q8.signature.encode()).hexdigest()
    return catalog.with_name(f"vectors-{fingerprint}.sqlite")


def readonly(path):
    db = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=3)
    db.execute("PRAGMA query_only=ON")
    return closing(db)


def create(db):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, CATALOG_VERSION):
        raise ValueError("Unsupported document catalog")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS catalog(identity TEXT PRIMARY KEY);
    INSERT INTO catalog SELECT lower(hex(randomblob(16))) WHERE NOT EXISTS(SELECT 1 FROM catalog);
    CREATE TABLE IF NOT EXISTS scanned(digest TEXT PRIMARY KEY, status TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS files(hash TEXT PRIMARY KEY, size INTEGER NOT NULL, kind TEXT NOT NULL, status TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS queue ON files(status);
    CREATE TABLE IF NOT EXISTS links(digest TEXT, part INTEGER, hash TEXT NOT NULL REFERENCES files(hash), name TEXT NOT NULL, mime TEXT NOT NULL, PRIMARY KEY(digest,part));
    CREATE INDEX IF NOT EXISTS copies ON links(hash);
    CREATE TABLE IF NOT EXISTS sections(id INTEGER PRIMARY KEY, hash TEXT NOT NULL REFERENCES files(hash), label TEXT NOT NULL, text TEXT NOT NULL, ocr INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS locations ON sections(hash,id);
    CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(text, content='sections', content_rowid='id');
    PRAGMA user_version=1;
    """)


def identity(db):
    if db.execute("PRAGMA user_version").fetchone()[0] != CATALOG_VERSION:
        raise ValueError("Unsupported document catalog")
    return db.execute("SELECT identity FROM catalog").fetchone()[0]


def validate_vectors(db, catalog_id):
    if db.execute("SELECT catalog, signature FROM profile").fetchall() != [
        (catalog_id, Q8.signature)
    ]:
        raise ValueError("Wrong catalog or document embedding profile")
