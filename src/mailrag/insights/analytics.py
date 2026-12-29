"""Interactive local index summaries. No Gmail requests or access to source MIME."""

import calendar
import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from threading import Lock

from flask import abort, render_template, request

from mailrag.insights.mail_stats import inventory_path, language
from mailrag.mail.reader import open_index
from mailrag.search.filters import sent_at

ADDRESS = re.compile(r"[\w.!#$%&\x27*+/=?^`{|}~-]{1,128}@[\w.-]{1,253}")
UNKNOWN = "Unknown"


def address(header):
    found = ADDRESS.search(header or "")
    return found[0].casefold().rstrip(".") if found else UNKNOWN


@dataclass(slots=True)
class Entry:
    digest: str
    when: datetime | None
    sender: str
    recipient: str
    hint: str
    listed: bool
    attachment: str
    size: int | None
    files: dict | None

    @property
    def domain(self):
        return self.sender.rsplit("@", 1)[-1]

    @property
    def day(self):
        return self.when.date().isoformat() if self.when else UNKNOWN

    @property
    def year(self):
        return str(self.when.year) if self.when else UNKNOWN

    @property
    def month(self):
        return self.day[:7] if self.when else UNKNOWN


def fingerprint(path):
    try:
        stat = path.stat()
        return stat.st_ino, stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        return None


def load(index):
    if not index.is_file():
        return []
    sidecar = inventory_path(index)
    result = []
    with open_index(index) as db:
        db.execute("PRAGMA query_only=ON")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='mail'").fetchone():
            return []
        features = db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='mail_features'"
        ).fetchone()
        details = False
        if (
            sidecar.is_file()
            and not sidecar.is_symlink()
            and not sidecar.parent.is_symlink()
        ):
            db.execute("ATTACH DATABASE ? AS extra", (sidecar.as_uri() + "?mode=ro",))
            details = db.execute(
                "SELECT 1 FROM extra.sqlite_master WHERE name='inventory'"
            ).fetchone()
        fields = "f.attached" if features else "NULL"
        join = " LEFT JOIN mail_features f ON m.digest=f.digest" if features else ""
        if details:
            fields += ",e.language,e.mailing_list,e.raw_bytes,e.files"
            join += " LEFT JOIN extra.inventory e ON m.digest=e.digest"
        else:
            fields += ",NULL,NULL,NULL,NULL"
        # Materialize short pages so a large archive doesn't hold a read lock during analysis.
        last = 0
        limit = db.execute("SELECT max(id) FROM mail").fetchone()[0] or 0
        while last < limit:
            rows = db.execute(
                f"""SELECT m.id,m.digest,m.date,m.sender,m.recipient,substr(m.subject,1,256),{fields}
                FROM mail m {join} WHERE m.id>? AND m.id<=? ORDER BY m.id LIMIT 1024""",
                (last, limit),
            ).fetchall()
            if not rows:
                break
            for (
                _mid,
                key,
                sent,
                sender,
                recipient,
                subject,
                attached,
                hint,
                listed,
                size,
                files,
            ) in rows:
                sender = address(sender)
                files = json.loads(files) if files else None
                if files is not None:
                    attached = bool(files) or attached or False
                flag = (
                    UNKNOWN
                    if attached is None
                    else "With attachments"
                    if attached
                    else "No attachments"
                )
                if listed is None:
                    listed = (
                        "newsletter" in sender.split("@")[0]
                        or "newsletter" in (subject or "").casefold()
                    )
                result.append(
                    Entry(
                        key,
                        sent_at(sent),
                        sender,
                        address(recipient),
                        hint or language(subject or ""),
                        bool(listed),
                        flag,
                        size,
                        files,
                    )
                )
            last = rows[-1][0]
    result.sort(
        key=lambda e: e.when.timestamp() if e.when else float("-inf"), reverse=True
    )
    return result


class Cache:
    def __init__(self):
        self.lock = Lock()
        self.version = None
        self.entries = []

    def read(self, index):
        with self.lock:
            version = fingerprint(index), fingerprint(inventory_path(index))
            if self.version != version:
                self.entries = load(index)
                self.version = version
            return self.entries


def activity(year, days):
    peak = max((v for k, v in days.items() if k.startswith(f"{year:04d}-")), default=1)
    rows = []
    for month in range(1, 13):
        prefix = f"{year:04d}-{month:02d}"
        cells = []
        for d in range(1, calendar.monthrange(year, month)[1] + 1):
            day = f"{prefix}-{d:02d}"
            count = days[day]
            level = min(4, 1 + int(4 * (count / peak) ** 0.5)) if count else 0
            cells.append((day, count, level))
        rows.append(
            (calendar.month_abbr[month], prefix, cells, sum(c[1] for c in cells))
        )
    return rows


def summarize(entries, year):
    years = Counter(e.year for e in entries)
    current = [e for e in entries if not year or e.year == year]
    days = Counter(e.day for e in current if e.when)
    selected = (
        int(year) if year and year != UNKNOWN else int(max(days)[:4]) if days else None
    )
    groups = {
        k: Counter()
        for k in (
            "sender",
            "recipient",
            "domain",
            "hint",
            "attachment",
            "list",
            "files",
        )
    }
    sizes = Counter()
    counts = Counter()
    scanned = raw_bytes = 0
    for entry in current:
        for name in ("sender", "recipient", "domain", "hint", "attachment"):
            groups[name][getattr(entry, name)] += 1
        if entry.listed:
            groups["list"][entry.sender] += 1
        if entry.size is not None:
            scanned += 1
            raw_bytes += entry.size
            for kind, (n, size) in entry.files.items():
                counts[kind] += n
                sizes[kind] += size
                groups["files"][kind] += 1
    return {
        "total": len(current),
        "years": years,
        "groups": groups,
        "days": len(days),
        "first": min(days, default=None),
        "last": max(days, default=None),
        "calendar_year": selected,
        "months": activity(selected, days) if selected else [],
        "scanned": scanned,
        "raw_bytes": raw_bytes,
        "counts": counts,
        "sizes": sizes,
        "listed": groups["list"].total(),
        "senders": len(groups["sender"].keys() - {UNKNOWN}),
    }


def matches(entry, kind, value):
    if kind == "files":
        return bool(entry.files and value in entry.files)
    if kind == "list":
        return entry.listed and entry.sender == value
    return getattr(entry, kind) == value


def register(app, path, gateway):
    cache = Cache()

    def selection():
        year = request.form.get("year", "")
        if year and year != UNKNOWN and not re.fullmatch("[1-9][0-9]{0,3}", year):
            abort(400)
        try:
            return cache.read(path), year
        except (OSError, sqlite3.Error, ValueError):
            abort(503)

    @app.route("/analytics", methods=["GET", "POST"])
    def analytics_page():
        entries, year = selection()
        return render_template(
            "analytics.html",
            year=year,
            report=summarize(entries, year),
            storage=gateway.dashboard() or {},
        )

    @app.post("/analytics/messages")
    def analytics_messages():
        entries, year = selection()
        kind = request.form.get("kind", "")
        value = request.form.get("value", "")
        page = request.form.get("page", 0, type=int)
        if (
            kind
            not in (
                "sender",
                "recipient",
                "domain",
                "hint",
                "attachment",
                "list",
                "files",
                "day",
                "month",
            )
            or not 0 <= page <= 100000
        ):
            abort(400)
        keys = [
            e.digest
            for e in entries
            if (not year or e.year == year) and matches(e, kind, value)
        ]
        start = 25 * page
        selected = keys[start : start + 25]
        rows = []
        if selected:
            with open_index(path) as db:
                for key in selected:
                    row = db.execute(
                        "SELECT digest,sender,subject,date FROM mail WHERE digest=?",
                        (key,),
                    ).fetchone()
                    if row:
                        rows.append(row)
        return render_template(
            "browse.html",
            rows=rows,
            page=page,
            more=len(keys) > start + 25,
            segment={"year": year, "kind": kind, "value": value},
            matches=len(keys),
        )
