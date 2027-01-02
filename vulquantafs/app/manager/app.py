import asyncio
import logging
import threading
from typing import Any, Callable, List, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel

from vulquantafs.config import Config
from vulquantafs.core import Clients
from vulquantafs.core.backfill import (
    backfill_mirrors,
    count_files,
    create_backfill_task,
)
from vulquantafs.core.local_cache import LocalCache
from vulquantafs.core.replication import ReplicationQueue
from vulquantafs.outage import OutageConflict, OutageError, OutageStore
from vulquantafs.tasks import task_store
from vulquantafs.utils import memlimit

logger = logging.getLogger(__name__)


def create_manager_app(
    clients: Clients,
    config: Config,
    replication: Optional[ReplicationQueue] = None,
    cache: Optional[LocalCache] = None,
    outage: Optional[OutageStore] = None,
    authenticate_bearer: Optional[Callable[[str], object]] = None,
) -> FastAPI:
    app = FastAPI()
    outage = outage if outage is not None else OutageStore(None)

    def authenticate(token: str):
        # Resolved lazily: the auth module reads the global configuration.
        if authenticate_bearer is not None:
            return authenticate_bearer(token)
        from vulquantafs.auth import auth_bearer

        return auth_bearer(token)

    def require_admin(request: Request) -> str:
        """The administrator behind this request, or an HTTP error.

        Enforced here, on the server, for every administrative call: a
        valid bearer token of a user configured with ``admin: true``.
        Basic credentials are refused (a browser attaches them by itself,
        which is what CSRF feeds on), and a changing request must also
        carry the custom header a cross-site form cannot set and, when the
        browser names an Origin, come from this server's own origin.
        """
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            raise HTTPException(401, "Bearer authentication required")
        try:
            user = authenticate(header[7:])
        except Exception:  # expired, forged or malformed token
            raise HTTPException(401, "Authentication failed") from None
        if not getattr(user, "admin", False):
            raise HTTPException(403, "Administrator permission required")
        if request.method not in ("GET", "HEAD"):
            if request.headers.get("X-Requested-With") != "VulquantaFS":
                raise HTTPException(403, "Missing CSRF protection header")
            origin = request.headers.get("Origin")
            # Behind a reverse proxy the Host header is often rewritten; the
            # original host is in X-Forwarded-Host. Accepting it is safe here:
            # these endpoints take a Bearer token only, which a cross-site page
            # cannot make the browser send.
            hosts = {request.headers.get("Host")}
            forwarded = request.headers.get("X-Forwarded-Host")
            if forwarded:
                hosts.add(forwarded.split(",")[0].strip())
            if origin and urlsplit(origin).netloc not in hosts:
                raise HTTPException(403, "Cross-origin request refused")
        return str(getattr(user, "username"))

    @app.get("/memory")
    async def get_memory():
        """The soft memory budget and how often it deferred work."""
        return memlimit.current().stats()

    @app.get("/outage")
    async def get_outage_status():
        """Public: the simulated status of each service.

        Answered without credentials (the status information is for
        visitors); it holds no administrator names and no configuration,
        and every status is flagged ``simulated``.
        """
        return outage.public()

    class OutageChange(BaseModel):
        status: str
        message: Optional[str] = None
        eta: Optional[str] = None
        # Optional: when the outage begins (ISO 8601). In the future, the
        # change is scheduled and takes effect then, server-side.
        starts_at: Optional[str] = None
        # Required: the "version" from GET /outage the change was decided
        # on; a stale one is refused with 409, so a delayed or repeated call
        # never acts on a newer incident.
        if_version: Optional[str] = None

    @app.get("/outage/session")
    async def get_outage_session(request: Request):
        return {"user": require_admin(request)}

    @app.get("/outage/history")
    async def get_outage_history(
        request: Request, limit: int = Query(100, ge=1, le=500)
    ):
        require_admin(request)
        return outage.history(limit)

    @app.put("/outage/{service}")
    async def put_outage(service: str, body: OutageChange, request: Request):
        actor = require_admin(request)
        if body.if_version is None:
            raise HTTPException(
                428, "if_version is required: send the version from GET /outage"
            )
        try:
            # The change is written to disk before it is reported: in a
            # daemon thread, so a stalled disk blocks neither the event loop
            # nor shutdown.
            return await _off_loop(
                outage.set_status,
                service,
                body.status,
                actor,
                message=body.message,
                eta=body.eta,
                starts_at=body.starts_at,
                if_version=body.if_version,
            )
        except OutageConflict as ex:
            raise HTTPException(409, str(ex)) from None
        except OutageError as ex:
            raise HTTPException(400, str(ex)) from None

    @app.get("/stores")
    async def get_stores():
        """Configured stores with their backend and capabilities."""
        res = {}
        for name, store_cfg in config.stores.items():
            entry: dict = {
                "backend": store_cfg.backend,
                "channel": store_cfg.channel,
                "key": store_cfg.key,
                "primary_of": [
                    fs.name for fs in config.filesystems.values() if fs.primary == name
                ],
                "mirror_of": [
                    fs.name for fs in config.filesystems.values() if name in fs.mirrors
                ],
            }
            # Capabilities come from the live store; a store only referenced
            # by a file system that failed to start has none.
            for client in clients.values():
                live = (
                    client.store
                    if client.store.key == store_cfg.key
                    else (
                        client.mirror_group.store_for(store_cfg.key)
                        if client.mirror_group
                        else None
                    )
                )
                if live is not None:
                    caps = live.caps
                    entry["capabilities"] = {
                        "max_part_bytes": caps.max_part_bytes,
                        "max_text_chars": caps.max_text_chars,
                        "supports_server_copy": caps.supports_server_copy,
                        "supports_edit_media": caps.supports_edit_media,
                    }
                    break
            res[name] = entry
        return res

    @app.get("/filesystems")
    async def get_filesystems():
        """File systems with their primary, mirrors and mirroring settings."""
        res = {}
        for name, fs in config.filesystems.items():
            client = clients.get(name)
            res[name] = {
                "primary": fs.primary,
                "mirrors": list(fs.mirrors),
                "mode": fs.mode,
                "sync": fs.sync,
                "strict": fs.strict,
                "read_preference": list(fs.read_preference),
                "read_parallel": fs.read_parallel,
                "read_sources": list(fs.read_sources),
                "write_ack": fs.write_ack,
                "metadata": fs.metadata.type.value,
                "metadata_stores": [
                    {
                        "role": "primary" if i == 0 else "mirror",
                        "type": cfg.type.value,
                        "name": cfg.name,
                        "store": cfg.store,
                    }
                    for i, cfg in enumerate(fs.metadata_stores)
                ],
                "metadata_stale": (
                    client.metadata_api.stale_stores()
                    if client and client.metadata_api
                    else []
                ),
                "primary_dead": bool(
                    client
                    and client.mirror_group
                    and client.mirror_group.primary_dead()
                ),
            }
        return res

    @app.get("/tasks", response_model=List[dict])
    async def get_tasks(
        path: Optional[str] = Query(
            None, description="Filter tasks under specific path"
        )
    ):
        if path is not None:
            tasks = await task_store.get_tasks_under_path(path)
        else:
            tasks = await task_store.get_all_tasks()

        return [task.to_dict() for task in tasks]

    @app.get("/tasks/{task_id}", response_model=dict)
    async def get_task(task_id: str):
        if not (task := await task_store.get_task(task_id)):
            raise HTTPException(status_code=404, detail="Task not found")
        return task.to_dict()

    @app.delete("/tasks/{task_id}")
    async def delete_task(task_id: str):
        """Delete a task."""
        if not await task_store.remove_task(task_id):
            raise HTTPException(status_code=404, detail="Task not found")
        return {"message": "Task deleted successfully"}

    @app.get("/replication/queue")
    async def get_replication_queue():
        """Files waiting for background replication, per file system."""
        if replication is None:
            return {}
        return replication.to_dict()

    @app.post("/replication/retry")
    async def retry_replication(
        filesystem: Optional[str] = Query(
            None, description="Retry only this file system's queue"
        )
    ):
        """Clear the backoff of failed items so the workers retry them now."""
        if replication is None:
            raise HTTPException(status_code=400, detail="No replication queue")
        if filesystem is not None and filesystem not in clients:
            raise HTTPException(status_code=404, detail="Unknown file system")
        replication.retry_now(filesystem)
        return {"message": "Retry scheduled"}

    @app.get("/cache")
    async def get_cache():
        """The local cache: budget, entries, pinned bytes, hit ratio."""
        if cache is None:
            return {"enabled": False}
        return cache.stats()

    @app.post("/cache/evict")
    async def evict_cache():
        """Drop every cache entry no mirror is waiting for."""
        if cache is None:
            raise HTTPException(status_code=400, detail="The local cache is off")
        return {"evicted": cache.evict_unpinned(), **cache.stats()}

    @app.get("/redundancy")
    async def get_redundancy():
        """Redundancy overview per file system, keyed by mirror store key.

        Kept for the tgfs manager UI; ``/filesystems`` is the fuller view.
        """
        return {
            name: {
                "mirrors": (
                    client.mirror_group.store_keys if client.mirror_group else []
                ),
                "mode": client.mirror_group.mode if client.mirror_group else None,
                "strict": (
                    client.mirror_group.strict if client.mirror_group else False
                ),
            }
            for name, client in clients.items()
        }

    backfills: set[asyncio.Task] = set()

    @app.post("/redundancy/backfill/{client_name}")
    async def start_backfill(client_name: str, verify: bool = Query(False)):
        """Mirror all pre-existing, unmirrored data of one client.

        Runs in the background; progress is reported through the regular
        /tasks endpoints (type ``mirror_backfill``). ``verify=true``
        additionally checks that recorded mirror copies still exist and
        re-mirrors any that were deleted.
        """
        if (client := clients.get(client_name)) is None:
            raise HTTPException(status_code=404, detail="Unknown client")
        if client.mirror_group is None:
            raise HTTPException(
                status_code=400,
                detail=f"No mirror stores configured for '{client_name}'",
            )

        task_id = await create_backfill_task(client, count_files(client))

        async def run() -> None:
            try:
                await backfill_mirrors(client, verify=verify, task_id=task_id)
            except Exception:
                logger.exception(f"Mirror backfill for '{client_name}' crashed")

        task = asyncio.get_running_loop().create_task(run())
        # The loop keeps only a weak reference to a task.
        backfills.add(task)
        task.add_done_callback(backfills.discard)
        return {"task_id": task_id}

    return app


async def _off_loop(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run blocking ``fn`` in a daemon thread and await its result."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()

    def deliver(setter: Callable[[Any], None], value: Any) -> None:
        if not fut.done():
            setter(value)

    def work() -> None:
        try:
            result = fn(*args, **kwargs)
        except BaseException as ex:  # noqa: BLE001 - handed to the awaiting task
            setter: Callable[[Any], None] = fut.set_exception
            value: Any = ex
        else:
            setter, value = fut.set_result, result
        try:
            loop.call_soon_threadsafe(deliver, setter, value)
        except RuntimeError:
            pass  # the loop is gone (shutdown): nobody waits any more

    threading.Thread(target=work, name="outage-admin", daemon=True).start()
    return await fut
