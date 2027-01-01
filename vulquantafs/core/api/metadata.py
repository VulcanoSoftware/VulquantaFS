import asyncio
import contextlib
import logging
import time
from contextlib import asynccontextmanager
from itertools import chain
from typing import AsyncIterator, Iterable, List, Literal, Optional, Sequence

from vulquantafs.core.model import TGFSDirectory, TGFSFileRef, TGFSMetadata
from vulquantafs.core.repository.interface import IMetaDataRepository
from vulquantafs.errors import FileOrDirectoryDoesNotExist, TechnicalError

from .removal_journal import RemovalJournal
from .tree_copy import TreeCopy
from .upload_journal import UploadJournal

logger = logging.getLogger(__name__)

# ``inline``: every push hands the tree straight to the stores and the
# caller waits for it, failures included. ``coalesced``: pushes that land
# within a window of each other are merged into one store write, so a
# burst of operations (a folder deleted one file at a time over SFTP,
# FileZilla hammering with parallel connections) pays one mirror sync
# instead of one per operation. A coalesced push failure is logged and
# only raised to callers that explicitly require persistence.
MetadataPushMode = Literal["inline", "coalesced"]

DEFAULT_PUSH_WINDOW_SECONDS = 0.3
REMOVE_FLUSH_INTERVAL = 2.0
REMOVE_RETRY_INTERVAL = 30.0
REMOVE_CLOSE_TIMEOUT = 5.0
UPLOAD_BATCH_WINDOW_SECONDS = 0.3
UPLOAD_BATCH_SIZE = 256
UPLOAD_MAX_RETRY_SECONDS = 60.0
# How long a change of a folder waits for the stores before the local disk
# has to do; clients give up after 20 seconds.
FOLDER_PUSH_PATIENCE = 5.0
# A copy is made and used by this server alone. Stores that were written this
# much later were written by another.
COPY_TRUST = 3600.0


class MetaDataApi:
    def __init__(
        self,
        metadata_repo: IMetaDataRepository,
        push_mode: MetadataPushMode = "inline",
        push_window: float = DEFAULT_PUSH_WINDOW_SECONDS,
        removal_journal: RemovalJournal | None = None,
        upload_journal: UploadJournal | None = None,
        tree_copy: TreeCopy | None = None,
    ):
        self.__metadata_repo = metadata_repo
        # Without it a change of a folder has to reach the primary store.
        self.__copy = tree_copy
        self.__copy_lock = asyncio.Lock()
        self.__copy_exists = False
        self.__copy_due = False  # at the end of the batch
        self.__copied_changes = 0
        self.__stored_changes = 0
        self.__copying: set[asyncio.Task[None]] = set()
        if tree_copy is not None:
            metadata_repo.allow_local_folders()
        self.__batch_depth = 0
        self.__pending = False
        self.__push_mode: MetadataPushMode = push_mode
        self.__push_window = max(push_window, 0.0)
        # The coalescer bookkeeping: ``needed`` counts the push requests the
        # coalescer took on, ``pushed`` the number the last completed push
        # covered. A caller waits until ``pushed`` reaches its own number,
        # so it is released by the first push that carries its change.
        self.__needed = 0
        self.__pushed = 0
        self.__wake = asyncio.Event()
        self.__condition = asyncio.Condition()
        self.__required: dict[int, asyncio.Future[None]] = {}
        self.__pusher: Optional[asyncio.Task] = None
        self.__write_lock = asyncio.Lock()
        self.__write_needed = 0
        self.__write_pushed = 0
        self.__write_worker: Optional[asyncio.Task] = None
        self.__removals = removal_journal
        self.__remove_checkpoint = 0
        self.__remove_worker: asyncio.Task[None] | None = None
        self.__remove_closing = False
        self.__uploads = upload_journal
        self.__pending_uploads: dict[int, TGFSFileRef] = {}
        self.__upload_full_sync = False
        self.__upload_lock = asyncio.Lock()
        self.__upload_worker: asyncio.Task[None] | None = None

    async def init(self) -> None:
        await self.__load()
        if self.__removals is not None:
            self.__remove_checkpoint, fingerprints = self.__removals.load()
            if fingerprints:
                pending = [self.get_root_directory()]
                while pending:
                    directory = pending.pop()
                    pending.extend(directory.find_dirs())
                    for ref in tuple(directory.find_files()):
                        if self.__removals.names(ref).isdisjoint(fingerprints):
                            continue
                        directory.unlink_file_ref(ref)
                        left = [
                            other
                            for other in ref.shadows
                            if self.__removals.names(other).isdisjoint(fingerprints)
                        ]
                        if left:
                            best = max(
                                left, key=lambda o: (o.message_id, len(o.mirrors))
                            )
                            named = directory.attach_file_ref(
                                best.name, best.message_id
                            )
                            named.mirrors = dict(best.mirrors)
                self.__schedule_removal_flush()
        self.__restore_uploads()
        if self.__removals is not None:
            # Last: the new name may only be in the upload journal.
            self.__finish_moves(self.__removals)
        if self.__copy_exists:
            self.request_push()

    async def __load(self) -> None:
        copy = None if self.__copy is None else self.__copy.load()
        if self.__copy is None or copy is None:
            await self.__metadata_repo.init()
            return
        revision = None
        try:
            await self.__metadata_repo.init()
            revision = await self.__metadata_repo.loaded_revision()
        except Exception as ex:
            logger.warning("Starting from the local copy of the tree alone: %s", ex)
        if revision is not None and revision > self.__copy.last_used + COPY_TRUST:
            # Not ours: this server has not written since. Another one took
            # over, and what it did must not be undone.
            aside = self.__copy.set_aside()
            logger.warning(
                "The metadata stores changed long after the local copy of the "
                "tree was made; it is not used, and kept as %s",
                aside,
            )
            return
        logger.info("Changed folders did not reach the metadata stores yet")
        # Until a write of the stores covers it, whatever they say till then.
        self.__metadata_repo.folder_changes = self.__copied_changes = 1
        self.__copy_exists = True
        self.__metadata_repo.adopt(copy)

    async def push_folders(self, *, stored: bool = False) -> None:
        """Make a change of a folder durable: in the primary store or, when
        that is away, on the local disk. ``stored`` when the store has it
        already, unless it is behind."""
        self.__metadata_repo.folder_changes += 1
        change = self.__metadata_repo.folder_changes
        if not self.__metadata_repo.behind or self.__copy is None:
            if stored:
                self.request_push()
                return
            if self.__copy is None or self.__batch_depth:
                await self.push()  # a batch looks after its copy itself
                return
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(FOLDER_PUSH_PATIENCE):
                    await self.push()
            if self.__stored_changes >= change:
                return
        if self.__batch_depth:
            self.__copy_due = True
            return
        await self.__copy_tree()
        self.request_push()

    async def __copy_tree(self) -> None:
        # To the end, also when the client goes away: a copy that is written
        # after a newer one would take its place.
        writing = asyncio.create_task(
            self.__write_copy(self.__metadata_repo.folder_changes)
        )
        self.__copying.add(writing)
        writing.add_done_callback(self.__copying.discard)
        await asyncio.shield(writing)

    async def __write_copy(self, change: int) -> None:
        async with self.__copy_lock:
            tree = self.__metadata_repo.metadata
            if self.__copy is None or tree is None or self.__copied_changes >= change:
                return
            covers = self.__metadata_repo.folder_changes
            document = {**tree.to_dict(), "revision": time.time()}
            await asyncio.to_thread(self.__copy.write, document)
            self.__copied_changes, self.__copy_exists = covers, True

    @asynccontextmanager
    async def __storing(self, *, journaled: bool = False) -> AsyncIterator[None]:
        """Around every write of the stores. Once they are in step the local
        copy goes. ``journaled`` when entries of a journal are cleared next:
        a copy that stays has to include those, as it goes before the stores
        at the next start."""
        self.__touch_copy()
        # What changes from here on may not be in this write.
        covers = self.__metadata_repo.folder_changes
        yield
        await self.__landed(covers)
        if journaled and self.__copy_exists:
            self.__metadata_repo.folder_changes += 1
            await self.__copy_tree()

    async def __landed(self, covers: int) -> None:
        """The stores have the tree with this many changes of folders."""
        if self.__metadata_repo.behind:
            return
        self.__stored_changes = max(
            self.__stored_changes,
            # A write may have reached the redundant stores alone.
            min(covers, self.__metadata_repo.stored_folder_changes),
        )
        if self.__copy is None or not self.__copy_exists:
            return
        async with self.__copy_lock:
            if self.__copied_changes <= self.__stored_changes:
                self.__copy.clear()
                self.__copy_exists = False

    def __touch_copy(self) -> None:
        if self.__copy is not None and self.__copy_exists:
            with contextlib.suppress(OSError):
                self.__copy.touch()

    def __finish_moves(self, journal: RemovalJournal) -> None:
        """Drop the old name of a file whose move a crash interrupted after
        the new one was stored."""
        moves = journal.moves()
        if not moves:
            return
        refs: dict[bytes, TGFSFileRef] = {}
        pending = [self.get_root_directory()]
        while pending:
            directory = pending.pop()
            pending.extend(directory.find_dirs())
            for ref in directory.find_files():
                refs.update(dict.fromkeys(journal.names(ref), ref))
        for _, old, new in moves:
            for left in refs.keys() & old if refs.keys() & new else ():
                ref = refs.pop(left)
                self.__remove_checkpoint = journal.add(ref)
                ref.location.unlink_file_ref(ref)
                self.__schedule_removal_flush()
        journal.end_move(*(id_ for id_, _, _ in moves))

    def __restore_uploads(self) -> None:
        if self.__uploads is None:
            return
        removed: set[bytes] = set()
        if self.__removals is not None:
            # Except where a move back was interrupted: that is a new name.
            removed = self.__removals.load()[1]
            for _, _, new in self.__removals.moves():
                removed -= new
        for entry in self.__uploads.load():
            directory = self.get_root_directory()
            for part in filter(None, entry.parent.split("/")):
                try:
                    directory = directory.find_dir(part)
                except FileOrDirectoryDoesNotExist:
                    directory = directory.restore_dir(part)
            found = directory.find_files([entry.name])
            if found and found[0].message_id == entry.message_id:
                ref = found[0]
                if ref.store != entry.store:
                    ref.former.add((ref.message_id, ref.store))
                if any(mid < 0 for mid in entry.mirrors.values()):
                    # The stored reference may still name that copy.
                    self.__upload_full_sync = True
            else:
                if found:
                    # Prefer a locally acknowledged upload over a stale
                    # failover copy. A full reconciliation removes the
                    # old descriptor path, not just adds the new one.
                    self.__upload_full_sync = True
                    directory.unlink_file_ref(found[0])
                ref = directory.attach_file_ref(entry.name, entry.message_id)
                for old in found[:1]:
                    # The stores have that one until then: a removal of the
                    # file is one of those as well.
                    ref.former |= old.former
                    ref.former |= {(o.message_id, o.store) for o in (old, *old.shadows)}
            ref.mirrors = entry.mirrors
            ref.store = entry.store
            if self.__removals and not self.__removals.names(ref).isdisjoint(removed):
                # Removed as well, right before the server stopped.
                directory.unlink_file_ref(ref)
                self.__uploads.clear([entry.id])
                continue
            self.__pending_uploads[entry.id] = ref
        if self.__pending_uploads:
            self.__schedule_upload_flush()

    def stage_upload(
        self,
        directory: TGFSDirectory,
        name: str,
        message_id: int,
        mirrors: dict[str, int],
        store: str | None,
        replaces: TGFSFileRef | None = None,
    ) -> TGFSFileRef | None:
        """Durably acknowledge an already-stored upload, without remote I/O.

        ``replaces`` is the same file under the name it had: what still waits
        for the metadata stores under that name does not have to any more."""
        if self.__uploads is None or self.__remove_closing:
            return None
        node = directory
        while node.parent is not None:
            if not any(child is node for child in node.parent.find_dirs([node.name])):
                raise FileOrDirectoryDoesNotExist(directory.absolute_path)
            node = node.parent
        if node is not self.get_root_directory():
            raise FileOrDirectoryDoesNotExist(directory.absolute_path)
        ref = directory.attach_file_ref(name, message_id)
        ref.mirrors = dict(mirrors)
        ref.store = store
        old = [i for i, r in self.__pending_uploads.items() if r is replaces]
        try:
            id_ = self.__uploads.add(ref, replacing=old)
        except BaseException:
            directory.unlink_file_ref(ref)
            raise
        for superseded in old:
            del self.__pending_uploads[superseded]
        directory._touch_modified()
        self.__pending_uploads[id_] = ref
        self.__schedule_upload_flush()
        return ref

    def journal_update(self, ref: TGFSFileRef) -> None:
        """Make it durable that an existing ``ref`` names another descriptor,
        until the metadata stores have it."""
        if self.__uploads is None or self.__remove_closing:
            return
        old = [i for i, r in self.__pending_uploads.items() if r is ref]
        new = self.__uploads.add(ref, replacing=old)
        for id_ in old:
            del self.__pending_uploads[id_]
        self.__pending_uploads[new] = ref
        self.__schedule_upload_flush()

    def restage_uploads(self, directory: TGFSDirectory) -> None:
        """Record again where the uploads in ``directory`` are: it moved, or
        a move of it was undone."""
        if self.__uploads is None or self.__remove_closing:
            return
        for id_, ref in [*self.__pending_uploads.items()]:
            if directory.is_ancestor_of(ref.location):
                new = self.__uploads.add(ref, replacing=(id_,))
                del self.__pending_uploads[id_]
                self.__pending_uploads[new] = ref

    def __schedule_upload_flush(self) -> None:
        if self.__upload_worker is None or self.__upload_worker.done():
            self.__upload_worker = asyncio.create_task(
                self.__drain_uploads(), name="metadata-upload-journal"
            )

    async def __drain_uploads(self) -> None:
        retry = 1.0
        while self.__pending_uploads and not self.__remove_closing:
            if len(self.__pending_uploads) < UPLOAD_BATCH_SIZE:
                await asyncio.sleep(UPLOAD_BATCH_WINDOW_SECONDS)
            try:
                await self.__flush_upload_batch()
                retry = 1.0
            except Exception as ex:
                logger.warning(
                    "Acknowledged uploads remain in the local journal; "
                    "retrying in %.0fs: %s",
                    retry,
                    ex,
                )
                await asyncio.sleep(retry)
                retry = min(retry * 2, UPLOAD_MAX_RETRY_SECONDS)

    async def __flush_upload_batch(
        self,
        *,
        ref: TGFSFileRef | None = None,
        directory: TGFSDirectory | None = None,
    ) -> bool:
        async with self.__upload_lock:
            if not self.__pending_uploads or self.__uploads is None:
                return False
            entries: Iterable[tuple[int, TGFSFileRef]] = self.__pending_uploads.items()
            if ref is not None or directory is not None:
                wanted = [
                    (id_, pending)
                    for id_, pending in entries
                    if pending is ref
                    or (
                        directory is not None
                        and directory.is_ancestor_of(pending.location)
                    )
                ]
                if not wanted:
                    return False
                # The others come along: a commit takes seconds however many
                # references it holds, and after an outage each of them has a
                # caller of its own waiting for this lock.
                entries = chain(wanted, entries)
            batch: dict[int, TGFSFileRef] = {}
            for id_, pending in entries:
                if len(batch) >= UPLOAD_BATCH_SIZE:
                    break
                batch[id_] = pending
            async with self.__storing(journaled=True):
                await self.__metadata_repo.push_upload_refs(
                    list(batch.values()), full=self.__upload_full_sync
                )
            self.__upload_full_sync = False
            # Unless the file got another name meanwhile, or was removed: the
            # number of its entry may be in use again.
            done = [
                id_
                for id_, sent in batch.items()
                if self.__pending_uploads.get(id_) is sent
            ]
            self.__uploads.clear(done)
            for id_ in done:
                del self.__pending_uploads[id_]
            self.request_push()
            return True

    async def flush_uploads(
        self,
        *,
        ref: TGFSFileRef | None = None,
        directory: TGFSDirectory | None = None,
    ) -> None:
        """Order a conflicting mutation after the journaled create."""
        # No matching references means nothing to wait for, including when
        # an unrelated batch is already holding the journal lock.
        while any(
            pending is ref
            or (directory is not None and directory.is_ancestor_of(pending.location))
            for pending in self.__pending_uploads.values()
        ):
            if not await self.__flush_upload_batch(ref=ref, directory=directory):
                return

    async def settle_uploads(self, directory: TGFSDirectory) -> None:
        """Have the uploads in ``directory`` stored before it changes, unless
        the store is away: they follow with the whole tree then."""
        if self.__copy is None:
            await self.flush_uploads(directory=directory)
            return
        if self.__metadata_repo.behind:
            return
        try:
            async with asyncio.timeout(FOLDER_PUSH_PATIENCE):
                await self.flush_uploads(directory=directory)
        except Exception as ex:
            logger.warning(
                "Uploads in %s follow later: %s", directory.name, ex or "no answer"
            )

    def defer_removal(self, ref: TGFSFileRef) -> bool:
        """Record the unlink durably before replying, without remote I/O."""
        if (
            self.__removals is None
            or self.__push_mode != "coalesced"
            or self.__remove_closing
        ):
            return False
        if not any(
            candidate is ref for candidate in ref.location.find_files([ref.name])
        ):
            raise FileOrDirectoryDoesNotExist(ref.name)
        self.__remove_checkpoint = self.__removals.add(ref)
        ref.location.unlink_file_ref(ref)
        self.__forget_uploads([ref])
        self.__schedule_removal_flush()
        return True

    def __forget_uploads(self, refs: Sequence[TGFSFileRef]) -> None:
        """What is removed does not have to reach the stores any more."""
        gone = {id(ref) for ref in refs}
        waiting = [i for i, r in self.__pending_uploads.items() if id(r) in gone]
        if waiting and self.__uploads is not None:
            self.__uploads.clear(waiting)
            for id_ in waiting:
                del self.__pending_uploads[id_]

    def journal_removals(self, refs: Sequence[TGFSFileRef]) -> bool:
        """Make the removal of ``refs`` durable, for a caller that takes them
        out of the tree itself; whether that was possible."""
        if (
            not refs
            or self.__removals is None
            or self.__push_mode != "coalesced"
            or self.__remove_closing
        ):
            return False
        self.__remove_checkpoint = self.__removals.add(*refs)
        self.__forget_uploads(refs)
        self.__schedule_removal_flush()
        return True

    def came_back(self, refs: Sequence[TGFSFileRef]) -> None:
        """``refs`` got their place with their folder. One of them may have
        been moved out of a folder of that very name before."""
        if self.__removals is not None and self.__remove_checkpoint:
            self.__removals.keep(refs)

    def begin_move(
        self, ref: TGFSFileRef, where: TGFSDirectory, name: str
    ) -> int | None:
        """Record that ``ref`` is getting another place, until ``end_move``:
        after a crash the file has one name, the old or the new."""
        if (
            self.__removals is None
            or self.__push_mode != "coalesced"
            or self.__remove_closing
        ):
            return None
        return self.__removals.begin_move(ref, where.absolute_path, name)

    def finish_move(self, move: int | None, old: TGFSFileRef, new: TGFSFileRef) -> None:
        """The new name is stored; the old one leaves later, in a batch."""
        if self.__removals is None or move is None:
            return
        self.__remove_checkpoint = self.__removals.finish_move(move, old, new)
        self.__schedule_removal_flush()

    def end_move(self, move: int | None) -> None:
        if self.__removals is not None and move is not None:
            self.__removals.end_move(move)

    def __schedule_removal_flush(self) -> None:
        if self.__remove_worker is None or self.__remove_worker.done():
            self.__remove_worker = asyncio.create_task(
                self.__flush_removals_in_background(), name="metadata-removals"
            )

    async def __flush_removals_in_background(self) -> None:
        delay = REMOVE_FLUSH_INTERVAL
        while self.__remove_checkpoint and not self.__remove_closing:
            await asyncio.sleep(delay)
            try:
                await self.__flush_removal_batch()
                delay = REMOVE_FLUSH_INTERVAL
            except Exception as ex:
                logger.warning("Metadata removals remain in the local journal: %s", ex)
                delay = REMOVE_RETRY_INTERVAL

    async def __flush_removal_batch(self) -> None:
        async with self.__write_lock:
            checkpoint = self.__remove_checkpoint
            if not checkpoint or self.__removals is None:
                return
            async with self.__storing(journaled=True):
                await self.__metadata_repo.push_removals()
            self.__removals.clear_through(checkpoint)
            if self.__remove_checkpoint == checkpoint:
                self.__remove_checkpoint = 0

    async def flush_removals(self) -> None:
        while self.__remove_checkpoint:
            await self.__flush_removal_batch()

    async def __write(self) -> None:
        async with self.__write_lock, self.__storing():
            await self.__metadata_repo.push()

    def reset(self) -> None:
        self.__metadata_repo.metadata = TGFSMetadata(dir=TGFSDirectory.root_dir())

    @asynccontextmanager
    async def batch(self) -> AsyncIterator[None]:
        """Collapse the pushes of a bulk operation into a single write.

        The pinned-message backend rewrites the whole metadata blob on
        every push, so copying a folder file by file would rewrite it once
        per file. Nesting is allowed; only the outermost block writes.
        The write also happens when the block fails, because whatever part
        of the operation did succeed is real and has to be recorded.
        """
        self.__batch_depth += 1
        try:
            yield
        finally:
            self.__batch_depth -= 1
            if self.__batch_depth == 0 and self.__copy_due:
                self.__copy_due = False
                await self.__copy_tree()
            if self.__batch_depth == 0 and self.__pending:
                self.__pending = False
                # A batch spells out the operation that is about to end;
                # its write is immediate, not windowed, so the caller can
                # rely on the tree having landed when the block exits.
                try:
                    await self.__write()
                except Exception as ex:
                    if self.__copy is None:
                        raise
                    logger.error("Pushing the metadata failed: %s", ex)
                    self.__metadata_repo.folder_changes += 1
                    await self.__copy_tree()
                    self.request_push()

    async def store_replication_backup(self, data: bytes) -> bool:
        return await self.__metadata_repo.store_replication_backup(data)

    async def load_replication_backup(self) -> bytes | None:
        return await self.__metadata_repo.load_replication_backup()

    async def push(self, *, require_success: bool = False) -> None:
        if self.__batch_depth and not require_success:
            self.__pending = True
            return
        if self.__push_mode != "coalesced":
            await self.__write()
            return
        target = self.__needed + 1
        self.__needed = target
        required = None
        if require_success:
            required = asyncio.get_running_loop().create_future()
            self.__required[target] = required
        self.__ensure_pusher()
        self.__wake.set()
        if required is not None:
            try:
                await required
            finally:
                self.__required.pop(target, None)
            return
        # Wait for the first push that covers this request. Pushes after
        # the window is over carry the callers that registered too late for
        # the running one; no caller waits indefinitely, every push
        # releases the ones that precede it.
        async with self.__condition:
            while self.__pushed < target:
                await self.__condition.wait()

    def request_push(self) -> None:
        """Ask for a metadata write without waiting for it to land.

        For call sites whose reply must not pay for the push: the change
        is already real in the in-memory tree, and the write it needs is
        the same one every other caller of that window wants. Waiting
        here put an SFTP open behind mirror syncs and deferred-ref
        commits it did not depend on, stalling opens for whole seconds
        during bulk uploads.
        """
        if self.__batch_depth:
            self.__pending = True
            return
        if self.__push_mode != "coalesced":
            self.__schedule_write()
            return
        # The coalescer bookkeeping of ``push``, minus the wait: the
        # pusher writes on wake and the landing is nobody's reply.
        self.__needed += 1
        self.__ensure_pusher()
        self.__wake.set()

    def __schedule_write(self) -> None:
        # One worker at a time: a request that lands while a write is
        # running raises the counter, and the running worker loops back
        # for one more round instead of a second task racing the lock.
        self.__write_needed += 1
        if self.__write_worker is None or self.__write_worker.done():
            self.__write_worker = asyncio.get_running_loop().create_task(
                self.__write_logged()
            )

    async def __write_logged(self) -> None:
        while True:
            target = self.__write_needed
            try:
                await self.__write()
            except Exception as ex:
                logger.error(f"Pushing the metadata failed: {ex}")
            self.__write_pushed = max(self.__write_pushed, target)
            if self.__write_needed <= target:
                return
            await asyncio.sleep(0)

    def __ensure_pusher(self) -> None:
        if self.__pusher is None or self.__pusher.done():
            self.__pusher = asyncio.get_running_loop().create_task(self.__pusher_loop())

    async def __pusher_loop(self) -> None:
        try:
            while True:
                await self.__wake.wait()
                self.__wake.clear()
                if self.__push_window > 0:
                    await asyncio.sleep(self.__push_window)
                # The snapshot is the last request reachable when the
                # window closed; registers that arrive during the write
                # open the next window.
                snapshot = self.__needed
                await self.__finish_push(snapshot)
        except asyncio.CancelledError:
            raise

    async def __finish_push(self, snapshot: int) -> None:
        # Only the message: the error itself would hold this frame through
        # its traceback (a cycle until a full garbage collection).
        error: Optional[str] = None
        try:
            await self.__write()
        except Exception as ex:
            error = str(ex)
            logger.error("Pushing the metadata failed: %s", ex)
        self.__pushed = snapshot
        for target, future in self.__required.items():
            if target <= snapshot and not future.done():
                if error is None:
                    future.set_result(None)
                else:
                    future.set_exception(TechnicalError(error))
        async with self.__condition:
            self.__condition.notify_all()

    def get_root_directory(self) -> TGFSDirectory:
        return self.__metadata_repo.root()

    # -- file stats (``listing.stat_in_metadata``) -------------------------

    @property
    def push_writes_stats(self) -> bool:
        return self.__metadata_repo.push_writes_stats

    async def load_stats(self, directory: TGFSDirectory) -> bool:
        return await self.__metadata_repo.load_stats(directory)

    def stats_stored(self, directory: TGFSDirectory) -> bool:
        return self.__metadata_repo.stats_stored(directory)

    async def save_stats(
        self, directories: Iterable[TGFSDirectory], keep: bool
    ) -> None:
        async with self.__write_lock:
            await self.__metadata_repo.save_stats(directories, keep)

    # -- metadata redundancy -------------------------------------------------

    async def heal(self) -> None:
        """Re-write the metadata stores that missed a write, then run the
        stores' configured maintenance (e.g. commit-history compaction)
        next to it.

        The heal worker calls this on a fixed interval, with one store or
        with several; a store that is up to date and has no maintenance
        configured costs a pass that does nothing. No global write lock
        here: the stores order themselves, and a slow re-sync of one
        store must not make every concurrent push wait behind it (a File
        Zilla gives up after 20 s of nothing).
        """
        self.__touch_copy()
        behind, covers = (
            self.__metadata_repo.behind,
            self.__metadata_repo.folder_changes,
        )
        try:
            await self.__metadata_repo.heal()
        except Exception as ex:
            logger.warning(f"The metadata store is still behind: {ex}")
        if behind:
            await self.__landed(covers)
        if self.__copy_exists:
            self.request_push()
        try:
            await self.__metadata_repo.maintain()
        except Exception as ex:
            logger.warning(f"Metadata maintenance failed: {ex}")

    def stale_stores(self) -> List[str]:
        return self.__metadata_repo.stale_stores()

    async def close(self) -> None:
        self.__remove_closing = True
        upload_worker = self.__upload_worker
        self.__upload_worker = None
        if upload_worker is not None:
            upload_worker.cancel()
            await asyncio.gather(upload_worker, return_exceptions=True)
        if self.__uploads is not None:
            # Unconfirmed entries must survive shutdown and be replayed
            # even when the remote store is still unreachable.
            self.__uploads.close()
        pusher = self.__pusher
        self.__pusher = None
        if pusher is not None and not pusher.done():
            pusher.cancel()
            try:
                await pusher
            except asyncio.CancelledError:
                pass
        worker = self.__write_worker
        self.__write_worker = None
        if worker is not None and not worker.done():
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
        # A background write that a close caught up with is still real.
        if self.__write_needed > self.__write_pushed:
            self.__write_pushed = self.__write_needed
            try:
                await self.__write()
            except Exception as ex:
                logger.error(f"Pushing the metadata while closing failed: {ex}")
        # Flush a coalesced push whose window has not closed yet: the
        # operations that registered ahead of the close are real and have
        # to be recorded, whatever they are still worth.
        if self.__needed > self.__pushed:
            await self.__finish_push(self.__needed)
        async with self.__condition:
            self.__condition.notify_all()
        worker = self.__remove_worker
        if worker is not None and not worker.done():
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass
        try:
            if self.__remove_checkpoint:
                try:
                    await asyncio.wait_for(
                        self.flush_removals(), timeout=REMOVE_CLOSE_TIMEOUT
                    )
                except Exception as ex:
                    logger.warning(
                        "Metadata removals will be replayed at next startup: %s", ex
                    )
        finally:
            if self.__removals is not None:
                self.__removals.close()
            await self.__metadata_repo.close()
