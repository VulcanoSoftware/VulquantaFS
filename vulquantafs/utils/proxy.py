"""Run every backend connection through the proxy of its platform.

Each helper turns one :class:`ProxyConfig` into what a particular client
library expects. ``None`` always means "connect directly", exactly as
before. Once a proxy is given there is no direct fallback: in particular
the ``HTTP(S)_PROXY`` and ``NO_PROXY`` environment variables, which
``requests`` would otherwise prefer over the configured proxy, are not
consulted.
"""

import asyncio
import logging
import ssl
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import aiohttp
import requests
from aiohttp_socks import ProxyConnector, ProxyType
from python_socks import ProxyError as SocksProxyError
from python_socks import ProxyType as TunnelType
from python_socks.async_.asyncio.v2 import Proxy as Tunnel

from vulquantafs.config import Config, MetadataType, ProxyConfig
from vulquantafs.utils.redact import redact_text

logger = logging.getLogger(__name__)

# SOCKS5 replies that retrying cannot change: 0x02 the ruleset forbids the
# connection, 0x07 command not supported, 0x08 address type not supported.
# Every other reply (host or network unreachable, refused, TTL expired, a
# general failure) can pass, and so can a proxy that is not up yet.
PERMANENT_SOCKS_CODES = frozenset({0x02, 0x07, 0x08})


def is_transient_proxy_error(ex: BaseException) -> bool:
    """Whether ``ex`` is a SOCKS proxy failure that a retry may get past.

    ``False`` also for errors that are not the proxy's at all.
    """
    if isinstance(ex, SocksProxyError):
        return ex.error_code not in PERMANENT_SOCKS_CODES
    # python_socks' ProxyConnectionError / ProxyTimeoutError are OSError and
    # TimeoutError, which the callers already treat as transient.
    return False


VERIFY_TIMEOUT_SECONDS = 10.0

# (host, port, is_tls) endpoints that prove a tunnel reaches its platform;
# one that answers is enough.
Target = Tuple[str, int, bool]

TELEGRAM_TARGETS: List[Target] = [
    ("149.154.167.51", 443, True),
    ("149.154.175.53", 443, True),
    ("91.108.56.130", 443, True),
]
DISCORD_TARGETS: List[Target] = [("discord.com", 443, True)]
GITHUB_TARGETS: List[Target] = [("api.github.com", 443, True)]


def _socks_type(proxy: ProxyConfig) -> str:
    return "socks5" if proxy.scheme == "socks5h" else proxy.scheme


# -- Telegram ---------------------------------------------------------------


def telethon_proxy(proxy: Optional[ProxyConfig]) -> Optional[Dict[str, Any]]:
    """Telethon's ``proxy=`` option (``https`` is refused by the config)."""
    if proxy is None:
        return None
    return {
        "proxy_type": _socks_type(proxy),
        "addr": proxy.host,
        "port": proxy.port,
        "rdns": proxy.scheme == "socks5h",
        "username": proxy.username,
        "password": proxy.password,
    }


def pyrogram_proxy(proxy: Optional[ProxyConfig]) -> Optional[Dict[str, Any]]:
    """Pyrogram's ``proxy=`` option (``https`` is refused by the config)."""
    if proxy is None:
        return None
    return {
        "scheme": _socks_type(proxy),
        "hostname": proxy.host,
        "port": proxy.port,
        "username": proxy.username,
        "password": proxy.password,
    }


# -- aiohttp (Discord, GitLab document store) -------------------------------


def aiohttp_connector(
    proxy: Optional[ProxyConfig], **kwargs: Any
) -> Optional[aiohttp.BaseConnector]:
    """The session connector for a socks proxy, otherwise ``None``.

    Must be called with a running event loop.
    """
    if proxy is None or not proxy.is_socks:
        return None
    return ProxyConnector(
        proxy_type=ProxyType.SOCKS4 if proxy.scheme == "socks4" else ProxyType.SOCKS5,
        host=proxy.host,
        port=proxy.port,
        username=proxy.username,
        password=proxy.password,
        rdns=proxy.scheme == "socks5h",
        **kwargs,
    )


def aiohttp_request_proxy(proxy: Optional[ProxyConfig]) -> Optional[str]:
    """The per-request ``proxy=`` for an http(s) proxy, otherwise ``None``."""
    if proxy is None or proxy.is_socks:
        return None
    return proxy.url()


def discord_client_options(proxy: Optional[ProxyConfig]) -> Dict[str, Any]:
    """``discord.Client`` options that cover its gateway, REST and CDN."""
    if proxy is None:
        return {}
    if proxy.is_socks:
        # limit=0 is what discord.py uses for its own connector.
        return {"connector": aiohttp_connector(proxy, limit=0)}
    return {"proxy": proxy.url()}


# -- requests (GitHub, GitLab tree store) -----------------------------------


class ProxiedSession(requests.Session):
    """A ``requests`` session that always uses its configured proxy.

    The environment still supplies things like ``REQUESTS_CA_BUNDLE``; only
    its proxy variables are overruled.
    """

    def __init__(self, proxy: ProxyConfig):
        super().__init__()
        url = proxy.url()
        self.proxies = {"http": url, "https": url}

    def merge_environment_settings(
        self, url: Any, proxies: Any, stream: Any, verify: Any, cert: Any
    ) -> Any:
        settings = super().merge_environment_settings(
            url, proxies, stream, verify, cert
        )
        settings["proxies"] = dict(self.proxies)
        return settings

    def rebuild_proxies(self, prepared_request: Any, proxies: Any) -> Any:
        # Called on redirects, where requests would consult the environment.
        prepared_request.headers.pop("Proxy-Authorization", None)
        return dict(self.proxies)


def requests_session(proxy: ProxyConfig) -> requests.Session:
    return ProxiedSession(proxy)


def apply_github_proxy(client: Any, proxy: Optional[ProxyConfig]) -> Any:
    """Route a freshly built PyGithub client through ``proxy``.

    PyGithub has no proxy option, so the connection classes of this one
    client are replaced. Should a future PyGithub rename those internals,
    this raises instead of quietly connecting directly.
    """
    if proxy is None:
        return client

    requester = client.requester
    names = (
        "_Requester__httpConnectionClass",
        "_Requester__httpsConnectionClass",
        "_Requester__connectionClass",
        "_Requester__scheme",
    )
    if not all(hasattr(requester, name) for name in names):
        raise RuntimeError(
            "this PyGithub version cannot be pointed at a proxy; refusing to "
            "connect to GitHub directly"
        )

    def proxied(base: Any, via: ProxyConfig) -> Any:
        class ProxiedConnection(base):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                original: requests.Session = getattr(self, "session")
                session = requests_session(via)
                session.auth = original.auth
                for prefix, adapter in original.adapters.items():
                    session.mount(prefix, adapter)
                setattr(self, "session", session)

        return ProxiedConnection

    http = proxied(requester._Requester__httpConnectionClass, proxy)
    https = proxied(requester._Requester__httpsConnectionClass, proxy)
    requester._Requester__httpConnectionClass = http
    requester._Requester__httpsConnectionClass = https
    requester._Requester__connectionClass = (
        https if requester._Requester__scheme == "https" else http
    )
    return client


# -- kill switch ------------------------------------------------------------


def network_targets(config: Config) -> Dict[str, List[Target]]:
    """The platforms this deployment talks to, with an endpoint for each."""
    targets: Dict[str, List[Target]] = {}
    if config.uses_backend["telegram"]:
        targets["telegram"] = TELEGRAM_TARGETS
    if config.uses_backend["discord"]:
        targets["discord"] = DISCORD_TARGETS
    for filesystem in config.filesystems.values():
        for store in filesystem.metadata_stores:
            if store.type == MetadataType.GITHUB_REPO:
                targets["github"] = GITHUB_TARGETS
            elif store.type == MetadataType.GITLAB_REPO and store.gitlab_repo:
                url = urlsplit(store.gitlab_repo.base_url)
                tls = url.scheme != "http"
                target = (url.hostname or "", url.port or (443 if tls else 80), tls)
                known = targets.setdefault("gitlab", [])
                if target not in known:
                    known.append(target)
    return targets


async def _open_tunnel(proxy: ProxyConfig, target: Target) -> None:
    host, port, tls = target
    if not proxy.is_socks and not tls:
        # Plain http is forwarded rather than tunnelled, and many proxies
        # refuse CONNECT to such a port: only the proxy itself is checked.
        _, writer = await asyncio.open_connection(proxy.host, proxy.port)
        writer.close()
        return
    kind = {
        "socks4": TunnelType.SOCKS4,
        "socks5": TunnelType.SOCKS5,
        "socks5h": TunnelType.SOCKS5,
    }.get(proxy.scheme, TunnelType.HTTP)
    tunnel = Tunnel(
        kind,
        proxy.host,
        proxy.port,
        username=proxy.username,
        password=proxy.password,
        rdns=proxy.scheme != "socks4",
        proxy_ssl=ssl.create_default_context() if proxy.scheme == "https" else None,
    )
    stream = await tunnel.connect(dest_host=host, dest_port=port)
    await stream.close()


async def verify_proxy(proxy: ProxyConfig, targets: List[Target]) -> None:
    """Open a connection through ``proxy`` to one of ``targets``.

    This catches a dead proxy, wrong credentials and a proxy that cannot
    reach the platform. Raises ``ConnectionError``.
    """
    failure = "no endpoint to try"
    for target in targets:
        try:
            await asyncio.wait_for(_open_tunnel(proxy, target), VERIFY_TIMEOUT_SECONDS)
            return
        except Exception as ex:  # the socks libraries share no base class
            reason = redact_text(str(ex)) or type(ex).__name__
            failure = f"{target[0]}:{target[1]}: {reason}"
    hint = ""
    if proxy.host in ("localhost", "::1") or proxy.host.startswith("127."):
        hint = (
            "; inside a container a loopback address is the container itself, "
            "use host.docker.internal for a proxy on the Docker host"
        )
    elif proxy.host == "host.docker.internal":
        hint = (
            "; the container needs --add-host=host.docker.internal:host-gateway "
            "and the proxy has to listen on an address the container can reach"
        )
    raise ConnectionError(failure + hint)


async def check_kill_switch(config: Config) -> None:
    """With the kill switch on, stop the start-up on a broken tunnel."""
    if not config.network.kill_switch:
        return
    checks = [
        (platform, proxy, targets)
        for platform, targets in network_targets(config).items()
        if (proxy := config.network.proxy_for(platform)) is not None
    ]
    if not checks:
        logger.warning(
            "network.kill_switch is on, but no platform in use has a proxy: "
            "nothing is protected"
        )
        return
    results = await asyncio.gather(
        *(verify_proxy(proxy, targets) for _, proxy, targets in checks),
        return_exceptions=True,
    )
    failures = []
    for (platform, proxy, _), result in zip(checks, results):
        if isinstance(result, BaseException):
            failures.append(f"{platform} via {proxy.display()}: {result}")
        else:
            logger.info(
                "Kill switch check passed: %s via %s", platform, proxy.display()
            )
    if failures:
        raise SystemExit(
            "kill_switch is on and a proxy does not work, refusing to start: "
            + " | ".join(failures)
        )
