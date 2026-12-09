import asyncio
import functools
import logging
import os
import signal
import time
from typing import Any, Callable, Dict, List, Optional

from vulquantafs.utils.logger import setup_logging

setup_logging()

from uvicorn.config import Config as UvicornConfig
from uvicorn.server import Server

from vulquantafs.app import create_app
from vulquantafs.app.sftp import start_sftp_server
from vulquantafs.backends.base import IStore
from vulquantafs.backends.discord import factory as discord
from vulquantafs.backends.telegram import factory as telegram
from vulquantafs.config import Config, StoreConfig, config_file_path, get_config
from vulquantafs.core import Client, Clients
from vulquantafs.core.client import StoreFactory
from vulquantafs.core.local_cache import CacheSweeper, LocalCache
from vulquantafs.core.metadata_healing import MetadataHealWorker
from vulquantafs.core.replication import (
    ReplicationQueue,
    ReplicationWorker,
    queue_backup_pusher,
    queue_descriptor_gaps,
    restore_replication_backups,
)
from vulquantafs.proxy import ProxyKillSwitchError
from vulquantafs.utils.banner import print_startup_banner
from vulquantafs.utils.memory_guard import (
    MemoryGuard,
    apply_hard_cap,
    default_trim_handlers,
    derive_soft_cap,
)
from vulquantafs.utils.message_cache import set_message_cache_size
from vulquantafs.utils.watchdog import EventLoopWatchdog

logger = logging.getLogger(__name__)


async def create_store_factory(config: Config) -> StoreFactory:
    """Log in to every backend the config uses and return the factory
    that turns a store config into a live store."""

    async def login_telegram():
        return await telegram.login(config) if config.uses_backend["telegram"] else None

    async def login_discord():
        return await discord.login(config) if config.uses_backend["discord"] else None

    # The providers are independent: Discord doesn't need to wait for
    # Telegram's handshakes (or its data-center redirects).
    async with asyncio.TaskGroup() as logins:
        tg = logins.create_task(login_telegram())
        dc = logins.create_task(login_discord())
    tdlib_api, discord_bots = tg.result(), dc.result()
    logging.getLogger(__name__).info("Storage backend logins complete")

    async def create_store(store_cfg: StoreConfig) -> IStore:
        if store_cfg.backend == "telegram" and tdlib_api is not None:
            return await telegram.create_store(store_cfg, config, tdlib_api)
        if store_cfg.backend == "discord" and discord_bots is not None:
            return await discord.create_store(store_cfg, config, discord_bots)
        raise ValueError(f"Unsupported backend: {store_cfg.backend}")

    return create_store


def create_cache(config: Config) -> Optional[LocalCache]:
    """The local cache when the config turns it on; loaded from disk."""
    if not config.vulquantafs.cache.enabled:
        return None
    cache = LocalCache(config.vulquantafs.cache)
    cache.load()
    return cache


async def create_clients(
    config: Config,
    replication: Optional[ReplicationQueue] = None,
    cache: Optional[LocalCache] = None,
) -> Clients:
    store_factory = await create_store_factory(config)

    clients: Clients = {}
    for filesystem in config.filesystems.values():
        logging.getLogger(__name__).info("Initializing filesystem %s", filesystem.name)
        clients[filesystem.name] = await Client.create(
            filesystem,
            config,
            store_factory,
            encryption_cfg=config.vulquantafs.encryption,
            replication=replication,
            cache=cache,
        )
    return clients


def start_cache_sweeper(
    cache: Optional[LocalCache], replication: ReplicationQueue
) -> Optional[CacheSweeper]:
    """The periodic cache housekeeping; a pin counts as stale only when
    nothing is queued for its file system."""
    if cache is None:
        return None
    sweeper = CacheSweeper(cache, lambda fs: not replication.pending(fs))
    sweeper.start()
    return sweeper


async def start_replication_workers(
    clients: Clients, config: Config, replication: ReplicationQueue
) -> List[ReplicationWorker]:
    """One background worker per replicated file system.

    For ``sync: background`` it fills every mirror; for ``inline`` and
    ``tee`` writes it closes the gaps a failed mirror write left behind,
    so a store that was temporarily down is caught up without manual
    action. It also drains the bytes a ``write_ack: cache`` write left
    on the local disk. On start every file whose descriptor lacks a
    mirror copy is queued, so the gap is healed while the stores are up
    instead of surfacing as unreadable files during an outage. A file
    system with a metadata store also gets its queue snapshotted there,
    so losing the data directory does not lose pending content gaps.
    """
    await restore_replication_backups(clients, replication)
    workers: List[ReplicationWorker] = []
    for filesystem in config.filesystems.values():
        client = clients.get(filesystem.name)
        if client is None:
            continue
        if not filesystem.mirrors and filesystem.write_ack != "cache":
            continue
        queue_descriptor_gaps(client, replication)
        if getattr(client, "metadata_api", None) is not None:
            replication.register_backup(filesystem.name, queue_backup_pusher(client))
        worker = ReplicationWorker(client, replication)
        worker.start()
        workers.append(worker)
    return workers


def start_metadata_heal_worker(clients: Clients) -> MetadataHealWorker:
    """The periodic re-sync of the metadata stores that missed a write.

    Cheap for file systems whose metadata is not replicated (the heal is
    a no-op there), so one worker serves them all."""
    worker = MetadataHealWorker(clients)
    worker.start()
    return worker


def check_proxies(config: Config) -> None:
    """Fail closed when a kill-switched service cannot reach its proxy.

    Runs before any backend logs in, so a dead proxy stops the boot
    instead of the service ever reaching its backend directly.
    """
    if config.proxies is None:
        return
    for service, assignment in config.proxies.services.items():
        if assignment.kill_switch:
            assignment.assert_reachable()


def start_memory_guard(config: Config) -> MemoryGuard:
    """The memory guard, capped at the configured limit or a soft cap.

    With ``max_ram_mb`` the cap is also installed kernel-side
    (``RLIMIT_AS``), so the process cannot exceed it no matter what; the
    guard keeps it away from that line by trimming the caches first.
    Without a configured limit the guard still bounds the process at a
    fraction of the machine's RAM, so the caches can never squeeze the
    underlying system.
    """
    memory = config.vulquantafs.memory
    limit_bytes: Optional[int] = memory.max_ram_bytes or None
    if limit_bytes is not None:
        apply_hard_cap(limit_bytes)
    else:
        limit_bytes = derive_soft_cap()
        if limit_bytes is not None:
            logger.info(
                "No memory cap configured; the guard keeps the process "
                "under %d MiB (60%% of the system's RAM)",
                limit_bytes // (1024 * 1024),
            )
    guard = MemoryGuard(
        limit_bytes,
        trim_margin_percent=memory.trim_margin_percent,
        check_interval_seconds=memory.check_interval_seconds,
    )
    for name, handler in default_trim_handlers():
        guard.register_trim_handler(name, handler)
    guard.start()
    return guard


async def run_server(app, host: str, port: int, name: str):
    """Run a server with proper configuration"""
    logger = logging.getLogger(__name__)
    logger.info(f"Starting {name} server on {host}:{port}")

    server_config = UvicornConfig(
        app,
        host=host,
        port=port,
        loop="none",
        log_level="info",
    )
    server = Server(config=server_config)
    await server.serve()


class ShutdownCoordinator:
    """Turns the first Ctrl+C (or SIGTERM) into one clean shutdown.

    The handler cancels the main task once, which unwinds ``main`` into
    its ``finally`` block where every component is stopped in order; a
    second press during the cleanup force-quits, since the cleanup
    itself refuses to be cancelled.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, main_task: asyncio.Task):
        self.loop = loop
        self.main_task = main_task
        self.requested = False
        self.cleanup_started = False
        self.handlers_installed: List[signal.Signals] = []

    def install(self) -> None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                self.loop.add_signal_handler(sig, self.handle, sig)
                self.handlers_installed.append(sig)
            except (NotImplementedError, RuntimeError):
                # Not every platform or embedded loop supports them;
                # the runner's own SIGINT handling still stops the app.
                pass

    def handle(self, sig: signal.Signals) -> None:
        if self.cleanup_started:
            print("\nForce quitting (the shutdown is already running).")
            os._exit(130)
        if self.requested:
            return
        self.requested = True
        print(f"\nReceived {sig.name} — shutting down VulquantaFS gracefully...")
        print("(Press Ctrl+C again to force quit.)")
        self.main_task.cancel()

    def restore(self) -> None:
        for sig in self.handlers_installed:
            try:
                self.loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError):
                pass
        self.handlers_installed.clear()


def console_step(done: bool, description: str, seconds: float) -> None:
    mark = "✓" if done else "✗"
    print(f"  {mark} {description} ({seconds * 1000:.0f} ms)")


async def graceful_shutdown(components: Dict[str, Any]) -> None:
    """Stop every component in order, reporting each step on the console."""
    started = time.monotonic()
    print()

    async def step(description: str, stop: Callable[[], Any]) -> None:
        begin = time.monotonic()
        try:
            result = stop()
            if asyncio.iscoroutine(result):
                await result
            console_step(True, description, time.monotonic() - begin)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            console_step(False, f"{description}: {ex}", time.monotonic() - begin)

    if (sftp_acceptor := components.get("sftp_acceptor")) is not None:
        await step("SFTP server closed", lambda: _close_sftp(sftp_acceptor))
    for worker in components.get("replication_workers", []):
        await step("Replication worker stopped", worker.stop)
    if (heal_worker := components.get("heal_worker")) is not None:
        await step("Metadata heal worker stopped", heal_worker.stop)
    if (sweeper := components.get("cache_sweeper")) is not None:
        await step("Cache sweeper stopped", sweeper.stop)
    for name, client in (components.get("clients") or {}).items():
        await step(
            f"File system '{name}' closed",
            functools.partial(_close_client, client),
        )
    if (guard := components.get("memory_guard")) is not None:
        await step("Memory guard stopped", guard.stop)
    if (watchdog := components.get("watchdog")) is not None:
        await step("Event-loop watchdog stopped", watchdog.stop)

    print(
        f"VulquantaFS stopped cleanly in {time.monotonic() - started:.1f}s. Goodbye!"
    )


async def _close_sftp(acceptor: Any) -> None:
    acceptor.close()
    await acceptor.wait_closed()


async def _close_client(client: Any) -> None:
    await client.file_api.stats.close()
    if client.metadata_api is not None:
        await client.metadata_api.close()


async def main() -> None:
    logger = logging.getLogger(__name__)
    config = get_config()
    # The banner reads the config off disk and masks its secrets, so a
    # pasted startup log never leaks a token or a passphrase.
    print_startup_banner(config, config_file_path())

    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    if main_task is None:
        raise RuntimeError("main() must run inside an asyncio task")
    coordinator = ShutdownCoordinator(loop, main_task)
    coordinator.install()

    components: Dict[str, Any] = {}
    # Size and dates read by listings since the last write (see the
    # finally block): the watchdog reads the loop's pace off them while
    # a stall is ongoing, before any handler could log it.
    watchdog = EventLoopWatchdog()
    watchdog.start()
    components["watchdog"] = watchdog
    # Before the first store exists, so every channel starts at this size.
    set_message_cache_size(config.vulquantafs.listing.message_cache_size)
    components["memory_guard"] = start_memory_guard(config)

    try:
        check_proxies(config)
    except ProxyKillSwitchError as ex:
        await coordinator_restore_and_exit(coordinator, components, ex)

    try:
        replication = ReplicationQueue(config.replication_queue_file)
        cache = create_cache(config)
        clients = await create_clients(config, replication, cache)
        components["clients"] = clients
        workers = await start_replication_workers(clients, config, replication)
        components["replication_workers"] = workers
        heal_worker = start_metadata_heal_worker(clients)
        components["heal_worker"] = heal_worker

        app = create_app(clients, config, replication=replication, cache=cache)
        sweeper = start_cache_sweeper(cache, replication)
        components["cache_sweeper"] = sweeper

        try:
            sftp_acceptor = await start_sftp_server(clients, config)
        except Exception as ex:
            # A broken SFTP setup (port taken, unwritable host key) must not keep
            # the HTTP interface from coming up.
            logger.error("Failed to start the SFTP server: %s", ex)
            sftp_acceptor = None
        components["sftp_acceptor"] = sftp_acceptor

        await run_server(
            app,
            config.vulquantafs.server.host,
            config.vulquantafs.server.port,
            "VulquantaFS",
        )
    finally:
        # One Ctrl+C anywhere -- during the logins or while serving --
        # lands here: every started component is stopped, in order.
        coordinator.cleanup_started = True
        try:
            await graceful_shutdown(components)
        finally:
            coordinator.restore()


async def coordinator_restore_and_exit(
    coordinator: ShutdownCoordinator,
    components: Dict[str, Any],
    error: ProxyKillSwitchError,
) -> None:
    """Shut the just-started components down and leave with a clear error."""
    coordinator.cleanup_started = True
    await graceful_shutdown(components)
    coordinator.restore()
    raise SystemExit(f"Startup aborted: {error}")


def run() -> None:
    """Run the shared server loop without changing the process-wide policy."""
    logger = logging.getLogger(__name__)
    loop_name = os.environ.get("VULQUANTAFS_EVENT_LOOP", "asyncio").strip().lower()
    if loop_name == "uvloop":
        try:
            import uvloop
        except ImportError:
            logger.warning("uvloop is unavailable; falling back to asyncio")
        else:
            logger.info("Using uvloop event loop (explicitly enabled)")
            try:
                uvloop.run(main())
            except KeyboardInterrupt:
                # main() already shut everything down; this only catches
                # the runner's second-press path.
                pass
            return
    elif loop_name != "asyncio":
        raise SystemExit("VULQUANTAFS_EVENT_LOOP must be 'asyncio' or 'uvloop'")

    logger.info("Using asyncio event loop")
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        # Same: the cleanup ran inside main() before this could surface.
        pass


if __name__ == "__main__":
    run()
