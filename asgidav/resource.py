from abc import abstractmethod
from typing import AsyncIterator, NotRequired, Optional

from asgidav.member import Member, Properties


class ResourceProperties(Properties):
    # Left out while it is not known.
    getcontentlength: NotRequired[str]


class Resource(Member):
    @abstractmethod
    async def content_length(self) -> int:
        pass

    @abstractmethod
    async def display_name(self) -> str:
        pass

    @abstractmethod
    async def get_content(self, begin: int = 0, end: int = -1) -> AsyncIterator[bytes]:
        pass

    async def get_properties(self) -> ResourceProperties:
        properties = await Member.get_properties(self)
        return ResourceProperties(
            **properties, getcontentlength=str(max(0, await self.content_length()))
        )

    @abstractmethod
    async def overwrite(
        self, content: Optional[AsyncIterator[bytes]], size: Optional[int]
    ) -> None:
        """Replace the content; ``None`` leaves an empty file."""
        raise NotImplementedError
