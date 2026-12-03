"""The startup report: system specs and the redacted configuration.

Logged before anything else the server does, so a console or a bug
report starts with the environment and the exact secret-free
configuration the server runs on -- including which proxy every
backend uses for its traffic and the public ip each tunnel exits from.
"""

import logging
import os
import platform
import re
import shutil
import socket
import tomllib
from typing import Any, Dict, List, Optional

import requests
import yaml

from vulquantafs.config import Config, MetadataType, ProxyConfig, get_config_file_path
from vulquantafs.utils.proxy import requests_session

logger = logging.getLogger(__name__)

# The service the public ip of every proxy is read from, like
# ``curl https://ifconfig.me``.
PUBLIC_IP_URL = "https://ifconfig.me"
PUBLIC_IP_TIMEOUT_SECONDS = 8.0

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

# The project mark, drawn in block letters, so the specs panel reads
# like fastfetch: logo on the left, facts on the right.
_LOGO = (
    "██╗   ██╗ ███████╗███████╗",
    "██║   ██║██╔════╝██╔════╝",
    "╚██╗ ██╔╝█████╗  ███████╗",
    " ╚████╔╝ ██╔══╝  ╚════██║",
    "  ╚═══╝  ██║     ███████║",
    "         ╚═╝     ╚══════╝",
    "        VulquantaFS",
)
_LOGO_WIDTH = max(len(line) for line in _LOGO)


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


def _meminfo() -> Dict[str, int]:
    fields: Dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r") as file:
            for line in file:
                name, _, rest = line.partition(":")
                if rest.strip():
                    fields[name.strip()] = int(rest.split()[0])
    except (OSError, ValueError, IndexError):
        return {}
    return fields


def _gib(kib: int) -> str:
    return f"{kib / (1024 * 1024):.1f} GiB"


def _cpu_model() -> Optional[str]:
    try:
        with open("/proc/cpuinfo", "r") as file:
            for line in file:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return None


def _uptime() -> Optional[str]:
    try:
        with open("/proc/uptime", "r") as file:
            seconds = int(float(file.read().split()[0]))
    except (OSError, ValueError, IndexError):
        return None
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _in_container() -> bool:
    return os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")


def _version() -> str:
    try:
        root = os.path.join(os.path.dirname(__file__), "..", "..")
        with open(os.path.join(root, "pyproject.toml"), "rb") as file:
            data = tomllib.load(file)
        return str(data["project"]["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        try:
            from importlib.metadata import version

            return version("vulquantafs")
        except Exception:
            return "unknown"


def system_specs() -> List[str]:
    """Every spec of the machine the server runs on, one per line."""
    lines = [
        f"host: {socket.gethostname()}"
        + (" (inside a container)" if _in_container() else ""),
        f"os: {_os_name()}",
        f"kernel: {platform.release()}",
        f"architecture: {platform.machine()}",
    ]
    cpu = _cpu_model()
    if cpu is not None:
        lines.append(f"cpu: {cpu}")
    lines.append(f"cpus: {os.cpu_count()}")
    memory = _meminfo()
    if memory:
        total = memory.get("MemTotal")
        available = memory.get("MemAvailable")
        if total is not None:
            value = _gib(total)
            if available is not None:
                value += f" ({_gib(available)} available)"
            lines.append(f"memory: {value}")
        swap = memory.get("SwapTotal")
        if swap:
            lines.append(f"swap: {_gib(swap)}")
    try:
        root = os.path.dirname(get_config_file_path()) or os.getcwd()
        usage = shutil.disk_usage(root)
        used = (usage.total - usage.free) / (1024**3)
        lines.append(
            f"disk ({root}): {used:.1f} GiB used, "
            f"{usage.free / (1024**3):.1f} GiB free of "
            f"{usage.total / (1024**3):.1f} GiB"
        )
    except OSError:
        pass
    uptime = _uptime()
    if uptime is not None:
        lines.append(f"uptime: {uptime}")
    lines.append(
        f"python: {platform.python_implementation()} {platform.python_version()}"
    )
    lines.append(f"vulquantafs: {_version()}")
    lines.append(f"config: {get_config_file_path()}")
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


def proxy_public_ip(proxy: ProxyConfig) -> str:
    """The public ip a tunnel exits from, read like
    ``curl https://ifconfig.me`` through the proxy itself; a failure
    names itself instead of guessing."""
    session = requests_session(proxy)
    try:
        response = session.get(
            PUBLIC_IP_URL,
            timeout=PUBLIC_IP_TIMEOUT_SECONDS,
            headers={"User-Agent": "curl/8"},
        )
        response.raise_for_status()
        ip = response.text.strip()
    except (requests.RequestException, OSError) as ex:
        return f"unavailable ({ex})"
    if not ip or len(ip) > 64 or "\n" in ip:
        return "unavailable (unexpected response)"
    return ip


def proxy_public_ip_lines(config: Config) -> List[str]:
    """One line per proxied platform: the tunnel's exit ip."""
    configured = config.network.configured
    lines = []
    for name in used_network_platforms(config):
        proxy = configured.get(name)
        if proxy is None:
            continue
        lines.append(f"{name} public ip: {proxy_public_ip(proxy)}")
    return lines


def _startup_specs(config: Config) -> List[str]:
    """The facts panel: specs, then routes and the tunnels' exit ips."""
    lines = system_specs()
    lines.append("")
    lines.append("outbound routes:")
    routes = outbound_routes(config)
    if not routes:
        lines.append("  (none configured)")
    else:
        lines.extend(f"  {line}" for line in routes)
        lines.extend(f"  {line}" for line in proxy_public_ip_lines(config))
    return lines


def render_startup_banner(config: Config) -> List[str]:
    """The logo and the facts side by side, fastfetch-style: one output
    line each, so every logger prefix stays intact."""
    specs = _startup_specs(config)
    rows: List[str] = []
    for index in range(max(len(_LOGO), len(specs))):
        logo = _LOGO[index] if index < len(_LOGO) else ""
        rows.append(f"{logo.ljust(_LOGO_WIDTH)}  {specs[index]}")
    return rows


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


def log_startup_report(config: Config) -> None:
    """Log the banner, the routes and the redacted config before
    anything else runs."""
    for line in render_startup_banner(config):
        logger.info(line)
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
