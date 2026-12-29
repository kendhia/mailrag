"""Opt-in incremental MIME statistics. No network, model, search index or body persistence."""

import ctypes
import json
import os
import sqlite3
from collections import Counter
from contextlib import closing
from email import policy
from email.parser import BytesParser
from pathlib import Path

from mailrag.insights.mail_stats import inventory_path, language
from mailrag.mail.archive_store import archive_path
from mailrag.mail.reader_service import MAX_RAW, attachments, payload


def category(part):
    mime = part.get_content_type()
    if mime == "application/pdf":
        return "PDF"
    if mime.startswith(("image/", "audio/", "video/", "text/")):
        return mime.split("/")[0].title()
    if mime.startswith(
        (
            "application/vnd.openxmlformats-",
            "application/vnd.ms-",
            "application/msword",
            "application/vnd.oasis.opendocument",
        )
    ):
        return "Office"
    if mime in {
        "application/zip",
        "application/gzip",
        "application/x-7z-compressed",
        "application/x-rar-compressed",
    }:
        return "Compressed"
    return "Other"


def inspect_message(raw):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    mailing_list = any(message.get(h) for h in ("List-Id", "List-Unsubscribe"))
    counts, sizes = Counter(), Counter()
    for i, part in enumerate(attachments(message)):
        if i >= 512:
            raise ValueError("Too many parts")
        kind = category(part)
        counts[kind] += 1
        sizes[kind] += len(payload(part))
    return mailing_list, json.dumps({k: (counts[k], sizes[k]) for k in counts})


def inventory(index):
    source = archive_path(index)
    target = inventory_path(index)
    if target.is_symlink() or target.parent.is_symlink():
        raise ValueError("Unsafe inventory path")
    completed = skipped = 0
    with (
        closing(
            sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=30)
        ) as archive,
        closing(sqlite3.connect(target, timeout=30)) as stats,
    ):
        archive.execute("PRAGMA query_only=ON")
        stats.execute("""CREATE TABLE IF NOT EXISTS inventory(
            digest TEXT PRIMARY KEY,language TEXT,mailing_list INTEGER,raw_bytes INTEGER,files TEXT)""")
        cursor = 0
        limit = archive.execute(
            "SELECT coalesce(max(rowid),0) FROM originals"
        ).fetchone()[0]
        while cursor < limit:
            keys = archive.execute(
                "SELECT rowid,digest FROM originals WHERE rowid>? AND rowid<=? ORDER BY rowid LIMIT 128",
                (cursor, limit),
            ).fetchall()
            if not keys:
                break
            batch = []
            for cursor, key in keys:
                if stats.execute(
                    "SELECT 1 FROM inventory WHERE digest=?", (key,)
                ).fetchone():
                    continue
                # Release the read lock before MIME parsing; never spool files to disk.
                subject, body, size, raw = archive.execute(
                    """SELECT subject,substr(body,1,2048),length(raw),
                    CASE WHEN length(raw)<=? THEN raw END FROM originals WHERE rowid=? AND digest=?""",
                    (MAX_RAW, cursor, key),
                ).fetchone()
                if raw is None:
                    skipped += 1
                    continue
                try:
                    listed, files = inspect_message(raw)
                except (
                    ValueError,
                    TypeError,
                    LookupError,
                    RecursionError,
                    OverflowError,
                ):
                    skipped += 1
                    continue
                hint = language((subject or "") + " " + body)
                batch.append((key, hint, listed, size, files))
            if batch:
                with stats:
                    stats.executemany("INSERT INTO inventory VALUES(?,?,?,?,?)", batch)
                completed += len(batch)
                print(
                    f"Newly scanned: {completed:,} · skipped: {skipped:,}", flush=True
                )
    return completed, skipped


if __name__ == "__main__":
    os.umask(0o027)
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
        raise SystemExit("Cannot disable process dumps")
    try:
        added, failed = inventory(Path("/var/lib/mailrag/index.sqlite"))
    except Exception as exc:
        raise SystemExit("Inventory stopped: " + type(exc).__name__) from None
    print(f"Finished. New records: {added:,} · skipped: {failed:,}")
