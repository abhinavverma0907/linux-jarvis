# UI events

How an overlay follows what Jarvis is doing. The Noctalia plugin uses the snapshot file.

1. **Socket** `$XDG_RUNTIME_DIR/jarvis.sock` (jarvis is the server; any number of readers;
   slow/absent readers never block it). Newline-delimited JSON, one key per event:

   ```
   {"state": "idle|listening|transcribing|thinking|speaking|confirm"}
   {"level": 0.0-1.0}                       # mic RMS, ~25/s while listening
   {"transcript": "text", "final": false}   # partials ~1/s, then final: true
   {"reply": "spoken text"}
   {"speak": {"t0": 1798000000000, "dur": 2400}}  # audio start (epoch ms) and length, for rolling captions
   {"point": {"screen": "eDP-1", "x": 640, "y": 300, "w": 1280, "h": 800, "label": "Save button", "seq": 12}}
   {"confirm": {"id": 7, "action": "click Send", "detail": "...", "point": {...}} | null}
   {"confirm_result": {"id": 7, "ok": true}}
   ```
   A `point` label starting with `▶ ` is a desktop action about to happen (quick ring); plain
   labels are explanatory answers.
   Clients may write commands as JSON lines: `{"cmd":"listen"}` (what `--once` does), `{"cmd":"stop"}`,
   `{"cmd":"confirm","id":7|null,"ok":true}`, `{"cmd":"point","point":{…}}`,
   `{"cmd":"confirm_request","id":7,"action":"…","point":{…}}` (desktop_mcp.py).
   Try it: `socat - UNIX-CONNECT:$XDG_RUNTIME_DIR/jarvis.sock`

2. **Snapshot** `$XDG_RUNTIME_DIR/jarvis/state.json`, rewritten atomically (tmp + rename) on every
   change and ≤15/s while listening:

   ```json
   {"seq": 42, "t": 1798000000000, "state": "speaking", "level": 0.0, "transcript": "where is save",
    "final": true, "reply": "Top left, next to Open.", "point": null, "confirm": null}
   ```
   `point` is `null` or the object above (x/y in the w×h screenshot's pixels — scale by
   monitor size / w); it stays until the next request starts listening.
