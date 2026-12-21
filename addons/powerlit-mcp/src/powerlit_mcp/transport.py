"""Trusted local directory transport. All paths below the endpoints are generated here."""

import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .source import canonical, digest

BLOCK = 64 * 1024
HEX = re.compile("[0-9a-f]{64}")


def checksum(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def atomic(path: Path, data: bytes):
    tmp = path.parent / (uuid.uuid4().hex + ".tmp")
    try:
        with tmp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def store(root, data):
    key = digest(data)
    path = root / "objects" / key
    if not path.exists() or checksum(path) != key:
        atomic(path, data)
    return key


def endpoint(root, role, owner):
    root.mkdir(parents=True, exist_ok=True)
    marker = root / ("." + role)
    if not marker.exists():
        if any(root.iterdir()):
            raise ValueError("sync requires dedicated empty directories on first use")
        with marker.open("x", encoding="ascii") as f:
            f.write(owner)
    if marker.read_text(encoding="ascii") != owner:
        raise ValueError("sync endpoint belongs to a different pair")
    for name in ("objects", "batches"):
        path = root / name
        if path.resolve().parent != root:
            raise ValueError("unsafe sync directory")
        path.mkdir(exist_ok=True)


@contextmanager
def locked(cfg):
    if not cfg.outbox:
        raise ValueError("sync requires a separate outbox and receiver config")
    roots = [(cfg.outbox, "publisher"), (cfg.state, "replica")]
    if any(str(p).startswith(("//", "\\\\")) for p, _ in roots):
        raise ValueError("local directories only")
    owner = digest(canonical([str(p) for p in (cfg.library, cfg.outbox, cfg.state)]))
    with ExitStack() as stack:
        for root, role in roots:
            endpoint(root, role, owner)
            db = stack.enter_context(closing(sqlite3.connect(root / "lock.db", timeout=0)))
            # No persistent lock flag. The OS releases the lock on process termination.
            db.execute("BEGIN IMMEDIATE")
        yield owner


def read_verified(path, key):
    if not HEX.fullmatch(key):
        raise ValueError("invalid object name")
    data = path.read_bytes()
    if digest(data) != key:
        raise ValueError("object checksum mismatch")
    return json.loads(data)


@dataclass
class Transfer:
    sent_bytes: int = 0
    resumed_bytes: int = 0
    reused: int = 0
    restarted: int = 0
    objects: int = 0

    def send(self, src, dst, key, *, on_step):
        if not HEX.fullmatch(key):
            raise ValueError("invalid object key")
        source = src / "objects" / key
        target = dst / "objects" / key
        if target.is_file() and checksum(target) == key:
            self.reused += 1
            return
        if checksum(source) != key:
            raise ValueError("damaged publisher object")
        partial = target.with_suffix(".part")
        with source.open("rb") as inp, partial.open("a+b") as out:
            out.seek(0)
            # A previous process may have stopped in the middle of a write.
            # Compare the actual prefix, not just the length of the partial.
            while data := out.read(BLOCK):
                if inp.read(len(data)) != data:
                    out.seek(0)
                    out.truncate()
                    inp.seek(0)
                    self.restarted += 1
                    break
            self.resumed_bytes += inp.tell()
            while data := inp.read(BLOCK):
                out.write(data)
                self.sent_bytes += len(data)
                out.flush()
                on_step("block_written")
            os.fsync(out.fileno())
        if checksum(partial) != key:
            raise ValueError("transport checksum mismatch")
        os.replace(partial, target)
        self.objects += 1
