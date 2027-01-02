"""Multi-source reads: several stores share one download (plan, 4.11)."""

import asyncio
from types import SimpleNamespace
from typing import cast

import pytest

from vulquantafs.backends.base import IStore
from vulquantafs.config import Config, FilesystemConfig
from vulquantafs.core.api import DirectoryApi, FileApi, FileDescApi, MetaDataApi
from vulquantafs.core.mirror import MirrorGroup, MirrorStore
from vulquantafs.core.multisource import MultiSourceRead, StoreView, read_slots
from vulquantafs.core.repository.impl import (
    PinnedMessageMetadataRepository,
    StoreFDRepository,
    StoreFileContentRepository,
)
from vulquantafs.errors import RpcTimeoutError, TechnicalError, TemporaryError
from vulquantafs.reqres import FileMessageFromBuffer
from tests.fakes.store import FakeStore
from tests.vulquantafs.config.test_stores import current_layout
from tests.vulquantafs.core.test_local_cache import RecordingStore

DATA = bytes(range(256)) * 40  # 10240 bytes


class SlowStore(RecordingStore):
    """A store whose downloads take a while, to make speed differences visible."""

    def __post_init__(self):
        super().__post_init__()
        self.delay = 0.0

    async def download_file(self, message_id: int, begin: int, end: int):
        if self.delay:
            await asyncio.sleep(self.delay)
        return await super().download_file(message_id, begin, end)


def store_with(data: bytes, key: str, part: int, backend="telegram") -> SlowStore:
    # A tiny delay stands in for the network: an in-memory store that never
    # suspends would take every piece before another store gets a turn.
    store = SlowStore(key=key, backend_name=backend, max_part_bytes=part)
    store.delay = 0.001
    ids = []
    for i in range(0, len(data), part):
        ids.append(store._add(document=data[i : i + part], name=f"part{i}"))
    store.layout = ids  # type: ignore[attr-defined]
    return store


def view_of(store: SlowStore, data: bytes, part: int, slots: int = 2) -> StoreView:
    ids = store.layout  # type: ignore[attr-defined]
    sizes = [min(part, len(data) - i) for i in range(0, len(data), part)]
    return StoreView(store, ids, sizes, slots=slots)


def read(views, begin=0, end=len(DATA) - 1, piece=1000, window=4, size=len(DATA)):
    return MultiSourceRead(
        views,
        size,
        "v",
        begin,
        end,
        piece,
        window,
        StoreFileContentRepository._map_range,
        "a.bin",
    )


async def collect(stream) -> bytes:
    return b"".join([c async for c in stream])


class TestScheduler:
    async def test_pieces_from_several_stores_arrive_in_order(self):
        a = store_with(DATA, "tg:1", 2048)
        b = store_with(DATA, "dc:9", 64, backend="discord")

        out = await collect(
            read([view_of(a, DATA, 2048), view_of(b, DATA, 64)]).stream()
        )

        assert out == DATA
        assert a.downloaded and b.downloaded  # both took pieces

    async def test_a_range_is_honoured(self):
        a = store_with(DATA, "tg:1", 2048)
        b = store_with(DATA, "tg:2", 2048)
        views = [view_of(a, DATA, 2048), view_of(b, DATA, 2048)]

        assert await collect(read(views, 1500, 7777).stream()) == DATA[1500:7778]

    async def test_a_fast_store_takes_more_pieces(self):
        fast = store_with(DATA, "tg:1", 2048)
        slow = store_with(DATA, "tg:2", 2048)
        slow.delay = 0.03

        out = await collect(
            read([view_of(fast, DATA, 2048), view_of(slow, DATA, 2048)]).stream()
        )

        assert out == DATA
        assert len(fast.downloaded) > len(slow.downloaded)

    async def test_a_failing_piece_moves_to_another_store(self):
        a = store_with(DATA, "tg:1", 2048)
        b = store_with(DATA, "tg:2", 2048)
        b.fail.add("download_file")

        scheduler = read([view_of(a, DATA, 2048), view_of(b, DATA, 2048)])
        out = await collect(scheduler.stream())

        assert out == DATA
        assert "tg:2" in scheduler.benched
        # Every piece b failed was fetched from a instead.
        assert len(a.downloaded) >= 11

    @pytest.mark.parametrize("response_started", [False, True])
    async def test_silent_request_reassigns_pieces_to_other_store(
        self, mocker, response_started
    ):
        mocker.patch(
            "vulquantafs.core.multisource.PIECE_FAILOVER_TIMEOUT_S", 0.025, create=True
        )
        healthy = store_with(DATA, "tg:1", 2048)
        silent = store_with(DATA, "dc:9", 1024, backend="discord")
        original = silent.download_file
        cancelled = asyncio.Event()
        never = asyncio.Event()

        async def stall():
            try:
                await never.wait()
            finally:
                cancelled.set()

        async def download(mid, begin, end):
            if not response_started:
                await stall()
            response = await original(mid, begin, end)
            chunks = response.chunks

            async def body():
                yield await anext(chunks)
                await stall()

            response.chunks = body()
            return response

        mocker.patch.object(silent, "download_file", side_effect=download)
        scheduler = read([view_of(silent, DATA, 1024), view_of(healthy, DATA, 2048)])
        assert await asyncio.wait_for(collect(scheduler.stream()), 1) == DATA
        assert cancelled.is_set()
        assert silent.key in scheduler.benched

    async def test_read_fails_only_when_no_store_can_serve_a_piece(self):
        a = store_with(DATA, "tg:1", 2048)
        b = store_with(DATA, "tg:2", 2048)
        a.fail.add("download_file")
        b.fail.add("download_file")

        with pytest.raises(TechnicalError, match="No store can serve|gave up"):
            await collect(
                read([view_of(a, DATA, 2048), view_of(b, DATA, 2048)]).stream()
            )

    @pytest.mark.parametrize("silent_first", [True, False])
    async def test_a_store_without_an_answer_makes_it_temporary(self, silent_first):
        """A download is only tried again when that may help."""
        silent = store_with(DATA, "tg:1", 2048)
        broken = store_with(DATA, "tg:2", 2048)
        silent.delay, broken.delay = (0.0, 0.01) if silent_first else (0.01, 0.0)
        broken.fail.add("download_file")
        no_answer = RpcTimeoutError("silent")

        async def download(*_):
            await asyncio.sleep(silent.delay)
            raise no_answer

        silent.download_file = download  # type: ignore[method-assign]
        views = [view_of(silent, DATA, 2048), view_of(broken, DATA, 2048)]
        with pytest.raises(TemporaryError):
            await collect(read(views).stream())
        with pytest.raises(TechnicalError) as raised:
            await collect(read(views[1:]).stream())
        assert not isinstance(raised.value, TemporaryError)

    async def test_silence_about_another_piece_does_not_make_it_temporary(self):
        a, b = store_with(DATA, "tg:1", 1000), store_with(DATA, "tg:2", 1000)
        a.delay, b.delay = 0.02, 0.0
        first = {a.layout[0], b.layout[0]}  # type: ignore[attr-defined]
        served, silent = a.download_file, [RpcTimeoutError("silent")]

        async def from_a(mid, begin, end):
            if mid in first:
                await asyncio.sleep(0.02)
                raise TechnicalError("lost")
            return await served(mid, begin, end)

        async def from_b(mid, begin, end):
            await asyncio.sleep(0)
            raise TechnicalError("lost") if mid in first else silent[0]

        a.download_file = from_a  # type: ignore[method-assign]
        b.download_file = from_b  # type: ignore[method-assign]
        views = [view_of(s, DATA, 1000, slots=1) for s in (a, b)]
        with pytest.raises(TechnicalError) as raised:
            await collect(read(views, end=1999, window=2).stream())
        assert not isinstance(raised.value, TemporaryError)

    @pytest.mark.parametrize("late", ["served", "lost"])
    async def test_a_late_piece_does_not_undo_a_silent_bench(self, late):
        """The other store was benched before it could be asked for the piece."""
        a, b = store_with(DATA, "tg:1", 1000), store_with(DATA, "tg:2", 1000)
        served = a.download_file
        third = a.layout[2]  # type: ignore[attr-defined]
        after_a = asyncio.Event()

        async def from_a(mid, begin, end):
            if mid != third:
                await asyncio.sleep(0.005)  # until every slot has its piece
                raise RpcTimeoutError("silent")
            await asyncio.sleep(0.02)
            asyncio.get_running_loop().call_later(0.02, after_a.set)
            if late == "lost":
                raise TechnicalError("lost")
            return await served(mid, begin, end)

        async def from_b(mid, begin, end):
            await after_a.wait()
            raise TechnicalError("lost")

        a.download_file = from_a  # type: ignore[method-assign]
        b.download_file = from_b  # type: ignore[method-assign]
        views = [view_of(a, DATA, 1000, slots=3), view_of(b, DATA, 1000, slots=1)]
        scheduler = read(views, end=3999)
        with pytest.raises(TemporaryError, match="bytes 3000-3999"):
            await asyncio.wait_for(collect(scheduler.stream()), 5)

    async def test_a_short_answer_is_a_failure_not_silent_truncation(self):
        a = store_with(DATA, "tg:1", 2048)
        b = store_with(DATA, "tg:2", 2048)

        real = b.download_file

        async def truncated(message_id, begin, end):
            resp = await real(message_id, begin, min(end, begin + 10))
            return resp

        b.download_file = truncated  # type: ignore[method-assign]
        out = await collect(
            read([view_of(a, DATA, 2048), view_of(b, DATA, 2048)]).stream()
        )

        assert out == DATA

    async def test_the_window_bounds_how_far_ahead_the_stores_run(self):
        a = store_with(DATA, "tg:1", 2048)
        b = store_with(DATA, "tg:2", 2048)
        scheduler = read([view_of(a, DATA, 2048), view_of(b, DATA, 2048)], window=2)
        stream = scheduler.stream()

        first = await stream.__anext__()
        await asyncio.sleep(0.02)

        assert first == DATA[:1000]
        # At most the window can be complete and waiting.
        assert len(scheduler._results) <= 2
        assert await collect(stream) == DATA[1000:]

    async def test_abandoning_a_read_stops_the_workers(self):
        a = store_with(DATA, "tg:1", 2048)
        b = store_with(DATA, "tg:2", 2048)
        b.delay = 0.05
        stream = read([view_of(a, DATA, 2048), view_of(b, DATA, 2048)]).stream()
        await stream.__anext__()

        await stream.aclose()

        tasks = [
            t
            for t in asyncio.all_tasks()
            if not t.done() and t is not asyncio.current_task()
        ]
        assert tasks == []

    def test_read_slots_come_from_the_store(self):
        class Slotted(FakeStore):
            @property
            def read_slots(self) -> int:
                return 7

        assert read_slots(Slotted(key="x:1")) == 7
        assert read_slots(FakeStore(key="x:2")) == 2


class TestConfig:
    def test_defaults(self):
        fs = FilesystemConfig.from_dict("media", {"primary": "a"})
        assert fs.read_parallel is False and fs.read_sources == []

    def test_read_sources_must_be_own_stores(self):
        data = current_layout()
        data["filesystems"]["media"]["read_parallel"] = True
        data["filesystems"]["media"]["read_sources"] = ["nope"]
        with pytest.raises(ValueError, match="read_sources"):
            Config.from_dict(data)
        primary = data["filesystems"]["media"]["primary"]
        data["filesystems"]["media"]["read_sources"] = [primary]
        fs = Config.from_dict(data).filesystems["media"]
        assert fs.read_parallel is True and fs.read_sources == [primary]


# -- through the repository ---------------------------------------------------


class Stack:
    def __init__(self, primary: RecordingStore, mirror: RecordingStore, **repo):
        self.primary, self.mirror = primary, mirror
        self.mirror_group = MirrorGroup(
            primary=primary,
            stores=[MirrorStore(key=mirror.key, store=mirror)],
            mode="auto",
            strict=True,
        )
        self.fc_repo = StoreFileContentRepository(
            primary, mirror_group=self.mirror_group, inline_mirroring=True, **repo
        )
        self.fd_repo = StoreFDRepository(primary, mirror_group=self.mirror_group)
        self.metadata_api = MetaDataApi(
            PinnedMessageMetadataRepository(
                primary, self.fc_repo, mirror_group=self.mirror_group
            )
        )
        self.file_api = FileApi(
            self.metadata_api,
            FileDescApi(self.fd_repo, self.fc_repo),
            cast(IStore, primary),
            mirror_group=self.mirror_group,
            inline_mirroring=True,
        )
        self.dir_api = DirectoryApi(self.metadata_api, self.file_api, primary)

    async def init(self):
        await self.metadata_api.init()
        return self

    async def put(self, name, data):
        return await self.file_api.upload(
            self.metadata_api.get_root_directory(),
            FileMessageFromBuffer.new(buffer=data, name=name),
        )

    async def read(self, name, begin=0, end=-1):
        fr = self.metadata_api.get_root_directory().find_file(name)
        stream = await self.file_api.retrieve(fr, begin, end, name)
        return b"".join([c async for c in stream])

    async def version(self, name):
        fr = self.metadata_api.get_root_directory().find_file(name)
        return (await self.fd_repo.get(fr)).get_latest_version()


def parts_from(store: RecordingStore, ids) -> list[int]:
    return [m for m in store.downloaded if m in ids]


def slow_primary() -> SlowStore:
    store = SlowStore(key="tg:1", backend_name="telegram", max_part_bytes=2048)
    store.delay = 0.001
    return store


def slow_mirror() -> SlowStore:
    store = SlowStore(
        key="dc:9", backend_name="discord", max_part_bytes=64, server_copy=False
    )
    store.delay = 0.001
    return store


class TestThroughTheRepository:
    async def test_a_large_read_is_shared_between_primary_and_replica(self):
        primary = slow_primary()
        mirror = slow_mirror()
        stack = await Stack(
            primary,
            mirror,
            read_parallel=True,
            piece_size=1000,
            parallel_threshold=2000,
        ).init()
        await stack.put("a.bin", DATA)
        version = await stack.version("a.bin")
        primary.downloaded.clear()
        mirror.downloaded.clear()

        assert await stack.read("a.bin") == DATA

        assert parts_from(primary, version.message_ids) != []
        assert parts_from(mirror, version.replicas["dc:9"].message_ids) != []

    async def test_a_small_read_stays_on_one_store(self):
        primary = slow_primary()
        mirror = slow_mirror()
        stack = await Stack(
            primary,
            mirror,
            read_parallel=True,
            piece_size=1000,
            parallel_threshold=2000,
        ).init()
        await stack.put("a.bin", DATA)
        version = await stack.version("a.bin")
        mirror.downloaded.clear()

        assert await stack.read("a.bin", 100, 1500) == DATA[100:1501]

        assert parts_from(mirror, version.replicas["dc:9"].message_ids) == []

    async def test_read_sources_limits_the_participants(self):
        primary = slow_primary()
        mirror = slow_mirror()
        stack = await Stack(
            primary,
            mirror,
            read_parallel=True,
            read_sources=["tg:1"],
            piece_size=1000,
            parallel_threshold=2000,
        ).init()
        await stack.put("a.bin", DATA)
        version = await stack.version("a.bin")
        mirror.downloaded.clear()

        assert await stack.read("a.bin") == DATA

        assert parts_from(mirror, version.replicas["dc:9"].message_ids) == []

    async def test_off_by_default(self):
        primary = slow_primary()
        mirror = slow_mirror()
        stack = await Stack(
            primary, mirror, piece_size=1000, parallel_threshold=2000
        ).init()
        await stack.put("a.bin", DATA)
        version = await stack.version("a.bin")
        mirror.downloaded.clear()

        assert await stack.read("a.bin") == DATA

        assert parts_from(mirror, version.replicas["dc:9"].message_ids) == []

    async def test_a_dead_primary_leaves_the_replica_to_finish(self):
        primary = slow_primary()
        mirror = slow_mirror()
        stack = await Stack(
            primary,
            mirror,
            read_parallel=True,
            piece_size=1000,
            parallel_threshold=2000,
        ).init()
        await stack.put("a.bin", DATA)
        primary.fail.add("download_file")

        assert await stack.read("a.bin") == DATA


class TestStrandedPiece:
    async def test_benching_the_last_store_for_a_piece_ends_the_read(self):
        """A piece that failed on one store waits for the other; when that one
        is benched for failures of its own, nobody is left to fetch it."""

        class Scripted:
            def __init__(self, key, plan):
                self.key, self.plan = key, plan

            async def download_file(self, message_id, begin, end):
                delay, fails = self.plan.get(begin // 10, (0.001, False))
                await asyncio.sleep(delay)
                if fails:
                    raise RuntimeError(f"{self.key} cannot serve {begin}")

                async def chunks():
                    yield b"x" * (end - begin + 1)

                return SimpleNamespace(chunks=chunks(), size=end - begin + 1)

        b = Scripted("B", {0: (0.03, True)})
        a = Scripted("A", {1: (0.015, True), 2: (0.045, True), 3: (0.15, False)})
        views = [
            StoreView(cast(IStore, b), [1], [100], slots=1),
            StoreView(cast(IStore, a), [1], [100], slots=2),
        ]
        stream = read(views, 0, 99, piece=10, window=8, size=100).stream()

        with pytest.raises(TechnicalError):
            await asyncio.wait_for(collect(stream), 3)
