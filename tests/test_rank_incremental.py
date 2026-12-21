#!/usr/bin/env python3
"""F2 incremental rank index: 50 random edits/creates/deletes across all kinds,
each compared against a fresh full searchrank.Index.

    python3 tests/test_rank_incremental.py
"""
import os
import random
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="memrk-inc-"))
DATA = TMP / "data"
(DATA / "docs").mkdir(parents=True)
(DATA / "skills").mkdir()

os.environ.update({
    "CLAUDE_MEMORY_TOKEN": "t-rank-inc",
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
        PASS += 1
    else:
        print("FAIL: %s (expected %r, got %r)" % (name, want, got))
        FAIL += 1


WORDS = [
    "alpha", "beta", "gamma", "delta", "cache", "caching", "cached",
    "token", "search", "index", "backup", "status", "server", "storage",
    "記憶", "搜尋", "備份", "測試", "fast", "query",
]
KINDS = {
    "memory": ("memory", DATA),
    "docs": ("doc", DATA / "docs"),
    "skills": ("skill", DATA / "skills"),
}
QUERIES = [
    "alpha beta", "caching storage", "記憶 搜尋", "token index",
    "gamma delta fast", "backup status", "zzznomatch",
]


def random_doc(rng: random.Random) -> str:
    n_sec = rng.randint(1, 3)
    parts = []
    if rng.random() < 0.3:
        parts.append("preamble " + " ".join(rng.choices(WORDS, k=rng.randint(1, 4))))
    for s in range(n_sec):
        heading = " ".join(rng.choices(WORDS, k=rng.randint(1, 2)))
        body = "\n".join(
            " ".join(rng.choices(WORDS, k=rng.randint(2, 6)))
            for _ in range(rng.randint(1, 3))
        )
        parts.append("## %s\n%s" % (heading, body))
    return "\n\n".join(parts) + "\n"


def fresh_index(scope: str) -> searchrank.Index:
    units = []
    for sc in (("memory", "docs", "skills") if scope == "all" else (scope,)):
        kind, d = KINDS[sc]
        for p in sorted(d.glob("*.md")):
            lines = p.read_text(encoding="utf-8").splitlines()
            units += searchrank.make_units(kind, p.stem, lines, main.section_spans(lines))
    return searchrank.Index(units)


def hits_of(idx: searchrank.Index, q: str):
    return [(h.unit.kind, h.unit.name, h.unit.section, round(h.score, 12), h.matched, h.line)
            for h in idx.search(q, 100000)]


def main_test():
    rng = random.Random(20261221)
    live = {sc: [] for sc in KINDS}

    # Seed a few files per kind
    for sc, (_kind, d) in KINDS.items():
        for i in range(4):
            name = "f-%02d.md" % i
            (d / name).write_text(random_doc(rng), encoding="utf-8")
            live[sc].append(name)

    prev_all = main.rank_index("all")
    prev_df_snap = dict(prev_all.df)
    prev_avgdl_snap = prev_all.avgdl

    next_id = 10
    for step in range(50):
        sc = rng.choice(tuple(KINDS))
        _kind, d = KINDS[sc]
        op = rng.choice(["create", "edit", "delete"])
        if op == "delete" and live[sc]:
            name = rng.choice(live[sc])
            (d / name).unlink()
            live[sc].remove(name)
        elif op == "edit" and live[sc]:
            name = rng.choice(live[sc])
            p = d / name
            old_stat = p.stat()
            content = random_doc(rng)
            p.write_text(content, encoding="utf-8")
            # Guarantee distinct mtime_ns even on fast filesystems
            new_stat = p.stat()
            if new_stat.st_mtime_ns == old_stat.st_mtime_ns and new_stat.st_size == old_stat.st_size:
                os.utime(p, ns=(new_stat.st_atime_ns, old_stat.st_mtime_ns + 1000))
        else:
            name = "f-%02d.md" % next_id
            next_id += 1
            (d / name).write_text(random_doc(rng), encoding="utf-8")
            live[sc].append(name)

        got_all = main.rank_index("all")
        ref_all = fresh_index("all")
        check("step %d all df" % step, dict(got_all.df), dict(ref_all.df))
        check("step %d all avgdl" % step, got_all.avgdl, ref_all.avgdl)
        check("step %d all unit count" % step, len(got_all.units), len(ref_all.units))
        for q in QUERIES:
            check("step %d all query %r" % (step, q),
                  hits_of(got_all, q), hits_of(ref_all, q))

        # Also check the affected single-kind scope matches a fresh index
        got_sc = main.rank_index(sc)
        ref_sc = fresh_index(sc)
        check("step %d %s df" % (step, sc), dict(got_sc.df), dict(ref_sc.df))
        check("step %d %s avgdl" % (step, sc), got_sc.avgdl, ref_sc.avgdl)

    # Published Index df and avgdl must never have been mutated in place
    check("initial published Index.df unchanged", dict(prev_all.df), prev_df_snap)
    check("initial published Index.avgdl unchanged", prev_all.avgdl, prev_avgdl_snap)

    print("%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        sys.exit(main_test())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
