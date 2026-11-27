"""
OAuth for remote MCP servers (MCP authorization, protocol 2025-06-18).

A server that needs a login answers 401 with a WWW-Authenticate header.
`joshu mcp login <server>` then:

1. finds the authorization server: the protected resource metadata
   (RFC 9728, from the header's resource_metadata or
   /.well-known/oauth-protected-resource), then the authorization server's
   metadata (RFC 8414 or OpenID discovery; /authorize, /token and /register
   on the server's origin when there is none)
2. registers Joshu as a client (RFC 7591) unless `oauth.client_id` is set
3. opens the browser on the authorization URL (code flow with PKCE S256 and
   the `resource` parameter, RFC 8707) and waits for the redirect on a local
   port (127.0.0.1)
4. exchanges the code for tokens

Tokens are saved in ~/.joshu/mcp-auth/<server>.json (readable only by the
owner where the system allows it), sent as `Authorization: Bearer`, and
refreshed with the refresh token when they expire.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, Optional
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx

from joshu import __version__

logger = logging.getLogger(__name__)

LOGIN_TIMEOUT = 300
HTTP_TIMEOUT = 30
EXPIRY_MARGIN = 60  # refresh a token this many seconds before it expires


class OAuthError(RuntimeError):
    """Discovery, registration, login or refresh failed."""


# --------------------------------------------------------------------- store


def _safe_name(server: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", server) or "server"


def auth_path(server: str) -> Path:
    from joshu.core.paths import joshu_home

    return joshu_home() / "mcp-auth" / f"{_safe_name(server)}.json"


def load_auth(server: str) -> Dict[str, Any]:
    path = auth_path(server)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_auth(server: str, data: Dict[str, Any]) -> Path:
    path = auth_path(server)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def logout(server: str) -> bool:
    path = auth_path(server)
    if path.is_file():
        path.unlink()
        return True
    return False


def auth_status(server: str) -> str:
    """'logged in', 'expired' (refreshable or not) or '' when there are no tokens."""
    data = load_auth(server)
    if not data.get("access_token"):
        return ""
    expires = float(data.get("expires_at") or 0)
    if expires and expires < time.time():
        return "expired, will refresh" if data.get("refresh_token") else "expired"
    return "logged in"


# ----------------------------------------------------------------- discovery


@dataclass
class ServerMetadata:
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: Optional[str]
    scopes: str = ""


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _well_known(url: str, name: str) -> list:
    """RFC 8414 / 9728 locations: with the path appended, then at the root."""
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    urls = []
    if path:
        urls.append(f"{_origin(url)}/.well-known/{name}{path}")
    urls.append(f"{_origin(url)}/.well-known/{name}")
    return urls


def header_parameter(header: str, name: str) -> str:
    """A parameter of a WWW-Authenticate header (resource_metadata, scope)."""
    match = re.search(rf'{name}\s*=\s*"([^"]*)"|{name}\s*=\s*([^\s,]+)', header or "")
    return (match.group(1) or match.group(2)) if match else ""


def _get_json(client: httpx.Client, url: str) -> Optional[Dict[str, Any]]:
    try:
        response = client.get(url, headers={"MCP-Protocol-Version": "2025-06-18"})
    except (httpx.HTTPError, ValueError) as e:
        logger.debug(f"{url}: {e}")
        return None
    if response.status_code != 200:
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def discover(client: httpx.Client, server_url: str, www_authenticate: str = "") -> ServerMetadata:
    """The authorization server's endpoints for an MCP server."""
    resource_meta = None
    hinted = header_parameter(www_authenticate, "resource_metadata")
    hinted = urljoin(server_url, hinted) if hinted else ""
    for url in ([hinted] if hinted else []) + _well_known(server_url, "oauth-protected-resource"):
        resource_meta = _get_json(client, url)
        if resource_meta:
            break
    issuer = _origin(server_url)
    scopes = header_parameter(www_authenticate, "scope")
    if resource_meta:
        servers = resource_meta.get("authorization_servers") or []
        if servers:
            issuer = str(servers[0]).rstrip("/")
        if not scopes and resource_meta.get("scopes_supported"):
            scopes = " ".join(resource_meta["scopes_supported"])

    meta = None
    for url in _well_known(issuer, "oauth-authorization-server") + _well_known(
        issuer, "openid-configuration"
    ):
        meta = _get_json(client, url)
        if meta:
            break
    if meta:
        if "code" not in (meta.get("response_types_supported") or ["code"]):
            raise OAuthError(f"{issuer} doesn't support the authorization code flow")
        methods = meta.get("code_challenge_methods_supported")
        if methods is not None and "S256" not in methods:
            raise OAuthError(f"{issuer} doesn't support PKCE with S256")
        try:
            return ServerMetadata(
                authorization_endpoint=meta["authorization_endpoint"],
                token_endpoint=meta["token_endpoint"],
                registration_endpoint=meta.get("registration_endpoint"),
                scopes=scopes,
            )
        except KeyError as e:
            raise OAuthError(f"{issuer}'s metadata has no {e}")
    # Servers without metadata: the default endpoints on the origin
    base = _origin(issuer)
    return ServerMetadata(f"{base}/authorize", f"{base}/token", f"{base}/register", scopes)


def register_client(
    client: httpx.Client, meta: ServerMetadata, redirect_uri: str
) -> Dict[str, Any]:
    """Dynamic client registration; the client_id (and secret, if any)."""
    if not meta.registration_endpoint:
        raise OAuthError(
            "The server doesn't offer client registration: set oauth.client_id "
            "in the server's configuration"
        )
    response = client.post(
        meta.registration_endpoint,
        json={
            "client_name": "Joshu",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "software_version": __version__,
        },
    )
    if response.status_code not in (200, 201):
        raise OAuthError(
            f"Client registration failed: {response.status_code} {response.text[:200]}"
        )
    data = response.json()
    if not data.get("client_id"):
        raise OAuthError("Client registration returned no client_id")
    return {k: data[k] for k in ("client_id", "client_secret") if data.get(k)}


# --------------------------------------------------------------------- login


def pkce_pair() -> tuple:
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class _Callback(BaseHTTPRequestHandler):
    result: Dict[str, str] = {}
    done: threading.Event

    def do_GET(self) -> None:  # noqa: N802 (http.server's name)
        query = parse_qs(urlsplit(self.path).query)
        if "code" not in query and "error" not in query:
            self.send_response(404)
            self.end_headers()
            return
        type(self).result = {k: v[0] for k, v in query.items()}
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        message = "Login failed" if "error" in query else "Logged in"
        self.wfile.write(
            f"<html><body><h3>{message}. You can close this tab and go back to Joshu."
            "</h3></body></html>".encode("utf-8")
        )
        type(self).done.set()

    def log_message(self, format: str, *args: Any) -> None:
        return


def _token_request(
    client: httpx.Client, meta_token_endpoint: str, form: Dict[str, str]
) -> Dict[str, Any]:
    response = client.post(meta_token_endpoint, data=form, headers={"Accept": "application/json"})
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code != 200 or not data.get("access_token"):
        detail = data.get("error_description") or data.get("error") or response.text[:200]
        raise OAuthError(f"Token request failed ({response.status_code}): {detail}")
    return data


def _with_expiry(tokens: Dict[str, Any]) -> Dict[str, Any]:
    out = {
        k: tokens[k]
        for k in ("access_token", "refresh_token", "token_type", "scope")
        if k in tokens
    }
    if tokens.get("expires_in"):
        out["expires_at"] = time.time() + float(tokens["expires_in"])
    return out


def login(
    server: str,
    server_url: str,
    www_authenticate: str = "",
    client_id: str = "",
    scopes: str = "",
    open_browser: Callable[[str], Any] = webbrowser.open,
    http: Optional[httpx.Client] = None,
    timeout: float = LOGIN_TIMEOUT,
    on_url: Callable[[str], Any] = lambda url: None,
) -> Dict[str, Any]:
    """The whole login; saves and returns the stored data."""
    client = http or httpx.Client(timeout=HTTP_TIMEOUT, follow_redirects=True)
    handler = type("Callback", (_Callback,), {"result": {}, "done": threading.Event()})
    httpd = HTTPServer(("127.0.0.1", 0), handler)
    redirect_uri = f"http://127.0.0.1:{httpd.server_port}/callback"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        meta = discover(client, server_url, www_authenticate)
        registration = {"client_id": client_id} if client_id else None
        if registration is None:
            registration = register_client(client, meta, redirect_uri)
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(24)
        params = {
            "response_type": "code",
            "client_id": registration["client_id"],
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "resource": server_url,
        }
        scope = scopes or meta.scopes
        if scope:
            params["scope"] = scope
        separator = "&" if "?" in meta.authorization_endpoint else "?"
        url = f"{meta.authorization_endpoint}{separator}{urlencode(params)}"
        on_url(url)
        open_browser(url)
        if not handler.done.wait(timeout):
            raise OAuthError("Timed out waiting for the browser login")
        result = handler.result
        if "error" in result:
            raise OAuthError(f"Login refused: {result.get('error_description') or result['error']}")
        if result.get("state") != state:
            raise OAuthError("Login answer had the wrong state (possible forgery); try again")
        form = {
            "grant_type": "authorization_code",
            "code": result["code"],
            "redirect_uri": redirect_uri,
            "client_id": registration["client_id"],
            "code_verifier": verifier,
            "resource": server_url,
        }
        if registration.get("client_secret"):
            form["client_secret"] = registration["client_secret"]
        tokens = _token_request(client, meta.token_endpoint, form)
    finally:
        httpd.shutdown()
        httpd.server_close()
        if http is None:
            client.close()
    data = {
        **_with_expiry(tokens),
        "server_url": server_url,
        "token_endpoint": meta.token_endpoint,
        **registration,
    }
    save_auth(server, data)
    return data


def access_token(
    server: str, server_url: str, http: Optional[httpx.Client] = None
) -> Optional[str]:
    """
    The saved access token for a server, refreshed first when it has expired;
    None when there is none (or it can't be refreshed).
    """
    data = load_auth(server)
    token = data.get("access_token")
    if not token or (data.get("server_url") and data["server_url"] != server_url):
        return None
    expires = float(data.get("expires_at") or 0)
    if not expires or expires - EXPIRY_MARGIN > time.time():
        return str(token)
    return refresh(server, http)


def refresh(server: str, http: Optional[httpx.Client] = None) -> Optional[str]:
    """Use the refresh token; the new access token, or None (login needed)."""
    data = load_auth(server)
    if not data.get("refresh_token") or not data.get("token_endpoint"):
        return None
    client = http or httpx.Client(timeout=HTTP_TIMEOUT)
    try:
        form = {
            "grant_type": "refresh_token",
            "refresh_token": data["refresh_token"],
            "client_id": data.get("client_id", ""),
        }
        if data.get("server_url"):
            form["resource"] = data["server_url"]
        if data.get("client_secret"):
            form["client_secret"] = data["client_secret"]
        tokens = _token_request(client, data["token_endpoint"], form)
    except (OAuthError, httpx.HTTPError) as e:
        logger.warning(f"{server}: token refresh failed: {e}")
        return None
    finally:
        if http is None:
            client.close()
    data.update(_with_expiry(tokens))
    if "refresh_token" not in tokens:
        data["refresh_token"] = load_auth(server).get("refresh_token")
    save_auth(server, data)
    return str(data["access_token"])
