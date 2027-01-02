import asyncio
from dataclasses import dataclass
from typing import AsyncGenerator, AsyncIterable, Dict, Iterable, List, Optional

from vulquantafs import bandwidth
from vulquantafs.errors import TechnicalError

# How many sources are read at once, and how many chunks may wait in front of
# each of them. Peak memory of one stream is roughly
# ``concurrency * queue_depth * chunk_size``, so both stay small by default.
DEFAULT_CONCURRENCY = 4
DEFAULT_QUEUE_DEPTH = 2


@dataclass
class _End:
    """Marks a source as finished, carrying whatever ended it."""

    error: Optional[BaseException] = None


@dataclass
class _Segment:
    queue: "asyncio.Queue"
    task: "asyncio.Task"
    producer: bandwidth.Producer


async def _pump(source: AsyncIterable[bytes], queue: "asyncio.Queue") -> None:
    """Drain one source into its queue, ending with an ``_End`` marker.

    Errors travel through the queue rather than out of the task, so they
    surface at the position where the source's bytes belong -- a failure in
    a later segment must not pre-empt bytes the caller is still owed from
    an earlier one.
    """
    error: Optional[BaseException] = None
    try:
        async for chunk in source:
            await queue.put(chunk)
    except asyncio.CancelledError as ex:
        task = asyncio.current_task()
        if task is None or task.cancelling():
            raise
        # A connection that closes cancels its own requests. Ending here
        # without a word would leave the reader waiting forever.
        error = TechnicalError(f"The store cancelled the download: {ex!r}")
    except Exception as ex:
        error = ex
    finally:
        if (aclose := getattr(source, "aclose", None)) is not None:
            try:
                await aclose()
            except Exception as ex:
                if error is None:
                    error = ex
    try:
        await queue.put(_End(error))
    finally:
        # The error's traceback holds this frame, and the queue (holding the
        # error, unread when the download was abandoned) is a local here:
        # let go of both, or they keep each other -- and the source's
        # buffers -- alive until a full collection.
        error = None
        queue = None  # type: ignore[assignment]
        source = None  # type: ignore[assignment]


async def prefetching_chain(
    sources: Iterable[AsyncIterable[bytes]],
    concurrency: int = DEFAULT_CONCURRENCY,
    queue_depth: int = DEFAULT_QUEUE_DEPTH,
) -> AsyncGenerator[bytes, None]:
    """Concatenate byte streams, reading several of them ahead of the caller.

    The output is exactly the concatenation of ``sources`` in order -- byte
    ranges depend on it -- but the sources are read concurrently instead of
    one after the other, and every source runs a little ahead of the
    consumer. That is what makes a split download actually parallel: simply
    chaining the segments would issue the second request only once the first
    one had been drained.

    Reading ahead is bounded by a queue per source, so a consumer that
    stalls (a paused video, a slow SFTP client) stops the producers instead
    of buffering a whole file.

    This is an async generator on purpose: abandoned downloads are the norm,
    and a generator is finalized -- running the cleanup below -- when the
    caller stops iterating or drops it, whereas a plain iterator class would
    leave its background tasks running.
    """
    ordered: List[AsyncIterable[bytes]] = list(sources)
    concurrency = max(1, concurrency)
    queue_depth = max(1, queue_depth)

    segments: Dict[int, _Segment] = {}
    started = 0
    current = 0

    def start_window() -> None:
        """Keep the next ``concurrency`` sources running."""
        nonlocal started
        limit = min(len(ordered), current + concurrency)
        while started < limit:
            queue: asyncio.Queue = asyncio.Queue(maxsize=queue_depth)
            producer = bandwidth.Producer()
            # The task takes over the context it is created in.
            with producer.producing():
                task = asyncio.create_task(_pump(ordered[started], queue))
            segments[started] = _Segment(queue, task, producer)
            started += 1

    try:
        while current < len(ordered):
            start_window()
            with segments[current].producer.awaited():
                item = await segments[current].queue.get()

            if isinstance(item, _End):
                del segments[current]
                current += 1
                failed: Optional[BaseException] = item.error
                item = None
                if failed is not None:
                    try:
                        raise failed
                    finally:
                        # Raised through this frame: a local still holding
                        # the error would form a cycle with its traceback.
                        failed = None
                continue

            yield item
            item = None
    finally:
        for segment in segments.values():
            segment.task.cancel()
        if segments:
            await asyncio.gather(
                *(segment.task for segment in segments.values()),
                return_exceptions=True,
            )
        segments.clear()

        # Sources beyond the window were never iterated; closing them keeps
        # an abandoned download from leaving generators open.
        for source in ordered[started:]:
            if (aclose := getattr(source, "aclose", None)) is not None:
                await aclose()
