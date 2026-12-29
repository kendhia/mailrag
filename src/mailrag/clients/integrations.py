"""Application credentials are separate from web authentication and the mail vault."""

import hashlib
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import UTC, datetime

from flask import Response, abort, g, redirect, render_template, request

from mailrag.search import library

SCOPES = {
    "mail:search": "Search email text and headers; see ordered message IDs. Can reveal whether terms occur.",
    "mail:metadata": "Read subject, sender, recipients and date for a message ID.",
    "mail:excerpts": "Include matching passage text in email results.",
    "mail:read": "Read email body text in pages, not raw MIME or files.",
    "threads:read": "List conversation message IDs.",
    "documents:search": "Search filenames and extracted text; see file and section IDs. Can reveal whether terms occur.",
    "documents:metadata": "Read filenames, locations, sizes and source associations.",
    "documents:excerpts": "Include extracted excerpts in file results.",
    "documents:read": "Read extracted sections in pages. No binary downloads.",
    "analytics:read": "Read archive and document totals only.",
    "collections:read": "List collection names and counts; allow bookmark filtering.",
}
RATE = 30
TOKEN = re.compile(
    r"Bearer (mr1_[a-f0-9]{16}\.[A-Za-z0-9_-]{43})", re.ASCII | re.IGNORECASE
)
SCHEMA = """CREATE TABLE IF NOT EXISTS clients(id TEXT PRIMARY KEY, label TEXT NOT NULL, digest BLOB, scopes TEXT NOT NULL, transport TEXT NOT NULL, expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, client TEXT NOT NULL, stamp INTEGER NOT NULL, transport TEXT NOT NULL, operation TEXT NOT NULL, status INTEGER, amount INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS recent ON audit(client,stamp);"""


def digest(token):
    return hashlib.sha256(token.encode("ascii")).digest()


def stamp(seconds):
    return (
        datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%d %H:%M UTC")
        if seconds
        else "Never"
    )


class Credentials:
    def __init__(self, index):
        self.path = library.database(index).with_name("integrations.sqlite")

    @contextmanager
    def connect(self, *, creating=False):
        if creating:
            self.path.parent.mkdir(mode=0o700, exist_ok=True)
        if (
            self.path.parent.is_symlink()
            or self.path.parent.stat().st_mode & 0o077
            or self.path.is_symlink()
        ):
            raise PermissionError
        with (
            closing(
                sqlite3.connect(
                    self.path.as_uri() + ("?mode=rwc" if creating else "?mode=rw"),
                    uri=True,
                    timeout=3,
                )
            ) as db,
            db,
        ):
            db.row_factory = sqlite3.Row
            if creating:
                db.executescript(SCHEMA)
            yield db

    def issue(self, label, scopes, transport, days):
        if (
            not 1 <= len(label) <= 60
            or not label.isprintable()
            or not scopes
            or not scopes <= SCOPES.keys()
            or transport not in ("local", "tailnet")
            or days not in (1, 7, 30, 90)
        ):
            abort(400)
        key = secrets.token_hex(8)
        token = f"mr1_{key}.{secrets.token_urlsafe(32)}"
        with self.connect(creating=True) as db:
            db.execute(
                "INSERT INTO clients VALUES(?,?,?,?,?,?)",
                (
                    key,
                    label,
                    digest(token),
                    " ".join(sorted(scopes)),
                    transport,
                    int(time.time()) + days * 86400,
                ),
            )
        return token

    def authenticate(self, local):
        denied = Response(
            "Authentication required",
            401,
            {"WWW-Authenticate": 'Bearer realm="Mailrag"'},
        )
        match = TOKEN.fullmatch(request.headers.get("Authorization", ""))
        if not match or not self.path.is_file():
            return denied
        token = match[1]
        key = token[4:20]
        now = int(time.time())
        transport = "local" if local else "tailnet"
        try:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT * FROM clients WHERE id=?", (key,)).fetchone()
                if (
                    not row
                    or not row["digest"]
                    or not secrets.compare_digest(row["digest"], digest(token))
                    or row["expires"] <= now
                    or row["transport"] != transport
                ):
                    return denied
                if (
                    db.execute(
                        "SELECT count(*) FROM audit WHERE client=? AND stamp>?",
                        (key, now - 60),
                    ).fetchone()[0]
                    >= RATE
                ):
                    return Response("Rate limit reached", 429, {"Retry-After": "60"})
                g.ticket = db.execute(
                    "INSERT INTO audit(client,stamp,transport,operation) VALUES(?,?,?,?)",
                    (key, now, transport, "request"),
                ).lastrowid
                g.grants = frozenset(row["scopes"].split())
                g.client_key = key
                db.execute(
                    "DELETE FROM audit WHERE id<=? OR stamp<?",
                    (g.ticket - 10000, now - 30 * 86400),
                )
        except (sqlite3.Error, OSError):
            return Response("Unavailable", 503)
        return None

    def finish(self, response):
        if "ticket" not in g:
            return response
        try:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                if not db.execute(
                    "SELECT 1 FROM clients WHERE id=? AND digest IS NOT NULL AND expires>?",
                    (g.client_key, int(time.time())),
                ).fetchone():
                    response = Response(
                        "Authorization expired",
                        401,
                        {"WWW-Authenticate": 'Bearer realm="Mailrag"'},
                    )
                status = (
                    response.status_code
                    if response.status_code != 200
                    else g.get("operation_status", 200)
                )
                db.execute(
                    "UPDATE audit SET operation=?,status=?,amount=? WHERE id=?",
                    (
                        g.get("operation", "request"),
                        status,
                        g.get("amount", 0) if status == 200 else 0,
                        g.ticket,
                    ),
                )
        except (sqlite3.Error, OSError):
            return Response("Unavailable", 503)
        return response

    def register(self, app):
        @app.route("/integrations", methods=["GET", "POST"])
        def integrations():
            if request.environ["SERVER_PORT"] != "8791":
                abort(403)
            try:
                if request.method == "POST":
                    if request.form.get("action") == "revoke":
                        with self.connect() as db:
                            if not db.execute(
                                "UPDATE clients SET digest=NULL WHERE id=?",
                                (request.form.get("id", ""),),
                            ).rowcount:
                                abort(404)
                        return redirect("/integrations", 303)
                    if (
                        request.form.get("action") != "issue"
                        or request.form.get("confirm") != "yes"
                    ):
                        abort(400)
                    token = self.issue(
                        request.form.get("label", "").strip(),
                        set(request.form.getlist("scope")),
                        request.form.get("transport"),
                        request.form.get("days", type=int),
                    )
                    return render_template("integrations.html", token=token)
                clients = []
                audit = []
                if self.path.is_file():
                    with self.connect() as db:
                        clients = db.execute("""SELECT id,label,scopes,transport,expires,digest IS NULL AS revoked,
                        (SELECT max(stamp) FROM audit WHERE client=clients.id) AS last FROM clients ORDER BY rowid DESC""").fetchall()
                        audit = db.execute(
                            "SELECT label,a.stamp,a.transport,operation,status,amount FROM audit a JOIN clients c ON c.id=a.client ORDER BY a.id DESC LIMIT 50"
                        ).fetchall()
                return render_template(
                    "integrations.html",
                    clients=clients,
                    audit=audit,
                    scopes=SCOPES,
                    stamp=stamp,
                    now=time.time(),
                )
            except (OSError, sqlite3.Error):
                abort(503)
