"""Writing the small files that must not get lost or be read by others."""

import contextlib
import os
import tempfile


def write_private(path: str, data: bytes) -> None:
    """Write ``path`` whole or not at all, readable by its owner only.

    The content goes to a file next to it that takes its place once it is on
    the disk: a crash halfway leaves the old file, not half a new one."""
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    # mkstemp makes the file readable and writable by its owner only.
    fd, temporary = tempfile.mkstemp(dir=folder, prefix=".vulquantafs-")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
