import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from google.auth.exceptions import RefreshError

from mailrag.mail.gmail import Gmail
from mailrag.mail.gmail_retry import PacedSession, Stopped, SyncPolicy, retry_after


def reply(code, reason="", after=None):
    response = Mock(status_code=code, headers={})
    if after is not None:
        response.headers["Retry-After"] = str(after)
    response.json.return_value = {
        "error": {"errors": [{"reason": reason}], "message": "private-text"}
    }
    return response


class RetryTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.policy = SyncPolicy(clock=lambda: self.now)
        self.get = Mock()
        self.session = PacedSession(Mock(get=self.get), self.policy)
        self.waits = []

        def sleep(seconds):
            self.waits.append(seconds)
            self.now += seconds
            return False

        self.policy.cancel.wait = sleep
        self.enterContext(
            patch("mailrag.mail.gmail_retry.secrets.randbelow", return_value=500)
        )

    def test_backoff_cap_and_privacy(self):
        self.get.side_effect = [reply(429) for _ in range(10)] + [reply(200)]
        self.assertEqual(self.session.get("private-url").status_code, 200)
        self.assertEqual(
            self.waits, [2.5, 4.5, 8.5, 16.5, 32.5, 64.5, 128.5, 256.5, 300, 300]
        )
        diag = self.policy.snapshot()
        self.assertEqual(diag["rate_limits"], 10)
        self.assertEqual(diag["limit"], 0.25)
        self.assertEqual(diag["retry_in"], 0)
        self.assertNotIn("private", json.dumps(diag))

    def test_retry_after_and_recovery(self):
        self.get.side_effect = [reply(403, "userRateLimitExceeded", 420)] + [
            reply(200) for _ in range(30)
        ]
        for _ in range(30):
            self.session.get("url")
        self.assertEqual(self.waits[:2], [300, 120])
        self.assertAlmostEqual(self.waits[2], 0.4)
        self.assertEqual(self.policy.snapshot()["limit"], 3)
        with patch("mailrag.mail.gmail_retry.time.time", return_value=0):
            self.assertEqual(retry_after("Thu, 01 Jan 1970 00:01:30 GMT"), 90)
            self.assertEqual(retry_after("invalid"), 0)

    def test_transients_and_nonretryable(self):
        self.get.side_effect = [
            requests.Timeout("private-text"),
            reply(503),
            reply(200),
            reply(403, "forbidden"),
            reply(401),
            reply(404),
        ]
        for status in (200, 403, 401, 404):
            self.assertEqual(self.session.get("url").status_code, status)
        self.assertEqual(self.waits[:2], [2.5, 4.5])
        self.assertAlmostEqual(self.waits[2], 0.2)
        diag = self.policy.snapshot()
        self.assertEqual(diag["rate_limits"], 0)
        self.assertNotIn("private", json.dumps(diag))

    def test_cancel_in_backoff(self):
        def cancel(seconds):
            self.assertEqual(self.policy.snapshot()["retry_in"], 3)
            self.policy.cancel.set()
            return True

        self.policy.cancel.wait = cancel
        self.get.return_value = reply(429)
        with self.assertRaises(Stopped):
            self.session.get("url")
        self.get.assert_called_once()

    def test_windows(self):
        self.policy.batch(10, 7)
        self.now = 30
        snap = self.policy.snapshot(20)
        self.assertEqual(snap["indexed_last_minute"], 7)
        self.assertEqual(snap["eta_seconds"], 60)
        self.now = 61
        self.assertIsNone(self.policy.snapshot(20)["eta_seconds"])
        self.assertEqual(self.policy.snapshot()["indexed_last_minute"], 0)

    def test_auth_failure_pauses_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Gmail(Path(tmp) / "index.sqlite")
            worker.token.touch()
            worker.wake.wait = Mock(side_effect=StopIteration)
            for exc in (
                RefreshError("private"),
                requests.HTTPError(response=reply(403, "forbidden")),
            ):
                with (
                    patch(
                        "mailrag.mail.gmail.Credentials.from_authorized_user_file",
                        side_effect=exc,
                    ),
                    self.assertRaises(StopIteration),
                ):
                    worker.loop()
                worker.wake.wait.assert_called_with(None)
                self.assertIn("paused", worker.snapshot()["phase"])
                self.assertNotIn("private", json.dumps(worker.snapshot()))
