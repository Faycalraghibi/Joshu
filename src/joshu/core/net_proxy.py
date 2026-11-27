"""
The sandbox's network gate: an HTTP proxy that only reaches listed domains.

With `shell_sandbox.network` set to a list of domains, sandboxed commands
get no network of their own; HTTP_PROXY / HTTPS_PROXY point them at this
proxy, which runs in the Joshu process and lets through:

- CONNECT host:port (HTTPS and other TLS) when the host is allowed
- plain HTTP requests (absolute URLs) when the host is allowed

Everything else gets 403. Patterns: `example.com` (that host),
`*.example.com` (its subdomains), `*` (any). Hosts are compared in lower
case; an IP address must be listed as it is.

It listens on 127.0.0.1 (seatbelt) and, where the system has them, on a
Unix socket that is mounted into bubblewrap / Docker sandboxes (see
joshu.core.net_bridge).
"""

from __future__ import annotations

import fnmatch
import logging
import os
import socket
import socketserver
import tempfile
import threading
from pathlib import Path
from typing import List, Optional, Set, Tuple
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT = 15
MAX_HEADER = 65536


def host_allowed(host: str, patterns: List[str]) -> bool:
    host = host.strip().lower().rstrip(".").strip("[]")
    if not host:
        return False
    for pattern in patterns:
        pattern = pattern.strip().lower().rstrip(".")
        if pattern == "*" or host == pattern:
            return True
        if pattern.startswith("*.") and fnmatch.fnmatchcase(host, pattern):
            return True
    return False


def _split_host_port(text: str, default_port: int) -> Tuple[str, int]:
    if text.startswith("["):  # [ipv6]:port
        host, _, rest = text[1:].partition("]")
        port = rest.lstrip(":")
        return host, int(port) if port else default_port
    host, sep, port = text.rpartition(":")
    if not sep or not port.isdigit():
        return text, default_port
    return host, int(port)


def _pipe(source: socket.socket, sink: socket.socket) -> None:
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            sink.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (source, sink):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _relay(a: socket.socket, b: socket.socket) -> None:
    other = threading.Thread(target=_pipe, args=(b, a), daemon=True)
    other.start()
    _pipe(a, b)
    other.join()


class DomainProxy:
    """The proxy; start() once, the sandbox reads port / unix_path."""

    def __init__(self, allowed: List[str]) -> None:
        self.allowed = [a for a in (str(x).strip() for x in allowed) if a]
        self.port = 0
        self.unix_path: Optional[str] = None
        self.blocked: Set[str] = set()
        self._servers: list = []
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return bool(self._servers)

    def start(self) -> "DomainProxy":
        with self._lock:
            if self._servers:
                return self
            proxy = self

            class Handler(socketserver.BaseRequestHandler):
                def handle(self) -> None:
                    proxy._handle(self.request)

            tcp = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
            tcp.daemon_threads = True
            self.port = tcp.server_address[1]
            self._serve(tcp)
            if hasattr(socket, "AF_UNIX") and os.name != "nt":
                folder = tempfile.mkdtemp(prefix="joshu-net-")
                path = str(Path(folder) / "proxy.sock")
                unix = socketserver.ThreadingUnixStreamServer(path, Handler)  # type: ignore[attr-defined]
                unix.daemon_threads = True
                os.chmod(path, 0o600)
                self.unix_path = path
                self._serve(unix)
            return self

    def _serve(self, server: socketserver.BaseServer) -> None:
        self._servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        with self._lock:
            for server in self._servers:
                server.shutdown()
                server.server_close()
            self._servers = []
            if self.unix_path:
                try:
                    os.unlink(self.unix_path)
                    os.rmdir(os.path.dirname(self.unix_path))
                except OSError:
                    pass
                self.unix_path = None

    # ------------------------------------------------------------ requests

    def _refuse(self, client: socket.socket, host: str) -> None:
        self.blocked.add(host)
        body = (f"Blocked by the Joshu sandbox: {host} is not in shell_sandbox.network.\n").encode()
        client.sendall(
            b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nConnection: close\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )

    def _handle(self, client: socket.socket) -> None:
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = client.recv(4096)
                if not chunk:
                    return
                head += chunk
                if len(head) > MAX_HEADER:
                    client.sendall(b"HTTP/1.1 431 Request Header Fields Too Large\r\n\r\n")
                    return
            header, _, rest = head.partition(b"\r\n\r\n")
            lines = header.decode("latin-1").split("\r\n")
            method, target, version = (lines[0].split(" ") + ["", "", ""])[:3]
            if method.upper() == "CONNECT":
                host, port = _split_host_port(target, 443)
                if not host_allowed(host, self.allowed):
                    self._refuse(client, host)
                    return
                upstream = socket.create_connection((host, port), timeout=CONNECT_TIMEOUT)
                upstream.settimeout(None)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
                _relay(client, upstream)
                return
            url = urlsplit(target)
            if url.scheme != "http" or not url.hostname:
                client.sendall(
                    b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n"
                    b"Only CONNECT and absolute http:// URLs go through this proxy.\n"
                )
                return
            host = url.hostname
            if not host_allowed(host, self.allowed):
                self._refuse(client, host)
                return
            upstream = socket.create_connection((host, url.port or 80), timeout=CONNECT_TIMEOUT)
            upstream.settimeout(None)
            path = url.path or "/"
            if url.query:
                path += "?" + url.query
            kept = [
                line
                for line in lines[1:]
                if not line.lower().startswith(("proxy-connection:", "proxy-authorization:"))
            ]
            request = "\r\n".join([f"{method} {path} {version}", *kept]) + "\r\n\r\n"
            upstream.sendall(request.encode("latin-1") + rest)
            _relay(client, upstream)
        except OSError as e:
            logger.debug(f"Sandbox proxy: {e}")
            try:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
        finally:
            try:
                client.close()
            except OSError:
                pass
