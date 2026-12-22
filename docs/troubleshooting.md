# Troubleshooting

Start with the log: `journalctl --user -u jarvis -f`. To test without the microphone, use
`voice/.venv/bin/python voice/jarvis.py --text "hello"`.

**It doesn't react to "hey Jarvis".**
Check the microphone gain first. Too high is as bad as too low, because a saturated signal ruins recognition; turn off any
"mic boost" in `alsamixer`. Then try a lower `--threshold` than 0.4 in the service file. Bluetooth headset microphones often
switch the headset to call quality, so the laptop's own microphone usually works better.

**It wakes up by itself.** Raise `--threshold`.

**It cuts me off.** Raise `JARVIS_END_SILENCE`, for example to `2.2`.

**It interrupts itself, or I can't interrupt it.**
While speaking, it logs `mic peak while speaking 0.011, interrupt at 0.02`. Set `JARVIS_BARGE_LEVEL` above the peak you see
when you are silent. `JARVIS_BARGE_IN=0` turns the feature off.

**No sound from the speakers.**
Loading echo cancellation can leave the output stuck. Jarvis restarts it, but if it happens anyway, run
`pactl suspend-sink @DEFAULT_SINK@ 1; pactl suspend-sink @DEFAULT_SINK@ 0`. `JARVIS_AEC=0` avoids echo cancellation.

**Transcription is slow, or the log says "CUDA whisper failed".**
It is running on the CPU. Check that `nvidia-smi` works and that the GPU has about 2 GB of free memory.

**"Sorry, Claude stopped unexpectedly."**
Run `claude` in a terminal and check that you are logged in. If it isn't on the service's `PATH`, set `JARVIS_CLAUDE` to
its full path.

**"I can't reach the model server."** Ollama isn't running, or `JARVIS_API_BASE` is wrong.

**The free model forgets the question or ignores its tools.**
The context is probably too short. Start Ollama with `OLLAMA_CONTEXT_LENGTH=16384`.

**The free model is very slow.** Run `ollama ps`. If it says CPU, the model isn't on your GPU: free some memory or use a
smaller model.

**Clicking and typing don't work.** Check `systemctl --user status ydotoold`, and that your user can write to `/dev/uinput`.

**Window actions fail with "hyprctl dispatch failed".** You need Hyprland 0.56 or newer.

**No orb appears.** Run `noctalia-plugin/tools/fake_state.py`. If the orb shows up then, the plugin is fine and the
assistant isn't writing its state; if not, check that the plugin is enabled.
