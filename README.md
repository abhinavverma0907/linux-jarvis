# Jarvis

A voice assistant for my Hyprland desktop, made by [Abhinav Verma](https://github.com/abhinavverma0907).
Say "hey Jarvis", ask something, and it answers out loud. It can point at things on the screen and, with
your permission, click and type.

Speech recognition and the voice run locally. The thinking is done by
[Claude Code](https://claude.com/claude-code), using your own login, so there is no API key to set up.

> I built this for my own laptop. It works there, but it is a personal project and has not been tested on
> many machines.

## What it does

- **Wake word or hotkey**, then a natural conversation: follow-ups need no wake word for 8 seconds.
- **Interruptible:** talk over it and it stops and listens. On laptop speakers this uses PipeWire's echo cancellation.
- **Three speeds:** simple things (time, volume, maths, opening an app) are answered instantly without AI,
  questions go to a small model that is kept running, and anything needing tools goes to your default model.
- **Points at the screen:** "where is the save button?" draws a ring around it.
- **Controls the desktop:** windows, mouse and keyboard, asking before risky actions.
- **Overlay** (optional): an animated orb with live captions, as a Noctalia plugin.

```
mic → openWakeWord → Whisper → instant command | fast model | smart model + tools → Kokoro → speaker
                                                                     │
                                              desktop_mcp.py (windows, mouse, keyboard)
```

## Requirements

- Linux with **Hyprland 0.56 or newer** (it uses the Lua dispatchers) and **PipeWire** with its PulseAudio server
- [Claude Code](https://claude.com/claude-code), installed and logged in
- An NVIDIA GPU is recommended. Without one, Whisper falls back to a smaller model on the CPU
- `grim`, `ffmpeg`, `notify-send`, `gtk-launch`, `pactl`, `wpctl` and `pw-play`
- `ydotool` for mouse and keyboard control; `brightnessctl` and `playerctl` for those voice commands
- [uv](https://docs.astral.sh/uv/) for the install below
- [Noctalia](https://github.com/noctalia-dev) only if you want the overlay

## Install

From the root of this repo:

```sh
uv venv --python 3.12 voice/.venv
uv pip install --python voice/.venv/bin/python -r voice/requirements.txt
uv pip install --python voice/.venv/bin/python --no-deps openwakeword==0.6.0

# the voice (about 350 MB)
mkdir -p voice/models/kokoro
base=https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0
curl -L --output-dir voice/models/kokoro -O $base/kokoro-v1.0.onnx -O $base/voices-v1.0.bin
```

Whisper (about 1.6 GB) and the "hey Jarvis" wake-word model download themselves on first use.

Try it:

```sh
voice/.venv/bin/python voice/jarvis.py --text "say hello in five words"   # no microphone
voice/.venv/bin/python voice/jarvis.py --once                             # one spoken request
voice/.venv/bin/python voice/jarvis.py --wake                             # wait for "hey Jarvis"
```

### Start it with your session

```sh
mkdir -p ~/.config/systemd/user
sed "s|@JARVIS_DIR@|$PWD|g" voice/jarvis.service > ~/.config/systemd/user/jarvis.service
systemctl --user daemon-reload
systemctl --user enable --now jarvis.service
journalctl --user -u jarvis -f    # logs
```

### Mouse and keyboard control

`ydotoold` needs `/dev/uinput` to be writable by your user (usually a udev rule for the `input` group). Then:

```sh
cp voice/ydotoold.service ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now ydotoold.service
```

### Hotkeys

In a Hyprland Lua config, with the path changed to your clone:

```lua
local dir = os.getenv("HOME") .. "/jarvis/voice"
local jarvis = dir .. "/.venv/bin/python " .. dir .. "/jarvis.py"
hl.bind("SUPER + ALT + J",      hl.dsp.exec_cmd(jarvis .. " --once"))  -- talk
hl.bind("SUPER + ALT + Escape", hl.dsp.exec_cmd(jarvis .. " --stop"))  -- panic stop
hl.bind("SUPER + ALT + Y",      hl.dsp.exec_cmd(jarvis .. " --yes"))   -- allow the pending action
hl.bind("SUPER + ALT + N",      hl.dsp.exec_cmd(jarvis .. " --no"))    -- refuse it
```

### Overlay

```sh
cp -r noctalia-plugin ~/.local/share/noctalia/plugins/jarvis
```

Then enable the Jarvis plugin in Noctalia. `noctalia-plugin/tools/fake_state.py` plays through every state
without the assistant running.

## Safety

Jarvis can act on your real desktop, so read this before using it.

- **Always refused:** anything involving a password manager window, text that looks like a password, one-time
  code, card number or API key, and the folders in `JARVIS_PRIVATE_DIRS`.
- **Asks first:** sending, posting, deleting, buying, installing and closing; pressing Enter in browsers, chats and
  terminals; typing in a terminal; and launching anything other than the bare name of an installed app.
- **No answer in 30 seconds means no.** `--stop` kills everything Jarvis started.
- Actions are logged to `voice/actions.log`. Typed text is recorded only as a length.

These checks are pattern matching, **not a sandbox**. Whether a click is risky is partly judged from the reason the
model gives, so a wrong or manipulated model could get past them: for example, a web page on your screen could
contain instructions aimed at the assistant. The rules also cover only Jarvis's own desktop tools; other tools
follow your Claude Code permission settings. Keep an eye on it.

**What leaves your machine:** audio does not. The text of your requests goes to Claude, except for instant commands.
A screenshot goes too when you ask about the screen (words like "where", "this" or "window" trigger one) or
when Claude needs to look before acting.

## Settings

Environment variables; for the service, add `Environment=` lines.

| variable | default | meaning |
|---|---|---|
| `JARVIS_FAST_MODEL` | `haiku` | model for quick questions |
| `JARVIS_SMART_MODEL` | your Claude Code default | model for tasks with tools |
| `JARVIS_CLAUDE_ARGS` | | extra `claude` flags, such as `--allowedTools ...` |
| `JARVIS_TTS` | `kokoro` | `kokoro` or `piper` |
| `JARVIS_KOKORO_VOICE` | `af_heart` | a voice, or a blend like `af_heart:0.6,af_bella:0.4` |
| `JARVIS_KOKORO_SPEED` | `1.0` | speaking speed |
| `JARVIS_WHISPER` | `large-v3-turbo` | Whisper model name or path |
| `JARVIS_END_SILENCE` | `1.6` | seconds of silence that end your request |
| `JARVIS_FOLLOWUP` | `8` | seconds to wait for a follow-up; `0` turns it off |
| `JARVIS_BARGE_IN` | `1` | `0` turns off interrupting by voice |
| `JARVIS_BARGE_LEVEL` | `0.02` | how loud you must be to interrupt; compare with "mic peak" in the log |
| `JARVIS_PRIVATE_DIRS` | `.ssh:.gnupg:Documents/Keys` | folders the desktop tools refuse, relative to home |

Piper is the backup voice. To use it, put `en_GB-alan-medium.onnx` and its `.json` from
[piper-voices](https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_GB/alan/medium) in `voice/models/`.

If the wake word is missed or triggers by itself, change `--threshold` (default 0.4). Also check the microphone
gain: a saturated mic hurts recognition badly.

## More

- [docs/events.md](docs/events.md): the socket and state file, for writing your own overlay
- [docs/sandbox.md](docs/sandbox.md): optional separate desktop for web tasks

Tests need no microphone or sound. The panic-stop test kills any Jarvis you have running, so stop it first:

```sh
cd voice && JARVIS_QUIET=1 .venv/bin/python -m unittest test_desktop -v
```

## Licence and credits

MIT, © 2026 Abhinav Verma. See [LICENSE](LICENSE).

- The orb follows the technique of [thinking-orbs](https://github.com/Jakubantalik/thinking-orbs) by Jakub Antalik
  (MIT); see [noctalia-plugin/LICENSE](noctalia-plugin/LICENSE).
- The pointing and orb ideas were inspired by [Atticus](https://github.com/SaarthurR/atticus-mac) for macOS.
- Built on faster-whisper, openWakeWord, Kokoro, Piper and Cua.

Dependencies and models are downloaded separately and have their own licences. In particular, openWakeWord's
pre-trained models are **CC BY-NC-SA 4.0 (non-commercial)**, and Piper and phonemizer are GPL.

Not affiliated with Anthropic or Marvel.
