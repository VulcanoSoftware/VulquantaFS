import datetime
from contextlib import AsyncExitStack
from typing import List, Optional, Tuple
from uuid import uuid4 as uuid

from vulquantafs.config import WriteAck
from vulquantafs.core.model import TGFSFileDesc, TGFSFileRef, TGFSFileVersion
from vulquantafs.core.repository.interface import (
    FDRepositoryResp,
    IFDRepository,
    IFileContentRepository,
)
from vulquantafs.errors import FileOrDirectoryDoesNotExist, TechnicalError
from vulquantafs.reqres import (
    FileContent,
    FileMessage,
    SentFileMessage,
    UploadableFileMessage,
)
from vulquantafs.utils import activity


class UnusedVersion(Exception):
    """The content of an upload is stored, but nothing refers to it."""

    def __init__(self, version: Optional[TGFSFileVersion], reason: Exception):
        super().__init__(str(reason))
        self.version = version
        self.reason = reason


class FileDescApi:
    def __init__(
        self,
        fd_repo: IFDRepository,
        fc_repo: IFileContentRepository,
        write_ack: WriteAck = "primary",
    ):
        self.__fd_repo = fd_repo
        self.__fc_repo = fc_repo
        # ``cache``: a write is complete once the bytes are in the local
        # cache; the version is recorded as pending and a worker moves it
        # into the stores (design plan 4.12).
        self.__write_ack = write_ack

    async def _new_version(
        self, file_msg: FileMessage, version_id: str
    ) -> Optional[TGFSFileVersion]:
        """Store the bytes of an upload and describe the resulting version.

        With ``write_ack: cache`` the bytes go into the cache only and the
        version comes back pending; when the cache cannot take them, or for
        empty files, the usual path runs. ``None`` for a
        message that carries no bytes at all.
        """
        if isinstance(file_msg, UploadableFileMessage):
            file_msg.version_id = version_id
            if self.__write_ack == "cache":
                staged = await self.__fc_repo.stage(file_msg, version_id)
                if staged:
                    return TGFSFileVersion.pending_version(version_id, staged)
        if isinstance(file_msg, UploadableFileMessage):
            sent_file_msg = await self.get_sent_file_message(file_msg)
            if not any(sent.size for sent in sent_file_msg):
                # A stream of unknown length that turned out to be empty. As a
                # version without parts it would look like a lost one.
                return None
            # A write that failed over to an acting store names it here, so
            # the version is owned by the store that actually holds the
            # parts; the descriptor save stamps only versions without one.
            store = sent_file_msg[0].store
            return TGFSFileVersion.from_sent_file_message(
                *sent_file_msg, version_id=version_id, store=store
            )
        return None

    async def create_file_desc(self, file_msg: FileMessage) -> FDRepositoryResp:
        return await self.append_file_version(file_msg, fr=None)

    async def get_file_desc(
        self,
        fr: TGFSFileRef,
        include_all_versions: bool = False,
        validate: bool = True,
    ) -> TGFSFileDesc:
        return await self.__fd_repo.get(fr, include_all_versions, validate)

    async def content_length(self, fv: TGFSFileVersion) -> int:
        """The size of ``fv`` as a client receives it (the plaintext size
        when encryption is on)."""
        return await self.__fc_repo.content_length(fv)

    async def save_new_file_desc(self, fd: TGFSFileDesc) -> FDRepositoryResp:
        """Write ``fd`` to a brand new descriptor message.

        Unlike :meth:`create_file_desc` this uploads nothing -- the
        descriptor already knows which content messages it refers to.
        """
        return await self.__fd_repo.save(fd, fr=None)

    async def download_file_at_version(
        self, fv: TGFSFileVersion, begin: int, end: int, as_name: str
    ) -> FileContent:
        content = await self.__fc_repo.get(
            fv=fv,
            begin=begin,
            end=end,
            name=as_name,
        )
        # Counted while it streams, so a shutdown waits for it.
        return activity.tracked_stream("download", content)

    async def get_sent_file_message(
        self, file_msg: UploadableFileMessage
    ) -> List[SentFileMessage]:
        return await self.__fc_repo.save(file_msg)

    async def _latest(
        self,
        fr: TGFSFileRef,
        before: TGFSFileDesc,
        changes: int,
        held: AsyncExitStack,
    ) -> Tuple[TGFSFileRef, TGFSFileDesc]:
        """The descriptor to add a stored version to, with ``fr`` locked until
        ``held`` ends. The file may have changed, moved or been removed while
        the bytes were transferred."""
        now = await held.enter_async_context(fr.hold())
        if not now.attached:
            raise FileOrDirectoryDoesNotExist(now.name)
        fd = await self.get_file_desc(now, validate=False)
        if fd.complete:
            return now, fd
        if now.changes != changes:
            raise TechnicalError(
                f"{now.name} was changed during the upload and cannot be read "
                f"right now; try again"
            )
        if before.complete or not fd.unreadable:
            return now, before
        raise self._unreadable(now)

    @staticmethod
    def _unreadable(fr: TGFSFileRef) -> TechnicalError:
        """Saving a new list of versions would lose the ones it has."""
        return TechnicalError(
            f"The versions of {fr.name} cannot be read right now; try again"
        )

    async def append_file_version(
        self,
        file_msg: FileMessage,
        fr: Optional[TGFSFileRef] = None,
        held: Optional[AsyncExitStack] = None,
    ) -> FDRepositoryResp:
        # Unvalidated: appending a version needs the descriptor's shape,
        # not a proof that the recorded parts still exist -- checking
        # them here would point every store RPC of a dead primary at a
        # write that is about to produce a working replacement version.
        # Counted before the read: a change during it counts as well.
        changes = fr.changes if fr else 0
        fd = (
            await self.get_file_desc(fr, validate=False)
            if fr
            else TGFSFileDesc(name=file_msg.name)
        )

        # The version id is chosen before the bytes move so the content
        # repository can stage them in the local cache under it.
        version = await self._new_version(file_msg, str(uuid()))
        if fr and held:
            try:
                fr, fd = await self._latest(fr, fd, changes, held)
            except Exception as ex:
                raise UnusedVersion(version, ex) from ex
        if version is not None:
            fd.add_newest(version)
        else:
            fd.add_empty_version()

        return await self.__fd_repo.save(fd, fr)

    async def update_file_version(
        self,
        fr: TGFSFileRef,
        file_msg: FileMessage,
        version_id: str,
        held: Optional[AsyncExitStack] = None,
    ) -> FDRepositoryResp:
        changes = fr.changes
        fd = await self.get_file_desc(fr, validate=False)
        fv = await self._new_version(file_msg, version_id)
        if held:
            try:
                fr, fd = await self._latest(fr, fd, changes, held)
            except Exception as ex:
                raise UnusedVersion(fv, ex) from ex
        if fv is not None:
            fd.update_version(version_id, fv)
        else:
            fv = fd.get_version(version_id)
            fv.set_empty()
            fd.update_version(version_id, fv)

        return await self.__fd_repo.save(fd, fr)

    async def set_last_modified(
        self, fr: TGFSFileRef, when: datetime.datetime
    ) -> FDRepositoryResp:
        """Re-date the latest version and write the descriptor back."""
        # As recorded: a check during an outage may set versions aside, and
        # that must not be saved.
        fd = await self.get_file_desc(fr, validate=False)
        if fd.unreadable:
            raise self._unreadable(fr)
        fd.set_last_modified(when)
        return await self.__fd_repo.save(fd, fr)

    async def delete_file_version(
        self, fr: TGFSFileRef, version_id: str
    ) -> FDRepositoryResp:
        fd = await self.get_file_desc(fr, validate=False)
        if fd.unreadable:
            raise self._unreadable(fr)
        fd.delete_version(version_id)
        resp = await self.__fd_repo.save(fd, fr)
        await self.__fc_repo.forget([version_id])
        return resp

    async def forget_versions(self, version_ids: List[str]) -> None:
        """Drop what the content repository kept locally for deleted versions."""
        await self.__fc_repo.forget(version_ids)
