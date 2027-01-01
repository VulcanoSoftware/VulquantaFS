import pytest
from fastapi.testclient import TestClient

from vulquantafs.app.manager.app import create_manager_app
from vulquantafs.backends.base import StoreCapabilities
from vulquantafs.config import Config
from vulquantafs.core.client import Client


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

    @pytest.mark.parametrize(
        "method, path",
        [("get", "/message/123456/456"), ("post", "/import")],
    )
    def test_removed_telegram_mini_app_endpoints_are_gone(
        self, mock_clients, mock_config, method, path
    ):
        """The Telegram Mini App and its manager endpoints no longer exist."""
        client = TestClient(create_manager_app(mock_clients, mock_config))

        response = getattr(client, method)(path)

        assert response.status_code == 404
