"""Neu installierte Apps in ``/Applications`` und ``~/Applications`` erkennen.

``InstallWatcher`` vergleicht Verzeichnislisten (bis eine Ebene tief, nie in ein ``.app``
hinein). Der erste Durchlauf lernt den Bestand und meldet nichts, außer Apps, die laut
„Hinzugefügt am“ nach dem letzten Ereignis des vorigen Agent-Laufs dazukamen
(installiert, während der Agent nicht lief). Einmal gesehene Pfade gelten bis zum Ende des
Laufs als bekannt; so erzeugt ein Update, das ein Bundle kurz austauscht, kein Ereignis.
"""
from __future__ import annotations

import logging
import os
import plistlib
import stat
from pathlib import Path

log = logging.getLogger(__name__)

# Info.plist eines gerade kopierten Bundles ist evtl. noch nicht lesbar: so lange warten.
READ_GRACE = 60.0
MAX_INFO = 10_000_000  # Bytes; übliche Info.plist-Dateien haben wenige KB


def default_roots():
    return [Path("/Applications"), Path.home() / "Applications"]


def find_apps(roots):
    found = set()
    for root in roots:
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for entry in entries:
            if entry.name.endswith(".app"):
                found.add(entry.path)
            elif entry.is_dir(follow_symlinks=False):
                try:
                    found.update(sub.path for sub in os.scandir(entry.path) if sub.name.endswith(".app"))
                except OSError:
                    continue
    return found


def _load_plist(path):
    """Nur normale Dateien begrenzter Größe lesen: Der Aufruf läuft im Hauptthread und darf nie warten."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_INFO:
            raise ValueError("Keine normale Datei oder zu groß.")
        with open(fd, "rb", closefd=False) as handle:
            return plistlib.loads(handle.read(MAX_INFO))
    finally:
        os.close(fd)


def _info_plist(path):
    candidates = [Path(path) / "Contents" / "Info.plist"]
    # iPhone-/iPad-Apps auf Apple Silicon: Wrapper/<Name>.app/Info.plist
    candidates += sorted((Path(path) / "Wrapper").glob("*.app/Info.plist"))
    for candidate in candidates:
        try:
            return _load_plist(candidate)
        except Exception:  # plistlib meldet je nach Inhalt sehr verschiedene Fehler
            log.debug("%s nicht lesbar", candidate, exc_info=True)
    return None


def read_bundle(path):
    """``{"name", "bundle_id"}`` aus der Info.plist oder ``None``, wenn (noch) nicht lesbar."""
    info = _info_plist(path)
    if not isinstance(info, dict):
        return None
    bundle_id = info.get("CFBundleIdentifier")
    name = info.get("CFBundleDisplayName") or info.get("CFBundleName")
    return {"name": str(name) if isinstance(name, str) and name else Path(path).stem,
            "bundle_id": bundle_id if isinstance(bundle_id, str) else ""}


class InstallWatcher:
    def __init__(self, roots=None, reader=read_bundle, added_at=None, lister=find_apps):
        self.roots = default_roots() if roots is None else roots
        self.reader, self.added_at, self.lister = reader, added_at, lister
        self.known = None
        self.pending = {}  # Pfad -> erstmals gesehen
        self.offline = set()  # dazugekommen, während der Agent nicht lief (auch Updates möglich)

    def scan(self, now: float, since: float | None = None):
        """Liefert neue Apps als ``{"name", "bundle_id", "path"}``. ``since`` = letztes Ereignis
        des vorigen Agent-Laufs (nur beim ersten Durchlauf von Bedeutung)."""
        current = self.lister(self.roots)
        if self.known is None:
            self.known = set(current)
            if since is None or self.added_at is None:
                return []
            for path in current:
                added = self._added(path)
                if added is not None and since < added <= now:
                    self.known.discard(path)
                    self.pending[path] = now
                    self.offline.add(path)
        for path in current - self.known:
            self.pending.setdefault(path, now)
        found = []
        for path, first_seen in list(self.pending.items()):
            if path not in current:
                continue  # wieder weg (z. B. abgebrochene Kopie); bleibt vorgemerkt
            bundle = self._read(path)
            if bundle is None and now - first_seen < READ_GRACE:
                continue
            if bundle is None:
                log.warning("Angaben zu %r nicht lesbar, Dateiname wird verwendet", path)
                bundle = {"name": Path(path).stem, "bundle_id": ""}
            found.append({**bundle, "path": path, "while_offline": path in self.offline})
            self.offline.discard(path)
            del self.pending[path]
            self.known.add(path)
        return found

    def _read(self, path):
        # Eine einzelne App darf den Durchlauf nicht abbrechen, sonst fehlen alle anderen.
        try:
            return self.reader(path)
        except Exception:
            log.debug("%s nicht lesbar", path, exc_info=True)
            return None

    def _added(self, path):
        try:
            return self.added_at(path)
        except Exception:
            log.debug("Hinzugefügt-am für %s nicht lesbar", path, exc_info=True)
            return None
