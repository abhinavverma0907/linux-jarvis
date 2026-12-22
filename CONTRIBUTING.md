# Contributing

Thanks for helping! Bug reports, fixes, docs and ideas are all welcome, and small pull requests are great.

## Report a bug or suggest something

Use the [issue forms](../../issues/new/choose). For a bug, the log usually tells the story:

```sh
journalctl --user -u jarvis --since "10 minutes ago"
```

**Read what you paste first.** The log contains what you said to Jarvis and what it answered, and `voice/actions.log`
contains window titles. Never share your API key.

For a security problem, see [SECURITY.md](SECURITY.md) and don't open a public issue.

## Send a pull request

1. For anything big, open an issue first so we can agree on the approach.
2. Fork the repo, create a branch, and install as described in the [README](README.md#install).
3. Make the change. Keep it to one topic.
4. Run the tests. They need no microphone, speakers or model. One of them checks the panic stop, which kills any
   Jarvis you have running, so stop yours first.

   ```sh
   systemctl --user stop jarvis
   cd voice && JARVIS_QUIET=1 .venv/bin/python -m unittest test_desktop test_api_model -v
   ```
5. Open the pull request and say what you changed and how you tried it. The tests run on it automatically.

By contributing, you agree that your work is released under the project's [MIT licence](LICENSE).

## Where things are

[docs/how-it-works.md](docs/how-it-works.md) follows one request through the code.

| file | what it does |
|---|---|
| `voice/jarvis.py` | wake word, recording, speech, choosing a model, instant commands |
| `voice/api_model.py` | free models: a client for OpenAI-style APIs |
| `voice/desktop_mcp.py` | desktop tools and **all the safety rules** |
| `noctalia-plugin/` | the orb, captions and pointer |

## Ground rules

- **Don't weaken the safety rules** in `desktop_mcp.py` without discussing it first. Changes there need a test.
- Avoid new dependencies unless they earn their place.
- Match the style around you: plain Python, short functions, comments that explain why.
- Don't commit models, logs, screenshots or keys. `.gitignore` covers the usual ones.

## Good places to start

- Support for other desktops (Sway, KDE, GNOME). The Hyprland calls are mostly in `desktop_mcp.py`.
- Languages other than English. Whisper and Kokoro support several, but the instant commands are English only.
- Trying other free models and reporting how well they work.
