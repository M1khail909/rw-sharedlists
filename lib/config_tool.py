#!/usr/bin/env python3
"""Read, validate, and update rw-banlist configuration files."""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import sys
import urllib.parse
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

PANEL_HOST_RE = re.compile(
    r"^https://([A-Za-z0-9._-]+|\[[0-9a-fA-F:]+\])(:[0-9]+)?(/|$)"
)
CRON_TIME_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
IPSUM_LEVEL_RE = re.compile(r"^[1-8]$")
VALID_SCHEDULERS = frozenset(("systemd", "cron", "manual"))
MANAGED_ENV_KEYS = frozenset(("REMNAWAVE_URL", "IPSUM_LEVEL", "BLOCKLIST_DE_SSH"))


class ConfigError(Exception):
    """Configuration or validation failure."""


class EntryError(ValueError):
    """An individual IP or CIDR exclusion failed validation."""


@dataclass(frozen=True)
class Overview:
    panel_host: str
    level: str
    level_is_default: bool
    ssh_state: str
    exclusions: str
    saved: str
    cron_time: str


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def parse_env_file(path: Path) -> dict[str, str]:
    """Read known KEY=VALUE assignments from config.env without executing shell."""
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        raw_key, raw_value = stripped.split("=", 1)
        key = raw_key.strip()
        if key in MANAGED_ENV_KEYS:
            result[key] = _unquote(raw_value)
    return result


def extract_panel_host(url: str) -> str | None:
    match = PANEL_HOST_RE.match(url)
    if not match:
        return None
    return f"{match.group(1)}{match.group(2) or ''}"


def validate_base_url(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise ConfigError("задайте REMNAWAVE_URL: HTTPS-адрес панели без /api")
    if any(char.isspace() for char in text):
        raise ConfigError("REMNAWAVE_URL не должен содержать пробелы")
    if not text.isprintable():
        raise ConfigError("REMNAWAVE_URL содержит управляющие символы")
    try:
        parsed = urllib.parse.urlsplit(text)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError:
        raise ConfigError("REMNAWAVE_URL не является допустимым URL") from None
    if parsed.scheme.lower() != "https":
        raise ConfigError("REMNAWAVE_URL должен быть абсолютным URL с https://")
    if not hostname:
        raise ConfigError("REMNAWAVE_URL должен содержать хост")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError(
            "REMNAWAVE_URL не должен содержать имя пользователя или пароль"
        )
    if parsed.query or parsed.fragment:
        raise ConfigError(
            "REMNAWAVE_URL: уберите параметры запроса и фрагмент после #"
        )
    path = parsed.path.rstrip("/")
    if not path.isascii():
        raise ConfigError("REMNAWAVE_URL: используйте процентное кодирование для пути")
    if path.lower().endswith("/api"):
        raise ConfigError("REMNAWAVE_URL не должен оканчиваться на /api")
    return urllib.parse.urlunsplit(("https", parsed.netloc, path, "", ""))


def validate_credential(path: Path, label: str) -> str:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise ConfigError(
            f"не удалось прочитать файл учётных данных {path.name}"
        ) from None
    value = raw.strip()
    if not value or any(not 33 <= ord(char) <= 126 for char in value):
        raise ConfigError(
            f"{label}/{path.name}: нужно одно непустое ASCII-значение без пробелов"
        )
    return value


def normalize_entry(raw: str) -> str:
    text = raw.strip()
    if not text:
        raise EntryError("пустая запись")
    if "%" in text:
        raise EntryError("zone-id (%eth0) не допускаются")
    try:
        if "/" not in text:
            return str(ipaddress.ip_address(text))
        network = ipaddress.ip_network(text, strict=True)
    except ValueError:
        raise EntryError("не IP-адрес и не CIDR") from None
    if network.prefixlen == 0:
        raise EntryError("префикс /0 не допускается")
    if network.prefixlen == network.max_prefixlen:
        return str(network.network_address)
    return str(network)


def validate_exclusions_file(path: Path) -> tuple[str, ...]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise ConfigError("не удалось прочитать файл исключений как UTF-8") from None
    entries: set[str] = set()
    for lineno, line in enumerate(text.splitlines(), 1):
        value = line.split("#", 1)[0].strip()
        if not value:
            continue
        try:
            entries.add(normalize_entry(value))
        except EntryError as exc:
            raise ConfigError(
                f"файл исключений: строка {lineno}: недопустимая запись ({exc})"
            ) from None
    return tuple(sorted(entries))


def count_exclusions(path: Path) -> int:
    count = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.lstrip()
        if stripped and not stripped.startswith("#"):
            count += 1
    return count


def read_schedule(path: Path) -> tuple[str, str]:
    if not path.exists() and not path.is_symlink():
        return ("systemd", "03:30")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        raise ConfigError("некорректное сохранённое расписание.") from None
    if (
        len(lines) != 2
        or lines[0] not in VALID_SCHEDULERS
        or not CRON_TIME_RE.fullmatch(lines[1])
    ):
        raise ConfigError("некорректное сохранённое расписание.")
    return (lines[0], lines[1])


def read_ssh_state(config_dir: Path) -> str:
    env_path = config_dir / "config.env"
    values = parse_env_file(env_path)
    raw = values.get("BLOCKLIST_DE_SSH")
    if raw is None:
        return "off"
    if raw in ("on", "off"):
        return raw
    return "invalid"


def read_overview(config_dir: Path) -> Overview:
    env_path = config_dir / "config.env"
    values = parse_env_file(env_path)

    panel_host = extract_panel_host(values.get("REMNAWAVE_URL", "")) or "адрес не проверен"

    raw_level = values.get("IPSUM_LEVEL")
    if raw_level is None:
        level = "3"
        level_is_default = True
    elif IPSUM_LEVEL_RE.fullmatch(raw_level):
        level = raw_level
        level_is_default = False
    else:
        level = "ошибка"
        level_is_default = False

    raw_ssh = values.get("BLOCKLIST_DE_SSH")
    if raw_ssh is None:
        ssh_state = "off"
    elif raw_ssh in ("on", "off"):
        ssh_state = raw_ssh
    else:
        ssh_state = "invalid"

    exclusions_path = config_dir / "exclusions"
    if exclusions_path.is_file():
        try:
            exclusions = str(count_exclusions(exclusions_path))
        except OSError:
            exclusions = "ошибка"
    else:
        exclusions = "нет файла"

    saved = "не задано"
    cron_time = "03:30"
    schedule_path = config_dir / "schedule"
    if schedule_path.is_file():
        try:
            scheduler, parsed_time = read_schedule(schedule_path)
        except ConfigError:
            pass
        else:
            cron_time = parsed_time
            if scheduler == "systemd":
                saved = "systemd"
            elif scheduler == "cron":
                saved = f"cron {cron_time}"
            else:
                saved = "вручную"

    return Overview(
        panel_host=panel_host,
        level=level,
        level_is_default=level_is_default,
        ssh_state=ssh_state,
        exclusions=exclusions,
        saved=saved,
        cron_time=cron_time,
    )


def update_env_file(
    source: Path | None,
    dest: Path,
    *,
    url: str | None = None,
    level: str | None = None,
    ssh: str | None = None,
) -> None:
    lines: list[str] = []
    if source is not None and source.exists():
        for line in source.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.lstrip()
            key = stripped.split("=", 1)[0].strip() if "=" in stripped else ""
            if url is not None and key == "REMNAWAVE_URL":
                continue
            if level is not None and key == "IPSUM_LEVEL":
                continue
            if ssh is not None and key == "BLOCKLIST_DE_SSH":
                continue
            lines.append(line)
        if level is not None:
            lines.append(f"IPSUM_LEVEL={level}")
        if url is not None:
            lines.append(f"REMNAWAVE_URL={url}")
    else:
        if url is None or level is None:
            raise ConfigError("для создания config.env нужны REMNAWAVE_URL и IPSUM_LEVEL.")
        lines.append(f"REMNAWAVE_URL={url}")
        lines.append(f"IPSUM_LEVEL={level}")
    if ssh is not None:
        lines.append(f"BLOCKLIST_DE_SSH={ssh}")
    content = "\n".join(lines) + "\n"
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(content)


def validate_batch(private_dir: Path, url: str, extra_exclusions: Sequence[str]) -> None:
    validate_base_url(url)
    for filename, option in (("token", "--token-file"), ("caddy-api-key", "--caddy-key-file")):
        cred_path = private_dir / filename
        if cred_path.exists():
            validate_credential(cred_path, option)
    exclusions_path = private_dir / "exclusions"
    validate_exclusions_file(exclusions_path)
    if extra_exclusions:
        addresses = [normalize_entry(value) for value in extra_exclusions]
        with exclusions_path.open("a+b") as stream:
            if stream.tell():
                stream.seek(-1, 2)
                if stream.read(1) != b"\n":
                    stream.write(b"\n")
            for address in addresses:
                stream.write(address.encode("ascii") + b"\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="config_tool.py", allow_abbrev=False)
    sub = parser.add_subparsers(dest="command", required=True)

    p_overview = sub.add_parser("overview")
    p_overview.add_argument("--config-dir", type=Path, required=True)

    p_ssh = sub.add_parser("get-ssh")
    p_ssh.add_argument("--config-dir", type=Path, required=True)

    p_sched = sub.add_parser("read-schedule")
    p_sched.add_argument("--config-dir", type=Path, required=True)

    p_count = sub.add_parser("count-exclusions")
    p_count.add_argument("path", type=Path)

    p_url = sub.add_parser("validate-url")
    p_url.add_argument("url")

    p_excl = sub.add_parser("validate-exclusion")
    p_excl.add_argument("entry")

    p_env = sub.add_parser("update-env")
    p_env.add_argument("--source", type=Path, default=None)
    p_env.add_argument("--dest", type=Path, required=True)
    p_env.add_argument("--url", default=None)
    p_env.add_argument("--level", default=None)
    p_env.add_argument("--ssh", default=None)

    p_batch = sub.add_parser("validate-batch")
    p_batch.add_argument("--private-dir", type=Path, required=True)
    p_batch.add_argument("--url", required=True)
    p_batch.add_argument("--exclude", action="append", default=[])

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "overview":
            info = read_overview(args.config_dir)
            print(f"panel_host={info.panel_host}")
            print(f"level={info.level}")
            print(f"level_is_default={int(info.level_is_default)}")
            print(f"ssh_state={info.ssh_state}")
            print(f"exclusions={info.exclusions}")
            print(f"saved={info.saved}")
            print(f"cron_time={info.cron_time}")
            return 0
        if args.command == "get-ssh":
            print(read_ssh_state(args.config_dir))
            return 0
        if args.command == "read-schedule":
            scheduler, cron_time = read_schedule(args.config_dir / "schedule")
            print(scheduler)
            print(cron_time)
            return 0
        if args.command == "count-exclusions":
            print(count_exclusions(args.path))
            return 0
        if args.command == "validate-url":
            validate_base_url(args.url)
            return 0
        if args.command == "validate-exclusion":
            normalize_entry(args.entry.split("#", 1)[0])
            return 0
        if args.command == "update-env":
            update_env_file(
                args.source,
                args.dest,
                url=args.url,
                level=args.level,
                ssh=args.ssh,
            )
            return 0
        if args.command == "validate-batch":
            validate_batch(args.private_dir, args.url, args.exclude)
            return 0
    except ConfigError as exc:
        prefix = "Ошибка: " if args.command == "validate-batch" else ""
        print(f"{prefix}{exc}", file=sys.stderr)
        return 1
    except EntryError as exc:
        if args.command == "validate-exclusion":
            print(
                f"Ошибка: неверное исключение ({exc}). "
                "Введите IPv4, IPv6 или адрес сети с префиксом.",
                file=sys.stderr,
            )
        else:
            print(f"Ошибка: --exclude: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
