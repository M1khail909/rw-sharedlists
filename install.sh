#!/usr/bin/env bash
set -euo pipefail
umask 077

name=remnawave-ip-sync
app=/opt/rw-sharedlists
setup=$app/setup
launcher=/usr/local/bin/rw-banlist
upstream=https://github.com/M1khail909/rw-sharedlists.git
bootstrap_url=https://raw.githubusercontent.com/M1khail909/rw-sharedlists/main/install.sh

# The GitHub bootstrap runs before the installed UI is available.
ui_bold='' ui_reset='' stage_fd='' stage_pid=
if [[ -t 2 && ${TERM:-dumb} != dumb && ! -v NO_COLOR && -z ${CI:-} ]]; then
    ui_bold=$'\e[1m' ui_reset=$'\e[0m'
fi

stage_render() {
    local label=$1 frames="|/-\\" tick=0 start=$SECONDS elapsed width text size
    local interval=15
    if [[ -n $ui_bold ]]; then interval=0.15; else printf '  %s…\n' "$label" >&2; fi
    while :; do
        elapsed=$((SECONDS - start))
        if [[ -n $ui_bold ]]; then
            size=$(stty size <&2 2>/dev/null) || size=
            width=${size##* }
            [[ $width =~ ^[1-9][0-9]*$ ]] || width=80
            width=$((width - 9 - ${#elapsed}))
            text=$label
            if (( width > 1 && ${#text} > width )); then text=${text:0:width-1}…; fi
            printf '\r\e[2K\e[36m%s\e[0m  %s  %s с' "${frames:tick%4:1}" "$text" "$elapsed" >&2
        elif (( tick )); then
            printf '  %s  %s с\n' "$label" "$elapsed" >&2
        fi
        tick=$((tick+1))
        if IFS= read -rt "$interval" _; then break; else (( $? > 128 )) || break; fi
    done
}

stage_start() {
    exec {stage_fd}> >(stage_render "$1" 9>&-)
    stage_pid=$!
}

stage_cancel() {
    [[ -n $stage_pid ]] || return 0
    exec {stage_fd}>&-
    wait "$stage_pid" 2>/dev/null || :
    stage_pid=
    if [[ -n $ui_bold ]]; then printf '\r\e[2K' >&2; fi
}

run_stage_or_die() {
    local message=$2 status=0
    stage_start "$1"
    shift 2
    "$@" || status=$?
    stage_cancel
    case $status in
        0) return 0 ;;
        129|130|143) exit "$status" ;;
        *) die "$message" ;;
    esac
}

usage() {
    cat <<'EOF'
Установка rw-banlist

Из локальной копии без автообновления через Git:
  sudo bash install.sh

С GitHub, с поддержкой обновлений по стабильным тегам:
  bash <(curl -fsSL https://raw.githubusercontent.com/M1khail909/rw-sharedlists/main/install.sh)

Переход с установленной через Git версии v1 на последнюю стабильную v2:
  bash <(curl -fsSL https://raw.githubusercontent.com/M1khail909/rw-sharedlists/main/install.sh) --migrate-v2

Если стабильных тегов нет, установится ветка main.
Установщик сохраняет настройки панели и расписание.
Для первоначальной настройки откройте меню: rw-banlist
EOF
}

die() {
    stage_cancel
    printf '%sОшибка:%s %s\n' "$ui_bold" "$ui_reset" "$*" >&2
    exit 1
}

die_root() {
    die 'нужны права root. Из каталога проекта запустите sudo bash install.sh.'
}

heading() {
    printf '%s%s%s\n' "$ui_bold" "$1" "$ui_reset" >&2
}

report_installed() {
    stage_cancel
    printf 'Меню установлено. Запуск: rw-banlist\n'
}

check_destination() {
    local dir
    for dir in "$app" "$setup" "$setup/systemd"; do
        [[ ! -L $dir ]] ||
            die "путь $dir — символическая ссылка. Уберите её и повторите запуск."
    done
    if [[ -e $launcher || -L $launcher ]]; then
        [[ -L $launcher && $(readlink -- "$launcher") == "$app/rw-banlist" ]] ||
            die "$launcher уже занят и не указывает на $app/rw-banlist. Переместите или удалите этот файл и повторите запуск."
    fi
}

link_launcher() {
    if [[ ! -L $launcher ]]; then
        if [[ ! -d ${launcher%/*} ]]; then
            install -d -o root -g root -m 0755 -- "${launcher%/*}" ||
                die "не удалось создать ${launcher%/*}. Проверьте права и повторите запуск."
        fi
        ln -sT -- "$app/rw-banlist" "$launcher" ||
            die "не удалось создать ссылку $launcher. Проверьте права на ${launcher%/*} и повторите запуск."
    fi
}

install_from_git() (
    (( EUID == 0 )) || die_root "${BASH_SOURCE[0]}" --clone
    command -v git >/dev/null ||
        die 'для установки с GitHub нужен Git. Установите Git и повторите запуск.'
    trap stage_cancel EXIT
    stage_start 'Проверка Python и каталогов'
    /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' ||
        die 'нужен Python 3.11 или новее в /usr/bin/python3. Обновите Python и повторите запуск.'
    check_destination
    stage_cancel
    if [[ ${1:-} == --migrate-v2 && ( ! -d $app/repo.git || -L $app/repo.git ) ]]; then
        die 'для перехода на v2 нужна существующая установка через GitHub.'
    fi
    if [[ -d $app/repo.git && ${1:-} != --migrate-v2 ]]; then
        [[ -f $setup/self_update.py ]] ||
            die "не найден $setup/self_update.py. Проверьте целостность установки в $app."
        heading 'Обновление rw-banlist'
        /usr/bin/python3 -I "$setup/self_update.py"
    else
        if [[ ${1:-} == --migrate-v2 ]]; then
            # The installed v1 updater cannot deploy a modular release.
            heading 'Переход rw-banlist с v1 на v2'
        else
            heading 'Установка rw-banlist с GitHub'
            install -d -o root -g root -m 0755 -- "$app" ||
                die "не удалось создать каталог $app. Проверьте свободное место и права."
        fi
        work=$(mktemp -d "$app/.clone.XXXXXXXX") ||
            die "не удалось создать временный каталог в $app. Проверьте свободное место и права."
        trap 'stage_cancel; rm -rf -- "$work"' EXIT
        trap 'stage_cancel; printf "Установка прервана.\n" >&2; exit 130' INT
        trap 'exit 143' TERM
        trap 'exit 129' HUP
        git_clean() {
            env -i PATH="$PATH" GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
                GIT_TERMINAL_PROMPT=0 git -c core.hooksPath=/dev/null \
                -c http.lowSpeedLimit=1 -c http.lowSpeedTime=30 "$@"
        }
        # shellcheck disable=SC2317,SC2329 # Passed to run_stage_or_die.
        clone_repository() {
            git_clean clone --bare --single-branch --branch main --no-tags \
                -- "$upstream" "$work/repo.git" >"$work/git.log" 2>&1
        }
        run_stage_or_die 'Клонирование репозитория' \
            'не удалось клонировать репозиторий с GitHub. Проверьте подключение к сети и доступ к репозиторию, затем повторите запуск.' \
            clone_repository
        git_clean --git-dir "$work/repo.git" show refs/heads/main:self_update.py \
            >"$work/self_update.py" 2>>"$work/git.log" ||
            die 'в клоне нет файла self_update.py. Убедитесь, что установщик опубликован в ветке main, и повторите запуск.'
        if [[ ${1:-} == --migrate-v2 ]]; then
            /usr/bin/python3 -I "$work/self_update.py" --migrate-v2
        else
            /usr/bin/python3 -I "$work/self_update.py" --bootstrap "$work/repo.git"
        fi
    fi
    exec 9>"/run/$name.install.lock" ||
        die "не удалось открыть файл блокировки /run/$name.install.lock. Проверьте права на /run."
    flock -n 9 ||
        die 'другая установка или настройка уже выполняется. Дождитесь её завершения и повторите запуск.'
    check_destination
    [[ -x $app/rw-banlist ]] ||
        die "после установки не найден $app/rw-banlist. Повторите установку с GitHub."
    link_launcher
    report_installed
)

run_as_root() (
    command -v sudo >/dev/null ||
        die 'для установки нужны права root, но sudo не найден. Запустите установщик от пользователя root.'
    work=$(mktemp -d) ||
        die 'не удалось создать временный каталог. Проверьте свободное место в /tmp.'
    trap 'stage_cancel; rm -rf -- "$work"' EXIT
    trap 'stage_cancel; printf "Установка прервана.\n" >&2; exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    # shellcheck disable=SC2317,SC2329 # Passed to run_stage_or_die.
    download_installer() {
        curl --disable --fail --silent --show-error --proto '=https' \
            --connect-timeout 10 --max-time 30 --max-filesize 1048576 \
            --output "$work/install.sh" -- "$bootstrap_url" 2>>"$work/curl.log"
    }
    run_stage_or_die 'Скачивание установщика' \
        'не удалось скачать установщик с GitHub. Проверьте подключение к сети и повторите запуск.' \
        download_installer
    [[ -s $work/install.sh ]] ||
        die 'GitHub вернул пустой установщик. Повторите запуск позже.'
    printf '  Для установки нужны права root.\n' >&2
    sudo -- /bin/bash "$work/install.sh" "$1"
)

if [[ $# == 1 && ( $1 == -h || $1 == --help ) ]]; then
    usage
    exit 0
fi
if [[ $# == 1 && $1 == --migrate-v2 ]]; then
    if (( EUID == 0 )); then
        install_from_git --migrate-v2
    else
        run_as_root --migrate-v2
    fi
    exit 0
fi
if [[ $# == 1 && $1 == --clone ]]; then
    install_from_git
    exit 0
fi
if (( $# )); then
    stage_cancel
    printf '%sОшибка:%s неизвестный параметр.\n' "$ui_bold" "$ui_reset" >&2
    printf '  Настройки синхронизации меняются в меню rw-banlist.\n\n' >&2
    printf '  Справка:\n    bash install.sh --help\n' >&2
    exit 1
fi
if [[ ${BASH_SOURCE[0]} == /dev/fd/* || -p ${BASH_SOURCE[0]} ]]; then
    if (( EUID == 0 )); then
        install_from_git
    else
        run_as_root --clone
    fi
    if [[ -t 0 && -t 1 && ! -f /etc/$name/config.env ]]; then
        exec "$launcher"
    fi
    exit 0
fi

(( EUID == 0 )) || die_root "${BASH_SOURCE[0]}"
src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P) ||
    die 'не удалось определить каталог установщика. Запустите установщик из полного репозитория.'
[[ -f $src/payload.json && ! -L $src/payload.json ]] ||
    die 'рядом с install.sh нет файла payload.json. Запустите установщик из полного репозитория.'
manifest_setup=$(/usr/bin/python3 -I - "$src/payload.json" <<'PYTHON'
import json
import sys
from pathlib import Path

required_live = {"sync_shared_lists.py", "systemd/first-run.sh"}
required_setup = {
    "payload.json",
    "configure.sh",
    "self_update.py",
    *required_live,
    "systemd/sync-history.py",
    "systemd/remnawave-ip-sync.service",
    "systemd/remnawave-ip-sync.timer",
    "systemd/remnawave-ip-sync-update.service",
    "systemd/remnawave-ip-sync-update.timer",
}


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
if not required_live <= set(live) <= set(setup) or not required_setup <= set(setup):
    sys.exit(1)
for item in setup:
    print(item)
PYTHON
) || die 'некорректный файл payload.json. Запустите установщик из полного репозитория.'
mapfile -t setup_files <<< "$manifest_setup"
for rel in rw-banlist "${setup_files[@]}"; do
    [[ -f $src/$rel ]] ||
        die "рядом с install.sh нет файла $rel. Запустите установщик из полного репозитория."
done

# Serialize payload updates with service configuration.
exec 9>"/run/$name.install.lock" ||
    die "не удалось открыть файл блокировки /run/$name.install.lock. Проверьте права на /run."
flock -n 9 ||
    die 'другая установка или настройка уже выполняется. Дождитесь её завершения и повторите запуск.'
check_destination
if [[ -e $app/repo.git || -L $app/repo.git ]]; then
    die 'эта установка управляется через Git. Обновите её командой с GitHub или через меню rw-banlist.'
fi

heading 'Установка rw-banlist из локальной копии'
install -d -o root -g root -m 0755 -- "$app" ||
    die "не удалось создать каталог $app. Проверьте свободное место и права."
# Finish copying before replacing any part of a previous local installation.
work=$(mktemp -d "$app/.install.XXXXXXXX") ||
    die "не удалось создать временный каталог в $app. Проверьте свободное место и права."
trap 'stage_cancel; rm -rf -- "$work"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# Snapshot the checkout once. Local installs never need Git at runtime.
local_version() {
    local branch tag label=local
    local -a repo=(env -i PATH="$PATH" SUDO_UID="${SUDO_UID:-}" GIT_ALLOW_PROTOCOL=
        GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null git -C "$src")
    if [[ -e $src/.git ]] && command -v git >/dev/null &&
        branch=$("${repo[@]}" symbolic-ref --quiet --short HEAD 2>/dev/null) &&
        [[ $branch != main && $branch =~ ^[[:alnum:]_./+-]+$ ]]; then
        tag=$("${repo[@]}" describe --tags --abbrev=0 --match 'v[0-9]*.[0-9]*.[0-9]*' \
            --exclude '*-*' --exclude '*+*' HEAD 2>/dev/null) || tag=
        if [[ $tag =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then label=$tag; fi
        label+="-$branch"
    fi
    printf '%s\n' "$label"
}

ensure_dir_tree() {
    local rel=$2 current=$1 part
    local -a parts
    IFS=/ read -r -a parts <<< "$rel"
    for part in "${parts[@]}"; do
        current+="/$part"
        [[ ! -L $current ]] ||
            die "путь $current — символическая ссылка. Уберите её и повторите запуск."
        if [[ ! -e $current ]]; then
            install -d -o root -g root -m 0755 -- "$current" ||
                die "не удалось создать каталог $current. Проверьте свободное место и права."
        elif [[ ! -d $current ]]; then
            die "путь $current не является каталогом. Уберите его и повторите запуск."
        fi
    done
}

prepare_payload() {
    local rel
    mkdir -p "$work/setup" >>"$work/install.log" 2>&1 || return 1
    local_version > "$work/setup/local.version" || return 1
    for rel in "${setup_files[@]}"; do
        if [[ $rel == */* ]]; then
            install -d -o root -g root -m 0755 -- "$work/setup/${rel%/*}" >>"$work/install.log" 2>&1 || return 1
        fi
        install -o root -g root -m 0644 -- "$src/$rel" "$work/setup/$rel" >>"$work/install.log" 2>&1 || return 1
    done
    install -o root -g root -m 0755 -- "$src/rw-banlist" "$work/rw-banlist" >>"$work/install.log" 2>&1
}
run_stage_or_die 'Установка файлов' \
    "не удалось установить файлы меню. Проверьте свободное место и права на $app и повторите запуск." \
    prepare_payload

install -d -o root -g root -m 0755 -- "$setup" ||
    die "не удалось создать каталоги меню в $app. Проверьте свободное место и права."
for rel in "${setup_files[@]}"; do
    if [[ $rel == */* ]]; then
        ensure_dir_tree "$setup" "${rel%/*}"
    fi
done
for rel in "${setup_files[@]}" local.version; do
    [[ ! -d $setup/$rel ]] ||
        die "путь $setup/$rel занят каталогом. Уберите его и повторите запуск."
done
[[ ! -d $app/rw-banlist ]] ||
    die "путь $app/rw-banlist занят каталогом. Уберите его и повторите запуск."
stage_start 'Публикация меню'
trap '' INT TERM HUP
publish_payload() {
    local rel
    for rel in "${setup_files[@]}" local.version; do
        mv -T -- "$work/setup/$rel" "$setup/$rel" || return 1
    done
    mv -T -- "$work/rw-banlist" "$app/rw-banlist"
}
if ! publish_payload; then
    die 'не удалось опубликовать файлы меню. Повторите установку; часть файлов могла обновиться.'
fi
link_launcher
report_installed
