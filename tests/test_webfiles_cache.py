#!/usr/bin/env python3
"""Cache-Control on the static web UI (WebFiles): ?v= assets are immutable,
the shell and unversioned files revalidate, and a revalidation gets a 304.

    python tests/test_webfiles_cache.py

In-process through mcpserver.asgi_call against a throwaway data dir; no network.
"""
import asyncio
import os
import sys
import tempfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="memwf-"))
(TMP / "data").mkdir()
os.environ.update({
    "CLAUDE_MEMORY_TOKEN": "t-webfiles",
    "MEMORY_DATA_DIR": str(TMP / "data"),
    "MEMORY_ENV_FILE": str(TMP / "none.env"),
    "MEMORY_AUTH_FILE": str(TMP / "auth.json"),
    "MEMORY_KEYS_FILE": str(TMP / "apikeys.json"),
    "MEMORY_OAUTH_FILE": str(TMP / "mcpoauth.json"),
    "MEMORY_FLAG_DIR": str(TMP),
    "MEMORY_INSTANCE_NAME": "owner",
    "MEMORY_PUBLIC_URL": "https://memory.example.com",
})
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402

PASS = FAIL = 0


def check(name, got, want=True):
    global PASS, FAIL
    if got == want:
        print("PASS: %s" % name)
        PASS += 1
    else:
        print("FAIL: %s (expected %r, got %r)" % (name, want, got))
        FAIL += 1


async def get(path, headers=None):
    """(status, lower-cased headers) of a GET straight into the ASGI app."""
    sent = []
    pth, _, qs = path.partition("?")
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
             "scheme": "http", "path": pth, "raw_path": pth.encode(), "query_string": qs.encode(),
             "root_path": "", "server": ("127.0.0.1", 80), "client": ("127.0.0.1", 1),
             "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}

    async def receive():
        # Nothing more comes from the client. Answering at once, every time,
        # kept Starlette's wait-for-disconnect loop spinning without a yield.
        await asyncio.Event().wait()

    async def send(msg):
        sent.append(msg)

    await main.app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    return start["status"], {k.decode().lower(): v.decode() for k, v in start["headers"]}


def run(path, headers=None):
    return asyncio.run(get(path, headers))


IMM = "public, max-age=31536000, immutable"
st, h = run("/app.js?v=26")
check("app.js?v= is 200", st, 200)
check("app.js?v= is immutable", h.get("cache-control"), IMM)
check("app.js?v= keeps its CSP", "content-security-policy" in h)
check("app.css?v= is immutable", run("/app.css?v=26")[1].get("cache-control"), IMM)
st, h = run("/app.js")
check("app.js without ?v= revalidates", h.get("cache-control"), "no-cache")
check("app.js without ?v= has an ETag", bool(h.get("etag")))
check("app.js without ?v= has Last-Modified", bool(h.get("last-modified")))
st, h2 = run("/app.js", {"If-None-Match": h["etag"]})
check("a matching ETag gets 304", st, 304)
check("304 still says no-cache", h2.get("cache-control"), "no-cache")
st, h = run("/app.js?v=26")
st, h2 = run("/app.js?v=26", {"If-None-Match": h["etag"]})
check("versioned 304 stays immutable", (st, h2.get("cache-control")), (304, IMM))
check("/ (the shell) revalidates", run("/")[1].get("cache-control"), "no-cache")
check("/?v=1 is not immutable: it is still the shell", run("/?v=1")[1].get("cache-control"), "no-cache")
check("/index.html?v=1 is not immutable", run("/index.html?v=1")[1].get("cache-control"), "no-cache")
st, h = run("/nope.js?v=1")
check("a missing file is 404 with no immutable header", (st, h.get("cache-control") != IMM), (404, True))
print("%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
