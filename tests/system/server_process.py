"""The real server, with the stores of :mod:`tests.system.world` behind it.

Everything but the two backends' client libraries is the production code:
``main`` itself, the protocols, the journals, the queue and the GitHub
metadata store. Run as ``python -m tests.system.server_process``.
"""

import asyncio
import functools
import json
import os
from datetime import timedelta
from typing import Any, Dict, Iterable, List, Optional

import aiohttp

import main as server
from vulquantafs.backends.base import IStore, StoreCapabilities
from vulquantafs.core import (
    gitlab_token_rotation,
    metadata_healing,
    mirror,
    replication,
)
from vulquantafs.core.repository.impl import file_content
from vulquantafs.core.repository.impl.metadata import (
    breaker,
    github_document,
    github_repo,
    gitlab_repo,
    gitlab_tree,
)
from vulquantafs.errors import MessageNotFound, NoPinnedMessage, RpcTimeoutError
from vulquantafs.reqres import (
    Document,
    DownloadFileResp,
    MessageResp,
    MessageRespWithDocument,
    SentFileMessage,
    UploadableFileMessage,
)

WORLD = os.environ.get("VULQUANTAFS_TEST_WORLD", "")
PIECE = 64 * 1024


class WorldStore(IStore):
    """One channel of the fake Telegram or Discord."""

    def __init__(self, key: str, backend: str, part: int, patience: float) -> None:
        super().__init__(key)
        self._backend, self._part, self._patience = backend, part, patience
        self._session: Optional[aiohttp.ClientSession] = None

    @property
    def backend(self) -> str:
        return self._backend

    @property
    def caps(self) -> StoreCapabilities:
        telegram = self._backend == "telegram"
        return StoreCapabilities(
            max_part_bytes=self._part,
            max_text_chars=4096 if telegram else 2000,
            supports_server_copy=telegram,
            max_message_id=2**31 - 1 if telegram else 2**63 - 1,
        )

    async def _ask(self, op: str, body: bytes = b"", **args: Any) -> Any:
        """One request, repeated when the connection breaks, as the real
        stores do."""
        attempts = 4
        while True:
            try:
                return await self._ask_once(op, body, args)
            except ConnectionError:
                attempts -= 1
                if not attempts:
                    raise
                await asyncio.sleep(0.1)

    async def _ask_once(self, op: str, body: bytes, args: Dict[str, Any]) -> Any:
        if self._session is None:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._patience),
                connector=aiohttp.TCPConnector(limit=0),
            )
        url = f"{WORLD}/store/{self.key}/{op}"
        headers = {"X-Args": json.dumps(args)}
        try:
            async with self._session.post(url, data=body, headers=headers) as resp:
                resp.raise_for_status()
                if resp.content_type == "application/json":
                    return await resp.json()
                return await resp.read()
        except TimeoutError as ex:
            raise RpcTimeoutError(f"{self.key}: {op} got no answer") from ex
        except aiohttp.ClientError as ex:
            raise ConnectionError(f"{self.key}: {op}: {ex}") from ex

    async def send_text(self, message: str) -> int:
        assert len(message) <= self.caps.max_text_chars
        return await self._ask("send", text=message)

    async def edit_message_text(self, message_id: int, message: str) -> int:
        assert len(message) <= self.caps.max_text_chars
        if not await self._ask("edit", id=message_id, text=message):
            raise MessageNotFound(message_id=message_id)
        return message_id

    async def get_messages(self, ids: list[int]) -> list[Optional[MessageResp]]:
        found = await self._ask("get", ids=list(ids))
        return [
            None if m is None else self._message(i, m["text"], m["size"])
            for i, m in zip(ids, found)
        ]

    @staticmethod
    def _message(message_id: int, text: str, size: Optional[int]) -> MessageResp:
        document = (
            None
            if size is None
            else Document(
                size=size,
                id=message_id,
                access_hash=0,
                file_reference=b"",
                mime_type=None,
            )
        )
        return MessageResp(message_id=message_id, text=text, document=document)

    async def search_messages(self, search: str) -> list[MessageResp]:
        found = await self.get_messages(await self._ask("search", text=search))
        return [m for m in found if m is not None]

    async def upload(self, file_msg: UploadableFileMessage) -> List[SentFileMessage]:
        await file_msg.open()
        size = file_msg.get_size()
        sent: List[SentFileMessage] = []
        taken = 0
        while True:
            want = self._part if size < 0 else min(self._part, size - taken)
            part = bytearray()
            while len(part) < want:
                chunk = await file_msg.read(min(PIECE, want - len(part)))
                if not chunk:
                    break
                part += chunk
            if sent and not part:
                break
            taken += len(part)
            name = f"[part{file_msg.first_part + len(sent)}]{file_msg.file_name()}"
            message_id = await self._ask("send", bytes(part), name=name)
            sent.append(SentFileMessage(message_id=message_id, size=len(part)))
            if len(part) < self._part or taken == size:
                break
        await file_msg.close()
        return sent

    async def download_file(
        self, message_id: int, begin: int, end: int
    ) -> DownloadFileResp:
        found = (await self.get_messages([message_id]))[0]
        if found is None or found.document is None:
            raise MessageNotFound(message_id=message_id)
        last = found.document.size - 1
        last = last if end < 0 else min(end, last)

        async def chunks():
            for start in range(begin, last + 1, PIECE):
                stop = min(start + PIECE - 1, last)
                yield await self._ask("read", id=message_id, begin=start, end=stop)

        return DownloadFileResp(chunks=chunks(), size=last - begin + 1)

    async def replace_document(self, message_id: int, buffer: bytes, name: str) -> int:
        if not await self._ask("edit", buffer, id=message_id, name=name):
            raise MessageNotFound(message_id=message_id)
        return message_id

    async def copy_within(self, message_ids: List[int]) -> List[int]:
        return await self._ask("copy", source=self.key, ids=message_ids)

    async def copy_from(
        self, source: IStore, message_ids: List[int]
    ) -> Optional[List[int]]:
        if source.backend != self.backend or self.backend != "telegram":
            return None
        return await self._ask("copy", source=source.key, ids=message_ids)

    async def delete_messages(
        self, message_ids: Iterable[int], force: bool = False
    ) -> None:
        await self._ask("delete", ids=list(message_ids))

    async def pin_message(self, message_id: int) -> None:
        await self._ask("pin", id=message_id)

    async def get_pinned_message(self) -> MessageRespWithDocument:
        pinned = await self._ask("pinned")
        found = (await self.get_messages([pinned]))[0] if pinned else None
        if found is None or found.document is None:
            raise NoPinnedMessage()
        return MessageRespWithDocument(
            message_id=found.message_id, text=found.text, document=found.document
        )

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()


async def create_store_factory(config):
    async def create_store(store_cfg) -> IStore:
        telegram = store_cfg.backend == "telegram"
        store = WorldStore(
            store_cfg.key,
            store_cfg.backend,
            part=(1 << 20) if telegram else 300_000,
            patience=float(os.environ.get("VULQUANTAFS_TEST_PATIENCE", "4")),
        )
        server._backend_closers.append(store.close)
        return store

    return create_store


def install() -> None:
    server.create_store_factory = create_store_factory
    # PyGithub waits this long between two writes, which GitHub asks for.
    pause = float(os.environ.get("VULQUANTAFS_TEST_GITHUB_PAUSE", "0"))
    for module in (github_repo, github_document):
        module.Github = functools.partial(  # type: ignore[attr-defined]
            module.Github,
            base_url=WORLD,
            seconds_between_writes=pause,
            seconds_between_requests=pause / 4,
        )
    # An outage in a test lasts seconds instead of minutes, so everything
    # that waits before it tries again does so in proportion.
    breaker.PROBE_COOLDOWN_SECONDS = 1.0
    gitlab_repo.REQUEST_TIMEOUT_SECONDS = 3.0
    gitlab_tree.REQUEST_TIMEOUT_SECONDS = 3.0
    metadata_healing.MetadataHealWorker.__init__.__defaults__ = (1.0,)
    mirror.PRIMARY_DEAD_SECONDS = 2.0
    file_content.PRIMARY_SLOW_SECONDS = 1.0
    replication.RETRY_BASE_SECONDS = 0.5
    replication.RETRY_MAX_SECONDS = 2.0
    replication.SAVE_MIN_INTERVAL_S = 0.5
    # These tests run at any time of the day; the rule has a test of its own.
    gitlab_token_rotation.MIDNIGHT_MARGIN = timedelta(0)


if __name__ == "__main__":
    install()
    server.run()
