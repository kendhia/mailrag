import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path
from threading import Thread
from unittest.mock import patch

from waitress import create_server

from mailrag.mail.archive_store import archive_path
from mailrag.mail.reader import Formatted, highlight
from mailrag.mail.reader_service import create_reader
from mailrag.search.core import Search, ingest
from mailrag.vault import Gateway
from mailrag.web import create_app
from tests.fixtures import Encoder


def fictional(n):
    msg = EmailMessage()
    msg["From"] = "Aïcha <sender@example.org>" if n == 1 else "Sam <sam@example.org>"
    msg["To"] = "Jo <jo@example.org>"
    msg["Subject"] = "Boarding pass" if n == 1 else "Re: Boarding pass"
    msg["Date"] = f"{n} Feb 2025 10:00:00 +0000"
    msg["Message-ID"] = f"<flight-{n}@example.org>"
    if n > 1:
        msg["References"] = "<flight-1@example.org>"
        msg.set_content("Private reply body")
    else:
        msg.set_content("Paris flight\n\n  departs at noon.\nSalutations.")
        msg.add_alternative(
            '<head><style>private style</style></head><b onclick="alert(1)">Paris</b><script>private script</script><img src="https://tracker.example/x"><a href="javascript:alert()">Link</a><form><input name="key"></form>',
            subtype="html",
        )
        msg.add_attachment(
            b"<script>raw attachment</script>",
            maintype="text",
            subtype="plain",
            filename="../notes.txt",
        )
        msg.add_attachment(
            b'<svg onload="alert()">',
            maintype="image",
            subtype="svg+xml",
            filename="drawing.svg",
        )
        msg.add_attachment(
            b"\x89PNG\r\n\x1a\nexample",
            maintype="image",
            subtype="png",
            filename="image.png",
        )
    return msg.as_bytes()


class ReaderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.encoder = Encoder()

    def setUp(self):
        from unittest.mock import patch

        self.enterContext(patch("mailrag.web.encoder_for", return_value=Encoder()))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = Path(tmp.name) / "index.sqlite"
        self.archive = archive_path(self.index)
        raw = fictional(1)
        self.key = hashlib.sha256(raw).hexdigest()
        with closing(sqlite3.connect(self.index)) as db:
            ingest(
                db, self.encoder, [("gmail:aaa11", raw), ("takeout:test", fictional(2))]
            )
            self.assertNotIn("digest", Search(db, self.encoder).query("flight")[0])
        self.reader = create_reader(self.archive)
        sock = str(self.index.parent / "reader.sock")
        self.server = create_server(
            self.reader,
            unix_socket=sock,
            unix_socket_perms="600",
            threads=1,
            asyncore_loop_timeout=0.05,
        )
        thread = Thread(target=self.server.run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.close)
        self.addCleanup(self.server.task_dispatcher.shutdown)
        socket_patch = patch("mailrag.mail.reader.SOCKET", sock)
        socket_patch.start()
        self.addCleanup(socket_patch.stop)
        self.gateway = Gateway()
        self.client = create_app(
            self.index, "owner", "node.test", password=b"demo", gateway=self.gateway
        ).test_client()
        self.origin = "https://node.test:8446"
        self.headers = {"Origin": self.origin, "Tailscale-User-Login": "owner"}
        self.auth = ("mailrag", "demo")

    def post(self, url, **data):
        return self.client.post(
            url, base_url=self.origin, headers=self.headers, auth=self.auth, data=data
        )

    def test_open_thread_at_search_match(self):
        before = [p.read_bytes() for p in (self.index, self.archive)]
        with patch.object(self.gateway, "snapshot", return_value={"connected": False}):
            result = self.post("/", q="Paris")
        self.assertIn(self.key.encode(), result.data)
        self.assertIn(b"Read full email", result.data)
        result = self.post("/read", key=self.key, passage="1")
        self.assertEqual(result.status_code, 200)
        self.assertIn(b'<mark id="match">Paris flight', result.data)
        self.assertIn(b"Re: Boarding pass", result.data)
        self.assertIn(b"#all/aaa11", result.data)
        self.assertNotIn(b"Private reply body", result.data)
        self.assertNotIn(b"raw attachment", result.data)
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        self.assertIn("default-src 'none'", result.headers["Content-Security-Policy"])
        self.assertEqual(before, [p.read_bytes() for p in (self.index, self.archive)])

    def test_thread_search_is_explicit_and_escaped(self):
        result = self.post("/read", key=self.key, term="private reply")
        self.assertEqual(result.status_code, 200)
        self.assertIn(b"<mark>Private</mark> <mark>reply</mark>", result.data)
        self.assertNotIn(b"raw attachment", result.data)
        self.assertEqual(
            self.post("/read", key=self.key, term="x" * 201).status_code, 400
        )

    def test_html_is_rebuilt(self):
        result = self.post("/read", key=self.key, view="formatted")
        self.assertIn(b"<b>Paris</b>", result.data)
        for bad in (
            b"tracker.example",
            b"private script",
            b"private style",
            b"javascript:",
            b"onclick=",
            b"<script",
        ):
            self.assertNotIn(bad, result.data)
        _, safe = Formatted().render(
            '<svg><script>unsafe</script></svg>&lt;script&gt;<a href="https://bad">OK</a>'
        )
        self.assertEqual(str(safe), "&lt;script&gt;OK")
        self.assertEqual(
            highlight("one\ntwo   three!", "two three"), ("one\n", "two   three", "!")
        )

    def test_files_require_explicit_selection(self):
        result = self.post("/attachment", key=self.key, part="0")
        self.assertIn(b"&lt;script&gt;raw attachment", result.data)
        result = self.post("/attachment", key=self.key, part="1")
        self.assertNotIn(b"<svg onload=", result.data)
        self.assertIn(b"Preview unavailable", result.data)
        self.assertIn(
            b"data:image/png;base64,",
            self.post("/attachment", key=self.key, part="2").data,
        )
        with self.post(
            "/attachment", key=self.key, part="0", action="download"
        ) as download:
            self.assertEqual(download.mimetype, "application/octet-stream")
            self.assertIn("attachment;", download.headers["Content-Disposition"])
            self.assertNotIn("../", download.headers["Content-Disposition"])
            self.assertEqual(download.data, b"<script>raw attachment</script>")
        self.assertEqual(
            self.post("/attachment", key=self.key, part="99").status_code, 404
        )
        self.assertEqual(
            self.post("/attachment", key=self.key, part="../etc").status_code, 400
        )

    def test_browse(self):
        both = self.post("/browse").data
        self.assertLess(both.index(b"Re: Boarding pass"), both.index(b">Boarding pass"))
        self.assertNotIn(
            b"Re: Boarding pass", self.post("/browse", sender="SENDER@").data
        )
        self.assertNotIn(b">Boarding pass", self.post("/browse", day="2025-02-02").data)
        self.assertEqual(self.post("/browse", day="bad").status_code, 400)

    def test_boundaries(self):
        for url in ("/read", "/browse", "/attachment"):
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
                    headers={"Origin": self.origin},
                    auth=self.auth,
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.post(
                    url,
                    base_url=self.origin,
                    headers={"Tailscale-User-Login": "owner"},
                    auth=self.auth,
                ).status_code,
                403,
            )
            self.assertEqual(
                self.client.get(
                    url, base_url=self.origin, headers=self.headers, auth=self.auth
                ).status_code,
                405,
            )
        self.assertEqual(self.post("/read", key="../not-a-key").status_code, 400)
        self.assertEqual(self.post("/read", key="f" * 64).status_code, 404)
        self.assertEqual(
            self.reader.test_client().post("/message", data={"key": "*"}).status_code,
            400,
        )
        with patch("mailrag.mail.reader_service.MAX_RAW", 1):
            self.assertEqual(self.post("/read", key=self.key).status_code, 413)
        self.archive.unlink()
        result = self.post("/read", key=self.key, passage=1)
        self.assertEqual(result.status_code, 404)
        self.assertIn(b"Indexed passage", result.data)
