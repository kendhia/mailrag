import sqlite3
import unittest
from email.message import EmailMessage
from unittest.mock import patch

from mailrag.search.core import Search, ingest
from mailrag.search.index_profile import Q8
from tests.fixtures import Fake


def message(number):
    msg = EmailMessage()
    msg["From"] = (
        "Alex Smith <alex@example.org>" if number != 2 else "Ali <ali@example.org>"
    )
    msg["To"] = "Jo <jo@example.org>"
    msg["Message-ID"] = f"<m{number}@example.org>"
    if number == 2:
        msg["References"] = "<m1@example.org>"
        msg["In-Reply-To"] = "<m1@example.org>"
    if number != 3:
        msg["Date"] = f"{number} Jan 2025 23:45:00 -0200"
    msg.set_content(
        "Train tickets: réservation confirmée"
        if number == 1
        else "Train fare and tickets"
    )
    if number == 1:
        msg.add_attachment(
            b"no index", maintype="application", subtype="pdf", filename="ticket.pdf"
        )
    return str(number), msg.as_bytes()


class FilterTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.encoder = Fake(Q8)
        ingest(self.db, self.encoder, map(message, [1, 2, 3]))
        self.search = Search(self.db, self.encoder)

    def results(self, q):
        return [r["source"] for r in self.search.query(q)]

    def test_operators_and_quoted_phrases(self):
        with patch.object(
            self.encoder, "query_vector", wraps=self.encoder.query_vector
        ) as vector:
            self.assertEqual(
                self.results(
                    'from:"Alex Smith" to:jo after:2025-01-02 before:2025-01-03 "TRAIN tickets"'
                ),
                ["1"],
            )
            vector.assert_called_once_with("TRAIN tickets")
        self.assertEqual(self.results('"RÉSERVATION CONFIRMÉE"'), ["1"])
        self.assertEqual(self.results('"never appears"'), [])
        self.assertEqual(self.results("from:%"), [])
        self.assertEqual(self.results('from:ali "train tickets"'), [])

    def test_sort_dates_attachment_and_threads(self):
        self.assertEqual(self.results("sort:newest"), ["2", "1", "3"])
        self.assertEqual(self.results("sort:oldest"), ["1", "2", "3"])
        self.assertEqual(self.results("before:2025-01-02"), [])
        self.assertEqual(self.results("has:attachment"), ["1"])
        self.assertEqual(self.results("has:no-attachment"), ["2", "3"])
        grouped = self.search.query("group:thread sort:newest")
        self.assertEqual([r["thread_matches"] for r in grouped], [2, 1])
        self.db.execute("DROP TABLE mail_features")
        self.assertEqual(self.results("has:no-attachment"), [])
        self.assertEqual(self.results("has:unknown"), ["2", "1", "3"])

    def test_invalid_filters(self):
        for q in (
            "from:",
            "after:2025-02-30",
            "sort:price",
            "has:pdf",
            '"unclosed',
            "after:2025-02-01 before:2024-01-01",
        ):
            with self.subTest(q=q), self.assertRaises(ValueError):
                self.search.query(q)
