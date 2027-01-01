---
name: verify-self-update-publish
description: "Formally verify atomic file publication, systemd reload, Git ref recording, and rollback in self_update.py using a TLA+ model. Use whenever editing _publish, _update, _targets, _unit_targets, or record_installed in self_update.py."
---

# Verify `self_update.py` atomic publication and rollback

This skill checks the multi-step publication and rollback protocol in `self_update.py` at modeled failure points (filesystem, `systemd-analyze verify`, `systemctl daemon-reload`, `git update-ref`, bootstrap `os.rename`, and failures during rollback itself).

## Coverage record

- **Covered code**: `self_update.py` and the target layout in `payload.json`
- **Covered functions**:
  - `_publish` (`self_update.py`, staging, backup hard-links, `systemd-analyze verify`, `os.replace` loop, `systemctl daemon-reload`, `record_installed` call, reverse rollback loop, rollback `daemon-reload`, and `finally` stage cleanup)
  - `record_installed` inside `_update` (`self_update.py`, `git update-ref refs/rw-banlist/installed` and bootstrap `os.rename(fresh_clone, repo)`)
  - `_parse_manifest` rejects overlapping destinations. The uniqueness check on `Dest` in `Init` models this condition at publication.
  - Target ordering produced by `_targets` and `_unit_targets` (`[*targets, *unit_targets]`, existing units only)
- **Sync commit**: `273fda14ad14b412b2586705b7216c10425b62cc`

### Does your change touch verified code?

Run:

```bash
git diff --stat 273fda14ad14b412b2586705b7216c10425b62cc -- self_update.py payload.json
```

If the manifest changed or `self_update.py` changed in `_parse_manifest`, `_publish`, `_update` (`record_installed`), `_targets`, or `_unit_targets`, compare your change line-by-line against `.agents/skills/verify-self-update-publish/SelfUpdatePublish.tla` before running the check. Because this is a TLA+ design model (not a Python source verifier), a change to `self_update.py` is only checked once the model reflects the new control flow.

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

Run from the repository root with Java 11+, Python 3.11+, Git, and the pstack `statechart` skill. Set `STATECHART` to that skill's `scripts/statechart` executable.

```bash
dir=.agents/skills/verify-self-update-publish
bash "$dir/check.sh"
```

The script caches TLC v1.7.4 and checks its SHA-256 on download. It returns nonzero on the first violation. Run the following commands even after a violation. Statechart checks the remaining rules and writes the shortest failing paths to `report.md`.

```bash
export TLA2TOOLS="${TLA2TOOLS:-${XDG_CACHE_HOME:-$HOME/.cache}/tla2tools/tla2tools-1.7.4.jar}"
export JAVA="${JAVA:-$(command -v java)}"
spec="$dir/SelfUpdatePublish"
"$STATECHART" "$spec.tla" --config "$spec.cfg" --view "$spec.view.mjs" --out "$(mktemp -d)"
python3 -m unittest tests/test_self_update.py -v
```

### Verify that publication receives distinct destinations

Run the regression tests against the Python parser before relying on the model’s initial condition.

```bash
python3 -m unittest -v \
  tests.test_self_update.GitSelfUpdateTests.test_manifest_rejects_overlapping_destinations \
  tests.test_self_update.GitSelfUpdateTests.test_manifest_files_prints_only_validated_paths_in_order
```

The updater must exit 1 and preserve the installed files and Git ref when a live path such as `setup/configure.sh` would overwrite a setup file. The CLI must reject a file that another entry needs as a directory. To replay the old failure in a temporary copy of the model, remove the uniqueness check on `Dest` in `Init`. TLC then violates `RefNeverAheadOfDiskOrSystemd`.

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

- **Bounds**: One setup file, one optional live file, the launcher, and up to one changed existing unit on upgrade. Bootstrap has no changed units. Each app destination can exist or be absent. Live deployment is off when both core files are absent. When both exist, the live destination must differ from every other target. The model retains the overlapping candidate so the uniqueness check can be tested.
- **Abstraction**: The model starts after target selection. It groups staging and backup work before the first replacement. Each replacement and reverse rollback acts on one destination. The chart hides terminal self-loops and shows only failing paths above 500 states.
- **Assumptions**:
  - Single-writer mutual exclusion is enforced by `flock` on `/run/remnawave-ip-sync.install.lock`.
  - `SIGTERM`, `SIGINT`, and `SIGHUP` are blocked during `_publish` via `signal.pthread_sigmask`.
  - Each `os.replace` and `os.rename` is atomic on its filesystem (`unit_stage` is created in the unit directory; `stage` is created in `app`).
- **Not covered**:
  - Uncatchable `SIGKILL`, power loss, or kernel crash mid-`_publish` (which bypasses Python's `except` and `finally` blocks).
  - Tag selection (`_choose`), Git payload extraction (`_payload`), and `flock` acquisition itself.
  - Manifest parsing errors, partial core installs, parent directory creation in `_ensure_subdirs`, file and directory prefix collisions, and arbitrary target counts.
  - Cleanup failures, ambiguous Git command outcomes, and failures in progress reporting.
