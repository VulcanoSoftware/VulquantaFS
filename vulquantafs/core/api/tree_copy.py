"""The whole tree on the local disk, for as long as the metadata store that
should have it cannot be reached.

Files have journals of their own (uploads and removals). A folder that is
made, moved or removed changes the path of everything in it, which is not
worth describing step by step: the tree itself is kept."""

import json
import os
import tempfile
from pathlib import Path

from vulquantafs.core.model import TGFSMetadata
from vulquantafs.crypto.metadata_blob import (
    decrypt_metadata_blob,
    encrypt_metadata_blob,
)


class TreeCopy:
    def __init__(self, path: str, key: bytes | None) -> None:
        self._path = Path(path)
        self._key = key

    def write(self, document: dict) -> None:
        """Replace the copy; it is on the disk when this returns."""
        text = json.dumps(document, separators=(",", ":"))
        if self._key is not None:
            text = encrypt_metadata_blob(self._key, text.encode())
        folder = self._path.parent
        folder.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=folder)  # readable by us alone
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(text)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, self._path)
        except BaseException:
            os.unlink(temporary)
            raise
        if os.name == "posix":
            fd = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def load(self) -> TGFSMetadata | None:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        if self._key is not None:
            text = decrypt_metadata_blob(self._key, text).decode()
        return TGFSMetadata.from_dict(json.loads(text))

    def touch(self) -> None:
        """Note that the stores are about to be written from this tree."""
        os.utime(self._path)

    @property
    def last_used(self) -> float:
        return self._path.stat().st_mtime

    def set_aside(self) -> Path:
        """Keep the copy for whoever wants to look at it, but do not use it."""
        aside = self._path.with_suffix(".unused")
        os.replace(self._path, aside)
        return aside

    def clear(self) -> None:
        self._path.unlink(missing_ok=True)
