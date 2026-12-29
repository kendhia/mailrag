"""Pinned local embedding contract. No HTTP endpoint or model selection by clients."""

import hashlib
import json
import os
import socket
from pathlib import Path

import numpy as np
from tokenizers import Tokenizer

from mailrag.search.index_profile import Q8, TOKENIZER_SHA

SOCKET = "/run/mailrag-embed/encode.sock"
DOCUMENT = "title: none | text: "
QUESTION = "task: search result | query: "
LIMIT = 131072


def checked(path, digest):
    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != digest:
            raise ValueError("Unexpected embedding artifact")
    return path


def tokenizer(root):
    tokens = Tokenizer.from_file(str(checked(root / "tokenizer.json", TOKENIZER_SHA)))
    tokens.no_padding()
    tokens.no_truncation()
    return tokens


def validate(vectors, count):
    array = np.asarray(vectors, dtype=np.float32)
    if array.shape != (count, Q8.dimensions) or not np.allclose(
        np.linalg.norm(array, axis=1), 1, atol=0.001
    ):
        raise ValueError("Invalid embedding response")
    return array


def request(path, kind, texts):
    data = json.dumps([Q8.signature, kind, texts], ensure_ascii=False).encode() + b"\n"
    if len(data) > LIMIT:
        raise ValueError("Embedding request too large")
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(120)
            sock.connect(str(path))
            sock.sendall(data)
            with sock.makefile("rb") as stream:
                line = stream.readline(LIMIT + 1)
            if len(line) > LIMIT or not line.endswith(b"\n"):
                raise ValueError
            signature, backend, result = json.loads(line)
            if signature != Q8.signature or backend not in ("CPU", "Vulkan"):
                raise ValueError
            return backend, validate(result, len(texts))
    except (OSError, TypeError, ValueError) as exc:
        raise RuntimeError("Offline embedding service unavailable") from exc


class Encoder:
    profile = Q8
    batch_size = 2

    def __init__(self, root=None, path=SOCKET):
        self.tokens = tokenizer(root or Path(os.environ["MAILRAG_MODEL_DIR"]) / "q8")
        self.path = path
        self.width = Q8.tokens - len(self.tokens.encode(DOCUMENT).ids) - 2

    def chunks(self, text):
        # Slice Unicode at tokenizer offsets, never decode partial fallback bytes.
        spans = self.tokens.encode(text, add_special_tokens=False).offsets
        start = 0
        while start < len(spans):
            end = min(start + self.width, len(spans))
            while True:
                right = max(b for _, b in spans[start:end])
                chunk = text[spans[start][0] : right].strip()
                if len(self.tokens.encode(DOCUMENT + chunk).ids) <= Q8.tokens:
                    break
                end -= 1
                if end <= start + Q8.overlap:
                    raise ValueError("Cannot fit passage")
            if chunk:
                yield chunk, chunk
            if end == len(spans):
                return
            start = end - Q8.overlap

    def embed(self, batch):
        return request(self.path, "document", batch)[1]

    def query_vector(self, text):
        if len(self.tokens.encode(QUESTION + text).ids) > 256:
            raise ValueError("Query exceeds the Gemma window; use a shorter question")
        return request(self.path, "query", [text])[1][0]
