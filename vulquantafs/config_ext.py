# mypy: ignore-errors
# ruff: noqa
"""Additive configuration for issue #30: network proxies, memory budget, admins.

The main loader in :mod:`vulquantafs.config` stays untouched: existing
configurations keep loading exactly as before (unknown keys were always
ignored there). This module reads the same YAML file and extracts the
additive blocks:

    network:
      kill_switch: false            # optional default for every backend
      backends:
        telegram: {proxy: "socks5h://user:pass@host:1080", kill_switch: true}
        discord:  {proxy: "http://host:3128"}
        github:   {proxy: "https://host:8080"}
        gitlab:   {proxy: "socks4://host:1080"}

    vulquantafs:
      memory:
        max_mb: 512                 # optional soft budget in MiB
      users:
        alice: {password: "...", admin: true}

Semantics:

- Proxies are per service. A service without a ``proxy`` talks directly,
  exactly as before. A service *with* one only ever talks through it --
  there is no direct fallback anywhere (see :mod:`vulquantafs.netproxy`).
- ``kill_switch`` is per service (``network.kill_switch`` is only the
  default the per-backend flag overrides). With it on, startup verifies
  a real tunnel handshake and refuses to start when the proxy is down.
- ``memory.max_mb`` is a soft application-level budget, never an OS hard
  limit: reaching it defers/throttles new heavy work and logs, it does
  not kill the process (see :mod:`vulquantafs.memlimit`).
- ``admin: true`` (a real YAML boolean) marks a user as an outage
  administrator. Anything else -- including the string ``"false"`` --
  is rejected instead of being silently truthy.

:meth:`redact_config` is the single central redaction used for the
startup banner: keys whose name hints at a secret (``token`` covering
``token``/``tokens``/``bot_tokens``/``access_token``, ``password``,
``secret``, ``passphrase``, ``api_hash``, ...) have their values replaced,
and proxy URLs have their userinfo stripped.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Optional

from vulquantafs.netproxy import (
    SERVICES,
    ParsedProxy,
    parse_proxy,
    redact_proxy_url,
    validate_for_service,
)

__all__ = [
    "BackendNetwork",
    "ExtConfig",
    "load_ext_config",
    "MemoryConfig",
    "NetworkConfig",
    "parse_ext_config",
    "peek_raw_config",
    "REDACTED",
    "redact_config",
    "reset_cache_for_tests",
    "SERVICES",
]


@dataclass(frozen=True)
class BackendNetwork:
    proxy: Optional[str] = None
    kill_switch: bool = False

    def parsed(self) -> Optional[ParsedProxy]:
        return parse_proxy(self.proxy) if self.proxy else None


@dataclass
class NetworkConfig:
    backends: dict[str, BackendNetwork] = field(default_factory=dict)

    def for_service(self, service: str) -> BackendNetwork:
        return self.backends.get(service, BackendNetwork())


@dataclass(frozen=True)
class MemoryConfig:
    max_mb: Optional[int] = None

    @property
    def max_bytes(self) -> Optional[int]:
        return None if self.max_mb is None else self.max_mb * 1024 * 1024


@dataclass
class ExtConfig:
    network: NetworkConfig = field(default_factory=NetworkConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    admins: frozenset[str] = frozenset()
    raw: dict = field(default_factory=dict)

    def is_admin(self, username: Optional[str]) -> bool:
        return bool(username) and username in self.admins


def _strict_bool(value: object, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be true or false, got {value!r}")
    return value


def _app_block(data: dict) -> dict:
    """The ``vulquantafs:`` block, accepting the legacy block names."""
    for key in ("vulquantafs", "tgdcfs", "tgfs"):
        block = data.get(key)
        if isinstance(block, dict):
            return block
    return {}


def parse_ext_config(data: Optional[dict]) -> ExtConfig:
    """Validate the additive blocks of a raw config dict.

    Pure (no file/network access) so it is unit-testable and reusable for
    the startup banner. Raises ``ValueError`` with credential-free
    messages on anything malformed.
    """
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("configuration must be a mapping")
    app = _app_block(data)

    # -- memory budget -----------------------------------------------------
    memory_raw = app.get("memory")
    if memory_raw is None:
        memory_raw = {}
    if not isinstance(memory_raw, dict):
        raise ValueError("vulquantafs.memory must be a mapping")
    max_mb = memory_raw.get("max_mb")
    if max_mb is not None and (type(max_mb) is not int or max_mb <= 0):
        raise ValueError(
            "vulquantafs.memory.max_mb must be a positive integer (MiB) "
            "or omitted for no explicit budget"
        )
    memory = MemoryConfig(max_mb=max_mb)

    # -- administrators ------------------------------------------------------
    admins: set[str] = set()
    users_raw = app.get("users") or {}
    if isinstance(users_raw, dict):
        for username, entry in users_raw.items():
            if isinstance(entry, dict) and "admin" in entry:
                if _strict_bool(
                    entry["admin"], f"vulquantafs.users.{username}.admin"
                ):
                    admins.add(str(username))

    # -- network ---------------------------------------------------------------
    network_raw = data.get("network")
    if network_raw is None:
        network_raw = {}
    if not isinstance(network_raw, dict):
        raise ValueError("network must be a mapping")
    global_kill_switch = network_raw.get("kill_switch")
    if global_kill_switch is not None:
        _strict_bool(global_kill_switch, "network.kill_switch")
    backends_raw = network_raw.get("backends") or {}
    if not isinstance(backends_raw, dict):
        raise ValueError("network.backends must be a mapping")
    unknown = set(backends_raw) - set(SERVICES)
    if unknown:
        raise ValueError(
            f"network.backends: unknown service(s) {sorted(unknown)}; "
            f"available: {', '.join(SERVICES)}"
        )
    backends: dict[str, BackendNetwork] = {}
    for service, raw in backends_raw.items():
        if raw is None:
            raw = {}
        if isinstance(raw, str):
            raw = {"proxy": raw}
        if not isinstance(raw, dict):
            raise ValueError(f"network.backends.{service} must be a mapping")
        proxy = raw.get("proxy")
        if proxy is not None:
            if not isinstance(proxy, str) or not proxy.strip():
                raise ValueError(
                    f"network.backends.{service}.proxy must be a non-empty "
                    "url string or null"
                )
            parsed = parse_proxy(proxy)
            validate_for_service(str(service), parsed)
        kill_switch_raw = raw.get(
            "kill_switch",
            global_kill_switch if global_kill_switch is not None else False,
        )
        backends[str(service)] = BackendNetwork(
            proxy=proxy,
            kill_switch=_strict_bool(
                kill_switch_raw, f"network.backends.{service}.kill_switch"
            ),
        )
    return ExtConfig(
        network=NetworkConfig(backends=backends),
        memory=memory,
        admins=frozenset(admins),
        raw=data,
    )


# -- central redaction -------------------------------------------------------

REDACTED = "<redacted>"
# Substrings that mark a key as secret-bearing. ``token`` deliberately
# covers the singular bot ``token`` as well as ``tokens``/``bot_tokens``/
# ``access_token`` -- calving the singular case out was a real leak once.
_SECRET_MARKERS = (
    "token",
    "password",
    "secret",
    "passphrase",
    "api_hash",
    "access_token",
    "private_key",
    "credential",
)
# Keys that name where a secret lives rather than holding it.
_NEVER_REDACT_KEYS = frozenset({"passphrase_env"})


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return REDACTED if value.strip() else value
    if isinstance(value, list):
        return [
            REDACTED if isinstance(item, str) and item.strip() else redact_config(item)
            for item in value
        ]
    return redact_config(value)


def redact_config(node: Any) -> Any:
    """Deep-copy a config structure with every secret value redacted.

    The single place that decides what is secret, so the startup banner
    (and anything else printing configuration) cannot forget a field.
    Proxy URLs keep scheme/host/port but lose their userinfo. The return
    value mirrors the input's shape, hence ``Any``.
    """
    if isinstance(node, dict):
        redacted: dict = {}
        for key, value in node.items():
            lowered = str(key).lower()
            if lowered in _NEVER_REDACT_KEYS:
                redacted[key] = redact_config(value)
            elif lowered == "proxy" and isinstance(value, str):
                redacted[key] = redact_proxy_url(value)
            elif any(marker in lowered for marker in _SECRET_MARKERS):
                redacted[key] = _redact_value(value)
            else:
                redacted[key] = redact_config(value)
        return redacted
    if isinstance(node, list):
        return [redact_config(item) for item in node]
    return node


# -- loading (same file as the main loader, cached) ---------------------------

_cached_ext: Optional[ExtConfig] = None
_cached_raw: Optional[dict] = None


def config_file_path() -> str:
    """The YAML file the main loader reads (lazy import: no import cycles)."""
    from vulquantafs.config import CONFIG_FILE, DATA_DIR

    return os.path.expanduser(os.path.join(DATA_DIR, CONFIG_FILE))


def load_ext_config() -> ExtConfig:
    """Parse the additive blocks of the effective config file.

    A missing file yields defaults (the main loader reports the missing
    file itself, with its own message). Malformed additive blocks raise
    ``ValueError`` so startup fails loudly instead of half-applying
    network settings.
    """
    global _cached_ext, _cached_raw
    if _cached_ext is not None:
        return _cached_ext
    path = config_file_path()
    data: dict = {}
    if os.path.exists(path):
        import yaml

        with open(path, "r", encoding="utf-8") as handle:
            loaded = yaml.safe_load(handle)
        if isinstance(loaded, dict):
            data = loaded
    _cached_raw = data
    _cached_ext = parse_ext_config(data)
    return _cached_ext


def peek_raw_config() -> dict:
    """The raw config dict (for the redacted startup banner)."""
    if _cached_raw is None:
        load_ext_config()
    return _cached_raw or {}


def reset_cache_for_tests() -> None:
    global _cached_ext, _cached_raw
    _cached_ext = None
    _cached_raw = None
