#!/usr/bin/env python3
"""Fake the Jarvis voice assistant's state file to test the Noctalia overlay.

Cycles listening -> transcribing -> thinking -> speaking -> point -> idle,
writing $XDG_RUNTIME_DIR/jarvis/state.json atomically (write + rename), the
same way the real assistant does.

  fake_state.py                 # one full cycle, then idle
  fake_state.py --loop          # repeat until Ctrl-C
  fake_state.py --hold thinking # freeze in one state (Ctrl-C to stop)
  fake_state.py --point 640 400 "Click Save"   # just the pointer
  fake_state.py --hold confirm   # amber "ALLOW?" + held ring (Ctrl-C / --seconds)
  fake_state.py --act 640 400    # quick "about to click" ring while thinking
  fake_state.py --clear         # delete the state file (overlay hides)

On exit (also on Ctrl-C) the state is set back to idle.
"""
import argparse
import json
import math
import os
import random
import subprocess
import sys
import time

RUNTIME = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
DIR = os.path.join(RUNTIME, "jarvis")
PATH = os.path.join(DIR, "state.json")

seq = 0
point_seq = int(time.time()) % 100000


def screen_info():
    """Focused Hyprland output name and its logical height for w=1280."""
    try:
        mons = json.loads(subprocess.check_output(["hyprctl", "monitors", "-j"], text=True))
        mon = next((m for m in mons if m.get("focused")), mons[0])
        lw = mon["width"] / mon["scale"]
        lh = mon["height"] / mon["scale"]
        return mon["name"], round(1280 * lh / lw)
    except Exception:
        return "eDP-1", 800


SCREEN, H = screen_info()


def write(state, level=0.0, transcript="", final=False, reply="", point=None, confirm=None):
    global seq
    seq += 1
    data = {
        "seq": seq,
        "t": int(time.time() * 1000),
        "state": state,
        "level": round(max(0.0, min(1.0, level)), 3),
        "transcript": transcript,
        "final": final,
        "reply": reply,
        "point": point,
    }
    if confirm is not None:
        data["confirm"] = confirm
    os.makedirs(DIR, exist_ok=True)
    tmp = PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, PATH)


def run_for(seconds, fn, hz=20):
    end = time.time() + seconds
    while time.time() < end:
        fn(time.time())
        time.sleep(1 / hz)


def voice_level(t):
    # syllable-ish bursts
    env = max(0.0, math.sin(t * 7.0)) * (0.5 + 0.5 * math.sin(t * 1.7))
    return 0.15 + 0.8 * env * random.uniform(0.7, 1.0)


def make_point(x, y, label):
    global point_seq
    point_seq += 1
    return {"screen": SCREEN, "x": x, "y": y, "w": 1280, "h": H, "label": label, "seq": point_seq}


def cycle():
    words = "hey jarvis open the settings and turn on night light".split()
    start = time.time()

    def listen(t):
        n = min(len(words), int((t - start) / 0.35) + 1)
        write("listening", voice_level(t), " ".join(words[:n]), False)

    run_for(4.0, listen)
    sentence = "Hey Jarvis, open the settings and turn on night light."
    run_for(1.2, lambda t: write("transcribing", 0.05, sentence, False))
    run_for(3.0, lambda t: write("thinking", 0.0, sentence, True))
    reply = "Sure. Opening settings — the night light toggle is in the Display section."
    run_for(4.0, lambda t: write("speaking", 0.3 + 0.5 * abs(math.sin(t * 6)), sentence, True, reply))
    pt = make_point(1180, 60, "Click here: Night Light")
    run_for(3.0, lambda t: write("speaking", 0.3 + 0.4 * abs(math.sin(t * 5)), sentence, True,
                                 "Click the highlighted button.", pt))
    run_for(1.0, lambda t: write("idle", point=pt))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--hold", choices=["listening", "transcribing", "thinking", "speaking", "confirm"])
    ap.add_argument("--act", nargs=2, type=int, metavar=("X", "Y"))
    ap.add_argument("--point", nargs=3, metavar=("X", "Y", "LABEL"))
    ap.add_argument("--clear", action="store_true")
    ap.add_argument("--seconds", type=float, default=0, help="with --hold: stop after this long")
    args = ap.parse_args()

    if args.clear:
        try:
            os.remove(PATH)
        except FileNotFoundError:
            pass
        return

    try:
        if args.point:
            pt = make_point(int(args.point[0]), int(args.point[1]), args.point[2])
            run_for(1.0, lambda t: write("idle", point=pt))
        elif args.act:
            pt = make_point(args.act[0], args.act[1], "\u25b6 Click")
            text = "send the email"
            run_for(1.6, lambda t: write("thinking", 0.0, text, True, "", pt))
        elif args.hold == "confirm":
            cid = int(time.time()) % 100000
            confirm = {"id": cid, "action": "Click Send in Gmail",
                       "point": {"screen": SCREEN, "x": 640, "y": 420, "w": 1280, "h": H}}
            end = time.time() + args.seconds if args.seconds > 0 else float("inf")
            while time.time() < end:
                write("confirm", 0.0, "send the email to Rahul", True, "", None, confirm)
                time.sleep(0.05)
        elif args.hold:
            st = args.hold
            text = "what's the weather like tomorrow"
            reply = "Tomorrow looks clear, around 24 degrees in the afternoon."
            end = time.time() + args.seconds if args.seconds > 0 else float("inf")
            while time.time() < end:
                t = time.time()
                lvl = voice_level(t) if st in ("listening", "speaking") else 0.0
                write(st, lvl, text, st != "listening", reply if st == "speaking" else "")
                time.sleep(0.05)
        else:
            while True:
                cycle()
                if not args.loop:
                    break
    except KeyboardInterrupt:
        pass
    finally:
        write("idle")


if __name__ == "__main__":
    sys.exit(main())
