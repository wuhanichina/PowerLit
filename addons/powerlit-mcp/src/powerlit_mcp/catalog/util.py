"""Local locks and validation for operator-provided destinations."""

import os
import re
from contextlib import contextmanager


def destination(host):
    """Require a host alias or a user@host, never a command or a connection option."""
    if not isinstance(host, str) or not re.fullmatch(
        r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*", host
    ):
        raise ValueError("expected a configured SSH destination")
    return host


@contextmanager
def exclusive(path):
    """The OS releases this advisory lock if the publisher stops unexpectedly."""
    with path.open("a+b") as f:
        f.seek(0, os.SEEK_END)
        if not f.tell():
            f.write(b"\0")
            f.flush()
        f.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            f.seek(0)
            if os.name == "nt":
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
