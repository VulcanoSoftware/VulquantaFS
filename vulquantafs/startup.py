"""The startup report: system, software, application and effective config.

Plain text (no escape codes unless stdout is a colour-capable terminal), a
fixed column layout that reads in any terminal, and every piece of system
information is optional: whatever the platform does not offer is shown as
``unknown``.  The configuration is printed through the central redaction in
:mod:`vulquantafs.redact`, so no secret reaches the console.
"""

from __future__ import annotations

import importlib.metadata
import os
import platform
import subprocess
import sys
import tomllib
from typing import Any, Dict, List, Optional, Sequence

import yaml

from vulquantafs import netproxy
from vulquantafs.redact import mask_text, redact_config
from vulquantafs.utils import memlimit

UNKNOWN = "unknown"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPENDENCIES = (
    "telethon",
    "pyrofork",
    "discord.py",
    "aiohttp",
    "asyncssh",
    "fastapi",
    "uvicorn",
    "PyGithub",
)
LOGO = (
    r" __     __    _                       _        _____ ____  ",
    r" \ \   / /   | |                     | |      |  ___/ ___| ",
    r"  \ \ / /   _| | __ _ _   _  __ _ _ __| |_ __ _| |_  \___ \ ",
    r"   \ V / | | | |/ _` | | | |/ _` | '_ \ __/ _` |  _|  ___) |",
    r"    \_/ \__,_|_|\__, |\__,_|\__,_|_| |_|\__\__,_|_|   |____/ ",
)


def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def os_name() -> str:
    for line in (_read("/etc/os-release") or "").splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip().strip('"')
    return f"{platform.system()} {platform.release()}".strip() or UNKNOWN


def cpu_model() -> str:
    for line in (_read("/proc/cpuinfo") or "").splitlines():
        if line.lower().startswith(("model name", "hardware", "cpu model")):
            return line.split(":", 1)[1].strip()
    return platform.processor() or UNKNOWN


def memory_mb() -> tuple[Optional[int], Optional[int]]:
    """``(total, available)`` system RAM in MiB, ``None`` where unknown."""
    fields: Dict[str, int] = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            fields[name] = int(parts[0]) // 1024
    return fields.get("MemTotal"), fields.get("MemAvailable", fields.get("MemFree"))


def app_version() -> str:
    if v := os.environ.get("VULQUANTAFS_VERSION"):
        return v
    try:
        with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
            return str(tomllib.load(f)["project"]["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return UNKNOWN


def git_commit() -> str:
    if c := os.environ.get("VULQUANTAFS_COMMIT"):
        return c[:12]
    try:
        out = subprocess.run(  # noqa: S603 - fixed argv, no user input
            ["git", "-C", ROOT, "rev-parse", "--short=12", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return out.stdout.strip() or UNKNOWN
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN


def dependency_versions() -> Dict[str, str]:
    found = {}
    for name in DEPENDENCIES:
        try:
            found[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            continue
    return found


def _mb(value: Optional[int]) -> str:
    return UNKNOWN if value is None else f"{value} MiB"


Rows = Sequence[tuple[str, str]]


def proxy_overview(network: netproxy.NetworkConfig) -> List[str]:
    """One line per service; host and port but never credentials."""
    lines = []
    for service in netproxy.SERVICES:
        cfg = network.for_service(service)
        if cfg is None:
            lines.append(f"{service}: direct")
            continue
        s = cfg.spec
        auth = ", authenticated" if s.username else ""
        kill = "kill switch on" if cfg.kill_switch else "kill switch off"
        lines.append(f"{service}: {s.scheme}://{s.host}:{s.port}{auth} ({kill})")
    return lines


def sections(
    config: Any, internet: Rows = ()
) -> List[tuple[str, List[tuple[str, str]]]]:
    total, available = memory_mb()
    app = config.vulquantafs
    backends = [n for n, used in config.uses_backend.items() if used] or [UNKNOWN]
    budget = app.memory.max_mb
    features = [
        f"WebDAV :{app.server.port}",
        f"SFTP :{app.sftp.port}" if app.sftp.enabled else None,
        "local cache" if app.cache.enabled else None,
        (
            "encryption" + (" + names" if app.encryption.encrypt_names else "")
            if app.encryption.enabled
            else None
        ),
        f"{len(config.admin_users)} administrator(s)" if config.admin_users else None,
    ]
    deps = dependency_versions()
    return [
        (
            "System",
            [
                ("OS", os_name()),
                ("Kernel", platform.release() or UNKNOWN),
                ("Architecture", platform.machine() or UNKNOWN),
                ("CPU", f"{cpu_model()} ({os.cpu_count() or UNKNOWN} threads)"),
                ("RAM total", _mb(total)),
                ("RAM available", _mb(available)),
            ],
        ),
        (
            "Software",
            [
                ("Python", platform.python_version()),
                ("VulquantaFS", app_version()),
                ("Commit", git_commit()),
                ("Build", os.environ.get("VULQUANTAFS_BUILD") or UNKNOWN),
                (
                    "Dependencies",
                    ", ".join(f"{k} {v}" for k, v in deps.items()) or UNKNOWN,
                ),
            ],
        ),
        (
            "Application",
            [
                ("Backends", ", ".join(backends)),
                ("File systems", ", ".join(config.filesystems) or "none"),
                ("Features", ", ".join(f for f in features if f) or "none"),
                (
                    "RAM limit",
                    (
                        f"{budget} MiB soft budget (defers new uploads)"
                        if budget
                        else "none (bounded buffers only)"
                    ),
                ),
                ("Proxies", "; ".join(proxy_overview(config.network))),
            ],
        ),
        *([("Internet", list(internet))] if internet else []),
    ]


def render(config: Any, colour: bool = False, internet: Rows = ()) -> str:
    """The full report as one string."""
    redacted, secrets = redact_config(config)
    parts = sections(config, internet)
    width = max(len(k) for _, rows in parts for k, _ in rows)
    bold = (lambda s: f"\033[1m{s}\033[0m") if colour else (lambda s: s)
    out: List[str] = [*LOGO, ""]
    for title, rows in parts:
        out.append(bold(f"[{title}]"))
        out.extend(f"  {k.ljust(width)}  {v}" for k, v in rows)
        out.append("")
    out.append(bold("[Effective configuration] (secrets redacted)"))
    dumped = yaml.safe_dump(
        redacted, sort_keys=False, default_flow_style=False
    ).rstrip()
    out.extend("  " + line for line in dumped.splitlines())
    out.append("")
    return mask_text("\n".join(out), secrets)


def print_banner(config: Any, stream: Any = None, internet: Rows = ()) -> None:
    stream = stream or sys.stdout
    colour = (
        bool(getattr(stream, "isatty", lambda: False)())
        and not os.environ.get("NO_COLOR")
        and os.environ.get("TERM", "dumb") != "dumb"
    )
    stream.write(render(config, colour, internet) + "\n")
    stream.flush()
    _ = memlimit  # the soft budget is reported above; kept importable for tests
