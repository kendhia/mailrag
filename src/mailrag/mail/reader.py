"""Authenticated reader UI. The web process reads the index, never the raw archive."""

import base64
import http.client
import json
import re
import socket
import sqlite3
from contextlib import closing
from datetime import date
from email.utils import parseaddr
from html import escape
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import unquote, urlencode

from flask import abort, render_template, request, send_file
from markupsafe import Markup
from werkzeug.exceptions import HTTPException

from mailrag.mail import threads
from mailrag.mail.reader_service import MAX_RAW, SOCKET
from mailrag.search.filters import sent_at
from mailrag.search.library import saved_passage


class Formatted(HTMLParser):
    """Rebuild a small formatting vocabulary. Never copy attributes, links or URLs."""

    allowed = (
        "p",
        "br",
        "hr",
        "b",
        "strong",
        "i",
        "em",
        "u",
        "s",
        "pre",
        "code",
        "blockquote",
        "ul",
        "ol",
        "li",
        "table",
        "thead",
        "tbody",
        "tr",
        "td",
        "th",
        "div",
        "h1",
        "h2",
        "h3",
        "h4",
    )
    hidden = (
        "head",
        "script",
        "style",
        "template",
        "iframe",
        "object",
        "svg",
        "math",
        "noscript",
    )

    def __init__(self):
        super().__init__()
        self.out = []
        self.stack = []
        self.skip = 0
        self.text = []

    def handle_starttag(self, tag, attrs):
        if tag in self.hidden:
            self.skip += 1
        if not self.skip and tag in self.allowed and len(self.stack) < 50:
            self.out.append(f"<{tag}>")
            if tag not in ("br", "hr"):
                self.stack.append(tag)
            if tag in ("br", "hr", "div", "p", "tr", "li", "td", "th"):
                self.text.append("\n")

    def handle_endtag(self, tag):
        if tag in self.hidden:
            self.skip = max(0, self.skip - 1)
        elif not self.skip and tag in self.stack:
            while self.stack:
                last = self.stack.pop()
                self.out.append(f"</{last}>")
                if last == tag:
                    break

    def handle_data(self, data):
        if not self.skip:
            self.out.append(escape(data))
            self.text.append(data)

    def render(self, html):
        self.feed(html)
        self.close()
        self.out.extend(f"</{tag}>" for tag in reversed(self.stack))
        return "".join(self.text).strip(), Markup("".join(self.out))


class Connection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(SOCKET)


def fetch(key, part=None):
    fields = {"key": key}
    if part is not None:
        fields["part"] = part
    try:
        with closing(Connection("localhost", timeout=30)) as connection:
            connection.request(
                "POST",
                "/message" if part is None else "/attachment",
                urlencode(fields),
                {"Content-Type": "application/x-www-form-urlencoded"},
            )
            response = connection.getresponse()
            if response.status != 200:
                abort(
                    response.status if response.status in (400, 404, 413, 422) else 503
                )
            data = response.read(MAX_RAW + 1)
            if len(data) > MAX_RAW:
                abort(413)
            if part is None:
                return json.loads(data)
            return (
                data,
                unquote(response.getheader("X-Reader-Name", "attachment")),
                unquote(response.getheader("X-Reader-Type", "")),
            )
    except (OSError, http.client.HTTPException, ValueError):
        abort(503)


def highlight(text, excerpt):
    """Locate the whitespace-normalized passage without losing original line breaks."""
    needle = " ".join(excerpt.split())
    if needle:
        start = " ".join(text.split()).find(needle)
        if start >= 0:
            pos = 0
            left = None
            for match in re.finditer(r"\S+", text):
                end = pos + len(match[0])
                if left is None and start < end:
                    left = match.start() + start - pos
                if start + len(needle) <= end:
                    right = match.start() + start + len(needle) - pos
                    return text[:left], text[left:right], text[right:]
                pos = end + 1
    return text, "", ""


def open_index(path):
    if not path.is_file():
        abort(404)
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    return closing(db)


def selected(db):
    key = request.form.get("key", "")
    if not re.fullmatch("[a-f0-9]{64}", key):
        abort(400)
    row = db.execute("SELECT * FROM mail WHERE digest=?", (key,)).fetchone()
    if not row:
        abort(404)
    return row


def browse(path):
    sender = request.form.get("sender", "").strip()
    day = request.form.get("day", "")
    page = request.form.get("page", 0, type=int)
    if len(sender) > 320 or not 0 <= page <= 100000:
        abort(400)
    try:
        if day and date.fromisoformat(day).isoformat() != day:
            abort(400)
    except ValueError:
        abort(400)

    def instant(value):
        dt = sent_at(value)
        return dt.isoformat() if dt else None

    with open_index(path) as db:
        db.create_function("instant", 1, instant, deterministic=True)
        db.create_function(
            "fold", 1, lambda s: (s or "").casefold(), deterministic=True
        )
        rows = db.execute(
            """SELECT digest,subject,sender,date,instant(date) AS stamp FROM mail
            WHERE (?='' OR instr(fold(sender),?)) AND (?='' OR substr(instant(date),1,10)=?)
            ORDER BY stamp DESC,id DESC LIMIT 26 OFFSET ?""",
            (sender, sender.casefold(), day, day, page * 25),
        ).fetchall()
    return render_template(
        "browse.html",
        rows=rows[:25],
        more=len(rows) > 25,
        page=page,
        sender=sender,
        day=day,
    )


def register(app, path):
    @app.post("/browse")
    def browse_mail():
        return browse(path)

    @app.post("/read")
    def read_mail():
        with open_index(path) as db:
            row = selected(db)
            hit = db.execute(
                "SELECT text FROM chunks WHERE mail_id=? AND id=?",
                (row["id"], request.form.get("passage", "")),
            ).fetchone()
        try:
            item = fetch(row["digest"])
        except HTTPException as exc:
            if exc.code not in (404, 413, 422, 503):
                raise
            errors = {
                404: "This original is not archived. Only indexed passages are available.",
                413: "This message exceeds the reader size limit.",
                422: "The stored MIME could not be decoded.",
                503: "The offline reader is unavailable. Try again shortly.",
            }
            return render_template(
                "message.html",
                row=row,
                problem=errors[exc.code],
                excerpt=hit[0] if hit else "",
            ), exc.code
        term = request.form.get("term", "").strip()
        if len(term) > 200:
            abort(400)
        formatted = request.form.get("view") == "formatted" and bool(item["html"])
        text = item["plain"]
        safe = None
        if formatted or not text.strip():
            fallback, safe = Formatted().render(item["html"])
            if not text.strip():
                text = fallback
        excerpt = (
            hit[0]
            if hit
            else saved_passage(path, row["digest"], request.form.get("bookmark", ""))
        )
        prefix = f"{row['subject']}\n{row['sender']}\n".lstrip()
        parts = highlight(text, excerpt.removeprefix(prefix))
        with open_index(path) as db:
            context = threads.context(db, path, row, item, parts, term)
        when = sent_at(row["date"])
        gmail_id = (
            row["source"][6:]
            if re.fullmatch("gmail:[a-fA-F0-9]{1,32}", row["source"])
            else None
        )
        try:
            sender = parseaddr(row["sender"])[1]
        except (ValueError, IndexError):
            sender = ""
        return render_template(
            "message.html",
            row=row,
            item=item,
            **context,
            parts=parts,
            formatted=safe if formatted else None,
            excerpt=excerpt,
            passage=request.form.get("passage", ""),
            gmail_id=gmail_id,
            day=when.date().isoformat() if when else "",
            sender=sender,
        )

    @app.post("/attachment")
    def attachment():
        part = request.form.get("part", "")
        if not re.fullmatch("[0-9]{1,5}", part):
            abort(400)
        with open_index(path) as db:
            row = selected(db)
        data, name, kind = fetch(row["digest"], part)
        name = (
            re.sub(r"[\x00-\x1f\x7f/\\:\u202a-\u202e\u2066-\u2069]", "_", name).strip(
                " ."
            )
            or "attachment"
        )
        if request.form.get("action") == "download":
            return send_file(
                BytesIO(data),
                mimetype="application/octet-stream",
                as_attachment=True,
                download_name=name,
                conditional=False,
                etag=False,
            )
        image = text = None
        if kind == "text/plain":
            text = data[:65536].decode("utf8", "replace")
        elif len(data) <= 5 * 1024 * 1024 and (
            (kind == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n"))
            or (kind == "image/jpeg" and data.startswith(b"\xff\xd8\xff"))
        ):
            image = "data:" + kind + ";base64," + base64.b64encode(data).decode("ascii")
        return render_template(
            "preview.html",
            name=name,
            row=row,
            part=part,
            image=image,
            text=text,
            size=len(data),
        )
