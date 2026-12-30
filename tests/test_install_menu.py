import json
import re
import subprocess

from tests.install_harness import BASH, ROOT, InstallHarness

PANEL_TOKEN_PROMPT = "Новый токен Remnawave API (ввод скрыт; Enter — отмена):"
CADDY_KEY_PROMPT = "Новый ключ Caddy Auth Portal (ввод скрыт; Enter — отмена):"


class InstallMenuTests(InstallHarness):
    def rotate_from_menu(self, choice, *replies, **settings):
        return self.install(menu_dialogue=[
            ("Пункт (0–5):", "2"), ("Пункт:", "5"),
            ("Пункт:", choice),
            *replies,
            ("Пункт:", "0"),
            ("Пункт (0–5):", "0"),
        ], **settings)

    def uninstall_from_menu(self, mode, *, configured=True, confirm=True,
                            panel_status=0, stop_status=0, software_updates=False, ssh=False):
        removed = confirm and panel_status == stop_status == 0
        result = self.run_sandbox(
            r'''
                bash "$1"
                name=remnawave-ip-sync
                app=/opt/rw-sharedlists config=/etc/$name units=/etc/systemd/system
                dropin=$units/$name.service.d
                cron=/etc/cron.d/$name
                stamp=/var/lib/systemd/timers/stamp-$name.timer
                launcher=/usr/local/bin/rw-banlist
                mkdir -p /etc/cron.d /var/cache/unrelated
                touch /etc/cron.d/unrelated
                touch /var/cache/unrelated/cache-file
                if [[ $SOFTWARE_UPDATES == 1 ]]; then
                    mkdir -p "$units" "${stamp%/*}"
                    touch "$units/$name-update."{service,timer} \
                        "${stamp%.timer}-update.timer" "$FIXTURE/update-enabled"
                fi
                if [[ $CONFIGURED == 1 ]]; then
                    mkdir -p "$config" "$app/systemd" "$dropin" "${stamp%/*}" \
                        "/run/$name.ABCDEFGH/private" "/etc/cron.d/.$name-backup.ABCDEFGH"
                    # Mirror systemd's CacheDirectory: private dir plus public symlink.
                    mkdir -p "/var/cache/private/$name"
                    printf 'cached feed\n' > "/var/cache/private/$name/cache-file"
                    ln -s "private/$name" "/var/cache/$name"
                    touch "$config/"{config.env,schedule,exclusions} "$cron" "$stamp" \
                        "$dropin/"{10-caddy-auth,90-unrelated}.conf \
                        "$app/systemd/first-run.sh" "$units/$name."{service,timer} \
                        "$FIXTURE/active-first-run" "/etc/cron.d/.$name.ABCDEFGH" \
                        "/etc/cron.d/.$name-backup.ABCDEFGH/job"
                    printf 'fixture-panel-token\n' > "$config/token"
                    printf 'fixture-caddy-key\n' > "$config/caddy-api-key"
                    echo REMNAWAVE_URL=https://panel.example.org >> "$config/config.env"
                    if [[ $SSH_ENABLED == 1 ]]; then echo BLOCKLIST_DE_SSH=on >> "$config/config.env"; fi
                fi
                printf '%s\n' "$DELETE_CHOICE" "$MODE" "$ANSWER" '' 0 | rw-banlist
                test -e /etc/cron.d/unrelated
                test -f /var/cache/unrelated/cache-file
                if [[ $CONFIGURED == 1 ]]; then test -e "$dropin/90-unrelated.conf"; fi
                if [[ $REMOVED == 1 ]]; then
                    for path in "$app" "$config" "$units/$name."{service,timer} \
                            "$dropin/10-caddy-auth.conf" "$cron" "$stamp" "$launcher" \
                            "$units/$name-update."{service,timer} "${stamp%.timer}-update.timer" \
                            "/var/cache/$name" "/var/cache/private/$name" \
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
                    test "$(readlink "/var/cache/$name")" = "private/$name"
                    grep -qx 'cached feed' "/var/cache/$name/cache-file"
                    if [[ $ANSWER == '' || $STOP_STATUS != 0 ]]; then
                        test -f "$cron"
                    else
                        test ! -e "$cron"
                    fi
                fi
            ''',
            env={
                "MODE": str(mode),
                "SSH_ENABLED": str(int(ssh)),
                "CONFIGURED": str(int(configured)), "ANSWER": "y" if confirm else "",
                "DELETE_CHOICE": "5" if configured else "2", "REMOVED": str(int(removed)),
                "PANEL_REMOVE_STATUS": str(panel_status), "STOP_STATUS": str(stop_status),
                "SOFTWARE_UPDATES": str(int(software_updates)),
            },
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def test_uninstall_local_removes_files_and_schedulers_without_contacting_panel(self):
        self.uninstall_from_menu(1)
        self.assertNotIn("systemd-run", self.calls)
        self.assertIn("systemctl daemon-reload", self.calls)
        self.assert_call_order(
            "systemctl stop remnawave-ip-sync-first-run.service",
            "systemctl disable --now remnawave-ip-sync.timer",
        )

    def test_uninstall_is_available_before_initial_setup(self):
        self.uninstall_from_menu(1, configured=False)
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
        self.assertTrue(all(call.startswith("systemctl show ") for call in self.calls.splitlines()))

    def test_uninstall_deletes_panel_lists_after_stopping_sync_before_removing_files(self):
        result = self.uninstall_from_menu(2)
        self.assertIn("В панели panel.example.org больше нет списков:\n"
                      "    rwp-ipsum\n    rwp-gist-blacklist\n    rwp-spamhaus-drop", result.stdout)
        self.assertNotIn("rwp-blocklist-de-ssh", result.stdout)
        self.assertIn("--blocklist-de-ssh off --delete-panel-lists", self.calls)
        self.assert_call_order(
            "systemctl stop remnawave-ip-sync.service", "systemd-run --wait",
            "systemctl daemon-reload",
        )

    def test_uninstall_displays_enabled_ssh_list_before_confirmation(self):
        result = self.uninstall_from_menu(2, ssh=True)
        self.assertLess(result.stdout.index("rwp-blocklist-de-ssh"),
                        result.stdout.index("Это действие нельзя отменить."))
        self.assertIn("--blocklist-de-ssh on --delete-panel-lists", self.calls)

    def test_uninstall_keeps_files_and_credentials_if_panel_removal_fails(self):
        result = self.uninstall_from_menu(2, panel_status=1)
        self.assertIn("Локальные файлы и токены сохранены", result.stderr)
        self.assertIn("--delete-panel-lists", self.calls)
        self.assertNotIn("systemctl daemon-reload", self.calls)

    def test_uninstall_does_not_contact_panel_if_first_run_cannot_be_stopped(self):
        result = self.uninstall_from_menu(2, stop_status=1)
        self.assertIn("Не удалось завершить удаление.", result.stderr)
        self.assertNotIn("systemd-run", self.calls)

    def test_uninstall_blocks_before_confirmation_when_lock_is_held_and_releases_on_cancel(self):
        result = self.run_sandbox(r'''
            bash "$1"
            config=/etc/remnawave-ip-sync
            mkdir -p "$config"
            printf 'REMNAWAVE_URL=https://panel.example.org\n' > "$config/config.env"
            exec 8>/run/remnawave-ip-sync.install.lock
            flock -n 8
            printf '5\n0\n' | rw-banlist > /run/out 2> /run/err
            exec 8>&-
            grep -q 'другая операция rw-banlist уже выполняется' /run/err
            ! grep -q 'Что удалить?' /run/out
            ! grep -q 'Это действие нельзя отменить' /run/out
            printf '5\n1\n\n0\n' | rw-banlist > /run/cancel.out 2> /run/cancel.err
            grep -q 'Удаление отменено.' /run/cancel.out
            flock -n /run/remnawave-ip-sync.install.lock true
            test -f "$config/config.env"
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("systemd-run", self.calls)

    def test_uninstall_rereads_panel_and_ssh_under_lock_before_confirmation(self):
        result = self.run_sandbox(r'''
            bash "$1"
            config=/etc/remnawave-ip-sync
            mkdir -p "$config"
            printf 'REMNAWAVE_URL=https://old.example.org\nBLOCKLIST_DE_SSH=off\n' > "$config/config.env"
            printf 'fixture-panel-token\n' > "$config/token"
            printf 'fixture-caddy-key\n' > "$config/caddy-api-key"
            mkfifo /run/in
            : > /run/out
            : > /run/err
            rw-banlist < /run/in > /run/out 2> /run/err &
            pid=$!
            exec 7>/run/in
            wait_for() {
                local i
                for ((i=0; i<100; i++)); do
                    if grep -qF "$1" /run/out; then return 0; fi
                    sleep 0.05
                done
                cat /run/out /run/err >&2
                return 1
            }
            wait_for 'old.example.org'
            wait_for 'Главное меню'
            printf 'REMNAWAVE_URL=https://new.example.org\nBLOCKLIST_DE_SSH=on\n' > "$config/config.env"
            printf '5\n' >&7
            wait_for 'Что удалить?'
            if flock -n /run/remnawave-ip-sync.install.lock true; then
                echo 'management lock was not held during uninstall confirmation' >&2
                exit 1
            fi
            printf '2\n' >&7
            wait_for 'Это действие нельзя отменить.'
            printf 'y\n' >&7
            exec 7>&-
            wait "$pid"
            flock -n /run/remnawave-ip-sync.install.lock true
            cat /run/out
            cat /run/err >&2
        ''', env={"PANEL_REMOVE_STATUS": "0"})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("https://new.example.org", result.stdout)
        self.assertIn("rwp-blocklist-de-ssh", result.stdout)
        self.assertIn("В панели new.example.org больше нет списков:", result.stdout)
        self.assertIn("--blocklist-de-ssh on --delete-panel-lists", self.calls)

    def software_updates_from_menu(self, replies, *, configured=False):
        (self.temp / "menu-input").write_text("\n".join(replies) + "\n")
        result = self.run_sandbox(r'''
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
            ''', env={"CONFIGURED": str(int(configured))})
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_daily_software_update_is_opt_in_and_can_be_disabled(self):
        output = self.software_updates_from_menu(["3", "2", "y", "", "3", "", "0", "0"])
        self.assertIn("Автообновление: включено (ежедневно)", output)
        self.assert_call_order(
            "systemd-analyze verify", "systemctl daemon-reload",
            "systemctl enable --now remnawave-ip-sync-update.timer",
            "systemctl disable --now remnawave-ip-sync-update.timer",
            "systemctl stop remnawave-ip-sync-update.service",
        )
        self.assertFalse((self.temp / "update-enabled").exists())

    def test_declining_auto_updates_does_not_prevent_a_manual_update(self):
        output = self.software_updates_from_menu(
            ["4", "2", "", "", "1", "", "0", "0"], configured=True,
        )
        self.assertIn("Fixture: проверка запущена", output)
        self.assertEqual(self.calls, "")

    def test_slider_stops_at_both_ends_and_saves_only_on_enter(self):
        menu = "Пункт (0–5):"
        result = self.install(rich=True, menu_dialogue=[
            (menu, "2"), ("Пункт:", "2"),
            ("Esc отмена", "\x1b[D" * 5 + "\x1b[C" * 9 + "\x1b[D"),
            ("Пункт:", "0"), (menu, "0"),
        ])
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("[1]", result.stdout)
        self.assertIn("[8]", result.stdout)
        self.assertIn("IPSUM_LEVEL=7\n", (self.temp / "menu-config.env").read_text())
        self.assertEqual(self.calls.count("systemd-run --wait"), 2)

    def test_slider_escape_and_unchanged_value_do_not_reconfigure(self):
        menu = "Пункт (0–5):"
        result = self.install(rich=True, menu_dialogue=[
            (menu, "2"), ("Пункт:", "2"), ("Esc отмена", "8\x1b"),
            ("Пункт:", "2"), ("Esc отмена", ""), ("Пункт:", "0"), (menu, "0"),
        ])
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("[8]", result.stdout)
        self.assertEqual(self.calls.count("systemd-run --wait"), 1)

    def test_panel_removal_preview_and_invalid_confirmation_are_safe(self):
        menu = "Пункт (0–5):"
        result = self.install(rich=True, menu_dialogue=[
            (menu, "5"), ("Пункт:", "2"), ("[y/N]", "maybe"), ("[y/N]", ""), (menu, "0"),
        ])
        self.assertEqual(result.returncode, 0, result.stdout)
        preview = result.stdout.split("[y/N]", 1)[0].split("\x1b[2J")[-1]
        self.assertTrue(preview.startswith("  https://panel.example.org\r\n\r\n"))
        self.assertIn("Удалить rw-banlist, локальные данные и списки из панели?", preview)
        for name in ("panel.example.org", "rwp-ipsum", "rwp-gist-blacklist", "rwp-spamhaus-drop"):
            self.assertIn(name, preview)
        self.assertIn("Удаление отменено.", result.stdout)
        self.assertNotIn("--delete-panel-lists", self.calls)

    def test_installed_menu_changes_ipsum_level_without_source_checkout(self):
        result = self.install(menu_input="2\n2\n6\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rw-banlist  local\n", result.stdout)
        for name in ("menu-config.env", "staged-config.env"):
            self.assertEqual((self.temp / name).read_text().splitlines(),
                             ["REMNAWAVE_URL=https://panel.example.org", "IPSUM_LEVEL=6"])

    def test_ssh_menu_checks_without_saving(self):
        result = self.install(menu_input="2\n4\n1\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("BLOCKLIST_DE_SSH=on\n", (self.temp / "staged-config.env").read_text())
        self.assertNotIn("BLOCKLIST_DE_SSH", (self.temp / "menu-config.env").read_text())
        self.assertEqual(self.calls.count("systemd-run --unit=remnawave-ip-sync-first-run.service"), 1)

    def test_ssh_menu_preserves_opt_in_across_level_change_then_disables(self):
        result = self.install(menu_input="2\n4\n2\n2\n6\n4\n3\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("blocklist.de SSH: включён", result.stdout)
        saved = (self.temp / "menu-config.env").read_text()
        self.assertIn("IPSUM_LEVEL=6\n", saved)
        self.assertIn("BLOCKLIST_DE_SSH=off\n", saved)
        self.assertEqual(saved.count("BLOCKLIST_DE_SSH="), 1)

    def test_ssh_menu_does_not_save_after_failed_preflight(self):
        result = self.install(menu_input="2\n4\n2\n0\n0\n", menu_dry_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("BLOCKLIST_DE_SSH=on\n", (self.temp / "staged-config.env").read_text())
        self.assertNotIn("BLOCKLIST_DE_SSH", (self.temp / "menu-config.env").read_text())

    def test_menu_changes_panel_url_after_preflight(self):
        result = self.install(menu_input="2\n6\nhttps://new.example.org:8443/base\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        for filename in ("staged-config.env", "menu-config.env"):
            self.assertEqual((self.temp / filename).read_text().splitlines(),
                             ["IPSUM_LEVEL=4", "REMNAWAVE_URL=https://new.example.org:8443/base"])
        self.assertEqual(self.calls.count("systemd-run --wait"), 2)

    def test_menu_rejects_bad_panel_url_before_preflight(self):
        result = self.install(menu_input="2\n6\nhttps://new.example.org/api\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("не должен оканчиваться на /api", result.stderr)
        self.assertEqual(self.calls.count("systemd-run --wait"), 1)
        self.assertEqual((self.temp / "menu-config.env").read_bytes(),
                         (self.temp / "current-config.env").read_bytes())

    def test_menu_keeps_previous_url_if_preflight_fails(self):
        result = self.install(menu_input="2\n6\nhttps://new.example.org\n0\n0\n", menu_dry_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("https://new.example.org", (self.temp / "staged-config.env").read_text())
        self.assertEqual((self.temp / "menu-config.env").read_bytes(),
                         (self.temp / "current-config.env").read_bytes())
        self.assertEqual(self.calls.count("systemctl start remnawave-ip-sync.service"), 1)

    def check_caddy_removal(self, **settings):
        result = self.install(caddy=True, remove_caddy=True, menu_input="2\n5\n4\ny\n0\n0\n", **settings)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.count("systemd-run --wait"), 2)
        self.assertEqual(self.calls.count("LoadCredential=remnawave-caddy-api-key"), 1)
        self.assertEqual(self.calls.count("systemctl start remnawave-ip-sync.service"),
                         1 if settings else 2)
        return result

    def test_menu_removes_caddy_key_and_dropin(self):
        self.check_caddy_removal()

    def test_menu_keeps_caddy_files_after_failed_preflight(self):
        result = self.check_caddy_removal(menu_dry_status=1)
        self.assertIn("проверка не пройдена", result.stderr)

    def test_menu_restores_caddy_files_after_failed_verification(self):
        result = self.check_caddy_removal(menu_fail_verify=True)
        self.assertIn("systemd не принял", result.stderr)

    def test_menu_retries_invalid_exclusions_before_saving(self):
        result = self.install(menu_input="2\n3\n2\nbad\n::/0\nfe80::1%lo\n2001:db8::/64 # nodes\n6\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.count("неверное исключение"), 3)
        self.assertEqual((self.temp / "menu-exclusions").read_text(),
                         "192.0.2.2 # previous\n2001:db8::/64 # nodes\n")
        self.assertEqual(self.calls.count("systemd-run --wait"), 2)

    def test_cli_help_and_invalid_arguments(self):
        for flag in ("-h", "--help"):
            result = subprocess.run([BASH, ROOT / "rw-banlist", flag], check=False, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0)
            for command in ("status", "check", "sync", "history"):
                self.assertIn(command, result.stdout)
        for args in (["unknown"], ["sync", "extra"]):
            bad = subprocess.run([BASH, ROOT / "rw-banlist", *args], check=False, capture_output=True)
            self.assertEqual(bad.returncode, 2)

    def test_cli_status(self):
        result = self.install(menu_command="status")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Служба и расписание", result.stdout)
        self.assertIn("panel.example.org", result.stdout)
        self.assertEqual(self.calls.count("systemd-run --wait"), 1)

    def test_cli_check_only(self):
        result = self.install(menu_command="check")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls.count("systemd-run --wait"), 2)
        self.assertEqual(self.calls.count("systemctl start remnawave-ip-sync.service"), 1)

    def test_cli_check_failure(self):
        result = self.install(menu_command="check", menu_dry_status=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("проверка не пройдена", result.stderr)

    def test_cli_sync_propagates_service_failure(self):
        result = self.install(menu_command="sync", menu_sync_status=7)
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(self.calls.count("systemctl start remnawave-ip-sync.service"), 2)
        self.assertIn("Синхронизация завершилась с ошибкой", result.stderr)

    def test_cli_history(self):
        result = self.install(menu_command="history")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Пока нет завершённых запусков.", result.stdout)
        self.assertIn("--output=json", self.calls)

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
        self.assertIn("проверка не пройдена", result.stdout)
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
        self.assertIn("Смена учётных данных отменена", result.stdout)
        self.assertEqual((self.temp / "menu-token").read_text(), "fixture-panel-token\n")
        self.assertEqual((self.temp / "menu-caddy-key").read_text(), "fixture-caddy-key\n")
        self.assertEqual(self.calls.count("systemd-run --wait"), 1)

    def test_installed_menu_switches_to_cron_at_the_selected_time(self):
        result = self.install(cron_active=True, menu_input="2\n1\n2\n06:15\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("15 6 * * * root systemctl start remnawave-ip-sync.service",
                      (self.temp / "cron-files").read_text())
        self.assertEqual(self.calls.count("systemctl enable --now remnawave-ip-sync.timer"), 1)
        self.assertIn("systemctl disable remnawave-ip-sync.timer", self.calls)

    def test_installed_menu_can_retry_first_sync_with_the_saved_schedule(self):
        result = self.install(cron_active=True, previous_cron=True, sync_status=1,
                              menu_input="2\n1\n3\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.temp / "cron-after-first-sync").exists())
        self.assertEqual((self.temp / "first-run.status").read_text().splitlines(), ["1", "0"])
        self.assertEqual(self.calls.count("systemctl start remnawave-ip-sync.service"), 2)
        self.assertIn("45 4 * * * root systemctl start remnawave-ip-sync.service",
                      (self.temp / "cron-files").read_text())
        self.assertNotIn("enable --now remnawave-ip-sync.timer", self.calls)

    def test_installed_menu_lists_edits_and_saves_exclusions_together(self):
        result = self.install(menu_input="2\n3\n1\n2\n2001:db8::7 # panel\n3\n1\n6\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("192.0.2.2 # previous", result.stdout)
        self.assertEqual((self.temp / "menu-exclusions").read_text(), "2001:db8::7 # panel\n")
        self.assertEqual((self.temp / "staged-exclusions").read_text(), "2001:db8::7 # panel\n")
        self.assertEqual(self.calls.count("systemd-run --wait"), 2)

    def test_installed_menu_keeps_the_draft_after_failed_preflight(self):
        result = self.install(menu_input="2\n3\n2\n2001:db8::7\n6\n1\n0\n0\n0\n",
                              menu_dry_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("проверка не пройдена", result.stderr)
        self.assertIn("2001:db8::7", result.stdout)
        self.assertEqual((self.temp / "menu-exclusions").read_text(), "192.0.2.2 # previous\n")
        self.assertEqual(self.calls.count("systemctl start remnawave-ip-sync.service"), 1)

    def test_installed_menu_can_discard_exclusions_without_applying(self):
        result = self.install(menu_input="2\n3\n5\ny\n0\n0\n0\n")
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
            "INFO RWP-CHANGES rwp-blocklist-de-ssh 17 2 0 0\n"
        )
        result = self.install(menu_input="2\n0\n1\n1\n2\n0\n3\n1\n2\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Уровень IPsum: 4", result.stdout)
        self.assertNotIn("Все настройки", result.stdout)
        self.assertEqual(self.calls.count("--dry-run"), 2)
        self.assertEqual(self.calls.count("systemd-run --unit=remnawave-ip-sync-first-run.service"), 1)
        messages = [
            "Служба завершена. Применение на нодах не подтверждено.",
            "rwp-ipsum: IP +2 / −1; подсети +0 / −3",
            "rwp-gist-blacklist: IP +0 / −0; подсети +0 / −0",
            "rwp-spamhaus-drop: IP +0 / −0; подсети +5 / −1",
            "rwp-blocklist-de-ssh: IP +17 / −2; подсети +0 / −0",
        ]
        offsets = [result.stdout.index(message) for message in messages]
        self.assertEqual(offsets, sorted(offsets))
        self.assertEqual(result.stderr.count("IPsum (уровень 4): скачано 50%"), 1)
        self.assertIn("Панель поставила синхронизацию в очередь (HTTP 202)", result.stdout)
        self.assertIn("Ошибка: IPsum: не удалось скачать список (HTTP 503)", result.stdout)
        self.assertNotIn("INFO Панель", result.stdout)
        self.assertNotIn("RWP-CHANGES", result.stdout)
        self.assertNotIn("IP +98", result.stdout)
        self.assertEqual(self.calls.count("systemctl start remnawave-ip-sync.service"), 2)
        self.assertIn("systemctl show -p ActiveState -p Result -p ExecMainExitTimestamp remnawave-ip-sync.service", self.calls)
        self.assertIn("journalctl --no-pager --output=short-iso -n 60 -u remnawave-ip-sync-first-run.service "
                      "-u remnawave-ip-sync.service", self.calls)

    def test_manual_sync_shows_only_confirmed_results_and_no_raw_journal(self):
        (self.temp / "manual-sync.log").write_text(
            "INFO Этап: Чтение списков\n"
            "INFO Источник: IPsum · записей: 8\n"
            "INFO RWP-CHANGES rwp-ipsum 2 0 0 1\n"
            "INFO RWP-RESULT rwp-ipsum update 6 7 1\n"
            "INFO RWP-QUEUED rwp-ipsum\n"
            "INFO RWP-RESULT unrelated create 0 20 0\n"
            "arbitrary journal line\n"
        )
        result = self.install(menu_input="1\n2\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("В очереди (HTTP 202): 1", result.stdout)
        self.assertRegex(result.stdout, r"rwp-ipsum +6 → 7 +\+2 +−1 +обновлён")
        self.assertIn("Записей с исключениями: 1", result.stdout)
        for marker in ("unrelated", "arbitrary journal line", "RWP-", "\x1b", "\r"):
            self.assertNotIn(marker, result.stdout + result.stderr)

    def test_arrow_keys_open_journal_and_wrap_to_back_and_exit(self):
        menu = "Пункт (0–5):"
        result = self.install(rich=True, menu_dialogue=[
            (menu, ""), ("Пункт:", "\x1b[B" * 2),
            ("Пункт:", "\x1b[A"), (menu, "\x1b[A"),
        ])
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("›  3  Журнал", result.stdout)
        self.assertIn("Последние 10 запусков", result.stdout)
        self.assertIn("›  0  Назад", result.stdout)
        self.assertIn("›  0  Выход", result.stdout)
        self.assertNotIn("нет такого пункта", result.stdout)

    def test_menu_allows_correcting_choice_before_enter(self):
        menu = "Пункт (0–5):"
        result = self.install(rich=True, menu_dialogue=[
            (menu, "5\x7f4"), ("Пункт:", ""), (menu, "0"),
        ])
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Автообновление:", result.stdout)
        self.assertNotIn("Что удалить?", result.stdout)

    def test_menu_replaces_choices_with_work_then_keeps_only_the_latest_result(self):
        (self.temp / "manual-sync.log").write_text(
            "INFO Источник: IPsum · записей: 8\n"
            "INFO RWP-CHANGES rwp-ipsum 2 0 0 1\n"
            "INFO RWP-RESULT rwp-ipsum update 6 7 0\n"
            "INFO RWP-QUEUED rwp-ipsum\n"
        )
        menu = "Пункт (0–5):"
        result = self.install(rich=True, menu_dialogue=[
            (menu, "1"), ("Пункт:", "2"), ("Пункт:", "3"), ("Пункт:", "0"),
            (menu, "5"), ("Пункт:", "1"), ("[y/N]", "n"), (menu, "0"),
        ])
        self.assertEqual(result.returncode, 0, result.stdout)
        screens = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout).split("\x1b[H\x1b[2J")
        sync = next(screen for screen in screens if "6 → 7" in screen)
        self.assertLess(sync.index("Ожидание службы"), sync.index("6 → 7"))
        self.assertLess(sync.index("6 → 7"), sync.index("Проверить без записи"))
        self.assertIn("обновлён · в очереди", sync)
        self.assertEqual(sync.count("Пункт:"), 1)
        self.assertNotIn("Последний запуск", sync)
        self.assertNotIn("IPsum · записей", sync)
        history = next(screen for screen in screens if "Последние 10 запусков" in screen)
        self.assertNotIn(menu, history)
        self.assertNotIn("6 → 7", history)
        self.assertLess(history.index("Последние 10 запусков"), history.index("Журнал синхронизации"))
        selection = next(screen for screen in screens if "Что удалить?" in screen)
        self.assertIn("Расписание", selection)
        preview = next(screen for screen in screens if "Удалить rw-banlist и локальные данные?" in screen)
        self.assertTrue(preview.startswith("  https://panel.example.org\r\n\r\n"))
        cancel = next(screen for screen in screens if "Удаление отменено" in screen)
        self.assertNotIn("Удалить rw-banlist и локальные данные?", cancel)
        self.assertIn(menu, cancel)

    def test_installed_menu_does_not_reuse_old_changelog_after_failed_sync(self):
        result = self.install(menu_input="1\n2\n0\n0\n", menu_sync_status=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Синхронизация завершилась с ошибкой", result.stderr)
        self.assertIn("Нет подтверждённых данных об изменениях за этот запуск.", result.stdout)
        self.assertNotIn("В очереди (HTTP 202)", result.stdout)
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
                   MESSAGE="ERROR IPsum:\x00 не удалось скачать список (HTTP 503)\u202e"),
            job(failed, "old", 78, 78, 9, "app-failure", JOB_RESULT="failed"),
            job(starting, "old", 70, 70, 9, "app-failure"),
            job(failed, "old", 69, 69, 8, "systemd-failure", JOB_RESULT="failed"),
            record("old", 68, 68, MESSAGE_ID=failure_result, INVOCATION_ID="systemd-failure",
                   UNIT_RESULT="timeout"),
            record("old", 67, 67, _SYSTEMD_UNIT=service, _SYSTEMD_INVOCATION_ID="unrelated",
                   MESSAGE="ERROR Другая ошибка"),
        ]
        (self.temp / "history.jsonl").write_text("".join(json.dumps(row) + "\n" for row in entries))

        result = self.install(menu_input="1\n3\n0\n0\n")

        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [line for line in result.stdout.splitlines() if line.startswith("2024-")]
        self.assertEqual(rows, [
            "2024-01-01 00:01:41 | 1 мин 02 с | Служба завершена",
            "2024-01-01 00:01:10 | 8 с | Ошибка: IPsum: не удалось скачать список (HTTP 503)",
            "2024-01-01 00:01:09 (завершение) | неизвестно | Ошибка: превышено время ожидания",
        ])
        self.assertNotIn("journalctl --no-pager --output=short-iso", self.calls)

    def test_sync_history_explains_empty_journal(self):
        result = self.install(menu_input="1\n3\n0\n0\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Пока нет завершённых запусков.", result.stdout)

    def test_show_config_displays_exclusions_without_contacting_systemd(self):
        result = self.install("--show-config", previous_cron=True, caddy=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("04:45", result.stdout)
        self.assertIn("Уровень IPsum: 4", result.stdout)
        self.assertIn("192.0.2.2 # previous", result.stdout)
        self.assertEqual(self.calls, "")

    def test_replacing_exclusions_passes_the_staged_file_to_the_installed_service(self):
        path = self.temp / "new exclusions"
        content = "198.51.100.7 # panel\n2001:db8::/64 # nodes\n"
        path.write_text(content)
        result = self.install("--exclusions-file", str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.temp / "staged-exclusions").read_text(), content)
        self.assertEqual((self.temp / "installed-exclusions").read_text(), content)
        unit = (self.temp / "installed.service").read_text().splitlines()
        self.assertIn("LoadCredential=remnawave-exclusions:/etc/remnawave-ip-sync/exclusions", unit)
        for setting in ("ProtectHome=yes", "PrivateDevices=yes",
                        "RestrictAddressFamilies=AF_INET AF_INET6", "MemoryDenyWriteExecute=yes"):
            self.assertIn(setting, unit)
        self.assertIn("ExecStart=/usr/bin/python3 -I /opt/rw-sharedlists/sync_shared_lists.py "
                      "--exclusions-file ${CREDENTIALS_DIRECTORY}/remnawave-exclusions", unit)

    def test_replacing_exclusions_dry_run_leaves_old_file_and_cron(self):
        result = self.install("--exclusions-file", "/dev/null", "--check-only",
                              previous_cron=True, cron_active=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.temp / "staged-exclusions").read_text(), "")
        self.assertEqual((self.temp / "current-exclusions").read_text(), "192.0.2.2 # previous\n")
        self.assertIn("previous job", (self.temp / "cron-files").read_text())

    def test_expected_exclusions_sha256_rejects_mismatch_and_invalid_usage(self):
        path = self.temp / "new-exclusions"
        path.write_text("2001:db8::7\n")
        for flags, message in (
            (("--exclusions-file", str(path), "--expected-exclusions-sha256", "0" * 64),
             "изменены другим сеансом"),
            (("--exclusions-file", str(path), "--expected-exclusions-sha256", "missing"),
             "изменены другим сеансом"),
            (("--exclusions-file", str(path), "--expected-exclusions-sha256", "bad"),
             "64 hex-символа"),
            (("--expected-exclusions-sha256", "0" * 64),
             "только с --exclusions-file"),
            (("--show-config", "--expected-exclusions-sha256", "missing"),
             "нельзя сочетать"),
        ):
            with self.subTest(flags=flags):
                result = self.install(*flags)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(message, result.stderr)
                self.assertNotIn("systemd-run", self.calls)
                self.assertEqual((self.temp / "current-exclusions").read_text(),
                                 "192.0.2.2 # previous\n")

    def test_manage_exclusions_rejects_stale_draft_after_concurrent_edit(self):
        result = self.run_sandbox(r'''
            bash "$1"
            config=/etc/remnawave-ip-sync
            mkdir -p "$config" /etc/systemd/system
            printf 'REMNAWAVE_URL=https://panel.example.org\nIPSUM_LEVEL=4\n' > "$config/config.env"
            printf 'fixture-panel-token\n' > "$config/token"
            printf '192.0.2.2 # previous\n' > "$config/exclusions"
            printf 'systemd\n03:30\n' > "$config/schedule"
            mkfifo /run/in
            : > /run/out
            : > /run/err
            rw-banlist < /run/in > /run/out 2> /run/err &
            pid=$!
            exec 7>/run/in
            wait_for() {
                local i
                for ((i=0; i<100; i++)); do
                    if grep -qF "$1" /run/out; then return 0; fi
                    sleep 0.05
                done
                cat /run/out /run/err >&2
                return 1
            }
            wait_for 'Главное меню'
            printf '2\n3\n' >&7
            wait_for 'Записей в черновике: 1'
            printf '192.0.2.2 # previous\n198.51.100.9 # node\n' > "$config/exclusions"
            printf '2\n2001:db8::7\n6\n0\ny\n0\n0\n' >&7
            exec 7>&-
            wait "$pid"
            cp -- "$config/exclusions" "$FIXTURE/final-exclusions"
            cat /run/out
            cat /run/err >&2
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("исключения были изменены другим сеансом", result.stderr)
        self.assertEqual((self.temp / "final-exclusions").read_text(),
                         "192.0.2.2 # previous\n198.51.100.9 # node\n")
        self.assertNotIn("systemd-run", self.calls)
