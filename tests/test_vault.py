import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Response

from mailrag.search.core import ingest
from mailrag.vault import Gateway
from mailrag.web import create_app
from tests.fixtures import Encoder


class IsolationTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch

        self.enterContext(patch("mailrag.web.encoder_for", return_value=Encoder()))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "index.sqlite"
        self.gateway = Gateway()
        self.client = create_app(
            self.path, "owner", "node.test", password=b"demo-only", gateway=self.gateway
        ).test_client()
        self.local = "http://127.0.0.1:8791"
        self.remote = "https://node.test:8446"
        self.headers = {"Tailscale-User-Login": "owner"}
        self.auth = ("mailrag", "demo-only")

    def test_fresh_install_is_local_only(self):
        client = create_app(
            self.path, "", "localhost", password=b"demo-only", gateway=self.gateway
        ).test_client()
        with patch.object(self.gateway, "snapshot", return_value={"connected": False}):
            home = client.get("/", base_url=self.local, auth=self.auth)
            self.assertEqual(home.status_code, 200)
            self.assertIn(b"Connect Gmail", home.data)
            self.assertRegex(home.data, rb'<details id="sync-panel"[^>]* open>')
            self.assertNotIn(b"mailrag.py index", home.data)
        remote = client.get(
            "/docs",
            base_url="https://localhost:8446",
            auth=self.auth,
            headers=self.headers,
        )
        self.assertEqual(remote.status_code, 403)

    def test_local_and_remote_require_password(self):
        for base in (self.local, self.remote):
            for path in (
                "/",
                "/gmail",
                "/gmail/status",
                "/docs",
                "/static/progress.js",
                "/static/search.js",
            ):
                reply = self.client.get(path, base_url=base, headers=self.headers)
                self.assertEqual(reply.status_code, 401)
                self.assertEqual(reply.headers["Cache-Control"], "no-store")
            self.assertEqual(
                self.client.get(
                    "/docs",
                    base_url=base,
                    headers=self.headers,
                    auth=("mailrag", "wrong"),
                ).status_code,
                401,
            )
            self.assertEqual(
                self.client.get(
                    "/docs", base_url=base, headers=self.headers, auth=self.auth
                ).status_code,
                200,
            )
        self.assertEqual(
            self.client.get("/docs", base_url=self.remote, auth=self.auth).status_code,
            403,
        )

    def test_search_fragment_does_not_wait_for_gmail(self):
        with closing(sqlite3.connect(self.path)) as db:
            ingest(db, Encoder(), [("test", b"Subject: Train\n\nParis to London")])
        with patch.object(self.gateway, "snapshot", return_value={"connected": True}):
            page = self.client.get("/", base_url=self.local, auth=self.auth)
            self.assertNotRegex(page.data, rb'<details id="sync-panel"[^>]* open>')
            self.assertIn(b"/static/search.js", page.data)
        headers = {**self.headers, "X-Mailrag-View": "results", "Origin": self.remote}
        with patch.object(
            self.gateway,
            "snapshot",
            side_effect=AssertionError("Unexpected sync request"),
        ):
            for q, expected in [
                ("train", b"Read full email"),
                ("from:absent", b"No matches"),
                ("after:invalid", b'role="alert"'),
            ]:
                reply = self.client.post(
                    "/",
                    base_url=self.remote,
                    auth=self.auth,
                    headers=headers,
                    data={"q": q},
                )
                self.assertEqual(reply.status_code, 200)
                self.assertIn(b'id="results"', reply.data)
                self.assertIn(expected, reply.data)
                self.assertNotIn(b"sync-panel", reply.data)
                self.assertEqual(reply.headers["Cache-Control"], "no-store")
            self.assertEqual(
                self.client.post(
                    "/", base_url=self.remote, headers=headers
                ).status_code,
                401,
            )
            self.assertEqual(
                self.client.post(
                    "/",
                    base_url=self.remote,
                    auth=self.auth,
                    headers={**headers, "Origin": "https://other.test"},
                ).status_code,
                403,
            )

    def test_search_origin_and_readonly(self):
        with closing(sqlite3.connect(self.path)) as db:
            ingest(db, Encoder(), [("a", b"Subject: Demo\n\nRiverside hotel")])
        headers = self.headers.copy()
        with patch.object(self.gateway, "snapshot", return_value={"connected": True}):
            for origin in ("", "https://other.test", self.remote):
                headers["Origin"] = origin
                reply = self.client.post(
                    "/",
                    base_url=self.remote,
                    auth=self.auth,
                    headers=headers,
                    data={"q": "hotel"},
                )
                if origin == self.remote:
                    self.assertEqual(reply.status_code, 200)
                    self.assertIn(b"Riverside <mark>hotel</mark>", reply.data)
                else:
                    self.assertEqual(reply.status_code, 403)

    def test_remote_pause_and_resume_require_auth_and_origin(self):
        with patch.object(
            self.gateway, "call", return_value=Response(status=303)
        ) as call:
            for path in ("/gmail/pause", "/gmail/resume"):
                headers = {**self.headers, "Origin": self.remote}
                self.assertEqual(
                    self.client.post(
                        path, base_url=self.remote, headers=headers
                    ).status_code,
                    401,
                )
                self.assertEqual(
                    self.client.post(
                        path, base_url=self.remote, headers=self.headers, auth=self.auth
                    ).status_code,
                    403,
                )
                call.assert_not_called()
                self.assertEqual(
                    self.client.post(
                        path, base_url=self.remote, headers=headers, auth=self.auth
                    ).status_code,
                    303,
                )
                call.assert_called_once_with(
                    path, "POST", {"X-Mailrag-Port": "8446", "Origin": self.remote}
                )
                call.reset_mock()

    def test_ipc_does_not_forward_password(self):
        with patch.object(
            self.gateway, "call", return_value=Response(status=303)
        ) as call:
            reply = self.client.post(
                "/gmail/sync",
                base_url=self.remote,
                auth=self.auth,
                headers={**self.headers, "Origin": self.remote},
            )
            self.assertEqual(reply.status_code, 303)
            call.assert_called_once_with(
                "/gmail/sync", "POST", {"X-Mailrag-Port": "8446", "Origin": self.remote}
            )
