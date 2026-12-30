--------------------------- MODULE SelfUpdatePublish ---------------------------
(*
 * Formal model of atomic publication and rollback in self_update.py:
 *   - _publish()        (self_update.py)
 *   - record_installed() inside _update() (self_update.py)
 *
 * Models 2 app targets (a1, a2) and an optional systemd unit target (u1)
 * across both normal tag upgrades and --bootstrap installs, with failure
 * injection at every filesystem, systemd, and Git step, including failures
 * during rollback.
 *)
EXTENDS Naturals, Sequences

AppTargets == {"a1", "a2"}
UnitTarget == "u1"
AllTargets == {"a1", "a2", "u1"}

VARIABLES
    mode,               \* "upgrade" | "bootstrap"
    has_units,          \* TRUE when unit_targets is non-empty
    init_disk,          \* [AllTargets -> {"old", "absent"}]
    disk,               \* [AllTargets -> {"old", "new", "absent"}]
    backup,             \* [AllTargets -> {"old", "none"}]
    systemd_loaded,     \* "old" | "new" | "indeterminate" | "none"
    repo_exists,        \* BOOLEAN (repo.git present on disk)
    installed_ref,      \* "old" | "new" | "none" (refs/rw-banlist/installed in repo.git)
    fresh_clone_ref,    \* "new" | "none" (refs/rw-banlist/installed in fresh_clone)
    stage_exists,       \* BOOLEAN (.update-* temp dir)
    unit_stage_exists,  \* BOOLEAN (.rw-banlist-update-* temp dir)
    prepared,           \* Sequence of targets: <<a1, a2>> or <<a1, a2, u1>>
    replace_idx,        \* Next index into prepared (1..Len(prepared)+1)
    replaced,           \* Sequence of targets replaced so far
    rb_idx,             \* Next index into replaced during reverse rollback (0..Len(replaced))
    reload_attempted,   \* BOOLEAN: set TRUE right before systemctl daemon-reload
    keep_stage,         \* BOOLEAN: set TRUE if any rollback restore/unlink fails
    phase               \* Control state of _publish + record_installed

vars == <<
    mode, has_units, init_disk, disk, backup, systemd_loaded,
    repo_exists, installed_ref, fresh_clone_ref,
    stage_exists, unit_stage_exists,
    prepared, replace_idx, replaced, rb_idx,
    reload_attempted, keep_stage, phase
>>

TerminalPhases == {
    "succeeded",
    "failed_clean",
    "failed_rolled_back",
    "failed_reload_stale",
    "failed_rollback_incomplete"
}

Init ==
    /\ mode \in {"upgrade", "bootstrap"}
    /\ has_units \in {TRUE, FALSE}
    /\ IF mode = "upgrade"
       THEN /\ repo_exists = TRUE
            /\ installed_ref = "old"
            /\ fresh_clone_ref = "none"
            \* a1 always exists on an upgrade; a2 may exist or be newly added in the tag.
            /\ init_disk \in {
                   [t \in AllTargets |->
                       IF t = "a1" THEN "old"
                       ELSE IF t = "a2" THEN a2init
                       ELSE IF has_units THEN "old" ELSE "absent"]
                   : a2init \in {"old", "absent"}
               }
       ELSE \* bootstrap: fresh_clone is not None, repo.git absent, units not installed yet
            /\ has_units = FALSE
            /\ repo_exists = FALSE
            /\ installed_ref = "none"
            /\ fresh_clone_ref = "none"
            /\ init_disk = [t \in AllTargets |-> "absent"]
    /\ disk = init_disk
    /\ backup = [t \in AllTargets |-> "none"]
    /\ systemd_loaded = IF has_units THEN "old" ELSE "none"
    /\ stage_exists = TRUE
    /\ unit_stage_exists = FALSE
    /\ prepared = IF has_units THEN <<"a1", "a2", "u1">> ELSE <<"a1", "a2">>
    /\ replace_idx = 1
    /\ replaced = <<>>
    /\ rb_idx = 0
    /\ reload_attempted = FALSE
    /\ keep_stage = FALSE
    /\ phase = "staging"

(* ------------------------------------------------------------------------- *)
(* Phase 1: Stage new files and hard-link backups (lines 235-253)            *)
(* ------------------------------------------------------------------------- *)
StageSucceed ==
    /\ phase = "staging"
    /\ unit_stage_exists' = has_units
    /\ backup' = [t \in AllTargets |->
                     IF disk[t] = "old" THEN "old" ELSE "none"]
    /\ phase' = IF has_units THEN "verify_units" ELSE "replacing"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   stage_exists, prepared, replace_idx, replaced, rb_idx,
                   reload_attempted, keep_stage>>

StageFail ==
    /\ phase = "staging"
    /\ stage_exists' = FALSE
    /\ unit_stage_exists' = FALSE
    /\ phase' = "failed_clean"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   prepared, replace_idx, replaced, rb_idx,
                   reload_attempted, keep_stage>>

(* ------------------------------------------------------------------------- *)
(* Phase 2: systemd-analyze verify on staged units (lines 254-256)           *)
(* ------------------------------------------------------------------------- *)
VerifyUnitsSucceed ==
    /\ phase = "verify_units"
    /\ phase' = "replacing"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   stage_exists, unit_stage_exists,
                   prepared, replace_idx, replaced, rb_idx,
                   reload_attempted, keep_stage>>

VerifyUnitsFail ==
    /\ phase = "verify_units"
    /\ stage_exists' = FALSE
    /\ unit_stage_exists' = FALSE
    /\ phase' = "failed_clean"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   prepared, replace_idx, replaced, rb_idx,
                   reload_attempted, keep_stage>>

(* ------------------------------------------------------------------------- *)
(* Phase 3: Atomic os.replace for each prepared target (lines 259-261)       *)
(* ------------------------------------------------------------------------- *)
ReplaceStepSucceed ==
    /\ phase = "replacing"
    /\ replace_idx <= Len(prepared)
    /\ LET target == prepared[replace_idx]
       IN  /\ disk' = [disk EXCEPT ![target] = "new"]
           /\ replaced' = Append(replaced, target)
           /\ replace_idx' = replace_idx + 1
           /\ phase' = IF replace_idx = Len(prepared)
                       THEN (IF has_units THEN "reloading" ELSE "recording_ref")
                       ELSE "replacing"
    /\ UNCHANGED <<mode, has_units, init_disk, backup, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   stage_exists, unit_stage_exists,
                   prepared, rb_idx, reload_attempted, keep_stage>>

ReplaceStepFail ==
    /\ phase = "replacing"
    /\ replace_idx <= Len(prepared)
    /\ rb_idx' = Len(replaced)
    /\ phase' = "rolling_back"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   stage_exists, unit_stage_exists,
                   prepared, replace_idx, replaced, reload_attempted, keep_stage>>

(* ------------------------------------------------------------------------- *)
(* Phase 4: systemctl daemon-reload (lines 262-265)                          *)
(* ------------------------------------------------------------------------- *)
ReloadSucceed ==
    /\ phase = "reloading"
    /\ reload_attempted' = TRUE
    /\ systemd_loaded' = "new"
    /\ phase' = "recording_ref"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup,
                   repo_exists, installed_ref, fresh_clone_ref,
                   stage_exists, unit_stage_exists,
                   prepared, replace_idx, replaced, rb_idx, keep_stage>>

ReloadFail ==
    /\ phase = "reloading"
    /\ reload_attempted' = TRUE
    /\ systemd_loaded' \in {"old", "indeterminate"}
    /\ rb_idx' = Len(replaced)
    /\ phase' = "rolling_back"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup,
                   repo_exists, installed_ref, fresh_clone_ref,
                   stage_exists, unit_stage_exists,
                   prepared, replace_idx, replaced, keep_stage>>

(* ------------------------------------------------------------------------- *)
(* Phase 5: record_installed() -> git update-ref + bootstrap os.rename       *)
(*          (self_update.py lines 337-340)                                   *)
(* ------------------------------------------------------------------------- *)
RecordRefSucceed ==
    /\ phase = "recording_ref"
    /\ IF mode = "upgrade"
       THEN /\ installed_ref' = "new"
            /\ fresh_clone_ref' = fresh_clone_ref
            /\ phase' = "cleanup_success"
       ELSE /\ installed_ref' = installed_ref
            /\ fresh_clone_ref' = "new"
            /\ phase' = "renaming_repo"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup, systemd_loaded,
                   repo_exists, stage_exists, unit_stage_exists,
                   prepared, replace_idx, replaced, rb_idx,
                   reload_attempted, keep_stage>>

RecordRefFail ==
    /\ phase = "recording_ref"
    /\ rb_idx' = Len(replaced)
    /\ phase' = "rolling_back"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   stage_exists, unit_stage_exists,
                   prepared, replace_idx, replaced, reload_attempted, keep_stage>>

RenameRepoSucceed ==
    /\ phase = "renaming_repo"
    /\ repo_exists' = TRUE
    /\ installed_ref' = fresh_clone_ref
    /\ phase' = "cleanup_success"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup, systemd_loaded,
                   fresh_clone_ref, stage_exists, unit_stage_exists,
                   prepared, replace_idx, replaced, rb_idx,
                   reload_attempted, keep_stage>>

RenameRepoFail ==
    /\ phase = "renaming_repo"
    /\ rb_idx' = Len(replaced)
    /\ phase' = "rolling_back"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   stage_exists, unit_stage_exists,
                   prepared, replace_idx, replaced, reload_attempted, keep_stage>>

CleanupSuccess ==
    /\ phase = "cleanup_success"
    /\ stage_exists' = FALSE
    /\ unit_stage_exists' = FALSE
    /\ phase' = "succeeded"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   prepared, replace_idx, replaced, rb_idx,
                   reload_attempted, keep_stage>>

(* ------------------------------------------------------------------------- *)
(* Phase 6: Rollback loop in reverse order (lines 270-291)                   *)
(* ------------------------------------------------------------------------- *)
RollbackStepSucceed ==
    /\ phase = "rolling_back"
    /\ rb_idx > 0
    /\ LET target == replaced[rb_idx]
       IN  disk' = [disk EXCEPT ![target] =
                       IF backup[target] = "none" THEN "absent" ELSE backup[target]]
    /\ rb_idx' = rb_idx - 1
    /\ UNCHANGED <<mode, has_units, init_disk, backup, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   stage_exists, unit_stage_exists,
                   prepared, replace_idx, replaced,
                   reload_attempted, keep_stage, phase>>

RollbackStepFail ==
    /\ phase = "rolling_back"
    /\ rb_idx > 0
    /\ keep_stage' = TRUE
    /\ rb_idx' = rb_idx - 1
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   stage_exists, unit_stage_exists,
                   prepared, replace_idx, replaced,
                   reload_attempted, phase>>

RollbackLoopDone ==
    /\ phase = "rolling_back"
    /\ rb_idx = 0
    /\ IF keep_stage
       THEN /\ phase' = "failed_rollback_incomplete"
            /\ UNCHANGED <<stage_exists, unit_stage_exists>>
       ELSE IF reload_attempted
            THEN /\ phase' = "rollback_reloading"
                 /\ UNCHANGED <<stage_exists, unit_stage_exists>>
            ELSE /\ stage_exists' = FALSE
                 /\ unit_stage_exists' = FALSE
                 /\ phase' = "failed_rolled_back"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   prepared, replace_idx, replaced, rb_idx,
                   reload_attempted, keep_stage>>

RollbackReloadSucceed ==
    /\ phase = "rollback_reloading"
    /\ systemd_loaded' = "old"
    /\ stage_exists' = FALSE
    /\ unit_stage_exists' = FALSE
    /\ phase' = "failed_rolled_back"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup,
                   repo_exists, installed_ref, fresh_clone_ref,
                   prepared, replace_idx, replaced, rb_idx,
                   reload_attempted, keep_stage>>

RollbackReloadFail ==
    /\ phase = "rollback_reloading"
    /\ stage_exists' = FALSE
    /\ unit_stage_exists' = FALSE
    /\ phase' = "failed_reload_stale"
    /\ UNCHANGED <<mode, has_units, init_disk, disk, backup, systemd_loaded,
                   repo_exists, installed_ref, fresh_clone_ref,
                   prepared, replace_idx, replaced, rb_idx,
                   reload_attempted, keep_stage>>

Done ==
    /\ phase \in TerminalPhases
    /\ UNCHANGED vars

Next ==
    \/ StageSucceed
    \/ StageFail
    \/ VerifyUnitsSucceed
    \/ VerifyUnitsFail
    \/ ReplaceStepSucceed
    \/ ReplaceStepFail
    \/ ReloadSucceed
    \/ ReloadFail
    \/ RecordRefSucceed
    \/ RecordRefFail
    \/ RenameRepoSucceed
    \/ RenameRepoFail
    \/ CleanupSuccess
    \/ RollbackStepSucceed
    \/ RollbackStepFail
    \/ RollbackLoopDone
    \/ RollbackReloadSucceed
    \/ RollbackReloadFail
    \/ Done

Spec == Init /\ [][Next]_vars

(* ------------------------------------------------------------------------- *)
(* Safety Invariants                                                         *)
(* ------------------------------------------------------------------------- *)

\* 1. Success commits every target, systemd (if units changed), repo/ref, and cleans up.
SuccessAllCommitted ==
    phase = "succeeded" =>
        /\ \A t \in AppTargets : disk[t] = "new"
        /\ (has_units => disk[UnitTarget] = "new" /\ systemd_loaded = "new")
        /\ repo_exists = TRUE
        /\ installed_ref = "new"
        /\ ~stage_exists
        /\ ~unit_stage_exists

\* 2. Clean failure or full rollback restores disk, systemd, repo/ref, and cleans up.
CleanFailureRestoresAll ==
    phase \in {"failed_clean", "failed_rolled_back"} =>
        /\ disk = init_disk
        /\ systemd_loaded = (IF has_units THEN "old" ELSE "none")
        /\ repo_exists = (mode = "upgrade")
        /\ installed_ref = (IF mode = "upgrade" THEN "old" ELSE "none")
        /\ ~stage_exists
        /\ ~unit_stage_exists

\* 3. Incomplete rollback keeps backup dirs on disk and never advances installed_ref.
IncompleteRollbackPreservesBackups ==
    phase = "failed_rollback_incomplete" =>
        /\ stage_exists
        /\ (has_units => unit_stage_exists)
        /\ installed_ref # "new"

\* 4. Stale-reload failure only happens when every file on disk was restored and ref is old.
StaleReloadHasRestoredDisk ==
    phase = "failed_reload_stale" =>
        /\ disk = init_disk
        /\ has_units
        /\ installed_ref # "new"
        /\ ~stage_exists
        /\ ~unit_stage_exists

\* 5. installed_ref is never "new" unless all targets are "new" and systemd reloaded.
RefNeverAheadOfDiskOrSystemd ==
    installed_ref = "new" =>
        /\ \A t \in AppTargets : disk[t] = "new"
        /\ (has_units => disk[UnitTarget] = "new" /\ systemd_loaded = "new")

\* 6. During replacement, unit files are never replaced before all app payloads.
UnitsNotReplacedBeforePayloads ==
    phase = "replacing" /\ disk[UnitTarget] = "new" =>
        \A t \in AppTargets : disk[t] = "new"

\* 7. No target file is modified before staging and unit verification succeed.
NoMutationBeforeVerify ==
    phase \in {"staging", "verify_units"} => disk = init_disk

=============================================================================
