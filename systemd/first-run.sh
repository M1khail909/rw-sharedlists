#!/usr/bin/env bash
set -euo pipefail

scheduler=$1
cron_file=$2
cron_time=$3
service=remnawave-ip-sync.service
timer=remnawave-ip-sync.timer

if ! systemctl start "$service"; then
    printf 'Первый запуск завершился с ошибкой. Автообновление не включено. Подробности в журнале %s.\n' "$service" >&2
    exit 1
fi

if [[ $scheduler == cron ]]; then
    tmp=$(mktemp "${cron_file%/*}/.remnawave-ip-sync.XXXXXXXX")
    trap 'rm -f -- "$tmp"' EXIT
    printf 'PATH=/usr/sbin:/usr/bin:/sbin:/bin\n%d %d * * * root systemctl start %s\n' \
        "$((10#${cron_time#*:}))" "$((10#${cron_time%:*}))" "$service" > "$tmp"
    chmod 0644 "$tmp"
    mv -T -- "$tmp" "$cron_file"
    printf 'Автообновление включено: cron запускает синхронизацию ежедневно в %s (время сервера).\n' "$cron_time"
else
    systemctl enable --now "$timer"
    systemctl list-timers --all "$timer"
fi
