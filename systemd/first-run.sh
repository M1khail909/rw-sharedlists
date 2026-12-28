#!/usr/bin/env bash
set -euo pipefail

scheduler=$1
cron_file=$2
cron_time=$3
service=remnawave-ip-sync.service
timer=remnawave-ip-sync.timer

die() { printf 'Ошибка: %s\n' "$*" >&2; exit 1; }

# Same installed payload as the menu. Under systemd this produces plain
# heartbeat records, never terminal control sequences.
# shellcheck source=configure.sh
source /opt/rw-sharedlists/setup/configure.sh
trap ui_stop EXIT
if ! ui_run 'Первый запуск: ожидание службы синхронизации' systemctl start "$service"; then
    die "Первый запуск завершился с ошибкой. Расписание не включено. Журнал: journalctl -u $service"
fi
printf 'Служба завершена. Панель поставила запросы в очередь.\n'

if [[ $scheduler == manual ]]; then
    printf '  Последующие запуски — вручную.\n'
elif [[ $scheduler == cron ]]; then
    tmp=$(mktemp "${cron_file%/*}/.remnawave-ip-sync.XXXXXXXX") ||
        die 'не удалось создать временный файл задания cron. Расписание не включено.'
    trap 'rm -f -- "$tmp"' EXIT
    printf 'PATH=/usr/sbin:/usr/bin:/sbin:/bin\n%d %d * * * root systemctl start %s\n' \
        "$((10#${cron_time#*:}))" "$((10#${cron_time%:*}))" "$service" > "$tmp" ||
        die 'не удалось записать задание cron. Расписание не включено.'
    chmod 0644 "$tmp" ||
        die 'не удалось выставить права на задание cron. Расписание не включено.'
    mv -T -- "$tmp" "$cron_file" ||
        die "не удалось установить задание cron в $cron_file. Расписание не включено."
    trap - EXIT
    printf '  Расписание включено: cron, ежедневно в %s (время сервера).\n' "$cron_time"
else
    ui_run 'Включение таймера systemd' systemctl enable --now "$timer" ||
        die 'не удалось включить таймер systemd. Проверьте расписание вручную.'
    printf '  Расписание включено: таймер systemd.\n'
    ui_run 'Проверка таймера' systemctl list-timers --all "$timer" >/dev/null
fi
