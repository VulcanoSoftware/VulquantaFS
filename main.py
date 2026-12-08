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
from vulquantafs.utils.memory import (
    configure_allocator,
    configure_memory_gate,
    freeze_boot_objects,
    maybe_start_tracemalloc,
)
from vulquantafs.utils.proxy import validate_platform_proxy, verify_proxy
from vulquantafs.utils.watchdog import EventLoopWatchdog

setup_logging()
# Before any thread, executor or connection exists: the arena cap must
# be in place while the heaps are still young to shape how they grow.
configure_allocator()
# When the operator is hunting a memory growth, tracing has to start
# before the allocations it should attribute.
maybe_start_tracemalloc()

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

# Set as soon as the shutdown begins (the first Ctrl+C that reaches
# uvicorn): a signal from then on only gets a note that the shutdown is
# already under way (every step is bounded), so an impatient extra
# Ctrl+C cannot cut the cleanup short and leave the process
# half-closed. Uvicorn also re-delivers the captured Ctrl+C once it has
# restored the signal handlers after the graceful stop, so without this
# flag that redelivery would arrive before the cleanup and look like a
# brand-new interrupt.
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
            # From here every signal is a nudge at a shutdown that is
            # already running, never a fresh interrupt; see the flag.
            _shutdown_cleanup_running.set()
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
    # Before any client can upload: the gate decides whether new work is
    # admitted, and the cap is read from the config or the cgroup limit.
    configure_memory_gate(config.memory.max_mb)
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
    # The boot graph (the metadata tree above all) is here and permanent;
    # take it out of every later gen-2 walk before the write traffic and
    # its growing heap arrive.
    freeze_boot_objects()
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
                "VulquantaFS shut down after an error (%s) in %.1fs",
                sys.exc_info()[1],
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


def _run_loop(loop: asyncio.AbstractEventLoop, coro: Coroutine[Any, Any, None]) -> None:
    """Run ``coro`` on ``loop`` without asyncio.Runner's SIGINT takeover.

    ``asyncio.run`` (and ``uvloop.run``) install the runner's own SIGINT
    handler for the duration, which would replace ``_handle_sigint``:
    the Ctrl+C that uvicorn re-delivers after the graceful stop (see
    ``capture_signals`` in uvicorn's server) would then cancel the main
    task mid-cleanup instead of being answered by this module's own
    handler, and an impatient extra Ctrl+C during the cleanup would
    never reach the force-exit logic either.
    """
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(coro)
    finally:
        try:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.run_until_complete(loop.shutdown_default_executor())
        finally:
            asyncio.set_event_loop(None)
            loop.close()


def _boot_failure_causes(error: BaseException) -> List[BaseException]:
    """Flatten a failure (an exception group in particular) into the
    individual causes a start-up log should name."""
    if isinstance(error, BaseExceptionGroup):
        causes: List[BaseException] = []
        for cause in error.exceptions:
            causes.extend(_boot_failure_causes(cause))
        return causes
    return [error]


def _report_boot_failure(error: BaseException) -> None:
    """Name every cause of a failed start-up on one line each.

    The backend logins run in a task group, so their failures arrive
    packed in an exception group; a bare traceback would bury the actual
    causes under the wrapping machinery. Each cause gets its own
    ``VulquantaFS could not start`` line, and the process still exits 1.
    """
    logger = logging.getLogger(__name__)
    for cause in _boot_failure_causes(error):
        logger.error("VulquantaFS could not start: %s", cause)


def run() -> None:
    """Run the shared server loop without changing the process-wide policy."""
    logger = logging.getLogger(__name__)
    loop_name = os.environ.get("VULQUANTAFS_EVENT_LOOP", "asyncio").strip().lower()
    # One Ctrl+C is always enough. While the servers run, uvicorn turns
    # the signal into a graceful stop (see LoggedServer) and re-delivers
    # it once the handlers are back; before the servers run the handler
    # below aborts the start-up, and afterwards it keeps an impatient
    # extra Ctrl+C from cutting the cleanup short.
    original_sigint = signal.signal(signal.SIGINT, _handle_sigint)
    try:
        if loop_name == "uvloop":
            try:
                import uvloop
            except ImportError:
                logger.warning("uvloop is unavailable; falling back to asyncio")
            else:
                logger.info("Using uvloop event loop (explicitly enabled)")
                _run_loop(uvloop.new_event_loop(), main())
                return
        elif loop_name != "asyncio":
            raise SystemExit("VULQUANTAFS_EVENT_LOOP must be 'asyncio' or 'uvloop'")

        logger.info("Using asyncio event loop")
        _run_loop(asyncio.new_event_loop(), main())
    except KeyboardInterrupt:
        # Ctrl+C while the servers were still starting (once they run,
        # uvicorn turns the signal into a graceful stop and ``main``
        # finishes through its own cleanup). The start-up work already
        # unwound; all that is left is a proper goodbye instead of a
        # raw traceback.
        logger.info("VulquantaFS stopped before it finished starting. Goodbye!")
    except BaseExceptionGroup as group:
        _report_boot_failure(group)
        raise SystemExit(1) from group
    except Exception as error:
        _report_boot_failure(error)
        raise SystemExit(1) from error
    finally:
        signal.signal(signal.SIGINT, original_sigint)


if __name__ == "__main__":
    run()
