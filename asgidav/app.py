import asyncio
import logging
import re
import sys
from collections.abc import Awaitable
from http import HTTPStatus
from typing import AsyncIterator, Callable, Optional
from urllib.parse import unquote, urlsplit
from weakref import WeakValueDictionary

from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse
from starlette.requests import ClientDisconnect

from .folder import Folder
from .member import Member
from .patience import Patience
from .reqres import (
    InfiniteDepth,
    PropfindRequest,
    ProppatchRequest,
    propfind,
    proppatch,
)
from .resource import Resource

logger = logging.getLogger(__name__)


def split_path(path: str) -> tuple[str, str]:
    path = path.strip("/")
    parts = path.rsplit("/", 1)
    if len(parts) == 1:
        return "/", parts[0]
    return parts[0], parts[1]


def extract_path_from_destination(destination: str) -> str:
    if destination.startswith(("http://", "https://")):
        # Not ``urlparse``: that cuts a name off at a semicolon.
        path = urlsplit(destination).path
    else:
        path = destination
    return unquote(path)


def parse_range(header: Optional[str]) -> Optional[tuple[int, int]]:
    """The one byte range a ``Range`` header asks for, both ends included.

    An open end is ``-1`` and a negative start counts from the end of the
    file. ``None`` for everything that is answered with the whole file: no
    range, several of them, or one that makes no sense (RFC 9110 14.2).
    """
    match = re.fullmatch(r"bytes=(\d{0,18})-(\d{0,18})", (header or "").strip(), re.A)
    if match is None or match[1] == match[2] == "":
        return None
    if not match[1]:
        # "The last 0 bytes" cannot be served; a start past any end says so.
        return (-int(match[2]) or sys.maxsize), -1
    begin, end = int(match[1]), int(match[2] or -1)
    return None if -1 < end < begin else (begin, end)


async def aclose(content: AsyncIterator[bytes]) -> None:
    """Close a stream that will not be read."""
    close = getattr(content, "aclose", None)
    if close is not None:
        await close()


METHODS = frozenset(
    {
        "GET",
        "HEAD",
        "POST",
        "PUT",
        "DELETE",
        "OPTIONS",
        "PROPFIND",
        "PROPPATCH",
        "COPY",
        "MOVE",
        "MKCOL",
        "LOCK",
        "UNLOCK",
    }
)


def create_app(
    get_member: Callable[[str], Awaitable[Optional[Member]]],
    base_path: str = "",
    passing: Callable[[Exception], bool] = lambda ex: False,
) -> FastAPI:
    async def root() -> Folder:
        res = await get_member("/")
        if not res or not isinstance(res, Folder):
            raise ValueError("/ is not a Folder")
        return res

    common_headers = {
        "DAV": "1, 2",
        "MS-Author-Via": "DAV",
    }

    NOT_FOUND = Response(status_code=HTTPStatus.NOT_FOUND, headers=common_headers)
    CREATED = Response(status_code=HTTPStatus.CREATED.value, headers=common_headers)
    NO_CONTENT = Response(status_code=HTTPStatus.NO_CONTENT, headers=common_headers)

    def CONFLICT(detail: str) -> Response:
        return Response(status_code=HTTPStatus.CONFLICT, content=detail)

    def BAD_REQUEST(detail: str) -> Response:
        return Response(status_code=HTTPStatus.BAD_REQUEST, content=detail)

    def FORBIDDEN(detail: str) -> Response:
        return Response(status_code=HTTPStatus.FORBIDDEN, content=detail)

    def PRECONDITION_FAILED(detail: str) -> Response:
        return Response(status_code=HTTPStatus.PRECONDITION_FAILED, content=detail)

    def mount_relative(server_path: str) -> str:
        """Map a server path (e.g. from ``Destination``) onto a route path.

        The routes see paths relative to where this app is mounted, while a
        ``Destination`` header carries the whole server path.
        """
        base = base_path.rstrip("/")
        if base and (server_path == base or server_path.startswith(f"{base}/")):
            server_path = server_path[len(base) :]
        return server_path.strip("/")

    def is_within(path: str, other: str) -> bool:
        """True when ``path`` is ``other`` or lives somewhere below it."""
        return path == other or path.startswith(f"{other}/")

    app = FastAPI()
    app.add_middleware(Patience, passing=passing)

    @app.exception_handler(ClientDisconnect)
    async def client_disconnected(request: Request, exc: ClientDisconnect):
        # The client hung up while its body was still being read. Nobody is
        # left to answer, so this is not a server error worth a traceback.
        # An aborted upload is worth a line, though: the client log is often
        # the only other trace.
        if request.method == "PUT":
            logger.warning(
                f"Client disconnected during PUT {request.url.path}; "
                f"the upload was cancelled"
            )
        else:
            logger.debug(
                f"Client disconnected during {request.method} {request.url.path}"
            )
        return Response(status_code=HTTPStatus.BAD_REQUEST)

    @app.options(path="/{path:path}")
    async def options():
        return Response(
            status_code=HTTPStatus.OK,
            headers=common_headers
            | {
                "Allow": ", ".join(METHODS),
                "Cache-Control": "no-cache",
            },
        )

    @app.api_route("/{path:path}", methods=["PROPFIND"])
    async def handle_propfind(request: Request, path: str):
        try:
            r = await PropfindRequest.from_request(request)
        except InfiniteDepth:
            return Response(
                '<?xml version="1.0" encoding="utf-8"?>'
                '<D:error xmlns:D="DAV:"><D:propfind-finite-depth/></D:error>',
                status_code=HTTPStatus.FORBIDDEN,
                media_type="application/xml; charset=utf-8",
                headers=common_headers,
            )
        except ValueError as ex:
            logger.info("Malformed PROPFIND for %s: %s", path, ex)
            return BAD_REQUEST("Malformed PROPFIND request.")
        if member := await get_member(path):
            resp = await propfind((member,), r.depth, r.props, base_path)
            return Response(
                resp,
                status_code=HTTPStatus.MULTI_STATUS,
                media_type="application/xml; charset=utf-8",
                headers=common_headers
                | {"Content-Type": "application/xml; charset=utf-8"},
            )
        return NOT_FOUND

    @app.api_route("/{path:path}", methods=["PROPPATCH"])
    async def handle_proppatch(request: Request, path: str):
        """Set properties, in practice the modification time after an upload.

        Clients such as CarotDAV send one after every PUT to carry the
        source file's date over; without this verb they report the whole
        upload as failed although the bytes are already stored.
        """
        try:
            r = await ProppatchRequest.from_request(request)
        except ValueError as ex:
            logger.info("Malformed PROPPATCH body for %s: %s", path, ex)
            return BAD_REQUEST("Malformed PROPPATCH body.")
        if member := await get_member(path):
            resp = await proppatch(member, r.updates, base_path)
            return Response(
                resp,
                status_code=HTTPStatus.MULTI_STATUS,
                media_type="application/xml; charset=utf-8",
                headers=common_headers
                | {"Content-Type": "application/xml; charset=utf-8"},
            )
        return NOT_FOUND

    @app.head("/{path:path}")
    async def head(request: Request, path: str):
        if member := await get_member(path):
            if isinstance(member, Folder):
                return Response(
                    status_code=HTTPStatus.OK,
                    headers=common_headers
                    | {
                        "Content-Type": "httpd/unix-directory",
                        "Last-Modified": Member.unixdate2rfc1123(
                            await member.last_modified()
                        ),
                        "Accept-Ranges": "none",
                    },
                )
            content_length, content_type, last_modified = await asyncio.gather(
                member.content_length(),
                member.content_type(),
                member.last_modified(),
            )
            return Response(
                status_code=HTTPStatus.OK,
                headers=common_headers
                | {
                    "Content-Type": content_type,
                    "Content-Length": str(content_length),
                    "Last-Modified": Member.unixdate2rfc1123(last_modified),
                    "Accept-Ranges": "bytes",
                },
            )
        return NOT_FOUND

    @app.get("/{path:path}")
    async def get(request: Request, path: str):
        member = await get_member(path)
        if member is None:
            return NOT_FOUND
        if not isinstance(member, Resource):
            return Response(
                status_code=HTTPStatus.METHOD_NOT_ALLOWED,
                headers=common_headers | {"Allow": "HEAD, OPTIONS, PROPFIND"},
            )

        asked = parse_range(request.headers.get("Range"))
        begin, end = asked or (0, -1)
        if begin < 0:
            # The last bytes of the file: where they start depends on its size.
            begin = max(0, await member.content_length() + begin)
        content, media_type, last_modified, content_length = await asyncio.gather(
            member.get_content(begin, end),
            member.content_type(),
            member.last_modified(),
            member.content_length(),
        )
        headers = {
            "Last-Modified": Member.unixdate2rfc1123(last_modified),
            "Accept-Ranges": "bytes",
        }
        if asked is not None and begin >= content_length:
            await aclose(content)
            return Response(
                status_code=HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                headers=headers | {"Content-Range": f"bytes */{content_length}"},
            )
        if asked is not None:
            # Clients do ask past the end of a file; the body stops at the
            # last byte that exists, so the headers have to describe that and
            # not what was asked for.
            last = min(end if end != -1 else content_length - 1, content_length - 1)
            headers["Content-Range"] = f"bytes {begin}-{last}/{content_length}"
            headers["Content-Length"] = str(last - begin + 1)
            status_code = HTTPStatus.PARTIAL_CONTENT
        else:
            # Without a length, a client cannot tell a finished download from
            # a truncated one -- and tools that open several ranges at once
            # need it to plan them.
            headers["Content-Length"] = str(content_length)
            status_code = HTTPStatus.OK

        return StreamingResponse(
            content=content,
            status_code=status_code,
            media_type=media_type,
            headers=headers,
        )

    # One upload per path at a time: a second one finds the file the first
    # one created instead of creating it as well.
    path_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def store_body(
        request: Request,
        size: Optional[int],
        store: Callable[[Optional[AsyncIterator[bytes]]], Awaitable[None]],
    ) -> None:
        """Run ``store`` with the request's body, ``None`` for an empty one,
        and stop it when the client goes away.

        That includes a client that sent everything and gave up waiting for
        the answer: it is going to send the file again, and must not find
        the one of this request in its way.
        """
        source = request.stream()
        first = b""
        if size != 0:
            async for first in source:
                if first:
                    break
        if size and not first:
            raise ClientDisconnect()

        received = asyncio.Event()
        gone = asyncio.Event()

        async def body() -> AsyncIterator[bytes]:
            yield first
            try:
                async for chunk in source:
                    if chunk:
                        yield chunk
            except ClientDisconnect:
                # An error here would count as one of the stores. The upload
                # is cancelled below instead.
                gone.set()
                await asyncio.Event().wait()
            received.set()

        async def client_gone() -> None:
            waits = [asyncio.create_task(e.wait()) for e in (received, gone)]
            try:
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for wait in waits:
                    wait.cancel()
            while not gone.is_set():
                if (await request.receive())["type"] == "http.disconnect":
                    gone.set()

        content = body() if first else None
        if content is None:
            async for _ in source:
                pass
            received.set()
        upload = asyncio.ensure_future(store(content))
        watcher = asyncio.create_task(client_gone())
        try:
            await asyncio.wait({upload, watcher}, return_when=asyncio.FIRST_COMPLETED)
            if not upload.done():
                raise ClientDisconnect()
            upload.result()
        finally:
            for task in (upload, watcher):
                task.cancel()
            await asyncio.gather(upload, watcher, return_exceptions=True)

    @app.put("/{path:path}")
    async def put(request: Request, path: str):
        if "Content-Range" in request.headers:
            # RFC 9110 14.5: a part of a file (``curl -C``) must not be
            # stored as if it were the whole one.
            return BAD_REQUEST("Uploading a part of a file is not supported.")
        size: Optional[int] = None
        if (announced := request.headers.get("Content-Length")) is not None:
            if not announced.isdecimal():
                return BAD_REQUEST("Invalid Content-Length.")
            size = int(announced)
        elif "Transfer-Encoding" not in request.headers:
            size = 0
        path = path.strip("/")
        lock = path_locks.setdefault(path, asyncio.Lock())
        async with lock:
            member = await get_member(path)
            if isinstance(member, Resource):
                existing = member

                async def overwrite(content: Optional[AsyncIterator[bytes]]) -> None:
                    await existing.overwrite(content, size)

                await store_body(request, size, overwrite)
                return CREATED
            if member is not None:
                return CONFLICT("Cannot PUT to a directory")
            parent_path, _ = split_path(path)
            if not isinstance(await get_member(parent_path), Folder):
                # RFC 4918 9.7.1: a PUT does not create the collections on
                # the way to the resource.
                return CONFLICT(f"Parent folder {parent_path} does not exist.")
            top = await root()

            async def create(content: Optional[AsyncIterator[bytes]]) -> None:
                await top.create_resource(path, content, size)

            try:
                await store_body(request, size, create)
            except NotImplementedError as e:
                logger.info("Cannot create %s: %s", path, e)
                return FORBIDDEN(f"Cannot create {path}.")
            return CREATED

    @app.delete("/{path:path}")
    async def delete(request: Request, path: str):
        if member := await get_member(path):
            try:
                await member.remove()
            except NotImplementedError as e:
                logger.info("Cannot remove %s: %s", path, e)
                return FORBIDDEN(f"Cannot remove {path}.")
            return NO_CONTENT
        return NOT_FOUND

    @app.api_route("/{path:path}", methods=["MKCOL"])
    async def mkcol(request: Request, path: str):
        async for chunk in request.stream():
            if chunk:
                # RFC 4918 9.3: a body asks for something this server does not
                # know, so the folder it would make is not the one asked for.
                return Response(status_code=HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
        parent_path, folder_name = split_path(path)
        if parent := await get_member(parent_path):
            if not isinstance(parent, Folder):
                return CONFLICT(f"Parent {parent_path} is not a folder.")
            if member := await parent.member(folder_name):
                if isinstance(member, Folder):
                    return CREATED
                return CONFLICT(f"Resource {path} is a file.")
            try:
                await parent.create_folder(folder_name)
            except NotImplementedError as e:
                # RFC 4918 9.3.1: a collection that refuses new members
                # answers 403, not a server error.
                logger.info("Cannot create %s: %s", path, e)
                return FORBIDDEN(f"Cannot create {path}.")
            return CREATED
        return CONFLICT(f"Parent folder {parent_path} does not exist.")

    async def transfer(request: Request, path: str, verb: str) -> Response:
        """Shared body of COPY and MOVE (RFC 4918 9.8 and 9.9).

        Both create ``Destination``, so both answer the same way when
        something stands in its way; they only differ in what happens to
        the source afterwards.
        """
        destination = request.headers.get("Destination")
        if not destination:
            return BAD_REQUEST(f"Destination header is required for {verb}.")
        if not (member := await get_member(path)):
            return NOT_FOUND

        # A folder may be written with a slash at the end; the name it gives
        # to what is put there does not have one.
        dest_path = extract_path_from_destination(destination).rstrip("/")
        source, target = path.strip("/"), mount_relative(dest_path)
        if source == target:
            return FORBIDDEN("Source and destination are the same.")
        if is_within(target, source):
            done = "moved" if verb == "MOVE" else "copied"
            return CONFLICT(f"{path} cannot be {done} into itself.")
        if is_within(source, target):
            # Overwriting an ancestor would delete the source along with it.
            return CONFLICT(f"{path} cannot replace one of its own parents.")

        parent_path, _ = split_path(target)
        parent = await get_member(parent_path)
        if not isinstance(parent, Folder):
            return CONFLICT(f"Parent folder {parent_path} does not exist.")

        try:
            # Before anything is removed to make room for it.
            await member.check_transfer(target)
        except NotImplementedError as e:
            logger.info("Cannot %s %s to %s: %s", verb, path, target, e)
            return FORBIDDEN(f"Cannot {verb.lower()} {path} to {target}: {e}.")

        # An existing destination is replaced unless the client sent
        # "Overwrite: F". Clients that save by writing a temporary file and
        # renaming it over the original rely on this.
        existing = await get_member(target)
        if existing is not None:
            if request.headers.get("Overwrite", "T").strip().upper() == "F":
                return PRECONDITION_FAILED(f"{target} already exists.")
            await existing.remove()

        if verb == "MOVE":
            await member.move_to(dest_path)
        elif (
            isinstance(member, Folder)
            and request.headers.get("Depth", "infinity").strip() == "0"
        ):
            # RFC 4918 9.8.3: the folder itself, without what is in it.
            await parent.create_folder(split_path(target)[1])
        else:
            await member.copy_to(dest_path)
        return NO_CONTENT if existing is not None else CREATED

    @app.api_route("/{path:path}", methods=["COPY"])
    async def copy(request: Request, path: str):
        return await transfer(request, path, "COPY")

    @app.api_route("/{path:path}", methods=["MOVE"])
    async def move(request: Request, path: str):
        return await transfer(request, path, "MOVE")

    @app.api_route("/{full_path:path}", methods=["LOCK"])
    async def lock_handler(full_path: str):
        LOCK_TOKEN = "opaquelocktoken:dummy-lock-id"  # noqa: S105

        return Response(
            status_code=200,
            headers={
                "Content-Type": "application/xml",
                "Lock-Token": f"<{LOCK_TOKEN}>",
            },
            content=f"""
            <D:prop xmlns:D="DAV:">
                <D:lockdiscovery>
                    <D:activelock>
                        <D:locktype><D:write/></D:locktype>
                        <D:lockscope><D:exclusive/></D:lockscope>
                        <D:depth>Infinity</D:depth>
                        <D:owner><D:href>/</D:href></D:owner>
                        <D:timeout>Second-3600</D:timeout>
                        <D:locktoken><D:href>{LOCK_TOKEN}</D:href></D:locktoken>
                    </D:activelock>
                </D:lockdiscovery>
            </D:prop>
            """.strip(),
        )

    @app.api_route("/{full_path:path}", methods=["UNLOCK"])
    async def unlock_handler(full_path: str):
        return Response(status_code=204)

    return app
