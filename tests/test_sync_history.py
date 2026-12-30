from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "systemd" / "sync-history.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("sync_history", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sync_history = _load_module()

SERVICE = "remnawave-ip-sync.service"
STARTING = "7d4958e842da4a758f6c1cdc7b36dcc5"
STARTED = "39f53479d3a045ac8e11786248231fbf"
FAILED = "be02cf6855d2428ba40df7e9d022f03d"
FAILURE_RESULT = "d9b373ed55a64feb8242e02dbe79a49c"
PROCESS_EXIT = "98e322203f7a4ed290d09fe03c09fe15"


def _fmt_ts(epoch_seconds: int) -> str:
    return datetime.fromtimestamp(epoch_seconds).strftime("%Y-%m-%d %H:%M:%S")


def _jsonl(*records: object) -> str:
    return "".join(json.dumps(record) + "\n" for record in records)


def _job_record(
    message_id: str,
    *,
    boot_id: str = "boot-1",
    job_id: str = "1",
    invocation_id: str = "inv-1",
    realtime_s: int | None = 1_700_000_000,
    monotonic_us: int | None = 10_000_000,
    **extra: object,
) -> dict[str, object]:
    record: dict[str, object] = {
        "MESSAGE_ID": message_id,
        "_BOOT_ID": boot_id,
        "JOB_ID": job_id,
        "INVOCATION_ID": invocation_id,
    }
    if realtime_s is not None:
        record["__REALTIME_TIMESTAMP"] = str(realtime_s * 1_000_000)
    if monotonic_us is not None:
        record["__MONOTONIC_TIMESTAMP"] = str(monotonic_us)
    record.update(extra)
    return record


class _FakeJournal:
    def __init__(self, stdout_text: str | None, returncode: int = 0):
        self.stdout = None if stdout_text is None else io.StringIO(stdout_text)
        self.returncode = returncode
        self.closed = False

    def __enter__(self) -> _FakeJournal:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if self.stdout is not None:
            self.stdout.close()
        self.closed = True
        return False


class SyncHistoryTests(unittest.TestCase):
    def _run_main(
        self,
        stdout_text: str | None,
        *,
        returncode: int = 0,
        side_effect: Exception | None = None,
    ) -> tuple[int, list[str], mock.MagicMock]:
        journal = _FakeJournal(stdout_text, returncode=returncode)
        popen_mock = mock.MagicMock(
            side_effect=side_effect if side_effect is not None else (lambda *a, **kw: journal)
        )
        captured = io.StringIO()
        with mock.patch.object(sync_history.subprocess, "Popen", popen_mock):
            with redirect_stdout(captured):
                exit_code = sync_history.main()
        return exit_code, captured.getvalue().splitlines(), popen_mock

    def test_journalctl_command_arguments(self):
        code, lines, popen = self._run_main("")
        self.assertEqual(code, 0)
        self.assertEqual(lines, ["Пока нет завершённых запусков."])
        popen.assert_called_once()
        args, kwargs = popen.call_args
        cmd = args[0]
        self.assertEqual(cmd[0], "journalctl")
        for flag in ("--system", "--quiet", "--no-pager", "--reverse", "--output=json"):
            self.assertIn(flag, cmd)
        self.assertIn("_PID=1", cmd)
        self.assertIn(f"UNIT={SERVICE}", cmd)
        self.assertIn("+", cmd)
        self.assertIn(f"_SYSTEMD_UNIT={SERVICE}", cmd)
        for kind in (STARTING, STARTED, FAILED, FAILURE_RESULT, PROCESS_EXIT):
            self.assertIn(f"MESSAGE_ID={kind}", cmd)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(kwargs["encoding"], "utf-8")

    def test_completed_runs_durations_and_skipped_status(self):
        t1 = 1_700_000_100
        t2 = 1_700_000_200
        t3 = 1_700_000_300
        stream = _jsonl(
            # Run 3 (newest): skipped, duration < 1s
            _job_record(STARTED, job_id="3", invocation_id="inv-3", realtime_s=t3, monotonic_us=30_500_000, JOB_RESULT="skipped"),
            _job_record(STARTING, job_id="3", invocation_id="inv-3", realtime_s=t3, monotonic_us=30_000_000),
            # Run 2: completed in 45s
            _job_record(STARTED, job_id="2", invocation_id="inv-2", realtime_s=t2 + 45, monotonic_us=65_000_000, JOB_RESULT="done"),
            _job_record(STARTING, job_id="2", invocation_id="inv-2", realtime_s=t2, monotonic_us=20_000_000),
            # Run 1 (oldest): completed in 2 min 05 s
            _job_record(STARTED, job_id="1", invocation_id="inv-1", realtime_s=t1 + 125, monotonic_us=135_000_000),
            _job_record(STARTING, job_id="1", invocation_id="inv-1", realtime_s=t1, monotonic_us=10_000_000),
        )
        code, lines, _ = self._run_main(stream)
        self.assertEqual(code, 0)
        self.assertEqual(
            lines,
            [
                f"{_fmt_ts(t3)} | меньше 1 с | Пропущено",
                f"{_fmt_ts(t2)} | 45 с | Служба завершена",
                f"{_fmt_ts(t1)} | 2 мин 05 с | Служба завершена",
            ],
        )

    def test_missing_start_and_invalid_timestamps(self):
        t_end = 1_700_001_000
        t_neg = 1_700_001_500
        stream = _jsonl(
            # Run without STARTING record (followed immediately by another STARTED)
            _job_record(STARTED, job_id="4", realtime_s=t_end, monotonic_us=40_000_000),
            # Run whose STARTING has a mismatched boot ID -> treated as missing start
            _job_record(STARTED, boot_id="boot-2", job_id="3", realtime_s=t_end + 10, monotonic_us=30_000_000),
            _job_record(STARTING, boot_id="boot-1", job_id="3", realtime_s=t_end, monotonic_us=20_000_000),
            # Run with negative monotonic elapsed time
            _job_record(STARTED, job_id="2", realtime_s=t_neg, monotonic_us=10_000_000),
            _job_record(STARTING, job_id="2", realtime_s=t_neg, monotonic_us=20_000_000),
            # Run with missing/corrupt timestamps
            _job_record(STARTED, job_id="1", realtime_s=None, monotonic_us=None, __REALTIME_TIMESTAMP="not-a-number"),
        )
        code, lines, _ = self._run_main(stream)
        self.assertEqual(code, 0)
        self.assertEqual(
            lines,
            [
                f"{_fmt_ts(t_end)} (завершение) | неизвестно | Служба завершена",
                f"{_fmt_ts(t_end + 10)} (завершение) | неизвестно | Служба завершена",
                f"{_fmt_ts(t_neg)} | неизвестно | Служба завершена",
                "неизвестно | неизвестно | Служба завершена",
            ],
        )

    def test_failed_run_prefers_earliest_service_error_and_sanitizes_controls(self):
        t_start = 1_700_002_000
        stream = _jsonl(
            # Detail arriving before FAILED in reverse stream (buffered and attached to FAILED)
            {
                "_BOOT_ID": "boot-1",
                "_SYSTEMD_UNIT": SERVICE,
                "_SYSTEMD_INVOCATION_ID": "inv-fail",
                "MESSAGE": "ERROR later secondary failure",
            },
            _job_record(FAILED, job_id="9", invocation_id="inv-fail", realtime_s=t_start + 3, monotonic_us=13_000_000),
            # Non-ERROR service log should be ignored
            {
                "_BOOT_ID": "boot-1",
                "_SYSTEMD_UNIT": SERVICE,
                "_SYSTEMD_INVOCATION_ID": "inv-fail",
                "MESSAGE": "INFO synced 0 lists",
            },
            # Error from another invocation must not overwrite this run
            {
                "_BOOT_ID": "boot-1",
                "_SYSTEMD_UNIT": SERVICE,
                "_SYSTEMD_INVOCATION_ID": "inv-other",
                "MESSAGE": "ERROR wrong invocation",
            },
            # Error from another boot must not overwrite this run
            {
                "_BOOT_ID": "boot-2",
                "_SYSTEMD_UNIT": SERVICE,
                "_SYSTEMD_INVOCATION_ID": "inv-fail",
                "MESSAGE": "ERROR wrong boot",
            },
            # Earliest chronologically (appears later in --reverse stream) with ANSI, bidi, and newlines
            {
                "_BOOT_ID": "boot-1",
                "_SYSTEMD_UNIT": SERVICE,
                "_SYSTEMD_INVOCATION_ID": "inv-fail",
                "MESSAGE": "ERROR \x1b[31mfeed\x1b[0m \x1b]0;title\x07failed\nwith\t\u202estatus\u2028503",
            },
            # Blank after cleaning should not erase the earlier non-empty error
            {
                "_BOOT_ID": "boot-1",
                "_SYSTEMD_UNIT": SERVICE,
                "_SYSTEMD_INVOCATION_ID": "inv-fail",
                "MESSAGE": "ERROR \x1b[31m\x07   ",
            },
            _job_record(STARTING, job_id="9", invocation_id="inv-fail", realtime_s=t_start, monotonic_us=10_000_000),
        )
        code, lines, _ = self._run_main(stream)
        self.assertEqual(code, 0)
        self.assertEqual(
            lines,
            [f"{_fmt_ts(t_start)} | 3 с | Ошибка: feed failed with status 503"],
        )

    def test_failed_run_unit_result_and_exit_status_fallbacks(self):
        t = 1_700_003_000
        stream = _jsonl(
            # Known UNIT_RESULT (timeout)
            _job_record(FAILED, job_id="6", invocation_id="inv-6", realtime_s=t, monotonic_us=12_000_000),
            {"_BOOT_ID": "boot-1", "INVOCATION_ID": "inv-6", "MESSAGE_ID": FAILURE_RESULT, "UNIT_RESULT": "timeout"},
            _job_record(STARTING, job_id="6", invocation_id="inv-6", realtime_s=t, monotonic_us=10_000_000),
            # Known JOB_RESULT fallback (canceled) without FAILURE_RESULT record
            _job_record(FAILED, job_id="5", invocation_id="inv-5", realtime_s=t, monotonic_us=12_000_000, JOB_RESULT="canceled"),
            _job_record(STARTING, job_id="5", invocation_id="inv-5", realtime_s=t, monotonic_us=10_000_000),
            # Special systemd exit status 243 (credentials)
            _job_record(FAILED, job_id="4", invocation_id="inv-4", realtime_s=t, monotonic_us=12_000_000),
            {"_BOOT_ID": "boot-1", "INVOCATION_ID": "inv-4", "MESSAGE_ID": FAILURE_RESULT, "UNIT_RESULT": "exit-code"},
            {"_BOOT_ID": "boot-1", "INVOCATION_ID": "inv-4", "MESSAGE_ID": PROCESS_EXIT, "EXIT_CODE": "exited", "EXIT_STATUS": "243"},
            _job_record(STARTING, job_id="4", invocation_id="inv-4", realtime_s=t, monotonic_us=10_000_000),
            # Generic numeric exit status
            _job_record(FAILED, job_id="3", invocation_id="inv-3", realtime_s=t, monotonic_us=12_000_000),
            {"_BOOT_ID": "boot-1", "INVOCATION_ID": "inv-3", "MESSAGE_ID": PROCESS_EXIT, "EXIT_CODE": "exited", "EXIT_STATUS": "2"},
            _job_record(STARTING, job_id="3", invocation_id="inv-3", realtime_s=t, monotonic_us=10_000_000),
            # Non-ASCII digit exit status is rejected -> generic unknown reason
            _job_record(FAILED, job_id="2", invocation_id="inv-2", realtime_s=t, monotonic_us=12_000_000),
            {"_BOOT_ID": "boot-1", "INVOCATION_ID": "inv-2", "MESSAGE_ID": PROCESS_EXIT, "EXIT_CODE": "exited", "EXIT_STATUS": "٢"},
            _job_record(STARTING, job_id="2", invocation_id="inv-2", realtime_s=t, monotonic_us=10_000_000),
            # Non-exited PROCESS_EXIT (e.g. killed) is ignored -> generic unknown reason
            _job_record(FAILED, job_id="1b", invocation_id="inv-1b", realtime_s=t, monotonic_us=12_000_000),
            {"_BOOT_ID": "boot-1", "INVOCATION_ID": "inv-1b", "MESSAGE_ID": PROCESS_EXIT, "EXIT_CODE": "killed", "EXIT_STATUS": "9"},
            _job_record(STARTING, job_id="1b", invocation_id="inv-1b", realtime_s=t, monotonic_us=10_000_000),
            # No detail at all -> generic unknown reason
            _job_record(FAILED, job_id="1", invocation_id="inv-1", realtime_s=t, monotonic_us=12_000_000),
            _job_record(STARTING, job_id="1", invocation_id="inv-1", realtime_s=t, monotonic_us=10_000_000),
        )
        code, lines, _ = self._run_main(stream)
        self.assertEqual(code, 0)
        ts = _fmt_ts(t)
        self.assertEqual(
            lines,
            [
                f"{ts} | 2 с | Ошибка: превышено время ожидания",
                f"{ts} | 2 с | Ошибка: запуск отменён",
                f"{ts} | 2 с | Ошибка: служба не смогла загрузить учётные данные",
                f"{ts} | 2 с | Ошибка: служба завершилась с кодом 2",
                f"{ts} | 2 с | Ошибка: причина не указана; подробности в журнале",
                f"{ts} | 2 с | Ошибка: причина не указана; подробности в журнале",
                f"{ts} | 2 с | Ошибка: причина не указана; подробности в журнале",
            ],
        )

    def test_limits_output_to_last_ten_completed_jobs_in_order(self):
        records: list[dict[str, object]] = []
        base_ts = 1_700_010_000
        # 12 completed jobs in reverse chronological order (newest = 12, oldest = 1)
        for idx in range(12, 0, -1):
            ts = base_ts + idx * 60
            records.append(
                _job_record(
                    STARTED,
                    job_id=str(idx),
                    invocation_id=f"inv-{idx}",
                    realtime_s=ts + idx,
                    monotonic_us=(idx + 1) * 1_000_000,
                )
            )
            records.append(
                _job_record(
                    STARTING,
                    job_id=str(idx),
                    invocation_id=f"inv-{idx}",
                    realtime_s=ts,
                    monotonic_us=1_000_000,
                )
            )
        # Non-zero exit from journalctl (e.g. SIGPIPE after closing stdout early) still succeeds at LIMIT
        code, lines, _ = self._run_main(_jsonl(*records), returncode=-13)
        self.assertEqual(code, 0)
        self.assertEqual(len(lines), 10)
        expected = [
            f"{_fmt_ts(base_ts + idx * 60)} | {idx} с | Служба завершена"
            for idx in range(12, 2, -1)
        ]
        self.assertEqual(lines, expected)

    def test_incomplete_running_job_and_non_dict_or_non_string_fields_ignored(self):
        t_done = 1_700_020_000
        stream = _jsonl(
            # Currently running job: only STARTING exists, no STARTED/FAILED yet
            _job_record(STARTING, job_id="99", invocation_id="inv-99", realtime_s=t_done + 300, monotonic_us=99_000_000),
            # Non-dict JSON lines should be skipped
            ["not", "a", "dict"],
            "plain string",
            42,
            None,
            # Completed job containing non-string / null / array fields (like binary journald values)
            {
                **_job_record(STARTED, job_id="1", invocation_id="inv-1", realtime_s=t_done + 5, monotonic_us=15_000_000),
                "MESSAGE": [72, 105],
                "JOB_RESULT": None,
                "EXTRA_NUM": 123,
            },
            _job_record(STARTING, job_id="1", invocation_id="inv-1", realtime_s=t_done, monotonic_us=10_000_000),
        )
        code, lines, _ = self._run_main(stream)
        self.assertEqual(code, 0)
        self.assertEqual(lines, [f"{_fmt_ts(t_done)} | 5 с | Служба завершена"])

    def test_only_incomplete_job_reports_no_completed_runs(self):
        stream = _jsonl(_job_record(STARTING, job_id="1", invocation_id="inv-1"))
        code, lines, _ = self._run_main(stream)
        self.assertEqual(code, 0)
        self.assertEqual(lines, ["Пока нет завершённых запусков."])

    def test_malformed_json_returns_error(self):
        code, lines, _ = self._run_main("{not valid json\n")
        self.assertEqual(code, 1)
        self.assertEqual(lines, [])

    def test_journalctl_nonzero_exit_before_limit_returns_error(self):
        code, lines, _ = self._run_main("", returncode=1)
        self.assertEqual(code, 1)
        self.assertEqual(lines, [])

        stream = _jsonl(
            _job_record(STARTED, job_id="1", invocation_id="inv-1", realtime_s=1_700_030_000, monotonic_us=12_000_000),
            _job_record(STARTING, job_id="1", invocation_id="inv-1", realtime_s=1_700_030_000, monotonic_us=10_000_000),
        )
        code, lines, _ = self._run_main(stream, returncode=1)
        self.assertEqual(code, 1)
        self.assertEqual(len(lines), 1)

    def test_journalctl_spawn_error_and_missing_stdout_return_error(self):
        code, lines, _ = self._run_main("", side_effect=FileNotFoundError("journalctl"))
        self.assertEqual(code, 1)
        self.assertEqual(lines, [])

        code, lines, _ = self._run_main(None)
        self.assertEqual(code, 1)
        self.assertEqual(lines, [])


if __name__ == "__main__":
    unittest.main()
