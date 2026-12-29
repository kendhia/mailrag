#!/usr/bin/bash
# Optional incremental attachment and language inventory for the web vault.
set -euo pipefail
export PATH=/usr/bin:/usr/sbin
umask 027
[[ $EUID == 0 && $# == 0 ]] || { echo 'Usage: sudo bash deploy/analytics.sh'; exit 2; }
exec 9>/run/mailrag-maintenance.lock
flock -n 9 || { echo 'Another job is active.'; exit 1; }
if systemctl is-active --quiet mailrag-takeout mailrag-documents; then
    echo 'Wait for Takeout jobs to finish first.'; exit 1
fi
output=/var/lib/mailrag/analytics
runuser -u mailrag-sync -- mkdir -p -m750 "$output"
[[ ! -L $output && $(stat -c '%U:%G:%a' "$output") == mailrag-sync:mailrag:750 ]] || exit 1
systemd-run --quiet --collect --wait --pipe --unit=mailrag-analytics \
    --uid=mailrag-sync --gid=mailrag --working-directory=/opt/mailrag \
    -p Nice=15 -p IOWeight=10 -p UMask=0027 -p MemoryMax=1G -p LimitCORE=0 \
    -p PrivateNetwork=yes -p RestrictAddressFamilies=AF_UNIX -p NoNewPrivileges=yes \
    -p ProtectHome=yes -p PrivateTmp=yes -p PrivateDevices=yes -p ProtectSystem=strict \
    -p 'CapabilityBoundingSet=' -p 'TemporaryFileSystem=/var/lib/mailrag:ro' \
    -p BindReadOnlyPaths=/var/lib/mailrag/index.sqlite.archive -p BindPaths="$output" \
    -p ReadWritePaths="$output" -p 'InaccessiblePaths=-/run/mailrag -/run/mailrag-reader -/etc/mailrag' \
    /opt/mailrag/.venv/bin/python -EsB -m mailrag.insights.inventory
