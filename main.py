import asyncio
import logging
import os
import signal
from typing import List, Optional

from vulquantafs.utils.logger import setup_logging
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
from vulquantafs.config_ext import ExtConfig, load_ext_config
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
from vulquantafs.memlimit import MemoryBudget
from vulquantafs.netproxy import ProxyUnavailable, check_service_proxy, redact_proxy_url
from vulquantafs.startup import print_banner
from vulquantafs.utils.message_cache import set_message_cache_size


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


def _services_in_use(config: Config) -> set[str]:
    """Services whose traffic this deployment actually carries.

    Only their proxies are verified at startup: a proxy configured for a
    service nothing uses must not block (or be warned about at) boot.
    """
    uses = getattr(config, "uses_backend", None)
    used = (
        {name for name, flag in uses.items() if flag}
        if isinstance(uses, dict)
        else set()
    )
    filesystems = getattr(config, "filesystems", None)
    if isinstance(filesystems, dict):
        for filesystem in filesystems.values():
            for store in filesystem.metadata_stores:
                if store.type.value == "github_repo":
                    used.add("github")
                elif store.type.value == "gitlab_repo":
                    used.add("gitlab")
    return used


async def verify_network(ext: ExtConfig, config: Config) -> None:
    """Prove every in-use service proxy completes a real tunnel handshake.

    With the service's kill switch on, an unreachable proxy refuses the
    start (``SystemExit``): configured traffic must never silently fall
    back to a direct connection. Without it, startup continues and the
    warning says operations on that service will fail until the proxy
    returns -- they still cannot bypass the proxy, because the backends
    are constructed with it. Traffic for services without a proxy is
    unaffected either way.
    """
    logger = logging.getLogger(__name__)
    used = _services_in_use(config)
    for service in ("telegram", "discord", "github", "gitlab"):
        backend = ext.network.for_service(service)
        if not backend.proxy or service not in used:
            continue
        try:
            parsed = await check_service_proxy(service, backend.proxy)
        except (ProxyUnavailable, ValueError) as ex:
            route = redact_proxy_url(backend.proxy)
            if backend.kill_switch:
                logger.error(
                    "network.backends.%s: proxy %s is unreachable (%s); "
                    "refusing to start with the kill switch on",
                    service,
                    route,
                    ex,
                )
                raise SystemExit(
                    f"network.backends.{service}: proxy {route} is unreachable "
                    f"({ex}); refusing to start with the kill switch on"
                ) from ex
            logger.warning(
                "network.backends.%s: proxy %s is unreachable (%s); %s "
                "operations will fail until it returns (no direct fallback)",
                service,
                route,
                ex,
                service,
            )
        else:
            logger.info(
                "network.backends.%s: proxy %s reachable", service, parsed.redacted_url
            )


async def _memory_watchdog(budget: MemoryBudget) -> None:
    """Log (never act on) a soft budget that stays exceeded.

    Reached-budget behaviour is deferral at the operation level; this
    loop only makes a sustained excess visible without spamming: once on
    crossing, then every five minutes while it lasts.
    """
    logger = logging.getLogger(__name__)
    over = False
    while True:
        await asyncio.sleep(300)
        now_over = budget.over_limit()
        if now_over and not over:
            logger.warning(
                "Memory budget exceeded (%s); new heavyweight operations "
                "are deferred, running ones continue on bounded buffers",
                budget.describe(),
            )
        elif now_over:
            logger.warning("Memory budget still exceeded (%s)", budget.describe())
        over = now_over


SHUTDOWN_STEP_TIMEOUT_S = 15.0


async def _shutdown_step(name: str, coro, timeout: float = SHUTDOWN_STEP_TIMEOUT_S) -> None:
    """One narrated, time-bounded cleanup step.

    A step that overruns is abandoned (and logged) instead of trapping
    the shutdown forever; Ctrl+C during cleanup is the force-exit hatch
    (see ``_install_force_exit_handlers``).
    """
    logger = logging.getLogger(__name__)
    logger.info("Shutdown: stopping %s", name)
    try:
        await asyncio.wait_for(coro, timeout)
    except TimeoutError:
        logger.warning(
            "Shutdown: %s did not finish within %.0fs; abandoning it and continuing",
            name,
            timeout,
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Shutdown: %s failed; continuing with the remaining steps", name)
    else:
        logger.info("Shutdown: %s stopped", name)


async def _cancel_leftover_tasks() -> None:
    current = asyncio.current_task()
    pending = [
        task for task in asyncio.all_tasks() if task is not current and not task.done()
    ]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _install_force_exit_handlers() -> None:
    """Second-signal force exit while cleanup runs (main thread only).

    The first Ctrl+C/SIGTERM starts the graceful sequence (uvicorn stops
    accepting, the finally-steps below run). Pressing again during
    cleanup warns; a further press exits immediately with the
    conventional 128+signum code instead of trapping the operator.
    """
    logger = logging.getLogger(__name__)
    presses = {"count": 0}

    def handler(signum, _frame):
        presses["count"] += 1
        if presses["count"] == 1:
            logger.warning(
                "Shutdown already in progress; press Ctrl+C once more to force exit"
            )
        else:
            logger.error("Forcing immediate exit")
            os._exit(128 + signum)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError) as ex:
            logger.debug("Signal handlers unavailable in this thread (%s)", ex)


async def main():
    logger = logging.getLogger(__name__)
    config = get_config()
    # Additive configuration (proxies/memory/admins). A malformed block
    # aborts startup here, before anything is logged in or opened.
    ext = load_ext_config()
    print_banner(config, ext)
    budget = MemoryBudget(ext.memory.max_mb)
    await verify_network(ext, config)
    # Size and dates read by listings since the last write (see the
    # finally block): the watchdog reads the loop's pace off them while
    # a stall is ongoing, before any handler could log it.
    watchdog = EventLoopWatchdog()
    watchdog.start()
    # Before the first store exists, so every channel starts at this size.
    set_message_cache_size(config.vulquantafs.listing.message_cache_size)

    replication = ReplicationQueue(config.replication_queue_file)
    cache = create_cache(config)
    clients = await create_clients(config, replication, cache)
    workers = await start_replication_workers(clients, config, replication)
    heal_worker = start_metadata_heal_worker(clients)

    app = create_app(clients, config, replication=replication, cache=cache)
    sweeper = start_cache_sweeper(cache, replication)
    memory_task = asyncio.create_task(_memory_watchdog(budget))

    try:
        sftp_acceptor = await start_sftp_server(clients, config)
    except Exception as ex:
        # A broken SFTP setup (port taken, unwritable host key) must not keep
        # the HTTP interface from coming up.
        logger.error("Failed to start the SFTP server: %s", ex)
        sftp_acceptor = None

    clean_shutdown = False
    try:
        await run_server(
            app,
            config.vulquantafs.server.host,
            config.vulquantafs.server.port,
            "VulquantaFS",
        )
        clean_shutdown = True
    finally:
        # One Ctrl+C (SIGINT) or SIGTERM lands here: uvicorn has stopped
        # accepting new connections and drained what it could; now flush
        # and close, step by narrated step, each time-bounded so a wedged
        # backend cannot trap the exit. The memory watchdog and any
        # leftover background tasks are cancelled, never awaited forever.
        _install_force_exit_handlers()
        logger.info(
            "Shutdown signal received; stopping workers and flushing "
            "pending operations"
        )
        memory_task.cancel()
        await asyncio.gather(memory_task, return_exceptions=True)
        for worker in workers:
            await _shutdown_step("a replication worker", worker.stop())
        await _shutdown_step("the metadata heal worker", heal_worker.stop())
        await _shutdown_step("leftover background tasks", _cancel_leftover_tasks())
        # Size and dates read by listings since the last write
        # (``listing.stat_in_metadata``), and the metadata stores' own
        # resources (the GitLab HTTP session).
        for name, client in clients.items():
            await _shutdown_step(f"file stats of {name}", client.file_api.stats.close())
            if client.metadata_api is not None:
                await _shutdown_step(f"metadata of {name}", client.metadata_api.close())
        if sweeper is not None:
            await _shutdown_step("the cache sweeper", sweeper.stop())
        if sftp_acceptor:
            sftp_acceptor.close()
            await _shutdown_step("the SFTP server", sftp_acceptor.wait_closed())
        await _shutdown_step("the event-loop watchdog", watchdog.stop())
        if clean_shutdown:
            logger.info("Shutdown completed successfully")
        else:
            logger.warning(
                "Shutdown finished after an error; see the log above for the cause"
            )


def _run() -> None:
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
            uvloop.run(main())
            return
    elif loop_name != "asyncio":
        raise SystemExit("VULQUANTAFS_EVENT_LOOP must be 'asyncio' or 'uvloop'")

    logger.info("Using asyncio event loop")
    asyncio.run(main())


def run() -> None:
    try:
        _run()
    except KeyboardInterrupt:
        # uvicorn re-raises SIGINT after main()'s cleanup has run; the
        # shutdown already completed (and was narrated there), so this is
        # a clean exit 0. Real startup errors (port taken, bad config,
        # kill-switch refusal) propagate untouched with their own codes.
        logging.getLogger(__name__).info("Shutdown completed successfully")
        raise SystemExit(0) from None


if __name__ == "__main__":
    run()
