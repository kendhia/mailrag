import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import numpy as np

from mailrag.mail import archive_store as archive
from mailrag.mail.gmail import Gmail
from mailrag.search.core import SCHEMA, Search, index_documents, ingest, parse
from mailrag.search.index_profile import Q8

RAW = b"Message-ID: <a@example.org>\nFrom: a@example.org\nSubject: Train\n\nLeave at noon."
EXPORT = b"X-Gmail-Labels: Inbox\n" + RAW


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = Path(tmp.name) / "index.sqlite"
        self.store = archive.archive_path(self.index)
        self.encoder = Mock(profile=Q8)
        self.encoder.chunks.return_value = [("new passage", [1, 2])]
        self.encoder.embed.return_value = np.eye(1, 768, dtype=np.float32)

    def incomplete(self):
        # Synthetic incomplete file. No indexing calls, downloads, or model needed.
        with closing(sqlite3.connect(self.index)) as db, db:
            db.executescript(SCHEMA)
            from mailrag.search.index_profile import verify_profile

            verify_profile(db, Q8, writing=True)
            db.execute(
                "INSERT INTO mail VALUES(1,?,?,?,?,?,?,?)",
                (hashlib.sha256(RAW).hexdigest(), "gmail:a", *parse(RAW)[0]),
            )
            for passage in ("Leave at", "at noon."):
                db.execute(
                    "INSERT INTO chunks(mail_id,text,vector) VALUES(1,?,?)",
                    (passage, np.eye(1, 768, dtype="<f2").tobytes()),
                )
            db.execute("CREATE TABLE gmail_seen(id TEXT PRIMARY KEY)")
            db.execute("INSERT INTO gmail_seen VALUES('a')")

    def test_incomplete_read_and_recovery_never_change_index(self):
        self.incomplete()
        before = self.index.read_bytes()
        (missing,) = archive.documents(self.index)
        self.assertIsNone(missing.body)
        self.assertEqual(missing.passages, ("Leave at", "at noon."))
        self.assertFalse(self.store.exists())
        with closing(sqlite3.connect(self.index)) as db:
            Search(db, self.encoder)
        stats = archive.recover(
            self.index,
            [
                ("takeout:1", EXPORT),
                ("takeout:2", EXPORT),
                ("takeout:3", EXPORT.replace(b"<a@", b"<b@")),
            ],
            parse,
        )
        self.assertEqual(
            stats, {"recovered": 1, "unmatched": 1, "invalid": 0, "present": 1}
        )
        self.assertEqual(self.index.read_bytes(), before)
        (saved,) = archive.documents(self.index)
        self.assertEqual(saved.digest, missing.digest)
        self.assertEqual(saved.body, "Leave at noon.")
        with closing(sqlite3.connect(self.store)) as store:
            self.assertEqual(
                store.execute("SELECT source,raw_source,raw FROM originals").fetchone(),
                ("gmail:a", "takeout:1", EXPORT),
            )
        self.encoder.embed.assert_not_called()

    def test_normal_ingestion_archives_only_new_and_replayed_sources(self):
        self.incomplete()
        with closing(sqlite3.connect(self.index)) as db:
            original = db.execute("SELECT * FROM chunks").fetchall()
            new = RAW.replace(b"<a@", b"<b@")
            self.assertEqual(
                ingest(db, self.encoder, [("gmail:b", new)]), {"added": 1, "skipped": 0}
            )
            self.assertEqual(len(list(archive.documents(self.index))), 2)
            self.assertEqual(
                ingest(db, self.encoder, [("takeout:1", EXPORT), ("gmail:b", new)]),
                {"added": 0, "skipped": 2},
            )
            self.assertEqual(
                db.execute("SELECT * FROM chunks WHERE mail_id=1").fetchall(), original
            )
            self.assertEqual(
                db.execute("SELECT * FROM gmail_seen").fetchall(), [("a",)]
            )
        self.encoder.embed.assert_called_once()
        self.assertEqual(self.store.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o600)
        self.assertEqual(Gmail(self.index).snapshot()["originals"], 2)
        self.index.rename(self.index.with_suffix(".detached"))
        self.assertEqual(len(list(archive.documents(self.index))), 2)

    def test_future_target_uses_its_own_dimensions_and_never_writes_incomplete(self):
        self.incomplete()
        before = self.index.read_bytes()
        profile = replace(Q8, model="synthetic", dimensions=3)
        target = profile.candidate_path(self.index)
        target.parent.mkdir(mode=0o700)
        fake = Mock(profile=profile)
        fake.chunks.side_effect = lambda text: [(text, [1])]
        fake.embed.return_value = np.eye(2, 3, dtype=np.float32)
        with closing(sqlite3.connect(target)) as db:
            index_documents(db, fake, archive.documents(self.index))
            self.assertEqual(Search(db, fake).vectors.shape, (2, 3))
            with self.assertRaises(ValueError):
                Search(db, self.encoder)
        self.assertEqual(self.index.read_bytes(), before)
        self.assertFalse(self.store.exists())

    def test_recovery_refuses_ambiguous_matches(self):
        self.incomplete()
        with closing(sqlite3.connect(self.index)) as db, db:
            db.execute(
                "INSERT INTO mail VALUES(2,?,?,?,?,?,?,?)",
                ("other", "gmail:b", *parse(RAW)[0]),
            )
        stats = archive.recover(self.index, [("takeout:1", EXPORT)], parse)
        self.assertEqual(stats["unmatched"], 1)
        self.assertEqual(Gmail(self.index).snapshot()["originals"], 0)

    def test_failed_batch_rolls_back_both_files(self):
        self.encoder.embed.side_effect = RuntimeError("simulated inference failure")
        with closing(sqlite3.connect(self.index)) as db:
            with self.assertRaises(RuntimeError):
                ingest(db, self.encoder, [("gmail:a", RAW)])
            for table in ("mail", "chunks", "archive.originals"):
                self.assertEqual(
                    db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0
                )

    def test_reject_incompatible_profiles_even_at_same_dimensions(self):
        self.incomplete()
        other = replace(Q8, revision="different")
        self.assertNotEqual(
            Q8.candidate_path(self.index), other.candidate_path(self.index)
        )
        with closing(sqlite3.connect(self.index)) as db:
            for _ in range(2):
                with self.assertRaises(ValueError):
                    Search(db, Mock(profile=other))
                with self.assertRaises(ValueError):
                    ingest(db, Mock(profile=other), [("gmail:a", RAW)])
                ingest(db, self.encoder, [("gmail:a", RAW)])
        self.encoder.embed.assert_not_called()

    def test_insecure_archive_directory_fails_closed(self):
        self.store.parent.mkdir()
        self.store.parent.chmod(0o755)
        with (
            closing(sqlite3.connect(self.index)) as db,
            self.assertRaises(PermissionError),
        ):
            ingest(db, self.encoder, [("gmail:a", RAW)])
        self.assertFalse(self.store.exists())
