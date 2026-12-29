"""Switch to a recent-only Gmail feed, then stream historical Takeout mail locally."""

import ctypes
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path

from mailrag.jobs import Cancelled, Job
from mailrag.mail.archive_store import Document, attach
from mailrag.mail.gmail import save
from mailrag.search.core import encoder_for, index_documents, ingest
from mailrag.search.index_profile import Q8, vault_writer

ROOT = Path("/var/lib/mailrag")
ENVELOPE = re.compile(
    rb"^From \S+ (?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+\w{3}\s+\d{1,2}\s+\d\d:\d\d"
)


def enable(cursor, now, since=None):
    state = json.loads(cursor.read_text())
    if since:
        if not re.fullmatch(r"\d{4}-\d\d-\d\d", since):
            raise ValueError("Use YYYY-MM-DD")
        boundary = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=UTC).timestamp()
        if boundary > now:
            raise ValueError("The export boundary must be in the past")
        now = boundary
    if state.get("takeout_since", int(now)) <= int(now) - 3600:
        return
    # Capture the boundary BEFORE asking Google to export. An hour overlaps clock
    # skew. Discard the unfiltered page token, not the existing index or seen IDs.
    state.update(takeout_since=int(now) - 3600, processed=0, page=None, full=True)
    state.pop("start", None)
    save(cursor, state)


def records(stream, label):
    if not ENVELOPE.match(stream.readline(4096)):
        raise ValueError("Expected an extracted Gmail Takeout MBOX, not a ZIP or EML.")
    number = 1
    raw = bytearray()
    for line in stream:
        if ENVELOPE.match(line):
            if not raw.strip():
                raise ValueError("Empty MBOX entry")
            yield f"takeout:{label}#{number}", bytes(raw)
            number += 1
            raw.clear()
        else:
            raw.extend(line)
    if not raw.strip():
        raise ValueError("Incomplete MBOX entry")
    yield f"takeout:{label}#{number}", bytes(raw)


def import_archive(db, encoder, stream, label):
    rows = records(stream, label)
    added = skipped = failed = 0
    while True:
        rejected = set()
        result = ingest(
            db, encoder, islice(rows, 256), rejected=rejected, checkpoint=16
        )
        added += result["added"]
        skipped += result["skipped"] - len(rejected)
        failed += len(rejected)
        print(
            f"Indexed {added:,} · duplicates {skipped:,} · unparseable {failed:,}",
            flush=True,
        )
        if sum(result.values()) < 256:
            return added, skipped, failed


def refresh_pending(db, encoder, job=None):
    if encoder.profile != Q8:
        raise ValueError("Reconciliation requires a Q8_0 index")
    attach(db)
    db.execute("CREATE INDEX IF NOT EXISTS chunks_mail_id ON chunks(mail_id)")
    total = 0

    def pending():
        db.execute("BEGIN IMMEDIATE")
        for (
            key,
            source,
            *headers,
            body,
        ) in db.execute("""SELECT m.digest,m.source,m.message_id,m.sender,m.recipient,m.date,m.subject,a.body
                FROM archive.pending_refresh p JOIN archive.originals a ON a.digest=p.digest
                JOIN main.mail m ON m.digest=p.digest LIMIT 8""").fetchall():
            # Consume the recovery only in the transaction replacing the live passages.
            db.execute("DELETE FROM archive.pending_refresh WHERE digest=?", (key,))
            from mailrag.search.preparation import prepare

            body = prepare(db, key, body)
            yield Document(key, source, tuple(headers), body)

    while db.execute("SELECT 1 FROM archive.pending_refresh LIMIT 1").fetchone():
        if job:
            job.checkpoint("Refreshing")
        count = index_documents(db, encoder, pending(), refresh=True)["added"]
        if not count:
            raise ValueError("Refresh queue references missing messages")
        total += count
        if job:
            job.data["refreshed"] += count
    return total


def reconcile(db, encoder, stream, label, job):
    # A committed recovery remains queued if inference, shutdown or cancellation interrupts it.
    refresh_pending(db, encoder, job)
    rows = records(stream, label)
    while True:
        job.checkpoint("Importing")
        rejected, recovered = set(), set()
        result = ingest(
            db,
            encoder,
            islice(rows, 32),
            rejected=rejected,
            recovered=recovered,
            checkpoint=8,
        )
        job.data["processed"] += sum(result.values())
        job.data["added"] += result["added"]
        job.data["invalid"] += len(rejected)
        job.data["recovered"] += len(recovered)
        job.data["duplicates"] += result["skipped"] - len(rejected) - len(recovered)
        refresh_pending(db, encoder, job)
        if sum(result.values()) < 32:
            return job.data["invalid"]


def main():
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
        raise SystemExit("Cannot disable process dumps")
    cursor = ROOT / "gmail-sync.json"
    index = ROOT / "index.sqlite"
    if not index.is_file() or not cursor.is_file():
        raise SystemExit("Expected the existing connected Mailrag vault.")
    if sys.argv[1:2] == ["enable"] and len(sys.argv) in (2, 3):
        enable(cursor, time.time(), sys.argv[2] if len(sys.argv) == 3 else None)
        print(
            "Takeout mode enabled. The API will cover the overlap and subsequent deliveries."
        )
        return
    if sys.argv[1:] not in (
        ["import"],
        ["reconcile"],
    ) or "takeout_since" not in json.loads(cursor.read_text()):
        raise SystemExit("Enable Takeout mode first.")
    with closing(
        sqlite3.connect(index.as_uri() + "?mode=rw", uri=True, timeout=120)
    ) as db:
        if sys.argv[1] == "reconcile":
            with Job(ROOT, sys.stdin.buffer) as job:
                failed = reconcile(
                    db, encoder_for(db), sys.stdin.buffer, str(time.time_ns()), job
                )
            print(json.dumps(job.data), flush=True)
        else:
            _, _, failed = import_archive(
                db, encoder_for(db), sys.stdin.buffer, str(time.time_ns())
            )
    if failed:
        raise SystemExit(
            "Import finished with skipped messages. Review the counts above."
        )


if __name__ == "__main__":
    try:
        with vault_writer(ROOT):
            main()
    except Cancelled:
        raise SystemExit(
            "Reconciliation cancelled. Completed batches were retained."
        ) from None
    except Exception as exc:
        raise SystemExit("Takeout stopped: " + type(exc).__name__) from None
