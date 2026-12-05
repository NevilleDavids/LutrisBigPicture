# LutrisBigPicture
This project aims to create a 'Steam Big Picture' like application that uses Lutris as the driver for the metadata, launching etc.

# Technical description
**gsl** is a single-file Python launcher that runs under gamescope. It is controller-driven, uses Lutris to run games and provides an overlay.
**Architecture**
- **Entry (`gsl`):** if a session socket exists, it sends a launch request to it. Otherwise it `exec`s `gamescope -- python gsl.py session`.
- **Supervisor:** the only long-lived process. It is gamescope's main client, doesn't load pygame, and sleeps in `select()`.
- **UI:** a short-lived pygame process, spawned for the game grid or the Guide menu. It prints its result to stdout and exits, so it uses nothing while you play.

**Input**
- **Guide detection:** it reads `/dev/input/event*` directly through evdev, so focus doesn't matter. It watches `BTN_MODE`, with Select+Start as a fallback.
- **UI input:** SDL's controller API, with keyboard fallback.

**Games**
- **Sources:** it reads Lutris's `pga.db` read-only, plus `~/.config/gsl/games.json` for non-Lutris games.
- **Launch:** it runs `lutris lutris:rungameid/<id>` with a random env token.
- **Tracking:** it finds the game's processes by scanning `/proc/*/environ` for that token every 3 seconds. Wine and Proton children inherit it.

**Overlay**
1. Guide press: the game is paused with SIGSTOP.
2. A fullscreen menu opens with Resume, Close game and Quit launcher.
3. The game is resumed with SIGCONT.
4. Close sends SIGTERM, then SIGKILL after 6 seconds.

**Performance**
- **While gaming:** no rendering, only button-event and 3-second timer wakeups.
- **Menu and grid:** event-driven (no polling), with cached thumbnails thus requires a restart for new games.

**Limits**
- **Overlay focus:** it relies on gamescope focusing the newest window, which is untested on real hardware.
- **Lutris GUI:** an already-open Lutris GUI intercepts launches.
- **Pausing:** SIGSTOP can break online games, so set `pause_on_menu` to `false` for those.

# Install Instructions

Step 1 - Run the following dependencies.
sudo apt install python3-evdev python3-pygame
