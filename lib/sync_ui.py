"""Terminal progress rendering, byte formatting, and logging helpers."""

from __future__ import annotations

import logging
import os
import sys
import threading
import time

LOGGER = logging.getLogger("remnawave-ip-sync")

ERROR_TITLES = {
    "URLError": "ошибка соединения",
    "TimeoutError": "тайм-аут",
    "ConnectionResetError": "соединение сброшено",
    "ConnectionRefusedError": "соединение отклонено",
    "ConnectionAbortedError": "соединение прервано",
    "BrokenPipeError": "соединение разорвано",
    "RemoteDisconnected": "сервер закрыл соединение",
    "BadStatusLine": "некорректный HTTP-ответ",
    "IncompleteRead": "сервер прервал передачу ответа",
}


def _width(stream) -> int:
    try:
        return os.get_terminal_size(stream.fileno()).columns or 80
    except (OSError, ValueError):
        return 80


def _size(count: int) -> str:
    for unit, scale in (("МиБ", 1024**2), ("КиБ", 1024)):
        if count >= scale:
            return f"{count / scale:.1f} {unit}".replace(".", ",")
    return f"{count} Б"


class _Progress(logging.Handler):
    """One writer for terminal frames and persistent service records."""

    def __init__(self) -> None:
        super().__init__()
        self.terminal = sys.stderr.isatty()
        self.animate = (
            self.terminal
            and os.environ.get("TERM", "dumb") != "dumb"
            and "NO_COLOR" not in os.environ
            and not os.getenv("CI")
        )
        self.label = ""
        self.started = time.monotonic()
        self.last_frame = 0.0
        self.last_download = self.started
        self.transfer: tuple[int, int | None, float] | None = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._refresh, daemon=True)

    def _frame(self, tick: int) -> None:
        now = time.monotonic()
        self.last_frame = now
        elapsed = int(now - self.started)
        detail = ""
        if self.transfer:
            total, expected, start = self.transfer
            detail = _size(total)
            if expected and total <= expected:
                percent = total * 100 // expected
                detail = f"{percent}%  {detail}/{_size(expected)}"
            if total and now - start >= 1:
                speed = total / (now - start)
                detail += f"  {_size(int(speed))}/с"
                if expected and expected > total:
                    detail += f"  ~{int((expected - total) / speed) + 1} с"
        if not self.animate:
            fields = (
                "Этап:" if self.terminal else "INFO Этап:",
                self.label,
                detail,
                f"{elapsed} с",
            )
            print(" ".join(filter(None, fields)), file=sys.stderr, flush=True)
            return
        icon = "|/-\\"[tick % 4]
        suffix = f"  {elapsed} с"
        room = max(0, _width(sys.stderr) - len(suffix) - 4)
        if self.transfer and self.transfer[1] and len(self.label) + len(detail) + 15 <= room:
            bars = min(10, self.transfer[0] * 10 // self.transfer[1])
            detail = f"[{'#' * bars}{'-' * (10 - bars)}] {detail}"
        if detail and len(detail) + 14 > room:
            detail = detail.split("  ")[0]
        if detail:
            detail = "  " + detail
        space = max(0, room - len(detail))
        label = (
            self.label
            if len(self.label) <= space
            else (self.label[: max(0, space - 1)] + "…")[:space]
        )
        print(
            f"\r\033[2K\033[36m{icon}\033[0m  {label}{detail[:room]}{suffix}",
            end="",
            file=sys.stderr,
            flush=True,
        )

    def _refresh(self) -> None:
        assert self.lock is not None
        tick = 0
        while not self.stop.wait(0.15 if self.animate else 15):
            with self.lock:
                if self.label:
                    tick += 1
                    self._frame(tick)

    def clear(self) -> None:
        assert self.lock is not None
        with self.lock:
            if self.animate and self.label:
                print("\r\033[2K", end="", file=sys.stderr, flush=True)
            self.label = ""
            self.transfer = None

    def emit(self, record: logging.LogRecord) -> None:
        if hasattr(record, "transfer"):
            self.transfer = record.transfer
            return
        if getattr(record, "pause", False):
            self.clear()
            return
        text = record.getMessage()
        if hasattr(record, "stage"):
            self.label = record.stage
            self.transfer = None
            if self.animate:
                if time.monotonic() - self.last_frame >= 0.1:
                    self._frame(0)
                return
        elif ": скачано " in text:
            if self.animate or time.monotonic() - self.last_download < 10:
                return
            self.last_download = time.monotonic()
        elif self.terminal:
            if (
                text.startswith("RWP-")
                or ": загрузка завершена" in text
                or getattr(record, "journal", False)
            ):
                return
            self.clear()
        if record.levelno == logging.DEBUG:
            return
        prefix = record.levelname + " "
        if self.terminal:
            prefix = "Ошибка: " if record.levelno >= logging.ERROR else "  "
            text = text.removeprefix("Этап: ").removeprefix("Источник: ")
        print(prefix + text, file=sys.stderr, flush=True)


def _stage(label: str, *, detail: bool = False) -> None:
    LOGGER.log(
        logging.DEBUG if detail else logging.INFO,
        "Этап: %s",
        label,
        extra={"stage": label},
    )


def _error_kind(exc: BaseException) -> str:
    name = type(exc).__name__
    return ERROR_TITLES.get(name, name)
