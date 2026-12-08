import asyncio
import inspect
import logging
import os
import signal
import socket
import threading
import time
from typing import Any, Callable, Coroutine, List, Optional, Tuple

from vulquantafs.utils.logger import setup_logging
from vulquantafs.utils.memory import (
    MemoryGuard,
    MemoryKeeper,
    set_guard,
    tune_allocator,
)
from vulquantafs.utils.proxy import verify_proxy
from vulquantafs.utils.redaction import register_config_secrets
from vulquantafs.utils.startup_report import log_proxy_egress, log_startup_report
from vulquantafs.utils.watchdog import EventLoopWatchdog

setup_logging()

from uvicorn.config import Config as UvicornConfig
from uvicorn.server import Server

from vulquantafs.app import create_app
from vulquantafs.app.sftp import start_sftp_server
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
from vulquantafs.utils.startup_report import used_network_platforms

logger = logging.getLogger(__name__)


async def create_store_factory(
    config: Config,
) -> Tuple[StoreFactory, List[Any]]:
    """Log in to every backend the config uses.

    Returns the factory that turns a store config into a live store, and
    the logged-in sessions so they can be closed on shutdown.
    """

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
    logger.info("Storage backend logins complete")

    async def create_store(store_cfg: StoreConfig) -> IStore:
        if store_cfg.backend == "telegram" and tdlib_api is not None:
            return await telegram.create_store(store_cfg, config, tdlib_api)
        if store_cfg.backend == "discord" and discord_bots is not None:
            return await discord.create_store(store_cfg, config, discord_bots)
        raise ValueError(f"Unsupported backend: {store_cfg.backend}")

    backends: List[Any] = []
    if tdlib_api is not None:
        backends.append(tdlib_api)
    backends.extend(discord_bots or [])
    return create_store, backends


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
) -> Tuple[Clients, List[Any]]:
    store_factory, backends = await create_store_factory(config)

    clients: Clients = {}
    for filesystem in config.filesystems.values():
        logger.info("Initializing filesystem %s", filesystem.name)
        clients[filesystem.name] = await Client.create(
            filesystem,
            config,
            store_factory,
            encryption_cfg=config.vulquantafs.encryption,
            replication=replication,
            cache=cache,
        )
    return clients, backends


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


async def check_kill_switch(config: Config) -> None:
    """With the kill switch on, refuse to start past a dead proxy.

    Every connection of a proxied platform runs through its tunnel only
    -- there is no direct fallback. This check keeps the consequence
    visible: instead of a server that comes up behind a tunnel that is
    down, the operator gets one clear line and the process stops.
    """
    if not config.network.kill_switch:
        return
    proxies = config.network.configured
    if not proxies:
        return
    used = set(used_network_platforms(config))
    for platform, proxy in proxies.items():
        if platform not in used:
            continue
        try:
            await verify_proxy(proxy)
        except ConnectionError as ex:
            raise SystemExit(
                f"kill_switch is on: the {platform} proxy ({proxy.display()}) "
                f"is unreachable ({ex}); refusing to start so no traffic "
                f"bypasses the tunnel"
            ) from ex
        logger.info("Kill switch check passed: %s via %s", platform, proxy.display())


# Open client connections get this long to finish during a Ctrl+C before
# the server force-closes them. A mounted WebDAV client keeps a connection
# alive for a long time; without a bound the shutdown waits indefinitely.
GRACEFUL_SHUTDOWN_SECONDS = 10

# While the cleanup runs, a heartbeat proves the process is still working
# on it instead of hanging. It beats from a daemon thread, so it keeps
# reporting even while the event loop is stuck inside a cleanup call.
SHUTDOWN_HEARTBEAT_SECONDS = 2.0

# One cleanup step may take this long; a step that overruns it (a backend
# session whose close never returns) is cancelled and abandoned, so the
# shutdown always terminates.
SHUTDOWN_STEP_TIMEOUT_SECONDS = 15.0


class _ShutdownHeartbeat:
    """A once-every-two-seconds progress line, beaten from its own thread."""

    def __init__(self, interval: float = SHUTDOWN_HEARTBEAT_SECONDS):
        self._interval = interval
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._beat, name="shutdown-heartbeat", daemon=True
        )
        self._thread.start()

    def _beat(self) -> None:
        while not self._stop.wait(self._interval):
            logger.info("Still shutting down...")

    def stop(self) -> None:
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=self._interval)


heartbeat = _ShutdownHeartbeat()

# Set once the cleanup phase runs: a Ctrl+C from then on only gets a note,
# so an impatient extra press cannot tear the cleanup in half.
_cleanup_running = threading.Event()


def _quiet_sigint(sig, frame) -> None:
    if _cleanup_running.is_set():
        logger.info("The shutdown is already running; please wait for it to finish")
        return
    logger.info("Shutdown requested")


class LoggedServer(Server):
    """Uvicorn's server with the whole shutdown narrated."""

    def handle_exit(self, sig, frame) -> None:
        if not self.should_exit:
            logger.info(
                "Shutdown signal received; VulquantaFS is shutting down "
                "cleanly (press Ctrl+C again to force it)"
            )
            heartbeat.start()
        else:
            logger.info("Shutdown forced; the remaining connections are dropped")
        super().handle_exit(sig, frame)

    async def shutdown(self, sockets: Optional[List[socket.socket]] = None) -> None:
        logger.info(
            "The web server is stopping; open client connections get up to "
            "%s seconds to finish",
            GRACEFUL_SHUTDOWN_SECONDS,
        )
        await super().shutdown(sockets)
        logger.info(
            "The web server stopped; the backends and the background workers "
            "are closed next"
        )


async def run_server(app, host: str, port: int, name: str):
    """Run a server with proper configuration"""
    logger.info(f"Starting {name} server on {host}:{port}")

    server_config = UvicornConfig(
        app,
        host=host,
        port=port,
        loop="none",
        log_level="info",
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )
    server = LoggedServer(config=server_config)
    await server.serve()


async def shutdown_step(
    description: str,
    action: Callable[[], Coroutine[Any, Any, None]],
    timeout: Optional[float] = None,
) -> None:
    """Run one cleanup step, however it ends.

    A failing step must not cut the rest of the teardown short, and a step
    that never returns must not hang the shutdown: each one is bounded,
    announces itself, and reports how long it took. ``asyncio.wait`` is
    used instead of ``wait_for`` so a step that swallows its cancellation
    is abandoned rather than waited for again.
    """
    if timeout is None:
        timeout = SHUTDOWN_STEP_TIMEOUT_SECONDS
    started = time.monotonic()
    logger.info("%s...", description[0].upper() + description[1:])

    async def call() -> None:
        # A close() that is still synchronous is finished the moment it
        # returns; only a coroutine has to be awaited.
        result = action()
        if inspect.isawaitable(result):
            await result

    task: asyncio.Task[None] = asyncio.create_task(call())
    _, pending = await asyncio.wait({task}, timeout=timeout)
    if pending:
        task.cancel()
        _, still_pending = await asyncio.wait({task}, timeout=1.0)
        if still_pending:
            logger.warning("%s: ignored the shutdown and is abandoned", description)
        else:
            logger.warning(
                "%s: did not finish within %.0fs and was cancelled",
                description,
                timeout,
            )
        return
    try:
        await task
    except asyncio.CancelledError:
        logger.warning("%s: interrupted by the shutdown", description)
    except Exception as ex:
        logger.warning("%s: %s", description, ex)
    else:
        logger.info("%s: done in %.1fs", description, time.monotonic() - started)


async def cancel_leftover_tasks() -> None:
    """Cancel background tasks still standing after the cleanup.

    Mostly library internals. They get a moment to unwind so nothing is
    left running when the process exits.
    """
    current = asyncio.current_task()
    leftover = [
        task for task in asyncio.all_tasks() if task is not current and not task.done()
    ]
    if not leftover:
        return
    for task in leftover:
        task.cancel()
    _, pending = await asyncio.wait(leftover, timeout=5.0)
    if pending:
        logger.warning(
            "%d background task(s) ignored the shutdown; they die with the process",
            len(pending),
        )


def log_goodbye(elapsed: float) -> None:
    """The shutdown's final line, boxed so it reads as a verdict."""
    message = f"VulquantaFS shut down successfully in {elapsed:.1f}s. Goodbye!"
    bar = "─" * (len(message) + 2)
    logger.info("┌%s┐", bar)
    logger.info("│ %s │", message)
    logger.info("└%s┘", bar)


async def shutdown(
    clients: Clients,
    workers: List[ReplicationWorker],
    heal_worker: MetadataHealWorker,
    sweeper: Optional[CacheSweeper],
    sftp_acceptor: Any,
    backends: List[Any],
    watchdog: EventLoopWatchdog,
) -> None:
    """Close everything, step by step, and never raise."""
    started = time.monotonic()
    _cleanup_running.set()
    logger.info("Shutting down VulquantaFS; please wait while everything is closed")
    heartbeat.start()
    previous_sigint: Any = None
    try:
        previous_sigint = signal.signal(signal.SIGINT, _quiet_sigint)
    except ValueError:
        # Not the main thread; the default handling stays in place.
        pass
    try:
        for worker in workers:
            await shutdown_step("Stopping a replication worker", worker.stop)
        await shutdown_step("Stopping the metadata heal worker", heal_worker.stop)
        # Size and dates read by listings since the last write
        # (``listing.stat_in_metadata``), and the metadata stores' own
        # resources (the GitLab HTTP session).
        for name, client in clients.items():
            await shutdown_step(
                f"Closing the listing stats of file system '{name}'",
                client.file_api.stats.close,
            )
            if client.metadata_api is not None:
                await shutdown_step(
                    f"Closing the metadata stores of file system '{name}'",
                    client.metadata_api.close,
                )
        if sweeper is not None:
            await shutdown_step("Stopping the cache sweeper", sweeper.stop)
        if sftp_acceptor:
            await shutdown_step(
                "Closing the SFTP server", _close_sftp_server(sftp_acceptor)
            )
        for backend in backends:
            close = getattr(backend, "close", None)
            if close is None:
                continue
            await shutdown_step(
                f"Closing backend session {type(backend).__name__}", close
            )
        await shutdown_step("Stopping the watchdog", watchdog.stop)
        await cancel_leftover_tasks()
    finally:
        heartbeat.stop()
        if previous_sigint is not None:
            try:
                signal.signal(signal.SIGINT, previous_sigint)
            except ValueError:
                pass
        _cleanup_running.clear()
    log_goodbye(time.monotonic() - started)


def _close_sftp_server(acceptor: Any) -> Callable[[], Coroutine[Any, Any, None]]:
    async def close() -> None:
        acceptor.close()
        await acceptor.wait_closed()

    return close


async def main():
    config = get_config()
    # Before anything logs: a password or token that appears in a message
    # is masked there, wherever it came from.
    register_config_secrets(config)
    log_startup_report(config)
    # Bound the heap arenas and keep transfer buffers on the mmap path,
    # before the backend sessions and the store writers exist: both
    # settings only apply to allocations made after them.
    if tune_allocator():
        logger.info(
            "Allocator tuned: buffers above 256 KiB are mmapped, two arenas, "
            "freed pages handed back"
        )
    # Size and dates read by listings since the last write (see the
    # shutdown): the watchdog reads the loop's pace off them while a
    # stall is ongoing, before any handler could log it.
    watchdog = EventLoopWatchdog()
    watchdog.start()
    # Before the first store exists, so every channel starts at this size.
    set_message_cache_size(config.vulquantafs.listing.message_cache_size)

    await check_kill_switch(config)
    await log_proxy_egress(config)

    # The memory keeper trims the allocator and switches tracemalloc on
    # when the process nears its ceiling; new uploads and sessions are
    # refused by the same guard once it is nearly there.
    guard = MemoryGuard(config.memory.max_mb)
    set_guard(guard)
    memory_keeper = MemoryKeeper(guard)
    memory_keeper.start()
    logger.info("Memory ceiling: %s", guard.describe())

    replication = ReplicationQueue(config.replication_queue_file)
    cache = create_cache(config)
    clients, backends = await create_clients(config, replication, cache)
    workers = await start_replication_workers(clients, config, replication)
    heal_worker = start_metadata_heal_worker(clients)

    app = create_app(clients, config, replication=replication, cache=cache)
    sweeper = start_cache_sweeper(cache, replication)

    try:
        sftp_acceptor = await start_sftp_server(clients, config)
    except Exception as ex:
        # A broken SFTP setup (port taken, unwritable host key) must not keep
        # the HTTP interface from coming up.
        logger.error("Failed to start the SFTP server: %s", ex)
        sftp_acceptor = None

    logger.info(
        "VulquantaFS is up: WebDAV on %s:%s%s",
        config.vulquantafs.server.host,
        config.vulquantafs.server.port,
        f", SFTP on port {config.vulquantafs.sftp.port}" if sftp_acceptor else "",
    )
    logger.info("Press Ctrl+C to stop VulquantaFS")

    try:
        await run_server(
            app,
            config.vulquantafs.server.host,
            config.vulquantafs.server.port,
            "VulquantaFS",
        )
    finally:
        await shutdown_step("Stopping the memory keeper", memory_keeper.stop)
        await shutdown(
            clients, workers, heal_worker, sweeper, sftp_acceptor, backends, watchdog
        )


def _failures_in(ex: BaseException) -> List[BaseException]:
    """Every error inside a (nested) exception group, in order."""
    if isinstance(ex, BaseExceptionGroup):
        found: List[BaseException] = []
        for inner in ex.exceptions:
            found.extend(_failures_in(inner))
        return found
    return [ex]


def run() -> None:
    """Run the shared server loop without changing the process-wide policy."""
    loop_name = os.environ.get("VULQUANTAFS_EVENT_LOOP", "asyncio").strip().lower()
    try:
        if loop_name == "uvloop":
            try:
                import uvloop
            except ImportError:
                logger.warning("uvloop is unavailable; falling back to asyncio")
            else:
                logger.info("Using uvloop event loop (explicitly enabled)")
                uvloop.run(main())
                return
        elif loop_name != "asyncio":
            raise SystemExit("VULQUANTAFS_EVENT_LOOP must be 'asyncio' or 'uvloop'")

        logger.info("Using asyncio event loop")
        asyncio.run(main())
    except KeyboardInterrupt:
        # Ctrl+C before the servers took the signal over, or while the
        # start-up work was still running: the work has unwound, all that
        # is left is a proper goodbye instead of a raw traceback.
        logger.info("VulquantaFS stopped. Goodbye!")
    except BaseExceptionGroup as group:
        # The start-up work runs in task groups, so the reason it failed
        # arrives wrapped: a backend login that could not get through the
        # proxy on this attempt, a metadata repo that refused. The
        # operator needs that reason, not a traceback of the wrapper that
        # buried it, and the boot ends either way.
        failures = _failures_in(group)
        if any(isinstance(failure, KeyboardInterrupt) for failure in failures):
            logger.info("VulquantaFS stopped. Goodbye!")
            return
        for failure in failures:
            logger.error(
                "VulquantaFS could not start: %s: %s",
                type(failure).__name__,
                failure,
            )
        raise SystemExit(1)


if __name__ == "__main__":
    run()
