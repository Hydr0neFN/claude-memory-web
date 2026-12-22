#!/usr/bin/env python3
"""F6 history batch check: compare per-revision `git cat-file -s` against
batched `git cat-file --batch-check='%(objectsize)'` for a file with a delete
in its history.

    python3 tests/test_history_batch.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="memhist-"))
DATA = TMP / "data"
DATA.mkdir(parents=True)

PASS = FAIL = 0


def check(name, got, want=True):
    global PASS, FAIL
    if got == want:
        print("PASS: %s" % name)
        PASS += 1
    else:
        print("FAIL: %s (expected %r, got %r)" % (name, want, got))
        FAIL += 1


def git_run(*args, check_rc=True, inp=None):
    return subprocess.run(
        ("git",) + args,
        cwd=str(DATA),
        capture_output=True,
        text=True,
        input=inp,
        check=check_rc,
        timeout=30,
    )


def old_history_of(rel: str, limit: int = 50) -> list:
    log = git_run(
        "log",
        "--max-count=%d" % max(1, min(limit, 500)),
        "--format=%H%x1f%aI%x1f%s",
        "--",
        rel,
    )
    out = []
    for line in log.stdout.splitlines():
        sha, date, subject = (line.split("\x1f", 2) + ["", ""])[:3]
        size = git_run("cat-file", "-s", "%s:%s" % (sha, rel), check_rc=False)
        out.append({
            "sha": sha,
            "short": sha[:8],
            "date": date,
            "bytes": int(size.stdout.strip()) if size.returncode == 0 else None,
            "message": subject,
        })
    return out


def setup_repo():
    git_run("init", "-q")
    git_run("config", "user.name", "Tester")
    git_run("config", "user.email", "tester@example.com")
    target = DATA / "sample.md"

    target.write_text("# sample\n\n## A\nfirst version\n", encoding="utf-8")
    git_run("add", "sample.md")
    git_run("commit", "-q", "-m", "create sample")

    target.write_text("# sample\n\n## A\nsecond longer version here\n", encoding="utf-8")
    git_run("add", "sample.md")
    git_run("commit", "-q", "-m", "edit sample")

    target.unlink()
    git_run("rm", "-q", "sample.md")
    git_run("commit", "-q", "-m", "delete sample")

    target.write_text("# sample\n\n## B\nrecreated\n", encoding="utf-8")
    git_run("add", "sample.md")
    git_run("commit", "-q", "-m", "recreate sample")

    return target


def main_test():
    target = setup_repo()
    old_out = old_history_of("sample.md", 50)
    check("history has 4 revisions including delete", len(old_out), 4)
    check("delete revision has bytes=None in old output",
          any(r["message"] == "delete sample" and r["bytes"] is None for r in old_out))

    # Compare batched output using main.history_of if main can be imported,
    # otherwise verify the exact batch-check logic used by main.history_of.
    os.environ.update({
        "CLAUDE_MEMORY_TOKEN": "t-hist",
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
    new_out = main.history_of("sample.md", target, 50)
    check("batched history_of matches per-commit cat-file -s exactly", new_out, old_out)

    print("%d passed, %d failed" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        sys.exit(main_test())
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
