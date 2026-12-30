#!/usr/bin/env python3
"""Synchronize public IP feeds into Remnawave shared lists.

The script targets Remnawave 3.4.0+ and uses only the Python standard library.
Every run discovers the current list contents through the panel API.
Only the Spamhaus source files are cached in systemd installations.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import ipaddress
import json
import logging
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal, Never

LOGGER = logging.getLogger("remnawave-ip-sync")

IPSUM_URL_TEMPLATE = (
    "https://raw.githubusercontent.com/stamparm/ipsum/master/levels/{level}.txt"
)
GIST_URL = (
    "https://gist.githubusercontent.com/sngvy/"
    "07cee7ac810c9d222fbebddff8c1d1b8/raw/blacklist.txt"
)
IPSUM_LIST_NAME = "rwp-ipsum"
GIST_LIST_NAME = "rwp-gist-blacklist"
SPAMHAUS_LIST_NAME = "rwp-spamhaus-drop"
DEFAULT_LIST_NAMES = (IPSUM_LIST_NAME, GIST_LIST_NAME, SPAMHAUS_LIST_NAME)
BLOCKLIST_DE_SSH_NAME = "rwp-blocklist-de-ssh"
BLOCKLIST_DE_SSH_URL = "https://lists.blocklist.de/lists/ssh.txt"
SPAMHAUS_URL_TEMPLATE = "https://www.spamhaus.org/drop/drop_v{version}.json"
SPAMHAUS_CACHE_SECONDS = 24 * 60 * 60
DEFAULT_IPSUM_LEVEL = 3
VALID_IPSUM_LEVELS = tuple(range(1, 9))
MAX_BODY_BYTES = 16 * 1024 * 1024
HTTP_TIMEOUT = 30
MAX_RETRIES = 2
MAX_RETRY_DELAY = 30
RETRY_STATUSES = {429, 502, 503, 504}
TOKEN_FILE_NAME = "remnawave-token"
CADDY_KEY_FILE_NAME = "remnawave-caddy-api-key"
USER_AGENT = "remnawave-ip-sync/1.0"
READ_CHUNK_BYTES = 64 * 1024
PROGRESS_PERCENT_STEP = 10
PROGRESS_UNKNOWN_STEP_BYTES = 1024 * 1024
_Action = Literal["create", "update", "unchanged"]
ACTION_TITLES = {
    "create": "создание",
    "update": "обновление",
    "unchanged": "без изменений",
}
WRITE_METHODS = {"create": ("POST", 201), "update": ("PATCH", 200)}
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


class SettingsError(Exception):
    """Invalid command line arguments or configuration (exit code 2)."""


class SyncError(Exception):
    """A feed, API, or sync failure (exit code 1)."""


class _UsageError(Exception):
    """Raised instead of letting argparse terminate the process."""


class _InvalidEntry(ValueError):
    """An individual feed/list entry failed validation."""


class _ArgumentParser(argparse.ArgumentParser):
    def format_help(self) -> str:
        return super().format_help().replace("usage: ", "Запуск: ", 1)

    def error(self, message: str) -> Never:
        raise _UsageError(message)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect so tokens can never be sent to another host."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


@dataclass(frozen=True)
class _PanelSettings:
    lists_url: str
    token: str
    caddy_api_key: str | None


@dataclass(frozen=True)
class Settings:
    panel: _PanelSettings
    ipsum_level: int
    exclusions: tuple[str, ...]
    cache_directory: str | None
    blocklist_de_ssh: bool = False


@dataclass(frozen=True)
class _Response:
    status: int
    body: bytes
    etag: str | None = None
    modified: str | None = None
    retry_after: str | None = None


@dataclass(frozen=True)
class _ListState:
    name: str
    exists: bool
    items: tuple[str, ...]


@dataclass(frozen=True)
class _Plan:
    state: _ListState
    items: tuple[str, ...]
    action: _Action
    excluded: int = 0

    @property
    def title(self) -> str:
        return ACTION_TITLES[self.action]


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
        self.animate = (self.terminal and os.environ.get("TERM", "dumb") != "dumb"
                        and "NO_COLOR" not in os.environ and not os.getenv("CI"))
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
            fields = ("Этап:" if self.terminal else "INFO Этап:", self.label, detail, f"{elapsed} с")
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
        label = self.label if len(self.label) <= space else (self.label[:max(0, space - 1)] + "…")[:space]
        print(f"\r\033[2K\033[36m{icon}\033[0m  {label}{detail[:room]}{suffix}",
              end="", file=sys.stderr, flush=True)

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
            if text.startswith("RWP-") or ": загрузка завершена" in text or getattr(record, "journal", False):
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
    LOGGER.log(logging.DEBUG if detail else logging.INFO, "Этап: %s", label, extra={"stage": label})


def _error_kind(exc: BaseException) -> str:
    name = type(exc).__name__
    return ERROR_TITLES.get(name, name)


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirectHandler())


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = _ArgumentParser(
        prog="sync_shared_lists.py",
        usage="python3 sync_shared_lists.py [параметры]",
        description="Синхронизация списков IPsum, Gist, Spamhaus DROP и blocklist.de SSH с Remnawave.",
        add_help=False, allow_abbrev=False,
        epilog="Проверка без записи: python3 sync_shared_lists.py --dry-run",
    )
    options = parser.add_argument_group("Параметры")
    options.add_argument("-h", "--help", action="help", help="Показать справку.")
    options.add_argument(
        "--ipsum-level",
        type=int,
        choices=VALID_IPSUM_LEVELS,
        metavar="1–8",
        help="Минимум источников IPsum для адреса. Приоритет над IPSUM_LEVEL (по умолчанию 3).",
    )
    options.add_argument(
        "--blocklist-de-ssh",
        choices=("on", "off"),
        help="Отдельный список SSH без адресов IPsum. Влияет и на удаление. "
             "Приоритет над BLOCKLIST_DE_SSH (по умолчанию off).",
    )
    action = options.add_mutually_exclusive_group()
    action.add_argument(
        "--dry-run",
        action="store_true",
        help="Сравнить источники со списками панели без записи.",
    )
    action.add_argument(
        "--delete-panel-lists",
        action="store_true",
        help="Удалить управляемые списки из панели без скачивания источников.",
    )
    options.add_argument(
        "--exclusions-file",
        type=Path,
        metavar="PATH",
        help="Исключения для всех списков: по одному IP или CIDR в строке.",
    )
    args = parser.parse_args(argv)
    if args.delete_panel_lists and (
        args.ipsum_level is not None or args.exclusions_file is not None
    ):
        parser.error("--delete-panel-lists нельзя сочетать с уровнем или исключениями")
    return args


def _resolve_level(cli_level: int | None, environ: Mapping[str, str]) -> int:
    if cli_level is not None:
        return cli_level
    raw = environ.get("IPSUM_LEVEL")
    if raw is None:
        return DEFAULT_IPSUM_LEVEL
    value = raw.strip()
    try:
        level = int(value, 10)
    except ValueError:
        raise SettingsError("IPSUM_LEVEL должен быть целым числом от 1 до 8") from None
    if level not in VALID_IPSUM_LEVELS:
        raise SettingsError("IPSUM_LEVEL должен быть целым числом от 1 до 8")
    return level


def _load_base_url(environ: Mapping[str, str]) -> str:
    raw = environ.get("REMNAWAVE_URL", "").strip()
    if not raw:
        raise SettingsError("задайте REMNAWAVE_URL: HTTPS-адрес панели без /api")
    if any(char.isspace() for char in raw):
        raise SettingsError("REMNAWAVE_URL не должен содержать пробелы")
    if not raw.isprintable():
        raise SettingsError("REMNAWAVE_URL содержит управляющие символы")
    try:
        parsed = urllib.parse.urlsplit(raw)
        hostname = parsed.hostname
        _ = parsed.port  # validate a host/port pair
    except ValueError:
        raise SettingsError("REMNAWAVE_URL не является допустимым URL") from None
    if parsed.scheme.lower() != "https":
        raise SettingsError("REMNAWAVE_URL должен быть абсолютным URL с https://")
    if not hostname:
        raise SettingsError("REMNAWAVE_URL должен содержать хост")
    if parsed.username is not None or parsed.password is not None:
        raise SettingsError(
            "REMNAWAVE_URL не должен содержать имя пользователя или пароль"
        )
    if parsed.query or parsed.fragment:
        raise SettingsError(
            "REMNAWAVE_URL: уберите параметры запроса и фрагмент после #"
        )
    path = parsed.path.rstrip("/")
    if not path.isascii():
        raise SettingsError("REMNAWAVE_URL: используйте процентное кодирование для пути")
    if path.lower().endswith("/api"):
        raise SettingsError("REMNAWAVE_URL не должен оканчиваться на /api")
    return urllib.parse.urlunsplit(("https", parsed.netloc, path, "", ""))


def _load_credential(
    environ: Mapping[str, str], env_name: str, filename: str
) -> str | None:
    value = environ.get(env_name)
    if value is None:
        directory = environ.get("CREDENTIALS_DIRECTORY")
        if not directory:
            return None
        try:
            value = Path(directory, filename).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError):
            raise SettingsError(
                f"не удалось прочитать файл учётных данных {filename}"
            ) from None
    value = value.strip()
    if not value or any(not 33 <= ord(char) <= 126 for char in value):
        raise SettingsError(
            f"{env_name}/{filename}: нужно одно непустое ASCII-значение "
            "без пробелов"
        )
    return value


def _load_panel_settings(environ: Mapping[str, str]) -> _PanelSettings:
    token = _load_credential(environ, "REMNAWAVE_TOKEN", TOKEN_FILE_NAME)
    if token is None:
        raise SettingsError(
            f"задайте REMNAWAVE_TOKEN или предоставьте файл {TOKEN_FILE_NAME}"
        )
    return _PanelSettings(
        lists_url=f"{_load_base_url(environ)}/api/node-plugins/shared-lists",
        token=token,
        caddy_api_key=_load_credential(
            environ, "REMNAWAVE_CADDY_API_KEY", CADDY_KEY_FILE_NAME
        ),
    )


def _http_hint(status: int, scopes: str | None = None) -> str:
    if status == 429:
        return " (лимит запросов; проверьте ограничения сервера)"
    if status in (401, 403):
        if scopes is None:
            scopes = "shared-lists-get, shared-lists-create, shared-lists-update и shared-lists-sync"
        return (
            f" (проверьте API-токен и права {scopes}; "
            "для защищённого Caddy также проверьте Auth Portal X-Api-Key)"
        )
    if 300 <= status < 400:
        return (
            " (редиректы отключены; проверьте URL панели и, для защищённого "
            "Caddy, Auth Portal X-Api-Key)"
        )
    if status == 413 and scopes is None:
        return (
            " (тело запроса слишком велико: увеличьте лимит тела запроса в "
            "обратном прокси или выберите более высокий уровень IPsum; "
            "список не был усечён)"
        )
    return ""


def _content_length(response: Any) -> int | None:
    """Chunked framing takes precedence over a declared Content-Length."""
    headers = getattr(response, "headers", None)
    get_header = getattr(headers, "get", None)
    if get_header is None or getattr(response, "chunked", False) is True:
        return None
    encoding = get_header("Transfer-Encoding")
    if isinstance(encoding, str) and "chunked" in encoding.lower():
        return None
    raw = get_header("Content-Length")
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw.isascii() or not raw.isdecimal():
        return None
    try:
        return int(raw, 10)
    except ValueError:
        return None


def _read_stream(response: Any, *, what: str, status: int) -> bytes:
    """Read a successful feed GET in chunks and report human-readable progress."""
    expected = _content_length(response)
    if expected is not None and expected > MAX_BODY_BYTES:
        raise SyncError(
            f"{what}: объявленный размер ответа {expected} байт превышает "
            f"предел {MAX_BODY_BYTES // (1024 * 1024)} МиБ"
        )
    _stage(f"{what}: скачивание", detail=True)
    started = time.monotonic()
    read1 = getattr(response, "read1", None)
    reader = read1 if callable(read1) else response.read
    body = bytearray()
    next_percent = PROGRESS_PERCENT_STEP
    next_bytes = 0  # Show the first block, then at most one update per MiB.
    while chunk := reader(READ_CHUNK_BYTES):
        body.extend(chunk)
        total = len(body)
        LOGGER.debug("Передача", extra={"transfer": (total, expected, started)})
        if total > MAX_BODY_BYTES:
            raise SyncError(
                f"{what}: тело ответа превышает предел "
                f"{MAX_BODY_BYTES // (1024 * 1024)} МиБ"
            )
        if expected is None:
            if total >= next_bytes:
                LOGGER.info("%s: скачано %d байт", what, total)
                next_bytes = (
                    total // PROGRESS_UNKNOWN_STEP_BYTES + 1
                ) * PROGRESS_UNKNOWN_STEP_BYTES
        elif total < expected:
            percent = total * 100 // expected
            if percent >= next_percent:
                LOGGER.info("%s: скачано %d из %d байт (%d%%)", what, total, expected, percent)
                next_percent = (percent // PROGRESS_PERCENT_STEP + 1) * PROGRESS_PERCENT_STEP

    total = len(body)
    if expected is None:
        LOGGER.info("%s: загрузка завершена, %d байт (HTTP %d)", what, total, status)
    elif total < expected:
        raise SyncError(
            f"{what}: загрузка оборвана: получено {total} из {expected} байт "
            "(Content-Length не совпал)"
        )
    elif total > expected:
        raise SyncError(
            f"{what}: сервер передал {total} байт, хотя Content-Length указывает {expected}"
        )
    else:
        LOGGER.info("%s: загрузка завершена, %d байт (100%%, HTTP %d)", what, total, status)
    return bytes(body)


def _read_body(response: Any) -> bytes:
    # A bounded read can return a short body without raising IncompleteRead.
    expected = _content_length(response)
    body = response.read(MAX_BODY_BYTES + 1)
    if expected is not None and len(body) <= MAX_BODY_BYTES and len(body) != expected:
        raise http.client.IncompleteRead(body)
    return body


def _read_error_body(response: urllib.error.HTTPError) -> bytes:
    # Keep the HTTP status and hints, but never trust a partial error code.
    try:
        body = _read_body(response)
    except (OSError, http.client.HTTPException, ValueError):
        return b""
    return body if body and len(body) <= MAX_BODY_BYTES else b""


def _retry_delay(value: str | None, attempt: int) -> float:
    if value:
        value = value.strip()
        if value.isascii() and value.isdecimal():
            return min(float(value), MAX_RETRY_DELAY)
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is not None:
                return min(max(0, date.timestamp() - time.time()), MAX_RETRY_DELAY)
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return 2 ** attempt


def _request(
    opener: Any,
    method: str,
    url: str,
    *,
    what: str,
    panel: _PanelSettings | None = None,
    payload: dict[str, object] | None = None,
    accept: str = "application/json",
    cached: _Response | None = None,
) -> _Response:
    headers = {"Accept": accept, "User-Agent": USER_AGENT}
    data: bytes | None = None
    if payload is not None:
        _stage(f"{what}: подготовка JSON", detail=True)
        try:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            raise SyncError(
                f"{what}: не удалось закодировать JSON-запрос"
            ) from None
        headers["Content-Type"] = "application/json"
    if panel is not None:
        headers["Authorization"] = f"Bearer {panel.token}"
        if panel.caddy_api_key is not None:
            headers["X-Api-Key"] = panel.caddy_api_key
    elif cached is not None:
        if cached.etag:
            headers["If-None-Match"] = cached.etag
        if cached.modified:
            headers["If-Modified-Since"] = cached.modified
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    sending = f"отправка {_size(len(data))}, " if data else "подключение, "
    _stage(f"{what}: {sending}ожидание ответа", detail=panel is not None and method != "DELETE")
    retryable = method == "GET" or (
        method == "POST" and panel is not None and url == f"{panel.lists_url}/actions/sync"
    )
    retries = MAX_RETRIES if retryable else 0
    for attempt in range(retries + 1):
        try:
            result = _request_once(opener, request, what, stream=panel is None and method == "GET")
        except (OSError, http.client.HTTPException) as exc:
            transient = isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))
            if attempt == retries or not transient:
                reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                label = exc if isinstance(reason, str) else reason
                raise SyncError(
                    f"{what}: ошибка сети ({_error_kind(label)}). Проверьте подключение и DNS."
                ) from None
            delay = _retry_delay(None, attempt)
        else:
            if result.status not in RETRY_STATUSES or attempt == retries:
                return result
            delay = _retry_delay(result.retry_after, attempt)
        LOGGER.info("%s: повтор %d из %d через %.1f с", what, attempt + 1, retries, delay)
        time.sleep(delay)
    raise AssertionError("unreachable")


def _request_once(
    opener: Any, request: urllib.request.Request, what: str, *, stream: bool
) -> _Response:
    try:
        response = opener.open(request, timeout=HTTP_TIMEOUT)
    except urllib.error.HTTPError as exc:
        response = exc
    try:
        _stage(f"{what}: чтение ответа", detail=True)
        headers = getattr(response, "headers", None) or {}
        status = getattr(response, "status", None)
        if status is None:
            status = response.getcode()
        if status is None:
            raise SyncError(f"{what}: ответ не содержит HTTP-статус")
        status_code = int(status)
        if status_code == 304:
            # Content-Length on a 304 describes the original representation.
            return _Response(status_code, b"")
        if isinstance(response, urllib.error.HTTPError):
            return _Response(
                status_code, _read_error_body(response), retry_after=headers.get("Retry-After")
            )
        if stream and status_code == 200:
            body = _read_stream(response, what=what, status=status_code)
        else:
            body = _read_body(response)
    except http.client.IncompleteRead:
        raise SyncError(f"{what}: сервер прервал передачу ответа") from None
    finally:
        with suppress(Exception):
            response.close()
    if len(body) > MAX_BODY_BYTES:
        raise SyncError(
            f"{what}: тело ответа превышает предел "
            f"{MAX_BODY_BYTES // (1024 * 1024)} МиБ"
        )
    return _Response(status_code, body, headers.get("ETag"), headers.get("Last-Modified"),
                     headers.get("Retry-After"))


def _panel_json(response: _Response) -> object:
    # Allow a BOM on list replies, but require plain UTF-8 for API error codes.
    encoding = "utf-8-sig" if response.status in (200, 201) else "utf-8"
    try:
        return json.loads(response.body.decode(encoding))
    except (ValueError, RecursionError):
        return None


def _error_code(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    code = payload.get("errorCode")
    if not isinstance(code, str) and isinstance(nested := payload.get("response"), dict):
        code = nested.get("errorCode")
    return code if isinstance(code, str) else None


def _normalize_entry(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise _InvalidEntry("пустая запись")
    if "%" in text:
        raise _InvalidEntry("zone-id (%eth0) не допускаются")
    try:
        if "/" not in text:
            return str(ipaddress.ip_address(text))
        network = ipaddress.ip_network(text, strict=True)
    except ValueError:
        raise _InvalidEntry("не IP-адрес и не CIDR") from None
    if network.prefixlen == 0:
        raise _InvalidEntry("префикс /0 не допускается")
    if network.prefixlen == network.max_prefixlen:
        return str(network.network_address)
    return str(network)


def _parse_entries(text: str, *, addresses_only: bool = False) -> tuple[str, ...]:
    entries: set[str] = set()
    lines = text.splitlines()
    for lineno, line in enumerate(lines, 1):
        if lineno % 8192 == 0:
            _stage(f"Проверка адресов: строк {lineno - 1}/{len(lines)}", detail=True)
        value = line.strip() if addresses_only else line.split("#", 1)[0].strip()
        if not value:
            continue
        try:
            if addresses_only and "/" in value:
                raise _InvalidEntry("ожидался отдельный IP-адрес")
            entries.add(_normalize_entry(value))
        except _InvalidEntry as exc:
            raise _InvalidEntry(
                f"строка {lineno}: недопустимая запись ({exc})"
            ) from None
    return tuple(sorted(entries))


def _load_exclusions(path: Path | None) -> tuple[str, ...]:
    if path is None:
        return ()
    try:
        return _parse_entries(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError):
        raise SettingsError(
            "не удалось прочитать файл исключений как UTF-8"
        ) from None
    except _InvalidEntry as exc:
        raise SettingsError(f"файл исключений: {exc}") from None


def _summarize_range(
    start: ipaddress.IPv4Address | ipaddress.IPv6Address,
    end: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> Sequence[str]:
    return [
        str(net.network_address) if net.prefixlen == net.max_prefixlen else str(net)
        for net in ipaddress.summarize_address_range(start, end)
    ]


def _without_exclusions(
    items: tuple[str, ...], exclusions: tuple[str, ...]
) -> tuple[str, ...]:
    if not exclusions:
        return items

    ipv4: list[ipaddress.IPv4Network] = []
    ipv6: list[ipaddress.IPv6Network] = []
    for entry in exclusions:
        network = ipaddress.ip_network(entry)
        if isinstance(network, ipaddress.IPv4Network):
            ipv4.append(network)
        else:
            ipv6.append(network)
    spans = {
        version: [
            (int(network.network_address), int(network.broadcast_address))
            for network in collapsed
        ]
        for version, collapsed in (
            (4, ipaddress.collapse_addresses(ipv4)),
            (6, ipaddress.collapse_addresses(ipv6)),
        )
    }

    kept: set[str] = set()
    for index_item, item in enumerate(items):
        if index_item and index_item % 8192 == 0:
            _stage(f"Исключения: {index_item}/{len(items)}", detail=True)
        network = ipaddress.ip_network(item)
        start, end = int(network.network_address), int(network.broadcast_address)
        excluded = spans[network.version]
        index = bisect_left(excluded, start, key=lambda span: span[1])
        if index == len(excluded) or excluded[index][0] > end:
            kept.add(item)
            continue

        # Convert only the surviving intervals back to CIDRs; never enumerate IPs.
        address = type(network.network_address)
        while index < len(excluded) and excluded[index][0] <= end:
            low, high = excluded[index]
            if start < low:
                kept.update(_summarize_range(address(start), address(low - 1)))
            start = high + 1
            index += 1
        if start <= end:
            kept.update(_summarize_range(address(start), address(end)))
    return tuple(sorted(kept))


def _collapse_entries(entries: tuple[str, ...]) -> tuple[str, ...]:
    v4: list[ipaddress.IPv4Network] = []
    v6: list[ipaddress.IPv6Network] = []
    for entry in entries:
        net = ipaddress.ip_network(entry)
        if isinstance(net, ipaddress.IPv4Network):
            v4.append(net)
        else:
            v6.append(net)
    result: list[str] = []
    collapsed: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = [
        *ipaddress.collapse_addresses(v4),
        *ipaddress.collapse_addresses(v6),
    ]
    for network in collapsed:
        if network.prefixlen == 0:
            # The panel validator forbids /0 even when both halves are present.
            result.extend(map(str, network.subnets()))
        elif network.prefixlen == network.max_prefixlen:
            result.append(str(network.network_address))
        else:
            result.append(str(network))
    return tuple(sorted(result))


def _download_feed(
    opener: Any, url: str, source: str, accept: str, cached: _Response | None = None
) -> _Response:
    response = _request(opener, "GET", url, what=source, accept=accept, cached=cached)
    if response.status == 304 and cached is not None:
        return cached
    if response.status != 200:
        raise SyncError(f"{source}: сервер вернул HTTP {response.status}"
                        + ("; превышен лимит запросов" if response.status == 429 else ""))
    return response


def _decode_feed(body: bytes, source: str) -> str:
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SyncError(f"{source}: ответ не является корректным UTF-8") from None


def _valid_validator(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 1024 and value.isascii() and value.isprintable()


def _read_cached_blob(path: Path) -> tuple[bytes, bytes] | None:
    try:
        with path.open("rb") as cached:
            digest = cached.read(32)
            metadata = cached.readline(8192)
            body = cached.read(MAX_BODY_BYTES + 1)
        if len(digest) != 32 or not body or len(body) > MAX_BODY_BYTES or not metadata.endswith(b"\n"):
            return None
        checksum = hashlib.sha256(metadata)
        checksum.update(body)
        if checksum.digest() != digest:
            return None
        return metadata, body
    except OSError:
        return None


def _write_cached_blob(path: Path, body: bytes, metadata: bytes = b"\n") -> None:
    checksum = hashlib.sha256(metadata)
    checksum.update(body)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        temp = Path(pending.name)
        try:
            pending.write(checksum.digest())
            pending.write(metadata)
            pending.write(body)
            pending.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def _read_feed_cache(path: Path) -> _Response | None:
    blob = _read_cached_blob(path)
    if blob is None:
        return None
    metadata, body = blob
    try:
        fields = json.loads(metadata)
    except (ValueError, RecursionError):
        return None
    if not isinstance(fields, list) or len(fields) != 2 or not any(fields):
        return None
    if any(value is not None and not _valid_validator(value) for value in fields):
        return None
    return _Response(200, body, *fields)


def _save_feed_cache(path: Path, response: _Response, source: str) -> None:
    fields = [v if _valid_validator(v) else None for v in (response.etag, response.modified)]
    try:
        if not any(fields):
            path.unlink(missing_ok=True)
            return
        # Publish validators and the validated body together, even across concurrent runs.
        _write_cached_blob(path, response.body, json.dumps(fields).encode() + b"\n")
    except OSError:
        LOGGER.warning("%s: не удалось сохранить кэш", source)


def _fetch_feed(
    opener: Any, url: str, source: str, *, addresses_only: bool = False,
    cache_directory: str | None = None,
) -> tuple[str, ...]:
    path = None
    cached = None
    if cache_directory:
        path = Path(cache_directory) / (hashlib.sha256(url.encode()).hexdigest() + ".feed")
        cached = _read_feed_cache(path)
    accept = "text/plain; charset=utf-8"
    response = _download_feed(opener, url, source, accept, cached)
    try:
        entries = _parse_text_feed(response.body, source, addresses_only)
    except SyncError:
        if response is not cached:
            raise
        response = _download_feed(opener, url, source, accept)
        entries = _parse_text_feed(response.body, source, addresses_only)
    if path and response is not cached:
        _save_feed_cache(path, response, source)
    LOGGER.info("Источник: %s · записей: %d", source, len(entries))
    return entries


def _parse_text_feed(body: bytes, source: str, addresses_only: bool) -> tuple[str, ...]:
    try:
        _stage(f"{source}: проверка и сортировка адресов", detail=True)
        entries = _parse_entries(_decode_feed(body, source), addresses_only=addresses_only)
    except _InvalidEntry as exc:
        raise SyncError(f"{source}: {exc}") from None
    if not entries:
        raise SyncError(f"{source}: не найдено ни одной записи")
    return entries


def _parse_spamhaus_feed(body: bytes, version: int, source: str) -> tuple[str, ...]:
    _stage(f"{source}: проверка подсетей", detail=True)
    if len(body) > MAX_BODY_BYTES:
        raise SyncError(f"{source}: превышен допустимый размер списка")
    entries: list[str] = []
    metadata = None
    min_prefix = {4: 8, 6: 16}[version]
    for lineno, line in enumerate(_decode_feed(body, source).splitlines(), 1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            if not isinstance(record, dict) or metadata is not None:
                raise ValueError
            if record.get("type") == "metadata":
                metadata = record
                continue
            cidr = record.get("cidr")
            if not isinstance(cidr, str) or "/" not in cidr:
                raise ValueError
            normalized = _normalize_entry(cidr)
            network = ipaddress.ip_network(normalized)
            if network.version != version or network.prefixlen < min_prefix:
                raise ValueError
            entries.append(normalized)
        except (ValueError, RecursionError):
            raise SyncError(f"{source}: строка {lineno}: некорректная запись DROP") from None
    records = metadata.get("records", len(entries)) if metadata else None
    if not entries or type(records) is not int or records != len(entries):
        raise SyncError(f"{source}: пустой или неполный список DROP")
    return tuple(sorted(set(entries)))


def _cached_spamhaus_feed(
    opener: Any, url: str, source: str, version: int, cache: Path
) -> tuple[str, ...]:
    # Only the Linux systemd units supply this cache directory.
    import fcntl

    _stage(f"{source}: ожидание доступа к кэшу", detail=True)
    path = cache / f"drop_v{version}.json"
    try:
        with path.with_suffix(".lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                mtime = path.stat().st_mtime
            except FileNotFoundError:
                mtime = None
            if mtime is not None and 0 <= time.time() - mtime < SPAMHAUS_CACHE_SECONDS:
                _stage(f"{source}: чтение из кэша")
                blob = _read_cached_blob(path)
                if blob is not None:
                    try:
                        entries = _parse_spamhaus_feed(blob[1], version, source)
                    except SyncError:
                        pass
                    else:
                        LOGGER.info("Источник: %s · кэш · подсетей: %d", source, len(entries))
                        return entries
                LOGGER.warning("%s: кэш повреждён, повторная загрузка", source)
            body = _download_feed(opener, url, source, "application/json").body
            entries = _parse_spamhaus_feed(body, version, source)
            _stage(f"{source}: сохранение кэша", detail=True)
            _write_cached_blob(path, body)
            LOGGER.info("Источник: %s · подсетей: %d", source, len(entries))
            return entries
    except OSError as exc:
        raise SyncError(f"{source}: ошибка доступа к кэшу ({_error_kind(exc)})") from None


def _fetch_spamhaus(opener: Any, cache_directory: str | None) -> tuple[str, ...]:
    entries: list[str] = []
    for version in (4, 6):
        source = f"Spamhaus DROP IPv{version}"
        url = SPAMHAUS_URL_TEMPLATE.format(version=version)
        if cache_directory:
            networks = _cached_spamhaus_feed(opener, url, source, version, Path(cache_directory))
        else:
            body = _download_feed(opener, url, source, "application/json").body
            networks = _parse_spamhaus_feed(body, version, source)
            LOGGER.info("Источник: %s · подсетей: %d", source, len(networks))
        entries.extend(networks)
    return tuple(sorted(entries))


def _parse_list_config(
    payload: object, expected_name: str, what: str
) -> dict[str, object]:
    if payload is None:
        raise SyncError(f"{what}: ответ не является корректным UTF-8 JSON")
    if not isinstance(payload, dict):
        raise SyncError(f"{what}: неожиданная структура ответа")
    response = payload.get("response")
    if not isinstance(response, dict):
        raise SyncError(f"{what}: ответ не содержит общий список")
    if response.get("name") != expected_name:
        raise SyncError(f"{what}: имя в ответе не совпадает с {expected_name}")
    config = response.get("config")
    if not isinstance(config, dict) or config.get("type") != "ipList":
        raise SyncError(f"{what}: общий список не имеет типа ipList")
    return config


def _parse_list_items(config: dict[str, object], what: str) -> tuple[str, ...]:
    items = config.get("items")
    if not isinstance(items, list):
        raise SyncError(f"{what}: config.items не является списком")
    normalized: list[str] = []
    for index, item in enumerate(items, 1):
        if not isinstance(item, str):
            raise SyncError(f"{what}: элемент {index} не является строкой")
        try:
            normalized.append(_normalize_entry(item))
        except _InvalidEntry as exc:
            raise SyncError(f"{what}: элемент {index} недопустим ({exc})") from None
    # Ignore order, but keep duplicates so a repeated panel item still needs repair.
    normalized.sort()
    return tuple(normalized)


def _is_missing(response: _Response) -> bool:
    return response.status == 404 and _error_code(_panel_json(response)) == "A245"


def _lookup_list_config(
    opener: Any, panel: _PanelSettings, name: str
) -> dict[str, object] | None:
    query = urllib.parse.urlencode({"name": name})
    url = f"{panel.lists_url}/by-name?{query}"
    what = f"общий список {name}"
    response = _request(opener, "GET", url, what=what, panel=panel)
    _stage(f"{name}: проверка ответа панели", detail=True)
    if _is_missing(response):
        return None
    if response.status == 404:
        raise SyncError(
            f"{what}: HTTP 404; ожидался код A245 для отсутствующего списка; "
            "проверьте маршрут панели и прокси"
        )
    if response.status != 200:
        raise SyncError(
            f"{what}: HTTP {response.status}"
            f"{_http_hint(response.status, 'shared-lists-get')}"
        )
    return _parse_list_config(_panel_json(response), name, what)


def _read_list(opener: Any, panel: _PanelSettings, name: str) -> _ListState:
    config = _lookup_list_config(opener, panel, name)
    if config is None:
        return _ListState(name=name, exists=False, items=())
    items = _parse_list_items(config, f"общий список {name}")
    return _ListState(name=name, exists=True, items=items)


def _write_list(opener: Any, panel: _PanelSettings, plan: _Plan) -> None:
    name = plan.state.name
    method, expected_status = WRITE_METHODS[plan.action]
    what = f"общий список {name}"
    _stage(f"{name}: " + ("создание списка" if plan.action == "create" else "замена всех записей"))
    response = _request(
        opener,
        method,
        panel.lists_url,
        what=what,
        panel=panel,
        payload={"name": name, "config": {"type": "ipList", "items": plan.items}},
    )
    payload = _panel_json(response)
    if plan.action == "create" and _error_code(payload) == "A246":
        raise SyncError(
            f"{what}: список уже создан другим процессом (A246); в этом запуске "
            "ничего не перезаписано; следующий запуск прочитает текущее состояние"
        )
    if response.status != expected_status:
        raise SyncError(
            f"{what}: {method} вернул HTTP {response.status}"
            f"{_http_hint(response.status)}"
        )
    write_context = f"{what}, ответ на запись"
    config = _parse_list_config(payload, name, write_context)
    if _parse_list_items(config, write_context) != plan.items:
        raise SyncError(f"{what}: ответ на запись не совпадает с отправленными записями")
    LOGGER.info(
        "общий список %s: %s принято (HTTP %d), записей — %d",
        name,
        plan.title,
        response.status,
        len(plan.items), extra={"journal": True},
    )


def _request_sync(opener: Any, panel: _PanelSettings, name: str) -> None:
    what = f"синхронизация {name}"
    response = _request(
        opener,
        "POST",
        f"{panel.lists_url}/actions/sync",
        what=what,
        panel=panel,
        payload={"name": name},
    )
    if response.status != 202:
        raise SyncError(
            f"{what}: запрос синхронизации вернул HTTP {response.status}"
            f"{_http_hint(response.status)}"
        )
    LOGGER.info("RWP-QUEUED %s", name)


def _delete_panel_lists(opener: Any, panel: _PanelSettings, blocklist_de_ssh: bool) -> None:
    # Check all identities before sending any DELETE; never delete another list type.
    managed = DEFAULT_LIST_NAMES + ((BLOCKLIST_DE_SSH_NAME,) if blocklist_de_ssh else ())
    _stage("Проверка списков перед удалением: " + ", ".join(managed))
    names = [
        name for name in managed
        if _lookup_list_config(opener, panel, name) is not None
    ]
    if not names:
        LOGGER.info("В панели нет управляемых списков.")
    for name in names:
        what = f"удаление общего списка {name}"
        response = _request(
            opener,
            "DELETE",
            panel.lists_url,
            what=what,
            panel=panel,
            payload={"name": name},
        )
        if response.status == 204:
            LOGGER.info("общий список %s: удалён из панели", name)
        elif _is_missing(response):
            LOGGER.info("общий список %s: уже отсутствует", name)
        else:
            raise SyncError(
                f"{what}: DELETE вернул HTTP {response.status}"
                f"{_http_hint(response.status, 'shared-lists-delete')}"
            )


def _make_plan(state: _ListState, desired: tuple[str, ...], excluded: int = 0) -> _Plan:
    action: _Action
    if not state.exists:
        action = "create"
    elif state.items != desired:
        action = "update"
    else:
        action = "unchanged"
    return _Plan(state=state, items=desired, action=action, excluded=excluded)


def _plan_lists(opener: Any, settings: Settings) -> tuple[_Plan, ...]:
    level = settings.ipsum_level
    _stage("Загрузка источников", detail=True)
    # Finish every download before reading the panel, and every lookup before writing.
    feeds = {
        IPSUM_LIST_NAME: _fetch_feed(
            opener, IPSUM_URL_TEMPLATE.format(level=level), f"IPsum, уровень {level}",
            cache_directory=settings.cache_directory,
        ),
        GIST_LIST_NAME: _fetch_feed(
            opener, GIST_URL, "чёрный список Gist", cache_directory=settings.cache_directory
        ),
        SPAMHAUS_LIST_NAME: _fetch_spamhaus(opener, settings.cache_directory),
    }
    if settings.blocklist_de_ssh:
        ssh = _fetch_feed(
            opener, BLOCKLIST_DE_SSH_URL, "blocklist.de SSH", addresses_only=True,
            cache_directory=settings.cache_directory,
        )
        # Compare normalized hosts directly. Only CIDRs need network arithmetic.
        _stage("blocklist.de SSH: исключение адресов IPsum")
        ipsum = feeds[IPSUM_LIST_NAME]
        remaining = tuple(sorted(set(ssh).difference(ipsum)))
        networks = tuple(entry for entry in ipsum if "/" in entry)
        unique = _without_exclusions(remaining, networks)
        LOGGER.info("blocklist.de SSH: уже в IPsum — %d, осталось до исключений — %d",
                    len(ssh) - len(unique), len(unique))
        feeds[BLOCKLIST_DE_SSH_NAME] = unique
    plans = []
    for index, (name, items) in enumerate(feeds.items(), 1):
        _stage(f"Панель {index}/{len(feeds)}: чтение {name}")
        state = _read_list(opener, settings.panel, name)
        _stage(f"{name}: исключения и сравнение", detail=True)
        desired = _without_exclusions(items, settings.exclusions)
        # Subtracting a host may split a CIDR. Count affected source rows, not net loss.
        affected = len(set(items).difference(desired)) if settings.exclusions else 0
        plans.append(_make_plan(state, _collapse_entries(desired), affected))
    return tuple(plans)


def _changes(plan: _Plan) -> tuple[int, int, int, int]:
    before = set(plan.state.items)
    after = set(plan.items)
    added = after - before
    removed = before - after
    added_networks = sum("/" in item for item in added)
    removed_networks = sum("/" in item for item in removed)
    return (len(added) - added_networks, len(removed) - removed_networks,
            added_networks, removed_networks)


def _summary(plans: Sequence[_Plan], *, preview: bool) -> None:
    changes = [_changes(plan) for plan in plans]
    LOGGER.debug("Сводка", extra={"pause": True})
    stream = sys.stdout if preview else sys.stderr
    width = _width(stream)
    print("\nПлан · без записи" if preview else "\nСписки в панели", file=stream)
    actions = {"create": "создан", "update": "обновлён", "unchanged": "без изменений"}
    for plan, (plus, minus, nets_in, nets_out) in zip(plans, changes):
        action = plan.title if preview else actions[plan.action]
        counts = f"{len(plan.state.items)} → {len(plan.items)}"
        delta = f"+{plus + nets_in}  −{minus + nets_out}"
        row = f"  {plan.state.name:20}  {counts:>11}  {delta:>10}  {action}"
        if len(row) > width:
            row = f"  {plan.state.name}  {action}\n    {counts}  {delta}"
        print(row, file=stream)
        if plan.excluded:
            print(f"    Записей с исключениями: {plan.excluded}", file=stream)
    stream.flush()


def _apply_plans(opener: Any, panel: _PanelSettings, plans: Sequence[_Plan]) -> None:
    accepted: list[str] = []
    try:
        for plan in plans:
            if plan.action == "unchanged":
                LOGGER.info(
                    "общий список %s: без изменений, записей — %d",
                    plan.state.name,
                    len(plan.items), extra={"journal": True},
                )
            else:
                _write_list(opener, panel, plan)
                accepted.append(f"{plan.state.name} ({plan.title})")
            _stage(f"{plan.state.name}: подсчёт изменений", detail=True)
            LOGGER.info("RWP-CHANGES %s %d %d %d %d", plan.state.name, *_changes(plan))
            LOGGER.info("RWP-RESULT %s %s %d %d %d", plan.state.name, plan.action,
                        len(plan.state.items), len(plan.items), plan.excluded)
    except SyncError as exc:
        LOGGER.error("%s", exc)
        if accepted:
            raise SyncError(
                f"панель успела принять изменения до ошибки: {', '.join(accepted)}; "
                "синхронизация не запрашивалась"
            ) from None
        raise SyncError(
            "панель не подтвердила запись изменений; синхронизация не запрашивалась"
        ) from None


def _sync_all(opener: Any, panel: _PanelSettings, plans: Sequence[_Plan]) -> None:
    failed: list[str] = []
    for index, plan in enumerate(plans, 1):
        name = plan.state.name
        _stage(f"Синхронизация {index}/{len(plans)}: {name}")
        try:
            _request_sync(opener, panel, name)
        except SyncError as exc:
            LOGGER.error("%s", exc)
            failed.append(name)
    if failed:
        raise SyncError(
            f"В очереди: {len(plans) - len(failed)} из {len(plans)}. Нет подтверждения: {', '.join(failed)}. "
            "Проверьте очередь в панели."
        )
    LOGGER.info(
        "Запросы в очереди (HTTP 202). Применение на нодах не подтверждено."
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    opener: Any | None = None,
) -> int:
    """Run the synchronizer and return a process exit code.

    ``argv`` excludes the program name (like ``argparse.parse_args``).
    ``environ`` and ``opener`` are injection points for tests.
    """
    if argv is None:
        argv = sys.argv[1:]
    if environ is None:
        environ = os.environ
    try:
        args = _parse_args(argv)
    except _UsageError as exc:
        hints = {
            "--delete-panel-lists": "Удаление несовместимо с проверкой, уровнем IPsum и исключениями.",
            "--ipsum-level": "Укажите уровень IPsum от 1 до 8.",
            "--blocklist-de-ssh": "Укажите on или off для --blocklist-de-ssh.",
            "--exclusions-file": "Укажите путь к файлу исключений.",
        }
        hint = next((hint for key, hint in hints.items() if key in str(exc)), "Проверьте параметры.")
        LOGGER.error("%s Справка: python3 sync_shared_lists.py --help", hint)
        return 2
    except SystemExit as exc:  # --help
        return int(exc.code or 0)

    try:
        _stage("Чтение настроек")
        panel = _load_panel_settings(environ)
        ssh = args.blocklist_de_ssh or environ.get("BLOCKLIST_DE_SSH", "off")
        if ssh not in ("on", "off"):
            raise SettingsError("BLOCKLIST_DE_SSH должен быть on или off")
        if opener is None:
            opener = _build_opener()
        if args.delete_panel_lists:
            _delete_panel_lists(opener, panel, ssh == "on")
            return 0

        settings = Settings(
            panel=panel,
            ipsum_level=_resolve_level(args.ipsum_level, environ),
            exclusions=_load_exclusions(args.exclusions_file),
            cache_directory=environ.get("CACHE_DIRECTORY"),
            blocklist_de_ssh=ssh == "on",
        )
        plans = _plan_lists(opener, settings)
        if args.dry_run:
            _stage("Расчёт изменений", detail=True)
            if sys.stdout.isatty() or environ.get("INVOCATION_ID"):
                _summary(plans, preview=True)
                return 0
            # Keep the original line protocol for redirected dry-run consumers.
            for plan in plans:
                print(
                    f"{plan.state.name}: записей — {len(plan.items)}; "
                    f"действие — {plan.title}", flush=True
                )
            return 0

        _apply_plans(opener, panel, plans)
        if sys.stderr.isatty():
            _summary(plans, preview=False)
        _sync_all(opener, panel, plans)
    except SettingsError as exc:
        LOGGER.error("ошибка конфигурации: %s", exc)
        return 2
    except SyncError as exc:
        LOGGER.error("%s", exc)
        return 1
    return 0


def _cli() -> int:
    progress = _Progress()
    LOGGER.setLevel(logging.DEBUG)
    LOGGER.addHandler(progress)
    progress.thread.start()
    try:
        return main()
    except KeyboardInterrupt:
        progress.clear()
        print("Прервано. Проверьте состояние списков в панели перед повторным запуском.",
              file=sys.stderr)
        return 130
    finally:
        progress.stop.set()
        progress.thread.join()
        progress.clear()
        LOGGER.removeHandler(progress)


if __name__ == "__main__":
    raise SystemExit(_cli())
