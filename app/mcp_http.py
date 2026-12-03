"""Serves the site and the remote MCP endpoint from one ASGI app: /mcp goes to the
MCP tools (bearer token from LEDGER_MCP_TOKENS), everything else to Flask, whose own
deny-by-default Google sign-in guard still applies. Tokens configured with :write reach
a server that also has the monthly-update tool; every other token gets the read-only one.

They share a process because the SQLite database lives on one disk — a separate
MCP service couldn't reach it.
"""
import contextlib
import json
import logging

import anyio
from a2wsgi import WSGIMiddleware

from app import mcp_token_service

logger = logging.getLogger(__name__)

MCP_PATH = '/mcp'


def _is_mcp_path(path):
    return path == MCP_PATH or path.startswith(MCP_PATH + '/')


def _authorization_header(scope):
    for name, value in scope.get('headers', []):
        if name == b'authorization':
            return value.decode('latin-1')
    return None


async def _unauthorized(send):
    body = json.dumps({'error': 'invalid_token'}).encode()
    await send({
        'type': 'http.response.start', 'status': 401,
        'headers': [
            (b'content-type', b'application/json'),
            (b'content-length', str(len(body)).encode()),
            (b'www-authenticate', b'Bearer realm="ledger-mcp"'),
        ],
    })
    await send({'type': 'http.response.body', 'body': body})


def _build_mcp_servers(flask_app):
    """Return (read-only server, write server) with their ASGI apps."""
    # Imported here, not at module level: the mcp SDK adds ~30 MB to every worker,
    # which the 512 MB host can't spare for an endpoint most workers never serve.
    from mcp.server.transport_security import TransportSecuritySettings
    from app.mcp_server import create_mcp_server

    servers = (create_mcp_server(flask_app), create_mcp_server(flask_app, allow_writes=True))
    apps = tuple(server.streamable_http_app(
        streamable_http_path=MCP_PATH,
        # Stateless + plain JSON so any worker process can answer any request;
        # these tools are simple request/response calls with nothing to stream.
        stateless_http=True,
        json_response=True,
        # DNS-rebinding protection guards unauthenticated localhost servers; this
        # one is public and every request needs a bearer token, and the default
        # localhost-only Host allowlist would reject the real domain.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    ) for server in servers)
    return servers, apps


class _LazyMcpApps:
    """Builds the MCP apps on the first /mcp request. Their session managers must be
    entered and exited by one task, so a task owned by the lifespan holds them."""

    def __init__(self, flask_app):
        self._flask_app = flask_app
        self._requested = None
        self._ready = None
        self._apps = None
        self._error = None

    async def serve(self, *, task_status=anyio.TASK_STATUS_IGNORED):
        self._requested, self._ready = anyio.Event(), anyio.Event()
        task_status.started()
        await self._requested.wait()
        async with contextlib.AsyncExitStack() as stack:
            try:
                servers, self._apps = await anyio.to_thread.run_sync(_build_mcp_servers, self._flask_app)
                for server in servers:
                    await stack.enter_async_context(server.session_manager.run())
            except Exception as e:
                # Reported to each /mcp request instead of raised: it must not take the site down.
                logger.warning('MCP servers failed to load: %s', e)
                self._error = e
                return
            finally:
                self._ready.set()
            logger.info('MCP servers loaded on first /mcp request')
            await anyio.sleep_forever()

    async def app_for(self, can_write):
        if self._requested is None:
            raise RuntimeError('MCP apps need the ASGI lifespan to run; start the server with lifespan enabled.')
        self._requested.set()
        await self._ready.wait()
        if self._error is not None:
            raise RuntimeError('MCP servers failed to load') from self._error
        read_app, write_app = self._apps
        return write_app if can_write else read_app


async def _run_lifespan(mcp_apps, receive, send):
    await receive()  # lifespan.startup
    async with anyio.create_task_group() as tg:
        await tg.start(mcp_apps.serve)
        await send({'type': 'lifespan.startup.complete'})
        await receive()  # lifespan.shutdown
        tg.cancel_scope.cancel()
    await send({'type': 'lifespan.shutdown.complete'})


def create_asgi_app(flask_app):
    mcp_apps = _LazyMcpApps(flask_app)
    site_app = WSGIMiddleware(flask_app)

    async def app(scope, receive, send):
        if scope['type'] == 'lifespan':
            return await _run_lifespan(mcp_apps, receive, send)
        if not _is_mcp_path(scope.get('path', '')):
            return await site_app(scope, receive, send)

        token = mcp_token_service.bearer_token(_authorization_header(scope))
        client = mcp_token_service.find_client(token, flask_app.config['MCP_TOKENS'])
        if client is None:
            logger.warning('Rejected MCP request: missing or invalid bearer token')
            return await _unauthorized(send)
        can_write = client in flask_app.config['MCP_WRITE_CLIENTS']
        logger.info('MCP request from %s (write=%s)', client, can_write)
        return await (await mcp_apps.app_for(can_write))(scope, receive, send)

    return app
