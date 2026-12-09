# mypy: ignore-errors
# ruff: noqa
"""Outbound proxy support: parsing, validation, tunnel checks, client adapters.

Configuration (see :mod:`vulquantafs.config_ext`):

    network:
      backends:
        telegram: {proxy: "socks5h://user:pass@host:1080", kill_switch: true}
        discord:  {proxy: "http://host:3128"}
        github:   {proxy: "https://host:8080", kill_switch: true}
        gitlab:   {proxy: "socks5://host:1080"}

Supported schemes are ``socks4``, ``socks5``, ``socks5h``, ``http`` and
``https``. ``https`` (TLS to the proxy itself) is only valid for the
``github``/``gitlab`` services: their ``requests`` stacks can open TLS to
the proxy, while the Telegram (python-socks) and Discord (aiohttp-socks)
stacks cannot -- those fail later and cryptically, so :func:`validate_for_service`
rejects the combination up front, naming the service.

There is deliberately no silent direct fallback: a backend constructed
with a proxy only ever talks through that proxy, so an unreachable proxy
fails its operations instead of leaking traffic around it. The
per-service kill switch additionally refuses to start the process when
the configured proxy cannot complete a real tunnel handshake (including
authentication) at startup; see ``main.verify_network``.

Proxy credentials are secrets. Nothing in this module prints them:
``repr``/error messages use :attr:`ParsedProxy.redacted_url`, and
:func:`redact_proxy_url` strips userinfo from a URL string.

Optional dependencies: Telegram proxies need ``python-socks`` (the
``socks`` module Telethon/Pyrogram already use for proxies); Discord and
GitLab-aiohttp proxies need ``aiohttp-socks``. They are imported lazily so
deployments without proxies keep working on the base dependency set, and
the failure message names the package to install.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import logging
import ssl
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import unquote, urlparse, urlunparse

logger = logging.getLogger(__name__)

SUPPORTED_SCHEMES = frozenset({"socks4", "socks5", "socks5h", "http", "https"})
SERVICES = ("telegram", "discord", "github", "gitlab")

# Representative target per service for the startup tunnel check: opening
# one tunnel to it proves DNS-free reachability, the handshake and (where
# configured) the credentials, without depending on the service itself
# being up -- a plain CONNECT only asks the proxy to connect onward.
SERVICE_TARGETS: dict[str, tuple[str, int]] = {
    "telegram": ("149.154.167.51", 443),
    "discord": ("discord.com", 443),
    "github": ("api.github.com", 443),
    "gitlab": ("gitlab.com", 443),
}


class ProxyUnavailable(Exception):
    """The configured proxy could not be reached or refused the tunnel.

    Messages only ever contain the redacted proxy URL, never credentials.
    """


@dataclass(frozen=True)
class ParsedProxy:
    scheme: str
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None

    @property
    def rdns(self) -> bool:
        """Resolve hostnames at the proxy (the ``socks5h`` behaviour)."""
        return self.scheme == "socks5h"

    @property
    def redacted_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        cred = "<redacted>@" if (self.username or self.password) else ""
        return f"{self.scheme}://{cred}{host}:{self.port}"

    def __repr__(self) -> str:
        return f"ParsedProxy({self.redacted_url!r})"


def redact_proxy_url(url: str) -> str:
    """A proxy URL with any userinfo replaced by ``<redacted>``."""
    if not isinstance(url, str):
        return url
    try:
        parsed = urlparse(url)
    except ValueError:
        return "<redacted>"
    if not (parsed.username or parsed.password):
        return url
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = f"<redacted>@{host}" + (f":{port}" if port else "")
    return urlunparse((parsed.scheme, netloc, "", "", "", ""))


def parse_proxy(url: str) -> ParsedProxy:
    """Parse ``scheme://[user:pass@]host:port``; credentials are percent-decoded.

    Error messages never echo the URL (it may carry a password).
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("proxy url must be a non-empty string")
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in SUPPORTED_SCHEMES:
        raise ValueError(
            f"unsupported proxy scheme {scheme!r}; "
            "supported: socks4, socks5, socks5h, http, https"
        )
    if not parsed.hostname:
        raise ValueError("proxy url must include a hostname")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("proxy url has an invalid port") from None
    if port is None:
        raise ValueError("proxy url must include a port")
    if parsed.path not in ("", "/"):
        raise ValueError("proxy url must not contain a path")
    username = unquote(parsed.username) if parsed.username else None
    password = unquote(parsed.password) if parsed.password else None
    return ParsedProxy(
        scheme=scheme,
        host=parsed.hostname,
        port=port,
        username=username,
        password=password,
    )


def validate_for_service(service: str, parsed: ParsedProxy) -> None:
    """Reject proxy/service combinations the client stack cannot speak."""
    if service not in SERVICES:
        raise ValueError(
            f"unknown service {service!r}; available: {', '.join(SERVICES)}"
        )
    if parsed.scheme == "https" and service not in ("github", "gitlab"):
        raise ValueError(
            f"network.backends.{service}: https proxies are not supported "
            f"for {service} (its client cannot open TLS to the proxy "
            "itself); use http or socks5h instead; https proxies remain "
            "valid for github/gitlab"
        )


# -- client adapters ---------------------------------------------------------


def telethon_proxy(parsed: ParsedProxy) -> tuple:
    """Telethon's ``proxy=`` tuple: (scheme, host, port, rdns[, user, pass])."""
    mapping = {
        "socks5": "socks5",
        "socks5h": "socks5",
        "socks4": "socks4",
        "http": "http",
    }
    if parsed.scheme not in mapping:
        raise ValueError(
            f"telethon cannot use a {parsed.scheme} proxy"
        )
    base = (mapping[parsed.scheme], parsed.host, parsed.port, parsed.rdns)
    if parsed.username is not None:
        return base + (parsed.username, parsed.password or "")
    return base


def pyrogram_proxy(parsed: ParsedProxy) -> dict:
    """Pyrogram's ``proxy=`` dict."""
    proxy: dict[str, Any] = {
        "scheme": parsed.scheme,
        "hostname": parsed.host,
        "port": parsed.port,
    }
    if parsed.username is not None:
        proxy["username"] = parsed.username
    if parsed.password is not None:
        proxy["password"] = parsed.password
    return proxy


def requests_proxies(url: str) -> dict[str, str]:
    return {"http": url, "https": url}


def make_requests_session(proxy_url: Optional[str] = None):
    """A ``requests`` session that honours the configured proxy.

    With a proxy configured the session ignores the process environment
    (``trust_env=False``): ``HTTP(S)_PROXY`` must never silently override
    the configured per-service proxy, and ``NO_PROXY`` luck must not
    decide whether traffic is proxied. Without a configured proxy the
    stock session is returned unchanged (environment honoured as before,
    keeping existing deployments working).
    """
    import requests

    session = requests.Session()
    if proxy_url:
        session.trust_env = False
        session.proxies.update(requests_proxies(proxy_url))
    return session


def make_aiohttp_connector(proxy_url: str):
    """An ``aiohttp-socks`` connector for aiohttp-based services.

    Used for Discord (gateway + REST + downloads) and the GitLab
    document store. Requires the optional ``aiohttp-socks`` package.
    """
    try:
        from aiohttp_socks import ProxyConnector
    except ImportError as ex:
        raise RuntimeError(
            "proxy support for this service requires aiohttp-socks: "
            "install it with 'pip install aiohttp-socks python-socks'"
        ) from ex
    return ProxyConnector.from_url(proxy_url)


def github_client(token: str, proxy_url: Optional[str] = None):
    """A PyGithub ``Github`` client routed through ``proxy_url`` when set.

    Mirrors the construction the metadata stores already used
    (``Github(token, retry=GithubRetry(total=1))``); with a proxy, a
    ``requests`` session carrying that proxy (and ignoring the process
    environment) is handed to PyGithub, across its versions: first via
    the ``http_session`` constructor argument where supported, then by
    configuring the requester's own session. Raises ``RuntimeError``
    when no session hook was found -- failing loudly beats silently
    talking to GitHub directly.
    """
    from github import Github, GithubRetry

    if not proxy_url:
        return Github(token, retry=GithubRetry(total=1))
    session = make_requests_session(proxy_url)
    try:
        return Github(
            token, retry=GithubRetry(total=1), http_session=session  # type: ignore[call-arg]
        )
    except TypeError as ex:
        logger.debug("PyGithub http_session argument unsupported (%s); falling back", ex)
    client = Github(token, retry=GithubRetry(total=1))
    requester = getattr(client, "_Github__requester", None)
    candidates = ("_Requester__session", "__session", "_session", "session")
    for attr in candidates:
        target = getattr(requester, attr, None) if requester is not None else None
        if target is not None and hasattr(target, "proxies"):
            target.trust_env = False
            target.proxies.update(requests_proxies(proxy_url))
            return client
    raise RuntimeError(
        "could not apply the configured GitHub proxy to the PyGithub "
        "session; check the installed PyGithub version"
    )


# -- tunnel verification ------------------------------------------------------


def _socks5_greeting(methods: list[int]) -> bytes:
    return bytes([0x05, len(methods), *methods])


def _socks5_auth_request(username: str, password: Optional[str]) -> bytes:
    user = username.encode()[:255]
    passwd = (password or "").encode()[:255]
    return bytes([0x01, len(user)]) + user + bytes([len(passwd)]) + passwd


def _socks5_connect_request(host: str, port: int) -> bytes:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raw = host.encode()
        addr = bytes([0x03, len(raw)]) + raw
    else:
        addr = bytes([0x01 if ip.version == 4 else 0x04]) + ip.packed
    return bytes([0x05, 0x01, 0x00]) + addr + port.to_bytes(2, "big")


def _socks4_connect_request(host: str, port: int, userid: str = "") -> bytes:
    # SOCKS4a form (DSTIP 0.0.0.1 + hostname): the proxy resolves the
    # name. SOCKS4 has no password authentication; a configured password
    # has no wire representation and is ignored here (the username still
    # travels as the userid).
    return (
        bytes([0x04, 0x01])
        + port.to_bytes(2, "big")
        + bytes([0, 0, 0, 1])
        + userid.encode()
        + b"\x00"
        + host.encode()
        + b"\x00"
    )


def _http_connect_request(
    host: str, port: int, username: Optional[str], password: Optional[str]
) -> bytes:
    lines = [f"CONNECT {host}:{port} HTTP/1.1", f"Host: {host}:{port}"]
    if username is not None:
        token = base64.b64encode(f"{username}:{password or ''}".encode()).decode()
        lines.append(f"Proxy-Authorization: Basic {token}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


_SOCKS5_ERRORS = {
    1: "general SOCKS server failure",
    2: "connection not allowed by ruleset",
    3: "network unreachable",
    4: "host unreachable",
    5: "connection refused",
    6: "TTL expired",
    7: "command not supported",
    8: "address type not supported",
}


async def _check_socks5(reader, writer, parsed: ParsedProxy, th: str, tp: int) -> None:
    methods = [0x00] + ([0x02] if parsed.username is not None else [])
    writer.write(_socks5_greeting(methods))
    await writer.drain()
    head = await reader.readexactly(2)
    if head[0] != 0x05:
        raise ProxyUnavailable(
            f"proxy {parsed.redacted_url} sent an invalid SOCKS5 greeting reply"
        )
    method = head[1]
    if method == 0x02:
        if parsed.username is None:
            raise ProxyUnavailable(
                f"proxy {parsed.redacted_url} requires authentication "
                "but none is configured"
            )
        writer.write(_socks5_auth_request(parsed.username, parsed.password))
        await writer.drain()
        resp = await reader.readexactly(2)
        if resp[1] != 0x00:
            raise ProxyUnavailable(
                f"proxy {parsed.redacted_url} rejected the configured credentials"
            )
    elif method != 0x00:
        raise ProxyUnavailable(
            f"proxy {parsed.redacted_url} offered no acceptable "
            f"authentication method (0x{method:02x})"
        )
    writer.write(_socks5_connect_request(th, tp))
    await writer.drain()
    head = await reader.readexactly(4)
    if head[1] != 0x00:
        meaning = _SOCKS5_ERRORS.get(head[1], f"error {head[1]}")
        raise ProxyUnavailable(
            f"proxy {parsed.redacted_url} refused the tunnel ({meaning})"
        )
    atyp = head[3]
    if atyp == 0x01:
        await reader.readexactly(6)
    elif atyp == 0x04:
        await reader.readexactly(18)
    elif atyp == 0x03:
        name_len = (await reader.readexactly(1))[0]
        await reader.readexactly(name_len + 2)
    else:
        raise ProxyUnavailable(
            f"proxy {parsed.redacted_url} sent an invalid SOCKS5 connect reply"
        )


async def _check_socks4(reader, writer, parsed: ParsedProxy, th: str, tp: int) -> None:
    writer.write(_socks4_connect_request(th, tp, parsed.username or ""))
    await writer.drain()
    resp = await reader.readexactly(8)
    if resp[0] != 0x00 or resp[1] != 0x5A:
        raise ProxyUnavailable(
            f"proxy {parsed.redacted_url} rejected the SOCKS4 tunnel "
            f"(code 0x{resp[1]:02x})"
        )


async def _check_http(reader, writer, parsed: ParsedProxy, th: str, tp: int) -> None:
    writer.write(_http_connect_request(th, tp, parsed.username, parsed.password))
    await writer.drain()
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 8192:
        chunk = await reader.read(1024)
        if not chunk:
            break
        data += chunk
    first_line = data.split(b"\r\n", 1)[0].decode("iso-8859-1", "replace")
    parts = first_line.split()
    code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else -1
    if code != 200:
        raise ProxyUnavailable(
            f"proxy {parsed.redacted_url} refused the CONNECT tunnel "
            f"({first_line.strip() or 'empty reply'})"
        )


async def check_proxy(
    parsed: ParsedProxy, target_host: str, target_port: int, timeout: float = 8.0
) -> None:
    """Open one tunnel through the proxy to the target, auth included.

    Raises :class:`ProxyUnavailable` (message credential-free) on any
    failure: unreachable proxy, refused credentials, refused tunnel or
    timeout. Returns normally when the tunnel came up.
    """
    ssl_context = ssl.create_default_context() if parsed.scheme == "https" else None
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(
                parsed.host,
                parsed.port,
                ssl=ssl_context,
                server_hostname=parsed.host if ssl_context else None,
            ),
            timeout,
        )
    except (OSError, TimeoutError) as ex:
        raise ProxyUnavailable(
            f"proxy {parsed.redacted_url} is unreachable ({type(ex).__name__})"
        ) from ex
    try:
        check = (
            _check_socks5
            if parsed.scheme in ("socks5", "socks5h")
            else _check_socks4
            if parsed.scheme == "socks4"
            else _check_http
        )
        await asyncio.wait_for(check(reader, writer, parsed, target_host, target_port), timeout)
    except ProxyUnavailable:
        raise
    except (OSError, TimeoutError, asyncio.IncompleteReadError) as ex:
        raise ProxyUnavailable(
            f"proxy {parsed.redacted_url} handshake failed ({type(ex).__name__})"
        ) from ex
    finally:
        try:
            writer.close()
        except Exception as ex:
            logger.debug("Closing proxy check connection failed: %s", ex)


async def check_service_proxy(
    service: str, proxy_url: str, timeout: float = 8.0
) -> ParsedProxy:
    """Parse, validate for the service, then prove one tunnel works."""
    parsed = parse_proxy(proxy_url)
    validate_for_service(service, parsed)
    target_host, target_port = SERVICE_TARGETS[service]
    await check_proxy(parsed, target_host, target_port, timeout)
    return parsed
