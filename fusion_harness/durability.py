"""Durable write primitives (issue #419): crash-safe JSON state files.

tmp-write + flush + fsync(file) + atomic replace + fsync(parent dir) —
the fsync of the directory entry is what makes the rename itself
survive a crash. Pure stdlib.
"""

import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)


def fsync_dir(directory: str) -> None:
    try:
        fd = os.open(directory or ".", os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        logger.warning("durability: fsync_dir failed for %s: %s", directory or ".", exc)


def atomic_write_json(path: str, data: Any, ensure_ascii: bool = True) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=ensure_ascii)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    fsync_dir(os.path.dirname(path))


def atomic_write_text(path: str, text: str) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    fsync_dir(os.path.dirname(path))
