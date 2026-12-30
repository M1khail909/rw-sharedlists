# Service and history

Service and history let an administrator inspect the configured panel host, schedule, timer/cron state, detailed systemd journal logs, and a summary of the last ten completed sync jobs parsed from journald by `systemd/sync-history.py`.

## Sub-features

- `service-status-cli` prints the overview and service/schedule state via `rw-banlist status`.
- `service-history-cli` summarizes the last 10 sync jobs from journald JSON via `rw-banlist history`.
- `service-menu-logs` displays service status (`3 → 1`) and filtered journal logs (`3 → 2`, stripping internal `INFO RWP-*` marker lines).
- `service-unconfigured-error` exits `1` with an actionable error when `rw-banlist status|history` is run before initial setup.

## How to get to it (user POV)

- Run `rw-banlist status` or `rw-banlist history` in a terminal.
- Open `rw-banlist` → `1 Синхронизация` → `3 Журнал синхронизации`.
- Open `rw-banlist` → `3 Служба` → `1 Состояние службы` or `2 Подробные логи`.

## Driving it with control-rw

Preconditions:

- For `service-unconfigured-error`, use a freshly launched sandbox before running `configure.sh`.
- For status, history, and logs, complete [Initial setup](./initial-setup.md) in `$RUN_ID`. `control-rw launch` pre-seeds `/run/rw-verify-fixture/history.jsonl` with a completed sync invocation.

- **Unconfigured CLI subcommand fails cleanly.** Before setup, run `"$HARNESS" exec --run-id "$RUN_ID" --evidence "/tmp/rw-verify-evidence/$RUN_ID/status-unconfigured.txt" -- rw-banlist status`. Exit code is `1` and stderr instructs the user to run initial setup.
- **CLI status after setup.** After setup and `drain-first-run`, run `"$HARNESS" exec --run-id "$RUN_ID" --evidence "/tmp/rw-verify-evidence/$RUN_ID/service-status.txt" -- rw-banlist status`. Exit code is `0`; stdout displays the panel host, IPsum level, exclusions count, and active schedule.
- **CLI history summarizes journald records.** Run `"$HARNESS" exec --run-id "$RUN_ID" --evidence "/tmp/rw-verify-evidence/$RUN_ID/service-history.txt" -- rw-banlist history`. Exit code is `0`; stdout shows `Последние 10 запусков` and the seeded completed run summary (`Служба завершена`) from `systemd/sync-history.py`.
- **Interactive service menu logs.** Run `"$HARNESS" pty --run-id "$RUN_ID" --step "Пункт (0–5):=3" --step "Пункт:=2" --step "Пункт:=0" --step "Пункт (0–5):=0" --evidence "/tmp/rw-verify-evidence/$RUN_ID/service-logs.txt" -- rw-banlist`. Exit code is `0`; transcript shows `Журнал · последние 60 записей`, includes the human-readable `HTTP 202` line, and omits the raw `INFO RWP-CHANGES` marker line.

## Gotchas

- `systemd/sync-history.py` reads the system journal in reverse. It combines PID 1 job and failure records for `UNIT=remnawave-ip-sync.service` with service messages for `_SYSTEMD_UNIT=remnawave-ip-sync.service`. Filtering by the latter alone misses job boundaries.
- `show_log` intentionally hides lines containing `INFO RWP-` so machine-readable markers do not clutter operator logs.
