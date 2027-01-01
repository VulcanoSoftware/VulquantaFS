"""Redundancy: RAID-1-style mirroring of a file system's primary store.

A :class:`MirrorGroup` binds the primary :class:`IStore` to one store
per mirror and provides the write-side primitives used by the
repositories:

* ``mirror_parts`` copies a version's content into every mirror store.
  A store whose messages can hold the primary's parts receives an
  *aligned* copy (one message per part, recorded in ``mirrors``):
  server-side when the pair of stores supports it (Telegram forwarding,
  no re-upload bandwidth), otherwise by streaming each part down and up
  again. A store whose messages are smaller than the primary's parts (a
  Discord mirror of a Telegram primary) receives a *replica*: the whole
  version streamed through the store's own partitioning, recorded in
  ``replicas`` with its own part layout.
* ``copy_into_primary`` gives a version that still lives in a former
  primary (the mirror was promoted) a copy in the current primary.
* ``mirror_fd`` keeps a copy of a file descriptor (JSON text message)
  in each mirror store. Descriptors are *sent* rather than copied
  because a forwarded message cannot be edited later, and descriptors
  are edited on every new file version.
* ``mirror_pinned`` maintains a copy of the pinned metadata document.
* ``delete`` fans message deletion out to the mirror stores.

Copy strategy (``mode``): ``auto`` (default) tries the server-side copy
and falls back to re-uploading; ``forward`` insists on the server-side
copy and fails otherwise; ``reupload`` never asks for one (for channels
with "restrict saving content", where forwarding is refused).

Failure policy: with ``strict=False`` (default) a failing mirror write
is logged and the affected store is simply omitted from the result --
the primary write has already succeeded and the backfill task or the
replication queue can close the gap later. With ``strict=True`` the
error propagates.

Write failover (the acting store): when the read-path breaker marks
the primary dead, writes skip it and land in ``acting_candidates()``--
the first mirror that accepts them. That store then owns the version
and the descriptor (both record the acting store's key), and the
copies it left behind everywhere else are handed to the replication
queue like any other gap: ``copy_into_primary`` and ``relocate`` bring
both back to the primary once a write into it succeeds again. With
``sync: tee``, a re-uploading mirror sees the stream from byte zero and
can complete the original request even when the primary fails midway.
Other modes cannot replay a consumed stream and need a fresh request.

Names: every message a store keeps is named by the store's own part
numbering with the file's own name, copies included. A mirror copy is
therefore indistinguishable from the original messages, encryption
included: only their message ids, which the metadata records, say
which is which.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    AsyncGenerator,
    Dict,
    Iterable,
    List,
    Literal,
    Optional,
    Tuple,
)

from vulquantafs.backends.base import IStore
from vulquantafs.core.tee import TeeBranch, TeeFileMessage, TeeUpload
from vulquantafs.errors import MessageNotFound, TechnicalError
from vulquantafs.reqres import (
    FileMessageFromStream,
    Replica,
    SentFileMessage,
    UploadableFileMessage,
)

if TYPE_CHECKING:
    from vulquantafs.core.local_cache import VersionBytes, VersionCache
    from vulquantafs.core.model import TGFSFileVersion

logger = logging.getLogger(__name__)

MirrorMode = Literal["auto", "forward", "reupload"]
MIRROR_MODES: tuple[MirrorMode, ...] = ("auto", "forward", "reupload")

# How long reads prefer the mirrors after a primary-store failure.
PRIMARY_DEAD_SECONDS = 60.0
# How long uploads do not wait for a store that was late with a small one.
OVERDUE_SECONDS = 30.0
SMALL_UPLOAD_BYTES = 8 * 1024 * 1024
# The same for a primary that works but fell behind its mirrors.
PRIMARY_SLOW_SECONDS = 20.0
# One read without an answer in time says little: a single bot connection
# can hang while the store is fine. This many within the window, with no
# success in between, count as an outage.
PRIMARY_SILENCES = 3
PRIMARY_SILENCE_WINDOW_S = 30.0
TEE_DESCRIPTOR_TIMEOUT_S = 8.0
# A copy that re-partitions a version uploads about this much at a time, so
# an interrupted one continues at the last finished segment.
REPLICA_SEGMENT_BYTES = 200_000_000
# How many interrupted copies are remembered; only large files have one.
MAX_PARTIAL_REPLICAS = 64


def _segment_bytes(max_part_bytes: int) -> int:
    """The segment size for a store: a whole number of its full parts, so
    the copy is cut exactly as one upload would have cut it."""
    return max(1, REPLICA_SEGMENT_BYTES // max_part_bytes) * max_part_bytes


@dataclass
class MirrorStore:
    # Serialization key of the store (``tg:<channel>``) -- the key used in
    # the metadata, NOT the lib-specific resolved id and not the config
    # name, which may be renamed.
    key: str
    store: IStore


@dataclass
class MirrorResult:
    """Copies made by one ``mirror_parts`` call, per store key."""

    # Aligned copies: ids in the same order as the source parts.
    mirrors: Dict[str, List[int]] = field(default_factory=dict)
    # Re-partitioned copies with their own layout.
    replicas: Dict[str, Replica] = field(default_factory=dict)

    @property
    def store_keys(self) -> List[str]:
        return list(self.mirrors) + list(self.replicas)

    def apply_to(self, version: "TGFSFileVersion") -> None:
        version.mirrors.update(self.mirrors)
        version.replicas.update(self.replicas)


class MirrorGroup:
    def __init__(
        self,
        primary: IStore,
        stores: List[MirrorStore],
        mode: MirrorMode = "auto",
        strict: bool = False,
        tee: bool = False,
    ):
        if mode not in MIRROR_MODES:
            raise ValueError(f"Unknown mirror mode: {mode}")
        self._primary = primary
        self._stores = stores
        self._mode = mode
        self._strict = strict
        self._by_key = {ch.key: ch for ch in stores}
        self._primary_dead_until = 0.0
        self._primary_silences: List[float] = []
        self._bound_mirror_descriptors = tee and not strict
        self._fd_mirror_dead_until: Dict[str, float] = {}
        # Mirrors whose last content upload failed, until when: a write
        # skips a dead primary only while some acting store may take it.
        self._content_dead_until: Dict[str, float] = {}
        self._overdue_until: Dict[str, float] = {}
        # Interrupted copies: the messages already uploaded, by target store,
        # source store and source messages.
        self._partial_replicas: Dict[
            Tuple[str, str, Tuple[int, ...]], List[SentFileMessage]
        ] = {}

    @property
    def primary(self) -> IStore:
        return self._primary

    @property
    def mode(self) -> MirrorMode:
        return self._mode

    @property
    def strict(self) -> bool:
        return self._strict

    @property
    def store_keys(self) -> List[str]:
        return [ch.key for ch in self._stores]

    def store_for(self, key: str) -> Optional[IStore]:
        """The store behind ``key``: a mirror, or the primary itself."""
        if key == self._primary.key:
            return self._primary
        ch = self._by_key.get(key)
        return ch.store if ch else None

    # -- primary health (read-path circuit breaker) ------------------------

    def mark_primary_dead(self, seconds: Optional[float] = None) -> None:
        self._primary_dead_until = time.monotonic() + (
            PRIMARY_DEAD_SECONDS if seconds is None else seconds
        )

    def note_primary_silent(self) -> None:
        """A read of the primary got no answer in time.

        Opening the breaker on the first one sent every upload of the next
        minute to the mirror because one connection had hung."""
        now = time.monotonic()
        self._primary_silences = [
            t for t in self._primary_silences if now - t < PRIMARY_SILENCE_WINDOW_S
        ]
        self._primary_silences.append(now)
        if len(self._primary_silences) >= PRIMARY_SILENCES:
            self._primary_silences.clear()
            self.mark_primary_dead()

    def primary_suspect(self) -> bool:
        """Dead, or silent a moment ago: worth only a short question."""
        return self.primary_dead() or any(
            time.monotonic() - t < PRIMARY_SILENCE_WINDOW_S
            for t in self._primary_silences
        )

    def mark_primary_alive(self) -> None:
        """A write into the primary just succeeded: drop the breaker.

        The backfill proves the primary is back before the 60 seconds
        are up, and saves the second-guessing of every later write."""
        self._primary_dead_until = 0.0
        self._primary_silences.clear()

    def note_primary_read(self) -> None:
        """A read of the primary was answered: drop the breaker as well, but
        keep the silences. The answer may have come from the message cache,
        which says nothing about whether the store can be reached."""
        self._primary_dead_until = 0.0

    def primary_dead(self) -> bool:
        return time.monotonic() < self._primary_dead_until

    # -- write failover (acting store) -----------------------------------

    def mark_store_dead(self, key: str) -> None:
        """A content upload into mirror ``key`` just failed."""
        self._content_dead_until[key] = time.monotonic() + PRIMARY_DEAD_SECONDS

    def mark_store_alive(self, key: str) -> None:
        """A content upload into mirror ``key`` just succeeded."""
        self._content_dead_until.pop(key, None)

    def note_upload_end(
        self, keys: Iterable[str], late: Iterable[str], size: int
    ) -> None:
        """Which stores of an upload were ``late`` with the last of it. Only
        a small file says that a store does not answer: the end of a big one
        takes long over a slow uplink too."""
        missed, overdue = set(late), self.overdue
        for key in keys:
            if key not in missed:
                self._overdue_until.pop(key, None)
            # Not longer for one that already was: it gets the whole grace
            # again after that time, to see whether it is back.
            elif size <= SMALL_UPLOAD_BYTES and key not in overdue:
                self._overdue_until[key] = time.monotonic() + OVERDUE_SECONDS

    @property
    def overdue(self) -> set[str]:
        """The stores that the next uploads do not wait for: every one of
        them would take the whole grace while such a store is away."""
        now = time.monotonic()
        return {key for key, until in self._overdue_until.items() if now < until}

    def store_dead(self, key: str) -> bool:
        return time.monotonic() < self._content_dead_until.get(key, 0.0)

    def acting_candidates(self) -> List[MirrorStore]:
        """The stores a write falls back to while the primary is dead.

        Mirrors in configuration order, without those whose last content
        upload failed within the breaker window; a write goes to the first
        (``acting_store``). When every mirror is down too (none left),
        ``acting_store`` picks the store that failed longest ago, the
        primary included -- skipping every store would fail the write for
        certain, while one may well take it. A file system without mirrors
        has no acting store: its writes fail as they always did.
        """
        return [ch for ch in self._stores if not self.store_dead(ch.key)]

    def acting_store(self) -> Optional[MirrorStore]:
        """The one store a write goes to while the primary is dead, decided
        before the first byte is read (a failed upload cannot be handed on).

        The first live mirror; when every mirror failed recently too, the
        one whose failure came before the primary's, longest ago -- it has
        had longer to recover than the primary (the windows are equally
        long). ``None`` when the primary failed longest ago: the write then
        tries the primary after all rather than failing for certain.
        """
        live = self.acting_candidates()
        if live:
            return live[0]
        older = [
            ch
            for ch in self._stores
            if self._content_dead_until.get(ch.key, 0.0) < self._primary_dead_until
        ]
        if not older:
            return None
        return min(older, key=lambda ch: self._content_dead_until.get(ch.key, 0.0))

    def descriptor_candidates(self) -> List[MirrorStore]:
        """The stores a descriptor write falls back to: every mirror. A
        failed *content* upload says nothing about whether a store takes a
        small text message, so the content cooldown does not apply here."""
        return list(self._stores)

    # -- content parts -----------------------------------------------------

    def missing_stores(self, version: "TGFSFileVersion") -> List[str]:
        """Mirror stores that hold no complete copy of ``version``."""
        return [key for key in self.store_keys if not version.has_copy_in(key)]

    def missing_fd_stores(
        self, owned_store: Optional[str], recorded: Dict[str, int]
    ) -> List[str]:
        """Stores that hold no copy of a file's descriptor.

        ``recorded`` is the file ref's ``mirrors`` map, in which a negative
        id is a copy that missed a change; the store the
        descriptor itself lives in counts as having it. When that is a
        mirror, because the primary refused the write, the primary is one of
        the stores without: the file cannot be read while that mirror is
        down, however many copies of its content there are."""
        have = {key for key, mid in recorded.items() if mid > 0}
        have.add(owned_store or self.primary.key)
        return [key for key in (self.primary.key, *self.store_keys) if key not in have]

    async def mirror_parts(
        self,
        message_ids: List[int],
        part_sizes: Optional[List[int]] = None,
        only_stores: Optional[List[str]] = None,
        source: Optional[IStore] = None,
        cache: Optional["VersionCache"] = None,
        name: Optional[str] = None,
    ) -> MirrorResult:
        """Copy the given parts into the mirror stores.

        ``message_ids`` name messages of ``source`` (the primary unless
        given). ``part_sizes`` decide whether a store gets an aligned copy
        or a replica; when omitted they are looked up from the source.
        With ``cache`` the bytes come from the local copy of the version
        when there is one, and a download that has to happen anyway fills
        the cache for the stores that follow. ``name`` is the file's own
        name, so a copy that has to be re-uploaded is named like the
        primary's message instead of after a message id. Returns the
        copies per store that succeeded.
        """
        res = MirrorResult()
        if not message_ids:
            return res
        source = source or self._primary
        sizes = part_sizes
        for ch in self._stores:
            if only_stores is not None and ch.key not in only_stores:
                continue
            if ch.store is source:
                continue
            try:
                if sizes is None or len(sizes) != len(message_ids):
                    # Reads the source: a failure here says nothing about
                    # the mirror, so it does not start the mirror's cooldown.
                    sizes = await self._part_sizes(source, message_ids)
            except Exception as ex:
                self._handle_write_error(ch.key, "content parts", ex)
                continue
            try:
                if self._fits_aligned(ch.store, source, sizes):
                    res.mirrors[ch.key] = await self._copy_to(
                        ch, source, message_ids, sizes, cache, name
                    )
                else:
                    res.replicas[ch.key] = await self._replicate(
                        ch, source, message_ids, sizes, cache, name
                    )
                self._fd_mirror_dead_until.pop(ch.key, None)
                self.mark_store_alive(ch.key)
            except Exception as ex:
                # A failed copy into the mirror: no acting store for the
                # next writes either, like a failed acting upload.
                self.mark_store_dead(ch.key)
                self._handle_write_error(ch.key, "content parts", ex)
        return res

    @property
    def stores(self) -> List[MirrorStore]:
        return list(self._stores)

    # -- tee: mirrors fed from the upload stream ----------------------------

    def must_reupload(self, target: MirrorStore) -> bool:
        """Whether ``target`` can only be filled by re-uploading the bytes:
        ``mode: reupload``, another backend, or no server-side copy on
        either side (Discord)."""
        if self._mode == "reupload":
            return True
        if target.store.backend != self._primary.backend:
            return True
        return not (
            self._primary.caps.supports_server_copy
            and target.store.caps.supports_server_copy
        )

    def tee_targets(self) -> List[MirrorStore]:
        """The mirrors a tee'd upload feeds from the stream: the ones that
        would otherwise download the version from the primary again."""
        return [ch for ch in self._stores if self.must_reupload(ch)]

    def tee(
        self, file_msg: UploadableFileMessage, buffer_bytes: int
    ) -> Optional[TeeUpload]:
        """Split ``file_msg`` for the primary and every re-uploading mirror.

        Returns ``None`` when no mirror needs the stream or the size is
        zero; the caller then uploads ``file_msg`` as it is. An unknown
        size (an SFTP upload, ``-1``) is fine: the branches end at the
        stream's own EOF instead of at a byte count.
        """
        size = file_msg.get_size()
        targets = self.tee_targets()
        if not targets or size == 0:
            return None
        # The same name the primary uploader receives, so a copy in a
        # mirror store is indistinguishable from the original message:
        # the document name, its encryption included, is the stores'
        # business only.
        name = file_msg.file_name()
        branches = [TeeBranch(ch.key, buffer_bytes) for ch in targets]
        message = TeeFileMessage.wrap(file_msg, branches)

        def upload_into(ch: MirrorStore):
            async def run(branch: TeeBranch) -> Replica:
                stream = branch.stream()
                try:
                    msg = FileMessageFromStream.new(stream=stream, size=size, name=name)
                    sent = await ch.store.upload(msg)
                except Exception as ex:
                    if not branch.too_slow:
                        # Said here, not only when the whole upload is over:
                        # that can be an hour later for a large file.
                        logger.warning(
                            "Mirror store %s failed during upload of %s after "
                            "%d bytes: %s",
                            ch.key,
                            name,
                            message.fed,
                            ex,
                        )
                        self.mark_store_dead(ch.key)
                    raise
                finally:
                    await stream.aclose()
                self.mark_store_alive(ch.key)
                return Replica(
                    message_ids=[m.message_id for m in sent],
                    part_sizes=[m.size for m in sent],
                )

            return run

        return TeeUpload(message, {ch.key: upload_into(ch) for ch in targets})

    def collect_tee(
        self, results: Dict[str, "Replica | Exception"]
    ) -> Dict[str, Replica]:
        """Sort the outcome of a tee: replicas are returned, a failure is
        handled like any other mirror write error (logged, or raised
        with ``strict``)."""
        replicas: Dict[str, Replica] = {}
        for key, outcome in results.items():
            if isinstance(outcome, Exception):
                if self._bound_mirror_descriptors:
                    self._mark_fd_mirror_dead(key)
                self._handle_write_error(key, "tee'd content", outcome)
            else:
                self._fd_mirror_dead_until.pop(key, None)
                replicas[key] = outcome
        return replicas

    def needs_replica(self, target: MirrorStore, part_sizes: List[int]) -> bool:
        """Whether ``target`` gets a replica (own layout) rather than an
        aligned copy of parts of these sizes from the primary."""
        return not self._fits_aligned(target.store, self._primary, part_sizes)

    async def replicate_local(
        self, target: MirrorStore, local: "VersionBytes", name: str
    ) -> Replica:
        """Upload a version that sits in the local cache into ``target`` as
        a replica, independent of the primary (write-back distribution)."""
        from vulquantafs.core.local_cache import FileMessageFromCache

        try:
            sent = await target.store.upload(FileMessageFromCache.new(local, name))
        except Exception:
            self.mark_store_dead(target.key)
            raise
        self.mark_store_alive(target.key)
        return Replica(
            message_ids=[m.message_id for m in sent],
            part_sizes=[m.size for m in sent],
        )

    async def copy_into_primary(
        self, version: "TGFSFileVersion", name: Optional[str] = None
    ) -> bool:
        """Copy a version that lives in a former primary into the current one.

        Returns whether the version now has its primary layout in the
        current primary. Nothing happens for versions the primary already
        owns or whose old store is not configured anymore.
        """
        if version.owned_by(self._primary.key) or version.store is None:
            return version.owned_by(self._primary.key)
        source = self.store_for(version.store)
        if source is None:
            logger.warning(
                f"Cannot copy version {version.id} into the primary: its store "
                f"{version.store} is not configured"
            )
            return False
        sizes = version.part_sizes
        if len(sizes) != len(version.message_ids):
            sizes = await self._part_sizes(source, version.message_ids)
        target = MirrorStore(key=self._primary.key, store=self._primary)
        if self._fits_aligned(self._primary, source, sizes) and (
            source.backend == self._primary.backend or self._mode == "forward"
        ):
            ids = await self._copy_to(
                target, source, version.message_ids, part_sizes=sizes, name=name
            )
            version.mirrors[self._primary.key] = ids
        else:
            version.replicas[self._primary.key] = await self._replicate(
                target,
                source,
                version.message_ids,
                sizes,
                name=name,
                restoring_version=version.id,
            )
        version.part_sizes = list(sizes)
        self.mark_primary_alive()
        version.relocate(self._primary.key)
        return version.owned_by(self._primary.key)

    @staticmethod
    def _fits_aligned(target: IStore, source: IStore, part_sizes: List[int]) -> bool:
        """Whether every source part fits one message of ``target``.

        Same-backend copies are always aligned (a server-side copy keeps
        the message as it is); otherwise the target's part limit decides.
        """
        if target.backend == source.backend:
            return True
        return max(part_sizes, default=0) <= target.caps.max_part_bytes

    async def _part_sizes(self, source: IStore, message_ids: List[int]) -> List[int]:
        messages = await source.get_messages(message_ids)
        sizes: List[int] = []
        for mid, message in zip(message_ids, messages):
            if not message or not message.document:
                raise MessageNotFound(message_id=mid)
            sizes.append(message.document.size)
        return sizes

    async def _copy_to(
        self,
        target: MirrorStore,
        source: IStore,
        message_ids: List[int],
        part_sizes: Optional[List[int]] = None,
        cache: Optional["VersionCache"] = None,
        name: Optional[str] = None,
    ) -> List[int]:
        """Aligned copy of ``source`` messages into ``target`` per ``mode``."""
        if not message_ids:
            return []
        if self._mode != "reupload":
            try:
                ids = await target.store.copy_from(source, message_ids)
            except Exception as ex:
                if self._mode == "forward":
                    raise
                logger.warning(
                    f"Server-side copy into store {target.key} failed ({ex}); "
                    f"falling back to re-upload"
                )
                ids = None
            if ids is not None:
                return ids
            if self._mode == "forward":
                raise TechnicalError(
                    f"Store {target.key} cannot receive server-side copies from "
                    f"{source.key}; use mode 'auto' or 'reupload'"
                )
        # A complete local copy spares the download of every part; the
        # part offsets into it follow from the part sizes.
        local = cache.local() if cache is not None else None
        offsets: List[Optional[tuple["VersionBytes", int, int]]] = [None] * len(
            message_ids
        )
        if local is not None and part_sizes and len(part_sizes) == len(message_ids):
            begin = 0
            for i, size in enumerate(part_sizes):
                offsets[i] = (local, begin, begin + size - 1)
                begin += size
        return [
            await self._reupload_one(target, source, mid, local_range, name)
            for mid, local_range in zip(message_ids, offsets)
        ]

    async def _reupload_one(
        self,
        target: MirrorStore,
        source: IStore,
        message_id: int,
        local_range: Optional[tuple["VersionBytes", int, int]] = None,
        name: Optional[str] = None,
    ) -> int:
        """Bandwidth-bound aligned copy: stream one part down and up again.

        Bytes are copied verbatim -- this sits below the encryption
        decorator, so ciphertext stays ciphertext. The caller has checked
        that the part fits one message of the target. With ``local_range``
        the part is read from the local cache instead of the source. The
        target's own uploader parts and names the message, so the copy
        ends up named like a primary part; without a known file name the
        message id does.
        """
        if local_range is not None:
            local, begin, end = local_range
            size = end - begin + 1
            chunks = local.read(begin, end)
        else:
            message = (await source.get_messages([message_id]))[0]
            if not message or not message.document:
                raise MessageNotFound(message_id=message_id)
            size = message.document.size
            chunks = (await source.download_file(message_id, 0, size - 1)).chunks
        sent = await target.store.upload(
            FileMessageFromStream.new(
                stream=chunks, size=size, name=name or f"part-{message_id}"
            )
        )
        if len(sent) != 1:
            raise TechnicalError(
                f"Store {target.key} split the {size}-byte part {message_id} into "
                f"{len(sent)} messages although it reported room for it"
            )
        return sent[0].message_id

    async def _replicate(
        self,
        target: MirrorStore,
        source: IStore,
        message_ids: List[int],
        part_sizes: List[int],
        cache: Optional["VersionCache"] = None,
        name: Optional[str] = None,
        restoring_version: Optional[str] = None,
    ) -> Replica:
        """Re-partitioned copy: stream the whole version through the target.

        The target cuts the byte stream at its own part size; the result
        is a replica with the target's layout. The bytes come from the
        local cache when it holds the version; a download that has to
        happen fills the cache on the way when the cache keeps entries.
        """
        total = sum(part_sizes)
        # The messages of an earlier attempt that was cut short. Their ids
        # are recorded nowhere else yet, so nothing can have deleted them.
        checkpoint = (target.key, source.key, tuple(message_ids))
        sent = self._partial_replicas.pop(checkpoint, [])
        done = sum(part.size for part in sent)
        if sent:
            logger.info(
                "Continuing the copy into store %s at %d of %d bytes",
                target.key,
                done,
                total,
            )
        local = cache.local() if cache is not None else None
        filler = (
            cache.filler() if cache is not None and local is None and not sent else None
        )
        segment = _segment_bytes(target.store.caps.max_part_bytes)
        last_progress = time.monotonic()

        async def content(begin: int, end: int) -> AsyncGenerator[bytes, None]:
            """The bytes ``begin`` up to, not including, ``end``."""
            nonlocal last_progress
            if local is not None:
                async for chunk in local.read(begin, end - 1):
                    yield chunk
                return
            offset = 0
            for mid, size in zip(message_ids, part_sizes):
                first, last = max(begin - offset, 0), min(end - offset, size)
                offset += size
                if first >= last:
                    continue
                wanted = last - first
                resp = await source.download_file(mid, first, last - 1)
                part_read = 0
                try:
                    async for chunk in resp.chunks:
                        part_read += len(chunk)
                        if part_read > wanted:
                            raise TechnicalError(
                                f"Store {source.key} returned more than {wanted} "
                                f"bytes for message {mid}"
                            )
                        if filler is not None:
                            await filler.write(chunk)
                        now = time.monotonic()
                        if restoring_version is not None and now - last_progress >= 30:
                            logger.info(
                                "Restoring version %s to %s: read %d/%d bytes from %s",
                                restoring_version,
                                target.key,
                                offset - size + first + part_read,
                                total,
                                source.key,
                            )
                            last_progress = now
                        yield chunk
                    if part_read != wanted:
                        raise TechnicalError(
                            f"Store {source.key} returned {part_read} of {wanted} "
                            f"bytes for message {mid}"
                        )
                finally:
                    if (aclose := getattr(resp.chunks, "aclose", None)) is not None:
                        await aclose()

        try:
            # A large version goes in segments: a failure then costs the
            # segment it happened in, not the hours before it.
            while True:
                end = min(done + segment, total)
                stream = content(done, end)
                file_msg = FileMessageFromStream.new(
                    stream=stream,
                    size=end - done,
                    # The store numbers its parts exactly like the original
                    # write.
                    name=name or f"replica-{message_ids[0]}",
                )
                file_msg.first_part = len(sent) + 1
                file_msg.background = restoring_version is not None
                try:
                    parts = await target.store.upload(file_msg)
                finally:
                    # The target reads exactly the segment's bytes and leaves
                    # the generator suspended; close it so its downloads are
                    # released.
                    await stream.aclose()
                if sum(part.size for part in parts) != end - done:
                    raise TechnicalError(
                        f"Store {target.key} did not copy the complete "
                        f"{total}-byte version"
                    )
                sent = [*sent, *parts]
                done = end
                if done >= total:
                    break
        except BaseException:
            if sent:
                self._partial_replicas[checkpoint] = sent
                while len(self._partial_replicas) > MAX_PARTIAL_REPLICAS:
                    self._partial_replicas.pop(next(iter(self._partial_replicas)))
            raise
        finally:
            if filler is not None:
                await filler.close()
        return Replica(
            message_ids=[m.message_id for m in sent],
            part_sizes=[m.size for m in sent],
        )

    # -- file descriptors --------------------------------------------------

    async def mirror_fd(
        self,
        text: str,
        existing: Optional[Dict[str, int]] = None,
        skip: Optional[str] = None,
    ) -> Dict[str, int]:
        """Send or update the FD text message in every mirror store.

        Returns the map of current FD message ids per store: existing
        entries merged with this round's successful writes. A store that
        did not take the text keeps its message under the negative of its id:
        a copy that is out of date, which counts as missing (see
        :meth:`missing_fd_stores`) until a later write reaches it.
        With ``skip`` the write failover leaves out the store that holds
        the descriptor itself: it would receive the same text twice.
        """
        res: Dict[str, int] = dict(existing or {})
        for ch in self._stores:
            if ch.key == skip:
                continue
            mid = abs(res.get(ch.key, 0))
            if mid:
                res[ch.key] = -mid
            if time.monotonic() < self._fd_mirror_dead_until.get(ch.key, 0):
                continue
            try:
                # A failed optional mirror may not block the authoritative
                # descriptor commit. A successful data repair clears the
                # cooldown so backfill can refresh the descriptor at once.
                async with asyncio.timeout(
                    TEE_DESCRIPTOR_TIMEOUT_S if self._bound_mirror_descriptors else None
                ):
                    if mid:
                        try:
                            res[ch.key] = await ch.store.edit_message_text(
                                message_id=mid, message=text
                            )
                            continue
                        except MessageNotFound:
                            logger.warning(
                                f"FD mirror message {mid} in store {ch.key} is "
                                "gone, sending a fresh copy"
                            )
                    res[ch.key] = await ch.store.send_text(text)
            except TimeoutError as ex:
                error: Exception = ex
                if self._bound_mirror_descriptors:
                    self._mark_fd_mirror_dead(ch.key)
                    error = TechnicalError(
                        f"no confirmation within {TEE_DESCRIPTOR_TIMEOUT_S:g}s"
                    )
                self._handle_write_error(
                    ch.key,
                    "file descriptor",
                    error,
                )
            except Exception as ex:
                self._handle_write_error(ch.key, "file descriptor", ex)
        return res

    def _mark_fd_mirror_dead(self, key: str) -> None:
        self._fd_mirror_dead_until[key] = time.monotonic() + PRIMARY_DEAD_SECONDS

    # -- pinned metadata ---------------------------------------------------

    async def mirror_pinned(
        self, primary_message_id: int, state: Dict[str, int]
    ) -> None:
        """Maintain a pinned copy of the metadata document in each mirror.

        The metadata blob is copied (preserving encryption), pinned, and
        the previous copy is deleted. ``state`` maps store key to the
        current metadata message id in that store and is updated in
        place. The blob fits one message of every store, the metadata
        repository checks that before writing it.
        """
        size: Optional[int] = None
        for ch in self._stores:
            try:
                if ch.store.backend != self._primary.backend:
                    if size is None:
                        size = (
                            await self._part_sizes(self._primary, [primary_message_id])
                        )[0]
                    if size > ch.store.caps.max_part_bytes:
                        # A pinned copy has to be one message; a store with
                        # smaller messages cannot hold it. Content and
                        # descriptors are still mirrored, only promotion
                        # needs the github_repo metadata type then.
                        logger.warning(
                            f"The metadata blob ({size} bytes) does not fit one "
                            f"message of mirror store {ch.key}; no pinned copy there"
                        )
                        continue
                new_id = (await self._copy_to(ch, self._primary, [primary_message_id]))[
                    0
                ]
                await ch.store.pin_message(new_id)
                if (old := state.get(ch.key)) and old != new_id:
                    await ch.store.delete_messages([old], force=True)
                state[ch.key] = new_id
            except Exception as ex:
                self._handle_write_error(ch.key, "pinned metadata", ex)

    async def adopt_pinned(
        self, new_ids: Dict[str, int], state: Dict[str, int]
    ) -> None:
        """Pin already-mirrored metadata copies (no copying needed).

        Used right after ``save`` has replicated the metadata blob as
        ordinary content: ``new_ids`` are the fresh copies per store.
        """
        for store_key, new_id in new_ids.items():
            if (ch := self._by_key.get(store_key)) is None or new_id <= 0:
                continue
            try:
                await ch.store.pin_message(new_id)
                if (old := state.get(store_key)) and old != new_id:
                    await ch.store.delete_messages([old], force=True)
                state[store_key] = new_id
            except Exception as ex:
                self._handle_write_error(store_key, "pinned metadata", ex)

    # -- deletion ----------------------------------------------------------

    @property
    def deletes_on_remove(self) -> bool:
        return any(channel.store.deletes_on_remove for channel in self._stores)

    async def delete(
        self, per_store: Dict[str, List[int]], force: bool = False
    ) -> None:
        """Best-effort deletion of mirrored messages, per store.

        Honors the backend's ``delete_messages_on_remove`` exactly like
        the primary-store deletion does (the gate lives inside
        ``IStore.delete_messages``); ``force`` bypasses that gate for
        internal bookkeeping.
        """
        for key, ids in per_store.items():
            if not ids:
                continue
            if (store := self.store_for(key)) is None:
                logger.warning(
                    f"Cannot delete mirrored messages in store {key}: "
                    f"store is not configured as a mirror anymore"
                )
                continue
            await store.delete_messages(ids, force=force)

    # -- internals ---------------------------------------------------------

    def _handle_write_error(self, store_key: str, what: str, ex: Exception) -> None:
        if self._strict:
            if isinstance(ex, TechnicalError):
                raise ex
            raise TechnicalError(
                f"Mirroring {what} to store {store_key} failed: {ex}"
            ) from ex
        logger.error(
            f"Mirroring {what} to store {store_key} failed (non-strict, "
            f"continuing): {ex}"
        )
