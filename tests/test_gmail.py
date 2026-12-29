import base64
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests

from mailrag.mail.gmail import ROOT, SCOPE, Gmail, index_updates
from mailrag.mail.gmail_retry import Stopped
from mailrag.web import create_app
from tests.fixtures import Encoder

ACCOUNT = "user@example.org"


def response(data, status=200):
    result = requests.Response()
    result.request = requests.Request(
        "POST", "https://oauth2.googleapis.com/token"
    ).prepare()
    result.status_code = status
    result._content = json.dumps(data).encode()
    result.headers["Content-Type"] = "application/json"
    return result


class FakeGmail:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def get(self, url, params, timeout, allow_redirects):
        if allow_redirects:
            raise AssertionError("Gmail must not follow redirects")
        endpoint, data = next(self.replies)
        if url != ROOT + endpoint:
            raise AssertionError(url)
        self.calls.append((endpoint, params))
        return response({}, data) if isinstance(data, int) else response(data)


class GmailTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "index.sqlite"

    def test_full_then_incremental_and_expired_history(self):
        worker = Gmail(self.path)
        worker.token.touch()
        encoder = Encoder()
        profile = (
            "profile",
            {"emailAddress": ACCOUNT, "historyId": "10", "messagesTotal": 2},
        )

        def raw(text):
            return {
                "raw": base64.urlsafe_b64encode(b"Subject: Test\n\n" + text).decode()
            }

        def run(replies):
            session = FakeGmail([profile, *replies])
            state = (
                json.loads(worker.cursor.read_text())
                if worker.cursor.exists()
                else {"account": ACCOUNT}
            )
            index_updates(
                self.path, session, encoder, state, worker.report, worker.check
            )
            return session.calls

        with self.assertRaises(requests.HTTPError):
            run(
                [
                    ("messages", {"messages": [{"id": "a"}], "nextPageToken": "next"}),
                    ("messages/a", raw(b"flight")),
                    ("messages", 503),
                ]
            )
        calls = run(
            [
                ("messages", {"messages": [{"id": "a"}, {"id": "b"}]}),
                ("messages/b", raw(b"hotel")),
                ("history", {"historyId": "11"}),
            ]
        )
        self.assertEqual(calls[1][1]["pageToken"], "next")
        self.assertEqual(calls[-1][1]["startHistoryId"], "10")
        calls = run(
            [
                (
                    "history",
                    {
                        "history": [{"messagesAdded": [{"message": {"id": "c"}}]}],
                        "historyId": "12",
                    },
                ),
                ("messages/c", raw(b"car")),
            ]
        )
        self.assertEqual(calls[1][1]["startHistoryId"], "11")
        run(
            [
                ("history", 404),
                ("messages", {"messages": [{"id": "a"}]}),
                ("history", {"historyId": "15"}),
            ]
        )
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM mail").fetchone()[0], 3)
        self.assertEqual(worker.snapshot()["indexed"], 3)

    def test_pause_survives_restart_and_preserves_checkpoint(self):
        app = create_app(self.path)
        worker = app.extensions["gmail"]
        worker.token.write_text("synthetic")
        checkpoint = json.dumps({"account": ACCOUNT, "page": "next"})
        worker.cursor.write_text(checkpoint)
        client = app.test_client()
        origin = "http://127.0.0.1:8791"

        def post(action):
            return client.post(
                "/gmail/" + action, base_url=origin, headers={"Origin": origin}
            )

        self.assertEqual(client.post("/gmail/pause", base_url=origin).status_code, 403)
        self.assertFalse(worker.pause_file.exists())
        self.assertEqual(post("pause").status_code, 303)
        self.assertIn(b"Resume sync", client.get("/", base_url=origin).data)
        with self.assertRaises(Stopped):
            worker.policy.wait(1)
        with self.assertRaises(Stopped):
            worker.report({"full": True, "processed": 42})
        restarted = Gmail(self.path)
        self.assertTrue(restarted.snapshot()["paused"])
        self.assertTrue(restarted.snapshot()["connected"])
        with (
            patch.object(restarted.wake, "wait", side_effect=StopIteration) as wait,
            patch(
                "mailrag.mail.gmail.Credentials.from_authorized_user_file"
            ) as read_token,
        ):
            with self.assertRaises(StopIteration):
                restarted.loop()
            wait.assert_called_once_with(None)
            read_token.assert_not_called()
        post("sync")
        self.assertFalse(worker.wake.is_set())
        self.assertEqual(post("resume").status_code, 303)
        self.assertTrue(worker.wake.is_set())
        self.assertFalse(Gmail(self.path).snapshot()["paused"])
        self.assertEqual(worker.cursor.read_text(), checkpoint)
        self.assertEqual(worker.token.read_text(), "synthetic")
        post("pause")
        post("disconnect")
        self.assertFalse(worker.pause_file.exists())
        self.assertFalse(worker.token.exists())

    def test_oauth_and_disconnect(self):
        app = create_app(self.path)
        client = app.test_client()
        origin = "http://127.0.0.1:8791"
        config = self.path.parent / "client.json"
        config.write_text(
            json.dumps(
                {
                    "web": {
                        "client_id": "id",
                        "client_secret": "secret",
                        "redirect_uris": [origin + "/gmail/callback"],
                        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                        "token_uri": "https://oauth2.googleapis.com/token",
                    }
                }
            )
        )

        def post(action):
            return client.post(
                "/gmail/" + action, base_url=origin, headers={"Origin": origin}
            )

        with patch("mailrag.mail.gmail_web.CLIENT", config):
            start = post("connect")
            self.assertEqual(start.status_code, 303)
            query = parse_qs(urlsplit(start.location).query)
            self.assertEqual(query["scope"], [SCOPE])
            self.assertEqual(query["code_challenge_method"], ["S256"])
            callback = "/gmail/callback?code=fake&state=" + query["state"][0]
            self.assertEqual(
                app.test_client().get(callback, base_url=origin).status_code, 400
            )
            token = response(
                {
                    "access_token": "dummy",
                    "refresh_token": "refresh",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                    "scope": SCOPE,
                }
            )
            with patch(
                "requests.sessions.Session.send",
                side_effect=[token, response({"emailAddress": ACCOUNT})],
            ):
                done = client.get(callback, base_url=origin)
            self.assertEqual(done.status_code, 303, done.data)
            self.assertEqual(client.get(callback, base_url=origin).status_code, 400)
            self.assertTrue(app.extensions["gmail"].token.exists())
            self.assertEqual(
                client.post("/gmail/disconnect", base_url=origin).status_code, 403
            )
            self.assertEqual(post("disconnect").status_code, 303)
            self.assertFalse(app.extensions["gmail"].token.exists())
