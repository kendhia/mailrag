"""One private library per vault, independent of model and mail indexes."""

import re
import sqlite3
from contextlib import closing
from pathlib import Path

from flask import abort, redirect, render_template, request

from mailrag.documents.document_store import catalog_path, readonly
from mailrag.search.filters import Query


def database(index):
    directory = (
        Path("/var/lib/mailrag-library")
        if index.parent == Path("/var/lib/mailrag")
        else index.parent / ".library"
    )
    return directory / "items.sqlite"


def bookmarks(index, scope):
    path = database(index)
    if not path.is_file():
        return set()
    types = (
        ("mail", "passage", "thread") if scope == "mail" else ("document", "section")
    )
    with readonly(path) as db:
        return {
            target
            for kind, target in db.execute(
                "SELECT kind,target FROM items WHERE kind!='search'"
            )
            if kind in types
        }


def saved_passage(index, key, ident):
    if not ident:
        return ""
    if not re.fullmatch("[0-9]{1,18}", ident):
        abort(400)
    try:
        with readonly(database(index)) as db:
            row = db.execute(
                "SELECT anchor FROM items WHERE id=? AND target=? AND kind='passage'",
                (ident, key),
            ).fetchone()
            if not row:
                abort(404)
            return row[0]
    except sqlite3.Error:
        abort(503)


def target(index):
    kind = request.form.get("kind", "")
    key = request.form.get("key", "")
    anchor = ""
    if kind == "search":
        if not key.strip() or len(key) > 2000:
            abort(400)
        try:
            Query(key)
        except ValueError:
            abort(400)
        return kind, key, "", key[:120]
    if not re.fullmatch("[a-f0-9]{64}", key):
        abort(400)
    if kind in ("mail", "passage", "thread"):
        with readonly(index) as db:
            row = db.execute(
                "SELECT id,subject FROM mail WHERE digest=?", (key,)
            ).fetchone()
            if not row:
                abort(404)
            if kind == "passage":
                match = db.execute(
                    "SELECT text FROM chunks WHERE mail_id=? AND id=?",
                    (row[0], request.form.get("part", "")),
                ).fetchone()
                if not match:
                    abort(404)
                anchor = match[0][:3000]
            return kind, key, anchor, (row[1] or "Untitled email")[:120]
    if kind not in ("document", "section"):
        abort(400)
    with readonly(catalog_path(index)) as db:
        row = db.execute(
            "SELECT name FROM links WHERE hash=? LIMIT 1", (key,)
        ).fetchone()
        if not row:
            abort(404)
        if kind == "section":
            place = db.execute(
                "SELECT label FROM sections WHERE hash=? AND id=?",
                (key, request.form.get("part", "")),
            ).fetchone()
            if not place:
                abort(404)
            anchor = place[0]
        return kind, key, anchor, row[0][:120]


def register(app, index):
    path = database(index)

    @app.route("/library", methods=["GET", "POST"])
    def library():
        folder = request.form.get("folder", "").strip()
        page = request.form.get("page", 0, type=int)
        if not 0 <= page <= 100000 or len(folder) > 80:
            abort(400)
        if not path.is_file():
            return render_template("library.html", items=[], folders=[])
        try:
            with readonly(path) as db:
                db.row_factory = sqlite3.Row
                folders = [
                    r[0]
                    for r in db.execute(
                        "SELECT DISTINCT folder FROM items ORDER BY folder"
                    )
                ]
                items = db.execute(
                    "SELECT * FROM items WHERE ?='' OR folder=? ORDER BY id DESC LIMIT 51 OFFSET ?",
                    (folder, folder, page * 50),
                ).fetchall()
            return render_template(
                "library.html",
                items=items[:50],
                folders=folders,
                folder=folder,
                page=page,
                more=len(items) > 50,
            )
        except sqlite3.Error:
            abort(503)

    @app.post("/library/<action>")
    def change(action):
        folder = request.form.get("folder", "").strip() or "Favorites"
        title = request.form.get("title", "").strip()
        if (
            len(folder) > 80
            or len(title) > 120
            or action not in ("save", "remove", "move")
        ):
            abort(400)
        try:
            item = target(index) if action == "save" else None
            path.parent.mkdir(mode=0o700, exist_ok=True)
            if path.parent.is_symlink() or path.parent.stat().st_mode & 0o077:
                abort(503)
            with closing(sqlite3.connect(path, timeout=3)) as db, db:
                db.execute(
                    """CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY AUTOINCREMENT,folder TEXT NOT NULL,title TEXT NOT NULL,kind TEXT NOT NULL,target TEXT NOT NULL,anchor TEXT NOT NULL,UNIQUE(folder,kind,target,anchor))"""
                )
                if item:
                    kind, key, anchor, default = item
                    db.execute(
                        """INSERT INTO items(folder,title,kind,target,anchor) VALUES(?,?,?,?,?) ON CONFLICT(folder,kind,target,anchor) DO UPDATE SET title=excluded.title""",
                        (folder, title or default, kind, key, anchor),
                    )
                else:
                    ident = request.form.get("id", "")
                    if not re.fullmatch("[0-9]{1,18}", ident):
                        abort(400)
                    if action == "move":
                        change = db.execute(
                            "UPDATE items SET folder=? WHERE id=?", (folder, ident)
                        )
                    else:
                        change = db.execute("DELETE FROM items WHERE id=?", (ident,))
                    if change.rowcount != 1:
                        abort(404)
        except sqlite3.IntegrityError:
            abort(409)
        except (sqlite3.Error, OSError):
            abort(503)
        return redirect("/library", 303)
