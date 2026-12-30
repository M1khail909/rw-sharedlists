# `rw-sharedlists` verification map

This directory is the maintained source for verifying the user-facing behavior of `rw-sharedlists` (`rw-banlist`). Read this index before driving the app, then follow the matching feature file as the recipe.

## Baseline preconditions

- Launch an isolated sandbox with `HARNESS=".agents/skills/verify-rw-sharedlists/control-rw"` and `"$HARNESS" launch --run-id "$RUN_ID"`.
- Pick a unique `RUN_ID` per run so `/tmp/rw-verify-state/$RUN_ID` and `/tmp/rw-verify-evidence/$RUN_ID` never collide with concurrent runs.
- Run `"$HARNESS" doctor --run-id "$RUN_ID"` and require `[OK]` on all four checks (`bwrap`, `bash`, `state_dir`, `sandbox_probe`).
- Never drive the host's `/etc/remnawave-ip-sync`, `/opt/rw-sharedlists`, or a live Remnawave panel from a development machine.

## Driving conventions

- Start every feature recipe from a freshly launched sandbox unless its `Preconditions:` say it requires an already configured installation.
- Prefer exact Russian menu prompts (`Пункт (0–5):`, `Пункт:`, `Расписание [1]:`) and literal CLI flags over positional assumptions.
- Run non-interactive sandbox commands through `"$HARNESS" exec --run-id "$RUN_ID" -- <command>`.
- Run interactive terminal menu journeys through `"$HARNESS" pty --run-id "$RUN_ID" --step "PROMPT=ANSWER" ... -- rw-banlist`.
- Run `sync_shared_lists.py` reconciliation checks through `"$HARNESS" sync-cli --scenario <name> -- <args>`.
- Always run `"$HARNESS" cleanup --run-id "$RUN_ID"` after the journey (including failed attempts). Cleanup removes `/tmp/rw-verify-state/$RUN_ID` and preserves `/tmp/rw-verify-evidence/$RUN_ID`.

## Proof and skip reporting

- Capture both the user action (command or PTY transcript) and the resulting state (installed config files, permissions, schedule files, fake systemd call log, or HTTP request log).
- CLI proof includes the command, stdout, stderr, and exit code.
- Mutation proof includes a second read-only view of the persisted state (`rw-banlist status`, `config.env`, `exclusions`, `/etc/cron.d/remnawave-ip-sync`, or `final_panel_state`).
- Dry-run proof observes zero mutating HTTP requests or zero published config/script files rather than trusting the flag name.
- Always pass `--forbid-secret` on PTY runs that accept a panel token or Caddy key.
- Report any unreachable path with the attempted command and the unmet precondition. Do not report a skipped entry point as verified through a different path.

## Feature entry contract

Each feature file starts with an H1 title and one paragraph describing the user-visible behavior. It then uses exactly four H2 sections in this order:

1. `Sub-features` lists short IDs with one line for each behavior.
2. `How to get to it (user POV)` lists every user entry point.
3. `Driving it with control-rw` starts with `Preconditions:` and uses labeled bullets pairing each user action with an exact command and observable result.
4. `Gotchas` lists traps that can waste or invalidate a verification run.

## Features

- [Initial setup](./initial-setup.md) covers `install.sh`, headless `configure.sh --non-interactive`, interactive `rw-banlist` first setup, dry-run failure rollback, and detached `first-run.sh` schedule activation.
- [Sync and check](./sync-and-check.md) covers `rw-banlist check`, `rw-banlist sync`, the `Синхронизация` menu, and direct `sync_shared_lists.py` reconciliation (`--dry-run`, exclusions, `--blocklist-de-ssh`, `--delete-panel-lists`).
- [Settings and schedule](./settings-and-schedule.md) covers `rw-banlist` `Настройки`: switching `systemd` vs `cron`, changing IPsum level, managing exclusions, toggling `blocklist.de SSH`, and rotating credentials/URL.
- [Service and history](./service-and-history.md) covers `rw-banlist status`, `rw-banlist history`, and the `Служба` menu (`Состояние службы`, `Подробные логи`).
- [Software update](./software-update.md) covers version checks, daily updates and the journal on a local install.
- [Uninstall](./uninstall.md) covers `rw-banlist` `Удаление программы` (local-only mode 1, local + panel lists mode 2, cancellation, and preserving unrelated files).
