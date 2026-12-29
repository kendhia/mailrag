"""One per-vault vector cache shared by the browser and read-only integrations."""

import sqlite3
from contextlib import closing, contextmanager
from threading import Lock

from mailrag.search.index_profile import Q8, active_profile


class Retrieval:
    def __init__(self, path, encoder_factory, search_factory):
        self.path = path
        self.encoder_factory = encoder_factory
        self.search_factory = search_factory
        self.lock = Lock()
        self.encoder = self.search = self.version = None

    @contextmanager
    def snapshot(self):
        if not self.path.is_file():
            raise RuntimeError("Index unavailable")
        with (
            self.lock,
            closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db,
        ):
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            view = Snapshot(self, db)
            try:
                yield view
            finally:
                if self.search is not None:
                    self.search.db = None
                db.rollback()


class Snapshot:
    def __init__(self, cache, db):
        self.db = db
        self.cache = cache
        self.count = db.execute("SELECT count(*) FROM mail").fetchone()[0]
        self.passages = db.execute("SELECT count(*) FROM chunks").fetchone()[0]
        self.profile = active_profile(db)

    def encoder(self):
        c = self.cache
        if c.encoder is None or c.encoder.profile != self.profile:
            c.encoder = c.encoder_factory(self.db)
        return c.encoder

    def search(self):
        c = self.cache
        stat = c.path.stat()
        version = (stat.st_ino, stat.st_mtime_ns, self.passages, self.profile.signature)
        if c.version != version:
            c.search = c.search_factory(self.db, self.encoder())
            c.version = version
        c.search.db = self.db
        return c.search

    def question(self, parsed):
        if self.profile == Q8 and parsed and parsed.text:
            return self.encoder().query_vector(parsed.text)
        return None
