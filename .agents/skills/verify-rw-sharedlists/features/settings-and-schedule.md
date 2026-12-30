# Settings and schedule

Settings and schedule let an administrator change the sync scheduler (`systemd` timer vs `cron`), IPsum threshold (`1`–`8`), global exclusions, `blocklist.de SSH` toggle, panel URL, and panel/Caddy credentials through `rw-banlist` → `2 Настройки`, with every change gated by a systemd dry-run before publication.

## Sub-features

- `settings-schedule-cron` switches from `systemd` timer to daily `cron` at a chosen `HH:MM` time after first-run succeeds.
- `settings-ipsum-level` updates `IPSUM_LEVEL` in `/etc/remnawave-ip-sync/config.env`.
- `settings-ssh-toggle` previews or enables/disables `BLOCKLIST_DE_SSH` (`on`/`off`).
- `settings-exclusions` adds/removes IPv4/IPv6/CIDR exclusions in a draft before validating and saving.
- `settings-credentials` rotates the Remnawave token or adds/removes the optional Caddy `X-Api-Key` and its `10-caddy-auth.conf` drop-in.

## How to get to it (user POV)

- Open `rw-banlist` → `2 Настройки`, then choose `1 Расписание`, `2 Уровень IPsum`, `3 Исключения`, `4 blocklist.de SSH`, `5 Токены и ключи`, or `6 Адрес панели`.
- Or invoke `bash /opt/rw-sharedlists/setup/configure.sh` with `--scheduler`, `--cron-time`, `--ipsum-level`, `--blocklist-de-ssh`, `--exclusions-file`, `--panel-url`, `--rotate-token`, `--rotate-caddy-key`, or `--remove-caddy-key`.

## Driving it with control-rw

Preconditions:

- Complete [Initial setup](./initial-setup.md) in `$RUN_ID` (`systemd` scheduler active, `IPSUM_LEVEL=3`, `BLOCKLIST_DE_SSH=off`).

- After each successful save below, run `"$HARNESS" drain-first-run --run-id "$RUN_ID" --evidence "/tmp/rw-verify-evidence/$RUN_ID/$CHANGE-job.txt"` before the next edit. Set `CHANGE` to `cron`, `level`, `ssh` or `caddy` for that step. Expect exit `0`.

- **Switch schedule to cron via menu.** Run `"$HARNESS" pty --run-id "$RUN_ID" --step "Пункт (0–5):=2" --step "Пункт:=1" --step "Пункт:=2" --step "Время сервера (ЧЧ:ММ) [03:30]:=06:15" --step "Пункт:=0" --step "Пункт (0–5):=0" --evidence "/tmp/rw-verify-evidence/$RUN_ID/settings-cron.txt" -- rw-banlist`. After draining, verify `/etc/cron.d/remnawave-ip-sync` exists with `15 6 * * *` and `remnawave-ip-sync.timer` is disabled.
- **Change IPsum level via menu.** Run `"$HARNESS" pty --run-id "$RUN_ID" --step "Пункт (0–5):=2" --step "Пункт:=2" --step "Новый уровень IPsum (1–8; Enter — отмена):=5" --step "Пункт:=0" --step "Пункт (0–5):=0" --evidence "/tmp/rw-verify-evidence/$RUN_ID/settings-level.txt" -- rw-banlist`. Confirm `grep -qx 'IPSUM_LEVEL=5' /etc/remnawave-ip-sync/config.env` via `control-rw exec`.
- **Enable blocklist.de SSH via menu.** Run `"$HARNESS" pty --run-id "$RUN_ID" --step "Пункт (0–5):=2" --step "Пункт:=4" --step "Пункт:=2" --step "Пункт:=0" --step "Пункт (0–5):=0" --evidence "/tmp/rw-verify-evidence/$RUN_ID/settings-ssh.txt" -- rw-banlist`. Confirm `grep -qx 'BLOCKLIST_DE_SSH=on' /etc/remnawave-ip-sync/config.env` via `control-rw exec`.
- **Add Caddy API key without leaking it.** Run `"$HARNESS" pty --run-id "$RUN_ID" --step "Пункт (0–5):=2" --step "Пункт:=5" --step "Пункт:=2" --step "Новый ключ Caddy Auth Portal (ввод скрыт; Enter — отмена):=verify-caddy-secret" --step "Пункт:=0" --step "Пункт (0–5):=0" --forbid-secret "verify-caddy-secret" --evidence "/tmp/rw-verify-evidence/$RUN_ID/settings-caddy.txt" -- rw-banlist`. Confirm `/etc/remnawave-ip-sync/caddy-api-key` has mode `600` and `/etc/systemd/system/remnawave-ip-sync.service.d/10-caddy-auth.conf` exists.
- **Confirm combined state.** Run `"$HARNESS" exec --run-id "$RUN_ID" --evidence "/tmp/rw-verify-evidence/$RUN_ID/settings-status.txt" -- rw-banlist status`. Output reflects `cron` `06:15`, IPsum `5` and `· SSH`. Check the key and drop-in separately as above. Status omits Caddy.

## Gotchas

- After a failed first sync, choose `2 Настройки` → `1 Расписание` → `3 Повторить запуск с сохранённым расписанием`. Drain the new job and check the saved schedule with `rw-banlist status`.
- Disabling `blocklist.de SSH` sets `BLOCKLIST_DE_SSH=off` and leaves `rwp-blocklist-de-ssh` untouched in the panel; do not expect a `DELETE` call.
- `CRON_ACTIVE=1` is the default in `control-rw`; pass `--env CRON_ACTIVE=0` to test rejection when `cron.service` is inactive.
