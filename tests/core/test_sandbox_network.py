"""shell_sandbox.network as a list of domains: the proxy, the bridge, each backend."""

import http.server
import socket
import threading
from pathlib import Path

import pytest

from joshu.core import net_bridge
from joshu.core.net_proxy import DomainProxy, host_allowed
from joshu.core.sandbox import (
    BRIDGE_PORT,
    NET_BRIDGE,
    NET_DIR,
    BubblewrapSandbox,
    SandboxSettings,
    SeatbeltSandbox,
)


@pytest.mark.parametrize(
    "host, allowed",
    [
        ("github.com", True),
        ("GitHub.com", True),
        ("api.github.com", False),
        ("files.pypi.org", True),
        ("pypi.org", False),
        ("evil.com", False),
        ("github.com.evil.com", False),
        ("", False),
    ],
)
def test_host_patterns(host, allowed):
    assert host_allowed(host, ["github.com", "*.pypi.org"]) is allowed


def test_settings_accept_a_list_a_string_or_a_bool():
    listed = SandboxSettings.from_config({"mode": "auto", "network": ["github.com", "*.npmjs.org"]})
    assert listed.network is False and listed.allowed_domains == ["github.com", "*.npmjs.org"]

    text = SandboxSettings.from_config({"mode": "auto", "network": "github.com, pypi.org"})
    assert text.allowed_domains == ["github.com", "pypi.org"]

    assert SandboxSettings.from_config({"network": True}).network is True
    assert SandboxSettings.from_config({"network": "false"}).allowed_domains == []


@pytest.fixture
def web():
    """A local HTTP server standing in for the internet."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = f"hello from {self.path}".encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()


def through_proxy(port, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(request)
        data = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                return data
            data += chunk


def test_plain_http_to_an_allowed_host_goes_through(web):
    proxy = DomainProxy(["127.0.0.1"]).start()
    try:
        answer = through_proxy(
            proxy.port,
            f"GET http://127.0.0.1:{web}/x?y=1 HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            "Connection: close\r\n\r\n".encode(),
        )
    finally:
        proxy.stop()

    assert b"200" in answer.split(b"\r\n")[0]
    assert answer.endswith(b"hello from /x?y=1")


def test_connect_to_an_allowed_host_tunnels(web):
    proxy = DomainProxy(["127.0.0.1"]).start()
    try:
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=5) as sock:
            sock.sendall(f"CONNECT 127.0.0.1:{web} HTTP/1.1\r\n\r\n".encode())
            assert b"200" in sock.recv(1024)
            sock.sendall(b"GET /tunnel HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            data = b""
            while chunk := sock.recv(65536):
                data += chunk
    finally:
        proxy.stop()

    assert data.endswith(b"hello from /tunnel")


def test_other_hosts_get_403_and_are_recorded(web):
    proxy = DomainProxy(["github.com"]).start()
    try:
        connect = through_proxy(proxy.port, f"CONNECT 127.0.0.1:{web} HTTP/1.1\r\n\r\n".encode())
        plain = through_proxy(
            proxy.port, f"GET http://127.0.0.1:{web}/ HTTP/1.1\r\nHost: x\r\n\r\n".encode()
        )
    finally:
        proxy.stop()

    assert b"403" in connect.split(b"\r\n")[0] and b"403" in plain.split(b"\r\n")[0]
    assert b"shell_sandbox.network" in connect
    assert proxy.blocked == {"127.0.0.1"}


def test_the_bridge_forwards_a_port_to_the_proxy(web):
    proxy = DomainProxy(["127.0.0.1"]).start()
    listener = net_bridge.start(0, f"tcp:127.0.0.1:{proxy.port}")
    try:
        answer = through_proxy(
            listener.getsockname()[1],
            f"GET http://127.0.0.1:{web}/bridged HTTP/1.1\r\nHost: x\r\n"
            "Connection: close\r\n\r\n".encode(),
        )
    finally:
        listener.close()
        proxy.stop()

    assert answer.endswith(b"hello from /bridged")


class FakeProxy:
    port = 40123
    unix_path = "/tmp/joshu-net-abc/proxy.sock"


def test_bubblewrap_keeps_no_network_and_bridges_to_the_proxy_socket(tmp_path, monkeypatch):
    sandbox = BubblewrapSandbox(tmp_path, allowed_domains=["github.com"], hide=[])
    monkeypatch.setattr(sandbox, "proxy", lambda: FakeProxy())

    argv = sandbox.argv("curl https://github.com")

    assert "--unshare-net" in argv
    at = argv.index(NET_DIR)
    assert argv[at - 2] == "--bind" and argv[at - 1].endswith("joshu-net-abc")
    assert argv.index("/tmp") < at  # mounted on top of the /tmp tmpfs
    assert argv[argv.index(NET_BRIDGE) - 2] == "--ro-bind"
    script = argv[-1]
    assert f"{NET_BRIDGE} {BRIDGE_PORT} unix:{NET_DIR}/proxy.sock" in script
    assert f"HTTPS_PROXY=http://127.0.0.1:{BRIDGE_PORT}" in script
    assert script.endswith("curl https://github.com")


def test_seatbelt_allows_only_the_proxy_port(tmp_path, monkeypatch):
    sandbox = SeatbeltSandbox(tmp_path, allowed_domains=["github.com"], hide=[])
    monkeypatch.setattr(sandbox, "proxy", lambda: FakeProxy())

    argv = sandbox.argv("git fetch")

    profile = argv[2]
    assert "(deny network*)" in profile
    assert '(allow network-outbound (remote ip "localhost:40123"))' in profile
    assert "HTTPS_PROXY=http://127.0.0.1:40123" in argv[-1]


def test_without_a_list_nothing_changes(tmp_path):
    sandbox = BubblewrapSandbox(tmp_path, hide=[])

    assert sandbox.proxy() is None
    assert NET_DIR not in sandbox.argv("ls")
    assert "no network access" in sandbox.describe()


def test_describe_names_the_domains(tmp_path):
    sandbox = BubblewrapSandbox(tmp_path, allowed_domains=["github.com", "*.pypi.org"], hide=[])

    assert "network only to github.com, *.pypi.org" in sandbox.describe()


def test_the_bridge_script_uses_only_the_standard_library():
    source = Path(net_bridge.__file__).read_text(encoding="utf-8")
    imports = {
        line.split()[1] for line in source.splitlines() if line.startswith(("import ", "from "))
    }
    assert imports <= {"os", "socket", "sys", "threading"}
