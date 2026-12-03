"""Crash-safe atomic file writes.

Route on-disk state writes (registries, tombstones, manifests) through these
helpers so a crash or power loss mid-write can never leave a truncated or
partially-written file. Each helper writes to a temporary file *in the same
directory* as the target — so :func:`os.replace` is a same-filesystem atomic
rename, not a cross-device copy — flushes and ``os.fsync``s the temp file's
data to disk, then ``os.replace``s it over the target.

Deliberately tiny and dependency-free (stdlib only): these are called from
sync code, often via :func:`asyncio.to_thread`. If the write fails at any
point before the final replace, the original target file is left untouched
and the temp file is cleaned up.

After a successful replace the containing directory is fsynced too (#330 /
#341 root cause): fsyncing only the temp file makes the *data* durable but
not the *rename* — across a power crash the new directory entry can be
missing while a later write (e.g. a registry entry referencing this file)
survived, breaking write-ordering assumptions everywhere these helpers are
used. The directory fsync is best-effort: at that point the content is
already committed and callers roll back in-memory state on exceptions, so
misreporting a completed write as failed would be strictly worse than the
lost ordering guarantee (which only matters across a power crash).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: Mode for state that only root may read. Pass it explicitly — the ``mode=None``
#: default below is deliberately world-readable and must stay that way, because
#: the same helper writes ``/config`` artifacts (the plugin registry and store)
#: that a uid-dropped engagement has to load. See ``private_state`` for the
#: inventory of which paths are private and GHSA-569r-7crq-xr43 for why.
PRIVATE = 0o600


def fsync_directory(directory: str | os.PathLike[str]) -> None:
    """Best-effort fsync of *directory* so a just-committed rename in it is
    durable across a power crash. Failures are logged, never raised — see the
    module docstring for why."""
    try:
        fd = os.open(os.fspath(directory), os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        logger.warning("directory fsync open(%s) failed: %s", directory, exc)
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        logger.warning("directory fsync (%s) failed: %s", directory, exc)
    finally:
        # #1162: the rename has already committed when this runs, so a close
        # error must not reach the caller as a failed write — a strict caller
        # would roll its memory back while the disk holds the new content.
        try:
            os.close(fd)
        except OSError as exc:
            logger.warning("directory close (%s) failed: %s", directory, exc)


def atomic_write_text(
    path: str | os.PathLike[str],
    text: str,
    *,
    encoding: str = "utf-8",
    mode: int | None = None,
    prefix: str = ".",
) -> None:
    """Atomically write *text* to *path*.

    Writes a sidecar temp file in the same directory, fsyncs it, then
    ``os.replace``s it over *path*. When *mode* is given, the target file's
    permission bits are set to it (applied to the temp file before the
    replace so the mode is in effect the instant the file appears).

    When *mode* is ``None`` the prior ``open("w")`` permission semantics are
    preserved: rewriting an existing file keeps that file's current mode, and
    a fresh file lands at ``0o644``. This is necessary because
    :func:`tempfile.mkstemp` creates the sidecar at ``0o600`` and
    :func:`os.replace` adopts the temp inode — without this the atomic write
    would silently downgrade every replaced file to ``0o600``.

    The sidecar is named ``<prefix><random>.tmp``. The default ``"."`` names
    no target; a caller whose crash-orphaned sidecar must be attributable to
    its file (so it can be found and deleted by name) passes a prefix that
    names it, e.g. ``".sessions.json."``.
    """
    target = os.fspath(path)
    directory = os.path.dirname(target) or "."
    if mode is None:
        try:
            mode = os.stat(target).st_mode & 0o777
        except OSError:
            mode = 0o644
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=".tmp")
    try:
        os.chmod(tmp, mode)
        with os.fdopen(fd, "w", encoding=encoding) as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        # Any failure before the replace leaves the original intact; drop
        # the orphaned temp file so a crashed write can't litter the dir.
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_directory(directory)


def atomic_copy(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    *,
    prefix: str = ".",
) -> None:
    """Atomically replace *dst* with a copy of *src*.

    What :func:`shutil.copy2` gives — the bytes, then the permission bits and
    timestamps of *src* — but staged in a sidecar temp file beside *dst* and
    ``os.replace``d over it, so a failed copy leaves *dst* as it was instead
    of truncated. The sidecar is named as in :func:`atomic_write_text`.
    """
    target = os.fspath(dst)
    directory = os.path.dirname(target) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out)
            out.flush()
            shutil.copystat(src, tmp)
            os.fsync(out.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_directory(directory)


def atomic_write_json(
    path: str | os.PathLike[str],
    data: Any,
    *,
    indent: int | None = 2,
    sort_keys: bool = False,
    encoding: str = "utf-8",
    mode: int | None = None,
    prefix: str = ".",
) -> None:
    """Atomically write *data* as JSON to *path* (see :func:`atomic_write_text`)."""
    atomic_write_text(
        path,
        json.dumps(data, indent=indent, sort_keys=sort_keys),
        encoding=encoding,
        mode=mode,
        prefix=prefix,
    )


def load_json_or_set_aside(
    path: Path,
    valid: Callable[[Any], bool],
    log: logging.Logger,
) -> Any | None:
    """The JSON held at *path* when *valid* accepts it; ``None`` otherwise.

    A missing file yields ``None``. A file that cannot be read or parsed, or
    whose content *valid* rejects, is logged on *log* at ERROR, moved aside to
    ``<path>.corrupt`` (best-effort) and yields ``None``, so the caller's store
    starts empty.
    """
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not valid(data):
            raise ValueError("record set rejected")
    except (OSError, ValueError):
        log.error("%s is corrupt or unreadable; moving it to .corrupt and "
                  "starting empty", path)
        try:
            os.replace(path, f"{path}.corrupt")
        except OSError:
            pass
        return None
    return data
