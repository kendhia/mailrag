#!/usr/bin/bash
# Opt in before requesting Takeout. No mailbox, Google token or password is printed.
set -euo pipefail
export PATH=/usr/bin:/usr/sbin
[[ $EUID == 0 ]] || { echo 'Run this installer with sudo.'; exit 1; }
args=()
if (( $# )); then
    [[ $# == 2 && $1 == --since && $2 =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] || { echo 'Usage: enable-takeout.sh [--since YYYY-MM-DD]'; exit 2; }
    [[ $(date -u -d "$2" +%F) == "$2" && $(date -u -d "$2" +%s) -le $(date +%s) ]] || { echo 'Use a valid date no later than today (UTC).'; exit 2; }
    args+=("$2")
fi
exec 9>/run/mailrag-maintenance.lock
flock -n 9 || { echo 'Another job is active.'; exit 1; }
systemctl is-active --quiet mailrag-sync.service || { echo 'Start the sync service first.'; exit 1; }
cd /opt/mailrag
trap 'systemctl start mailrag-sync.service' EXIT
systemctl stop mailrag-sync.service
runuser -u mailrag-sync -- .venv/bin/python -EsB -m mailrag.mail.takeout enable "${args[@]}"
