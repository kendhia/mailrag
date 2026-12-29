"""Synthetic deployment check. No vault, credentials, network, or index path."""

import sqlite3
from contextlib import closing

from mailrag.inference import vector_scan
from mailrag.inference.q8 import SOCKET, Encoder, request
from mailrag.search.core import Search, ingest
from mailrag.search.index_profile import Q8, active_profile


def check(encoder, require_native=True):
    if require_native and vector_scan.native() is None:
        raise RuntimeError("Missing scan kernel")
    rows = [
        (
            "fixture:1",
            b"Subject: Booking MR72991\n\nThe green train leaves the station tomorrow.",
        ),
        (
            "fixture:2",
            b"Subject: Rendez-vous\n\nLe dentiste confirme votre consultation de mardi.",
        ),
        ("fixture:3", "Subject: الكتب\n\nمكتبة المدرسة مفتوحة صباح الأحد.".encode()),
    ]
    with closing(sqlite3.connect(":memory:")) as db:
        if ingest(db, encoder, rows)["added"] != 3 or active_profile(db) != Q8:
            raise RuntimeError("Index profile mismatch")
        search = Search(db, encoder)
        for query, expected in [
            ("Find the notice MR72991", "fixture:1"),
            ("When is my dental appointment?", "fixture:2"),
            ("متى تفتح المكتبة؟", "fixture:3"),
        ]:
            if search.query(query)[0]["source"] != expected:
                raise RuntimeError("Search verification failed")
    # A mid-test fallback must not be reported as successful GPU readiness.
    return request(encoder.path, "query", ["Local inference check"])[0]


if __name__ == "__main__":
    try:
        backend = check(Encoder(path=SOCKET))
    except Exception:
        raise SystemExit(
            "Synthetic Q8_0 readiness test failed; do not start indexing."
        ) from None
    print(f"Q8_0 ready: {backend}, 192/48, FP16 native scan, multilingual retrieval.")
