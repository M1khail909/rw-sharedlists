#!/usr/bin/env bash
set -euo pipefail
umask 077

usage() {
    cat <<'EOF'
Usage: bash <(curl -fsSL https://raw.githubusercontent.com/M1khail909/rw-sharedlists/main/install.sh)
       sudo bash install.sh

The GitHub command clones the project and installs the latest stable Git tag,
or main if there are no stable tags yet. It opens the menu on a terminal if
not configured yet. A local checkout installs files without Git auto-updates.
Neither mode changes saved panel settings or schedules.
EOF
}

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

if [[ $# == 1 && ( $1 == -h || $1 == --help ) ]]; then
    usage
    exit 0
fi

name=remnawave-ip-sync
app=/opt/rw-sharedlists
setup=$app/setup
launcher=/usr/local/bin/rw-banlist
upstream=https://github.com/M1khail909/rw-sharedlists.git
bootstrap_url=https://raw.githubusercontent.com/M1khail909/rw-sharedlists/main/install.sh

check_destination() {
    local dir
    for dir in "$app" "$setup" "$setup/systemd"; do
        [[ ! -L $dir ]] || die "Unexpected symlink at $dir."
    done
    if [[ -e $launcher || -L $launcher ]]; then
        [[ -L $launcher && $(readlink -- "$launcher") == "$app/rw-banlist" ]] ||
            die "$launcher already exists and is not the rw-banlist launcher."
    fi
}

link_launcher() {
    if [[ ! -L $launcher ]]; then
        if [[ ! -d ${launcher%/*} ]]; then
            install -d -o root -g root -m 0755 -- "${launcher%/*}"
        fi
        ln -sT -- "$app/rw-banlist" "$launcher"
    fi
}

install_from_git() (
    (( EUID == 0 )) || die 'Run on the target server with sudo.'
    command -v git >/dev/null || die 'Git is required for installation from GitHub.'
    /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
        die 'Python 3.11+ is required at /usr/bin/python3.'
    check_destination
    if [[ -d $app/repo.git ]]; then
        /usr/bin/python3 -I "$setup/self_update.py"
    else
        install -d -o root -g root -m 0755 -- "$app"
        work=$(mktemp -d "$app/.clone.XXXXXXXX")
        trap 'rm -rf -- "$work"' EXIT
        trap 'exit 130' INT
        trap 'exit 143' TERM
        trap 'exit 129' HUP
        git_clean() {
            env -i PATH="$PATH" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
                GIT_TERMINAL_PROMPT=0 git -c core.hooksPath=/dev/null \
                -c http.lowSpeedLimit=1 -c http.lowSpeedTime=30 "$@"
        }
        git_clean clone --bare --single-branch --branch main --no-tags -- "$upstream" "$work/repo.git" ||
            die 'Could not clone the project from GitHub.'
        git_clean --git-dir "$work/repo.git" show refs/heads/main:self_update.py > "$work/self_update.py" ||
            die 'The Git clone does not contain the updater. Check that the installer was published to main.'
        /usr/bin/python3 -I "$work/self_update.py" --bootstrap "$work/repo.git"
    fi
    exec 9>"/run/$name.install.lock"
    flock -n 9 || die 'An installation or configuration is already running.'
    check_destination
    [[ -x $app/rw-banlist ]] || die 'The installed launcher is missing.'
    link_launcher
    printf 'Menu installed. Run rw-banlist to configure or manage synchronization.\n'
)

run_as_root() (
    command -v sudo >/dev/null || die 'Run as root or install sudo.'
    work=$(mktemp -d)
    trap 'rm -rf -- "$work"' EXIT
    # sudo closes process-substitution descriptors. Give it a regular script file.
    curl --disable --fail --silent --show-error --proto '=https' \
        --connect-timeout 10 --max-time 30 --max-filesize 1048576 \
        --output "$work/install.sh" -- "$bootstrap_url" || die 'Could not download the installer.'
    [[ -s $work/install.sh ]] || die 'GitHub returned an empty installer.'
    sudo -- /bin/bash "$work/install.sh" --clone
)

if [[ $# == 1 && $1 == --clone ]]; then
    install_from_git
    exit 0
fi
if (( $# )); then
    usage >&2
    die 'Unknown option. Synchronizer settings are managed in rw-banlist.'
fi
if [[ ${BASH_SOURCE[0]} == /dev/fd/* || -p ${BASH_SOURCE[0]} ]]; then
    if (( EUID == 0 )); then install_from_git; else run_as_root; fi
    if [[ -t 0 && -t 1 && ! -f /etc/$name/config.env ]]; then
        exec "$launcher"
    fi
    exit 0
fi

(( EUID == 0 )) || die 'Run on the target server with sudo.'
src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
files=("$src/configure.sh" "$src/sync_shared_lists.py" "$src/self_update.py")
templates=("$src/systemd/$name.service" "$src/systemd/$name.timer"
           "$src/systemd/first-run.sh" "$src/systemd/sync-history.py"
           "$src/systemd/$name-update.service" "$src/systemd/$name-update.timer")
for file in "$src/rw-banlist" "${files[@]}" "${templates[@]}"; do
    [[ -f $file ]] || die "Missing ${file#"$src/"} next to install.sh. Run from a complete checkout."
done

# Serialize payload updates with service configuration.
exec 9>"/run/$name.install.lock"
flock -n 9 || die 'An installation or configuration is already running.'
check_destination
if [[ -e $app/repo.git || -L $app/repo.git ]]; then
    die 'This installation is managed by Git. Run the GitHub command or rw-banlist → Обновление программы.'
fi

install -d -o root -g root -m 0755 -- "$app"
# Finish copying before replacing any part of a previous local installation.
work=$(mktemp -d "$app/.install.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
mkdir -p "$work/setup/systemd"
install -o root -g root -m 0644 -- "${files[@]}" "$work/setup/"
install -o root -g root -m 0644 -- "${templates[@]}" "$work/setup/systemd/"
install -o root -g root -m 0755 -- "$src/rw-banlist" "$work/"

install -d -o root -g root -m 0755 -- "$setup" "$setup/systemd"
for file in "$work"/setup/*.* "$work"/setup/systemd/* "$work/rw-banlist"; do
    [[ ! -d $app/${file#"$work/"} ]] || die "Unexpected directory at ${file#"$work/"}."
done
trap '' INT TERM HUP
mv -t "$setup" -- "$work"/setup/*.*
mv -t "$setup/systemd" -- "$work"/setup/systemd/*
mv -T -- "$work/rw-banlist" "$app/rw-banlist"
link_launcher
printf 'Menu installed. Run rw-banlist to configure or manage synchronization.\n'
