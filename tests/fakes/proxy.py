"""A tiny SOCKS4/SOCKS5/HTTP proxy that records where clients want to go.

It runs in its own thread, so even a client that blocks the event loop
during its handshake (PySocks inside Pyrogram) can be tested. By default it
refuses every destination after recording it; ``upstream`` forwards all
connections to one local address instead.
"""

import base64
import select
import socket
import socketserver
import struct
import threading
from typing import List, Optional, Tuple


class _Handler(socketserver.BaseRequestHandler):
    def _read(self, count: int) -> bytes:
        data = b""
        while len(data) < count:
            chunk = self.request.recv(count - len(data))
            if not chunk:
                raise ConnectionError("client went away")
            data += chunk
        return data

    def _read_until(self, end: bytes) -> bytes:
        data = b""
        while not data.endswith(end):
            data += self._read(1)
        return data

    def handle(self) -> None:
        self.request.settimeout(5)
        try:
            first = self._read(1)
            if first == b"\x05":
                self._socks5()
            elif first == b"\x04":
                self._socks4()
            else:
                self._http(first)
        except (ConnectionError, OSError):
            pass

    def _socks5(self) -> None:
        proxy: "FakeProxy" = self.server.owner  # type: ignore[attr-defined]
        methods = self._read(self._read(1)[0])
        if proxy.auth:
            if 2 not in methods:
                self.request.sendall(b"\x05\xff")
                return
            self.request.sendall(b"\x05\x02")
            self._read(1)
            user = self._read(self._read(1)[0]).decode()
            password = self._read(self._read(1)[0]).decode()
            if (user, password) != proxy.auth:
                self.request.sendall(b"\x01\x01")
                return
            self.request.sendall(b"\x01\x00")
        else:
            self.request.sendall(b"\x05\x00")
        _, _, _, kind = self._read(4)
        if kind == 1:
            host = socket.inet_ntoa(self._read(4))
        elif kind == 4:
            host = socket.inet_ntop(socket.AF_INET6, self._read(16))
        else:
            host = self._read(self._read(1)[0]).decode()
        port = struct.unpack(">H", self._read(2))[0]
        reply = b"\x00\x01\x00\x00\x00\x00\x00\x00"
        self._serve(
            "socks5",
            host,
            port,
            ok=b"\x05\x00" + reply,
            no=b"\x05\x05" + reply,
        )

    def _socks4(self) -> None:
        self._read(1)
        port = struct.unpack(">H", self._read(2))[0]
        address = self._read(4)
        self._read_until(b"\x00")
        if address[:3] == b"\x00\x00\x00" and address[3]:
            host = self._read_until(b"\x00")[:-1].decode()
        else:
            host = socket.inet_ntoa(address)
        self._serve(
            "socks4",
            host,
            port,
            ok=b"\x00\x5a" + b"\x00" * 6,
            no=b"\x00\x5b" + b"\x00" * 6,
        )

    def _http(self, first: bytes) -> None:
        proxy: "FakeProxy" = self.server.owner  # type: ignore[attr-defined]
        head = first + self._read_until(b"\r\n\r\n")
        lines = head.decode().split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        headers = dict(line.split(": ", 1) for line in lines[1:] if ": " in line)
        if proxy.auth:
            expected = base64.b64encode(":".join(proxy.auth).encode()).decode()
            given = {k.lower(): v for k, v in headers.items()}
            scheme, _, token = given.get("proxy-authorization", "").partition(" ")
            if (scheme.lower(), token) != ("basic", expected):
                self.request.sendall(
                    b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                    b"Content-Length: 0\r\n\r\n"
                )
                return
        refused = b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n"
        if method == "CONNECT":
            host, _, port = target.rpartition(":")
            self._serve(
                "connect",
                host.strip("[]"),
                int(port),
                ok=b"HTTP/1.1 200 Connection established\r\n\r\n",
                no=refused,
            )
        else:
            authority = target.split("//", 1)[1].split("/", 1)[0]
            host, _, port = authority.partition(":")
            self._serve("http", host, int(port or 80), ok=b"", no=refused, replay=head)

    def _serve(
        self,
        kind: str,
        host: str,
        port: int,
        ok: bytes,
        no: bytes,
        replay: bytes = b"",
    ) -> None:
        proxy: "FakeProxy" = self.server.owner  # type: ignore[attr-defined]
        proxy.requests.append((kind, host, port))
        if proxy.upstream is None:
            self.request.sendall(ok if proxy.accept else no)
            return
        with socket.create_connection(proxy.upstream, timeout=5) as upstream:
            self.request.sendall(ok)
            upstream.sendall(replay)
            pair = [self.request, upstream]
            while True:
                ready, _, _ = select.select(pair, [], [], 5)
                if not ready:
                    return
                for source in ready:
                    data = source.recv(65536)
                    if not data:
                        return
                    (upstream if source is self.request else self.request).sendall(data)


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


class FakeProxy:
    def __init__(
        self,
        auth: Optional[Tuple[str, str]] = None,
        accept: bool = False,
        upstream: Optional[Tuple[str, int]] = None,
    ):
        self.auth = auth
        self.accept = accept
        self.upstream = upstream
        self.requests: List[Tuple[str, str, int]] = []

    def __enter__(self) -> "FakeProxy":
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.owner = self  # type: ignore[attr-defined]
        self.port: int = self._server.server_address[1]
        threading.Thread(
            target=self._server.serve_forever, args=(0.05,), daemon=True
        ).start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()
