"""Unit tests for lib/config_tool.py."""

from __future__ import annotations

import io
import stat
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "lib") not in sys.path:
    sys.path.insert(0, str(ROOT / "lib"))

import config_tool  # noqa: E402


class ConfigToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _run_cli(self, *args: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = config_tool.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_validate_base_url_accepts_valid_https(self) -> None:
        self.assertEqual(
            config_tool.validate_base_url("https://panel.example.org/"),
            "https://panel.example.org",
        )
        self.assertEqual(
            config_tool.validate_base_url("https://[2001:db8::1]:8443/sub/"),
            "https://[2001:db8::1]:8443/sub",
        )

    def test_validate_base_url_rejects_invalid_inputs(self) -> None:
        bad_urls = [
            "",
            "http://panel.example.org",
            "https://panel.example.org/api",
            "https://panel.example.org/api/",
            "https://user:pass@panel.example.org",
            "https://panel.example.org?token=1",
            "https://panel.example.org#frag",
            "https://panel example.org",
            "https://panel.example.org/путь",
            "https://panel.example.org/\x07",
            "https://",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(config_tool.ConfigError):
                    config_tool.validate_base_url(url)

    def test_extract_panel_host(self) -> None:
        self.assertEqual(
            config_tool.extract_panel_host("https://panel.example.org:8443/sub"),
            "panel.example.org:8443",
        )
        self.assertEqual(
            config_tool.extract_panel_host("https://[2001:db8::1]:8443"),
            "[2001:db8::1]:8443",
        )
        self.assertIsNone(config_tool.extract_panel_host("http://panel.example.org"))
        self.assertIsNone(config_tool.extract_panel_host("not-a-url"))

    def test_normalize_entry_and_cli_validate_exclusion(self) -> None:
        self.assertEqual(config_tool.normalize_entry("192.0.2.1/32"), "192.0.2.1")
        self.assertEqual(config_tool.normalize_entry("2001:db8::1/128"), "2001:db8::1")
        self.assertEqual(config_tool.normalize_entry("198.51.100.0/24"), "198.51.100.0/24")

        code, out, err = self._run_cli("validate-exclusion", "192.0.2.1 # panel")
        self.assertEqual((code, out, err), (0, "", ""))

        for bad in ("", "0.0.0.0/0", "192.0.2.1/24", "fe80::1%eth0", "not-an-ip"):
            with self.subTest(bad=bad):
                code, _, err = self._run_cli("validate-exclusion", bad)
                self.assertEqual(code, 1)
                self.assertIn("Ошибка: неверное исключение", err)

    def test_overview_and_get_ssh(self) -> None:
        cfg = self.tmp / "etc"
        cfg.mkdir()
        (cfg / "config.env").write_text(
            "# comment\n"
            "REMNAWAVE_URL='https://panel.example.org:8443/sub'\n"
            "IPSUM_LEVEL=\"5\"\n"
            "BLOCKLIST_DE_SSH=on\n",
            encoding="utf-8",
        )
        (cfg / "exclusions").write_text(
            "# panel\n\n192.0.2.1\n  198.51.100.0/24 # subnet\n",
            encoding="utf-8",
        )
        (cfg / "schedule").write_text("cron\n04:15\n", encoding="utf-8")

        code, out, err = self._run_cli("overview", "--config-dir", str(cfg))
        self.assertEqual((code, err), (0, ""))
        parsed = dict(line.split("=", 1) for line in out.splitlines())
        self.assertEqual(parsed["panel_host"], "panel.example.org:8443")
        self.assertEqual(parsed["level"], "5")
        self.assertEqual(parsed["level_is_default"], "0")
        self.assertEqual(parsed["ssh_state"], "on")
        self.assertEqual(parsed["exclusions"], "2")
        self.assertEqual(parsed["saved"], "cron 04:15")
        self.assertEqual(parsed["cron_time"], "04:15")

        code, out, err = self._run_cli("get-ssh", "--config-dir", str(cfg))
        self.assertEqual((code, out, err), (0, "on\n", ""))

    def test_overview_defaults_and_invalid_values(self) -> None:
        cfg = self.tmp / "etc"
        cfg.mkdir()
        (cfg / "config.env").write_text(
            "REMNAWAVE_URL=https://panel.example.org\n",
            encoding="utf-8",
        )
        info = config_tool.read_overview(cfg)
        self.assertEqual(info.level, "3")
        self.assertTrue(info.level_is_default)
        self.assertEqual(info.ssh_state, "off")
        self.assertEqual(info.exclusions, "нет файла")
        self.assertEqual(info.saved, "не задано")

        (cfg / "config.env").write_text(
            "REMNAWAVE_URL=bad\nIPSUM_LEVEL=9\nBLOCKLIST_DE_SSH=maybe\n",
            encoding="utf-8",
        )
        info = config_tool.read_overview(cfg)
        self.assertEqual(info.panel_host, "адрес не проверен")
        self.assertEqual(info.level, "ошибка")
        self.assertFalse(info.level_is_default)
        self.assertEqual(info.ssh_state, "invalid")

    def test_read_schedule(self) -> None:
        cfg = self.tmp / "etc"
        cfg.mkdir()
        code, out, err = self._run_cli("read-schedule", "--config-dir", str(cfg))
        self.assertEqual((code, out, err), (0, "systemd\n03:30\n", ""))

        (cfg / "schedule").write_text("manual\n03:30\n", encoding="utf-8")
        code, out, err = self._run_cli("read-schedule", "--config-dir", str(cfg))
        self.assertEqual((code, out, err), (0, "manual\n03:30\n", ""))

        (cfg / "schedule").write_text("invalid\n25:99\n", encoding="utf-8")
        code, _, err = self._run_cli("read-schedule", "--config-dir", str(cfg))
        self.assertEqual(code, 1)
        self.assertIn("некорректное сохранённое расписание", err)

    def test_update_env_create_and_modify(self) -> None:
        dest = self.tmp / "config.env"
        code, _, err = self._run_cli(
            "update-env",
            "--dest", str(dest),
            "--url", "https://panel.example.org",
            "--level", "3",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            dest.read_text(encoding="utf-8"),
            "REMNAWAVE_URL=https://panel.example.org\nIPSUM_LEVEL=3\n",
        )
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)

        dest.write_text(
            "CUSTOM_VAR=keep\nREMNAWAVE_URL=https://old.example.org\nIPSUM_LEVEL=4\n",
            encoding="utf-8",
        )
        updated = self.tmp / "updated.env"
        code, _, err = self._run_cli(
            "update-env",
            "--source", str(dest),
            "--dest", str(updated),
            "--level", "6",
            "--ssh", "on",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            updated.read_text(encoding="utf-8"),
            "CUSTOM_VAR=keep\nREMNAWAVE_URL=https://old.example.org\n"
            "IPSUM_LEVEL=6\nBLOCKLIST_DE_SSH=on\n",
        )

    def test_validate_batch_appends_extra_exclusions_and_rejects_bad_inputs(self) -> None:
        private = self.tmp / "private"
        private.mkdir()
        (private / "token").write_text("valid-token\n", encoding="utf-8")
        (private / "exclusions").write_text("192.0.2.1", encoding="utf-8")

        code, _, err = self._run_cli(
            "validate-batch",
            "--private-dir", str(private),
            "--url", "https://panel.example.org",
            "--exclude", "198.51.100.2/32",
            "--exclude", "2001:db8::/32",
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            (private / "exclusions").read_text(encoding="utf-8"),
            "192.0.2.1\n198.51.100.2\n2001:db8::/32\n",
        )

        (private / "token").write_text("bad token with space\n", encoding="utf-8")
        code, _, err = self._run_cli(
            "validate-batch",
            "--private-dir", str(private),
            "--url", "https://panel.example.org",
        )
        self.assertEqual(code, 1)
        self.assertIn("--token-file/token", err)

        (private / "token").write_text("valid-token\n", encoding="utf-8")
        code, _, err = self._run_cli(
            "validate-batch",
            "--private-dir", str(private),
            "--url", "https://panel.example.org",
            "--exclude", "bad-ip",
        )
        self.assertEqual(code, 1)
        self.assertIn("Ошибка: --exclude:", err)

    def test_count_exclusions_cli(self) -> None:
        path = self.tmp / "exclusions"
        path.write_text("# comment\n\n  # indented\n192.0.2.1\n2001:db8::1 # note\n", encoding="utf-8")
        code, out, err = self._run_cli("count-exclusions", str(path))
        self.assertEqual((code, out, err), (0, "2\n", ""))


if __name__ == "__main__":
    unittest.main()
