"""Offline tests for the free-model backend, against a fake API server.
Run:  JARVIS_QUIET=1 .venv/bin/python -m unittest test_api_model -v"""
import json, os, sys, tempfile, threading, time, unittest, unittest.mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("JARVIS_RUNTIME", tempfile.mkdtemp(prefix="jarvis-test-"))
os.environ["JARVIS_QUIET"] = "1"
os.environ.setdefault("JARVIS_ACTIONS_LOG", os.path.join(os.environ["JARVIS_RUNTIME"], "actions.log"))
import desktop_mcp as d  # noqa: E402
from api_model import ApiModel, DesktopTools  # noqa: E402

HERE = Path(__file__).resolve().parent


def call(name, args, id="c1", **extra):
    return {"content": None, "tool_calls": [{"id": id, "type": "function", **extra,
                                             "function": {"name": name, "arguments": json.dumps(args)}}]}


class FakeTools:
    specs = [{"type": "function", "function": {"name": "click", "parameters": {}}}]

    def __init__(self, shot=None):
        self.calls, self.shot = [], shot

    def start(self):
        pass

    def call(self, name, args):
        self.calls.append((name, args))
        return "ok", self.shot if name == "screenshot" else None


class Api(unittest.TestCase):
    def setUp(self):
        self.replies, self.seen, self.delay = [], [], 0
        test = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                test.seen.append((dict(self.headers), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                time.sleep(test.delay)
                r = test.replies.pop(0)
                code, body = (r, {"error": "x"}) if isinstance(r, int) else (200, {"choices": [{"message": r}]})
                data = json.dumps(body).encode()
                try:
                    self.send_response(code)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass

            def log_message(self, *a):
                pass
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.stop = Path(tempfile.mkdtemp()) / "stopped"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def model(self, **kw):
        return ApiModel("smart", "m", "be brief", f"http://127.0.0.1:{self.srv.server_port}/v1", stop_file=self.stop, **kw)

    def test_reply_key_and_history(self):
        self.replies = [{"content": "<think>hmm</think>Hello."}, {"content": "Again."}]
        m = self.model(key="k", params={"reasoning_effort": "none"})
        self.assertEqual(m.ask("hi"), "Hello.")
        self.assertEqual(m.ask("more"), "Again.")
        head, body = self.seen[1]
        self.assertEqual(head["Authorization"], "Bearer k")
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertEqual([x["content"] for x in body["messages"]], ["be brief", "hi", "Hello.", "more"])

    def test_tool_loop_sends_result_and_latest_screenshot_only(self):
        png = Path(tempfile.mkdtemp()) / "s.png"
        png.write_bytes(b"png")
        tools = FakeTools(str(png))
        self.replies = [call("screenshot", {}, extra_content={"signature": "s"}), call("click", {"x": 1}),
                        call("screenshot", {}), {"content": "Done."}]
        self.assertEqual(self.model(tools=tools).ask("click it", image=str(png)), "Done.")
        self.assertEqual([c[0] for c in tools.calls], ["screenshot", "click", "screenshot"])
        last = self.seen[-1][1]["messages"]
        self.assertEqual(sum(isinstance(m["content"], list) for m in last), 1)
        self.assertEqual(last[2]["tool_calls"][0]["extra_content"], {"signature": "s"})  # Gemini needs this back
        self.assertEqual(last[3], {"role": "tool", "tool_call_id": "c1", "content": "ok"})

    def test_bad_arguments_are_reported_to_the_model(self):
        bad = call("click", {})
        bad["tool_calls"][0]["function"]["arguments"] = "{oops"
        tools = FakeTools()
        self.replies = [bad, {"content": "Sorry."}]
        self.assertEqual(self.model(tools=tools).ask("x"), "Sorry.")
        self.assertEqual(tools.calls, [])
        self.assertTrue(self.seen[-1][1]["messages"][-1]["content"].startswith("ERROR"))

    def test_never_ending_tool_calls_stop(self):
        self.replies = [call("click", {"x": 1})] * 50
        self.assertIn("too many steps", self.model(tools=FakeTools()).ask("x"))

    def test_errors_are_spoken(self):
        self.replies = [429, 404, 401]
        m = self.model()
        with unittest.mock.patch("sys.stderr"):
            self.assertIn("limit", m.ask("x"))
            self.assertIn("isn't available", m.ask("x"))
            self.assertIn("key", m.ask("x"))
        dead = ApiModel("fast", "m", "p", "http://127.0.0.1:9/v1", stop_file=self.stop)
        self.assertIn("can't reach", dead.ask("x"))

    def test_panic_stop_mid_request_runs_no_tool(self):
        self.replies, self.delay, tools = [call("click", {"x": 1})], 1.0, FakeTools()
        threading.Timer(0.3, self.stop.touch).start()
        t = time.time()
        self.assertIsNone(self.model(tools=tools).ask("click it"))
        self.assertLess(time.time() - t, 0.8)
        self.stop.unlink()  # as the daemon does on the next request, before the old reply arrives
        time.sleep(1.2)
        self.assertEqual(tools.calls, [])


class RealTools(unittest.TestCase):
    def test_desktop_tools_apply_the_safety_rules(self):
        t = DesktopTools([sys.executable, str(HERE / "desktop_mcp.py")], {**os.environ, "JARVIS_CHILD": "1"})
        try:
            t.start()
            self.assertIn("click", [s["function"]["name"] for s in t.specs])
            out, shot = t.call("open_app", {"command": "python3 x.py", "why": "test"})
            self.assertTrue(out.startswith("NOT DONE"), out)
            self.assertIsNone(shot)
            t.p.kill(), t.p.wait()  # --stop kills it; the next call starts a new one
            self.assertTrue(t.call("open_app", {"command": "python3 x.py"})[0].startswith("NOT DONE"))
        finally:
            t.close()

    def test_confirm_all_covers_input_but_not_focusing(self):
        with unittest.mock.patch.object(d, "CONFIRM_ALL", True), \
                unittest.mock.patch.object(d, "confirm", return_value=(False, "no")) as ask:
            self.assertTrue(d.guarded("click", {}, "harmless", lambda: "ok", "click").startswith("NOT DONE"))
            self.assertEqual(ask.call_count, 1)
            self.assertEqual(d.guarded("focus_window", {}, "harmless", lambda: "ok", "focus"), "ok")


if __name__ == "__main__":
    unittest.main()
