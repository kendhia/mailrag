#!/usr/bin/env bash
# Run only inside an exported source snapshot. No real credentials or vault.
set -euo pipefail
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_PREFIX GIT_OBJECT_DIRECTORY VIRTUAL_ENV
export UV_PROJECT_ENVIRONMENT="$PWD/.venv" UV_LINK_MODE=copy UV_NO_CONFIG=1
export PYTHONPATH="$PWD/src" PYTHONDONTWRITEBYTECODE=1 HF_HUB_OFFLINE=1 OPENBLAS_NUM_THREADS=1
bash scripts/check-fast.sh
uvx --offline bandit==1.9.3 -q -lll -r src deploy scripts
uv audit --locked
# Resolve the exact optional parser pins separately, without installing wheels.
optional=$(mktemp -d)
trap 'rm -rf -- "$optional"' EXIT
python3 -I - "$optional" <<'PY'
import json, re, sys
from pathlib import Path
lines=Path('deploy/documents-requirements.txt').read_text().replace('\\\n',' ').splitlines()
pins=[]
for line in lines:
    if not re.fullmatch(r'[\w.-]+==[\w.]+(?:\s+--hash=sha256:[a-f0-9]{64})+',line.strip()):
        sys.exit('Unexpected document requirement; review the optional audit.')
    pins.append(line.split()[0])
if not pins: sys.exit('Missing document dependencies')
(Path(sys.argv[1])/'pyproject.toml').write_text('[project]\nname="document-audit"\nversion="0"\nrequires-python=">=3.12,<3.15"\ndependencies='+json.dumps(pins))
PY
(cd "$optional" && uv audit)
uv sync --locked --no-build --no-install-project --python /usr/bin/python3
c++ -std=c++17 -O3 -mavx2 -mf16c -mfma -fPIC -shared src/mailrag/inference/vector_scan.cpp -o src/mailrag/inference/mailrag_scan_kernel.so
.venv/bin/python -B -W error::ResourceWarning -m unittest discover -s tests -t . -q
bash tests/check_services.sh
uv run --locked --no-build --with mcp==2.4.0 python -B -m tests.check_integrations
systemd-analyze verify deploy/*.service deploy/*.socket
bash install.sh --help
if bash install.sh --check --cpu </dev/null >"$optional/refusal" 2>&1; then
    echo 'Installer unexpectedly accepted unattended model setup.' >&2; exit 1
fi
grep -q 'Stopped before downloading' "$optional/refusal"
