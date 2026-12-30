#!/usr/bin/env bash
# Build and verify the release unprivileged. Only system integration uses sudo.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
src=$PWD
mode=install
backend=auto
accepted=no
assets=()
documents=()
while (($#)); do
    case $1 in
        --check|--update) [[ $mode == install ]] || exit 2; mode=${1#--} ;;
        --cpu) backend=cpu ;;
        --accept-gemma-terms) accepted=yes ;;
        --documents) documents=(--documents) ;;
        --assets) [[ $# -ge 2 ]] || exit 2; assets=(--assets "$(realpath -e -- "$2")"); shift ;;
        --help) echo 'Usage: ./install.sh [--check | --update] [--cpu] [--documents] [--assets DIR] [--accept-gemma-terms]'; exit ;;
        *) echo 'Unknown option; see ./install.sh --help.' >&2; exit 2 ;;
    esac
    shift
done
[[ $EUID != 0 && $(uname -sm) == 'Linux x86_64' ]] || { echo 'Run as a regular user on Linux x86-64.'; exit 1; }
if [[ $mode == install && ( -e /opt/mailrag || -e /var/lib/mailrag ) ]]; then echo 'Existing installation detected. Nothing changed.'; exit 1; fi
for tool in uv c++ unshare rsync; do command -v "$tool" >/dev/null || { echo "Missing $tool"; exit 1; }; done
if [[ $mode != check ]]; then
    [[ -d /run/systemd/system ]] || { echo 'Requires systemd.'; exit 1; }
    for tool in sudo systemctl systemd-analyze systemd-run ss openssl runuser useradd groupadd nologin flock; do command -v "$tool" >/dev/null || { echo "Missing $tool"; exit 1; }; done
    (( $(systemctl --version | awk 'NR==1 {print $2}') >= 257 )) || { echo 'Requires systemd 257+ for private PID namespaces.'; exit 1; }
fi
if ((${#documents[@]})); then
    [[ -x /usr/bin/tesseract && -x /usr/bin/bwrap ]] || { echo 'Install Tesseract 5 and bubblewrap first.'; exit 1; }
fi
for flag in avx2 f16c fma; do grep -qw "$flag" /proc/cpuinfo || { echo "Missing CPU feature: $flag"; exit 1; }; done
/usr/bin/python3 -I -B - <<'PY'
import sqlite3,sys
if not (3,12)<=sys.version_info[:2]<(3,15):raise SystemExit('Requires system Python 3.12–3.14')
sqlite3.connect(':memory:').execute('CREATE VIRTUAL TABLE probe USING fts5(text)')
PY
unshare -Urn true || { echo 'Unprivileged user and network namespaces required.'; exit 1; }
printf '%s\n' 'The Apache license for Mailrag does not cover EmbeddingGemma.' \
    'Gemma Terms of Use: https://gemma.ai/resources/terms/' \
    'Prohibited Use Policy: https://gemma.ai/resources/prohibited-use/'
if [[ $accepted != yes ]]; then
    if [[ ! -t 0 ]] || ! read -r -p 'Do you accept these terms? Type yes to continue: ' answer || [[ $answer != yes ]]; then
        echo 'Stopped before downloading. For unattended setup, review the terms before using --accept-gemma-terms.' >&2
        exit 1
    fi
fi
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
export UV_PROJECT_ENVIRONMENT=$stage/.venv UV_LINK_MODE=copy UV_NO_CONFIG=1 UV_PYTHON_DOWNLOADS=never
uv sync --locked --no-build --no-install-project --python /usr/bin/python3
rsync -r --exclude=__pycache__ --no-links "$src/src/mailrag" "$stage/"
install -m644 LICENSE THIRD_PARTY.md "$stage/mailrag/"
c++ -std=c++17 -O3 -mavx2 -mf16c -mfma -fPIC -shared src/mailrag/inference/vector_scan.cpp -o "$stage/mailrag/inference/mailrag_scan_kernel.so"
/usr/bin/python3 -IB deploy/prepare.py "$stage" "${assets[@]}" "${documents[@]}"
if ((${#documents[@]})); then
    uv pip install --python /usr/bin/python3 --target "$stage/document-tools/packages" --only-binary :all: --require-hashes -r deploy/documents-requirements.txt
fi
source deploy/layout.sh
copy_release "$stage" "$stage/test-release"
cp deploy/probe.py "$stage/test-release/"
probe=()
if [[ $backend == cpu ]]; then probe=(--cpu); fi
(cd "$stage/test-release" && HF_HUB_OFFLINE=1 OPENBLAS_NUM_THREADS=1 unshare -Urn .venv/bin/python -EsB probe.py "${probe[@]}" "${documents[@]}")
if [[ $mode == check ]]; then echo 'Preflight complete. No services changed.'; exit; fi
sudo -k /usr/bin/bash "$src/deploy/system.sh" "$stage" "$mode" "$backend"
