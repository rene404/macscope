import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from macscope import __main__ as cli
from macscope import backups, managed


def tmutil(stdout="", code=0, stderr=""):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(command, code, stdout, stderr)
    run.calls = calls
    return run


def broken(error):
    def run(*_args, **_kwargs):
        raise error
    return run


FAILURES = (FileNotFoundError("tmutil"), subprocess.TimeoutExpired("tmutil", 10))


class StateTests(unittest.TestCase):
    def test_reads_the_state(self):
        for output, expected in (("[Excluded]  /x\n", "excluded"), ("[Included]  /x\n", "included"),
                                 ("[UNKNOWN]   /x\n", "unknown"), ("", "unknown")):
            with self.subTest(output=output):
                self.assertEqual(backups.state(Path("/x"), tmutil(output)), expected)

    def test_failures_are_unknown(self):
        self.assertEqual(backups.state(Path("/x"), tmutil("[Excluded] /x", code=1)), "unknown")
        for error in FAILURES:
            self.assertEqual(backups.state(Path("/x"), broken(error)), "unknown")


class ExcludeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "data"

    def exclude(self, run):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            result = backups.exclude(self.path, run)
        return result, output.getvalue()

    def test_creates_private_directory_and_excludes_it(self):
        run = tmutil()
        self.assertEqual(self.exclude(run)[0], True)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o700)
        command, options = run.calls[-1]
        self.assertEqual(command, ["/usr/bin/tmutil", "addexclusion", str(self.path)])
        self.assertGreaterEqual(options["timeout"], 30)

    def test_update_restores_a_lost_exclusion_and_keeps_an_existing_one(self):
        def commands(output):
            run = tmutil(output)
            self.assertTrue(self.exclude(run)[0])
            return [command[1] for command, _ in run.calls]
        self.assertEqual(commands("[Included]  /x"), ["isexcluded", "addexclusion"])
        self.assertEqual(commands("[Excluded]  /x"), ["isexcluded"])

    def test_failure_is_a_hint_not_an_abort(self):
        for run in (tmutil(code=22, stderr="Insufficient privileges"), *map(broken, FAILURES)):
            result, output = self.exclude(run)
            self.assertFalse(result)
            self.assertIn("Hinweis", output)
            self.assertIn("tmutil addexclusion", output)

    def test_unusable_directory_is_a_hint(self):
        self.path.symlink_to(self.path.parent)
        run = tmutil()
        result, output = self.exclude(run)
        self.assertFalse(result)
        self.assertIn("Hinweis", output)
        self.assertEqual(run.calls, [])


class DiagnoseTests(unittest.TestCase):
    def diagnose(self, config, state="excluded", *argv):
        seen = []
        with patch.object(sys, "argv", ["macscope", "diagnose", *argv]), \
             patch.object(cli.managed_config, "load", return_value=config), \
             patch.object(cli.RemoteStore, "wait"), \
             patch.object(cli.backups, "state", side_effect=lambda path: seen.append(path) or state), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            cli.main()
        return json.loads(output.getvalue()), seen

    def test_shows_state_of_the_active_data_directory(self):
        result, seen = self.diagnose(None)
        self.assertEqual(result["time_machine"], "ausgeschlossen")
        self.assertEqual(seen, [Path.home() / "Library" / "Application Support" / "MacScope"])
        _, seen = self.diagnose(managed.ManagedConfig("jemand"))
        self.assertEqual(seen, [managed.DATA_DIRECTORY])
        _, seen = self.diagnose(None, "included", "--data-dir", "/x")
        self.assertEqual(seen, [Path("/x")])

    def test_unsafe_managed_config_still_means_the_managed_directory(self):
        with patch.object(cli.managed_config, "load", side_effect=managed.ManagedConfigError("unsicher")), \
             patch.object(sys, "argv", ["macscope", "diagnose"]), \
             patch.object(cli.backups, "state", return_value="unknown") as state, \
             contextlib.redirect_stdout(io.StringIO()):
            cli.main()
        state.assert_called_once_with(managed.DATA_DIRECTORY)

    def test_names_the_other_states(self):
        self.assertEqual(self.diagnose(None, "included")[0]["time_machine"], "NICHT ausgeschlossen")
        self.assertIn("unbekannt", self.diagnose(None, "unknown")[0]["time_machine"])


class InstallerTests(unittest.TestCase):
    def test_user_installer_excludes_before_diagnose(self):
        script = (Path(__file__).resolve().parents[1] / "scripts" / "install-macos.sh").read_text()
        self.assertLess(script.index("-m macscope.backups\n"), script.index("-m macscope diagnose\n"))


@unittest.skipUnless(sys.platform == "darwin", "tmutil gibt es nur unter macOS")
class RealTmutilTests(unittest.TestCase):
    def test_exclusion_is_visible_afterwards(self):
        # Nicht in $TMPDIR: dort ist auf macOS schon alles ausgeschlossen.
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent, prefix=".tm-") as temp:
            path = Path(temp) / "data"
            path.mkdir()
            if backups.state(path) != "included":
                self.skipTest("Ordner ist schon ausgeschlossen oder nicht prüfbar")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(backups.exclude(path))
            self.assertEqual(backups.state(path), "excluded")


if __name__ == "__main__":
    unittest.main()
