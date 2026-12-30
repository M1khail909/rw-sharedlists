# Repository guidelines

## Project overview

This utility reconciles three Remnawave node-plugin shared `ipList`s by default: `rwp-ipsum` from IPsum, `rwp-gist-blacklist` from a Gist, and `rwp-spamhaus-drop` from the official IPv4 and IPv6 DROP feeds. An optional fourth list, `rwp-blocklist-de-ssh`, uses blocklist.de SSH addresses absent from IPsum. The utility targets Remnawave 3.4.0+ and does not change plugin profiles, node bindings, or other lists.

## Architecture and data flow

- For sync, `main()` loads settings, fetches and validates enabled feeds, then reads and validates all managed panel lists before writing anything. `_make_plan()` selects `create`, `update`, or `unchanged`. `--dry-run` prints those plans and sends no mutations, but still contacts the feeds and panel.
- The panel is the source of truth for managed lists. The sync and dry-run units share a 24-hour source cache for Spamhaus files. Treat only `404` with `A245` as a missing list. Updates replace `items` in full and remove stale entries. A write failure stops before sync and does not roll back already accepted writes. After all writes succeed, sync every managed list even when its contents are unchanged. A single sync failure does not skip the remaining lists. HTTP `202` means queued, not applied.
- `install.sh` only installs the `rw-banlist` launcher and its setup files. Initial setup and later configuration run from the menu via `configure.sh`, which stages credentials and runs a systemd dry-run before publishing. The detached `systemd/first-run.sh` job activates the selected systemd timer or cron schedule only after the oneshot succeeds. Successful handoff is not first-sync success.
- The one-line GitHub installer keeps a bare clone and records the installed commit in `refs/rw-banlist/installed`. Auto-updates use stable `vX.Y.Z` Git tags, not GitHub Releases. Local checkout installs do not enable Git tracking.

## Key directories

- `systemd/` contains the sync and software update units, first-run script, and history helper.
- `tests/` covers reconciliation, installation, and self-updates. Bash fixtures live in `tests/fixtures/`.

## Development commands

Run from the project root:

```bash
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s tests -k test_dry_run -v
for script in install.sh configure.sh rw-banlist systemd/first-run.sh tests/fixtures/*.sh; do bash -n "$script" || break; done
python3 self_update.py --help
python3 sync_shared_lists.py --help
bash install.sh --help
```

There is no build step or configured linter. On an authorized target host, run `sudo bash install.sh`, then run `rw-banlist` and choose **Первоначальная настройка**. Enter the panel and node addresses as exclusions before the first sync, and opt in to the Caddy Auth Portal key if required. Under **Синхронизация**, choose **Проверить без записи** for a dry-run, **Обновить списки в панели** for manual sync, or **Журнал синхронизации** for history. To retry a failed first sync, open **Настройки**, then **Расписание**, and choose **Повторить запуск с сохранённым расписанием**.

## Code conventions and common patterns

- Match four-space Python indentation, typed `snake_case` functions, `_`-prefixed helpers, and frozen dataclasses for settings, list state, and plans. Keep I/O synchronous and preserve `main(argv=None, *, environ=None, opener=None)` for dependency injection in tests.
- Canonicalize IPv4 and IPv6 addresses and CIDRs without expanding ranges, deduplicate and sort desired entries, and reject malformed or empty feeds. Compare panel items without regard to order, and retain duplicates in the comparison so updates remove them.
- Centralize HTTP in `_request()`. Keep redirects disabled and credentials confined to panel requests. Log stage, status, and counts without dumping headers, bodies, or secrets. Preserve exit codes: `0` success, `1` feed/API/sync failure, `2` usage/config error.

## Important files

- `sync_shared_lists.py` handles the CLI, settings, HTTP requests, and reconciliation. `REMNAWAVE_URL` is the HTTPS panel base URL without a trailing `/api`. `--ipsum-level` overrides `IPSUM_LEVEL` with values 1 through 8, default 3.
- `--blocklist-de-ssh on|off` overrides `BLOCKLIST_DE_SSH`, which defaults to `off`, for both sync and `--delete-panel-lists`. Deletion skips feed downloads. Disabling SSH leaves the existing panel list untouched. Configure it under **Настройки**, then **blocklist.de SSH**.
- `self_update.py` selects stable tags, stages the payload and units, and rolls back failed publication. Tagged installs stay within the same major version. The separate `systemd/remnawave-ip-sync-update.service` runs the updater. Its persistent `systemd/remnawave-ip-sync-update.timer` schedules checks at 06:00 with up to an hour of jitter.
- `systemd/sync-history.py` summarizes the last ten completed sync jobs from the systemd journal without a separate history file.
- `install.sh` installs `/usr/local/bin/rw-banlist` and the setup payload under `/opt/rw-sharedlists`. `configure.sh` deploys the active Python script separately from this payload and publishes the units to `/etc/systemd/system`. Keep these paths in sync with `systemd/remnawave-ip-sync.service` and `tests/test_install.py`.
- `systemd/remnawave-ip-sync.service` runs as `DynamicUser` and reads non-secret settings from `/etc/remnawave-ip-sync/config.env`. It uses `LoadCredential` for the panel token and exclusions. `configure.sh` writes `10-caddy-auth.conf` for the optional Caddy key. Direct CLI runs can use `REMNAWAVE_TOKEN` and `REMNAWAVE_CADDY_API_KEY`, which the installed unit unsets.
- `systemd/remnawave-ip-sync.timer` runs daily, catches up after downtime, and adds up to 15 minutes of jitter.

## Runtime and tooling preferences

Use Python 3.11+ and the standard library without a package manager or external dependencies. Deployment requires Bash, root, `/usr/bin/python3` 3.11+, and running systemd 247+. The GitHub installer also requires Git and curl. Keep live preflights and installation off the development machine.

## Testing and QA

- `tests/test_sync_shared_lists.py` injects `FakeOpener` and records requests. For behavior changes, assert request order, which mutations are skipped on error, and the exit code rather than only the output text.
- `tests/test_install.py` runs the real Bash scripts and menu in bubblewrap with fake systemd commands. It skips if Bash, `bwrap`, or user/network namespaces are unavailable. Check for skips when changing installation or configuration logic.
- `tests/test_self_update.py` covers tag selection, payload validation, unit overrides, and rollback on publication or daemon-reload failure.
- `.github/workflows/ci.yml` checks Bash syntax and runs the full suite on pull requests and pushes to `main`. Empty suites and skipped tests fail CI.
- `.github/workflows/release.yml` runs CI on manual dispatch and pushes an annotated stable tag only from an unchanged `main` head with no stable tag. It increments the latest merged stable patch version or starts at `v1.0.0`.
- The local suite does not validate a live panel or boot the real units. Check installed units with `systemd-analyze verify` on the target and inspect the first-run and oneshot journals after deployment.
