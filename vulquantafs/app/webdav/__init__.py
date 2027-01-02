from typing import Optional

from fastapi import Request, Response

from asgidav.app import METHODS, create_app
from asgidav.member import Member
from vulquantafs.app.fs_cache import FSCache, gfc
from vulquantafs.app.utils import split_global_path
from vulquantafs.core import Clients
from vulquantafs.errors import (
    DirectoryIsNotEmpty,
    FileOrDirectoryAlreadyExists,
    FileOrDirectoryDoesNotExist,
    InvalidName,
    InvalidPath,
    TechnicalError,
    TemporaryError,
    is_unreachable,
)

from .folder import Folder, RootFolder


async def _get_member(path: str, clients: Clients) -> Optional[Member]:
    if path == "" or path == "/":
        folders = {
            client_name: Folder("/", clients[client_name])
            for client_name in clients.keys()
        }
        return RootFolder(folders)

    client_name, sub_path = split_global_path(path)

    # Anything outside a configured file system (a browser asking for
    # /webdav/favicon.ico, a typo) is simply not found.
    if (client := clients.get(client_name)) is None:
        return None
    root = Folder("/", client)

    if res := await root.member(sub_path.lstrip("/")):
        return res
    return None


def create_webdav_app(clients: Clients, base_path: str = ""):
    for name, client in clients.items():
        cache = FSCache()
        cache.set("/", Folder("/", client))
        gfc[name] = cache

    app = create_app(
        get_member=lambda path: _get_member(path, clients),
        base_path=base_path,
        passing=lambda ex: isinstance(ex, TemporaryError) or is_unreachable(ex),
    )

    async def refused(request: Request, ex: TechnicalError) -> Response:
        return Response(status_code=ex.http_error, content=str(ex))

    # What is wrong with the path of a request is for the client to know. Not
    # every error that has a status: content that is lost is no "not found".
    for error in (
        DirectoryIsNotEmpty,
        FileOrDirectoryAlreadyExists,
        FileOrDirectoryDoesNotExist,
        InvalidName,
        InvalidPath,
    ):
        app.add_exception_handler(error, refused)  # type: ignore[arg-type]
    return app


__all__ = [
    "create_webdav_app",
    "METHODS",
]
