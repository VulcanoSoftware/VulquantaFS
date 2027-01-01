"""Local write-ahead record of removed file references."""

import hashlib
import hmac
import json
import os
import sqlite3
from typing import Iterable

from vulquantafs.core.model import TGFSFileRef


class RemovalJournal:
    def __init__(self, path: str, key: bytes | None, default_store: str | None = None):
        self._path = path
        self._key = key
        self._default_store = default_store
        self._db: sqlite3.Connection | None = None

    def _connection(self) -> sqlite3.Connection:
        if self._db is None:
            # The acknowledgement must survive an unclean exit. Keep the
            # default rollback journal and require synchronous commits.
            os.makedirs(os.path.dirname(os.path.abspath(self._path)), exist_ok=True)
            fd = os.open(self._path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
            db = sqlite3.connect(self._path)
            try:
                db.execute("PRAGMA synchronous=FULL")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS removes ("
                    "id INTEGER PRIMARY KEY, fingerprint BLOB NOT NULL)"
                )
                db.execute(
                    "CREATE TABLE IF NOT EXISTS moves ("
                    "id INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
                )
            except BaseException:
                db.close()
                raise
            self._db = db
        return self._db

    def fingerprint(self, ref: TGFSFileRef) -> bytes:
        return self._fingerprint(
            ref.location.absolute_path, ref.name, ref.message_id, ref.store
        )

    def names(self, ref: TGFSFileRef) -> set[bytes]:
        """How an entry may call ``ref``: one from before the encryption was
        turned on has no key in it."""
        where = ref.location.absolute_path, ref.name, ref.message_id, ref.store
        return {self._fingerprint(*where), self._fingerprint(*where, keyed=False)}

    def _fingerprints(
        self,
        ref: TGFSFileRef,
        where: str | None = None,
        name: str | None = None,
        keyed: bool = True,
    ) -> set[bytes]:
        """Every form in which the stored metadata may still hold ``ref``:
        with an older descriptor, under an older name, or without its store (a
        tree store's file names have no room for it). The files it was chosen
        over go with it: nobody could see that there were more. ``where`` and ``name``
        for the same file in another place only."""
        places = (
            {(ref.location.absolute_path, ref.name), *ref.former_places}
            if where is None
            else {(where, name or ref.name)}
        )
        return {
            self._fingerprint(folder, called, message_id, store, keyed)
            for folder, called in places
            for message_id, recorded in {
                (ref.message_id, ref.store),
                *ref.former,
                *((other.message_id, other.store) for other in ref.shadows),
            }
            for store in (recorded, None)
        }

    def _fingerprint(
        self,
        where: str,
        name: str,
        message_id: int,
        store: str | None,
        keyed: bool = True,
    ) -> bytes:
        data = json.dumps(
            [
                where,
                name,
                message_id,
                store or self._default_store,
            ],
            separators=(",", ":"),
        ).encode()
        # Do not store clear-text paths, including for encrypted metadata.
        return (
            hmac.digest(self._key, data, "sha256")
            if keyed and self._key is not None
            else hashlib.sha256(data).digest()
        )

    def add(self, *refs: TGFSFileRef) -> int:
        with self._connection() as db:
            return self._add(db, refs)

    def _add(self, db: sqlite3.Connection, refs: Iterable[TGFSFileRef]) -> int:
        last_id: int | None = None
        for ref in refs:
            for fingerprint in self._fingerprints(ref):
                last_id = db.execute(
                    "INSERT INTO removes(fingerprint) VALUES (?)", (fingerprint,)
                ).lastrowid
        if last_id is None:
            raise sqlite3.DatabaseError("The removal journal did not record an ID")
        return last_id

    def keep(self, refs: Iterable[TGFSFileRef]) -> None:
        """Forget removals that would hit ``refs``, which are there now."""
        recorded = self.load()[1]
        back = {f for ref in refs for f in self.names(ref) if f in recorded}
        if back:
            with self._connection() as db:
                # Not deleted: a sync that is under way may cover the number,
                # which would be given out again.
                db.executemany(
                    "UPDATE removes SET fingerprint = randomblob(32) "
                    "WHERE fingerprint = ?",
                    ((f,) for f in back),
                )

    def begin_move(self, ref: TGFSFileRef, where: str, name: str) -> int:
        """Record that ``ref`` is about to get another name.

        The new name is stored before the old one goes. A crash in between
        leaves two names for one file: emptying one of them empties both."""
        new = self._fingerprints(ref, where, name)
        payload = json.dumps(
            [[f.hex() for f in self._fingerprints(ref)], [f.hex() for f in new]]
        )
        db = self._connection()
        with db:
            row = db.execute("INSERT INTO moves(payload) VALUES (?)", (payload,))
        if row.lastrowid is None:
            raise sqlite3.DatabaseError("The removal journal did not record an ID")
        return row.lastrowid

    def finish_move(self, id_: int, old: TGFSFileRef, new: TGFSFileRef) -> int:
        """The new name is stored: the old one is removed from now on, and an
        earlier removal of the new one, to which the file came back, is not."""
        with self._connection() as db:
            # Added first. The ids are a checkpoint for what a sync covers,
            # and one that was given out may not be given out again.
            last_id = self._add(db, [old])
            here = self._fingerprints(new, new.location.absolute_path)
            if self._key is not None:
                # Also what was recorded before the encryption was turned on.
                here |= self._fingerprints(new, new.location.absolute_path, keyed=False)
            db.executemany(
                "DELETE FROM removes WHERE fingerprint = ?", ((f,) for f in here)
            )
            db.execute("DELETE FROM moves WHERE id = ?", (id_,))
        return last_id

    def end_move(self, *ids: int) -> None:
        db = self._connection()
        with db:
            db.executemany("DELETE FROM moves WHERE id = ?", ((i,) for i in ids))

    def moves(self) -> list[tuple[int, set[bytes], set[bytes]]]:
        """The moves that did not end: id, old name and new name."""
        if not os.path.exists(self._path):
            return []
        found = []
        for id_, payload in self._connection().execute("SELECT id, payload FROM moves"):
            old, new = (
                {bytes.fromhex(f) for f in names} for names in json.loads(payload)
            )
            found.append((id_, old, new))
        return found

    def load(self) -> tuple[int, set[bytes]]:
        if not os.path.exists(self._path):
            return 0, set()
        rows = list(self._connection().execute("SELECT id, fingerprint FROM removes"))
        return max((i for i, _ in rows), default=0), {key for _, key in rows}

    def clear_through(self, last_id: int) -> None:
        db = self._connection()
        with db:
            db.execute("DELETE FROM removes WHERE id <= ?", (last_id,))

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None
