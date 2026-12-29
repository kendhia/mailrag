#!/usr/bin/bash
# Vault is inaccessible to these disposable probes, including the sync identity.
set -euo pipefail
export PATH=/usr/bin:/usr/sbin
[[ $EUID == 0 && $# == 0 ]] || { echo 'Usage: sudo bash deploy/check-q8.sh'; exit 2; }
cd /opt/mailrag
systemctl is-active --quiet mailrag-embed.service
systemctl is-active --quiet mailrag-search.service
systemctl is-active --quiet mailrag-sync.service
for user in mailrag-search mailrag-sync; do
    runuser -u "$user" -- test ! -x /run/mailrag-embed/private
    systemd-run --quiet --pipe --wait --collect --uid="$user" --gid=mailrag \
        --working-directory=/opt/mailrag --setenv=MAILRAG_MODEL_DIR=/opt/mailrag/model \
        --setenv=HF_HUB_OFFLINE=1 --setenv=OPENBLAS_NUM_THREADS=1 \
        -p PrivateNetwork=yes -p RestrictAddressFamilies=AF_UNIX -p ProtectSystem=strict \
        -p PrivateDevices=yes -p ProtectHome=yes -p PrivateTmp=yes -p NoNewPrivileges=yes \
        -p 'CapabilityBoundingSet=' -p LimitCORE=0 -p RuntimeMaxSec=180 \
        -p 'InaccessiblePaths=/var/lib/mailrag /etc/mailrag -/run/mailrag -/run/mailrag-reader' \
        /opt/mailrag/.venv/bin/python -EsB -m mailrag.inference.q8_check
done
