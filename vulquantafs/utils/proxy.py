"""Proxy plumbing for the backends.

Each platform can name a proxy in ``network.backends`` (see
``NetworkConfig``); the helpers here turn that one ``ProxyConfig`` into
the tunnel each client library expects, so every connection to a
backend -- Telegram, Discord, GitHub, GitLab -- runs through the same
configured proxy and never falls back to a direct connection.
"""

import asyncio
import ipaddress
import logging
import socket
from typing import Any, Dict, Optional, Tuple, Type

import aiohttp
import requests
import urllib3
from python_socks import ProxyError

from vulquantafs.config import ProxyConfig

logger = logging.getLogger(__name__)

VERIFY_TIMEOUT_SECONDS = 10.0

# RFC 1928 SOCKS replies that describe a misconfiguration rather than an
# outage: 0x02 connection not allowed by ruleset, 0x07 command not
# supported, 0x08 address type not supported. Every other reply -- host
# unreachable, network unreachable, refused, TTL expired, general failure
# -- can clear on its own and counts as transient.
SOCKS_PERMANENT_REPLY_CODES = frozenset({0x02, 0x07, 0x08})

# The tunnel schemes the client stacks actually speak. Telethon and
# Pyrogram ride python-socks, which knows socks4/socks5 and plain http
# but no TLS-to-the-proxy "https" scheme; aiohttp (Discord, the GitLab
# REST session) likewise only accepts http-style proxies at request
# level. Only the requests/urllib3 stack behind the GitHub metadata
# stores tunnels through an https proxy.
SOCKS_AND_HTTP_SCHEMES = ("socks4", "socks5", "socks5h", "http")
ALL_PROXY_SCHEMES = SOCKS_AND_HTTP_SCHEMES + ("https",)

PLATFORM_PROXY_SCHEMES = {
    "telegram": SOCKS_AND_HTTP_SCHEMES,
    "discord": SOCKS_AND_HTTP_SCHEMES,
    "github": ALL_PROXY_SCHEMES,
    "gitlab": SOCKS_AND_HTTP_SCHEMES,
}


def is_transient_proxy_error(ex: BaseException) -> bool:
    """Whether a SOCKS proxy failure can clear on its own.

    The Telegram and Discord logins retry transient failures: a proxy
    that answers a SOCKS failure reply such as ``Host unreachable`` is
    an outage, not a config error, and the retry loop may outlive it.
    Only the replies that no retry can fix -- a ruleset forbidding the
    connection, a command or address type the proxy cannot speak --
    stay fatal. Other failure shapes (the TCP connect to the proxy
    itself, a timeout) surface as ``ConnectionError``/``TimeoutError``
    and were already treated as transient by the callers.
    """
    if not isinstance(ex, ProxyError):
        return False
    return getattr(ex, "error_code", None) not in SOCKS_PERMANENT_REPLY_CODES


def validate_platform_proxy(platform: str, proxy: ProxyConfig) -> None:
    """Reject a proxy whose scheme the platform's client stack cannot
    speak.

    Raising here -- at startup, with the platform's name attached --
    beats the libraries' own errors later: Telethon would fail every
    connect with a bare ``Unknown proxy protocol type``, aiohttp a
    bare ``ValueError``, and none of them ever fall back to a direct
    connection, so the backend would simply never come up.
    """
    supported = PLATFORM_PROXY_SCHEMES[platform]
    if proxy.scheme not in supported:
        raise ValueError(
            f"the {platform} backend cannot speak {proxy.scheme} proxies "
            f"(supported: {', '.join(supported)}); use socks5, socks5h, "
            "socks4 or http instead"
        )


def _proxy_on_loopback(host: str) -> bool:
    """Whether ``host`` is a loopback address (or the name ``localhost``)."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def telethon_proxy(proxy: Optional[ProxyConfig]) -> Optional[Tuple[Any, ...]]:
    """The ``(proxy_type, addr, port, rdns, username, password)`` tuple
    Telethon accepts, or ``None`` to connect directly."""
    if proxy is None:
        return None
    return (
        # python-socks knows no socks5h type; rdns=True below already
        # resolves the target hostname at the proxy, which is what
        # socks5h means.
        "socks5" if proxy.scheme == "socks5h" else proxy.scheme,
        proxy.host,
        proxy.port,
        True,
        proxy.username,
        proxy.password,
    )


def pyrogram_proxy(proxy: Optional[ProxyConfig]) -> Optional[Dict[str, Any]]:
    """The proxy dict Pyrogram expects, or ``None`` to connect directly."""
    if proxy is None:
        return None
    return {
        # Pyrogram only knows socks5; it has no remote-dns switch, so
        # socks5h falls back to plain socks5 there.
        "scheme": "socks5" if proxy.scheme == "socks5h" else proxy.scheme,
        "hostname": proxy.host,
        "port": proxy.port,
        "username": proxy.username,
        "password": proxy.password,
    }


def aiohttp_connector(proxy: Optional[ProxyConfig]) -> Optional[aiohttp.BaseConnector]:
    """A session connector that tunnels socks traffic through ``proxy``, or
    ``None``.

    http/https proxies cannot ride the connector -- ``aiohttp-socks`` does
    not know the ``https`` scheme -- so they go per-request through
    :func:`aiohttp_request_proxy` instead.
    """
    if proxy is None or proxy.scheme not in ("socks4", "socks5", "socks5h"):
        return None
    from aiohttp_socks import ProxyConnector

    if proxy.scheme == "socks5h":
        # aiohttp-socks parses no socks5h scheme; socks5 with rdns is it.
        return ProxyConnector.from_url(
            proxy.url.replace("socks5h://", "socks5://", 1), rdns=True
        )
    return ProxyConnector.from_url(proxy.url)


def aiohttp_request_proxy(proxy: Optional[ProxyConfig]) -> Optional[str]:
    """The per-request ``proxy=`` value for http/https proxies, or ``None``.

    aiohttp only accepts http-style proxies at request level, which is
    exactly the split: socks goes through the connector, http/https
    through this.
    """
    if proxy is None or proxy.scheme not in ("http", "https"):
        return None
    return proxy.url


def discord_proxy_kwargs(proxy: Optional[ProxyConfig]) -> Dict[str, Any]:
    """The ``discord.Client`` options that route its gateway and REST
    calls through ``proxy``.

    An http/https proxy goes through discord.py's own ``proxy`` option;
    a socks proxy needs a connector instead, because aiohttp only
    accepts http proxies as request-level proxies.
    """
    if proxy is None:
        return {}
    if proxy.scheme in ("http", "https"):
        return {"proxy": proxy.url}
    return {"connector": aiohttp_connector(proxy)}


def requests_session(proxy: Optional[ProxyConfig]) -> requests.Session:
    """A ``requests`` session that tunnels through ``proxy``."""
    session = requests.Session()
    if proxy is not None:
        session.proxies.update({"http": proxy.url, "https": proxy.url})
    return session


def apply_github_proxy(client: Any, proxy: Optional[ProxyConfig]) -> Any:
    """Route a constructed PyGithub client through ``proxy``.

    PyGithub builds its ``requests`` connection classes at client
    construction, so the proxy goes in right after: the requester's
    connection class is swapped for one whose sessions carry the proxy.
    """
    if proxy is None:
        return client
    from github.Requester import (
        HTTPRequestsConnectionClass,
        HTTPSRequestsConnectionClass,
    )

    proxies = {"http": proxy.url, "https": proxy.url}

    def proxied(base: Type[Any]) -> Type[Any]:
        class Proxied(base):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self.session.proxies.update(proxies)

        return Proxied

    requester = client._Github__requester
    scheme = requester._Requester__scheme
    requester._Requester__connectionClass = proxied(
        HTTPSRequestsConnectionClass
        if scheme == "https"
        else HTTPRequestsConnectionClass
    )
    return client


def urllib3_proxy_manager(
    proxy: Optional[ProxyConfig],
) -> Optional[urllib3.PoolManager]:
    """A pool manager for plain ``urllib3`` callers, or ``None``."""
    if proxy is None:
        return None
    if proxy.scheme in ("socks4", "socks5", "socks5h"):
        from urllib3.contrib.socks import SOCKSProxyManager

        return SOCKSProxyManager(proxy.url)
    return urllib3.ProxyManager(proxy.url)


async def verify_proxy(proxy: ProxyConfig) -> None:
    """Check the proxy itself is reachable.

    The kill switch calls this at startup: when the proxy does not even
    accept a TCP connection, the server stops instead of coming up and
    pushing traffic past the broken tunnel. Deeper failures (wrong
    credentials, dead exit node) surface afterwards as ordinary backend
    errors -- again without any direct fallback.
    """
    writer = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(proxy.host, proxy.port),
            timeout=VERIFY_TIMEOUT_SECONDS,
        )
    except (OSError, asyncio.TimeoutError) as ex:
        message = f"proxy {proxy.display()} is unreachable ({ex})"
        if _proxy_on_loopback(proxy.host):
            # Inside a container 127.0.0.1 is the container itself, and a
            # proxy on the host's loopback is then never reachable.
            message += (
                "; 127.0.0.1 is the container itself when the server runs "
                "in docker or podman -- point the proxy at the host instead "
                "(host.docker.internal with "
                "--add-host=host.docker.internal:host-gateway, the docker "
                "bridge ip, or --network host)"
            )
        elif proxy.host.lower() == "host.docker.internal" and isinstance(
            ex, socket.gaierror
        ):
            # The name only resolves when the run command maps it to the
            # host; without that flag the lookup fails before any proxy
            # is ever contacted.
            message += (
                "; host.docker.internal does not resolve inside the "
                "container -- start the container with "
                "--add-host=host.docker.internal:host-gateway (or run it "
                "with --network host)"
            )
        raise ConnectionError(message) from ex
    finally:
        if writer is not None:
            writer.close()
