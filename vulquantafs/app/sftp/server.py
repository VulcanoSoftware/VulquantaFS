import asyncio
import contextlib
import functools
import logging
import os.path
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    List,
    Optional,
    TypeVar,
    Union,
    cast,
)

import asyncssh
from asyncssh import SFTPAttrs, SFTPName
from asyncssh.constants import (
    ACE4_APPEND_DATA,
    ACE4_READ_DATA,
    ACE4_WRITE_DATA,
    FXF_ACCESS_DISPOSITION,
    FXF_APPEND,
    FXF_APPEND_DATA,
    FXF_CREAT,
    FXF_CREATE_NEW,
    FXF_CREATE_TRUNCATE,
    FXF_EXCL,
    FXF_OPEN_OR_CREATE,
    FXF_READ,
    FXF_TRUNC,
    FXF_TRUNCATE_EXISTING,
    FXF_WRITE,
)

from vulquantafs.auth.basic import authenticate, without_blocking
from vulquantafs.auth.user import AdminUser, ReadonlyUser, User
from vulquantafs.config import Config, SFTPRateLimitConfig
from vulquantafs.core import Client, Clients, Ops
from vulquantafs.core.model import FileStat, TGFSDirectory
from vulquantafs.errors import (
    DirectoryIsNotEmpty,
    FileOrDirectoryAlreadyExists,
    FileOrDirectoryDoesNotExist,
    InvalidName,
    InvalidPath,
)

from .attrs import dir_attrs, file_attrs, root_attrs
from .handles import HandleClosedError, ReadHandle, WriteHandle
from .kex import is_post_quantum, report_negotiated
from .login_limit import LoginLimiter
from .paths import ResolvedPath, normalize, resolve

logger = logging.getLogger(__name__)

# The connection-level key under which the authenticated user is stashed so
# the SFTP session -- created later, per channel -- can pick it up again.
USER_INFO_KEY = "vulquantafs_user"

T = TypeVar("T")


_LOGGED_ATTR = "_vulquantafs_sftp_logged"


def _to_sftp_error(ex: Exception) -> asyncssh.SFTPError:
    if isinstance(ex, FileOrDirectoryDoesNotExist):
        return asyncssh.SFTPNoSuchFile(str(ex))
    if isinstance(ex, FileOrDirectoryAlreadyExists):
        return asyncssh.SFTPFailure(str(ex))
    if isinstance(ex, DirectoryIsNotEmpty):
        return asyncssh.SFTPFailure(str(ex))
    if isinstance(ex, (InvalidName, InvalidPath)):
        return asyncssh.SFTPFailure(str(ex))
    if isinstance(ex, HandleClosedError):
        logger.debug("SFTP request on a closed handle: %s", ex)
    elif getattr(ex, _LOGGED_ATTR, False):
        # A failed upload stores its error and hands the very same exception
        # to every request that was in flight (a pipelining client has more
        # than a hundred). One traceback says it all.
        logger.debug("SFTP request failed with an already logged error: %s", ex)
    else:
        logger.exception("Unexpected error while serving an SFTP request")
        with contextlib.suppress(Exception):  # an exception without a __dict__
            setattr(ex, _LOGGED_ATTR, True)
    return asyncssh.SFTPFailure(str(ex) or ex.__class__.__name__)


def translate_errors(
    func: Callable[..., Awaitable[T]],
) -> Callable[..., Awaitable[T]]:
    """Turn VulquantaFS exceptions into the SFTP status codes clients understand."""

    @functools.wraps(func)
    async def wrapper(*args: Any, **kwargs: Any) -> T:
        try:
            return await func(*args, **kwargs)
        except asyncssh.SFTPError:
            raise
        except Exception as ex:
            raise _to_sftp_error(ex) from ex

    return wrapper


class TGFSSSHServer(asyncssh.SSHServer):
    """Authenticates SSH connections against the very same users as WebDAV.

    Password authentication goes through :func:`vulquantafs.auth.basic.authenticate`,
    so the ``readonly`` flag and the anonymous fallback behave exactly as
    they do over HTTP. Public key authentication is only offered when an
    ``authorized_keys_dir`` is configured, and the user still has to be
    listed in ``vulquantafs.users`` so the readonly flag keeps applying.
    """

    def __init__(self, config: Config, limiter: Optional[LoginLimiter] = None):
        self._config = config
        self._limiter = limiter or LoginLimiter(SFTPRateLimitConfig())
        self._conn: Optional[asyncssh.SSHServerConnection] = None
        self._username = ""
        self._kex_algorithm: Optional[str] = None

    def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
        self._conn = conn
        report_negotiated(conn, self._key_exchange_done)

    def _key_exchange_done(self, algorithm: str) -> None:
        # Long connections change keys regularly, nearly always the same way.
        if algorithm != self._kex_algorithm:
            self._kex_algorithm = algorithm
            logger.info(
                "SFTP connection from %s: key exchange %s (%s)",
                self._client_addr(),
                algorithm,
                "post-quantum" if is_post_quantum(algorithm) else "not post-quantum",
            )

    def connection_lost(self, exc: Optional[Exception]) -> None:
        if exc:
            # A client without any algorithm in common ends up here as well,
            # and its user would like to know why.
            level = (
                logging.INFO
                if isinstance(exc, asyncssh.KeyExchangeFailed)
                else logging.DEBUG
            )
            # The text may repeat what the client sent, which can be anything.
            logger.log(
                level,
                "SFTP connection from %s lost: %s",
                self._client_addr(),
                ascii(str(exc)[:500]),
            )

    def begin_auth(self, username: str) -> bool:
        self._username = username
        if not self._config.vulquantafs.users:
            # No users configured means anonymous read-only access, the same
            # deal the HTTP side offers.
            self._remember(ReadonlyUser("anonymous"))
            return False
        return True

    def password_auth_supported(self) -> bool:
        return True

    def auth_completed(self) -> None:
        if self._config.vulquantafs.users:
            self._limiter.logged_in(self._client_addr(), self._username)

    async def validate_password(self, username: str, password: str) -> bool:
        async with self._limiter.attempt(self._client_addr(), username) as attempt:
            if attempt is None:
                logger.debug("SFTP password of %r refused: too many failures", username)
                return False
            try:
                user = await without_blocking(authenticate, username, password)
            except Exception as ex:
                # The name comes from the client: quoted, so it cannot fake a
                # line of its own in the log.
                logger.info(
                    "SFTP password authentication failed for %r from %s (%s)",
                    username,
                    self._client_addr(),
                    type(ex).__name__,
                )
                return False
            attempt.succeeded = True
        self._remember(user)
        return True

    def public_key_auth_supported(self) -> bool:
        return bool(self._config.vulquantafs.sftp.authorized_keys_dir)

    def validate_public_key(self, username: str, key: asyncssh.SSHKey) -> bool:
        user = self._user_from_config(username)
        if user is None:
            return False

        authorized_keys = self._load_authorized_keys(username)
        if authorized_keys is None:
            return False

        # This runs before the client has proven that it holds the private key;
        # asyncssh checks the signature and only then lets it in.
        client_addr = self._client_addr()
        if all(
            entry.validate(key, "", client_addr) is None for entry in authorized_keys
        ):
            logger.info("SFTP public key rejected for %s", username)
            return False

        self._remember(user)
        return True

    def _remember(self, user: User) -> None:
        if self._conn is not None:
            self._conn.set_extra_info(**{USER_INFO_KEY: user})

    def _client_addr(self) -> str:
        if self._conn is None:
            return ""
        peername = self._conn.get_extra_info("peername")
        return str(peername[0]) if peername else ""

    def _user_from_config(self, username: str) -> Optional[User]:
        user_cfg = self._config.vulquantafs.users.get(username)
        if user_cfg is None:
            return None
        return ReadonlyUser(username) if user_cfg.readonly else AdminUser(username)

    def _load_authorized_keys(
        self, username: str
    ) -> Optional[List[asyncssh.SSHAuthorizedKeys]]:
        directory = self._config.vulquantafs.sftp.authorized_keys_dir
        if not directory:
            return None

        # The username is a config key, never a client-supplied string, but
        # keep it to a bare filename anyway so no path can be traversed.
        if os.path.basename(username) != username:
            logger.info("No authorized_keys for %r: not a file name", username)
            return None
        path = os.path.join(directory, username)
        try:
            with open(path, encoding="utf-8", errors="replace") as file:
                lines = file.read().splitlines()
        except OSError as ex:
            logger.info("No usable authorized_keys for %s (%s): %s", username, path, ex)
            return None

        # One by one, as OpenSSH does: a line that is damaged or has a key
        # type or option asyncssh does not know must not disable the others.
        keys = []
        for number, line in enumerate(lines, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                keys.append(asyncssh.import_authorized_keys(line))
            except Exception:
                logger.warning(
                    "Line %d of %s is not a usable public key; skipped", number, path
                )
        return keys


class TGFSSFTPServer(asyncssh.SFTPServer):
    """Serves the VulquantaFS tree over SFTP.

    The layout matches the WebDAV one exactly: the root is a synthetic
    directory holding one entry per configured client, and everything below
    it is that client's tree. Both interfaces go through :class:`Ops`, so
    encryption, mirroring and task tracking behave identically here.
    """

    def __init__(
        self,
        chan: asyncssh.SSHServerChannel,
        clients: Clients,
        config: Config,
        active_writes: Optional[set[ResolvedPath]] = None,
    ):
        super().__init__(chan)
        self._channel = chan
        self._clients = clients
        self._config = config
        self._user: User = chan.get_extra_info(USER_INFO_KEY) or ReadonlyUser(
            "anonymous"
        )
        self._handles: List[Union[ReadHandle, WriteHandle]] = []
        self._active_writes = set() if active_writes is None else active_writes
        self._write_paths: dict[WriteHandle, ResolvedPath] = {}

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------

    @property
    def _readonly(self) -> bool:
        return self._user.readonly

    def _require_write(self) -> None:
        if self._readonly:
            raise asyncssh.SFTPPermissionDenied(
                "You do not have permission to perform this action"
            )

    def _client(self, name: str) -> Client:
        try:
            return self._clients[name]
        except KeyError:
            raise asyncssh.SFTPNoSuchFile(f"No such client: {name}") from None

    def _ops(self, resolved: ResolvedPath) -> Ops:
        return Ops(self._client(resolved.client_name))

    def _dir(self, resolved: ResolvedPath) -> TGFSDirectory:
        client = self._client(resolved.client_name)
        if resolved.is_client_root:
            return client.dir_api.root
        return Ops(client).cd(resolved.relative)

    async def _file_attrs(self, resolved: ResolvedPath) -> SFTPAttrs:
        client = self._client(resolved.client_name)
        fr = Ops(client).stat_file(resolved.relative)
        # The stat API reports the logical size: with encryption on that is
        # the plaintext length, which is what the client will get. It is the
        # same answer a WebDAV listing gives, configured by ``listing``.
        return self._file_entry_attrs(await client.file_api.stats.get(fr))

    def _file_entry_attrs(self, stat: Optional[FileStat]) -> SFTPAttrs:
        if stat is None or not stat.known:
            # An absent size is not a zero-byte file. Preserve the file type
            # and access bits so a client can still operate on the entry.
            return file_attrs(None, None, None, self._readonly)
        return file_attrs(
            size=stat.size,
            created_ms=stat.created_at,
            modified_ms=stat.modified_at,
            readonly=self._readonly,
        )

    def _dir_entry_attrs(self, directory: TGFSDirectory) -> SFTPAttrs:
        return dir_attrs(
            created_ms=directory.created_at_timestamp,
            modified_ms=directory.modified_at_timestamp,
            readonly=self._readonly,
        )

    async def _attrs_of(self, resolved: ResolvedPath) -> SFTPAttrs:
        if resolved.is_root:
            return root_attrs(self._readonly)
        try:
            return self._dir_entry_attrs(self._dir(resolved))
        except FileOrDirectoryDoesNotExist:
            pass
        return await self._file_attrs(resolved)

    # ------------------------------------------------------------------
    # metadata
    # ------------------------------------------------------------------

    def realpath(self, path: bytes) -> bytes:
        return normalize(path).encode("utf-8", "surrogateescape")

    @translate_errors
    async def stat(self, path: bytes) -> SFTPAttrs:
        return await self._attrs_of(resolve(path))

    @translate_errors
    async def lstat(self, path: bytes) -> SFTPAttrs:
        # There are no symlinks in this filesystem, so lstat is just stat.
        return await self._attrs_of(resolve(path))

    @translate_errors
    async def fstat(self, file_obj: object) -> SFTPAttrs:
        if isinstance(file_obj, ReadHandle):
            return file_attrs(file_obj.size, 0, 0, self._readonly)
        if isinstance(file_obj, WriteHandle):
            return file_attrs(file_obj.size, 0, 0, self._readonly)
        raise asyncssh.SFTPInvalidHandle("Invalid file handle")

    @translate_errors
    async def setstat(self, path: bytes, attrs: SFTPAttrs) -> None:
        # Ownership, modes and timestamps are not stored. Refusing here would
        # abort otherwise fine transfers -- `sftp put` and rsync set them on
        # every upload -- so accept and ignore, as the WebDAV side does.
        self._require_write()
        if attrs.size is None:
            return
        # A size is not decoration, though: it cuts the file off.
        resolved = resolve(path)
        if resolved.is_root or resolved.is_client_root or self._is_dir(resolved):
            raise asyncssh.SFTPFailure(f"{resolved.as_global()} is a directory")
        current = (await self._file_attrs(resolved)).size
        if current == attrs.size:
            return
        if attrs.size != 0:
            raise asyncssh.SFTPOpUnsupported("A file can only be emptied, not resized")
        if resolved in self._active_writes:
            raise asyncssh.SFTPFailure(
                f"{resolved.as_global()} is already being written"
            )
        await self._ops(resolved).truncate(resolved.relative)

    async def lsetstat(self, path: bytes, attrs: SFTPAttrs) -> None:
        # Never leave this one to asyncssh: its own version changes the file
        # of that name on the disk of this server. There are no symlinks here.
        await self.setstat(path, attrs)

    def map_path(self, path: bytes) -> bytes:
        # What asyncssh calls before it touches the disk of this server, in
        # every operation that is not replaced here. Nothing may get there.
        raise asyncssh.SFTPOpUnsupported("Not supported")

    @translate_errors
    async def fsetstat(self, file_obj: object, attrs: SFTPAttrs) -> None:
        self._require_write()
        if attrs.size is None:
            return
        if isinstance(file_obj, WriteHandle):
            size: Optional[int] = await file_obj.size_when_closed()
        else:
            size = getattr(file_obj, "size", None)
        if attrs.size != size:
            raise asyncssh.SFTPOpUnsupported("An open file cannot be resized")

    def fsync(self, file_obj: object) -> None:
        # An upload is stored as a whole, and CLOSE is what reports whether
        # that worked; an error here would make clients drop a good upload.
        if not isinstance(file_obj, (ReadHandle, WriteHandle)):
            raise asyncssh.SFTPInvalidHandle("Invalid file handle")

    def statvfs(self, path: bytes) -> asyncssh.SFTPVFSAttrs:
        return self._vfs_attrs()

    def fstatvfs(self, file_obj: object) -> asyncssh.SFTPVFSAttrs:
        return self._vfs_attrs()

    @staticmethod
    def _vfs_attrs() -> asyncssh.SFTPVFSAttrs:
        # Telegram imposes no meaningful quota we could report, but clients
        # do ask before uploading, so answer with a plausible, roomy volume.
        block_size = 4096
        blocks = 1 << 40
        return asyncssh.SFTPVFSAttrs(
            bsize=block_size,
            frsize=block_size,
            blocks=blocks,
            bfree=blocks,
            bavail=blocks,
            files=1 << 30,
            ffree=1 << 30,
            favail=1 << 30,
            fsid=0,
            flags=0,
            namemax=255,
        )

    def readlink(self, path: bytes) -> bytes:
        raise asyncssh.SFTPOpUnsupported("Symbolic links are not supported")

    def symlink(self, oldpath: bytes, newpath: bytes) -> None:
        raise asyncssh.SFTPOpUnsupported("Symbolic links are not supported")

    def link(self, oldpath: bytes, newpath: bytes) -> None:
        raise asyncssh.SFTPOpUnsupported("Hard links are not supported")

    # ------------------------------------------------------------------
    # directory listing
    # ------------------------------------------------------------------

    async def scandir(self, path: bytes) -> AsyncIterator[SFTPName]:
        try:
            resolved = resolve(path)
            entries = await self._list(resolved)
        except asyncssh.SFTPError:
            raise
        except Exception as ex:
            raise _to_sftp_error(ex) from ex

        for entry in entries:
            yield entry

    async def _list(self, resolved: ResolvedPath) -> List[SFTPName]:
        if resolved.is_root:
            here = root_attrs(self._readonly)
            entries = [self._name(".", here), self._name("..", here)]
            for name, client in self._clients.items():
                entries.append(
                    self._name(name, self._dir_entry_attrs(client.dir_api.root))
                )
            return entries

        directory = self._dir(resolved)
        here = self._dir_entry_attrs(directory)
        entries = [self._name(".", here), self._name("..", here)]

        for sub in directory.find_dirs():
            entries.append(self._name(sub.name, self._dir_entry_attrs(sub)))

        # A copy: the folder can change while the entries are looked up.
        file_refs = list(directory.find_files())
        threshold = self._config.vulquantafs.sftp.fast_readdir_min_files
        if threshold and len(file_refs) >= threshold:
            client = self._client(resolved.client_name)
            stats = await client.file_api.stats.get_stored_listing(directory, file_refs)
            entries.extend(
                self._name(ref.name, self._file_entry_attrs(stat))
                for ref, stat in zip(file_refs, stats)
            )
            missing = stats.count(None)
            if missing:
                logger.info(
                    "SFTP READDIR: listed %d files without fetching %d missing stats",
                    len(file_refs),
                    missing,
                )
            return entries

        attrs = await asyncio.gather(
            *(self._file_attrs(resolved.child(fr.name)) for fr in file_refs),
            return_exceptions=True,
        )
        for file_ref, attr in zip(file_refs, attrs):
            if isinstance(attr, FileOrDirectoryDoesNotExist):
                continue  # removed in the meantime
            if isinstance(attr, BaseException):
                # A single unreadable descriptor must not blank out the whole
                # listing; show the entry with an unknown size instead.
                logger.warning(
                    "Could not read metadata of %s: %s",
                    resolved.child(file_ref.name).as_global(),
                    attr,
                )
                # No size rather than zero, which would make a client that
                # compares sizes send the file again.
                attr = self._file_entry_attrs(None)
            entries.append(self._name(file_ref.name, cast(SFTPAttrs, attr)))

        return entries

    @staticmethod
    def _name(filename: str, attrs: SFTPAttrs) -> SFTPName:
        encoded = filename.encode("utf-8", "surrogateescape")
        # FileZilla parses the SFTP v3 display field for sizes. A Unix
        # longname needs a numeric size, so use the MLSD form it also
        # understands: a file with no size or timestamp fact.
        longname = b"type=file; " + encoded if attrs.size is None else b""
        return SFTPName(filename=encoded, longname=longname, attrs=attrs)

    # ------------------------------------------------------------------
    # file access
    # ------------------------------------------------------------------

    @translate_errors
    async def open(self, path: bytes, pflags: int, attrs: SFTPAttrs) -> object:
        resolved = resolve(path)
        if resolved.is_root or resolved.is_client_root or self._is_dir(resolved):
            raise asyncssh.SFTPFailure(f"{resolved.as_global()} is a directory")

        if pflags & (FXF_WRITE | FXF_APPEND):
            return await self._open_for_write(resolved, pflags)
        return await self._open_for_read(resolved)

    @translate_errors
    async def open56(
        self, path: bytes, desired_access: int, flags: int, attrs: SFTPAttrs
    ) -> object:
        # SFTPv5+ replaced pflags with an access mask plus a disposition.
        # Fold it back so there is a single open implementation.
        return await self.open(path, _pflags_from_v56(desired_access, flags), attrs)

    async def _open_for_read(self, resolved: ResolvedPath) -> ReadHandle:
        handle = await self._reader(resolved)
        self._handles.append(handle)
        return handle

    async def _reader(self, resolved: ResolvedPath) -> ReadHandle:
        client = self._client(resolved.client_name)
        ops = Ops(client)
        fr = ops.stat_file(resolved.relative)
        fd = await client.file_api.desc(fr)
        # A descriptor that could not be read must fail the open: a handle
        # of size zero answers every read with EOF, which turned a store
        # outage into successful downloads of empty files.
        client.file_api.ensure_readable(fr, fd)
        size = await client.fc_repo.content_length(fd.get_latest_version())
        return ReadHandle(
            ops=ops,
            path=resolved.relative,
            name=resolved.basename,
            size=size,
        )

    async def _open_for_write(self, resolved: ResolvedPath, pflags: int) -> WriteHandle:
        self._require_write()

        if pflags & FXF_APPEND:
            raise asyncssh.SFTPOpUnsupported(
                "Appending to an existing file is not supported"
            )

        ops = Ops(self._client(resolved.client_name))
        exists = await self._exists(ops, resolved)

        if exists and pflags & FXF_EXCL:
            raise asyncssh.SFTPFailure(f"{resolved.as_global()} already exists")
        if not exists and not pflags & FXF_CREAT:
            raise asyncssh.SFTPNoSuchFile(f"{resolved.as_global()} does not exist")

        if not exists:
            ops.cd(os.path.dirname(resolved.relative))
        if resolved in self._active_writes:
            raise asyncssh.SFTPFailure(
                f"{resolved.as_global()} is already being written"
            )

        # Claim the path only in the SFTP server. Publishing an empty file at
        # OPEN leaves a false overwrite target when the transfer aborts after
        # any bytes have arrived. The upload creates a real file after EOF.
        sftp_cfg = self._config.vulquantafs.sftp
        handle = WriteHandle(
            ops=ops,
            path=resolved.relative,
            buffer_max_bytes=sftp_cfg.upload_buffer_size_bytes,
            buffer_dir=sftp_cfg.upload_buffer_dir,
            max_gap_bytes=sftp_cfg.max_ahead_gap_bytes,
            wait_disconnected=self._channel.wait_closed,
            create_empty_on_close=not exists,
            truncate_on_close=exists and bool(pflags & FXF_TRUNC),
            journal_file_ref=True,
            # Without TRUNC the client changes a part of the file, or resumes an
            # upload: what it does not write stays as it was.
            original=(
                functools.partial(self._reader, resolved)
                if exists and not pflags & FXF_TRUNC
                else None
            ),
        )
        self._active_writes.add(resolved)
        self._write_paths[handle] = resolved
        self._handles.append(handle)
        return handle

    def _is_dir(self, resolved: ResolvedPath) -> bool:
        try:
            self._dir(resolved)
        except FileOrDirectoryDoesNotExist:
            return False
        return True

    @staticmethod
    async def _exists(ops: Ops, resolved: ResolvedPath) -> bool:
        try:
            ops.stat_file(resolved.relative)
        except FileOrDirectoryDoesNotExist:
            return False
        return True

    @translate_errors
    async def read(self, file_obj: object, offset: int, size: int) -> bytes:
        if not isinstance(file_obj, ReadHandle):
            raise asyncssh.SFTPFailure("File is not open for reading")
        return await file_obj.read(offset, size)

    @translate_errors
    async def write(self, file_obj: object, offset: int, data: bytes) -> int:
        self._require_write()
        if not isinstance(file_obj, WriteHandle):
            raise asyncssh.SFTPFailure("File is not open for writing")
        await file_obj.write(offset, data)
        return len(data)

    @translate_errors
    async def close(self, file_obj: object) -> None:
        if not isinstance(file_obj, (ReadHandle, WriteHandle)):
            return
        try:
            if isinstance(file_obj, WriteHandle) and self._session_is_ending():
                # asyncssh closes every handle that is still open when the
                # session goes away -- through this very method, *before*
                # it calls exit(). To the handle that looks like the
                # client finishing its upload, so it would commit whatever
                # arrived as a complete file (the log showed a 1 GB upload
                # cut off at 105 MB stored as a finished version, after
                # which FileZilla resumed from that size). A transfer the
                # client dropped is aborted, never committed.
                await file_obj.abort()
                return
            await file_obj.close()
        finally:
            self._release_write(file_obj)
            if file_obj in self._handles:
                self._handles.remove(file_obj)

    # ------------------------------------------------------------------
    # mutations
    # ------------------------------------------------------------------

    @translate_errors
    async def mkdir(self, path: bytes, attrs: SFTPAttrs) -> None:
        self._require_write()
        resolved = resolve(path)
        if resolved.is_root or resolved.is_client_root:
            raise asyncssh.SFTPPermissionDenied(
                "Clients are configured, not created over SFTP"
            )
        await self._ops(resolved).mkdir(resolved.relative, parents=False)

    @translate_errors
    async def rmdir(self, path: bytes) -> None:
        self._require_write()
        resolved = resolve(path)
        if resolved.is_root or resolved.is_client_root:
            raise asyncssh.SFTPPermissionDenied(
                "Clients are configured, not removed over SFTP"
            )
        await self._ops(resolved).rm_dir(resolved.relative, recursive=False)

    @translate_errors
    async def remove(self, path: bytes) -> None:
        self._require_write()
        resolved = resolve(path)
        if resolved.is_root or resolved.is_client_root:
            raise asyncssh.SFTPPermissionDenied("Cannot remove a client root")
        await self._ops(resolved).rm_file(resolved.relative)

    @translate_errors
    async def rename(self, oldpath: bytes, newpath: bytes) -> None:
        # Plain SFTP rename never replaces anything (draft-ietf-secsh-filexfer
        # 6.5): an existing target is an error.
        await self._rename(oldpath, newpath, overwrite=False)

    @translate_errors
    async def posix_rename(self, oldpath: bytes, newpath: bytes) -> None:
        # posix-rename@openssh.com (and RENAME with FXR_OVERWRITE from v5 on)
        # follows rename(2): an existing target is replaced. sshfs, rclone
        # and editors save through it by renaming a temporary file over the
        # original.
        await self._rename(oldpath, newpath, overwrite=True)

    async def _rename(self, oldpath: bytes, newpath: bytes, overwrite: bool) -> None:
        self._require_write()
        source, target = resolve(oldpath), resolve(newpath)

        if source.is_root or source.is_client_root:
            raise asyncssh.SFTPPermissionDenied("Cannot rename a client root")
        if target.is_root or target.is_client_root:
            raise asyncssh.SFTPFailure("Cannot overwrite a client root")
        if source.client_name != target.client_name:
            raise asyncssh.SFTPOpUnsupported("Moving between clients is not supported")

        ops = self._ops(source)
        source_is_dir = self._is_dir(source)
        if not source_is_dir:
            # Raises FileOrDirectoryDoesNotExist when there is nothing to move.
            ops.stat_file(source.relative)

        if source.relative == target.relative:
            # rename(2) onto itself succeeds without doing anything.
            return
        if _is_within(target.relative, source.relative):
            raise asyncssh.SFTPFailure(
                f"{source.as_global()} cannot be moved into itself"
            )

        target_is_dir = self._is_dir(target)
        if target_is_dir or await self._exists(ops, target):
            if not overwrite:
                raise asyncssh.SFTPFileAlreadyExists(
                    f"{target.as_global()} already exists"
                )
            await self._remove_rename_target(
                ops, source, target, source_is_dir, target_is_dir
            )

        if source_is_dir:
            await ops.mv_dir(source.relative, target.relative)
        else:
            await ops.mv_file(source.relative, target.relative)

    async def _remove_rename_target(
        self,
        ops: Ops,
        source: ResolvedPath,
        target: ResolvedPath,
        source_is_dir: bool,
        target_is_dir: bool,
    ) -> None:
        """Clear the way for a replacing rename, the way rename(2) does.

        A file only replaces a file and a directory only an empty directory;
        a non-empty directory is never removed as a side effect of a rename.
        """
        if source_is_dir and not target_is_dir:
            raise asyncssh.SFTPNotADirectory(f"{target.as_global()} is not a directory")
        if not source_is_dir and target_is_dir:
            raise asyncssh.SFTPFileIsADirectory(f"{target.as_global()} is a directory")
        if target_is_dir:
            if _is_within(source.relative, target.relative):
                # Only reachable with a non-empty target, but say why.
                raise asyncssh.SFTPDirNotEmpty(
                    f"{target.as_global()} contains {source.as_global()}"
                )
            directory = self._dir(target)
            if directory.find_dirs() or directory.find_files():
                raise asyncssh.SFTPDirNotEmpty(f"{target.as_global()} is not empty")
            await ops.rm_dir(target.relative, recursive=False)
        else:
            await ops.rm_file(target.relative)

    # ------------------------------------------------------------------
    # session teardown
    # ------------------------------------------------------------------

    def _session_is_ending(self) -> bool:
        """True once the SSH channel is going away (client dropped, timed
        out or disconnected), as opposed to the client asking to close one
        handle on a live session."""
        try:
            return bool(self._channel.is_closing())
        except Exception:  # pragma: no cover - a channel that cannot tell
            return False

    async def exit(self) -> None:
        # Anything still open was not closed by the client, so the transfer
        # was cut short: drop buffered uploads rather than committing a
        # truncated file.
        handles, self._handles = self._handles, []
        for handle in handles:
            try:
                if isinstance(handle, WriteHandle):
                    await handle.abort()
                else:
                    await handle.close()
            except Exception as ex:  # pragma: no cover - best effort cleanup
                logger.debug("Failed to clean up an SFTP handle: %s", ex)
            finally:
                self._release_write(handle)

    def _release_write(self, handle: Union[ReadHandle, WriteHandle]) -> None:
        if isinstance(handle, WriteHandle):
            if (path := self._write_paths.pop(handle, None)) is not None:
                self._active_writes.discard(path)


def _is_within(path: str, other: str) -> bool:
    """True when ``path`` is ``other`` or lives somewhere below it."""
    return path == other or path.startswith(f"{other.rstrip('/')}/")


def _pflags_from_v56(desired_access: int, flags: int) -> int:
    pflags = 0
    if desired_access & ACE4_READ_DATA:
        pflags |= FXF_READ
    if desired_access & (ACE4_WRITE_DATA | ACE4_APPEND_DATA):
        pflags |= FXF_WRITE
    if desired_access & ACE4_APPEND_DATA or flags & FXF_APPEND_DATA:
        pflags |= FXF_APPEND

    disposition = flags & FXF_ACCESS_DISPOSITION
    if disposition == FXF_CREATE_NEW:
        pflags |= FXF_CREAT | FXF_EXCL
    elif disposition == FXF_CREATE_TRUNCATE:
        pflags |= FXF_CREAT | FXF_TRUNC
    elif disposition == FXF_OPEN_OR_CREATE:
        pflags |= FXF_CREAT
    elif disposition == FXF_TRUNCATE_EXISTING:
        pflags |= FXF_TRUNC

    return pflags


def make_sftp_factory(
    clients: Clients, config: Config
) -> Callable[[asyncssh.SSHServerChannel], TGFSSFTPServer]:
    active_writes: set[ResolvedPath] = set()

    def factory(chan: asyncssh.SSHServerChannel) -> TGFSSFTPServer:
        return TGFSSFTPServer(chan, clients, config, active_writes)

    return factory


def make_server_factory(config: Config) -> Callable[[], TGFSSSHServer]:
    limiter = LoginLimiter(config.vulquantafs.sftp.rate_limit)

    def factory() -> TGFSSSHServer:
        return TGFSSSHServer(config, limiter)

    return factory


__all__ = [
    "TGFSSFTPServer",
    "TGFSSSHServer",
    "make_server_factory",
    "make_sftp_factory",
]
