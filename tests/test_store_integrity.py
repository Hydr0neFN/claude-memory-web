#!/usr/bin/env python3
"""Store integrity: atomic writes, etag rules, passes, scoped 404s, skill ids,
rename collisions, lone CJK queries, diff, lint, multi-edit and get_many.

    python tests/test_store_integrity.py

In-process against a throwaway git data dir; no network, no running service.
"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.error
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="memint-"))
DATA = TMP / "data"
DATA.mkdir()
TOKEN = "t-integrity"
os.environ.update({
    "CLAUDE_MEMORY_TOKEN": TOKEN,
    "MEMORY_DATA_DIR": str(DATA),
    "MEMORY_ENV_FILE": str(TMP / "none.env"),
    "MEMORY_AUTH_FILE": str(TMP / "auth.json"),
    "MEMORY_KEYS_FILE": str(TMP / "apikeys.json"),
    "MEMORY_OAUTH_FILE": str(TMP / "mcpoauth.json"),
    "MEMORY_FLAG_DIR": str(TMP),
    "MEMORY_PUBLIC_URL": "https://memory.example.com",
})


def sh(*args):
    return subprocess.run(("git",) + args, cwd=str(DATA), check=True,
                          capture_output=True, text=True).stdout


sh("init", "-q")
sh("config", "user.email", "t@example.com")
sh("config", "user.name", "t")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import grabclient  # noqa: E402
import main  # noqa: E402
import mcpserver  # noqa: E402
import searchrank  # noqa: E402

PASS = FAIL = 0


def check(name, got, want=True):
    global PASS, FAIL
    if got == want:
        print("PASS: %s" % name)
        PASS += 1
    else:
        print("FAIL: %s (expected %r, got %r)" % (name, want, got))
        FAIL += 1


def req(method, path, body="", headers=None, query=None, token=TOKEN):
    h = {"authorization": "Bearer " + token, "user-agent": "t", **(headers or {})}
    st, hd, out = asyncio.run(mcpserver.asgi_call(main.app, method, path, query or {}, h,
                                                  body.encode()))
    return st, hd, out.decode()


def put(path, body, **query):
    st, hd, _ = req("GET", path)
    cond = {"if-match": hd["etag"]} if st == 200 else {"if-none-match": "*"}
    return req("PUT", path, body, cond, query)


def tool(tool_name, **args):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": tool_name, "arguments": args}}
    r = asyncio.run(main.mcp.handle(msg, "t"))["result"]
    return r["isError"], r["content"][0]["text"]


ROSTER = "# Roster\n\n## Current Categories\n- `protocol` — rules\n- `alpha` — a\n- `beta` — b\n- `gone` — x\n"
put("/memory/protocol-roster", ROSTER)
put("/memory/protocol", "# P\n\n## Rules\nExample: `[[not-a-link]]`\n")
ALPHA = "# Alpha\n\n## One\nfirst line\n\n## Two\nsecond line\n"
check("create", put("/memory/alpha", ALPHA)[0], 200)

# -- atomic writes -----------------------------------------------------------
big = "# Beta\n\n## Body\n" + "x" * 2_000_000 + "\nEND\n"
put("/memory/beta", big)
seen, stop = set(), threading.Event()


def reader():
    while not stop.is_set():
        seen.add((DATA / "beta.md").read_bytes()[-4:])


t = threading.Thread(target=reader, daemon=True)
t.start()
for n in range(12):
    main.write_file(DATA / "beta.md", (big + "v%d END\n" % n).encode())
stop.set()
t.join()
check("a reader never sees a partial file", seen, {b"END\n"})
put("/memory/beta", "# Beta\n\n## Body\nsmall\n")
os.chmod(DATA / "alpha.md", 0o640)
put("/memory/alpha", ALPHA)
check("a write keeps the file mode", (DATA / "alpha.md").stat().st_mode & 0o777, 0o640)
check("no temp file is left behind", list(DATA.rglob("*.tmp")), [])

real_open = Path.open


def vanish(self, *a, **k):
    if self.name == "beta.md":
        raise FileNotFoundError(self)
    return real_open(self, *a, **k)


Path.open = vanish
try:
    check("index survives a file deleted under it", req("GET", "/memory/index")[0], 200)
    check("search survives a file deleted under it",
          req("GET", "/memory/search", query={"q": "line"})[0], 200)
finally:
    Path.open = real_open

# -- etag wildcard -----------------------------------------------------------
check("If-Match: * still forces", req("PUT", "/memory/alpha", ALPHA, {"if-match": "*"})[0], 200)
check("a quoted wildcard does not", req("PUT", "/memory/alpha", "x", {"if-match": '"*"'})[0], 409)
err, text = tool("memory_write", name="alpha", content="# clobbered\n", etag="*")
check("memory_write etag=* cannot clobber", (err, "409" in text), (True, True))

# -- passes stay out of /memory ----------------------------------------------
secret, _ = main.passstore.issue(["notes-*"], "readwrite", "t")
hand = "# Handoff evil\n\ntext\n"
st, _, out = req("PUT", "/docs/notes-handoff", hand, {"if-none-match": "*"},
                 {"topic": "alpha"}, token=secret)
check("a pass cannot use topic", st, 403)
check("the category is untouched", "Handoff evil" in (DATA / "alpha.md").read_text(), False)
check("a pass still writes a doc",
      req("PUT", "/docs/notes-x", "# n\n", {"if-none-match": "*"}, token=secret)[0], 200)

# -- scoped tokens: no hidden names in a 404 ----------------------------------
put("/memory/zz-secret-plan", "# S\n\n## A\nhidden\n")
dst, _ = main.dstore.issue(["zz-*"], ["zz-secret-plan"], "job", "t")


def scoped(tool_name, **args):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": tool_name, "arguments": args}}
    r = asyncio.run(main.ds_scoped.handle(msg, main.dstore.verify(dst)))["result"]
    return r["isError"], r["content"][0]["text"]


err, text = scoped("memory_get", name="zz-secret")
check("scoped 404 names no hidden category", (err, "zz-secret-plan" in text), (True, False))
err, text = tool("memory_get", name="zz-secret")
check("a full caller still gets the suggestion", "zz-secret-plan" in text)
scoped("memory_search", query="x", scope="docs")
audit = main.dstore.list()[0]["audit"]["denied"]
check("the audit keeps what was probed", "scope=docs" in audit)
for name in ("memory_lint", "memory_get_many"):
    check("%s is refused to a scoped token" % name, scoped(name, items=[{"name": "protocol"}])[0])

# -- skills are addressed by whole ids ----------------------------------------
SK = "## msk-aaaaaaaaaaaa First\ntext\n\n## msk-bbbbbbbbbbbb Second\ntext\n"
put("/skills/ops", SK)
etag = req("GET", "/skills/ops")[1]["etag"]
check("DELETE by id prefix finds nothing",
      req("DELETE", "/skills/ops", "", {"if-match": etag}, {"section": "msk-"})[0], 404)
check("GET by id prefix finds nothing",
      req("GET", "/skills/ops", query={"section": "msk-aaaa"})[0], 404)
check("GET by whole id", req("GET", "/skills/ops", query={"section": "msk-bbbbbbbbbbbb"})[2],
      "## msk-bbbbbbbbbbbb Second\ntext")

# -- renaming onto an existing heading ----------------------------------------
st, _, out = put("/memory/alpha", "## Two\nx\n", section="One", rename_to="Two")
check("rename onto an existing section is refused", (st, "already exists" in out), (400, True))
check("plain rename works", put("/memory/alpha", "## Uno\nfirst line\n",
                                section="One", rename_to="Uno")[0], 200)
put("/memory/alpha", ALPHA)
st, _, _ = put("/memory/alpha", "## Two\nx\n", section="Nope", mode="upsert", rename_to="Two")
check("nor by an upsert", st, 400)

# -- lone CJK character -------------------------------------------------------
lines = ["## 寵物", "家裡養貓", "", "## Other", "nothing here"]
units = searchrank.make_units("memory", "pets", lines, main.section_spans(lines))
hits = searchrank.Index(units).search("貓", 5)
check("one CJK character finds the word that holds it",
      [(h.unit.section, h.matched, h.line) for h in hits], [("寵物", ["貓"], 1)])
check("a two-character query is unchanged",
      [h.unit.section for h in searchrank.Index(units).search("養貓", 5)], ["寵物"])

# -- a failed commit is reported ----------------------------------------------
lock = DATA / ".git" / "index.lock"
lock.touch()
err, text = tool("memory_edit", name="alpha", old="first line", new="1st line")
check("a failed commit is a visible warning", (err, "WARNING: saved, but" in text), (False, True))
lock.unlink()
err, text = tool("memory_lint", checks=["uncommitted"])
check("lint shows the uncommitted file", "[uncommitted] git:alpha.md" in text)
put("/memory/alpha", ALPHA)
check("the next write clears it", "0 findings" in tool("memory_lint", checks=["uncommitted"])[1])

# -- several edits, one commit --------------------------------------------------
before = sh("rev-list", "--count", "HEAD")
err, text = tool("memory_edit", name="alpha", edits=[
    {"old": "first", "new": "FIRST"}, {"op": "append", "section": "Two", "new": "third line"}])
check("two edits apply", (err, "One, Two" in text), (False, True))
check("as one commit", int(sh("rev-list", "--count", "HEAD")) - int(before), 1)
now = (DATA / "alpha.md").read_text()
check("both are in the file", "FIRST line" in now and "third line" in now)
err, text = tool("memory_edit", name="alpha", edits=[
    {"old": "FIRST", "new": "x"}, {"old": "absent", "new": "y"}])
check("one bad edit writes nothing",
      (err, "edit 2 of 2" in text, (DATA / "alpha.md").read_text() == now), (True, True, True))
check("edits together with old is refused",
      tool("memory_edit", name="alpha", old="a", new="b", edits=[{"old": "a", "new": "b"}])[0])

# -- CRLF from an outside git push ----------------------------------------------
(DATA / "beta.md").write_bytes(b"# B\r\n\r\n## A\r\n" + b"pad\r\n" * 20 + b"needle\r\n\r\n## B\r\nother\r\n")
err, text = tool("memory_edit", name="beta", section="B", old="needle", new="x")
check("a section edit does not reach into the section above (CRLF)", err)

# -- diff -------------------------------------------------------------------------
first = json.loads(req("GET", "/memory/alpha/history")[2])[-1]["sha"]
err, text = tool("memory_history", name="alpha", diff=first[:10])
check("diff since a revision", (err, "+FIRST line" in text, "-first line" in text),
      (False, True, True))
check("diff refuses an option as a rev",
      req("GET", "/memory/alpha/diff", query={"rev": "--output=/tmp/x"})[0], 400)
check("diff of an unknown rev", req("GET", "/memory/alpha/diff", query={"rev": "abcdef12"})[0], 404)

err, text = tool("memory_history", name="alhpa", diff=first[:10])
check("diff of a mistyped name is not 'no difference'", (err, "not found: alhpa" in text), (True, True))

# -- links, verified dates, similar text ---------------------------------------------
FACT = "The garage heater draws 1800 watt from circuit seven and trips breaker nine under load"
put("/memory/zz-heat", "# H\n\n## Heater\n<!-- verified: 2026-01-02 -->\n%s [[alpha]] [[doc:notes-x]]\n" % FACT)
err, text = tool("memory_get", name="alpha", links=True, outline=True)
check("links names the categories that link here", (err, "linked from: zz-heat" in text), (False, True))
check("links lists outgoing refs", "links to: alpha\ndocs: notes-x" in
      tool("memory_get", name="zz-heat", links=True)[1])
check("ranked hits carry the verified date", "verified 2026-01-02" in
      tool("memory_search", query="garage heater")[1])
err, text = tool("memory_edit", name="alpha", op="append", section="Two", new="- " + FACT)
check("a duplicated fact is pointed out", (err, "similar line exists in: zz-heat § Heater" in text), (False, True))
err, text = tool("memory_edit", name="alpha", op="append", section="Two",
                 new="- completely unrelated words describing purple bicycle maintenance schedules overseas")
check("an unrelated addition is not", (err, "similar line" in text), (False, False))
check("a scoped token is not offered links", "links" in [
    t for t in main.ds_scoped.tools if t["name"] == "memory_get"][0]["inputSchema"]["properties"], False)
check("nor served them", "linked from" in scoped("memory_get", name="zz-heat", links=True)[1], False)

err, text = tool("memory_edit", name="alpha", edits=[
    {"op": "append", "section": "One", "new": "- short one"},
    {"op": "append", "section": "Two", "new": "- the blue kayak needs fresh varnish, two new paddles, rope and a dry storage bag"}])
check("the line just written is not its own duplicate", (err, "similar line" in text), (False, False))
put("/memory/zz-long", "# L\n\n## Long\n- %s\n- %s\n\n## Other\n- x\n" % (
    FACT, " ".join("filler%d" % n for n in range(40))))
def write_long(body):
    etag = req("GET", "/memory/zz-long")[1]["etag"].strip('"')
    return tool("memory_write", name="zz-long", section="Long", etag=etag, content="## Long\n" + body)
fill = " ".join("filler%d" % n for n in range(40))
err, text = write_long("- %s\n- %s\n- new\n" % (FACT, fill))
check("a section write does not report untouched lines", (err, "similar line" in text), (False, False))
CJK = "車庫的電暖器從第七迴路取電，滿載時會讓第九號斷路器跳脫"
put("/memory/zz-cjk", "# C\n\n## 電\n- %s\n" % CJK)
err, text = write_long("- %s\n- %s\n- new\n- %s\n" % (FACT, fill, CJK))
check("a new CJK duplicate next to longer lines is found",
      (err, "similar line exists in: zz-cjk § 電" in text), (False, True))
digit = DATA / "3d-print.md"
digit.write_text("# P\n\n## A\n[[alpha]] `[[zz-heat]]`\n\n```\n[[zz-cjk]]\n```\n")
put("/memory/zz-cjk", "# C\n\n## 電\n[[3d-print]] [[1]]\n")
links = json.loads(req("GET", "/memory/3d-print/links")[2])
check("links: digit names count, code examples do not",
      (links["links_to"], links["linked_from"]), (["alpha"], ["zz-cjk"]))
digit.unlink()
put("/memory/zz-cjk", "# C\n")
check("an empty section does not take the next one's date", main.sections_of(
    "## E\n## N\n<!-- verified: 2026-01-01 -->\n## Q\n`<!-- verified: 2026-01-01 -->`\n"),
    [{"name": "E", "verified": None}, {"name": "N", "verified": "2026-01-01"}, {"name": "Q", "verified": None}])
import vaultlint
check("lint flags markers nothing reads", [f["line"] for f in vaultlint.run(
    {"a": "## A\n<!-- Verified: 2026-01-01 -->\n\n## B\nx\ny\n<!-- verified: 2026-01-01 -->\n"}, {}, {})], [2, 7])

# -- get_many ---------------------------------------------------------------------
err, text = tool("memory_get_many", items=[
    {"name": "alpha", "section": "Two"}, {"name": "nope"}, {"name": "ops", "namespace": "skills"}])
check("get_many answers every item", (err, text.count("=== ")), (False, 3))
check("get_many keeps per-item errors", "ERROR: not found: nope" in text)
check("get_many carries etags", text.count("etag: "), 2)
put("/docs/large-a", "# a\n\n## A\n" + "a" * 30000 + "\n")
put("/docs/large-b", "# b\n\n## B\n" + "b" * 30000 + "\n")
err, text = tool("memory_get_many", items=[
    {"name": n, "namespace": "docs"} for n in ("large-a", "large-b")])
check("get_many stops at its budget", ("docs:large-b]" in text, len(text) < 41000), (True, True))

# -- lint ---------------------------------------------------------------------------
put("/memory/beta", "# B\n\n## A\n<!-- verified: 2999-01-01 -->\n[[missing]] [[doc:nodoc]]\n\n## A\ndup\n")
(DATA / "stray.md").write_text("# not rostered\n")
(DATA / "docs" / "old-handoff.md").write_text("# Handoff\n")
report = json.loads(req("GET", "/memory/lint")[2])
check("lint counts", report["counts"], {
    "uncommitted": 2, "unrostered": 1, "dead-roster": 1, "broken-ref": 1, "broken-doc-ref": 1,
    "unbound-handoff": 1, "duplicate-heading": 1, "bad-verified": 1})
check("a [[name]] in inline code is no link",
      [f for f in report["findings"] if "not-a-link" in f["detail"]], [])
check("lint narrows by prefix and check", [f["name"] for f in json.loads(
    req("GET", "/memory/lint", query={"prefix": "be", "checks": "broken-ref"})[2])["findings"]],
    ["beta"])
check("lint refuses an unknown check", req("GET", "/memory/lint", query={"checks": "zz"})[0], 400)
check("'lint' is a reserved name", req("PUT", "/memory/lint", "x", {"if-none-match": "*"})[0], 400)
check("lint is closed to skills-writer keys",
      main.key_scope_allows("skills-writer", "GET", "/memory/lint"), False)

# -- unauthenticated bodies are capped --------------------------------------------------
for path in ("/oauth/register", "/oauth/token"):
    check("%s refuses a huge body" % path, req("POST", path, "x" * 70000)[0], 413)

# -- grab client ---------------------------------------------------------------------------
wrapped = urllib.error.URLError(TimeoutError("t"))
check("a wrapped timeout counts as a timeout", grabclient.Grabber._failure(wrapped),
      ("down", "fw13 did not answer in time"))

print("\n%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
