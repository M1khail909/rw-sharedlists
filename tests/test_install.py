import os
import shutil
import subprocess
import tempfile
import re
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

# Only the systemd commands are faked. install, chmod, stat, flock and Bash
# run normally in disposable mount and user namespaces.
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
        [[ $1 == /bin/bash && $2 == /opt/remnawave-ip-sync/systemd/first-run.sh ]]
        printf '%s\0' "$@" > "$FIXTURE/queued"
        ;;
    'systemctl show')
        if [[ $3 == Version ]]; then printf '247.9\n'; else echo inactive; fi ;;
    'systemctl is-active')
        [[ $* == *cron.service && ${CRON_ACTIVE:-0} == 1 ]] || exit 3 ;;
    'systemctl start') exit "${SYNC_STATUS:-0}" ;;
    'systemctl stop') exit 0 ;;
    'systemd-run --wait')
        dry=0 token=0 caddy=0 exclusions=0
        for arg; do
            case "$arg" in
                --dry-run) dry=1 ;;
                --property=EnvironmentFile=*)
                    cp -- "${arg#--property=EnvironmentFile=}" "$FIXTURE/staged-config.env" ;;
                --property=LoadCredential=remnawave-token:*)
                    file=${arg#*:}
                    [[ $(stat -c '%a' "$file") == 600 ]]
                    [[ $(cat "$file") == fixture-panel-token ]]
                    token=1 ;;
                --property=LoadCredential=remnawave-caddy-api-key:*)
                    file=${arg#*:}
                    [[ $(stat -c '%a' "$file") == 600 ]]
                    [[ $(cat "$file") == fixture-caddy-key ]]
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
                missing_exclusions=False, menu_input=None, menu_dry_status=0):
        env = {
            **os.environ, "EXPECT_CADDY": str(int(caddy)),
            "DRY_STATUS": str(dry_status), "SYNC_STATUS": str(sync_status),
            "INTERRUPT_CHECK": str(int(interrupt)),
            "CRON_ACTIVE": str(int(cron_active)), "PREVIOUS_CRON": str(int(previous_cron)),
            "MISSING_EXCLUSIONS": str(int(missing_exclusions)),
            "MENU_DRY_STATUS": str(menu_dry_status),
            "FIXTURE": str(self.temp),
        }
        if menu_input is not None:
            (self.temp / "menu-input").write_text(menu_input)
        result = subprocess.run(
            [*SANDBOX, "--bind", str(self.temp), str(self.temp), BASH, "-euc", r'''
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
                    for file in install.sh sync_shared_lists.py rw-banlist; do
                        cp -- "${1%/*}/$file" "$source_dir/"
                    done
                    shift
                    set -- "$source_dir/install.sh" "$@"
                fi
                result=0
                bash "$@" || result=$?
                if (( result == 0 )) && [[ ${*: -1} != --check-only && ${*: -1} != --show-config ]]; then
                    test -f /opt/remnawave-ip-sync/sync_shared_lists.py
                    test -x /usr/local/bin/rw-banlist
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
                    test ! -e /opt/remnawave-ip-sync
                    test ! -e /usr/local/bin/rw-banlist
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
                    DRY_STATUS=$MENU_DRY_STATUS rw-banlist < "$FIXTURE/menu-input"
                    run_queued_sync
                    if compgen -G '/run/rw-banlist.????????' >/dev/null; then exit 98; fi
                    cp -- "$config/config.env" "$FIXTURE/menu-config.env"
                    cp -- "$config/exclusions" "$FIXTURE/menu-exclusions"
                fi
                for file in /etc/cron.d/*; do
                    printf '%s %s\n' "${file##*/}" "$(stat -c '%a' "$file")" >> "$FIXTURE/cron-files"
                    cat "$file" >> "$FIXTURE/cron-files"
                done
                exit "$result"
            ''', "fixture", str(ROOT / "install.sh"), *flags],
            env=env, capture_output=True, text=True, timeout=20, start_new_session=True,
        )
        self.assertTrue((self.temp / "calls").is_file(), result.stderr)
        self.calls = (self.temp / "calls").read_text()
        for secret in ("fixture-panel-token", "fixture-caddy-key"):
            self.assertNotIn(secret, result.stdout + result.stderr + self.calls)
        return result

    def test_success_activates_timer_only_after_preflight_and_first_sync(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("First sync handed to systemd", result.stdout)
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

    def test_installed_menu_switches_to_cron_at_the_selected_time(self):
        result = self.install(cron_active=True, menu_input="1\n2\n06:15\n\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("15 6 * * * root systemctl start remnawave-ip-sync.service",
                      (self.temp / "cron-files").read_text())
        self.assertEqual(self.calls.count("systemctl enable --now remnawave-ip-sync.timer"), 1)
        self.assertIn("systemctl disable remnawave-ip-sync.timer", self.calls)

    def test_installed_menu_lists_edits_and_saves_exclusions_together(self):
        result = self.install(menu_input="3\n1\n\n2\n2001:db8::7 # panel\n3\n1\n6\n\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("192.0.2.2 # previous", result.stdout)
        self.assertIn("Есть несохранённые изменения", result.stdout)
        self.assertEqual((self.temp / "menu-exclusions").read_text(), "2001:db8::7 # panel\n")
        self.assertEqual((self.temp / "staged-exclusions").read_text(), "2001:db8::7 # panel\n")
        self.assertEqual(self.calls.count("systemd-run --wait"), 2)

    def test_installed_menu_keeps_the_draft_after_failed_preflight(self):
        result = self.install(menu_input="3\n2\n2001:db8::7\n6\n\n1\n\n0\n0\n",
                              menu_dry_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Dry-run failed", result.stderr)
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
        result = self.install(menu_input="4\n\n5\n\n6\n\n7\n\n8\n\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("IPsum level: 4", result.stdout)
        self.assertIn("Dry-run passed. Nothing installed or enabled.", result.stdout)
        self.assertEqual(self.calls.count("systemctl start remnawave-ip-sync.service"), 2)
        self.assertIn("systemctl show -p ActiveState -p Result remnawave-ip-sync.service", self.calls)
        self.assertIn("journalctl --no-pager -n 60 -u remnawave-ip-sync-first-run.service "
                      "-u remnawave-ip-sync.service", self.calls)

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
        self.assertIn("Dry-run failed", result.stderr)
        self.assertNotIn("systemctl stop remnawave-ip-sync.timer", self.calls)
        self.assertNotIn("systemctl stop remnawave-ip-sync.service", self.calls)
        self.assertNotIn("daemon-reload", self.calls)

    def test_failed_first_sync_does_not_enable_timer(self):
        result = self.install(sync_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.temp / "first-run.status").read_text().strip(), "1")
        self.assertIn("First sync failed", (self.temp / "first-run.journal").read_text())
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
