"""Keep a client's upload moving while the stores are busy.

A store takes an upload in pieces -- ten megabytes at a time for Discord --
and until a piece is confirmed the buffers in front of it are full. The
client's bytes then stand still, and a client that sees no progress for
some 20 seconds gives up on a transfer that was going fine. So a full
buffer is not closed completely: every few seconds it takes one more small
chunk, which costs next to no memory and shows the client that the server
is still there.
"""

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from typing import AsyncGenerator, AsyncIterator, Deque

# How long a full buffer keeps the client waiting before it takes one more
# chunk. Several of these fit in the 20 seconds a client waits.
TRICKLE_INTERVAL_S = 5.0
# What may pile up this way. At one chunk per interval that is far longer
# than any store takes to answer or to be given up on.
TRICKLE_BACKLOG_BYTES = 8 * 1024 * 1024
TRICKLE_BUFFER_BYTES = 256 * 1024


@asynccontextmanager
async def trickled(
    source: AsyncIterator[bytes],
) -> AsyncGenerator[AsyncIterator[bytes], None]:
    """``source``, read ahead a little and never left alone for long.

    Reading starts on entry, not with the first chunk that is asked for: an
    upload may have to wait for memory first, and its client counts those
    seconds too. It has stopped when the block is left.
    """
    chunks: Deque[bytes] = deque()
    buffered = 0
    filled, space = asyncio.Event(), asyncio.Event()

    async def pump() -> None:
        nonlocal buffered
        async for chunk in source:
            if not chunk:
                continue
            while buffered >= TRICKLE_BUFFER_BYTES:
                space.clear()
                try:
                    async with asyncio.timeout(TRICKLE_INTERVAL_S):
                        await space.wait()
                except TimeoutError:
                    if buffered + len(chunk) <= TRICKLE_BACKLOG_BYTES:
                        break
            chunks.append(chunk)
            buffered += len(chunk)
            filled.set()

    task = asyncio.create_task(pump())
    task.add_done_callback(lambda _: filled.set())

    async def read() -> AsyncGenerator[bytes, None]:
        nonlocal buffered
        while True:
            while chunks:
                chunk = chunks.popleft()
                buffered -= len(chunk)
                space.set()
                yield chunk
            if task.done():
                # Raises what went wrong with the source.
                task.result()
                return
            filled.clear()
            await filled.wait()

    try:
        yield read()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
