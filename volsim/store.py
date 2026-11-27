"""Append-only block-extent data file with per-extent checksums.

Block data lives in a *generation* file (``data-<n>.bin``).  A generation is
never modified in place except to append; compaction writes a brand-new
generation and the metadata commit is what makes it current.  The old file is
removed only after the new one is committed, so a crash at any point leaves a
readable, complete store behind.

Which generation is live is derived solely from the metadata document.  If the
data file is longer than the metadata says, the extra bytes are an uncommitted
or torn tail and are truncated on open.
"""

import hashlib
import os

from .errors import StoreCorruption

HEADER_SIZE = 16  # 4-byte payload length + 12-byte checksum
MIN_SLOT = 64
ALIGN = 16


def slot_for(length: int) -> int:
    """Bytes reserved for one extent, header included, 16-byte aligned."""
    return max(MIN_SLOT, (HEADER_SIZE + length + ALIGN - 1) // ALIGN * ALIGN)


def _checksum(payload: bytes) -> bytes:
    return hashlib.blake2b(payload, digest_size=12).digest()


def generation_path(root, generation: int) -> str:
    return os.path.join(os.fspath(root), f"data-{generation}.bin")


class Store:
    """Thin extent reader/writer for one data generation."""

    def __init__(self, path: str, fsync: bool = True):
        self.path = os.fspath(path)
        self.fsync = fsync
        self._file = None

    def _handle(self):
        if self._file is None:
            existed = os.path.exists(self.path)
            self._file = open(self.path, "r+b" if existed else "w+b")
        return self._file

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

    def size(self) -> int:
        try:
            return os.path.getsize(self.path)
        except FileNotFoundError:
            return 0

    def discard_tail(self, committed_size: int) -> None:
        """Drop bytes past the committed size (torn write or uncommitted tail)."""
        actual = self.size()
        if actual > committed_size:
            with open(self.path, "r+b") as handle:
                handle.truncate(committed_size)
                if self.fsync:
                    os.fsync(handle.fileno())
            self.close()
        elif actual < committed_size:
            raise StoreCorruption(
                f"{self.path} is shorter than committed metadata "
                f"({actual} < {committed_size} bytes)"
            )

    def write(self, offset: int, payload: bytes) -> None:
        """Write an extent and its trailing padding so the file reaches the slot."""
        slot = slot_for(len(payload))
        header = len(payload).to_bytes(4, "little") + _checksum(payload)
        padding = slot - HEADER_SIZE - len(payload)
        handle = self._handle()
        handle.seek(offset)
        handle.write(header + payload + b"\x00" * padding)
        handle.flush()
        if self.fsync:
            os.fsync(handle.fileno())

    def read(self, offset: int, length: int) -> bytes:
        handle = self._handle()
        handle.seek(offset)
        header = handle.read(HEADER_SIZE)
        if len(header) < HEADER_SIZE:
            raise StoreCorruption(f"short extent header at offset {offset}")
        stored_len = int.from_bytes(header[:4], "little")
        if stored_len != length:
            raise StoreCorruption(
                f"extent at {offset} claims {stored_len} bytes, expected {length}"
            )
        payload = handle.read(length)
        if len(payload) != length:
            raise StoreCorruption(f"short extent payload at offset {offset}")
        if _checksum(payload) != header[4:]:
            raise StoreCorruption(f"checksum mismatch at offset {offset}")
        return payload
