#!/usr/bin/env python3
"""HTTP (Streamable) transport wrapper for the SoulFrame MCP server.

Deployment-side addition: reuses src.mcp_server's low-level Server object
and serves it at /mcp behind Bearer-token auth.
Token is read from the MCP_HTTP_TOKEN env var, or from the file named by
the MCP_HTTP_TOKEN_FILE env var. If neither is set, the server runs without
authentication and must only be exposed on loopback or a trusted network.
"""
import contextlib
import os

from starlette.applications import Starlette
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route

from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from src.mcp_server import server


def load_token() -> str:
    tok = os.environ.get("MCP_HTTP_TOKEN", "").strip()
    if tok:
        return tok
    path = os.environ.get("MCP_HTTP_TOKEN_FILE", "").strip()
    if path:
        with open(path) as f:
            return f.read().strip()
    return ""


TOKEN = load_token()

session_manager = StreamableHTTPSessionManager(
    app=server,
    json_response=True,
    stateless=True,
)


async def handle_mcp(scope, receive, send):
    await session_manager.handle_request(scope, receive, send)


@contextlib.asynccontextmanager
async def lifespan(app):
    async with session_manager.run():
        yield


async def health(request):
    return PlainTextResponse("ok")


class BearerAuth:
    """ASGI middleware: everything except /health needs the bearer token."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and not scope["path"].startswith("/health"):
            headers = dict(scope.get("headers") or [])
            auth = headers.get(b"authorization", b"").decode()
            if auth != f"Bearer {TOKEN}":
                resp = JSONResponse({"error": "unauthorized"}, status_code=401)
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


app = Starlette(
    routes=[
        Route("/health", health),
        Mount("/mcp", app=handle_mcp),
    ],
    lifespan=lifespan,
)
app = BearerAuth(app)

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("MCP_HTTP_PORT", "8766")))
