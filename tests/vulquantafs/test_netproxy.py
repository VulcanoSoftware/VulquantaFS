"""Proxy parsing, adapters and real tunnel handshakes (issue #30).

Handshake tests run tiny local servers implementing just enough of
SOCKS5 / HTTP CONNECT to prove the client side: greeting + auth
subnegotiation + CONNECT, with good and bad credentials.
"""

import asyncio
import base64

import pytest
from vulquantafs.netproxy import (
    ProxyUnavailable,
    check_proxy,
    make_requests_session,
    parse_proxy,
    pyrogram_proxy,
    redact_proxy_url,
    telethon_proxy,
    validate_for_service,
)


class TestParseProxy:
    def test_socks5h_with_percent_encoded_credentials(self):
        parsed = parse_proxy("socks5h://user:p%40ss@proxy.example.com:1080")
        assert parsed.scheme == "socks5h"
        assert parsed.host == "proxy.example.com"
        assert parsed.port == 1080
        assert parsed.username == "user"
        assert parsed.password == "p@ss"
        assert parsed.rdns is True

    def test_plain_http_without_credentials(self):
        parsed = parse_proxy("http://127.0.0.1:3128")
        assert parsed.username is None
        assert parsed.password is None
        assert parsed.rdns is False

    def test_repr_and_redacted_url_never_leak_credentials(self):
        parsed = parse_proxy("socks5://alice:s3cr3t@proxy.example.com:1080")
        assert "s3cr3t" not in repr(parsed)
        assert "alice" not in repr(parsed)
        assert parsed.redacted_url == "socks5://<redacted>@proxy.example.com:1080"
        assert redact_proxy_url("http://u:p@h.example:8080") == "http://<redacted>@h.example:8080"
        assert redact_proxy_url("http://h.example:8080") == "http://h.example:8080"

    @pytest.mark.parametrize(
        "url",
        [
            "ftp://host:21",
            "socks5://host",
            "socks5://host:99999",
            "socks5://host:1080/path",
            "",
            "://missing-scheme:1080",
        ],
    )
    def test_invalid_urls_raise(self, url):
        with pytest.raises(ValueError):
            parse_proxy(url)

    def test_error_messages_never_echo_the_password(self):
        with pytest.raises(ValueError) as excinfo:
            parse_proxy("ftp://user:TOPSECRET@host:21")
        assert "TOPSECRET" not in str(excinfo.value)


class TestValidateForService:
    def test_https_is_github_gitlab_only(self):
        parsed = parse_proxy("https://proxy.example.com:8080")
        validate_for_service("github", parsed)
        validate_for_service("gitlab", parsed)
        for service in ("telegram", "discord"):
            with pytest.raises(ValueError, match="https"):
                validate_for_service(service, parsed)

    def test_unknown_service_raises(self):
        with pytest.raises(ValueError, match="unknown service"):
            validate_for_service("slack", parse_proxy("http://h:3128"))


class TestAdapters:
    def test_telethon_proxy_tuples(self):
        with_creds = parse_proxy("socks5h://user:p%40ss@proxy.example.com:1080")
        assert telethon_proxy(with_creds) == (
            "socks5",
            "proxy.example.com",
            1080,
            True,
            "user",
            "p@ss",
        )
        plain = parse_proxy("http://127.0.0.1:3128")
        assert telethon_proxy(plain) == ("http", "127.0.0.1", 3128, False)
        with pytest.raises(ValueError):
            telethon_proxy(parse_proxy("https://proxy.example.com:8080"))

    def test_pyrogram_proxy_dict(self):
        parsed = parse_proxy("socks5h://user:pw@proxy.example.com:1080")
        assert pyrogram_proxy(parsed) == {
            "scheme": "socks5h",
            "hostname": "proxy.example.com",
            "port": 1080,
            "username": "user",
            "password": "pw",
        }

    def test_requests_session_ignores_environment_when_proxied(self):
        requests = pytest.importorskip("requests")
        session = make_requests_session("http://proxy.example.com:3128")
        assert session.trust_env is False
        assert session.proxies["https"] == "http://proxy.example.com:3128"
        assert requests is not None
        direct = make_requests_session(None)
        assert direct.trust_env is True


def _server_port(server: asyncio.Server) -> int:
    sockets = server.sockets
    assert sockets
    return sockets[0].getsockname()[1]


async def _start_socks5(*, accept_auth: bool, good_user="alice", good_password="secret1"):
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            head = await reader.readexactly(2)
            await reader.readexactly(head[1])
            if accept_auth:
                writer.write(bytes([5, 2]))
                await writer.drain()
                auth_head = await reader.readexactly(2)
                user = await reader.readexactly(auth_head[1])
                pw_len = (await reader.readexactly(1))[0]
                password = await reader.readexactly(pw_len)
                ok = user.decode() == good_user and password.decode() == good_password
                writer.write(bytes([1, 0 if ok else 1]))
                await writer.drain()
                if not ok:
                    return
            else:
                writer.write(bytes([5, 0]))
                await writer.drain()
            request = await reader.readexactly(4)
            atyp = request[3]
            if atyp == 0x01:
                await reader.readexactly(6)
            elif atyp == 0x04:
                await reader.readexactly(18)
            elif atyp == 0x03:
                name_len = (await reader.readexactly(1))[0]
                await reader.readexactly(name_len + 2)
            writer.write(bytes([5, 0, 0, 1, 127, 0, 0, 1, 0, 80]))
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return _server_port(server), server


@pytest.mark.asyncio
async def test_socks5_noauth_tunnel():
    port, server = await _start_socks5(accept_auth=False)
    try:
        parsed = parse_proxy(f"socks5://127.0.0.1:{port}")
        await check_proxy(parsed, "example.com", 443, timeout=3)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_socks5_auth_tunnel():
    port, server = await _start_socks5(accept_auth=True)
    try:
        parsed = parse_proxy(f"socks5h://alice:secret1@127.0.0.1:{port}")
        await check_proxy(parsed, "api.github.com", 443, timeout=3)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_socks5_wrong_credentials_are_rejected():
    port, server = await _start_socks5(accept_auth=True)
    try:
        parsed = parse_proxy(f"socks5://alice:wrong@127.0.0.1:{port}")
        with pytest.raises(ProxyUnavailable, match="credentials"):
            await check_proxy(parsed, "example.com", 443, timeout=3)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_socks5_auth_required_but_none_configured():
    port, server = await _start_socks5(accept_auth=True)
    try:
        parsed = parse_proxy(f"socks5://127.0.0.1:{port}")
        with pytest.raises(ProxyUnavailable, match="authentication"):
            await check_proxy(parsed, "example.com", 443, timeout=3)
    finally:
        server.close()
        await server.wait_closed()


async def _start_http_connect(status_line: bytes, recorded: list[bytes]):
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = await reader.read(1024)
                if not chunk:
                    return
                data += chunk
            recorded.append(data)
            writer.write(status_line + b"\r\n\r\n")
            await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return _server_port(server), server


@pytest.mark.asyncio
async def test_http_connect_with_auth():
    recorded: list[bytes] = []
    port, server = await _start_http_connect(b"HTTP/1.1 200 Connection Established", recorded)
    try:
        parsed = parse_proxy(f"http://alice:secret1@127.0.0.1:{port}")
        await check_proxy(parsed, "example.com", 443, timeout=3)
        assert recorded and b"CONNECT example.com:443" in recorded[0]
        expected = base64.b64encode(b"alice:secret1")
        assert b"Proxy-Authorization: Basic " + expected in recorded[0]
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_http_connect_refused():
    recorded: list[bytes] = []
    port, server = await _start_http_connect(
        b"HTTP/1.1 407 Proxy Authentication Required", recorded
    )
    try:
        parsed = parse_proxy(f"http://127.0.0.1:{port}")
        with pytest.raises(ProxyUnavailable, match="407"):
            await check_proxy(parsed, "example.com", 443, timeout=3)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_unreachable_proxy():
    port, server = await _start_socks5(accept_auth=False)
    server.close()
    await server.wait_closed()
    parsed = parse_proxy(f"socks5://127.0.0.1:{port}")
    with pytest.raises(ProxyUnavailable, match="unreachable"):
        await check_proxy(parsed, "example.com", 443, timeout=3)
