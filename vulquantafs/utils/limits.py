"""Fixed caps on concurrent work.

They keep a backend outage from piling up so much waiting work that the
event loop of a small host starves. They are constants, not settings, so a
server cannot be configured into the state they guard against.
"""

import asyncio
import weakref

# Telegram RPCs in flight, over all sessions together.
MAX_INFLIGHT_RPCS = 128
# SFTP uploads pushing bytes into the stores at the same time.
MAX_CONCURRENT_UPLOADS = 8
# Longest an upload waits for its turn before it proceeds anyway. Stores have
# slots of their own, so waiting without a bound could deadlock; it also stays
# below the 20 s after which FileZilla gives up on a silent server.
UPLOAD_SLOT_WAIT_SECONDS = 15.0


class LoopLocalSemaphore:
    """A semaphore per event loop: asyncio's own cannot move between loops."""

    def __init__(self, limit: int):
        self.limit = limit
        self._semaphores: (
            "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]"
        ) = weakref.WeakKeyDictionary()

    def get(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        semaphore = self._semaphores.get(loop)
        if semaphore is None:
            semaphore = self._semaphores[loop] = asyncio.Semaphore(self.limit)
        return semaphore


rpc_slots = LoopLocalSemaphore(MAX_INFLIGHT_RPCS)
upload_slots = LoopLocalSemaphore(MAX_CONCURRENT_UPLOADS)
