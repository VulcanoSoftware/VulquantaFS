import asyncio
import contextlib
import logging
import os
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlsplit

from vulquantafs.utils.logger import flush_logging, setup_logging
from vulquantafs.utils.memory_monitor import MemoryMonitor
from vulquantafs.utils.watchdog import EventLoopWatchdog

setup_logging()

from uvicorn.config import Config as UvicornConfig
from uvicorn.server import Server

from vulquantafs import faults, netproxy
from vulquantafs.app import create_app
from vulquantafs.app.http_protocol import InterimProtocol
from vulquantafs.app.sftp import start_sftp_server
from vulquantafs.backends.base import IStore
from vulquantafs.backends.discord import factory as discord
from vulquantafs.backends.telegram import factory as telegram
from vulquantafs.config import (
    Config,
    MetadataType,
    StoreConfig,
    expand_path,
    get_config,
)
from vulquantafs.core import Client, Clients
from vulquantafs.core.client import StoreFactory
from vulquantafs.core.gitlab_token_rotation import (
    GitlabTokenRotator,
    GitlabTokenWorker,
)
from vulquantafs.core.local_cache import CacheSweeper, LocalCache
from vulquantafs.core.metadata_healing import MetadataHealWorker
from vulquantafs.core.replication import (
    ReplicationQueue,
    ReplicationWorker,
    queue_backup_pusher,
    queue_descriptor_gaps,
    restore_replication_backups,
)
from vulquantafs.passwords import warn_about_plaintext
from vulquantafs.shutdown import Shutdown, wait_for_transfers
from vulquantafs.speedtest import SpeedtestWorker
from vulquantafs.startup import print_banner
from vulquantafs.utils import memlimit
from vulquantafs.utils.message_cache import set_message_cache_size

# In the data directory: the last result, for a start without a fresh one.
SPEEDTEST_FILE = "speedtest.json"

# Closers of everything a backend login opened, run by the graceful shutdown.
_backend_closers: List[Callable[[], Awaitable[None]]] = []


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
    if tdlib_api is not None:
        _backend_closers.append(tdlib_api.close)
    if discord_bots:

        async def close_discord() -> None:
            await asyncio.gather(
                *(bot.close() for bot in discord_bots), return_exceptions=True
            )

        _backend_closers.append(close_discord)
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


RESTORE_PATIENCE_S = 30.0
_background_tasks: set[asyncio.Task] = set()


async def _restore_backups_without_blocking(
    clients: Clients, replication: ReplicationQueue
) -> None:
    """Seed the queue from the stores' snapshots, but never hold the servers
    back for it.

    A slow or unreadable metadata store (a huge tree, a key that no longer
    opens it) used to keep the SFTP and WebDAV ports closed for as long as
    the read took. The snapshot only matters for work the tree cannot derive,
    so past the patience it carries on in the background."""
    restore = asyncio.create_task(restore_replication_backups(clients, replication))
    _background_tasks.add(restore)
    restore.add_done_callback(_background_tasks.discard)
    try:
        await asyncio.wait_for(asyncio.shield(restore), RESTORE_PATIENCE_S)
    except asyncio.TimeoutError:
        logging.getLogger(__name__).warning(
            "Reading the replication queue backups takes longer than %d s; "
            "starting the servers and finishing it in the background",
            int(RESTORE_PATIENCE_S),
        )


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
    await _restore_backups_without_blocking(clients, replication)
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


_servers: List[Server] = []


@contextlib.contextmanager
def _signals_belong_to_shutdown():
    """Stand-in for uvicorn's own signal capture.

    Uvicorn would install its handlers for the duration of ``serve()`` and
    re-raise the signal afterwards; the single orderly shutdown in
    :class:`vulquantafs.shutdown.Shutdown` owns Ctrl+C and SIGTERM instead.
    """
    yield


KEEP_ALIVE_S = 75


async def run_server(app, host: str, port: int, name: str):
    """Run a server with proper configuration"""
    logger = logging.getLogger(__name__)
    logger.info(f"Starting {name} server on {host}:{port}")

    server_config = UvicornConfig(
        app,
        host=host,
        port=port,
        loop="none",
        http=InterimProtocol,
        log_level="info",
        # Uvicorn's own 5 seconds end a connection between two requests of a
        # client that is busy elsewhere, sometimes just as it sends the next.
        timeout_keep_alive=KEEP_ALIVE_S,
    )
    server = Server(config=server_config)
    server.capture_signals = _signals_belong_to_shutdown  # type: ignore[method-assign]
    _servers.append(server)
    try:
        await server.serve()
    finally:
        if server in _servers:
            _servers.remove(server)


def proxy_targets(config: Config) -> Dict[str, List[tuple[str, int]]]:
    """For each service this configuration uses: where its traffic goes."""
    targets: Dict[str, List[tuple[str, int]]] = {}
    if config.uses_backend["telegram"]:
        targets["telegram"] = list(netproxy.TELEGRAM_DCS)
    if config.uses_backend["discord"]:
        targets["discord"] = [netproxy.DEFAULT_TARGETS["discord"]]
    for fs in config.filesystems.values():
        for meta in fs.metadata_stores:
            if meta.type == MetadataType.GITHUB_REPO:
                targets.setdefault("github", [netproxy.DEFAULT_TARGETS["github"]])
            elif meta.type == MetadataType.GITLAB_REPO and meta.gitlab_repo:
                url = urlsplit(meta.gitlab_repo.base_url)
                port = url.port or (443 if url.scheme == "https" else 80)
                host = (url.hostname or "gitlab.com", port)
                if host not in targets.setdefault("gitlab", []):
                    targets["gitlab"].append(host)
    return targets


async def prepare_network(config: Config) -> None:
    """Install the proxies and check them before any client is built.

    A proxy that cannot open a tunnel stops the start when its kill switch
    is on and is dropped (direct connection, warning) when it is off.
    """
    netproxy.install(config.network)
    await netproxy.verify_proxies(config.network, proxy_targets(config))
    # Always hooked: a simulated GitHub outage must reach PyGithub too; the
    # proxy part applies only when one is configured.
    netproxy.install_github_proxy(netproxy.proxy_for("github"))


async def _serve_until_shutdown(app, config: Config, shutdown: Shutdown) -> None:
    """Run the HTTP server; on the first signal ask it to leave, bounded.

    Uvicorn waits for open connections without limit; the shutdown budget
    caps that wait, after which the remaining connections are cut.
    """
    serve = asyncio.create_task(
        run_server(
            app,
            config.vulquantafs.server.host,
            config.vulquantafs.server.port,
            "VulquantaFS",
        )
    )
    requested = asyncio.create_task(shutdown.requested.wait())
    try:
        await asyncio.wait({serve, requested}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        requested.cancel()
    if serve.done():
        serve.result()  # a server that failed to start raises here
        return
    for server in list(_servers):
        server.should_exit = True
    # One budget for everything: HTTP draining gets at most half of what is
    # left, so the cleanup steps in Shutdown.run() keep the rest.
    drain = shutdown.remaining() / 2
    done, _ = await asyncio.wait({serve}, timeout=drain)
    if not done:
        logging.getLogger(__name__).warning(
            "HTTP connections still open after %g s; closing them", drain
        )
        for server in list(_servers):
            server.force_exit = True
        await asyncio.wait({serve}, timeout=min(1.0, shutdown.remaining() / 4))
    if serve.done() and not serve.cancelled():
        serve.result()


async def main():
    logger = logging.getLogger(__name__)
    config = get_config()
    # What is secret is decided in vulquantafs.redact; nothing below prints
    # configuration on its own.
    speedtest = SpeedtestWorker(
        config.vulquantafs.bandwidth, expand_path(SPEEDTEST_FILE)
    )
    try:
        # The proxies first: the speed test may not leave past them.
        await prepare_network(config)
        await speedtest.first_look()
    finally:
        # Also when the network stops the start: the report helps to see why.
        print_banner(config, internet=speedtest.rows())
    warn_about_plaintext(config.vulquantafs.users)
    _backend_closers.clear()
    memlimit.install(memlimit.MemoryBudget(config.vulquantafs.memory))
    # Size and dates read by listings since the last write (see the
    # finally block): the watchdog reads the loop's pace off them while
    # a stall is ongoing, before any handler could log it.
    watchdog = EventLoopWatchdog()
    watchdog.start()
    memory_monitor = MemoryMonitor()
    memory_monitor.start()
    # Reclaims garbage and hands memory back on its own (over the budget, or
    # after strong growth), not only when a new upload asks for admission.
    memory_watch = asyncio.create_task(memlimit.current().watch(), name="memory-watch")
    # Before the first store exists, so every channel starts at this size.
    set_message_cache_size(config.vulquantafs.listing.message_cache_size)

    replication = ReplicationQueue(config.replication_queue_file)
    cache = create_cache(config)
    token_worker = GitlabTokenWorker(GitlabTokenRotator.from_config(config))
    await token_worker.first_look()
    clients = await create_clients(config, replication, cache)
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

    # Startup (bot sign-ins) is CPU-bound and must not be slowed by tracing.
    memory_monitor.start_tracing()

    shutdown = Shutdown(config.vulquantafs.shutdown_timeout_s)

    async def flush_pending() -> None:
        # The background workers stop side by side and get at most a third
        # of the step's share, so a slow one cannot use up the time the
        # file systems' final metadata close needs below. ``asyncio.wait``
        # does not wait for a stop that is late to answer its cancellation:
        # it is left behind and reported.
        stops = [
            asyncio.ensure_future(stop())
            for stop in (
                *(w.stop for w in workers),
                heal_worker.stop,
                token_worker.stop,
                speedtest.stop,
            )
        ]
        _, late = await asyncio.wait(stops, timeout=shutdown.step_remaining() / 3)
        if late:
            logger.warning(f"{len(late)} background worker(s) did not stop in time")

        # Size and dates read by listings since the last write
        # (``listing.stat_in_metadata``), and the metadata stores' own
        # resources (the GitLab HTTP session).
        # Each file system writes its listing stats and then closes its
        # metadata store (the final push of pending metadata). The stats
        # write is best effort and may take half of the step's share, so the
        # close always gets its turn; both take the same metadata write lock,
        # so a stats write still running then delays the close by as long as
        # it holds the lock. The file systems run side by side, so a slow one
        # cannot keep the others from closing.
        async def close_filesystem(client: Any) -> None:
            try:
                await asyncio.wait_for(
                    client.file_api.stats.close(),
                    # No floor: with a tiny budget the close still keeps half.
                    timeout=shutdown.step_remaining() / 2,
                )
            except TimeoutError:
                logger.warning("Listing stats were not written in time")
            if client.metadata_api is not None:
                await client.metadata_api.close()

        # Deletions a simulated outage refused, before the backends close:
        # most now, within a quarter of the share, and once more after the
        # final metadata writes, which can refuse (and keep) new ones.
        await faults.run_deferred(shutdown.step_remaining() / 4)
        # The metadata closes stop being waited for when only the final
        # drain's reserve is left; they keep running and are waited for
        # again afterwards. Whatever is still running when the step ends is
        # cancelled and joined here, so no close outlives its backend.
        reserve = min(FINAL_DRAIN_RESERVE_S, shutdown.step_remaining() / 4)
        closes = [asyncio.ensure_future(close_filesystem(c)) for c in clients.values()]
        try:
            if closes:
                await asyncio.wait(
                    closes, timeout=max(shutdown.step_remaining() - reserve, 0.01)
                )
            await faults.run_deferred(min(reserve, shutdown.step_remaining()) / 2)
            late_closes = [t for t in closes if not t.done()]
            if late_closes:
                await asyncio.wait(
                    late_closes,
                    timeout=max(shutdown.step_remaining() - reserve / 2, 0.01),
                )
            # A close that finished during or after the drain above may have
            # kept new deletions.
            if faults.deferred_count():
                await faults.run_deferred(shutdown.step_remaining() - CANCEL_JOIN_S)
        finally:
            unfinished = [t for t in closes if not t.done()]
            for task in unfinished:
                task.cancel()
            if unfinished:
                logger.warning(
                    "%d file system close(s) did not finish in time", len(unfinished)
                )
                # A metadata close can take its cancellation as the cue for its
                # final push and go on with it: wait for that, bounded by what
                # the shutdown has left (less the reserve of the steps after
                # this one), before the backends it writes to are closed.
                await asyncio.wait(
                    unfinished,
                    timeout=max(
                        shutdown.remaining() - CLOSE_STEPS_RESERVE_S, CANCEL_JOIN_S
                    ),
                )
                still = sum(1 for t in unfinished if not t.done())
                if still:
                    logger.warning(
                        "%d file system close(s) still running while the backends "
                        "close; their final metadata push may fail",
                        still,
                    )
        results = [
            t.exception() if t.done() and not t.cancelled() else None for t in closes
        ]
        for result in results:
            if isinstance(result, Exception):
                logger.warning(
                    "Flushing a file system failed: %s", type(result).__name__
                )

    async def close_connections() -> None:
        if sftp_acceptor:
            sftp_acceptor.close()
        for close in _backend_closers:
            try:
                await close()
            except Exception as ex:  # noqa: BLE001 - keep closing the rest
                logger.warning("Closing a backend failed: %s", type(ex).__name__)
        if sftp_acceptor:
            # wait_closed() waits for every client to disconnect (Python
            # 3.12+), which an idle SFTP client never does; it comes after
            # the backends so it can never keep them open.
            try:
                await asyncio.wait_for(sftp_acceptor.wait_closed(), timeout=1.0)
            except TimeoutError:
                logger.info("SFTP clients still connected; closing anyway")

    async def clean_up() -> None:
        if sweeper is not None:
            await sweeper.stop()
        memory_monitor.stop()
        memory_watch.cancel()
        await asyncio.gather(memory_watch, return_exceptions=True)
        await watchdog.stop()

    def stop_accepting_sftp() -> None:
        if sftp_acceptor is not None:
            sftp_acceptor.close()

    shutdown.on_request(stop_accepting_sftp)
    # Uploads still waiting for the memory budget must not start once the
    # shutdown has begun (they are not yet transfers it would wait for).
    shutdown.on_request(memlimit.close)
    shutdown.on_request(token_worker.admit_no_more)
    shutdown.add_step("Waiting for active operations", wait_for_transfers)
    shutdown.add_step("Flushing pending operations", flush_pending)
    shutdown.add_step("Closing connections", close_connections)
    shutdown.add_step("Cleaning up resources", clean_up)
    # From here Ctrl+C / SIGTERM mean "shut down in order"; before this point
    # (still logging in) they keep interrupting the start as they always did.
    shutdown.install()
    # Only now: a renewal must not be cut off by a signal half-way.
    token_worker.start()
    speedtest.start()

    try:
        await _serve_until_shutdown(app, config, shutdown)
    finally:
        await shutdown.run()
        # The final log lines get what is left of the budget, but at least
        # FINAL_FLUSH_FLOOR_S so the shutdown report is never skipped.
        await asyncio.to_thread(
            flush_logging, max(shutdown.remaining(), FINAL_FLUSH_FLOOR_S)
        )
        # Outside the budget: what it waits for cannot be done again.
        await token_worker.finish()


FINAL_FLUSH_FLOOR_S = 0.5
# Part of the flush step kept for deletions the final metadata writes kept.
FINAL_DRAIN_RESERVE_S = 1.5
# Time kept at the end of the flush step to cancel and join what overran.
CANCEL_JOIN_S = 0.2
# Time kept for closing the backends and cleaning up after the flush step.
CLOSE_STEPS_RESERVE_S = 1.0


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
            uvloop.run(main())
            return
    elif loop_name != "asyncio":
        raise SystemExit("VULQUANTAFS_EVENT_LOOP must be 'asyncio' or 'uvloop'")

    logger.info("Using asyncio event loop")
    asyncio.run(main())


if __name__ == "__main__":
    run()
