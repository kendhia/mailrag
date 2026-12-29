import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date
from pathlib import Path
from unittest.mock import patch

from mailrag.documents.document_store import catalog_path, create, readonly
from mailrag.documents.document_worker import embed, extract, scan
from mailrag.mail.archive_store import archive_path
from mailrag.mail.threads import blocks, conversation
from mailrag.search.core import Search, ingest
from mailrag.search.filters import Query
from mailrag.search.library import database
from mailrag.vault import Gateway
from mailrag.web import create_app
from tests.test_document_engine import Local, message, parser


class Syntax(unittest.TestCase):
    def test_calendar(self):
        today = date(2026, 3, 31)
        for phrase in ("last month", "le mois dernier", "الشهر الماضي", "للشهر الماضي"):
            q = Query("receipts " + phrase, today=today)
            self.assertEqual(q.text, "receipts")
            self.assertEqual(
                q.filters, {"after": date(2026, 2, 1), "before": date(2026, 3, 1)}
            )
            self.assertEqual(len(q.notices), 2)
        self.assertEqual(
            Query("newer:1m", today=today).filters["after"], date(2026, 2, 28)
        )
        self.assertEqual(
            Query("invoices last summer", today=today).filters["before"],
            date(2025, 9, 1),
        )
        self.assertEqual(
            Query("vacances l’année dernière", today=today).filters["after"],
            date(2025, 1, 1),
        )
        self.assertEqual(Query('"last month" "from:sales"').filters, {})
        self.assertEqual(
            Query("year:2025 month:2025-12").filters["before"], date(2026, 1, 1)
        )
        for text in (
            "year:9999",
            "month:2024-13",
            "older:zero",
            "larger:-1",
            "newer:0d",
            "in:mail",
            "is:deleted",
            "term OR",
            "a OR (b AND c",
            "year:2024 month:2025-01",
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                Query(text)

    def test_boolean(self):
        q = Query('(invoice OR "train ticket") AND paid AND filetype:pdf')
        self.assertEqual(q.filters, {"filetype": "pdf"})
        self.assertTrue(q.matches("paid for train ticket"))
        self.assertFalse(q.matches("Invoice pending"))
        self.assertFalse(q.matches("paid for ticket"))
        self.assertTrue(Query("a OR b AND c").matches("a"))
        self.assertFalse(Query("a OR b AND c").matches("b"))

    def test_quotes_require_evidence(self):
        known = "Original reservation information number ABC12345"
        text = "Reply\n> " + known + "\n> no copy\n"
        groups = blocks(text, known)
        self.assertEqual("".join(s for _, s in groups), text)
        self.assertEqual([fold for fold, _ in groups], [False, True, False])
        self.assertEqual(blocks(text, ""), [(False, text)])


class FictionalVault(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = Path(tmp.name) / "index.sqlite"
        self.encoder = Local()
        self.file = b"dentist invoice paid 250 USD"
        self.file_id = hashlib.sha256(self.file).hexdigest()
        rows = [
            ("a", message("alice", [("invoice.txt", self.file)])),
            ("b", message("bob", [("again.txt", self.file)])),
            ("c", message("carol", [("report.pdf", b"not a pdf")])),
        ]
        with closing(sqlite3.connect(self.index)) as db:
            ingest(db, self.encoder, rows)
            with db:
                db.execute(
                    "UPDATE mail SET subject='Payment received' WHERE source='a'"
                )
                db.execute(
                    "UPDATE chunks SET text='The invoice is paid. Your dentist is available. <script>never</script> MR80801' WHERE mail_id=1"
                )
                db.execute(
                    "UPDATE chunks SET text='Le paiement de votre facture MR80801' WHERE mail_id=2"
                )
                db.execute(
                    "UPDATE chunks SET text='موعد الحجز متاح اليوم' WHERE mail_id=3"
                )
            self.key = db.execute(
                "SELECT digest FROM mail WHERE source='a'"
            ).fetchone()[0]
            self.cid = db.execute(
                "SELECT id FROM chunks WHERE mail_id=1 LIMIT 1"
            ).fetchone()[0]
        catalog = catalog_path(self.index)
        catalog.parent.mkdir()
        with closing(sqlite3.connect(catalog, uri=True)) as db:
            create(db)
            scan(db, archive_path(self.index))
            extract(db, archive_path(self.index), parser=parser)
        embed(catalog, self.encoder)
        self.frozen = [
            path.read_bytes()
            for path in (self.index, catalog, archive_path(self.index))
        ]
        self.gw = Gateway()
        self.base = "http://127.0.0.1:8791"
        self.client = create_app(
            self.index, password=b"demo", gateway=self.gw
        ).test_client()
        for mock in (
            patch("mailrag.web.encoder_for", return_value=self.encoder),
            patch.object(self.gw, "snapshot", return_value={"connected": False}),
        ):
            mock.start()
            self.addCleanup(mock.stop)


class Retrieval(FictionalVault):
    def post(self, url, **data):
        return self.client.post(
            url,
            base_url=self.base,
            auth=("mailrag", "demo"),
            headers={"Origin": self.base},
            data=data,
        )

    def test_filters(self):
        with readonly(self.index) as db:
            search = Search(db, self.encoder)
            for text, expected in [
                ("subject:payment domain:example.org -from:bob", "a"),
                ("domain:ample.org", ""),
                ("year:2026 -subject:payment -from:bob", "c"),
                ("filetype:txt filename:invoice larger:3B", "a"),
                ("filename:again filetype:pdf", ""),
                ("lang:fr", "b"),
                ("lang:ar", "c"),
                ("lang:en", "a"),
                ("invoice AND paid", "a"),
                ("in:documents", ""),
            ]:
                with self.subTest(text=text):
                    self.assertEqual(
                        "".join(r["source"] for r in search.query(text)), expected
                    )
        result = self.post("/", q="in:documents (invoice OR receipt) AND filetype:txt")
        self.assertIn(b"Open document", result.data)
        self.assertNotIn(b"Read full email", result.data)
        self.assertNotIn(b"Open document", self.post("/", q="in:emails invoice").data)
        self.assertIn(b"UTC filters:", self.post("/", q="receipts last month").data)

    def test_library(self):
        for kind, key, part in [
            ("search", "last month invoice", 0),
            ("passage", self.key, self.cid),
            ("mail", self.key, 0),
            ("thread", self.key, 0),
            ("section", self.file_id, 1),
            ("document", self.file_id, 0),
        ]:
            for _ in range(2):
                self.assertEqual(
                    self.post(
                        "/library/save",
                        kind=kind,
                        key=key,
                        part=part,
                        folder="<b>Work</b>",
                    ).status_code,
                    303,
                )
        with readonly(database(self.index)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM items").fetchone()[0], 6)
        self.assertEqual(database(self.index).parent.stat().st_mode & 0o777, 0o700)
        page = self.post("/library")
        self.assertIn(b"&lt;b&gt;Work&lt;/b&gt;", page.data)
        self.assertNotIn(b"<script>never", page.data)
        self.assertIn(b"last month invoice", page.data)
        page = self.post("/", q="is:bookmarked")
        self.assertIn(b"Open document", page.data)
        self.assertIn(b"Payment received", page.data)
        self.assertEqual(page.data.count(b"Read full email"), 1)
        self.assertEqual(
            self.post("/library/move", id="1", folder="New").status_code, 303
        )
        self.assertIn(b"last month invoice", self.post("/library", folder="New").data)
        self.assertEqual(self.post("/library/remove", id="1").status_code, 303)
        self.assertNotIn(b"last month invoice", self.post("/library").data)
        self.assertEqual(
            self.frozen,
            [
                p.read_bytes()
                for p in (
                    self.index,
                    catalog_path(self.index),
                    archive_path(self.index),
                )
            ],
        )

    def test_reject_forged_bookmarks(self):
        self.assertEqual(
            self.client.get("/library", base_url=self.base).status_code, 401
        )
        self.assertEqual(
            self.client.post(
                "/library/save", base_url=self.base, auth=("mailrag", "demo")
            ).status_code,
            403,
        )
        self.assertEqual(
            self.post(
                "/library/save", kind="passage", key=self.key, part=999
            ).status_code,
            404,
        )
        self.assertEqual(
            self.post("/library/save", kind="search", key="year:wrong").status_code, 400
        )
        self.assertFalse(database(self.index).exists())

    def test_explore_and_focus(self):
        with patch.object(self.encoder, "embed", side_effect=AssertionError):
            related = self.post("/explore", mode="related", key=self.key)
            self.assertEqual(related.status_code, 200)
            self.assertIn(b"Same attachment", related.data)
            self.assertIn(b"Attached to a source email", related.data)
            similar = self.post("/explore", mode="similar", key=self.key)
            self.assertEqual(
                similar.data.count(b"Payment received"), 1
            )  # seed title only
            self.assertIn(b"Read full email", similar.data)
            files = self.post(
                "/explore", mode="related", kind="document", key=self.file_id
            )
            self.assertIn(b"Source email", files.data)
            self.assertNotIn(b"Open document", files.data)
        page = self.post(
            "/explore", mode="focus", key=self.key, part=self.cid, q="tooth"
        )
        self.assertIn(b"<mark>Your dentist is available.</mark>", page.data)
        self.assertNotIn(b"<script>never", page.data)
        self.assertEqual(
            self.post(
                "/explore", mode="focus", key=self.key, part=999, q="tooth"
            ).status_code,
            404,
        )

    def test_warm_document_vectors_and_stale_revision(self):
        from unittest.mock import patch

        from mailrag.documents.document_store import vector_path

        with patch(
            "mailrag.web.Search",
            side_effect=AssertionError("No mail vectors for document-only search"),
        ):
            self.assertIn(b"Open document", self.post("/", q="in:documents tooth").data)
            with patch(
                "mailrag.inference.vector_scan.scales",
                side_effect=AssertionError("Expected warm cache"),
            ):
                self.assertIn(
                    b"Open document", self.post("/", q="in:documents tooth").data
                )
            with (
                closing(sqlite3.connect(vector_path(catalog_path(self.index)))) as db,
                db,
            ):
                db.execute("UPDATE passages SET vector=zeroblob(1536)")
            self.assertIn(
                b"Document vectors unavailable",
                self.post("/", q="in:documents tooth").data,
            )

    def test_saved_passage_lookup_is_bound_to_email(self):
        from werkzeug.exceptions import NotFound

        from mailrag.search.library import saved_passage

        self.post("/library/save", kind="passage", key=self.key, part=self.cid)
        self.assertIn("MR80801", saved_passage(self.index, self.key, "1"))
        with self.assertRaises(NotFound):
            saved_passage(self.index, "0" * 64, "1")

    def test_published_metrics(self):
        import json

        data = json.loads(
            (
                Path(__file__).parents[1] / "src/mailrag/static/retrieval.json"
            ).read_text()
        )
        for key in ("dense", "mini", "dense_subset", "mini_subset", "qwen_subset"):
            row = data["rerank"][key]
            self.assertEqual(row["n"], row["top30"])
            self.assertLessEqual(row["first"], row["top5"])
            self.assertLessEqual(row["median_ms"], row["p95_ms"])
        self.assertEqual(
            self.client.get("/static/retrieval.json", base_url=self.base).status_code,
            401,
        )
        page = self.client.get(
            "/benchmarks", base_url=self.base, auth=("mailrag", "demo")
        )
        self.assertIn(b"Qwen3", page.data)
        self.assertIn(b"62136.82", page.data)

    def test_transitive_conversation(self):
        with closing(sqlite3.connect(self.index)) as db, db:
            db.row_factory = sqlite3.Row
            for i in range(1, 4):
                db.execute("UPDATE mail SET message_id=? WHERE id=?", (f"<{i}>", i))
                db.execute(
                    "UPDATE mail_features SET thread_root=? WHERE digest=(SELECT digest FROM mail WHERE id=?)",
                    (f"<{i - 1}>", i),
                )
            row = db.execute("SELECT * FROM mail WHERE id=3").fetchone()
            self.assertEqual(len(conversation(db, row, "<2>")), 3)
