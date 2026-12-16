#!/usr/bin/env python3
"""mode=rank across scopes: one Unit set per kind, shared by every scope that
includes it, and the results identical to indexing each scope on its own.

    python tests/test_rank_scopes.py

Imports the real app against a throwaway data dir (like test_skills.py); no
network. The reference is built here from searchrank directly, the way the
per-scope cache did before the Units were shared.
"""
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="memrk-"))
DATA = TMP / "data"
(DATA / "docs").mkdir(parents=True)
(DATA / "skills").mkdir()
# a fixed corpus: the repo's own markdown, split over the three kinds
srcs = sorted(ROOT.glob("*.md")) + sorted((ROOT / "docs").glob("*.md"))
for i, src in enumerate(srcs):
    text = src.read_text(encoding="utf-8")
    if "## " not in text:
        text = "## Body\n" + text
    dest = (DATA, DATA / "docs", DATA / "skills")[i % 3]
    (dest / (src.stem.lower().replace(".", "-") + ".md")).write_text(text, encoding="utf-8")

os.environ.update({
    "CLAUDE_MEMORY_TOKEN": "t-rank",
    "MEMORY_DATA_DIR": str(DATA),
    "MEMORY_ENV_FILE": str(TMP / "none.env"),
    "MEMORY_AUTH_FILE": str(TMP / "auth.json"),
    "MEMORY_KEYS_FILE": str(TMP / "apikeys.json"),
    "MEMORY_OAUTH_FILE": str(TMP / "mcpoauth.json"),
    "MEMORY_FLAG_DIR": str(TMP),
    "MEMORY_INSTANCE_NAME": "owner",
    "MEMORY_PUBLIC_URL": "https://memory.example.com",
})
sys.path.insert(0, str(ROOT))
import main  # noqa: E402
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


QUERIES = ["passkey", "oauth token grant", "deploy restart systemd", "search rank bm25",
           "instance environment variables", "cookie session", "mcp tool", "etag conflict",
           "備份", "記憶 搜尋", "zzznomatchzzz", "api"]
KINDS = {"memory": ("memory", DATA), "docs": ("doc", DATA / "docs"),
         "skills": ("skill", DATA / "skills")}


def reference(scope, q):
    """A fresh Index per scope, each reading its own copy of the text."""
    units = []
    for sc in (("memory", "docs", "skills") if scope == "all" else (scope,)):
        kind, d = KINDS[sc]
        for p in sorted(d.glob("*.md")):
            lines = p.read_text(encoding="utf-8").splitlines()
            units += searchrank.make_units(kind, p.stem, lines, main.section_spans(lines))
    return [(h.unit.kind, h.unit.name, h.unit.section, round(h.score, 12), h.matched, h.line)
            for h in searchrank.Index(units).search(q, 100000)]


def got(scope, q):
    return [(h.unit.kind, h.unit.name, h.unit.section, round(h.score, 12), h.matched, h.line)
            for h in main.rank_index(scope).search(q, 100000)]


for scope in ("memory", "docs", "skills", "all"):
    n = len(main.rank_index(scope).units)
    check("%s scope is not empty" % scope, n > 0)
    for q in QUERIES:
        check("%s / %r identical to a fresh per-scope index" % (scope, q),
              got(scope, q), reference(scope, q))

# the same Unit objects, not copies, behind `all` and its parts
parts = [u for sc in ("memory", "docs", "skills") for u in main.rank_index(sc).units]
allu = main.rank_index("all").units
check("all = memory + docs + skills units in order, the same objects",
      len(allu) == len(parts) and all(a is b for a, b in zip(allu, parts)))

# a change in one kind is seen by every scope that includes it, and by no other
before = {sc: main.rank_index(sc) for sc in ("memory", "docs", "all")}
(DATA / "docs" / "zz-new.md").write_text("## Fresh\nzzqqfresh marker\n", encoding="utf-8")
check("docs sees the new file", len(main.rank_index("docs").search("zzqqfresh", 5)), 1)
check("all sees the new file", len(main.rank_index("all").search("zzqqfresh", 5)), 1)
check("memory does not", len(main.rank_index("memory").search("zzqqfresh", 5)), 0)
check("memory index object is reused", main.rank_index("memory") is before["memory"])
(DATA / "docs" / "zz-new.md").unlink()
check("deleted file is gone from all", len(main.rank_index("all").search("zzqqfresh", 5)), 0)
check("results after the churn still match the reference",
      got("all", "oauth token grant"), reference("all", "oauth token grant"))

print("%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
