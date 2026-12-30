---
name: verify-rw-sharedlists
description: "Verify rw-sharedlists / rw-banlist end to end: interactive terminal menu, CLI subcommands (status, check, sync, history), headless configure.sh setup, software update menu, systemd/cron scheduling, uninstall, and sync_shared_lists.py reconciliation in an isolated bubblewrap sandbox. Use when proving user-facing behavior after editing install.sh, configure.sh, rw-banlist, systemd/*, or sync_shared_lists.py."
---

# Verify `rw-sharedlists` (`rw-banlist`)

This skill drives the real `rw-sharedlists` scripts (`install.sh`, `configure.sh`, `rw-banlist`, `systemd/first-run.sh`, `systemd/sync-history.py`, and `sync_shared_lists.py`) the way an administrator does, without touching the development machine's `/etc`, `/opt`, `/usr/local`, systemd, or any live Remnawave panel.

Start with the maintained feature map in [`features/README.md`](features/README.md) before driving any journey.

## Launch

`rw-banlist` is a root CLI/TUI with systemd units rather than a long-lived server. Launching for verification creates a disposable, persistent `bwrap` (`bubblewrap`) filesystem rooted at `/tmp/rw-verify-state/<run-id>` with `--unshare-user --unshare-net --uid 0 --gid 0`, installs fake `systemctl`/`systemd-run`/`systemd-analyze`/`journalctl` shims on `PATH`, and runs the real `bash install.sh` from this checkout inside the sandbox:

```bash
export RUN_ID="verify-$(date +%s)"
export HARNESS=".agents/skills/verify-rw-sharedlists/control-rw"
"$HARNESS" launch --run-id "$RUN_ID"
```

Ready means `launch` exits `0` and prints:

```text
READY run_id=<RUN_ID>
STATE_DIR=/tmp/rw-verify-state/<RUN_ID>
EVIDENCE_DIR=/tmp/rw-verify-evidence/<RUN_ID>
```

Isolation:
- Every `--run-id` gets its own `/tmp/rw-verify-state/<run-id>` state directory and `/tmp/rw-verify-evidence/<run-id>` evidence directory, so concurrent runs never share state.
- `launch` refuses to overwrite an existing `--run-id` unless `--force` is passed.
- Network access is disabled (`--unshare-net`) for every sandbox command, preventing accidental live feed downloads or panel writes.
- Do **not** run `sudo bash install.sh` or live preflights on the development machine.

## Doctor

Run this read-only check before driving a feature (and whenever a step behaves unexpectedly):

```bash
"$HARNESS" doctor --run-id "$RUN_ID"
```

Doctor checks:
- `bwrap` and `bash` are available on `PATH`.
- `/tmp/rw-verify-state/<run-id>` exists.
- Inside the sandbox: `id -u` is `0`, `/usr/local/bin/rw-banlist` is a symlink to `/opt/rw-sharedlists/rw-banlist` and is executable, `/opt/rw-sharedlists/setup/configure.sh` is readable, `command -v systemctl` resolves to `/run/rw-verify-fixture/bin/systemctl`, Python is 3.11+, and the network namespace is isolated (`lo` only).

Require exit code `0`, four `[OK]` checks and `NET_INTERFACES=lo`. The probe prints the interfaces but does not check the value.

## Drive

All four driving primitives are subcommands of `.agents/skills/verify-rw-sharedlists/control-rw`:

1. **Non-interactive sandbox command (`exec`)** — run `configure.sh`, `rw-banlist status|check|sync|history`, or inspect installed files/permissions/call logs inside the persistent sandbox:

```bash
"$HARNESS" exec --run-id "$RUN_ID" \
  --evidence "/tmp/rw-verify-evidence/$RUN_ID/status.txt" \
  -- rw-banlist status
```

2. **Interactive PTY menu (`pty`)** — drive `rw-banlist` over a real Linux PTY (`pty.fork()`). Each `--step "PROMPT=ANSWER"` waits until the exact prompt string appears on the controlling TTY before writing the answer. Complete [initial setup](features/initial-setup.md) and drain the first run before the menu check below. Pass `--forbid-secret` to fail the run if any secret leaks into the terminal transcript:

```bash
"$HARNESS" pty --run-id "$RUN_ID" \
  --step "Пункт (0–5):=1" \
  --step "Пункт:=1" \
  --step "Пункт:=0" \
  --step "Пункт (0–5):=0" \
  --forbid-secret "verify-panel-token" \
  --evidence "/tmp/rw-verify-evidence/$RUN_ID/menu-check.txt" \
  -- rw-banlist
```

3. **Detached first-run handoff (`drain-first-run`)** — execute the `systemd/first-run.sh` job that `configure.sh` queued via `systemd-run --unit=remnawave-ip-sync-first-run.service`. Use `--env SYNC_STATUS=1` to verify that a failed first sync does **not** enable the timer or write `/etc/cron.d/remnawave-ip-sync`:

```bash
"$HARNESS" drain-first-run --run-id "$RUN_ID" \
  --evidence "/tmp/rw-verify-evidence/$RUN_ID/first-run.txt"
```

4. **Direct reconciler CLI (`sync-cli`)** — run `sync_shared_lists.py`'s real `main(argv, environ=..., opener=...)` against a production-boundary HTTP double for the hardcoded HTTPS feed URLs and Remnawave panel API (`create-all`, `update-and-unchanged`, `delete-all`, `invalid-config`). Outputs JSON with stdout, stderr, exit code, recorded HTTP requests (with auth headers redacted), and final panel state:

```bash
"$HARNESS" sync-cli --scenario create-all \
  --evidence "/tmp/rw-verify-evidence/$RUN_ID/sync-dry-run.json" \
  -- --dry-run
```

For `self_update.py` atomic publication and rollback verification, use the sibling formal verification skill `.agents/skills/verify-self-update-publish/SKILL.md`.

## Evidence

Save all proof artifacts under `/tmp/rw-verify-evidence/<run-id>/` (outside `/tmp/rw-verify-state/<run-id>/` so cleanup never deletes them).

Proof standards:
- **Real user path:** invoke `rw-banlist`, `configure.sh`, `install.sh`, and `sync_shared_lists.py` with their real CLI flags and interactive prompts; do not call internal Bash helpers or mutate `/etc/remnawave-ip-sync` directly to simulate an outcome.
- **Action and resulting state:** capture both the command/transcript and a second read-only check of the persisted state (`config.env`, `stat -c '%a' /etc/remnawave-ip-sync/token`, `/etc/cron.d/remnawave-ip-sync`, `/etc/systemd/system/remnawave-ip-sync.service`, and `/run/rw-verify-fixture/calls`).
- **Observe what dry-run actually skips:** for `--dry-run` / `--check-only`, verify from the recorded HTTP requests (`sync-cli`) that zero `POST`/`PATCH`/`DELETE` mutations were sent, and verify from the sandbox filesystem (`exec`) that `/opt/rw-sharedlists/sync_shared_lists.py` and `/etc/remnawave-ip-sync/config.env` were not modified.
- **No secret leakage:** verify staged panel tokens and Caddy keys never appear in transcripts, logs, or `/run/rw-verify-fixture/calls`.

### Stand-in vs. real target host

This harness proves the real Bash/Python code in a bubblewrap stand-in. The following behaviors rely on the stand-in and remain unverified until exercised on an authorized target host with real `systemd` 247+ and a Remnawave 3.4.0+ panel:
- Real `systemd-analyze verify` unit validation and real `systemd` `DynamicUser=yes` / `LoadCredential=` / `CacheDirectory=` runtime sandboxing.
- Real `journald` binary log ingestion and `journalctl --system` cursor pagination.
- Real HTTPS TLS connections, redirect rejection, and Remnawave 3.4.0+ API responses (`404 A245`, `201`, `200`, `202`).
- Real `cron.service` execution of `/etc/cron.d/remnawave-ip-sync`.

## Cleanup

Tear down the disposable sandbox after every run (including failed runs). Cleanup removes `/tmp/rw-verify-state/<run-id>` and never removes `/tmp/rw-verify-evidence/<run-id>`:

```bash
"$HARNESS" cleanup --run-id "$RUN_ID"
```

After cleanup, verify that proof files remain intact in `/tmp/rw-verify-evidence/$RUN_ID/`. Never kill processes by name (`pkill`/`killall`); `control-rw` reaps every child process it spawns.

## Helpers

- [`.agents/skills/verify-rw-sharedlists/control-rw`](control-rw) — executable Python 3.11+ stdlib harness. Subcommands:
  - `control-rw launch --run-id <id> [--force]`
  - `control-rw doctor --run-id <id>`
  - `control-rw exec --run-id <id> [--env K=V]... [--timeout N] [--evidence PATH] -- <cmd...>`
  - `control-rw pty --run-id <id> [--env K=V]... [--step PROMPT=ANSWER]... [--forbid-secret S]... [--timeout N] [--evidence PATH] -- <cmd...>`
  - `control-rw drain-first-run --run-id <id> [--env K=V]... [--evidence PATH]`
  - `control-rw sync-cli --scenario <create-all|update-and-unchanged|delete-all|invalid-config> [--env K=V]... [--evidence PATH] [-- <sync_shared_lists.py args...>]`
  - `control-rw cleanup --run-id <id>`
