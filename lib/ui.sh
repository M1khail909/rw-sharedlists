#!/usr/bin/env bash
# Shared terminal UI, spinner, sanitization, and prompt helpers.
# Sourced by rw-banlist, configure.sh, and systemd/first-run.sh.

bold='' cyan='' red='' reset=''
if [[ -t 1 && ${TERM:-dumb} != dumb && ! -v NO_COLOR && -z ${CI:-} ]]; then
    bold=$'\e[1m'
    cyan=$'\e[36m'
    # shellcheck disable=SC2034 # Used by lib/menu_actions.sh.
    red=$'\e[31m'
    reset=$'\e[0m'
fi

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

trim() {
    local value=$1
    value=${value#"${value%%[![:space:]]*}"}
    value=${value%"${value##*[![:space:]]}"}
    printf '%s' "$value"
}

error() { printf 'Ошибка: %s\n' "$*" >&2; }
warn() { printf 'Внимание: %s\n' "$*" >&2; }
note() { printf '  %s\n' "$*"; }
die() { ui_stop; printf 'Ошибка: %s\n' "$*" >&2; exit 1; }

banner() {
    printf '\n%s%s%s  %s\n' "$bold" rw-banlist "$reset" "$1"
}

heading() {
    printf '\n%s%s%s\n' "$bold" "$1" "$reset"
}

declare -a choices=()
choice() {
    choices[$1]=$2
}

menu_row() {
    local number=$1
    if [[ $number == "$focus" ]]; then
        printf ' %s%s› %2s  %s%s\n' "$bold" "$cyan" "$number" "${choices[number]}" "$reset"
    else
        printf '   %s%2s%s  %s\n' "$cyan" "$number" "$reset" "${choices[number]}"
    fi
}

read_selection() {
    local key seq previous row digits='' count=${#choices[@]} initial=$focus
    printf '  %s↑↓%s выбор  Enter подтвердить  ·  %s \e7' "$cyan" "$reset" "$1" >&2
    while IFS= read -rsn1 key; do
        previous=$focus
        case $key in
            '') item=${digits:-$focus}; return 0 ;;
            $'\004') return 1 ;;
            $'\e')
                IFS= read -rsn2 -t 0.2 seq || continue
                case $seq in
                    '[A'|OA) focus=$(((focus + count - 1) % count)) ;;
                    '[B'|OB) focus=$(((focus + 1) % count)) ;;
                    *) continue ;;
                esac
                digits='' ;;
            [0-9]) digits+=$key ;;
            $'\177'|$'\b')
                digits=${digits%?}
                if [[ -z $digits ]]; then focus=$initial; fi ;;
            *) digits='?' ;;
        esac
        if [[ $digits =~ ^(0|[1-9][0-9]?)$ ]] && (( digits < count )); then
            focus=$digits
        fi
        # Rows are numbered 1…N, then 0. Only repaint the two changed rows.
        if [[ $previous != "$focus" ]]; then
            for row in "$previous" "$focus"; do
                printf '\e8\r\e[%dA' "$((row ? count - row + 1 : 1))"
                menu_row "$row"
            done
        fi
        printf '\e8\e[K%.3s' "$digits" >&2
    done
    return 1
}

select_choice() {
    local focus='' number rows width label
    if ui_screen; then
        read -r rows width < <(stty size <&2 2>/dev/null) || :
        if (( ${rows:-0} == 0 )); then rows=24; fi
        if (( ${width:-0} == 0 )); then width=80; fi
        # Relative cursor movement needs one physical line per choice and prompt.
        if (( rows > ${#choices[@]} && width >= 56 )); then
            focus=${2:-1}
            for label in "${choices[@]}"; do
                if (( ${#label} + 7 >= width )); then focus=; break; fi
            done
        fi
    fi
    for ((number=1; number<${#choices[@]}; number++)); do menu_row "$number"; done
    menu_row 0
    if [[ -n $focus ]]; then
        read_selection "$1"
    else
        read_answer "$1" item
    fi
}

read_answer() {
    local prompt=$1 target=$2
    if [[ -t 0 ]]; then
        [[ -t 2 && -z ${CI:-} ]] || return 1
        printf '  %s ' "$prompt" >&2
    fi
    IFS= read -r "${target?}"
}

ask() {
    read_answer "$@" || return 1
    ui_clear
}

# Returning from a submenu restores the overview. After an action the
# result occupies that space instead, leaving room for all numbered choices.
menu_choice() {
    select_choice "$@" || { choices=(); return 1; }
    choices=()
    ui_clear
    compact=0
    # shellcheck disable=SC2034 # Used by rw-banlist.
    if ui_screen && [[ -n $item && $item != 0 ]]; then compact=1; fi
}

confirm() {
    local answer hint='[y/N]'
    if ui_screen; then hint="${bold}${cyan}[y/N]${reset}"; fi
    while read_answer "$1 $hint" answer; do
        case "$answer" in
            y|Y) ui_clear; return 0 ;;
            ''|n|N) ui_clear; return 1 ;;
            *) error 'введите y для подтверждения или нажмите Enter для отмены.' ;;
        esac
    done
    return 1
}
