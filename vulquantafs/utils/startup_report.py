"""The first thing in the log: the machine and the secret-free config."""

import logging
import os
import platform
import shutil
import socket
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from vulquantafs.config import Config, ProxyConfig, get_config_file_path
from vulquantafs.utils.proxy import network_targets, requests_session
from vulquantafs.utils.redact import redact_secrets, redact_text

logger = logging.getLogger(__name__)

# Asked through each proxy, like ``curl https://ifconfig.me``. Never asked
# without a proxy: a direct deployment contacts no third party.
PUBLIC_IP_URL = "https://ifconfig.me/ip"
PUBLIC_IP_TIMEOUT_SECONDS = 8.0

REPO_ROOT = Path(__file__).resolve().parents[2]

LOGO = (
    "██╗   ██╗███████╗███████╗",
    "██║   ██║██╔════╝██╔════╝",
    "██║   ██║█████╗  ███████╗",
    "╚██╗ ██╔╝██╔══╝  ╚════██║",
    " ╚████╔╝ ██║     ███████║",
    "  ╚═══╝  ╚═╝     ╚══════╝",
    "       VulquantaFS",
)
LOGO_WIDTH = max(len(line) for line in LOGO)


def _read(path: str) -> str:
    try:
        with open(path, "r", errors="replace") as file:
            return file.read()
    except OSError:
        return ""


def _first_value(text: str, key: str) -> Optional[str]:
    for line in text.splitlines():
        name, separator, value = line.partition(":")
        if separator and name.strip() == key and value.strip():
            return value.strip()
    return None


def _cpu_line() -> str:
    info = _read("/proc/cpuinfo")
    model = (
        _first_value(info, "model name")
        or _first_value(info, "Model")
        or _first_value(info, "Hardware")
        or platform.processor()
        or "unknown"
    )
    # Distinct (socket, core) pairs; some architectures do not list them.
    cores = set()
    package = ""
    for line in info.splitlines():
        name, _, value = line.partition(":")
        if name.strip() == "physical id":
            package = value.strip()
        elif name.strip() == "core id":
            cores.add((package, value.strip()))
    count = f"{os.cpu_count()} threads"
    if cores:
        count = f"{len(cores)} cores, {count}"
    return f"cpu: {model} ({count})"


def _memory_lines() -> List[str]:
    info = _read("/proc/meminfo")

    def gib(key: str) -> Optional[float]:
        value = _first_value(info, key)
        return int(value.split()[0]) / 1024**2 if value else None

    lines = []
    if (total := gib("MemTotal")) is not None:
        available = gib("MemAvailable")
        suffix = "" if available is None else f" ({available:.1f} GiB available)"
        lines.append(f"memory: {total:.1f} GiB{suffix}")
    # cgroup v2, then v1; v2 says "max" and v1 a huge number when unlimited.
    for path in (
        "/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/memory/memory.limit_in_bytes",
    ):
        value = _read(path).strip()
        if value.isdigit() and int(value) < 1 << 60:
            lines.append(f"memory limit (cgroup): {int(value) / 1024**3:.1f} GiB")
            break
    if swap := gib("SwapTotal"):
        lines.append(f"swap: {swap:.1f} GiB")
    return lines


def _command_output(argv: List[str]) -> str:
    try:
        result = subprocess.run(  # noqa: S603 -- static argv
            argv, capture_output=True, text=True, timeout=5, check=True
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout


def _gpu_lines() -> List[str]:
    if (lspci := shutil.which("lspci")) is None:
        return []
    kinds = ("VGA compatible controller", "3D controller", "Display controller")
    return [
        f"gpu: {line.split(': ', 1)[1]}"
        for line in _command_output([lspci]).splitlines()
        if ": " in line and any(kind in line for kind in kinds)
    ]


def _uptime() -> Optional[str]:
    text = _read("/proc/uptime")
    if not text:
        return None
    minutes = int(float(text.split()[0])) // 60
    return f"{minutes // 1440}d {minutes // 60 % 24}h {minutes % 60}m"


def _os_name() -> str:
    try:
        pretty = platform.freedesktop_os_release().get("PRETTY_NAME")
    except OSError:
        pretty = None
    return pretty or f"{platform.system()} {platform.release()}"


def version() -> str:
    try:
        with open(REPO_ROOT / "pyproject.toml", "rb") as file:
            return str(tomllib.load(file)["project"]["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return "unknown"


def commit() -> str:
    """Baked into the docker images; a checkout asks git."""
    if baked := os.environ.get("VULQUANTAFS_COMMIT", "").strip():
        return baked[:12]
    git = shutil.which("git")
    # Only our own checkout, never a repository that happens to be above us.
    if git and (REPO_ROOT / ".git").exists():
        argv = [git, "-C", str(REPO_ROOT), "rev-parse", "--short=12", "HEAD"]
        if head := _command_output(argv).strip():
            return head
    return "unknown"


def system_specs() -> List[str]:
    in_container = os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")
    lines = [
        f"host: {socket.gethostname()}"
        + (" (inside a container)" if in_container else ""),
        f"os: {_os_name()}",
        f"kernel: {platform.release()}",
        f"architecture: {platform.machine()}",
    ]
    board = " ".join(
        value
        for name in ("sys_vendor", "product_name")
        if (value := _read(f"/sys/devices/virtual/dmi/id/{name}").strip())
    )
    if board:
        lines.append(f"machine: {board}")
    lines.append(_cpu_line())
    lines.extend(_gpu_lines())
    lines.extend(_memory_lines())
    config_dir = os.path.dirname(os.path.abspath(get_config_file_path()))
    try:
        disk = shutil.disk_usage(config_dir)
        lines.append(
            f"disk: {disk.free / 1024**3:.1f} GiB free of "
            f"{disk.total / 1024**3:.1f} GiB ({config_dir})"
        )
    except OSError:
        pass
    if uptime := _uptime():
        lines.append(f"uptime: {uptime}")
    lines += [
        f"python: {platform.python_implementation()} {platform.python_version()}",
        f"vulquantafs: {version()}",
        f"commit: {commit()}",
        f"config: {get_config_file_path()}",
    ]
    return lines


def public_ip(proxy: ProxyConfig) -> str:
    try:
        with requests_session(proxy) as session:
            response = session.get(PUBLIC_IP_URL, timeout=PUBLIC_IP_TIMEOUT_SECONDS)
            response.raise_for_status()
    except Exception as ex:  # a report line must never stop the start-up
        return f"unavailable ({redact_text(str(ex))})"
    ip = response.text.strip()
    if not ip or len(ip) > 45 or any(c not in "0123456789abcdefABCDEF.:" for c in ip):
        return "unavailable (unexpected answer)"
    return ip


def route_lines(config: Config) -> List[str]:
    """One line per platform in use: its proxy and exit ip, or direct."""
    platforms = list(network_targets(config))
    proxies = {name: config.network.proxy_for(name) for name in platforms}
    unique = list(dict.fromkeys(p for p in proxies.values() if p is not None))
    ips: Dict[ProxyConfig, str] = {}
    if unique:
        with ThreadPoolExecutor(max_workers=len(unique)) as pool:
            ips = dict(zip(unique, pool.map(public_ip, unique)))
    lines = ["outbound routes:"]
    for name, proxy in proxies.items():
        if proxy is None:
            lines.append(f"  {name}: direct (no proxy)")
        else:
            lines.append(f"  {name}: via {proxy.display()}, public ip {ips[proxy]}")
    return lines


def banner(facts: List[str]) -> List[str]:
    """Logo on the left, facts on the right, one log line each."""
    return [
        f"{LOGO[i] if i < len(LOGO) else '':<{LOGO_WIDTH}}  "
        f"{facts[i] if i < len(facts) else ''}".rstrip()
        for i in range(max(len(LOGO), len(facts)))
    ]


def redacted_config() -> List[str]:
    with open(get_config_file_path(), "r") as file:
        data = yaml.safe_load(file) or {}
    return yaml.safe_dump(
        redact_secrets(data), sort_keys=False, allow_unicode=True
    ).splitlines()


def log_startup_report(config: Config) -> None:
    """Blocking (subprocesses, http): run it in a thread."""
    try:
        for line in banner(system_specs() + [""] + route_lines(config)):
            logger.info(line)
        logger.info("config (redacted):")
        for line in redacted_config():
            logger.info("  %s", line)
    except Exception as ex:
        logger.warning("Could not complete the startup report: %s", type(ex).__name__)
