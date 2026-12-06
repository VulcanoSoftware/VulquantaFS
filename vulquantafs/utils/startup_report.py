"""The startup report: the environment, the routes and the redacted config.

Logged before the server starts, so a console or a bug report opens with
the machine it runs on, which tunnel every backend uses, and the exact
secret-free configuration that is in effect.
"""

import asyncio
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import tomllib
from typing import Any, Dict, List, Optional, Tuple

import requests
import yaml

from vulquantafs.config import Config, MetadataType, ProxyConfig, get_config_file_path
from vulquantafs.utils.proxy import requests_session

logger = logging.getLogger(__name__)

# Where the public ip of a proxy is read from, like ``curl ifconfig.me``.
PUBLIC_IP_URL = "https://ifconfig.me"
PUBLIC_IP_TIMEOUT_SECONDS = 8.0

REDACTED = "<redacted>"

# Credentials by key name, mirroring the config generator's redaction.
# ``*_env`` keys stay readable: they name where the secret lives.
SECRET_KEYS = frozenset(
    {
        "api_hash",
        "access_token",
        "bot_tokens",
        "passphrase",
        "password",
        "secret",
        "token",
        "tokens",
    }
)

_URL_CREDENTIALS = re.compile(
    r"(?P<scheme>[a-z][a-z0-9+.-]*://)(?P<user>[^@/:\s]+):(?P<secret>[^@\s]+)@",
    re.IGNORECASE,
)

LOGO = (
    "██╗   ██╗ ███████╗███████╗",
    "██║   ██║██╔════╝██╔════╝",
    "╚██╗ ██╔╝█████╗  ███████╗",
    " ╚████╔╝ ██╔══╝  ╚════██║",
    "  ╚═══╝  ██║     ███████║",
    "         ╚═╝     ╚══════╝",
    "          VulquantaFS",
)
LOGO_WIDTH = max(len(line) for line in LOGO)


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return REDACTED if value.strip() else value
    if isinstance(value, list):
        return [
            REDACTED if isinstance(item, str) and item.strip() else item
            for item in value
        ]
    return value


def redact_secrets(node: Any) -> Any:
    """Mask every credential in a parsed config.

    Key names stay intact so the dump still reads as a config; non-empty
    secrets become ``<redacted>`` and url credentials lose their
    password. Walks dicts and lists.
    """
    if isinstance(node, dict):
        redacted: Dict[Any, Any] = {}
        for key, value in node.items():
            if isinstance(key, str) and key in SECRET_KEYS:
                redacted[key] = _redact_value(value)
            elif isinstance(value, str):
                redacted[key] = _URL_CREDENTIALS.sub(
                    rf"\g<scheme>\g<user>:{REDACTED}@", value
                )
            else:
                redacted[key] = redact_secrets(value)
        return redacted
    if isinstance(node, list):
        return [redact_secrets(item) for item in node]
    return node


def used_network_platforms(config: Config) -> List[str]:
    """The platforms this deployment actually talks to, without repeats."""
    used: List[str] = []
    for name in ("telegram", "discord"):
        if config.uses_backend[name]:
            used.append(name)
    for filesystem in config.filesystems.values():
        for store in filesystem.metadata_stores:
            if store.type == MetadataType.GITHUB_REPO:
                platform = "github"
            elif store.type == MetadataType.GITLAB_REPO:
                platform = "gitlab"
            else:
                continue
            if platform not in used:
                used.append(platform)
    return used


def outbound_routes(config: Config) -> List[str]:
    """One line per backend: its proxy, or a direct connection."""
    configured = config.network.configured
    lines = []
    for name in used_network_platforms(config):
        proxy = configured.get(name)
        lines.append(
            f"{name}: direct connection (no proxy)"
            if proxy is None
            else f"{name}: via {proxy.display()}"
        )
    return lines


def _read_first(paths: Tuple[str, ...]) -> Optional[str]:
    for path in paths:
        try:
            with open(path, "r") as file:
                return file.read()
        except OSError:
            continue
    return None


def _meminfo() -> Dict[str, int]:
    contents = _read_first(("/proc/meminfo",))
    if contents is None:
        return {}
    fields: Dict[str, int] = {}
    for line in contents.splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if not parts:
            continue
        try:
            fields[name.strip()] = int(parts[0])
        except ValueError:
            continue
    return fields


def _gib(kib: int) -> str:
    return f"{kib / (1024 * 1024):.1f} GiB"


def _cpu_model() -> Optional[str]:
    contents = _read_first(("/proc/cpuinfo",))
    if contents is not None:
        for key in ("model name", "Model", "Hardware"):
            for line in contents.splitlines():
                if line.startswith(key):
                    return line.split(":", 1)[1].strip()
    return platform.processor() or None


def _cpu_topology() -> Optional[Tuple[int, int]]:
    """(cores, threads) when /proc/cpuinfo names them, else None."""
    contents = _read_first(("/proc/cpuinfo",))
    if contents is None:
        return None
    cores = set()
    sockets = set()
    for line in contents.splitlines():
        if line.startswith("cpu cores"):
            cores.add(line.split(":", 1)[1].strip())
        elif line.startswith("physical id"):
            sockets.add(line.split(":", 1)[1].strip())
    if len(cores) != 1 or not (threads := os.cpu_count()):
        return None
    try:
        return int(cores.pop()) * max(len(sockets), 1), threads
    except ValueError:
        return None


def _cgroup_memory_limit() -> Optional[int]:
    """The container's memory cap in bytes, when one is set."""
    for path, unlimited in (
        ("/sys/fs/cgroup/memory.max", "max"),
        ("/sys/fs/cgroup/memory/memory.limit_in_bytes", str(1 << 60)),
    ):
        try:
            with open(path, "r") as file:
                value = file.read().strip()
        except OSError:
            continue
        try:
            limit = int(value)
        except ValueError:
            continue
        if limit < (1 << 60):
            return limit
    return None


def _uptime() -> Optional[str]:
    contents = _read_first(("/proc/uptime",))
    if contents is None:
        return None
    try:
        seconds = int(float(contents.split()[0]))
    except (ValueError, IndexError):
        return None
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _os_name() -> str:
    name = f"{platform.system()} {platform.release()}"
    try:
        pretty = platform.freedesktop_os_release().get("PRETTY_NAME")
    except (AttributeError, OSError):
        pretty = None
    return f"{name} ({pretty})" if pretty else name


def _version() -> str:
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    try:
        with open(os.path.join(root, "pyproject.toml"), "rb") as file:
            return str(tomllib.load(file)["project"]["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        try:
            from importlib.metadata import version

            return version("vulquantafs")
        except Exception:
            return "unknown"


def _commit() -> str:
    """The commit this build runs: baked in by the images, else git."""
    baked = os.environ.get("VULQUANTAFS_COMMIT", "").strip()
    if baked:
        return baked[:12]
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    try:
        result = subprocess.run(  # noqa: S603 -- static argv
            [shutil.which("git") or "git", "rev-parse", "--short=12", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def system_specs() -> List[str]:
    """Every fact about the machine, one per line."""
    in_container = os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")
    lines = [
        f"host: {socket.gethostname()}" + (" (container)" if in_container else ""),
        f"os: {_os_name()}",
        f"architecture: {platform.machine()}",
    ]
    if cpu := _cpu_model():
        lines.append(f"cpu: {cpu}")
    topology = _cpu_topology()
    if topology is not None and topology[0] != topology[1]:
        lines.append(f"cpus: {topology[1]} threads, {topology[0]} cores")
    else:
        lines.append(f"cpus: {os.cpu_count()}")
    memory = _meminfo()
    if total := memory.get("MemTotal"):
        value = _gib(total)
        if available := memory.get("MemAvailable"):
            value += f" ({_gib(available)} available)"
        lines.append(f"memory: {value}")
    if limit := _cgroup_memory_limit():
        lines.append(f"memory limit: {limit / (1024**3):.1f} GiB")
    if swap := memory.get("SwapTotal"):
        lines.append(f"swap: {_gib(swap)}")
    try:
        root = os.path.dirname(get_config_file_path()) or os.getcwd()
        usage = shutil.disk_usage(root)
        lines.append(
            f"disk ({root}): {usage.free / (1024**3):.1f} GiB free "
            f"of {usage.total / (1024**3):.1f} GiB"
        )
    except OSError:
        pass
    if uptime := _uptime():
        lines.append(f"uptime: {uptime}")
    lines.append(
        f"python: {platform.python_implementation()} {platform.python_version()}"
    )
    lines.append(f"vulquantafs: {_version()} ({_commit()})")
    lines.append(f"config: {get_config_file_path()}")
    return lines


def render_startup_banner(config: Config) -> List[str]:
    """The logo and the specs side by side, one output line per row."""
    specs = system_specs() + ["", "outbound routes:"]
    routes = outbound_routes(config)
    specs += [f"  {line}" for line in routes] if routes else ["  (none configured)"]
    rows = []
    for index in range(max(len(LOGO), len(specs))):
        logo = LOGO[index] if index < len(LOGO) else ""
        specs_line = specs[index] if index < len(specs) else ""
        rows.append(f"{logo.ljust(LOGO_WIDTH)}  {specs_line}".rstrip())
    return rows


def log_startup_report(config: Config) -> None:
    """Log the banner and the redacted configuration."""
    for line in render_startup_banner(config):
        logger.info(line)
    path = get_config_file_path()
    if not path:
        return
    try:
        with open(path, "r") as file:
            data = yaml.safe_load(file) or {}
    except (OSError, yaml.YAMLError) as ex:
        logger.info("config: could not re-read the file (%s)", ex)
        return
    logger.info("config (redacted):")
    for line in yaml.safe_dump(
        redact_secrets(data), default_flow_style=False, sort_keys=False
    ).splitlines():
        logger.info("  %s", line)


def proxy_public_ip(proxy: ProxyConfig) -> str:
    """The public ip a tunnel exits from, read through the proxy itself."""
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
    except Exception as ex:  # requests wraps anything, but never hang a boot
        return f"unavailable ({type(ex).__name__})"
    finally:
        session.close()
    if not ip or len(ip) > 64 or "\n" in ip:
        return "unavailable (unexpected response)"
    return ip


def _egress_lines(config: Config) -> List[str]:
    configured = config.network.configured
    return [
        f"{platform} public ip: {proxy_public_ip(proxy)}"
        for platform in used_network_platforms(config)
        if (proxy := configured.get(platform)) is not None
    ]


async def log_proxy_egress(config: Config) -> None:
    """Log the exit ip of every proxy in use.

    Runs on a worker thread: it is a network round trip per proxy and must
    not delay the event loop.
    """
    if not config.network.configured:
        return
    for line in await asyncio.to_thread(_egress_lines, config):
        logger.info(line)
