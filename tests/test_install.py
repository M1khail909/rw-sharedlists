import errno
import json
import os
import pty
import re
import select
import signal
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
BWRAP = shutil.which("bwrap")
BASH = shutil.which("bash")
SANDBOX = [
    BWRAP, "--unshare-user", "--unshare-net", "--uid", "0", "--gid", "0",
    "--ro-bind", "/", "/", "--tmpfs", "/run", "--tmpfs", "/opt", "--tmpfs", "/etc",
    "--tmpfs", "/usr/local",
    "--dev", "/dev",
]
PANEL_TOKEN_PROMPT = "New Remnawave API token (hidden; Enter to cancel):"
CADDY_KEY_PROMPT = "New Caddy Auth Portal API key (hidden; Enter to cancel):"

# Fake systemd; the remote bootstrap tests route Git to a local repository.
# Filesystem tools, flock and Bash run in disposable mount and user namespaces.
SYSTEMD_FIXTURE = r'''#!/bin/bash
set -eu
command=${0##*/}
# Log actual calls without exposing staged credentials.
if [[ $command == systemd-run && $1 == --unit=remnawave-ip-sync-first-run.service ]]; then
    printf '%s %s\n' "$command" "$1" >> "$FIXTURE/calls"
else
    printf '%s %s\n' "$command" "$*" >> "$FIXTURE/calls"
fi
case "$command $1" in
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
            [[ " $* " == *' /usr/bin/python3 /opt/rw-sharedlists/setup/sync_shared_lists.py '* ]]
            [[ -r /etc/remnawave-ip-sync/token && ! -e /etc/cron.d/remnawave-ip-sync ]]
            exit "$PANEL_REMOVE_STATUS"
        fi
        dry=0 token=0 caddy=0 exclusions=0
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
                '${CREDENTIALS_DIRECTORY}/remnawave-exclusions') exclusions=1 ;;
            esac
        done
        [[ $dry == 1 && $token == 1 && $caddy == "$EXPECT_CADDY" && $exclusions == 1 ]]
        [[ -f $FIXTURE/staged-exclusions ]]
        if [[ ${INTERRUPT_CHECK:-0} == 1 ]]; then
            kill -INT "$PPID"
            exec sleep 2
        fi
        exit "${DRY_STATUS:-0}" ;;
esac
'''


def run_terminal(argv, *, env, dialogue):
    """Feed each reply only after the real controlling TTY shows its prompt."""
    pid, master = pty.fork()
    if not pid:
        os.execvpe(argv[0], argv, env)
    output = bytearray()
    cursor = 0
    steps = iter(dialogue)
    step = next(steps, None)
    deadline = time.monotonic() + 10
    reaped = False
    try:
        while select.select([master], [], [], max(0, deadline - time.monotonic()))[0]:
            try:
                chunk = os.read(master, 4096)
            except OSError as exc:
                if exc.errno != errno.EIO:  # Linux PTYs report EIO on terminal close
                    raise
                break
            if not chunk:
                break
            output.extend(chunk)
            while step is not None:
                prompt, answer = step
                marker = prompt.encode()
                found = output.find(marker, cursor)
                if found == -1:
                    break
                cursor = found + len(marker)
                os.write(master, (answer + "\n").encode())
                step = next(steps, None)
        else:
            expected = step[0] if step else "process exit"
            raise AssertionError(f"Timed out waiting for {expected!r}:\n{output.decode()}")
        _, status = os.waitpid(pid, 0)
        reaped = True
        if step is not None:
            raise AssertionError(f"Missing prompt {step[0]!r}:\n{output.decode()}")
        return subprocess.CompletedProcess(argv, os.waitstatus_to_exitcode(status),
                                           output.decode(), "")
    finally:
        os.close(master)
        if not reaped:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


class InstallerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not BWRAP or not BASH:
            raise unittest.SkipTest("requires Bash and bubblewrap")
        probe = subprocess.run([*SANDBOX, BASH, "-c", "true"], capture_output=True)
        if probe.returncode:
            raise unittest.SkipTest("user/network namespaces are unavailable")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        (self.temp / "calls").touch()
        for name in ("systemctl", "systemd-run", "systemd-analyze", "journalctl"):
            script = self.temp / name
            script.write_text(SYSTEMD_FIXTURE)
            script.chmod(0o755)

    def install(self, *flags, caddy=False, dry_status=0, sync_status=0,
                interrupt=False, cron_active=False, previous_cron=False,
                missing_exclusions=False, menu_input=None, menu_dry_status=0,
                menu_dialogue=None, menu_token="fixture-panel-token", menu_caddy_key=None):
        env = {
            **os.environ, "EXPECT_CADDY": str(int(caddy)),
            "DRY_STATUS": str(dry_status), "SYNC_STATUS": str(sync_status),
            "INTERRUPT_CHECK": str(int(interrupt)),
            "CRON_ACTIVE": str(int(cron_active)), "PREVIOUS_CRON": str(int(previous_cron)),
            "MISSING_EXCLUSIONS": str(int(missing_exclusions)),
            "MENU_DRY_STATUS": str(menu_dry_status),
            "MENU_TTY": str(int(menu_dialogue is not None)),
            "MENU_PANEL_TOKEN": menu_token,
            "MENU_CADDY": str(int(caddy or menu_caddy_key is not None)),
            "MENU_CADDY_KEY": menu_caddy_key or "fixture-caddy-key",
            "FIXTURE": str(self.temp),
            "TZ": "UTC",
        }
        if menu_input is not None or menu_dialogue is not None:
            (self.temp / "menu-input").write_text(menu_input or "")
        argv = [*SANDBOX, "--bind", str(self.temp), str(self.temp), BASH, "-euc", r'''
                export PATH="$FIXTURE:/usr/local/bin:/usr/bin:/bin"
                config=/etc/remnawave-ip-sync
                install -d "$config" /etc/systemd/system
                mkdir -p /etc/cron.d
                printf 'unrelated job\n' > /etc/cron.d/other
                if [[ $PREVIOUS_CRON == 1 ]]; then
                    printf 'cron\n04:45\n' > "$config/schedule"
                    printf 'previous job\n' > /etc/cron.d/remnawave-ip-sync
                fi
                printf 'root:x:0:0:root:/root:/bin/bash\n' > /etc/passwd
                printf 'root:x:0:\n' > /etc/group
                printf 'REMNAWAVE_URL=https://panel.example.org\nIPSUM_LEVEL=4\n' > "$config/config.env"
                if [[ $MISSING_EXCLUSIONS == 0 ]]; then
                    printf '192.0.2.2 # previous\n' > "$config/exclusions"
                fi
                printf 'fixture-panel-token\n' > "$config/token"
                if [[ $EXPECT_CADDY == 1 ]]; then
                    printf 'fixture-caddy-key\n' > "$config/caddy-api-key"
                    touch /etc/systemd/system/remnawave-ip-sync.{service,timer}
                fi
                if [[ $INTERRUPT_CHECK == 1 ]]; then
                    mkdir -p /run/remnawave-ip-sync.ABCDEFGH/private /run/unrelated
                    printf 'stale\n' > /run/remnawave-ip-sync.ABCDEFGH/private/token
                fi
                source_dir=$FIXTURE/source
                if [[ -f $FIXTURE/menu-input ]]; then
                    mkdir -- "$source_dir"
                    cp -R -- "${1%/*}/systemd" "$source_dir/"
                    for file in install.sh configure.sh sync_shared_lists.py rw-banlist self_update.py; do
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
                    grep -qx 'LoadCredential=remnawave-exclusions:/etc/remnawave-ip-sync/exclusions' \
                        /etc/systemd/system/remnawave-ip-sync.service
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
                        printf '%s\n' "$job_result" > "$FIXTURE/first-run.status"
                    fi
                }
                run_queued_sync
                if [[ -f $FIXTURE/menu-input ]]; then
                    rm -r -- "$source_dir"
                    cd /
                    export DRY_STATUS=$MENU_DRY_STATUS MENU_SESSION=1
                    if [[ $MENU_TTY == 1 ]]; then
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
                        rw-banlist < "$FIXTURE/menu-input"
                    fi
                    run_queued_sync
                    if compgen -G '/run/rw-banlist.????????' >/dev/null; then exit 98; fi
                    if compgen -G '/run/remnawave-ip-sync.????????' >/dev/null; then exit 99; fi
                    cp -- "$config/config.env" "$FIXTURE/menu-config.env"
                    cp -- "$config/exclusions" "$FIXTURE/menu-exclusions"
                fi
                for file in /etc/cron.d/*; do
                    printf '%s %s\n' "${file##*/}" "$(stat -c '%a' "$file")" >> "$FIXTURE/cron-files"
                    cat "$file" >> "$FIXTURE/cron-files"
                done
                exit "$result"
            ''', "fixture", str(ROOT / "install.sh"), *flags]
        if menu_dialogue is not None:
            result = run_terminal(argv, env={**env, "NO_COLOR": "1"}, dialogue=menu_dialogue)
        else:
            result = subprocess.run(argv, env=env, capture_output=True, text=True,
                                    timeout=20, start_new_session=True)
        self.assertTrue((self.temp / "calls").is_file(), result.stderr)
        self.calls = (self.temp / "calls").read_text()
        secrets = ("fixture-panel-token", "fixture-caddy-key", menu_token, menu_caddy_key)
        for secret in filter(None, secrets):
            self.assertNotIn(secret, result.stdout + result.stderr + self.calls)
        return result

    def rotate_from_menu(self, choice, *replies, **settings):
        return self.install(menu_dialogue=[
            ("Выбери пункт (0–11):", "9"),
            ("Выбери пункт:", choice),
            *replies,
            ("Enter — назад.", ""),
            ("Выбери пункт (0–11):", "0"),
        ], **settings)

    def uninstall_from_menu(self, mode, *, configured=True, confirm=True,
                            panel_status=0, stop_status=0, software_updates=False):
        removed = confirm and panel_status == stop_status == 0
        result = subprocess.run(
            [*SANDBOX, "--tmpfs", "/var/lib", "--bind", str(self.temp), str(self.temp),
             BASH, "-euc", r'''
                export PATH="$FIXTURE:/usr/local/bin:/usr/bin:/bin"
                printf 'root:x:0:0:root:/root:/bin/bash\n' > /etc/passwd
                printf 'root:x:0:\n' > /etc/group
                bash "$1"
                name=remnawave-ip-sync
                app=/opt/rw-sharedlists config=/etc/$name units=/etc/systemd/system
                dropin=$units/$name.service.d
                cron=/etc/cron.d/$name
                stamp=/var/lib/systemd/timers/stamp-$name.timer
                launcher=/usr/local/bin/rw-banlist
                mkdir -p /etc/cron.d
                touch /etc/cron.d/unrelated
                if [[ $SOFTWARE_UPDATES == 1 ]]; then
                    mkdir -p "$units" "${stamp%/*}"
                    touch "$units/$name-update."{service,timer} \
                        "${stamp%.timer}-update.timer" "$FIXTURE/update-enabled"
                fi
                if [[ $CONFIGURED == 1 ]]; then
                    mkdir -p "$config" "$app/systemd" "$dropin" "${stamp%/*}" \
                        "/run/$name.ABCDEFGH/private" "/etc/cron.d/.$name-backup.ABCDEFGH"
                    touch "$config/"{config.env,schedule,exclusions} "$cron" "$stamp" \
                        "$dropin/"{10-caddy-auth,90-unrelated}.conf \
                        "$app/systemd/first-run.sh" "$units/$name."{service,timer} \
                        "$FIXTURE/active-first-run" "/etc/cron.d/.$name.ABCDEFGH" \
                        "/etc/cron.d/.$name-backup.ABCDEFGH/job"
                    printf 'fixture-panel-token\n' > "$config/token"
                    printf 'fixture-caddy-key\n' > "$config/caddy-api-key"
                fi
                printf '%s\n' "$DELETE_CHOICE" "$MODE" "$ANSWER" '' 0 | rw-banlist
                test -e /etc/cron.d/unrelated
                if [[ $CONFIGURED == 1 ]]; then test -e "$dropin/90-unrelated.conf"; fi
                if [[ $REMOVED == 1 ]]; then
                    for path in "$app" "$config" "$units/$name."{service,timer} \
                            "$dropin/10-caddy-auth.conf" "$cron" "$stamp" "$launcher" \
                            "$units/$name-update."{service,timer} "${stamp%.timer}-update.timer" \
                            "/run/$name.ABCDEFGH" "/etc/cron.d/.$name.ABCDEFGH" \
                            "/etc/cron.d/.$name-backup.ABCDEFGH"; do
                        if [[ -e $path || -L $path ]]; then echo "Leftover: $path"; exit 1; fi
                    done
                else
                    test -x "$launcher"
                    test -f "$app/setup/sync_shared_lists.py"
                    test -f "$units/$name.service"
                    grep -qx fixture-panel-token "$config/token"
                    grep -qx fixture-caddy-key "$config/caddy-api-key"
                    if [[ $ANSWER == '' || $STOP_STATUS != 0 ]]; then
                        test -f "$cron"
                    else
                        test ! -e "$cron"
                    fi
                fi
            ''', "fixture", str(ROOT / "install.sh")],
            env={
                **os.environ, "FIXTURE": str(self.temp), "MODE": str(mode),
                "CONFIGURED": str(int(configured)), "ANSWER": "д" if confirm else "",
                "DELETE_CHOICE": "10" if configured else "2", "REMOVED": str(int(removed)),
                "PANEL_REMOVE_STATUS": str(panel_status), "STOP_STATUS": str(stop_status),
                "SOFTWARE_UPDATES": str(int(software_updates)),
            },
            capture_output=True, text=True, timeout=10, start_new_session=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.calls = (self.temp / "calls").read_text()
        for secret in ("fixture-panel-token", "fixture-caddy-key"):
            self.assertNotIn(secret, result.stdout + result.stderr + self.calls)
        return result

    def test_uninstall_local_removes_files_and_schedulers_without_contacting_panel(self):
        result = self.uninstall_from_menu(1)
        self.assertIn("Скрипт и его локальные данные удалены.", result.stdout)
        self.assertNotIn("systemd-run", self.calls)
        self.assertIn("systemctl daemon-reload", self.calls)
        self.assertLess(
            self.calls.index("systemctl stop remnawave-ip-sync-first-run.service"),
            self.calls.index("systemctl disable --now remnawave-ip-sync.timer"),
        )

    def test_uninstall_is_available_before_initial_setup(self):
        result = self.uninstall_from_menu(1, configured=False)
        self.assertIn("Скрипт и его локальные данные удалены.", result.stdout)
        self.assertEqual(self.calls, "")

    def test_uninstall_stops_and_removes_software_update_even_before_initial_setup(self):
        self.uninstall_from_menu(1, configured=False, software_updates=True)
        self.assertIn("systemctl disable --now remnawave-ip-sync-update.timer", self.calls)
        self.assertIn("systemctl stop remnawave-ip-sync-update.service", self.calls)
        self.assertIn("systemctl daemon-reload", self.calls)
        self.assertNotIn("systemctl stop remnawave-ip-sync.service", self.calls)

    def test_uninstall_requires_confirmation(self):
        result = self.uninstall_from_menu(2, confirm=False)
        self.assertIn("Удаление отменено.", result.stdout)
        self.assertEqual(self.calls, "")

    def test_uninstall_deletes_panel_lists_after_stopping_sync_before_removing_files(self):
        result = self.uninstall_from_menu(2)
        self.assertIn("больше не числятся в панели.", result.stdout)
        order = (
            "systemctl stop remnawave-ip-sync.service", "systemd-run --wait",
            "systemctl daemon-reload",
        )
        self.assertEqual([self.calls.index(x) for x in order],
                         sorted(self.calls.index(x) for x in order))

    def test_uninstall_keeps_files_and_credentials_if_panel_removal_fails(self):
        result = self.uninstall_from_menu(2, panel_status=1)
        self.assertIn("Локальные файлы и токены сохранены", result.stderr)
        self.assertIn("--delete-panel-lists", self.calls)
        self.assertNotIn("systemctl daemon-reload", self.calls)

    def test_uninstall_does_not_contact_panel_if_first_run_cannot_be_stopped(self):
        result = self.uninstall_from_menu(2, stop_status=1)
        self.assertIn("Не удалось завершить удаление.", result.stderr)
        self.assertNotIn("systemd-run", self.calls)

    def test_bootstrap_only_installs_menu_files_without_contacting_systemd(self):
        result = subprocess.run(
            [*SANDBOX, "--bind", str(self.temp), str(self.temp), BASH, "-euc", r'''
                export PATH="$FIXTURE:/usr/local/bin:/usr/bin:/bin"
                printf 'root:x:0:0:root:/root:/bin/bash\n' > /etc/passwd
                printf 'root:x:0:\n' > /etc/group
                bash "$1"
                bash "$1"
                cd /
                printf '0\n' | rw-banlist
                test ! -e /opt/rw-sharedlists/sync_shared_lists.py
                test ! -e /etc/remnawave-ip-sync
                test ! -e /etc/systemd/system/remnawave-ip-sync.service
                test ! -e /etc/systemd/system/remnawave-ip-sync.timer
                test ! -e /etc/cron.d/remnawave-ip-sync
                test ! -e /etc/systemd/system/remnawave-ip-sync-update.service
                test ! -e /etc/systemd/system/remnawave-ip-sync-update.timer
            ''', "fixture", str(ROOT / "install.sh")],
            env={**os.environ, "FIXTURE": str(self.temp)}, capture_output=True, text=True,
            timeout=10, start_new_session=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Синхронизация ещё не настроена", result.stdout)
        self.assertEqual((self.temp / "calls").read_text(), "")

    def test_bootstrap_leaves_existing_settings_units_and_live_script_untouched(self):
        result = subprocess.run(
            [*SANDBOX, "--bind", str(self.temp), str(self.temp), BASH, "-euc", r'''
                export PATH="$FIXTURE:/usr/local/bin:/usr/bin:/bin"
                printf 'root:x:0:0:root:/root:/bin/bash\n' > /etc/passwd
                printf 'root:x:0:\n' > /etc/group
                app=/opt/rw-sharedlists
                config=/etc/remnawave-ip-sync
                units=/etc/systemd/system
                mkdir -p "$app/systemd" "$config" "$units" /etc/cron.d /usr/local/bin
                ln -s "$app/rw-banlist" /usr/local/bin/rw-banlist
                files=("$app/sync_shared_lists.py" "$app/systemd/first-run.sh"
                       "$config/"{config.env,token,schedule,exclusions}
                       "$units/remnawave-ip-sync."{service,timer} /etc/cron.d/remnawave-ip-sync)
                for file in "${files[@]}"; do printf 'unchanged %s\n' "$file" > "$file"; done
                sha256sum "${files[@]}" > /run/before
                bash "$1"
                sha256sum --check /run/before
                test -x /usr/local/bin/rw-banlist
            ''', "fixture", str(ROOT / "install.sh")],
            env={**os.environ, "FIXTURE": str(self.temp)}, capture_output=True, text=True,
            timeout=10, start_new_session=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.temp / "calls").read_text(), "")

    def install_from_github(self, *, incomplete=False, symlink=False, interactive=False, tagged=False):
        git = shutil.which("git")
        if not git:
            self.skipTest("Git is required for bootstrap")
        upstream = self.temp / "upstream"
        if upstream.exists():
            shutil.rmtree(upstream)
        shutil.copytree(ROOT / "systemd", upstream / "systemd")
        for name in ("install.sh", "rw-banlist", "configure.sh", "sync_shared_lists.py", "self_update.py"):
            shutil.copyfile(ROOT / name, upstream / name)
        git_env = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Fixture",
                   "GIT_COMMITTER_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "test@example.org",
                   "GIT_COMMITTER_EMAIL": "test@example.org"}

        def git_source(*args):
            return subprocess.check_output([git, "-C", str(upstream), *args], env=git_env)

        git_source("init", "-q", "--initial-branch=main")
        git_source("add", ".")
        git_source("commit", "-qm", "Initial project")
        if tagged:
            git_source("tag", "v1.2.0")
            with (upstream / "sync_shared_lists.py").open("a") as script:
                script.write("\n# From the stable tag\n")
            git_source("add", ".")
            git_source("commit", "-qm", "Stable version")
            git_source("tag", "-am", "Stable version", "v1.10.0")
            with (upstream / "sync_shared_lists.py").open("a") as script:
                script.write("\n# Untagged work\n")
            git_source("add", ".")
            git_source("commit", "-qm", "Work in progress")
            git_source("tag", "v2.0.0-rc.1")
        if incomplete or symlink:
            (upstream / ("rw-banlist" if symlink else "configure.sh")).unlink()
            if symlink:
                (upstream / "rw-banlist").symlink_to("/etc/passwd")
            git_source("add", "-A")
            git_source("commit", "-qm", "Bad payload")
            git_source("tag", "v1.0.0")

        curl = self.temp / "curl"
        curl.write_text(r'''#!/bin/bash
set -eu
[[ ${*: -1} == https://raw.githubusercontent.com/M1khail909/rw-sharedlists/main/install.sh ]]
cat -- "$INSTALL_SCRIPT"
''')
        curl.chmod(0o755)
        git_wrapper = self.temp / "git"
        git_wrapper.write_text(r'''#!/bin/bash
set -eu
args=()
for arg; do
    if [[ $arg == https://github.com/M1khail909/rw-sharedlists.git ]]; then
        arg="file://${0%/*}/upstream"
    fi
    args+=("$arg")
done
exec /usr/bin/git "${args[@]}"
''')
        git_wrapper.chmod(0o755)
        argv = [*SANDBOX, "--bind", str(self.temp), str(self.temp), BASH, "-euc", r'''
            export PATH="$FIXTURE:/usr/local/bin:/usr/bin:/bin"
            export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
            printf 'root:x:0:0:root:/root:/bin/bash\n' > /etc/passwd
            printf 'root:x:0:\n' > /etc/group
            cd /
            result=0
            bash <(curl -fsSL https://raw.githubusercontent.com/M1khail909/rw-sharedlists/main/install.sh) ||
                result=$?
            if compgen -G '/opt/rw-sharedlists/.clone.*' >/dev/null; then exit 99; fi
            test ! -s "$FIXTURE/calls"
            if (( result == 0 )); then
                test -x /usr/local/bin/rw-banlist
                test "$(readlink -- /usr/local/bin/rw-banlist)" = /opt/rw-sharedlists/rw-banlist
                setup=/opt/rw-sharedlists/setup
                repo=/opt/rw-sharedlists/repo.git
                test "$(git --git-dir "$repo" rev-parse --is-bare-repository)" = true
                expected=$(git --git-dir "$FIXTURE/upstream/.git" rev-parse "$EXPECTED_REF")
                test "$(git --git-dir "$repo" rev-parse refs/rw-banlist/installed)" = "$expected"
                for file in configure.sh sync_shared_lists.py self_update.py \
                    systemd/first-run.sh systemd/sync-history.py \
                    systemd/remnawave-ip-sync.{service,timer} \
                    systemd/remnawave-ip-sync-update.{service,timer}; do
                    git --git-dir "$repo" show "$expected:$file" | cmp - "$setup/$file"
                done
                test ! -e /etc/remnawave-ip-sync
            else
                test ! -e /usr/local/bin/rw-banlist
                test ! -e /opt/rw-sharedlists/repo.git
            fi
            exit "$result"
        ''']
        env = {**os.environ, "FIXTURE": str(self.temp), "INSTALL_SCRIPT": str(ROOT / "install.sh"),
               "EXPECTED_REF": "v1.10.0^{commit}" if tagged else "refs/heads/main"}
        if interactive:
            return run_terminal(argv, env=env, dialogue=[("Выбери пункт (0–3):", "0")])
        return subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=10)

    def test_remote_bootstrap_installs_full_payload_and_opens_menu_on_a_terminal(self):
        result = self.install_from_github(interactive=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Первоначальная настройка", result.stdout)

    def test_remote_bootstrap_without_terminal_installs_and_exits(self):
        result = self.install_from_github()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("Первоначальная настройка", result.stdout)

    def test_remote_bootstrap_prefers_highest_stable_tag_to_main_and_prereleases(self):
        result = self.install_from_github(tagged=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("v1.10.0", result.stdout)

    def test_remote_bootstrap_refuses_missing_or_linked_files_before_installing(self):
        for problem in ("incomplete", "symlink"):
            with self.subTest(problem=problem):
                result = self.install_from_github(**{problem: True})
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("Ошибка обновления", result.stderr)

    def software_updates_from_menu(self, replies, *, configured=False):
        (self.temp / "menu-input").write_text("\n".join(replies) + "\n")
        result = subprocess.run(
            [*SANDBOX, "--bind", str(self.temp), str(self.temp), BASH, "-euc", r'''
                export PATH="$FIXTURE:/usr/local/bin:/usr/bin:/bin"
                printf 'root:x:0:0:root:/root:/bin/bash\n' > /etc/passwd
                printf 'root:x:0:\n' > /etc/group
                if [[ $CONFIGURED == 1 ]]; then
                    config=/etc/remnawave-ip-sync
                    mkdir -p "$config"
                    printf 'unchanged\n' > "$config/config.env"
                fi
                bash "$1"
                test ! -s "$FIXTURE/calls"
                mkdir /opt/rw-sharedlists/repo.git
                touch /opt/rw-sharedlists/repo.git/HEAD
                # Keep the real menu and timer setup but don't access GitHub on action 1.
                printf 'import sys\nprint("v1.0.0" if sys.argv[1:] else "Fixture: проверка запущена")\n' \
                    > /opt/rw-sharedlists/setup/self_update.py
                rw-banlist < "$FIXTURE/menu-input"
                test ! -e /etc/systemd/system/remnawave-ip-sync.timer
                test ! -e /etc/cron.d/remnawave-ip-sync
                if [[ $CONFIGURED == 1 ]]; then grep -qx unchanged "$config/config.env"; fi
            ''', "fixture", str(ROOT / "install.sh")],
            env={**os.environ, "FIXTURE": str(self.temp), "CONFIGURED": str(int(configured))},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.calls = (self.temp / "calls").read_text()
        return result.stdout

    def test_daily_software_update_is_opt_in_and_can_be_disabled(self):
        output = self.software_updates_from_menu(["3", "2", "д", "", "3", "", "0", "0"])
        self.assertIn("Автообновление программы включено.", output)
        self.assertIn("Автообновление программы: включено (ежедневно)", output)
        self.assertIn("Автообновление программы выключено.", output)
        order = ("systemd-analyze verify", "systemctl daemon-reload",
                 "systemctl enable --now remnawave-ip-sync-update.timer",
                 "systemctl disable --now remnawave-ip-sync-update.timer",
                 "systemctl stop remnawave-ip-sync-update.service")
        positions = [self.calls.index(call) for call in order]
        self.assertEqual(positions, sorted(positions))
        self.assertFalse((self.temp / "update-enabled").exists())

    def test_declining_auto_updates_does_not_prevent_a_manual_update(self):
        output = self.software_updates_from_menu(
            ["11", "2", "", "", "1", "", "0", "0"], configured=True,
        )
        self.assertIn("Автообновление не включено.", output)
        self.assertIn("Fixture: проверка запущена", output)
        self.assertEqual(self.calls, "")

    def fresh_setup(self, *, cron=False, caddy=False, dry_status=0):
        dialogue = [
            ("Выбери пункт (0–3):", "1"),
            ("Выбери расписание [1]:", "2" if cron else ""),
        ]
        if cron:
            dialogue.append(("Время сервера (HH:MM) [03:30]:", "06:15"))
        dialogue.extend([
            ("Уровень IPsum (1–8) [3]:", "5" if cron else ""),
            ("требует X-Api-Key? [д/N]:", "д" if caddy else ""),
            ("пустая строка — дальше):", "192.0.2.17 # panel"),
            ("пустая строка — дальше):", "2001:db8::/64 # nodes"),
            ("пустая строка — дальше):", ""),
            ("Panel HTTPS URL (without /api or the secret login path):", "https://panel.example.org"),
            ("Remnawave API token (hidden):", "fixture-panel-token"),
        ])
        if caddy:
            dialogue.append(("Caddy Auth Portal API key (hidden):", "fixture-caddy-key"))
        dialogue.extend([
            ("Enter — назад.", ""),
            ("Выбери пункт (0–3):" if dry_status else "Выбери пункт (0–11):", "0"),
        ])
        env = {
            **os.environ, "FIXTURE": str(self.temp), "NO_COLOR": "1",
            "EXPECT_CADDY": str(int(caddy)), "CRON_ACTIVE": str(int(cron)),
            "DRY_STATUS": str(dry_status),
        }
        argv = [*SANDBOX, "--bind", str(self.temp), str(self.temp), BASH, "-euc", r'''
            export PATH="$FIXTURE:/usr/local/bin:/usr/bin:/bin"
            mkdir -p /etc/systemd/system /etc/cron.d
            printf 'root:x:0:0:root:/root:/bin/bash\n' > /etc/passwd
            printf 'root:x:0:\n' > /etc/group
            bash "$1"
            test ! -s "$FIXTURE/calls"
            cd /
            rw-banlist
            printf 'menu-exited\n' >> "$FIXTURE/calls"
            config=/etc/remnawave-ip-sync
            if [[ $DRY_STATUS == 0 ]]; then
                cp -- "$config/config.env" "$config/schedule" "$config/exclusions" "$FIXTURE/"
                test "$(stat -c '%a' "$config")" = 700
                test "$(stat -c '%a %u %g' "$config/token")" = '600 0 0'
                cmp -- "$config/token" "$FIXTURE/staged-token"
                test -f /etc/systemd/system/remnawave-ip-sync.service
                test -f /etc/systemd/system/remnawave-ip-sync.timer
                if [[ $EXPECT_CADDY == 1 ]]; then
                    test "$(stat -c '%a %u %g' "$config/caddy-api-key")" = '600 0 0'
                    cmp -- "$config/caddy-api-key" "$FIXTURE/staged-caddy-key"
                fi
                mapfile -d '' -t job < "$FIXTURE/queued"
                "${job[@]}"
                if [[ -f /etc/cron.d/remnawave-ip-sync ]]; then
                    cp -- /etc/cron.d/remnawave-ip-sync "$FIXTURE/cron"
                fi
            else
                test ! -e "$FIXTURE/queued"
                test ! -e "$config"
                test ! -e /etc/systemd/system/remnawave-ip-sync.service
                test ! -e /etc/systemd/system/remnawave-ip-sync.timer
                test ! -e /opt/rw-sharedlists/sync_shared_lists.py
            fi
            if compgen -G '/run/rw-banlist.????????' >/dev/null ||
               compgen -G '/run/remnawave-ip-sync.????????' >/dev/null; then exit 99; fi
        ''', "fixture", str(ROOT / "install.sh")]
        result = run_terminal(argv, env=env, dialogue=dialogue)
        self.calls = (self.temp / "calls").read_text()
        for secret in ("fixture-panel-token", "fixture-caddy-key"):
            self.assertNotIn(secret, result.stdout + self.calls)
        return result

    def test_fresh_menu_checks_credentials_and_activates_selected_cron_after_sync(self):
        result = self.fresh_setup(cron=True, caddy=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Управление автообновлением списков IP", result.stdout)
        self.assertEqual((self.temp / "config.env").read_text(),
                         "REMNAWAVE_URL=https://panel.example.org\nIPSUM_LEVEL=5\n")
        self.assertEqual((self.temp / "exclusions").read_text(),
                         "192.0.2.17 # panel\n2001:db8::/64 # nodes\n")
        self.assertEqual((self.temp / "exclusions").read_text(),
                         (self.temp / "staged-exclusions").read_text())
        self.assertEqual((self.temp / "schedule").read_text(), "cron\n06:15\n")
        self.assertIn("15 6 * * * root systemctl start remnawave-ip-sync.service",
                      (self.temp / "cron").read_text())
        stages = ["systemd-run --wait", "daemon-reload",
                  "systemd-run --unit=remnawave-ip-sync-first-run.service", "menu-exited",
                  "systemctl start remnawave-ip-sync.service"]
        offsets = [self.calls.index(stage) for stage in stages]
        self.assertEqual(offsets, sorted(offsets))
        self.assertNotIn("enable --now", self.calls)

    def test_fresh_menu_defaults_to_ipsum_three_and_daily_timer(self):
        result = self.fresh_setup()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("IPSUM_LEVEL=3\n", (self.temp / "config.env").read_text())
        self.assertEqual((self.temp / "schedule").read_text(), "systemd\n03:30\n")
        self.assertIn("systemctl enable --now remnawave-ip-sync.timer", self.calls)
        self.assertNotIn("LoadCredential=remnawave-caddy-api-key", self.calls)

    def test_fresh_menu_returns_to_setup_without_publishing_after_failed_preflight(self):
        result = self.fresh_setup(dry_status=1)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Проверка не пройдена", result.stdout)
        self.assertIn("IPSUM_LEVEL=3\n", (self.temp / "staged-config.env").read_text())
        self.assertNotIn("daemon-reload", self.calls)
        self.assertNotIn("systemctl start", self.calls)

    def test_success_activates_timer_only_after_preflight_and_first_sync(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Первый запуск передан systemd", result.stdout)
        stages = ["systemd-run --wait", "systemd-analyze verify", "daemon-reload",
                  "systemd-run --unit=remnawave-ip-sync-first-run.service", "installer-exited 0",
                  "systemctl start remnawave-ip-sync.service", "systemctl enable --now remnawave-ip-sync.timer"]
        offsets = [self.calls.index(stage) for stage in stages]
        self.assertEqual(offsets, sorted(offsets))
        self.assertNotIn("remnawave-caddy-api-key", self.calls)

    def test_installed_menu_changes_ipsum_level_without_source_checkout(self):
        result = self.install(menu_input="2\n6\n\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("RW BANLIST", result.stdout)
        self.assertIn("Уровень IPsum", result.stdout)
        self.assertIn("IPSUM_LEVEL=6\n", (self.temp / "menu-config.env").read_text())
        self.assertIn("IPSUM_LEVEL=6\n", (self.temp / "staged-config.env").read_text())

    def test_installed_menu_rotates_panel_token_with_hidden_input(self):
        secret = "fixture-replacement-panel"
        result = self.rotate_from_menu(
            "1", (PANEL_TOKEN_PROMPT, secret),
            menu_token=secret,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((self.temp / "staged-token").read_text(), secret + "\n")
        self.assertEqual((self.temp / "menu-token").read_text(), secret + "\n")
        self.assertEqual(self.calls.count("systemd-run --wait"), 2)

    def test_installed_menu_rotates_caddy_key_without_changing_panel_token(self):
        secret = "fixture-replacement-caddy"
        result = self.rotate_from_menu(
            "2", (CADDY_KEY_PROMPT, secret),
            caddy=True, menu_caddy_key=secret,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((self.temp / "staged-caddy-key").read_text(), secret + "\n")
        self.assertEqual((self.temp / "menu-caddy-key").read_text(), secret + "\n")
        self.assertEqual((self.temp / "menu-token").read_text(), "fixture-panel-token\n")
        self.assertEqual(self.calls.count("systemd-run --wait"), 2)

    def test_installed_menu_adds_optional_caddy_key(self):
        secret = "fixture-new-caddy"
        result = self.rotate_from_menu("2", (CADDY_KEY_PROMPT, secret), menu_caddy_key=secret)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((self.temp / "menu-caddy-key").read_text(), secret + "\n")
        self.assertEqual(self.calls.count("LoadCredential=remnawave-caddy-api-key"), 1)

    def test_installed_menu_can_check_and_save_both_new_credentials_together(self):
        token, caddy_key = "fixture-new-panel", "fixture-new-caddy"
        result = self.rotate_from_menu(
            "3", (PANEL_TOKEN_PROMPT, token), (CADDY_KEY_PROMPT, caddy_key),
            caddy=True, menu_token=token, menu_caddy_key=caddy_key,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        for path, secret in (("token", token), ("caddy-key", caddy_key)):
            self.assertEqual((self.temp / f"staged-{path}").read_text(), secret + "\n")
            self.assertEqual((self.temp / f"menu-{path}").read_text(), secret + "\n")
        self.assertEqual(self.calls.count("systemd-run --wait"), 2)

    def test_installed_menu_keeps_old_credentials_if_the_new_pair_fails_preflight(self):
        token, caddy_key = "fixture-new-panel", "fixture-new-caddy"
        result = self.rotate_from_menu(
            "3", (PANEL_TOKEN_PROMPT, token), (CADDY_KEY_PROMPT, caddy_key),
            caddy=True, menu_token=token, menu_caddy_key=caddy_key, menu_dry_status=1,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Проверка не пройдена", result.stdout)
        self.assertEqual((self.temp / "staged-token").read_text(), token + "\n")
        self.assertEqual((self.temp / "staged-caddy-key").read_text(), caddy_key + "\n")
        self.assertEqual((self.temp / "menu-token").read_text(), "fixture-panel-token\n")
        self.assertEqual((self.temp / "menu-caddy-key").read_text(), "fixture-caddy-key\n")
        after_install = self.calls.split("installer-exited 0\n", 1)[1]
        self.assertNotIn("systemctl stop remnawave-ip-sync.timer", after_install)
        self.assertEqual(self.calls.count("systemctl start remnawave-ip-sync.service"), 1)

    def test_installed_menu_can_cancel_after_entering_one_of_two_credentials(self):
        token = "fixture-new-panel"
        result = self.rotate_from_menu(
            "3", (PANEL_TOKEN_PROMPT, token), (CADDY_KEY_PROMPT, ""),
            caddy=True, menu_token=token,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Credential change cancelled", result.stdout)
        self.assertEqual((self.temp / "menu-token").read_text(), "fixture-panel-token\n")
        self.assertEqual((self.temp / "menu-caddy-key").read_text(), "fixture-caddy-key\n")
        self.assertEqual(self.calls.count("systemd-run --wait"), 1)

    def test_installed_menu_switches_to_cron_at_the_selected_time(self):
        result = self.install(cron_active=True, menu_input="1\n2\n06:15\n\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("15 6 * * * root systemctl start remnawave-ip-sync.service",
                      (self.temp / "cron-files").read_text())
        self.assertEqual(self.calls.count("systemctl enable --now remnawave-ip-sync.timer"), 1)
        self.assertIn("systemctl disable remnawave-ip-sync.timer", self.calls)

    def test_installed_menu_can_retry_first_sync_with_the_saved_schedule(self):
        result = self.install(cron_active=True, previous_cron=True, menu_input="1\n3\n\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.count("systemctl start remnawave-ip-sync.service"), 2)
        self.assertIn("45 4 * * * root systemctl start remnawave-ip-sync.service",
                      (self.temp / "cron-files").read_text())
        self.assertNotIn("enable --now remnawave-ip-sync.timer", self.calls)

    def test_installed_menu_lists_edits_and_saves_exclusions_together(self):
        result = self.install(menu_input="3\n1\n\n2\n2001:db8::7 # panel\n3\n1\n6\n\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("192.0.2.2 # previous", result.stdout)
        self.assertIn("Есть несохранённые изменения", result.stdout)
        self.assertIn("Запись добавлена в черновик", result.stdout)
        self.assertIn("Строка удалена из черновика", result.stdout)
        self.assertEqual((self.temp / "menu-exclusions").read_text(), "2001:db8::7 # panel\n")
        self.assertEqual((self.temp / "staged-exclusions").read_text(), "2001:db8::7 # panel\n")
        self.assertEqual(self.calls.count("systemd-run --wait"), 2)

    def test_installed_menu_keeps_the_draft_after_failed_preflight(self):
        result = self.install(menu_input="3\n2\n2001:db8::7\n6\n\n1\n\n0\n0\n",
                              menu_dry_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Проверка не пройдена", result.stderr)
        self.assertIn("2001:db8::7", result.stdout)
        self.assertEqual((self.temp / "menu-exclusions").read_text(), "192.0.2.2 # previous\n")
        self.assertEqual(self.calls.count("systemctl start remnawave-ip-sync.service"), 1)

    def test_installed_menu_can_discard_exclusions_without_applying(self):
        result = self.install(menu_input="3\n5\nд\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Есть несохранённые изменения", result.stdout)
        self.assertEqual((self.temp / "menu-exclusions").read_text(), "192.0.2.2 # previous\n")
        self.assertEqual(self.calls.count("systemd-run --wait"), 1)

    def test_installed_menu_shows_config_and_controls_the_existing_service(self):
        (self.temp / "manual-sync.log").write_text(
            "INFO IPsum (уровень 4): скачано 50%\n"
            "INFO RWP-CHANGES rwp-ipsum 2 1 0 3\n"
            "INFO RWP-CHANGES rwp-gist-blacklist 0 0 0 0\n"
            "INFO RWP-CHANGES rwp-spamhaus-drop 0 0 5 1\n"
        )
        result = self.install(menu_input="4\n\n5\n\n6\n\n7\n\n8\n2\n\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("IPsum level: 4", result.stdout)
        self.assertIn("Проверка пройдена. Настройки и списки не изменились.", result.stdout)
        messages = [
            "Запускаю проверку без изменений",
            "Запускаю синхронизацию списков",
            "IPsum (уровень 4): скачано 50%",
            "Синхронизация завершена: запросы поставлены в очередь",
            "Что изменилось в списках на панели",
            "rwp-ipsum: IP +2 / −1; подсети +0 / −3",
            "rwp-gist-blacklist: IP +0 / −0; подсети +0 / −0",
            "rwp-spamhaus-drop: IP +0 / −0; подсети +5 / −1",
            "Подробные логи (последние 60 записей)",
        ]
        offsets = [result.stdout.index(message) for message in messages]
        self.assertEqual(offsets, sorted(offsets))
        self.assertEqual(result.stdout.count("IPsum (уровень 4): скачано 50%"), 1)
        self.assertIn("Панель поставила синхронизацию в очередь (HTTP 202)", result.stdout)
        self.assertIn("Ошибка: IPsum: не удалось скачать список (HTTP 503)", result.stdout)
        self.assertNotIn("INFO Панель", result.stdout)
        self.assertNotIn("RWP-CHANGES", result.stdout)
        self.assertNotIn("IP +98", result.stdout)
        self.assertEqual(self.calls.count("systemctl start remnawave-ip-sync.service"), 2)
        self.assertIn("systemctl show -p ActiveState -p Result remnawave-ip-sync.service", self.calls)
        self.assertIn("journalctl --no-pager --output=short-iso -n 60 -u remnawave-ip-sync-first-run.service "
                      "-u remnawave-ip-sync.service", self.calls)

    def test_installed_menu_does_not_reuse_old_changelog_after_failed_sync(self):
        result = self.install(menu_input="6\n\n0\n", sync_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Синхронизация завершилась с ошибкой", result.stderr)
        self.assertIn("Нет подтверждённых данных об изменениях за этот запуск.", result.stdout)
        self.assertNotIn("запросы поставлены в очередь", result.stdout)
        self.assertNotIn("rwp-ipsum: IP", result.stdout)

    def test_sync_history_shows_latest_results_with_duration_and_cause(self):
        starting = "7d4958e842da4a758f6c1cdc7b36dcc5"
        started = "39f53479d3a045ac8e11786248231fbf"
        failed = "be02cf6855d2428ba40df7e9d022f03d"
        failure_result = "d9b373ed55a64feb8242e02dbe79a49c"
        service = "remnawave-ip-sync.service"

        def record(boot, wall, monotonic, **fields):
            return {"_BOOT_ID": boot, "__REALTIME_TIMESTAMP": str(1704067200000000 + wall * 1000000),
                    "__MONOTONIC_TIMESTAMP": str(monotonic * 1000000), **fields}

        def job(identifier, boot, wall, monotonic, number, invocation, **fields):
            return record(boot, wall, monotonic, MESSAGE_ID=identifier, JOB_ID=str(number),
                          INVOCATION_ID=invocation, **fields)

        entries = [
            job(starting, "new", 190, 91, 10, "still-in-progress"),
            job(started, "new", 163, 64, 9, "success", JOB_RESULT="done"),
            job(starting, "new", 101, 2, 9, "success"),
            record("old", 80, 80, _SYSTEMD_UNIT=service, _SYSTEMD_INVOCATION_ID="app-failure",
                   MESSAGE="ERROR Списки на ноды не отправлены"),
            record("old", 79, 79, _SYSTEMD_UNIT=service, _SYSTEMD_INVOCATION_ID="app-failure",
                   MESSAGE="ERROR IPsum: не удалось скачать список (HTTP 503)"),
            job(failed, "old", 78, 78, 9, "app-failure", JOB_RESULT="failed"),
            job(starting, "old", 70, 70, 9, "app-failure"),
            job(failed, "old", 69, 69, 8, "systemd-failure", JOB_RESULT="failed"),
            record("old", 68, 68, MESSAGE_ID=failure_result, INVOCATION_ID="systemd-failure",
                   UNIT_RESULT="timeout"),
            record("old", 67, 67, _SYSTEMD_UNIT=service, _SYSTEMD_INVOCATION_ID="unrelated",
                   MESSAGE="ERROR Другая ошибка"),
        ]
        (self.temp / "history.jsonl").write_text("".join(json.dumps(row) + "\n" for row in entries))

        result = self.install(menu_input="8\n1\n\n0\n0\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1. Последние синхронизации", result.stdout)
        self.assertIn("2. Подробные логи", result.stdout)
        rows = [line for line in result.stdout.splitlines() if line.startswith("2024-")]
        self.assertEqual(rows, [
            "2024-01-01 00:01:41 | 1 мин 02 с | Успешно",
            "2024-01-01 00:01:10 | 8 с | Ошибка: IPsum: не удалось скачать список (HTTP 503)",
            "2024-01-01 00:01:09 (завершение) | длительность неизвестна | Ошибка: превышено время ожидания",
        ])
        self.assertNotIn("journalctl --no-pager --output=short-iso", self.calls)

    def test_sync_history_explains_empty_journal(self):
        result = self.install(menu_input="8\n1\n\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("В журнале пока нет завершённых синхронизаций.", result.stdout)

    def test_cron_uses_the_same_service_after_first_sync_with_custom_time(self):
        result = self.install("--scheduler", "cron", "--cron-time", "08:05",
                              cron_active=True, caddy=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        cron = (self.temp / "cron-files").read_text()
        self.assertIn("remnawave-ip-sync 644\n", cron)
        self.assertIn("5 8 * * * root systemctl start remnawave-ip-sync.service\n", cron)
        stages = ["systemd-run --wait", "systemctl stop remnawave-ip-sync.timer",
                  "systemctl disable remnawave-ip-sync.timer", "installer-exited 0",
                  "systemctl start remnawave-ip-sync.service"]
        offsets = [self.calls.index(stage) for stage in stages]
        self.assertEqual(offsets, sorted(offsets))
        self.assertNotIn("enable --now remnawave-ip-sync.timer", self.calls)

    def test_cron_is_not_activated_if_first_sync_fails(self):
        result = self.install("--scheduler", "cron", cron_active=True, sync_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.temp / "first-run.status").read_text().strip(), "1")
        self.assertNotIn("remnawave-ip-sync", (self.temp / "cron-files").read_text())

    def test_switch_to_timer_removes_only_our_cron_job(self):
        result = self.install("--scheduler", "systemd", previous_cron=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        cron = (self.temp / "cron-files").read_text()
        self.assertIn("unrelated job", cron)
        self.assertNotIn("remnawave-ip-sync", cron)
        self.assertIn("enable --now remnawave-ip-sync.timer", self.calls)

    def test_reinstall_keeps_cron_and_its_time(self):
        result = self.install(previous_cron=True, cron_active=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("45 4 * * * root systemctl start",
                      (self.temp / "cron-files").read_text())
        self.assertNotIn("enable --now remnawave-ip-sync.timer", self.calls)

    def test_cron_time_can_change_without_reselecting_cron(self):
        result = self.install("--cron-time", "00:09", previous_cron=True, cron_active=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("9 0 * * * root systemctl start", (self.temp / "cron-files").read_text())

    def test_failed_preflight_does_not_remove_previous_cron_job(self):
        result = self.install("--scheduler", "systemd", previous_cron=True, dry_status=1)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("previous job", (self.temp / "cron-files").read_text())
        self.assertNotIn("installer-exited 0", self.calls)

    def test_inactive_cron_leaves_previous_install_untouched(self):
        result = self.install("--scheduler", "cron", previous_cron=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("cron daemon", result.stderr)
        self.assertIn("previous job", (self.temp / "cron-files").read_text())
        self.assertNotIn("systemd-run", self.calls)

    def test_show_config_displays_exclusions_without_contacting_systemd(self):
        result = self.install("--show-config", previous_cron=True, caddy=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("04:45", result.stdout)
        self.assertIn("IPsum level: 4", result.stdout)
        self.assertIn("192.0.2.2 # previous", result.stdout)
        self.assertEqual(self.calls, "")

    def test_replacing_exclusions_stages_and_saves_the_same_file(self):
        path = self.temp / "new exclusions"
        content = "198.51.100.7 # panel\n2001:db8::/64 # nodes\n"
        path.write_text(content)
        result = self.install("--exclusions-file", str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.temp / "staged-exclusions").read_text(), content)
        self.assertEqual((self.temp / "installed-exclusions").read_text(), content)

    def test_replacing_exclusions_dry_run_leaves_old_file_and_cron(self):
        result = self.install("--exclusions-file", "/dev/null", "--check-only",
                              previous_cron=True, cron_active=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.temp / "staged-exclusions").read_text(), "")
        self.assertEqual((self.temp / "current-exclusions").read_text(), "192.0.2.2 # previous\n")
        self.assertIn("previous job", (self.temp / "cron-files").read_text())

    def test_upgrade_from_legacy_config_without_an_exclusions_file(self):
        result = self.install(missing_exclusions=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.temp / "installed-exclusions").read_text(), "")
        self.assertIn("IPSUM_LEVEL=4\n", (self.temp / "current-config.env").read_text())

    def test_missing_exclusions_in_new_config_do_not_get_reset_silently(self):
        result = self.install("--scheduler", "systemd", previous_cron=True,
                              missing_exclusions=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Saved exclusions file is missing", result.stderr)
        self.assertNotIn("systemd-run", self.calls)
        self.assertIn("previous job", (self.temp / "cron-files").read_text())

    def test_changing_ipsum_level_applies_to_preflight_and_installed_config(self):
        result = self.install("--ipsum-level", "6")
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ("staged-config.env", "current-config.env"):
            self.assertEqual((self.temp / name).read_text().splitlines(),
                             ["REMNAWAVE_URL=https://panel.example.org", "IPSUM_LEVEL=6"])

    def test_checking_ipsum_level_does_not_save_it(self):
        result = self.install("--ipsum-level", "8", "--check-only")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("IPSUM_LEVEL=8\n", (self.temp / "staged-config.env").read_text())
        self.assertIn("IPSUM_LEVEL=4\n", (self.temp / "current-config.env").read_text())

    def test_invalid_ipsum_level_is_rejected_before_preflight(self):
        result = self.install("--ipsum-level", "9")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("1–8", result.stderr)
        self.assertIn("IPSUM_LEVEL=4\n", (self.temp / "current-config.env").read_text())
        self.assertNotIn("systemd-run", self.calls)

    def test_upgrade_reuses_key_and_checks_before_stopping_timer(self):
        result = self.install(caddy=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--property=LoadCredential=remnawave-caddy-api-key:", self.calls)
        self.assertLess(self.calls.index("systemd-run"), self.calls.index("systemctl stop"))
        self.assertIn("show -p ActiveState --value remnawave-ip-sync.service", self.calls)

    def test_check_only_does_not_install_or_enable(self):
        result = self.install("--caddy", "--check-only", caddy=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--dry-run", self.calls)
        self.assertNotIn("systemctl stop", self.calls)
        self.assertNotIn("daemon-reload", self.calls)
        self.assertNotIn("enable --now", self.calls)

    def test_failed_preflight_leaves_previous_installation_untouched(self):
        result = self.install(caddy=True, dry_status=1)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Проверка не пройдена", result.stderr)
        self.assertNotIn("systemctl stop remnawave-ip-sync.timer", self.calls)
        self.assertNotIn("systemctl stop remnawave-ip-sync.service", self.calls)
        self.assertNotIn("daemon-reload", self.calls)

    def test_failed_first_sync_does_not_enable_timer(self):
        result = self.install(sync_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.temp / "first-run.status").read_text().strip(), "1")
        self.assertIn("Первый запуск завершился с ошибкой", (self.temp / "first-run.journal").read_text())
        self.assertIn("systemctl start remnawave-ip-sync.service", self.calls)
        self.assertNotIn("enable --now", self.calls)

    def test_ctrl_c_stops_own_preflight_and_removes_staging(self):
        result = self.install("--caddy", caddy=True, interrupt=True)
        self.assertEqual(result.returncode, 130, result.stderr)
        name = re.search(r"--unit=(remnawave-ip-sync-check-[A-Za-z0-9]+\.service)", self.calls)
        self.assertIsNotNone(name, self.calls)
        self.assertIn(f"systemctl stop {name.group(1)}\n", self.calls)
        self.assertIn("systemctl stop remnawave-ip-sync-check-ABCDEFGH.service\n", self.calls)
        self.assertNotIn("systemctl stop remnawave-ip-sync.service", self.calls)
        self.assertNotIn("systemctl stop remnawave-ip-sync.timer", self.calls)
        self.assertNotIn("daemon-reload", self.calls)
        self.assertNotIn("enable --now", self.calls)
