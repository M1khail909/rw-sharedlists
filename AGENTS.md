# Repository Guidelines

## Project Overview

This utility reconciles three Remnawave node-plugin shared `ipList`s: `rwp-ipsum` from IPsum, `rwp-gist-blacklist` from a Gist, and `rwp-spamhaus-drop` from the official IPv4 and IPv6 DROP feeds. It targets Remnawave 3.4.0+ and does not change plugin profiles, node bindings, or other lists.

## Architecture & Data Flow

- `main()` loads settings, fetches and validates all feeds, then reads and validates all managed panel lists before writing anything. `_make_plan()` selects `create`, `update`, or `unchanged`. `--dry-run` prints those plans and sends no mutations, but still contacts the feeds and panel.
- The panel is the source of truth for managed lists. The systemd units share a 24-hour source cache for Spamhaus files. Treat only `404` with `A245` as a missing list. Updates replace `items` in full, removing stale entries. A write failure stops before sync; already accepted writes are not rolled back. After all writes succeed, attempt sync for all managed lists, even if their contents are unchanged or one sync request fails. HTTP `202` means queued, not applied.
- `install.sh` only installs the `rw-banlist` launcher and its setup files. Initial setup and later configuration run from the menu via `configure.sh`, which stages credentials and runs a systemd dry-run before publishing. The detached first-run job activates the selected schedule (systemd timer or cron) only after the oneshot succeeds. Successful handoff is not first-sync success.
- The one-line GitHub installer keeps a bare clone and records the installed commit in `refs/rw-banlist/installed`. Auto-updates use stable `vX.Y.Z` Git tags, not GitHub Releases. Local checkout installs do not enable Git tracking.

## Key Directories

- `systemd/` pairs the oneshot service with its daily timer by unit name. `tests/` covers Python request flows and installer orchestration separately.
- `.omp/plans/` contains design rationale. Its manual deployment steps predate `install.sh`; prefer the installer and its tests for current behavior.

## Development Commands

Run from the project root:

```bash
python3 -m unittest discover -s tests -v
python3 -m unittest discover -s tests -k test_dry_run -v
bash -n install.sh && bash -n configure.sh && bash -n rw-banlist
python3 sync_shared_lists.py --help
bash install.sh --help
```

There is no build step or configured linter. On an authorized target host, run `sudo bash install.sh`, then `rw-banlist` → **Первоначальная настройка**. Enter the panel and node addresses as exclusions before the first sync, and opt in to the Caddy Auth Portal key if required. Once configured, use menu item 5 for a dry-run or item 6 for a manual sync via the same systemd service. To retry a failed first sync and activate the saved schedule, use **Расписание обновлений** → **Применить сохранённое расписание / повторить первый запуск**.

## Code Conventions & Common Patterns

- Match four-space Python indentation, typed `snake_case` functions, `_`-prefixed helpers, and frozen dataclasses for settings, list state, and plans. Keep I/O synchronous and preserve `main(argv=None, *, environ=None, opener=None)` for dependency injection in tests.
- Keep validation strict: canonicalize IPv4/IPv6 addresses and CIDRs without expanding ranges, deduplicate and sort desired entries, and reject malformed or empty feeds. Compare panel items without regard to order, but retain duplicates in the comparison so they are corrected.
- Centralize HTTP in `_request()`. Keep redirects disabled and credentials confined to panel requests. Log stage, status, and counts without dumping headers, bodies, or secrets. Preserve exit codes: `0` success, `1` feed/API/sync failure, `2` usage/config error.

## Important Files

- `sync_shared_lists.py`: CLI, settings, HTTP, and reconciliation. `REMNAWAVE_URL` is the HTTPS panel base URL without a trailing `/api`; `--ipsum-level` overrides `IPSUM_LEVEL` (1–8, default 3).
- `install.sh` installs `/usr/local/bin/rw-banlist` and the setup payload under `/opt/rw-sharedlists`. `configure.sh` deploys the active Python script separately from this payload and publishes the units to `/etc/systemd/system`. Keep these paths in sync with `systemd/remnawave-ip-sync.service` and `tests/test_install.py`.
- `systemd/remnawave-ip-sync.service` runs as `DynamicUser` and reads non-secret settings from `/etc/remnawave-ip-sync/config.env`. It uses `LoadCredential` for the panel token; `configure.sh` writes `10-caddy-auth.conf` for the optional Caddy key. Direct CLI runs can use `REMNAWAVE_TOKEN` and `REMNAWAVE_CADDY_API_KEY`; the installed unit unsets them.
- `systemd/remnawave-ip-sync.timer` runs daily, catches up after downtime, and adds up to 15 minutes of jitter.

## Runtime/Tooling Preferences

Use Python 3.11+ and the standard library; no package manager or dependency install is needed. Deployment requires Bash, root, `/usr/bin/python3` 3.11+, and running systemd 247+. The GitHub installer also requires Git and curl. Keep live preflights and installation off the development machine.

## Testing & QA

- `tests/test_sync_shared_lists.py` injects `FakeOpener` and records requests. For behavior changes, assert request order, which mutations are skipped on error, and the exit code rather than only the output text.
- `tests/test_install.py` runs the real Bash scripts and menu in bubblewrap with fake systemd commands. It skips if Bash, `bwrap`, or user/network namespaces are unavailable. Check for skips when changing installation or configuration logic.
- No coverage threshold or CI workflow is configured. The local suite does not validate a live panel or boot the real units. Check installed units with `systemd-analyze verify` on the target and inspect the first-run and oneshot journals after deployment.
