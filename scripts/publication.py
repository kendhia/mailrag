"""Local checks for the maintainer's public source checkout. Never runs git push."""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ORIGIN = "https://github.com/kendhia/mailrag.git"
REF = "refs/heads/main"
ANCHOR = "5269305fbb7e7520d10b1190d2eeb0a951cc5bf3"
FORBIDDEN = re.compile(
    r"(^|/)(\.env(?:\..*)?|\.venv|\.git|\.ssh|\.aws|__pycache__|id_rsa|credentials[^/]*|client_secret[^/]*|google-(token|client)\.json|gmail-sync\.json|password)(/|$)|\.(db|sqlite\d?)(?:[.-].*)?$|\.(pem|key|p12|mbox|eml|log|gguf|onnx|safetensors|zip|tar|gz|so|bundle|pyc|bak|csv)$",
    re.I,
)
PRIVATE = re.compile(
    r"/home/[\w.-]+/|[\w.-]+\.ts\.net\b|-----BEGIN [A-Z ]*PRIVATE KEY-----|\bya29\.[\w-]{12,}|\bGOCSPX-[\w-]{12,}",
    re.I,
)
SENSITIVE = re.compile(
    r"^(deploy/|install\.sh|scripts/|\.git|uv\.lock|pyproject|docs/.*\.png)|/(clients|inference)/|(?:web|gmail|vault|sandbox|archive_store|index_profile)\.py$"
)


def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args])


def require(ok, message):
    if not ok:
        raise SystemExit("Blocked: " + message)


def target(remote, url, lines):
    require((remote, url) == ("origin", ORIGIN), "unexpected publication destination")
    require(
        len(lines) == 1 and len(lines[0].split()) == 4,
        "expected exactly one branch update",
    )
    source, tip, dest, old = lines[0].split()
    require(
        source == dest == REF
        and all(re.fullmatch("[0-9a-f]{40}", v) and int(v, 16) for v in (tip, old)),
        "only existing main to main is permitted",
    )
    return old, tip


def history(old, tip):
    for rev in (old, tip):
        require(
            subprocess.run(
                [
                    "git",
                    "--no-replace-objects",
                    "merge-base",
                    "--is-ancestor",
                    ANCHOR,
                    rev,
                ]
            ).returncode
            == 0,
            "unknown public history; fetch origin and review",
        )
    span = f"{old}..{tip}"
    require(
        not git("rev-list", "--merges", span), "merge history requires separate review"
    )
    commits = git("rev-list", "--reverse", span).decode().splitlines()
    require(commits, "no new commits or attempted rollback")
    return commits, git("merge-base", old, tip).decode().strip() != old


def inspect_text(text, patterns):
    text = text.replace("your-host.your-tailnet.ts.net", "")
    require(
        not PRIVATE.search(text) and not any(s in text.casefold() for s in patterns),
        "possible private data; inspect locally",
    )


def inspect_file(name, data, patterns, reviewed):
    inspect_text(name, patterns)
    require(not FORBIDDEN.search(name), "forbidden file type")
    if name.lower().endswith(".png") or b"\0" in data:
        digest = hashlib.sha256(data).hexdigest()
        require(
            name.startswith("docs/")
            and name.endswith(".png")
            and data.startswith(b"\x89PNG\r\n\x1a\n")
            and f"{name} {digest}" in reviewed,
            "binary or unreviewed screenshot",
        )
    else:
        inspect_text(data.decode("utf-8"), patterns)


def snapshot(rev, root, patterns, reviewed, *, full=False, metadata=False):
    changed = (
        set(
            git(
                "diff-tree",
                "--no-commit-id",
                "--name-only",
                "--no-renames",
                "--diff-filter=AMT",
                "-r",
                "-z",
                rev + "^",
                rev,
            ).split(b"\0")
        )
        if not full
        else None
    )
    if metadata:
        message = git("show", "-s", "--format=%an <%ae>%n%cn <%ce>%n%B", rev).decode()
        inspect_text(message, patterns)
        (root / "commit-message.txt").write_text(message)
    for row in git("ls-tree", "-rlz", rev).split(b"\0"):
        if not row:
            continue
        info, path = row.split(b"\t", 1)
        if changed is not None and path not in changed:
            continue
        mode, kind, oid, size = info.split()
        name = path.decode()
        require(
            kind == b"blob"
            and mode in (b"100644", b"100755")
            and int(size) <= 1024 * 1024,
            "symlink, submodule or large object",
        )
        require(
            re.fullmatch(r"[\w./-]+", name)
            and not name.startswith(("/", "-"))
            and ".." not in Path(name).parts
            and name != "commit-message.txt",
            "unsafe path",
        )
        data = git("cat-file", "blob", oid)
        inspect_file(name, data, patterns, reviewed)
        out = root / name
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        out.chmod(int(mode, 8) & 0o777)
    scan = subprocess.check_output(
        [
            "uvx",
            "--offline",
            "detect-secrets==1.5.0",
            "scan",
            "--all-files",
            "--no-verify",
        ],
        cwd=root,
    )
    for name, hits in json.loads(scan)["results"].items():
        for hit in hits:
            require(
                f"{name} {hit['hashed_secret']}" in reviewed,
                f"possible {hit['type']} in {name}:{hit['line_number']}",
            )
    if metadata:
        (root / "commit-message.txt").unlink()


def confirm(prompt):
    try:
        with open("/dev/tty") as tty:
            print(f"Type {prompt} to continue: ", file=sys.stderr, end="", flush=True)
            require(tty.readline().strip() == prompt, "not confirmed")
    except OSError:
        raise SystemExit("Blocked: interactive terminal required") from None


def run():
    mode, *args = sys.argv[1:]
    require(mode in ("commit", "review", "push"), "unknown mode")
    local = Path(git("rev-parse", "--absolute-git-dir").decode().strip())
    patterns = {
        s.casefold() for s in (local / "mailrag-patterns").read_text().splitlines() if s
    }
    reviewed = set((local / "mailrag-reviewed").read_text().splitlines())
    require(patterns, "configure local privacy checks")
    if mode == "commit":
        subprocess.run(["git", "diff", "--cached", "--check"], check=True)
        with TemporaryDirectory() as tmp:
            snapshot(
                git("write-tree").decode().strip(),
                Path(tmp),
                patterns,
                reviewed,
                full=True,
            )
            subprocess.run(["bash", "scripts/check-fast.sh"], cwd=tmp, check=True)
        return
    if mode == "push":
        old, tip = target(*args, sys.stdin.read().splitlines())
    else:
        old, tip = (
            git("rev-parse", r).decode().strip() for r in ("origin/main", "main")
        )
    commits, rewrite = history(old, tip)
    require(git("rev-parse", "main").decode().strip() == tip, "main moved")
    for rev in commits:
        with TemporaryDirectory() as tmp:
            snapshot(rev, Path(tmp), patterns, reviewed, metadata=True)
        subprocess.run(["git", "diff", "--check", rev + "^", rev], check=True)
        print(
            git(
                "show", "--format=%h %s", "--name-status", "--no-renames", rev
            ).decode(),
            flush=True,
        )
    paths = git("diff", "--name-only", old, tip).decode().splitlines()
    print(
        "Review sensitive changes:",
        *[p for p in paths if SENSITIVE.search(p)],
        flush=True,
    )
    with TemporaryDirectory() as tmp:
        snapshot(tip, Path(tmp), patterns, reviewed, full=True)
        subprocess.run(["bash", "scripts/check-release.sh"], cwd=tmp, check=True)
    print(f"Checked {old[:12]} -> {tip[:12]} ({len(commits)} commits)", flush=True)
    if mode == "push":
        if rewrite:
            confirm("REWRITE " + old[:12])
        confirm("PUBLISH " + tip[:12])


if __name__ == "__main__":
    run()
