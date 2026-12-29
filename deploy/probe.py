"""Check an isolated release tree with fictional messages and private sockets."""

import argparse
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import closing
from email.message import EmailMessage
from functools import partial
from pathlib import Path

from mailrag.inference.embedding_service import Engine, Server
from mailrag.inference.q8 import Encoder
from mailrag.inference.q8_check import check
from mailrag.vault import Gateway
from mailrag.web import create_app


def check_documents(work, encoder):
    from mailrag.documents.document_sandbox import sandbox
    from mailrag.documents.document_store import catalog_path, create
    from mailrag.documents.document_web import unified
    from mailrag.documents.document_worker import embed, extract, scan
    from mailrag.mail.archive_store import archive_path
    from mailrag.search.core import ingest

    tools = Path.cwd() / "document-tools"
    parser = partial(sandbox, tools=tools)
    if parser(b"", "check") != [["Check", "Ready", False]]:
        raise SystemExit("Document toolchain not ready")
    # Generate only fictional pixels. Actual parsing still runs inside bubblewrap.
    png = subprocess.check_output(
        [
            sys.executable,
            "-IBS",
            "-c",
            """
import sys
sys.path.insert(0,'document-tools/packages')
import cv2, numpy as np
image=np.full((220,1050),255,np.uint8)
cv2.putText(image,'Invoice 739184',(50,135),cv2.FONT_HERSHEY_SIMPLEX,3,0,5,cv2.LINE_AA)
sys.stdout.buffer.write(cv2.imencode('.png',image)[1].tobytes())
""",
        ]
    )
    message = EmailMessage()
    message["Subject"] = "Fictional attachments"
    message.set_content("See files.")
    message.add_attachment(png, maintype="image", subtype="png", filename="invoice.png")
    message.add_attachment(
        "Le dentiste confirme votre consultation de mardi.", filename="visit.txt"
    )
    index = work / "inbox.sqlite"
    with closing(sqlite3.connect(index)) as db:
        ingest(db, encoder, [("test", message.as_bytes())])
    catalog = catalog_path(index)
    catalog.parent.mkdir()
    with closing(sqlite3.connect(catalog, uri=True)) as db:
        create(db)
        scan(db, archive_path(index))
        extract(db, archive_path(index), parser=parser)
        if not db.execute(
            "SELECT 1 FROM sections WHERE ocr=1 AND text LIKE '%739184%'"
        ).fetchone():
            raise SystemExit("Synthetic OCR reference was not recognized.")
    if embed(catalog, encoder) != 2 or embed(catalog, encoder) != 2:
        raise SystemExit("Document embedding did not resume correctly.")
    query = "When is my dental appointment?"
    hits, error = unified(index, query, encoder.query_vector(query))
    if error or not hits or hits[0]["name"] != "visit.txt":
        raise SystemExit("Synthetic document retrieval failed.")
    print("Validated OCR, document checkpoints and cross-language search.")


def probe(cpu, documents):
    root = Path.cwd() / "model/q8"
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        work = Path(directory)
        path = work / "encode.sock"
        with (
            closing(Engine(root, work / "private", cpu=cpu)) as engine,
            Server(path, engine) as server,
        ):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                encoder = Encoder(root, str(path))
                backend = check(encoder)
                if documents:
                    check_documents(work, encoder)
            finally:
                server.shutdown()
                thread.join()
        client = create_app(
            work / "fixture.sqlite", password=os.urandom(32), gateway=Gateway()
        ).test_client()
        for route in ["/", "/integrations", "/documents"]:
            if client.get(route, base_url="http://127.0.0.1:8791").status_code != 401:
                raise SystemExit("Missing authentication challenge")
        print(
            f"Validated Q8_0 ({backend}), native scan, multilingual retrieval and authentication."
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cpu", action="store_true")
    parser.add_argument("--documents", action="store_true")
    args = parser.parse_args()
    probe(args.cpu, args.documents)
