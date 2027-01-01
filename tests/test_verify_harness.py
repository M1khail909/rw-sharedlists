import argparse
import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CONTROL_RW = ROOT / ".agents" / "skills" / "verify-rw-sharedlists" / "control-rw"
SYNC_HISTORY = ROOT / "systemd" / "sync-history.py"
SHARED_FAKE_SYSTEMD = ROOT / "tests" / "fixtures" / "fake-systemd.sh"


def _load_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


control_rw = _load_module("control_rw_module", CONTROL_RW)
sync_history = _load_module("sync_history_module", SYNC_HISTORY)


class VerifyHarnessUnitTests(unittest.TestCase):
    def test_evidence_run_id_does_not_collide_with_evidence_root(self):
        state = control_rw._state_dir("evidence")
        evidence = control_rw._evidence_dir("evidence")
        self.assertNotEqual(state.resolve(), control_rw.EVIDENCE_PREFIX.resolve())
        self.assertNotEqual(state.resolve(), evidence.resolve())
        self.assertNotIn(control_rw.EVIDENCE_PREFIX.resolve(), state.resolve().parents)
        self.assertNotIn(state.resolve(), control_rw.EVIDENCE_PREFIX.resolve().parents)

    def test_fresh_launch_rejects_unsafe_prefixes_before_creating_state(self):
        for prefix in ("state", "evidence"):
            for unsafe in ("symlink", "foreign", "writable"):
                with self.subTest(prefix=prefix, unsafe=unsafe), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    target = root / "target"
                    target.mkdir()
                    path = root / prefix
                    uid = os.getuid()
                    if unsafe == "symlink":
                        path.symlink_to(target)
                    else:
                        path.mkdir()
                        if unsafe == "foreign":
                            uid += 1
                        else:
                            path.chmod(0o777)
                    with (
                        mock.patch.object(control_rw, "STATE_PREFIX", root / "state"),
                        mock.patch.object(control_rw, "EVIDENCE_PREFIX", root / "evidence"),
                        mock.patch.object(os, "getuid", return_value=uid),
                        mock.patch.object(subprocess, "run") as run,
                    ):
                        run.return_value.returncode = 0
                        with self.assertRaises(SystemExit):
                            control_rw.cmd_launch(argparse.Namespace(run_id="fresh", force=False))
                        run.assert_not_called()
                    self.assertFalse((root / "state" / "fresh").exists())
                    self.assertFalse((target / "fresh").exists())

    def test_force_preserves_state_when_evidence_run_is_symlinked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state" / "run"
            state.mkdir(parents=True)
            (root / "evidence").mkdir()
            (root / "evidence" / "run").symlink_to(root)
            with (
                mock.patch.object(control_rw, "STATE_PREFIX", root / "state"),
                mock.patch.object(control_rw, "EVIDENCE_PREFIX", root / "evidence"),
                self.assertRaises(SystemExit),
            ):
                control_rw.cmd_launch(argparse.Namespace(run_id="run", force=True))
            self.assertTrue(state.is_dir())

    def test_custom_evidence_rejects_symlinked_ancestor_and_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "link").symlink_to(root)
            with self.assertRaises(SystemExit):
                control_rw._write_evidence(root / "link" / "nested" / "proof", "unsafe")
            self.assertFalse((root / "nested").exists())
            proof = root / "nested" / "proof"
            control_rw._write_evidence(proof, "safe")
            (root / "alias").symlink_to(proof)
            with self.assertRaises(SystemExit):
                control_rw._write_evidence(root / "alias", "unsafe")
            self.assertEqual(proof.read_text(), "safe")

    def test_cleanup_safety_guard_preserves_evidence_and_rejects_overlap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_root = root / "rw-verify-state"
            evidence_root = root / "rw-verify-evidence"
            (state_root / "evidence").mkdir(parents=True)
            (state_root / "evidence" / "marker").write_text("state", encoding="utf-8")
            (evidence_root / "evidence").mkdir(parents=True)
            (evidence_root / "evidence" / "proof.txt").write_text("keep-own", encoding="utf-8")
            (evidence_root / "other-run").mkdir(parents=True)
            (evidence_root / "other-run" / "proof.txt").write_text("keep-other", encoding="utf-8")

            with mock.patch.object(control_rw, "STATE_PREFIX", state_root), \
                 mock.patch.object(control_rw, "EVIDENCE_PREFIX", evidence_root):
                rc = control_rw.cmd_cleanup(argparse.Namespace(run_id="evidence"))
                self.assertEqual(rc, 0)
                self.assertFalse((state_root / "evidence").exists())
                self.assertEqual((evidence_root / "evidence" / "proof.txt").read_text(encoding="utf-8"), "keep-own")
                self.assertEqual((evidence_root / "other-run" / "proof.txt").read_text(encoding="utf-8"), "keep-other")

                for unsafe in (evidence_root, root, evidence_root / "evidence"):
                    with self.assertRaises(SystemExit):
                        control_rw._assert_safe_state_dir(unsafe)

    def test_cleanup_rejects_symlinked_state_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prefix = root / "state"
            target = root / "target"
            (target / "run").mkdir(parents=True)
            prefix.symlink_to(target)
            with (
                mock.patch.object(control_rw, "STATE_PREFIX", prefix),
                mock.patch.object(shutil, "rmtree") as remove,
            ):
                with self.assertRaises(SystemExit):
                    control_rw.cmd_cleanup(argparse.Namespace(run_id="run"))
                prefix.unlink()
                prefix.mkdir()
                (prefix / "other").mkdir()
                (prefix / "run").symlink_to(prefix / "other")
                with self.assertRaises(SystemExit):
                    control_rw.cmd_cleanup(argparse.Namespace(run_id="run"))
                remove.assert_not_called()

    def test_default_history_jsonl_parses_with_sync_history(self):
        runs = list(sync_history._recent(control_rw.DEFAULT_HISTORY_JSONL.splitlines()))
        self.assertEqual(len(runs), 1)
        run = runs[0]
        self.assertFalse(run.failed)
        self.assertIsNotNone(run.start)
        with mock.patch.dict(os.environ, {"TZ": "UTC"}):
            formatted = run.format()
        self.assertIn("5 с", formatted)
        self.assertIn("Служба завершена", formatted)

    def test_default_manual_sync_log_emits_rwp_queued_lines(self):
        lines = control_rw.DEFAULT_MANUAL_SYNC_LOG.splitlines()
        self.assertIn("INFO RWP-QUEUED rwp-ipsum", lines)
        self.assertIn("INFO RWP-QUEUED rwp-gist-blacklist", lines)
        self.assertIn("INFO RWP-QUEUED rwp-spamhaus-drop", lines)
        self.assertNotIn("синхронизация принята (HTTP 202)", control_rw.DEFAULT_MANUAL_SYNC_LOG)

    def test_reuses_shared_fake_systemd_fixture_and_wrapper_has_valid_bash_syntax(self):
        self.assertEqual(control_rw.SHARED_FAKE_SYSTEMD.resolve(), SHARED_FAKE_SYSTEMD.resolve())
        self.assertTrue(SHARED_FAKE_SYSTEMD.is_file())
        proc = subprocess.run(
            ["bash", "-n"],
            input=control_rw.FAKE_SYSTEMD_WRAPPER,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


class VerifyHarnessSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bwrap = shutil.which("bwrap")
        bash = shutil.which("bash")
        if not bwrap or not bash:
            raise unittest.SkipTest("requires Bash and bubblewrap")
        probe = subprocess.run(
            [
                bwrap, "--unshare-user", "--unshare-net",
                "--uid", "0", "--gid", "0", "--ro-bind", "/", "/",
                bash, "-c", "true",
            ],
            check=False,
            capture_output=True,
        )
        if probe.returncode:
            raise unittest.SkipTest("user/network namespaces are unavailable")

    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CONTROL_RW), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_end_to_end_launch_doctor_sync_history_and_cleanup(self):
        run_id = f"smoke-{uuid.uuid4().hex[:10]}"
        evidence_dir = control_rw._evidence_dir(run_id)
        self.addCleanup(lambda: shutil.rmtree(evidence_dir, ignore_errors=True))
        self.addCleanup(lambda: self._run("cleanup", "--run-id", run_id))

        launch = self._run("launch", "--run-id", run_id)
        self.assertEqual(launch.returncode, 0, launch.stdout + launch.stderr)
        self.assertIn(f"STATE_DIR={control_rw._state_dir(run_id)}", launch.stdout)
        self.assertIn(f"EVIDENCE_DIR={evidence_dir}", launch.stdout)

        doctor = self._run("doctor", "--run-id", run_id)
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
        self.assertEqual(doctor.stdout.count("[OK]"), 4, doctor.stdout)

        prep = self._run(
            "exec", "--run-id", run_id, "--",
            "/bin/bash", "-c", 'umask 077; printf "verify-panel-token\\n" > /tmp/panel.token',
        )
        self.assertEqual(prep.returncode, 0, prep.stdout + prep.stderr)

        setup = self._run(
            "exec", "--run-id", run_id, "--",
            "/bin/bash", "/opt/rw-sharedlists/setup/configure.sh",
            "--non-interactive",
            "--url", "https://panel.example.org",
            "--token-file", "/tmp/panel.token",
            "--exclude", "192.0.2.17",
            "--ipsum-level", "3",
            "--blocklist-de-ssh", "off",
            "--scheduler", "systemd",
        )
        self.assertEqual(setup.returncode, 0, setup.stdout + setup.stderr)

        drain = self._run("drain-first-run", "--run-id", run_id)
        self.assertEqual(drain.returncode, 0, drain.stdout + drain.stderr)

        sync = self._run(
            "exec", "--run-id", run_id,
            "--evidence", str(evidence_dir / "sync.txt"),
            "--", "rw-banlist", "sync",
        )
        self.assertEqual(sync.returncode, 0, sync.stdout + sync.stderr)
        self.assertIn("В очереди (HTTP 202): 3", sync.stdout)

        history = self._run(
            "exec", "--run-id", run_id,
            "--evidence", str(evidence_dir / "history.txt"),
            "--", "rw-banlist", "history",
        )
        self.assertEqual(history.returncode, 0, history.stdout + history.stderr)
        self.assertIn("Последние 10 запусков", history.stdout)
        self.assertIn("Служба завершена", history.stdout)
        self.assertNotIn("Пока нет завершённых запусков.", history.stdout)

        cleanup = self._run("cleanup", "--run-id", run_id)
        self.assertEqual(cleanup.returncode, 0, cleanup.stdout + cleanup.stderr)
        self.assertFalse(control_rw._state_dir(run_id).exists())
        self.assertTrue((evidence_dir / "history.txt").is_file())
        self.assertTrue((evidence_dir / "sync.txt").is_file())


if __name__ == "__main__":
    unittest.main()
