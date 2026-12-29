import contextlib
import importlib.util
import io
import os
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from macscope import launchd

ROOT = Path(__file__).resolve().parent.parent


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeLaunchd:
    """launchd, das einen Dienst erst einige Abfragen nach ``bootout`` wirklich entlädt."""

    def __init__(self, loaded=True, lingering=0, failures=0, reappears=0):
        self.loaded, self.lingering, self.failures, self.reappears = loaded, lingering, failures, reappears
        self.leaving = None
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args[0])
        code = getattr(self, "do_" + args[0])()
        return subprocess.CompletedProcess(args, code, "", f"{args[0]} failed: {code}" if code else "")

    def do_bootout(self):
        if not self.loaded:
            return 3
        self.leaving = self.lingering
        return 0

    def do_print(self):
        if self.loaded and self.leaving is not None:
            if self.leaving <= 0:
                self.loaded, self.leaving = False, None
            else:
                self.leaving -= 1
        return 0 if self.loaded else 113

    def do_bootstrap(self):
        if self.reappears:  # z. B. vom Wächter in der Zwischenzeit geladen
            self.reappears -= 1
            self.loaded = True
        if self.loaded or self.failures:
            self.failures = max(0, self.failures - 1)
            return 5
        self.loaded = True
        return 0


class Time:
    def __init__(self):
        self.now = 0.0

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ReloadTests(unittest.TestCase):
    def reload(self, fake, **kwargs):
        self.time = Time()
        return launchd.reload("gui/501", "x.agent", Path("/x.plist"), fake,
                              clock=self.time.clock, sleep=self.time.sleep, **kwargs)

    def test_first_install_does_not_wait(self):
        fake = FakeLaunchd(loaded=False)
        self.assertEqual(self.reload(fake).returncode, 0)
        self.assertEqual(fake.calls, ["bootout", "print", "bootstrap"])
        self.assertEqual(self.time.now, 0)

    def test_waits_until_the_old_service_is_gone(self):
        fake = FakeLaunchd(lingering=5)
        self.assertEqual(self.reload(fake).returncode, 0)
        self.assertEqual(fake.calls.count("bootstrap"), 1)
        self.assertTrue(fake.loaded)

    def test_transient_bootstrap_failure_is_retried(self):
        fake = FakeLaunchd(failures=1)
        self.assertEqual(self.reload(fake).returncode, 0)
        self.assertEqual(fake.calls.count("bootstrap"), 2)

    def test_service_loaded_by_someone_else_is_replaced(self):
        fake = FakeLaunchd(reappears=1)
        self.assertEqual(self.reload(fake).returncode, 0)
        self.assertEqual(fake.calls.count("bootout"), 2)

    def test_permanent_failure_is_returned(self):
        fake = FakeLaunchd(loaded=False, failures=99)
        result = self.reload(fake)
        self.assertEqual(result.returncode, 5)
        self.assertEqual(fake.calls.count("bootstrap"), launchd.ATTEMPTS)

    def test_waiting_is_limited(self):
        fake = FakeLaunchd(lingering=10**6)
        self.assertNotEqual(self.reload(fake, timeout=10).returncode, 0)
        self.assertLess(self.time.now, 60)

    def test_service_reloaded_while_waiting_is_replaced(self):
        fake = FakeLaunchd()
        original = fake.do_bootout
        def bootout():
            code = original()
            if fake.calls.count("bootout") == 1:
                fake.leaving = None  # Wächter hat ihn sofort wieder geladen
            return code
        fake.do_bootout = bootout
        self.assertEqual(self.reload(fake, timeout=5).returncode, 0)
        self.assertEqual(fake.calls.count("bootout"), 2)


class ScriptTests(unittest.TestCase):
    """Beide Installer laden Dienste nur über ``launchd.reload`` und melden Fehler lesbar."""

    def test_autostart_reports_failure_without_traceback(self):
        autostart = load_script("autostart")
        failed = subprocess.CompletedProcess([], 5, "", "Bootstrap failed: 5")
        with self.assertRaises(SystemExit) as caught:
            autostart.load_agent("gui/501", Path("/x.plist"), reload=lambda *a: failed)
        self.assertIn("Bootstrap failed: 5", str(caught.exception))
        self.assertIn("nicht", str(caught.exception))

    def test_managed_setup_reports_failure(self):
        setup = load_script("managed_setup")
        failed = subprocess.CompletedProcess([], 5, "", "Bootstrap failed: 5")
        with self.assertRaises(SystemExit) as caught:
            setup.load_service("system", "x.label", Path("/x.plist"), reload=lambda *a: failed)
        self.assertIn("x.label", str(caught.exception))
        self.assertIn("Bootstrap failed: 5", str(caught.exception))

    def test_success_is_silent(self):
        ok = subprocess.CompletedProcess([], 0, "", "")
        with contextlib.redirect_stdout(io.StringIO()) as output:
            load_script("autostart").load_agent("gui/501", Path("/x.plist"), reload=lambda *a: ok)
            load_script("managed_setup").load_service("system", "x", Path("/x"), reload=lambda *a: ok)
        self.assertEqual(output.getvalue(), "")


class EnvironmentTests(unittest.TestCase):
    def test_rebuilt_when_its_python_was_removed(self):
        setup = load_script("managed_setup")
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder) / "venv"
            (directory / "bin").mkdir(parents=True)
            for name in ("python", "python3"):
                (directory / "bin" / name).symlink_to(Path(folder) / "entfernt" / name)
            setup.ensure_venv(directory)
            python = directory / "bin" / "python"
            self.assertEqual(subprocess.run([str(python), "-I", "-c", ""]).returncode, 0)

    def test_working_environment_is_kept(self):
        setup = load_script("managed_setup")
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder) / "venv"
            (directory / "bin").mkdir(parents=True)
            (directory / "bin" / "python").touch()
            with patch.object(setup.subprocess, "run") as run:
                setup.ensure_venv(directory)
            run.assert_not_called()


class InstallOrderTests(unittest.TestCase):
    """Die Installer selbst, ohne Systemänderungen: Reihenfolge der launchd-Aufrufe."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.calls = []

    def managed_install(self, failing=None):
        setup = load_script("managed_setup")
        def load_service(domain, label, plist):
            self.calls.append(("load", label))
            if label == failing:
                raise SystemExit("nicht geladen")
        account = types.SimpleNamespace(pw_uid=501, pw_dir=str(self.root / "home"))
        args = types.SimpleNamespace(user="jemand", erlaube_admin=False, allow_app=None, retention_days=30,
                                     viewer_host=None, idle_minutes=5, remote_tool=None)
        with contextlib.ExitStack() as stack:
            for target, name, value in (
                    (setup.backups, "exclude", lambda path: self.calls.append(("exclude", path))),
                    (setup.managed, "SYSTEM_DIRECTORY", self.root / "system"),
                    (setup, "APP", self.root / "system" / "app"),
                    (setup.pwd, "getpwnam", lambda _name: account),
                    (setup, "is_admin", lambda _user: False), (setup, "logged_in", lambda _uid: True),
                    (setup, "check_interpreter", lambda _uid: None), (setup, "lock_down", lambda _path: None),
                    (setup, "write_root_file", lambda _path, _data: None),
                    (setup.managed, "load", lambda: None), (setup, "remove_old_user_agent", lambda _account: None),
                    (setup.subprocess, "run", lambda *a, **k: None),
                    (setup, "launchctl", lambda *a: self.calls.append(a)), (setup, "load_service", load_service)):
                stack.enter_context(patch.object(target, name, value))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            setup.install(args)

    def test_watchdog_is_paused_while_services_are_replaced(self):
        self.managed_install()
        self.assertEqual(self.calls, [
            ("exclude", Path("/Library/Application Support/MacScope-Data")),
            ("bootout", "system/local.macscope.watchdog"), ("load", "local.macscope.recorder"),
            ("load", "local.macscope.managed-agent"), ("load", "local.macscope.watchdog")])

    def test_watchdog_returns_after_a_failure(self):
        with self.assertRaises(SystemExit):
            self.managed_install(failing="local.macscope.managed-agent")
        self.assertEqual(self.calls[-1], ("load", "local.macscope.watchdog"))

    def test_autostart_loads_the_agent_through_reload(self):
        autostart = load_script("autostart")
        def load_agent(domain, plist):
            self.calls.append((domain, plist.exists()))
        with patch.object(autostart.sys, "platform", "darwin"), patch.object(autostart.os, "geteuid", lambda: 501), \
             patch.object(autostart.pathlib.Path, "home", lambda: self.root), \
             patch.object(autostart, "load_agent", load_agent), \
             patch.object(autostart.launchd, "launchctl", lambda *a: self.fail("nur über reload")), \
             contextlib.redirect_stdout(io.StringIO()):
            autostart.main(["install", "--port", "8766"])
        self.assertEqual(self.calls, [(f"gui/{os.getuid()}", True)])


if __name__ == "__main__":
    unittest.main()
