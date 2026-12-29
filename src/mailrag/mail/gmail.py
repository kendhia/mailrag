"""Single-account Gmail archive. Only the sync worker writes to the index."""

import base64
import json
import logging
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from threading import Event, Lock, Thread

import requests
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.credentials import Credentials

from mailrag.inference.q8 import Encoder
from mailrag.mail.archive_store import archive_path
from mailrag.mail.gmail_retry import PacedSession, Stopped, SyncPolicy
from mailrag.search.core import SCHEMA, encoder_for, ingest

logger = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
ROOT = "https://gmail.googleapis.com/gmail/v1/users/me/"
CONFIG = Path.home() / ".config/mailrag"
CLIENT = CONFIG / "google-client.json"


def save(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        json.dump(value, f)
    os.replace(f.name, path)


def get(session, endpoint, **params):
    response = session.get(
        ROOT + endpoint, params=params, timeout=45, allow_redirects=False
    )
    if 300 <= response.status_code < 400:
        raise requests.HTTPError("Unexpected Gmail redirect", response=response)
    response.raise_for_status()
    return response.json()


def index_updates(path, session, encoder, checkpoint, report, check):
    """Replay each page safely. Never advance the history watermark mid-page."""
    profile = get(session, "profile")
    if profile["emailAddress"] != checkpoint["account"]:
        raise ValueError("Account mismatch")
    if "start" not in checkpoint or not path.exists():
        checkpoint.update(
            start=profile["historyId"], full=True, processed=0, page=None, last=None
        )
    if checkpoint["full"] and not checkpoint.get("page"):
        report(checkpoint)
    state = dict(checkpoint)
    recovered = False
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.executescript(SCHEMA)
        db.execute("CREATE TABLE IF NOT EXISTS gmail_seen(id TEXT PRIMARY KEY)")
        while True:
            check()
            full = state["full"]
            params = {"pageToken": state.get("page"), "maxResults": 50}
            try:
                if full:
                    # Hybrid indexes never fall back to downloading the entire mailbox,
                    # even when Gmail has expired our history cursor.
                    if "takeout_since" in state:
                        params["q"] = f"after:{int(state['takeout_since'])}"
                    page = get(session, "messages", includeSpamTrash="true", **params)
                    ids = [m["id"] for m in page.get("messages", [])]
                else:
                    page = get(
                        session,
                        "history",
                        startHistoryId=state["start"],
                        historyTypes="messageAdded",
                        **params,
                    )
                    ids = [
                        item["message"]["id"]
                        for event in page.get("history", [])
                        for item in event.get("messagesAdded", [])
                    ]
            except requests.HTTPError as exc:
                if recovered:
                    raise
                recovered = True
                if not full and exc.response.status_code == 404:
                    # Gmail expired the cursor. Re-list, skipping already indexed IDs.
                    state.update(
                        start=profile["historyId"], full=True, page=None, processed=0
                    )
                elif exc.response.status_code == 400 and state.get("page"):
                    state.update(page=None, processed=0)
                else:
                    raise
                report(state)
                continue
            ids = list(dict.fromkeys(ids))
            for offset in range(0, len(ids), 10):
                records = []
                for mid in ids[offset : offset + 10]:
                    check()
                    if db.execute(
                        "SELECT 1 FROM gmail_seen WHERE id=?", (mid,)
                    ).fetchone():
                        continue
                    try:
                        raw = get(
                            session, "messages/" + mid, format="raw", fields="raw"
                        )["raw"]
                    except requests.HTTPError as exc:
                        if exc.response.status_code == 404:
                            continue  # Removed between list and fetch.
                        raise
                    records.append((mid, base64.urlsafe_b64decode(raw + "===")))
                check()
                added = 0
                if records:
                    rejected = set()
                    stats = ingest(
                        db,
                        encoder,
                        [("gmail:" + mid, raw) for mid, raw in records],
                        rejected=rejected,
                    )
                    added = stats["added"]
                    with db:
                        db.executemany(
                            "INSERT OR IGNORE INTO gmail_seen VALUES(?)",
                            [
                                (mid,)
                                for mid, _ in records
                                if "gmail:" + mid not in rejected
                            ],
                        )
                report(
                    state,
                    offset + len(ids[offset : offset + 10]),
                    profile.get("messagesTotal"),
                    checked=len(ids[offset : offset + 10]),
                    added=added,
                )
            state.update(
                page=page.get("nextPageToken"), processed=state["processed"] + len(ids)
            )
            if not state["page"]:
                if not full:
                    state.update(
                        start=page["historyId"],
                        processed=0,
                        last=datetime.now().astimezone().isoformat(timespec="seconds"),
                    )
                    report(state)
                    return
                # Catch messages delivered during the initial crawl before going idle.
                state.update(full=False, processed=0)
            report(state)


class Gmail:
    def __init__(self, path):
        self.path = path
        self.token = path.parent / "google-token.json"
        self.cursor = path.parent / "gmail-sync.json"
        self.pause_file = path.parent / "gmail-paused"
        self.lock = Lock()
        self.wake = Event()
        self.policy = SyncPolicy()
        self.running = False
        self.status = {"phase": "Waiting for connection"}
        self.encoder = None

    def snapshot(self):
        with self.lock:
            state = json.loads(self.cursor.read_text()) if self.cursor.exists() else {}
            paused = self.pause_file.exists()
            snapshot = dict(
                self.status,
                paused=paused,
                connected=self.token.exists(),
                running=self.running,
                account=state.get("account"),
                last=state.get("last"),
                takeout_since=state.get("takeout_since"),
            )
            if paused:
                snapshot["phase"] = (
                    "Pausing Gmail sync…" if self.running else "Gmail sync paused"
                )
        remaining = (snapshot.get("total") or 0) - snapshot.get("processed", 0)
        snapshot["diagnostics"] = self.policy.snapshot(remaining)
        if self.path.exists():
            try:
                with closing(
                    sqlite3.connect(
                        self.path.as_uri() + "?mode=ro", uri=True, timeout=0.25
                    )
                ) as db:
                    # Reconciliation replaces passages and can leave gaps in chunk IDs.
                    snapshot["indexed"] = db.execute(
                        "SELECT coalesce(max(id),0) FROM mail"
                    ).fetchone()[0]
                    counting = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name='chunks_mail_id'"
                    ).fetchone()
                    snapshot["passages"] = db.execute(
                        "SELECT count(*) FROM chunks"
                        if counting
                        else "SELECT coalesce(max(id),0) FROM chunks"
                    ).fetchone()[0]
                # Only the sync worker opens private sources. Expose aggregate coverage,
                # never the MIME, its storage path or message-level archive metadata.
                path = archive_path(self.path)
                if path.is_file():
                    with closing(
                        sqlite3.connect(
                            path.as_uri() + "?mode=ro", uri=True, timeout=0.25
                        )
                    ) as archive:
                        snapshot["originals"] = archive.execute(
                            "SELECT count(*) FROM originals"
                        ).fetchone()[0]
                else:
                    snapshot["originals"] = 0
            except sqlite3.OperationalError:
                pass  # The first import may still be creating the schema.
        return snapshot

    def connect(self, creds, account):
        with self.lock:
            if self.running:
                raise ValueError("Sync still stopping. Try again shortly.")
            if self.cursor.exists():
                if json.loads(self.cursor.read_text())["account"] != account:
                    raise ValueError(
                        "Use the Gmail account previously connected to this index."
                    )
            else:
                save(self.cursor, {"account": account})
            save(self.token, json.loads(creds.to_json()))
            self.status = {"phase": "Queued"}
            self.wake.set()

    def sync_now(self):
        with self.lock:
            if not self.running and not self.pause_file.exists():
                self.wake.set()

    def pause(self):
        with self.lock:
            if self.token.exists():
                # Keep the pause separate from the page checkpoint and OAuth token.
                self.pause_file.touch(mode=0o600)
                self.policy.cancel.set()

    def resume(self):
        with self.lock:
            if self.pause_file.exists():
                self.pause_file.unlink()
                if self.token.exists():
                    self.status = {"phase": "Queued"}
                    # Only the next loop may clear cancellation of an in-flight read.
                    self.wake.set()

    def disconnect(self):
        with self.lock:
            self.policy.cancel.set()
            self.token.unlink(missing_ok=True)
            self.pause_file.unlink(missing_ok=True)
            self.status = {"phase": "Disconnected"}
            self.wake.set()

    def check(self):
        if (
            self.policy.cancel.is_set()
            or self.pause_file.exists()
            or not self.token.exists()
        ):
            raise Stopped()

    def report(self, state, pending=0, total=None, *, checked=0, added=0):
        with self.lock:
            self.check()
            if checked:
                self.policy.batch(checked, added)
            if not pending:
                save(self.cursor, state)
            archive = state["full"] and "takeout_since" not in state
            self.status = {
                "phase": "Initial import" if archive else "Checking new messages",
                "processed": state["processed"] + pending,
                "total": (total or self.status.get("total")) if archive else None,
            }

    def loop(self):
        while True:
            interval = 600
            with self.lock:
                self.wake.clear()
                self.policy.cancel.clear()
                self.running = self.token.exists() and not self.pause_file.exists()
                if not self.running:
                    interval = None
                if self.running:
                    self.policy.begin()
                    self.status = {"phase": "Connecting to Gmail"}
            if self.running:
                phase = "Up to date"
                try:
                    creds = Credentials.from_authorized_user_file(
                        self.token, scopes=[SCOPE]
                    )
                    if self.encoder is None:
                        if self.path.is_file():
                            with closing(
                                sqlite3.connect(
                                    self.path.as_uri() + "?mode=rw",
                                    uri=True,
                                    timeout=30,
                                )
                            ) as db:
                                self.encoder = encoder_for(db)
                        else:
                            self.encoder = Encoder()
                    self.check()
                    with AuthorizedSession(creds) as session:
                        session.trust_env = False
                        index_updates(
                            self.path,
                            PacedSession(session, self.policy),
                            self.encoder,
                            json.loads(self.cursor.read_text()),
                            self.report,
                            self.check,
                        )
                    with self.lock:
                        self.check()
                        save(self.token, json.loads(creds.to_json()))
                except Stopped:
                    pass
                except RefreshError as exc:
                    if exc.retryable:
                        phase = "Token refresh unavailable. Retrying in 10 minutes."
                    else:
                        interval = None
                        phase = "Sync paused. Reconnect Gmail to renew authorization."
                    self.policy.record("Token refresh failed", interval or 0)
                except requests.HTTPError as exc:
                    code = exc.response.status_code
                    if code in (401, 403):
                        interval = None
                        phase = f"Sync paused (HTTP {code}). Check Gmail API access and reconnect."
                    else:
                        phase = f"Gmail returned HTTP {code}. Retrying in 10 minutes."
                    self.policy.record(f"HTTP {code}", interval or 0)
                except Exception as exc:
                    logger.warning("Gmail sync paused: %s", type(exc).__name__)
                    phase = "Sync interrupted. Retrying in 10 minutes."
                    self.policy.record("Sync interrupted", interval)
                finally:
                    with self.lock:
                        self.running = False
                        if self.pause_file.exists():
                            interval = None
                        elif self.token.exists():
                            self.status = {"phase": phase}
                        else:
                            self.encoder = None
            self.wake.wait(interval)

    def start(self):
        Thread(target=self.loop, daemon=True, name="gmail-sync").start()
