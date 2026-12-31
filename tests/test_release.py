"""Check packaging and public, synthetic artifacts without starting host services."""

import hashlib
import importlib.util
import json
import re
import sqlite3
import subprocess
import tempfile
import tomllib
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from deploy import prepare

from mailrag.search.index_profile import Q8, Q8_SHA, TOKENIZER_SHA, active_profile

ROOT = Path(__file__).parents[1]


class ReleaseTests(unittest.TestCase):
    def test_profile_is_default_and_rejects_untagged_vectors(self):
        with closing(sqlite3.connect(":memory:")) as db:
            self.assertEqual(active_profile(db), Q8)
            db.executescript(
                "CREATE TABLE chunks(vector BLOB); INSERT INTO chunks VALUES(NULL);"
            )
            with self.assertRaises(ValueError):
                active_profile(db)

    def test_asset_pins_match_runtime(self):
        self.assertEqual(prepare.Q8_SHA, Q8_SHA)
        self.assertEqual(prepare.ASSETS["tokenizer.json"][1], TOKENIZER_SHA)
        for url, digest in prepare.ASSETS.values():
            self.assertTrue(url.startswith("https://"))
            self.assertRegex(digest, r"^[a-f0-9]{64}$")
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("urllib.request.urlopen", side_effect=AssertionError("offline")),
        ):
            p = Path(tmp)
            source = p / "inputs"
            source.mkdir()
            (source / "tokenizer.json").write_bytes(b"invalid fixture")
            with self.assertRaises(SystemExit):
                prepare.fetch(
                    p / "tokenizer.json", *prepare.ASSETS["tokenizer.json"], source
                )

    def test_service_and_job_entry_points(self):
        deploy = ROOT / "deploy"
        for script in [ROOT / "install.sh", *deploy.glob("*.sh")]:
            subprocess.run(["bash", "-n", str(script)], check=True)
        modules = set()
        for f in deploy.iterdir():
            if f.suffix in {".sh", ".service"}:
                modules.update(re.findall(r"-EsB -m (mailrag[.\w]+)", f.read_text()))
        self.assertGreaterEqual(len(modules), 7)
        for name in modules:
            with self.subTest(name=name):
                self.assertIsNotNone(importlib.util.find_spec(name))
        for name in ("reader", "search", "embed"):
            unit = (deploy / f"mailrag-{name}.service").read_text()
            self.assertIn("PrivateNetwork=yes", unit)
            self.assertIn("NoNewPrivileges=yes", unit)
        self.assertNotIn("DeviceAllow=", (deploy / "mailrag-embed.service").read_text())
        listen = (deploy / "mailrag-search.socket").read_text()
        self.assertEqual(
            re.findall("ListenStream=(.*)", listen),
            ["127.0.0.1:8791", "127.0.0.1:8792"],
        )

    def test_software_release_has_no_experimental_runtime(self):
        lock = tomllib.loads((ROOT / "uv.lock").read_text())
        pkgs = {p["name"]: p["version"] for p in lock["package"]}
        self.assertTrue(pkgs["mailrag"].startswith("0.1."))
        self.assertFalse(
            {"torch", "onnxruntime", "transformers", "mcp", "kreuzberg"} & pkgs.keys()
        )

    def test_saved_benchmarks_match_fictional_corpus(self):
        data = json.loads((ROOT / "src/mailrag/static/benchmark.json").read_text())
        fixture = (ROOT / "benchmarks/inbox.tsv").read_bytes()
        self.assertEqual(hashlib.sha256(fixture).hexdigest(), data["fixture_sha256"])
        for model in data["models"]:
            groups = model["hybrid"]
            for metric in ["n", "first", "top5"]:
                for keys in [("same", "cross"), ("en", "fr", "ar")]:
                    self.assertEqual(
                        groups["all"][metric], sum(groups[k][metric] for k in keys)
                    )

    def test_clean_checkout_cannot_depend_on_a_personal_home(self):
        for folder in ("docs", "deploy", "src/mailrag/templates"):
            for path in (ROOT / folder).glob("*"):
                if path.is_file() and path.suffix.lower() != ".png":
                    self.assertNotRegex(
                        path.read_text(),
                        r"(/home/[^\s/$]+/|~/Projects/|\.cache/\w+-bench/)",
                    )
