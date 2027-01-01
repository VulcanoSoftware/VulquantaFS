"""What a day and a half of transfers with simulated outages brought up.

A store that gives no answer is not a store that says "gone", a primary
that recovered has to be used again, a slow mirror must not hold up a
client, and a large background copy must neither block the queue nor start
over at every dropped connection.
"""

import asyncio
import threading
from typing import List, cast

import pytest

from tests.fakes.store import FakeMessage, FakeStore
from vulquantafs.core import mirror as mirror_module
from vulquantafs.core import tee as tee_module
from vulquantafs.core.api.file import FileApi
from vulquantafs.core.api.metadata import MetaDataApi
from vulquantafs.core.mirror import MirrorGroup, MirrorStore
from vulquantafs.core.model import (
    FileStat,
    TGFSDirectory,
    TGFSFileDesc,
    TGFSFileVersion,
    TGFSMetadata,
)
from vulquantafs.core.replication import ReplicationQueue, ReplicationWorker
from vulquantafs.core.repository.impl.fd import store_msg
from vulquantafs.core.repository.impl.fd.store_msg import StoreFDRepository
from vulquantafs.core.repository.impl.file_content import (
    Layout,
    StoreFileContentRepository,
)
from vulquantafs.core.repository.impl.metadata.github_repo import (
    GithubRepoMetadataRepository,
)
from vulquantafs.core.repository.interface import IMetaDataRepository
from vulquantafs.core.tee import TeeBranch, TeeFileMessage, TeeUpload
from vulquantafs.errors import (
    LocalReadError,
    RpcTimeoutError,
    TechnicalError,
    TemporaryError,
    is_unreachable,
)
from vulquantafs.reqres import (
    FileMessageFromBuffer,
    FileMessageFromStream,
    Replica,
    SentFileMessage,
)
from vulquantafs.utils import priority

from .test_fd_read_outage import TEXT, _message


def _group(primary, *mirrors, **kwargs) -> MirrorGroup:
    return MirrorGroup(
        primary=primary,
        stores=[MirrorStore(key=m.key, store=m) for m in mirrors],
        **kwargs,
    )


async def _bytes(data: bytes, chunk: int = 1024):
    for i in range(0, len(data), chunk):
        yield data[i : i + chunk]


class TestUnansweredIsNotGone:
    def test_only_silence_counts_as_unreachable(self):
        assert is_unreachable(RpcTimeoutError("silent"))
        assert is_unreachable(ConnectionResetError())
        wrapped = TechnicalError("read failed")
        wrapped.__cause__ = TimeoutError()
        assert is_unreachable(wrapped)
        assert not is_unreachable(TechnicalError("no such message"))
        assert not is_unreachable(ValueError("bad id"))

    def test_a_file_on_this_machine_is_no_store(self):
        assert not is_unreachable(LocalReadError("short read"))
        wrapped = TechnicalError("read failed")
        wrapped.__cause__ = LocalReadError("short read")
        assert not is_unreachable(wrapped)

    @pytest.mark.parametrize("silent_first", [True, False])
    @pytest.mark.parametrize("same_layout", [True, False])
    async def test_the_silent_store_decides_what_a_download_says(
        self, silent_first, same_layout
    ):
        """It may still have what the other one lost, so asking again helps."""

        class Failing(FakeStore):
            error: Exception

            async def download_file(self, message_id, begin, end):
                raise self.error

        tg, dc = Failing(key="tg:111"), Failing(key="dc:9")
        errors = [RpcTimeoutError("silent"), TechnicalError("lost")]
        tg.error, dc.error = errors if silent_first else errors[::-1]
        repo = StoreFileContentRepository(tg, mirror_group=_group(tg, dc))
        layouts = (
            [Layout([4], [[(tg, 1), (dc, 2)]], "both")]
            if same_layout
            else [Layout([4], [[(tg, 1)]], "one"), Layout([4], [[(dc, 2)]], "two")]
        )
        with pytest.raises(RpcTimeoutError):
            async for _ in repo._stream_layouts(layouts, "v", 0, -1, "a"):
                pass

    @pytest.mark.parametrize(
        "primary, mirror, silent",
        [
            (None, None, False),
            (ValueError("invalid id"), None, False),
            (RpcTimeoutError("silent"), None, True),
            (RpcTimeoutError("silent"), TechnicalError("denied"), True),
            (TechnicalError("denied"), RpcTimeoutError("silent"), True),
        ],
    )
    async def test_only_silence_makes_a_lost_descriptor_a_passing_error(
        self, mocker, primary, mirror, silent
    ):
        tg, dc = FakeStore(key="tg:111"), FakeStore(key="dc:9")
        for store, error in ((tg, primary), (dc, mirror)):
            if error is not None:
                mocker.patch.object(store, "get_messages", side_effect=error)
        fr = TGFSDirectory.root_dir().create_file_ref("a.txt", 42)
        fr.mirrors["dc:9"] = 43
        fd = await StoreFDRepository(tg, mirror_group=_group(tg, dc)).get(fr)
        assert fd.unreadable is (primary is not None)
        with pytest.raises(TechnicalError, match="cannot be read right now") as raised:
            FileApi.ensure_readable(cast(FileApi, None), fr, fd)
        assert isinstance(raised.value, TemporaryError) is silent

    @pytest.mark.parametrize("copy", ["aligned", "replica", "acting", "primary"])
    @pytest.mark.parametrize("silent", [True, False])
    async def test_only_silence_makes_lost_content_a_passing_error(self, copy, silent):
        """The descriptor is there, its parts are gone or cannot be checked."""
        error = RpcTimeoutError("silent") if silent else TechnicalError("denied")
        tg, dc = FakeStore(key="tg:111"), FakeStore(key="dc:9")
        root = TGFSDirectory.root_dir()
        group = _group(tg, dc)
        version = TGFSFileVersion.from_sent_file_message(
            SentFileMessage(message_id=7, size=4)
        )
        if copy == "aligned":
            version.mirrors["dc:9"] = [8]
        elif copy == "replica":
            version.replicas["dc:9"] = Replica(message_ids=[8], part_sizes=[4])
        elif copy == "acting":
            version.store = "dc:9"
        fd = TGFSFileDesc(name="a.txt")
        fd.add_version(version)
        fr = root.create_file_ref("a.txt", await tg.send_text(fd.to_json()))
        store = tg if copy == "primary" else dc
        answer = store.get_messages

        async def get_messages(ids):
            if ids == [fr.message_id]:
                return await answer(ids)
            raise error

        store.get_messages = get_messages  # type: ignore[method-assign]
        fd = await StoreFDRepository(tg, mirror_group=group).get(fr)
        assert not fd.complete and fd.content_unreachable
        with pytest.raises(TechnicalError, match="cannot be read right now") as raised:
            FileApi.ensure_readable(cast(FileApi, None), fr, fd)
        assert isinstance(raised.value, TemporaryError) is silent

    async def test_silence_about_a_part_that_was_found_does_not_count(self):
        """The first part is in the other mirror, the second one nowhere."""
        tg = FakeStore(key="tg:111")
        silent, other = FakeStore(key="dc:9"), FakeStore(key="dc:8")
        other.messages[20] = FakeMessage(20, document=b"data")
        version = TGFSFileVersion.from_sent_file_message(
            SentFileMessage(message_id=7, size=4), SentFileMessage(message_id=8, size=4)
        )
        version.mirrors = {"dc:9": [10, 11], "dc:8": [20, 21]}
        fd = TGFSFileDesc(name="a.txt")
        fd.add_version(version)
        fr = TGFSDirectory.root_dir().create_file_ref(
            "a.txt", await tg.send_text(fd.to_json())
        )
        answer = silent.get_messages

        async def get_messages(ids):
            if ids == [10]:
                raise RpcTimeoutError("silent")
            return await answer(ids)

        silent.get_messages = get_messages  # type: ignore[method-assign]
        repo = StoreFDRepository(tg, mirror_group=_group(tg, silent, other))
        assert not (await repo.get(fr)).unanswered

    async def test_a_mirror_without_an_answer_keeps_the_version(self):
        """The primary says "gone", the mirror nothing: a heal that saved
        this descriptor would drop the last reference to the copy."""
        primary, mirror = FakeStore(key="tg:111"), FakeStore(key="dc:9")
        primary.messages[42] = _message(42, TEXT)
        fr = TGFSDirectory.root_dir().create_file_ref("a.txt", 42)
        repo = StoreFDRepository(primary, mirror_group=_group(primary, mirror))
        fd = await repo.get(fr)
        assert fd.complete  # really gone everywhere: nothing is kept back

        version_fd = await repo.get(fr, include_all_versions=True, validate=False)
        version = version_fd.get_versions()[0]
        version.replicas["dc:9"] = Replica(message_ids=[5], part_sizes=[5])
        primary.messages[42] = _message(42, version_fd.to_json())
        mirror.fail = {"get_messages"}
        fd = await repo.get(fr)
        assert not fd.complete and fd.content_unreachable

    async def test_the_client_is_not_told_that_the_bytes_are_gone(self):
        primary = FakeStore(key="tg:111")
        primary.messages[42] = _message(42, TEXT)
        repo = StoreFDRepository(primary, mirror_group=_group(primary))
        fr = TGFSDirectory.root_dir().create_file_ref("a.txt", 42)
        fr.stat = FileStat(size=5, created_at=0, modified_at=0)
        real = primary.get_messages

        async def parts_unanswered(ids):
            if 77 in ids:
                raise RpcTimeoutError("silent")
            return await real(ids)

        primary.get_messages = parts_unanswered  # type: ignore[method-assign]
        api = FileApi.__new__(FileApi)

        with pytest.raises(TechnicalError) as error:
            api.ensure_readable(fr, await repo.get(fr))
        assert "does not answer" in str(error.value)
        assert "still stored" not in str(error.value)

    async def test_an_unanswered_descriptor_mirror_is_no_missing_descriptor(self):
        primary, mirror = FakeStore(key="tg:111"), FakeStore(key="dc:9")
        mirror.fail = {"get_messages"}
        repo = StoreFDRepository(primary, mirror_group=_group(primary, mirror))
        fr = TGFSDirectory.root_dir().create_file_ref("a.txt", 42)
        fr.mirrors = {"dc:9": 43}
        with pytest.raises(TechnicalError, match="could not be read"):
            await repo._get_fd_text(fr)

    async def test_a_skipped_primary_is_asked_after_all(self):
        primary, mirror = FakeStore(key="tg:111"), FakeStore(key="dc:9")
        primary.messages[42] = _message(42, TEXT)
        mirror.fail = {"get_messages"}
        group = _group(primary, mirror)
        group.mark_primary_dead()
        repo = StoreFDRepository(primary, mirror_group=group)
        fr = TGFSDirectory.root_dir().create_file_ref("a.txt", 42)
        fr.mirrors = {"dc:9": 43}
        assert await repo._get_fd_text(fr) == TEXT
        assert not group.primary_dead()


class TestBreaker:
    async def test_uploads_on_the_mirror_do_not_prolong_the_breaker(self):
        """With a file every few seconds each upload opened the breaker for
        another minute, and Telegram was never tried again."""
        primary = FakeStore(key="tg:111")
        mirror = FakeStore(key="dc:9", backend_name="discord", server_copy=False)
        group = _group(primary, mirror, tee=True)
        repo = StoreFileContentRepository(
            primary, mirror_group=group, tee_mirroring=True
        )
        group.mark_primary_dead()
        until = group._primary_dead_until
        sent = await repo.save(FileMessageFromBuffer.new(b"data", "a.bin"))
        assert sent[0].store == "dc:9"
        assert group._primary_dead_until == until

    async def test_a_primary_that_is_only_slow_gets_a_short_window(self, mocker):
        mocker.patch("vulquantafs.core.repository.impl.file_content.TEE_GRACE_S", 0.05)
        primary = FakeStore(key="tg:111", stuck={"upload"})
        mirror = FakeStore(key="dc:9", backend_name="discord", server_copy=False)
        group = _group(primary, mirror, tee=True)
        repo = StoreFileContentRepository(
            primary, mirror_group=group, tee_mirroring=True
        )
        loop_time = mirror_module.time.monotonic()
        sent = await asyncio.wait_for(
            repo.save(FileMessageFromBuffer.new(b"data", "a.bin")), 2
        )
        assert sent[0].store == "dc:9"
        window = group._primary_dead_until - loop_time
        assert 0 < window < mirror_module.PRIMARY_SLOW_SECONDS + 5

    @pytest.fixture
    def away(self, mocker):
        """Discord takes every byte and never finishes; the grace is 0.3 s,
        and 0.05 s for a store that was late just before."""
        path = "vulquantafs.core.repository.impl.file_content.TEE_GRACE_S"
        mocker.patch(path, 0.3)
        mocker.patch.object(tee_module, "OVERDUE_GRACE_S", 0.05)
        primary = FakeStore(key="tg:111")
        mirror = FakeStore(
            key="dc:9", backend_name="discord", server_copy=False, stuck={"upload"}
        )
        group = _group(primary, mirror, tee=True)
        repo = StoreFileContentRepository(
            primary, mirror_group=group, tee_mirroring=True
        )

        async def upload(size: int = 4) -> float:
            began = mirror_module.time.monotonic()
            await repo.save(
                FileMessageFromStream.new(_bytes(b"x" * size), size=-1, name="a")
            )
            return mirror_module.time.monotonic() - began

        return group, mirror, upload

    async def test_only_the_first_upload_waits_for_an_absent_store(self, away):
        """With small files, ten seconds each made an outage a standstill."""
        group, _, upload = away
        assert await upload() >= 0.3
        until = group._overdue_until["dc:9"]
        assert await upload() < 0.25
        # The second one must not prolong it: the store has to be tried again.
        assert group._overdue_until["dc:9"] == until
        group._overdue_until["dc:9"] = 0.0
        assert await upload() >= 0.3

    async def test_a_store_that_is_back_gets_the_whole_grace_again(self, away):
        group, mirror, upload = away
        await upload()
        assert group.overdue == {"dc:9"}
        mirror.stuck.clear()
        await upload()
        assert group.overdue == set()

    async def test_the_end_of_a_large_upload_says_nothing(self, away, mocker):
        mocker.patch.object(mirror_module, "SMALL_UPLOAD_BYTES", 1000)
        group, _, upload = away
        await upload(5000)
        assert group.overdue == set()

    def test_one_silent_read_is_no_outage_but_several_are(self):
        group = _group(FakeStore(key="tg:111"), FakeStore(key="dc:9"))
        group.note_primary_silent()
        group.note_primary_silent()
        assert group.primary_suspect() and not group.primary_dead()
        group.mark_primary_alive()
        assert not group.primary_suspect()
        for _ in range(mirror_module.PRIMARY_SILENCES):
            group.note_primary_silent()
        assert group.primary_dead()


class TestSlowMirror:
    """A mirror that holds up the client is let go; one that does not, is not."""

    @pytest.fixture(autouse=True)
    def quick(self, monkeypatch):
        monkeypatch.setattr(tee_module, "STALL_LIMIT_S", 0.1)
        monkeypatch.setattr(tee_module, "STALL_CHECK_S", 0.01)

    @staticmethod
    def _tee(mirror, size=-1, data=b"z" * 40_000):
        branch = TeeBranch("dc", 4096)
        source = FileMessageFromStream.new(_bytes(data), size=size, name="big")
        return TeeUpload(TeeFileMessage.wrap(source, [branch]), {"dc": mirror}), branch

    @staticmethod
    async def _primary(msg) -> List[SentFileMessage]:
        total = 0
        while data := await msg.read(1024):
            total += len(data)
        return [SentFileMessage(message_id=1, size=total)]

    @staticmethod
    async def _stuck(branch: TeeBranch) -> Replica:
        await asyncio.sleep(30)
        raise AssertionError("not reached")

    async def test_a_blocking_mirror_is_dropped(self, caplog):
        tee, branch = self._tee(self._stuck)
        result = await asyncio.wait_for(
            tee.run("tg", self._primary, 4096, grace_s=5.0), 2
        )
        assert cast(list, result.primary)[0].size == 40_000
        assert isinstance(result.mirrors["dc"], TechnicalError)
        assert branch.too_slow
        assert "going on without it" in caplog.text

    async def test_two_blocking_mirrors_share_one_allowance(self, monkeypatch):
        """One after the other they kept the client waiting twice as long."""
        monkeypatch.setattr(tee_module, "STALL_LIMIT_S", 0.5)
        branches = [TeeBranch(key, 4096) for key in ("dc", "dc2")]
        source = FileMessageFromStream.new(_bytes(b"z" * 40_000), name="big")
        tee = TeeUpload(
            TeeFileMessage.wrap(source, branches),
            {"dc": self._stuck, "dc2": self._stuck},
        )
        result = await asyncio.wait_for(
            tee.run("tg", self._primary, 4096, grace_s=5.0), 0.9
        )
        assert cast(list, result.primary)[0].size == 40_000
        assert all(branch.too_slow for branch in branches)

    async def test_strict_mirroring_waits(self):
        tee, _ = self._tee(self._stuck)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(
                tee.run("tg", self._primary, 4096, grace_s=None), 0.5
            )

    async def test_nobody_is_dropped_when_every_store_is_busy(self):
        gate = asyncio.Event()

        async def slow(branch: TeeBranch) -> Replica:
            await gate.wait()
            size = 0
            async for chunk in branch.stream():
                size += len(chunk)
            return Replica(message_ids=[2], part_sizes=[size])

        async def primary(msg):
            await gate.wait()
            return await self._primary(msg)

        tee, _ = self._tee(slow)
        run = asyncio.create_task(tee.run("tg", primary, 4096, grace_s=5.0))
        await asyncio.sleep(0.4)
        gate.set()
        result = await asyncio.wait_for(run, 2)
        assert cast(Replica, result.mirrors["dc"]).size == 40_000
        assert cast(list, result.primary)[0].size == 40_000

    @pytest.mark.parametrize("size", [-1, 3000])
    async def test_a_late_mirror_holds_up_only_uploads_that_can_wait(self, size):
        async def late(branch: TeeBranch) -> Replica:
            got = 0
            async for chunk in branch.stream():
                got += len(chunk)
            await asyncio.sleep(0.4)
            return Replica(message_ids=[2], part_sizes=[got])

        tee, _ = self._tee(late, size=size, data=b"z" * 3000)
        result = await asyncio.wait_for(
            tee.run("tg", self._primary, 4096, grace_s=0.05), 2
        )
        assert cast(list, result.primary)[0].size == 3000
        assert isinstance(result.mirrors["dc"], Replica) == (size >= 0)

    async def test_being_slow_is_not_being_down(self):
        primary = FakeStore(key="tg:111")
        mirror = FakeStore(
            key="dc:9", backend_name="discord", server_copy=False, stuck={"upload"}
        )
        group = _group(primary, mirror, tee=True)
        tee = group.tee(FileMessageFromStream.new(_bytes(b"z" * 40_000)), 4096)
        assert tee is not None
        await asyncio.wait_for(tee.run("tg", self._primary, 4096, grace_s=0.05), 2)
        assert not group.store_dead("dc:9")


class TestResumedReplica:
    async def test_a_broken_copy_continues_where_it_stopped(self, monkeypatch):
        monkeypatch.setattr(mirror_module, "REPLICA_SEGMENT_BYTES", 20)
        data = bytes(range(95))
        source = FakeStore(key="tg:111")
        source.messages[1] = FakeMessage(1, document=data[:50])
        source.messages[2] = FakeMessage(2, document=data[50:])
        target = FakeStore(
            key="dc:9", backend_name="discord", server_copy=False, max_part_bytes=10
        )
        real, segments = target.upload, []

        async def upload(msg):
            segments.append((msg.first_part, msg.get_size()))
            if len(segments) == 4:
                raise ConnectionResetError("dropped")
            return await real(msg)

        target.upload = upload  # type: ignore[method-assign]
        group = _group(source, target)
        first = await group.mirror_parts([1, 2], [50, 45])
        assert not first.store_keys
        second = await group.mirror_parts([1, 2], [50, 45])

        replica = second.replicas["dc:9"]
        assert b"".join(target.document_of(m) for m in replica.message_ids) == data
        assert replica.part_sizes == [10] * 9 + [5]
        # The three finished segments were not uploaded again.
        assert segments[4:] == [(7, 20), (9, 15)]
        assert not group._partial_replicas


class TestReplicationPool:
    @staticmethod
    def _worker(tmp_path, sizes) -> ReplicationWorker:
        root = TGFSDirectory.root_dir()
        queue = ReplicationQueue(path=str(tmp_path / "queue.json"))
        for name, size in sizes.items():
            ref = root.create_file_ref(name, 1)
            ref.stat = FileStat(size=size, created_at=0, modified_at=0)
            queue.enqueue("fs", f"/{name}")
        dir_api = type("D", (), {"root": root})()
        client = type(
            "C",
            (),
            {"name": "fs", "metadata_api": None, "fd_repo": None, "dir_api": dir_api},
        )()
        return ReplicationWorker(client, queue)

    async def test_a_large_file_does_not_block_the_queue(self, tmp_path, monkeypatch):
        monkeypatch.setattr("vulquantafs.core.replication.HEAL_CONCURRENCY", 1)
        monkeypatch.setattr("vulquantafs.core.replication.POOL_CHECK_S", 0.01)
        worker = self._worker(
            tmp_path, {"big": 10 << 30, "big2": 10 << 30, "a": 1, "b": 1}
        )
        gate, done = asyncio.Event(), []

        async def process(path):
            if path == "/big":
                await gate.wait()
            done.append(path)
            worker._queue.done("fs", path)
            return True

        worker.process_one = process  # type: ignore[method-assign]
        run = asyncio.create_task(worker.run_once())
        await asyncio.sleep(0.05)
        assert done == ["/a", "/b"]
        # A file queued while the large one is still copying is not kept
        # waiting for it either.
        worker._client.dir_api.root.create_file_ref("late", 2)
        worker._queue.enqueue("fs", "/late")
        await asyncio.sleep(0.1)
        assert done == ["/a", "/b", "/late"]
        gate.set()
        assert await asyncio.wait_for(run, 2) == 5
        assert done[-2:] == ["/big", "/big2"]

    async def test_a_large_file_is_recognised_without_stats(
        self, tmp_path, monkeypatch
    ):
        """``stat_in_metadata`` is off by default: only the descriptor knows."""
        monkeypatch.setattr("vulquantafs.core.replication.HEAL_CONCURRENCY", 1)
        sizes = {"big": 10 << 30, "big2": 10 << 30, "a": 1}
        worker = self._worker(tmp_path, sizes)

        class Repo:
            async def get(self, fr, **kwargs):
                version = type("V", (), {"size": sizes[fr.name]})()
                return type("F", (), {"get_versions": lambda self: [version]})()

        worker._client.fd_repo = Repo()  # type: ignore[assignment]
        for ref in worker._client.dir_api.root.find_files():
            ref.stat = None
        gate, started = asyncio.Event(), []

        async def process(path):
            started.append(path)
            if path != "/a":
                await gate.wait()
            return True

        worker.process_one = process  # type: ignore[method-assign]
        run = asyncio.create_task(worker.run_once())
        await asyncio.sleep(0.05)
        assert started == ["/big", "/a"]
        gate.set()
        assert await asyncio.wait_for(run, 5) == 3

    async def test_it_steps_back_while_clients_transfer(self, tmp_path):
        worker = self._worker(tmp_path, {f"f{i}": 1 for i in range(6)})
        running, most = 0, 0

        async def process(path):
            nonlocal running, most
            running += 1
            most = max(most, running)
            await asyncio.sleep(0.01)
            running -= 1
            return True

        worker.process_one = process  # type: ignore[method-assign]
        with priority.transfer():
            assert await asyncio.wait_for(worker.run_once(), 2) == 6
        assert most == 2

    async def test_stopping_stops_the_running_copies(self, tmp_path):
        worker = self._worker(tmp_path, {"a": 1})
        cancelled = asyncio.Event()

        async def process(path):
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        worker.process_one = process  # type: ignore[method-assign]
        worker.start()
        await asyncio.sleep(0.05)
        await asyncio.wait_for(worker.stop(), 2)
        assert cancelled.is_set()


async def test_names_are_encoded_off_the_event_loop(monkeypatch):
    """Encrypting every name of a large tree took seconds, on the loop."""
    from concurrent.futures import ThreadPoolExecutor

    repo = GithubRepoMetadataRepository.__new__(GithubRepoMetadataRepository)
    root = TGFSDirectory.root_dir()
    root.restore_dir("docs").attach_file_ref("a.txt", 7).mirrors = {"dc:9": 8}
    root.restore_dir("empty")
    threads = set()
    written: list = []

    class Ghc:
        lock = asyncio.Lock()
        name_key = None
        pending_drops: list = []
        pending_drops_since = 0.0
        unsynced = 0

        async def write(self, fn, *args):
            with ThreadPoolExecutor(1) as pool:
                return await asyncio.get_running_loop().run_in_executor(pool, fn, *args)

    repo._ghc = Ghc()  # type: ignore[assignment]
    monkeypatch.setattr(
        GithubRepoMetadataRepository,
        "metadata",
        type("M", (), {"dir": root})(),
    )

    def encode(name):
        threads.add(threading.get_ident())
        # A change to the live tree at this point must not mix in.
        root.attach_file_ref(f"late-{len(threads)}", 9)
        return name

    monkeypatch.setattr(
        repo, "_ref_blob_path", None, raising=False
    )  # not used per file any more
    monkeypatch.setattr(
        repo, "_dir_storage_path", lambda d: "" if d is root else d.name
    )
    monkeypatch.setattr(repo, "_encode_segment", encode)
    monkeypatch.setattr(repo, "_sync_tree_commit", written.append)
    await repo.push_full()

    assert threads and threading.get_ident() not in threads
    assert written == [{"docs/a.txt.7.mZGM6OQ=8", "empty/.gitkeep"}]


class TestDownloadGoesOn:
    """A 10 GB download was opened while Telegram did not answer for a moment,
    so it read from Discord alone, and ended with it two gigabytes later."""

    DATA = bytes(range(200))

    def _api(self, first_error, versions=("v1", "v1"), fails_to_open=()):
        looked_up: list = []
        begins: list = []
        data = self.DATA

        class Descriptors:
            async def get_file_desc(self, fr, include_all_versions=False):
                name = versions[min(len(looked_up), len(versions) - 1)]
                looked_up.append(name)
                version = type("V", (), {"id": name, "message_ids": [1]})()
                return type("D", (), {"get_latest_version": lambda self: version})()

            async def download_file_at_version(self, fv, begin, end, name):
                begins.append(begin)
                if len(begins) in fails_to_open:
                    raise first_error
                fails = len(begins) == 1

                async def stream():
                    for i in range(begin, len(data), 50):
                        if fails and i >= 100:
                            raise first_error
                        yield data[i : i + 50]

                return stream()

        api = FileApi.__new__(FileApi)
        api._file_desc_api = Descriptors()  # type: ignore[assignment]
        return api, begins

    async def _read(self, api):
        fr = TGFSDirectory.root_dir().create_file_ref("a.bin", 1)
        got = b""
        async for chunk in await api.retrieve(fr, 0, -1, "a.bin"):
            got += chunk
        return got

    async def test_it_continues_from_another_copy(self):
        api, begins = self._api(ConnectionResetError("discord is away"))
        assert await self._read(api) == self.DATA
        assert begins == [0, 100]

    async def test_a_copy_that_cannot_be_opened_counts_as_one_attempt(self):
        error = ConnectionResetError("away")
        api, begins = self._api(error, fails_to_open=(2,))
        assert await self._read(api) == self.DATA
        assert begins == [0, 100, 100]

    async def test_it_never_mixes_two_versions(self):
        api, begins = self._api(ConnectionResetError("away"), versions=("v1", "v2"))
        with pytest.raises(ConnectionResetError):
            await self._read(api)
        assert begins == [0]

    async def test_an_error_that_is_no_outage_is_not_retried(self):
        api, begins = self._api(ValueError("corrupt"))
        with pytest.raises(ValueError):
            await self._read(api)
        assert begins == [0]


class TestMkdirAnswersBeforeTheMirrors:
    async def test_a_committed_folder_does_not_wait_for_the_push(self):
        from vulquantafs.core.api.directory import DirectoryApi

        class Stuck(IMetaDataRepository):
            async def get(self):
                return TGFSMetadata(TGFSDirectory.root_dir())

            async def push(self):
                await asyncio.Event().wait()

        metadata = MetaDataApi(Stuck(), push_mode="coalesced")
        await metadata.init()
        root = metadata.get_root_directory()
        root.file_refs_persist_on_create = True  # type: ignore[misc]
        api = DirectoryApi(metadata, None, None)  # type: ignore[arg-type]
        async with asyncio.timeout(5):
            created = await api.create("new", root)
        assert created.name == "new"
