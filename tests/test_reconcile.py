import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mailrag.jobs import Cancelled, Job, control, snapshot
from mailrag.mail.takeout import enable, reconcile, refresh_pending
from mailrag.search.core import Search, ingest
from mailrag.search.index_profile import Q8
from tests.fixtures import Encoder
from tests.test_takeout import ARCHIVE, RAW, SEP


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = sqlite3.connect(self.root / "index.sqlite")
        self.addCleanup(self.db.close)
        self.encoder = Encoder(Q8)
        ingest(
            self.db,
            self.encoder,
            [("gmail:1", RAW.replace(b"From Paris to Rome", b"Obsoleteword"))],
        )
        with self.db:
            self.db.execute("DELETE FROM archive.originals")
            self.db.execute("DELETE FROM mail_features")
        self.db.execute("CREATE TABLE gmail_seen(id TEXT PRIMARY KEY)")
        with self.db:
            self.db.execute("INSERT INTO gmail_seen VALUES('1')")

    def run_file(self, data):
        with tempfile.TemporaryFile() as stream:
            stream.write(data)
            stream.seek(0)
            with Job(self.root, stream) as job:
                reconcile(self.db, self.encoder, stream, "fake", job)
        return snapshot(self.root)

    def test_recovery_and_idempotence(self):
        data = (
            ARCHIVE
            + SEP
            + RAW.replace(b"<test@", b"<new@").replace(b"Paris", b"Berlin")
        )
        result = self.run_file(data)
        self.assertEqual(
            (result["added"], result["recovered"], result["refreshed"]), (1, 1, 1)
        )
        self.assertEqual(result["percent"], 100)
        self.assertEqual(result["phase"], "Complete")
        self.assertEqual(
            self.db.execute("SELECT id FROM gmail_seen").fetchall(), [("1",)]
        )
        self.assertEqual(
            self.db.execute(
                "SELECT rowid FROM terms WHERE terms MATCH 'Obsoleteword'"
            ).fetchall(),
            [],
        )
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM terms WHERE terms MATCH 'Paris'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            Search(self.db, self.encoder).query("Paris")[0]["source"], "gmail:1"
        )
        self.encoder.inputs.clear()
        self.assertEqual(self.run_file(data)["duplicates"], 2)
        self.assertEqual(self.encoder.inputs, [])

    def test_refresh_failure_keeps_passages_and_queue(self):
        with (
            patch.object(self.encoder, "embed", side_effect=RuntimeError("synthetic")),
            self.assertRaises(RuntimeError),
        ):
            self.run_file(ARCHIVE)
        self.assertEqual(snapshot(self.root)["phase"], "Failed")
        self.assertIn(
            "Obsoleteword",
            Search(self.db, self.encoder).query("Obsoleteword")[0]["excerpt"],
        )
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM archive.pending_refresh").fetchone()[
                0
            ],
            1,
        )
        self.assertEqual(refresh_pending(self.db, self.encoder), 1)
        self.assertEqual(refresh_pending(self.db, self.encoder), 0)
        self.assertIn(
            "Paris", Search(self.db, self.encoder).query("Paris")[0]["excerpt"]
        )

    def test_pause_and_cancel(self):
        with (
            tempfile.TemporaryFile() as stream,
            self.assertRaises(Cancelled),
            Job(self.root, stream) as job,
        ):
            control(self.root, "pause")

            def wake(_):
                self.assertEqual(snapshot(self.root)["phase"], "Paused")
                control(self.root, "resume")

            with patch("mailrag.jobs.time.sleep", side_effect=wake):
                job.checkpoint("Importing")
            control(self.root, "cancel")
            job.checkpoint("Importing")
        self.assertEqual(snapshot(self.root)["phase"], "Cancelled")

    def test_earlier_export_can_only_widen_window(self):
        cursor = self.root / "cursor"
        cursor.write_text(json.dumps({"account": "test", "start": "old"}))
        enable(cursor, 200000, "1970-01-02")
        enable(cursor, 300000, "1970-01-03")
        self.assertEqual(json.loads(cursor.read_text())["takeout_since"], 86400 - 3600)
        with self.assertRaises(ValueError):
            enable(cursor, 200000, "2050-01-01")
