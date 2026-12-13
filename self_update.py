#!/usr/bin/env python3
"""Install rw-banlist from Git tags without reconfiguring synchronization."""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

NAME = "remnawave-ip-sync"
INSTALLED = "refs/rw-banlist/installed"
TAG = re.compile(r"v(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
UNITS = tuple(f"{NAME}{suffix}.{kind}" for suffix in ("", "-update")
              for kind in ("service", "timer"))
LIVE_FILES = ("sync_shared_lists.py", "systemd/first-run.sh")
SETUP_FILES = ("configure.sh", "self_update.py", *LIVE_FILES, "systemd/sync-history.py",
               *(f"systemd/{unit}" for unit in UNITS))
PAYLOAD = (*SETUP_FILES, "rw-banlist")


class UpdateError(Exception):
    pass


def _git(repo: Path, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    # Use the controlled clone's config, not the invoking user's Git config or hooks.
    env = {"PATH": os.environ.get("PATH", os.defpath), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "--git-dir", str(repo), *args],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60, check=False,
    )
    if result.returncode not in ok:
        message = result.stderr.decode(errors="replace").strip()
        raise UpdateError(f"Git {args[0]}: {message or f'код {result.returncode}'}")
    return result


def _tags(repo: Path, *args: str) -> list[tuple[tuple[int, int, int], str]]:
    tags = []
    for tag in _git(repo, "tag", "--list", *args).stdout.decode(errors="replace").splitlines():
        if match := TAG.fullmatch(tag):
            tags.append(((int(match[1]), int(match[2]), int(match[3])), tag))
    return sorted(tags, reverse=True)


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
            # Keep control characters from commit subjects out of the terminal.
            print("  - " + "".join(c if c.isprintable() else " " for c in line))
    if not log.stdout:
        print("  Новых коммитов нет.")


def _choose(repo: Path, installed: str | None) -> tuple[str, str] | None:
    _git(repo, "fetch", "--atomic", "--no-tags", "origin", "refs/tags/*:refs/tags/*")
    tags = _tags(repo)
    if installed is None and not tags:
        return _commit(repo, "refs/heads/main"), "main (стабильных тегов пока нет)"
    current = _tags(repo, "--points-at", installed) if installed is not None else []
    if current:
        version = current[0][0]
        # Major upgrades can require manual configuration changes.
        tags = [(number, tag) for number, tag in tags if number[0] == version[0] and number > version]
    if not tags:
        return None
    _, tag = tags[0]
    candidate = _commit(repo, f"refs/tags/{tag}")
    if candidate == installed:
        return None
    if installed is not None and not current:
        # Don't roll back a main-branch bootstrap to a tag on an older/unrelated commit.
        if _git(repo, "merge-base", "--is-ancestor", installed, candidate, ok=(0, 1)).returncode:
            return None
    return candidate, tag


def _payload(repo: Path, commit: str) -> dict[str, bytes]:
    entries = _git(repo, "ls-tree", "-rz", commit, "--", *PAYLOAD).stdout.split(b"\0")
    blobs: dict[str, str] = {}
    for entry in filter(None, entries):
        metadata, raw_name = entry.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        name = os.fsdecode(raw_name)
        if name not in PAYLOAD or kind != b"blob" or mode not in (b"100644", b"100755"):
            raise UpdateError(f"Недопустимый файл в Git: {name!r}.")
        blobs[name] = oid.decode("ascii")
    if missing := set(PAYLOAD) - blobs.keys():
        raise UpdateError("В теге отсутствуют обязательные файлы: " + ", ".join(sorted(missing)))
    return {name: _git(repo, "cat-file", "blob", blobs[name]).stdout for name in PAYLOAD}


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


def _targets(app: Path, files: dict[str, bytes], *, bootstrap: bool):
    live = [name for name in LIVE_FILES if _exists(app / name)]
    if live and len(live) != len(LIVE_FILES):
        raise UpdateError("Рабочие файлы синхронизации установлены не полностью. Нужна ручная установка.")
    dirs = [app, app / "setup", app / "setup/systemd"]
    if live:
        dirs.append(app / "systemd")
    for path in dirs:
        if bootstrap and not _exists(path):
            path.mkdir(mode=0o755)
            path.chmod(0o755)
        if not path.is_dir() or path.is_symlink():
            raise UpdateError("Неожиданная структура каталога установки.")
    return [*((app / "setup" / name, files[name], 0o644) for name in SETUP_FILES),
            *((app / name, files[name], 0o644) for name in live),
            (app / "rw-banlist", files["rw-banlist"], 0o755)]


def _systemd(*args: str) -> None:
    result = subprocess.run(
        args, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, errors="replace", timeout=30, check=False,
    )
    if result.returncode:
        detail = result.stderr.strip() or f"код {result.returncode}"
        raise UpdateError(f"{' '.join(args[:2])}: {detail}")


def _publish(app: Path, targets, unit_targets, record_installed) -> None:
    stage = Path(tempfile.mkdtemp(prefix=".update-", dir=app))
    unit_stage = None
    prepared: list[tuple[Path, Path, Path | None]] = []
    replaced: list[tuple[Path, Path | None]] = []
    reload_attempted = False
    keep_stage = False
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT, signal.SIGHUP})
    try:
        # Keep each unit on the same filesystem as its destination.
        if unit_targets:
            unit_stage = Path(tempfile.mkdtemp(prefix=".rw-banlist-update-", dir=unit_targets[0][0].parent))
        unit_files = []
        # Switch executable payloads before putting their units on disk.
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
            _systemd("systemd-analyze", "verify", *unit_files)
        try:
            for target, staged, backup in prepared:
                os.replace(staged, target)
                replaced.append((target, backup))
            if unit_files:
                reload_attempted = True
                _systemd("systemctl", "daemon-reload")
            record_installed()
        except (OSError, UpdateError, subprocess.SubprocessError):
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
                try:
                    _systemd("systemctl", "daemon-reload")
                except (OSError, UpdateError, subprocess.SubprocessError) as reload_error:
                    raise UpdateError(
                        f"Файлы восстановлены, но systemd не перечитал их: {reload_error}"
                    ) from None
            raise
    finally:
        try:
            if not keep_stage:
                if unit_stage is not None:
                    shutil.rmtree(unit_stage)
                shutil.rmtree(stage)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def _update(app: Path, units: Path, lock: Path, fresh_clone: Path | None) -> None:
    repo = app / "repo.git"
    with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+b") as fd:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UpdateError("Другая операция rw-banlist уже выполняется. Повтори позже.") from None
        if fresh_clone is not None:
            if _exists(repo):
                raise UpdateError("Git-клон уже установлен. Повтори обычную проверку обновлений.")
            source, installed = fresh_clone, None
        elif repo.is_dir() and not repo.is_symlink():
            source, installed = repo, _commit(repo, INSTALLED)
        else:
            raise UpdateError("Нет установленного Git-клона. Запусти установку с GitHub.")

        update = _choose(source, installed)
        if update is None:
            print("Нового совместимого стабильного тега нет.")
            return
        commit, label = update
        if installed is None:
            success = f"Установлена версия {label}."
        else:
            transition = f"{_version(source, installed)} → {label}"
            print(f"Доступно обновление: {transition}", flush=True)
            _print_changelog(source, installed, commit)
            print("Установка обновления...", flush=True)
            success = f"Успешно обновлено: {transition}"
        files = _payload(source, commit)
        unit_targets = _unit_targets(units, files, source, installed)
        targets = _targets(app, files, bootstrap=fresh_clone is not None)

        def record_installed() -> None:
            _git(source, "update-ref", INSTALLED, commit)
            if fresh_clone is not None:
                os.rename(fresh_clone, repo)

        _publish(app, targets, unit_targets, record_installed)
    print(success)
    print("Заново открой меню, чтобы загрузить изменения.")


def main(argv=None, *, app=None, units=None, lock_path=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    app = Path(app or "/opt/rw-sharedlists")
    try:
        if args == ["--status"]:
            repo = app / "repo.git"
            if not repo.is_dir() or repo.is_symlink():
                print("локальная установка без Git")
            else:
                print(_version(repo, _commit(repo, INSTALLED)))
        elif not args or (len(args) == 2 and args[0] == "--bootstrap"):
            _update(app, Path(units or "/etc/systemd/system"),
                    Path(lock_path or f"/run/{NAME}.install.lock"),
                    Path(args[1]) if args else None)
        else:
            return 2
    except (UpdateError, OSError, subprocess.SubprocessError) as error:
        print(f"Ошибка обновления: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
