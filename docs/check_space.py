"""Project per-volume preflight. Reads capacity only; makes no changes."""
import argparse
import json
import os
from pathlib import Path
import shutil

MIB = 1024**2


def verdict(free, peak, reserve, free_files=None, new_files=0):
    if min(free, peak, new_files) < 0 or reserve <= 0:
        raise ValueError("Require nonnegative estimates and a positive reserve")
    if free < reserve:
        return "preserve-now"
    if free < peak + reserve:
        return "checkpoint-first"
    if new_files and free_files is not None and free_files < new_files:
        return "checkpoint-first"
    return "ready"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="Existing directory on the actual output volume")
    parser.add_argument("--peak-mib", type=int, required=True, help="Peak additional working bytes in MiB")
    parser.add_argument("--reserve-mib", type=int, required=True, help="MiB left for saving results and recovery")
    parser.add_argument("--files", type=int, default=0, help="New inodes including recovery files")
    a = parser.parse_args()
    if a.peak_mib < 0 or a.reserve_mib <= 0 or a.files < 0:
        parser.error("Use nonnegative peak and file estimates; reserve must be positive")
    try:
        p = a.directory.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        parser.error(str(exc))
    if not p.is_dir():
        parser.error("Expected an existing directory")
    available = None
    try:
        free = shutil.disk_usage(p).free
        if hasattr(os, "statvfs"):
            stats = os.statvfs(p)
            if stats.f_files > 0 and stats.f_favail >= 0:
                available = stats.f_favail
    except OSError as exc:
        parser.error(str(exc))
    result = verdict(free, a.peak_mib*MIB, a.reserve_mib*MIB, available, a.files)
    print(json.dumps(dict(path=str(p), free_bytes=free, free_inodes=available,
                          peak_mib=a.peak_mib, reserve_mib=a.reserve_mib,
                          files=a.files, result=result)))
    return 0 if result == "ready" else 2


if __name__ == "__main__":
    raise SystemExit(main())
