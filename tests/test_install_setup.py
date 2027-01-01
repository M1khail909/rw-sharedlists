import os
import re
import shutil
import subprocess

from tests.install_harness import ROOT, InstallHarness


class InstallSetupTests(InstallHarness):
    def test_install_and_configure_reject_incomplete_manifest_before_publication(self):
        self.make_checkout()
        result = self.run_sandbox(r'''
            cd "$FIXTURE/upstream"
            sed -i '/"lib\/sync_feeds.py"/d' payload.json
            if bash install.sh; then exit 1; fi
            test ! -e /opt/rw-sharedlists
            bash "$1"
            app=/opt/rw-sharedlists
            cp payload.json "$app/setup/"
            mkdir -p /etc/systemd/system
            if bash "$app/setup/configure.sh" --non-interactive --url https://panel.example.org \
                --token-file - <<< fixture-panel-token; then exit 1; fi
            test ! -e "$app/sync_shared_lists.py"
            test ! -e /etc/remnawave-ip-sync
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr.count("некорректный файл payload.json"), 2)

    def test_bootstrap_only_installs_menu_files_without_contacting_systemd(self):
        result = self.run_sandbox(r'''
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
            ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Синхронизация ещё не настроена", result.stdout)
        self.assertEqual(self.calls, "")

    def test_local_install_refuses_symlinked_payload_directories(self):
        result = self.run_sandbox(r'''
                app=/opt/rw-sharedlists
                mkdir /run/unrelated
                for dir in "$app" "$app/setup" "$app/setup/systemd"; do
                    ln -s /run/unrelated "$dir"
                    if bash "$1"; then exit 1; fi
                    test -z "$(ls -A /run/unrelated)"
                    test ! -L /usr/local/bin/rw-banlist
                    rm "$dir"
                    mkdir "$dir"
                done
            ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_interrupted_local_reinstall_keeps_the_previous_payload(self):
        wrapper = self.temp / "install"
        wrapper.write_text(
            '#!/bin/bash\n'
            '/usr/bin/install "$@" || exit 1\n'
            'if [[ $* == *"/self_update.py "* ]]; then kill -TERM "$PPID"; fi\n'
        )
        wrapper.chmod(0o755)
        result = self.run_sandbox(r'''
                app=/opt/rw-sharedlists
                mkdir -p "$app/setup"
                echo previous > "$app/setup/configure.sh"
                status=0
                bash "$1" || status=$?
                test "$status" = 143
                grep -qx previous "$app/setup/configure.sh"
                test ! -e "$app/setup/self_update.py"
                test ! -L /usr/local/bin/rw-banlist
                rm "$FIXTURE/install"
                bash "$1"
                cmp "${1%/*}/configure.sh" "$app/setup/configure.sh"
            ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_bootstrap_leaves_existing_settings_units_and_live_script_untouched(self):
        result = self.run_sandbox(r'''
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
            ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.calls, "")

    def make_checkout(self, *, incomplete=False, symlink=False, tagged=False, legacy=False):
        git = shutil.which("git")
        if not git:
            self.skipTest("Git is required for bootstrap")
        upstream = self.temp / "upstream"
        if upstream.exists():
            shutil.rmtree(upstream)
        shutil.copytree(ROOT / "lib", upstream / "lib")
        shutil.copytree(ROOT / "systemd", upstream / "systemd")
        for name in ("install.sh", "rw-banlist", "configure.sh", "sync_shared_lists.py", "self_update.py", "payload.json"):
            shutil.copyfile(ROOT / name, upstream / name)
        git_env = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
                   "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "Fixture",
                   "GIT_COMMITTER_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "test@example.org",
                   "GIT_COMMITTER_EMAIL": "test@example.org"}

        def git_source(*args):
            return subprocess.check_output([git, "-C", str(upstream), *args], env=git_env)

        git_source("init", "-q", "--initial-branch=main")
        if legacy:
            # Pin the released source, including its original installer and updater.
            previous = "4aae8a6f3e4fb2654056be22ae2841b2258b7e21"
            if subprocess.run(
                [git, "-C", str(ROOT), "cat-file", "-e", previous], check=False, capture_output=True,
            ).returncode:
                self.skipTest("requires Git history containing v1.0.7")
            git_source("fetch", "-q", "--no-tags", str(ROOT), previous)
            git_source("update-ref", "refs/heads/main", previous)
            git_source("tag", "-am", "Release v1.0.7", "v1.0.7", previous)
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

    def test_local_install_snapshots_branch_and_nearest_stable_tag(self):
        self.make_checkout(tagged=True)
        result = self.run_sandbox(r'''
                cd "$FIXTURE/upstream"
                git checkout -qb kikil/cli-redesign
                status=/opt/rw-sharedlists/setup/self_update.py
                bash install.sh
                git checkout -q main
                printf '3\n0\n0\n' | rw-banlist
                test "$(python3 "$status" --status)" = v1.10.0-kikil/cli-redesign
                bash install.sh
                test "$(python3 "$status" --status)" = local
                git checkout -qb feature/older v1.2.0
                bash install.sh
                test "$(python3 "$status" --status)" = v1.2.0-feature/older
                git checkout -qb feature/no-tags
                git tag -d v1.2.0 v1.10.0
                bash install.sh
                test "$(python3 "$status" --status)" = local-feature/no-tags
            ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("rw-banlist  v1.10.0-kikil/cli-redesign", result.stdout)
        self.assertIn("Версия: v1.10.0-kikil/cli-redesign", result.stdout)

    def install_from_github(self, *, incomplete=False, symlink=False, interactive=False, tagged=False):
        self.make_checkout(incomplete=incomplete, symlink=symlink, tagged=tagged)

        self.mock_github()
        return self.run_github_bootstrap(interactive, tagged)

    def mock_github(self):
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

    def run_github_bootstrap(self, interactive, tagged):
        script = r'''
            export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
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
                for file in payload.json configure.sh sync_shared_lists.py self_update.py \
                    lib/ui.sh lib/config_tool.py lib/menu_actions.sh \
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
        '''
        env = {"INSTALL_SCRIPT": str(ROOT / "install.sh"),
               "EXPECTED_REF": "v1.10.0^{commit}" if tagged else "refs/heads/main"}
        dialogue = [("Пункт (0–3):", "0")] if interactive else None
        return self.run_sandbox(script, env=env, dialogue=dialogue)

    def test_migrate_real_v107_installation_to_modular_v2(self):
        self.make_checkout(legacy=True)
        self.mock_github()
        result = self.run_sandbox(r'''
            export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null
            cd "$FIXTURE/upstream"
            app=/opt/rw-sharedlists
            config=/etc/remnawave-ip-sync
            units=/etc/systemd/system
            updater="$app/setup/self_update.py"
            next=$(git rev-parse HEAD)
            git update-ref refs/heads/main 'v1.0.7^{commit}'
            git show HEAD:install.sh > "$FIXTURE/install-v1.sh"
            bash "$FIXTURE/install-v1.sh" --clone
            test "$(python3 -I "$updater" --status)" = v1.0.7
            test ! -e "$app/setup/lib"
            mkdir -p "$config" "$app/systemd" "$units/remnawave-ip-sync.service.d" /etc/cron.d
            cp "$app/setup/sync_shared_lists.py" "$app/"
            cp "$app/setup/systemd/first-run.sh" "$app/systemd/"
            cp "$app/setup/systemd/"*.{service,timer} "$units/"
            printf 'REMNAWAVE_URL=https://panel.example.org\nIPSUM_LEVEL=4\n' > "$config/config.env"
            printf 'fixture-panel-token\n' > "$config/token"
            printf 'fixture-caddy-key\n' > "$config/caddy-api-key"
            printf '192.0.2.17\n' > "$config/exclusions"
            printf 'cron\n03:30\n' > "$config/schedule"
            printf '30 3 * * * root systemctl start remnawave-ip-sync.service\n' > /etc/cron.d/remnawave-ip-sync
            printf '[Service]\n' > "$units/remnawave-ip-sync.service.d/10-caddy-auth.conf"
            sha256sum "$config/"* /etc/cron.d/* "$units/"*.service.d/* > /run/config.before
            git update-ref refs/heads/main "$next"
            git tag v2.0.0 "$next"
            # Even the original updater must leave the installation on v1.
            python3 -I "$updater"
            test "$(python3 -I "$updater" --status)" = v1.0.7
            # Failed unit verification must leave a usable v1 installation.
            touch "$FIXTURE/fail-verify"
            if bash "$1" --migrate-v2; then exit 91; fi
            test "$(python3 -I "$updater" --status)" = v1.0.7
            sha256sum --check /run/config.before
            python3 -I "$app/sync_shared_lists.py" --help >/dev/null
            rm "$FIXTURE/fail-verify"
            bash "$1" --migrate-v2
            test "$(python3 -I "$updater" --status)" = v2.0.0
            test "$(git --git-dir "$app/repo.git" rev-parse refs/rw-banlist/installed)" = "$next"
            sha256sum --check /run/config.before
            cmp systemd/remnawave-ip-sync.service "$units/remnawave-ip-sync.service"
            for base in "$app" "$app/setup"; do
                python3 -I "$base/sync_shared_lists.py" --help >/dev/null
                cmp lib/ui.sh "$base/lib/ui.sh"
            done
            bash "$app/setup/configure.sh" --show-config
            printf '0\n' | rw-banlist
            python3 -I "$updater"
        ''', timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("v1.0.7 → v2.0.0", result.stdout)
        self.assertIn("systemctl daemon-reload", self.calls)
        self.assertNotRegex(self.calls, r"systemctl (start|stop|disable|enable)|systemd-run ")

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

    def batch_setup(self, *flags, caddy=False, dry_status=0, defaults=True):
        (self.temp / "token").write_text("fixture-panel-token\n")
        (self.temp / "key").write_text("fixture-caddy-key\n")
        (self.temp / "empty").write_text("  \n")
        (self.temp / "invalid").write_text("192.0.2.1/24\n")
        (self.temp / "exclude").write_text("192.0.2.17 # panel")
        if defaults:
            if "--url" not in flags:
                flags = ("--url", "https://panel.example.org", *flags)
            if "--token-file" not in flags:
                flags = ("--token-file", "token", *flags)
        return self.run_sandbox(r'''
            mkdir -p /etc/systemd/system /etc/cron.d
            bash "$1"
            shift
            cd "$FIXTURE"
            if ( : </dev/tty ) 2>/dev/null; then exit 97; fi
            setup=/opt/rw-sharedlists/setup/configure.sh
            config=/etc/remnawave-ip-sync
            status=0
            bash "$setup" --non-interactive "$@" < token || status=$?
            if compgen -G '/run/remnawave-ip-sync.????????' >/dev/null; then exit 99; fi
            if (( status )) || [[ " $* " == *' --check-only '* ]]; then
                [[ ! -e $config && ! -e queued &&
                   ! -e /etc/systemd/system/remnawave-ip-sync.service &&
                   ! -e /opt/rw-sharedlists/sync_shared_lists.py ]] || exit 96
                exit "$status"
            fi
            cp "$config/config.env" "$config/schedule" "$config/exclusions" .
            cmp "$config/token" staged-token
            test "$(stat -c '%a' "$config/token")" = 600
            if [[ $EXPECT_CADDY == 1 ]]; then
                cmp "$config/caddy-api-key" staged-caddy-key
                test -f /etc/systemd/system/remnawave-ip-sync.service.d/10-caddy-auth.conf
            else
                test ! -e "$config/caddy-api-key"
            fi
            bash "$setup" --show-config
            if bash "$setup" --non-interactive "$@" < token; then exit 98; fi
            if [[ -f queued ]]; then
                mapfile -d '' -t job < queued
                "${job[@]}"
            fi
            if [[ -f /etc/cron.d/remnawave-ip-sync ]]; then
                cp /etc/cron.d/remnawave-ip-sync cron
            fi
        ''', *flags, env={"CRON_ACTIVE": "1", "EXPECT_CADDY": str(int(caddy)),
                          "DRY_STATUS": str(dry_status)})

    def test_batch_setup_without_tty_defaults_to_timer(self):
        result = self.batch_setup("--token-file", "-")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("настройки уже существуют", result.stderr)
        self.assertEqual(self.calls.count("systemd-run --wait"), 1)
        self.assertNotIn("remnawave-caddy-api-key", self.calls)
        self.assertEqual((self.temp / "config.env").read_text(),
                         "REMNAWAVE_URL=https://panel.example.org\nIPSUM_LEVEL=3\n")
        self.assert_call_order("systemd-run --wait", "daemon-reload", "systemd-run --unit=",
                               "systemctl start remnawave-ip-sync.service", "enable --now")

    def test_batch_setup_caddy_cron_and_exclusions(self):
        result = self.batch_setup("--caddy-key-file", "key", "--scheduler", "cron",
                                  "--cron-time", "06:15", "--ipsum-level", "8",
                                  "--blocklist-de-ssh", "on", "--exclusions-file", "exclude",
                                  "--exclude", "2001:db8::/64", "--exclude", "192.0.2.18", caddy=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.temp / "config.env").read_text(),
                         "REMNAWAVE_URL=https://panel.example.org\nIPSUM_LEVEL=8\nBLOCKLIST_DE_SSH=on\n")
        for name in ("exclusions", "staged-exclusions"):
            self.assertEqual((self.temp / name).read_text(),
                             "192.0.2.17 # panel\n2001:db8::/64\n192.0.2.18\n")
        self.assertIn("15 6 * * * root systemctl start", (self.temp / "cron").read_text())
        self.assertNotIn("enable --now", self.calls)

    def test_batch_setup_manual_sync_once(self):
        result = self.batch_setup("--scheduler", "manual")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Планировщик: ручной запуск", result.stdout)
        self.assertIn("systemctl start remnawave-ip-sync.service", self.calls)
        self.assertNotIn("enable --now", self.calls)
        self.assertFalse((self.temp / "cron").exists())

    def test_batch_setup_deferred(self):
        result = self.batch_setup("--skip-first-sync")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.temp / "schedule").read_text(), "systemd\n03:30\n")
        self.assert_call_order("systemd-run --wait", "systemd-analyze verify", "daemon-reload")
        self.assertNotIn("systemd-run --unit=", self.calls)
        self.assertNotIn("enable --now", self.calls)

    def test_batch_setup_preflight_without_publication(self):
        for status, flags in ((1, ()), (0, ("--check-only",))):
            with self.subTest(status=status):
                result = self.batch_setup(*flags, dry_status=status)
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertIn("systemd-run --wait", self.calls)
                self.assertNotIn("daemon-reload", self.calls)

    def test_batch_setup_requires_url_and_token(self):
        for flags in (("--url", "https://panel.example.org"), ("--token-file", "token")):
            with self.subTest(flags=flags):
                result = self.batch_setup(*flags, defaults=False)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("--url и --token-file", result.stderr)
                self.assertNotIn("systemd-run", self.calls)

    def test_batch_setup_invalid_inputs_before_preflight(self):
        for flags, message in (
            (("--url", "https://panel.example.org/api"), "REMNAWAVE_URL"),
            (("--url", "https://user@panel.example.org"), "REMNAWAVE_URL"),
            (("--token-file", "missing"), "Токен"), (("--token-file", "empty"), "--token-file"),
            (("--caddy-key-file", "empty"), "--caddy-key-file"),
            (("--exclusions-file", "invalid"), "исключений"), (("--exclude", "bad"), "--exclude"),
            (("--ipsum-level", "9"), "IPsum"), (("--blocklist-de-ssh", "yes"), "on или off"),
            (("--scheduler", "other"), "--scheduler"), (("--cron-time", "24:00"), "--cron-time"),
            (("--cron-time", "12:00"), "--scheduler cron"), (("--rotate-token",), "смена"),
        ):
            with self.subTest(flags=flags):
                result = self.batch_setup(*flags)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertNotIn("systemd-run", self.calls)

    def fresh_setup(self, *, cron=False, caddy=False, dry_status=0, ssh=False, rich=False, invalid_entry=False):
        dialogue = [
            ("Пункт (0–3):", "1"),
            ("Расписание [1]:", "2" if cron else ""),
        ]
        if cron:
            dialogue.append(("Время сервера (ЧЧ:ММ) [03:30]:", "06:15"))
        dialogue.extend([
            ("Esc отмена", "\x1b[C" * 2) if rich else ("Уровень IPsum (1–8) [3]:", "5" if cron else ""),
            ("blocklist.de SSH за 48 часов?", "y" if ssh else ""),
            ("(X-Api-Key)?", "y" if caddy else ""),
        ])
        if invalid_entry:
            dialogue.append(("Адрес или подсеть:", "192.0.2.1/24"))
        dialogue.extend([
            ("Адрес или подсеть:", "192.0.2.17 # panel"),
            ("Адрес или подсеть:", "2001:db8::/64 # nodes"),
            ("Адрес или подсеть:", ""),
            ("Адрес панели (HTTPS, без /api и секретного пути входа):", "https://panel.example.org"),
            ("Токен Remnawave API (ввод скрыт):", "fixture-panel-token"),
        ])
        if caddy:
            dialogue.append(("Ключ Caddy Auth Portal (ввод скрыт):", "fixture-caddy-key"))
        dialogue.extend([
            ("Пункт (0–3):" if dry_status else "Пункт (0–5):", "0"),
        ])
        env = {
            "EXPECT_CADDY": str(int(caddy)), "CRON_ACTIVE": str(int(cron)),
            "DRY_STATUS": str(dry_status),
        }
        return self.run_sandbox(r'''
            mkdir -p /etc/systemd/system /etc/cron.d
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
        ''', env=env, dialogue=dialogue, rich=rich)

    def test_fresh_menu_checks_credentials_and_activates_selected_cron_after_sync(self):
        result = self.fresh_setup(cron=True, caddy=True, ssh=True, rich=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((self.temp / "config.env").read_text(),
                         "REMNAWAVE_URL=https://panel.example.org\nIPSUM_LEVEL=5\nBLOCKLIST_DE_SSH=on\n")
        self.assertEqual((self.temp / "exclusions").read_text(),
                         "192.0.2.17 # panel\n2001:db8::/64 # nodes\n")
        self.assertEqual((self.temp / "exclusions").read_text(),
                         (self.temp / "staged-exclusions").read_text())
        self.assertEqual((self.temp / "schedule").read_text(), "cron\n06:15\n")
        self.assertIn("15 6 * * * root systemctl start remnawave-ip-sync.service",
                      (self.temp / "cron").read_text())
        self.assert_call_order(
            "systemd-run --wait", "daemon-reload",
            "systemd-run --unit=remnawave-ip-sync-first-run.service", "menu-exited",
            "systemctl start remnawave-ip-sync.service",
        )
        self.assertNotIn("enable --now", self.calls)

    def test_fresh_menu_defaults_to_ipsum_three_and_daily_timer(self):
        result = self.fresh_setup()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("IPSUM_LEVEL=3\n", (self.temp / "config.env").read_text())
        self.assertNotIn("BLOCKLIST_DE_SSH", (self.temp / "config.env").read_text())
        self.assertEqual((self.temp / "schedule").read_text(), "systemd\n03:30\n")
        self.assertIn("systemctl enable --now remnawave-ip-sync.timer", self.calls)
        self.assertNotIn("LoadCredential=remnawave-caddy-api-key", self.calls)

    def test_fresh_menu_returns_to_setup_without_publishing_after_failed_preflight(self):
        result = self.fresh_setup(dry_status=1)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("проверка не пройдена", result.stdout)
        self.assertIn("IPSUM_LEVEL=3\n", (self.temp / "staged-config.env").read_text())
        self.assertNotIn("daemon-reload", self.calls)
        self.assertNotIn("systemctl start", self.calls)

    def test_success_activates_timer_only_after_preflight_and_first_sync(self):
        result = self.install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Первый запуск передан systemd", result.stdout)
        self.assert_call_order(
            "systemd-run --wait", "systemd-analyze verify", "daemon-reload",
            "systemd-run --unit=remnawave-ip-sync-first-run.service", "installer-exited 0",
            "systemctl start remnawave-ip-sync.service", "systemctl enable --now remnawave-ip-sync.timer",
        )
        self.assertNotIn("remnawave-caddy-api-key", self.calls)

    def test_initial_setup_retries_invalid_exclusion_locally(self):
        result = self.fresh_setup(invalid_entry=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("неверное исключение", result.stdout)
        self.assertNotIn("192.0.2.1/24", (self.temp / "staged-exclusions").read_text())
        self.assertEqual(self.calls.count("systemd-run --wait"), 1)

    def test_cron_uses_the_same_service_after_first_sync_with_custom_time(self):
        result = self.install("--scheduler", "cron", "--cron-time", "08:05",
                              cron_active=True, caddy=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        cron = (self.temp / "cron-files").read_text()
        self.assertIn("remnawave-ip-sync 644\n", cron)
        self.assertIn("5 8 * * * root systemctl start remnawave-ip-sync.service\n", cron)
        self.assert_call_order(
            "systemd-run --wait", "systemctl stop remnawave-ip-sync.timer",
            "systemctl disable remnawave-ip-sync.timer", "installer-exited 0",
            "systemctl start remnawave-ip-sync.service",
        )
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

    def assert_publication_failed(self, result):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("IPSUM_LEVEL=7\n", (self.temp / "staged-config.env").read_text())
        self.assertIn("IPSUM_LEVEL=4\n", (self.temp / "current-config.env").read_text())
        self.assertNotIn("systemd-run --unit=remnawave-ip-sync-first-run", self.calls)

    def test_failed_copy_keeps_previous_configuration_and_cron(self):
        wrapper = self.temp / "install"
        wrapper.write_text(
            '#!/bin/bash\n'
            'if [[ $* == *"/private/exclusions "* ]]; then exit 1; fi\n'
            'exec /usr/bin/install "$@"\n'
        )
        wrapper.chmod(0o755)
        result = self.install("--scheduler", "systemd", "--ipsum-level", "7", previous_cron=True)
        self.assert_publication_failed(result)
        self.assertIn("previous job", (self.temp / "cron-files").read_text())
        self.assertNotIn("systemd-analyze verify", self.calls)

    def test_failed_verification_restores_previous_configuration_and_cron(self):
        (self.temp / "fail-verify").touch()
        result = self.install("--scheduler", "systemd", "--ipsum-level", "7", previous_cron=True)
        self.assert_publication_failed(result)
        self.assert_call_order("systemd-analyze verify", "systemctl daemon-reload")
        self.assertIn("previous job", (self.temp / "cron-files").read_text())

    def test_failed_verification_restores_enabled_and_active_timer(self):
        (self.temp / "fail-verify").touch()
        result = self.install("--ipsum-level", "7", previous_timer=True)
        self.assert_publication_failed(result)
        self.assert_call_order(
            "systemctl stop remnawave-ip-sync.timer", "systemctl disable remnawave-ip-sync.timer",
            "systemd-analyze verify", "systemctl daemon-reload",
        )
        self.assertTrue((self.temp / "timer-enabled").exists())
        self.assertTrue((self.temp / "timer-active").exists())

    def test_inactive_cron_leaves_previous_install_untouched(self):
        result = self.install("--scheduler", "cron", previous_cron=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("демон cron", result.stderr)
        self.assertIn("previous job", (self.temp / "cron-files").read_text())
        self.assertNotIn("systemd-run", self.calls)

    def test_upgrade_from_legacy_config_without_an_exclusions_file(self):
        result = self.install(missing_exclusions=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.temp / "installed-exclusions").read_text(), "")
        self.assertIn("IPSUM_LEVEL=4\n", (self.temp / "current-config.env").read_text())

    def test_missing_exclusions_in_new_config_do_not_get_reset_silently(self):
        result = self.install("--scheduler", "systemd", previous_cron=True,
                              missing_exclusions=True)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("файл сохранённых исключений отсутствует", result.stderr)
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
        self.assert_call_order("systemd-run", "systemctl stop")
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
        self.assertIn("проверка не пройдена", result.stderr)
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
        if name is None:
            self.fail(self.calls)
        self.assertIn(f"systemctl stop {name.group(1)}\n", self.calls)
        self.assertIn("systemctl stop remnawave-ip-sync-check-ABCDEFGH.service\n", self.calls)
        self.assertNotIn("systemctl stop remnawave-ip-sync.service", self.calls)
        self.assertNotIn("systemctl stop remnawave-ip-sync.timer", self.calls)
        self.assertNotIn("daemon-reload", self.calls)
        self.assertNotIn("enable --now", self.calls)
