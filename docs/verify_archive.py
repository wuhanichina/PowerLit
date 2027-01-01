"""Check downloaded files against a trusted manifest without network access."""

import hashlib
import json
import re
import sys
from pathlib import Path


def verify(manifest, directory):
    items = json.loads(manifest.read_text(encoding="utf-8-sig"))["artifacts"]
    if not isinstance(items, list) or not items or not directory.is_dir():
        raise ValueError("Expected a nonempty artifact list and a download directory")
    root = directory.resolve()
    seen = set()
    for item in items:
        name = item["name"]
        if (not isinstance(name, str) or not name or name in (".", "..")
                or any(c in name for c in "/\\:") or name.casefold() in seen):
            raise ValueError(f"Invalid or duplicate filename: {name!r}")
        seen.add(name.casefold())
        path = root / name
        if path.is_symlink() or path.resolve().parent != root or not path.is_file():
            raise ValueError(f"Missing or invalid file: {name}")
        if type(item["bytes"]) is not int or path.stat().st_size != item["bytes"]:
            raise ValueError(f"Size mismatch: {name}")
        digest = item["sha256"]
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise ValueError(f"Invalid SHA-256: {name}")
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest.lower():
                raise ValueError(f"SHA-256 mismatch: {name}")
        print("OK", name)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("Usage: python verify_archive.py MANIFEST DIRECTORY")
    try:
        verify(Path(sys.argv[1]), Path(sys.argv[2]))
    except (OSError, KeyError, TypeError, ValueError) as error:
        sys.exit(f"Verification failed: {error}")
