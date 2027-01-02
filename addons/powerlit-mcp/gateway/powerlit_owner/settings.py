"""Deployment settings. Never take addresses or paths from MCP inputs."""

import os
import re
from pathlib import Path
from urllib.parse import urlsplit


def path(name, default):
    p = Path(os.environ.get("POWERLIT_" + name, default))
    if not p.is_absolute():
        raise ValueError(f"{name} must be absolute")
    return p


ORIGIN = os.environ.get("POWERLIT_ORIGIN", "https://powerlit.example.invalid")
HOST = urlsplit(ORIGIN).hostname
if not HOST or ORIGIN != "https://" + HOST or not re.fullmatch(r"[a-z0-9.-]+", HOST):
    raise ValueError("Use a canonical HTTPS origin without a path or port")
STATE = path("STATE_DIR", Path.home() / ".powerlit-gateway")
RUNTIME = path("GATEWAY_RUN", STATE / "run")
MEMBER = path("MEMBER_SOCKET", RUNTIME.parent / "reader" / "evidence.sock")
CATALOG = path("CATALOG_SOCKET", MEMBER)
BATCH = path("BATCH_SOCKET", CATALOG)
EXTERNAL_OWNER = CATALOG != MEMBER or BATCH != MEMBER
if EXTERNAL_OWNER and MEMBER in (CATALOG, BATCH):
    raise ValueError("An external administrator reader must be separate from the member reader")
AUTHORS = path("AUTHORS_DB", "") if os.getenv("POWERLIT_AUTHORS_DB") else None
READER_USER = os.getenv("POWERLIT_READER_USER", "powerlit-reader")
READER_GROUP = os.getenv("POWERLIT_READER_GROUP", "powerlit-reader")
GATEWAY_USER = os.getenv("POWERLIT_GATEWAY_USER", "powerlit-web")
