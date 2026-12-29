import itertools
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from tokenizers import Tokenizer, models, pre_tokenizers

from mailrag.inference import q8, vector_scan
from mailrag.inference.embedding_service import Engine
from mailrag.search.core import Search, ingest
from mailrag.search.index_profile import Q8
from tests.fixtures import Fake


class Compact(Fake):
    def __init__(self):
        super().__init__(Q8)

    def embed(self, batch):
        vectors = np.zeros((len(batch), 768), np.float32)
        vectors[:, 0] = 1
        return vectors


class CompactTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = Path(tmp.name) / "synthetic.sqlite"
        self.encoder = Compact()

    def test_unique_id_only_and_filters(self):
        with closing(sqlite3.connect(":memory:")) as db:
            ingest(
                db,
                self.encoder,
                [
                    ("first", b"From: A\nSubject: Document\n\nMR83456"),
                    ("second", b"From: B\nSubject: Receipt\n\nMR83456 MR00111"),
                ],
            )
            engine = Search(db, self.encoder)
            self.assertEqual(engine.vectors.dtype, np.float16)
            self.assertEqual(engine.query("document")[0]["score"], 1)
            self.assertEqual(engine.query("MR83456")[0]["score"], 1)
            self.assertEqual(engine.query("MR00111 MR83456")[0]["score"], 1)
            self.assertEqual(engine.query("find mr00111")[0]["source"], "second")
            self.assertEqual(engine.query("from:A MR00111")[0]["source"], "first")
            self.assertEqual(engine.query('"MR00111"')[0]["source"], "second")

    def test_only_verified_duplicates_are_excluded(self):
        answer = "Original evidence for the reservation number MR123456."
        original = f"Message-ID: <root@test>\nSubject: Booking\n\n{answer}".encode()
        reply = f"Subject: Re: Booking\nIn-Reply-To: <root@test>\n\nThanks.\n> {answer}\n> Unique quote\nhttps://example.org/doc?id=98&utm_medium=email#page".encode()
        with closing(sqlite3.connect(self.index)) as db:
            ingest(db, self.encoder, [("first", original), ("reply", reply)])
        self.assertNotIn(answer, self.encoder.inputs[1])
        self.assertIn("Unique quote", self.encoder.inputs[1])
        self.assertIn("id=98#page", self.encoder.inputs[1])
        self.assertNotIn("utm_medium", self.encoder.inputs[1])
        with closing(sqlite3.connect(":memory:")) as db:
            enc = Compact()
            ingest(
                db,
                enc,
                [
                    ("first", original),
                    ("reply", reply),
                    ("missing", reply.replace(b"root@test", b"missing@test")),
                    ("forward", reply.replace(b"Re:", b"Fwd:")),
                ],
            )
            self.assertEqual(enc.inputs[:2], self.encoder.inputs)
            self.assertIn(answer, enc.inputs[2])
            self.assertIn(answer, enc.inputs[3])
            self.assertEqual(
                db.execute(
                    "SELECT raw FROM archive.originals WHERE source='reply'"
                ).fetchone()[0],
                reply,
            )

    def test_profile_boundaries_and_token_overlap(self):
        tok = Tokenizer(models.WordLevel({"[UNK]": 0}, unk_token="[UNK]"))
        tok.pre_tokenizer = pre_tokenizers.Whitespace()
        with patch("mailrag.inference.q8.tokenizer", return_value=tok):
            enc = q8.Encoder(Path("."))
        parts = list(enc.chunks(" ".join(str(i) for i in range(500))))
        self.assertGreater(len(parts), 2)
        for (a, _), (b, _) in itertools.pairwise(parts):
            self.assertEqual(a.split()[-48:], b.split()[:48])
            self.assertLessEqual(len(tok.encode(q8.DOCUMENT + a).ids), 192)
        with self.assertRaises(ValueError):
            enc.query_vector("abc " * 300)

    def test_invalid_requests_never_reach_runtime(self):
        engine = Engine.__new__(Engine)
        engine.infer = Mock()
        for payload in [
            ("untrusted-profile", "document", ["x"]),
            (Q8.signature, "sql", ["x"]),
            (Q8.signature, "query", ["a", "b"]),
            (Q8.signature, "document", ["a"] * 3),
        ]:
            with self.assertRaises(ValueError):
                engine.encode(*payload)
        engine.infer.assert_not_called()
        with self.assertRaises(ValueError):
            q8.validate([[np.nan] * 768], 1)
        with self.assertRaises(RuntimeError):
            q8.request(self.index, "query", ["fixture"])

    def test_scan_validates_and_falls_back(self):
        rows = np.eye(3, 768, dtype=np.float16)
        query = np.ones(768, np.float32)
        scales = vector_scan.scales(rows)
        with patch("mailrag.inference.vector_scan.native", return_value=None):
            np.testing.assert_array_equal(
                vector_scan.search(rows, scales, query), [1, 1, 1]
            )
        with self.assertRaises(ValueError):
            vector_scan.search(rows[:, 1:], scales, query)
        with self.assertRaises(ValueError):
            vector_scan.search(rows, scales[:-1], query)
