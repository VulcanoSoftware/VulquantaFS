"""Which GitLab token is valid right now, also after it was renewed.

The config names a token; renewing it (``core.gitlab_token_rotation``) makes
GitLab revoke that one at once and hand out a successor. The successors are
kept in the data directory as links from a token to the one that replaced it,
so every store follows the chain from its configured token to the newest one:

* stores that share a token follow the same links, and so end up together;
* a token the user puts in the config later has no link and is used as it is,
  which is what gives it priority over anything stored here;
* a link is never changed or dropped, so an old token keeps leading to the
  newest one.

A successor is encrypted with a key derived from the token it replaced: the
file alone (in a backup, say) gives no access to GitLab.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, NamedTuple, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from vulquantafs.config import expand_path

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger(__name__)

STATE_FILE = "gitlab-tokens.json"
VERSION = 1
NONCE_SIZE = 12
# Longer than a renewal takes: its requests time out after a minute each.
RENEWAL_WAIT_SECONDS = 90.0
# Gone with the container (overlay) or with the next reboot (the others).
EPHEMERAL_FILESYSTEMS = ("overlay", "aufs", "fuse-overlayfs", "tmpfs", "ramfs")


class StateUnreadable(Exception):
    """The file with the renewed tokens exists but cannot be used."""


class Attempt(NamedTuple):
    """A renewal whose outcome was not recorded (yet)."""

    at: datetime
    claims: List[str]


def _derive(token: str, purpose: bytes, length: int) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=length,
        salt=None,
        info=b"vulquantafs-gitlab-token-v1 " + purpose,
    ).derive(token.encode())


def _link_id(token: str) -> str:
    return _derive(token, b"id", 16).hex()


def _seal(token: str, successor: str) -> str:
    nonce = os.urandom(NONCE_SIZE)
    sealed = AESGCM(_derive(token, b"key", 32)).encrypt(nonce, successor.encode(), None)
    return base64.b64encode(nonce + sealed).decode()


def _open(token: str, sealed: str) -> str:
    try:
        raw = base64.b64decode(sealed, validate=True)
        key = AESGCM(_derive(token, b"key", 32))
        return key.decrypt(raw[:NONCE_SIZE], raw[NONCE_SIZE:], None).decode()
    except (InvalidTag, ValueError) as ex:
        raise StateUnreadable("a stored token cannot be decrypted") from ex


# How os.path writes bytes that are not UTF-8 too.
ERRORS = "surrogateescape"


def filesystem_type(directory: str) -> str:
    """The type of the filesystem ``directory`` is on; empty when unknown."""
    target = os.path.realpath(directory)
    best, found = "", ""
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors=ERRORS) as f:
            for line in f:
                left, _, right = line.partition(" - ")
                # Only these are escaped (as \040); other characters are as they are.
                mount = re.sub(
                    r"\\([0-7]{3})",
                    lambda code: chr(int(code[1], 8)),
                    left.split(" ")[4],
                )
                inside = target == mount or target.startswith(mount.rstrip("/") + "/")
                # Of two mounts on one place, the later one is on top.
                if inside and len(mount) >= len(best):
                    best, found = mount, right.split(" ")[0]
    except (OSError, IndexError, ValueError):
        return ""
    return found


class GitlabTokens:
    def __init__(self, path: str):
        self.path = path
        self._mutex = threading.RLock()
        self._links: Dict[str, str] = {}
        self._attempts: Dict[str, Dict[str, Any]] = {}
        self._resolved: Dict[str, str] = {}
        self._loaded = False
        # A new token exists only in this process: the disk refused it.
        self.unsaved = False

    # -- what the GitLab clients use ---------------------------------------

    def current(self, configured: str) -> str:
        """The token to use where the config says ``configured``."""
        with self._mutex:
            if configured not in self._resolved:
                token = configured
                try:
                    if not self._loaded:
                        self.reload()
                    token = self._follow(configured)
                except StateUnreadable as ex:
                    self._loaded = True  # once is enough; a 401 reads it again
                    logger.error(
                        "Cannot read the renewed GitLab tokens in %s (%s); using "
                        "the token from the config",
                        self.path,
                        ex,
                    )
                self._resolved[configured] = token
            return self._resolved[configured]

    def recover(self, configured: str, refused: str) -> Optional[str]:
        """The newer token, after GitLab answered 401 to ``refused``.

        A renewal revokes the old token before its successor is known here,
        and another server may have renewed it in the same data directory.
        So this waits for a renewal that is going on and reads the file
        again. ``None`` when there is no newer token. Blocking."""
        token = self.current(configured)
        if token != refused:
            return token
        if not os.path.exists(self.path):
            return None  # a renewal leaves its mark there before it starts
        try:
            try:
                with self.lock(RENEWAL_WAIT_SECONDS):
                    self.reload(locked=True)
            except OSError:  # a read-only directory, or the wait was too long
                self.reload()
        except StateUnreadable:
            return None
        token = self.current(configured)
        return token if token != refused else None

    def _follow(self, token: str) -> str:
        seen = set()
        while (link := _link_id(token)) in self._links and link not in seen:
            seen.add(link)
            token = _open(token, self._links[link])
        return token

    # -- what the renewal uses ---------------------------------------------

    @contextlib.contextmanager
    def lock(self, timeout: float) -> Iterator[None]:
        """Keep every other renewal out, in this and in other processes."""
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        fd = os.open(self.path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            deadline = time.monotonic() + timeout
            while not _try_lock(fd):
                if time.monotonic() >= deadline:
                    raise TimeoutError("another renewal is still running")
                time.sleep(0.05)
            yield  # closing the file releases the lock
        finally:
            os.close(fd)

    def reload(self, *, locked: bool = False) -> None:
        """Take in what the file holds; raises :class:`StateUnreadable`.

        Without the lock, a renewal of this process may be between its own
        reading and writing: the attempts it keeps are then left alone."""
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if data["version"] != VERSION:
                raise StateUnreadable("it was written by a newer version")
            links = {str(k): str(v) for k, v in data["links"].items()}
            attempts = dict(data["attempts"])
        except FileNotFoundError:
            links, attempts = {}, {}
        except OSError as ex:
            raise StateUnreadable(ex.strerror or type(ex).__name__) from ex
        except (ValueError, KeyError, TypeError, AttributeError) as ex:
            raise StateUnreadable("the file is damaged") from ex
        with self._mutex:
            # Links known here stay, even when somebody removed the file.
            self._links = {**links, **self._links}
            if locked or not self._loaded:
                self._attempts = attempts
            self._loaded = True
            self._resolved.clear()

    def check_readable(self, configured: str) -> None:
        """Raise :class:`StateUnreadable` when the chain cannot be followed."""
        with self._mutex:
            self._follow(configured)

    def storage_problem(self) -> Optional[str]:
        """Why a new token would not survive here, or ``None``."""
        folder = os.path.abspath(os.path.dirname(self.path) or ".")
        try:
            os.makedirs(folder, exist_ok=True)
            fd, probe = tempfile.mkstemp(dir=folder, prefix=".gitlab-tokens-")
            try:
                os.write(fd, b"x" * 4096)
                os.fsync(fd)
            finally:
                os.close(fd)
                os.unlink(probe)
        except OSError as ex:
            return (
                f"the data directory {folder} is not writable "
                f"({ex.strerror or type(ex).__name__})"
            )
        kind = filesystem_type(folder)
        if kind in EPHEMERAL_FILESYSTEMS:
            return (
                f"the data directory {folder} is on temporary storage ({kind}) "
                "that is lost with the container or a reboot; mount a volume there"
            )
        return None

    def attempt(self, token: str) -> Optional[Attempt]:
        with self._mutex:
            raw = self._attempts.get(_link_id(token))
        if raw is None:
            return None
        try:
            at = datetime.fromisoformat(raw["at"]).astimezone(timezone.utc)
            return Attempt(at, [str(claim) for claim in raw["claims"]])
        except (ValueError, KeyError, TypeError) as ex:
            raise StateUnreadable("the file is damaged") from ex

    def begin(self, token: str, at: datetime, claims: List[str]) -> None:
        """Record, before the request, that ``token`` is being renewed."""
        with self._mutex:
            self._attempts[_link_id(token)] = {"at": at.isoformat(), "claims": claims}
            self._save()

    def cancel(self, token: str) -> None:
        """GitLab refused: ``token`` is still the valid one."""
        with self._mutex:
            self._attempts.pop(_link_id(token), None)
            self._save()

    def replace(self, token: str, successor: str) -> None:
        """``successor`` took the place of ``token``.

        Every client uses it from here on, also when this raises
        ``OSError`` because it could not be written (see ``save_pending``)."""
        with self._mutex:
            self._links[_link_id(token)] = _seal(token, successor)
            self._attempts.pop(_link_id(token), None)
            self._resolved.clear()
            self.unsaved = True
            self._save()
            self.unsaved = False

    def save_pending(self) -> None:
        """Try again to write a token the disk refused. Raises ``OSError``."""
        with self.lock(5.0), self._mutex:
            links, attempts = self._links, self._attempts
            try:
                self.reload(locked=True)
            except StateUnreadable:
                # Nothing to take over; the live token matters more.
                self._links, self._attempts = links, attempts
            self._attempts = {
                k: v for k, v in self._attempts.items() if k not in self._links
            }
            self._save()
            self.unsaved = False

    def _save(self) -> None:
        state = {"version": VERSION, "links": self._links, "attempts": self._attempts}
        folder = os.path.dirname(self.path) or "."
        # mkstemp makes the file readable and writable by its owner only.
        fd, temporary = tempfile.mkstemp(dir=folder, prefix=".gitlab-tokens-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
        if os.name == "posix":
            # The file is in place; only a power cut right now could undo it.
            with contextlib.suppress(OSError):
                fd = os.open(folder, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)


def _try_lock(fd: int) -> bool:
    try:
        if sys.platform == "win32":
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, PermissionError):
        return False
    return True


_tokens: Optional[GitlabTokens] = None
_tokens_guard = threading.Lock()


def tokens() -> GitlabTokens:
    """The tokens of this process, shared by all its GitLab clients."""
    global _tokens
    with _tokens_guard:
        if _tokens is None:
            _tokens = GitlabTokens(expand_path(STATE_FILE))
        return _tokens
