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
from xml.parsers import expat

log = logging.getLogger(__name__)

# Info.plist eines gerade kopierten Bundles ist evtl. noch nicht lesbar: so lange warten.
READ_GRACE = 60.0
MAX_INFO = 1_000_000  # Bytes; übliche Info.plist-Dateien haben wenige KB
MAX_KEYS = 5_000  # Einträge auf oberster Ebene; üblich sind unter 100
NAME_KEYS = ("CFBundleIdentifier", "CFBundleDisplayName", "CFBundleName")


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
            data = handle.read(MAX_INFO)
    finally:
        os.close(fd)
    if data.startswith(b"bplist00"):
        return _binary_names(data)
    _check_doctype(data)
    return plistlib.loads(data)


class _PrologDone(Exception):
    pass


def _check_doctype(data):
    """XML mit eigenen Deklarationen im DOCTYPE ablehnen; übliche Dateien verweisen nur auf Apples DTD.

    Der Parser erkennt auch UTF-16. Er hält an der ersten Deklaration, sonst beim ersten Element an.
    """
    def doctype(_name, _system_id, _public_id, has_internal_subset):
        if has_internal_subset:
            raise ValueError("Eigene Deklarationen im DOCTYPE.")

    def element(_name, _attributes):
        raise _PrologDone

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = doctype
    parser.StartElementHandler = element
    try:
        parser.Parse(data, True)
    except _PrologDone:
        pass


def _binary_names(data):
    """Nur ``NAME_KEYS`` aus dem obersten Dictionary einer binären plist lesen.

    ``plistlib`` baut immer den ganzen Inhalt auf; der Aufwand hängt dort nicht nur von der
    Dateigröße ab. Hier wird jeder Eintrag höchstens einmal und nichts Verschachteltes gelesen.
    Aufbau des Formats: siehe ``plistlib._BinaryPlistParser``.
    """
    def number(start, size):
        if not 1 <= size <= 8 or start + size > len(data):
            raise ValueError("Ungültige binäre plist.")
        return int.from_bytes(data[start:start + size], "big")

    if len(data) < 40:
        raise ValueError("Ungültige binäre plist.")
    offset_size, ref_size = data[-26], data[-25]
    count, top, table = (number(len(data) - back, 8) for back in (24, 16, 8))

    def header(ref):
        """``(Typ, Länge, Beginn des Inhalts)`` eines Objekts."""
        if ref >= count:
            raise ValueError("Ungültige binäre plist.")
        start = number(table + ref * offset_size, offset_size)
        token = number(start, 1)
        kind, length, start = token & 0xF0, token & 0x0F, start + 1
        if length == 0x0F:
            size = 1 << (number(start, 1) & 0x03)
            length, start = number(start + 1, size), start + 1 + size
        return kind, length, start

    def text(ref):
        kind, length, start = header(ref)
        if kind not in (0x50, 0x60):
            return None
        end = start + length * (2 if kind == 0x60 else 1)
        if end > len(data):
            raise ValueError("Ungültige binäre plist.")
        return data[start:end].decode("utf-16-be" if kind == 0x60 else "ascii")

    kind, length, start = header(top)
    if kind != 0xD0 or length > MAX_KEYS:
        raise ValueError("Kein Dictionary oder zu viele Einträge.")
    longest = max(map(len, NAME_KEYS))
    refs = {}
    for index in range(length):
        key = number(start + index * ref_size, ref_size)
        if header(key)[1] <= longest and (name := text(key)) in NAME_KEYS:
            refs[name] = number(start + (length + index) * ref_size, ref_size)
    return {name: text(ref) for name, ref in refs.items()}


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
