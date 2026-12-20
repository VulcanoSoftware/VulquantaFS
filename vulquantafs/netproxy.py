"""Per-service outgoing proxies and their kill switch.

Configuration (all optional; without a ``network:`` block nothing changes)::

    network:
      enabled: true                 # master switch, default true
      proxies:
        telegram:
          url: socks5h://user:pass@127.0.0.1:9050   # or the fields below
          kill_switch: true
        discord: {protocol: http, host: proxy.lan, port: 3128}
        github:  {protocol: https, host: proxy.lan, port: 8443,
                  username: me, password: secret}
        gitlab:  {url: "socks4://10.0.0.2:1080", enabled: false}

Semantics of the kill switch
----------------------------
Every client of a service with a proxy is *built* with that proxy, so
traffic never silently leaves directly once the proxy is in place; a proxy
that goes down makes the affected operations fail, it is never bypassed.
The kill switch decides what happens when the proxy is already unreachable
**at startup**: with it on, VulquantaFS refuses to start (fail closed); with
it off, the service falls back to a direct connection and logs a warning.
Services without a proxy are not affected, and the switch is per service.

Credentials are secrets: ``ProxySpec`` never renders its password, in
``repr`` or in ``str``.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import socket
import ssl
import struct
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional
from urllib.parse import quote, unquote, urlsplit

logger = logging.getLogger(__name__)

SCHEMES = ("socks4", "socks5", "socks5h", "http", "https")
# Adding a service is one entry here plus the client that reads it.
SERVICE_SCHEMES: Dict[str, tuple[str, ...]] = {
    # Telethon/Pyrogram speak SOCKS and HTTP CONNECT, not TLS-to-the-proxy.
    "telegram": ("socks4", "socks5", "socks5h", "http"),
    "discord": ("socks4", "socks5", "socks5h", "http"),
    "github": SCHEMES,
    "gitlab": SCHEMES,
}
SERVICES = tuple(SERVICE_SCHEMES)
DEFAULT_PORTS = {
    "socks4": 1080,
    "socks5": 1080,
    "socks5h": 1080,
    "http": 8080,
    "https": 8080,
}
PROBE_TIMEOUT_S = 8.0
# What the startup check tunnels to when the caller names no target.
# Telegram's five production data centers as Telethon knows them (MTProto,
# port 443). A saved session stays on its own one, so the proxy check
# accepts the proxy when it reaches any of them.
TELEGRAM_DCS: list[tuple[str, int]] = [
    ("149.154.175.53", 443),
    ("149.154.167.51", 443),
    ("149.154.175.100", 443),
    ("149.154.167.91", 443),
    ("91.108.56.130", 443),
]

DEFAULT_TARGETS: Dict[str, tuple[str, int]] = {
    # Telethon's own first data center (MTProto), not the Bot API host: the
    # check must use a destination the storage clients really connect to.
    "telegram": ("149.154.167.51", 443),
    "discord": ("discord.com", 443),
    "github": ("api.github.com", 443),
    "gitlab": ("gitlab.com", 443),
}


class ProxyError(Exception):
    """A proxy could not be used. The message never contains credentials."""


class ProxyUnavailable(ProxyError):
    """The proxy did not complete a tunnel handshake."""


@dataclass(frozen=True)
class ProxySpec:
    scheme: str
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = field(default=None, repr=False)

    @classmethod
    def parse(cls, raw: str) -> "ProxySpec":
        parts = urlsplit(raw.strip())
        scheme = (parts.scheme or "").lower()
        if scheme not in SCHEMES:
            raise ValueError(
                f"unsupported proxy protocol {scheme!r}; use one of {', '.join(SCHEMES)}"
            )
        if not parts.hostname:
            raise ValueError("proxy URL has no host")
        if parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ValueError(
                "proxy URL must only hold protocol, credentials, host and port"
            )
        try:
            # An explicit :0 is an error, as in the structured form; only a
            # URL without a port gets the scheme's default.
            port = DEFAULT_PORTS[scheme] if parts.port is None else parts.port
        except ValueError as ex:
            raise ValueError("proxy port is not a number between 1 and 65535") from ex
        return cls.build(
            scheme,
            parts.hostname,
            port,
            unquote(parts.username) if parts.username is not None else None,
            unquote(parts.password) if parts.password is not None else None,
        )

    @classmethod
    def build(
        cls,
        scheme: str,
        host: str,
        port: int,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> "ProxySpec":
        scheme = scheme.lower()
        if scheme not in SCHEMES:
            raise ValueError(
                f"unsupported proxy protocol {scheme!r}; use one of {', '.join(SCHEMES)}"
            )
        if not host or not host.strip():
            raise ValueError("proxy host is empty")
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not 1 <= port <= 65535
        ):
            raise ValueError("proxy port is not a number between 1 and 65535")
        if password and not username:
            raise ValueError("a proxy password needs a username")
        if len(host.strip().encode()) > 255:
            raise ValueError("proxy host is longer than 255 bytes")
        if len((username or "").encode()) > 255 or len((password or "").encode()) > 255:
            raise ValueError("a proxy username or password is longer than 255 bytes")
        if scheme == "socks4" and password:
            raise ValueError("SOCKS4 has no password authentication")
        return cls(scheme, host.strip(), port, username or None, password or None)

    @property
    def rdns(self) -> bool:
        """Whether the proxy resolves target host names (socks5h, http)."""
        return self.scheme in ("socks5h", "http", "https")

    def url(self, *, with_password: bool = False) -> str:
        """``scheme://[user[:pass]@]host:port``; the password only on request."""
        host = f"[{self.host}]" if ":" in self.host else self.host
        auth = ""
        if self.username:
            auth = quote(self.username, safe="")
            if self.password:
                auth += ":" + (
                    quote(self.password, safe="") if with_password else "***"
                )
            auth += "@"
        return f"{self.scheme}://{auth}{host}:{self.port}"

    def __str__(self) -> str:
        return self.url()


@dataclass(frozen=True)
class ProxyConfig:
    spec: ProxySpec
    kill_switch: bool = False


def _strict_bool(value: Any, what: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{what} must be true or false")
    return value


@dataclass
class NetworkConfig:
    """The ``network:`` block: which services use which proxy."""

    proxies: Dict[str, ProxyConfig] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Optional[Mapping[str, Any]]) -> "NetworkConfig":
        if not data:
            return cls()
        if not isinstance(data, Mapping):
            raise ValueError("'network' must be a mapping")
        unknown = set(data) - {"enabled", "proxies"}
        if unknown:
            raise ValueError(
                f"network: unknown key(s): {', '.join(sorted(map(str, unknown)))}"
            )
        if not _strict_bool(data.get("enabled", True), "network.enabled"):
            return cls()
        proxies: Dict[str, ProxyConfig] = {}
        raw_proxies = data.get("proxies") or {}
        if not isinstance(raw_proxies, Mapping):
            raise ValueError("network.proxies must be a mapping of service names")
        for service, raw in raw_proxies.items():
            service = str(service)
            if service not in SERVICE_SCHEMES:
                raise ValueError(
                    f"network.proxies.{service}: unknown service; use one of {', '.join(SERVICES)}"
                )
            if not isinstance(raw, Mapping):
                raise ValueError(f"network.proxies.{service} must be a mapping")
            if not _strict_bool(
                raw.get("enabled", True), f"network.proxies.{service}.enabled"
            ):
                continue
            try:
                spec = cls._spec(raw)
                if spec.scheme not in SERVICE_SCHEMES[service]:
                    raise ValueError(
                        f"{spec.scheme} proxies are not supported for {service}; "
                        f"use one of {', '.join(SERVICE_SCHEMES[service])}"
                    )
            except ValueError as ex:
                raise ValueError(f"network.proxies.{service}: {ex}") from None
            proxies[service] = ProxyConfig(
                spec,
                _strict_bool(
                    raw.get("kill_switch", False),
                    f"network.proxies.{service}.kill_switch",
                ),
            )
        return cls(proxies)

    @staticmethod
    def _spec(raw: Mapping[str, Any]) -> ProxySpec:
        if "url" in raw:
            if any(
                k in raw for k in ("protocol", "host", "port", "username", "password")
            ):
                raise ValueError("use either 'url' or protocol/host/port, not both")
            return ProxySpec.parse(str(raw["url"]))
        missing = [k for k in ("protocol", "host") if not raw.get(k)]
        if missing:
            raise ValueError(f"missing {', '.join(missing)} (or give a 'url')")
        scheme = str(raw["protocol"]).lower()
        port = raw.get("port", DEFAULT_PORTS.get(scheme, 0))
        return ProxySpec.build(
            scheme,
            str(raw["host"]),
            port,
            _opt_str(raw.get("username")),
            _opt_str(raw.get("password")),
        )

    def for_service(self, service: str) -> Optional[ProxyConfig]:
        return self.proxies.get(service)

    def drop(self, service: str) -> None:
        """Stop using a service's proxy (direct fallback, kill switch off only)."""
        self.proxies.pop(service, None)


def _opt_str(value: Any) -> Optional[str]:
    return None if value is None else str(value)


# --- the process-wide registry the backends read ---------------------------

_current = NetworkConfig()


def install(network: NetworkConfig) -> None:
    global _current
    _current = network


def current() -> NetworkConfig:
    return _current


def proxy_for(service: str) -> Optional[ProxySpec]:
    cfg = _current.for_service(service)
    return cfg.spec if cfg else None


# --- adapters for the client libraries ------------------------------------


def client_errors() -> tuple[type[BaseException], ...]:
    """What an aiohttp request through a SOCKS/HTTP proxy raises when the
    proxy fails (unreachable, refusing, timing out). These are not
    ``aiohttp.ClientError`` subclasses, so callers list them next to it."""
    from aiohttp_socks import (
        ProxyConnectionError,
        ProxyTimeoutError,
    )
    from aiohttp_socks import (
        ProxyError as SocksProxyError,
    )

    return (SocksProxyError, ProxyConnectionError, ProxyTimeoutError)


def telethon_proxy(spec: ProxySpec) -> tuple:
    """Telethon's ``(type, host, port, rdns, user, password)`` tuple."""
    kind = "socks5" if spec.scheme.startswith("socks5") else spec.scheme
    if kind not in ("socks4", "socks5", "http"):
        raise ProxyError(f"Telegram cannot use {spec.scheme} proxies")
    return (kind, spec.host, spec.port, spec.rdns, spec.username, spec.password)


def pyrogram_proxy(spec: ProxySpec) -> dict:
    kind = "socks5" if spec.scheme.startswith("socks5") else spec.scheme
    if kind not in ("socks4", "socks5", "http"):
        raise ProxyError(f"Telegram cannot use {spec.scheme} proxies")
    out: dict = {"scheme": kind, "hostname": spec.host, "port": spec.port}
    if spec.username:
        out["username"] = spec.username
    if spec.password:
        out["password"] = spec.password
    return out


def requests_proxies(spec: ProxySpec) -> dict:
    """``proxies`` for ``requests`` (SOCKS through PySocks)."""
    url = spec.url(with_password=True)
    return {"http": url, "https": url}


def aiohttp_connector(spec: ProxySpec) -> Any:
    """An aiohttp connector that tunnels through SOCKS or an HTTP proxy."""
    from aiohttp_socks import ProxyConnector, ProxyType

    kind = {
        "socks4": ProxyType.SOCKS4,
        "socks5": ProxyType.SOCKS5,
        "socks5h": ProxyType.SOCKS5,
        "http": ProxyType.HTTP,
    }.get(spec.scheme)
    if kind is None:
        raise ProxyError(f"{spec.scheme} proxies need the native aiohttp proxy option")
    return ProxyConnector(
        proxy_type=kind,
        host=spec.host,
        port=spec.port,
        username=spec.username,
        password=spec.password,
        rdns=spec.rdns,
    )


def aiohttp_session_kwargs(service: str) -> dict:
    """Keyword arguments for ``aiohttp.ClientSession`` of ``service``.

    Empty without a proxy. With one, ``trust_env`` is off so ambient
    ``HTTP(S)_PROXY`` variables cannot reroute the traffic either way.
    """
    spec = proxy_for(service)
    if spec is None:
        return {}
    if spec.scheme == "https":
        return {"trust_env": False}  # the request itself carries proxy=...
    return {"connector": aiohttp_connector(spec), "trust_env": False}


def connector_kwargs(service: str) -> dict:
    """Just the ``connector`` (discord.py takes no ``trust_env``)."""
    kwargs = aiohttp_session_kwargs(service)
    return {"connector": kwargs["connector"]} if "connector" in kwargs else {}


def aiohttp_request_proxy(service: str) -> Optional[str]:
    """The per-request ``proxy=`` for an https proxy (else ``None``)."""
    spec = proxy_for(service)
    return spec.url(with_password=True) if spec and spec.scheme == "https" else None


def install_github_proxy(spec: Optional[ProxySpec]) -> None:
    """Hook every PyGithub request: through ``spec`` when a GitHub proxy is
    configured, and always past a simulated GitHub outage (faults.py)."""
    import requests
    from github.Requester import (
        HTTPRequestsConnectionClass,
        HTTPSRequestsConnectionClass,
        Requester,
    )

    from vulquantafs import faults

    proxies = requests_proxies(spec) if spec is not None else None

    def _wrap(base: type) -> type:
        class Proxied(base):  # type: ignore[misc, valid-type]
            def request(self, verb: str, *a: Any, **kw: Any) -> Any:
                # A simulated GitHub outage: the request fails like a GitHub
                # that cannot be reached.
                faults.gate_sync(
                    "github",
                    f"{verb} request",
                    requests.exceptions.ConnectionError,
                )
                return super().request(verb, *a, **kw)

            def __init__(self, *a: Any, **kw: Any) -> None:
                super().__init__(*a, **kw)
                if proxies is None:
                    return
                self.session.trust_env = False
                self.session.proxies = dict(proxies)
                # trust_env = False also skips the CA bundle variables; keep
                # them for a GitHub Enterprise behind a private CA.
                ca = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get(
                    "CURL_CA_BUNDLE"
                )
                if ca and getattr(self, "verify", None) is True:
                    self.verify = ca

        return Proxied

    Requester.injectConnectionClasses(
        _wrap(HTTPRequestsConnectionClass), _wrap(HTTPSRequestsConnectionClass)
    )
    # injectConnectionClasses also turns off connection reuse (meant for
    # test doubles); keep reusing the proxied connection per Requester.
    Requester._Requester__persist = True  # type: ignore[attr-defined]


def reset_github_proxy() -> None:
    from github.Requester import Requester

    Requester.resetConnectionClasses()


# --- containers --------------------------------------------------------------


def in_container() -> bool:
    """True inside a Docker or Podman container (the image sets the env)."""
    return (
        os.environ.get("VULQUANTAFS_IN_CONTAINER") == "1"
        or os.path.exists("/.dockerenv")
        or os.path.exists("/run/.containerenv")
    )


def is_loopback(host: str) -> bool:
    import ipaddress

    if host.strip().lower().rstrip(".") == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def container_hint(host: str) -> str:
    """Why a proxy on 127.0.0.1 fails in a container, and what to use."""
    if not (in_container() and is_loopback(host)):
        return ""
    return (
        "; VulquantaFS runs in a container, where 127.0.0.1 is the container "
        "itself, not the host. For a proxy on the host use host.docker.internal "
        "(on Linux add --add-host=host.docker.internal:host-gateway, or "
        "extra_hosts in Compose) and let the proxy listen on the Docker bridge, "
        "or run the container with network_mode: host"
    )


# --- handshake probe --------------------------------------------------------


async def _read_exact(reader: asyncio.StreamReader, n: int) -> bytes:
    try:
        return await reader.readexactly(n)
    except asyncio.IncompleteReadError as ex:
        raise ProxyUnavailable(
            "the proxy closed the connection during the handshake"
        ) from ex


async def probe(
    spec: ProxySpec, host: str, port: int, timeout: float = PROBE_TIMEOUT_S
) -> None:
    """Open a tunnel to ``host:port`` through the proxy, then close it.

    Raises :class:`ProxyUnavailable` (never with credentials in the text)
    when the proxy is unreachable, refuses the credentials or the target.
    """
    writer: Optional[asyncio.StreamWriter] = None
    try:
        async with asyncio.timeout(timeout):
            ctx = ssl.create_default_context() if spec.scheme == "https" else None
            reader, writer = await asyncio.open_connection(
                spec.host, spec.port, ssl=ctx
            )
            if spec.scheme.startswith("socks5"):
                await _socks5(reader, writer, spec, host, port)
            elif spec.scheme == "socks4":
                await _socks4(reader, writer, spec, host, port)
            else:
                await _http_connect(reader, writer, spec, host, port)
    except ProxyError:
        raise
    except (TimeoutError, OSError, ssl.SSLError, ValueError) as ex:
        raise ProxyUnavailable(
            f"{spec.scheme} proxy {spec.host}:{spec.port} is not reachable "
            f"({type(ex).__name__}){container_hint(spec.host)}"
        ) from None
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001, S110 - closing a dead tunnel
                pass


async def _local_address(host: str, port: int) -> bytes:
    """The SOCKS5 address field (type byte + address) for ``host``, resolved here."""
    import ipaddress

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )
        except OSError as ex:
            raise ProxyUnavailable(
                f"{host} cannot be resolved locally (socks5 resolves names on "
                f"this machine; use socks5h to resolve on the proxy)"
            ) from ex
        # IPv4 first, like the runtime client (an IPv4-only proxy refuses v6).
        infos.sort(key=lambda i: i[0] != socket.AF_INET)
        ip = ipaddress.ip_address(infos[0][4][0])
    return (b"\x01" if ip.version == 4 else b"\x04") + ip.packed


async def _socks5(
    r: asyncio.StreamReader,
    w: asyncio.StreamWriter,
    spec: ProxySpec,
    host: str,
    port: int,
) -> None:
    w.write(b"\x05\x02\x00\x02" if spec.username else b"\x05\x01\x00")
    reply = await _read_exact(r, 2)
    if reply[0] != 5 or reply[1] == 0xFF:
        raise ProxyUnavailable(
            "the SOCKS5 proxy accepts none of our authentication methods"
        )
    if reply[1] == 2:
        if not spec.username:
            raise ProxyUnavailable("the SOCKS5 proxy requires credentials")
        user, pw = spec.username.encode(), (spec.password or "").encode()
        w.write(b"\x01" + bytes([len(user)]) + user + bytes([len(pw)]) + pw)
        if (await _read_exact(r, 2))[1] != 0:
            raise ProxyUnavailable("the SOCKS5 proxy rejected the credentials")
    if spec.rdns:
        # socks5h: the proxy resolves the name.
        target = b"\x03" + bytes([len(host.encode())]) + host.encode()
    else:
        # socks5: like the runtime client, resolve here and send the address.
        target = await _local_address(host, port)
    w.write(b"\x05\x01\x00" + target + struct.pack("!H", port))
    head = await _read_exact(r, 4)
    if head[1] != 0:
        raise ProxyUnavailable(
            f"the SOCKS5 proxy refused the connection (code {head[1]})"
        )
    skip = {1: 4, 4: 16}.get(head[3])
    if skip is None:
        skip = (await _read_exact(r, 1))[0]
    await _read_exact(r, skip + 2)


async def _socks4(
    r: asyncio.StreamReader,
    w: asyncio.StreamWriter,
    spec: ProxySpec,
    host: str,
    port: int,
) -> None:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(
        host, port, family=socket.AF_INET, type=socket.SOCK_STREAM
    )
    ip = socket.inet_aton(infos[0][4][0])
    w.write(
        b"\x04\x01"
        + struct.pack("!H", port)
        + ip
        + (spec.username or "").encode()
        + b"\x00"
    )
    reply = await _read_exact(r, 8)
    if reply[1] != 0x5A:
        raise ProxyUnavailable(
            f"the SOCKS4 proxy refused the connection (code {reply[1]})"
        )


async def _http_connect(
    r: asyncio.StreamReader,
    w: asyncio.StreamWriter,
    spec: ProxySpec,
    host: str,
    port: int,
) -> None:
    lines = [f"CONNECT {host}:{port} HTTP/1.1", f"Host: {host}:{port}"]
    if spec.username:
        token = base64.b64encode(
            f"{spec.username}:{spec.password or ''}".encode()
        ).decode()
        lines.append(f"Proxy-Authorization: Basic {token}")
    w.write(("\r\n".join(lines) + "\r\n\r\n").encode())
    status = (await r.readline()).decode("latin-1", "replace").split(" ", 2)
    if len(status) < 2 or status[1] != "200":
        code = status[1] if len(status) > 1 else "?"
        raise ProxyUnavailable(f"the HTTP proxy refused the tunnel (status {code})")


async def verify_proxies(
    network: NetworkConfig, targets: Mapping[str, list[tuple[str, int]]]
) -> None:
    """Check every configured proxy before any client is built.

    ``targets`` maps a service to the ``(host, port)`` pairs it will use.
    A proxy that cannot tunnel to any of them aborts startup when its kill
    switch is on and is dropped (direct connection, loud warning) when it
    is off. A proxy that reaches some destinations but not others is kept:
    one unreachable repository must not take the proxy away from the others
    (or stop the server); traffic to it still goes through the proxy and
    fails there, so nothing leaves directly.
    """
    for service, cfg in list(network.proxies.items()):
        if service not in targets:
            continue  # a proxy for a service this configuration never uses
        destinations = targets[service] or [DEFAULT_TARGETS[service]]
        # Side by side, so several destinations cost one probe's time.
        outcomes = await asyncio.gather(
            *(probe(cfg.spec, host, port) for host, port in destinations),
            return_exceptions=True,
        )
        failures: list[ProxyUnavailable] = []
        for outcome in outcomes:
            if isinstance(outcome, ProxyUnavailable):
                failures.append(outcome)
            elif isinstance(outcome, BaseException):
                raise outcome
        try:
            if len(failures) == len(destinations):
                raise failures[0]
            for failure in failures:
                logger.warning(
                    "%s: %s; keeping the proxy for the others", service, failure
                )
        except ProxyUnavailable as ex:
            if cfg.kill_switch:
                raise ProxyUnavailable(
                    f"{service}: {ex}; the kill switch is on, refusing to start "
                    f"instead of connecting directly"
                ) from None
            logger.warning(
                "%s: %s; the kill switch is off, connecting directly", service, ex
            )
            network.drop(service)
        else:
            logger.info("%s: proxy %s reachable", service, cfg.spec)
