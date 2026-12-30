import errno
import os
import pty
import select
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
SANDBOX_FIXTURE = "/run/installer-test"
BWRAP = shutil.which("bwrap") or ""
BASH = shutil.which("bash") or ""
SANDBOX = [
    BWRAP, "--unshare-user", "--unshare-net", "--uid", "0", "--gid", "0",
    "--ro-bind", "/", "/", "--tmpfs", "/run", "--tmpfs", "/opt", "--tmpfs", "/etc",
    # On Debian and Ubuntu, the empty /etc breaks the /usr/bin/awk symlink.
    "--ro-bind-try", "/etc/alternatives/awk", "/etc/alternatives/awk",
    "--tmpfs", "/usr/local", "--tmpfs", "/var/lib", "--tmpfs", "/var/cache",
    "--dev", "/dev",
]
SANDBOX_SETUP = r'''
export PATH="$FIXTURE:/usr/local/bin:/usr/bin:/bin"
printf 'root:x:0:0:root:/root:/bin/bash\n' > /etc/passwd
printf 'root:x:0:\n' > /etc/group
'''


def run_terminal(argv, *, env, dialogue):
    """Feed each reply only after the real controlling TTY shows its prompt."""
    pid, master = pty.fork()
    if not pid:
        os.execvpe(argv[0], argv, env)
    output = bytearray()
    cursor = 0
    steps = iter(dialogue)
    step = next(steps, None)
    deadline = time.monotonic() + 10
    reaped = False
    try:
        while select.select([master], [], [], max(0, deadline - time.monotonic()))[0]:
            try:
                chunk = os.read(master, 4096)
            except OSError as exc:
                if exc.errno != errno.EIO:  # Linux PTYs report EIO on terminal close
                    raise
                break
            if not chunk:
                break
            output.extend(chunk)
            while step is not None:
                prompt, answer = step
                marker = prompt.encode()
                found = output.find(marker, cursor)
                if found == -1:
                    break
                cursor = found + len(marker)
                os.write(master, (answer + "\n").encode())
                step = next(steps, None)
        else:
            expected = step[0] if step else "process exit"
            raise AssertionError(f"Timed out waiting for {expected!r}:\n{output.decode()}")
        _, status = os.waitpid(pid, 0)
        reaped = True
        if step is not None:
            raise AssertionError(f"Missing prompt {step[0]!r}:\n{output.decode()}")
        return subprocess.CompletedProcess(argv, os.waitstatus_to_exitcode(status),
                                           output.decode(), "")
    finally:
        os.close(master)
        if not reaped:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)


class InstallHarness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not BWRAP or not BASH:
            raise unittest.SkipTest("requires Bash and bubblewrap")
        probe = subprocess.run([*SANDBOX, BASH, "-c", "true"], check=False, capture_output=True)
        if probe.returncode:
            raise unittest.SkipTest("user/network namespaces are unavailable")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        (self.temp / "calls").touch()
        for name in ("systemctl", "systemd-run", "systemd-analyze", "journalctl"):
            script = self.temp / name
            shutil.copyfile(FIXTURES / "fake-systemd.sh", script)
            script.chmod(0o755)

    def run_sandbox(self, script, *flags, env=None, dialogue=None, timeout=10, rich=False):
        argv = [
            *SANDBOX, "--bind", str(self.temp), SANDBOX_FIXTURE,
            BASH, "-euc", SANDBOX_SETUP + script, "fixture", str(ROOT / "install.sh"), *flags,
        ]
        env = env or {}
        environment = {**os.environ, **env, "FIXTURE": SANDBOX_FIXTURE}
        if dialogue is not None:
            environment.pop("CI", None)  # Simulate the administrator’s interactive session.
            if rich:
                environment.pop("NO_COLOR", None)
                environment["TERM"] = "xterm"
            else:
                environment["NO_COLOR"] = "1"
            result = run_terminal(argv, env=environment, dialogue=dialogue)
        else:
            result = subprocess.run(
                argv, check=False, env=environment, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, timeout=timeout, start_new_session=True,
            )
        self.calls = (self.temp / "calls").read_text()
        output = result.stdout + result.stderr + self.calls
        for secret in ("fixture-panel-token", "fixture-caddy-key",
                       env.get("MENU_PANEL_TOKEN"), env.get("MENU_CADDY_KEY")):
            if secret:
                self.assertNotIn(secret, output)
        return result

    def assert_call_order(self, *stages):
        positions = [self.calls.find(stage) for stage in stages]
        self.assertNotIn(-1, positions, self.calls)
        self.assertEqual(positions, sorted(positions), self.calls)

    def install(self, *flags, caddy=False, dry_status=0, sync_status=0,
                interrupt=False, cron_active=False, previous_cron=False,
                previous_timer=False, missing_exclusions=False, menu_input=None,
                menu_dry_status=0, menu_sync_status=0, menu_dialogue=None, rich=False,
                menu_token="fixture-panel-token", menu_caddy_key=None,
                menu_command="", remove_caddy=False, menu_fail_verify=False):
        env = {
            "EXPECT_CADDY": str(int(caddy)),
            "DRY_STATUS": str(dry_status), "SYNC_STATUS": str(sync_status),
            "INTERRUPT_CHECK": str(int(interrupt)),
            "CRON_ACTIVE": str(int(cron_active)), "PREVIOUS_CRON": str(int(previous_cron)),
            "PREVIOUS_TIMER": str(int(previous_timer)),
            "MISSING_EXCLUSIONS": str(int(missing_exclusions)),
            "MENU_DRY_STATUS": str(menu_dry_status), "MENU_SYNC_STATUS": str(menu_sync_status),
            "MENU_TTY": str(int(menu_dialogue is not None)),
            "MENU_PANEL_TOKEN": menu_token,
            "MENU_COMMAND": menu_command,
            "MENU_REMOVE_CADDY": str(int(remove_caddy)),
            "MENU_FAIL_VERIFY": str(int(menu_fail_verify)),
            "MENU_CADDY": str(int((caddy or menu_caddy_key is not None) and not remove_caddy)),
            "MENU_CADDY_KEY": menu_caddy_key or "fixture-caddy-key",
            "TZ": "UTC",
        }
        if menu_input is not None or menu_dialogue is not None or menu_command:
            (self.temp / "menu-input").write_text(menu_input or "")
        return self.run_sandbox(
            (FIXTURES / "configure.sh").read_text(), *flags, env=env,
            dialogue=menu_dialogue, timeout=20, rich=rich,
        )
