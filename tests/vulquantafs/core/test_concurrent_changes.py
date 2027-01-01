"""Changes to one file that cross each other, or a crash.

All found by the system tests (``tests/system``): random operations on a
running server, and a server that is killed in the middle of its work.
"""

import asyncio
import datetime
import threading
import time
from unittest.mock import AsyncMock, Mock

import pytest
from github import GithubException

from tests.fakes.store import FakeStore
from tests.vulquantafs.core.test_replication import Stack, discord_like, telegram_like
from vulquantafs.core.api import DirectoryApi, FileApi, FileDescApi, MetaDataApi
from vulquantafs.core.api import metadata as metadata_module
from vulquantafs.core.api.metadata import COPY_TRUST
from vulquantafs.core.api.removal_journal import RemovalJournal
from vulquantafs.core.api.tree_copy import TreeCopy
from vulquantafs.core.api.upload_journal import UploadJournal
from vulquantafs.core.backfill import BackfillReport, backfill_file
from vulquantafs.core.model import (
    TGFSDirectory,
    TGFSFileDesc,
    TGFSFileRef,
    TGFSMetadata,
)
from vulquantafs.core.replication import ReplicationQueue, ReplicationWorker
from vulquantafs.core.repository.impl.metadata.github_repo import (
    GithubRepoMetadataRepository,
    gh_directory,
)
from vulquantafs.core.repository.impl.metadata.github_repo.gh_directory import (
    GithubConfig,
    GithubDirectory,
)
from vulquantafs.core.repository.impl.metadata.replicated import (
    MetadataStore,
    ReplicatedMetadataRepository,
)
from vulquantafs.core.repository.interface import FDRepositoryResp, IMetaDataRepository
from vulquantafs.errors import (
    FileOrDirectoryAlreadyExists,
    FileOrDirectoryDoesNotExist,
    TechnicalError,
)
from vulquantafs.reqres import FileMessageFromBuffer


@pytest.fixture
async def stack() -> Stack:
    queue = ReplicationQueue(None)
    return await Stack(
        telegram_like(), discord_like(), inline=False, queue=queue
    ).init()


NAME_KEY = b"k" * 32


class Held:
    """Stops a store in the middle of an upload."""

    def __init__(self, store: FakeStore) -> None:
        self.started, self.go_on = asyncio.Event(), asyncio.Event()
        real = store.upload

        async def upload(file_msg):
            self.started.set()
            await self.go_on.wait()
            return await real(file_msg)

        store.upload = upload  # type: ignore[method-assign]


class TestWhileACopyIsMade:
    async def test_a_new_version_is_not_undone(self, stack: Stack):
        """The copy wrote back the descriptor it started with: the client had
        been told that its new content was stored, and got the old one."""
        await stack.put("a", b"old" * 50)
        held = Held(stack.mirror)
        worker = ReplicationWorker(stack, stack.queue)  # type: ignore[arg-type]
        copying = asyncio.create_task(worker.process_one("/a"))
        await held.started.wait()
        await asyncio.sleep(0.005)  # versions are dated to the millisecond
        await stack.put("a", b"new" * 60)
        held.go_on.set()

        assert await copying
        assert await stack.read("a") == b"new" * 60
        fd = await stack.fd_repo.get(stack.root.find_file("a"), True)
        old, new = fd.get_versions(sort=True)
        # What was copied is recorded, and the new version still waits.
        copied = {v.size: stack.mirror.key in v.replicas for v in (old, new)}
        assert copied == {150: True, 180: False}
        assert [i.path for i in stack.queue.pending("fs")] == ["/a"]  # type: ignore[union-attr]
        assert await worker.process_one("/a")
        assert stack.queue.pending("fs") == []  # type: ignore[union-attr]
        stack.primary.fail |= {"download_file", "get_messages"}
        assert await stack.read("a") == b"new" * 60

    @pytest.mark.parametrize("change", ["rename", "remove"])
    async def test_an_overwrite_follows_its_file(self, stack: Stack, change: str):
        """It ended under the old name, which then came back."""
        await stack.put("a", b"old" * 50)
        await asyncio.sleep(0.005)
        held = Held(stack.primary)
        writing = asyncio.create_task(stack.put("a", b"new" * 60))
        await held.started.wait()
        fr = stack.root.find_file("a")
        if change == "rename":
            await stack.file_api.move(fr, stack.root, "b")
            # A new descriptor message, as after a failover.
            stack.primary.messages.pop(fr.message_id)
            held.go_on.set()
            await writing
            assert [f.name for f in stack.root.find_files()] == ["b"]
            assert await stack.read("b") == b"new" * 60
        else:
            stack.root.unlink_file_ref(fr)
            held.go_on.set()
            with pytest.raises(FileOrDirectoryDoesNotExist):
                await writing
            assert stack.root.find_files() == []
            # And neither did what had been sent.
            sent = [m.document for m in stack.primary.messages.values()]
            assert b"new" * 60 not in sent

    async def test_an_unreadable_descriptor_does_not_undo_a_version(self, stack: Stack):
        """What was read before the upload took the place of a version that
        was stored during it."""
        await stack.put("a", b"old" * 50)
        fr = stack.root.find_file("a")
        held = Held(stack.primary)
        writing = asyncio.create_task(stack.put("a", b"one" * 60))
        await held.started.wait()
        fr.changes += 1  # another upload was faster
        stack.primary.fail.add("get_messages")
        stack.mirror.fail.add("get_messages")
        held.go_on.set()
        with pytest.raises(TechnicalError):
            await writing
        stack.primary.fail.clear()
        stack.mirror.fail.clear()
        assert await stack.read("a") == b"old" * 50

    async def test_versions_that_cannot_be_read_are_not_replaced(self, stack: Stack):
        """No other upload is needed for that: the stores only have to fail
        when the list is read, and to work again when it is written."""
        await stack.put("a", b"old" * 50)
        await asyncio.sleep(0.005)
        fr = stack.root.find_file("a")
        for store in (stack.primary, stack.mirror):
            store.fail.add("get_messages")
        with pytest.raises(TechnicalError, match="cannot be read right now"):
            await stack.put("a", b"new" * 60)
        with pytest.raises(TechnicalError, match="cannot be read right now"):
            await stack.file_api.set_last_modified(fr, datetime.datetime.now())
        for store in (stack.primary, stack.mirror):
            store.fail.clear()
        sent = [m.document for m in stack.primary.messages.values()]
        assert b"new" * 60 not in sent
        await stack.put("a", b"new" * 60)
        fd = await stack.fd_repo.get(fr, True)
        assert [v.size for v in fd.get_versions(sort=True)] == [180, 150]

    async def test_a_copy_that_missed_a_change_is_not_read(self, stack: Stack):
        """The mirror was away for an overwrite, and the primary went away
        next: the old content came back, and the next overwrite made that
        final."""
        stack.mirror_group._strict = False
        await stack.put("a", b"old" * 50)
        worker = ReplicationWorker(stack, stack.queue)  # type: ignore[arg-type]
        assert await worker.process_one("/a")
        await asyncio.sleep(0.005)
        writes = {"edit_message_text", "send_text", "upload"}
        stack.mirror.fail |= writes
        await stack.put("a", b"new" * 60)
        stack.mirror.fail.clear()
        fr = stack.root.find_file("a")
        assert fr.mirrors["dc:9"] < 0
        stack.primary.fail.add("get_messages")
        with pytest.raises(TechnicalError):
            await stack.read("a")
        with pytest.raises(TechnicalError, match="cannot be read right now"):
            await stack.put("a", b"next" * 60)
        stack.primary.fail.clear()
        assert await worker.process_one("/a")
        assert fr.mirrors["dc:9"] > 0
        stack.primary.fail |= {"get_messages", "download_file"}
        assert await stack.read("a") == b"new" * 60

    async def test_an_outdated_copy_is_still_outdated_after_a_restart(
        self, stack: Stack, tmp_path
    ):
        path = str(tmp_path / "uploads.sqlite3")
        journal = UploadJournal(path, None)
        remote = Remote({})
        api = MetaDataApi(remote, push_mode="coalesced", upload_journal=journal)
        await api.init()
        files = FileApi(api, FileDescApi(stack.fd_repo, stack.fc_repo), stack.primary)
        stack.mirror_group._strict = False
        content = FileMessageFromBuffer.new(buffer=b"old" * 50, name="a")
        await files.upload(api.get_root_directory(), content, journal_file_ref=True)
        assert [e.mirrors["dc:9"] > 0 for e in journal.load()] == [True]
        stack.mirror.fail.add("edit_message_text")
        await asyncio.sleep(0.005)
        content = FileMessageFromBuffer.new(buffer=b"new" * 60, name="a")
        await files.upload(api.get_root_directory(), content, journal_file_ref=True)
        entries = UploadJournal(path, None).load()
        assert [e.mirrors["dc:9"] < 0 for e in entries] == [True]
        await api.close()

    async def test_a_new_date_reaches_every_store(self, stack: Stack):
        stack.mirror_group._strict = False
        await stack.put("a", b"x" * 50)
        worker = ReplicationWorker(stack, stack.queue)  # type: ignore[arg-type]
        assert await worker.process_one("/a")
        assert stack.queue.pending("fs") == []  # type: ignore[union-attr]
        fr = stack.root.find_file("a")
        before = fr.changes
        stack.mirror.fail.add("edit_message_text")
        when = datetime.datetime(2020, 1, 2)
        await stack.file_api.set_last_modified(fr, when)
        stack.mirror.fail.clear()
        assert fr.changes == before + 1  # for an upload that began earlier
        assert await worker.process_one("/a")
        assert fr.changes == before + 2
        stack.primary.fail.add("get_messages")
        fd = await stack.fd_repo.get(fr, validate=False)
        assert fd.get_latest_version().updated_at == when

    async def test_an_outdated_copy_is_better_than_none(self, stack: Stack):
        await stack.put("a", b"x" * 50)
        fr = stack.root.find_file("a")
        fr.mirrors = {"dc:9": -fr.mirrors["dc:9"]}
        stack.primary.messages.pop(fr.message_id)
        assert await stack.read("a") == b"x" * 50

    def test_an_outdated_copy_is_not_named_on_github(self):
        """An older version would not recognize the file."""
        segment = gh_directory.file_ref_segment("a", 7, {"dc:9": -3, "tg:2": 4})
        assert gh_directory.parse_ref_segment(segment) == ("a", 7, {"tg:2": 4})
        assert gh_directory.file_ref_segment("a", 7, {"dc:9": -3}) == "a.7"

    async def test_a_descriptor_that_is_gone_can_be_replaced(self, stack: Stack):
        await stack.put("a", b"old" * 50)
        fr = stack.root.find_file("a")
        stack.primary.messages.pop(fr.message_id)
        fr.mirrors = {}
        await stack.put("a", b"new" * 60)
        assert await stack.read("a") == b"new" * 60

    async def test_a_removed_file_does_not_get_a_new_descriptor(self, stack: Stack):
        await stack.put("a", b"x" * 100)
        held = Held(stack.mirror)
        worker = ReplicationWorker(stack, stack.queue)  # type: ignore[arg-type]
        copying = asyncio.create_task(worker.process_one("/a"))
        await held.started.wait()
        await stack.file_api.rm(stack.root.find_file("a"))
        before = [m.text for m in stack.primary.messages.values() if m.text]
        held.go_on.set()
        assert not await copying
        assert [m.text for m in stack.primary.messages.values() if m.text] == before


def test_a_file_that_came_back_is_not_removed(tmp_path):
    """Its removal was recorded before the encryption was turned on."""
    path = str(tmp_path / "removals.sqlite3")
    root = TGFSDirectory.root_dir()
    a = root.create_file_ref("a", 1)
    first = RemovalJournal(path, None)
    first.add(a)
    first.close()
    journal = RemovalJournal(path, NAME_KEY)
    assert not journal.names(a).isdisjoint(journal.load()[1])
    b = root.create_file_ref("b", 1)
    move = journal.begin_move(b, "/", "a")
    journal.finish_move(move, b, a)
    left = journal.load()[1]
    assert journal.names(a).isdisjoint(left) and not journal.names(b).isdisjoint(left)


@pytest.mark.parametrize("newer", [(9, None), (1, "tg:2")])
async def test_a_removal_after_a_replayed_upload_holds(tmp_path, newer):
    """The stores still had the version before it, which came back."""
    paths = str(tmp_path / "uploads.sqlite3"), str(tmp_path / "removals.sqlite3")
    earlier = UploadJournal(paths[0], None)
    ref = TGFSDirectory.root_dir().create_file_ref("a", newer[0])
    ref.store = newer[1]
    earlier.add(ref)
    earlier.close()
    remote = Remote({"a": 1})
    stored = await remote.get()
    stored.dir.find_file("a").store = "tg:3"

    async def get():
        return TGFSMetadata.from_dict(stored.to_dict())

    remote.get = get  # type: ignore[method-assign]
    for expected in ([newer], []):
        remote.metadata = None
        api = MetaDataApi(
            remote,
            push_mode="coalesced",
            upload_journal=UploadJournal(paths[0], None),
            removal_journal=RemovalJournal(paths[1], None),
        )
        await api.init()
        found = api.get_root_directory().find_files()
        assert [(ref.message_id, ref.store) for ref in found] == expected
        for ref in found:
            assert api.defer_removal(ref)
        await api.close()


@pytest.mark.parametrize("store, journaled", [("tg:2", True), ("tg:1", False)])
async def test_another_store_is_another_descriptor(stack, tmp_path, store, journaled):
    """Also with the same number in it."""
    journal = UploadJournal(str(tmp_path / "uploads.sqlite3"), None)
    api = MetaDataApi(Remote({"a": 1}), push_mode="coalesced", upload_journal=journal)
    await api.init()
    files = FileApi(api, FileDescApi(stack.fd_repo, stack.fc_repo), stack.primary)
    fr = api.get_root_directory().find_file("a")
    fd = TGFSFileDesc.empty("a")
    resp = FDRepositoryResp(message_id=1, fd=fd, mirrors={}, store=store)
    await files._sync_file_ref(fr, resp)
    assert [e.store for e in journal.load()] == ([store] if journaled else [])
    await api.close()


def journaled(tmp_path, remote: "Remote") -> MetaDataApi:
    return MetaDataApi(
        remote,
        push_mode="coalesced",
        upload_journal=UploadJournal(str(tmp_path / "uploads.sqlite3"), None),
        removal_journal=RemovalJournal(str(tmp_path / "removals.sqlite3"), None),
    )


async def test_a_file_goes_with_all_that_is_stored_under_its_name(tmp_path):
    """The next one took its place after a restart."""
    api = journaled(tmp_path, Remote({}))
    await api.init()
    root = api.get_root_directory()
    ref = root.create_file_ref("a", 9)
    ref.shadows.append(TGFSFileRef(4, "a", root))
    assert api.defer_removal(ref)
    await api.close()
    again = journaled(tmp_path, Remote({"a": 4}))
    await again.init()
    assert again.get_root_directory().find_files() == []
    await again.close()


async def test_a_file_returns_with_a_folder(stack: Stack, tmp_path):
    """Moved out of ``/x``, and the folder it went to became ``/x``."""
    remote = Remote({})
    remote.push_upload_refs = AsyncMock()  # type: ignore[method-assign]
    api = journaled(tmp_path, remote)
    await api.init()
    root = api.get_root_directory()
    x, y = root.create_dir("x"), root.create_dir("y")
    assert api.stage_upload(x, "a", 1, {}, None)
    files = FileApi(api, FileDescApi(stack.fd_repo, stack.fc_repo), stack.primary)
    await files.move(x.find_file("a"), y)
    journal = RemovalJournal(str(tmp_path / "removals.sqlite3"), None)
    assert not journal.names(TGFSFileRef(1, "a", x)).isdisjoint(journal.load()[1])
    root.children.remove(x)
    last = journal.load()[0]
    await DirectoryApi(api, files, stack.primary).move(y, root, "x")
    # A sync that is under way knows the removals by their number.
    assert journal.load()[0] == last
    here = root.find_dir("x").find_file("a")
    assert journal.names(here).isdisjoint(journal.load()[1])
    await api.close()


async def test_a_removal_wins_from_the_upload_it_interrupted(tmp_path):
    root = TGFSDirectory.root_dir()
    uploads = UploadJournal(str(tmp_path / "uploads.sqlite3"), None)
    removals = RemovalJournal(str(tmp_path / "removals.sqlite3"), None)
    gone, back, b = (
        root.create_file_ref(name, i) for i, name in enumerate(("gone", "back", "b"), 1)
    )
    uploads.add(gone)
    removals.add(gone)
    # Moved back to where it was, but not to the end.
    removals.add(back)
    b.message_id = back.message_id
    removals.begin_move(b, root.absolute_path, "back")
    uploads.add(back)
    uploads.close()
    removals.close()
    api = journaled(tmp_path, Remote({}))
    await api.init()
    assert [ref.name for ref in api.get_root_directory().find_files()] == ["back"]
    await api.close()


async def test_an_upload_during_a_folder_move_that_fails(tmp_path, stack: Stack):
    """After a restart the file was in a folder that never came to be."""
    uploads = UploadJournal(str(tmp_path / "uploads.sqlite3"), None)
    api = MetaDataApi(Remote({}), push_mode="coalesced", upload_journal=uploads)
    await api.init()
    root = api.get_root_directory()
    folder, other = root.create_dir("a"), root.create_dir("c")

    async def move(to, name, moved):
        folder.name = "b"
        api.stage_upload(folder, "f", 1, {}, None)
        folder.name = "a"
        moved("/b", "/a")
        raise TechnicalError("no")

    folder.move_to_async = move  # type: ignore
    directories = DirectoryApi(api, stack.file_api, stack.primary)
    api.stage_upload(other, "g", 2, {}, None)
    with pytest.raises(TechnicalError):
        await directories.move(folder, root, "b")
    assert {(e.parent, e.name) for e in uploads.load()} == {("/a", "f"), ("/c", "g")}
    await api.close()


async def test_an_upload_is_removed_before_it_reached_the_metadata(tmp_path):
    """That needs the metadata store no more than either of the two."""

    class Away(Remote):
        def __init__(self) -> None:
            super().__init__({})
            self.pushed: list = []
            self.answer = asyncio.Event()

        async def push_upload_refs(self, refs, *, full=False):
            self.pushed.append([ref.name for ref in refs])
            await self.answer.wait()

        async def push_full(self):
            raise TechnicalError("away")

    remote = Away()
    uploads = UploadJournal(str(tmp_path / "uploads.sqlite3"), None)
    removals = RemovalJournal(str(tmp_path / "removals.sqlite3"), None)
    api = MetaDataApi(
        remote, push_mode="coalesced", upload_journal=uploads, removal_journal=removals
    )
    await api.init()
    root = api.get_root_directory()
    first = api.stage_upload(root, "first", 1, {}, None)
    assert first is not None
    async with asyncio.timeout(5):
        while not remote.pushed:
            await asyncio.sleep(0.01)
    # On its way to the store right now.
    assert api.defer_removal(first)
    assert uploads.load() == [] and len(removals.load()[1]) == 1
    # Takes over the number of the entry; the answer is not about this one.
    assert api.stage_upload(root, "second", 2, {}, None) is not None
    remote.answer.set()
    remote.answer = asyncio.Event()
    async with asyncio.timeout(5):
        while len(remote.pushed) < 2:
            await asyncio.sleep(0.01)
    assert remote.pushed == [["first"], ["second"]]
    assert [entry.name for entry in uploads.load()] == ["second"]
    await api.close()


def test_the_queue_follows_what_is_renamed():
    queue = ReplicationQueue(None)
    queue.enqueue_many("fs", ["/a/x", "/a/b/y", "/ab", "/z"])
    queue.moved("fs", "/a", "/c")
    queue.moved("fs", "/z", "/c/z")
    assert {i.path for i in queue.pending("fs")} == {"/c/x", "/c/b/y", "/ab", "/c/z"}


async def test_a_descriptor_only_a_mirror_holds_is_a_gap(stack: Stack):
    """The primary refused the descriptor but has the content: nobody noticed
    that the file could not be read while the mirror is down."""
    group = stack.mirror_group
    assert group.missing_fd_stores("dc:9", {}) == ["tg:1"]
    assert group.missing_fd_stores("dc:9", {"tg:1": 4}) == []
    assert group.missing_fd_stores(None, {"dc:9": 4}) == []
    stack.primary.fail.add("send_text")
    await stack.put("a", b"x" * 100)
    stack.primary.fail.clear()
    worker = ReplicationWorker(stack, stack.queue)  # type: ignore[arg-type]
    while stack.queue.pending("fs"):  # type: ignore[union-attr]
        assert await worker.process_one("/a")
    fr = stack.root.find_file("a")
    assert fr.store == "tg:1" and fr.mirrors.keys() == {"dc:9"}


class Remote(IMetaDataRepository):
    """A metadata store that still has the tree from before the changes."""

    def __init__(self, names) -> None:
        super().__init__()
        self.names = names

    supports_upload_journal = True  # type: ignore[assignment]

    async def get(self):
        root = TGFSDirectory.root_dir()
        for name, message_id in self.names.items():
            root.create_file_ref(name, message_id)
        return TGFSMetadata(root)

    async def push(self) -> None:
        pass

    async def push_full(self) -> None:
        raise ConnectionError("not reached before the crash")

    async def push_upload_refs(self, refs, *, full=False) -> None:
        raise ConnectionError("not reached before the crash")


class Whole(Remote):
    """Keeps the document it was last given, unless it is away."""

    def __init__(self, document: dict | None = None) -> None:
        super().__init__({})
        self.away = False
        self.document = document or TGFSMetadata(TGFSDirectory.root_dir()).to_dict()

    async def init(self) -> None:
        if self.away:
            raise TechnicalError("away")
        await super().init()

    async def get(self):
        return TGFSMetadata.from_dict(self.document)

    async def push(self) -> None:
        if self.away:
            raise TechnicalError("away")
        assert self.metadata is not None
        self.document = self.metadata.to_dict()

    async def push_full(self) -> None:
        await self.push()


class TestFoldersWithoutTheStore:
    @pytest.fixture
    def start(self, tmp_path, stack: Stack):
        async def start(remote, key=NAME_KEY):
            copy = TreeCopy(str(tmp_path / "trees" / "x.json"), key)
            api = MetaDataApi(
                remote, push_mode="coalesced", push_window=0, tree_copy=copy
            )
            await api.init()
            return api, DirectoryApi(api, stack.file_api, stack.primary)

        return start

    @staticmethod
    def names(api: MetaDataApi) -> list[str]:
        return sorted(d.name for d in api.get_root_directory().find_dirs())

    @pytest.mark.parametrize("still_away", [True, False])
    async def test_they_survive_a_crash(self, start, tmp_path, still_away):
        remote = Whole()
        api, dirs = await start(remote)
        kept = await dirs.create("kept", api.get_root_directory())
        path = tmp_path / "trees" / "x.json"
        assert not path.exists()  # the store has it
        remote.away = True
        await dirs.create("new", api.get_root_directory())
        await dirs.move(kept, api.get_root_directory(), "moved")
        assert b"moved" not in path.read_bytes()  # encrypted
        assert path.stat().st_mode & 0o077 == 0

        after = Whole(remote.document)
        after.away = still_away
        again, _ = await start(after)
        assert self.names(again) == ["moved", "new"]
        after.away = False
        await again.push()
        assert self.names((await start(Whole(after.document)))[0]) == ["moved", "new"]
        assert not path.exists()
        for each in (api, again):
            await each.close()

    async def test_the_heal_catches_up(self, start, tmp_path):
        remote = Whole()
        api, dirs = await start(remote)
        remote.away = True
        async with api.batch():
            for name in "abc":
                await dirs.create(name, api.get_root_directory())
        assert (tmp_path / "trees" / "x.json").exists()
        await api.heal()
        remote.away = False
        await api.heal()
        async with asyncio.timeout(5):
            while (tmp_path / "trees" / "x.json").exists():
                await asyncio.sleep(0.01)
        assert [d["name"] for d in remote.document["dir"]["children"]] == [*"abc"]
        await api.close()

    async def test_an_older_write_does_not_drop_a_newer_copy(
        self, start, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(metadata_module, "FOLDER_PUSH_PATIENCE", 0.05)
        path = tmp_path / "trees" / "x.json"
        answers: asyncio.Queue[None] = asyncio.Queue()

        class Slow(Whole):
            writes = 0

            async def push(self) -> None:
                assert self.metadata is not None
                document = self.metadata.to_dict()
                self.writes += 1
                await answers.get()
                self.document = document

        remote = Slow()
        api, dirs = await start(remote)
        root = api.get_root_directory()
        # No answer in time is no answer: it has to be on the disk.
        await dirs.create("first", root)
        assert path.exists()
        await dirs.create("second", root)

        def stored() -> list[str]:
            return [d["name"] for d in remote.document["dir"]["children"]]

        async with asyncio.timeout(5):
            answers.put_nowait(None)
            while remote.writes < 2:
                await asyncio.sleep(0)
            assert stored() == ["first"] and path.exists()
            copy = TreeCopy(str(path), NAME_KEY).load()
            assert copy is not None and len(copy.dir.find_dirs()) == 2
            while path.exists():
                answers.put_nowait(None)
                await asyncio.sleep(0.01)
        assert stored() == ["first", "second"]
        await api.close()

    async def test_a_copy_waits_for_the_primary_itself(self, tmp_path, stack: Stack):
        """The primary got an older tree and only the other store the change:
        within a minute the next start goes by the primary."""
        go_on, begun = asyncio.Event(), asyncio.Event()

        class Slow(Whole):
            async def push(self) -> None:
                assert self.metadata is not None
                document = self.metadata.to_dict()
                begun.set()
                await go_on.wait()
                self.document = document

        primary, other = Slow(), Whole()
        layer = ReplicatedMetadataRepository(
            [
                MetadataStore("primary", primary, primary=True),
                MetadataStore("other", other),
            ]
        )
        path = tmp_path / "x.json"
        api = MetaDataApi(
            layer,
            push_mode="coalesced",
            push_window=0,
            tree_copy=TreeCopy(str(path), None),
        )
        await api.init()
        layer._stale.add("primary")  # as after starting from the other one
        await begun.wait()
        dirs = DirectoryApi(api, stack.file_api, stack.primary)
        await dirs.create("new", api.get_root_directory())
        assert path.exists()
        go_on.set()
        async with asyncio.timeout(5):
            assert layer._initial_push is not None
            await layer._initial_push
            assert not layer.behind
            assert primary.document["dir"]["children"] == []
            async with api._MetaDataApi__storing():  # type: ignore[attr-defined]
                pass  # what the other store alone was written with
            assert path.exists()
            await api.push()
        assert [d["name"] for d in primary.document["dir"]["children"]] == ["new"]
        assert not path.exists()
        await api.close()

    async def test_a_heal_without_a_write_keeps_the_copy(self, start, tmp_path):
        remote = Whole()
        api, dirs = await start(remote)
        remote.away = True
        await dirs.create("a", api.get_root_directory())
        after = Whole(remote.document)
        after.away = True
        again, _ = await start(after)
        await again.heal()
        assert (tmp_path / "trees" / "x.json").exists()
        for each in (api, again):
            await each.close()

    async def test_a_client_that_leaves_does_not_mix_up_the_copies(
        self, start, tmp_path, monkeypatch
    ):
        remote = Whole()
        api, dirs = await start(remote)
        remote.away = True
        write, go_on = TreeCopy.write, threading.Event()

        def slow(copy, document):
            go_on.wait(5)
            write(copy, document)

        monkeypatch.setattr(TreeCopy, "write", slow)
        root = api.get_root_directory()
        leaving = asyncio.create_task(dirs.create("first", root))
        await asyncio.sleep(0.1)
        leaving.cancel()
        with pytest.raises(asyncio.CancelledError):
            await leaving
        monkeypatch.setattr(TreeCopy, "write", write)
        second = asyncio.create_task(dirs.create("second", root))
        await asyncio.sleep(0.1)
        go_on.set()
        await second
        copy = TreeCopy(str(tmp_path / "trees" / "x.json"), NAME_KEY).load()
        assert copy is not None
        assert [d.name for d in copy.dir.find_dirs()] == ["first", "second"]
        await api.close()

    async def test_a_copy_includes_what_leaves_the_journal(self, start, tmp_path):
        """The store took an upload while it still missed a folder. After a
        restart the older copy went before it, without the file."""

        class Partial(Whole):
            behind = True  # type: ignore[assignment]

            async def push_upload_refs(self, refs, *, full=False) -> None:
                pass

        remote = Partial()
        api, dirs = await start(remote)
        api._MetaDataApi__uploads = journal = UploadJournal(  # type: ignore
            str(tmp_path / "uploads.sqlite3"), None
        )
        folder = await dirs.create("d", api.get_root_directory())
        assert api.stage_upload(folder, "f", 1, {}, None)
        async with asyncio.timeout(5):
            while journal.load():
                await asyncio.sleep(0.01)
        again, _ = await start(Whole())
        found = again.get_root_directory().find_dir("d").find_files()
        assert [ref.name for ref in found] == ["f"]
        for each in (api, again):
            await each.close()

    async def test_another_server_took_over(self, start, tmp_path):
        remote = Whole()
        api, dirs = await start(remote)
        remote.away = True
        await dirs.create("old", api.get_root_directory())
        await api.close()
        root = TGFSDirectory.root_dir()
        root.create_dir("theirs")
        later = time.time() + 2 * COPY_TRUST
        again, _ = await start(Whole(TGFSMetadata(root, revision=later).to_dict()))
        assert self.names(again) == ["theirs"]
        assert [p.name for p in (tmp_path / "trees").iterdir()] == ["x.unused"]
        await again.close()

    async def test_a_full_disk_is_an_error(self, start, monkeypatch):
        remote = Whole()
        api, dirs = await start(remote)
        remote.away = True
        monkeypatch.setattr(TreeCopy, "write", Mock(side_effect=OSError("full")))
        with pytest.raises(OSError, match="full"):
            await dirs.create("a", api.get_root_directory())
        await api.close()


class TestAfterACrash:
    @pytest.fixture
    async def started(self, tmp_path, mocker):
        apis = []

        async def start(uploads=True, **names):
            api = MetaDataApi(
                Remote(names),
                push_mode="coalesced",
                push_window=0,
                removal_journal=RemovalJournal(str(tmp_path / "r"), None, "tg:1"),
                upload_journal=(
                    UploadJournal(str(tmp_path / "u"), None) if uploads else None
                ),
            )
            await api.init()
            apis.append(api)
            store = mocker.AsyncMock(deletes_on_remove=True, key="tg:1")
            files = FileApi(api, mocker.AsyncMock(), store)
            mocker.patch.object(
                files, "collect_deletable_message_ids", return_value=([1], {})
            )
            return api, files, DirectoryApi(api, files, store)

        yield start
        for api in apis:
            await api.close()

    @staticmethod
    def names(api) -> dict:
        return {f.name: f.message_id for f in api.get_root_directory().find_files()}

    async def test_a_removed_file_stays_away(self, started):
        """Its removal waited for the next change to be committed, without
        any trace of it on the disk."""
        api, files, _ = await started(a=1, b=2)
        await files.rm(api.get_root_directory().find_file("a"))
        assert self.names((await started(a=1, b=2))[0]) == {"b": 2}

    async def test_also_when_its_descriptor_had_moved(self, started):
        api, files, _ = await started(a=1)
        fr = api.get_root_directory().find_file("a")
        fr.repoint(12_000_000_000_000, {}, "dc:9")
        await files.rm(fr)
        assert self.names((await started(a=1))[0]) == {}
        # A tree store records the new descriptor without its store.
        assert self.names((await started(a=12_000_000_000_000))[0]) == {}
        assert self.names((await started(a=77))[0]) == {"a": 77}

    async def test_a_renamed_file_has_one_name(self, started):
        api, files, _ = await started(a=1)
        root = api.get_root_directory()
        root.file_refs_persist_on_create = True  # a tree store
        await files.move(root.find_file("a"), root, "b")
        assert self.names((await started(a=1, b=1))[0]) == {"b": 1}

    async def test_a_file_that_was_being_renamed_has_one_name(self, started):
        """Both were there, for the same content: emptying the one emptied
        the other."""
        for stored, left in (
            ({"a": 1, "b": 1}, {"b": 1}),  # the new name had been stored
            ({"a": 2}, {"a": 2}),
        ):
            api, files, _ = await started(uploads=False, a=stored["a"])
            root = api.get_root_directory()
            stopped, end = asyncio.Event(), asyncio.Event()

            async def crash(*_):
                stopped.set()
                await end.wait()
                raise TechnicalError("the end of the crashed server")

            root.relocate_file_ref_async = crash
            moving = asyncio.create_task(files.move(root.find_file("a"), root, "b"))
            await stopped.wait()
            assert self.names((await started(uploads=False, **stored))[0]) == left
            # Settled for good, not only until the next start.
            assert self.names((await started(uploads=False, **stored))[0]) == left
            end.set()
            with pytest.raises(TechnicalError):
                await moving

    async def test_a_document_that_was_not_written_keeps_the_old_name(self, started):
        """The old name was journaled as removed before the new one was
        stored anywhere: after a crash the file had none."""
        api, files, _ = await started(uploads=False, a=1)
        root = api.get_root_directory()

        async def crash(**_):
            assert self.names((await started(uploads=False, a=1))[0]) == {"a": 1}
            raise TechnicalError("no store took it")

        push, api.push = api.push, crash
        moved = await files.move(root.find_file("a"), root, "b")
        assert self.names((await started(uploads=False, a=1))[0]) == {"a": 1}
        # Removed under the new name, it does not come back under the old.
        api.push = push
        moved = await files.move(moved, root, "c")
        await files.rm(moved)
        assert self.names((await started(uploads=False, a=1))[0]) == {}

    @pytest.mark.parametrize("tree_store", [True, False])
    async def test_a_file_renamed_there_and_back_is_there(self, started, tree_store):
        """It was journaled as removed under the name it has again."""
        api, files, _ = await started(uploads=False, a=1)
        root = api.get_root_directory()
        root.file_refs_persist_on_create = tree_store

        async def crash(**_):
            raise TechnicalError("no store took it")

        push, api.push = api.push, api.push if tree_store else crash
        moved = await files.move(root.find_file("a"), root, "b")
        back = await files.move(moved, root, "a")
        assert self.names((await started(uploads=False, a=1))[0]) == {"a": 1}
        api.push = push
        await files.rm(back)
        assert self.names((await started(uploads=False, a=1, b=1))[0]) == {}

    async def test_a_rename_does_not_wait_for_a_silent_store(self, started):
        """It failed after a while, and the file had both names."""
        api, files, _ = await started(a=1)
        root = api.get_root_directory()
        root.file_refs_persist_on_create = True

        async def silent(*_):
            raise AssertionError("asked the metadata store")

        root.create_file_ref_async = silent
        answer, asked = asyncio.Event(), asyncio.Event()

        async def push():
            asked.set()
            await answer.wait()

        api._MetaDataApi__metadata_repo.push = push
        await asyncio.wait_for(files.move(root.find_file("a"), root, "b"), 2)
        await asyncio.wait_for(asked.wait(), 2)
        answer.set()
        assert self.names(api) == {"b": 1}
        # Neither name depends on what the store got to hear.
        for stored in ({"a": 1}, {"a": 1, "b": 1}, {"b": 1}):
            assert self.names((await started(**stored))[0]) == {"b": 1}
        with pytest.raises(FileOrDirectoryAlreadyExists):
            await files.move(root.create_file_ref("c", 3), root, "b")

    async def test_renames_follow_each_other_without_the_stores(self, started):
        """The second one waited until the first had been committed."""
        api, files, _ = await started(a=1)
        root = api.get_root_directory()
        fr = root.find_file("a")
        for name in ("b", "c", "a", "d"):
            fr = await asyncio.wait_for(files.move(fr, root, name), 2)
            for stored in ({"a": 1}, {"a": 1, "b": 1}, {name: 1}):
                assert self.names((await started(**stored))[0]) == {name: 1}

    async def test_an_older_file_gets_the_name_of_a_removed_one(self, started):
        """Both were stored under that name after a crash. The newer one won,
        was found to be removed, and the name was gone altogether."""
        ghc = GithubConfig(gh=Mock(), repo_name="o/r", repo=Mock(), commit="main")
        repo = GithubRepoMetadataRepository.__new__(GithubRepoMetadataRepository)
        repo._ghc = ghc
        api, files, _ = await started(a=9, b=1)
        root = api.get_root_directory()
        await files.rm(root.find_file("a"))
        await files.move(root.find_file("b"), root, "a")
        for order in ((1, 9), (9, 1)):
            again, _, _ = await started(uploads=False)
            tree = GithubDirectory(ghc, "root", None)
            for message_id in order:
                repo._attach_loaded_ref(tree, "a", message_id, {"dc:9": 5})
            assert self.names(Mock(get_root_directory=lambda: tree)) == {"a": 9}

            async def get(tree=tree):
                # As when this store stands in for the primary.
                return repo.export_for_primary(TGFSMetadata(tree))

            again._MetaDataApi__metadata_repo.get = get
            await again.init()
            assert self.names(again) == {"a": 1}
            assert again.get_root_directory().find_file("a").mirrors == {"dc:9": 5}

    async def test_a_name_that_moved_on_is_not_removed(self, started):
        api, files, _ = await started(a=1)
        root = api.get_root_directory()
        fr = root.find_file("a")
        await files.move(fr, root, "b")
        with pytest.raises(FileOrDirectoryDoesNotExist):
            await files.rm(fr)
        assert self.names(api) == {"b": 1}

    async def test_of_two_renames_at_once_one_happens(self, started):
        """The second left its new name behind although it failed."""
        api, files, _ = await started(a=1)
        root = api.get_root_directory()
        fr = root.find_file("a")
        done = await asyncio.gather(
            *(files.move(fr, root, name) for name in "bc"), return_exceptions=True
        )
        assert self.names(api) == {"b": 1}
        assert isinstance(done[1], FileOrDirectoryDoesNotExist)
        assert self.names((await started(a=1))[0]) == {"b": 1}

    async def test_a_return_that_failed_leaves_one_name(self, started):
        """The removal of the name it could not return to was forgotten."""
        api, files, _ = await started(uploads=False, a=1)
        root = api.get_root_directory()
        root.file_refs_persist_on_create = True
        moved = await files.move(root.find_file("a"), root, "b")
        root.create_file_ref("a", 2)
        with pytest.raises(FileOrDirectoryAlreadyExists):
            await files.move(moved, root, "a")
        assert self.names((await started(uploads=False, a=1, b=1))[0]) == {"b": 1}
        await files.rm(moved)
        assert self.names((await started(uploads=False, a=1, b=1))[0]) == {}

    def test_a_checkpoint_is_not_given_out_twice(self, tmp_path):
        """A sync that was under way took a later removal for its own."""
        root = TGFSDirectory.root_dir()
        journal = RemovalJournal(str(tmp_path / "r"), None, "tg:1")
        a, b, other = (
            root.create_file_ref(n, i) for n, i in (("a", 1), ("b", 1), ("o", 3))
        )
        syncing = journal.add(a)
        journal.finish_move(journal.begin_move(b, "", "a"), b, a)
        assert journal.add(other) > syncing
        journal.clear_through(syncing)
        left = journal.load()[1]
        assert {journal.fingerprint(b), journal.fingerprint(other)} <= left
        assert journal.fingerprint(a) not in left

    async def test_renaming_a_file_to_its_own_name_keeps_it(self, started):
        api, files, _ = await started(a=1)
        root = api.get_root_directory()
        fr = root.find_file("a")
        assert await files.move(fr, root, "a") is fr
        assert self.names((await started(a=1))[0]) == {"a": 1}

    async def test_the_files_of_a_removed_folder_stay_away(self, started):
        api, _, dirs = await started()
        folder = api.get_root_directory().create_dir("d")
        folder.create_file_ref("x", 5)

        async def refused():
            raise ConnectionError("GitHub is down")

        folder.delete_async = refused
        await dirs.rm_dangerously(folder)
        assert api.get_root_directory().find_dirs() == []

    async def test_an_overwritten_file_keeps_its_new_content(self, started, mocker):
        api, files, _ = await started(a=1)
        fr = api.get_root_directory().find_file("a")
        await files._sync_file_ref(fr, Mock(message_id=9, mirrors={}, store="tg:1"))
        assert self.names((await started(a=1))[0]) == {"a": 9}


class TestGithubFolders:
    @pytest.fixture
    def ghc(self, monkeypatch):
        monkeypatch.setattr(gh_directory, "PUT_RETRY_DELAY", 0)
        repo = Mock()
        repo.get_git_tree.return_value = Mock(
            tree=[Mock(path="a/x.1", type="blob", sha="s", mode="100644")],
            truncated=False,
        )
        return GithubConfig(gh=Mock(), repo_name="o/r", repo=repo, commit="main")

    @pytest.mark.parametrize("change", ["move", "delete"])
    async def test_a_change_leaves_the_event_loop_alone(self, ghc, change):
        """Every transfer stood still until GitHub had answered."""
        root = GithubDirectory(ghc, "root", None)
        folder = root.create_dir_skip_github_ops("a")
        threads, answers = [], [GithubException(422, "not a fast forward"), None]

        def edit(_sha):
            threads.append(threading.current_thread())
            if (answer := answers.pop(0)) is not None:
                raise answer

        ghc.repo.get_git_ref.return_value.edit = edit
        ghc.pending_drops.add("a/gone.2")
        if change == "move":
            await folder.move_to_async(root, "b")
            assert [d.name for d in root.find_dirs()] == ["b"]
            # It would come back under the new name.
            assert ghc.pending_drops == {"b/gone.2"}
        else:
            await folder.delete_async()
            assert root.find_dirs() == []
        assert len(threads) == 2 and threading.main_thread() not in threads

    async def test_a_move_leaves_removed_files_behind(self, ghc, monkeypatch):
        """Their journal has the old path, so nothing would find them."""
        paths = ["x.1", "x.2", "gone.3", "now.4", ".gitkeep", "sub/gone.5", ".other"]
        paths += ["removed/.gitkeep", "removed/.vulquantafsstats.json", "removed/y.8"]
        paths += [f"{gh_directory.stored_path_name(NAME_KEY, 'secret')}.9", "plain.10"]
        paths += ["mid/low/removed/z.11", "mid/low/removed/.gitkeep"]
        ghc.name_key = NAME_KEY
        ghc.repo.get_git_tree.return_value.tree = [
            Mock(path=f"a/{path}", type="blob", sha="s", mode="100644")
            for path in paths
        ]
        root = GithubDirectory(ghc, "root", None)
        folder = root.create_dir_skip_github_ops("a")
        # Folders keep the kind of name they were made with.
        plain = property(lambda directory: directory.name)
        monkeypatch.setattr(GithubDirectory, "_storage_name", plain)
        folder.create_dir_skip_github_ops("sub")
        # Without a placeholder of its own: there was something in it.
        folder.create_dir_skip_github_ops("mid").create_dir_skip_github_ops("low")
        folder.attach_file_ref("x", 2)
        folder.attach_file_ref("secret", 9)
        folder.attach_file_ref("plain", 10)
        # Has another descriptor, which GitHub does not know yet.
        folder.attach_file_ref("now", 4).former.add((4, None))
        folder.find_file("now").message_id = 6
        written: list = []
        monkeypatch.setattr(
            gh_directory,
            "commit_tree_overlay",
            lambda repo, branch, overlay, message: written.extend(
                element._identity for element in overlay
            ),
        )
        await folder.move_to_async(root, "b")
        gone = {e["path"] for e in written if e.get("sha", 1) is None}
        assert gone == {f"a/{path}" for path in paths}
        there = {e["path"] for e in written if e.get("sha", 1) is not None}
        made = ["sub/.gitkeep", "mid/.gitkeep", "mid/low/.gitkeep"]
        stay = {"x.1", "gone.3", "sub/gone.5"}
        expected = {p for p in paths if p not in stay and "removed" not in p}
        assert there == {f"b/{path}" for path in (*expected, *made)}

    @pytest.mark.parametrize("trouble", ["refused", "silent", "busy"])
    async def test_folders_go_on_without_the_repository(
        self, ghc, monkeypatch, trouble
    ):
        monkeypatch.setattr(gh_directory, "FOLDER_PATIENCE", 0.05)
        ghc.local_folders = True
        answer = threading.Event()
        if trouble == "refused":
            ghc.repo.get_git_ref.side_effect = GithubException(503, "no")
            ghc.repo.create_file.side_effect = GithubException(401, "expired")
        else:
            ghc.repo.create_file.side_effect = lambda **_: answer.wait(5)
        if trouble == "busy":
            await ghc.lock.acquire()
        repo = GithubRepoMetadataRepository.__new__(GithubRepoMetadataRepository)
        repo._ghc = ghc
        root = GithubDirectory(ghc, "root", None)
        repo.metadata = TGFSMetadata(root)
        a = await root.acreate_dir("a")
        assert repo.behind
        b = await a.acreate_dir("b")
        await b.move_to_async(root, "c")
        await a.delete_empty_async()
        assert [d.name for d in root.find_dirs()] == ["c"]
        # Nothing that builds on the repository as it should be.
        assert not await repo.store_replication_backup(b"x")
        answer.set()
        if trouble == "busy":
            ghc.lock.release()
        paths: list = []

        def write(found):
            paths.append(found)
            if len(paths) == 1:
                ghc.unsynced += 1  # another change came meanwhile

        repo._full_sync_writer = lambda: write  # type: ignore[method-assign]
        await repo.push()
        assert repo.behind
        await repo.heal()
        assert not repo.behind and paths == [{"c/.gitkeep"}] * 2

    @pytest.mark.parametrize("change", ["move", "delete"])
    async def test_a_failed_change_changes_nothing(self, ghc, change):
        root = GithubDirectory(ghc, "root", None)
        folder = root.create_dir_skip_github_ops("a")
        ghc.repo.get_git_ref.side_effect = GithubException(403, "no")
        with pytest.raises(GithubException):
            await (
                folder.move_to_async(root, "b")
                if change == "move"
                else folder.delete_async()
            )
        assert [d.name for d in root.find_dirs()] == ["a"]

    async def test_a_folder_in_a_huge_repository_is_listed_by_itself(self, ghc):
        """Only the part GitHub had room for was moved."""
        whole = Mock(tree=[], truncated=True)
        level = Mock(tree=[Mock(path="a", type="tree", sha="sub")], truncated=False)
        inside = Mock(
            tree=[Mock(path="x.1", type="blob", sha="s", mode="100644")],
            truncated=False,
        )
        ghc.repo.get_git_tree.side_effect = [whole, level, inside]
        folder = GithubDirectory(ghc, "root", None).create_dir_skip_github_ops("a")
        assert folder._subtree_blobs("a") == [("a/x.1", "100644", "s")]

    async def test_a_full_sync_waits_for_a_folder_that_is_being_made(self, ghc):
        """Its placeholder was stored before the sync and unknown to it."""
        repo = GithubRepoMetadataRepository.__new__(GithubRepoMetadataRepository)
        repo._ghc = ghc
        root = GithubDirectory(ghc, "root", None)
        repo.metadata = TGFSMetadata(root)
        paths: list = []
        repo._full_sync_writer = lambda: paths.append  # type: ignore[method-assign]
        await asyncio.gather(root.acreate_dir("new"), repo.push_full())
        assert paths == [{"new/.gitkeep"}]

    async def test_a_failed_move_leaves_other_removals_alone(self, ghc):
        """One left from an earlier folder of that name became the removal of
        a file that is still there."""
        root = GithubDirectory(ghc, "root", None)
        folder = root.create_dir_skip_github_ops("a")
        ghc.pending_drops.add("b/x.1")
        ghc.repo.get_git_ref.side_effect = GithubException(403, "no")
        with pytest.raises(GithubException):
            await folder.move_to_async(root, "b")
        assert ghc.pending_drops == {"b/x.1"}

        ghc.repo.get_git_ref.side_effect = None
        ghc.pending_drops.update({"a/x.1", "c/x.1"})
        await folder.delete_async()
        assert ghc.pending_drops == {"b/x.1", "c/x.1"}

    async def test_a_name_that_is_gone_is_not_stored(self, ghc):
        """Its upload was on the way to GitHub when the file was renamed."""
        repo = GithubRepoMetadataRepository.__new__(GithubRepoMetadataRepository)
        repo._ghc = ghc
        root = GithubDirectory(ghc, "root", None)
        repo.metadata = TGFSMetadata(root)
        refs = [root.attach_file_ref(name, i) for i, name in enumerate("ab", 1)]
        written: list = []
        repo._write_upload_refs = lambda refs: written.extend(refs)  # type: ignore
        async with ghc.lock:
            pushing = asyncio.create_task(repo.push_upload_refs(refs))
            await asyncio.sleep(0.01)
            root.unlink_file_ref(refs[0])
        await pushing
        assert written == [("b.2", "b")]

    async def test_an_upload_to_the_new_name_stays(self):
        root = TGFSDirectory.root_dir()
        fr = root.create_file_ref("a", 1)
        fr.mirrors = {"dc:9": 5}
        create = root.create_file_ref_async

        async def slow(name, message_id):
            made = await create(name, message_id)
            made.repoint(2, {"dc:9": 6}, "tg:1")
            return made

        root.create_file_ref_async = slow  # type: ignore[method-assign]
        moved = await root.relocate_file_ref_async(fr, root, "b")
        assert (moved.message_id, moved.mirrors) == (2, {"dc:9": 6})

        async def copied(name, message_id):
            made = await create(name, message_id)
            made.changes += 1  # by the background copy
            made.repoint(message_id, {"dc:9": 7}, None)
            return made

        root.create_file_ref_async = copied  # type: ignore[method-assign]
        again = await root.relocate_file_ref_async(moved, root, "c")
        assert again.mirrors == {"dc:9": 7}

        async def dated(name, message_id):
            made = await create(name, message_id)
            made.changes += 1  # and no store knows it but the first
            return made

        root.create_file_ref_async = dated  # type: ignore[method-assign]
        last = await root.relocate_file_ref_async(again, root, "d")
        assert last.mirrors == {"dc:9": -7}

    def test_a_read_does_not_count_as_a_change(self):
        fr = TGFSDirectory.root_dir().create_file_ref("a", 1)
        fr.store = "dc:9"  # as recognized from the id
        assert not fr.complete_with(1, {"tg:2": 5}, "tg:1")
        assert fr.complete_with(1, {"tg:2": 5}, "dc:9")
        assert fr.mirrors == {"tg:2": 5}

    @pytest.mark.parametrize("copy", [True, False])
    async def test_an_overwrite_of_a_name_that_is_being_stored(
        self, stack: Stack, copy: bool
    ):
        await stack.put("a", b"old" * 50)
        create = stack.root.create_file_ref_async

        async def slow(name, message_id):
            made = await create(name, message_id)
            await asyncio.sleep(0.005)
            # Its descriptor was deleted by hand, so it gets another one.
            stack.primary.messages.pop(message_id)
            made.mirrors = {}
            await stack.put(name, b"new" * 60)
            return made

        stack.root.create_file_ref_async = slow  # type: ignore[method-assign]
        if copy:
            await stack.file_api.copy(stack.root, stack.root.find_file("a"), "b")
        else:
            await stack.put("b", b"old" * 50)
        assert await stack.read("b") == b"new" * 60

    async def test_a_refused_date_changes_nothing(self, stack: Stack):
        await stack.put("a", b"old" * 50)
        await asyncio.sleep(0.005)
        await stack.put("a", b"new" * 60)
        fr = stack.root.find_file("a")
        before = fr.changes
        with pytest.raises(ValueError):
            await stack.file_api.set_last_modified(fr, datetime.datetime(1999, 1, 1))
        assert fr.changes == before

    async def test_a_copy_for_a_removed_folder_is_not_recorded(self, stack: Stack):
        """The folder still lists its files when it is itself gone."""
        folder = stack.root.create_dir("d").create_dir("e")
        await stack.put("f", b"x" * 100, under=folder)
        fr = folder.find_file("f")
        held = Held(stack.mirror)
        report = BackfillReport()
        copying = asyncio.create_task(
            backfill_file(stack, fr, False, report)  # type: ignore[arg-type]
        )
        await held.started.wait()
        stack.root.children.clear()
        held.go_on.set()
        with pytest.raises(TechnicalError, match="removed or renamed"):
            await copying

    async def test_a_descriptor_copy_lost_by_the_copying_is_reported(
        self, stack: Stack
    ):
        """It had its copy before, missed the change that the copying made
        and was called complete: unreadable while the first store is down."""
        stack.mirror_group._strict = False
        await stack.put("a", b"x" * 100)
        fr = stack.root.find_file("a")
        await backfill_file(stack, fr, False, BackfillReport())  # type: ignore[arg-type]
        version = (await stack.fd_repo.get(fr)).get_latest_version()
        for copy in version.replicas[stack.mirror.key].message_ids:
            stack.mirror.messages.pop(copy)
        assert fr.mirrors[stack.mirror.key] > 0
        stack.mirror.fail.add("edit_message_text")
        report = BackfillReport()
        await backfill_file(stack, fr, True, report)  # type: ignore[arg-type]
        assert fr.mirrors[stack.mirror.key] < 0
        assert ["could not refresh the descriptor" in f for f in report.failures] == [
            True
        ]

        stack.mirror.fail.clear()
        report = BackfillReport()
        await backfill_file(stack, fr, False, report)  # type: ignore[arg-type]
        assert report.failures == [] and report.fds_mirrored == 1
        assert fr.mirrors[stack.mirror.key] > 0

    async def test_a_name_that_is_used_again_is_not_dropped(self, ghc):
        root = GithubDirectory(ghc, "root", None)
        ghc.pending_drops.update({"x.1", "x.2"})
        ghc.repo.create_file.side_effect = GithubException(403, "no")
        with pytest.raises(GithubException):
            await root.create_file_ref_async("x", 1)
        assert ghc.pending_drops == {"x.1", "x.2"}
        ghc.repo.create_file.side_effect = None
        await root.create_file_ref_async("x", 1)
        assert ghc.pending_drops == {"x.2"}

    async def test_a_folder_that_went_away_meanwhile_is_not_moved(self, ghc):
        root = GithubDirectory(ghc, "root", None)
        above = root.create_dir_skip_github_ops("a")
        folder = above.create_dir_skip_github_ops("b")
        async with ghc.lock:
            moving = asyncio.create_task(folder.move_to_async(root, "c"))
            await asyncio.sleep(0.01)
            above.detach()
        with pytest.raises(FileOrDirectoryDoesNotExist):
            await moving
        assert root.find_dirs() == []

    async def test_already_there_is_said_once_it_is(self, ghc):
        """Parallel SFTP transfers into a new folder all make it. Those that
        were told that it exists could not find it yet, and failed."""
        root = GithubDirectory(ghc, "root", None)
        api = DirectoryApi(Mock(spec=MetaDataApi), Mock(spec=FileApi), Mock())
        answer = threading.Event()
        ghc.repo.create_file.side_effect = lambda **_: answer.wait(5)
        first = asyncio.create_task(api.create("new", root))
        await asyncio.sleep(0.02)
        second = asyncio.create_task(api.create("new", root))
        await asyncio.sleep(0.02)
        assert not second.done()
        answer.set()
        await first
        with pytest.raises(FileOrDirectoryAlreadyExists):
            await second
        assert [d.name for d in root.find_dirs()] == ["new"]

    async def test_no_folder_is_made_in_one_that_is_going_away(self, ghc):
        root = GithubDirectory(ghc, "root", None)
        folder = root.create_dir_skip_github_ops("a")
        answer = threading.Event()
        ghc.repo.get_git_ref.side_effect = lambda _: answer.wait(5) and Mock()
        going = asyncio.create_task(folder.delete_async())
        await asyncio.sleep(0.02)
        assert ghc.lock.locked()
        making = asyncio.create_task(folder.acreate_dir("x"))
        await asyncio.sleep(0.02)
        answer.set()
        await going
        with pytest.raises(FileOrDirectoryDoesNotExist):
            await making
        ghc.repo.create_file.assert_not_called()

    async def test_the_queue_hears_of_a_move_and_of_its_failure(self, ghc):
        """A worker that looked for the old path meanwhile dropped it."""
        root = GithubDirectory(ghc, "root", None)
        folder = root.create_dir_skip_github_ops("a")
        heard: list = []
        ghc.repo.get_git_ref.side_effect = GithubException(403, "no")

        fr = folder.attach_file_ref("x", 1)

        def moved(old, new):
            heard.append((old, new, [d.name for d in root.find_dirs()]))
            if new == "/b":
                fr.repoint(2, {}, None)

        with pytest.raises(GithubException):
            await folder.move_to_async(root, "b", moved)
        assert heard == [("/a", "/b", ["b"]), ("/b", "/a", ["a"])]
        # The reference that has to be replaced is still in the old folder.
        assert [u.committed_path for u in ghc.pending_ref_updates] == ["a/x.1"]
