# Changelog

All notable changes to this project are documented here.
Format based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.2.0] - 2026-12-11

Robustness release. Addresses [#2](https://github.com/NevilleDavids/LutrisBigPicture/issues/2)
(games that ignore SIGTERM); see "Known limitations" before closing it.

### Added
- Graceful game shutdown ladder: window-close request (`WM_DELETE_WINDOW`, same as clicking X),
  then SIGTERM to the game, then SIGTERM to `wineserver` last, then SIGKILL.
- `close_grace` config option (default 10s) for how long a game gets after the close request.
- Per-stage shutdown logging to `~/.cache/gsl/gsl.log`, so you can see how each game exited.
- `isolate_lutris_dbus` config option (default on): each Lutris launch runs under a private
  D-Bus session so an already-open Lutris GUI cannot take over the launch.
- Launch output captured to `~/.cache/gsl/launch.log`; UI crashes logged to `~/.cache/gsl/ui.log`.
- On-screen notices on the grid for failed launches and for "no gamepad with a Guide button detected".
- Preflight check before starting gamescope for missing `evdev`, `pygame` or `gamescope`.
- Optional dependency: `python-xlib` (`python3-xlib`) for the window-close request.

### Changed
- **Close game** no longer goes straight to SIGTERM/SIGKILL after 6 seconds.
- A game that exits with an error before any process is seen now returns to the grid with a
  message instead of silently bouncing back.
- Grid layout reserves more space at the bottom for notices.

### Fixed
- A game could stay frozen (SIGSTOP) if the menu process hung; the menu now times out after
  15 minutes and resumes the game.
- A frozen or orphaned game could be left behind when the supervisor received SIGTERM, SIGHUP
  or SIGINT; it now resumes and closes the game first.
- A crashing grid UI ended the session immediately; it is now retried up to three times.
- Stale button state after unplugging a controller mid-game.
- Missing Python modules caused a gamescope crash with only a traceback; now reported up front.

### Known limitations
- Games that ignore both the close request and SIGTERM are still SIGKILLed; unsaved state
  in those cases cannot be recovered.
- A game that shows a confirmation dialog on close waits at the dialog until `close_grace`
  expires, then receives SIGTERM.
- Window-close requests depend on the game's windows exposing `_NET_WM_PID` and
  `WM_DELETE_WINDOW`; not yet verified against Wine/Proton windows inside gamescope.
- Private D-Bus isolation not yet verified against all Lutris versions.

## [0.1.0] - 2026-12-05

Initial release.

### Added
- Single-file launcher running under gamescope: long-lived supervisor plus short-lived pygame UI,
  so nothing renders or polls while a game is running.
- Controller-driven game grid with cached thumbnails and keyboard fallback.
- Guide/PS button (`BTN_MODE`) detection via evdev, with a Select+Start fallback, and
  kernel-side event filtering (`EVIOCSMASK`) so stick motion never wakes the supervisor.
- In-game menu (Resume / Close game / Quit launcher) that pauses the game while open
  (`pause_on_menu`).
- Lutris integration: installed games and cover art read from `pga.db` (read-only, native and
  Flatpak paths), launched through `lutris lutris:rungameid/<id>`.
- Per-launch environment token to track and stop an entire game process tree, including
  Wine/Proton children.
- Non-Lutris games via `gsl add` / `games.json`.
- Single-instance control socket, `gsl open <lutris: url | id>` and `gsl handler` to route
  `lutris:` links through the launcher.
- Configuration via `~/.config/gsl/config.json`.

[0.2.0]: https://github.com/NevilleDavids/LutrisBigPicture/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/NevilleDavids/LutrisBigPicture/releases/tag/v0.1.0
