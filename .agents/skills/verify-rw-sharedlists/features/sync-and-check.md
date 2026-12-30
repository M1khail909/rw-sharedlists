# Sync and check

Sync and check compare public IP feeds (`rwp-ipsum`, `rwp-gist-blacklist`, `rwp-spamhaus-drop`, and optionally `rwp-blocklist-de-ssh`) against Remnawave shared lists, apply exclusions, and either print a dry-run plan without mutating the panel or write changes and queue panel sync (`HTTP 202`).

## Sub-features

- `sync-dry-run` computes `create`/`update`/`unchanged` plans and sends zero `POST`/`PATCH`/`DELETE` requests.
- `sync-reconcile-and-queue` writes only changed lists, removes duplicates, and requests `POST .../sync` for every managed list including unchanged ones.
- `sync-exclusions-and-ssh` subtracts exclusions from all lists and subtracts IPsum entries from `rwp-blocklist-de-ssh`.
- `sync-delete-panel-lists` deletes managed lists without downloading any external feeds.
- `sync-menu-and-cli` runs dry-run (`rw-banlist check`) and manual sync (`rw-banlist sync`) from both CLI subcommands and the `Синхронизация` menu.

## How to get to it (user POV)

- Run `rw-banlist check` or `rw-banlist sync` in a terminal.
- Open `rw-banlist` → `1 Синхронизация` → `1 Проверить без записи` or `2 Обновить списки в панели`.
- Run `python3 sync_shared_lists.py [--dry-run] [--ipsum-level 1..8] [--blocklist-de-ssh on|off] [--exclusions-file PATH] [--delete-panel-lists]` directly.

## Driving it with control-rw

Preconditions:

- For direct reconciler proofs (`sync-cli`), no sandbox launch is required.
- For `rw-banlist check` and `rw-banlist sync`, complete [Initial setup](./initial-setup.md) first in `$RUN_ID`.

- **Dry-run sends no mutations.** Run `"$HARNESS" sync-cli --scenario create-all --evidence "/tmp/rw-verify-evidence/$RUN_ID/sync-dry-run.json" -- --dry-run`. Exit code is `0`; stdout lists `rwp-ipsum`, `rwp-gist-blacklist`, and `rwp-spamhaus-drop` with `действие — создание`; recorded `requests` contain only `GET` methods and `final_panel_state` is `{}`.
- **Full reconciliation with exclusions and SSH list.** On the host, run `printf "192.0.2.17\n" > "/tmp/rw-verify-evidence/$RUN_ID/exclusions.txt"` after creating the evidence directory. Then run `"$HARNESS" sync-cli --scenario update-and-unchanged --evidence "/tmp/rw-verify-evidence/$RUN_ID/sync-apply.json" -- --blocklist-de-ssh on --exclusions-file "/tmp/rw-verify-evidence/$RUN_ID/exclusions.txt"`. Exit code is `0`; `rwp-ipsum` is updated (`PATCH`, deduplicated, `192.0.2.17` excluded), `rwp-gist-blacklist` is unchanged (no write), `rwp-spamhaus-drop` and `rwp-blocklist-de-ssh` are created (`POST`, `198.51.100.1` omitted from SSH because it is in IPsum), and all four lists receive `POST /api/node-plugins/shared-lists/actions/sync`.
- **Delete panel lists skips feed downloads.** Run `"$HARNESS" sync-cli --scenario delete-all --evidence "/tmp/rw-verify-evidence/$RUN_ID/sync-delete.json" -- --blocklist-de-ssh on --delete-panel-lists`. Exit code is `0`; recorded `requests` contain only panel `GET .../by-name` and `DELETE /api/node-plugins/shared-lists` calls (zero feed URLs) and `final_panel_state` is `{}`.
- **Invalid configuration exits 2 without network calls.** Run `"$HARNESS" sync-cli --scenario invalid-config --evidence "/tmp/rw-verify-evidence/$RUN_ID/sync-bad-config.json"`. Exit code is `2` and `requests` is `[]`.
- **CLI subcommands `check` and `sync`.** In a configured sandbox, run `"$HARNESS" exec --run-id "$RUN_ID" --evidence "/tmp/rw-verify-evidence/$RUN_ID/cli-check.txt" -- rw-banlist check` and `"$HARNESS" exec --run-id "$RUN_ID" --evidence "/tmp/rw-verify-evidence/$RUN_ID/cli-sync.txt" -- rw-banlist sync`. Both exit `0`; `cli-sync.txt` reports queued (`HTTP 202`) status without claiming node application is confirmed.
- **Interactive menu check.** Run `"$HARNESS" pty --run-id "$RUN_ID" --step "Пункт (0–5):=1" --step "Пункт:=1" --step "Пункт:=0" --step "Пункт (0–5):=0" --evidence "/tmp/rw-verify-evidence/$RUN_ID/menu-check.txt" -- rw-banlist`. Exit code is `0` and transcript shows dry-run results under `Синхронизация`.

## Gotchas

- `sync_shared_lists.py` exits `2` for usage/config errors, `1` for feed/API/sync failures, and `0` for success. Always assert the exact exit code.
- HTTP `202` means queued, not applied on nodes. Do not treat `202` as proof of node enforcement.
- `--delete-panel-lists` is mutually exclusive with `--dry-run`, `--ipsum-level`, and `--exclusions-file`; combining them must exit `2`.
