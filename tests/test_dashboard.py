import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from flask import Flask, Response

from mailrag.jobs import Job, dashboard
from mailrag.mail.gmail import Gmail
from mailrag.mail.gmail_web import routes
from mailrag.search.core import ingest
from mailrag.search.index_profile import Q8
from mailrag.vault import Gateway
from mailrag.web import create_app
from tests.fixtures import Fake


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index = Path(tmp.name) / "index.sqlite"
        self.worker = Gmail(self.index)
        self.gateway = Gateway()
        self.web = create_app(
            self.index, "owner", "example.test", password=b"test", gateway=self.gateway
        ).test_client()
        self.origin = "https://example.test:8446"
        self.headers = {"Tailscale-User-Login": "owner", "Origin": self.origin}
        self.auth = ("mailrag", "test")
        app = Flask(__name__)
        routes(app, self.worker, "example.test", internal=True)
        self.internal = app.test_client()

    def test_empty_and_aggregate_coverage(self):
        with patch.object(
            self.gateway, "dashboard", return_value=dashboard(self.worker)
        ):
            self.assertEqual(
                self.web.get(
                    "/dashboard",
                    base_url=self.origin,
                    headers=self.headers,
                    auth=self.auth,
                ).status_code,
                200,
            )
        with closing(sqlite3.connect(self.index)) as db:
            ingest(
                db,
                Fake(Q8),
                [
                    ("gmail:a", b"Subject: PRIVATE SUBJECT\n\nPRIVATE TEXT"),
                    ("gmail:b", b"Subject: another\n\nBody"),
                ],
            )
            with db:
                db.execute("DELETE FROM archive.originals WHERE source='gmail:b'")
        reply = self.internal.get("/gmail/dashboard")
        self.assertEqual(reply.json["coverage"], 50)
        self.assertEqual(reply.json["missing"], 1)
        self.assertNotIn(b"PRIVATE", reply.data)
        self.assertNotIn("account", reply.json)
        with patch.object(
            self.gateway, "call", return_value=Response(reply.data)
        ) as call:
            self.assertEqual(
                self.web.get(
                    "/dashboard", base_url=self.origin, headers=self.headers
                ).status_code,
                401,
            )
            self.assertEqual(
                self.web.get(
                    "/dashboard", base_url=self.origin, auth=self.auth
                ).status_code,
                403,
            )
            call.assert_not_called()
            response = self.web.get(
                "/dashboard", base_url=self.origin, headers=self.headers, auth=self.auth
            )
            call.assert_called_once_with("/gmail/dashboard")
            self.assertIn(b"EmbeddingGemma", response.data)
            self.assertIn(b"50.0% saved", response.data)
            self.assertEqual(response.headers["Cache-Control"], "no-store")

    def test_controls_use_authorized_ipc_only(self):
        with tempfile.TemporaryFile() as stream, Job(self.index.parent, stream):
            for action in ("pause", "resume", "cancel"):
                path = "/gmail/job-" + action
                with patch.object(
                    self.gateway, "call", return_value=Response(status=303)
                ) as call:
                    self.assertEqual(
                        self.web.post(
                            path,
                            base_url=self.origin,
                            auth=self.auth,
                            headers={"Tailscale-User-Login": "owner"},
                        ).status_code,
                        403,
                    )
                    call.assert_not_called()
                    self.assertEqual(
                        self.web.post(
                            path,
                            base_url=self.origin,
                            auth=self.auth,
                            headers=self.headers,
                        ).status_code,
                        303,
                    )
                    call.assert_called_once_with(
                        path, "POST", {"X-Mailrag-Port": "8446", "Origin": self.origin}
                    )
                    result = self.internal.post(path, headers=call.call_args.args[2])
                    self.assertEqual(result.location, "/dashboard")
                    self.assertEqual(
                        (self.index.parent / "takeout.pause").exists(),
                        action == "pause",
                    )
            self.assertTrue((self.index.parent / "takeout.cancel").exists())
