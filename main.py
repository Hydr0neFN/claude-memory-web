"""Claude Memory API.

Section addressing (?section=) works identically on /memory/{category} and
/docs/{slug}; both go through section_put_text / section_delete_text so a
change to one cannot miss the other.

Known limitation: '## ' sections can be read, replaced, or deleted, but not
reordered or inserted at a specific position -- a section write always lands
either in its existing slot or appended at the end (?mode=upsert). A category
that has grown past the ~20KB split threshold still needs a whole-file PUT to
restructure. This is an accepted gap, not an oversight.
"""
import hashlib
import html
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import asyncio
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

import apikeys
import grabclient
import mcpoauth
import mcpserver
import dstokens
import passes
import passkeys
import replflag
import searchrank
import webauth

# One code directory can serve several instances, each with its own state (see
# README "Running several instances"). MEMORY_ENV_FILE names that instance's
# .env; without it python-dotenv searches upward from this file and would hand
# a second instance the first one's settings for any key its own env lacks.
load_dotenv(os.environ.get("MEMORY_ENV_FILE") or None)

TOKEN = os.environ["CLAUDE_MEMORY_TOKEN"]
DATA_DIR = Path(os.environ.get("MEMORY_DATA_DIR") or (Path(__file__).parent / "data"))
DOCS_DIR = DATA_DIR / "docs"
SKILLS_DIR = DATA_DIR / "skills"
WEB_DIR = Path(__file__).parent / "web"
CATEGORY_RE = re.compile(r"^[a-z0-9-]+$")
# A skill heading is `## msk-<12 hex> <title>`: an immutable id and a title a
# write may change. Section addressing uses the id (see skill_find_bounds), so
# renaming a skill never breaks a caller that reads it by id.
SKILL_ID_RE = re.compile(r"^## (msk-[0-9a-f]{12}) (.*)$")
SKILL_HEADING_RE = re.compile(r"^## msk-[0-9a-f]{12} \S.{0,79}$")
SKILL_REF_RE = re.compile(r"^msk-[0-9a-f]{12}$")
SKILL_META_RE = re.compile(r"<!--\s*skill:\s*(.*?)\s*-->")
SKILL_STATUSES = ("probation", "active", "dormant")
REV_RE = re.compile(r"^[0-9a-f]{4,40}$")
SECTION_RE = re.compile(r"^##\s+(.*?)\s*$")
TITLE_RE = re.compile(r"^#(?!#)\s+(.*?)\s*$")
VERIFIED_RE = re.compile(r"<!--\s*verified:\s*(\d{4}-\d{2}-\d{2}|never)\s*-->")
DOC_REF_RE = re.compile(r"\[\[doc:([a-z][a-z0-9-]*)\]\]")
# Deliberately the same shape as the UI's [[category]] rule in md.js: on
# "[[doc:slug]]" the capture group ([a-z][a-z0-9-]*) reads "doc" and then
# stops at ':', which isn't in the class, so the immediately-following "]]"
# check fails and DOC_REF_RE (checked separately, see doc_refs_of) owns that
# syntax instead. No fence-awareness here, matching doc_refs_of's existing
# behaviour -- both are additive index metadata, not a place where a stray
# "[[name]]" inside a code example has ever mattered enough to fix.
CATEGORY_REF_RE = re.compile(r"\[\[([a-z][a-z0-9-]*)\]\]")
ACTOR_RE = re.compile(r"^[\w./ -]{1,40}$")
NOTE_CTRL_RE = re.compile(r"[\x00-\x1f]")
PIN_MARKER_RE = re.compile(r"<!--\s*pin:\s*([a-z][a-z0-9-]*)\s*-->", re.IGNORECASE)
# Deliberately tighter than "the word anywhere in a sentence" for RETRACTED
# and CORRECTED specifically: they must appear in that literal case (so "I
# corrected the typo" never matches) AND at a real clause boundary (line
# start, a markdown bullet dash, sentence-ending punctuation, or right after
# a bold marker) -- not embedded mid-sentence. "do not re-(litigate|offer
# |open)" is left case-insensitive and position-unconstrained on purpose:
# it's already a specific three-word idiom, not a common dictionary word, so
# the false-positive risk that justifies constraining RETRACTED/CORRECTED
# doesn't apply, and in the live store it turns up after a plain "- " bullet
# dash as often as after a full stop. Fence-aware scanning (see fence_mask)
# keeps both halves out of code examples regardless.
LEGACY_PIN_RE = re.compile(
    r"(?:(?:^|(?<=[.!?]\s)|(?<=\*\*)|(?<=\*\*\s)|(?<=-\s)|(?<=—\s))(RETRACTED|CORRECTED)\b"
    r"|\b((?i:do not re-(?:litigate|offer|open)))\b)"
)
LEGACY_PIN_KIND = {
    "retracted": "retracted",
    "corrected": "corrected",
    "do not re-litigate": "do-not-relitigate",
    "do not re-offer": "do-not-reoffer",
    "do not re-open": "do-not-reopen",
}

SEARCH_LIMIT_DEFAULT = 20
SEARCH_LIMIT_MAX = 100
SNIPPET_CHARS = 240
NOTE_MAX = 60
SEARCH_SCOPES = ("memory", "docs", "skills", "all")
SEARCH_MODES = ("and", "rank")

DOCS_DIR.mkdir(parents=True, exist_ok=True)
SKILLS_DIR.mkdir(parents=True, exist_ok=True)


def clear_stale_index_lock() -> None:
    """Remove data/.git/index.lock left by a git killed mid-commit (OOM, power
    loss). Until it goes, every write succeeds but commits nothing -- see
    git_commit.

    "No git running" cannot mean no git process on the box: Home Assistant's
    supervisor keeps `git cat-file --batch-check` workers alive for days. So a
    git process blocks removal only if it is visibly working on this store
    (DATA_DIR in its command line, or a cwd inside DATA_DIR), and the lock must
    also be older than 60 s -- a live commit holds it for well under a second
    and git() times out at 30 -- which covers a root git whose cwd this user
    cannot read. Without /proc there is no evidence either way: left alone."""
    lock = DATA_DIR / ".git" / "index.lock"
    try:
        age = time.time() - lock.stat().st_mtime
    except OSError:
        return
    proc = Path("/proc")
    if not proc.is_dir():
        print("index.lock present; no /proc to prove it stale, left in place", file=sys.stderr)
        return
    if age < 60:
        print("index.lock is %.0fs old; left in place" % age, file=sys.stderr)
        return
    root = str(DATA_DIR.resolve())
    for comm in proc.glob("[0-9]*/comm"):
        pid = comm.parent
        try:
            if comm.read_text().strip() != "git":
                continue
            if root in (pid / "cmdline").read_bytes().decode("utf-8", "replace"):
                break
            cwd = os.readlink(pid / "cwd")
            if cwd == root or cwd.startswith(root + "/"):
                break
        except OSError:
            continue  # exited while we looked, or another user's cwd
    else:
        try:
            lock.unlink()
            print("removed stale %s (%.0fs old)" % (lock, age), file=sys.stderr)
        except OSError as e:
            print("could not remove stale %s: %r" % (lock, e), file=sys.stderr)
        return
    print("index.lock present and git pid %s is using this store; left in place"
          % pid.name, file=sys.stderr)


clear_stale_index_lock()

# No /docs, /redoc or /openapi.json: this app is on a public hostname and the
# schema is the one thing here that needs no auth to be interesting.
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
# READONLY / ALERT flag files set by the replication scripts; see replflag.py.
FLAG_DIR = os.environ.get("MEMORY_FLAG_DIR") or str(DATA_DIR.parent)
app.add_middleware(replflag.ReplicationFlags, flag_dir=FLAG_DIR,
                   node=os.environ.get("MEMORY_NODE", ""))
# The middleware checks READONLY once, when the request arrives. A write that
# passed it and was still uploading its body when a handback set READONLY and
# drained would land afterwards and never be pushed, so every write checks the
# flag again, after its body is in and immediately before it touches disk.
_readonly_flag = replflag._Flag(os.path.join(FLAG_DIR, "READONLY"))

# MEMORY_SESSION_KEY, when set, signs cookies instead of the API token, so the
# token can be rotated without signing every browser out (and vice versa).
# Unset, the key is derived from the token exactly as before.
session = webauth.Session(os.environ.get("MEMORY_SESSION_KEY") or TOKEN)
creds = webauth.Credentials()
keystore = apikeys.KeyStore()
# Container passes: short-lived, docs-only bearers -- see passes.py.
passstore = passes.PassStore()
# Scoped read-only DS tokens: see dstokens.py.
dstore = dstokens.TokenStore()
oauth = mcpoauth.Store()
login_throttle = webauth.Throttle(max_attempts=5, window_sec=300)
# The Google path is slower and involves a third party, so it gets its own
# budget: exhausting one must not lock the other out, and the token path is the
# way back in when Google is the thing that is broken.
oauth_throttle = webauth.Throttle(max_attempts=10, window_sec=300)
# MCP OAuth: registration is anonymous by design, so every call counts
# against its budget; the token endpoint counts failures only.
register_throttle = webauth.Throttle(max_attempts=10, window_sec=3600)
token_throttle = webauth.Throttle(max_attempts=20, window_sec=300)

# Passkeys (see passkeys.py). Who we are to an authenticator comes from
# configuration read once, here, and from nowhere else: MEMORY_RP_ID, or failing
# that the host of MEMORY_PUBLIC_URL. Neither set means off. A value that is set
# but unusable also means off -- said once, at start-up, instead of as a
# sign-in that can never succeed.
try:
    PASSKEY_RP = passkeys.relying_party()
except passkeys.ConfigError as exc:
    PASSKEY_RP = None
    print("passkeys are OFF: %s" % exc, file=sys.stderr)
pkstore = passkeys.PasskeyStore()
pk_challenges = passkeys.Challenges(webauth.PASSKEY_SECONDS)
# Its own budget, like oauth_throttle: failed passkey sign-ins must not lock an
# address out of the token login, which is the way back in when the passkey is
# the thing that is broken -- and the reverse.
passkey_throttle = webauth.Throttle(max_attempts=5, window_sec=300)


# --------------------------------------------------------------------------
# auth / validation
# --------------------------------------------------------------------------


def key_scope_allows(scope: str, method: str, path: str) -> bool:
    """Whether a minted key with this scope may make this request.

    Deny by default: a scope names everything it may reach, so a route added
    later is closed to it without any edit here. 'all' is today's key.
    """
    if scope == "all":
        return True
    if scope == "skills-writer":
        if method == "GET" and (path == "/memory" or path.startswith("/memory/")):
            return True
        if method in ("GET", "PUT") and (path == "/skills" or path.startswith("/skills/")):
            return True
    return False


def check_auth(request: Request) -> str:
    """Authorize a read. Returns which credential matched: 'bearer' or 'cookie'.

    Bearer is the agent path (API keys, claude.ai) and is unchanged. Cookie is
    the browser path; callers that write care about the difference.
    """
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer "):
        presented = auth[7:]
        if token_matches(presented):
            return "bearer"
        # A minted key is a bearer credential exactly like the master token and
        # gets the same read and write rights. The only thing it cannot do is
        # manage keys -- see require_browser().
        rec = keystore.verify(presented, creds.keyver)
        if rec:
            keystore.touch(rec)
            # A scoped key is refused here, where every bearer is verified, so
            # no route can miss the check. Routes that never call check_auth
            # (/mcp, /auth/*) refuse scoped keys on their own.
            scope = rec.get("scope") or "all"
            if not key_scope_allows(scope, request.method, request.url.path):
                raise HTTPException(
                    status_code=403,
                    detail="this key's scope does not allow %s %s"
                           % (request.method, request.url.path),
                )
            if scope == "skills-writer" and request.url.path == "/memory/search":
                # The one /memory route that can reach another namespace:
                # ?scope=docs|all would hand this key the docs it may not read.
                # Only the namespaces it already reads are allowed; an absent
                # scope is the 'memory' default. Every repeated value must pass.
                for value in request.query_params.getlist("scope"):
                    if value.strip().lower() not in ("memory", "skills"):
                        raise HTTPException(
                            status_code=403,
                            detail="this key's scope does not allow %s %s with "
                                   "scope=%r" % (request.method, request.url.path,
                                                 value.strip().lower()),
                        )
            if scope == "skills-writer" and request.url.path == "/memory/recent":
                # recent defaults to ns=all, which names docs this key may not
                # read: only an explicit ns=memory passes.
                values = request.query_params.getlist("ns")
                if not values or any(v.strip().lower() != "memory" for v in values):
                    raise HTTPException(
                        status_code=403,
                        detail="this key's scope allows %s %s only with ns=memory"
                               % (request.method, request.url.path),
                    )
            return "bearer"
    if session.read(request.cookies.get(webauth.COOKIE_NAME), creds.keyver):
        return "cookie"
    raise HTTPException(status_code=401, detail="unauthorized")


def token_matches(presented: str) -> bool:
    """compare_digest on two str raises TypeError when either holds a
    non-ASCII character -- a 500 instead of a 401, and a login failure the
    throttle never counts. Bytes compare fine whatever they hold."""
    return secrets.compare_digest(presented.encode("utf-8"), TOKEN.encode("utf-8"))


def check_write_auth(request: Request) -> None:
    """Authorize a write.

    A browser attaches its cookie to cross-site requests it is allowed to make,
    so a cookie alone does not prove the request came from our own page. A
    custom header does: no cross-origin form, image or navigation can set one
    without a CORS preflight this app never answers. That plus SameSite=Strict
    on the cookie is two independent barriers. Bearer callers are unaffected.
    """
    if check_auth(request) == "cookie" and not request.headers.get("x-memory-actor"):
        raise HTTPException(
            status_code=403,
            detail="X-Memory-Actor header required for cookie-authorized writes",
        )


# A container pass (passes.py) is accepted by check_doc_auth and nowhere else.
# check_auth / check_write_auth do not know the prefix, so every route that
# does not opt in here -- /memory/*, /auth/*, /mcp, DELETE /docs -- answers a
# pass with 401 exactly as it would an unknown token.
PASS_MAX_BODY = 8 * 1024 * 1024


def check_doc_auth(request: Request, slug: str = "", write: bool = False):
    """Authorize a /docs route. Returns the pass record when a pass was used,
    else None (and the ordinary read/write rules applied)."""
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer " + passes.PREFIX) or token_matches(auth[7:]):
        (check_write_auth if write else check_auth)(request)
        return None
    rec = passstore.verify(auth[7:].strip())
    if rec is None:
        raise HTTPException(status_code=401, detail="pass expired, revoked or unknown")
    if slug and not passes.allows(rec, slug, write):
        raise HTTPException(
            status_code=403,
            detail="this pass does not allow %s doc '%s' (covers %s, mode %s)"
            % ("writing" if write else "reading", slug, ", ".join(rec["slugs"]), rec["mode"]),
        )
    request.state.pass_id = rec["id"]
    return rec


async def read_capped_body(request: Request, cap: int) -> bytes:
    """The body, refused with 413 once it passes `cap` bytes -- counted as it
    streams, so a chunked upload with no Content-Length cannot be buffered
    whole first."""
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > cap:
        raise HTTPException(status_code=413, detail="over %d bytes" % cap)
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > cap:
            raise HTTPException(status_code=413, detail="over %d bytes" % cap)
        chunks.append(chunk)
    return b"".join(chunks)


# Path segments each API claims for its own routes. A category or doc named
# one of these is unreachable after creation -- the explicit route above
# /memory/{category} (or /docs/{slug}) always wins, so e.g. PUT /memory/search
# would create data/search.md, but GET /memory/search would forever hit the
# search endpoint instead of the file. Reject the collision at write time
# rather than let it happen silently.
RESERVED_CATEGORIES = {"index", "search", "pins", "recent"}
RESERVED_DOCS = {"index"}
RESERVED_SKILLS = {"index", "backlinks"}

# Categories this instance serves but never lets a client change: a relative's
# `protocol` is rendered from the owner's rules by replication/memprotocol-sync,
# which commits it as the instance user straight into the git tree. The route
# is the only client path to the file, so refusing here covers every
# credential -- master token, cookie, mem_ key, OAuth grant -- and MCP, whose
# tools call these same routes.
READONLY_CATEGORIES = frozenset(
    c.strip() for c in os.environ.get("MEMORY_READONLY_CATEGORIES", "").split(",") if c.strip()
)


def refuse_readonly(category: str) -> None:
    if category in READONLY_CATEGORIES:
        raise HTTPException(status_code=403, detail="read-only: managed by the vault owner")


def validate_category(category: str) -> Path:
    if not CATEGORY_RE.fullmatch(category):
        raise HTTPException(status_code=400, detail="invalid category name")
    if category in RESERVED_CATEGORIES:
        raise HTTPException(
            status_code=400,
            detail=(
                "'%s' is a reserved name -- it collides with GET /memory/%s "
                "and would be unreadable after creation; choose a different "
                "category name" % (category, category)
            ),
        )
    return DATA_DIR / f"{category}.md"


# The roster is the map from topic to category. Without it a session cannot
# route, and routing is the whole point: read one 5 KB category instead of the
# ~1 MB store. "Remember to update the roster" drifted it to 48 of 110 entries,
# so registration is a precondition of creation rather than a convention.
#
# The roster may be split into protocol-roster-<domain> sub-files, one per
# domain, so no single file grows past the point a session can read it whole.
# A category is listed if the main file or any sub-file names it. protocol-*
# stays exempt from the gate so those sub-files can themselves be created
# freely. /docs is exempt too: a separate namespace the roster does not index.
ROSTER_CATEGORY = "protocol-roster"


# test-web.sh creates and deletes scratch categories on every run. They are
# fixtures, not real categories, and must not have to be written into the
# roster to satisfy the gate -- so the suite's naming conventions are exempt:
# a leading `zz-` or `webui-`, or a trailing `-scratch`.
# Keep this in step with the fixture names in test-web.sh.
TEST_FIXTURE_RE = re.compile(r"^(?:zz|webui)-|-scratch$")


def require_rostered(category: str) -> None:
    """Refuse to create a category that the roster does not list."""
    if category.startswith("protocol") or TEST_FIXTURE_RE.search(category):
        return
    roster = DATA_DIR / f"{ROSTER_CATEGORY}.md"
    try:
        listed = f"`{category}`" in roster.read_text(encoding="utf-8")
    except OSError:
        # No main roster to check against -- fail open rather than block every
        # create on a missing file. Sub-files are only consulted once this one
        # has been read.
        return
    if not listed:
        # The roster may be split into per-domain sub-files; a name listed in
        # any one of them counts. An unreadable sub-file is skipped, not fatal.
        for sub in sorted(DATA_DIR.glob(f"{ROSTER_CATEGORY}-*.md")):
            if not sub.is_file():
                continue
            try:
                if f"`{category}`" in sub.read_text(encoding="utf-8"):
                    listed = True
                    break
            except OSError:
                continue
    if not listed:
        raise HTTPException(
            status_code=422,
            detail=(
                "'%s' is not listed in %s or its %s-* sub-files, so nothing "
                "would be able to route to it. Add its one-line entry under "
                "'## Current Categories' first, then create the category."
                % (category, ROSTER_CATEGORY, ROSTER_CATEGORY)
            ),
        )


def validate_doc(slug: str) -> Path:
    if not CATEGORY_RE.fullmatch(slug):
        raise HTTPException(status_code=400, detail="invalid doc slug")
    if slug in RESERVED_DOCS:
        raise HTTPException(
            status_code=400,
            detail=(
                "'%s' is a reserved name -- it collides with GET /docs/%s "
                "and would be unreadable after creation; choose a different "
                "doc slug" % (slug, slug)
            ),
        )
    return DOCS_DIR / f"{slug}.md"


def validate_skill(domain: str) -> Path:
    if not CATEGORY_RE.fullmatch(domain):
        raise HTTPException(status_code=400, detail="invalid skill domain")
    if domain in RESERVED_SKILLS:
        raise HTTPException(
            status_code=400,
            detail=(
                "'%s' is a reserved name -- it collides with GET /skills/%s "
                "and would be unreadable after creation; choose a different "
                "skill domain" % (domain, domain)
            ),
        )
    return SKILLS_DIR / f"{domain}.md"


# --------------------------------------------------------------------------
# etag — git blob sha1 of the file content, so the ETag and the git object id
# are the same value. sha1("blob <len>\0" + bytes), exactly what git computes.
# --------------------------------------------------------------------------


def blob_sha(data: bytes) -> str:
    h = hashlib.sha1()
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def etag_for(path: Path) -> str:
    return '"%s"' % blob_sha(path.read_bytes())


def parse_if_match(raw: str) -> set:
    """Split an If-Match header into the set of bare (unquoted) etag values."""
    out = set()
    for part in raw.split(","):
        part = part.strip()
        if part.startswith("W/"):
            part = part[2:].strip()
        out.add(part.strip('"'))
    return out


def normalise_body(data: bytes) -> bytes:
    """LF-only, valid UTF-8, or 400.

    CRLF must never reach disk: the ETag is the blob sha of the bytes on disk, so a
    CRLF body served back as LF hashes differently and every later write 409s (the
    2026-08-28 infra-rpi4-ops incident).

    The UTF-8 check replaces the validation that write_text() used to give for free.
    Without it a single non-UTF-8 body is committed to disk and then /memory/index,
    /memory/search and /memory/pins -- all of which read_text() every *.md -- raise
    UnicodeDecodeError, taking the whole store down for one bad write.
    """
    out = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    try:
        out.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=400,
            detail="body must be valid utf-8 (%s)" % exc,
        )
    return out


def require_precondition(path: Path, request: Request) -> None:
    """Strict optimistic concurrency.

    Existing category -> If-Match with the current etag is mandatory.
    New category      -> If-None-Match: * is mandatory.

    Every write calls this after awaiting its body and just before writing,
    so it is also where the READONLY fence is re-checked (see _readonly_flag).
    """
    if _readonly_flag.read() is not None:
        raise HTTPException(
            status_code=503, headers={"Retry-After": "3600"},
            detail="this vault became read-only on this node while the request "
                   "was in flight; nothing was written",
        )
    if_match = request.headers.get("if-match")
    if_none_match = request.headers.get("if-none-match", "").strip()

    if path.exists():
        current = blob_sha(path.read_bytes())
        if if_none_match == "*":
            raise HTTPException(
                status_code=412,
                detail="category already exists",
                headers={"ETag": '"%s"' % current},
            )
        if not if_match:
            raise HTTPException(
                status_code=428,
                detail="If-Match required; GET the category first to obtain its ETag",
                headers={"ETag": '"%s"' % current},
            )
        if "*" in parse_if_match(if_match):
            return
        if current not in parse_if_match(if_match):
            raise HTTPException(
                status_code=409,
                detail="etag mismatch; category changed since you read it",
                headers={"ETag": '"%s"' % current},
            )
    else:
        if if_none_match != "*":
            raise HTTPException(
                status_code=428,
                detail="category does not exist; send 'If-None-Match: *' to create it",
            )
        # Creating. Only /memory categories are rostered; DOCS_DIR paths and
        # anything else that reaches here keep their previous behaviour.
        if path.parent == DATA_DIR and path.suffix == ".md":
            require_rostered(path.stem)


# --------------------------------------------------------------------------
# git
# --------------------------------------------------------------------------


def git(*args: str, check: bool = True, input: str = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ("git",) + args,
        cwd=str(DATA_DIR),
        capture_output=True,
        text=True,
        input=input,
        check=check,
        timeout=30,
    )


# Every write -- precondition check, file write, git commit -- runs as one
# unit: in the threadpool, so a slow commit (up to git()'s 30 s timeout) does
# not stall the event loop, and under one asyncio lock, so a second write can
# neither slip its file in between another's write and commit (bundling both
# into one commit under the wrong subject) nor queue a commit behind the
# READONLY drain. At most one worker thread is ever busy with git. The
# threading lock in git_commit() is belt and braces for any other caller.
# Ultrareview 2026-09-26 #2.
_write_lock = asyncio.Lock()
_git_lock = threading.Lock()


async def locked_write(fn):
    async with _write_lock:
        return await run_in_threadpool(fn)


def git_commit(message: str) -> bool:
    with _git_lock:
        return _git_commit(message)


def _git_commit(message: str) -> bool:
    """Commit the whole data dir. Never raises into the request path -- a
    write must succeed even if git fails (a stale .git/index.lock, a fork
    failure under memory pressure on this shared Pi).

    Returns True if a commit was made (or there was nothing to commit --
    an identical-content write is not a git failure), False if git itself
    failed. A False here is logged to stderr and surfaced to the caller so
    it can set X-Memory-Commit: failed on the response -- history is the
    recovery path for a bad write, and losing it unnoticed defeats that.
    """
    try:
        git("add", "-A")
        result = git("commit", "-m", message, check=False)
        if result.returncode != 0 and "nothing to commit" not in (
            result.stdout + result.stderr
        ):
            print(
                "git_commit failed (rc=%d): %s"
                % (result.returncode, (result.stderr or result.stdout).strip()),
                file=sys.stderr,
            )
            return False
        return True
    except Exception as e:
        print("git_commit failed: %r" % (e,), file=sys.stderr)
        return False


def commit_headers(headers: dict, committed: bool) -> dict:
    """Add X-Memory-Commit: failed when git_commit() reported False, so a
    lost-history failure is visible on the response, not just in the
    journal. Never turns a git failure into a request failure."""
    if committed:
        return headers
    headers = dict(headers)
    headers["X-Memory-Commit"] = "failed"
    return headers


def actor(request: Request) -> str:
    """Who to name in the git commit.

    Browsers will not let JS set User-Agent, so a web edit would otherwise be
    committed as an 80-character Chrome string. X-Memory-Actor lets a client
    name itself; it is only ever used as commit text, so it is sanitised to a
    short, boring character set.
    """
    pass_id = getattr(request.state, "pass_id", None)
    if pass_id:
        # never the client's own claim: the commit must say a pass wrote it
        return "pass:" + pass_id
    named = (request.headers.get("x-memory-actor") or "").strip()
    if ACTOR_RE.fullmatch(named):
        return named
    return (request.headers.get("user-agent") or "unknown")[:80]


def note(request: Request) -> str:
    """Short caption for a commit, from X-Memory-Note. Empty if none sent.

    HTTP header values are latin-1, so a client sending non-ASCII text (the
    CLI percent-encodes a Chinese --note before setting the header) needs it
    decoded here first, before the existing sanitisation. unquote() is
    tolerant of a note that was never encoded: it only touches valid %XX
    sequences, so a plain ASCII note sent by curl -- literal '%' included --
    round-trips unchanged.

    Stripped of control characters and collapsed whitespace, then truncated --
    it only ever becomes git commit text, never anything structural.
    """
    raw = urllib.parse.unquote(request.headers.get("x-memory-note") or "", errors="replace")
    raw = NOTE_CTRL_RE.sub("", raw)
    return " ".join(raw.split())[:NOTE_MAX]


def commit_subject(verb: str, target: str, request: Request) -> str:
    subject = "%s %s via %s" % (verb, target, actor(request))
    n = note(request)
    if n:
        subject += " — %s" % n
    return subject


# --------------------------------------------------------------------------
# markdown helpers
# --------------------------------------------------------------------------


FENCE_RE = re.compile(r"^\s*```")


def fence_mask(lines: list) -> list:
    """bool per line: True if that line is inside, or is itself a delimiter
    of, a fenced ``` code block. Every section scanner below is built on
    this, so a '## ' inside a fenced example is never mistaken for a real
    heading -- one shared helper rather than four separate scanners."""
    mask = [False] * len(lines)
    open_ = False
    for i, line in enumerate(lines):
        if FENCE_RE.match(line):
            mask[i] = True
            open_ = not open_
        else:
            mask[i] = open_
    return mask


def section_headers(lines: list) -> list:
    """[(index, name)] for every real '## ' heading, in document order,
    skipping anything inside a fenced code block. Duplicate names: whichever
    appears first wins in every lookup below, since callers scan this list
    in order and stop at the first match."""
    mask = fence_mask(lines)
    out = []
    for i, line in enumerate(lines):
        if mask[i]:
            continue
        m = SECTION_RE.match(line)
        if m:
            out.append((i, m.group(1)))
    return out


def sections_of(text: str) -> list:
    """Return [{name, verified}] for every '## ' header in the document."""
    lines = text.splitlines()
    out = []
    for i, name in section_headers(lines):
        verified = None
        for nxt in lines[i + 1 : i + 3]:
            v = VERIFIED_RE.search(nxt)
            if v:
                verified = v.group(1)
                break
        out.append({"name": name, "verified": verified})
    return out


def section_at(lines: list, idx: int) -> str:
    """Name of the nearest real '## ' header at or above line idx."""
    name = ""
    for i, hname in section_headers(lines):
        if i > idx:
            break
        name = hname
    return name


def doc_refs_of(text: str) -> list:
    """[[doc:<slug>]] references in a category body, deduplicated, in
    first-appearance order."""
    out = []
    seen = set()
    for m in DOC_REF_RE.finditer(text):
        slug = m.group(1)
        if slug not in seen:
            seen.add(slug)
            out.append(slug)
    return out


def category_refs_of(text: str, self_name: str) -> list:
    """[[category-name]] references in a category body, deduplicated, in
    first-appearance order, excluding a reference to self_name -- a category
    that mentions its own name in its own body doesn't 'reference' itself in
    the sense the UI's backlink view cares about."""
    out = []
    seen = set()
    for m in CATEGORY_REF_RE.finditer(text):
        name = m.group(1)
        if name == self_name or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


def section_bounds_at_index(lines: list, idx: int):
    """(start, end) of the real section containing line idx, fence-aware.
    end is trimmed back past any trailing blank lines before the next
    heading (or EOF), so that blank separator belongs to neither section and
    a GET/PUT/DELETE round-trip never touches it. Falls back to (0, ...) if
    idx is above any heading (preamble)."""
    headers = section_headers(lines)
    start = 0
    end = len(lines)
    for i, _name in headers:
        if i <= idx:
            start = i
        else:
            end = i
            break
    trimmed_end = end
    while trimmed_end > start + 1 and lines[trimmed_end - 1].strip() == "":
        trimmed_end -= 1
    return start, trimmed_end


def section_body(lines: list, idx: int) -> str:
    """Full text of the '## ' section containing line idx (see
    section_bounds_at_index for exactly what "full text" excludes)."""
    start, end = section_bounds_at_index(lines, idx)
    return "\n".join(lines[start:end])


def section_spans(lines: list) -> list:
    """[(start, end, name)] for every real '## ' section, bounds identical
    to section_bounds_at_index. Non-blank preamble above the first heading
    becomes its own span with name "", so text there is still searchable."""
    headers = section_headers(lines)
    raw = []
    first = headers[0][0] if headers else len(lines)
    if any(line.strip() for line in lines[:first]):
        raw.append((0, first, ""))
    for pos, (i, name) in enumerate(headers):
        raw.append((i, headers[pos + 1][0] if pos + 1 < len(headers) else len(lines), name))
    spans = []
    for start, end, name in raw:
        while end > start + 1 and lines[end - 1].strip() == "":
            end -= 1
        spans.append((start, end, name))
    return spans


def find_section_bounds(lines: list, name: str):
    """(start, end) bounds of the named '## ' section -- same trailing-blank
    trimming as section_bounds_at_index, so GET/PUT/DELETE on a name all
    agree on where the section actually ends. None if absent."""
    headers = section_headers(lines)
    for pos, (i, hname) in enumerate(headers):
        if hname != name:
            continue
        end = headers[pos + 1][0] if pos + 1 < len(headers) else len(lines)
        trimmed_end = end
        while trimmed_end > i + 1 and lines[trimmed_end - 1].strip() == "":
            trimmed_end -= 1
        return i, trimmed_end
    return None


def section_not_found(text: str, name: str) -> HTTPException:
    available = [s["name"] for s in sections_of(text)]
    return HTTPException(
        status_code=404,
        detail="section '%s' not found; available sections: %s" % (name, ", ".join(available)),
    )


def section_header_value(name: str) -> str:
    """X-Memory-Section is percent-encoded: Starlette response headers are
    latin-1 only, and roughly a third of the live store's section names
    contain non-ASCII (em dashes, arrows, CJK) -- unencoded, those 500."""
    return urllib.parse.quote(name, safe="")


def section_response(body: str, name: str, headers: dict) -> PlainTextResponse:
    """The named '## ' section's exact text (see find_section_bounds for
    what's included), under the whole-file ETag passed in via headers."""
    lines = body.splitlines()
    bounds = find_section_bounds(lines, name)
    if bounds is None:
        raise section_not_found(body, name)
    start, end = bounds
    out_headers = dict(headers)
    out_headers["X-Memory-Section"] = section_header_value(name)
    return PlainTextResponse("\n".join(lines[start:end]), headers=out_headers)


def section_put_text(path, name: str, raw_body: bytes, mode: str, rename_to: str,
                    absent_detail: str):
    """New whole-file text for a '## ' section write, plus the heading name to
    put in the commit subject. Shared by /memory/{category} and /docs/{slug}:
    they used to hold independent copies of the read path and /docs simply
    never got the write path at all, so ?section= was silently ignored there
    -- an agent asking for three lines got the whole document and a 200."""
    raw_body = normalise_body(raw_body)   # LF-only and valid UTF-8, or 400
    if not path.exists():
        if mode == "upsert":
            # require_precondition just accepted 'If-None-Match: *' for a file
            # that doesn't exist yet -- a plain 404 here would contradict the
            # precondition that just succeeded. A section upsert only ever adds
            # to an existing file (see the module docstring's "no positional
            # insert" limitation), so this is a 400, not an implicit create.
            raise HTTPException(status_code=400, detail=absent_detail)
        raise HTTPException(status_code=404, detail="not found")

    block_lines = raw_body.decode("utf-8").splitlines()
    heading = SECTION_RE.match(block_lines[0]) if block_lines else None
    if not heading:
        raise HTTPException(
            status_code=400, detail="section body must start with a '## ' heading line"
        )
    heading_name = heading.group(1)
    # No implicit rename from a heading/section mismatch: callers are LLMs that
    # routinely drift '## Context' to '## Context:' or '### Context', and a
    # silent rename would 404 every existing reference to the old name. A
    # rename must be requested explicitly.
    expected_name = rename_to if rename_to else name
    if heading_name != expected_name:
        raise HTTPException(
            status_code=400,
            detail=(
                "heading '%s' does not match expected '%s'; pass "
                "&rename_to=<new-name> with a body heading of <new-name> "
                "for a deliberate rename" % (heading_name, expected_name)
            ),
        )

    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    bounds = find_section_bounds(lines, name)
    if bounds is None:
        if mode != "upsert":
            raise section_not_found(text, name)
        new_lines = lines + ([""] if lines and lines[-1] != "" else []) + block_lines
    else:
        start, end = bounds
        new_lines = lines[:start] + block_lines + lines[end:]

    new_text = "\n".join(new_lines)
    if not new_text.endswith("\n"):
        new_text += "\n"
    return new_text, heading_name


def section_delete_text(path, name: str, empty_detail: str) -> str:
    """New whole-file text after removing a '## ' section. Refuses to leave a
    0-byte husk behind; see section_put_text for why this is shared."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    bounds = find_section_bounds(lines, name)
    if bounds is None:
        raise section_not_found(text, name)
    start, end = bounds
    head, tail = lines[:start], lines[end:]
    # find_section_bounds trims the blank line that separated this section
    # from the next heading OUT of the section, so it stays at the head of
    # `tail` -- while the blank that separated the PREVIOUS section from this
    # one is still at the end of `head`. Joining them leaves two blank lines
    # where there was one. Harmless to a renderer, but it is byte drift: it
    # accumulates one blank per deletion and shows up as noise in every
    # subsequent diff of the file.
    if head and tail and head[-1] == "" and tail[0] == "":
        tail = tail[1:]
    new_text = "\n".join(head + tail)
    if new_text.strip():
        if not new_text.endswith("\n"):
            new_text += "\n"
    elif new_text:
        # nothing but whitespace would remain -- normalise to truly empty so
        # the check below is unambiguous either way.
        new_text = ""
    if not new_text.strip():
        # Deleting this section would leave a husk that still shows up in the
        # listings. Refuse instead of silently emptying the file.
        raise HTTPException(status_code=400, detail=empty_detail)
    return new_text


def validate_skill_headings(data: bytes) -> None:
    """Every real '## ' heading must be a skill heading, or 422 naming the
    first line that is not. Fenced headings are left alone, like every other
    section scanner here. Duplicate ids are refused too: every lookup below
    stops at the first heading for an id, so a second one would be shadowed
    but still written."""
    lines = data.decode("utf-8").splitlines()
    seen = {}
    for i, name in section_headers(lines):
        if not SKILL_HEADING_RE.match(lines[i]):
            raise HTTPException(
                status_code=422,
                detail="line %d is not a valid skill heading: %r (expected "
                       "'## msk-<12 hex> <title>', title 1-80 characters)"
                       % (i + 1, lines[i]),
            )
        sid = SKILL_ID_RE.match("## " + name).group(1)
        if sid in seen:
            raise HTTPException(
                status_code=422,
                detail="duplicate skill id %s: lines %d and %d"
                       % (sid, seen[sid], i + 1),
            )
        seen[sid] = i + 1


def skill_find_bounds(lines: list, ref: str):
    """(start, end, name) of the skill section whose heading STARTS with the
    id `ref`, or None. Same trailing-blank trimming as find_section_bounds, so
    GET/PUT/DELETE agree on where the section ends. The title may change
    without breaking a write addressed by id."""
    headers = section_headers(lines)
    for pos, (i, hname) in enumerate(headers):
        if not hname.startswith(ref):
            continue
        end = headers[pos + 1][0] if pos + 1 < len(headers) else len(lines)
        trimmed_end = end
        while trimmed_end > i + 1 and lines[trimmed_end - 1].strip() == "":
            trimmed_end -= 1
        return i, trimmed_end, hname
    return None


def skill_section_response(body: str, ref: str, headers: dict) -> PlainTextResponse:
    lines = body.splitlines()
    bounds = skill_find_bounds(lines, ref)
    if bounds is None:
        available = [n for _i, n in section_headers(lines)]
        raise HTTPException(
            status_code=404,
            detail="skill section '%s' not found; available sections: %s"
                   % (ref, ", ".join(available)),
        )
    start, end, name = bounds
    out_headers = dict(headers)
    out_headers["X-Memory-Section"] = section_header_value(name)
    return PlainTextResponse("\n".join(lines[start:end]), headers=out_headers)


def skill_section_put_text(path, ref: str, raw_body: bytes):
    """New whole-file text for a skill section upsert, plus the id written.

    Unlike /memory and /docs this is always an upsert: a skills file is a set
    of independent id-addressed records, so 'append if absent, replace if
    present' is the only useful meaning of a section PUT. An absent domain is
    created from the validated block alone (the publisher sends
    'If-None-Match: *' for one that does not exist yet).
    """
    raw_body = normalise_body(raw_body)
    validate_skill_headings(raw_body)
    if not SKILL_REF_RE.fullmatch(ref):
        raise HTTPException(
            status_code=422,
            detail="section must be a skill id 'msk-<12 hex>', got %r" % ref,
        )
    block_lines = raw_body.decode("utf-8").splitlines()
    headings = section_headers(block_lines)
    if len(headings) != 1 or headings[0][0] != 0:
        # Splicing a block with a second heading would inject another skill
        # into the file, and one that does not start with a heading is not a
        # section at all.
        raise HTTPException(
            status_code=422,
            detail="a section body must be exactly one skill section: one "
                   "'## msk-<12 hex> <title>' heading on its first line",
        )
    first = block_lines[0] if block_lines else ""
    m = SKILL_ID_RE.match(first)
    if not m:
        raise HTTPException(
            status_code=422,
            detail="section body's first line is not a valid skill heading: %r" % first,
        )
    if m.group(1) != ref:
        raise HTTPException(
            status_code=422,
            detail="heading id %s does not match the addressed id %s"
                   % (m.group(1), ref),
        )
    if not path.exists():
        new_lines = block_lines
    else:
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        bounds = skill_find_bounds(lines, ref)
        if bounds is None:
            new_lines = lines + ([""] if lines and lines[-1] != "" else []) + block_lines
        else:
            start, end, _name = bounds
            new_lines = lines[:start] + block_lines + lines[end:]
    new_text = "\n".join(new_lines)
    if not new_text.endswith("\n"):
        new_text += "\n"
    return new_text, m.group(1)


def skill_section_delete_text(path, ref: str, empty_detail: str) -> str:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    bounds = skill_find_bounds(lines, ref)
    if bounds is None:
        available = [n for _i, n in section_headers(lines)]
        raise HTTPException(
            status_code=404,
            detail="skill section '%s' not found; available sections: %s"
                   % (ref, ", ".join(available)),
        )
    start, end, _name = bounds
    head, tail = lines[:start], lines[end:]
    if head and tail and head[-1] == "" and tail[0] == "":
        tail = tail[1:]
    new_text = "\n".join(head + tail)
    if new_text.strip():
        if not new_text.endswith("\n"):
            new_text += "\n"
    elif new_text:
        new_text = ""
    if not new_text.strip():
        raise HTTPException(status_code=400, detail=empty_detail)
    return new_text


def skill_meta_of(lines: list, start: int, end: int) -> dict:
    """key=value pairs from the `<!-- skill: ... -->` comment, {} if absent.
    A malformed pair is simply not a pair; every consumer defaults to None."""
    for line in lines[start + 1 : end]:
        m = SKILL_META_RE.search(line)
        if not m:
            continue
        meta = {}
        for part in m.group(1).split():
            if "=" in part:
                key, value = part.split("=", 1)
                meta[key] = value
        return meta
    return {}


def skill_refs_of(lines: list, start: int, end: int) -> list:
    """Raw reference targets from the `refs:` line, e.g. 'ai-tooling-agents',
    'ai-tooling-config § Hooks', 'project:global'. Brackets are stripped; the
    inner text is returned exactly as written so a caller can match on it."""
    for line in lines[start + 1 : end]:
        stripped = line.strip()
        if not stripped.startswith("refs:"):
            continue
        out = []
        for part in stripped[5:].split("·"):
            target = part.strip()
            if target.startswith("[[") and target.endswith("]]"):
                target = target[2:-2].strip()
            if target and target not in out:
                out.append(target)
        return out
    return []


def skill_section_record(domain: str, lines: list, start: int, end: int, name: str) -> dict:
    m = SKILL_ID_RE.match("## " + name)
    sid = m.group(1) if m else None
    title = m.group(2) if m else name
    meta = skill_meta_of(lines, start, end)
    status = meta.get("status")
    if status not in SKILL_STATUSES:
        status = None
    uses = None
    if meta.get("uses", "").isdigit():
        uses = int(meta["uses"])
    last_used = meta.get("last_used")
    if last_used in (None, "-", ""):
        last_used = None
    return {
        "domain": domain,
        "id": sid,
        "title": title,
        "status": status,
        "uses": uses,
        "last_used": last_used,
        "refs": skill_refs_of(lines, start, end),
    }


def skill_sections_of(text: str, domain: str = "") -> list:
    lines = text.splitlines()
    return [
        skill_section_record(domain, lines, start, end, name)
        for start, end, name in section_spans(lines)
        if name
    ]


def skill_records() -> list:
    """Every skill section in every domain file, parsed for backlinks/index.
    Computed per request: no extra index file to fall out of step."""
    out = []
    for path in sorted(SKILLS_DIR.glob("*.md")):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lines = text.splitlines()
        for start, end, name in section_spans(lines):
            if not name:
                continue
            out.append(skill_section_record(path.stem, lines, start, end, name))
    return out


_pins_files = {}   # name -> ((mtime_ns, ctime_ns, size), [pin dicts])
_pins_lock = threading.Lock()
_STAT_SETTLE_NS = 20_000_000  # 20 ms: don't cache a signature from the current fs tick


def _file_pins(path: Path) -> list:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    mask = fence_mask(lines)
    file_out = []
    for i, line in enumerate(lines):
        if mask[i]:
            continue
        m = PIN_MARKER_RE.search(line)
        if m:
            kind = m.group(1).lower()
            claim_idx = claim_line_for_marker(lines, i, mask)
            file_out.append(
                {
                    "category": path.stem,
                    "section": section_at(lines, claim_idx),
                    "line": claim_idx + 1,
                    "kind": kind,
                    "text": lines[claim_idx].strip(),
                }
            )
            continue
        lm = LEGACY_PIN_RE.search(line)
        if lm:
            phrase = (lm.group(1) or lm.group(2)).lower()
            file_out.append(
                {
                    "category": path.stem,
                    "section": section_at(lines, i),
                    "line": i + 1,
                    "kind": LEGACY_PIN_KIND.get(phrase, phrase.replace(" ", "-")),
                    "text": line.strip(),
                    "legacy": True,
                }
            )
    return file_out


def scan_pins(prefix: str = "") -> list:
    """Every retraction/decision marker across /memory: explicit
    '<!-- pin: kind -->' comments, plus the legacy prose forms that predate
    them (RETRACTED, CORRECTED, "do not re-litigate/re-offer/re-open").
    Skips fenced code blocks, same as the section scanners. Cached per file
    by (mtime_ns, ctime_ns, size)."""
    with _pins_lock:
        out = []
        present = set()
        now_ns = time.time_ns()
        for path in sorted(DATA_DIR.glob("*.md")):
            name = path.name
            stem = path.stem
            present.add(name)
            if prefix and not (stem == prefix or stem.startswith(prefix)):
                continue
            try:
                st = path.stat()
            except FileNotFoundError:
                present.discard(name)
                continue
            sig = (
                (st.st_mtime_ns, st.st_ctime_ns, st.st_size)
                if now_ns - st.st_mtime_ns >= _STAT_SETTLE_NS
                else None
            )
            cached = _pins_files.get(name)
            if sig is None or cached is None or cached[0] != sig:
                try:
                    entries = _file_pins(path)
                except FileNotFoundError:
                    present.discard(name)
                    continue
                if sig is not None:
                    _pins_files[name] = (sig, entries)
                else:
                    _pins_files.pop(name, None)
            else:
                entries = cached[1]
            out.extend(entries)
        for dead in [k for k in _pins_files if k not in present]:
            _pins_files.pop(dead, None)
        return out


def claim_line_for_marker(lines: list, i: int, mask: list) -> int:
    """Which line an explicit <!-- pin: kind --> on line i is actually
    about. Prefers the claim text ON the marker's own line; failing that,
    the line ABOVE (the marker normally follows what it pins) as long as
    that line isn't itself a section heading or a boundary with nothing
    above it within the same section; only then falls back to the line
    below. This order matters: a marker sitting right before the next
    section's heading must not be reported as pinning that heading."""
    stripped = PIN_MARKER_RE.sub("", lines[i]).strip()
    if stripped:
        return i
    if (
        i - 1 >= 0
        and lines[i - 1].strip()
        and not mask[i - 1]
        and not SECTION_RE.match(lines[i - 1])
    ):
        return i - 1
    if (
        i + 1 < len(lines)
        and lines[i + 1].strip()
        and not mask[i + 1]
        and not SECTION_RE.match(lines[i + 1])
    ):
        return i + 1
    return i


# --------------------------------------------------------------------------
# auth routes — the browser trades the bearer token for a session cookie once
# --------------------------------------------------------------------------


@app.post("/auth/login")
async def login(request: Request):
    """Break-glass: trade the API token itself for a session cookie.

    Kept as the way in when Google is unreachable, when the allowlist is wrong,
    or when there is no browser to run a consent screen. It asks for no second
    factor by design -- whoever holds the token can already read and write the
    whole store through the API, so demanding one here would guard nothing."""
    key = webauth.client_key(request)
    if not login_throttle.allow(key):
        raise HTTPException(status_code=429, detail="too many attempts; wait a few minutes")

    try:
        supplied = str((await request.json()).get("token") or "")
    except Exception:
        supplied = ""

    if not supplied or not token_matches(supplied):
        login_throttle.record(key)
        raise HTTPException(status_code=401, detail="invalid token")

    response = JSONResponse({"authenticated": True, "via": "token"})
    set_session_cookie(response, request, webauth.SUBJECT_TOKEN)
    return response


def set_session_cookie(response, request: Request, subject: str, email: str = "") -> None:
    response.set_cookie(
        webauth.COOKIE_NAME,
        session.issue(subject, creds.keyver, email),
        max_age=webauth.SESSION_SECONDS,
        httponly=True,
        secure=webauth.cookie_secure(request),
        samesite="strict",
        path="/",
    )


def oauth_error(message: str, status: int = 403):
    """A dead end a human has landed on, so it answers in HTML rather than the
    JSON detail every other error here uses."""
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><title>Sign-in failed</title>"
        "<body style='font:14px system-ui;margin:3rem auto;max-width:32rem'>"
        "<h1 style='font-size:1.1rem'>Sign-in failed</h1><p>%s</p>"
        "<p><a href='/'>Back</a></p>" % html_escape(message),
        status_code=status,
    )


def html_escape(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


NEXT_COOKIE = "mem_next"


def safe_next(value: str) -> str:
    """Where to land after sign-in, if it is somewhere we are willing to go.
    Only the MCP consent page ever asks, and only a relative path to it is
    accepted: anything else would make sign-in an open redirect."""
    value = value or ""
    if (value.startswith("/oauth/authorize?") and len(value) <= 3000
            and not any(c in value for c in "\\\r\n\t<>\"'")):
        return value
    return ""


def read_next_cookie(request: Request) -> str:
    try:
        return webauth.b64u_decode(request.cookies.get(NEXT_COOKIE, "")).decode("utf-8")
    except Exception:
        return ""


def oauth_start(name: str, request: Request):
    """Begin a handshake. GET, because it is a top-level navigation."""
    if not creds.enabled(name):
        return oauth_error("%s sign-in is not configured on this server."
                           % webauth.PROVIDERS[name]["label"], 503)
    if not oauth_throttle.allow(webauth.client_key(request)):
        return oauth_error("Too many sign-in attempts. Wait a few minutes.", 429)

    cfg = creds.provider(name)
    verifier, challenge = webauth.pkce_pair()
    cookie_value, state = session.issue_oauth_state(verifier, creds.keyver, name)
    response = RedirectResponse(
        webauth.auth_url(name, cfg["client_id"], cfg["redirect_uri"], state, challenge),
        status_code=302,
    )
    response.set_cookie(
        webauth.OAUTH_COOKIE,
        cookie_value,
        max_age=webauth.OAUTH_SECONDS,
        httponly=True,
        secure=webauth.cookie_secure(request),
        # Lax, not Strict: this cookie has to survive the provider's top-level
        # redirect back here, and Strict would withhold it on exactly that
        # request. It carries only a PKCE verifier and expires in ten minutes.
        samesite="lax",
        path="/auth",
    )
    nxt = safe_next(request.query_params.get("next", ""))
    if nxt:
        # Same lifetime and SameSite as the state cookie, for the same reason.
        response.set_cookie(NEXT_COOKIE, webauth.b64u(nxt.encode("utf-8")), max_age=webauth.OAUTH_SECONDS, httponly=True,
                            secure=webauth.cookie_secure(request), samesite="lax",
                            path="/auth")
    else:
        response.delete_cookie(NEXT_COOKIE, path="/auth")
    return response


def oauth_callback(name: str, request: Request, code: str, state: str, error: str):
    label = webauth.PROVIDERS[name]["label"]
    if not creds.enabled(name):
        return oauth_error("%s sign-in is not configured on this server." % label, 503)
    key = webauth.client_key(request)
    if not oauth_throttle.allow(key):
        return oauth_error("Too many sign-in attempts. Wait a few minutes.", 429)
    if error:
        return oauth_error("%s reported: %s" % (label, error))

    # The provider name is inside the signed state cookie, so a callback cannot
    # be replayed against the other provider's endpoint.
    verifier = session.read_oauth_state(
        request.cookies.get(webauth.OAUTH_COOKIE), state, creds.keyver, name)
    if not verifier or not code:
        oauth_throttle.record(key)
        return oauth_error(
            "This sign-in link has expired or did not start here. Try again from "
            "the sign-in page.")

    try:
        emails = webauth.exchange_code(name, creds.provider(name), code, verifier)
    except webauth.AuthError as exc:
        oauth_throttle.record(key)
        return oauth_error(str(exc))

    email = creds.allowed(name, emails)
    if not email:
        oauth_throttle.record(key)
        sys.stderr.write("memory: rejected %s sign-in for %s\n" % (name, ", ".join(emails)))
        return oauth_error("%s is not allowed to sign in here." % html_escape(emails[0]))

    # An HTML hop rather than a 302: the session cookie is SameSite=Strict, and
    # a redirect issued while still inside the provider's cross-site navigation
    # would not carry it to the page it lands on. A same-site navigation
    # started by this page does.
    dest = safe_next(read_next_cookie(request)) or "/"
    response = HTMLResponse(
        "<!doctype html><meta charset=utf-8><title>Signed in</title>"
        "<script>location.replace(%s)</script>"
        "<body style='font:14px system-ui;margin:3rem auto;max-width:32rem'>"
        "<p>Signed in as %s. <a href='%s'>Continue</a>.</p>"
        % (js_string(dest), html_escape(email), esc(dest))
    )
    set_session_cookie(response, request, webauth.PROVIDERS[name]["subject"], email)
    response.delete_cookie(webauth.OAUTH_COOKIE, path="/auth")
    response.delete_cookie(NEXT_COOKIE, path="/auth")
    return response


# One pair of routes per provider rather than /auth/{provider}: the redirect URI
# is registered with the provider by hand, and a literal path is what a person
# reads back off the console screen to check it.


@app.get("/auth/google")
def google_start(request: Request):
    return oauth_start("google", request)


@app.get("/auth/google/callback")
def google_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    return oauth_callback("google", request, code, state, error)


@app.get("/auth/github")
def github_start(request: Request):
    return oauth_start("github", request)


@app.get("/auth/github/callback")
def github_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    return oauth_callback("github", request, code, state, error)


def require_browser(request: Request, what: str = "API keys") -> None:
    """Key management is cookie-only, and deliberately so.

    A minted key that could mint more keys would be able to issue itself
    successors that outlive its own revocation, which is the one property that
    makes revoking a key meaningless. Signing in -- with GitHub, or with the
    master token -- is the gate for handing out credentials.

    The X-Memory-Actor requirement from check_write_auth applies here too: a
    cookie alone does not prove the request came from our own page.
    """
    if check_auth(request) != "cookie":
        raise HTTPException(
            status_code=403,
            detail="%s can only be managed from a signed-in browser session" % what,
        )
    if not request.headers.get("x-memory-actor"):
        raise HTTPException(
            status_code=403,
            detail="X-Memory-Actor header required",
        )


# Minting a key or consenting to a connector hands out a credential that
# outlives the session, so it takes a sign-in from the last few minutes, not
# any cookie up to 30 days old: script running in a signed-in tab (the
# 2026-09-26 audit's kill chain) cannot quietly mint itself a permanent key.
RECENT_AUTH_SECONDS = 15 * 60


def require_recent_auth(request: Request, action: str = "create a key") -> None:
    info = session.read(request.cookies.get(webauth.COOKIE_NAME), creds.keyver)
    if not info or not info.fresh(RECENT_AUTH_SECONDS):
        raise HTTPException(
            status_code=403,
            detail="sign out and sign in again to %s "
                   "(needs a sign-in from the last %d minutes)"
                   % (action, RECENT_AUTH_SECONDS // 60),
        )


@app.get("/auth/keys")
def list_keys(request: Request):
    require_browser(request)
    return JSONResponse({"keys": keystore.listing(), "grants": oauth.listing()})


@app.post("/auth/keys")
async def create_key(request: Request):
    require_browser(request)
    require_recent_auth(request)
    try:
        data = await request.json()
    except Exception:
        data = {}
    name = str((data or {}).get("name") or "")
    # Absent or "all" is today's key; anything else must be a scope we know,
    # because an unrecognised one would fall through key_scope_allows to the
    # deny-everything tail rather than granting what the caller asked for.
    scope = str((data or {}).get("scope") or "all")
    if scope not in apikeys.SCOPES:
        raise HTTPException(
            status_code=422,
            detail="unknown scope %r; choose one of: %s"
                   % (scope, ", ".join(apikeys.SCOPES)),
        )
    try:
        rec, secret = keystore.create(name, creds.keyver, scope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    sys.stderr.write("memory: minted api key %s (%s, scope %s)\n"
                     % (rec["id"], rec["name"], rec.get("scope") or "all"))
    # The secret appears in this one response and is never recoverable: only its
    # SHA-256 is stored.
    return JSONResponse({"id": rec["id"], "name": rec["name"],
                         "created": rec["created"], "scope": rec.get("scope") or "all",
                         "value": secret})


@app.delete("/auth/keys/{key_id}")
def delete_key(request: Request, key_id: str):
    require_browser(request)
    if not keystore.delete(key_id):
        raise HTTPException(status_code=404, detail="no such key")
    sys.stderr.write("memory: deleted api key %s\n" % key_id)
    return JSONResponse({"deleted": key_id})


# --------------------------------------------------------------------------
# passkeys -- see passkeys.py. The routes translate HTTP and decide who may
# call; every WebAuthn check lives in the module.
#
#   register/*   cookie session + X-Memory-Actor + recent sign-in. A passkey is
#                a credential that outlives the session, so it is gated exactly
#                like minting a key -- and a bearer caller can no more register
#                one than it can mint itself a successor.
#   login/*      public. That is the point of them, so they are the two routes
#                here written for a caller who holds nothing: throttled,
#                body-capped, and answering every refusal identically.
#   passkeys     list and delete: cookie session + X-Memory-Actor, like keys.
# --------------------------------------------------------------------------

# A real register/verify body is ~1.5 kB (RSA: ~3 kB). Counted as it streams.
PASSKEY_MAX_BODY = 32 * 1024


def require_passkeys() -> passkeys.RelyingParty:
    """Called first on every passkey route, before who-may-call is looked at:
    off means 503 for everyone, and says nothing /auth/me does not already
    tell an anonymous caller."""
    if PASSKEY_RP is None:
        raise HTTPException(status_code=503,
                            detail="passkey sign-in is not configured on this server")
    return PASSKEY_RP


async def passkey_body(request: Request):
    """The JSON object in the body, or None for anything else -- too large,
    not JSON, not an object. The caller refuses None the way it refuses any
    other failed check, so a malformed body is not a distinguishable answer."""
    try:
        data = json.loads(await read_capped_body(request, PASSKEY_MAX_BODY))
    except (HTTPException, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def passkey_bind(request: Request, ceremony: str) -> str:
    """What a challenge cookie is tied to besides its ceremony.

    Always the process's challenge epoch (passkeys.Challenges: a cookie from
    before a restart must not verify, because the list of spent challenges did
    not survive it). For registration also the session cookie itself, so the
    challenge is good for the one sign-in it was issued to and not for
    whichever session the browser holds by the time verify is called."""
    if ceremony == "create":
        return pk_challenges.epoch + ":" + (request.cookies.get(webauth.COOKIE_NAME) or "")
    return pk_challenges.epoch


def passkey_options(request: Request, ceremony: str, public_key: dict):
    cookie_value, challenge = session.issue_challenge(
        ceremony, creds.keyver, passkey_bind(request, ceremony))
    response = JSONResponse({"publicKey": dict(public_key, challenge=challenge)},
                            headers={"Cache-Control": "no-store"})
    response.set_cookie(
        webauth.PASSKEY_COOKIE,
        cookie_value,
        max_age=webauth.PASSKEY_SECONDS,
        httponly=True,
        secure=webauth.cookie_secure(request),
        # Strict, unlike the OAuth state cookie: nothing in a passkey ceremony
        # leaves this site, so there is no cross-site return trip to survive.
        samesite="strict",
        path="/auth/passkey",
    )
    return response


def take_challenge(request: Request, ceremony: str):
    """The challenge this browser was issued for `ceremony`, or None -- and
    whichever it is, it is spent now. Called before the body is examined, so
    an attempt that goes on to fail has still used its challenge up: a
    challenge is one try, not one success."""
    challenge = session.read_challenge(request.cookies.get(webauth.PASSKEY_COOKIE),
                                       ceremony, creds.keyver,
                                       passkey_bind(request, ceremony))
    if challenge is None or not pk_challenges.spend(challenge):
        return None
    return challenge


def passkey_user_id(rp: passkeys.RelyingParty) -> str:
    """The WebAuthn user handle. One owner per instance, so one constant per
    instance: an authenticator then files every passkey for this site under a
    single account instead of offering a picker of identical entries. It is
    derived, not stored, and identifies nothing -- sign-in ignores the
    userHandle that comes back."""
    seed = "memory-passkey-user:%s:%s" % (VAULT, rp.id)
    return webauth.b64u(hashlib.sha256(seed.encode("utf-8")).digest()[:16])


@app.post("/auth/passkey/register/options")
def passkey_register_options(request: Request):
    rp = require_passkeys()
    require_browser(request, "passkeys")
    require_recent_auth(request, "add a passkey")
    return passkey_options(request, "create", {
        "rp": {"id": rp.id, "name": "Claude Memory (%s)" % VAULT},
        "user": {"id": passkey_user_id(rp), "name": VAULT, "displayName": VAULT},
        "pubKeyCredParams": [{"type": "public-key", "alg": alg}
                             for alg in passkeys.ALGORITHMS],
        # Both "required": a discoverable credential is what lets login/options
        # name no credential at all, and user verification is the second
        # factor (passkeys.parse_auth_data refuses an assertion without it).
        "authenticatorSelection": {"residentKey": "required",
                                   "userVerification": "required"},
        "attestation": "none",
        "timeout": webauth.PASSKEY_SECONDS * 1000,
        "excludeCredentials": [{"type": "public-key", "id": cid}
                               for cid in pkstore.credential_ids()],
    })


@app.post("/auth/passkey/register/verify")
async def passkey_register_verify(request: Request):
    # Who may register is settled before the challenge is touched: a refused
    # caller neither learns whether its challenge was good nor uses it up.
    rp = require_passkeys()
    require_browser(request, "passkeys")
    require_recent_auth(request, "add a passkey")
    challenge = take_challenge(request, "create")
    body = await passkey_body(request)
    try:
        if challenge is None:
            raise passkeys.PasskeyError("this passkey prompt has expired, was already used "
                                        "or did not start here; try again")
        if body is None:
            raise passkeys.PasskeyError("body must be a JSON object")
        rec = await run_in_threadpool(
            lambda: pkstore.add(passkeys.parse_registration(rp, challenge, body)))
    except passkeys.PasskeyError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except passkeys.StoreError as exc:
        sys.stderr.write("memory: passkey store: %s\n" % exc)
        raise HTTPException(status_code=503, detail="the passkey store is unavailable")
    sys.stderr.write("memory: registered passkey %s (%s, %s)\n"
                     % (rec["id"], rec["name"], passkeys.ALG_NAMES[rec["alg"]]))
    response = JSONResponse({"id": rec["id"], "name": rec["name"], "created": rec["created"]},
                            headers={"Cache-Control": "no-store"})
    response.delete_cookie(webauth.PASSKEY_COOKIE, path="/auth/passkey")
    return response


@app.post("/auth/passkey/login/options")
def passkey_login_options(request: Request):
    rp = require_passkeys()
    if not passkey_throttle.allow(webauth.client_key(request)):
        raise HTTPException(status_code=429, detail="too many attempts; wait a few minutes")
    # allowCredentials is always empty and the store is never read here: the
    # answer is the same with no passkey registered as with ten, so asking
    # teaches a stranger nothing -- not even whether there is anything to attack.
    return passkey_options(request, "get", {
        "rpId": rp.id,
        "userVerification": "required",
        "allowCredentials": [],
        "timeout": webauth.PASSKEY_SECONDS * 1000,
    })


@app.post("/auth/passkey/login/verify")
async def passkey_login_verify(request: Request):
    rp = require_passkeys()
    key = webauth.client_key(request)
    # Checked before anything is parsed, and a locked-out address gets 429 for
    # a valid assertion too: the lock is on the address, not on being wrong.
    if not passkey_throttle.allow(key):
        raise HTTPException(status_code=429, detail="too many attempts; wait a few minutes")
    challenge = take_challenge(request, "get")
    body = await passkey_body(request)
    try:
        if challenge is None:
            raise passkeys.PasskeyError("challenge missing, expired or already used")
        if body is None:
            raise passkeys.PasskeyError("body is not a JSON object")
        rec = await run_in_threadpool(
            lambda: pkstore.sign_in(*passkeys.parse_assertion(rp, challenge, body)))
    except passkeys.PasskeyError as exc:
        passkey_throttle.record(key)
        # The reason goes to the journal and only there. Every refusal -- no
        # such credential, wrong signature, stale challenge, malformed body --
        # leaves as this one status and this one body, so the route cannot be
        # used to find out which credential ids exist.
        sys.stderr.write("memory: refused passkey sign-in from %r: %s\n" % (key, exc))
        raise HTTPException(status_code=401, detail="passkey sign-in failed")
    except passkeys.StoreError as exc:
        # The assertion was good but the new counter could not be written.
        # Refused: accepting it would accept the same counter again next time.
        sys.stderr.write("memory: passkey store: %s\n" % exc)
        raise HTTPException(status_code=503, detail="the passkey store is unavailable")
    sys.stderr.write("memory: passkey sign-in with %s (%s)\n" % (rec.get("id"), rec.get("name")))
    response = JSONResponse({"authenticated": True, "via": "passkey"},
                            headers={"Cache-Control": "no-store"})
    set_session_cookie(response, request, webauth.SUBJECT_PASSKEY)
    response.delete_cookie(webauth.PASSKEY_COOKIE, path="/auth/passkey")
    return response


@app.get("/auth/passkeys")
def list_passkeys(request: Request):
    require_passkeys()
    require_browser(request, "passkeys")
    return JSONResponse({"passkeys": pkstore.listing()})


@app.delete("/auth/passkeys/{passkey_id}")
def delete_passkey(request: Request, passkey_id: str):
    # No recent sign-in asked for, as with keys: deleting hands out nothing,
    # and the owner who has just lost a phone should not first have to find a
    # way to sign in again.
    require_passkeys()
    require_browser(request, "passkeys")
    try:
        found = pkstore.delete(passkey_id)
    except passkeys.StoreError as exc:
        sys.stderr.write("memory: passkey store: %s\n" % exc)
        raise HTTPException(status_code=503, detail="the passkey store is unavailable")
    if not found:
        raise HTTPException(status_code=404, detail="no such passkey")
    sys.stderr.write("memory: deleted passkey %s\n" % passkey_id)
    return JSONResponse({"deleted": passkey_id})


# --------------------------------------------------------------------------
# container passes -- see passes.py. Issued by bearer callers (in practice the
# memory_issue_pass MCP tool); a pass itself cannot reach these routes, since
# check_write_auth / check_auth do not accept one, so it cannot mint successors.
# --------------------------------------------------------------------------


@app.post("/auth/passes")
async def issue_pass(request: Request):
    check_write_auth(request)
    try:
        data = json.loads(await request.body() or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="body must be JSON")
    try:
        secret, rec = passstore.issue(data.get("slugs"), data.get("mode") or "read", actor(request))
    except passes.PassError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    sys.stderr.write("memory: issued pass %s (%s, %s) to %s\n"
                     % (rec["id"], ",".join(rec["slugs"]), rec["mode"], rec["issuer"]))
    return JSONResponse(dict(rec, secret=secret), headers={"Cache-Control": "no-store"})


@app.get("/auth/passes")
def list_passes(request: Request):
    check_auth(request)
    return JSONResponse(passstore.list())


@app.delete("/auth/passes")
def revoke_all_passes(request: Request):
    check_write_auth(request)
    return JSONResponse({"revoked": passstore.revoke("")})


@app.delete("/auth/passes/{pass_id}")
def revoke_pass(pass_id: str, request: Request):
    check_write_auth(request)
    n = passstore.revoke(pass_id)
    if not n:
        raise HTTPException(status_code=404, detail="no such live pass")
    return JSONResponse({"revoked": n})


# --------------------------------------------------------------------------
# scoped read-only DS tokens -- see dstokens.py. Issue / renew / revoke need a
# full key (check_write_auth); a dst_ token itself is accepted only by /mcp, so
# it can neither renew nor mint.
# --------------------------------------------------------------------------


def dstoken_classes(allow, deny) -> dict:
    names = sorted(p.stem for p in DATA_DIR.glob("*.md"))
    by = {"allowed": [], "denied": [], "unclassified": []}
    for n in names:
        by[dstokens.classify(n, allow, deny)].append(n)
    return by


@app.post("/auth/dstokens")
async def issue_dstoken(request: Request):
    check_write_auth(request)
    try:
        data = json.loads(await request.body() or b"{}")
    except ValueError:
        raise HTTPException(status_code=400, detail="body must be JSON")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    try:
        secret, rec = dstore.issue(data.get("allow"), data.get("deny"), data.get("job"),
                                   actor(request), data.get("ttl_sec"))
    except dstokens.TokenError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    by = dstoken_classes(rec["allow"], rec["deny"])
    sys.stderr.write("memory: issued ds-token %s job=%s ttl=%ds to %s (%d visible, %d denied, "
                     "%d unclassified)\n" % (rec["id"], rec["job"], rec["ttl_sec"], rec["issuer"],
                                            len(by["allowed"]), len(by["denied"]),
                                            len(by["unclassified"])))
    return JSONResponse(dict(rec, secret=secret, visible=len(by["allowed"]),
                             denied=len(by["denied"]), unclassified=by["unclassified"]),
                        headers={"Cache-Control": "no-store"})


@app.get("/auth/dstokens")
def list_dstokens(request: Request):
    check_auth(request)
    return JSONResponse(dstore.list())


@app.delete("/auth/dstokens")
def revoke_all_dstokens(request: Request):
    check_write_auth(request)
    return JSONResponse({"revoked": dstore.revoke_all()})


@app.get("/auth/dstokens/{token_id}")
def get_dstoken(token_id: str, request: Request):
    check_auth(request)
    rec = dstore.get(token_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="no such token")
    return JSONResponse(rec)


@app.post("/auth/dstokens/{token_id}/renew")
def renew_dstoken(token_id: str, request: Request):
    check_write_auth(request)
    rec = dstore.renew(token_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="token unknown, expired or revoked")
    return JSONResponse(rec)


@app.delete("/auth/dstokens/{token_id}")
def revoke_dstoken(token_id: str, request: Request):
    check_write_auth(request)
    rec = dstore.revoke(token_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="token unknown, expired or revoked")
    sys.stderr.write("memory: revoked ds-token %s\n" % token_id)
    return JSONResponse({"revoked": 1, "token": rec})


# The container-side client for passes. Public on purpose: it is published
# source (clients/memfiles.py, same as the repo) and holds no secret, and a
# container fetching it before it has exported its pass is the normal order.
MEMFILES_CLIENT = Path(__file__).parent / "clients" / "memfiles.py"


@app.get("/xfer/memfiles.py")
def memfiles_client():
    try:
        return PlainTextResponse(MEMFILES_CLIENT.read_text(encoding="utf-8"),
                                 media_type="text/x-python; charset=utf-8")
    except OSError:
        raise HTTPException(status_code=404, detail="client not installed")


@app.post("/auth/logout")
def logout(request: Request):
    response = JSONResponse({"authenticated": False})
    response.delete_cookie(webauth.COOKIE_NAME, path="/")
    return response


@app.get("/auth/me")
def whoami(request: Request):
    """Deliberately never 401s — the shell asks this to decide which view to
    render, and a 401 there would be an error the UI has to swallow anyway.

    It also reports which OAuth providers are configured, so the login page
    shows a button only when pressing it would work."""
    info = session.read(request.cookies.get(webauth.COOKIE_NAME), creds.keyver)
    via = {webauth.SUBJECT_TOKEN: "token", webauth.SUBJECT_PASSKEY: "passkey"}
    via.update({spec["subject"]: name for name, spec in webauth.PROVIDERS.items()})
    return JSONResponse({
        "authenticated": bool(info),
        "via": (via.get(info.subject) if info else None),
        "email": (info.email if info else ""),
        "providers": creds.enabled_providers,
        # Kept for the older shell that only knew about Google, so a browser
        # holding a cached app.js does not lose its sign-in button.
        "google": creds.enabled("google"),
        # Configured, not "one is registered": whether the owner has a passkey
        # is nobody's business before they have signed in.
        "passkey": PASSKEY_RP is not None,
    })


# --------------------------------------------------------------------------
# routes — static paths MUST be declared before /memory/{category}
# --------------------------------------------------------------------------


@app.get("/memory")
def list_categories(request: Request):
    check_auth(request)
    return JSONResponse(sorted(p.stem for p in DATA_DIR.glob("*.md")))


@app.get("/memory/recent")
def recent(request: Request, days: int = 7, ns: str = "all", prefix: str = "",
           limit: int = 50):
    """What changed lately, newest first, from one git log over the data dir.

    Each touched *.md file of each commit is one record; the subject written by
    commit_subject() supplies verb, section, actor and note. The skills tree is
    skipped (its own index is authoritative). days is clamped to 1-90, limit to
    1-200, and prefix keeps names that equal it or start with it.
    """
    check_auth(request)
    if ns not in ("memory", "docs", "all"):
        raise HTTPException(status_code=400, detail="invalid ns")
    days = max(1, min(days, 90))
    limit = max(1, min(limit, 200))

    def unparsed(subject):
        return "", "", "", subject

    def parse_subject(subject):
        left, sep, right = subject.partition(" via ")
        if not sep:
            return unparsed(subject)
        bits = left.split(" ", 1)
        if len(bits) != 2:
            return unparsed(subject)
        verb, target = bits[0].strip(), bits[1].strip()
        if target.startswith("doc "):
            target = target[4:]
        elif target.startswith("skill "):
            target = target[6:]
        _name, _hash, section = target.partition("#")
        actor_name, dash, note_text = right.partition(" — ")
        if not dash:
            actor_name, note_text = right, ""
        return verb, section, actor_name.strip(), note_text.strip()

    log = git("log", "--since", "%d days ago" % days, "--name-only",
              "--format=@@@%H%x1f%aI%x1f%s", check=False)
    if log.returncode != 0:
        return JSONResponse([])

    out = []
    commit = None
    for line in log.stdout.splitlines():
        if line.startswith("@@@"):
            fields = line[3:].split("\x1f")
            sha = fields[0] if fields else ""
            date = fields[1] if len(fields) > 1 else ""
            subject = fields[2] if len(fields) > 2 else ""
            commit = {"sha": sha[:7], "date": date, "subject": subject}
            continue
        path = line.strip()
        if commit is None or not path or not path.endswith(".md"):
            continue
        if path.startswith("skills/"):
            continue
        kind = "doc" if path.startswith("docs/") else "memory"
        if ns == "memory" and kind != "memory":
            continue
        if ns == "docs" and kind != "doc":
            continue
        name = Path(path).stem
        if prefix and not (name == prefix or name.startswith(prefix)):
            continue
        verb, section, actor_name, note_text = parse_subject(commit["subject"])
        out.append({
            "date": commit["date"], "kind": kind, "name": name, "section": section,
            "verb": verb, "actor": actor_name, "note": note_text, "sha": commit["sha"],
        })
        if len(out) >= limit:
            return JSONResponse(out)
    return JSONResponse(out)


@app.get("/memory/index")
def index(request: Request, prefix: str = ""):
    """Cheap map of the whole store: sizes, mtimes, and '##' section names."""
    check_auth(request)
    out = []
    paths = sorted(DATA_DIR.glob("*.md"))
    if prefix:
        paths = [p for p in paths if p.stem == prefix or p.stem.startswith(prefix)]
    for path in paths:
        raw = path.read_bytes()   # blob sha of disk bytes, same as GET and the write guard
        text = raw.decode("utf-8")
        stat = path.stat()
        out.append(
            {
                "category": path.stem,
                "bytes": stat.st_size,
                "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
                "etag": blob_sha(raw),
                "sections": sections_of(text),
                "docs": doc_refs_of(text),
                "refs": category_refs_of(text, path.stem),
            }
        )
    return JSONResponse(out)


_rank_files = {}       # (kind, name) -> ((mtime_ns, ctime_ns, size) | None, [searchrank.Unit])
_rank_kind_data = {}    # kind -> ([searchrank.Unit], Counter df, int total_length)
_rank_cache = {}        # scope -> searchrank.Index
_rank_lock = threading.Lock()   # sync routes run in a threadpool; build once, not per request
_RANK_KINDS = {"memory": ("memory",), "docs": ("doc",), "skills": ("skill",),
               "all": ("memory", "doc", "skill")}


def _rank_dir(kind: str) -> Path:
    return {"memory": DATA_DIR, "doc": DOCS_DIR, "skill": SKILLS_DIR}[kind]


def _rank_df_apply(df: Counter, units: list, delta: int) -> int:
    total = 0
    for u in units:
        total += u.length
        for tok in u.tf:
            nxt = df.get(tok, 0) + delta
            if nxt:
                df[tok] = nxt
            else:
                df.pop(tok, None)
    return total


def rank_index(scope: str) -> searchrank.Index:
    """The ranked-search index for a scope, updated incrementally per file
    (mtime_ns, ctime_ns, size). It is derived and disposable -- the markdown on disk
    stays the only source of truth. A file deleted between the glob and the
    read is skipped, not a 500. All changed files are read and parsed before
    any cached state is mutated, so a read error leaves the index consistent.
    The Units of each kind are built once and shared by every scope that
    includes it; each published Index gets its own copied `df` so a search in
    another thread never sees a half-updated counter."""
    with _rank_lock:
        for kind in _RANK_KINDS[scope]:
            now_ns = time.time_ns()
            present = {}
            for p in sorted(_rank_dir(kind).glob("*.md")):
                try:
                    st = p.stat()
                except FileNotFoundError:
                    continue
                sig = (
                    (st.st_mtime_ns, st.st_ctime_ns, st.st_size)
                    if now_ns - st.st_mtime_ns >= _STAT_SETTLE_NS
                    else None
                )
                present[p.name] = (p, sig)

            removed = [name for (k, name) in _rank_files if k == kind and name not in present]
            changed = [
                name for name, (_p, sig) in present.items()
                if sig is None
                or (cached := _rank_files.get((kind, name))) is None
                or cached[0] != sig
            ]
            if kind in _rank_kind_data and not removed and not changed:
                continue

            parsed = {}
            gone = []
            for name in changed:
                p, sig = present[name]
                try:
                    lines = p.read_text(encoding="utf-8").splitlines()
                except FileNotFoundError:
                    gone.append(name)
                    continue
                parsed[name] = (
                    sig,
                    searchrank.make_units(kind, p.stem, lines, section_spans(lines)),
                )

            if kind in _rank_kind_data:
                _old_units, df, total_length = _rank_kind_data[kind]
            else:
                df, total_length = Counter(), 0

            for name in gone:
                present.pop(name, None)
                old_entry = _rank_files.pop((kind, name), None)
                if old_entry is not None:
                    total_length -= _rank_df_apply(df, old_entry[1], -1)

            for name in removed:
                old_entry = _rank_files.pop((kind, name))
                total_length -= _rank_df_apply(df, old_entry[1], -1)

            for name, (sig, new_units) in parsed.items():
                old_entry = _rank_files.get((kind, name))
                if old_entry is not None:
                    total_length -= _rank_df_apply(df, old_entry[1], -1)
                total_length += _rank_df_apply(df, new_units, 1)
                _rank_files[(kind, name)] = (sig, new_units)

            units_list = []
            for name in sorted(present):
                entry = _rank_files.get((kind, name))
                if entry is not None:
                    units_list.extend(entry[1])
            _rank_kind_data[kind] = (units_list, df, total_length)

            for sc, kinds in _RANK_KINDS.items():
                if kind in kinds:
                    _rank_cache.pop(sc, None)

        cached = _rank_cache.get(scope)
        if cached is not None:
            return cached
        units = []
        df = Counter()
        total_length = 0
        for kind in _RANK_KINDS[scope]:
            k_units, k_df, k_total = _rank_kind_data[kind]
            units.extend(k_units)
            df.update(k_df)
            total_length += k_total
        index = searchrank.Index(units, df=df, total_length=total_length)
        _rank_cache[scope] = index
        return index


@app.get("/memory/search")
def search(
    request: Request,
    q: str = "",
    limit: int = SEARCH_LIMIT_DEFAULT,
    full: int = 0,
    scope: str = "memory",
    mode: str = "and",
    prefix: str = "",
):
    """AND-match over space-separated terms, case-insensitive.

    scope=memory (default) searches only /memory, byte-identical to the
    response shape from before docs existed -- no 'kind' key, no doc hits.
    scope=docs searches only /docs; scope=skills searches only /skills;
    scope=all searches all three, memory first, then docs, then skills.

    mode=rank instead ranks whole sections by BM25 with OR semantics (see
    searchrank.py): one hit per section, best first, each carrying 'score'
    and 'matched' -- the query terms that section actually contains, so a
    partial match is visible as one. mode=and (default) is unchanged.
    """
    check_auth(request)
    keep = None
    if prefix:
        def keep(name):
            return name == prefix or name.startswith(prefix)
    return JSONResponse(do_search(q, limit, full, scope, mode, keep=keep))


def do_search(q: str, limit: int, full: int, scope: str, mode: str, keep=None) -> list:
    """The search itself. `keep(name)` (scoped DS tokens, dstokens.py) drops
    hits of a category *before* the limit is applied, so a broad query whose
    first matches sit in hidden categories still fills up from visible ones.
    Docs hits are only reachable with scope != memory, which scoped callers
    never pass."""
    if scope not in SEARCH_SCOPES:
        raise HTTPException(status_code=400, detail="invalid scope")
    if mode not in SEARCH_MODES:
        raise HTTPException(status_code=400, detail="invalid mode")
    terms = [t.lower() for t in q.split() if t]
    if not terms:
        raise HTTPException(status_code=400, detail="q is required")
    limit = max(1, min(limit, SEARCH_LIMIT_MAX))

    hits = []

    if mode == "rank":
        idx = rank_index(scope)
        if keep is not None:
            # statistics (idf, avgdl) must come from visible units only, or the
            # scores of visible hits would leak what hidden sections contain
            idx = searchrank.Index([u for u in idx.units if keep(u.name)])
        for h in idx.search(q, limit if keep is None else 100000):
            u = h.unit
            if keep is not None and not keep(u.name):
                continue
            hit = {
                {"memory": "category", "doc": "doc", "skill": "skill"}[u.kind]: u.name,
                "section": u.section,
                "line": h.line + 1,
                "score": round(h.score, 3),
                "matched": h.matched,
            }
            if scope != "memory":
                hit["kind"] = u.kind
            if full:
                hit["body"] = "\n".join(u.lines[u.start : u.end])
            else:
                hit["snippet"] = u.lines[h.line].strip()[:SNIPPET_CHARS]
            hits.append(hit)
            if len(hits) >= limit:
                break
        return hits

    def scan(paths, kind):
        for path in paths:
            if keep is not None and not keep(path.stem):
                continue
            lines = path.read_text(encoding="utf-8").splitlines()
            for i, line in enumerate(lines):
                low = line.lower()
                if not all(t in low for t in terms):
                    continue
                if kind == "memory":
                    hit = {"category": path.stem, "section": section_at(lines, i), "line": i + 1}
                elif kind == "doc":
                    hit = {"doc": path.stem, "section": section_at(lines, i), "line": i + 1}
                else:
                    hit = {"skill": path.stem, "section": section_at(lines, i), "line": i + 1}
                if scope != "memory":
                    hit["kind"] = kind
                if full:
                    hit["body"] = section_body(lines, i)
                else:
                    hit["snippet"] = line.strip()[:SNIPPET_CHARS]
                hits.append(hit)
                if len(hits) >= limit:
                    return True
        return False

    if scope in ("memory", "all"):
        if scan(sorted(DATA_DIR.glob("*.md")), "memory"):
            return hits
    if scope in ("docs", "all"):
        if scan(sorted(DOCS_DIR.glob("*.md")), "doc"):
            return hits
    if scope in ("skills", "all"):
        if scan(sorted(SKILLS_DIR.glob("*.md")), "skill"):
            return hits
    return hits


@app.get("/memory/pins")
def pins(request: Request, count: int = 0, prefix: str = ""):
    """Machine-readable retraction/decision markers across the whole store.
    Declared above /memory/{category} so 'pins' is never parsed as a
    category name."""
    check_auth(request)
    result = scan_pins(prefix=prefix)
    if count:
        return JSONResponse({"count": len(result)})
    return JSONResponse(result)


def history_of(rel: str, path: Path, limit: int) -> list:
    try:
        log = git(
            "log",
            "--max-count=%d" % max(1, min(limit, 500)),
            "--format=%H%x1f%aI%x1f%s",
            "--",
            rel,
        )
    except subprocess.CalledProcessError:
        raise HTTPException(status_code=500, detail="git log failed")

    rows = []
    for line in log.stdout.splitlines():
        sha, date, subject = (line.split("\x1f", 2) + ["", ""])[:3]
        rows.append((sha, date, subject))

    sizes = []
    if rows:
        spec = "".join("%s:%s\n" % (sha, rel) for sha, _date, _subject in rows)
        size_res = git("cat-file", "--batch-check=%(objectsize)", input=spec, check=False)
        batch_lines = size_res.stdout.splitlines() if size_res.returncode == 0 else []
        for i in range(len(rows)):
            sline = batch_lines[i].strip() if i < len(batch_lines) else ""
            sizes.append(int(sline) if sline.isdigit() else None)

    out = []
    for (sha, date, subject), nbytes in zip(rows, sizes):
        out.append(
            {
                "sha": sha,
                "short": sha[:8],
                "date": date,
                "bytes": nbytes,
                "message": subject,
            }
        )
    if not out and not path.exists():
        raise HTTPException(status_code=404, detail="not found")
    return out


@app.get("/memory/{category}/history")
def history(category: str, request: Request, limit: int = 50):
    check_auth(request)
    path = validate_category(category)
    return JSONResponse(history_of(path.name, path, limit))


@app.get("/memory/{category}")
def get_category(category: str, request: Request, rev: str = "", section: str = ""):
    check_auth(request)
    path = validate_category(category)

    if rev:
        if not REV_RE.fullmatch(rev):
            raise HTTPException(status_code=400, detail="invalid rev")
        show = git("show", "%s:%s" % (rev, path.name), check=False)
        if show.returncode != 0:
            raise HTTPException(status_code=404, detail="rev or path not found")
        headers = {"ETag": '"%s"' % blob_sha(show.stdout.encode("utf-8")), "X-Memory-Rev": rev}
        if section:
            return section_response(show.stdout, section, headers)
        return PlainTextResponse(show.stdout, headers=headers)

    if not path.exists():
        raise HTTPException(status_code=404, detail="not found")
    # Hash the bytes ON DISK, not the decoded text. read_text() applies universal
    # newline translation, so a file stored with CRLF is served as LF and hashes
    # differently from what require_precondition() sees. The client then sends back
    # a correct-looking ETag and every write 409s forever with no concurrent writer.
    # This also restores the documented invariant that the ETag IS the git blob id.
    # Found 2026-08-28 on infra-rpi4-ops, poisoned by a Windows-authored PUT.
    raw = path.read_bytes()
    body = raw.decode("utf-8")
    headers = {"ETag": '"%s"' % blob_sha(raw)}
    if section:
        return section_response(body, section, headers)
    return PlainTextResponse(body, headers=headers)


@app.put("/memory/{category}")
async def put_category(
    category: str, request: Request, section: str = "", mode: str = "", rename_to: str = ""
):
    check_write_auth(request)
    path = validate_category(category)
    refuse_readonly(category)
    # Body first: await is a yield point, so checking the precondition before it lets
    # two slow-uploading writers both pass the check before either writes.
    raw_body = await request.body()

    def write():
        require_precondition(path, request)

        if section:
            new_text, heading_name = section_put_text(
                path, section, raw_body, mode, rename_to,
                "category '%s' does not exist; PUT it whole (without ?section) "
                "first, then upsert into it" % category,
            )
            path.write_bytes(new_text.encode("utf-8"))   # not write_text: os.linesep would reintroduce CRLF
            out_body = new_text.encode("utf-8")
            committed = git_commit(commit_subject("PUT", "%s#%s" % (category, heading_name), request))
            return PlainTextResponse(
                "OK", headers=commit_headers({"ETag": '"%s"' % blob_sha(out_body)}, committed)
            )

        existed = path.exists()
        # Hash what we WROTE, not what arrived. Returning blob_sha(raw_body) after writing
        # the normalised bytes hands the caller an ETag the write guard will reject on its
        # very next request -- the original bug, reintroduced from the other end.
        stored = normalise_body(raw_body)
        path.write_bytes(stored)
        committed = git_commit(commit_subject("PUT" if existed else "CREATE", category, request))

        return PlainTextResponse(
            "OK", headers=commit_headers({"ETag": '"%s"' % blob_sha(stored)}, committed)
        )

    return await locked_write(write)


@app.delete("/memory/{category}")
async def delete_category(category: str, request: Request, section: str = ""):
    check_write_auth(request)
    path = validate_category(category)
    refuse_readonly(category)

    def write():
        if not path.exists():
            raise HTTPException(status_code=404, detail="not found")
        require_precondition(path, request)

        if section:
            new_text = section_delete_text(
                path, section,
                "deleting section '%s' would leave '%s' empty; delete the whole "
                "category instead (DELETE /memory/%s with no ?section)"
                % (section, category, category),
            )
            path.write_bytes(new_text.encode("utf-8"))   # not write_text: os.linesep would reintroduce CRLF
            committed = git_commit(commit_subject("DELETE", "%s#%s" % (category, section), request))
            return PlainTextResponse(
                "OK",
                headers=commit_headers(
                    {"ETag": '"%s"' % blob_sha(new_text.encode("utf-8"))}, committed
                ),
            )

        path.unlink()
        committed = git_commit(commit_subject("DELETE", category, request))
        return PlainTextResponse("OK", headers=commit_headers({}, committed))

    return await locked_write(write)


# --------------------------------------------------------------------------
# /docs — working documents (handoffs, specs): same primitives as /memory
# (blob_sha / require_precondition / git_commit / actor), a separate
# directory so every /memory endpoint's non-recursive glob stays blind to it.
# Declared above the static mount; /docs/index MUST precede /docs/{slug}, or
# "index" is parsed as a slug.
# --------------------------------------------------------------------------


@app.get("/docs")
def list_docs(request: Request):
    rec = check_doc_auth(request)
    names = sorted(p.stem for p in DOCS_DIR.glob("*.md"))
    if rec is not None:
        names = [n for n in names if passes.allows(rec, n, False)]
    return JSONResponse(names)


@app.get("/docs/index")
def doc_index(request: Request, prefix: str = ""):
    check_auth(request)   # not pass-reachable: it would list every doc's sections
    out = []
    paths = sorted(DOCS_DIR.glob("*.md"))
    if prefix:
        paths = [p for p in paths if p.stem == prefix or p.stem.startswith(prefix)]
    for path in paths:
        raw = path.read_bytes()   # blob sha of disk bytes, same as GET and the write guard
        text = raw.decode("utf-8")
        stat = path.stat()
        title = path.stem
        for line in text.splitlines():
            m = TITLE_RE.match(line)
            if m:
                title = m.group(1)
                break
        out.append(
            {
                "doc": path.stem,
                "bytes": stat.st_size,
                "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
                "etag": blob_sha(raw),
                "title": title,
                "sections": sections_of(text),
            }
        )
    return JSONResponse(out)


@app.get("/docs/{slug}/history")
def doc_history(slug: str, request: Request, limit: int = 50):
    check_doc_auth(request, slug)
    path = validate_doc(slug)
    return JSONResponse(history_of("docs/%s.md" % slug, path, limit))


@app.get("/docs/{slug}")
def get_doc(slug: str, request: Request, rev: str = "", section: str = ""):
    check_doc_auth(request, slug)
    path = validate_doc(slug)

    if rev:
        if not REV_RE.fullmatch(rev):
            raise HTTPException(status_code=400, detail="invalid rev")
        show = git("show", "%s:docs/%s.md" % (rev, slug), check=False)
        if show.returncode != 0:
            raise HTTPException(status_code=404, detail="rev or path not found")
        headers = {"ETag": '"%s"' % blob_sha(show.stdout.encode("utf-8")),
                   "X-Memory-Rev": rev}
        if section:
            return section_response(show.stdout, section, headers)
        return PlainTextResponse(show.stdout, headers=headers)

    if not path.exists():
        raise HTTPException(status_code=404, detail="not found")
    raw = path.read_bytes()   # see get_category: hash disk bytes, not decoded text
    body = raw.decode("utf-8")
    headers = {"ETag": '"%s"' % blob_sha(raw)}
    if section:
        return section_response(body, section, headers)
    return PlainTextResponse(body, headers=headers)


# --------------------------------------------------------------------------
# Handoff docs must be bound to a topic. A handoff doc is one whose slug holds
# "handoff" or whose first '# ' heading does; it is bound when some category
# links it with [[doc:<slug>]] (the web sidebar nests it there). An unbound
# handoff is invisible to anyone who browses by topic, so the write is refused
# unless it names a `topic` category, in which case the same request appends
# the link to that category's '## Working documents' section: one commit, no
# dangling link, no unbound window. A bound doc updates without `topic`.
# --------------------------------------------------------------------------

WORKING_DOCS = "Working documents"


def is_handoff_doc(slug: str, text: str) -> bool:
    if "handoff" in slug:
        return True
    for line in text.splitlines():
        if line.startswith("# "):
            return "handoff" in line.lower()
    return False


def doc_is_bound(slug: str) -> bool:
    needle = "[[doc:%s]]" % slug
    for path in DATA_DIR.glob("*.md"):
        try:
            if needle in path.read_text(encoding="utf-8"):
                return True
        except (OSError, UnicodeDecodeError):
            continue
    return False


def handoff_binding(slug: str, text: str, topic: str):
    """None when the doc may be written as is, else (category path, new category
    text) to write together with it. Raises 422 for an unbound handoff doc
    without a usable topic. Pure: writes nothing."""
    if not is_handoff_doc(slug, text) or doc_is_bound(slug):
        return None
    if not topic:
        raise HTTPException(
            status_code=422,
            detail=(
                "handoff doc '%s' is not attached to a topic. Every handoff doc must be "
                "linked from a category. Fix: repeat this write with topic=<category> "
                "(REST: ?topic=<category>); pick the category that owns the work from "
                "protocol-roster, never create a new one for this. The server then adds "
                "'- [[doc:%s]] - <title>' under that category's '## Working documents' "
                "section in the same request." % (slug, slug)
            ),
        )
    cat_path = validate_category(topic)
    refuse_readonly(topic)
    if not cat_path.exists():
        raise HTTPException(
            status_code=422,
            detail=(
                "topic category '%s' does not exist; pass an existing category from "
                "protocol-roster" % topic
            ),
        )
    lines = text.splitlines()
    mask = fence_mask(lines)
    title = slug
    for i, line in enumerate(lines):
        m = TITLE_RE.match(line)
        if m and not mask[i]:
            title = m.group(1)
            break
    bullet = "- [[doc:%s]] - %s" % (slug, title)
    cat_lines = cat_path.read_text(encoding="utf-8").splitlines()
    bounds = find_section_bounds(cat_lines, WORKING_DOCS)
    if bounds is None:
        gap = [""] if cat_lines and cat_lines[-1].strip() else []
        new_lines = cat_lines + gap + ["## " + WORKING_DOCS, bullet]
    else:
        end = bounds[1]
        new_lines = cat_lines[:end] + [bullet] + cat_lines[end:]
    return cat_path, "\n".join(new_lines) + "\n"


@app.put("/docs/{slug}")
async def put_doc(
    slug: str, request: Request, section: str = "", mode: str = "", rename_to: str = "",
    topic: str = "",
):
    rec = check_doc_auth(request, slug, write=True)
    path = validate_doc(slug)
    if rec is not None:
        body = await read_capped_body(request, PASS_MAX_BODY)
    else:
        body = await request.body()   # see put_category: body before precondition

    def write():
        if rec is not None and not passstore.alive(rec["id"]):
            # revoked or expired while the body was uploading
            raise HTTPException(status_code=401, detail="pass expired or revoked mid-request")
        require_precondition(path, request)

        if section:
            new_text, heading_name = section_put_text(
                path, section, body, mode, rename_to,
                "doc '%s' does not exist; PUT it whole (without ?section) first, "
                "then upsert into it" % slug,
            )
            link = handoff_binding(slug, new_text, topic)
            path.write_bytes(new_text.encode("utf-8"))   # not write_text: os.linesep would reintroduce CRLF
            out_body = new_text.encode("utf-8")
            target = "doc %s#%s" % (slug, heading_name)
            if link:
                link[0].write_bytes(link[1].encode("utf-8"))
                target += " (+link in %s)" % topic
            committed = git_commit(commit_subject("PUT", target, request))
            return PlainTextResponse(
                "OK", headers=commit_headers({"ETag": '"%s"' % blob_sha(out_body)}, committed)
            )

        existed = path.exists()
        stored = normalise_body(body)      # see put_category: hash what we wrote
        link = handoff_binding(slug, stored.decode("utf-8"), topic)
        path.write_bytes(stored)
        target = "doc %s" % slug
        if link:
            link[0].write_bytes(link[1].encode("utf-8"))
            target += " (+link in %s)" % topic
        committed = git_commit(commit_subject("PUT" if existed else "CREATE", target, request))

        return PlainTextResponse(
            "OK", headers=commit_headers({"ETag": '"%s"' % blob_sha(stored)}, committed)
        )

    return await locked_write(write)


@app.delete("/docs/{slug}")
async def delete_doc(slug: str, request: Request, section: str = ""):
    check_write_auth(request)
    path = validate_doc(slug)

    def write():
        if not path.exists():
            raise HTTPException(status_code=404, detail="not found")
        require_precondition(path, request)

        if section:
            new_text = section_delete_text(
                path, section,
                "deleting section '%s' would leave doc '%s' empty; delete the "
                "whole doc instead (DELETE /docs/%s with no ?section)"
                % (section, slug, slug),
            )
            path.write_bytes(new_text.encode("utf-8"))   # not write_text: os.linesep would reintroduce CRLF
            committed = git_commit(
                commit_subject("DELETE", "doc %s#%s" % (slug, section), request)
            )
            return PlainTextResponse(
                "OK",
                headers=commit_headers(
                    {"ETag": '"%s"' % blob_sha(new_text.encode("utf-8"))}, committed
                ),
            )

        path.unlink()
        committed = git_commit(commit_subject("DELETE", "doc %s" % slug, request))
        return PlainTextResponse("OK", headers=commit_headers({}, committed))

    return await locked_write(write)


# --------------------------------------------------------------------------
# /skills — reusable procedures, one file per domain, one '## ' section per
# skill. Same primitives as /memory and /docs (blob_sha, require_precondition,
# git_commit), a separate directory so every /memory glob stays blind to it.
# /skills/index and /skills/backlinks MUST precede /skills/{domain}, or the
# word is parsed as a domain.
# --------------------------------------------------------------------------


@app.get("/skills")
def list_skills(request: Request):
    check_auth(request)
    return JSONResponse(sorted(p.stem for p in SKILLS_DIR.glob("*.md")))


@app.get("/skills/index")
def skills_index(request: Request, prefix: str = ""):
    check_auth(request)
    out = []
    paths = sorted(SKILLS_DIR.glob("*.md"))
    if prefix:
        paths = [p for p in paths if p.stem == prefix or p.stem.startswith(prefix)]
    for path in paths:
        raw = path.read_bytes()   # blob sha of disk bytes, same as GET and the write guard
        text = raw.decode("utf-8")
        stat = path.stat()
        out.append(
            {
                "domain": path.stem,
                "bytes": stat.st_size,
                "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
                "etag": blob_sha(raw),
                "sections": [
                    {
                        "id": rec["id"],
                        "title": rec["title"],
                        "status": rec["status"],
                        "refs": rec["refs"],
                        "uses": rec["uses"],
                        "last_used": rec["last_used"],
                    }
                    for rec in skill_sections_of(text)
                ],
            }
        )
    return JSONResponse(out)


@app.get("/skills/backlinks")
def skills_backlinks(request: Request, ref: str = "", section: str = "", all: int = 0):
    """Skills whose refs name `ref` (the category, or one section of it),
    plus how many skills reference a `ref-*` child by name. Computed from the
    files on every call -- there is no second index to drift."""
    check_auth(request)
    ref = (ref or "").strip()
    if not ref:
        raise HTTPException(status_code=400, detail="ref is required")
    section = (section or "").strip()
    matched, children = [], 0
    for rec in skill_records():
        if rec["status"] == "dormant" and not all:
            continue
        hit, child = False, False
        for target in rec["refs"]:
            if target.startswith(ref + "-"):
                child = True
            if section:
                category, _sep, sec = target.partition("§")
                if category.strip() == ref and sec.strip() == section:
                    hit = True
            elif target == ref or target.startswith(ref + " §"):
                hit = True
        if child:
            children += 1
        if hit:
            matched.append(rec)
    matched.sort(key=lambda r: -(r["uses"] or 0))
    return JSONResponse(
        {
            "ref": ref,
            "skills": [
                {
                    "domain": r["domain"],
                    "id": r["id"],
                    "title": r["title"],
                    "status": r["status"],
                    "uses": r["uses"],
                }
                for r in matched[:20]
            ],
            "children": children,
        }
    )


@app.get("/skills/{domain}/history")
def skill_history(domain: str, request: Request, limit: int = 50):
    check_auth(request)
    path = validate_skill(domain)
    return JSONResponse(history_of("skills/%s.md" % domain, path, limit))


@app.get("/skills/{domain}")
def get_skill(domain: str, request: Request, rev: str = "", section: str = ""):
    check_auth(request)
    path = validate_skill(domain)

    if rev:
        if not REV_RE.fullmatch(rev):
            raise HTTPException(status_code=400, detail="invalid rev")
        show = git("show", "%s:skills/%s.md" % (rev, domain), check=False)
        if show.returncode != 0:
            raise HTTPException(status_code=404, detail="rev or path not found")
        headers = {"ETag": '"%s"' % blob_sha(show.stdout.encode("utf-8")),
                   "X-Memory-Rev": rev}
        if section:
            return skill_section_response(show.stdout, section, headers)
        return PlainTextResponse(show.stdout, headers=headers)

    if not path.exists():
        raise HTTPException(status_code=404, detail="not found")
    raw = path.read_bytes()   # see get_category: hash disk bytes, not decoded text
    body = raw.decode("utf-8")
    headers = {"ETag": '"%s"' % blob_sha(raw)}
    if section:
        return skill_section_response(body, section, headers)
    return PlainTextResponse(body, headers=headers)


@app.put("/skills/{domain}")
async def put_skill(domain: str, request: Request, section: str = ""):
    check_write_auth(request)
    path = validate_skill(domain)
    raw_body = await request.body()   # see put_category: body before precondition

    def write():
        require_precondition(path, request)

        if section:
            existed = path.exists()
            new_text, sid = skill_section_put_text(path, section, raw_body)
            path.write_bytes(new_text.encode("utf-8"))   # not write_text: os.linesep would reintroduce CRLF
            out_body = new_text.encode("utf-8")
            committed = git_commit(
                commit_subject("PUT" if existed else "CREATE",
                               "skill %s#%s" % (domain, sid), request)
            )
            return PlainTextResponse(
                "OK", headers=commit_headers({"ETag": '"%s"' % blob_sha(out_body)}, committed)
            )

        existed = path.exists()
        stored = normalise_body(raw_body)
        validate_skill_headings(stored)
        path.write_bytes(stored)
        committed = git_commit(
            commit_subject("PUT" if existed else "CREATE", "skill %s" % domain, request)
        )
        return PlainTextResponse(
            "OK", headers=commit_headers({"ETag": '"%s"' % blob_sha(stored)}, committed)
        )

    return await locked_write(write)


@app.delete("/skills/{domain}")
async def delete_skill(domain: str, request: Request, section: str = ""):
    check_write_auth(request)
    path = validate_skill(domain)

    def write():
        if not path.exists():
            raise HTTPException(status_code=404, detail="not found")
        require_precondition(path, request)

        if section:
            new_text = skill_section_delete_text(
                path, section,
                "deleting skill section '%s' would leave domain '%s' empty; "
                "delete the whole domain instead (DELETE /skills/%s with no "
                "?section)" % (section, domain, domain),
            )
            path.write_bytes(new_text.encode("utf-8"))   # not write_text: os.linesep would reintroduce CRLF
            committed = git_commit(
                commit_subject("DELETE", "skill %s#%s" % (domain, section), request)
            )
            return PlainTextResponse(
                "OK",
                headers=commit_headers(
                    {"ETag": '"%s"' % blob_sha(new_text.encode("utf-8"))}, committed
                ),
            )

        path.unlink()
        committed = git_commit(commit_subject("DELETE", "skill %s" % domain, request))
        return PlainTextResponse("OK", headers=commit_headers({}, committed))

    return await locked_write(write)


# --------------------------------------------------------------------------
# MCP: /mcp for claude.ai connectors and Claude Code, plus the OAuth 2.1
# authorization server claude.ai needs to reach it. See mcpserver.py and
# mcpoauth.py for the why; the routes only translate HTTP.
# --------------------------------------------------------------------------

# Whose store this is ("owner", "second", ...). Named in /mcp's serverInfo and
# instructions, the list/index tool output and the consent page, so a model
# or a person can always tell which vault a connector points at.
VAULT = os.environ.get("MEMORY_INSTANCE_NAME") or "owner"

# Optional /mcp forwarding (README "Forwarding /mcp to another MCP server").
# Empty or unset MEMORY_MCP_UPSTREAM leaves this instance behaving exactly as
# it did before; any other scheme is a configuration mistake, not an upstream.
MCP_UPSTREAM = os.environ.get("MEMORY_MCP_UPSTREAM", "").strip()
if MCP_UPSTREAM and urllib.parse.urlsplit(MCP_UPSTREAM).scheme not in ("http", "https"):
    sys.stderr.write("memory: MEMORY_MCP_UPSTREAM is not an http(s) URL; forwarding off\n")
    MCP_UPSTREAM = ""
MCP_UPSTREAM_KEY_FILE = os.environ.get("MEMORY_MCP_UPSTREAM_KEY_FILE", "")
try:
    MCP_UPSTREAM_TIMEOUT = float(os.environ.get("MEMORY_MCP_UPSTREAM_TIMEOUT") or 140)
except ValueError:
    MCP_UPSTREAM_TIMEOUT = 140.0
MCP_UPSTREAM_TIMEOUT = min(600.0, max(1.0, MCP_UPSTREAM_TIMEOUT))
# A forwarded body is one JSON-RPC call, not an upload.
MCP_UPSTREAM_MAX_BODY = 1024 * 1024
# Replaces the vault name on the two consent pages when this instance fronts
# someone else's vault; empty means today's text.
CONSENT_LABEL = os.environ.get("MEMORY_CONSENT_LABEL", "")

# memory_grab (README "memory_grab"): the fw13 grabber behind llm-gate. A grab
# service answers from one vault's export, so each instance gets its own service
# and key (second: the gate's vault2 class). Unset MEMORY_GRAB_URL leaves this instance without the
# tool. MEMORY_GRAB_KEY_FILE holds llm-gate's vault-only key (default .grab.key
# next to main.py); MEMORY_GRAB_BUDGET_S caps one grab call (default 8 s).
GRAB_URL = os.environ.get("MEMORY_GRAB_URL", "").strip()
GRABBER = None
if GRAB_URL and urllib.parse.urlsplit(GRAB_URL).scheme not in ("http", "https"):
    sys.stderr.write("memory: MEMORY_GRAB_URL is not an http(s) URL; memory_grab off\n")
elif GRAB_URL:
    try:
        _grab_budget = float(os.environ.get("MEMORY_GRAB_BUDGET_S") or 8)
    except ValueError:
        _grab_budget = 8.0
    GRABBER = grabclient.Grabber(
        GRAB_URL,
        os.environ.get("MEMORY_GRAB_KEY_FILE")
        or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".grab.key"),
        _grab_budget)

mcp = mcpserver.Server(app, TOKEN, sections_of, VAULT,
                       os.environ.get("MEMORY_PUBLIC_URL", "").rstrip("/"),
                       sorted(READONLY_CATEGORIES),
                       find_section_bounds=find_section_bounds,
                       fence_mask=fence_mask,
                       section_headers=section_headers,
                       grab=GRABBER)


ds_scoped = dstokens.Scoped(mcp, dstore, do_search, mcpserver.ToolError, mcpserver.TOOLS)


def public_base(request: Request) -> str:
    """Our own origin as clients see it. MEMORY_PUBLIC_URL pins it; otherwise
    the Host header, which through the tunnel is always the public name."""
    pinned = os.environ.get("MEMORY_PUBLIC_URL", "").rstrip("/")
    if pinned:
        return pinned
    host = (request.headers.get("host") or "localhost").strip()
    return ("https://" if webauth.cookie_secure(request) else "http://") + host


def mcp_resource(request: Request) -> str:
    return public_base(request) + "/mcp"


def esc(text: str) -> str:
    """html_escape plus the single quote. Everything on the MCP pages lands in
    single-quoted attributes, and `state` / `client_name` come from whoever
    built the link -- html_escape alone would let a crafted state close the
    attribute and run script on this origin."""
    return html.escape(str(text), quote=True)


def js_string(text: str) -> str:
    """A JS string literal safe inside an inline <script>."""
    return json.dumps(text).replace("<", "\\u003c").replace(">", "\\u003e")


def mcp_unauthorized(request: Request, error: str = ""):
    challenge = 'Bearer resource_metadata="%s/.well-known/oauth-protected-resource/mcp"' \
        % public_base(request)
    if error:
        challenge += ', error="%s"' % error
    return JSONResponse({"error": error or "unauthorized",
                         "error_description": "sign in: this server uses OAuth"},
                        status_code=401, headers={"WWW-Authenticate": challenge})


def actor_suffix(name: str) -> str:
    return ("mcp " + re.sub(r"[^\w.-]", "", name or "", flags=re.ASCII))[:40].strip()


def mcp_actor(request: Request):
    """Authorize an /mcp call. Returns the commit actor name, or None.

    Accepts the master token, a minted mem_ key, or an OAuth access token.
    OAuth tokens are audience-bound to /mcp: check_auth never accepts them, so
    a connector's token cannot be replayed against the REST API. No cookie
    path: /mcp answers non-browser clients only, and a cookie would make it
    reachable by cross-site POSTs.
    """
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return None
    presented = auth[7:].strip()
    if token_matches(presented):
        return "mcp"
    rec = keystore.verify(presented, creds.keyver)
    if rec:
        keystore.touch(rec)
        # /mcp is not on any scoped key's list (key_scope_allows has no such
        # rule); this path does not call check_auth, so refuse here too.
        if (rec.get("scope") or "all") != "all":
            raise HTTPException(
                status_code=403,
                detail="this key's scope does not allow POST /mcp",
            )
        return actor_suffix(rec.get("name"))
    grant = oauth.verify_access(presented, creds.keyver)
    if grant and grant.get("resource") == mcp_resource(request):
        return actor_suffix(grant.get("client_name"))
    return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def mcp_forward_upstream(url: str, key_file: str, actor: str, body: bytes,
                         timeout: float):
    """POST `body` upstream; returns (outcome, status, payload).

    Runs in a worker thread. Only our own fixed headers go out: the caller's
    Authorization, cookies and everything else stop here. No redirects are
    followed, so a 3xx is just an HTTPError with that status.
    """
    try:
        key = Path(key_file).read_text(encoding="utf-8").strip() if key_file else ""
    except (OSError, UnicodeError):
        key = ""
    if not key:
        return "nokey", None, b""
    actor = "".join(c for c in str(actor) if " " <= c <= "~")[:80]
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": "Bearer " + key,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "claude-memory-mcp-forward/1",
        "X-Forwarded-Actor": actor,
    })
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as resp:
            return "status", resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        return "status", exc.code, b""
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), (socket.timeout, TimeoutError)):
            return "timeout", None, b""
        return "error", None, b""
    except (socket.timeout, TimeoutError):
        return "timeout", None, b""
    except Exception:
        return "error", None, b""


async def mcp_forward_post(request: Request):
    presented = request.headers.get("authorization", "")[7:].strip()
    if presented.startswith(dstokens.PREFIX):
        # This instance forwards; scoped tokens are a different server's job.
        return JSONResponse({"error": "scoped tokens are not accepted on this instance"},
                            status_code=403)
    actor = mcp_actor(request)
    if actor is None:
        auth = request.headers.get("authorization", "")
        return mcp_unauthorized(request, "invalid_token" if auth else "")
    body = await read_capped_body(request, MCP_UPSTREAM_MAX_BODY)

    mid, method = None, "-"
    try:
        msg = json.loads(body)
    except Exception:
        msg = None
    if isinstance(msg, dict):
        if "id" in msg:
            mid = msg.get("id")
        if isinstance(msg.get("method"), str):
            method = "".join(c for c in msg["method"] if " " <= c <= "~")[:120] or "-"

    started = time.monotonic()
    outcome, status, payload = await run_in_threadpool(
        mcp_forward_upstream, MCP_UPSTREAM, MCP_UPSTREAM_KEY_FILE, actor,
        body, MCP_UPSTREAM_TIMEOUT)
    elapsed = int((time.monotonic() - started) * 1000)

    if outcome == "status" and status == 200:
        reply = Response(content=payload, status_code=200,
                         media_type="application/json")
        word = status
    elif outcome == "status" and status in (202, 204):
        reply = Response(status_code=status)
        word = status
    else:
        if outcome == "nokey":
            code, message, word = 503, "upstream key is not configured", "no-key"
        elif outcome == "timeout":
            code, message, word = 504, "upstream timed out", "timeout"
        elif outcome == "error":
            code, message, word = 502, "upstream unavailable", "error"
        elif status in (401, 403):
            # Never 401: the client would start a fresh OAuth sign-in.
            code, message, word = 502, "upstream refused the proxy key", status
        else:
            code, message, word = 502, "upstream answered HTTP %d" % status, status
        reply = JSONResponse({"jsonrpc": "2.0", "id": mid,
                              "error": {"code": -32000, "message": message}},
                             status_code=code)

    safe_actor = "".join(c for c in str(actor) if " " <= c <= "~")[:80]
    sys.stderr.write("memory: mcp forward actor=%s method=%s status=%s ms=%d\n"
                     % (safe_actor, method, word, elapsed))
    return reply


@app.post("/mcp")
async def mcp_post(request: Request):
    # DNS-rebinding guard from the transport spec: a browser page on another
    # origin must not be able to drive this endpoint. Server-side clients send
    # no Origin at all.
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") != public_base(request):
        return JSONResponse({"error": "origin not allowed"}, status_code=403)
    if MCP_UPSTREAM:
        return await mcp_forward_post(request)
    presented = request.headers.get("authorization", "")[7:].strip()
    scoped = None
    if presented.startswith(dstokens.PREFIX):
        # a scoped DS token: its own handler, never the full tool set
        scoped = dstore.verify(presented)
        actor = "ds " + scoped["job"] if scoped else None
    else:
        actor = mcp_actor(request)
    if actor is None:
        auth = request.headers.get("authorization", "")
        return mcp_unauthorized(request, "invalid_token" if auth else "")
    try:
        msg = json.loads(await request.body())
    except Exception:
        return JSONResponse(mcpserver.rpc_error(None, -32700, "parse error"), status_code=400)

    if scoped is not None:
        handler = ds_scoped
        if isinstance(msg, list):
            return JSONResponse(mcpserver.rpc_error(None, -32600, "batches not supported"),
                                status_code=400)
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
            return JSONResponse(mcpserver.rpc_error(None, -32600, "invalid request"))
        reply = await handler.handle(msg, scoped) if "id" in msg else None
        if reply is None:
            return Response(status_code=202)
        return JSONResponse(reply)

    if isinstance(msg, list):
        if not msg:
            return JSONResponse(mcpserver.rpc_error(None, -32600, "empty batch"),
                                status_code=400)
        out = [r for r in [await mcp.handle(m, actor) for m in msg] if r is not None]
        return JSONResponse(out) if out else Response(status_code=202)
    reply = await mcp.handle(msg, actor)
    if reply is None:
        return Response(status_code=202)
    return JSONResponse(reply)


@app.get("/mcp")
@app.delete("/mcp")
def mcp_other(request: Request):
    # 405 on GET is how Streamable HTTP says "no server-initiated SSE stream";
    # DELETE is session teardown, and this server keeps no sessions.
    return Response(status_code=405, headers={"Allow": "POST"})


@app.get("/.well-known/oauth-protected-resource")
@app.get("/.well-known/oauth-protected-resource/mcp")
def protected_resource_metadata(request: Request):
    base = public_base(request)
    return JSONResponse({
        "resource": base + "/mcp",
        "authorization_servers": [base],
        "bearer_methods_supported": ["header"],
        "scopes_supported": [mcpoauth.SCOPE],
        "resource_name": "Claude Memory",
    })


@app.get("/.well-known/oauth-authorization-server")
@app.get("/.well-known/oauth-authorization-server/mcp")
@app.get("/.well-known/openid-configuration")
def authorization_server_metadata(request: Request):
    base = public_base(request)
    return JSONResponse({
        "issuer": base,
        "authorization_endpoint": base + "/oauth/authorize",
        "token_endpoint": base + "/oauth/token",
        "registration_endpoint": base + "/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": [mcpoauth.SCOPE],
        "authorization_response_iss_parameter_supported": True,
    })


def oauth_json_error(exc):
    return JSONResponse(exc.body(), status_code=exc.status,
                        headers={"Cache-Control": "no-store"})


@app.post("/oauth/register")
async def oauth_register(request: Request):
    key = webauth.client_key(request)
    if not register_throttle.allow(key):
        return JSONResponse({"error": "slow_down"}, status_code=429)
    register_throttle.record(key)   # every registration counts, not just failures
    try:
        meta = json.loads(await request.body())
    except Exception:
        return oauth_json_error(mcpoauth.OAuthError("invalid_client_metadata",
                                                    "body must be JSON"))
    try:
        rec = oauth.register(meta)
    except mcpoauth.OAuthError as exc:
        return oauth_json_error(exc)
    sys.stderr.write("memory: registered oauth client %s (%s)\n"
                     % (rec["client_id"], rec["client_name"]))
    return JSONResponse(rec, status_code=201, headers={"Cache-Control": "no-store"})


AUTHZ_FIELDS = ("response_type", "client_id", "redirect_uri", "code_challenge",
                "code_challenge_method", "state", "scope", "resource")


def authz_page(title: str, body: str, status: int = 200):
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>%s</title><body style='font:15px system-ui;margin:3rem auto;"
        "max-width:32rem;padding:0 1rem;line-height:1.5'>%s" % (esc(title), body),
        status_code=status,
        # The consent button must never be clickable inside someone else's frame.
        headers={"X-Frame-Options": "DENY",
                 "Content-Security-Policy": "frame-ancestors 'none'",
                 "Cache-Control": "no-store",
                 # same-origin, NOT no-referrer: under no-referrer the browser
                 # sends "Origin: null" on the consent form's POST, and the
                 # Origin check there refuses every Allow (found live
                 # 2026-09-25). same-origin still keeps state/code_challenge
                 # out of any cross-site Referer.
                 "Referrer-Policy": "same-origin"},
    )


def authz_validate(request: Request, p: dict):
    """Check an authorization request. Returns (client, error_response).

    Errors before the redirect URI is trusted are shown here, never redirected
    (RFC 6749 s4.1.2.1): redirecting on an unverified URI is an open redirect.
    """
    client = oauth.client(p.get("client_id", ""))
    if not client:
        return None, authz_page("Unknown client", "<h1>Unknown client</h1><p>This "
                                "connector is not registered here. Remove it and add it "
                                "again.</p>", 400)
    if not mcpoauth.redirect_matches(client["redirect_uris"], p.get("redirect_uri", "")):
        return None, authz_page("Bad redirect", "<h1>Redirect URI mismatch</h1>", 400)

    def back(error: str, desc: str):
        # iss on errors too: the metadata advertises RFC 9207 support.
        q = {"error": error, "error_description": desc, "iss": public_base(request)}
        if p.get("state"):
            q["state"] = p["state"]
        sep = "&" if "?" in p["redirect_uri"] else "?"
        return RedirectResponse(p["redirect_uri"] + sep + urllib.parse.urlencode(q),
                                status_code=303)

    if p.get("response_type") != "code":
        return None, back("unsupported_response_type", "only code is supported")
    if p.get("code_challenge_method") != "S256" or len(p.get("code_challenge", "")) < 43:
        return None, back("invalid_request", "PKCE with S256 is required")
    resource = (p.get("resource") or mcp_resource(request)).rstrip("/")
    if resource != mcp_resource(request):
        return None, back("invalid_target", "unknown resource")
    return client, None


@app.get("/oauth/authorize")
def oauth_authorize(request: Request):
    p = {k: request.query_params.get(k, "") for k in AUTHZ_FIELDS}
    client, err = authz_validate(request, p)
    if err:
        return err

    here = "/oauth/authorize?" + urllib.parse.urlencode({**p, "hop": "1"})
    # The session cookie is SameSite=Strict, and this request is the tail of a
    # cross-site navigation from claude.ai, so it arrives without it. Hop once
    # through a navigation this page starts itself: that one is same-site and
    # carries the cookie. Same trick as oauth_callback.
    if request.query_params.get("hop") != "1":
        return authz_page("Continue", "<script>location.replace(%s)</script>"
                          "<p><a href='%s'>Continue</a></p>"
                          % (js_string(here), esc(here)))

    info = session.read(request.cookies.get(webauth.COOKIE_NAME), creds.keyver)
    if info and not info.fresh(RECENT_AUTH_SECONDS):
        info = None   # consent takes a recent sign-in; see require_recent_auth
    name = esc(client["name"])
    dest = esc(urllib.parse.urlsplit(p["redirect_uri"]).netloc)
    if not info:
        buttons = "".join(
            "<p><a href='/auth/%s?next=%s'>Sign in with %s</a></p>"
            % (n, esc(urllib.parse.quote(here, safe="")),
               esc(webauth.PROVIDERS[n]["label"]))
            for n in creds.enabled_providers)
        return authz_page("Sign in", (
            "<h1 style='font-size:1.2rem'>Sign in to connect <b>%s</b> to the "
            "<b>%s</b> vault</h1>%s"
            "<p style='color:#666'>Or sign in on the <a href='/' target=_blank>main "
            "page</a> with the token, then reload this tab.</p>")
            % (name, esc(CONSENT_LABEL or VAULT),
               buttons or "<p>No sign-in provider is configured.</p>"))

    hidden = "".join("<input type=hidden name='%s' value='%s'>" % (k, esc(v))
                     for k, v in p.items())
    who = esc(info.email or "token session")
    return authz_page("Allow access?", (
        "<h1 style='font-size:1.2rem'>Allow <b>%s</b> to use the <b>%s</b> vault?</h1>"
        "<p>It will be able to <b>read and write every category and doc</b>, exactly as "
        "an API key can. After you allow it, you are sent to <b>%s</b>.</p>"
        "<p style='color:#666'>Signed in as %s. Revoke it any time under API keys.</p>"
        "<form method=post action='/oauth/authorize'>%s"
        "<button name=decision value=allow style='font-size:1rem;padding:.5rem 1.2rem'>"
        "Allow</button> <button name=decision value=deny style='font-size:1rem;"
        "padding:.5rem 1.2rem'>Deny</button></form>")
        % (name, esc(CONSENT_LABEL or VAULT), dest, who, hidden))


@app.post("/oauth/authorize")
async def oauth_authorize_post(request: Request):
    # A cross-site form cannot carry the Strict cookie, and a same-origin one
    # carries a matching Origin. Both are checked; either alone would do.
    origin = (request.headers.get("origin") or "").rstrip("/")
    if origin != public_base(request):
        return authz_page("Refused", "<h1>Refused</h1><p>Bad origin.</p>", 403)
    info = session.read(request.cookies.get(webauth.COOKIE_NAME), creds.keyver)
    if not info or not info.fresh(RECENT_AUTH_SECONDS):
        return authz_page("Signed out", "<h1>Your session expired</h1><p>Go back to "
                          "Claude and connect again.</p>", 401)
    form = urllib.parse.parse_qs((await request.body()).decode("utf-8", "replace"))
    p = {k: (form.get(k) or [""])[0] for k in AUTHZ_FIELDS}
    client, err = authz_validate(request, p)
    if err:
        return err
    q = {}
    if (form.get("decision") or [""])[0] == "allow":
        q["code"] = oauth.issue_code(p["client_id"], p["redirect_uri"], p["code_challenge"],
                                     mcp_resource(request), info.email or info.subject,
                                     creds.keyver)
        sys.stderr.write("memory: oauth consent for %s by %s\n"
                         % (client["name"], info.email or info.subject))
    else:
        q["error"] = "access_denied"
    if p.get("state"):
        q["state"] = p["state"]
    q["iss"] = public_base(request)
    sep = "&" if "?" in p["redirect_uri"] else "?"
    return RedirectResponse(p["redirect_uri"] + sep + urllib.parse.urlencode(q),
                            status_code=303)


@app.post("/oauth/token")
async def oauth_token(request: Request):
    key = webauth.client_key(request)
    if not token_throttle.allow(key):
        return JSONResponse({"error": "slow_down"}, status_code=429)
    form = urllib.parse.parse_qs((await request.body()).decode("utf-8", "replace"))
    f = {k: v[0] for k, v in form.items() if v}
    resource = (f.get("resource") or "").rstrip("/")
    if resource and resource != mcp_resource(request):
        return oauth_json_error(mcpoauth.OAuthError("invalid_target", "unknown resource"))
    try:
        grant_type = f.get("grant_type")
        if grant_type == "authorization_code":
            out = oauth.redeem_code(f.get("code", ""), f.get("client_id", ""),
                                    f.get("redirect_uri", ""), f.get("code_verifier", ""),
                                    resource)
        elif grant_type == "refresh_token":
            out = oauth.refresh(f.get("refresh_token", ""), f.get("client_id", ""), resource,
                                creds.keyver)
        else:
            raise mcpoauth.OAuthError("unsupported_grant_type")
    except mcpoauth.OAuthError as exc:
        token_throttle.record(key)
        return oauth_json_error(exc)
    return JSONResponse(out, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@app.delete("/auth/grants/{grant_id}")
def delete_grant(request: Request, grant_id: str):
    require_browser(request)
    if not oauth.revoke(grant_id):
        raise HTTPException(status_code=404, detail="no such connection")
    sys.stderr.write("memory: revoked oauth grant %s\n" % grant_id)
    return JSONResponse({"deleted": grant_id})


# --------------------------------------------------------------------------
# the web UI. MUST be last: Starlette matches routes in declaration order, so
# a mount at "/" only ever sees paths no route above claimed.
# --------------------------------------------------------------------------

# The SPA renders stored markdown into innerHTML, so a renderer bug is stored
# XSS; this CSP is the second wall. app.js/md.js/diff.js are external files
# and there is no inline <script> or on* attribute anywhere, so script-src
# 'self' costs nothing. style-src keeps 'unsafe-inline' for the style="..."
# attributes app.js builds (CSS cannot run script). img-src data: is the
# favicon. frame-ancestors matches authz_page.
WEB_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
           "img-src 'self' data:; object-src 'none'; base-uri 'none'; "
           "form-action 'self'; frame-ancestors 'none'")


class WebFiles(StaticFiles):
    """index.html names its scripts and styles as /x.js?v=N (bump N when a file
    changes), so a ?v= asset never changes under that URL and may be cached for
    good. Everything else, the shell included, is revalidated on each load: the
    ETag / Last-Modified StaticFiles sends turn that into a 304."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Content-Security-Policy"] = WEB_CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        if response.status_code in (200, 304):
            query = urllib.parse.parse_qs(scope.get("query_string", b"").decode("latin-1"))
            if "v" in query and path.endswith((".js", ".css")):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            else:
                response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/", WebFiles(directory=str(WEB_DIR), html=True), name="web")
