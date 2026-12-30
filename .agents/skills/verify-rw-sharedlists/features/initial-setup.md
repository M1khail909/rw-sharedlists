# Initial setup

Initial setup installs the `rw-banlist` launcher and setup payload, validates panel connectivity with a systemd dry-run before publishing credentials or units, and activates the selected `systemd` or `cron` schedule only after the detached first sync succeeds.

## Sub-features

- `setup-headless-systemd` configures URL, token, exclusions, IPsum level, and `systemd` timer via `configure.sh --non-interactive`.
- `setup-manual` runs the first sync once with `--scheduler manual`. Headless `--skip-first-sync` publishes settings without queuing a job or activating a schedule.
- `setup-dry-run-reject` aborts without publishing `/opt/rw-sharedlists/sync_shared_lists.py` or `/etc/remnawave-ip-sync/config.env` when the dry-run fails.
- `setup-first-run-handoff` enables `remnawave-ip-sync.timer` (or writes `/etc/cron.d/remnawave-ip-sync`) inside `systemd/first-run.sh` after the sync service succeeds.
- `setup-first-run-failure` leaves the timer disabled when the detached first sync exits non-zero.
- `setup-interactive-menu` completes initial setup through `rw-banlist` → `1 Первоначальная настройка`.

## How to get to it (user POV)

- Run `sudo bash install.sh`, then run `rw-banlist` and choose `1 Первоначальная настройка`.
- Run `bash /opt/rw-sharedlists/setup/configure.sh --non-interactive --url <HTTPS_URL> --token-file <PATH> ...` as `root`.

## Driving it with control-rw

Preconditions:

- Sandbox is freshly launched via `"$HARNESS" launch --run-id "$RUN_ID"` and `"$HARNESS" doctor --run-id "$RUN_ID"` exits `0`.
- `/etc/remnawave-ip-sync/config.env` does not exist yet.

- **Prepare token file inside sandbox.** Create a `600`-mode token file in `/tmp`. Run `"$HARNESS" exec --run-id "$RUN_ID" -- /bin/bash -c 'umask 077; printf "verify-panel-token\n" > /tmp/panel.token'`. Exit code is `0`.
- **Dry-run failure leaves state unpublished.** Run headless setup with `DRY_STATUS=1`. Run `"$HARNESS" exec --run-id "$RUN_ID" --env DRY_STATUS=1 --evidence "/tmp/rw-verify-evidence/$RUN_ID/setup-dry-fail.txt" -- /bin/bash /opt/rw-sharedlists/setup/configure.sh --non-interactive --url https://panel.example.org --token-file /tmp/panel.token --exclude 192.0.2.17 --ipsum-level 3 --blocklist-de-ssh off --scheduler systemd`. Exit code is non-zero; verify neither `/etc/remnawave-ip-sync/config.env` nor `/opt/rw-sharedlists/sync_shared_lists.py` exists via `"$HARNESS" exec --run-id "$RUN_ID" -- /bin/bash -c 'test ! -e /etc/remnawave-ip-sync/config.env && test ! -e /opt/rw-sharedlists/sync_shared_lists.py'`.
- **Headless setup succeeds and queues first run.** Run `"$HARNESS" exec --run-id "$RUN_ID" --evidence "/tmp/rw-verify-evidence/$RUN_ID/setup-headless.txt" -- /bin/bash /opt/rw-sharedlists/setup/configure.sh --non-interactive --url https://panel.example.org --token-file /tmp/panel.token --exclude 192.0.2.17 --exclude 2001:db8::/64 --ipsum-level 3 --blocklist-de-ssh off --scheduler systemd`. Exit code is `0`.
- **Verify published files and permissions before first run.** Run `"$HARNESS" exec --run-id "$RUN_ID" --evidence "/tmp/rw-verify-evidence/$RUN_ID/setup-files.txt" -- /bin/bash -c 'stat -c "%a %n" /etc/remnawave-ip-sync /etc/remnawave-ip-sync/token /etc/remnawave-ip-sync/exclusions && cat /etc/remnawave-ip-sync/config.env && cat /etc/remnawave-ip-sync/exclusions && test -f /opt/rw-sharedlists/sync_shared_lists.py && test -f /etc/systemd/system/remnawave-ip-sync.service'`. Directory is `700`, `token` and `exclusions` are `600`, `config.env` has `REMNAWAVE_URL=https://panel.example.org` and `IPSUM_LEVEL=3`, and `remnawave-ip-sync.timer` is not active yet.
- **Drain detached first run.** Run `"$HARNESS" drain-first-run --run-id "$RUN_ID" --evidence "/tmp/rw-verify-evidence/$RUN_ID/first-run.txt"`. Exit code is `0` and fake `systemctl enable --now remnawave-ip-sync.timer` is recorded in `/run/rw-verify-fixture/calls`.
- **Confirm status from second user-facing view.** Run `"$HARNESS" exec --run-id "$RUN_ID" --evidence "/tmp/rw-verify-evidence/$RUN_ID/status-after-setup.txt" -- rw-banlist status`. Exit code is `0` and stdout shows `panel.example.org`, `IPsum` level `3`, exclusions count `2`, and active `systemd` timer.
- **Check no secret leaked.** Run `"$HARNESS" exec --run-id "$RUN_ID" -- /bin/bash -c '! grep -q verify-panel-token /run/rw-verify-fixture/calls'`. Exit code is `0`.

- **Test interactive failure and retry.** In a fresh sandbox, run the following command. Expect a successful handoff with no token in the transcript.

```bash
"$HARNESS" pty --run-id "$RUN_ID" \
  --step "Пункт (0–3):=1" --step "Расписание [1]:=1" --step "Уровень IPsum (1–8) [3]:=3" \
  --step "Добавить список blocklist.de SSH за 48 часов?=n" \
  --step "Нужен ключ Caddy Auth Portal (X-Api-Key)?=n" \
  --step "Адрес или подсеть:=192.0.2.17" --step "Адрес или подсеть:=" \
  --step "Адрес панели (HTTPS, без /api и секретного пути входа):=https://panel.example.org" \
  --step "Токен Remnawave API (ввод скрыт):=verify-panel-token" --step "Пункт (0–5):=0" \
  --forbid-secret verify-panel-token --evidence "/tmp/rw-verify-evidence/$RUN_ID/interactive.txt" -- rw-banlist
```

- **Fail the first sync.** Run `"$HARNESS" drain-first-run --run-id "$RUN_ID" --env SYNC_STATUS=1 --evidence "/tmp/rw-verify-evidence/$RUN_ID/failed-job.txt"`. Expect exit `1`. Run doctor and check that `rw-banlist status` shows the timer stopped. Use the [schedule retry](./settings-and-schedule.md) to activate it.
- **Check headless alternatives.** Repeat the token and successful setup steps in separate fresh runs. Replace `--scheduler systemd` with `--scheduler manual`, drain and check for `Последующие запуски — вручную.`. In the other run append `--skip-first-sync` and check for `Первый запуск пропущен.` without draining. In both runs verify `"$HARNESS" exec --run-id "$RUN_ID" -- bash -ec 'test ! -e /run/rw-verify-fixture/queued && test ! -e /run/rw-verify-fixture/timer-enabled && test ! -e /etc/cron.d/remnawave-ip-sync'`.

## Gotchas

- `configure.sh --non-interactive` refuses to overwrite an existing `/etc/remnawave-ip-sync/config.env`. Start from a fresh `--run-id` to test headless initial setup again.
- Successful handoff from `configure.sh` is **not** first-sync success; you must run `control-rw drain-first-run` to prove schedule activation.
- In interactive `rw-banlist` setup, `NO_COLOR=1` (set automatically by `control-rw pty`) uses plain text prompts rather than ANSI cursor sliders, keeping prompt matching deterministic.
