"""Deterministic, human-readable block payloads."""

import hashlib
import random

from .errors import PayloadTooLarge


def salt_for(volume: str, block_id: int, epoch: int) -> str:
    digest = hashlib.blake2b(
        f"{volume}:{block_id}:{epoch}".encode("utf-8"), digest_size=2
    ).hexdigest()
    return digest


def generated(volume: str, block_id: int, epoch: int, block_size: int,
              salt: str) -> bytes:
    """A block tag such as ``beta/b03/v007/9f2c`` padded to block_size."""
    tag = f"{volume}/b{block_id:02d}/v{epoch:03d}/{salt}"
    if len(tag) > block_size:
        raise PayloadTooLarge(
            f"block size {block_size} cannot hold the tag {tag!r}"
        )
    return tag.encode("ascii") + b"." * (block_size - len(tag))


def text_payload(text: str, block_size: int) -> bytes:
    raw = text.encode("utf-8")
    if len(raw) > block_size:
        raise PayloadTooLarge(
            f"payload of {len(raw)} bytes does not fit a {block_size}-byte block"
        )
    return raw + b" " * (block_size - len(raw))


def random_salt(rng: random.Random) -> str:
    return f"{rng.getrandbits(16):04x}"


def describe(payload: bytes) -> str:
    """Return the unpadded text form, or a content digest for binary payloads."""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return "bin:" + hashlib.blake2b(payload, digest_size=6).hexdigest()
    stripped = text.rstrip(". ")
    if all(ch.isprintable() or ch in "\t\n" for ch in stripped):
        return stripped
    return "bin:" + hashlib.blake2b(payload, digest_size=6).hexdigest()
