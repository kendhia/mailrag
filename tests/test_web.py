import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from mailrag.search.core import ingest
from mailrag.web import create_app
from tests.fixtures import Encoder


class WebTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch

        self.enterContext(patch("mailrag.web.encoder_for", return_value=Encoder()))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "index.sqlite"
        self.client = create_app(
            self.path, "owner@example.org", "mail.test"
        ).test_client()
        self.local = "http://127.0.0.1:8791"

    def test_remote_identity(self):
        remote = "https://mail.test:8446"
        for login in ["", "other@example.org", "owner@example.org"]:
            result = self.client.get(
                "/docs", base_url=remote, headers={"Tailscale-User-Login": login}
            )
            self.assertEqual(
                result.status_code, 200 if login == "owner@example.org" else 403
            )

    def test_search_after_import(self):
        self.assertIn(b"Google Takeout", self.client.get("/", base_url=self.local).data)
        encoder = Encoder()
        for name in ["Lisbon", "Munich"]:
            with closing(sqlite3.connect(self.path)) as db:
                ingest(
                    db,
                    encoder,
                    [
                        (
                            "demo",
                            f"Subject: <script>{name}</script>\n\nHotel in {name}".encode(),
                        )
                    ],
                )
            response = self.client.post("/", base_url=self.local, data={"q": name})
            self.assertIn(f"Hotel in <mark>{name}</mark>".encode(), response.data)
            self.assertNotIn(b"<script>", response.data)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
