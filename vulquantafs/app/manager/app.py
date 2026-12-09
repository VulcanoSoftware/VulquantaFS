import asyncio
import base64
import hmac
import logging
from typing import List, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from vulquantafs.config import Config, expand_path
from vulquantafs.config_ext import ExtConfig, load_ext_config, parse_ext_config
from vulquantafs.core import Clients
from vulquantafs.core.backfill import (
    backfill_mirrors,
    count_files,
    create_backfill_task,
)
from vulquantafs.core.local_cache import LocalCache
from vulquantafs.core.replication import ReplicationQueue
from vulquantafs.memlimit import MemoryBudget
from vulquantafs.outage import SERVICES, STATUSES, OutageStore, render_admin_page
from vulquantafs.tasks import task_store

logger = logging.getLogger(__name__)


def create_manager_app(
    clients: Clients,
    config: Config,
    replication: Optional[ReplicationQueue] = None,
    cache: Optional[LocalCache] = None,
    ext: Optional[ExtConfig] = None,
    outage_store: Optional[OutageStore] = None,
    memory_budget: Optional[MemoryBudget] = None,
) -> FastAPI:
    # The additive issue-#30 configuration (proxies/memory/admins). main()
    # loads (and validates) it before first use, so this is normally the
    # cached parse; the quiet fallback only serves direct API consumers
    # (tests) and fails closed for administration: no admins, no writes.
    if ext is None:
        try:
            ext = load_ext_config()
        except Exception as ex:
            logger.warning(
                "Outage administration disabled: invalid network/memory/user-admin "
                "configuration (%s)",
                ex,
            )
            ext = parse_ext_config({})
    outage = (
        outage_store
        if outage_store is not None
        else OutageStore(expand_path("outage_state.json"))
    )
    budget = (
        memory_budget
        if memory_budget is not None
        else MemoryBudget(ext.memory.max_mb)
    )

    def current_username(request: Request) -> str:
        """The authenticated user, verified against this app's own config.

        The outer app's auth middleware already authenticated the request
        (Basic or Bearer); this re-derives the username from the header so
        the outage endpoints can authorize administrators server-side --
        hiding buttons in a frontend would not be authorization. The
        injected ``config`` (not the auth modules' import-time global) is
        authoritative here.
        """
        auth = request.headers.get("authorization") or ""
        users = config.vulquantafs.users
        try:
            if auth.startswith("Basic "):
                if not users:
                    return "anonymous"
                decoded = base64.b64decode(auth[6:]).decode("utf-8", "replace")
                username, _, password = decoded.partition(":")
                entry = users.get(username)
                if entry is not None and hmac.compare_digest(entry.password, password):
                    return username
                raise HTTPException(status_code=401, detail="invalid credentials")
            if auth.startswith("Bearer "):
                import jwt

                payload = jwt.decode(
                    auth[7:],
                    key=config.vulquantafs.jwt.secret,
                    algorithms=[config.vulquantafs.jwt.algorithm],
                )
                username = payload.get("username")
                if not isinstance(username, str) or not username:
                    raise HTTPException(status_code=401, detail="invalid token")
                return username
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=401, detail="authentication failed")
        raise HTTPException(status_code=401, detail="authentication required")

    def require_admin(request: Request) -> str:
        username = current_username(request)
        if not ext.is_admin(username):
            raise HTTPException(
                status_code=403, detail="administrator permission required"
            )
        return username

    def check_csrf(request: Request) -> None:
        """Refuse cross-site forgeries of outage changes.

        The dashboard's ``fetch`` always sends ``X-Requested-With`` (a
        custom header a cross-site form cannot set). A cross-origin
        ``Origin`` is refused outright; anything else without the header
        is refused too, so the only way in is the same-origin page (or a
        deliberate API client setting the header with admin credentials).
        """
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return
        origin = request.headers.get("origin") or ""
        host = request.headers.get("host") or ""
        origin_host = urlparse(origin).netloc if origin else ""
        if origin_host and host and origin_host != host:
            raise HTTPException(
                status_code=403, detail="cross-origin outage change refused"
            )
        raise HTTPException(
            status_code=403,
            detail="outage changes require the X-Requested-With header "
            "(use the /outage page)",
        )

    app = FastAPI()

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

        asyncio.get_running_loop().create_task(run())
        return {"task_id": task_id}

    @app.get("/memory")
    async def get_memory():
        """Process RSS against the soft memory budget (issue #30)."""
        return budget.status_dict()

    @app.get("/outage")
    async def get_outage_status():
        """Current simulated service statuses (public to signed-in users).

        Simulated only -- see the ``simulated`` flag in the payload. These
        never reflect (or affect) real service connectivity.
        """
        return outage.get_public()

    @app.get("/outage/history")
    async def get_outage_history(
        request: Request, limit: int = Query(100, ge=1, le=1000)
    ):
        """Recorded simulated-status changes; administrators only."""
        require_admin(request)
        return {"history": outage.history(limit)}

    @app.put("/outage/{service}")
    async def set_outage_status(service: str, request: Request):
        """Simulate a status for one service; administrators only.

        Requires admin permission (server-side) and the dashboard's
        ``X-Requested-With`` header (CSRF protection). Simulated only:
        the real backends are never touched.
        """
        admin = require_admin(request)
        check_csrf(request)
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="JSON body required")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="JSON object required")
        status = body.get("status")
        if status not in STATUSES:
            raise HTTPException(
                status_code=400,
                detail=f"status must be one of {', '.join(STATUSES)}",
            )
        message = body.get("message") or ""
        if not isinstance(message, str):
            raise HTTPException(status_code=400, detail="message must be a string")
        eta = body.get("eta")
        if eta is not None and not isinstance(eta, str):
            raise HTTPException(
                status_code=400, detail="eta must be an ISO-8601 string or null"
            )
        try:
            updated = outage.set_status(
                service, status, admin, message=message[:500], eta=eta
            )
        except ValueError as ex:
            raise HTTPException(
                status_code=404 if service not in SERVICES else 400, detail=str(ex)
            )
        return updated.to_dict()

    @app.get("/outage/page", response_class=HTMLResponse)
    async def get_outage_page(request: Request):
        """The admin dashboard (same-origin; browser login is reused)."""
        require_admin(request)
        return HTMLResponse(render_admin_page())

    return app
