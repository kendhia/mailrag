import sqlite3
import tempfile
import unittest
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from mailrag.insights.analytics import Cache, load, summarize
from mailrag.insights.inventory import inventory
from mailrag.insights.mail_stats import inventory_path, language
from mailrag.mail.archive_store import archive_path
from mailrag.search.core import ingest
from mailrag.search.index_profile import Q8
from mailrag.vault import Gateway
from mailrag.web import create_app
from tests.fixtures import Fake


def sample(n):
    msg = EmailMessage()
    msg["Message-ID"] = f"<test{n}@example.org>"
    msg["From"] = "Team <Team@Example.org>" if n != 2 else "Other <other@example.net>"
    msg["To"] = "Reader <reader@example.net>"
    if n != 3:
        msg["Date"] = (
            "1 Mar 2024 00:45:00 +0100" if n != 2 else "15 Feb 2023 00:00:00 +0000"
        )
    msg["Subject"] = f"Your order #{n}" if n != 2 else "Votre commande"
    msg.set_content("private message body " + str(n))
    if n == 1:
        msg["List-Unsubscribe"] = "<https://example.org/secret>"
        for name in ("a.pdf", "b.pdf"):
            msg.add_attachment(
                b"confidential", maintype="application", subtype="pdf", filename=name
            )
    return f"gmail:{n}", msg.as_bytes()


class AnalyticsTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.index = Path(root.name) / "index.sqlite"
        self.add(1, 2, 3)
        self.gateway = Gateway()
        self.client = create_app(
            self.index, "owner", "node.test", password=b"test", gateway=self.gateway
        ).test_client()
        self.origin = "https://node.test:8446"
        self.headers = {"Origin": self.origin, "Tailscale-User-Login": "owner"}
        self.auth = ("mailrag", "test")
        status = patch.object(
            self.gateway,
            "dashboard",
            return_value={"index_mib": 1.5, "originals_mib": 23},
        )
        status.start()
        self.addCleanup(status.stop)

    def add(self, *numbers):
        with closing(sqlite3.connect(self.index)) as db:
            ingest(db, Fake(Q8), [sample(i) for i in numbers])

    def post(self, path, **data):
        return self.client.post(
            path, base_url=self.origin, headers=self.headers, auth=self.auth, data=data
        )

    def test_calendar_and_cache(self):
        cache = Cache()
        entries = cache.read(self.index)
        self.assertIs(entries, cache.read(self.index))
        totals = summarize(entries, "")
        self.assertEqual(totals["years"], {"2024": 1, "2023": 1, "Unknown": 1})
        self.assertEqual(totals["first"], "2023-02-15")
        self.assertEqual(totals["last"], "2024-02-29")
        self.assertEqual(totals["days"], 2)
        self.assertEqual(totals["groups"]["sender"]["team@example.org"], 2)
        self.assertEqual(totals["groups"]["domain"]["example.org"], 2)
        self.assertEqual(totals["months"][1][2][-1], ("2024-02-29", 1, 4))
        self.assertEqual(summarize(entries, "Unknown")["months"], [])
        self.assertEqual(summarize(entries, "2023")["total"], 1)
        self.add(4)
        self.assertEqual(len(cache.read(self.index)), 4)

    def test_inventory_incremental_and_separate(self):
        paths = (self.index, archive_path(self.index))
        before = [p.read_bytes() for p in paths]
        cache = Cache()
        self.assertEqual(summarize(cache.read(self.index), "")["scanned"], 0)
        target = inventory_path(self.index)
        target.parent.mkdir()
        self.assertEqual(inventory(self.index), (3, 0))
        self.assertEqual(inventory(self.index), (0, 0))
        self.assertEqual(before, [p.read_bytes() for p in paths])
        data = summarize(cache.read(self.index), "")
        self.assertEqual(data["scanned"], 3)
        self.assertEqual(data["counts"], {"PDF": 2})
        self.assertEqual(data["groups"]["files"]["PDF"], 1)
        self.assertEqual(data["sizes"]["PDF"], 24)
        self.assertEqual(data["listed"], 1)
        for secret in (
            b"confidential",
            b"private message body",
            b"example.org",
            b"a.pdf",
        ):
            self.assertNotIn(secret, target.read_bytes())
        self.add(4)
        self.assertEqual(inventory(self.index), (1, 0))
        result = self.post("/analytics")
        self.assertEqual(result.status_code, 200)
        self.assertIn(b"PDF", result.data)
        self.assertIn(b"24 B", result.data)
        self.assertIn(
            b"Your order #1",
            self.post("/analytics/messages", kind="files", value="PDF").data,
        )

    def test_authenticated_pages_and_drilldown(self):
        for url in ("/analytics", "/analytics/messages"):
            self.assertEqual(
                self.client.post(
                    url, base_url=self.origin, headers=self.headers
                ).status_code,
                401,
            )
            self.assertEqual(
                self.client.post(
                    url,
                    base_url=self.origin,
                    auth=self.auth,
                    headers={"Origin": self.origin},
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    url,
                    base_url=self.origin,
                    auth=self.auth,
                    headers={"Tailscale-User-Login": "owner"},
                ).status_code,
                403,
            )
        result = self.post("/analytics", year="2024")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        self.assertIn(b"team@example.org", result.data)
        for secret in (
            b"private message body",
            b"other@example.net",
            b"Your order #1",
            b"<script",
        ):
            self.assertNotIn(secret, result.data)
        for kind, value in [
            ("day", "2024-02-29"),
            ("month", "2024-02"),
            ("sender", "team@example.org"),
            ("attachment", "With attachments"),
            ("hint", "Likely English"),
        ]:
            result = self.post(
                "/analytics/messages", year="2024", kind=kind, value=value
            )
            self.assertIn(b"Your order #1", result.data)
            self.assertNotIn(b"Your order #3", result.data)
        self.assertEqual(
            self.post("/analytics/messages", kind="digest", value="test").status_code,
            400,
        )
        self.assertEqual(self.post("/analytics", year="invalid").status_code, 400)
        self.add(*range(4, 33))
        page = self.post(
            "/analytics/messages", kind="sender", value="team@example.org", page=1
        )
        self.assertIn(b"Page 2", page.data)
        self.assertIn(b"31 messages", page.data)

    def test_unknowns_and_missing_metadata(self):
        self.assertEqual(language("شكرا جزيلا على الطلب"), "Arabic script")
        self.assertEqual(language("Bonjour, votre commande"), "Likely French")
        self.assertEqual(language("Your order is ready"), "Likely English")
        self.assertEqual(language("2026"), "Other / uncertain")
        with closing(sqlite3.connect(self.index)) as db:
            db.execute("DROP TABLE mail_features")
        self.assertEqual(
            summarize(load(self.index), "")["groups"]["attachment"]["Unknown"], 3
        )
        self.index.unlink()
        self.assertIn(b"No indexed mail", self.post("/analytics").data)
