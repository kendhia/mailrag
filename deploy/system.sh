#!/usr/bin/bash
# System integration only. Never run project code or compilers as root.
set -Eeuo pipefail
export PATH=/usr/bin:/usr/sbin
umask 077
[[ $EUID == 0 && ${SUDO_UID:-} =~ ^[1-9][0-9]*$ && $# == 3 ]] || { echo 'Use ./install.sh as a regular user.'; exit 2; }
stage=$1 mode=$2 backend=$3
[[ $mode == install || $mode == update ]] && [[ $backend == cpu || $backend == auto ]] || exit 2
[[ $stage == /* && ! -L $stage && $(stat -c '%u:%a' "$stage") == "$SUDO_UID:700" ]] || exit 2
base=$(cd -- "$(dirname -- "$0")" && pwd -P)
owner=$(id -nu "$SUDO_UID")
app=/opt/mailrag
data=/var/lib/mailrag
etc=/etc/mailrag
units=/etc/systemd/system
services=(mailrag-embed.service mailrag-reader.service mailrag-sync.service mailrag-search.socket mailrag-search.service)
cd /
exec 9>/run/mailrag-maintenance.lock
flock -n 9 || { echo 'Another job is active.'; exit 1; }
if systemctl is-active --quiet mailrag-takeout mailrag-analytics mailrag-documents; then echo 'Wait for background imports to finish.'; exit 1; fi
if [[ $mode == install ]]; then
    for x in "$app" "$data" "$etc" /var/lib/mailrag-library "${services[@]/#/$units/}"; do
        if [[ -e $x || -L $x ]]; then echo "Refusing to overwrite $x"; exit 1; fi
    done
    if getent group mailrag >/dev/null || getent passwd mailrag-sync >/dev/null || getent passwd mailrag-search >/dev/null || getent passwd mailrag-embed >/dev/null; then echo 'Refusing existing service identities.'; exit 1; fi
    if [[ -n $(ss -H -ltn 'sport = :8791 or sport = :8792') ]]; then echo 'Local ports 8791 and 8792 must be available.'; exit 1; fi
else
    [[ ! -L $app && $(stat -c %u "$app") == 0 && -f $app/.release-v01 && -f $etc/web.env ]] || { echo 'Not a compatible v0.1 installation.'; exit 1; }
    if [[ -d $app/document-tools && ! -d $stage/document-tools ]]; then echo 'Include --documents to retain installed parsers.'; exit 1; fi
    for unit in "${services[@]}"; do
        [[ ! -L $units/$unit && -f $units/$unit ]] || exit 1
        systemctl is-active --quiet "$unit" || { echo "Start $unit before updating."; exit 1; }
    done
fi
work=$(mktemp -d /opt/.mailrag-stage.XXXXXXXX)
new=$work/app
trap 'if [[ ! -e $work/previous ]]; then rm -rf -- "$work"; fi' EXIT
install -d -m755 "$work/units" "$work/old-units"
# shellcheck source=deploy/layout.sh
source "$base/layout.sh"
copy_release "$stage" "$new"
for unit in "${services[@]}"; do
    install -m644 "$base/$unit" "$work/units/$unit"
    if [[ $mode == update ]]; then install -m644 "$units/$unit" "$work/old-units/$unit"; fi
done
# Only grant one render node. CPU remains usable without a render group or driver.
render=''
if [[ $backend == auto ]]; then
    for device in /dev/dri/renderD*; do
        [[ -c $device && $device =~ ^/dev/dri/renderD[0-9]+$ ]] || continue
        group=$(stat -c '%G' "$device")
        [[ $group == render ]] || continue
        render=$device; break
    done
fi
if [[ -n $render ]]; then
    printf '\n[Service]\nSupplementaryGroups=render\nDeviceAllow=%s rw\n' "$render" >> "$work/units/mailrag-embed.service"
else
    printf '\n[Service]\nEnvironment=MAILRAG_CPU_ONLY=1\n' >> "$work/units/mailrag-embed.service"
fi
rollback() {
    trap - ERR INT TERM
    set +e
    echo 'Release check failed. Stopping services; vault and credentials retained.' >&2
    systemctl stop "${services[@]}"
    if [[ $mode == update ]]; then
        if [[ -d $work/previous ]]; then
            if [[ -e $app ]]; then mv -T "$app" "$work/failed" || exit 1; fi
            mv -T "$work/previous" "$app" || exit 1
            install -m644 "$work/old-units/"* "$units/" || exit 1
        fi
        systemctl daemon-reload && systemctl start "${services[@]}" || echo 'Inspect service states before retrying.' >&2
    else
        systemctl disable "${services[@]}"
    fi
    exit 1
}
if [[ $mode == install ]]; then
    groupadd --system mailrag
    for role in search sync; do
        useradd --system --no-create-home --home-dir /nonexistent --shell "$(command -v nologin)" -g mailrag "mailrag-$role"
    done
    install -d -m700 "$etc"
    install -d -m750 -o mailrag-sync -g mailrag "$data"
    install -d -m700 -o mailrag-sync -g mailrag "$data/.config" "$data/.config/mailrag" "$data/index.sqlite.archive"
    openssl rand -hex 24 > "$etc/password"
    printf 'MAILRAG_OWNER=\nMAILRAG_HOST=localhost\n' > "$etc/web.env"
fi
trap rollback ERR INT TERM
if [[ $mode == update ]]; then
    systemctl stop "${services[@]}"
    mv -T "$app" "$work/previous"
fi
mv -T "$new" "$app"
install -m644 "$work/units/"* "$units/"
systemd-analyze verify "${services[@]/#/$units/}"
systemctl daemon-reload
systemctl enable --now "${services[@]}"
test -S /run/mailrag-embed/encode.sock
for ((i=0;i<40;i++)); do
    if [[ -S /run/mailrag/gmail.sock && -S /run/mailrag-reader/reader.sock ]]; then break; fi
    sleep .5
done
test -S /run/mailrag/gmail.sock
runuser -u mailrag-search -- test -w /run/mailrag-reader/reader.sock
runuser -u mailrag-search -- test ! -x "$data/index.sqlite.archive"
runuser -u mailrag-sync -- test ! -x /var/lib/mailrag-library
runuser -u "$owner" -- test ! -r "$etc/password"
/usr/bin/bash "$base/check-q8.sh"
if [[ -d $app/document-tools ]]; then /usr/bin/bash "$base/documents.sh" check 9>&-; fi
runuser -u "$owner" -- /usr/bin/python3 -IB - <<'PY'
from http.client import HTTPConnection
for path in ('/', '/integrations', '/documents'):
    conn=HTTPConnection('127.0.0.1',8791,timeout=10)
    conn.request('GET',path)
    if conn.getresponse().status!=401:raise SystemExit('Expected authentication challenge')
    conn.close()
PY
trap - ERR INT TERM
if [[ $mode == update ]]; then rm -rf -- "$work/previous"; fi
echo 'Mailrag v0.1 ready at http://127.0.0.1:8791/ · see README.md for sign-in.'
