"""OAuth for remote MCP servers: discovery, registration, PKCE login, refresh, transport."""

import asyncio
import base64
import hashlib
import json
import time
import urllib.request
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from joshu.mcp import oauth
from joshu.mcp.exceptions import MCPConnectionError
from joshu.mcp.schemas import MCPServerConfig
from joshu.mcp.transports.http import HTTPTransport

MCP_URL = "https://mcp.example.com/mcp"
AUTH = "https://auth.example.com"


class AuthServer:
    """Protected resource metadata, authorization server metadata, registration, tokens."""

    def __init__(self, with_metadata=True):
        self.with_metadata = with_metadata
        self.token_forms = []
        self.registered = []
        self.challenge = None
        self.issued = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://mcp.example.com/.well-known/oauth-protected-resource/mcp":
            if not self.with_metadata:
                return httpx.Response(404)
            return httpx.Response(200, json={"resource": MCP_URL, "authorization_servers": [AUTH]})
        if url == f"{AUTH}/.well-known/oauth-authorization-server":
            return httpx.Response(
                200,
                json={
                    "issuer": AUTH,
                    "authorization_endpoint": f"{AUTH}/authorize",
                    "token_endpoint": f"{AUTH}/token",
                    "registration_endpoint": f"{AUTH}/register",
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if url.endswith("/register"):
            self.registered.append(json.loads(request.content))
            return httpx.Response(201, json={"client_id": "client-1"})
        if url.endswith("/token"):
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.token_forms.append(form)
            if form["grant_type"] == "authorization_code":
                digest = hashlib.sha256(form["code_verifier"].encode()).digest()
                expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
                if form["code"] != "the-code" or expected != self.challenge:
                    return httpx.Response(400, json={"error": "invalid_grant"})
            self.issued += 1
            return httpx.Response(
                200,
                json={
                    "access_token": f"token-{self.issued}",
                    "refresh_token": "refresh-1",
                    "expires_in": 3600,
                    "token_type": "Bearer",
                },
            )
        return httpx.Response(404)


def browser_for(server, code="the-code", state=None):
    """Pretend to be the user logging in: follow the redirect with a code."""
    seen = {}

    def open_browser(url):
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        seen.update(query)
        server.challenge = query["code_challenge"]
        answer = {"code": code, "state": state or query["state"]}
        urllib.request.urlopen(f"{query['redirect_uri']}?{urlencode(answer)}", timeout=5).read()

    return open_browser, seen


def test_login_discovers_registers_and_exchanges_with_pkce():
    server = AuthServer()
    browser, seen = browser_for(server)
    http = httpx.Client(transport=httpx.MockTransport(server))

    data = oauth.login(
        "remote", MCP_URL, 'Bearer resource_metadata="x"', open_browser=browser, http=http
    )

    assert data["access_token"] == "token-1"
    assert seen["code_challenge_method"] == "S256"
    assert seen["resource"] == MCP_URL
    assert seen["client_id"] == "client-1"
    assert seen["redirect_uri"].startswith("http://127.0.0.1:")
    assert server.registered[0]["redirect_uris"] == [seen["redirect_uri"]]
    assert server.token_forms[0]["resource"] == MCP_URL
    assert oauth.load_auth("remote")["refresh_token"] == "refresh-1"
    assert oauth.auth_status("remote") == "logged in"


def test_a_wrong_state_is_refused():
    server = AuthServer()
    browser, _ = browser_for(server, state="forged")
    http = httpx.Client(transport=httpx.MockTransport(server))

    with pytest.raises(oauth.OAuthError, match="state"):
        oauth.login("remote", MCP_URL, open_browser=browser, http=http)
    assert oauth.load_auth("remote") == {}


def test_a_configured_client_id_skips_registration():
    server = AuthServer()
    browser, seen = browser_for(server)
    http = httpx.Client(transport=httpx.MockTransport(server))

    oauth.login("remote", MCP_URL, client_id="mine", open_browser=browser, http=http)

    assert server.registered == []
    assert seen["client_id"] == "mine"


def test_servers_without_metadata_use_the_default_endpoints():
    meta = oauth.discover(
        httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(404))), MCP_URL
    )

    assert meta.authorization_endpoint == "https://mcp.example.com/authorize"
    assert meta.token_endpoint == "https://mcp.example.com/token"


def test_an_expired_token_is_refreshed():
    server = AuthServer()
    oauth.save_auth(
        "remote",
        {
            "access_token": "old",
            "refresh_token": "refresh-1",
            "expires_at": time.time() - 10,
            "token_endpoint": f"{AUTH}/token",
            "client_id": "client-1",
            "server_url": MCP_URL,
        },
    )

    token = oauth.access_token(
        "remote", MCP_URL, http=httpx.Client(transport=httpx.MockTransport(server))
    )

    assert token == "token-1"
    assert server.token_forms[0]["grant_type"] == "refresh_token"
    assert oauth.load_auth("remote")["access_token"] == "token-1"


def test_tokens_for_another_url_are_not_sent():
    oauth.save_auth("remote", {"access_token": "t", "server_url": "https://other.example.com"})

    assert oauth.access_token("remote", MCP_URL) is None


def test_logout_removes_the_tokens():
    oauth.save_auth("remote", {"access_token": "t"})

    assert oauth.logout("remote")
    assert oauth.auth_status("remote") == ""


class McpServer:
    def __init__(self, token="good"):
        self.token = token
        self.auth_headers = []

    def __call__(self, request):
        self.auth_headers.append(request.headers.get("authorization"))
        if request.headers.get("authorization") != f"Bearer {self.token}":
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Bearer resource_metadata="https://mcp.example.com/.well-known/oauth-protected-resource/mcp"'
                },
            )
        body = json.loads(request.content)
        if "id" not in body:
            return httpx.Response(202)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"protocolVersion": "2025-06-18", "capabilities": {}},
            },
        )


def test_the_transport_sends_the_saved_token():
    oauth.save_auth("remote", {"access_token": "good", "server_url": MCP_URL})
    server = McpServer()
    transport = HTTPTransport(
        MCPServerConfig.from_dict("remote", {"url": MCP_URL}), httpx.MockTransport(server)
    )

    assert asyncio.run(transport.connect())
    assert server.auth_headers[0] == "Bearer good"


def test_a_401_says_how_to_log_in():
    server = McpServer()
    transport = HTTPTransport(
        MCPServerConfig.from_dict("remote", {"url": MCP_URL}), httpx.MockTransport(server)
    )

    with pytest.raises(MCPConnectionError, match="joshu mcp login remote"):
        asyncio.run(transport.connect())
    assert transport.auth_challenge.startswith("Bearer")


def test_a_configured_authorization_header_wins():
    oauth.save_auth("remote", {"access_token": "saved", "server_url": MCP_URL})
    server = McpServer(token="configured")
    config = MCPServerConfig.from_dict(
        "remote", {"url": MCP_URL, "headers": {"Authorization": "Bearer configured"}}
    )

    assert asyncio.run(HTTPTransport(config, httpx.MockTransport(server)).connect())


def test_oauth_settings_are_read_from_the_config():
    config = MCPServerConfig.from_dict(
        "remote", {"url": MCP_URL, "oauth": {"client_id": "abc", "scopes": "read write"}}
    )

    assert config.oauth == {"client_id": "abc", "scopes": "read write"}
    assert config.to_dict()["oauth"] == {"client_id": "abc", "scopes": "read write"}


def test_cli_login_uses_the_server_config(monkeypatch):
    from typer.testing import CliRunner

    from joshu.mcp.registry import get_mcp_registry
    from joshu.ui.cli import app
    from joshu.ui.cli_handlers import mcp_handler

    calls = {}
    monkeypatch.setattr(mcp_handler, "load_mcp_servers_from_config", lambda: None)
    monkeypatch.setattr(mcp_handler, "_auth_challenge", lambda url: "Bearer")
    registry = get_mcp_registry()
    registry.add_server(
        MCPServerConfig.from_dict("remote", {"url": MCP_URL, "oauth": {"client_id": "abc"}})
    )

    def fake_login(name, url, challenge, **kwargs):
        calls.update(name=name, url=url, challenge=challenge, **kwargs)
        return {}

    monkeypatch.setattr(oauth, "login", fake_login)
    try:
        result = CliRunner().invoke(app, ["mcp", "login", "remote", "--no-browser"])
    finally:
        registry.remove_server("remote")

    assert result.exit_code == 0, result.output
    assert calls["url"] == MCP_URL and calls["client_id"] == "abc"
    assert "Logged in to remote" in result.output
