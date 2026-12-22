"""The brain for models other than Claude: any server with an OpenAI-style /chat/completions API.

That covers free local models (Ollama, llama.cpp) and hosted APIs with a free tier. The model gets the same
desktop tools as Claude, from desktop_mcp.py, so the same safety rules apply.
"""
import base64, json, re, subprocess, sys, threading, time

import requests

MAX_STEPS = 15  # model replies per request; stops a confused model from looping on tools
MAX_TURNS = 6  # earlier question/answer pairs sent along


class DesktopTools:
    """Minimal MCP client: runs desktop_mcp.py and calls its tools, one at a time."""

    def __init__(self, command, env):
        self.command, self.env, self.p, self.n, self.specs = command, env, None, 0, None

    def _rpc(self, method, params):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        for line in self.p.stdout:
            msg = json.loads(line)
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "tool error"))
                return msg["result"]
        raise RuntimeError("the desktop tools stopped")

    def start(self):
        if self.p and self.p.poll() is None:
            return
        self.p = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, bufsize=1, env=self.env)
        self._rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "jarvis", "version": "1"}})
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.p.stdin.flush()
        self.specs = [{"type": "function", "function": {"name": t["name"], "description": t.get("description", ""),
                                                        "parameters": t["inputSchema"]}}
                      for t in self._rpc("tools/list", {})["tools"]]

    def call(self, name, args):
        """Returns (text for the model, path of a new screenshot or None)."""
        self.start()
        r = self._rpc("tools/call", {"name": name, "arguments": args})
        text = "\n".join(c.get("text", "") for c in r["content"]) or "ok"
        if name == "screenshot" and not r.get("isError"):
            shot = json.loads(text)
            return json.dumps({k: v for k, v in shot.items() if k != "path"}, ensure_ascii=False), shot["path"]
        return text, None

    def close(self):
        if self.p and self.p.poll() is None:
            self.p.kill()
            self.p.wait()


def with_image(text, path):
    data = base64.b64encode(open(path, "rb").read()).decode()
    return {"role": "user", "content": [{"type": "text", "text": text},
                                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}]}


def drop_images(messages):
    """Keep only the text of earlier screenshots: they are out of date and expensive."""
    for m in messages:
        if isinstance(m["content"], list):
            m["content"] = m["content"][0]["text"] + " (old screenshot removed)"


class ApiModel:
    """Same interface as WarmClaude: warm(), reset() and ask()."""

    def __init__(self, name, model, prompt, base, key="", params=None, tools=None, vision=True, stop_file=None,
                 idle_reset=300):
        self.name, self.model, self.prompt, self.url = name, model, prompt, base.rstrip("/") + "/chat/completions"
        self.key, self.params, self.tools, self.vision = key, params or {}, tools, vision
        self.stop_file, self.idle_reset = stop_file, idle_reset
        self.turns, self.last, self.lock = [], 0.0, threading.Lock()
        self.local = bool(re.match(r"https?://(localhost|127\.|\[::1\])", base))

    def _post(self, messages, timeout=180, **extra):
        body = {"model": self.model, "messages": messages, **self.params, **extra}
        return requests.post(self.url, json=body, timeout=(5, timeout),
                             headers={"Authorization": f"Bearer {self.key}"} if self.key else {})

    def warm(self):
        """Load a local model into memory now. Hosted APIs need no warm-up, and it would use up free requests."""
        try:
            if self.tools:
                self.tools.start()
            if self.local:
                self._post([{"role": "user", "content": "hi"}], max_tokens=1)
        except (requests.RequestException, RuntimeError, OSError) as e:
            print(f"[jarvis] could not warm up {self.model}: {type(e).__name__}", file=sys.stderr, flush=True)

    def reset(self):
        self.turns = []

    def ask(self, text, image=None, timeout=600):
        """Reply text, or None if the user stopped Jarvis (--stop) mid-answer."""
        with self.lock:
            if time.time() - self.last > self.idle_reset:
                self.reset()  # long pause: start a fresh conversation
            t0, cancel, out = time.time(), threading.Event(), {}

            def stopped():
                try:
                    return cancel.is_set() or self.stop_file.stat().st_mtime >= t0
                except (OSError, AttributeError):
                    return False

            def work():
                try:
                    out["reply"] = self._answer(text, image, stopped)
                except requests.ConnectionError:
                    out["reply"] = "I can't reach the model server."
                except requests.Timeout:
                    out["reply"] = "The model took too long to answer."
                except Exception as e:
                    print(f"[jarvis] {self.model} failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                    out["reply"] = "Sorry, something went wrong with the model."
            t = threading.Thread(target=work, daemon=True)
            t.start()
            while t.is_alive() and not stopped() and time.time() - t0 < timeout:
                t.join(0.05)
            was_stopped, late = stopped(), t.is_alive()
            cancel.set()  # a request still in flight must not go on to use tools
            if was_stopped:
                return None
            self.last = time.time()
            return "The model took too long to answer." if late else out.get("reply")

    def _answer(self, text, image, stopped):
        messages = [{"role": "system", "content": self.prompt}]
        for you, reply in self.turns:
            messages += [{"role": "user", "content": you}, {"role": "assistant", "content": reply}]
        messages.append(with_image(text, image) if image and self.vision else {"role": "user", "content": text})
        extra = {}
        if self.tools:
            self.tools.start()
            extra["tools"] = self.tools.specs
        for _ in range(MAX_STEPS):
            r = self._post(messages, **extra)
            if stopped():
                return None
            if r.status_code != 200:
                print(f"[jarvis] {self.model}: HTTP {r.status_code} {r.text[:300]}", file=sys.stderr, flush=True)
                return {401: "The model server refused the API key.", 403: "The model server refused the API key.",
                        404: f"The model {self.model} isn't available on that server.",
                        429: "The model's free limit is used up for now. Try again in a bit.",
                        }.get(r.status_code, "Sorry, the model server returned an error.")
            m = r.json()["choices"][0]["message"]
            content = re.sub(r"<think>.*?</think>", "", m.get("content") or "", flags=re.S).strip()
            calls = m.get("tool_calls") or []
            if not calls:
                if content:
                    self.turns = (self.turns + [(text, content)])[-MAX_TURNS:]
                return content or "Sorry, I got no answer."
            messages.append({"role": "assistant", "content": content, "tool_calls": calls})
            shot = None
            for c in calls:
                if stopped():
                    return None
                name = c["function"]["name"]
                result, path = self._call(name, c["function"].get("arguments"))
                shot = path or shot
                messages.append({"role": "tool", "tool_call_id": c.get("id", ""), "content": result})
            if shot and self.vision:
                drop_images(messages)
                messages.append(with_image("Here is the screenshot you took.", shot))
        return "I couldn't finish that, it took too many steps."

    def _call(self, name, args):
        if not self.tools:
            return "ERROR: no tools in this mode", None
        try:
            args = json.loads(args or "{}") if not isinstance(args, dict) else args
            why = str(args.get("why") or "")[:160] if isinstance(args, dict) else ""
            print(f"[jarvis]   -> desktop: {name}  {' '.join(why.split())}".rstrip(), flush=True)
            return self.tools.call(name, args)
        except (ValueError, RuntimeError, OSError, KeyError) as e:
            return f"ERROR: {e}", None
