"""Fetch verified public assets as the invoking user, never as root."""

import argparse
import hashlib
import os
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

LLAMA = "llama-b13747-bin-ubuntu-vulkan-x64.tar.gz"
WEIGHTS = "embeddinggemma-300M-F32.gguf"
Q8_SHA = "67351f52a2d3985e1e3a05be2c18a82ebd598b456a690c884e016c5073077eb8"
ASSETS = {
    LLAMA: (
        f"https://github.com/ggml-org/llama.cpp/releases/download/b13747/{LLAMA}",
        "6c1b57d0f7f0d9fa9c3be81b80c06b9571f9cfb05150d352b30f387ca20ff36f",
    ),
    WEIGHTS: (
        f"https://huggingface.co/cduk/embeddinggemma-300m-GGUF-with-dense-modules/resolve/16eaef07700282e488368e27b992b8fe5a40c423/{WEIGHTS}",
        "695c5960fa074ccdc7993d9a9d215a20bee20c03f8eba23111caa6de0d0c6991",
    ),
    "tokenizer.json": (
        "https://huggingface.co/onnx-community/embeddinggemma-300m-ONNX/resolve/5090578d9565bb06545b4552f76e6bc2c93e4a66/tokenizer.json",
        "4dda02faaf32bc91031dc8c88457ac272b00c1016cc679757d1c441b248b9c47",
    ),
}
LANGUAGES = {
    "eng": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
    "fra": "ced037562e8c80c13122dece28dd477d399af80911a28791a66a63ac1e3445ca",
    "ara": "e3206d3dc87fd50c24a0fb9f01838615911d25168f4e64415244b67d2bb3e729",
}


def verify(path, expected):
    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != expected:
            raise SystemExit(f"Unexpected checksum: {path.name}. Installation stopped.")


def fetch(destination, url, digest, source):
    print("Checking", destination.name, flush=True)
    if source:
        shutil.copyfile(source / destination.name, destination)
    else:
        with (
            urllib.request.urlopen(url, timeout=120) as response,
            destination.open("xb") as out,
        ):
            if not response.url.startswith("https://"):
                raise SystemExit("Expected HTTPS")
            shutil.copyfileobj(response, out)
    verify(destination, digest)


def prepare(stage, source, documents):
    if os.geteuid() == 0:
        raise SystemExit("Prepare as an ordinary user")
    model = stage / "model/q8"
    model.mkdir(parents=True)
    with tempfile.TemporaryDirectory(dir=stage) as temp:
        work = Path(temp)
        for name, (url, digest) in ASSETS.items():
            fetch(work / name, url, digest, source)
        with tarfile.open(work / LLAMA, "r:gz") as archive:
            archive.extractall(work / "runtime", filter="data")
        runtime = work / "runtime/llama-b13747"
        out = model / "Q8_0.gguf"
        subprocess.run(
            [
                "unshare",
                "-Urn",
                runtime / "llama-quantize",
                work / WEIGHTS,
                out,
                "Q8_0",
                "3",
            ],
            env={"PATH": "/usr/bin", "LD_LIBRARY_PATH": str(runtime)},
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        verify(out, Q8_SHA)
        (work / "tokenizer.json").rename(model / "tokenizer.json")
        dest = model / "llama"
        dest.mkdir()
        for path in [
            runtime / "llama-server",
            *runtime.glob("*.so*"),
            *runtime.glob("LICENSE*"),
        ]:
            if path.is_symlink():
                if path.resolve().parent != runtime:
                    raise SystemExit("Unexpected runtime link")
                (dest / path.name).symlink_to(path.readlink())
            elif path.is_file():
                shutil.copy2(path, dest / path.name)
    if documents:
        languages = stage / "document-tools/languages"
        languages.mkdir(parents=True)
        for lang, digest in LANGUAGES.items():
            name = lang + ".traineddata"
            fetch(
                languages / name,
                "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/87416418657359cb625c412a48b6e1d6d41c29bd/"
                + name,
                digest,
                source,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", type=Path)
    parser.add_argument("--assets", type=Path)
    parser.add_argument("--documents", action="store_true")
    args = parser.parse_args()
    prepare(args.stage, args.assets, args.documents)
