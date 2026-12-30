#!/usr/bin/env python3
"""Synchronize public IP feeds into Remnawave shared lists.

The script targets Remnawave 3.4.0+ and uses only the Python standard library.
Every run discovers the current list contents through the panel API.
Only the Spamhaus source files are cached in systemd installations.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Never

# Production runs use `python3 -I` (isolated mode), which omits the script dir from sys.path.
_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from lib.sync_feeds import (
    BLOCKLIST_DE_SSH_URL,
    GIST_URL,
    HTTP_TIMEOUT,
    IPSUM_URL_TEMPLATE,
    MAX_BODY_BYTES,
    MAX_RETRIES,
    MAX_RETRY_DELAY,
    PROGRESS_PERCENT_STEP,
    PROGRESS_UNKNOWN_STEP_BYTES,
    READ_CHUNK_BYTES,
    RETRY_STATUSES,
    SPAMHAUS_CACHE_SECONDS,
    SPAMHAUS_URL_TEMPLATE,
    USER_AGENT,
    SyncError,
    _build_opener,
    _cached_spamhaus_feed,
    _collapse_entries,
    _content_length,
    _decode_feed,
    _download_feed,
    _fetch_feed,
    _fetch_spamhaus,
    _InvalidEntry,
    _NoRedirectHandler,
    _normalize_entry,
    _PanelSettings,
    _parse_entries,
    _parse_spamhaus_feed,
    _parse_text_feed,
    _read_body,
    _read_cached_blob,
    _read_error_body,
    _read_feed_cache,
    _read_stream,
    _request,
    _request_once,
    _Response,
    _retry_delay,
    _save_feed_cache,
    _summarize_range,
    _valid_validator,
    _without_exclusions,
    _write_cached_blob,
)
from lib.sync_ui import (
    ERROR_TITLES,
    LOGGER,
    _error_kind,
    _Progress,
    _size,
    _stage,
    _width,
)

__all__ = [
    "BLOCKLIST_DE_SSH_URL",
    "ERROR_TITLES",
    "GIST_URL",
    "HTTP_TIMEOUT",
    "IPSUM_URL_TEMPLATE",
    "LOGGER",
    "MAX_BODY_BYTES",
    "MAX_RETRIES",
    "MAX_RETRY_DELAY",
    "PROGRESS_PERCENT_STEP",
    "PROGRESS_UNKNOWN_STEP_BYTES",
    "READ_CHUNK_BYTES",
    "RETRY_STATUSES",
    "SPAMHAUS_CACHE_SECONDS",
    "SPAMHAUS_URL_TEMPLATE",
    "USER_AGENT",
    "Settings",
    "SettingsError",
    "SyncError",
    "_InvalidEntry",
    "_NoRedirectHandler",
    "_PanelSettings",
    "_Progress",
    "_Response",
    "_build_opener",
    "_cached_spamhaus_feed",
    "_collapse_entries",
    "_content_length",
    "_decode_feed",
    "_download_feed",
    "_error_kind",
    "_fetch_feed",
    "_fetch_spamhaus",
    "_normalize_entry",
    "_parse_entries",
    "_parse_spamhaus_feed",
    "_parse_text_feed",
    "_read_body",
    "_read_cached_blob",
    "_read_error_body",
    "_read_feed_cache",
    "_read_stream",
    "_request",
    "_request_once",
    "_retry_delay",
    "_save_feed_cache",
    "_size",
    "_stage",
    "_summarize_range",
    "_valid_validator",
    "_width",
    "_without_exclusions",
    "_write_cached_blob",
    "main",
    "time",
]

IPSUM_LIST_NAME = "rwp-ipsum"
GIST_LIST_NAME = "rwp-gist-blacklist"
SPAMHAUS_LIST_NAME = "rwp-spamhaus-drop"
DEFAULT_LIST_NAMES = (IPSUM_LIST_NAME, GIST_LIST_NAME, SPAMHAUS_LIST_NAME)
BLOCKLIST_DE_SSH_NAME = "rwp-blocklist-de-ssh"
DEFAULT_IPSUM_LEVEL = 3
VALID_IPSUM_LEVELS = tuple(range(1, 9))
TOKEN_FILE_NAME = "remnawave-token"
CADDY_KEY_FILE_NAME = "remnawave-caddy-api-key"
_Action = Literal["create", "update", "unchanged"]
ACTION_TITLES = {
    "create": "создание",
    "update": "обновление",
    "unchanged": "без изменений",
}
WRITE_METHODS = {"create": ("POST", 201), "update": ("PATCH", 200)}


class SettingsError(Exception):
    """Invalid command line arguments or configuration (exit code 2)."""


class _UsageError(Exception):
    """Raised instead of letting argparse terminate the process."""


class _ArgumentParser(argparse.ArgumentParser):
    def format_help(self) -> str:
        return super().format_help().replace("usage: ", "Запуск: ", 1)

    def error(self, message: str) -> Never:
        raise _UsageError(message)


@dataclass(frozen=True)
class Settings:
    panel: _PanelSettings
    ipsum_level: int
    exclusions: tuple[str, ...]
    cache_directory: str | None
    blocklist_de_ssh: bool = False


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


def _parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = _ArgumentParser(
        prog="sync_shared_lists.py",
        usage="python3 sync_shared_lists.py [параметры]",
        description="Синхронизация списков IPsum, Gist, Spamhaus DROP и blocklist.de SSH с Remnawave.",
        add_help=False,
        allow_abbrev=False,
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


def _http_hint(status: int, scopes: str | None = None) -> str:
    if status == 429:
        return " (лимит запросов; проверьте ограничения сервера)"
    if status in (401, 403):
        if scopes is None:
            scopes = (
                "shared-lists-get, shared-lists-create, "
                "shared-lists-update и shared-lists-sync"
            )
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
    _stage(
        f"{name}: "
        + ("создание списка" if plan.action == "create" else "замена всех записей")
    )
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
        raise SyncError(
            f"{what}: ответ на запись не совпадает с отправленными записями"
        )
    LOGGER.info(
        "общий список %s: %s принято (HTTP %d), записей — %d",
        name,
        plan.title,
        response.status,
        len(plan.items),
        extra={"journal": True},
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


def _delete_panel_lists(
    opener: Any, panel: _PanelSettings, blocklist_de_ssh: bool
) -> None:
    # Check all identities before sending any DELETE; never delete another list type.
    managed = DEFAULT_LIST_NAMES + (
        (BLOCKLIST_DE_SSH_NAME,) if blocklist_de_ssh else ()
    )
    _stage("Проверка списков перед удалением: " + ", ".join(managed))
    names = [
        name
        for name in managed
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


def _make_plan(
    state: _ListState, desired: tuple[str, ...], excluded: int = 0
) -> _Plan:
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
            opener,
            IPSUM_URL_TEMPLATE.format(level=level),
            f"IPsum, уровень {level}",
            cache_directory=settings.cache_directory,
        ),
        GIST_LIST_NAME: _fetch_feed(
            opener,
            GIST_URL,
            "чёрный список Gist",
            cache_directory=settings.cache_directory,
        ),
        SPAMHAUS_LIST_NAME: _fetch_spamhaus(opener, settings.cache_directory),
    }
    if settings.blocklist_de_ssh:
        ssh = _fetch_feed(
            opener,
            BLOCKLIST_DE_SSH_URL,
            "blocklist.de SSH",
            addresses_only=True,
            cache_directory=settings.cache_directory,
        )
        # Compare normalized hosts directly. Only CIDRs need network arithmetic.
        _stage("blocklist.de SSH: исключение адресов IPsum")
        ipsum = feeds[IPSUM_LIST_NAME]
        remaining = tuple(sorted(set(ssh).difference(ipsum)))
        networks = tuple(entry for entry in ipsum if "/" in entry)
        unique = _without_exclusions(remaining, networks)
        LOGGER.info(
            "blocklist.de SSH: уже в IPsum — %d, осталось до исключений — %d",
            len(ssh) - len(unique),
            len(unique),
        )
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
    return (
        len(added) - added_networks,
        len(removed) - removed_networks,
        added_networks,
        removed_networks,
    )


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
                    len(plan.items),
                    extra={"journal": True},
                )
            else:
                _write_list(opener, panel, plan)
                accepted.append(f"{plan.state.name} ({plan.title})")
            _stage(f"{plan.state.name}: подсчёт изменений", detail=True)
            LOGGER.info("RWP-CHANGES %s %d %d %d %d", plan.state.name, *_changes(plan))
            LOGGER.info(
                "RWP-RESULT %s %s %d %d %d",
                plan.state.name,
                plan.action,
                len(plan.state.items),
                len(plan.items),
                plan.excluded,
            )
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
            f"В очереди: {len(plans) - len(failed)} из {len(plans)}. "
            f"Нет подтверждения: {', '.join(failed)}. Проверьте очередь в панели."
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
        hint = next(
            (hint for key, hint in hints.items() if key in str(exc)),
            "Проверьте параметры.",
        )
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
                    f"действие — {plan.title}",
                    flush=True,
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
        print(
            "Прервано. Проверьте состояние списков в панели перед повторным запуском.",
            file=sys.stderr,
        )
        return 130
    finally:
        progress.stop.set()
        progress.thread.join()
        progress.clear()
        LOGGER.removeHandler(progress)


if __name__ == "__main__":
    raise SystemExit(_cli())
