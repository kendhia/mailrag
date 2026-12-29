"""Use only via check_services.sh inside a throwaway network and mount namespace."""

import base64
import os
import secrets
import subprocess
import sys
import time
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path


def check():
    credentials = Path("/run/synthetic-credentials")
    if (
        not credentials.is_dir()
        or Path("/etc/mailrag").exists()
        or Path("/home").exists()
    ):
        raise SystemExit("Run via tests/check_services.sh")
    os.umask(0o077)
    password = secrets.token_hex(24)
    (credentials / "password").write_text(password)
    env = dict(
        os.environ,
        CREDENTIALS_DIRECTORY=str(credentials),
        MAILRAG_HOST="mail.example.org",
        MAILRAG_OWNER="owner@example.org",
    )
    auth = {
        "Authorization": "Basic "
        + base64.b64encode(("mailrag:" + password).encode()).decode()
    }
    base = [sys.executable, "-EsB"]
    processes = []

    def launch(args):
        processes.append(subprocess.Popen([*base, *args], env=env))

    def request(path, code, headers=None, port=8791):
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
            conn.request("GET", path, headers=headers or {})
            res = conn.getresponse()
            if res.status != code:
                raise AssertionError((path, code, res.status))
            res.read()

    try:
        launch(["-m", "mailrag.mail.reader_service"])
        launch(["-m", "mailrag.vault", "sync"])
        for _ in range(100):
            if all(
                Path(p).is_socket()
                for p in ["/run/mailrag/gmail.sock", "/run/mailrag-reader/reader.sock"]
            ):
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("Synthetic IPC did not start")
        # Pass the same two inherited sockets as systemd, but only in this namespace.
        launch(
            [
                "-c",
                """
import os,socket,sys
listeners=[]
for port in (8791,8792):
    sock=socket.socket()
    assert sock.fileno()==3+len(listeners)
    sock.bind(('127.0.0.1',port));sock.listen();sock.set_inheritable(True);listeners.append(sock)
os.environ.update(LISTEN_PID=str(os.getpid()),LISTEN_FDS='2')
os.execv(sys.executable,[sys.executable,'-EsB','-m','mailrag.vault','search'])
""",
            ]
        )
        for _ in range(100):
            try:
                request("/", 401)
            except ConnectionRefusedError:
                time.sleep(0.05)
            else:
                break
        else:
            raise RuntimeError("Synthetic search did not start")
        for page in [
            "/",
            "/dashboard",
            "/integrations",
            "/library",
            "/documents",
            "/gmail",
            "/architecture",
            "/benchmarks",
            "/docs",
            "/roadmap",
        ]:
            request(page, 200, auth)
        remote = {**auth, "Host": "mail.example.org:8446"}
        request("/", 403, remote, 8792)
        remote["Tailscale-User-Login"] = "owner@example.org"
        request("/", 200, remote, 8792)
        request("/integrations", 403, remote, 8792)
        print(
            "Synthetic sync, reader, socket activation and local/remote checks passed."
        )
    finally:
        for p in processes:
            p.terminate()
        for p in processes:
            p.wait(timeout=5)


if __name__ == "__main__":
    check()
