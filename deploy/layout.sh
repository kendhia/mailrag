# Sourced by both the unprivileged preflight and system installer.
# Never move a writable environment or hardlink files across a privilege boundary.
copy_release() {
    local stage=$1 new=$2 part
    local parts=(mailrag model .venv/lib .venv/pyvenv.cfg)
    install -d -m755 "$new" "$new/.venv" "$new/.venv/bin"
    if [[ -d $stage/document-tools ]]; then parts+=(document-tools); fi
    for part in "${parts[@]}"; do
        [[ ! -L $stage/$part ]] || return 1
        rsync -rl --safe-links --exclude=__pycache__ --chmod=D755,F644 --perms "$stage/$part" "$new/$(dirname "$part")/"
    done
    ln -s /usr/bin/python3 "$new/.venv/bin/python"
    chmod 755 "$new/model/q8/llama/llama-server"
    install -m644 /dev/null "$new/.release-v01"
}
