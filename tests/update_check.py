"""Update-Test mit echten Installern und launchd-Diensten (.github/workflows/update-test.yml).

Installiert, ersetzt und entfernt MacScope im laufenden Konto und als root. Läuft deshalb
nur auf Wegwerf-Rechnern von GitHub und bricht überall sonst sofort ab.
Kein Teil der Unit-Tests (Dateiname passt bewusst nicht zu ``test*.py``).
"""
import argparse
import json
import os
import pathlib
import platform
import re
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request

PORT = 8765
UID = os.getuid()
USER_ROOT = pathlib.Path.home() / "Applications" / "MacScope"
USER_DATA = pathlib.Path.home() / "Library" / "Application Support" / "MacScope"
SYSTEM_ROOT = pathlib.Path("/Library/Application Support/MacScope")
SYSTEM_DATA = pathlib.Path("/Library/Application Support/MacScope-Data")
FRAMEWORK = pathlib.Path("/Library/Frameworks/Python.framework/Versions")
SYNTHETIC = 500
STARTED = time.monotonic()

rows = []


def note(case, result, detail=""):
    rows.append((case, result, detail))
    print(f"\n### [{time.monotonic() - STARTED:.0f} s] {result}: {case} {detail}\n", flush=True)


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def run(*command, env=None, ok=True, show=True):
    result = subprocess.run([str(part) for part in command], capture_output=True, text=True, env=env)
    if show:
        print("$", *command, f"→ {result.returncode}", flush=True)
        print(result.stdout + result.stderr, flush=True)
    if ok:
        check(result.returncode == 0, f"Exit-Code {result.returncode}: {' '.join(map(str, command))}")
    return result


def wait_for(probe, message, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = probe()
        if value:
            return value
        time.sleep(0.5)
    raise AssertionError(f"Zeitlimit: {message}")


def pid_of(target):
    """PID eines laufenden launchd-Dienstes, sonst ``None``."""
    output = run("sudo", "launchctl", "print", target, ok=False, show=False).stdout
    match = re.search(r"^\s*pid = (\d+)$", output, re.MULTILINE)
    return int(match.group(1)) if match and "state = running" in output else None


def loaded(target):
    return run("sudo", "launchctl", "print", target, ok=False, show=False).returncode == 0


def version_of(source):
    return tomllib.loads((source / "pyproject.toml").read_text())["project"]["version"]


class Mode:
    """Gemeinsame Schritte; die Unterklassen kennen Orte und Installer."""

    def __init__(self, old, new):
        self.old, self.new = old, new
        # 0.2.1 hat bekannte Installerfehler, die hier als Gegenprobe verlangt werden; ab 0.2.2 behoben.
        self.old_is_fixed = tuple(map(int, version_of(old).split("."))) >= (0, 2, 2)
        self.env = None
        self.token_value = None
        self.marker = None

    # -- Zustand -----------------------------------------------------------
    def sql(self, code, *arguments):
        """Mit dem installierten Python auf die Datenbank zugreifen (verwaltet: als root)."""
        script = ("import json,sqlite3,sys\n"
                  "c = sqlite3.connect(sys.argv[1], timeout=20)\n" + code + "\nc.commit(); c.close()\n")
        return run(*self.sudo, self.python, "-I", "-c", script, self.data / "timeline.sqlite3", *arguments,
                   show=False).stdout

    def digest(self):
        """Prüfsumme aller Zeilen bis zur Marke: Bestand muss unverändert bleiben."""
        return self.sql(
            "import hashlib\n"
            "rows = c.execute('SELECT * FROM events WHERE id <= ? ORDER BY id', (int(sys.argv[2]),)).fetchall()\n"
            "print(len(rows), hashlib.sha256(repr(rows).encode()).hexdigest())", self.marker).strip()

    def seed(self):
        self.sql("import time\n"
                 "now = time.time()\n"
                 "c.executemany(\"INSERT INTO events(timestamp,kind,app_name,bundle_id,pid,details)\"\n"
                 "              \" VALUES(?,'app.launched',?,'com.example.synthetisch',?,'{}')\",\n"
                 f"              [(now - 86400 + i, f'Beispiel {{i}}', i) for i in range({SYNTHETIC})])")
        self.marker = self.sql("print(c.execute('SELECT max(id) FROM events').fetchone()[0])").strip()
        self.before = self.digest()
        check(int(self.before.split()[0]) >= SYNTHETIC, "synthetische Ereignisse fehlen")
        self.token_value = self.token()
        check(len(self.token_value) >= 32, "kein Zugriffsschlüssel")

    def token(self):
        return run(*self.sudo, "cat", self.data / "access-token", show=False).stdout.strip()

    def status(self):
        # Kurz nach dem Start gibt es den Schlüssel noch nicht: dann einfach später noch einmal.
        token = run(*self.sudo, "cat", self.data / "access-token", ok=False, show=False).stdout.strip()
        request = urllib.request.Request(f"http://127.0.0.1:{PORT}/api/status",
                                         headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            print("Status:", error.code, flush=True)
        except (OSError, ValueError):
            pass
        return None

    def excluded(self):
        return run(*self.sudo, "/usr/bin/tmutil", "isexcluded", self.data, show=False).stdout.startswith("[Excluded]")

    def verify(self, source, previous_pid=None):
        """Läuft wirklich die erwartete Fassung, und ist alles Alte noch da?"""
        pid = wait_for(lambda: pid_of(self.agent), "Agent läuft nicht")
        check(pid != previous_pid, "Agent wurde nicht ersetzt")
        begun = time.monotonic()
        try:
            status = wait_for(self.status, "Dashboard antwortet nicht", 8)
        except AssertionError:
            # Langsamer Start: zeigen, worauf der Agent wartet, bevor es weitergeht.
            sample = run("sudo", "/usr/bin/sample", pid_of(self.agent) or pid, "1", "-mayDie", ok=False, show=False)
            print("Langsamer Start, Aufrufe des Agenten:",
                  *re.findall(r"\d+ ([\w.]+)  \(in (?:_socket|libsystem_info)", sample.stdout), flush=True)
            status = wait_for(self.status, "Dashboard antwortet nicht", 90)
        print(f"Dashboard antwortet nach {time.monotonic() - begun:.1f} s", flush=True)
        pid = pid_of(self.agent)  # der Wächter kann einen sehr langsamen Start neu angestoßen haben
        check(status["version"] == version_of(source), f"falsche Fassung antwortet: {status['version']}")
        if source == self.new:
            self.verify_recorder(status["recorder"])
        installed = run(*self.sudo, self.python, "-I", "-c",
                        "from importlib.metadata import version; print(version('macscope-local'))", show=False)
        check(installed.stdout.strip() == version_of(source), f"installiert ist {installed.stdout.strip()}")
        if self.marker:
            check(self.digest() == self.before, "Bestand im Verlauf hat sich geändert")
            check(self.token() == self.token_value, "Zugriffsschlüssel hat sich geändert")
        time.sleep(3)
        check(pid_of(self.agent) == pid, "Agent startet immer wieder neu")
        self.verify_services()
        return pid

    def verify_services(self):
        pass

    def verify_recorder(self, state):
        check(state is None, f"unverwaltet gibt es keinen Aufzeichnungsdienst: {state}")

    def install_checked(self, source):
        previous = pid_of(self.agent)
        result = self.install(source)
        output = result.stdout + result.stderr
        check(result.returncode == 0, f"Installer endete mit {result.returncode}")
        check("Bootstrap failed" not in output, "Bootstrap failed in der Ausgabe")
        return self.verify(source, previous)

    def install_old(self, reason):
        """0.2.1 kann am bekannten launchd-Fehler scheitern; dann hilft ein weiterer Aufruf (README, „Updating“)."""
        old = version_of(self.old)
        if self.old_is_fixed:
            self.install_checked(self.old)
            note(reason, "OK", f"1 Aufruf von {old}")
            return
        previous = pid_of(self.agent)
        for attempt in range(1, 5):
            if self.install(self.old).returncode == 0:
                break
            time.sleep(3)
        else:
            raise AssertionError(f"{old} lässt sich nach 4 Versuchen nicht installieren")
        self.verify(self.old, previous)
        note(reason, "OK", f"{attempt} Aufruf(e) von {old} nötig")

    # -- Ablauf ------------------------------------------------------------
    def main(self, part):
        """Drei unabhängige Teile, damit sie gleichzeitig auf eigenen Rechnern laufen."""
        self.start_old(version_of(self.old))
        self.seed()
        getattr(self, f"part_{part}")(version_of(self.new), version_of(self.old))

    def part_update(self, new, old):
        before = self.excluded()
        check(before == self.old_is_fixed, f"Time-Machine-Ausschluss vor dem Update: {before}")
        self.install_checked(self.new)
        note(f"Update {old} → {new}", "OK", "Daten und Schlüssel unverändert, neue Fassung antwortet")
        check(self.excluded(), "Datenordner ist nicht aus Time Machine ausgeschlossen")
        note("Time-Machine-Ausschluss nach dem Update", "OK", f"vorher {'' if before else 'nicht '}ausgeschlossen")
        for _ in range(2):
            self.install_checked(self.new)
        check(self.excluded(), "Time-Machine-Ausschluss ging verloren")
        note(f"{new} zweimal erneut installiert", "OK", "kein „Bootstrap failed“")

    def part_haenger(self, new, old):
        # Angehaltener Prozess: reagiert nicht auf SIGTERM, launchd wartet bis zum harten Ende.
        # Das macht das Zeitfenster von „Bootstrap failed: 5“ reproduzierbar.
        self.hang()
        started = time.monotonic()
        self.install_checked(self.new)
        note(f"{new} über einen hängenden Agenten installiert", "OK", f"{time.monotonic() - started:.0f} s")
        self.hang()
        if self.old_is_fixed:
            self.install_checked(self.old)
            self.hang()
            self.install_checked(self.new)
            note(f"{old} und wieder {new}, je über einen hängenden Agenten", "OK", "kein „Bootstrap failed“")
            return
        result = self.install(self.old)
        check(result.returncode != 0 and "Bootstrap failed" in result.stdout + result.stderr,
              f"{old} sollte hier mit „Bootstrap failed“ scheitern, sonst prüft dieser Fall nichts")
        note(f"Gegenprobe: {old} über einen hängenden Agenten", "Info", "„Bootstrap failed“ wie erwartet")
        self.install_checked(self.new)
        note(f"{new} direkt über das gescheiterte {old}", "OK", "Agent läuft wieder, Daten und Schlüssel unverändert")

    def part_rueckweg(self, new, old):
        self.install_checked(self.new)
        self.install_old(f"Rückweg {new} → {old}")
        self.install_checked(self.new)
        note(f"Erneutes Update {old} → {new}", "OK")
        self.finish()

    def part_pythonwechsel(self, new, old):
        """Alt mit 3.13 installiert, dann 3.13 entfernt: Die Umgebung zeigt ins Leere."""
        before = self.python_version()
        check(before != "3.14", f"Ausgangslage falsch: Python {before}")
        self.use_only("3.14")
        check(self.python.is_symlink() and not self.python.exists(), "alte Umgebung zeigt nicht ins Leere")
        if not self.old_is_fixed:
            self.old_python = FRAMEWORK / "3.14" / "bin" / "python3.14"  # sonst scheitert schon die Suche nach Python
            result = self.install(self.old)
            output = result.stdout + result.stderr
            check(result.returncode != 0 and "No such file or directory" in output and "venv/bin/python" in output,
                  f"{old} sollte an den toten Verweisen scheitern, sonst prüft dieser Fall nichts")
            note(f"Gegenprobe: {old} nach entferntem Python {before}", "Info",
                 "scheitert an den toten Verweisen, wie erwartet")
        self.install_checked(self.new)
        check(self.python_version() == "3.14", f"Umgebung nutzt Python {self.python_version()}")
        note(f"Update {old} → {new}, Python {before} entfernt, nur noch 3.14", "OK", "Umgebung neu angelegt")

    def python_version(self):
        return run(*self.sudo, self.python, "-I", "-c",
                   "import sys; print('%d.%d' % sys.version_info[:2])", show=False).stdout.strip()

    def use_only(self, version):
        self.env = {**os.environ, "PATH": keep_only(version)}

    def start_old(self, old):
        self.install_old(f"Neuinstallation {old}")

    def hang(self):
        run("sudo", "kill", f"-{int(signal.SIGSTOP)}", pid_of(self.agent))


class Unmanaged(Mode):
    sudo = ()
    data = USER_DATA
    python = USER_ROOT / ".venv" / "bin" / "python"
    agent = f"gui/{UID}/local.macscope.agent"

    def install(self, source):
        return run("/bin/bash", source / "install.command", "--autostart", env=self.env, ok=False)

    def finish(self):
        run(self.python, USER_ROOT / "scripts" / "autostart.py", "remove")
        wait_for(lambda: not loaded(self.agent), "Autostart noch geladen")
        check(self.digest() == self.before and self.token() == self.token_value, "Daten nach dem Entfernen verändert")
        note("Autostart entfernt", "OK", "Daten und Schlüssel bleiben")


class Managed(Mode):
    sudo = ("sudo",)
    data = SYSTEM_DATA
    python = SYSTEM_ROOT / "venv" / "bin" / "python"
    agent = f"gui/{UID}/local.macscope.managed-agent"
    recorder = "system/local.macscope.recorder"
    watchdog = "system/local.macscope.watchdog"
    only_new_python = False
    old_python = None  # 0.2.1 findet Python 3.14 nicht selbst

    def install(self, source):
        chosen = [f"MACSCOPE_PYTHON={self.old_python}"] if self.old_python and source == self.old else []
        return run("sudo", *chosen, "/bin/bash", source / "install-managed.command", "install",
                   "--user", os.environ["USER"], "--erlaube-admin", ok=False)

    def verify_services(self):
        check(pid_of(self.recorder), "Aufzeichnungsdienst läuft nicht")
        check(loaded(self.watchdog), "Wächter ist nicht geladen")

    def verify_recorder(self, state):
        check(state["reachable"] and not state["dropped_overflow"] and not state["dropped_rejected"],
              f"Aufzeichnungsdienst meldet Ausfall oder Verluste: {state}")

    def start_old(self, old):
        if self.only_new_python and not self.old_is_fixed:
            result = self.install(self.old)
            check(result.returncode != 0 and "Kein Python" in result.stdout + result.stderr,
                  f"{old} sollte ohne Python 3.11–3.13 abbrechen")
            note(f"Gegenprobe: {old} nur mit Python 3.14", "Info", "findet kein Python, wie erwartet")
            # Ausgangslage trotzdem herstellen, mit ausdrücklich gewähltem Python.
            self.old_python = FRAMEWORK / "3.14" / "bin" / "python3.14"
        result = run("sudo", "/bin/bash", self.new / "install-managed.command", "install",
                     "--user", os.environ["USER"], ok=False)
        check(result.returncode != 0 and "ist Administrator" in result.stdout + result.stderr,
              "Administrator als Ziel wurde nicht verweigert")
        note("Administrator als Ziel", "OK", "verweigert")
        super().start_old(old)

    def finish(self):
        previous = pid_of(self.agent)
        run("launchctl", "bootout", self.agent, ok=False)
        wait_for(lambda: pid_of(self.agent) not in (None, previous), "Wächter lädt den Agenten nicht nach", 90)
        note("Agent vom Benutzer entladen", "OK", "Wächter hat ihn nachgeladen")

        run("sudo", "/bin/bash", self.new / "install-managed.command", "remove")
        for target in (self.agent, self.recorder, self.watchdog):
            wait_for(lambda: not loaded(target), f"{target} noch geladen")
        check(not SYSTEM_ROOT.exists(), "Programmordner noch da")
        check(self.token() == self.token_value, "Schlüssel nach dem Entfernen verändert")
        note("Verwalteten Modus entfernt", "OK", "Daten bleiben")

        # Standardkonto ohne Anmeldung: Dienste laufen, der Agent wartet auf die Anmeldung.
        user = "macscopetest"
        run("sudo", "/usr/sbin/sysadminctl", "-addUser", user, "-password", os.urandom(12).hex(), show=False)
        result = self.install_for_standard_user(user)
        check("startet bei der nächsten Anmeldung" in result.stdout, "Hinweis auf die Anmeldung fehlt")
        wait_for(lambda: pid_of(self.recorder), "Aufzeichnungsdienst läuft nicht")
        check(loaded(self.watchdog), "Wächter ist nicht geladen")
        check(self.digest() == self.before, "Verlauf nach Neuinstallation verändert")
        note("Neuinstallation für ein Standardkonto (nicht angemeldet)", "OK", "vorhandener Verlauf übernommen")

        run("sudo", "/bin/bash", self.new / "install-managed.command", "remove", "--daten-loeschen")
        check(run("sudo", "test", "-e", SYSTEM_DATA, ok=False).returncode != 0, "Daten noch da")
        note("Entfernen mit --daten-loeschen", "OK")

    def install_for_standard_user(self, user):
        return run("sudo", "/bin/bash", self.new / "install-managed.command", "install", "--user", user)


def keep_only(version):
    """Alle anderen Python-Fassungen verstecken, die die Installer finden könnten. Gibt PATH zurück."""
    framework = FRAMEWORK / version / "bin" / f"python{version}"
    check(framework.exists(), f"{framework} fehlt")
    for other in ("3.11", "3.12", "3.13"):
        for path in (FRAMEWORK / other, pathlib.Path(f"/opt/homebrew/bin/python{other}"),
                     pathlib.Path(f"/usr/local/bin/python{other}")):
            if os.path.lexists(path):
                run("sudo", "mv", path, f"{path}.versteckt")
    directory = pathlib.Path(tempfile.mkdtemp())
    (directory / f"python{version}").symlink_to(framework)
    return f"{directory}:/usr/bin:/bin:/usr/sbin:/sbin"


def main():
    # Vor allem anderen: nie auf einem echten Mac.
    if not (sys.platform == "darwin" and os.environ.get("GITHUB_ACTIONS") == "true"
            and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"):
        raise SystemExit("Nur auf macOS-Rechnern von GitHub Actions. Hier nichts verändert.")
    parser = argparse.ArgumentParser()
    parser.add_argument("modus", choices=["unverwaltet", "verwaltet"])
    parser.add_argument("teil", choices=["update", "haenger", "rueckweg", "pythonwechsel"])
    parser.add_argument("--alt", type=pathlib.Path, required=True)
    parser.add_argument("--neu", type=pathlib.Path, required=True)
    parser.add_argument("--nur-diese-python", action="store_true")
    args = parser.parse_args()
    for path in (USER_ROOT, USER_DATA, SYSTEM_ROOT, SYSTEM_DATA):
        check(not path.exists(), f"{path} gibt es schon")
    running = f"{sys.version_info[0]}.{sys.version_info[1]}"
    mode = {"unverwaltet": Unmanaged, "verwaltet": Managed}[args.modus](args.alt.resolve(), args.neu.resolve())
    if args.nur_diese_python and args.teil != "pythonwechsel":  # dort erst nach der alten Installation
        mode.use_only(running)
        mode.only_new_python = True
    failed = False
    try:
        mode.main(args.teil)
    except Exception as error:  # noqa: BLE001 - Ergebnis soll immer in die Übersicht
        failed = True
        note("Abbruch", "FEHLER", str(error))
        for log in (USER_DATA / "logs" / "agent.log", USER_DATA / "logs" / "stderr.log",
                    pathlib.Path("/Library/Logs/MacScope-recorder.log"),
                    pathlib.Path("/Library/Logs/MacScope-watchdog.log")):
            print(f"--- {log}")
            run("sudo", "tail", "-n", "40", log, ok=False)
        run("sudo", "launchctl", "print", mode.agent, ok=False)
    title = f"{args.modus}, {args.teil}, macOS {platform.mac_ver()[0]} {platform.machine()}, Python {running}"
    table = [f"### {title}", "", "| Fall | Ergebnis | Anmerkung |", "|---|---|---|",
             *(f"| {case} | {result} | {detail} |" for case, result, detail in rows), ""]
    print("\n".join(table), flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as stream:
            stream.write("\n".join(table) + "\n")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
