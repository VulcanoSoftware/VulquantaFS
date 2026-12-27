import asyncio
import datetime
import os.path
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any, AsyncIterator

from vulquantafs.errors import FileOrDirectoryDoesNotExist, InvalidPath
from vulquantafs.reqres import (
    FileMessageEmpty,
    FileMessageFromBuffer,
    FileMessageFromPath,
    FileMessageFromStream,
    UploadableFileMessage,
)
from vulquantafs.tasks import create_upload_task
from vulquantafs.utils import activity, memlimit

from .client import Client
from .model import TGFSDirectory, TGFSFileDesc, TGFSFileRef


class Ops:
    def __init__(self, client: Client):
        self._client = client

    @staticmethod
    def _validate_path(path: str) -> None:
        if path[-1] == "/" or path[0] != "/":
            raise InvalidPath(path)

    def cd(self, path: str) -> TGFSDirectory:
        current_dir = self._client.dir_api.root

        for part in path.split("/"):
            if part == "..":
                current_dir = current_dir.parent
            elif part == "." or not part:
                continue
            else:
                current_dir = current_dir.find_dir(part)

        return current_dir

    def stat_file(self, path: str) -> TGFSFileRef:
        self._validate_path(path)

        dirname, basename = os.path.dirname(path), os.path.basename(path)
        d = self.cd(dirname)

        # cannot find a subdirectory with the given name, so assume it's a file_content
        return self._client.dir_api.get_fr(d, basename)

    async def desc(self, path: str) -> TGFSFileDesc:
        file_ref = self.stat_file(path)
        return await self._client.file_api.desc(file_ref)

    async def cp_dir(self, path_from: str, path_to: str) -> TGFSDirectory:
        """Recursively copy a directory into a new, independent one.

        Every file below it is copied with ``FileApi.copy``, which does not
        move any content: the whole subtree costs API calls, not bandwidth.
        """
        self._validate_path(path_from)

        dirname_from, basename_from = os.path.dirname(path_from), os.path.basename(
            path_from
        )

        d = self.cd(dirname_from)
        dir_to_copy = d.find_dir(basename_from)

        dirname_to, basename_to = os.path.dirname(path_to), os.path.basename(path_to)
        d2 = self.cd(dirname_to)

        if dir_to_copy.is_ancestor_of(d2):
            raise InvalidPath(f"{path_from} cannot be copied into itself")

        async with self._metadata_batch():
            return await self._copy_dir_into(
                dir_to_copy, d2, basename_to or basename_from
            )

    def _metadata_batch(self) -> AbstractAsyncContextManager[None]:
        """Collapse the metadata writes of a bulk operation into one."""
        metadata_api = self._client.metadata_api
        return metadata_api.batch() if metadata_api else nullcontext()

    async def _copy_dir_into(
        self, dir_to_copy: TGFSDirectory, under: TGFSDirectory, name: str
    ) -> TGFSDirectory:
        copied = await self._client.dir_api.create(name, under)
        for fr in dir_to_copy.find_files():
            await self._client.file_api.copy(copied, fr)
        for child in dir_to_copy.find_dirs():
            await self._copy_dir_into(child, copied, child.name)
        return copied

    async def cp_file(self, path_from: str, path_to: str) -> TGFSFileRef:
        self._validate_path(path_from)

        dirname_from, basename_from = os.path.dirname(path_from), os.path.basename(
            path_from
        )

        d = self.cd(dirname_from)
        file_to_copy = d.find_file(basename_from)

        dirname_to, basename_to = os.path.dirname(path_to), os.path.basename(path_to)
        d2 = self.cd(dirname_to)

        return await self._client.file_api.copy(
            d2, file_to_copy, basename_to or basename_from
        )

    async def mkdir(self, path: str, parents: bool) -> TGFSDirectory:
        self._validate_path(path)
        dirname, basename = os.path.dirname(path), os.path.basename(path)

        d = self.cd(dirname)

        if parents:
            # Create all parent directories if they do not exist
            for part in filter(lambda x: x, dirname.split("/")):
                try:
                    d = d.find_dir(part)
                except FileOrDirectoryDoesNotExist:
                    # If the directory does not exist, create it
                    d = await self._client.dir_api.create(part, d)
        return await self._client.dir_api.create(basename, d)

    async def ensure_dir(self, path: str) -> TGFSDirectory:
        """:meth:`mkdir` that accepts a directory which is there already or
        is just being created by somebody else."""
        self._validate_path(path)
        dirname, basename = os.path.dirname(path), os.path.basename(path)
        return await self._client.dir_api.ensure(basename, self.cd(dirname))

    async def set_last_modified(
        self, path: str, when: datetime.datetime
    ) -> TGFSFileDesc:
        self._validate_path(path)
        return await self._client.file_api.set_last_modified(self.stat_file(path), when)

    async def touch(
        self,
        path: str,
        defer_file_ref: bool = False,
        journal_file_ref: bool = False,
    ) -> None:
        self._validate_path(path)
        dirname, basename = os.path.dirname(path), os.path.basename(path)

        d = self.cd(dirname)

        try:
            d.find_file(basename)
        except FileOrDirectoryDoesNotExist:
            await self._client.file_api.upload(
                d,
                FileMessageEmpty.new(name=basename),
                defer_file_ref=defer_file_ref,
                journal_file_ref=journal_file_ref,
            )

    async def truncate(self, path: str) -> None:
        """Make ``path`` an empty file, as a new version of what is there."""
        self._validate_path(path)
        dirname, basename = os.path.dirname(path), os.path.basename(path)
        await self._client.file_api.upload(
            self.cd(dirname),
            FileMessageEmpty.new(name=basename),
            journal_file_ref=True,
        )

    async def mv_dir(self, path_from: str, path_to: str) -> TGFSDirectory:
        self._validate_path(path_from)

        dirname_from, basename_from = os.path.dirname(path_from), os.path.basename(
            path_from
        )
        dir_to_move = self.cd(dirname_from).find_dir(basename_from)

        dirname_to, basename_to = os.path.dirname(path_to), os.path.basename(path_to)
        d2 = self.cd(dirname_to)

        return await self._client.dir_api.move(
            dir_to_move, d2, basename_to or basename_from
        )

    async def mv_file(self, path_from: str, path_to: str) -> TGFSFileRef:
        self._validate_path(path_from)

        dirname_from, basename_from = os.path.dirname(path_from), os.path.basename(
            path_from
        )
        file_to_move = self.cd(dirname_from).find_file(basename_from)

        dirname_to, basename_to = os.path.dirname(path_to), os.path.basename(path_to)
        d2 = self.cd(dirname_to)

        return await self._client.file_api.move(
            file_to_move, d2, basename_to or basename_from
        )

    async def rm_dir(self, path: str, recursive: bool) -> TGFSDirectory:
        self._validate_path(path)
        dirname, basename = os.path.dirname(path), os.path.basename(path)

        d = self.cd(dirname)
        dir_to_remove = d.find_dir(basename)

        if recursive:
            await self._client.dir_api.rm_dangerously(dir_to_remove)
        else:
            await self._client.dir_api.rm_empty(dir_to_remove)

        return dir_to_remove

    async def rm_file(self, path: str, defer_metadata: bool = False) -> TGFSFileRef:
        self._validate_path(path)
        dirname, basename = os.path.dirname(path), os.path.basename(path)

        d = self.cd(dirname)
        file_to_remove = d.find_file(basename)

        if defer_metadata:
            await self._client.file_api.rm(file_to_remove, defer_metadata=True)
        else:
            await self._client.file_api.rm(file_to_remove)

        return file_to_remove

    async def _upload(
        self,
        dirname: str,
        file_msg: UploadableFileMessage,
        journal_file_ref: bool = False,
    ) -> TGFSFileDesc:
        # A new upload is the memory-hungry step a configured budget defers.
        await memlimit.admit(f"upload of {dirname}/{file_msg.name}")
        size = file_msg.get_size()
        task_tracker = await create_upload_task(
            f"/{self._client.name}{dirname}/{file_msg.name}",
            size if size >= 0 else None,
        )

        file_msg.task_tracker = task_tracker
        try:
            async with activity.track("upload"):
                return await self._upload_tracked(
                    dirname, file_msg, journal_file_ref, task_tracker
                )
        except asyncio.CancelledError:
            # A cancelled upload is over: never leave it "in progress".
            await task_tracker.mark_failed("cancelled")
            raise

    async def _upload_tracked(
        self,
        dirname: str,
        file_msg: UploadableFileMessage,
        journal_file_ref: bool,
        task_tracker: Any,
    ) -> TGFSFileDesc:
        try:
            if journal_file_ref:
                res = await self._client.file_api.upload(
                    self.cd(dirname), file_msg, journal_file_ref=True
                )
            else:
                res = await self._client.file_api.upload(self.cd(dirname), file_msg)
            await task_tracker.mark_completed()
            return res
        except Exception as ex:
            await task_tracker.mark_failed(str(ex))
            raise ex

    async def upload_from_local(self, local: str, remote: str) -> TGFSFileDesc:
        if not os.path.exists(local) or not os.path.isfile(local):
            raise FileOrDirectoryDoesNotExist(local)

        self._validate_path(remote)
        dirname, basename = os.path.dirname(remote), os.path.basename(remote)

        return await self._upload(
            dirname,
            FileMessageFromPath.new(
                path=local,
                name=basename,
            ),
        )

    async def upload_from_bytes(self, data: bytes, remote: str) -> TGFSFileDesc:
        self._validate_path(remote)
        dirname, basename = os.path.dirname(remote), os.path.basename(remote)

        return await self._upload(
            dirname,
            FileMessageFromBuffer.new(
                buffer=data,
                name=basename,
            ),
        )

    async def upload_from_stream(
        self,
        stream: AsyncIterator[bytes],
        size: int,
        remote: str,
        *,
        journal_file_ref: bool = False,
    ) -> TGFSFileDesc:
        """Upload ``stream`` as ``remote``.

        ``size`` may be ``-1`` when the length is unknown -- a live SFTP
        write, say. Stores that must know it up front fall back on their
        own; the stores that stream (Telegram, Discord) take the bytes as
        they come and the real size is recorded once the stream ends.
        """
        self._validate_path(remote)
        dirname, basename = os.path.dirname(remote), os.path.basename(remote)

        return await self._upload(
            dirname,
            FileMessageFromStream.new(
                name=basename,
                stream=stream,
                size=size,
            ),
            journal_file_ref=journal_file_ref,
        )

    async def download(
        self,
        path: str,
        begin: int,
        end: int,
        as_name: str,
    ) -> AsyncIterator[bytes]:
        self._validate_path(path)
        dirname, basename = os.path.dirname(path), os.path.basename(path)

        d = self.cd(dirname)
        file_ref = d.find_file(basename)

        if not file_ref:
            raise FileOrDirectoryDoesNotExist(path)

        return await self._client.file_api.retrieve(
            file_ref,
            begin,
            end,
            as_name,
        )
