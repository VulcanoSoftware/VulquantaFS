import asyncio
import base64
import logging
import secrets
import threading
import uuid
from contextvars import ContextVar
from http import HTTPStatus
from typing import Any, Callable, Optional

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from vulquantafs import faults
from vulquantafs.auth import auth_basic, auth_bearer, without_blocking
from vulquantafs.auth import login as login_bearer
from vulquantafs.config import Config
from vulquantafs.core.client import Clients
from vulquantafs.core.local_cache import LocalCache
from vulquantafs.core.replication import ReplicationQueue
from vulquantafs.outage import OutageStore

from .manager import create_manager_app
from .outage_page import headers as outage_page_headers
from .outage_page import render as outage_page_html
from .webdav import METHODS, create_webdav_app

logger = logging.getLogger(__name__)

READONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PROPFIND"})
PUBLIC_GET_PATHS = frozenset({"/outage", "/api/outage"})


def cors(app: FastAPI):
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=list(METHODS),
        allow_headers=["*"],
    )
    return app


OUTAGE_TICK_S = 1.0
OUTAGE_FLUSH_S = 1.0


def _without_scheme(request: Request, location: str) -> str:
    """The address of a redirect within this server, without scheme and host.

    Starlette adds a missing slash with a redirect to the address as the server
    sees it: behind an HTTPS proxy it would send the client to ``http://``.
    """
    here = f"{request.url.scheme}://{request.url.netloc}"
    path = location.removeprefix(here)
    # Two slashes at the start would name another host.
    if path == location or not path.startswith("/") or path[1:2] in ("/", "\\"):
        return location
    return path


def create_app(
    clients: Clients,
    config: Config,
    replication: Optional[ReplicationQueue] = None,
    cache: Optional[LocalCache] = None,
    outage: Optional[OutageStore] = None,
) -> FastAPI:
    app = FastAPI()
    cors(app)
    outage = outage if outage is not None else OutageStore(config.outage_state_file)
    # Simulated statuses act on this process's own calls (vulquantafs/faults.py)
    # unless the configuration asks for announcements only. Installed here,
    # after the backends logged in: a saved outage must never stop startup
    # and with it this page, the only way to clear it.
    impact = getattr(getattr(config, "vulquantafs", None), "outage_impact", False)
    faults.install(outage.status_of if impact is True else None)

    # Scheduled starts and ETAs take effect on time, server-side: no page
    # needs to be open and no backend call needs to happen first. A daemon
    # thread does it, so a stalled disk during a save never blocks the event
    # loop, and shutdown never waits for it (it ends with the process).
    ticker: dict = {}

    def outage_ticker(stop: threading.Event) -> None:
        while not stop.wait(OUTAGE_TICK_S):
            try:
                outage.tick()
            except Exception as ex:  # noqa: BLE001 - tried again next second
                logger.warning("Outage schedule check failed: %s", ex)

    async def start_outage_ticker() -> None:
        stop = threading.Event()
        thread = threading.Thread(
            target=outage_ticker, args=(stop,), name="outage-ticker", daemon=True
        )
        thread.start()
        ticker["stop"], ticker["thread"] = stop, thread

    async def stop_outage_ticker() -> None:
        stop = ticker.pop("stop", None)
        thread = ticker.pop("thread", None)
        if stop is not None:
            stop.set()
        # A last, bounded save of what changed since the last tick (a drill
        # that just ended), in a daemon thread: a stalled disk costs at most
        # OUTAGE_FLUSH_S of the shutdown and never blocks the exit.
        loop = asyncio.get_running_loop()
        done = asyncio.Event()

        def flush() -> None:
            try:
                # A write the ticker already started is part of what must
                # reach the disk: wait for it, then save what is left.
                if thread is not None:
                    thread.join(OUTAGE_FLUSH_S)
                    if thread.is_alive():
                        logger.warning(
                            "The outage state being saved when the server "
                            "stopped may not have reached the disk"
                        )
                        return
                outage.tick()
            except Exception as ex:  # noqa: BLE001 - best effort at shutdown
                logger.warning("Could not save the outage state at shutdown: %s", ex)
            finally:
                try:
                    loop.call_soon_threadsafe(done.set)
                except RuntimeError:
                    pass

        threading.Thread(target=flush, name="outage-flush", daemon=True).start()
        try:
            await asyncio.wait_for(done.wait(), OUTAGE_FLUSH_S)
        except TimeoutError:
            logger.warning("The outage state was not saved before shutdown")

    app.router.on_startup.append(start_outage_ticker)
    app.router.on_shutdown.append(stop_outage_ticker)

    uuid_context = ContextVar("uuid", default="")

    @app.middleware("http")
    async def add_uuid_middleware(
        request: Request, call_next: Callable[[Any], Any]
    ) -> Any:
        uuid_context.set(str(uuid.uuid4()))
        response = await call_next(request)
        if location := response.headers.get("location"):
            response.headers["location"] = _without_scheme(request, location)
        return response

    def UNAUTHORIZED(detail: str) -> Response:
        return Response(
            status_code=HTTPStatus.UNAUTHORIZED,
            headers={
                "WWW-Authenticate": 'Basic realm="VulquantaFS", Bearer realm="VulquantaFS"'
            },
            content=detail,
        )

    def FORBIDDEN(detail: str) -> Response:
        return Response(
            status_code=HTTPStatus.FORBIDDEN,
            content=detail,
        )

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next: Callable[[Any], Any]) -> Any:
        if request.method == "OPTIONS" or request.url.path == "/login":
            return await call_next(request)
        if request.method == "GET" and request.url.path in PUBLIC_GET_PATHS:
            # The status page shell and the public status: no secrets.
            # Every administrative route authenticates on its own.
            return await call_next(request)

        auth_header = request.headers.get("Authorization")
        if not auth_header:
            return UNAUTHORIZED("Authorization header is missing")
        try:
            # The name of the scheme is case-insensitive (RFC 9110, 11.1).
            scheme, _, value = auth_header.partition(" ")
            if scheme.lower() == "bearer":
                user = auth_bearer(value.strip())
            elif scheme.lower() == "basic":
                credentials = base64.b64decode(value).decode("utf-8")
                username, password = credentials.split(":", 1)
                user = await without_blocking(auth_basic, username, password)

            else:
                return UNAUTHORIZED("Unsupported authentication method")

        except Exception as e:
            # The reason stays in the log; the client only learns that it failed.
            logger.info("Authentication failed: %s", e)
            return UNAUTHORIZED("Authentication failed.")

        if request.method not in READONLY_METHODS and user.readonly:
            # reject readonly users for non-readonly methods
            return FORBIDDEN("You do not have permission to perform this action")
        # Outside the block above: an error of the request itself is no failed
        # login, and a client told so asks its user for the password again.
        return await call_next(request)

    class LoginRequest(BaseModel):
        username: str
        password: str = ""

    @app.post(path="/login")
    async def login(request: Request, body: LoginRequest):
        try:
            token = await without_blocking(login_bearer, body.username, body.password)
            return {"token": token}
        except Exception as e:
            # The reason stays in the log; the client only learns that it failed.
            logger.info("Authentication failed: %s", e)
            return UNAUTHORIZED("Authentication failed.")

    @app.get("/outage", include_in_schema=False)
    async def outage_page() -> Response:
        nonce = secrets.token_urlsafe(16)
        return Response(
            content=outage_page_html(nonce),
            media_type="text/html",
            headers=outage_page_headers(nonce),
        )

    manager_app = cors(
        create_manager_app(
            clients, config, replication=replication, cache=cache, outage=outage
        )
    )
    app.mount("/api", manager_app)

    webdav_app = cors(create_webdav_app(clients, "/webdav"))
    app.mount("/webdav", webdav_app)

    return app
