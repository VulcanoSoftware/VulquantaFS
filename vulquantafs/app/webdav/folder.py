from typing import AsyncIterator, Mapping, Optional, Tuple

from asgidav.folder import Folder as _Folder
from vulquantafs.app.fs_cache import FSCache, gfc
from vulquantafs.app.utils import check_same_client, strip_webdav_prefix
from vulquantafs.core import Client, Ops
from vulquantafs.utils.time import FIRST_DAY_OF_EPOCH, ts

from .resource import Resource, store_upload

# The top level is the list of configured file systems, not a writable
# directory.
_NO_NEW_MEMBERS = "the top level only holds the configured file systems"


class Folder(_Folder):
    def __init__(self, path: str, client: Client):
        super().__init__(f"/{client.name}{path}")

        self.__relative_path = path
        self.__client = client
        self.__ops = Ops(client)
        self.__folder = client.dir_api.root if path == "/" else self.__ops.cd(path)
        self.__sub_folders = frozenset([d.name for d in self.__folder.find_dirs()])
        self.__sub_files = frozenset([f.name for f in self.__folder.find_files()])

    @property
    def fs_cache(self) -> FSCache:
        return gfc[self.__client.name]

    async def display_name(self) -> str:
        return self.__folder.name

    async def member_names(self):
        return self.__sub_folders.union(self.__sub_files)

    async def member(self, path: str):
        # Slashes too many change nothing; "a//b" is not "a" itself.
        path_parts = path.strip("/").split("/", 1)
        if path_parts[0] == "":
            return self

        if path_parts[0] in self.__sub_files:
            if len(path_parts) > 1:
                return None  # a file has nothing below it
            return Resource(self._sub_path(path_parts[0]), self.__client)

        if path_parts[0] in self.__sub_folders:
            if len(path_parts) > 1:
                return await Folder(
                    f"{self._sub_path(path_parts[0])}/", self.__client
                ).member(path_parts[1])
            return Folder(f"{self._sub_path(path_parts[0])}/", self.__client)

        return None

    def _sub_path(self, name: str):
        return f"{self.__relative_path}{name}"

    async def create_resource(
        self, path: str, content: Optional[AsyncIterator[bytes]], size: Optional[int]
    ) -> None:
        self.fs_cache.reset(self.__relative_path)
        target = self._sub_path(path)
        self.fs_cache.reset_parent(target)
        if content is None:
            await self.__ops.touch(target, journal_file_ref=True)
        else:
            await store_upload(self.__ops, target, content, size)

    async def create_folder(self, name: str):
        self.fs_cache.reset(self.__relative_path)
        return await self.__ops.ensure_dir(self._sub_path(name))

    async def creation_date(self) -> int:
        return self.__folder.created_at_timestamp

    async def last_modified(self) -> int:
        return self.__folder.modified_at_timestamp

    async def check_transfer(self, target: str) -> None:
        if self.__relative_path == "/":
            raise NotImplementedError(_NO_NEW_MEMBERS)
        check_same_client(target, self.__client.name)

    async def remove(self) -> None:
        if self.__relative_path == "/":
            raise NotImplementedError(_NO_NEW_MEMBERS)
        self.fs_cache.reset_parent(self.__relative_path)
        await self.__ops.rm_dir(self.__relative_path.rstrip("/"), True)

    def _remove_prefix(self, destination: str) -> str:
        return strip_webdav_prefix(destination, self.__client.name)

    async def copy_to(self, destination: str) -> None:
        destination = self._remove_prefix(destination)
        self.fs_cache.reset_parent(destination)
        await self.__ops.cp_dir(
            self.__relative_path.rstrip("/"), destination.rstrip("/")
        )

    async def move_to(self, destination: str) -> None:
        destination = self._remove_prefix(destination)
        self.fs_cache.reset_parent(self.__relative_path)
        self.fs_cache.reset_parent(destination)
        await self.__ops.mv_dir(
            self.__relative_path.rstrip("/"), destination.rstrip("/")
        )


class RootFolder(_Folder):
    def __init__(self, sub_folders: Mapping[str, Folder]):
        super().__init__("/")

        self._members = sub_folders
        self._member_names = frozenset(sub_folders.keys())

    def _route(self, path: str) -> Tuple[Optional[Folder], str]:
        """
        "a/b/c" -> (self._members["a"], "b/c")

        The first segment names a configured file system. A name that is not
        configured is a path that does not exist, not an error to raise, so
        this reports the absence and lets the caller answer 404 or 409.
        """
        name, _, sub_path = path.partition("/")
        return self._members.get(name), sub_path

    async def display_name(self) -> str:
        return "root"

    async def member_names(self) -> Tuple[str, ...]:
        return tuple(self._member_names)

    async def member(self, path: str):
        if path == "":
            return self
        folder, sub_path = self._route(path)
        if folder is None:
            return None
        return await folder.member(sub_path)

    async def create_resource(
        self, path: str, content: Optional[AsyncIterator[bytes]], size: Optional[int]
    ) -> None:
        folder, sub_path = self._route(path)
        if folder is None:
            raise NotImplementedError(_NO_NEW_MEMBERS)
        await folder.create_resource(sub_path, content, size)

    async def create_folder(self, name: str) -> Folder:
        raise NotImplementedError(_NO_NEW_MEMBERS)

    async def creation_date(self) -> int:
        return ts(FIRST_DAY_OF_EPOCH)

    async def last_modified(self) -> int:
        return ts(FIRST_DAY_OF_EPOCH)

    async def check_transfer(self, target: str) -> None:
        raise NotImplementedError(_NO_NEW_MEMBERS)

    async def remove(self) -> None:
        raise NotImplementedError("RootFolder does not support removal")

    async def copy_to(self, destination: str) -> None:
        raise NotImplementedError("RootFolder does not support copying")

    async def move_to(self, destination: str) -> None:
        raise NotImplementedError("RootFolder does not support moving")
