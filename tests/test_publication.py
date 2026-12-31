import hashlib
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import publication as gate


class PublicationTests(unittest.TestCase):
    def test_only_one_existing_public_main_update(self):
        tip, old = "a" * 40, "b" * 40
        line = f"{gate.REF} {tip} {gate.REF} {old}"
        self.assertEqual(gate.target("origin", gate.ORIGIN, [line]), (old, tip))
        for args in [
            ("other", gate.ORIGIN, [line]),
            ("origin", "https://example.org", [line]),
            ("origin", gate.ORIGIN, []),
            ("origin", gate.ORIGIN, [line, line]),
            ("origin", gate.ORIGIN, [line.replace("main", "topic")]),
            ("origin", gate.ORIGIN, [line.replace(old, "0" * 40)]),
        ]:
            with self.subTest(args=args), self.assertRaises(SystemExit):
                gate.target(*args)

    def test_private_data_and_exact_screenshot_review(self):
        image = b"\x89PNG\r\n\x1a\nfixture"
        path = "docs/demo.png"
        allowed = {path + " " + hashlib.sha256(image).hexdigest()}
        gate.inspect_file(path, image, set(), allowed)
        for name, data in [
            (path, image + b"x"),
            ("other.png", image),
            ("data.sqlite-wal", b""),
            (".env.local", b""),
            ("readme.txt", b"Private Fixture"),
            ("demo.txt", b"\0"),
            ("note.txt", b"ya29." + b"q" * 20),
        ]:
            with self.subTest(name=name), self.assertRaises(SystemExit):
                gate.inspect_file(name, data, {"private fixture"}, allowed)

    def test_intermediate_file_still_blocks_after_deletion(self):
        with TemporaryDirectory() as tmp, TemporaryDirectory() as export:
            repo = Path(tmp)
            env = {"PATH": os.environ["PATH"], "HOME": tmp, "GIT_CONFIG_NOSYSTEM": "1"}

            def git(*args):
                return subprocess.check_output(
                    [
                        "git",
                        "-C",
                        tmp,
                        "-c",
                        "user.name=Test",
                        "-c",
                        "user.email=test@example.org",
                        *args,
                    ],
                    env=env,
                )

            git("init", "-q", "-b", "main")
            git("commit", "--allow-empty", "-qm", "base")
            base = git("rev-parse", "HEAD").decode().strip()
            (repo / "note.txt").write_text("fictional marker")
            git("add", "note.txt")
            git("commit", "-qm", "add")
            git("rm", "-q", "note.txt")
            git("commit", "-qm", "remove")
            tip = git("rev-parse", "HEAD").decode().strip()
            with (
                patch.dict(
                    os.environ, env | {"GIT_DIR": str(repo / ".git")}, clear=True
                ),
                patch.object(gate, "ANCHOR", base),
            ):
                commits, rewrite = gate.history(base, tip)
                self.assertEqual(len(commits), 2)
                self.assertFalse(rewrite)
                with self.assertRaisesRegex(SystemExit, "private data"):
                    gate.snapshot(
                        commits[0],
                        Path(export),
                        {"fictional marker"},
                        set(),
                        metadata=True,
                    )

    def test_no_terminal_means_no_publication(self):
        with patch("builtins.open", side_effect=OSError), self.assertRaises(SystemExit):
            gate.confirm("PUBLISH fixture")
