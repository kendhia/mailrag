#!/usr/bin/env bash
# No host networking, /run, vault, home or credentials are mounted in this test.
set -euo pipefail
cd "$(dirname "$0")/.."
empty=$(mktemp -d)
trap 'rmdir "$empty"' EXIT
bwrap --unshare-all --die-with-parent --new-session --clearenv \
    --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib64 /lib64 --symlink usr/bin /bin \
    --proc /proc --dev /dev --tmpfs /tmp --tmpfs /run \
    --dir /run/mailrag --dir /run/mailrag-reader --dir /run/synthetic-credentials \
    --tmpfs /var/lib/mailrag --ro-bind "$empty" /var/lib/mailrag/index.sqlite.archive \
    --dir /var/lib/mailrag-library --ro-bind "$PWD/.venv" /opt/mailrag/.venv \
    --ro-bind "$PWD/src/mailrag" /opt/mailrag/mailrag \
    --ro-bind "$PWD/tests/service_fixture.py" /opt/mailrag/service_fixture.py \
    --setenv PATH /usr/bin --setenv HOME /var/lib/mailrag --setenv HF_HUB_OFFLINE 1 \
    --setenv OPENBLAS_NUM_THREADS 1 --chdir /opt/mailrag \
    /opt/mailrag/.venv/bin/python -EsB service_fixture.py
