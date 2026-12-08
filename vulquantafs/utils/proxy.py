"""Turn one configured proxy into the tunnel each client library wants.

``NetworkConfig`` gives every platform at most one ``ProxyConfig``. The
helpers here hand that same proxy to Telethon, Pyrogram, aiohttp,
discord.py, PyGithub, ``requests`` and urllib3, so no call to a proxied
platform can quietly fall back to a direct connection.

Schemes are split the way aiohttp requires: ``socks4``/``socks5``/
``socks5h`` ride a connector (``aiohttp-socks``), ``http``/``https`` go
per request through aiohttp's ``proxy=`` argument. ``socks5h`` means the
target hostname is resolved by the proxy; libraries without that switch
get plain ``socks5`` with remote DNS enabled where they support it.
"""

import asyncio
import ipaddress
import logging
import socket
from typing import Any, Dict, Optional, Tuple, Type

import aiohttp
import requests
import urllib3

from vulquantafs.config import ProxyConfig

logger = logging.getLogger(__name__)

# How long the kill switch waits for the proxy's TCP handshake.
VERIFY_TIMEOUT_SECONDS = 10.0

SOCKS_SCHEMES = ("socks4", "socks5", "socks5h")
HTTP_SCHEMES = ("http", "https")


def _socks_url(proxy: ProxyConfig) -> str:
    """The url handed to libraries that have no ``socks5h`` scheme."""
    if proxy.scheme != "socks5h":
        return proxy.url
    return "socks5://" + proxy.url.split("://", 1)[1]


def telethon_proxy(proxy: Optional[ProxyConfig]) -> Optional[Tuple[Any, ...]]:
    """The ``(type, addr, port, rdns, username, password)`` tuple Telethon
    takes, or ``None`` to connect directly."""
    if proxy is None:
        return None
    return (
        "socks5" if proxy.scheme == "socks5h" else proxy.scheme,
        proxy.host,
        proxy.port,
        proxy.remote_dns,
        proxy.username,
        proxy.password,
    )


def pyrogram_proxy(proxy: Optional[ProxyConfig]) -> Optional[Dict[str, Any]]:
    """The proxy dict Pyrogram takes, or ``None`` to connect directly."""
    if proxy is None:
        return None
    return {
        # Pyrogram only knows socks5 and resolves no name remotely, so
        # socks5h degrades to socks5 there.
        "scheme": "socks5" if proxy.scheme == "socks5h" else proxy.scheme,
        "hostname": proxy.host,
        "port": proxy.port,
        "username": proxy.username,
        "password": proxy.password,
    }


def aiohttp_connector(proxy: Optional[ProxyConfig]) -> Optional[aiohttp.BaseConnector]:
    """A connector that tunnels socks traffic through ``proxy``.

    ``None`` for no proxy and for http/https proxies, which aiohttp only
    accepts per request (see :func:`aiohttp_request_proxy`). The caller
    owns the returned connector: pass it to a single session and let
    that session close it.
    """
    if proxy is None or proxy.scheme not in SOCKS_SCHEMES:
        return None
    from aiohttp_socks import ProxyConnector

    return ProxyConnector.from_url(_socks_url(proxy), rdns=proxy.remote_dns)


def aiohttp_request_proxy(proxy: Optional[ProxyConfig]) -> Optional[str]:
    """The per-request ``proxy=`` value for http/https proxies, else None."""
    if proxy is None or proxy.scheme not in HTTP_SCHEMES:
        return None
    return proxy.url


def discord_proxy_kwargs(proxy: Optional[ProxyConfig]) -> Dict[str, Any]:
    """The ``discord.Client`` options that route gateway and REST traffic
    through ``proxy``: its own ``proxy`` option for http(s), an aiohttp
    connector for socks."""
    if proxy is None:
        return {}
    if proxy.scheme in HTTP_SCHEMES:
        return {"proxy": proxy.url}
    connector = aiohttp_connector(proxy)
    return {"connector": connector}


def requests_session(proxy: Optional[ProxyConfig]) -> requests.Session:
    """A ``requests`` session routing http and https through ``proxy``."""
    session = requests.Session()
    if proxy is not None:
        session.proxies.update({"http": proxy.url, "https": proxy.url})
    return session


def apply_github_proxy(client: Any, proxy: Optional[ProxyConfig]) -> Any:
    """Route an already built PyGithub client through ``proxy``.

    PyGithub creates its ``requests`` connection class when the client is
    built, so the requester's connection class is swapped for one whose
    sessions carry the proxy. Scoped to this requester instance, unlike
    ``Requester.injectConnectionClasses``.
    """
    if proxy is None:
        return client
    from github.Requester import (
        HTTPRequestsConnectionClass,
        HTTPSRequestsConnectionClass,
    )

    request_proxies = {"http": proxy.url, "https": proxy.url}

    def proxied(base: Type[Any]) -> Type[Any]:
        class Proxied(base):  # type: ignore[misc, valid-type]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self.session.proxies.update(request_proxies)

        Proxied.__name__ = f"Proxied{base.__name__}"
        return Proxied

    requester = client._Github__requester
    scheme = requester._Requester__scheme
    base = (
        HTTPSRequestsConnectionClass
        if scheme == "https"
        else HTTPRequestsConnectionClass
    )
    requester._Requester__connectionClass = proxied(base)
    return client


def urllib3_proxy_manager(
    proxy: Optional[ProxyConfig],
) -> Optional[urllib3.PoolManager]:
    """A pool manager for plain ``urllib3`` callers, or ``None``."""
    if proxy is None:
        return None
    if proxy.scheme in SOCKS_SCHEMES:
        from urllib3.contrib.socks import SOCKSProxyManager

        return SOCKSProxyManager(_socks_url(proxy))
    return urllib3.ProxyManager(proxy.url)


# SOCKS5 replies that no retry can fix: the proxy's own rules forbid the
# target (0x02), it does not implement the command (0x07) or it cannot
# address that kind of host (0x08). Every other reply -- 0x01 general
# failure, 0x03 network unreachable, 0x04 host unreachable, 0x05
# connection refused, 0x06 TTL expired -- is the exit node failing to
# reach the target right now, which the next attempt usually finds fixed.
PERMANENT_SOCKS_REPLIES = frozenset({0x02, 0x07, 0x08})


def is_transient_proxy_failure(ex: BaseException) -> bool:
    """Whether a proxy failure may clear on the next attempt.

    A tunnel that is up but cannot reach the target answers a SOCKS5
    reply, and both ``python_socks`` (Telethon) and ``aiohttp_socks``
    (Discord and the metadata backends) turn that reply into a
    ``ProxyError`` that is not an ``OSError``. Callers that retry on
    ``ConnectionError`` and ``TimeoutError`` therefore treated "the exit
    node cannot reach Discord right now" as permanent: during a WARP
    hiccup ten Discord bots failed with "Host unreachable" and the boot
    was abandoned instead of retried. Only a reply the proxy itself rules
    out stays permanent.

    ``ProxyConnectionError`` and ``ProxyTimeoutError`` need no entry
    here: they are an ``OSError`` and a ``TimeoutError``, which the
    callers already retry.
    """
    if "ProxyError" not in {cls.__name__ for cls in type(ex).__mro__}:
        return False
    code = getattr(ex, "error_code", None)
    return code is None or code not in PERMANENT_SOCKS_REPLIES


def _on_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _unreachable_message(proxy: ProxyConfig, error: BaseException) -> str:
    message = f"proxy {proxy.display()} is unreachable ({error})"
    if _on_loopback(proxy.host):
        message += (
            "; 127.0.0.1 is the container itself when VulquantaFS runs in "
            "docker or podman -- point the proxy at the host instead "
            "(host.docker.internal with "
            "--add-host=host.docker.internal:host-gateway, the docker bridge "
            "ip, or --network host)"
        )
    elif proxy.host.lower() == "host.docker.internal" and isinstance(
        error, socket.gaierror
    ):
        message += (
            "; host.docker.internal does not resolve inside the container -- "
            "start the container with "
            "--add-host=host.docker.internal:host-gateway (or run it with "
            "--network host)"
        )
    return message


async def verify_proxy(proxy: ProxyConfig) -> None:
    """Check that the proxy accepts a TCP connection.

    Raises ``ConnectionError`` with an explanation when it does not. This
    is what the kill switch asks at startup; deeper failures (wrong
    credentials, a dead exit node) surface later as ordinary backend
    errors, still without a direct fallback.
    """
    writer: Optional[asyncio.StreamWriter] = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(proxy.host, proxy.port),
            timeout=VERIFY_TIMEOUT_SECONDS,
        )
    except (OSError, asyncio.TimeoutError) as ex:
        raise ConnectionError(_unreachable_message(proxy, ex)) from ex
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
