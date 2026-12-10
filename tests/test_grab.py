#!/usr/bin/env python3
"""memory_grab: the fw13 grab tool on the owner's instance (grabclient.py, mcpserver.py).

Imports the real app against a throwaway data dir, with MEMORY_GRAB_URL pointing at a
mock llm-gate in a thread, and drives MCP in-process. Needs the app's venv, no service:

    /opt/claude-memory/venv/bin/python tests/test_grab.py
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="memgrab-"))
DATA = TMP / "data"
DATA.mkdir()
subprocess.run(["git", "init", "-q", str(DATA)], check=True)
for k, v in (("user.name", "t"), ("user.email", "t@t")):
    subprocess.run(["git", "-C", str(DATA), "config", k, v], check=True)
(DATA / "protocol.md").write_text("# P\n\n## Rules\nkeep\n", encoding="utf-8")
(DATA / "infra.md").write_text("# Infra\n\n## Gate\nthe gate key class is vault-only\n",
                               encoding="utf-8")
(DATA / "notes.md").write_text("# Notes\n\n## Misc\nnothing about it\n", encoding="utf-8")
subprocess.run(["git", "-C", str(DATA), "add", "-A"], check=True)
subprocess.run(["git", "-C", str(DATA), "commit", "-qm", "seed"], check=True)

KEY = "k-" + os.urandom(6).hex()
KEYFILE = TMP / "grab.key"
KEYFILE.write_text(KEY + "\n", encoding="utf-8")
READY = {"llm_available": True, "grab": {"enabled": True, "breaker_open": False}}
MOCK = {"health": READY, "delay": 0.0, "exported": "2999-01-01T00:00:00Z"}
REQS = []
SEEN = []                                 # every path asked for, before the key check


class Gate(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth(self):
        if self.headers.get("Authorization") != "Bearer " + KEY:
            self._send(401, {"error": "unauthorized"})
            return False
        return True

    def do_GET(self):
        SEEN.append(self.path)
        if not self._auth():
            return
        REQS.append(("GET", self.path, None))
        if MOCK.get("redirect") and self.path == "/v1/vault/health":
            self.send_response(302)
            self.send_header("Location", GATE_URL + "/stolen")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/v1/vault/health":
            return self._send(200, MOCK["health"])
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._auth():
            return
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        REQS.append(("POST", self.path, body))
        if MOCK.get("grab_status"):
            return self._send(MOCK["grab_status"], {"error": "mock"})
        time.sleep(MOCK["delay"])
        try:
            self._send(200, {"md": "## infra § Gate\n- the gate key class is vault-only\n",
                             "mode": "llm", "n_sections": 1, "n_lines": 1,
                             "export": {"exported_utc": MOCK["exported"], "age_h": 5.0,
                                        "stale": False}})
        except OSError:
            pass                          # the client gave up (the slow case)


SRV = ThreadingHTTPServer(("127.0.0.1", 0), Gate)
threading.Thread(target=SRV.serve_forever, daemon=True).start()
GATE_URL = "http://127.0.0.1:%d" % SRV.server_address[1]

TOKEN = "t-" + os.urandom(8).hex()
os.environ.update({
    "CLAUDE_MEMORY_TOKEN": TOKEN,
    "MEMORY_DATA_DIR": str(DATA),
    "MEMORY_ENV_FILE": str(TMP / "none.env"),
    "MEMORY_AUTH_FILE": str(TMP / "auth.json"),
    "MEMORY_KEYS_FILE": str(TMP / "apikeys.json"),
    "MEMORY_OAUTH_FILE": str(TMP / "mcpoauth.json"),
    "MEMORY_MIN_CLIENT_FILE": str(TMP / "min-client"),
    "MEMORY_FLAG_DIR": str(TMP),
    "MEMORY_INSTANCE_NAME": "yu-i",
    "MEMORY_PUBLIC_URL": "https://yu-i.test",
    "MEMORY_GRAB_URL": GATE_URL,
    "MEMORY_GRAB_KEY_FILE": str(KEYFILE),
    "MEMORY_GRAB_BUDGET_S": "3",
})
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import grabclient  # noqa: E402
import main  # noqa: E402
import mcpserver  # noqa: E402

grabclient.HEARTBEAT_S = 3600.0          # the tests drive every check themselves
PASS = FAIL = 0


def check(name, got, want=True):
    global PASS, FAIL
    if got == want:
        print("PASS: %s" % name)
        PASS += 1
    else:
        print("FAIL: %s (expected %r, got %r)" % (name, want, got))
        FAIL += 1


def rpc(server, method, params=None):
    msg = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return asyncio.run(server.handle(msg, "test-grab"))


def grab(question="gate key class", server=None, **extra):
    """(text, isError, seconds) of one memory_grab call on a fresh state."""
    server = server or main.mcp
    if server.grab is not None:
        server.grab.state = "unknown"
    t0 = time.monotonic()
    out = rpc(server, "tools/call", {"name": "memory_grab",
                                     "arguments": dict({"question": question}, **extra)})
    took = time.monotonic() - t0
    res = out.get("result") or {}
    text = "".join(c.get("text", "") for c in res.get("content") or [])
    return text or json.dumps(out.get("error")), bool(res.get("isError")), took


names = [t["name"] for t in rpc(main.mcp, "tools/list")["result"]["tools"]]
check("tools/list has memory_grab", "memory_grab" in names)
init = rpc(main.mcp, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "t", "version": "1"}})
check("instructions name memory_grab first",
      "memory_grab first" in json.dumps(init.get("result") or {}))

REQS.clear()
text, err, took = grab(k=4)
posts = [r for r in REQS if r[0] == "POST"]
check("ready: no error", err, False)
check("ready: grab md returned", "the gate key class is vault-only" in text)
check("ready: header says mode=llm", "mode=llm" in text)
check("ready: one POST", len(posts), 1)
check("ready: payload", {k: posts[0][2].get(k) for k in ("q", "k", "scope", "budget_s")} if posts else None,
      {"q": "gate key class", "k": 4, "scope": "memory", "budget_s": 1.0})
check("ready: no fresh block when nothing changed after the export",
      "Changed after the fw13 export" in text, False)

MOCK["exported"] = "2000-01-01T00:00:00Z"
text, err, _ = grab()
check("fresh: block added", "Changed after the fw13 export" in text)
check("fresh: live hit from infra", "infra § Gate" in text.split("Changed after")[-1])
MOCK["exported"] = "2999-01-01T00:00:00Z"

MOCK["health"] = {"llm_available": False, "grab": {"enabled": True, "breaker_open": False}}
REQS.clear()
text, err, took = grab()
check("busy: falls back without error", err, False)
check("busy: says busy", "unavailable -- busy" in text)
check("busy: ranked hits", "infra § Gate" in text)
check("busy: no grab POST", [r for r in REQS if r[0] == "POST"], [])
MOCK["health"] = {"llm_available": True, "grab": {"enabled": True, "breaker_open": True}}
text, *_ = grab()
check("breaker open counts as busy", "unavailable -- busy" in text)
MOCK["health"] = READY

MOCK["delay"] = 6.0
text, err, took = grab()
check("slow: falls back", "took longer" in text)
check("slow: within the budget (+1.5 s)", took < 4.5, True)
check("slow: state marked busy", main.mcp.grab.state, "busy")
MOCK["delay"] = 0.0

good_url = main.mcp.grab.url
main.mcp.grab.url = "http://127.0.0.1:9"     # nothing listens there
text, err, took = grab()
check("down: falls back", "unavailable -- down" in text)
check("down: ranked hits", "infra § Gate" in text)
check("down: fast", took < 3.0, True)
main.mcp.grab.url = good_url

KEYFILE.write_text("wrong\n", encoding="utf-8")
text, *_ = grab()
check("refused key: down + reason", "refused the grab key" in text)
KEYFILE.write_text(KEY + "\n", encoding="utf-8")
text, *_ = grab()
check("new key works without a restart", "mode=llm" in text)

text, err, _ = grab(question="   ")
check("empty question is a tool error", err, True)

# critic-opus review fixes (2026-12-10)
KEYFILE.write_text("# vault-only key for llm-gate\n\n" + KEY + "\n# second comment\n", encoding="utf-8")
text, *_ = grab()
check("key file with comments: the first key line is used", "mode=llm" in text)
KEYFILE.write_text(KEY + "\n", encoding="utf-8")

MOCK["redirect"] = True
text, *_ = grab()
MOCK["redirect"] = False
check("30x is not followed", "/stolen" in SEEN, False)
check("30x: falls back with the code", "HTTP 302" in text)

for code in (400, 413, 500):
    MOCK["grab_status"] = code
    text, err, _ = grab()
    check("HTTP %d on one call: fallback" % code, "HTTP %d" % code in text and "infra § Gate" in text)
    check("HTTP %d on one call: shared state stays ready" % code, main.mcp.grab.state, "ready")
MOCK["grab_status"] = 503
grab()
check("HTTP 503 marks the shared state busy", main.mcp.grab.state, "busy")
MOCK["grab_status"] = 0

n0 = len(REQS)
grab(question="x " * 3000)
posts = [b for m, p, b in REQS[n0:] if m == "POST"]
check("a long question is cut to 2000 chars", len(posts) == 1 and len(posts[0]["q"]) <= 2000)

text, err, _ = grab(k="many")
check("non-integer k is a tool error", bool(err and "k must be" in text))

n0 = len(REQS)
grab()
gets = [p for m, p, b in REQS[n0:] if m == "GET"]
check("first call: one health GET (beat and call share it)", gets, ["/v1/vault/health"])


async def idle_run():
    g = grabclient.Grabber(GATE_URL, str(KEYFILE), 3)
    old = (grabclient.HEARTBEAT_S, grabclient.IDLE_STOP_S)
    grabclient.HEARTBEAT_S, grabclient.IDLE_STOP_S = 0.05, 0.12
    try:
        g.start()
        await asyncio.sleep(0.6)
        return g._task.done(), g.state
    finally:
        grabclient.HEARTBEAT_S, grabclient.IDLE_STOP_S = old


check("idle: the heartbeat stops and the state resets", asyncio.run(idle_run()), (True, "unknown"))

plain = mcpserver.Server(main.app, TOKEN, main.sections_of, "dad")
names = [t["name"] for t in rpc(plain, "tools/list")["result"]["tools"]]
check("instance without a grabber: no memory_grab", "memory_grab" in names, False)
out = rpc(plain, "tools/call", {"name": "memory_grab", "arguments": {"question": "x"}})
check("instance without a grabber: unknown tool", "unknown tool" in json.dumps(out))
check("memory_grab is not in TOOLS (dstokens)", "memory_grab" in mcpserver.TOOL_NAMES, False)

SRV.shutdown()
print("\n%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)