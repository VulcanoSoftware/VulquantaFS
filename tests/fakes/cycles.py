"""Find reference cycles that a code path leaves behind.

A cycle through a failed upload's frames keeps its buffers alive until a full
garbage collection, which large byte buffers alone never trigger: in
production that is memory piling up until the container is killed.
"""

import gc
import logging
import types
from contextlib import contextmanager
from typing import Iterator, List


@contextmanager
def cyclic_frames(*paths: str) -> Iterator[List[str]]:
    """Collect, inside the block, the frames of ``paths`` (source file path
    fragments) that end up in garbage cycles; the list is filled on exit."""
    found: List[str] = []
    gc.collect()
    gc.garbage.clear()
    was_enabled = gc.isenabled()
    gc.disable()
    flags = gc.get_debug()
    # Saved from the start: a collection that something else runs inside the
    # block keeps what it finds in gc.garbage instead of freeing it unseen.
    gc.set_debug(gc.DEBUG_SAVEALL)
    try:
        yield found
    finally:
        try:
            # pytest's log capture keeps records -- and a logged error's
            # traceback -- alive, which hides the cycle; production logging
            # keeps nothing.
            for handler in logging.getLogger().handlers:
                records = getattr(handler, "records", None)
                if isinstance(records, list):
                    records.clear()  # in place: pytest keeps the list too
            gc.collect()
            for obj in gc.garbage:
                if isinstance(obj, types.FrameType):
                    name = obj.f_code.co_filename
                    if any(path in name for path in paths):
                        found.append(f"{name}:{obj.f_code.co_name}")
        finally:
            gc.garbage.clear()
            gc.set_debug(flags)
            if was_enabled:
                gc.enable()
