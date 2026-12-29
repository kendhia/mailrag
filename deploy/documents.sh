#!/usr/bin/bash
# One explicit stage per invocation. No automatic imports or timers.
set -euo pipefail
export PATH=/usr/bin:/usr/sbin
umask 027
[[ $EUID == 0 && $# == 1 ]] || { echo 'Usage: sudo bash deploy/documents.sh check|scan|extract|retry|embed'; exit 2; }
mode=$1
app=/opt/mailrag
cd "$app"
if [[ $mode != check ]]; then
    exec 9>/run/mailrag-maintenance.lock
    flock -n 9 || { echo 'Another installer or document job is active.'; exit 1; }
fi
if systemctl is-active --quiet mailrag-takeout mailrag-analytics mailrag-documents; then
    echo 'Wait for import and inventory jobs to finish.'; exit 1
fi
output=/var/lib/mailrag/documents
hidden='-/run/mailrag -/run/mailrag-reader -/etc/mailrag'
mounts=()
families=AF_UNIX
case $mode in
    check|extract|retry)
        # Bubblewrap uses NETLINK_ROUTE to bring up loopback inside its new
        # network namespace. Keep IPv4/IPv6 blocked and both namespaces private.
        families='AF_UNIX AF_NETLINK'
        [[ -x /usr/bin/bwrap && -x /usr/bin/tesseract && -d document-tools/packages ]] || { echo 'Install the optional document tools first.'; exit 1; } ;;
    scan) ;;
    embed) systemctl is-active --quiet mailrag-embed.service || { echo 'Q8 service unavailable.'; exit 1; } ;;
    *) echo 'Expected check, scan, extract, retry or embed.'; exit 2 ;;
esac
if [[ $mode != embed ]]; then hidden+=' -/run/mailrag-embed'; fi
if [[ $mode != check ]]; then
    if [[ $mode == scan ]]; then runuser -u mailrag-sync -- mkdir -p -m750 "$output"; fi
    [[ ! -L $output && $(stat -c '%U:%G:%a' "$output") == mailrag-sync:mailrag:750 ]] || { echo 'Run the scan stage first.'; exit 1; }
    mounts+=(-p BindPaths="$output" -p ReadWritePaths="$output")
    if [[ $mode != embed ]]; then mounts+=(-p BindReadOnlyPaths=/var/lib/mailrag/index.sqlite.archive); fi
fi
systemd-run --quiet --collect --wait --pipe --unit=mailrag-documents \
    --uid=mailrag-sync --gid=mailrag --working-directory="$app" \
    --setenv=MAILRAG_MODEL_DIR="$app/model" --setenv=HF_HUB_OFFLINE=1 --setenv=OPENBLAS_NUM_THREADS=1 \
    -p Nice=15 -p IOWeight=10 -p CPUQuota=150% -p UMask=0027 -p MemoryMax=2G -p TasksMax=96 \
    -p LimitCORE=0 -p CoredumpFilter=0 -p PrivatePIDs=yes -p ProtectProc=invisible \
    -p PrivateNetwork=yes -p "RestrictAddressFamilies=$families" -p NoNewPrivileges=yes \
    -p ProtectHome=yes -p PrivateTmp=yes -p PrivateDevices=yes -p ProtectSystem=strict \
    -p 'CapabilityBoundingSet=' -p 'TemporaryFileSystem=/var/lib/mailrag:ro' \
    -p "InaccessiblePaths=$hidden" "${mounts[@]}" \
    "$app/.venv/bin/python" -EsB -m mailrag.documents.document_worker "$mode"
