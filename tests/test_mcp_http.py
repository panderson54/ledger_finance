import subprocess
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from app import mcp_http, mcp_server, mcp_token_service
from app.mcp_http import create_asgi_app

TOKEN = 'ldmcp_test-token'
WRITE_TOKEN = 'ldmcp_write-token'
MCP_HEADERS = {
    'Authorization': f'Bearer {TOKEN}',
    'Accept': 'application/json, text/event-stream',
    'MCP-Protocol-Version': '2025-06-18',
}


def _rpc(method, params=None):
    return {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}}


@pytest.fixture
def asgi_client(app, db):
    original = app.config['MCP_TOKENS'], app.config['MCP_WRITE_CLIENTS']
    app.config['MCP_TOKENS'] = {
        'muse': mcp_token_service.hash_token(TOKEN), 'writer': mcp_token_service.hash_token(WRITE_TOKEN),
    }
    app.config['MCP_WRITE_CLIENTS'] = frozenset({'writer'})
    with TestClient(create_asgi_app(app), follow_redirects=False) as client:
        yield client
    app.config['MCP_TOKENS'], app.config['MCP_WRITE_CLIENTS'] = original


class TestMcpAuth:
    @pytest.mark.parametrize('headers', [
        {},
        {'Authorization': 'Bearer ldmcp_wrong'},
        {'Authorization': f'Basic {TOKEN}'},
    ])
    def test_rejects_missing_or_invalid_token(self, asgi_client, headers):
        resp = asgi_client.post('/mcp', json=_rpc('tools/list'), headers=headers)
        assert resp.status_code == 401
        assert resp.json() == {'error': 'invalid_token'}
        assert resp.headers['www-authenticate'] == 'Bearer realm="ledger-mcp"'

    def test_token_does_not_unlock_the_website(self, asgi_client):
        resp = asgi_client.get('/', headers={'Authorization': f'Bearer {TOKEN}'})
        assert resp.status_code == 302
        assert '/login' in resp.headers['location']


class TestMcpEndpoint:
    def test_lists_every_tool_as_read_only(self, asgi_client):
        resp = asgi_client.post('/mcp', json=_rpc('tools/list'), headers=MCP_HEADERS)
        assert resp.status_code == 200
        tools = resp.json()['result']['tools']
        assert {t['name'] for t in tools} == {t.__name__ for t in mcp_server.TOOLS}
        assert all(t['annotations']['readOnlyHint'] for t in tools)

    def test_read_only_token_cannot_call_the_write_tool(self, asgi_client):
        resp = asgi_client.post('/mcp', headers=MCP_HEADERS, json=_rpc(
            'tools/call', {'name': 'record_monthly_update', 'arguments': {'month': '2026-01'}}))
        result = resp.json()['result']
        assert result['isError']
        assert 'Unknown tool' in result['content'][0]['text']

    def test_write_token_gets_and_can_call_the_write_tool(self, asgi_client):
        headers = {**MCP_HEADERS, 'Authorization': f'Bearer {WRITE_TOKEN}'}
        tools = asgi_client.post('/mcp', json=_rpc('tools/list'), headers=headers).json()['result']['tools']
        write_tool = next(t for t in tools if t['name'] == 'record_monthly_update')
        assert write_tool['annotations']['readOnlyHint'] is False
        result = asgi_client.post('/mcp', headers=headers, json=_rpc(
            'tools/call', {'name': 'record_monthly_update', 'arguments': {'month': '2026-01', 'dry_run': True}},
        )).json()['result']
        assert not result['isError']
        assert '"dry_run": true' in result['content'][0]['text']

    def test_calls_a_tool(self, asgi_client):
        resp = asgi_client.post('/mcp', headers=MCP_HEADERS, json=_rpc(
            'tools/call', {'name': 'get_net_worth_history', 'arguments': {}}))
        result = resp.json()['result']
        assert not result['isError']
        assert 'net_worth_cagr_pct' in result['content'][0]['text']

    def test_bad_input_comes_back_as_tool_error(self, asgi_client):
        resp = asgi_client.post('/mcp', headers=MCP_HEADERS, json=_rpc(
            'tools/call', {'name': 'get_account_history', 'arguments': {'account_id': 999}}))
        result = resp.json()['result']
        assert result['isError']
        assert 'No account 999' in result['content'][0]['text']


class TestLazyMcpLoading:
    @pytest.fixture
    def build_calls(self, monkeypatch):
        calls = []
        real_build = mcp_http._build_mcp_servers

        def counting_build(flask_app):
            calls.append(flask_app)
            return real_build(flask_app)

        monkeypatch.setattr(mcp_http, '_build_mcp_servers', counting_build)
        return calls

    def test_builds_once_on_first_authorized_mcp_request(self, asgi_client, build_calls):
        asgi_client.get('/login')
        asgi_client.post('/mcp', json=_rpc('tools/list'))
        assert build_calls == []

        for headers in (MCP_HEADERS, {**MCP_HEADERS, 'Authorization': f'Bearer {WRITE_TOKEN}'}):
            assert asgi_client.post('/mcp', json=_rpc('tools/list'), headers=headers).status_code == 200
        assert len(build_calls) == 1

    def test_failed_load_fails_mcp_requests_but_not_the_site(self, app, asgi_client, monkeypatch):
        def broken_build(flask_app):
            raise ImportError('no mcp')

        monkeypatch.setattr(mcp_http, '_build_mcp_servers', broken_build)
        with TestClient(create_asgi_app(app), raise_server_exceptions=False) as client:
            assert client.post('/mcp', json=_rpc('tools/list'), headers=MCP_HEADERS).status_code == 500
            assert client.get('/login').status_code == 200

    def test_mcp_request_without_lifespan_raises(self, app, asgi_client):
        client = TestClient(create_asgi_app(app))  # not entered as a context manager: no lifespan
        with pytest.raises(RuntimeError, match='lifespan'):
            client.post('/mcp', json=_rpc('tools/list'), headers=MCP_HEADERS)

    def test_startup_does_not_import_heavy_libraries(self):
        # A fresh interpreter: this test process has already imported all of them.
        script = (
            'import sys; from app import create_app; from app.mcp_http import create_asgi_app; '
            'create_asgi_app(create_app()); '
            "print(sorted(m for m in ('mcp', 'anthropic', 'pandas', 'yfinance', 'pdfplumber') if m in sys.modules))"
        )
        result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True,
                                cwd=Path(__file__).resolve().parent.parent, check=True)
        assert result.stdout.strip() == '[]'
