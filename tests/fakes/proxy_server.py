"""Tiny in-process proxy servers for tests: SOCKS4, SOCKS5 and HTTP CONNECT.

Each one speaks just enough of its protocol, relays to the requested target
(so real traffic can be sent through it), checks credentials when asked to
and records what it was asked to connect to.
"""

import asyncio
import socket
import struct
from typing import List, Optional, Tuple


class FakeProxy:
    def __init__(self, kind: str, auth: Optional[Tuple[str, str]] = None) -> None:
        assert kind in ("socks4", "socks5", "http")
        self.kind, self.auth = kind, auth
        self.requests: List[Tuple[str, int]] = []
        self.auth_failures = 0
        self.server: Optional[asyncio.AbstractServer] = None
        self.port = 0

    async def __aenter__(self) -> "FakeProxy":
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            target = await getattr(self, f"_{self.kind}")(r, w)
            if target is None:
                return
            self.requests.append(target)
            try:
                tr, tw = await asyncio.open_connection(*target)
            except OSError:
                return
            await self._reply_ok(w)
            await asyncio.gather(self._pipe(r, tw), self._pipe(tr, w))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            w.close()

    async def _pipe(self, src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while data := await src.read(65536):
                dst.write(data)
                await dst.drain()
        except ConnectionError:
            pass
        finally:
            dst.close()

    async def _reply_ok(self, w: asyncio.StreamWriter) -> None:
        # SOCKS5 / SOCKS4 success replies are sent by the handlers below
        # before relaying; HTTP's 200 as well.  Nothing more to say here.
        return None

    async def _socks5(self, r, w):
        n = (await r.readexactly(2))[1]
        methods = await r.readexactly(n)
        if self.auth:
            if 2 not in methods:
                w.write(b"\x05\xff")
                self.auth_failures += 1
                return None
            w.write(b"\x05\x02")
            await r.readexactly(1)
            user = await r.readexactly((await r.readexactly(1))[0])
            pw = await r.readexactly((await r.readexactly(1))[0])
            if (user.decode(), pw.decode()) != self.auth:
                w.write(b"\x01\x01")
                self.auth_failures += 1
                return None
            w.write(b"\x01\x00")
        else:
            w.write(b"\x05\x00")
        head = await r.readexactly(4)
        if head[3] == 3:
            host = (await r.readexactly((await r.readexactly(1))[0])).decode()
        elif head[3] == 1:
            host = socket.inet_ntoa(await r.readexactly(4))
        else:
            host = socket.inet_ntop(socket.AF_INET6, await r.readexactly(16))
        port = struct.unpack("!H", await r.readexactly(2))[0]
        w.write(b"\x05\x00\x00\x01" + b"\x00" * 4 + b"\x00\x00")
        return host, port

    async def _socks4(self, r, w):
        head = await r.readexactly(8)
        port = struct.unpack("!H", head[2:4])[0]
        host = socket.inet_ntoa(head[4:8])
        user = b""
        while (c := await r.readexactly(1)) != b"\x00":
            user += c
        if self.auth and user.decode() != self.auth[0]:
            w.write(b"\x00\x5d" + b"\x00" * 6)
            self.auth_failures += 1
            return None
        w.write(b"\x00\x5a" + head[2:8])
        return host, port

    async def _http(self, r, w):
        line = (await r.readline()).decode()
        headers = {}
        while h := (await r.readline()).decode().strip():
            k, _, v = h.partition(":")
            headers[k.lower()] = v.strip()
        if self.auth:
            import base64

            expected = (
                "Basic " + base64.b64encode(":".join(self.auth).encode()).decode()
            )
            if headers.get("proxy-authorization") != expected:
                w.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
                self.auth_failures += 1
                return None
        host, _, port = line.split(" ")[1].rpartition(":")
        w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        return host, int(port)


async def echo_server() -> Tuple[asyncio.AbstractServer, int]:
    async def handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        w.write(b"echo:" + await r.read(1024))
        await w.drain()
        w.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]
