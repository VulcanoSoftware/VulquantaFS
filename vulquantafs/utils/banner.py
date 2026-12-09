"""The fastfetch-style startup banner.

Printed once, when the server has its config: a compact system panel --
hardware, software, the running VulquantaFS build -- followed by the
whole config file with every sensitive value redacted, so a user can
paste their startup output for support without leaking credentials.
"""

import datetime as dt
import os
import platform
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional

import yaml

from vulquantafs.config import Config

# Values under these (case-insensitive, substring match) key names never
# reach the console. Same spirit as the config generator's redact step.
REDACTED_KEY_PARTS = (
    "token",
    "password",
    "secret",
    "api_hash",
    "passphrase",
    "access",
    "credential",
)
REDACTED = "<redacted>"

LOGO = [
    r"  _    _      _         _        ____  __     __  ",
    r" | |  | |    | |       | |      / /  \/  |    \ \ ",
    r" | |  | | ___| |__  ___| |_ ___/ /| \  / | ___ \ \\",
    r" | |  | |/ __| '_ \/ __| __/ _ \ \| |\/| |/ _ \ | |",
    r" | |__| | (__| | | \__ \ ||  __/ /| |  | | (_) | | |",
    r" \____/ \___|_| |_|___/\__\___|_|_|_| |_|\___/| | |",
    r"                                              \_\_/",
]


def redact_config_data(data: object) -> Any:
    """A deep copy of the config data with every sensitive value masked.

    Recognizes the secret-bearing key names the loader and the config
    generator use; a non-string value under a secret key (the token
    lists) is redacted element-wise. Structure and key names survive, so
    the redacted config still reads as a config.
    """
    if isinstance(data, dict):
        redacted: Dict = {}
        for key, value in data.items():
            if _is_secret_key(str(key)):
                redacted[key] = _redact_value(value)
            else:
                redacted[key] = redact_config_data(value)
        return redacted
    if isinstance(data, list):
        return [redact_config_data(item) for item in data]
    return data


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in REDACTED_KEY_PARTS)


def _redact_value(value: object) -> object:
    if isinstance(value, dict):
        return redact_config_data(value)
    if isinstance(value, list):
        return [
            REDACTED if isinstance(item, str) and item.strip() != "" else item
            for item in value
        ]
    if isinstance(value, str) and value.strip() != "":
        return REDACTED
    return value


def load_redacted_config(config_path: str) -> Optional[str]:
    """The config file's YAML with the credentials masked, or ``None``."""
    try:
        with open(config_path, "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
    except OSError:
        return None
    if data is None:
        return None
    return yaml.safe_dump(redact_config_data(data), sort_keys=False)


def get_commit() -> str:
    """The commit of the running build, best effort.

    Docker images and releases set ``VULQUANTAFS_COMMIT``; a checkout
    falls back to ``git rev-parse``. Anything else reports ``unknown``.
    """
    commit = os.environ.get("VULQUANTAFS_COMMIT", "").strip()
    if commit:
        return commit
    git = shutil.which("git")
    if git:
        try:
            result = subprocess.run(  # noqa: S603 - fixed argv, no user input
                [git, "rev-parse", "--short", "HEAD"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if result.returncode == 0 and result.stdout.strip():
                return result.stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return "unknown"


def get_version() -> str:
    """The VulquantaFS version, from the environment or the checkout."""
    version = os.environ.get("VULQUANTAFS_VERSION", "").strip()
    if version:
        return version
    pyproject = os.path.join(os.path.dirname(__file__), "..", "..", "pyproject.toml")
    try:
        import tomllib

        with open(pyproject, "rb") as fh:
            return str(tomllib.load(fh)["project"]["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return "unknown"


def _format_uptime() -> str:
    try:
        with open("/proc/uptime", "rb") as fh:
            seconds = int(float(fh.read().split()[0]))
    except (OSError, IndexError, ValueError):
        return "unknown"
    minutes, _ = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days} days, {hours} hours, {minutes} mins"
    return f"{hours} hours, {minutes} mins"


def _cpu_model() -> str:
    try:
        with open("/proc/cpuinfo", "rb") as fh:
            for line in fh:
                text = line.decode("utf-8", "replace")
                if text.lower().startswith("model name"):
                    return re.split(r":\s*", text.strip(), maxsplit=1)[1]
    except OSError:
        pass
    return platform.processor() or "unknown"


def _memory_line() -> str:
    try:
        with open("/proc/meminfo", "rb") as fh:
            info = {}
            for line in fh:
                parts = line.decode().split(":")
                if len(parts) == 2:
                    info[parts[0]] = int(parts[1].strip().split()[0]) * 1024
        total = info.get("MemTotal", 0)
        available = info.get("MemAvailable", total)
        used = total - available
        return (
            f"{used // (1024 ** 2)} MiB / {total // (1024 ** 2)} MiB "
            f"({used / total * 100:.0f}%)"
            if total
            else "unknown"
        )
    except (OSError, ValueError):
        return "unknown"


def _disk_line() -> str:
    usage = shutil.disk_usage(os.getcwd())
    return (
        f"{usage.used // (1024 ** 3)} GiB / {usage.total // (1024 ** 3)} GiB "
        f"({usage.used / usage.total * 100:.0f}%)"
        if usage.total
        else "unknown"
    )


def collect_system_info() -> List[tuple]:
    """The system panel's ``key: value`` rows, fastfetch-style."""
    release = (
        platform.freedesktop_os_release()
        if hasattr(platform, "freedesktop_os_release")
        else {}
    )
    os_name = release.get("PRETTY_NAME", platform.system())
    kernel = platform.release()
    machine = platform.machine()
    python = platform.python_version()
    return [
        ("OS", os_name),
        ("Kernel", kernel),
        ("Arch", machine),
        ("Uptime", _format_uptime()),
        ("CPU", f"{_cpu_model()} ({os.cpu_count() or '?'})"),
        ("Memory", _memory_line()),
        ("Disk", _disk_line()),
        ("Python", f"Python {python}"),
        ("VulquantaFS", f"v{get_version()} (commit {get_commit()})"),
    ]


def psutil_boot_time() -> float:
    """The boot time, without pulling in a dependency."""
    try:
        with open("/proc/stat", "rb") as fh:
            for line in fh:
                if line.startswith(b"btime"):
                    return float(line.split()[1])
    except (OSError, IndexError, ValueError):
        pass
    return dt.datetime.now().timestamp()


def print_startup_banner(
    config: Config, config_path: str, event_loop_name: str = "asyncio"
) -> None:
    """Print the fastfetch-style panel and the redacted config."""
    rows = collect_system_info()
    rows.append(("Event loop", event_loop_name))
    rows.append(("Config file", config_path))
    if config.proxies:
        for service in ("telegram", "discord", "github", "gitlab"):
            assignment = config.proxies.for_service(service)
            if assignment is not None:
                kill = (
                    "kill switch ON" if assignment.kill_switch else "direct via proxy"
                )
                rows.append(
                    (f"Proxy ({service})", f"{assignment.entry.masked} [{kill}]")
                )
    rows.append(
        (
            "Memory cap",
            (
                f"{config.vulquantafs.memory.max_ram_mb} MiB"
                if config.vulquantafs.memory.max_ram_mb
                else "none (efficient defaults)"
            ),
        )
    )

    print()
    logo_width = max(len(line) for line in LOGO)
    info_rows = list(rows)
    print("VulquantaFS is starting up")
    print()
    for i in range(max(len(LOGO), len(info_rows))):
        logo = LOGO[i] if i < len(LOGO) else " " * logo_width
        if i < len(info_rows):
            key, value = info_rows[i]
            print(f"{logo}  {key:<14}: {value}")
        else:
            print(logo)
    print()

    redacted = load_redacted_config(config_path)
    if redacted is not None:
        print("── Configuration (secrets redacted) " + "─" * 30)
        print(redacted, end="" if redacted.endswith("\n") else "\n")
    print("─" * 66)
