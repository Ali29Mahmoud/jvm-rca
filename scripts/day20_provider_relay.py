#!/usr/bin/env python3
"""Allow-listed HTTPS CONNECT relay for local Kind benchmark provider egress."""

from __future__ import annotations

import argparse
import select
import socket
import socketserver

ALLOWED_HOSTS = frozenset({"generativelanguage.googleapis.com", "openrouter.ai"})
MAX_REQUEST_HEADER_BYTES = 8192


def parse_allowed_connect(request_line: bytes) -> tuple[str, int] | None:
    try:
        method, target, version = request_line.decode("ascii").split()
    except (UnicodeDecodeError, ValueError):
        return None
    if method != "CONNECT" or version not in {"HTTP/1.0", "HTTP/1.1"}:
        return None
    host, separator, port = target.rpartition(":")
    if separator != ":" or port != "443" or host.lower() not in ALLOWED_HOSTS:
        return None
    return host.lower(), 443


class ConnectHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.request.settimeout(10)
        header = bytearray()
        while b"\r\n\r\n" not in header and len(header) < MAX_REQUEST_HEADER_BYTES:
            part = self.request.recv(1024)
            if not part:
                return
            header.extend(part)

        if b"\r\n\r\n" not in header:
            self.request.sendall(b"HTTP/1.1 431 Request Header Fields Too Large\r\nConnection: close\r\n\r\n")
            return

        request_line = bytes(header).split(b"\r\n", 1)[0]
        target = parse_allowed_connect(request_line)
        if target is None:
            self.request.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            return

        try:
            upstream = socket.create_connection(target, timeout=15)
        except OSError:
            self.request.sendall(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
            return

        self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        self.request.settimeout(None)
        upstream.settimeout(None)
        try:
            while True:
                readable, _, exceptional = select.select(
                    [self.request, upstream], [], [self.request, upstream]
                )
                if exceptional:
                    return
                for source in readable:
                    chunk = source.recv(65536)
                    if not chunk:
                        return
                    destination = upstream if source is self.request else self.request
                    destination.sendall(chunk)
        except OSError:
            return
        finally:
            upstream.close()


class ThreadedConnectServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="172.18.0.1", help="Kind Docker bridge gateway address")
    parser.add_argument("--port", type=int, default=18401)
    args = parser.parse_args()
    with ThreadedConnectServer((args.bind, args.port), ConnectHandler) as server:
        print(f"Allow-listed provider relay listening on {args.bind}:{args.port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
