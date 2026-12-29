"""Run parsers without the archive, derived index, credentials or service sockets."""

import json
import os
import signal
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from mailrag.documents.document_extract import MAX_INPUT, MAX_PIXELS, MAX_REPLY

ROOT = Path("/opt/mailrag/document-tools")


@contextmanager
def reap_helpers():
    # PrivatePIDs makes the serial document worker PID 1. Popen waits for
    # bwrap itself, not orphaned helpers adopted by the namespace init.
    try:
        yield
    finally:
        if os.getpid() == 1:
            try:
                while os.waitpid(-1, os.WNOHANG)[0]:
                    pass
            except ChildProcessError:
                pass


def sandbox(data, kind, tools=ROOT, timeout=90):
    try:
        return invoke(data, kind, tools, timeout)
    except ValueError:
        # A bad file must not stop the queue, but a broken sandbox must not
        # be mistaken for thousands of bad files. Probe with synthetic bytes.
        if kind != "check":
            try:
                if invoke(b"probe", "txt", tools, 10) != [["Text", "probe", False]]:
                    raise ValueError
            except (ValueError, TimeoutError) as exc:
                raise RuntimeError("Document sandbox unavailable") from exc
        raise


def invoke(data, kind, tools, timeout):
    if len(data) > MAX_INPUT:
        raise ValueError
    args = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--die-with-parent",
        "--ro-bind",
        "/usr",
        "/usr",
        "--tmpfs",
        "/usr/local",
        "--symlink",
        "usr/lib",
        "/lib",
        "--symlink",
        "usr/lib64" if Path("/usr/lib64").exists() else "usr/lib",
        "/lib64",
        "--symlink",
        "usr/bin",
        "/bin",
        "--ro-bind",
        "/etc/fonts",
        "/etc/fonts",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--size",
        str(64 * 1024 * 1024),
        "--tmpfs",
        "/tmp",
        "--ro-bind",
        str(tools / "packages"),
        "/packages",
        "--ro-bind",
        str(tools / "languages"),
        "/languages",
        "--ro-bind",
        str(Path(__file__).with_name("document_extract.py")),
        "/extract.py",
        "--chdir",
        "/tmp",
        "/usr/bin/python3",
        "-IBS",
        "/extract.py",
        kind,
    ]
    env = {
        "PATH": "/usr/bin",
        "HOME": "/tmp",
        "LC_ALL": "C.UTF-8",
        "OPENBLAS_NUM_THREADS": "1",
        "RAYON_NUM_THREADS": "1",
        "OMP_THREAD_LIMIT": "1",
        "OPENCV_IO_MAX_IMAGE_PIXELS": str(MAX_PIXELS),
    }
    with (
        reap_helpers(),
        tempfile.TemporaryFile() as output,
        subprocess.Popen(
            args,
            env=env,
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as proc,
    ):
        try:
            proc.communicate(data, timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            raise TimeoutError from None
        if proc.returncode or output.tell() > MAX_REPLY:
            raise ValueError("Extraction failed")
        output.seek(0)
        result = json.loads(output.read(MAX_REPLY + 1))
    if not isinstance(result, list) or len(result) > 10000:
        raise ValueError
    for row in result:
        if not isinstance(row, list) or len(row) != 3:
            raise ValueError
        label, text, used = row
        if (
            not isinstance(label, str)
            or len(label) > 160
            or not isinstance(text, str)
            or not text
            or type(used) is not bool
        ):
            raise ValueError
        (label + text).encode("utf8")
    return result
