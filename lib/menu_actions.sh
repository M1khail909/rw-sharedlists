#!/usr/bin/env bash
# Interactive sub-flows sourced by rw-banlist.
# rw-banlist and lib/ui.sh define the globals used here.
# shellcheck shell=bash
# shellcheck disable=SC2154

enable_software_updates() (
    lock_management || return 1
    if [[ ! -f $app/repo.git/HEAD ]] || ! command -v git >/dev/null; then
        error 'для автообновления нужны Git и установка из GitHub.'
        return 1
    fi
    local templates=$app/setup/systemd
    systemd-analyze verify "$templates/$update_service" "$templates/$update_timer" &&
        install -d -o root -g root -m 0755 -- "$units" &&
        install -o root -g root -m 0644 -- "$templates/$update_service" "$templates/$update_timer" "$units/" &&
        systemctl daemon-reload &&
        systemctl enable --now "$update_timer"
)

# Call under the management lock so stopping a check cannot interrupt publication.
stop_software_updates() {
    if [[ -e $units/$update_timer || -L $units/$update_timer ]]; then
        systemctl disable --now "$update_timer" || return 1
    fi
    if [[ -e $units/$update_service || -L $units/$update_service ]]; then
        systemctl stop "$update_service" || return 1
    fi
}

disable_software_updates() (
    lock_management && stop_software_updates
)

software_update_menu() {
    local item state version
    while :; do
        ui_start 'Чтение версии и расписания обновлений' '' quiet
        version=$(version_label)
        state='выключено'
        if [[ -e $units/$update_timer || -L $units/$update_timer ]] &&
            systemctl is-enabled --quiet "$update_timer" 2>/dev/null; then
            state='включено (ежедневно)'
        fi
        ui_stop
        heading 'Обновление программы'
        printf '  Версия: %s\n' "$version"
        printf '  Автообновление: %s\n\n' "$state"
        choice 1 'Проверить и установить обновление'
        choice 2 'Включить ежедневное автообновление'
        choice 3 'Выключить автообновление'
        choice 4 'Журнал автообновления'
        choice 0 'Назад'
        menu_choice 'Пункт:' 0 || return 0
        case "$item" in
            1)
                /usr/bin/python3 -I "$app/setup/self_update.py" || : ;;
            2)
                printf '  Новые версии получают права root. Включайте автообновление, только если доверяете репозиторию.\n'
                if confirm 'Включить ежедневное автообновление?'; then
                    if ui_run 'Включение автообновления' enable_software_updates; then
                        printf '  Автообновление включено.\n'
                    else
                        error 'не удалось включить автообновление.'
                    fi
                else
                    printf '  Автообновление не включено.\n'
                fi ;;
            3)
                if ui_run 'Отключение автообновления' disable_software_updates; then
                    printf '  Автообновление выключено.\n'
                else
                    error 'не удалось выключить автообновление.'
                fi ;;
            4) show_log -u "$update_service" ;;
            0) return 0 ;;
            '') : ;;
            *) error 'нет такого пункта.' ;;
        esac
    done
}

show_exclusions() {
    if [[ -s $1 ]]; then
        nl -ba -w3 -s'  ' -- "$1" | sed 's/[[:cntrl:]]/ /g'
    else
        printf '  Исключений нет.\n'
    fi
}

ask_exclusion() {
    while ask "$1" entry; do
        entry=$(trim "$entry")
        [[ -n $entry ]] || return 0
        if /usr/bin/python3 -I "$config_tool" validate-exclusion "$entry"; then
            return 0
        fi
    done
    return 1
}

manage_exclusions() (
    local work draft expected_sha item entry line total path saved_total draft_total notice='' dirty=0
    work=$(mktemp -d /run/rw-banlist.XXXXXXXX) || {
        error 'не удалось создать временный каталог.'
        return 1
    }
    trap 'rm -rf -- "$work"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    draft=$work/exclusions
    if [[ -f $config/exclusions && ! -L $config/exclusions ]]; then
        cp -- "$config/exclusions" "$draft" || return 1
        expected_sha=$(_exclusions_sha256 "$draft") || return 1
    elif [[ ! -e $config/exclusions && ! -L $config/exclusions ]]; then
        : > "$draft" || return 1
        expected_sha=missing
        if [[ -e $config/schedule ]]; then
            warn 'сохранённый файл исключений отсутствует; можно создать новый в этом меню.'
        fi
    else
        error "неожиданный файл: $config/exclusions. Уберите его и повторите."
        return 1
    fi
    while :; do
        if [[ -n $notice ]]; then
            printf '  %s\n' "$notice"
            notice=
        fi
        heading 'Исключения IPv4, IPv6 и CIDR · все списки'
        printf '  Записей в черновике: %s\n' "$(count_entries "$draft")"
        printf '  После сохранения исключения действуют для всех списков.\n'
        if (( dirty )); then
            printf '  Есть несохранённые изменения.\n'
        fi
        printf '\n'
        choice 1 'Показать исключения'
        choice 2 'Добавить адрес или подсеть'
        choice 3 'Удалить строку по номеру'
        choice 4 'Загрузить черновик из файла'
        choice 5 'Очистить черновик'
        choice 6 'Проверить и сохранить'
        choice 0 'Назад без сохранения'
        menu_choice 'Пункт:' || return 0
        case "$item" in
            1)
                show_exclusions "$draft" ;;
            2)
                ask_exclusion 'IPv4, IPv6 или CIDR (можно с # комментарием; Enter — отмена):' || return 0
                if [[ -n $entry ]]; then
                    { awk '1' "$draft" && printf '%s\n' "$entry"; } > "$work/next" || {
                        error 'не удалось записать черновик.'
                        continue
                    }
                    mv -T -- "$work/next" "$draft" || {
                        error 'не удалось записать черновик.'
                        continue
                    }
                    dirty=1
                    notice='Запись добавлена в черновик.'
                fi ;;
            3)
                show_exclusions "$draft"
                ask 'Номер строки (Enter — отмена):' line || return 0
                line=$(trim "$line")
                [[ -n $line ]] || continue
                total=$(awk 'END { print NR + 0 }' "$draft") || continue
                if [[ $line =~ ^[1-9][0-9]{0,8}$ ]] && (( line <= total )); then
                    sed -i "${line}d" "$draft" || {
                        error 'не удалось изменить черновик.'
                        continue
                    }
                    dirty=1
                    notice='Строка удалена из черновика.'
                else
                    error 'укажите номер строки из черновика.'
                fi ;;
            4)
                ask 'Путь к текстовому файлу (Enter — отмена):' path || return 0
                [[ -n $path ]] || continue
                if [[ -f $path && $path != "$draft" ]] &&
                    ui_run 'Загрузка исключений' cp -- "$path" "$work/next" &&
                    mv -T -- "$work/next" "$draft"; then
                    dirty=1
                    notice='Файл загружен в черновик.'
                else
                    error 'не удалось открыть файл.'
                fi ;;
            5)
                total=$(awk 'END { print NR + 0 }' "$draft") || total=0
                if confirm "Очистить черновик? Будет удалено записей: $total."; then
                    : > "$draft" || {
                        error 'не удалось очистить черновик.'
                        continue
                    }
                    dirty=1
                    notice='Черновик очищен.'
                else
                    notice='Очистка отменена.'
                fi ;;
            6)
                if (( ! dirty )); then
                    notice='Нет изменений для сохранения.'
                    continue
                fi
                if ! ui_screen; then
                    saved_total=0
                    if [[ -f $config/exclusions ]]; then
                        saved_total=$(count_entries "$config/exclusions")
                    fi
                    draft_total=$(count_entries "$draft")
                    printf '  Будет сохранено записей: %s (сейчас %s).\n' "$draft_total" "$saved_total"
                    printf '  После проверки настройки сохранятся, а systemd получит задание на синхронизацию.\n'
                fi
                if configure 'Проверяю и сохраняю исключения…' --exclusions-file "$draft" \
                    --expected-exclusions-sha256 "$expected_sha"; then
                    return 0
                fi
                notice='Черновик не сохранён; исправьте ошибку и повторите.' ;;
            0)
                if (( dirty )); then
                    if ! confirm 'Отменить несохранённые изменения?'; then
                        continue
                    fi
                fi
                return 0 ;;
            '') : ;;
            *) error 'нет такого пункта.' ;;
        esac
    done
)

change_credentials() {
    local item caddy_state
    while :; do
        heading 'Токены и ключи'
        if [[ -e $config/$key_file || -L $config/$key_file ]]; then
            caddy_state='настроен'
        elif [[ -e $caddy_dropin ]]; then
            caddy_state='настроен не полностью'
        else
            caddy_state='не настроен'
        fi
        printf '  Ключ Caddy Auth Portal: %s\n' "$caddy_state"
        printf '  Ввод скрыт. Новые данные сохранятся только после проверки панели.\n\n'
        choice 1 'Сменить токен Remnawave API'
        choice 2 'Задать или сменить ключ Caddy Auth Portal'
        choice 3 'Сменить оба сразу'
        choice 4 'Удалить ключ Caddy Auth Portal'
        choice 0 'Назад'
        menu_choice 'Пункт:' || return 0
        case "$item" in
            1) configure 'Замена токена Remnawave API.' --rotate-token || : ;;
            2) configure 'Настройка ключа Caddy Auth Portal.' --rotate-caddy-key || : ;;
            3) configure 'Замена учётных данных Remnawave и Caddy.' --rotate-token --rotate-caddy-key || : ;;
            4)
                if [[ $caddy_state == 'не настроен' ]]; then
                    warn 'ключ Caddy Auth Portal не настроен.'
                elif confirm 'Проверить доступ без X-Api-Key и удалить ключ?'; then
                    configure 'Отключение Caddy Auth Portal.' --remove-caddy-key || :
                fi ;;
            0) return 0 ;;
            *) error 'нет такого пункта.'; continue ;;
        esac
        return 0
    done
}

stop_transient() {
    local unit=$1 loaded
    # A collected unit can disappear between listing it and stopping it.
    loaded=$(systemctl list-units --all --plain --no-legend "$unit") || return 1
    if [[ -n $loaded ]] && ! systemctl stop "$unit"; then
        loaded=$(systemctl list-units --all --plain --no-legend "$unit") || return 1
        [[ -z $loaded ]]
    fi
}

# Delete through systemd-run --pipe: Python stdout is the result, stderr is
# diagnostics. The private stderr file lets ui_start show stage messages.
remove_panel_lists() (
    local ssh=$1 work out err pid status=0 line
    local -a credentials=("--property=LoadCredential=remnawave-token:$config/token")
    work=$(mktemp -d /run/rw-banlist.XXXXXXXX) || {
        error 'не удалось создать временный каталог для удаления.'
        return 1
    }
    out=$work/stdout
    err=$work/stderr
    : > "$out" || { rm -rf -- "$work"; return 1; }
    : > "$err" || { rm -rf -- "$work"; return 1; }
    trap 'ui_stop || :; rm -rf -- "$work"' EXIT
    trap 'ui_stop || :; printf "\n  Ожидание остановлено; удаление может продолжиться в фоне.\n" >&2; exit 130' INT
    trap 'ui_stop || :; exit 143' TERM
    trap 'ui_stop || :; exit 129' HUP
    if [[ -e $config/caddy-api-key || -L $config/caddy-api-key ]]; then
        credentials+=("--property=LoadCredential=remnawave-caddy-api-key:$config/caddy-api-key")
    fi
    systemd-run --wait --pipe --collect --unit="$app_name-remove.service" \
        --property=DynamicUser=yes --property=RuntimeMaxSec=5min \
        "--property=EnvironmentFile=$config/config.env" \
        '--property=UnsetEnvironment=REMNAWAVE_TOKEN REMNAWAVE_CADDY_API_KEY' \
        "${credentials[@]}" /usr/bin/python3 -I "$app/setup/sync_shared_lists.py" \
        --blocklist-de-ssh "$ssh" --delete-panel-lists </dev/null >"$out" 2>"$err" &
    pid=$!
    ui_start 'Удаление списков из панели' "$err"
    wait "$pid" || status=$?
    ui_stop
    if (( status != 0 )); then
        while IFS= read -r line; do
            case $line in
                'ERROR '*) error "$(_ui_sanitize "${line#ERROR }")" ;;
                'INFO '*': удалён из панели') printf '  %s\n' "$(_ui_sanitize "${line#INFO }")" ;;
            esac
        done < "$err"
    fi
    return "$status"
)

uninstall() (
    local locked=0
    if [[ ${1:-} == --locked ]]; then
        locked=1
        shift
    fi
    local mode=$1 stale suffix systemd_installed=0
    local dropin=$units/$service.d
    if (( ! locked )); then
        lock_management || return 1
    fi
    if [[ -e $launcher || -L $launcher ]]; then
        if [[ ! -L $launcher || $(readlink -- "$launcher") != "$app/rw-banlist" ]]; then
            error "$launcher не является ссылкой на установленное меню; файл не изменён."
            return 1
        fi
    fi
    if [[ $mode == 2 ]] &&
        [[ ! -f $config/config.env || ! -f $config/token || ! -r $app/setup/sync_shared_lists.py ||
           ( -e $dropin/10-caddy-auth.conf && ! -f $config/caddy-api-key ) ]]; then
        error 'не найдены сохранённые настройки, токен или файлы для удаления списков.'
        return 1
    fi

    trap ui_stop EXIT
    ui_start 'Остановка служб и расписаний'
    if [[ -e $units/$update_service || -L $units/$update_service ||
          -e $units/$update_timer || -L $units/$update_timer ]]; then
        systemd_installed=1
        stop_software_updates || return 1
    fi
    if [[ $mode == 2 || -e $app/systemd/first-run.sh || -e $units/$service ||
          -e $units/$timer || -e $cron_file || -L $cron_file ]]; then
        systemd_installed=1
        # The detached first run can enable a schedule; stop it before either scheduler.
        stop_transient "$first_run" || return 1
        stop_transient "$app_name-remove.service" || return 1
        if [[ -e $units/$timer ]]; then
            systemctl disable --now "$timer" || return 1
        fi
        rm -f -- "$cron_file" || return 1
        if [[ -e $units/$service ]]; then
            systemctl stop "$service" || return 1
        fi
    fi
    for stale in "/run/$app_name".????????; do
        suffix=${stale##*.}
        [[ -d $stale && ! -L $stale && -O $stale && $suffix =~ ^[A-Za-z0-9]{8}$ ]] || continue
        stop_transient "$app_name-check-$suffix.service" || return 1
        rm -rf -- "$stale" || return 1
    done

    ui_stop
    if [[ $mode == 2 ]] && ! remove_panel_lists "$2"; then
        error 'удаление списков не подтверждено. Локальные файлы и токены сохранены, расписания отключены. Проверьте списки в панели.'
        return 1
    fi

    ui_start 'Удаление локальных данных'
    for stale in "${cron_file%/*}/.$app_name".???????? "${cron_file%/*}/.$app_name-backup".????????; do
        suffix=${stale##*.}
        [[ ! -L $stale && -O $stale && $suffix =~ ^[A-Za-z0-9]{8}$ ]] || continue
        if [[ -d $stale ]]; then
            rm -f -- "$stale/job" && rmdir -- "$stale" || return 1
        elif [[ -f $stale ]]; then
            rm -f -- "$stale" || return 1
        fi
    done
    rm -f -- "$units/$service" "$units/$timer" "$dropin/10-caddy-auth.conf" \
        "$units/$update_service" "$units/$update_timer" \
        "/var/lib/systemd/timers/stamp-$timer" \
        "/var/lib/systemd/timers/stamp-$update_timer" || return 1
    if [[ -d $dropin && ! -L $dropin ]]; then
        rmdir --ignore-fail-on-non-empty -- "$dropin" || return 1
    fi
    if (( systemd_installed )); then
        systemctl daemon-reload || return 1
    fi
    rm -rf -- "$config" "$app" "/var/cache/$app_name" "/var/cache/private/$app_name" || return 1
    rm -f -- "$launcher"
)

_uninstall_menu_locked() {
    local item ssh=off configured=0
    local -a lists=("${managed_lists[@]:0:3}")
    if [[ -f $config/config.env ]]; then
        configured=1
        read_overview
    fi
    heading 'Удаление rw-banlist'
    if (( configured )); then
        printf '  Панель         %s\n' "$panel_host"
        printf '  Расписание     %s\n' "$saved"
    else
        printf '  Синхронизация ещё не настроена.\n'
    fi
    heading 'Что удалить?'
    choice 1 'Только программу и локальные данные'
    if (( configured )); then choice 2 'Программу, данные и списки из панели'; fi
    choice 0 'Назад'
    menu_choice 'Пункт:' 0 || return 1
    case "$item" in
        0) return 1 ;;
        1) ;;
        2)
            if (( ! configured )); then error 'нет такого пункта.'; return 1; fi
            ssh=$(ssh_value) || return 1
            case "$ssh" in
                on) lists+=("${managed_lists[3]}") ;;
                off) ;;
                *) error 'сначала исправьте настройку blocklist.de SSH (2 → 4).'; return 1 ;;
            esac ;;
        *) error 'нет такого пункта.'; return 1 ;;
    esac

    local question='Удалить rw-banlist и локальные данные?'
    if (( configured )); then
        if [[ $panel_host != 'адрес не проверен' ]]; then
            printf '  https://%s\n' "$panel_host"
        fi
        if [[ $item == 2 ]]; then
            question='Удалить rw-banlist, локальные данные и списки из панели?'
            heading 'Из панели будут удалены списки'
            local name
            for name in "${lists[@]}"; do printf '  %s−%s %s\n' "$red" "$reset" "$name"; done
            printf '\n  Уберите ссылки ext: из профилей вручную.\n'
            printf '  Профили и ноды не изменятся.\n'
        else
            printf '\n  Списки останутся в панели.\n'
        fi
    fi
    printf '  Журнал systemd сохранится.\n\n'
    printf '  %s%sЭто действие нельзя отменить.%s\n' "$bold" "$red" "$reset"
    if ! confirm "$question"; then
        printf '  Удаление отменено.\n'
        return 1
    fi
    if uninstall --locked "$item" "$ssh"; then
        printf '  Программа и локальные данные удалены.\n'
        if [[ $item == 2 ]]; then
            printf '  В панели %s больше нет списков:\n' "$panel_host"
            printf '    %s\n' "${lists[@]}"
        fi
        return 0
    fi
    error 'Не удалось завершить удаление. Проверьте состояние служб и расписания.'
    return 1
}

uninstall_menu() {
    local status=0
    lock_management || return 1
    _uninstall_menu_locked || status=$?
    exec 9>&-
    return "$status"
}
