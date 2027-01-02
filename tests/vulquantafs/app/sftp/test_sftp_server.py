import asyncio
import datetime
from typing import cast

import asyncssh
import pytest
from vulquantafs.app.sftp.handles import WriteHandle
from vulquantafs.app.sftp.server import USER_INFO_KEY, TGFSSFTPServer
from vulquantafs.auth.user import AdminUser, ReadonlyUser
from vulquantafs.config import SFTPConfig
from vulquantafs.core import Client
from vulquantafs.core.api import FileDescApi, FileStatApi
from vulquantafs.core.model import (
    FileStat,
    TGFSDirectory,
    TGFSFileDesc,
    TGFSFileVersion,
)
from vulquantafs.errors import TechnicalError
from vulquantafs.utils.time import ts
from tests.vulquantafs.app.sftp.mocked_stats import MockedDescApi, mocked_stats

CREATED_AT = datetime.datetime(2024, 1, 1, 12, 0, 0)
UPDATED_AT = datetime.datetime(2024, 6, 1, 12, 0, 0)
FILE_SIZE = 1234


def build_tree() -> TGFSDirectory:
    """root/ with a 'sub' directory and a 'note.txt' file next to it."""
    root = TGFSDirectory.root_dir()
    root.create_dir("sub")
    root.create_file_ref("note.txt", fd_message_id=100)
    return root


def build_file_desc(name: str) -> TGFSFileDesc:
    fd = TGFSFileDesc(name=name, created_at=CREATED_AT)
    fd.add_version(
        TGFSFileVersion(
            id="v1", updated_at=UPDATED_AT, _size=FILE_SIZE, message_ids=[1]
        )
    )
    return fd


def build_client(mocker, name: str) -> Client:
    root = build_tree()

    client = mocker.Mock(spec=Client)
    client.name = name
    client.dir_api = mocker.Mock()
    client.dir_api.root = root
    client.dir_api.get_fr = mocker.Mock(
        side_effect=lambda directory, file_name: directory.find_file(file_name)
    )
    client.dir_api.create = mocker.AsyncMock(
        side_effect=lambda n, under: under.create_dir(n)
    )
    client.dir_api.rm_empty = mocker.AsyncMock()
    client.dir_api.rm_dangerously = mocker.AsyncMock()
    client.dir_api.move = mocker.AsyncMock()

    client.file_api = mocker.Mock()
    client.file_api.desc = mocker.AsyncMock(
        side_effect=lambda fr: build_file_desc(fr.name)
    )
    client.file_api.rm = mocker.AsyncMock()
    client.file_api.move = mocker.AsyncMock()
    client.file_api.upload = mocker.AsyncMock()

    client.fc_repo = mocker.Mock()
    client.fc_repo.content_length = mocker.AsyncMock(return_value=FILE_SIZE)
    client.file_api.stats = mocked_stats(client)
    return client


def build_server(mocker, user=None, clients=None) -> TGFSSFTPServer:
    async def wait_closed():
        await asyncio.Event().wait()

    chan = mocker.Mock()
    chan.wait_closed = mocker.AsyncMock(side_effect=wait_closed)
    chan.is_closing = mocker.Mock(return_value=False)
    chan.get_extra_info = mocker.Mock(
        side_effect=lambda key, default=None: (
            user if key == USER_INFO_KEY else default
        )
    )
    config = mocker.Mock()
    config.vulquantafs.sftp.upload_buffer_size_bytes = 1024
    config.vulquantafs.sftp.upload_buffer_dir = None
    config.vulquantafs.sftp.fast_readdir_min_files = (
        SFTPConfig.DEFAULT_FAST_READDIR_MIN_FILES
    )

    if clients is None:
        clients = {"notes": build_client(mocker, "notes")}
    return TGFSSFTPServer(chan, clients, config)


def names(entries) -> list:
    return [entry.filename.decode() for entry in entries]


async def collect(async_iterator) -> list:
    return [entry async for entry in async_iterator]


@pytest.fixture
def admin(mocker):
    return build_server(mocker, AdminUser("admin"))


@pytest.fixture
def viewer(mocker):
    return build_server(mocker, ReadonlyUser("viewer"))


class TestRealpath:
    def test_normalizes_without_touching_the_backend(self, admin):
        assert admin.realpath(b"/notes/./sub/../note.txt") == b"/notes/note.txt"

    def test_clamps_escapes_at_the_root(self, admin):
        assert admin.realpath(b"/../..") == b"/"


class TestScandir:
    async def test_root_lists_the_configured_clients(self, mocker):
        clients = {
            "notes": build_client(mocker, "notes"),
            "media": build_client(mocker, "media"),
        }
        server = build_server(mocker, AdminUser("admin"), clients)

        entries = await collect(server.scandir(b"/"))

        assert names(entries) == [".", "..", "notes", "media"]

    async def test_client_root_lists_its_children(self, admin):
        entries = await collect(admin.scandir(b"/notes"))

        assert names(entries) == [".", "..", "sub", "note.txt"]

    async def test_file_entries_carry_their_size(self, admin):
        entries = await collect(admin.scandir(b"/notes"))
        note = next(e for e in entries if e.filename == b"note.txt")

        assert note.attrs.size == FILE_SIZE

    async def test_fast_listing_keeps_stored_stats_and_omits_unknown_ones(
        self, admin, mocker
    ):
        admin._config.vulquantafs.sftp.fast_readdir_min_files = 2
        client = admin._clients["notes"]
        root = client.dir_api.root
        known = root.find_file("note.txt")
        root.create_file_ref("cold.txt", fd_message_id=101)

        async def load_stats(directory):
            assert directory is root
            known.stat = FileStat(FILE_SIZE, ts(CREATED_AT), ts(UPDATED_AT))
            return True

        metadata = mocker.Mock(load_stats=mocker.AsyncMock(side_effect=load_stats))
        client.file_api.stats = FileStatApi(
            cast(FileDescApi, MockedDescApi(client)),
            metadata_api=metadata,
            persist=True,
        )

        entries = {
            entry.filename: entry.attrs async for entry in admin.scandir(b"/notes")
        }

        metadata.load_stats.assert_awaited_once_with(root)
        client.file_api.desc.assert_not_called()
        assert entries[b"note.txt"].size == FILE_SIZE
        assert entries[b"note.txt"].mtime == int(UPDATED_AT.timestamp())
        assert entries[b"cold.txt"].size is None
        assert entries[b"cold.txt"].mtime is None
        attrs = await admin.stat(b"/notes/cold.txt")
        assert attrs.size == FILE_SIZE
        assert attrs.mtime == int(UPDATED_AT.timestamp())
        await client.file_api.stats.close()

    async def test_disabling_fast_listing_keeps_exact_attributes(self, admin):
        admin._config.vulquantafs.sftp.fast_readdir_min_files = 0
        entries = await collect(admin.scandir(b"/notes"))
        assert (
            next(e for e in entries if e.filename == b"note.txt").attrs.size
            == FILE_SIZE
        )

    async def test_unknown_client_is_reported_as_missing(self, admin):
        with pytest.raises(asyncssh.SFTPNoSuchFile):
            await collect(admin.scandir(b"/nope"))

    async def test_unknown_directory_is_reported_as_missing(self, admin):
        with pytest.raises(asyncssh.SFTPNoSuchFile):
            await collect(admin.scandir(b"/notes/nope"))

    async def test_unreadable_descriptor_does_not_break_the_listing(
        self, admin, mocker
    ):
        client = admin._clients["notes"]
        client.file_api.desc = mocker.AsyncMock(side_effect=RuntimeError("boom"))

        entries = await collect(admin.scandir(b"/notes"))

        assert names(entries) == [".", "..", "sub", "note.txt"]
        # Left out: zero would make a client that compares sizes send it again.
        assert next(e for e in entries if e.filename == b"note.txt").attrs.size is None


class TestStat:
    async def test_root(self, admin):
        attrs = await admin.stat(b"/")

        assert attrs.permissions is not None
        assert attrs.size == 0

    async def test_directory(self, admin):
        attrs = await admin.stat(b"/notes/sub")

        assert attrs.size == 0

    async def test_file(self, admin):
        attrs = await admin.stat(b"/notes/note.txt")

        assert attrs.size == FILE_SIZE
        assert attrs.mtime == int(UPDATED_AT.timestamp())

    async def test_missing_file(self, admin):
        with pytest.raises(asyncssh.SFTPNoSuchFile):
            await admin.stat(b"/notes/nope.txt")

    async def test_lstat_matches_stat(self, admin):
        # There are no symlinks in this filesystem, so the two must agree.
        lstat, stat = (
            await admin.lstat(b"/notes/note.txt"),
            await admin.stat(b"/notes/note.txt"),
        )

        assert (lstat.size, lstat.permissions, lstat.mtime) == (
            stat.size,
            stat.permissions,
            stat.mtime,
        )


class TestReadWrite:
    async def test_open_for_read_returns_a_sized_handle(self, admin):
        handle = await admin.open(b"/notes/note.txt", 0x01, asyncssh.SFTPAttrs())

        assert await admin.fstat(handle) is not None
        assert handle.size == FILE_SIZE

    async def test_open_for_read_refuses_an_unreadable_descriptor(self, admin, mocker):
        """A descriptor that could not be read fails the open.

        Letting the open through handed the client a handle of size zero:
        every read answered EOF and the transfer ended as a successful
        download of an empty file, which is how a store outage filled a
        whole queue with empty files.
        """
        client = admin._clients["notes"]
        client.file_api.ensure_readable = mocker.Mock(
            side_effect=TechnicalError("broken.txt has no readable version")
        )

        with pytest.raises(asyncssh.SFTPFailure, match="no readable version"):
            await admin.open(b"/notes/note.txt", 0x01, asyncssh.SFTPAttrs())

        client.file_api.ensure_readable.assert_called_once()

    async def test_open_missing_file_for_read(self, admin):
        with pytest.raises(asyncssh.SFTPNoSuchFile):
            await admin.open(b"/notes/nope.txt", 0x01, asyncssh.SFTPAttrs())

    async def test_open_a_directory_is_refused(self, admin):
        with pytest.raises(asyncssh.SFTPFailure):
            await admin.open(b"/notes/sub", 0x01, asyncssh.SFTPAttrs())

    async def test_open_for_write_does_not_create_a_file(self, admin):
        handle = await admin.open(
            b"/notes/new.txt", 0x02 | 0x08 | 0x10, asyncssh.SFTPAttrs()
        )

        assert handle.path == "/new.txt"
        admin._clients["notes"].file_api.upload.assert_not_awaited()

    async def test_open_for_write_rejects_a_missing_parent(self, admin):
        with pytest.raises(asyncssh.SFTPNoSuchFile):
            await admin.open(
                b"/notes/missing/new.txt", 0x02 | 0x08, asyncssh.SFTPAttrs()
            )

    async def test_exclusive_open_of_an_existing_file_fails(self, admin):
        with pytest.raises(asyncssh.SFTPFailure):
            await admin.open(
                b"/notes/note.txt", 0x02 | 0x08 | 0x20, asyncssh.SFTPAttrs()
            )

    async def test_write_without_create_flag_needs_the_file_to_exist(self, admin):
        with pytest.raises(asyncssh.SFTPNoSuchFile):
            await admin.open(b"/notes/nope.txt", 0x02, asyncssh.SFTPAttrs())

    async def test_append_is_unsupported(self, admin):
        with pytest.raises(asyncssh.SFTPOpUnsupported):
            await admin.open(b"/notes/note.txt", 0x02 | 0x04, asyncssh.SFTPAttrs())

    async def test_reading_a_write_handle_is_refused(self, admin):
        handle = await admin.open(b"/notes/new.txt", 0x02 | 0x08, asyncssh.SFTPAttrs())

        with pytest.raises(asyncssh.SFTPFailure):
            await admin.read(handle, 0, 10)

    async def test_writing_a_read_handle_is_refused(self, admin):
        handle = await admin.open(b"/notes/note.txt", 0x01, asyncssh.SFTPAttrs())

        with pytest.raises(asyncssh.SFTPFailure):
            await admin.write(handle, 0, b"nope")


class TestMutations:
    async def test_mkdir(self, admin):
        await admin.mkdir(b"/notes/fresh", asyncssh.SFTPAttrs())

        admin._clients["notes"].dir_api.create.assert_awaited()

    async def test_mkdir_at_the_root_is_refused(self, admin):
        with pytest.raises(asyncssh.SFTPPermissionDenied):
            await admin.mkdir(b"/fresh", asyncssh.SFTPAttrs())

    async def test_rmdir(self, admin):
        await admin.rmdir(b"/notes/sub")

        admin._clients["notes"].dir_api.rm_empty.assert_awaited()

    async def test_rmdir_of_a_client_root_is_refused(self, admin):
        with pytest.raises(asyncssh.SFTPPermissionDenied):
            await admin.rmdir(b"/notes")

    async def test_remove(self, admin):
        await admin.remove(b"/notes/note.txt")

        admin._clients["notes"].file_api.rm.assert_awaited()

    async def test_remove_missing_file(self, admin):
        with pytest.raises(asyncssh.SFTPNoSuchFile):
            await admin.remove(b"/notes/nope.txt")

    async def test_rename_file(self, admin):
        await admin.rename(b"/notes/note.txt", b"/notes/renamed.txt")

        admin._clients["notes"].file_api.move.assert_awaited()

    async def test_rename_directory(self, admin):
        await admin.rename(b"/notes/sub", b"/notes/other")

        admin._clients["notes"].dir_api.move.assert_awaited()

    async def test_posix_rename_behaves_like_rename(self, admin):
        await admin.posix_rename(b"/notes/note.txt", b"/notes/renamed.txt")

        admin._clients["notes"].file_api.move.assert_awaited()

    async def test_rename_across_clients_is_unsupported(self, mocker):
        clients = {
            "notes": build_client(mocker, "notes"),
            "media": build_client(mocker, "media"),
        }
        server = build_server(mocker, AdminUser("admin"), clients)

        with pytest.raises(asyncssh.SFTPOpUnsupported):
            await server.rename(b"/notes/note.txt", b"/media/note.txt")


class TestReadonlyUser:
    async def test_may_list(self, viewer):
        assert names(await collect(viewer.scandir(b"/notes"))) == [
            ".",
            "..",
            "sub",
            "note.txt",
        ]

    async def test_may_read(self, viewer):
        assert await viewer.open(b"/notes/note.txt", 0x01, asyncssh.SFTPAttrs())

    async def test_sees_no_write_permission_bits(self, viewer):
        attrs = await viewer.stat(b"/notes/note.txt")

        assert attrs.permissions is not None
        assert attrs.permissions & 0o222 == 0

    async def test_may_not_open_for_write(self, viewer):
        with pytest.raises(asyncssh.SFTPPermissionDenied):
            await viewer.open(b"/notes/new.txt", 0x02 | 0x08, asyncssh.SFTPAttrs())

    async def test_may_not_mkdir(self, viewer):
        with pytest.raises(asyncssh.SFTPPermissionDenied):
            await viewer.mkdir(b"/notes/fresh", asyncssh.SFTPAttrs())

    async def test_may_not_remove(self, viewer):
        with pytest.raises(asyncssh.SFTPPermissionDenied):
            await viewer.remove(b"/notes/note.txt")

    async def test_may_not_rmdir(self, viewer):
        with pytest.raises(asyncssh.SFTPPermissionDenied):
            await viewer.rmdir(b"/notes/sub")

    async def test_may_not_rename(self, viewer):
        with pytest.raises(asyncssh.SFTPPermissionDenied):
            await viewer.rename(b"/notes/note.txt", b"/notes/other.txt")

    async def test_may_not_setstat(self, viewer):
        with pytest.raises(asyncssh.SFTPPermissionDenied):
            await viewer.setstat(b"/notes/note.txt", asyncssh.SFTPAttrs())

    async def test_lsetstat_is_checked_like_setstat(self, viewer, admin, tmp_path):
        # asyncssh's own version works on the disk of the server.
        outside = tmp_path / "outside"
        outside.write_text("x")
        before = outside.stat()
        attrs = asyncssh.SFTPAttrs(
            uid=before.st_uid, gid=before.st_gid, atime=1, mtime=1
        )

        with pytest.raises(asyncssh.SFTPPermissionDenied):
            await viewer.lsetstat(str(outside).encode(), attrs)
        await admin.lsetstat(str(outside).encode(), attrs)

        assert outside.stat().st_mtime == before.st_mtime

    def test_nothing_reaches_the_disk_of_the_server(self, admin):
        # Operations asyncssh may add later end here instead of on the disk.
        with pytest.raises(asyncssh.SFTPOpUnsupported):
            admin.map_path(b"/etc/passwd")
        # Every operation that exists is replaced, except what is harmless.
        inherited = {
            name
            for name, value in vars(asyncssh.SFTPServer).items()
            if callable(value)
            and not name.startswith("_")
            and name not in vars(TGFSSFTPServer)
        }
        assert inherited <= {
            "convert_attrs",
            "format_user",
            "format_group",
            "format_longname",
            "reverse_map_path",
            "lock",
            "unlock",
        }


class TestSize:
    async def test_fsetstat_accepts_the_size_the_file_will_have(self, admin, mocker):
        handle = mocker.Mock(spec=WriteHandle, size=0)
        handle.size_when_closed = mocker.AsyncMock(return_value=8)
        await admin.fsetstat(handle, asyncssh.SFTPAttrs(size=8))
        await admin.fsetstat(handle, asyncssh.SFTPAttrs())
        for size in (0, 7):
            with pytest.raises(asyncssh.SFTPOpUnsupported):
                await admin.fsetstat(handle, asyncssh.SFTPAttrs(size=size))

    async def test_setstat_empties_a_file(self, admin, mocker):
        truncate = mocker.patch("vulquantafs.core.ops.Ops.truncate")

        await admin.setstat(b"/notes/note.txt", asyncssh.SFTPAttrs(size=FILE_SIZE))
        truncate.assert_not_called()
        await admin.setstat(b"/notes/note.txt", asyncssh.SFTPAttrs(size=0))

        truncate.assert_awaited_once_with("/note.txt")

    async def test_another_size_is_refused_not_ignored(self, admin):
        with pytest.raises(asyncssh.SFTPOpUnsupported):
            await admin.setstat(b"/notes/note.txt", asyncssh.SFTPAttrs(size=7))

    async def test_fsync_does_not_fail_an_upload(self, admin):
        handle = await admin.open(b"/notes/new.txt", 0x02 | 0x08, asyncssh.SFTPAttrs())
        assert admin.fsync(handle) is None


class TestUnsupportedOperations:
    def test_readlink(self, admin):
        with pytest.raises(asyncssh.SFTPOpUnsupported):
            admin.readlink(b"/notes/note.txt")

    def test_symlink(self, admin):
        with pytest.raises(asyncssh.SFTPOpUnsupported):
            admin.symlink(b"/notes/note.txt", b"/notes/link.txt")

    def test_link(self, admin):
        with pytest.raises(asyncssh.SFTPOpUnsupported):
            admin.link(b"/notes/note.txt", b"/notes/link.txt")

    def test_statvfs_reports_a_roomy_volume(self, admin):
        attrs = admin.statvfs(b"/")

        assert attrs.bavail > 0
        assert attrs.namemax == 255


class TestClose:
    async def test_a_close_on_a_live_session_commits_the_upload(self, admin, mocker):
        handle = await admin.open(b"/notes/new.txt", 0x02 | 0x08, asyncssh.SFTPAttrs())
        close = mocker.spy(handle, "close")
        abort = mocker.spy(handle, "abort")

        await admin.close(handle)

        close.assert_called_once()
        abort.assert_not_called()

    async def test_a_close_while_the_session_ends_aborts_the_upload(
        self, admin, mocker
    ):
        # asyncssh closes the open handles itself when the connection drops,
        # before exit(): that must not commit a truncated file.
        handle = await admin.open(b"/notes/new.txt", 0x02 | 0x08, asyncssh.SFTPAttrs())
        await handle.write(0, b"partial")
        close = mocker.spy(handle, "close")
        abort = mocker.spy(handle, "abort")
        admin._channel.is_closing.return_value = True

        await admin.close(handle)

        abort.assert_called_once()
        close.assert_not_called()
        assert admin._handles == []

    async def test_a_read_handle_still_closes_while_the_session_ends(self, admin):
        handle = await admin.open(b"/notes/note.txt", 0x01, asyncssh.SFTPAttrs())
        admin._channel.is_closing.return_value = True

        await admin.close(handle)

        assert admin._handles == []


class TestErrorLogging:
    def test_one_traceback_for_an_error_shared_by_many_requests(self, caplog):
        from vulquantafs.app.sftp.server import _to_sftp_error
        from vulquantafs.errors import TechnicalError

        error = TechnicalError("upload stopped")
        with caplog.at_level("DEBUG", logger="vulquantafs.app.sftp.server"):
            for _ in range(50):
                result = _to_sftp_error(error)
                assert isinstance(result, asyncssh.SFTPFailure)

        tracebacks = [r for r in caplog.records if r.levelname == "ERROR"]
        assert len(tracebacks) == 1

    def test_a_closed_handle_is_not_an_unexpected_error(self, caplog):
        from vulquantafs.app.sftp.handles import HandleClosedError
        from vulquantafs.app.sftp.server import _to_sftp_error

        with caplog.at_level("DEBUG", logger="vulquantafs.app.sftp.server"):
            result = _to_sftp_error(HandleClosedError("write on a closed handle"))

        assert isinstance(result, asyncssh.SFTPFailure)
        assert not [r for r in caplog.records if r.levelname == "ERROR"]


class TestExit:
    async def test_aborts_unfinished_uploads(self, admin, mocker):
        handle = await admin.open(b"/notes/new.txt", 0x02 | 0x08, asyncssh.SFTPAttrs())
        await handle.write(0, b"partial")
        abort = mocker.spy(handle, "abort")

        await admin.exit()

        abort.assert_called_once()

    async def test_closes_open_reads(self, admin):
        handle = await admin.open(b"/notes/note.txt", 0x01, asyncssh.SFTPAttrs())

        await admin.exit()

        assert admin._handles == []
        assert handle is not None
