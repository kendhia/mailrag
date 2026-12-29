#!/usr/bin/bash
# Run as your ordinary user. The shell opens each MBOX before elevation. Only the
# existing descriptor crosses into the private, network-isolated import service.
set -euo pipefail
export PATH=/usr/bin:/usr/sbin
mode=import
if [[ ${1:-} == --reconcile ]]; then
    mode=reconcile
    shift
fi
[[ $EUID != 0 && $# -gt 0 ]] || { echo 'Usage: bash deploy/import-takeout.sh [--reconcile] file.mbox [file2.mbox ...]'; exit 1; }
for archive in "$@"; do
    [[ -f $archive && -r $archive && -s $archive ]] || { echo 'Expected a readable, nonempty MBOX file.'; exit 1; }
done
for archive in "$@"; do
    if systemctl is-active --quiet mailrag-documents; then echo 'Wait for document jobs to finish.'; exit 1; fi
    # Deliberately open as the caller: root must not resolve the supplied archive path.
    # shellcheck disable=SC2024
    sudo -k /usr/bin/flock -n /run/mailrag-maintenance.lock /usr/bin/systemd-run --quiet --wait --pipe --collect --unit=mailrag-takeout \
        --uid=mailrag-sync --gid=mailrag --working-directory=/opt/mailrag \
        --setenv=MAILRAG_MODEL_DIR=/opt/mailrag/model --setenv=HF_HUB_OFFLINE=1 \
        --setenv=HF_HUB_DISABLE_TELEMETRY=1 -p UMask=0027 -p Nice=10 \
        -p PrivateNetwork=yes -p RestrictAddressFamilies=AF_UNIX -p NoNewPrivileges=yes \
        -p ProtectHome=yes -p PrivateTmp=yes -p PrivateDevices=yes -p ProtectSystem=strict \
        -p ReadWritePaths=/var/lib/mailrag -p LimitCORE=0 \
        -p 'InaccessiblePaths=-/var/lib/mailrag/google-token.json -/var/lib/mailrag/.config -/run/mailrag' \
        /opt/mailrag/.venv/bin/python -EsB -m mailrag.mail.takeout "$mode" < "$archive"
done
