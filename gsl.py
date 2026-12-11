#!/usr/bin/env python3
"""gsl - tiny gamescope launcher: controller UI, Guide/PS-button overlay, Lutris-backed.

  gsl                       start a gamescope session showing the game grid
  gsl open lutris:rungameid/12   run a Lutris game (joins a running session, or starts one)
  gsl add NAME CMD [ARGS]   add a non-Lutris game
  gsl handler               route lutris: links / shortcuts through gsl
  gsl list                  print detected games

Design: the supervisor (`session`) is the only long-lived process. It sleeps in select()
on the gamepad's key events. The UI (pygame) only exists as short-lived child processes
while the grid or the Guide menu is on screen, so nothing renders while you play.
"""
import hashlib, importlib.util, json, os, re, secrets, shutil, selectors, shlex, signal, socket, sqlite3, subprocess, sys, time
from pathlib import Path

HOME = Path.home()
CFG = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "gsl"
CACHE = Path(os.environ.get("XDG_CACHE_HOME", HOME / ".cache")) / "gsl"
SOCK = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "gsl.sock"
SELF = os.path.abspath(__file__)
DN = subprocess.DEVNULL

DEFAULTS = {
    "gamescope_args": ["-f"],              # e.g. ["-W","2560","-H","1440","-r","144","-f"]
    "lutris": ["lutris"],                  # flatpak: ["flatpak","run","net.lutris.Lutris"]
    "lutris_data": None,                   # auto-detected (native + flatpak)
    "pause_on_menu": True,                 # SIGSTOP the game while the Guide menu is open
    "close_grace": 10,                     # seconds the game gets after a window-close request
    "isolate_lutris_dbus": True,           # private D-Bus per launch so a desktop Lutris can't hijack it
    "hotkey": "BTN_MODE",                  # Guide / PS button
    "combo": ["BTN_SELECT", "BTN_START"],  # fallback for pads with no Guide button ([] to disable)
}


def cfg():
    c = dict(DEFAULTS)
    try:
        c.update(json.loads((CFG / "config.json").read_text()))
    except (OSError, ValueError):
        pass
    return c


def lcmd(c):
    return shlex.split(c["lutris"]) if isinstance(c["lutris"], str) else list(c["lutris"])


# ----------------------------------------------------------------------------- games
def lutris_paths(c):
    cands = [Path(c["lutris_data"])] if c["lutris_data"] else [
        HOME / ".local/share/lutris", HOME / ".var/app/net.lutris.Lutris/data/lutris"]
    data = next((p for p in cands if (p / "pga.db").exists()), cands[0])
    covers = [data / "coverart", HOME / ".cache/lutris/coverart",
              HOME / ".var/app/net.lutris.Lutris/cache/lutris/coverart"]
    return data / "pga.db", covers


def all_games():
    c = cfg()
    db, _ = lutris_paths(c)
    out = []
    if db.exists():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            for i, n, s, lp in con.execute("select id,name,slug,lastplayed from games where installed=1"):
                out.append({"name": n, "slug": s, "id": i, "last": lp or 0, "src": "lutris",
                            "cmd": lcmd(c) + [f"lutris:rungameid/{i}"]})
            con.close()
        except sqlite3.Error:
            pass
    try:
        for g in json.loads((CFG / "games.json").read_text()):
            g["cmd"] = shlex.split(g["cmd"]) if isinstance(g["cmd"], str) else g["cmd"]
            out.append(g)
    except (OSError, ValueError, KeyError):
        pass
    out.sort(key=lambda g: (-(g.get("last") or 0), g["name"].lower()))
    return out


def cover(g):
    if g.get("cover") and os.path.exists(g["cover"]):
        return g["cover"]
    if g.get("slug"):
        for d in lutris_paths(cfg())[1]:
            for ext in ("jpg", "png", "webp"):
                p = d / f"{g['slug']}.{ext}"
                if p.exists():
                    return str(p)
    return None


def resolve(arg):
    url = arg if arg.startswith("lutris:") else f"lutris:rungameid/{arg}"
    key = url.split("/", 1)[-1]
    for g in all_games():
        if str(g.get("id")) == key or g.get("slug") == key:
            return g
    return {"name": key, "src": "lutris", "cmd": lcmd(cfg()) + [url]}


# ----------------------------------------------------------------------------- process control
def game_pids(token, wrapper=False):
    """Everything that inherited our per-launch token (works for wine/proton trees too)."""
    tag, me, out = b"GSL_TOKEN=" + token.encode(), os.getpid(), []
    for d in os.listdir("/proc"):
        if not d.isdigit() or int(d) == me:
            continue
        try:
            hit = tag in Path(f"/proc/{d}/environ").read_bytes()
            if not hit and wrapper:  # Lutris handed the launch to an already-running instance
                hit = b"lutris-wrapper" in Path(f"/proc/{d}/cmdline").read_bytes()
        except OSError:
            continue
        if hit:
            out.append(int(d))
    return out


def signal_all(pids, sig):
    for p in pids:
        try:
            os.kill(p, sig)
        except OSError:
            pass


def comm(pid):
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def request_close(pids):
    """Send WM_DELETE_WINDOW to the game's windows (what clicking X does). Needs python-xlib;
    returns False if unavailable or nothing accepted it, so the caller falls through to signals."""
    try:
        from Xlib import X, display
        from Xlib.protocol import event
    except ImportError:
        return False
    sent = False
    try:
        d = display.Display()
        pid_atom, proto, delete = (d.intern_atom(n) for n in ("_NET_WM_PID", "WM_PROTOCOLS", "WM_DELETE_WINDOW"))
        for w in d.screen().root.query_tree().children:
            try:
                p = w.get_full_property(pid_atom, X.AnyPropertyType)
                if p and p.value[0] in pids and delete in (w.get_wm_protocols() or []):
                    w.send_event(event.ClientMessage(window=w, client_type=proto,
                                                     data=(32, [delete, X.CurrentTime, 0, 0, 0])))
                    sent = True
            except Exception:
                continue
        d.flush(); d.close()
    except Exception:
        return False
    return sent


def log(msg):
    try:
        CACHE.mkdir(parents=True, exist_ok=True)
        with open(CACHE / "gsl.log", "a") as f:
            f.write(f"{time.strftime('%F %T')} {msg}\n")
    except OSError:
        pass


def close_game(token, wrapper, grace):
    """Escalating shutdown: window-close request -> SIGTERM game -> SIGTERM wineserver -> SIGKILL.
    Each stage is logged to ~/.cache/gsl/gsl.log so you can see how a given game actually exited."""
    live = lambda: game_pids(token, wrapper)
    t0 = time.time()

    def wait(sec, only_wineserver=False):
        end = time.time() + sec
        while time.time() < end:
            ps = live()
            if not ps or (only_wineserver and all(comm(p) == "wineserver" for p in ps)):
                return True
            time.sleep(0.3)
        return False

    if request_close(set(live())):
        log("close: window-close request sent")
        if wait(grace):
            log(f"close: exited cleanly after {time.time() - t0:.1f}s")
            return
        log(f"close: still running after {grace}s")
    else:
        log("close: no window accepted a close request (python-xlib missing, or no WM_DELETE_WINDOW)")
    log("close: SIGTERM to game processes")
    signal_all([p for p in live() if comm(p) != "wineserver"], signal.SIGTERM)
    wait(6, only_wineserver=True)          # let the game flush before the prefix goes away
    log("close: SIGTERM to wineserver / stragglers")
    signal_all(live(), signal.SIGTERM)
    if wait(5):
        log(f"close: exited after SIGTERM ({time.time() - t0:.1f}s)")
    else:
        log("close: SIGKILL (game ignored SIGTERM)")
        signal_all(live(), signal.SIGKILL)


def only_keys(fd):
    """EVIOCSMASK: ask the kernel to deliver only EV_SYN/EV_KEY to this fd, so stick/trigger
    motion never wakes us while a game is running. Best effort (kernel >= 4.4)."""
    try:
        import ctypes, fcntl, struct
        buf = ctypes.create_string_buffer(8)
        buf.raw = struct.pack("<Q", 0b11)  # event types: EV_SYN | EV_KEY
        fcntl.ioctl(fd, 0x40104593, struct.pack("=IIQ", 0, 8, ctypes.addressof(buf)))
    except Exception:
        pass


# ----------------------------------------------------------------------------- supervisor
def session(arg=None):
    from evdev import InputDevice, ecodes as ec, list_devices
    c = cfg()
    hot = getattr(ec, c["hotkey"])
    combo = {getattr(ec, k) for k in c["combo"]}
    sel, devs, held, stamp = selectors.DefaultSelector(), {}, set(), [None]

    SOCK.unlink(missing_ok=True)
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(str(SOCK)); srv.listen(4); srv.setblocking(False)
    sel.register(srv, selectors.EVENT_READ, srv)

    def scan():
        stamp[0] = os.stat("/dev/input").st_mtime
        for p in list_devices():
            if p in devs:
                continue
            try:
                d = InputDevice(p)
                keys = set(d.capabilities().get(ec.EV_KEY, []))
            except OSError:
                continue
            if hot in keys or (combo and combo <= keys):
                only_keys(d.fd)
                devs[p] = d
                sel.register(d, selectors.EVENT_READ, d)
            else:
                d.close()

    def poll(timeout):
        if os.stat("/dev/input").st_mtime != stamp[0]:
            scan()
        out = []
        for key, _ in sel.select(max(0, timeout)):
            o = key.data
            if o is srv:
                try:
                    conn, _ = srv.accept(); conn.settimeout(1)
                    msg = conn.recv(512).decode().strip(); conn.close()
                    if msg.startswith("launch "):
                        out.append(("launch", msg[7:]))
                except OSError:
                    pass
                continue
            try:
                for ev in o.read():
                    if ev.type != ec.EV_KEY or ev.value == 2:
                        continue
                    if ev.value == 0:
                        held.discard(ev.code); continue
                    held.add(ev.code)
                    if ev.code == hot or (combo and ev.code in combo and combo <= held):
                        out.append(("hotkey", ev.timestamp()))
            except BlockingIOError:
                pass
            except OSError:  # unplugged
                sel.unregister(o); devs.pop(o.path, None); o.close(); held.clear()
        return out

    active = {"token": None, "wrap": False}

    def ui(*a):
        r = subprocess.run([sys.executable, SELF, "ui", *a], capture_output=True, text=True)
        if r.returncode:
            CACHE.mkdir(parents=True, exist_ok=True)
            with open(CACHE / "ui.log", "a") as f:
                f.write(f"--- {time.ctime()} ui {a[:1]} rc={r.returncode}\n{r.stderr}\n")
            sys.stderr.write(r.stderr)
        return r.returncode, (r.stdout.strip().splitlines() or [""])[-1]

    def overlay(game, token, wrap):
        pause = c["pause_on_menu"]
        if pause:
            signal_all(game_pids(token, wrap), signal.SIGSTOP)
        try:
            r = subprocess.run([sys.executable, SELF, "ui", "menu", game["name"]],
                               capture_output=True, text=True, timeout=900)
            out = r.stdout.split()
        except subprocess.TimeoutExpired:  # hung menu: never leave the game frozen
            out = []
        finally:
            if pause:
                signal_all(game_pids(token, wrap), signal.SIGCONT)
        return out[-1] if out else "resume"

    def play(game):
        token, wrap = secrets.token_hex(8), game.get("src") == "lutris"
        env = dict(os.environ, GSL_INSIDE="1", GSL_TOKEN=token)
        cmd = list(game["cmd"])
        if wrap and c["isolate_lutris_dbus"] and shutil.which("dbus-run-session"):
            cmd = ["dbus-run-session", "--"] + cmd  # private bus: no hand-off to a desktop Lutris
        CACHE.mkdir(parents=True, exist_ok=True)
        logp = CACHE / "launch.log"
        log = open(logp, "wb")
        log.write(f"{time.ctime()}: {shlex.join(cmd)}\n".encode()); log.flush()
        active.update(token=token, wrap=wrap)
        t0, seen, nxt, due, notice = time.time(), False, None, 0, None
        root = subprocess.Popen(cmd, env=env, start_new_session=True,
                                stdin=DN, stdout=log, stderr=subprocess.STDOUT)
        log.close()
        while True:
            for kind, v in poll(due - time.time()):
                if kind == "launch":
                    nxt = v
                elif kind == "hotkey" and v >= t0:  # ignore presses made before this launch
                    r = overlay(game, token, wrap)
                    if r != "resume":
                        close_game(token, wrap, c["close_grace"])
                        active["token"] = None
                        return nxt, r == "quit", None
            if time.time() < due:
                continue
            due = time.time() + 3
            pids = game_pids(token, wrap)
            seen = seen or bool(pids)
            rc = root.poll()
            if rc is not None and not pids:
                if seen:
                    break
                if rc:
                    notice = f"'{game['name']}' failed to start (exit {rc}). Log: {logp}"
                    break
                if time.time() - t0 > 25:
                    notice = f"'{game['name']}' did not start. Log: {logp}"
                    break
        active["token"] = None
        return nxt, False, notice

    def cleanup():  # supervisor is going away: never leave a frozen or orphaned game behind
        if active["token"]:
            signal_all(game_pids(active["token"], active["wrap"]), signal.SIGCONT)
            close_game(active["token"], active["wrap"], 3)

    for sg in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sg, lambda *_: sys.exit(0))  # let the finally blocks run
    scan()
    notice = None if devs else "No gamepad with a Guide button detected - the in-game menu is unavailable until one connects"
    try:
        pend = resolve(arg) if arg else None
        while True:
            for kind, v in poll(0):
                if kind == "launch":
                    pend = resolve(v)
            if not pend:
                for _ in range(3):  # tolerate a crashing UI, but not forever
                    rc, line = ui("home", *([notice] if notice else []))
                    if not rc:
                        break
                    time.sleep(1)
                else:
                    break
                if not line:
                    break
                pend, notice = json.loads(line), None
            nxt, quit_, notice = play(pend)
            if quit_:
                break
            pend = resolve(nxt) if nxt else None
    finally:
        cleanup()
        SOCK.unlink(missing_ok=True)


# ----------------------------------------------------------------------------- UI (short-lived)
def run_ui(mode, args):
    os.environ["SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS"] = "1"
    os.environ["PYGAME_HIDE_SUPPORT_PROMPT"] = "1"
    import pygame
    from pygame._sdl2 import controller as pc
    pygame.display.init(); pygame.font.init(); pc.init()  # no audio, no mixer
    scr = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
    pygame.mouse.set_visible(False)
    W, H = scr.get_size()
    k = H / 1080
    F = {n: pygame.font.Font(None, int(n * k)) for n in (30, 34, 46, 72, 80)}
    BG, FG, DIM, ACC = (14, 16, 22), (235, 235, 240), (140, 145, 160), (90, 160, 255)
    pads = [pc.Controller(i) for i in range(pc.get_count()) if pc.is_controller(i)]
    axes = {}

    def action(e):
        if e.type == pygame.KEYDOWN:
            return {pygame.K_UP: "up", pygame.K_DOWN: "down", pygame.K_LEFT: "left",
                    pygame.K_RIGHT: "right", pygame.K_RETURN: "ok", pygame.K_ESCAPE: "back",
                    pygame.K_F5: "refresh", pygame.K_TAB: "start"}.get(e.key)
        if e.type == pygame.CONTROLLERBUTTONDOWN:
            return {pygame.CONTROLLER_BUTTON_DPAD_UP: "up", pygame.CONTROLLER_BUTTON_DPAD_DOWN: "down",
                    pygame.CONTROLLER_BUTTON_DPAD_LEFT: "left", pygame.CONTROLLER_BUTTON_DPAD_RIGHT: "right",
                    pygame.CONTROLLER_BUTTON_A: "ok", pygame.CONTROLLER_BUTTON_B: "back",
                    pygame.CONTROLLER_BUTTON_GUIDE: "back", pygame.CONTROLLER_BUTTON_Y: "refresh",
                    pygame.CONTROLLER_BUTTON_START: "start"}.get(e.button)
        if e.type == pygame.CONTROLLERAXISMOTION and e.axis in (pygame.CONTROLLER_AXIS_LEFTX,
                                                                pygame.CONTROLLER_AXIS_LEFTY):
            names = ("left", "right") if e.axis == pygame.CONTROLLER_AXIS_LEFTX else ("up", "down")
            v = 0 if abs(e.value) < 16000 else (1 if e.value > 0 else -1)
            if axes.get(e.axis, 0) != v:
                axes[e.axis] = v
                if v:
                    return names[v > 0]

    def get_action():  # blocks: zero CPU while idle
        while True:
            e = pygame.event.wait()
            if e.type == pygame.QUIT:
                return "back"
            if e.type == pygame.CONTROLLERDEVICEADDED and pc.is_controller(e.device_index):
                pads.append(pc.Controller(e.device_index))
            a = action(e)
            if a:
                return a

    def fit(f, s, w):
        if f.size(s)[0] <= w:
            return s
        while len(s) > 1 and f.size(s + "...")[0] > w:
            s = s[:-1]
        return s + "..."

    def pick(title, opts):
        i = 0
        while True:
            scr.fill(BG)
            t = F[80].render(fit(F[80], title, W - 100), True, FG)
            scr.blit(t, ((W - t.get_width()) // 2, int(H * .2)))
            for n, o in enumerate(opts):
                r = pygame.Rect(0, 0, int(700 * k), int(90 * k))
                r.center = (W // 2, int(H * .45) + n * int(110 * k))
                pygame.draw.rect(scr, ACC if n == i else (30, 34, 44), r, border_radius=int(14 * k))
                s = F[46].render(o, True, (10, 12, 16) if n == i else FG)
                scr.blit(s, s.get_rect(center=r.center))
            pygame.display.flip()
            a = get_action()
            if a == "up": i = (i - 1) % len(opts)
            elif a == "down": i = (i + 1) % len(opts)
            elif a == "ok": return i
            elif a == "back": return None

    thumbs = {}

    def thumb(g, tw, th):
        key = g["name"]
        if key not in thumbs:
            s, p = None, cover(g)
            if p:
                tp = CACHE / "thumbs" / (hashlib.md5(f"{p}{tw}x{th}".encode()).hexdigest() + ".png")
                try:
                    if tp.exists():
                        s = pygame.image.load(str(tp)).convert()
                    else:
                        s = pygame.transform.smoothscale(pygame.image.load(p).convert(), (tw, th))
                        tp.parent.mkdir(parents=True, exist_ok=True)
                        pygame.image.save(s, str(tp))
                except Exception:
                    s = None
            thumbs[key] = s
        return thumbs[key]

    def home(notice=None):
        games, sel, top = all_games(), 0, 0
        tw, th, gap = int(210 * k), int(315 * k), int(36 * k)
        head, foot = int(130 * k), int(130 * k)
        cols = max(1, (W - gap) // (tw + gap))
        rows = max(1, (H - head - foot) // (th + gap))
        x0 = (W - (cols * (tw + gap) - gap)) // 2
        while True:
            n = len(games)
            top = min(max(top, sel // cols - rows + 1), sel // cols)
            scr.fill(BG)
            scr.blit(F[72].render("Games", True, FG), (x0, int(30 * k)))
            if not n:
                msg = F[46].render("No games found - install some in Lutris, or: gsl add NAME COMMAND", True, DIM)
                scr.blit(msg, msg.get_rect(center=(W // 2, H // 2)))
            for i in range(top * cols, min(n, (top + rows) * cols)):
                g = games[i]
                x, y = x0 + (i % cols) * (tw + gap), head + (i // cols - top) * (th + gap)
                t = thumb(g, tw, th)
                if t:
                    scr.blit(t, (x, y))
                else:
                    h = hashlib.md5(g["name"].encode()).digest()
                    pygame.draw.rect(scr, (40 + h[0] % 80, 40 + h[1] % 80, 60 + h[2] % 80), (x, y, tw, th))
                    lab = F[34].render(fit(F[34], g["name"], tw - 20), True, FG)
                    scr.blit(lab, lab.get_rect(center=(x + tw // 2, y + th // 2)))
                if i == sel:
                    pygame.draw.rect(scr, ACC, (x - 6, y - 6, tw + 12, th + 12), 6)
            if n:
                nm = F[46].render(fit(F[46], games[sel]["name"], W // 2), True, FG)
                scr.blit(nm, (W - x0 - nm.get_width(), int(48 * k)))
            if notice:
                scr.blit(F[30].render(fit(F[30], notice, W - 2 * x0), True, (255, 170, 90)), (x0, H - int(110 * k)))
            hint = F[30].render("A  Launch      Y  Rescan      Start  Menu", True, DIM)
            scr.blit(hint, (x0, H - int(60 * k)))
            pygame.display.flip()
            a = get_action()
            if a == "left": sel = max(0, sel - 1)
            elif a == "right": sel = min(n - 1, sel + 1) if n else 0
            elif a == "up": sel = max(0, sel - cols)
            elif a == "down": sel = min(n - 1, sel + cols) if n else 0
            elif a == "refresh": games, sel = all_games(), 0
            elif a == "ok" and n: return games[sel]
            elif a == "start" and pick("Launcher", ["Back", "Quit launcher"]) == 1: return None

    if mode == "home":
        g = home(args[0] if args else None)
        print(json.dumps(g) if g else "")
    else:
        i = pick(args[0] if args else "Game", ["Resume", "Close game", "Quit launcher"])
        print(["resume", "close", "quit"][i] if i is not None else "resume")
    sys.stdout.flush()
    pygame.quit()


# ----------------------------------------------------------------------------- CLI
def cmd_open(arg=None):
    try:  # a session is already running: hand the request to it
        s = socket.socket(socket.AF_UNIX); s.connect(str(SOCK))
        if arg:
            s.sendall(f"launch {arg}\n".encode())
        return
    except OSError:
        pass
    missing = [m for m in ("evdev", "pygame") if importlib.util.find_spec(m) is None]
    if missing:
        sys.exit(f"gsl: missing Python modules: {', '.join(missing)} "
                 "(Ubuntu: sudo apt install python3-evdev python3-pygame)")
    if not shutil.which("gamescope"):
        sys.exit("gsl: gamescope not found in PATH")
    os.execvp("gamescope", ["gamescope", *cfg()["gamescope_args"], "--",
                            sys.executable, SELF, "session", *([arg] if arg else [])])


def cmd_add(a):
    if len(a) < 2:
        sys.exit("usage: gsl add NAME COMMAND [ARGS...]")
    p = CFG / "games.json"
    CFG.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        data = []
    data.append({"name": a[0], "cmd": a[1:]})  # optional extra key: "cover": "/path/img.jpg"
    p.write_text(json.dumps(data, indent=2))
    print(f"added {a[0]!r} -> {p}")


def cmd_handler():
    d = HOME / ".local/share/applications"
    d.mkdir(parents=True, exist_ok=True)
    (d / "gsl-lutris.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=gsl (Lutris link handler)\n"
        f"Exec={sys.executable} {SELF} open %u\nMimeType=x-scheme-handler/lutris;\nNoDisplay=true\n")
    subprocess.run(["xdg-mime", "default", "gsl-lutris.desktop", "x-scheme-handler/lutris"])
    print("lutris: links now open through gsl. Undo: xdg-mime default net.lutris.Lutris.desktop x-scheme-handler/lutris")


def main():
    a = sys.argv[1:]
    cmd = a[0] if a else "open"
    if cmd == "ui": run_ui(a[1], a[2:])
    elif cmd == "session": session(a[1] if len(a) > 1 else None)
    elif cmd == "open": cmd_open(a[1] if len(a) > 1 else None)
    elif cmd == "add": cmd_add(a[1:])
    elif cmd == "handler": cmd_handler()
    elif cmd == "list":
        for g in all_games():
            print(f"{g.get('id', '-'):>5}  {g['name']}")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
