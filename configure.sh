#!/usr/bin/env bash
# Keep the helpers in the existing payload so older updaters install them.
# Sourcing this file never starts the setup workflow.
# Only an interactive menu owns the screen. Never erase scrollback or put
# cursor controls in redirected output, standalone setup or service logs.
ui_screen() {
    [[ ${RW_BANLIST_MENU:-} == 1 && -t 0 && -t 1 && -t 2 &&
       ${TERM:-dumb} != dumb && ! -v NO_COLOR && -z ${CI:-} ]]
}

ui_clear() {
    if ui_screen; then printf '\e[H\e[2J'; fi
}

_ui_columns() {
    local width=${COLUMNS:-80} size
    if [[ -t 2 ]] && size=$(stty size <&2 2>/dev/null); then width=${size##* }; fi
    [[ $width =~ ^[1-9][0-9]{0,3}$ ]] || width=80
    printf '%s' "$width"
}

_ui_sanitize() {
    local text=$1 pattern
    pattern=$'\x1b\\[[0-9;?]*[ -/]*[@-~]'
    while [[ $text =~ $pattern ]]; do text=${text//"${BASH_REMATCH[0]}"/}; done
    text=${text//[[:cntrl:]]/ }
    printf '%s' "${text//[$'\u200b-\u200f\u202a-\u202e\u2066-\u2069']/}"
}

# A single reader owns stderr. Changes arrive over a pipe, so finishing an
# operation wakes it immediately, even during the signal-masked handoff.
_ui_render() {
    trap '' INT TERM HUP
    local label=$1 file=$2 quiet=$3 rich=$4 start=$SECONDS last=$SECONDS
    local frames="|/-\\" tick=0 width room elapsed line stage='' prev='' text
    local interval=0.15
    if [[ -n $file ]]; then exec 8<"$file"; fi
    if [[ -z $rich && -z $file ]]; then interval=15; fi
    while :; do
        if [[ -n $file ]]; then
            while IFS= read -r line <&8; do
                case $line in
                    'INFO Этап: '*) stage=${line#INFO Этап: } ;;
                    'INFO '*': скачано '*) stage=${line#INFO } ;;
                esac
            done
            if [[ -n $stage && $stage != "$prev" ]]; then label=$(_ui_sanitize "$stage"); fi
        fi
        elapsed=$((SECONDS - start))
        if [[ $rich ]]; then
            if (( tick % 4 == 0 )); then width=$(_ui_columns); fi
            room=$((width - 8 - ${#elapsed}))
            text=$label
            if (( room < 2 )); then text=; elif (( ${#text} > room )); then text=${text:0:room-1}…; fi
            if [[ -z $quiet || $tick -gt 0 ]]; then
                printf '\r\e[2K\e[36m%s\e[0m  %s  %d с' "${frames:tick%4:1}" "$text" "$elapsed" >&2
            fi
        elif [[ $label != "$prev" && -z $quiet ]]; then
            printf '  %s…\n' "$label" >&2
            last=$SECONDS
        elif (( SECONDS - last >= 15 )); then
            printf '  %s  %d с\n' "$label" "$elapsed" >&2
            last=$SECONDS
        fi
        prev=$label
        tick=$((tick+1))
        if IFS= read -rt "$interval" line; then
            [[ -n $line ]] || break
            label=$line
            quiet=
        else
            (( $? > 128 )) || break
        fi
    done
    if [[ $rich && ( -z $quiet || $tick -gt 1 ) ]]; then printf '\r\e[2K' >&2; fi
}

ui_start() {
    local rich=
    ui_stop
    if [[ -t 2 && ${TERM:-dumb} != dumb && ! -v NO_COLOR && -z ${CI:-} ]]; then rich=1; fi
    exec {_ui_fd}> >(_ui_render "$1" "${2:-}" "${3:-}" "$rich" 9>&- >/dev/null)
    _ui_pid=$!
}

ui_stage() {
    if [[ -n ${_ui_pid:-} ]]; then printf '%s\n' "$1" >&"$_ui_fd" || :; fi
}

ui_stop() {
    [[ -n ${_ui_pid:-} ]] || return 0
    ui_stage ''
    exec {_ui_fd}>&-
    wait "$_ui_pid" 2>/dev/null || :
    _ui_pid=
}

ui_run() {
    local status=0
    ui_start "$1"
    shift
    "$@" || status=$?
    ui_stop
    return "$status"
}

_exclusions_sha256() {
    local path=$1 out
    if [[ -f $path && ! -L $path ]]; then
        out=$(sha256sum < "$path") || return 1
        printf '%s' "${out%% *}"
    elif [[ ! -e $path && ! -L $path ]]; then
        printf 'missing'
    else
        return 1
    fi
}

if [[ ${BASH_SOURCE[0]} != "$0" ]]; then
    return 0
fi

set +x
set -euo pipefail
umask 077

usage() {
    cat <<'EOF'
Использование:
  /bin/bash configure.sh --non-interactive --url HTTPS_URL --token-file ПУТЬ
                          [--caddy-key-file ПУТЬ] [--exclude IP_ИЛИ_CIDR]...
                          [--exclusions-file ПУТЬ] [--ipsum-level 1-8]
                          [--blocklist-de-ssh on|off] [--scheduler systemd|cron|manual]
                          [--cron-time HH:MM] [--skip-first-sync] [--check-only]
  /bin/bash configure.sh [--initial-setup] [--caddy] [--check-only]
                          [--scheduler systemd|cron|manual] [--cron-time HH:MM]
                          [--ipsum-level 1-8] [--blocklist-de-ssh on|off]
                          [--exclusions-file ПУТЬ]
                          [--rotate-token] [--rotate-caddy-key | --remove-caddy-key]
                          [--panel-url URL]
  /bin/bash configure.sh {--show-config|--show-blocklist-de-ssh}

Первоначальная настройка без терминала после install.sh:
  --non-interactive
                Требует --url и --token-file. Отказ, если настройки уже существуют.
  --url         HTTPS-адрес панели без /api, параметров и секретного пути входа.
  --token-file  Файл токена панели или - для чтения из stdin до конца потока.
  --caddy-key-file ПУТЬ
                Файл X-Api-Key Caddy. Секреты — по одному значению ASCII без пробелов.
  --exclude     Добавить IP или CIDR к исключениям. Можно повторять и сочетать
                с --exclusions-file. Укажите адреса панели и узлов до первого запуска.
  --skip-first-sync
                Сохранить настройки без запуска и включения расписания. Позже
                примените сохранённое расписание через меню rw-banlist.

Параметры настройки rw-banlist на сервере с systemd:
  --initial-setup
                Не перезаписывать настройки, созданные другим сеансом меню.
  --panel-url URL
                Изменить HTTPS-адрес панели после проверки с текущими учётными данными.
  --remove-caddy-key
                Проверить доступ без X-Api-Key и удалить ключ и настройку systemd.
  --caddy       Запросить X-Api-Key портала Caddy Auth Portal, если ключа ещё нет.
                Сохранённый ключ используется и без этого параметра.
  --rotate-token
                Запросить новый токен Remnawave API со скрытым вводом.
  --rotate-caddy-key
                Запросить новый X-Api-Key Caddy Auth Portal; включает --caddy.
                Вместе с --rotate-token проверяет и сохраняет оба значения.
  --check-only  Только проверить источники, учётные данные и панель. Не устанавливать
                файлы, не запускать службу и не включать расписание.
  --scheduler   Планировщик: systemd (по умолчанию), cron или manual.
                manual оставляет только ручные запуски после первого синка.
                cron использует /etc/cron.d и запускает ту же службу systemd.
  --cron-time   Время ежедневного задания cron по местному времени сервера
                (по умолчанию 03:30).
  --ipsum-level Сохранить уровень IPsum (1–8; при первой настройке — 3).
  --blocklist-de-ssh on|off
                Управлять дополнительным списком SSH (по умолчанию выключен).
                При выключении список остаётся в панели.
  --show-blocklist-de-ssh
                Показать сохранённую настройку списка SSH для меню.
  --exclusions-file ПУТЬ
                Заменить сохранённые исключения для всех списков. Одна запись
                IPv4, IPv6 или CIDR в строке; комментарии # допустимы.
                /dev/null очищает список.
  --expected-exclusions-sha256 SHA256|missing
                Отказаться от замены исключений, если сохранённый файл изменился
                после открытия черновика. Используется только с --exclusions-file.
  --show-config Показать сохранённое расписание, уровень, список SSH и исключения.

Пропущенные параметры сохраняют текущие значения. По умолчанию после проверки
systemd запускает первую синхронизацию в фоне. Расписание включается
только после её успешного завершения.
EOF
}

die() { ui_stop; printf 'Ошибка: %s\n' "$*" >&2; exit 1; }

heading() {
    if [[ -t 1 && ${TERM:-dumb} != dumb && ! -v NO_COLOR && -z ${CI:-} ]]; then
        printf '\033[1m%s\033[0m\n' "$1"
    else
        printf '%s\n' "$1"
    fi
}

note() { printf '  %s\n' "$*"; }

schedule_text() {
    if [[ $scheduler == cron ]]; then
        printf 'cron, ежедневно в %s (время сервера)' "$cron_time"
    else
        printf 'таймер systemd, ежедневно'
    fi
}

show_preflight_failure() {
    local line
    while IFS= read -r line; do
        # Only the synchronizer's diagnostics are safe to display, not arbitrary
        # stderr from the unit manager, environment loader or interpreter.
        if [[ $line == 'ERROR '* ]]; then
            printf 'Ошибка: %s\n' "$(_ui_sanitize "${line#ERROR }")" >&2
        fi
    done < "$1"
}

caddy=0
rotate_token=0
rotate_caddy_key=0
remove_caddy_key=0
url_override=
check_only=0
scheduler_override=
cron_time_override=
exclusions_override=
expected_exclusions_sha256=
level_override=
ssh_override=
display_option=
initial_setup=0
batch=0
skip_first_sync=0
token_source=
caddy_source=
declare -a extra_exclusions=()
while (( $# )); do
    case "$1" in
        --non-interactive) batch=1; initial_setup=1 ;;
        --skip-first-sync) skip_first_sync=1 ;;
        --url|--token-file|--caddy-key-file|--exclude)
            if (( $# < 2 )) || [[ -z $2 || $2 == --* ]]; then
                die "для $1 укажите значение."
            fi
            case "$1" in
                --url) url_override=$2; url_flag=1 ;;
                --token-file) token_source=$2 ;;
                --caddy-key-file) caddy_source=$2; caddy=1 ;;
                --exclude) extra_exclusions+=("$2") ;;
            esac
            shift ;;
        --initial-setup) initial_setup=1 ;;
        --caddy) caddy=1 ;;
        --rotate-token) rotate_token=1 ;;
        --rotate-caddy-key) rotate_caddy_key=1; caddy=1 ;;
        --remove-caddy-key) remove_caddy_key=1 ;;
        --panel-url)
            if (( $# < 2 )) || [[ -z $2 || $2 == -* ]]; then
                die 'для --panel-url укажите адрес панели.'
            fi
            url_override=$2
            shift ;;
        --check-only) check_only=1 ;;
        --scheduler)
            (( $# >= 2 )) || die 'для --scheduler укажите systemd, cron или manual.'
            case "$2" in systemd|cron|manual) ;; *) die 'для --scheduler укажите systemd, cron или manual.' ;; esac
            scheduler_override=$2
            shift ;;
        --cron-time)
            (( $# >= 2 )) || die 'для --cron-time укажите время в формате HH:MM (24 часа).'
            [[ $2 =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] ||
                die 'для --cron-time укажите время в формате HH:MM (24 часа).'
            cron_time_override=$2
            shift ;;
        --ipsum-level)
            [[ ${2:-} =~ ^[1-8]$ ]] || die 'уровень IPsum: укажите число в диапазоне 1–8.'
            level_override=$2
            shift ;;
        --blocklist-de-ssh)
            [[ ${2:-} == on || ${2:-} == off ]] || die 'для --blocklist-de-ssh укажите on или off.'
            ssh_override=$2
            shift ;;
        --exclusions-file)
            [[ -n ${2:-} && $2 != -* ]] || die 'для --exclusions-file укажите путь.'
            exclusions_override=$2
            shift ;;
        --expected-exclusions-sha256)
            if (( $# < 2 )) || [[ ! $2 =~ ^([0-9a-f]{64}|missing)$ ]]; then
                die 'для --expected-exclusions-sha256 укажите SHA-256 (64 hex-символа) или missing.'
            fi
            expected_exclusions_sha256=$2
            shift ;;
        --show-config|--show-blocklist-de-ssh)
            [[ -z $display_option ]] || die 'выберите один режим показа.'
            display_option=$1 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die 'неизвестный параметр.' ;;
    esac
    shift
done

(( ! remove_caddy_key || ! caddy )) || die '--remove-caddy-key несовместим с --caddy и --rotate-caddy-key.'
if (( batch )); then
    [[ -n $url_override && -n $token_source ]] || die 'для --non-interactive нужны --url и --token-file.'
    (( ! rotate_token && ! rotate_caddy_key && ! remove_caddy_key )) || die 'смена ключей несовместима с --non-interactive.'
    (( ! caddy )) || [[ -n $caddy_source ]] || die 'для Caddy укажите --caddy-key-file.'
    (( ! skip_first_sync || ! check_only )) || die '--skip-first-sync несовместим с --check-only.'
elif [[ -n $token_source || -n $caddy_source ]] ||
     (( ${url_flag:-0} || skip_first_sync || ${#extra_exclusions[@]} )); then
    die 'для передачи адреса, секретов, --exclude или --skip-first-sync нужен --non-interactive.'
fi
(( EUID == 0 )) || die 'запустите скрипт на целевом сервере через sudo.'
name=remnawave-ip-sync
service=$name.service
timer=$name.timer
first_run=$name-first-run.service
app=/opt/rw-sharedlists
config=/etc/$name
units=/etc/systemd/system
cron_file=/etc/cron.d/$name
key_file='caddy-api-key'
caddy_dropin=$units/$service.d/10-caddy-auth.conf

read_schedule() {
    scheduler=systemd
    cron_time=03:30
    if [[ -e $config/schedule ]]; then
        local -a saved_schedule
        mapfile -t saved_schedule < "$config/schedule"
        [[ ${#saved_schedule[@]} == 2 && ${saved_schedule[0]} =~ ^(systemd|cron|manual)$ &&
            ${saved_schedule[1]} =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]] ||
            die 'некорректное сохранённое расписание.'
        scheduler=${saved_schedule[0]}
        cron_time=${saved_schedule[1]}
    fi
}

if [[ -n $display_option ]]; then
    if (( initial_setup || caddy || remove_caddy_key || check_only || rotate_token )) ||
        [[ -n $scheduler_override || -n $cron_time_override || -n $exclusions_override ||
           -n $expected_exclusions_sha256 || -n $level_override || -n $ssh_override ||
           -n $url_override ]]; then
        die "$display_option нельзя сочетать с другими параметрами."
    fi
    [[ -f $config/config.env ]] || die 'настройки не найдены. Запустите rw-banlist и выберите первоначальную настройку.'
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
    heading 'Сохранённые настройки'
    if [[ $scheduler == cron ]]; then
        note 'Планировщик: cron'
        note "Время cron: $cron_time (время сервера)"
    elif [[ $scheduler == manual ]]; then
        note 'Планировщик: ручной запуск'
    else
        note 'Планировщик: таймер systemd'
    fi
    saved_level=$(sed -nE '/^[[:blank:]]*IPSUM_LEVEL[[:blank:]]*=/p' "$config/config.env" | tail -n 1)
    if [[ -z $saved_level ]]; then
        note 'Уровень IPsum: 3 (по умолчанию)'
    elif [[ ${saved_level#*=} =~ ^[[:space:]]*([1-8]|\"[1-8]\"|\'[1-8]\')[[:space:]]*$ ]]; then
        level=${BASH_REMATCH[1]}
        note "Уровень IPsum: ${level//[\"\']/}"
    else
        note 'Уровень IPsum: проверьте IPSUM_LEVEL в config.env'
    fi
    case "$ssh_state" in
        on) note 'blocklist.de SSH: включён' ;;
        off) note 'blocklist.de SSH: выключен' ;;
        *) note 'blocklist.de SSH: проверьте BLOCKLIST_DE_SSH в config.env' ;;
    esac
    note 'Исключения:'
    if [[ -s $config/exclusions ]]; then
        sed -e 's/[[:cntrl:]]/ /g' -e 's/^/    /' -- "$config/exclusions"
    elif [[ -e $config/schedule && ! -f $config/exclusions ]]; then
        note 'Файл исключений отсутствует. Замените его через --exclusions-file.'
    else
        note 'Нет.'
    fi
    exit 0
fi

if [[ -n $expected_exclusions_sha256 && -z $exclusions_override ]]; then
    die 'параметр --expected-exclusions-sha256 используется только с --exclusions-file.'
fi

# Keep the shared lock file until reboot; unlinking it could race.
exec 9>"/run/$name.install.lock"
flock -n 9 || die 'другая установка или настройка уже выполняется.'
if (( initial_setup )) && [[ -e $config/config.env || -L $config/config.env ]]; then
    die 'настройки уже существуют. Откройте меню управления.'
fi
if [[ -n $expected_exclusions_sha256 ]]; then
    current_exclusions_sha256=$(_exclusions_sha256 "$config/exclusions") ||
        die "неожиданный файл: $config/exclusions. Уберите его и повторите."
    if [[ $current_exclusions_sha256 != "$expected_exclusions_sha256" ]]; then
        die 'исключения были изменены другим сеансом. Откройте меню исключений заново и повторите правку.'
    fi
fi

trap ui_stop EXIT
ui_start 'Проверка Python, systemd и расписания'
/usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
    die 'нужен Python 3.11+ в /usr/bin/python3.'
version=$(systemctl show -p Version --value) || die 'не удалось подключиться к systemd.'
major=${version%%[!0-9]*}
if [[ -z $major ]] || (( major < 247 )); then
    die 'нужен systemd 247+.'
fi

src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
declare -a live_files=(sync_shared_lists.py systemd/first-run.sh)
if [[ -e $src/payload.json || -L $src/payload.json ]]; then
    [[ -f $src/payload.json && ! -L $src/payload.json ]] ||
        die 'некорректный файл payload.json. Переустановите меню через install.sh.'
    manifest_live=$(/usr/bin/python3 -I - "$src/payload.json" <<'PYTHON'
import json
import sys
from pathlib import Path

required_live = {"sync_shared_lists.py", "systemd/first-run.sh"}


def check_paths(value):
    if not isinstance(value, list):
        sys.exit(1)
    seen = set()
    for item in value:
        if (not isinstance(item, str) or not item or "\\" in item
                or item.startswith("/") or item.endswith("/")
                or not all(0x20 <= ord(c) <= 0x7E for c in item)
                or any(part in ("", ".", "..") for part in item.split("/"))
                or item in seen):
            sys.exit(1)
        seen.add(item)
    return value


try:
    data = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
except (OSError, UnicodeDecodeError, json.JSONDecodeError):
    sys.exit(1)
if not isinstance(data, dict) or set(data.keys()) != {"launcher", "setup", "live"}:
    sys.exit(1)
if data["launcher"] != "rw-banlist":
    sys.exit(1)
setup = check_paths(data["setup"])
live = check_paths(data["live"])
if not set(live) <= set(setup) or not required_live <= set(live):
    sys.exit(1)
for item in live:
    print(item)
PYTHON
    ) || die 'некорректный файл payload.json. Переустановите меню через install.sh.'
    mapfile -t live_files <<< "$manifest_live"
fi
for file in "${live_files[@]}" "systemd/$service" "systemd/$timer"; do
    [[ -f $src/$file ]] || die "не найден файл $file. Переустановите меню через install.sh."
done
if systemctl is-active --quiet "$first_run"; then
    die "первый запуск ещё выполняется. Журнал: journalctl -u $first_run"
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
    [[ -d ${cron_file%/*} ]] || die 'для cron нужен существующий каталог /etc/cron.d.'
    if ! systemctl is-active --quiet cron.service &&
        ! systemctl is-active --quiet crond.service &&
        ! systemctl is-active --quiet cronie.service; then
        die 'запустите демон cron с поддержкой /etc/cron.d (cron, crond или cronie).'
    fi
elif [[ -n $cron_time_override ]]; then
    die 'параметр --cron-time используется только с --scheduler cron.'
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
    local source=$1 target=$2 dir
    [[ ! -L $target && ( ! -e $target || -f $target ) ]] ||
        die "неожиданный файл: $target. Уберите его и повторите."
    dir=$(mktemp -d "${target%/*}/.rw-banlist.XXXXXXXX")
    staged+=("$dir")
    targets+=("$target")
    if [[ $source == --remove ]]; then
        touch "$dir/remove"
    else
        install -o root -g root -m "$3" -- "$source" "$dir/new"
    fi
    if [[ -f $target ]]; then
        ln -- "$target" "$dir/old"
    fi
}

cleanup() {
    trap '' INT TERM HUP
    local i dir
    ui_stop
    if (( published || restore_enabled || restore_timer )) || [[ -n $cron_backup ]]; then
        ui_start 'Восстановление файлов и расписания'
    elif [[ -n $preflight ]]; then
        ui_start 'Остановка проверки'
    fi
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
                printf 'Ошибка: не удалось восстановить %s. Копия: %s/old\n' \
                    "${targets[i]}" "$dir" >&2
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
        systemctl daemon-reload || printf 'Ошибка: не удалось перезагрузить службы после отката.\n' >&2
    fi
    if (( restore_enabled )); then
        systemctl enable "$timer" || printf 'Ошибка: не удалось снова включить %s.\n' "$timer" >&2
    fi
    if [[ -n $cron_backup ]]; then
        if [[ -e $cron_backup/job || -L $cron_backup/job ]]; then
            mv -T -- "$cron_backup/job" "$cron_file" ||
                printf 'Ошибка: не удалось восстановить задание cron из %s/job.\n' "$cron_backup" >&2
        fi
        rmdir -- "$cron_backup" || :
    fi
    if (( restore_timer )); then
        systemctl start --no-block "$timer" >/dev/null ||
            printf 'Ошибка: не удалось снова запустить прежний таймер: %s.\n' "$timer" >&2
    fi
    rm -rf -- "$work"
    ui_stop
}
trap cleanup EXIT
trap 'ui_stop; printf "\nНастройка прервана.\n" >&2; exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
# DynamicUser must be able to read the staged script. Only the manager reads
# files in the private subdirectory, and passes credentials to the service.
chmod 0755 "$work"
private=$work/private
install -d -m 0700 "$private"
for rel in "${live_files[@]}"; do
    if [[ $rel == */* ]]; then
        install -d -m 0755 -- "$work/${rel%/*}"
    fi
    install -m 0644 -- "$src/$rel" "$work/$rel"
done
printf '%s\n%s\n' "$scheduler" "$cron_time" > "$private/schedule"

prompt() {
    ui_stop
    local label=$1 target=$2
    shift 2
    [[ -z ${CI:-} && -t 2 ]] || die 'для ввода новых параметров откройте rw-banlist в терминале.'
    if ! IFS= read -r "$@" -p "  $label" "${target?}" </dev/tty; then
        die 'для новых параметров нужен интерактивный терминал.'
    fi
}

prepare_secret() {
    local file=$1 label=$2 rotate_label=$3 replace=$4 value
    if (( batch )); then
        local source=$5
        if [[ $file == token && $source == - ]]; then
            cat > "$private/$file" || die 'не удалось прочитать токен из stdin.'
        else
            [[ -f $source && -r $source ]] || die "$label: нужен доступный обычный файл."
            install -m 0600 -- "$source" "$private/$file" || die "$label: ошибка чтения файла."
        fi
        return
    fi
    if (( replace )); then
        prompt "Новый $rotate_label (ввод скрыт; Enter — отмена): " value -s
    elif [[ -e $config/$file ]]; then
        install -m 0600 -- "$config/$file" "$private/$file"
        return
    else
        prompt "$label (ввод скрыт): " value -s
    fi
    printf '\n' >&2
    ui_clear
    if (( replace )) && [[ -z $value ]]; then
        printf 'Смена учётных данных отменена. Ничего не сохранено.\n'
        exit 130
    fi
    [[ -n $value ]] || die 'учётные данные не могут быть пустыми.'
    printf '%s\n' "$value" > "$private/$file"
}

url=$url_override
if [[ ! -e $config/config.env && -z $url ]]; then
    prompt 'Адрес панели (HTTPS, без /api и секретного пути входа): ' url
fi
if [[ -n $url || ! -e $config/config.env ]]; then
    [[ $url == https://* && $url != *[[:space:][:cntrl:]\'\"\\]* ]] ||
        die 'адрес панели: нужен https:// без пробелов, кавычек и обратной косой черты.'
    /usr/bin/python3 -IB - "$work" "$url" <<'PYTHON' || die 'проверьте адрес панели.'
import sys
sys.path.insert(0, sys.argv[1])
from sync_shared_lists import SettingsError, _load_base_url

try:
    _load_base_url({"REMNAWAVE_URL": sys.argv[2]})
except SettingsError as exc:
    sys.exit(str(exc))
PYTHON
fi

if [[ -e $config/config.env ]]; then
    if [[ -n $level_override || -n $ssh_override || -n $url ]]; then
        awk -v url="$url" -v level="$level_override" -v ssh="$ssh_override" '
            url && /^[[:blank:]]*REMNAWAVE_URL[[:blank:]]*=/ { next }
            level && /^[[:blank:]]*IPSUM_LEVEL[[:blank:]]*=/ { next }
            ssh && /^[[:blank:]]*BLOCKLIST_DE_SSH[[:blank:]]*=/ { next }
            { print }
            END {
                if (level) print "IPSUM_LEVEL=" level
                if (url) print "REMNAWAVE_URL=" url
            }
        ' "$config/config.env" > "$private/config.env"
    else
        install -m 0600 -- "$config/config.env" "$private/config.env"
    fi
else
    level=$level_override
    if (( batch )); then
        level=${level:-3}
    elif [[ -z $level ]]; then
        prompt 'Уровень IPsum [3]: ' level
        level=${level:-3}
        [[ $level =~ ^[1-8]$ ]] || die 'уровень IPsum должен быть целым числом от 1 до 8.'
    fi
    printf 'REMNAWAVE_URL=%s\nIPSUM_LEVEL=%s\n' "$url" "$level" > "$private/config.env"
fi
if [[ -n $ssh_override ]]; then
    printf 'BLOCKLIST_DE_SSH=%s\n' "$ssh_override" >> "$private/config.env"
fi
exclusions_source=${exclusions_override:-$config/exclusions}
if [[ -n $exclusions_override || -e $exclusions_source || -L $exclusions_source ]]; then
    [[ -f $exclusions_source || $exclusions_source == /dev/null || $batch == 0 ]] ||
        die 'для --exclusions-file нужен файл исключений или /dev/null.'
    install -m 0600 -- "$exclusions_source" "$private/exclusions"
elif [[ -e $config/schedule ]]; then
    die 'файл сохранённых исключений отсутствует. Укажите замену через --exclusions-file.'
else
    : > "$private/exclusions"
fi
prepare_secret token 'Токен Remnawave API' 'токен Remnawave API' "$rotate_token" "$token_source"
credential_props=("--property=LoadCredential=remnawave-token:$private/token"
                  "--property=LoadCredential=remnawave-exclusions:$private/exclusions")
if (( ! remove_caddy_key )) && { (( caddy )) || [[ -e $config/$key_file || -e $caddy_dropin ]]; }; then
    caddy=1
    prepare_secret "$key_file" 'Ключ Caddy Auth Portal' 'ключ Caddy Auth Portal' "$rotate_caddy_key" "$caddy_source"
    credential_props+=("--property=LoadCredential=remnawave-caddy-api-key:$private/$key_file")
fi

if (( batch )); then
    # Validate the staged copies with the same parsers as the systemd dry-run.
    /usr/bin/python3 -IB - "$work" "$url" "${extra_exclusions[@]}" <<'PYTHON'
import sys
from pathlib import Path

work = Path(sys.argv[1])
sys.path.insert(0, str(work))
import sync_shared_lists as sync

private = work / "private"
try:
    sync._load_base_url({"REMNAWAVE_URL": sys.argv[2]})
    for name, option in (("token", "--token-file"), ("caddy-api-key", "--caddy-key-file")):
        if (private / name).exists():
            sync._load_credential({"CREDENTIALS_DIRECTORY": str(private)}, option, name)
    exclusions = private / "exclusions"
    sync._load_exclusions(exclusions)
    if sys.argv[3:]:
        addresses = [sync._normalize_entry(value) for value in sys.argv[3:]]
        with exclusions.open("a+b") as stream:
            if stream.tell():
                stream.seek(-1, 2)
                if stream.read(1) != b"\n":
                    stream.write(b"\n")
            for address in addresses:
                stream.write(address.encode("ascii") + b"\n")
except sync.SettingsError as exc:
    sys.exit(f"Ошибка: {exc}")
except sync._InvalidEntry as exc:
    sys.exit(f"Ошибка: --exclude: {exc}")
PYTHON
fi

ui_stop
if (( ! check_only && ! skip_first_sync )) && ! ui_screen; then note 'После проверки настройки сохранятся, а systemd запустит синхронизацию.'; fi
preflight=$name-check-${work##*.}.service
: > "$private/progress"
: > "$private/result"
systemd-run --wait --pipe --collect --unit="$preflight" --property=DynamicUser=yes \
    --property=User=remnawave-ip-sync --property=CacheDirectory=remnawave-ip-sync \
    --property=CacheDirectoryMode=0700 --property=RuntimeMaxSec=5min --property=TimeoutStopSec=10s \
    "--property=EnvironmentFile=$private/config.env" \
    '--property=UnsetEnvironment=REMNAWAVE_TOKEN REMNAWAVE_CADDY_API_KEY' \
    "${credential_props[@]}" /usr/bin/python3 -I "$work/sync_shared_lists.py" --dry-run \
    --exclusions-file "\${CREDENTIALS_DIRECTORY}/remnawave-exclusions" \
    </dev/null >"$private/result" 2>"$private/progress" &
preflight_pid=$!
# Waiting via the shell builtin allows a signal trap to interrupt the wait.
ui_start 'Проверка источников и панели' "$private/progress"
preflight_status=0
wait "$preflight_pid" || preflight_status=$?
ui_stop
preflight_pid=
if (( preflight_status != 0 )); then
    show_preflight_failure "$private/progress"
    die 'проверка не пройдена. Сохранённые настройки и расписание не изменились.'
fi
preflight=
if ! ui_screen; then
    while IFS= read -r line; do
        if [[ $line == 'INFO Источник: '* ]]; then printf '  %s\n' "$(_ui_sanitize "${line#INFO Источник: }")"; fi
    done < "$private/progress"
    cat -- "$private/result"
fi
if (( check_only )); then
    if ui_screen && [[ -s $private/result ]]; then
        sed '1{/^$/d;}' "$private/result"
    else
        note 'Проверка пройдена. Настройки и списки не изменились.'
    fi
    exit 0
fi

ensure_dir_tree() {
    local root=$1 rel=$2 current=$1 part
    local -a parts
    IFS=/ read -r -a parts <<< "$rel"
    for part in "${parts[@]}"; do
        current+="/$part"
        [[ ! -L $current ]] ||
            die "путь $current — символическая ссылка. Уберите её и повторите."
        if [[ ! -e $current ]]; then
            install -d -o root -g root -m 0755 -- "$current" ||
                die "не удалось создать каталог $current. Проверьте свободное место и права."
        elif [[ ! -d $current ]]; then
            die "путь $current не является каталогом. Уберите его и повторите."
        fi
    done
}

ui_start 'Подготовка настроек и файлов службы'
[[ ! -L $app ]] || die "путь $app — символическая ссылка. Уберите её и повторите."
install -d -o root -g root -m 0755 -- "$app"
install -d -o root -g root -m 0700 -- "$config"
for rel in "${live_files[@]}"; do
    if [[ $rel == */* ]]; then
        ensure_dir_tree "$app" "${rel%/*}"
    fi
    stage_file "$work/$rel" "$app/$rel" 0644
done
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
elif (( remove_caddy_key )); then
    for target in "$caddy_dropin" "$config/$key_file"; do
        if [[ -e $target || -L $target ]]; then
            stage_file --remove "$target"
        fi
    done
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
    ui_stage 'Остановка таймера systemd'
    systemctl stop "$timer"
fi
if [[ -e $units/$service ]] || systemctl is-active --quiet "$service"; then
    deadline=$(( SECONDS + 310 ))
    ui_stage 'Ожидание текущей синхронизации'
    while :; do
        state=$(systemctl show -p ActiveState --value "$service")
        case "$state" in inactive|failed) break ;; esac
        (( SECONDS < deadline )) || die "служба $service не остановилась за 5 минут."
        sleep 2
    done
fi

# Keep terminal signals from interrupting the short publish/handoff phase.
trap '' INT TERM HUP
ui_stage 'Сохранение настроек и файлов службы'
if [[ -e $units/$timer ]] || (( restore_timer )); then
    if systemctl is-enabled --quiet "$timer"; then
        restore_enabled=1
    fi
    systemctl disable "$timer"
fi
for i in "${!staged[@]}"; do
    if [[ -f ${staged[i]}/remove ]]; then
        rm -- "${targets[i]}"
    else
        mv -T -- "${staged[i]}/new" "${targets[i]}"
    fi
    published=$((i + 1))
done

ui_stage 'Проверка файлов systemd'
systemd-analyze verify "$units/$service" "$units/$timer" 2>/dev/null || die 'systemd не принял файлы службы или таймера.'
ui_stage 'Перечитывание файлов systemd'
systemctl daemon-reload || die 'systemd не перечитал файлы службы. Проверьте журнал systemd.'
if (( ! skip_first_sync )); then
    ui_stage 'Передача первого запуска в systemd'
    # No --wait, --pipe or --pty: systemd runs this job with journal I/O, not
    # with file descriptors from the installer. A successful handoff is not
    # a successful sync; only this job activates the schedule after the oneshot.
    systemd-run --unit="$first_run" --collect --service-type=exec \
        --property=RuntimeMaxSec=8min --property=StandardInput=null \
        --property=StandardOutput=journal --property=StandardError=journal \
        /bin/bash "$app/systemd/first-run.sh" "$scheduler" "$cron_file" "$cron_time" >/dev/null 2>&1 ||
        die "не удалось передать первый запуск в systemd. Журнал: journalctl -u $first_run"
fi
published=0
restore_timer=0
restore_enabled=0
if [[ -n $cron_backup ]]; then
    rm -rf -- "$cron_backup"
    cron_backup=
fi
ui_stop
heading 'Настройки сохранены'
if (( skip_first_sync )); then
    note 'Первый запуск пропущен. Расписание не включено.'
    exit 0
fi
note 'Первый запуск передан systemd. Терминал можно закрыть.'
if [[ $scheduler == manual ]]; then
    note 'Последующие запуски — вручную.'
else
    note "После успешного запуска включится расписание: $(schedule_text)."
fi
printf '  sudo journalctl -fu %s -u %s\n' "$first_run" "$service"
