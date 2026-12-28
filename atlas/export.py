"""Stream a project folder as a tar.gz — the "download without sync" path.

The archive is deliberately boring: one top-level directory named after the
project, so ``tar -xzf -`` drops a ready folder. Build output and local
environments are skipped; everything else is included verbatim, symlinks as
symlinks, never followed.

Nothing here buffers the whole project: members are added to a streaming tar
and handed to an HTTP chunk writer as they are produced, so a 200 MB project
does not become a 200 MB string in memory.
"""

from __future__ import annotations

import io
import os
import tarfile
from pathlib import Path
from typing import Any

# Directories that never belong in a copy that leaves the machine: they are
# large, machine-specific, and rebuilt in place.
SKIP_DIRS = {
    ".venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".stfolder",
    ".direnv",
    ".idea",
    ".gradle",
}

SKIP_SUFFIXES = (".pyc", ".pyo")

# Refuse to build an archive bigger than this unless the caller insists: a
# 12 GB project is a job for the Syncthing share, not for a browser download.
DEFAULT_MAX_GB = 4.0


class ArchiveError(Exception):
    """Something the caller should report instead of streaming."""


def _skip_dir(name: str) -> bool:
    return name in SKIP_DIRS or name.startswith(".venv")


def measure(folder: Path, max_bytes: int) -> tuple[int, bool]:
    """Total size and file count, stopping early once ``max_bytes`` is passed."""
    total = 0
    count = 0
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        dirnames[:] = [name for name in dirnames if not _skip_dir(name)]
        for name in filenames:
            if name.endswith(SKIP_SUFFIXES):
                continue
            try:
                total += (Path(dirpath) / name).lstat().st_size
            except OSError:
                continue
            count += 1
            if total > max_bytes:
                return total, count
    return total, count


def _add_members(tar: tarfile.TarFile, folder: Path, root: str) -> None:
    """Walk once, adding directories, files and symlinks without following them."""
    tar.add(str(folder), arcname=root, recursive=False)
    for dirpath, dirnames, filenames in os.walk(folder, followlinks=False):
        here = Path(dirpath)
        rel = here.relative_to(folder)
        kept: list[str] = []
        for name in sorted(dirnames):
            full = here / name
            target = f"{root}/{rel}/{name}" if str(rel) != "." else f"{root}/{name}"
            if full.is_symlink():
                tar.add(str(full), arcname=target, recursive=False)
            elif _skip_dir(name):
                continue
            else:
                kept.append(name)
                tar.add(str(full), arcname=target, recursive=False)
        dirnames[:] = kept
        for name in sorted(filenames):
            if name.endswith(SKIP_SUFFIXES):
                continue
            full = here / name
            target = f"{root}/{rel}/{name}" if str(rel) != "." else f"{root}/{name}"
            try:
                tar.add(str(full), arcname=target, recursive=False)
            except OSError:
                continue


def stream(folder: Path, root: str, fileobj: Any, level: int = 6) -> None:
    """Write the project as tar.gz into ``fileobj`` (any object with write)."""
    with tarfile.open(
        fileobj=fileobj, mode="w|gz", format=tarfile.PAX_FORMAT, compresslevel=level
    ) as tar:
        _add_members(tar, folder, root)


def inspect(project: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    """Enough about the folder to decide whether downloading is sensible."""
    folder = Path(project["card_path"]).parent
    if not folder.is_dir():
        raise ArchiveError(f"the project folder is missing: {folder}")
    total, count = measure(folder, max_bytes)
    return {
        "folder": folder,
        "bytes": total,
        "files": count,
        "oversize": total > max_bytes,
        "max_bytes": max_bytes,
    }


class ChunkedWriter(io.RawIOBase):
    """A write-only file object that speaks HTTP/1.1 chunked encoding.

    ``tarfile`` needs nothing but ``write``, so the only job here is to turn
    arbitrarily sized writes into length-prefixed chunks without holding the
    archive in memory.
    """

    def __init__(self, wfile: Any, chunk_size: int = 64 * 1024) -> None:
        self.wfile = wfile
        self.chunk_size = chunk_size
        self._buffer = bytearray()
        self._closed = False

    def writable(self) -> bool:  # pragma: no cover - io contract
        return True

    def write(self, data: bytes) -> int:  # type: ignore[override]
        if self._closed:
            raise ValueError("write to a closed chunked stream")
        self._buffer.extend(data)
        while len(self._buffer) >= self.chunk_size:
            self._emit(bytes(self._buffer[: self.chunk_size]))
            del self._buffer[: self.chunk_size]
        return len(data)

    def _emit(self, data: bytes) -> None:
        self.wfile.write(f"{len(data):X}\r\n".encode("ascii"))
        self.wfile.write(data)
        self.wfile.write(b"\r\n")

    def finish(self) -> None:
        if self._closed:
            return
        if self._buffer:
            self._emit(bytes(self._buffer))
            self._buffer.clear()
        self.wfile.write(b"0\r\n\r\n")
        self._closed = True

    def close(self) -> None:  # pragma: no cover - io contract
        try:
            self.finish()
        finally:
            super().close()
