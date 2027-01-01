"""Register this project's approved mailbox. Only a local engineering 00 may join."""
import os
from pathlib import Path
import subprocess
import sys

def start(client):
    if os.name!="nt" or os.getenv("CI") or os.getenv("GITHUB_ACTIONS") or os.getenv("STUDIO_DISCUSSION_ACTIVE"):
        return "unavailable"
    import discuss
    box=discuss.location()
    host=Path.home()/".local/share/SoftwareTemplateLite/peers/v1/resident.py"
    if not host.is_file() or host.resolve()!=host or not (box/"provider.py").is_file():
        return "unconfigured"
    if any((box/name).exists() for name in ("paused","session-paused")):
        return "paused"
    cmd=[sys.executable,"-I","-B",str(host)]
    subprocess.run(cmd+["register",str(Path.cwd()),str(box)],check=True,timeout=10)
    if client in ("codex","claude"):
        return subprocess.check_output(cmd+["join",client],encoding="utf8",timeout=10).strip()
    return "registered"

if __name__=="__main__":
    print(start(sys.argv[1] if len(sys.argv)==2 else None))
