import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mailrag.vault import Gateway
from mailrag.web import create_app

ROOT = Path(__file__).parent


class BenchmarkTests(unittest.TestCase):
    def test_pages_are_authenticated_and_independent_of_mail(self):
        gateway = Gateway()
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(
                gateway,
                "snapshot",
                side_effect=AssertionError("unexpected mailbox access"),
            ),
        ):
            db = Path(tmp) / "index.sqlite"
            client = create_app(
                db, "owner", "node.test", password=b"pass", gateway=gateway
            ).test_client()
            for url, text in [
                ("/architecture", b"Trust boundaries"),
                ("/licenses", b"END OF TERMS AND CONDITIONS"),
                ("/licenses", b"Gemma Terms of Use"),
                ("/roadmap", b"Integrations"),
                ("/benchmarks", b"EmbeddingGemma"),
                ("/benchmarks/indexing", b"10,116"),
                ("/benchmarks/indexing", b"CPU fallback"),
                ("/static/indexing.json", b"finalists"),
                ("/benchmarks", b"MuPDF + spacing"),
                ("/static/documents.json", b"calamine"),
                ("/benchmarks", b"PaddleOCR"),
                ("/static/ocr.json", b"numbers_found"),
                ("/benchmarks", b"Vulkan"),
                ("/benchmarks", b"Deskew"),
                ("/static/layouts.json", b"column_order"),
                ("/static/backends.json", b"gguf_vulkan"),
                ("/static/contention.json", b"cpu_query"),
                ("/static/precision.json", b"Q4_K_M"),
                ("/benchmarks", b"Vector storage"),
                ("/benchmarks", b"Vulkan batch size"),
                ("/static/benchmark.json", b"fixture_sha256"),
            ]:
                for origin, headers in [
                    ("http://127.0.0.1:8791", {}),
                    ("https://node.test:8446", {"Tailscale-User-Login": "owner"}),
                ]:
                    self.assertEqual(
                        client.get(url, base_url=origin, headers=headers).status_code,
                        401,
                    )
                    with client.get(
                        url, base_url=origin, headers=headers, auth=("mailrag", "pass")
                    ) as result:
                        self.assertEqual(result.status_code, 200)
                        self.assertIn(text, result.data)
                        self.assertEqual(result.headers["Cache-Control"], "no-store")
                        self.assertNotIn(b"<script", result.data)
            self.assertFalse(db.exists())
