import asyncio
import logging
from typing import List, Optional

from vulquantafs.backends.base import IStore
from vulquantafs.core.model import TGFSDirectory, TGFSFileRef
from vulquantafs.errors import (
    FileOrDirectoryAlreadyExists,
    FileOrDirectoryDoesNotExist,
)

from .file import FileApi
from .metadata import MetaDataApi

logger = logging.getLogger(__name__)


class DirectoryApi:
    def __init__(
        self,
        metadata_api: MetaDataApi,
        file_api: FileApi,
        message_api: IStore,
    ):
        self.__metadata_api = metadata_api
        self.__file_api = file_api
        self.__message_api = message_api

    @property
    def root(self):
        return self.__metadata_api.get_root_directory()

    async def create(self, name: str, under: TGFSDirectory) -> TGFSDirectory:
        """A new directory; ``FileOrDirectoryAlreadyExists`` when there is one.

        That answer waits for a creation that is under way: whoever gets it
        goes on to use the directory."""
        while True:
            try:
                return await self._create(name, under)
            except FileOrDirectoryAlreadyExists:
                settled = getattr(under, "pending_dir_settled", None)
                waited = await settled(name) if settled is not None else False
                if not waited or under.find_dirs([name]):
                    raise
                # The other creation failed: try it ourselves.

    async def _create(self, name: str, under: TGFSDirectory) -> TGFSDirectory:
        # A backend whose placeholder write blocks (GitHub) offers an async
        # variant that keeps its retry pauses off the event loop.
        acreate = getattr(under, "acreate_dir", None)
        new_dir = await acreate(name) if acreate else under.create_dir(name)
        if under.file_refs_persist_on_create:
            # The placeholder is committed already. The rest of the push is
            # the mirrors and whatever others have pending, which can take
            # longer than a client waits for its folder.
            self.__metadata_api.request_push()
        else:
            await self.__metadata_api.push()
        return new_dir

    async def ensure(self, name: str, under: TGFSDirectory) -> TGFSDirectory:
        """The directory ``name``, created unless it exists.

        Parallel transfers into a new folder all start by creating it. The
        one that comes second waits for the first instead of failing."""
        try:
            return await self.create(name, under)
        except FileOrDirectoryAlreadyExists:
            if found := under.find_dirs([name]):
                return found[0]
            raise

    @staticmethod
    def ls(directory: TGFSDirectory) -> List[TGFSDirectory | TGFSFileRef]:
        return directory.find_dirs() + directory.find_files()

    @staticmethod
    def get_fr(directory: TGFSDirectory, file_name: str) -> TGFSFileRef:
        if f := directory.find_file(file_name):
            return f
        raise FileOrDirectoryDoesNotExist(file_name)

    async def rm_empty(self, directory: TGFSDirectory) -> None:
        await directory.delete_empty_async()
        await self.__metadata_api.push()

    async def move(
        self,
        directory: TGFSDirectory,
        to_parent: TGFSDirectory,
        name: Optional[str] = None,
    ) -> TGFSDirectory:
        """Re-parent a directory instead of copying and deleting it.

        The subtree keeps referring to the same Telegram messages, so nothing
        is uploaded and, crucially, nothing is deleted from the channel.
        """

        async def move() -> None:
            await self.__metadata_api.flush_uploads(directory=directory)

            def moved(old_path: str, new_path: str) -> None:
                self.__metadata_api.came_back(self.__subtree_file_refs(directory))
                self.__file_api.on_moved(old_path, new_path)

            try:
                await directory.move_to_async(to_parent, name, moved)
            except Exception:
                self.__metadata_api.restage_uploads(directory)
                raise
            await self.__metadata_api.push()

        # To the end, also when the client goes away.
        await asyncio.shield(asyncio.create_task(move()))
        return directory

    async def rm_dangerously(self, directory: TGFSDirectory) -> None:
        refs = self.__subtree_file_refs(directory)
        message_ids, mirror_ids = await self.__file_api.collect_deletable_message_ids(
            refs
        )
        await self.__metadata_api.flush_uploads(directory=directory)
        recorded = self.__metadata_api.journal_removals(refs)
        try:
            await directory.delete_async()
        except Exception as ex:
            if not recorded:
                raise
            # The files are gone for good: the journal repeats their removal
            # until the metadata stores have it.
            logger.warning(f"Removing {directory.name} is finished later: {ex}")
            directory.detach()
        await self.__metadata_api.push()
        await self.__message_api.delete_messages(message_ids)
        await self.__file_api.delete_mirrored(mirror_ids)

    @classmethod
    def __subtree_file_refs(cls, directory: TGFSDirectory) -> List[TGFSFileRef]:
        frs = list(directory.find_files())
        for child in directory.find_dirs():
            frs.extend(cls.__subtree_file_refs(child))
        return frs
