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
import hashlib, json, os, re, secrets, selectors, shlex, signal, socket, sqlite3, subprocess, sys, time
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


def kill_game(token, wrapper):
    for sig, grace in ((signal.SIGTERM, 6), (signal.SIGKILL, 0)):
        signal_all(game_pids(token, wrapper), sig)
        end = time.time() + grace
        while time.time() < end and game_pids(token, wrapper):
            time.sleep(0.3)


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
                sel.unregister(o); devs.pop(o.path, None); o.close()
        return out

    def ui(*a):
        r = subprocess.run([sys.executable, SELF, "ui", *a], capture_output=True, text=True)
        if r.returncode:
            sys.stderr.write(r.stderr)
        return r.returncode, (r.stdout.strip().splitlines() or [""])[-1]

    def overlay(game, token, wrap):
        pause = c["pause_on_menu"]
        if pause:
            signal_all(game_pids(token, wrap), signal.SIGSTOP)
        try:
            _, out = ui("menu", game["name"])
        finally:
            if pause:
                signal_all(game_pids(token, wrap), signal.SIGCONT)
        return out or "resume"

    def play(game):
        token, wrap = secrets.token_hex(8), game.get("src") == "lutris"
        env = dict(os.environ, GSL_INSIDE="1", GSL_TOKEN=token)
        t0, seen, nxt, due = time.time(), False, None, 0
        root = subprocess.Popen(game["cmd"], env=env, start_new_session=True,
                                stdin=DN, stdout=DN, stderr=DN)
        while True:
            for kind, v in poll(due - time.time()):
                if kind == "launch":
                    nxt = v
                elif kind == "hotkey" and v >= t0:  # ignore presses made before this launch
                    r = overlay(game, token, wrap)
                    if r != "resume":
                        kill_game(token, wrap)
                        return nxt, r == "quit"
            if time.time() < due:
                continue
            due = time.time() + 3
            pids = game_pids(token, wrap)
            seen = seen or bool(pids)
            if root.poll() is not None and not pids and (seen or time.time() - t0 > 25):
                return nxt, False

    scan()
    try:
        pend = resolve(arg) if arg else None
        while True:
            for kind, v in poll(0):
                if kind == "launch":
                    pend = resolve(v)
            if not pend:
                rc, line = ui("home")
                if rc or not line:
                    break
                pend = json.loads(line)
            nxt, quit_ = play(pend)
            if quit_:
                break
            pend = resolve(nxt) if nxt else None
    finally:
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

    def home():
        games, sel, top = all_games(), 0, 0
        tw, th, gap = int(210 * k), int(315 * k), int(36 * k)
        head, foot = int(130 * k), int(90 * k)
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
        g = home()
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
