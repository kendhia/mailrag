"""Private Unix-socket projection of one archived message or one named part."""

import ctypes
import os
import re
import sqlite3
from contextlib import closing
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import quote

from flask import Flask, Response, abort, request
from waitress import serve

SOCKET = "/run/mailrag-reader/reader.sock"
MAX_RAW = 64 * 1024 * 1024
MAX_BODY = 4 * 1024 * 1024


def decoded(part):
    if part is None:
        return ""
    try:
        return part.get_content()
    except (LookupError, UnicodeError):
        return (part.get_payload(decode=True) or b"").decode("utf8", "replace")


def attachments(message):
    # Do not descend into forwarded emails or expose body alternatives as files.
    for part in message.iter_parts():
        if part.is_attachment() or part.get_filename():
            yield part
        elif part.get_content_maintype() == "multipart":
            yield from attachments(part)


def payload(part):
    if part.get_content_type() == "message/rfc822" and part.is_multipart():
        return part.get_payload(0).as_bytes()
    if part.is_multipart():
        return part.as_bytes()
    return part.get_payload(decode=True) or b""


def load(archive, key):
    if not re.fullmatch("[0-9a-f]{64}", key):
        abort(400)
    if not archive.is_file():
        abort(404)
    with closing(
        sqlite3.connect(archive.as_uri() + "?mode=ro", uri=True, timeout=2)
    ) as db:
        db.execute("PRAGMA query_only=ON")
        row = db.execute(
            "SELECT length(raw),CASE WHEN length(raw)<=? THEN raw END FROM originals WHERE digest=?",
            (MAX_RAW, key),
        ).fetchone()
    if not row:
        abort(404)
    if row[0] > MAX_RAW:
        abort(413)
    return BytesParser(policy=policy.default).parsebytes(row[1])


def create_reader(archive):
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 512

    @app.post("/message")
    @app.post("/attachment")
    def one():
        try:
            message = load(archive, request.form.get("key", ""))
            files = []
            for i, part in enumerate(attachments(message)):
                if i >= 512:
                    abort(413)
                name = str(part.get_filename() or f"attachment-{i + 1}")[:200]
                kind = part.get_content_type()[:128]
                if request.path == "/attachment":
                    if str(i) == request.form.get("part"):
                        data = payload(part)
                        if len(data) > MAX_RAW:
                            abort(413)
                        # Never use sender-controlled MIME types as HTTP content types.
                        return Response(
                            data,
                            content_type="application/octet-stream",
                            headers={
                                "X-Reader-Name": quote(name, safe=""),
                                "X-Reader-Type": quote(kind, safe=""),
                            },
                        )
                else:
                    files.append({"name": name, "kind": kind, "part": i})
            if request.path == "/attachment":
                abort(404)
            plain = decoded(message.get_body(preferencelist=("plain",)))
            html = decoded(message.get_body(preferencelist=("html",)))
            if len(plain.encode()) + len(html.encode()) > MAX_BODY:
                abort(413)
            roots = re.findall(
                r"<[^<>]+>",
                str(message.get("References") or message.get("In-Reply-To") or ""),
            )
            return {
                "plain": plain,
                "html": html,
                "files": files,
                "cc": str(message.get("Cc", "")),
                "root": roots[0] if roots else "",
                "references": roots[:100],
            }
        except sqlite3.Error:
            abort(503)
        except (
            ValueError,
            TypeError,
            UnicodeError,
            IndexError,
            RecursionError,
            KeyError,
            LookupError,
        ):
            abort(422)

    return app


if __name__ == "__main__":
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
        raise SystemExit("Cannot disable process dumps")
    directory = Path("/var/lib/mailrag/index.sqlite.archive")
    if (
        not os.statvfs(directory).f_flag & os.ST_RDONLY
        or not directory.parent.is_mount()
    ):
        raise SystemExit("Reader requires a private read-only vault mount")
    serve(
        create_reader(directory / "sources.sqlite"),
        unix_socket=SOCKET,
        unix_socket_perms="660",
        threads=2,
        max_request_body_size=512,
    )
