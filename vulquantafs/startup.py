# mypy: ignore-errors
# ruff: noqa
"""Fastfetch-inspired startup banner with a redacted effective config.

Printed once at startup (plain text, no ANSI escapes, so it reads well
in Docker logs, systemd journals and dumb terminals alike): system and
software facts, the enabled backends/file systems, the memory budget,
the per-service network routes, and the complete effective
configuration with every secret redacted by the central
:func:`vulquantafs.config_ext.redact_config` -- including the singular
Telegram bot ``token`` and proxy credentials.

Nothing here touches the network; the public-IP lookup some tools show
is deliberately left out (it would need an outbound call at boot).
"""

from __future__ import annotations

import json
import logging
import os
import platform
from typing import Optional

from vulquantafs.config_ext import ExtConfig, redact_config
from vulquantafs.memlimit import MemoryBudget

logger = logging.getLogger(__name__)


def _read_os_release_name() -> Optional[str]:
    try:
        with open("/etc/os-release", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("NAME="):
                    return line.split("=", 1)[1].strip().strip('"') or None
    except OSError as ex:
        logger.debug("/etc/os-release unreadable (%s); using platform info", ex)
    return None


def _read_cpu_model() -> Optional[str]:
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip() or None
    except OSError as ex:
        logger.debug("/proc/cpuinfo unreadable (%s); using platform.processor()", ex)
    return platform.processor() or None


def _total_ram_bytes() -> Optional[int]:
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")  # type: ignore[attr-defined]
    except (AttributeError, OSError, ValueError) as ex:
        logger.debug("sysconf memory total unavailable (%s); trying /proc/meminfo", ex)
    try:
        with open("/proc/meminfo", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
    except (OSError, ValueError) as ex:
        logger.debug("/proc/meminfo unreadable (%s); reporting unknown RAM total", ex)
    return None


def _fmt_bytes(value: Optional[int]) -> str:
    if value is None:
        return "unknown"
    mib = value / (1024 * 1024)
    if mib < 1024:
        return f"{mib:,.0f} MiB"
    return f"{mib / 1024:,.1f} GiB"


def vulquantafs_version() -> str:
    if env := os.environ.get("VULQUANTAFS_VERSION"):
        return env
    try:
        from importlib.metadata import version

        return version("vulquantafs")
    except Exception:
        return "unknown"


def git_commit() -> str:
    """The commit baked into the build (Docker images set the env var)."""
    return os.environ.get("VULQUANTAFS_COMMIT") or "unknown"


def collect_system_info() -> dict:
    uname = platform.uname()
    distro = _read_os_release_name()
    os_label = distro or f"{uname.system} {uname.release}".strip()
    cpu = _read_cpu_model() or "unknown"
    cores = os.cpu_count()
    cpu_label = f"{cpu} ({cores} cores)" if cores else cpu
    return {
        "os": os_label,
        "kernel": uname.release or "unknown",
        "arch": platform.machine() or "unknown",
        "cpu": cpu_label,
        "ram_total": _fmt_bytes(_total_ram_bytes()),
        "python": platform.python_version(),
    }


def _used_services(config, ext: ExtConfig) -> list[str]:
    used: set[str] = set()
    uses = getattr(config, "uses_backend", None)
    if isinstance(uses, dict):
        used.update(name for name, flag in uses.items() if flag)
    filesystems = getattr(config, "filesystems", None)
    if isinstance(filesystems, dict):
        for filesystem in filesystems.values():
            for store in getattr(filesystem, "metadata_stores", []):
                kind = getattr(getattr(store, "type", None), "value", None)
                if kind == "github_repo":
                    used.add("github")
                elif kind == "gitlab_repo":
                    used.add("gitlab")
    return sorted(used)


def _dump_redacted_config(raw: dict) -> str:
    redacted = redact_config(raw)
    try:
        import yaml

        return yaml.safe_dump(redacted, sort_keys=False, default_flow_style=False).rstrip()
    except Exception:
        return json.dumps(redacted, indent=2, sort_keys=False, default=str)


def format_banner(config, ext: ExtConfig, raw: Optional[dict] = None) -> str:
    """The banner text. ``raw`` defaults to the effective config file."""
    if raw is None:
        from vulquantafs.config_ext import peek_raw_config

        raw = peek_raw_config()
    info = collect_system_info()
    version = vulquantafs_version()
    commit = git_commit()
    used = _used_services(config, ext)
    filesystems_map = getattr(config, "filesystems", None)
    filesystems = sorted(filesystems_map) if isinstance(filesystems_map, dict) else []
    stores_map = getattr(config, "stores", None)
    store_count = len(stores_map) if isinstance(stores_map, dict) else 0
    budget = MemoryBudget(ext.memory.max_mb)

    lines = [
        "=" * 72,
        f" VulquantaFS {version} (commit {commit[:12]})",
        "=" * 72,
        "System",
        f"  OS        : {info['os']}",
        f"  Kernel    : {info['kernel']}",
        f"  Arch      : {info['arch']}",
        f"  CPU       : {info['cpu']}",
        f"  RAM total : {info['ram_total']}",
        "Software",
        f"  Python    : {info['python']}",
        f"  Commit    : {commit}",
        "Application",
        f"  Backends    : {', '.join(used) if used else 'none enabled'}",
        f"  Filesystems : {', '.join(filesystems) if filesystems else 'none'}",
        f"  Stores      : {store_count} configured",
        f"  Memory      : {budget.describe()}",
        f"  Admins      : {', '.join(sorted(ext.admins)) if ext.admins else 'none'}",
        "Network (outgoing)",
    ]
    for service in ("telegram", "discord", "github", "gitlab"):
        backend = ext.network.for_service(service)
        if backend.proxy:
            from vulquantafs.netproxy import parse_proxy

            try:
                route = parse_proxy(backend.proxy).redacted_url
            except ValueError:
                route = "<invalid proxy url>"
            suffix = " (kill switch on)" if backend.kill_switch else ""
            lines.append(f"  {service:<9}: {route}{suffix}")
        else:
            lines.append(f"  {service:<9}: direct")
    lines += [
        "Effective configuration (secrets redacted)",
        "-" * 72,
        _dump_redacted_config(raw or {}),
        "-" * 72,
    ]
    return "\n".join(lines)


def print_banner(config, ext: ExtConfig, raw: Optional[dict] = None) -> None:
    """Print the banner to stdout (not the log: it is operator-facing)."""
    print(format_banner(config, ext, raw), flush=True)  # noqa: T201
