#!/usr/bin/env python3
"""Jarvis: a voice assistant for Hyprland, thinking with Claude Code or a free model.

  jarvis.py --wake          daemon: listen for "hey jarvis" (also accepts hotkey triggers)
  jarvis.py --once          push-to-talk: record one utterance (pokes the daemon if it is running)
  jarvis.py --text "..."    skip the mic, send text straight to the model
  jarvis.py --stt FILE.wav  just transcribe a file (prints latency)
  jarvis.py --yes / --no    answer a pending desktop-action confirmation (hotkeys)
  jarvis.py --stop          panic stop: kill the model + any desktop action, go idle

UI state goes out as JSON lines on $XDG_RUNTIME_DIR/jarvis.sock and as a snapshot in
$XDG_RUNTIME_DIR/jarvis/state.json (see README).
"""
import argparse, json, os, re, shutil, signal, socket, subprocess, sys, tempfile, threading, time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
MODELS = HERE / "models"
TMP = HERE / "tmp"
RUNTIME = Path(os.environ.get("JARVIS_RUNTIME") or os.environ.get("XDG_RUNTIME_DIR", tempfile.gettempdir()))
SOCK = RUNTIME / "jarvis.sock"
STATE_FILE = RUNTIME / "jarvis" / "state.json"
SESSION_FILE = RUNTIME / "jarvis" / "session.json"
STOP_FILE = RUNTIME / "jarvis" / "stopped"  # touched by --stop

CLAUDE = os.environ.get("JARVIS_CLAUDE") or shutil.which("claude") or str(Path.home() / ".local/bin/claude")
CLAUDE_CWD = os.environ.get("JARVIS_CWD", str(HERE.parent))
CLAUDE_EXTRA = os.environ.get("JARVIS_CLAUDE_ARGS", "").split()  # e.g. "--allowedTools mcp__cua"
VOICE = os.environ.get("JARVIS_VOICE", str(MODELS / "en_GB-alan-medium.onnx"))
WHISPER = os.environ.get("JARVIS_WHISPER", str(MODELS / "whisper-large-v3-turbo")
                         if (MODELS / "whisper-large-v3-turbo/model.bin").exists() else "large-v3-turbo")
TTS = os.environ.get("JARVIS_TTS", "kokoro")  # kokoro (natural) or piper (fallback)
KOKORO_VOICE = os.environ.get("JARVIS_KOKORO_VOICE", "af_heart")  # blends like "af_heart:0.6,af_bella:0.4" work too
KOKORO_SPEED = float(os.environ.get("JARVIS_KOKORO_SPEED", 1.0))
LENGTH_SCALE = float(os.environ.get("JARVIS_LENGTH_SCALE", 1.05))  # Piper speed: >1 = slower, clearer
BACKEND = os.environ.get("JARVIS_BACKEND", "claude")  # claude, or api = any OpenAI-style server (Ollama, Gemini, Groq...)
API_BASE = os.environ.get("JARVIS_API_BASE", "http://localhost:11434/v1")  # default: Ollama on this machine
API_KEY = os.environ.pop("JARVIS_API_KEY", "")  # popped so that no child process inherits it
API_MODEL = "bonsai-2:9b"  # small enough to share an 8 GB GPU with Whisper; sees images and uses tools
API_VISION = os.environ.get("JARVIS_API_VISION", "1") != "0"  # 0 for models that can't see images
# extra request fields as JSON; by default a local model's slow "thinking" is turned off
API_LOCAL = BACKEND == "api" and bool(re.match(r"https?://(localhost|127\.)", API_BASE))
API_PARAMS = os.environ.get("JARVIS_API_PARAMS") or ('{"reasoning_effort": "none"}' if API_LOCAL else "{}")
# small local models put the ring in the wrong place, so by default they describe where things are instead
POINT = os.environ.get("JARVIS_POINT", "0" if API_LOCAL else "1") != "0"
IDLE_RESET = 300  # seconds idle before a new conversation starts
END_SILENCE = float(os.environ.get("JARVIS_END_SILENCE", 1.6))  # pause (s) that ends what you are saying
START_TIMEOUT = float(os.environ.get("JARVIS_START_TIMEOUT", 8))  # wait (s) for you to start talking
FOLLOWUP = float(os.environ.get("JARVIS_FOLLOWUP", 8))  # after a reply, listen this long for a follow-up (0 = off)
BYE = re.compile(r"^\W*(ok(ay)?\W*)?(thanks?( you)?|thank you|that'?s all|that'?s it|bye|goodbye|good night|never ?mind|stop listening|nothing)\b", re.I)
RATE, WAKE_CHUNK, REC_CHUNK = 16000, 1280, 640  # 80 ms for openWakeWord, 40 ms while recording
BARGE_IN = os.environ.get("JARVIS_BARGE_IN", "1") != "0"  # interrupt Jarvis by talking over it
BARGE_LEVEL = float(os.environ.get("JARVIS_BARGE_LEVEL", 0.02))  # mic RMS that counts as you talking (own echo peaks ~0.011)
EC_SOURCE, EC_SINK = "jarvis_ec_source", "jarvis_ec_sink"
_aec = False  # True once the echo-cancelled mic/speaker pair exists


def ensure_aec():
    """Create a Jarvis-only echo-cancelled mic + speaker (PipeWire webrtc AEC) so Jarvis
    doesn't hear itself. Defaults are left untouched. Lives until PipeWire restarts."""
    global _aec
    if os.environ.get("JARVIS_QUIET") or os.environ.get("JARVIS_AEC") == "0":
        return False
    try:
        if EC_SOURCE not in subprocess.run(["pactl", "list", "short", "sources"], capture_output=True, text=True).stdout:
            src = subprocess.run(["pactl", "get-default-source"], capture_output=True, text=True).stdout.strip()
            sink = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True).stdout.strip()
            subprocess.run(["pactl", "load-module", "module-echo-cancel", "aec_method=webrtc",
                            f"source_name={EC_SOURCE}", f"sink_name={EC_SINK}",
                            f"source_master={src}", f"sink_master={sink}",
                            'aec_args="noise_suppression=true voice_detection=false gain_control=false"'],
                           capture_output=True, check=True, timeout=10)
            # loading must not steal the defaults
            subprocess.run(["pactl", "set-default-source", src]); subprocess.run(["pactl", "set-default-sink", sink])
            # creating the AEC nodes once left the speaker's ALSA stream stuck in PREPARED (silent);
            # a suspend/resume cycle of the real sink restarts it cleanly
            subprocess.run(["pactl", "suspend-sink", sink, "1"]); time.sleep(0.5)
            subprocess.run(["pactl", "suspend-sink", sink, "0"])
        os.environ["PULSE_SOURCE"] = EC_SOURCE  # sounddevice's 'pulse' device records from here
        _aec = True
    except Exception as e:
        print(f"[jarvis] echo cancellation unavailable ({e}); talking over Jarvis is off", file=sys.stderr, flush=True)
        _aec = False
    return _aec

VOICE_PROMPT = (
    "You are Jarvis, a voice assistant. Your reply is read aloud by a speech synthesiser, so answer "
    "in 1-3 short spoken sentences: no markdown, lists, code blocks, URLs or emoji. Spell out "
    "symbols and units."
)
DESKTOP_PROMPT = (
    " You can see and control the user's real desktop with the {tools}: prefer "
    "window tools (focus_window, open_app, move_window_to_workspace, place_window) over clicking; take a "
    "{screenshot} before acting and again afterwards to check; always give a short `why`; pass "
    "risky=True for anything irreversible or outward-facing (send, post, buy, delete...). If a tool says REFUSED "
    "or NOT DONE, stop and tell the user."
)
SYSTEM_PROMPT = VOICE_PROMPT + DESKTOP_PROMPT.format(tools="mcp__desktop tools", screenshot="screenshot and Read it") + (
    " Web tasks that don't need the user's own logins go to the sandbox "
    "(mcp__cua-desk tools), not the real desktop: open a browser there with sandbox_open_browser using a fresh "
    "session label (not \"browse\")."
)
MCP_CONFIG = json.dumps({"mcpServers": {"desktop": {"command": sys.executable, "args": [str(HERE / "desktop_mcp.py")]}}})
YES = re.compile(r"\b(yes|yeah|yep|yup|sure|do it|go ahead|confirm(ed)?|okay|ok|please do|affirmative)\b", re.I)
NO = re.compile(r"\b(no|nope|stop|cancel|don'?t|do not|abort|wait|never|negative)\b", re.I)
if BACKEND != "claude":  # smaller models misjudge more often: confirm every click and keystroke by default
    os.environ.setdefault("JARVIS_CONFIRM", "all")
CHILD_ENV = {**os.environ, "JARVIS_CHILD": "1"}  # marks every process --stop may kill

SCREEN_WORDS = re.compile(r"\b(where|this|that|screen|click|button|show me|see|look|window|tab|icon|menu)\b", re.I)
SCREEN_PROMPT = (
    "{shot} If I ask where something is, describe where it is in one sentence, without coordinates.\n\n"
) if not POINT else (
    "{shot} If I ask where something is, "
    "answer in one sentence and end with [point X Y label] in that picture's pixels, where label "
    "is 2-4 words naming the thing.\n\n"
)
# [point X Y label words]  or  [point N X Y]
POINT_RE = re.compile(r"\[point\s+(?:(\d+)\s+)?(\d+)\s+(\d+)\s*([^\]]*)\]", re.I)


# ---------------------------------------------------------------- UI events
class Events:
    """Publishes UI events: JSON lines to every socket reader (never blocks) + an atomic state.json
    snapshot. Clients send commands back as JSON lines: {"cmd": "listen" | "stop" | "point" | "confirm" |
    "confirm_request", ...}."""

    def __init__(self, serve=True, on_cmd=None):
        self.clients, self.lock, self.on_cmd, self.srv = [], threading.Lock(), on_cmd, None
        self.st = {"seq": 0, "t": 0, "state": "idle", "level": 0.0, "transcript": "", "final": False,
                   "reply": "", "point": None, "confirm": None}
        self.last_write = 0.0
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        if serve:
            SOCK.unlink(missing_ok=True)
            self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.srv.bind(str(SOCK))
            self.srv.listen(8)
            threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            with self.lock:
                self.clients.append(c)
            threading.Thread(target=self._read, args=(c,), daemon=True).start()

    def _read(self, c):
        for line in c.makefile("rb"):
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("cmd") and self.on_cmd:
                self.on_cmd(msg)

    def emit(self, **ev):
        if ev.get("point"):
            ev["point"] = dict(ev["point"], seq=self.st["seq"] + 1)
        line = (json.dumps(ev) + "\n").encode()
        with self.lock:
            for c in list(self.clients):
                try:
                    c.send(line, socket.MSG_DONTWAIT)
                except (BlockingIOError, InterruptedError):
                    pass  # slow reader: it misses this event
                except OSError:
                    self.clients.remove(c)
                    c.close()
            if ev.get("state") == "listening":  # new request: clear the previous one
                self.st.update(transcript="", final=False, reply="", point=None, speak=None)
            self.st.update({k: v for k, v in ev.items() if k != "confirm_result"})
            if "level" in ev and time.time() - self.last_write < 1 / 15:
                return  # throttle level-only updates to ~15/s
            self.st["seq"] += 1
            self.st["t"] = int(time.time() * 1000)
            tmp = STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.st))
            os.replace(tmp, STATE_FILE)
            self.last_write = time.time()

    def close(self):
        if self.srv:
            self.srv.close()
            SOCK.unlink(missing_ok=True)


def connect_daemon():
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(str(SOCK))
        return s
    except OSError:
        return None


# ---------------------------------------------------------------- feedback / audio out
def notify(msg):
    if not shutil.which("notify-send"):
        return
    subprocess.Popen(["notify-send", "-a", "Jarvis", "-t", "2500", "-h",
                      "string:x-canonical-private-synchronous:jarvis", "Jarvis", msg],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def on_headphones():
    """True when the default output is Bluetooth/USB/wired headphones: no echo, so Jarvis plays
    straight to it and listens for interruptions on the normal mic."""
    try:
        sink = subprocess.run(["pactl", "get-default-sink"], capture_output=True, text=True, timeout=2).stdout.strip()
    except Exception:
        return False
    if sink.startswith(("bluez_output", "alsa_output.usb")):
        return True
    try:  # wired headphones on the laptop jack
        info = subprocess.run(["pactl", "list", "sinks"], capture_output=True, text=True, timeout=2).stdout
        block = info.split(f"Name: {sink}", 1)[1].split("\nSink #", 1)[0]
        return "Active Port: analog-output-headphones" in block
    except Exception:
        return False


class Playback:
    """pw-play fed piece by piece: speech starts after the first sentence is ready.
    .dur_ms becomes exact once every piece has been written."""

    def __init__(self, pieces, rate):
        # speakers: go through the AEC sink so it can cancel Jarvis's voice; headphones: default output
        self.headphones = on_headphones()
        target = ["--target", EC_SINK] if (_aec and not self.headphones) else []
        self.p = subprocess.Popen(["pw-play", *target, "--raw", "--rate", str(rate), "--channels", "1",
                                   "--format", "s16", "-"], stdin=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  env=CHILD_ENV)
        self.rate, self.samples, self.done, self.started = rate, 0, threading.Event(), threading.Event()
        self.first_samples, self.t0_ms = 0, 0
        threading.Thread(target=self._feed, args=(pieces,), daemon=True).start()  # writes block: never on caller

    def _write(self, pcm):
        if pcm is None or self.p.poll() is not None:
            return
        try:
            self.p.stdin.write(pcm.tobytes())
            self.p.stdin.flush()
            self.samples += len(pcm)
        except (BrokenPipeError, ValueError):
            pass

    def _feed(self, pieces):
        try:
            for pcm in pieces:
                if self.p.poll() is not None:
                    break  # interrupted
                if not self.started.is_set():
                    self.first_samples, self.t0_ms = len(pcm), int(time.time() * 1000)
                    self.started.set()
                self._write(pcm)
        finally:
            self.started.set()
            try:
                self.p.stdin.close()
            except (BrokenPipeError, ValueError, OSError):
                pass
            self.done.set()

    @property
    def dur_ms(self):
        return int(self.samples * 1000 / self.rate)

    def poll(self):
        return self.p.poll()

    def wait(self):
        self.done.wait()
        return self.p.wait()

    def kill(self):
        self.p.kill()


def play_pcm(pcm, rate, wait=True):
    if os.environ.get("JARVIS_QUIET"):  # tests: no sound
        return None
    target = ["--target", EC_SINK] if (_aec and not on_headphones()) else []  # AEC needs to hear what Jarvis plays
    p = subprocess.Popen(["pw-play", *target, "--raw", "--rate", str(rate), "--channels", "1", "--format", "s16", "-"],
                         stdin=subprocess.PIPE, stderr=subprocess.DEVNULL, env=CHILD_ENV)
    try:
        p.stdin.write(pcm.tobytes())
        p.stdin.close()
    except BrokenPipeError:
        pass
    if wait:
        p.wait()
    return p


def beep(freqs=(880, 1320)):
    t = np.linspace(0, 0.07, int(22050 * 0.07), False)
    tone = np.concatenate([np.sin(2 * np.pi * f * t) * np.hanning(len(t)) for f in freqs])
    play_pcm((tone * 0.25 * 32767).astype(np.int16), 22050, wait=False)


# ---------------------------------------------------------------- STT / TTS / brain
_whisper = None


def _preload_cuda_libs():
    """ctranslate2 dlopens libcublas/libcudnn: load the pip nvidia-* copies so no system CUDA is needed."""
    import ctypes, glob, site
    for sp in site.getsitepackages():
        for pat in ("nvidia/cublas/lib/libcublasLt.so.*", "nvidia/cublas/lib/libcublas.so.*",
                    "nvidia/cudnn/lib/libcudnn*.so.*"):
            for lib in sorted(glob.glob(os.path.join(sp, pat))):
                try:
                    ctypes.CDLL(lib, mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass


def whisper():
    global _whisper
    if _whisper is None:
        _preload_cuda_libs()
        from faster_whisper import WhisperModel
        try:
            _whisper = WhisperModel(WHISPER, device="cuda", compute_type="float16")
            list(_whisper.transcribe(np.random.randn(RATE).astype(np.float32) * 0.1, language="en")[0])  # warm up; fail here, not later
        except Exception as e:
            print(f"[jarvis] CUDA whisper failed ({e}); using CPU small.en int8", file=sys.stderr)
            _whisper = WhisperModel("small.en", device="cpu", compute_type="int8")
    return _whisper


def transcribe(audio):
    """audio: float32 mono 16 kHz array, or a file path (decoded with ffmpeg; PyAV 19 breaks faster-whisper)."""
    if not isinstance(audio, np.ndarray):
        raw = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(audio), "-ar", str(RATE), "-ac", "1",
                              "-f", "s16le", "-"], capture_output=True, check=True).stdout
        audio = np.frombuffer(raw, np.int16).astype(np.float32) / 32768
    segs, _ = whisper().transcribe(audio, language="en", beam_size=1, vad_filter=True,
                                   condition_on_previous_text=False)
    return " ".join(s.text.strip() for s in segs).strip()


_voice = None


_kokoro = None


def kokoro():
    global _kokoro
    if _kokoro is None:
        from kokoro_onnx import Kokoro
        _kokoro = Kokoro(str(MODELS / "kokoro/kokoro-v1.0.onnx"), str(MODELS / "kokoro/voices-v1.0.bin"))
    return _kokoro


def _kokoro_style():
    if "," not in KOKORO_VOICE and ":" not in KOKORO_VOICE:
        return KOKORO_VOICE
    k, style = kokoro(), 0
    for part in KOKORO_VOICE.split(","):
        name, _, w = part.partition(":")
        style = style + float(w or 1) * k.get_voice_style(name.strip())
    return style


def sentences(text):
    parts, out = re.split(r"(?<=[.!?;:])\s+", text.strip()), []
    for part in parts:
        if out and len(out[-1]) < 25:  # keep tiny bits with their neighbour
            out[-1] += " " + part
        else:
            out.append(part)
    return [x for x in out if x]


def synth_pieces(text):
    """(iterator of int16 pieces, sample rate): one piece per sentence, so playback can start early."""
    if TTS == "kokoro":
        try:
            k, style = kokoro(), _kokoro_style()
            lang = "en-gb" if KOKORO_VOICE.startswith("b") else "en-us"

            def gen():
                for sent in sentences(text):
                    a, _ = k.create(sent, voice=style, speed=KOKORO_SPEED, lang=lang)
                    yield (np.clip(a, -1, 1) * 32767).astype(np.int16)
            return gen(), 24000
        except Exception as e:
            print(f"[jarvis] kokoro failed ({e}); using piper", file=sys.stderr, flush=True)
    pcm, rate = synth(text)
    return iter([pcm]), rate


def synth(text):
    global _voice
    from piper_tts import PiperVoice, SynthesisConfig
    if _voice is None:
        _voice = PiperVoice.load(VOICE)
    pcm = np.concatenate([c.audio_int16_array for c in _voice.synthesize(text, syn_config=SynthesisConfig(length_scale=LENGTH_SCALE))])
    return pcm, _voice.config.sample_rate


def speak(text, wait=True):
    if not text or os.environ.get("JARVIS_QUIET"):
        return None
    pb = Playback(*synth_pieces(text))
    if wait:
        pb.wait()
    return pb


def screenshot():
    """Grab the focused Hyprland output, scale to 1280 px wide. Returns (output, path, height) or None."""
    try:
        mons = json.loads(subprocess.run(["hyprctl", "-j", "monitors"], capture_output=True, text=True).stdout)
        name = next(m["name"] for m in mons if m.get("focused"))
        TMP.mkdir(exist_ok=True)
        path = TMP / "screen.png"
        subprocess.run(f"grim -o {name} - | ffmpeg -loglevel error -y -i - -vf scale=1280:-2 {path}",
                       shell=True, check=True)
        h = int(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=height", "-of", "csv=p=0",
                                str(path)], capture_output=True, text=True).stdout)
        return name, path, h
    except Exception as e:
        print(f"[jarvis] screenshot failed: {e}", file=sys.stderr)
        return None


# Three tiers, picked per request (no extra AI call):
#   local  - instant, no AI: time, date, arithmetic, volume, brightness, open an app, workspaces
#   fast   - a small model, kept warm, no tools: questions and chat (~1 s)
#   smart  - your default model, kept warm, with the desktop tools (and, with Claude, your other MCP servers)
# Warm = one long-running `claude -p --input-format stream-json` per tier, so the ~4-5 s
# start-up of the CLI is paid once instead of on every request.
FAST_MODEL = os.environ.get("JARVIS_FAST_MODEL", "haiku")
SMART_MODEL = os.environ.get("JARVIS_SMART_MODEL", "")  # empty = your Claude Code default
NEED_TOOLS = "NEED_TOOLS"
FAST_PROMPT = VOICE_PROMPT + (
    " You have no tools in this mode. If answering needs the user's computer, screen, apps, files, calendar, "
    "email, the web or anything current (news, weather, prices), reply with exactly NEED_TOOLS and nothing else.")
SMART_WORDS = re.compile(
    r"\b(open|close|launch|start|quit|click|press|type|scroll|select|drag|window|workspace|app|screen|tab|"
    r"calendar|schedule|meeting|event|remind|reminder|email|e-mail|mail|inbox|gmail|notion|planner|todo|to-do|task|"
    r"file|folder|download|install|run|terminal|command|sandbox|browser|chrome|firefox|website|site|search|look up|"
    r"google|youtube|codeforces|weather|news|latest|current|today|tomorrow|tonight|yesterday|price|send|reply|"
    r"where|this|that|see|look|show me|move|resize|play|pause|spotify|music|song)\b", re.I)


def log_tools(ev):
    """Print each tool call (and failure) from a stream-json event, for the live log. Typed text and file
    contents are left out, since they can hold private things."""
    content = (ev.get("message") or {}).get("content")
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "tool_use":
            name, args = b.get("name", "?"), b.get("input") or {}
            where = "sandbox" if name.startswith("mcp__cua-desk__") else "desktop" if name.startswith("mcp__desktop__") else "claude"
            shown = next((str(args[k]) for k in ("why", "description", "url", "file_path", "query", "pattern", "tool", "name")
                          if args.get(k)), "")
            print(f"[jarvis]   -> {where}: {name.split('__')[-1]}  {' '.join(shown.split())[:160]}".rstrip(), flush=True)
        elif b.get("type") == "tool_result" and b.get("is_error"):
            print("[jarvis]   -> that tool call failed", flush=True)


class WarmClaude:
    """A Claude Code process kept running; each ask() is one more turn of the same conversation."""

    def __init__(self, name, args):
        self.name, self.args, self.p, self.lock, self.last = name, args, None, threading.Lock(), 0.0

    def _spawn(self):
        self.p = subprocess.Popen([CLAUDE, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                                   "--verbose", *self.args], cwd=CLAUDE_CWD, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1,
                                  env=CHILD_ENV)
        self.last = time.time()

    def warm(self):
        with self.lock:
            if self.p is None or self.p.poll() is not None:
                self._spawn()

    def reset(self):
        if self.p and self.p.poll() is None:
            self.p.kill()
        self.p = None

    def ask(self, text, image=None, timeout=600):  # image: unused, the prompt names the file to Read
        """Reply text, or None if the process was stopped (--stop) mid-answer."""
        with self.lock:
            if self.p and time.time() - self.last > IDLE_RESET:
                self.reset()  # long pause: start a fresh conversation
            if self.p is None or self.p.poll() is not None:
                self._spawn()
            t0 = time.time()
            try:
                self.p.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}}) + "\n")
                self.p.stdin.flush()
                deadline = t0 + timeout
                for line in self.p.stdout:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    log_tools(ev)
                    if ev.get("type") == "result":
                        self.last = time.time()
                        return ev.get("result") or "Sorry, I got no answer."
                    if time.time() > deadline:
                        break
            except (BrokenPipeError, OSError, ValueError):
                pass
            self.p = None
            if STOP_FILE.exists() and STOP_FILE.stat().st_mtime >= t0:
                return None  # killed by --stop
            return "Sorry, Claude stopped unexpectedly."


def api_tiers():
    from api_model import ApiModel, DesktopTools
    common = dict(base=API_BASE, key=API_KEY, params=json.loads(API_PARAMS), vision=API_VISION, stop_file=STOP_FILE,
                  idle_reset=IDLE_RESET)
    smart = SMART_MODEL or API_MODEL
    # one model for both tiers unless told otherwise, so a local GPU doesn't have to hold two
    fast = os.environ.get("JARVIS_FAST_MODEL") or smart
    tools = DesktopTools([sys.executable, str(HERE / "desktop_mcp.py")], CHILD_ENV)
    prompt = VOICE_PROMPT + DESKTOP_PROMPT.format(tools="tools", screenshot="screenshot")
    return ApiModel("fast", fast, FAST_PROMPT, **common), ApiModel("smart", smart, prompt, tools=tools, **common)


FAST = WarmClaude("fast", ["--model", FAST_MODEL, "--strict-mcp-config", "--append-system-prompt", FAST_PROMPT])
SMART = WarmClaude("smart", [*(["--model", SMART_MODEL] if SMART_MODEL else []), "--append-system-prompt",
                             SYSTEM_PROMPT, "--mcp-config", MCP_CONFIG, "--allowedTools", "mcp__desktop__*",
                             "mcp__cua-desk__*", *CLAUDE_EXTRA])
if BACKEND == "api":
    FAST, SMART = api_tiers()
elif BACKEND != "claude":
    sys.exit(f"JARVIS_BACKEND must be claude or api, not {BACKEND!r}")
_history = []  # recent (you, jarvis) turns, shared so switching tiers keeps the thread


def _with_context(tier, text):
    # each warm process remembers its own turns; tell it what happened in the other one
    missed = [h for h in _history[-4:] if h[2] != tier.name]
    if not missed:
        return text
    ctx = " ".join(f'You said: "{u}" I answered: "{r}"' for u, r, _ in missed)
    return f"(Earlier in this conversation. {ctx})\n\n{text}"


def ask_model(text, smart=None, image=None):
    """Route to the fast or smart tier. Returns (reply or None if stopped, tier name)."""
    tier = SMART if (smart or (smart is None and SMART_WORDS.search(text))) else FAST
    t = time.time()
    reply = tier.ask(_with_context(tier, text), image=image)
    if tier is FAST and reply and NEED_TOOLS in reply:  # small models like to wrap it in a sentence
        tier = SMART
        reply = tier.ask(_with_context(tier, text))
    print(f"[jarvis] {tier.name} tier {time.time() - t:.1f}s", flush=True)
    if reply is not None:
        _history.append((text, reply, tier.name))
        del _history[:-8]
    return reply, tier.name


# ---------------------------------------------------------------- instant commands (no AI)
_NUM = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
        "nine": 9, "ten": 10}
_OPS = [(r"\b(plus|add(ed to)?)\b", "+"), (r"\b(minus|subtract(ed from)?|less)\b", "-"),
        (r"\b(times|multiplied by|into|x)\b", "*"), (r"\b(divided by|over)\b", "/"),
        (r"\b(to the power of|power)\b", "**"), (r"\b(mod|modulo)\b", "%")]


def _say_num(x):
    if isinstance(x, float) and x.is_integer():
        x = int(x)
    if isinstance(x, float):
        x = round(x, 4)
    return f"{x:,}" if isinstance(x, int) and abs(x) < 10**15 else str(x)


def _hypr(expr):
    subprocess.run(["hyprctl", "dispatch", expr], capture_output=True, timeout=3)


def _launch(name):
    """Open an installed app by (part of) its name via its .desktop entry."""
    name = name.lower().strip(" .")
    aliases = {"terminal": "kitty", "browser": "firefox", "files": "nautilus", "file manager": "nautilus",
               "code": "code", "vs code": "code", "vscode": "code", "settings": "settings"}
    name = aliases.get(name, name)
    dirs = [Path.home() / ".local/share/applications", Path("/usr/share/applications"),
            Path("/var/lib/flatpak/exports/share/applications")]
    best = None
    for d in dirs:
        for f in sorted(d.glob("*.desktop")) if d.exists() else []:
            try:
                txt = f.read_text(errors="ignore")
            except OSError:
                continue
            if "NoDisplay=true" in txt:
                continue
            m = re.search(r"^Name=(.+)$", txt, re.M)
            title = (m[1] if m else f.stem).strip()
            if name == title.lower() or name == f.stem.lower():
                best = (f.stem, title)
                break
            if best is None and (name in title.lower() or name in f.stem.lower()):
                best = (f.stem, title)
        if best and (name == best[1].lower() or name == best[0].lower()):
            break
    if not best:
        return None
    subprocess.Popen(["gtk-launch", best[0]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True)
    return best[1]


def local_command(text):
    """Instant answers for simple commands. Returns the spoken reply, or None to ask the model."""
    t = re.sub(r"^\W*(hey )?jarvis\W*", "", text.strip(), flags=re.I).strip()
    low = t.lower().rstrip(".?! ")
    low = re.sub(r"^(please |can you |could you |hey |ok |okay )+", "", low)
    if re.fullmatch(r"(what('s| is) the )?time( is it)?( now| right now)?|what time is it( now)?", low):
        return time.strftime("It's %-I:%M %p.")
    if re.fullmatch(r"(what('s| is) )?(the |today'?s )?(date|day)( today| is it( today)?)?|what day is (it|today)", low):
        return time.strftime("It's %A, %-d %B.")
    m = re.fullmatch(r"(what('s| is) |calculate |compute )?([\d\s.,+\-*/x%()a-z]+?)( equal| equals)?", low)
    if m and re.search(r"\d", m[3]):
        expr = " " + m[3].replace(",", "") + " "
        for word, n in _NUM.items():
            expr = re.sub(rf"\b{word}\b", str(n), expr)
        for pat, op in _OPS:
            expr = re.sub(pat, f" {op} ", expr)
        expr = re.sub(r"(?<=\d)\s*x\s*(?=\d)", "*", expr)
        powers = re.findall(r"\*\*\s*\(?\s*([\d.]+)", expr)
        safe_pow = expr.count("**") <= 1 and all(float(x) <= 1000 for x in powers)  # no 9**9**9 hangs
        if re.fullmatch(r"[\d\s.+\-*/%()]+", expr) and re.search(r"[+\-*/%]", expr) and len(expr) < 80 and safe_pow:
            try:
                val = eval(compile(expr.strip(), "<math>", "eval"), {"__builtins__": {}}, {})  # digits and operators only
                return f"{_say_num(val)}."
            except Exception:
                pass
    m = re.fullmatch(r"(turn |set )?(the )?volume (up|down)|(louder|quieter)|(un)?mute( the)?( sound| volume| audio)?", low)
    if m:
        if "unmute" in low:
            subprocess.run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"])
            return "Unmuted."
        if "mute" in low:
            subprocess.run(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"])
            return "Muted."
        up = "up" in low or "louder" in low
        subprocess.run(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", "10%+" if up else "10%-"])
        return "Louder." if up else "Quieter."
    m = re.fullmatch(r"(set )?(the )?volume (to )?(\d{1,3})( percent|%)?", low)
    if m:
        subprocess.run(["wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", f"{min(100, int(m[4]))}%"])
        return f"Volume {min(100, int(m[4]))} percent."
    m = re.fullmatch(r"(turn |set )?(the )?(brightness|screen) (up|down)|(brighter|dimmer)", low)
    if m:
        up = "up" in low or "brighter" in low
        subprocess.run(["brightnessctl", "-q", "set", "10%+" if up else "10%-"])
        return "Brighter." if up else "Dimmer."
    media = {"play": "play", "resume": "play", "pause": "pause", "stop the music": "pause", "stop music": "pause",
             "play pause": "play-pause", "next": "next", "skip": "next", "previous": "previous", "go back": "previous"}
    m = re.fullmatch(r"(play|resume|pause|stop the music|stop music|play pause|next|skip|previous|go back)"
                     r"( the)?( song| track| music| it| this)?", low)
    if m and shutil.which("playerctl"):
        r = subprocess.run(["playerctl", media[m[1]]], capture_output=True, text=True, timeout=3)
        if r.returncode:
            return "Nothing is playing."
        return {"play": "Playing.", "pause": "Paused.", "play-pause": "Okay.", "next": "Next track.",
                "previous": "Previous track."}[media[m[1]]]
    if re.fullmatch(r"what('s| is) (playing|this song|the song)( now)?|which song is this", low) and shutil.which("playerctl"):
        r = subprocess.run(["playerctl", "metadata", "--format", "{{title}} by {{artist}}"], capture_output=True,
                           text=True, timeout=3)
        return f"{r.stdout.strip()}." if r.returncode == 0 and r.stdout.strip() else "Nothing is playing."
    m = re.fullmatch(r"(go to |switch to |open )?workspace (\d|one|two|three|four|five|six|seven|eight|nine|ten)", low)
    if m:
        n = _NUM.get(m[2], m[2])
        _hypr(f'hl.dsp.focus({{ workspace = "{n}" }})')
        return f"Workspace {n}."
    m = re.fullmatch(r"(open|launch|start) (the |my )?([a-z0-9 .+-]{2,30}?)( app)?", low)
    if m and not re.search(r"\b(and|then|in|on|with|to|website|site|file|folder|tab|sandbox)\b", m[3]):
        title = _launch(m[3])
        if title:
            return f"Opening {title}."
    return None


# ---------------------------------------------------------------- mic
class Mic:
    def __init__(self, ec=False):
        import sounddevice as sd
        # raw mic ("pipewire" -> default source) for the wake word and requests: the AEC's noise
        # suppression flattens the voice too much for openWakeWord. The echo-cancelled mic
        # ("pulse" + PULSE_SOURCE from ensure_aec) is only for hearing you over Jarvis.
        dev = "pulse" if ec else "pipewire"
        self.stream = sd.InputStream(samplerate=RATE, channels=1, dtype="int16", device=dev)
        self.stream.start()

    def read(self, n):
        return self.stream.read(n)[0][:, 0]

    def flush(self):
        n = self.stream.read_available
        if n:
            self.stream.read(n)

    def close(self):
        self.stream.stop()
        self.stream.close()


def record_utterance(mic, ev, max_s=30, start_timeout=None, end_silence=None, partials=True, abort=None, prefix=None):
    """Record until ~1 s of silence after speech (energy endpointing, adaptive noise floor).
    Streams mic level and ~1/s partial transcripts to the UI."""
    start_timeout = START_TIMEOUT if start_timeout is None else start_timeout
    end_silence = END_SILENCE if end_silence is None else end_silence
    chunks, floor, spoke, quiet, busy = [], None, False, 0.0, threading.Event()
    if prefix is not None:  # the user already started talking (barge-in)
        chunks, spoke, floor = [prefix], True, 0.004  # no quiet lead-in to measure: use the minimum threshold
    t0 = last_partial = time.time()
    while time.time() - t0 < max_s and not (abort and abort.is_set()):
        x = mic.read(REC_CHUNK)
        chunks.append(x)
        rms = float(np.sqrt(np.mean((x.astype(np.float32) / 32768) ** 2)))
        ev.emit(level=round(min(1.0, rms * 12), 3))
        if not spoke:
            floor = rms if floor is None else min(floor * 1.05 + 1e-5, rms)
        if rms > max(0.012, floor * 3):
            spoke, quiet = True, 0.0
        elif spoke:
            quiet += REC_CHUNK / RATE
            if quiet >= end_silence:
                break
        elif time.time() - t0 > start_timeout:
            return None
        if partials and spoke and time.time() - last_partial > 1.0 and not busy.is_set():
            last_partial = time.time()
            busy.set()
            snap = np.concatenate(chunks).astype(np.float32) / 32768

            def partial():
                try:
                    ev.emit(transcript=transcribe(snap), final=False)
                finally:
                    busy.clear()
            threading.Thread(target=partial, daemon=True).start()
    while busy.is_set():
        time.sleep(0.02)
    ev.emit(level=0.0)
    return np.concatenate(chunks).astype(np.float32) / 32768 if spoke else None


# ---------------------------------------------------------------- panic stop
def kill_children():
    """SIGTERM every process carrying JARVIS_CHILD (claude -p, its tools, the desktop MCP, ydotool, pw-play)."""
    STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
    STOP_FILE.touch()
    me, n = os.getpid(), 0
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            if int(pid) != me and b"JARVIS_CHILD=1" in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
                os.kill(int(pid), signal.SIGTERM)
                n += 1
        except (OSError, ValueError):
            pass
    return n


# ---------------------------------------------------------------- pipeline
class Jarvis:
    """Owns the event channel and the mic; handles socket commands (listen, point, confirm, stop)."""

    def __init__(self, serve=True):
        self.mic_lock, self._mic, self._mic_ec = threading.RLock(), None, None
        self.trigger, self.pending = threading.Event(), {}
        self.ev = Events(serve=serve, on_cmd=self.on_cmd)

    def mic(self):
        if self._mic is None:
            self._mic = Mic()
        return self._mic

    def mic_ec(self):
        if self._mic_ec is None:
            self._mic_ec = Mic(ec=True)
        return self._mic_ec

    def close(self):
        for m in (self._mic, self._mic_ec):
            if m:
                m.close()
        self.ev.close()

    def on_cmd(self, msg):
        cmd = msg["cmd"]
        if cmd == "listen":
            self.trigger.set()
        elif cmd == "point" and isinstance(msg.get("point"), dict):
            self.ev.emit(point=msg["point"])
        elif cmd == "confirm_request":
            threading.Thread(target=self.confirm_flow, args=(msg,), daemon=True).start()
        elif cmd == "confirm":
            self.answer(msg.get("id"), bool(msg.get("ok")))
        elif cmd == "stop":
            threading.Thread(target=self.stop, daemon=True).start()

    # -- confirmation of risky desktop actions (requested by desktop_mcp.py)
    def answer(self, cid, ok):
        ids = [cid] if cid in self.pending else list(self.pending)[-1:] if cid is None else []
        for i in ids:
            p = self.pending[i]
            if not p["done"].is_set():
                p["ok"] = ok
                p["done"].set()

    def confirm_flow(self, msg, timeout=28):
        cid, action = msg.get("id"), msg.get("action") or "do that"
        p = self.pending[cid] = {"done": threading.Event(), "ok": False}
        deadline, prev = time.time() + timeout, self.ev.st["state"]
        self.ev.emit(state="confirm", confirm={"id": cid, "action": action, "detail": msg.get("detail", ""),
                                               "point": msg.get("point")})
        notify(f"❓ {action}? Say yes or no (or jarvis.py --yes / --no)")
        try:
            with self.mic_lock:
                speak(f"Should I {action}?")
                for attempt in range(3):
                    if p["done"].is_set() or time.time() > deadline:
                        break
                    self.mic().flush()
                    audio = record_utterance(self.mic(), self.ev, max_s=6, start_timeout=6, partials=False,
                                             abort=p["done"])
                    said = transcribe(audio) if audio is not None and not p["done"].is_set() else ""
                    print(f"[jarvis] confirm {cid}: heard {said!r}", flush=True)
                    if NO.search(said):
                        self.answer(cid, False)
                    elif YES.search(said):
                        self.answer(cid, True)
                    elif said and attempt < 2:
                        speak("Please say yes or no.")
        except Exception as e:  # no mic etc.: still allow the hotkeys
            print(f"[jarvis] confirm listen failed: {e}", file=sys.stderr, flush=True)
        p["done"].wait(max(0.0, deadline - time.time()))
        ok = p["done"].is_set() and p["ok"]
        self.pending.pop(cid, None)
        self.ev.emit(confirm_result={"id": cid, "ok": ok})
        beep((660, 990) if ok else (660, 440))
        if not self.pending:  # another confirmation may have started meanwhile
            self.ev.emit(confirm=None, state="thinking" if prev == "confirm" else prev)

    def stop(self):
        for p in self.pending.values():
            p["ok"] = False
            p["done"].set()
        kill_children()
        self.ev.emit(state="idle", confirm=None)
        notify("⏹ Stopped")
        speak("Stopped.")

        def rewarm():  # --stop killed the warm model processes too; start fresh ones in the background
            time.sleep(1.5)
            for tier in (FAST, SMART):
                tier.warm()
        threading.Thread(target=rewarm, daemon=True).start()

    # -- one request
    def respond(self, text):
        ev = self.ev
        ev.emit(state="thinking")
        notify(f"🤔 {text}")
        shot, t = None, time.time()
        reply = local_command(text)
        if reply is not None:
            print(f"[jarvis] local {time.time() - t:.2f}s", flush=True)
            _history.append((text, reply, "local"))
        else:
            shot = screenshot() if SCREEN_WORDS.search(text) else None
            if shot and BACKEND == "api" and not API_VISION:
                shot = None  # the model can't look at it
            where = f"A screenshot of my screen is at {shot[1]}, 1280px wide. Read it." if shot and BACKEND == "claude" \
                else "The picture is a screenshot of my screen, 1280px wide."
            prompt = SCREEN_PROMPT.format(shot=where) + text if shot else text
            reply, _ = ask_model(prompt, smart=True if shot else None, image=shot[1] if shot else None)
        if reply is None:  # panic-stopped
            ev.emit(state="idle")
            return False
        m = POINT_RE.search(reply)
        if m and POINT:
            ev.emit(point={"screen": shot[0] if shot else m[1], "x": int(m[2]), "y": int(m[3]),
                           "w": 1280, "h": shot[2] if shot else None, "label": m[4].strip()})
        spoken = re.sub(r"\[[^\]]*\d+\s*,?\s+\d+[^\]]*\]", "", POINT_RE.sub("", reply))  # strip tags, also malformed ones
        spoken = re.sub(r"[*_#`]", "", spoken)  # and stray markdown
        spoken = re.sub(r"\s{2,}", " ", spoken).strip()
        print(f"Jarvis: {spoken}", flush=True)
        ev.emit(reply=spoken)
        ev.emit(state="speaking")
        heard = self.speak_interruptible(spoken)
        ev.emit(state="idle")
        if heard is not None:
            return heard  # user talked over Jarvis: their audio so far
        return not STOP_FILE.exists()

    def speak_interruptible(self, text, min_s=0.25):
        """Play text; if the user talks over it (>= min_s of speech), stop and return what was heard."""
        if not text:
            return None
        if os.environ.get("JARVIS_QUIET"):
            return None
        pieces, rate = synth_pieces(text)
        p = Playback(pieces, rate)
        p.started.wait(15)
        # tell the overlay when the audio started and how long it lasts (rolling captions):
        # estimated from the first sentence now, exact once synthesis finishes
        t0_ms, first = p.t0_ms or int(time.time() * 1000), sentences(text)[:1]
        est = p.first_samples * 1000 / rate * len(text) / max(1, len(first[0]) if first else len(text))
        self.ev.emit(speak={"t0": t0_ms, "dur": int(est)})

        def exact():
            p.done.wait()
            if p.poll() is None or p.samples:
                self.ev.emit(speak={"t0": t0_ms, "dur": p.dur_ms})
        threading.Thread(target=exact, daemon=True).start()
        if not (BARGE_IN and (_aec or p.headphones)):
            p.wait()
            return None
        with self.mic_lock:
            mic = self.mic() if p.headphones else self.mic_ec()  # no echo on headphones
            mic.flush()
            t0, ring, loud, floor, peak = time.time(), [], 0.0, None, 0.0
            while p.poll() is None:
                x = mic.read(REC_CHUNK)
                ring = (ring + [x])[-25:]  # keep ~1 s so the start of the sentence isn't lost
                rms = float(np.sqrt(np.mean((x.astype(np.float32) / 32768) ** 2)))
                self.ev.emit(level=round(min(1.0, rms * 12), 3))
                floor = rms if floor is None else min(floor * 1.02 + 1e-5, rms)
                peak = max(peak, rms)
                if time.time() - t0 > 0.3 and rms > max(BARGE_LEVEL, floor * 4):
                    loud += REC_CHUNK / RATE
                    if loud >= min_s:
                        p.kill()
                        print(f"[jarvis] interrupted (mic {rms:.3f})", flush=True)
                        return np.concatenate(ring)  # raw int16: record_utterance scales it
                else:
                    loud = max(0.0, loud - REC_CHUNK / RATE / 2)
        print(f"[jarvis] (mic peak while speaking {peak:.3f}, interrupt at {BARGE_LEVEL})", flush=True)
        return None

    def listen_and_respond(self, follow=False, prefix=None):
        """One turn. Returns True to keep listening, or the user's audio if they interrupted Jarvis."""
        ev = self.ev
        ev.emit(state="listening")
        if prefix is not None:
            pass  # already listening: the user is talking over Jarvis
        elif follow:
            beep((990,))  # short, softer cue: still listening
        else:
            beep()
            notify("🎙️ Listening…")
        with self.mic_lock:
            self.mic().flush()  # drop audio buffered while Jarvis was talking (a barge-in's start is in prefix)
            audio = record_utterance(self.mic(), ev, start_timeout=FOLLOWUP if follow else None, prefix=prefix)
        if audio is None:
            if not follow:
                beep((660, 440))
            ev.emit(state="idle")
            return False
        ev.emit(state="transcribing")
        t = time.time()
        text = transcribe(audio)
        print(f"You: {text}   [stt {time.time() - t:.2f}s]", flush=True)
        ev.emit(transcript=text, final=True)
        if not text:
            ev.emit(state="idle")
            return False
        if BYE.search(text) and len(text.split()) <= 5:
            ev.emit(reply="Okay.", state="speaking")
            speak("Okay.")
            ev.emit(state="idle")
            return False
        r = self.respond(text)
        if isinstance(r, np.ndarray):
            return r
        return bool(r) and FOLLOWUP > 0

    def run_wake(self, threshold):
        import openwakeword.utils
        from openwakeword.model import Model
        res = Path(openwakeword.__file__).parent / "resources/models"
        if not (res / "hey_jarvis_v0.1.onnx").exists():
            openwakeword.utils.download_models(["hey_jarvis"])
        oww = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
        if ensure_aec():
            print("[jarvis] echo cancellation on: you can talk over Jarvis", flush=True)
        whisper()  # preload so the first answer is fast
        for tier in (FAST, SMART):  # pay the start-up time now, not on the first question
            threading.Thread(target=tier.warm, daemon=True).start()
        if TTS == "kokoro":
            try:
                kokoro().create("Ready.", voice=_kokoro_style(), speed=KOKORO_SPEED, lang="en-us")  # warm up
            except Exception as e:
                print(f"[jarvis] kokoro unavailable ({e}); using piper", file=sys.stderr, flush=True)
        print("[jarvis] waiting for 'hey jarvis' (or hotkey)…", flush=True)
        self.ev.emit(state="idle")
        while True:
            with self.mic_lock:
                x = self.mic().read(WAKE_CHUNK)
            if max(oww.predict(x).values()) > threshold or self.trigger.is_set():
                self.trigger.clear()
                try:
                    STOP_FILE.unlink(missing_ok=True)
                    r = self.listen_and_respond()
                    while r is not False and r is not None:  # conversation mode: no wake word for follow-ups
                        r = self.listen_and_respond(follow=True, prefix=r if isinstance(r, np.ndarray) else None)
                except Exception as e:
                    print(f"[jarvis] error: {e}", file=sys.stderr, flush=True)
                    self.ev.emit(state="idle")
                oww.reset()
                self.mic().flush()


def send_cmd(msg):
    s = connect_daemon()
    if not s:
        return False
    s.sendall((json.dumps(msg) + "\n").encode())
    s.close()
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--wake", action="store_true")
    g.add_argument("--once", action="store_true")
    g.add_argument("--text")
    g.add_argument("--stt", metavar="WAV")
    g.add_argument("--yes", action="store_true", help="confirm the pending desktop action")
    g.add_argument("--no", action="store_true", help="refuse the pending desktop action")
    g.add_argument("--stop", action="store_true", help="panic stop")
    ap.add_argument("--threshold", type=float, default=0.4, help="wake-word score threshold")
    ap.add_argument("--length-scale", type=float, help=f"Piper speech speed (default {LENGTH_SCALE}; >1 slower)")
    a = ap.parse_args()
    if a.length_scale:
        globals()["LENGTH_SCALE"] = a.length_scale

    if a.stt:
        whisper()
        for run in ("cold", "warm"):
            t = time.time()
            text = transcribe(a.stt)
            print(f"[{run} {time.time() - t:.2f}s] {text}")
        return
    if a.yes or a.no:
        if not send_cmd({"cmd": "confirm", "id": None, "ok": bool(a.yes)}):
            sys.exit("no Jarvis running")
        return
    if a.stop:
        n = kill_children()
        if not send_cmd({"cmd": "stop"}):  # the daemon speaks "Stopped." itself
            Events(serve=False).emit(state="idle", confirm=None)
            speak("Stopped.")
        return print(f"stopped ({n} processes killed)")
    if a.wake:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # systemctl stop -> clean up socket
        j = Jarvis()
        try:
            j.run_wake(a.threshold)
        except (KeyboardInterrupt, SystemExit):
            pass
        finally:
            j.close()
        return

    if a.once and send_cmd({"cmd": "listen"}):  # hotkey while the daemon runs: it has whisper loaded
        return
    daemon = connect_daemon()
    if daemon:
        daemon.close()
    j = Jarvis(serve=daemon is None)  # with a daemon running, it handles confirmations
    try:
        if a.text:
            j.ev.emit(transcript=a.text, final=True, reply="", point=None)
            j.respond(a.text)
        else:
            j.listen_and_respond()
    finally:
        j.close()


if __name__ == "__main__":
    main()
