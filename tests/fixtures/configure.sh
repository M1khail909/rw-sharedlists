#!/bin/bash
# Run only inside InstallerTests' disposable mount namespace.
set -euo pipefail
[[ ${FIXTURE:-} == /run/installer-test && -f $FIXTURE/calls && $# -ge 1 ]] || {
    printf 'Run this fixture through InstallerTests.run_sandbox only.\n' >&2
    exit 2
}

config=/etc/remnawave-ip-sync
install -d "$config" /etc/systemd/system
mkdir -p /etc/cron.d
printf 'unrelated job\n' > /etc/cron.d/other
if [[ $PREVIOUS_CRON == 1 ]]; then
    printf 'cron\n04:45\n' > "$config/schedule"
    printf 'previous job\n' > /etc/cron.d/remnawave-ip-sync
fi
printf 'REMNAWAVE_URL=https://panel.example.org\nIPSUM_LEVEL=4\n' > "$config/config.env"
if [[ $MISSING_EXCLUSIONS == 0 ]]; then
    printf '192.0.2.2 # previous\n' > "$config/exclusions"
fi
printf 'fixture-panel-token\n' > "$config/token"
if [[ $EXPECT_CADDY == 1 ]]; then
    printf 'fixture-caddy-key\n' > "$config/caddy-api-key"
fi
if [[ $EXPECT_CADDY == 1 || $PREVIOUS_TIMER == 1 ]]; then
    touch /etc/systemd/system/remnawave-ip-sync.{service,timer}
fi
if [[ $PREVIOUS_TIMER == 1 ]]; then
    printf 'systemd\n03:30\n' > "$config/schedule"
    touch "$FIXTURE/timer-active" "$FIXTURE/timer-enabled"
fi
if [[ $INTERRUPT_CHECK == 1 ]]; then
    mkdir -p /run/remnawave-ip-sync.ABCDEFGH/private /run/unrelated
    printf 'stale\n' > /run/remnawave-ip-sync.ABCDEFGH/private/token
fi
source_dir=$FIXTURE/source
if [[ -f $FIXTURE/menu-input ]]; then
    mkdir -- "$source_dir"
    cp -R -- "${1%/*}/lib" "${1%/*}/systemd" "$source_dir/"
    for file in install.sh configure.sh sync_shared_lists.py rw-banlist self_update.py payload.json; do
        cp -- "${1%/*}/$file" "$source_dir/"
    done
    shift
    set -- "$source_dir/install.sh" "$@"
fi
bash "$1"
shift
test -x /usr/local/bin/rw-banlist
result=0
bash /opt/rw-sharedlists/setup/configure.sh "$@" || result=$?
if (( result == 0 )) && [[ ${*: -1} != --check-only && ${*: -1} != --show-config ]]; then
    test -f /opt/rw-sharedlists/sync_shared_lists.py
    test "$(stat -c '%a' "$config")" = 700
    test "$(stat -c '%a %u %g' "$config/token")" = '600 0 0'
    test "$(stat -c '%a %u %g' "$config/exclusions")" = '600 0 0'
    cp -- "$config/exclusions" "$FIXTURE/installed-exclusions"
    cp -- /etc/systemd/system/remnawave-ip-sync.service "$FIXTURE/installed.service"
    dropin=/etc/systemd/system/remnawave-ip-sync.service.d/10-caddy-auth.conf
    if [[ $EXPECT_CADDY == 1 ]]; then
        test "$(stat -c '%a %u %g' "$config/caddy-api-key")" = '600 0 0'
        grep -qx 'LoadCredential=remnawave-caddy-api-key:/etc/remnawave-ip-sync/caddy-api-key' "$dropin"
    else
        test ! -e "$dropin"
    fi
fi
if [[ -e $config/exclusions ]]; then
    cp -- "$config/exclusions" "$FIXTURE/current-exclusions"
fi
cp -- "$config/config.env" "$FIXTURE/current-config.env"
if [[ ${*: -1} == --check-only || $DRY_STATUS != 0 ]]; then
    test ! -e /opt/rw-sharedlists/sync_shared_lists.py
    test ! -e /opt/rw-sharedlists/systemd/first-run.sh
fi
if compgen -G '/run/remnawave-ip-sync.????????' >/dev/null; then exit 99; fi
if [[ $INTERRUPT_CHECK == 1 ]]; then
    test -d /run/unrelated
    grep -qx fixture-panel-token "$config/token"
fi
if [[ ${*: -1} != --show-config ]]; then
    printf 'installer-exited %s\n' "$result" >> "$FIXTURE/calls"
fi
run_queued_sync() {
    local -a job
    local job_result=0
    if [[ -f $FIXTURE/queued ]]; then
        mapfile -d '' -t job < "$FIXTURE/queued"
        rm -- "$FIXTURE/queued"
        "${job[@]}" > "$FIXTURE/first-run.journal" 2>&1 || job_result=$?
        printf '%s\n' "$job_result" >> "$FIXTURE/first-run.status"
    fi
}
run_queued_sync
if [[ -f /etc/cron.d/remnawave-ip-sync ]]; then
    cp -- /etc/cron.d/remnawave-ip-sync "$FIXTURE/cron-after-first-sync"
fi
if [[ -f $FIXTURE/menu-input ]]; then
    rm -r -- "$source_dir"
    cd /
    export DRY_STATUS=$MENU_DRY_STATUS SYNC_STATUS=$MENU_SYNC_STATUS MENU_SESSION=1
    if [[ $MENU_FAIL_VERIFY == 1 ]]; then touch "$FIXTURE/fail-verify"; fi
    if [[ -n $MENU_COMMAND ]]; then
        rw-banlist "$MENU_COMMAND" </dev/null || result=$?
    elif [[ $MENU_TTY == 1 ]]; then
        EXPECT_PANEL_TOKEN=$MENU_PANEL_TOKEN EXPECT_CADDY=$MENU_CADDY \
            EXPECT_CADDY_KEY=$MENU_CADDY_KEY rw-banlist
        test "$(stat -c '%a %u %g' "$config/token")" = '600 0 0'
        cp -- "$config/token" "$FIXTURE/menu-token"
        if [[ -f $config/caddy-api-key ]]; then
            test "$(stat -c '%a %u %g' "$config/caddy-api-key")" = '600 0 0'
            cp -- "$config/caddy-api-key" "$FIXTURE/menu-caddy-key"
            grep -qx 'LoadCredential=remnawave-caddy-api-key:/etc/remnawave-ip-sync/caddy-api-key' \
                /etc/systemd/system/remnawave-ip-sync.service.d/10-caddy-auth.conf
        fi
    else
        EXPECT_CADDY=$MENU_CADDY rw-banlist < "$FIXTURE/menu-input"
    fi
    if [[ $MENU_REMOVE_CADDY == 1 ]]; then
        if [[ $MENU_FAIL_VERIFY == 1 || $MENU_DRY_STATUS != 0 ]]; then
            cmp -- "$config/caddy-api-key" "$FIXTURE/staged-caddy-key"
            grep -qx 'LoadCredential=remnawave-caddy-api-key:/etc/remnawave-ip-sync/caddy-api-key' "$dropin"
        else
            test ! -e "$config/caddy-api-key"
            test ! -e "$dropin"
        fi
    fi
    run_queued_sync
    if compgen -G '/run/rw-banlist.????????' >/dev/null; then exit 98; fi
    if compgen -G '/run/remnawave-ip-sync.????????' >/dev/null; then exit 99; fi
    cp -- "$config/config.env" "$FIXTURE/menu-config.env"
    cp -- "$config/exclusions" "$FIXTURE/menu-exclusions"
fi
for file in /etc/cron.d/*; do
    printf '%s %s\n' "${file##*/}" "$(stat -c '%a' "$file")"
    cat "$file"
done > "$FIXTURE/cron-files"
exit "$result"
