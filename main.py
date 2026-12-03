import asyncio
import logging
import os
import signal
import socket
import sys
import threading
import time
from typing import (
    Any,
    Callable,
    Coroutine,
    List,
    Optional,
    Tuple,
)

from vulquantafs.utils.logger import setup_logging
from vulquantafs.utils.proxy import validate_platform_proxy, verify_proxy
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
from vulquantafs.utils.startup_report import (
    log_startup_report,
    used_network_platforms,
)


async def create_store_factory(
    config: Config,
) -> Tuple[StoreFactory, List[Any]]:
    """Log in to every backend the config uses and return the factory
    that turns a store config into a live store, plus the logged-in
    backend sessions (closed again on shutdown)."""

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
        logging.getLogger(__name__).info("Initializing filesystem %s", filesystem.name)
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


async def check_network(config: Config) -> None:
    """Check the configured proxies before any backend connects.

    First the schemes: a proxy a platform's client stack cannot speak
    (an https tunnel for Telethon or aiohttp, say) is a config error
    that deserves a clear line at startup, not a bare library exception
    on every connect. Then, with the kill switch on, the reachability:
    every backend connection of a proxied platform is built to run
    through its tunnel only -- there is no direct fallback anywhere --
    so instead of a server that comes up and fails (or, worse, appears
    to work) behind a tunnel that is down, the operator gets one clear
    line and the process stops.
    """
    proxies = config.network.configured
    if not proxies:
        return
    logger = logging.getLogger(__name__)
    used = set(used_network_platforms(config))
    for platform, proxy in proxies.items():
        if platform not in used:
            continue
        try:
            validate_platform_proxy(platform, proxy)
        except ValueError as ex:
            raise SystemExit(f"network.backends.{platform}: {ex}") from ex
    if not config.network.kill_switch:
        return
    for platform, proxy in proxies.items():
        if platform not in used:
            continue
        try:
            await verify_proxy(proxy)
        except ConnectionError as ex:
            raise SystemExit(
                f"kill_switch is on: the {platform} proxy "
                f"({proxy.display()}) is unreachable ({ex}); refusing to "
                f"start so no traffic bypasses the tunnel"
            ) from ex
        logger.info("Kill switch check passed: %s via %s", platform, proxy.display())


# The open client connections get this long to finish during a Ctrl+C
# before the server force-closes them. A mounted WebDAV client keeps a
# connection alive for a long time; without a bound the shutdown waits
# for it indefinitely and the console reads as a hang.
GRACEFUL_SHUTDOWN_SECONDS = 10

# While the shutdown runs, a heartbeat proves the process is still
# working on it instead of hanging. It beats from a daemon thread, so
# it keeps reporting even while the event loop itself is stuck inside
# a cleanup call.
SHUTDOWN_HEARTBEAT_SECONDS = 2.0

# One cleanup step may take this long; a step that overruns it (a
# backend session whose close never returns) is cancelled and
# abandoned, so the shutdown always terminates.
SHUTDOWN_STEP_TIMEOUT_SECONDS = 15.0

_heartbeat_thread: Optional[threading.Thread] = None
_heartbeat_stop = threading.Event()

# Set once the shutdown's cleanup phase is running: a Ctrl+C from then
# on only gets a note that the shutdown is already under way (every
# step is bounded), so an impatient extra Ctrl+C cannot cut the
# cleanup short and leave the process half-closed.
_shutdown_cleanup_running = threading.Event()
_cleanup_ctrl_c_presses = 0


def _handle_sigint(sig, frame) -> None:
    global _cleanup_ctrl_c_presses
    if _shutdown_cleanup_running.is_set():
        _cleanup_ctrl_c_presses += 1
        if _cleanup_ctrl_c_presses >= 2:
            logging.getLogger(__name__).warning(
                "Force exit; the cleanup was abandoned mid-way"
            )
            if "PYTEST_CURRENT_TEST" not in os.environ:
                os._exit(1)
            return
        logging.getLogger(__name__).info(
            "The shutdown is already running; every remaining step is "
            "bounded, there is nothing to wait out"
        )
        return
    raise KeyboardInterrupt


def _heartbeat() -> None:
    logger = logging.getLogger(__name__)
    while not _heartbeat_stop.wait(SHUTDOWN_HEARTBEAT_SECONDS):
        logger.info("Still shutting down...")


def _start_heartbeat() -> None:
    global _heartbeat_thread
    if _heartbeat_thread is None or not _heartbeat_thread.is_alive():
        _heartbeat_stop.clear()
        _heartbeat_thread = threading.Thread(
            target=_heartbeat, name="shutdown-heartbeat", daemon=True
        )
        _heartbeat_thread.start()


def _stop_heartbeat() -> None:
    global _heartbeat_thread
    _heartbeat_stop.set()
    thread, _heartbeat_thread = _heartbeat_thread, None
    if (
        thread is not None
        and thread.is_alive()
        and thread is not threading.current_thread()
    ):
        # The wait above returns as soon as the stop event is set, so
        # this only ever waits out the beat currently being logged.
        thread.join(timeout=SHUTDOWN_HEARTBEAT_SECONDS)


class LoggedServer(Server):
    """Uvicorn's server with the whole shutdown narrated.

    The first Ctrl+C announces itself and starts the heartbeat; a second
    one drops the remaining connections immediately instead of waiting
    out the graceful timeout again.
    """

    def handle_exit(self, sig, frame) -> None:
        logger = logging.getLogger(__name__)
        if not self.should_exit:
            logger.info(
                "Shutdown signal received; VulquantaFS is shutting down "
                "cleanly (press Ctrl+C again to force it)"
            )
            _start_heartbeat()
        else:
            logger.info("Shutdown forced; the remaining connections are dropped")
        super().handle_exit(sig, frame)

    async def shutdown(self, sockets: Optional[List[socket.socket]] = None) -> None:
        logger = logging.getLogger(__name__)
        logger.info(
            "The web server is stopping; open client connections get "
            "up to %s seconds to finish",
            GRACEFUL_SHUTDOWN_SECONDS,
        )
        await super().shutdown(sockets)
        logger.info(
            "The web server stopped; the backends and the background "
            "workers are closed next"
        )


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
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )
    server = LoggedServer(config=server_config)
    await server.serve()


async def _shutdown_step(
    logger: logging.Logger,
    description: str,
    action: Callable[[], Coroutine[Any, Any, None]],
) -> None:
    """Run one cleanup step during shutdown, however it ends.

    A Ctrl+C that lands mid-cleanup cancels every await; a failing step
    must not cut the rest of the teardown short (or turn the console
    into a traceback the user did not ask for), so each step carries its
    own error message and the shutdown carries on. Every step announces
    itself before it starts and reports how long it took, so a slow
    step reads as progress instead of a hang.
    """
    started = time.monotonic()
    logger.info("%s...", description[0].upper() + description[1:])
    # Deliberately not ``asyncio.wait_for``: on a timeout it waits for
    # the cancelled step to actually finish, and a step that swallows
    # its cancellation would hang the shutdown all over again. Waiting
    # on the task here is bounded, and a step that ignores even the
    # cancellation is simply left behind.
    task: asyncio.Task[None] = asyncio.create_task(action())
    _, pending = await asyncio.wait({task}, timeout=SHUTDOWN_STEP_TIMEOUT_SECONDS)
    if pending:
        task.cancel()
        await asyncio.wait({task}, timeout=1)
        logger.warning(
            "%s: did not finish within %.0fs; it is abandoned and the "
            "shutdown continues",
            description,
            SHUTDOWN_STEP_TIMEOUT_SECONDS,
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


async def _cancel_leftover_tasks(logger: logging.Logger) -> None:
    """Cancel the background tasks that are still standing after the
    cleanup (a backend library's internals, mostly) and give them a
    moment to unwind, so nothing is left running when the process
    exits."""
    current = asyncio.current_task()
    leftover = [
        task for task in asyncio.all_tasks() if task is not current and not task.done()
    ]
    for task in leftover:
        task.cancel()
    if not leftover:
        return
    _, pending = await asyncio.wait(leftover, timeout=5)
    if pending:
        logger.warning(
            "%d background task(s) ignored the shutdown; they are "
            "abandoned and die with the process",
            len(pending),
        )


def _log_goodbye(logger: logging.Logger, elapsed: float) -> None:
    """The shutdown's final line, boxed so it reads as a verdict."""
    message = f"VulquantaFS shut down successfully in {elapsed:.1f}s. Goodbye!"
    bar = "─" * (len(message) + 2)
    logger.info("┌%s┐", bar)
    logger.info("│ %s │", message)
    logger.info("└%s┘", bar)


async def main():
    logger = logging.getLogger(__name__)
    config = get_config()
    # First thing after the config exists: the environment and the
    # secret-free config, so every later log (and bug report) starts
    # from the same clear picture.
    log_startup_report(config)
    # Size and dates read by listings since the last write (see the
    # finally block): the watchdog reads the loop's pace off them while
    # a stall is ongoing, before any handler could log it.
    watchdog = EventLoopWatchdog()
    watchdog.start()
    # Before the first store exists, so every channel starts at this size.
    set_message_cache_size(config.vulquantafs.listing.message_cache_size)

    await check_network(config)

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
        shutdown_started = time.monotonic()
        _shutdown_cleanup_running.set()
        logger.info("Shutting down VulquantaFS; please wait while everything is closed")
        for worker in workers:
            await _shutdown_step(logger, "Stopping a replication worker", worker.stop)
        await _shutdown_step(
            logger, "Stopping the metadata heal worker", heal_worker.stop
        )
        # Size and dates read by listings since the last write
        # (``listing.stat_in_metadata``), and the metadata stores' own
        # resources (the GitLab HTTP session).
        for name, client in clients.items():
            await _shutdown_step(
                logger,
                f"Closing the listing stats of file system '{name}'",
                client.file_api.stats.close,
            )
            if client.metadata_api is not None:
                await _shutdown_step(
                    logger,
                    f"Closing the metadata stores of file system '{name}'",
                    client.metadata_api.close,
                )
        if sweeper is not None:
            await _shutdown_step(logger, "Stopping the cache sweeper", sweeper.stop)
        if sftp_acceptor:

            async def _close_sftp():
                sftp_acceptor.close()
                await sftp_acceptor.wait_closed()

            await _shutdown_step(logger, "Closing the SFTP server", _close_sftp)
        for backend in backends:
            await _shutdown_step(logger, "Closing a backend session", backend.close)
        await _shutdown_step(logger, "Stopping the watchdog", watchdog.stop)
        await _cancel_leftover_tasks(logger)
        _stop_heartbeat()
        # A goodbye that says "successfully" must not paper over a failure:
        # when an exception is on its way out (uvicorn could not bind the
        # port, say), the cleanup still runs to the end, but the verdict
        # names the error and the exception keeps propagating, so the
        # process reports a failing exit code.
        if sys.exc_info()[0] is not None:
            logger.error(
                "VulquantaFS shut down after an error in %.1fs",
                time.monotonic() - shutdown_started,
            )
        else:
            _log_goodbye(logger, time.monotonic() - shutdown_started)
            if "PYTEST_CURRENT_TEST" not in os.environ:
                # Everything was closed cleanly (or explicitly abandoned
                # and logged); exit the process outright instead of
                # letting a leftover library thread or a
                # cancellation-defying task keep the console hostage
                # after the goodbye.
                os._exit(0)


def run() -> None:
    """Run the shared server loop without changing the process-wide policy."""
    logger = logging.getLogger(__name__)
    loop_name = os.environ.get("VULQUANTAFS_EVENT_LOOP", "asyncio").strip().lower()
    # One Ctrl+C is always enough. While the servers run, uvicorn turns
    # the signal into a graceful stop (see LoggedServer); before they
    # run it aborts the start-up, and after uvicorn has handed the
    # signal handling back, the handler above keeps an impatient extra
    # Ctrl+C from cutting the cleanup short.
    original_sigint = signal.signal(signal.SIGINT, _handle_sigint)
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
        # Ctrl+C while the servers were still starting (once they run,
        # uvicorn turns the signal into a graceful stop and ``main``
        # finishes through its own cleanup). The start-up work already
        # unwound; all that is left is a proper goodbye instead of a
        # raw traceback.
        logger.info("VulquantaFS stopped before it finished starting. Goodbye!")
    finally:
        signal.signal(signal.SIGINT, original_sigint)


if __name__ == "__main__":
    run()
