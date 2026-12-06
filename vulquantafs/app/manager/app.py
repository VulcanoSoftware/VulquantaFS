import asyncio
import logging
from typing import List, Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Request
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
from vulquantafs.tasks import task_store
from vulquantafs.utils.outage import DEFAULT_MODE, PLATFORMS, registry

logger = logging.getLogger(__name__)


class OutageStart(BaseModel):
    mode: str = DEFAULT_MODE
    delay_s: float = 0.0


def create_manager_app(
    clients: Clients,
    config: Config,
    replication: Optional[ReplicationQueue] = None,
    cache: Optional[LocalCache] = None,
) -> FastAPI:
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

    def require_admin(request: Request) -> None:
        """Refuse the outage controls to everyone but admins.

        The user object is put on the request by the root app's auth
        middleware; a manager app used on its own has none.
        """
        user = getattr(request.state, "user", None)
        if user is None or not getattr(user, "admin", False):
            raise HTTPException(status_code=403, detail="Admin access required")

    def check_platform(platform: str) -> None:
        if platform not in PLATFORMS:
            raise HTTPException(
                status_code=404, detail=f"Unknown platform '{platform}'"
            )

    @app.get("/outage", dependencies=[Depends(require_admin)])
    async def get_outage():
        """The active simulated outage per platform (``null`` = healthy)."""
        return registry.status()

    @app.post("/outage/{platform}", dependencies=[Depends(require_admin)])
    async def start_outage(platform: str, body: OutageStart):
        """Simulate an outage for one platform (``silent``, ``down`` or
        ``slow``), replacing any outage already active for it."""
        check_platform(platform)
        try:
            outage = registry.start(platform, body.mode, body.delay_s)
        except ValueError as ex:
            raise HTTPException(status_code=400, detail=str(ex))
        return {"platform": platform, **outage.describe()}

    @app.delete("/outage", dependencies=[Depends(require_admin)])
    async def stop_all_outages():
        """Lift every active simulated outage."""
        registry.stop_all()
        return {"message": "All outages lifted"}

    @app.delete("/outage/{platform}", dependencies=[Depends(require_admin)])
    async def stop_outage(platform: str):
        """Lift one platform's simulated outage."""
        check_platform(platform)
        if not registry.stop(platform):
            raise HTTPException(
                status_code=404, detail=f"No active outage for '{platform}'"
            )
        return {"message": f"Outage for '{platform}' lifted"}

    return app
