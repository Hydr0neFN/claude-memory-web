"""fw13 grab client for the memory_grab MCP tool (an instance with MEMORY_GRAB_URL; one grab service per vault).

The fw13 grabber (vault-advisor behind llm-gate) answers a question with the vault lines
that answer it: embeddings + rerank + a small LLM pick, over a nightly export of this
vault. fw13 can be off, or busy in its rush mode, so a
heartbeat keeps one state and a call decides at once:

    ready  health answers, the LLM is available, the grab breaker is closed -> grab
    busy   health answers, but the LLM is off or the breaker is open        -> ranked search
    down   no answer, an HTTP error, no key, or the key is refused          -> ranked search

The heartbeat starts with a tools/list or memory_grab call and then runs every
HEARTBEAT_S seconds. It stops after IDLE_STOP_S with no such call and sets the state back
to "unknown", so the next call checks again; an instance nobody uses sends nothing. A grab
that fails on fw13's side (key refused, busy, timeout, no connection) marks the state at
once; the next heartbeat clears it when fw13 answers again. An error that belongs to one
call (a 400, 413 or 500, a bad answer) fails that call only.

The key file holds llm-gate's vault-only key: it opens GET /v1/vault/health and
POST /v1/vault/grab and nothing else. The file is read on every request, so a new key
needs no restart. Its first line that is not empty and not a "# comment" is the key.
"""
import asyncio
import json
import time
import urllib.error
import urllib.request

HEARTBEAT_S = 30.0
IDLE_STOP_S = 1800.0
HEALTH_TIMEOUT_S = 4.0
MAX_QUESTION = 2000                       # the grabber cuts a question to the same length
USER_AGENT = "claude-memory-grab/1"
SHARED_HTTP = (401, 403, 429, 503)        # HTTP answers that say something about fw13, not the call


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 30x is an error: urllib would send the Authorization header on to the new host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class Grabber:
    def __init__(self, url: str, key_file: str, budget_s: float = 8.0) -> None:
        self.url = url.rstrip("/")
        self.key_file = key_file
        # The whole call, queue wait included; the grabber gets 2 s less for its LLM pick
        # and answers with its retrieval-only lines when the pick does not fit.
        self.budget_s = min(60.0, max(3.0, float(budget_s)))
        self.state = "unknown"
        self.why = "not checked yet"
        self.checked = 0.0
        self.last_use = 0.0
        self._task = None
        self._checking = None

    def _key(self) -> str:
        try:
            with open(self.key_file, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line and not line.startswith("#"):
                        return line
        except (OSError, UnicodeDecodeError):
            pass
        return ""

    def _request(self, method: str, path: str, body, timeout: float):
        key = self._key()
        if not key:
            raise PermissionError("no grab key in " + self.key_file)
        req = urllib.request.Request(self.url + path, data=body, method=method, headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        })
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            exc.close()     # it holds the socket; only the status is used
            raise

    @staticmethod
    def _timed_out(exc: Exception) -> bool:
        """urllib wraps a connect timeout in URLError and leaves a read timeout bare."""
        return isinstance(exc, TimeoutError) or \
            isinstance(getattr(exc, "reason", None), TimeoutError)

    @staticmethod
    def classify(health) -> tuple:
        """(state, why) from a /v1/vault/health answer."""
        if not isinstance(health, dict):
            return "down", "bad health answer"
        grab = health.get("grab") if isinstance(health.get("grab"), dict) else {}
        if grab.get("enabled") is False:
            return "down", "grab is disabled on fw13"
        if grab.get("breaker_open"):
            return "busy", "grab breaker open"
        if not health.get("llm_available"):
            return "busy", "fw13 LLM not available (rush mode or stopped)"
        return "ready", ""

    @classmethod
    def _failure(cls, exc: Exception) -> tuple:
        if isinstance(exc, urllib.error.HTTPError):
            if exc.code in (401, 403):
                return "down", "fw13 gate refused the grab key"
            return ("busy" if exc.code in (429, 503) else "down"), "HTTP %d" % exc.code
        if isinstance(exc, PermissionError):
            return "down", str(exc)
        if cls._timed_out(exc):
            return "down", "fw13 did not answer in time"
        if isinstance(exc, (OSError, EOFError)):
            return "down", "fw13 unreachable (%s)" % exc.__class__.__name__
        return "down", "bad answer from fw13 (%s)" % exc.__class__.__name__

    def _set(self, state: str, why: str) -> None:
        self.state, self.why, self.checked = state, why, time.monotonic()

    def _health_sync(self) -> tuple:
        try:
            return self.classify(self._request("GET", "/v1/vault/health", None, HEALTH_TIMEOUT_S))
        except Exception as exc:          # every failure is a state, never an error to the caller
            return self._failure(exc)

    async def _check_once(self) -> None:
        self._set(*await asyncio.to_thread(self._health_sync))

    async def check(self) -> None:
        """One health check; callers that come while one runs share it (one GET, not two)."""
        loop = asyncio.get_running_loop()
        fut = self._checking
        if fut is None or fut.done() or fut.get_loop() is not loop:
            fut = self._checking = loop.create_task(self._check_once())
        try:
            await asyncio.wait_for(asyncio.shield(fut), HEALTH_TIMEOUT_S + 1.0)
        except asyncio.TimeoutError:      # e.g. a slow name lookup, which the socket timeout misses
            self._set("down", "fw13 did not answer in time")

    def start(self) -> None:
        """Start the heartbeat on the running loop (idempotent); each call resets the idle timer."""
        self.last_use = time.monotonic()
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._beat())

    async def _beat(self) -> None:
        while True:
            try:
                await self.check()
            except Exception as exc:      # the loop must outlive any one check
                self._set("down", "heartbeat error (%s)" % exc.__class__.__name__)
            await asyncio.sleep(HEARTBEAT_S)
            if time.monotonic() - self.last_use > IDLE_STOP_S:
                self._set("unknown", "idle: heartbeat stopped")
                return

    def _grab_sync(self, question: str, k: int):
        body = json.dumps({"q": question[:MAX_QUESTION], "k": k, "scope": "memory", "fast": False,
                           "budget_s": max(1.0, self.budget_s - 2.0)}).encode("utf-8")
        return self._request("POST", "/v1/vault/grab", body, self.budget_s)

    async def grab(self, question: str, k: int) -> tuple:
        """(answer dict, "") on success; (None, why) after the state is marked."""
        try:
            data = await asyncio.wait_for(asyncio.to_thread(self._grab_sync, question, k),
                                          self.budget_s + 1.0)
        except asyncio.TimeoutError:
            self._set("busy", "grab took longer than %.0f s" % self.budget_s)
            return None, self.why
        except Exception as exc:
            state, why = self._failure(exc)
            if self._timed_out(exc):
                state, why = "busy", "grab took longer than %.0f s" % self.budget_s
            if self._shared(exc):
                self._set(state, why)
            return None, why
        if not isinstance(data, dict) or not isinstance(data.get("md"), str):
            return None, "bad grab answer"
        return data, ""

    @staticmethod
    def _shared(exc: Exception) -> bool:
        """True when a failed grab says fw13 itself is busy or down (state for every caller)."""
        if isinstance(exc, urllib.error.HTTPError):
            return exc.code in SHARED_HTTP
        return isinstance(exc, (PermissionError, TimeoutError, OSError, EOFError))