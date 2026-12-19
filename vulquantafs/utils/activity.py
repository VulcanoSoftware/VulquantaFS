"""Transfers running in this process right now, for the graceful shutdown.

The task store keeps records for the UI (and keeps them after a transfer was
cancelled); this counts the transfers themselves, from start to end, so the
shutdown waits for what is really running and nothing else.
"""

from __future__ import annotations

import contextlib
from typing import AsyncGenerator, AsyncIterator, Dict

from vulquantafs.reqres import aclose_content

_running: Dict[str, int] = {}


def running() -> int:
    return sum(_running.values())


def by_kind() -> Dict[str, int]:
    return {k: v for k, v in _running.items() if v}


@contextlib.asynccontextmanager
async def track(kind: str) -> AsyncIterator[None]:
    _running[kind] = _running.get(kind, 0) + 1
    try:
        yield
    finally:
        _running[kind] -= 1


async def tracked_stream(
    kind: str, stream: AsyncIterator[bytes]
) -> AsyncGenerator[bytes, None]:
    """``stream``, counted as running from the first read until it ends or
    is closed."""
    async with track(kind):
        try:
            async for chunk in stream:
                yield chunk
        finally:
            # Close the source before the transfer stops counting, so its
            # cleanup is part of what a shutdown waits for.
            await aclose_content(stream)
