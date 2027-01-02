import os
import plistlib
import random
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from macscope import installs, managed
from macscope.installs import READ_GRACE, InstallWatcher, find_apps, read_bundle
from macscope.remotetools import RemoteTools, valid_pattern
from macscope.service import Service
from macscope.store import Store

T0 = 1_800_000_000.0


class MatchTests(unittest.TestCase):
    def setUp(self):
        self.tools = RemoteTools()

    def test_builtin_bundles(self):
        for bundle in ("com.philandro.anydesk", "com.teamviewer.TeamViewer", "com.teamviewer.TeamViewerQS",
                       "com.carriez.rustdesk", "com.splashtop.stb.macosx", "org.chromium.chromoting",
                       "COM.CARRIEZ.RUSTDESK"):
            with self.subTest(bundle=bundle):
                self.assertTrue(self.tools.matches(bundle))

    def test_prefix_needs_the_dot(self):
        self.assertFalse(self.tools.matches("com.teamviewerish.app"))
        self.assertFalse(self.tools.matches("org.mozilla.firefox", "Firefox"))
        self.assertFalse(self.tools.matches(None, None))

    def test_name_catches_custom_bundle_ids(self):
        self.assertTrue(self.tools.matches("connectwisecontrol-1a2b3c", "ScreenConnect Client"))

    def test_additions(self):
        tools = RemoteTools(["com.example.helpdesk", "net.remote.*"])
        self.assertTrue(tools.matches("com.example.helpdesk"))
        self.assertFalse(tools.matches("com.example.helpdesk2"))
        self.assertTrue(tools.matches("net.remote.viewer"))
        self.assertTrue(tools.matches("com.teamviewer.TeamViewer"), "built-in list stays")

    def test_invalid_patterns(self):
        for value in ("", "*", "com.x.*.y", "com x", 5, None, "a" * 201):
            self.assertFalse(valid_pattern(value), value)
        with self.assertRaises(ValueError):
            RemoteTools(["com x"])


def make_app(directory: Path, name, bundle_id, wrapped=False):
    app = directory / f"{name}.app"
    info = (app / "Wrapper" / f"{name}.app") if wrapped else (app / "Contents")
    info.mkdir(parents=True)
    (info / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle_id, "CFBundleName": name}))
    return str(app)


class FilesystemTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_find_apps_one_level_deep_but_not_inside_bundles(self):
        top = make_app(self.root, "Top", "com.example.top")
        (self.root / "Vendor").mkdir()
        nested = make_app(self.root / "Vendor", "Nested", "com.example.nested")
        make_app(Path(top) / "Contents", "Helper", "com.example.helper")
        self.assertEqual(find_apps([self.root, self.root / "missing"]), {top, nested})

    def test_read_bundle_mac_and_wrapped_ios(self):
        self.assertEqual(read_bundle(make_app(self.root, "Mac", "com.example.mac")),
                         {"name": "Mac", "bundle_id": "com.example.mac"})
        self.assertEqual(read_bundle(make_app(self.root, "Phone", "com.example.phone", wrapped=True)),
                         {"name": "Phone", "bundle_id": "com.example.phone"})
        (self.root / "Broken.app").mkdir()
        self.assertIsNone(read_bundle(str(self.root / "Broken.app")))

    def test_unreadable_info_does_not_hide_other_apps(self):
        watcher = InstallWatcher(roots=[self.root])
        self.assertEqual(watcher.scan(1000.0), [])
        header = b'<?xml version="1.0"?><plist version="1.0">'
        for name, content in {"Empty": b"", "Text": b"kein plist", "Xml": header + b"<dict><key>",
                              "Date": header + b"<date>gestern</date></plist>",
                              "Binary": b"bplist00" + b"\xff" * 40}.items():
            (self.root / f"{name}.app" / "Contents").mkdir(parents=True)
            (self.root / f"{name}.app" / "Contents" / "Info.plist").write_bytes(content)
            with self.subTest(name):
                self.assertIsNone(read_bundle(str(self.root / f"{name}.app")))
        make_app(self.root, "Good", "com.example.good")
        with self.assertNoLogs("macscope.installs", "WARNING"):
            self.assertEqual([app["bundle_id"] for app in watcher.scan(1001.0)], ["com.example.good"])
        with self.assertLogs("macscope.installs", "WARNING") as logs:
            found = watcher.scan(1001.0 + READ_GRACE)  # danach mit dem Dateinamen gemeldet, einmal
        self.assertEqual(len(logs.output), 5)  # eine Warnung je App
        self.assertEqual(sorted(app["name"] for app in found), ["Binary", "Date", "Empty", "Text", "Xml"])
        self.assertEqual(watcher.scan(1002.0 + READ_GRACE), [])

    def test_scan_never_waits_for_a_special_file(self):
        watcher = InstallWatcher(roots=[self.root])
        self.assertEqual(watcher.scan(1000.0), [])
        special = self.root / "Special.app" / "Contents" / "Info.plist"
        special.parent.mkdir(parents=True)
        os.mkfifo(special)
        (self.root / "Folder.app" / "Contents" / "Info.plist").mkdir(parents=True)
        make_app(self.root, "Good", "com.example.good")
        found = []
        thread = threading.Thread(target=lambda: found.extend(watcher.scan(1001.0)), daemon=True)
        thread.start()
        thread.join(5)
        waiting = thread.is_alive()
        if waiting:  # hängenden Thread lösen, damit der Testlauf endet
            os.close(os.open(special, os.O_RDWR | os.O_NONBLOCK))
            thread.join(5)
        self.assertFalse(waiting, "Der Durchlauf wartet auf die Datei")
        self.assertEqual([app["bundle_id"] for app in found], ["com.example.good"])

    def test_info_size_is_limited(self):
        path = make_app(self.root, "Big", "com.example.big")
        size = (Path(path) / "Contents" / "Info.plist").stat().st_size
        with patch.object(installs, "MAX_INFO", size):
            self.assertEqual(read_bundle(path)["bundle_id"], "com.example.big")
        with patch.object(installs, "MAX_INFO", size - 1):
            self.assertIsNone(read_bundle(path))

    def write_info(self, name, content):
        path = self.root / f"{name}.app" / "Contents" / "Info.plist"
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        return str(self.root / f"{name}.app")

    def test_binary_info_gives_the_same_names_as_xml(self):
        filler = {f"Key{number}": [{"nested": number}, "x" * 20, b"data", 1.5, True] for number in range(300)}
        for number, info in enumerate((
            {"CFBundleIdentifier": "com.example.a", "CFBundleName": "A"},
            {"CFBundleIdentifier": "com.example.b", "CFBundleName": "B", "CFBundleDisplayName": "Bücher 本 😀"},
            {**filler, "CFBundleIdentifier": "com.example.c", "CFBundleName": "C" * 400},
            {"CFBundleIdentifier": 7, "CFBundleName": ["C"]},
            {"CFBundleDisplayName": "", "CFBundleName": "D"},
            {"Ümlaut": 1},
            {},
        )):
            with self.subTest(number):
                xml, binary = (self.write_info(f"{kind}{number}", plistlib.dumps(info, fmt=fmt))
                               for kind, fmt in (("X", plistlib.FMT_XML), ("B", plistlib.FMT_BINARY)))
                expected = read_bundle(xml)
                if expected["name"] == f"X{number}":  # kein Name in der Datei: Dateiname
                    expected["name"] = f"B{number}"
                self.assertEqual(read_bundle(binary), expected)

    def test_xml_info_with_own_declarations_is_unreadable(self):
        public = 'PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd"'
        own = "[<!ELEMENT plist ANY>]"
        number = 0
        for encoding, bom in (("utf-8", b""), ("utf-8", b"\xef\xbb\xbf"),
                              ("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")):
            for doctype, readable in (("", True), (f"<!DOCTYPE plist {public}>", True),
                                      (f"<!DOCTYPE plist {own}>", False), (f"<!DOCTYPE plist {public} {own}>", False)):
                number += 1
                with self.subTest(encoding=encoding, bom=bom, doctype=doctype):
                    text = (f'<?xml version="1.0" encoding="{encoding[:6].rstrip("-")}"?>{doctype}<plist version="1.0">'
                            "<dict><key>CFBundleIdentifier</key><string>com.example.x</string></dict></plist>")
                    bundle = read_bundle(self.write_info(f"X{number}", bom + text.encode(encoding)))
                    self.assertEqual(bundle and bundle["bundle_id"], "com.example.x" if readable else None)

    def test_effort_follows_the_size_of_binary_info(self):
        count = 20_000  # so viele Listen, alle an derselben Stelle der Datei gespeichert
        objects = [b"\xd2" + struct.pack(">4H", 1, 2, 3, 4), b"\x5f\x10\x12CFBundleIdentifier", b"\x54List",
                   b"\x5f\x10\x10com.example.many",
                   b"\xaf\x11" + struct.pack(f">H{count}H", count, *range(5, 5 + count)),
                   b"\xaf\x11" + struct.pack(f">H{count}H", count, *[1] * count)]
        content, offsets = b"bplist00", []
        for item in objects:
            offsets.append(len(content))
            content += item
        offsets += offsets[-1:] * (count - 1)
        table = struct.pack(f">{len(offsets)}I", *offsets)
        path = self.write_info("Many", content + table + struct.pack(">6xBBQQQ", 4, 2, len(offsets), 0, len(content)))
        start = time.monotonic()
        self.assertEqual(read_bundle(path), {"name": "Many", "bundle_id": "com.example.many"})
        self.assertLess(time.monotonic() - start, 1)

    def test_number_of_entries_in_binary_info_is_limited(self):
        info = {"CFBundleIdentifier": "com.example.keys", "A": 1, "B": 2}
        path = self.write_info("Keys", plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
        with patch.object(installs, "MAX_KEYS", 3):
            self.assertEqual(read_bundle(path)["bundle_id"], "com.example.keys")
        with patch.object(installs, "MAX_KEYS", 2):
            self.assertIsNone(read_bundle(path))

    def test_damaged_binary_info_is_only_unreadable(self):
        good = plistlib.dumps({"CFBundleIdentifier": "com.example.x", "CFBundleName": "Größe"},
                              fmt=plistlib.FMT_BINARY)
        source = random.Random(1)
        for _ in range(3000):
            data = bytearray(good)
            for _ in range(source.randint(1, 4)):
                data[source.randrange(8, len(data))] = source.randrange(256)
            data = bytes(data[:source.choice((len(data), source.randrange(8, len(data))))])
            try:
                names = installs._binary_names(data)
            except ValueError:
                continue
            self.assertLessEqual(set(names), set(installs.NAME_KEYS))


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.paths = {"/Applications/Safari.app"}
        self.bundles = {"/Applications/Safari.app": {"name": "Safari", "bundle_id": "com.apple.Safari"}}
        self.added = {}
        self.watcher = InstallWatcher(roots=[], reader=self.bundles.get,
                                      added_at=self.added.get, lister=lambda roots: set(self.paths))

    def add(self, path, name, bundle_id, readable=True):
        self.paths.add(path)
        if readable:
            self.bundles[path] = {"name": name, "bundle_id": bundle_id}

    def test_first_scan_learns_without_reporting(self):
        self.assertEqual(self.watcher.scan(T0), [])
        self.assertEqual(self.watcher.scan(T0 + 5), [])

    def test_new_app_reported_once(self):
        self.watcher.scan(T0)
        self.add("/Applications/Notes2.app", "Notes2", "com.example.notes")
        [app] = self.watcher.scan(T0 + 5)
        self.assertEqual(app, {"name": "Notes2", "bundle_id": "com.example.notes",
                               "path": "/Applications/Notes2.app", "while_offline": False})
        self.assertEqual(self.watcher.scan(T0 + 10), [])

    def test_removed_and_readded_path_is_not_reported_again(self):
        # Updates tauschen das Bundle kurz aus.
        self.watcher.scan(T0)
        self.paths.discard("/Applications/Safari.app")
        self.watcher.scan(T0 + 5)
        self.paths.add("/Applications/Safari.app")
        self.assertEqual(self.watcher.scan(T0 + 10), [])

    def test_waits_for_readable_bundle_then_falls_back(self):
        self.watcher.scan(T0)
        self.add("/Applications/Copying.app", "Copying", "com.example.copy", readable=False)
        self.assertEqual(self.watcher.scan(T0 + 5), [])
        [app] = self.watcher.scan(T0 + 5 + READ_GRACE)
        self.assertEqual((app["name"], app["bundle_id"]), ("Copying", ""))

    def test_failing_reader_affects_only_its_app(self):
        def reader(path):
            if path == "/Applications/Bad.app":
                raise RuntimeError("kaputt")
            return self.bundles.get(path)
        self.watcher.reader = reader
        self.watcher.scan(1000.0)
        self.add("/Applications/Bad.app", "Bad", "com.example.bad")
        self.add("/Applications/Good.app", "Good", "com.example.good")
        self.assertEqual([app["name"] for app in self.watcher.scan(1001.0)], ["Good"])
        self.assertEqual([app["name"] for app in self.watcher.scan(1001.0 + READ_GRACE)], ["Bad"])

    def test_becomes_readable_within_grace(self):
        self.watcher.scan(T0)
        self.add("/Applications/Copying.app", "Copying", "com.example.copy", readable=False)
        self.watcher.scan(T0 + 5)
        self.bundles["/Applications/Copying.app"] = {"name": "Copying", "bundle_id": "com.example.copy"}
        [app] = self.watcher.scan(T0 + 10)
        self.assertEqual(app["bundle_id"], "com.example.copy")

    def test_apps_added_while_agent_was_down(self):
        self.add("/Applications/New.app", "New", "com.example.new")
        self.added.update({"/Applications/New.app": T0 - 100, "/Applications/Safari.app": T0 - 10_000})
        [app] = self.watcher.scan(T0, since=T0 - 1000)
        self.assertEqual((app["name"], app["while_offline"]), ("New", True))

    def test_first_ever_start_reports_nothing(self):
        self.added["/Applications/Safari.app"] = T0 - 10
        self.assertEqual(self.watcher.scan(T0, since=None), [])


class FakeWatcher:
    def __init__(self):
        self.next = []

    def scan(self, now, since=None):
        found, self.next = self.next, []
        return found


class FakeAdapter:
    def __init__(self):
        self.install_watcher = FakeWatcher()

    def is_running(self, target):
        return False


ANYDESK = {"name": "AnyDesk", "bundle_id": "com.philandro.anydesk", "pid": 900, "launched_at": "1"}
NOTES = {"name": "Notizen", "bundle_id": "com.apple.Notes", "pid": 901, "launched_at": "2"}


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "state")
        self.service = Service(self.store)
        self.service.update([], None)

    def tearDown(self):
        self.service.close()
        self.temp.cleanup()

    def events(self, *kinds):
        return [(e["kind"], e["app_name"], e["details"].get("reason"))
                for e in reversed(self.store.events(limit=100)["events"]) if e["kind"] in kinds]

    def test_launch_and_running_at_start_are_flagged(self):
        self.service.record("app.launched", ANYDESK)
        self.service.record("app.observed", ANYDESK)
        self.service.record("app.activated", ANYDESK)
        self.service.record("app.launched", NOTES)
        self.assertEqual(self.events("app.launched", "security.remote_tool"), [
            ("app.launched", "AnyDesk", None), ("security.remote_tool", "AnyDesk", "launched"),
            ("security.remote_tool", "AnyDesk", "running"), ("app.launched", "Notizen", None)])

    def test_installs(self):
        adapter = FakeAdapter()
        adapter.install_watcher.next = [
            {"name": "RustDesk", "bundle_id": "com.carriez.rustdesk", "path": "/Applications/RustDesk.app"},
            {"name": "Pages", "bundle_id": "com.apple.iWork.Pages", "path": "/Applications/Pages.app",
             "while_offline": True}]
        self.service.tick(adapter)
        self.service.tick(adapter)
        self.assertEqual(self.events("app.installed", "security.remote_tool"), [
            ("security.remote_tool", "RustDesk", "installed"), ("app.installed", "Pages", None)])
        [pages] = self.store.events(kind="app.installed")["events"]
        self.assertTrue(pages["details"]["while_offline"])
        self.assertIn("Update", pages["details"]["message"])
        [rustdesk] = self.store.events(kind="security.remote_tool")["events"]
        self.assertEqual(rustdesk["details"]["path"], "/Applications/RustDesk.app")

    def test_failing_watcher_does_not_break_tick(self):
        adapter = FakeAdapter()
        adapter.install_watcher.scan = lambda now, since=None: 1 / 0
        with self.assertLogs("macscope.service", "ERROR"):
            self.service.tick(adapter)

    def test_status_lists_running_remote_tools(self):
        self.assertEqual(self.service.status()["remote_tools_running"], [])
        self.service.update([ANYDESK, NOTES], NOTES)
        self.assertEqual(self.service.status()["remote_tools_running"], ["AnyDesk"])

    def test_previous_event_time_is_taken_before_agent_start(self):
        self.store.event("app.launched", NOTES, timestamp=T0)
        service = Service(self.store)
        self.assertEqual(service.previous_event_at, T0)
        service.close()

    def test_paused_flags_nothing(self):
        self.service.toggle_pause()
        self.service.record("app.launched", ANYDESK)
        self.assertEqual(self.events("security.remote_tool"), [])


class ConfigTests(unittest.TestCase):
    BASE = {"target_user": "testuser"}

    def test_managed(self):
        self.assertEqual(managed.parse(self.BASE).remote_tools, ())
        self.assertEqual(managed.parse({**self.BASE, "remote_tools": ["com.example.*"]}).remote_tools,
                         ("com.example.*",))
        for value in ("com.example", ["com x"], [3]):
            with self.subTest(value=value), self.assertRaises(managed.ManagedConfigError):
                managed.parse({**self.BASE, "remote_tools": value})

    def test_cli_rejects_invalid(self):
        from macscope import __main__ as cli
        with tempfile.TemporaryDirectory() as data, \
                patch.object(sys, "argv", ["macscope", "run", "--demo", "--remote-tool", "com x", "--data-dir", data]), \
                patch("sys.stderr"), self.assertRaises(SystemExit) as raised:
            cli.main()
        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
