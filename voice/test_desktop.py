"""Offline tests for the desktop MCP safety rules, coordinate maths, confirmation round trip and panic stop.
Run:  JARVIS_QUIET=1 .venv/bin/python -m unittest test_desktop -v   (uses a private socket dir, no sound)"""
import os, subprocess, sys, tempfile, threading, time, unittest, unittest.mock
from pathlib import Path

os.environ["JARVIS_RUNTIME"] = tempfile.mkdtemp(prefix="jarvis-test-")
os.environ["JARVIS_QUIET"] = "1"
os.environ["JARVIS_ACTIONS_LOG"] = os.path.join(os.environ["JARVIS_RUNTIME"], "actions.log")
import desktop_mcp as d  # noqa: E402
import jarvis  # noqa: E402

HERE = Path(__file__).resolve().parent
MON = {"id": 0, "name": "eDP-1", "x": 0, "y": 0, "width": 2560, "height": 1600, "scale": 2, "transform": 0}
WIN = lambda cls, title="": {"class": cls, "title": title, "address": "0x1"}  # noqa: E731


class VisibleWindows(unittest.TestCase):
    """Hyprland leaves "id" out of special workspaces, so visibility goes by workspace name."""
    def visible(self, special):
        win = lambda t, ws: {**WIN("kitty", t), "workspace": ws, "at": [0, 0], "size": [100, 100],  # noqa: E731
                             "floating": True, "focusHistoryID": 0}
        mon = {**MON, "activeWorkspace": {"id": 1, "name": "1"}, "specialWorkspace": {"name": special}}
        data = {"monitors": [mon], "clients": [win("shown", {"id": 1, "name": "1"}), win("other", {"id": 2, "name": "2"}),
                                               win("hidden", {"name": "special:minimized"})]}
        with unittest.mock.patch.object(d, "hypr", data.get):
            return [c["title"] for c in d.visible_windows()]

    def test_minimized_window_is_not_visible(self):
        self.assertEqual(self.visible(""), ["shown"])

    def test_open_special_workspace_is_visible(self):
        self.assertEqual(self.visible("special:minimized"), ["shown", "hidden"])


class Rules(unittest.TestCase):
    def test_secrets(self):
        for s in ["123456", "4111 1111 1111 1111", "Hunter2!x", "sk-ant-abc123def456ghi789jk", "12-34-56"]:
            self.assertTrue(d.looks_secret(s), s)
        for s in ["hello world", "https://github.com/x?a=1", "~/Downloads/file.pdf", "me@example.com",
                  "Meeting at 5 pm tomorrow", "github.com", "1234 5678 9012 3456 is my number"]:
            self.assertFalse(d.looks_secret(s), s)

    def test_hard_refusals(self):
        with self.assertRaises(d.Refused):
            d.check("click", windows=[WIN("Bitwarden", "My vault")])
        with self.assertRaises(d.Refused):
            d.check("click", windows=[WIN("chromium", "Bitwarden Password Manager — Chromium")])
        with self.assertRaises(d.Refused):
            d.check("open", why="open ~/Documents/Keys")
        with self.assertRaises(d.Refused):
            d.check("run “kitty --directory ~/.ssh”")
        with self.assertRaises(d.Refused):
            d.check("type", text="482913", windows=[WIN("firefox")])
        with self.assertRaises(d.Refused):
            d.check("type", text="my name", why="fill the password field", windows=[WIN("firefox")])

    def test_no_confirm_needed(self):
        self.assertFalse(d.check("click", why="open Downloads folder", windows=[WIN("org.gnome.Nautilus", "Home")]))
        self.assertFalse(d.check("type", text="weather in mumbai", windows=[WIN("firefox", "New Tab")]))
        self.assertFalse(d.check("key", key="ctrl+l", windows=[WIN("firefox", "New Tab")]))

    def test_confirm_needed_denied_without_daemon(self):
        cases = [dict(why="click Send"), dict(why="x", risky=True), dict(key="Return", windows=[WIN("thunderbird")]),
                 dict(key="Return", windows=[WIN("kitty", "zsh")]), dict(text="ls", windows=[WIN("kitty", "zsh")]),
                 dict(key="ctrl+w", windows=[WIN("firefox")]), dict(force_confirm=True),
                 dict(why="ok", windows=[WIN("firefox", "Checkout — Amazon")])]
        for kw in cases:
            with self.assertRaises(d.Denied, msg=kw) as cm:
                d.check("act", **kw)
            self.assertIn("not running", str(cm.exception))

    def test_open_app_only_bare_installed_apps_skip_confirmation(self):
        with unittest.mock.patch.object(d, "installed_commands", lambda: {"firefox", "kitty", "python3"}):
            self.assertTrue(d.plain_app("firefox"))
            for c in ["kitty -e ls", "python3 x.py", "./firefox", "/tmp/firefox", "firefox;ls", "firefox\nls", "$(ls)",
                      "A=1 firefox", "not-installed", "sudo", ""]:
                self.assertFalse(d.plain_app(c), c)
            with unittest.mock.patch.object(d, "dispatch", return_value="ok") as run:
                self.assertEqual(d.open_app("firefox"), "launched firefox")
                self.assertTrue(d.open_app("python3 x.py").startswith("NOT DONE"))
                self.assertEqual(run.call_count, 1)

    def test_typed_text_is_not_logged(self):
        with unittest.mock.patch.object(d, "active_window", lambda: None), \
                unittest.mock.patch.object(d, "ydotool", lambda *a: None):
            self.assertTrue(d.type_text("Hunter2!x", "login").startswith("REFUSED"))
            self.assertEqual(d.type_text("private words", "search"), "ok")
        log = d.LOG.read_text()
        self.assertNotIn("Hunter2!x", log)
        self.assertNotIn("private words", log)

    def test_coords(self):
        self.assertEqual(d.shot_height(MON), 800)
        self.assertEqual(d.to_logical(MON, 640, 400), (640, 400))
        m2 = dict(MON, name="HDMI-A-1", x=1280, y=0, width=3840, height=2160, scale=1.5)  # 2560x1440 logical
        self.assertEqual(d.shot_height(m2), 720)
        self.assertEqual(d.to_logical(m2, 640, 360), (1280 + 1280, 720))
        self.assertEqual(d.to_shot(m2, 2560, 720), (640, 360))
        rot = dict(MON, transform=1)  # portrait
        self.assertEqual(d.logical_size(rot), (800, 1280))

    def test_keys(self):
        self.assertEqual(d.combo_codes("ctrl+l"), ["29:1", "38:1", "38:0", "29:0"])
        self.assertEqual(d.combo_codes("Return"), ["28:1", "28:0"])
        with self.assertRaises(ValueError):
            d.combo_codes("hyper+zz")

    def test_guarded_logs(self):
        out = d.guarded("click", {"x": 1}, "test", lambda: "done", "click", windows=[WIN("Bitwarden")])
        self.assertTrue(out.startswith("REFUSED"))
        self.assertIn('"tool": "click"', d.LOG.read_text().splitlines()[-1])


class ConfirmRoundTrip(unittest.TestCase):
    """A Jarvis socket server in-process; mic/STT stubbed so only the --yes/--no hotkeys answer."""

    @classmethod
    def setUpClass(cls):
        def fake_record(mic, ev, abort=None, **kw):
            abort.wait(8)
            return None
        jarvis.record_utterance = fake_record
        jarvis.Jarvis.mic = lambda self: type("M", (), {"flush": lambda s: None})()
        cls.j = jarvis.Jarvis(serve=True)

    @classmethod
    def tearDownClass(cls):
        cls.j.ev.close()

    def cli(self, *args):
        subprocess.run([sys.executable, str(HERE / "jarvis.py"), *args], check=True, env=os.environ)

    def ask(self, answer):
        res = {}
        t = threading.Thread(target=lambda: res.update(r=d.confirm("click Send", {"screen": "eDP-1", "x": 1, "y": 2})))
        t.start()
        for _ in range(50):
            if self.j.ev.st["state"] == "confirm":
                break
            time.sleep(0.05)
        self.assertEqual(self.j.ev.st["state"], "confirm")
        self.assertEqual(self.j.ev.st["confirm"]["action"], "click Send")
        if answer:
            self.cli(answer)
        t.join(35)
        return res["r"]

    def test_yes(self):
        self.assertEqual(self.ask("--yes"), (True, "user said yes"))
        self.assertIsNone(self.j.ev.st["confirm"])

    def test_no(self):
        self.assertEqual(self.ask("--no")[0], False)

    def test_timeout(self):
        ok, why = d.confirm("delete everything", timeout=1.5)
        self.assertFalse(ok)
        self.assertIn("no answer", why)
        for _ in range(100):  # let the daemon side finish before the next test
            if not self.j.pending and self.j.ev.st["confirm"] is None:
                break
            time.sleep(0.05)

    def test_point_cmd(self):
        d.show_point(MON, 10, 20, "Click Save")
        time.sleep(0.2)
        self.assertEqual(self.j.ev.st["point"]["label"], "▶ Click Save")

    def test_panic_stop(self):
        victim = subprocess.Popen(["sleep", "60"], env={**os.environ, "JARVIS_CHILD": "1"})
        res = {}
        t = threading.Thread(target=lambda: res.update(r=d.confirm("send mail")))
        t.start()
        time.sleep(0.5)
        self.cli("--stop")
        t.join(10)
        self.assertEqual(victim.wait(5), -15)
        self.assertEqual(res["r"][0], False)
        time.sleep(0.3)
        self.assertEqual(self.j.ev.st["state"], "idle")


if __name__ == "__main__":
    unittest.main()
