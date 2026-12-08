import asyncio
import contextlib
import logging
import os
import socket
from typing import Any, Awaitable, Callable, Iterator, List, Optional, Tuple

from vulquantafs.utils.lifecycle import (
    METADATA_STEP_TIMEOUT_SECONDS,
    STEP_TIMEOUT_SECONDS,
    Shutdown,
)
from vulquantafs.utils.logger import setup_logging
from vulquantafs.utils.memory import governor, tune_allocator
from vulquantafs.utils.outage import registry as outage_registry
from vulquantafs.utils.watchdog import EventLoopWatchdog

setup_logging()

from uvicorn.config import Config as UvicornConfig
from uvicorn.server import Server

from vulquantafs.app import create_app
from vulquantafs.app.sftp import SessionRegistry, start_sftp_server
from vulquantafs.backends.base import IStore
from vulquantafs.backends.discord import factory as discord
from vulquantafs.backends.telegram import factory as telegram
from vulquantafs.config import Config, StoreConfig, get_config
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
from vulquantafs.utils.message_cache import set_message_cache_size
from vulquantafs.utils.proxy import check_kill_switch
from vulquantafs.utils.startup_report import log_startup_report

# Open client connections get this long to finish before they are dropped; a
# mounted WebDAV drive would otherwise keep the server alive indefinitely.
GRACEFUL_SHUTDOWN_SECONDS = 10

# What to close on the way out: (description, action, timeout), run in
# reverse order of registration.
Closers = List[Tuple[str, Callable[[], Awaitable[Any]], float]]


def on_exit(
    closers: Optional[Closers],
    description: str,
    action: Callable[[], Awaitable[Any]],
    timeout: float = STEP_TIMEOUT_SECONDS,
) -> None:
    if closers is not None:
        closers.append((description, action, timeout))


async def create_store_factory(
    config: Config, closers: Optional[Closers] = None
) -> StoreFactory:
    """Log in to every backend the config uses and return the factory
    that turns a store config into a live store."""

    # Each login registers its sessions at once, so they are closed even if
    # the other login fails or the start-up is interrupted.
    async def login_telegram():
        if not config.uses_backend["telegram"]:
            return None
        api = await telegram.login(config)
        on_exit(closers, "Closing the Telegram sessions", api.close)
        return api

    async def login_discord():
        if not config.uses_backend["discord"]:
            return None
        bots = await discord.login(config)
        for bot in bots:
            on_exit(closers, f"Closing the Discord bot '{bot.name}'", bot.close)
        return bots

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
    closers: Optional[Closers] = None,
) -> Clients:
    store_factory = await create_store_factory(config, closers)

    clients: Clients = {}
    for filesystem in config.filesystems.values():
        logging.getLogger(__name__).info("Initializing filesystem %s", filesystem.name)
        client = await Client.create(
            filesystem,
            config,
            store_factory,
            encryption_cfg=config.vulquantafs.encryption,
            replication=replication,
            cache=cache,
        )
        clients[filesystem.name] = client
        # The metadata stores' own resources first in the list, so they are
        # closed after the listing stats have been written into them.
        if client.metadata_api is not None:
            on_exit(
                closers,
                f"Closing the metadata of file system '{filesystem.name}'",
                client.metadata_api.close,
                METADATA_STEP_TIMEOUT_SECONDS,
            )
        # Size and dates read by listings since the last write
        # (``listing.stat_in_metadata``).
        on_exit(
            closers,
            f"Saving the listing stats of file system '{filesystem.name}'",
            client.file_api.stats.close,
            METADATA_STEP_TIMEOUT_SECONDS,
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


class ManagedServer(Server):
    """Uvicorn's server, with the signals left to :class:`Shutdown`.

    Uvicorn would otherwise re-raise them once it has stopped, which cuts the
    cleanup short (and kills the process outright on SIGTERM).
    """

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield

    async def shutdown(self, sockets: Optional[List[socket.socket]] = None) -> None:
        logger = logging.getLogger(__name__)
        logger.info(
            "Stopping the web server; open connections get up to %ss to finish",
            GRACEFUL_SHUTDOWN_SECONDS,
        )
        await super().shutdown(sockets)
        logger.info("The web server stopped")


async def run_server(
    app, host: str, port: int, name: str, shutdown: Optional[Shutdown] = None
):
    """Run a server with proper configuration"""
    logger = logging.getLogger(__name__)
    logger.info(f"Starting {name} server on {host}:{port}")

    server_config = UvicornConfig(
        app,
        host=host,
        port=port,
        loop="none",
        log_level="info",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )
    server = ManagedServer(config=server_config)
    if shutdown is not None:
        shutdown.serving(server)
    await server.serve()


def _causes_of(group: BaseExceptionGroup) -> List[BaseException]:
    """The exceptions at the leaves of a (nested) exception group."""
    causes: List[BaseException] = []
    for member in group.exceptions:
        if isinstance(member, BaseExceptionGroup):
            causes.extend(_causes_of(member))
        else:
            causes.append(member)
    return causes


def describe_cause(cause: BaseException) -> str:
    text = str(cause)
    return f"{type(cause).__name__}: {text}" if text else type(cause).__name__


async def main(shutdown: Optional[Shutdown] = None):
    logger = logging.getLogger(__name__)
    shutdown = shutdown or Shutdown()
    closers: Closers = []
    exit_code = 0
    try:
        shutdown.startup_began()
        config = get_config()
        # First, so every log (and bug report) starts with the same picture.
        await asyncio.to_thread(log_startup_report, config)
        # The watchdog reads the loop's pace while a stall is ongoing, before
        # any handler could log it.
        watchdog = EventLoopWatchdog()
        watchdog.start()
        on_exit(closers, "Stopping the watchdog", watchdog.stop)
        governor.configure(config.vulquantafs.memory.max_mb)
        governor.start()
        on_exit(closers, "Stopping the memory governor", governor.stop)
        # Before the first store exists, so every channel starts at this size.
        set_message_cache_size(config.vulquantafs.listing.message_cache_size)

        await check_kill_switch(config)

        replication = ReplicationQueue(config.replication_queue_file)
        cache = create_cache(config)
        clients = await create_clients(config, replication, cache, closers)
        for worker in await start_replication_workers(clients, config, replication):
            on_exit(closers, "Stopping a replication worker", worker.stop)
        heal_worker = start_metadata_heal_worker(clients)
        on_exit(closers, "Stopping the metadata heal worker", heal_worker.stop)

        app = create_app(clients, config, replication=replication, cache=cache)
        sweeper = start_cache_sweeper(cache, replication)
        if sweeper is not None:
            on_exit(closers, "Stopping the cache sweeper", sweeper.stop)

        sessions = SessionRegistry()
        try:
            sftp_acceptor = await start_sftp_server(clients, config, sessions)
        except Exception as ex:
            # A broken SFTP setup (port taken, unwritable host key) must not
            # keep the HTTP interface from coming up.
            logger.error("Failed to start the SFTP server: %s", ex)
            sftp_acceptor = None
        if sftp_acceptor:
            acceptor = sftp_acceptor

            async def close_sftp() -> None:
                acceptor.close()
                sessions.close_all()
                await acceptor.wait_closed()

            on_exit(closers, "Closing the SFTP server", close_sftp)

        async def lift_outages() -> None:
            outage_registry.stop_all()

        # Registered last, so it runs first: calls a simulated outage holds
        # must not stall the rest of the cleanup.
        on_exit(closers, "Lifting simulated outages", lift_outages)

        shutdown.startup_finished()
        logger.info("VulquantaFS is up. Press Ctrl+C to stop it")
        await run_server(
            app,
            config.vulquantafs.server.host,
            config.vulquantafs.server.port,
            "VulquantaFS",
            shutdown,
        )
    except asyncio.CancelledError:
        if not shutdown.interrupted_startup:
            raise
        if task := asyncio.current_task():
            task.uncancel()
    except BaseExceptionGroup as group:
        exit_code = 1
        causes = _causes_of(group)
        if not all(isinstance(cause, Exception) for cause in causes):
            raise
        for cause in causes:
            logger.error("VulquantaFS could not start: %s", describe_cause(cause))
        # Not the group: its traceback names the task group, not the cause.
        raise SystemExit(1) from None
    except BaseException:
        exit_code = 1
        raise
    finally:
        shutdown.startup_finished()
        shutdown.begin()
        logger.info("Shutting down VulquantaFS")
        for description, action, timeout in reversed(closers):
            await shutdown.step(description, action, timeout)
        if shutdown.installed:
            shutdown.arm_exit_deadline(exit_code)
        else:
            # Without run() around it nobody else would stop the thread.
            shutdown.stop_heartbeat()


def run() -> None:
    """Run the shared server loop without changing the process-wide policy."""
    logger = logging.getLogger(__name__)
    if tune_allocator():
        logger.info("Allocator tuned: large buffers are mmapped, two arenas")
    loop_name = os.environ.get("VULQUANTAFS_EVENT_LOOP", "asyncio").strip().lower()
    run_loop: Callable[[Any], Any] = asyncio.run
    if loop_name == "uvloop":
        try:
            import uvloop
        except ImportError:
            logger.warning("uvloop is unavailable; falling back to asyncio")
        else:
            logger.info("Using uvloop event loop (explicitly enabled)")
            run_loop = uvloop.run
    elif loop_name != "asyncio":
        raise SystemExit("VULQUANTAFS_EVENT_LOOP must be 'asyncio' or 'uvloop'")
    if run_loop is asyncio.run:
        logger.info("Using asyncio event loop")

    shutdown = Shutdown()
    shutdown.install()
    try:
        run_loop(main(shutdown))
        shutdown.goodbye()
    except KeyboardInterrupt:
        # Only from an interactive login prompt: see interruptible_prompt.
        logger.info("VulquantaFS stopped before it finished starting. Goodbye!")
    finally:
        shutdown.stop_heartbeat()
        shutdown.restore()


if __name__ == "__main__":
    run()
