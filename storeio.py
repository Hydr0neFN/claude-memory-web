"""Shared file and secret primitives: atomic replace, JSON state files, hashing.

Used by the markdown store (main.py) and by every credential store (apikeys.py,
mcpoauth.py, passkeys.py), so there is one answer to "how is a file written here".
"""
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def atomic_write(path: Path, data: bytes, mode: int, tmp_dir: Path = None) -> None:
    """Replace path with data in one step: a reader sees the old file or the
    new one, never a truncated one, and a crash leaves the old one.

    The temp name is unique, not fixed: two savers sharing a path would both
    open it O_TRUNC, and the first to finish would replace a file the second is
    still writing. mkstemp creates it 0600 and the mode is set before the
    rename, so a secret is never briefly world-readable. tmp_dir (same
    filesystem) keeps a crash leftover out of path's own directory."""
    fd, tmp = tempfile.mkstemp(dir=str(tmp_dir or path.parent),
                               prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_json(path: Path, data) -> None:
    """A credential store on disk: sorted, indented JSON, mode 0600."""
    text = json.dumps(data, indent=2, sort_keys=True) + "\n"
    atomic_write(path, text.encode("utf-8"), 0o600)
