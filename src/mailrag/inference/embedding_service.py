"""Single-purpose, offline Unix embedding worker. Never open an index or mailbox."""

import ctypes
import http.client
import json
import os
import socket
import socketserver
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path

from mailrag.inference.q8 import (
    DOCUMENT,
    LIMIT,
    QUESTION,
    SOCKET,
    checked,
    tokenizer,
    validate,
)
from mailrag.search.index_profile import Q8, Q8_SHA


class LocalHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Engine:
    def __init__(self, root, private, *, cpu=False):
        self.model = checked(root / Q8.weights, Q8_SHA)
        self.tokens = tokenizer(root)
        self.binary = root / "llama/llama-server"
        private.mkdir(mode=0o700, exist_ok=True)
        if private.is_symlink() or private.stat().st_mode & 0o077:
            raise PermissionError("Private runtime directory required")
        self.path = private / "llama.sock"
        self.proc = None
        self.backend = "CPU" if cpu else "Vulkan"

    def close(self):
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.proc = None
        self.path.unlink(missing_ok=True)

    def start(self):
        self.close()
        gpu = self.backend == "Vulkan"
        # No TCP listener, web UI, inherited descriptors, credentials or log files.
        args = [
            str(self.binary),
            "-m",
            str(self.model),
            "--host",
            str(self.path),
            "--offline",
            "--no-ui",
            "--embedding",
            "--pooling",
            "mean",
            "--no-cache-prompt",
            "-np",
            "4",
            "-c",
            "2048",
            "-b",
            "1024",
            "-ub",
            "1024",
            "-t",
            "4",
            "-tb",
            "4",
            "--device",
            "Vulkan0" if gpu else "none",
            "-ngl",
            "99" if gpu else "0",
            "--verbose",
        ]
        env = {
            "HOME": "/nonexistent",
            "PATH": "/usr/bin",
            "MESA_SHADER_CACHE_DISABLE": "true",
            "LC_ALL": "C.UTF-8",
        }
        self.proc = subprocess.Popen(
            args,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        offloaded = threading.Event()

        def discard(pipe):
            # Never forward diagnostics: the runtime can echo prompts on errors.
            with pipe:
                while line := pipe.readline(8192):
                    if b"offloaded 25/25 layers to GPU" in line:
                        offloaded.set()

        threading.Thread(target=discard, args=(self.proc.stdout,), daemon=True).start()
        for _ in range(600):
            if self.proc.poll() is not None:
                break
            if self.path.is_socket() and (not gpu or offloaded.is_set()):
                try:
                    with closing(LocalHTTP(str(self.path), timeout=2)) as conn:
                        conn.request("GET", "/health")
                        if conn.getresponse().status == 200:
                            self.check_tokenizer()
                            return
                except (OSError, http.client.HTTPException):
                    pass
            time.sleep(0.1)
        raise RuntimeError("Model start failed")

    def check_tokenizer(self):
        # Check special tokens and multilingual boundaries against the actual GGUF.
        for prefix in (DOCUMENT, QUESTION):
            text = prefix + "Welcome, bienvenue, مرحباً!"
            with closing(LocalHTTP(str(self.path), timeout=5)) as conn:
                conn.request(
                    "POST",
                    "/tokenize",
                    json.dumps(
                        {"content": text, "add_special": True, "parse_special": True}
                    ),
                    {"Content-Type": "application/json"},
                )
                reply = conn.getresponse()
                if (
                    reply.status != 200
                    or json.loads(reply.read(LIMIT)).get("tokens")
                    != self.tokens.encode(text).ids
                ):
                    raise RuntimeError("Tokenizer mismatch")

    def infer(self, inputs):
        if self.proc is not None and self.proc.poll() is not None:
            raise RuntimeError("Backend stopped")
        if self.proc is None:
            self.start()
        with closing(LocalHTTP(str(self.path), timeout=25)) as conn:
            conn.request(
                "POST",
                "/v1/embeddings",
                json.dumps({"input": inputs}),
                {"Content-Type": "application/json"},
            )
            reply = conn.getresponse()
            if reply.status != 200:
                raise RuntimeError("Inference failed")
            rows = sorted(
                json.loads(reply.read(LIMIT))["data"], key=lambda r: r["index"]
            )
            if [r["index"] for r in rows] != list(range(len(inputs))):
                raise ValueError("Invalid output order")
            return validate([r["embedding"] for r in rows], len(inputs))

    def encode(self, signature, kind, texts):
        if (
            signature != Q8.signature
            or kind not in ("query", "document")
            or not isinstance(texts, list)
            or not 1 <= len(texts) <= (1 if kind == "query" else 2)
        ):
            raise ValueError("Invalid request")
        prefix, limit = (QUESTION, 256) if kind == "query" else (DOCUMENT, Q8.tokens)
        if any(
            not isinstance(t, str)
            or not t
            or len(self.tokens.encode(prefix + t).ids) > limit
            for t in texts
        ):
            raise ValueError("Invalid input")
        inputs = [prefix + t for t in texts]
        try:
            return self.infer(inputs)
        except (RuntimeError, ValueError, OSError, http.client.HTTPException):
            self.close()
            if self.backend == "CPU":
                raise
            self.backend = "CPU"
            return self.infer(inputs)


class Handler(socketserver.StreamRequestHandler):
    timeout = 10

    def handle(self):
        line = self.rfile.readline(LIMIT + 1)
        if len(line) > LIMIT or not line.endswith(b"\n"):
            return
        data = json.loads(line)
        if not isinstance(data, list) or len(data) != 3:
            return
        engine = self.server.engine
        result = engine.encode(*data)
        self.wfile.write(
            json.dumps([Q8.signature, engine.backend, result.tolist()]).encode() + b"\n"
        )


class Server(socketserver.UnixStreamServer):
    # One short batch per connection. Queued interactive queries get a turn
    # before the next background batch; no cross-client prompt cache.
    def __init__(self, path, engine):
        path.unlink(missing_ok=True)
        super().__init__(str(path), Handler)
        self.engine = engine
        path.chmod(0o660)

    def handle_error(self, request, client_address):
        # Closing a failed request is the protocol's only error response.
        pass


def serve(root, path, cpu=False):
    with closing(Engine(root, path.parent / "private", cpu=cpu)) as engine:
        engine.encode(Q8.signature, "query", ["Offline startup check"])
        with Server(path, engine) as server:
            addr = os.environ.get("NOTIFY_SOCKET")
            if addr:
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
                    notify.sendto(
                        b"READY=1", "\0" + addr[1:] if addr.startswith("@") else addr
                    )
            server.serve_forever()


if __name__ == "__main__":
    if ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) != 0:
        raise SystemExit("Cannot disable process dumps")
    try:
        serve(
            Path("/opt/mailrag/model/q8"),
            Path(SOCKET),
            os.environ.get("MAILRAG_CPU_ONLY") == "1",
        )
    except Exception:
        raise SystemExit(
            "Embedding worker failed; check model installation or device access"
        ) from None
