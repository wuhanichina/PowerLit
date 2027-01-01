"""Register this project's approved mailbox. Only a local engineering 00 may join."""
import os
from pathlib import Path
import subprocess
import sys

def start(client):
    if (client not in ("codex", "claude") or os.name!="nt" or os.getenv("CI")
            or os.getenv("GITHUB_ACTIONS") or os.getenv("STUDIO_DISCUSSION_ACTIVE")):
        return "unavailable"
    import discuss
    box=discuss.location()
    host=Path.home()/".local/share/SoftwareTemplateLite/peers/v1/resident.py"
    if any((box/name).exists() for name in ("paused","session-paused")):
        return "paused"
    if (not host.is_file() or host.resolve()!=host or not host.stat().st_size
            or not (box/"peer-settings.json").is_file()
            or not discuss.configured(box/"provider.py", ("codex","claude"))):
        return "unconfigured"
    cmd=[sys.executable,"-I","-B",str(host)]
    subprocess.run(cmd+["register",str(Path.cwd()),str(box)],check=True,timeout=10)
    return subprocess.check_output(cmd+["join",client],encoding="utf8",timeout=10).strip()

if __name__=="__main__":
    print(start(sys.argv[1] if len(sys.argv)==2 else None))
