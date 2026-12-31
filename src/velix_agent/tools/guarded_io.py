""" guarded filesystem primitives used by file tools."""

from __future__ import annotations

import hashlib
import os
import tempfile
from contextlib import suppress
from pathlib import Path


def content_hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read_bytes(path: Path) -> tuple[bytes, os.stat_result]:
    with path.open("rb") as handle:
        data = handle.read()
        return data, os.fstat(handle.fileno())


def guarded_replace(path: Path, data: bytes, expected_hash: str | None) -> None:
    """Atomically replace a regular file after validating its observed version."""
    if path.is_symlink():
        raise RuntimeError("unsafe path: symbolic links cannot be edited")
    exists = path.exists()
    if expected_hash is None and exists:
        # Compatibility mode retains historical behavior, but never follows links.
        before = path.stat()
    elif expected_hash is None:
        before = None
    else:
        if not exists:
            raise RuntimeError("stale content: expected an existing file")
        current, before = read_bytes(path)
        if content_hash(current) != expected_hash:
            raise RuntimeError("stale content: file changed since it was read")

    mode = before.st_mode & 0o777 if before is not None else 0o666
    parent = path.parent
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if path.is_symlink():
            raise RuntimeError("concurrent modification: target became a symbolic link")
        if expected_hash is not None:
            if before is None:
                raise RuntimeError("concurrency check unavailable")
            current, current_stat = read_bytes(path)
            if content_hash(current) != expected_hash or current_stat.st_ino != before.st_ino:
                raise RuntimeError("concurrent modification: file changed before commit")
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary)
