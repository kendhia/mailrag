import base64
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from mailrag.mail.gmail import Gmail, index_updates
from mailrag.mail.takeout import enable, import_archive, records
from mailrag.search.core import ingest
from tests.fixtures import Encoder
from tests.test_gmail import ACCOUNT, FakeGmail

SEP = b"From 12345@xxx Sat Dec 26 11:22:33 +0000 2026\n"
RAW = b"Message-ID: <test@example.org>\nFrom: a@example.org\nSubject: Trip\n\nFrom Paris to Rome\n"
ARCHIVE = SEP + b"X-Gmail-Labels: Inbox\n" + RAW


class TakeoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder = Encoder()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "index.sqlite"
        self.worker = Gmail(self.path)
        self.worker.token.touch()
        self.worker.cursor.write_text(
            json.dumps(
                {
                    "account": ACCOUNT,
                    "start": "2",
                    "page": "obsolete",
                    "full": True,
                    "processed": 50,
                }
            )
        )

    def run_sync(self, replies):
        session = FakeGmail(
            [
                (
                    "profile",
                    {
                        "emailAddress": ACCOUNT,
                        "historyId": "11",
                        "messagesTotal": 12345,
                    },
                ),
                *replies,
            ]
        )
        index_updates(
            self.path,
            session,
            self.encoder,
            json.loads(self.worker.cursor.read_text()),
            self.worker.report,
            self.worker.check,
        )
        return session.calls

    def test_boundary_preserved_on_repeat_and_expiry(self):
        enable(self.worker.cursor, 10000)
        enable(self.worker.cursor, 20000)
        for expired in (False, True):
            calls = self.run_sync(
                ([("history", 404)] if expired else [])
                + [("messages", {}), ("history", {"historyId": "12"})]
            )
            self.assertEqual(calls[-2][1]["q"], "after:6400")
            self.assertIsNone(calls[-2][1]["pageToken"])
            self.assertEqual(calls[-1][1]["startHistoryId"], "11")
            self.assertEqual(self.worker.snapshot()["takeout_since"], 6400)
        calls = self.run_sync([("history", {"historyId": "13"})])
        self.assertEqual(calls[1][1]["startHistoryId"], "12")

    def test_takeout_then_api_marks_seen(self):
        enable(self.worker.cursor, 10000)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                import_archive(db, self.encoder, io.BytesIO(ARCHIVE), "1"), (1, 0, 0)
            )
        self.run_sync(
            [
                ("messages", {"messages": [{"id": "abc"}]}),
                ("messages/abc", {"raw": base64.urlsafe_b64encode(RAW).decode()}),
                ("history", {"historyId": "12"}),
            ]
        )
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM mail").fetchone()[0], 1)
            self.assertEqual(
                db.execute("SELECT id FROM gmail_seen").fetchone()[0], "abc"
            )

    def test_api_first_and_repeat_import(self):
        data = (
            ARCHIVE + SEP + RAW.replace(b"<test@example.org>", b"<other@example.org>")
        )
        with closing(sqlite3.connect(self.path)) as db:
            ingest(db, self.encoder, [("gmail:abc", RAW)])
            self.assertEqual(
                import_archive(db, self.encoder, io.BytesIO(data), "2"), (1, 1, 0)
            )
            self.assertEqual(
                import_archive(db, self.encoder, io.BytesIO(data), "3"), (0, 2, 0)
            )
            self.assertEqual(db.execute("SELECT count(*) FROM mail").fetchone()[0], 2)

    def test_invalid_archive_rejected(self):
        with self.assertRaises(ValueError):
            list(records(io.BytesIO(b"PK-not-an-mbox"), "bad"))
