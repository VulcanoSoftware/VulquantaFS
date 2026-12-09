"""Keep the process's memory flat under a transfer-heavy load.

The transfer buffers (512 KiB upload pieces, 1 MiB staged pieces) are
the largest allocations the server makes in a steady stream. Left to
itself, glibc serves the first of them with mmap and hands it back to
the kernel when it is freed -- but it raises its mmap threshold after
that first free, and every following buffer then comes out of a heap
arena, where a freed block waits for reuse instead of leaving the
process. A FileZilla bulk upload grew by about a third of a megabyte
per file that way and was killed at the container's 2 GiB ceiling just
past 7 000 files, without a traceback: a kill, not an exception.

Three mallopt settings, all cheap enough to run once for the life of
the process:

* pin the mmap threshold (``M_MMAP_THRESHOLD``) below the smallest
  buffer a transfer moves, so a freed buffer leaves the process at
  once; setting the option also turns glibc's dynamic adjustment off,
  so the threshold cannot climb back up;
* bound the arenas (``M_ARENA_MAX``), so the threads that do allocate
  do not each keep a heap of their own;
* lower the trim threshold (``M_TRIM_THRESHOLD``), so the allocator
  itself hands smaller freed blocks back instead of leaving every hole
  in the heap for good.
"""

import ctypes
import logging
from typing import Optional

logger = logging.getLogger(__name__)

# glibc's malloc.h: negative option codes for mallopt, in hex.
M_ARENA_MAX = -8
M_TRIM_THRESHOLD = -1
M_MMAP_THRESHOLD = -3

# Two arenas is enough for the request/response shape of this server: the
# sender, the reader and the metadata writer all allocate, but they do not
# allocate hard at the same time often enough to contend for two locks.
ARENA_MAX = 2

# Every block at least this large is mmapped and unmapped again, whatever
# the allocator would have decided on its own. It has to sit below the
# smallest buffer a transfer allocates (``sftp.upload_buffer_size_mb`` is
# read in 512 KiB pieces, staged data moves in 1 MiB pieces), so a freed
# piece costs the process nothing until the next one. Setting the option
# also turns glibc's dynamic adjustment off: from then on the threshold
# stays where this puts it instead of climbing after the first free.
MMAP_THRESHOLD_BYTES = 256 * 1024

# The trim threshold rides along: the default 128 KiB leaves every smaller
# hole in the heap for good.
TRIM_THRESHOLD_BYTES = 64 * 1024


def _libc() -> Optional[ctypes.CDLL]:
    """The C library, or ``None`` on a platform that has no mallopt to
    ask (Windows, macOS, a libc without glibc's tunables)."""
    try:
        libc = ctypes.CDLL(None)
    except OSError:
        return None
    if not hasattr(libc, "mallopt"):
        return None
    return libc


def tune_allocator(arena_max: int = ARENA_MAX) -> bool:
    """Keep large transfer buffers out of the arenas; ``False`` when the
    allocator cannot be told.

    Every option only reaches allocations made after it, so this runs at
    startup, before the backend sessions and the store writers exist.
    """
    libc = _libc()
    if libc is None:
        return False
    mallopt = libc.mallopt
    mallopt.argtypes = [ctypes.c_int, ctypes.c_int]
    mallopt.restype = ctypes.c_int
    options = (
        (M_MMAP_THRESHOLD, MMAP_THRESHOLD_BYTES),
        (M_ARENA_MAX, arena_max),
        (M_TRIM_THRESHOLD, TRIM_THRESHOLD_BYTES),
    )
    return all(mallopt(option, value) == 1 for option, value in options)
