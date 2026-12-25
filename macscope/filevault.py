"""FileVault-Status (#54): ``on``, ``off`` oder ``unknown``.

Die Festplattenverschlüsselung ist der einzige Schutz des gespeicherten Verlaufs.
``fdesetup status`` läuft ohne Adminrechte. Der Aufruf hat ein Zeitlimit und läuft beim
Agenten in einem eigenen Thread, damit er den AppKit-Hauptthread nie aufhält.
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading

FDESETUP = "/usr/bin/fdesetup"
TIMEOUT = 5
INTERVAL = 3600
RECHECK = 60  # solange nicht „on“: Einschalten bzw. Erholung bald zeigen


def read(run=subprocess.run) -> str:
    try:
        result = run([FDESETUP, "status"], capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    match = re.search(r"^FileVault is (On|Off)\b", result.stdout or "", re.MULTILINE)
    return match.group(1).lower() if match and result.returncode == 0 else "unknown"


class Monitor(threading.Thread):
    """Liest den Status beim Start, dann stündlich (minütlich, solange er nicht ``on`` ist); ``state`` ist jederzeit lesbar."""

    def __init__(self, read=read, interval=INTERVAL, recheck=RECHECK):
        super().__init__(name="macscope-filevault", daemon=True)
        self.state = "unknown"
        self._read, self._interval, self._recheck = read, interval, recheck
        self._stopped = threading.Event()

    def run(self):
        while not self._stopped.is_set():
            try:
                self.state = self._read()
            except Exception:
                self.state = "unknown"
                logging.getLogger(__name__).exception("FileVault-Status nicht abfragbar")
            self._stopped.wait(self._interval if self.state == "on" else self._recheck)

    def stop(self):
        self._stopped.set()
