#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077

usage() {
    cat <<'EOF'
Usage: /bin/bash configure.sh [--initial-setup] [--caddy] [--check-only]
                              [--scheduler systemd|cron] [--cron-time HH:MM]
                              [--ipsum-level 1-8] [--blocklist-de-ssh on|off]
                              [--exclusions-file PATH]
                              [--rotate-token] [--rotate-caddy-key]
       /bin/bash configure.sh {--show-config|--show-blocklist-de-ssh}

Internal helper for the rw-banlist menu on this systemd host.
  --initial-setup
                Refuse to overwrite configuration from another menu session.
  --caddy       Prompt for an Auth Portal X-Api-Key if not already saved.
                An existing Caddy key is reused even without this flag.
  --rotate-token
                Prompt for a new Remnawave API token without echoing it.
  --rotate-caddy-key
                Prompt for a new Caddy Auth Portal X-Api-Key; implies --caddy.
                Combine both rotation flags to validate and save them together.
  --check-only  Only check credentials, feeds and the panel; do not install,
                start the service or activate automatic updates.
  --scheduler   Choose the daily scheduler (default: systemd timer).
                Cron uses /etc/cron.d and starts the same systemd service.
  --cron-time   Daily cron time in server local time (default: 03:30).
  --ipsum-level Save the IPsum level (1–8; default: 3 on a new installation).
  --blocklist-de-ssh on|off
                Manage the optional SSH list (default off). Disabling keeps the panel list.
  --show-blocklist-de-ssh
                Print the saved SSH list setting for the menu.
  --exclusions-file PATH
                Replace the saved exclusions for all lists. One IPv4, IPv6 or
                CIDR per line; # comments are allowed. Use /dev/null to clear.
  --show-config Print the saved scheduler, feed settings and exclusions locally.

Omitted options keep their saved values. After a successful dry-run, systemd
starts the first sync in the background. Automatic updates are only activated
if that sync succeeds.
EOF
}

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }

caddy=0
rotate_token=0
rotate_caddy_key=0
check_only=0
scheduler_override=
cron_time_override=
exclusions_override=
level_override=
ssh_override=
display_option=
initial_setup=0
while (( $# )); do
    case "$1" in
        --initial-setup) initial_setup=1 ;;
        --caddy) caddy=1 ;;
        --rotate-token) rotate_token=1 ;;
        --rotate-caddy-key) rotate_caddy_key=1; caddy=1 ;;
        --check-only) check_only=1 ;;
        --scheduler)
            (( $# >= 2 )) || die '--scheduler requires systemd or cron.'
            case "$2" in systemd|cron) ;; *) die '--scheduler requires systemd or cron.' ;; esac
            scheduler_override=$2
            shift ;;
        --cron-time)
            (( $# >= 2 )) || die '--cron-time requires HH:MM (24-hour time).'
            [[ $2 =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] ||
                die '--cron-time requires HH:MM (24-hour time).'
            cron_time_override=$2
            shift ;;
        --ipsum-level)
            (( $# >= 2 )) && [[ $2 =~ ^[1-8]$ ]] || die 'IPsum level must be 1–8.'
            level_override=$2
            shift ;;
        --blocklist-de-ssh)
            (( $# >= 2 )) && [[ $2 == on || $2 == off ]] || die '--blocklist-de-ssh requires on or off.'
            ssh_override=$2
            shift ;;
        --exclusions-file)
            (( $# >= 2 )) && [[ -n $2 && $2 != -* ]] || die '--exclusions-file requires a path.'
            exclusions_override=$2
            shift ;;
        --show-config|--show-blocklist-de-ssh)
            [[ -z $display_option ]] || die 'Select one display option.'
            display_option=$1 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die 'Unknown option.' ;;
    esac
    shift
done

(( EUID == 0 )) || die 'Run on the target server with sudo.'
name=remnawave-ip-sync
service=$name.service
timer=$name.timer
first_run=$name-first-run.service
app=/opt/rw-sharedlists
config=/etc/$name
units=/etc/systemd/system
cron_file=/etc/cron.d/$name
key_file=caddy-api-key
caddy_dropin=$units/$service.d/10-caddy-auth.conf

read_schedule() {
    scheduler=systemd
    cron_time=03:30
    if [[ -e $config/schedule ]]; then
        local -a saved_schedule
        mapfile -t saved_schedule < "$config/schedule"
        [[ ${#saved_schedule[@]} == 2 && ${saved_schedule[0]} =~ ^(systemd|cron)$ &&
            ${saved_schedule[1]} =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] ||
            die 'Invalid saved schedule.'
        scheduler=${saved_schedule[0]}
        cron_time=${saved_schedule[1]}
    fi
}

if [[ -n $display_option ]]; then
    (( ! initial_setup && ! caddy && ! check_only && ! rotate_token )) &&
        [[ -z $scheduler_override && -z $cron_time_override && -z $exclusions_override &&
           -z $level_override && -z $ssh_override ]] ||
        die "$display_option cannot be combined with other options."
    [[ -f $config/config.env ]] || die 'No saved configuration.'
    saved_ssh=$(sed -nE '/^[[:blank:]]*BLOCKLIST_DE_SSH[[:blank:]]*=/p' "$config/config.env" | tail -n 1)
    ssh_state=off
    if [[ -n $saved_ssh ]]; then
        if [[ ${saved_ssh#*=} =~ ^[[:space:]]*(on|off|\"(on|off)\"|\'(on|off)\')[[:space:]]*$ ]]; then
            ssh_state=${BASH_REMATCH[1]}
            ssh_state=${ssh_state//[\"\']/}
        else
            ssh_state=invalid
        fi
    fi
    if [[ $display_option == --show-blocklist-de-ssh ]]; then
        printf '%s\n' "$ssh_state"
        exit 0
    fi
    read_schedule
    printf 'Scheduler: %s\n' "$scheduler"
    if [[ $scheduler == cron ]]; then
        printf 'Cron time: %s (server local time)\n' "$cron_time"
    fi
    saved_level=$(sed -nE '/^[[:blank:]]*IPSUM_LEVEL[[:blank:]]*=/p' "$config/config.env" | tail -n 1)
    if [[ -z $saved_level ]]; then
        printf 'IPsum level: 3 (default)\n'
    elif [[ ${saved_level#*=} =~ ^[[:space:]]*([1-8]|\"[1-8]\"|\'[1-8]\')[[:space:]]*$ ]]; then
        level=${BASH_REMATCH[1]}
        printf 'IPsum level: %s\n' "${level//[\"\']/}"
    else
        printf 'IPsum level: (check IPSUM_LEVEL in config.env)\n'
    fi
    printf 'blocklist.de SSH: %s\n' "$ssh_state"
    printf 'Exclusions:\n'
    if [[ -s $config/exclusions ]]; then
        cat -- "$config/exclusions"
    elif [[ -e $config/schedule && ! -f $config/exclusions ]]; then
        printf '(missing; provide a replacement with --exclusions-file)\n'
    else
        printf '(none)\n'
    fi
    exit 0
fi

# Keep the shared lock file until reboot; unlinking it could race.
exec 9>"/run/$name.install.lock"
flock -n 9 || die 'An installation or configuration is already running.'
if (( initial_setup )) && [[ -f $config/config.env ]]; then
    die 'Settings already exist. Use the management menu.'
fi

/usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
    die 'Python 3.11+ is required at /usr/bin/python3.'
version=$(systemctl show -p Version --value) || die 'Cannot contact systemd.'
major=${version%%[!0-9]*}
[[ -n $major ]] && (( major >= 247 )) || die 'Running systemd 247+ is required.'

src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
for file in sync_shared_lists.py "systemd/$service" "systemd/$timer" systemd/first-run.sh; do
    [[ -f $src/$file ]] || die "Missing $file. Reinstall the menu with install.sh."
done
if systemctl is-active --quiet "$first_run"; then
    die "The first sync is still running. See: journalctl -u $first_run"
fi
for stale in "/run/$name".????????; do
    suffix=${stale##*.}
    [[ -d $stale && ! -L $stale && -O $stale && $suffix =~ ^[A-Za-z0-9]{8}$ ]] || continue
    systemctl stop "$name-check-$suffix.service" >/dev/null 2>&1 || :
    rm -rf -- "$stale"
done

read_schedule
scheduler=${scheduler_override:-$scheduler}
cron_time=${cron_time_override:-$cron_time}
if [[ $scheduler == cron ]]; then
    [[ -d ${cron_file%/*} ]] || die 'Cron requires an existing /etc/cron.d directory.'
    if ! systemctl is-active --quiet cron.service &&
        ! systemctl is-active --quiet crond.service &&
        ! systemctl is-active --quiet cronie.service; then
        die 'Start a cron daemon that supports /etc/cron.d (cron, crond or cronie).'
    fi
elif [[ -n $cron_time_override ]]; then
    die '--cron-time requires the cron scheduler.'
fi

work=$(mktemp -d "/run/$name.XXXXXXXX")
preflight=
preflight_pid=
restore_timer=0
cron_backup=
declare -a staged=() targets=()
published=0
restore_enabled=0

# Stage on the destination filesystem. A failed copy (including ENOSPC)
# must not truncate an active file or take the old schedule offline.
stage_file() {
    local source=$1 target=$2 mode=$3 dir
    [[ ! -L $target && ( ! -e $target || -f $target ) ]] ||
        die "Unexpected file at $target."
    dir=$(mktemp -d "${target%/*}/.rw-banlist.XXXXXXXX")
    staged+=("$dir")
    targets+=("$target")
    install -o root -g root -m "$mode" -- "$source" "$dir/new"
    if [[ -f $target ]]; then
        ln -- "$target" "$dir/old"
    fi
}

cleanup() {
    trap '' INT TERM HUP
    local i dir
    if [[ -n $preflight_pid ]]; then
        kill -TERM "$preflight_pid" 2>/dev/null || :
        wait "$preflight_pid" 2>/dev/null || :
    fi
    if [[ -n $preflight ]]; then
        systemctl stop "$preflight" >/dev/null 2>&1 || :
    fi
    for ((i=published-1; i>=0; i--)); do
        dir=${staged[i]}
        if [[ -f $dir/old ]]; then
            if ! mv -T -- "$dir/old" "${targets[i]}"; then
                printf 'Could not restore %s. Backup: %s/old\n' "${targets[i]}" "$dir" >&2
                unset 'staged[i]'
            fi
        else
            rm -f -- "${targets[i]}" || :
        fi
    done
    for dir in "${staged[@]}"; do
        rm -rf -- "$dir" || :
    done
    if (( published )); then
        systemctl daemon-reload || printf 'Could not reload restored units.\n' >&2
    fi
    if (( restore_enabled )); then
        systemctl enable "$timer" || printf 'Could not re-enable %s\n' "$timer" >&2
    fi
    if [[ -n $cron_backup ]]; then
        if [[ -e $cron_backup/job || -L $cron_backup/job ]]; then
            mv -T -- "$cron_backup/job" "$cron_file" ||
                printf 'Could not restore the cron job from %s/job\n' "$cron_backup" >&2
        fi
        rmdir -- "$cron_backup" || :
    fi
    if (( restore_timer )); then
        systemctl start --no-block "$timer" >/dev/null ||
            printf 'Could not restart the previous timer: %s\n' "$timer" >&2
    fi
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
# DynamicUser must be able to read the staged script. Only the manager reads
# files in the private subdirectory, and passes credentials to the service.
chmod 0755 "$work"
private=$work/private
install -d -m 0700 "$private"
install -m 0644 -- "$src/sync_shared_lists.py" "$work/sync_shared_lists.py"
printf '%s\n%s\n' "$scheduler" "$cron_time" > "$private/schedule"

prompt() {
    local label=$1 target=$2
    shift 2
    if ! IFS= read -r "$@" -p "$label" "$target" </dev/tty; then
        die 'An interactive terminal is required for new settings.'
    fi
}

prepare_secret() {
    local file=$1 label=$2 replace=$3 value
    if (( replace )); then
        prompt "New $label (hidden; Enter to cancel): " value -s
    elif [[ -e $config/$file ]]; then
        install -m 0600 -- "$config/$file" "$private/$file"
        return
    else
        prompt "$label (hidden): " value -s
    fi
    printf '\n' >&2
    if (( replace )) && [[ -z $value ]]; then
        printf 'Credential change cancelled; nothing was saved.\n'
        exit 130
    fi
    [[ -n $value ]] || die 'Credential cannot be empty.'
    printf '%s\n' "$value" > "$private/$file"
}

if [[ -e $config/config.env ]]; then
    if [[ -n $level_override || -n $ssh_override ]]; then
        awk -v level="$level_override" -v ssh="$ssh_override" '
            level && /^[[:blank:]]*IPSUM_LEVEL[[:blank:]]*=/ { next }
            ssh && /^[[:blank:]]*BLOCKLIST_DE_SSH[[:blank:]]*=/ { next }
            { print }
            END { if (level) print "IPSUM_LEVEL=" level }
        ' "$config/config.env" > "$private/config.env"
    else
        install -m 0600 -- "$config/config.env" "$private/config.env"
    fi
else
    prompt 'Panel HTTPS URL (without /api or the secret login path): ' url
    [[ $url == https://* && $url != *[[:space:][:cntrl:]\'\"\\]* ]] || die 'Invalid panel HTTPS URL.'
    level=$level_override
    if [[ -z $level ]]; then
        prompt 'IPsum level [3]: ' level
        level=${level:-3}
        [[ $level =~ ^[1-8]$ ]] || die 'IPsum level must be 1–8.'
    fi
    printf 'REMNAWAVE_URL=%s\nIPSUM_LEVEL=%s\n' "$url" "$level" > "$private/config.env"
fi
if [[ -n $ssh_override ]]; then
    printf 'BLOCKLIST_DE_SSH=%s\n' "$ssh_override" >> "$private/config.env"
fi
exclusions_source=${exclusions_override:-$config/exclusions}
if [[ -n $exclusions_override || -e $exclusions_source || -L $exclusions_source ]]; then
    install -m 0600 -- "$exclusions_source" "$private/exclusions"
elif [[ -e $config/schedule ]]; then
    die 'Saved exclusions file is missing. Provide a replacement with --exclusions-file.'
else
    : > "$private/exclusions"
fi
prepare_secret token 'Remnawave API token' "$rotate_token"
credential_props=("--property=LoadCredential=remnawave-token:$private/token"
                  "--property=LoadCredential=remnawave-exclusions:$private/exclusions")
if (( caddy )) || [[ -e $config/$key_file || -e $caddy_dropin ]]; then
    caddy=1
    prepare_secret "$key_file" 'Caddy Auth Portal API key' "$rotate_caddy_key"
    credential_props+=("--property=LoadCredential=remnawave-caddy-api-key:$private/$key_file")
fi

printf 'Проверяю источники и подключение к панели. Списки на панели не изменятся.\n'
preflight=$name-check-${work##*.}.service
systemd-run --wait --pipe --collect --unit="$preflight" --property=DynamicUser=yes \
    --property=User=remnawave-ip-sync --property=CacheDirectory=remnawave-ip-sync \
    --property=CacheDirectoryMode=0700 --property=RuntimeMaxSec=5min --property=TimeoutStopSec=10s \
    "--property=EnvironmentFile=$private/config.env" \
    '--property=UnsetEnvironment=REMNAWAVE_TOKEN REMNAWAVE_CADDY_API_KEY' \
    "${credential_props[@]}" /usr/bin/python3 "$work/sync_shared_lists.py" --dry-run \
    --exclusions-file '${CREDENTIALS_DIRECTORY}/remnawave-exclusions' </dev/null &
preflight_pid=$!
# Waiting via the shell builtin allows a signal trap to interrupt the wait.
if wait "$preflight_pid"; then
    preflight_pid=
    preflight=
else
    preflight_pid=
    die 'Проверка не пройдена. Сохранённые настройки и расписание не изменились.'
fi
if (( check_only )); then
    printf 'Проверка пройдена. Настройки и списки не изменились.\n'
    exit 0
fi

install -d -o root -g root -m 0755 -- "$app" "$app/systemd"
install -d -o root -g root -m 0700 -- "$config"
stage_file "$work/sync_shared_lists.py" "$app/sync_shared_lists.py" 0644
stage_file "$src/systemd/first-run.sh" "$app/systemd/first-run.sh" 0644
for file in config.env token schedule exclusions; do
    stage_file "$private/$file" "$config/$file" 0600
done
for file in "$service" "$timer"; do
    stage_file "$src/systemd/$file" "$units/$file" 0644
done
if (( caddy )); then
    stage_file "$private/$key_file" "$config/$key_file" 0600
    install -d -o root -g root -m 0755 -- "${caddy_dropin%/*}"
    printf '[Service]\nLoadCredential=remnawave-caddy-api-key:%s/%s\n' "$config" "$key_file" > "$work/caddy.conf"
    stage_file "$work/caddy.conf" "$caddy_dropin" 0644
fi

# Do not replace files while the installed oneshot is still running.
if [[ -e $cron_file || -L $cron_file ]]; then
    cron_backup=$(mktemp -d "${cron_file%/*}/.$name-backup.XXXXXXXX")
    mv -T -- "$cron_file" "$cron_backup/job"
fi
if systemctl is-active --quiet "$timer"; then
    restore_timer=1
fi
if [[ -e $units/$timer ]] || (( restore_timer )); then
    systemctl stop "$timer"
fi
if [[ -e $units/$service ]] || systemctl is-active --quiet "$service"; then
    deadline=$(( SECONDS + 310 ))
    while :; do
        state=$(systemctl show -p ActiveState --value "$service")
        case "$state" in inactive|failed) break ;; esac
        (( SECONDS < deadline )) || die "Timed out waiting for $service."
        sleep 2
    done
fi

# Keep terminal signals from interrupting the short publish/handoff phase.
trap '' INT TERM HUP
if [[ -e $units/$timer ]] || (( restore_timer )); then
    if systemctl is-enabled --quiet "$timer"; then
        restore_enabled=1
    fi
    systemctl disable "$timer"
fi
printf 'Проверка пройдена. Устанавливаю файлы службы (расписание: %s)…\n' "$scheduler"

for i in "${!staged[@]}"; do
    mv -T -- "${staged[i]}/new" "${targets[i]}"
    published=$((i + 1))
done

systemd-analyze verify "$units/$service" "$units/$timer"
systemctl daemon-reload
# No --wait, --pipe or --pty: systemd runs this job with journal I/O, not
# with file descriptors from the installer. A successful handoff is not
# a successful sync; only this job activates the schedule after the oneshot.
systemd-run --unit="$first_run" --collect --service-type=exec \
    --property=RuntimeMaxSec=8min --property=StandardInput=null \
    --property=StandardOutput=journal --property=StandardError=journal \
    /bin/bash "$app/systemd/first-run.sh" "$scheduler" "$cron_file" "$cron_time" ||
    die "Could not hand off the first sync. See: journalctl -u $first_run"
published=0
restore_timer=0
restore_enabled=0
if [[ -n $cron_backup ]]; then
    rm -rf -- "$cron_backup"
    cron_backup=
fi
printf 'Настройки сохранены. Первый запуск передан systemd; терминал можно закрыть.\n'
printf 'Следить за запуском: sudo journalctl -fu %s -u %s\n' "$first_run" "$service"
