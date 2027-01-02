"""Background replication: ``sync: background`` for a file system.

A write records the version in the primary store only and hands the
file's path to the :class:`ReplicationQueue`; a :class:`ReplicationWorker`
per file system drains the queue by running the backfill's unit of work
(:func:`vulquantafs.core.backfill.backfill_file`) on that file, which copies
every version that lacks a copy in some mirror store and commits the
result into the descriptor and the metadata.

Workers also serve ``inline`` and ``tee`` file systems: there the write
itself fills the mirrors, so the queue only receives the files a failed
mirror write left without a copy. They are caught up the same way, so a
store that was temporarily unreachable is brought current once it is
back, without manual action.

The queue is persisted as a small JSON file in the data directory, so a
restart does not lose pending copies. Items are paths, which makes the
queue idempotent: a file queued twice is processed once, and a file
whose copies are already complete is a no-op. Failures keep the item and
back off; nothing is ever dropped silently.

The file is the only copy the server can trust, so the queue is also
snapshotted to the file system's metadata stores every so often: when
the data directory is lost, the metadata tree still derives the
descriptor gaps, but the content gaps a failed mirror write left behind
exist only in the queue. A snapshot is a backup, never the source of
truth -- it is only read when the local file is gone, and a stale one
at worst queues files that are already complete, which the idempotent
heal treats as a no-op.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import math
import os
import time
from collections import deque
from dataclasses import dataclass, field, replace
from typing import (
    TYPE_CHECKING,
    Awaitable,
    Callable,
    Deque,
    Dict,
    Iterable,
    List,
    Optional,
    Set,
)

from vulquantafs.core.backfill import (
    BackfillReport,
    backfill_file,
    collect_file_refs,
)
from vulquantafs.core.model import TGFSDirectory, TGFSFileRef
from vulquantafs.utils import priority

if TYPE_CHECKING:
    from vulquantafs.core.client import Client

logger = logging.getLogger(__name__)

# Backoff after a failed item, growing with consecutive failures.
RETRY_BASE_SECONDS = 15.0
RETRY_MAX_SECONDS = 15 * 60.0

# How many queued files the worker heals at once: the stores batch and
# throttle their requests fine when a few replications overlap, and a
# backlog of tens of thousands of legacy files never drains one by one.
HEAL_CONCURRENCY = 16
# The same while clients are transferring: they share the uplink.
BUSY_HEAL_CONCURRENCY = 2
# Files from this size on are copied this many at a time, beside the others.
LARGE_FILE_BYTES = 256 * 1024 * 1024
LARGE_CONCURRENCY = 1
# How often the worker looks for new files and at how busy the clients are
# while its own files are still running.
POOL_CHECK_S = 2.0

# How many healed files are committed to the metadata in one push: each
# push writes the whole tree to every metadata store, so a backlog may
# not pay for one git commit per file.
PUSH_BATCH = 100

# The queue file is rewritten on every change; done and failed marks are
# debounced so draining a large backlog does not rewrite the whole file
# per item.
SAVE_MIN_INTERVAL_S = 10.0

# How often the queue's remote snapshot is committed to the metadata
# stores at most. Each snapshot is one small commit; a backlog changes
# the queue constantly, so the interval keeps that to a handful of
# commits per hour.
BACKUP_MIN_INTERVAL_S = 300.0


def file_path(fr: TGFSFileRef) -> str:
    """Absolute path of a file ref inside its file system."""
    return f"{fr.location.absolute_path}/{fr.name}"


def find_file(root: TGFSDirectory, path: str) -> Optional[TGFSFileRef]:
    """Resolve a path produced by :func:`file_path`; ``None`` when gone."""
    parts = [p for p in path.split("/") if p]
    if not parts:
        return None
    node = root
    for name in parts[:-1]:
        dirs = node.find_dirs([name])
        if not dirs:
            return None
        node = dirs[0]
    files = node.find_files([parts[-1]])
    return files[0] if files else None


@dataclass
class QueueItem:
    path: str
    queued_at: float
    attempts: int = 0
    last_error: Optional[str] = None
    not_before: float = 0.0

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "queued_at": self.queued_at,
            "attempts": self.attempts,
            "last_error": self.last_error,
        }


@dataclass
class ReplicationQueue:
    """Pending files per file system, persisted to ``path``."""

    path: Optional[str]
    _items: Dict[str, Dict[str, QueueItem]] = field(default_factory=dict)
    _wakeups: Dict[str, asyncio.Event] = field(default_factory=dict)
    # Per file system: the coroutine that stores a snapshot's bytes in
    # its metadata store, registered by the startup wiring.
    _backups: Dict[str, Callable[[bytes], Awaitable[None]]] = field(
        default_factory=dict
    )

    def __post_init__(self) -> None:
        self._last_save = 0.0
        self._unsaved = False
        self._backup_dirty: Dict[str, bool] = {}
        self._backup_tasks: Dict[str, "asyncio.Task[None]"] = {}
        self._backup_last: Dict[str, float] = {}
        self._load()

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception as ex:
            logger.error(f"Could not read the replication queue {self.path}: {ex}")
            return
        for fs_name, items in (data or {}).items():
            for item in items:
                self._items.setdefault(fs_name, {})[item["path"]] = QueueItem(
                    path=item["path"],
                    queued_at=float(item.get("queued_at", time.time())),
                    attempts=int(item.get("attempts", 0)),
                    last_error=item.get("last_error"),
                )

    def _save(self) -> None:
        if not self.path:
            return
        data = {
            fs_name: [item.to_dict() for item in items.values()]
            for fs_name, items in self._items.items()
            if items
        }
        tmp = f"{self.path}.tmp"
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                # Not ``json.dump``: that takes the pure Python encoder, ten
                # times slower, on the event loop for every queued file.
                fh.write(json.dumps(data))
            os.replace(tmp, self.path)
            self._last_save = time.monotonic()
            self._unsaved = False
        except OSError as ex:
            # A full disk must not fail the write that enqueued the file:
            # the item stays in memory and the worker still gets to it; a
            # restart before the next successful save loses the queue
            # entry, which the backfill task repairs.
            logger.warning(f"Could not save the replication queue to {self.path}: {ex}")

    # -- queue -------------------------------------------------------------

    def wakeup(self, fs_name: str) -> asyncio.Event:
        if fs_name not in self._wakeups:
            self._wakeups[fs_name] = asyncio.Event()
        return self._wakeups[fs_name]

    def enqueue(self, fs_name: str, path: str) -> None:
        items = self._items.setdefault(fs_name, {})
        known = items.get(path)
        # A new item also when the path is queued: it may be in progress, and
        # finishing that says nothing about what was written meanwhile.
        items[path] = QueueItem(
            path=path, queued_at=known.queued_at if known else time.time()
        )
        if known is None:
            self._save()
            self._request_backup(fs_name)
        self.wakeup(fs_name).set()

    def moved(self, fs_name: str, old: str, new: str) -> None:
        """What was ``old``, a file or a folder, is now called ``new``."""
        items = self._items.get(fs_name, {})
        found = [p for p in items if p == old or p.startswith(f"{old}/")]
        for path in found:
            moved = replace(items.pop(path), path=new + path[len(old) :])
            items[moved.path] = moved
        if found:
            self._save()
            self._request_backup(fs_name)
            self.wakeup(fs_name).set()

    def item(self, fs_name: str, path: str) -> Optional[QueueItem]:
        return self._items.get(fs_name, {}).get(path)

    def enqueue_many(self, fs_name: str, paths: Iterable[str]) -> int:
        """Queue several paths, persisted once; returns how many are new."""
        items = self._items.setdefault(fs_name, {})
        new = [path for path in paths if path not in items]
        for path in new:
            items[path] = QueueItem(path=path, queued_at=time.time())
        if new:
            self._save()
            self._request_backup(fs_name)
            self.wakeup(fs_name).set()
        return len(new)

    def _save_soon(self) -> None:
        """Record a change, rewriting the file at most once per interval."""
        self._unsaved = True
        if time.monotonic() - self._last_save >= SAVE_MIN_INTERVAL_S:
            self._save()

    def flush(self) -> None:
        """Persist debounced changes now."""
        if self._unsaved:
            self._save()

    def pending(self, fs_name: str) -> List[QueueItem]:
        return sorted(self._items.get(fs_name, {}).values(), key=lambda i: i.queued_at)

    def ready(self, fs_name: str, now: Optional[float] = None) -> List[QueueItem]:
        now = time.time() if now is None else now
        return [item for item in self.pending(fs_name) if item.not_before <= now]

    def done(self, fs_name: str, path: str, item: Optional[QueueItem] = None) -> None:
        """``path`` has its copies; with ``item``, unless it was queued again
        since that one was taken up."""
        items = self._items.get(fs_name, {})
        if item is not None and items.get(path) is not item:
            return
        if items.pop(path, None) is not None:
            self._save_soon()
            self._request_backup(fs_name)

    def failed(self, fs_name: str, path: str, error: str) -> None:
        item = self._items.get(fs_name, {}).get(path)
        if item is None:
            return
        item.attempts += 1
        item.last_error = error
        item.not_before = time.time() + min(
            # Bounded: a store that stays away for days gets past the 1024
            # attempts at which the float overflows.
            RETRY_BASE_SECONDS * 2 ** min(item.attempts - 1, 30),
            RETRY_MAX_SECONDS,
        )
        self._save_soon()
        self._request_backup(fs_name)

    def retry_now(self, fs_name: Optional[str] = None) -> None:
        """Clear the backoff of every item (of one file system)."""
        for name, items in self._items.items():
            if fs_name is not None and name != fs_name:
                continue
            for item in items.values():
                item.not_before = 0.0
            self.wakeup(name).set()

    def restore(self, fs_name: str, items: List[QueueItem]) -> int:
        """Re-queue the items of a remote snapshot; returns how many are new.

        Local items stay ahead: a snapshot can be a few minutes stale, so
        anything the local file (or the startup sweep) already knows is
        kept as it is.
        """
        current = self._items.setdefault(fs_name, {})
        new = [item for item in items if item.path not in current]
        for item in new:
            current[item.path] = item
        if new:
            self._save()
        return len(new)

    def to_dict(self) -> Dict[str, List[dict]]:
        return {
            fs_name: [item.to_dict() for item in self.pending(fs_name)]
            for fs_name in self._items
        }

    # -- remote backup -------------------------------------------------------

    def register_backup(
        self, fs_name: str, push: Callable[[bytes], Awaitable[None]]
    ) -> None:
        """Give the queue a way to store a snapshot of ``fs_name`` in its
        metadata store."""
        self._backups[fs_name] = push

    def _request_backup(self, fs_name: str) -> None:
        """Ask for a fresh snapshot, cheap enough for every queue change.

        The work happens in one task per file system that coalesces the
        changes made while it runs and paces itself to the interval, so a
        draining backlog costs a handful of commits instead of one per
        file. No event loop (an early synchronous caller) simply skips
        the snapshot; the next change on the loop takes it along."""
        if fs_name not in self._backups:
            return
        self._backup_dirty[fs_name] = True
        task = self._backup_tasks.get(fs_name)
        if task is not None and not task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._backup_tasks[fs_name] = loop.create_task(self._run_backup(fs_name))

    async def _run_backup(self, fs_name: str) -> None:
        push = self._backups[fs_name]
        while self._backup_dirty.get(fs_name):
            self._backup_dirty[fs_name] = False
            since = time.monotonic() - self._backup_last.get(fs_name, -math.inf)
            if since < BACKUP_MIN_INTERVAL_S:
                await asyncio.sleep(BACKUP_MIN_INTERVAL_S - since)
            snapshot = encode_queue_backup(self.pending(fs_name))
            try:
                await push(snapshot)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    f"Backing up the replication queue of '{fs_name}' failed"
                )
            self._backup_last[fs_name] = time.monotonic()


def encode_queue_backup(items: List[QueueItem]) -> bytes:
    """One gzipped snapshot of a file system's pending queue."""
    return gzip.compress(json.dumps([item.to_dict() for item in items]).encode())


def parse_queue_backup(data: bytes) -> List[QueueItem]:
    """The items of a snapshot; raises on anything it cannot read."""
    entries = json.loads(gzip.decompress(data))
    return [
        QueueItem(
            path=entry["path"],
            queued_at=float(entry.get("queued_at", time.time())),
            attempts=int(entry.get("attempts", 0)),
            last_error=entry.get("last_error"),
        )
        for entry in entries
    ]


async def push_queue_backup(client: "Client", snapshot: bytes) -> None:
    """Store one queue snapshot in ``client``'s metadata stores."""
    api = client.metadata_api
    if api is None:
        return
    await api.store_replication_backup(snapshot)


def queue_backup_pusher(client: "Client") -> Callable[[bytes], Awaitable[None]]:
    """The backup push registered for one file system: its metadata stores."""

    async def push(snapshot: bytes) -> None:
        await push_queue_backup(client, snapshot)

    return push


async def restore_replication_backups(
    clients: Dict[str, "Client"], replication: ReplicationQueue
) -> None:
    """Seed an empty local queue from the metadata stores' snapshots.

    Runs at startup, before the sweep. The local file is the truth; only
    when it is gone (a fresh data directory) do the snapshots matter, and
    only for work the metadata tree cannot derive -- the content gaps a
    failed mirror write left behind. A stale snapshot at worst queues
    files that are already complete, which the heal treats as a no-op."""
    if replication.path and os.path.exists(replication.path):
        return
    for client in clients.values():
        name = getattr(client, "name", None)
        api = getattr(client, "metadata_api", None)
        if name is None or api is None:
            continue
        try:
            data = await api.load_replication_backup()
        except Exception:
            logger.exception(f"Could not read the replication queue backup of '{name}'")
            continue
        if not data:
            continue
        try:
            items = parse_queue_backup(data)
        except Exception:
            logger.exception(f"The replication queue backup of '{name}' is unreadable")
            continue
        restored = replication.restore(name, items)
        if restored:
            logger.info(
                "Restored %d replication queue item(s) of '%s' from its "
                "metadata store",
                restored,
                name,
            )


def queue_descriptor_gaps(client: "Client", queue: ReplicationQueue) -> int:
    """Queue every file whose descriptor has no copy in a mirror store.

    A tee write mirrors the descriptor together with the content, but a
    mirror that was down at write time keeps the file without one, and
    files written before mirrors were configured never got one. Such a
    file's descriptor lives only in the primary, so while that store is
    down nothing can even tell what the file contains -- the one gap the
    read path cannot fail over from. The queue is idempotent, so the
    worker heals the gap during the next healthy period, which is the
    only time it can."""
    group = getattr(client, "mirror_group", None)
    if group is None:
        return 0
    refs = collect_file_refs(client.dir_api.root)
    # Newest first: the files being worked with are protected first, and
    # a backlog that takes hours must not start at the oldest file.
    refs.sort(
        key=lambda fr: fr.stat.modified_at if fr.stat else 0,
        reverse=True,
    )
    missing = [
        file_path(fr) for fr in refs if group.missing_fd_stores(fr.store, fr.mirrors)
    ]
    queued = queue.enqueue_many(client.name, missing)
    if missing:
        logger.info(
            "%d file(s) in '%s' lack a descriptor mirror; %d newly queued, "
            "the rest were already queued",
            len(missing),
            client.name,
            queued,
        )
    return queued


class ReplicationWorker:
    """Drains one file system's queue in the background."""

    def __init__(self, client: "Client", queue: ReplicationQueue):
        self._client = client
        self._queue = queue
        self._task: Optional[asyncio.Task[None]] = None
        self.last_report: Optional[BackfillReport] = None
        self._dirty = 0

    @property
    def name(self) -> str:
        return self._client.name

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self.run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def process_one(self, path: str) -> bool:
        """Replicate one queued file; returns whether it is done."""
        item = self._queue.item(self.name, path)
        fr = find_file(self._client.dir_api.root, path)
        if fr is None:
            # Removed in the meantime: nothing left to copy.
            self._queue.done(self.name, path)
            return True
        report = BackfillReport()
        started = time.monotonic()
        logger.info("Background replication of %s in '%s' started", path, self.name)
        try:
            await backfill_file(self._client, fr, verify=False, report=report)
            if report.failures:
                raise RuntimeError("; ".join(report.failures))
            self._dirty += 1
            if self._dirty >= PUSH_BATCH:
                await self._flush()
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is None or task.cancelling():
                logger.info(
                    "Background replication of %s in '%s' interrupted; still queued",
                    path,
                    self.name,
                )
                raise
            # Awaiting a cancelled store request also raises CancelledError,
            # even though nobody asked the worker itself to stop.
            return self._failed(
                path, "a store cancelled an in-flight request; will retry"
            )
        except Exception as ex:
            return self._failed(path, str(ex))
        self.last_report = report
        self._queue.done(self.name, path, item)
        logger.info(
            "Background replication of %s in '%s' completed in %.1fs "
            "(%d versions restored to primary)",
            path,
            self.name,
            time.monotonic() - started,
            report.versions_promoted,
        )
        return True

    def _failed(self, path: str, error: str) -> bool:
        logger.warning("Replication of %s in '%s' failed: %s", path, self.name, error)
        self._queue.failed(self.name, path, error)
        return False

    async def _flush(self) -> None:
        """Hand the healed files to the metadata pusher, persist the queue.

        One push writes the whole tree, so the files healed since the
        previous request all land together. The push itself is requested,
        not awaited: a whole-tree commit to slow metadata stores can take
        tens of seconds, and at one stall per batch that stall alone
        dwarfed the healing it interrupted. The coalescer writes in the
        background while healing continues; a failed write only delays
        the files, the next push carries the same tree state, and the
        startup sweep repairs whatever never landed."""
        self._queue.flush()
        if not self._dirty:
            return
        self._dirty = 0
        if self._client.metadata_api:
            self._client.metadata_api.request_push()

    def _is_large(self, path: str) -> Optional[bool]:
        """Whether ``path`` belongs in the lane for large files; ``None``
        when the tree does not know its size (``stat_in_metadata`` off)."""
        fr = find_file(self._client.dir_api.root, path)
        if fr is None:
            return False
        return None if fr.stat is None else fr.stat.size >= LARGE_FILE_BYTES

    async def _process_unless_large(self, path: str) -> Optional[bool]:
        """Process a file of unknown size; ``None``, with nothing done, when
        its descriptor says that it is a large one."""
        fr = find_file(self._client.dir_api.root, path)
        fd_repo = self._client.fd_repo
        if fr is not None and fd_repo is not None:
            try:
                fd = await fd_repo.get(fr, include_all_versions=True, validate=False)  # type: ignore[call-arg]
                sizes = [version.size for version in fd.get_versions()]
            except Exception:
                # The replication itself runs into the same and reports it.
                sizes = []
            if max(sizes, default=0) >= LARGE_FILE_BYTES:
                return None
        return await self.process_one(path)

    async def run_once(self) -> int:
        """Process everything that is ready, files queued meanwhile
        included; returns how many were done.

        Each finished file makes room for the next one. Large files have a
        lane of their own: copying one can take hours, in which the small
        ones must not queue up behind it.
        """
        wakeup = self._queue.wakeup(self.name)
        wakeup.clear()
        waiting: Deque[str] = deque(i.path for i in self._queue.ready(self.name))
        large: Deque[str] = deque()
        running: Dict["asyncio.Task[Optional[bool]]", str] = {}
        large_running: Set["asyncio.Task[Optional[bool]]"] = set()
        done = 0
        looked = time.monotonic()

        def start(path: str, measure: bool = False) -> "asyncio.Task[Optional[bool]]":
            work = self._process_unless_large if measure else self.process_one
            task: "asyncio.Task[Optional[bool]]" = asyncio.create_task(work(path))
            running[task] = path
            return task

        try:
            while waiting or large or running:
                while large and len(large_running) < LARGE_CONCURRENCY:
                    large_running.add(start(large.popleft()))
                limit = (
                    min(BUSY_HEAL_CONCURRENCY, HEAL_CONCURRENCY)
                    if priority.foreground_busy()
                    else HEAL_CONCURRENCY
                )
                while waiting and len(running) - len(large_running) < limit:
                    path = waiting.popleft()
                    is_large = self._is_large(path)
                    if not is_large:
                        start(path, measure=is_large is None)
                    elif len(large_running) < LARGE_CONCURRENCY:
                        large_running.add(start(path))
                    else:
                        large.append(path)
                if not waiting and len(running) == len(large_running):
                    # Only large files left: don't keep the healed small ones
                    # out of the metadata until those are through.
                    await self._flush()
                if not running:
                    continue
                finished, _ = await asyncio.wait(
                    running,
                    timeout=POOL_CHECK_S,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in finished:
                    path = running.pop(task)
                    large_running.discard(task)
                    if (result := task.result()) is None:
                        large.append(path)
                    else:
                        done += result
                # Also without a new file: one that failed may be due again
                # long before the last copy of this round is through.
                overdue = time.monotonic() - looked >= POOL_CHECK_S
                if not waiting and (wakeup.is_set() or overdue):
                    looked = time.monotonic()
                    wakeup.clear()
                    known = {*large, *running.values()}
                    waiting.extend(
                        item.path
                        for item in self._queue.ready(self.name)
                        if item.path not in known
                    )
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
        await self._flush()
        return done

    async def run(self) -> None:
        wakeup = self._queue.wakeup(self.name)
        while True:
            wakeup.clear()
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(f"Replication worker for '{self.name}' crashed")
            pending = self._queue.pending(self.name)
            if not pending:
                await wakeup.wait()
                continue
            delay = max(0.0, min(item.not_before for item in pending) - time.time())
            try:
                await asyncio.wait_for(wakeup.wait(), timeout=max(delay, 1.0))
            except asyncio.TimeoutError:
                pass
