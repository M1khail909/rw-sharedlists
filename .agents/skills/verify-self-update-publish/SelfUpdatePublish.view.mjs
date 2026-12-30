export const title = "self_update.py atomic publication and rollback";

export const colors = {
  prepare: "blue",
  commit: "orange",
  rollback: "purple",
  done: "teal",
  warn: "pink",
};

export function group(v) {
  switch (v.phase) {
    case "staging":
    case "verify_units":
      return "prepare";
    case "replacing":
    case "reloading":
    case "recording_ref":
    case "renaming_repo":
    case "cleanup_success":
      return "commit";
    case "rolling_back":
    case "rollback_reloading":
      return "rollback";
    case "succeeded":
    case "failed_clean":
    case "failed_rolled_back":
      return "done";
    default:
      return "warn";
  }
}

export function state(v) {
  switch (v.phase) {
    case "staging":
      return "Staging files and backups";
    case "verify_units":
      return "Verifying systemd units";
    case "replacing":
      if (v.disk.setup === "live") return "Live file overwrote setup file";
      return "Replacing files on disk";
    case "reloading":
      return "Reloading systemd";
    case "recording_ref":
      return "Recording installed commit";
    case "renaming_repo":
      return "Moving bootstrap repo into place";
    case "cleanup_success":
      return "Cleaning up stage dirs";
    case "rolling_back":
      return v.keep_stage ? "Rolling back (backup error)" : "Rolling back files";
    case "rollback_reloading":
      return "Reloading systemd after rollback";
    case "succeeded":
      return v.disk.setup === "live" ? "Reported success with wrong setup file" : "Updated cleanly";
    case "failed_clean":
      return "Aborted before replacement";
    case "failed_rolled_back":
      return "Rolled back cleanly";
    case "failed_reload_stale":
      return "Files restored, systemd stale";
    case "failed_rollback_incomplete":
      return "Rollback incomplete (backups kept)";
    default:
      return v.phase;
  }
}

export function step(action, from, to) {
  switch (action) {
    case "StageSucceed":
      return to.phase === "verify_units"
        ? "staged files and backups [units changed]"
        : "staged files and backups [no unit changes]";
    case "StageFail":
      return "staging or backup link fails";
    case "VerifyUnitsSucceed":
      return "systemd-analyze verify passes";
    case "VerifyUnitsFail":
      return "systemd-analyze verify fails";
    case "ReplaceStepSucceed":
      if (to.phase === "reloading") return "all files replaced [units changed]";
      if (to.phase === "recording_ref") return "all files replaced [no unit changes]";
      if (to.disk.setup === "live" && from.disk.setup !== "live") return "live and setup paths coincide";
      return "replace next file";
    case "ReplaceStepFail":
      return "os.replace fails";
    case "ReloadSucceed":
      return "daemon-reload succeeds";
    case "ReloadFail":
      return "daemon-reload fails";
    case "RecordRefSucceed":
      return to.phase === "renaming_repo"
        ? "update-ref succeeds [bootstrap]"
        : "update-ref succeeds [upgrade]";
    case "RecordRefFail":
      return "git update-ref fails";
    case "RenameRepoSucceed":
      return "repo.git moved into place";
    case "RenameRepoFail":
      return "os.rename repo.git fails";
    case "CleanupSuccess":
      return "stage dirs removed";
    case "RollbackStepSucceed":
      return "restore previous file";
    case "RollbackStepFail":
      return "file restore fails (keep backups)";
    case "RollbackLoopDone":
      if (to.phase === "failed_rollback_incomplete") return "rollback finished with errors";
      if (to.phase === "rollback_reloading") return "files restored [systemd was reloaded]";
      return "files restored [no reload needed]";
    case "RollbackReloadSucceed":
      return "rollback daemon-reload succeeds";
    case "RollbackReloadFail":
      return "rollback daemon-reload fails";
    case "Done":
      return null;
    default:
      return action;
  }
}
