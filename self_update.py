#!/usr/bin/env python3
from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Self

NAME = "remnawave-ip-sync"
INSTALLED = "refs/rw-banlist/installed"
REMOTE_TAGS = "refs/rw-banlist/remote-tags"
TAG = re.compile(r"v(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
ANSI_ESCAPE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[ -/]*[0-~]"
)
UNITS = tuple(f"{NAME}{suffix}.{kind}" for suffix in ("", "-update")
              for kind in ("service", "timer"))
LIVE_FILES = ("sync_shared_lists.py", "systemd/first-run.sh")
SETUP_FILES = ("configure.sh", "self_update.py", *LIVE_FILES, "systemd/sync-history.py",
               *(f"systemd/{unit}" for unit in UNITS))
MANIFEST_NAME = "payload.json"
MANIFEST_KEYS = frozenset(("launcher", "setup", "live"))
REQUIRED_SETUP_FILES = frozenset((*SETUP_FILES, "lib/config_tool.py", "lib/menu_actions.sh"))
REQUIRED_LIVE_FILES = frozenset((*LIVE_FILES, "lib/sync_ui.py", "lib/sync_feeds.py", "lib/ui.sh"))


@dataclass(frozen=True)
class _Manifest:
    launcher: str
    setup: tuple[str, ...]
    live: tuple[str, ...]

    @property
    def payload(self) -> tuple[str, ...]:
        return (*self.setup, self.launcher)


LEGACY_MANIFEST = _Manifest(launcher="rw-banlist", setup=SETUP_FILES, live=LIVE_FILES)


SIGNALS = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}


class _StandaloneProgress:
    def __init__(self) -> None:
        self.animate = (sys.stderr.isatty() and os.environ.get("TERM", "dumb") != "dumb"
                        and "NO_COLOR" not in os.environ and not os.getenv("CI"))
        self.started = time.monotonic()
        self.label = ""
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._refresh, daemon=True)
        self.lock = threading.RLock()

    def __enter__(self) -> Self:
        # Inherit a blocked mask so the worker cannot break _publish's critical section.
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
        try:
            self.thread.start()
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        return self

    def __exit__(self, *_args) -> None:
        self.stop.set()
        self.thread.join()
        if self.animate:
            with suppress(OSError):
                print("\r\033[2K", end="", file=sys.stderr, flush=True)

    def stage(self, label: str, *, detail: bool = False) -> None:
        with self.lock, suppress(OSError):
            self.label = label
            if self.animate:
                self._frame(0)
            elif not detail:
                print(f"  {label}…", file=sys.stderr, flush=True)

    def _refresh(self) -> None:
        tick = 0
        while not self.stop.wait(0.15 if self.animate else 15):
            with self.lock, suppress(OSError):
                tick += 1
                self._frame(tick)

    def _frame(self, tick: int) -> None:
        elapsed = f"  {int(time.monotonic() - self.started)} с"
        if not self.animate:
            print(f"  {self.label}{elapsed}", file=sys.stderr, flush=True)
            return
        try:
            width = os.get_terminal_size(sys.stderr.fileno()).columns or 80
        except OSError:
            width = 80
        room = max(1, width - len(elapsed) - 4)
        label = self.label if len(self.label) <= room else self.label[:room - 1] + "…"
        icon = "|/-\\"[tick % 4]
        print(f"\r\033[2K\033[36m{icon}\033[0m  {label}{elapsed}", end="", file=sys.stderr, flush=True)


class UpdateError(Exception):
    pass


def _git(repo: Path, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ.get("PATH", os.defpath), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "--git-dir", str(repo), *args],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False,
    )
    if result.returncode not in ok:
        hint = " Проверьте подключение к GitHub." if args[0] == "fetch" else " Проверьте локальный репозиторий."
        raise UpdateError(f"Git {args[0]} завершился с кодом {result.returncode}.{hint}")
    return result


def _ref_tags(repo: Path, prefix: str, *args: str) -> list[tuple[tuple[int, int, int], str]]:
    depth = prefix.count("/") + 1
    out = _git(repo, "for-each-ref", f"--format=%(refname:strip={depth})", *args, prefix)
    tags = []
    for tag in out.stdout.decode(errors="replace").splitlines():
        if match := TAG.fullmatch(tag):
            tags.append(((int(match[1]), int(match[2]), int(match[3])), tag))
    return sorted(tags, reverse=True)


def _tags(repo: Path, *args: str) -> list[tuple[tuple[int, int, int], str]]:
    tags = dict(_ref_tags(repo, "refs/tags", *args))
    tags.update(_ref_tags(repo, REMOTE_TAGS, *args))
    return sorted(tags.items(), reverse=True)


def _commit(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.decode("ascii").strip()


def _version(repo: Path, commit: str) -> str:
    tags = _tags(repo, "--points-at", commit)
    return tags[0][1] if tags else f"{commit[:12]} (без тега)"


def _print_changelog(repo: Path, installed: str, target: str) -> None:
    log = _git(repo, "log", "--reverse", "--format=%h %s", f"{installed}..{target}")
    print("Изменения:")
    for line in log.stdout.decode(errors="replace").split("\n"):
        if line:
            cleaned = ANSI_ESCAPE.sub("", line)
            print("  - " + "".join(c if c.isprintable() else " " for c in cleaned))
    if not log.stdout:
        print("  Новых коммитов нет.")


def _choose(
    repo: Path, installed: str | None, view: _StandaloneProgress, *, migrate_v2: bool = False,
) -> tuple[str, str] | None:
    if installed is not None:
        local = {tag for _, tag in _ref_tags(repo, "refs/tags", "--points-at", installed)}
        for _, tag in _ref_tags(repo, REMOTE_TAGS, "--points-at", installed):
            if tag not in local:
                _git(repo, "update-ref", f"refs/tags/{tag}", f"{REMOTE_TAGS}/{tag}")
    _git(repo, "fetch", "--prune", "--atomic", "--no-tags", "origin", f"+refs/tags/*:{REMOTE_TAGS}/*")
    view.stage("Выбор совместимой версии")
    tags = _ref_tags(repo, REMOTE_TAGS)
    if installed is None and not tags:
        return _commit(repo, "refs/heads/main"), "main (стабильных тегов пока нет)"
    current = _tags(repo, "--points-at", installed) if installed is not None else []
    if migrate_v2:
        if not current or current[0][0][0] != 1:
            raise UpdateError("Для перехода на v2 нужна установленная версия с тегом v1.x.y.")
        tags = [(number, tag) for number, tag in tags if number[0] == 2]
        if not tags:
            raise UpdateError("В репозитории нет стабильного тега v2.x.y. Установка не изменена.")
    elif current:
        version = current[0][0]
        tags = [(number, tag) for number, tag in tags if number[0] == version[0] and number > version]
    if not tags:
        return None
    _, tag = tags[0]
    candidate = _commit(repo, f"{REMOTE_TAGS}/{tag}")
    if migrate_v2 and installed is not None and (
        candidate == installed
        or _git(repo, "merge-base", "--is-ancestor", installed, candidate, ok=(0, 1)).returncode
    ):
        raise UpdateError("Тег v2 не продолжает историю установленной версии.")
    if candidate == installed:
        return None
    if (installed is not None and not current
            and _git(repo, "merge-base", "--is-ancestor", installed, candidate, ok=(0, 1)).returncode):
        return None
    return candidate, tag


def _validate_path(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise UpdateError("Некорректный путь в payload.json.")
    if "\\" in value or value.startswith("/") or value.endswith("/"):
        raise UpdateError(f"Небезопасный путь в payload.json: {value!r}.")
    if not all(0x20 <= ord(ch) <= 0x7E for ch in value):
        raise UpdateError(f"Недопустимые символы в пути payload.json: {value!r}.")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise UpdateError(f"Небезопасный путь в payload.json: {value!r}.")
    return value


def _validate_path_list(value: object, field: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise UpdateError(f"Поле {field} в payload.json должно быть списком.")
    items = tuple(_validate_path(item) for item in value)
    if len(set(items)) != len(items):
        raise UpdateError(f"Поле {field} в payload.json содержит дублирующиеся пути.")
    return items


def _parse_manifest(raw: bytes) -> _Manifest:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise UpdateError("Не удалось разобрать payload.json.") from error
    if not isinstance(data, dict) or set(data.keys()) != MANIFEST_KEYS:
        raise UpdateError("Некорректная структура payload.json.")
    launcher = data["launcher"]
    if launcher != "rw-banlist":
        raise UpdateError("Поле launcher в payload.json должно быть равно 'rw-banlist'.")
    setup = _validate_path_list(data["setup"], "setup")
    live = _validate_path_list(data["live"], "live")
    setup_set = set(setup)
    if MANIFEST_NAME not in setup_set:
        raise UpdateError("В payload.json отсутствует сам файл payload.json в списке setup.")
    live_set = set(live)
    if missing := REQUIRED_LIVE_FILES - live_set:
        raise UpdateError("В списке live отсутствуют обязательные файлы: " + ", ".join(sorted(missing)))
    if not live_set <= setup_set:
        raise UpdateError("Все файлы live в payload.json должны входить в setup.")
    if missing := REQUIRED_SETUP_FILES - setup_set:
        raise UpdateError("В payload.json отсутствуют обязательные файлы: " + ", ".join(sorted(missing)))
    destinations = [Path(launcher), Path("repo.git"), Path("setup/local.version")]
    destinations.extend(Path("setup") / name for name in setup)
    destinations.extend(Path(name) for name in live)
    paths = set(destinations)
    if len(paths) != len(destinations) or any(paths.intersection(path.parents) for path in paths):
        raise UpdateError("Пути назначения в payload.json пересекаются.")
    return _Manifest(launcher=launcher, setup=setup, live=live)


def _manifest(repo: Path, commit: str, label: str) -> _Manifest:
    entries = [
        entry for entry in _git(repo, "ls-tree", "-z", commit, "--", MANIFEST_NAME).stdout.split(b"\0")
        if entry
    ]
    if not entries:
        tag = TAG.fullmatch(label)
        if tag and tag.group(1) == "1":
            return LEGACY_MANIFEST
        raise UpdateError(f"В версии {label} нет payload.json. Установка не изменена.")
    if len(entries) != 1:
        raise UpdateError("Некорректный файл payload.json в Git.")
    metadata, raw_name = entries[0].split(b"\t", 1)
    mode, kind, oid = metadata.split()
    if os.fsdecode(raw_name) != MANIFEST_NAME or kind != b"blob" or mode != b"100644":
        raise UpdateError("Файл payload.json в Git должен быть обычным файлом.")
    raw = _git(repo, "cat-file", "blob", oid.decode("ascii")).stdout
    return _parse_manifest(raw)


def _payload(repo: Path, commit: str, manifest: _Manifest, view: _StandaloneProgress) -> dict[str, bytes]:
    expected = manifest.payload
    expected_set = set(expected)
    entries = _git(repo, "ls-tree", "-rz", commit, "--", *expected).stdout.split(b"\0")
    blobs: dict[str, str] = {}
    for entry in filter(None, entries):
        metadata, raw_name = entry.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        name = os.fsdecode(raw_name)
        if name not in expected_set or kind != b"blob" or mode not in (b"100644", b"100755"):
            raise UpdateError(f"Недопустимый файл в Git: {name!r}.")
        blobs[name] = oid.decode("ascii")
    if missing := expected_set - blobs.keys():
        raise UpdateError("В теге отсутствуют обязательные файлы: " + ", ".join(sorted(missing)))
    files = {}
    for index, name in enumerate(expected, 1):
        view.stage(f"Чтение файлов из Git: {index}/{len(expected)}", detail=True)
        files[name] = _git(repo, "cat-file", "blob", blobs[name]).stdout
    return files


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _unit_targets(
    units: Path, files: dict[str, bytes], repo: Path, installed: str | None,
) -> list[tuple[Path, bytes, int]]:
    targets = []
    for unit in UNITS:
        path = units / unit
        if not _exists(path):
            continue
        if path.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
            raise UpdateError(f"Unit-файл {unit} не является обычным файлом.")
        name = f"systemd/{unit}"
        current = path.read_bytes()
        if current == files[name]:
            continue
        if installed is not None:
            previous = _git(repo, "cat-file", "blob", f"{installed}:{name}", ok=(0, 128))
            if previous.returncode == 0 and current == previous.stdout:
                targets.append((path, files[name], 0o644))
                continue
        raise UpdateError(f"Unit-файл {unit} изменён на сервере. Требуется ручное обновление.")
    return targets


def _ensure_subdirs(root: Path, rel_paths: tuple[str, ...]) -> None:
    seen: set[Path] = set()
    for rel in rel_paths:
        current = root
        for part in Path(rel).parts[:-1]:
            current = current / part
            if current in seen:
                continue
            if not _exists(current):
                current.mkdir(mode=0o755)
                current.chmod(0o755)
            elif current.is_symlink() or not current.is_dir():
                raise UpdateError("Неожиданная структура каталога установки.")
            seen.add(current)


def _targets(app: Path, files: dict[str, bytes], manifest: _Manifest, *, bootstrap: bool):
    core_live = [name for name in LIVE_FILES if _exists(app / name)]
    if core_live and len(core_live) != len(LIVE_FILES):
        raise UpdateError("Рабочие файлы синхронизации установлены не полностью. Нужна ручная установка.")
    live = manifest.live if core_live else ()
    for path in (app, app / "setup"):
        if bootstrap and not _exists(path):
            path.mkdir(mode=0o755)
            path.chmod(0o755)
        if not path.is_dir() or path.is_symlink():
            raise UpdateError("Неожиданная структура каталога установки.")
    _ensure_subdirs(app / "setup", manifest.setup)
    if live:
        _ensure_subdirs(app, live)
    return [
        *((app / "setup" / name, files[name], 0o644) for name in manifest.setup),
        *((app / name, files[name], 0o644) for name in live),
        (app / manifest.launcher, files[manifest.launcher], 0o755),
    ]


def _systemd(*args: str) -> None:
    result = subprocess.run(
        args, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, errors="replace", timeout=30, check=False,
    )
    if result.returncode:
        raise UpdateError(f"{' '.join(args[:2])}: код {result.returncode}. Проверьте журнал systemd.")


def _publish(app: Path, targets, unit_targets, record_installed, view: _StandaloneProgress) -> None:
    view.stage("Подготовка замены и резервных копий")
    stage = Path(tempfile.mkdtemp(prefix=".update-", dir=app))
    unit_stage = None
    prepared: list[tuple[Path, Path, Path | None]] = []
    replaced: list[tuple[Path, Path | None]] = []
    reload_attempted = False
    keep_stage = False
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, SIGNALS)
    try:
        # Keep each unit on the same filesystem as its destination.
        if unit_targets:
            unit_stage = Path(tempfile.mkdtemp(prefix=".rw-banlist-update-", dir=unit_targets[0][0].parent))
        unit_files = []
        for index, (target, content, mode) in enumerate([*targets, *unit_targets]):
            if unit_stage is not None and index >= len(targets):
                staged = unit_stage / target.name
                unit_files.append(str(staged))
            else:
                staged = stage / f"new-{index}"
            staged.write_bytes(content)
            staged.chmod(mode)
            backup = None
            if _exists(target):
                if not stat.S_ISREG(target.lstat().st_mode):
                    raise UpdateError(f"Файл {target} не является обычным файлом.")
                backup = staged.parent / f"old-{index}"
                os.link(target, backup, follow_symlinks=False)
            prepared.append((target, staged, backup))
        if unit_files:
            view.stage("Проверка файлов systemd")
            _systemd("systemd-analyze", "verify", *unit_files)
        try:
            view.stage(f"Установка файлов: {len(prepared)}")
            for target, staged, backup in prepared:
                os.replace(staged, target)
                replaced.append((target, backup))
            if unit_files:
                view.stage("Ожидание systemd: перечитывание файлов служб")
                reload_attempted = True
                _systemd("systemctl", "daemon-reload")
            view.stage("Запись установленной версии", detail=True)
            record_installed()
        except (OSError, UpdateError, subprocess.SubprocessError) as cause:
            view.stage("Восстановление прежних файлов")
            for target, backup in reversed(replaced):
                try:
                    if backup is None:
                        target.unlink()
                    else:
                        os.replace(backup, target)
                except OSError:
                    keep_stage = True
            if keep_stage:
                paths = ", ".join(str(path) for path in (stage, unit_stage) if path is not None)
                raise UpdateError(f"Не удалось полностью отменить обновление. Резервные файлы: {paths}") from None
            if reload_attempted:
                view.stage("Ожидание systemd после восстановления файлов")
                try:
                    _systemd("systemctl", "daemon-reload")
                except (OSError, UpdateError, subprocess.SubprocessError) as reload_error:
                    raise UpdateError(
                        f"Файлы восстановлены, но systemd не перечитал их: {reload_error}"
                    ) from None
            reason = str(cause) if isinstance(cause, UpdateError) else "Не удалось установить обновление."
            raise UpdateError(f"{reason} Файлы восстановлены.") from None
    finally:
        try:
            if not keep_stage:
                if unit_stage is not None:
                    shutil.rmtree(unit_stage)
                shutil.rmtree(stage)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def _update(
    app: Path, units: Path, lock: Path, fresh_clone: Path | None, view: _StandaloneProgress,
    *, migrate_v2: bool = False,
) -> str:
    view.stage("Проверка установки rw-banlist")
    repo = app / "repo.git"
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+b") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UpdateError("Другая операция rw-banlist уже выполняется. Повторите позже.") from None
        if fresh_clone is not None:
            if _exists(repo):
                raise UpdateError("Git-клон уже установлен. Повторите обычную проверку обновлений.")
            source, installed = fresh_clone, None
        elif repo.is_dir() and not repo.is_symlink():
            source, installed = repo, _commit(repo, INSTALLED)
        else:
            raise UpdateError("Нет установленного Git-клона. Запустите установку с GitHub.")

        view.stage("GitHub: получение тегов и обновлений")
        update = _choose(source, installed, view, migrate_v2=migrate_v2)
        if update is None:
            return "Подходящих обновлений нет."
        commit, label = update
        if installed is None:
            success = f"Установлена версия {label}."
        else:
            transition = f"{_version(source, installed)} → {label}"
            with view.lock:
                if view.animate:
                    print("\r\033[2K", end="", file=sys.stderr, flush=True)
                print(f"Доступно обновление: {transition}", flush=True)
                _print_changelog(source, installed, commit)
                print("Установка обновления...", flush=True)
            success = f"Успешно обновлено: {transition}"
        view.stage(f"Проверка версии {label}")
        manifest = _manifest(source, commit, label)
        files = _payload(source, commit, manifest, view)
        unit_targets = _unit_targets(units, files, source, installed)
        targets = _targets(app, files, manifest, bootstrap=fresh_clone is not None)

        def record_installed() -> None:
            _git(source, "update-ref", INSTALLED, commit)
            if fresh_clone is not None:
                os.rename(fresh_clone, repo)

        _publish(app, targets, unit_targets, record_installed, view)
    return success + ("" if fresh_clone else "\nОткройте меню заново.")


def main(argv=None, *, app=None, units=None, lock_path=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    app = Path(app or "/opt/rw-sharedlists")
    try:
        if args in (["--help"], ["-h"]):
            print("Использование: python3 self_update.py [--status | --migrate-v2 | --bootstrap КАТАЛОГ | --manifest-files {setup,live} ФАЙЛ]\n"
                  "Без параметров: проверить и установить совместимое обновление rw-banlist.\n\n"
                  "  --status              Показать установленную версию без обращения к сети.\n"
                  "  --migrate-v2          Перейти с v1 на последнюю стабильную v2.\n"
                  "  --bootstrap КАТАЛОГ   Установить программу из нового Git-клона.\n"
                  "  --manifest-files {setup,live} ФАЙЛ   Проверить payload.json и вывести пути по одному на строку.")
        elif len(args) == 3 and args[0] == "--manifest-files" and args[1] in ("setup", "live"):
            manifest = _parse_manifest(Path(args[2]).read_bytes())
            print(*(manifest.setup if args[1] == "setup" else manifest.live), sep="\n")
        elif args == ["--status"]:
            repo = app / "repo.git"
            if not repo.is_dir() or repo.is_symlink():
                label = app / "setup/local.version"
                print(label.read_text(encoding="utf-8").strip() if label.is_file() else "local")
            else:
                print(_version(repo, _commit(repo, INSTALLED)))
        elif not args or args == ["--migrate-v2"] or (len(args) == 2 and args[0] == "--bootstrap"):
            with _StandaloneProgress() as view:
                result = _update(app, Path(units or "/etc/systemd/system"),
                                 Path(lock_path or f"/run/{NAME}.install.lock"),
                                 Path(args[1]) if len(args) == 2 else None, view, migrate_v2=args == ["--migrate-v2"])
            print(result, flush=True)
        else:
            print("Ошибка: проверьте параметры. Справка: python3 self_update.py --help", file=sys.stderr)
            return 2
    except KeyboardInterrupt:
        print("Прервано. Проверьте установленную версию в меню rw-banlist.", file=sys.stderr)
        return 130
    except UpdateError as error:
        print(f"Ошибка обновления: {error}", file=sys.stderr)
        return 1
    except subprocess.TimeoutExpired as error:
        print(f"Ошибка обновления: {error.cmd[0]} не ответил за {error.timeout} с.", file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError) as error:
        print(f"Ошибка обновления: {type(error).__name__}. Проверьте права и свободное место.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
