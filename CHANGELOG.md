# Changelog

All notable changes to MacScope (called tidemark until 0.2.1). Versions follow [Semantic Versioning](https://semver.org/);
releases are tagged on `main` (gitflow).

## [0.2.4] — 2027-01-02

More robust detection of newly installed apps. Update from 0.2.1 or later by
running the installer of the new tag again; the timeline and the access token
are kept.

### Changed
- Detection of newly installed apps: from binary app information the agent reads
  only the name and the bundle ID. App information larger than 1 MB (before:
  10 MB) or with its own declarations in the DOCTYPE is not read; the app is
  then reported with its file name.

## [0.2.3] — 2026-12-31

More reliable recording. Update from 0.2.1 or 0.2.2 by running the installer of
the new tag again; the timeline and the access token are kept.

### Added
- Managed mode: the dashboard and `/api/status` show when the recorder service
  is unreachable, how many events are waiting in the agent's memory and how many
  were lost since the agent started (#49).

### Fixed
- Managed mode: events reported at the same moment after a recorder outage could
  store one buffered event twice and lose another.
- Managed mode: an event or command is no longer stored twice when the recorder
  saved it but its answer was lost (#47). Exception: the recorder restarts
  between saving and the repeated request.
- Managed mode: text fields longer than 1000 characters are shortened before
  they are sent to the recorder. Before, a very long one could keep later events
  from being stored until the agent restarted.
- Detection of newly installed apps: an app whose information cannot be read no
  longer keeps other new apps from being reported.
- The agent reads app information and writes its heartbeat only without waiting,
  and ignores app information that is not a regular file or larger than 10 MB.
  The log names each app whose information could not be read.

## [0.2.2] — 2026-12-29

Safer updates and more visible protection of the stored data. Update by running
the installer of the new tag again; the timeline and the access token are kept.
This also repairs a 0.2.1 whose update stopped with `Bootstrap failed: 5`. Going
back to 0.2.1 can need a second installer run (README, "Updating").

### Added
- Both installers exclude the data directory (timeline and access token) from
  Time Machine on every install and update; if that fails, the installation
  continues with a hint. `diagnose` reports the state. Existing backups are not
  changed.
- FileVault status (on, off, unknown) in `diagnose` and `/api/status`; the
  dashboard warns while FileVault is off.
- The managed installer also finds Python 3.14 when no older supported version
  is installed.
- CI update test on disposable macOS machines: 0.2.1 to 0.2.2, repeated
  installs, a hung agent during the update, Python 3.14 only, a removed Python,
  and back to 0.2.1.

### Changed
- Project and GitHub repository renamed from `tidemark` to `macscope`
  (github.com/rene404/macscope; old URLs redirect). Names already used on
  installed Macs (SSH tunnel key, sshd drop-in, capture-probe bundle ID and
  log files) are unchanged for now.
- Screen Sharing detection is named for what it proves: the dashboard and the
  timeline say "TCP-Verbindung zur Bildschirmfreigabe" instead of "verbunden",
  because an established connection is not a confirmed login. Event names
  (`viewer.opened`, `viewer.closed`) are unchanged; older entries stay readable.

### Fixed
- Installer and autostart: an update no longer fails with `Bootstrap failed: 5`
  and leaves the agent stopped. The installers now wait until launchd has
  unloaded the old service, and retry if loading the new one fails.
- Both installers rebuild the Python environment if the Python it was created
  with has been removed (for example 3.13 replaced by 3.14). Before, the update
  stopped with an error.
- The agent no longer does a DNS lookup at start. Without a DNS answer the
  dashboard stayed unreachable for more than 30 seconds, and the watchdog could
  restart the agent in the meantime.

## [0.2.1] — 2026-12-13

Bug fixes from a code review, before rolling out to further Macs. Update both
agent and recorder (re-run the installer); the summary fix also applies to
events recorded with 0.2.0.

### Fixed
- Daily summary: idle no longer blocks counting after screen lock, sleep, a
  session switch or a recording pause. The agent resets idle detection on these
  transitions without reporting `user.active`; the summary now ends idle there
  too (also for events already stored).
- Daily summary: events whose `details` is not an object are read as empty
  details instead of aborting the summary.
- Recorder: rejects events whose `details` is not an object or whose `app` is
  malformed, unknown command statuses and invalid status transitions
  (finished commands can no longer change). The agent omits `details` instead
  of sending `null`; `null` is still accepted from older agents. A buffered
  event the recorder rejects is dropped with a warning instead of blocking the
  buffer.

### Documentation
- README: hardening section (transport encryption overview, SSH without
  password login, tunnel-only key, Screen Sharing without VNC password,
  Tailscale ACL / Tailnet Lock, viewer Mac).
- Code signing / roadmap: persistent content capture entitlement for VNC apps
  as an option for phase B.
- Validation protocol points to the CI as current evidence; roadmap shows the
  0.2.0 acceptance.

## [0.2.0] — 2026-12-04

First release intended to replace TeamViewer (phase 0 + A). Accepted on real
hardware: phase 0 ([#7](https://github.com/rene404/macscope/issues/7)),
managed mode ([#8](https://github.com/rene404/macscope/issues/8), [docs](docs/VERWALTETER-MODUS.md)),
phase A ([#9](https://github.com/rene404/macscope/issues/9), [docs](docs/VIEWER-NAHT.md)),
pinned dependencies ([#10](https://github.com/rene404/macscope/issues/10)).

### Added
- **Managed mode**: root-owned `managed.json` with ownership/permission checks
  (agent refuses to start if unsafe), no pause/quit in the menu bar, settings only
  from the file, exit code 75 → restart by launchd, system-wide LaunchAgent.
- **Root watchdog** (LaunchDaemon, every 30 s): reloads or restarts the agent in
  the target user's session.
- `install-managed.command` to install / remove managed mode; refuses admin
  accounts as targets and removes an old per-user autostart.
- **Live screen (viewer seam, phase A)**: `GET /api/viewer`, `POST /api/viewer/session`,
  Apple Screen Sharing backend (`vnc://<tailscale-name>`), "Live-Bild" panel in
  the dashboard, `viewer.requested` / `viewer.refused` events (logged even while
  paused), `viewer_host` setting / `--viewer-host`.
- **Recorder service** (managed mode): root LaunchDaemon `local.macscope.recorder`
  owns database and access key (`/Library/Application Support/MacScope-Data`, 0700);
  the agent talks to it over a Unix socket with peer-credential checks and a fixed
  operation list without delete; events are buffered during short outages.
- **Heartbeat for the watchdog**: agent writes a heartbeat every 10 s; the watchdog
  restarts it after two consecutive stale checks (> 120 s), so waking from sleep
  does not trigger a restart.
- Log rotation for agent (1 MB, 3 generations) and watchdog (newsyslog).
- Detection of actual Screen Sharing connections (port 5900) as `viewer.opened` /
  `viewer.closed` with peer and duration; dashboard shows "Gerade verbunden".
- **Embedded viewer, layer 2**: minimal WebSocket, stream protocol v0
  (frames, cursor, pointer/wheel/key input), checked relay with mode lock, size
  and rate limits; one-time session IDs; demo source uses the embedded viewer
  (Apple Screen Sharing stays external).
- **Idle detection**: periods without mouse, keyboard or trackpad input
  (`user.idle` / `user.active`, threshold `--idle-minutes` / `idle_minutes`,
  default 5); sleep, a locked screen and switching to another account do not
  count as idle.
- **Screen lock detection**: `screen.locked` / `screen.unlocked` with duration,
  read from the session dictionary (`CGSSessionScreenIsLocked`); distributed
  notifications only trigger an immediate check. The dashboard shows
  "Bildschirm gesperrt seit …".
- **Remote access tools and new apps**: a built-in list of remote access tools
  (bundle ID and name match) raises `security.remote_tool` when one is launched,
  already running at agent start or installed; the dashboard shows a warning
  while one is running. New `.app` bundles in `/Applications` and
  `~/Applications` are recorded as `app.installed`, including apps added while
  the agent was not running. Nothing is blocked or removed.
- Dashboard headline shows the device name.
- **Daily usage summary** ([#34](https://github.com/rene404/macscope/issues/34)):
  foreground time per app per day from stored events, cut at idle, sleep,
  screen lock, other accounts and paused recording; gaps (agent stopped,
  unclean restart, paused) are shown instead of estimated. Dashboard panel
  "Nutzung" with day and week view, `GET /api/summary`; in managed mode the
  recorder computes it (read-only operation `summary`). The agent marks the
  frontmost app in `app.observed`.
- `--port` for `install.command`, `start.command` and `autostart.py install`; the
  autostart writes the port into the LaunchAgent (unmanaged mode).
- `tools/capture-probe`: Swift test tool for phase-B risks (screen-recording
  permission prompts, responsible process, signing).
- CI on GitHub Actions: tests on macOS (Python 3.11 / 3.13), package install with
  PyObjC, Swift build, browser test (Playwright).
- Docs: managed mode, viewer seam, code-signing decision, phase-0 acceptance checklist.

### Changed
- Remote access via **Tailscale** instead of home network only.
- README rewritten in English; installation via `git clone`.
- Dashboard shows the agent version from `/api/status` instead of a fixed string.
- PyObjC versions pinned via `constraints.txt` (core and Cocoa 12.2.2); installer
  and CI install with constraints, CI runs `pip check`.

### Fixed
- Event filter "App gestartet" was missing due to a broken `<option>` tag.
- A failed start without a terminal (e.g. port already in use) exited silently; the
  error is now printed to stderr and a busy port is named.
- Browser smoke test was never runnable (CSP blocked Playwright's `wait_for_function`);
  race when loading older events.

## [0.1.0] — 2026-11-26

Initial prototype (MacScope): AppKit timeline, running apps, confirmed remote
quit for Firefox, loopback dashboard with access token, optional LaunchAgent.
