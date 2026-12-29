"""Einen launchd-Dienst durch seine neue Fassung ersetzen (für die Installer).

``launchctl bootout`` kehrt zurück, bevor der alte Prozess beendet und der Dienst entladen
ist. Ein sofortiges ``bootstrap`` scheitert dann mit „Bootstrap failed: 5“, und nach dem
Update läuft gar kein Agent. Im verwalteten Modus kann außerdem der Wächter den Dienst
zwischen beiden Aufrufen wieder laden. Deshalb: entladen, warten, laden, bei Fehler von vorn.
"""
from __future__ import annotations

import subprocess
import time

LAUNCHCTL = "/bin/launchctl"
ATTEMPTS = 3
# launchd beendet einen Dienst spätestens nach 20 s hart (ExitTimeOut).
UNLOAD_TIMEOUT = 25.0


def launchctl(*args):
    return subprocess.run([LAUNCHCTL, *args], capture_output=True, text=True)


def wait_unloaded(target, run=launchctl, timeout=UNLOAD_TIMEOUT, clock=time.monotonic, sleep=time.sleep) -> bool:
    deadline = clock() + timeout
    while run("print", target).returncode == 0:
        if clock() >= deadline:
            return False
        sleep(0.25)
    return True


def reload(domain, label, plist, run=launchctl, timeout=UNLOAD_TIMEOUT, clock=time.monotonic, sleep=time.sleep):
    """Ergebnis des letzten ``bootstrap``; ``returncode`` 0 heißt: neue Fassung geladen."""
    target = f"{domain}/{label}"
    for attempt in range(ATTEMPTS):
        if attempt:
            sleep(1)
        run("bootout", target)  # Fehler ist bei der Erstinstallation normal (nichts geladen)
        wait_unloaded(target, run, timeout, clock, sleep)
        result = run("bootstrap", domain, str(plist))
        if result.returncode == 0:
            break
    return result
