#!/usr/bin/env python3
"""Synchronize IPsum, a Gist blacklist and Spamhaus DROP into Remnawave shared lists.

The script targets Remnawave 3.4.0+ and uses only the Python standard library.
Every run discovers the current list contents through the panel API.
Only the Spamhaus source files are cached in systemd installations.
"""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_left
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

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
MANAGED_LIST_NAMES = (IPSUM_LIST_NAME, GIST_LIST_NAME, SPAMHAUS_LIST_NAME)
SPAMHAUS_URL_TEMPLATE = "https://www.spamhaus.org/drop/drop_v{version}.json"
SPAMHAUS_CACHE_SECONDS = 24 * 60 * 60
DEFAULT_IPSUM_LEVEL = 3
VALID_IPSUM_LEVELS = tuple(range(1, 9))
MAX_BODY_BYTES = 16 * 1024 * 1024
HTTP_TIMEOUT = 30
TOKEN_FILE_NAME = "remnawave-token"
CADDY_KEY_FILE_NAME = "remnawave-caddy-api-key"
USER_AGENT = "remnawave-ip-sync/1.0"
READ_CHUNK_BYTES = 64 * 1024
PROGRESS_PERCENT_STEP = 10
PROGRESS_UNKNOWN_STEP_BYTES = 1024 * 1024
ACTION_TITLES = {
    "create": "создание",
    "update": "обновление",
    "unchanged": "без изменений",
}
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
    def error(self, message: str) -> None:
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
    base_url: str
    token: str
    caddy_api_key: str | None


@dataclass(frozen=True)
class Settings:
    panel: _PanelSettings
    ipsum_level: int
    exclusions: tuple[str, ...]


@dataclass(frozen=True)
class _Response:
    status: int
    body: bytes


@dataclass(frozen=True)
class _ListState:
    name: str
    exists: bool
    items: tuple[str, ...]


@dataclass(frozen=True)
class _Plan:
    state: _ListState
    items: tuple[str, ...]
    action: str


def _action_title(action: str) -> str:
    return ACTION_TITLES.get(action, action)


def _error_kind(exc: BaseException) -> str:
    name = type(exc).__name__
    return ERROR_TITLES.get(name, name)


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirectHandler())


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = _ArgumentParser(
        prog="sync_shared_lists.py",
        description=(
            "Sync IPsum, the configured Gist blacklist and Spamhaus DROP "
            "to Remnawave shared lists."
        ),
    )
    parser.add_argument(
        "--ipsum-level",
        type=int,
        choices=VALID_IPSUM_LEVELS,
        metavar="{1,2,3,4,5,6,7,8}",
        help=(
            "IPsum level (an address appears in at least N source lists). "
            "Overrides IPSUM_LEVEL; the default is 3."
        ),
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and compare, print the plan, and make no changes.",
    )
    action.add_argument(
        "--delete-panel-lists",
        action="store_true",
        help="Delete all managed lists from the panel without downloading feeds.",
    )
    parser.add_argument(
        "--exclusions-file",
        type=Path,
        metavar="PATH",
        help="Exclude IPs and CIDRs in this file from all managed lists (one per line).",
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
    raw = environ.get("REMNAWAVE_URL", "")
    if not raw.strip():
        raise SettingsError("REMNAWAVE_URL не задан")
    raw = raw.strip()
    if any(char.isspace() for char in raw):
        raise SettingsError("REMNAWAVE_URL не должен содержать пробелы")
    try:
        parsed = urllib.parse.urlsplit(raw)
        hostname = parsed.hostname
        parsed.port  # validate a host/port pair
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
            "REMNAWAVE_URL не должен содержать query-параметры или fragment"
        )
    path = parsed.path.rstrip("/")
    if path.lower() == "/api" or path.lower().endswith("/api"):
        raise SettingsError("REMNAWAVE_URL не должен оканчиваться на /api")
    return urllib.parse.urlunsplit(("https", parsed.netloc, path, "", ""))


def _load_credential(
    environ: Mapping[str, str], env_name: str, filename: str
) -> str | None:
    value = environ.get(env_name)
    if value is None:
        directory = environ.get("CREDENTIALS_DIRECTORY")
        if directory:
            try:
                value = Path(directory, filename).read_text(encoding="utf-8")
            except FileNotFoundError:
                pass
            except (OSError, UnicodeError):
                raise SettingsError(
                    f"не удалось прочитать файл учётных данных {filename}"
                ) from None
        if value is None:
            # The additional Caddy credential is optional.
            return None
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
        base_url=_load_base_url(environ),
        token=token,
        caddy_api_key=_load_credential(
            environ, "REMNAWAVE_CADDY_API_KEY", CADDY_KEY_FILE_NAME
        ),
    )


def _http_hint(status: int, scopes: str | None = None) -> str:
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


def _is_chunked(response: Any) -> bool:
    """Detect chunked framing from the real response attribute or header."""
    if getattr(response, "chunked", None) is True:
        return True
    headers = getattr(response, "headers", None)
    get_header = getattr(headers, "get", None)
    if get_header is not None:
        encoding = get_header("Transfer-Encoding")
        if isinstance(encoding, str) and "chunked" in encoding.lower():
            return True
    return False


def _content_length(response: Any) -> int | None:
    """Return Content-Length unless chunked framing makes it meaningless."""
    if _is_chunked(response):
        return None
    headers = getattr(response, "headers", None)
    get_header = getattr(headers, "get", None)
    if get_header is None:
        return None
    raw = get_header("Content-Length")
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw or not raw.isascii() or not raw.isdecimal():
        return None
    try:
        value = int(raw, 10)
    except ValueError:
        return None
    if value < 0:
        return None
    return value


def _read_stream(response: Any, *, what: str, status: int) -> bytes:
    """Read a successful feed GET in chunks and report human-readable progress."""
    expected = _content_length(response)
    if expected is None:
        LOGGER.info("%s: скачивание начато, размер ответа неизвестен", what)
    else:
        LOGGER.info(
            "%s: скачивание начато, ожидается %d байт", what, expected
        )
        if expected > MAX_BODY_BYTES:
            raise SyncError(
                f"{what}: объявленный размер ответа {expected} байт превышает "
                f"предел {MAX_BODY_BYTES // (1024 * 1024)} МиБ"
            )

    read1 = getattr(response, "read1", None)
    reader = read1 if callable(read1) else response.read
    body = bytearray()
    total = 0
    next_percent = PROGRESS_PERCENT_STEP
    next_bytes = PROGRESS_UNKNOWN_STEP_BYTES
    first_unknown_block = True
    while True:
        chunk = reader(READ_CHUNK_BYTES)
        if not chunk:
            break
        body.extend(chunk)
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise SyncError(
                f"{what}: тело ответа превышает предел "
                f"{MAX_BODY_BYTES // (1024 * 1024)} МиБ"
            )
        if expected is not None and expected > 0:
            percent = total * 100 // expected
            if percent >= next_percent and percent < 100:
                LOGGER.info(
                    "%s: скачано %d из %d байт (%d%%)",
                    what,
                    total,
                    expected,
                    percent,
                )
                next_percent = (
                    percent // PROGRESS_PERCENT_STEP + 1
                ) * PROGRESS_PERCENT_STEP
        elif expected is None:
            # Also show the first block so a small slow response gets progress
            # before EOF, then at most one line per MiB.
            if first_unknown_block or total >= next_bytes:
                LOGGER.info("%s: скачано %d байт", what, total)
                first_unknown_block = False
                while next_bytes <= total:
                    next_bytes += PROGRESS_UNKNOWN_STEP_BYTES

    if expected is not None:
        if total < expected:
            raise SyncError(
                f"{what}: загрузка оборвана: получено {total} из {expected} байт "
                "(Content-Length не совпал)"
            )
        if total > expected:
            raise SyncError(
                f"{what}: сервер передал {total} байт, хотя Content-Length "
                f"указывает {expected}"
            )
        LOGGER.info(
            "%s: загрузка завершена, %d байт (100%%, HTTP %d)",
            what,
            total,
            status,
        )
    else:
        LOGGER.info(
            "%s: загрузка завершена, %d байт (HTTP %d)", what, total, status
        )
    return bytes(body)


def _request(
    opener: Any,
    method: str,
    url: str,
    *,
    what: str,
    panel: _PanelSettings | None = None,
    payload: Any | None = None,
    accept: str = "application/json",
    stream: bool = False,
) -> _Response:
    headers = {"Accept": accept, "User-Agent": USER_AGENT}
    data: bytes | None = None
    if payload is not None:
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
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        response = opener.open(request, timeout=HTTP_TIMEOUT)
    except urllib.error.HTTPError as exc:
        body = b""
        try:
            body = exc.read(MAX_BODY_BYTES + 1) or b""
        except Exception:
            body = b""
        finally:
            try:
                exc.close()
            except Exception:
                pass
        return _Response(status=int(exc.code), body=body)
    except (OSError, http.client.HTTPException) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        label = exc if isinstance(reason, str) else reason
        raise SyncError(
            f"{what}: ошибка сети ({_error_kind(label)})"
        ) from None
    try:
        status = getattr(response, "status", None)
        if status is None:
            status = response.getcode()
        if status is None:
            raise SyncError(f"{what}: ответ не содержит HTTP-статус")
        status_code = int(status)
        # Only successful feed GETs stream: panel calls stay bounded and quiet.
        if (
            stream
            and panel is None
            and method.upper() == "GET"
            and status_code == 200
        ):
            body = _read_stream(response, what=what, status=status_code)
        else:
            body = response.read(MAX_BODY_BYTES + 1)
    except http.client.IncompleteRead:
        raise SyncError(
            f"{what}: сервер прервал передачу ответа"
        ) from None
    except (OSError, http.client.HTTPException) as exc:
        raise SyncError(
            f"{what}: не удалось прочитать ответ ({_error_kind(exc)})"
        ) from None
    finally:
        close = getattr(response, "close", None)
        if close is not None:
            try:
                close()
            except Exception:
                pass
    if len(body) > MAX_BODY_BYTES:
        raise SyncError(
            f"{what}: тело ответа превышает предел "
            f"{MAX_BODY_BYTES // (1024 * 1024)} МиБ"
        )
    return _Response(status=int(status), body=body)


def _decode_json(body: bytes, what: str) -> Any:
    if len(body) > MAX_BODY_BYTES:
        raise SyncError(
            f"{what}: тело ответа превышает предел "
            f"{MAX_BODY_BYTES // (1024 * 1024)} МиБ"
        )
    try:
        return json.loads(body.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SyncError(
            f"{what}: ответ не является корректным UTF-8 JSON"
        ) from None


def _error_code(body: bytes) -> str | None:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if isinstance(payload, dict):
        code = payload.get("errorCode")
        if isinstance(code, str):
            return code
        response = payload.get("response")
        if isinstance(response, dict):
            code = response.get("errorCode")
            if isinstance(code, str):
                return code
    return None


def _normalize_entry(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise _InvalidEntry("пустая запись")
    if "%" in text:
        raise _InvalidEntry("zone-id (%eth0) не допускаются")
    try:
        if "/" in text:
            network = ipaddress.ip_network(text, strict=True)
            if network.prefixlen == 0:
                raise _InvalidEntry("префикс /0 не допускается")
            if network.prefixlen == network.max_prefixlen:
                return str(network.network_address)
            return str(network)
        return str(ipaddress.ip_address(text))
    except _InvalidEntry:
        raise
    except ValueError:
        raise _InvalidEntry("не IP-адрес и не CIDR") from None


def _parse_entries(text: str) -> tuple[str, ...]:
    entries: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        value = line.split("#", 1)[0].strip()
        if not value:
            continue
        try:
            entries.append(_normalize_entry(value))
        except _InvalidEntry as exc:
            raise _InvalidEntry(
                f"строка {lineno}: недопустимая запись ({exc})"
            ) from None
    return tuple(sorted(set(entries)))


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

    networks: dict[int, list[ipaddress.IPv4Network | ipaddress.IPv6Network]] = {4: [], 6: []}
    for entry in exclusions:
        network = ipaddress.ip_network(entry)
        networks[network.version].append(network)
    spans = {
        version: [
            (int(network.network_address), int(network.broadcast_address))
            for network in ipaddress.collapse_addresses(entries)
        ]
        for version, entries in networks.items()
    }

    kept: set[str] = set()
    for item in items:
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


def _parse_feed(text: str, source: str) -> tuple[str, ...]:
    try:
        entries = _parse_entries(text)
    except _InvalidEntry as exc:
        raise SyncError(f"{source}: {exc}") from None
    if not entries:
        raise SyncError(f"{source}: не найдено ни одной записи")
    return entries


def _download_feed(opener: Any, url: str, source: str, accept: str) -> bytes:
    response = _request(
        opener,
        "GET",
        url,
        what=source,
        accept=accept,
        stream=True,
    )
    if response.status != 200:
        raise SyncError(f"{source}: сервер вернул HTTP {response.status}")
    return response.body


def _decode_feed(body: bytes, source: str) -> str:
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SyncError(f"{source}: ответ не является корректным UTF-8") from None


def _fetch_feed(opener: Any, url: str, source: str) -> tuple[str, ...]:
    body = _download_feed(opener, url, source, "text/plain; charset=utf-8")
    entries = _parse_feed(_decode_feed(body, source), source)
    LOGGER.info("%s: записей после разбора — %d", source, len(entries))
    return entries


def _parse_spamhaus_feed(body: bytes, version: int, source: str) -> tuple[str, ...]:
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
    if not entries or metadata is None or metadata.get("records", len(entries)) != len(entries):
        raise SyncError(f"{source}: пустой или неполный список DROP")
    return tuple(sorted(set(entries)))


def _cached_spamhaus_feed(
    opener: Any, url: str, source: str, version: int, cache: Path
) -> tuple[str, ...]:
    # Only the Linux systemd units supply this cache directory.
    import fcntl

    path = cache / f"drop_v{version}.json"
    try:
        with path.with_suffix(".lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if path.exists():
                age = time.time() - path.stat().st_mtime
                if 0 <= age < SPAMHAUS_CACHE_SECONDS:
                    with path.open("rb") as cached:
                        body = cached.read(MAX_BODY_BYTES + 1)
                    return _parse_spamhaus_feed(body, version, source)
            body = _download_feed(opener, url, source, "application/json")
            entries = _parse_spamhaus_feed(body, version, source)
            pending = path.with_suffix(".tmp")
            try:
                pending.write_bytes(body)
                pending.replace(path)
            finally:
                pending.unlink(missing_ok=True)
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
            body = _download_feed(opener, url, source, "application/json")
            networks = _parse_spamhaus_feed(body, version, source)
        LOGGER.info("%s: записей после разбора — %d", source, len(networks))
        entries.extend(networks)
    return tuple(sorted(entries))


def _parse_list_config(
    payload: Any, expected_name: str, what: str
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise SyncError(f"{what}: неожиданная структура ответа")
    response = payload.get("response")
    if not isinstance(response, dict):
        raise SyncError(f"{what}: ответ не содержит общий список")
    if response.get("name") != expected_name:
        raise SyncError(
            f"{what}: имя в ответе не совпадает с {expected_name}"
        )
    config = response.get("config")
    if not isinstance(config, dict) or config.get("type") != "ipList":
        raise SyncError(f"{what}: общий список не имеет типа ipList")
    return config


def _parse_list_payload(
    payload: Any, expected_name: str, what: str
) -> tuple[str, ...]:
    return _parse_list_items(_parse_list_config(payload, expected_name, what), what)


def _parse_list_items(config: dict[str, Any], what: str) -> tuple[str, ...]:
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
            raise SyncError(
                f"{what}: элемент {index} недопустим ({exc})"
            ) from None
    return tuple(normalized)


def _lookup_list_config(
    opener: Any, panel: _PanelSettings, name: str
) -> dict[str, Any] | None:
    query = urllib.parse.urlencode({"name": name})
    url = f"{panel.base_url}/api/node-plugins/shared-lists/by-name?{query}"
    what = f"общий список {name}"
    LOGGER.info("читаю общий список %s", name)
    response = _request(opener, "GET", url, what=what, panel=panel)
    LOGGER.info("общий список %s: GET вернул HTTP %d", name, response.status)
    if response.status == 404:
        code = _error_code(response.body)
        if code == "A245":
            LOGGER.info("общий список %s: отсутствует", name)
            return None
        raise SyncError(
            f"{what}: HTTP 404; ожидался код A245 для отсутствующего списка; "
            "проверьте маршрут панели и прокси"
        )
    if response.status != 200:
        raise SyncError(
            f"{what}: HTTP {response.status}"
            f"{_http_hint(response.status, 'shared-lists-get')}"
        )
    payload = _decode_json(response.body, what)
    return _parse_list_config(payload, name, what)


def _read_list(opener: Any, panel: _PanelSettings, name: str) -> _ListState:
    config = _lookup_list_config(opener, panel, name)
    if config is None:
        return _ListState(name=name, exists=False, items=())
    items = _parse_list_items(config, f"общий список {name}")
    LOGGER.info("общий список %s: существующих записей — %d", name, len(items))
    return _ListState(name=name, exists=True, items=items)


def _write_list(
    opener: Any,
    settings: _PanelSettings,
    name: str,
    items: tuple[str, ...],
    action: str,
) -> None:
    method = "POST" if action == "create" else "PATCH"
    expected_status = 201 if action == "create" else 200
    what = f"общий список {name}"
    payload = {"name": name, "config": {"type": "ipList", "items": list(items)}}
    LOGGER.info(
        "общий список %s: запрашиваю %s", name, _action_title(action)
    )
    response = _request(
        opener,
        method,
        f"{settings.base_url}/api/node-plugins/shared-lists",
        what=what,
        panel=settings,
        payload=payload,
    )
    code = _error_code(response.body)
    if action == "create" and code == "A246":
        raise SyncError(
            f"{what}: список уже создан другим процессом (A246); в этом запуске "
            "ничего не перезаписано; следующий запуск прочитает текущее состояние"
        )
    if response.status != expected_status:
        raise SyncError(
            f"{what}: {method} вернул HTTP {response.status}"
            f"{_http_hint(response.status)}"
        )
    returned = _parse_list_payload(
        _decode_json(response.body, f"{what}, ответ на запись"),
        name,
        f"{what}, ответ на запись",
    )
    if sorted(returned) != sorted(items):
        raise SyncError(
            f"{what}: ответ на запись не совпадает с отправленными записями"
        )
    LOGGER.info(
        "общий список %s: %s принято (HTTP %d), записей — %d",
        name,
        _action_title(action),
        response.status,
        len(items),
    )


def _request_sync(opener: Any, settings: _PanelSettings, name: str) -> None:
    what = f"синхронизация {name}"
    LOGGER.info("общий список %s: запрашиваю синхронизацию узлов", name)
    response = _request(
        opener,
        "POST",
        f"{settings.base_url}/api/node-plugins/shared-lists/actions/sync",
        what=what,
        panel=settings,
        payload={"name": name},
    )
    if response.status != 202:
        raise SyncError(
            f"{what}: запрос синхронизации вернул HTTP {response.status}"
            f"{_http_hint(response.status)}"
        )
    LOGGER.info(
        "общий список %s: синхронизация поставлена в очередь (HTTP 202)", name
    )


def _delete_panel_lists(opener: Any, panel: _PanelSettings) -> int:
    try:
        # Check all identities before sending any DELETE; never delete another list type.
        names = [
            name for name in MANAGED_LIST_NAMES
            if _lookup_list_config(opener, panel, name) is not None
        ]
        for name in names:
            what = f"удаление общего списка {name}"
            response = _request(
                opener,
                "DELETE",
                f"{panel.base_url}/api/node-plugins/shared-lists",
                what=what,
                panel=panel,
                payload={"name": name},
            )
            if response.status == 204:
                LOGGER.info("общий список %s: удалён из панели", name)
            elif response.status == 404 and _error_code(response.body) == "A245":
                LOGGER.info("общий список %s: уже отсутствует", name)
            else:
                raise SyncError(
                    f"{what}: DELETE вернул HTTP {response.status}"
                    f"{_http_hint(response.status, 'shared-lists-delete')}"
                )
    except SyncError as exc:
        LOGGER.error("%s", exc)
        return 1
    return 0


def _make_plan(
    state: _ListState, desired: tuple[str, ...]
) -> _Plan:
    if not state.exists:
        action = "create"
    elif sorted(state.items) != list(desired):
        action = "update"
    else:
        action = "unchanged"
    return _Plan(state=state, items=desired, action=action)


def _log_changes(plan: _Plan) -> None:
    # Count distinct entries: removing a duplicate does not unblock an address.
    before = set(plan.state.items)
    after = set(plan.items)
    added = after - before
    removed = before - after
    added_networks = sum("/" in item for item in added)
    removed_networks = sum("/" in item for item in removed)
    # Read by rw-banlist to render the changelog for a manual run.
    LOGGER.info(
        "RWP-CHANGES %s %d %d %d %d",
        plan.state.name,
        len(added) - added_networks,
        len(removed) - removed_networks,
        added_networks,
        removed_networks,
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
        LOGGER.error("недопустимые аргументы: %s", exc)
        return 2
    except SystemExit as exc:  # --help
        return int(exc.code or 0)

    try:
        panel = _load_panel_settings(environ)
        settings = None
        if not args.delete_panel_lists:
            settings = Settings(
                panel=panel,
                ipsum_level=_resolve_level(args.ipsum_level, environ),
                exclusions=_load_exclusions(args.exclusions_file),
            )
    except SettingsError as exc:
        LOGGER.error("ошибка конфигурации: %s", exc)
        return 2

    if opener is None:
        opener = _build_opener()
    if settings is None:
        return _delete_panel_lists(opener, panel)

    LOGGER.info("уровень IPsum: %d", settings.ipsum_level)
    if settings.exclusions:
        LOGGER.info(
            "применяю %d настроенных исключений IP", len(settings.exclusions)
        )
    try:
        ipsum = _fetch_feed(
            opener,
            IPSUM_URL_TEMPLATE.format(level=settings.ipsum_level),
            f"IPsum, уровень {settings.ipsum_level}",
        )
        gist = _fetch_feed(opener, GIST_URL, "чёрный список Gist")
        spamhaus = _fetch_spamhaus(opener, environ.get("CACHE_DIRECTORY"))
        plans = tuple(
            _make_plan(
                _read_list(opener, settings.panel, name),
                _without_exclusions(entries, settings.exclusions),
            )
            for name, entries in zip(MANAGED_LIST_NAMES, (ipsum, gist, spamhaus), strict=True)
        )
    except SyncError as exc:
        LOGGER.error("%s", exc)
        return 1

    if args.dry_run:
        for plan in plans:
            print(
                f"{plan.state.name}: записей — {len(plan.items)}; "
                f"действие — {_action_title(plan.action)}"
            )
        return 0

    accepted: list[str] = []
    try:
        for plan in plans:
            if plan.action == "unchanged":
                LOGGER.info(
                    "общий список %s: без изменений, записей — %d",
                    plan.state.name,
                    len(plan.items),
                )
            else:
                _write_list(
                    opener,
                    settings.panel,
                    plan.state.name,
                    plan.items,
                    plan.action,
                )
                accepted.append(
                    f"{plan.state.name} ({_action_title(plan.action)})"
                )
            _log_changes(plan)
    except SyncError as exc:
        LOGGER.error("%s", exc)
        if accepted:
            LOGGER.error(
                "панель успела принять изменения до ошибки: %s; "
                "синхронизация не запрашивалась",
                ", ".join(accepted),
            )
        else:
            LOGGER.error(
                "панель не приняла ни одного изменения; "
                "синхронизация не запрашивалась"
            )
        return 1

    failed: list[str] = []
    for plan in plans:
        try:
            _request_sync(
                opener, settings.panel, plan.state.name
            )
        except SyncError as exc:
            LOGGER.error("%s", exc)
            failed.append(plan.state.name)
    if failed:
        LOGGER.error(
            "синхронизация не поставлена в очередь для: %s; "
            "следующий запуск повторит попытку",
            ", ".join(failed),
        )
        return 1
    LOGGER.info(
        "все списки отправлены на синхронизацию: запросы поставлены в очередь, "
        "применение на нодах ещё не подтверждено"
    )
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    raise SystemExit(main())
