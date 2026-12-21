"""Scoped MCP route. Run one instance per isolated review project."""

from __future__ import annotations

from pathlib import Path

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from starlette.responses import JSONResponse

from .review import Review


def create_app(root: Path):
    edition = Review(root)
    DOI, VERSION = edition.plan.doi, edition.plan.version
    mcp = FastMCP(
        "PowerLit Project Evidence",
        host="127.0.0.1",
        stateless_http=True,
        json_response=True,
        log_level="WARNING",
        max_request_body_size=16384,
    )
    ro = ToolAnnotations(
        readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
    )

    @mcp.tool(annotations=ro)
    def status(ctx: Context, doi: str = DOI, version: str = VERSION) -> dict[str, object]:
        """Read the identity, article version, and one call receipt."""
        return edition.run(ctx, "status", doi, version)

    @mcp.tool(annotations=ro)
    def search(
        ctx: Context,
        query: str,
        section: str = "",
        limit: int = 5,
        doi: str = DOI,
        version: str = VERSION,
    ) -> dict[str, object]:
        """Search a literal phrase in the selected article body."""
        return edition.run(ctx, "search", doi, version, query=query, section=section, limit=limit)

    @mcp.tool(annotations=ro)
    def evidence(
        ctx: Context,
        query: str,
        section: str = "",
        limit: int = 5,
        doi: str = DOI,
        version: str = VERSION,
    ) -> dict[str, object]:
        """Get exact source passages, locators, and digests. Bibliography excluded."""
        return edition.run(ctx, "evidence", doi, version, query=query, section=section, limit=limit)

    @mcp.tool(annotations=ro)
    def fetch(
        ctx: Context, id: str = "", part: int = 0, doi: str = DOI, version: str = VERSION
    ) -> dict[str, object]:
        """Fetch one research passage by identifier or one-based part."""
        return edition.run(ctx, "fetch", doi, version, id=id, part=part)

    @mcp.tool(annotations=ro)
    def context(
        ctx: Context,
        id: str = "",
        part: int = 0,
        radius: int = 1,
        doi: str = DOI,
        version: str = VERSION,
    ) -> dict[str, object]:
        """Read adjacent research passages in the same version."""
        return edition.run(ctx, "context", doi, version, id=id, part=part, radius=radius)

    app = mcp.streamable_http_app()

    async def protected(scope, receive, send):
        if scope["type"] == "http":
            auth = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
            if (
                scope["path"] != "/mcp"
                or scope["query_string"]
                or len(auth) != 1
                or not edition.identity(auth[0].decode("latin1"))
            ):
                return await JSONResponse(
                    {"error": "unauthorized"}, 401, headers={"WWW-Authenticate": "Bearer"}
                )(scope, receive, send)
        return await app(scope, receive, send)

    return protected


def serve(root, port):
    import logging

    import uvicorn

    logging.disable(logging.WARNING)
    uvicorn.run(
        create_app(root),
        host="127.0.0.1",
        port=port,
        log_level="critical",
        proxy_headers=False,
        access_log=False,
        limit_concurrency=32,
        timeout_keep_alive=10,
    )
