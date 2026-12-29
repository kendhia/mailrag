"""Content-free progress and cooperative controls for the isolated Takeout worker."""

import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from mailrag.mail.archive_store import archive_path
from mailrag.search.index_profile import active_profile, model_label


def memory_mib():
    return round(
        int(Path("/proc/self/statm").read_text().split()[1])
        * os.sysconf("SC_PAGE_SIZE")
        / 1048576,
        1,
    )


def snapshot(root):
    path = root / "takeout-progress.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    if data["phase"] in ("Importing", "Paused", "Refreshing"):
        import fcntl

        with (root / "takeout.lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                data["phase"] = "Interrupted"
    return data


def dashboard(gmail):
    """Aggregate inside the sync worker. No message text or OAuth identity crosses IPC."""
    index = gmail.path
    archive = archive_path(index)
    status = gmail.snapshot()
    info = {
        key: status.get(key)
        for key in (
            "phase",
            "paused",
            "running",
            "connected",
            "takeout_since",
            "indexed",
            "passages",
            "originals",
            "last",
        )
    }
    d = status["diagnostics"]
    info.update(
        sync_mib=memory_mib(),
        job=snapshot(index.parent),
        speed=d["indexed_last_minute"],
        eta=d["eta_seconds"],
        index_mib=round(index.stat().st_size / 1048576, 1) if index.is_file() else 0,
        originals_mib=round(archive.stat().st_size / 1048576, 1)
        if archive.is_file()
        else 0,
    )
    if index.is_file():
        try:
            with closing(
                sqlite3.connect(index.as_uri() + "?mode=ro", uri=True, timeout=0.4)
            ) as db:
                profile = active_profile(db)
                info.update(
                    model=model_label(profile),
                    dimensions=profile.dimensions,
                )
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='mail_features'"
                ).fetchone():
                    info["classified"] = db.execute(
                        "SELECT count(*) FROM mail_features"
                    ).fetchone()[0]
                if archive.is_file():
                    db.execute(
                        "ATTACH DATABASE ? AS archive", (archive.as_uri() + "?mode=ro",)
                    )
                    if db.execute(
                        "SELECT 1 FROM archive.sqlite_master WHERE name='pending_refresh'"
                    ).fetchone():
                        info["pending"] = db.execute(
                            "SELECT count(*) FROM archive.pending_refresh"
                        ).fetchone()[0]
                info.setdefault("pending", 0)
        except sqlite3.OperationalError:
            pass  # A writer can briefly hold an exclusive lock or initialize the schema.
    if info["indexed"] and info["originals"] is not None:
        info["missing"] = max(0, info["indexed"] - info["originals"])
        info["coverage"] = round(100 * (1 - info["missing"] / info["indexed"]), 2)
    return info


def control(root, action):
    if action not in ("pause", "resume", "cancel"):
        raise ValueError("Unknown job action")
    if action == "resume":
        (root / "takeout.pause").unlink(missing_ok=True)
    else:
        (root / f"takeout.{action}").touch(mode=0o600)


class Cancelled(Exception):
    pass


class Job:
    def __init__(self, root, stream):
        self.root, self.stream = root, stream
        self.data = dict.fromkeys(
            ("added", "recovered", "refreshed", "duplicates", "invalid", "processed"), 0
        )
        self.size = os.fstat(stream.fileno()).st_size if stream.seekable() else 0

    def __enter__(self):
        import fcntl

        self.lock = (self.root / "takeout.lock").open("a")
        fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for name in ("pause", "cancel"):
            (self.root / f"takeout.{name}").unlink(missing_ok=True)
        self.start = time.monotonic()
        self.publish("Importing")
        return self

    def publish(self, phase):
        from mailrag.mail.gmail import save

        elapsed = max(time.monotonic() - self.start, 0.001)
        position = self.stream.tell() if self.size else 0
        self.data.update(
            phase=phase,
            worker_mib=memory_mib(),
            percent=round(100 * position / self.size, 1) if self.size else None,
            per_minute=round(self.data["processed"] * 60 / elapsed, 1),
            eta_minutes=round(elapsed * (self.size - position) / position / 60)
            if position and phase == "Importing"
            else None,
        )
        save(self.root / "takeout-progress.json", self.data)

    def checkpoint(self, phase):
        # Called outside SQLite transactions, so a pause never blocks another writer.
        paused = None
        while True:
            if (self.root / "takeout.cancel").exists():
                raise Cancelled()
            if not (self.root / "takeout.pause").exists():
                break
            if paused is None:
                paused = time.monotonic()
                self.publish("Paused")
            time.sleep(1)
        if paused is not None:
            self.start += time.monotonic() - paused
        self.publish(phase)

    def __exit__(self, kind, exc, tb):
        try:
            self.publish(
                "Cancelled" if kind is Cancelled else "Failed" if kind else "Complete"
            )
        finally:
            self.lock.close()
