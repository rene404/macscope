import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from macscope import managed, recorder
from macscope.recorder import RecorderServer, RecorderUnavailable, RemoteStore, handle
from macscope.service import Service, ServiceError
from macscope.store import Store

TOKEN = "t" * 43


class HandleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "data", 30)

    def tearDown(self):
        self.temp.cleanup()

    def call(self, op, **args):
        return handle(self.store, lambda: TOKEN, {"op": op, "args": args})

    def test_only_whitelisted_operations_and_arguments(self):
        for request in [{"op": "delete"}, {"op": "connect"}, {"op": "_event"}, {"op": "events", "args": {"sql": "x"}},
                        {"op": "event", "args": []}, "event", None]:
            response = handle(self.store, lambda: TOKEN, request)
            self.assertFalse(response["ok"], request)
            self.assertEqual(response["status"], 400)

    def test_arguments_are_validated(self):
        for args in [{"limit": 10_000}, {"limit": "5"}, {"before": -1}, {"query": "x" * 201}, {"kind": 5}]:
            self.assertEqual(self.call("events", **args)["status"], 400, args)
        self.assertEqual(self.call("event", kind="")["status"], 400)
        self.assertEqual(self.call("event", kind="x", timestamp=time.time() + 3600)["status"], 400)
        self.assertEqual(self.call("set_command", command_id="nope", status="x", message="y")["status"], 400)

    def test_event_details_and_app_must_be_well_formed(self):
        # Ein gespeichertes details ohne Dictionary ließ die Tageszusammenfassung abbrechen.
        for args in [{"details": "x"}, {"details": 0}, {"details": [1]}, {"app": "Safari"},
                     {"app": {"name": 5}}, {"app": {"bundle_id": ["a"]}}, {"app": {"pid": "7"}}]:
            response = self.call("event", kind="user.idle", **args)
            self.assertEqual(response["status"], 400, args)
        self.assertEqual(self.store.events(limit=5)["events"], [])
        self.assertTrue(self.call("event", kind="user.idle", details={"since": 1.0})["ok"])
        self.assertTrue(self.call("event", kind="screen.locked")["ok"])
        self.assertTrue(self.call("event", kind="screen.unlocked", details=None)["ok"])  # Agent vor 0.2.1

    def test_command_status_and_transitions_are_checked(self):
        command_id = self.store.create_command({"name": "A", "bundle_id": "a", "pid": 1, "launched_at": 1.0})
        for args in [{"status": "queued"}, {"status": "deleted"}, {"status": 1},
                     {"status": "terminated", "message": 5}, {"status": "terminated", "command_id": 5}]:
            response = self.call("set_command", **{"command_id": command_id, "message": "m", **args})
            self.assertEqual(response["status"], 400, args)
        # queued -> terminated überspringt "requested" und ist nicht erlaubt.
        self.assertEqual(self.call("set_command", command_id=command_id, status="terminated",
                                   message="m")["status"], 400)
        self.assertTrue(self.call("set_command", command_id=command_id, status="requested", message="m")["ok"])
        self.assertTrue(self.call("set_command", command_id=command_id, status="terminated", message="m")["ok"])
        # Endgültig: Ein abgeschlossener Auftrag ändert sich nicht mehr.
        for status in ("requested", "unconfirmed", "failed"):
            self.assertEqual(self.call("set_command", command_id=command_id, status=status,
                                       message="m")["status"], 400, status)
        self.assertEqual(self.store.command(command_id)["status"], "terminated")

    def test_request_id_is_checked_and_errors_are_not_remembered(self):
        recent = recorder.RecentWrites(size=2)

        def call(request_id, op="event", **args):
            return handle(self.store, lambda: TOKEN, {"op": op, "args": args, "id": request_id}, recent)
        for bad in ("", 5, "x" * 65, ["a"]):
            self.assertEqual(call(bad, kind="a")["status"], 400, bad)
        self.assertEqual(call("1", kind="")["status"], 400)
        first = call("1", kind="a.one")  # nach einem Fehler gilt die Kennung nicht als erledigt
        self.assertTrue(first["ok"])
        self.assertEqual(call("1", kind="a.one"), first)
        self.assertEqual(call("1", op=["event"])["status"], 400)
        call("2", kind="a.two")
        call("3", kind="a.three")  # verdrängt "1"
        self.assertNotEqual(call("1", kind="a.one"), first)
        self.assertEqual(len(self.store.events(limit=9)["events"]), 4)
        # Agent vor dieser Version: ohne Kennung wird immer geschrieben.
        self.assertTrue(self.call("event", kind="a.old")["ok"])

    def test_round_trip_ping_and_token(self):
        self.assertTrue(self.call("event", kind="app.launched", app={"name": "A", "bundle_id": "a", "pid": 1})["ok"])
        events = self.call("events", limit=5)["result"]["events"]
        self.assertEqual([e["kind"] for e in events], ["app.launched"])
        self.assertEqual(self.call("ping")["result"], {"retention_days": 30})
        self.assertEqual(self.call("token")["result"], TOKEN)


class SocketTests(unittest.TestCase):
    def setUp(self):
        # Kurzer Pfad: Unix-Sockets erlauben auf macOS höchstens 104 Zeichen.
        self.temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.socket = Path(self.temp.name) / "r.sock"
        self.store = Store(Path(self.temp.name) / "data", 30)
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()
        self.temp.cleanup()

    def serve(self, allowed=None):
        server = RecorderServer(self.socket, self.store, lambda: TOKEN, allowed or {os.getuid()})
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.servers.append(server)
        return server

    def stop(self, server):
        server.shutdown()
        server.server_close()
        self.servers.remove(server)

    def kinds(self):
        return [e["kind"] for e in self.store.events(limit=50)["events"]]

    def test_peer_uid_is_own_uid(self):
        left, right = socket.socketpair(socket.AF_UNIX)
        with left, right:
            self.assertEqual(recorder.peer_uid(left), os.getuid())

    def test_remote_store_behaves_like_store(self):
        self.serve()
        remote = RemoteStore(self.socket)
        self.addCleanup(remote.close)
        self.assertEqual(remote.wait(1)["retention_days"], 30)
        self.assertEqual(remote.token(), TOKEN)
        app = {"name": "TextEdit", "bundle_id": "com.apple.TextEdit", "pid": 7, "launched_at": 1.0}
        remote.event("app.launched", app, {"x": 1})
        remote.event("screen.locked")  # ohne Details: Feld wird weggelassen, nicht null
        self.assertEqual(remote.pending(), 0)
        command_id = remote.create_command(app)
        remote.set_command(command_id, "requested", "läuft")
        self.assertEqual(remote.command(command_id)["status"], "requested")
        self.assertIsNone(remote.command("0" * 32))
        remote.recover_commands()
        self.assertEqual(remote.command(command_id)["status"], "unconfirmed")
        remote.prune()
        page = remote.events(limit=2, query="TextEdit")
        self.assertEqual(len(page["events"]), 2)
        self.assertTrue(page["has_more"])
        with self.assertRaises(ValueError):
            remote.events(limit=0)
        self.assertEqual(os.stat(self.socket).st_mode & 0o777, 0o600)

    def test_foreign_uid_is_rejected(self):
        self.serve(allowed={os.getuid() + 12345})
        with self.assertRaises(ServiceError) as caught:
            RemoteStore(self.socket).token()
        self.assertEqual(caught.exception.status, 403)

    def test_oversized_request_is_rejected(self):
        self.serve()
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(self.socket))
            client.sendall(b"x" * (recorder.MAX_REQUEST + 10) + b"\n")
            response = json.loads(client.makefile("rb").readline())
        self.assertEqual(response["status"], 413)

    def test_events_are_buffered_while_recorder_is_down(self):
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        self.assertIsNone(remote.event("system.sleep", timestamp=1000.0))
        self.assertEqual(remote.pending(), 1)
        with self.assertRaises(RecorderUnavailable) as caught:
            remote.events(limit=5)
        self.assertEqual(caught.exception.status, 503)
        self.serve()
        remote.event("system.wake")
        self.assertEqual(remote.pending(), 0)
        events = self.store.events(limit=5)["events"]
        self.assertEqual([e["kind"] for e in events], ["system.wake", "system.sleep"])
        self.assertEqual(events[1]["timestamp"], 1000.0)

    def test_rejected_buffered_event_does_not_block_the_buffer(self):
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        remote.event("user.idle", details="kaputt", timestamp=1000.0)
        remote.event("system.sleep", timestamp=1001.0)
        self.serve()
        with self.assertLogs("macscope.recorder", "WARNING"):
            remote.event("system.wake")
        self.assertEqual(remote.pending(), 0)
        self.assertEqual(self.kinds(), ["system.wake", "system.sleep"])

    def test_health_counts_pending_and_lost_events(self):
        remote = RemoteStore(self.socket, timeout=1, buffer=2)
        self.addCleanup(remote.close)
        self.assertEqual(remote.health(), {"reachable": True, "pending": 0, "buffer": 2,
                                           "dropped_overflow": 0, "dropped_rejected": 0})
        remote.event("a.lost")
        remote.event("a.bad", details="kaputt")
        with self.assertLogs("macscope.recorder", "WARNING"):
            remote.event("a.kept")
        self.assertEqual(remote.health(), {"reachable": False, "pending": 2, "buffer": 2,
                                           "dropped_overflow": 1, "dropped_rejected": 0})
        self.serve()
        with self.assertLogs("macscope.recorder", "WARNING"):
            remote.event("a.new")
        with self.assertRaises(ValueError):
            remote.event("")  # direkt abgelehnt: zählt ebenfalls als verloren
        self.assertEqual(remote.health(), {"reachable": True, "pending": 0, "buffer": 2,
                                           "dropped_overflow": 1, "dropped_rejected": 2})
        self.assertEqual(self.kinds(), ["a.new", "a.kept"])

    def test_event_lost_to_a_recorder_error_is_counted(self):
        self.serve()
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        with patch.object(self.store, "event", side_effect=OSError("Platte voll")), \
                self.assertLogs("macscope.recorder", "ERROR"), self.assertRaises(ServiceError):
            remote.event("a.one")
        self.assertEqual(remote.health()["dropped_rejected"], 1)
        self.assertTrue(remote.health()["reachable"])

    def test_parallel_events_flush_the_buffer_once(self):
        remote = RemoteStore(self.socket, timeout=5)
        self.addCleanup(remote.close)
        for index in range(20):
            remote.event(f"old.{index}")
        self.serve()
        start = threading.Barrier(8)

        def write(index):
            start.wait(5)
            remote.event(f"new.{index}")
        threads = [threading.Thread(target=write, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(sorted(self.kinds()),
                         sorted([f"old.{i}" for i in range(20)] + [f"new.{i}" for i in range(8)]))

    def lose_responses(self, server, count):
        """Die nächsten ``count`` Antworten gehen verloren, nachdem der Dienst geschrieben hat."""
        lost = []
        original = recorder._Handler._send

        def send(handler, response):
            if handler.server is server and len(lost) < count:
                lost.append(response)
                return False  # Verbindung endet ohne Antwort
            return original(handler, response)
        return patch.object(recorder._Handler, "_send", send)

    def test_lost_response_does_not_store_twice(self):
        server = self.serve()
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        app = {"name": "A", "bundle_id": "a", "pid": 1, "launched_at": 1.0}
        remote.event("a.first")  # ab hier besteht eine Verbindung, die einmal neu aufgebaut wird
        with self.lose_responses(server, 1):
            self.assertIsInstance(remote.event("a.second"), int)
        self.assertEqual(self.kinds(), ["a.second", "a.first"])
        with self.lose_responses(server, 1):
            command_id = remote.create_command(app)
        with self.lose_responses(server, 1):
            remote.set_command(command_id, "requested", "m")
        self.assertEqual(self.store.command(command_id)["status"], "requested")
        self.assertEqual(self.kinds(), ["action.requested", "action.queued", "a.second", "a.first"])

    def test_buffered_event_that_was_stored_is_not_stored_again(self):
        server = self.serve()
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        with self.lose_responses(server, 1):
            self.assertIsNone(remote.event("a.first"))  # erste Verbindung: kein zweiter Versuch
        self.assertEqual(remote.pending(), 1)
        remote.event("a.second")
        self.assertEqual(remote.pending(), 0)
        self.assertEqual(self.kinds(), ["a.second", "a.first"])

    def test_retry_waits_for_a_write_still_running(self):
        self.serve()
        remote = RemoteStore(self.socket, timeout=0.3)
        self.addCleanup(remote.close)
        remote.event("a.first")
        release, write = threading.Event(), self.store.event

        def slow(**args):
            release.wait(10)
            return write(**args)
        with patch.object(self.store, "event", side_effect=slow):
            self.assertIsNone(remote.event("a.slow"))  # beide Versuche laufen in die Zeitgrenze
            release.set()
            remote.timeout = 5
            remote.event("a.last")
        self.assertEqual(self.kinds(), ["a.last", "a.slow", "a.first"])

    def test_equal_events_are_stored_separately(self):
        self.serve()
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        remote.event("a.same", timestamp=1000.0)
        remote.event("a.same", timestamp=1000.0)
        self.assertEqual(self.kinds(), ["a.same", "a.same"])

    def test_long_text_is_shortened_and_recording_continues(self):
        self.serve()
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        for length in (recorder.MAX_REQUEST + 1000, 300_000):
            app = {"name": "\U0001f600" * length, "bundle_id": "b" * length, "pid": 1, "launched_at": 1.0}
            remote.event("a.long", app, {"path": "p" * length, "message": "\0" * length, "list": ["x" * length]})
            remote.create_command(app)
            remote.event("a.next")
        self.assertEqual(self.kinds(), ["a.next", "action.queued", "a.long"] * 2)
        stored = self.store.events(limit=9)["events"][-1]
        self.assertEqual(stored["app_name"], "\U0001f600" * (recorder.MAX_TEXT - 1) + "…")
        self.assertEqual({len(stored["details"][key]) for key in ("path", "message")}, {recorder.MAX_TEXT})
        self.assertEqual(remote.health(), {"reachable": True, "pending": 0, "buffer": 1000,
                                           "dropped_overflow": 0, "dropped_rejected": 0})

    def test_text_is_shortened_only_above_the_limit(self):
        self.serve()
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        remote.event("a.text", details={"fits": "x" * 1000, "long": "x" * 1001})
        details = self.store.events(limit=1)["events"][0]["details"]
        self.assertEqual(details, {"fits": "x" * 1000, "long": "x" * 999 + "…"})

    def test_largest_event_fits_into_a_request(self):
        # Fünf volle Textfelder aus Zeichen, die im JSON am meisten Platz brauchen.
        self.serve()
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        text = "\U0001f600" * 5000
        remote.event("a.full", {"name": text, "bundle_id": text, "pid": 1},
                     {"path": text, "message": text, "reason": text})
        self.assertEqual(self.kinds(), ["a.full"])

    def test_request_size_limit_is_exact(self):
        self.serve()
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        request_id = "i" * 32

        def details(padding):
            return {"text": "x" * padding}
        empty = json.dumps({"op": "event", "args": {"kind": "a.size", "details": details(0)}, "id": request_id})
        room = recorder.MAX_REQUEST - len(empty) - 1  # 1 = Zeilenende
        remote._call("event", request_id, kind="a.size", details=details(room))
        self.assertEqual(self.kinds(), ["a.size"])
        with self.assertRaises(ServiceError) as caught:
            remote._call("event", request_id, kind="a.size", details=details(room + 1))
        self.assertEqual(caught.exception.status, 413)
        self.assertTrue(remote.health()["reachable"])

    def test_recorder_error_keeps_the_buffer(self):
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        remote.event("a.waiting")
        self.serve()
        with patch.object(self.store, "event", side_effect=OSError("Platte voll")), \
                self.assertLogs("macscope.recorder", "ERROR"), self.assertRaises(ServiceError):
            remote.event("a.lost")
        self.assertEqual((remote.pending(), remote.health()["dropped_rejected"]), (1, 1))
        remote.event("a.next")
        self.assertEqual(self.kinds(), ["a.next", "a.waiting"])

    def test_long_text_from_an_outage_does_not_block_the_buffer(self):
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        remote.event("a.long", details={"path": "p" * 300_000})
        self.serve()
        remote.event("a.next")
        self.assertEqual(self.kinds(), ["a.next", "a.long"])

    def test_request_that_stays_too_large_is_counted_and_not_sent(self):
        many = {str(index): "x" * 900 for index in range(100)}
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        self.serve()
        with self.assertRaises(ServiceError) as caught:
            remote.event("a.many", details=many)
        self.assertEqual(caught.exception.status, 413)
        remote.event("a.next")
        self.assertEqual(self.kinds(), ["a.next"])
        self.assertEqual((remote.health()["reachable"], remote.health()["dropped_rejected"]), (True, 1))

    def test_buffered_event_refused_as_too_large_is_dropped(self):
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        remote.event("a.refused", details={"path": "p" * 900})
        self.serve()
        with patch.object(recorder, "MAX_REQUEST", 500), self.assertLogs("macscope.recorder", "WARNING"):
            remote.event("a.next")
        self.assertEqual(self.kinds(), ["a.next"])
        self.assertEqual((remote.pending(), remote.health()["dropped_rejected"]), (0, 1))

    def test_reconnects_after_recorder_restart(self):
        server = self.serve()
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        remote.event("a.one")
        self.stop(server)
        self.serve()
        remote.event("a.two")
        self.assertEqual(remote.pending(), 0)
        self.assertEqual(self.kinds(), ["a.two", "a.one"])

    def test_wait_gives_up(self):
        sleeps = []
        with self.assertRaises(RecorderUnavailable):
            RemoteStore(self.socket, timeout=0.2).wait(0, sleep=sleeps.append)

    def test_refuses_to_replace_non_socket(self):
        self.socket.write_text("keine Socket-Datei")
        with self.assertRaises(ValueError):
            RecorderServer(self.socket, self.store, lambda: TOKEN, {os.getuid()})


class ServiceWithRecorderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.socket = Path(self.temp.name) / "r.sock"
        self.store = Store(Path(self.temp.name) / "data", 30)
        self.server = RecorderServer(self.socket, self.store, lambda: TOKEN, {os.getuid()})
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        self.temp.cleanup()

    def test_outage_is_503_and_does_not_block_apps(self):
        remote = RemoteStore(self.socket, timeout=1)
        self.addCleanup(remote.close)
        service = Service(remote, allowed_bundles={"a.b"})
        app = {"name": "A", "bundle_id": "a.b", "pid": 5, "launched_at": 2.0}
        service.update([app])
        command_id = service.request_quit(5, "a.b", 2.0)
        self.server.shutdown()
        self.server.server_close()
        self.server = None
        os.unlink(self.socket)
        with self.assertRaises(ServiceError) as caught:
            service.request_quit(5, "a.b", 2.0)
        self.assertIn(caught.exception.status, (409, 503))
        with self.assertRaises(RecorderUnavailable):
            service._finish(command_id, app, "terminated", "ok")
        with self.assertRaises(RecorderUnavailable):
            service.request_quit(5, "a.b", 2.0)  # nicht mehr „läuft bereits“, sondern 503
        service.record("app.activated", app)
        self.assertEqual(remote.pending(), 1)
        recorder_state = service.status()["recorder"]
        self.assertEqual((recorder_state["reachable"], recorder_state["pending"]), (False, 1))
        self.assertIsNone(Service(self.store).status()["recorder"])  # unverwaltet: kein Dienst
        with self.assertLogs("macscope.service", level="WARNING"):
            service.close()


class PlistTests(unittest.TestCase):
    def test_recorder_plist(self):
        import plistlib
        data = plistlib.loads(managed.recorder_plist(Path("/x/python")))
        self.assertEqual(data["ProgramArguments"], ["/x/python", "-I", "-m", "macscope.recorder"])
        self.assertEqual(data["KeepAlive"], {"SuccessfulExit": False})
        self.assertNotIn("UserName", data)
        self.assertFalse(str(managed.DATA_DIRECTORY).startswith(str(managed.SYSTEM_DIRECTORY) + "/"))
        self.assertLess(len(str(managed.RECORDER_SOCKET)), 104)


if __name__ == "__main__":
    unittest.main()
