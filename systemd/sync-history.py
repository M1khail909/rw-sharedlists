#!/usr/bin/env python3
"""Summarize completed oneshot jobs without storing a separate history."""

from __future__ import annotations

import json
import re
import subprocess
import unicodedata
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime

SERVICE = "remnawave-ip-sync.service"
# sd-messages.h: start job, its two possible outcomes, and service failure details.
STARTING = "7d4958e842da4a758f6c1cdc7b36dcc5"
STARTED = "39f53479d3a045ac8e11786248231fbf"
FAILED = "be02cf6855d2428ba40df7e9d022f03d"
FAILURE_RESULT = "d9b373ed55a64feb8242e02dbe79a49c"
PROCESS_EXIT = "98e322203f7a4ed290d09fe03c09fe15"
LIMIT = 10
UNKNOWN = "неизвестно"
ANSI_ESCAPE = re.compile(
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"  # CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC
    r"|\x1b[@-_]"  # two-character escape
)

Record = dict[str, str]


def _job(record: Record) -> tuple[str, str]:
    return record["_BOOT_ID"], record["JOB_ID"]


def _clean(text: str) -> str:
    """Keep journal text on one line and free of terminal controls."""
    text = ANSI_ESCAPE.sub(" ", text)
    chars = []
    for char in text:
        category = unicodedata.category(char)
        if category in {"Cc", "Cs", "Zl", "Zp"}:
            chars.append(" ")
        elif category != "Cf":
            chars.append(char)
    return " ".join("".join(chars).split())


def _duration(start: Record, end: Record) -> str:
    try:
        elapsed = int(end["__MONOTONIC_TIMESTAMP"]) - int(start["__MONOTONIC_TIMESTAMP"])
    except (KeyError, ValueError):
        return UNKNOWN
    if elapsed < 0:
        return UNKNOWN
    seconds = elapsed // 1_000_000
    if not seconds:
        return "меньше 1 с"
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes} мин {seconds:02d} с" if minutes else f"{seconds} с"


@dataclass
class _Run:
    end: Record
    start: Record | None = None
    error: str = ""
    unit_result: str = ""
    exit_status: str = ""

    @property
    def failed(self) -> bool:
        return self.end["MESSAGE_ID"] == FAILED

    def add_detail(self, record: Record) -> bool:
        invocation = self.end.get("INVOCATION_ID")
        if not invocation or record.get("_BOOT_ID") != self.end["_BOOT_ID"]:
            return False
        if record.get("_SYSTEMD_UNIT") == SERVICE:
            if record.get("_SYSTEMD_INVOCATION_ID") != invocation:
                return False
            message = record.get("MESSAGE", "")
            if message.startswith("ERROR "):
                # Records are newest first. Keep the first reported cause of the failure.
                self.error = _clean(message.removeprefix("ERROR ")) or self.error
        elif record.get("INVOCATION_ID") != invocation:
            return False
        elif record.get("MESSAGE_ID") == FAILURE_RESULT:
            self.unit_result = _clean(record.get("UNIT_RESULT", ""))
        elif record.get("MESSAGE_ID") == PROCESS_EXIT and record.get("EXIT_CODE") == "exited":
            self.exit_status = _clean(record.get("EXIT_STATUS", ""))
        return True

    def _outcome(self) -> str:
        if not self.failed:
            return "Пропущено" if self.end.get("JOB_RESULT") == "skipped" else "Служба завершена"
        if self.error:
            return f"Ошибка: {self.error}"
        reason = {
            "timeout": "превышено время ожидания",
            "signal": "процесс остановлен сигналом",
            "core-dump": "аварийное завершение процесса",
            "resources": "не удалось запустить службу",
            "dependency": "не запустилась зависимая служба",
            "canceled": "запуск отменён",
            "start-limit-hit": "слишком много попыток запуска подряд",
        }.get(self.unit_result or self.end.get("JOB_RESULT", ""))
        status = (self.exit_status if self.exit_status.isascii() and self.exit_status.isdigit()
                  else "")
        if reason is None:
            reason = {
                "203": "не удалось запустить программу синхронизации",
                "217": "не удалось подготовить пользователя службы",
                "243": "служба не смогла загрузить учётные данные",
            }.get(status)
        if reason is None:
            reason = (f"служба завершилась с кодом {status}" if status
                      else "причина не указана; подробности в журнале")
        return f"Ошибка: {reason}"

    def format(self) -> str:
        record = self.start or self.end
        try:
            when = datetime.fromtimestamp(int(record["__REALTIME_TIMESTAMP"]) // 1_000_000)
            timestamp = when.strftime("%Y-%m-%d %H:%M:%S")
        except (KeyError, ValueError, OverflowError, OSError):
            timestamp = UNKNOWN
        if self.start is None and timestamp != UNKNOWN:
            timestamp += " (завершение)"
        return f"{timestamp} | {_duration(self.start or {}, self.end)} | {self._outcome()}"


def _recent(lines: Iterable[str]) -> Iterator[_Run]:
    pending: _Run | None = None
    buffered: list[Record] = []
    for line in lines:
        raw = json.loads(line)
        if not isinstance(raw, dict):
            continue
        # journald may encode missing, repeated or non-text fields as null or arrays.
        record = {key: value for key, value in raw.items() if isinstance(value, str)}
        kind = record.get("MESSAGE_ID")
        if all(record.get(field) for field in ("_BOOT_ID", "JOB_ID")):
            if kind in (STARTED, FAILED):
                if pending is not None:
                    yield pending  # Its start record is missing.
                pending = _Run(record)
                for detail in buffered:
                    pending.add_detail(detail)
                buffered.clear()
                continue
            if kind == STARTING and pending is not None:
                if _job(record) == _job(pending.end):
                    pending.start = record
                yield pending
                pending = None
                continue
        # The manager's job result can arrive before the service's stderr.
        is_error = kind in (FAILURE_RESULT, PROCESS_EXIT) or record.get("MESSAGE", "").startswith("ERROR ")
        if is_error and (pending is None or not pending.add_detail(record)):
            buffered.append(record)
    if pending is not None:
        yield pending


def main() -> int:
    fields = ("MESSAGE,MESSAGE_ID,JOB_ID,JOB_RESULT,INVOCATION_ID,_SYSTEMD_INVOCATION_ID,"
              "_SYSTEMD_UNIT,UNIT_RESULT,EXIT_CODE,EXIT_STATUS")
    args = ["journalctl", "--system", "--quiet", "--no-pager", "--reverse", "--output=json",
            f"--output-fields={fields}", "_PID=1", f"UNIT={SERVICE}",
            *(f"MESSAGE_ID={kind}" for kind in (STARTING, STARTED, FAILED, FAILURE_RESULT, PROCESS_EXIT)),
            "+", f"_SYSTEMD_UNIT={SERVICE}"]
    count = 0
    try:
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              encoding="utf-8") as journal:
            if journal.stdout is None:
                return 1
            for run in _recent(journal.stdout):
                print(run.format())
                count += 1
                if count == LIMIT:
                    break  # Closing the pipe stops journalctl once we have enough rows.
        if count < LIMIT and journal.returncode != 0:
            return 1
    except (OSError, ValueError):
        return 1
    if not count:
        print("Пока нет завершённых запусков.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
