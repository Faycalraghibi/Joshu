"""
Forward a local TCP port to the Joshu network proxy (standalone script).

Runs inside the shell sandbox, where there is no network but loopback:

    python3 -I net_bridge.py PORT unix:/path/to/proxy.sock
    python3 -I net_bridge.py PORT tcp:HOST:PORT

It returns once it listens on 127.0.0.1:PORT and keeps forwarding in the
background (it ends with the sandbox). Only the standard library: it runs
with whatever Python the sandbox has, isolated (-I).
"""

import os
import socket
import sys
import threading


def _target_socket(target: str) -> socket.socket:
    kind, _, rest = target.partition(":")
    if kind == "unix":
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined]
        sock.connect(rest)
        return sock
    host, _, port = rest.rpartition(":")
    return socket.create_connection((host, int(port)))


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


def _serve(listener: socket.socket, target: str) -> None:
    while True:
        try:
            client, _ = listener.accept()
        except OSError:
            return
        try:
            upstream = _target_socket(target)
        except OSError:
            client.close()
            continue
        for a, b in ((client, upstream), (upstream, client)):
            threading.Thread(target=_pipe, args=(a, b), daemon=True).start()


def start(port: int, target: str) -> socket.socket:
    """Listen on 127.0.0.1:port and forward in a background thread (tests, Windows)."""
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", port))
    listener.listen(64)
    threading.Thread(target=_serve, args=(listener, target), daemon=True).start()
    return listener


def main(argv: list) -> int:
    port, target = int(argv[1]), argv[2]
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", port))
    listener.listen(64)
    # Listening: let the shell go on, keep forwarding in a child process
    if hasattr(os, "fork") and os.fork() != 0:
        return 0
    if hasattr(os, "setsid"):
        os.setsid()
    _serve(listener, target)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
