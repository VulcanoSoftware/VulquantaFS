"""The startup report: system specs and the redacted configuration.

Logged before anything else the server does, so a console or a bug
report starts with the environment and the exact secret-free
configuration the server runs on -- including which proxy every
backend uses for its traffic.
"""

import logging
import os
import platform
import re
import socket
from typing import Any, Dict, List, Optional

import yaml

from vulquantafs.config import Config, MetadataType, get_config_file_path

logger = logging.getLogger(__name__)

_REDACTED = "<redacted>"

# What counts as a secret by key name; mirrors the config generator's
# redaction. ``passphrase_env`` stays readable: it names where the
# secret lives, it is not the secret itself.
_SECRET_KEYS = (
    "api_hash",
    "access_token",
    "bot_tokens",
    "passphrase",
    "password",
    "secret",
    "tokens",
)

_PROXY_URL_WITH_PASSWORD = re.compile(
    r"^([a-z][a-z0-9+.-]*://)([^@/:\s]+):([^@\s]+)@", re.IGNORECASE
)


def _redact_secret_value(value: Any) -> Any:
    if isinstance(value, str):
        return _REDACTED if value.strip() else value
    if isinstance(value, list):
        return [
            _REDACTED if isinstance(item, str) and item.strip() else item
            for item in value
        ]
    return value


def redact_secrets(node: Any) -> Any:
    """Mask every credential in a parsed config, by key name or url shape.

    Key names stay intact so the report still reads as a config;
    non-empty secrets become ``<redacted>`` and a proxy url keeps its
    scheme, host and port but loses its password.
    """
    if isinstance(node, dict):
        redacted: Dict[Any, Any] = {}
        for key, value in node.items():
            if isinstance(key, str) and key in _SECRET_KEYS:
                redacted[key] = _redact_secret_value(value)
            elif isinstance(value, str):
                redacted[key] = _PROXY_URL_WITH_PASSWORD.sub(
                    rf"\g<1>\g<2>:{_REDACTED}@", value
                )
            else:
                redacted[key] = redact_secrets(value)
        return redacted
    if isinstance(node, list):
        return [redact_secrets(item) for item in node]
    return node


def used_network_platforms(config: Config) -> List[str]:
    """Platforms this deployment actually talks to."""
    used = [name for name in ("telegram", "discord") if config.uses_backend[name]]
    for filesystem in config.filesystems.values():
        for store in filesystem.metadata_stores:
            if store.type == MetadataType.GITHUB_REPO:
                used.append("github")
            elif store.type == MetadataType.GITLAB_REPO:
                used.append("gitlab")
    return used


def _total_memory() -> Optional[str]:
    try:
        with open("/proc/meminfo", "r") as file:
            for line in file:
                if line.startswith("MemTotal:"):
                    return f"{int(line.split()[1]) / (1024 * 1024):.1f} GiB"
    except (OSError, ValueError, IndexError):
        return None
    return None


def _os_name() -> str:
    name = f"{platform.system()} {platform.release()}"
    if hasattr(platform, "freedesktop_os_release"):
        try:
            pretty = platform.freedesktop_os_release().get("PRETTY_NAME")
        except OSError:
            pretty = None
        if pretty:
            name = f"{name} ({pretty})"
    return name


def _in_container() -> bool:
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def system_specs() -> List[str]:
    """One line per spec of the machine the server runs on."""
    lines = [
        f"host: {socket.gethostname()}"
        + (" (inside a container)" if _in_container() else ""),
        f"os: {_os_name()}",
        f"architecture: {platform.machine()}",
        f"cpus: {os.cpu_count()}",
    ]
    memory = _total_memory()
    if memory is not None:
        lines.append(f"memory: {memory}")
    lines.append(
        f"python: {platform.python_implementation()} " f"{platform.python_version()}"
    )
    return lines


def outbound_routes(config: Config) -> List[str]:
    """One line per backend: the proxy (scheme, ip:port) it uses, or a
    direct connection when the platform has none."""
    configured = config.network.configured
    lines = []
    for name in used_network_platforms(config):
        proxy = configured.get(name)
        if proxy is None:
            lines.append(f"{name}: direct connection (no proxy)")
        else:
            lines.append(f"{name}: via {proxy.display()}")
    return lines


def log_startup_report(config: Config) -> None:
    """Log the specs and the redacted config before anything else runs."""
    for line in system_specs():
        logger.info(line)
    logger.info("outbound routes:")
    for line in outbound_routes(config):
        logger.info("  %s", line)
    try:
        with open(get_config_file_path(), "r") as file:
            data = yaml.safe_load(file) or {}
    except OSError as ex:
        logger.info("config: could not re-read the file (%s)", ex)
        return
    redacted = yaml.safe_dump(
        redact_secrets(data), default_flow_style=False, sort_keys=False
    )
    logger.info("config (redacted):")
    for line in redacted.splitlines():
        logger.info("  %s", line)
