"""Bind one repository to an approved per-user text adapter without calling a model."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from discuss import PEERS, local_session, location, project_peers, shared_provider


LAUNCHER = '''# software-template-lite shared provider v1
import os
from pathlib import Path
import runpy
import sys

sys.stderr.reconfigure(encoding="utf8")

if not sys.flags.isolated or not sys.dont_write_bytecode or os.getenv("STUDIO_DISCUSSION_ACTIVE") != "1":
    raise SystemExit("Use the discussion entry point.")
if len(sys.argv) != 2 or sys.argv[1] not in ("claude", "codex", "antigravity"):
    raise SystemExit("Invalid peer.")
box = Path(__file__).resolve().parent
base = Path.home() / ".local/share"
shared = base / "SoftwareTemplateLite/peers/v1/provider.py"
if not shared.is_absolute() or shared.resolve(strict=True) != shared or shared.parent == box:
    raise SystemExit("Invalid shared adapter.")
os.chdir(box)
sys.path.insert(0, str(shared.parent))
runpy.run_path(str(shared), run_name="__main__")
'''


def auto_bind(box):
    """Initialize only a new mailbox. Existing adapters and decisions take precedence."""
    if not local_session():
        return
    target = box / "provider.py"
    shared = shared_provider()
    if (target.exists() or target.is_symlink()
            or not shared.is_file() or shared.resolve() != shared):
        return
    if any((box / name).exists() for name in ("rounds", "topics")):
        return
    box.mkdir(parents=True, exist_ok=True)
    settings = box / "peer-settings.json"
    if not settings.exists():
        defaults = {"peers": list(PEERS), "gemini_model": "latest-high"}
        try:
            with settings.open("x", encoding="utf8") as f:
                json.dump(defaults, f, indent=2)
        except FileExistsError:
            pass
    try:
        bind(box)
    except (ValueError, FileExistsError):
        # Keep custom or invalid settings intact. The caller checks readiness.
        return


def bind(box, replace=False):
    if not local_session():
        raise ValueError("Only local sessions can bind projects.")
    shared = shared_provider()
    if not shared.is_absolute() or not shared.is_file() or shared.resolve() != shared or shared.parent == box:
        raise ValueError("Install the approved per-user provider first.")
    project_peers(box)
    target = box / "provider.py"
    if target.resolve() != target:
        raise ValueError("Refusing a redirected project entry point.")
    existing = target.exists()
    if existing:
        if target.read_bytes() == LAUNCHER.encode():
            return "already shared"
        if not replace:
            raise ValueError("Existing adapter retained. Review it before using --replace.")
        backup = Path(tempfile.mkdtemp(prefix="previous-", dir=box)) / target.name
        shutil.copy2(target, backup)
        print("Previous entry saved at", backup)
    if not existing:
        with target.open("xb") as stream:
            stream.write(LAUNCHER.encode())
        return "shared"
    with tempfile.NamedTemporaryFile(dir=box, delete=False) as pending:
        pending.write(LAUNCHER.encode())
    try:
        if target.read_bytes() != backup.read_bytes():
            raise ValueError("Project adapter changed during binding.")
        os.replace(pending.name, target)
    finally:
        Path(pending.name).unlink(missing_ok=True)
    return "shared"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replace", action="store_true", help="Back up and replace an existing local entry")
    args = parser.parse_args()
    if not local_session():
        parser.error("Only local sessions can bind projects.")
    box = location()
    print(bind(box, args.replace))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
