"""An embedding space includes model weights, preprocessing and chunk boundaries."""

import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import asdict, dataclass


@contextmanager
def vault_writer(directory, *, promote=False):
    """Drain vault writers for promotion, including a concurrent Takeout job."""
    import fcntl

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB if promote else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class IndexProfile:
    model: str
    revision: str
    weights: str
    dimensions: int
    tokens: int
    overlap: int
    pipeline: str

    @property
    def signature(self):
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))

    def candidate_path(self, active):
        """Reserve a distinct target for future experiments; never create or switch it."""
        fingerprint = hashlib.sha256(self.signature.encode()).hexdigest()
        target = active.with_name(active.name + ".indexes") / f"{fingerprint}.sqlite"
        if target.resolve() == active.resolve() or (
            target.exists() and target.samefile(active)
        ):
            raise ValueError("Candidate index aliases the active database")
        return target


# The offline llama.cpp release, tokenizer and locally quantized artifact are
# pinned independently. A device change does not change the model profile.
Q8_SHA = "67351f52a2d3985e1e3a05be2c18a82ebd598b456a690c884e016c5073077eb8"
TOKENIZER_SHA = "4dda02faaf32bc91031dc8c88457ac272b00c1016cc679757d1c441b248b9c47"
Q8 = IndexProfile(
    "cduk/embeddinggemma-300m-GGUF-with-dense-modules",
    "16eaef07700282e488368e27b992b8fe5a40c423",
    "Q8_0.gguf",
    768,
    192,
    48,
    f"sha256:{Q8_SHA}/tokens:{TOKENIZER_SHA}/llama-b13747/subject-sender-body:v2/"
    "linked-quotes-v1/utm-v1/legacy-passages/search-result/title-none/mean/l2/f16le",
)


def model_label(profile):
    if profile != Q8:
        raise ValueError("Unsupported profile")
    return "EmbeddingGemma Q8_0"


def active_profile(db):
    verify_profile(db, Q8)
    return Q8


def verify_profile(db, profile, *, writing=False):
    """Refuse mismatched or untagged vectors. An empty vault starts directly on Q8_0."""
    tables = {
        row[0]
        for row in db.execute("SELECT name FROM main.sqlite_master WHERE type='table'")
    }
    if "index_profile" in tables:
        saved = db.execute("SELECT signature FROM index_profile WHERE id=1").fetchone()
        if not saved or saved[0] != profile.signature:
            raise ValueError("Index and encoder profiles differ; use a separate index")
        return
    if "chunks" in tables and db.execute("SELECT 1 FROM chunks LIMIT 1").fetchone():
        raise ValueError("Refusing an index with untagged vectors")
    if writing:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS index_profile(id INTEGER PRIMARY KEY CHECK(id=1), signature TEXT NOT NULL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO index_profile VALUES(1,?)", (profile.signature,)
            )
            verify_profile(db, profile)
