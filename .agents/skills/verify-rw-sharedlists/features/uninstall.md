# Uninstall

Uninstall stops active timers, cron jobs, and transient units, optionally deletes managed lists from the Remnawave panel, removes local config/units/cache/launcher files, and preserves unrelated cron jobs, drop-ins, and cache directories.

## Sub-features

- `uninstall-cancel` aborts with zero deletions when the confirmation prompt is declined.
- `uninstall-local-only` (mode `1`) removes `/opt/rw-sharedlists`, `/etc/remnawave-ip-sync`, unit files, `/etc/cron.d/remnawave-ip-sync`, and `/usr/local/bin/rw-banlist` while leaving panel lists untouched.
- `uninstall-with-panel` (mode `2`) invokes `sync_shared_lists.py --delete-panel-lists` via `systemd-run --wait` before deleting local files; if panel deletion fails, local files and tokens are kept while schedules are disabled.
- `uninstall-preserves-unrelated` keeps unrelated files in `/etc/cron.d/`, `/etc/systemd/system/remnawave-ip-sync.service.d/`, and `/var/cache/`.

## How to get to it (user POV)

- On a configured host: open `rw-banlist` → `5 Удаление программы` → `1 Только программу и локальные данные` or `2 Программу, данные и списки из панели` → confirm `y`.
- On an unconfigured host: open `rw-banlist` → `2 Удалить программу` → `1 Только программу и локальные данные` → confirm `y`.

## Driving it with control-rw

Preconditions:

- Complete [Initial setup](./initial-setup.md) in `$RUN_ID`.
- Seed unrelated sentinel files so preservation is observable: `"$HARNESS" exec --run-id "$RUN_ID" -- /bin/bash -c 'mkdir -p /etc/cron.d /etc/systemd/system/remnawave-ip-sync.service.d /var/cache/unrelated && touch /etc/cron.d/unrelated /etc/systemd/system/remnawave-ip-sync.service.d/90-unrelated.conf /var/cache/unrelated/keep'`.

- **Cancel uninstall preserves installation.** Run `"$HARNESS" pty --run-id "$RUN_ID" --step "Пункт (0–5):=5" --step "Пункт:=1" --step "Удалить rw-banlist и локальные данные?:=n" --step "Пункт (0–5):=0" --evidence "/tmp/rw-verify-evidence/$RUN_ID/uninstall-cancel.txt" -- rw-banlist`. Exit code is `0`, transcript contains `Удаление отменено.`, and `/usr/local/bin/rw-banlist` and `/etc/remnawave-ip-sync/token` still exist.
- **Panel deletion failure keeps local files and disables schedules.** Run `"$HARNESS" pty --run-id "$RUN_ID" --env PANEL_REMOVE_STATUS=1 --step "Пункт (0–5):=5" --step "Пункт:=2" --step "Удалить rw-banlist, локальные данные и списки из панели?:=y" --step "Пункт (0–5):=0" --evidence "/tmp/rw-verify-evidence/$RUN_ID/uninstall-panel-fail.txt" -- rw-banlist`. Transcript reports `удаление списков не подтверждено`; `/etc/remnawave-ip-sync/token` and `/usr/local/bin/rw-banlist` still exist, while `remnawave-ip-sync.timer` is disabled.
- **Mode 2 uninstall succeeds and removes local files.** Run `"$HARNESS" pty --run-id "$RUN_ID" --env PANEL_REMOVE_STATUS=0 --step "Пункт (0–5):=5" --step "Пункт:=2" --step "Удалить rw-banlist, локальные данные и списки из панели?:=y" --evidence "/tmp/rw-verify-evidence/$RUN_ID/uninstall-full.txt" -- rw-banlist`. Exit code is `0` and transcript confirms `Программа и локальные данные удалены.`.
- **Confirm removal and unrelated preservation.** Run `"$HARNESS" exec --run-id "$RUN_ID" --evidence "/tmp/rw-verify-evidence/$RUN_ID/uninstall-verify.txt" -- /bin/bash -c 'test ! -e /usr/local/bin/rw-banlist && test ! -e /opt/rw-sharedlists && test ! -e /etc/remnawave-ip-sync && test ! -e /etc/systemd/system/remnawave-ip-sync.service && test -e /etc/cron.d/unrelated && test -e /etc/systemd/system/remnawave-ip-sync.service.d/90-unrelated.conf && test -e /var/cache/unrelated/keep && echo VERIFIED_CLEAN'`. Exit code is `0` and stdout prints `VERIFIED_CLEAN`.

## Gotchas

- After a successful uninstall, `rw-banlist` exits immediately (no second `Пункт (0–5):` prompt), because the launcher itself has been removed.
- On an unconfigured host, `Удалить программу` is menu item `2` (not `5`), and mode `2` (panel list deletion) is not offered.
- The `remnawave-ip-sync.service.d` directory is only removed if empty (`rmdir --ignore-fail-on-non-empty`), so `90-unrelated.conf` must survive.
