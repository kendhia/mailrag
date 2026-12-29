import hashlib
import io
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from dataclasses import replace
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from mailrag.documents.document_extract import extract as parse
from mailrag.documents.document_store import catalog_path, create, readonly, vector_path
from mailrag.documents.document_web import unified
from mailrag.documents.document_worker import embed, extract, inventory, register, scan
from mailrag.mail.archive_store import archive_path
from mailrag.search.core import ingest
from mailrag.search.index_profile import Q8
from mailrag.vault import Gateway
from mailrag.web import create_app
from tests.fixtures import Fake


class Local:
    profile = Q8
    batch_size = 2

    def chunks(self, text):
        for line in text.splitlines():
            if line.strip():
                yield line, line

    def embed(self, batch):
        out = np.zeros((len(batch), 768), np.float32)
        for i, text in enumerate(batch):
            out[i, int("dentist" in text or "tooth" in text)] = 1
        return out

    def query_vector(self, text):
        return self.embed([text])[0]


def message(sender, files):
    msg = EmailMessage()
    msg["From"] = sender + "@example.org"
    msg["Subject"] = "Synthetic notice"
    msg["Date"] = "12 Feb 2026 12:30:00 +0000"
    msg.set_content("Only a cover note")
    for name, data in files:
        msg.add_attachment(
            data, maintype="application", subtype="octet-stream", filename=name
        )
    return msg.as_bytes()


def parser(data, kind):
    return list(parse(data, kind))


class Documents(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = Path(tmp.name) / "index.sqlite"
        self.archive = archive_path(self.index)
        self.path = catalog_path(self.index)
        self.path.parent.mkdir()
        self.db = sqlite3.connect(self.path, uri=True)
        self.addCleanup(self.db.close)
        create(self.db)
        self.data = b"dentist MR77111\nreceipt\n<iframe>untrusted</iframe>"
        self.key = hashlib.sha256(self.data).hexdigest()
        self.encoder = Local()
        self.add(
            "alice",
            [
                ("../visit.txt", self.data),
                ("program.exe", b"MZbad"),
                ("gifts.txt", b"coffee voucher"),
            ],
        )
        self.add("bob", [("rendez-vous.txt", self.data)])
        self.frozen = [p.read_bytes() for p in (self.index, self.archive)]
        scan(self.db, self.archive)
        self.client = create_app(
            self.index, "owner", "remote.test", gateway=Gateway(), password=b"fiction"
        ).test_client()
        self.base = "http://127.0.0.1:8791"

    def add(self, sender, files):
        with closing(sqlite3.connect(self.index)) as db:
            ingest(db, self.encoder, [(sender, message(sender, files))])

    def post(self, url, **data):
        return self.client.post(
            url,
            base_url=self.base,
            headers={"Origin": self.base, "X-Mailrag-View": "results"},
            auth=("mailrag", "fiction"),
            data=data,
        )

    def test_dedup_incremental_and_read_only(self):
        scan(self.db, self.archive)
        self.assertEqual(self.db.execute("SELECT count(*) FROM files").fetchone(), (3,))
        self.assertEqual(self.db.execute("SELECT count(*) FROM links").fetchone(), (4,))
        mock = Mock(side_effect=parser)
        extract(self.db, self.archive, parser=mock)
        extract(self.db, self.archive, parser=mock)
        self.assertEqual(mock.call_count, 2)
        self.assertEqual(
            self.frozen, [p.read_bytes() for p in (self.index, self.archive)]
        )
        self.add("carol", [("again.txt", self.data)])
        scan(self.db, self.archive)
        extract(self.db, self.archive, parser=mock)
        self.assertEqual(mock.call_count, 2)
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM links WHERE hash=?", (self.key,)
            ).fetchone(),
            (3,),
        )

    def test_fts_before_semantics_and_filters(self):
        extract(self.db, self.archive, parser=parser)
        self.assertFalse(vector_path(self.path).exists())
        for query in (
            "from:alice MR77111",
            "tooth MR77111",
            '"dentist MR77111"',
            "rendez-vous.txt",
            "after:2026-02-12 before:2026-02-13 dentist",
        ):
            hits, error = unified(self.index, query, None)
            self.assertIsNone(error)
            self.assertEqual([r["hash"] for r in hits], [self.key])
        for query in (
            "from:carol MR77111",
            "has:no-attachment dentist",
            "after:2026-02-13 dentist",
            '"dentist receipt"',
            "tooth",
        ):
            self.assertEqual(unified(self.index, query, None), ([], None))

    def test_errors_retry_and_atomic_index(self):
        def fail(data, kind):
            if data == self.data:
                raise TimeoutError
            raise ValueError

        extract(self.db, self.archive, parser=fail)
        self.assertEqual(
            {x[0] for x in self.db.execute("SELECT status FROM files")},
            {"failed", "timeout", "unsupported"},
        )
        extract(self.db, self.archive, parser=parser, retry=True)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM sections").fetchone(), (2,)
        )
        self.db.execute("INSERT INTO words(words,rank) VALUES('integrity-check',1)")
        self.db.commit()
        register(self.db, [inventory("unavailable", None)])
        self.assertEqual(
            self.db.execute(
                "SELECT status FROM scanned WHERE digest='unavailable'"
            ).fetchone(),
            ("oversize",),
        )

    def test_interrupted_embed_resume_and_profile(self):
        extract(self.db, self.archive, parser=parser)
        with self.assertRaises(ValueError):
            embed(self.path, Fake(replace(Q8, revision="other")))
        count = 0
        run = self.encoder.embed

        def interrupted(batch):
            nonlocal count
            count += 1
            if count == 2:
                raise RuntimeError
            return run(batch)

        with (
            patch.object(self.encoder, "embed", side_effect=interrupted),
            self.assertRaises(RuntimeError),
        ):
            embed(self.path, self.encoder)
        with readonly(vector_path(self.path)) as db:
            self.assertGreater(
                db.execute("SELECT count(*) FROM passages").fetchone()[0], 0
            )
        self.assertEqual(embed(self.path, self.encoder), 4)
        self.assertEqual(embed(self.path, self.encoder), 4)
        self.assertEqual(
            self.frozen, [p.read_bytes() for p in (self.index, self.archive)]
        )
        with closing(sqlite3.connect(vector_path(self.path))) as db, db:
            self.assertEqual(
                db.execute("SELECT DISTINCT length(vector) FROM passages").fetchall(),
                [(1536,)],
            )
            db.execute("UPDATE profile SET catalog='old'")
        with self.assertRaises(ValueError):
            embed(self.path, self.encoder)
        self.assertIsNotNone(
            unified(self.index, "tooth", self.encoder.query_vector("tooth"))[1]
        )
        self.assertEqual(len(unified(self.index, "dentist", None)[0]), 1)

    def test_protected_browse_and_detail(self):
        extract(self.db, self.archive, parser=parser)
        self.assertEqual(
            self.client.get("/documents", base_url=self.base).status_code, 401
        )
        self.assertEqual(
            self.client.post(
                "/document", base_url=self.base, auth=("mailrag", "fiction")
            ).status_code,
            403,
        )
        self.assertEqual(self.post("/document", hash="../file").status_code, 400)
        self.assertEqual(
            self.post("/document", hash=self.key, section=777).status_code, 404
        )
        self.assertEqual(self.post("/documents", kind="pdf OR 1=1").status_code, 400)
        page = self.post("/documents", q="dentist", state="ready", kind="txt")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"2 copies", page.data)
        self.assertNotIn(b"<iframe>", page.data)
        detail = self.post("/document", hash=self.key)
        self.assertEqual(detail.status_code, 200)
        self.assertIn(b"&lt;iframe&gt;", detail.data)
        self.assertIn(b"rendez-vous.txt", detail.data)
        self.assertIn(b"alice@example.org", detail.data)
        self.assertIn(b'name="part" value="0"', detail.data)
        self.assertEqual(detail.headers["Cache-Control"], "no-store")

    def test_unified_one_inference_and_failure_isolation(self):
        extract(self.db, self.archive, parser=parser)
        embed(self.path, self.encoder)
        with (
            patch("mailrag.web.encoder_for", return_value=self.encoder),
            patch.object(
                self.encoder, "query_vector", wraps=self.encoder.query_vector
            ) as query,
        ):
            page = self.post("/", q="tooth")
            self.assertEqual(page.status_code, 200)
            self.assertIn(b"dentist MR77111", page.data)
            self.assertIn(b"Email results", page.data)
            query.assert_called_once_with("tooth")
            query.side_effect = RuntimeError
            self.assertIn(
                b"<mark>dentist</mark> MR77111", self.post("/", q="dentist").data
            )
        self.db.close()
        self.path.write_bytes(b"not a database")
        page = self.post("/", q="anything")
        self.assertIn(b"Document search is temporarily unavailable", page.data)
        self.assertIn(b"Synthetic notice", page.data)

    def test_catalog_is_opt_in_and_remote_requires_both_checks(self):
        self.db.close()
        self.path.unlink()
        remote = "https://remote.test:8446"
        identity = {"Tailscale-User-Login": "owner"}
        self.assertEqual(
            self.client.get(
                "/documents", base_url=remote, headers=identity
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.get(
                "/documents", base_url=remote, auth=("mailrag", "fiction")
            ).status_code,
            403,
        )
        result = self.client.get(
            "/documents", base_url=remote, headers=identity, auth=("mailrag", "fiction")
        )
        self.assertIn(b"No catalog yet", result.data)
        self.assertFalse(self.path.exists())

    def test_large_section_opens_at_hit_and_can_navigate_back(self):
        def sections(data, kind):
            return [
                ("Page 1", "other", False),
                ("Page 2", "word " * 4000 + "Nautilus", True),
            ]

        extract(self.db, self.archive, parser=sections)
        hits, error = unified(self.index, '"Nautilus"', None)
        self.assertIsNone(error)
        file = hits[0]
        self.assertEqual(file["label"], "Page 2")
        self.assertGreater(file["offset"], 12000)
        page = self.post(
            "/document",
            hash=file["hash"],
            section=file["section"],
            offset=file["offset"],
        )
        self.assertIn(b"Nautilus", page.data)
        self.assertIn(b"Previous section", page.data)
        self.assertIn(b"OCR", page.data)

    def test_reap_only_adopted_helpers_in_private_worker(self):
        from mailrag.documents.document_sandbox import reap_helpers

        with (
            patch("mailrag.documents.document_sandbox.os.getpid", return_value=1),
            patch(
                "mailrag.documents.document_sandbox.os.waitpid",
                side_effect=[(42, 0), (43, 0), ChildProcessError],
            ) as wait,
        ):
            with self.assertRaises(TimeoutError), reap_helpers():
                raise TimeoutError
            self.assertEqual(wait.call_count, 3)
        with (
            patch("mailrag.documents.document_sandbox.os.getpid", return_value=42),
            patch("mailrag.documents.document_sandbox.os.waitpid") as wait,
            reap_helpers(),
        ):
            pass
        wait.assert_not_called()

    def test_broken_sandbox_stops_before_committing_bad_statuses(self):
        with (
            patch("mailrag.documents.document_sandbox.invoke", side_effect=ValueError),
            self.assertRaises(RuntimeError),
        ):
            extract(self.db, self.archive)
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM files WHERE status='pending'"
            ).fetchone(),
            (2,),
        )

    def test_archive_guards(self):
        for name in ("../word/document.xml", "word/vbaProject.bin", "word/bomb.xml"):
            file = io.BytesIO()
            with zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED) as book:
                book.writestr("[Content_Types].xml", "dummy")
                book.writestr(name, b"0" * 400000)
            with self.assertRaises(ValueError):
                parser(file.getvalue(), "docx")
        with self.assertRaises(ValueError):
            parser(b"not a pdf", "pdf")
        with self.assertRaises(ValueError):
            parser(b"bad\0text", "txt")
