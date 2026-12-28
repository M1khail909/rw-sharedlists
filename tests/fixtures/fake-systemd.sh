#!/bin/bash
set -eu
command=${0##*/}
# Log actual calls without exposing staged credentials.
if [[ $command == systemd-run && $1 == --unit=remnawave-ip-sync-first-run.service ]]; then
    printf '%s %s\n' "$command" "$1" >> "$FIXTURE/calls"
else
    printf '%s %s\n' "$command" "$*" >> "$FIXTURE/calls"
fi
if [[ $command == systemctl && ${*: -1} == remnawave-ip-sync.timer ]]; then
    case "$1" in
        is-active) [[ -f $FIXTURE/timer-active ]] || exit 3 ;;
        is-enabled) [[ -f $FIXTURE/timer-enabled ]] || exit 1 ;;
        start) touch "$FIXTURE/timer-active" ;;
        stop)
            if [[ ${STOP_STATUS:-0} != 0 ]]; then exit "$STOP_STATUS"; fi
            rm -f -- "$FIXTURE/timer-active" ;;
        enable)
            touch "$FIXTURE/timer-enabled"
            if [[ $2 == --now ]]; then touch "$FIXTURE/timer-active"; fi ;;
        disable)
            rm -f -- "$FIXTURE/timer-enabled"
            if [[ $2 == --now ]]; then rm -f -- "$FIXTURE/timer-active"; fi ;;
    esac
    exit 0
fi
case "$command $1" in
    'systemd-analyze verify')
        [[ ! -e $FIXTURE/fail-verify ]] ;;
    'systemd-run --unit=remnawave-ip-sync-first-run.service')
        [[ $2 == --collect && $3 == --service-type=exec ]]
        shift 3
        while [[ $1 == --property=* ]]; do shift; done
        [[ $1 == /bin/bash && $2 == /opt/rw-sharedlists/systemd/first-run.sh ]]
        printf '%s\0' "$@" > "$FIXTURE/queued"
        ;;
    'systemctl show')
        if [[ $3 == Version ]]; then printf '247.9\n'; else echo inactive; fi ;;
    'systemctl is-active')
        [[ $* == *cron.service && ${CRON_ACTIVE:-0} == 1 ]] || exit 3 ;;
    'systemctl is-enabled')
        [[ ${*: -1} == remnawave-ip-sync-update.timer && -f $FIXTURE/update-enabled ]] ;;
    'systemctl enable')
        if [[ $* == 'enable --now remnawave-ip-sync-update.timer' ]]; then
            touch "$FIXTURE/update-enabled"
        fi ;;
    'systemctl disable')
        if [[ $* == 'disable --now remnawave-ip-sync-update.timer' ]]; then
            rm -f -- "$FIXTURE/update-enabled"
        fi ;;
    'systemctl list-units')
        if [[ -f $FIXTURE/active-first-run && ${*: -1} == remnawave-ip-sync-first-run.service ]]; then
            echo 'remnawave-ip-sync-first-run.service loaded activating start'
        fi ;;
    'systemctl start')
        if [[ ${MENU_SESSION:-0} == 1 && -f $FIXTURE/manual-sync.log ]]; then
            # The manual action must read progress while systemctl is still waiting.
            for ((attempt=0; attempt<60; attempt++)); do
                [[ ! -e $FIXTURE/progress-read ]] || break
                sleep 0.05
            done
            [[ -e $FIXTURE/progress-read ]] || exit 37
        fi
        exit "${SYNC_STATUS:-0}" ;;
    'journalctl --system')
        if [[ " $* " == *' --output=json '* ]]; then
            [[ " $* " == *' --reverse '* && " $* " == *' _SYSTEMD_UNIT=remnawave-ip-sync.service '* ]]
            if [[ -f $FIXTURE/history.jsonl ]]; then cat "$FIXTURE/history.jsonl"; fi
            exit 0
        fi
        case " $* " in
            *' --lines=1 '*)
                printf 'INFO RWP-CHANGES rwp-ipsum 98 97 96 95\n-- cursor: fixture-before\n' ;;
            *' --after-cursor=fixture-before '*)
                if [[ -f $FIXTURE/manual-sync.log ]]; then
                    cat "$FIXTURE/manual-sync.log"
                    printf '%s\n' '-- cursor: fixture-after'
                    touch "$FIXTURE/progress-read"
                fi ;;
        esac ;;
    'journalctl --no-pager')
        printf 'fixture python3[1]: INFO RWP-CHANGES rwp-ipsum 98 97 96 95\n'
        printf 'fixture python3[1]: INFO Панель поставила синхронизацию в очередь (HTTP 202)\n'
        printf 'fixture python3[1]: ERROR IPsum: не удалось скачать список (HTTP 503)\n' ;;
    'systemctl stop') exit "${STOP_STATUS:-0}" ;;
    'systemd-run --wait')
        if [[ ${*: -1} == --delete-panel-lists ]]; then
            [[ " $* " == *' --unit=remnawave-ip-sync-remove.service '* ]]
            [[ " $* " == *' --property=DynamicUser=yes '* ]]
            [[ " $* " == *' --property=EnvironmentFile=/etc/remnawave-ip-sync/config.env '* ]]
            [[ " $* " == *' --property=LoadCredential=remnawave-token:/etc/remnawave-ip-sync/token '* ]]
            [[ " $* " == *' --property=LoadCredential=remnawave-caddy-api-key:/etc/remnawave-ip-sync/caddy-api-key '* ]]
            [[ " $* " == *' /usr/bin/python3 -I /opt/rw-sharedlists/setup/sync_shared_lists.py '* ]]
            [[ -r /etc/remnawave-ip-sync/token && ! -e /etc/cron.d/remnawave-ip-sync ]]
            exit "$PANEL_REMOVE_STATUS"
        fi
        [[ " $* " == *' /usr/bin/python3 -I '*/sync_shared_lists.py' --dry-run '* ]]
        dry=0 token=0 caddy=0 exclusions=0
        previous=
        for arg; do
            case "$arg" in
                --dry-run) dry=1 ;;
                --property=EnvironmentFile=*)
                    cp -- "${arg#--property=EnvironmentFile=}" "$FIXTURE/staged-config.env" ;;
                --property=LoadCredential=remnawave-token:*)
                    file=${arg#*:}
                    [[ $(stat -c '%a' "$file") == 600 ]]
                    [[ $(cat "$file") == "${EXPECT_PANEL_TOKEN:-fixture-panel-token}" ]]
                    cp -- "$file" "$FIXTURE/staged-token"
                    token=1 ;;
                --property=LoadCredential=remnawave-caddy-api-key:*)
                    file=${arg#*:}
                    [[ $(stat -c '%a' "$file") == 600 ]]
                    [[ $(cat "$file") == "${EXPECT_CADDY_KEY:-fixture-caddy-key}" ]]
                    cp -- "$file" "$FIXTURE/staged-caddy-key"
                    caddy=1 ;;
                --property=LoadCredential=remnawave-exclusions:*)
                    file=${arg#*:}
                    [[ $(stat -c '%a' "$file") == 600 ]]
                    cp -- "$file" "$FIXTURE/staged-exclusions" ;;
                "\${CREDENTIALS_DIRECTORY}/remnawave-exclusions")
                    [[ $previous == --exclusions-file ]]
                    exclusions=1 ;;
            esac
            previous=$arg
        done
        [[ $dry == 1 && $token == 1 && $caddy == "$EXPECT_CADDY" && $exclusions == 1 ]]
        [[ -f $FIXTURE/staged-exclusions ]]
        if [[ ${INTERRUPT_CHECK:-0} == 1 ]]; then
            kill -INT "$PPID"
            exec sleep 2
        fi
        exit "${DRY_STATUS:-0}" ;;
esac
