#!/usr/bin/env bash
set -euo pipefail
umask 077

usage() {
    cat <<'EOF'
Usage: sudo bash install.sh

Install or update the rw-banlist menu from this checkout. This does not
configure the synchronizer or change any running services or schedules.
Run rw-banlist from any directory to configure or manage synchronization.
EOF
}

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

if [[ $# == 1 && ( $1 == -h || $1 == --help ) ]]; then
    usage
    exit 0
fi
if (( $# )); then
    usage >&2
    die 'Unknown option. Synchronizer settings are managed in rw-banlist.'
fi
(( EUID == 0 )) || die 'Run on the target server with sudo.'

name=remnawave-ip-sync
app=/opt/$name
setup=$app/setup
launcher=/usr/local/bin/rw-banlist
src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
files=("$src/configure.sh" "$src/sync_shared_lists.py")
templates=("$src/systemd/$name.service" "$src/systemd/$name.timer"
           "$src/systemd/first-run.sh" "$src/systemd/sync-history.py")
for file in "$src/rw-banlist" "${files[@]}" "${templates[@]}"; do
    [[ -f $file ]] || die "Missing ${file#"$src/"} next to install.sh. Run from a complete checkout."
done

# Serialize payload updates with service configuration.
exec 9>"/run/$name.install.lock"
flock -n 9 || die 'An installation or configuration is already running.'
if [[ -e $launcher || -L $launcher ]]; then
    [[ -L $launcher && $(readlink -- "$launcher") == "$app/rw-banlist" ]] ||
        die "$launcher already exists and is not the rw-banlist launcher."
fi

install -d -o root -g root -m 0755 -- "$app" "$setup" "$setup/systemd"
# The setup payload is separate from the live script used by the oneshot.
install -o root -g root -m 0644 -- "${files[@]}" "$setup/"
install -o root -g root -m 0644 -- "${templates[@]}" "$setup/systemd/"
install -o root -g root -m 0755 -- "$src/rw-banlist" "$app/"
if [[ ! -L $launcher ]]; then
    if [[ ! -d ${launcher%/*} ]]; then
        install -d -o root -g root -m 0755 -- "${launcher%/*}"
    fi
    ln -sT -- "$app/rw-banlist" "$launcher"
fi
printf 'Menu installed. Run rw-banlist to configure or manage synchronization.\n'
