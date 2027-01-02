import asyncio
import datetime
import os.path
from typing import AsyncIterator, Optional

from asgidav.resource import Resource as _Resource
from asgidav.resource import ResourceProperties
from vulquantafs.app.fs_cache import gfc
from vulquantafs.app.utils import check_same_client, strip_webdav_prefix
from vulquantafs.core import Client, Ops
from vulquantafs.core.model import TGFSFileDesc, TGFSFileRef
from vulquantafs.errors import TechnicalError
from vulquantafs.reqres import FileContent
from vulquantafs.utils.trickle import trickled


async def store_upload(
    ops: Ops, path: str, content: AsyncIterator[bytes], size: Optional[int]
) -> None:
    """Store a PUT body the way an SFTP upload is stored.

    The stores get it as a stream of unknown length even when ``size`` is
    known. For a known length they buffer up to a hundred megabytes, which
    is fine for a background copy; a client would wait in silence for all
    of it to be sent on after its last byte, and give up.
    """

    async with trickled(content) as chunks:

        async def checked() -> AsyncIterator[bytes]:
            received = 0
            async for chunk in chunks:
                received += len(chunk)
                yield chunk
            if size is not None and received != size:
                raise TechnicalError(
                    f"The upload of {path} ended after {received} of {size} bytes"
                )

        await ops.upload_from_stream(checked(), -1, path, journal_file_ref=True)


class Resource(_Resource):
    def __init__(self, path: str, client: Client):
        super().__init__(f"/{client.name}{path}")

        self.__relative_path = path
        self.__client = client
        self.__fs_cache = gfc[client.name]
        self.__ops = Ops(client)

        if not (fr := self.__ops.stat_file(path)):
            raise TechnicalError(f"Resource {path} does not exist")

        self.__fr: TGFSFileRef = fr
        self.__fd_value: Optional[TGFSFileDesc] = None
        self.__lock = asyncio.Lock()

    async def __fd(self) -> TGFSFileDesc:
        async with self.__lock:
            if self.__fd_value is None:
                self.__fd_value = await self.__ops.desc(self.__relative_path)
        return self.__fd_value

    async def creation_date(self) -> int:
        return int((await self.__fd()).created_at.timestamp())

    async def last_modified(self) -> int:
        return int((await self.__fd()).get_latest_version().updated_at_timestamp)

    async def content_length(self):
        fv = (await self.__fd()).get_latest_version()
        # Ask the file-content repository for the logical size. The default
        # implementation returns ``fv.size`` (the on-wire byte count); the
        # encryption decorator returns the plaintext size instead, so WebDAV
        # clients see the size they will actually receive.
        return await self.__client.fc_repo.content_length(fv)

    async def content_type(self):
        return "application/octet-stream"

    async def display_name(self) -> str:
        return self.__fr.name

    async def get_properties(self) -> ResourceProperties:
        # A listing asks this of every file in the folder. It goes through
        # the stat API, which can skip the content check or answer from
        # the metadata (``listing`` in the config); GET and HEAD keep
        # reading the descriptor itself.
        stat = await self.__client.file_api.stats.get(self.__fr)
        if not stat.known:
            return ResourceProperties(
                displayname=self.__fr.name,
                resourcetype=self.resource_type.value,
                getcontenttype=await self.content_type(),
            )
        return ResourceProperties(
            getlastmodified=self.unixdate2rfc1123(stat.modified_at),
            creationdate=self.unixdate2iso8601(stat.created_at),
            displayname=self.__fr.name,
            resourcetype=self.resource_type.value,
            getcontenttype=await self.content_type(),
            getcontentlength=str(stat.size),
        )

    async def get_content(self, begin: int = 0, end: int = -1) -> FileContent:
        return await self.__ops.download(
            self.__relative_path,
            begin,
            end,
            os.path.basename(self.__relative_path),
        )

    async def overwrite(
        self, content: Optional[FileContent], size: Optional[int]
    ) -> None:
        self.__fs_cache.reset(self.__relative_path)
        if content is None:
            await self.__ops.truncate(self.__relative_path)
        else:
            await store_upload(self.__ops, self.__relative_path, content, size)

    async def set_last_modified(self, timestamp: int) -> None:
        # Naive local time, as every other version timestamp in the model.
        when = datetime.datetime.fromtimestamp(timestamp / 1000)
        self.__fs_cache.reset(self.__relative_path)
        self.__fd_value = None
        await self.__ops.set_last_modified(self.__relative_path, when)

    async def remove(self) -> None:
        self.__fs_cache.reset_parent(self.__relative_path)
        await self.__ops.rm_file(self.__relative_path)

    def _remove_prefix(self, destination: str) -> str:
        return strip_webdav_prefix(destination, self.__client.name)

    async def check_transfer(self, target: str) -> None:
        check_same_client(target, self.__client.name)

    async def copy_to(self, destination: str) -> None:
        destination = self._remove_prefix(destination)
        self.__fs_cache.reset_parent(destination)
        await self.__ops.cp_file(self.__relative_path, destination)

    async def move_to(self, destination: str) -> None:
        destination = self._remove_prefix(destination)
        self.__fs_cache.reset_parent(self.__relative_path)
        self.__fs_cache.reset_parent(destination)
        await self.__ops.mv_file(self.__relative_path, destination)
