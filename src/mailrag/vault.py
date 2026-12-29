"""System-only entry points. Search has inherited listeners, not internet access."""

import ctypes
import http.client
import json
import os
import socket
import sys
from contextlib import closing
from pathlib import Path

from flask import Flask, Response, request
from waitress import serve

from mailrag.mail.gmail import Gmail
from mailrag.mail.gmail_web import routes
from mailrag.search.index_profile import vault_writer
from mailrag.web import create_app

INDEX = Path("/var/lib/mailrag/index.sqlite")
IPC = "/run/mailrag/gmail.sock"


class WorkerConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(IPC)


class Gateway:
    """Only expose Gmail controls, never a generic forwarding endpoint."""

    @staticmethod
    def call(path, method="GET", headers=None):
        with closing(WorkerConnection("localhost", timeout=65)) as conn:
            conn.request(method, path, headers=headers or {})
            reply = conn.getresponse()
            body = reply.read()
            allowed = ("content-type", "location", "set-cookie")
            return Response(
                body,
                reply.status,
                [(k, v) for k, v in reply.getheaders() if k.lower() in allowed],
            )

    def snapshot(self):
        try:
            return json.loads(self.call("/gmail/status").data)
        except (OSError, ValueError, http.client.HTTPException):
            return {"connected": True, "phase": "Gmail worker unavailable"}

    def dashboard(self):
        try:
            return json.loads(self.call("/gmail/dashboard").data)
        except (OSError, ValueError, http.client.HTTPException):
            return None

    def register(self, app):
        @app.get("/gmail")
        @app.get("/gmail/status")
        @app.get("/gmail/callback")
        @app.post("/gmail/connect")
        @app.post("/gmail/disconnect")
        @app.post("/gmail/sync")
        @app.post("/gmail/pause")
        @app.post("/gmail/resume")
        @app.post("/gmail/job-pause")
        @app.post("/gmail/job-resume")
        @app.post("/gmail/job-cancel")
        def controls():
            # Never forward the HTTP password, Tailscale identity or unrelated cookies.
            headers = {"X-Mailrag-Port": request.environ["SERVER_PORT"]}
            if request.method == "POST":
                headers["Origin"] = request.headers["Origin"]
            path = request.path
            if path == "/gmail/callback":
                path = request.full_path
                nonce = request.cookies.get("mailrag_oauth", "")
                if (
                    nonce.isascii()
                    and nonce.replace("-", "").replace("_", "").isalnum()
                ):
                    headers["Cookie"] = "mailrag_oauth=" + nonce
            try:
                return self.call(path, request.method, headers)
            except (OSError, http.client.HTTPException):
                return Response("Gmail worker unavailable", 503)


def worker(host):
    with vault_writer(INDEX.parent):
        app = Flask(__name__, static_folder=None)
        gmail = Gmail(INDEX)
        routes(app, gmail, host, internal=True)
        gmail.start()
        serve(
            app, unix_socket=IPC, unix_socket_perms="660", max_request_body_size=32768
        )


def search(host):
    secret = (
        (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "password").read_bytes().strip()
    )
    if (
        len(secret) < 32
        or int(os.environ["LISTEN_PID"]) != os.getpid()
        or os.environ["LISTEN_FDS"] != "2"
    ):
        raise RuntimeError("Missing credential or systemd listeners")
    listeners = [socket.socket(fileno=fd) for fd in (3, 4)]
    if {s.getsockname() for s in listeners} != {
        ("127.0.0.1", 8791),
        ("127.0.0.1", 8792),
    }:
        raise RuntimeError("Unexpected listeners")
    app = create_app(
        INDEX, os.environ["MAILRAG_OWNER"], host, password=secret, gateway=Gateway()
    )
    serve(app, sockets=listeners, max_request_body_size=32768)


if __name__ == "__main__":
    # PR_SET_DUMPABLE=0 also applies when the kernel sends core dumps to a pipe.
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
        raise RuntimeError("Cannot disable process dumps")
    {"sync": worker, "search": search}[sys.argv[1]](os.environ["MAILRAG_HOST"])
