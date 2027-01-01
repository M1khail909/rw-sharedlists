from __future__ import annotations

import errno
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import self_update as updater

MANIFEST = json.loads((Path(__file__).resolve().parents[1] / "payload.json").read_bytes())
PAYLOAD_PATHS = (
    "configure.sh",
    "self_update.py",
    "sync_shared_lists.py",
    "rw-banlist",
    "systemd/first-run.sh",
    "systemd/sync-history.py",
    "systemd/remnawave-ip-sync.service",
    "systemd/remnawave-ip-sync.timer",
    "systemd/remnawave-ip-sync-update.service",
    "systemd/remnawave-ip-sync-update.timer",
)
UNITS = (
    "remnawave-ip-sync.service",
    "remnawave-ip-sync.timer",
    "remnawave-ip-sync-update.service",
    "remnawave-ip-sync-update.timer",
)
INSTALLED = "refs/rw-banlist/installed"


def payload(version: str) -> dict[str, bytes]:
    bodies = {
        "configure.sh": "#!/bin/bash\n# configure {}\n",
        "self_update.py": "# updater {}\n",
        "sync_shared_lists.py": "# synchronizer {}\n",
        "rw-banlist": "#!/bin/bash\n# launcher {}\n",
        "systemd/first-run.sh": "#!/bin/bash\n# first run {}\n",
        "systemd/sync-history.py": "# history {}\n",
        "systemd/remnawave-ip-sync.service": "[Service]\n# main {}\n",
        "systemd/remnawave-ip-sync.timer": "[Timer]\n# main {}\n",
        "systemd/remnawave-ip-sync-update.service": "[Service]\n# update {}\n",
        "systemd/remnawave-ip-sync-update.timer": "[Timer]\n# update {}\n",
    }
    return {name: body.format(version).encode() for name, body in bodies.items()}


class GitSelfUpdateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "Fixture",
            "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
            "GIT_AUTHOR_DATE": "2026-01-02T03:04:05 +0000",
            "GIT_COMMITTER_DATE": "2026-01-02T03:04:05 +0000",
            "LC_ALL": "C",
        }
        self.upstream = self.root / "upstream"
        self.upstream.mkdir()
        self.git(self.upstream, "init", "-q", "-b", "main")

        self.app = self.root / "app"
        self.units = self.root / "units"
        self.units.mkdir()
        self.repo = self.app / "repo.git"
        self.lock = self.root / "install.lock"

        seed_commit = self.commit("1.0.0", "release 1.0.0", tag="v1.0.0")
        self.git(self.root, "clone", "-q", "--bare", str(self.upstream), str(self.repo))
        self.seed(seed_commit, "1.0.0")

    def git(self, cwd: Path, *args: str):
        result = subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
            cwd=cwd, env=self.env, capture_output=True, text=True, check=False,
        )
        if result.returncode:
            self.fail(f"git {' '.join(args)} failed: {result.stderr.strip()}")
        return result

    def commit(self, version, message, *, tag=None, extra=None, symlinks=None):
        files = payload(version)
        if extra and "payload.json" in extra:
            files.update({name: version.encode() for name in MANIFEST["setup"] if name.startswith("lib/")})
        files.update(extra or {})
        for name, content in files.items():
            path = self.upstream / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            path.chmod(0o755 if name == "rw-banlist" else 0o644)
        for name, target in (symlinks or {}).items():
            path = self.upstream / name
            path.unlink(missing_ok=True)
            path.symlink_to(target)
        self.git(self.upstream, "add", "-A")
        self.git(self.upstream, "commit", "-q", "-m", message)
        if tag:
            self.git(self.upstream, "tag", "-a", tag, "-m", message)
        return self.git(self.upstream, "rev-parse", "HEAD").stdout.strip()

    def seed(self, commit, version):
        (self.app / "setup" / "systemd").mkdir(parents=True, exist_ok=True)
        files = payload(version)
        for name, content in files.items():
            target = self.app / "setup" / name
            target.write_bytes(content)
            target.chmod(0o644)
        launcher = self.app / "rw-banlist"
        launcher.write_bytes(files["rw-banlist"])
        launcher.chmod(0o755)
        self.git(self.repo, "update-ref", INSTALLED, commit)

    def installed(self):
        return self.git(self.repo, "rev-parse", INSTALLED).stdout.strip()

    def tag_commit(self, tag):
        return self.git(self.upstream, "rev-parse", f"{tag}^{{commit}}").stdout.strip()

    def run_update(self, *args: str):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = updater.main(
                list(args), app=self.app, units=self.units, lock_path=self.lock
            )
        return code, stdout.getvalue(), stderr.getvalue()

    def assert_installed(self, version):
        files = payload(version)
        for name in PAYLOAD_PATHS:
            content = files[name]
            target = self.app / (
                "rw-banlist" if name == "rw-banlist" else Path("setup") / name
            )
            with self.subTest(file=name):
                self.assertEqual(target.read_bytes(), content)
                expected_mode = 0o755 if name == "rw-banlist" else 0o644
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), expected_mode)

    def test_installs_highest_canonical_stable_annotated_tag(self):
        self.commit("1.9.0", "release 1.9.0", tag="v1.9.0")
        self.commit(
            "1.10.0", "release 1.10.0", tag="v1.10.0",
            extra={"VERSION": b"9.9.9\n", "README.md": b"not part of the payload\n"},
        )
        self.commit("1.11.0", "release candidate", tag="v1.11.0-rc1")
        (self.upstream / "configure.sh").write_bytes(b"dirty working tree\n")

        code, output, error = self.run_update()

        self.assertEqual(code, 0, error)
        self.assertRegex(
            output,
            r"^Доступно обновление: v1\.0\.0 → v1\.10\.0\n"
            r"Изменения:\n"
            r"  - [0-9a-f]+ release 1\.9\.0\n"
            r"  - [0-9a-f]+ release 1\.10\.0\n"
            r"Установка обновления\.\.\.\n"
            r"Успешно обновлено: v1\.0\.0 → v1\.10\.0\n",
        )
        self.assert_installed("1.10.0")
        self.assertEqual(self.installed(), self.tag_commit("v1.10.0"))
        self.assertFalse((self.app / "setup" / "VERSION").exists())

    def test_same_major_upgrade_ignores_majors_and_never_downgrades(self):
        self.commit("1.2.0", "release 1.2.0", tag="v1.2.0")
        self.commit("2.0.0", "release 2.0.0", tag="v2.0.0")

        code, _, error = self.run_update()

        self.assertEqual(code, 0, error)
        self.assert_installed("1.2.0")
        self.assertEqual(self.installed(), self.tag_commit("v1.2.0"))

        self.commit("1.1.5", "older backport", tag="v1.1.5")
        code, output, error = self.run_update()

        self.assertEqual(code, 0, error)
        self.assertEqual(output.strip(), "Подходящих обновлений нет.")
        self.assert_installed("1.2.0")
        self.assertEqual(self.installed(), self.tag_commit("v1.2.0"))

    def test_manual_migration_selects_only_stable_v2_and_never_repeats(self):
        manifest = self.make_manifest(setup_extra=("lib/helper.py",))
        extra = {"payload.json": manifest, "lib/helper.py": b"helper"}
        self.commit("2.0.0", "v2", tag="v2.0.0", extra=extra)
        target = self.commit("2.1.0", "v2.1", tag="v2.1.0", extra=extra)
        self.commit("2.2.0", "candidate", tag="v2.2.0-rc.1")
        self.commit("3.0.0", "future", tag="v3.0.0")

        code, _, error = self.run_update("--migrate-v2")

        self.assertEqual(code, 0, error)
        self.assertEqual(self.installed(), target)
        self.assertEqual((self.app / "setup/lib/helper.py").read_bytes(), b"helper")
        self.assertFalse((self.app / "sync_shared_lists.py").exists())
        self.assertEqual(self.run_update("--migrate-v2")[0], 1)
        self.assertEqual(self.run_update()[0], 0)
        self.assertEqual(self.installed(), target)

    def test_manual_migration_requires_stable_v2_with_manifest(self):
        installed = self.installed()
        self.commit("2.0.0", "candidate", tag="v2.0.0-rc.1")
        self.assertEqual(self.run_update("--migrate-v2")[0], 1)
        self.commit("2.0.0", "missing manifest", tag="v2.0.0",
                    extra={"README.md": b"no manifest"})
        code, _, error = self.run_update("--migrate-v2")
        self.assertEqual(code, 1)
        self.assertIn("payload.json", error)
        self.assertEqual(self.installed(), installed)
        self.assert_installed("1.0.0")

    def test_untagged_install_accepts_descendant_tag_not_branch_head(self):
        untagged = self.commit("1.0.1", "untagged main commit")
        self.git(
            self.repo, "fetch", "-q", "--no-tags", "origin",
            "refs/heads/main:refs/remotes/origin/main",
        )
        self.git(self.repo, "update-ref", INSTALLED, untagged)

        self.commit("2.0.0", "Исправление\x1b[2J", tag="v2.0.0",
                    extra={"payload.json": self.make_manifest()})
        code, output, error = self.run_update()

        self.assertEqual(code, 0, error)
        self.assertIn(f"Успешно обновлено: {untagged[:12]} (без тега) → v2.0.0", output)
        self.assertIn("Исправление", output)
        self.assertNotIn("\x1b", output)
        self.assertNotIn("[2J", output)
        self.assert_installed("2.0.0")
        self.assertEqual(self.installed(), self.tag_commit("v2.0.0"))

        branch_head = self.commit("9.9.9", "unreleased branch head")
        code, _, error = self.run_update()

        self.assertEqual(code, 0, error)
        self.assert_installed("2.0.0")
        self.assertEqual(self.installed(), self.tag_commit("v2.0.0"))
        self.assertNotEqual(self.installed(), branch_head)

    def test_untagged_install_refuses_unrelated_tag(self):
        untagged = self.commit("1.0.1", "untagged main commit")
        self.git(
            self.repo, "fetch", "-q", "--no-tags", "origin",
            "refs/heads/main:refs/remotes/origin/main",
        )
        self.git(self.repo, "update-ref", INSTALLED, untagged)
        self.git(self.upstream, "checkout", "-q", "-b", "release", "v1.0.0")
        self.commit("2.0.0", "unrelated release", tag="v2.0.0")

        code, _, error = self.run_update()

        self.assertEqual(code, 0, error)
        self.assert_installed("1.0.0")
        self.assertEqual(self.installed(), untagged)

    def test_updates_stock_units_and_preserves_overrides_and_disabled_schedulers(self):
        old = payload("1.0.0")
        new = payload("1.1.0")
        service, timer, update_service, update_timer = UNITS
        (self.units / service).write_bytes(old[f"systemd/{service}"])
        (self.units / update_service).write_bytes(new[f"systemd/{update_service}"])
        (self.units / update_timer).write_bytes(old[f"systemd/{update_timer}"])
        dropin = self.units / f"{service}.d"
        dropin.mkdir()
        override = dropin / "local.conf"
        override.write_bytes(b"[Service]\n# local settings\n")
        self.commit("1.1.0", "release 1.1.0", tag="v1.1.0")

        def systemd(command, subcommand, *paths):
            if command == "systemd-analyze":
                self.assertEqual(subcommand, "verify")
                self.assertEqual([Path(path).name for path in paths], [service, update_timer])
                for path in map(Path, paths):
                    self.assertEqual(path.read_bytes(), new[f"systemd/{path.name}"])
                    self.assertEqual((self.units / path.name).read_bytes(), old[f"systemd/{path.name}"])
            else:
                self.assertEqual((command, subcommand, paths), ("systemctl", "daemon-reload", ()))
                self.assertEqual((self.units / service).read_bytes(), new[f"systemd/{service}"])
                self.assertEqual(self.installed(), self.tag_commit("v1.0.0"))

        with mock.patch.object(updater, "_systemd", side_effect=systemd) as run:
            code, _, error = self.run_update()

        self.assertEqual(code, 0, error)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(self.installed(), self.tag_commit("v1.1.0"))
        self.assertEqual((self.units / service).read_bytes(), new[f"systemd/{service}"])
        self.assertEqual((self.units / update_service).read_bytes(), new[f"systemd/{update_service}"])
        self.assertEqual((self.units / update_timer).read_bytes(), new[f"systemd/{update_timer}"])
        self.assertFalse((self.units / "timers.target.wants").exists())
        self.assertFalse((self.units / timer).exists())
        self.assertEqual(override.read_bytes(), b"[Service]\n# local settings\n")

    def test_invalid_unit_is_rejected_before_publication(self):
        service = self.units / UNITS[0]
        old = payload("1.0.0")[f"systemd/{service.name}"]
        service.write_bytes(old)
        self.commit("1.1.0", "release 1.1.0", tag="v1.1.0")

        with mock.patch.object(updater, "_systemd", side_effect=updater.UpdateError("invalid unit")) as run:
            code, _, error = self.run_update()

        self.assertEqual(code, 1)
        self.assertIn("invalid unit", error)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[:2], ("systemd-analyze", "verify"))
        self.assertEqual(service.read_bytes(), old)
        self.assert_installed("1.0.0")
        self.assertEqual(self.installed(), self.tag_commit("v1.0.0"))

    def test_failed_daemon_reload_rolls_back_units_and_payload(self):
        service = self.units / UNITS[0]
        old = payload("1.0.0")[f"systemd/{service.name}"]
        service.write_bytes(old)
        self.commit("1.1.0", "release 1.1.0", tag="v1.1.0")

        def systemd(command, _subcommand, *_paths):
            if command == "systemctl" and service.read_bytes() != old:
                raise updater.UpdateError("reload failure")

        with mock.patch.object(updater, "_systemd", side_effect=systemd) as run:
            code, _, error = self.run_update()

        self.assertEqual(code, 1)
        self.assertIn("reload failure", error)
        self.assertEqual(run.call_args_list[1:], [mock.call("systemctl", "daemon-reload")] * 2)
        self.assertEqual(service.read_bytes(), old)
        self.assert_installed("1.0.0")
        self.assertEqual(self.installed(), self.tag_commit("v1.0.0"))

    def test_incompatible_existing_unit_refuses_the_update(self):
        old = payload("1.0.0")
        self.commit("1.1.0", "release 1.1.0", tag="v1.1.0")
        installed = self.installed()

        for conflict in UNITS:
            with self.subTest(unit=conflict):
                units = {self.units / name: old[f"systemd/{name}"] for name in UNITS}
                units[self.units / conflict] = b"locally managed unit\n"
                for path, content in units.items():
                    path.write_bytes(content)

                with mock.patch.object(
                    updater, "_systemd", side_effect=AssertionError("unexpected systemd call")
                ):
                    code, _, error = self.run_update()

                self.assertEqual(code, 1)
                self.assertIn(conflict, error)
                for path, content in units.items():
                    self.assertEqual(path.read_bytes(), content)
                self.assert_installed("1.0.0")
                self.assertEqual(self.installed(), installed)

    def test_live_files_are_replaced_together(self):
        live_sync = self.app / "sync_shared_lists.py"
        live_sync.write_bytes(b"old synchronizer\n")
        live_sync.chmod(0o600)
        (self.app / "systemd").mkdir()
        live_first = self.app / "systemd" / "first-run.sh"
        live_first.write_bytes(b"old first run\n")
        live_first.chmod(0o700)
        unrelated = self.app / "systemd" / "unrelated"
        unrelated.write_bytes(b"keep me\n")
        self.commit("1.1.0", "release 1.1.0", tag="v1.1.0")

        code, _, error = self.run_update()

        self.assertEqual(code, 0, error)
        self.assert_installed("1.1.0")
        files = payload("1.1.0")
        self.assertEqual(live_sync.read_bytes(), files["sync_shared_lists.py"])
        self.assertEqual(live_first.read_bytes(), files["systemd/first-run.sh"])
        self.assertEqual(stat.S_IMODE(live_sync.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(live_first.stat().st_mode), 0o644)
        self.assertEqual(unrelated.read_bytes(), b"keep me\n")

    def test_partial_live_installation_is_refused(self):
        live_sync = self.app / "sync_shared_lists.py"
        live_sync.write_bytes(b"old synchronizer\n")
        self.commit("1.1.0", "release 1.1.0", tag="v1.1.0")

        code, _, error = self.run_update()

        self.assertEqual(code, 1)
        self.assertTrue(error)
        self.assertEqual(live_sync.read_bytes(), b"old synchronizer\n")
        self.assertFalse((self.app / "systemd").exists())
        self.assert_installed("1.0.0")
        self.assertEqual(self.installed(), self.tag_commit("v1.0.0"))

    def test_failed_publication_rolls_back_files_and_keeps_installed_ref(self):
        live_sync = self.app / "sync_shared_lists.py"
        live_sync.write_bytes(b"old synchronizer\n")
        (self.app / "systemd").mkdir()
        live_first = self.app / "systemd" / "first-run.sh"
        live_first.write_bytes(b"old first run\n")
        self.commit("1.1.0", "release 1.1.0", tag="v1.1.0")

        launcher = self.app / "rw-banlist"
        real_replace = os.replace

        def fail_at_launcher(source, destination):
            if Path(destination) == launcher:
                raise OSError(errno.EIO, "fixture failure")
            return real_replace(source, destination)

        with mock.patch.object(updater.os, "replace", side_effect=fail_at_launcher):
            code, output, error = self.run_update()

        self.assertEqual(code, 1)
        self.assertIn("Установка обновления...", output)
        self.assertNotIn("Успешно обновлено", output)
        self.assertTrue(error)
        self.assert_installed("1.0.0")
        self.assertEqual(self.installed(), self.tag_commit("v1.0.0"))
        self.assertEqual(live_sync.read_bytes(), b"old synchronizer\n")
        self.assertEqual(live_first.read_bytes(), b"old first run\n")

    def test_symlinked_payload_blob_is_refused(self):
        self.commit(
            "1.1.0", "release 1.1.0", tag="v1.1.0",
            symlinks={"systemd/sync-history.py": "self_update.py"},
        )

        code, _, error = self.run_update()

        self.assertEqual(code, 1)
        self.assertTrue(error)
        self.assert_installed("1.0.0")
        self.assertEqual(self.installed(), self.tag_commit("v1.0.0"))

    def test_help_is_available_offline(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = updater.main(
                ["--help"], app=self.root / "missing", units=self.units, lock_path=self.lock
            )

        self.assertEqual(code, 0)
        self.assertIn("Использование:", stdout.getvalue())
        self.assertIn("--status", stdout.getvalue())
        self.assertIn("--manifest-files", stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")

    def test_withdrawn_tag_after_failed_publish_is_not_selected(self):
        self.commit("1.1.0", "broken release 1.1.0", tag="v1.1.0")
        launcher = self.app / "rw-banlist"
        real_replace = os.replace

        def fail_at_launcher(source, destination):
            if Path(destination) == launcher:
                raise OSError(errno.EIO, "fixture failure")
            return real_replace(source, destination)

        with mock.patch.object(updater.os, "replace", side_effect=fail_at_launcher):
            code, _, _ = self.run_update()
        self.assertEqual(code, 1)
        self.assert_installed("1.0.0")

        self.git(self.upstream, "tag", "-d", "v1.1.0")
        code, output, error = self.run_update()
        self.assertEqual(code, 0, error)
        self.assertEqual(output.strip(), "Подходящих обновлений нет.")
        self.assert_installed("1.0.0")
        self.assertEqual(self.installed(), self.tag_commit("v1.0.0"))

        self.commit("1.0.1", "hotfix 1.0.1", tag="v1.0.1")
        code, output, error = self.run_update()
        self.assertEqual(code, 0, error)
        self.assertIn("Успешно обновлено: v1.0.0 → v1.0.1", output)
        self.assert_installed("1.0.1")
        self.assertEqual(self.installed(), self.tag_commit("v1.0.1"))

    def test_withdrawn_installed_tag_preserves_version_and_same_major_guard(self):
        installed_commit = self.commit("1.1.0", "release 1.1.0", tag="v1.1.0")
        code, _, error = self.run_update()
        self.assertEqual(code, 0, error)
        self.assertEqual(self.installed(), installed_commit)

        self.git(self.upstream, "tag", "-d", "v1.1.0")
        self.commit("2.0.0", "release 2.0.0", tag="v2.0.0")

        code, output, error = self.run_update()
        self.assertEqual(code, 0, error)
        self.assertEqual(output.strip(), "Подходящих обновлений нет.")
        self.assert_installed("1.1.0")
        self.assertEqual(self.installed(), installed_commit)

        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status_code = updater.main(["--status"], app=self.app)
        self.assertEqual(status_code, 0)
        self.assertEqual(stdout.getvalue(), "v1.1.0\n")
        self.assertEqual(stderr.getvalue(), "")

    def test_print_changelog_strips_ansi_escape_sequences(self):
        self.commit(
            "1.1.0",
            "Fix \x1b[2J\x1b[31mred\x1b[0m \x1b]0;evil-title\x07"
            "\x1b]8;;https://evil.invalid\x1b\\link\x1b]8;;\x1b\\ \x1bcpure",
            tag="v1.1.0",
        )

        code, output, error = self.run_update()

        self.assertEqual(code, 0, error)
        self.assertNotIn("\x1b", output)
        self.assertNotIn("\x07", output)
        self.assertNotIn("[2J", output)
        self.assertNotIn("[31m", output)
        self.assertNotIn("[0m", output)
        self.assertNotIn("evil-title", output)
        self.assertNotIn("evil.invalid", output)
        self.assertIn("Fix red link pure", output)

    def test_status_keeps_a_machine_readable_stdout(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = updater.main(["--status"], app=self.app)

        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue(), "v1.0.0\n")
        self.assertEqual(stderr.getvalue(), "")

    def make_manifest(
        self,
        *,
        setup_extra: tuple[str, ...] = (),
        live_extra: tuple[str, ...] = (),
        setup: list[str] | None = None,
        live: list[str] | None = None,
        launcher: str = "rw-banlist",
    ) -> bytes:
        base_setup = [*MANIFEST["setup"], *setup_extra]
        base_live = [*MANIFEST["live"], *live_extra]
        data = {
            "launcher": launcher,
            "setup": base_setup if setup is None else setup,
            "live": base_live if live is None else live,
        }
        return (json.dumps(data, indent=2) + "\n").encode("utf-8")

    def test_manifest_deploys_nested_setup_and_live_files(self):
        live_sync = self.app / "sync_shared_lists.py"
        live_sync.write_bytes(b"old synchronizer\n")
        (self.app / "systemd").mkdir()
        live_first = self.app / "systemd" / "first-run.sh"
        live_first.write_bytes(b"old first run\n")
        manifest = self.make_manifest(setup_extra=("lib/helper.py",), live_extra=("lib/helper.py",))
        helper = b"VALUE = '1.1.0'\n"
        self.commit(
            "1.1.0",
            "release 1.1.0 with manifest",
            tag="v1.1.0",
            extra={"payload.json": manifest, "lib/helper.py": helper},
        )

        code, _, error = self.run_update()

        self.assertEqual(code, 0, error)
        self.assert_installed("1.1.0")
        self.assertEqual(self.installed(), self.tag_commit("v1.1.0"))
        self.assertEqual((self.app / "setup" / "payload.json").read_bytes(), manifest)
        setup_helper = self.app / "setup" / "lib" / "helper.py"
        live_helper = self.app / "lib" / "helper.py"
        self.assertEqual(setup_helper.read_bytes(), helper)
        self.assertEqual(live_helper.read_bytes(), helper)
        self.assertEqual(stat.S_IMODE(setup_helper.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(live_helper.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE((self.app / "setup" / "lib").stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE((self.app / "lib").stat().st_mode), 0o755)

    def test_manifest_skips_live_nested_files_when_live_not_installed(self):
        manifest = self.make_manifest(setup_extra=("lib/helper.py",), live_extra=("lib/helper.py",))
        helper = b"VALUE = '1.1.0'\n"
        self.commit(
            "1.1.0",
            "release 1.1.0 with manifest",
            tag="v1.1.0",
            extra={"payload.json": manifest, "lib/helper.py": helper},
        )

        code, _, error = self.run_update()

        self.assertEqual(code, 0, error)
        self.assertEqual((self.app / "setup" / "lib" / "helper.py").read_bytes(), helper)
        self.assertFalse((self.app / "lib").exists())

    def test_manifest_rolls_back_new_nested_files_on_publish_failure(self):
        live_sync = self.app / "sync_shared_lists.py"
        live_sync.write_bytes(b"old synchronizer\n")
        (self.app / "systemd").mkdir()
        live_first = self.app / "systemd" / "first-run.sh"
        live_first.write_bytes(b"old first run\n")
        manifest = self.make_manifest(setup_extra=("lib/helper.py",), live_extra=("lib/helper.py",))
        self.commit(
            "1.1.0",
            "release 1.1.0 with manifest",
            tag="v1.1.0",
            extra={"payload.json": manifest, "lib/helper.py": b"VALUE = '1.1.0'\n"},
        )

        launcher = self.app / "rw-banlist"
        real_replace = os.replace

        def fail_at_launcher(source, destination):
            if Path(destination) == launcher:
                raise OSError(errno.EIO, "fixture failure")
            return real_replace(source, destination)

        with mock.patch.object(updater.os, "replace", side_effect=fail_at_launcher):
            code, _, error = self.run_update()

        self.assertEqual(code, 1)
        self.assertTrue(error)
        self.assert_installed("1.0.0")
        self.assertEqual(self.installed(), self.tag_commit("v1.0.0"))
        self.assertEqual(live_sync.read_bytes(), b"old synchronizer\n")
        self.assertEqual(live_first.read_bytes(), b"old first run\n")
        self.assertFalse((self.app / "setup" / "payload.json").exists())
        self.assertFalse((self.app / "setup" / "lib" / "helper.py").exists())
        self.assertFalse((self.app / "lib" / "helper.py").exists())

    def test_v2_patch_without_manifest_preserves_installed_version_and_libraries(self):
        for name in ("sync_shared_lists.py", "systemd/first-run.sh"):
            path = self.app / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(payload("1.0.0")[name])
        installed = self.commit("2.0.0", "v2", tag="v2.0.0", extra={"payload.json": self.make_manifest()})
        self.assertEqual(self.run_update("--migrate-v2")[0], 0)
        (self.upstream / "payload.json").unlink()
        self.commit("2.0.1", "missing manifest", tag="v2.0.1")

        code, _, error = self.run_update()

        self.assertEqual(code, 1)
        self.assertIn("payload.json", error)
        self.assertEqual(self.installed(), installed)
        self.assert_installed("2.0.0")
        self.assertEqual((self.app / "lib/sync_feeds.py").read_bytes(), b"2.0.0")

    def test_bootstrap_without_manifest_requires_v1_tag(self):
        self.git(self.upstream, "tag", "-d", "v1.0.0")
        fresh = self.root / "fresh.git"
        self.repo.rename(fresh)
        for tag in (None, "v0.1.0", "v2.0.0", "v3.0.0"):
            with self.subTest(tag=tag):
                if tag:
                    self.git(self.upstream, "tag", tag)
                code, _, error = self.run_update("--bootstrap", str(fresh))
                self.assertEqual(code, 1)
                self.assertIn("payload.json", error)
                self.assertFalse(self.repo.exists())
                self.assert_installed("1.0.0")

    def test_manifest_requires_runtime_libraries(self):
        installed = self.installed()
        for index, (field, library) in enumerate((
            ("setup", "lib/menu_actions.sh"), ("setup", "lib/config_tool.py"),
            ("live", "lib/sync_feeds.py"), ("live", "lib/sync_ui.py"), ("live", "lib/ui.sh"),
        ), 1):
            with self.subTest(library=library):
                manifest = json.loads(self.make_manifest())
                manifest[field].remove(library)
                self.commit(f"1.{index}.0", "missing library", tag=f"v1.{index}.0",
                            extra={"payload.json": json.dumps(manifest).encode()})
                code, _, error = self.run_update()
                self.assertEqual(code, 1)
                self.assertIn(library, error)
                self.assertEqual(self.installed(), installed)
                self.assert_installed("1.0.0")

    def test_manifest_files_prints_only_validated_paths_in_order(self):
        path = self.root / "payload.json"
        path.write_bytes(self.make_manifest(setup_extra=("foo", "foo-bar/child")))
        for field in ("setup", "live"):
            with self.subTest(field=field):
                code, output, error = self.run_update("--manifest-files", field, str(path))
                self.assertEqual(code, 0, error)
                self.assertEqual(output.splitlines(), json.loads(path.read_bytes())[field])

        path.write_bytes(self.make_manifest(setup_extra=("foo/bar", "foo")))
        code, output, error = self.run_update("--manifest-files", "live", str(path))
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertIn("payload.json", error)

    def test_manifest_rejects_overlapping_destinations(self):
        installed = self.installed()
        for index, name in enumerate(("setup/configure.sh", "rw-banlist", "setup/lib",
                                      "setup/self_update.py/child", "repo.git/config", "setup/local.version"), 1):
            with self.subTest(name=name):
                manifest = self.make_manifest(setup_extra=(name,), live_extra=(name,))
                extra = {"payload.json": manifest}
                if name != "rw-banlist":
                    extra[name] = b"collision"
                self.commit(f"1.{index}.0", "collision", tag=f"v1.{index}.0", extra=extra)
                code, _, error = self.run_update()
                self.assertEqual(code, 1)
                self.assertIn("payload.json", error)
                self.assertEqual(self.installed(), installed)
                self.assert_installed("1.0.0")
                self.assertFalse((self.app / "setup/lib").exists())

    def test_legacy_tag_without_manifest_updates_via_fallback(self):
        self.commit("1.1.0", "legacy release without manifest", tag="v1.1.0")

        code, _, error = self.run_update()

        self.assertEqual(code, 0, error)
        self.assert_installed("1.1.0")
        self.assertEqual(self.installed(), self.tag_commit("v1.1.0"))
        self.assertFalse((self.app / "setup" / "payload.json").exists())

    def test_malformed_or_unsafe_manifest_is_rejected_before_disk_mutation(self):
        installed = self.installed()
        full_setup = MANIFEST["setup"]
        cases = (
            (
                "path_traversal",
                self.make_manifest(setup_extra=("../x",)),
                None,
            ),
            (
                "missing_required_unit",
                self.make_manifest(setup=[p for p in full_setup if p != "systemd/remnawave-ip-sync-update.timer"]),
                None,
            ),
            (
                "empty_live",
                self.make_manifest(live=[]),
                None,
            ),
            (
                "incomplete_live",
                self.make_manifest(live=["sync_shared_lists.py"]),
                None,
            ),
            (
                "live_not_subset_of_setup",
                self.make_manifest(live_extra=("lib/only_live.py",)),
                None,
            ),
            (
                "invalid_json",
                b"{not-valid-json\n",
                None,
            ),
            (
                "symlink_manifest",
                None,
                {"payload.json": "configure.sh"},
            ),
        )
        for index, (case_name, manifest_data, symlinks) in enumerate(cases, 1):
            with self.subTest(case=case_name):
                tag = f"v1.{index}.0"
                extra = {"payload.json": manifest_data} if manifest_data is not None else None
                self.commit(f"1.{index}.0", f"bad manifest {case_name}", tag=tag, extra=extra, symlinks=symlinks)
                code, _, error = self.run_update()
                self.assertEqual(code, 1)
                self.assertTrue(error)
                self.assert_installed("1.0.0")
                self.assertEqual(self.installed(), installed)
                self.assertFalse((self.app / "setup" / "payload.json").exists())
                self.assertFalse((self.app / "setup" / "lib").exists())
                self.git(self.upstream, "tag", "-d", tag)


if __name__ == "__main__":
    unittest.main()
