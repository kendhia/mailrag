import mailbox
import sqlite3
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path

from mailrag.search import core as m


class Retrieval(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from tests.fixtures import Encoder

        cls.encoder = Encoder()

    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

    def test_semantic_and_incremental(self):
        records = [
            (
                "a",
                b"Subject: Travel\nMessage-ID: <a@example.org>\n\nFlight departure: noon.",
            ),
            ("b", b"Subject: Accounting\n\nInvoice ZXQ938 due Friday."),
        ]
        self.assertEqual(m.ingest(self.db, self.encoder, records)["added"], 2)
        self.assertEqual(m.ingest(self.db, self.encoder, records)["skipped"], 2)
        search = m.Search(self.db, self.encoder)
        hit = search.query("When does my plane leave?", 1)[0]
        self.assertEqual(hit["message_id"], "<a@example.org>")
        self.assertIn("noon", hit["excerpt"])
        self.assertEqual(search.query("ZXQ938")[0]["source"], "b")

    def test_mbox_long_message(self):
        msg = EmailMessage()
        msg.set_content("garden " * 550 + "Hotel reservation in Lisbon.")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mail.mbox"
            box = mailbox.mbox(str(path))
            box.add(msg)
            box.close()
            m.ingest(self.db, self.encoder, m.messages(path))
        hits = m.Search(self.db, self.encoder).query("Lisbon lodging")
        self.assertEqual(len(hits), 1)
        self.assertIn("Lisbon", hits[0]["excerpt"])

    def test_html_and_attachment(self):
        msg = EmailMessage()
        msg.set_content("<style>ignore</style><p>Hello</p>", subtype="html")
        msg.add_attachment("secret", filename="notes.txt")
        self.assertEqual(m.parse(msg.as_bytes())[1], "Hello")


if __name__ == "__main__":
    unittest.main()
