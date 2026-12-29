"""Small deterministic vectors for plumbing tests; not an inference benchmark."""

import hashlib
import re

import numpy as np

from mailrag.search.index_profile import Q8


class Fake:
    def __init__(self, profile=Q8):
        self.profile = profile
        self.inputs = []

    def chunks(self, text):
        self.inputs.append(text)
        yield text, [1]

    def embed(self, batch):
        return np.eye(1, self.profile.dimensions, dtype=np.float32).repeat(
            len(batch), axis=0
        )

    def query_vector(self, query):
        return self.embed([query])[0]


class Encoder(Fake):
    def chunks(self, text):
        self.inputs.append(text)
        for start in range(0, len(text), 700):
            excerpt = text[start : start + 850]
            yield excerpt, excerpt

    def embed(self, batch):
        out = np.zeros((len(batch), 768), np.float32)
        for row, text in zip(out, batch, strict=True):
            words = set(re.findall(r"\w+", text.casefold().replace("plane", "flight")))
            for word in words or {"empty"}:
                row[int(hashlib.sha256(word.encode()).hexdigest(), 16) % 768] = 1
            row /= np.linalg.norm(row)
        return out
