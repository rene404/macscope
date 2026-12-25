import contextlib
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from macscope import __main__ as cli
from macscope import filevault
from macscope.service import Service
from macscope.store import Store


def fdesetup(stdout, code=0):
    return lambda *a, **k: subprocess.CompletedProcess(a, code, stdout, "")


class ReadTests(unittest.TestCase):
    def test_states(self):
        for output, expected in (
                ("FileVault is On.\n", "on"), ("FileVault is Off.\n", "off"),
                ("FileVault is On.\nEncryption in progress: Percent completed = 12\n", "on"),
                ("FileVault is Off, but will be enabled after the next restart.\n", "off"),
                ("Etwas anderes\n", "unknown"), ("", "unknown")):
            with self.subTest(output=output):
                self.assertEqual(filevault.read(fdesetup(output)), expected)

    def test_failures_are_unknown_and_call_is_limited(self):
        self.assertEqual(filevault.read(fdesetup("FileVault is Off.", code=1)), "unknown")
        for error in (FileNotFoundError(), subprocess.TimeoutExpired("fdesetup", 5)):
            def run(*_args, **options):
                self.assertLessEqual(options["timeout"], 10)
                raise error
            self.assertEqual(filevault.read(run), "unknown")


class MonitorTests(unittest.TestCase):
    def test_reads_in_its_own_thread_and_repeats(self):
        threads, twice = [], threading.Event()
        def read():
            threads.append(threading.current_thread())
            if len(threads) == 2:
                twice.set()
            return "off" if len(threads) == 1 else "on"
        monitor = filevault.Monitor(read, interval=60, recheck=0.01)
        self.assertEqual(monitor.state, "unknown")
        monitor.start()
        self.assertTrue(twice.wait(5))
        monitor.stop()
        self.assertEqual(monitor.state, "on")
        self.assertNotIn(threading.current_thread(), threads)

    def test_hanging_call_blocks_neither_start_nor_stop(self):
        release = threading.Event()
        self.addCleanup(release.set)
        monitor = filevault.Monitor(lambda: release.wait(10) and "on")
        monitor.start()
        self.assertEqual(monitor.state, "unknown")
        monitor.stop()

    def test_unexpected_error_is_unknown(self):
        done = threading.Event()
        def read():
            done.set()
            raise RuntimeError("boom")
        monitor = filevault.Monitor(read, interval=60)
        with self.assertLogs("macscope.filevault", level="ERROR"):
            monitor.start()
            self.assertTrue(done.wait(5))
            monitor.stop()
            monitor.join(5)
        self.assertEqual(monitor.state, "unknown")


class StatusTests(unittest.TestCase):
    def test_status_reports_state_and_defaults_to_unknown(self):
        with tempfile.TemporaryDirectory() as temp:
            for index, (source, expected) in enumerate(((None, "unknown"), (lambda: "off", "off"))):
                service = Service(Store(Path(temp) / str(index)), filevault=source)
                self.assertEqual(service.status()["filevault"], expected)
                service.close()

    def test_diagnose(self):
        for state, expected in (("on", "an"), ("off", "AUS"), ("unknown", "unbekannt")):
            with patch.object(sys, "argv", ["macscope", "diagnose"]), \
                 patch.object(cli.managed_config, "load", return_value=None), \
                 patch.object(cli.backups, "state", return_value="excluded"), \
                 patch.object(cli.filevault, "read", return_value=state), \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                cli.main()
            self.assertEqual(json.loads(output.getvalue())["filevault"], expected)


if __name__ == "__main__":
    unittest.main()
