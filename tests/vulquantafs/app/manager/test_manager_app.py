import base64

import pytest
from fastapi.testclient import TestClient
from vulquantafs.app.manager.app import create_manager_app
from vulquantafs.backends.base import StoreCapabilities
from vulquantafs.config import Config
from vulquantafs.config_ext import parse_ext_config
from vulquantafs.core.client import Client
from vulquantafs.memlimit import MemoryBudget
from vulquantafs.outage import OutageStore


class TestManagerApp:
    @pytest.fixture
    def mock_client(self, mocker):
        client = mocker.Mock(spec=Client)
        client.store = mocker.Mock()
        client.store.key = "tg:123456"
        client.store.get_messages = mocker.AsyncMock()
        client.store.caps = StoreCapabilities(
            max_part_bytes=2_000_000_000,
            max_text_chars=4096,
            supports_server_copy=True,
        )
        client.mirror_group = None
        client.metadata_api = mocker.Mock()
        client.metadata_api.stale_stores.return_value = []
        return client

    @pytest.fixture
    def mock_clients(self, mock_client):
        return {"Test-Channel": mock_client}

    @pytest.fixture
    def mock_config(self):
        return Config.from_dict(
            {
                "telegram": {
                    "api_id": 1,
                    "api_hash": "h",
                    "bot": {"token": "t", "session_file": "bot.session"},
                    "private_file_channel": ["123456"],
                },
                "vulquantafs": {
                    "users": {},
                    "metadata": {
                        "123456": {"name": "Test-Channel", "type": "pinned_message"}
                    },
                    "jwt": {"secret": "s", "algorithm": "HS256", "life": 3600},
                    "server": {"host": "0.0.0.0", "port": 8080},
                },
            }
        )

    def test_get_stores(self, mock_clients, mock_config):
        client = TestClient(create_manager_app(mock_clients, mock_config))

        response = client.get("/stores")

        assert response.status_code == 200
        assert response.json() == {
            "tg-123456": {
                "backend": "telegram",
                "channel": "123456",
                "key": "tg:123456",
                "primary_of": ["Test-Channel"],
                "mirror_of": [],
                "capabilities": {
                    "max_part_bytes": 2_000_000_000,
                    "max_text_chars": 4096,
                    "supports_server_copy": True,
                    "supports_edit_media": True,
                },
            }
        }

    def test_get_filesystems(self, mock_clients, mock_config):
        client = TestClient(create_manager_app(mock_clients, mock_config))

        response = client.get("/filesystems")

        assert response.status_code == 200
        assert response.json() == {
            "Test-Channel": {
                "primary": "tg-123456",
                "mirrors": [],
                "mode": "auto",
                "sync": "inline",
                "strict": False,
                "read_preference": [],
                "read_parallel": False,
                "read_sources": [],
                "write_ack": "primary",
                "metadata": "pinned_message",
                "metadata_stores": [
                    {
                        "role": "primary",
                        "type": "pinned_message",
                        "name": "Test-Channel",
                        "store": "tg-123456",
                    }
                ],
                "metadata_stale": [],
                "primary_dead": False,
            }
        }

    def test_replication_queue_endpoints(self, mock_clients, mock_config):
        from vulquantafs.core.replication import ReplicationQueue

        queue = ReplicationQueue(None)
        queue.enqueue("Test-Channel", "/a.bin")
        queue.failed("Test-Channel", "/a.bin", "boom")
        client = TestClient(
            create_manager_app(mock_clients, mock_config, replication=queue)
        )

        response = client.get("/replication/queue")
        assert response.status_code == 200
        [item] = response.json()["Test-Channel"]
        assert item["path"] == "/a.bin" and item["attempts"] == 1

        assert queue.ready("Test-Channel") == []
        assert (
            client.post("/replication/retry?filesystem=Test-Channel").status_code == 200
        )
        assert [i.path for i in queue.ready("Test-Channel")] == ["/a.bin"]
        assert client.post("/replication/retry?filesystem=nope").status_code == 404

    def test_replication_endpoints_without_a_queue(self, mock_clients, mock_config):
        client = TestClient(create_manager_app(mock_clients, mock_config))
        assert client.get("/replication/queue").json() == {}
        assert client.post("/replication/retry").status_code == 400

    def test_cache_endpoints(self, mock_clients, mock_config, tmp_path):
        from vulquantafs.config import CacheConfig
        from vulquantafs.core.local_cache import LocalCache

        cache = LocalCache(
            CacheConfig.from_dict({"enabled": True, "block_kb": 64}),
            directory=str(tmp_path / "cache"),
        )
        cache.load()
        writer = cache.open_staging("Test-Channel", "v1", 3)
        assert writer is not None
        import asyncio

        asyncio.run(writer.write(b"abc"))
        asyncio.run(writer.close())
        client = TestClient(create_manager_app(mock_clients, mock_config, cache=cache))

        stats = client.get("/cache").json()
        assert stats["enabled"] is True and stats["entries"] == 1
        assert stats["used_bytes"] == 3
        assert stats["per_filesystem"] == {
            "Test-Channel": {"entries": 1, "bytes": 3, "pinned": 0}
        }

        response = client.post("/cache/evict")
        assert response.status_code == 200
        assert response.json()["evicted"] == 1 and response.json()["entries"] == 0

    def test_cache_endpoints_without_a_cache(self, mock_clients, mock_config):
        client = TestClient(create_manager_app(mock_clients, mock_config))
        assert client.get("/cache").json() == {"enabled": False}
        assert client.post("/cache/evict").status_code == 400

    def test_get_redundancy_without_mirrors(self, mock_clients, mock_config):
        client = TestClient(create_manager_app(mock_clients, mock_config))

        response = client.get("/redundancy")

        assert response.json() == {
            "Test-Channel": {"mirrors": [], "mode": None, "strict": False}
        }

    @pytest.fixture
    def manager_app(self, mock_client, mock_config):
        return create_manager_app({"channel": mock_client}, mock_config)

    def test_create_manager_app_returns_fastapi(self, mock_client, mock_config):
        app = create_manager_app({"channel": mock_client}, mock_config)
        assert hasattr(app, "get")
        assert hasattr(app, "post")
        assert hasattr(app, "delete")

    @pytest.mark.asyncio
    async def test_get_tasks_all(self, manager_app, mocker):
        mock_task_store = mocker.patch("vulquantafs.app.manager.app.task_store")
        mock_tasks = [
            mocker.Mock(to_dict=mocker.Mock(return_value={"id": "1", "path": "/test"}))
        ]
        mock_task_store.get_all_tasks = mocker.AsyncMock(return_value=mock_tasks)

        client = TestClient(manager_app)
        response = client.get("/tasks")

        assert response.status_code == 200
        assert response.json() == [{"id": "1", "path": "/test"}]
        mock_task_store.get_all_tasks.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_tasks_filtered_by_path(self, manager_app, mocker):
        mock_task_store = mocker.patch("vulquantafs.app.manager.app.task_store")
        mock_tasks = [
            mocker.Mock(
                to_dict=mocker.Mock(return_value={"id": "2", "path": "/specific"})
            )
        ]
        mock_task_store.get_tasks_under_path = mocker.AsyncMock(return_value=mock_tasks)

        client = TestClient(manager_app)
        response = client.get("/tasks?path=/specific")

        assert response.status_code == 200
        assert response.json() == [{"id": "2", "path": "/specific"}]
        mock_task_store.get_tasks_under_path.assert_called_once_with("/specific")

    @pytest.mark.asyncio
    async def test_get_task_found(self, manager_app, mocker):
        mock_task_store = mocker.patch("vulquantafs.app.manager.app.task_store")
        mock_task = mocker.Mock(
            to_dict=mocker.Mock(return_value={"id": "task123", "status": "running"})
        )
        mock_task_store.get_task = mocker.AsyncMock(return_value=mock_task)

        client = TestClient(manager_app)
        response = client.get("/tasks/task123")

        assert response.status_code == 200
        assert response.json() == {"id": "task123", "status": "running"}
        mock_task_store.get_task.assert_called_once_with("task123")

    @pytest.mark.asyncio
    async def test_get_task_not_found(self, manager_app, mocker):
        mock_task_store = mocker.patch("vulquantafs.app.manager.app.task_store")
        mock_task_store.get_task = mocker.AsyncMock(return_value=None)

        client = TestClient(manager_app)
        response = client.get("/tasks/nonexistent")

        assert response.status_code == 404
        assert "Task not found" in response.json()["detail"]

    @pytest.mark.asyncio
    async def test_delete_task_success(self, manager_app, mocker):
        mock_task_store = mocker.patch("vulquantafs.app.manager.app.task_store")
        mock_task_store.remove_task = mocker.AsyncMock(return_value=True)

        client = TestClient(manager_app)
        response = client.delete("/tasks/task123")

        assert response.status_code == 200
        assert response.json() == {"message": "Task deleted successfully"}
        mock_task_store.remove_task.assert_called_once_with("task123")

    @pytest.mark.asyncio
    async def test_delete_task_not_found(self, manager_app, mocker):
        mock_task_store = mocker.patch("vulquantafs.app.manager.app.task_store")
        mock_task_store.remove_task = mocker.AsyncMock(return_value=False)

        client = TestClient(manager_app)
        response = client.delete("/tasks/nonexistent")

        assert response.status_code == 404
        assert "Task not found" in response.json()["detail"]

    def test_mini_app_endpoints_are_gone(self, mock_clients, mock_config):
        # The Telegram Mini App and its manager endpoints were removed
        # (issue #30): importing a Telegram message by channel id is no
        # longer part of the API.
        client = TestClient(create_manager_app(mock_clients, mock_config))
        assert client.get("/message/123456/456").status_code == 404
        assert (
            client.post(
                "/import",
                json={
                    "directory": "/Test-Channel/uploads",
                    "name": "test.txt",
                    "channel_id": 123456,
                    "message_id": 456,
                },
            ).status_code
            == 404
        )


def _basic(username: str, password: str) -> dict:
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


XHR = {"X-Requested-With": "XMLHttpRequest"}


class TestOutageEndpoints:
    @pytest.fixture
    def outage_client(self, tmp_path):
        config = Config.from_dict(
            {
                "telegram": {
                    "api_id": 1,
                    "api_hash": "h",
                    "bot": {"token": "t", "session_file": "bot.session"},
                    "private_file_channel": ["123456"],
                },
                "vulquantafs": {
                    "users": {
                        "alice": {"password": "alicepw", "readonly": False},
                        "bob": {"password": "bobpw", "readonly": False},
                    },
                    "metadata": {
                        "123456": {"name": "Test-Channel", "type": "pinned_message"}
                    },
                    "jwt": {"secret": "s", "algorithm": "HS256", "life": 3600},
                    "server": {"host": "0.0.0.0", "port": 8080},
                },
            }
        )
        ext = parse_ext_config(
            {"vulquantafs": {"users": {"alice": {"admin": True}}}}
        )
        app = create_manager_app(
            {},
            config,
            ext=ext,
            outage_store=OutageStore(str(tmp_path / "outage_state.json")),
            memory_budget=MemoryBudget(
                512, _rss_bytes_fn=lambda: 256 * 1024 * 1024
            ),
        )
        return TestClient(app)

    def test_public_defaults_are_operational(self, outage_client):
        response = outage_client.get("/outage", headers=_basic("bob", "bobpw"))
        assert response.status_code == 200
        body = response.json()
        assert body["simulated"] is True
        assert set(body["services"]) == {"telegram", "discord", "github", "gitlab"}
        assert all(
            entry["status"] == "operational" for entry in body["services"].values()
        )

    def test_admin_can_simulate_and_restore_independently(self, outage_client):
        headers = {**_basic("alice", "alicepw"), **XHR}
        response = outage_client.put(
            "/outage/telegram",
            headers=headers,
            json={
                "status": "major_outage",
                "message": "DC migration",
                "eta": "2026-12-09T18:00:00Z",
            },
        )
        assert response.status_code == 200
        assert response.json()["status"] == "major_outage"

        body = outage_client.get("/outage", headers=_basic("bob", "bobpw")).json()
        assert body["services"]["telegram"]["status"] == "major_outage"
        assert body["services"]["telegram"]["message"] == "DC migration"
        # Independence: Discord was never touched.
        assert body["services"]["discord"]["status"] == "operational"

        response = outage_client.put(
            "/outage/telegram", headers=headers, json={"status": "operational"}
        )
        assert response.status_code == 200
        body = outage_client.get("/outage", headers=_basic("bob", "bobpw")).json()
        assert body["services"]["telegram"]["status"] == "operational"
        assert body["services"]["telegram"]["message"] == ""

    def test_non_admin_cannot_change_status(self, outage_client):
        response = outage_client.put(
            "/outage/discord",
            headers={**_basic("bob", "bobpw"), **XHR},
            json={"status": "maintenance"},
        )
        assert response.status_code == 403

    def test_unauthenticated_cannot_change_status(self, outage_client):
        response = outage_client.put(
            "/outage/discord", headers=XHR, json={"status": "maintenance"}
        )
        assert response.status_code == 401

    def test_wrong_password_cannot_change_status(self, outage_client):
        response = outage_client.put(
            "/outage/discord",
            headers={**_basic("alice", "wrong"), **XHR},
            json={"status": "maintenance"},
        )
        assert response.status_code == 401

    def test_admin_change_requires_csrf_header(self, outage_client):
        response = outage_client.put(
            "/outage/discord",
            headers=_basic("alice", "alicepw"),
            json={"status": "maintenance"},
        )
        assert response.status_code == 403

    def test_cross_origin_change_is_refused(self, outage_client):
        response = outage_client.put(
            "/outage/discord",
            headers={
                **_basic("alice", "alicepw"),
                "Origin": "https://evil.example",
                "Host": "vulquantafs.example",
            },
            json={"status": "maintenance"},
        )
        assert response.status_code == 403

    def test_unknown_service_and_status_are_rejected(self, outage_client):
        headers = {**_basic("alice", "alicepw"), **XHR}
        assert (
            outage_client.put(
                "/outage/slack", headers=headers, json={"status": "maintenance"}
            ).status_code
            == 404
        )
        assert (
            outage_client.put(
                "/outage/discord", headers=headers, json={"status": "bogus"}
            ).status_code
            == 400
        )

    def test_history_is_admin_only_and_records_changes(self, outage_client):
        headers = {**_basic("alice", "alicepw"), **XHR}
        outage_client.put(
            "/outage/github", headers=headers, json={"status": "degraded"}
        )
        assert (
            outage_client.get("/outage/history", headers=_basic("bob", "bobpw")).status_code
            == 403
        )
        response = outage_client.get(
            "/outage/history", headers=_basic("alice", "alicepw")
        )
        assert response.status_code == 200
        [entry] = response.json()["history"]
        assert entry["service"] == "github"
        assert entry["from"] == "operational"
        assert entry["to"] == "degraded"
        assert entry["admin"] == "alice"

    def test_admin_page_requires_admin(self, outage_client):
        assert (
            outage_client.get("/outage/page", headers=_basic("bob", "bobpw")).status_code
            == 403
        )
        response = outage_client.get(
            "/outage/page", headers=_basic("alice", "alicepw")
        )
        assert response.status_code == 200
        assert "Outage management" in response.text

    def test_memory_endpoint_reports_budget(self, outage_client):
        response = outage_client.get("/memory", headers=_basic("bob", "bobpw"))
        assert response.status_code == 200
        body = response.json()
        assert body["max_mb"] == 512
        assert body["current_mb"] == 256.0
        assert body["over_limit"] is False
        assert body["allow_new_heavy_operation"] is True
