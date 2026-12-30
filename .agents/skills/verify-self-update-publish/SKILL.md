---
name: verify-self-update-publish
description: "Formally verify atomic file publication, systemd reload, Git ref recording, and rollback in self_update.py using a TLA+ model. Use whenever editing _publish, _update, _targets, _unit_targets, or record_installed in self_update.py."
---

# Verify `self_update.py` atomic publication and rollback

This skill checks the multi-step publication and rollback protocol in `self_update.py` across every possible failure point (filesystem, `systemd-analyze verify`, `systemctl daemon-reload`, `git update-ref`, bootstrap `os.rename`, and failures during rollback itself).

## Coverage record

- **Covered file**: `self_update.py`
- **Covered functions**:
  - `_publish` (`self_update.py`, staging, backup hard-links, `systemd-analyze verify`, `os.replace` loop, `systemctl daemon-reload`, `record_installed` call, reverse rollback loop, rollback `daemon-reload`, and `finally` stage cleanup)
  - `record_installed` inside `_update` (`self_update.py`, `git update-ref refs/rw-banlist/installed` and bootstrap `os.rename(fresh_clone, repo)`)
  - Target ordering produced by `_targets` and `_unit_targets` (`[*targets, *unit_targets]`, existing units only)
- **Sync commit**: `cd0706a7a83e70a666b8bba407aaa33773c4ba57`

### Does your change touch verified code?

Run:

```bash
git diff --stat cd0706a7a83e70a666b8bba407aaa33773c4ba57 -- self_update.py
```

If `self_update.py` changed in `_publish`, `_update` (`record_installed`), `_targets`, or `_unit_targets`, compare your change line-by-line against `.agents/skills/verify-self-update-publish/SelfUpdatePublish.tla` before running the check. Because this is a TLA+ design model (not a Python source verifier), a change to `self_update.py` is only checked once the model reflects the new control flow.

## Properties verified

Each invariant in `SelfUpdatePublish.tla` guards one user-facing promise:

1. **`SuccessAllCommitted`**: When `_publish` succeeds, every app file and changed systemd unit on disk holds the new version, systemd has reloaded the new units, `repo.git` exists with `refs/rw-banlist/installed` at the new commit, and temporary stage directories are removed. *Harm if broken*: an update reports success while leaving old code, stale systemd units, missing `repo.git`, or leftover staging directories.
2. **`CleanFailureRestoresAll`**: When `_publish` fails before committing or reports files restored, every file on disk, systemd's loaded units, `repo.git` existence, and `refs/rw-banlist/installed` match the exact pre-update state, and stage directories are removed. *Harm if broken*: a failed unattended update leaves mixed old/new files or stale systemd units on a production host while claiming rollback succeeded.
3. **`IncompleteRollbackPreservesBackups`**: When restoring or unlinking a file fails during rollback, temporary backup directories (`stage` and `unit_stage`) are kept on disk and `refs/rw-banlist/installed` never advances. *Harm if broken*: the operator loses the only backup copies needed to recover from a partial rollback, or the updater thinks the new version is installed.
4. **`StaleReloadHasRestoredDisk`**: `_publish` only reports that files were restored while systemd failed to reload when every file on disk actually matches the pre-update state and `refs/rw-banlist/installed` was not advanced. *Harm if broken*: the error message misleads the operator into running `daemon-reload` over a half-rolled-back disk.
5. **`RefNeverAheadOfDiskOrSystemd`**: At every intermediate and terminal state, `refs/rw-banlist/installed` never points to the new commit before all target files are replaced on disk and (when units changed) systemd has reloaded them. *Harm if broken*: a crash or failure after updating the ref causes future updates to skip the broken version.
6. **`UnitsNotReplacedBeforePayloads`**: During replacement, a systemd unit file is never replaced on disk before all app and setup payload files are replaced. *Harm if broken*: a new unit can reference a script or flag that is not yet on disk.
7. **`NoMutationBeforeVerify`**: No target file on disk is modified before staging, backup hard-linking, and `systemd-analyze verify` succeed. *Harm if broken*: an invalid unit file in a tag corrupts live files before verification rejects it.

## How to run the check

1. **Read every result with `/statechart`**: invoke the pstack `/statechart` skill on:
   - Spec: `.agents/skills/verify-self-update-publish/SelfUpdatePublish.tla`
   - Config: `.agents/skills/verify-self-update-publish/SelfUpdatePublish.cfg`
   - View: `.agents/skills/verify-self-update-publish/SelfUpdatePublish.view.mjs`

   When an invariant breaks, `/statechart` reports the shortest failing path in plain words. When all invariants pass, `/statechart` draws the statechart of the publication and rollback lifecycle.

2. **Direct CLI check (CI / headless)**:

```bash
bash .agents/skills/verify-self-update-publish/check.sh
```

`check.sh` runs TLC from pinned `tla2tools.jar` `v1.7.4` (verified by SHA-256) in a temporary directory and exits `0` on pass or non-zero on any invariant violation or deadlock. It completes in ~1 second (~291 distinct states).

Also run the Python unit tests for `self_update.py` after any code change:

```bash
python3 -m unittest tests/test_self_update.py -v
```

## Telling a real bug from a modeling error

When TLC reports an invariant violation:

1. Read the counterexample trace (via `/statechart`) as a sequence of steps in `self_update.py`.
2. Open `self_update.py` at `_publish` and `record_installed` and trace that exact step sequence in Python.
   - **Real bug**: `self_update.py` can actually execute that sequence and reach the bad state. Do **not** weaken the invariant or hide the path in the model; fix `self_update.py` (or report the finding if the user did not ask for edits) and add a regression test in `tests/test_self_update.py`.
   - **Modeling error**: `self_update.py` cannot actually execute one of the steps in the trace (for example, a guard in Python prevents it, or an action in `SelfUpdatePublish.tla` omits an assignment present in Python). Fix the TLA+ action so it matches `self_update.py` one-to-one, then re-run.

## Updating the verification for intended changes

When you intentionally change the publication or rollback flow in `self_update.py`:

1. Update `SelfUpdatePublish.tla` (and `SelfUpdatePublish.view.mjs` if phases or transitions changed) so every indivisible step in `_publish` / `record_installed` maps one-to-one to a TLA+ action.
2. Re-run via `/statechart` and `bash .agents/skills/verify-self-update-publish/check.sh`.
3. Confirm that any new or modified invariant can fail on a broken variant before trusting a pass.
4. Only after confirming that `SelfUpdatePublish.tla` accurately describes `self_update.py` at the new commit, update the **Sync commit** SHA in this file to the new commit.

## Scope, bounds, and assumptions

- **Bounds**: 2 app targets (`a1` existing; `a2` either existing or newly added in the tag) plus 1 optional existing systemd unit target (`u1`), across both `upgrade` and `bootstrap` modes.
- **Assumptions**:
  - Single-writer mutual exclusion is enforced by `flock` on `/run/remnawave-ip-sync.install.lock`.
  - `SIGTERM`, `SIGINT`, and `SIGHUP` are blocked during `_publish` via `signal.pthread_sigmask`.
  - Each `os.replace` and `os.rename` is atomic on its filesystem (`unit_stage` is created in the unit directory; `stage` is created in `app`).
- **Not covered**:
  - Uncatchable `SIGKILL`, power loss, or kernel crash mid-`_publish` (which bypasses Python's `except` and `finally` blocks).
  - Tag selection (`_choose`), Git payload extraction (`_payload`), and `flock` acquisition itself.
  - `shutil.rmtree` failure in `finally` after a successful commit.
