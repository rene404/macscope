"""Datenordner aus Time Machine ausschließen (#53).

Verlauf und Zugriffsschlüssel sind nicht verschlüsselt und stünden sonst im Klartext auf
einem unverschlüsselten Backup-Ziel. Der Ausschluss (``tmutil addexclusion`` ohne ``-p``)
hängt als Attribut am Ordner und braucht für eigene Ordner keine Adminrechte. Er wirkt nur
auf künftige Backups. Scheitert er, läuft die Installation mit einem Hinweis weiter.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from .store import private_directory

TMUTIL = "/usr/bin/tmutil"
TIMEOUT = 10
EXCLUDE_TIMEOUT = 60  # addexclusion braucht auf manchen Macs über 10 s
USER_DIRECTORY = Path("Library") / "Application Support" / "MacScope"


def state(path, run=subprocess.run) -> str:
    """``excluded``, ``included`` oder ``unknown`` (z. B. ohne Leserecht auf den Ordner)."""
    try:
        result = run([TMUTIL, "isexcluded", str(path)], capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    match = re.match(r"\[(Excluded|Included)\]", result.stdout or "")
    return match.group(1).lower() if match and result.returncode == 0 else "unknown"


def exclude(path, run=subprocess.run) -> bool:
    """Ordner bei Bedarf anlegen und ausschließen. Meldet Fehler nur, bricht nie ab."""
    try:
        private_directory(Path(path))
        if state(path, run) == "excluded":
            print(f"Schon aus Time Machine ausgeschlossen: {path}")
            return True
        print("Time Machine: Datenordner wird ausgeschlossen (kann eine Minute dauern) …", flush=True)
        result = run([TMUTIL, "addexclusion", str(path)], capture_output=True, text=True,
                     timeout=EXCLUDE_TIMEOUT)
        problem = (result.stderr or f"Exit-Code {result.returncode}").strip() if result.returncode else None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        problem = str(error)
    if problem is None:
        print(f"Aus Time Machine ausgeschlossen: {path}")
        return True
    print(f"Hinweis: {path} ist nicht aus Time Machine ausgeschlossen ({problem}). "
          f'Von Hand: tmutil addexclusion "{path}"')
    return False


if __name__ == "__main__":  # Aufruf aus scripts/install-macos.sh
    exclude(Path.home() / USER_DIRECTORY)
