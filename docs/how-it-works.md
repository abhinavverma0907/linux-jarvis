# How it works

What happens between "hey Jarvis" and the answer. Function names are in `voice/jarvis.py` unless noted.

1. **Wake word.** `run_wake` feeds the microphone to openWakeWord in 80 ms pieces. A hotkey does the same job by sending
   `{"cmd": "listen"}` to the socket.
2. **Recording.** `record_utterance` measures the background noise and records until you have been quiet for
   1.6 seconds. About once a second it transcribes what it has so far, for the live captions.
3. **Speech to text.** `transcribe` runs Whisper on the GPU, or a smaller model on the CPU.
4. **Choosing who answers**, without an extra AI call:
   - `local_command` handles simple things instantly with patterns: time, maths, volume, media, workspaces, opening apps.
   - Words that hint at tools or live information (`SMART_WORDS`) go to the *smart* model.
   - Everything else goes to the *fast* model, which has no tools. If it answers `NEED_TOOLS`, the smart model takes over.
5. **The model.** `WarmClaude` and `ApiModel` (in `api_model.py`) have the same `ask` method.
   - Claude Code takes seconds to start, so one process per tier is kept running.
   - `ApiModel` sends requests to an OpenAI-style API and runs the tool loop itself.
   - `_history` passes recent turns along when you switch between tiers.
6. **Speaking.** `synth_pieces` turns the answer into speech one sentence at a time, so it starts before the rest is ready.
7. **Interrupting.** On speakers, Jarvis would hear itself, so `ensure_aec` sets up a PipeWire echo-cancelled
   microphone and `speak_interruptible` listens to that. On headphones there is no echo, so it uses the normal microphone.
8. **Follow-ups.** It then listens for 8 more seconds without needing the wake word.

## Pointing at the screen

Words like "where" or "button" make Jarvis take a screenshot 1280 pixels wide and send it with your question. The model ends
its answer with `[point X Y label]`. Jarvis removes that before speaking and publishes it for the overlay to draw.

## Desktop actions

`desktop_mcp.py` is a separate MCP server that both backends use. Each action goes through `guarded`:

1. `check` refuses outright (`Refused`) or decides whether you need to confirm.
2. If so, `confirm` asks the main process over the socket. That says "Should I ...?" and waits for a spoken yes or no, or
   the hotkeys. Silence means no.
3. The action runs, and the result is logged and returned to the model as text.

Everything Jarvis starts has `JARVIS_CHILD=1` in its environment, which is how `--stop` finds it all.
`ApiModel` also checks for a stop before every tool call, so a late reply can't act after you've stopped it.
