from abc import abstractmethod
from typing import AsyncIterator, Optional, Tuple

from asgidav.member import Member, Properties, ResourceType


class FolderProperties(Properties):
    childcount: int


class Folder(Member):
    resource_type: ResourceType = ResourceType.COLLECTION

    async def content_type(self) -> str:
        return "httpd/unix-directory"

    async def content_length(self) -> int:
        return 0

    @abstractmethod
    async def member_names(self) -> Tuple[str, ...]:
        raise NotImplementedError

    @abstractmethod
    async def member(self, path: str) -> Member | None:
        raise NotImplementedError

    @abstractmethod
    async def create_resource(
        self, path: str, content: Optional[AsyncIterator[bytes]], size: Optional[int]
    ) -> None:
        """Create ``path`` with ``content``, empty when that is ``None``.

        ``size`` is ``None`` when the client did not announce it. The file
        may only appear once it is complete: an empty one that is there from
        the start is what a client finds, and asks its user about, when it
        tries an interrupted upload again."""
        raise NotImplementedError

    async def create_folder(self, name: str) -> "Folder":
        raise NotImplementedError

    async def get_properties(self) -> FolderProperties:
        properties = await Member.get_properties(self)
        return FolderProperties(
            **properties,
            childcount=len(await self.member_names()),
        )
