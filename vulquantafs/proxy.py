"""Outbound proxy support, one proxy per service.

A deployment may have to reach Telegram, Discord, GitHub and GitLab
through different networks. The ``proxies:`` block names the proxies and
assigns one to each service; every outbound connection a service makes
then goes through it. The ``kill_switch`` turns a service fail-closed:
when its proxy is unreachable the service refuses to connect at all
instead of ever falling back to a direct connection.

Supported schemes: ``socks4``, ``socks5``, ``socks5h`` (socks5 with the
hostnames resolved by the proxy), ``http`` and ``https``.
"""

import logging
import socket
from dataclasses import dataclass, field
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

PROXY_SCHEMES = ("socks4", "socks5", "socks5h", "http", "https")

# Every service traffic may be routed for. The Telegram and Discord
# backends carry the file data; GitHub and GitLab are the metadata
# stores' API hosts.
SERVICE_NAMES = ("telegram", "discord", "github", "gitlab")

# Connect (TCP) budget for the kill-switch preflight, in seconds.
PROXY_PROBE_TIMEOUT = 5.0


class ProxyKillSwitchError(RuntimeError):
    """A kill-switched service could not reach its proxy.

    Raised instead of connecting directly: with the kill switch on, no
    traffic of the service may leave through the plain network.
    """


@dataclass
class ProxyEntry:
    """One named proxy: a scheme, an address and optional credentials."""

    name: str
    scheme: str
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None

    @property
    def url(self) -> str:
        """The proxy as a URL, credentials included when set."""
        auth = ""
        if self.username is not None or self.password is not None:
            auth = f"{self.username or ''}:{self.password or ''}@"
        return f"{self.scheme}://{auth}{self.host}:{self.port}"

    @property
    def masked(self) -> str:
        """The proxy for logs: address and scheme, credentials hidden."""
        return f"{self.scheme}://{self.host}:{self.port}"

    @property
    def _remote_dns(self) -> bool:
        """Whether hostnames are resolved by the proxy (``socks5h``)."""
        return self.scheme == "socks5h"

    @property
    def _socks_scheme(self) -> str:
        """The scheme the SOCKS-speaking libraries understand."""
        return "socks5" if self.scheme == "socks5h" else self.scheme

    @property
    def socks_url(self) -> str:
        """The proxy as a URL with the scheme normalized to socks4/5.

        ``socks5h`` is our spelling of socks5 with remote DNS; the
        connector libraries take the flag instead of the scheme.
        """
        auth = ""
        if self.username is not None or self.password is not None:
            auth = f"{self.username or ''}:{self.password or ''}@"
        return f"{self._socks_scheme}://{auth}{self.host}:{self.port}"

    @property
    def _is_socks(self) -> bool:
        return self.scheme.startswith("socks")

    def telethon_proxy(self) -> Dict[str, object]:
        """The proxy in Telethon's dict shape (python-socks based)."""
        proxy: Dict[str, object] = {
            "proxy_type": self._socks_scheme,
            "addr": self.host,
            "port": self.port,
            "rdns": self._remote_dns,
        }
        if self.username is not None:
            proxy["username"] = self.username
        if self.password is not None:
            proxy["password"] = self.password
        return proxy

    def pyrogram_proxy(self) -> Dict[str, object]:
        """The proxy in Pyrogram's dict shape."""
        proxy: Dict[str, object] = {
            "scheme": self._socks_scheme,
            "hostname": self.host,
            "port": self.port,
        }
        if self.username is not None:
            proxy["username"] = self.username
        if self.password is not None:
            proxy["password"] = self.password
        return proxy

    def aiohttp_proxy(self) -> Tuple[Optional[str], Optional[object]]:
        """The proxy for aiohttp's per-request ``proxy=`` arguments.

        aiohttp speaks only HTTP(S) proxies there; SOCKS goes through an
        ``aiohttp-socks`` connector instead, which the callers build from
        :attr:`url`. Returns ``(url, basic_auth)``.
        """
        if self._is_socks:
            return None, None
        auth = None
        if self.username is not None or self.password is not None:
            from aiohttp import BasicAuth

            auth = BasicAuth(self.username or "", self.password or "")
        return f"{self.scheme}://{self.host}:{self.port}", auth

    def requests_proxies(self) -> Dict[str, str]:
        """The proxy for requests-based clients (PyGitHub)."""
        return {"http": self.url, "https": self.url}

    def discord_proxy_kwargs(self) -> Dict[str, object]:
        """The proxy arguments for ``discord.Client``.

        An HTTP(S) proxy is passed the way discord.py forwards it to
        aiohttp; a SOCKS proxy needs an ``aiohttp-socks`` connector,
        which is built by the caller (it must be closed with the
        client).
        """
        if self._is_socks:
            return {}
        url, auth = self.aiohttp_proxy()
        kwargs: Dict[str, object] = {"proxy": url}
        if auth is not None:
            kwargs["proxy_auth"] = auth
        return kwargs

    def is_reachable(self, timeout: float = PROXY_PROBE_TIMEOUT) -> bool:
        """Whether a TCP connection to the proxy can be established."""
        try:
            with socket.create_connection((self.host, self.port), timeout=timeout):
                return True
        except OSError:
            return False


@dataclass
class ServiceProxy:
    """The proxy one service must use, and its kill-switch state."""

    service: str
    entry: ProxyEntry
    kill_switch: bool

    def assert_reachable(self) -> None:
        """Fail closed when the proxy is down and the kill switch is on.

        Without the kill switch an unreachable proxy only logs: the
        service is expected to fail on its own through the proxy.
        """
        if self.entry.is_reachable():
            return
        if self.kill_switch:
            raise ProxyKillSwitchError(
                f"kill switch for {self.service}: proxy "
                f"'{self.entry.name}' ({self.entry.masked}) is unreachable; "
                f"refusing to connect {self.service} without its proxy"
            )
        logger.warning(
            "Proxy '%s' for %s is unreachable; %s will fail until it is "
            "back (the kill switch is off, but no direct connection is "
            "ever attempted)",
            self.entry.name,
            self.service,
            self.service,
        )


@dataclass
class ProxySettings:
    """The whole ``proxies:`` block: entries and per-service assignments."""

    entries: Dict[str, ProxyEntry] = field(default_factory=dict)
    services: Dict[str, ServiceProxy] = field(default_factory=dict)
    kill_switch: bool = False

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> Optional["ProxySettings"]:
        if not data:
            return None
        entries: Dict[str, ProxyEntry] = {}
        for name, raw in (data.get("entries") or {}).items():
            if not isinstance(raw, dict):
                raise ValueError(f"proxies.entries.{name} must be a mapping")
            scheme = str(raw.get("scheme") or "").strip().lower()
            if scheme not in PROXY_SCHEMES:
                raise ValueError(
                    f"proxies.entries.{name}.scheme must be one of "
                    f"{', '.join(PROXY_SCHEMES)}, got {scheme!r}"
                )
            host = str(raw.get("host") or "").strip()
            if not host:
                raise ValueError(f"proxies.entries.{name}.host is required")
            try:
                port = int(str(raw.get("port")))
            except (TypeError, ValueError):
                raise ValueError(
                    f"proxies.entries.{name}.port must be a number, "
                    f"got {raw.get('port')!r}"
                ) from None
            if not 0 < port < 65536:
                raise ValueError(
                    f"proxies.entries.{name}.port must be between 1 and "
                    f"65535, got {port}"
                )
            username = raw.get("username")
            password = raw.get("password")
            entries[str(name)] = ProxyEntry(
                name=str(name),
                scheme=scheme,
                host=host,
                port=port,
                username=str(username) if username else None,
                password=str(password) if password else None,
            )
        global_kill_switch = bool(data.get("kill_switch", False))
        services: Dict[str, ServiceProxy] = {}
        for service, raw in (data.get("services") or {}).items():
            if service not in SERVICE_NAMES:
                raise ValueError(
                    f"proxies.services.{service}: unknown service, "
                    f"available: {', '.join(SERVICE_NAMES)}"
                )
            # Shorthand: ``telegram: main``. Full form: a mapping with the
            # proxy name and an optional per-service kill switch.
            if isinstance(raw, str):
                proxy_name, service_kill_switch = raw, global_kill_switch
            elif isinstance(raw, dict):
                proxy_name = str(raw.get("proxy") or "")
                service_kill_switch = bool(
                    raw.get("kill_switch", global_kill_switch)
                )
            else:
                raise ValueError(
                    f"proxies.services.{service} must be a proxy name or a "
                    f"mapping with 'proxy' and 'kill_switch'"
                )
            if proxy_name not in entries:
                raise ValueError(
                    f"proxies.services.{service}: proxy '{proxy_name}' is "
                    f"not defined in proxies.entries"
                )
            services[service] = ServiceProxy(
                service=service,
                entry=entries[proxy_name],
                kill_switch=service_kill_switch,
            )
        return cls(
            entries=entries,
            services=services,
            kill_switch=global_kill_switch,
        )

    def for_service(self, service: str) -> Optional[ServiceProxy]:
        """The proxy assignment of ``service``, or ``None`` when direct."""
        return self.services.get(service)

    def has_service(self, service: str) -> bool:
        return service in self.services


def active_service_proxy(service: str) -> Optional[ServiceProxy]:
    """The configured proxy for a service, resolved from the live config.

    For the call sites that only know a service name (the GitHub and
    GitLab metadata stores build their HTTP clients deep below the
    config object). Without a loadable config, or without an assignment
    for the service, traffic stays direct.
    """
    try:
        from vulquantafs.config import get_config

        config = get_config()
    except Exception:
        return None
    if config.proxies is None:
        return None
    return config.proxies.for_service(service)


def aiohttp_session_kwargs(assignment: ServiceProxy) -> Dict[str, object]:
    """``aiohttp.ClientSession`` arguments that route through the proxy.

    SOCKS proxies become a connector (aiohttp has no SOCKS support of
    its own; ``aiohttp-socks`` provides it); HTTP(S) proxies are applied
    per request instead, see :func:`aiohttp_request_kwargs`.
    """
    entry = assignment.entry
    if not entry._is_socks:
        return {}
    from aiohttp_socks import ProxyConnector

    return {"connector": ProxyConnector.from_url(
        entry.socks_url, rdns=entry._remote_dns
    )}


def aiohttp_request_kwargs(assignment: ServiceProxy) -> Dict[str, object]:
    """Per-request ``proxy=`` arguments for an HTTP(S) proxy."""
    url, auth = assignment.entry.aiohttp_proxy()
    kwargs: Dict[str, object] = {}
    if url is not None:
        kwargs["proxy"] = url
    if auth is not None:
        kwargs["proxy_auth"] = auth
    return kwargs


def pygithub_client(assignment: ServiceProxy, *args: object, **kwargs: object):
    """A PyGithub ``Github`` client whose HTTP traffic uses the proxy.

    PyGithub exposes no proxy option; its per-connection class builds a
    ``requests.Session`` internally, which understands every supported
    scheme (SOCKS via PySocks). The wiring is PyGithub-private, so a
    change there is caught: with the kill switch on this raises (never
    connect direct), without it the proxy is skipped with a warning.
    """
    from github import Github

    client = Github(*args, **kwargs)  # type: ignore[arg-type]
    try:
        _apply_pygithub_proxy(client, assignment)
    except AttributeError as ex:
        if assignment.kill_switch:
            raise ProxyKillSwitchError(
                f"kill switch for github: the proxy could not be installed "
                f"on the GitHub client ({ex}); refusing to connect without it"
            ) from ex
        logger.warning(
            "The GitHub proxy could not be installed (%s); continuing without",
            ex,
        )
    return client


def _apply_pygithub_proxy(client: object, assignment: ServiceProxy) -> None:
    requester = getattr(client, "requester")
    base_class = requester._Requester__connectionClass
    proxies = assignment.entry.requests_proxies()

    class _ProxiedConnection(base_class):  # type: ignore[misc, valid-type]
        def __init__(self, host, port=None, **kwargs):
            super().__init__(host, port, **kwargs)
            self.session.proxies.update(proxies)

    requester._Requester__connectionClass = _ProxiedConnection
