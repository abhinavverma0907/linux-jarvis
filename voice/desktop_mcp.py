#!/usr/bin/env python3
"""`desktop` MCP server: lets Jarvis see and drive the real Hyprland desktop, safely.

Coordinates are pixels in the 1280-px-wide screenshot of an output (see `screenshot`).
Pointer position: Hyprland's cursor.move dispatcher; buttons/keys/typing: ydotool (needs ydotoold).
Safety: password managers, private folders and secret-looking text are refused outright; risky
actions need a spoken (or `jarvis.py --yes`) confirmation through the Jarvis daemon socket.
Every action is logged to actions.log (typed text is recorded only as a length).
"""
import itertools, json, os, re, shlex, shutil, socket, subprocess, time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
TMP = HERE / "tmp"
LOG = Path(os.environ.get("JARVIS_ACTIONS_LOG", HERE / "actions.log"))
XDG = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
SOCK = Path(os.environ.get("JARVIS_RUNTIME", XDG)) / "jarvis.sock"
SHOT_W = 1280
CONFIRM_TIMEOUT = 30
CONFIRM_ALL = os.environ.get("JARVIS_CONFIRM") == "all"  # ask before every action below, not only risky ones
INPUT_TOOLS = {"click", "drag", "type_text", "key"}


class Refused(Exception):
    """Hard no; there is no override."""


class Denied(Exception):
    """Needed confirmation and did not get it."""


# ---------------------------------------------------------------- Hyprland
def hypr(what):
    return json.loads(subprocess.run(["hyprctl", "-j", what], capture_output=True, text=True).stdout or "null")


def dispatch(expr):
    """Hyprland >= 0.56 (Lua config): `hyprctl dispatch` takes a Lua dispatcher expression."""
    out = subprocess.run(["hyprctl", "dispatch", expr], capture_output=True, text=True).stdout.strip()
    if out != "ok":
        raise RuntimeError(f"hyprctl dispatch failed: {out}")
    return out


def lua(s):
    return json.dumps(str(s), ensure_ascii=False)  # a JSON string is a valid Lua string literal


def addr(w):
    return lua("address:" + w["address"])


def monitor(screen=None):
    mons = hypr("monitors")
    for m in mons:
        if (screen and m["name"] == screen) or (not screen and m["focused"]):
            return m
    raise ValueError(f"no output named {screen!r}; have {[m['name'] for m in mons]}")


def logical_size(m):
    w, h = m["width"] / m["scale"], m["height"] / m["scale"]
    return (h, w) if m["transform"] % 2 else (w, h)


def shot_height(m):
    lw, lh = logical_size(m)
    return round(SHOT_W * lh / lw)


def to_logical(m, x, y):
    k = logical_size(m)[0] / SHOT_W
    return round(m["x"] + x * k), round(m["y"] + y * k)


def to_shot(m, lx, ly):
    k = SHOT_W / logical_size(m)[0]
    return round((lx - m["x"]) * k), round((ly - m["y"]) * k)


def visible_windows():
    mons = hypr("monitors")
    # by name: Hyprland gives special workspaces no "id"; "" means no special workspace is open
    shown = {m["activeWorkspace"]["name"] for m in mons} | {(m.get("specialWorkspace") or {}).get("name") for m in mons}
    shown -= {"", None}
    return [c for c in hypr("clients") if c["workspace"]["name"] in shown and c.get("mapped", True)]


def window_at(lx, ly):
    hits = [c for c in visible_windows()
            if c["at"][0] <= lx < c["at"][0] + c["size"][0] and c["at"][1] <= ly < c["at"][1] + c["size"][1]]
    hits.sort(key=lambda c: (not c["floating"], c["focusHistoryID"]))  # floating on top, then most recent
    return hits[0] if hits else None


def find_window(q):
    q, cs = q.lower(), hypr("clients")
    for test in (lambda c: c["class"].lower() == q, lambda c: q in c["class"].lower(),
                 lambda c: q in c["title"].lower()):
        hit = sorted((c for c in cs if test(c)), key=lambda c: c["focusHistoryID"])
        if hit:
            return hit[0]
    raise ValueError(f"no window matching {q!r}")


def maybe_window(q):
    try:
        return find_window(q)
    except ValueError:
        return None


def active_window():
    return hypr("activewindow") or None


# ---------------------------------------------------------------- safety rules
PASSWORD_APP = re.compile(r"bitwarden|vaultwarden|keepass|1password|lastpass|dashlane|enpass|nordpass|roboform|"
                          r"proton ?pass|keeper|password ?manager|passwords and keys|seahorse|kwallet|gnome-keyring",
                          re.I)
# folders the desktop tools must never touch, relative to home (JARVIS_PRIVATE_DIRS, colon-separated)
PRIVATE_DIRS = [p.strip("/ ") for p in os.environ.get("JARVIS_PRIVATE_DIRS", ".ssh:.gnupg:Documents/Keys").split(":")
                if p.strip("/ ")]
KEYS_DIR = re.compile("|".join(rf"(?<![\w.]){re.escape(p)}(?![\w-])" for p in PRIVATE_DIRS) or r"(?!)", re.I)
SECRET_WHY = re.compile(r"\b(passwords?|passphrase|passcode|otp|2fa|one[- ]time|pin|cvv|cvc|card number|secret|"
                        r"api key|token)\b", re.I)
RISKY = re.compile(r"\b(send|submit|post|publish|reply|delete|remove|erase|trash|discard|pay|payment|buy|order|"
                   r"purchase|checkout|transfer|install|uninstall|sudo|rm|format|unsubscribe|close|quit|overwrite|"
                   r"sign ?out|log ?out|shutdown|reboot|execute|run)\w*", re.I)
BROWSER = re.compile(r"chrom|firefox|zen|brave|vivaldi|librewolf|edge|opera|epiphany|qutebrowser", re.I)
CHAT_MAIL = re.compile(r"thunderbird|evolution|geary|mail|discord|vesktop|slack|telegram|signal|whatsapp|element|"
                       r"teams|zoom", re.I)
TERMINAL = re.compile(r"kitty|alacritty|foot|wezterm|konsole|terminal|xterm|ghostty|tilix|terminator", re.I)
ENTER_KEYS = {"return", "enter", "kp_enter", "ctrl+return", "ctrl+enter", "shift+return", "shift+enter"}
RISKY_KEYS = {"ctrl+w", "ctrl+q", "ctrl+shift+w", "ctrl+shift+q", "alt+f4", "shift+delete", "super+q",
              "ctrl+return", "ctrl+enter"}


def _luhn(d):
    total = 0
    for i, c in enumerate(reversed(d)):
        n = int(c) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def looks_secret(text):
    t = text.strip()
    compact = re.sub(r"[\s-]", "", t)
    if compact.isdigit() and 4 <= len(compact) <= 8:
        return True  # OTP / PIN
    for m in re.finditer(r"\d(?:[ -]?\d){12,18}", t):
        if _luhn(re.sub(r"\D", "", m.group())):
            return True  # card number
    if " " in t or len(t) < 8:
        return False
    if re.match(r"(https?://|www\.|[~/.])", t) or re.fullmatch(r"[\w.+-]+@[\w-]+(\.[\w-]+)+", t) \
            or re.fullmatch(r"[\w-]+(\.[\w-]+)+(/\S*)?", t):
        return False  # url / path / email / domain
    classes = sum(bool(re.search(p, t)) for p in (r"[a-z]", r"[A-Z]", r"\d", r"[^\w\s]"))
    return classes >= 3 or bool(len(t) >= 20 and re.search(r"\d", t) and re.search(r"[A-Za-z]", t))


def installed_commands():
    """Program names that installed apps' .desktop entries start."""
    data = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    dirs = [os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share"), *data.split(":")]
    names = set()
    for d in dirs:
        for f in (Path(d) / "applications").glob("*.desktop"):
            try:
                line = re.search(r"^Exec=(.+)$", f.read_text(errors="ignore"), re.M)
                names.add(Path(shlex.split(line[1])[0]).name)
            except (OSError, ValueError, TypeError, IndexError):
                continue
    return names


def plain_app(command):
    """True only for the bare name of an installed app. Arguments, paths and shell syntax can all make a
    launch run arbitrary code, so everything else needs the user's yes."""
    c = command.strip()
    return bool(re.fullmatch(r"[A-Za-z0-9][\w.+-]*", c)) and not RISKY.search(c) and c in installed_commands()


def ident(w):
    """class + initial class + title + the window's process name (custom --class values can't hide a terminal)."""
    try:
        comm = Path(f"/proc/{w['pid']}/comm").read_text().strip()
    except (OSError, KeyError):
        comm = ""
    return " ".join([w.get("class", ""), w.get("initialClass", ""), w.get("title", ""), comm])


def wdesc(w):
    return f"{w['class']} “{w['title'][:50]}”" if w else ""


def check(action, *, why="", risky=False, windows=(), text=None, key=None, force_confirm=False, point=None):
    """Raise Refused/Denied; return True if the user confirmed, False if no confirmation was needed."""
    windows = [w for w in windows if w]
    for w in windows:
        if PASSWORD_APP.search(ident(w)):
            raise Refused(f"refusing to act while a password manager is involved ({wdesc(w)})")
    if any(KEYS_DIR.search(s) for s in [why, action, text or "", *(w["title"] for w in windows)]):
        raise Refused("refusing anything that touches a private folder")
    if text is not None and (looks_secret(text) or SECRET_WHY.search(why)):
        raise Refused("refusing to type something that looks like a password, code or card number")
    k = (key or "").lower().replace(" ", "")
    enter = k in ENTER_KEYS or (text is not None and "\n" in text)
    need = force_confirm or risky or bool(RISKY.search(why)) or k in RISKY_KEYS
    for w in windows:
        cls = ident(w)
        term = bool(TERMINAL.search(cls.replace(w["title"], "")))  # app identity, not a title mentioning "terminal"
        need |= bool(RISKY.search(w["title"]))
        need |= enter and bool(BROWSER.search(cls) or CHAT_MAIL.search(cls) or term)
        need |= text is not None and term
    if not need:
        return False
    ok, reason = confirm(action, point)
    if not ok:
        raise Denied(reason)
    return True


# ---------------------------------------------------------------- Jarvis socket
_ids = itertools.count(int(time.time() * 1000) % 10_000_000)


def _send(msg):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(str(SOCK))
    s.sendall((json.dumps(msg) + "\n").encode())
    return s


def confirm(action, point=None, timeout=None):
    """Ask the Jarvis daemon to get a yes/no from the user. Returns (ok, reason)."""
    timeout = timeout or CONFIRM_TIMEOUT
    cid = next(_ids)
    try:
        s = _send({"cmd": "confirm_request", "id": cid, "action": action, "point": point})
    except OSError:
        return False, "the Jarvis daemon is not running, so nobody can confirm; ask the user to do it themselves"
    deadline, buf = time.time() + timeout, b""
    try:
        while time.time() < deadline:
            s.settimeout(max(0.05, deadline - time.time()))
            data = s.recv(65536)
            if not data:
                return False, "Jarvis stopped before the user answered"
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                try:
                    r = json.loads(line).get("confirm_result")
                except (ValueError, AttributeError):
                    continue
                if r and r.get("id") == cid:
                    return bool(r.get("ok")), "user said yes" if r.get("ok") else "user said no"
    except (socket.timeout, OSError):
        pass
    try:  # tell the daemon to stop asking
        s.sendall((json.dumps({"cmd": "confirm", "id": cid, "ok": False}) + "\n").encode())
    except OSError:
        pass
    finally:
        s.close()
    return False, f"no answer within {timeout:.0f} s"


def show_point(m, x, y, label):
    """Flash the overlay's quick action ring where we're about to act."""
    try:
        _send({"cmd": "point", "point": {"screen": m["name"], "x": int(x), "y": int(y), "w": SHOT_W,
                                         "h": shot_height(m), "label": "▶ " + label[:40]}}).close()
        time.sleep(0.35)
    except OSError:
        pass


def log(tool, args, why, confirmed, result):
    with LOG.open("a") as f:
        f.write(json.dumps({"t": datetime.now().isoformat(timespec="seconds"), "tool": tool, "args": args,
                            "why": why, "confirmed": confirmed, "result": result}, ensure_ascii=False) + "\n")


def guarded(tool, args, why, fn, desc, **rules):
    """Safety check, run fn, log, and turn every failure into a readable string for Claude."""
    confirmed = None
    if CONFIRM_ALL and tool in INPUT_TOOLS:
        rules["force_confirm"] = True
    try:
        confirmed = check(desc, why=why, **rules)
        result = fn() or "ok"
    except Refused as e:
        result = f"REFUSED: {e}. This is final: don't retry or work around it; tell the user."
    except Denied as e:
        result = f"NOT DONE, needed confirmation: {e}. Don't retry unless the user asks again."
    except Exception as e:
        result = f"ERROR: {e}"
    if "text" in args:  # never keep typed text on disk: it can be private, even when refused
        args = {**args, "text": f"<{len(args['text'])} characters>"}
    log(tool, args, why, confirmed, result)
    return result


# ---------------------------------------------------------------- ydotool
KEYCODES = {"esc": 1, "escape": 1, "-": 12, "minus": 12, "=": 13, "equal": 13, "backspace": 14, "tab": 15,
            "[": 26, "]": 27, "return": 28, "enter": 28, "ctrl": 29, "control": 29, ";": 39, "'": 40, "`": 41,
            "shift": 42, "\\": 43, ",": 51, "comma": 51, ".": 52, "period": 52, "/": 53, "slash": 53, "alt": 56,
            "space": 57, "capslock": 58, "f11": 87, "f12": 88, "kp_enter": 96, "print": 99, "home": 102, "up": 103,
            "pageup": 104, "left": 105, "right": 106, "end": 107, "down": 108, "pagedown": 109, "insert": 110,
            "delete": 111, "del": 111, "super": 125, "meta": 125, "win": 125, "menu": 139}
KEYCODES.update({str((i + 1) % 10): i + 2 for i in range(10)})
KEYCODES.update({c: 16 + i for i, c in enumerate("qwertyuiop")})
KEYCODES.update({c: 30 + i for i, c in enumerate("asdfghjkl")})
KEYCODES.update({c: 44 + i for i, c in enumerate("zxcvbnm")})
KEYCODES.update({f"f{i}": 58 + i for i in range(1, 11)})
BUTTONS = {"left": 0x00, "right": 0x01, "middle": 0x02}  # ydotool click: | 0x40 down, | 0x80 up


def combo_codes(combo):
    names = [k for k in combo.lower().replace(" ", "").split("+") if k] or ["+"]
    try:
        codes = [KEYCODES[n] for n in names]
    except KeyError as e:
        raise ValueError(f"unknown key {e}; use names like ctrl, shift, alt, super, Return, Tab, Escape, a, F5")
    return [f"{c}:1" for c in codes] + [f"{c}:0" for c in reversed(codes)]


def ydotool(*args):
    if not shutil.which("ydotool"):
        raise RuntimeError("ydotool is not installed")
    sock = os.environ.get("YDOTOOL_SOCKET") or next(
        (p for p in (str(XDG / ".ydotool_socket"), "/tmp/.ydotool_socket") if os.path.exists(p)), None)
    if not sock:
        raise RuntimeError("ydotoold is not running (start it: systemctl --user start ydotoold)")
    r = subprocess.run(["ydotool", *args], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "YDOTOOL_SOCKET": sock})
    if r.returncode:
        raise RuntimeError(f"ydotool {args[0]} failed: {(r.stderr or r.stdout).strip()}")


def move_cursor(m, x, y):
    lx, ly = to_logical(m, x, y)
    dispatch(f"hl.dsp.cursor.move({{ x = {lx}, y = {ly} }})")
    return lx, ly


# ---------------------------------------------------------------- MCP tools
try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as FastMCP  # noqa: E402
except ImportError:
    from mcp.server.fastmcp import FastMCP  # noqa: E402

mcp = FastMCP("desktop", instructions=(
    "Drives the user's real desktop. Coordinates are pixels in the 1280-px-wide screenshot: call screenshot, "
    "Read the PNG, act, then screenshot again to check. Prefer window tools over clicking. Pass risky=True for "
    "anything irreversible or outward-facing. REFUSED / NOT DONE results are final: tell the user."))


def _win_info(c, m):
    x, y = to_shot(m, *c["at"])
    k = SHOT_W / logical_size(m)[0]
    return {"class": c["class"], "title": c["title"], "workspace": c["workspace"]["name"],
            "focused": c["focusHistoryID"] == 0, "floating": c["floating"],
            "x": x, "y": y, "w": round(c["size"][0] * k), "h": round(c["size"][1] * k)}


@mcp.tool()
def screenshot(screen: str = "") -> dict:
    """Screenshot an output (default: the focused one) to a 1280-px-wide PNG; Read the returned path to see it.
    Also lists the visible windows with boxes in screenshot pixels."""
    m = monitor(screen or None)
    TMP.mkdir(exist_ok=True)
    path = TMP / "screen.png"
    subprocess.run(f"grim -o {m['name']} - | ffmpeg -loglevel error -y -i - -vf scale={SHOT_W}:-2 {path}",
                   shell=True, check=True)
    wins = [_win_info(c, m) for c in visible_windows() if c["monitor"] == m["id"]]
    return {"path": str(path), "screen": m["name"], "w": SHOT_W, "h": shot_height(m), "windows": wins}


@mcp.tool()
def list_windows() -> list:
    """All windows on all workspaces: class, title, workspace, box in their output's screenshot pixels."""
    mons = {m["id"]: m for m in hypr("monitors")}
    return [_win_info(c, mons[c["monitor"]]) for c in hypr("clients") if c["monitor"] in mons]


def _pointer(tool, args, x, y, screen, why, risky, label, fn):
    m = monitor(screen or None)
    target = window_at(*to_logical(m, x, y))
    pt = {"screen": m["name"], "x": x, "y": y, "w": SHOT_W, "h": shot_height(m), "label": label}

    def run():
        show_point(m, x, y, label)
        move_cursor(m, x, y)
        fn()
        return f"{label} at ({x},{y}) on {wdesc(target) or 'the desktop'}"
    return guarded(tool, args, why, run, f"{label.lower()} on {wdesc(target) or 'the desktop'}",
                   risky=risky, windows=[target, active_window()], point=pt)


@mcp.tool()
def click(x: int, y: int, why: str, button: str = "left", double: bool = False, screen: str = "",
          risky: bool = False) -> str:
    """Click at screenshot pixel (x, y). `why`: a few words, e.g. 'Save button' or 'open Downloads'."""
    code = f"0x{0xC0 | BUTTONS[button]:02X}"
    rep = ["--repeat", "2", "--next-delay", "80"] if double else []
    label = ("Double-click " if double else "Click " if button == "left" else f"{button.title()}-click ") + why[:30]
    return _pointer("click", dict(x=x, y=y, button=button, double=double, screen=screen), x, y, screen, why, risky,
                    label, lambda: ydotool("click", *rep, code))


@mcp.tool()
def move(x: int, y: int, screen: str = "", why: str = "", risky: bool = False) -> str:
    """Move the pointer to screenshot pixel (x, y) (hover)."""
    return _pointer("move", dict(x=x, y=y, screen=screen), x, y, screen, why, risky, "Hover " + why[:30],
                    lambda: None)


@mcp.tool()
def drag(x1: int, y1: int, x2: int, y2: int, why: str, screen: str = "", risky: bool = False) -> str:
    """Left-button drag from (x1, y1) to (x2, y2), screenshot pixels."""
    m = monitor(screen or None)

    def fn():
        ydotool("click", "0x40")  # left down
        for i in range(1, 11):
            move_cursor(m, x1 + (x2 - x1) * i / 10, y1 + (y2 - y1) * i / 10)
            time.sleep(0.02)
        ydotool("click", "0x80")  # left up
    return _pointer("drag", dict(x1=x1, y1=y1, x2=x2, y2=y2, screen=screen), x1, y1, screen, why, risky,
                    "Drag " + why[:30], fn)


@mcp.tool()
def scroll(x: int, y: int, dy: int, screen: str = "", why: str = "", risky: bool = False) -> str:
    """Scroll at (x, y): dy > 0 scrolls down, dy < 0 up, in wheel notches."""
    return _pointer("scroll", dict(x=x, y=y, dy=dy, screen=screen), x, y, screen, why, risky,
                    "Scroll " + ("down" if dy > 0 else "up"),
                    lambda: ydotool("mousemove", "--wheel", "-x", "0", "-y", str(-dy)))


@mcp.tool()
def type_text(text: str, why: str, risky: bool = False) -> str:
    """Type text into the focused window (US layout). Never for passwords or codes."""
    w = active_window()
    return guarded("type_text", {"text": text}, why, lambda: ydotool("type", "--key-delay", "8", "--", text),
                   f"type “{text[:60]}” into {wdesc(w)}", risky=risky, windows=[w], text=text)


@mcp.tool()
def key(combo: str, why: str, risky: bool = False) -> str:
    """Press a key or combo in the focused window, e.g. 'ctrl+l', 'Return', 'alt+Tab', 'F5'."""
    w = active_window()
    return guarded("key", {"combo": combo}, why, lambda: ydotool("key", *combo_codes(combo)),
                   f"press {combo} in {wdesc(w)}", risky=risky, windows=[w], key=combo)


@mcp.tool()
def focus_window(class_or_title: str, why: str = "", risky: bool = False) -> str:
    """Focus a window by class (exact/substring) or title substring; switches to its workspace."""
    w = maybe_window(class_or_title)

    def fn():
        dispatch(f"hl.dsp.focus({{ window = {addr(find_window(class_or_title))} }})")
        return f"focused {wdesc(w)}"
    return guarded("focus_window", {"class_or_title": class_or_title}, why, fn, f"focus {wdesc(w)}",
                   risky=risky, windows=[w])


@mcp.tool()
def move_window_to_workspace(class_or_title: str, workspace: str, why: str = "", risky: bool = False) -> str:
    """Move a window to a workspace (number or name) without following it."""
    w = maybe_window(class_or_title)

    def fn():
        dispatch(f"hl.dsp.window.move({{ workspace = {lua(workspace)}, follow = false, "
                 f"window = {addr(find_window(class_or_title))} }})")
        return f"moved {wdesc(w)} to workspace {workspace}"
    return guarded("move_window_to_workspace", {"class_or_title": class_or_title, "workspace": workspace}, why, fn,
                   f"move {wdesc(w)} to workspace {workspace}", risky=risky, windows=[w])


@mcp.tool()
def place_window(class_or_title: str, x: int, y: int, w: int, h: int, why: str = "", risky: bool = False) -> str:
    """Focus a window and move+resize it (floating windows) to a box in its output's screenshot pixels."""
    win = maybe_window(class_or_title)

    def fn():
        c = find_window(class_or_title)
        m = next(m for m in hypr("monitors") if m["id"] == c["monitor"])
        lx, ly = to_logical(m, x, y)
        k = logical_size(m)[0] / SHOT_W
        dispatch(f"hl.dsp.focus({{ window = {addr(c)} }})")
        dispatch(f"hl.dsp.window.resize({{ x = {round(w * k)}, y = {round(h * k)}, relative = false }})")
        dispatch(f"hl.dsp.window.move({{ x = {lx}, y = {ly}, relative = false }})")
        return f"placed {wdesc(c)}"
    return guarded("place_window", dict(class_or_title=class_or_title, x=x, y=y, w=w, h=h), why, fn,
                   f"move {wdesc(win)}", risky=risky, windows=[win])


@mcp.tool()
def open_app(command: str, why: str = "", workspace: str = "", risky: bool = False) -> str:
    """Launch an app, e.g. 'firefox'. Optional workspace rule, e.g. '4 silent'. Anything but the bare name of an
    installed app (arguments, paths, scripts) asks the user first."""
    rules = f", {{ workspace = {lua(workspace)} }}" if workspace else ""
    return guarded("open_app", {"command": command, "workspace": workspace}, why,
                   lambda: dispatch(f"hl.dsp.exec_cmd({lua(command)}{rules})") and f"launched {command}",
                   f"run “{command}”", risky=risky, force_confirm=not plain_app(command))


@mcp.tool()
def close_window(class_or_title: str, why: str) -> str:
    """Close a window. Always asks the user first."""
    w = maybe_window(class_or_title)

    def fn():
        dispatch(f"hl.dsp.window.close({{ window = {addr(find_window(class_or_title))} }})")
        return f"closed {wdesc(w)}"
    return guarded("close_window", {"class_or_title": class_or_title}, why, fn,
                   f"close {wdesc(w) or class_or_title}", force_confirm=True, windows=[w])


if __name__ == "__main__":
    mcp.run()
